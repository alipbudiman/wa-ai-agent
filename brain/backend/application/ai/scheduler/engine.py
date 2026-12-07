"""Asyncio engine for the scheduled-tasks feature (plan Task 8).

One engine instance runs inside the FastAPI lifespan (single uvicorn
worker; the store's Mongo CAS claim guards against races anyway) and owns
the whole fire-and-retry lifecycle of :class:`ScheduledTask` documents:

- ``_tick_loop`` / ``_tick_once``: sweep missed windows (notify the
  creator), recover crashed workers (LEASE_EXPIRED) and claim due tasks
  (bounded at 10 per tick), firing each as an ``asyncio`` task named
  ``sched-run-<task id>``.
- ``_execute_task``: fire-time safety checks (unknown agent_type,
  creator no-longer-admin), dispatch under a hard timeout, failure
  categorization (AGENT_TIMEOUT / SUBAGENT_FAILURE / INVALID_INPUT),
  delivery to the creating admin and run/task bookkeeping.
- ``_deliver_text``: WhatsApp self-send retries at (0, 30, 120, 600)
  second delays via ``asyncio.to_thread`` (the HTTP call is blocking),
  logging one ERROR ``log_system`` entry when it gives up.

Circular-import guard: this module NEVER imports ``agents`` / ``code`` /
``reaserch``. The three agent collaborators are duck-typed

- main:  ``await chat_agent.RunScheduledTurn(prompt, number, thread_id)``
- research: ``research_agent.make_agent_reaserch_tool(sender,
  thread_id).ainvoke({...})``
- code:  ``await code_agent.async_agent(sender, prompt, work_dir,
  session_id)``

so the tools package (which imports the scheduler models) never closes a
cycle back onto the agents. Load this module by its full path — the
scheduler package ``__init__`` deliberately does not export it.

Failure behavior: every store / delivery / notification call is wrapped
defensively; a broken dependency logs and skips one tick's worth of work
instead of killing the loop or the API.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from datetime import datetime, timedelta, timezone

from backend.application.ai.scheduler.models import (
    OnceSchedule,
    ScheduledTask,
    ScheduledTaskRun,
)
from backend.application.ai.scheduler.store import SchedulerStore, compute_next_run
from backend.application.ai.tools.models import LogSystemEntry
from backend.application.ai.tools.time import TimeTool
from backend.scoring.scoring import capture_agent_log


logger = logging.getLogger("uvicorn.error")

# Engine env knobs (plan "Env knobs", lease default 3600s: a worst legal run
# is 900s timeout + 30+120+600s delivery retries ~= 1650s, so a shorter lease
# would falsely trigger crash recovery mid-run).
DEFAULT_TICK_SECONDS = 20.0
DEFAULT_GRACE_SECONDS = 900.0
DEFAULT_LEASE_SECONDS = 3600.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RUN_TIMEOUT_SECONDS = 900.0
DEFAULT_DELIVERY_RETRY_SECONDS = (30.0, 120.0, 600.0)
DEFAULT_RETRY_BACKOFF_SECONDS = (60.0, 300.0)

# Claims processed per tick: one slow pile of due tasks must never starve
# the sweeps that share the tick.
MAX_CLAIMS_PER_TICK = 10

# The engine dispatches exactly these agent types; anything else on a task
# document is INVALID_INPUT (pause, no retry).
AGENT_TYPES = ("main", "research", "code")

# Code-agent workspace (plan Refinement 1: dispatch via async_agent).
CODE_WORK_DIR = "playground/"

# Result length handed to capture_agent_log.
TASK_RESULT_LOG_LIMIT = 4000

# Run documents keep at most this much of the result (models cap is 500).
RESULT_EXCERPT_LIMIT = 500

# paused_reason values written by the engine.
CREATOR_NO_LONGER_ADMIN_REASON = "creator_no_longer_admin"
INVALID_AGENT_TYPE_REASON = "invalid_agent_type"

# A catch-up fire is any due instant older than max(60s, 2 x tick): the
# first 60s covers clock jitter, 2 x tick covers one missed tick.
MIN_CATCH_UP_DELAY_SECONDS = 60.0


def _env_seconds(name: str, default: float) -> float:
    """Reads a positive-seconds env knob; falls back to ``default``."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.error("%s=%r is not a number; using %s", name, raw, default)
        return default
    if value <= 0:
        logger.error("%s=%r must be positive; using %s", name, raw, default)
        return default
    return value


def _env_int(name: str, default: int) -> int:
    """Reads a non-negative int env knob; falls back to ``default``."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.error("%s=%r is not an integer; using %s", name, raw, default)
        return default
    if value < 0:
        logger.error("%s=%r must be >= 0; using %s", name, raw, default)
        return default
    return value


def _env_seconds_list(name: str, defaults: tuple[float, ...]) -> tuple[float, ...]:
    """Reads a comma-separated positive-seconds env knob (e.g. "30,120,600")."""
    raw = os.getenv(name)
    if raw is None:
        return defaults
    values = []
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = float(part)
        except ValueError:
            logger.error("%s=%r has a non-numeric entry %r; using %s", name, raw, part, defaults)
            return defaults
        if value <= 0:
            logger.error("%s=%r must contain positive entries; using %s", name, raw, defaults)
            return defaults
        values.append(value)
    if not values:
        logger.error("%s=%r is empty; using %s", name, raw, defaults)
        return defaults
    return tuple(values)


def _seconds_label(value: float) -> str:
    """Formats a seconds knob for logs ("20" for 20.0, "0.5" for 0.5)."""
    return str(int(value)) if float(value).is_integer() else str(value)


def _supports_hitl_kwarg(func) -> bool:
    """Returns True when ``func`` accepts a ``hitl`` keyword argument."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if "hitl" in params:
        return True
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


class SchedulerEngine:
    """Fires due scheduled tasks, dispatches them to agents, delivers results.

    All collaborators are injected and duck-typed (see the module docstring);
    ``whatsapp`` / ``db_access`` default to lazy construction of the real
    integration objects so a missing dependency degrades to logged skips
    instead of an import-time failure.
    """

    def __init__(
        self,
        chat_agent,
        research_agent,
        code_agent,
        whatsapp=None,
        db_access=None,
        store: SchedulerStore | None = None,
        time_tool: TimeTool | None = None,
        sleep_fn=None,
    ):
        self.chat_agent = chat_agent
        self.research_agent = research_agent
        self.code_agent = code_agent

        self._time_tool = time_tool if time_tool is not None else TimeTool()
        self._store = store if store is not None else SchedulerStore(time_tool=self._time_tool)
        self._sleep = sleep_fn if sleep_fn is not None else asyncio.sleep

        self._whatsapp = whatsapp
        self._db_access = db_access

        # Env knobs (documented defaults; see module constants).
        self.tick_seconds = _env_seconds("SCHEDULER_TICK_SECONDS", DEFAULT_TICK_SECONDS)
        self.grace_seconds = _env_seconds("SCHEDULER_GRACE_SECONDS", DEFAULT_GRACE_SECONDS)
        self.lease_seconds = _env_seconds("SCHEDULER_LEASE_SECONDS", DEFAULT_LEASE_SECONDS)
        self.max_retries = _env_int("SCHEDULER_MAX_RETRIES", DEFAULT_MAX_RETRIES)
        self.run_timeout_seconds = _env_seconds(
            "SCHEDULER_RUN_TIMEOUT_SECONDS", DEFAULT_RUN_TIMEOUT_SECONDS
        )
        self.delivery_retry_seconds = _env_seconds_list(
            "SCHEDULER_DELIVERY_RETRY_SECONDS", DEFAULT_DELIVERY_RETRY_SECONDS
        )
        self.retry_backoff_seconds = _env_seconds_list(
            "SCHEDULER_RETRY_BACKOFF_SECONDS", DEFAULT_RETRY_BACKOFF_SECONDS
        )

        self._tick_task: asyncio.Task | None = None
        self._inflight: dict[str, asyncio.Task] = {}
        self._stopping = False

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> bool:
        """Starts the tick loop; safe to call from an async context.

        Index creation failures are logged and swallowed (the API keeps
        serving; scheduling resumes on the next successful start).
        """
        if self._tick_task is not None and not self._tick_task.done():
            return True
        self._stopping = False
        try:
            self._store.ensure_indexes()
        except Exception as exc:  # ensure_indexes already returns bool; belt and braces
            logger.error("SchedulerEngine index setup failed: %s", exc)
        try:
            self._tick_task = asyncio.create_task(self._tick_loop(), name="scheduler-tick")
        except RuntimeError as exc:
            logger.error("SchedulerEngine start failed (no running event loop): %s", exc)
            return False
        logger.info(
            "SchedulerEngine started (tick=%ss grace=%ss lease=%ss max_retries=%s)",
            _seconds_label(self.tick_seconds),
            _seconds_label(self.grace_seconds),
            _seconds_label(self.lease_seconds),
            self.max_retries,
        )
        return True

    async def stop(self) -> None:
        """Cancels the tick loop and waits for in-flight runs to finish."""
        self._stopping = True
        tick_task, self._tick_task = self._tick_task, None
        if tick_task is not None and not tick_task.done():
            tick_task.cancel()
            try:
                await tick_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.error("scheduler tick loop ended with an error: %s", exc)
        await self.wait_runs()
        logger.info("SchedulerEngine stopped")

    async def wait_runs(self) -> None:
        """Awaits every in-flight run/notification task (drains spawners too)."""
        while self._inflight:
            tasks = [task for task in self._inflight.values() if not task.done()]
            if not tasks:
                break
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _tick_loop(self) -> None:
        """Runs ``_tick_once`` forever, one tick interval apart."""
        while not self._stopping:
            try:
                await self._tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("scheduler tick failed: %s", exc)
            try:
                await asyncio.sleep(self.tick_seconds)
            except asyncio.CancelledError:
                raise

    # -- tick ----------------------------------------------------------------
    async def _tick_once(self) -> None:
        """One scheduler pass: missed sweeps, lease recovery, then claims."""
        now = self._now_utc()
        lease = timedelta(seconds=self.lease_seconds)
        grace = timedelta(seconds=self.grace_seconds)

        # (1) Missed windows: record the skip, re-anchor/disable, notify.
        swept = self._safe_store("sweep missed windows", self._store.sweep_missed, now, grace) or []
        for task in swept:
            message = (
                f"⏰ Scheduled task '{task.name}' was skipped: its run time is older "
                f"than the {int(self.grace_seconds // 60)}-minute grace window. "
                f"Next run: {self._format_next_run(task)}."
            )
            self._spawn(f"sched-notify-{task.id}", self._deliver_text(task.created_by, message))

        # (2) Crashed workers: finish their stale runs, then requeue or
        # terminate the tasks whose lease lock expired.
        stale_runs = self._safe_store("find stale runs", self._store.find_stale_runs, now, lease) or []
        for stale in stale_runs:
            self._safe_store(
                "finish stale run",
                self._store.record_run_finish,
                stale.id,
                "failed",
                failure_category="LEASE_EXPIRED",
                error_detail="run outlived the lease window (worker crashed?)",
                finished_at_utc=now,
            )
        expired = (
            self._safe_store("sweep expired leases", self._store.sweep_expired_leases, now, lease) or []
        )
        for task in expired:
            self._recover_expired_lease(task, now, grace)

        # (3) Claim due tasks and fire them (bounded per tick).
        for _ in range(MAX_CLAIMS_PER_TICK):
            now = self._now_utc()
            task = self._safe_store("claim due task", self._store.claim_due_task, now, lease)
            if task is None:
                break
            claimed_for = task.last_claimed_for_utc or now
            delay_seconds = max(0.0, (now - claimed_for).total_seconds())
            trigger = (
                "catch_up"
                if delay_seconds > max(MIN_CATCH_UP_DELAY_SECONDS, 2 * self.tick_seconds)
                else "timer"
            )
            try:
                run = self._store.record_run_start(
                    task,
                    scheduled_for_utc=claimed_for,
                    attempt=task.current_attempt,
                    trigger=trigger,
                    started_at_utc=now,
                )
            except Exception as exc:
                # A transient WRITE failure is not the idempotent-duplicate
                # case (that returns None below): requeue the attempt shortly
                # instead of silently dropping the occurrence.
                logger.error("record_run_start failed for task %s: %s", task.id, exc)
                self._safe_store(
                    "requeue after run-start failure",
                    self._store.schedule_retry,
                    task.id,
                    now + timedelta(seconds=self.tick_seconds),
                    task.locked_at_utc,
                )
                continue
            if run is None:
                # The unique runs index says this fire was already recorded
                # (crash-restart twin): release the claim and move on.
                self._safe_store("release lock", self._store.release_lock, task.id, task.locked_at_utc)
                logger.info("run for task %s already recorded; released the claim", task.id)
                continue
            logger.info(
                "fired scheduled task %s (%s, attempt %s, trigger %s)",
                task.id,
                task.name,
                task.current_attempt,
                trigger,
            )
            self._spawn(f"sched-run-{task.id}", self._execute_task(task, run))

    def _recover_expired_lease(self, task: ScheduledTask, now: datetime, grace: timedelta) -> None:
        """Requeues a lease-expired task, or terminates it when unrecoverable.

        Requeue (attempt chain continues) only while the claimed instant is
        still inside the grace window AND retries remain; anything older or
        exhausted is terminal: attempt reset, lock released, creator/admins
        notified. Each transition is CAS-guarded by the store, so exactly one
        sweep wins per expired lock.
        """
        claimed_for = task.last_claimed_for_utc
        within_grace = claimed_for is not None and (now - claimed_for) <= grace
        retries_left = task.current_attempt <= self._retry_budget(task)
        if within_grace and retries_left:
            requeued = self._safe_store(
                "requeue lease-expired task",
                self._store.schedule_retry,
                task.id,
                now,
                task.locked_at_utc,
            )
            if requeued is not None:
                logger.warning(
                    "lease for task %s expired; requeued immediately (attempt %s)",
                    task.id,
                    task.current_attempt,
                )
                return
            logger.error("lease recovery lost the CAS for task %s; leaving it untouched", task.id)
            return

        once = isinstance(task.schedule, OnceSchedule)
        set_fields = {"current_attempt": 0, "last_status": "failed"}
        if once:
            set_fields["enabled"] = False
        else:
            # Re-anchor the schedule from NOW: keeping the stale, long-past
            # next_run_at would immediately fire an occurrence the
            # missed-window policy says must be skipped.
            set_fields["next_run_at_utc"] = compute_next_run(task.schedule, now)
        self._safe_store(
            "terminal lease failure", self._store.finalize_task, task.id, set_fields, task.locked_at_utc
        )
        logger.error(
            "scheduled task %s failed permanently: lease expired mid-run (attempt %s)",
            task.id,
            task.current_attempt,
        )
        message = (
            f"⚠️ Scheduled task '{task.name}' failed permanently: its worker lease "
            f"expired before the run finished (LEASE_EXPIRED). "
            + ("The task has been disabled." if once else "The next scheduled run stays active.")
        )
        self._spawn(f"sched-notify-{task.id}", self._notify_admins(message))

    # -- execution -----------------------------------------------------------
    async def _execute_task(self, task: ScheduledTask, run: ScheduledTaskRun) -> None:
        """Executes one claimed attempt end to end (never raises)."""
        started = self._now_utc()
        claimed_for = task.last_claimed_for_utc or run.scheduled_for_utc
        prompt = (
            f"[Scheduled task: {task.name}]\n"
            f"Run time {self._format_wib(claimed_for)}.\n"
            f"Instruction:\n{task.instruction}"
        )
        try:
            await self._execute_claimed_task(task, run, prompt, started)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("scheduled run %s crashed unexpectedly: %s", run.id, exc)
            self._safe_store(
                "finish crashed run",
                self._store.record_run_finish,
                run.id,
                "failed",
                failure_category="SUBAGENT_FAILURE",
                error_detail=f"engine crash: {type(exc).__name__}: {exc}",
                finished_at_utc=self._now_utc(),
            )

    async def _execute_claimed_task(
        self,
        task: ScheduledTask,
        run: ScheduledTaskRun,
        prompt: str,
        started: datetime,
    ) -> None:
        """Dispatch / categorize / deliver for one attempt (see module docs)."""
        # Unknown agent type: INVALID_INPUT — pause, no retry, notify admins.
        if task.agent_type not in AGENT_TYPES:
            await self._abort_invalid_input(
                task,
                run,
                INVALID_AGENT_TYPE_REASON,
                f"unknown agent_type {task.agent_type!r}",
            )
            return

        # Plain self-reminder fast path: no AI tools executed, no cross-recipient send,
        # safe to deliver directly for both regular users and admins.
        if getattr(task, "is_self_reminder", False):
            text = f"⏰ *Reminder*\n\n{task.instruction}"
            finished = self._now_utc()
            latency_ms = max(0, int((finished - started).total_seconds() * 1000))
            delivery_recipient = (task.delivery_target or "").strip() or task.created_by
            delivered = await self._deliver_text(delivery_recipient, text)
            self._safe_store(
                "finish successful self-reminder run",
                self._store.record_run_finish,
                run.id,
                "success",
                result_excerpt=text[:RESULT_EXCERPT_LIMIT],
                delivered=delivered,
                latency_ms=latency_ms,
                finished_at_utc=finished,
            )
            next_run = compute_next_run(task.schedule, finished)
            set_fields = {
                "run_count": task.run_count + 1,
                "current_attempt": 0,
                "last_run_at_utc": started,
                "last_status": "success",
                "locked_at_utc": None,
                "next_run_at_utc": next_run,
            }
            if next_run is None:
                set_fields["enabled"] = False
            self._safe_store("advance self-reminder task", self._store.update_task, task.id, set_fields)
            return

        # Fire-time admin re-check. Two deliberately different outcomes:
        # - the check RAN and returned False (creator revoked) -> permanent
        #   pause + notify (the plan's layer-2 guarantee);
        # - the check could NOT run (DB/client unavailable) -> transient
        #   ADMIN_CHECK_UNAVAILABLE failure with the normal retry/backoff.
        # Conflating the two would let one Mongo/Redis blip at fire time
        # permanently pause every healthy task under a false reason.
        db_access = self._db_access_client()
        if db_access is None:
            await self._handle_failure(
                task,
                run,
                "ADMIN_CHECK_UNAVAILABLE",
                "creator admin re-check unavailable (DB access could not be built); retrying",
                started,
            )
            return
        try:
            creator_is_admin = bool(db_access.is_admin(task.created_by))
        except Exception as exc:
            logger.error(
                "fire-time admin check errored for task %s (transient, will retry): %s",
                task.id,
                exc,
            )
            await self._handle_failure(
                task,
                run,
                "ADMIN_CHECK_UNAVAILABLE",
                f"creator admin re-check failed (transient): {type(exc).__name__}: {exc}",
                started,
            )
            return
        if not creator_is_admin:
            await self._abort_invalid_input(
                task,
                run,
                CREATOR_NO_LONGER_ADMIN_REASON,
                f"creator {task.created_by} is no longer an admin",
            )
            return

        # Dispatch under a hard timeout.
        timeout_seconds = min(float(task.timeout_seconds), self.run_timeout_seconds)
        try:
            result = await asyncio.wait_for(self._dispatch(task, prompt), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            await self._handle_failure(
                task,
                run,
                "AGENT_TIMEOUT",
                f"agent timed out after {timeout_seconds:g}s",
                started,
            )
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._handle_failure(
                task, run, "SUBAGENT_FAILURE", f"{type(exc).__name__}: {exc}", started
            )
            return

        text = self._result_text(result).strip()
        if not text or text.startswith("[ERROR]"):
            detail = "agent returned no output" if not text else text[:200]
            await self._handle_failure(task, run, "SUBAGENT_FAILURE", detail, started)
            return

        # Success: deliver, finish the run, update the task, capture the log.
        finished = self._now_utc()
        latency_ms = max(0, int((finished - started).total_seconds() * 1000))
        delivery_recipient = (task.delivery_target or "").strip() or task.created_by
        delivered = await self._deliver_text(delivery_recipient, text)
        self._safe_store(
            "finish successful run",
            self._store.record_run_finish,
            run.id,
            "success",
            result_excerpt=text[:RESULT_EXCERPT_LIMIT],
            delivered=delivered,
            latency_ms=latency_ms,
            finished_at_utc=finished,
        )
        set_fields = {
            "run_count": task.run_count + 1,
            "current_attempt": 0,
            "last_run_at_utc": started,
            "last_status": "success",
        }
        if isinstance(task.schedule, OnceSchedule):
            set_fields["enabled"] = False
        # CAS completion: the fields apply (and the lock clears) only while
        # OUR lease lock is still the one on the document — a blind unlock
        # here could clobber a concurrent re-claim after an expired lease.
        completed = self._safe_store(
            "complete task fire", self._store.finalize_task, task.id, set_fields, task.locked_at_utc
        )
        if completed is None:
            logger.warning(
                "task %s completion CAS skipped (lock re-taken by another worker); "
                "run %s remains recorded",
                task.id,
                run.id,
            )
        logger.info(
            "scheduled task %s (%s) succeeded in %sms (delivered=%s)",
            task.id,
            task.name,
            latency_ms,
            delivered,
        )
        try:
            # Keyword args matter: the 4th positional of capture_agent_log
            # is retrieved_context, not latency.
            await asyncio.to_thread(
                capture_agent_log,
                task.agent_type,
                task.instruction,
                text[:TASK_RESULT_LOG_LIMIT],
                latency_ms=latency_ms,
            )
        except Exception as exc:
            logger.error("capture_agent_log failed for task %s: %s", task.id, exc)

    async def _abort_invalid_input(
        self, task: ScheduledTask, run: ScheduledTaskRun, reason: str, detail: str
    ) -> None:
        """INVALID_INPUT outcome: failed run, pause, admin notify, NO retry."""
        self._safe_store(
            "finish invalid-input run",
            self._store.record_run_finish,
            run.id,
            "failed",
            failure_category="INVALID_INPUT",
            error_detail=detail,
            delivered=False,
            finished_at_utc=self._now_utc(),
        )
        self._safe_store("pause invalid task", self._store.pause_task, task.id, reason)
        logger.error("scheduled task %s paused (%s): %s", task.id, reason, detail)
        await self._notify_admins(f"⛔ Scheduled task '{task.name}' was paused: {detail}")

    async def _handle_failure(
        self,
        task: ScheduledTask,
        run: ScheduledTaskRun,
        category: str,
        detail: str,
        started: datetime,
    ) -> None:
        """Retryable failure: record it, requeue with backoff or terminate."""
        finished = self._now_utc()
        latency_ms = max(0, int((finished - started).total_seconds() * 1000))
        self._safe_store(
            "record failed run",
            self._store.record_run_finish,
            run.id,
            "failed",
            failure_category=category,
            error_detail=detail,
            delivered=False,
            latency_ms=latency_ms,
            finished_at_utc=finished,
        )

        if task.current_attempt <= self._retry_budget(task):
            backoff = self._retry_backoff_seconds(task.current_attempt)
            retry_at = finished + timedelta(seconds=backoff)
            requeued = self._safe_store(
                "schedule retry", self._store.schedule_retry, task.id, retry_at, task.locked_at_utc
            )
            if requeued is None:
                logger.error(
                    "schedule_retry lost the lock for task %s; leaving the task untouched",
                    task.id,
                )
                return
            logger.warning(
                "scheduled task %s attempt %s failed (%s: %s); retrying in %gs",
                task.id,
                task.current_attempt,
                category,
                detail,
                backoff,
            )
            return

        # Attempts exhausted -> terminal failure for this fire.
        once = isinstance(task.schedule, OnceSchedule)
        set_fields = {"current_attempt": 0, "last_status": "failed"}
        if once:
            set_fields["enabled"] = False
        else:
            set_fields["next_run_at_utc"] = compute_next_run(task.schedule, finished)
        self._safe_store(
            "terminal task failure", self._store.finalize_task, task.id, set_fields, task.locked_at_utc
        )
        logger.error(
            "scheduled task %s failed permanently after %s attempt(s) (%s: %s)",
            task.id,
            task.current_attempt,
            category,
            detail,
        )
        await self._notify_admins(
            f"⚠️ Scheduled task '{task.name}' failed permanently after "
            f"{task.current_attempt} attempt(s): {category}. "
            + ("The task has been disabled." if once else "The next scheduled run stays active.")
        )

    # -- dispatch ------------------------------------------------------------
    async def _dispatch(self, task: ScheduledTask, prompt: str) -> str:
        """Runs the task on its agent; returns the agent's text output.

        Raises when the required agent was never injected (SUBAGENT_FAILURE
        upstream) or the agent_type is unknown.
        """
        thread_id = f"scheduled:{task.id}"

        if task.agent_type == "main":
            if self.chat_agent is None:
                raise RuntimeError("main agent is not configured on the scheduler engine")
            result = await self.chat_agent.RunScheduledTurn(
                prompt, number=task.created_by, thread_id=thread_id
            )
            return self._result_text(result)

        if task.agent_type == "research":
            if self.research_agent is None:
                raise RuntimeError("research agent is not configured on the scheduler engine")
            tool = self.research_agent.make_agent_reaserch_tool(
                sender=task.created_by, thread_id=thread_id
            )
            result = await tool.ainvoke(
                {"messages": prompt, "question": task.instruction, "topic": "general"}
            )
            return self._result_text(result)

        if task.agent_type == "code":
            if self.code_agent is None:
                raise RuntimeError("code agent is not configured on the scheduler engine")
            result = await self.code_agent.async_agent(
                task.created_by, prompt, CODE_WORK_DIR, session_id=task.code_session_id
            )
            if isinstance(result, dict):
                new_session_id = result.get("session_id")
                if (
                    isinstance(new_session_id, str)
                    and new_session_id.strip()
                    and new_session_id != task.code_session_id
                ):
                    # Persist the worker's NEW session id so later runs resume
                    # the same conversation (plan Refinement 1).
                    self._safe_store(
                        "persist code session id",
                        self._store.update_task,
                        task.id,
                        {"code_session_id": new_session_id.strip()},
                    )
            return self._result_text(result)

        raise ValueError(f"unknown agent_type {task.agent_type!r}")

    @staticmethod
    def _result_text(result) -> str:
        """Coerces an agent result (str, dict, LangGraph message) to text."""
        if isinstance(result, str):
            return result
        if isinstance(result, dict):
            for key in ("message", "output", "result", "content"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value
            messages = result.get("messages")
            if isinstance(messages, (list, tuple)) and messages:
                content = getattr(messages[-1], "content", None)
                if isinstance(content, str) and content.strip():
                    return content
        if result is None:
            return ""
        return str(result)

    # -- delivery / notification ----------------------------------------------
    async def _deliver_text(self, number: str, message: str) -> bool:
        """Delivers one WhatsApp message, retrying at (0, 30, 120, 600) seconds.

        The HTTP call is synchronous (``requests``), so it runs through
        ``asyncio.to_thread``. Every attempt sends as the recipient themself
        (``sender == number``) — a self-send bypasses the on-hold gate. Gives
        up after the last delay, writes one ERROR ``log_system`` entry and
        returns False; never raises.
        """
        client = self._whatsapp_client()
        if client is None:
            logger.error("no WhatsApp client available; cannot deliver to %s", number)
            return False
        if not number:
            logger.error("delivery skipped: empty recipient number")
            return False

        delays = (0.0, *self.delivery_retry_seconds)
        send_fn = client.request_send_message
        send_kwargs = {"hitl": False} if _supports_hitl_kwarg(send_fn) else {}
        for attempt_index, delay in enumerate(delays, start=1):
            if delay > 0:
                try:
                    await self._sleep(delay)
                except Exception as exc:
                    logger.error("delivery backoff sleep failed: %s", exc)
            response = None
            try:
                response = await asyncio.to_thread(send_fn, number, message, number, **send_kwargs)
            except Exception as exc:
                logger.error("delivery attempt %s to %s raised: %s", attempt_index, number, exc)
            if response is not None and bool(getattr(response, "success", False)):
                if attempt_index > 1:
                    logger.info("delivery to %s succeeded on attempt %s", number, attempt_index)
                return True
            logger.warning(
                "delivery attempt %s/%s to %s failed: %s",
                attempt_index,
                len(delays),
                number,
                getattr(response, "message", "no response"),
            )

        logger.error("giving up delivery to %s after %s attempts", number, len(delays))
        self._log_system(
            "ERROR",
            f"scheduled-task delivery to {number} failed after {len(delays)} attempt(s)",
            {"recipient": number, "message_length": len(message or "")},
        )
        return False

    async def _notify_admins(self, message: str) -> None:
        """Delivers ``message`` to every configured admin; never raises."""
        db_access = self._db_access_client()
        if db_access is None:
            logger.error("no DB access available; cannot notify admins: %s", message)
            return
        try:
            admins = db_access.get_admins_data().numbers or []
        except Exception as exc:
            logger.error("failed to load admins for notification: %s", exc)
            return
        for admin in admins:
            number = getattr(admin, "number", None)
            if not number:
                continue
            await self._deliver_text(number, message)

    def _log_system(self, level: str, message: str, metadata: dict | None = None) -> None:
        """Writes one ``log_system`` entry; failures are logged, not raised."""
        db_access = self._db_access_client()
        if db_access is None:
            logger.error("no DB access available; dropping log_system entry %r", message)
            return
        try:
            entry = LogSystemEntry(
                timestamp=self._now_utc().isoformat(),
                level=level,
                message=message,
                metadata=metadata,
            )
            db_access.db_set_log_system(entry)
        except Exception as exc:
            logger.error("failed to write log_system entry %r: %s", message, exc)

    # -- collaborators / helpers ----------------------------------------------
    def _whatsapp_client(self):
        """Returns the WhatsApp client, building it lazily on EVERY miss.

        A construction failure is never latched: DBAcess/Redis hiccups are
        transient, and permanently caching the failure would silently kill
        all result delivery for the process lifetime after one blip.
        """
        if self._whatsapp is not None:
            return self._whatsapp
        try:
            # Local import keeps module import cheap and cycle-free.
            from backend.application.ai.tools.whatsapp_integration import WhatsAppIntegration

            self._whatsapp = WhatsAppIntegration()
        except Exception as exc:
            logger.error("SchedulerEngine could not build WhatsAppIntegration (will retry later): %s", exc)
            return None
        return self._whatsapp

    def _db_access_client(self):
        """Returns the DBAcess collaborator, building it lazily on EVERY miss.

        Like the WhatsApp client, failures are not latched — the next call
        retries construction so a recovered database restores admin checks,
        notifications and log writes without a process restart.
        """
        if self._db_access is not None:
            return self._db_access
        try:
            from backend.application.ai.tools.dbaccess import DBAcess

            self._db_access = DBAcess()
        except Exception as exc:
            logger.error("SchedulerEngine could not build DBAcess (will retry later): %s", exc)
            return None
        return self._db_access

    def _spawn(self, name: str, coroutine) -> asyncio.Task | None:
        """Creates a tracked task; ``wait_runs``/``stop`` drain it."""
        try:
            task = asyncio.create_task(coroutine, name=name)
        except RuntimeError as exc:
            logger.error("cannot spawn %s (no running event loop): %s", name, exc)
            coroutine.close()
            return None
        self._inflight[name] = task

        def _forget(finished: asyncio.Task, name: str = name) -> None:
            if self._inflight.get(name) is finished:
                del self._inflight[name]

        task.add_done_callback(_forget)
        return task

    def _safe_store(self, description: str, method, *args, **kwargs):
        """Calls a store method defensively; exceptions log and yield None."""
        try:
            return method(*args, **kwargs)
        except Exception as exc:
            logger.error("scheduler %s failed: %s", description, exc)
            return None

    def _retry_budget(self, task: ScheduledTask) -> int:
        """Retry budget for ``task`` (task value wins, engine knob is fallback)."""
        return self.max_retries if task.max_retries is None else task.max_retries

    def _retry_backoff_seconds(self, attempt: int) -> float:
        """Backoff before retry ``attempt`` (1 -> 60s, 2 -> 300s, then last)."""
        if not self.retry_backoff_seconds:
            return 0.0
        index = min(max(attempt - 1, 0), len(self.retry_backoff_seconds) - 1)
        return self.retry_backoff_seconds[index]

    def _now_utc(self) -> datetime:
        """Current instant from the (injectable) clock, always aware UTC."""
        now = self._time_tool.now_utc()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now

    def _format_wib(self, value: datetime | None) -> str:
        """Formats a datetime as 'YYYY-MM-DD HH:MM WIB' (None -> 'none')."""
        if value is None:
            return "none"
        try:
            return self._time_tool.format_wib(value)
        except Exception as exc:
            logger.error("cannot format %r as WIB: %s", value, exc)
            return "unknown"

    def _format_next_run(self, task: ScheduledTask) -> str:
        """WIB label of the task's next run ('none' when not scheduled)."""
        if task.next_run_at_utc is None or not task.enabled:
            return "none (task disabled)"
        return self._format_wib(task.next_run_at_utc)

"""MongoDB persistence for the scheduled-tasks feature.

Design notes (from the plan's "Claim Semantics" / "Design Refinements"):

- Every datetime read back from pymongo passes through :func:`_as_utc`
  first: pymongo returns NAIVE datetimes that are UTC by BSON definition,
  and the store only ever writes aware UTC datetimes. The pydantic models
  re-tag any remaining naive values as a second safety net.
- The UNIQUE index ``(task_id, scheduled_for_utc, attempt)`` on the runs
  collection is the idempotency guarantee: a worker that crashes between
  insert and finish retries the insert, hits
  :class:`pymongo.errors.DuplicateKeyError`, and
  :meth:`SchedulerStore._insert_run` turns that into ``None`` ("already
  recorded") instead of a second run document.
- The atomic CAS claim (:meth:`SchedulerStore.claim_due_task`), the
  missed-run / expired-lease sweeps and the lock-transition helpers live
  below the plain CRUD surface: the engine drives them, the store keeps
  them race-safe.

Failure behavior: methods log and return ``None`` / ``False`` / empty
lists instead of raising, so the tool layer can format outcomes for the
user without its own try/except nesting.

All collection access goes through ``MongoDB.get_collection(...)`` with
the collection constants declared on :class:`MongoDB`; tests swap in fakes
by patching that single classmethod (same approach as the DBAcess tests).
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import get_args

from pydantic import ValidationError
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from backend.application.ai.scheduler.models import (
    DailySchedule,
    IntervalSchedule,
    OnceSchedule,
    RunStatus,
    Schedule,
    ScheduledTask,
    ScheduledTaskRun,
    WeeklySchedule,
)
from backend.application.ai.tools.time import TimeTool, WIB_TZ
from backend.infrastructure.database.database import MongoDB


logger = logging.getLogger("uvicorn.error")

# Stateless default helper; SchedulerStore accepts an injected TimeTool so
# callers (and tests) can drive a deterministic clock instead.
_time_tool = TimeTool()

# How many run-history rows list_runs returns when no explicit limit is given.
RUN_HISTORY_DEFAULT_LIMIT = 20

# Upper bound on candidates examined per claim call: a pile of corrupt due
# documents must never turn the claim loop into a collection-wide scan.
MAX_CLAIM_CANDIDATES = 50

# paused_reason written when a document fails ScheduledTask validation at
# claim/sweep time (plan: INVALID_INPUT -> no retry, pause + notify).
INVALID_TASK_DOCUMENT_REASON = "invalid_task_document"
# paused_reason written when a one-shot's window expired before it could fire.
MISSED_WINDOW_EXPIRED_REASON = "missed_window_expired"

# Lease/grace fallbacks (plan: SCHEDULER_LEASE_SECONDS=3600, grace 15 min).
DEFAULT_LEASE = timedelta(hours=1)
DEFAULT_GRACE = timedelta(minutes=15)


def _as_utc(dt: datetime | None) -> datetime | None:
    """Normalizes a datetime to aware UTC; naive values are treated as UTC.

    This is the single choke point every stored datetime passes through on
    read (pymongo hands back naive datetimes that are UTC by BSON
    definition). Non-datetime input yields None — a corrupt document must
    never crash the scheduler loop.
    """
    if dt is None:
        return None
    if not isinstance(dt, datetime):
        logger.error("_as_utc expected a datetime, got %s", type(dt).__name__)
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _coerce_positive_timedelta(
    value: timedelta | int | float | None, name: str, fallback: timedelta
) -> timedelta:
    """Normalizes a lease/grace argument to a positive timedelta.

    Accepts ``timedelta`` directly or a number of seconds (the env-knob
    form the engine reads); ``None`` means "use the default". Anything
    non-positive or of an unexpected type logs and falls back to the
    default rather than poisoning the claim/sweep math.
    """
    if value is None:
        return fallback
    if isinstance(value, timedelta):
        delta = value
    elif isinstance(value, (int, float)):
        delta = timedelta(seconds=value)
    else:
        logger.error("%s must be a timedelta or seconds, got %s", name, type(value).__name__)
        return fallback
    if delta <= timedelta(0):
        logger.error("%s must be positive, got %s", name, delta)
        return fallback
    return delta


def compute_next_run(schedule: Schedule, from_utc: datetime | None = None) -> datetime | None:
    """Returns the next occurrence STRICTLY AFTER ``from_utc`` as aware UTC.

    All wall-clock math happens in WIB (Asia/Jakarta, fixed UTC+7, no DST);
    the result is converted back to canonical UTC storage form.

    - once: the parsed instant if still in the future, else None (a past
      one-shot never fires again).
    - daily: today's slot if still ahead, otherwise tomorrow's.
    - weekly: the next matching weekday via
      ``(weekday - from_wib.weekday()) % 7`` days, plus 7 more days when
      that candidate is not strictly after ``from_utc``.
    - interval: ``anchor + every_minutes`` where the anchor IS the
      caller-provided ``from_utc`` (the claimed-for instant), never
      wall-clock now — chained computations therefore never drift off the
      schedule's minute grid.

    ``from_utc`` defaults to the current instant; naive anchors are treated
    as UTC via ``_as_utc``.
    """
    anchor = _as_utc(from_utc)
    if anchor is None:
        anchor = _time_tool.now_utc()

    if isinstance(schedule, IntervalSchedule):
        return anchor + timedelta(minutes=schedule.every_minutes)

    if isinstance(schedule, OnceSchedule):
        candidate = _time_tool.parse_wib_datetime(schedule.run_at_wib)
        return candidate if candidate > anchor else None

    if isinstance(schedule, DailySchedule):
        slot = _time_tool.parse_wib_time(schedule.time_wib)
        from_wib = anchor.astimezone(WIB_TZ)
        candidate_wib = datetime.combine(from_wib.date(), slot, tzinfo=WIB_TZ)
        if candidate_wib <= from_wib:
            candidate_wib += timedelta(days=1)
        return candidate_wib.astimezone(timezone.utc)

    if isinstance(schedule, WeeklySchedule):
        slot = _time_tool.parse_wib_time(schedule.time_wib)
        from_wib = anchor.astimezone(WIB_TZ)
        days_ahead = (schedule.weekday - from_wib.weekday()) % 7
        candidate_wib = datetime.combine(from_wib.date(), slot, tzinfo=WIB_TZ)
        candidate_wib += timedelta(days=days_ahead)
        if candidate_wib <= from_wib:
            candidate_wib += timedelta(days=7)
        return candidate_wib.astimezone(timezone.utc)

    logger.error(
        "compute_next_run: unknown schedule type %s", type(schedule).__name__
    )
    return None


class SchedulerStore:
    """CRUD persistence for :class:`ScheduledTask` / :class:`ScheduledTaskRun`.

    Deliberately boring document CRUD plus the idempotent run recorder; the
    atomic claim/lease logic is layered on top separately. Task values
    written via ``update_task`` must be Mongo-native — serialize nested
    models with ``model_dump()`` before passing them in.
    """

    def __init__(self, time_tool: TimeTool | None = None):
        self._time_tool = time_tool if time_tool is not None else _time_tool

    # -- collection handles ------------------------------------------------
    @staticmethod
    def _tasks_collection():
        """Returns the scheduled_tasks collection handle."""
        return MongoDB.get_collection(MongoDB.SCHEDULED_TASKS_COLLECTION)

    @staticmethod
    def _runs_collection():
        """Returns the scheduled_task_runs collection handle."""
        return MongoDB.get_collection(MongoDB.SCHEDULED_TASK_RUNS_COLLECTION)

    # -- document validation helpers ---------------------------------------
    @staticmethod
    def _task_from_document(document) -> ScheduledTask | None:
        """Validates a raw task document; corrupt documents log + None."""
        if not isinstance(document, dict):
            return None
        try:
            return ScheduledTask.model_validate(document)
        except ValidationError as exc:
            logger.error(
                "invalid scheduled_tasks document %s: %s", document.get("_id"), exc
            )
            return None

    @staticmethod
    def _run_from_document(document) -> ScheduledTaskRun | None:
        """Validates a raw run document; corrupt documents log + None."""
        if not isinstance(document, dict):
            return None
        try:
            return ScheduledTaskRun.model_validate(document)
        except ValidationError as exc:
            logger.error(
                "invalid scheduled_task_runs document %s: %s", document.get("_id"), exc
            )
            return None

    # -- indexes -------------------------------------------------------------
    def ensure_indexes(self) -> bool:
        """Creates the scheduler indexes (idempotent).

        Returns True on success and False when Mongo is unreachable so the
        engine can log-and-continue instead of crashing the API.
        """
        try:
            MongoDB.scheduler_indexes()
        except PyMongoError as exc:
            logger.error("scheduler index creation failed: %s", exc)
            return False
        return True

    # -- task CRUD -----------------------------------------------------------
    def create_task(self, task: ScheduledTask) -> ScheduledTask | None:
        """Inserts a new task document; returns the task, or None on failure."""
        if not isinstance(task, ScheduledTask):
            logger.error(
                "create_task expects a ScheduledTask, got %s", type(task).__name__
            )
            return None
        try:
            self._tasks_collection().insert_one(task.model_dump(by_alias=True))
        except PyMongoError as exc:
            logger.error("failed to create scheduled task %r: %s", task.name, exc)
            return None
        return task

    def get_task(self, task_id: str) -> ScheduledTask | None:
        """Returns the task with ``task_id``, or None when absent/invalid."""
        if not task_id:
            return None
        try:
            document = self._tasks_collection().find_one({"_id": task_id})
        except PyMongoError as exc:
            logger.error("failed to read scheduled task %s: %s", task_id, exc)
            return None
        return self._task_from_document(document)

    def list_tasks(
        self, created_by: str | None = None, include_disabled: bool = False
    ) -> list[ScheduledTask]:
        """Lists tasks, newest-created last, optionally filtered.

        Disabled tasks are excluded unless ``include_disabled`` is True —
        the default view shows what will actually fire.
        """
        query: dict = {}
        if created_by:
            query["created_by"] = created_by
        if not include_disabled:
            query["enabled"] = True
        try:
            cursor = self._tasks_collection().find(query).sort(
                [("created_at_utc", 1)]
            )
            documents = list(cursor)
        except PyMongoError as exc:
            logger.error("failed to list scheduled tasks: %s", exc)
            return []
        tasks: list[ScheduledTask] = []
        for document in documents:
            task = self._task_from_document(document)
            if task is not None:
                tasks.append(task)
        return tasks

    def update_task(self, task_id: str, set_fields: dict) -> ScheduledTask | None:
        """Applies ``$set`` fields to a task and bumps ``updated_at_utc``.

        ``_id`` is never writable through this path (dropped defensively).
        Returns the refreshed task, or None when the id is unknown, the
        update is empty, or the write fails.
        """
        if not task_id or not isinstance(set_fields, dict) or not set_fields:
            logger.error("update_task called with task_id=%r set_fields=%r", task_id, set_fields)
            return None
        fields = {key: value for key, value in set_fields.items() if key != "_id"}
        if not fields:
            logger.error("update_task refused an _id-only update for task %s", task_id)
            return None
        fields["updated_at_utc"] = self._time_tool.now_utc()
        try:
            document = self._tasks_collection().find_one_and_update(
                {"_id": task_id},
                {"$set": fields},
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as exc:
            logger.error("failed to update scheduled task %s: %s", task_id, exc)
            return None
        if document is None:
            return None
        return self._task_from_document(document)

    def delete_task(self, task_id: str) -> bool:
        """Deletes a task AND its run history; True when the task existed.

        Run history is removed first so an interrupted delete can simply be
        retried without leaving orphan runs behind.
        """
        if not task_id:
            return False
        try:
            runs_result = self._runs_collection().delete_many({"task_id": task_id})
            task_result = self._tasks_collection().delete_many({"_id": task_id})
        except PyMongoError as exc:
            logger.error("failed to delete scheduled task %s: %s", task_id, exc)
            return False
        deleted = getattr(task_result, "deleted_count", 0) > 0
        if deleted:
            logger.info(
                "deleted scheduled task %s and %s run history document(s)",
                task_id,
                getattr(runs_result, "deleted_count", 0),
            )
        return deleted

    # -- atomic claim / lease / sweeps ---------------------------------------
    @staticmethod
    def _lock_available_clause(lock_cutoff: datetime) -> list[dict]:
        """Returns the $or clause meaning "this task's lock is takeable".

        Either the task is unlocked, or it holds a lease that already
        expired (``locked_at_utc`` strictly older than the cutoff). A fresh
        lock must exclude a task from BOTH the due scan and the CAS write —
        that is what makes a lost race harmless even for once-tasks, whose
        ``next_run_at_utc`` does not change at claim time.
        """
        return [
            {"locked_at_utc": None},
            {"locked_at_utc": {"$type": "date", "$lt": lock_cutoff}},
        ]

    def _disable_invalid_task_document(self, document, now_utc: datetime) -> None:
        """Disables a task document that failed ScheduledTask validation.

        The validation error itself is already logged by
        ``_task_from_document``; this parks the document so it can never be
        picked up again (INVALID_INPUT: no retry, pause instead).
        """
        task_id = document.get("_id") if isinstance(document, dict) else None
        if not task_id:
            logger.error(
                "cannot disable invalid scheduled-task document without _id: %r", document
            )
            return
        try:
            self._tasks_collection().update_one(
                {"_id": task_id},
                {
                    "$set": {
                        "enabled": False,
                        "paused_reason": INVALID_TASK_DOCUMENT_REASON,
                        "updated_at_utc": now_utc,
                    }
                },
            )
        except PyMongoError as exc:
            logger.error(
                "failed to disable invalid scheduled-task document %s: %s", task_id, exc
            )

    def claim_due_task(
        self,
        now: datetime | None = None,
        lease: timedelta | int | float | None = DEFAULT_LEASE,
    ) -> ScheduledTask | None:
        """Atomically claims ONE due task and takes its lease (CAS).

        Algorithm (plan "Claim Semantics" — no double-fire, no drift):

        1. ``find_one`` a due candidate: enabled, unpaused,
           ``next_run_at_utc`` a real date ``$lte`` now (the ``$type``
           guard defeats BSON null matching ``$lte``), lock free or older
           than the lease.
        2. Validate the candidate; an invalid document is disabled with
           ``paused_reason="invalid_task_document"`` and the loop moves on.
        3. ``find_one_and_update`` CAS **filtered on the exact
           ``next_run_at_utc`` value read** (plus the same enabled / lock
           conditions) sets ``locked_at_utc=now``,
           ``last_claimed_for_utc`` and ``current_attempt += 1``. A racing
           loser's filter no longer matches and it gets None.
        4. Recurring schedules advance ``next_run_at`` AT CLAIM from the
           CLAIMED anchor (``compute_next_run(schedule, from_utc=claimed)``
           — chained intervals never drift); once-tasks keep the old
           ``next_run_at`` and rely on the fresh lock for exclusion.

        The candidate loop is bounded at MAX_CLAIM_CANDIDATES so a pile of
        corrupt documents cannot stall the engine tick. Returns the
        post-claim task, or None when nothing is claimable.
        """
        now_utc = _as_utc(now)
        if now_utc is None:
            now_utc = self._time_tool.now_utc()
        lease_delta = _coerce_positive_timedelta(lease, "lease", DEFAULT_LEASE)
        lock_cutoff = now_utc - lease_delta
        lock_clause = self._lock_available_clause(lock_cutoff)

        due_query: dict = {
            "enabled": True,
            "paused_reason": None,
            "next_run_at_utc": {"$type": "date", "$lte": now_utc},
            "$or": lock_clause,
        }
        tasks = self._tasks_collection()
        for _ in range(MAX_CLAIM_CANDIDATES):
            try:
                candidate = tasks.find_one(due_query)
            except PyMongoError as exc:
                logger.error("claim_due_task: due query failed: %s", exc)
                return None
            if candidate is None:
                return None

            task = self._task_from_document(candidate)
            claimed_for = task.next_run_at_utc if task is not None else None
            if task is None or claimed_for is None:
                # Corrupt (or date-less) document: park it and try the next.
                self._disable_invalid_task_document(candidate, now_utc)
                continue

            claim_set: dict = {
                "locked_at_utc": now_utc,
                "last_claimed_for_utc": claimed_for,
                "updated_at_utc": now_utc,
            }
            if isinstance(task.schedule, OnceSchedule):
                # A one-shot keeps its due instant until its terminal
                # outcome disables the task; the fresh lock above is what
                # excludes competing claims.
                pass
            else:
                advanced = compute_next_run(task.schedule, claimed_for)
                if advanced is None:
                    # Recurring schedules always compute a next instant; a
                    # None here means the schedule is unusable — park it.
                    logger.error(
                        "claim_due_task: schedule of task %s produced no next run; disabling",
                        task.id,
                    )
                    self._disable_invalid_task_document(candidate, now_utc)
                    continue
                claim_set["next_run_at_utc"] = advanced

            try:
                claimed_document = tasks.find_one_and_update(
                    {
                        "_id": candidate.get("_id"),
                        "enabled": True,
                        "paused_reason": None,
                        "next_run_at_utc": candidate.get("next_run_at_utc"),
                        "$or": lock_clause,
                    },
                    {"$set": claim_set, "$inc": {"current_attempt": 1}},
                    return_document=ReturnDocument.AFTER,
                )
            except PyMongoError as exc:
                logger.error("claim_due_task: CAS write failed: %s", exc)
                return None
            if claimed_document is None:
                continue  # Lost the race to another worker — next candidate.
            return self._task_from_document(claimed_document)

        logger.warning(
            "claim_due_task: examined %s candidates without a successful claim",
            MAX_CLAIM_CANDIDATES,
        )
        return None

    def sweep_missed(
        self,
        now: datetime | None = None,
        grace: timedelta | int | float | None = DEFAULT_GRACE,
    ) -> list[ScheduledTask]:
        """Sweeps tasks whose window expired beyond the grace period.

        A candidate is enabled, unpaused, UNLOCKED (a held lease — fresh or
        expired — means the claim/lease paths own the task) and has a
        ``next_run_at_utc`` date strictly older than ``now - grace``. Each
        one is transitioned under a CAS on the exact ``next_run_at_utc``
        value read:

        - recurring: re-anchor from NOW (``compute_next_run(schedule,
          from_utc=now)``) so the schedule resumes on the next future
          occurrence;
        - once: disable with ``paused_reason="missed_window_expired"``,
          keeping the missed instant for audit.

        Every swept task also gets ONE ``skipped_missed`` run record at
        attempt=0 (idempotent via the unique runs index). Returns the
        post-sweep task models so the engine can notify their creators.
        """
        now_utc = _as_utc(now)
        if now_utc is None:
            now_utc = self._time_tool.now_utc()
        grace_delta = _coerce_positive_timedelta(grace, "grace", DEFAULT_GRACE)

        try:
            cursor = self._tasks_collection().find(
                {
                    "enabled": True,
                    "paused_reason": None,
                    "next_run_at_utc": {"$type": "date", "$lt": now_utc - grace_delta},
                    "locked_at_utc": None,
                }
            )
            candidates = list(cursor)
        except PyMongoError as exc:
            logger.error("sweep_missed: query failed: %s", exc)
            return []

        swept_tasks: list[ScheduledTask] = []
        for candidate in candidates:
            task = self._task_from_document(candidate)
            if task is None or task.next_run_at_utc is None:
                self._disable_invalid_task_document(candidate, now_utc)
                continue

            set_fields: dict = {"last_status": "skipped_missed", "updated_at_utc": now_utc}
            if isinstance(task.schedule, OnceSchedule):
                set_fields["enabled"] = False
                set_fields["paused_reason"] = MISSED_WINDOW_EXPIRED_REASON
            else:
                re_anchored = compute_next_run(task.schedule, now_utc)
                if re_anchored is None:
                    self._disable_invalid_task_document(candidate, now_utc)
                    continue
                set_fields["next_run_at_utc"] = re_anchored

            try:
                swept_document = self._tasks_collection().find_one_and_update(
                    {
                        "_id": candidate.get("_id"),
                        "enabled": True,
                        "paused_reason": None,
                        "locked_at_utc": None,
                        "next_run_at_utc": candidate.get("next_run_at_utc"),
                    },
                    {"$set": set_fields},
                    return_document=ReturnDocument.AFTER,
                )
            except PyMongoError as exc:
                logger.error(
                    "sweep_missed: CAS write failed for task %s: %s",
                    candidate.get("_id"),
                    exc,
                )
                continue
            if swept_document is None:
                continue  # Raced against a claim (or another sweeper).

            swept_task = self._task_from_document(swept_document)
            if swept_task is None:
                continue
            self.record_skipped_run(
                swept_task,
                scheduled_for_utc=task.next_run_at_utc,
                error_detail="scheduled time older than the grace window",
                finished_at_utc=now_utc,
            )
            swept_tasks.append(swept_task)
        return swept_tasks

    def find_stale_runs(
        self,
        now: datetime | None = None,
        lease: timedelta | int | float | None = DEFAULT_LEASE,
    ) -> list[ScheduledTaskRun]:
        """Lists 'running' runs whose started_at_utc outlived the lease.

        These are the crash markers behind LEASE_EXPIRED recovery: the
        engine finishes them as failed and requeues / terminates the task.
        A 'running' document without a started_at_utc cannot be aged and is
        skipped rather than guessed about.
        """
        now_utc = _as_utc(now)
        if now_utc is None:
            now_utc = self._time_tool.now_utc()
        lease_delta = _coerce_positive_timedelta(lease, "lease", DEFAULT_LEASE)
        try:
            cursor = self._runs_collection().find(
                {
                    "status": "running",
                    "started_at_utc": {"$type": "date", "$lte": now_utc - lease_delta},
                }
            )
            documents = list(cursor)
        except PyMongoError as exc:
            logger.error("find_stale_runs: query failed: %s", exc)
            return []
        stale_runs: list[ScheduledTaskRun] = []
        for document in documents:
            run = self._run_from_document(document)
            if run is not None:
                stale_runs.append(run)
        return stale_runs

    def sweep_expired_leases(
        self,
        now: datetime | None = None,
        lease: timedelta | int | float | None = DEFAULT_LEASE,
    ) -> list[ScheduledTask]:
        """Lists enabled tasks whose lease lock outlived the lease window.

        Deliberately read-only: the ENGINE owns the transition (requeue via
        :meth:`schedule_retry` when retries/grace allow, terminal
        :meth:`pause_task` otherwise) so each expired lock is released
        exactly once, by exactly one winner. Returning the task unchanged
        keeps its ``locked_at_utc`` / ``last_claimed_for_utc`` visible for
        that decision.
        """
        now_utc = _as_utc(now)
        if now_utc is None:
            now_utc = self._time_tool.now_utc()
        lease_delta = _coerce_positive_timedelta(lease, "lease", DEFAULT_LEASE)
        try:
            cursor = self._tasks_collection().find(
                {
                    "enabled": True,
                    "locked_at_utc": {"$type": "date", "$lte": now_utc - lease_delta},
                }
            )
            documents = list(cursor)
        except PyMongoError as exc:
            logger.error("sweep_expired_leases: query failed: %s", exc)
            return []
        expired_tasks: list[ScheduledTask] = []
        for document in documents:
            task = self._task_from_document(document)
            if task is not None:
                expired_tasks.append(task)
        return expired_tasks

    def release_lock(self, task_id: str, lock_value: datetime | None) -> bool:
        """Releases the lease lock via CAS on the exact lock value held.

        Returns True only when THIS caller's lock was cleared; False when
        the task is unknown, the lock was already released or re-taken by
        someone else, or the write fails. ``lock_value`` must be the
        ``locked_at_utc`` read at claim time — releasing a lock nobody
        holds is a bug, so None is rejected.
        """
        if not task_id:
            logger.error("release_lock called without a task_id")
            return False
        lock_utc = _as_utc(lock_value)
        if lock_utc is None:
            logger.error(
                "release_lock requires the locked_at_utc value read at claim time (task %s)",
                task_id,
            )
            return False
        try:
            document = self._tasks_collection().find_one_and_update(
                {"_id": task_id, "locked_at_utc": lock_utc},
                {"$set": {"locked_at_utc": None, "updated_at_utc": self._time_tool.now_utc()}},
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as exc:
            logger.error("release_lock failed for task %s: %s", task_id, exc)
            return False
        return document is not None

    def finalize_task(
        self,
        task_id: str,
        set_fields: dict,
        lock_value: datetime | None,
    ) -> ScheduledTask | None:
        """CAS completion write: applies ``$set`` and unlocks in ONE update.

        The update matches the caller's exact ``locked_at_utc`` (the value
        read at claim time), so success/terminal transitions apply only
        while THIS worker's lease is still the one on the document. When a
        concurrent re-claim (after an expired lease) already replaced the
        lock, the CAS misses, the write is skipped and None is returned —
        the new claimant owns the task now. ``locked_at_utc`` is always
        cleared by this operation on success; pass lock_value=None only for
        already-unlocked documents.
        """
        if not task_id:
            logger.error("finalize_task called without a task_id")
            return None
        filter_query: dict = {"_id": task_id}
        if lock_value is not None:
            filter_query["locked_at_utc"] = lock_value
        try:
            document = self._tasks_collection().find_one_and_update(
                filter_query,
                {
                    "$set": {
                        **set_fields,
                        "locked_at_utc": None,
                        "updated_at_utc": self._time_tool.now_utc(),
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as exc:
            logger.error("finalize_task failed for task %s: %s", task_id, exc)
            return None
        if document is None:
            logger.warning(
                "finalize_task CAS missed for task %s (lock no longer held)", task_id
            )
        return self._task_from_document(document) if document is not None else None

    def schedule_retry(
        self,
        task_id: str,
        retry_at: datetime,
        lock_value: datetime | None,
    ) -> ScheduledTask | None:
        """Requeues a claimed task for a retry and releases its lock atomically.

        One CAS write (filtered on the exact ``locked_at_utc`` held) sets
        ``next_run_at_utc=retry_at`` and clears the lock, so no other
        worker can claim the task in the gap between requeue and release.
        ``current_attempt`` is left untouched — the retry continues the
        attempt chain. Returns the refreshed task, or None when the CAS
        loses, inputs are invalid, or the write fails.
        """
        if not task_id:
            logger.error("schedule_retry called without a task_id")
            return None
        retry_utc = _as_utc(retry_at)
        lock_utc = _as_utc(lock_value)
        if retry_utc is None or lock_utc is None:
            logger.error(
                "schedule_retry requires a retry_at datetime and the lock value held for task %s",
                task_id,
            )
            return None
        try:
            document = self._tasks_collection().find_one_and_update(
                {"_id": task_id, "locked_at_utc": lock_utc},
                {
                    "$set": {
                        "next_run_at_utc": retry_utc,
                        "locked_at_utc": None,
                        "updated_at_utc": self._time_tool.now_utc(),
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as exc:
            logger.error("schedule_retry failed for task %s: %s", task_id, exc)
            return None
        return self._task_from_document(document)

    def pause_task(self, task_id: str, reason: str) -> ScheduledTask | None:
        """Disables a task with a paused_reason and drops any held lease.

        Used for INVALID_INPUT outcomes (invalid document, unknown
        agent_type) and for creators losing admin rights. The lock is
        cleared so a zombie worker's later release/retry CAS simply fails
        instead of resurrecting the task. Returns the refreshed task, or
        None for unknown ids, empty input, or write failures.
        """
        if not task_id or not isinstance(reason, str) or not reason.strip():
            logger.error(
                "pause_task called with task_id=%r reason=%r", task_id, reason
            )
            return None
        try:
            document = self._tasks_collection().find_one_and_update(
                {"_id": task_id},
                {
                    "$set": {
                        "enabled": False,
                        "paused_reason": reason.strip(),
                        "locked_at_utc": None,
                        "updated_at_utc": self._time_tool.now_utc(),
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as exc:
            logger.error("pause_task failed for task %s: %s", task_id, exc)
            return None
        return self._task_from_document(document)

    # -- run history ---------------------------------------------------------
    def list_runs(self, task_id: str, limit: int = RUN_HISTORY_DEFAULT_LIMIT) -> list[ScheduledTaskRun]:
        """Lists a task's runs, newest scheduled-for first, bounded by ``limit``."""
        if not task_id:
            return []
        try:
            cursor = (
                self._runs_collection()
                .find({"task_id": task_id})
                .sort([("scheduled_for_utc", -1), ("attempt", -1)])
                .limit(limit)
            )
            documents = list(cursor)
        except PyMongoError as exc:
            logger.error("failed to list runs for task %s: %s", task_id, exc)
            return []
        runs: list[ScheduledTaskRun] = []
        for document in documents:
            run = self._run_from_document(document)
            if run is not None:
                runs.append(run)
        return runs

    def record_run_start(
        self,
        task: ScheduledTask,
        scheduled_for_utc: datetime,
        attempt: int,
        trigger: str,
        started_at_utc: datetime | None = None,
    ) -> ScheduledTaskRun | None:
        """Inserts a 'running' run document for one attempt of ``task``.

        Returns None when this run was already recorded (unique-index
        DuplicateKeyError — the crash-restart idempotency path), when the
        write fails, or when the inputs are invalid. Callers must treat
        None as "already handled", never as an empty run.
        """
        if not isinstance(task, ScheduledTask):
            logger.error(
                "record_run_start expects a ScheduledTask, got %s", type(task).__name__
            )
            return None
        scheduled_for = _as_utc(scheduled_for_utc)
        if scheduled_for is None:
            logger.error(
                "record_run_start called without a valid scheduled_for_utc for task %s",
                task.id,
            )
            return None
        started = _as_utc(started_at_utc)
        if started is None:
            started = self._time_tool.now_utc()
        try:
            run = ScheduledTaskRun(
                task_id=task.id,
                task_name=task.name,
                scheduled_for_utc=scheduled_for,
                attempt=attempt,
                trigger=trigger,
                status="running",
                started_at_utc=started,
            )
        except ValidationError as exc:
            logger.error("run document failed validation for task %s: %s", task.id, exc)
            return None
        return self._insert_run(run)

    def record_run_finish(
        self,
        run_id: str,
        status: str,
        failure_category: str | None = None,
        error_detail: str | None = None,
        result_excerpt: str | None = None,
        delivered: bool | None = None,
        latency_ms: int | None = None,
        finished_at_utc: datetime | None = None,
    ) -> ScheduledTaskRun | None:
        """Marks a run terminal and returns the refreshed run (None if unknown).

        Optional fields are only written when provided: ``delivered=False``
        is a meaningful value and must be passed explicitly, so None means
        "leave unchanged".
        """
        if not run_id:
            return None
        if status not in get_args(RunStatus):
            logger.error("record_run_finish rejected unknown status %r", status)
            return None
        finished = _as_utc(finished_at_utc)
        if finished is None:
            finished = self._time_tool.now_utc()
        set_fields: dict = {"status": status, "finished_at_utc": finished}
        for field, value in (
            ("failure_category", failure_category),
            ("error_detail", error_detail),
            ("result_excerpt", result_excerpt),
            ("delivered", delivered),
            ("latency_ms", latency_ms),
        ):
            if value is not None:
                set_fields[field] = value
        try:
            document = self._runs_collection().find_one_and_update(
                {"_id": run_id},
                {"$set": set_fields},
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as exc:
            logger.error("failed to finish run %s: %s", run_id, exc)
            return None
        return self._run_from_document(document)

    def record_skipped_run(
        self,
        task: ScheduledTask,
        scheduled_for_utc: datetime,
        error_detail: str | None = None,
        finished_at_utc: datetime | None = None,
    ) -> ScheduledTaskRun | None:
        """Records one idempotent skipped_missed run (attempt=0).

        Written by :meth:`sweep_missed` for a missed window: the run never
        started, so ``started_at_utc`` stays None and the record is
        terminal the moment it exists. ``trigger`` carries the nearest
        literal ("catch_up"): the record is bookkeeping for a window the
        engine found late. Duplicate inserts for the same
        (task_id, scheduled_for_utc, attempt=0) hit the unique index and
        return None — the sweep may safely re-run after a crash.
        """
        if not isinstance(task, ScheduledTask):
            logger.error(
                "record_skipped_run expects a ScheduledTask, got %s", type(task).__name__
            )
            return None
        scheduled_for = _as_utc(scheduled_for_utc)
        if scheduled_for is None:
            logger.error(
                "record_skipped_run called without a valid scheduled_for_utc for task %s",
                task.id,
            )
            return None
        finished = _as_utc(finished_at_utc)
        if finished is None:
            finished = self._time_tool.now_utc()
        try:
            run = ScheduledTaskRun(
                task_id=task.id,
                task_name=task.name,
                scheduled_for_utc=scheduled_for,
                attempt=0,
                trigger="catch_up",
                status="skipped_missed",
                failure_category="MISSED_WINDOW",
                error_detail=error_detail,
                finished_at_utc=finished,
            )
        except ValidationError as exc:
            logger.error("skipped run failed validation for task %s: %s", task.id, exc)
            return None
        return self._insert_run(run)

    def _insert_run(self, run: ScheduledTaskRun) -> ScheduledTaskRun | None:
        """Inserts a run document; DuplicateKeyError means already recorded.

        The unique (task_id, scheduled_for_utc, attempt) index turns a
        retried insert after a crash into a controlled None instead of a
        second run — that is the feature's no-double-fire guarantee.
        Any OTHER database error propagates: a transient write failure must
        be retried, not silently conflated with the idempotent-duplicate
        case (which would drop the occurrence entirely).
        """
        try:
            self._runs_collection().insert_one(run.model_dump(by_alias=True))
        except DuplicateKeyError:
            logger.info(
                "run already recorded for task %s (scheduled_for=%s attempt=%s) — treating as idempotent",
                run.task_id,
                run.scheduled_for_utc,
                run.attempt,
            )
            return None
        return run

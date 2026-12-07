"""Pydantic documents for the scheduled-tasks feature.

Two Mongo collections are described here:

- ``scheduled_tasks`` -> :class:`ScheduledTask` (the durable task definition).
- ``scheduled_task_runs`` -> :class:`ScheduledTaskRun` (per-attempt history).

Time conventions (see ``tools/time.py``):

- Human-facing times are WIB strings, STRICTLY ``YYYY-MM-DD HH:MM`` / ``HH:MM``
  (zero-padded). They are validated here via ``TimeTool.parse_wib_*`` so an
  ambiguous value such as "8:00" can never enter storage.
- Machine-facing times are aware UTC datetimes. pymongo returns NAIVE
  datetimes on read-back (BSON is UTC by definition), so both models re-tag
  naive datetimes as UTC in a model validator — downstream code never has to
  guess a timezone.

Mongo mapping: the python field ``id`` maps to the ``_id`` document key via a
pydantic alias, with ``populate_by_name`` so both spellings are accepted on
construction and ``model_dump(by_alias=True)`` yields a directly insertable
document.
"""


import logging
from datetime import datetime, timezone
from typing import Annotated, ClassVar, Literal, Union
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.application.ai.tools.time import TimeTool


logger = logging.getLogger("uvicorn.error")


# Shared TimeTool instance for the strict WIB validators (stateless helper).
_time_tool = TimeTool()


# Monday=0 .. Sunday=6 — matches datetime.date.weekday().
WEEKDAY_NAMES: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

MAX_NAME_LENGTH = 120
MAX_RESULT_EXCERPT_LENGTH = 500

# Literals shared by store / engine call sites.
AgentType = Literal["main", "research", "code"]
RunStatus = Literal["running", "success", "failed", "skipped_missed"]
RunTrigger = Literal["timer", "catch_up"]
FailureCategory = Literal[
    "AGENT_TIMEOUT",
    "SUBAGENT_FAILURE",
    "INVALID_INPUT",
    # Transient: the fire-time creator-admin re-check could not RUN (DB
    # unavailable). Distinct from a definitive "revoked" outcome so one
    # infra blip can never permanently pause healthy tasks.
    "ADMIN_CHECK_UNAVAILABLE",
    "DELIVERY_FAILURE",
    "MISSED_WINDOW",
    "LEASE_EXPIRED",
]


def _utcnow() -> datetime:
    """Returns the current instant as an aware UTC datetime."""
    return _time_tool.now_utc()


def _ensure_utc(dt: datetime) -> datetime:
    """Returns an aware UTC datetime; naive values are treated as UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class _UTCDateTimeModel(BaseModel):
    """Base document model that canonicalizes naive datetimes to aware UTC.

    pymongo reads datetimes back as naive (UTC by BSON definition). Every
    field listed in ``_DATETIME_FIELDS`` is re-tagged with
    ``timezone.utc`` after validation so a document round-tripped through
    Mongo equals the originally written aware-UTC document.
    """

    model_config = ConfigDict(populate_by_name=True)

    _DATETIME_FIELDS: ClassVar[tuple[str, ...]] = ()

    @model_validator(mode="after")
    def _coerce_naive_datetimes_to_utc(self) -> "_UTCDateTimeModel":
        for field_name in self._DATETIME_FIELDS:
            value = getattr(self, field_name, None)
            if isinstance(value, datetime) and value.tzinfo is None:
                setattr(self, field_name, _ensure_utc(value))
        return self


class OnceSchedule(BaseModel):
    """Fires a single time at a strict 'YYYY-MM-DD HH:MM' WIB wall-clock."""

    type: Literal["once"] = "once"
    run_at_wib: str = Field(
        description="One-shot run time as a strict zero-padded 'YYYY-MM-DD HH:MM' WIB string."
    )

    @field_validator("run_at_wib")
    @classmethod
    def _validate_run_at_wib(cls, value: str) -> str:
        # Raises ValueError (-> ValidationError) for non-strict shapes such as
        # '2026-8-30 08:00', date-only, seconds, or out-of-range components.
        _time_tool.parse_wib_datetime(value)
        return value

    def schedule_display(self) -> str:
        return f"once at {self.run_at_wib} WIB"


class DailySchedule(BaseModel):
    """Fires every day at a strict zero-padded 'HH:MM' WIB time-of-day."""

    type: Literal["daily"] = "daily"
    time_wib: str = Field(
        description="Daily run time as a strict zero-padded 'HH:MM' WIB string."
    )

    @field_validator("time_wib")
    @classmethod
    def _validate_time_wib(cls, value: str) -> str:
        # Raises ValueError (-> ValidationError) for '8:00', '08:0', '24:00'.
        _time_tool.parse_wib_time(value)
        return value

    def schedule_display(self) -> str:
        return f"daily at {self.time_wib} WIB"


class WeeklySchedule(BaseModel):
    """Fires once a week: weekday 0-6 (Monday=0 .. Sunday=6) + 'HH:MM' WIB."""

    type: Literal["weekly"] = "weekly"
    weekday: int = Field(ge=0, le=6, description="0=monday .. 6=sunday (date.weekday() convention).")
    time_wib: str = Field(
        description="Weekly run time as a strict zero-padded 'HH:MM' WIB string."
    )

    @field_validator("time_wib")
    @classmethod
    def _validate_time_wib(cls, value: str) -> str:
        _time_tool.parse_wib_time(value)
        return value

    def schedule_display(self) -> str:
        weekday_name = WEEKDAY_NAMES[self.weekday]
        return f"weekly on {weekday_name} at {self.time_wib} WIB"


class IntervalSchedule(BaseModel):
    """Fires every ``every_minutes`` minutes (anchored at claim time)."""

    type: Literal["interval"] = "interval"
    every_minutes: int = Field(ge=1, description="Spacing between runs in minutes (>= 1).")

    def schedule_display(self) -> str:
        return f"every {self.every_minutes} minutes"


# Discriminated union keyed on the 'type' tag: an unknown tag (e.g. 'monthly')
# fails validation instead of falling through to a guess.
Schedule = Annotated[
    Union[OnceSchedule, DailySchedule, WeeklySchedule, IntervalSchedule],
    Field(discriminator="type"),
]


class ScheduledTask(_UTCDateTimeModel):
    """Durable scheduled-task document (Mongo ``scheduled_tasks``)."""

    id: str = Field(
        default_factory=lambda: uuid4().hex,
        alias="_id",
        description="uuid4 hex document id (Mongo ``_id``).",
    )
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH, description="Human-readable task name.")
    agent_type: AgentType = Field(description="Which agent executes the task: 'main', 'research' or 'code'.")
    instruction: str = Field(
        min_length=1,
        description="Self-contained instruction sent to the agent on every run.",
    )
    created_by: str = Field(
        min_length=1,
        description="WhatsApp number/JID of the creating admin (verified by is_admin at creation and fire time).",
    )
    delivery_target: str | None = Field(
        default=None,
        description="Optional WhatsApp delivery target (e.g. group JID when created from a group; defaults to created_by when omitted).",
    )
    is_self_reminder: bool = Field(
        default=False,
        description="When True, delivers plain reminder text directly to the requester's chat without running AI tools (safe for regular users).",
    )
    created_at_utc: datetime = Field(default_factory=_utcnow, description="Creation instant (aware UTC).")
    updated_at_utc: datetime = Field(default_factory=_utcnow, description="Last update instant (aware UTC).")
    enabled: bool = Field(default=True, description="False once a once-task fired or the task is disabled.")
    schedule: Schedule = Field(description="Recurrence definition (discriminated on 'type').")
    next_run_at_utc: datetime | None = Field(
        default=None,
        description="Next due instant (aware UTC); None means not scheduled to run.",
    )
    last_run_at_utc: datetime | None = Field(default=None, description="Last started instant (aware UTC).")
    last_status: str | None = Field(default=None, description="Status of the most recent run.")
    max_retries: int = Field(default=2, ge=0, description="Retry budget per fire beyond the first attempt.")
    timeout_seconds: int = Field(
        default=900,
        ge=1,
        description="Per-attempt agent execution timeout (engine caps it further).",
    )
    run_count: int = Field(default=0, ge=0, description="Lifetime count of successful runs.")
    current_attempt: int = Field(
        default=0,
        ge=0,
        description="Attempt number within the current fire (0 = idle; >0 while retrying).",
    )
    last_claimed_for_utc: datetime | None = Field(
        default=None,
        description="The due instant this task was last claimed for (aware UTC).",
    )
    locked_at_utc: datetime | None = Field(
        default=None,
        description="CAS lease lock instant (aware UTC); None when unlocked.",
    )
    code_session_id: str | None = Field(
        default=None,
        description="Persisted code-agent session id for resume across runs.",
    )
    paused_reason: str | None = Field(
        default=None,
        description="Why the task is paused (invalid_task_document, creator_no_longer_admin, ...).",
    )

    _DATETIME_FIELDS: ClassVar[tuple[str, ...]] = (
        "created_at_utc",
        "updated_at_utc",
        "next_run_at_utc",
        "last_run_at_utc",
        "last_claimed_for_utc",
        "locked_at_utc",
    )


class ScheduledTaskRun(_UTCDateTimeModel):
    """Per-attempt run history document (Mongo ``scheduled_task_runs``).

    ``attempt`` 0 marks a skipped_missed record; attempts >= 1 are real
    executions. The unique index (task_id, scheduled_for_utc, attempt) makes
    duplicate inserts idempotent.
    """

    id: str = Field(
        default_factory=lambda: uuid4().hex,
        alias="_id",
        description="uuid4 hex document id (Mongo ``_id``).",
    )
    task_id: str = Field(min_length=1, description="Id of the ScheduledTask this run belongs to.")
    task_name: str = Field(min_length=1, description="Task name copied at run time (history stays readable after deletes).")
    scheduled_for_utc: datetime = Field(description="The due instant this run was scheduled for (aware UTC).")
    attempt: int = Field(
        ge=0,
        description="0 = skipped_missed record; >= 1 = real execution attempts.",
    )
    trigger: RunTrigger = Field(description="'timer' when on time, 'catch_up' when firing within the grace window late.")
    started_at_utc: datetime | None = Field(default=None, description="Execution start instant (aware UTC).")
    finished_at_utc: datetime | None = Field(default=None, description="Terminal outcome instant (aware UTC).")
    status: RunStatus = Field(description="Lifecycle status of this run record.")
    failure_category: FailureCategory | None = Field(
        default=None,
        description="Taxonomy of the failure, if status is 'failed' or 'skipped_missed'.",
    )
    error_detail: str | None = Field(default=None, description="Short human-readable error cause.")
    result_excerpt: str | None = Field(
        default=None,
        description="Leading excerpt of the agent result (truncated to 500 chars).",
    )
    delivered: bool = Field(default=False, description="Whether the result was delivered to the creating admin.")
    latency_ms: int | None = Field(default=None, description="Agent execution wall time in milliseconds.")

    _DATETIME_FIELDS: ClassVar[tuple[str, ...]] = (
        "scheduled_for_utc",
        "started_at_utc",
        "finished_at_utc",
    )

    @field_validator("result_excerpt")
    @classmethod
    def _truncate_result_excerpt(cls, value: str | None) -> str | None:
        # An excerpt must never blow up the run document; over-long input is
        # truncated rather than rejected so the history row is still written.
        if isinstance(value, str) and len(value) > MAX_RESULT_EXCERPT_LENGTH:
            return value[:MAX_RESULT_EXCERPT_LENGTH]
        return value

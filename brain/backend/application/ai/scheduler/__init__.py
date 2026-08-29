"""Scheduled-tasks package: admin-scheduled AI jobs for the WhatsApp agent.

Import contract (circular-import guard):

- This ``__init__`` exports the pydantic models from ``models`` and the
  persistence surface from ``store`` (``SchedulerStore`` +
  ``compute_next_run``).
- The asyncio engine is NEVER exported here: the engine imports the agents,
  the agents import the tools, and the tools import this package — importing
  the engine from the package root would close that cycle. Load it by its
  full path instead:
  ``from backend.application.ai.scheduler.engine import SchedulerEngine``.
"""


from backend.application.ai.scheduler.models import (
    WEEKDAY_NAMES,
    DailySchedule,
    IntervalSchedule,
    OnceSchedule,
    Schedule,
    ScheduledTask,
    ScheduledTaskRun,
    WeeklySchedule,
)
from backend.application.ai.scheduler.store import SchedulerStore, compute_next_run


__all__ = [
    "WEEKDAY_NAMES",
    "DailySchedule",
    "IntervalSchedule",
    "OnceSchedule",
    "Schedule",
    "ScheduledTask",
    "ScheduledTaskRun",
    "SchedulerStore",
    "WeeklySchedule",
    "compute_next_run",
]

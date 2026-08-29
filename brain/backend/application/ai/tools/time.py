"""Time helpers for the agent tools.

Legacy behavior: `TimeTool.current_time()` returns a naive local timestamp
string and must stay byte-identical (existing callers depend on it).

Scheduled-task additions: all human-facing times are WIB (Asia/Jakarta,
fixed UTC+7) while storage stays canonical UTC. Parsing is STRICT — only
zero-padded `YYYY-MM-DD HH:MM` / `HH:MM` strings are accepted, enforced by
a regex pre-check before strptime — so ambiguous input such as "8:00" is
rejected instead of guessed.
"""


import re
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo


# WIB (Waktu Indonesia Barat) is a fixed UTC+7 offset with no daylight saving.
WIB_TZ = ZoneInfo("Asia/Jakarta")

# Human-facing WIB formats (strict, zero-padded).
WIB_DATETIME_FORMAT = "%Y-%m-%d %H:%M"
WIB_TIME_FORMAT = "%H:%M"

# Strict shape pre-checks: exactly 4-2-2 digits date + 2-2 digits clock.
WIB_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
WIB_TIME_RE = re.compile(r"^\d{2}:\d{2}$")

WIB_SUFFIX = " WIB"


class TimeTool:
    def __init__(self):
        pass

    def current_time(self) -> str:
        """Returns the current time as a string. some tools include the current time in their query,
        so don't use the system time directly in the agent's response to avoid confusion."""
        time_humanize_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return time_humanize_now

    def current_time_wib(self) -> str:
        """Returns the current time in WIB (Asia/Jakarta, UTC+7) as 'YYYY-MM-DD HH:MM WIB'."""
        return self.format_wib(self.now_utc())

    def now_utc(self) -> datetime:
        """Returns the current instant as a timezone-aware UTC datetime (canonical storage form)."""
        return datetime.now(timezone.utc)

    def now_wib(self) -> datetime:
        """Returns the current instant as a timezone-aware WIB (Asia/Jakarta) datetime."""
        return datetime.now(WIB_TZ)

    def format_wib(self, dt: datetime) -> str:
        """Formats a datetime as a human-facing 'YYYY-MM-DD HH:MM WIB' string.

        Naive datetimes are treated as UTC (the canonical storage form); aware
        datetimes are converted from their own zone first.
        """
        if not isinstance(dt, datetime):
            raise ValueError(f"format_wib expects a datetime, got {type(dt).__name__}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(WIB_TZ).strftime(WIB_DATETIME_FORMAT) + WIB_SUFFIX

    def parse_wib_datetime(self, value: str) -> datetime:
        """Parses a strict 'YYYY-MM-DD HH:MM' WIB wall-clock string into an aware UTC datetime.

        Raises ValueError for anything that is not exactly that shape (e.g.
        '8:00', date-only, seconds, '24:00') or has out-of-range components.
        """
        if not isinstance(value, str) or not WIB_DATETIME_RE.match(value):
            raise ValueError(
                f"Invalid WIB datetime {value!r}: expected 'YYYY-MM-DD HH:MM' "
                f"(zero-padded, e.g. '2026-08-30 08:00')"
            )
        try:
            naive = datetime.strptime(value, WIB_DATETIME_FORMAT)
        except ValueError as exc:
            raise ValueError(f"Invalid WIB datetime {value!r}: {exc}") from exc
        return naive.replace(tzinfo=WIB_TZ).astimezone(timezone.utc)

    def parse_wib_time(self, value: str) -> time:
        """Parses a strict zero-padded 'HH:MM' WIB time-of-day string into a datetime.time.

        Raises ValueError for anything that is not exactly that shape (e.g.
        '8:00', '08:0') or has out-of-range hour/minute values.
        """
        if not isinstance(value, str) or not WIB_TIME_RE.match(value):
            raise ValueError(
                f"Invalid WIB time {value!r}: expected 'HH:MM' "
                f"(zero-padded, e.g. '08:00')"
            )
        try:
            return datetime.strptime(value, WIB_TIME_FORMAT).time()
        except ValueError as exc:
            raise ValueError(f"Invalid WIB time {value!r}: {exc}") from exc

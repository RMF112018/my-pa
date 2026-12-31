"""The record that every sync of the owner's calendar leaves, also one that changed nothing.

Owner, 2026-12-31. An assistant outside My PA reads the calendar and enters the meetings, so My PA
cannot see whether it ran. After each run it writes one small file. This says what the last one of
the night is worth to the daily start: when it came, or why the calendar is not known to be
current. The record is the assistant's claim, and no proof that every meeting is right.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from my_pa.domain.reports.daily_brief import ZONE, DailyBriefHold, strict_json
from my_pa.domain.reports.daily_start import SourceState

__all__ = ["ENDING", "MOST_BYTES", "SCHEMA", "judge", "nothing_received", "record_names"]

#: Another ending is another program's file, not a record.
ENDING: Final = ".json"
SCHEMA: Final = "tbr-calendar-sync/1.0"
#: A record has ten short fields.
MOST_BYTES: Final = 4 * 1024
_COUNTS: Final = ("read", "added", "changed", "cancelled", "failed")
_FIELDS: Final = frozenset(
    ["schema", "started_at", "finished_at", "first_day", "last_day", *_COUNTS, "complete"]
)
_DAY: Final = re.compile(r"\d{4}-\d\d-\d\d")
#: The assistant's clock may be this much ahead of My PA's.
_CLOCK: Final = timedelta(minutes=5)


def record_names(day: date) -> str:
    """How the names of a day's records begin; the time and `ENDING` follow."""
    return f"SYNC-{day.isoformat()}-"


def nothing_received(now: datetime) -> SourceState:
    return SourceState("calendar", now, problem="none")


def judge(data: bytes, *, received: datetime, day: date, now: datetime) -> SourceState:
    """The night's last record. `received` is My PA's own time, never the record's."""

    def not_good(problem: str) -> SourceState:
        return SourceState("calendar", now, through=received, problem=problem)

    midnight = datetime.combine(day, time(0), tzinfo=ZONE)
    try:
        said = _read(data)
    except (DailyBriefHold, ValueError):
        return not_good("unreadable")
    started, finished = said["started_at"], said["finished_at"]
    if received < midnight or not midnight <= started <= finished <= received + _CLOCK:
        return not_good("times")
    if said["complete"] is not True or said["failed"]:
        return not_good("partial")
    if not said["first_day"] <= day <= said["last_day"]:
        return not_good("days")
    if not said["read"]:
        # More likely a lost login than an owner without any meeting.
        return not_good("empty")
    # When it ended is what the reader wants to know: a record can be filed much later. The
    # arrival decides above what counts, and here only corrects a clock that is ahead.
    ended = min(finished, received)
    covers = (said["first_day"].isoformat(), said["last_day"].isoformat())
    return SourceState("calendar", now, through=ended, covers=covers)


def _read(data: bytes) -> dict[str, Any]:
    said = strict_json(data, "unreadable")
    if not isinstance(said, dict) or set(said) != _FIELDS or said["schema"] != SCHEMA:
        raise ValueError("fields")
    if type(said["complete"]) is not bool:
        raise ValueError("complete")
    if any(type(said[name]) is not int or said[name] < 0 for name in _COUNTS):
        raise ValueError("counts")
    days = {name: _day(said[name]) for name in ("first_day", "last_day")}
    if days["first_day"] > days["last_day"]:
        raise ValueError("days")
    return said | days | {name: _moment(said[name]) for name in ("started_at", "finished_at")}


def _day(value: object) -> date:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise ValueError("day")
    return date.fromisoformat(value)


def _moment(value: object) -> datetime:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        raise ValueError("moment")
    return moment

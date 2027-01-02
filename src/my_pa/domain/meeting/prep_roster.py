"""MPI-DDEP D2: which Meetings need a prep, from one complete native roster.

Pure domain: nothing here persists, reads a clock or reaches a source.

My PA is the authority for an occurrence (owner decision R02, 2026-12-26). A
`RosterReceipt` proves one whole read of `meetings.list`, and `classify` gives
every row of it exactly one disposition, so the counts always add up to the
roster. Google Calendar only monitors: a late, failed or missing copy is a note,
and only a copy that names the exact Meeting and contradicts it *after* the
native row last changed holds that one Meeting. A title and time that match are
never an identity.

An absent or unreadable source is never a cancellation.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from functools import cache
from types import MappingProxyType
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from my_pa.domain.common.time import NaiveDatetimeError, ensure_utc
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.schedule.scenario.standard_calendar import (
    FIRST_HOLIDAY_YEAR,
    LAST_HOLIDAY_YEAR,
    federal_holidays,
)

__all__ = [
    "BRIEFING_UNTIL",
    "EVENING",
    "CalendarCopy",
    "CalendarNote",
    "CalendarObservation",
    "CalendarState",
    "Disposition",
    "EligibilityRules",
    "ExclusionMatch",
    "Ownership",
    "RosterEntry",
    "RosterPage",
    "RosterReceipt",
    "SourceUnavailableError",
    "calendar_notes",
    "classify",
    "evening_before",
    "exclusion_matches",
    "fit_backward",
    "fit_forward",
    "is_business_day",
    "is_open",
    "roster_receipt",
    "within_business_days",
]


# ---------------------------------------------------------------- business time


@cache
def _observed_holidays(year: int) -> frozenset[date]:
    # New Year's Day of the next year can be observed on this year's 31 December.
    years = (y for y in (year, year + 1) if FIRST_HOLIDAY_YEAR <= y <= LAST_HOLIDAY_YEAR)
    return frozenset(item.observed for y in years for item in federal_holidays(y))


def is_business_day(day: date) -> bool:
    """Monday to Friday and not an observed US federal holiday."""
    return day.weekday() < 5 and day not in _observed_holidays(day.year)


#: The researchers belong to the daily briefing until then, or until it is done.
BRIEFING_UNTIL: Final = time(6, 45)


#: The work on early Meetings begins then, on the evening before.
EVENING: Final = time(22, 0)


def _open_from(day: date, zone: ZoneInfo) -> datetime | None:
    """From when on a day preps may be worked on and written; `None`: not at all.

    The one exception to a quiet weekend (the owner, 2027-01-02): the Sunday evening before a
    Monday that is a business day."""
    if is_business_day(day):
        return _midnight(day, zone)
    if day.weekday() == 6 and is_business_day(day + timedelta(days=1)):
        return datetime.combine(day, EVENING, zone).astimezone(UTC)
    return None


def is_open(at: datetime, zone: ZoneInfo) -> bool:
    """Whether preps may be worked on and written in this moment."""
    since = _open_from(at.astimezone(zone).date(), zone)
    return since is not None and since <= at


def evening_before(start_at: datetime, at: time, zone: ZoneInfo) -> datetime:
    """`at` on the last evening before the local day of `start_at` that is open then."""
    day = ensure_utc(start_at).astimezone(zone).date() - timedelta(days=1)
    while not is_open(evening := datetime.combine(day, at, zone).astimezone(UTC), zone):
        day -= timedelta(days=1)
    return evening


def _local_dates(start: datetime, end: datetime, zone: ZoneInfo) -> list[date]:
    """The local dates the half-open span `[start, end)` touches, latest first."""
    first = start.astimezone(zone).date()
    last = max(start, end - timedelta(microseconds=1)).astimezone(zone).date()
    return [last - timedelta(days=n) for n in range((last - first).days + 1)]


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)


def _closed_day(start: datetime, work: timedelta, zone: ZoneInfo) -> date | None:
    """The latest closed day that work begun at `start` touches, its last moment included:
    the result is written then, and nothing is written on a closed day. A Sunday is closed for
    work that begins before its evening (`_open_from`)."""
    end = start + work
    days = [end.astimezone(zone).date(), *_local_dates(start, end, zone)]
    return next((day for day in days if not _takes(day, start, zone)), None)


def _takes(day: date, start: datetime, zone: ZoneInfo) -> bool:
    since = _open_from(day, zone)
    # A business day takes what runs into it from the day before.
    return since is not None and (is_business_day(day) or since <= start)


def within_business_days(start: datetime, work: timedelta, zone: ZoneInfo) -> bool:
    """Whether work begun at `start` stays on business days and can be written at its end.
    Any hour counts."""
    return _closed_day(start, work, zone) is None


def fit_backward(end: datetime, work: timedelta, zone: ZoneInfo) -> datetime:
    """The latest start that finishes `work` by `end` without touching an excluded day.
    Before such a day it ends a minute early, because midnight is already too late.

    The arithmetic is on UTC instants, so an hour is an hour across a DST change.
    """
    end = ensure_utc(end)
    while True:
        start = end - work
        closed = _closed_day(start, work, zone)
        if closed is None:
            return start
        end = _midnight(closed, zone) - timedelta(minutes=1)


def fit_forward(start: datetime, work: timedelta, zone: ZoneInfo) -> datetime:
    """The earliest start from `start` on that keeps `work` on business days."""
    start = ensure_utc(start)
    while True:
        closed = _closed_day(start, work, zone)
        if closed is None:
            return start
        evening = _open_from(closed, zone)
        start = evening or _midnight(closed + timedelta(days=1), zone)


# ----------------------------------------------------------------------- roster


class SourceUnavailableError(Exception):
    """A source could not be read. Never a statement about the Meeting."""


@dataclass(frozen=True, slots=True)
class RosterEntry:
    """What `meetings.list` says about one occurrence. The text is never repeated in a log."""

    meeting_id: str
    version: int
    status: MeetingStatus
    title: str = field(repr=False)
    start_at: datetime
    end_at: datetime | None
    timezone_name: str
    updated_at: datetime
    meeting_series_id: str | None = None
    series_title: str | None = field(default=None, repr=False)

    def schedule_digest(self) -> str:
        """Identity of when it happens; a changed title or prep does not move it."""
        end = "" if self.end_at is None else self.end_at.isoformat()
        raw = "\x1f".join((self.start_at.isoformat(), end, self.timezone_name))
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class RosterPage:
    entries: tuple[RosterEntry, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class RosterReceipt:
    """One read of the roster: what was asked, how it ended and what it held.

    `complete` needs a last page that said there is no other, and no Meeting
    returned twice (the roster moved while it was being read).
    """

    window_from: datetime
    window_until: datetime
    observed_at: datetime
    pages: int
    terminal: bool
    entries: tuple[RosterEntry, ...]
    repeated_ids: frozenset[str]
    digest: str

    @property
    def complete(self) -> bool:
        return self.terminal and not self.repeated_ids


def roster_receipt(
    pages: Sequence[RosterPage],
    *,
    window_from: datetime,
    window_until: datetime,
    observed_at: datetime,
) -> RosterReceipt:
    rows = [entry for page in pages for entry in page.entries]
    seen = Counter(entry.meeting_id for entry in rows)
    unique = {entry.meeting_id: entry for entry in rows}
    lines = sorted(
        f"{e.meeting_id}\x1f{e.version}\x1f{e.status.value}\x1f{e.schedule_digest()}"
        for e in unique.values()
    )
    return RosterReceipt(
        window_from=ensure_utc(window_from),
        window_until=ensure_utc(window_until),
        observed_at=ensure_utc(observed_at),
        pages=len(pages),
        terminal=bool(pages) and not pages[-1].has_more,
        entries=tuple(unique.values()),
        repeated_ids=frozenset(key for key, count in seen.items() if count > 1),
        digest=hashlib.sha256("\n".join(lines).encode()).hexdigest(),
    )


# ------------------------------------------------------------------ eligibility


class Disposition(StrEnum):
    """The one answer `classify` gives per occurrence."""

    ELIGIBLE = "eligible"
    # Not prepared.
    CANCELLED = "cancelled"
    STARTED = "started"
    ALL_DAY = "all_day"
    EXCLUDED = "excluded"
    EXCLUDED_ON_DATE = "excluded_on_date"
    NON_BUSINESS_DAY = "non_business_day"
    #: Its series is not one of those that the dispatcher was given.
    NOT_ENROLLED = "not_enrolled"
    # Held: something has to be settled first.
    HELD_INVALID_TIME = "held_invalid_time"
    HELD_DUPLICATE = "held_duplicate"
    HELD_CALENDAR_CONFLICT = "held_calendar_conflict"

    @property
    def held(self) -> bool:
        return self.value.startswith("held_")


_SPACE: Final = re.compile(r"\s+")
#: "Canceled: X", "[CANCELLED] X", "Cancelled - X"; not "Cancelled orders review".
_CANCEL_PREFIX: Final = re.compile(
    r"\A\s*(?:\[\s*cancell?ed\s*\]|\(\s*cancell?ed\s*\)|cancell?ed\s*(?::|\s[-\u2013\u2014]\s))",
    re.IGNORECASE,
)


def _flat(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


@dataclass(frozen=True, slots=True)
class EligibilityRules:
    """The standing exclusions. Text is compared exactly once whitespace is collapsed.

    A series is best named by its id, which a new title does not change. The names are of
    real Meetings, so they are configuration and have no default: an integration that
    forgets them fails to start instead of preparing them.
    """

    excluded_series_titles: frozenset[str] = field(repr=False)
    excluded_titles: frozenset[str] = field(repr=False)
    zone: ZoneInfo = field(default_factory=lambda: ZoneInfo("America/New_York"))
    #: (local date, Meeting id): applies to that date only, and then has expired.
    excluded_on: frozenset[tuple[date, str]] = frozenset()
    excluded_series_ids: frozenset[str] = frozenset()
    #: The only series that are prepared. `None`: every one that no rule leaves out, as the
    #: report-only step counts them. An empty set prepares nothing.
    enrolled_series_ids: frozenset[str] | None = None
    #: Meetings that were begun while their series was enrolled. They are finished.
    begun_meeting_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Ownership:
    """What the immutable notebook step has now. Everything else is the older step's."""

    #: Their check passed and still holds.
    series: frozenset[str] = frozenset()
    #: Work on them began under such a check, so they are finished whatever became of it.
    begun: frozenset[str] = frozenset()

    def has(self, meeting_id: str, series_id: str | None) -> bool:
        return series_id in self.series or meeting_id in self.begun


@dataclass(frozen=True, slots=True)
class ExclusionMatch:
    """What one exclusion rule finds in a roster. It never says which rule by name."""

    #: `title`, `series_title`, `series_id` or `on_date`.
    kind: str
    #: Which one of its kind, counted from 1 in alphabetical order.
    position: int
    occurrences: int
    #: Different series among them; the occurrences that are in none count as one more.
    series: int

    @property
    def unmatched(self) -> bool:
        """Misspelt, or just not due: names are compared exactly, so it excludes nothing."""
        return self.occurrences == 0

    @property
    def ambiguous(self) -> bool:
        """A name that several series carry. It excludes them all; an id would name one."""
        return self.series > 1


def exclusion_matches(
    entries: Iterable[RosterEntry], rules: EligibilityRules, now: datetime
) -> tuple[ExclusionMatch, ...]:
    """Each rule once. Every occurrence counts, cancelled ones too. A dated rule whose
    date has passed is left out: it has done its work."""
    rows = tuple(entries)
    today = now.astimezone(rules.zone).date()
    found = {
        "title": [
            [entry for entry in rows if _flat(entry.title) == title]
            for title in sorted(rules.excluded_titles)
        ],
        "series_title": [
            [entry for entry in rows if _series(entry) == title]
            for title in sorted(rules.excluded_series_titles)
        ],
        "series_id": [
            [entry for entry in rows if entry.meeting_series_id == series_id]
            for series_id in sorted(rules.excluded_series_ids)
        ],
        "on_date": [
            [entry for entry in rows if _on_date(entry, rules.zone, on)]
            for on in sorted(rules.excluded_on)
            if on[0] >= today
        ],
    }
    return tuple(
        ExclusionMatch(kind, n, len(carry), len({entry.meeting_series_id for entry in carry}))
        for kind, matches in found.items()
        for n, carry in enumerate(matches, start=1)
    )


def _series(entry: RosterEntry) -> str | None:
    return None if entry.series_title is None else _flat(entry.series_title)


def _on_date(entry: RosterEntry, zone: ZoneInfo, on: tuple[date, str]) -> bool:
    # An invalid time is held under its own reason, so its date is never asked for.
    aware = entry.start_at.tzinfo is not None
    return aware and (entry.start_at.astimezone(zone).date(), entry.meeting_id) == on


def _is_all_day(entry: RosterEntry, zone: ZoneInfo) -> bool:
    if entry.end_at is None:
        return False
    start, end = entry.start_at.astimezone(zone), entry.end_at.astimezone(zone)
    return start.time() == end.time() == time(0) and end.date() > start.date()


def _one(entry: RosterEntry, rules: EligibilityRules, now: datetime) -> Disposition:
    if entry.status is MeetingStatus.CANCELLED or _CANCEL_PREFIX.match(entry.title):
        return Disposition.CANCELLED
    try:
        start = ensure_utc(entry.start_at)
        end = None if entry.end_at is None else ensure_utc(entry.end_at)
        zone = ZoneInfo(entry.timezone_name)
    except (NaiveDatetimeError, ZoneInfoNotFoundError, ValueError):
        return Disposition.HELD_INVALID_TIME
    if end is not None and end <= start:
        return Disposition.HELD_INVALID_TIME
    if start <= now:
        return Disposition.STARTED
    local = start.astimezone(rules.zone).date()
    title = _flat(entry.title)
    if (
        title in rules.excluded_titles
        or _series(entry) in rules.excluded_series_titles
        or entry.meeting_series_id in rules.excluded_series_ids
    ):
        return Disposition.EXCLUDED
    if (local, entry.meeting_id) in rules.excluded_on:
        return Disposition.EXCLUDED_ON_DATE
    if (
        rules.enrolled_series_ids is not None
        and entry.meeting_series_id not in rules.enrolled_series_ids
        and entry.meeting_id not in rules.begun_meeting_ids
    ):
        return Disposition.NOT_ENROLLED
    if _is_all_day(entry, zone):
        return Disposition.ALL_DAY
    if not is_business_day(local):
        return Disposition.NON_BUSINESS_DAY
    return Disposition.ELIGIBLE


def classify(
    entries: Iterable[RosterEntry],
    rules: EligibilityRules,
    now: datetime,
    *,
    calendar_conflicts: frozenset[str] = frozenset(),
) -> Mapping[str, Disposition]:
    """Every occurrence's disposition, by Meeting id."""
    rows = tuple(entries)
    found = {entry.meeting_id: _one(entry, rules, now) for entry in rows}
    same: dict[tuple[object, ...], list[str]] = defaultdict(list)
    for entry in rows:
        if found[entry.meeting_id] is Disposition.ELIGIBLE:
            key = (_flat(entry.title), entry.start_at, entry.end_at, entry.meeting_series_id)
            same[key].append(entry.meeting_id)
    for ids in same.values():
        if len(ids) > 1:
            found.update(dict.fromkeys(ids, Disposition.HELD_DUPLICATE))
    for meeting_id in calendar_conflicts:
        if found.get(meeting_id) is Disposition.ELIGIBLE:
            found[meeting_id] = Disposition.HELD_CALENDAR_CONFLICT
    return MappingProxyType(found)


# ------------------------------------------------------ the calendar as a monitor


class CalendarState(StrEnum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class CalendarCopy:
    """One Google event. `meeting_id` is the exact id it carries, never a guess."""

    meeting_id: str | None
    start_at: datetime
    cancelled: bool
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CalendarObservation:
    state: CalendarState
    copies: tuple[CalendarCopy, ...] = ()


class CalendarNote(StrEnum):
    UNAVAILABLE = "calendar_unavailable"
    INCOMPLETE = "calendar_incomplete"
    UNIDENTIFIED = "copy_without_meeting_id"
    MISSING = "copy_missing"
    LAGGING = "copy_lagging"
    REPEATED = "copy_repeated"
    CONFLICT = "copy_contradicts_native"


def calendar_notes(
    entries: Iterable[RosterEntry], seen: CalendarObservation
) -> tuple[tuple[str | None, CalendarNote], ...]:
    """The discrepancies, each with the Meeting it is about. Only `CONFLICT` blocks."""
    notes: list[tuple[str | None, CalendarNote]] = []
    if seen.state is CalendarState.UNAVAILABLE:
        return ((None, CalendarNote.UNAVAILABLE),)
    if seen.state is CalendarState.INCOMPLETE:
        notes.append((None, CalendarNote.INCOMPLETE))
    by_id: dict[str, list[CalendarCopy]] = defaultdict(list)
    for copy in seen.copies:
        if copy.meeting_id is None:
            notes.append((None, CalendarNote.UNIDENTIFIED))
        else:
            by_id[copy.meeting_id].append(copy)
    for entry in entries:
        copies = by_id.get(entry.meeting_id, [])
        cancelled = entry.status is MeetingStatus.CANCELLED
        if not copies:
            if seen.state is CalendarState.COMPLETE and not cancelled:
                notes.append((entry.meeting_id, CalendarNote.MISSING))
            continue
        if len(copies) > 1:
            notes.append((entry.meeting_id, CalendarNote.REPEATED))
        differing = [c for c in copies if c.start_at != entry.start_at or c.cancelled != cancelled]
        if any(copy.updated_at > entry.updated_at for copy in differing):
            notes.append((entry.meeting_id, CalendarNote.CONFLICT))
        elif differing:
            notes.append((entry.meeting_id, CalendarNote.LAGGING))
    return tuple(notes)

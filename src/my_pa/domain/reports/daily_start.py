"""When the day's briefing may start, and which wake stands for which stage.

The briefing's tasks do not run at a fixed time. After the 2:00 a.m. e-mail sync, from 3:00
a.m. on, My PA looks every minute whether anything is still missing or pending, and writes one
create-only `START.json` into the day's folder:

* **CONFIRMED** -- two looks in a row found every source current and nothing pending (`unmet`).
  The cutoff is the moment of the second one, right before the message goes out: what that look
  saw is before it, and nothing later is.
* **NOT_CONFIRMED** -- the latest time, 4:00 a.m., came first. The cutoff is 4:00 and the
  limitations say what is missing. The day still starts; its briefing is a limited one.

Both times are settings (`Window`) and stand in the file. The later limits follow from it: the
lanes have 40 minutes, the notebook is due 90 minutes after the cutoff, and 2 hours 45 minutes
after the latest start the day is over (`daily_brief.times_of`). A day whose researchers were not
asked 90 minutes before that end is not begun any more: somebody is told instead (`last_call`).

Three stages follow, each woken by a message of its own when the files of the one before
are there: the six research lanes, the synthesis, the briefing. The files of the day's
folder say what happened; a message is only a hint. It carries a random code that stands in
the stage's own wake file and grants nothing.

Pure: no clock, no database, no mail.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any, Final, NoReturn

from my_pa.domain.reports.daily_brief import (
    LANES,
    ZONE,
    DailyBriefHold,
    DayTimes,
    canonical,
    is_operating_day,
    strict_json,
    times_of,
)

__all__ = [
    "BRIEFING_SUBJECT",
    "CAPTURE_SLACK",
    "MAY_BE_MISSING",
    "START_NAME",
    "WINDOW",
    "SourceState",
    "Stage",
    "Start",
    "Wake",
    "Window",
    "check_noted",
    "check_started",
    "clear",
    "decide_start",
    "expected_sync",
    "is_over",
    "last_call",
    "may_start",
    "previous_operating_day",
    "read_start",
    "read_wake",
    "results_of",
    "roles_of",
    "stage_ready",
    "start_document",
    "taken_name",
    "unmet",
    "wake_document",
    "wake_name",
]

START_NAME: Final = "START.json"
START_SCHEMA: Final = "tbr-daily-start/1.2"
WAKE_SCHEMA: Final = "tbr-daily-wake/1.0"

_SYNC: Final = time(2, 0)
#: The capture ends within a few minutes of the sync's start, not on the second.
CAPTURE_SLACK: Final = timedelta(minutes=10)
#: What the work needs from the research message to the notebook.
_WORK: Final = timedelta(minutes=90)
_CODE: Final = re.compile(r"[A-Za-z0-9_-]{16,128}")
_FIELDS: Final = frozenset(
    [
        *("schema", "operating_date", "state", "earliest", "latest"),
        *("cutoff_at", "sources", "limitations", "notes"),
    ]
)
_WAKE_FIELDS: Final = frozenset(
    ["schema", "operating_date", "stage", "code", "offered_at", "cutoff_at", "missing"]
)


def _at(day: date, moment: time) -> datetime:
    return datetime.combine(day, moment, tzinfo=ZONE).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Window:
    """From when on My PA may start the day, and when it starts it in any case (New York)."""

    earliest: time = time(3, 0)
    latest: time = time(4, 0)

    def __post_init__(self) -> None:
        if any(one.second or one.microsecond or one.tzinfo for one in (self.earliest, self.latest)):
            raise ValueError("the start's times are whole minutes in New York")
        # Room for the sync before it, and for the work before the owner's morning after it.
        if not time(2, 15) <= self.earliest < self.latest <= time(5, 0):
            raise ValueError("the start lies between 2:15 and 5:00 a.m., the earliest time first")


#: The owner's two times, 3:00 and 4:00 a.m.
WINDOW: Final = Window()


def expected_sync(day: date) -> datetime:
    return _at(day, _SYNC)


def last_call(day: date, window: Window) -> datetime:
    """From then on the research is not asked any more: the notebook could not be made in time."""
    latest = _at(day, window.latest)
    return times_of(latest, latest).recovery_stops - _WORK


def previous_operating_day(day: date) -> date:
    before = day - timedelta(days=1)
    while not is_operating_day(before):
        before -= timedelta(days=1)
    return before


# --- the check ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceState:
    """What My PA's own records say of one family.

    Sources: `mail`, `calendar`, `measures`. What has arrived and is not done
    (`application.daily_open_work`): `files`, `attachments`, `transcripts`, `handwriting`, `work`.
    """

    family: str
    #: The start of the oldest "latest finished look" among its sources; `None`: never looked.
    looked_at: datetime | None
    #: Whether every one of those looks ended `completed`.
    completed: bool = True
    #: Files that were still being written when last seen.
    unsettled: int = 0
    #: Mail: covered without a gap from the previous operating day's cutoff up to here.
    #: Calendar and measures: when the newest one was made.
    through: datetime | None = None
    #: Read, but not yet in use (calendar publications not applied); or not done.
    waiting: int = 0
    #: Counted and not waited for: work stuck since an earlier day, mail without its files.
    noted: int = 0
    #: Files that came since the previous operating day's sync and that My PA could not take:
    #: refused and not replaced since, or too large.
    refused: int = 0
    #: My PA has no source for it, and the owner lets days be confirmed without it. For the
    #: calendar `through` is then when the last new meeting was entered, and `completed` whether
    #: that could be read.
    excluded: bool = False
    #: Calendar: why the sync's last record of this night does not show it current; and the
    #: first and last day that a good one covers.
    problem: str | None = None
    covers: tuple[str, str] | None = None


#: What the owner may let a day be confirmed without. Never the mail.
MAY_BE_MISSING: Final = frozenset({"calendar", "measures"})

_NAMES: Final = {"mail": "E-mail", "calendar": "The calendar", "measures": "The project reports"}
#: For what has arrived: its name, and what is said of one or of more that are not done.
_OPEN: Final = {
    "files": ("Files", "upload was", "uploads were", "still being stored"),
    "attachments": (
        "E-mail attachments",
        "message's files were",
        "messages' files were",
        "still arriving",
    ),
    "transcripts": (
        "Meeting records",
        "new transcript was",
        "new transcripts were",
        "not yet part of a meeting",
    ),
    "handwriting": ("Handwriting", "notebook was", "notebooks were", "not yet read"),
    "work": ("My PA's own work", "job was", "jobs were", "not finished"),
}


#: What is wrong with the calendar sync's last record of the night (`daily_calendar_sync`).
_SYNC_PROBLEMS: Final = {
    "none": "no record of a sync of this night was received",
    "unreadable": "the record of the last sync could not be read",
    "times": "the times in the last sync's record are not of this night",
    "partial": "the last sync was not complete",
    "days": "the last sync did not cover this day",
    "empty": "the last sync read no meeting at all",
}


def unmet(source: SourceState, day: date) -> str | None:
    """Why this source is not current yet, as a sentence for the owner; `None` when it is."""
    if source.excluded:
        return None
    if source.family in _OPEN:
        name, one, more, state = _OPEN[source.family]
        if not source.completed:
            return f"{name}: My PA could not look whether anything is missing."
        if source.waiting:
            return f"{name}: {source.waiting} {one if source.waiting == 1 else more} {state}."
        return None
    name, sync = _NAMES[source.family], expected_sync(day)
    if source.looked_at is None and not source.completed:
        return f"{name}: My PA could not look whether anything is missing."
    if source.looked_at is None or source.looked_at < sync:
        return f"{name}: My PA had not looked for new files since the 2:00 a.m. sync."
    if not source.completed:
        return f"{name}: the last update did not finish without errors."
    if source.unsettled:
        return f"{name}: a file was still arriving."
    if source.refused:
        many = f"{source.refused} new file{' was' if source.refused == 1 else 's were'}"
        return f"{name}: {many} refused or too large and not used."
    if source.waiting:
        return f"{name}: an update was received and not yet applied."
    if source.problem is not None:
        return f"{name}: {_SYNC_PROBLEMS[source.problem]}."
    if source.family == "mail" and (
        source.through is None or source.through < sync - CAPTURE_SLACK
    ):
        return f"{name}: messages up to the 2:00 a.m. sync are not complete in My PA."
    if source.family == "calendar" and (
        source.through is None or source.through < _at(day, time(0))
    ):
        return f"{name}: no update of this night was received."
    # The project reports come when their sender makes them: their age is shown, not judged.
    return None


def _missing(day: date, sources: Sequence[SourceState]) -> list[str]:
    """What is not current, and every source family that nobody could look at."""
    there = {one.family for one in sources}
    none = [
        f"{name}: My PA has no source for it switched on."
        for family, name in _NAMES.items()
        if family not in there
    ]
    return none + [text for one in sources if (text := unmet(one, day)) is not None]


def _said_at(moment: datetime) -> str:
    at = moment.astimezone(ZONE)
    half = "a.m." if at.hour < 12 else "p.m."
    return f"{at:%B} {at.day}, {at.year} at {at.hour % 12 or 12}:{at:%M} {half}"


def _note(source: SourceState) -> str:
    """For the notebook's coverage: what stands instead of a check, or how far one reached."""
    if source.covers is not None and source.through is not None:
        first, last = (date.fromisoformat(one) for one in source.covers)
        begins = f"{first:%B} {first.day}" + (f", {first.year}" * (first.year != last.year))
        return (
            f"The calendar was last synced on {_said_at(source.through)}, "
            f"for {begins} to {last:%B} {last.day}, {last.year}."
        )
    if source.family != "calendar":
        return f"{_NAMES[source.family]} were not checked: My PA receives none."
    said = "The calendar was not checked: meetings are as entered in My PA."
    if not source.completed:
        return f"{said} When the last new one was entered could not be read."
    if source.through is None:
        return f"{said} None has been entered."
    return f"{said} The last new one was entered on {_said_at(source.through)}"


@dataclass(frozen=True, slots=True)
class Start:
    day: date
    cutoff: datetime
    confirmed: bool
    limitations: tuple[str, ...]
    window: Window = WINDOW
    #: What was not checked by the owner's choice: said in the notebook, and no limitation.
    notes: tuple[str, ...] = ()

    @property
    def times(self) -> DayTimes:
        """The day's limits, which move with its start."""
        return times_of(self.cutoff, _at(self.day, self.window.latest))


def _whole_second_after(moment: datetime) -> datetime:
    """Up, never down: what the check saw must be before the cutoff."""
    floor = moment.astimezone(UTC).replace(microsecond=0)
    return floor + timedelta(seconds=1)


def may_start(day: date, now: datetime, window: Window) -> bool:
    """Whether `now` is a moment at which this day may still be started or carried on."""
    latest = _at(day, window.latest)
    begins, ends = _at(day, window.earliest), times_of(latest, latest).recovery_stops
    return is_operating_day(day) and begins <= now < ends


def is_over(day: date, now: datetime, window: Window) -> bool:
    """Whether an operating day's last moment for a notebook has passed."""
    latest = _at(day, window.latest)
    return is_operating_day(day) and now >= times_of(latest, latest).recovery_stops


def clear(day: date, sources: Sequence[SourceState]) -> bool:
    """Whether nothing is missing or pending, as far as one look can tell."""
    return not _missing(day, sources)


def decide_start(
    day: date,
    now: datetime,
    sources: Sequence[SourceState],
    window: Window,
    *,
    clear_before: bool,
) -> Start | None:
    """The day's start; `None`: not a day, too early, too late or still worth waiting for.

    `clear_before`: the look before this one also found nothing missing or pending. One is not
    enough, since the next file may come a moment later.
    """
    if not may_start(day, now, window) or now >= last_call(day, window):
        return None
    latest = _at(day, window.latest)
    left = _missing(day, sources)
    notes = tuple(_note(one) for one in sources if one.excluded or one.covers)
    if now < latest:
        if left or not clear_before:
            return None
        return Start(day, min(_whole_second_after(now), latest), True, (), window, notes)
    # Late is late, even when all is current by now: later evidence is never let in.
    hour = f"{window.latest.hour}:{window.latest:%M} a.m."
    said = tuple(left) or (f"My PA confirmed its sources only after {hour}",)
    return Start(day, latest, False, said, window, notes)


def start_document(start: Start, sources: Sequence[SourceState]) -> dict[str, Any]:
    def shown(value: object) -> object:
        return value.astimezone(UTC).isoformat() if isinstance(value, datetime) else value

    return {
        "schema": START_SCHEMA,
        "operating_date": start.day.isoformat(),
        "state": "CONFIRMED" if start.confirmed else "NOT_CONFIRMED",
        "earliest": f"{start.window.earliest:%H:%M}",
        "latest": f"{start.window.latest:%H:%M}",
        "cutoff_at": start.cutoff.isoformat(),
        "sources": [{k: shown(v) for k, v in asdict(one).items()} for one in sources],
        "limitations": list(start.limitations),
        "notes": list(start.notes),
    }


def _hold(code: str) -> NoReturn:
    raise DailyBriefHold(code)


def _moment(value: object, code: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        moment = None
    return moment if moment is not None and moment.tzinfo is not None else _hold(code)


def _clock(value: str) -> time:
    if not re.fullmatch(r"\d\d:\d\d", value):
        raise ValueError(value)
    return time.fromisoformat(value)


def _window(said: Mapping[str, Any]) -> Window:
    try:
        return Window(*(_clock(said[name]) for name in ("earliest", "latest")))
    except (TypeError, ValueError):
        return _hold("start_window")


def read_start(data: bytes, day: date) -> Start:
    """The day's own START.json, or a hold: never another day's, never a later cutoff."""
    said = strict_json(data, "start_unreadable")
    if not isinstance(said, dict) or set(said) != _FIELDS or said["schema"] != START_SCHEMA:
        _hold("start_fields")
    if said["operating_date"] != day.isoformat():
        _hold("start_of_another_day")
    window, cutoff = _window(said), _moment(said["cutoff_at"], "start_cutoff")
    latest = _at(day, window.latest)
    limits, notes = said["limitations"], said["notes"]
    for texts in (limits, notes):
        if not isinstance(texts, list) or not all(isinstance(t, str) and t.strip() for t in texts):
            _hold("start_limitations")
    confirmed = said["state"] == "CONFIRMED"
    if said["state"] not in ("CONFIRMED", "NOT_CONFIRMED") or confirmed == bool(limits):
        _hold("start_limitations")
    if not _at(day, window.earliest) < cutoff <= latest or (not confirmed and cutoff != latest):
        _hold("start_cutoff")
    return Start(day, cutoff, confirmed, tuple(limits), window, tuple(notes))


def check_started(start: Start, limitations: Collection[str]) -> None:
    """A briefing of a day that was not confirmed says so, in the start's own words."""
    if not set(start.limitations) <= set(limitations):
        _hold("start_not_said")


def check_noted(start: Start, texts: Collection[str]) -> None:
    """The notebook says what was not checked, also on a day that was confirmed."""
    if not {" ".join(note.split()) for note in start.notes} <= set(texts):
        _hold("start_note_not_said")


# --- the stages -----------------------------------------------------------------------------


class Stage(StrEnum):
    RESEARCH = "RESEARCH"
    SYNTHESIS = "SYNTHESIS"
    BRIEFING = "BRIEFING"


def roles_of(stage: Stage) -> tuple[str, ...]:
    """The tasks of a stage. Each has a message of its own, all with the stage's one code."""
    return tuple(LANES) if stage is Stage.RESEARCH else (stage.value,)


def results_of(stage: Stage) -> tuple[str, ...]:
    """The files that say a stage's tasks are through; the briefing's own is READY."""
    if stage is Stage.RESEARCH:
        return tuple(f"{lane}_FINAL_RECEIPT.json" for lane in LANES)
    return ("SYNTHESIS_RECEIPT.json",) if stage is Stage.SYNTHESIS else ("READY.json",)


def stage_ready(
    stage: Stage,
    start: Start,
    now: datetime,
    found: Collection[str],
    asked: datetime | None = None,
) -> bool:
    """Whether the stage may start, given the results `found` of the one before it.

    The synthesis does not wait for a lost lane beyond the lanes' time. That runs from when the
    research was `asked`, never from before it: without a message there is nothing to put
    together. The briefing has nothing to make without a synthesis, so for that there is no
    such time.
    """
    if stage is Stage.RESEARCH:
        return True
    before = Stage.RESEARCH if stage is Stage.SYNTHESIS else Stage.SYNTHESIS
    if set(results_of(before)) <= set(found):
        return True
    if stage is not Stage.SYNTHESIS or asked is None:
        return False
    due = start.times.lanes_due
    return now >= max(due, asked + (due - start.times.cutoff))


#: What the notebook's producer waits for. The others have the subjects of the research exchange.
BRIEFING_SUBJECT: Final = "MYPA-BRIEFING"
#: Every task that the day wakes, each once.
ROLES: Final = tuple(role for stage in Stage for role in roles_of(stage))


def wake_name(stage: Stage) -> str:
    return f"WAKES/{stage.value}.json"


def taken_name(role: str) -> str:
    """Written create-only by a task as its first act: the second of two runs stops there."""
    return f"WAKES/{role}.TAKEN.json"


def sent_name(role: str, number: int) -> str:
    """That the role's first or second message went out, or may have."""
    return f"WAKES/{role}.SENT-{number}.json"


@dataclass(frozen=True, slots=True)
class Wake:
    stage: Stage
    code: str
    offered_at: datetime


def wake_document(
    start: Start, stage: Stage, code: str, *, at: datetime, missing: Sequence[str]
) -> bytes:
    if not _CODE.fullmatch(code):
        _hold("wake_code")
    document: Mapping[str, Any] = {
        "schema": WAKE_SCHEMA,
        "operating_date": start.day.isoformat(),
        "stage": stage.value,
        "code": code,
        "offered_at": at.astimezone(UTC).isoformat(),
        "cutoff_at": start.cutoff.isoformat(),
        "missing": list(missing),
    }
    return canonical(document)


def read_wake(data: bytes, start: Start, stage: Stage) -> Wake:
    said = strict_json(data, "wake_unreadable")
    if (
        not isinstance(said, dict)
        or set(said) != _WAKE_FIELDS
        or said["schema"] != WAKE_SCHEMA
        or (said["operating_date"], said["stage"]) != (start.day.isoformat(), stage.value)
        or _moment(said["cutoff_at"], "wake_fields") != start.cutoff
        or not isinstance(said["code"], str)
        or not _CODE.fullmatch(said["code"])
    ):
        _hold("wake_fields")
    return Wake(stage, said["code"], _moment(said["offered_at"], "wake_fields"))

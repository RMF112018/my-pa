"""When the daily briefing starts and which stage is woken (FAST, no database). Fictional."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import pytest

from my_pa.domain.reports.daily_brief import LANES, ZONE, DailyBriefHold, canonical, day_times
from my_pa.domain.reports.daily_start import (
    WINDOW,
    SourceState,
    Stage,
    Start,
    Window,
    check_noted,
    check_started,
    clear,
    decide_start,
    expected_sync,
    is_over,
    last_call,
    may_start,
    previous_operating_day,
    read_start,
    read_wake,
    results_of,
    roles_of,
    stage_ready,
    start_document,
    taken_name,
    unmet,
    wake_document,
    wake_name,
)

DAY = date(2027, 2, 9)  # a Tuesday in winter: 2:00 a.m. is 07:00 UTC
SYNC = datetime(2027, 2, 9, 7, tzinfo=UTC)
EARLIEST = datetime(2027, 2, 9, 8, tzinfo=UTC)
LATEST = datetime(2027, 2, 9, 9, tzinfo=UTC)
NOW = EARLIEST + timedelta(minutes=6)
MAIL = SourceState("mail", SYNC + timedelta(minutes=3), through=SYNC + timedelta(seconds=17))
CALENDAR = SourceState("calendar", SYNC + timedelta(minutes=3), through=SYNC - timedelta(minutes=2))
MEASURES = SourceState("measures", SYNC + timedelta(minutes=4), through=SYNC - timedelta(days=9))
DONE = tuple(
    SourceState(name, NOW)
    for name in ("files", "attachments", "transcripts", "handwriting", "work")
)
ALL = (MAIL, CALENDAR, MEASURES, *DONE)


def _decide(
    now: datetime, sources: Sequence[SourceState], *, day: date = DAY, before: bool = True
) -> Start | None:
    return decide_start(day, now, sources, WINDOW, clear_before=before)


CODE = "a-code-of-24-characters-"


def test_the_day_s_moments() -> None:
    assert expected_sync(DAY) == SYNC
    # Without a start of its own the day has the old times.
    old = day_times(DAY)
    assert [f"{one:%H:%M}" for one in (old.cutoff, old.lanes_due)] == ["07:45", "08:25"]
    assert [f"{one:%H:%M}" for one in (old.publish_by, old.recovery_stops)] == ["09:15", "10:30"]
    # In summer time the same clock is an hour earlier in UTC.
    assert expected_sync(date(2027, 7, 13)) == datetime(2027, 7, 13, 6, tzinfo=UTC)
    # Monday looks back over the weekend, and over the holidays before it.
    assert previous_operating_day(date(2027, 2, 8)) == date(2027, 2, 5)
    assert previous_operating_day(date(2027, 1, 4)) == date(2026, 12, 30)


def test_all_sources_current_starts_the_day_at_the_moment_of_the_check() -> None:
    start = _decide(NOW + timedelta(microseconds=5), ALL)
    # Rounded up: what the check saw is before the cutoff.
    assert start == Start(DAY, NOW + timedelta(seconds=1), True, ())
    # Old project reports are shown with their age and hold nothing up.
    assert unmet(MEASURES, DAY) is None


def test_one_look_is_not_enough() -> None:
    assert clear(DAY, ALL)
    assert _decide(NOW, ALL, before=False) is None
    assert not clear(DAY, ALL[1:])


def test_the_limits_move_with_the_start() -> None:
    def clocks(start: Start) -> list[str]:
        times = start.times
        limits = (times.cutoff, times.lanes_due, times.publish_by, times.recovery_stops)
        return [f"{one.astimezone(ZONE):%H:%M}" for one in limits]

    assert clocks(Start(DAY, EARLIEST, True, ())) == ["03:00", "03:40", "04:30", "06:45"]
    assert clocks(Start(DAY, LATEST, False, ("Late.",))) == ["04:00", "04:40", "05:30", "06:45"]
    later = Window(time(3, 30), time(4, 30))
    assert clocks(Start(DAY, EARLIEST, True, (), later))[-1] == "07:15"


@pytest.mark.parametrize(
    ("earliest", "latest"),
    [
        (time(2, 0), time(4, 0)),
        (time(4, 0), time(4, 0)),
        (time(4, 0), time(3, 0)),
        (time(3, 0), time(5, 1)),
        (time(3, 0, 1), time(4, 0)),
        (time(3, 0, tzinfo=UTC), time(4, 0, tzinfo=UTC)),
    ],
)
def test_a_window_that_leaves_no_room_is_refused(earliest: time, latest: time) -> None:
    with pytest.raises(ValueError, match="start"):
        Window(earliest, latest)


@pytest.mark.parametrize(
    ("source", "said"),
    [
        (replace(MAIL, looked_at=None), "had not looked for new files"),
        (replace(MAIL, looked_at=SYNC - timedelta(seconds=1)), "had not looked for new files"),
        (replace(MEASURES, looked_at=SYNC - timedelta(hours=1)), "The project reports: My PA had"),
        (replace(MAIL, completed=False), "did not finish without errors"),
        (replace(MAIL, unsettled=1), "still arriving"),
        (replace(CALENDAR, waiting=1), "not yet applied"),
        (replace(MAIL, through=None), "up to the 2:00 a.m. sync are not complete"),
        (replace(MAIL, through=SYNC - timedelta(minutes=11)), "are not complete"),
        (replace(MAIL, looked_at=None, completed=False), "E-mail: My PA could not look whether"),
        (replace(CALENDAR, through=None), "no update of this night was received"),
        # Yesterday's, a minute before midnight: the night's own one is missing.
        (replace(CALENDAR, through=SYNC - timedelta(hours=2, minutes=1)), "no update of this"),
        (replace(CALENDAR, refused=1), "1 new file was refused or too large and not used."),
        (replace(MEASURES, refused=2), "2 new files were refused or too large and not used."),
        (replace(DONE[0], waiting=1), "Files: 1 upload was still being stored."),
        (replace(DONE[1], waiting=2), "2 messages' files were still arriving."),
        (replace(DONE[1], completed=False), "could not look whether anything is missing"),
        (replace(DONE[2], waiting=1), "1 new transcript was not yet part of a meeting."),
        (replace(DONE[3], waiting=3), "Handwriting: 3 notebooks were not yet read."),
        (replace(DONE[4], waiting=1), "My PA's own work: 1 job was not finished."),
    ],
)
def test_one_source_that_is_not_current_is_waited_for_and_then_said(
    source: SourceState, said: str
) -> None:
    sources = [source if one.family == source.family else one for one in ALL]
    assert not clear(DAY, sources)
    assert _decide(NOW, sources) is None
    assert _decide(LATEST - timedelta(seconds=1), sources) is None
    late = _decide(LATEST + timedelta(seconds=20), sources)
    assert late is not None
    assert (late.confirmed, late.cutoff, len(late.limitations)) == (False, LATEST, 1)
    assert said in late.limitations[0]


def test_what_is_only_counted_holds_nothing_up() -> None:
    old = [replace(one, noted=4) if one in DONE else one for one in ALL]
    start = _decide(NOW, old)
    assert start is not None and start.confirmed
    assert start_document(start, old)["sources"][-1]["noted"] == 4


def test_what_is_current_only_after_the_latest_time_does_not_confirm_the_day() -> None:
    fresh = [replace(one, looked_at=LATEST + timedelta(minutes=1)) for one in ALL]
    late = _decide(LATEST + timedelta(minutes=2), fresh, before=False)
    assert late == Start(DAY, LATEST, False, ("My PA confirmed its sources only after 4:00 a.m.",))
    # Also when the first of the two looks was in time: at 4:00 nothing is confirmed any more.
    for after in (timedelta(0), timedelta(seconds=40)):
        assert _decide(LATEST + after, ALL) == late
    last = _decide(LATEST - timedelta(microseconds=1), ALL)
    assert last == Start(DAY, LATEST, True, ())


def test_a_day_without_a_mail_source_is_never_confirmed() -> None:
    assert _decide(NOW, (CALENDAR, MEASURES)) is None
    late = _decide(LATEST, (CALENDAR, MEASURES))
    assert late is not None and late.limitations == (
        "E-mail: My PA has no source for it switched on.",
    )


@pytest.mark.parametrize(
    ("day", "now"),
    [
        (DAY, EARLIEST - timedelta(seconds=1)),
        (DAY, datetime(2027, 2, 9, 10, 15, tzinfo=UTC)),
    ],
)
def test_no_start_before_the_window_or_when_the_work_could_not_end(
    day: date, now: datetime
) -> None:
    assert last_call(DAY, WINDOW) == datetime(2027, 2, 9, 10, 15, tzinfo=UTC)  # 5:15 a.m.
    assert _decide(now, ALL, day=day) is None


@pytest.mark.parametrize(
    "day",
    [date(2027, 2, 13), date(2027, 2, 14), date(2027, 2, 6), date(2027, 11, 25)],
)
def test_nothing_starts_on_a_weekend_or_a_holiday(day: date) -> None:
    """Whatever the sources say: all is current, and the latest time has come."""
    sync = expected_sync(day)
    current = [replace(one, looked_at=sync, through=sync if one.through else None) for one in ALL]
    assert clear(day, current)
    for now in (sync + timedelta(minutes=66), sync + timedelta(hours=2)):
        assert not may_start(day, now, WINDOW)
        assert _decide(now, current, day=day) is None
    # The very same hours of a working day would do.
    assert may_start(DAY, NOW, WINDOW) and may_start(DAY, LATEST, WINDOW)


# --- the file -------------------------------------------------------------------------------


def _document(confirmed: bool = True) -> dict[str, object]:
    limits = () if confirmed else ("E-mail: late.",)
    cutoff = NOW if confirmed else LATEST
    return start_document(Start(DAY, cutoff, confirmed, limits), ALL)


@pytest.mark.parametrize("confirmed", [True, False])
def test_the_start_file_reads_back(confirmed: bool) -> None:
    start = read_start(canonical(_document(confirmed)), DAY)
    assert (start.confirmed, start.cutoff) == (confirmed, NOW if confirmed else LATEST)


@pytest.mark.parametrize(
    ("confirmed", "change", "code"),
    [
        (True, {"extra": 1}, "start_fields"),
        (True, {"schema": "tbr-daily-start/1.0"}, "start_fields"),
        (True, {"operating_date": "2027-02-08"}, "start_of_another_day"),
        (True, {"cutoff_at": "2027-02-09T09:00:01+00:00"}, "start_cutoff"),
        (True, {"cutoff_at": "2027-02-09T08:00:00+00:00"}, "start_cutoff"),
        (True, {"cutoff_at": "2027-02-09T08:06:00"}, "start_cutoff"),
        (True, {"earliest": "3:00"}, "start_window"),
        (True, {"earliest": "0300"}, "start_window"),
        (True, {"latest": "04:00:00"}, "start_window"),
        (True, {"latest": None}, "start_window"),
        (True, {"latest": "02:30"}, "start_window"),
        (True, {"earliest": "03:06"}, "start_cutoff"),
        (True, {"limitations": ["Late."]}, "start_limitations"),
        (True, {"state": "PERHAPS"}, "start_limitations"),
        (False, {"limitations": []}, "start_limitations"),
        (False, {"limitations": [" "]}, "start_limitations"),
        (False, {"cutoff_at": "2027-02-09T08:30:00+00:00"}, "start_cutoff"),
    ],
)
def test_a_start_file_that_says_something_else_is_a_hold(
    confirmed: bool, change: dict[str, object], code: str
) -> None:
    with pytest.raises(DailyBriefHold) as hold:
        read_start(canonical(_document(confirmed) | change), DAY)
    assert hold.value.code == code


def test_a_limited_start_must_be_said_in_the_briefing() -> None:
    start = Start(DAY, LATEST, False, ("E-mail: late.",))
    check_started(start, ("E-mail: late.", "Something else."))
    with pytest.raises(DailyBriefHold) as hold:
        check_started(start, ("Something else.",))
    assert hold.value.code == "start_not_said"


# --- the stages -----------------------------------------------------------------------------


def test_each_stage_waits_for_the_files_of_the_one_before() -> None:
    lanes, synthesis = results_of(Stage.RESEARCH), results_of(Stage.SYNTHESIS)
    due = NOW + timedelta(minutes=40)
    start = Start(DAY, NOW, True, ())
    assert len(lanes) == 6
    assert stage_ready(Stage.RESEARCH, start, NOW, ())
    assert not stage_ready(Stage.SYNTHESIS, start, NOW, lanes[1:])
    assert stage_ready(Stage.SYNTHESIS, start, NOW, lanes)
    # A lost lane holds the synthesis for 40 minutes; the briefing needs its synthesis.
    assert not stage_ready(Stage.SYNTHESIS, start, due - timedelta(seconds=1), lanes[1:], NOW)
    assert stage_ready(Stage.SYNTHESIS, start, due, lanes[1:], NOW)
    # They run from the message to the lanes. Without one nobody was asked.
    later = NOW + timedelta(minutes=35)
    assert not stage_ready(Stage.SYNTHESIS, start, due + timedelta(hours=2), lanes[1:])
    assert not stage_ready(Stage.SYNTHESIS, start, due + timedelta(minutes=34), (), later)
    assert stage_ready(Stage.SYNTHESIS, start, due + timedelta(minutes=35), (), later)
    assert not stage_ready(Stage.BRIEFING, start, due + timedelta(hours=1), lanes)
    assert stage_ready(Stage.BRIEFING, start, NOW, synthesis)


def test_names() -> None:
    assert roles_of(Stage.RESEARCH) == LANES
    assert roles_of(Stage.BRIEFING) == ("BRIEFING",)
    assert wake_name(Stage.RESEARCH) == "WAKES/RESEARCH.json"
    assert len({taken_name(role) for stage in Stage for role in roles_of(stage)}) == 8


def test_a_wake_reads_back_and_belongs_to_one_day_stage_and_cutoff() -> None:
    start = Start(DAY, NOW, True, ())
    data = wake_document(start, Stage.SYNTHESIS, CODE, at=NOW, missing=["X.json"])
    assert json.loads(data)["missing"] == ["X.json"]
    assert read_wake(data, start, Stage.SYNTHESIS).code == CODE
    for other, stage in (
        (start, Stage.BRIEFING),
        (replace(start, day=date(2027, 2, 10)), Stage.SYNTHESIS),
        (replace(start, cutoff=LATEST), Stage.SYNTHESIS),
    ):
        with pytest.raises(DailyBriefHold):
            read_wake(data, other, stage)
    with pytest.raises(DailyBriefHold):
        wake_document(start, Stage.SYNTHESIS, "short", at=NOW, missing=[])


def test_only_an_operating_day_can_end_without_a_notebook() -> None:
    end = datetime(2027, 2, 9, 11, 45, tzinfo=UTC)  # Tuesday, 6:45 a.m.
    assert is_over(date(2027, 2, 9), end, WINDOW)
    assert not is_over(date(2027, 2, 9), end - timedelta(seconds=1), WINDOW)
    for day in (date(2027, 2, 13), date(2027, 2, 14), date(2027, 1, 1)):
        assert not is_over(day, datetime(2027, 3, 1, tzinfo=UTC), WINDOW)


NO_CALENDAR = SourceState("calendar", None, through=SYNC - timedelta(hours=18), excluded=True)
NOT_CHECKED = (
    "The calendar was not checked: meetings are as entered in My PA. "
    "The last new one was entered on February 8, 2027 at 8:00 a.m."
)


@pytest.mark.parametrize(
    ("there", "missing"),
    [
        ((MAIL, MEASURES), "The calendar: My PA has no source for it switched on."),
        ((MAIL, CALENDAR), "The project reports: My PA has no source for it switched on."),
    ],
)
def test_a_family_that_nobody_can_look_at_is_missing(
    there: tuple[SourceState, ...], missing: str
) -> None:
    assert not clear(DAY, there)
    at = SYNC + timedelta(minutes=70)
    assert decide_start(DAY, at, there, WINDOW, clear_before=True) is None
    late = decide_start(DAY, SYNC + timedelta(hours=2), there, WINDOW, clear_before=True)
    assert late is not None and late.limitations == (missing,)


def test_what_the_owner_leaves_out_is_no_gap_and_is_said() -> None:
    sources = (MAIL, NO_CALENDAR, MEASURES)
    at = SYNC + timedelta(minutes=70)
    start = decide_start(DAY, at, sources, WINDOW, clear_before=True)
    assert start is not None and start.confirmed and start.limitations == ()
    assert start.notes == (NOT_CHECKED,)
    assert read_start(canonical(start_document(start, sources)), DAY) == start
    check_noted(start, ["Another text", NOT_CHECKED])
    with pytest.raises(DailyBriefHold, match=r"^start_note_not_said$"):
        check_noted(start, ["Another text"])
    # Late, the note stands beside what is missing.
    late = decide_start(
        DAY, SYNC + timedelta(hours=2), (MAIL, NO_CALENDAR), WINDOW, clear_before=False
    )
    assert late is not None and (len(late.limitations), late.notes) == (1, (NOT_CHECKED,))


@pytest.mark.parametrize(
    ("source", "said"),
    [
        (
            SourceState("calendar", None, excluded=True),
            "The calendar was not checked: meetings are as entered in My PA. "
            "None has been entered.",
        ),
        (
            SourceState("calendar", None, completed=False, excluded=True),
            "The calendar was not checked: meetings are as entered in My PA. "
            "When the last new one was entered could not be read.",
        ),
        (
            SourceState("measures", None, excluded=True),
            "The project reports were not checked: My PA receives none.",
        ),
    ],
)
def test_the_note_says_why_it_gives_no_time(source: SourceState, said: str) -> None:
    late = decide_start(DAY, SYNC + timedelta(hours=2), (MAIL, source), WINDOW, clear_before=False)
    assert late is not None and late.notes == (said,)

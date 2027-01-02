"""MPI-DDEP D2-LEDGER-SHADOW: the report-only prep dispatch, on invented data in memory.

Two claims. It can do nothing: no field, import or path leads to a lock, a wake or a prep.
And its numbers are right: each row is accounted for once, the forecast agrees with the
real dispatcher run step by step, and a report that does not add up forecasts nothing.
"""

from __future__ import annotations

import ast
import inspect
import json
import random
from collections import Counter
from dataclasses import fields, replace
from datetime import date, datetime, timedelta
from itertools import count
from pathlib import Path

import pytest

from my_pa.application import prep_dispatch_report, prep_planning
from my_pa.application.prep_dispatch import CommitOutcome
from my_pa.application.prep_dispatch_report import (
    LedgerInUseError,
    Outlook,
    PrepDispatchReport,
    Report,
    longest_render,
    peak_concurrency,
)
from my_pa.bootstrap.prep_dispatch_report import report_document
from my_pa.bootstrap.settings import SettingsError, load_settings
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import (
    JobState,
    Phase,
    PrepDispatchPolicy,
    new_job,
    transition,
)
from my_pa.domain.meeting.prep_roster import (
    CalendarCopy,
    CalendarNote,
    CalendarObservation,
    CalendarState,
    Disposition,
    EligibilityRules,
    RosterEntry,
    RosterPage,
    is_open,
)
from tests.unit.test_prep_dispatch import (
    ET,
    FRIDAY_NOON,
    MINUTE,
    MONDAY_8,
    RULES,
    Clock,
    Memory,
    Source,
    World,
    et,
    meeting,
)


class Shadow:
    def __init__(self, now: datetime = FRIDAY_NOON, **policy: object) -> None:
        self.clock, self.source, self.ledger = Clock(now), Source(), Memory()
        self.policy = PrepDispatchPolicy(**policy)  # type: ignore[arg-type]
        self.restart()

    def restart(self) -> None:
        seconds = count()
        self.service = PrepDispatchReport(
            source=self.source,
            ledger=self.ledger,
            clock=self.clock,
            timer=lambda: float(next(seconds)),
            rules=RULES,
            policy=self.policy,
        )

    def at(self, now: datetime, calendar: CalendarObservation | None = None) -> Report:
        self.clock.now = now
        return self.service.run(calendar)


def forecast(report: Report, n: int, phase: Phase = Phase.INITIAL) -> prep_dispatch_report.Forecast:
    return next(f for f in report.forecasts if (f.meeting_id, f.phase) == (f"mtg_{n:032x}", phase))


# ------------------------------------------------------------ it can do nothing


def test_it_has_no_field_for_anything_that_acts() -> None:
    names = {f.name for f in fields(PrepDispatchReport)}
    assert names == {"source", "ledger", "clock", "timer", "rules", "policy", "dispatched"}
    methods = {name for name, _ in inspect.getmembers(PrepDispatchReport, inspect.isfunction)}
    assert not methods & {
        "tick", "commit", "claim_next", "give_up", "release", "accept_wake", "record_stage",
        "_offer", "_free_dead_lock", "_reconcile", "_commit_locked",
    }  # fmt: skip


@pytest.mark.parametrize("module", [prep_planning, prep_dispatch_report])
def test_its_modules_import_and_name_nothing_that_acts(module: object) -> None:
    tree = ast.parse(Path(inspect.getsourcefile(module) or "").read_text())  # type: ignore[arg-type]
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    assert not any("mail" in name for name in imported)
    assert "my_pa.application.prep_dispatch" not in imported
    assert not any(name.startswith(("my_pa.infrastructure", "smtplib")) for name in imported)
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not used & {"CommitLock", "WakeEmitter", "NativePrep", "SmtpWakeEmitter"}


def test_its_composition_imports_no_dispatcher_lock_or_mail() -> None:
    root = Path(prep_dispatch_report.__file__).parents[1]
    source = (root / "bootstrap" / "prep_dispatch_report.py").read_text()
    imported = {
        node.module or ""
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
    }
    assert "my_pa.application.prep_dispatch" not in imported
    assert "my_pa.infrastructure.prep_wake_mail" not in imported


def test_two_weeks_of_reports_leave_only_planned_held_and_closed_jobs() -> None:
    shadow = Shadow()
    shadow.source.put(*(meeting(n, MONDAY_8 + (n % 9) * 24 * 60 * MINUTE) for n in range(1, 30)))
    now = FRIDAY_NOON
    while now < FRIDAY_NOON + timedelta(days=14):
        shadow.at(now)
        now += 180 * MINUTE
    for job in shadow.ledger.jobs.values():
        states = {event.state for event in job.events}
        assert states <= {JobState.PLANNED, JobState.HELD, JobState.MISSED, JobState.CANCELLED}
        assert (job.nonce, job.claim_token, job.wakes, job.attempt) == (None, None, 0, 0)
        assert job.receipts == () and job.submitted_digest is None and not job.commit_open


@pytest.mark.parametrize("state", [JobState.OFFERED, JobState.CLAIMED])
def test_a_ledger_in_use_by_a_dispatcher_is_left_as_it_is(state: JobState) -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    job = transition(
        new_job(meeting(1), Phase.INITIAL, PrepDispatchPolicy(), FRIDAY_NOON),
        JobState.OFFERED, "offered", FRIDAY_NOON,
    )  # fmt: skip
    if state is JobState.CLAIMED:
        job = transition(job, state, "claimed", FRIDAY_NOON)
    shadow.ledger.insert(job)
    before = dict(shadow.ledger.jobs)
    with pytest.raises(LedgerInUseError):
        shadow.at(MONDAY_8 + MINUTE)
    assert shadow.ledger.jobs == before


@pytest.mark.parametrize(
    "trace",
    [
        {"state": JobState.VERIFIED, "attempt": 1},
        {"attempt": 1},
        {"wakes": 1},
        {"offered_at": MONDAY_8},
    ],
)
def test_a_job_that_a_dispatcher_ever_touched_is_in_use_too(trace: dict[str, object]) -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1))
    shadow.at(FRIDAY_NOON)
    first = next(j for j in shadow.ledger.jobs.values() if j.phase is Phase.INITIAL)
    done = replace(first, row_version=first.row_version + 1, **trace)  # type: ignore[arg-type]
    assert shadow.ledger.replace(done, first.row_version)
    before = dict(shadow.ledger.jobs)
    with pytest.raises(LedgerInUseError):
        shadow.at(FRIDAY_NOON + MINUTE)
    assert shadow.ledger.jobs == before


def test_a_meeting_whose_two_jobs_a_dispatcher_finished_is_in_use_too() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    shadow.at(FRIDAY_NOON)
    for job in list(shadow.ledger.jobs.values()):
        if job.meeting_id == meeting(1).meeting_id:
            done = replace(job, state=JobState.VERIFIED, attempt=1, row_version=job.row_version + 1)
            assert shadow.ledger.replace(done, job.row_version)
    before = dict(shadow.ledger.jobs)
    shadow.source.put(meeting(2, MONDAY_8 + 60 * MINUTE, version=2))
    with pytest.raises(LedgerInUseError):
        shadow.at(FRIDAY_NOON + MINUTE)
    assert shadow.ledger.jobs == before


@pytest.mark.parametrize("on_the_roster", [True, False])
def test_a_finished_job_that_only_one_check_can_see_stops_the_report_too(
    on_the_roster: bool,
) -> None:
    """Long closed: only the roster shows it. Gone from the roster: only its closing does."""
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    shadow.at(FRIDAY_NOON)
    for job in list(shadow.ledger.jobs.values()):
        if job.meeting_id == meeting(1).meeting_id:
            deadline = job.native_deadline - (timedelta(days=30) if on_the_roster else 0 * MINUTE)
            done = replace(
                job,
                state=JobState.VERIFIED,
                attempt=1,
                native_deadline=deadline,
                row_version=job.row_version + 1,
            )
            assert shadow.ledger.replace(done, job.row_version)
    if not on_the_roster:
        del shadow.source.rows[meeting(1).meeting_id]
    before = dict(shadow.ledger.jobs)
    shadow.source.put(meeting(2, MONDAY_8 + 60 * MINUTE, version=2))
    with pytest.raises(LedgerInUseError):
        shadow.at(FRIDAY_NOON + MINUTE)
    assert shadow.ledger.jobs == before


def test_a_job_claimed_after_the_check_is_not_moved() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1))
    shadow.at(FRIDAY_NOON)
    job = next(iter(shadow.ledger.jobs.values()))
    turn = shadow.source.page

    def page(*args: object) -> RosterPage:
        offered = transition(job, JobState.OFFERED, "offered", FRIDAY_NOON)
        claimed = transition(offered, JobState.CLAIMED, "claimed", FRIDAY_NOON)
        shadow.ledger.jobs[job.job_id] = claimed
        shadow.source.put(meeting(1, status=MeetingStatus.CANCELLED, version=2))
        return turn(*args)  # type: ignore[arg-type]

    shadow.source.page = page  # type: ignore[method-assign]
    with pytest.raises(LedgerInUseError):
        shadow.at(FRIDAY_NOON + MINUTE)
    assert shadow.ledger.jobs[job.job_id].state is JobState.CLAIMED


def test_excluded_names_are_not_in_any_repr() -> None:
    assert "Synthetic" in str(RULES.excluded_titles)
    assert "Synthetic" not in repr(RULES) + repr(Shadow().service)


# ------------------------------------------------------- every row accounted for


def test_every_row_is_counted_once_with_pages_statuses_and_the_last_cursor() -> None:
    shadow = Shadow()
    shadow.source.page_size = 4
    shadow.source.put(
        *(meeting(n, MONDAY_8 + n * 60 * MINUTE) for n in range(1, 8)),
        meeting(8, MONDAY_8, status=MeetingStatus.CANCELLED),
        meeting(9, MONDAY_8, title="Place  Holder Synthetic Review "),
        meeting(10, MONDAY_8 - 24 * 60 * MINUTE),
    )
    report = shadow.at(FRIDAY_NOON)
    roster = report.roster
    assert roster is not None and roster.adds_up and roster.terminal and report.faults == ()
    assert (roster.rows, roster.rows_per_page, roster.unique) == (10, (4, 4, 2), 10)
    assert roster.last_meeting_id == meeting(7).meeting_id
    assert roster.by_status == {"scheduled": 9, "cancelled": 1}
    assert roster.by_disposition == {
        Disposition.ELIGIBLE: 7,
        Disposition.CANCELLED: 1,
        Disposition.EXCLUDED: 1,
        Disposition.NON_BUSINESS_DAY: 1,
    }
    assert len(report.forecasts) == 14
    assert report.set_aside == (
        (meeting(8).meeting_id, Disposition.CANCELLED),
        (meeting(9).meeting_id, Disposition.EXCLUDED),
        (meeting(10).meeting_id, Disposition.NON_BUSINESS_DAY),
    )


def test_an_excluded_name_that_matches_nothing_is_counted_and_never_silent() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1, title="X - Place Holder Synthetic Review"))
    report = shadow.at(FRIDAY_NOON)
    assert (report.exclusions_unmatched, len(report.forecasts)) == (2, 2)
    shadow.source.put(
        meeting(2, title="Place Holder  Synthetic Review"),
        meeting(3, series_title="Synthetic Sub Meeting"),
    )
    assert shadow.at(FRIDAY_NOON).exclusions_unmatched == 0


def test_each_exclusion_rule_says_what_it_finds_without_its_name() -> None:
    shadow = Shadow()
    one, two = "mser_0000000000000001", "mser_0000000000000002"
    shadow.service.rules = replace(
        RULES,
        excluded_series_ids=frozenset({one}),
        excluded_on=frozenset({(MONDAY_8.date(), meeting(6).meeting_id)}),
    )
    name = "Synthetic Sub Meeting"
    shadow.source.put(
        meeting(1, meeting_series_id=one, series_title=name),
        meeting(2, MONDAY_8 + MINUTE, meeting_series_id=two, series_title=name),
        meeting(3, MONDAY_8 + 2 * MINUTE, meeting_series_id=two, series_title="Renamed"),
        meeting(6),
    )
    report = shadow.at(FRIDAY_NOON)
    found = [(rule.kind, rule.occurrences, rule.series) for rule in report.exclusions or ()]
    assert found == [
        ("title", 0, 0), ("series_title", 2, 2), ("series_id", 1, 1), ("on_date", 1, 1),
    ]  # fmt: skip
    # A dated rule has done its work when its date has passed: it is no spelling mistake.
    later = shadow.at(MONDAY_8 + 24 * 60 * MINUTE).exclusions or ()
    assert [rule.kind for rule in later] == ["title", "series_title", "series_id"]
    assert (report.exclusions_unmatched, report.exclusions_ambiguous) == (1, 1)
    assert {f.meeting_id for f in report.forecasts} == {meeting(3).meeting_id}


def test_the_printed_report_counts_rules_and_attempts_and_names_nothing() -> None:
    shadow = Shadow(evening=None)
    document = report_document(_interrupted(shadow, 3))
    assert document["exclusions"] == [
        {"kind": "title", "position": 1, "occurrences": 0, "series": 0},
        {"kind": "series_title", "position": 1, "occurrences": 0, "series": 0},
    ]
    assert (document["interrupted"], document["exclusions_ambiguous"]) == (3, 0)
    assert document["outlooks"] == {
        "on_time": 2, "late_native": 0, "late_device": 0, "impossible": 1, "needs_release": 1,
    }  # fmt: skip
    roster = document["roster"]
    assert isinstance(roster, dict)
    assert roster["local_from"] == "2027-01-11T04:15:00-05:00"
    assert roster["local_until"] == "2027-01-25T04:15:00-05:00"
    assert "Synthetic" not in json.dumps(document)


def test_the_exclusions_are_read_exactly_or_refused() -> None:
    def rules(**stated: object) -> EligibilityRules:
        text = json.dumps({"titles": ["A - B"], "series_titles": [], **stated})
        environ = {
            "MY_PA_DATABASE_URL": "postgresql+psycopg://x@localhost/x",
            "MY_PA_PREP_DISPATCH_EXCLUSIONS": text,
        }
        return load_settings(environ).prep_dispatch_excluded()

    assert rules().excluded_titles == {"A - B"}
    assert (rules().excluded_series_ids, rules().excluded_on) == (frozenset(), frozenset())
    series, one = "mser_0000000000000001", meeting(1).meeting_id
    whole = rules(series_ids=[series], on_dates=[["2027-01-11", one]])
    assert whole.excluded_series_ids == {series}
    assert whole.excluded_on == {(date(2027, 1, 11), one)}
    wrong: list[dict[str, object]] = [
        {"titles": "A"}, {"titles": [""]}, {"titles": ["A  B"]}, {"titles": [1]},
        {"series_ids": ["Synthetic Sub Meeting"]}, {"series_ids": [one]},
        {"series_ids": series}, {"series_ids": [None]},
        {"on_dates": [["2027-13-01", one]]}, {"on_dates": [["2027-01-11", "x"]]},
        {"on_dates": [[one]]}, {"on_dates": {"2027-01-11": one}}, {"series_id": [series]},
    ]  # fmt: skip
    for stated in wrong:
        with pytest.raises(SettingsError) as refused:
            rules(**stated)
        assert series not in str(refused.value) and one not in str(refused.value)


def test_a_meeting_without_a_length_has_no_job_and_is_named_with_its_reason() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1, end_at=MONDAY_8), meeting(2))
    report = shadow.at(FRIDAY_NOON)
    assert report.set_aside == ((meeting(1).meeting_id, Disposition.HELD_INVALID_TIME),)
    assert (report.held, len(report.forecasts), report.faults) == ((), 2, ())


class _Repeats(Source):
    """The roster moved while it was read: one Meeting is on two pages."""

    def page(self, window_from: datetime, window_until: datetime, after: str | None) -> RosterPage:
        page = super().page(window_from, window_until, after)
        return page if after is None else replace(page, entries=(self.rows[after], *page.entries))


def test_a_repeated_row_is_counted_as_a_row_and_nothing_is_forecast() -> None:
    shadow = Shadow()
    shadow.source = _Repeats(page_size=2)
    shadow.restart()
    shadow.source.put(*(meeting(n, MONDAY_8 + n * MINUTE) for n in range(1, 4)))
    report = shadow.at(FRIDAY_NOON)
    assert report.roster is not None
    assert (report.roster.rows, report.roster.unique) == (4, 3)
    assert report.roster.repeated == ((meeting(2).meeting_id, 2),)
    assert report.roster.adds_up
    assert report.faults == ("roster_moved_while_read",)
    assert (report.forecasts, shadow.ledger.jobs) == ((), {})


def test_an_unfinished_or_unreadable_roster_forecasts_nothing_and_cancels_nothing() -> None:
    shadow = Shadow()
    shadow.source.put(*(meeting(n, MONDAY_8 + n * MINUTE) for n in range(1, 6)))
    assert len(shadow.at(FRIDAY_NOON).forecasts) == 10
    shadow.source.page_size, shadow.source.pages_before_failure = 2, 1
    partial = shadow.at(FRIDAY_NOON + MINUTE)
    assert partial.faults == ("roster_not_read_to_the_end",) and partial.forecasts == ()
    shadow.source.down = True
    gone = shadow.at(FRIDAY_NOON + 2 * MINUTE)
    assert (gone.faults, gone.roster, gone.forecasts) == (("roster_unavailable",), None, ())
    assert len(gone.held) == 10
    shadow.source.down, shadow.source.pages_before_failure = False, None
    back = shadow.at(FRIDAY_NOON + 3 * MINUTE)
    assert (back.faults, len(back.forecasts), back.held) == ((), 10, ())


def test_jobs_that_do_not_match_the_roster_are_a_fault() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    dropped = shadow.ledger.insert
    shadow.ledger.insert = (  # type: ignore[method-assign]
        lambda job: False if job.phase is Phase.REFRESH else dropped(job)
    )
    report = shadow.at(FRIDAY_NOON)
    assert report.faults == ("jobs_do_not_match_the_roster",) and report.forecasts == ()


def test_a_forecast_that_does_not_cover_every_job_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole = PrepDispatchReport._forecasts
    monkeypatch.setattr(PrepDispatchReport, "_forecasts", lambda *a: whole(*a)[1:])
    shadow = Shadow()
    shadow.source.put(meeting(1))
    report = shadow.at(FRIDAY_NOON)
    assert (report.faults, report.forecasts) == (("jobs_without_a_forecast",), ())
    assert (report.peak_planned, report.longest_render_minutes) == (0, None)


# ---------------------------------------------------------------- the forecast


def test_a_lone_meeting_has_its_whole_plan() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1))
    report = shadow.at(FRIDAY_NOON)
    first, refresh = forecast(report, 1), forecast(report, 1, Phase.REFRESH)
    assert first.offer_from == first.begins == et(2027, 1, 11, 3, 45)
    assert (first.finishes, first.slack) == (et(2027, 1, 11, 4, 45), 15 * MINUTE)
    assert first.device_deadline == et(2027, 1, 11, 6)
    assert first.outlook is Outlook.ON_TIME
    assert (refresh.begins, refresh.slack) == (et(2027, 1, 11, 6, 40), 5 * MINUTE)
    assert (report.peak_planned, report.peak_demand) == (1, 1)
    assert report.longest_render_minutes == 15
    assert (report.elapsed.roster_seconds, report.elapsed.total_seconds) == (1.0, 3.0)
    now = shadow.at(et(2027, 1, 11, 3, 46))
    assert [f.phase for f in now.forecasts if f.before_report] == [Phase.INITIAL]


def test_a_same_time_load_shows_demand_queue_and_what_is_late() -> None:
    shadow = Shadow(et(2027, 1, 11, 6))
    shadow.source.put(*(meeting(n, et(2027, 1, 11, 11)) for n in range(1, 9)))
    report = shadow.at(shadow.clock.now)
    firsts = [f for f in report.forecasts if f.phase is Phase.INITIAL]
    assert Counter(f.outlook for f in firsts) == {
        Outlook.ON_TIME: 4, Outlook.LATE_NATIVE: 2, Outlook.IMPOSSIBLE: 2,
    }  # fmt: skip
    assert (report.peak_planned, report.peak_demand, report.research_slots) == (2, 8, 2)
    # Two can no longer be ready in time from 09:00, so the refreshes of the others go first
    # and they begin at 10:00: they would end as the Meetings start, too late to write.
    assert max(f.queued for f in firsts if f.queued) == 195 * MINUTE
    entries = list(shadow.source.rows.values())
    _agrees(report, _dispatched({report.at: entries}, report.at + 6 * 60 * MINUTE))


def test_a_late_added_meeting_is_impossible_or_late_and_never_on_time() -> None:
    shadow = Shadow(et(2027, 1, 11, 9))
    shadow.source.put(meeting(1, et(2027, 1, 11, 9, 40)), meeting(2, et(2027, 1, 11, 11)))
    report = shadow.at(shadow.clock.now)
    assert (forecast(report, 1).outlook, forecast(report, 1).late_notice) == (
        Outlook.IMPOSSIBLE, True,
    )  # fmt: skip
    assert (forecast(report, 2).outlook, forecast(report, 2).late_notice) == (
        Outlook.LATE_DEVICE, True,
    )  # fmt: skip


def test_a_job_between_its_two_targets_is_late_native_from_now_on() -> None:
    now = et(2027, 1, 11, 7, 20)
    shadow = Shadow(now)
    shadow.source.put(meeting(1, et(2027, 1, 11, 11)))
    first = forecast(shadow.at(now), 1)
    assert (first.offer_from, first.finishes) == (now, et(2027, 1, 11, 8, 20))
    assert (first.outlook, first.slack, first.queued) == (
        Outlook.LATE_NATIVE, -20 * MINUTE, 0 * MINUTE,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("start", "begins"),
    [
        # Tuesday after Martin Luther King Day: planned back onto Friday when before dawn.
        (et(2027, 1, 19, 2), et(2027, 1, 15, 22, 44)),
        # The day the clocks go forward is a Sunday; 180 minutes stay 180 minutes.
        (et(2027, 3, 15, 8), et(2027, 3, 15, 3, 45)),
        (et(2027, 11, 8, 8), et(2027, 11, 8, 3, 45)),
        # Thanksgiving is closed: a Friday before dawn is planned onto Wednesday.
        (et(2027, 11, 26, 2), et(2027, 11, 24, 22, 44)),
        # The 15 spare minutes would begin on a closed day: planned from 00:05 instead.
        (et(2027, 1, 19, 4, 5), et(2027, 1, 19, 0, 5)),
        # On the Sunday evening before an ordinary Monday they are there.
        (et(2027, 1, 11, 4, 5), et(2027, 1, 10, 23, 50)),
    ],
)
def test_the_plan_keeps_to_business_days_and_real_hours(start: datetime, begins: datetime) -> None:
    shadow = Shadow(start - timedelta(days=9), evening=None)
    shadow.source.put(meeting(1, start))
    first = forecast(shadow.at(shadow.clock.now), 1)
    assert first.begins == begins
    assert first.finishes == begins + 60 * MINUTE
    assert is_open(begins, ET)


def test_a_moved_meeting_is_forecast_at_its_new_time_only() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    shadow.at(FRIDAY_NOON)
    shadow.source.put(meeting(1, MONDAY_8 + 120 * MINUTE, version=2))
    report = shadow.at(FRIDAY_NOON + MINUTE)
    assert len(report.forecasts) == 4
    moved = forecast(report, 1)
    assert (moved.schedule_revision, moved.start_at) == (2, MONDAY_8 + 120 * MINUTE)
    assert Counter(j.state for j in shadow.ledger.jobs.values()) == {
        JobState.PLANNED: 4, JobState.SUPERSEDED: 2,
    }  # fmt: skip


def test_cancelled_absent_and_duplicate_meetings_take_no_slot() -> None:
    shadow = Shadow()
    shadow.source.put(*(meeting(n) for n in range(1, 4)))
    shadow.at(FRIDAY_NOON)
    shadow.source.put(meeting(1, status=MeetingStatus.CANCELLED, version=2))
    del shadow.source.rows[meeting(2).meeting_id]
    shadow.source.put(meeting(4, title="Same"), meeting(5, title="Same"))
    report = shadow.at(FRIDAY_NOON + MINUTE)
    assert {f.meeting_id for f in report.forecasts} == {meeting(3).meeting_id}
    reasons = {meeting_id: why for _, meeting_id, why in report.held}
    assert reasons == {
        meeting(2).meeting_id: ("source_absent",),
        meeting(4).meeting_id: ("held_duplicate",),
        meeting(5).meeting_id: ("held_duplicate",),
    }
    assert report.faults == ()


def test_an_unread_roster_says_nothing_about_the_excluded_names() -> None:
    shadow = Shadow()
    shadow.source.down = True
    assert shadow.at(FRIDAY_NOON).exclusions_unmatched is None


def test_the_calendar_only_monitors_and_a_contradiction_holds_one_meeting() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    lost = shadow.at(FRIDAY_NOON, CalendarObservation(CalendarState.UNAVAILABLE))
    assert (lost.calendar, len(lost.forecasts)) == (((None, CalendarNote.UNAVAILABLE),), 4)
    later = CalendarCopy(meeting(1).meeting_id, MONDAY_8 + MINUTE, False, FRIDAY_NOON)
    same = CalendarCopy(meeting(2).meeting_id, MONDAY_8, False, FRIDAY_NOON)
    seen = CalendarObservation(CalendarState.COMPLETE, (later, same))
    report = shadow.at(FRIDAY_NOON + MINUTE, seen)
    assert report.calendar == ((meeting(1).meeting_id, CalendarNote.CONFLICT),)
    assert {f.meeting_id for f in report.forecasts} == {meeting(2).meeting_id}
    assert report.faults == ()


def test_a_started_meeting_is_closed_as_not_run_and_never_as_a_miss_of_the_dispatcher() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2, MONDAY_8 + 600 * MINUTE))
    shadow.at(FRIDAY_NOON)
    report = shadow.at(MONDAY_8)
    assert (report.elapsed_jobs, len(report.forecasts), report.faults) == (2, 2, ())
    closed = [j for j in shadow.ledger.jobs.values() if j.state is JobState.MISSED]
    assert {j.reason for j in closed} == {"not_run_report_only"} and len(closed) == 2
    assert shadow.at(MONDAY_8 + MINUTE).elapsed_jobs == 0


def test_a_meeting_moved_or_cancelled_before_it_started_is_not_counted_as_started() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1), meeting(2))
    shadow.at(FRIDAY_NOON)
    shadow.source.put(
        meeting(1, MONDAY_8 + 600 * MINUTE, version=2),
        meeting(2, status=MeetingStatus.CANCELLED, version=2),
    )
    assert shadow.at(MONDAY_8 + MINUTE).elapsed_jobs == 0
    states = Counter(job.state for job in shadow.ledger.jobs.values())
    assert states == {JobState.PLANNED: 2, JobState.SUPERSEDED: 2, JobState.CANCELLED: 2}


def test_no_calendar_is_not_the_same_as_a_calendar_that_agrees() -> None:
    shadow = Shadow()
    shadow.source.put(meeting(1))
    assert shadow.at(FRIDAY_NOON).calendar is None
    same = CalendarCopy(meeting(1).meeting_id, MONDAY_8, False, FRIDAY_NOON)
    assert (
        shadow.at(FRIDAY_NOON, CalendarObservation(CalendarState.COMPLETE, (same,))).calendar == ()
    )


def test_the_same_report_again_and_after_a_restart_changes_nothing() -> None:
    shadow = Shadow()
    shadow.source.put(*(meeting(n, MONDAY_8 + n * 30 * MINUTE) for n in range(1, 20)))
    first = shadow.at(FRIDAY_NOON)
    jobs = dict(shadow.ledger.jobs)
    shadow.restart()
    assert shadow.at(FRIDAY_NOON) == first
    assert shadow.ledger.jobs == jobs


# --------------------------------------- the forecast against the real dispatcher


def _dispatched(
    steps: dict[datetime, list[RosterEntry]],
    until: datetime,
    down: tuple[datetime, datetime] | None = None,
) -> World:
    """The dispatcher itself, minute by minute, with workers that take exactly the assumed
    time. What cannot be written yet is tried again each minute while the claim is renewed.
    `steps` is what the roster gains, and when; `down` is when it cannot be read.

    A worker that lost its claim says at once that it has stopped. The forecast assumes that:
    a real one says so at its next check-in, so its slot can be free a few minutes later."""
    now = min(steps)
    world = World(now)
    running: list[tuple[datetime, str, str]] = []

    def offered() -> bool:
        first = bool(world.at(now).offered)
        lost = [r for r in running if world.ledger.jobs[r[1]].stopping == r[2]]
        stopped = [world.service.give_up(job_id, token) for _, job_id, token in lost]
        return first or (any(stopped) and bool(world.at(now).offered))

    while now <= until:
        world.clock.now = now
        world.source.put(*steps.get(now, ()))
        world.source.down = down is not None and down[0] <= now < down[1]
        for finish, job_id, token in [r for r in running if r[0] <= now]:
            running.remove((finish, job_id, token))
            job = world.ledger.jobs[job_id]
            if job.claim_token != token:
                continue  # taken away
            changes = {} if job.phase is Phase.INITIAL else {"material": False}
            outcome = world.service.commit(job_id, token, world.draft(job, **changes))
            if outcome in (CommitOutcome.VERIFIED, CommitOutcome.NO_CHANGE):
                continue
            assert outcome in (
                CommitOutcome.SOURCE_UNAVAILABLE, CommitOutcome.NOT_YOUR_CLAIM,
                CommitOutcome.NOT_ELIGIBLE, CommitOutcome.STARTED, CommitOutcome.SOURCE_CHANGED,
            ), outcome  # fmt: skip
            world.service.renew(job_id, token)
            running.append((finish, job_id, token))
        while offered():
            while (claimed := world.service.claim_next()) is not None:
                assert claimed.claim_token is not None
                work = world.policy.budget(claimed.phase).work
                running.append((now + work, claimed.job_id, claimed.claim_token))
        now += MINUTE
    return world


_STOPPED = {"claim_expired", "attempts_exhausted"}


def _agrees(report: Report, world: World) -> None:
    """Begin, finish, attempts and fate of every job, and the lost beginnings of them all."""
    assert report.faults == ()
    for f in report.forecasts:
        job = world.ledger.jobs[f.job_id]
        begun = [event.at for event in job.events if event.reason == "claimed"]
        ended = (begun[-1], job.completed_at) if job.state.done else (None, None)
        # Work that would end when the Meeting starts, or later, is begun but never written.
        written = f.finishes is not None and f.finishes < f.start_at
        assert ((f.begins, f.finishes) if written else (None, None)) == ended
        assert (f.attempts, len(begun)) == (job.attempt, job.attempt)
        stopped = any(event.reason in _STOPPED for event in job.events)
        assert (f.outlook is Outlook.NEEDS_RELEASE) is stopped
        assert f.before_report is (bool(begun) and begun[0] < report.at)
    jobs = world.ledger.jobs.values()
    lost = sum(
        job.attempt - job.state.done
        # The last beginning ran into the start: that is late, not lost.
        - (job.state is JobState.MISSED and job.reason == "started_while_claimed"
           and not any(event.reason in _STOPPED for event in job.events))
        for job in jobs
    )  # fmt: skip
    assert (report.begun, report.interrupted) == (sum(job.attempt for job in jobs), lost)


@pytest.mark.parametrize("seed", range(40))
def test_what_it_forecasts_is_what_the_dispatcher_then_does(seed: int) -> None:
    """Every job at the same minute, from midnight and from the middle of a day."""
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    base = et(2027, 1, 11, 8)
    now = et(2027, 1, 11, rng.choice((0, 0, 5, 7, 9)))
    entries = [
        meeting(n, max(base, now) + rng.randrange(1, 20) * 20 * MINUTE)
        for n in range(1, rng.randint(4, 9))
    ]
    shadow = Shadow(now)
    shadow.source.put(*entries)
    report = shadow.at(now)
    _agrees(report, _dispatched({now: entries}, now + 17 * 60 * MINUTE))
    assert len(report.forecasts) == 2 * len(entries)


@pytest.mark.parametrize("seed", range(8))
def test_a_report_during_the_day_shows_the_day_and_not_a_backlog(seed: int) -> None:
    """Reported on Friday and again on Monday: idle hours in between are no lost work, and
    a Meeting added on Monday is placed as the running dispatcher would place it."""
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    base, added = et(2027, 1, 11, 12), et(2027, 1, 11, 9)
    known = [meeting(n, base + rng.randrange(0, 12) * 30 * MINUTE) for n in range(1, 7)]
    late = [meeting(9, base + rng.randrange(0, 9) * 30 * MINUTE)]
    start = et(2027, 1, 11, 0)
    shadow = Shadow(start)
    shadow.source.put(*known)
    assert not any(f.before_report for f in shadow.at(start).forecasts)
    shadow.source.put(*late)
    report = shadow.at(added)
    _agrees(report, _dispatched({start: known, added: late}, start + 24 * 60 * MINUTE))


@pytest.mark.parametrize("seed", range(24))
def test_a_roster_that_could_not_be_read_for_a_while_leaves_no_backlog(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    start, base = et(2027, 1, 11, 0), et(2027, 1, 11, 11)
    known = [meeting(n, base + rng.randrange(0, 14) * 30 * MINUTE) for n in range(1, 8)]
    lost = et(2027, 1, 11, 5) + rng.randrange(0, 16) * 15 * MINUTE
    back = lost + rng.choice((5, 25, 45, 85, 95, 130, 200)) * MINUTE
    shadow = Shadow(start)
    shadow.source.put(*known)
    shadow.at(start)
    shadow.source.down = True
    assert shadow.at(lost).faults == ("roster_unavailable",)
    shadow.source.down = False
    report = shadow.at(back)
    _agrees(report, _dispatched({start: known}, start + 24 * 60 * MINUTE, (lost, back)))


@pytest.mark.parametrize(
    ("gap", "outlook"), [(148, Outlook.LATE_DEVICE), (150, Outlook.NEEDS_RELEASE)]
)
def test_a_prep_that_outlasts_its_renewed_claim_needs_a_release(gap: int, outlook: Outlook) -> None:
    """Begun at 03:45 and claimed until 06:15 at the most."""
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1))
    shadow.at(FRIDAY_NOON)
    shadow.source.down = True
    shadow.at(et(2027, 1, 11, 4))
    shadow.source.down = False
    report = shadow.at(et(2027, 1, 11, 3, 45) + gap * MINUTE)
    first, refresh = forecast(report, 1), forecast(report, 1, Phase.REFRESH)
    assert (first.outlook, first.attempts, first.before_report) == (outlook, 1, True)
    stopped = outlook is Outlook.NEEDS_RELEASE
    assert (first.finishes is None) is (first.queued is None) is stopped
    assert (refresh.begins is None) is stopped
    assert report.interrupted == int(stopped)
    assert sum(report.outlooks.values()) == len(report.forecasts) == 2


def _interrupted(shadow: Shadow, times: int) -> Report:
    """Meeting 1 loses its prep `times` times, five minutes after each beginning."""
    shadow.source.put(meeting(1), meeting(3, MONDAY_8 + 20 * MINUTE))
    shadow.at(FRIDAY_NOON)
    now = et(2027, 1, 11, 3, 50)
    for n in range(times):
        shadow.source.put(meeting(2, title=meeting(1).title, version=2 * n + 1))
        shadow.at(now)
        ended = {"title": meeting(1).title, "status": MeetingStatus.CANCELLED}
        shadow.source.put(meeting(2, **ended, version=2 * n + 2))
        report = shadow.at(now + 5 * MINUTE)
        now += 10 * MINUTE
    return report


def test_q1_a_prep_begun_three_times_needs_a_release_and_leaves_its_slot() -> None:
    twice, thrice = _interrupted(Shadow(evening=None), 2), _interrupted(Shadow(evening=None), 3)
    assert (forecast(twice, 1).attempts, twice.interrupted) == (3, 2)
    assert forecast(twice, 1).begins == et(2027, 1, 11, 4, 5)
    lost = forecast(thrice, 1)
    assert (lost.outlook, lost.attempts, lost.begins) == (Outlook.NEEDS_RELEASE, 3, None)
    assert forecast(thrice, 1, Phase.REFRESH).outlook is Outlook.IMPOSSIBLE
    assert thrice.interrupted == 3
    assert thrice.outlooks[Outlook.NEEDS_RELEASE] == 1
    assert sum(thrice.outlooks.values()) == len(thrice.forecasts) == 4


def test_q2_an_interrupted_attempt_is_in_the_peak_and_is_not_waiting() -> None:
    shadow = Shadow(evening=None)
    report = _interrupted(shadow, 1)
    # Meeting 3 begins at 04:05, when the lost attempt of Meeting 1 is over.
    first = forecast(report, 1)
    assert (first.offer_from, first.begins) == (et(2027, 1, 11, 3, 45), et(2027, 1, 11, 3, 55))
    assert first.queued == timedelta(0)
    alone = Shadow(research_slots=1, evening=None)
    held = _interrupted(alone, 1)
    assert (held.interrupted, held.peak_planned, held.faults) == (1, 1, ())


def test_q2_an_attempt_of_a_job_that_is_held_now_is_in_the_peak() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1), meeting(3, MONDAY_8 + 5 * MINUTE))
    shadow.at(FRIDAY_NOON)
    shadow.source.put(meeting(2, title=meeting(1).title))
    report = shadow.at(et(2027, 1, 11, 4))
    assert {f.meeting_id for f in report.forecasts} == {meeting(3).meeting_id}
    assert (report.interrupted, report.peak_planned) == (1, 2)


@pytest.mark.parametrize("seed", range(24))
def test_q1_repeated_interruptions_and_gaps_match_the_dispatcher(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    start, base = et(2027, 1, 11, 0), et(2027, 1, 11, 9)
    known = [meeting(n, base + n * 30 * MINUTE) for n in range(1, 6)]
    shadow, steps = Shadow(start), {start: known}
    now = base - rng.randrange(48, 56) * 5 * MINUTE
    twin = replace(known[0], meeting_id=meeting(9).meeting_id)
    for n in range(rng.randrange(2, 6)):
        steps[now] = [replace(twin, version=2 * n + 1)]
        now += rng.choice((1, 5, 10)) * MINUTE
        steps[now] = [replace(twin, status=MeetingStatus.CANCELLED, version=2 * n + 2)]
        now += rng.choice((3, 10, 25)) * MINUTE
    for at, entries in steps.items():
        shadow.source.put(*entries)
        report = shadow.at(at)
    _agrees(report, _dispatched(steps, start + 24 * 60 * MINUTE))


@pytest.mark.parametrize("seed", range(32))
def test_work_on_meetings_that_are_then_cancelled_or_moved_took_its_slot(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    start, base = et(2027, 1, 11, 4), et(2027, 1, 11, 8)
    known = [meeting(n, base + rng.randrange(0, 5) * 15 * MINUTE) for n in range(1, 7)]
    shadow, steps, now = Shadow(start), {start: known}, start
    for entry in rng.sample(known, 3):
        now += rng.randrange(5, 70) * MINUTE
        moved: dict[str, object] = {"start_at": entry.start_at + 120 * MINUTE, "end_at": None}
        changes = rng.choice((moved, {"status": MeetingStatus.CANCELLED}))
        steps[now] = [replace(entry, version=2, **changes)]  # type: ignore[arg-type]
    for at, entries in steps.items():
        shadow.source.put(*entries)
        report = shadow.at(at)
    _agrees(report, _dispatched(steps, start + 24 * 60 * MINUTE))


def test_a_cancelled_meeting_whose_prep_ran_makes_the_next_one_late() -> None:
    now = et(2027, 1, 11, 4)
    shadow = Shadow(now)
    shadow.source.put(*(meeting(n) for n in range(1, 4)))
    waiting = {f.meeting_id for f in shadow.at(now).forecasts if f.queued == 60 * MINUTE}
    (last,) = (n for n in range(1, 4) if meeting(n).meeting_id in waiting)
    shadow.source.put(meeting(last % 3 + 1, status=MeetingStatus.CANCELLED, version=2))
    report = shadow.at(now + 50 * MINUTE)
    third = forecast(report, last)
    assert (third.begins, third.outlook) == (now + 50 * MINUTE, Outlook.LATE_NATIVE)
    assert (report.interrupted, report.begun, report.peak_planned) == (1, 5, 2)


@pytest.mark.parametrize("change", ["moved", "cancelled", "duplicate"])
def test_a_change_in_the_very_minute_the_work_ends(change: str) -> None:
    start, end = et(2027, 1, 11, 4), et(2027, 1, 11, 5)
    seen = {
        "moved": meeting(1, MONDAY_8 + 60 * MINUTE, version=2),
        "cancelled": meeting(1, status=MeetingStatus.CANCELLED, version=2),
        "duplicate": meeting(2, title=meeting(1).title),
    }[change]
    steps = {start: [meeting(1), meeting(3)], end: [seen]}
    shadow = Shadow(start)
    for at, entries in steps.items():
        shadow.source.put(*entries)
        report = shadow.at(at)
    assert report.interrupted == (change != "duplicate")
    if change != "duplicate":  # which is not written twice: the dispatcher has it verified
        _agrees(report, _dispatched(steps, start + 12 * 60 * MINUTE))


@pytest.mark.parametrize("seed", range(24))
def test_a_gap_over_the_midnight_before_a_closed_day_matches_too(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    start, lost = et(2027, 1, 8, 20), et(2027, 1, 8, 22, 50) + rng.randrange(0, 13) * 5 * MINUTE
    back = lost + rng.randrange(1, 30) * 5 * MINUTE
    known = [meeting(n, et(2027, 1, 11, 1) + rng.randrange(0, 8) * 15 * MINUTE) for n in (1, 2, 3)]
    shadow = Shadow(start)
    shadow.source.put(*known)
    shadow.at(start)
    shadow.source.down = True
    shadow.at(lost)
    shadow.source.down = False
    report = shadow.at(back)
    _agrees(report, _dispatched({start: known}, et(2027, 1, 11, 6), (lost, back)))


@pytest.mark.parametrize("seed", range(24))
def test_a_friday_night_without_any_gap_matches_too(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    start = et(2027, 1, 8, 20) + rng.randrange(0, 49) * 5 * MINUTE
    known = [
        meeting(n, et(2027, 1, 11, 1) + rng.randrange(0, 12) * 15 * MINUTE)
        for n in range(1, rng.randrange(2, 7))
    ]
    shadow = Shadow(start)
    shadow.source.put(*known)
    _agrees(shadow.at(start), _dispatched({start: known}, et(2027, 1, 11, 9)))


@pytest.mark.parametrize(("minute", "friday"), [(59, True), (60, False)])
def test_no_work_is_begun_that_ends_at_midnight_before_a_closed_day(
    minute: int, friday: bool
) -> None:
    """Its result could not be written: the commit is refused from midnight on."""
    start = et(2027, 1, 15, 22) + minute * MINUTE
    shadow = Shadow(start)
    shadow.source.put(meeting(1, et(2027, 1, 19, 2)))
    report = shadow.at(start)
    first = forecast(report, 1)
    assert first.begins == (start if friday else et(2027, 1, 19, 0))
    assert first.outlook is (Outlook.ON_TIME if friday else Outlook.LATE_DEVICE)
    _agrees(report, _dispatched({start: [meeting(1, et(2027, 1, 19, 2))]}, et(2027, 1, 19, 4)))


def test_a_plan_without_slack_still_uses_the_evening_before_a_closed_day() -> None:
    initial = replace(PrepDispatchPolicy().initial, slack=0 * MINUTE)
    start = et(2027, 1, 15, 20)
    shadow = Shadow(start, initial=initial, evening=None)
    shadow.source.put(meeting(1, et(2027, 1, 19, 2)))
    first = forecast(shadow.at(start), 1)
    assert (first.begins, first.outlook) == (et(2027, 1, 15, 22, 59), Outlook.ON_TIME)


def test_a_hold_after_the_claim_ran_out_does_not_free_it() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1, MONDAY_8 + 120 * MINUTE))
    shadow.at(FRIDAY_NOON)
    begun = et(2027, 1, 11, 5, 45)
    shadow.source.down = True
    shadow.at(begun + 30 * MINUTE)
    shadow.source.down = False
    twin = meeting(2, MONDAY_8 + 120 * MINUTE, title=meeting(1).title)
    shadow.source.put(twin)
    shadow.at(begun + 155 * MINUTE)
    shadow.source.put(replace(twin, status=MeetingStatus.CANCELLED, version=2))
    first = forecast(shadow.at(begun + 160 * MINUTE), 1)
    assert (first.outlook, first.attempts) == (Outlook.NEEDS_RELEASE, 1)


def test_a_job_closed_as_missed_did_not_give_its_slot_back_then() -> None:
    policy = PrepDispatchPolicy()
    begin = et(2027, 1, 11, 7, 30)
    job = new_job(meeting(1), Phase.INITIAL, policy, FRIDAY_NOON)
    closed = transition(job, JobState.MISSED, "not_run_report_only", MONDAY_8)
    assert prep_dispatch_report._work(closed, begin, policy) == (begin + 60 * MINUTE, None)


def test_work_that_ends_while_the_roster_cannot_be_read_ends_when_it_can() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1))
    shadow.at(FRIDAY_NOON)
    shadow.source.down = True
    shadow.at(et(2027, 1, 11, 4, 40))
    shadow.source.down = False
    first = forecast(shadow.at(et(2027, 1, 11, 4, 50)), 1)
    assert (first.begins, first.finishes) == (et(2027, 1, 11, 3, 45), et(2027, 1, 11, 4, 50))


@pytest.mark.parametrize("seed", range(16))
def test_a_prep_that_another_hold_interrupts_is_begun_again(seed: int) -> None:
    """A second row of the same Meeting comes and goes: its job is held meanwhile."""
    rng = random.Random(seed)  # noqa: S311 - invented schedules
    start, base = et(2027, 1, 11, 0), et(2027, 1, 11, 9)
    known = [meeting(n, base + n * 30 * MINUTE) for n in range(1, 6)]
    twin = replace(known[seed % 5], meeting_id=meeting(9).meeting_id)
    seen = base - rng.randrange(20, 60) * 5 * MINUTE
    gone = seen + rng.choice((5, 10, 40, 80)) * MINUTE
    ended = replace(twin, status=MeetingStatus.CANCELLED, version=2)
    shadow = Shadow(start)
    steps = {start: known, seen: [twin], gone: [ended]}
    for at, entries in steps.items():
        shadow.source.put(*entries)
        report = shadow.at(at)
    _agrees(report, _dispatched(steps, start + 24 * 60 * MINUTE))


def test_a_short_gap_during_the_work_does_not_shorten_it() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1))
    shadow.at(FRIDAY_NOON)
    shadow.source.down = True
    shadow.at(et(2027, 1, 11, 4))
    shadow.source.down = False
    first = forecast(shadow.at(et(2027, 1, 11, 4, 10)), 1)
    assert (first.begins, first.finishes) == (et(2027, 1, 11, 3, 45), et(2027, 1, 11, 4, 45))


def test_an_interrupted_prep_has_used_one_slot_and_not_two() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1), meeting(3, MONDAY_8 + 15 * MINUTE))
    shadow.at(FRIDAY_NOON)
    shadow.source.put(meeting(2, title=meeting(1).title))
    shadow.at(et(2027, 1, 11, 4, 30))
    ended = {"title": meeting(1).title, "status": MeetingStatus.CANCELLED, "version": 2}
    shadow.source.put(meeting(2, **ended))
    report = shadow.at(et(2027, 1, 11, 4, 40))
    assert forecast(report, 3).begins == et(2027, 1, 11, 4)
    assert forecast(report, 1).begins == et(2027, 1, 11, 4, 40)


def test_a_duplicate_row_for_ten_minutes_makes_the_running_prep_late() -> None:
    shadow = Shadow(evening=None)
    shadow.source.put(meeting(1))
    shadow.at(FRIDAY_NOON)
    shadow.source.put(meeting(2, title=meeting(1).title))
    shadow.at(et(2027, 1, 11, 4))
    shadow.source.put(meeting(2, title=meeting(1).title, status=MeetingStatus.CANCELLED, version=2))
    first = forecast(shadow.at(et(2027, 1, 11, 4, 10)), 1)
    assert (first.begins, first.outlook) == (et(2027, 1, 11, 4, 10), Outlook.LATE_NATIVE)


def test_a_wait_for_a_slot_is_counted_only_when_no_slot_was_free() -> None:
    start, added = et(2027, 1, 11, 0), et(2027, 1, 11, 7)
    shadow = Shadow(start)
    shadow.source.put(*(meeting(n, et(2027, 1, 11, 10 + n)) for n in range(1, 4)))
    shadow.at(start)
    shadow.source.put(*(meeting(n, et(2027, 1, 11, 11)) for n in range(4, 7)))
    report = shadow.at(added)
    spans = [(f.begins, f.finishes) for f in report.forecasts if f.begins and f.finishes]
    waited = [f for f in report.forecasts if f.queued]
    assert waited
    for f in waited:
        at = f.offer_from
        while at is not None and f.begins is not None and at < f.begins:
            assert sum(begin <= at < end for begin, end in spans) == 2
            at += MINUTE


def test_a_full_day_known_since_friday_is_still_on_time_on_monday_morning() -> None:
    shadow = Shadow()
    shadow.source.put(*(meeting(n, et(2027, 1, 11, 9 + n)) for n in range(1, 8)))
    assert {f.outlook for f in shadow.at(FRIDAY_NOON).forecasts} == {Outlook.ON_TIME}
    report = shadow.at(et(2027, 1, 11, 9, 30))
    assert {f.outlook for f in report.forecasts} == {Outlook.ON_TIME}
    assert any(f.before_report for f in report.forecasts)


def test_a_job_seen_on_a_closed_day_begins_when_the_next_business_day_does() -> None:
    saturday = et(2027, 1, 16, 12)
    entries = [meeting(1, et(2027, 1, 19, 2))]
    shadow = Shadow(saturday)
    shadow.source.put(*entries)
    report = shadow.at(saturday)
    assert forecast(report, 1).begins == et(2027, 1, 19, 0)
    _agrees(report, _dispatched({saturday: entries}, et(2027, 1, 19, 3)))


def test_a_refresh_without_a_first_prep_is_never_begun() -> None:
    shadow = Shadow()
    refresh = new_job(meeting(1), Phase.REFRESH, shadow.policy, FRIDAY_NOON)
    plan = shadow.service._replay([refresh], FRIDAY_NOON)
    assert (plan.allowed, plan.attempts, plan.ends, plan.stopped) == ({}, {}, {}, set())


def test_a_refresh_waits_for_its_own_first_prep() -> None:
    now = et(2027, 1, 11, 9)
    shadow = Shadow(now)
    shadow.source.put(meeting(1, et(2027, 1, 11, 10, 20)))
    report = shadow.at(now)
    first, refresh = forecast(report, 1), forecast(report, 1, Phase.REFRESH)
    assert (first.begins, first.outlook) == (now, Outlook.LATE_DEVICE)
    assert refresh.begins == refresh.offer_from == et(2027, 1, 11, 10)
    assert refresh.outlook is Outlook.IMPOSSIBLE


def test_a_lost_cause_never_delays_a_prep_that_can_still_be_ready() -> None:
    now = et(2027, 1, 11, 9)
    shadow = Shadow(now)
    lost = et(2027, 1, 11, 9, 40)
    shadow.source.put(meeting(1, lost), meeting(2, lost), meeting(3, et(2027, 1, 11, 13)))
    saved = forecast(shadow.at(now), 3)
    assert (saved.begins, saved.outlook) == (now, Outlook.ON_TIME)


# ------------------------------------------------------------------- small sums


def test_peak_concurrency_counts_spans_that_share_an_instant() -> None:
    a, b, c, d = (FRIDAY_NOON + n * MINUTE for n in range(4))
    assert peak_concurrency([]) == 0
    assert peak_concurrency([(a, b), (b, c)]) == 1
    assert peak_concurrency([(a, c), (b, d), (b, c)]) == 3


def test_the_longest_render_is_the_last_one_that_still_fits() -> None:
    at = FRIDAY_NOON
    assert longest_render([], 1) is None
    assert longest_render([(at, at)], 1) is None
    assert longest_render([(at, at + 20 * MINUTE)], 1) == 20
    both = [(at, at + 20 * MINUTE), (at, at + 20 * MINUTE)]
    assert (longest_render(both, 1), longest_render(both, 2)) == (10, 20)
    # Both are ready when the renderer is free again: the earlier deadline goes first.
    minutes = ((0, 10), (1, 60), (2, 20))
    order = [(at + ready * MINUTE, at + due * MINUTE) for ready, due in minutes]
    assert longest_render(order, 1) == 10
    crowd = [(at, at + 2 * MINUTE)] * 5
    assert longest_render(crowd, 1) == 0

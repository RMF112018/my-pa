"""Fixed daily slots for the ingestion polls (WP-POLLSCHED rulings S-1 to S-8).

FAST tier, injected clock, no real sleep. The settings (`*_INGEST_POLL_AT` and
the `MY_PA_INGEST_SLOT_*` bounds: parse, refuse, defaults); `SlotStep` in
`infrastructure.jobs.cycle_scheduler` (slot timing across days, the DST gap
and overlap, no stacking, at most once per local date, the start-up catch-up,
the S-2 confirm loop and its settle, a failed poll abandoning its run, and the
two planes never holding each other up); and `apps/worker.py` composing the
slot step when `POLL_AT` is set and the unchanged interval step when it is not.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from typing import Final
from zoneinfo import ZoneInfo

import pytest

from my_pa.application.communications_status import RESTATUS_COUNT_KEYS, RestatusReport
from my_pa.application.ingestion import IngestRunReport
from my_pa.application.meeting_sync_apply import MeetingSyncApplyReport
from my_pa.bootstrap.settings import load_settings, parse_poll_at
from my_pa.contracts.ports import IngestRunOutcome, IngestRunTrigger
from my_pa.infrastructure.jobs import cycle_scheduler
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    PROJECT_REPORTS_POLL_LOCK_KEY,
    CycleSchedulerRun,
    IntervalStep,
    SchedulerStep,
    SlotPoll,
    SlotStep,
    run_scheduler_steps,
    slot_instant,
)

NEW_YORK: Final = ZoneInfo("America/New_York")


def _ny(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """A New York wall-clock instant (fold 0) as UTC."""
    return datetime(year, month, day, hour, minute, tzinfo=NEW_YORK).astimezone(UTC)


# ---- settings (S-1) ---------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in [key for key in os.environ if key.startswith("MY_PA_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("MY_PA_DATABASE_URL", "postgresql+psycopg://someone@db.invalid:5432/x")
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_the_slot_settings_default_to_interval_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, {})
    settings = load_settings()
    assert settings.communications_ingest_poll_at == ""
    assert settings.project_reports_ingest_poll_at == ""
    assert (settings.ingest_slot_settle_seconds, settings.ingest_slot_max_confirms) == (60, 5)
    assert parse_poll_at("") == parse_poll_at("  ") == ()


def test_poll_at_parses_sorted_distinct_local_times(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_poll_at("03:00,12:00") == (time(3, 0), time(12, 0))
    assert parse_poll_at(" 00:00 , 23:59 ") == (time(0, 0), time(23, 59))
    every_hour = ",".join(f"{hour:02d}:00" for hour in range(24))
    assert len(parse_poll_at(every_hour)) == 24
    _env(
        monkeypatch,
        {
            "MY_PA_COMMUNICATIONS_INGEST_POLL_AT": "03:00,12:00",
            "MY_PA_PROJECT_REPORTS_INGEST_POLL_AT": "03:30",
            "MY_PA_INGEST_SLOT_SETTLE_SECONDS": "5",
            "MY_PA_INGEST_SLOT_MAX_CONFIRMS": "20",
        },
    )
    settings = load_settings()
    assert settings.project_reports_ingest_poll_at == "03:30"
    assert (settings.ingest_slot_settle_seconds, settings.ingest_slot_max_confirms) == (5, 20)


@pytest.mark.parametrize(
    "raw",
    [
        "3:00",
        "24:00",
        "03:60",
        "03:00:00",
        "0300",
        "03:00,",
        ",03:00",
        "03:00,03:00",
        "12:00,03:00",
        "".join(map(chr, (0x0660, 0x0663, 0x3A, 0x0660, 0x0660))),
        "ab:cd",
        ",".join(f"{hour:02d}:{minute:02d}" for hour in range(13) for minute in (0, 30)),
    ],
    ids=[
        "one-digit-hour",
        "hour-24",
        "minute-60",
        "seconds",
        "no-colon",
        "trailing-comma",
        "leading-comma",
        "duplicate",
        "unsorted",
        "non-ascii-digits",
        "letters",
        "more-than-24",
    ],
)
@pytest.mark.parametrize(
    "env",
    ["MY_PA_COMMUNICATIONS_INGEST_POLL_AT", "MY_PA_PROJECT_REPORTS_INGEST_POLL_AT"],
)
def test_an_invalid_poll_at_refuses_to_start_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch, raw: str, env: str
) -> None:
    _env(monkeypatch, {env: raw})
    with pytest.raises(ValueError, match=env):
        load_settings()


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("MY_PA_INGEST_SLOT_SETTLE_SECONDS", "4"),
        ("MY_PA_INGEST_SLOT_SETTLE_SECONDS", "601"),
        ("MY_PA_INGEST_SLOT_MAX_CONFIRMS", "0"),
        ("MY_PA_INGEST_SLOT_MAX_CONFIRMS", "21"),
    ],
)
def test_the_slot_run_bounds_are_ranged(
    monkeypatch: pytest.MonkeyPatch, env: str, value: str
) -> None:
    _env(monkeypatch, {env: value})
    with pytest.raises(ValueError, match="than or equal"):
        load_settings()


# ---- the slot step (S-2 to S-6) ------------------------------------------------------


class _Locks:
    """A stand-in for `single_flight`: the keys in `busy` are held by another process."""

    def __init__(self, busy: set[int] | None = None) -> None:
        self.busy = busy or set()

    @contextmanager
    def __call__(self, engine: object, *, key: int) -> Iterator[bool]:
        yield key not in self.busy


@pytest.fixture
def locks(monkeypatch: pytest.MonkeyPatch) -> _Locks:
    held = _Locks()
    monkeypatch.setattr(cycle_scheduler, "single_flight", held)
    return held


class _Polls:
    """The plane's poll: records each instant and answers from a script (last repeats)."""

    def __init__(self, *answers: SlotPoll) -> None:
        self.answers = list(answers) or [SlotPoll(completed=True, unsettled=0)]
        self.at: list[datetime] = []
        self.now: datetime | None = None
        #: How long each poll takes on the injected clock.
        self.took = timedelta(0)

    def ended(self) -> datetime:
        """The injected clock after the poll: its start plus `took`."""
        assert self.now is not None
        return self.now + self.took

    def __call__(self) -> SlotPoll:
        assert self.now is not None
        self.at.append(self.now)
        return self.answers[min(len(self.at) - 1, len(self.answers) - 1)]


def _slot_step(
    polls: _Polls,
    log: list[dict[str, object]],
    *slots: time,
    name: str = "comms_ingest",
    lock_key: int = COMMS_INGEST_LOCK_KEY,
    settle: float = 60,
    confirms: int = 5,
) -> SlotStep:
    return SlotStep(
        name=name,
        event=name,
        lock_key=lock_key,
        zone=NEW_YORK,
        slots=slots,
        settle_seconds=settle,
        max_confirms=confirms,
        poll_once=polls,
        log=lambda fields: log.append(dict(fields)),
        clock=polls.ended,
    )


def _tick(steps: list[SchedulerStep], now: datetime, *polls: _Polls) -> CycleSchedulerRun:
    """One loop iteration at `now` (the injected clock)."""
    for poll in polls:
        poll.now = now
    return run_scheduler_steps(
        object(),  # type: ignore[arg-type]
        steps=steps,
        stop=threading.Event(),
        clock=lambda: now,
        log=lambda _: None,
        max_iterations=1,
    )


def _ticks(steps: list[SchedulerStep], start: datetime, end: datetime, *polls: _Polls) -> None:
    """One loop iteration a minute from `start` to `end` inclusive."""
    now = start
    while now <= end:
        _tick(steps, now, *polls)
        now += timedelta(minutes=1)


def test_slots_run_at_their_local_times_each_day_after_a_startup_run(locks: _Locks) -> None:
    polls = _Polls()
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0), time(12, 0))
    _ticks([step], _ny(2026, 11, 29, 1, 0), _ny(2026, 11, 30, 12, 30), polls)
    assert polls.at == [
        _ny(2026, 11, 29, 1, 0),  # start-up catch-up (S-3)
        _ny(2026, 11, 29, 3, 0),
        _ny(2026, 11, 29, 12, 0),
        _ny(2026, 11, 30, 3, 0),
        _ny(2026, 11, 30, 12, 0),
    ]
    assert [(line["trigger"], line["slot"]) for line in log] == [
        ("startup", None),
        ("slot", "03:00"),
        ("slot", "12:00"),
        ("slot", "03:00"),
        ("slot", "12:00"),
    ]
    assert {line["event"] for line in log} == {"comms_ingest.slot"}
    assert {(line["polls"], line["left_unsettled"], line["outcome"]) for line in log} == {
        (1, 0, "completed")
    }


def test_the_timezone_decides_the_slot_instant(locks: _Locks) -> None:
    polls = _Polls()
    step = _slot_step(polls, [], time(3, 0))
    _tick([step], _ny(2026, 11, 29, 3, 10), polls)  # start-up, spends the 29th's slot
    # 03:00 UTC on the 30th is 22:00 on the 29th in New York: not a slot.
    _tick([step], datetime(2026, 11, 30, 3, 0, tzinfo=UTC), polls)
    _tick([step], datetime(2026, 11, 30, 8, 0, tzinfo=UTC), polls)
    assert polls.at[1:] == [datetime(2026, 11, 30, 8, 0, tzinfo=UTC)]


def test_a_start_after_a_slot_catches_it_up_once(locks: _Locks) -> None:
    polls = _Polls()
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0), time(12, 0))
    _ticks([step], _ny(2026, 11, 29, 3, 10), _ny(2026, 11, 29, 12, 0), polls)
    assert polls.at == [_ny(2026, 11, 29, 3, 10), _ny(2026, 11, 29, 12, 0)]
    assert [line["trigger"] for line in log] == ["startup", "slot"]


def test_each_slot_runs_at_most_once_per_local_date(locks: _Locks) -> None:
    polls = _Polls()
    step = _slot_step(polls, [], time(3, 0))
    _tick([step], _ny(2026, 11, 29, 2, 0), polls)
    _ticks([step], _ny(2026, 11, 29, 3, 0), _ny(2026, 11, 29, 23, 59), polls)
    assert polls.at == [_ny(2026, 11, 29, 2, 0), _ny(2026, 11, 29, 3, 0)]


def test_a_slot_in_a_dst_gap_runs_at_the_first_instant_after_it(locks: _Locks) -> None:
    # 2027-03-14: New York's clocks go from 02:00 EST to 03:00 EDT (07:00 UTC).
    gap_end = datetime(2027, 3, 14, 7, 0, tzinfo=UTC)
    assert slot_instant(gap_end.date(), time(2, 30), NEW_YORK) == gap_end
    assert slot_instant(gap_end.date(), time(3, 0), NEW_YORK) == gap_end
    polls = _Polls()
    step = _slot_step(polls, [], time(2, 30))
    _tick([step], datetime(2027, 3, 14, 5, 0, tzinfo=UTC), polls)  # start-up
    _tick([step], gap_end - timedelta(seconds=1), polls)
    _tick([step], gap_end, polls)
    _tick([step], gap_end + timedelta(minutes=30), polls)
    assert polls.at[1:] == [gap_end]


def test_a_slot_in_a_dst_overlap_runs_once_at_its_first_occurrence(locks: _Locks) -> None:
    # 2026-11-01: 01:30 happens at 05:30 UTC (EDT) and again at 06:30 UTC (EST).
    first, second = (datetime(2026, 11, 1, h, 30, tzinfo=UTC) for h in (5, 6))
    assert slot_instant(first.date(), time(1, 30), NEW_YORK) == first
    polls = _Polls()
    step = _slot_step(polls, [], time(1, 30))
    _tick([step], datetime(2026, 11, 1, 4, 0, tzinfo=UTC), polls)  # start-up
    _ticks([step], first - timedelta(minutes=1), second + timedelta(minutes=5), polls)
    assert polls.at[1:] == [first]


def test_a_stable_file_is_confirmed_one_settle_later_in_the_same_slot(locks: _Locks) -> None:
    polls = _Polls(SlotPoll(True, 0), SlotPoll(True, 2), SlotPoll(True, 0))
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0), settle=60)
    slot = _ny(2026, 11, 29, 3, 0)
    _tick([step], slot - timedelta(hours=1), polls)  # start-up, nothing unsettled
    for seconds in (0, 30, 59, 60, 90, 120, 180):
        _tick([step], slot + timedelta(seconds=seconds), polls)
    # Seen at the slot, confirmed after the settle -- not at +30 or +59 s -- and done.
    assert polls.at == [slot - timedelta(hours=1), slot, slot + timedelta(seconds=60)]
    assert log[-1] == {
        "event": "comms_ingest.slot",
        "trigger": "slot",
        "slot": "03:00",
        "polls": 2,
        "left_unsettled": 0,
        "outcome": "completed",
    }


def test_the_confirm_loop_is_skipped_when_nothing_is_unsettled(locks: _Locks) -> None:
    polls = _Polls()
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0))
    _ticks([step], _ny(2026, 11, 29, 3, 0), _ny(2026, 11, 29, 3, 30), polls)
    assert len(polls.at) == 1
    assert log[0]["polls"] == 1


def test_a_file_that_keeps_changing_is_left_after_the_last_confirm(locks: _Locks) -> None:
    polls = _Polls(SlotPoll(True, 0), SlotPoll(True, 1))
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0), time(12, 0), confirms=3)
    _tick([step], _ny(2026, 11, 29, 2, 0), polls)
    _ticks([step], _ny(2026, 11, 29, 3, 0), _ny(2026, 11, 29, 3, 30), polls)
    slot = _ny(2026, 11, 29, 3, 0)
    assert polls.at[1:] == [slot + timedelta(minutes=m) for m in range(4)]  # 1 + 3 confirms
    assert log[-1] == {
        "event": "comms_ingest.slot",
        "trigger": "slot",
        "slot": "03:00",
        "polls": 4,
        "left_unsettled": 1,
        "outcome": "completed",
    }
    # Left for the next slot, which runs as usual.
    _tick([step], _ny(2026, 11, 29, 12, 0), polls)
    assert polls.at[-1] == _ny(2026, 11, 29, 12, 0)


def test_a_slot_passing_during_a_run_is_not_stacked(locks: _Locks) -> None:
    # Unsettled for three polls, then settled: the run spans 03:00-03:03 while the
    # 03:01 and 03:02 slots pass; they make one run, after it, not two.
    polls = _Polls(SlotPoll(True, 0), SlotPoll(True, 1), SlotPoll(True, 1), SlotPoll(True, 1))
    polls.answers.append(SlotPoll(True, 0))
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0), time(3, 1), time(3, 2))
    _tick([step], _ny(2026, 11, 29, 2, 0), polls)
    _ticks([step], _ny(2026, 11, 29, 3, 0), _ny(2026, 11, 29, 3, 30), polls)
    assert polls.at[1:] == [_ny(2026, 11, 29, 3, m) for m in range(5)]
    assert [(line["slot"], line["polls"]) for line in log[1:]] == [("03:00", 4), ("03:02", 1)]


def test_a_slot_passing_inside_a_waiting_settle_runs_once_after_the_run(
    locks: _Locks,
) -> None:
    # The 03:05 slot passes while the 03:00 run's confirm still waits its 600 s
    # settle: the confirm is not pulled forward, and 03:05 runs once, after it.
    polls = _Polls(SlotPoll(True, 0), SlotPoll(True, 1), SlotPoll(True, 0))
    log: list[dict[str, object]] = []
    step = _slot_step(polls, log, time(3, 0), time(3, 5), settle=600)
    _tick([step], _ny(2026, 11, 29, 2, 0), polls)
    _ticks([step], _ny(2026, 11, 29, 3, 0), _ny(2026, 11, 29, 3, 30), polls)
    assert polls.at[1:] == [
        _ny(2026, 11, 29, 3, 0),
        _ny(2026, 11, 29, 3, 10),  # the confirm, a full settle later
        _ny(2026, 11, 29, 3, 11),  # the 03:05 slot, once
    ]
    assert [(line["slot"], line["polls"]) for line in log[1:]] == [("03:00", 2), ("03:05", 1)]


def test_the_settle_is_measured_from_the_end_of_a_slow_poll(locks: _Locks) -> None:
    polls = _Polls(SlotPoll(True, 0), SlotPoll(True, 1), SlotPoll(True, 0))
    step = _slot_step(polls, [], time(3, 0), settle=60)
    _tick([step], _ny(2026, 11, 29, 2, 0), polls)
    polls.took = timedelta(seconds=90)  # each poll now takes 90 s
    slot = _ny(2026, 11, 29, 3, 0)
    for seconds in (0, 60, 120, 149, 150):
        _tick([step], slot + timedelta(seconds=seconds), polls)
    # Ended at +90 s, so the confirm is due at +150 s, not +60 s or +120 s.
    assert polls.at[1:] == [slot, slot + timedelta(seconds=150)]


def test_a_slot_passed_during_a_run_is_dropped_once_the_date_changes(locks: _Locks) -> None:
    polls = _Polls(SlotPoll(True, 0), SlotPoll(True, 1))
    step = _slot_step(polls, [], time(23, 58), time(23, 59), confirms=3)
    _tick([step], _ny(2026, 11, 29, 22, 0), polls)
    _ticks([step], _ny(2026, 11, 29, 23, 58), _ny(2026, 11, 30, 0, 10), polls)
    # The 23:58 run confirms until 00:01; the 23:59 slot belonged to the 29th.
    assert polls.at[1:] == [_ny(2026, 11, 29, 23, 58) + timedelta(minutes=m) for m in range(4)]


@pytest.mark.parametrize("failure", ["failed", "raised"])
def test_a_failed_poll_abandons_its_run_and_the_next_slot_retries(
    monkeypatch: pytest.MonkeyPatch, locks: _Locks, failure: str
) -> None:
    attempts: list[datetime] = []
    clock: list[datetime] = []

    def poll() -> SlotPoll:
        attempts.append(clock[-1])
        if failure == "raised":
            raise RuntimeError("boom")
        return SlotPoll(completed=False, unsettled=3)

    log: list[dict[str, object]] = []
    step = SlotStep(
        name="comms_ingest",
        event="comms_ingest",
        lock_key=COMMS_INGEST_LOCK_KEY,
        zone=NEW_YORK,
        slots=(time(3, 0), time(12, 0)),
        settle_seconds=60,
        max_confirms=5,
        poll_once=poll,
        log=lambda fields: log.append(dict(fields)),
        clock=lambda: clock[-1],
    )
    failed = 0
    for now in (
        [_ny(2026, 11, 29, 2, 0)]
        + [_ny(2026, 11, 29, 3, m) for m in range(10)]
        + [_ny(2026, 11, 29, 12, 0)]
    ):
        clock.append(now)
        failed += _tick([step], now).failed
    assert attempts == [_ny(2026, 11, 29, 2, 0), _ny(2026, 11, 29, 3, 0), _ny(2026, 11, 29, 12, 0)]
    assert failed == 3
    if failure == "failed":
        assert {(line["polls"], line["outcome"]) for line in log} == {(1, "failed")}
    else:
        assert log == []


def test_a_busy_lock_leaves_the_slot_due(locks: _Locks) -> None:
    polls = _Polls()
    step = _slot_step(polls, [], time(3, 0))
    _tick([step], _ny(2026, 11, 29, 2, 0), polls)
    locks.busy.add(COMMS_INGEST_LOCK_KEY)
    assert _tick([step], _ny(2026, 11, 29, 3, 0), polls).skipped == 1
    locks.busy.clear()
    _tick([step], _ny(2026, 11, 29, 3, 1), polls)
    assert polls.at[1:] == [_ny(2026, 11, 29, 3, 1)]


def test_a_confirming_comms_run_never_holds_up_the_reports_slot(locks: _Locks) -> None:
    # S-5: the settle is not a sleep, so a comms run still confirming at 03:30
    # leaves the loop free; the PULSE slot runs on the 03:30 iteration.
    comms = _Polls(SlotPoll(True, 0), SlotPoll(True, 1))
    reports = _Polls()
    steps: list[SchedulerStep] = [
        _slot_step(comms, [], time(3, 0), confirms=20, settle=60),
        _slot_step(
            reports,
            [],
            time(3, 30),
            name="project_reports_ingest",
            lock_key=PROJECT_REPORTS_POLL_LOCK_KEY,
        ),
    ]
    _tick(steps, _ny(2026, 11, 29, 2, 0), comms, reports)
    _ticks(steps, _ny(2026, 11, 29, 3, 25), _ny(2026, 11, 29, 3, 30), comms, reports)
    assert reports.at[1:] == [_ny(2026, 11, 29, 3, 30)]
    assert comms.at[-1] == _ny(2026, 11, 29, 3, 30)  # still confirming, side by side


def test_slot_step_refuses_bad_shapes() -> None:
    with pytest.raises(ValueError, match="empty"):
        _slot_step(_Polls(), [])
    with pytest.raises(ValueError, match="sorted"):
        _slot_step(_Polls(), [], time(12, 0), time(3, 0))
    with pytest.raises(ValueError, match="positive"):
        _slot_step(_Polls(), [], time(3, 0), confirms=0)


# ---- the plane composition (S-1, interval regression) -------------------------------


class _Engine:
    def dispose(self) -> None:
        pass


class _Lifecycle:
    def __init__(self, counts: dict[str, int]) -> None:
        self.counts = counts
        self.polls = 0

    def poll_enabled(self, principal_id: str) -> tuple[IngestRunReport, ...]:
        self.polls += 1
        return (
            IngestRunReport(
                ingest_source_id="isrc_synthetic",
                trigger=IngestRunTrigger.SCHEDULE,
                dry_run=False,
                run_id="irun_synthetic",
                outcome=IngestRunOutcome.COMPLETED,
                counts=self.counts,
            ),
            IngestRunReport(
                ingest_source_id="isrc_synthetic_two",
                trigger=IngestRunTrigger.SCHEDULE,
                dry_run=False,
                run_id="irun_synthetic_two",
                outcome=IngestRunOutcome.COMPLETED,
                counts={"skipped_changing": 1},
            ),
        )


class _Restatus:
    """The WP-MS2 status sweep after the apply: nothing due."""

    def sweep(self, principal_id: str) -> RestatusReport:
        return RestatusReport(
            dry_run=False,
            verify=False,
            complete=True,
            rule_version="mail_status_v1",
            self_state="derived",
            counts=dict.fromkeys(RESTATUS_COUNT_KEYS, 0),
        )


class _Applier:
    def apply_pending(self, principal_id: str) -> MeetingSyncApplyReport:
        return MeetingSyncApplyReport(counts={})


def _composed(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> list[IntervalStep | SlotStep]:
    from apps import worker as worker_app

    _env(monkeypatch, {"MY_PA_COMMUNICATIONS_INGEST_ENABLED": "true", **env})
    seen: list[IntervalStep | SlotStep] = []
    lifecycle = _Lifecycle({"skipped_unstable": 2})
    monkeypatch.setattr(worker_app, "create_database_engine", lambda *a, **k: _Engine())
    monkeypatch.setattr(worker_app, "ingestion_lifecycle", lambda *a, **k: lifecycle)
    monkeypatch.setattr(worker_app, "meeting_sync_applier", lambda *a, **k: _Applier())
    monkeypatch.setattr(worker_app, "communications_restatus", lambda *a, **k: _Restatus())
    monkeypatch.setattr(worker_app, "_install_stop_handlers", lambda stop: None)
    # The vector index composes its own step (tests/unit/test_worker_vector_index.py); keep it
    # out so these tests see only the switches they set.
    monkeypatch.setattr(worker_app, "vector_index_steps", lambda *a, **k: [])

    def capture(engine: object, *, steps: list[object], **kwargs: object) -> CycleSchedulerRun:
        seen.extend(steps)  # type: ignore[arg-type]
        return CycleSchedulerRun()

    monkeypatch.setattr(worker_app, "run_scheduler_steps", capture)
    assert worker_app.main(["run", "--plane", "cycles", "--once"]) == 0
    return seen


def test_poll_at_composes_a_slot_step_and_says_the_interval_is_unused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (step,) = _composed(
        monkeypatch,
        {
            "MY_PA_COMMUNICATIONS_INGEST_POLL_AT": "03:00,12:00",
            "MY_PA_COMMUNICATIONS_INGEST_POLL_SECONDS": "600",
            "MY_PA_INGEST_SLOT_SETTLE_SECONDS": "30",
            "MY_PA_INGEST_SLOT_MAX_CONFIRMS": "4",
        },
    )
    assert isinstance(step, SlotStep)
    assert (step.slots, step.zone, step.settle_seconds, step.max_confirms) == (
        (time(3, 0), time(12, 0)),
        NEW_YORK,
        30,
        4,
    )
    # Both files left by the poll count as unsettled (S-2).
    assert step.poll_once() == SlotPoll(completed=True, unsettled=3)
    first = json.loads(capsys.readouterr().out.splitlines()[0])
    assert first == {
        "event": "comms_ingest.schedule",
        "mode": "slots",
        "slots": ["03:00", "12:00"],
        "timezone": "America/New_York",
        "settle_seconds": 30,
        "max_confirms": 4,
        "poll_seconds_set_but_unused": True,
    }


def test_empty_poll_at_keeps_the_interval_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (step,) = _composed(monkeypatch, {"MY_PA_COMMUNICATIONS_INGEST_POLL_SECONDS": "600"})
    assert isinstance(step, IntervalStep)
    assert step.interval_seconds == 600
    assert "schedule" not in capsys.readouterr().out
    assert step.run_once() is True


def test_the_reports_plane_takes_its_own_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps import worker as worker_app

    monkeypatch.setattr(worker_app, "project_reports_lifecycle", lambda *a, **k: _Lifecycle({}))
    monkeypatch.setattr(worker_app, "rederiver", lambda *a, **k: object())
    steps = _composed(
        monkeypatch,
        {
            "MY_PA_PROJECT_REPORTS_INGEST_ENABLED": "true",
            "MY_PA_PROJECT_REPORTS_INGEST_POLL_AT": "03:30",
        },
    )
    comms, reports = steps
    assert isinstance(comms, IntervalStep)
    assert isinstance(reports, SlotStep)
    assert (reports.name, reports.slots) == ("project_reports_ingest", (time(3, 30),))

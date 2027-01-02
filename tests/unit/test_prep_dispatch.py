"""MPI-DDEP D2: the prep dispatcher against the frozen C01 to C09 expectations.

Everything here is invented and in memory. The fakes copy three native facts read
in the source: a page says whether another follows, `prep.run.submit` replays
content it already holds, and it takes no expected version.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from my_pa.application import prep_dispatch_report
from my_pa.application.prep_dispatch import (
    Alert,
    AlertCode,
    CommitOutcome,
    Draft,
    NativePrepVersion,
    PrepDispatch,
    RenewalOutcome,
    SourceUnavailableError,
    SubmitRefusedError,
    SubmitUncertainError,
    TickReport,
    wake_again,
)
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep_dispatch import (
    Cohort,
    DependencyCheck,
    InvalidTransitionError,
    JobState,
    Phase,
    PhaseBudget,
    PrepDispatchPolicy,
    PrepJob,
    ReleaseEvidence,
    Stage,
    StageReceipt,
    StageState,
    WakeNotSentError,
    cohort_of,
    count_cohorts,
    readiness,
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
    fit_backward,
    fit_forward,
    is_business_day,
    roster_receipt,
)

ET = ZoneInfo("America/New_York")
MINUTE = timedelta(minutes=1)
RULES = EligibilityRules(
    excluded_series_titles=frozenset({"Synthetic Sub Meeting"}),
    excluded_titles=frozenset({"Place Holder Synthetic Review"}),
)
EVIDENCE = ReleaseEvidence("supervisor", "synthetic-receipt-1")
DEPS = (DependencyCheck("log", "v1"), DependencyCheck("mail", "v7"))


def et(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=ET).astimezone(UTC)  # type: ignore[arg-type,misc]


#: Monday 11 January 2027: an ordinary business day after an ordinary weekend.
MONDAY_8 = et(2027, 1, 11, 8)
FRIDAY_NOON = et(2027, 1, 8, 12)


def meeting(n: int, start: datetime = MONDAY_8, **changes: object) -> RosterEntry:
    base = RosterEntry(
        meeting_id=f"mtg_{n:032x}",
        version=1,
        status=MeetingStatus.SCHEDULED,
        title=f"Synthetic {n}",
        start_at=start,
        end_at=start + 60 * MINUTE,
        timezone_name="America/New_York",
        updated_at=et(2027, 1, 4, 9),
    )
    return replace(base, **changes)  # type: ignore[arg-type]


class Crash(BaseException):
    """The process ends here. Nothing in the code under test may catch it."""


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Source:
    rows: dict[str, RosterEntry] = field(default_factory=dict)
    page_size: int = 100
    pages_before_failure: int | None = None
    truncated: bool = False
    down: bool = False
    unreadable: set[str] = field(default_factory=set)

    def put(self, *entries: RosterEntry) -> None:
        self.rows.update({entry.meeting_id: entry for entry in entries})

    def page(self, window_from: datetime, window_until: datetime, after: str | None) -> RosterPage:
        if self.down:
            raise SourceUnavailableError
        rows = sorted(
            (r for r in self.rows.values() if window_from <= r.start_at < window_until),
            key=lambda r: (r.start_at, r.meeting_id),
        )
        first = 0 if after is None else [r.meeting_id for r in rows].index(after) + 1
        if self.pages_before_failure is not None and first >= (
            self.pages_before_failure * self.page_size
        ):
            raise SourceUnavailableError
        shown = tuple(rows[first : first + self.page_size])
        return RosterPage(shown, self.truncated or first + len(shown) < len(rows))

    def occurrence(self, meeting_id: str) -> RosterEntry | None:
        if self.down or meeting_id in self.unreadable:
            raise SourceUnavailableError
        return self.rows.get(meeting_id)


@dataclass
class Memory:
    """The ledger contract in memory: every write compares the row version."""

    jobs: dict[str, PrepJob] = field(default_factory=dict)
    before_replace: Callable[[PrepJob], None] = lambda job: None
    after_replace: Callable[[PrepJob], None] = lambda job: None
    #: The ledger's own clock, the only one there is.
    clock: Callable[[], datetime] = lambda: FRIDAY_NOON

    def insert(self, job: PrepJob) -> bool:
        return self.jobs.setdefault(job.job_id, job) is job

    def replace(self, job: PrepJob, expected_row_version: int) -> bool:
        self.before_replace(job)
        if self.jobs[job.job_id].row_version != expected_row_version:
            return False
        self.jobs[job.job_id] = job
        self.after_replace(job)
        return True

    def renew(self, job: PrepJob, expected_row_version: int) -> bool:
        self.before_replace(job)
        lease = self.jobs[job.job_id].lease_until
        if lease is None or lease <= self.clock():
            return False
        return Memory.replace(
            replace(self, before_replace=lambda job: None), job, expected_row_version
        )

    def expire(self, job: PrepJob, expected_row_version: int) -> bool:
        self.before_replace(job)
        lease = self.jobs[job.job_id].lease_until
        if lease is None or lease > self.clock():
            return False
        return Memory.replace(
            replace(self, before_replace=lambda job: None), job, expected_row_version
        )

    def now(self) -> datetime:
        return self.clock()

    def closed_since(self, native_deadline: datetime) -> Sequence[PrepJob]:
        return [
            j
            for j in self.jobs.values()
            if j.state.terminal and j.native_deadline >= native_deadline
        ]

    def get(self, job_id: str) -> PrepJob | None:
        return self.jobs.get(job_id)

    def open_page(self, after: tuple[datetime, str] | None, limit: int) -> Sequence[PrepJob]:
        rows = sorted(
            (j for j in self.jobs.values() if not j.state.terminal),
            key=lambda j: (j.native_deadline, j.job_id),
        )
        return [j for j in rows if after is None or (j.native_deadline, j.job_id) > after][:limit]

    def latest_revision(self, meeting_id: str) -> Sequence[PrepJob]:
        mine = [j for j in self.jobs.values() if j.meeting_id == meeting_id]
        last = max((j.schedule_revision for j in mine), default=0)
        return sorted((j for j in mine if j.schedule_revision == last), key=lambda j: j.phase)


@dataclass
class Native:
    clock: Clock
    versions: dict[str, list[NativePrepVersion]] = field(default_factory=dict)
    sent: list[str] = field(default_factory=list)
    before_store: Callable[[str], None] = lambda meeting_id: None
    after_store: Callable[[str], None] = lambda meeting_id: None
    unreadable: bool = False

    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        if self.unreadable:
            raise SourceUnavailableError
        return tuple(self.versions.get(meeting_id, ()))

    def store(self, meeting_id: str, digest: str) -> None:
        rows = self.versions.setdefault(meeting_id, [])
        if all(row.digest != digest for row in rows):
            rows.append(NativePrepVersion(len(rows) + 1, digest, self.clock.now))

    def submit(self, meeting_id: str, digest: str) -> None:
        self.sent.append(meeting_id)
        self.before_store(meeting_id)
        self.store(meeting_id, digest)
        self.after_store(meeting_id)


@dataclass
class Lock:
    held_by: str | None = None

    def acquire(self, holder: str) -> bool:
        if self.held_by is not None:
            return False
        self.held_by = holder
        return True

    def release(self, holder: str) -> None:
        if self.held_by == holder:
            self.held_by = None

    def holder(self) -> str | None:
        return self.held_by


@dataclass
class Wakes:
    nonces: list[str] = field(default_factory=list)
    broken: bool | Exception = False

    def emit(self, nonce: str) -> None:
        if self.broken:
            raise self.broken if isinstance(self.broken, Exception) else RuntimeError("synthetic")
        self.nonces.append(nonce)


class World:
    def __init__(self, now: datetime = FRIDAY_NOON, **policy: object) -> None:
        self.clock = Clock(now)
        self.source, self.ledger, self.lock = Source(), Memory(clock=self.clock), Lock()
        self.native, self.wakes = Native(self.clock), Wakes()
        self.minted = 0
        self.policy = PrepDispatchPolicy(**policy)  # type: ignore[arg-type]
        self.rules = RULES
        self.restart()

    def restart(self) -> None:
        """A new process over the same durable state."""
        self.service = PrepDispatch(
            source=self.source,
            ledger=self.ledger,
            prep=self.native,
            lock=self.lock,
            token=self.token,
            policy=self.policy,
            rules=self.rules,
            wake=self.wakes,
        )

    def token(self) -> str:
        self.minted += 1
        return f"token-{self.minted}"

    def at(self, now: datetime, calendar: CalendarObservation | None = None) -> TickReport:
        self.clock.now = now
        return self.service.tick(calendar)

    def job(self, n: int, phase: Phase = Phase.INITIAL) -> PrepJob:
        jobs = self.ledger.latest_revision(f"mtg_{n:032x}")
        return next(job for job in jobs if job.phase is phase)

    def draft(self, job: PrepJob, digest: str | None = "", **changes: object) -> Draft:
        history = self.native.versions.get(job.meeting_id, [])
        base = Draft(
            digest=f"brief-{job.job_id}-{job.attempt}" if digest == "" else digest,
            source_version=self.source.rows[job.meeting_id].version,
            expected_head=history[-1].version if history else 0,
            evidence_cutoff=self.clock.now,
            dependencies=DEPS,
        )
        return replace(base, **changes)  # type: ignore[arg-type]

    def claimed(self, n: int = 1, start: datetime = MONDAY_8) -> PrepJob:
        """Meeting `n`, planned, offered and claimed at its normal time."""
        self.source.put(meeting(n, start))
        self.at(start - 240 * MINUTE)
        job = self.service.claim_next()
        assert job is not None
        return job

    def commit(self, job: PrepJob, **changes: object) -> CommitOutcome:
        assert job.claim_token is not None
        return self.service.commit(job.job_id, job.claim_token, self.draft(job, **changes))  # type: ignore[arg-type]

    def published(self, n: int = 1, start: datetime = MONDAY_8) -> PrepJob:
        job = self.claimed(n, start)
        self.clock.now += 40 * MINUTE
        assert self.commit(job) is CommitOutcome.VERIFIED
        return self.job(n)


def codes(report: TickReport) -> set[AlertCode]:
    return {alert.code for alert in report.alerts}


# ---------------------------------------------------- C01: early and prior-day work


def baseline_may_run(now: datetime, start: datetime, *, import_ok: bool, first: bool) -> bool:
    """Today's task rules, as its directive states them. A model for contrast only."""
    local = now.astimezone(ET)
    window = is_business_day(local.date()) and 6 <= local.hour <= 17
    today = first and start.astimezone(ET).date() == local.date()
    return window and import_ok and start > now and (today or start <= now + timedelta(hours=2))


def test_c01_baseline_cannot_reach_two_hours_before_an_early_monday_meeting() -> None:
    minutes = [MONDAY_8 - n * MINUTE for n in range(0, 60 * 72)]
    runs = [m for m in minutes if baseline_may_run(m, MONDAY_8, import_ok=True, first=True)]
    assert min(runs) == et(2027, 1, 11, 6)
    assert not any(baseline_may_run(m, MONDAY_8, import_ok=False, first=True) for m in minutes)


def test_c01_candidate_opens_before_dawn_and_not_on_the_weekend() -> None:
    world = World(evening=None)
    world.source.put(meeting(1))
    opened = []
    now = FRIDAY_NOON
    while now < MONDAY_8 - 180 * MINUTE:
        if world.at(now).offered:
            opened.append(now)
            break
        now += 5 * MINUTE
    assert opened == [et(2027, 1, 11, 3, 45)]
    job = world.job(1)
    assert (job.native_deadline, job.device_deadline) == (et(2027, 1, 11, 5), et(2027, 1, 11, 6))


def test_c01_a_meeting_too_early_for_its_own_day_is_prepared_the_business_day_before() -> None:
    # 02:00 on the Tuesday after a closed Monday: due on that Monday at 23:00,
    # so Friday is the latest, ending at 23:59.
    start = et(2027, 1, 19, 2)
    world = World(evening=None)
    world.source.put(meeting(1, start))
    assert not world.at(et(2027, 1, 15, 22, 43)).offered
    assert world.at(et(2027, 1, 15, 22, 44)).offered == (world.job(1).job_id,)


@pytest.mark.parametrize(
    ("start", "opens"),
    [
        (et(2027, 1, 12, 8, 15), et(2027, 1, 11, 22)),  # Tuesday
        (et(2027, 1, 12, 10, 59), et(2027, 1, 11, 22)),
        (et(2027, 1, 12, 11), et(2027, 1, 12, 6, 45)),  # the briefing is done by then
        (et(2027, 1, 12, 13), et(2027, 1, 12, 8, 45)),
        (et(2027, 1, 11, 8, 15), et(2027, 1, 10, 22)),  # Monday: on the Sunday
        (et(2027, 1, 19, 8, 15), et(2027, 1, 15, 22)),  # after a holiday on the Monday
        (et(2027, 3, 15, 8, 15), et(2027, 3, 14, 22)),  # across the change of the clocks
    ],
)
def test_c01_an_early_first_prep_begins_at_ten_on_the_evening_before(
    start: datetime, opens: datetime
) -> None:
    world = World(opens - 60 * MINUTE)
    world.source.put(meeting(1, start))
    assert not world.at(opens - MINUTE).offered
    assert world.at(opens).offered == (world.job(1).job_id,)
    # Only the beginning is earlier. What is late stays what it was.
    assert world.job(1).native_deadline == start - 180 * MINUTE


def test_c01_the_refresh_of_an_early_meeting_stays_in_the_morning() -> None:
    start = et(2027, 1, 12, 8, 15)
    world = World(et(2027, 1, 11, 21))
    world.source.put(meeting(1, start))
    world.at(et(2027, 1, 11, 22))
    job = world.service.claim_next()
    assert job is not None
    world.clock.now += 40 * MINUTE
    assert world.commit(job) is CommitOutcome.VERIFIED
    assert not world.at(et(2027, 1, 12, 6, 54)).offered
    assert world.at(et(2027, 1, 12, 6, 55)).offered == (world.job(1, Phase.REFRESH).job_id,)


def test_c01_what_the_friday_did_not_finish_goes_on_after_the_closed_days() -> None:
    world = World(et(2027, 1, 15, 21))
    for n in (1, 2, 3):
        world.source.put(meeting(n, et(2027, 1, 19, 7 + n)))
    assert len(world.at(et(2027, 1, 15, 22)).offered) == 2
    claimed = [world.service.claim_next(), world.service.claim_next()]
    world.clock.now = et(2027, 1, 15, 23, 20)
    for job in claimed:
        assert job is not None and world.commit(job) is CommitOutcome.VERIFIED
    assert not world.at(et(2027, 1, 15, 23, 31)).offered  # it would end on the Saturday
    assert not world.at(et(2027, 1, 17, 22)).offered  # a Sunday before a closed Monday
    assert not world.at(et(2027, 1, 18, 22)).offered
    assert world.at(et(2027, 1, 19, 0)).offered == (world.job(3).job_id,)


def test_c01_the_sunday_evening_works_on_into_the_monday_and_not_before_ten() -> None:
    world = World(et(2027, 1, 8, 21))
    for n in (1, 2, 3):
        world.source.put(meeting(n, et(2027, 1, 11, 7 + n)))
    for moment in (et(2027, 1, 8, 22), et(2027, 1, 9, 22), et(2027, 1, 10, 21, 59)):
        assert not world.at(moment).offered
    assert len(world.at(et(2027, 1, 10, 22)).offered) == 2
    claimed = [world.service.claim_next(), world.service.claim_next()]
    world.clock.now = et(2027, 1, 10, 23, 20)
    for job in claimed:
        assert job is not None and world.commit(job) is CommitOutcome.VERIFIED
    assert world.at(et(2027, 1, 10, 23, 30)).offered == (world.job(3).job_id,)
    last = world.service.claim_next()
    world.clock.now = et(2027, 1, 11, 0, 20)
    assert last is not None and world.commit(last) is CommitOutcome.VERIFIED


def test_work_whose_researchers_are_busy_is_not_offered_and_loses_no_attempt() -> None:
    until = et(2027, 1, 11, 6, 30)

    def free(at: datetime, budget: PhaseBudget) -> datetime:
        return until if budget.work == 60 * MINUTE and et(2027, 1, 11, 1, 45) < at < until else at

    world = World(et(2027, 1, 11, 4))
    world.service.free_from = free
    world.source.put(meeting(1, et(2027, 1, 11, 10, 45)))  # first seen at 4:00
    for moment in (et(2027, 1, 11, 4), et(2027, 1, 11, 6, 29)):
        report = world.at(moment)
        assert not report.offered
        assert AlertCode.AT_RISK not in codes(report)
        assert world.service.claim_next() is None
    assert world.at(until).offered == (world.job(1).job_id,)
    assert world.job(1).attempt == 0


def test_a_prep_that_cannot_be_on_time_takes_no_slot_from_one_that_can() -> None:
    until = et(2027, 1, 11, 6, 30)
    world = World(et(2027, 1, 11, 4))
    world.service.late_is_refused = True
    world.service.free_from = lambda at, budget: max(at, until)
    for n, (hour, minute) in enumerate(((9, 45), (10, 0), (11, 30)), 1):
        world.source.put(meeting(n, et(2027, 1, 11, hour, minute)))
    report = world.at(et(2027, 1, 11, 4))
    risky = {a.job_id for a in report.alerts if a.code is AlertCode.AT_RISK}
    assert not report.offered and risky == {world.job(1).job_id, world.job(2).job_id}
    assert AlertCode.TARGET_PASSED in codes(world.at(et(2027, 1, 11, 7, 1)))
    offered = world.at(et(2027, 1, 11, 7, 15)).offered
    assert offered == (world.job(3).job_id,)
    claimed = world.service.claim_next()
    assert claimed is not None and claimed.job_id == world.job(3).job_id
    assert world.service.claim_next() is None


def test_an_offer_that_became_too_late_is_not_claimed_and_gives_its_slot_back() -> None:
    world = World(et(2027, 1, 11, 7))
    world.service.late_is_refused = True
    world.source.put(meeting(1, et(2027, 1, 11, 11, 5)))  # due 8:05, so until 7:04
    assert world.at(et(2027, 1, 11, 7, 3)).offered
    world.clock.now = et(2027, 1, 11, 7, 5)
    assert world.service.claim_next() is None
    assert not world.at(et(2027, 1, 11, 7, 5)).offered
    job = world.job(1)
    assert (job.state, job.reason, job.attempt) == (JobState.PLANNED, "too_late_to_prepare", 0)
    world.service.late_is_refused = False  # without the exchange a late prep is made all the same
    assert world.at(et(2027, 1, 11, 7, 6)).offered


def test_an_offer_that_outlived_its_hours_is_not_claimed() -> None:
    world = World(et(2027, 1, 11, 1, 44))
    world.source.put(meeting(1, et(2027, 1, 11, 8, 15)))
    assert world.at(et(2027, 1, 11, 1, 44)).offered
    world.service.free_from = lambda at, budget: et(2027, 1, 11, 6, 30)
    world.clock.now += 5 * MINUTE
    assert world.service.claim_next() is None


@pytest.mark.parametrize(
    ("at", "opened"),
    [
        (et(2027, 1, 8, 23, 59), True),
        (et(2027, 1, 9, 23), False),  # Saturday
        (et(2027, 1, 10, 12), False),  # Sunday, by day
        (et(2027, 1, 10, 22), True),
        (et(2027, 1, 17, 22), False),  # Sunday before a holiday
        (et(2027, 1, 18, 12), False),  # the holiday
        (et(2027, 11, 25, 0, 10), False),  # Thanksgiving, a Thursday
    ],
)
def test_renewal_commit_and_forecast_know_the_same_open_hours(at: datetime, opened: bool) -> None:
    world = World()
    assert world.service._open_day(at) is opened
    assert prep_dispatch_report._open_day(at, world.policy) is opened


def test_c01_work_that_waits_over_a_weekend_is_forecast_for_the_sunday_evening() -> None:
    hour, zone = 60 * MINUTE, ET
    assert fit_forward(et(2027, 1, 8, 23, 30), hour, zone) == et(2027, 1, 10, 22)
    assert fit_forward(et(2027, 1, 9, 12), hour, zone) == et(2027, 1, 10, 22)
    assert fit_forward(et(2027, 1, 10, 22, 30), hour, zone) == et(2027, 1, 10, 22, 30)
    assert fit_forward(et(2027, 1, 16, 12), hour, zone) == et(2027, 1, 19)
    assert fit_backward(et(2027, 1, 10, 22, 59), hour, zone) == et(2027, 1, 8, 22, 59)


@pytest.mark.parametrize("day", [16, 17, 18])
def test_c01_nothing_is_offered_on_a_weekend_even_when_overdue(day: int) -> None:
    world = World(et(2027, 1, day, 12))
    world.source.put(meeting(1, et(2027, 1, 19, 2)))
    report = world.at(et(2027, 1, day, 12))
    assert report.offered == ()
    assert AlertCode.AT_RISK in codes(report)


# ------------------------------------------------------------ C02: calendar edges


@pytest.mark.parametrize(
    ("day", "open_day"),
    [
        (date(2027, 1, 1), False),  # Friday, New Year's Day
        (date(2027, 7, 5), False),  # 4 July 2027 is a Sunday
        (date(2027, 12, 24), False),  # Christmas 2027 is a Saturday
        (date(2027, 12, 31), False),  # New Year's Day 2028 is a Saturday
        (date(2028, 1, 3), True),
        (date(2027, 7, 2), True),
        (date(2027, 11, 25), False),
        (date(2027, 11, 26), True),
    ],
)
def test_c02_observed_holidays(day: date, open_day: bool) -> None:
    assert is_business_day(day) is open_day


def test_c02_work_before_a_long_weekend_moves_across_the_year() -> None:
    # Monday 4 January 2027, 01:00. Friday is New Year's Day: Thursday it is.
    end = et(2027, 1, 4, 1) - 180 * MINUTE
    assert fit_backward(end, 60 * MINUTE, ET) == et(2026, 12, 31, 22, 59)


@pytest.mark.parametrize(
    ("start", "native_utc"),
    [
        (et(2027, 3, 12, 8), datetime(2027, 3, 12, 10, tzinfo=UTC)),  # EST
        (et(2027, 3, 15, 8), datetime(2027, 3, 15, 9, tzinfo=UTC)),  # EDT
        (et(2027, 11, 5, 8), datetime(2027, 11, 5, 9, tzinfo=UTC)),
        (et(2027, 11, 8, 8), datetime(2027, 11, 8, 10, tzinfo=UTC)),
    ],
)
def test_c02_deadlines_are_exact_hours_on_both_sides_of_a_dst_change(
    start: datetime, native_utc: datetime
) -> None:
    world = World(start - timedelta(days=5))
    world.source.put(meeting(1, start))
    world.at(start - timedelta(days=5))
    assert world.job(1).native_deadline == native_utc


def test_c02_the_two_readings_of_a_repeated_hour_are_two_meetings() -> None:
    # 01:30 on 7 November 2027 happens twice. Both rows are on a Sunday: no prep.
    first = datetime(2027, 11, 7, 5, 30, tzinfo=UTC)
    rows = [meeting(1, first), meeting(2, first + 60 * MINUTE, title="Synthetic 1")]
    assert {r.start_at.astimezone(ET).hour for r in rows} == {1}
    world = World(first - timedelta(days=3))
    world.source.put(*rows)
    report = world.at(first - timedelta(days=3))
    assert report.dispositions == {Disposition.NON_BUSINESS_DAY: 2}


@pytest.mark.parametrize(
    "changes",
    [
        {"end_at": MONDAY_8 - MINUTE},
        {"end_at": MONDAY_8},
        {"timezone_name": "Mars/Olympus"},
        {"timezone_name": ""},
        {"end_at": datetime(2027, 1, 11, 9)},
    ],
)
def test_c02_an_invalid_time_is_held_and_never_guessed(changes: dict[str, object]) -> None:
    world = World()
    world.source.put(meeting(1, **changes))
    report = world.at(FRIDAY_NOON)
    assert report.dispositions == {Disposition.HELD_INVALID_TIME: 1}
    assert world.ledger.jobs == {}


# ------------------------------------------------ C03: late, moved, cancelled, gone


def test_c03_a_late_addition_is_offered_at_once_and_never_called_on_time() -> None:
    world = World(MONDAY_8 - 100 * MINUTE)
    world.source.put(meeting(1))
    report = world.at(MONDAY_8 - 100 * MINUTE)
    assert len(report.offered) == 1
    assert AlertCode.TARGET_PASSED in codes(report)
    assert world.job(1).late_notice
    job = world.service.claim_next()
    assert job is not None
    world.clock.now += 50 * MINUTE
    assert world.commit(job) is CommitOutcome.VERIFIED
    assert count_cohorts(world.ledger.jobs.values())[Phase.INITIAL][Cohort.LATE] == 1


@pytest.mark.parametrize("shift", [-120, 60, 24 * 60])
def test_c03_a_moved_meeting_gets_a_new_job_that_points_back(shift: int) -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    old = world.job(1)
    start = MONDAY_8 + shift * MINUTE
    world.source.put(meeting(1, start, version=2))
    world.at(FRIDAY_NOON + 30 * MINUTE)
    new = world.job(1)
    assert world.ledger.jobs[old.job_id].state is JobState.SUPERSEDED
    assert (new.schedule_revision, new.predecessor_job_id) == (2, old.job_id)
    assert new.native_deadline == start - 180 * MINUTE
    assert (new.known_at, new.meeting_known_at) == (FRIDAY_NOON + 30 * MINUTE, FRIDAY_NOON)


def test_c03_moved_away_and_back_is_a_third_job_not_the_first_again() -> None:
    world = World()
    for step, start in enumerate((MONDAY_8, MONDAY_8 + 60 * MINUTE, MONDAY_8)):
        world.source.put(meeting(1, start, version=step + 1))
        world.at(FRIDAY_NOON + step * MINUTE)
    assert world.job(1).schedule_revision == 3
    assert len(world.ledger.jobs) == 6


def test_c03_a_meeting_moved_into_the_past_keeps_no_open_job() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    world.source.put(meeting(1, FRIDAY_NOON - 60 * MINUTE, version=2))
    world.at(FRIDAY_NOON + MINUTE)
    assert {job.state for job in world.ledger.jobs.values()} == {JobState.SUPERSEDED}


@pytest.mark.parametrize(
    "changes",
    [
        {"status": MeetingStatus.CANCELLED},
        {"title": "Canceled: Synthetic 1"},
        {"title": "[CANCELLED] Synthetic 1"},
        {"title": "Cancelled - Synthetic 1"},
    ],
)
def test_c03_an_explicit_cancellation_ends_the_jobs(changes: dict[str, object]) -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    world.source.put(meeting(1, version=2, **changes))
    world.at(FRIDAY_NOON + MINUTE)
    assert {job.state for job in world.ledger.jobs.values()} == {JobState.CANCELLED}


def test_c03_a_title_about_cancellation_is_not_a_cancellation() -> None:
    world = World()
    world.source.put(meeting(1, title="Cancelled orders review"))
    assert world.at(FRIDAY_NOON).dispositions == {Disposition.ELIGIBLE: 1}


def test_c03_a_reinstated_meeting_is_planned_again() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    world.source.put(meeting(1, version=2, status=MeetingStatus.CANCELLED))
    world.at(FRIDAY_NOON + MINUTE)
    world.source.put(meeting(1, version=3))
    world.at(FRIDAY_NOON + 2 * MINUTE)
    assert (world.job(1).state, world.job(1).schedule_revision) == (JobState.PLANNED, 2)


def test_c03_absent_or_unreadable_is_held_and_comes_back() -> None:
    world = World()
    world.source.put(meeting(1), meeting(2))
    world.at(FRIDAY_NOON)
    gone = world.source.rows.pop(meeting(1).meeting_id)
    report = world.at(FRIDAY_NOON + MINUTE)
    assert (world.job(1).state, world.job(1).reason) == (JobState.HELD, "source_absent")
    assert AlertCode.HELD in codes(report)
    assert world.job(2).state is JobState.PLANNED
    world.source.put(gone)
    world.at(FRIDAY_NOON + 2 * MINUTE)
    assert world.job(1).state is JobState.PLANNED
    world.source.down = True
    world.at(FRIDAY_NOON + 3 * MINUTE)
    assert world.job(1).reason == "source_unavailable"


def test_c03_nothing_is_offered_claimed_or_sent_after_the_start() -> None:
    world = World()
    job = world.claimed()
    world.clock.now = MONDAY_8
    assert world.service.claim_next() is None
    assert world.commit(job) is CommitOutcome.NOT_YOUR_CLAIM
    report = world.at(MONDAY_8)
    assert (report.offered, world.native.sent) == ((), [])
    assert world.job(1).state is JobState.MISSED
    assert AlertCode.MISSED in codes(report)
    cohorts = count_cohorts(world.ledger.jobs.values())[Phase.INITIAL]
    assert (cohorts[Cohort.MISSED], cohorts[Cohort.MISSED_LATE_NOTICE]) == (1, 0)


# ----------------------------------------- C04: whole roster, calendar as a monitor


def copy_of(entry: RosterEntry, **changes: object) -> CalendarCopy:
    base = CalendarCopy(entry.meeting_id, entry.start_at, False, entry.updated_at)
    return replace(base, **changes)  # type: ignore[arg-type]


LATER, EARLIER = et(2027, 1, 7, 9), et(2027, 1, 2, 9)


@pytest.mark.parametrize(
    ("seen", "note"),
    [
        (CalendarObservation(CalendarState.UNAVAILABLE), CalendarNote.UNAVAILABLE),
        (CalendarObservation(CalendarState.INCOMPLETE), CalendarNote.INCOMPLETE),
        (CalendarObservation(CalendarState.COMPLETE), CalendarNote.MISSING),
        (
            CalendarObservation(
                CalendarState.COMPLETE,
                (copy_of(meeting(1), start_at=FRIDAY_NOON, updated_at=EARLIER),),
            ),
            CalendarNote.LAGGING,
        ),
        (
            CalendarObservation(CalendarState.COMPLETE, (copy_of(meeting(1)),) * 2),
            CalendarNote.REPEATED,
        ),
        (
            CalendarObservation(
                CalendarState.COMPLETE, (copy_of(meeting(1)), copy_of(meeting(1), meeting_id=None))
            ),
            CalendarNote.UNIDENTIFIED,
        ),
    ],
)
def test_c04_a_failed_late_or_missing_copy_is_noted_and_does_not_block(
    seen: CalendarObservation, note: CalendarNote
) -> None:
    assert not baseline_may_run(et(2027, 1, 11, 7), MONDAY_8, import_ok=False, first=True)
    world = World()
    world.source.put(meeting(1))
    report = world.at(et(2027, 1, 11, 4), seen)
    assert note in {found for _, found in report.calendar}
    assert report.offered == (world.job(1).job_id,)


@pytest.mark.parametrize("changes", [{"start_at": MONDAY_8 + MINUTE}, {"cancelled": True}])
def test_c04_a_later_contradiction_holds_only_its_own_meeting(changes: dict[str, object]) -> None:
    world = World()
    world.source.put(meeting(1), meeting(2))
    copies = (copy_of(meeting(1), updated_at=LATER, **changes), copy_of(meeting(2)))
    conflict = CalendarObservation(CalendarState.COMPLETE, copies)
    report = world.at(et(2027, 1, 11, 4), conflict)
    assert report.offered == (world.job(2).job_id,)
    assert world.job(1).reason == "held_calendar_conflict"
    # No look at the calendar is no evidence that the conflict is over.
    world.at(et(2027, 1, 11, 4, 1))
    assert world.job(1).state is JobState.HELD
    clean = CalendarObservation(CalendarState.COMPLETE, (copy_of(meeting(1)), copy_of(meeting(2))))
    world.at(et(2027, 1, 11, 4, 2), clean)
    assert world.job(1).state is not JobState.HELD


def test_c04_a_matching_title_and_time_never_becomes_an_identity() -> None:
    world = World()
    world.source.put(meeting(1))
    stranger = copy_of(meeting(1), meeting_id=None, cancelled=True, updated_at=LATER)
    seen = CalendarObservation(CalendarState.COMPLETE, (stranger,))
    report = world.at(et(2027, 1, 11, 4), seen)
    assert set(report.calendar) == {
        (None, CalendarNote.UNIDENTIFIED),
        (meeting(1).meeting_id, CalendarNote.MISSING),
    }
    assert len(report.offered) == 1


def test_c04_duplicate_native_rows_are_both_held() -> None:
    world = World()
    world.source.put(meeting(1), meeting(2, title="Synthetic  1"), meeting(3))
    report = world.at(FRIDAY_NOON)
    assert report.dispositions == {Disposition.HELD_DUPLICATE: 2, Disposition.ELIGIBLE: 1}
    assert {world.job(n).state for n in (1, 2)} == {JobState.HELD}


def test_c04_every_page_is_read_and_every_row_is_counted_once() -> None:
    world = World()
    world.source.page_size = 7
    world.source.put(*(meeting(n, MONDAY_8 + n * MINUTE) for n in range(1, 31)))
    world.source.put(meeting(31, status=MeetingStatus.CANCELLED), meeting(32, et(2027, 1, 9, 9)))
    report = world.at(FRIDAY_NOON)
    assert report.roster is not None
    assert (report.roster.pages, report.roster.complete) == (5, True)
    assert sum(report.dispositions.values()) == len(report.roster.entries) == 32


def test_c04_a_row_seen_twice_means_the_roster_moved_while_it_was_read() -> None:
    page = RosterPage((meeting(1),), has_more=True)
    seen = roster_receipt(
        [page, RosterPage((meeting(1, version=2),), has_more=False)],
        window_from=FRIDAY_NOON,
        window_until=MONDAY_8,
        observed_at=FRIDAY_NOON,
    )
    assert (seen.terminal, seen.complete, len(seen.entries)) == (True, False, 1)


@pytest.mark.parametrize("fault", ["truncated", "second_page_fails"])
def test_c04_a_partial_roster_plans_nothing_new_but_serves_proven_jobs(fault: str) -> None:
    world = World()
    world.source.page_size = 2
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    world.source.put(*(meeting(n) for n in range(2, 6)))
    if fault == "truncated":
        world.source.truncated = True
    else:
        world.source.pages_before_failure = 1
    report = world.at(et(2027, 1, 11, 4))
    assert AlertCode.ROSTER_INCOMPLETE in codes(report)
    assert {job.meeting_id for job in world.ledger.jobs.values()} == {meeting(1).meeting_id}
    assert report.offered == (world.job(1).job_id,)


# ------------------------------------------------------------------- C05: exclusions


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"title": "Place Holder Synthetic Review"}, Disposition.EXCLUDED),
        ({"title": "  Place  Holder\tSynthetic Review "}, Disposition.EXCLUDED),
        ({"title": "Synthetic Review"}, Disposition.ELIGIBLE),
        ({"title": "Place Holder Synthetic Review 2"}, Disposition.ELIGIBLE),
        ({"series_title": "Synthetic  Sub Meeting"}, Disposition.EXCLUDED),
        ({"series_title": "Synthetic Weekly Call"}, Disposition.ELIGIBLE),
        ({"start_at": et(2027, 1, 11), "end_at": et(2027, 1, 12)}, Disposition.ALL_DAY),
        ({"start_at": et(2027, 1, 11), "end_at": et(2027, 1, 11, 1)}, Disposition.ELIGIBLE),
        ({"start_at": et(2027, 1, 18, 9), "end_at": None}, Disposition.NON_BUSINESS_DAY),
    ],
)
def test_c05_exclusions_are_exact(changes: dict[str, object], expected: Disposition) -> None:
    world = World()
    world.source.put(replace(meeting(1), **changes))  # type: ignore[arg-type]
    assert world.at(FRIDAY_NOON).dispositions == {expected: 1}


def test_c05_a_series_is_excluded_by_its_id_whatever_its_title() -> None:
    series = "mser_0000000000000001"
    rules = replace(RULES, excluded_series_ids=frozenset({series}))
    world = World()
    world.rules = rules
    world.restart()
    world.source.put(
        meeting(1, meeting_series_id=series, series_title="A new title"),
        meeting(2, meeting_series_id="mser_0000000000000002"),
        meeting(3, MONDAY_8 + MINUTE),
    )
    assert world.at(FRIDAY_NOON).dispositions == {Disposition.EXCLUDED: 1, Disposition.ELIGIBLE: 2}


def test_c05_a_dated_exclusion_ends_with_its_date() -> None:
    world = World()
    world.rules = replace(
        RULES, excluded_on=frozenset({(date(2027, 1, 11), meeting(1).meeting_id)})
    )
    world.restart()
    world.source.put(meeting(1))
    assert world.at(FRIDAY_NOON).dispositions == {Disposition.EXCLUDED_ON_DATE: 1}
    world.source.put(meeting(1, MONDAY_8 + timedelta(days=1), version=2))
    assert world.at(FRIDAY_NOON + MINUTE).dispositions == {Disposition.ELIGIBLE: 1}


# ---------------------------------------------------------------- C06: load and order


def run_day(world: World, until: datetime, step: int = 5) -> list[TickReport]:
    """Tick on a grid; each worker takes the full assumed time, then commits."""
    running: dict[str, tuple[datetime, PrepJob]] = {}
    reports: list[TickReport] = []
    while world.clock.now < until:
        now = world.clock.now
        for job_id, (done, job) in sorted(running.items()):
            if done <= now:
                changes = {"digest": None, "material": False} if job.phase is Phase.REFRESH else {}
                assert world.commit(job, **changes) in (
                    CommitOutcome.VERIFIED,
                    CommitOutcome.NO_CHANGE,
                )
                del running[job_id]
        reports.append(world.at(now))
        while (job := world.service.claim_next()) is not None:
            running[job.job_id] = (now + world.policy.budget(job.phase).work, job)
        assert len(running) <= world.policy.research_slots
        world.clock.now = now + step * MINUTE
    return reports


def test_c06_six_meetings_at_one_time_are_all_on_time_on_two_slots() -> None:
    world = World(et(2027, 1, 11, 0))
    world.source.put(*(meeting(n) for n in range(1, 7)))
    run_day(world, MONDAY_8)
    cohorts = count_cohorts(world.ledger.jobs.values())
    assert cohorts[Phase.INITIAL][Cohort.ON_TIME] == 6
    refresh = cohorts[Phase.REFRESH]
    assert refresh[Cohort.ON_TIME] == 6
    assert sum(refresh.values()) == 6


def test_c06_settled_rows_never_hide_open_ones() -> None:
    world = World(et(2027, 1, 11, 9), research_slots=30)
    world.source.put(*(meeting(n, et(2027, 1, 11, 10) + n * MINUTE) for n in range(1, 61)))
    world.at(et(2027, 1, 11, 9))
    for job in list(world.ledger.jobs.values()):
        if not job.state.terminal:
            world.ledger.jobs[job.job_id] = replace(job, state=JobState.CANCELLED)
    world.source.rows.clear()
    late = [meeting(100 + n, et(2027, 1, 11, 14) + n * MINUTE) for n in range(25)]
    world.source.put(*late)
    report = world.at(et(2027, 1, 11, 11))
    assert {world.ledger.jobs[i].meeting_id for i in report.offered} == {m.meeting_id for m in late}


def test_c06_admission_is_bounded_and_a_shortfall_is_said_before_the_miss() -> None:
    world = World(MONDAY_8 - 240 * MINUTE)
    world.source.put(*(meeting(n) for n in range(1, 7)))
    report = world.at(MONDAY_8 - 240 * MINUTE)
    assert (len(report.offered), report.waiting) == (2, 4)
    at_risk = {a.job_id for a in report.alerts if a.code is AlertCode.AT_RISK}
    initial = {world.job(n).job_id for n in range(1, 7)}
    assert len(at_risk & initial) == 4


def test_c06_a_lost_cause_does_not_take_a_slot_from_a_job_that_can_be_on_time() -> None:
    now = et(2027, 1, 11, 9)
    world = World(now, research_slots=1)
    world.source.put(meeting(1, now + 30 * MINUTE), meeting(2, now + 245 * MINUTE))
    report = world.at(now)
    assert report.offered == (world.job(2).job_id,)


def test_c06_the_renderer_has_its_own_queue_and_capacity() -> None:
    world = World()
    world.published(1)
    world.published(2, MONDAY_8 + 30 * MINUTE)
    report = world.at(world.clock.now)
    assert report.render_queue == (world.job(1).job_id, world.job(2).job_id)
    assert report.render_admitted == report.render_queue[:1]
    world.source.put(meeting(1, version=9, status=MeetingStatus.CANCELLED))
    assert world.at(world.clock.now).render_queue == (world.job(2).job_id,)


# ------------------------------------------------------- C07: wakes, claims, crashes


def test_c07_a_lost_wake_is_offered_again_and_the_old_nonce_is_dead() -> None:
    world = World()
    world.source.put(meeting(1))
    first = MONDAY_8 - 240 * MINUTE
    world.at(first)
    report = world.at(first + 10 * MINUTE)
    assert AlertCode.WAKE_UNANSWERED in codes(report)
    old, new = world.wakes.nonces
    accept = world.service.accept_wake
    assert not accept(old, "emitter", trusted_sender="emitter")
    assert accept(new, "emitter", trusted_sender="emitter")
    assert not accept(new, "stranger", trusted_sender="emitter")
    assert not accept("guess", "emitter", trusted_sender="emitter")


def test_c07_repeated_and_merged_wakes_claim_each_job_once() -> None:
    world = World()
    world.source.put(meeting(1), meeting(2))
    world.at(MONDAY_8 - 240 * MINUTE)
    assert len(world.wakes.nonces) == 2
    claims = [world.service.claim_next() for _ in range(5)]
    assert len({job.job_id for job in claims if job is not None}) == 2
    assert claims[2:] == [None, None, None]


def test_c07_a_broken_emitter_loses_no_work() -> None:
    world = World()
    world.source.put(meeting(1))
    world.wakes.broken = True
    assert AlertCode.WAKE_FAILED in codes(world.at(MONDAY_8 - 240 * MINUTE))
    assert world.service.claim_next() is not None


def test_c07_an_expired_claim_is_reported_and_never_taken_over() -> None:
    world = World(claim_lease=30 * MINUTE)
    job = world.claimed()
    for minutes in (30, 60, 90):
        report = world.at(MONDAY_8 - 240 * MINUTE + minutes * MINUTE)
        assert AlertCode.CLAIM_EXPIRED in codes(report)
        assert (report.offered, world.service.claim_next()) == ((), None)
    assert world.commit(job) is CommitOutcome.NOT_YOUR_CLAIM
    assert world.service.release(job.job_id, EVIDENCE)
    assert world.at(world.clock.now).offered == (job.job_id,)
    assert "supervisor" in "".join(event.reason for event in world.job(1).events)


def claimed_and_down(**policy: object) -> tuple[World, PrepJob, str]:
    """A claim from 04:00 to 05:30 for a Meeting at 08:00, and My PA cannot be read."""
    world = World(**policy)
    job = world.claimed()
    world.source.down = True
    return world, job, job.claim_token or ""


def test_renewal_carries_a_finished_prep_over_a_long_outage() -> None:
    world, job, token = claimed_and_down()
    begun = world.clock.now
    asked, granted = 0, []
    while world.clock.now < begun + 140 * MINUTE:
        world.clock.now += MINUTE
        world.at(world.clock.now)
        asked += 1
        renewal = world.service.renew(job.job_id, token)
        if renewal.outcome is RenewalOutcome.RENEWED_UNREAD:
            granted.append((world.clock.now - begun) // MINUTE)
    # The waits double up to 20 minutes, and nothing goes past 150 minutes in all.
    assert (asked, granted) == (140, [65, 75, 95, 115, 135])
    held = world.job(1)
    assert held.lease_until == begun + 150 * MINUTE
    assert (held.attempt, held.renewals, held.claim_token) == (1, 5, token)
    assert (world.lock.held_by, world.native.sent) == (None, [])
    world.source.down = False
    world.at(world.clock.now)
    assert world.commit(job) is CommitOutcome.VERIFIED


def test_a_claim_at_its_limit_is_said_expires_and_is_never_revived() -> None:
    world, job, token = claimed_and_down()
    begun = world.clock.now
    for minutes in (65, 75, 95, 115, 135):
        world.clock.now = begun + minutes * MINUTE
        assert world.service.renew(job.job_id, token).outcome is RenewalOutcome.RENEWED_UNREAD
    at_limit = Alert(AlertCode.CLAIM_AT_LIMIT, job.job_id, "source_unavailable")
    late = Alert(AlertCode.TARGET_PASSED, job.job_id, "native")
    report = world.at(world.clock.now)
    assert at_limit in report.alerts and late in report.alerts
    last = world.service.renew(job.job_id, token)
    assert (last.outcome, last.renew_from) == (RenewalOutcome.AT_LIMIT, None)
    world.source.down = False
    report = world.at(begun + 150 * MINUTE)
    assert AlertCode.CLAIM_EXPIRED in codes(report)
    before = world.job(1)
    assert world.service.renew(job.job_id, token).outcome is RenewalOutcome.EXPIRED
    assert world.commit(job) is CommitOutcome.NOT_YOUR_CLAIM
    assert (world.job(1), report.offered, world.service.claim_next()) == (before, (), None)
    assert [event.reason for event in before.events].count("claim_expired") == 1
    assert world.service.release(job.job_id, EVIDENCE)
    assert world.at(world.clock.now).offered == (job.job_id,)
    again = world.service.claim_next()
    assert again is not None and (again.renewals, again.unread_renewals) == (0, 0)
    assert again.renewed_at is None


@pytest.mark.parametrize(
    ("minutes", "outcome"),
    [
        (64, RenewalOutcome.TOO_EARLY),
        (65, RenewalOutcome.RENEWED),
        (89, RenewalOutcome.RENEWED),
        (90, RenewalOutcome.EXPIRED),
    ],
)
def test_a_claim_is_renewed_only_shortly_before_it_expires(
    minutes: int, outcome: RenewalOutcome
) -> None:
    world = World()
    job = world.claimed()
    begun, before = world.clock.now, world.job(1)
    world.clock.now += minutes * MINUTE
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert renewal.outcome is outcome
    if outcome is RenewalOutcome.RENEWED:
        assert renewal.lease_until == world.job(1).lease_until == world.clock.now + 30 * MINUTE
        assert world.job(1).row_version == before.row_version + 1
        return
    assert world.job(1) == before
    if outcome is RenewalOutcome.TOO_EARLY:
        assert renewal.renew_from == begun + 65 * MINUTE


@pytest.mark.parametrize("ticked", [True, False])
def test_a_renewal_that_is_stored_after_the_expiry_is_refused(ticked: bool) -> None:
    """The store is slow. The slot may have gone to another worker by then."""
    world = World(research_slots=1)
    job = world.claimed()
    world.source.put(meeting(2, MONDAY_8 + 5 * MINUTE))
    world.clock.now += 89 * MINUTE

    def slow(moved: PrepJob) -> None:
        world.ledger.before_replace = lambda job: None
        world.clock.now += 3 * MINUTE
        if ticked:
            assert AlertCode.CLAIM_EXPIRED in codes(world.at(world.clock.now))
            assert world.service.claim_next() is not None

    world.ledger.before_replace = slow
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert (renewal.outcome, renewal.lease_until) == (RenewalOutcome.EXPIRED, None)
    assert world.job(1).renewals == 0
    live = [j for j in world.ledger.jobs.values() if j.state is JobState.CLAIMED]
    assert len([j for j in live if j.reason != "claim_expired"]) == 1


def test_a_claim_that_expires_during_the_read_is_said_to_have_expired() -> None:
    """Not what the read found: the worker must know that its claim is gone."""
    world = World()
    job = world.claimed()
    world.clock.now += 89 * MINUTE

    def slow(meeting_id: str) -> None:
        world.clock.now += 3 * MINUTE

    world.source.occurrence = slow  # type: ignore[method-assign, assignment]
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert (renewal.outcome, renewal.lease_until) == (RenewalOutcome.EXPIRED, None)


def test_an_expired_claim_is_marked_once_and_said_at_every_tick() -> None:
    world = World()
    world.claimed()
    world.at(world.clock.now + 90 * MINUTE)
    marked = world.job(1)
    for _ in range(3):
        assert AlertCode.CLAIM_EXPIRED in codes(world.at(world.clock.now + MINUTE))
    assert world.job(1) == marked


def test_a_marked_claim_stays_expired_for_a_worker_whose_clock_is_behind() -> None:
    world = World()
    job = world.claimed()
    world.at(world.clock.now + 90 * MINUTE)
    world.clock.now -= 2 * MINUTE
    token = job.claim_token or ""
    assert world.service.renew(job.job_id, token).outcome is RenewalOutcome.EXPIRED
    assert world.commit(job) is CommitOutcome.NOT_YOUR_CLAIM


def test_an_expired_claim_that_is_held_meanwhile_still_needs_its_release() -> None:
    world = World()
    job = world.claimed()
    world.at(world.clock.now + 90 * MINUTE)
    twin = meeting(2, title=meeting(1).title)
    world.source.put(twin)
    world.at(world.clock.now + MINUTE)
    assert world.job(1).holds == ("held_duplicate", "claim_expired")
    world.source.put(replace(twin, status=MeetingStatus.CANCELLED, version=2))
    for _ in range(3):
        assert world.at(world.clock.now + MINUTE).offered == ()
    assert (world.job(1).state, world.job(1).holds) == (JobState.HELD, ("claim_expired",))
    assert world.service.release(job.job_id, EVIDENCE)
    assert world.at(world.clock.now).offered == (job.job_id,)


def test_no_time_is_given_on_a_closed_day_whether_the_meeting_is_seen_or_not() -> None:
    world = World(et(2027, 1, 15, 22, 45))
    world.source.put(meeting(1, et(2027, 1, 19, 2)))
    world.at(world.clock.now)
    job = world.service.claim_next()
    assert job is not None
    world.clock.now = et(2027, 1, 16, 0, 1)
    for down in (False, True):
        world.source.down = down
        renewal = world.service.renew(job.job_id, job.claim_token or "")
        assert renewal.outcome is RenewalOutcome.NOT_ELIGIBLE


def test_a_claim_that_can_never_be_renewed_is_said_in_its_last_minutes() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(MONDAY_8 - 90 * MINUTE)
    job = world.service.claim_next()
    assert job is not None
    assert AlertCode.CLAIM_AT_LIMIT not in codes(world.at(MONDAY_8 - 31 * MINUTE))
    limit = Alert(AlertCode.CLAIM_AT_LIMIT, job.job_id)
    assert limit in world.at(MONDAY_8 - 30 * MINUTE).alerts


def test_no_renewed_claim_runs_into_the_start() -> None:
    world = World(claim_lease=30 * MINUTE)
    world.source.put(meeting(1))
    world.at(MONDAY_8 - 60 * MINUTE)
    job = world.service.claim_next()
    assert job is not None
    world.clock.now += 26 * MINUTE
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert (renewal.outcome, renewal.renew_from) == (RenewalOutcome.RENEWED, None)
    assert renewal.lease_until == MONDAY_8 - 5 * MINUTE


@pytest.mark.parametrize(
    ("changes", "outcome"),
    [
        ({"status": MeetingStatus.CANCELLED, "version": 2}, RenewalOutcome.NOT_ELIGIBLE),
        ({"title": "Place Holder Synthetic Review"}, RenewalOutcome.NOT_ELIGIBLE),
        ({"end_at": MONDAY_8}, RenewalOutcome.NOT_ELIGIBLE),
        ({"start_at": MONDAY_8 + MINUTE, "version": 2}, RenewalOutcome.SOURCE_CHANGED),
        ({"start_at": MONDAY_8 - 180 * MINUTE, "version": 2}, RenewalOutcome.STARTED),
        (None, RenewalOutcome.SOURCE_ABSENT),
    ],
)
def test_a_changed_meeting_gives_no_more_time_even_before_a_tick(
    changes: dict[str, object] | None, outcome: RenewalOutcome
) -> None:
    world = World()
    job = world.claimed()
    world.clock.now += 70 * MINUTE
    if changes is None:
        del world.source.rows[job.meeting_id]
    else:
        world.source.put(meeting(1, **changes))
    before = world.job(1)
    assert world.service.renew(job.job_id, job.claim_token or "").outcome is outcome
    assert world.job(1) == before
    world.at(world.clock.now)  # and the tick takes the claim away
    after = world.service.renew(job.job_id, job.claim_token or "")
    assert after.outcome is RenewalOutcome.NOT_YOUR_CLAIM


def test_a_new_title_does_not_end_a_claim() -> None:
    world = World()
    job = world.claimed()
    world.clock.now += 70 * MINUTE
    world.source.put(meeting(1, title="Synthetic renamed", version=2))
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert renewal.outcome is RenewalOutcome.RENEWED


def test_only_the_worker_that_holds_the_claim_can_renew_it() -> None:
    world, job, token = claimed_and_down()
    world.clock.now += 70 * MINUTE
    before = world.job(1)
    for job_id, guess in ((job.job_id, "token-guess"), (job.job_id, ""), ("pdj_x", token)):
        assert world.service.renew(job_id, guess).outcome is RenewalOutcome.NOT_YOUR_CLAIM
    assert world.job(1) == before
    assert world.service.release(job.job_id, EVIDENCE)
    assert world.service.renew(job.job_id, token).outcome is RenewalOutcome.NOT_YOUR_CLAIM


@pytest.mark.parametrize("state", ["open", "committing", "uncertain"])
def test_a_write_that_may_exist_is_never_renewed(state: str) -> None:
    world = World()
    job = world.claimed()
    world.clock.now += 70 * MINUTE
    held = world.job(1)
    if state == "open":
        held = replace(held, commit_open=True)
    else:
        held = transition(held, JobState.COMMITTING, "sending", world.clock.now)
        if state == "uncertain":
            held = transition(held, JobState.UNCERTAIN, "not_seen_on_readback", world.clock.now)
    world.ledger.jobs[job.job_id] = held
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert renewal.outcome is (
        RenewalOutcome.COMMIT_IN_PROGRESS if state == "open" else RenewalOutcome.NOT_YOUR_CLAIM
    )
    assert world.job(1) == held


def test_a_claim_that_expires_while_the_meeting_is_read_is_not_renewed() -> None:
    world = World()
    job = world.claimed()
    world.clock.now += 85 * MINUTE
    read = world.source.occurrence

    def slow(meeting_id: str) -> RosterEntry | None:
        world.clock.now += 5 * MINUTE
        return read(meeting_id)

    world.source.occurrence = slow  # type: ignore[method-assign]
    before = world.job(1)
    renewal = world.service.renew(job.job_id, job.claim_token or "")
    assert (renewal.outcome, world.job(1)) == (RenewalOutcome.EXPIRED, before)


@pytest.mark.parametrize("rival", ["renewal", "release", "hold", "commit"])
def test_a_renewal_that_loses_a_race_changes_nothing(rival: str) -> None:
    world = World()
    job = world.claimed()
    token = job.claim_token or ""
    world.clock.now += 70 * MINUTE
    winner: list[PrepJob] = []

    def first(moved: PrepJob) -> None:
        if winner or moved.renewals == 0:
            return
        winner.append(moved)
        world.ledger.before_replace = lambda job: None
        if rival == "renewal":
            outcome = world.service.renew(job.job_id, token).outcome
            assert outcome is RenewalOutcome.RENEWED
        elif rival == "release":
            assert world.service.release(job.job_id, EVIDENCE)
        elif rival == "hold":
            world.source.put(meeting(2, title=meeting(1).title))
            world.at(world.clock.now)
        else:
            assert world.commit(job) is CommitOutcome.VERIFIED
        winner.append(world.job(1))

    world.ledger.before_replace = first
    lost = world.service.renew(job.job_id, token)
    assert (lost.outcome, world.job(1)) == (RenewalOutcome.CONFLICT, winner[1])
    # After a renewal of its own the caller still holds the claim, and is told so.
    kept = winner[1].lease_until if rival == "renewal" else None
    assert lost.lease_until == kept


@pytest.mark.parametrize("edge", ["before", "after"])
def test_a_crash_around_a_renewal_leaves_the_claim_with_its_worker(edge: str) -> None:
    world, job, token = claimed_and_down()
    world.clock.now += 70 * MINUTE

    def crash(moved: PrepJob) -> None:
        raise Crash

    setattr(world.ledger, f"{edge}_replace", crash)
    with pytest.raises(Crash):
        world.service.renew(job.job_id, token)
    setattr(world.ledger, f"{edge}_replace", lambda job: None)
    world.restart()
    again = world.service.renew(job.job_id, token)
    assert again.outcome is (
        RenewalOutcome.RENEWED_UNREAD if edge == "before" else RenewalOutcome.TOO_EARLY
    )
    assert (world.job(1).attempt, world.job(1).renewals) == (1, 1)
    world.source.down = False
    assert world.commit(job) is CommitOutcome.VERIFIED


def test_a_read_that_works_again_ends_the_longer_waits() -> None:
    world, job, token = claimed_and_down()
    world.clock.now += 65 * MINUTE
    unread = world.service.renew(job.job_id, token)
    assert unread.renew_from == world.clock.now + 10 * MINUTE
    world.source.down = False
    world.clock.now += 10 * MINUTE
    seen = world.service.renew(job.job_id, token)
    assert seen.outcome is RenewalOutcome.RENEWED
    assert seen.renew_from == world.clock.now + 5 * MINUTE
    assert world.job(1).unread_renewals == 0


def test_a_renewed_claim_keeps_its_slot_and_a_commit_still_checks_the_meeting() -> None:
    world, job, token = claimed_and_down(research_slots=1)
    world.clock.now += 80 * MINUTE
    assert world.service.renew(job.job_id, token).outcome is RenewalOutcome.RENEWED_UNREAD
    world.source.down = False
    world.source.put(meeting(1, status=MeetingStatus.CANCELLED, version=2), meeting(2))
    assert world.commit(job, source_version=1) is CommitOutcome.NOT_ELIGIBLE
    assert (world.native.sent, world.lock.held_by) == ([], None)
    world.source.put(meeting(1))
    assert world.at(world.clock.now + 15 * MINUTE).offered == ()


@pytest.mark.parametrize(
    "policy",
    [
        {"renew_wait": 0 * MINUTE},
        {"renew_wait": 25 * MINUTE},
        {"renew_wait_most": 30 * MINUTE},
        {"claim_total": 60 * MINUTE},
        {"claim_cutoff": -MINUTE},
    ],
)
def test_a_policy_whose_claims_could_lapse_between_renewals_is_refused(
    policy: dict[str, timedelta],
) -> None:
    with pytest.raises(ValueError, match="claim"):
        PrepDispatchPolicy(**policy)  # type: ignore[arg-type]


def test_c07_a_release_needs_a_name_and_a_record() -> None:
    with pytest.raises(ValueError, match="authority"):
        ReleaseEvidence(" ", "x")


@pytest.mark.parametrize("edge", ["before", "after"])
def test_c07_a_crash_around_the_claim_leaves_one_claim_or_none(edge: str) -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(MONDAY_8 - 240 * MINUTE)

    def crash(job: PrepJob) -> None:
        if job.state is JobState.CLAIMED:
            raise Crash

    setattr(world.ledger, f"{edge}_replace", crash)
    with pytest.raises(Crash):
        world.service.claim_next()
    setattr(world.ledger, f"{edge}_replace", lambda job: None)
    world.restart()
    again = world.service.claim_next()
    assert (again is None) is (edge == "after")
    assert world.job(1).attempt == 1


@pytest.mark.parametrize(
    ("point", "versions"),
    [("before_sending", 0), ("before_store", 0), ("after_store", 1), ("before_verified", 1)],
)
def test_c07_a_crash_around_the_write_never_writes_twice(point: str, versions: int) -> None:
    world = World()
    job = world.claimed()

    def crash(moved: PrepJob | str) -> None:
        wanted = {
            "before_sending": JobState.COMMITTING,
            "before_verified": JobState.VERIFIED,
        }.get(point)
        if isinstance(moved, str) or moved.state is wanted:
            raise Crash

    if point in ("before_store", "after_store"):
        setattr(world.native, point, crash)
    else:
        world.ledger.before_replace = crash
    with pytest.raises(Crash):
        world.commit(job)
    world.ledger = replace(world.ledger, before_replace=lambda job: None)
    world.native = replace(world.native, before_store=lambda m: None, after_store=lambda m: None)
    world.restart()
    sent = len(world.native.sent)
    report = world.at(world.clock.now + 95 * MINUTE)
    assert len(world.native.versions.get(job.meeting_id, [])) == versions
    assert len(world.native.sent) == sent
    if versions:
        assert (world.job(1).state, world.lock.held_by) == (JobState.VERIFIED, None)
        return
    # Not seen: open and said, the lock still held, nothing sent until a release.
    assert codes(report) & {AlertCode.UNCERTAIN, AlertCode.CLAIM_EXPIRED}
    assert world.lock.held_by is not None
    assert world.service.claim_next() is None
    assert world.service.release(job.job_id, EVIDENCE)
    assert world.lock.held_by is None
    world.at(world.clock.now)
    retry = world.service.claim_next()
    assert retry is not None
    assert world.commit(retry) is CommitOutcome.VERIFIED
    assert len(world.native.versions[job.meeting_id]) == 1


def test_c07_only_the_holder_of_the_claim_token_can_commit() -> None:
    world = World()
    job = world.claimed()
    outcome = world.service.commit(job.job_id, "token-guess", world.draft(job))
    assert outcome is CommitOutcome.NOT_YOUR_CLAIM
    assert world.native.sent == []


def test_c07_attempts_are_bounded_until_a_release() -> None:
    world = World(max_attempts=2)
    world.source.put(meeting(1))

    def refuse(meeting_id: str) -> None:
        raise SubmitRefusedError

    world.native.before_store = refuse
    now = MONDAY_8 - 240 * MINUTE
    for _ in range(2):
        world.at(now)
        job = world.service.claim_next()
        assert job is not None
        assert world.commit(job) is CommitOutcome.REFUSED
    world.at(now)
    assert world.service.claim_next() is None
    assert world.job(1).reason == "attempts_exhausted"
    assert world.service.release(job.job_id, EVIDENCE)
    world.at(now)
    assert world.service.claim_next() is not None


# --------------------------------------------------- C08: the native write is not fenced


def test_c08_a_head_moved_by_another_writer_stops_the_write() -> None:
    world = World()
    job = world.claimed()
    draft = world.draft(job)
    world.native.store(job.meeting_id, "manual")
    assert world.service.commit(job.job_id, job.claim_token or "", draft) is (
        CommitOutcome.HEAD_ADVANCED
    )
    assert world.native.sent == []
    assert world.lock.held_by is None


def test_c08_a_writer_between_check_and_write_is_seen_not_prevented() -> None:
    world = World()
    job = world.claimed()
    world.native.before_store = lambda meeting_id: world.native.store(meeting_id, "manual")
    assert world.commit(job) is CommitOutcome.VERIFIED
    assert world.native.versions[job.meeting_id][0].digest == "manual"
    assert world.job(1).reason == "external_writer"


def test_c08_an_uncertain_write_is_not_sent_again_and_is_settled_by_reading() -> None:
    world = World()
    job = world.claimed()

    def lost(meeting_id: str) -> None:
        raise SubmitUncertainError

    world.native.before_store = lost
    assert world.commit(job) is CommitOutcome.UNCERTAIN
    assert world.lock.held_by is not None
    for minutes in (1, 5, 30):
        report = world.at(MONDAY_8 - 240 * MINUTE + minutes * MINUTE)
        assert AlertCode.UNCERTAIN in codes(report)
    assert len(world.native.sent) == 1
    # It lands after all.
    world.native.store(job.meeting_id, world.job(1).submitted_digest or "")
    world.at(world.clock.now)
    assert (world.job(1).state, world.lock.held_by) == (JobState.VERIFIED, None)


def test_c08_a_write_that_lands_after_the_release_is_found_and_not_repeated() -> None:
    world = World()
    job = world.claimed()

    def lost(meeting_id: str) -> None:
        raise SubmitUncertainError

    world.native.before_store = lost
    world.commit(job)
    late = world.job(1).submitted_digest or ""
    assert world.service.release(job.job_id, EVIDENCE)
    world.at(world.clock.now)
    retry = world.service.claim_next()
    assert retry is not None
    world.native.store(job.meeting_id, late)
    assert world.commit(retry) is CommitOutcome.VERIFIED
    assert len(world.native.sent) == 1
    assert len(world.native.versions[job.meeting_id]) == 1


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ({"status": MeetingStatus.CANCELLED}, CommitOutcome.NOT_ELIGIBLE),
        ({"start_at": MONDAY_8 + 60 * MINUTE, "end_at": None}, CommitOutcome.SOURCE_CHANGED),
        ({"version": 2}, CommitOutcome.SOURCE_CHANGED),
    ],
)
def test_c08_a_change_during_the_work_stops_the_write(
    change: dict[str, object], outcome: CommitOutcome
) -> None:
    world = World()
    job = world.claimed()
    draft = world.draft(job)
    world.source.put(replace(meeting(1), **change))  # type: ignore[arg-type]
    assert world.service.commit(job.job_id, job.claim_token or "", draft) is outcome
    assert world.native.sent == []


def test_c08_the_start_reached_while_storing_the_intent_stops_the_write() -> None:
    world = World()
    job = world.claimed()
    world.clock.now = world.clock.now + 80 * MINUTE

    def slow(moved: PrepJob) -> None:
        if moved.state is JobState.COMMITTING:
            world.clock.now = MONDAY_8

    world.ledger.before_replace = slow
    assert world.commit(job) is CommitOutcome.STARTED
    assert world.native.sent == []
    world.at(MONDAY_8)
    assert world.job(1).state is JobState.MISSED


def test_c08_a_meeting_cancelled_while_uncertain_ends_cancelled_and_is_not_rendered() -> None:
    world = World()
    job = world.claimed()

    def lost(meeting_id: str) -> None:
        raise SubmitUncertainError

    world.native.before_store = lost
    assert world.commit(job) is CommitOutcome.UNCERTAIN
    world.source.put(meeting(1, version=2, status=MeetingStatus.CANCELLED))
    world.at(world.clock.now + MINUTE)
    assert world.job(1).obsolete is JobState.CANCELLED
    world.native.store(job.meeting_id, world.job(1).submitted_digest or "")
    report = world.at(world.clock.now + MINUTE)
    assert report.render_queue == ()
    cohorts = count_cohorts(world.ledger.jobs.values())[Phase.INITIAL]
    assert (cohorts[Cohort.CANCELLED], cohorts[Cohort.ON_TIME]) == (1, 0)


def test_c08_another_holder_of_the_production_lock_is_respected() -> None:
    world = World()
    job = world.claimed()
    world.lock.held_by = "someone else"
    assert world.commit(job) is CommitOutcome.LOCK_BUSY
    assert (world.lock.held_by, world.native.sent) == ("someone else", [])
    world.lock.held_by = None
    assert world.commit(job) is CommitOutcome.VERIFIED


def test_c08_a_missing_controlling_source_holds_and_sends_nothing() -> None:
    world = World()
    job = world.claimed()
    gone = (DependencyCheck("log", None), DEPS[1])
    assert world.commit(job, dependencies=gone) is CommitOutcome.DEPENDENCY_UNAVAILABLE
    world.at(world.clock.now + MINUTE)
    assert (world.job(1).state, world.job(1).reason) == (JobState.HELD, "dependency_unavailable")
    assert world.native.sent == []


# ------------------------------------------------------- C09: no change, and what changed


def refreshing(world: World) -> PrepJob:
    world.published()
    world.at(MONDAY_8 - 75 * MINUTE)
    job = world.service.claim_next()
    assert job is not None
    assert job.phase is Phase.REFRESH
    return job


def test_c09_no_change_is_accepted_only_with_every_source_read_and_equal() -> None:
    world = World()
    job = refreshing(world)
    assert world.commit(job, digest=None, material=False) is CommitOutcome.NO_CHANGE
    assert len(world.native.versions[job.meeting_id]) == 1
    assert world.job(1, Phase.REFRESH).prep_version == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"dependencies": DEPS[:1]},
        {"dependencies": (DependencyCheck("log", "v2"), DEPS[1])},
        {"new_records": 1},
        {"evidence_cutoff": MONDAY_8 - 300 * MINUTE},
    ],
)
def test_c09_no_change_is_refused_without_that_proof(changes: dict[str, object]) -> None:
    world = World()
    job = refreshing(world)
    outcome = world.commit(job, digest=None, material=False, **changes)
    assert outcome is CommitOutcome.COVERAGE_INCOMPLETE
    assert world.job(1, Phase.REFRESH).state is JobState.CLAIMED


def test_c09_a_first_prep_can_never_be_no_change() -> None:
    world = World()
    job = world.claimed()
    assert world.commit(job, digest=None, material=False) is CommitOutcome.COVERAGE_INCOMPLETE


def test_c09_a_material_refresh_is_a_second_edition_and_records_what_came_late() -> None:
    world = World()
    job = refreshing(world)
    first = world.job(1)
    assert world.commit(job, new_records=2, late_records=1) is CommitOutcome.VERIFIED
    second = world.job(1, Phase.REFRESH)
    assert (first.prep_version, second.prep_version, second.late_records) == (1, 2, 1)
    assert first.edition_id != second.edition_id
    assert world.job(1).edition_id == first.edition_id


def test_c09_a_changed_title_keeps_the_job_and_its_deadlines() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    before = world.job(1)
    world.source.put(meeting(1, version=2, title="Synthetic renamed"))
    world.at(FRIDAY_NOON + MINUTE)
    assert world.job(1) == before


def test_c09_the_same_brief_for_a_moved_meeting_makes_no_second_version() -> None:
    world = World()
    world.published()
    world.source.put(meeting(1, MONDAY_8 + 180 * MINUTE, version=3))
    world.at(world.clock.now)
    world.at(MONDAY_8 - 45 * MINUTE)
    job = world.service.claim_next()
    assert job is not None
    digest = world.native.versions[job.meeting_id][0].digest
    assert world.commit(job, digest=digest) is CommitOutcome.VERIFIED
    assert len(world.native.versions[job.meeting_id]) == 1
    assert len(world.native.sent) == 1


def test_c09_content_of_an_older_version_cannot_pass_as_current() -> None:
    world = World()
    done = world.published()
    old = world.native.versions[done.meeting_id][0].digest
    world.native.store(done.meeting_id, "manual")
    world.at(MONDAY_8 - 75 * MINUTE)
    job = world.service.claim_next()
    assert job is not None
    assert world.commit(job, digest=old) is CommitOutcome.REFUSED
    assert len(world.native.sent) == 1


# ------------------------------------------------------------------------ readiness


def test_native_success_is_not_device_readiness() -> None:
    world = World()
    job = world.published()
    seen = readiness(job)
    assert seen.stages[Stage.NATIVE] is StageState.VERIFIED
    assert (seen.device_ready, seen.device_on_time) == (False, None)


def test_a_later_stage_never_stands_in_for_an_earlier_one() -> None:
    world = World()
    job = world.published()
    edition = job.edition_id or ""
    now = world.clock.now
    record = world.service.record_stage
    for stage in (Stage.REMOTE_ACK, Stage.REMOTE_IDENTITY, Stage.DEVICE):
        assert record(job.job_id, stage, StageState.VERIFIED, edition, now)
    assert not readiness(world.job(1)).device_ready
    assert record(job.job_id, Stage.NAS, StageState.VERIFIED, edition, now)
    assert readiness(world.job(1)).device_ready
    assert readiness(world.job(1)).device_on_time is True
    assert record(job.job_id, Stage.REMOTE_IDENTITY, StageState.UNKNOWN, edition, now)
    assert not readiness(world.job(1)).device_ready


def test_a_receipt_of_another_edition_is_refused() -> None:
    world = World()
    job = world.published()
    assert not world.service.record_stage(
        job.job_id, Stage.DEVICE, StageState.VERIFIED, "ped_other", world.clock.now
    )
    assert not world.service.record_stage(
        job.job_id, Stage.NATIVE, StageState.VERIFIED, job.edition_id or "", world.clock.now
    )


def test_receipts_of_an_earlier_edition_do_not_count_for_this_one() -> None:
    world = World()
    job = world.published()
    old = tuple(
        StageReceipt(stage, StageState.VERIFIED, "ped_other", world.clock.now) for stage in Stage
    )
    assert not readiness(replace(job, receipts=(*job.receipts, *old))).device_ready


def test_seen_on_the_device_after_the_target_is_late() -> None:
    world = World()
    job = world.published()
    for stage in list(Stage)[1:]:
        world.service.record_stage(
            job.job_id,
            stage,
            StageState.VERIFIED,
            job.edition_id or "",
            MONDAY_8 - 119 * MINUTE,
        )
    assert readiness(world.job(1)).device_on_time is False


def test_a_finished_job_cannot_be_reopened() -> None:
    world = World()
    job = world.published()
    with pytest.raises(InvalidTransitionError):
        transition(job, JobState.PLANNED, "again", world.clock.now)


def test_the_ledger_holds_no_meeting_text() -> None:
    world = World()
    world.source.put(meeting(1, title="Secret synthetic subject", series_title="Secret series"))
    world.at(FRIDAY_NOON)
    assert "ecret" not in repr(world.ledger.jobs)
    assert "ecret" not in repr(world.source.rows)


# ------------------------------------------------- found by the independent review R01


def test_r01_moved_to_the_past_by_mistake_and_back_is_planned_again() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    world.source.put(meeting(1, MONDAY_8 - timedelta(days=7), version=2))
    world.at(FRIDAY_NOON + 5 * MINUTE)
    world.source.put(meeting(1, version=3))
    assert world.at(MONDAY_8 - 240 * MINUTE).offered == (world.job(1).job_id,)
    assert world.job(1).schedule_revision == 2


@pytest.mark.parametrize("moment", ["before_the_lock", "while_sending", "afterwards"])
def test_r01_a_repeated_commit_call_never_frees_the_lock(moment: str) -> None:
    world = World()
    job = world.claimed()
    repeated: list[CommitOutcome] = []

    def lost(meeting_id: str) -> None:
        if moment == "while_sending":
            repeated.append(world.commit(job))
            assert world.lock.held_by is not None
        raise SubmitUncertainError

    world.native.before_store = lost
    real = world.lock.acquire

    def acquire(holder: str) -> bool:
        if moment == "before_the_lock" and not repeated:
            repeated.append(world.commit(job))
        return real(holder)

    world.lock.acquire = acquire  # type: ignore[method-assign]
    assert world.commit(job) is CommitOutcome.UNCERTAIN
    if moment == "afterwards":
        repeated.append(world.commit(job))
    assert repeated[0] in (CommitOutcome.COMMIT_IN_PROGRESS, CommitOutcome.NOT_YOUR_CLAIM)
    assert len(world.native.sent) == 1
    assert world.lock.held_by == f"{job.job_id}:1"
    world.at(world.clock.now + 5 * MINUTE)
    assert world.lock.held_by == f"{job.job_id}:1"


def test_r01_two_calls_that_read_the_same_claim_run_one_commit() -> None:
    world = World()
    job = world.claimed()
    inner: list[CommitOutcome] = []

    def before(moved: PrepJob) -> None:
        if moved.commit_open and not inner:
            inner.append(CommitOutcome.REFUSED)  # stops the recursion
            inner[0] = world.commit(job)

    world.ledger.before_replace = before
    assert world.commit(job) is CommitOutcome.COMMIT_IN_PROGRESS
    assert inner == [CommitOutcome.VERIFIED]
    assert len(world.native.sent) == 1


def test_r01_a_claim_that_races_a_reschedule_does_not_outlive_it() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(MONDAY_8 - 240 * MINUTE)
    old = world.job(1).job_id
    world.source.put(meeting(1, MONDAY_8 + 120 * MINUTE, version=2))
    raced: list[PrepJob | None] = []

    def before(moved: PrepJob) -> None:
        if moved.job_id == old and moved.state is JobState.SUPERSEDED and not raced:
            raced.append(None)
            raced[0] = world.service.claim_next()

    world.ledger.before_replace = before
    world.at(MONDAY_8 - 239 * MINUTE)
    assert raced[0] is not None
    assert world.ledger.jobs[old].state is JobState.SUPERSEDED
    assert world.job(1).schedule_revision == 2


def test_r01_an_uncertain_job_of_an_older_schedule_is_marked_by_the_sweep() -> None:
    world = World()
    job = world.claimed()
    world.source.put(meeting(1, MONDAY_8 + 120 * MINUTE, version=2))

    def lost(meeting_id: str) -> None:
        world.at(world.clock.now)
        raise SubmitUncertainError

    world.native.before_store = lost
    assert world.commit(job, source_version=2) is CommitOutcome.SOURCE_CHANGED
    world.source.put(meeting(1, version=3))
    # The Meeting moves while the write is on its way.

    def moving(meeting_id: str) -> None:
        world.source.put(meeting(1, MONDAY_8 + 120 * MINUTE, version=4))
        lost(meeting_id)

    world.native.before_store = moving
    assert world.commit(job) is CommitOutcome.UNCERTAIN
    left = world.ledger.jobs[job.job_id]
    assert (left.state, left.obsolete) == (JobState.UNCERTAIN, JobState.SUPERSEDED)


def test_r01_a_crash_between_the_two_inserts_loses_no_phase() -> None:
    world = World()
    world.source.put(meeting(1))
    real, made = world.ledger.insert, []

    def insert(job: PrepJob) -> bool:
        made.append(job)
        if len(made) == 2:
            raise Crash
        return real(job)

    world.ledger.insert = insert  # type: ignore[method-assign]
    with pytest.raises(Crash):
        world.at(FRIDAY_NOON)
    world.ledger.insert = real  # type: ignore[method-assign]
    world.restart()
    world.at(FRIDAY_NOON + 5 * MINUTE)
    assert world.job(1, Phase.REFRESH).known_at == world.job(1).known_at == FRIDAY_NOON


@pytest.mark.parametrize("last", [False, True])
def test_r01_another_writer_is_alerted_on_the_ordinary_path(last: bool) -> None:
    world = World()
    job = world.claimed()

    def manual(meeting_id: str) -> None:
        world.native.store(meeting_id, "manual")

    setattr(world.native, "after_store" if last else "before_store", manual)
    assert world.commit(job) is CommitOutcome.VERIFIED
    report = world.at(world.clock.now + 5 * MINUTE)
    assert AlertCode.EXTERNAL_WRITER in codes(report)
    # When the other version is the current prep, ours is not rendered over it.
    assert (job.job_id in report.render_queue) is not last


def test_r01_the_same_brief_as_a_refresh_needs_the_no_change_proof() -> None:
    world = World()
    job = refreshing(world)
    digest = world.job(1).submitted_digest
    world.clock.now = MONDAY_8 - 10 * MINUTE
    unproven = world.commit(job, digest=digest, dependencies=(), new_records=5)
    assert unproven is CommitOutcome.COVERAGE_INCOMPLETE
    assert world.commit(job, digest=digest) is CommitOutcome.NO_CHANGE
    done = world.job(1, Phase.REFRESH)
    assert done.completed_at == MONDAY_8 - 10 * MINUTE
    assert cohort_of(done) is not Cohort.ON_TIME


def test_r01_a_reused_first_brief_needs_sources_and_counts_from_now() -> None:
    world = World()
    world.published()
    world.source.put(meeting(1, MONDAY_8 + 180 * MINUTE, version=3))
    world.at(world.clock.now)
    world.at(MONDAY_8 - 45 * MINUTE)
    job = world.service.claim_next()
    assert job is not None
    digest = world.native.versions[job.meeting_id][0].digest
    assert world.commit(job, digest=digest, dependencies=()) is CommitOutcome.COVERAGE_INCOMPLETE
    assert world.commit(job, digest=digest) is CommitOutcome.VERIFIED
    assert world.job(1).completed_at == world.clock.now


def test_r01_a_lock_left_by_a_crash_before_the_intent_is_freed_when_the_job_ends() -> None:
    world = World()
    job = world.claimed()
    real = world.source.occurrence

    def crash(meeting_id: str) -> RosterEntry | None:
        raise Crash

    world.source.occurrence = crash  # type: ignore[method-assign]
    with pytest.raises(Crash):
        world.commit(job)
    world.source.occurrence = real  # type: ignore[method-assign]
    world.restart()
    assert not world.service.give_up(job.job_id, job.claim_token or "")
    report = world.at(MONDAY_8 - 100 * MINUTE)
    assert Alert(AlertCode.CLAIM_EXPIRED, job.job_id, "may_hold_the_lock") in report.alerts
    assert world.lock.held_by is not None
    world.at(MONDAY_8 + MINUTE)
    assert (world.job(1).state, world.lock.held_by) == (JobState.MISSED, None)


def test_r01_a_lock_of_an_unknown_holder_is_never_freed() -> None:
    world = World()
    world.source.put(meeting(1))
    world.lock.held_by = "someone else"
    world.at(FRIDAY_NOON)
    assert world.lock.held_by == "someone else"


def test_r01_a_second_look_after_the_target_stays_on_time() -> None:
    world = World()
    job = world.published()
    record = world.service.record_stage
    edition = job.edition_id or ""
    for stage in list(Stage)[1:]:
        assert record(job.job_id, stage, StageState.VERIFIED, edition, MONDAY_8 - 150 * MINUTE)
    late = MONDAY_8 - 30 * MINUTE
    assert record(job.job_id, Stage.DEVICE, StageState.VERIFIED, edition, late)
    assert readiness(world.job(1)).device_on_time is True


def test_r01_a_short_outage_does_not_end_a_live_claim() -> None:
    world = World()
    job = world.claimed()
    world.source.down = True
    world.at(world.clock.now + 5 * MINUTE)
    assert world.commit(job) is CommitOutcome.SOURCE_UNAVAILABLE
    world.source.down = False
    world.at(world.clock.now + 5 * MINUTE)
    assert world.commit(job) is CommitOutcome.VERIFIED


def test_r01_a_worker_can_hand_back_its_own_claim_and_no_other() -> None:
    world = World()
    job = world.claimed()
    world.source.put(meeting(1, version=2, title="Synthetic renamed"))
    assert world.commit(job, source_version=1) is CommitOutcome.SOURCE_CHANGED
    assert not world.service.give_up(job.job_id, "token-guess")
    assert world.service.give_up(job.job_id, job.claim_token or "")
    assert not world.service.give_up(job.job_id, job.claim_token or "")
    assert world.at(world.clock.now).offered == (job.job_id,)


def test_r01_every_reason_for_a_hold_is_kept_until_it_ends() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    world.source.down = True
    world.at(FRIDAY_NOON + 5 * MINUTE)
    world.source.down = False
    entry = meeting(1)

    def seen(start: datetime) -> CalendarObservation:
        copy = CalendarCopy(entry.meeting_id, start, False, FRIDAY_NOON)
        return CalendarObservation(CalendarState.COMPLETE, (copy,))

    world.at(FRIDAY_NOON + 10 * MINUTE, seen(MONDAY_8 + 60 * MINUTE))
    world.at(FRIDAY_NOON + 15 * MINUTE)
    conflict = Disposition.HELD_CALENDAR_CONFLICT.value
    assert (world.job(1).state, world.job(1).holds) == (JobState.HELD, (conflict,))
    world.at(FRIDAY_NOON + 20 * MINUTE, seen(MONDAY_8))
    assert (world.job(1).state, world.job(1).holds) == (JobState.PLANNED, ())


def test_r01_the_exclusions_have_no_default() -> None:
    with pytest.raises(TypeError, match="excluded_series_titles"):
        EligibilityRules()  # type: ignore[call-arg]


# ----------------------------------------------- reviewed, and the brief is unchanged


CHANGED = (DependencyCheck("log", "v2"), DEPS[1])


@pytest.mark.parametrize("repeat_brief", [False, True])
def test_n2_a_changed_source_with_an_unchanged_brief_can_finish(repeat_brief: bool) -> None:
    world = World()
    job = refreshing(world)
    digest = world.job(1).submitted_digest if repeat_brief else None
    outcome = world.commit(job, digest=digest, reviewed=True, dependencies=CHANGED, new_records=2)
    assert outcome is CommitOutcome.REVIEWED_UNCHANGED
    done = world.job(1, Phase.REFRESH)
    assert (done.state, done.changed_sources, done.new_records) == (
        JobState.REVIEWED_UNCHANGED,
        ("log",),
        2,
    )
    assert (done.prep_version, done.edition_id, done.completed_at) == (1, None, world.clock.now)
    assert done.dependencies == CHANGED
    assert cohort_of(done) is Cohort.ON_TIME
    assert (len(world.native.sent), world.lock.held_by) == (1, None)
    assert not world.at(world.clock.now + 5 * MINUTE).offered


def test_n2_nothing_changed_stays_the_stricter_result() -> None:
    world = World()
    job = refreshing(world)
    outcome = world.commit(job, digest=None, material=False, reviewed=True)
    assert outcome is CommitOutcome.NO_CHANGE
    assert world.job(1, Phase.REFRESH).changed_sources == ()


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"dependencies": CHANGED[:1]}, CommitOutcome.COVERAGE_INCOMPLETE),
        ({"evidence_cutoff": MONDAY_8 - 300 * MINUTE}, CommitOutcome.COVERAGE_INCOMPLETE),
        ({"reviewed": False, "material": False}, CommitOutcome.COVERAGE_INCOMPLETE),
        ({"digest": "another brief"}, CommitOutcome.REFUSED),
        ({"dependencies": (DependencyCheck("log", None),)}, CommitOutcome.DEPENDENCY_UNAVAILABLE),
    ],
)
def test_n2_a_review_is_refused_without_its_proof(
    changes: dict[str, object], expected: CommitOutcome
) -> None:
    world = World()
    job = refreshing(world)
    base: dict[str, object] = {"digest": None, "reviewed": True, "dependencies": CHANGED}
    assert world.commit(job, **{**base, **changes}) is expected
    assert world.job(1, Phase.REFRESH).state is not JobState.REVIEWED_UNCHANGED
    assert len(world.native.sent) == 1


def test_n2_a_source_the_first_prep_never_read_is_a_change() -> None:
    world = World()
    job = refreshing(world)
    more = (*DEPS, DependencyCheck("transcript", "v1"))
    outcome = world.commit(job, digest=None, material=False, dependencies=more)
    assert outcome is CommitOutcome.COVERAGE_INCOMPLETE
    outcome = world.commit(job, digest=None, reviewed=True, dependencies=more)
    assert outcome is CommitOutcome.REVIEWED_UNCHANGED
    assert world.job(1, Phase.REFRESH).changed_sources == ("transcript",)


def test_n2_a_source_read_with_two_versions_is_not_unchanged() -> None:
    world = World()
    job = refreshing(world)
    both = (*DEPS, DependencyCheck("log", "v2"))
    outcome = world.commit(job, digest=None, material=False, dependencies=both)
    assert outcome is CommitOutcome.COVERAGE_INCOMPLETE


def test_n2_a_first_prep_or_a_moved_head_cannot_be_reviewed_unchanged() -> None:
    world = World()
    first = world.claimed()
    outcome = world.commit(first, digest=None, reviewed=True)
    assert outcome is CommitOutcome.COVERAGE_INCOMPLETE
    world = World()
    job = refreshing(world)
    world.native.store(job.meeting_id, "manual")
    outcome = world.commit(job, digest=None, reviewed=True, dependencies=CHANGED)
    assert outcome is CommitOutcome.COVERAGE_INCOMPLETE


def test_n3_a_phase_added_after_a_crash_points_back() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(FRIDAY_NOON)
    old = world.job(1, Phase.REFRESH)
    world.source.put(meeting(1, MONDAY_8 + 60 * MINUTE, version=2))
    real, made = world.ledger.insert, []

    def insert(job: PrepJob) -> bool:
        made.append(job)
        if len(made) == 2:
            raise Crash
        return real(job)

    world.ledger.insert = insert  # type: ignore[method-assign]
    with pytest.raises(Crash):
        world.at(FRIDAY_NOON + MINUTE)
    world.ledger.insert = real  # type: ignore[method-assign]
    world.at(FRIDAY_NOON + 2 * MINUTE)
    added = world.job(1, Phase.REFRESH)
    assert (added.schedule_revision, added.predecessor_job_id) == (2, old.job_id)
    assert added.meeting_known_at == FRIDAY_NOON


# --------------------------------------------------------------- wakes that cost mail


def test_wakes_for_one_job_are_limited_and_the_offer_still_stands() -> None:
    world = World(max_wakes=3)
    world.source.put(meeting(1))
    now = MONDAY_8 - 240 * MINUTE
    reports = [world.at(now + n * 10 * MINUTE) for n in range(6)]
    assert len(world.wakes.nonces) == 3
    job_id = world.job(1).job_id
    limit = Alert(AlertCode.WAKE_FAILED, job_id, "wake_limit")
    assert [limit in report.alerts for report in reports] == [False] * 3 + [True] * 3
    claimed = world.service.claim_next()
    assert claimed is not None
    assert claimed.job_id == job_id


@pytest.mark.parametrize("claimed", [True, False])
def test_a_named_release_lets_a_job_be_woken_again(claimed: bool) -> None:
    world = World(max_wakes=3)
    world.source.put(meeting(1))
    now = MONDAY_8 - 240 * MINUTE
    for n in range(4):
        world.at(now + n * 10 * MINUTE)
    if claimed:
        assert world.service.claim_next() is not None
    assert world.service.release(world.job(1).job_id, EVIDENCE)
    world.at(world.clock.now + 10 * MINUTE)
    assert len(world.wakes.nonces) == 4
    assert "supervisor" in "".join(event.reason for event in world.job(1).events)


def test_a_wake_that_was_not_sent_says_why() -> None:
    world = World()
    world.source.put(meeting(1))
    world.wakes.broken = WakeNotSentError("login_refused")
    report = world.at(MONDAY_8 - 240 * MINUTE)
    assert Alert(AlertCode.WAKE_FAILED, world.job(1).job_id, "login_refused") in report.alerts


def test_offers_made_before_the_wakes_were_switched_on_use_up_none_of_them() -> None:
    world = World()
    world.source.put(meeting(1))
    now = MONDAY_8 - 240 * MINUTE
    world.service.wake = None
    for n in range(8):
        world.at(now + n * 10 * MINUTE)
    assert (world.job(1).state, world.job(1).wakes) == (JobState.OFFERED, 0)
    world.restart()
    for n in range(8, 16):
        world.at(now + n * 10 * MINUTE)
    assert len(world.wakes.nonces) == world.policy.max_wakes == 6


@pytest.mark.parametrize("later", [True, False])
def test_an_outage_of_the_mail_uses_up_no_wakes(later: bool) -> None:
    """Whether the route says so at once or, as the desk does, only at a later turn."""
    world = World()
    world.source.put(meeting(1))
    now, lost = MONDAY_8 - 240 * MINUTE, {}
    if later:
        world.service.unsent = lambda: dict.fromkeys(world.wakes.nonces, "server_unreachable")
    else:
        world.wakes.broken = WakeNotSentError("server_unreachable")
    for n in range(9):
        world.at(now + n * 10 * MINUTE)  # the offer of the turn before lapses in this one
    job = world.job(1)
    assert job.wakes == (1 if later else 0)  # of the last one nothing is known yet
    lost = [event for event in job.events if event.reason == "wake_not_sent:server_unreachable"]
    assert len(lost) == (8 if later else 9)
    world.wakes.nonces.clear()
    world.wakes.broken = False
    world.service.unsent = dict
    for n in range(9, 14):
        world.at(now + n * 10 * MINUTE)
    assert len(world.wakes.nonces) == 5


@pytest.mark.parametrize(
    "error", [WakeNotSentError("send_unconfirmed", maybe_sent=True), RuntimeError("synthetic")]
)
def test_a_wake_that_may_have_gone_out_is_counted(error: Exception) -> None:
    world = World()
    world.source.put(meeting(1))
    world.wakes.broken = error
    world.at(MONDAY_8 - 240 * MINUTE)
    assert world.job(1).wakes == 1


def test_jobs_that_nobody_answers_keep_no_slot_from_one_that_can_be_woken() -> None:
    world = World(max_wakes=1)
    world.source.put(meeting(1), meeting(2), meeting(3))
    now = MONDAY_8 - 240 * MINUTE
    first = set(world.at(now).offered)
    second = set(world.at(now + 10 * MINUTE).offered)
    every = {world.job(n).job_id for n in (1, 2, 3)}
    assert len(first) == 2
    assert every - first <= second
    assert len(world.wakes.nonces) == 3


def test_an_answer_starts_the_count_again() -> None:
    world = World()
    world.source.put(meeting(1))
    now = MONDAY_8 - 240 * MINUTE
    world.at(now)
    world.at(now + 10 * MINUTE)
    assert world.job(1).wakes == 2
    assert world.service.claim_next() is not None
    assert world.job(1).wakes == 0


def test_an_operator_starts_the_count_of_every_open_offer_again() -> None:
    world = World(max_wakes=1)
    world.source.put(meeting(1), meeting(2))
    now = MONDAY_8 - 240 * MINUTE
    for n in range(3):
        world.at(now + n * 10 * MINUTE)
    assert len(world.wakes.nonces) == 2
    before = {n: world.job(n) for n in (1, 2)}
    assert (wake_again(world.ledger, "operator"), wake_again(world.ledger, "operator")) == (2, 0)
    for n, job in before.items():
        after = world.job(n)
        assert (after.state, after.nonce, after.attempt) == (job.state, job.nonce, job.attempt)
        assert after.events[-1].reason == "released:operator:wake-again"
    world.at(now + 30 * MINUTE)
    assert len(world.wakes.nonces) == 4


# ------------------------------------------------------- everything at once, at random


@pytest.mark.parametrize("seed", range(60))
def test_no_order_of_faults_breaks_the_invariants(seed: int) -> None:
    """Crashes, lost answers, moves, cancellations, outside writers and releases.

    Checked after every step: at most one native version per submitted brief, no
    write at or after the start or for a cancelled Meeting, one owner of the lock,
    whole accounts, and no notebook called ready without all five receipts.
    """
    chance = random.Random(seed)  # noqa: S311 - a reproducible test, not a secret
    world = World(et(2027, 1, 11, 0), claim_lease=30 * MINUTE)
    world.source.put(*(meeting(n, MONDAY_8 + 15 * n * MINUTE) for n in range(1, 9)))
    writes: list[tuple[datetime, RosterEntry]] = []
    fault = ""

    def before(meeting_id: str) -> None:
        nonlocal fault
        fault = chance.choice(["", "", "", "lost_before", "crash_before", "lost", "crash"])
        if fault == "lost_before":
            raise SubmitUncertainError
        if fault == "crash_before":
            raise Crash
        writes.append((world.clock.now, world.source.rows[meeting_id]))

    def after(meeting_id: str) -> None:
        if fault == "lost":
            raise SubmitUncertainError
        if fault == "crash":
            raise Crash

    world.native.before_store, world.native.after_store = before, after
    held: list[PrepJob] = []
    while world.clock.now < MONDAY_8 + 150 * MINUTE:
        world.clock.now += chance.randint(1, 9) * MINUTE
        report = world.service.tick()
        assert report.roster is not None
        assert sum(report.dispositions.values()) == len(report.roster.entries)
        action = chance.random()
        entry = world.source.rows[meeting(chance.randint(1, 8)).meeting_id]
        if action < 0.06:
            moved = entry.start_at + chance.choice([-60, 45, 90]) * MINUTE
            world.source.put(replace(entry, start_at=moved, end_at=None, version=entry.version + 1))
        elif action < 0.09:
            world.source.put(
                replace(entry, status=MeetingStatus.CANCELLED, version=entry.version + 1)
            )
        elif action < 0.13:
            world.native.store(entry.meeting_id, f"manual-{world.minted}")
        elif action < 0.2:
            world.source.unreadable ^= {entry.meeting_id}
        if (job := world.service.claim_next()) is not None:
            held.append(job)
        if held and chance.random() < 0.5:
            job = held.pop(chance.randrange(len(held)))
            if chance.random() < 0.15:
                world.service.give_up(job.job_id, job.claim_token or "")
            for _ in range(chance.choice([1, 1, 2])):
                if chance.random() < 0.4:
                    kept = world.ledger.jobs[job.job_id]
                    renewed = world.service.renew(job.job_id, job.claim_token or "")
                    if renewed.outcome.value.startswith("renewed"):
                        assert kept.lease_until is not None and renewed.lease_until is not None
                        assert world.clock.now < kept.lease_until < renewed.lease_until
                        assert renewed.lease_until < job.start_at
                    elif renewed.outcome is not RenewalOutcome.CONFLICT:
                        assert world.ledger.jobs[job.job_id] == kept
                try:
                    world.commit(job)
                except Crash:
                    world.restart()
        if chance.random() < 0.1:
            for stuck in list(world.ledger.jobs.values()):
                if stuck.state is JobState.UNCERTAIN or (
                    stuck.state is JobState.CLAIMED and stuck.job_id not in {j.job_id for j in held}
                ):
                    world.service.release(stuck.job_id, EVIDENCE)
        for rows in world.native.versions.values():
            assert len({row.digest for row in rows}) == len(rows)
        for job in world.ledger.jobs.values():
            assert not readiness(job).device_ready
            assert [e.at for e in job.events] == sorted(e.at for e in job.events)
            if job.state in (JobState.COMMITTING, JobState.UNCERTAIN):
                assert world.lock.held_by == f"{job.job_id}:{job.attempt}"
        claimed = [j for j in world.ledger.jobs.values() if j.state is JobState.CLAIMED]
        assert len({j.claim_token for j in claimed}) == len(claimed)
    for at, row in writes:
        assert at < row.start_at
        assert row.status is MeetingStatus.SCHEDULED
    # Every verified job is backed by exactly the version it names.
    for job in world.ledger.jobs.values():
        if job.state is JobState.VERIFIED:
            rows = world.native.versions[job.meeting_id]
            assert rows[(job.prep_version or 0) - 1].digest == job.submitted_digest
    cohorts = count_cohorts(world.ledger.jobs.values())
    assert sum(sum(c.values()) for c in cohorts.values()) == len(world.ledger.jobs)
    # Every start has passed: what is open is an unresolved write that is being reported.
    last = max(row.start_at for row in world.source.rows.values())
    world.clock.now = max(world.clock.now, last) + timedelta(hours=3)
    world.source.unreadable.clear()
    world.service.tick()
    left = {j.state for j in world.ledger.jobs.values() if not j.state.terminal}
    assert left <= {JobState.UNCERTAIN}
    for job in list(world.ledger.jobs.values()):
        world.service.release(job.job_id, EVIDENCE)
    assert world.lock.held_by is None
    assert all(job.state.terminal for job in world.ledger.jobs.values())


# ---------------------------------------- who still has a slot (06-ISOLATED-INTEGRATION I02)


def _one_slot_one_waiting(world: World) -> PrepJob:
    """The only slot is taken, and a second Meeting waits for it."""
    world.source.put(meeting(1), meeting(2, MONDAY_8 + 5 * MINUTE))
    report = world.at(MONDAY_8 - 240 * MINUTE)
    job = world.service.claim_next()
    assert job is not None and job.meeting_id == meeting(1).meeting_id
    assert (len(report.offered), report.waiting) == (1, 1)  # the second is due as well
    return job


@pytest.mark.parametrize("mark", [True, False])
def test_a_claim_with_an_open_commit_keeps_its_slot_after_its_lease(mark: bool) -> None:
    world = World(research_slots=1)
    job = _one_slot_one_waiting(world)
    open_ = replace(job, commit_open=True, row_version=job.row_version + 1)
    if mark:  # even if some other hand has marked the claim
        open_ = replace(open_, reason="claim_expired")
    assert world.ledger.replace(open_, job.row_version)
    report = world.at(world.clock.now + 95 * MINUTE)
    assert report.offered == () and world.job(2).state is JobState.PLANNED


def test_a_claim_that_could_not_be_marked_expired_keeps_its_slot() -> None:
    """Its lease is over by the clock, but the ledger did not say so."""
    world = World(research_slots=1)
    _one_slot_one_waiting(world)
    world.ledger.expire = lambda job, expected: False  # type: ignore[method-assign]
    assert world.at(world.clock.now + 95 * MINUTE).offered == ()


@pytest.mark.parametrize("closed", [True, False])
def test_a_claim_that_was_taken_away_keeps_its_slot_until_the_worker_has_stopped(
    closed: bool,
) -> None:
    world = World(research_slots=1)
    job = _one_slot_one_waiting(world)
    if closed:  # cancelled: the job itself is closed and is not among the open ones
        entry = world.source.rows[job.meeting_id]
        world.source.put(replace(entry, status=MeetingStatus.CANCELLED, version=2))
    else:  # moved: a new job, and the old one is superseded
        world.source.put(meeting(1, MONDAY_8 + 300 * MINUTE, version=2))
    assert world.at(world.clock.now + MINUTE).offered == ()
    assert world.service.give_up(job.job_id, job.claim_token or "")
    assert world.at(world.clock.now + MINUTE).offered == (world.job(2).job_id,)


def test_a_claim_token_that_could_be_guessed_is_refused() -> None:
    world = World()
    world.source.put(meeting(1))
    world.at(MONDAY_8 - 240 * MINUTE)
    with pytest.raises(ValueError, match="at least 32"):
        world.service.claim_next("x" * 31)
    assert world.job(1).state is JobState.OFFERED

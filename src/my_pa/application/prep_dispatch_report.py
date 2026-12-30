"""MPI-DDEP D2-LEDGER-SHADOW: what the prep dispatcher would do, without doing it.

`PrepDispatchReport.run` reads the whole native roster, keeps the job ledger in step
with it, and forecasts when each prep would be offered, when it would finish and what
would be late. It is not `PrepDispatch.tick` with quiet adapters: that one offers jobs,
settles writes and frees the commit lock. This class is the shared planning half only
(`prep_planning`). It has no field for a commit lock, a native prep or a wake, so there
is nothing to switch on by mistake. Its one effect is the job ledger, where a job is
only ever planned, held, or closed.

**Every time in a forecast is hypothetical.** It is what the dispatcher's own rules give
under the work times the policy assumes; nothing was researched, written or rendered.
`Outlook` says whether the plan is feasible under them, never that a prep is or will be
ready. Only `Elapsed` is measured.

**The forecast is a replay.** Nobody works in report mode, so a job that fell due before
this report is not a backlog: the replay begins when the jobs were first seen, leaves out
the times they were held, and `before_report` marks what a running dispatcher would have
begun by now. Work on Meetings that were cancelled or moved, or that have started, is
replayed too when their deadline is not more than `REPLAY_BACK` ago: it took slots.

**A prep that is interrupted counts as work.** Each time it is begun takes a slot and one of
its attempts, whether a hold then takes it away or its claim runs out while My PA cannot be
read. When its attempts are used up, or nobody holds a claim that may go on, only a named
release helps: its outlook is `needs_release`, and it stays in every total.

**A report that does not add up forecasts nothing.** When the roster was not read whole,
or a count does not reconcile, `faults` says why and `forecasts` is empty.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.application.prep_planning import (
    JobLedger,
    RosterPlanner,
    RosterSource,
)
from my_pa.domain.meeting.prep_dispatch import (
    JobState,
    Phase,
    PrepDispatchPolicy,
    PrepJob,
    urgency,
)
from my_pa.domain.meeting.prep_roster import (
    CalendarNote,
    CalendarObservation,
    Disposition,
    EligibilityRules,
    ExclusionMatch,
    RosterPage,
    RosterReceipt,
    exclusion_matches,
    fit_backward,
    is_business_day,
)

__all__ = [
    "Elapsed",
    "Forecast",
    "LedgerInUseError",
    "Outlook",
    "PrepDispatchReport",
    "Report",
    "RosterCount",
    "longest_render",
    "peak_concurrency",
]

#: Every state this mode itself gives a job. Any other is a dispatcher's.
_REPORT_STATES: Final = frozenset(
    {
        JobState.PLANNED,
        JobState.HELD,
        JobState.MISSED,
        JobState.SUPERSEDED,
        JobState.CANCELLED,
    }
)
_MINUTE: Final = timedelta(minutes=1)
#: How far back closed jobs are replayed: longer than any weekend with a holiday.
REPLAY_BACK: Final = timedelta(days=7)


#: Holds that the Meeting's own row does not show, so a write in that moment succeeds.
_UNSEEN: Final = frozenset(
    {Disposition.HELD_DUPLICATE.value, Disposition.HELD_CALENDAR_CONFLICT.value}
)


class LedgerInUseError(RuntimeError):
    """The ledger holds a job that a dispatcher has offered, or did so earlier."""


class Outlook(StrEnum):
    """Where a job's forecast finish falls. Under assumed work times, never a promise."""

    ON_TIME = "on_time"
    #: Past the native target, before the device target.
    LATE_NATIVE = "late_native"
    #: Past the device target, before the Meeting.
    LATE_DEVICE = "late_device"
    #: Not before the Meeting starts, or never begun.
    IMPOSSIBLE = "impossible"
    #: Stopped until a person releases it: no attempts left, or its claim ran out.
    NEEDS_RELEASE = "needs_release"


@dataclass(frozen=True, slots=True)
class RosterCount:
    """Every row that was read, accounted for once. Repeated rows are counted as rows."""

    window_from: datetime
    window_until: datetime
    rows_per_page: tuple[int, ...]
    #: The last page said that there is no other.
    terminal: bool
    #: The Meeting after which the next page would have been asked.
    last_meeting_id: str | None
    unique: int
    #: Meeting id and how many rows named it, for those named more than once.
    repeated: tuple[tuple[str, int], ...]
    by_status: Mapping[str, int]
    by_disposition: Mapping[Disposition, int]
    digest: str

    @property
    def rows(self) -> int:
        return sum(self.rows_per_page)

    @property
    def adds_up(self) -> bool:
        extra = sum(count - 1 for _, count in self.repeated)
        return (
            self.rows == self.unique + extra == sum(self.by_status.values())
            and sum(self.by_disposition.values()) == self.unique
        )


@dataclass(frozen=True, slots=True)
class Forecast:
    """One planned job. All times but the deadlines are hypothetical."""

    job_id: str
    meeting_id: str
    phase: Phase
    schedule_revision: int
    source_version: int
    start_at: datetime
    native_deadline: datetime
    device_deadline: datetime
    #: From when it would be offered, and when a slot would then take and finish it.
    #: The first moment at which the rules allow it. `None`: never.
    offer_from: datetime | None
    begins: datetime | None
    finishes: datetime | None
    outlook: Outlook
    #: The schedule was first seen too late for the native target, even with free slots.
    late_notice: bool
    #: A dispatcher running since the job was first seen would have begun it before now.
    before_report: bool
    #: How long it could have been begun and no slot was free. `None`: it never finishes.
    queued: timedelta | None
    #: How often it is begun. The last time is `begins`, unless it never finishes.
    attempts: int

    @property
    def slack(self) -> timedelta | None:
        return None if self.finishes is None else self.native_deadline - self.finishes


@dataclass(frozen=True, slots=True)
class Elapsed:
    """Measured, unlike everything else here: this process's own reading and counting."""

    roster_seconds: float
    total_seconds: float


@dataclass(frozen=True, slots=True)
class Report:
    at: datetime
    roster: RosterCount | None
    #: Why nothing is forecast. Empty when the report adds up.
    faults: tuple[str, ...]
    #: `None`: no calendar was compared. Empty: one was, and it agrees.
    calendar: tuple[tuple[str | None, CalendarNote], ...] | None
    forecasts: tuple[Forecast, ...]
    #: What each exclusion rule finds. `None` when there was no roster to look in.
    exclusions: tuple[ExclusionMatch, ...] | None
    #: Every Meeting of the roster that is not eligible, and the one reason `classify` gave.
    set_aside: tuple[tuple[str, Disposition], ...]
    #: Held jobs and every reason; they are in no forecast and take no slot.
    held: tuple[tuple[str, str, tuple[str, ...]], ...]
    #: Jobs whose Meeting started since the last report. Nobody ran them: not a miss.
    elapsed_jobs: int
    #: How often any prep is begun in the replay, those of held and closed jobs too, and
    #: how many of these beginnings are lost: taken away by a hold, or stranded.
    begun: int
    interrupted: int
    #: Research side by side: in the plan, and if every job began as late as it could.
    peak_planned: int
    peak_demand: int
    research_slots: int
    #: The one renderer: how long each render may take before a device target is lost.
    #: `None` when nothing would be rendered in time in any case.
    longest_render_minutes: int | None
    elapsed: Elapsed
    #: The zone that the business days and the assumed work times are planned in.
    zone: ZoneInfo

    @property
    def outlooks(self) -> Mapping[Outlook, int]:
        found = Counter(forecast.outlook for forecast in self.forecasts)
        return {outlook: found[outlook] for outlook in Outlook}

    @property
    def exclusions_unmatched(self) -> int | None:
        rules = self.exclusions
        return None if rules is None else sum(rule.unmatched for rule in rules)

    @property
    def exclusions_ambiguous(self) -> int | None:
        rules = self.exclusions
        return None if rules is None else sum(rule.ambiguous for rule in rules)


@dataclass(slots=True)
class _Plan:
    """What the replay finds, by job id."""

    #: The first moment at which the rules allow it.
    allowed: dict[str, datetime] = field(default_factory=dict)
    #: Every time it is begun, and until when that takes a slot.
    attempts: dict[str, list[tuple[datetime, datetime]]] = field(default_factory=dict)
    #: When its work is done; only for a job that is finished.
    ends: dict[str, datetime] = field(default_factory=dict)
    waited: dict[str, timedelta] = field(default_factory=dict)
    stopped: set[str] = field(default_factory=set)

    @property
    def spans(self) -> list[tuple[datetime, datetime]]:
        return [span for spans in self.attempts.values() for span in spans]

    @property
    def interrupted(self) -> int:
        return len(self.spans) - len(self.ends)


@dataclass(slots=True)
class PrepDispatchReport(RosterPlanner):
    source: RosterSource
    ledger: JobLedger
    clock: Callable[[], datetime]
    #: Seconds of a monotonic clock, for `Elapsed`.
    timer: Callable[[], float]
    rules: EligibilityRules
    policy: PrepDispatchPolicy = field(default_factory=PrepDispatchPolicy)
    #: Whether a real dispatcher has ever stored a job. A forecast beside its rows is refused.
    dispatched: Callable[[], bool] = lambda: False

    def run(self, calendar: CalendarObservation | None = None) -> Report:
        begun = self.timer()
        if self.dispatched():
            raise LedgerInUseError
        # Before anything is stored: another mode's jobs are not this one's to move.
        checked = {job.meeting_id for job in self._open()}
        self._all_own(checked)
        now = self.clock()
        self._closed(now)
        asked = self.timer()
        pages = self._read_pages(now)
        read = self.timer()
        receipt = None if pages is None else self._receipt(pages, now)
        if receipt is not None:  # jobs that a dispatcher finished are not open
            self._all_own({entry.meeting_id for entry in receipt.entries} - checked)
        found, notes = self._reconcile_roster(receipt, calendar, now)
        # After the roster: a Meeting that was moved or cancelled did not start.
        elapsed_jobs = self._close_started(now)
        roster = None if receipt is None else _count(pages or (), receipt, found)
        jobs = list(self._open())
        faults = _faults(roster, receipt, found, jobs)
        plan = _Plan() if faults else self._replay((*jobs, *self._closed(now)), now)
        forecasts = () if faults else self._forecasts(jobs, plan, now)
        faults += _forecast_faults(jobs, forecasts, plan, self.policy) if not faults else ()
        if faults:
            forecasts, plan = (), _Plan()
        return Report(
            at=now,
            roster=roster,
            faults=faults,
            calendar=None if calendar is None else notes,
            forecasts=forecasts,
            exclusions=None
            if receipt is None
            else exclusion_matches(receipt.entries, self.rules, now),
            set_aside=tuple(
                sorted((i, why) for i, why in found.items() if why is not Disposition.ELIGIBLE)
            ),
            held=tuple(
                (job.job_id, job.meeting_id, job.holds)
                for job in jobs
                if job.state is JobState.HELD
            ),
            elapsed_jobs=elapsed_jobs,
            begun=len(plan.spans),
            interrupted=plan.interrupted,
            peak_planned=peak_concurrency(plan.spans),
            peak_demand=peak_concurrency(self._latest(f) for f in forecasts),
            research_slots=self.policy.research_slots,
            longest_render_minutes=longest_render(
                [(f.finishes, f.device_deadline) for f in forecasts if f.finishes is not None],
                self.policy.render_slots,
            ),
            elapsed=Elapsed(read - asked, self.timer() - begun),
            zone=self.policy.zone,
        )

    def _all_own(self, meeting_ids: Iterable[str]) -> None:
        for meeting_id in meeting_ids:
            for job in self.ledger.latest_revision(meeting_id):
                _own(job)

    def _closed(self, now: datetime) -> tuple[PrepJob, ...]:
        """The jobs closed lately. Work on them took slots, though nobody needs it now."""
        return tuple(_own(job) for job in self.ledger.closed_since(now - REPLAY_BACK))

    def _close_started(self, now: datetime) -> int:
        """Close what nobody was asked to do. The reason keeps it apart from a real miss."""
        started = [job for job in list(self._open()) if job.start_at <= now]
        return sum(
            self._move(job, JobState.MISSED, "not_run_report_only", now) is not None
            for job in started
        )

    def _move(
        self, job: PrepJob, state: JobState, reason: str, now: datetime, **changes: object
    ) -> PrepJob | None:
        # The version is compared too, so a job claimed since it was read is not moved.
        return RosterPlanner._move(self, _own(job), state, reason, now, **changes)

    def _note(self, job: PrepJob, **changes: object) -> PrepJob | None:
        return RosterPlanner._note(self, _own(job), **changes)

    def _forecasts(
        self, jobs: Sequence[PrepJob], plan: _Plan, now: datetime
    ) -> tuple[Forecast, ...]:
        def one(job: PrepJob) -> Forecast:
            finish = plan.ends.get(job.job_id)
            attempts = plan.attempts.get(job.job_id, [])
            waited = plan.waited.get(job.job_id, timedelta(0))
            return Forecast(
                job_id=job.job_id,
                meeting_id=job.meeting_id,
                phase=job.phase,
                schedule_revision=job.schedule_revision,
                source_version=job.source_version,
                start_at=job.start_at,
                native_deadline=job.native_deadline,
                device_deadline=job.device_deadline,
                offer_from=plan.allowed.get(job.job_id),
                begins=None if finish is None else attempts[-1][0],
                finishes=finish,
                outlook=Outlook.NEEDS_RELEASE
                if job.job_id in plan.stopped
                else _outlook(job, finish),
                late_notice=job.late_notice,
                before_report=bool(attempts) and attempts[0][0] < now,
                queued=None if finish is None else waited,
                attempts=len(attempts),
            )

        return tuple(one(job) for job in jobs if job.state is JobState.PLANNED)

    def _replay(self, jobs: Sequence[PrepJob], now: datetime) -> _Plan:
        """When the dispatcher's own rules allow, begin and end each job, if ever.

        At each moment something can change: jobs are taken by `urgency` into the free
        slots once their planned opening has come, on business days, a refresh only after
        its first prep. A slot is free again when the work ends or the Meeting starts. Work
        that would end while the roster cannot be read ends when it can, if its worker can
        keep the claim that long. Any other hold takes the job from its worker, and it is
        begun again afterwards while it has attempts left. Held and closed jobs are replayed
        too: they may have used a slot before.
        """
        plan = _Plan()
        ends = plan.ends
        waiting = {job.job_id: job for job in jobs}
        first = {
            (job.meeting_id, job.schedule_revision): job
            for job in jobs
            if job.phase is Phase.INITIAL
        }
        busy: list[datetime] = []
        lost: dict[str, datetime] = {}
        at = min((event.at for job in jobs for event in job.events), default=now)
        while True:
            waiting = {key: job for key, job in waiting.items() if job.start_at > at}
            busy = [end for end in busy if end > at]
            seen = [
                job
                for job in waiting.values()
                if _was_planned(job, at) and lost.get(job.job_id, at) <= at
            ]
            opens = self._opens(seen)

            def done(job: PrepJob, at: datetime = at) -> bool:
                before = first.get((job.meeting_id, job.schedule_revision))
                return job.phase is Phase.INITIAL or (
                    before is not None and ends.get(before.job_id, before.start_at) <= at
                )

            ready = sorted(
                (job for job in seen if self._may_open(job, opens, at) and done(job)),
                key=lambda job: urgency(job, self.policy, at),
            )
            untaken: list[str] = []
            for job in ready:
                key = job.job_id
                plan.allowed.setdefault(key, at)
                if len(busy) >= self.policy.research_slots:
                    untaken.append(key)
                    continue
                spans = plan.attempts.setdefault(key, [])
                if len(spans) >= self.policy.max_attempts:
                    plan.stopped.add(key)
                    del waiting[key]
                    continue
                end, again = _work(job, at, self.policy)
                until = min(end, job.start_at)
                spans.append((at, until))
                busy.append(until)
                if again is not None:
                    lost[key] = again
                    continue
                del waiting[key]
                if end < self.policy.claim_limit(at, job.start_at):
                    ends[key] = end
                else:
                    plan.stopped.add(key)
            if not waiting:
                return plan
            # Taking a job changes the plan of the others at the next look.
            opens = self._opens([job for job in seen if job.job_id in waiting])
            midnight = at.astimezone(self.policy.zone).replace(
                hour=0, minute=0, second=0, microsecond=0, fold=0
            ) + timedelta(days=1)
            began = at
            at = min(
                moment
                for moment in (
                    midnight.astimezone(UTC),
                    *busy,
                    *opens.values(),
                    *(job.start_at for job in waiting.values()),
                    *(event.at for job in waiting.values() for event in job.events),
                )
                if moment > at
            )
            for key in untaken:
                plan.waited[key] = plan.waited.get(key, timedelta(0)) + at - began

    def _latest(self, forecast: Forecast) -> tuple[datetime, datetime]:
        work = self.policy.budget(forecast.phase).work
        begins = fit_backward(forecast.native_deadline, work, self.policy.zone)
        return begins, begins + work


def _own(job: PrepJob) -> PrepJob:
    if job.state not in _REPORT_STATES or job.attempt or job.wakes or job.offered_at:
        raise LedgerInUseError
    return job


def _was_planned(job: PrepJob, at: datetime) -> bool:
    """Whether it was known and not held at that moment."""
    past = [event.state for event in job.events if event.at <= at]
    return bool(past) and past[-1] is JobState.PLANNED


def _work(
    job: PrepJob, begin: datetime, policy: PrepDispatchPolicy
) -> tuple[datetime, datetime | None]:
    """When work begun then gives its slot back, and from when it can be begun again.

    `None`: not again. Then it was finished, or its claim ran out (at `claim_limit`) while
    nothing could be written, and only a release can free it. Nothing is written on a
    closed day, and each is longer than any claim. A hold in the very minute an outage ends
    counts as taking the work away; a worker that writes before the tick would be first.
    """
    due = begin + policy.budget(job.phase).work
    limit = policy.claim_limit(begin, job.start_at)
    unreadable = False
    for event in (event for event in job.events if event.at > begin):
        # A job is closed as missed after its Meeting has started: that ends no work.
        if (event.at > due and not unreadable) or event.state is JobState.MISSED:
            break
        if event.state is JobState.PLANNED:
            unreadable = False
            if event.at >= limit or (event.at >= due and not _open_day(event.at, policy)):
                return limit, None
            if event.at >= due:
                return event.at, None
        elif event.reason == "source_unavailable":
            unreadable = True
        elif event.at == due and not unreadable and event.reason in _UNSEEN:
            break  # written in the moment the hold came
        elif event.at >= limit:
            break  # the claim had run out before
        else:
            return event.at, event.at
    return (limit if unreadable else min(due, limit)), None


def _open_day(at: datetime, policy: PrepDispatchPolicy) -> bool:
    return is_business_day(at.astimezone(policy.zone).date())


def _outlook(job: PrepJob, finish: datetime | None) -> Outlook:
    if finish is None or finish >= job.start_at:  # nothing is written once it has started
        return Outlook.IMPOSSIBLE
    if finish <= job.native_deadline:
        return Outlook.ON_TIME
    if finish <= job.device_deadline:
        return Outlook.LATE_NATIVE
    return Outlook.LATE_DEVICE


def _count(
    pages: Sequence[RosterPage], receipt: RosterReceipt, found: Mapping[str, Disposition]
) -> RosterCount:
    rows = [entry for page in pages for entry in page.entries]
    named = Counter(entry.meeting_id for entry in rows)
    return RosterCount(
        window_from=receipt.window_from,
        window_until=receipt.window_until,
        rows_per_page=tuple(len(page.entries) for page in pages),
        terminal=receipt.terminal,
        last_meeting_id=rows[-1].meeting_id if rows else None,
        unique=len(receipt.entries),
        repeated=tuple(sorted((key, count) for key, count in named.items() if count > 1)),
        by_status=Counter(entry.status.value for entry in rows),
        by_disposition=Counter(found.values()),
        digest=receipt.digest,
    )


def _faults(
    roster: RosterCount | None,
    receipt: RosterReceipt | None,
    found: Mapping[str, Disposition],
    jobs: Sequence[PrepJob],
) -> tuple[str, ...]:
    if roster is None or receipt is None:
        return ("roster_unavailable",)
    faults = []
    if not receipt.terminal:
        faults.append("roster_not_read_to_the_end")
    if receipt.repeated_ids:
        faults.append("roster_moved_while_read")
    if not roster.adds_up:
        faults.append("rows_do_not_add_up")
    if receipt.complete:
        planned = Counter(job.meeting_id for job in jobs if job.state is JobState.PLANNED)
        eligible = {key for key, value in found.items() if value is Disposition.ELIGIBLE}
        held = {job.meeting_id for job in jobs if job.state is JobState.HELD}
        # A known Meeting past the window is planned too, and is not in `found`.
        if any(planned[key] != len(Phase) for key in eligible - held) or any(
            key in found and key not in eligible for key in planned
        ):
            faults.append("jobs_do_not_match_the_roster")
    return tuple(faults)


def _forecast_faults(
    jobs: Sequence[PrepJob],
    forecasts: Sequence[Forecast],
    plan: _Plan,
    policy: PrepDispatchPolicy,
) -> tuple[str, ...]:
    faults = []
    planned = sorted(job.job_id for job in jobs if job.state is JobState.PLANNED)
    if planned != sorted(forecast.job_id for forecast in forecasts):
        faults.append("jobs_without_a_forecast")
    if peak_concurrency(plan.spans) > policy.research_slots:
        faults.append("more_work_than_slots")
    return tuple(faults)


def peak_concurrency(spans: Iterable[tuple[datetime, datetime]]) -> int:
    """The most half-open spans that share an instant."""
    edges = [edge for begin, end in spans for edge in ((begin, 1), (end, -1))]
    running = peak = 0
    for _, change in sorted(edges):  # an end sorts before a begin at the same instant
        running += change
        peak = max(peak, running)
    return peak


def longest_render(jobs: Sequence[tuple[datetime, datetime]], slots: int) -> int | None:
    """The most whole minutes each render may take with every reachable deadline met.

    `jobs` are (prep finished, device deadline). The renderer takes the finished prep
    with the earliest deadline. A prep that finishes at its deadline or later cannot be
    saved by a faster renderer and is left out.
    """
    reachable = sorted((ready, due) for ready, due in jobs if ready < due)
    if not reachable:
        return None
    most = min(due - ready for ready, due in reachable) // _MINUTE
    return next((n for n in range(most, 0, -1) if _renders(reachable, slots, n * _MINUTE)), 0)


def _renders(jobs: Sequence[tuple[datetime, datetime]], slots: int, takes: timedelta) -> bool:
    free = [jobs[0][0]] * slots
    waiting = list(jobs)
    while waiting:
        lane = min(range(slots), key=free.__getitem__)
        now = max(free[lane], min(ready for ready, _ in waiting))
        taken = min((job for job in waiting if job[0] <= now), key=lambda job: (job[1], job[0]))
        if now + takes > taken[1]:
            return False
        free[lane] = now + takes
        waiting.remove(taken)
    return True

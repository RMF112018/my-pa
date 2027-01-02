"""MPI-DDEP D2: the deadline-driven prep job, its states, its order and its receipts.

Pure domain: nothing here persists, reads a clock, mints a token or emits an event.

**A job** is one phase (`initial` or `refresh`) of one *schedule revision* of one
Meeting. Its id is a digest of exactly those three, so asking twice for the same
work names the same job, and a moved Meeting gets new jobs that point back to the
old ones. A job holds no title, attendee or brief text.

**Deadlines** count back from the start. `plan_starts` places the work of all
open jobs backwards onto the available slots, on business days only, which gives
the latest moment each may start; the policy's slack is taken off that. The
numbers in `PrepDispatchPolicy` are starting assumptions, to be replaced by
measured times. They are not a promise about any real service.

**States.** `committing` is recorded before a native write can happen, so after a
crash it means "may have been written": only a read of the native record settles
it. An expired claim is never taken over; it needs a `ReleaseEvidence`. Its own worker
can renew it before it expires, in small steps up to `PrepDispatchPolicy.claim_limit`.

**Readiness.** Native prep, NAS bytes, provider acknowledgment, remote identity
and the notebook seen on the tablet are five separate facts. What was not
observed is `unknown`, which is never ready.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.domain.meeting.prep_roster import (
    BRIEFING_UNTIL,
    EVENING,
    RosterEntry,
    evening_before,
    fit_backward,
    fit_forward,
)
from my_pa.domain.meeting.refresh_result import Delta

__all__ = [
    "RELEASED",
    "WAKE_NOT_SENT",
    "Cohort",
    "DependencyCheck",
    "InvalidTransitionError",
    "JobEvent",
    "JobState",
    "Phase",
    "PhaseBudget",
    "PrepDispatchPolicy",
    "PrepJob",
    "Readiness",
    "ReleaseEvidence",
    "Stage",
    "StageReceipt",
    "StageState",
    "WakeNotSentError",
    "cohort_of",
    "count_cohorts",
    "edition_id",
    "job_id_of",
    "new_job",
    "plan_starts",
    "project_finishes",
    "readiness",
    "too_late",
    "transition",
    "urgency",
]


class Phase(StrEnum):
    INITIAL = "initial"
    REFRESH = "refresh"


@dataclass(frozen=True, slots=True)
class PhaseBudget:
    """When a phase must be done, before the start, and how long it is assumed to take."""

    native: timedelta
    device: timedelta
    work: timedelta
    slack: timedelta

    def __post_init__(self) -> None:
        if not timedelta(0) < self.device <= self.native:
            raise ValueError("the native deadline is at or before the device deadline")
        if self.work <= timedelta(0) or self.slack < timedelta(0):
            raise ValueError("work is positive and slack is not negative")


@dataclass(frozen=True, slots=True)
class PrepDispatchPolicy:
    zone: ZoneInfo = field(default_factory=lambda: ZoneInfo("America/New_York"))
    initial: PhaseBudget = PhaseBudget(
        native=timedelta(minutes=180),
        device=timedelta(minutes=120),
        work=timedelta(minutes=60),
        slack=timedelta(minutes=15),
    )
    refresh: PhaseBudget = PhaseBudget(
        native=timedelta(minutes=55),
        device=timedelta(minutes=45),
        work=timedelta(minutes=20),
        slack=timedelta(minutes=5),
    )
    #: Read-only research may run side by side; native commits never do.
    research_slots: int = 2
    render_slots: int = 1
    offer_ttl: timedelta = timedelta(minutes=10)
    claim_lease: timedelta = timedelta(minutes=90)
    #: A renewal gives a claim this long from then on, but never past `claim_limit`.
    claim_extension: timedelta = timedelta(minutes=30)
    claim_total: timedelta = timedelta(minutes=150)
    #: No renewed claim runs into the last minutes before the start: what is written then
    #: could not be read back in time.
    claim_cutoff: timedelta = timedelta(minutes=5)
    #: The time between two renewals. It doubles, up to the longest wait, with each
    #: renewal in a row that could not read the Meeting.
    renew_wait: timedelta = timedelta(minutes=5)
    renew_wait_most: timedelta = timedelta(minutes=20)
    max_attempts: int = 3
    #: Wakes sent for one job, or perhaps sent, that nobody answered. After that its offer waits
    #: for a worker that asks, and jobs that can still be woken are offered before it. A claim,
    #: a named release and the operator's `wake-again` start the count again.
    max_wakes: int = 6
    horizon: timedelta = timedelta(days=14)
    #: A first prep whose work would begin before the daily briefing is done begins at this
    #: time on the evening before, for a Monday on the Sunday. The refresh brings what came in
    #: the night. `None`: never.
    evening: time | None = EVENING

    def __post_init__(self) -> None:
        if min(self.research_slots, self.render_slots, self.max_attempts) < 1:
            raise ValueError("slots and attempts are at least 1")
        if not timedelta(0) < self.renew_wait <= self.renew_wait_most < self.claim_extension:
            raise ValueError("a claim must outlast the longest wait between two renewals")
        if self.claim_total < self.claim_lease or self.claim_cutoff < timedelta(0):
            raise ValueError("a claim's total is at least its first lease")

    def budget(self, phase: Phase) -> PhaseBudget:
        return self.initial if phase is Phase.INITIAL else self.refresh

    def opens(self, phase: Phase, start_at: datetime, latest: datetime) -> datetime:
        """From when the work of a phase may begin that has to begin at `latest`."""
        local = start_at.astimezone(self.zone)
        done = datetime.combine(local.date(), BRIEFING_UNTIL, self.zone)
        if self.evening is None or phase is Phase.REFRESH or latest >= done:
            return latest
        return min(latest, evening_before(start_at, self.evening, self.zone))

    def claim_limit(self, claimed_at: datetime, start_at: datetime) -> datetime:
        """The latest moment to which a claim can be renewed; its first lease stands."""
        latest = min(claimed_at + self.claim_total, start_at - self.claim_cutoff)
        return max(claimed_at + self.claim_lease, latest)

    def renew_from(self, job: PrepJob) -> datetime | None:
        """From when a claim may be renewed (again); `None` when it is at its limit."""
        if job.claimed_at is None or job.lease_until is None:
            return None
        limit = self.claim_limit(job.claimed_at, job.start_at)
        if job.lease_until >= limit:
            return None
        gains = min(job.lease_until + self.renew_wait, limit) - self.claim_extension
        if job.renewed_at is None:
            return gains
        # The bound on the exponent only keeps the number small.
        wait = self.renew_wait * (1 << min(job.unread_renewals, 8))
        return max(gains, job.renewed_at + min(wait, self.renew_wait_most))


# ----------------------------------------------------------------------- stages


class Stage(StrEnum):
    """In order. A later stage never proves an earlier one."""

    NATIVE = "native"
    NAS = "nas"
    REMOTE_ACK = "remote_ack"
    REMOTE_IDENTITY = "remote_identity"
    DEVICE = "device"


class StageState(StrEnum):
    VERIFIED = "verified"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class StageReceipt:
    """One observation of one stage, bound to the exact edition it was made of."""

    stage: Stage
    state: StageState
    edition_id: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class Readiness:
    """Each stage's own state, and whether the notebook was really there in time."""

    stages: Mapping[Stage, StageState]
    device_ready: bool
    device_on_time: bool | None


# -------------------------------------------------------------------------- jobs


class JobState(StrEnum):
    PLANNED = "planned"
    OFFERED = "offered"
    HELD = "held"
    CLAIMED = "claimed"
    COMMITTING = "committing"
    UNCERTAIN = "uncertain"
    VERIFIED = "verified"
    NO_CHANGE = "no_change"
    REVIEWED_UNCHANGED = "reviewed_unchanged"
    MISSED = "missed"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in _TERMINAL

    @property
    def done(self) -> bool:
        return self in (JobState.VERIFIED, JobState.NO_CHANGE, JobState.REVIEWED_UNCHANGED)


_TERMINAL: Final = frozenset(
    {
        JobState.VERIFIED,
        JobState.NO_CHANGE,
        JobState.REVIEWED_UNCHANGED,
        JobState.MISSED,
        JobState.SUPERSEDED,
        JobState.CANCELLED,
    }
)
_WITHDRAWN: Final = frozenset({JobState.MISSED, JobState.SUPERSEDED, JobState.CANCELLED})
_ALLOWED: Final[Mapping[JobState, frozenset[JobState]]] = MappingProxyType(
    {
        JobState.PLANNED: _WITHDRAWN | {JobState.OFFERED, JobState.HELD},
        JobState.OFFERED: _WITHDRAWN | {JobState.PLANNED, JobState.HELD, JobState.CLAIMED},
        JobState.HELD: _WITHDRAWN | {JobState.PLANNED},
        JobState.CLAIMED: _WITHDRAWN
        | {
            JobState.PLANNED,
            JobState.HELD,
            JobState.COMMITTING,
            JobState.NO_CHANGE,
            JobState.REVIEWED_UNCHANGED,
        },
        # From here a native write may exist: leave only by what a read proved.
        JobState.COMMITTING: frozenset(
            {JobState.VERIFIED, JobState.UNCERTAIN, JobState.PLANNED, JobState.HELD}
        ),
        JobState.UNCERTAIN: _WITHDRAWN | {JobState.VERIFIED, JobState.PLANNED},
    }
)


class InvalidTransitionError(ValueError):
    """A state change the contract does not allow."""


#: How the event of a wake that did not go out begins; its fixed word follows.
WAKE_NOT_SENT: Final = "wake_not_sent:"
#: How the event of a release begins.
RELEASED: Final = "released:"


class WakeNotSentError(RuntimeError):
    """A wake that was not, or perhaps not, sent. `reason` is a fixed word, never a detail."""

    def __init__(self, reason: str, *, maybe_sent: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.maybe_sent = maybe_sent


@dataclass(frozen=True, slots=True)
class DependencyCheck:
    """One source the prep rests on. `version is None`: it could not be read."""

    key: str
    version: str | None


@dataclass(frozen=True, slots=True)
class ReleaseEvidence:
    """Who established that an earlier worker is finished, and where that is recorded."""

    authority: str
    reference: str

    def __post_init__(self) -> None:
        if not self.authority.strip() or not self.reference.strip():
            raise ValueError("a release names its authority and its evidence")


@dataclass(frozen=True, slots=True)
class JobEvent:
    at: datetime
    state: JobState
    reason: str
    attempt: int


@dataclass(frozen=True, slots=True)
class PrepJob:
    job_id: str
    meeting_id: str
    phase: Phase
    schedule_revision: int
    schedule_digest: str
    start_at: datetime
    native_deadline: datetime
    device_deadline: datetime
    #: When this schedule was first seen, and when the Meeting itself was.
    known_at: datetime
    meeting_known_at: datetime
    #: The schedule was seen too late for the native deadline, even with free slots.
    late_notice: bool
    source_version: int
    predecessor_job_id: str | None = None
    state: JobState = JobState.PLANNED
    reason: str = "planned"
    #: Every reason it is held for. It is planned again only when none is left.
    holds: tuple[str, ...] = ()
    attempt: int = 0
    #: Attempts before the last release: only later ones count against the limit.
    attempt_base: int = 0
    nonce: str | None = None
    offered_at: datetime | None = None
    claim_token: str | None = None
    claimed_at: datetime | None = None
    lease_until: datetime | None = None
    #: Renewals of this claim, the last one, and how many in a row could not read the Meeting.
    renewals: int = 0
    renewed_at: datetime | None = None
    unread_renewals: int = 0
    #: Wakes sent, or perhaps sent, since the job was new, claimed or last released. An offer
    #: without a wake, and a wake that certainly did not go out, are not counted.
    wakes: int = 0
    #: A commit call of this claim is running, or ended without saying how.
    commit_open: bool = False
    #: The token of a worker whose claim was taken away and who has not said that it stopped.
    #: It can write nothing any more, but it may be at work until `lease_until`.
    stopping: str | None = None
    #: The native prep version the submitted draft was written against.
    expected_head: int | None = None
    submitted_digest: str | None = None
    #: Digest of the brief's text as stored, which names the prep that a notebook is built
    #: from, and the receipt of the sources that were read for it.
    body_sha256: str | None = None
    coverage_receipt: str | None = None
    evidence_cutoff: datetime | None = None
    late_records: int = 0
    #: What a refresh found different and judged not to change the brief.
    changed_sources: tuple[str, ...] = ()
    #: What the hand-over said that this is (`refresh_result.RefreshKind`, or "initial"), and what
    #: has changed. `None`: written before that was kept, or by nobody who said it.
    result_kind: str | None = None
    delta: Delta | None = None
    new_records: int = 0
    dependencies: tuple[DependencyCheck, ...] = ()
    prep_version: int | None = None
    #: The stored version and the run that wrote it, as read back. `None`: not said.
    prep_version_id: str | None = None
    prep_run_id: str | None = None
    edition_id: str | None = None
    completed_at: datetime | None = None
    #: The Meeting changed while a write might exist: the state to end in.
    obsolete: JobState | None = None
    receipts: tuple[StageReceipt, ...] = ()
    events: tuple[JobEvent, ...] = ()
    row_version: int = 1


def _digest(prefix: str, *parts: object) -> str:
    raw = "\x1f".join(str(part) for part in parts)
    return prefix + hashlib.sha256(raw.encode()).hexdigest()[:32]


def edition_id(job: PrepJob, prep_version: int, prep_digest: str) -> str:
    """Shared with D3: the immutable edition of this occurrence, schedule, phase and prep."""
    return _digest("ped_", job.job_id, prep_version, prep_digest)


def job_id_of(meeting_id: str, revision: int, schedule_digest: str, phase: Phase) -> str:
    return _digest("pdj_", meeting_id, revision, schedule_digest, phase)


def new_job(
    entry: RosterEntry,
    phase: Phase,
    policy: PrepDispatchPolicy,
    now: datetime,
    *,
    revision: int = 1,
    predecessor: PrepJob | None = None,
) -> PrepJob:
    budget = policy.budget(phase)
    native = entry.start_at - budget.native
    return PrepJob(
        job_id=job_id_of(entry.meeting_id, revision, entry.schedule_digest(), phase),
        meeting_id=entry.meeting_id,
        phase=phase,
        schedule_revision=revision,
        schedule_digest=entry.schedule_digest(),
        start_at=entry.start_at,
        native_deadline=native,
        device_deadline=entry.start_at - budget.device,
        known_at=now,
        meeting_known_at=now if predecessor is None else predecessor.meeting_known_at,
        late_notice=fit_backward(native, budget.work, policy.zone) < now,
        source_version=entry.version,
        predecessor_job_id=None if predecessor is None else predecessor.job_id,
        events=(JobEvent(now, JobState.PLANNED, "planned", 0),),
    )


def transition(
    job: PrepJob, state: JobState, reason: str, now: datetime, **changes: object
) -> PrepJob:
    """`job` in `state`, with the event appended and the row version advanced by one."""
    if state not in _ALLOWED.get(job.state, frozenset()):
        raise InvalidTransitionError(f"{job.state.value} -> {state.value}")
    moved = replace(
        job,
        state=state,
        reason=reason,
        row_version=job.row_version + 1,
        **changes,  # type: ignore[arg-type]
    )
    return replace(moved, events=(*job.events, JobEvent(now, state, reason, moved.attempt)))


# ------------------------------------------------------------ order and capacity


def _backward_order(job: PrepJob) -> tuple[datetime, str]:
    return (job.native_deadline, job.job_id)


def plan_starts(jobs: Iterable[PrepJob], policy: PrepDispatchPolicy) -> Mapping[str, datetime]:
    """The latest start of each job when all of them share the research slots.

    Latest deadline first, each into the slot that is free the latest. A refresh
    that would fall on an excluded day waits for the Meeting's own day instead:
    done days early it would not be a refresh.
    """
    lanes: list[datetime | None] = [None] * policy.research_slots
    starts: dict[str, datetime] = {}
    for job in sorted(jobs, key=_backward_order, reverse=True):
        work = policy.budget(job.phase).work
        lane = max(
            range(len(lanes)), key=lambda n: (lanes[n] is None, lanes[n] or job.native_deadline)
        )
        end = min(job.native_deadline, lanes[lane] or job.native_deadline)
        start = fit_backward(end, work, policy.zone)
        if job.phase is Phase.REFRESH and start < end - work:
            local = job.start_at.astimezone(policy.zone)
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
            starts[job.job_id] = midnight.astimezone(job.start_at.tzinfo)
            continue
        starts[job.job_id] = lanes[lane] = start
    return MappingProxyType(starts)


def project_finishes(
    jobs: Iterable[PrepJob],
    opens: Mapping[str, datetime],
    policy: PrepDispatchPolicy,
    now: datetime,
) -> Mapping[str, datetime]:
    """When each job would finish if work began at the planned times from here on."""
    waiting: list[PrepJob] = []
    lanes: list[datetime] = []
    for job in jobs:
        if job.claimed_at is not None and job.state in (JobState.CLAIMED, JobState.COMMITTING):
            lanes.append(max(now, job.claimed_at + policy.budget(job.phase).work))
        elif job.job_id in opens:
            waiting.append(job)
    lanes = (sorted(lanes) + [now] * policy.research_slots)[
        : max(len(lanes), policy.research_slots)
    ]
    finishes: dict[str, datetime] = {}
    for job in sorted(waiting, key=lambda j: (max(now, opens[j.job_id]), _backward_order(j))):
        lane = min(range(len(lanes)), key=lanes.__getitem__)
        work = policy.budget(job.phase).work
        start = fit_forward(max(lanes[lane], opens[job.job_id]), work, policy.zone)
        finishes[job.job_id] = lanes[lane] = start + work
    return MappingProxyType(finishes)


#: A claim and its request are made in one turn of the plane. A little is kept for that.
_ASKED: Final = timedelta(minutes=1)


def too_late(job: PrepJob, policy: PrepDispatchPolicy, at: datetime) -> bool:
    """Less than the time of its work is left before its native deadline."""
    return job.native_deadline - at < policy.budget(job.phase).work + _ASKED


def urgency(
    job: PrepJob, policy: PrepDispatchPolicy, now: datetime
) -> tuple[bool, datetime, datetime, str]:
    """Sort key: the earliest deadline the job can still meet comes first.

    A job past its native deadline competes on the next one it can reach, so a
    lost cause does not take the slot of a job that can still be on time. One that
    cannot finish before the Meeting starts goes last.
    """
    finish = now + policy.budget(job.phase).work
    for deadline in (job.native_deadline, job.device_deadline, job.start_at):
        if finish <= deadline:
            return (False, deadline, job.start_at, job.job_id)
    return (True, job.start_at, job.start_at, job.job_id)


# --------------------------------------------------------- readiness and accounts


def readiness(job: PrepJob) -> Readiness:
    """What was observed of this job's current edition. Other editions do not count."""
    latest: dict[Stage, StageReceipt] = {}
    for receipt in job.receipts:
        if job.edition_id is not None and receipt.edition_id == job.edition_id:
            held = latest.get(receipt.stage)
            if held is None or receipt.observed_at >= held.observed_at:
                latest[receipt.stage] = receipt
    stages = {
        stage: latest[stage].state if stage in latest else StageState.UNKNOWN for stage in Stage
    }
    ready = all(state is StageState.VERIFIED for state in stages.values())
    # The first sighting decides: looking again later does not make it late.
    sightings = [
        receipt.observed_at
        for receipt in job.receipts
        if receipt.edition_id == job.edition_id
        and receipt.stage is Stage.DEVICE
        and receipt.state is StageState.VERIFIED
    ]
    on_time = min(sightings) <= job.device_deadline if ready else None
    return Readiness(MappingProxyType(stages), ready, on_time)


class Cohort(StrEnum):
    """Where a job stands for reporting. Every job is in exactly one."""

    ON_TIME = "native_on_time"
    LATE = "native_late"
    MISSED = "missed"
    MISSED_LATE_NOTICE = "missed_late_notice"
    HELD = "held"
    UNCERTAIN = "uncertain"
    OPEN = "open"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"


def cohort_of(job: PrepJob) -> Cohort:
    if job.state.done and job.obsolete is not None:
        return Cohort(job.obsolete.value)
    if job.state.done:
        on_time = job.completed_at is not None and job.completed_at <= job.native_deadline
        return Cohort.ON_TIME if on_time else Cohort.LATE
    if job.state is JobState.MISSED:
        return Cohort.MISSED_LATE_NOTICE if job.late_notice else Cohort.MISSED
    named = {
        JobState.HELD: Cohort.HELD,
        JobState.COMMITTING: Cohort.UNCERTAIN,
        JobState.UNCERTAIN: Cohort.UNCERTAIN,
        JobState.SUPERSEDED: Cohort.SUPERSEDED,
        JobState.CANCELLED: Cohort.CANCELLED,
    }
    return named.get(job.state, Cohort.OPEN)


def count_cohorts(jobs: Iterable[PrepJob]) -> Mapping[Phase, Mapping[Cohort, int]]:
    """Per phase, every cohort with its count, zeros included."""
    found = Counter((job.phase, cohort_of(job)) for job in jobs)
    return MappingProxyType(
        {
            phase: MappingProxyType({cohort: found[phase, cohort] for cohort in Cohort})
            for phase in Phase
        }
    )

"""MPI-DDEP D2: one deterministic dispatcher for meeting prep, independent of the wake route.

A candidate. Nothing composes it: no plane, setting, migration or native adapter
exists, and the route that would wake a prep worker is not proven (D1 ended
inconclusive). `tick` has the shape an `IntervalStep` of the cycles plane runs
under its session lock, so an integration needs no new process.

`tick` reads the whole native roster, settles what changed, and *offers* the most
urgent jobs up to the free research slots. A worker is told only that there is
work (`WakeEmitter`, a random nonce) and asks for it with `claim_next`; a lost,
repeated or merged wake therefore changes nothing. A wake is never an authority.

`commit` is the only path to a native write. In this order: the claim is still
the caller's; the shared commit lock is held; the exact Meeting and prep head are
read again; `committing` is stored; the write is sent; the history is read back.
**The native submit has no expected-version check**, so another writer can still
come between the read and the write. That cannot be prevented here, only seen on
readback (`external_writer`), and this module says so rather than calling its
token a lock on the native record.

**One clock.** Every time here is the ledger's own (`ClaimLedger.now`), so workers and
dispatcher cannot disagree about a lease. A lease is ended by one conditional write, which
the ledger makes only when its clock says that the lease is over, just as it renews one
only while it is not: of the two, one happens.

**A slot is given away only when nobody can be using it** (`_at_work`). What counts is what
is stored, not a clock: an expired claim keeps its slot until it is marked, and a claim with
an open commit until that commit has ended. A worker whose Meeting was moved, cancelled or
held loses its claim at once, but its slot only when it says that it has stopped (`give_up`)
or its lease is over, which is when a worker stops by itself (`prep_worker`).

`renew` lets the worker that holds a live claim keep it while My PA cannot be read. It
takes no lock and writes one row of the ledger. A claim that has expired, was taken away,
is committing or has reached its limit is not renewed, and none is ever handed to another
worker: at the limit it expires, `tick` says so, and a named release is needed.

When a write may have happened and the readback does not show it, the job stays
`uncertain`, the commit lock stays held, and nothing is sent again until someone
with authority records that the worker is finished (`release`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Protocol, cast

from my_pa.application.prep_planning import (
    CLAIM_EXPIRED,
    MAX_ROSTER_PAGES,
    JobLedger,
    RosterPlanner,
    RosterSource,
    SourceUnavailableError,
    claim_expired,
    taken_away,
)
from my_pa.domain.meeting.prep_dispatch import (
    RELEASED,
    WAKE_NOT_SENT,
    DependencyCheck,
    JobEvent,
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
    edition_id,
    project_finishes,
    readiness,
    too_late,
    urgency,
)
from my_pa.domain.meeting.prep_roster import (
    CalendarNote,
    CalendarObservation,
    Disposition,
    EligibilityRules,
    RosterEntry,
    RosterReceipt,
    classify,
    is_open,
)
from my_pa.domain.meeting.prep_sources import NativePrepVersion, SubmitRefusedError
from my_pa.domain.meeting.refresh_result import Delta, RefreshKind

__all__ = [
    "MAX_ROSTER_PAGES",
    "Alert",
    "AlertCode",
    "ClaimLedger",
    "CommitLock",
    "CommitOutcome",
    "Draft",
    "HeadCheckedPrep",
    "JobLedger",
    "NativePrep",
    "NativePrepVersion",
    "OrderedPrep",
    "PrepDispatch",
    "Renewal",
    "RenewalOutcome",
    "RosterSource",
    "SourceUnavailableError",
    "SubmitRefusedError",
    "SubmitUncertainError",
    "TickReport",
    "WakeEmitter",
    "wake_again",
]

_WAKE_PAGE: Final = 50


class SubmitUncertainError(Exception):
    """The native write was sent; whether it was stored is not known."""


class NativePrep(Protocol):
    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        """Every prep version, oldest first. The last one is the head."""
        ...

    def submit(self, meeting_id: str, digest: str) -> None: ...


class HeadCheckedPrep(NativePrep, Protocol):
    """A native store that writes only on top of the version that the caller has seen."""

    def submit_on_head(self, meeting_id: str, digest: str, expected_head: int) -> None:
        """Store it as version `expected_head + 1`, in one step with the check, or raise
        `SubmitRefusedError`: another version was the head, and nothing was stored."""
        ...


class OrderedPrep(NativePrep, Protocol):
    """A native store that checks the claim, the Meeting, the head and the register itself, in
    the transaction that stores the prep (`prep_write`)."""

    def submit_job(self, job: PrepJob, expected_head: int) -> None:
        """Store what was laid for this attempt of this job, or raise `SubmitRefusedError`:
        nothing was stored."""
        ...


class ClaimLedger(JobLedger, Protocol):
    def renew(self, job: PrepJob, expected_row_version: int) -> bool:
        """As `replace`, and only while the lease in the stored row has not run out.

        The ledger asks its own clock in the moment it writes, so a slow call cannot
        revive a claim that expired on the way.
        """
        ...

    def expire(self, job: PrepJob, expected_row_version: int) -> bool:
        """As `replace`, and only when the lease in the stored row has run out."""
        ...

    def now(self) -> datetime:
        """The ledger's own clock, the one that `renew` and `expire` ask."""
        ...


class CommitLock(Protocol):
    """The one existing production lock. It is never expired or taken over."""

    def acquire(self, holder: str) -> bool:
        """True only when it was free, also for the same holder."""
        ...

    def release(self, holder: str) -> None:
        """Free it if `holder` has it; otherwise nothing."""
        ...

    def holder(self) -> str | None: ...


def wake_again(ledger: ClaimLedger, authority: str) -> int:
    """Start the count of every open offer again, and say of how many. Nothing else changes.

    For after a repair, when the wakes that were sent had woken nobody. A job that changes at
    that moment is left out: asking again takes it.
    """
    done, after, now = 0, None, ledger.now()
    while page := ledger.open_page(after, _WAKE_PAGE):
        after = (page[-1].native_deadline, page[-1].job_id)
        for job in page:
            if job.state in (JobState.PLANNED, JobState.OFFERED) and job.wakes:
                event = JobEvent(now, job.state, f"{RELEASED}{authority}:wake-again", job.attempt)
                again = replace(
                    job, row_version=job.row_version + 1, wakes=0, events=(*job.events, event)
                )
                done += ledger.replace(again, job.row_version)
    return done


class WakeEmitter(Protocol):
    def emit(self, nonce: str) -> None:
        """Send one wake, or raise. `WakeNotSentError` says why."""
        ...


class AlertCode(StrEnum):
    ROSTER_INCOMPLETE = "roster_incomplete"
    AT_RISK = "at_risk"
    TARGET_PASSED = "target_passed"
    MISSED = "missed"
    HELD = "held"
    WAKE_UNANSWERED = "wake_unanswered"
    WAKE_FAILED = "wake_failed"
    CLAIM_EXPIRED = "claim_expired"
    #: A claim is in its last minutes and cannot be renewed any further.
    CLAIM_AT_LIMIT = "claim_at_limit"
    #: A commit was begun and never ended. Its slot stays taken until a named release.
    COMMIT_NOT_ENDED = "commit_not_ended"
    UNCERTAIN = "uncertain"
    EXTERNAL_WRITER = "external_writer"


@dataclass(frozen=True, slots=True)
class Alert:
    code: AlertCode
    job_id: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class TickReport:
    """What one tick saw and did. `dispositions` counts every row of the roster once."""

    at: datetime
    roster: RosterReceipt | None
    dispositions: Mapping[Disposition, int]
    calendar: tuple[tuple[str | None, CalendarNote], ...]
    open_jobs: int
    waiting: int
    offered: tuple[str, ...]
    #: Verified native preps with no verified NAS copy, most urgent first.
    render_queue: tuple[str, ...]
    render_admitted: tuple[str, ...]
    alerts: tuple[Alert, ...]


@dataclass(frozen=True, slots=True)
class Draft:
    """What a worker brings back. Only digests and versions; the brief stays with the worker."""

    digest: str | None
    source_version: int
    expected_head: int
    evidence_cutoff: datetime
    dependencies: tuple[DependencyCheck, ...]
    #: `False` claims "nothing changed", which is checked and never taken on trust.
    material: bool = True
    #: The worker read what changed and found the brief still right. Refresh only.
    reviewed: bool = False
    #: Records found for the Meeting's topics since the earlier cutoff.
    new_records: int = 0
    #: Records seen after the cutoff and therefore not in the brief. Kept on the job.
    late_records: int = 0
    #: Kept on the job for the notebook: the digest of the brief's text, and of the receipt
    #: of the sources read (`prep_handoff`).
    body_sha256: str | None = None
    coverage_receipt: str | None = None
    #: What the hand-over said that this is, and what has changed. Kept on the job as it is.
    result_kind: str | None = None
    delta: Delta | None = None


class CommitOutcome(StrEnum):
    VERIFIED = "verified"
    NO_CHANGE = "no_change"
    REVIEWED_UNCHANGED = "reviewed_unchanged"
    UNCERTAIN = "uncertain"
    # Nothing was written.
    NOT_YOUR_CLAIM = "not_your_claim"
    COMMIT_IN_PROGRESS = "commit_in_progress"
    LOCK_BUSY = "lock_busy"
    SOURCE_UNAVAILABLE = "source_unavailable"
    SOURCE_CHANGED = "source_changed"
    NOT_ELIGIBLE = "not_eligible"
    STARTED = "started"
    HEAD_ADVANCED = "head_advanced"
    DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
    COVERAGE_INCOMPLETE = "coverage_incomplete"
    REFUSED = "refused"
    #: The native store cannot refuse a write over another one, and this dispatcher may not
    #: write without that. Nothing was locked, read or sent.
    HEAD_NOT_PROTECTED = "head_not_protected"


class RenewalOutcome(StrEnum):
    RENEWED = "renewed"
    #: Renewed without having seen the Meeting. `commit` still reads it before it writes.
    RENEWED_UNREAD = "renewed_unread"
    # The claim is as it was.
    TOO_EARLY = "too_early"
    AT_LIMIT = "at_limit"
    NOT_YOUR_CLAIM = "not_your_claim"
    EXPIRED = "expired"
    COMMIT_IN_PROGRESS = "commit_in_progress"
    SOURCE_ABSENT = "source_absent"
    SOURCE_CHANGED = "source_changed"
    NOT_ELIGIBLE = "not_eligible"
    STARTED = "started"
    #: Something changed the job in between: look again.
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class Renewal:
    outcome: RenewalOutcome
    #: Until when the caller holds the claim; `None` when it is not (any more) the caller's.
    lease_until: datetime | None = None
    #: Not before this moment is another renewal granted; `None`: never.
    renew_from: datetime | None = None
    #: The ledger's time of this answer: the caller measures its lease from here.
    as_of: datetime | None = None


#: Of a token that the worker itself brings: 128 random bits in hex.
_TOKEN_LENGTH: Final = 32
_EXTERNAL: Final = frozenset({"external_writer", "external_writer_is_head"})


@dataclass(slots=True)
class PrepDispatch(RosterPlanner):
    source: RosterSource
    ledger: ClaimLedger
    prep: NativePrep
    lock: CommitLock
    token: Callable[[], str]
    rules: EligibilityRules
    policy: PrepDispatchPolicy = field(default_factory=PrepDispatchPolicy)
    #: `None` while no wake route is accepted: offers then wait for a scheduled worker.
    wake: WakeEmitter | None = None
    #: The words of wakes that certainly did not go out since the last call, and why: a route
    #: that sends beside the plane knows it only later. They are taken off the count.
    unsent: Callable[[], Mapping[str, str]] = dict
    #: Write only through `HeadCheckedPrep`. The product's composition always says yes: a
    #: submit without an expected version can bury another writer's prep, which is seen only
    #: afterwards. My PA's own submit has none today, so there every write is refused.
    head_must_be_checked: bool = False
    #: From when work that would begin at a moment can have its researchers: not before the daily
    #: briefing is done with them. Until then it is not offered, and uses up no attempt.
    free_from: Callable[[datetime, PhaseBudget], datetime] = lambda at, budget: at
    #: Nobody is asked for research that cannot be done by the deadline (`research_request`). Such a
    #: job is neither offered nor claimed, so it keeps no slot from a Meeting that can be prepared.
    late_is_refused: bool = False

    def clock(self) -> datetime:
        return self.ledger.now()

    # --- the tick ---------------------------------------------------------------

    def tick(self, calendar: CalendarObservation | None = None) -> TickReport:
        now = self.clock()
        alerts: list[Alert] = []
        receipt = self._read_roster(now)
        if receipt is None or not receipt.complete:
            alerts.append(Alert(AlertCode.ROSTER_INCOMPLETE))
        self._take_back(now)  # first: an offer that lapses now loses its word
        self._settle_elapsed(now, alerts)
        found, notes = self._reconcile_roster(receipt, calendar, now)
        self._free_dead_lock()
        offered, waiting = self._offer(now, alerts)
        current = self._current_verified(found, now)
        alerts += [
            Alert(AlertCode.EXTERNAL_WRITER, job.job_id, job.reason)
            for job in current
            if job.reason in _EXTERNAL
        ]
        queue = self._render_queue(current)
        jobs = list(self._open())
        alerts += [Alert(AlertCode.HELD, j.job_id, j.reason) for j in jobs if _is(j, "held")]
        return TickReport(
            at=now,
            roster=receipt,
            dispositions=Counter(found.values()),
            calendar=notes,
            open_jobs=len(jobs),
            waiting=waiting,
            offered=offered,
            render_queue=queue,
            render_admitted=queue[: self.policy.render_slots],
            alerts=tuple(dict.fromkeys(alerts)),
        )

    def _move_after_write(
        self, job: PrepJob, state: JobState, reason: str, now: datetime, **changes: object
    ) -> None:
        """Store what became of a write, even if a tick marked the job meanwhile."""
        attempt = job.attempt
        while self._move(job, state, reason, now, **changes) is None:
            latest = self.ledger.get(job.job_id)
            if (
                latest is None
                or latest.attempt != attempt
                or latest.state not in (JobState.COMMITTING, JobState.UNCERTAIN)
                or latest.state is state
            ):
                return
            if latest.row_version == job.row_version:
                # Not somebody else's change: the row does not take its own version.
                raise RuntimeError("the ledger does not agree with its own row version")
            job = latest

    def _take_back(self, now: datetime) -> None:
        offered = {job.nonce: job for job in self._open() if job.state is JobState.OFFERED}
        for nonce, reason in self.unsent().items():
            if nonce in offered:
                self._uncount(offered[nonce], reason, now)

    def _uncount(self, job: PrepJob, reason: str, now: datetime) -> None:
        """This wake did not go out: an outage of the mail uses up no job's limit."""
        event = JobEvent(now, job.state, WAKE_NOT_SENT + reason, job.attempt)
        self._note(job, wakes=max(0, job.wakes - 1), events=(*job.events, event))

    def _spent(self, job: PrepJob) -> bool:
        """Woken as often as is allowed, and nobody came."""
        return self.wake is not None and job.wakes >= self.policy.max_wakes

    def _settle_elapsed(self, now: datetime, alerts: list[Alert]) -> None:
        for job in list(self._open()):
            if job.state in (JobState.COMMITTING, JobState.UNCERTAIN):
                expired = job.lease_until is not None and job.lease_until <= now
                if job.state is JobState.UNCERTAIN or expired:
                    self._reconcile(job, now, alerts)
            elif job.start_at <= now:
                why = f"started_while_{job.state.value}"
                self._move(job, JobState.MISSED, why, now, **taken_away(job))
                alerts.append(Alert(AlertCode.MISSED, job.job_id, job.reason))
            elif job.state is JobState.OFFERED and self._lost(job, now):
                self._move(job, JobState.PLANNED, "too_late_to_prepare", now, nonce=None)
            elif job.state is JobState.OFFERED and (
                job.offered_at is None or now - job.offered_at >= self.policy.offer_ttl
            ):
                self._move(job, JobState.PLANNED, "wake_unanswered", now, nonce=None)
                alerts.append(Alert(AlertCode.WAKE_UNANSWERED, job.job_id))
            elif job.state is JobState.CLAIMED and claim_expired(job, now):
                # Marked before its slot is given away: a renewal on the way then fails.
                # A commit that is running keeps its row and its slot, and is not stopped by
                # the expiry: it holds the lock, reads the Meeting again and nobody else has
                # the job. When it ends unwritten, the next tick marks the claim.
                if not job.commit_open and job.reason != CLAIM_EXPIRED and not self._expire(job):
                    continue  # changed meanwhile, perhaps renewed: the next tick looks again
                detail = "may_hold_the_lock" if job.commit_open else ""
                alerts.append(Alert(AlertCode.CLAIM_EXPIRED, job.job_id, detail))
            elif job.state is JobState.CLAIMED:
                if now > job.native_deadline:
                    alerts.append(Alert(AlertCode.TARGET_PASSED, job.job_id, "native"))
                last = job.lease_until is None or job.lease_until <= now + (
                    self.policy.claim_extension
                )
                if last and self.policy.renew_from(job) is None:
                    detail = "source_unavailable" if job.unread_renewals else ""
                    alerts.append(Alert(AlertCode.CLAIM_AT_LIMIT, job.job_id, detail))

    def _expire(self, job: PrepJob) -> bool:
        now = self.clock()
        event = JobEvent(now, job.state, CLAIM_EXPIRED, job.attempt)
        marked = replace(
            job,
            row_version=job.row_version + 1,
            reason=CLAIM_EXPIRED,
            events=(*job.events, event),
        )
        return self.ledger.expire(marked, job.row_version)

    def _in_use(self, jobs: Sequence[PrepJob], now: datetime, alerts: list[Alert]) -> int:
        """The research slots that somebody has, or may still have."""
        # A claim ends at most `claim_lease` after the start, however late it was taken.
        back = self.policy.initial.native + self.policy.claim_total
        closed = self.ledger.closed_since(now - back)
        at_work = [job for job in (*jobs, *closed) if _at_work(job, now)]
        for job in at_work:
            left = job.state not in (JobState.CLAIMED, JobState.COMMITTING)
            if left and job.commit_open and (job.lease_until is None or job.lease_until <= now):
                alerts.append(Alert(AlertCode.COMMIT_NOT_ENDED, job.job_id))
        return len(at_work)

    def _free_dead_lock(self) -> None:
        """Free a lock whose own job proves that no write was or can be sent under it.

        The intent is stored before a write and compares the row version, so an
        attempt that is no longer claimed, committing or uncertain can send nothing.
        A holder this ledger does not know belongs to another writer and is left.
        """
        holder = self.lock.holder()
        if holder is None:
            return
        job = self.ledger.get(holder.partition(":")[0])
        if job is None:
            return
        live = job.state in (JobState.CLAIMED, JobState.COMMITTING, JobState.UNCERTAIN)
        if not live or holder != _holder(job, job.attempt):
            self.lock.release(holder)

    # --- offering ---------------------------------------------------------------

    def _offer(self, now: datetime, alerts: list[Alert]) -> tuple[tuple[str, ...], int]:
        jobs = list(self._open())
        planned = [job for job in jobs if _is(job, "planned")]
        early = self._opens(planned)
        opens = {
            job.job_id: self.free_from(max(now, early[job.job_id]), self.policy.budget(job.phase))
            for job in planned
        }
        lost = {job.job_id for job in planned if self._lost(job, opens[job.job_id])}
        planned = [job for job in planned if job.job_id not in lost]
        finishes = project_finishes(
            [job for job in jobs if job.job_id not in lost], opens, self.policy, now
        )
        for job in jobs:
            if job.job_id in lost:
                passed = now > job.native_deadline
                word = AlertCode.TARGET_PASSED if passed else AlertCode.AT_RISK
                alerts.append(Alert(word, job.job_id, "native"))
        for job in planned:
            if now > job.native_deadline:
                alerts.append(Alert(AlertCode.TARGET_PASSED, job.job_id, "native"))
            elif finishes[job.job_id] > job.native_deadline:
                alerts.append(Alert(AlertCode.AT_RISK, job.job_id, "native"))
        busy = self._in_use(jobs, now, alerts)
        ready = sorted(
            (
                job
                for job in planned
                if self._may_open(job, opens, now)
                and self._initial_done(job)
                and not _at_work(job, now)  # its last worker has not stopped yet
            ),
            # A job that nobody answers keeps no slot from one that can still be woken.
            key=lambda job: (self._spent(job), urgency(job, self.policy, now)),
        )
        offered: list[str] = []
        for job in ready[: max(0, self.policy.research_slots - busy)]:
            nonce = self.token()
            woken = self.wake is not None and not self._spent(job)
            # Counted before it is sent: a crash in between costs one wake and repeats none.
            moved = self._move(
                job,
                JobState.OFFERED,
                "offered",
                now,
                nonce=nonce,
                offered_at=now,
                wakes=job.wakes + woken,
            )
            if moved is not None:
                offered.append(job.job_id)
                if self.wake is None:
                    continue
                if not woken:
                    alerts.append(Alert(AlertCode.WAKE_FAILED, job.job_id, "wake_limit"))
                else:
                    try:
                        self.wake.emit(nonce)
                    except WakeNotSentError as error:
                        alerts.append(Alert(AlertCode.WAKE_FAILED, job.job_id, error.reason))
                        if not error.maybe_sent:
                            self._uncount(moved, error.reason, now)
                    except Exception:
                        # The offer stands: any worker that asks still finds it.
                        alerts.append(Alert(AlertCode.WAKE_FAILED, job.job_id))
        return tuple(offered), len(ready) - len(offered)

    def _lost(self, job: PrepJob, at: datetime) -> bool:
        """Work that begins then ends after its deadline, and nobody would be asked for it."""
        return self.late_is_refused and too_late(job, self.policy, at)

    def _initial_of(self, job: PrepJob) -> PrepJob | None:
        jobs = self.ledger.latest_revision(job.meeting_id)
        return next(
            (
                j
                for j in jobs
                if j.phase is Phase.INITIAL and j.schedule_revision == job.schedule_revision
            ),
            None,
        )

    def _initial_done(self, job: PrepJob) -> bool:
        if job.phase is Phase.INITIAL:
            return True
        initial = self._initial_of(job)
        return initial is not None and initial.state.done

    def _current_verified(
        self, found: Mapping[str, Disposition], now: datetime
    ) -> tuple[PrepJob, ...]:
        """The verified jobs of Meetings that are still to come and still eligible."""
        return tuple(
            job
            for meeting_id, disposition in found.items()
            if disposition is Disposition.ELIGIBLE
            for job in self.ledger.latest_revision(meeting_id)
            if job.state is JobState.VERIFIED and job.obsolete is None and job.start_at > now
        )

    @staticmethod
    def _render_queue(current: Sequence[PrepJob]) -> tuple[str, ...]:
        """The renderer has its own capacity; the existing notebook worker does the work."""
        waiting = [
            job
            for job in current
            if readiness(job).stages[Stage.NAS] is not StageState.VERIFIED
            # The current native prep is someone else's: a person decides first.
            and job.reason != "external_writer_is_head"
        ]
        waiting.sort(key=lambda job: (job.device_deadline, job.job_id))
        return tuple(job.job_id for job in waiting)

    # --- the worker's side --------------------------------------------------------

    def accept_wake(self, nonce: str, sender: str, *, trusted_sender: str) -> bool:
        """Whether a wake is genuine and current. It starts a worker and grants nothing."""
        return sender == trusted_sender and any(
            job.state is JobState.OFFERED and job.nonce == nonce for job in self._open()
        )

    def claim_next(self, claim_token: str | None = None) -> PrepJob | None:
        """The most urgent offer, claimed once; `None` when nothing is offered.

        A worker that keeps a token of its own before it asks (random, for this claim
        alone) can ask again after a lost answer: it gets the claim it already has.
        """
        now = self.clock()
        jobs = list(self._open())
        if claim_token is not None:
            if len(claim_token) < _TOKEN_LENGTH:
                raise ValueError("a claim token is random and at least 32 characters")
            mine = (j for j in jobs if claim_token in (j.claim_token, j.stopping))
            if (had := next(mine, None)) is not None:
                live = had.state is JobState.CLAIMED and not claim_expired(had, now)
                return had if live else None
        offers = [j for j in jobs if _is(j, "offered") and j.start_at > now]
        for job in sorted(offers, key=lambda j: urgency(j, self.policy, now)):
            if self.free_from(now, self.policy.budget(job.phase)) > now:
                continue  # offered before, and nobody asked until now
            if self._lost(job, now):
                continue
            if not self._still_ours(job, now):
                continue  # its series is no longer enrolled: the next tick withdraws the job
            if job.attempt - job.attempt_base >= self.policy.max_attempts:
                why = "attempts_exhausted"
                self._move(job, JobState.HELD, why, now, holds=(why,), nonce=None)
                continue
            claimed = self._move(
                job,
                JobState.CLAIMED,
                "claimed",
                now,
                nonce=None,
                attempt=job.attempt + 1,
                wakes=0,  # answered
                claim_token=claim_token or self.token(),
                stopping=None,
                claimed_at=now,
                commit_open=False,
                lease_until=now + self.policy.claim_lease,
                renewals=0,
                renewed_at=None,
                unread_renewals=0,
            )
            if claimed is not None:
                return claimed
        return None

    def _still_ours(self, job: PrepJob, now: datetime) -> bool:
        """An offer can outlive the enrolment of its series, and nobody has begun it yet."""
        if self.rules.enrolled_series_ids is None or job.meeting_id in self.rules.begun_meeting_ids:
            return True
        try:
            entry = self.source.occurrence(job.meeting_id)
        except SourceUnavailableError:
            return False
        if entry is None:
            return False
        return classify((entry,), self.rules, now)[job.meeting_id] is not Disposition.NOT_ENROLLED

    def renew(self, job_id: str, claim_token: str) -> Renewal:
        """The worker keeps its own live claim for longer. Nothing else comes of it.

        The Meeting is read first: one that moved, was cancelled or has started gives no
        more time, and `tick` then settles the job. When it cannot be read the claim is
        renewed all the same, because that is what the renewal is for. The ledger must
        answer: when that is down too, this raises, and the claim keeps the lease it has.
        """
        renewal = self._renew(job_id, claim_token)
        return renewal if renewal.as_of is not None else replace(renewal, as_of=self.clock())

    def _renew(self, job_id: str, claim_token: str) -> Renewal:
        job = self.ledger.get(job_id)
        if job is None or job.state is not JobState.CLAIMED or job.claim_token != claim_token:
            return Renewal(RenewalOutcome.NOT_YOUR_CLAIM)
        now = self.clock()
        if claim_expired(job, now) or job.claimed_at is None:
            return Renewal(RenewalOutcome.EXPIRED)
        # Its writes are compared with the row version: a renewal would make them fail.
        if job.commit_open:
            return Renewal(RenewalOutcome.COMMIT_IN_PROGRESS, job.lease_until)
        opens = self.policy.renew_from(job)
        if opens is None or now < opens:
            why = RenewalOutcome.AT_LIMIT if opens is None else RenewalOutcome.TOO_EARLY
            return Renewal(why, job.lease_until, opens)
        why, unread = RenewalOutcome.RENEWED, 0
        try:
            entry = self.source.occurrence(job.meeting_id)
        except SourceUnavailableError:
            why, unread = RenewalOutcome.RENEWED_UNREAD, job.unread_renewals + 1
        now = self.clock()  # the read can take long
        if claim_expired(job, now):
            return Renewal(RenewalOutcome.EXPIRED)
        if not unread:
            if entry is None:
                return Renewal(RenewalOutcome.SOURCE_ABSENT, job.lease_until)
            refused = self._refusal(job, entry, now)
            if refused is not None:
                return Renewal(RenewalOutcome(refused.value), job.lease_until)
        elif not self._open_day(now):  # nothing can be written on it, seen or unseen
            return Renewal(RenewalOutcome.NOT_ELIGIBLE, job.lease_until)
        limit = self.policy.claim_limit(job.claimed_at, job.start_at)
        renewed = replace(
            job,
            row_version=job.row_version + 1,
            lease_until=min(now + self.policy.claim_extension, limit),
            renewals=job.renewals + 1,
            renewed_at=now,
            unread_renewals=unread,
            events=(*job.events, JobEvent(now, job.state, why.value, job.attempt)),
        )
        if not self.ledger.renew(renewed, job.row_version):
            latest = self.ledger.get(job_id)
            if latest is None or latest.claim_token != claim_token:
                return Renewal(RenewalOutcome.CONFLICT)
            if claim_expired(latest, self.clock()):
                return Renewal(RenewalOutcome.EXPIRED)
            opens = self.policy.renew_from(latest)
            return Renewal(RenewalOutcome.CONFLICT, latest.lease_until, opens)
        return Renewal(why, renewed.lease_until, self.policy.renew_from(renewed), now)

    def _open_day(self, now: datetime) -> bool:
        return is_open(now, self.policy.zone)

    def _refusal(self, job: PrepJob, entry: RosterEntry, now: datetime) -> CommitOutcome | None:
        """Why this job may not be worked on or written any more, from its Meeting as read."""
        found = classify((entry,), self.rules, now)[job.meeting_id]
        if found is Disposition.STARTED or job.start_at <= now:
            return CommitOutcome.STARTED
        if found is not Disposition.ELIGIBLE or not self._open_day(now):
            return CommitOutcome.NOT_ELIGIBLE
        if entry.schedule_digest() != job.schedule_digest:
            return CommitOutcome.SOURCE_CHANGED
        return None

    def commit(self, job_id: str, claim_token: str, draft: Draft) -> CommitOutcome:
        job = self.ledger.get(job_id)
        now = self.clock()
        if (
            job is None
            or job.state is not JobState.CLAIMED
            or job.claim_token != claim_token
            or claim_expired(job, now)
        ):
            return CommitOutcome.NOT_YOUR_CLAIM
        writes = draft.material and not draft.reviewed
        if writes and self.head_must_be_checked and not self._checks_head():
            return CommitOutcome.HEAD_NOT_PROTECTED
        # One call at a time for a claim, stored before the lock is touched. A repeated
        # call never reaches the lock, so it cannot free it under the first one.
        if job.commit_open:
            return CommitOutcome.COMMIT_IN_PROGRESS
        opened = self._note(job, commit_open=True)
        if opened is None:
            return CommitOutcome.COMMIT_IN_PROGRESS
        holder = _holder(job, job.attempt)
        if self.lock.acquire(holder):
            outcome = self._commit_locked(opened, draft)
            if outcome is not CommitOutcome.UNCERTAIN:
                self.lock.release(holder)
        else:
            outcome = CommitOutcome.LOCK_BUSY
        self._end_commit(job)
        return outcome

    def _checks_head(self) -> bool:
        return any(
            callable(getattr(self.prep, name, None)) for name in ("submit_job", "submit_on_head")
        )

    def _submit(self, job: PrepJob, digest: str, head: int) -> None:
        if callable(getattr(self.prep, "submit_job", None)):
            cast(OrderedPrep, self.prep).submit_job(job, head)
        elif self.head_must_be_checked:
            cast(HeadCheckedPrep, self.prep).submit_on_head(job.meeting_id, digest, head)
        else:
            self.prep.submit(job.meeting_id, digest)

    def _end_commit(self, job: PrepJob) -> None:
        """Say that this call sends nothing any more, whatever became of the job meanwhile."""
        after = self.ledger.get(job.job_id)
        while after is not None and after.commit_open and after.attempt == job.attempt:
            if self._note(after, commit_open=False) is not None:
                return
            after = self.ledger.get(job.job_id)

    def give_up(self, job_id: str, claim_token: str) -> bool:
        """The worker has stopped: it hands back its own claim, under which nothing was sent,
        or frees the slot it had when its claim was taken away."""
        job = self.ledger.get(job_id)
        while job is not None and job.stopping == claim_token and not job.commit_open:
            if self._note(job, stopping=None) is not None:
                return True
            job = self.ledger.get(job_id)
        if (
            job is None
            or job.state is not JobState.CLAIMED
            or job.claim_token != claim_token
            or job.commit_open
        ):
            return False
        now = self.clock()
        return self._move(job, JobState.PLANNED, "given_up", now, claim_token=None) is not None

    def _commit_locked(self, job: PrepJob, draft: Draft) -> CommitOutcome:
        if any(check.version is None for check in draft.dependencies):
            why = "dependency_unavailable"
            self._move(
                job,
                JobState.HELD,
                why,
                self.clock(),
                holds=(why,),
                claim_token=None,
                commit_open=False,
            )
            return CommitOutcome.DEPENDENCY_UNAVAILABLE
        try:
            entry = self.source.occurrence(job.meeting_id)
            history = self.prep.history(job.meeting_id)
        except SourceUnavailableError:
            return CommitOutcome.SOURCE_UNAVAILABLE
        now = self.clock()
        if entry is None:
            return CommitOutcome.SOURCE_UNAVAILABLE
        refused = self._refusal(job, entry, now)
        if refused is not None:
            return refused
        if entry.version != draft.source_version:
            return CommitOutcome.SOURCE_CHANGED
        head = history[-1].version if history else 0
        if job.submitted_digest is not None and self._landed(job, history) is not None:
            # An earlier attempt landed after all: there is nothing to send.
            sent = self._move(job, JobState.COMMITTING, "earlier_write_found", now)
            return CommitOutcome.NOT_YOUR_CLAIM if sent is None else self._settle(sent, history)
        if head != draft.expected_head:
            return CommitOutcome.HEAD_ADVANCED
        if (
            draft.reviewed
            and draft.digest is not None
            and draft.digest != (history[-1].digest if history else None)
        ):
            # "The brief is unchanged", with another brief.
            return CommitOutcome.REFUSED
        if (draft.result_kind == RefreshKind.VERIFIED_NO_CHANGE and draft.material) or (
            draft.result_kind == RefreshKind.MATERIAL_CHANGE
            and (draft.reviewed or not draft.material or draft.digest is None)
        ):
            # What it is called and what it asks for are not the same thing.
            return CommitOutcome.REFUSED
        if draft.reviewed or not draft.material:
            return self._commit_unchanged(job, draft, head, now)
        if draft.digest is None:
            return CommitOutcome.COVERAGE_INCOMPLETE
        # Native answers content it already holds by replaying the stored run: no new
        # version. That is success only when the content is the current prep.
        held = [version.version for version in history if version.digest == draft.digest]
        if held and held[-1] != head:
            return CommitOutcome.REFUSED
        if held and job.phase is Phase.REFRESH:
            # The same brief again is "nothing changed" and needs that proof.
            return self._commit_unchanged(job, draft, head, now)
        if held and not draft.dependencies:
            return CommitOutcome.COVERAGE_INCOMPLETE
        sending = self._move(
            job,
            JobState.COMMITTING,
            "already_current" if held else "sending",
            now,
            expected_head=head - 1 if held else head,
            submitted_digest=draft.digest,
            source_version=entry.version,
            evidence_cutoff=draft.evidence_cutoff,
            dependencies=draft.dependencies,
            late_records=draft.late_records,
            body_sha256=draft.body_sha256,
            coverage_receipt=draft.coverage_receipt,
            result_kind=draft.result_kind,
            delta=draft.delta,
        )
        if sending is None:
            return CommitOutcome.NOT_YOUR_CLAIM
        if held:
            return self._settle(sending, history)
        if self.clock() >= job.start_at:
            self._move_after_write(
                sending,
                JobState.PLANNED,
                "started_before_sending",
                self.clock(),
                claim_token=None,
                commit_open=False,
            )
            return CommitOutcome.STARTED
        try:
            self._submit(sending, draft.digest, head)
        except SubmitRefusedError as error:
            why = error.reason
            self._move_after_write(
                sending,
                JobState.PLANNED,
                "submit_refused" if why == "refused" else f"submit_refused:{why}",
                self.clock(),
                claim_token=None,
                commit_open=False,
            )
            return CommitOutcome.REFUSED
        except SubmitUncertainError:
            pass
        try:
            history = self.prep.history(job.meeting_id)
        except SourceUnavailableError:
            history = ()
        return self._settle(sending, history)

    def _commit_unchanged(
        self, job: PrepJob, draft: Draft, head: int, now: datetime
    ) -> CommitOutcome:
        """A refresh that writes nothing, because the current brief still stands.

        Both results need every source of the first prep, read again. `NO_CHANGE`
        also needs all of them equal and nothing new. `REVIEWED_UNCHANGED` is the
        worker's own judgement on what did change, so it is kept apart and says what.
        """
        initial = self._initial_of(job)
        if (
            job.phase is not Phase.REFRESH
            or initial is None
            or initial.state is not JobState.VERIFIED
            or initial.prep_version != head
            or not initial.dependencies
            or initial.evidence_cutoff is None
            or draft.evidence_cutoff <= initial.evidence_cutoff
        ):
            return CommitOutcome.COVERAGE_INCOMPLETE
        read: dict[str, set[str | None]] = {}
        for check in draft.dependencies:
            read.setdefault(check.key, set()).add(check.version)
        known = {source.key: source.version for source in initial.dependencies}
        if known.keys() - read.keys():
            return CommitOutcome.COVERAGE_INCOMPLETE
        # A source the first prep never read is a change too.
        changed = tuple(sorted(key for key in read if read[key] != {known.get(key)}))
        state, outcome = JobState.NO_CHANGE, CommitOutcome.NO_CHANGE
        if changed or draft.new_records:
            if not draft.reviewed:
                return CommitOutcome.COVERAGE_INCOMPLETE
            state, outcome = JobState.REVIEWED_UNCHANGED, CommitOutcome.REVIEWED_UNCHANGED
        moved = self._move(
            job,
            state,
            "every_source_unchanged" if state is JobState.NO_CHANGE else "changes_reviewed",
            now,
            claim_token=None,
            completed_at=now,
            prep_version=head,
            evidence_cutoff=draft.evidence_cutoff,
            dependencies=draft.dependencies,
            late_records=draft.late_records,
            changed_sources=changed,
            new_records=draft.new_records,
            body_sha256=initial.body_sha256,
            coverage_receipt=draft.coverage_receipt,
            result_kind=draft.result_kind,
        )
        return CommitOutcome.NOT_YOUR_CLAIM if moved is None else outcome

    # --- settling a write that may exist --------------------------------------------

    @staticmethod
    def _landed(job: PrepJob, history: Sequence[NativePrepVersion]) -> NativePrepVersion | None:
        expected = job.expected_head or 0
        return next(
            (v for v in history if v.version > expected and v.digest == job.submitted_digest), None
        )

    def _settle(self, job: PrepJob, history: Sequence[NativePrepVersion]) -> CommitOutcome:
        now = self.clock()
        landed = self._landed(job, history)
        if landed is None:
            if job.state is JobState.COMMITTING:
                self._move_after_write(job, JobState.UNCERTAIN, "not_seen_on_readback", now)
            return CommitOutcome.UNCERTAIN
        others = [v for v in history if v.version > (job.expected_head or 0) and v is not landed]
        reason = "read_back"
        if others:
            last = history[-1].version == landed.version
            reason = "external_writer" if last else "external_writer_is_head"
        edition = edition_id(job, landed.version, landed.digest)
        # Content that was there before counts from now, when it was checked again.
        reused = job.reason == "already_current"
        self._move_after_write(
            job,
            JobState.VERIFIED,
            reason,
            now,
            claim_token=None,
            prep_version=landed.version,
            edition_id=edition,
            body_sha256=landed.body_sha256 or job.body_sha256,
            prep_version_id=landed.prep_version_id,
            prep_run_id=landed.prep_run_id,
            completed_at=now if reused else landed.written_at,
            receipts=(
                *job.receipts,
                StageReceipt(Stage.NATIVE, StageState.VERIFIED, edition, now),
            ),
        )
        return CommitOutcome.VERIFIED

    def _reconcile(self, job: PrepJob, now: datetime, alerts: list[Alert]) -> None:
        """Read only. It never sends, and never concludes that a write will not come."""
        try:
            history = self.prep.history(job.meeting_id)
        except SourceUnavailableError:
            alerts.append(Alert(AlertCode.UNCERTAIN, job.job_id, "history_unavailable"))
            return
        if self._settle(job, history) is CommitOutcome.UNCERTAIN:
            alerts.append(Alert(AlertCode.UNCERTAIN, job.job_id, job.reason))
            return
        self._unlock(job)
        settled = self.ledger.get(job.job_id)
        if settled is not None and settled.reason in _EXTERNAL:
            alerts.append(Alert(AlertCode.EXTERNAL_WRITER, job.job_id, settled.reason))

    def _unlock(self, job: PrepJob) -> None:
        for attempt in range(1, job.attempt + 1):
            self.lock.release(_holder(job, attempt))

    def release(self, job_id: str, evidence: ReleaseEvidence) -> bool:
        """Someone with authority records that no worker is on this job any more.

        The only way out of an orphaned claim, an unresolved write, a lock left by a
        crash, or a hold the roster cannot lift. The native record is read first, so
        a write that did land is kept and not repeated.
        """
        job = self.ledger.get(job_id)
        now = self.clock()
        if job is None:
            return False
        reason = f"{RELEASED}{evidence.authority}:{evidence.reference}"
        if job.state in (JobState.COMMITTING, JobState.UNCERTAIN):
            try:
                history = self.prep.history(job.meeting_id)
            except SourceUnavailableError:
                return False
            if self._landed(job, history) is not None:
                self._settle(job, history)
                self._unlock(job)
                return True
            if job.state is JobState.COMMITTING:
                step = self._move(job, JobState.UNCERTAIN, "released", now)
                if step is None:
                    return False
                job = step
        if job.state in (JobState.CLAIMED, JobState.UNCERTAIN, JobState.HELD):
            to = JobState.MISSED if job.start_at <= now else JobState.PLANNED
            freed = self._move(
                job,
                job.obsolete or to,
                reason,
                now,
                claim_token=None,
                lease_until=None,
                attempt_base=job.attempt,
                holds=(),
                commit_open=False,
                stopping=None,
                wakes=0,
            )
            if freed is None:
                return False
        elif job.state in (JobState.PLANNED, JobState.OFFERED) and job.wakes:
            # For example after the mail server was repaired: wake it again.
            event = JobEvent(now, job.state, reason, job.attempt)
            stopped: dict[str, Any] = {"commit_open": False, "stopping": None}
            if self._note(job, wakes=0, events=(*job.events, event), **stopped) is None:
                return False
        elif job.commit_open or job.stopping is not None:
            event = JobEvent(now, job.state, reason, job.attempt)
            events = (*job.events, event)
            if self._note(job, commit_open=False, stopping=None, events=events) is None:
                return False
        self._unlock(job)
        return True

    # --- what happens after the native prep --------------------------------------------

    def record_stage(
        self, job_id: str, stage: Stage, state: StageState, edition: str, observed_at: datetime
    ) -> bool:
        """Add one observation of this edition. The native stage is only set by `commit`."""
        job = self.ledger.get(job_id)
        if (
            job is None
            or job.state is not JobState.VERIFIED
            or stage is Stage.NATIVE
            or job.edition_id != edition
        ):
            return False
        receipt = StageReceipt(stage, state, edition, observed_at)
        added = replace(job, receipts=(*job.receipts, receipt), row_version=job.row_version + 1)
        return self.ledger.replace(added, job.row_version)


def _holder(job: PrepJob, attempt: int) -> str:
    """The lock holder of one attempt: known from the ledger alone, after any crash."""
    return f"{job.job_id}:{attempt}"


def _at_work(job: PrepJob, now: datetime) -> bool:
    """Whether somebody has this job's slot, or may have it: never only because of a clock.

    A claim ends for its slot when it is marked `claim_expired`, which the ledger does only
    after the lease, and when no commit is open. After a claim was taken away its worker
    can store no intent to write; it counts until it says that it stopped or its lease ends.
    """
    if job.state in (JobState.OFFERED, JobState.COMMITTING):
        return True
    if job.state.done:
        return False
    if job.commit_open:
        return True
    if job.state is JobState.CLAIMED:
        return job.reason != CLAIM_EXPIRED
    return job.stopping is not None and job.lease_until is not None and job.lease_until > now


def _is(job: PrepJob, state: str) -> bool:
    return job.state.value == state

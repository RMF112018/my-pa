"""MPI-DDEP D2: the roster against the job ledger, and the plan that follows from it.

What the dispatcher (`prep_dispatch`) and its report-only form (`prep_dispatch_report`)
share. Nothing here can offer, claim or write a prep: this module knows no commit
lock, no native prep and no wake, and `RosterPlanner` has no field for one. The
only thing it writes is the job ledger.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Final, Protocol

from my_pa.domain.meeting.prep_dispatch import (
    JobEvent,
    JobState,
    Phase,
    PrepDispatchPolicy,
    PrepJob,
    job_id_of,
    new_job,
    plan_starts,
    transition,
)
from my_pa.domain.meeting.prep_roster import (
    CalendarNote,
    CalendarObservation,
    CalendarState,
    Disposition,
    EligibilityRules,
    RosterEntry,
    RosterPage,
    RosterReceipt,
    SourceUnavailableError,
    calendar_notes,
    classify,
    roster_receipt,
    within_business_days,
)

__all__ = [
    "CLAIM_EXPIRED",
    "MAX_ROSTER_PAGES",
    "JobLedger",
    "RosterPlanner",
    "RosterSource",
    "SourceUnavailableError",
    "claim_expired",
    "taken_away",
]

#: 100 Meetings a page: far past any real two weeks; reaching it is an incomplete read.
MAX_ROSTER_PAGES: Final = 50
_LEDGER_PAGE: Final = 50


class RosterSource(Protocol):
    def page(
        self, window_from: datetime, window_until: datetime, after: str | None
    ) -> RosterPage: ...

    def occurrence(self, meeting_id: str) -> RosterEntry | None: ...


class JobLedger(Protocol):
    """Durable jobs. A write is atomic and compares the row version."""

    def insert(self, job: PrepJob) -> bool: ...

    def replace(self, job: PrepJob, expected_row_version: int) -> bool: ...

    def get(self, job_id: str) -> PrepJob | None: ...

    def open_page(self, after: tuple[datetime, str] | None, limit: int) -> Sequence[PrepJob]:
        """Jobs in no terminal state, by `(native_deadline, job_id)`."""
        ...

    def latest_revision(self, meeting_id: str) -> Sequence[PrepJob]: ...

    def closed_since(self, native_deadline: datetime) -> Sequence[PrepJob]:
        """Jobs in a terminal state whose native deadline is that moment or later."""
        ...


#: Holds the roster itself can lift again. The others need a person.
_SOURCE_HOLDS: Final = frozenset(
    {
        *(d.value for d in Disposition if d.held),
        "source_absent",
        "source_unavailable",
    }
)


#: The mark on a claim whose lease ran out. The job is offered again only after a named
#: release, or when the worker itself hands the claim back and so says that it has stopped.
CLAIM_EXPIRED: Final = "claim_expired"


def claim_expired(job: PrepJob, now: datetime) -> bool:
    return job.reason == CLAIM_EXPIRED or (job.lease_until is not None and job.lease_until <= now)


def taken_away(job: PrepJob) -> dict[str, Any]:
    """The fields of a job whose claim ends without its worker: who has yet to stop."""
    return {"claim_token": None, "stopping": job.claim_token or job.stopping}


class RosterPlanner:
    """The shared half: reads the roster, keeps the jobs in step with it, forecasts."""

    __slots__ = ()

    source: RosterSource
    ledger: JobLedger
    clock: Callable[[], datetime]
    rules: EligibilityRules
    policy: PrepDispatchPolicy

    def _read_pages(self, now: datetime) -> tuple[RosterPage, ...] | None:
        """Every page that could be read; `None` when not even the first one."""
        until = now + self.policy.horizon
        pages: list[RosterPage] = []
        after: str | None = None
        try:
            while len(pages) < MAX_ROSTER_PAGES:
                page = self.source.page(now, until, after)
                pages.append(page)
                if not page.has_more or not page.entries:
                    break
                after = page.entries[-1].meeting_id
        except SourceUnavailableError:
            if not pages:
                return None
        return tuple(pages)

    def _read_roster(self, now: datetime) -> RosterReceipt | None:
        pages = self._read_pages(now)
        return None if pages is None else self._receipt(pages, now)

    def _receipt(self, pages: Sequence[RosterPage], now: datetime) -> RosterReceipt:
        until = now + self.policy.horizon
        return roster_receipt(pages, window_from=now, window_until=until, observed_at=now)

    def _reconcile_roster(
        self, receipt: RosterReceipt | None, calendar: CalendarObservation | None, now: datetime
    ) -> tuple[Mapping[str, Disposition], tuple[tuple[str | None, CalendarNote], ...]]:
        """Bring the jobs in step with the roster; each Meeting's disposition, and the notes."""
        entries = {} if receipt is None else {e.meeting_id: e for e in receipt.entries}
        notes = () if calendar is None else calendar_notes(entries.values(), calendar)
        conflicts = frozenset(i for i, note in notes if i and note is CalendarNote.CONFLICT)
        found = classify(entries.values(), self.rules, now, calendar_conflicts=conflicts)
        liftable = _SOURCE_HOLDS
        if calendar is None or calendar.state is not CalendarState.COMPLETE:
            # Without a whole calendar there is no evidence that a conflict has ended.
            liftable -= {Disposition.HELD_CALENDAR_CONFLICT.value}
        if receipt is not None and receipt.complete:
            for meeting_id, entry in entries.items():
                self._apply(entry, found[meeting_id], now, liftable, meeting_id in conflicts)
            unread = {job.meeting_id for job in self._open()} - entries.keys()
        else:
            # The roster cannot be trusted to be whole: plan nothing new, and prove
            # each known job's Meeting by its own read.
            unread = {job.meeting_id for job in self._open()}
        for meeting_id in sorted(unread):
            # One row cannot show that its duplicate is gone.
            self._apply_single(
                meeting_id, conflicts, now, liftable - {Disposition.HELD_DUPLICATE.value}
            )
        self._sweep_old_revisions(now)
        return found, notes

    def _apply_single(
        self,
        meeting_id: str,
        conflicts: frozenset[str],
        now: datetime,
        liftable: frozenset[str],
    ) -> None:
        """A known job whose Meeting the roster did not show: ask for it by its id."""
        try:
            entry = self.source.occurrence(meeting_id)
        except SourceUnavailableError:
            self._hold(self.ledger.latest_revision(meeting_id), "source_unavailable", now)
            return
        if entry is None:
            # Not found is not cancelled.
            self._hold(self.ledger.latest_revision(meeting_id), "source_absent", now)
            return
        found = classify((entry,), self.rules, now, calendar_conflicts=conflicts)
        self._apply(entry, found[meeting_id], now, liftable, meeting_id in conflicts)

    def _apply(
        self,
        entry: RosterEntry,
        found: Disposition,
        now: datetime,
        liftable: frozenset[str],
        conflict: bool,
    ) -> None:
        jobs = self.ledger.latest_revision(entry.meeting_id)
        moved = bool(jobs) and jobs[0].schedule_digest != entry.schedule_digest()
        if found is Disposition.STARTED:
            if moved:
                self._withdraw(jobs, JobState.SUPERSEDED, "moved_to_a_past_start", now)
            return
        if not found.held and found is not Disposition.ELIGIBLE:
            self._withdraw(jobs, JobState.CANCELLED, found.value, now)
            return
        if found is Disposition.HELD_INVALID_TIME:
            self._hold(jobs, found.value, now)
            return
        withdrawn = any(
            job.obsolete or job.state in (JobState.CANCELLED, JobState.SUPERSEDED) for job in jobs
        )
        if not jobs or moved or withdrawn:
            if moved:
                self._withdraw(jobs, JobState.SUPERSEDED, "schedule_changed", now)
            by_phase = {job.phase: job for job in jobs}
            revision = jobs[0].schedule_revision + 1 if jobs else 1
            for phase in Phase:
                self.ledger.insert(
                    new_job(
                        entry,
                        phase,
                        self.policy,
                        now,
                        revision=revision,
                        predecessor=by_phase.get(phase),
                    )
                )
        elif len(jobs) < len(Phase):
            # The process ended between the two inserts: add what is missing, as of then.
            known = jobs[0]
            before = self.ledger.get(known.predecessor_job_id or "")
            for phase in set(Phase) - {job.phase for job in jobs}:
                missing = new_job(
                    entry,
                    phase,
                    self.policy,
                    known.known_at,
                    revision=known.schedule_revision,
                    predecessor=None
                    if before is None
                    else self.ledger.get(
                        job_id_of(
                            before.meeting_id,
                            before.schedule_revision,
                            before.schedule_digest,
                            phase,
                        )
                    ),
                )
                self.ledger.insert(replace(missing, meeting_known_at=known.meeting_known_at))
        jobs = self.ledger.latest_revision(entry.meeting_id)
        reasons = {found.value} if found.held else set()
        if conflict:
            reasons.add(Disposition.HELD_CALENDAR_CONFLICT.value)
        for reason in sorted(reasons):
            self._hold(self.ledger.latest_revision(entry.meeting_id), reason, now)
        for job in self.ledger.latest_revision(entry.meeting_id):
            if job.state is not JobState.HELD:
                continue
            left = tuple(h for h in job.holds if h in reasons or h not in liftable)
            if not left:
                self._move(
                    job,
                    JobState.PLANNED,
                    "hold_cleared",
                    now,
                    holds=(),
                    source_version=entry.version,
                )
            elif left != job.holds:
                self._set_holds(job, left, now)

    def _hold(self, jobs: Sequence[PrepJob], reason: str, now: datetime) -> None:
        for job in jobs:
            if job.state is JobState.HELD:
                if reason not in job.holds:
                    self._set_holds(job, (*job.holds, reason), now)
            elif job.state in (JobState.PLANNED, JobState.OFFERED) or (
                # A worker keeps its claim while a source is briefly down: `commit`
                # reads the source itself before anything is sent.
                job.state is JobState.CLAIMED and reason != "source_unavailable"
            ):
                # An expired claim still needs its release when the hold has ended.
                expired = job.state is JobState.CLAIMED and claim_expired(job, now)
                holds = (reason, CLAIM_EXPIRED) if expired else (reason,)
                self._move(
                    job, JobState.HELD, reason, now, holds=holds, nonce=None, **taken_away(job)
                )

    def _set_holds(self, job: PrepJob, holds: tuple[str, ...], now: datetime) -> None:
        reason = "+".join(holds)
        event = JobEvent(now, JobState.HELD, reason, job.attempt)
        self._note(job, holds=holds, reason=reason, events=(*job.events, event))

    def _withdraw(self, jobs: Sequence[PrepJob], to: JobState, why: str, now: datetime) -> None:
        for job in jobs:
            if job.state in (JobState.COMMITTING, JobState.UNCERTAIN):
                # A write may exist: remember how to end, and let a read settle it.
                if job.obsolete is not to:
                    self._note(job, obsolete=to)
            elif not job.state.terminal:
                self._move(job, to, why, now, nonce=None, **taken_away(job))

    def _sweep_old_revisions(self, now: datetime) -> None:
        """A job that outlived its schedule because someone moved it at that moment."""
        for job in list(self._open()):
            latest = self.ledger.latest_revision(job.meeting_id)
            if latest and job.schedule_revision < latest[0].schedule_revision:
                self._withdraw((job,), JobState.SUPERSEDED, "schedule_changed", now)

    def _open(self) -> Iterator[PrepJob]:
        after: tuple[datetime, str] | None = None
        while page := self.ledger.open_page(after, _LEDGER_PAGE):
            yield from page
            after = (page[-1].native_deadline, page[-1].job_id)

    def _move(
        self, job: PrepJob, state: JobState, reason: str, now: datetime, **changes: object
    ) -> PrepJob | None:
        """Store the transition, or `None` when someone else moved the job first."""
        moved = transition(job, state, reason, now, **changes)
        return moved if self.ledger.replace(moved, job.row_version) else None

    def _note(self, job: PrepJob, **changes: object) -> PrepJob | None:
        """Store fields without a change of state, or `None` when the job moved first."""
        noted = replace(job, row_version=job.row_version + 1, **changes)  # type: ignore[arg-type]
        return noted if self.ledger.replace(noted, job.row_version) else None

    def _opens(self, planned: Sequence[PrepJob]) -> Mapping[str, datetime]:
        """From when each of these planned jobs may be offered, given all of them."""
        starts = plan_starts(planned, self.policy)
        opens: dict[str, datetime] = {}
        for job in planned:
            early = starts[job.job_id] - self.policy.budget(job.phase).slack
            on_day = within_business_days(early, starts[job.job_id] - early, self.policy.zone)
            latest = early if on_day else starts[job.job_id]
            opens[job.job_id] = self.policy.opens(job.phase, job.start_at, latest)
        return opens

    def _may_open(self, job: PrepJob, opens: Mapping[str, datetime], now: datetime) -> bool:
        work = self.policy.budget(job.phase).work
        return opens[job.job_id] <= now and within_business_days(now, work, self.policy.zone)

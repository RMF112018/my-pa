"""MPI-DDEP 07: the watchdog of the prep service. It runs beside it, never inside it.

It has a command and a process of its own (`python -m my_pa.bootstrap.prep_watch watchdog`), so a
service that never started, or that stopped before it could say so, is found all the same. It
reads what is stored, writes alerts and nothing else, and makes no prep, notebook or job.

`judge` says what is wrong with one Meeting now, `judge_service` with the parts themselves. A fact
is stored under its own id, so one that is found again, by the next turn or another process, is
the same row. Then what is stored is told, by the same rules as the notices of held refreshes: a
crash between the storing and the telling loses nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.application.notebook_notices import NotebookNotices
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook import is_weekend
from my_pa.domain.meeting.notebook_edition import Edition, EditionPhase, EditionState
from my_pa.domain.meeting.prep_alert import AlertKind, ServiceAlert
from my_pa.domain.meeting.prep_dispatch import (
    RELEASED,
    WAKE_NOT_SENT,
    JobState,
    Phase,
    PhaseBudget,
    PrepDispatchPolicy,
    PrepJob,
    too_late,
)
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.prep_write import PrepWriteReceipt

__all__ = ["AlertStore", "ServiceSeen", "Watchdog", "WatchedMeeting", "judge", "judge_service"]

#: So long before a notebook has to be there its absence is told, while somebody can still act.
LEAD: Final = timedelta(minutes=15)
#: So many wakes that nobody answered, or that did not go out, are told.
_WAKES: Final = 3


@dataclass(frozen=True, slots=True)
class WatchedMeeting:
    """A Meeting of a series that the setting names, coming or just begun, as it is stored now."""

    entry: RosterEntry
    #: The new step owns it: its series is named and its last check passed.
    enrolled: bool
    #: The older notebook step is switched on.
    older_step: bool
    jobs: Sequence[PrepJob] = ()
    head_version: int = 0
    #: The receipt behind the head. `None`: this service did not write it.
    receipt: PrepWriteReceipt | None = None
    editions: Sequence[Edition] = ()
    #: The older step has sent one, or may have.
    older_notebook: bool = False
    #: It gets a notebook at all: somebody other than the owner is invited.
    wanted: bool = True
    #: `None`: it could not be read now.
    register_version: str | None = None
    #: The rules want a prep of it.
    prepared: bool = True
    #: What a refresh is compared with is there, and is of the first prep as it was written.
    basis: bool = True
    #: The new step has it only because it was begun; the check of its series holds no more.
    lapsed: bool = False
    #: Workers are woken by email.
    wakes: bool = False
    #: Research that cannot be done by the deadline is not asked for (`PrepDispatch`).
    late_is_refused: bool = False


@dataclass(frozen=True, slots=True)
class ServiceSeen:
    #: The parts that should be running, and when each last ended a turn.
    beats: Mapping[str, datetime | None]
    longest_pause: timedelta
    #: Why the attempts' folder cannot be used.
    volume_fault: str | None = None
    #: The parts that are due more seldom, each with its own.
    pauses: Mapping[str, timedelta] = field(default_factory=dict)


def release_at(start_at: datetime, budget: PhaseBudget) -> datetime:
    """When the work of a phase has to begin, by the policy's own spans."""
    return start_at - budget.native - budget.work - budget.slack


def judge(seen: WatchedMeeting, policy: PrepDispatchPolicy, now: datetime) -> list[ServiceAlert]:
    entry = seen.entry
    if entry.status is not MeetingStatus.SCHEDULED:
        return []

    def alert(kind: AlertKind, of: str = "", **said: object) -> ServiceAlert:
        return ServiceAlert(kind, entry.meeting_id, entry.start_at, of, said)

    due = entry.start_at - policy.initial.device
    there = seen.older_notebook or any(
        one.phase is EditionPhase.PRIMARY and one.state.settled for one in seen.editions
    )
    late = now >= due - LEAD
    missing = (
        []
        # None is sent on a weekend, so a Meeting on one misses nothing.
        if there or not seen.wanted or not late or is_weekend(entry.start_at)
        else [alert(AlertKind.MISSING_NOTEBOOK, due_at=due.isoformat())]
    )
    jobs = [job for job in seen.jobs if job.start_at == entry.start_at]
    # A service that died took no job back: what it had planned is missed all the same.
    planned = any(job.state not in (JobState.CANCELLED, JobState.SUPERSEDED) for job in jobs)
    missed = []
    if seen.prepared and (seen.enrolled or planned):
        missed = _missed(jobs, policy, entry.start_at, now, alert, seen.late_is_refused)
    if entry.start_at <= now:
        # Nothing can be done any more, but a watchdog that was down has to say it all the same.
        return [*(missing if seen.enrolled else []), *missed]
    if not seen.enrolled:
        held = alert(AlertKind.ENROLLMENT_HELD, owner="older_step" if seen.older_step else None)
        return [held, *missed, *([] if seen.older_step else [alert(AlertKind.NO_OWNER)])]
    found = []
    if seen.lapsed:
        found.append(alert(AlertKind.ENROLLMENT_HELD, owner="this_step"))
    latest = release_at(entry.start_at, policy.initial)
    begun = now >= policy.opens(Phase.INITIAL, entry.start_at, latest)
    if seen.prepared and begun and not any(job.phase is Phase.INITIAL for job in jobs):
        found.append(alert(AlertKind.NO_JOB))
    found += [
        alert(AlertKind.JOB_HELD, f"{job.job_id}:{job.attempt}:{job.reason}",
              phase=job.phase.value, reason=job.reason)
        for job in jobs
        if job.state is JobState.HELD
    ]  # fmt: skip
    for job in jobs if seen.wakes else ():
        if job.state not in (JobState.PLANNED, JobState.OFFERED):
            continue
        # Each attempt and each release begins a silence of its own.
        released = sum(event.reason.startswith(RELEASED) for event in job.events)
        key, phase = f"{job.job_id}:{job.attempt}:{released}", job.phase.value
        if job.wakes >= _WAKES:
            found.append(alert(AlertKind.WAKE_UNANSWERED, key, phase=phase))
        unsent = _unsent(job)
        if len(unsent) >= _WAKES:
            found.append(alert(AlertKind.WAKE_NOT_SENT, key, phase=phase, reason=unsent[-1]))
    done = {job.phase for job in jobs if job.state.done}
    if Phase.INITIAL in done and Phase.REFRESH not in done and not seen.basis:
        found.append(alert(AlertKind.NO_BASIS))
    if seen.head_version and seen.receipt is None:
        found.append(alert(AlertKind.FOREIGN_WRITER, str(seen.head_version)))
    # A receipt says which register the prep was made for. What came after it is owed.
    if (
        seen.receipt is not None
        and seen.register_version is not None
        and seen.register_version != seen.receipt.committed_register_version
    ):
        version = seen.receipt.committed_version
        found.append(alert(AlertKind.REFRESH_DUE, str(version), prep_version=version))
    for edition in seen.editions:
        if edition.state is EditionState.UNCERTAIN:
            found.append(
                alert(AlertKind.DELIVERY_UNCERTAIN, edition.edition_id, phase=edition.phase.value)
            )
        if edition.remote_twins:
            # Told once for each time that a look found more of them.
            at = edition.remote_twins_at
            found.append(
                alert(
                    AlertKind.DUPLICATE_NOTEBOOK,
                    f"{edition.edition_id}:{'' if at is None else at.isoformat()}",
                    phase=edition.phase.value,
                    others=edition.remote_twins,
                )
            )
    return found + missing + missed


def _unsent(job: PrepJob) -> list[str]:
    """Why the wakes since the last claim or release did not go out."""
    words: list[str] = []
    for event in job.events:
        if event.state is JobState.CLAIMED or event.reason.startswith(RELEASED):
            words = []
        elif event.reason.startswith(WAKE_NOT_SENT):
            words.append(event.reason.removeprefix(WAKE_NOT_SENT))
    return words


def _missed(
    jobs: Sequence[PrepJob],
    policy: PrepDispatchPolicy,
    start_at: datetime,
    now: datetime,
    alert: Callable[..., ServiceAlert],
    late_is_refused: bool = False,
) -> list[ServiceAlert]:
    """One for each phase that is not done at its deadline, whatever the reason: no job, no
    research, a refusal or a hold. No notebook makes up for it. It is told before the deadline
    when nobody has begun and nobody will any more."""
    found = []
    kinds = {Phase.INITIAL: AlertKind.INITIAL_MISSED, Phase.REFRESH: AlertKind.REFRESH_MISSED}
    for phase, kind in kinds.items():
        due = start_at - policy.budget(phase).native
        mine = [job for job in jobs if job.phase is phase]
        job = mine[-1] if mine else None
        waits = job is not None and job.state in (JobState.PLANNED, JobState.OFFERED)
        lost = late_is_refused and waits and job is not None and too_late(job, policy, now)
        if (now >= due or lost) and not any(job.state.done for job in mine):
            said = (None, None, None) if job is None else (job.job_id, job.state.value, job.reason)
            found.append(
                alert(kind, phase=phase.value, due_at=due.isoformat(),
                      job_id=said[0], state=said[1], reason=said[2])
            )  # fmt: skip
    return found


def judge_service(seen: ServiceSeen, now: datetime) -> list[ServiceAlert]:
    found = []
    for part, at in sorted(seen.beats.items()):
        if at is None or now - at > seen.pauses.get(part, seen.longest_pause):
            last = None if at is None else at.isoformat()
            # One pause is one fact; the next pause of the same part is another.
            found.append(
                ServiceAlert(AlertKind.NOT_STARTED, of=f"{part}:{last}",
                             said={"part": part, "last_turn_at": last})
            )  # fmt: skip
    if seen.volume_fault is not None:
        day = now.date().isoformat()
        found.append(
            ServiceAlert(AlertKind.VOLUME_MISSING, of=f"{day}:{seen.volume_fault}",
                         said={"reason": seen.volume_fault})
        )  # fmt: skip
    return found


class AlertStore(Protocol):
    def raise_alert(self, alert: ServiceAlert, now: datetime) -> bool:
        """`True`: it is new."""
        ...

    def withdraw_stale(self, now: datetime) -> int: ...


@dataclass
class Watchdog:
    #: Read anew in every turn. It raises when it cannot be read: no answer is not "all well".
    look: Callable[[datetime], tuple[ServiceSeen, Iterable[WatchedMeeting]]]
    alerts: AlertStore
    notices: Sequence[NotebookNotices]
    policy: PrepDispatchPolicy
    clock: Callable[[], datetime]
    beat: Callable[[], None] = field(default=lambda: None)

    def run(self) -> tuple[Mapping[str, int], int]:
        """How many alerts of each kind are new, and how many still wait to be told."""
        now = self.clock()
        service, meetings = self.look(now)
        found = judge_service(service, now)
        for seen in meetings:
            found += judge(seen, self.policy, now)
        new: dict[str, int] = {}
        for alert in found:
            if self.alerts.raise_alert(alert, now):
                new[alert.kind.value] = new.get(alert.kind.value, 0) + 1
        self.alerts.withdraw_stale(now)
        waiting = sum(one.run().left.waiting for one in self.notices)
        self.beat()
        return new, waiting

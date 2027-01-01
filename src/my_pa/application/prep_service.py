"""MPI-DDEP 07: the prep worker, from a claim to a hand-over, over any number of processes.

`run_once` moves one worker's open piece of work as far as it can go now, and returns. It is a
step of the `cycles` plane. A wake is only a reason to call it: it takes no payload, so one that
comes twice, late or not at all changes nothing. What is to be done stands in the ledgers.

1. **Claim.** The token is stored first. After a lost answer or a crash the same token finds the
   same claim (`PrepDispatch.claim_next`).
2. **Request.** What the roster says of the Meeting is stored with its digest. The controller
   then says what is to be researched. A request for another job, attempt, phase or roster is
   refused. It is frozen here, and the assignment is made from it and the ledgers.
3. **Research.** Researchers and the reader work elsewhere. This waits, and keeps the claim.
   The reader judges the texts, then the finished brief as a whole (`to_read`).
4. **Hand-over**, once, by `PrepHandover`, when the reader has finished with the very bytes that
   the researcher handed in.

A Meeting that moved or was cancelled, a lease that is over, or a claim of another worker ends
the work before anything is written. A process that finds a hand-over begun by one that is gone
never makes it a second time: the dispatcher settles what was sent, and if nothing was, the claim
is handed back and a new attempt has to be assigned.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Final, Protocol

from my_pa.application.brief_reading import ToRead
from my_pa.application.joint_research import Plan, PlanError
from my_pa.application.prep_handoff import Assignment
from my_pa.application.prep_handover import PrepHandover
from my_pa.application.prep_worker import ClaimKeeper, Dispatcher
from my_pa.application.research_codec import read_return
from my_pa.domain.meeting.prep_dispatch import JobState, PrepJob
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage

__all__ = [
    "REQUEST",
    "PrepWorker",
    "ResearchQueue",
    "WorkerRuns",
    "assignment_sha256",
    "research_of",
]

REQUEST: Final = "prep-research-request-v1"
_ID_LENGTH: Final = 100


class WorkerRuns(Protocol):
    def open_run(self, worker: str) -> WorkerRun | None: ...

    def of_job(self, job_id: str) -> Sequence[WorkerRun]:
        """One for each attempt, the first one first."""
        ...

    def begin(self, run: WorkerRun) -> bool:
        """`False`: this worker has an open run already."""
        ...

    def store(self, run: WorkerRun, expected_row_version: int) -> bool: ...


class ResearchQueue(Protocol):
    def request(self, job_id: str, attempt: int) -> bytes | None:
        """What the controller stored for this attempt: a `prep-research-request-v1`."""
        ...

    def finished(self, request_id: str, job_id: str, attempt: int) -> bytes | None:
        """The researcher's return, once the reader has finished with these very bytes."""
        ...

    def handed_in(self, job_id: str, attempt: int) -> bytes | None:
        """The same bytes before that, for `PrepWorker.to_read` alone."""
        ...


class Jobs(Protocol):
    def get(self, job_id: str) -> PrepJob | None: ...


class Meetings(Protocol):
    def occurrence(self, meeting_id: str) -> RosterEntry | None: ...


def assignment_sha256(asked: Assignment) -> str:
    said = json.dumps(asdict(asked), sort_keys=True, default=str)
    return hashlib.sha256(said.encode()).hexdigest()


@dataclass
class PrepWorker:
    name: str
    dispatch: Dispatcher
    jobs: Jobs
    meetings: Meetings
    handover: PrepHandover
    runs: WorkerRuns
    queue: ResearchQueue
    clock: Callable[[], datetime]
    monotonic: Callable[[], float]
    token: Callable[[], str]
    #: Only of this process. Another one takes the claim up again with the stored token.
    _keepers: dict[str, ClaimKeeper] = field(default_factory=dict, init=False, repr=False)

    def run_once(self) -> str:
        """A closed word for the log: what this turn came to."""
        now = self.clock()
        run = self.runs.open_run(self.name)
        if run is None:
            run = WorkerRun("pwr_" + secrets.token_hex(16), self.name, self.token(), now, now)
            if not self.runs.begin(run):
                return "taken_by_its_double"
        elif run.stage is WorkerStage.HANDING_OVER:
            return self._settle(run)
        if run.stage is WorkerStage.CLAIMING:
            claimed = self._claim(run)
            if isinstance(claimed, str):
                return claimed
            run = claimed
        job, keeper = self._mine(run)
        if job is None or not keeper.go_on():
            return self._end(run, f"stopped:{keeper.stopped or 'ledger_not_heard'}", keeper)
        if run.stage is WorkerStage.WANTING_REQUEST:
            asked = self._ask(run, job, keeper)
            if isinstance(asked, str):
                return asked
            run = asked
        return self._hand_over(run, job, keeper)

    def to_read(self) -> ToRead | None:
        """The finished brief of this worker's open attempt, for the independent reader, who
        then judges it, and says after that that it has finished. Nothing is written here."""
        run = self.runs.open_run(self.name)
        if run is None or run.stage is not WorkerStage.RESEARCHING:
            return None
        assert run.job_id is not None and run.request is not None  # noqa: S101 - the table says so
        job = self.jobs.get(run.job_id)
        if job is None or (job.claim_token, job.attempt) != (run.claim_token, run.attempt):
            return None
        returned = self.queue.handed_in(job.job_id, job.attempt)
        if returned is None:
            return None
        plan, descriptors = _request_of(run.request.encode(), job, run)
        asked = self.handover.assign(job, plan, descriptors)
        return self.handover.to_read(job, asked, read_return(returned, plan))

    def give_up(self, outcome: str) -> None:
        """Nothing can be made of its research, or it is not asked for once more. The run ends
        now, so that the next Meeting does not wait until the claim has run out."""
        run = self.runs.open_run(self.name)
        if run is not None and run.stage in (
            WorkerStage.WANTING_REQUEST, WorkerStage.RESEARCHING
        ):  # fmt: skip
            _, keeper = self._mine(run)
            self._end(run, outcome, keeper)

    # ---- the stages --------------------------------------------------------------------

    def _claim(self, run: WorkerRun) -> WorkerRun | str:
        got = ClaimKeeper.claim(self.dispatch, run.claim_token, monotonic=self.monotonic)
        if got is None:
            # An answer: nothing was claimed with this token, so the next one can be new.
            self._move(run, WorkerStage.CLAIMING, claim_token=self.token())
            return "nothing_offered"
        keeper, job = got
        entry = self.meetings.occurrence(job.meeting_id)
        if entry is None:
            keeper.leave("meeting_not_read")
            self._move(run, WorkerStage.CLAIMING, claim_token=self.token())
            return "meeting_not_read"
        roster = _roster_receipt(job, entry)
        moved = self._move(
            run,
            WorkerStage.WANTING_REQUEST,
            job_id=job.job_id,
            attempt=job.attempt,
            meeting_id=job.meeting_id,
            roster=roster,
            roster_sha256=hashlib.sha256(roster.encode()).hexdigest(),
        )
        if moved is None:
            return "taken_by_its_double"
        self._keepers[run.run_id] = keeper
        return moved

    def _ask(self, run: WorkerRun, job: PrepJob, keeper: ClaimKeeper) -> WorkerRun | str:
        said = self.queue.request(job.job_id, job.attempt)
        if said is None:
            return "waits_for_the_request"
        try:
            plan, descriptors = _request_of(said, job, run)
            asked = self.handover.assign(job, plan, descriptors)
        except PlanError as error:
            return self._end(run, "request_refused", keeper, *error.reasons)
        except (KeyError, TypeError, ValueError, AttributeError):
            return self._end(run, "request_refused", keeper, "malformed")
        moved = self._move(
            run,
            WorkerStage.RESEARCHING,
            request=said.decode(),
            assignment_sha256=assignment_sha256(asked),
        )
        return "taken_by_its_double" if moved is None else moved

    def _hand_over(self, run: WorkerRun, job: PrepJob, keeper: ClaimKeeper) -> str:
        assert run.request is not None  # noqa: S101 - the table says so
        plan, descriptors = _request_of(run.request.encode(), job, run)
        returned = self.queue.finished(plan.request["request_id"], job.job_id, job.attempt)
        if returned is None:
            return "waits_for_the_research"
        asked = self.handover.assign(job, plan, descriptors)
        if assignment_sha256(asked) != run.assignment_sha256:
            return self._end(run, "assignment_changed", keeper)
        try:
            research = read_return(returned, plan)
        except (KeyError, TypeError, ValueError, AttributeError):
            return self._end(run, "return_not_readable", keeper)
        sha = hashlib.sha256(returned).hexdigest()
        begun = self._move(run, WorkerStage.HANDING_OVER, return_sha256=sha)
        if begun is None:
            return "taken_by_its_double"
        result = self.handover.hand_over(keeper, job, asked, research)
        if result.outcome == "unanswered" or result.outcome == "uncertain":
            return "hand_over_not_settled"
        return self._end(begun, result.outcome, keeper, *result.reasons)

    def _settle(self, run: WorkerRun) -> str:
        """Begun by a process that did not come back to say how it ended."""
        assert run.job_id is not None  # noqa: S101 - the table says so
        job = self.jobs.get(run.job_id)
        if job is None or job.attempt != run.attempt:
            return self._end(run, "interrupted", None, "another_attempt_has_begun")
        if job.commit_open or job.state in (JobState.COMMITTING, JobState.UNCERTAIN):
            return "hand_over_not_settled"
        if job.state is JobState.CLAIMED and job.claim_token == run.claim_token:
            self.dispatch.give_up(run.job_id, run.claim_token)
            return self._end(run, "interrupted", None, "nothing_was_sent")
        return self._end(run, f"settled:{job.state.value}", None, job.reason)

    # ---- the rows ----------------------------------------------------------------------

    def _mine(self, run: WorkerRun) -> tuple[PrepJob | None, ClaimKeeper]:
        assert run.job_id is not None  # noqa: S101 - the table says so
        keeper = self._keepers.get(run.run_id)
        if keeper is None:
            keeper = ClaimKeeper.resume(
                self.dispatch, run.job_id, run.claim_token, monotonic=self.monotonic
            )
            self._keepers[run.run_id] = keeper
        job = self.jobs.get(run.job_id)
        live = (
            job is not None
            and job.state is JobState.CLAIMED
            and (job.claim_token, job.attempt) == (run.claim_token, run.attempt)
        )
        if not live:
            keeper.leave("claim_gone")
        return (job if live else None), keeper

    def _move(self, run: WorkerRun, stage: WorkerStage, **changes: object) -> WorkerRun | None:
        moved = run.moved(stage, self.clock(), **changes)
        return moved if self.runs.store(moved, run.row_version) else None

    def _end(self, run: WorkerRun, outcome: str, keeper: ClaimKeeper | None, *why: str) -> str:
        if keeper is not None:
            keeper.leave(outcome)
        self._keepers.pop(run.run_id, None)
        self._move(run, WorkerStage.ENDED, outcome=outcome, reasons=tuple(map(_told, why)))
        return outcome


def _told(why: str) -> str:
    """A reason can name an id that a client chose, and that may be a sentence of a source. Such a
    one is told by its digest, because a reason stays longer than a source's words may."""
    return ":".join(
        part if len(part) <= _ID_LENGTH and not re.search(r"\s", part)
        else f"text-{hashlib.sha256(part.encode('utf-8', 'replace')).hexdigest()[:12]}"
        for part in why.split(":")
    )  # fmt: skip


def _roster_receipt(job: PrepJob, entry: RosterEntry) -> str:
    return json.dumps(
        {"schema": "prep-roster-receipt-v1", "job_id": job.job_id, "attempt": job.attempt,
         "entry": asdict(entry)},
        sort_keys=True, ensure_ascii=False, default=str,
    )  # fmt: skip


def research_of(run: WorkerRun) -> Plan | None:
    """What an open run has frozen and waits for, for those who research it. `None`: nothing."""
    if run.stage is not WorkerStage.RESEARCHING or run.request is None:
        return None
    return Plan.freeze(json.loads(run.request)["request"])


def _request_of(
    said: bytes, job: PrepJob, run: WorkerRun
) -> tuple[Plan, Mapping[tuple[str, str], str]]:
    record = json.loads(said)
    if record["schema"] != REQUEST:
        raise PlanError(["not_a_request"])
    plan = Plan.freeze(record["request"])
    binding: Mapping[str, Any] = plan.request["binding"]
    wanted = {
        "job_id": job.job_id,
        "occurrence_id": job.meeting_id,
        "phase": job.phase.value,
    }
    wrong = [f"request_of_another_{name}" for name, one in wanted.items() if binding[name] != one]
    if record["attempt"] != job.attempt:
        wrong.append("request_of_another_attempt")
    if binding["roster_receipt"]["sha256"] != run.roster_sha256:
        wrong.append("request_of_another_roster")
    if wrong:
        raise PlanError(wrong)
    return plan, {(lane, scope): text for lane, scope, text in record["descriptors"]}

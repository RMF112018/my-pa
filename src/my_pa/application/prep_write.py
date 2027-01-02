"""MPI-DDEP 07: the one write of the dispatcher into the native preps of My PA.

Between the last look and the write anything may change. So the write looks for itself, in the
transaction that also stores the prep, and in this order:

1. every table that the project's register is made of is held (`hold_register`): what others
   have begun is waited for, and nobody begins anything new until this ends;
2. the job is locked: still this claim and attempt, sending exactly this brief, its lease not over
   by the database's own clock;
3. the order is read as it was laid, and it is this attempt's and this brief's;
4. the Meeting is locked, as **every** writer of a prep does first (`meetings.update`,
   `prep.run.submit`): the version that the research was made for, still planned, not begun;
5. the head is the expected one, also when that is none at all;
6. the register is read again: the same register, the same version, for this Meeting's project;
7. the independent reader's judgement of exactly this finished brief is there, still counts, and
   the reader said nothing after it (`brief_reading`); and each judgement of a text that the
   brief rests on still counts too;
8. the owner's approval of research about real Meetings stands in this moment (`real_research`);
9. the brief is stored by My PA's own `prep.run.submit` step, with its history, its events and
   its idempotency, and the receipt beside it. With a first prep, what its refresh is compared
   with is stored too: there is no moment at which one is there without the other.

Whatever fails there refuses the write, and then certainly nothing was stored: not a prep, not
a run, not a receipt. Only an error of the commit itself leaves it uncertain; the dispatcher
settles that by reading. Nothing is tried again here. A refused write needs a new assignment.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Final, Protocol

from my_pa.application.brief_reading import fault_of
from my_pa.application.meeting_prep import PrepRuns
from my_pa.application.prep_dispatch import SubmitUncertainError
from my_pa.application.real_research import INVENTED, MEETING_PIPELINE, Gate
from my_pa.contracts.ports import UnitOfWork
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.prep import PrepPlatform, PrepRunRequest
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob
from my_pa.domain.meeting.prep_sources import (
    NativePrepVersion,
    OpenItemsError,
    SubmitRefusedError,
)
from my_pa.domain.meeting.prep_write import PrepWriteOrder, PrepWriteReceipt
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of

__all__ = ["PrepWriter", "prep_writer", "store_prep"]

#: Longer than any write of the register takes; shorter than anybody waits for a page.
_WAIT_MS: Final = 10_000


class PrepHistory(Protocol):
    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]: ...


class PrepWriter:
    """`NativePrep` of the product, and the desk on which a brief is laid for it."""

    def __init__(
        self,
        units: Callable[[], UnitOfWork],
        principal_id: str,
        preps: PrepHistory,
        store: Callable[[UnitOfWork, PrepJob, int], PrepWriteReceipt],
    ) -> None:
        self._units = units
        self._principal = principal_id
        self._preps = preps
        self._store = store

    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        return self._preps.history(meeting_id)

    def lay(self, order: PrepWriteOrder) -> None:
        with self._units() as unit:
            if not unit.prep_writes.lay(self._principal, order):
                raise SubmitRefusedError("another_order_for_this_attempt")

    def submit(self, meeting_id: str, digest: str) -> None:
        """Without a job there is nothing to check a write against."""
        raise SubmitRefusedError("no_job")

    def submit_job(self, job: PrepJob, expected_head: int) -> None:
        at_its_end = False
        try:
            with self._units() as unit:
                self._store(unit, job, expected_head)
                at_its_end = True
        except SubmitRefusedError:
            raise
        except Exception as error:
            if at_its_end:
                raise SubmitUncertainError from None
            # The driver's message can quote a row; only the kind of the error leaves.
            raise SubmitRefusedError(f"write_failed_{type(error).__name__}") from None


def prep_writer(
    units: Callable[[], UnitOfWork],
    principal_id: str,
    preps: PrepHistory,
    *,
    wait_ms: int = _WAIT_MS,
    gate: Gate = INVENTED,
) -> PrepWriter:
    """For the one durable Principal that this process serves."""

    def reading(unit: UnitOfWork, order: PrepWriteOrder) -> bytes | None:
        return unit.prep_writes.reading(principal_id, order.request_id, order.reading_sha256)

    def judged(unit: UnitOfWork, order: PrepWriteOrder) -> bool:
        return unit.prep_writes.judged(principal_id, order.request_id, order.judgements)

    def store(unit: UnitOfWork, job: PrepJob, expected_head: int) -> PrepWriteReceipt:
        return store_prep(
            unit, job, expected_head, principal_id=principal_id, wait_ms=wait_ms,
            reading=reading, judged=judged, gate=gate,
        )  # fmt: skip

    return PrepWriter(units, principal_id, preps, store)


def store_prep(
    unit: UnitOfWork,
    job: PrepJob,
    expected_head: int,
    *,
    principal_id: str,
    wait_ms: int,
    reading: Callable[[UnitOfWork, PrepWriteOrder], bytes | None],
    judged: Callable[[UnitOfWork, PrepWriteOrder], bool],
    gate: Gate = INVENTED,
) -> PrepWriteReceipt:
    """The write itself, in the transaction of `unit` (module docstring)."""
    rows = unit.prep_writes
    runs = PrepRuns()
    rows.hold_register(wait_ms)
    stored = rows.lock_job(principal_id, job.job_id)
    now = rows.now()
    if (
        stored is None
        or stored.state is not JobState.COMMITTING
        or stored.claim_token is None
        or (stored.claim_token, stored.attempt) != (job.claim_token, job.attempt)
        or stored.meeting_id != job.meeting_id
    ):
        raise SubmitRefusedError("not_this_claim")
    if stored.lease_until is None or stored.lease_until <= now:
        raise SubmitRefusedError("lease_over")
    done = rows.receipt(principal_id, job.job_id, job.attempt)
    if done is not None:
        return done
    order = rows.order(principal_id, job.job_id, job.attempt)
    if (
        order is None
        or order.meeting_id != stored.meeting_id
        or order.body_sha256 != stored.submitted_digest
    ):
        raise SubmitRefusedError("no_order_for_this_brief")
    meeting = unit.meetings.lock_meeting_for_update(principal_id, order.meeting_id)
    if meeting is None or meeting.status is not MeetingStatus.SCHEDULED:
        raise SubmitRefusedError("meeting_not_planned")
    if meeting.version != order.meeting_version or meeting.start_at != stored.start_at:
        raise SubmitRefusedError("meeting_changed")
    if meeting.start_at <= now:
        raise SubmitRefusedError("meeting_begun")
    head = unit.meetings.read_prep_head(principal_id, order.meeting_id)
    if (0 if head is None else head.version_number) != expected_head:
        raise SubmitRefusedError("head_advanced")
    try:
        register = rows.register(principal_id, order.meeting_id, order.project_id)
    except OpenItemsError as error:
        raise SubmitRefusedError(error.reason) from None
    if (register.source_id, register.version) != (order.register_id, order.register_version):
        raise SubmitRefusedError("register_changed")
    if fault := fault_of(order, reading(unit, order)):
        raise SubmitRefusedError(fault)
    if not order.judgements or not judged(unit, order):
        raise SubmitRefusedError("text_no_longer_judged")
    if why := gate.fault(gate.mark, MEETING_PIPELINE):
        raise SubmitRefusedError(why)
    said = runs.submit(
        unit,
        principal_id,
        PrepRunRequest(order.meeting_id, None, None, order.items, order.body.decode()),
        prep_platform=PrepPlatform.LOCAL.value,
        writer_ref=client_ref_of(derive_creator(CreatorKind.LOCAL_PRINCIPAL, principal_id)),
        now=now,
        expected_known=order.expected_known,
    )
    made = unit.meetings.read_prep_head(principal_id, order.meeting_id)
    run = said["run"]
    if (
        said["outcome"] != "created"
        or not isinstance(run, dict)
        or made is None
        or made.version_number != expected_head + 1
        or run["prep_version_id"] != made.prep_version_id
    ):
        # The same content is an older prep of this Meeting, or the text equals the head.
        raise SubmitRefusedError("not_a_new_version")
    receipt = PrepWriteReceipt(
        job_id=job.job_id,
        attempt=job.attempt,
        meeting_id=order.meeting_id,
        expected_head=expected_head,
        committed_version=made.version_number,
        prep_version_id=made.prep_version_id,
        prep_run_id=str(run["run_id"]),
        body_sha256=order.body_sha256,
        stored_sha256=made.content_sha256,
        register_id=register.source_id,
        expected_register_version=order.register_version,
        committed_register_version=register.version,
        committed_at=now,
    )
    rows.insert_receipt(principal_id, receipt)
    if job.phase is Phase.INITIAL and order.basis is None:
        raise SubmitRefusedError("no_basis_for_the_refresh")
    if order.basis is not None:
        rows.keep_basis(principal_id, order.meeting_id, order.basis)
    return receipt

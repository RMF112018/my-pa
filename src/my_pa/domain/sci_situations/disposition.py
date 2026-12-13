"""The SCI disposition state machine (ADR-025 decisions 3-5, SCI-R021/R022).

A disposition is product-owned reviewed intent on one revision. It is never
external approval: nothing here writes a Task, Commitment, Constraint,
`decisions` row, schedule, scenario or source, and `adopt_issue` only records an
existing `sit_` Issue the person created through the human channel. The
authority class and decision channel are the Knowledge review pair the server
derives (`derive_knowledge_review_authority`); they are carried, never parsed
from a request, and a derived pass has no channel to carry.

A review case reviews exactly one revision. `decide_disposition` checks, in order:

1. **Idempotency** (decision 5): same key and digest replays, a different
   digest conflicts. The digest covers the request but not `sequence`, which
   the server assigns, so a retry after its own commit still replays.
2. **Case binding:** the request names the case and the case's root.
3. **Sequence** (`UNIQUE (review_case_id, sequence)` as pure validation): the
   case's ledger is `1..n`; a request for a taken sequence lost a race
   (`sequence_taken`, re-read); a request past `n + 1` is a gap (refused).
4. **Expected revision:** `expected_revision_no` must equal the root's head,
   else `stale_expected_revision`; a case on an older revision than the head is
   `revision_superseded`. A prior review is never carried onto a newer revision.
5. **Fence and liveness:** a withheld input refuses without detail; a head that
   is not live (invalidated, withdrawn, restricted, merged) refuses; a stale
   fence conflicts. An `outcome_label` is the one exception: it may label a
   head whose fence has gone stale or which was invalidated or withdrawn,
   because outcomes are observed after the fact, but never a restricted or
   merged head.

`effective_review` is the read side: the latest `review` disposition counts
only while its case's revision is the live head and its fence is current.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
)
from my_pa.domain.sci_situations.fence import FenceVerdict
from my_pa.domain.sci_situations.idempotency import (
    DISPOSITION_SCOPE,
    IdempotencyReceipt,
    IdempotencyStatus,
    check_idempotency,
    idempotency_key,
    sci_request_digest,
)
from my_pa.domain.sci_situations.outcome import Conflict, Refused, Replayed
from my_pa.domain.sci_situations.records import (
    DispositionRecord,
    OutcomeLabel,
    RevisionRecord,
    situation_root_id,
    typed_id,
)
from my_pa.domain.sci_situations.revision import (
    RevisionCurrency,
    checked_ledger,
    revision_currency,
)
from my_pa.domain.sci_situations.vocabulary import (
    TERMINAL_ACTIONS,
    ConflictReason,
    Disposition,
    DispositionKind,
    FenceStatus,
    InvalidSciValueError,
    RefusalReason,
    bounded_text,
    opaque_token,
    positive_int,
    require_member,
)

__all__ = [
    "ALLOWED_DISPOSITIONS",
    "DispositionRequest",
    "Recorded",
    "ReviewCase",
    "decide_disposition",
    "effective_review",
    "next_sequence",
]

#: Which dispositions each kind admits.
ALLOWED_DISPOSITIONS: Final[dict[DispositionKind, frozenset[Disposition]]] = {
    DispositionKind.REVIEW: frozenset(
        {
            Disposition.ACCEPT_AS_ADVISORY,
            Disposition.REJECT,
            Disposition.DEFER,
            Disposition.CONTEST,
            Disposition.NEEDS_EVIDENCE,
        }
    ),
    DispositionKind.DECISION_STATEMENT: frozenset({Disposition.RECORDED}),
    DispositionKind.ACTION_STATEMENT: frozenset({Disposition.RECORDED}),
    DispositionKind.OUTCOME_LABEL: frozenset({Disposition.LABELLED}),
    DispositionKind.ADOPT_ISSUE: frozenset({Disposition.ADOPTED}),
    DispositionKind.MERGE: frozenset({Disposition.APPROVED, Disposition.REJECT}),
    DispositionKind.SPLIT: frozenset({Disposition.APPROVED, Disposition.REJECT}),
}
_STATEMENT_KINDS: Final = frozenset(
    {DispositionKind.DECISION_STATEMENT, DispositionKind.ACTION_STATEMENT}
)


@dataclass(frozen=True, slots=True)
class ReviewCase:
    """A review case: one revision of one root under review."""

    review_case_id: str
    situation_root_id: str
    revision_no: int

    def __post_init__(self) -> None:
        typed_id(self.review_case_id, IdKind.REVIEW_CASE, "review_case_id")
        situation_root_id(self.situation_root_id)
        positive_int(self.revision_no, "revision_no")


@dataclass(frozen=True, slots=True)
class DispositionRequest:
    """A request to record one disposition. `sequence` is server-assigned."""

    principal_id: str
    review_case_id: str
    situation_root_id: str
    expected_revision_no: int
    sequence: int
    kind: DispositionKind
    disposition: Disposition
    authority_class: KnowledgeReviewAuthorityClass
    decision_channel: KnowledgeDecisionChannel
    idempotency_key: str
    reason: str | None = None
    related_root_id: str | None = None
    adopted_situation_id: str | None = None
    label: OutcomeLabel | None = None

    def __post_init__(self) -> None:
        opaque_token(self.principal_id, "principal_id")
        typed_id(self.review_case_id, IdKind.REVIEW_CASE, "review_case_id")
        situation_root_id(self.situation_root_id)
        positive_int(self.expected_revision_no, "expected_revision_no")
        positive_int(self.sequence, "sequence")
        require_member(DispositionKind, self.kind, "kind")
        require_member(Disposition, self.disposition, "disposition")
        require_member(KnowledgeReviewAuthorityClass, self.authority_class, "authority_class")
        require_member(KnowledgeDecisionChannel, self.decision_channel, "decision_channel")
        idempotency_key(self.idempotency_key)
        if self.disposition not in ALLOWED_DISPOSITIONS[self.kind]:
            raise InvalidSciValueError("this disposition does not belong to this kind")
        if self.reason is not None:
            bounded_text(self.reason, "reason")
        if self.kind in _STATEMENT_KINDS and self.reason is None:
            raise InvalidSciValueError("a statement disposition carries its statement as reason")
        if (self.kind is DispositionKind.MERGE) != (self.related_root_id is not None):
            raise InvalidSciValueError("a merge, and only a merge, names the surviving root")
        if self.related_root_id is not None:
            situation_root_id(self.related_root_id)
            if self.related_root_id == self.situation_root_id:
                raise InvalidSciValueError("a root never merges into itself")
        if (self.kind is DispositionKind.ADOPT_ISSUE) != (self.adopted_situation_id is not None):
            raise InvalidSciValueError("adopt_issue, and only it, names an existing Issue")
        if self.adopted_situation_id is not None:
            typed_id(self.adopted_situation_id, IdKind.SITUATION, "adopted_situation_id")
        if (self.kind is DispositionKind.OUTCOME_LABEL) != (type(self.label) is OutcomeLabel):
            raise InvalidSciValueError("an outcome_label, and only it, carries an OutcomeLabel")

    def document(self) -> dict[str, object]:
        """The request document the digest covers: not the key, not `sequence`."""
        return {
            "review_case_id": self.review_case_id,
            "situation_root_id": self.situation_root_id,
            "expected_revision_no": self.expected_revision_no,
            "kind": self.kind.value,
            "disposition": self.disposition.value,
            "reason": self.reason,
            "related_root_id": self.related_root_id,
            "adopted_situation_id": self.adopted_situation_id,
            "label": None if self.label is None else self.label.document(),
            "authority_class": self.authority_class.value,
            "decision_channel": self.decision_channel.value,
        }

    def request_digest(self) -> str:
        return sci_request_digest(DISPOSITION_SCOPE, self.principal_id, self.document())


@dataclass(frozen=True, slots=True)
class Recorded:
    record: DispositionRecord


def _checked_case_ledger(
    case: ReviewCase, dispositions: Iterable[DispositionRecord]
) -> tuple[DispositionRecord, ...]:
    ledger = tuple(dispositions)
    for index, record in enumerate(ledger, start=1):
        if type(record) is not DispositionRecord or record.review_case_id != case.review_case_id:
            raise InvalidSciValueError("a case ledger holds one case's DispositionRecords")
        if record.sequence != index:
            raise InvalidSciValueError("a case ledger is the gap-free sequence 1..n in order")
        if (record.situation_root_id, record.revision_no) != (
            case.situation_root_id,
            case.revision_no,
        ):
            raise InvalidSciValueError("a case ledger reviews the case's revision only")
    return ledger


def next_sequence(case: ReviewCase, dispositions: Iterable[DispositionRecord]) -> int:
    """The sequence the server assigns to the next disposition on this case."""
    return len(_checked_case_ledger(case, dispositions)) + 1


def decide_disposition(
    case: ReviewCase,
    revisions: Iterable[RevisionRecord],
    head_verdict: FenceVerdict,
    dispositions: Iterable[DispositionRecord],
    receipts: Iterable[IdempotencyReceipt],
    request: DispositionRequest,
) -> Recorded | Replayed | Conflict | Refused:
    """Decide one disposition against the root ledger, the head's fence and the case."""
    if type(case) is not ReviewCase or type(request) is not DispositionRequest:
        raise InvalidSciValueError("decide_disposition needs a ReviewCase and a DispositionRequest")
    if type(head_verdict) is not FenceVerdict:
        raise InvalidSciValueError("decide_disposition needs the head's FenceVerdict")
    root = checked_ledger(revisions, case.situation_root_id)
    ledger = _checked_case_ledger(case, dispositions)
    digest = request.request_digest()
    check = check_idempotency(
        receipts,
        principal_id=request.principal_id,
        capability=DISPOSITION_SCOPE,
        key=request.idempotency_key,
        digest=digest,
    )
    if check.status is IdempotencyStatus.REPLAY and check.receipt is not None:
        return Replayed(check.receipt)
    if check.status is IdempotencyStatus.CONFLICT:
        return Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
    if (request.review_case_id, request.situation_root_id) != (
        case.review_case_id,
        case.situation_root_id,
    ):
        return Refused(RefusalReason.CASE_MISMATCH)
    if request.sequence <= len(ledger):
        return Conflict(ConflictReason.SEQUENCE_TAKEN)
    if request.sequence != len(ledger) + 1:
        return Refused(RefusalReason.SEQUENCE_GAP)
    if not root:
        return Refused(RefusalReason.REVISION_NOT_DISPOSABLE)
    head = root[-1]
    if request.expected_revision_no != head.revision_no:
        return Conflict(ConflictReason.STALE_EXPECTED_REVISION)
    if case.revision_no != head.revision_no:
        return Conflict(ConflictReason.REVISION_SUPERSEDED)
    if head_verdict.status is FenceStatus.WITHHELD:
        return Refused(RefusalReason.INPUT_WITHHELD)
    if request.kind is DispositionKind.OUTCOME_LABEL:
        if head.action in TERMINAL_ACTIONS:
            return Refused(RefusalReason.REVISION_NOT_DISPOSABLE)
    elif not head.is_live:
        return Refused(RefusalReason.REVISION_NOT_DISPOSABLE)
    elif head_verdict.status is FenceStatus.STALE:
        return Conflict(ConflictReason.INPUT_FENCE_STALE)
    return Recorded(
        DispositionRecord(
            review_case_id=request.review_case_id,
            sequence=request.sequence,
            situation_root_id=request.situation_root_id,
            revision_no=head.revision_no,
            kind=request.kind,
            disposition=request.disposition,
            related_root_id=request.related_root_id,
            adopted_situation_id=request.adopted_situation_id,
            label=request.label,
            authority_class=request.authority_class,
            decision_channel=request.decision_channel,
            idempotency_key=request.idempotency_key,
            request_digest=digest,
        )
    )


def effective_review(
    case: ReviewCase,
    revisions: Iterable[RevisionRecord],
    case_verdict: FenceVerdict,
    dispositions: Iterable[DispositionRecord],
) -> DispositionRecord | None:
    """The latest `review` disposition, only while the case's revision is current."""
    ledger = _checked_case_ledger(case, dispositions)
    if revision_currency(revisions, case.revision_no, case_verdict) is not RevisionCurrency.CURRENT:
        return None
    reviews = [record for record in ledger if record.kind is DispositionKind.REVIEW]
    return reviews[-1] if reviews else None

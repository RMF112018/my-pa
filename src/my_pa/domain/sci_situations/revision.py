"""The SCI revision action state machine (ADR-025 decisions 4-6, SCI-R019/R020).

A situation root's revisions are an append-only, gap-free sequence `1..n`; the
head is `max(revision_no)`. One append is decided by `decide_revision_append`:

1. **Idempotency first** (decision 5): the same `(principal, scope, key)` with
   the same request digest replays its receipt, even after the head has moved
   (the retried write is the one that moved it); a different digest is a conflict.
2. **Compare-and-swap:** `predecessor_revision_no` must equal the current head
   (`None` on an empty root), else `stale_predecessor`.
3. **Transitions** (this slice's reading of decision 4):

   ================  ==========================================================
   action            allowed when
   ================  ==========================================================
   `detected`        root is empty (revision 1)
   `split_from`      root is empty; needs an approved `split` disposition
                     recorded on the origin root (`related_root_id`)
   `revised`         head is not terminal (re-derivation reopens an
                     invalidated or withdrawn situation)
   `invalidated`     head is live (a source correction stales the reading)
   `withdrawn`       head is live or invalidated
   `restricted`      head is not terminal (a revocation; terminal)
   `merged_into`     head is not terminal; needs an approved `merge`
                     disposition on this root naming `related_root_id` (terminal)
   ================  ==========================================================

   A live action (`detected`, `revised`, `split_from`) carries an input fence and
   a content digest; the others carry neither. `merged_into` and `split_from`
   name a `related_root_id` other than the root itself; no other action does.

`revision_currency` answers whether one revision may be served as current: only
the live head whose fence compares current.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.sci_situations.fence import FenceVerdict, InputFence
from my_pa.domain.sci_situations.idempotency import (
    REVISION_SCOPE,
    IdempotencyReceipt,
    IdempotencyStatus,
    check_idempotency,
    idempotency_key,
    sci_request_digest,
)
from my_pa.domain.sci_situations.outcome import Conflict, Refused, Replayed
from my_pa.domain.sci_situations.records import (
    DispositionRecord,
    RevisionRecord,
    situation_root_id,
    typed_id,
)
from my_pa.domain.sci_situations.vocabulary import (
    LIVE_ACTIONS,
    TERMINAL_ACTIONS,
    ConflictReason,
    Disposition,
    DispositionKind,
    FenceStatus,
    InvalidSciValueError,
    RefusalReason,
    RevisionAction,
    opaque_token,
    positive_int,
    require_member,
)

__all__ = [
    "FIRST_ACTIONS",
    "Appended",
    "RevisionAppend",
    "RevisionCurrency",
    "checked_ledger",
    "decide_revision_append",
    "head_of",
    "revision_currency",
]

#: The only actions that may open a root.
FIRST_ACTIONS: Final = frozenset({RevisionAction.DETECTED, RevisionAction.SPLIT_FROM})
_RELATED_ACTIONS: Final = frozenset({RevisionAction.MERGED_INTO, RevisionAction.SPLIT_FROM})


@dataclass(frozen=True, slots=True)
class RevisionAppend:
    """A request to append one revision to a root."""

    principal_id: str
    situation_root_id: str
    predecessor_revision_no: int | None
    action: RevisionAction
    idempotency_key: str
    related_root_id: str | None = None
    input_fence: InputFence | None = None
    content_digest: str | None = None
    review_case_id: str | None = None
    authorization: DispositionRecord | None = None

    def __post_init__(self) -> None:
        opaque_token(self.principal_id, "principal_id")
        situation_root_id(self.situation_root_id)
        if self.predecessor_revision_no is not None:
            positive_int(self.predecessor_revision_no, "predecessor_revision_no")
        require_member(RevisionAction, self.action, "action")
        idempotency_key(self.idempotency_key)
        live = self.action in LIVE_ACTIONS
        if live != (type(self.input_fence) is InputFence):
            raise InvalidSciValueError("a live action carries an InputFence; no other action does")
        if live != (self.content_digest is not None):
            raise InvalidSciValueError("a live action carries a content digest; no other does")
        if self.content_digest is not None:
            opaque_token(self.content_digest, "content_digest")
        related = self.action in _RELATED_ACTIONS
        if related != (self.related_root_id is not None):
            raise InvalidSciValueError("merged_into and split_from, and only they, name a root")
        if self.related_root_id is not None:
            situation_root_id(self.related_root_id)
            if self.related_root_id == self.situation_root_id:
                raise InvalidSciValueError("a root is never related to itself")
        if self.review_case_id is not None:
            typed_id(self.review_case_id, IdKind.REVIEW_CASE, "review_case_id")
        if self.authorization is not None and type(self.authorization) is not DispositionRecord:
            raise InvalidSciValueError("authorization must be a DispositionRecord")

    def document(self) -> dict[str, object]:
        """The request document the digest covers (everything but the key)."""
        auth = self.authorization
        return {
            "situation_root_id": self.situation_root_id,
            "predecessor_revision_no": self.predecessor_revision_no,
            "action": self.action.value,
            "related_root_id": self.related_root_id,
            "input_fence_digest": None if self.input_fence is None else self.input_fence.digest(),
            "content_digest": self.content_digest,
            "review_case_id": self.review_case_id,
            "authorization": None
            if auth is None
            else {"review_case_id": auth.review_case_id, "sequence": auth.sequence},
        }

    def request_digest(self) -> str:
        return sci_request_digest(REVISION_SCOPE, self.principal_id, self.document())


@dataclass(frozen=True, slots=True)
class Appended:
    record: RevisionRecord


def checked_ledger(ledger: Iterable[RevisionRecord], root: str) -> tuple[RevisionRecord, ...]:
    revisions = tuple(ledger)
    for index, revision in enumerate(revisions, start=1):
        if type(revision) is not RevisionRecord or revision.situation_root_id != root:
            raise InvalidSciValueError("a ledger holds one root's RevisionRecords")
        if revision.revision_no != index:
            raise InvalidSciValueError("a ledger is the gap-free sequence 1..n in order")
    return revisions


def head_of(ledger: Sequence[RevisionRecord]) -> RevisionRecord | None:
    """The head (`max(revision_no)`) of a checked ledger, or `None` when empty."""
    return ledger[-1] if ledger else None


def _authorized(request: RevisionAppend) -> bool:
    auth = request.authorization
    if auth is None or auth.disposition is not Disposition.APPROVED:
        return False
    if request.action is RevisionAction.MERGED_INTO:
        return (
            auth.kind is DispositionKind.MERGE
            and auth.situation_root_id == request.situation_root_id
            and auth.related_root_id == request.related_root_id
        )
    return auth.kind is DispositionKind.SPLIT and auth.situation_root_id == request.related_root_id


def _transition_refusal(
    head: RevisionRecord | None, action: RevisionAction
) -> RefusalReason | None:
    if head is None:
        return None if action in FIRST_ACTIONS else RefusalReason.ACTION_NOT_ALLOWED
    if head.action in TERMINAL_ACTIONS:
        return RefusalReason.ROOT_CLOSED
    if action in FIRST_ACTIONS:
        return RefusalReason.ACTION_NOT_ALLOWED
    if action is RevisionAction.INVALIDATED and head.action not in LIVE_ACTIONS:
        return RefusalReason.ACTION_NOT_ALLOWED
    if action is RevisionAction.WITHDRAWN and head.action not in (
        LIVE_ACTIONS | {RevisionAction.INVALIDATED}
    ):
        return RefusalReason.ACTION_NOT_ALLOWED
    return None


def decide_revision_append(
    ledger: Iterable[RevisionRecord],
    receipts: Iterable[IdempotencyReceipt],
    request: RevisionAppend,
) -> Appended | Replayed | Conflict | Refused:
    """Decide one append against the root's ledger and the recorded receipts."""
    if type(request) is not RevisionAppend:
        raise InvalidSciValueError("decide_revision_append needs a RevisionAppend")
    revisions = checked_ledger(ledger, request.situation_root_id)
    digest = request.request_digest()
    check = check_idempotency(
        receipts,
        principal_id=request.principal_id,
        capability=REVISION_SCOPE,
        key=request.idempotency_key,
        digest=digest,
    )
    if check.status is IdempotencyStatus.REPLAY and check.receipt is not None:
        return Replayed(check.receipt)
    if check.status is IdempotencyStatus.CONFLICT:
        return Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
    head = head_of(revisions)
    if request.predecessor_revision_no != (None if head is None else head.revision_no):
        return Conflict(ConflictReason.STALE_PREDECESSOR)
    refusal = _transition_refusal(head, request.action)
    if refusal is not None:
        return Refused(refusal)
    if request.action in _RELATED_ACTIONS and not _authorized(request):
        return Refused(RefusalReason.AUTHORIZATION_REQUIRED)
    return Appended(
        RevisionRecord(
            situation_root_id=request.situation_root_id,
            revision_no=1 if head is None else head.revision_no + 1,
            action=request.action,
            related_root_id=request.related_root_id,
            input_fence_digest=None
            if request.input_fence is None
            else request.input_fence.digest(),
            review_case_id=request.review_case_id,
            idempotency_key=request.idempotency_key,
            request_digest=digest,
        )
    )


class RevisionCurrency(StrEnum):
    """Whether one revision may be served as the root's current reading."""

    CURRENT = "current"
    STALE = "stale"
    WITHHELD = "withheld"
    SUPERSEDED = "superseded"
    NOT_LIVE = "not_live"


def revision_currency(
    ledger: Iterable[RevisionRecord], revision_no: int, verdict: FenceVerdict
) -> RevisionCurrency:
    """Serve-time currency of `revision_no` given the fence verdict of that revision.

    A withheld input wins over everything (nothing is revealed). A revision that
    is not the head is superseded; a head that is not live is not current;
    otherwise the fence decides.
    """
    revisions = tuple(ledger)
    if not revisions:
        raise InvalidSciValueError("an empty root has no revision")
    revisions = checked_ledger(revisions, revisions[0].situation_root_id)
    positive_int(revision_no, "revision_no")
    if revision_no > len(revisions):
        raise InvalidSciValueError("no such revision")
    if type(verdict) is not FenceVerdict:
        raise InvalidSciValueError("revision_currency needs a FenceVerdict")
    if verdict.status is FenceStatus.WITHHELD:
        return RevisionCurrency.WITHHELD
    head = revisions[-1]
    if revision_no != head.revision_no:
        return RevisionCurrency.SUPERSEDED
    if not head.is_live:
        return RevisionCurrency.NOT_LIVE
    if verdict.status is FenceStatus.STALE:
        return RevisionCurrency.STALE
    return RevisionCurrency.CURRENT

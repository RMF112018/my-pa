"""`SqlSciSituationLedger`: the derived SCI situation ledger on one connection (SCI-WP03).

Persistence for ADR-025 decision 4 (`sci_situation_roots`,
`sci_situation_revisions`, `sci_situation_dispositions`, migration
`7a4c2e9b5d13`). The decisions are the pure domain's
(`my_pa.domain.sci_situations`): this module loads what they read, under the
locks that make their answer hold until commit, and stores what they return.
It re-implements no rule.

* **Revision append** (`append_revision`): the root row is locked `FOR UPDATE`
  (principal-scoped), so appends to one root serialize; the ledger and the
  same-key receipt are read under that lock and `decide_revision_append` decides
  (idempotent replay, key conflict, compare-and-swap on the predecessor, the
  action state machine, merge/split authorization). A merge/split authorization
  must be the *stored* disposition, never only the caller's copy. A live action
  re-reads its input heads `FOR SHARE` (`recheck_fence`) before the insert and
  aborts with `input_fence_stale` when one moved. `UNIQUE (principal_id,
  situation_root_id, revision_no)` and `UNIQUE (principal_id, idempotency_key)`
  are the database backstops: a violation becomes a `Conflict`.
* **Disposition** (`record_disposition`): the case's root is locked `FOR SHARE`
  (a concurrent append waits, a concurrent disposition does not), the head's
  stored fence is re-checked `FOR SHARE`, the server assigns `sequence`
  (`next_sequence`) and `decide_disposition` decides. Two reviewers racing on
  one case both read `n`; `UNIQUE (review_case_id, sequence)` lets one store
  `n + 1` and the other gets `Conflict(sequence_taken)` and re-reads.
* **Fence seam** (`lock_fence_heads`, `recheck_fence`): the current head of
  every fenced input, read `FOR SHARE` in the fence's fixed `(family, key)`
  order, then `compare_fence`. The per-family adapters are WP07/WP10's; this
  slice ships the SCI dependency head (a root locked `FOR SHARE`, its
  `max(revision_no)`) and a generic one-row `RowVersionHead` a caller supplies.
  A fenced family with no head adapter is refused, never skipped.

Every statement reaches the Principal partition through `principal_scope`:
reads through `principal_scoped` (or `partition_criterion`), inserts through
`principal_bound_values`. The Principal is the one the repository was built
with; a request naming another is refused (`CallerSuppliedPrincipalError`).
Nothing here updates or deletes (the tables refuse both), commits, emits an
audit or Record Event, or is wired to a service, capability or worker.
Results of a write that lost a race leave the caller's transaction usable
(each insert is in its own savepoint).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Connection, Row, Table, func, null, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.user_account import CallerSuppliedPrincipalError
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
)
from my_pa.domain.sci_situations.disposition import (
    DispositionRequest,
    Recorded,
    ReviewCase,
    decide_disposition,
    next_sequence,
)
from my_pa.domain.sci_situations.fence import (
    FenceToken,
    FenceVerdict,
    InputFence,
    InputKey,
    Version,
    compare_fence,
)
from my_pa.domain.sci_situations.idempotency import (
    DISPOSITION_SCOPE,
    REVISION_SCOPE,
    IdempotencyReceipt,
)
from my_pa.domain.sci_situations.identity import SituationIdentity, TypedRef
from my_pa.domain.sci_situations.outcome import Conflict, Refused, Replayed
from my_pa.domain.sci_situations.records import (
    DispositionRecord,
    OutcomeLabel,
    RevisionRecord,
    content_digest,
)
from my_pa.domain.sci_situations.revision import (
    Appended,
    RevisionAppend,
    decide_revision_append,
)
from my_pa.domain.sci_situations.vocabulary import (
    LIVE_ACTIONS,
    Censoring,
    ConflictReason,
    Disposition,
    DispositionKind,
    FenceFamily,
    FenceStatus,
    InvalidSciValueError,
    Outcome,
    QuestionFamily,
    RefusalReason,
    RevisionAction,
    opaque_token,
    parse_token,
    positive_int,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    sci_situation_dispositions,
    sci_situation_revisions,
    sci_situation_roots,
)

__all__ = [
    "AppendedRevision",
    "NotFound",
    "RecordedDisposition",
    "RevisionPayload",
    "RowVersionHead",
    "SqlSciSituationLedger",
    "StoredDisposition",
    "StoredRevision",
    "StoredRoot",
    "UnsupportedFenceFamilyError",
]

_REVISION_NUMBER_CONSTRAINT: Final = "one_sci_revision_per_number"
_REVISION_KEY_CONSTRAINT: Final = "one_sci_revision_per_idempotency_key"
_DISPOSITION_SEQUENCE_CONSTRAINT: Final = "one_sci_disposition_per_case_sequence"
_DISPOSITION_KEY_CONSTRAINT: Final = "one_sci_disposition_per_idempotency_key"


class UnsupportedFenceFamilyError(InvalidSciValueError):
    """A fenced input's family has no head adapter: the fence cannot be checked."""


@dataclass(frozen=True, slots=True)
class NotFound:
    """The root, related root or review case does not exist in this Principal's partition."""

    what: str


@dataclass(frozen=True, slots=True)
class RowVersionHead:
    """A fenced family whose head is one row's version column in a partitioned table."""

    table: Table
    key_column: str
    version_column: str


@dataclass(frozen=True, slots=True)
class StoredRoot:
    situation_root_id: str
    question_family: QuestionFamily
    identity_digest: str
    identity_canonical: str
    created_at: datetime
    created_by_pass_version: str


@dataclass(frozen=True, slots=True)
class RevisionPayload:
    """What a revision stores beyond the `RevisionAppend` the domain decides on.

    A live action carries `content` (a schema-versioned object whose
    `content_digest` the request carries); no other action carries content or a
    reading (`business_state`, `epistemic_class`).
    """

    computed_at: datetime
    content: Mapping[str, object] | None = None
    business_state: str | None = None
    epistemic_class: str | None = None
    as_of_cutoff: datetime | None = None


@dataclass(frozen=True, slots=True)
class StoredRevision:
    """One stored revision. `input_fence` is for the fence re-check; it is never served."""

    revision_id: str
    record: RevisionRecord
    predecessor_revision_no: int | None
    input_fence: InputFence | None
    content_schema_version: int | None
    content: Mapping[str, object] | None
    business_state: str | None
    epistemic_class: str | None
    as_of_cutoff: datetime | None
    computed_at: datetime
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class StoredDisposition:
    disposition_id: str
    record: DispositionRecord
    expected_revision_no: int
    reason: str | None
    decided_at: datetime


@dataclass(frozen=True, slots=True)
class AppendedRevision:
    revision: StoredRevision


@dataclass(frozen=True, slots=True)
class RecordedDisposition:
    disposition: StoredDisposition


def _json(document: object) -> object:
    """SQL `NULL` for an absent document, never JSON `null` (the CHECKs pair the two)."""
    return null() if document is None else document


def _constraint_name(error: IntegrityError) -> str | None:
    name = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
    return name if isinstance(name, str) else None


def _version(value: object) -> Version:
    if type(value) is int or type(value) is str:
        return value
    raise InvalidSciValueError("a fenced head version is an int or a token")


def _fence_of(document: Mapping[str, Any], digest: str) -> InputFence:
    """The stored fence document as an `InputFence`, checked against its stored digest."""
    fence = InputFence(
        tokens=tuple(
            FenceToken(
                family=parse_token(FenceFamily, token["family"]),
                key=token["key"],
                version=_version(token["version"]),
            )
            for token in document["tokens"]
        ),
        schema_version=document["schema_version"],
    )
    if fence.digest() != digest:
        raise InvalidSciValueError("a stored input fence does not match its digest")
    return fence


def _revision(row: Row[Any]) -> StoredRevision:
    record = RevisionRecord(
        situation_root_id=row.situation_root_id,
        revision_no=row.revision_no,
        action=parse_token(RevisionAction, row.action),
        related_root_id=row.related_root_id,
        input_fence_digest=row.input_fence_digest,
        review_case_id=row.review_case_id,
        idempotency_key=row.idempotency_key,
        request_digest=row.request_digest,
    )
    return StoredRevision(
        revision_id=row.revision_id,
        record=record,
        predecessor_revision_no=row.predecessor_revision_no,
        input_fence=None
        if row.input_fence is None
        else _fence_of(row.input_fence, row.input_fence_digest),
        content_schema_version=row.content_schema_version,
        content=None if row.content is None else dict(row.content),
        business_state=row.business_state,
        epistemic_class=row.epistemic_class,
        as_of_cutoff=row.as_of_cutoff,
        computed_at=row.computed_at,
        recorded_at=row.recorded_at,
    )


def _label(document: Mapping[str, Any] | None) -> OutcomeLabel | None:
    if document is None:
        return None
    return OutcomeLabel(
        outcome=parse_token(Outcome, document["outcome"]),
        censoring=parse_token(Censoring, document["censoring"]),
        evidence_refs=tuple(
            TypedRef(kind=parse_token(IdKind, ref["kind"]), id=ref["id"])
            for ref in document["evidence_refs"]
        ),
        schema_version=document["schema_version"],
    )


def _disposition(row: Row[Any]) -> StoredDisposition:
    record = DispositionRecord(
        review_case_id=row.review_case_id,
        sequence=row.sequence,
        situation_root_id=row.situation_root_id,
        revision_no=row.revision_no,
        kind=parse_token(DispositionKind, row.kind),
        disposition=parse_token(Disposition, row.disposition),
        related_root_id=row.related_root_id,
        adopted_situation_id=row.adopted_situation_id,
        label=_label(row.label),
        authority_class=parse_token(KnowledgeReviewAuthorityClass, row.authority_class),
        decision_channel=parse_token(KnowledgeDecisionChannel, row.decision_channel),
        idempotency_key=row.idempotency_key,
        request_digest=row.request_digest,
    )
    return StoredDisposition(
        disposition_id=row.disposition_id,
        record=record,
        expected_revision_no=row.expected_revision_no,
        reason=row.reason,
        decided_at=row.decided_at,
    )


def _root(row: Row[Any]) -> StoredRoot:
    return StoredRoot(
        situation_root_id=row.situation_root_id,
        question_family=parse_token(QuestionFamily, row.question_family),
        identity_digest=row.identity_digest,
        identity_canonical=row.identity_canonical,
        created_at=row.created_at,
        created_by_pass_version=row.created_by_pass_version,
    )


class SqlSciSituationLedger:
    """The SCI situation ledger of one Principal on one transaction's connection."""

    def __init__(self, connection: Connection, principal_id: str) -> None:
        self._connection = connection
        self._principal_id = opaque_token(principal_id, "principal_id")
        self._context = capture_context(principal_id)

    # --- binding -------------------------------------------------------------

    def _bound[T: (RevisionAppend, DispositionRequest, SituationIdentity)](self, value: T) -> T:
        """`value` unchanged, or refused when it names another Principal."""
        if replace(value, principal_id=self._principal_id) != value:
            raise CallerSuppliedPrincipalError("principal_id")
        return value

    def _scoped(self, table: Table, *columns: Any) -> Any:  # noqa: ANN401
        return principal_scoped(select(*columns or (table,)), table, self._context)

    def _values(self, table: Table, values: dict[str, object]) -> dict[str, object]:
        return principal_bound_values(values, table, self._context)

    # --- roots ---------------------------------------------------------------

    def create_root(self, identity: SituationIdentity, *, pass_version: str) -> StoredRoot:
        """The root of `identity`, inserted if absent (`ON CONFLICT DO NOTHING`)."""
        bound = self._bound(identity)
        statement = (
            pg_insert(sci_situation_roots)
            .values(
                self._values(
                    sci_situation_roots,
                    {
                        "situation_root_id": issue_identifier(IdKind.SCI_SITUATION_ROOT),
                        "question_family": bound.question_family.value,
                        "identity_digest": bound.digest(),
                        "identity_canonical": bound.canonical(),
                        "created_by_pass_version": pass_version,
                    },
                )
            )
            .on_conflict_do_nothing(index_elements=["principal_id", "identity_digest"])
        )
        self._connection.execute(statement)
        root = self.root_for_identity(bound)
        if root is None:  # pragma: no cover - the row was just inserted or already existed
            raise RuntimeError("an SCI root vanished between insert and read")
        return root

    def root(self, situation_root_id: str) -> StoredRoot | None:
        row = self._connection.execute(
            self._scoped(sci_situation_roots).where(
                sci_situation_roots.c.situation_root_id == situation_root_id
            )
        ).first()
        return None if row is None else _root(row)

    def root_for_identity(self, identity: SituationIdentity) -> StoredRoot | None:
        bound = self._bound(identity)
        row = self._connection.execute(
            self._scoped(sci_situation_roots).where(
                sci_situation_roots.c.identity_digest == bound.digest()
            )
        ).first()
        return None if row is None else _root(row)

    def _lock_root(self, situation_root_id: str, *, share: bool) -> bool:
        statement = (
            self._scoped(sci_situation_roots, sci_situation_roots.c.situation_root_id)
            .where(sci_situation_roots.c.situation_root_id == situation_root_id)
            .with_for_update(read=share)
        )
        return self._connection.execute(statement).first() is not None

    # --- revisions -----------------------------------------------------------

    def history(self, situation_root_id: str) -> tuple[StoredRevision, ...]:
        """Every revision of the root, `1..n` in order (empty for an unknown root)."""
        rows = self._connection.execute(
            self._scoped(sci_situation_revisions)
            .where(sci_situation_revisions.c.situation_root_id == situation_root_id)
            .order_by(sci_situation_revisions.c.revision_no)
        ).all()
        return tuple(_revision(row) for row in rows)

    def head(self, situation_root_id: str) -> StoredRevision | None:
        """The head (`max(revision_no)`) of the root, or `None`."""
        row = self._connection.execute(
            self._scoped(sci_situation_revisions)
            .where(sci_situation_revisions.c.situation_root_id == situation_root_id)
            .order_by(sci_situation_revisions.c.revision_no.desc())
            .limit(1)
        ).first()
        return None if row is None else _revision(row)

    def _revision_receipts(self, key: str) -> tuple[IdempotencyReceipt, ...]:
        row = self._connection.execute(
            self._scoped(
                sci_situation_revisions,
                sci_situation_revisions.c.revision_id,
                sci_situation_revisions.c.request_digest,
            ).where(sci_situation_revisions.c.idempotency_key == key)
        ).first()
        if row is None:
            return ()
        return (
            IdempotencyReceipt(
                principal_id=self._principal_id,
                capability=REVISION_SCOPE,
                key=key,
                request_digest=row.request_digest,
                result_ref=row.revision_id,
            ),
        )

    def _checked_payload(
        self, append: RevisionAppend, payload: RevisionPayload
    ) -> tuple[dict[str, object] | None, int | None]:
        live = append.action in LIVE_ACTIONS
        if type(payload) is not RevisionPayload:
            raise InvalidSciValueError("append_revision needs a RevisionPayload")
        if live != (payload.content is not None):
            raise InvalidSciValueError("a live action stores content; no other action does")
        if not live and (payload.business_state or payload.epistemic_class):
            raise InvalidSciValueError("only a live revision carries a reading")
        if payload.content is None:
            return None, None
        content = dict(payload.content)
        if content_digest(content) != append.content_digest:
            raise InvalidSciValueError("the content does not match the request's content digest")
        return content, positive_int(content.get("schema_version"), "content schema_version")

    def append_revision(
        self,
        append: RevisionAppend,
        payload: RevisionPayload,
        *,
        fence_heads: Mapping[FenceFamily, RowVersionHead],
    ) -> AppendedRevision | Replayed | Conflict | Refused | NotFound:
        """Append one revision under the root's `FOR UPDATE` lock (see the module docstring)."""
        bound = self._bound(append)
        content, content_schema_version = self._checked_payload(bound, payload)
        if not self._lock_root(bound.situation_root_id, share=False):
            return NotFound("situation_root")
        if bound.related_root_id is not None and self.root(bound.related_root_id) is None:
            return NotFound("related_root")
        ledger = tuple(stored.record for stored in self.history(bound.situation_root_id))
        decision = decide_revision_append(
            ledger, self._revision_receipts(bound.idempotency_key), bound
        )
        if not isinstance(decision, Appended):
            return decision
        if bound.authorization is not None:
            stored = self._disposition_at(
                bound.authorization.review_case_id, bound.authorization.sequence
            )
            if stored is None or stored.record != bound.authorization:
                return Refused(RefusalReason.AUTHORIZATION_REQUIRED)
        if bound.input_fence is not None:
            verdict = self.recheck_fence(bound.input_fence, fence_heads)
            if verdict.status is not FenceStatus.CURRENT:
                return Conflict(ConflictReason.INPUT_FENCE_STALE)
        record = decision.record
        values = self._values(
            sci_situation_revisions,
            {
                "revision_id": issue_identifier(IdKind.SCI_SITUATION_REVISION),
                "situation_root_id": record.situation_root_id,
                "revision_no": record.revision_no,
                "predecessor_revision_no": bound.predecessor_revision_no,
                "action": record.action.value,
                "related_root_id": record.related_root_id,
                "business_state": payload.business_state,
                "epistemic_class": payload.epistemic_class,
                "input_fence_digest": record.input_fence_digest,
                "input_fence": _json(
                    None if bound.input_fence is None else bound.input_fence.document()
                ),
                "content_schema_version": content_schema_version,
                "content": _json(content),
                "as_of_cutoff": payload.as_of_cutoff,
                "computed_at": payload.computed_at,
                "idempotency_key": record.idempotency_key,
                "request_digest": record.request_digest,
                "review_case_id": record.review_case_id,
            },
        )
        try:
            with self._connection.begin_nested():
                row = self._connection.execute(
                    sci_situation_revisions.insert()
                    .values(values)
                    .returning(*sci_situation_revisions.c)
                ).one()
        except IntegrityError as error:
            constraint = _constraint_name(error)
            if constraint == _REVISION_NUMBER_CONSTRAINT:
                return Conflict(ConflictReason.STALE_PREDECESSOR)
            if constraint == _REVISION_KEY_CONSTRAINT:
                return Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
            raise
        return AppendedRevision(_revision(row))

    # --- dispositions --------------------------------------------------------

    def _case(self, review_case_id: str) -> StoredRevision | None:
        row = self._connection.execute(
            self._scoped(sci_situation_revisions).where(
                sci_situation_revisions.c.review_case_id == review_case_id
            )
        ).first()
        return None if row is None else _revision(row)

    def _disposition_at(self, review_case_id: str, sequence: int) -> StoredDisposition | None:
        row = self._connection.execute(
            self._scoped(sci_situation_dispositions).where(
                sci_situation_dispositions.c.review_case_id == review_case_id,
                sci_situation_dispositions.c.sequence == sequence,
            )
        ).first()
        return None if row is None else _disposition(row)

    def dispositions(self, review_case_id: str) -> tuple[StoredDisposition, ...]:
        """Every disposition of one review case, by `sequence`."""
        rows = self._connection.execute(
            self._scoped(sci_situation_dispositions)
            .where(sci_situation_dispositions.c.review_case_id == review_case_id)
            .order_by(sci_situation_dispositions.c.sequence)
        ).all()
        return tuple(_disposition(row) for row in rows)

    def _disposition_receipts(self, key: str) -> tuple[IdempotencyReceipt, ...]:
        row = self._connection.execute(
            self._scoped(
                sci_situation_dispositions,
                sci_situation_dispositions.c.disposition_id,
                sci_situation_dispositions.c.request_digest,
            ).where(sci_situation_dispositions.c.idempotency_key == key)
        ).first()
        if row is None:
            return ()
        return (
            IdempotencyReceipt(
                principal_id=self._principal_id,
                capability=DISPOSITION_SCOPE,
                key=key,
                request_digest=row.request_digest,
                result_ref=row.disposition_id,
            ),
        )

    def record_disposition(
        self,
        request: DispositionRequest,
        *,
        fence_heads: Mapping[FenceFamily, RowVersionHead],
        denied: frozenset[InputKey] = frozenset(),
    ) -> RecordedDisposition | Replayed | Conflict | Refused | NotFound:
        """Record one disposition; the server assigns `sequence` (see the module docstring).

        `denied` names the fenced inputs the caller's current authorization may
        not read (the service computes it); a denied input withholds the head.
        """
        bound = self._bound(request)
        reviewed = self._case(bound.review_case_id)
        if reviewed is None:
            return NotFound("review_case")
        root_id = reviewed.record.situation_root_id
        if not self._lock_root(root_id, share=True):  # pragma: no cover - FK guarantees it
            return NotFound("situation_root")
        case = ReviewCase(
            review_case_id=bound.review_case_id,
            situation_root_id=root_id,
            revision_no=reviewed.record.revision_no,
        )
        history = self.history(root_id)
        head = history[-1]
        if head.input_fence is None:
            verdict = FenceVerdict(FenceStatus.CURRENT)
        else:
            verdict = self.recheck_fence(head.input_fence, fence_heads, denied=denied)
        recorded = tuple(stored.record for stored in self.dispositions(bound.review_case_id))
        sequenced = replace(bound, sequence=next_sequence(case, recorded))
        decision = decide_disposition(
            case,
            (stored.record for stored in history),
            verdict,
            recorded,
            self._disposition_receipts(bound.idempotency_key),
            sequenced,
        )
        if not isinstance(decision, Recorded):
            return decision
        record = decision.record
        values = self._values(
            sci_situation_dispositions,
            {
                "disposition_id": issue_identifier(IdKind.SCI_SITUATION_DISPOSITION),
                "review_case_id": record.review_case_id,
                "sequence": record.sequence,
                "situation_root_id": record.situation_root_id,
                "revision_no": record.revision_no,
                "kind": record.kind.value,
                "disposition": record.disposition.value,
                "expected_revision_no": sequenced.expected_revision_no,
                "reason": sequenced.reason,
                "related_root_id": record.related_root_id,
                "adopted_situation_id": record.adopted_situation_id,
                "label": _json(None if record.label is None else record.label.document()),
                "authority_class": record.authority_class.value,
                "decision_channel": record.decision_channel.value,
                "idempotency_key": record.idempotency_key,
                "request_digest": record.request_digest,
            },
        )
        try:
            with self._connection.begin_nested():
                row = self._connection.execute(
                    sci_situation_dispositions.insert()
                    .values(values)
                    .returning(*sci_situation_dispositions.c)
                ).one()
        except IntegrityError as error:
            constraint = _constraint_name(error)
            if constraint == _DISPOSITION_SEQUENCE_CONSTRAINT:
                return Conflict(ConflictReason.SEQUENCE_TAKEN)
            if constraint == _DISPOSITION_KEY_CONSTRAINT:
                return Conflict(ConflictReason.IDEMPOTENCY_KEY_REUSED)
            raise
        return RecordedDisposition(_disposition(row))

    # --- the fence seam ------------------------------------------------------

    def _dependency_head(self, situation_root_id: str) -> int | None:
        if not self._lock_root(situation_root_id, share=True):
            return None
        head = self._connection.execute(
            select(func.max(sci_situation_revisions.c.revision_no)).where(
                partition_criterion(sci_situation_revisions, self._context),
                sci_situation_revisions.c.situation_root_id == situation_root_id,
            )
        ).scalar_one()
        return None if head is None else int(head)

    def _row_head(self, head: RowVersionHead, key: str) -> Version | None:
        statement = (
            self._scoped(head.table, head.table.c[head.version_column])
            .where(head.table.c[head.key_column] == key)
            .with_for_update(read=True)
        )
        row = self._connection.execute(statement).first()
        return None if row is None else _version(row[0])

    def lock_fence_heads(
        self, keys: Iterable[InputKey], heads: Mapping[FenceFamily, RowVersionHead]
    ) -> dict[InputKey, Version]:
        """The current head of each input, locked `FOR SHARE` in `(family, key)` order.

        An input whose row is gone is absent from the answer. A family with no
        head adapter is refused (`UnsupportedFenceFamilyError`).
        """
        current: dict[InputKey, Version] = {}
        for family, key in sorted(set(keys), key=lambda item: (item[0].value, item[1])):
            version: Version | None
            if family is FenceFamily.SCI_DEPENDENCY:
                version = self._dependency_head(key)
            elif family in heads:
                version = self._row_head(heads[family], key)
            else:
                raise UnsupportedFenceFamilyError(f"no head adapter for {family.value}")
            if version is not None:
                current[(family, key)] = version
        return current

    def recheck_fence(
        self,
        fence: InputFence,
        heads: Mapping[FenceFamily, RowVersionHead],
        *,
        denied: frozenset[InputKey] = frozenset(),
    ) -> FenceVerdict:
        """`compare_fence` against the heads re-read `FOR SHARE` in this transaction."""
        if any(token.input_key in denied for token in fence.tokens):
            return compare_fence(fence, {}, denied=denied)
        current = self.lock_fence_heads((token.input_key for token in fence.tokens), heads)
        return compare_fence(fence, current, denied=denied)

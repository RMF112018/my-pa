"""The immutable rows the SCI ledger would hold, as pure value types.

`RevisionRecord` mirrors the `sci_situation_revisions` columns the state
machine reads; `DispositionRecord` mirrors `sci_situation_dispositions`
(ADR-025 decision 4). Content, consequence, window and timestamps are not
modelled here: the database stamps time, and the decision functions do not read
content. The situation root ID is an opaque token in this slice because its
`IdKind` prefix is allocated with the migration (through `tests/pins.json`).
Review case IDs reuse `IdKind.REVIEW_CASE`; an adopted Issue is an existing
`IdKind.SITUATION` (`sit_`) identifier.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
)
from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_situations.idempotency import idempotency_key
from my_pa.domain.sci_situations.identity import TypedRef
from my_pa.domain.sci_situations.vocabulary import (
    LIVE_ACTIONS,
    MAX_LABEL_EVIDENCE,
    Censoring,
    Disposition,
    DispositionKind,
    InvalidSciValueError,
    Outcome,
    RevisionAction,
    opaque_token,
    positive_int,
    require_member,
)

__all__ = [
    "CONTENT_DOMAIN",
    "LABEL_SCHEMA_VERSION",
    "DispositionRecord",
    "OutcomeLabel",
    "RevisionRecord",
    "content_digest",
    "situation_root_id",
    "typed_id",
]

LABEL_SCHEMA_VERSION: Final = 1
#: Domain separator of a revision's content digest (chosen by SCI-WP03 slice 2;
#: ADR-025 names none). The digest binds the stored `content` document to the
#: `content_digest` a live `RevisionAppend` carries in its request digest.
CONTENT_DOMAIN: Final = b"sci-situation-content-v1\n"


def content_digest(document: Mapping[str, object]) -> str:
    """Lowercase hex SHA-256 of a revision's content document (ADR-014 canonical JSON)."""
    if not isinstance(document, Mapping):
        raise InvalidSciValueError("revision content is a JSON object")
    encoded = canonical_json(dict(document))
    return hashlib.sha256(CONTENT_DOMAIN + encoded.encode("utf-8")).hexdigest()


def situation_root_id(value: object) -> str:
    """An SCI situation root ID (opaque in this slice)."""
    return opaque_token(value, "situation_root_id")


def typed_id(value: object, kind: IdKind, field: str) -> str:
    """`value` as an identifier of `kind`, or `InvalidSciValueError`."""
    try:
        return validate_identifier(value, kind)  # type: ignore[arg-type]
    except InvalidIdentifierError as exc:
        raise InvalidSciValueError(f"{field} must be a {kind.value} identifier") from exc


@dataclass(frozen=True, slots=True)
class OutcomeLabel:
    """The bounded, schema-versioned label of an `outcome_label` disposition (SCI-R022)."""

    outcome: Outcome
    censoring: Censoring
    evidence_refs: tuple[TypedRef, ...] = ()
    schema_version: int = LABEL_SCHEMA_VERSION

    def __post_init__(self) -> None:
        require_member(Outcome, self.outcome, "outcome")
        require_member(Censoring, self.censoring, "censoring")
        if type(self.schema_version) is not int or self.schema_version != LABEL_SCHEMA_VERSION:
            raise InvalidSciValueError("unsupported label schema_version")
        refs = tuple(self.evidence_refs)
        if any(type(ref) is not TypedRef for ref in refs) or len(refs) > MAX_LABEL_EVIDENCE:
            raise InvalidSciValueError(f"a label cites at most {MAX_LABEL_EVIDENCE} TypedRefs")
        ordered = tuple(sorted(refs, key=TypedRef.order_key))
        if len({ref.order_key() for ref in ordered}) != len(ordered):
            raise InvalidSciValueError("a label repeats an evidence reference")
        object.__setattr__(self, "evidence_refs", ordered)

    def document(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "outcome": self.outcome.value,
            "censoring": self.censoring.value,
            "evidence_refs": [ref.as_object() for ref in self.evidence_refs],
        }

    def canonical(self) -> str:
        return canonical_json(self.document())


@dataclass(frozen=True, slots=True)
class RevisionRecord:
    """One recorded, immutable revision of a situation root."""

    situation_root_id: str
    revision_no: int
    action: RevisionAction
    related_root_id: str | None
    input_fence_digest: str | None
    review_case_id: str | None
    idempotency_key: str
    request_digest: str

    def __post_init__(self) -> None:
        situation_root_id(self.situation_root_id)
        positive_int(self.revision_no, "revision_no")
        require_member(RevisionAction, self.action, "action")
        if self.related_root_id is not None:
            situation_root_id(self.related_root_id)
        if self.input_fence_digest is not None:
            opaque_token(self.input_fence_digest, "input_fence_digest")
        if self.review_case_id is not None:
            typed_id(self.review_case_id, IdKind.REVIEW_CASE, "review_case_id")
        idempotency_key(self.idempotency_key)
        opaque_token(self.request_digest, "request_digest")

    @property
    def is_live(self) -> bool:
        """Whether this revision carries a current advisory reading (if it is the head)."""
        return self.action in LIVE_ACTIONS


@dataclass(frozen=True, slots=True)
class DispositionRecord:
    """One recorded disposition: reviewed intent on one revision, never external approval."""

    review_case_id: str
    sequence: int
    situation_root_id: str
    revision_no: int
    kind: DispositionKind
    disposition: Disposition
    related_root_id: str | None
    adopted_situation_id: str | None
    label: OutcomeLabel | None
    authority_class: KnowledgeReviewAuthorityClass
    decision_channel: KnowledgeDecisionChannel
    idempotency_key: str
    request_digest: str

    def __post_init__(self) -> None:
        typed_id(self.review_case_id, IdKind.REVIEW_CASE, "review_case_id")
        positive_int(self.sequence, "sequence")
        situation_root_id(self.situation_root_id)
        positive_int(self.revision_no, "revision_no")
        require_member(DispositionKind, self.kind, "kind")
        require_member(Disposition, self.disposition, "disposition")
        if self.related_root_id is not None:
            situation_root_id(self.related_root_id)
        if self.adopted_situation_id is not None:
            typed_id(self.adopted_situation_id, IdKind.SITUATION, "adopted_situation_id")
        if self.label is not None and type(self.label) is not OutcomeLabel:
            raise InvalidSciValueError("label must be an OutcomeLabel")
        require_member(KnowledgeReviewAuthorityClass, self.authority_class, "authority_class")
        require_member(KnowledgeDecisionChannel, self.decision_channel, "decision_channel")
        idempotency_key(self.idempotency_key)
        opaque_token(self.request_digest, "request_digest")

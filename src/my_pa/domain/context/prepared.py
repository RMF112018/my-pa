"""The retrieval contract: a bounded, provenance-rich context package.

This is not `domain.modeling.gate.ContextManifest`. That type is the generative
model-gate seam and requires `source_id` / `source_object_id` / `source_version_id`
on every evidence item, plus `model_id` and `provider_id` on the package.
`PreparedContext` is the transport-neutral answer `context.prepare` returns: it
can cite enrolled source evidence *and* product-owned capture, continuity,
relationship, and managed-document evidence without inventing fake source IDs,
and it does not require a model route.

Retrieved text is data. `instruction_authority` is structurally false: an
evidence item that claims otherwise cannot be constructed. Empty evidence is
valid — a no-match with `searched_complete` versus `unavailable` is a coverage
and limitation distinction, not a missing-evidence error.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final

from my_pa.domain.common.classification import Classification
from my_pa.domain.common.identifiers import (
    IdKind,
    InvalidIdentifierError,
    parse_identifier,
    validate_identifier,
)
from my_pa.domain.common.time import ensure_utc, format_rfc3339
from my_pa.domain.search.query import MAX_SNIPPET_CHARACTERS

__all__ = [
    "CONTEXT_POLICY_VERSION",
    "CONTEXT_RANKING_VERSION",
    "DEFAULT_EVIDENCE_BYTES",
    "DEFAULT_EVIDENCE_ITEMS",
    "KNOWLEDGE_ITEM_CONTRADICTIONS",
    "KNOWLEDGE_ITEM_LIMITATIONS",
    "MAX_CONVERSATION_CONTEXT_CHARACTERS",
    "MAX_EVIDENCE_BYTES",
    "MAX_EVIDENCE_ITEMS",
    "MAX_EVIDENCE_REFERENCE_BYTES",
    "MAX_EXCERPT_CHARACTERS",
    "MAX_METADATA_CHARACTERS",
    "MAX_PROJECT_DOCUMENT_REF_CHARACTERS",
    "MAX_SUBJECT_HINTS",
    "ContextCoverage",
    "ContextLimitationCode",
    "ContextPlane",
    "ContextTruncation",
    "ContradictionCode",
    "ConversationContextError",
    "CoverageState",
    "EvidenceLifecycle",
    "PreparedContext",
    "PreparedContextError",
    "PreparedContextEvidence",
    "ProjectDocumentEvidenceRef",
    "RetrievalMode",
    "SelectionReasonCode",
    "SourceAuthorityClass",
    "validate_conversation_context",
]

#: Stay strictly below the model-gate ceiling of 100 items / 1_048_576 bytes.
MAX_EVIDENCE_ITEMS: Final = 32
MAX_EVIDENCE_BYTES: Final = 65_536
DEFAULT_EVIDENCE_ITEMS: Final = 16
DEFAULT_EVIDENCE_BYTES: Final = 32_768

#: Per-item excerpt hard max. Reuses the search snippet character ceiling so a
#: context excerpt cannot be a larger window into personal content than a
#: search result already is. Measured in characters, not UTF-8 bytes; the
#: package's aggregate bound below is in bytes.
MAX_EXCERPT_CHARACTERS: Final = MAX_SNIPPET_CHARACTERS

#: Evidence `reference_id` ceiling, matching `ContextEvidence`.
MAX_EVIDENCE_REFERENCE_BYTES: Final = 80

#: `ranking_version` and `policy_version` ceiling.
MAX_METADATA_CHARACTERS: Final = 64

#: Untrusted conversation text the caller may supply as hinting. Not persisted.
MAX_CONVERSATION_CONTEXT_CHARACTERS: Final = 2048

#: Opaque subject hints, validated for identifier shape only.
MAX_SUBJECT_HINTS: Final = 8

#: Lexical/structured ranking identity. Semantic retrieval is WP-KC-07/08.
CONTEXT_RANKING_VERSION: Final = "lexical_structured.v1"

#: Stub policy identity for the context-preparation contract itself.
CONTEXT_POLICY_VERSION: Final = "context-prepare-v1"

_FINGERPRINT: Final = re.compile(r"\A[0-9a-f]{64}\Z")
_FORBIDDEN_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_CONTINUITY_KINDS: Final[frozenset[IdKind]] = frozenset(
    {
        IdKind.PROJECT,
        IdKind.SITUATION,
        IdKind.COMMITMENT,
        IdKind.CONTINUITY_DECISION,
        IdKind.TASK,
    }
)
_RELATIONSHIP_KINDS: Final[frozenset[IdKind]] = frozenset({IdKind.PERSON, IdKind.ORGANIZATION})


class PreparedContextError(ValueError):
    """A prepared-context value is malformed, unbounded, or contradictory."""


class ConversationContextError(ValueError):
    """Caller-supplied conversation text is malformed or unbounded.

    Messages name the rule and never the value, so a log or public error that
    renders this exception cannot echo untrusted conversation text.
    """


class ContextPlane(StrEnum):
    """The knowledge planes `context.prepare` may search."""

    KNOWLEDGE = "knowledge"
    CAPTURE = "capture"
    CONTINUITY = "continuity"
    RELATIONSHIP = "relationship"
    MANAGED_DOCUMENT = "managed_document"
    #: KLP-WP-06: accepted, product-owned Knowledge Assertions. Distinct from
    #: extraction `KNOWLEDGE` (enrolled-source evidence), which is unchanged.
    KNOWLEDGE_ASSERTION = "knowledge_assertion"
    #: WP-PDI-6: a registered project's captured documents (catalog metadata and
    #: captured passages of exact current versions). Opt-in: searched only when
    #: `requested_planes` names it, with one project in `subject_hints`.
    PROJECT_DOCUMENT = "project_document"


class RetrievalMode(StrEnum):
    """How evidence was selected. Semantic retrieval remains gated off."""

    LEXICAL_STRUCTURED = "lexical_structured"
    HYBRID_SEMANTIC = "hybrid_semantic"


class SourceAuthorityClass(StrEnum):
    """Which authority class an evidence item cites. Forbids fake source IDs."""

    ENROLLED_SOURCE = "enrolled_source"
    PRODUCT_OWNED_CAPTURE = "product_owned_capture"
    PRODUCT_OWNED_CONTINUITY = "product_owned_continuity"
    PRODUCT_OWNED_RELATIONSHIP = "product_owned_relationship"
    MANAGED_DOCUMENT = "managed_document"
    PRODUCT_OWNED_KNOWLEDGE_ASSERTION = "product_owned_knowledge_assertion"
    #: WP-PDI-6: a project document as captured by the PDI publications (never a
    #: live SharePoint read).
    PROJECT_DOCUMENT_CAPTURE = "project_document_capture"


class EvidenceLifecycle(StrEnum):
    """How firmly the cited record is held."""

    SOURCE_EVIDENCE = "source_evidence"
    USER_AUTHORED = "user_authored"
    ACCEPTED = "accepted"
    PROPOSED = "proposed"
    DERIVED = "derived"


class SelectionReasonCode(StrEnum):
    """Why an item was selected. Categories, never a float score."""

    EXPLICIT_SUBJECT = "explicit_subject"
    EXACT_IDENTIFIER = "exact_identifier"
    CONFIRMED_ALIAS = "confirmed_alias"
    PROJECT_LINK = "project_link"
    SITUATION_LINK = "situation_link"
    RELATIONSHIP_LINK = "relationship_link"
    LEXICAL_STRONG = "lexical_strong"
    LEXICAL_MODERATE = "lexical_moderate"
    RECENT_EVIDENCE = "recent_evidence"
    ACCEPTED_RECORD = "accepted_record"
    PINNED_FOCUS = "pinned_focus"
    SEMANTIC_MATCH = "semantic_match"


class CoverageState(StrEnum):
    """Per-plane coverage of a prepared context. Distinct from extraction coverage."""

    SEARCHED_COMPLETE = "searched_complete"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    PERMISSION_DENIED = "permission_denied"
    NOT_ENROLLED = "not_enrolled"
    NOT_ADMITTED = "not_admitted"


class ContextLimitationCode(StrEnum):
    """Closed limitation tokens the retrieval contract itself may carry."""

    PLANES_NOT_SEARCHED = "planes_not_searched"
    NO_MATCHING_EVIDENCE = "no_matching_evidence"
    RESULT_TRUNCATED = "result_truncated"
    PREFERENCE_FILTERED = "preference_filtered"
    CAPTURE_WITHDRAWN = "capture_withdrawn"
    #: KLP-WP-06 (KLP-AC-057): a cited Knowledge Assertion is
    #: `revalidation_required`, or (locally) one of its linked evidence rows is
    #: availability-pending, `permission_lost`, `deleted` or an archived Capture.
    KNOWLEDGE_REVALIDATION_REQUIRED = "knowledge_revalidation_required"


class ContradictionCode(StrEnum):
    """Closed codes for disclosed conflicts between cited evidence."""

    CONFLICTING_EVIDENCE = "conflicting_evidence"
    #: KLP-WP-06 (KLP-AC-057): a cited Knowledge Assertion carries unresolved
    #: counterevidence (a counterevidence link, or epistemic status `contested`).
    KNOWLEDGE_COUNTEREVIDENCE = "knowledge_counterevidence"


#: The per-item codes a Knowledge Assertion item may carry. Every other plane's
#: items carry none, so their wire shape is byte-unchanged (KLP-AC-053).
KNOWLEDGE_ITEM_LIMITATIONS: Final[frozenset[ContextLimitationCode]] = frozenset(
    {ContextLimitationCode.KNOWLEDGE_REVALIDATION_REQUIRED}
)
KNOWLEDGE_ITEM_CONTRADICTIONS: Final[frozenset[ContradictionCode]] = frozenset(
    {ContradictionCode.KNOWLEDGE_COUNTEREVIDENCE}
)


_PLANE_AUTHORITY: Final[dict[ContextPlane, SourceAuthorityClass]] = {
    ContextPlane.KNOWLEDGE: SourceAuthorityClass.ENROLLED_SOURCE,
    ContextPlane.CAPTURE: SourceAuthorityClass.PRODUCT_OWNED_CAPTURE,
    ContextPlane.CONTINUITY: SourceAuthorityClass.PRODUCT_OWNED_CONTINUITY,
    ContextPlane.RELATIONSHIP: SourceAuthorityClass.PRODUCT_OWNED_RELATIONSHIP,
    ContextPlane.MANAGED_DOCUMENT: SourceAuthorityClass.MANAGED_DOCUMENT,
    ContextPlane.KNOWLEDGE_ASSERTION: SourceAuthorityClass.PRODUCT_OWNED_KNOWLEDGE_ASSERTION,
    ContextPlane.PROJECT_DOCUMENT: SourceAuthorityClass.PROJECT_DOCUMENT_CAPTURE,
}

#: WP-PDI-6: the two evidence kinds a project document item may be. Metadata is
#: never read content: it carries no locator and no version key.
_PDI_EVIDENCE_KINDS: Final[frozenset[str]] = frozenset(
    {"indexed_metadata", "source_passage_as_captured"}
)
_PDI_VERSION_KEY: Final = re.compile(r"\Av_[0-9a-f]{64}\Z")
_PDI_TEXT: Final = re.compile(r"\A[^\x00-\x1f\x7f]{1,512}\Z")
#: The persisted ref's ceiling (`context_run_items.project_document_ref`).
MAX_PROJECT_DOCUMENT_REF_CHARACTERS: Final = 2048


@dataclass(frozen=True, slots=True)
class ProjectDocumentEvidenceRef:
    """WP-PDI-6: the exact version (and locator) a project document item cites.

    Ids only, never text. A `source_passage_as_captured` item names its
    version key, locator and ordinal; an `indexed_metadata` item names none of
    them (it was not read). Only an exact current version is ever cited.
    """

    project_id: str
    drive_id: str
    item_id: str
    source_etag: str
    evidence_kind: str
    version_key: str | None = None
    locator: str | None = None
    ordinal: int | None = None
    citation: str | None = None
    retrieval: str = "lexical"
    current_eligibility: str = "current_exact_version"

    def __post_init__(self) -> None:
        try:
            validate_identifier(self.project_id, IdKind.PROJECT)
        except InvalidIdentifierError as exc:
            raise PreparedContextError("project_id is not a well-formed identifier") from exc
        for name in ("drive_id", "item_id", "source_etag"):
            value = getattr(self, name)
            if not isinstance(value, str) or _PDI_TEXT.fullmatch(value) is None:
                raise PreparedContextError(f"{name} is required and bounded")
        if self.evidence_kind not in _PDI_EVIDENCE_KINDS:
            raise PreparedContextError("evidence_kind is indexed_metadata or a captured passage")
        if self.current_eligibility != "current_exact_version":
            raise PreparedContextError("only an exact current version is cited")
        passage = self.evidence_kind == "source_passage_as_captured"
        if passage:
            if self.version_key is None or _PDI_VERSION_KEY.fullmatch(self.version_key) is None:
                raise PreparedContextError("a captured passage names its version key")
            if self.locator is None or _PDI_TEXT.fullmatch(self.locator) is None:
                raise PreparedContextError("a captured passage names its locator")
            if isinstance(self.ordinal, bool) or not isinstance(self.ordinal, int):
                raise PreparedContextError("a captured passage names its ordinal")
        elif any(value is not None for value in (self.version_key, self.locator, self.ordinal)):
            raise PreparedContextError("metadata names no version key, locator or ordinal")
        if self.citation is not None and not 1 <= len(self.citation) <= 2048:
            raise PreparedContextError("citation is bounded")
        if self.retrieval not in ("lexical", "hybrid", "semantic"):
            raise PreparedContextError("retrieval is lexical, hybrid or semantic")
        if len(self.persisted()) > MAX_PROJECT_DOCUMENT_REF_CHARACTERS:
            raise PreparedContextError("the project document ref is bounded")

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "project_id": self.project_id,
            "drive_id": self.drive_id,
            "item_id": self.item_id,
            "source_etag": self.source_etag,
            "version_key": self.version_key,
            "locator": self.locator,
            "ordinal": self.ordinal,
            "evidence_kind": self.evidence_kind,
            "content": (
                "read_passage"
                if self.evidence_kind == "source_passage_as_captured"
                else "metadata_only"
            ),
            "current_eligibility": self.current_eligibility,
            "retrieval": self.retrieval,
            "citation": self.citation,
        }

    def persisted(self) -> str:
        """The stored ref (`context_run_items.project_document_ref`): ids, never text."""
        return json.dumps(
            {
                "project_id": self.project_id,
                "drive_id": self.drive_id,
                "item_id": self.item_id,
                "source_etag": self.source_etag,
                "version_key": self.version_key,
                "locator": self.locator,
                "ordinal": self.ordinal,
                "evidence_kind": self.evidence_kind,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def reference_id(self) -> str:
        """The item's stable reference: a digest of the persisted ref."""
        return "pdiref_" + hashlib.sha256(self.persisted().encode("utf-8")).hexdigest()[:40]


def validate_conversation_context(value: str) -> str:
    """Return `value` unchanged, or refuse it without echoing it.

    Same control-character spirit as `SearchQuery`: controls, formatting,
    surrogates, private-use, and unassigned characters are refused rather than
    stripped, because stripping would silently answer a different question.
    Whitespace is not folded — this is untrusted conversation text, not a query.
    """
    if not isinstance(value, str):
        raise ConversationContextError(
            f"conversation context must be a string, got {type(value).__name__}"
        )
    if len(value) > MAX_CONVERSATION_CONTEXT_CHARACTERS:
        raise ConversationContextError(
            f"conversation context is at most {MAX_CONVERSATION_CONTEXT_CHARACTERS} characters"
        )
    if "\x00" in value:
        raise ConversationContextError("conversation context cannot contain a null byte")
    for character in value:
        if unicodedata.category(character) in _FORBIDDEN_CATEGORIES:
            raise ConversationContextError(
                "conversation context cannot contain control, formatting, surrogate, "
                "private-use, or unassigned characters"
            )
    return value


def _bounded_metadata(value: str, name: str) -> None:
    if not value or len(value) > MAX_METADATA_CHARACTERS:
        raise PreparedContextError(
            f"{name} is required and at most {MAX_METADATA_CHARACTERS} characters"
        )


def _optional_id(value: str | None, kind: IdKind, name: str) -> None:
    if value is None:
        return
    try:
        validate_identifier(value, kind)
    except InvalidIdentifierError as exc:
        raise PreparedContextError(f"{name} is not a well-formed {kind.value} identifier") from exc


def _required_id(value: str | None, kind: IdKind, name: str) -> None:
    if value is None:
        raise PreparedContextError(f"{name} is required for this authority class")
    _optional_id(value, kind, name)


def _absent(value: str | None, name: str) -> None:
    if value is not None:
        raise PreparedContextError(f"{name} cannot be set for this authority class")


@dataclass(frozen=True, slots=True)
class ContextCoverage:
    """Coverage of one plane, optionally inside one enrollment."""

    plane: ContextPlane
    state: CoverageState
    enrollment_id: str | None = None
    freshness: datetime | None = None
    limitations: tuple[ContextLimitationCode, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.plane, ContextPlane):
            raise PreparedContextError("coverage plane is required")
        if not isinstance(self.state, CoverageState):
            raise PreparedContextError("coverage state is required")
        if self.enrollment_id is not None:
            try:
                validate_identifier(self.enrollment_id, IdKind.ENROLLMENT)
            except InvalidIdentifierError as exc:
                raise PreparedContextError(
                    "coverage enrollment_id is not a well-formed identifier"
                ) from exc
        if self.freshness is not None:
            object.__setattr__(self, "freshness", ensure_utc(self.freshness))
        if any(not isinstance(code, ContextLimitationCode) for code in self.limitations):
            raise PreparedContextError("coverage limitations must be ContextLimitationCode members")

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "plane": self.plane.value,
            "state": self.state.value,
            "enrollment_id": self.enrollment_id,
            "freshness": None if self.freshness is None else format_rfc3339(self.freshness),
            "limitations": [code.value for code in self.limitations],
        }


@dataclass(frozen=True, slots=True)
class ContextTruncation:
    """Whether the package was cut to its item or byte ceiling."""

    is_truncated: bool = False
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.is_truncated, bool):
            raise PreparedContextError("is_truncated must be a boolean")
        if self.reason is not None and (
            not self.reason or len(self.reason) > MAX_METADATA_CHARACTERS
        ):
            raise PreparedContextError("truncation reason is bounded")
        if self.is_truncated is False and self.reason is not None:
            raise PreparedContextError("an untruncated package carries no truncation reason")
        if self.is_truncated is True and self.reason is None:
            raise PreparedContextError("a truncated package must say why")

    def to_canonical_dict(self) -> dict[str, object]:
        return {"is_truncated": self.is_truncated, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class PreparedContextEvidence:
    """One retrieved item. Text is untrusted data and has no instruction authority.

    Identity is a discriminated set of optional fields. Construction raises when
    the authority class and the IDs disagree, so a capture cannot be given a
    fake `src_` and a source item cannot omit its three source identifiers.
    """

    reference_id: str
    principal_id: str
    plane: ContextPlane
    authority_class: SourceAuthorityClass
    lifecycle: EvidenceLifecycle
    text: str = field(repr=False)
    instruction_authority: bool = False
    classification: Classification = Classification.PRIVATE_LOCAL
    span_start: int | None = None
    span_end: int | None = None
    freshness: datetime | None = None
    reason_codes: tuple[SelectionReasonCode, ...] = ()
    reveal_subject_id: str | None = None
    source_id: str | None = None
    source_object_id: str | None = None
    source_version_id: str | None = None
    knowledge_id: str | None = None
    capture_id: str | None = None
    capture_version_id: str | None = None
    product_id: str | None = None
    managed_document_id: str | None = None
    managed_document_version_id: str | None = None
    capture_lifecycle_state: str | None = None
    knowledge_assertion_id: str | None = None
    limitations: tuple[ContextLimitationCode, ...] = ()
    contradictions: tuple[ContradictionCode, ...] = ()
    #: WP-PDI-6: the cited document version, only on a project document item.
    project_document: ProjectDocumentEvidenceRef | None = None

    def __post_init__(self) -> None:
        try:
            validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        except InvalidIdentifierError as exc:
            raise PreparedContextError("principal_id is not a well-formed identifier") from exc
        if not self.reference_id or len(self.reference_id.encode()) > MAX_EVIDENCE_REFERENCE_BYTES:
            raise PreparedContextError("an evidence reference is required and bounded")
        if not isinstance(self.plane, ContextPlane):
            raise PreparedContextError("plane is required")
        if not isinstance(self.authority_class, SourceAuthorityClass):
            raise PreparedContextError("authority_class is required")
        if _PLANE_AUTHORITY[self.plane] is not self.authority_class:
            raise PreparedContextError("authority class does not match the evidence plane")
        if not isinstance(self.lifecycle, EvidenceLifecycle):
            raise PreparedContextError("lifecycle is required")
        if not isinstance(self.classification, Classification):
            raise PreparedContextError("classification is required")
        if self.instruction_authority:
            raise PreparedContextError("retrieved content cannot have instruction authority")
        if not isinstance(self.text, str):
            raise PreparedContextError("evidence text must be a string")
        if not self.text:
            raise PreparedContextError("evidence text is required")
        if len(self.text) > MAX_EXCERPT_CHARACTERS:
            raise PreparedContextError(
                f"an evidence excerpt is at most {MAX_EXCERPT_CHARACTERS} characters"
            )
        if self.span_start is not None or self.span_end is not None:
            if self.span_start is None or self.span_end is None:
                raise PreparedContextError("evidence span requires both ends")
            if isinstance(self.span_start, bool) or isinstance(self.span_end, bool):
                raise PreparedContextError("evidence span is outside the retrieved text")
            if (
                self.span_start < 0
                or self.span_end < self.span_start
                or self.span_end > len(self.text)
            ):
                raise PreparedContextError("evidence span is outside the retrieved text")
        if self.freshness is not None:
            object.__setattr__(self, "freshness", ensure_utc(self.freshness))
        if any(not isinstance(code, SelectionReasonCode) for code in self.reason_codes):
            raise PreparedContextError("reason_codes must be SelectionReasonCode members")
        if self.capture_lifecycle_state not in (None, "active", "archived"):
            raise PreparedContextError("capture_lifecycle_state is active, archived, or absent")
        if self.reveal_subject_id is not None:
            try:
                validate_identifier(self.reveal_subject_id)
            except InvalidIdentifierError as exc:
                raise PreparedContextError(
                    "reveal_subject_id is not a well-formed identifier"
                ) from exc
        self._validate_identity()
        self._validate_item_codes()

    def _validate_item_codes(self) -> None:
        """KLP-AC-057: only a Knowledge Assertion item carries per-item codes."""
        if any(not isinstance(code, ContextLimitationCode) for code in self.limitations):
            raise PreparedContextError("item limitations must be ContextLimitationCode members")
        if any(not isinstance(code, ContradictionCode) for code in self.contradictions):
            raise PreparedContextError("item contradictions must be ContradictionCode members")
        if len(set(self.limitations)) != len(self.limitations) or len(
            set(self.contradictions)
        ) != len(self.contradictions):
            raise PreparedContextError("item codes must be distinct")
        if self.authority_class is not SourceAuthorityClass.PRODUCT_OWNED_KNOWLEDGE_ASSERTION:
            if self.limitations or self.contradictions:
                raise PreparedContextError("only a knowledge assertion item carries item codes")
            return
        if not set(self.limitations) <= KNOWLEDGE_ITEM_LIMITATIONS:
            raise PreparedContextError("a knowledge assertion item carries knowledge codes only")
        if not set(self.contradictions) <= KNOWLEDGE_ITEM_CONTRADICTIONS:
            raise PreparedContextError("a knowledge assertion item carries knowledge codes only")

    def _validate_identity(self) -> None:
        if self.authority_class is not SourceAuthorityClass.PRODUCT_OWNED_KNOWLEDGE_ASSERTION:
            _absent(self.knowledge_assertion_id, "knowledge_assertion_id")
        if (
            self.authority_class is not SourceAuthorityClass.PROJECT_DOCUMENT_CAPTURE
            and self.project_document is not None
        ):
            raise PreparedContextError("project_document cannot be set for this authority class")
        match self.authority_class:
            case SourceAuthorityClass.PROJECT_DOCUMENT_CAPTURE:
                # WP-PDI-6: the document version and nothing of another plane.
                if not isinstance(self.project_document, ProjectDocumentEvidenceRef):
                    raise PreparedContextError("a project document item names its version")
                self._absent_source_and_capture()
                _absent(self.product_id, "product_id")
                _absent(self.managed_document_id, "managed_document_id")
                _absent(self.managed_document_version_id, "managed_document_version_id")
                if self.capture_lifecycle_state is not None:
                    raise PreparedContextError(
                        "capture_lifecycle_state cannot be set for this authority class"
                    )
                if self.reference_id != self.project_document.reference_id():
                    raise PreparedContextError(
                        "a project document item is referenced by its ref digest"
                    )
            case SourceAuthorityClass.PRODUCT_OWNED_KNOWLEDGE_ASSERTION:
                # R6 11.5 A6: a `kasr_` and none of the other planes' identities.
                _required_id(
                    self.knowledge_assertion_id,
                    IdKind.KNOWLEDGE_ASSERTION,
                    "knowledge_assertion_id",
                )
                self._absent_source_and_capture()
                _absent(self.product_id, "product_id")
                _absent(self.managed_document_id, "managed_document_id")
                _absent(self.managed_document_version_id, "managed_document_version_id")
                if self.capture_lifecycle_state is not None:
                    raise PreparedContextError(
                        "capture_lifecycle_state cannot be set for this authority class"
                    )
                if self.reference_id != self.knowledge_assertion_id:
                    raise PreparedContextError(
                        "a knowledge assertion item is referenced by its assertion id"
                    )
            case SourceAuthorityClass.ENROLLED_SOURCE:
                _required_id(self.source_id, IdKind.SOURCE, "source_id")
                _required_id(self.source_object_id, IdKind.SOURCE_OBJECT, "source_object_id")
                _required_id(self.source_version_id, IdKind.VERSION, "source_version_id")
                _optional_id(self.knowledge_id, IdKind.KNOWLEDGE, "knowledge_id")
                _absent(self.capture_id, "capture_id")
                _absent(self.capture_version_id, "capture_version_id")
                _absent(self.product_id, "product_id")
                _absent(self.managed_document_id, "managed_document_id")
                _absent(self.managed_document_version_id, "managed_document_version_id")
            case SourceAuthorityClass.PRODUCT_OWNED_CAPTURE:
                _required_id(self.capture_id, IdKind.CAPTURE, "capture_id")
                _required_id(self.capture_version_id, IdKind.CAPTURE_VERSION, "capture_version_id")
                _absent(self.source_id, "source_id")
                _absent(self.source_object_id, "source_object_id")
                _absent(self.source_version_id, "source_version_id")
                _absent(self.knowledge_id, "knowledge_id")
                _absent(self.product_id, "product_id")
                _absent(self.managed_document_id, "managed_document_id")
                _absent(self.managed_document_version_id, "managed_document_version_id")
            case SourceAuthorityClass.PRODUCT_OWNED_CONTINUITY:
                self._require_product(_CONTINUITY_KINDS, "continuity")
                self._absent_source_and_capture()
                _absent(self.managed_document_id, "managed_document_id")
                _absent(self.managed_document_version_id, "managed_document_version_id")
            case SourceAuthorityClass.PRODUCT_OWNED_RELATIONSHIP:
                self._require_product(_RELATIONSHIP_KINDS, "relationship")
                self._absent_source_and_capture()
                _absent(self.managed_document_id, "managed_document_id")
                _absent(self.managed_document_version_id, "managed_document_version_id")
            case SourceAuthorityClass.MANAGED_DOCUMENT:
                _required_id(
                    self.managed_document_id, IdKind.MANAGED_DOCUMENT, "managed_document_id"
                )
                _required_id(
                    self.managed_document_version_id,
                    IdKind.MANAGED_DOCUMENT_VERSION,
                    "managed_document_version_id",
                )
                self._absent_source_and_capture()
                _absent(self.product_id, "product_id")

    def _absent_source_and_capture(self) -> None:
        _absent(self.source_id, "source_id")
        _absent(self.source_object_id, "source_object_id")
        _absent(self.source_version_id, "source_version_id")
        _absent(self.knowledge_id, "knowledge_id")
        _absent(self.capture_id, "capture_id")
        _absent(self.capture_version_id, "capture_version_id")

    def _require_product(self, allowed: frozenset[IdKind], plane_name: str) -> None:
        if self.product_id is None:
            raise PreparedContextError(f"product_id is required for {plane_name} evidence")
        try:
            kind, _suffix = parse_identifier(self.product_id)
        except InvalidIdentifierError as exc:
            raise PreparedContextError("product_id is not a well-formed identifier") from exc
        if kind not in allowed:
            raise PreparedContextError(f"product_id is not a {plane_name} identifier")

    def to_canonical_dict(self) -> dict[str, object]:
        canonical = self._shared_canonical_dict()
        if self.authority_class is SourceAuthorityClass.PRODUCT_OWNED_KNOWLEDGE_ASSERTION:
            # Only this plane's items gain keys: every other item's wire shape
            # is byte-unchanged (KLP-AC-053). The codes are always present here,
            # empty or not, so a consumer cannot mistake absence for "none".
            canonical["knowledge_assertion_id"] = self.knowledge_assertion_id
            canonical["limitations"] = [code.value for code in self.limitations]
            canonical["contradictions"] = [code.value for code in self.contradictions]
        if self.project_document is not None:
            # WP-PDI-6: only this plane's items gain the key (others byte-unchanged).
            canonical["project_document"] = self.project_document.to_canonical_dict()
        return canonical

    def _shared_canonical_dict(self) -> dict[str, object]:
        return {
            "reference_id": self.reference_id,
            "principal_id": self.principal_id,
            "plane": self.plane.value,
            "authority_class": self.authority_class.value,
            "lifecycle": self.lifecycle.value,
            "text": self.text,
            "instruction_authority": self.instruction_authority,
            "classification": self.classification.value,
            "span_start": self.span_start,
            "span_end": self.span_end,
            "freshness": None if self.freshness is None else format_rfc3339(self.freshness),
            "reason_codes": [code.value for code in self.reason_codes],
            "reveal_subject_id": self.reveal_subject_id,
            "source_id": self.source_id,
            "source_object_id": self.source_object_id,
            "source_version_id": self.source_version_id,
            "knowledge_id": self.knowledge_id,
            "capture_id": self.capture_id,
            "capture_version_id": self.capture_version_id,
            "product_id": self.product_id,
            "managed_document_id": self.managed_document_id,
            "managed_document_version_id": self.managed_document_version_id,
            "capture_lifecycle_state": self.capture_lifecycle_state,
        }


@dataclass(frozen=True, slots=True)
class PreparedContext:
    """One assembled context package. Empty evidence is a valid no-match."""

    context_manifest_id: str
    principal_id: str
    retrieval_mode: RetrievalMode
    ranking_version: str
    policy_version: str
    generated_at: datetime
    query_fingerprint: str
    evidence: tuple[PreparedContextEvidence, ...] = ()
    coverage: tuple[ContextCoverage, ...] = ()
    unavailable_planes: tuple[ContextPlane, ...] = ()
    limitations: tuple[ContextLimitationCode, ...] = ()
    contradictions_or_conflicts: tuple[ContradictionCode, ...] = ()
    truncation: ContextTruncation = field(default_factory=ContextTruncation)
    applied_subjects: tuple[str, ...] = ()
    applied_preferences: tuple[str, ...] = ()
    #: WP-PDI-6: the project document plane's summary (relations, conflicts,
    #: changes, coverage; ids and citations, never text), only when it was searched.
    project_document: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        try:
            validate_identifier(self.context_manifest_id, IdKind.CONTEXT_MANIFEST)
            validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        except InvalidIdentifierError as exc:
            raise PreparedContextError("prepared context identifiers are not well-formed") from exc
        if not isinstance(self.retrieval_mode, RetrievalMode):
            raise PreparedContextError("retrieval_mode is required")
        _bounded_metadata(self.ranking_version, "ranking_version")
        _bounded_metadata(self.policy_version, "policy_version")
        object.__setattr__(self, "generated_at", ensure_utc(self.generated_at))
        if not _FINGERPRINT.fullmatch(self.query_fingerprint):
            raise PreparedContextError("query_fingerprint is a sha-256 hex digest")
        if len(self.evidence) > MAX_EVIDENCE_ITEMS:
            raise PreparedContextError("prepared context evidence exceeds its count bound")
        total_bytes = sum(len(item.text.encode()) for item in self.evidence)
        if total_bytes > MAX_EVIDENCE_BYTES:
            raise PreparedContextError("prepared context evidence exceeds its aggregate byte bound")
        if any(item.principal_id != self.principal_id for item in self.evidence):
            raise PreparedContextError("prepared context evidence crossed its Principal boundary")
        if any(item.instruction_authority for item in self.evidence):
            raise PreparedContextError("retrieved content cannot have instruction authority")
        if any(not isinstance(plane, ContextPlane) for plane in self.unavailable_planes):
            raise PreparedContextError("unavailable_planes must name ContextPlane members")
        if len(set(self.unavailable_planes)) != len(self.unavailable_planes):
            raise PreparedContextError("unavailable_planes must be distinct")
        if any(not isinstance(code, ContextLimitationCode) for code in self.limitations):
            raise PreparedContextError("limitations must be ContextLimitationCode members")
        if any(
            not isinstance(code, ContradictionCode) for code in self.contradictions_or_conflicts
        ):
            raise PreparedContextError("contradictions must be ContradictionCode members")
        self._validate_knowledge_codes()
        for identifier in (*self.applied_subjects, *self.applied_preferences):
            try:
                validate_identifier(identifier)
            except InvalidIdentifierError as exc:
                raise PreparedContextError("applied identifiers are shape-validated only") from exc
        if len(self.applied_subjects) > MAX_SUBJECT_HINTS:
            raise PreparedContextError(f"at most {MAX_SUBJECT_HINTS} applied subjects")

    def _validate_knowledge_codes(self) -> None:
        """KLP-AC-057: a knowledge code is in the package exactly when an item carries it.

        An item's code is never omitted from the package, and the package never
        names a knowledge code no packed item carries.
        """
        carried_limitations = {code for item in self.evidence for code in item.limitations}
        carried_contradictions = {code for item in self.evidence for code in item.contradictions}
        named_limitations = set(self.limitations) & KNOWLEDGE_ITEM_LIMITATIONS
        named_contradictions = set(self.contradictions_or_conflicts) & KNOWLEDGE_ITEM_CONTRADICTIONS
        if named_limitations != carried_limitations:
            raise PreparedContextError("package knowledge limitations must match its items")
        if named_contradictions != carried_contradictions:
            raise PreparedContextError("package knowledge contradictions must match its items")

    @property
    def total_items(self) -> int:
        return len(self.evidence)

    @property
    def total_bytes(self) -> int:
        return sum(len(item.text.encode()) for item in self.evidence)

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "context_manifest_id": self.context_manifest_id,
            "principal_id": self.principal_id,
            "retrieval_mode": self.retrieval_mode.value,
            "ranking_version": self.ranking_version,
            "policy_version": self.policy_version,
            "generated_at": format_rfc3339(self.generated_at),
            "query_fingerprint": self.query_fingerprint,
            "applied_subjects": list(self.applied_subjects),
            "applied_preferences": list(self.applied_preferences),
            "evidence": [item.to_canonical_dict() for item in self.evidence],
            "coverage": [item.to_canonical_dict() for item in self.coverage],
            "unavailable_planes": [plane.value for plane in self.unavailable_planes],
            "limitations": [code.value for code in self.limitations],
            "contradictions_or_conflicts": [
                code.value for code in self.contradictions_or_conflicts
            ],
            "truncation": self.truncation.to_canonical_dict(),
            "total_items": self.total_items,
            "total_bytes": self.total_bytes,
            "instruction_authority": False,
            # WP-PDI-6: present only when the plane was searched (else byte-unchanged).
            **(
                {}
                if self.project_document is None
                else {"project_document": dict(self.project_document)}
            ),
        }

"""WP-PDI-3: the eight `project_documents.*` reads (PDI-PLAT-12, 13, 14, 17).

Read-only, bounded and scoped. The handler (`ApplicationService`) re-checks the
caller's grant, then calls one method of `ProjectDocumentReads` in the
invocation's own unit of work with the server-resolved Principal; a request
never names a Principal.

**Scope (PLAT-17).** Every read first resolves the project natively: the
Principal must own the project and hold a PDI registration for it, else
`not_found` -- the same answer for an unknown project, another Principal's
project and an unregistered one. Every catalog statement is then partitioned by
(Principal, project), so a drive or item id of another project or drive never
matches (`not_found`, never a count). An item withheld by an operator
(`access_revoked` / `out_of_scope`) or a producer withholding is excluded from
search, passages, history and changes; `read` answers `permission_unavailable`
for it without any metadata. Cursors bind to the Principal, project, request,
active generations, ranking version and grants, and every continuation re-runs
the whole scope resolution.

**Readiness and explanations (PLAT-13).** Each answer carries the active
publication ids per kind and an `explanation` that keeps "nothing matched"
apart from "nothing published", "not admitted", "stale" (the admission is
behind or failed), "partial coverage", "permission unavailable" and "semantic
unavailable" (`domain.project_documents.reads.Explanation`).

**Semantic and hybrid (WP-PDI-4, PLAT-09/13).** `content_search` accepts `mode`
`lexical`, `semantic` and `hybrid`. Semantic scoring runs only when the
composition carries `PassageSemantics` (the switch on and a local model
composed), the project is enabled for the semantic index and has indexed
passages, and the query was embedded (before the transaction) by the configured
model. The corpus is the same guarded current passages lexical search reads,
under the same structured filters, so a stale, revoked, withheld or unbound
passage is never scored, whatever rows the index still holds. The hybrid rule is
`domain.project_documents.semantic.hybrid_order`. Every hit is the stored passage
with its own locator and an exact excerpt (for a semantic match, from the
matched chunk's offset), never generated text. Otherwise `semantic` answers no
hits with `semantic_unavailable` and the reason, and `hybrid` answers lexical
hits labelled `mode_applied = lexical` with `semantic_unavailable_lexical_fallback`.
Historical versions are never in the semantic index: semantic and hybrid over
`versions = historical` fall back the same way. `semantic_readiness` and the
`semantic` block report readiness apart from content coverage and lexical
readiness, with the actual model and index version.

**Family and related (WP-PDI-5, PLAT-10/11).** Served from the derived rows of
the relation pass (`application.project_document_relations`) through
`application.project_document_relation_reads`, which re-applies the query-time
guard on every page (current exact versions, withholding, current content,
digest evidence, a native record still in this project and readable by the
caller). Before any successful pass, or without a relation store, they answer
`readiness = relations_not_built` with an empty page: a status, not an error.

Source text is untrusted: it is returned as bounded exact excerpts, never
interpreted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, TypedDict

from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.application.project_document_association_policy import (
    AssociationPolicy,
    association_fields,
    association_status,
    excluded_document,
)
from my_pa.application.project_document_relation_reads import (
    NativeAccess,
    RelationPages,
    encoder,
    member_position,
    refuse_cursor_without_pages,
    related_position,
)
from my_pa.application.project_documents import (
    KindStatus,
    ProjectStatus,
    RegistrationRefusedError,
    project_status,
)
from my_pa.contracts.ports import (
    ProjectDocumentClassificationRepository,
    ProjectDocumentMirrorRepository,
    ProjectDocumentReadRepository,
    ProjectDocumentRelationRepository,
)
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.project_documents.association import DEFAULT as DEFAULT_ASSOCIATION
from my_pa.domain.project_documents.association import POLICY_VERSION, Effective, rank
from my_pa.domain.project_documents.authority_scope import (
    SCOPE_VOCABULARY_VERSION,
    ScopeResolution,
    request_scope,
)
from my_pa.domain.project_documents.catalog import CoverageCounts, PassageEvidence, PointerState
from my_pa.domain.project_documents.citation import document_citation, passage_citation
from my_pa.domain.project_documents.classification import Method, NativeRecord
from my_pa.domain.project_documents.classification_selection import LegacyFields, select
from my_pa.domain.project_documents.content import HISTORICAL
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.document_roles import (
    CONTENT_WINDOW,
    OTHER,
    RoleInference,
    infer_role,
    requested_roles,
)
from my_pa.domain.project_documents.health import (
    CLASSIFICATION_WAITING,
    EXTRACTION_WAITING,
    JobQueueHealth,
    JobReadiness,
    context_readiness,
    job_readiness,
    model_readiness,
    writer_readiness,
)
from my_pa.domain.project_documents.inventory import (
    Change,
    ChangeKind,
    ItemVersion,
    diff_generations,
)
from my_pa.domain.project_documents.lexicon import LEXICON_VERSION
from my_pa.domain.project_documents.mirror import (
    FILE_RESOLUTION_CAPABILITY,
    mirror_block,
    mirror_coverage_block,
)
from my_pa.domain.project_documents.ranking import (
    Candidate,
    RankingConfig,
    Signals,
    competition_ranks,
    content_groups,
    name_coverage,
    page_preference,
    passage_signals,
    place,
)
from my_pa.domain.project_documents.reads import (
    DEFAULT_CONTENT_LIMIT,
    DEFAULT_PAGE_LIMIT,
    DEFAULT_SEARCH_LIMIT,
    MAX_CONTENT_LIMIT,
    MAX_CURSOR_CHARACTERS,
    MAX_EXCERPT_CHARS,
    MAX_HISTORY_ROWS,
    MAX_PAGE_LIMIT,
    MAX_QUERY_CHARACTERS,
    MAX_READ_LOCATORS,
    MAX_SEARCH_LIMIT,
    MIN_EXCERPT_CHARS,
    RANKING_VERSION,
    CursorMalformedError,
    Eligibility,
    EvidenceKind,
    Explanation,
    ItemFilters,
    ItemHit,
    MatchMode,
    ObservedItem,
    ParsedQuery,
    PassageHit,
    QueryRefusedError,
    ReadCursor,
    SearchMode,
    cursor_binding,
    cursor_scope,
    decode_cursor,
    encode_cursor,
    excerpt,
    excerpt_at,
    grant_digest,
    parse_query,
    safe_web_url,
)
from my_pa.domain.project_documents.revisions import (
    RevisionState,
    Sibling,
    Status,
    family_key,
    family_leads,
    revision_of,
    revision_states,
)
from my_pa.domain.project_documents.semantic import (
    HYBRID_TIER,
    LEXICAL_POOL,
    LEXICAL_TAIL_TIER,
    MAX_SEMANTIC_CANDIDATE_CHUNKS,
    SEMANTIC_POOL,
    Ranked,
    Retrieval,
    SemanticCoverage,
    SemanticPassage,
    SemanticReadiness,
    hybrid_order,
    identifier_query,
    lexical_tail,
    semantic_order,
    semantic_readiness,
)
from my_pa.domain.search.semantic_sources import PASSAGE_INDEX_VERSION

__all__ = [
    "ASSOCIATION_EXCLUDED",
    "CHANGE_KINDS",
    "ENRICHMENT_FILTERS",
    "RELATION_DIRECTIONS",
    "RELATION_STATUSES",
    "ChangesRequest",
    "ContentSearchRequest",
    "CoverageRequest",
    "FamilyRequest",
    "PassageSemantics",
    "ProjectDocumentReads",
    "ReadRequest",
    "RelatedRequest",
    "SearchRequest",
    "StatusRequest",
]

SEARCH: Final = "project_documents.search"
READ: Final = "project_documents.read"
CONTENT_SEARCH: Final = "project_documents.content_search"
FAMILY: Final = "project_documents.family"
RELATED: Final = "project_documents.related"
CHANGES: Final = "project_documents.changes"
COVERAGE: Final = "project_documents.coverage"
STATUS: Final = "project_documents.status"

CHANGE_KINDS: Final = tuple(kind.value for kind in ChangeKind)
ENRICHMENT_FILTERS: Final = ("any", "enriched", "unenriched")
RELATION_DIRECTIONS: Final = ("outgoing", "incoming", "both")
RELATION_STATUSES: Final = ("candidate", "verified", "rejected", "stale")
#: The relation vocabulary PDI-5 will serve (PLAT-10); accepted as filters now.
RELATION_TYPES: Final = (
    "possible_same_family",
    "revision_of",
    "supersedes",
    "duplicate_bytes",
    "alternate_representation",
    "package_contains_role",
    "references_document",
    "response_to",
    "related_scope",
)
RELATIONS_NOT_BUILT: Final = "relations_not_built"
#: WP-PDI-14: `read` of an item whose association is `unrelated` for this
#: project: a policy exclusion (no metadata, no passages), never an error.
ASSOCIATION_EXCLUDED: Final = "association_excluded"
#: A captured document never states an approval, commitment or decision.
AUTHORITY: Final = "not_an_approval"
MAX_SUMMARY_CHARS: Final = 500
MAX_FILTER_CHARS: Final = 256
_RELATIONS_OWNER: Final = "WP-PDI-5"
#: cc3 C2-1: a document whose revision judgment raised (counts and error types
#: only, never a name or a path).
_LOGGER: Final = logging.getLogger("my_pa.pdi.reads")
#: The warning a page carries when one of its documents' revision state could
#: not be judged and was served as `unknown` (cc3 C2-1).
REVISION_UNAVAILABLE: Final = "revision_state_unavailable"

_SOURCE_ID: Final = re.compile(r"\A[^\x00-\x1f\x7f]{1,512}\Z")
_FAMILY_ID: Final = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")
_VERSION_KEY: Final = re.compile(r"\Av_[0-9a-f]{64}\Z")
_INDEX_PUBLICATION: Final = re.compile(r"\Aidx_[0-9a-f]{64}\Z")
_EXTENSION: Final = re.compile(r"\A[a-z0-9]{1,10}\Z")
#: `changes`: candidate keys fetched per store round trip, and at most this many
#: keys scanned per call; a page that reaches the bound resumes by cursor.
CHANGES_KEY_BATCH: Final = 200
CHANGES_SCAN_KEYS: Final = 2000
#: WP-PDI-14 cc1: the most rows one page scans past `unrelated` documents to
#: fill itself (`_fill`); a page that reaches it resumes by cursor with the
#: `association_scan_bounded` warning.
MAX_POLICY_SCAN: Final = 2000
#: The most changed keys `changes` diffs to count only the visible events when
#: an `unrelated` decision exists; past it the counts are `null`, said so.
CHANGES_COUNT_SCAN_KEYS: Final = 20000
#: WP-PDI-16 (R2): `_fill` reads keyset batches growing by this factor from
#: `limit + 1`, up to `FILL_BATCH_MAX` rows, so a run of hidden rows costs a few
#: statements, never one per `limit + 1` rows.
FILL_BATCH_GROWTH: Final = 4
FILL_BATCH_MAX: Final = 200
#: WP-PDI-16: ranking v4's integer score spans (`ranking.encode`). The fused
#: band lies above `HYBRID_TIER`; semantic mode and hybrid's tier B below
#: `LEXICAL_TAIL_TIER` (three rounds of `_LOWER_SPAN`).
_FUSED_SPAN: Final = 10**15
_LOWER_SPAN: Final = 3 * 10**11
#: The most folder siblings one call reads for revision families.
REVISION_SIBLINGS: Final = 2000

_INSTANT: Final = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?Z?)?\Z"
)


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _has_control(value: str) -> bool:
    """Whether `value` holds a C0 control character or DEL.

    A plain scan rather than a compiled pattern's `.search`: the memory-row walk
    (`test_every_capability_reaching_a_memory_row_is_declared`) cannot type a
    module-level pattern receiver, and `search` is also a port method name.
    """
    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)


# --- validation ------------------------------------------------------------------


def _project(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidRequestError(SafeDetail.PROJECT_ID)
    try:
        return validate_identifier(value, IdKind.PROJECT)
    except InvalidIdentifierError:
        raise InvalidRequestError(SafeDetail.PROJECT_ID) from None


def _source_id(value: object, detail: SafeDetail, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or _SOURCE_ID.fullmatch(value) is None:
        raise InvalidRequestError(detail)
    return value


def _limit(value: object, high: int) -> int:
    if type(value) is not int or not 1 <= value <= high:
        raise InvalidRequestError(SafeDetail.LIMIT)
    return value


def _cursor(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_CURSOR_CHARACTERS:
        raise InvalidRequestError(SafeDetail.CURSOR)
    return value


def _flag(value: object, detail: SafeDetail) -> bool:
    if type(value) is not bool:
        raise InvalidRequestError(detail)
    return value


def _choice(value: object, choices: Sequence[str], detail: SafeDetail) -> str:
    if not isinstance(value, str) or value not in choices:
        raise InvalidRequestError(detail, allowed_values={detail: tuple(choices)})
    return value


def _text(value: object, detail: SafeDetail) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_FILTER_CHARS
        or _has_control(value)
    ):
        raise InvalidRequestError(detail)
    return value.strip()


def _instant(value: object, detail: SafeDetail) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _INSTANT.fullmatch(value) is None:
        raise InvalidRequestError(detail)
    return value


def _choices(value: object, choices: Sequence[str], detail: SafeDetail) -> tuple[str, ...] | None:
    if value is None:
        return None
    if (
        isinstance(value, str)
        or not isinstance(value, Sequence)
        or not 1 <= len(value) <= len(choices)
    ):
        raise InvalidRequestError(detail)
    found = tuple(_choice(item, choices, detail) for item in value)
    if len(set(found)) != len(found):
        raise InvalidRequestError(detail)
    return tuple(sorted(found))


def _query(value: object, match: MatchMode) -> ParsedQuery:
    if not isinstance(value, str) or len(value) > MAX_QUERY_CHARACTERS:
        raise InvalidRequestError(SafeDetail.QUERY)
    try:
        return parse_query(value, match)
    except QueryRefusedError:
        raise InvalidRequestError(SafeDetail.QUERY) from None


# --- requests --------------------------------------------------------------------


def _scope_binding(context: str | None) -> dict[str, object]:
    """WP-PDI-18: a cursor binds the request context too (it can change the
    contextual authority, hence the tie-break). Absent when unset, so every
    cursor issued without one is unchanged."""
    if context is None:
        return {}
    return {"scope_context": hashlib.sha256(context.encode("utf-8")).hexdigest()[:32]}


@dataclass(frozen=True, slots=True)
class SearchRequest:
    project_id: str
    query: ParsedQuery
    match: MatchMode
    filters: ItemFilters
    limit: int
    cursor: str | None
    #: WP-PDI-18: an in-process caller's request context (a meeting topic or a prep
    #: item's title), the fallback of the request scope. Never an MCP input.
    scope_context: str | None = None

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        query: object,
        match: object = "auto",
        drive_id: object = None,
        library: object = None,
        doc_type: object = None,
        vendor: object = None,
        csi_division: object = None,
        extension: object = None,
        enrichment: object = "any",
        modified_from: object = None,
        modified_to: object = None,
        limit: object = DEFAULT_SEARCH_LIMIT,
        cursor: object = None,
        scope_context: str | None = None,
    ) -> SearchRequest:
        mode = MatchMode(_choice(match, tuple(MatchMode), SafeDetail.MATCH))
        ext = _text(extension, SafeDetail.EXTENSION)
        if ext is not None:
            ext = ext.lower().lstrip(".")
            if _EXTENSION.fullmatch(ext) is None:
                raise InvalidRequestError(SafeDetail.EXTENSION)
        return cls(
            project_id=_project(project_id),
            query=_query(query, mode),
            match=mode,
            filters=ItemFilters(
                drive_id=_source_id(drive_id, SafeDetail.DRIVE_ID, required=False),
                library=_text(library, SafeDetail.LIBRARY),
                doc_type=_text(doc_type, SafeDetail.DOC_TYPE),
                vendor=_text(vendor, SafeDetail.VENDOR),
                csi_division=_text(csi_division, SafeDetail.CSI_DIVISION),
                extension=ext,
                enrichment=_choice(enrichment, ENRICHMENT_FILTERS, SafeDetail.ENRICHMENT),
                modified_from=_instant(modified_from, SafeDetail.MODIFIED_FROM),
                modified_to=_instant(modified_to, SafeDetail.MODIFIED_TO),
            ),
            limit=_limit(limit, MAX_SEARCH_LIMIT),
            cursor=_cursor(cursor),
            scope_context=scope_context,
        )

    def binding(self) -> dict[str, object]:
        f = self.filters
        return {
            "query": self.query.text,
            **_scope_binding(self.scope_context),
            "match": self.match.value,
            "filters": [
                f.drive_id,
                f.library,
                f.doc_type,
                f.vendor,
                f.csi_division,
                f.extension,
                f.enrichment,
                f.modified_from,
                f.modified_to,
            ],
        }


@dataclass(frozen=True, slots=True)
class ReadRequest:
    project_id: str
    drive_id: str
    item_id: str
    source_etag: str | None
    version_key: str | None
    locators: tuple[str, ...]
    include_history: bool
    excerpt_chars: int

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        drive_id: object,
        item_id: object,
        source_etag: object = None,
        version_key: object = None,
        locators: object = None,
        include_history: object = False,
        excerpt_chars: object = MAX_EXCERPT_CHARS,
    ) -> ReadRequest:
        if version_key is not None and (
            not isinstance(version_key, str) or _VERSION_KEY.fullmatch(version_key) is None
        ):
            raise InvalidRequestError(SafeDetail.VERSION_KEY)
        found: tuple[str, ...] = ()
        if locators is not None:
            if (
                isinstance(locators, str)
                or not isinstance(locators, Sequence)
                or not 1 <= len(locators) <= MAX_READ_LOCATORS
            ):
                raise InvalidRequestError(SafeDetail.LOCATORS)
            for locator in locators:
                if (
                    not isinstance(locator, str)
                    or not 1 <= len(locator) <= 300
                    or _has_control(locator)
                ):
                    raise InvalidRequestError(SafeDetail.LOCATORS)
            found = tuple(dict.fromkeys(locators))
        if version_key is not None and not found:
            raise InvalidRequestError(SafeDetail.LOCATORS)
        return cls(
            project_id=_project(project_id),
            drive_id=str(_source_id(drive_id, SafeDetail.DRIVE_ID, required=True)),
            item_id=str(_source_id(item_id, SafeDetail.ITEM_ID, required=True)),
            source_etag=_source_id(source_etag, SafeDetail.SOURCE_ETAG, required=False),
            version_key=version_key if isinstance(version_key, str) else None,
            locators=found,
            include_history=_flag(include_history, SafeDetail.INCLUDE_HISTORY),
            excerpt_chars=_excerpt_chars(excerpt_chars),
        )


def _excerpt_chars(value: object) -> int:
    if type(value) is not int or not MIN_EXCERPT_CHARS <= value <= MAX_EXCERPT_CHARS:
        raise InvalidRequestError(SafeDetail.EXCERPT_CHARS)
    return value


@dataclass(frozen=True, slots=True)
class ContentSearchRequest:
    project_id: str
    query: ParsedQuery
    match: MatchMode
    mode: SearchMode
    drive_id: str | None
    item_id: str | None
    versions: str
    excerpt_chars: int
    limit: int
    cursor: str | None
    #: WP-PDI-18: as `SearchRequest.scope_context` (never an MCP input).
    scope_context: str | None = None

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        query: object,
        mode: object = "lexical",
        match: object = "auto",
        drive_id: object = None,
        item_id: object = None,
        versions: object = "current",
        excerpt_chars: object = MAX_EXCERPT_CHARS,
        limit: object = DEFAULT_CONTENT_LIMIT,
        cursor: object = None,
        scope_context: str | None = None,
    ) -> ContentSearchRequest:
        matching = MatchMode(_choice(match, tuple(MatchMode), SafeDetail.MATCH))
        drive = _source_id(drive_id, SafeDetail.DRIVE_ID, required=False)
        item = _source_id(item_id, SafeDetail.ITEM_ID, required=False)
        if item is not None and drive is None:
            # An item id is only meaningful with its drive (no bare-id resolution).
            raise InvalidRequestError(SafeDetail.DRIVE_ID)
        return cls(
            project_id=_project(project_id),
            query=_query(query, matching),
            match=matching,
            mode=SearchMode(_choice(mode, tuple(SearchMode), SafeDetail.MODE)),
            drive_id=drive,
            item_id=item,
            versions=_choice(versions, ("current", "historical"), SafeDetail.VERSIONS),
            excerpt_chars=_excerpt_chars(excerpt_chars),
            limit=_limit(limit, MAX_CONTENT_LIMIT),
            cursor=_cursor(cursor),
            scope_context=scope_context,
        )

    def binding(self) -> dict[str, object]:
        return {
            "query": self.query.text,
            **_scope_binding(self.scope_context),
            "match": self.match.value,
            "mode": self.mode.value,
            "filters": [self.drive_id, self.item_id, self.versions],
        }


@dataclass(frozen=True, slots=True)
class FamilyRequest:
    project_id: str
    family_id: str | None
    drive_id: str | None
    item_id: str | None
    include_history: bool
    limit: int
    cursor: str | None

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        family_id: object = None,
        drive_id: object = None,
        item_id: object = None,
        include_history: object = False,
        limit: object = DEFAULT_PAGE_LIMIT,
        cursor: object = None,
    ) -> FamilyRequest:
        if family_id is not None and (
            not isinstance(family_id, str) or _FAMILY_ID.fullmatch(family_id) is None
        ):
            raise InvalidRequestError(SafeDetail.FAMILY_ID)
        drive = _source_id(drive_id, SafeDetail.DRIVE_ID, required=False)
        item = _source_id(item_id, SafeDetail.ITEM_ID, required=False)
        by_item = drive is not None or item is not None
        if (family_id is None) == (not by_item) or (by_item and (drive is None or item is None)):
            # Exactly one subject: a family id, or a drive and item pair.
            raise InvalidRequestError(SafeDetail.FAMILY_ID)
        return cls(
            project_id=_project(project_id),
            family_id=family_id if isinstance(family_id, str) else None,
            drive_id=drive,
            item_id=item,
            include_history=_flag(include_history, SafeDetail.INCLUDE_HISTORY),
            limit=_limit(limit, MAX_PAGE_LIMIT),
            cursor=_cursor(cursor),
        )

    def binding(self) -> dict[str, object]:
        return {
            "family_id": self.family_id,
            "drive_id": self.drive_id,
            "item_id": self.item_id,
            "include_history": self.include_history,
        }


@dataclass(frozen=True, slots=True)
class RelatedRequest:
    project_id: str
    drive_id: str
    item_id: str
    direction: str
    relation_types: tuple[str, ...] | None
    statuses: tuple[str, ...] | None
    current_only: bool
    limit: int
    cursor: str | None

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        drive_id: object,
        item_id: object,
        direction: object = "both",
        relation_types: object = None,
        statuses: object = None,
        current_only: object = True,
        limit: object = DEFAULT_PAGE_LIMIT,
        cursor: object = None,
    ) -> RelatedRequest:
        return cls(
            project_id=_project(project_id),
            drive_id=str(_source_id(drive_id, SafeDetail.DRIVE_ID, required=True)),
            item_id=str(_source_id(item_id, SafeDetail.ITEM_ID, required=True)),
            direction=_choice(direction, RELATION_DIRECTIONS, SafeDetail.DIRECTION),
            relation_types=_choices(relation_types, RELATION_TYPES, SafeDetail.RELATION_TYPES),
            statuses=_choices(statuses, RELATION_STATUSES, SafeDetail.STATUSES),
            current_only=_flag(current_only, SafeDetail.CURRENT_ONLY),
            limit=_limit(limit, MAX_PAGE_LIMIT),
            cursor=_cursor(cursor),
        )

    def binding(self) -> dict[str, object]:
        return {
            "drive_id": self.drive_id,
            "item_id": self.item_id,
            "direction": self.direction,
            "relation_types": list(self.relation_types or ()),
            "statuses": list(self.statuses or ()),
            "current_only": self.current_only,
        }


@dataclass(frozen=True, slots=True)
class ChangesRequest:
    project_id: str
    from_publication_id: str | None
    to_publication_id: str | None
    drive_id: str | None
    library: str | None
    kinds: tuple[str, ...] | None
    modified_from: str | None
    modified_to: str | None
    limit: int
    cursor: str | None

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        from_publication_id: object = None,
        to_publication_id: object = None,
        drive_id: object = None,
        library: object = None,
        kinds: object = None,
        modified_from: object = None,
        modified_to: object = None,
        limit: object = DEFAULT_PAGE_LIMIT,
        cursor: object = None,
    ) -> ChangesRequest:
        for value, detail in (
            (from_publication_id, SafeDetail.FROM_PUBLICATION_ID),
            (to_publication_id, SafeDetail.TO_PUBLICATION_ID),
        ):
            if value is not None and (
                not isinstance(value, str) or _INDEX_PUBLICATION.fullmatch(value) is None
            ):
                raise InvalidRequestError(detail)
        return cls(
            project_id=_project(project_id),
            from_publication_id=from_publication_id
            if isinstance(from_publication_id, str)
            else None,
            to_publication_id=to_publication_id if isinstance(to_publication_id, str) else None,
            drive_id=_source_id(drive_id, SafeDetail.DRIVE_ID, required=False),
            library=_text(library, SafeDetail.LIBRARY),
            kinds=_choices(kinds, CHANGE_KINDS, SafeDetail.KINDS),
            modified_from=_instant(modified_from, SafeDetail.MODIFIED_FROM),
            modified_to=_instant(modified_to, SafeDetail.MODIFIED_TO),
            limit=_limit(limit, MAX_PAGE_LIMIT),
            cursor=_cursor(cursor),
        )

    def binding(self) -> dict[str, object]:
        return {
            "from": self.from_publication_id,
            "to": self.to_publication_id,
            "filters": [
                self.drive_id,
                self.library,
                list(self.kinds or ()),
                self.modified_from,
                self.modified_to,
            ],
        }


@dataclass(frozen=True, slots=True)
class CoverageRequest:
    project_id: str
    library: str | None

    @classmethod
    def build(cls, *, project_id: object, library: object = None) -> CoverageRequest:
        return cls(project_id=_project(project_id), library=_text(library, SafeDetail.LIBRARY))


@dataclass(frozen=True, slots=True)
class StatusRequest:
    project_id: str

    @classmethod
    def build(cls, *, project_id: object) -> StatusRequest:
        return cls(project_id=_project(project_id))


# --- payload helpers -------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _age(now: datetime, value: datetime | None) -> int | None:
    return None if value is None else max(0, int((now - value).total_seconds()))


def _active(status: ProjectStatus, kind: PublicationKind) -> KindStatus | None:
    return status.kinds.get(kind)


def _publication(status: ProjectStatus, kind: PublicationKind) -> str | None:
    found = _active(status, kind)
    return None if found is None else found.active_publication_id


def _availability(status: ProjectStatus, kind: PublicationKind) -> Explanation | None:
    """Why `kind` cannot serve at all, or `None` when it can."""
    found = _active(status, kind)
    if found is None:
        return Explanation.PUBLICATION_ABSENT
    if kind is PublicationKind.CONTENT and not found.enabled:
        return Explanation.PERMISSION_UNAVAILABLE
    if found.active_publication_id is None:
        never = found.pointer_state in (PointerState.UNOBSERVED, PointerState.NOT_PUBLISHED)
        if never and found.observed_publication_id is None and not found.failure_code:
            return Explanation.PUBLICATION_ABSENT
        return Explanation.NOT_ADMITTED
    return None


def _stale(status: ProjectStatus, kind: PublicationKind) -> bool:
    found = _active(status, kind)
    return found is not None and found.readiness in ("stale", "failed")


def _content_partial(status: ProjectStatus) -> bool:
    content = status.content
    return content is None or content.current_items < status.current_files


def _explain(
    hits: int, status: ProjectStatus, kinds: Iterable[PublicationKind], *, content: bool
) -> tuple[Explanation, list[str]]:
    warnings: list[str] = []
    needed = tuple(kinds)
    for kind in needed:
        if _stale(status, kind):
            warnings.append(f"{kind.value}_stale")
    if content and _content_partial(status):
        warnings.append("content_partial_coverage")
    if hits:
        return Explanation.MATCHED, warnings
    for kind in needed:
        unavailable = _availability(status, kind)
        if unavailable is not None:
            return unavailable, warnings
    if any(_stale(status, kind) for kind in needed):
        return Explanation.STALE, warnings
    if content and _content_partial(status):
        return Explanation.PARTIAL_COVERAGE, warnings
    return Explanation.NO_MATCH, warnings


def _publications(status: ProjectStatus) -> dict[str, object]:
    return {
        "index_publication_id": _publication(status, PublicationKind.INDEX),
        "enrichment_publication_id": _publication(status, PublicationKind.ENRICHMENT),
        "content_publication_id": _publication(status, PublicationKind.CONTENT),
    }


def _generations(status: ProjectStatus) -> dict[str, str | None]:
    return {
        kind.value: (None if found is None else found.active_admission_id)
        for kind in PublicationKind
        for found in (_active(status, kind),)
    }


def _document_citation(
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    association: Effective = DEFAULT_ASSOCIATION,
) -> str:
    """The user-facing document citation (operator ruling 2026-12-11), with the
    WP-PDI-14 association label in its human part."""
    return document_citation(
        web_url=safe_web_url(web_url),
        drive_id=drive_id,
        item_id=item_id,
        name=name,
        label=association.label,
    )


def _passage_citation(
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    locator: str,
    association: Effective = DEFAULT_ASSOCIATION,
) -> str:
    """The user-facing passage citation: the document citation plus its locator."""
    return passage_citation(
        web_url=safe_web_url(web_url),
        drive_id=drive_id,
        item_id=item_id,
        name=name,
        locator=locator,
        label=association.label,
    )


def _enrichment(hit: ItemHit) -> dict[str, object] | None:
    if hit.enrichment_join is None:
        return None
    summary = hit.summary or None
    return {
        "evidence_kind": EvidenceKind.METADATA_CLASSIFICATION.value,
        "advisory": True,
        "join": hit.enrichment_join,
        "status": hit.enrichment_status,
        "method": hit.classification_method,
        "confidence": hit.confidence,
        "version": hit.enrichment_version,
        "enriched_utc": hit.enriched_utc,
        "doc_type": hit.doc_type or None,
        "csi_division": hit.csi_division or None,
        "vendor": hit.vendor or None,
        "keywords": hit.keywords or None,
        "summary": None
        if summary is None
        else {
            "evidence_kind": EvidenceKind.MODEL_SUMMARY.value,
            "text": summary[:MAX_SUMMARY_CHARS],
        },
    }


#: The evidence ref keys a read may show: the staged passage's ordinal, exact
#: locator and the value's span in it, or the path segment. Never the quoted
#: staged text (staged passages are not current content) nor the mirror path.
_SHOWN_REF_KEYS: Final = ("passage", "locator", "start", "end", "segment")


def _shown_refs(candidate: dict[str, object]) -> dict[str, object]:
    refs = candidate.get("refs")
    shown = dict(candidate)
    if isinstance(refs, list):
        shown["refs"] = [
            {key: ref[key] for key in _SHOWN_REF_KEYS if key in ref}
            for ref in refs
            if isinstance(ref, dict)
        ]
    value = shown.get("value")
    if isinstance(value, str):
        shown["value"] = value[:MAX_SUMMARY_CHARS]
    return shown


def _classification(
    hit: ItemHit,
    native: NativeRecord | None,
    *,
    native_built: bool,
    content_blocked: bool = False,
) -> dict[str, object]:
    """WP-PDI-11: the explainable native/legacy selection of one current item.

    The legacy `enrichment` block is unchanged beside it. Only the read
    contract's enrichment fields are selected; other native values (roles,
    identifiers, observations) stay native and are only counted here.

    While CONTENT is disabled for the project (`content_blocked`), no
    content-derived native value is shown or selected (a lexical rule over
    staged passages, or the model): their values, passage refs and spans are
    withheld and only counted (`content_withheld`). Path-derived values, the
    coverage and the legacy candidate are unchanged.
    """
    withheld = 0
    if native is not None and content_blocked:
        kept = tuple(v for v in native.values if v.method is Method.PATH_METADATA)
        withheld = len(native.values) - len(kept)
        native = replace(native, values=kept)
    legacy = (
        None
        if hit.enrichment_join is None
        else LegacyFields(
            method=hit.classification_method,
            confidence=hit.confidence,
            doc_type=hit.doc_type,
            csi_division=hit.csi_division,
            vendor=hit.vendor,
            keywords=hit.keywords,
            summary=hit.summary,
        )
    )
    selection = select(
        legacy=legacy,
        native=None if native is None else native.values,
        bound_path=None if native is None else native.bound_path,
    )
    fields: dict[str, object] = {}
    for name, entry in selection.fields.items():
        if entry is None:
            fields[name] = None
            continue
        fields[name] = {
            "selected": _shown_refs(entry.selected),
            "uncertainty": entry.uncertainty,
            "competing": [_shown_refs(candidate) for candidate in entry.competing],
            "evidence_kind": (
                EvidenceKind.MODEL_SUMMARY.value
                if name == "summary"
                else EvidenceKind.METADATA_CLASSIFICATION.value
            ),
        }
    native_only: dict[str, int] = {}
    if native is not None:
        for value in native.values:
            if value.field.value not in (
                "doc_type",
                "csi_division",
                "vendor",
                "keyword",
                "summary",
            ):
                native_only[value.field.value] = native_only.get(value.field.value, 0) + 1
    return {
        "advisory": True,
        "coverage": {
            "legacy": hit.enrichment_join or "none",
            "native": "not_built"
            if not native_built
            else ("none" if native is None else native.status.value),
            "native_model": None if native is None else native.model_state.value,
        },
        "fields": fields,
        "native": None
        if native is None
        else {
            "classifier_id": native.classifier_id,
            "classifier_version": native.classifier_version,
            "extractor_id": native.extractor_id,
            "extractor_version": native.extractor_version,
            "content_basis": native.basis.value,
            "prompt_version": native.model_prompt_version,
            "model": native.model_name,
            "values": len(native.values),
            "native_only_fields": dict(sorted(native_only.items())),
            "content_withheld": withheld,
        },
        "not_selected": dict(selection.not_selected),
    }


def _item_payload(
    hit: ItemHit, content_publication_id: str | None, association: Effective
) -> dict[str, object]:
    return {
        "drive_id": hit.drive_id,
        "item_id": hit.item_id,
        "library": hit.library_side,
        "name": hit.item_name,
        "path": hit.tree_path,
        "web_url": safe_web_url(hit.web_url),
        "source_etag": hit.source_etag,
        "size_bytes": hit.size_bytes,
        "observed_modified_utc": hit.last_modified_utc or None,
        "evidence_kind": EvidenceKind.INDEXED_METADATA.value,
        "current_eligibility": Eligibility.CURRENT_EXACT_VERSION.value,
        "index_publication_id": hit.index_publication_id,
        "enrichment_publication_id": hit.enrichment_publication_id,
        "content_publication_id": None if hit.content_coverage is None else content_publication_id,
        "coverage": {
            "enrichment": hit.enrichment_join or "none",
            "content": hit.content_coverage or "none",
        },
        "enrichment": _enrichment(hit),
        "authority": AUTHORITY,
        **association_fields(association),
        "citation": _document_citation(
            hit.web_url, hit.drive_id, hit.item_id, hit.item_name, association
        ),
    }


@dataclass(frozen=True, slots=True)
class PassageSemantics:
    """WP-PDI-4: what one invocation may use for semantic passage scoring.

    Present only while `MY_PA_PDI_SEMANTIC_ENABLED` is on and a local model
    is composed. `model` is the configured embed model whose rows are compared;
    `query_vector` is the query embedded before the transaction by that model
    (`None`: the model was absent, asleep, failing or slow) for exactly
    `for_query`. `skipped`: the model was not asked, because the project's
    stored state showed it not enabled or with nothing indexed by the last pass.
    """

    model: str
    for_query: str
    query_vector: tuple[float, ...] | None
    skipped: bool = False


@dataclass(frozen=True, slots=True)
class _Features:
    """WP-PDI-16: why one pool passage ranked where it did (the `ranking` block)."""

    relevance: float
    round: int
    lexical_rank: int | None
    signals: Signals
    name_coverage: float
    role_match: float
    authority_rank: int

    def block(self) -> dict[str, object]:
        return {
            "relevance": round(self.relevance, 6),
            "round": self.round,
            "coverage": round(self.signals.coverage, 3),
            "name_coverage": round(self.name_coverage, 3),
            "role_match": round(self.role_match, 3),
        }


def _passage_payload(
    hit: PassageHit,
    terms: Sequence[str],
    chars: int,
    enrichment_publication_id: str | None,
    association: Effective,
    ranked: Ranked[tuple[str, str, str, int]] | None = None,
    matched: SemanticPassage | None = None,
) -> dict[str, object]:
    quoted = (
        excerpt_at(hit.text, matched.start_char, chars)
        if matched is not None and (ranked is None or ranked.retrieval is Retrieval.SEMANTIC)
        else excerpt(hit.text, terms, chars)
    )
    return {
        "drive_id": hit.drive_id,
        "item_id": hit.item_id,
        "library": hit.library_side,
        "name": hit.item_name,
        "web_url": safe_web_url(hit.web_url),
        "source_etag": hit.source_etag,
        "source_sha256": hit.source_sha256,
        "version_key": hit.version_key,
        "variant": {
            "extraction_profile": hit.extraction_profile,
            "extractor_version": hit.extractor_version,
            "selected": hit.selected_variant,
        },
        "locator": hit.locator,
        "ordinal": hit.ordinal,
        "excerpt": quoted.text,
        "excerpt_start": quoted.start,
        "excerpt_end": quoted.end,
        "excerpt_truncated": quoted.truncated,
        "passage_chars": len(hit.text),
        "evidence_kind": (
            EvidenceKind.HISTORICAL if hit.historical else EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED
        ).value,
        "current_eligibility": (
            Eligibility.HISTORICAL if hit.historical else Eligibility.CURRENT_EXACT_VERSION
        ).value,
        "coverage": hit.object_coverage,
        "passage_coverage": hit.passage_coverage,
        "inspected_units": hit.inspected_units,
        "total_units": hit.total_units,
        "extraction_method": hit.extraction_method,
        "source_verified_utc": hit.source_verified_utc,
        "index_publication_id": hit.index_publication_id,
        "enrichment_publication_id": None if hit.historical else enrichment_publication_id,
        "content_publication_id": hit.content_publication_id,
        "retrieval": SearchMode.LEXICAL.value if ranked is None else ranked.retrieval.value,
        "score": hit.score if ranked is None else ranked.score,
        **(
            {}
            if ranked is None
            else {
                "lexical_rank": ranked.lexical_rank,
                "semantic_rank": ranked.semantic_rank,
                "semantic_score": None if ranked.cosine is None else round(ranked.cosine, 6),
            }
        ),
        **(
            {}
            if matched is None
            else {"matched_span": {"start_char": matched.start_char, "end_char": matched.end_char}}
        ),
        "authority": AUTHORITY,
        **association_fields(association),
        "citation": _passage_citation(
            hit.web_url, hit.drive_id, hit.item_id, hit.item_name, hit.locator, association
        ),
    }


def _evidence_payload(
    passage: PassageEvidence,
    chars: int,
    *,
    web_url: str | None,
    name: str | None,
    association: Effective,
) -> dict[str, object]:
    quoted = excerpt(passage.text, (), chars)
    historical = HISTORICAL in passage.labels
    return {
        "version_key": passage.version_key,
        "source_etag": passage.source_etag,
        "source_sha256": passage.source_sha256,
        "locator": passage.locator,
        "ordinal": passage.ordinal,
        "excerpt": quoted.text,
        "excerpt_start": quoted.start,
        "excerpt_end": quoted.end,
        "excerpt_truncated": quoted.truncated,
        "passage_chars": len(passage.text),
        "evidence_kind": (
            EvidenceKind.HISTORICAL if historical else EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED
        ).value,
        "current_eligibility": (
            Eligibility.HISTORICAL if historical else Eligibility.CURRENT_EXACT_VERSION
        ).value,
        "coverage": passage.object_coverage,
        "passage_coverage": passage.passage_coverage,
        "extraction_method": passage.extraction_method,
        "variant": {
            "extraction_profile": passage.extraction_profile,
            "extractor_version": passage.extractor_version,
            "selected": passage.selected_variant,
        },
        "content_publication_id": passage.content_publication_id,
        "index_publication_id": passage.index_publication_id,
        "authority": AUTHORITY,
        **association_fields(association),
        "citation": _passage_citation(
            web_url, passage.drive_id, passage.item_id, name, passage.locator, association
        ),
    }


def _change_citation(
    drive_id: str,
    item_id: str,
    before: ObservedItem | None,
    after: ObservedItem | None,
    association: Effective = DEFAULT_ASSOCIATION,
) -> str:
    """A change event's citation: the newer observation's file (the older if removed)."""
    shown = after if after is not None else before
    if shown is None:
        return _document_citation(None, drive_id, item_id, None, association)
    return _document_citation(
        shown.web_url or None, drive_id, item_id, shown.item_name, association
    )


def _change_ref(
    event: tuple[Change, ObservedItem | None, ObservedItem | None],
) -> tuple[str, str, str | None, str | None]:
    """The version a change event shows (the newer one, the older if removed)."""
    change, before, after = event
    shown = after if after is not None else before
    return (
        change.drive_id,
        change.item_id,
        None if shown is None else shown.source_etag,
        None if shown is None else shown.tree_path,
    )


def _version(observed: ObservedItem | None) -> dict[str, object] | None:
    if observed is None:
        return None
    return {
        "source_etag": observed.source_etag,
        "name": observed.item_name,
        "path": observed.tree_path,
        "observed_modified_utc": observed.last_modified_utc or None,
        "size_bytes": observed.size_bytes,
    }


type _Key = tuple[str, str, str, int]


class _ChangeFilters(TypedDict):
    """The structured filters a `changes` diff and its counts share."""

    drive_id: str | None
    library: str | None
    modified_from: str | None
    modified_to: str | None


def _key(hit: PassageHit) -> _Key:
    return (hit.drive_id, hit.item_id, hit.version_key, hit.ordinal)


def _fill[R, P](
    fetch: Callable[[P | None, int], Sequence[R]],
    position: Callable[[R], P],
    screen: Callable[[Sequence[R]], list[tuple[R, Effective]]],
    *,
    after: P | None,
    limit: int,
) -> tuple[list[tuple[R, Effective]], P | None, bool]:
    """WP-PDI-14 cc1: one page of `limit` *served* rows, screened before the limit.

    Keyset pages are read from `after` and screened (`AssociationPolicy.screen`)
    until the page holds `limit + 1` served rows, the source is exhausted, or
    `MAX_POLICY_SCAN` rows were read; batches grow geometrically
    (`FILL_BATCH_GROWTH`, at most `FILL_BATCH_MAX`, WP-PDI-16 R2). Returns
    `(page, next position, bounded)`:
    the page in the store's order; the next position is the last *served*
    row's when more served rows exist, else (a bounded scan) the last row read,
    so a continuation never repeats or skips a served row and never names an
    excluded one as its position.
    """
    visible: list[tuple[R, Effective]] = []
    at = after
    scanned = 0
    bounded = False
    batch = limit + 1
    while True:
        rows = fetch(at, batch)
        if not rows:
            break
        scanned += len(rows)
        visible.extend(screen(rows))
        if len(visible) > limit:
            # Position after the row that completed the page, never past it,
            # so a growing batch never skips served rows.
            break
        at = position(rows[-1])
        if len(rows) < batch:
            break
        if scanned >= MAX_POLICY_SCAN:
            bounded = True
            break
        # WP-PDI-16 (R2): grow the next batch (bounded by the scan cap).
        batch = min(
            max(batch * FILL_BATCH_GROWTH, limit + 1), FILL_BATCH_MAX, MAX_POLICY_SCAN - scanned
        )
        batch = max(batch, 1)
    page = visible[:limit]
    if len(visible) > limit:
        return page, position(page[-1][0]), False
    if bounded:
        return page, at, True
    return page, None, False


def _bounded_explanation(
    explanation: Explanation, kept: Sequence[object], bounded: bool, warnings: list[str]
) -> Explanation:
    """A scan that stopped at `MAX_POLICY_SCAN` says so; an empty bounded page is partial."""
    if not bounded:
        return explanation
    warnings.append("association_scan_bounded")
    return Explanation.PARTIAL_COVERAGE if not kept else explanation


def _position(cursor: ReadCursor) -> tuple[int, str, str, str, int]:
    s, d, i, v, o = cursor.position
    if not (
        isinstance(s, int)
        and isinstance(d, str)
        and isinstance(i, str)
        and isinstance(v, str)
        and isinstance(o, int)
    ):
        raise InvalidRequestError(SafeDetail.CURSOR)
    return (s, d, i, v, o)


def _after(found: Ranked[tuple[str, str, str, int]], after: tuple[int, str, str, str, int]) -> bool:
    """Whether `found` comes after the cursor in the order (score desc, key asc)."""
    score, *key = after
    return found.score < score or (found.score == score and found.key > tuple(key))


_FUSED: Final = "fused"
_TAIL: Final = "tail"
_OTHERS: Final = "others"


def _band(score: int) -> str:
    """Which hybrid tier a cursor's score lies in (the domain's score bands)."""
    if score >= HYBRID_TIER:
        return _FUSED
    return _TAIL if score >= LEXICAL_TAIL_TIER else _OTHERS


def _distinct_texts(
    ranked: list[Ranked[tuple[str, str, str, int]]],
    hits: Mapping[tuple[str, str, str, int], PassageHit],
) -> list[Ranked[tuple[str, str, str, int]]]:
    """Drop a repeat of the same text within one item version (a repeated header).

    Distinct items keep their own hits: identical text in two files is two
    physical citations.
    """
    seen: set[tuple[str, str, str, str]] = set()
    kept: list[Ranked[tuple[str, str, str, int]]] = []
    for found in ranked:
        hit = hits[found.key]
        mark = (hit.drive_id, hit.item_id, hit.version_key, hit.text)
        if mark in seen:
            continue
        seen.add(mark)
        kept.append(found)
    return kept


def _semantic_generation(model: str, query: ParsedQuery, block: Mapping[str, object]) -> str:
    """A digest of what a semantic ranking depends on beyond the admissions: the
    model, the normalized query text and the index generation (live eligible and
    indexed passage counts). Not the query vector, so a page continues while the
    model answers the same query with a slightly different float."""
    material = json.dumps(
        [
            model,
            " ".join(query.text.lower().split()),
            block["eligible_passages"],
            block["indexed_passages"],
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _semantic_constraint(request: ContentSearchRequest) -> tuple[ParsedQuery | None, str | None]:
    """What a passage found only by meaning must still contain (module docstring).

    `match = all`: every required group. Otherwise the groups naming a number
    (`E-101`, `RFI-012`). Applied in semantic and hybrid alike; the name is
    reported as `semantic_constraint`.
    """
    if request.match is MatchMode.ALL and request.query.required:
        return request.query, "all_required_groups"
    identifiers = identifier_query(request.query)
    return identifiers, None if identifiers is None else "identifiers"


# --- the reads -------------------------------------------------------------------


def _counts(found: JobQueueHealth, name: str) -> Mapping[str, int]:
    """One extra closed-code count of a job queue's health (empty when absent)."""
    return found.detail.get(name, {})


def _queue_block(found: JobQueueHealth, readiness: JobReadiness) -> dict[str, object]:
    """One job queue consumer's health block (WP-PDI-7): counts, codes and instants."""
    return {
        "readiness": readiness.value,
        "by_status": dict(sorted(found.by_status.items())),
        "reasons": dict(sorted(found.reasons.items())),
        "last_attempt_utc": _iso(found.last_attempt_at),
        "last_success_utc": _iso(found.last_success_at),
        "next_retry_utc": _iso(found.next_retry_at),
        **{name: dict(sorted(counts.items())) for name, counts in found.detail.items()},
    }


class ProjectDocumentReads:
    """The eight reads for one invocation: one Principal, one unit of work, one instant."""

    def __init__(
        self,
        repository: ProjectDocumentReadRepository,
        *,
        principal_id: str,
        grants: Iterable[tuple[str, str | None]] | None,
        now: datetime,
        mirror: ProjectDocumentMirrorRepository,
        classifications: ProjectDocumentClassificationRepository | None = None,
        semantic: PassageSemantics | None = None,
        relations: ProjectDocumentRelationRepository | None = None,
        native: NativeAccess | None = None,
        context_enabled: bool | None = None,
        ranking: RankingConfig | None = None,
    ) -> None:
        held = None if grants is None else tuple(grants)
        #: WP-PDI-16: ranking v4's parameters (defaults: `RankingConfig()`).
        self._ranking = ranking if ranking is not None else RankingConfig()
        #: Per (project, drive, item, version key) (cc1 F8): never shared across projects.
        self._revisions: dict[tuple[str, str, str, str], Status] = {}
        #: The keys whose judgment raised and were served `unknown` (cc3 C2-1).
        self._unjudged: set[tuple[str, str, str, str]] = set()
        self._roles: dict[tuple[str, str, str, str], RoleInference] = {}
        self._context_enabled = context_enabled
        self._semantic = semantic
        self._relations = relations
        self._native = native
        self._repository = repository
        self._classifications = classifications
        self._principal = principal_id
        self._grants = grant_digest(held)
        self._now = now
        self._mirror = mirror
        self._mirrored: dict[str, bool] = {}
        # PDI-PLAT-24: file access is a separate permission from these reads. A
        # caller without a grant list (local, operator) is not narrowed by one;
        # a granted caller must hold the files read the reference resolves with.
        self._file_read = held is None or any(
            capability == FILE_RESOLUTION_CAPABILITY for capability, _ in held
        )

    # --- mirrored originals (PDI-PLAT-24) ---------------------------------------

    def _mirror_registered(self, project_id: str) -> bool:
        if project_id not in self._mirrored:
            self._mirrored[project_id] = self._mirror.mirror_registered(self._principal, project_id)
        return self._mirrored[project_id]

    def _original(
        self,
        project_id: str,
        drive_id: str,
        item_id: str,
        *,
        withheld: bool = False,
        current_etag: str | None,
        requested_etag: str | None,
    ) -> dict[str, object]:
        """The `original_mirror` block of one item or evidence ref."""
        registered = not withheld and self._mirror_registered(project_id)
        binding = (
            self._mirror.mirror_binding(self._principal, project_id, drive_id, item_id)
            if registered and self._file_read
            else None
        )
        return mirror_block(
            registered=registered,
            binding=binding,
            withheld=withheld,
            current_etag=current_etag,
            requested_etag=requested_etag,
            file_read_granted=self._file_read,
        )

    def _mirror_coverage(self, project_id: str) -> dict[str, object]:
        registered = self._mirror_registered(project_id)
        return mirror_coverage_block(
            registered=registered,
            coverage=(
                self._mirror.mirror_coverage(self._principal, project_id) if registered else None
            ),
            now=self._now,
            file_read_granted=self._file_read,
        )

    # --- association (WP-PDI-14) ---------------------------------------------------

    def _policy(self, project_id: str, request: ScopeResolution | None = None) -> AssociationPolicy:
        """The one association policy point, for one call (its module doc).

        WP-PDI-18: `request` is the call's request scope (`authority_scope.request_scope`);
        `None` (a read by id) is `unknown`, so a scoped record is never controlling there.
        """
        return AssociationPolicy(
            self._repository,
            principal_id=self._principal,
            project_id=project_id,
            request=request,
        )

    # --- scope ------------------------------------------------------------------

    def _status(self, project_id: str) -> ProjectStatus:
        """The project resolved natively: owned and registered, else `not_found`."""
        repository = self._repository
        if not repository.owns_project(self._principal, project_id):
            raise NotFoundError(SafeDetail.PROJECT_ID)
        try:
            return project_status(repository, self._principal, project_id)
        except RegistrationRefusedError:
            raise NotFoundError(SafeDetail.PROJECT_ID) from None

    def _envelope(self, status: ProjectStatus) -> dict[str, object]:
        registration = self._repository.registration(self._principal, status.project_id)
        return {
            "project_id": status.project_id,
            "project_number": None if registration is None else registration.project_number,
            **_publications(status),
        }

    def _continue(
        self,
        capability: str,
        project_id: str,
        token: str | None,
        request: Mapping[str, object],
        generations: Mapping[str, str | None],
        shape: int,
    ) -> tuple[str, str, ReadCursor | None, bool]:
        """`(binding, scope, cursor, stale)` for one page; refusals as errors."""
        binding = cursor_binding(
            capability=capability,
            principal_id=self._principal,
            project_id=project_id,
            request=request,
        )
        scope = cursor_scope(generations=generations, grants=self._grants)
        if token is None:
            return binding, scope, None, False
        try:
            cursor = decode_cursor(token, lambda position: len(position) == shape)
        except CursorMalformedError:
            raise InvalidRequestError(SafeDetail.CURSOR) from None
        if cursor.binding != binding:
            raise ConflictError(SafeDetail.CURSOR)
        return binding, scope, cursor, cursor.scope != scope

    @staticmethod
    def _stale_page(envelope: dict[str, object], key: str) -> dict[str, object]:
        return {
            **envelope,
            key: [],
            "explanation": Explanation.STALE_CURSOR.value,
            "cursor_state": Explanation.STALE_CURSOR.value,
            "next_cursor": None,
            "warnings": [],
        }

    # --- search -------------------------------------------------------------------

    def search(self, request: SearchRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        envelope = self._envelope(status)
        envelope["ranking_version"] = RANKING_VERSION
        binding, scope, cursor, stale = self._continue(
            SEARCH,
            request.project_id,
            request.cursor,
            request.binding(),
            _generations(status),
            3,
        )
        if stale:
            return self._stale_page(envelope, "hits")
        after = None
        if cursor is not None:
            score, drive, item = cursor.position
            if not (isinstance(score, int) and isinstance(drive, str) and isinstance(item, str)):
                raise InvalidRequestError(SafeDetail.CURSOR)
            after = (score, drive, item)
        policy: AssociationPolicy = self._policy(
            request.project_id, request_scope(request.query.text, request.scope_context)
        )
        page, position, bounded = _fill(
            lambda at, size: self._repository.ranked_items(
                self._principal,
                request.project_id,
                query=request.query,
                filters=request.filters,
                after=at,
                limit=size,
            ),
            lambda hit: (hit.score, hit.drive_id, hit.item_id),
            lambda rows: policy.screen(
                rows, lambda hit: (hit.drive_id, hit.item_id, hit.source_etag, hit.tree_path)
            ),
            after=after,
            limit=request.limit,
        )
        next_cursor = (
            None if position is None else encode_cursor(ReadCursor(binding, scope, position))
        )
        content_id = _publication(status, PublicationKind.CONTENT)
        kept = policy.order(page, lambda hit: hit.score)
        policy.log_counts(SEARCH)
        explanation, warnings = _explain(len(kept), status, (PublicationKind.INDEX,), content=False)
        explanation = _bounded_explanation(explanation, kept, bounded, warnings)
        return {
            **envelope,
            "association_policy": policy.block(),
            "query": {
                "required": [group.phrase for group in request.query.required],
                "ranking_only": [group.phrase for group in request.query.ranking_only],
                "match": request.match.value,
            },
            "hits": [
                {
                    **_item_payload(hit, content_id, association),
                    "score": hit.score,
                    "exact_match": hit.exact,
                    "original_mirror": self._original(
                        request.project_id,
                        hit.drive_id,
                        hit.item_id,
                        current_etag=hit.source_etag,
                        requested_etag=None,
                    ),
                }
                for hit, association in kept
            ],
            "explanation": explanation.value,
            "warnings": warnings,
            "cursor_state": None,
            "next_cursor": next_cursor,
        }

    # --- read ---------------------------------------------------------------------

    def read(self, request: ReadRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        envelope = self._envelope(status)
        repository = self._repository
        record = repository.item_record(
            self._principal, request.project_id, request.drive_id, request.item_id
        )
        if record is None:
            raise NotFoundError(SafeDetail.ITEM_ID)
        if record.withheld:
            return {
                **envelope,
                "item": None,
                "original_mirror": self._original(
                    request.project_id,
                    request.drive_id,
                    request.item_id,
                    withheld=True,
                    current_etag=None,
                    requested_etag=None,
                ),
                "explanation": Explanation.PERMISSION_UNAVAILABLE.value,
            }
        current = repository.current_item(
            self._principal, request.project_id, request.drive_id, request.item_id
        )
        # WP-PDI-14: the version asked for (else the current one) decides whether
        # the item is served for this project at all; `unrelated` never is. Each
        # version is judged at its own path (a path rule follows a move).
        policy: AssociationPolicy = self._policy(request.project_id)
        current_path = None if current is None else current.tree_path
        seen = (
            None
            if request.source_etag is None
            or (current is not None and current.source_etag == request.source_etag)
            else repository.item_version(
                self._principal,
                request.project_id,
                request.drive_id,
                request.item_id,
                request.source_etag,
            )
        )
        requested_path = current_path if seen is None else seen.tree_path
        association = policy.admit(
            request.drive_id,
            request.item_id,
            request.source_etag or (None if current is None else current.source_etag),
            requested_path,
        )
        if association is None:
            policy.log_counts(READ)
            excluded = policy.effective(
                request.drive_id,
                request.item_id,
                request.source_etag or (None if current is None else current.source_etag),
                requested_path,
            )
            return {
                **envelope,
                "item": None,
                # Its class only: no basis, decider, time or other project (N1).
                "association": excluded_document(excluded),
                "association_policy": policy.block(),
                "original_mirror": self._original(
                    request.project_id,
                    request.drive_id,
                    request.item_id,
                    withheld=True,
                    current_etag=None,
                    requested_etag=None,
                ),
                "explanation": ASSOCIATION_EXCLUDED,
            }
        current_association = (
            None
            if current is None
            else policy.admit(
                current.drive_id, current.item_id, current.source_etag, current.tree_path
            )
        )
        if current_association is None:
            current = None
        content_id = _publication(status, PublicationKind.CONTENT)
        # WP-PDI-14 cc1 (F1): every version-scoped thing served -- history rows,
        # variants, passages, the item citation -- is screened version by
        # version; an `unrelated` version's name, path, URL or eTag never shows.
        all_history = repository.item_history(
            self._principal,
            request.project_id,
            request.drive_id,
            request.item_id,
            limit=MAX_HISTORY_ROWS,
        )
        paths: dict[str, str | None] = {row.source_etag: row.tree_path for row in all_history}
        if seen is not None:
            paths[seen.source_etag] = seen.tree_path
        if current is not None:
            paths[current.source_etag] = current.tree_path
        history = policy.screen(
            all_history,
            lambda row: (request.drive_id, request.item_id, row.source_etag, row.tree_path),
        )
        current_etag = None if current is None else current.source_etag
        # The newest *served* observation of the item (current first): what
        # cites it. Never an unrelated version's URL or name.
        latest: tuple[str | None, str | None] = (
            (current.web_url, current.item_name)
            if current is not None
            else next(
                ((row.web_url, row.item_name) for row, _ in history),
                (None, None) if seen is None else (seen.web_url, seen.item_name),
            )
        )
        version: dict[str, object] | None = None
        if request.source_etag is not None:
            if current is not None and current.source_etag == request.source_etag:
                version = {
                    "source_etag": request.source_etag,
                    "current_eligibility": Eligibility.CURRENT_EXACT_VERSION.value,
                }
            else:
                # Its own scoped lookup: never limited to the history window.
                if seen is None:
                    raise NotFoundError(SafeDetail.SOURCE_ETAG)
                version = {
                    "source_etag": seen.source_etag,
                    "current_eligibility": Eligibility.HISTORICAL.value,
                    "evidence_kind": EvidenceKind.HISTORICAL.value,
                    "publication_id": seen.publication_id,
                    "name": seen.item_name,
                    "path": seen.tree_path,
                    "web_url": safe_web_url(seen.web_url),
                    **association_fields(association),
                    "citation": _document_citation(
                        seen.web_url,
                        request.drive_id,
                        request.item_id,
                        seen.item_name,
                        association,
                    ),
                    "observed_modified_utc": seen.last_modified_utc or None,
                    "source_observed_utc": seen.source_observed_utc,
                }
        # A disabled CONTENT kind serves no captured text and no variant, current
        # or historical: a request for passages or a version says so explicitly.
        content_blocked = (
            _availability(status, PublicationKind.CONTENT) is Explanation.PERMISSION_UNAVAILABLE
        )
        variants = [
            variant
            for variant, _ in policy.screen(
                repository.item_variants(
                    self._principal, request.project_id, request.drive_id, request.item_id
                ),
                lambda variant: (
                    request.drive_id,
                    request.item_id,
                    variant.source_etag,
                    paths.get(variant.source_etag),
                ),
            )
        ]
        passages: list[dict[str, object]] = []
        if request.locators and not content_blocked:
            if request.version_key is not None and request.version_key not in {
                variant.version_key for variant in variants
            }:
                raise NotFoundError(SafeDetail.VERSION_KEY)
            located = repository.located_passages(
                self._principal,
                request.project_id,
                request.drive_id,
                request.item_id,
                version_key=request.version_key,
                locators=request.locators,
            )
            # Each passage is cited by the version it was captured from: the
            # current observation, else that eTag's own newest admitted one.
            observed: dict[str, tuple[str | None, str | None]] = {}
            if current is not None:
                observed[current.source_etag] = (current.web_url, current.item_name)
            passages = []
            for passage in located:
                passage_association = policy.admit(
                    passage.drive_id,
                    passage.item_id,
                    passage.source_etag,
                    paths.get(passage.source_etag),
                )
                if passage_association is None:
                    continue
                if passage.source_etag not in observed:
                    own = repository.item_version(
                        self._principal,
                        request.project_id,
                        request.drive_id,
                        request.item_id,
                        passage.source_etag,
                    )
                    observed[passage.source_etag] = (
                        (own.web_url, own.item_name) if own is not None else latest
                    )
                url, name = observed[passage.source_etag]
                passages.append(
                    {
                        **_evidence_payload(
                            passage,
                            request.excerpt_chars,
                            web_url=url,
                            name=name,
                            association=policy.in_passage(
                                passage_association,
                                passage.text,
                                name=name,
                                path=paths.get(passage.source_etag),
                            ),
                        ),
                        "original_mirror": self._original(
                            request.project_id,
                            request.drive_id,
                            request.item_id,
                            current_etag=current_etag,
                            requested_etag=passage.source_etag,
                        ),
                    }
                )
        found_locators = {str(passage["locator"]) for passage in passages}
        policy.log_counts(READ)
        return {
            **envelope,
            "association_policy": policy.block(),
            "item": {
                "drive_id": record.drive_id,
                "item_id": record.item_id,
                "library": record.library_side,
                "item_kind": record.item_kind,
                "presence": record.presence,
                **association_fields(association),
                "citation": _document_citation(
                    latest[0], record.drive_id, record.item_id, latest[1], association
                ),
            },
            "current": None
            if current is None or current_association is None
            else _item_payload(current, content_id, current_association),
            "classification": None
            if current is None
            else _classification(
                current,
                None
                if self._classifications is None
                else self._classifications.current_classification(
                    self._principal, request.project_id, request.drive_id, request.item_id
                ),
                native_built=self._classifications is not None,
                content_blocked=content_blocked,
            ),
            "version": version,
            "original_mirror": self._original(
                request.project_id,
                request.drive_id,
                request.item_id,
                current_etag=current_etag,
                requested_etag=request.source_etag,
            ),
            "content": {
                "availability": (
                    Explanation.PERMISSION_UNAVAILABLE.value if content_blocked else "available"
                ),
                "variants": [
                    {
                        "version_key": variant.version_key,
                        "source_etag": variant.source_etag,
                        "source_sha256": variant.source_sha256,
                        "extraction_profile": variant.extraction_profile,
                        "extractor_version": variant.extractor_version,
                        "coverage": variant.coverage,
                        "inspected_units": variant.inspected_units,
                        "total_units": variant.total_units,
                        "gaps": list(variant.gaps),
                        "passage_count": variant.passage_count,
                        "content_publication_id": variant.content_publication_id,
                        "source_verified_utc": variant.source_verified_utc,
                        "current_eligibility": (
                            Eligibility.CURRENT_EXACT_VERSION
                            if variant.current
                            else Eligibility.HISTORICAL
                        ).value,
                        "selected": variant.selected,
                    }
                    for variant in variants
                ],
            },
            "passages": passages,
            "missing_locators": [
                locator for locator in request.locators if locator not in found_locators
            ],
            "history": (
                [
                    {
                        "publication_id": row.publication_id,
                        "admission_state": row.admission_state,
                        "source_observed_utc": row.source_observed_utc,
                        "source_etag": row.source_etag,
                        "name": row.item_name,
                        "path": row.tree_path,
                        "web_url": safe_web_url(row.web_url),
                        **association_fields(row_association),
                        "citation": _document_citation(
                            row.web_url,
                            request.drive_id,
                            request.item_id,
                            row.item_name,
                            row_association,
                        ),
                        "size_bytes": row.size_bytes,
                        "observed_modified_utc": row.last_modified_utc or None,
                        "match_status": row.match_status,
                        "etag_conflict": row.etag_conflict,
                        "evidence_kind": EvidenceKind.HISTORICAL.value,
                    }
                    for row, row_association in history
                ]
                if request.include_history
                else None
            ),
            "explanation": (
                Explanation.PERMISSION_UNAVAILABLE
                if content_blocked and (request.locators or request.version_key is not None)
                else Explanation.MATCHED
                if current is not None
                else Explanation.NO_MATCH
            ).value,
        }

    # --- content search -------------------------------------------------------------

    def _semantic_block(self, project_id: str, *, live: bool = True) -> dict[str, object]:
        """PLAT-09: the project's semantic readiness, apart from content coverage.

        `live` (semantic and hybrid search, coverage, status) counts eligible and
        indexed passages now, through the guarded select. Otherwise (a lexical
        search) it reports the counts the last pass recorded, at the cost of one
        key read (`counts: last_pass`).
        """
        semantic = self._semantic
        if semantic is None:
            return {
                "readiness": SemanticReadiness.DISABLED.value,
                "model": None,
                "index_version": None,
                "eligible_passages": None,
                "indexed_passages": None,
                "last_pass_utc": None,
                "last_outcome": None,
                "last_success_utc": None,
                "runtime_version": None,
                "counts": None,
            }
        state = self._repository.semantic_state(self._principal, project_id)
        enabled = state is not None and state.enabled
        if live:
            coverage = self._repository.semantic_coverage(
                self._principal, project_id, model=semantic.model
            )
        else:
            coverage = SemanticCoverage(
                eligible=(state.eligible_passages or 0) if state is not None else 0,
                indexed=(state.indexed_passages or 0) if state is not None else 0,
            )
        return {
            "readiness": semantic_readiness(
                switch_on=True,
                project_enabled=enabled,
                eligible=coverage.eligible,
                indexed=coverage.indexed,
                last_outcome=None if state is None else state.last_outcome,
            ).value,
            "model": semantic.model,
            "index_version": PASSAGE_INDEX_VERSION,
            "eligible_passages": coverage.eligible,
            "indexed_passages": min(coverage.indexed, coverage.eligible),
            "last_pass_utc": None if state is None else _iso(state.last_pass_at),
            "last_outcome": None if state is None else state.last_outcome,
            "last_success_utc": None if state is None else _iso(state.last_success_at),
            "runtime_version": None if state is None else state.runtime_version,
            "counts": "live" if live else "last_pass",
        }

    def _semantic_refusal(
        self, request: ContentSearchRequest, block: Mapping[str, object]
    ) -> str | None:
        """Why semantic scoring cannot serve this request, or `None` when it can."""
        semantic = self._semantic
        if semantic is None:
            return "semantic_disabled"
        if request.versions == "historical":
            return "semantic_current_versions_only"
        readiness = block["readiness"]
        if readiness == SemanticReadiness.NOT_ENABLED.value:
            return "semantic_not_enabled"
        if not block["indexed_passages"] or semantic.skipped:
            return "semantic_not_ready"
        if semantic.query_vector is None or semantic.for_query != request.query.text:
            return "model_unavailable"
        return None

    def content_search(self, request: ContentSearchRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        envelope = self._envelope(status)
        block = self._semantic_block(
            request.project_id, live=request.mode is not SearchMode.LEXICAL
        )
        envelope.update(
            {
                "ranking_version": RANKING_VERSION,
                "mode_requested": request.mode.value,
                "semantic_readiness": block["readiness"],
                "semantic": block,
                "semantic_constraint": None,
                "versions": request.versions,
            }
        )
        refusal = (
            None if request.mode is SearchMode.LEXICAL else self._semantic_refusal(request, block)
        )
        if request.mode is SearchMode.SEMANTIC and refusal is not None:
            return {
                **envelope,
                "mode_applied": None,
                "hits": [],
                "explanation": Explanation.SEMANTIC_UNAVAILABLE.value,
                "warnings": ["semantic_unavailable", refusal],
                "cursor_state": None,
                "next_cursor": None,
            }
        if request.mode is not SearchMode.LEXICAL and refusal is None:
            return self._scored_search(request, status, envelope, block)
        if request.versions != "historical":
            # WP-PDI-16: current lexical (and hybrid's lexical fallback) ranks
            # its pool with ranking v4, exactly as hybrid does without vectors.
            return self._scored_search(
                request,
                status,
                envelope,
                block,
                fallback=None if request.mode is SearchMode.LEXICAL else refusal,
            )
        generations = _generations(status)
        binding, scope, cursor, stale = self._continue(
            CONTENT_SEARCH,
            request.project_id,
            request.cursor,
            request.binding(),
            {
                "index": generations["index"],
                "content": generations["content"],
                "enrichment": generations["enrichment"],
                "ranking": self._ranking_digest(),
            },
            5,
        )
        envelope["mode_applied"] = SearchMode.LEXICAL.value
        if stale:
            return self._stale_page(envelope, "hits")
        if request.drive_id is not None and request.item_id is not None:
            record = self._repository.item_record(
                self._principal, request.project_id, request.drive_id, request.item_id
            )
            if record is None:
                raise NotFoundError(SafeDetail.ITEM_ID)
        after = None
        if cursor is not None:
            after = _position(cursor)
        policy: AssociationPolicy = self._policy(
            request.project_id, request_scope(request.query.text, request.scope_context)
        )
        page, position, bounded = _fill(
            lambda at, size: self._repository.ranked_passages(
                self._principal,
                request.project_id,
                query=request.query,
                drive_id=request.drive_id,
                item_id=request.item_id,
                historical=request.versions == "historical",
                after=at,
                limit=size,
            ),
            lambda hit: (hit.score, hit.drive_id, hit.item_id, hit.version_key, hit.ordinal),
            lambda rows: policy.screen(
                rows, lambda hit: (hit.drive_id, hit.item_id, hit.source_etag, hit.tree_path)
            ),
            after=after,
            limit=request.limit,
        )
        next_cursor = (
            None if position is None else encode_cursor(ReadCursor(binding, scope, position))
        )
        kept = policy.order(
            [
                (
                    hit,
                    policy.in_passage(effective, hit.text, name=hit.item_name, path=hit.tree_path),
                )
                for hit, effective in page
            ],
            lambda hit: hit.score,
        )
        policy.log_counts(CONTENT_SEARCH)
        explanation, warnings = _explain(
            len(kept),
            status,
            (PublicationKind.INDEX, PublicationKind.CONTENT),
            content=True,
        )
        explanation = _bounded_explanation(explanation, kept, bounded, warnings)
        if request.mode is not SearchMode.LEXICAL:
            # Hybrid fallback (a refused semantic request returned above).
            warnings[:0] = ["semantic_unavailable_lexical_fallback", refusal or "semantic_disabled"]
            if not kept and explanation is Explanation.NO_MATCH:
                explanation = Explanation.SEMANTIC_UNAVAILABLE
        terms = request.query.terms
        enrichment_id = _publication(status, PublicationKind.ENRICHMENT)
        # The served page's roles in one batch (the labels read them).
        self._load_roles(request.project_id, [hit for hit, _ in kept])
        self._revision_warning(policy, request.project_id, [hit for hit, _ in kept], warnings)
        return {
            **envelope,
            "association_policy": policy.block(),
            "hits": [
                {
                    **_passage_payload(
                        hit, terms, request.excerpt_chars, enrichment_id, association
                    ),
                    **self._labels(policy, request, hit),
                    "original_mirror": self._original(
                        request.project_id,
                        hit.drive_id,
                        hit.item_id,
                        current_etag=None if hit.historical else hit.source_etag,
                        requested_etag=hit.source_etag,
                    ),
                }
                for hit, association in kept
            ],
            "explanation": explanation.value,
            "warnings": warnings,
            "cursor_state": None,
            "next_cursor": next_cursor,
        }

    def _scored_search(
        self,
        request: ContentSearchRequest,
        status: ProjectStatus,
        envelope: dict[str, object],
        block: Mapping[str, object],
        *,
        fallback: str | None = None,
    ) -> dict[str, object]:
        """Ranking v4 over the guarded current passages (module docstring).

        Semantic or hybrid with a query vector; lexical (or hybrid's labelled
        lexical fallback, `fallback` naming the refusal) as hybrid without one.
        """
        lexical_only = request.mode is SearchMode.LEXICAL or fallback is not None
        semantic = None if lexical_only else self._semantic
        vector: tuple[float, ...] | None = None
        generations = _generations(status)
        generation: dict[str, str | None] = {
            "index": generations["index"],
            "content": generations["content"],
            "enrichment": generations["enrichment"],
            # cc1 F9: a cursor continues only the order it was issued under.
            "ranking": self._ranking_digest(),
        }
        if semantic is not None:
            assert semantic.query_vector is not None  # noqa: S101
            vector = semantic.query_vector
            # Pages of one ranking only: the same model, query text and index.
            generation["semantic"] = _semantic_generation(semantic.model, request.query, block)
        binding, scope, cursor, stale = self._continue(
            CONTENT_SEARCH,
            request.project_id,
            request.cursor,
            request.binding(),
            generation,
            5,
        )
        envelope["mode_applied"] = SearchMode.LEXICAL.value if lexical_only else request.mode.value
        if stale:
            return self._stale_page(envelope, "hits")
        if request.drive_id is not None and request.item_id is not None:
            record = self._repository.item_record(
                self._principal, request.project_id, request.drive_id, request.item_id
            )
            if record is None:
                raise NotFoundError(SafeDetail.ITEM_ID)
        after = None if cursor is None else _position(cursor)
        hybrid = request.mode is SearchMode.HYBRID or lexical_only
        constraint, constraint_name = _semantic_constraint(request)
        if not lexical_only:
            envelope["semantic_constraint"] = constraint_name
        hits: dict[_Key, PassageHit] = {}
        spans: dict[_Key, SemanticPassage] = {}
        policy: AssociationPolicy = self._policy(
            request.project_id, request_scope(request.query.text, request.scope_context)
        )
        features: dict[_Key, _Features] = {}

        def ref(hit: PassageHit) -> tuple[str, str, str | None, str | None]:
            return (hit.drive_id, hit.item_id, hit.source_etag, hit.tree_path)

        def scored(exclude: ParsedQuery | None) -> tuple[dict[_Key, float], bool]:
            """The visible semantic candidates' cosines (screened before any rank, F2)."""
            if semantic is None or vector is None:
                return {}, False
            matched, cut = self._repository.semantic_candidates(
                self._principal,
                request.project_id,
                query_vector=vector,
                model=semantic.model,
                drive_id=request.drive_id,
                item_id=request.item_id,
                prefer=request.query,
                must_match=constraint,
                exclude=exclude,
                candidate_limit=MAX_SEMANTIC_CANDIDATE_CHUNKS,
                # Every decoded candidate: the pool is cut only after screening.
                keep=MAX_SEMANTIC_CANDIDATE_CHUNKS,
            )
            cosines: dict[_Key, float] = {}
            for found, _ in policy.screen(matched, lambda found: ref(found.hit))[:SEMANTIC_POOL]:
                key = _key(found.hit)
                hits.setdefault(key, found.hit)
                spans[key] = found
                cosines[key] = found.cosine
            return cosines, cut

        def lexical(
            position: tuple[int, str, str, str, int] | None, limit: int
        ) -> tuple[list[PassageHit], tuple[int, str, str, str, int] | None, bool]:
            """`limit` *visible* lexical matches after `position` (`_fill`: screened
            in growing keyset batches before the limit, F1/F2), the continuation
            position (`None`: exhausted) and whether the scan was bounded."""
            page, following, bounded = _fill(
                lambda at, size: self._repository.ranked_passages(
                    self._principal,
                    request.project_id,
                    query=request.query,
                    drive_id=request.drive_id,
                    item_id=request.item_id,
                    historical=False,
                    after=at,
                    limit=size,
                ),
                lambda hit: (hit.score, hit.drive_id, hit.item_id, hit.version_key, hit.ordinal),
                lambda rows: policy.screen(rows, ref),
                after=position,
                limit=limit,
            )
            for hit, _ in page:
                hits.setdefault(_key(hit), hit)
            return [hit for hit, _ in page], following, bounded

        truncated = False
        bounded = False
        #: Where the next page continues when this one is not full (a bounded
        #: scan or the lexical tail): a cursor position in the band's own scores.
        resume: tuple[int, str, str, str, int] | None = None

        def ranked_pool(
            found: list[Ranked[_Key]], lexical_keys: Sequence[_Key] = ()
        ) -> list[Ranked[_Key]]:
            """Ranking v4 (`domain.project_documents.ranking`) of one band."""
            fused = [entry for entry in found if entry.score >= HYBRID_TIER]
            lower = [entry for entry in found if entry.score < LEXICAL_TAIL_TIER]
            tail = [entry for entry in found if LEXICAL_TAIL_TIER <= entry.score < HYBRID_TIER]
            ranks = competition_ranks([(key, hits[key].score) for key in lexical_keys])
            return [
                *self._rerank(
                    policy,
                    request,
                    fused,
                    hits,
                    ranks,
                    base=HYBRID_TIER,
                    span=_FUSED_SPAN,
                    into=features,
                ),
                *tail,
                *self._rerank(
                    policy, request, lower, hits, {}, base=0, span=_LOWER_SPAN, into=features
                ),
            ]

        def after_cursor(found: list[Ranked[_Key]]) -> list[Ranked[_Key]]:
            # A repeat is dropped over the whole band, before the cursor (cc2
            # RR-3): a text whose first copy lies behind the cursor stays a
            # repeat, so a page-by-page walk serves what one long page serves.
            found = _distinct_texts(found, hits)
            return found if after is None else [entry for entry in found if _after(entry, after)]

        def tier_b() -> list[Ranked[_Key]]:
            nonlocal truncated
            others, cut = scored(request.query)
            truncated = truncated or cut
            return after_cursor(ranked_pool(hybrid_order([], others, {key: key for key in others})))

        def tail_page(
            position: tuple[int, str, str, str, int], room: int
        ) -> tuple[list[Ranked[_Key]], bool]:
            """Up to `room` visible tail rows after `position` (raw lexical scores),
            and whether the tail goes on (`resume` is set when it does)."""
            nonlocal bounded, resume
            rows, following, cut = lexical(position, room)
            bounded = bounded or cut
            found = lexical_tail([(_key(hit), hit.score) for hit in rows])
            if following is None:
                return found, False
            resume = (LEXICAL_TAIL_TIER + following[0], *following[1:])
            return found, True

        band = None if after is None else _band(after[0])
        ranked: list[Ranked[_Key]]
        if not hybrid:
            cosines, truncated = scored(None)
            ranked = after_cursor(
                ranked_pool(semantic_order(cosines, {key: key for key in cosines}))
            )
        elif band == _OTHERS:
            ranked = tier_b()
        elif band == _TAIL:
            # The fused pool lies behind the cursor: only the tail is read (F3).
            assert after is not None  # noqa: S101
            ranked, more_tail = tail_page((after[0] - LEXICAL_TAIL_TIER, *after[1:]), request.limit)
            if not more_tail and not bounded:
                ranked += tier_b()
        else:
            # The visible lexical pool: screened before any rank or fusion (F2),
            # in growing batches so a run of hidden rows never strands it (F1).
            rows, following, cut = lexical(None, LEXICAL_POOL)
            bounded = cut
            pooled = [_key(hit) for hit in rows]
            cosines, truncated = scored(None)
            fused_order = hybrid_order(pooled, cosines, {key: key for key in hits})
            if following is None:
                ranked = after_cursor(ranked_pool(fused_order, pooled))
            else:
                # Tier A outgrows the pool: the fused pool, then the lexical tail
                # (read only when this page reaches past the pool, F3), then tier B.
                ranked = after_cursor(
                    ranked_pool(
                        [found for found in fused_order if found.lexical_rank is not None],
                        pooled,
                    )
                )
                room = request.limit - len(ranked)
                if room > 0:
                    found, more_tail = tail_page(following, room)
                    ranked += found
                    if not more_tail and not bounded:
                        ranked += tier_b()
                else:
                    resume = (LEXICAL_TAIL_TIER + following[0], *following[1:])
        # The lexical tail is read page by page: its repeats are dropped within
        # what this call read (copies of one text in one version score alike, so
        # they are adjacent in the tail's order): a walk serves one extra copy
        # per page edge inside a run of copies (runbook section 16).
        ranked = _distinct_texts(ranked, hits)
        # Every row is already screened; this attaches each one's association.
        visible = policy.screen(
            ranked,
            lambda found: (
                found.key[0],
                found.key[1],
                hits[found.key].source_etag,
                hits[found.key].tree_path,
            ),
        )
        page = visible[: request.limit]
        next_cursor = None
        if len(visible) > request.limit:
            last_found = page[-1][0]
            next_cursor = encode_cursor(
                ReadCursor(binding, scope, (last_found.score, *last_found.key))
            )
        elif resume is not None:
            # The page holds every visible row before `resume` (the last row the
            # scan read, or the last pool row): continue from there.
            next_cursor = encode_cursor(ReadCursor(binding, scope, resume))
        kept = policy.order(
            [
                (
                    found,
                    policy.in_passage(
                        effective,
                        hits[found.key].text,
                        name=hits[found.key].item_name,
                        path=hits[found.key].tree_path,
                    ),
                )
                for found, effective in page
            ],
            lambda found: found.score,
        )
        policy.log_counts(CONTENT_SEARCH)
        explanation, warnings = _explain(
            len(kept),
            status,
            (PublicationKind.INDEX, PublicationKind.CONTENT),
            content=True,
        )
        if fallback is not None:
            # Hybrid fallback (a refused semantic request answered by lexical).
            warnings[:0] = ["semantic_unavailable_lexical_fallback", fallback]
            if not kept and explanation is Explanation.NO_MATCH:
                explanation = Explanation.SEMANTIC_UNAVAILABLE
        elif not lexical_only and block["readiness"] != SemanticReadiness.READY.value:
            warnings.append("semantic_partial_coverage")
        if truncated:
            warnings.append("semantic_candidates_truncated")
        if bounded:
            warnings.append("association_scan_bounded")
        if next_cursor is not None and not kept:
            # An empty page that continues is never `no_match` (F1): the scan
            # stopped at its bound before a visible row; the cursor goes on.
            explanation = Explanation.PARTIAL_COVERAGE
            if "association_scan_bounded" not in warnings:
                warnings.append("association_scan_bounded")
        envelope["ranking"] = self._ranking.describe() | {
            "lexicon": LEXICON_VERSION,
            "authority_scope": SCOPE_VOCABULARY_VERSION,
        }
        terms = request.query.terms
        enrichment_id = _publication(status, PublicationKind.ENRICHMENT)
        # The served page's roles in one batch (the labels read them).
        self._load_roles(request.project_id, [hits[found.key] for found, _ in kept])
        self._revision_warning(
            policy, request.project_id, [hits[found.key] for found, _ in kept], warnings
        )
        return {
            **envelope,
            "association_policy": policy.block(),
            "hits": [
                {
                    **_passage_payload(
                        hits[found.key],
                        terms,
                        request.excerpt_chars,
                        enrichment_id,
                        association,
                        ranked=found,
                        matched=spans.get(found.key),
                    ),
                    **self._labels(policy, request, hits[found.key], features.get(found.key)),
                    "original_mirror": self._original(
                        request.project_id,
                        found.key[0],
                        found.key[1],
                        current_etag=hits[found.key].source_etag,
                        requested_etag=hits[found.key].source_etag,
                    ),
                }
                for found, association in kept
            ],
            "explanation": explanation.value,
            "warnings": warnings,
            "cursor_state": None,
            "next_cursor": next_cursor,
        }

    # --- ranking v4 (WP-PDI-16) -----------------------------------------------------

    def _ranking_digest(self) -> str:
        """The ranking parameters and lexicon version a cursor was issued under (F9)."""
        described = self._ranking.describe() | {
            "lexicon": LEXICON_VERSION,
            "authority_scope": SCOPE_VOCABULARY_VERSION,
        }
        encoded = json.dumps(described, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]

    def _role(self, project_id: str, hit: PassageHit) -> RoleInference:
        """The role of `hit`'s document version (`document_roles`), cached per project.

        Deterministic per version (cc1 F7): the content cue is read from the
        version's opening (its first passage, `_load_roles`), never from the
        passage a query happened to find.
        """
        key = (project_id, hit.drive_id, hit.item_id, hit.version_key)
        found = self._roles.get(key)
        if found is None:
            self._load_roles(project_id, [hit])
            found = self._roles[key]
        return found

    def _load_roles(self, project_id: str, found: Sequence[PassageHit]) -> None:
        """Infer the roles of `found`'s versions in one batch (their openings)."""
        missing = {
            (project_id, hit.drive_id, hit.item_id, hit.version_key): hit
            for hit in found
            if (project_id, hit.drive_id, hit.item_id, hit.version_key) not in self._roles
        }
        if not missing:
            return
        openings = self._repository.opening_texts(
            self._principal,
            project_id,
            sorted({hit.version_key for hit in missing.values()}),
            CONTENT_WINDOW,
        )
        for key, hit in missing.items():
            self._roles[key] = infer_role(
                name=hit.item_name,
                path=hit.tree_path,
                doc_type=hit.doc_type,
                text=openings.get(hit.version_key),
            )

    def _revision_warning(
        self,
        policy: AssociationPolicy,
        project_id: str,
        page: Sequence[PassageHit],
        warnings: list[str],
    ) -> None:
        """Judge the served page's revisions; warn when one was served `unknown`
        because its judgment raised (cc3 C2-1)."""
        self._revision_status(policy, project_id, page)
        if any(
            (project_id, hit.drive_id, hit.item_id, hit.version_key) in self._unjudged
            for hit in page
        ):
            warnings.append(REVISION_UNAVAILABLE)

    def _revision_status(
        self, policy: AssociationPolicy, project_id: str, found: Sequence[PassageHit]
    ) -> None:
        """Load the revision status of every document version in `found` (`revisions`).

        Historical versions are `superseded` by definition (a newer version is
        current). Current ones are judged against the visible current files of
        their folders: siblings the policy would not serve are left out, so a
        hidden newer revision is never disclosed and never decides. Only a
        document whose name carries a revision token needs a read (cc1 F3), and
        only its family's candidates are read (cc2 RR-1). A folder is paged
        until read in full; one holding more than `REVISION_SIBLINGS` visible
        family members decides nothing (cc1 F4), and hidden ones are never
        counted (cc2 RR-4).

        Defensive boundary (cc3 C2-1): a judgment that raises never fails the
        read. The document it concerns is served `revision_state: unknown`, the
        page warns `revision_state_unavailable` (`_revision_warning`), and one
        log line counts the documents and names the error types (no name, no
        path). A store failure is not a judgment and propagates.
        """
        failures: list[str] = []

        def unjudged(key: tuple[str, str, str, str], error: Exception) -> None:
            self._revisions[key] = Status(RevisionState.UNKNOWN, None)
            self._unjudged.add(key)
            failures.append(type(error).__name__)

        wanted: dict[tuple[str, str], PassageHit] = {}
        plain: list[PassageHit] = []
        families: set[tuple[str, str, str, str]] = set()
        leads: dict[tuple[str, str], set[str]] = {}
        for hit in found:
            key = (project_id, hit.drive_id, hit.item_id, hit.version_key)
            if key in self._revisions:
                continue
            if hit.historical:
                self._revisions[key] = Status(RevisionState.SUPERSEDED, "historical_version")
                continue
            if (
                hit.tree_path is None
                or hit.item_name is None
                # A pool passage the policy will not serve never joins a family.
                or not policy.effective(
                    hit.drive_id, hit.item_id, hit.source_etag, hit.tree_path
                ).served
            ):
                self._revisions[key] = Status(RevisionState.UNKNOWN, None)
                continue
            try:
                if revision_of(hit.item_name) is None:
                    plain.append(hit)
                    continue
                # Only a member of a wanted document's family can decide
                # anything, so only those families are read (cc2 RR-1): per
                # folder, the names keyed by a lead a wanted family's member can
                # carry (`revisions.family_leads`).
                family = family_key(hit.drive_id, hit.tree_path, hit.item_name)
                carried = family_leads(hit.drive_id, hit.tree_path, hit.item_name)
            except Exception as error:  # cc3 C2-1: judged `unknown`
                unjudged(key, error)
                continue
            wanted[(hit.drive_id, hit.item_id)] = hit
            families.add(family)
            if "/" in hit.tree_path:
                leads.setdefault((hit.drive_id, hit.tree_path.rsplit("/", 1)[0]), set()).update(
                    carried
                )
        # No token: a superseded folder is the only basis there can be (no
        # family without tokens, so one judgment for them all).
        try:
            alone = revision_states(
                [
                    Sibling(hit.drive_id, hit.item_id, hit.item_name or "", hit.tree_path or "")
                    for hit in plain
                ],
                (),
            )
        except Exception as error:  # cc3 C2-1: judged `unknown`
            for hit in plain:
                unjudged((project_id, hit.drive_id, hit.item_id, hit.version_key), error)
            plain = []
            alone = {}
        for hit in plain:
            self._revisions[(project_id, hit.drive_id, hit.item_id, hit.version_key)] = alone.get(
                (hit.drive_id, hit.item_id), Status(RevisionState.UNKNOWN, None)
            )
        if wanted:
            self._family_status(policy, project_id, wanted, families, leads, unjudged)
        if failures:
            _LOGGER.warning(
                "pdi revision judgment degraded documents=%d errors=%s",
                len(failures),
                ",".join(sorted(set(failures))),
            )

    def _family_status(
        self,
        policy: AssociationPolicy,
        project_id: str,
        wanted: Mapping[tuple[str, str], PassageHit],
        families: Collection[tuple[str, str, str, str]],
        leads: Mapping[tuple[str, str], set[str]],
        unjudged: Callable[[tuple[str, str, str, str], Exception], None],
    ) -> None:
        """The revision status of the tokened documents in `wanted` (`_revision_status`).

        A store failure propagates (the transaction is lost); a judgment that
        raises leaves the documents it concerns `unknown` (cc3 C2-1): a sibling
        name that cannot be judged leaves every wanted document of its folder
        `unknown` (it might have been a member).
        """
        siblings: list[Sibling] = []
        served: dict[tuple[str, str], int] = dict.fromkeys(leads, 0)
        truncated: set[tuple[str, str]] = set()
        broken: dict[tuple[str, str], Exception] = {}
        after: dict[tuple[str, str], str] = {}
        pending = set(leads)
        while pending:
            rows = self._repository.folder_siblings(
                self._principal,
                project_id,
                [
                    (drive, folder, lead)
                    for drive, folder in pending
                    for lead in leads[(drive, folder)]
                ],
                REVISION_SIBLINGS,
                after,
            )
            read: dict[tuple[str, str], list[str]] = {}
            members = []
            for drive, item, etag, name, path in rows:
                folder = (drive, path.rsplit("/", 1)[0] if "/" in path else "")
                read.setdefault(folder, []).append(item)
                try:
                    member = (
                        revision_of(name) is not None and family_key(drive, path, name) in families
                    )
                except Exception as error:  # cc3 C2-1: folder undecided
                    broken.setdefault(folder, error)
                    continue
                if member:
                    members.append((folder, Sibling(drive, item, name, path), etag))
            policy.prepare((m.drive_id, m.item_id, etag, m.path) for _, m, etag in members)
            for folder, member_row, etag in members:
                # Siblings the policy would not serve are left out and never
                # counted (cc2 RR-4): a hidden sibling never flips a state.
                if policy.effective(
                    member_row.drive_id, member_row.item_id, etag, member_row.path
                ).served:
                    siblings.append(member_row)
                    served[folder] += 1
            for folder in list(pending):
                if served[folder] > REVISION_SIBLINGS:
                    # More visible members than one read decides on (cc1 F4).
                    truncated.add(folder)
                    pending.discard(folder)
                elif len(read.get(folder, ())) < REVISION_SIBLINGS:
                    pending.discard(folder)
                else:
                    # The store's item order: the last row read, not Python's max.
                    after[folder] = read[folder][-1]
        documents = [
            Sibling(hit.drive_id, hit.item_id, hit.item_name or "", hit.tree_path or "")
            for hit in wanted.values()
        ]
        try:
            states = revision_states(documents, siblings, truncated)
        except Exception as error:  # cc3 C2-1: judged `unknown`
            for hit in wanted.values():
                unjudged((project_id, hit.drive_id, hit.item_id, hit.version_key), error)
            return
        for (drive, item), hit in wanted.items():
            key = (project_id, drive, item, hit.version_key)
            path = hit.tree_path or ""
            failed = broken.get((drive, path.rsplit("/", 1)[0] if "/" in path else ""))
            if failed is not None:
                unjudged(key, failed)
                continue
            self._revisions[key] = states.get((drive, item), Status(RevisionState.UNKNOWN, None))

    def _rerank(
        self,
        policy: AssociationPolicy,
        request: ContentSearchRequest,
        found: Sequence[Ranked[_Key]],
        hits: Mapping[_Key, PassageHit],
        lexical_ranks: Mapping[_Key, int],
        *,
        base: int,
        span: int,
        into: dict[_Key, _Features],
    ) -> list[Ranked[_Key]]:
        """One band of the pool in ranking v4's order (`domain.project_documents.ranking`)."""
        if not found:
            return []
        roles = requested_roles([group.forms for group in request.query.groups])
        groups = content_groups([group.forms for group in request.query.groups])
        listed = [hits[entry.key] for entry in found]
        policy.prepare(
            (hit.drive_id, hit.item_id, hit.source_etag, hit.tree_path) for hit in listed
        )
        self._revision_status(policy, request.project_id, listed)
        if roles:
            # A role only ranks when the query names one (`role_match`); the
            # served page's roles are loaded for its labels (cc1 F3).
            self._load_roles(request.project_id, listed)
        candidates: list[Candidate[_Key]] = []
        for entry, hit in zip(found, listed, strict=True):
            role = self._role(request.project_id, hit) if roles else OTHER
            revision = self._revisions[
                (request.project_id, hit.drive_id, hit.item_id, hit.version_key)
            ]
            effective = policy.in_passage(
                policy.effective(hit.drive_id, hit.item_id, hit.source_etag, hit.tree_path),
                hit.text,
                name=hit.item_name,
                path=hit.tree_path,
            )
            candidates.append(
                Candidate(
                    key=entry.key,
                    document=(hit.drive_id, hit.item_id, hit.version_key),
                    lexical_rank=lexical_ranks.get(entry.key, entry.lexical_rank),
                    semantic_rank=entry.semantic_rank,
                    signals=passage_signals(hit.text, groups, roles),
                    name_coverage=name_coverage(hit.item_name, hit.tree_path, groups),
                    role=role,
                    role_match=role.confidence if role.role in roles else 0.0,
                    page=page_preference(hit.locator),
                    superseded=revision.state is RevisionState.SUPERSEDED,
                    authority_rank=rank(effective),
                    order=entry.key,
                )
            )
        by_key = {entry.key: entry for entry in found}
        placed = place(candidates, self._ranking, base=base, span=span)
        detail = {candidate.key: candidate for candidate in candidates}
        for spot in placed:
            candidate = detail[spot.key]
            into[spot.key] = _Features(
                relevance=spot.relevance,
                round=spot.round,
                lexical_rank=candidate.lexical_rank,
                signals=candidate.signals,
                name_coverage=candidate.name_coverage,
                role_match=candidate.role_match,
                authority_rank=candidate.authority_rank,
            )
        return [replace(by_key[spot.key], score=spot.score) for spot in placed]

    def _labels(
        self,
        policy: AssociationPolicy,
        request: ContentSearchRequest,
        hit: PassageHit,
        features: _Features | None = None,
    ) -> dict[str, object]:
        """The additive WP-PDI-16 fields of one passage hit: role, revision, ranking."""
        self._revision_status(policy, request.project_id, [hit])
        role = self._role(request.project_id, hit)
        revision = self._revisions[(request.project_id, hit.drive_id, hit.item_id, hit.version_key)]
        return {
            "role": role.role.value,
            "role_basis": role.basis(),
            "revision_state": revision.state.value,
            "revision_basis": revision.basis(),
            "ranking": None if features is None else features.block(),
        }

    # --- family and related (WP-PDI-5) ----------------------------------------------

    def _require_item(self, project_id: str, drive_id: str, item_id: str) -> None:
        record = self._repository.item_record(self._principal, project_id, drive_id, item_id)
        if record is None or record.withheld:
            raise NotFoundError(SafeDetail.ITEM_ID)

    def _served_subject(
        self, policy: AssociationPolicy, project_id: str, drive_id: str, item_id: str
    ) -> Effective:
        """WP-PDI-14: a family/related subject the policy serves, else `not_found`."""
        current = self._repository.current_item(self._principal, project_id, drive_id, item_id)
        found = policy.admit(
            drive_id,
            item_id,
            None if current is None else current.source_etag,
            None if current is None else current.tree_path,
        )
        if found is None:
            raise NotFoundError(SafeDetail.ITEM_ID)
        return found

    @staticmethod
    def _labelled(document: Mapping[str, object], association: Effective) -> dict[str, object]:
        """A relation page's document endpoint with its association and label."""
        web_url = document.get("web_url")
        name = document.get("name")
        return {
            **document,
            **association_fields(association),
            "citation": _document_citation(
                web_url if isinstance(web_url, str) else None,
                str(document.get("drive_id")),
                str(document.get("item_id")),
                name if isinstance(name, str) else None,
                association,
            ),
        }

    def _screen_related(self, policy: AssociationPolicy, rows: object) -> list[dict[str, object]]:
        """`related` rows without an `unrelated` document endpoint, the rest labelled."""
        listed = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        documents = [
            row
            for row in listed
            if isinstance(row.get("other"), dict) and row["other"].get("kind") == "document"
        ]
        kept = {
            id(row): association
            for row, association in policy.screen(
                documents,
                lambda row: (
                    str(row["other"].get("drive_id")),
                    str(row["other"].get("item_id")),
                    _text_or_none(row["other"].get("source_etag")),
                    None,
                ),
            )
        }
        shown: list[dict[str, object]] = []
        for row in listed:
            other = row.get("other")
            if isinstance(other, dict) and other.get("kind") == "document":
                if id(row) not in kept:
                    continue
                row = {**row, "other": self._labelled(other, kept[id(row)])}
            shown.append(row)
        return shown

    def _screen_members(
        self, policy: AssociationPolicy, members: object
    ) -> list[dict[str, object]]:
        """`family` members without the `unrelated` ones, the rest labelled."""
        listed = (
            [member for member in members if isinstance(member, dict)]
            if isinstance(members, list)
            else []
        )
        return [
            self._labelled(member, association)
            for member, association in policy.screen(
                listed,
                lambda member: (
                    str(member.get("drive_id")),
                    str(member.get("item_id")),
                    _text_or_none(member.get("source_etag")),
                    None,
                ),
            )
        ]

    def _relation_pages(
        self, status: ProjectStatus, policy: AssociationPolicy | None = None
    ) -> RelationPages | None:
        if self._relations is None:
            return None
        content = _active(status, PublicationKind.CONTENT)
        return RelationPages(
            self._relations,
            principal_id=self._principal,
            project_id=status.project_id,
            content_enabled=content is not None and content.enabled,
            native=self._native,
            # WP-PDI-14 cc1 (F2): summaries, family ids and endpoints are
            # computed over the policy-visible members only.
            hidden=None if policy is None else policy.hides,
        )

    def _relation_block(self, status: ProjectStatus) -> dict[str, object]:
        pages = self._relation_pages(status)
        if pages is None:
            return {"readiness": RELATIONS_NOT_BUILT, "rules_version": None}
        return pages.readiness()[1]

    def family(self, request: FamilyRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        policy: AssociationPolicy = self._policy(request.project_id)
        if request.drive_id is not None and request.item_id is not None:
            self._require_item(request.project_id, request.drive_id, request.item_id)
            self._served_subject(policy, request.project_id, request.drive_id, request.item_id)
        envelope = self._envelope(status)
        base = {
            **envelope,
            "family_id": request.family_id,
            "drive_id": request.drive_id,
            "item_id": request.item_id,
            "authority": AUTHORITY,
        }
        pages = self._relation_pages(status, policy)
        readiness, block = (RELATIONS_NOT_BUILT, {}) if pages is None else pages.readiness()
        if pages is None or readiness == RELATIONS_NOT_BUILT:
            if request.cursor is not None:
                refuse_cursor_without_pages()
            return {
                **base,
                "readiness": RELATIONS_NOT_BUILT,
                "readiness_owner": _RELATIONS_OWNER,
                "families": [],
                "members": [],
                "explanation": RELATIONS_NOT_BUILT,
                "warnings": [],
                "cursor_state": None,
                "next_cursor": None,
            }
        base["readiness"] = readiness
        base["relations"] = block
        generations = {**_generations(status), "relations": _text_or_none(block["generation"])}
        binding, scope, cursor, stale = self._continue(
            FAMILY, request.project_id, request.cursor, request.binding(), generations, 5
        )
        if stale:
            return {**self._stale_page(base, "members"), "families": []}
        family_ids = pages.family_ids(request.family_id, request.drive_id, request.item_id)
        page = pages.family(
            family_ids,
            include_history=request.include_history,
            limit=request.limit,
            after=None if cursor is None else member_position(cursor.position),
            cursor=encoder(binding, scope),
        )
        page["members"] = self._screen_members(policy, page.get("members"))
        policy.log_counts(FAMILY)
        return {
            **base,
            **page,
            "association_policy": policy.block(),
            "cursor_state": None,
        }

    def related(self, request: RelatedRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        self._require_item(request.project_id, request.drive_id, request.item_id)
        policy: AssociationPolicy = self._policy(request.project_id)
        subject = self._served_subject(
            policy, request.project_id, request.drive_id, request.item_id
        )
        base = {
            **self._envelope(status),
            "drive_id": request.drive_id,
            "item_id": request.item_id,
            "direction": request.direction,
            "authority": AUTHORITY,
        }
        pages = self._relation_pages(status, policy)
        readiness, block = (RELATIONS_NOT_BUILT, {}) if pages is None else pages.readiness()
        if pages is None or readiness == RELATIONS_NOT_BUILT:
            if request.cursor is not None:
                refuse_cursor_without_pages()
            return {
                **base,
                "readiness": RELATIONS_NOT_BUILT,
                "readiness_owner": _RELATIONS_OWNER,
                "related": [],
                "explanation": RELATIONS_NOT_BUILT,
                "warnings": [],
                "cursor_state": None,
                "next_cursor": None,
            }
        base["readiness"] = readiness
        base["relations"] = block
        generations = {**_generations(status), "relations": _text_or_none(block["generation"])}
        binding, scope, cursor, stale = self._continue(
            RELATED, request.project_id, request.cursor, request.binding(), generations, 3
        )
        if stale:
            return self._stale_page(base, "related")
        page = pages.related(
            drive_id=request.drive_id,
            item_id=request.item_id,
            direction=request.direction,
            relation_types=request.relation_types,
            statuses=request.statuses,
            current_only=request.current_only,
            limit=request.limit,
            after=None if cursor is None else related_position(cursor.position),
            cursor=encoder(binding, scope),
        )
        page["related"] = self._screen_related(policy, page.get("related"))
        policy.log_counts(RELATED)
        return {
            **base,
            **page,
            **association_fields(subject),
            "association_policy": policy.block(),
            "cursor_state": None,
        }

    # --- changes ------------------------------------------------------------------

    def _index_admission(self, project_id: str, publication_id: str, detail: SafeDetail) -> str:
        record = self._repository.admission_of_publication(
            self._principal, project_id, PublicationKind.INDEX, publication_id
        )
        if record is None:
            raise NotFoundError(detail)
        return record.admission_id

    def changes(self, request: ChangesRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        envelope = self._envelope(status)
        repository = self._repository
        index = _active(status, PublicationKind.INDEX)
        to_id = (
            self._index_admission(
                request.project_id, request.to_publication_id, SafeDetail.TO_PUBLICATION_ID
            )
            if request.to_publication_id is not None
            else (None if index is None else index.active_admission_id)
        )
        if request.from_publication_id is not None:
            from_id: str | None = self._index_admission(
                request.project_id, request.from_publication_id, SafeDetail.FROM_PUBLICATION_ID
            )
        elif request.to_publication_id is None:
            from_id = repository.previous_admission_id(
                self._principal, request.project_id, PublicationKind.INDEX
            )
        else:
            # Only `to`: the diff into it, from the admission immediately before it.
            from_id = (
                None
                if to_id is None
                else repository.admission_before(
                    self._principal, request.project_id, PublicationKind.INDEX, to_id
                )
            )
        limitations = [
            "observed_generation_diff_not_exhaustive_audit",
            "not_observed_is_not_deletion",
        ]
        base: dict[str, object] = {
            **envelope,
            "limitations": limitations,
            "original_mirror_coverage": self._mirror_coverage(request.project_id),
        }
        if to_id is None:
            explanation = _availability(status, PublicationKind.INDEX) or Explanation.NOT_ADMITTED
            return {
                **base,
                "from_publication_id": None,
                "to_publication_id": None,
                "baseline_only": True,
                "events": [],
                "counts": {},
                "explanation": explanation.value,
                "warnings": [],
                "cursor_state": None,
                "next_cursor": None,
            }
        to_record = repository.admission_by_id(self._principal, request.project_id, to_id)
        from_record = (
            None
            if from_id is None
            else repository.admission_by_id(self._principal, request.project_id, from_id)
        )
        binding, scope, cursor, stale = self._continue(
            CHANGES,
            request.project_id,
            request.cursor,
            request.binding(),
            {"from": from_id, "to": to_id, "index": _generations(status)["index"]},
            3,
        )
        lineage = {
            "from_publication_id": None if from_record is None else from_record.publication_id,
            "to_publication_id": None if to_record is None else to_record.publication_id,
        }
        if stale:
            return {**self._stale_page({**base, **lineage}, "events"), "counts": {}}
        explanation, warnings = _explain(0, status, (PublicationKind.INDEX,), content=False)
        if from_id is None:
            # A first generation has no baseline: nothing is reported as changed.
            return {
                **base,
                **lineage,
                "baseline_only": True,
                "events": [],
                "counts": {},
                "explanation": explanation.value,
                "warnings": warnings,
                "cursor_state": None,
                "next_cursor": None,
            }
        rank = {kind: position for position, kind in enumerate(ChangeKind)}
        resume: tuple[str, str, int] | None = None
        if cursor is not None:
            drive, item, position = cursor.position
            if not (isinstance(drive, str) and isinstance(item, str) and isinstance(position, int)):
                raise InvalidRequestError(SafeDetail.CURSOR)
            resume = (drive, item, position)
        filters: _ChangeFilters = {
            "drive_id": request.drive_id,
            "library": request.library,
            "modified_from": request.modified_from,
            "modified_to": request.modified_to,
        }

        def versions(
            observed: Mapping[tuple[str, str], ObservedItem],
        ) -> dict[tuple[str, str], ItemVersion]:
            return {
                key: ItemVersion(
                    side=row.side,
                    item_kind=row.item_kind,
                    live=row.live,
                    source_etag=row.source_etag,
                    size_bytes=row.size_bytes,
                    tree_path=row.tree_path,
                )
                for key, row in observed.items()
            }

        # Bounded work per page: candidate keys are keyset paged in the store
        # (at most CHANGES_SCAN_KEYS per call); only those keys' rows are loaded
        # and run through the PDI-1 diff.
        # Screened before the limit (WP-PDI-14 cc1): each batch's events pass
        # the policy before they count toward the page.
        policy: AssociationPolicy = self._policy(request.project_id)
        events: list[tuple[tuple[Change, ObservedItem | None, ObservedItem | None], Effective]] = []
        at_or_after = None if resume is None else (resume[0], resume[1])
        # A key already fully emitted (or scanned) is skipped, never re-counted;
        # a cursor that stopped inside a key's events re-reads that key.
        previous_last: tuple[str, str] | None = (
            None if resume is None or resume[2] < len(rank) else (resume[0], resume[1])
        )
        scanned = 0
        exhausted = False
        while len(events) <= request.limit and scanned < CHANGES_SCAN_KEYS:
            wanted = CHANGES_KEY_BATCH + (0 if previous_last is None else 1)
            batch = repository.changed_item_keys(
                self._principal,
                request.project_id,
                from_id,
                to_id,
                **filters,
                at_or_after=at_or_after,
                limit=wanted,
            )
            fresh = [key for key in batch if key != previous_last]
            if not fresh:
                exhausted = True
                break
            scanned += len(fresh)
            baseline = repository.generation_items(
                self._principal, request.project_id, from_id, fresh
            )
            target = repository.generation_items(self._principal, request.project_id, to_id, fresh)
            diff = diff_generations(versions(baseline), versions(target))
            found_events: list[tuple[Change, ObservedItem | None, ObservedItem | None]] = []
            for change in sorted(
                diff.changes, key=lambda found: (found.drive_id, found.item_id, rank[found.kind])
            ):
                spot = (change.drive_id, change.item_id, rank[change.kind])
                if resume is not None and spot <= resume:
                    continue
                if request.kinds is not None and change.kind.value not in request.kinds:
                    continue
                key = (change.drive_id, change.item_id)
                found_events.append((change, baseline.get(key), target.get(key)))
            events.extend(policy.screen(found_events, _change_ref))
            previous_last = fresh[-1]
            at_or_after = previous_last
            if len(batch) < wanted:
                exhausted = True
                break
        page = events[: request.limit]
        next_cursor = None
        if len(events) > request.limit:
            last = page[-1][0][0]
            next_cursor = encode_cursor(
                ReadCursor(binding, scope, (last.drive_id, last.item_id, rank[last.kind]))
            )
        elif not exhausted and previous_last is not None:
            # The scan bound was reached first: resume after the last scanned key.
            next_cursor = encode_cursor(
                ReadCursor(binding, scope, (previous_last[0], previous_last[1], len(rank)))
            )
            warnings.append("changes_scan_bounded")
        counts: dict[str, int] | None = None
        if cursor is None:
            if not policy.may_exclude():
                counts = {
                    kind: count
                    for kind, count in repository.change_counts(
                        self._principal, request.project_id, from_id, to_id, **filters
                    ).items()
                    if request.kinds is None or kind in request.kinds
                }
            else:
                # An `unrelated` decision exists: count the visible events only.
                counts = self._visible_change_counts(policy, request, from_id, to_id, versions)
                if counts is None:
                    warnings.append("change_counts_unavailable_association_scan_bounded")
        # An event is judged at the version it shows (`_change_ref`); its other
        # version can be decided separately (a version-scoped `unrelated` record
        # on the older eTag): a hidden older version's block is withheld, never
        # served beside a visible newer row (WP-PDI-16 cc1, the WP-PDI-14
        # invariant on `before`).
        kept = [
            (
                (
                    change,
                    before
                    if before is None
                    or policy.effective(
                        change.drive_id, change.item_id, before.source_etag, before.tree_path
                    ).served
                    else None,
                    after,
                ),
                association,
            )
            for (change, before, after), association in page
        ]
        policy.log_counts(CHANGES)
        if kept:
            explanation = Explanation.MATCHED
        elif next_cursor is not None:
            explanation = Explanation.PARTIAL_COVERAGE
        return {
            **base,
            **lineage,
            "association_policy": policy.block(),
            "baseline_only": False,
            "events": [
                {
                    "kind": change.kind.value,
                    "drive_id": change.drive_id,
                    "item_id": change.item_id,
                    "library": change.side,
                    "item_kind": change.item_kind,
                    "before": _version(before),
                    "after": _version(after),
                    "evidence_kind": EvidenceKind.INDEXED_METADATA.value,
                    **association_fields(association),
                    "citation": _change_citation(
                        change.drive_id, change.item_id, before, after, association
                    ),
                    **lineage,
                }
                for (change, before, after), association in kept
            ],
            # Counted once, on the first page (continuations carry `null`).
            "counts": None if counts is None else dict(sorted(counts.items())),
            "explanation": explanation.value,
            "warnings": warnings,
            "cursor_state": None,
            "next_cursor": next_cursor,
        }

    def _visible_change_counts(
        self,
        policy: AssociationPolicy,
        request: ChangesRequest,
        from_id: str,
        to_id: str,
        versions: Callable[
            [Mapping[tuple[str, str], ObservedItem]], dict[tuple[str, str], ItemVersion]
        ],
    ) -> dict[str, int] | None:
        """`changes.counts` over the events the policy serves (WP-PDI-14 cc1, F3).

        WP-PDI-16 (R4), set-based: the SQL counts of every event minus the SQL
        counts of the events of the items the policy hides. Only items a live
        decision names can be hidden (`AssociationPolicy.exclusion_candidates`),
        so only those are diffed and screened (each item's events show one
        version, `_change_ref`); a constant number of statements whatever the
        size of the diff. With an excluding path rule (any item can be hidden)
        the bounded scan below is kept: the same keyset scan and diff as the
        page, over every changed key, at most `CHANGES_COUNT_SCAN_KEYS`; past it
        `None` (the answer says so), never a count that includes an `unrelated`
        document.
        """
        repository = self._repository
        filters: _ChangeFilters = {
            "drive_id": request.drive_id,
            "library": request.library,
            "modified_from": request.modified_from,
            "modified_to": request.modified_to,
        }
        candidates = policy.exclusion_candidates()
        if candidates is not None:
            hidden: list[tuple[str, str]] = []
            for start in range(0, len(candidates), 500):
                batch = candidates[start : start + 500]
                baseline = repository.generation_items(
                    self._principal, request.project_id, from_id, batch
                )
                target = repository.generation_items(
                    self._principal, request.project_id, to_id, batch
                )
                for key in batch:
                    version = target.get(key) or baseline.get(key)
                    if version is not None and policy.hides(
                        key[0], key[1], version.source_etag, version.tree_path
                    ):
                        hidden.append(key)
            every = repository.change_counts(
                self._principal, request.project_id, from_id, to_id, **filters
            )
            minus = repository.change_counts(
                self._principal, request.project_id, from_id, to_id, **filters, keys=hidden
            )
            return {
                kind: count - minus.get(kind, 0)
                for kind, count in every.items()
                if (request.kinds is None or kind in request.kinds) and count - minus.get(kind, 0)
            }
        counts: dict[str, int] = {}
        at: tuple[str, str] | None = None
        scanned = 0
        while True:
            wanted = CHANGES_KEY_BATCH + (0 if at is None else 1)
            batch = repository.changed_item_keys(
                self._principal,
                request.project_id,
                from_id,
                to_id,
                drive_id=request.drive_id,
                library=request.library,
                modified_from=request.modified_from,
                modified_to=request.modified_to,
                at_or_after=at,
                limit=wanted,
            )
            fresh = [key for key in batch if key != at]
            if not fresh:
                return counts
            scanned += len(fresh)
            if scanned > CHANGES_COUNT_SCAN_KEYS:
                return None
            baseline = repository.generation_items(
                self._principal, request.project_id, from_id, fresh
            )
            target = repository.generation_items(self._principal, request.project_id, to_id, fresh)
            diff = diff_generations(versions(baseline), versions(target))
            shown = [
                (change, baseline.get(key), target.get(key))
                for change in diff.changes
                if request.kinds is None or change.kind.value in request.kinds
                for key in [(change.drive_id, change.item_id)]
            ]
            for (change, _, _), _effective in policy.screen(shown, _change_ref):
                counts[change.kind.value] = counts.get(change.kind.value, 0) + 1
            at = fresh[-1]
            if len(batch) < wanted:
                return counts

    # --- coverage and status ----------------------------------------------------------

    def coverage(self, request: CoverageRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        libraries = self._repository.library_coverage(self._principal, request.project_id)
        if request.library is not None:
            libraries = [row for row in libraries if row.library_side == request.library]
        content = status.content
        index = _active(status, PublicationKind.INDEX)
        enrichment = _active(status, PublicationKind.ENRICHMENT)

        def join(counts: CoverageCounts | None) -> dict[str, object] | None:
            if counts is None:
                return None
            return {
                "categories": dict(sorted(counts.categories.items())),
                "live_files": counts.live_files,
                "files_without_row": counts.files_without_row,
            }

        semantic = self._semantic_block(request.project_id)
        # WP-PDI-14 cc1 (F3): the inventory counts below are catalog health
        # (what was admitted), not served evidence; the current files the
        # association policy withholds are counted beside them, per library, so
        # `served_current_files` is the policy-visible count.
        excluded = self._excluded_current_files(request.project_id)
        return {
            **self._envelope(status),
            "original_mirror_coverage": self._mirror_coverage(request.project_id),
            "association_policy": {
                "version": POLICY_VERSION,
                "excluded_current_files": sum(excluded.values()),
                "counts_are": "catalog_inventory_including_excluded",
            },
            "libraries": [
                {
                    "library": row.library_side,
                    "drive_id": row.drive_id,
                    "inventory": {
                        "current_files": row.current_files,
                        "association_excluded_current_files": excluded.get(row.drive_id, 0),
                        "served_current_files": row.current_files - excluded.get(row.drive_id, 0),
                    },
                    "enrichment": {
                        "enriched_files": row.enriched_files,
                        "unenriched_files": row.current_files - row.enriched_files,
                        "joins": dict(row.enrichment_joins),
                    },
                    "content": {
                        "items": row.content_items,
                        "coverage": dict(row.content_coverage),
                        "current_passages": row.current_passages,
                    },
                }
                for row in libraries
            ],
            "totals": {
                "current_files": sum(row.current_files for row in libraries),
                "enriched_files": sum(row.enriched_files for row in libraries),
                "content_items": sum(row.content_items for row in libraries),
                "current_passages": sum(row.current_passages for row in libraries),
            },
            "inventory": {
                "current_files": status.current_files,
                "presence": dict(sorted(status.presence.items())),
                "active_admission_publication_id": None
                if index is None
                else index.active_publication_id,
            },
            "enrichment": {
                "active_publication_id": None
                if enrichment is None
                else enrichment.active_publication_id,
                "dependency_publication_id": None
                if enrichment is None
                else enrichment.dependency_publication_id,
                "dependency_join": join(status.dependency_join),
                "current_join": join(status.current_join),
            },
            "content": None
            if content is None
            else {
                "head_publication_id": content.head_publication_id,
                "chain_depth": content.chain_depth,
                "objects": content.objects,
                "objects_valid": content.objects_valid,
                "objects_invalidated": content.objects_invalidated,
                "stale_objects": content.stale_objects,
                "current_items": content.current_items,
                "current_variants": content.current_variants,
                "current_passages": content.current_passages,
                "coverage": dict(sorted(content.coverage.items())),
            },
            "classification": self._classification_coverage(request.project_id),
            "lexical_readiness": "ready" if content and content.current_passages else "empty",
            "semantic_readiness": semantic["readiness"],
            "semantic": semantic,
            "relation_readiness": self._relation_block(status)["readiness"],
            "relations": self._relation_block(status),
        }

    def _excluded_current_files(self, project_id: str) -> dict[str, int]:
        """Current files the association policy withholds, per drive (none: `{}`)."""
        policy: AssociationPolicy = self._policy(project_id)
        if not policy.may_exclude():
            return {}
        current = self._repository.current_item_versions(self._principal, project_id)
        policy.prepare(current)
        found: dict[str, int] = {}
        for drive, item, etag, path in current:
            if policy.hides(drive, item, etag, path):
                found[drive] = found.get(drive, 0) + 1
        return found

    def _classification_coverage(self, project_id: str) -> dict[str, object] | None:
        """WP-PDI-11: legacy and native coverage of the current files, kept apart."""
        found = (
            None
            if self._classifications is None
            else self._classifications.classification_coverage(self._principal, project_id)
        )
        if found is None:
            return None
        return {
            "current_files": found.current_files,
            "legacy": found.legacy,
            "native": found.native,
            "overlap": found.overlap,
            "legacy_only": found.legacy - found.overlap,
            "native_only": found.native - found.overlap,
            "neither": found.current_files - found.legacy - found.native + found.overlap,
            "native_by_status": dict(found.native_by_status),
            "native_model_by_state": dict(found.model_by_state),
        }

    def status(self, request: StatusRequest) -> dict[str, object]:
        status = self._status(request.project_id)
        now = self._now
        kinds: dict[str, object] = {}
        for kind, found in status.kinds.items():
            kinds[kind.value] = {
                "enabled": found.enabled,
                "readiness": found.readiness,
                "availability": (_availability(status, kind) or Explanation.MATCHED).value.replace(
                    "matched", "available"
                ),
                "pointer_state": found.pointer_state.value,
                "observed_publication_id": found.observed_publication_id,
                "pending_reason": found.pending_reason,
                "active_publication_id": found.active_publication_id,
                "dependency_publication_id": found.dependency_publication_id,
                "dependency_state": found.dependency_state,
                "source_observed_utc": _iso(found.source_observed_utc),
                "source_sync_age_seconds": _age(now, found.source_observed_utc),
                "mirror_committed_utc": _iso(found.committed_utc),
                "mirror_age_seconds": _age(now, found.committed_utc),
                "pointer_observed_utc": _iso(found.observed_at),
                "admitted_utc": _iso(found.admitted_at),
                "activated_utc": _iso(found.activated_at),
                "admission_age_seconds": _age(now, found.activated_at),
                "attempts": found.attempts,
                "last_attempt_utc": _iso(found.last_attempt_at),
                "last_success_utc": _iso(found.last_success_at),
                "last_failure_utc": _iso(found.last_failure_at),
                "failure_code": found.failure_code,
                "next_attempt_utc": _iso(found.next_attempt_at),
            }
        content = status.content
        semantic = self._semantic_block(request.project_id)
        mirror = self._mirror_coverage(request.project_id)
        relations = self._relation_block(status)
        return {
            **self._envelope(status),
            "registry_revision": status.registry_revision,
            "observed_utc": now.isoformat(),
            "kinds": kinds,
            "current_files": status.current_files,
            "original_mirror_coverage": mirror,
            "downstream": {
                "lexical_metadata": "ready"
                if _publication(status, PublicationKind.INDEX)
                else "not_ready",
                "lexical_passages": "ready"
                if content is not None and content.current_passages
                else "not_ready",
                "semantic": semantic["readiness"],
                "relations": relations["readiness"],
            },
            "semantic": semantic,
            "consumers": self._consumers(status, semantic, mirror, relations),
            "association": association_status(
                self._repository, principal_id=self._principal, project_id=request.project_id
            ),
        }

    def _consumers(
        self,
        status: ProjectStatus,
        semantic: Mapping[str, object],
        mirror: Mapping[str, object],
        relations: Mapping[str, object],
    ) -> dict[str, object]:
        """WP-PDI-7 (PDI-PLAT-18): every native consumer's health, kept apart.

        Readiness words, closed reason codes, counts and instants only. A
        consumer whose state this repository cannot read says `unavailable`.
        """
        health = self._repository.consumer_health(self._principal, status.project_id)
        admission = {
            kind.value: {
                "readiness": found.readiness,
                "last_attempt_utc": _iso(found.last_attempt_at),
                "last_success_utc": _iso(found.last_success_at),
                "pending_reason": found.pending_reason,
                "failure_code": found.failure_code,
                "next_attempt_utc": _iso(found.next_attempt_at),
            }
            for kind, found in status.kinds.items()
        }
        consumers: dict[str, object] = {
            "admission": admission,
            "mirror": {"readiness": mirror.get("readiness")},
            "semantic": {
                key: semantic.get(key)
                for key in ("readiness", "last_pass_utc", "last_outcome", "last_success_utc")
            },
            "relations": {
                "readiness": relations.get("readiness"),
                "last_outcome": relations.get("last_outcome"),
                "last_success_utc": relations.get("last_success_utc"),
            },
            "context": {"readiness": context_readiness(self._context_enabled)},
        }
        if health is None:
            unavailable = {"readiness": "unavailable"}
            consumers.update(
                extraction=unavailable, classification=unavailable, content_writer=unavailable
            )
            return consumers
        extraction = health.extraction
        consumers["extraction"] = _queue_block(
            extraction,
            job_readiness(
                extraction.by_status,
                EXTRACTION_WAITING,
                blocked=sum(_counts(extraction, "blocked_by_reason").values()),
            ),
        )
        classification = health.classification
        model = model_readiness(_counts(classification, "by_model_state"))
        consumers["classification"] = {
            **_queue_block(
                classification,
                job_readiness(classification.by_status, CLASSIFICATION_WAITING, model=model),
            ),
            "model_readiness": model.value,
        }
        writer = health.writer
        consumers["content_writer"] = {
            "readiness": writer_readiness(writer).value,
            **(
                {}
                if writer is None
                else {
                    "claimed": writer.claimed,
                    "attempts": writer.attempts,
                    "failures": writer.failures,
                    "failure_code": writer.failure_code,
                    "last_outcome": writer.last_outcome,
                    "last_pass_utc": _iso(writer.last_pass_at),
                    "next_attempt_utc": _iso(writer.next_attempt_at),
                    "last_publication_id": writer.last_publication_id,
                    "last_admitted_publication_id": writer.last_admitted_publication_id,
                }
            ),
        }
        return consumers

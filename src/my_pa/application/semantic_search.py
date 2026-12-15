"""`knowledge.semantic_search`: the vector index, read under the caller's own grants (WP-LMR-2).

One question: which of the Principal's own sources are closest in meaning to a
query. The answer is the best chunk of each source, ordered by score, with a bounded
snippet of the text that chunk was embedded from.

**Per-kind admission.** A `knowledge.semantic_search` grant admits nothing on its
own. `SOURCE_KIND_READS` names, for every source kind the index may hold, the read
capability that already governs reading that kind's text; a kind is searched only
when that capability is served by this composition and, for a caller with a grant
set, granted for one of its permitted purposes. A requested kind that fails either
test is *excluded* with its reason, never an error, so a client learns what it did
not search. A remote transport without a grant set admits no kind (fails closed, as
`context.prepare`'s Knowledge Assertion plane does).

**Searchable kinds.** A kind is searchable only while it has a `SOURCE_KIND_READS`
entry (`SEARCHABLE_KINDS`); one without is outside the request schema, a request
naming it is `invalid_request`, and an unfiltered search never reaches it.
`standup_item` (indexed since WP-SUS-1) became searchable with WP-SUS-2, governed by
`standup_signals.pack`.

**Opt-in kinds (WP-PDI-6, PLAT-15).** `OPT_IN_KIND_READS` names kinds a request
must name explicitly in `source_kinds`, with a `project_id`: an unfiltered
search never reaches them, so a caller that does not ask sees exactly the
answer it saw before. `project_document_passage` is the first: the current
captured passages of the project's registered documents, governed by
`project_documents.content_search` and served only while
`MY_PA_PDI_CONTEXT_ENABLED` is on (else `not_served`). Its hits do not come from
the shared `nearest` scan: the service answers them through the PDI passage
read (`project_documents.content_search`, `semantic` mode), which applies the
project scope, withholding and exact current-version guard to the corpus
before any chunk is scored, and returns the stored passage at its own locator.
They merge into `hits` by cosine. When that project's semantic index cannot
score (switch, readiness, model), no PDI hit is presented as semantic: labelled
lexical matches are listed apart in `project_document_fallback_hits`, and the
`project_document` block names the reason.

**The entity filter (WP-ELR-2a).** `entity_ids` (1 to `MAX_ENTITY_IDS` entity
ids) keeps only sources that the derived link table (`source_entity_links`,
WP-ELR-1) links, for the same Principal, to *any* of them under one of
`link_roles`. The roles default to `DEFAULT_CONSUMER_ROLES`, every role but
`mention`: participant links (sender, recipient, cc, attendee, organizer,
speaker, member, bic, responsible) were verified accurate, while about half the
mention links sit in distribution lists and digests, so `mention` is read only
when the caller names it. The filter is an SQL prefilter (an `EXISTS` over the
link table), so it narrows the candidates before scoring rather than dropping
hits after. A searched kind that carries no links at all (`entity`,
`managed_document`, `file`: no resolver is registered for it) cannot match; it
moves to `excluded_kinds` with `not_linkable` rather than silently returning
nothing. `link_roles` without `entity_ids` is `invalid_request`. A request
without `entity_ids` is answered exactly as before: no prefilter, no
`entity_filter` field.

**The query** is embedded through `LocalModelPort` exactly as the index sweep embeds
a document chunk: the raw text, no instruction prefix, by the configured embed model
(the WP-LMR evaluation embedded both sides of `qwen3-embedding` the same way), and
only rows of that model are compared.

**Snippets.** The index stores no text, only `text_digest` (the SHA-256 of the
embedded chunk). A hit's text is rebuilt from the source's *current* version with
the index's own chunker; a hit whose source is gone, whose version moved on, or
whose rebuilt chunk does not match the digest is dropped and counted
(`stale_dropped`), never shown with text it was not scored on. A snippet is at most
`SNIPPET_CHARS` characters. For a remote caller the index read itself filters
knowledge assertions under R6 section 5.2's withholding, so a withheld assertion
neither takes a candidate place nor counts as a stale drop; the snippet rebuild
applies the same predicate again, should an assertion become withheld between the
two reads.

**Unavailable.** No local model composed, a probe that says it is down, or an embed
call that fails or times out (bounded by `MY_PA_LOCAL_MODEL_QUERY_TIMEOUT_S`) is
`unavailable` with `local_model` and `use_keyword_search`: the client falls back to
the keyword searches (`communications.search`, `meetings.search`,
`constraints.search`, `tasks.search`, ...).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Final, Protocol

from my_pa.application.entity_link_reads import link_roles_of
from my_pa.application.errors import InvalidRequestError, SafeDetail, UnavailableError
from my_pa.contracts.local_model import (
    EmbedRequest,
    LocalModelError,
    LocalModelPort,
)
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.search.entity_links import DEFAULT_CONSUMER_ROLES, LINKED_KINDS, LinkRole
from my_pa.domain.search.semantic_sources import (
    INDEXED_KINDS,
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_ENTITY_IDS",
    "MAX_LIMIT",
    "MAX_QUERY_CHARS",
    "OPT_IN_KIND_READS",
    "REQUESTABLE_KINDS",
    "SEARCHABLE_KINDS",
    "SEMANTIC_SEARCH_TRUST_BASIS",
    "SNIPPET_CHARS",
    "SOURCE_KIND_READS",
    "ExclusionReason",
    "KindAdmission",
    "PassageAnswer",
    "PreparedQuery",
    "SemanticIndex",
    "SemanticSearchRequest",
    "admit_kinds",
    "bound_snippet",
    "entity_filter_admission",
    "fresh_snippets",
    "hit_key",
    "hit_payload",
    "prepare_query",
    "semantic_search",
]

#: The most hits one answer carries, and the default.
MAX_LIMIT: Final = 25
DEFAULT_LIMIT: Final = 10
#: WP-ELR-2a: the most entity ids one entity filter names.
MAX_ENTITY_IDS: Final = 10
#: The longest query, in characters.
MAX_QUERY_CHARS: Final = 2000
#: The longest snippet, in characters (an ellipsis included).
SNIPPET_CHARS: Final = 400
#: The envelope's trust basis: a model ranking over digest-checked source text.
SEMANTIC_SEARCH_TRUST_BASIS: Final = ("local_model_ranking", "digest_checked_source_text")
#: Why the query is embedded (a closed word for the adapter's counts).
_PURPOSE: Final = "search"

#: Every source kind and the read capability that governs reading its text. The
#: index never discloses more of a source than this capability would: mail is the
#: derived search text `communications.read` returns (never a raw body); a Meeting,
#: its current note head and its current prep are what `meetings.read` returns; a
#: transcript's text is `meetings.record.read`'s alone; a standup item's is
#: `standup_signals.pack`'s (WP-SUS-2). A kind with no entry here is not searchable.
SOURCE_KIND_READS: Final[Mapping[SemanticSourceKind, Capability]] = MappingProxyType(
    {
        SemanticSourceKind.COMMUNICATION_MESSAGE: Capability.COMMUNICATIONS_READ,
        SemanticSourceKind.MEETING: Capability.MEETINGS_READ,
        SemanticSourceKind.MEETING_NOTE: Capability.MEETINGS_READ,
        SemanticSourceKind.MEETING_PREP: Capability.MEETINGS_READ,
        SemanticSourceKind.MEETING_TRANSCRIPT: Capability.MEETINGS_RECORD_READ,
        SemanticSourceKind.CONSTRAINT: Capability.CONSTRAINTS_READ,
        SemanticSourceKind.TASK: Capability.TASKS_READ,
        SemanticSourceKind.CAPTURE: Capability.CAPTURE_READ,
        SemanticSourceKind.ENTITY: Capability.ENTITIES_GET,
        SemanticSourceKind.KNOWLEDGE_ASSERTION: Capability.KNOWLEDGE_ASSERTIONS_READ,
        SemanticSourceKind.MANAGED_DOCUMENT: Capability.DOCUMENTS_READ,
        SemanticSourceKind.FILE: Capability.FILES_PREVIEW,
        SemanticSourceKind.INTELLIGENCE_ARTIFACT: Capability.REPORTS_READ,
        SemanticSourceKind.SCHEDULE_ACTIVITY: Capability.SCHEDULE_P6_ACTIVITIES_LIST,
        # WP-SUS-2: an item's title, latest update and blocker are what the update
        # pack shows of its current row.
        SemanticSourceKind.STANDUP_ITEM: Capability.STANDUP_SIGNALS_PACK,
    }
)

#: The kinds a request may name and an unfiltered search considers, in enum order.
SEARCHABLE_KINDS: Final = tuple(kind for kind in SemanticSourceKind if kind in SOURCE_KIND_READS)

#: WP-PDI-6: kinds searched only when a request names them (with a `project_id`),
#: and the read that governs each. Never in an unfiltered search.
OPT_IN_KIND_READS: Final[Mapping[SemanticSourceKind, Capability]] = MappingProxyType(
    {SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE: Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH}
)

#: Every kind a request may name: the searchable kinds, then the opt-in kinds.
REQUESTABLE_KINDS: Final = (
    *SEARCHABLE_KINDS,
    *(kind for kind in SemanticSourceKind if kind in OPT_IN_KIND_READS),
)

type Grants = frozenset[tuple[Capability, Purpose | None]]


class ExclusionReason:
    """Why a source kind was not searched (closed words)."""

    #: The index does not hold this kind yet (no reader for it).
    NOT_INDEXED: Final = "not_indexed"
    #: This build does not serve the kind's read capability.
    NOT_SERVED: Final = "not_served"
    #: The caller holds no grant on the kind's read capability.
    NOT_GRANTED: Final = "not_granted"
    #: WP-ELR-2a: an entity filter was given and the kind carries no entity links.
    NOT_LINKABLE: Final = "not_linkable"


@dataclass(frozen=True, slots=True)
class KindAdmission:
    """The kinds a request searches, and each excluded kind with its reason."""

    searched: tuple[SemanticSourceKind, ...]
    excluded: tuple[tuple[SemanticSourceKind, str], ...]


def admit_kinds(
    requested: Iterable[SemanticSourceKind] | None,
    *,
    served: frozenset[Capability],
    grants: Grants | None,
    remote: bool,
    opt_in_served: bool = False,
) -> KindAdmission:
    """Split the requested kinds (all, when `None`) into searched and excluded.

    `grants` is the caller's grant set (`None`: local, every served read); `remote`
    with no grant set admits nothing. An opt-in kind (`OPT_IN_KIND_READS`) is
    never in the `None` default and is `not_served` unless `opt_in_served`.
    """
    kinds = SEARCHABLE_KINDS if requested is None else tuple(dict.fromkeys(requested))
    searched: list[SemanticSourceKind] = []
    excluded: list[tuple[SemanticSourceKind, str]] = []
    for kind in kinds:
        read = SOURCE_KIND_READS.get(kind)
        if kind in OPT_IN_KIND_READS:
            read = OPT_IN_KIND_READS[kind] if opt_in_served else None
        if kind not in INDEXED_KINDS:
            excluded.append((kind, ExclusionReason.NOT_INDEXED))
        elif read is None or read not in served:
            # `None`: no read capability governs the kind yet, so nothing serves it.
            excluded.append((kind, ExclusionReason.NOT_SERVED))
        elif (grants is None and remote) or (
            grants is not None and not granted_purposes(read, grants)
        ):
            excluded.append((kind, ExclusionReason.NOT_GRANTED))
        else:
            searched.append(kind)
    return KindAdmission(searched=tuple(searched), excluded=tuple(excluded))


def entity_filter_admission(admission: KindAdmission) -> KindAdmission:
    """WP-ELR-2a: `admission` with every searched kind that carries no entity links
    moved to `excluded` as `not_linkable` (an entity filter cannot match it)."""
    linked = frozenset(LINKED_KINDS)
    return KindAdmission(
        searched=tuple(kind for kind in admission.searched if kind in linked),
        excluded=(
            *admission.excluded,
            *(
                (kind, ExclusionReason.NOT_LINKABLE)
                for kind in admission.searched
                if kind not in linked
            ),
        ),
    )


def _entity_ids_of(entity_ids: object) -> tuple[str, ...]:
    if (
        not isinstance(entity_ids, (list, tuple))
        or not 1 <= len(entity_ids) <= MAX_ENTITY_IDS
        or any(not isinstance(entity_id, str) for entity_id in entity_ids)
        or len(set(entity_ids)) != len(entity_ids)
    ):
        raise InvalidRequestError(SafeDetail.ENTITY_IDS)
    for entity_id in entity_ids:
        try:
            validate_identifier(str(entity_id), IdKind.ENTITY)
        except InvalidIdentifierError:
            raise InvalidRequestError(SafeDetail.ENTITY_IDS) from None
    return tuple(str(entity_id) for entity_id in entity_ids)


@dataclass(frozen=True, slots=True)
class SemanticSearchRequest:
    """A validated request: the query and its SQL prefilters.

    `entity_ids` is `None` without an entity filter; with one, `link_roles` holds
    the roles it reads (never empty), else it is `None` too.
    """

    query: str
    source_kinds: tuple[SemanticSourceKind, ...] | None
    project_id: str | None
    from_utc: datetime | None
    to_utc: datetime | None
    include_derived: bool
    limit: int
    entity_ids: tuple[str, ...] | None = None
    link_roles: tuple[LinkRole, ...] | None = None

    @classmethod
    def build(
        cls,
        *,
        query: object,
        source_kinds: Sequence[object] | None,
        project_id: str | None,
        from_utc: datetime | None,
        to_utc: datetime | None,
        include_derived: object,
        limit: object,
        entity_ids: Sequence[object] | None = None,
        link_roles: Sequence[object] | None = None,
    ) -> SemanticSearchRequest:
        """The request, or `invalid_request` naming the first bad field."""
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
            raise InvalidRequestError(SafeDetail.QUERY)
        kinds: tuple[SemanticSourceKind, ...] | None = None
        if source_kinds is not None:
            if not source_kinds:
                raise InvalidRequestError(SafeDetail.SOURCE_KINDS)
            if any(not isinstance(kind, str) for kind in source_kinds):
                raise InvalidRequestError(SafeDetail.SOURCE_KINDS)
            allowed = {kind.value: kind for kind in REQUESTABLE_KINDS}
            if any(str(kind) not in allowed for kind in source_kinds):
                raise InvalidRequestError(
                    SafeDetail.SOURCE_KINDS,
                    allowed_values={SafeDetail.SOURCE_KINDS: tuple(allowed)},
                )
            kinds = tuple(allowed[str(kind)] for kind in source_kinds)
            if project_id is None and any(kind in OPT_IN_KIND_READS for kind in kinds):
                # WP-PDI-6: an opt-in project kind is searched in one named project only.
                raise InvalidRequestError(SafeDetail.PROJECT_ID)
        # Transports hand over untyped JSON, so the checks run on `object`.
        raw_project: object = project_id
        if raw_project is not None and (not isinstance(raw_project, str) or not raw_project):
            raise InvalidRequestError(SafeDetail.PROJECT_ID)
        instants: tuple[tuple[object, SafeDetail], ...] = (
            (from_utc, SafeDetail.FROM_UTC),
            (to_utc, SafeDetail.TO_UTC),
        )
        for value, detail in instants:
            if value is not None and (not isinstance(value, datetime) or value.tzinfo is None):
                raise InvalidRequestError(detail)
        if from_utc is not None and to_utc is not None and from_utc >= to_utc:
            raise InvalidRequestError(SafeDetail.FROM_UTC, SafeDetail.TO_UTC)
        if not isinstance(include_derived, bool):
            raise InvalidRequestError(SafeDetail.INCLUDE_DERIVED)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise InvalidRequestError(SafeDetail.LIMIT)
        entities: tuple[str, ...] | None = None
        roles: tuple[LinkRole, ...] | None = None
        if entity_ids is not None:
            entities = _entity_ids_of(entity_ids)
            roles = link_roles_of(link_roles, SafeDetail.LINK_ROLES)
        elif link_roles is not None:
            # Roles without entities would be silently ignored: refuse them instead.
            raise InvalidRequestError(SafeDetail.LINK_ROLES)
        return cls(
            query=query,
            source_kinds=kinds,
            project_id=project_id,
            from_utc=from_utc,
            to_utc=to_utc,
            include_derived=include_derived,
            limit=limit,
            entity_ids=entities,
            link_roles=roles,
        )


class _Hit(Protocol):
    """One scored chunk as the index answers it (best of its source)."""

    @property
    def source_kind(self) -> str: ...
    @property
    def source_id(self) -> str: ...
    @property
    def source_version(self) -> str: ...
    @property
    def chunk_no(self) -> int: ...
    @property
    def score(self) -> float: ...
    @property
    def text_digest(self) -> str: ...
    @property
    def derived(self) -> bool: ...
    @property
    def item_time(self) -> datetime | None: ...
    @property
    def project_id(self) -> str | None: ...
    @property
    def locator(self) -> Mapping[str, object] | None: ...


class SemanticIndex(Protocol):
    """The slice of `infrastructure.persistence.embedding_chunks.SqlChunkRepository` used."""

    def nearest(
        self,
        principal_id: str,
        query_vector: Sequence[float],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_id: str | None = None,
        from_utc: datetime | None = None,
        to_utc: datetime | None = None,
        include_derived: bool = False,
        limit: int = 10,
        best_per_source: bool = False,
        remote: bool = False,
        entity_ids: Sequence[str] | None = None,
        link_roles: Sequence[str] | None = None,
    ) -> Sequence[_Hit]: ...

    def nearest_many(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_id: str | None = None,
        from_utc: datetime | None = None,
        to_utc: datetime | None = None,
        include_derived: bool = False,
        limit: int = 10,
        best_per_source: bool = False,
        remote: bool = False,
        entity_ids: Sequence[str] | None = None,
        link_roles: Sequence[str] | None = None,
    ) -> Sequence[Sequence[_Hit]]: ...

    def load_sources(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        *,
        remote: bool = False,
    ) -> list[SourceDocument]: ...


_WHITESPACE: Final = re.compile(r"\s+")


def bound_snippet(text: str, limit: int = SNIPPET_CHARS) -> str:
    """`text` with whitespace collapsed, cut to `limit` characters at a word if it can be."""
    flat = _WHITESPACE.sub(" ", text).strip()
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip() + "…"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unavailable() -> UnavailableError:
    return UnavailableError(SafeDetail.LOCAL_MODEL, SafeDetail.USE_KEYWORD_SEARCH)


def _embed_query(model: LocalModelPort, query: str) -> tuple[float, ...]:
    # A fresh probe (at most 3 s): a runtime that went to sleep since the last
    # cached answer fails here, fast, rather than after the embed's own deadline.
    if not model.available(fresh=True):
        raise _unavailable()
    try:
        result = model.embed(EmbedRequest(texts=(query,), purpose=_PURPOSE))
    except LocalModelError:
        raise _unavailable() from None
    if len(result.vectors) != 1 or not result.vectors[0]:
        raise _unavailable()
    return result.vectors[0]


@dataclass(frozen=True, slots=True)
class PreparedQuery:
    """A query embedded ahead of the transaction: its vector, or `None` if unavailable.

    The service embeds before it opens its unit of work, so no database
    connection is held while the model answers; `for_query` ties the vector to
    the text it was embedded from.
    """

    for_query: str
    vector: tuple[float, ...] | None


def prepare_query(model: LocalModelPort | None, query: str) -> PreparedQuery:
    """Embed `query` now; a missing, asleep, failing or slow model gives no vector."""
    if model is None:
        return PreparedQuery(query, None)
    try:
        return PreparedQuery(query, _embed_query(model, query))
    except UnavailableError:
        return PreparedQuery(query, None)


def _candidates(limit: int) -> int:
    """How many sources to score: the limit and as many again for stale drops."""
    return min(2 * limit, 2 * MAX_LIMIT)


def _key(hit: _Hit) -> tuple[str, str, str, int]:
    return (hit.source_kind, hit.source_id, hit.source_version, hit.chunk_no)


def _fresh_snippets(
    index: SemanticIndex,
    principal_id: str,
    hits: Sequence[_Hit],
    *,
    remote: bool,
) -> dict[tuple[str, str, str, int], str]:
    """The snippet of every hit whose chunk still matches its source's current text."""
    by_kind: dict[str, list[_Hit]] = {}
    for hit in hits:
        by_kind.setdefault(hit.source_kind, []).append(hit)
    snippets: dict[tuple[str, str, str, int], str] = {}
    for kind_value, group in by_kind.items():
        kind = SemanticSourceKind(kind_value)
        documents = {
            document.source_id: document
            for document in index.load_sources(
                principal_id, kind, [hit.source_id for hit in group], remote=remote
            )
        }
        for hit in group:
            document = documents.get(hit.source_id)
            if document is None or document.source_version != hit.source_version:
                continue
            pieces = document_chunks(document)
            if not 0 <= hit.chunk_no < len(pieces):
                continue
            text = pieces[hit.chunk_no].text
            if _digest(text) != hit.text_digest:
                continue
            snippets[_key(hit)] = bound_snippet(text)
    return snippets


def fresh_snippets(
    index: SemanticIndex, principal_id: str, hits: Sequence[_Hit], *, remote: bool
) -> dict[tuple[str, str, str, int], str]:
    """PREPLOOP WP3: `_fresh_snippets` for the planner, keyed by `hit_key`."""
    return _fresh_snippets(index, principal_id, hits, remote=remote)


def hit_key(hit: _Hit) -> tuple[str, str, str, int]:
    """A hit's (kind, source, version, chunk): the key `fresh_snippets` answers by."""
    return _key(hit)


def hit_payload(hit: _Hit, snippet: str) -> dict[str, object]:
    """One hit as `knowledge.semantic_search` answers it (PREPLOOP WP3 reuses it)."""
    return _hit_payload(hit, snippet)


def _hit_payload(hit: _Hit, snippet: str) -> dict[str, object]:
    return {
        "source_kind": hit.source_kind,
        "source_id": hit.source_id,
        "chunk_no": hit.chunk_no,
        "score": round(float(hit.score), 4),
        "snippet": snippet,
        "derived": bool(hit.derived),
        "item_time": hit.item_time.isoformat() if hit.item_time is not None else None,
        "project_id": hit.project_id,
        "locator": dict(hit.locator) if hit.locator is not None else None,
    }


def _score_key(hit: Mapping[str, object]) -> float:
    score = hit.get("score")
    return -float(score) if isinstance(score, int | float) else 0.0


def _merge_in_order(
    shared: list[dict[str, object]], passages: list[dict[str, object]]
) -> list[dict[str, object]]:
    """WP-PDI-16 (N5): the shared hits (by score) merged with the PDI passages.

    The passages arrive in PDI ranking v4's order (`project_documents.content_search`:
    fusion, roles, revisions, authority, best passage per document), which a
    cosine sort would undo. Their relative order is kept: a two-way merge that
    takes the shared head while its score is at least the passage head's (equal
    scores: the shared hit first, as before), else the passage head.
    """
    merged: list[dict[str, object]] = []
    left = right = 0
    while left < len(shared) and right < len(passages):
        if _score_key(shared[left]) <= _score_key(passages[right]):
            merged.append(shared[left])
            left += 1
        else:
            merged.append(passages[right])
            right += 1
    return [*merged, *shared[left:], *passages[right:]]


def semantic_search(
    request: SemanticSearchRequest,
    *,
    principal_id: str,
    admission: KindAdmission,
    model: LocalModelPort | None,
    embed_model: str,
    index: Callable[[], AbstractContextManager[SemanticIndex]] | None,
    remote: bool,
    prepared: PreparedQuery | None = None,
    project_documents: PassageSearch | None = None,
) -> dict[str, object]:
    """The answer: best chunk per source, ordered by score, and what was searched.

    Nothing is embedded when no kind is admitted. Raises `UnavailableError` when the
    model or the index is not composed or the model cannot answer. With an entity
    filter, kinds that carry no links are excluded as `not_linkable` and the
    answer names the filter (`entity_filter`); without one it is unchanged.

    WP-PDI-6: an admitted opt-in `project_document_passage` is answered by
    `project_documents` (module doc), never by `nearest`; a search of only that
    kind needs no shared index and falls back to labelled lexical matches when
    its model or index cannot score. Without it the answer is unchanged.
    """
    filtered = request.entity_ids is not None
    if filtered:
        admission = entity_filter_admission(admission)
    payload: dict[str, object] = {
        "model": embed_model,
        "searched_kinds": [kind.value for kind in admission.searched],
        "excluded_kinds": [
            {"source_kind": kind.value, "reason": reason} for kind, reason in admission.excluded
        ],
        "hits": [],
        "stale_dropped": 0,
    }
    if filtered:
        payload["entity_filter"] = {
            "entity_ids": list(request.entity_ids or ()),
            "link_roles": [role.value for role in request.link_roles or DEFAULT_CONSUMER_ROLES],
        }
    if not admission.searched:
        return payload
    opted = [kind for kind in admission.searched if kind in OPT_IN_KIND_READS]
    if opted:
        return _with_project_documents(
            payload,
            request,
            principal_id=principal_id,
            admission=admission,
            model=model,
            embed_model=embed_model,
            index=index,
            remote=remote,
            prepared=prepared,
            project_documents=project_documents,
        )
    if model is None or index is None:
        raise _unavailable()
    if prepared is not None and prepared.for_query == request.query:
        if prepared.vector is None:
            raise _unavailable()
        vector = prepared.vector
    else:
        vector = _embed_query(model, request.query)
    with index() as reader:
        if request.entity_ids is None:
            hits = reader.nearest(
                principal_id,
                vector,
                model=embed_model,
                source_kinds=admission.searched,
                project_id=request.project_id,
                from_utc=request.from_utc,
                to_utc=request.to_utc,
                include_derived=request.include_derived,
                limit=_candidates(request.limit),
                best_per_source=True,
                remote=remote,
            )
        else:
            hits = reader.nearest(
                principal_id,
                vector,
                model=embed_model,
                source_kinds=admission.searched,
                project_id=request.project_id,
                from_utc=request.from_utc,
                to_utc=request.to_utc,
                include_derived=request.include_derived,
                limit=_candidates(request.limit),
                best_per_source=True,
                remote=remote,
                entity_ids=request.entity_ids,
                link_roles=tuple(
                    role.value for role in request.link_roles or DEFAULT_CONSUMER_ROLES
                ),
            )
        snippets = _fresh_snippets(reader, principal_id, hits, remote=remote)
    fresh = [hit for hit in hits if _key(hit) in snippets]
    payload["hits"] = [_hit_payload(hit, snippets[_key(hit)]) for hit in fresh[: request.limit]]
    payload["stale_dropped"] = len(hits) - len(fresh)
    return payload


@dataclass(frozen=True, slots=True)
class PassageAnswer:
    """WP-PDI-6: the opt-in project document passages' part of one answer.

    `hits` are semantically scored (each with a cosine `score`), `fallback_hits`
    labelled lexical matches (no score) when semantic scoring could not serve,
    and `block` the `project_document` status block.
    """

    hits: tuple[dict[str, object], ...]
    fallback_hits: tuple[dict[str, object], ...]
    block: dict[str, object]


#: Answers the opt-in passages: the request, and the query vector (or `None`).
type PassageSearch = Callable[[SemanticSearchRequest, tuple[float, ...] | None], PassageAnswer]


def _with_project_documents(
    payload: dict[str, object],
    request: SemanticSearchRequest,
    *,
    principal_id: str,
    admission: KindAdmission,
    model: LocalModelPort | None,
    embed_model: str,
    index: Callable[[], AbstractContextManager[SemanticIndex]] | None,
    remote: bool,
    prepared: PreparedQuery | None,
    project_documents: PassageSearch | None,
) -> dict[str, object]:
    """The answer when an opt-in kind is searched (`semantic_search` doc)."""
    shared = tuple(kind for kind in admission.searched if kind not in OPT_IN_KIND_READS)
    vector: tuple[float, ...] | None = None
    if prepared is not None and prepared.for_query == request.query:
        vector = prepared.vector
    elif model is not None:
        try:
            vector = _embed_query(model, request.query)
        except UnavailableError:
            vector = None
    hits: list[dict[str, object]] = []
    if shared:
        if model is None or index is None or vector is None:
            raise _unavailable()
        shared_answer = semantic_search(
            replace(request, source_kinds=shared),
            principal_id=principal_id,
            admission=KindAdmission(searched=shared, excluded=()),
            model=model,
            embed_model=embed_model,
            index=index,
            remote=remote,
            prepared=PreparedQuery(request.query, vector),
        )
        found = shared_answer["hits"]
        if isinstance(found, list):
            hits.extend(found)
        payload["stale_dropped"] = shared_answer["stale_dropped"]
    if project_documents is None:
        answer = PassageAnswer(hits=(), fallback_hits=(), block={"state": "not_composed"})
    else:
        answer = project_documents(request, vector)
    hits.sort(key=_score_key)
    payload["hits"] = _merge_in_order(hits, list(answer.hits))[: request.limit]
    payload["project_document"] = answer.block
    payload["project_document_fallback_hits"] = list(answer.fallback_hits)
    return payload

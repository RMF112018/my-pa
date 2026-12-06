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
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final, Protocol

from my_pa.application.errors import InvalidRequestError, SafeDetail, UnavailableError
from my_pa.contracts.local_model import (
    EmbedRequest,
    LocalModelError,
    LocalModelPort,
)
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.search.semantic_sources import (
    INDEXED_KINDS,
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "MAX_QUERY_CHARS",
    "SEARCHABLE_KINDS",
    "SEMANTIC_SEARCH_TRUST_BASIS",
    "SNIPPET_CHARS",
    "SOURCE_KIND_READS",
    "ExclusionReason",
    "KindAdmission",
    "PreparedQuery",
    "SemanticIndex",
    "SemanticSearchRequest",
    "admit_kinds",
    "bound_snippet",
    "fresh_snippets",
    "hit_key",
    "hit_payload",
    "prepare_query",
    "semantic_search",
]

#: The most hits one answer carries, and the default.
MAX_LIMIT: Final = 25
DEFAULT_LIMIT: Final = 10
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

type Grants = frozenset[tuple[Capability, Purpose | None]]


class ExclusionReason:
    """Why a source kind was not searched (closed words)."""

    #: The index does not hold this kind yet (no reader for it).
    NOT_INDEXED: Final = "not_indexed"
    #: This build does not serve the kind's read capability.
    NOT_SERVED: Final = "not_served"
    #: The caller holds no grant on the kind's read capability.
    NOT_GRANTED: Final = "not_granted"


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
) -> KindAdmission:
    """Split the requested kinds (all, when `None`) into searched and excluded.

    `grants` is the caller's grant set (`None`: local, every served read); `remote`
    with no grant set admits nothing.
    """
    kinds = SEARCHABLE_KINDS if requested is None else tuple(dict.fromkeys(requested))
    searched: list[SemanticSourceKind] = []
    excluded: list[tuple[SemanticSourceKind, str]] = []
    for kind in kinds:
        read = SOURCE_KIND_READS.get(kind)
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


@dataclass(frozen=True, slots=True)
class SemanticSearchRequest:
    """A validated request: the query and its SQL prefilters."""

    query: str
    source_kinds: tuple[SemanticSourceKind, ...] | None
    project_id: str | None
    from_utc: datetime | None
    to_utc: datetime | None
    include_derived: bool
    limit: int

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
            allowed = {kind.value: kind for kind in SEARCHABLE_KINDS}
            if any(str(kind) not in allowed for kind in source_kinds):
                raise InvalidRequestError(
                    SafeDetail.SOURCE_KINDS,
                    allowed_values={SafeDetail.SOURCE_KINDS: tuple(allowed)},
                )
            kinds = tuple(allowed[str(kind)] for kind in source_kinds)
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
        return cls(
            query=query,
            source_kinds=kinds,
            project_id=project_id,
            from_utc=from_utc,
            to_utc=to_utc,
            include_derived=include_derived,
            limit=limit,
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
) -> dict[str, object]:
    """The answer: best chunk per source, ordered by score, and what was searched.

    Nothing is embedded when no kind is admitted. Raises `UnavailableError` when the
    model or the index is not composed or the model cannot answer.
    """
    payload: dict[str, object] = {
        "model": embed_model,
        "searched_kinds": [kind.value for kind in admission.searched],
        "excluded_kinds": [
            {"source_kind": kind.value, "reason": reason} for kind, reason in admission.excluded
        ],
        "hits": [],
        "stale_dropped": 0,
    }
    if not admission.searched:
        return payload
    if model is None or index is None:
        raise _unavailable()
    if prepared is not None and prepared.for_query == request.query:
        if prepared.vector is None:
            raise _unavailable()
        vector = prepared.vector
    else:
        vector = _embed_query(model, request.query)
    with index() as reader:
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
        snippets = _fresh_snippets(reader, principal_id, hits, remote=remote)
    fresh = [hit for hit in hits if _key(hit) in snippets]
    payload["hits"] = [_hit_payload(hit, snippets[_key(hit)]) for hit in fresh[: request.limit]]
    payload["stale_dropped"] = len(hits) - len(fresh)
    return payload

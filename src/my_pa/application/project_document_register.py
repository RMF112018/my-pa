"""WP-NIX-2: My PA's own document register and corpus search (application half).

Owner decision 2026-12-22: My PA indexes and enriches the complete
owner-defined NAS corpus for its own clients, independent of the producer's
SharePoint INDEX and ENRICHMENT files. Two reads serve it:

* `project_documents.register` -- one keyset page of register records over the
  observed files of every enabled root of an owned project (SharePoint and
  native alike, registered for PDI or not), each with its enrichment method,
  extraction and classification facts (`domain.project_documents.register`),
  plus every root of the project with its per-method counts;
* `project_documents.corpus_search` -- lexical search of the privately staged
  passages of those same current files.

The project only has to be the caller's own: a native corpus has no PDI
registration, so these reads never require one (an unowned project is
`not_found`, exactly as an unknown one). Both are bounded and cursor paged; a
cursor is bound to its request and a cursor of another request is `conflict`.
Passage excerpts and model summaries are `private_local` source text and the
interaction capture omits them (`adapters.mcp_interaction_capture`).

**EIX-2 (PDI 7f): organized evidence from the EIX-1 enrichment.** Clients do the
reasoning; these reads hand them ranked, cited facts with coverage, currentness
and conflicts marked (`domain.project_documents.enrichment_reads`):

* each register record gains an `enrichment` block (status, labelled model
  summary and its deterministic scope line, topics, the first 12 facts by kind
  priority, counts, coverage, method and model);
* each corpus search hit gains its file's `document` summary and status and up
  to 5 of the file's facts matching the query (`include_enrichment`, default
  true, asks for lean hits);
* `project_documents.facts` searches the structured facts of the project's
  current enrichments, ranked and keyset paged, the cursor bound to the request,
  the caller's grants and the project's enrichment generation;
* `project_documents.document` serves one file's whole enrichment: identity,
  outline, types and CSI, summary, every section's notes with citations, all
  facts (200 a page), conflicts grouped, coverage and gaps.

**EIX-1c (evidence first).** Every stored fact of a content-serving file is
served: as a structured fact (`facts`, the model's fields labelled
`reading: "model"`, `verified: false`) when its kind and family qualify
(`enrichment_reads.ServingPolicy`, from `MY_PA_PDI_ENRICHMENT_SERVE_*`), else as
an evidence item (`evidence`: quote, locator, citation and the kind as a search
hint, no model field). The summary, topics and section notes are withheld
(`withheld: ["summary"]`, reason `unverified_reading`) unless the family
qualifies or the read asks `include_model_reading=true`, which also adds the
model's fields, labelled unverified, to each evidence item. Each response states
the fixed `trust` note once. Nothing stored is dropped; the facts and document
cursors are bound to the policy and the flag.

Only a **current** enrichment is served: its input marker must equal the
current extraction's and the observation must be current, else the status is
`stale` and nothing of it is served. With the switch off and nothing stored the
status is `off`. A read never reaches a file outside the caller's own project.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.ports import ProjectDocumentRegisterRepository
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.project_documents.enrichment import FactKind
from my_pa.domain.project_documents.enrichment_reads import (
    DOCUMENT_FACT_PAGE,
    ENRICHMENT_LABEL,
    HIT_FACTS,
    MAX_SERVED_SUMMARY,
    MODEL_READING,
    REGISTER_FACTS,
    TRUST,
    UNVERIFIED_REASON,
    FactPosition,
    FactSortKey,
    NotesRecord,
    ServedFact,
    ServingPolicy,
    StoredEnrichment,
    conflict_groups,
    coverage_payload,
    decode_position,
    encode_position,
    enrichment_block,
    evidence_payload,
    fact_payload,
    fact_sort_key,
    matching_facts,
    native_passage_citation,
    parse_label,
    served_status,
    serves_content,
    split_facts,
)
from my_pa.domain.project_documents.reads import ParsedQuery, QueryRefusedError, parse_query
from my_pa.domain.project_documents.register import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_PREFIX_CHARS,
    EnrichmentMethod,
    RegisterCursor,
    counts_payload,
    decode_cursor,
    encode_cursor,
    method_of,
)

__all__ = [
    "DEFAULT_FACTS_LIMIT",
    "DEFAULT_SEARCH_LIMIT",
    "MAX_CURSOR_CHARS",
    "MAX_FACTS_LIMIT",
    "MAX_FACT_CANDIDATES",
    "MAX_PATH_CHARS",
    "MAX_QUERY_CHARS",
    "MAX_SEARCH_LIMIT",
    "CorpusSearchRequest",
    "DocumentRequest",
    "FactsRequest",
    "ProjectDocumentRegisterReads",
    "RegisterRequest",
]

MAX_QUERY_CHARS: Final = 200
MAX_SEARCH_LIMIT: Final = 50
DEFAULT_SEARCH_LIMIT: Final = 10
MAX_CURSOR_CHARS: Final = 2048
MAX_DRIVE_CHARS: Final = 512
#: The furthest a corpus search pages (offset): a broader need narrows the query.
MAX_SEARCH_OFFSET: Final = 500
#: EIX-2: the facts read's page bounds.
DEFAULT_FACTS_LIMIT: Final = 25
MAX_FACTS_LIMIT: Final = 50
#: The most facts the facts read ranks for one request (newest observations
#: first); past this the answer says `candidates_capped` and a narrower request
#: (a query, kind, root, prefix or date range) ranks all of its matches.
MAX_FACT_CANDIDATES: Final = 5000
#: The most facts read for one corpus search page's files (before matching).
MAX_HIT_FACT_CANDIDATES: Final = 2000
#: The longest workspace path the document read names.
MAX_PATH_CHARS: Final = 4096
_DATE_CHARS: Final = 10


def _project(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidRequestError(SafeDetail.PROJECT_ID)
    try:
        return validate_identifier(value, IdKind.PROJECT)
    except InvalidIdentifierError:
        raise InvalidRequestError(SafeDetail.PROJECT_ID) from None


def _has_control(value: str) -> bool:
    return any(unicodedata.category(char) == "Cc" for char in value)


def _optional(value: object, detail: SafeDetail, high: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > high or _has_control(value):
        raise InvalidRequestError(detail)
    return value


def _flag(value: object) -> bool:
    """EIX-1c `include_model_reading`: an explicit boolean, never coerced."""
    if type(value) is not bool:
        raise InvalidRequestError(SafeDetail.INCLUDE_MODEL_READING)
    return value


def _limit(value: object, high: int) -> int:
    if type(value) is not int or not 1 <= value <= high:
        raise InvalidRequestError(SafeDetail.LIMIT)
    return value


def _digest(*parts: object) -> str:
    raw = json.dumps(parts, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _decoded(token: str | None, digest: str) -> RegisterCursor | None:
    if token is None:
        return None
    cursor = decode_cursor(token)
    if cursor is None:
        raise InvalidRequestError(SafeDetail.CURSOR)
    if cursor.digest != digest:
        raise ConflictError(SafeDetail.CURSOR)
    return cursor


@dataclass(frozen=True, slots=True)
class RegisterRequest:
    project_id: str
    drive_id: str | None
    path_prefix: str | None
    limit: int
    cursor: str | None
    #: EIX-1c: also serve the model's readings, labelled unverified.
    include_model_reading: bool = False

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        drive_id: object = None,
        path_prefix: object = None,
        limit: object = DEFAULT_LIMIT,
        cursor: object = None,
        include_model_reading: object = False,
    ) -> RegisterRequest:
        return cls(
            project_id=_project(project_id),
            drive_id=_optional(drive_id, SafeDetail.DRIVE_ID, MAX_DRIVE_CHARS),
            path_prefix=_optional(path_prefix, SafeDetail.PATH, MAX_PREFIX_CHARS),
            limit=_limit(limit, MAX_LIMIT),
            cursor=_optional(cursor, SafeDetail.CURSOR, MAX_CURSOR_CHARS),
            include_model_reading=_flag(include_model_reading),
        )

    @property
    def digest(self) -> str:
        return _digest("register", self.project_id, self.drive_id, self.path_prefix)


@dataclass(frozen=True, slots=True)
class CorpusSearchRequest:
    project_id: str
    query: str
    drive_id: str | None
    path_prefix: str | None
    limit: int
    cursor: str | None
    #: EIX-2: each hit's document summary and matching facts (false: lean hits).
    include_enrichment: bool = True
    #: EIX-1c: also serve the model's readings, labelled unverified.
    include_model_reading: bool = False

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        query: object,
        drive_id: object = None,
        path_prefix: object = None,
        limit: object = DEFAULT_SEARCH_LIMIT,
        cursor: object = None,
        include_enrichment: object = True,
        include_model_reading: object = False,
    ) -> CorpusSearchRequest:
        if type(include_enrichment) is not bool:
            raise InvalidRequestError(SafeDetail.INCLUDE_ENRICHMENT)
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > MAX_QUERY_CHARS
            or _has_control(query)
        ):
            raise InvalidRequestError(SafeDetail.QUERY)
        return cls(
            project_id=_project(project_id),
            query=query.strip(),
            drive_id=_optional(drive_id, SafeDetail.DRIVE_ID, MAX_DRIVE_CHARS),
            path_prefix=_optional(path_prefix, SafeDetail.PATH, MAX_PREFIX_CHARS),
            limit=_limit(limit, MAX_SEARCH_LIMIT),
            cursor=_optional(cursor, SafeDetail.CURSOR, MAX_CURSOR_CHARS),
            include_enrichment=include_enrichment,
            include_model_reading=_flag(include_model_reading),
        )

    @property
    def digest(self) -> str:
        return _digest(
            "corpus_search", self.project_id, self.query, self.drive_id, self.path_prefix
        )


def _iso_date(value: object, detail: SafeDetail) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) != _DATE_CHARS:
        raise InvalidRequestError(detail)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise InvalidRequestError(detail) from None


@dataclass(frozen=True, slots=True)
class FactsRequest:
    """EIX-2 `project_documents.facts`: structured facts across the project's corpus."""

    project_id: str
    query: str | None
    kind: str | None
    drive_id: str | None
    path_prefix: str | None
    date_from: date | None
    date_to: date | None
    limit: int
    cursor: str | None
    #: EIX-1c: each evidence item also carries the model's reading, labelled unverified.
    include_model_reading: bool = False

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        query: object = None,
        kind: object = None,
        drive_id: object = None,
        path_prefix: object = None,
        date_from: object = None,
        date_to: object = None,
        limit: object = DEFAULT_FACTS_LIMIT,
        cursor: object = None,
        include_model_reading: object = False,
    ) -> FactsRequest:
        if query is not None and (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > MAX_QUERY_CHARS
            or _has_control(query)
        ):
            raise InvalidRequestError(SafeDetail.QUERY)
        if kind is not None and kind not in {member.value for member in FactKind}:
            raise InvalidRequestError(SafeDetail.PROPOSAL_KIND)
        start = _iso_date(date_from, SafeDetail.DATE_FROM)
        end = _iso_date(date_to, SafeDetail.DATE_TO)
        if start is not None and end is not None and start > end:
            raise InvalidRequestError(SafeDetail.DATE_TO)
        return cls(
            project_id=_project(project_id),
            query=None if query is None else str(query).strip(),
            kind=None if kind is None else str(kind),
            drive_id=_optional(drive_id, SafeDetail.DRIVE_ID, MAX_DRIVE_CHARS),
            path_prefix=_optional(path_prefix, SafeDetail.PATH, MAX_PREFIX_CHARS),
            date_from=start,
            date_to=end,
            limit=_limit(limit, MAX_FACTS_LIMIT),
            cursor=_optional(cursor, SafeDetail.CURSOR, MAX_CURSOR_CHARS),
            include_model_reading=_flag(include_model_reading),
        )

    def digest(self, *, generation: str, grants: str | None) -> str:
        """The cursor's binding: this request (the model-reading flag included), the
        caller's grants, the generation."""
        return _digest(
            "facts",
            self.project_id,
            self.query,
            self.kind,
            self.drive_id,
            self.path_prefix,
            None if self.date_from is None else self.date_from.isoformat(),
            None if self.date_to is None else self.date_to.isoformat(),
            generation,
            grants,
            self.include_model_reading,
        )


@dataclass(frozen=True, slots=True)
class DocumentRequest:
    """EIX-2 `project_documents.document`: one register file's whole enrichment."""

    project_id: str
    drive_id: str
    path: str
    cursor: str | None
    #: EIX-1c: also serve the model's readings, labelled unverified.
    include_model_reading: bool = False

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        drive_id: object,
        path: object,
        cursor: object = None,
        include_model_reading: object = False,
    ) -> DocumentRequest:
        drive = _optional(drive_id, SafeDetail.DRIVE_ID, MAX_DRIVE_CHARS)
        if drive is None:
            raise InvalidRequestError(SafeDetail.DRIVE_ID)
        exact = _optional(path, SafeDetail.PATH, MAX_PATH_CHARS)
        if exact is None:
            raise InvalidRequestError(SafeDetail.PATH)
        return cls(
            project_id=_project(project_id),
            drive_id=drive,
            path=exact,
            cursor=_optional(cursor, SafeDetail.CURSOR, MAX_CURSOR_CHARS),
            include_model_reading=_flag(include_model_reading),
        )


def _grants_digest(grants: Sequence[tuple[str, str | None]] | None) -> str | None:
    """The caller's `project_documents.*` grants, digested; `None` for a local caller."""
    if grants is None:
        return None
    held = sorted(
        {(name, purpose or "") for name, purpose in grants if name.startswith("project_documents.")}
    )
    return _digest("grants", held)


def _query(text: str | None) -> ParsedQuery | None:
    """The query's groups, or `None` when it has none a fact could match."""
    if text is None:
        return None
    try:
        return parse_query(text)
    except QueryRefusedError:
        return None


def _required_tokens(query: ParsedQuery) -> list[list[str]]:
    """Per required group, every token any of its forms (or parts) names."""
    out: list[list[str]] = []
    for group in query.required:
        tokens = {token for form in group.forms for token in form}
        tokens.update(token for part in group.parts for form in part for token in form)
        out.append(sorted(tokens))
    return out


class ProjectDocumentRegisterReads:
    """The two reads for one Principal, inside one unit of work."""

    def __init__(
        self,
        repository: ProjectDocumentRegisterRepository,
        *,
        principal_id: str,
        enrichment_enabled: bool = False,
        grants: Sequence[tuple[str, str | None]] | None = None,
        serving: ServingPolicy | None = None,
    ) -> None:
        self._repository = repository
        self._principal = principal_id
        #: EIX-2: `MY_PA_PDI_ENRICHMENT_ENABLED` (only tells `off` from `pending`).
        self._enrichment_enabled = enrichment_enabled
        self._grants = _grants_digest(grants)
        #: EIX-1b/1c: the serving gates (the defaults unless configured).
        self._serving = serving if serving is not None else ServingPolicy.parse()

    def _owned(self, project_id: str) -> None:
        if not self._repository.owns_project(self._principal, project_id):
            raise NotFoundError(SafeDetail.PROJECT_ID)

    def _roots(self, project_id: str) -> list[dict[str, object]]:
        counts = counts_payload(self._counts(project_id))
        empty = {method.value: 0 for method in EnrichmentMethod} | {
            "content_covered": 0,
            "total": 0,
        }
        return [
            {
                "drive_id": row.drive_id,
                "root_kind": row.root_kind,
                "root_name": row.library_name,
                "workspace_id": row.workspace_id,
                "root": "/".join(part for part in (row.mirror_root, row.library_subroot) if part),
                "enabled": row.enabled,
                "methods": counts.get(row.drive_id, empty),
            }
            for row in self._repository.project_roots(self._principal, project_id)
        ]

    def _counts(self, project_id: str) -> dict[tuple[str, str], int]:
        counts: dict[tuple[str, str], int] = {}
        for drive, state, extraction, cstate, cstatus, model in self._repository.method_inputs(
            self._principal, project_id
        ):
            method = method_of(
                observation_state=state,
                extraction_status=extraction,
                classification_state=cstate,
                classification_status=cstatus,
                model_state=model,
            ).value
            counts[(drive, method)] = counts.get((drive, method), 0) + 1
        return counts

    def register(self, request: RegisterRequest) -> dict[str, object]:
        """One keyset page of register records, with every root's method counts."""
        self._owned(request.project_id)
        digest = request.digest
        cursor = _decoded(request.cursor, digest)
        rows = self._repository.register_rows(
            self._principal,
            request.project_id,
            drive_id=request.drive_id,
            path_prefix=request.path_prefix,
            after=None if cursor is None else (cursor.drive_id, cursor.path),
            limit=request.limit + 1,
        )
        page = rows[: request.limit]
        next_cursor = None
        if len(rows) > request.limit:
            last = page[-1]
            next_cursor = encode_cursor(
                RegisterCursor(digest=digest, drive_id=last.drive_id, path=last.path)
            )
        # EIX-1c: every content-serving file's facts (structured or evidence).
        keys = [
            row.enrichment_key
            for row in page
            if row.enrichment_key is not None and serves_content(row.enrichment)
        ]
        facts = self._repository.top_facts(
            self._principal, request.project_id, keys, REGISTER_FACTS
        )
        records: list[dict[str, object]] = []
        for row in page:
            record = row.payload()
            record["enrichment"] = enrichment_block(
                row.enrichment,
                facts.get(row.enrichment_key, ()) if row.enrichment_key else (),
                enabled=self._enrichment_enabled,
                drive_id=row.drive_id,
                path=row.path,
                extractor_id=row.extractor_id,
                policy=self._serving,
                model_reading=request.include_model_reading,
            )
            records.append(record)
        return {
            "project_id": request.project_id,
            "roots": self._roots(request.project_id) if cursor is None else None,
            "records": records,
            "next_cursor": next_cursor,
            "evidence_label": "private_local_register",
            "trust": TRUST,
        }

    def corpus_search(self, request: CorpusSearchRequest) -> dict[str, object]:
        """Ranked staged passages of the project's current observed files."""
        self._owned(request.project_id)
        digest = request.digest
        cursor = _decoded(request.cursor, digest)
        offset = 0
        if cursor is not None:
            if not cursor.path.isdigit():
                raise InvalidRequestError(SafeDetail.CURSOR)
            offset = int(cursor.path)
        hits = self._repository.native_search(
            self._principal,
            request.project_id,
            query=request.query,
            drive_id=request.drive_id,
            path_prefix=request.path_prefix,
            offset=offset,
            limit=request.limit + 1,
        )
        page = hits[: request.limit]
        following = offset + len(page)
        next_cursor = None
        if len(hits) > request.limit and following < MAX_SEARCH_OFFSET:
            next_cursor = encode_cursor(
                RegisterCursor(digest=digest, drive_id="", path=str(following))
            )
        hits_payload: list[dict[str, object]] = [
            {
                "drive_id": hit.drive_id,
                "root_kind": hit.root_kind,
                "root_name": hit.root_name,
                "workspace_id": hit.workspace_id,
                "path": hit.path,
                "version": hit.version,
                "sha256": hit.sha256,
                "extractor_id": hit.extractor_id,
                "ordinal": hit.ordinal,
                "locator": hit.locator,
                "excerpt": hit.excerpt,
                "score": round(hit.rank, 6),
                "evidence_label": "source_passage_as_captured",
            }
            for hit in page
        ]
        if request.include_enrichment and page:
            self._organize(request, [(hit.drive_id, hit.path) for hit in page], hits_payload)
        return {
            "project_id": request.project_id,
            "query": request.query,
            "hits": hits_payload,
            "next_cursor": next_cursor,
            "trust": TRUST if request.include_enrichment else None,
        }

    # --- EIX-2 --------------------------------------------------------------------

    def _organize(
        self,
        request: CorpusSearchRequest,
        files: Sequence[tuple[str, str]],
        hits: list[dict[str, object]],
    ) -> None:
        """Each hit gains its file's `document` block and up to 5 matching facts,
        split into structured `facts` and `evidence` items."""
        unique = list(dict.fromkeys(files))
        rows = self._repository.register_rows(
            self._principal,
            request.project_id,
            drive_id=None,
            path_prefix=None,
            after=None,
            limit=len(unique) + 1,
            files=unique,
        )
        by_file = {(row.drive_id, row.path): row for row in rows}
        query = _query(request.query)
        keys = [
            row.enrichment_key
            for row in rows
            if row.enrichment_key is not None and serves_content(row.enrichment)
        ]
        found: Mapping[tuple[str, str, str], Sequence[ServedFact]] = {}
        if query is not None and keys:
            found = self._repository.facts_mentioning(
                self._principal,
                request.project_id,
                keys,
                query.terms,
                MAX_HIT_FACT_CANDIDATES,
            )
        reading = request.include_model_reading
        for (drive_id, path), hit in zip(files, hits, strict=True):
            row = by_file.get((drive_id, path))
            record = None if row is None else row.enrichment
            current = serves_content(record) and row is not None
            status = served_status(record, enabled=self._enrichment_enabled)
            extractor = None if row is None else row.extractor_id
            withheld = self._serving.withheld(extractor, model_reading=reading) if current else []
            summary = (
                record.summary_text[:MAX_SERVED_SUMMARY]
                if current and not withheld and record is not None and record.summary_text
                else None
            )
            hit["document"] = {
                "summary": summary,
                "summary_reading": dict(MODEL_READING) if summary is not None else None,
                "summary_scope": record.summary_scope if current and record is not None else None,
                "enrichment_status": status.value,
                "reason": UNVERIFIED_REASON if withheld else None,
                "withheld": withheld,
                "label": ENRICHMENT_LABEL if current else None,
            }
            facts: Sequence[ServedFact] = ()
            if current and query is not None and row is not None and row.enrichment_key:
                facts = matching_facts(found.get(row.enrichment_key, ()), query, HIT_FACTS)
            structured, evidence = split_facts(facts, self._serving, extractor)
            hit["facts"] = [fact_payload(fact, drive_id=drive_id, path=path) for fact in structured]
            hit["evidence"] = [
                evidence_payload(fact, drive_id=drive_id, path=path, model_reading=reading)
                for fact in evidence
            ]

    def facts(self, request: FactsRequest) -> dict[str, object]:
        """Ranked facts of the project's current enrichments, split into structured
        `facts` and `evidence` items (module docstring)."""
        self._owned(request.project_id)
        generation = self._repository.enrichment_generation(self._principal, request.project_id)
        # EIX-1b/1c: a cursor is bound to the serving gates too (a widened gate re-pages).
        digest = request.digest(
            generation=f"{generation}|{self._serving.marker}", grants=self._grants
        )
        position: FactPosition | None = None
        if request.cursor is not None:
            position = decode_position(request.cursor)
            if position is None:
                raise InvalidRequestError(SafeDetail.CURSOR)
            if position.digest != digest:
                raise ConflictError(SafeDetail.CURSOR)
        query = _query(request.query)
        if request.query is not None and query is None:
            raise InvalidRequestError(SafeDetail.QUERY)
        # EIX-1c: every kind and family is a candidate; an unqualified one is served
        # as an evidence item (the `kind` filter is a search hint over both).
        candidates = self._repository.fact_candidates(
            self._principal,
            request.project_id,
            drive_id=request.drive_id,
            path_prefix=request.path_prefix,
            kind=request.kind,
            date_from=request.date_from,
            date_to=request.date_to,
            required=[] if query is None else _required_tokens(query),
            limit=MAX_FACT_CANDIDATES + 1,
        )
        capped = len(candidates) > MAX_FACT_CANDIDATES
        ranked: list[tuple[FactSortKey, int]] = []
        for index, item in enumerate(candidates[:MAX_FACT_CANDIDATES]):
            key = fact_sort_key(
                item.fact,
                query,
                observed_at=item.observed_at,
                drive_id=item.drive_id,
                path=item.path,
            )
            if key is not None and (position is None or key > position.key):
                ranked.append((key, index))
        ranked.sort()
        page = ranked[: request.limit]
        next_cursor = None
        if len(ranked) > request.limit:
            next_cursor = encode_position(FactPosition(digest=digest, key=page[-1][0]))
        served: list[dict[str, object]] = []
        evidence: list[dict[str, object]] = []
        reading = request.include_model_reading
        for _key, index in page:
            item = candidates[index]
            into = served
            payload = fact_payload(item.fact, drive_id=item.drive_id, path=item.path)
            if not self._serving.structured(item.extractor_id, item.fact.kind):
                into = evidence
                payload = evidence_payload(
                    item.fact, drive_id=item.drive_id, path=item.path, model_reading=reading
                )
            into.append(
                {
                    "file": {
                        "drive_id": item.drive_id,
                        "root_kind": item.root_kind,
                        "root_name": item.root_name,
                        "workspace_id": item.workspace_id,
                        "path": item.path,
                        "version": item.version,
                        "sha256": item.sha256,
                        "extractor_id": item.extractor_id,
                        "observed_at": None
                        if item.observed_at is None
                        else item.observed_at.isoformat(),
                    },
                    "enrichment": {
                        "status": item.enrichment_status,
                        "summary_scope": item.summary_scope,
                        "complete": item.complete,
                        "currentness": "current",
                    },
                    **payload,
                }
            )
        return {
            "project_id": request.project_id,
            "query": request.query,
            "kind": request.kind,
            "facts": served,
            "evidence": evidence,
            "next_cursor": next_cursor,
            "candidates_capped": capped,
            "current_only": True,
            "served_kinds": list(self._serving.served_kinds),
            "served_families": sorted(self._serving.families),
            "label": ENRICHMENT_LABEL,
            "trust": TRUST,
        }

    def document(self, request: DocumentRequest) -> dict[str, object]:
        """One register file's whole enrichment (module docstring)."""
        self._owned(request.project_id)
        rows = self._repository.register_rows(
            self._principal,
            request.project_id,
            drive_id=None,
            path_prefix=None,
            after=None,
            limit=2,
            files=[(request.drive_id, request.path)],
        )
        if not rows:
            raise NotFoundError(SafeDetail.PATH)
        row = rows[0]
        record = row.enrichment
        status = served_status(record, enabled=self._enrichment_enabled)
        identity = row.payload()
        key = row.enrichment_key
        reading = request.include_model_reading
        withheld = self._serving.withheld(row.extractor_id, model_reading=reading)
        served = record is not None and key is not None and serves_content(record)
        if record is None or key is None or not served:
            if request.cursor is not None:
                raise ConflictError(SafeDetail.CURSOR)
            return {
                "project_id": request.project_id,
                "file": identity,
                "enrichment": {
                    "status": status.value,
                    "reason": None,
                    "withheld": [],
                    "currentness": "none"
                    if record is None
                    else ("current" if record.current else "stale"),
                    "summary": None,
                    "summary_reading": None,
                    "summary_scope": None,
                    "summary_citations": [],
                    "topics": [],
                    "sections": [],
                    "facts": [],
                    "evidence": [],
                    "fact_count": 0,
                    "conflicts": [],
                    "coverage": None,
                    "gaps": None,
                    "method": None,
                    "model": None,
                    "prompt_version": None,
                    "generated_at": None,
                    "label": None,
                },
                "next_cursor": None,
                "trust": TRUST,
            }
        digest = _digest(
            "document",
            request.project_id,
            request.drive_id,
            request.path,
            record.input_marker,
            None if record.generated_at is None else record.generated_at.isoformat(),
            record.fact_count,
            self._grants,
            self._serving.marker,
            reading,
        )
        cursor = _decoded(request.cursor, digest)
        after: int | None = None
        if cursor is not None:
            if not cursor.path.isdigit():
                raise InvalidRequestError(SafeDetail.CURSOR)
            after = int(cursor.path)
        summarised = not withheld
        facts = list(
            self._repository.document_facts(
                self._principal,
                request.project_id,
                key,
                after=after,
                limit=DOCUMENT_FACT_PAGE + 1,
            )
        )
        page = facts[:DOCUMENT_FACT_PAGE]
        next_cursor = None
        if len(facts) > DOCUMENT_FACT_PAGE:
            next_cursor = encode_cursor(
                RegisterCursor(digest=digest, drive_id="", path=str(page[-1].ordinal))
            )
        first = cursor is None
        notes = (
            self._repository.document_notes(self._principal, request.project_id, key)
            if first and summarised
            else ()
        )
        # A conflict group is the model's reading (same subject, other value): it
        # groups structured facts, and evidence items only when readings are asked.
        conflicts = (
            conflict_groups(
                fact
                for fact in self._repository.conflicting_facts(
                    self._principal, request.project_id, key
                )
                if reading or self._serving.structured(row.extractor_id, fact.kind)
            )
            if first
            else None
        )
        structured, evidence = split_facts(page, self._serving, row.extractor_id)
        locators = (
            self._repository.passage_locators(
                self._principal, request.project_id, key, _ordinals(record, notes)
            )
            if first
            else {}
        )
        drive, path = row.drive_id, row.path
        summary = (record.summary_text or "")[:MAX_SERVED_SUMMARY] or None
        summary = summary if first and summarised else None
        return {
            "project_id": request.project_id,
            "file": identity if first else None,
            "enrichment": {
                "status": status.value,
                "reason": UNVERIFIED_REASON if withheld else None,
                "withheld": withheld,
                "currentness": "current",
                "summary": summary,
                "summary_reading": dict(MODEL_READING) if summary is not None else None,
                "summary_scope": record.summary_scope,
                "summary_citations": _summary_citations(record, locators, drive, path)
                if first and summarised
                else [],
                "topics": list(record.topics) if first and summarised else [],
                "sections": [_section(item, locators, drive, path) for item in notes],
                "facts": [fact_payload(fact, drive_id=drive, path=path) for fact in structured],
                "evidence": [
                    evidence_payload(fact, drive_id=drive, path=path, model_reading=reading)
                    for fact in evidence
                ],
                "fact_count": record.fact_count,
                "conflicts": conflicts,
                "coverage": coverage_payload(record),
                "gaps": _gaps(record, identity) if first else None,
                "method": "local_model",
                "model": record.model_name,
                "prompt_version": record.prompt_version,
                "generated_at": None
                if record.generated_at is None
                else record.generated_at.isoformat(),
                "label": ENRICHMENT_LABEL,
            },
            "next_cursor": next_cursor,
            "trust": TRUST,
        }


def _ordinals(record: StoredEnrichment, notes: Sequence[NotesRecord]) -> list[int]:
    """Every passage ordinal whose locator the document read shows."""
    found: set[int] = set()
    for item in notes:
        found.update((item.first_ordinal, item.last_ordinal))
        found.update(o for label in item.labels if (o := parse_label(label)) is not None)
    for cited in record.summary_evidence:
        for name in ("first", "last"):
            value = cited.get(name)
            if type(value) is int:
                found.add(value)
    return sorted(found)


def _cite(locators: Mapping[int, str], ordinal: int | None, drive: str, path: str) -> str | None:
    locator = None if ordinal is None else locators.get(ordinal)
    return None if locator is None else native_passage_citation(drive, path, locator)


def _section(
    item: NotesRecord, locators: Mapping[int, str], drive: str, path: str
) -> dict[str, object]:
    return {
        "chunk_index": item.chunk_index,
        "first_ordinal": item.first_ordinal,
        "last_ordinal": item.last_ordinal,
        "first_locator": locators.get(item.first_ordinal),
        "last_locator": locators.get(item.last_ordinal),
        "chars": item.chars,
        "notes": item.notes,
        "read": item.read,
        "citations": [
            {
                "label": label,
                "passage": (ordinal := parse_label(label)),
                "locator": None if ordinal is None else locators.get(ordinal),
                "citation": _cite(locators, ordinal, drive, path),
            }
            for label in item.labels
        ],
    }


def _summary_citations(
    record: StoredEnrichment, locators: Mapping[int, str], drive: str, path: str
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for cited in record.summary_evidence:
        first = cited.get("first")
        last = cited.get("last")
        start = first if type(first) is int else None
        out.append(
            {
                "label": cited.get("label"),
                "first_ordinal": start,
                "last_ordinal": last if type(last) is int else None,
                "locator": None if start is None else locators.get(start),
                "citation": _cite(locators, start, drive, path),
            }
        )
    return out


def _gaps(record: StoredEnrichment, identity: Mapping[str, object]) -> dict[str, object]:
    extraction = identity.get("extraction")
    gaps = extraction.get("gaps") if isinstance(extraction, Mapping) else None
    truncated = extraction.get("truncated") if isinstance(extraction, Mapping) else None
    return {
        "unread_chunks": max(record.chunks_total - record.chunks_done - record.chunks_failed, 0),
        "unreadable_chunks": record.chunks_failed,
        "unread_passages": max(record.passages_total - record.passages_read, 0),
        "unread_chars": max(record.chars_total - record.chars_read, 0),
        "extraction_gaps": list(gaps) if isinstance(gaps, list) else [],
        "extraction_truncated": truncated,
    }

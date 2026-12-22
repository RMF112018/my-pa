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
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from typing import Final

from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.ports import ProjectDocumentRegisterRepository
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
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
    "DEFAULT_SEARCH_LIMIT",
    "MAX_CURSOR_CHARS",
    "MAX_QUERY_CHARS",
    "MAX_SEARCH_LIMIT",
    "CorpusSearchRequest",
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

    @classmethod
    def build(
        cls,
        *,
        project_id: object,
        drive_id: object = None,
        path_prefix: object = None,
        limit: object = DEFAULT_LIMIT,
        cursor: object = None,
    ) -> RegisterRequest:
        return cls(
            project_id=_project(project_id),
            drive_id=_optional(drive_id, SafeDetail.DRIVE_ID, MAX_DRIVE_CHARS),
            path_prefix=_optional(path_prefix, SafeDetail.PATH, MAX_PREFIX_CHARS),
            limit=_limit(limit, MAX_LIMIT),
            cursor=_optional(cursor, SafeDetail.CURSOR, MAX_CURSOR_CHARS),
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
    ) -> CorpusSearchRequest:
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
        )

    @property
    def digest(self) -> str:
        return _digest(
            "corpus_search", self.project_id, self.query, self.drive_id, self.path_prefix
        )


class ProjectDocumentRegisterReads:
    """The two reads for one Principal, inside one unit of work."""

    def __init__(self, repository: ProjectDocumentRegisterRepository, *, principal_id: str) -> None:
        self._repository = repository
        self._principal = principal_id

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
        return {
            "project_id": request.project_id,
            "roots": self._roots(request.project_id) if cursor is None else None,
            "records": [row.payload() for row in page],
            "next_cursor": next_cursor,
            "evidence_label": "private_local_register",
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
        return {
            "project_id": request.project_id,
            "query": request.query,
            "hits": [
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
            ],
            "next_cursor": next_cursor,
        }

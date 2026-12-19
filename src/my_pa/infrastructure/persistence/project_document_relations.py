"""Persistence of document families, typed relations and cross-domain links (WP-PDI-5).

Revision b7e3c1a9d4f2. One class, `SqlProjectDocumentRelations`, on one
transaction's connection:

* **Derivation inputs** (the pass, `application.project_document_relations`):
  the project's current document versions through the WP-PDI-3 reads' own
  query-time guard (`_current_guard`: active INDEX head, `current` presence, no
  withholding); each version's SHA-256 from its `verified` mirror binding at
  that exact eTag (WP-PDI-9) or else its admitted CONTENT object's source
  digest; its admitted captured passages through the store's guarded current
  passage select (`guarded_current_passages`, WP-PDI-2/4: valid object, exact
  current eTag, CONTENT enabled, no withholding, native binding still verified),
  streamed (`head_passages`: each version's head only; `document_passages`:
  every passage, whole, a fetch at a time); the project's known parties (the
  WP-PDI-11 rule); and the project's native records through the shared vector
  index's source registry (`SqlChunkRepository.project_sources`: each reader's
  own Project column), read whole by id (`native_texts`). WP-PDI-24: nothing is
  cut; every current version and record is probed and read.
* **Writes**: only the three `project_document_relation*` /
  `project_document_family_members` tables. No native record table, no PDI
  catalog table and no entity table is written here (a guard test walks this
  module's statements).
* **Reads** (`contracts.ports.ProjectDocumentRelationRepository`): relation and
  membership pages on the scoped item keys (the revision's indexes), and the
  facts the read's query-time guard needs: each endpoint's current exact
  version, withholding, current captured content, byte digest evidence and
  each native record's current version and Project.

Every statement is partitioned through `partition_criterion` (the inherited
`_mine`), joins through `matching_partition_criterion`, inserts through
`principal_bound_values`.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Generator, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, case, distinct, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row, RowMapping
from sqlalchemy.sql.elements import ColumnElement

from my_pa.contracts.ports import ProjectDocumentRelationRepository
from my_pa.domain.project_documents.classification import HEAD_PASSAGES, KnownParty, Passage
from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.relations import (
    RULES_VERSION,
    Coverage,
    CurrentDocument,
    Derivation,
    DocumentVersion,
    Endpoint,
    EndpointKind,
    InputProbe,
    NativeSource,
    RelationState,
    RelationStatus,
    StoredMember,
    StoredRelation,
    relation_id_for,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from my_pa.domain.task.commitment import Commitment
from my_pa.infrastructure.persistence.commitment_management import (
    SqlCommitmentManagementRepository,
)
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_document_classification import (
    SqlProjectDocumentClassificationStore,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.project_documents import (
    WITHHOLD_PRESENCE,
    current,
    guarded_current_passages,
    guarded_current_versions,
    heads,
    items,
    registrations,
)
from my_pa.infrastructure.persistence.tables import (
    project_document_family_members,
    project_document_mirror_bindings,
    project_document_relation_states,
    project_document_relations,
)

__all__ = ["NATIVE_SOURCE_KINDS", "SqlProjectDocumentRelations"]

relations_ = project_document_relations
members_ = project_document_family_members
states_ = project_document_relation_states
bindings = project_document_mirror_bindings

#: The native endpoint kinds the pass reads, each through its registry reader.
NATIVE_SOURCE_KINDS: Final[Mapping[EndpointKind, SemanticSourceKind]] = {
    EndpointKind.COMMUNICATION_MESSAGE: SemanticSourceKind.COMMUNICATION_MESSAGE,
    EndpointKind.MEETING: SemanticSourceKind.MEETING,
    EndpointKind.MEETING_NOTE: SemanticSourceKind.MEETING_NOTE,
    EndpointKind.MEETING_TRANSCRIPT: SemanticSourceKind.MEETING_TRANSCRIPT,
    EndpointKind.CONSTRAINT: SemanticSourceKind.CONSTRAINT,
    EndpointKind.TASK: SemanticSourceKind.TASK,
    EndpointKind.SCHEDULE_ACTIVITY: SemanticSourceKind.SCHEDULE_ACTIVITY,
}
#: A native record is linked only by an issued, citable id (never a composite key).
_RECORD_ID: Final = re.compile(r"\A[a-z]{2,8}_[0-9a-f]{24,64}\Z")
_BATCH: Final = 500
#: Passage rows fetched at once while a version is read (each at most 20 000
#: characters, so a fetch holds a few million characters at most).
_PASSAGE_FETCH: Final = 100
#: A schedule activity's first characters: enough to decide its code exactly.
_ACTIVITY_CHARS: Final = 64
_LIVE: Final = (RelationStatus.CANDIDATE.value, RelationStatus.VERIFIED.value)
_RANK: Final = case(
    (relations_.c.status == RelationStatus.VERIFIED.value, 0),
    (relations_.c.status == RelationStatus.CANDIDATE.value, 1),
    (relations_.c.status == RelationStatus.REJECTED.value, 2),
    else_=3,
)
_MEMBER_RANK: Final = case(
    (members_.c.status == RelationStatus.VERIFIED.value, 0),
    (members_.c.status == RelationStatus.CANDIDATE.value, 1),
    (members_.c.status == RelationStatus.REJECTED.value, 2),
    else_=3,
)


_REFRESHED_RELATION: Final = (
    "status",
    "status_reason",
    "confidence",
    "family_id",
    "content_basis",
    "evidence",
    "rules_version",
    "source_sha256",
    "target_sha256",
)
_REFRESHED_MEMBER: Final = (
    "status",
    "status_reason",
    "basis",
    "conflict",
    "content_basis",
    "revision",
    "revision_basis",
    "evidence",
    "rules_version",
)


def _differs(stored: object, derived: object) -> bool:
    if isinstance(stored, Decimal) or isinstance(derived, Decimal):
        return Decimal(str(stored)) != Decimal(str(derived))
    return stored != derived


def _batches[T](rows: Sequence[T]) -> list[Sequence[T]]:
    return [rows[start : start + _BATCH] for start in range(0, len(rows), _BATCH)]


def _endpoint(row: RowMapping, side: str) -> Endpoint:
    return Endpoint(
        kind=EndpointKind(row[f"{side}_kind"]),
        drive_id=row[f"{side}_drive_id"],
        item_id=row[f"{side}_item_id"],
        version=row[f"{side}_version"],
        record_id=row[f"{side}_record_id"],
        digest=row[f"{side}_sha256"],
    )


def _stored_relation(row: Row[Any]) -> StoredRelation:
    mapping = row._mapping
    return StoredRelation(
        relation_id=mapping["relation_id"],
        relation_type=mapping["relation_type"],
        method=mapping["method"],
        rules_version=mapping["rules_version"],
        status=mapping["status"],
        status_reason=mapping["status_reason"],
        confidence=float(mapping["confidence"]),
        source=_endpoint(mapping, "source"),
        target=_endpoint(mapping, "target"),
        family_id=mapping["family_id"],
        content_basis=bool(mapping["content_basis"]),
        evidence=tuple(mapping["evidence"] or ()),
        derived_at=mapping["derived_at"],
        status_since=mapping["status_since"],
    )


def _stored_member(row: Row[Any]) -> StoredMember:
    mapping = row._mapping
    return StoredMember(
        family_id=mapping["family_id"],
        key_kind=mapping["key_kind"],
        key_value=mapping["key_value"],
        drive_id=mapping["drive_id"],
        item_id=mapping["item_id"],
        source_etag=mapping["source_etag"],
        rules_version=mapping["rules_version"],
        status=mapping["status"],
        status_reason=mapping["status_reason"],
        basis=mapping["basis"],
        conflict=bool(mapping["conflict"]),
        content_basis=bool(mapping["content_basis"]),
        revision=mapping["revision"],
        revision_basis=mapping["revision_basis"],
        evidence=tuple(mapping["evidence"] or ()),
        derived_at=mapping["derived_at"],
        status_since=mapping["status_since"],
    )


def _endpoint_values(side: str, endpoint: Endpoint) -> dict[str, object]:
    return {
        f"{side}_kind": endpoint.kind.value,
        f"{side}_drive_id": endpoint.drive_id,
        f"{side}_item_id": endpoint.item_id,
        f"{side}_version": endpoint.version,
        f"{side}_record_id": endpoint.record_id,
        f"{side}_sha256": endpoint.digest if endpoint.kind is EndpointKind.DOCUMENT else None,
    }


class SqlProjectDocumentRelations(SqlProjectDocumentReads, ProjectDocumentRelationRepository):
    """Derivation inputs, writes and guarded reads of one project's relations."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)
        #: One window's commitments, read once per transaction (`native_texts`).
        self._window_commitments: dict[tuple[str, str], list[Commitment]] = {}

    # --- derivation inputs ----------------------------------------------------------

    def registered_projects(self, principal_id: str) -> list[str]:
        """Every registered project of the Principal with an active INDEX head."""
        rows = self._connection.execute(
            select(registrations.c.project_id)
            .where(
                partition_criterion(registrations, capture_context(principal_id)),
                select(heads.c.project_id)
                .where(
                    partition_criterion(heads, capture_context(principal_id)),
                    heads.c.project_id == registrations.c.project_id,
                    heads.c.kind == "index",
                    heads.c.active_admission_id.is_not(None),
                )
                .exists(),
            )
            .order_by(registrations.c.project_id)
        ).all()
        return [row.project_id for row in rows]

    def _current_select(self, principal_id: str, project_id: str) -> Any:  # noqa: ANN401
        return select(
            current.c.drive_id,
            current.c.item_id,
            current.c.source_etag,
            current.c.library_side,
            current.c.item_name,
            current.c.tree_path,
            current.c.web_url,
            current.c.last_modified_utc,
            current.c.index_publication_id,
        ).where(*self._current_guard(principal_id, project_id))

    def probe(self, principal_id: str, project_id: str, *, window: str) -> InputProbe:
        """The cheap change probe: ids, versions and metadata only, never text.

        Reads every current version (in key order) with its metadata and digest,
        the current content object versions, every native kind's record ids and
        versions (in kind, then id order) and the known parties, and digests them
        with `window` (the rules' read windows) and the rules version. Nothing is
        left out: the pacing settings shape how many passes a sweep takes, never
        what it derives, so they are not part of the digest (WP-PDI-24).
        """
        rows = self._connection.execute(
            self._current_select(principal_id, project_id).order_by(
                current.c.drive_id, current.c.item_id
            )
        ).all()
        selected = {(row.drive_id, row.item_id) for row in rows}
        verified = {
            (row.drive_id, row.item_id, row.source_etag): row.sha256
            for row in self._connection.execute(
                select(
                    bindings.c.drive_id,
                    bindings.c.item_id,
                    bindings.c.source_etag,
                    bindings.c.sha256,
                ).where(
                    self._mine(bindings, principal_id, project_id),
                    bindings.c.status == BindingStatus.VERIFIED.value,
                    bindings.c.sha256.is_not(None),
                )
            )
        }
        # One row per guarded current object version: the passage guard without
        # the passage join, so the probe reads no text and scans no passage row.
        inner = guarded_current_versions(principal_id, project_id).subquery()
        content: dict[tuple[str, str, str], tuple[str, str | None]] = {}
        for row in self._connection.execute(
            select(
                inner.c.drive_id,
                inner.c.item_id,
                inner.c.source_etag,
                inner.c.version_key,
                inner.c.source_sha256,
            )
        ):
            if (row.drive_id, row.item_id) in selected:
                content[(row.drive_id, row.item_id, row.source_etag)] = (
                    row.version_key,
                    row.source_sha256,
                )
        digest = hashlib.sha256(f"{RULES_VERSION}\x1ewhole\x1e{window}".encode())

        def part(*values: object) -> None:
            for value in values:
                digest.update(b"\x1f")
                digest.update(str(value).encode("utf-8"))
            digest.update(b"\x1e")

        documents: list[DocumentVersion] = []
        for row in rows:
            key = (row.drive_id, row.item_id, row.source_etag)
            version_key, content_sha = content.get(key, ("", None))
            sha, basis = verified.get(key), "mirror_binding"
            if sha is None:
                sha, basis = content_sha, "content_object"
            document = DocumentVersion(
                drive_id=row.drive_id,
                item_id=row.item_id,
                source_etag=row.source_etag,
                library=row.library_side,
                name=row.item_name,
                path=row.tree_path,
                web_url=row.web_url or None,
                modified_utc=row.last_modified_utc or None,
                digest=sha,
                digest_basis=basis if sha is not None else None,
            )
            documents.append(document)
            part(
                "d",
                *key,
                document.name,
                document.path,
                document.web_url,
                document.modified_utc,
                document.digest,
                document.digest_basis,
                version_key,
            )
        natives: list[Endpoint] = []
        for kind, versions in self._native_versions_all(principal_id, project_id).items():
            for record_id, version in versions:
                natives.append(Endpoint(kind=kind, version=version, record_id=record_id))
                part("n", kind.value, record_id, version)
        for party in sorted(
            self.known_parties(principal_id, project_id), key=lambda p: (p.entity_id, p.name)
        ):
            part("e", party.entity_id, party.name)
        return InputProbe(
            digest=digest.hexdigest(),
            documents=tuple(documents),
            content_keys=frozenset(content),
            natives=tuple(natives),
        )

    def _native_versions_all(
        self, principal_id: str, project_id: str
    ) -> dict[EndpointKind, list[tuple[str, str]]]:
        """Per native kind: every `(record id, version)` of this project, in id order."""
        chunks = SqlChunkRepository(self._connection)
        found: dict[EndpointKind, list[tuple[str, str]]] = {}
        for kind, source_kind in NATIVE_SOURCE_KINDS.items():
            found[kind] = [
                (record_id, version)
                for record_id, version in chunks.project_source_versions(
                    principal_id, source_kind, project_id, limit=None
                )
                if _RECORD_ID.fullmatch(record_id) is not None
            ]
        found[EndpointKind.COMMITMENT] = [
            (commitment.commitment_id, str(commitment.version))
            for commitment in self._commitments(principal_id, project_id)
        ]
        return found

    def _commitments(self, principal_id: str, project_id: str) -> list[Commitment]:
        """Every commitment of the project, in id order (paged, never cut)."""
        repository = SqlCommitmentManagementRepository(self._connection)
        found: list[Commitment] = []
        after: str | None = None
        while True:
            page = repository.list_commitments(
                principal_id, project_ids=[project_id], after=after, limit=_BATCH
            )
            found.extend(page)
            if len(page) < _BATCH:
                break
            after = page[-1].commitment_id
        return sorted(found, key=lambda commitment: commitment.commitment_id)

    def current_totals(self, principal_id: str, project_id: str) -> tuple[int, int]:
        """How many current versions and native records in scope the project has now."""
        inner = self._current_select(principal_id, project_id).subquery()
        documents = self._connection.execute(select(func.count()).select_from(inner)).scalar_one()
        natives = sum(
            len(found) for found in self._native_versions_all(principal_id, project_id).values()
        )
        return int(documents), natives

    def _passage_rows(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        content_keys: frozenset[tuple[str, str, str]],
        *,
        head_only: bool,
    ) -> Generator[Row[Any]]:
        wanted = [d for d in documents if (d.drive_id, d.item_id, d.source_etag) in content_keys]
        for batch in _batches(wanted):
            etags = {d.key: d.source_etag for d in batch}
            inner = guarded_current_passages(principal_id, project_id).subquery()
            document = (inner.c.drive_id, inner.c.item_id)
            ranked = (
                select(
                    inner.c.drive_id,
                    inner.c.item_id,
                    inner.c.source_etag,
                    inner.c.ordinal,
                    inner.c.locator,
                    inner.c.text,
                    func.row_number()
                    .over(partition_by=document, order_by=inner.c.ordinal)
                    .label("rank"),
                )
                .where(tuple_(*document).in_(list(etags)))
                .subquery()
            )
            statement = (
                select(
                    ranked.c.drive_id,
                    ranked.c.item_id,
                    ranked.c.source_etag,
                    ranked.c.ordinal,
                    ranked.c.locator,
                    ranked.c.text,
                )
                .where(*((ranked.c.rank <= HEAD_PASSAGES,) if head_only else ()))
                .order_by(ranked.c.drive_id, ranked.c.item_id, ranked.c.ordinal)
                .execution_options(yield_per=_PASSAGE_FETCH)
            )
            for row in self._connection.execute(statement):
                if etags.get((row.drive_id, row.item_id)) == row.source_etag:
                    yield row

    def head_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], tuple[Passage, ...]]]:
        """Each version's first `HEAD_PASSAGES` captured passages (by ordinal), one
        version at a time (WP-PDI-24: the layout reads only heads)."""
        key: tuple[str, str] | None = None
        found: list[Passage] = []
        for row in self._passage_rows(
            principal_id, project_id, documents, content_keys, head_only=True
        ):
            row_key = (row.drive_id, row.item_id)
            if row_key != key:
                if key is not None:
                    yield key, tuple(found)
                key, found = row_key, []
            found.append(Passage(row.ordinal, row.locator, row.text))
        if key is not None:
            yield key, tuple(found)

    def document_passages(
        self,
        principal_id: str,
        project_id: str,
        documents: Sequence[DocumentVersion],
        *,
        content_keys: frozenset[tuple[str, str, str]],
    ) -> Generator[tuple[tuple[str, str], Passage]]:
        """Every captured passage of `documents`' current versions, whole, in key then
        ordinal order (the probe's order), streamed: at most one fetch of rows is held
        at a time, and nothing is cut (WP-PDI-24). Close the iterator to stop early."""
        for row in self._passage_rows(
            principal_id, project_id, documents, content_keys, head_only=False
        ):
            yield (row.drive_id, row.item_id), Passage(row.ordinal, row.locator, row.text)

    def activity_sources(self, principal_id: str, project_id: str) -> list[NativeSource]:
        """Every schedule activity of the project with the first `_ACTIVITY_CHARS` of its
        title and body: exactly what decides its code (`relations.activity_code`)."""
        found: list[NativeSource] = []
        for document in SqlChunkRepository(self._connection).project_sources(
            principal_id,
            SemanticSourceKind.SCHEDULE_ACTIVITY,
            project_id,
            limit=None,
            max_chars=_ACTIVITY_CHARS,
        ):
            if _RECORD_ID.fullmatch(document.source_id) is None:
                continue
            text = "\n".join(part for part in (document.title, document.body) if part)
            found.append(
                NativeSource(
                    kind=EndpointKind.SCHEDULE_ACTIVITY,
                    record_id=document.source_id,
                    version=document.source_version,
                    text=text[:_ACTIVITY_CHARS],
                )
            )
        return found

    def native_texts(
        self, principal_id: str, project_id: str, natives: Sequence[Endpoint]
    ) -> list[NativeSource]:
        """The whole text (title and body, never cut) of each named native record still
        in the project, in the order named; a record gone since the probe is absent."""
        wanted: dict[EndpointKind, list[str]] = {}
        for native in natives:
            wanted.setdefault(native.kind, []).append(native.record_id or "")
        found: dict[tuple[EndpointKind, str], NativeSource] = {}
        chunks = SqlChunkRepository(self._connection)
        for kind, record_ids in wanted.items():
            if kind is EndpointKind.COMMITMENT:
                named = set(record_ids)
                scope = (principal_id, project_id)
                if scope not in self._window_commitments:
                    self._window_commitments[scope] = self._commitments(principal_id, project_id)
                for commitment in self._window_commitments[scope]:
                    if commitment.commitment_id in named:
                        found[(kind, commitment.commitment_id)] = NativeSource(
                            kind=kind,
                            record_id=commitment.commitment_id,
                            version=str(commitment.version),
                            text=commitment.summary,
                        )
                continue
            source_kind = NATIVE_SOURCE_KINDS.get(kind)
            if source_kind is None:
                continue
            for batch in _batches(record_ids):
                for document in chunks.project_sources(
                    principal_id,
                    source_kind,
                    project_id,
                    limit=len(batch),
                    source_ids=batch,
                ):
                    if _RECORD_ID.fullmatch(document.source_id) is None:
                        continue
                    text = "\n".join(part for part in (document.title, document.body) if part)
                    found[(kind, document.source_id)] = NativeSource(
                        kind=kind,
                        record_id=document.source_id,
                        version=document.source_version,
                        text=text,
                    )
        return [
            found[(native.kind, native.record_id or "")]
            for native in natives
            if (native.kind, native.record_id or "") in found
        ]

    def known_parties(self, principal_id: str, project_id: str) -> list[KnownParty]:
        """The project's known parties (WP-PDI-11's rule, read as it reads them)."""
        return SqlProjectDocumentClassificationStore(self._connection).known_parties(
            principal_id, project_id
        )

    # --- state ------------------------------------------------------------------------

    def relation_state(self, principal_id: str, project_id: str) -> RelationState | None:
        row = self._connection.execute(
            select(states_).where(self._mine(states_, principal_id, project_id))
        ).first()
        if row is None:
            return None
        return RelationState(
            project_id=row.project_id,
            passes=row.passes,
            failures=row.failures,
            last_pass_at=row.last_pass_at,
            last_outcome=row.last_outcome,
            last_success_at=row.last_success_at,
            rules_version=row.rules_version,
            input_digest=row.input_digest,
            documents=row.documents,
            native_records=row.native_records,
            relations=row.relations,
            memberships=row.memberships,
            truncated=bool(row.truncated),
        )

    def known_relation_projects(self, principal_id: str) -> list[str]:
        rows = self._connection.execute(
            select(states_.c.project_id)
            .where(partition_criterion(states_, capture_context(principal_id)))
            .order_by(states_.c.project_id)
        ).all()
        return [row.project_id for row in rows]

    def record_pass(
        self,
        principal_id: str,
        project_id: str,
        *,
        now: datetime,
        outcome: str,
        success: bool,
        input_digest: str | None,
        counts: Mapping[str, int],
        truncated: bool,
        duration_ms: int,
    ) -> None:
        values = principal_bound_values(
            {
                "project_id": project_id,
                "passes": 1,
                "failures": 0 if success else 1,
                "last_pass_at": now,
                "last_outcome": outcome,
                "last_success_at": now if success else None,
                "rules_version": RULES_VERSION if success else None,
                "input_digest": input_digest if success else None,
                "documents": counts.get("documents"),
                "native_records": counts.get("native_records"),
                "relations": counts.get("relations"),
                "memberships": counts.get("memberships"),
                "truncated": truncated,
                "duration_ms": duration_ms,
                "updated_at": now,
            },
            states_,
            capture_context(principal_id),
        )
        statement = pg_insert(states_).values(**values)
        excluded = statement.excluded
        changes: dict[str, Any] = {
            "passes": states_.c.passes + 1,
            "failures": states_.c.failures + (0 if success else 1),
            "last_pass_at": now,
            "last_outcome": outcome,
            "duration_ms": duration_ms,
            "updated_at": now,
        }
        if success:
            for name in (
                "last_success_at",
                "rules_version",
                "input_digest",
                "documents",
                "native_records",
                "relations",
                "memberships",
                "truncated",
            ):
                changes[name] = excluded[name]
        self._connection.execute(
            statement.on_conflict_do_update(
                index_elements=[states_.c.principal_id, states_.c.project_id], set_=changes
            )
        )

    # --- writes -------------------------------------------------------------------------

    def apply(
        self,
        principal_id: str,
        project_id: str,
        derivation: Derivation,
        now: datetime,
        *,
        coverage: Coverage,
    ) -> Counter[str]:
        """Insert new rows, refresh changed ones and make stale the live rows this pass
        answers for but no longer derives, or whose endpoint is no longer current
        (`Coverage`). Never deletes.

        Every derived row was derived from whole inputs, so it is always refreshed;
        a stored row whose source the pass did not read (outside its window) keeps
        its state. Only live rows are loaded whole; a derived row that is not live
        is looked up by id. The live totals after the writes are counted.
        """
        counts: Counter[str] = Counter()
        context = capture_context(principal_id)
        derived: dict[str, dict[str, object]] = {}
        # Rows with a held version at either end keep their stored state: neither
        # refreshed nor made stale (the layout ran without that version's head).
        kept: set[str] = set()
        for relation in derivation.relations:
            relation_id = relation_id_for(project_id, relation)
            if coverage.touches_held(relation.source, relation.target):
                kept.add(relation_id)
            derived[relation_id] = {
                "project_id": project_id,
                "relation_id": relation_id,
                "relation_type": relation.relation_type.value,
                "method": relation.method.value,
                "rules_version": RULES_VERSION,
                "status": relation.status.value,
                "status_reason": relation.reason,
                "confidence": Decimal(f"{relation.confidence:.2f}"),
                **_endpoint_values("source", relation.source),
                **_endpoint_values("target", relation.target),
                "family_id": relation.family_id,
                "content_basis": relation.content_basis,
                "evidence": [dict(ref) for ref in relation.evidence],
                "derived_at": now,
                "last_derived_at": now,
                "status_since": now,
            }
        r = relations_
        stored: dict[str, Row[Any]] = {
            row.relation_id: row
            for row in self._connection.execute(
                select(r).where(self._mine(r, principal_id, project_id), r.c.status.in_(_LIVE))
            )
        }
        others = sorted(set(derived) - set(stored))
        for ids in _batches(others):
            for row in self._connection.execute(
                select(r).where(
                    self._mine(r, principal_id, project_id), r.c.relation_id.in_(list(ids))
                )
            ):
                stored[row.relation_id] = row
        new = [values for relation_id, values in derived.items() if relation_id not in stored]
        for batch in _batches(new):
            self._connection.execute(
                pg_insert(r)
                .values([principal_bound_values(dict(v), r, context) for v in batch])
                .on_conflict_do_nothing()
            )
        counts["relations_inserted"] = len(new)
        for relation_id, values in derived.items():
            before = stored.get(relation_id)
            if before is None or relation_id in kept:
                continue
            changes = {
                name: values[name]
                for name in _REFRESHED_RELATION
                if _differs(before._mapping[name], values[name])
            }
            if not changes:
                continue
            if "status" in changes:
                changes["status_since"] = now
                counts["relations_status_changed"] += 1
            changes["last_derived_at"] = now
            self._connection.execute(
                update(r)
                .where(self._mine(r, principal_id, project_id), r.c.relation_id == relation_id)
                .values(**changes)
            )
            counts["relations_refreshed"] += 1
        gone: list[str] = []
        for relation_id, row in stored.items():
            if relation_id in derived or row.status not in _LIVE:
                continue
            source = _endpoint(row._mapping, "source")
            target = _endpoint(row._mapping, "target")
            if (
                coverage.answers_for_row(source, target, row.method)
                or not coverage.current(source)
                or not coverage.current(target)
            ):
                gone.append(relation_id)
        for stale_ids in _batches(gone):
            result = self._connection.execute(
                update(r)
                .where(
                    self._mine(r, principal_id, project_id), r.c.relation_id.in_(list(stale_ids))
                )
                .values(
                    status=RelationStatus.STALE.value,
                    status_reason=case(
                        (r.c.rules_version != RULES_VERSION, "rules_changed"),
                        else_="no_longer_derived",
                    ),
                    status_since=now,
                    last_derived_at=now,
                )
            )
            counts["relations_made_stale"] += result.rowcount
        counts.update(self._apply_members(principal_id, project_id, derivation, now, coverage))
        counts["relations_live"] = self._live(r, principal_id, project_id)
        counts["memberships_live"] = self._live(members_, principal_id, project_id)
        return counts

    def _live(self, table: Any, principal_id: str, project_id: str) -> int:  # noqa: ANN401
        return int(
            self._connection.execute(
                select(func.count())
                .select_from(table)
                .where(self._mine(table, principal_id, project_id), table.c.status.in_(_LIVE))
            ).scalar_one()
        )

    def _apply_members(
        self,
        principal_id: str,
        project_id: str,
        derivation: Derivation,
        now: datetime,
        coverage: Coverage,
    ) -> Counter[str]:
        """Every pass derives every membership (the layout): a full diff, except for
        versions the pass held (their memberships keep their state)."""
        counts: Counter[str] = Counter()
        context = capture_context(principal_id)
        m = members_
        key = (m.c.family_id, m.c.drive_id, m.c.item_id, m.c.source_etag)
        derived: dict[tuple[str, str, str, str], dict[str, object]] = {}
        for member in derivation.members:
            derived[(member.family_id, member.drive_id, member.item_id, member.source_etag)] = {
                "project_id": project_id,
                "family_id": member.family_id,
                "drive_id": member.drive_id,
                "item_id": member.item_id,
                "source_etag": member.source_etag,
                "key_kind": member.key_kind,
                "key_value": member.key_value,
                "rules_version": RULES_VERSION,
                "status": member.status.value,
                "status_reason": member.reason,
                "basis": member.basis.value,
                "conflict": member.conflict,
                "content_basis": member.content_basis,
                "revision": member.revision,
                "revision_basis": member.revision_basis,
                "evidence": [dict(ref) for ref in member.evidence],
                "derived_at": now,
                "status_since": now,
            }
        stored: dict[tuple[str, str, str, str], Row[Any]] = {
            (row.family_id, row.drive_id, row.item_id, row.source_etag): row
            for row in self._connection.execute(
                select(m).where(self._mine(m, principal_id, project_id), m.c.status.in_(_LIVE))
            )
        }
        others = sorted(set(derived) - set(stored))
        for keys in _batches(others):
            for row in self._connection.execute(
                select(m).where(
                    self._mine(m, principal_id, project_id), tuple_(*key).in_(list(keys))
                )
            ):
                stored[(row.family_id, row.drive_id, row.item_id, row.source_etag)] = row
        new = [values for found, values in derived.items() if found not in stored]
        for batch in _batches(new):
            self._connection.execute(
                pg_insert(m)
                .values([principal_bound_values(dict(v), m, context) for v in batch])
                .on_conflict_do_nothing()
            )
        counts["memberships_inserted"] = len(new)
        for found, values in derived.items():
            before = stored.get(found)
            if before is None or coverage.holds(found[1], found[2]):
                continue
            changes = {
                name: values[name]
                for name in _REFRESHED_MEMBER
                if _differs(before._mapping[name], values[name])
            }
            if not changes:
                continue
            if "status" in changes:
                changes["status_since"] = now
                counts["memberships_status_changed"] += 1
            self._connection.execute(
                update(m)
                .where(self._mine(m, principal_id, project_id), tuple_(*key) == found)
                .values(**changes)
            )
            counts["memberships_refreshed"] += 1
        gone = [
            found
            for found, row in stored.items()
            if found not in derived
            and row.status in _LIVE
            and not coverage.holds(row.drive_id, row.item_id)
        ]
        for stale_keys in _batches(gone):
            result = self._connection.execute(
                update(m)
                .where(
                    self._mine(m, principal_id, project_id),
                    tuple_(*key).in_(list(stale_keys)),
                )
                .values(
                    status=RelationStatus.STALE.value,
                    status_reason=case(
                        (m.c.rules_version != RULES_VERSION, "rules_changed"),
                        else_="no_longer_derived",
                    ),
                    status_since=now,
                )
            )
            counts["memberships_made_stale"] += result.rowcount
        return counts

    # --- reads: pages ---------------------------------------------------------------------

    def relation_page(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        *,
        direction: str,
        relation_types: Sequence[str] | None,
        stored_statuses: Sequence[str],
        target_kinds: Sequence[str],
        content: bool,
        after: tuple[int, int, str] | None,
        limit: int,
    ) -> list[tuple[int, int, StoredRelation]]:
        """Up to `limit` rows naming the item, in `(rank, -confidence, id)` order.

        `target_kinds`: the endpoint kinds the caller may be shown on the other
        side (a row whose other end is of another kind is never read).
        `content`: whether rows with captured-passage evidence may be read.
        """
        r = relations_
        outgoing = and_(r.c.source_drive_id == drive_id, r.c.source_item_id == item_id)
        incoming = and_(r.c.target_drive_id == drive_id, r.c.target_item_id == item_id)
        sides: list[ColumnElement[bool]] = []
        if direction in ("outgoing", "both"):
            sides.append(and_(outgoing, r.c.target_kind.in_(list(target_kinds))))
        if direction in ("incoming", "both"):
            sides.append(and_(incoming, r.c.source_kind.in_(list(target_kinds))))
        score = (func.round(r.c.confidence * 100)).label("score")
        conditions: list[ColumnElement[bool]] = [
            self._mine(r, principal_id, project_id),
            or_(*sides),
            r.c.status.in_(list(stored_statuses)),
        ]
        if relation_types is not None:
            conditions.append(r.c.relation_type.in_(list(relation_types)))
        if not content:
            conditions.append(r.c.content_basis.is_(False))
        if after is not None:
            rank, negative, relation_id = after
            conditions.append(
                tuple_(_RANK, 100 - func.round(r.c.confidence * 100), r.c.relation_id)
                > tuple_(literal(rank), literal(negative), literal(relation_id))
            )
        rows = self._connection.execute(
            select(r, _RANK.label("rank"), score)
            .where(*conditions)
            .order_by(_RANK, func.round(r.c.confidence * 100).desc(), r.c.relation_id)
            .limit(limit)
        ).all()
        return [(int(row.rank), 100 - int(row.score), _stored_relation(row)) for row in rows]

    def family_ids_of_item(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, content: bool
    ) -> list[str]:
        """The families the item is a member of (`content`: whether passage-based
        memberships may be read)."""
        conditions: list[ColumnElement[bool]] = [
            self._mine(members_, principal_id, project_id),
            members_.c.drive_id == drive_id,
            members_.c.item_id == item_id,
            ~self._withheld_item(members_),
        ]
        if not content:
            conditions.append(members_.c.content_basis.is_(False))
        rows = self._connection.execute(
            select(distinct(members_.c.family_id)).where(*conditions).order_by(members_.c.family_id)
        ).all()
        return [row[0] for row in rows]

    def family_keys(
        self, principal_id: str, project_id: str, family_ids: Sequence[str], *, content: bool
    ) -> dict[str, tuple[str, str]]:
        """Each family's key, read only from members the caller may see: of an item
        neither withheld nor out of presence, and passage-based only with `content`.
        A family with no such member is absent (the same as an unknown id)."""
        conditions: list[ColumnElement[bool]] = [
            self._mine(members_, principal_id, project_id),
            members_.c.family_id.in_(list(family_ids)),
            ~self._withheld_item(members_),
        ]
        if not content:
            conditions.append(members_.c.content_basis.is_(False))
        rows = self._connection.execute(
            select(members_.c.family_id, members_.c.key_kind, members_.c.key_value)
            .where(*conditions)
            .distinct()
        ).all()
        return {row.family_id: (row.key_kind, row.key_value) for row in rows}

    def member_page(
        self,
        principal_id: str,
        project_id: str,
        family_ids: Sequence[str],
        *,
        statuses: Sequence[str],
        content: bool,
        after: tuple[str, int, str, str, str] | None,
        limit: int,
    ) -> list[tuple[int, StoredMember]]:
        m = members_
        conditions: list[ColumnElement[bool]] = [
            self._mine(m, principal_id, project_id),
            m.c.family_id.in_(list(family_ids)),
            m.c.status.in_(list(statuses)),
            # A withheld member is never read, so no page, count or cursor names it.
            ~self._withheld_item(m),
        ]
        if not content:
            conditions.append(m.c.content_basis.is_(False))
        order = (m.c.family_id, _MEMBER_RANK, m.c.drive_id, m.c.item_id, m.c.source_etag)
        if after is not None:
            conditions.append(tuple_(*order) > tuple_(*(literal(value) for value in after)))
        rows = self._connection.execute(
            select(m, _MEMBER_RANK.label("rank")).where(*conditions).order_by(*order).limit(limit)
        ).all()
        return [(int(row.rank), _stored_member(row)) for row in rows]

    # --- reads: the query-time guard's facts ----------------------------------------------

    def current_versions(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], CurrentDocument]:
        wanted = sorted(set(keys))
        found: dict[tuple[str, str], CurrentDocument] = {}
        for batch in _batches(wanted):
            for row in self._connection.execute(
                self._current_select(principal_id, project_id).where(
                    tuple_(current.c.drive_id, current.c.item_id).in_(list(batch))
                )
            ):
                found[(row.drive_id, row.item_id)] = CurrentDocument(
                    drive_id=row.drive_id,
                    item_id=row.item_id,
                    source_etag=row.source_etag,
                    library=row.library_side,
                    name=row.item_name,
                    web_url=row.web_url or None,
                    modified_utc=row.last_modified_utc or None,
                    index_publication_id=row.index_publication_id,
                )
        return found

    def withheld_items(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """The items withheld (revoked, out of scope, producer withholding) or unknown."""
        wanted = sorted(set(keys))
        known: set[tuple[str, str]] = set()
        withheld: set[tuple[str, str]] = set()
        for batch in _batches(wanted):
            for row in self._connection.execute(
                select(
                    items.c.drive_id,
                    items.c.item_id,
                    items.c.presence,
                    self._withheld(items).label("withheld"),
                ).where(
                    self._mine(items, principal_id, project_id),
                    tuple_(items.c.drive_id, items.c.item_id).in_(list(batch)),
                )
            ):
                key = (row.drive_id, row.item_id)
                known.add(key)
                if row.withheld or row.presence in WITHHOLD_PRESENCE:
                    withheld.add(key)
        return withheld | (set(wanted) - known)

    def content_versions(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str, str]]:
        """`(drive, item, eTag)` of the items whose captured content is current."""
        wanted = sorted(set(keys))
        found: set[tuple[str, str, str]] = set()
        inner = guarded_current_passages(principal_id, project_id).subquery()
        for batch in _batches(wanted):
            for row in self._connection.execute(
                select(inner.c.drive_id, inner.c.item_id, inner.c.source_etag)
                .where(tuple_(inner.c.drive_id, inner.c.item_id).in_(list(batch)))
                .distinct()
            ):
                found.add((row.drive_id, row.item_id, row.source_etag))
        return found

    def digest_holds(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str, str, str]]
    ) -> set[tuple[str, str, str, str]]:
        """`(drive, item, eTag, sha256)` still evidenced by a verified binding or the
        current CONTENT object's source digest."""
        wanted = sorted(set(keys))
        found: set[tuple[str, str, str, str]] = set()
        pairs = sorted({(d, i) for d, i, _, _ in wanted})
        inner = guarded_current_passages(principal_id, project_id).subquery()
        for batch in _batches(pairs):
            for row in self._connection.execute(
                select(
                    bindings.c.drive_id,
                    bindings.c.item_id,
                    bindings.c.source_etag,
                    bindings.c.sha256,
                ).where(
                    self._mine(bindings, principal_id, project_id),
                    bindings.c.status == BindingStatus.VERIFIED.value,
                    tuple_(bindings.c.drive_id, bindings.c.item_id).in_(list(batch)),
                )
            ):
                found.add((row.drive_id, row.item_id, row.source_etag, row.sha256))
            for row in self._connection.execute(
                select(
                    inner.c.drive_id, inner.c.item_id, inner.c.source_etag, inner.c.source_sha256
                )
                .where(tuple_(inner.c.drive_id, inner.c.item_id).in_(list(batch)))
                .distinct()
            ):
                found.add((row.drive_id, row.item_id, row.source_etag, row.source_sha256))
        return found & set(wanted)

    def native_versions(
        self,
        principal_id: str,
        project_id: str,
        kind: EndpointKind,
        record_ids: Sequence[str],
    ) -> dict[str, str]:
        """Each record still current *in this project*, and its current version."""
        if not record_ids:
            return {}
        if kind is EndpointKind.COMMITMENT:
            repository = SqlCommitmentManagementRepository(self._connection)
            found: dict[str, str] = {}
            for record_id in sorted(set(record_ids)):
                commitment = repository.get(principal_id, record_id)
                if commitment is not None and commitment.project_id == project_id:
                    found[record_id] = str(commitment.version)
            return found
        source_kind = NATIVE_SOURCE_KINDS.get(kind)
        if source_kind is None:
            return {}
        wanted = sorted(set(record_ids))
        documents = SqlChunkRepository(self._connection).project_sources(
            principal_id, source_kind, project_id, limit=len(wanted), source_ids=wanted
        )
        return {document.source_id: document.source_version for document in documents}

    def known_party_ids(self, principal_id: str, project_id: str) -> set[str]:
        """The entity ids that are the project's known parties now."""
        return {party.entity_id for party in self.known_parties(principal_id, project_id)}

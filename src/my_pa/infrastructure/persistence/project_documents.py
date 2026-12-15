"""Persistence for the WP-PDI-1 admission catalog (revision 02b6d8252972).

One `Connection` (one transaction) per store. Every statement is partitioned
through `principal_scope`: reads through `principal_scoped` or
`partition_criterion`, joins through `matching_partition_criterion`, inserts
through `principal_bound_values`, updates and deletes through
`partition_criterion`. Every statement also names the project, so one project's
rows never answer for another's.

**Admission** (`insert_admission`) writes one validated generation and its rows
as `dependency_only`; nothing current moves. **Activation** (`activate`) is the
one place the catalog changes: under a transaction advisory lock for the
(Principal, project) and the head row's `FOR UPDATE`, it checks the expected
previous head, refuses an older generation, rechecks the producer pointer, flips
the head with a compare-and-swap, retires the predecessor, and then -- in the
same transaction -- moves item presence (INDEX), recomputes the active
ENRICHMENT's current join against the active INDEX, and rebuilds the current
projection. A caller that gets any outcome but `activated` rolls the whole
transaction back.

**eTag conflicts** are symmetric: storing an INDEX generation flags its file
row and every stored row of the same item carrying the same eTag with another
size. When that flags a row of the active INDEX, the item leaves current
evidence in the same transaction (presence `etag_conflict`, rejoin, rebuilt
projection), so the result never depends on which generation was stored first.
The current join (`_rejoin`, `coverage(current_join=True)`) uses the
projection's own live set (`current_live_files`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    ColumnElement,
    Select,
    Table,
    and_,
    bindparam,
    case,
    func,
    literal,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_documents.catalog import (
    ActivationOutcome,
    AdmissionRecord,
    AdmissionState,
    ContentObject,
    ContentStatus,
    CoverageCounts,
    Head,
    KindState,
    KnownObject,
    PassageEvidence,
    PointerRef,
    PointerState,
    Registration,
    ValidatedGeneration,
)
from my_pa.domain.project_documents.content import (
    COVERAGE_RANK,
    HISTORICAL,
    SOURCE_PASSAGE_AS_CAPTURED,
    DeltaRow,
    ObjectIdentity,
    ObjectState,
    ObjectStatus,
    ResolvedRow,
    apply_delta,
    state_digest,
    withholding,
)
from my_pa.domain.project_documents.contract import (
    CONTENT_CATEGORIES,
    ENRICHMENT_CATEGORIES,
    LIVE,
    EnrichmentRow,
    PublicationKind,
    classify_enrichment,
)
from my_pa.domain.project_documents.inventory import (
    STICKY_PRESENCE,
    Presence,
    is_etag_conflict,
    next_presence,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    METADATA,
    project_document_admissions,
    project_document_content_chain,
    project_document_content_checkpoint_states,
    project_document_content_checkpoints,
    project_document_content_current,
    project_document_content_deltas,
    project_document_content_objects,
    project_document_content_observations,
    project_document_content_passages,
    project_document_content_states,
    project_document_content_withheld,
    project_document_content_writer_items,
    project_document_content_writer_states,
    project_document_current,
    project_document_enrichment_rows,
    project_document_heads,
    project_document_items,
    project_document_kind_states,
    project_document_mirror_bindings,
    project_document_observations,
    project_document_registrations,
    projects,
)

__all__ = [
    "CHECKPOINT_INTERVAL",
    "CheckpointCorruptError",
    "SqlProjectDocumentStore",
    "guarded_current_passages",
    "guarded_current_versions",
]


def _retention_tables() -> list[Table]:
    """Every native PDI table partitioned by Principal and project (WP-PDI-7 retention)."""
    return [
        table
        for table in sorted(METADATA.tables.values(), key=lambda t: t.name)
        if table.name.startswith("project_document_")
        and "principal_id" in table.c
        and "project_id" in table.c
    ]


class CheckpointCorruptError(Exception):
    """A stored checkpoint's states do not match its recorded digest."""


registrations = project_document_registrations
kind_states = project_document_kind_states
admissions = project_document_admissions
heads = project_document_heads
observations = project_document_observations
items = project_document_items
enrichment = project_document_enrichment_rows
current = project_document_current
content_objects = project_document_content_objects
passages = project_document_content_passages
content_observations = project_document_content_observations
deltas = project_document_content_deltas
chain = project_document_content_chain
states = project_document_content_states
checkpoints = project_document_content_checkpoints
checkpoint_states = project_document_content_checkpoint_states
content_current = project_document_content_current
content_withheld = project_document_content_withheld
content_writer_items = project_document_content_writer_items
mirror_bindings = project_document_mirror_bindings

#: Rows per insert statement.
_BATCH: Final = 1000
#: A native replay checkpoint is written every this many chain positions.
CHECKPOINT_INTERVAL: Final = 50
#: Every this-many-th automatic checkpoint is verified against a full replay before
#: it is written (an operator `checkpoint` always is): verification costs a whole
#: chain replay, so it is amortised over 200 positions by default.
CHECKPOINT_VERIFY_EVERY: Final = 4
#: Withholding states an operator may set on one item (sticky presence).
WITHHOLD_PRESENCE: Final = frozenset({p.value for p in STICKY_PRESENCE})


def _project_lock_key(principal_id: str, project_id: str) -> int:
    return advisory_lock_key(f"my-pa-pdi:{principal_id}:{project_id}".encode())


def _kind_state(row: Row[Any]) -> KindState:
    return KindState(
        kind=PublicationKind(row.kind),
        enabled=row.enabled,
        pointer_state=PointerState(row.pointer_state),
        pointer_version=row.pointer_version,
        pointer_size=row.pointer_size,
        pointer_publication_id=row.pointer_publication_id,
        observed_at=row.observed_at,
        pending_reason=row.pending_reason,
        attempts=row.attempts,
        last_attempt_at=row.last_attempt_at,
        last_success_at=row.last_success_at,
        last_failure_at=row.last_failure_at,
        failure_code=row.failure_code,
        failure_publication_id=row.failure_publication_id,
        failure_pointer_version=row.failure_pointer_version,
        next_attempt_at=row.next_attempt_at,
    )


def _admission(row: Row[Any]) -> AdmissionRecord:
    return AdmissionRecord(
        admission_id=row.admission_id,
        kind=PublicationKind(row.kind),
        publication_id=row.publication_id,
        state=AdmissionState(row.state),
        envelope_sha256=row.envelope_sha256,
        source_observed_utc=row.source_observed_utc,
        dependency_publication_id=row.dependency_publication_id,
        dependency_admission_id=row.dependency_admission_id,
        pointer_version=row.pointer_version,
        admitted_at=row.admitted_at,
        activated_at=row.activated_at,
        counts=row.counts,
        libraries=row.libraries,
        source_manifest_sha256=row.source_manifest_sha256,
        committed_utc=row.committed_utc,
    )


def _passage_evidence(row: Row[Any]) -> PassageEvidence:
    return PassageEvidence(
        drive_id=row.drive_id,
        item_id=row.item_id,
        library_side=row.library_side,
        source_etag=row.source_etag,
        source_sha256=row.source_sha256,
        version_key=row.version_key,
        extraction_profile=row.extraction_profile,
        extractor_version=row.extractor_version,
        object_coverage=row.coverage,
        ordinal=row.ordinal,
        locator=row.locator,
        text=row.text,
        extraction_method=row.extraction_method,
        passage_coverage=row.passage_coverage,
        labels=(SOURCE_PASSAGE_AS_CAPTURED,),
        selected_variant=row.selected,
        content_publication_id=row.content_publication_id,
        index_publication_id=row.index_head,
    )


def _historical_evidence(row: Row[Any]) -> PassageEvidence:
    return PassageEvidence(
        drive_id=row.drive_id,
        item_id=row.item_id,
        library_side=row.library_side,
        source_etag=row.source_etag,
        source_sha256=row.source_sha256,
        version_key=row.version_key,
        extraction_profile=row.extraction_profile,
        extractor_version=row.extractor_version,
        object_coverage=row.coverage,
        ordinal=row.ordinal,
        locator=row.locator,
        text=row.text,
        extraction_method=row.extraction_method,
        passage_coverage=row.passage_coverage,
        labels=(SOURCE_PASSAGE_AS_CAPTURED, HISTORICAL),
        selected_variant=False,
        content_publication_id=row.content_publication_id,
        index_publication_id=None,
    )


def _batches[T](rows: Sequence[T]) -> Iterable[Sequence[T]]:
    for start in range(0, len(rows), _BATCH):
        yield rows[start : start + _BATCH]


class SqlProjectDocumentStore:
    """The catalog tables over one connection, partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- scope helpers --------------------------------------------------------

    @staticmethod
    def _mine(table: Table, principal_id: str, project_id: str) -> ColumnElement[bool]:
        return and_(
            partition_criterion(table, capture_context(principal_id)),
            table.c.project_id == project_id,
        )

    # --- registration ---------------------------------------------------------

    def owns_project(self, principal_id: str, project_id: str) -> bool:
        """Whether the Principal owns this native project (a miss is `not_found`)."""
        found = self._connection.execute(
            principal_scoped(
                select(projects.c.project_id), projects, capture_context(principal_id)
            ).where(projects.c.project_id == project_id)
        ).first()
        return found is not None

    def registration(self, principal_id: str, project_id: str) -> Registration | None:
        row = self._connection.execute(
            select(registrations).where(self._mine(registrations, principal_id, project_id))
        ).first()
        if row is None:
            return None
        return Registration(
            project_id=row.project_id,
            project_number=row.project_number,
            folder_code=row.folder_code,
            workspace_id=row.workspace_id,
            project_root=row.project_root,
            registry_revision=row.registry_revision,
            registry_sha256=row.registry_sha256,
            registry_version=row.registry_version,
        )

    def registrations(self, principal_id: str) -> list[Registration]:
        rows = self._connection.execute(
            principal_scoped(
                select(registrations.c.project_id), registrations, capture_context(principal_id)
            ).order_by(registrations.c.project_id)
        ).all()
        found = [self.registration(principal_id, row.project_id) for row in rows]
        return [registration for registration in found if registration is not None]

    def register(
        self,
        principal_id: str,
        registration: Registration,
        kinds: Sequence[PublicationKind],
        now: datetime,
    ) -> None:
        """Insert or refresh a registration; each kind gets a disabled state and an empty head."""
        context = capture_context(principal_id)
        values: dict[str, object] = {
            "project_id": registration.project_id,
            "project_number": registration.project_number,
            "folder_code": registration.folder_code,
            "workspace_id": registration.workspace_id,
            "project_root": registration.project_root,
            "registry_path": registration.registry_path,
            "registry_revision": registration.registry_revision,
            "registry_sha256": registration.registry_sha256,
            "registry_version": registration.registry_version,
            "registered_at": now,
            "updated_at": now,
        }
        statement = pg_insert(registrations).values(
            principal_bound_values(values, registrations, context)
        )
        self._connection.execute(
            statement.on_conflict_do_update(
                constraint="project_document_registrations_pkey",
                set_={
                    key: statement.excluded[key]
                    for key in values
                    if key not in ("project_id", "registered_at")
                },
            )
        )
        for kind in kinds:
            self._ensure_kind(principal_id, registration.project_id, kind, now)

    def set_enabled(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        enabled: bool,
        now: datetime,
    ) -> bool:
        """Switch one kind; a kind added after registration (CONTENT) gets its rows first.

        Switching CONTENT rebuilds the current content projection in the same
        transaction: disabled serves nothing, re-enabled serves it again.
        """
        if self.registration(principal_id, project_id) is None:
            return False
        if kind is PublicationKind.CONTENT:
            self._lock(principal_id, project_id)
        self._ensure_kind(principal_id, project_id, kind, now)
        result = self._connection.execute(
            update(kind_states)
            .where(
                self._mine(kind_states, principal_id, project_id), kind_states.c.kind == kind.value
            )
            .values(enabled=enabled, updated_at=now)
        )
        if kind is PublicationKind.CONTENT:
            self._rebuild_content_current(principal_id, project_id)
        return result.rowcount == 1

    def _ensure_kind(
        self, principal_id: str, project_id: str, kind: PublicationKind, now: datetime
    ) -> None:
        context = capture_context(principal_id)
        self._connection.execute(
            pg_insert(kind_states)
            .values(
                principal_bound_values(
                    {
                        "project_id": project_id,
                        "kind": kind.value,
                        "enabled": False,
                        "pointer_state": PointerState.UNOBSERVED.value,
                        "attempts": 0,
                        "updated_at": now,
                    },
                    kind_states,
                    context,
                )
            )
            .on_conflict_do_nothing(constraint="project_document_kind_states_pkey")
        )
        self._connection.execute(
            pg_insert(heads)
            .values(
                principal_bound_values(
                    {"project_id": project_id, "kind": kind.value}, heads, context
                )
            )
            .on_conflict_do_nothing(constraint="project_document_heads_pkey")
        )

    def clear_retry(
        self, principal_id: str, project_id: str, kind: PublicationKind, now: datetime
    ) -> bool:
        """Operator retry: the next poll attempts at once (the failure stays recorded)."""
        result = self._connection.execute(
            update(kind_states)
            .where(
                self._mine(kind_states, principal_id, project_id), kind_states.c.kind == kind.value
            )
            .values(next_attempt_at=None, updated_at=now)
        )
        return result.rowcount == 1

    def kind_states(self, principal_id: str, project_id: str) -> dict[PublicationKind, KindState]:
        rows = self._connection.execute(
            select(kind_states)
            .where(self._mine(kind_states, principal_id, project_id))
            .order_by(kind_states.c.kind)
        ).all()
        return {PublicationKind(row.kind): _kind_state(row) for row in rows}

    # --- poll state -----------------------------------------------------------

    def record_observation(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        *,
        state: PointerState,
        now: datetime,
        version: str | None = None,
        size: int | None = None,
        sha256: str | None = None,
        publication_id: str | None = None,
        pending_reason: str | None = None,
    ) -> None:
        self._connection.execute(
            update(kind_states)
            .where(
                self._mine(kind_states, principal_id, project_id), kind_states.c.kind == kind.value
            )
            .values(
                pointer_state=state.value,
                pointer_version=version,
                pointer_size=size,
                pointer_sha256=sha256,
                pointer_publication_id=publication_id,
                observed_at=now,
                pending_reason=pending_reason,
                updated_at=now,
            )
        )

    def record_success(
        self, principal_id: str, project_id: str, kind: PublicationKind, now: datetime
    ) -> None:
        self._connection.execute(
            update(kind_states)
            .where(
                self._mine(kind_states, principal_id, project_id), kind_states.c.kind == kind.value
            )
            .values(
                attempts=0,
                last_attempt_at=now,
                last_success_at=now,
                failure_code=None,
                failure_publication_id=None,
                failure_pointer_version=None,
                next_attempt_at=None,
                updated_at=now,
            )
        )

    def record_failure(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        *,
        code: str,
        publication_id: str | None,
        pointer_version: str | None,
        now: datetime,
        next_attempt_at: datetime,
    ) -> None:
        self._connection.execute(
            update(kind_states)
            .where(
                self._mine(kind_states, principal_id, project_id), kind_states.c.kind == kind.value
            )
            .values(
                attempts=kind_states.c.attempts + 1,
                last_attempt_at=now,
                last_failure_at=now,
                failure_code=code,
                failure_publication_id=publication_id,
                failure_pointer_version=pointer_version,
                next_attempt_at=next_attempt_at,
                updated_at=now,
            )
        )

    # --- admissions -----------------------------------------------------------

    def head(self, principal_id: str, project_id: str, kind: PublicationKind) -> Head | None:
        row = self._connection.execute(
            select(heads).where(
                self._mine(heads, principal_id, project_id), heads.c.kind == kind.value
            )
        ).first()
        if row is None:
            return None
        return Head(row.active_admission_id, row.active_publication_id, row.activated_at)

    def admission(
        self, principal_id: str, project_id: str, kind: PublicationKind, publication_id: str
    ) -> AdmissionRecord | None:
        row = self._connection.execute(
            select(admissions).where(
                self._mine(admissions, principal_id, project_id),
                admissions.c.kind == kind.value,
                admissions.c.publication_id == publication_id,
            )
        ).first()
        return None if row is None else _admission(row)

    def admission_by_id(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> AdmissionRecord | None:
        row = self._connection.execute(
            select(admissions).where(
                self._mine(admissions, principal_id, project_id),
                admissions.c.admission_id == admission_id,
            )
        ).first()
        return None if row is None else _admission(row)

    def live_files(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> dict[str, dict[str, str]]:
        """`drive_id -> item_id -> eTag` of an INDEX admission's live files (the join set)."""
        rows = self._connection.execute(
            select(
                observations.c.drive_id, observations.c.item_id, observations.c.source_etag
            ).where(
                self._mine(observations, principal_id, project_id),
                observations.c.admission_id == admission_id,
                observations.c.item_kind == "file",
                observations.c.match_status == LIVE,
            )
        ).all()
        files: dict[str, dict[str, str]] = {}
        for row in rows:
            files.setdefault(row.drive_id, {})[row.item_id] = row.source_etag
        return files

    def current_live_files(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> dict[str, dict[str, str]]:
        """The live files of an INDEX admission that are current evidence.

        The projection's own predicates: no eTag conflict, and the item's
        presence `current` as last seen in this admission (so a conflicting,
        out-of-scope or access-revoked file never counts toward the current join).
        """
        o, i = observations, items
        rows = self._connection.execute(
            select(o.c.drive_id, o.c.item_id, o.c.source_etag)
            .select_from(
                o.join(
                    i,
                    and_(
                        matching_partition_criterion(o, i),
                        i.c.project_id == o.c.project_id,
                        i.c.drive_id == o.c.drive_id,
                        i.c.item_id == o.c.item_id,
                    ),
                )
            )
            .where(
                self._mine(o, principal_id, project_id),
                o.c.admission_id == admission_id,
                o.c.item_kind == "file",
                o.c.match_status == LIVE,
                o.c.etag_conflict.is_(False),
                i.c.presence == Presence.CURRENT.value,
                i.c.last_seen_admission_id == o.c.admission_id,
            )
        ).all()
        files: dict[str, dict[str, str]] = {}
        for row in rows:
            files.setdefault(row.drive_id, {})[row.item_id] = row.source_etag
        return files

    def insert_admission(
        self,
        principal_id: str,
        project_id: str,
        generation: ValidatedGeneration,
        *,
        dependency_admission_id: str | None,
        now: datetime,
    ) -> str:
        """Store one validated generation as `dependency_only`, with its rows. Returns its id.

        Under the project's advisory lock: storing an INDEX can flag an eTag
        conflict on an already-active observation (both sides are flagged,
        whatever the insert order), and the derived current state then follows.
        """
        self._lock(principal_id, project_id)
        context = capture_context(principal_id)
        envelope = generation.envelope
        admission_id = issue_identifier(IdKind.PROJECT_DOCUMENT_ADMISSION)
        totals = generation.totals
        self._connection.execute(
            admissions.insert().values(
                principal_bound_values(
                    {
                        "admission_id": admission_id,
                        "project_id": project_id,
                        "kind": generation.kind.value,
                        "publication_id": envelope.publication_id,
                        "state": AdmissionState.DEPENDENCY_ONLY.value,
                        "envelope_path": generation.envelope_path,
                        "envelope_sha256": generation.envelope_sha256,
                        "envelope_bytes": generation.envelope_bytes,
                        "registry_revision": envelope.registry_revision,
                        "registry_sha256": envelope.registry_sha256,
                        "dependency_publication_id": next(
                            (d for d in envelope.dependencies if d.startswith("idx_")), None
                        ),
                        "dependency_admission_id": dependency_admission_id,
                        "source_state": envelope.source_state,
                        "source_manifest_sha256": envelope.source_manifest_sha256,
                        "source_last_sync_et": envelope.source_last_sync_et,
                        "coverage_state": envelope.coverage_state,
                        "source_observed_utc": envelope.source_observed_utc,
                        "created_utc": envelope.created_utc,
                        "producer": dict(envelope.producer),
                        "libraries": dict(envelope.libraries),
                        "artifacts": [
                            {
                                "name": a.name,
                                "path": a.path,
                                "bytes": a.bytes,
                                "sha256": a.sha256,
                                "rows": a.rows,
                            }
                            for a in envelope.artifacts
                        ],
                        "warnings": list(envelope.warnings),
                        "counts": dict(generation.counts),
                        "item_count": totals.get("items", 0),
                        "file_count": totals.get("files", 0),
                        "folder_count": totals.get("folders", 0),
                        "row_count": totals.get("rows", 0),
                        "admitted_at": now,
                    },
                    admissions,
                    context,
                )
            )
        )
        if generation.kind is PublicationKind.INDEX:
            self._insert_observations(principal_id, project_id, admission_id, generation, now)
        elif generation.kind is PublicationKind.CONTENT:
            # Objects and delta rows follow, streamed (`insert_content_object`,
            # `insert_content_deltas`), in the caller's same transaction.
            if dependency_admission_id is None:
                raise ValueError("a CONTENT generation names its capture INDEX admission")
        else:
            self._insert_enrichment(principal_id, project_id, admission_id, generation)
        return admission_id

    def _insert_observations(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        generation: ValidatedGeneration,
        now: datetime,
    ) -> None:
        """Insert one INDEX generation's rows and flag eTag conflicts on both sides.

        A file whose nonblank eTag was stored before with another size conflicts,
        and so does that earlier row: the result never depends on which of two
        generations was stored first (PLAT-05).
        """
        context = capture_context(principal_id)
        earlier: dict[tuple[str, str], list[tuple[str, str, str, bool]]] = {}
        for stored in self._connection.execute(
            select(
                observations.c.admission_id,
                observations.c.drive_id,
                observations.c.item_id,
                observations.c.source_etag,
                observations.c.size_bytes,
                observations.c.etag_conflict,
            ).where(
                self._mine(observations, principal_id, project_id),
                observations.c.item_kind == "file",
            )
        ):
            earlier.setdefault((stored.drive_id, stored.item_id), []).append(
                (stored.admission_id, stored.source_etag, stored.size_bytes, stored.etag_conflict)
            )
        reflag: set[tuple[str, str, str]] = set()
        values: list[dict[str, object]] = []
        for row in generation.index_rows:
            seen = earlier.get((row.drive_id, row.item_id), ())
            conflict = is_etag_conflict(
                row.item_kind,
                row.source_etag,
                row.size_bytes,
                [(etag, size) for _, etag, size, _ in seen],
            )
            if conflict:
                reflag.update(
                    (other, row.drive_id, row.item_id)
                    for other, etag, size, flagged in seen
                    if not flagged and etag == row.source_etag and size != row.size_bytes
                )
            values.append(
                principal_bound_values(
                    {
                        "project_id": project_id,
                        "admission_id": admission_id,
                        "drive_id": row.drive_id,
                        "item_id": row.item_id,
                        "library_side": row.side,
                        "row_no": row.row_no,
                        "item_kind": row.item_kind,
                        "match_status": row.match_status,
                        "tree_path": row.tree_path,
                        "sharepoint_path": row.sharepoint_path,
                        "item_name": row.item_name,
                        "web_url": row.web_url,
                        "source_etag": row.source_etag,
                        "last_modified_utc": row.last_modified_utc,
                        "last_modified_by": row.last_modified_by,
                        "size_bytes": row.size_bytes,
                        "first_seen_utc": row.first_seen_utc,
                        "last_changed_utc": row.last_changed_utc,
                        "last_change_type": row.last_change_type,
                        "etag_conflict": conflict,
                    },
                    observations,
                    context,
                )
            )
        for batch in _batches(values):
            self._connection.execute(observations.insert(), list(batch))
        if not reflag:
            return
        statement = (
            update(observations)
            .where(
                self._mine(observations, principal_id, project_id),
                observations.c.admission_id == bindparam("b_admission"),
                observations.c.drive_id == bindparam("b_drive_id"),
                observations.c.item_id == bindparam("b_item_id"),
            )
            .values(etag_conflict=True)
        )
        flags = [
            {"b_admission": other, "b_drive_id": drive, "b_item_id": item}
            for other, drive, item in sorted(reflag)
        ]
        for chunk in _batches(flags):
            self._connection.execute(statement, list(chunk))
        active = self._active(principal_id, project_id, PublicationKind.INDEX)
        keys = {(drive, item) for other, drive, item in reflag if other == active}
        if active is not None and keys:
            self._quarantine(principal_id, project_id, active, keys, now)

    def _quarantine(
        self,
        principal_id: str,
        project_id: str,
        active: str,
        keys: set[tuple[str, str]],
        now: datetime,
    ) -> None:
        """Active items just found in conflict leave current evidence at once."""
        statement = (
            update(items)
            .where(
                self._mine(items, principal_id, project_id),
                items.c.drive_id == bindparam("b_drive_id"),
                items.c.item_id == bindparam("b_item_id"),
                items.c.last_seen_admission_id == active,
                items.c.presence.not_in(
                    [p.value for p in (*STICKY_PRESENCE, Presence.ETAG_CONFLICT)]
                ),
            )
            .values(presence=Presence.ETAG_CONFLICT.value, presence_changed_at=now, updated_at=now)
        )
        bound = [{"b_drive_id": drive, "b_item_id": item} for drive, item in sorted(keys)]
        for chunk in _batches(bound):
            self._connection.execute(statement, list(chunk))
        self._rejoin(principal_id, project_id)
        self._rebuild_current(principal_id, project_id)
        self._rebuild_content_current(principal_id, project_id, keys)

    def _insert_enrichment(
        self, principal_id: str, project_id: str, admission_id: str, generation: ValidatedGeneration
    ) -> None:
        context = capture_context(principal_id)
        values = [
            principal_bound_values(
                {
                    "project_id": project_id,
                    "admission_id": admission_id,
                    "drive_id": row.drive_id,
                    "item_id": row.item_id,
                    "library_side": row.side,
                    "row_no": row.row_no,
                    "source_etag": row.source_etag,
                    "doc_type": row.doc_type,
                    "csi_division": row.csi_division,
                    "vendor": row.vendor,
                    "keywords": row.keywords,
                    "summary": row.summary,
                    "confidence": row.confidence,
                    "classification_method": row.classification_method,
                    "enrichment_status": row.enrichment_status,
                    "enriched_utc": row.enriched_utc,
                    "enrichment_version": row.enrichment_version,
                    "dependency_join": join.value,
                },
                enrichment,
                context,
            )
            for row, join in zip(
                generation.enrichment_rows, generation.dependency_joins, strict=True
            )
        ]
        for batch in _batches(values):
            self._connection.execute(enrichment.insert(), list(batch))

    # --- activation -----------------------------------------------------------

    def activate(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        admission_id: str,
        *,
        expected_previous: str | None,
        pointer: PointerRef,
        recheck: Callable[[], bool],
        now: datetime,
        chain: Sequence[str] = (),
        partial: bool = False,
    ) -> ActivationOutcome:
        """Promote one admission to the head of its kind (module docstring).

        For CONTENT, `chain` is every newly stored generation from the head's
        successor to `admission_id`, oldest first; each delta is applied in order.
        `partial`: `admission_id` is not the pointer's generation but the last of
        the oldest prefix admitted this pass (`_activate_content`).
        """
        self._lock(principal_id, project_id)
        head = self._connection.execute(
            select(heads)
            .where(self._mine(heads, principal_id, project_id), heads.c.kind == kind.value)
            .with_for_update()
        ).first()
        if head is None or head.active_publication_id != expected_previous:
            return ActivationOutcome.HEAD_CONFLICT
        candidate = self.admission_by_id(principal_id, project_id, admission_id)
        if candidate is None or candidate.kind is not kind:
            return ActivationOutcome.HEAD_CONFLICT
        if head.active_admission_id == admission_id:
            return ActivationOutcome.ALREADY_ACTIVE
        previous = (
            None
            if head.active_admission_id is None
            else self.admission_by_id(principal_id, project_id, head.active_admission_id)
        )
        if kind is PublicationKind.CONTENT:
            return self._activate_content(
                principal_id,
                project_id,
                head.active_admission_id,
                expected_previous,
                tuple(chain) or (admission_id,),
                admission_id,
                pointer=pointer,
                recheck=recheck,
                now=now,
                partial=partial,
            )
        if previous is not None and candidate.source_observed_utc < previous.source_observed_utc:
            return ActivationOutcome.OLDER_THAN_ACTIVE
        if not recheck():
            return ActivationOutcome.POINTER_MOVED
        flipped = self._connection.execute(
            update(heads)
            .where(
                self._mine(heads, principal_id, project_id),
                heads.c.kind == kind.value,
                heads.c.active_publication_id.is_not_distinct_from(expected_previous),
            )
            .values(
                active_admission_id=admission_id,
                active_publication_id=candidate.publication_id,
                previous_admission_id=head.active_admission_id,
                activated_at=now,
            )
        )
        if flipped.rowcount != 1:
            return ActivationOutcome.HEAD_CONFLICT
        if previous is not None:
            self._connection.execute(
                update(admissions)
                .where(
                    self._mine(admissions, principal_id, project_id),
                    admissions.c.admission_id == previous.admission_id,
                )
                .values(state=AdmissionState.HISTORICAL.value, retired_at=now)
            )
        self._connection.execute(
            update(admissions)
            .where(
                self._mine(admissions, principal_id, project_id),
                admissions.c.admission_id == admission_id,
            )
            .values(
                state=AdmissionState.ACTIVE.value,
                activated_at=now,
                retired_at=None,
                pointer_path=pointer.path,
                pointer_version=pointer.version,
                pointer_sha256=pointer.sha256,
                committed_utc=pointer.committed_utc,
                previous_publication_id=pointer.previous_publication_id,
                predecessor_admission_id=head.active_admission_id,
            )
        )
        if kind is PublicationKind.INDEX:
            self._move_presence(principal_id, project_id, admission_id, now)
        elif previous is not None:
            self._connection.execute(
                update(enrichment)
                .where(
                    self._mine(enrichment, principal_id, project_id),
                    enrichment.c.admission_id == previous.admission_id,
                )
                .values(current_join=None, current_join_index_admission_id=None)
            )
        self._rejoin(principal_id, project_id)
        self._rebuild_current(principal_id, project_id)
        if kind is PublicationKind.INDEX:
            # Stale passage eligibility leaves current in this same transaction.
            self._rebuild_content_current(principal_id, project_id)
        return ActivationOutcome.ACTIVATED

    def _lock(self, principal_id: str, project_id: str) -> None:
        """The (Principal, project) transaction advisory lock every catalog change takes."""
        self._connection.execute(
            select(func.pg_advisory_xact_lock(_project_lock_key(principal_id, project_id)))
        )

    def _active(self, principal_id: str, project_id: str, kind: PublicationKind) -> str | None:
        head = self.head(principal_id, project_id, kind)
        return None if head is None else head.active_admission_id

    def _move_presence(
        self, principal_id: str, project_id: str, admission_id: str, now: datetime
    ) -> None:
        """Item presence after an INDEX activation: observed, conflicting, or not observed."""
        context = capture_context(principal_id)
        known = {
            (row.drive_id, row.item_id): row
            for row in self._connection.execute(
                select(items).where(self._mine(items, principal_id, project_id))
            )
        }
        observed = {
            (row.drive_id, row.item_id): row
            for row in self._connection.execute(
                select(
                    observations.c.drive_id,
                    observations.c.item_id,
                    observations.c.library_side,
                    observations.c.item_kind,
                    observations.c.match_status,
                    observations.c.etag_conflict,
                ).where(
                    self._mine(observations, principal_id, project_id),
                    observations.c.admission_id == admission_id,
                )
            )
        }
        values: list[dict[str, object]] = []
        for key in sorted(known.keys() | observed.keys()):
            old = known.get(key)
            seen = observed.get(key)
            previous = None if old is None else Presence(old.presence)
            presence = next_presence(
                previous,
                observed=seen is not None,
                live=seen is not None and seen.match_status == LIVE,
                conflict=seen is not None and seen.etag_conflict,
            )
            if presence is None:
                continue
            source = seen if seen is not None else old
            if source is None:
                continue
            if old is not None and seen is None and presence is previous:
                continue
            values.append(
                principal_bound_values(
                    {
                        "project_id": project_id,
                        "drive_id": key[0],
                        "item_id": key[1],
                        "library_side": source.library_side,
                        "item_kind": source.item_kind,
                        "presence": presence.value,
                        "first_seen_admission_id": (
                            admission_id if old is None else old.first_seen_admission_id
                        ),
                        "last_seen_admission_id": (
                            admission_id if seen is not None else old.last_seen_admission_id  # type: ignore[union-attr]
                        ),
                        "presence_changed_at": (
                            now
                            if old is None or presence is not previous
                            else old.presence_changed_at
                        ),
                        "updated_at": now,
                    },
                    items,
                    context,
                )
            )
        for batch in _batches(values):
            statement = pg_insert(items).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_update(
                    constraint="project_document_items_pkey",
                    set_={
                        "library_side": statement.excluded.library_side,
                        "item_kind": statement.excluded.item_kind,
                        "presence": statement.excluded.presence,
                        "last_seen_admission_id": statement.excluded.last_seen_admission_id,
                        "presence_changed_at": statement.excluded.presence_changed_at,
                        "updated_at": statement.excluded.updated_at,
                    },
                )
            )

    def _rejoin(self, principal_id: str, project_id: str) -> None:
        """Recompute the active ENRICHMENT's current join against the active INDEX."""
        enrichment_id = self._active(principal_id, project_id, PublicationKind.ENRICHMENT)
        if enrichment_id is None:
            return
        index_id = self._active(principal_id, project_id, PublicationKind.INDEX)
        live = (
            {} if index_id is None else self.current_live_files(principal_id, project_id, index_id)
        )
        rows = self._connection.execute(
            select(enrichment).where(
                self._mine(enrichment, principal_id, project_id),
                enrichment.c.admission_id == enrichment_id,
            )
        ).all()
        updates: list[dict[str, object]] = []
        for row in rows:
            join = None
            if index_id is not None:
                join = classify_enrichment(_enrichment_row(row), live.get(row.drive_id, {})).value
            updates.append(
                {
                    "b_drive_id": row.drive_id,
                    "b_item_id": row.item_id,
                    "b_join": join,
                    "b_index": None if join is None else index_id,
                }
            )
        if not updates:
            return
        statement = (
            update(enrichment)
            .where(
                self._mine(enrichment, principal_id, project_id),
                enrichment.c.admission_id == enrichment_id,
                enrichment.c.drive_id == bindparam("b_drive_id"),
                enrichment.c.item_id == bindparam("b_item_id"),
            )
            .values(
                current_join=bindparam("b_join"),
                current_join_index_admission_id=bindparam("b_index"),
            )
        )
        for batch in _batches(updates):
            self._connection.execute(statement, list(batch))

    def _rebuild_current(self, principal_id: str, project_id: str) -> None:
        """Replace the project's current projection from the active heads."""
        self._connection.execute(
            current.delete().where(self._mine(current, principal_id, project_id))
        )
        index_id = self._active(principal_id, project_id, PublicationKind.INDEX)
        if index_id is None:
            return
        index_head = self.head(principal_id, project_id, PublicationKind.INDEX)
        enrichment_head = self.head(principal_id, project_id, PublicationKind.ENRICHMENT)
        if index_head is None:
            return
        enrichment_id = None if enrichment_head is None else enrichment_head.active_admission_id
        enrichment_publication = (
            None if enrichment_head is None else enrichment_head.active_publication_id
        )
        o, i, e = observations, items, enrichment
        # Each observation finds its item row and its enrichment row by the full
        # primary key, through a LATERAL subquery with LIMIT 1. A LATERAL with a
        # LIMIT is never pulled up into a plain join, so the planner cannot pick
        # a nested loop that scans the project's items for every observation
        # with `(drive_id, item_id)` left as a join filter: freshly written
        # rows have no statistics (estimate 1 row), and that plan is quadratic
        # in the item count (12,000 items: 72M rows discarded, 14-24 s). Each
        # key is unique, so LIMIT 1 changes no result.
        item = (
            select(i.c.item_id)
            .where(
                matching_partition_criterion(o, i),
                i.c.project_id == o.c.project_id,
                i.c.drive_id == o.c.drive_id,
                i.c.item_id == o.c.item_id,
                i.c.presence == Presence.CURRENT.value,
                i.c.last_seen_admission_id == o.c.admission_id,
            )
            .limit(1)
            .lateral("current_item")
        )
        row = (
            select(
                e.c.admission_id,
                e.c.current_join,
                e.c.doc_type,
                e.c.csi_division,
                e.c.vendor,
                e.c.keywords,
                e.c.summary,
                e.c.confidence,
                e.c.classification_method,
                e.c.enrichment_status,
                e.c.enriched_utc,
                e.c.enrichment_version,
            )
            .where(
                matching_partition_criterion(o, e),
                e.c.project_id == o.c.project_id,
                e.c.admission_id == literal(enrichment_id),
                e.c.drive_id == o.c.drive_id,
                e.c.item_id == o.c.item_id,
                e.c.current_join.in_([c.value for c in CONTENT_CATEGORIES]),
                e.c.current_join_index_admission_id == o.c.admission_id,
            )
            .limit(1)
            .lateral("current_enrichment")
        )
        eligible = row.c.admission_id.is_not(None)
        source = (
            select(
                o.c.principal_id,
                o.c.project_id,
                o.c.drive_id,
                o.c.item_id,
                o.c.library_side,
                o.c.item_name,
                o.c.tree_path,
                o.c.sharepoint_path,
                o.c.web_url,
                o.c.source_etag,
                o.c.size_bytes,
                o.c.last_modified_utc,
                o.c.admission_id,
                literal(index_head.active_publication_id),
                row.c.admission_id,
                case((eligible, literal(enrichment_publication)), else_=None),
                row.c.current_join,
                row.c.doc_type,
                row.c.csi_division,
                row.c.vendor,
                row.c.keywords,
                row.c.summary,
                row.c.confidence,
                row.c.classification_method,
                row.c.enrichment_status,
                row.c.enriched_utc,
                row.c.enrichment_version,
            )
            .select_from(o.join(item, true()).outerjoin(row, true()))
            .where(
                self._mine(o, principal_id, project_id),
                o.c.admission_id == index_id,
                o.c.item_kind == "file",
                o.c.match_status == LIVE,
                o.c.etag_conflict.is_(False),
            )
        )
        columns = [
            "principal_id",
            "project_id",
            "drive_id",
            "item_id",
            "library_side",
            "item_name",
            "tree_path",
            "sharepoint_path",
            "web_url",
            "source_etag",
            "size_bytes",
            "last_modified_utc",
            "index_admission_id",
            "index_publication_id",
            "enrichment_admission_id",
            "enrichment_publication_id",
            "enrichment_join",
            "doc_type",
            "csi_division",
            "vendor",
            "keywords",
            "summary",
            "confidence",
            "classification_method",
            "enrichment_status",
            "enriched_utc",
            "enrichment_version",
        ]
        self._connection.execute(current.insert().from_select(columns, source))

    # --- CONTENT (WP-PDI-2) ---------------------------------------------------

    def insert_content_object(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        capture_index_admission_id: str,
        found: ContentObject,
        now: datetime,
    ) -> None:
        """Store one validated object, its passages and claims (idempotent by version key).

        Called once per object as it is read, so a generation is never held in
        memory whole; the caller's transaction makes the generation atomic.
        """
        context = capture_context(principal_id)
        object_values: list[dict[str, object]] = []
        passage_values: list[dict[str, object]] = []
        claim_values: list[dict[str, object]] = []
        meta = found.metadata
        passages_ref = meta.artifact("passages.jsonl.gz")
        classification_ref = meta.artifact("classification.json")
        if passages_ref is None:
            raise ValueError("an object has passages")
        labelled = found.classification
        object_values.append(
            principal_bound_values(
                {
                    "project_id": project_id,
                    "version_key": meta.version_key,
                    "admission_id": admission_id,
                    "capture_index_admission_id": capture_index_admission_id,
                    "library_side": meta.library,
                    "drive_id": meta.drive_id,
                    "item_id": meta.item_id,
                    "source_etag": meta.source_etag,
                    "source_sha256": meta.source_sha256,
                    "metadata_path": found.metadata_path,
                    "metadata_sha256": found.metadata_sha256,
                    "metadata_bytes": found.metadata_bytes,
                    "payload_sha256": meta.payload_sha256,
                    "passages_sha256": passages_ref.sha256,
                    "passages_bytes": passages_ref.bytes,
                    "passage_count": len(found.passages),
                    "classification_sha256": (
                        None if classification_ref is None else classification_ref.sha256
                    ),
                    "classification_bytes": (
                        None if classification_ref is None else classification_ref.bytes
                    ),
                    "classification_method": None if labelled is None else labelled.method,
                    "classification_confidence": (
                        None if labelled is None else labelled.confidence
                    ),
                    "classification_summary": None if labelled is None else labelled.summary,
                    "extraction_profile": meta.extraction_profile,
                    "extractor_version": meta.extractor_version,
                    "modalities": list(found.modalities),
                    "coverage": meta.coverage,
                    "inspected_units": meta.inspected_units,
                    "total_units": meta.total_units,
                    "gaps": list(meta.gaps),
                    "source_verified_utc": meta.source_verified_utc,
                    "source_web_url": meta.source_web_url,
                    "model_version": meta.model_version,
                    "prompt_version": meta.prompt_version,
                    "admitted_at": now,
                },
                content_objects,
                context,
            )
        )
        passage_values.extend(
            principal_bound_values(
                {
                    "project_id": project_id,
                    "version_key": meta.version_key,
                    "ordinal": passage.ordinal,
                    "locator": passage.locator,
                    "text": passage.text,
                    "extraction_method": passage.extraction_method,
                    "coverage": passage.coverage,
                },
                passages,
                context,
            )
            for passage in found.passages
        )
        if labelled is not None and found.classification_sha256 is not None:
            claim_values.extend(
                principal_bound_values(
                    {
                        "project_id": project_id,
                        "version_key": meta.version_key,
                        "row_no": number,
                        "kind": row.kind,
                        "field": row.field,
                        "value": row.value,
                        "status": row.status,
                        "evidence_label": row.label,
                        "locator": row.locator,
                        "quote": row.quote,
                        "passage_ordinal": row.passage_ordinal,
                        "quote_in_passage": row.quote_in_passage,
                        "classification_sha256": found.classification_sha256,
                    },
                    content_observations,
                    context,
                )
                for number, row in enumerate(labelled.rows, start=1)
            )
        for batch in _batches(object_values):
            statement = pg_insert(content_objects).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_nothing(constraint="project_document_content_objects_pkey")
            )
        for batch in _batches(passage_values):
            statement = pg_insert(passages).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_nothing(
                    constraint="project_document_content_passages_pkey"
                )
            )
        for batch in _batches(claim_values):
            statement = pg_insert(content_observations).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_nothing(
                    constraint="project_document_content_observations_pkey"
                )
            )

    def insert_content_deltas(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        rows: Sequence[DeltaRow],
        version_keys: Sequence[str | None],
    ) -> None:
        """Store a generation's delta rows exactly as published, with their objects."""
        context = capture_context(principal_id)
        delta_values = [
            principal_bound_values(
                {
                    "project_id": project_id,
                    "admission_id": admission_id,
                    "row_no": row.row_no,
                    "operation": row.operation,
                    "library_side": row.library,
                    "drive_id": row.drive_id,
                    "item_id": row.item_id,
                    "source_etag": row.source_etag,
                    "metadata_path": row.metadata_path,
                    "metadata_sha256": row.metadata_sha256,
                    "reason": row.reason,
                    "version_key": key,
                },
                deltas,
                context,
            )
            for row, key in zip(rows, version_keys, strict=True)
        ]
        for batch in _batches(delta_values):
            self._connection.execute(deltas.insert(), list(batch))

    def content_objects(
        self, principal_id: str, project_id: str, version_keys: Iterable[str]
    ) -> dict[str, KnownObject]:
        """Stored objects by version key (the existing objects a delta binds by digest)."""
        wanted = sorted(set(version_keys))
        found: dict[str, KnownObject] = {}
        for batch in _batches(wanted):
            for row in self._connection.execute(
                select(content_objects).where(
                    self._mine(content_objects, principal_id, project_id),
                    content_objects.c.version_key.in_(list(batch)),
                )
            ):
                found[row.version_key] = KnownObject(
                    version_key=row.version_key,
                    metadata_path=row.metadata_path,
                    metadata_sha256=row.metadata_sha256,
                    identity=ObjectIdentity(row.drive_id, row.item_id, row.source_etag),
                    source_sha256=row.source_sha256,
                )
        return found

    def content_source_hashes(
        self, principal_id: str, project_id: str, identities: Iterable[ObjectIdentity]
    ) -> dict[ObjectIdentity, set[str]]:
        """The source SHA-256 values stored objects record for each exact source version."""
        wanted = sorted({(i.drive_id, i.item_id, i.source_etag) for i in identities})
        found: dict[ObjectIdentity, set[str]] = {}
        o = content_objects
        for batch in _batches(wanted):
            for row in self._connection.execute(
                select(o.c.drive_id, o.c.item_id, o.c.source_etag, o.c.source_sha256).where(
                    self._mine(o, principal_id, project_id),
                    tuple_(o.c.drive_id, o.c.item_id, o.c.source_etag).in_(list(batch)),
                )
            ):
                key = ObjectIdentity(row.drive_id, row.item_id, row.source_etag)
                found.setdefault(key, set()).add(row.source_sha256)
        return found

    def observed_files(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        identities: Iterable[ObjectIdentity],
    ) -> set[ObjectIdentity]:
        """Which exact source versions an INDEX admission observed as files."""
        wanted = sorted({(i.drive_id, i.item_id, i.source_etag) for i in identities})
        found: set[ObjectIdentity] = set()
        o = observations
        for batch in _batches(wanted):
            for row in self._connection.execute(
                select(o.c.drive_id, o.c.item_id, o.c.source_etag).where(
                    self._mine(o, principal_id, project_id),
                    o.c.admission_id == admission_id,
                    o.c.item_kind == "file",
                    tuple_(o.c.drive_id, o.c.item_id, o.c.source_etag).in_(list(batch)),
                )
            ):
                found.add(ObjectIdentity(row.drive_id, row.item_id, row.source_etag))
        return found

    def _chain_position(self, principal_id: str, project_id: str, admission_id: str) -> int | None:
        return self._connection.execute(
            select(chain.c.position).where(
                self._mine(chain, principal_id, project_id),
                chain.c.admission_id == admission_id,
            )
        ).scalar_one_or_none()

    def _activate_content(
        self,
        principal_id: str,
        project_id: str,
        head_admission_id: str | None,
        expected_previous: str | None,
        members: Sequence[str],
        admission_id: str,
        *,
        pointer: PointerRef,
        recheck: Callable[[], bool],
        now: datetime,
        partial: bool = False,
    ) -> ActivationOutcome:
        """Apply a validated chain of CONTENT generations and flip the CONTENT head.

        `partial`: the members are the oldest prefix of a longer pending chain;
        the head moves to the prefix's last generation (a valid historical state)
        and no pointer is recorded on it, since the pointer names a later one.

        Under the caller's lock and `FOR UPDATE` head row. A generation already
        applied to the chain is older than the head (history only). Every member
        must be newly stored (`dependency_only`) and the target must be the last.
        The deltas are folded in chain order; the touched items' current content
        projection is rebuilt in the same transaction. INDEX and ENRICHMENT heads
        are never read for writing here.
        """
        if self._chain_position(principal_id, project_id, admission_id) is not None:
            return ActivationOutcome.OLDER_THAN_ACTIVE
        found = [self.admission_by_id(principal_id, project_id, m) for m in members]
        records = [
            r
            for r in found
            if r is not None
            and r.kind is PublicationKind.CONTENT
            and r.state is AdmissionState.DEPENDENCY_ONLY
        ]
        if (
            members[-1] != admission_id
            or len(set(members)) != len(members)
            or len(records) != len(members)
        ):
            return ActivationOutcome.HEAD_CONFLICT
        if not recheck():
            return ActivationOutcome.POINTER_MOVED
        target = records[-1]
        flipped = self._connection.execute(
            update(heads)
            .where(
                self._mine(heads, principal_id, project_id),
                heads.c.kind == PublicationKind.CONTENT.value,
                heads.c.active_publication_id.is_not_distinct_from(expected_previous),
            )
            .values(
                active_admission_id=admission_id,
                active_publication_id=target.publication_id,
                previous_admission_id=head_admission_id,
                activated_at=now,
            )
        )
        if flipped.rowcount != 1:
            return ActivationOutcome.HEAD_CONFLICT
        position = 0
        if head_admission_id is not None:
            position = self._chain_position(principal_id, project_id, head_admission_id) or 0
            self._connection.execute(
                update(admissions)
                .where(
                    self._mine(admissions, principal_id, project_id),
                    admissions.c.admission_id == head_admission_id,
                )
                .values(state=AdmissionState.HISTORICAL.value, retired_at=now)
            )
        context = capture_context(principal_id)
        predecessor = head_admission_id
        touched: set[str] = set()
        withheld: set[tuple[str, str]] = set()
        for record in records:
            position += 1
            self._connection.execute(
                chain.insert().values(
                    principal_bound_values(
                        {
                            "project_id": project_id,
                            "admission_id": record.admission_id,
                            "publication_id": record.publication_id,
                            "position": position,
                            "predecessor_admission_id": predecessor,
                            "applied_at": now,
                        },
                        chain,
                        context,
                    )
                )
            )
            folded, items_withheld = self._fold(principal_id, project_id, record.admission_id, now)
            touched |= folded
            withheld |= items_withheld
            last = record.admission_id == admission_id
            values: dict[str, object] = {
                "state": (AdmissionState.ACTIVE if last else AdmissionState.HISTORICAL).value,
                "activated_at": now,
                "retired_at": None if last else now,
                "predecessor_admission_id": predecessor,
            }
            if last and not partial:
                values.update(
                    pointer_path=pointer.path,
                    pointer_version=pointer.version,
                    pointer_sha256=pointer.sha256,
                    committed_utc=pointer.committed_utc,
                    previous_publication_id=pointer.previous_publication_id,
                )
            self._connection.execute(
                update(admissions)
                .where(
                    self._mine(admissions, principal_id, project_id),
                    admissions.c.admission_id == record.admission_id,
                )
                .values(**values)
            )
            if position % CHECKPOINT_INTERVAL == 0:
                self._write_checkpoint(
                    principal_id,
                    project_id,
                    record.admission_id,
                    position,
                    now,
                    verify=position % (CHECKPOINT_INTERVAL * CHECKPOINT_VERIFY_EVERY) == 0,
                )
            predecessor = record.admission_id
        if withheld:
            # A producer withholding moves the item out of the INDEX projections too.
            self._rejoin(principal_id, project_id)
            self._rebuild_current(principal_id, project_id)
        keys = withheld | {
            (row.drive_id, row.item_id)
            for batch in _batches(sorted(touched))
            for row in self._connection.execute(
                select(content_objects.c.drive_id, content_objects.c.item_id).where(
                    self._mine(content_objects, principal_id, project_id),
                    content_objects.c.version_key.in_(list(batch)),
                )
            )
        }
        self._rebuild_content_current(principal_id, project_id, keys)
        return ActivationOutcome.ACTIVATED

    def _resolved_rows(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> list[ResolvedRow]:
        return [
            ResolvedRow(
                row_no=row.row_no,
                operation=row.operation,
                identity=ObjectIdentity(row.drive_id, row.item_id, row.source_etag),
                version_key=row.version_key,
                reason=row.reason,
            )
            for row in self._connection.execute(
                select(deltas)
                .where(
                    self._mine(deltas, principal_id, project_id),
                    deltas.c.admission_id == admission_id,
                )
                .order_by(deltas.c.row_no)
            )
        ]

    def _identities(
        self, principal_id: str, project_id: str, rows: Sequence[ResolvedRow]
    ) -> dict[str, ObjectIdentity]:
        """Every stored object a delta's rows can reach: named, or of a named source version."""
        named = sorted({row.version_key for row in rows if row.version_key is not None})
        versions = sorted(
            {
                (row.identity.drive_id, row.identity.item_id, row.identity.source_etag)
                for row in rows
                if row.version_key is None
            }
        )
        o = content_objects
        found: dict[str, ObjectIdentity] = {}
        for batch in _batches(named):
            for row in self._connection.execute(
                select(o.c.version_key, o.c.drive_id, o.c.item_id, o.c.source_etag).where(
                    self._mine(o, principal_id, project_id), o.c.version_key.in_(list(batch))
                )
            ):
                found[row.version_key] = ObjectIdentity(row.drive_id, row.item_id, row.source_etag)
        for version_batch in _batches(versions):
            for row in self._connection.execute(
                select(o.c.version_key, o.c.drive_id, o.c.item_id, o.c.source_etag).where(
                    self._mine(o, principal_id, project_id),
                    tuple_(o.c.drive_id, o.c.item_id, o.c.source_etag).in_(list(version_batch)),
                )
            ):
                found[row.version_key] = ObjectIdentity(row.drive_id, row.item_id, row.source_etag)
        return found

    def _states(
        self, principal_id: str, project_id: str, version_keys: Iterable[str] | None = None
    ) -> dict[str, ObjectState]:
        statement = select(states).where(self._mine(states, principal_id, project_id))
        rows: list[Row[Any]] = []
        if version_keys is None:
            rows = list(self._connection.execute(statement))
        else:
            for batch in _batches(sorted(set(version_keys))):
                rows.extend(
                    self._connection.execute(statement.where(states.c.version_key.in_(list(batch))))
                )
        return {
            row.version_key: ObjectState(
                ObjectStatus(row.status), row.admission_id, row.row_no, row.reason
            )
            for row in rows
        }

    def _fold(
        self, principal_id: str, project_id: str, admission_id: str, now: datetime
    ) -> tuple[set[str], set[tuple[str, str]]]:
        """Apply one stored delta to the stored states (bounded to the objects it reaches).

        Returns the objects whose record changed and the items an invalidation
        `reason` withheld (`content.withholding`): those are recorded sticky in
        `project_document_content_withheld`; `access_revoked` / `out_of_scope`
        also set the item's sticky presence, exactly as an operator `withhold`.
        """
        rows = self._resolved_rows(principal_id, project_id, admission_id)
        identities = self._identities(principal_id, project_id, rows)
        state = self._states(principal_id, project_id, identities)
        touched = apply_delta(state, identities, rows, admission_id)
        self._write_states(principal_id, project_id, {k: state[k] for k in touched}, now)
        withheld: set[tuple[str, str]] = set()
        context = capture_context(principal_id)
        for row in rows:
            kind = withholding(row.reason) if row.operation == "invalidate" else None
            if kind is None:
                continue
            key = (row.identity.drive_id, row.identity.item_id)
            withheld.add(key)
            self._connection.execute(
                pg_insert(content_withheld)
                .values(
                    principal_bound_values(
                        {
                            "project_id": project_id,
                            "drive_id": key[0],
                            "item_id": key[1],
                            "withholding": kind,
                            "admission_id": admission_id,
                            "row_no": row.row_no,
                            "withheld_at": now,
                        },
                        content_withheld,
                        context,
                    )
                )
                .on_conflict_do_nothing(constraint="project_document_content_withheld_pkey")
            )
            if kind in WITHHOLD_PRESENCE:
                self._connection.execute(
                    update(items)
                    .where(
                        self._mine(items, principal_id, project_id),
                        items.c.drive_id == key[0],
                        items.c.item_id == key[1],
                    )
                    .values(presence=kind, presence_changed_at=now, updated_at=now)
                )
        return touched, withheld

    def _write_states(
        self,
        principal_id: str,
        project_id: str,
        records: dict[str, ObjectState],
        now: datetime,
    ) -> None:
        context = capture_context(principal_id)
        values = [
            principal_bound_values(
                {
                    "project_id": project_id,
                    "version_key": key,
                    "status": value.status.value,
                    "admission_id": value.admission_id,
                    "row_no": value.row_no,
                    "reason": value.reason,
                    "updated_at": now,
                },
                states,
                context,
            )
            for key, value in sorted(records.items())
        ]
        for batch in _batches(values):
            statement = pg_insert(states).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_update(
                    constraint="project_document_content_states_pkey",
                    set_={
                        "status": statement.excluded.status,
                        "admission_id": statement.excluded.admission_id,
                        "row_no": statement.excluded.row_no,
                        "reason": statement.excluded.reason,
                        "updated_at": statement.excluded.updated_at,
                    },
                )
            )

    def _rebuild_content_current(
        self,
        principal_id: str,
        project_id: str,
        keys: set[tuple[str, str]] | None = None,
    ) -> None:
        """Rebuild the current content projection (all of it, or the items in `keys`).

        Eligible: a `valid` object whose exact source version is the active
        INDEX's observation of a live, unconflicted file whose item is `current`
        and was last seen in that INDEX. Every eligible variant is kept; per item
        they rank by coverage (best first), then the most recent chain record,
        then version key, and rank 1 is `selected`. Nothing is eligible while the
        CONTENT kind is disabled, or for an item a producer invalidation withheld.
        """
        if keys is not None and not keys:
            return
        scope = self._mine(content_current, principal_id, project_id)
        key_batches: list[list[tuple[str, str]] | None] = (
            [None] if keys is None else [list(b) for b in _batches(sorted(keys))]
        )
        for batch in key_batches:
            where = (
                scope
                if batch is None
                else and_(
                    scope,
                    tuple_(content_current.c.drive_id, content_current.c.item_id).in_(batch),
                )
            )
            self._connection.execute(content_current.delete().where(where))
        index_head = self.head(principal_id, project_id, PublicationKind.INDEX)
        if index_head is None or index_head.active_admission_id is None:
            return
        if not self._content_enabled(principal_id, project_id):
            return
        s, ob, o, i, a, c = states, content_objects, observations, items, admissions, chain
        rank = (
            func.row_number()
            .over(
                partition_by=(ob.c.drive_id, ob.c.item_id),
                order_by=(
                    case(
                        *((ob.c.coverage == name, rank) for name, rank in COVERAGE_RANK.items()),
                        else_=len(COVERAGE_RANK),
                    ),
                    c.c.position.desc(),
                    s.c.row_no.desc(),
                    ob.c.version_key,
                ),
            )
            .label("variant_rank")
        )
        for batch in key_batches:
            conditions = [
                self._mine(s, principal_id, project_id),
                s.c.status == ObjectStatus.VALID.value,
                o.c.admission_id == index_head.active_admission_id,
                o.c.item_kind == "file",
                o.c.match_status == LIVE,
                o.c.etag_conflict.is_(False),
                i.c.presence == Presence.CURRENT.value,
                i.c.last_seen_admission_id == o.c.admission_id,
                ~self._withheld(ob),
            ]
            if batch is not None:
                conditions.append(tuple_(ob.c.drive_id, ob.c.item_id).in_(batch))
            ranked = (
                select(
                    s.c.principal_id,
                    s.c.project_id,
                    ob.c.drive_id,
                    ob.c.item_id,
                    ob.c.version_key,
                    ob.c.library_side,
                    ob.c.source_etag,
                    ob.c.extraction_profile,
                    ob.c.extractor_version,
                    ob.c.coverage,
                    rank,
                    o.c.admission_id.label("index_admission_id"),
                    literal(index_head.active_publication_id).label("index_publication_id"),
                    s.c.admission_id.label("content_admission_id"),
                    a.c.publication_id.label("content_publication_id"),
                )
                .select_from(
                    s.join(
                        ob,
                        and_(
                            matching_partition_criterion(s, ob),
                            ob.c.project_id == s.c.project_id,
                            ob.c.version_key == s.c.version_key,
                        ),
                    )
                    .join(
                        o,
                        and_(
                            matching_partition_criterion(ob, o),
                            o.c.project_id == ob.c.project_id,
                            o.c.drive_id == ob.c.drive_id,
                            o.c.item_id == ob.c.item_id,
                            o.c.source_etag == ob.c.source_etag,
                        ),
                    )
                    .join(
                        i,
                        and_(
                            matching_partition_criterion(o, i),
                            i.c.project_id == o.c.project_id,
                            i.c.drive_id == o.c.drive_id,
                            i.c.item_id == o.c.item_id,
                        ),
                    )
                    .join(
                        a,
                        and_(
                            matching_partition_criterion(s, a),
                            a.c.project_id == s.c.project_id,
                            a.c.admission_id == s.c.admission_id,
                        ),
                    )
                    .join(
                        c,
                        and_(
                            matching_partition_criterion(s, c),
                            c.c.project_id == s.c.project_id,
                            c.c.admission_id == s.c.admission_id,
                        ),
                    )
                )
                .where(*conditions)
                .subquery()
            )
            columns = [
                "principal_id",
                "project_id",
                "drive_id",
                "item_id",
                "version_key",
                "library_side",
                "source_etag",
                "extraction_profile",
                "extractor_version",
                "coverage",
                "variant_rank",
                "selected",
                "index_admission_id",
                "index_publication_id",
                "content_admission_id",
                "content_publication_id",
            ]
            source = select(
                ranked.c.principal_id,
                ranked.c.project_id,
                ranked.c.drive_id,
                ranked.c.item_id,
                ranked.c.version_key,
                ranked.c.library_side,
                ranked.c.source_etag,
                ranked.c.extraction_profile,
                ranked.c.extractor_version,
                ranked.c.coverage,
                ranked.c.variant_rank,
                ranked.c.variant_rank == 1,
                ranked.c.index_admission_id,
                ranked.c.index_publication_id,
                ranked.c.content_admission_id,
                ranked.c.content_publication_id,
            )
            self._connection.execute(content_current.insert().from_select(columns, source))

    def _content_enabled(self, principal_id: str, project_id: str) -> bool:
        return bool(
            self._connection.execute(
                select(kind_states.c.enabled).where(
                    self._mine(kind_states, principal_id, project_id),
                    kind_states.c.kind == PublicationKind.CONTENT.value,
                )
            ).scalar_one_or_none()
        )

    def _withheld(self, objects: Table) -> ColumnElement[bool]:
        """EXISTS a producer withholding of `objects`' item (correlated)."""
        return _withheld_object(objects)

    def withhold(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        presence: str,
        now: datetime,
    ) -> bool:
        """An operator withholding (`access_revoked` / `out_of_scope`) of one item.

        Sticky: no later observation makes the item current again. In the same
        transaction the item leaves the current projection and the current
        content projection, and the active enrichment is rejoined.
        """
        if presence not in WITHHOLD_PRESENCE:
            raise ValueError("not a withholding presence")
        self._lock(principal_id, project_id)
        result = self._connection.execute(
            update(items)
            .where(
                self._mine(items, principal_id, project_id),
                items.c.drive_id == drive_id,
                items.c.item_id == item_id,
            )
            .values(presence=presence, presence_changed_at=now, updated_at=now)
        )
        if result.rowcount != 1:
            return False
        self._rejoin(principal_id, project_id)
        self._rebuild_current(principal_id, project_id)
        self._rebuild_content_current(principal_id, project_id, {(drive_id, item_id)})
        return True

    # --- CONTENT checkpoints and replay ---------------------------------------

    def _write_checkpoint(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        position: int,
        now: datetime,
        *,
        verify: bool,
    ) -> None:
        """Snapshot the incremental states at `position`.

        `verify`: the snapshot must first equal a full replay of the chain up to
        here (independence: a checkpoint never launders a drifted incremental
        state); a mismatch raises `CheckpointCorruptError` and writes nothing.
        """
        context = capture_context(principal_id)
        state = self._states(principal_id, project_id)
        if verify and state != self.replay_content(principal_id, project_id, from_checkpoint=False):
            raise CheckpointCorruptError("checkpoint_replay_mismatch")
        self._connection.execute(
            checkpoints.insert().values(
                principal_bound_values(
                    {
                        "project_id": project_id,
                        "admission_id": admission_id,
                        "position": position,
                        "object_count": len(state),
                        "state_sha256": state_digest(state),
                        "created_at": now,
                    },
                    checkpoints,
                    context,
                )
            )
        )
        values = [
            principal_bound_values(
                {
                    "project_id": project_id,
                    "checkpoint_admission_id": admission_id,
                    "version_key": key,
                    "status": value.status.value,
                    "admission_id": value.admission_id,
                    "row_no": value.row_no,
                    "reason": value.reason,
                },
                checkpoint_states,
                context,
            )
            for key, value in sorted(state.items())
        ]
        for batch in _batches(values):
            self._connection.execute(checkpoint_states.insert(), list(batch))

    def checkpoint(
        self, principal_id: str, project_id: str, now: datetime
    ) -> tuple[str | None, bool]:
        """Write a native checkpoint at the CONTENT head now (idempotent).

        `(head, written)`: the head's admission id (`None`: no CONTENT head) and
        whether this call wrote the checkpoint (`False`: one exists at the head).
        """
        self._lock(principal_id, project_id)
        head = self._active(principal_id, project_id, PublicationKind.CONTENT)
        if head is None:
            return None, False
        position = self._chain_position(principal_id, project_id, head)
        exists = self._connection.execute(
            select(checkpoints.c.admission_id).where(
                self._mine(checkpoints, principal_id, project_id),
                checkpoints.c.admission_id == head,
            )
        ).first()
        if exists is None and position is not None:
            self._write_checkpoint(principal_id, project_id, head, position, now, verify=True)
            return head, True
        return head, False

    def _chain(self, principal_id: str, project_id: str) -> list[Row[Any]]:
        return list(
            self._connection.execute(
                select(chain)
                .where(self._mine(chain, principal_id, project_id))
                .order_by(chain.c.position)
            )
        )

    def replay_content(
        self, principal_id: str, project_id: str, *, from_checkpoint: bool
    ) -> dict[str, ObjectState]:
        """The fold of the stored chain: from the first link, or the latest verified checkpoint.

        A checkpoint whose states do not hash to its recorded digest is refused
        (`CheckpointCorruptError`), never silently used.
        """
        links = self._chain(principal_id, project_id)
        state: dict[str, ObjectState] = {}
        start = 0
        if from_checkpoint:
            latest = self._connection.execute(
                select(checkpoints)
                .where(self._mine(checkpoints, principal_id, project_id))
                .order_by(checkpoints.c.position.desc())
                .limit(1)
            ).first()
            if latest is not None:
                for row in self._connection.execute(
                    select(checkpoint_states).where(
                        self._mine(checkpoint_states, principal_id, project_id),
                        checkpoint_states.c.checkpoint_admission_id == latest.admission_id,
                    )
                ):
                    state[row.version_key] = ObjectState(
                        ObjectStatus(row.status), row.admission_id, row.row_no, row.reason
                    )
                if state_digest(state) != latest.state_sha256 or len(state) != latest.object_count:
                    raise CheckpointCorruptError("checkpoint_corrupt")
                start = latest.position
        for link in links:
            if link.position <= start:
                continue
            rows = self._resolved_rows(principal_id, project_id, link.admission_id)
            identities = self._identities(principal_id, project_id, rows)
            apply_delta(state, identities, rows, link.admission_id)
        return state

    def content_state(self, principal_id: str, project_id: str) -> dict[str, ObjectState]:
        """The incrementally maintained latest record per object."""
        return self._states(principal_id, project_id)

    def rebuild_content(
        self, principal_id: str, project_id: str, *, from_checkpoint: bool, now: datetime
    ) -> int:
        """Recovery: replace the stored states with a replay and rebuild current content."""
        self._lock(principal_id, project_id)
        replayed = self.replay_content(principal_id, project_id, from_checkpoint=from_checkpoint)
        self._connection.execute(
            states.delete().where(self._mine(states, principal_id, project_id))
        )
        self._write_states(principal_id, project_id, replayed, now)
        self._rebuild_content_current(principal_id, project_id)
        return len(replayed)

    # --- CONTENT reads (internal; WP-PDI-3 exposes them) -----------------------

    def current_passages(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None = None,
        item_id: str | None = None,
        selected_only: bool = True,
        limit: int = 100,
    ) -> list[PassageEvidence]:
        """Current passages, guarded at query time independently of the projection.

        Besides the projection row, the query re-requires the object's `valid`
        record, the active INDEX head's live unconflicted observation of the exact
        source eTag, the item's `current` presence and no producer withholding,
        and an enabled CONTENT kind: a stale or withheld row left in the
        projection still cannot be served.
        """
        statement = self._current_passage_select(
            principal_id,
            project_id,
            drive_id=drive_id,
            item_id=item_id,
            selected_only=selected_only,
        )
        if statement is None:
            return []
        cc, p = content_current, passages
        statement = statement.order_by(
            cc.c.drive_id, cc.c.item_id, cc.c.variant_rank, p.c.ordinal
        ).limit(limit)
        return [_passage_evidence(row) for row in self._connection.execute(statement)]

    def _current_passage_select(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None = None,
        item_id: str | None = None,
        selected_only: bool = True,
    ) -> Select[Any] | None:
        """The guarded current-passage select (no order, no limit); `None` when the
        CONTENT kind is disabled. WP-PDI-3's passage search adds its match to it."""
        if not self._content_enabled(principal_id, project_id):
            return None
        return guarded_current_passages(
            principal_id,
            project_id,
            drive_id=drive_id,
            item_id=item_id,
            selected_only=selected_only,
        )

    def historical_passages(
        self, principal_id: str, project_id: str, version_key: str, *, limit: int = 100
    ) -> list[PassageEvidence]:
        """One object's passages by explicit request, labelled `historical`.

        Still bound to current permission: an item an operator withheld
        (`access_revoked` / `out_of_scope`) or a producer invalidation withheld
        (`content.withholding`) answers nothing, and an object the producer
        invalidated is not history either (ruling, corrective cycle 1). History
        is a valid object that is no longer current (its source version moved on).
        """
        statement = (
            self._historical_passage_select(principal_id, project_id)
            .where(content_objects.c.version_key == version_key)
            .order_by(passages.c.ordinal)
            .limit(limit)
        )
        return [_historical_evidence(row) for row in self._connection.execute(statement)]

    def _historical_passage_select(self, principal_id: str, project_id: str) -> Select[Any]:
        """The guarded historical-passage select (no order, no limit): valid,
        unwithheld objects of an unwithheld item, and nothing at all while the
        CONTENT kind is disabled (a disabled kind serves no captured text, current
        or historical). WP-PDI-3 narrows it further."""
        ob, p, i, a = content_objects, passages, items, admissions
        content_enabled = (
            select(kind_states.c.enabled)
            .where(
                self._mine(kind_states, principal_id, project_id),
                kind_states.c.kind == PublicationKind.CONTENT.value,
                kind_states.c.enabled.is_(True),
            )
            .exists()
        )
        invalidated = (
            select(states.c.version_key)
            .where(
                matching_partition_criterion(states, ob),
                states.c.project_id == ob.c.project_id,
                states.c.version_key == ob.c.version_key,
                states.c.status == ObjectStatus.INVALIDATED.value,
            )
            .exists()
        )
        return (
            select(
                ob.c.drive_id,
                ob.c.item_id,
                ob.c.library_side,
                ob.c.source_etag,
                ob.c.source_sha256,
                ob.c.version_key,
                ob.c.extraction_profile,
                ob.c.extractor_version,
                ob.c.coverage,
                ob.c.inspected_units,
                ob.c.total_units,
                ob.c.source_verified_utc,
                ob.c.source_web_url,
                p.c.ordinal,
                p.c.locator,
                p.c.text,
                p.c.extraction_method,
                p.c.coverage.label("passage_coverage"),
                a.c.publication_id.label("content_publication_id"),
            )
            .select_from(
                ob.join(
                    p,
                    and_(
                        matching_partition_criterion(ob, p),
                        p.c.project_id == ob.c.project_id,
                        p.c.version_key == ob.c.version_key,
                    ),
                )
                .join(
                    i,
                    and_(
                        matching_partition_criterion(ob, i),
                        i.c.project_id == ob.c.project_id,
                        i.c.drive_id == ob.c.drive_id,
                        i.c.item_id == ob.c.item_id,
                    ),
                )
                .join(
                    a,
                    and_(
                        matching_partition_criterion(ob, a),
                        a.c.project_id == ob.c.project_id,
                        a.c.admission_id == ob.c.admission_id,
                    ),
                )
            )
            .where(
                self._mine(ob, principal_id, project_id),
                content_enabled,
                i.c.presence.not_in(sorted(WITHHOLD_PRESENCE)),
                ~invalidated,
                ~self._withheld(ob),
            )
        )

    def retention_counts(
        self, principal_id: str, project_id: str
    ) -> tuple[dict[str, int], dict[str, int]]:
        """WP-PDI-7: rows kept per native table, and admissions per state (counts only).

        Every `project_document_*` table that carries the Principal and the
        project is counted inside this Principal's partition. Reads only.
        """
        retained: dict[str, int] = {}
        for table in _retention_tables():
            retained[table.name] = int(
                self._connection.execute(
                    select(func.count())
                    .select_from(table)
                    .where(self._mine(table, principal_id, project_id))
                ).scalar_one()
            )
        states_by = {
            str(row[0]): int(row[1])
            for row in self._connection.execute(
                select(admissions.c.state, func.count())
                .where(self._mine(admissions, principal_id, project_id))
                .group_by(admissions.c.state)
            )
        }
        return retained, states_by

    def content_status(self, principal_id: str, project_id: str) -> ContentStatus:
        """CONTENT head, chain depth, object, current and coverage figures (counts only)."""
        head = self.head(principal_id, project_id, PublicationKind.CONTENT)
        head_id = None if head is None else head.active_admission_id
        depth = (
            0 if head_id is None else self._chain_position(principal_id, project_id, head_id) or 0
        )
        checkpoint_depth = self._connection.execute(
            select(func.max(checkpoints.c.position)).where(
                self._mine(checkpoints, principal_id, project_id)
            )
        ).scalar_one()
        by_status: dict[str, int] = {
            row[0]: int(row[1])
            for row in self._connection.execute(
                select(states.c.status, func.count())
                .where(self._mine(states, principal_id, project_id))
                .group_by(states.c.status)
            )
        }
        objects_total = int(
            self._connection.execute(
                select(func.count())
                .select_from(content_objects)
                .where(self._mine(content_objects, principal_id, project_id))
            ).scalar_one()
        )
        cc = content_current
        current_rows = self._connection.execute(
            select(
                func.count(),
                func.count(func.distinct(tuple_(cc.c.drive_id, cc.c.item_id))),
            ).where(self._mine(cc, principal_id, project_id))
        ).one()
        coverage = {
            name: int(count)
            for name, count in self._connection.execute(
                select(cc.c.coverage, func.count())
                .where(self._mine(cc, principal_id, project_id), cc.c.selected.is_(True))
                .group_by(cc.c.coverage)
            )
        }
        current_passages = int(
            self._connection.execute(
                select(func.count())
                .select_from(
                    cc.join(
                        passages,
                        and_(
                            matching_partition_criterion(cc, passages),
                            passages.c.project_id == cc.c.project_id,
                            passages.c.version_key == cc.c.version_key,
                        ),
                    )
                )
                .where(self._mine(cc, principal_id, project_id), cc.c.selected.is_(True))
            ).scalar_one()
        )
        index_id = self._active(principal_id, project_id, PublicationKind.INDEX)
        s, ob, o = states, content_objects, observations
        current_version = (
            select(o.c.drive_id)
            .where(
                matching_partition_criterion(o, ob),
                o.c.project_id == ob.c.project_id,
                o.c.admission_id == literal(index_id),
                o.c.drive_id == ob.c.drive_id,
                o.c.item_id == ob.c.item_id,
                o.c.source_etag == ob.c.source_etag,
            )
            .exists()
        )
        stale = int(
            self._connection.execute(
                select(func.count())
                .select_from(
                    s.join(
                        ob,
                        and_(
                            matching_partition_criterion(s, ob),
                            ob.c.project_id == s.c.project_id,
                            ob.c.version_key == s.c.version_key,
                        ),
                    )
                )
                .where(
                    self._mine(s, principal_id, project_id),
                    s.c.status == ObjectStatus.VALID.value,
                    ~current_version,
                )
            ).scalar_one()
        )
        return ContentStatus(
            head_publication_id=None if head is None else head.active_publication_id,
            chain_depth=depth,
            checkpoint_depth=checkpoint_depth,
            objects=objects_total,
            objects_valid=int(by_status.get(ObjectStatus.VALID.value, 0)),
            objects_invalidated=int(by_status.get(ObjectStatus.INVALIDATED.value, 0)),
            current_items=int(current_rows[1]),
            current_variants=int(current_rows[0]),
            current_passages=current_passages,
            stale_objects=stale,
            coverage=coverage,
        )

    # --- reads ----------------------------------------------------------------

    def join_counts(
        self, principal_id: str, project_id: str, enrichment_id: str, *, current_join: bool
    ) -> dict[str, int]:
        column = enrichment.c.current_join if current_join else enrichment.c.dependency_join
        rows = self._connection.execute(
            select(column, func.count())
            .where(
                self._mine(enrichment, principal_id, project_id),
                enrichment.c.admission_id == enrichment_id,
                column.is_not(None),
            )
            .group_by(column)
        ).all()
        counts = dict.fromkeys(ENRICHMENT_CATEGORIES, 0)
        for name, count in rows:
            counts[name] = int(count)
        return counts

    def coverage(
        self,
        principal_id: str,
        project_id: str,
        *,
        index_id: str,
        enrichment_id: str,
        current_join: bool,
    ) -> CoverageCounts:
        """One join's categories, the index's live files and those without any row.

        The current join counts only the current-evidence live files (the
        projection's set); the dependency join, the contract's whole live set.
        """
        live = (
            self.current_live_files(principal_id, project_id, index_id)
            if current_join
            else self.live_files(principal_id, project_id, index_id)
        )
        rows = {
            (row.drive_id, row.item_id)
            for row in self._connection.execute(
                select(enrichment.c.drive_id, enrichment.c.item_id).where(
                    self._mine(enrichment, principal_id, project_id),
                    enrichment.c.admission_id == enrichment_id,
                )
            )
        }
        live_keys = {(drive, item) for drive, files in live.items() for item in files}
        return CoverageCounts(
            categories=self.join_counts(
                principal_id, project_id, enrichment_id, current_join=current_join
            ),
            live_files=len(live_keys),
            files_without_row=len(live_keys - rows),
        )

    def current_count(self, principal_id: str, project_id: str) -> int:
        return int(
            self._connection.execute(
                select(func.count())
                .select_from(current)
                .where(self._mine(current, principal_id, project_id))
            ).scalar_one()
        )

    def presence_counts(self, principal_id: str, project_id: str) -> dict[str, int]:
        rows = self._connection.execute(
            select(items.c.presence, func.count())
            .where(self._mine(items, principal_id, project_id))
            .group_by(items.c.presence)
        ).all()
        return {name: int(count) for name, count in rows}

    def content_writer_claimed(self, principal_id: str, project_id: str) -> bool:
        """Whether the native CONTENT writer (WP-PDI-12) owns this project's CONTENT head."""
        claimed = self._connection.execute(
            select(project_document_content_writer_states.c.enabled).where(
                self._mine(project_document_content_writer_states, principal_id, project_id)
            )
        ).scalar_one_or_none()
        return bool(claimed)

    def observations_of(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> list[Row[Any]]:
        """Every observation of one INDEX admission (the generation diff's input)."""
        return list(
            self._connection.execute(
                select(observations).where(
                    self._mine(observations, principal_id, project_id),
                    observations.c.admission_id == admission_id,
                )
            ).all()
        )


def _enrichment_row(row: Row[Any]) -> EnrichmentRow:
    return EnrichmentRow(
        side=row.library_side,
        drive_id=row.drive_id,
        row_no=row.row_no,
        item_id=row.item_id,
        source_etag=row.source_etag,
        doc_type=row.doc_type,
        csi_division=row.csi_division,
        vendor=row.vendor,
        keywords=row.keywords,
        summary=row.summary,
        confidence=row.confidence,
        classification_method=row.classification_method,
        enrichment_status=row.enrichment_status,
        enriched_utc=row.enriched_utc,
        enrichment_version=row.enrichment_version,
    )


def _withheld_object(objects: Any) -> ColumnElement[bool]:  # noqa: ANN401
    """EXISTS a producer withholding of `objects`' item (correlated)."""
    w = content_withheld
    return (
        select(w.c.item_id)
        .where(
            matching_partition_criterion(w, objects),
            w.c.project_id == objects.c.project_id,
            w.c.drive_id == objects.c.drive_id,
            w.c.item_id == objects.c.item_id,
        )
        .exists()
    )


def _native_binding_holds(objects: Any) -> ColumnElement[bool]:  # noqa: ANN401
    """WP-PDI-4: a native-written object is current only while its binding verifies it.

    An object the WP-PDI-12 writer built (a `built` writer item names its version
    key) needs, at query time, its mirror binding `verified` at the object's own
    eTag over the same stable bytes. A binding that moved to `conflict`,
    `unbound`, another eTag or other bytes removes the object's passages from
    every current read at once, before the writer's next invalidation pass. An
    object no writer item names (an admitted producer publication) is unaffected.
    """
    wi, b = content_writer_items, mirror_bindings
    unbound = (
        select(wi.c.build_key)
        .where(
            matching_partition_criterion(wi, objects),
            wi.c.project_id == objects.c.project_id,
            wi.c.version_key == objects.c.version_key,
            wi.c.status == "built",
            # Only the writer item correlates here: naming the object's columns
            # two levels down would add a fresh FROM (no correlation), not a guard.
            ~select(b.c.item_id)
            .where(
                matching_partition_criterion(b, wi),
                b.c.project_id == wi.c.project_id,
                b.c.drive_id == wi.c.drive_id,
                b.c.item_id == wi.c.item_id,
                b.c.status == "verified",
                b.c.source_etag == wi.c.source_etag,
                b.c.sha256 == wi.c.sha256,
            )
            .correlate_except(b)
            .exists(),
        )
        .exists()
    )
    return ~unbound


def guarded_current_versions(
    principal_id: str,
    project_id: str,
    *,
    selected_only: bool = True,
) -> Select[Any]:
    """The guarded current object versions: exactly `guarded_current_passages`'s
    guard, one row per object version (no passage join, no text).

    WP-PDI-5's change probe reads this to learn which versions' text is current
    without reading any text. A valid object with no passage rows appears here
    and contributes nothing when its passages are read.
    """
    return _guarded_current(
        principal_id,
        project_id,
        drive_id=None,
        item_id=None,
        selected_only=selected_only,
        passage_rows=False,
    )


def guarded_current_passages(
    principal_id: str,
    project_id: str | None,
    *,
    drive_id: str | None = None,
    item_id: str | None = None,
    selected_only: bool = True,
) -> Select[Any]:
    """The query-time guarded current-passage select (no order, no limit).

    One project, or (`project_id=None`, WP-PDI-4's semantic index reader) every
    project of the Principal. Each row is a passage of a `valid` object in the
    current CONTENT projection whose exact eTag is the active INDEX head's live,
    unconflicted observation of a `current` item, of a project whose CONTENT kind
    is enabled, with no producer or operator withholding, and (WP-PDI-4) a
    native-written object's binding still verified (`_native_binding_holds`).
    Every guard is in the statement itself, independent of any projection rebuild
    or index cleanup.
    """
    return _guarded_current(
        principal_id,
        project_id,
        drive_id=drive_id,
        item_id=item_id,
        selected_only=selected_only,
        passage_rows=True,
    )


def _guarded_current(
    principal_id: str,
    project_id: str | None,
    *,
    drive_id: str | None,
    item_id: str | None,
    selected_only: bool,
    passage_rows: bool,
) -> Select[Any]:
    cc, ob, p, s, o, i, h = (
        content_current,
        content_objects,
        passages,
        states,
        observations,
        items,
        heads,
    )
    context = capture_context(principal_id)
    enabled = (
        select(kind_states.c.project_id)
        .where(
            matching_partition_criterion(kind_states, cc),
            kind_states.c.project_id == cc.c.project_id,
            kind_states.c.kind == PublicationKind.CONTENT.value,
            kind_states.c.enabled.is_(True),
        )
        .exists()
    )
    conditions: list[ColumnElement[bool]] = [
        partition_criterion(cc, context),
        enabled,
        s.c.status == ObjectStatus.VALID.value,
        h.c.kind == PublicationKind.INDEX.value,
        o.c.item_kind == "file",
        o.c.match_status == LIVE,
        o.c.etag_conflict.is_(False),
        i.c.presence == Presence.CURRENT.value,
        i.c.last_seen_admission_id == o.c.admission_id,
        ~_withheld_object(ob),
        _native_binding_holds(ob),
    ]
    if project_id is not None:
        conditions.append(cc.c.project_id == project_id)
    if selected_only:
        conditions.append(cc.c.selected.is_(True))
    if drive_id is not None:
        conditions.append(cc.c.drive_id == drive_id)
    if item_id is not None:
        conditions.append(cc.c.item_id == item_id)
    version_columns = (
        cc.c.project_id,
        cc.c.drive_id,
        cc.c.item_id,
        cc.c.library_side,
        cc.c.source_etag,
        cc.c.version_key,
        cc.c.extraction_profile,
        cc.c.extractor_version,
        cc.c.coverage,
        cc.c.selected,
        cc.c.content_publication_id,
        ob.c.source_sha256,
        ob.c.inspected_units,
        ob.c.total_units,
        ob.c.source_verified_utc,
        ob.c.source_web_url,
    )
    passage_columns = (
        p.c.ordinal,
        p.c.locator,
        p.c.text,
        p.c.extraction_method,
        p.c.coverage.label("passage_coverage"),
    )
    columns = (*version_columns, *passage_columns) if passage_rows else version_columns
    joined = cc.join(
        ob,
        and_(
            matching_partition_criterion(cc, ob),
            ob.c.project_id == cc.c.project_id,
            ob.c.version_key == cc.c.version_key,
        ),
    )
    if passage_rows:
        joined = joined.join(
            p,
            and_(
                matching_partition_criterion(ob, p),
                p.c.project_id == ob.c.project_id,
                p.c.version_key == ob.c.version_key,
            ),
        )
    return (
        select(*columns, h.c.active_publication_id.label("index_head"))
        .select_from(
            joined.join(
                s,
                and_(
                    matching_partition_criterion(ob, s),
                    s.c.project_id == ob.c.project_id,
                    s.c.version_key == ob.c.version_key,
                ),
            )
            .join(
                h,
                and_(
                    matching_partition_criterion(cc, h),
                    h.c.project_id == cc.c.project_id,
                ),
            )
            .join(
                o,
                and_(
                    matching_partition_criterion(cc, o),
                    o.c.project_id == cc.c.project_id,
                    o.c.admission_id == h.c.active_admission_id,
                    o.c.drive_id == ob.c.drive_id,
                    o.c.item_id == ob.c.item_id,
                    o.c.source_etag == ob.c.source_etag,
                ),
            )
            .join(
                i,
                and_(
                    matching_partition_criterion(o, i),
                    i.c.project_id == o.c.project_id,
                    i.c.drive_id == o.c.drive_id,
                    i.c.item_id == o.c.item_id,
                ),
            )
        )
        .where(*conditions)
    )

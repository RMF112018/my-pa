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

from sqlalchemy import ColumnElement, Table, and_, bindparam, case, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_documents.catalog import (
    ActivationOutcome,
    AdmissionRecord,
    AdmissionState,
    CoverageCounts,
    Head,
    KindState,
    PointerRef,
    PointerState,
    Registration,
    ValidatedGeneration,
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
    project_document_admissions,
    project_document_current,
    project_document_enrichment_rows,
    project_document_heads,
    project_document_items,
    project_document_kind_states,
    project_document_observations,
    project_document_registrations,
    projects,
)

__all__ = ["SqlProjectDocumentStore"]

registrations = project_document_registrations
kind_states = project_document_kind_states
admissions = project_document_admissions
heads = project_document_heads
observations = project_document_observations
items = project_document_items
enrichment = project_document_enrichment_rows
current = project_document_current

#: Rows per insert statement.
_BATCH: Final = 1000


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
            self._connection.execute(
                pg_insert(kind_states)
                .values(
                    principal_bound_values(
                        {
                            "project_id": registration.project_id,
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
                        {"project_id": registration.project_id, "kind": kind.value},
                        heads,
                        context,
                    )
                )
                .on_conflict_do_nothing(constraint="project_document_heads_pkey")
            )

    def set_enabled(
        self,
        principal_id: str,
        project_id: str,
        kind: PublicationKind,
        enabled: bool,
        now: datetime,
    ) -> bool:
        result = self._connection.execute(
            update(kind_states)
            .where(
                self._mine(kind_states, principal_id, project_id), kind_states.c.kind == kind.value
            )
            .values(enabled=enabled, updated_at=now)
        )
        return result.rowcount == 1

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
                        "dependency_publication_id": (
                            envelope.dependencies[0] if envelope.dependencies else None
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
    ) -> ActivationOutcome:
        """Promote one admission to the head of its kind (module docstring)."""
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
        joined = and_(
            matching_partition_criterion(o, e),
            e.c.project_id == o.c.project_id,
            e.c.admission_id == literal(enrichment_id),
            e.c.drive_id == o.c.drive_id,
            e.c.item_id == o.c.item_id,
            e.c.current_join.in_([c.value for c in CONTENT_CATEGORIES]),
            e.c.current_join_index_admission_id == o.c.admission_id,
        )
        eligible = e.c.admission_id.is_not(None)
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
                e.c.admission_id,
                case((eligible, literal(enrichment_publication)), else_=None),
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
            .select_from(
                o.join(
                    i,
                    and_(
                        matching_partition_criterion(o, i),
                        i.c.project_id == o.c.project_id,
                        i.c.drive_id == o.c.drive_id,
                        i.c.item_id == o.c.item_id,
                    ),
                ).outerjoin(e, joined)
            )
            .where(
                self._mine(o, principal_id, project_id),
                o.c.admission_id == index_id,
                o.c.item_kind == "file",
                o.c.match_status == LIVE,
                o.c.etag_conflict.is_(False),
                i.c.presence == Presence.CURRENT.value,
                i.c.last_seen_admission_id == o.c.admission_id,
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

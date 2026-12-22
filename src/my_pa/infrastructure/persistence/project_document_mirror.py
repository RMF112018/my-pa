"""Persistence of the project-document NAS mirror (WP-PDI-9, revision 2f7152aa90da).

Two classes over one connection (one transaction):

* `SqlProjectDocumentMirror` -- the read port the eight project-document reads
  use (`contracts.ports.ProjectDocumentMirrorRepository`, PDI-PLAT-24). It
  never opens, lists or reads a file: an item's availability comes from its
  recorded binding, and only an enabled root counts as registered.
* `SqlProjectDocumentMirrorStore` -- the registration, receipt, observation and
  binding writes of the reconciliation (`application.project_document_mirror`).

`UnregisteredProjectDocumentMirror` stays for compositions with no database (the
FAST test world): no project is mirrored there.

Every statement is partitioned as the WP-PDI-1 catalog's are: reads and
updates through `partition_criterion` (the inherited `_mine`, which also names
the project), joins through `matching_partition_criterion`, inserts through
`principal_bound_values`.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import and_, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row

from my_pa.contracts.ports import ProjectDocumentMirrorRepository
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.mirror import (
    BindingStatus,
    MirrorBinding,
    MirrorCoverage,
)
from my_pa.domain.project_documents.mirror_sync import (
    BINDING_METHOD,
    Decision,
    LocalFile,
    LocalState,
    Receipt,
    ReceiptRow,
    RootKind,
    RootRecord,
    RootState,
    SourceItem,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    project_document_admissions,
    project_document_current,
    project_document_heads,
    project_document_mirror_bindings,
    project_document_mirror_observations,
    project_document_mirror_receipt_rows,
    project_document_mirror_root_states,
    project_document_mirror_roots,
)

__all__ = [
    "SqlProjectDocumentMirror",
    "SqlProjectDocumentMirrorStore",
    "UnregisteredProjectDocumentMirror",
]

roots = project_document_mirror_roots
root_states = project_document_mirror_root_states
receipt_rows = project_document_mirror_receipt_rows
observations = project_document_mirror_observations
bindings = project_document_mirror_bindings
current = project_document_current
heads = project_document_heads
admissions = project_document_admissions

_BATCH: Final = 1000
#: The binding columns a pass compares to decide whether a row changed.
_DECIDED: Final = (
    "status",
    "reason",
    "source_etag",
    "source_path",
    "index_admission_id",
    "mirror_path",
    "local_version",
    "sha256",
    "quickxorhash",
    "receipt_etag",
    "receipt_hash",
    "receipt_sha256",
)
#: The WP-PDI-3 summary: which statuses each legacy count covers.
#: The registration fields that change what a root means (review M2).
_DECISIVE: Final = (
    "root_kind",
    "library_side",
    "library_name",
    "workspace_id",
    "mirror_root",
    "library_subroot",
    "receipt_dir",
    "source_prefix",
    "exclusions",
)

_SUMMARY_EXCLUDED: Final = frozenset(
    {
        BindingStatus.VERIFIED.value,
        BindingStatus.CONFLICT.value,
        BindingStatus.MISSING_LOCAL.value,
        BindingStatus.REVOKED.value,
    }
)


def _batches[T](rows: Sequence[T]) -> Iterable[Sequence[T]]:
    for start in range(0, len(rows), _BATCH):
        yield rows[start : start + _BATCH]


def _root(row: Row[Any]) -> RootRecord:
    return RootRecord(
        project_id=row.project_id,
        drive_id=row.drive_id,
        library_side=row.library_side,
        library_name=row.library_name,
        workspace_id=row.workspace_id,
        mirror_root=row.mirror_root,
        library_subroot=row.library_subroot,
        receipt_dir=row.receipt_dir,
        source_prefix=row.source_prefix,
        exclusions=tuple(row.exclusions),
        policy_version=row.policy_version,
        enabled=row.enabled,
        registry_sha256=row.registry_sha256,
        registered_at=row.registered_at,
        updated_at=row.updated_at,
        disabled_at=row.disabled_at,
        kind=RootKind(row.root_kind),
    )


def _state(row: Row[Any]) -> RootState:
    return RootState(
        receipt_state=row.receipt_state,
        receipt_code=row.receipt_code,
        receipt_version=row.receipt_version,
        receipt_sha256=row.receipt_sha256,
        receipt_generated_utc=row.receipt_generated_utc,
        receipt_listed=row.receipt_listed,
        receipt_matched=row.receipt_matched,
        receipt_prefix_dropped=row.receipt_prefix_dropped,
        receipt_observed_at=row.receipt_observed_at,
        enumeration_complete=row.enumeration_complete,
        local_files=row.local_files,
        local_unmapped=row.local_unmapped,
        local_pending_hash=row.local_pending_hash,
        prefix_evidence=dict(row.prefix_evidence),
        counts=dict(row.counts),
        reconciled_index_admission_id=row.reconciled_index_admission_id,
        last_pass_at=row.last_pass_at,
        last_reconciled_at=row.last_reconciled_at,
        failure_code=row.failure_code,
    )


class UnregisteredProjectDocumentMirror(ProjectDocumentMirrorRepository):
    """No project is mirrored (a composition without the mirror tables)."""

    def mirror_registered(self, principal_id: str, project_id: str) -> bool:
        return False

    def mirror_binding(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> MirrorBinding | None:
        return None

    def mirror_coverage(self, principal_id: str, project_id: str) -> MirrorCoverage | None:
        return None


class SqlProjectDocumentMirrorStore(SqlProjectDocumentStore):
    """Registration and reconciliation writes over one connection, partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)

    # --- registration ---------------------------------------------------------

    def roots(
        self, principal_id: str, project_id: str | None = None, *, enabled_only: bool = False
    ) -> list[RootRecord]:
        """The Principal's roots (of one project), ordered by project and drive."""
        if project_id is not None:
            criterion = self._mine(roots, principal_id, project_id)
        else:
            criterion = partition_criterion(roots, capture_context(principal_id))
        statement = select(roots).where(criterion)
        if enabled_only:
            statement = statement.where(roots.c.enabled.is_(True))
        rows = self._connection.execute(
            statement.order_by(roots.c.project_id, roots.c.drive_id)
        ).all()
        return [_root(row) for row in rows]

    def upsert_root(self, principal_id: str, record: RootRecord, now: datetime) -> bool:
        """Insert a disabled root, or refresh an existing one; the stored switch.

        A refresh that changes nothing decisive keeps the switch and the evidence.
        A refresh that changes what the root means (workspace, mirror root,
        subroot, receipt dir, source prefix, exclusions, library) disables it,
        revokes its bindings and forgets its state, receipt rows and observations,
        in this one transaction: evidence gathered under the old registration is
        never carried to the new one.
        """
        context = capture_context(principal_id)
        values: dict[str, object] = {
            "project_id": record.project_id,
            "drive_id": record.drive_id,
            "library_side": record.library_side,
            "library_name": record.library_name,
            "workspace_id": record.workspace_id,
            "mirror_root": record.mirror_root,
            "library_subroot": record.library_subroot,
            "receipt_dir": record.receipt_dir,
            "source_prefix": record.source_prefix,
            "exclusions": list(record.exclusions),
            "policy_version": record.policy_version,
            "enabled": False,
            "registry_sha256": record.registry_sha256,
            "root_kind": record.kind.value,
            "registered_at": now,
            "updated_at": now,
            "disabled_at": None,
        }
        mine = and_(
            self._mine(roots, principal_id, record.project_id),
            roots.c.drive_id == record.drive_id,
        )
        old = self._connection.execute(select(roots).where(mine).with_for_update()).first()
        if old is None:
            self._connection.execute(
                pg_insert(roots).values(principal_bound_values(values, roots, context))
            )
            self._fresh_state(principal_id, record.project_id, record.drive_id, now)
            return False
        decisive = any(old._mapping[key] != values[key] for key in _DECISIVE)
        refreshed = {
            key: value
            for key, value in values.items()
            if key not in ("project_id", "drive_id", "registered_at", "enabled", "disabled_at")
        }
        if not decisive:
            self._connection.execute(update(roots).where(mine).values(**refreshed))
            return bool(old.enabled)
        self._connection.execute(
            update(roots).where(mine).values(**refreshed, enabled=False, disabled_at=now)
        )
        self._revoke(principal_id, record.project_id, record.drive_id, "root_reregistered", now)
        for table in (observations, receipt_rows, root_states):
            self._connection.execute(
                delete(table).where(
                    self._mine(table, principal_id, record.project_id),
                    table.c.drive_id == record.drive_id,
                )
            )
        self._fresh_state(principal_id, record.project_id, record.drive_id, now)
        return False

    def _fresh_state(
        self, principal_id: str, project_id: str, drive_id: str, now: datetime
    ) -> None:
        state = pg_insert(root_states).values(
            principal_bound_values(
                {
                    "project_id": project_id,
                    "drive_id": drive_id,
                    "receipt_state": "absent",
                    "enumeration_complete": False,
                    "local_files": 0,
                    "local_unmapped": 0,
                    "local_pending_hash": 0,
                    "prefix_evidence": {},
                    "counts": {},
                    "updated_at": now,
                },
                root_states,
                capture_context(principal_id),
            )
        )
        self._connection.execute(
            state.on_conflict_do_nothing(constraint="project_document_mirror_root_states_pkey")
        )

    def _revoke(
        self, principal_id: str, project_id: str, drive_id: str, reason: str, now: datetime
    ) -> None:
        self._connection.execute(
            update(bindings)
            .where(
                self._mine(bindings, principal_id, project_id),
                bindings.c.drive_id == drive_id,
                bindings.c.status != BindingStatus.REVOKED.value,
            )
            .values(
                status=BindingStatus.REVOKED.value,
                reason=reason,
                decided_at=now,
                status_since=now,
            )
        )

    def set_root_enabled(
        self, principal_id: str, project_id: str, drive_id: str, *, enabled: bool, now: datetime
    ) -> bool:
        """Switch one root; disabling revokes its bindings in the same transaction."""
        changed = self._connection.execute(
            update(roots)
            .where(self._mine(roots, principal_id, project_id), roots.c.drive_id == drive_id)
            .values(enabled=enabled, updated_at=now, disabled_at=None if enabled else now)
        ).rowcount
        if changed and not enabled:
            self._revoke(principal_id, project_id, drive_id, "root_disabled", now)
        return bool(changed)

    def root_enabled_for_update(self, principal_id: str, project_id: str, drive_id: str) -> bool:
        """Whether the root is enabled, row-locked until this transaction ends."""
        row = self._connection.execute(
            select(roots.c.enabled)
            .where(self._mine(roots, principal_id, project_id), roots.c.drive_id == drive_id)
            .with_for_update()
        ).first()
        return bool(row is not None and row.enabled)

    def root_state(self, principal_id: str, project_id: str, drive_id: str) -> RootState | None:
        row = self._connection.execute(
            select(root_states).where(
                self._mine(root_states, principal_id, project_id),
                root_states.c.drive_id == drive_id,
            )
        ).first()
        return None if row is None else _state(row)

    def save_state(
        self, principal_id: str, project_id: str, drive_id: str, now: datetime, **fields: object
    ) -> None:
        self._connection.execute(
            update(root_states)
            .where(
                self._mine(root_states, principal_id, project_id),
                root_states.c.drive_id == drive_id,
            )
            .values(updated_at=now, **fields)
        )

    # --- receipts -------------------------------------------------------------

    def accept_receipt(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        receipt: Receipt,
        *,
        version: str,
        sha256: str,
        now: datetime,
    ) -> None:
        """Replace the root's receipt rows with an accepted complete receipt."""
        context = capture_context(principal_id)
        self._connection.execute(
            delete(receipt_rows).where(
                self._mine(receipt_rows, principal_id, project_id),
                receipt_rows.c.drive_id == drive_id,
            )
        )
        values = [
            principal_bound_values(
                {
                    "project_id": project_id,
                    "drive_id": drive_id,
                    "path": row.path,
                    "binding": row.binding,
                    "etag": row.etag,
                    "local_hash": row.local_hash,
                    "hash_algorithm": row.hash_algorithm,
                    "local_size": row.local_size,
                },
                receipt_rows,
                context,
            )
            for row in receipt.rows
        ]
        for batch in _batches(values):
            self._connection.execute(receipt_rows.insert(), list(batch))
        self.save_state(
            principal_id,
            project_id,
            drive_id,
            now,
            receipt_state="accepted",
            receipt_code=None,
            receipt_version=version,
            receipt_sha256=sha256,
            receipt_generated_utc=receipt.generated_utc,
            receipt_listed=receipt.listed_files,
            receipt_matched=receipt.matched_files,
            receipt_prefix_dropped=receipt.path_prefix_dropped,
            receipt_observed_at=now,
        )

    def receipt_rows(self, principal_id: str, project_id: str, drive_id: str) -> list[ReceiptRow]:
        rows = self._connection.execute(
            select(receipt_rows).where(
                self._mine(receipt_rows, principal_id, project_id),
                receipt_rows.c.drive_id == drive_id,
            )
        ).all()
        return [
            ReceiptRow(
                path=row.path,
                binding=row.binding,
                etag=row.etag,
                local_hash=row.local_hash,
                hash_algorithm=row.hash_algorithm,
                local_size=row.local_size,
            )
            for row in rows
        ]

    # --- observations ---------------------------------------------------------

    def observations(
        self, principal_id: str, project_id: str, drive_id: str
    ) -> dict[str, tuple[LocalFile, int, datetime]]:
        """`path -> (observation, mtime_ns, version_seen_at)`."""
        rows = self._connection.execute(
            select(observations).where(
                self._mine(observations, principal_id, project_id),
                observations.c.drive_id == drive_id,
            )
        ).all()
        return {
            row.path: (
                LocalFile(
                    path=row.path,
                    version=row.version,
                    size=row.size,
                    state=LocalState(row.state),
                    quickxorhash=row.quickxorhash,
                    sha256=row.sha256,
                    # A hashed file's hashing time; otherwise its last hash attempt
                    # (orders the unstable retries, oldest first).
                    observed_at=row.hashed_at if row.hashed_at is not None else row.updated_at,
                    reason=row.reason,
                ),
                row.mtime_ns,
                row.version_seen_at,
            )
            for row in rows
        }

    def put_observations(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        seen: Sequence[tuple[str, str, int, int, LocalState, str | None]],
        gone: Sequence[str],
        now: datetime,
    ) -> None:
        """Record new or changed files `(path, version, size, mtime_ns, state, reason)`.

        A changed version forgets the previous digests: bytes are never carried
        across a version.
        """
        context = capture_context(principal_id)
        if gone:
            for paths in _batches(list(gone)):
                self._connection.execute(
                    delete(observations).where(
                        self._mine(observations, principal_id, project_id),
                        observations.c.drive_id == drive_id,
                        observations.c.path.in_(list(paths)),
                    )
                )
        values = [
            principal_bound_values(
                {
                    "project_id": project_id,
                    "drive_id": drive_id,
                    "path": path,
                    "version": version,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "state": state.value,
                    "reason": reason,
                    "version_seen_at": now,
                    "sha256": None,
                    "quickxorhash": None,
                    "hashed_at": None,
                    "receipt_sha256": None,
                    "updated_at": now,
                },
                observations,
                context,
            )
            for path, version, size, mtime_ns, state, reason in seen
        ]
        for batch in _batches(values):
            statement = pg_insert(observations).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_update(
                    constraint="project_document_mirror_observations_pkey",
                    set_={
                        key: statement.excluded[key]
                        for key in values[0]
                        if key not in ("principal_id", "project_id", "drive_id", "path")
                    },
                )
            )

    def record_hash(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        path: str,
        *,
        version: str,
        state: LocalState,
        reason: str | None,
        sha256: str | None,
        quickxorhash: str | None,
        receipt_sha256: str | None,
        now: datetime,
    ) -> bool:
        """Record a hash attempt, only while the row still names the version read."""
        return bool(
            self._connection.execute(
                update(observations)
                .where(
                    self._mine(observations, principal_id, project_id),
                    observations.c.drive_id == drive_id,
                    observations.c.path == path,
                    observations.c.version == version,
                )
                .values(
                    state=state.value,
                    reason=reason,
                    sha256=sha256,
                    quickxorhash=quickxorhash,
                    hashed_at=now if state is LocalState.HASHED else None,
                    receipt_sha256=receipt_sha256,
                    updated_at=now,
                )
            ).rowcount
        )

    # --- sources and bindings -------------------------------------------------

    def index_head(self, principal_id: str, project_id: str) -> str | None:
        return self._connection.execute(
            select(heads.c.active_admission_id).where(
                self._mine(heads, principal_id, project_id),
                heads.c.kind == PublicationKind.INDEX.value,
            )
        ).scalar_one_or_none()

    def current_sources(
        self, principal_id: str, project_id: str, drive_id: str
    ) -> list[SourceItem]:
        """The live files of the active INDEX on one drive (the projection, head-pinned)."""
        head = self.index_head(principal_id, project_id)
        if head is None:
            return []
        rows = self._connection.execute(
            select(
                current.c.item_id,
                current.c.tree_path,
                current.c.source_etag,
                current.c.last_modified_utc,
                current.c.index_admission_id,
            ).where(
                self._mine(current, principal_id, project_id),
                current.c.drive_id == drive_id,
                current.c.index_admission_id == head,
            )
        ).all()
        return [
            SourceItem(
                drive_id=drive_id,
                item_id=row.item_id,
                tree_path=row.tree_path,
                source_etag=row.source_etag,
                last_modified_utc=row.last_modified_utc,
                index_admission_id=row.index_admission_id,
            )
            for row in rows
        ]

    def write_bindings(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        decisions: Sequence[Decision],
        *,
        receipt_sha256: str | None,
        now: datetime,
    ) -> Counter[str]:
        """Write the changed decisions; a bound item no longer decided is `revoked`.

        Returns how many rows were inserted, changed and revoked. Writes nothing
        (`skipped_disabled`) unless the root is still enabled, checked under a row
        lock in this transaction: a disable that landed during the pass is never
        overwritten by it.
        """
        if not self.root_enabled_for_update(principal_id, project_id, drive_id):
            return Counter({"skipped_disabled": 1})
        context = capture_context(principal_id)
        existing = {
            row.item_id: row
            for row in self._connection.execute(
                select(bindings).where(
                    self._mine(bindings, principal_id, project_id),
                    bindings.c.drive_id == drive_id,
                )
            ).all()
        }
        written: Counter[str] = Counter()
        upserts: list[dict[str, object]] = []
        for decision in decisions:
            values: dict[str, object] = {
                "project_id": project_id,
                "drive_id": drive_id,
                "item_id": decision.item_id,
                "status": decision.status.value,
                "reason": decision.reason,
                "source_etag": decision.source_etag,
                "source_path": decision.source_path,
                "index_admission_id": decision.index_admission_id,
                "mirror_path": decision.mirror_path,
                "local_version": decision.local_version,
                "sha256": decision.sha256,
                "quickxorhash": decision.quickxorhash,
                "receipt_etag": decision.receipt_etag,
                "receipt_hash": decision.receipt_hash,
                "receipt_sha256": receipt_sha256 if decision.receipt_etag is not None else None,
                "method": BINDING_METHOD,
                "decided_at": now,
                "status_since": now,
            }
            old = existing.get(decision.item_id)
            if old is not None:
                if all(old._mapping[key] == values[key] for key in _DECIDED):
                    continue
                if old.status == values["status"]:
                    values["status_since"] = old.status_since
                written["changed"] += 1
            else:
                written["inserted"] += 1
            upserts.append(principal_bound_values(values, bindings, context))
        for batch in _batches(upserts):
            statement = pg_insert(bindings).values(list(batch))
            self._connection.execute(
                statement.on_conflict_do_update(
                    constraint="project_document_mirror_bindings_pkey",
                    set_={
                        key: statement.excluded[key]
                        for key in upserts[0]
                        if key not in ("principal_id", "project_id", "drive_id", "item_id")
                    },
                )
            )
        decided = {decision.item_id for decision in decisions}
        gone = [
            item
            for item, row in existing.items()
            if item not in decided and row.status != BindingStatus.REVOKED.value
        ]
        for batch in _batches(gone):
            written["revoked"] += self._connection.execute(
                update(bindings)
                .where(
                    self._mine(bindings, principal_id, project_id),
                    bindings.c.drive_id == drive_id,
                    bindings.c.item_id.in_(list(batch)),
                )
                .values(
                    status=BindingStatus.REVOKED.value,
                    reason="source_not_current",
                    decided_at=now,
                    status_since=now,
                )
            ).rowcount
        return written

    def binding_counts(self, principal_id: str, project_id: str) -> dict[str, dict[str, int]]:
        """`drive_id -> status -> count` over the project's bindings."""
        rows = self._connection.execute(
            select(bindings.c.drive_id, bindings.c.status, func.count())
            .where(self._mine(bindings, principal_id, project_id))
            .group_by(bindings.c.drive_id, bindings.c.status)
        ).all()
        counts: dict[str, dict[str, int]] = defaultdict(dict)
        for drive, status, count in rows:
            counts[drive][status] = count
        return counts

    def index_libraries(self, principal_id: str, project_id: str) -> dict[str, str] | None:
        """`side -> drive_id` of the active INDEX generation, or `None` without one."""
        row = self._connection.execute(
            select(admissions.c.libraries)
            .select_from(
                heads.join(
                    admissions,
                    and_(
                        matching_partition_criterion(admissions, heads),
                        admissions.c.admission_id == heads.c.active_admission_id,
                    ),
                )
            )
            .where(
                self._mine(heads, principal_id, project_id),
                heads.c.kind == PublicationKind.INDEX.value,
            )
        ).first()
        if row is None:
            return None
        libraries: Mapping[str, Any] = row.libraries
        return {
            side: str(value.get("drive_id"))
            for side, value in libraries.items()
            if isinstance(value, Mapping)
        }


class SqlProjectDocumentMirror(SqlProjectDocumentMirrorStore, ProjectDocumentMirrorRepository):
    """The read port: registration, one item's binding, and coverage (PDI-PLAT-24)."""

    def mirror_registered(self, principal_id: str, project_id: str) -> bool:
        found = self._connection.execute(
            select(literal(1)).where(
                self._mine(roots, principal_id, project_id), roots.c.enabled.is_(True)
            )
        ).first()
        return found is not None

    def mirror_binding(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> MirrorBinding | None:
        joined = (
            bindings.join(
                roots,
                and_(
                    matching_partition_criterion(roots, bindings),
                    roots.c.project_id == bindings.c.project_id,
                    roots.c.drive_id == bindings.c.drive_id,
                ),
            )
            .outerjoin(
                observations,
                and_(
                    matching_partition_criterion(observations, bindings),
                    observations.c.project_id == bindings.c.project_id,
                    observations.c.drive_id == bindings.c.drive_id,
                    observations.c.path == bindings.c.mirror_path,
                ),
            )
            .outerjoin(
                root_states,
                and_(
                    matching_partition_criterion(root_states, bindings),
                    root_states.c.project_id == bindings.c.project_id,
                    root_states.c.drive_id == bindings.c.drive_id,
                ),
            )
            .outerjoin(
                heads,
                and_(
                    matching_partition_criterion(heads, bindings),
                    heads.c.project_id == bindings.c.project_id,
                    heads.c.kind == PublicationKind.INDEX.value,
                ),
            )
            .outerjoin(
                current,
                and_(
                    matching_partition_criterion(current, bindings),
                    current.c.project_id == bindings.c.project_id,
                    current.c.drive_id == bindings.c.drive_id,
                    current.c.item_id == bindings.c.item_id,
                    current.c.index_admission_id == heads.c.active_admission_id,
                ),
            )
        )
        row = self._connection.execute(
            select(
                bindings,
                roots.c.workspace_id,
                observations.c.version.label("observed_version"),
                observations.c.state.label("observed_state"),
                root_states.c.last_reconciled_at,
                current.c.source_etag.label("current_etag"),
            )
            .select_from(joined)
            .where(
                self._mine(bindings, principal_id, project_id),
                bindings.c.drive_id == drive_id,
                bindings.c.item_id == item_id,
                roots.c.enabled.is_(True),
            )
        ).first()
        if row is None:
            return None
        # Unchanged only while: the observation still names the bound version and
        # bytes, the item is live in the active INDEX at the bound eTag (a stale
        # `verified` row between passes is never served), and a pass has
        # reconciled since the binding was decided (state reset by re-registration
        # leaves no such pass).
        unchanged = (
            row.local_version is not None
            and row.observed_version == row.local_version
            and row.observed_state == LocalState.HASHED.value
            and row.current_etag is not None
            and row.current_etag == row.source_etag
            and row.last_reconciled_at is not None
            and row.last_reconciled_at >= row.decided_at
        )
        return MirrorBinding(
            status=BindingStatus(row.status),
            workspace_id=row.workspace_id,
            path=row.mirror_path or "",
            local_version=row.local_version or "",
            sha256=row.sha256,
            source_etag=row.source_etag,
            observed_utc=row.decided_at,
            unchanged_since_binding=unchanged,
        )

    def mirror_coverage(self, principal_id: str, project_id: str) -> MirrorCoverage | None:
        registered = self.roots(principal_id, project_id)
        if not any(root.enabled for root in registered):
            return None
        counts = self.binding_counts(principal_id, project_id)
        total: Counter[str] = Counter()
        libraries: list[dict[str, object]] = []
        last_sync: datetime | None = None
        for root in registered:
            state = self.root_state(principal_id, project_id, root.drive_id) or RootState()
            by_status = {status.value: 0 for status in BindingStatus}
            by_status.update(counts.get(root.drive_id, {}))
            if root.enabled:
                total.update(by_status)
                if state.receipt_generated_utc is not None and (
                    last_sync is None or state.receipt_generated_utc > last_sync
                ):
                    last_sync = state.receipt_generated_utc
            libraries.append(
                {
                    "drive_id": root.drive_id,
                    "library_side": root.library_side,
                    "library": root.library_name,
                    "enabled": root.enabled,
                    "by_status": dict(sorted(by_status.items())),
                    "receipt": {
                        "state": state.receipt_state,
                        "code": state.receipt_code,
                        "generated_utc": _iso(state.receipt_generated_utc),
                        "listed_files": state.receipt_listed,
                        "matched_files": state.receipt_matched,
                        "path_prefix_dropped": state.receipt_prefix_dropped,
                    },
                    "local": {
                        "observation_complete": state.enumeration_complete,
                        "files": state.local_files,
                        "unmapped": state.local_unmapped,
                        "pending_hash": state.local_pending_hash,
                    },
                    "prefix_evidence": dict(state.prefix_evidence),
                    "index_admission_id": state.reconciled_index_admission_id,
                    "last_pass_utc": _iso(state.last_pass_at),
                    "last_reconciled_utc": _iso(state.last_reconciled_at),
                    "failure_code": state.failure_code,
                }
            )
        index = self.index_libraries(principal_id, project_id)
        enabled_drives = {root.drive_id for root in registered if root.enabled}
        if index is None:
            missing: list[dict[str, object]] = [
                {"library_side": None, "drive_id": None, "reason": "index_not_admitted"}
            ]
        else:
            missing = [
                {"library_side": side, "drive_id": drive, "reason": "mirror_not_registered"}
                for side, drive in sorted(index.items())
                if drive not in enabled_drives
            ]
        verified = total[BindingStatus.VERIFIED.value]
        return MirrorCoverage(
            verified=verified,
            unbound=sum(n for status, n in total.items() if status not in _SUMMARY_EXCLUDED),
            conflicting=total[BindingStatus.CONFLICT.value],
            missing=total[BindingStatus.MISSING_LOCAL.value],
            last_sync_observed_utc=last_sync,
            by_status=dict(sorted(total.items())),
            libraries=tuple(libraries),
            missing_coverage=tuple(missing),
        )


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()

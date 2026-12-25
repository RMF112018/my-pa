"""The publication ledger on PostgreSQL (BWFP WP2; see `contracts/file_publications.py`).

Statements only: which change is due is the service's. Every statement composes
`_mine` (`partition_criterion`) or stamps `principal_bound_values`, except the
three admission totals, which must add up every Principal's use of the shared
disk and answer counts and sums only (`_everyone`).

Admissions and growth take one advisory lock, so two of them never both see the
same free space. Everything else takes the publication's row lock first, then
the admission lock if it needs it, so the two cannot wait on each other.
Nothing but an old status snapshot is deleted; the row triggers refuse what these
statements never ask.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, fields
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    Connection,
    Select,
    Table,
    and_,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.contracts.file_publications import (
    FilePublicationAttemptRecord,
    FilePublicationItemRecord,
    FilePublicationParentRecord,
    FilePublicationRecord,
    FilePublicationRepository,
    FilePublicationReservationRecord,
    FilePublicationSnapshotRecord,
    ObservedScope,
)
from my_pa.domain.files.publication_ledger import AttemptOutcome, Need
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.tables import (
    file_publication_attempts,
    file_publication_issuances,
    file_publication_items,
    file_publication_observers,
    file_publication_outbox,
    file_publication_parents,
    file_publication_reservations,
    file_publication_snapshots,
    file_publications,
)

__all__ = ["SqlFilePublicationRepository"]

#: What `pool_id` says on every reservation: there is one budget, so it is only a label.
_POOL: Final = "shared"
#: `pg_advisory_xact_lock` key, built as `file_workspace.workspace_lock_key` is.
_ADMISSION_LOCK: Final = int.from_bytes(
    hashlib.sha256(b"file-publication-admission").digest()[:8], byteorder="big", signed=True
)
_OPEN: Final = ("held", "retained")


def _record[RecordT](kind: type[RecordT], row: Mapping[str, Any]) -> RecordT:
    names = [field.name for field in fields(kind)]  # type: ignore[arg-type]
    return kind(**{name: row[name] for name in names})


def _mine(table: Table, principal_id: str, *criteria: Any) -> Any:  # noqa: ANN401
    return and_(partition_criterion(table, capture_context(principal_id)), *criteria)


class SqlFilePublicationRepository(FilePublicationRepository):
    def __init__(self, connection: Connection) -> None:
        self._connection: Final = connection

    def _all(self, statement: Select[Any]) -> Sequence[Any]:
        return self._connection.execute(statement).mappings().all()

    def _insert(self, table: Table, principal_id: str, rows: Sequence[dict[str, Any]]) -> None:
        if rows:
            context = capture_context(principal_id)
            bound = [principal_bound_values(row, table, context) for row in rows]
            self._connection.execute(pg_insert(table), bound)

    # ---- status pages ---------------------------------------------------------------

    def one_moment(self) -> None:
        self._connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    def drop_snapshots(self, principal_id: str, before: datetime) -> None:
        table = file_publication_snapshots
        self._connection.execute(
            delete(table).where(_mine(table, principal_id, table.c.taken_at < before))
        )

    def keep_snapshot(
        self,
        principal_id: str,
        snapshot: FilePublicationSnapshotRecord,
        *,
        before: datetime,
        most: int,
    ) -> None:
        table = file_publication_snapshots
        own = _mine(
            table,
            principal_id,
            table.c.publication_id == snapshot.publication_id,
            table.c.observer_ref.is_not_distinct_from(snapshot.observer_ref),
        )
        self._insert(
            table,
            principal_id,
            [
                {
                    "snapshot_id": snapshot.snapshot_id,
                    "publication_id": snapshot.publication_id,
                    "taken_at": snapshot.taken_at,
                    "seen": dict(snapshot.seen),
                    "observer_ref": snapshot.observer_ref,
                }
            ],
        )
        newest = (
            select(table.c.snapshot_id)
            .where(own)
            .order_by(table.c.taken_at.desc(), table.c.snapshot_id)
            .limit(most)
        )
        self._connection.execute(
            delete(table).where(
                own, or_(table.c.taken_at < before, table.c.snapshot_id.not_in(newest))
            )
        )

    def snapshot(
        self, principal_id: str, publication_id: str, snapshot_id: str
    ) -> FilePublicationSnapshotRecord | None:
        table = file_publication_snapshots
        rows = self._all(
            self._children(table, principal_id, publication_id).where(
                table.c.snapshot_id == snapshot_id
            )
        )
        return _record(FilePublicationSnapshotRecord, rows[0]) if rows else None

    # ---- observers ------------------------------------------------------------------

    def observers(self, principal_id: str, publication_id: str) -> tuple[str, ...]:
        rows = self._all(self._children(file_publication_observers, principal_id, publication_id))
        return tuple(sorted(row["observer_ref"] for row in rows))

    def observed(
        self,
        principal_id: str,
        observer_ref: str,
        scopes: Sequence[ObservedScope],
        *,
        settled_since: datetime,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[FilePublicationRecord, ...]:
        table, watched = file_publications, file_publication_observers
        within = [
            and_(
                table.c.workspace_id == scope.workspace_id,
                table.c.client_ref == scope.creator_ref,
                or_(
                    literal(scope.root) == "",
                    table.c.destination_root == scope.root,
                    func.starts_with(table.c.destination_root, f"{scope.root}/"),
                ),
            )
            for scope in scopes
        ]
        if not within:
            return ()
        order = tuple_(watched.c.began_at, watched.c.publication_id)
        criteria = [
            watched.c.observer_ref == observer_ref,
            or_(*within),
            or_(table.c.settled_at.is_(None), table.c.settled_at >= settled_since),
        ]
        if before is not None:
            criteria.append(order < tuple_(literal(before[0]), literal(before[1])))
        rows = self._all(
            select(table)
            .join(
                watched,
                and_(
                    watched.c.publication_id == table.c.publication_id,
                    matching_partition_criterion(watched, table),
                ),
            )
            .where(_mine(table, principal_id, *criteria))
            .order_by(watched.c.began_at.desc(), watched.c.publication_id.desc())
            .limit(limit)
        )
        return tuple(_record(FilePublicationRecord, row) for row in rows)

    # ---- admission ------------------------------------------------------------------

    def lock_admission(self) -> None:
        self._connection.execute(select(func.pg_advisory_xact_lock(_ADMISSION_LOCK))).scalar_one()

    def _everyone(self, statement: Select[Any]) -> Any:  # noqa: ANN401
        """A total over every Principal: counts and sums, never a row."""
        return self._connection.execute(statement)

    def live_counts(self, principal_id: str, client_ref: str, workspace_id: str) -> tuple[int, int]:
        table = file_publications
        own = _mine(
            table,
            principal_id,
            table.c.client_ref == client_ref,
            table.c.workspace_id == workspace_id,
        )
        row = self._everyone(
            select(func.count().filter(own), func.count()).where(table.c.settled_at.is_(None))
        ).one()
        return int(row[0]), int(row[1])

    def held(self) -> tuple[int, int]:
        table = file_publication_reservations
        size, inodes = func.sum(table.c.reserved_bytes), func.sum(table.c.reserved_inodes)
        row = self._everyone(
            select(func.coalesce(size, 0), func.coalesce(inodes, 0)).where(
                table.c.closed_at.is_(None)
            )
        ).one()
        return int(row[0]), int(row[1])

    def pending_decisions(self, principal_id: str, client_ref: str) -> tuple[int, int]:
        table = file_publication_reservations
        own = _mine(table, principal_id, table.c.client_ref == client_ref)
        row = self._everyone(
            select(func.count().filter(own), func.count()).where(
                table.c.closed_at.is_(None), table.c.kind == "pending"
            )
        ).one()
        return int(row[0]), int(row[1])

    def insert(
        self,
        publication: FilePublicationRecord,
        *,
        parents: Sequence[FilePublicationParentRecord],
        items: Sequence[FilePublicationItemRecord],
        needs: Sequence[Need],
        observers: Sequence[str] = (),
    ) -> None:
        header = asdict(publication)
        principal_id = header.pop("owner_principal_id")
        self._insert(file_publications, principal_id, [header])
        key = {"publication_id": publication.publication_id}
        for table, records in (
            (file_publication_parents, parents),
            (file_publication_items, items),
        ):
            self._insert(table, principal_id, [{**key, **asdict(record)} for record in records])
        self._insert(
            file_publication_reservations,
            principal_id,
            [self._reservation(publication, need) for need in needs],
        )
        self._insert(
            file_publication_observers,
            principal_id,
            [
                {**key, "observer_ref": observer, "began_at": publication.created_at}
                for observer in observers
            ],
        )

    @staticmethod
    def _reservation(publication: FilePublicationRecord, need: Need) -> dict[str, Any]:
        return {
            "publication_id": publication.publication_id,
            "client_ref": publication.client_ref,
            "subject": need.subject,
            "kind": need.kind.value,
            "pool_id": _POOL,
            "reserved_bytes": need.bytes,
            "reserved_inodes": need.inodes,
            "state": "held",
            "closed_at": None,
        }

    # ---- reads ----------------------------------------------------------------------

    def _publications(
        self,
        principal_id: str,
        *criteria: Any,  # noqa: ANN401
        limit: int = 1,
        lock: str | None = None,
    ) -> tuple[FilePublicationRecord, ...]:
        table = file_publications
        statement = (
            select(table)
            .where(_mine(table, principal_id, *criteria))
            .order_by(table.c.touched_at, table.c.publication_id)
            .limit(limit)
        )
        if lock is not None:
            statement = statement.with_for_update(skip_locked=lock == "skip")
        return tuple(_record(FilePublicationRecord, row) for row in self._all(statement))

    def get(
        self, principal_id: str, publication_id: str, *, for_update: bool = False
    ) -> FilePublicationRecord | None:
        found = self._publications(
            principal_id,
            file_publications.c.publication_id == publication_id,
            lock="wait" if for_update else None,
        )
        return found[0] if found else None

    def by_key(
        self, principal_id: str, client_ref: str, workspace_id: str, request_key: str
    ) -> FilePublicationRecord | None:
        table = file_publications
        found = self._publications(
            principal_id,
            table.c.client_ref == client_ref,
            table.c.workspace_id == workspace_id,
            table.c.request_key == request_key,
        )
        return found[0] if found else None

    def _children(self, table: Table, principal_id: str, publication_id: str) -> Select[Any]:
        return select(table).where(
            _mine(table, principal_id, table.c.publication_id == publication_id)
        )

    def items(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationItemRecord, ...]:
        rows = self._all(self._children(file_publication_items, principal_id, publication_id))
        # Sorted here: a database collation need not be the contract's byte order.
        found = (_record(FilePublicationItemRecord, row) for row in rows)
        return tuple(sorted(found, key=lambda item: item.item_id))

    def parents(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationParentRecord, ...]:
        rows = self._all(self._children(file_publication_parents, principal_id, publication_id))
        found = (_record(FilePublicationParentRecord, row) for row in rows)
        return tuple(sorted(found, key=lambda parent: parent.path))

    def attempts(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationAttemptRecord, ...]:
        table = file_publication_attempts
        rows = self._all(
            self._children(table, principal_id, publication_id).order_by(
                table.c.lease_fence, table.c.started_at, table.c.attempt_id
            )
        )
        return tuple(_record(FilePublicationAttemptRecord, row) for row in rows)

    def reservations(
        self, principal_id: str, publication_id: str
    ) -> tuple[FilePublicationReservationRecord, ...]:
        table = file_publication_reservations
        rows = self._all(
            self._children(table, principal_id, publication_id).order_by(
                table.c.subject, table.c.kind
            )
        )
        return tuple(_record(FilePublicationReservationRecord, row) for row in rows)

    def issuance(
        self, principal_id: str, publication_id: str, item_id: str, issuance_id: str
    ) -> tuple[str, int] | None:
        table = file_publication_issuances
        rows = self._all(
            self._children(table, principal_id, publication_id).where(
                table.c.item_id == item_id, table.c.issuance_id == issuance_id
            )
        )
        return (rows[0]["fingerprint"], rows[0]["issued_generation"]) if rows else None

    def origin(
        self,
        principal_id: str,
        *,
        staged_upload_id: str | None = None,
        pending_change_id: str | None = None,
    ) -> tuple[str, str] | None:
        table = file_publication_items
        if (staged_upload_id is None) is (pending_change_id is None):
            raise ValueError("name one staged upload or one pending change")
        named = (
            table.c.staged_upload_id == staged_upload_id
            if pending_change_id is None
            else table.c.pending_change_id == pending_change_id
        )
        rows = self._all(select(table).where(_mine(table, principal_id, named)))
        return (rows[0]["publication_id"], rows[0]["item_id"]) if rows else None

    def undelivered(self, principal_id: str, topic: str) -> tuple[str, ...]:
        table = file_publication_outbox
        rows = self._all(
            select(table)
            .where(
                _mine(table, principal_id, table.c.topic == topic, table.c.delivered_at.is_(None))
            )
            .order_by(table.c.created_at, table.c.publication_id)
        )
        return tuple(row["publication_id"] for row in rows)

    # ---- guarded writes ----------------------------------------------------------------

    def _change(self, table: Table, principal_id: str, *criteria: Any, **values: object) -> int:  # noqa: ANN401
        return self._connection.execute(
            update(table).where(_mine(table, principal_id, *criteria)).values(**values)
        ).rowcount

    def update(self, principal_id: str, publication_id: str, **values: object) -> None:
        table = file_publications
        self._change(
            table,
            principal_id,
            table.c.publication_id == publication_id,
            revision=table.c.revision + 1,
            **values,
        )

    def update_item(
        self, principal_id: str, publication_id: str, item_id: str, **values: object
    ) -> None:
        table = file_publication_items
        named = (table.c.publication_id == publication_id, table.c.item_id == item_id)
        self._change(table, principal_id, *named, **values)

    def update_parent(
        self, principal_id: str, publication_id: str, path: str, **values: object
    ) -> None:
        table = file_publication_parents
        named = (table.c.publication_id == publication_id, table.c.path == path)
        self._change(table, principal_id, *named, **values)

    def record_issuance(
        self,
        principal_id: str,
        publication_id: str,
        item_id: str,
        issuance_id: str,
        *,
        fingerprint: str,
        supplied_generation: int,
        issued_generation: int,
        disposition: str,
        now: datetime,
    ) -> None:
        row = {
            "publication_id": publication_id,
            "item_id": item_id,
            "issuance_id": issuance_id,
            "fingerprint": fingerprint,
            "supplied_generation": supplied_generation,
            "issued_generation": issued_generation,
            "disposition": disposition,
            "issued_at": now,
        }
        self._insert(file_publication_issuances, principal_id, [row])

    def insert_attempt(self, principal_id: str, attempt: FilePublicationAttemptRecord) -> None:
        self._insert(file_publication_attempts, principal_id, [asdict(attempt)])

    def settle_attempt(self, principal_id: str, attempt_id: str, **values: object) -> bool:
        table = file_publication_attempts
        open_attempt = (table.c.attempt_id == attempt_id, table.c.outcome.is_(None))
        return self._change(table, principal_id, *open_attempt, **values) == 1

    def finished(self, principal_id: str, attempt_ids: Sequence[str]) -> tuple[str, ...]:
        table = file_publication_attempts
        rows = self._all(
            select(table).where(
                _mine(
                    table,
                    principal_id,
                    table.c.attempt_id.in_(attempt_ids),
                    # An open attempt has none, which is not unequal either.
                    table.c.outcome != AttemptOutcome.INDETERMINATE.value,
                )
            )
        )
        return tuple(row["attempt_id"] for row in rows)

    def write_outbox(
        self, principal_id: str, publication_id: str, topic: str, now: datetime
    ) -> None:
        row = {"publication_id": publication_id, "topic": topic, "created_at": now}
        self._insert(file_publication_outbox, principal_id, [row])

    def deliver_outbox(
        self, principal_id: str, publication_id: str, topic: str, now: datetime
    ) -> bool:
        table = file_publication_outbox
        waiting = (
            table.c.publication_id == publication_id,
            table.c.topic == topic,
            table.c.delivered_at.is_(None),
        )
        return self._change(table, principal_id, *waiting, delivered_at=now) == 1

    def close_reservations(
        self,
        principal_id: str,
        publication_id: str,
        state: str,
        now: datetime,
        *,
        subject: str | None = None,
        kinds: Sequence[str] = (),
        was: str = "held",
    ) -> int:
        table = file_publication_reservations
        chosen = [table.c.publication_id == publication_id, table.c.state == was]
        if subject is not None:
            chosen.append(table.c.subject == subject)
        if kinds:
            chosen.append(table.c.kind.in_(kinds))
        closed = None if state in _OPEN else now
        return self._change(table, principal_id, *chosen, state=state, closed_at=closed)

    def grow_reservation(self, principal_id: str, publication_id: str, need: Need) -> None:
        publication = self.get(principal_id, publication_id)
        if publication is None:  # pragma: no cover - the caller holds its row lock
            raise ValueError("no such publication")
        table = file_publication_reservations
        row = principal_bound_values(
            self._reservation(publication, need), table, capture_context(principal_id)
        )
        statement = pg_insert(table).values(row)
        self._connection.execute(
            statement.on_conflict_do_update(
                constraint="file_publication_reservations_pkey",
                set_={
                    "reserved_bytes": func.greatest(table.c.reserved_bytes, need.bytes),
                    "reserved_inodes": func.greatest(table.c.reserved_inodes, need.inodes),
                },
                where=_mine(table, principal_id, table.c.state == "held"),
            )
        )

    # ---- workers --------------------------------------------------------------------

    def lock_claimable(
        self, principal_id: str, now: datetime, workspaces: Sequence[str] | None = None
    ) -> FilePublicationRecord | None:
        table = file_publications
        within = () if workspaces is None else (table.c.workspace_id.in_(workspaces),)
        found = self._publications(
            principal_id,
            *within,
            or_(
                table.c.state == "SEALED",
                and_(
                    table.c.state.in_(("APPLYING", "AWAITING_APPROVAL")),
                    or_(table.c.lease_expires_at.is_(None), table.c.lease_expires_at <= now),
                ),
            ),
            lock="skip",
        )
        return found[0] if found else None

    def unsettled(self, principal_id: str, workspace_id: str) -> tuple[str, ...]:
        table = file_publications
        rows = self._all(
            select(table)
            .where(
                _mine(
                    table,
                    principal_id,
                    table.c.workspace_id == workspace_id,
                    table.c.state.in_(("SEALED", "APPLYING", "AWAITING_APPROVAL")),
                )
            )
            .order_by(table.c.touched_at, table.c.publication_id)
        )
        return tuple(row["publication_id"] for row in rows)

    def lock_idle(
        self, principal_id: str, before: datetime, limit: int
    ) -> tuple[FilePublicationRecord, ...]:
        table = file_publications
        idle = (table.c.state == "OPEN", table.c.touched_at < before)
        return self._publications(principal_id, *idle, limit=limit, lock="skip")

    def lock_unreleased(
        self,
        principal_id: str,
        workspace_id: str,
        limit: int,
        *,
        after: FilePublicationRecord | None = None,
    ) -> tuple[FilePublicationRecord, ...]:
        table, held, items = (
            file_publications,
            file_publication_reservations,
            file_publication_items,
        )
        settled_item = exists().where(
            matching_partition_criterion(items, held),
            items.c.publication_id == held.c.publication_id,
            held.c.subject == "item:" + items.c.item_id,
            items.c.settled_at.is_not(None),
        )
        due = exists().where(
            matching_partition_criterion(held, table),
            held.c.publication_id == table.c.publication_id,
            held.c.state == "held",
            or_(table.c.settled_at.is_not(None), settled_item),
        )
        criteria = [table.c.workspace_id == workspace_id, due]
        if after is not None:
            place = tuple_(table.c.touched_at, table.c.publication_id)
            criteria.append(place > (after.touched_at, after.publication_id))
        return self._publications(principal_id, *criteria, limit=limit, lock="skip")

"""WP-PDI-14: `ProjectDocumentAssociationRepository`, the operator CLI's store.

Extends `SqlProjectDocumentReads` on one transaction's connection, so the CLI's
`status` and proposal pass read the catalog through the same guarded selects as
the reads. Writes are INSERTs only, stamped with `principal_bound_values`; the
table's triggers refuse anything else. Every SELECT composes
`partition_criterion` on the caller's capture context and names the project.
"""

from __future__ import annotations

import hashlib
from typing import Any, Final

from sqlalchemy import func, literal, select, tuple_
from sqlalchemy.engine import Connection

from my_pa.contracts.ports import ProjectDocumentAssociationRepository
from my_pa.domain.project_documents.association import (
    AssociationRecord,
    ProjectMarkers,
    ProposalInput,
)
from my_pa.domain.project_documents.catalog import PassageEvidence
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.project_document_associations import (
    associations,
    live_head,
    record_of,
    record_values,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.project_documents import current
from my_pa.infrastructure.persistence.tables import projects

__all__ = ["SqlProjectDocumentAssociations"]

_LOCK_DOMAIN: Final = b"my-pa-pdi-associations"


def _lock_key(principal_id: str, project_id: str) -> int:
    digest = hashlib.sha256(
        _LOCK_DOMAIN + b"\x00" + principal_id.encode() + b"\x00" + project_id.encode()
    ).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _strings(value: object) -> list[str]:
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, str)]
    return []


class SqlProjectDocumentAssociations(SqlProjectDocumentReads, ProjectDocumentAssociationRepository):
    """The association records of one transaction (append-only)."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)

    def lock_associations(self, principal_id: str, project_id: str) -> None:
        self._connection.execute(
            select(func.pg_advisory_xact_lock(_lock_key(principal_id, project_id)))
        )

    def append_association(self, principal_id: str, record: AssociationRecord) -> None:
        values = principal_bound_values(
            {**record_values(record), "recorded_at": func.now()},
            associations,
            capture_context(principal_id),
        )
        self._connection.execute(associations.insert().values(**values))

    def slot_head(self, principal_id: str, project_id: str, slot: str) -> AssociationRecord | None:
        row = self._connection.execute(
            select(associations).where(
                self._mine(associations, principal_id, project_id),
                associations.c.slot_key == slot,
                live_head(),
            )
        ).first()
        return None if row is None else record_of(row)

    def association_records(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None = None,
        item_id: str | None = None,
    ) -> list[AssociationRecord]:
        statement = select(associations).where(self._mine(associations, principal_id, project_id))
        if drive_id is not None:
            statement = statement.where(associations.c.drive_id == drive_id)
        if item_id is not None:
            statement = statement.where(associations.c.item_id == item_id)
        statement = statement.order_by(associations.c.recorded_at, associations.c.record_id)
        return [record_of(row) for row in self._connection.execute(statement)]

    def project_markers(self, principal_id: str) -> list[ProjectMarkers]:
        statement = principal_scoped(
            select(
                projects.c.project_id,
                projects.c.name,
                projects.c.aliases,
                projects.c.project_number,
                projects.c.address,
            ),
            projects,
            capture_context(principal_id),
        ).order_by(projects.c.project_id)
        found: list[ProjectMarkers] = []
        for row in self._connection.execute(statement):
            markers = [row.name, *_strings(row.aliases), row.project_number, row.address]
            found.append(
                ProjectMarkers(
                    project_id=row.project_id,
                    markers=tuple(marker for marker in markers if isinstance(marker, str)),
                )
            )
        return found

    def proposal_inputs(
        self,
        principal_id: str,
        project_id: str,
        *,
        after: tuple[str, str] | None,
        limit: int,
        passages_per_item: int,
    ) -> list[ProposalInput]:
        statement: Any = select(
            current.c.drive_id,
            current.c.item_id,
            current.c.source_etag,
            current.c.item_name,
            current.c.tree_path,
        ).where(*self._current_guard(principal_id, project_id))
        if after is not None:
            statement = statement.where(
                tuple_(current.c.drive_id, current.c.item_id)
                > tuple_(literal(after[0]), literal(after[1]))
            )
        statement = statement.order_by(current.c.drive_id, current.c.item_id).limit(limit)
        found: list[ProposalInput] = []
        for row in self._connection.execute(statement):
            passages = self.current_passages(
                principal_id,
                project_id,
                drive_id=row.drive_id,
                item_id=row.item_id,
                limit=passages_per_item,
            )
            found.append(
                ProposalInput(
                    drive_id=row.drive_id,
                    item_id=row.item_id,
                    source_etag=row.source_etag,
                    name=row.item_name,
                    path=row.tree_path,
                    passages=tuple(
                        (passage.locator, passage.text)
                        for passage in passages
                        if passage.source_etag == row.source_etag
                    ),
                    version_key=next(
                        (
                            passage.version_key
                            for passage in passages
                            if passage.source_etag == row.source_etag
                        ),
                        None,
                    ),
                )
            )
        return found

    def current_item_passages(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, limit: int
    ) -> list[PassageEvidence]:
        return self.current_passages(
            principal_id, project_id, drive_id=drive_id, item_id=item_id, limit=limit
        )

"""Persistence for WP-SUS-1 standup list snapshots: insert-only snapshots and items.

One `Connection` (one transaction) per store. Every statement is partitioned
through `principal_scope`: reads through `principal_scoped`, inserts through
`principal_bound_values`. A snapshot and its items are written together and never
updated or deleted here; the digest's UNIQUE makes a second write of the same
export a no-op (`record` answers `None`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy import func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row

from my_pa.contracts.ports import MeetingMatchCandidate
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.standup_list import (
    PARSER_VERSION,
    NewSnapshot,
    SnapshotSummary,
    StandupItem,
    StandupStatus,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    meeting_transcripts,
    standup_items,
    standup_list_snapshots,
)

__all__ = ["SqlStandupSnapshotStore"]

snapshots = standup_list_snapshots
items = standup_items

#: Rows per insert statement.
_BATCH: Final = 500


def _summary(row: Row[Any]) -> SnapshotSummary:
    return SnapshotSummary(
        snapshot_id=row.snapshot_id,
        list_name=row.list_name,
        sha256=row.sha256,
        meeting_id=row.meeting_id,
        as_of_date=row.as_of_date,
        exported_at=row.exported_at,
        ingested_at=row.ingested_at,
        row_count=row.row_count,
        rows_rejected=row.rows_rejected,
        parse_warnings=row.parse_warnings,
    )


class SqlStandupSnapshotStore:
    """The snapshot tables over one connection, partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def has_digest(self, principal_id: str, sha256: str) -> bool:
        """Whether the Principal already holds a snapshot of these bytes."""
        row = self._connection.execute(
            principal_scoped(
                select(snapshots.c.snapshot_id), snapshots, capture_context(principal_id)
            ).where(snapshots.c.sha256 == sha256)
        ).first()
        return row is not None

    def transcript_meetings(self, principal_id: str, workspace_id: str, folder: str) -> set[str]:
        """The Meetings whose current transcript was attached from a file in `folder`."""
        t = meeting_transcripts
        prefix = folder.rstrip("/") + "/"
        rows = self._connection.execute(
            principal_scoped(select(t.c.meeting_id), t, capture_context(principal_id)).where(
                t.c.is_current,
                t.c.workspace_id == workspace_id,
                func.left(t.c.path, len(prefix)) == prefix,
                func.strpos(func.substr(t.c.path, len(prefix) + 1), "/") == 0,
            )
        ).all()
        return {str(row.meeting_id) for row in rows}

    def match_candidates(self, principal_id: str) -> Sequence[MeetingMatchCandidate]:
        """Every Meeting of the Principal, as the transcript backfill matches folders."""
        return SqlMeetingRepository(self._connection).list_match_candidates(principal_id)

    def record(self, principal_id: str, snapshot: NewSnapshot) -> str | None:
        """Write one snapshot and its items; `None` when the digest is already held."""
        context = capture_context(principal_id)
        parsed = snapshot.parsed
        snapshot_id = issue_identifier(IdKind.STANDUP_LIST_SNAPSHOT)
        values = principal_bound_values(
            {
                "snapshot_id": snapshot_id,
                "list_name": snapshot.list_name,
                "sha256": snapshot.sha256,
                "size_bytes": snapshot.size_bytes,
                "workspace_id": snapshot.workspace_id,
                "path": snapshot.path,
                "meeting_id": snapshot.meeting_id,
                "meeting_link": snapshot.meeting_link,
                "as_of_date": snapshot.as_of_date,
                "exported_at": snapshot.exported_at,
                "ingested_at": snapshot.ingested_at,
                "parser_version": PARSER_VERSION,
                "row_count": len(parsed.items),
                "rows_rejected": parsed.rows_rejected,
                "parse_warnings": len(parsed.warnings),
                "warning_codes": list(parsed.warning_codes),
            },
            snapshots,
            context,
        )
        written = self._connection.execute(
            pg_insert(snapshots)
            .values(values)
            .on_conflict_do_nothing(constraint="one_standup_snapshot_per_digest_and_principal")
            .returning(snapshots.c.snapshot_id)
        ).first()
        if written is None:
            return None
        rows = [
            principal_bound_values(
                {
                    "snapshot_id": snapshot_id,
                    "item_key": item.item_key,
                    "row_no": item.row_no,
                    "status": item.status.value,
                    "status_label": item.status_label,
                    "title": item.title,
                    "team_member": item.team_member,
                    "project_label": item.project_label,
                    "due_date": item.due_date,
                    "latest_update": item.latest_update,
                    "blocker": item.blocker,
                    "raised_date": item.raised_date,
                    "closed_date": item.closed_date,
                    "completion_requested_by": item.completion_requested_by,
                    "completion_requested_on": item.completion_requested_on,
                    "completion_approved_by": item.completion_approved_by,
                    "source": item.source,
                    "modified_at": item.modified_at,
                },
                items,
                context,
            )
            for item in parsed.items
        ]
        for start in range(0, len(rows), _BATCH):
            self._connection.execute(insert(items), rows[start : start + _BATCH])
        return snapshot_id

    def snapshots(self, principal_id: str, list_name: str) -> list[SnapshotSummary]:
        """The list's snapshots, newest first (as-of date, export instant, id)."""
        rows = self._connection.execute(
            principal_scoped(select(snapshots), snapshots, capture_context(principal_id))
            .where(snapshots.c.list_name == list_name)
            .order_by(
                snapshots.c.as_of_date.desc(),
                snapshots.c.exported_at.desc(),
                snapshots.c.snapshot_id.desc(),
            )
        ).all()
        return [_summary(row) for row in rows]

    def list_names(self, principal_id: str) -> list[str]:
        """Every list the Principal holds a snapshot of, sorted."""
        rows = self._connection.execute(
            principal_scoped(
                select(snapshots.c.list_name).distinct(), snapshots, capture_context(principal_id)
            ).order_by(snapshots.c.list_name)
        ).all()
        return [str(row.list_name) for row in rows]

    def items(self, principal_id: str, snapshot_id: str) -> tuple[StandupItem, ...]:
        """One snapshot's items, in row order."""
        rows = self._connection.execute(
            principal_scoped(select(items), items, capture_context(principal_id))
            .where(items.c.snapshot_id == snapshot_id)
            .order_by(items.c.row_no, items.c.item_key)
        ).all()
        return tuple(
            StandupItem(
                item_key=row.item_key,
                row_no=row.row_no,
                status=StandupStatus(row.status),
                status_label=row.status_label,
                title=row.title,
                team_member=row.team_member,
                project_label=row.project_label,
                due_date=row.due_date,
                latest_update=row.latest_update,
                blocker=row.blocker,
                raised_date=row.raised_date,
                closed_date=row.closed_date,
                completion_requested_by=row.completion_requested_by,
                completion_requested_on=row.completion_requested_on,
                completion_approved_by=row.completion_approved_by,
                source=row.source,
                modified_at=row.modified_at,
            )
            for row in rows
        )

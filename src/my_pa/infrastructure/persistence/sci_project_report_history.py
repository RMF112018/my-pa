"""SCI-WP02: the stored history the project-reports as-known-at adapter reads.

ADR-025 decision 7. This is the **historical** read, deliberately separate from
the current reads (`project_report_reads.py`, `project_reports_reads.py`): it
names the derivations table `project_report_derivations` itself, superseded
derivations included, because an as-known-at answer needs the whole chain.
The current reads still reach derivations only through
`project_report_current_derivations`; nothing here is imported by them, and
`tests/architecture/test_project_report_reads_use_current_derivations.py`
registers this module as the one historical reader.

Read-only: four SELECTs (the Project's sources by their binding revisions;
those sources' revisions; their snapshots with the lifecycle first-seen time;
their derivations), and no INSERT, UPDATE or DELETE. Selection by cutoff is
the pure `my_pa.domain.sci_sources.asknown`; nothing here filters by time.

The partition is reached through the guard: every SELECT composes `_mine`
over `partition_criterion`, and the lifecycle join `matching_partition_criterion`.
Nothing here writes or logs.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import ColumnElement, Table, and_, select
from sqlalchemy.engine import Connection

from my_pa.domain.project_reports.model import BindingState, DerivationState
from my_pa.domain.sci_sources.asknown import (
    BindingRevisionFact,
    DerivationFact,
    SnapshotHistory,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
)
from my_pa.infrastructure.persistence.tables import (
    ingest_snapshots,
    project_report_binding_revisions,
    project_report_derivations,
    project_report_snapshots,
)

__all__ = ["SqlProjectReportHistory"]


def _mine(table: Table, principal_id: str) -> ColumnElement[bool]:
    return partition_criterion(table, capture_context(principal_id))


class SqlProjectReportHistory:
    """The project-report history of one Project, over a caller's `Connection`."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def snapshot_histories(self, principal_id: str, *, project_id: str) -> list[SnapshotHistory]:
        """Every snapshot of every source ever bound to `project_id`, with its history."""
        revisions_table = project_report_binding_revisions
        sources = sorted(
            self._connection.execute(
                select(revisions_table.c.ingest_source_id)
                .where(
                    _mine(revisions_table, principal_id),
                    revisions_table.c.project_id == project_id,
                )
                .distinct()
            ).scalars()
        )
        if not sources:
            return []
        revisions: defaultdict[str, list[BindingRevisionFact]] = defaultdict(list)
        for row in self._connection.execute(
            select(
                revisions_table.c.ingest_source_id,
                revisions_table.c.binding_revision_id,
                revisions_table.c.supersedes_revision_id,
                revisions_table.c.recorded_at,
                revisions_table.c.project_id,
                revisions_table.c.state,
            ).where(
                _mine(revisions_table, principal_id),
                revisions_table.c.ingest_source_id.in_(sources),
            )
        ):
            revisions[row.ingest_source_id].append(
                BindingRevisionFact(
                    binding_revision_id=row.binding_revision_id,
                    supersedes_revision_id=row.supersedes_revision_id,
                    recorded_at=row.recorded_at,
                    project_id=row.project_id,
                    state=BindingState(row.state),
                )
            )
        heads = project_report_snapshots
        snapshots = self._connection.execute(
            select(heads.c.snapshot_id, heads.c.ingest_source_id, ingest_snapshots.c.first_seen_at)
            .select_from(
                heads.outerjoin(
                    ingest_snapshots,
                    and_(
                        matching_partition_criterion(heads, ingest_snapshots),
                        ingest_snapshots.c.snapshot_id == heads.c.snapshot_id,
                    ),
                )
            )
            .where(_mine(heads, principal_id), heads.c.ingest_source_id.in_(sources))
            .order_by(heads.c.snapshot_id)
        ).all()
        if not snapshots:
            return []
        table = project_report_derivations
        derivations: defaultdict[str, list[DerivationFact]] = defaultdict(list)
        for row in self._connection.execute(
            select(
                table.c.snapshot_id,
                table.c.derivation_id,
                table.c.supersedes_derivation_id,
                table.c.derived_at,
                table.c.binding_revision_id,
                table.c.project_id,
                table.c.state,
            ).where(
                _mine(table, principal_id),
                table.c.snapshot_id.in_([row.snapshot_id for row in snapshots]),
            )
        ):
            derivations[row.snapshot_id].append(
                DerivationFact(
                    derivation_id=row.derivation_id,
                    supersedes_derivation_id=row.supersedes_derivation_id,
                    derived_at=row.derived_at,
                    binding_revision_id=row.binding_revision_id,
                    project_id=row.project_id,
                    state=DerivationState(row.state),
                )
            )
        return [
            SnapshotHistory(
                snapshot_id=row.snapshot_id,
                ingest_source_id=row.ingest_source_id,
                first_seen_at=row.first_seen_at,
                derivations=tuple(derivations[row.snapshot_id]),
                binding_revisions=tuple(revisions[row.ingest_source_id]),
            )
            for row in snapshots
        ]

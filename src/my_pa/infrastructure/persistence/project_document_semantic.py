"""Persistence of the PDI passage semantic index state (WP-PDI-4, revision 5d8b1f3a6c92).

`SqlProjectDocumentSemanticStore` extends `SqlProjectDocumentStore` (for the
native registration and ownership reads) on one transaction's connection. It
writes only `project_document_semantic_states`; the vectors are rows of the
shared `embedding_chunks` index, written by the WP-LMR-1 sweep through
`SqlChunkRepository`.

`semantic_coverage` counts, per project and through the PDI store's own
query-time guard (`guarded_current_passages`), the current eligible passages
(selected variant) and those with an indexed vector under the configured model
and the current passage index version. Live, never the stored snapshot, so a
version change, withholding or binding loss is reflected at once.

Every statement is partitioned: reads and updates through `partition_criterion`
(the inherited `_mine`), joins through `matching_partition_criterion`, inserts
through `principal_bound_values`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Text, and_, cast, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.sql import Subquery

from my_pa.domain.project_documents.semantic import SemanticCoverage, SemanticState
from my_pa.domain.search.semantic_sources import PASSAGE_INDEX_VERSION, SemanticSourceKind
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_documents import (
    SqlProjectDocumentStore,
    guarded_current_passages,
)
from my_pa.infrastructure.persistence.tables import (
    embedding_chunks,
    project_document_semantic_states,
)

__all__ = [
    "SqlProjectDocumentSemanticStore",
    "chunk_of_passage",
    "semantic_coverage",
    "semantic_state",
]

states = project_document_semantic_states
chunks = embedding_chunks

_KIND = SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE.value


def chunk_of_passage(inner: Subquery, *, model: str) -> ColumnElement[bool]:
    """Join predicate: `chunks` holds a row of `inner`'s passage under `model`.

    `inner` is a subquery of `guarded_current_passages` (which carries
    `project_id`, `version_key` and `ordinal`); the source id is the domain's
    `passage_source_id`, the version the current passage index version.
    """
    return and_(
        chunks.c.source_kind == _KIND,
        chunks.c.source_id
        == func.concat(
            inner.c.project_id, ":", inner.c.version_key, ":", cast(inner.c.ordinal, Text)
        ),
        chunks.c.source_version == literal(PASSAGE_INDEX_VERSION),
        chunks.c.model == model,
    )


def semantic_coverage(
    connection: Any,  # noqa: ANN401 - a SQLAlchemy Connection
    principal_id: str,
    project_id: str,
    *,
    model: str,
) -> SemanticCoverage:
    """Current eligible passages of one project, and how many are indexed (live)."""
    context = capture_context(principal_id)
    inner = guarded_current_passages(principal_id, project_id, selected_only=True).subquery()
    indexed = (
        select(chunks.c.chunk_no)
        .where(
            partition_criterion(chunks, context),
            chunk_of_passage(inner, model=model),
        )
        .exists()
    )
    row = connection.execute(
        select(
            func.count(),
            func.count().filter(indexed),
        )
        .select_from(inner)
        .where(func.length(func.btrim(inner.c.text)) > 0)
    ).one()
    return SemanticCoverage(eligible=int(row[0]), indexed=int(row[1]))


def semantic_state(
    connection: Any,  # noqa: ANN401 - a SQLAlchemy Connection
    principal_id: str,
    project_id: str,
) -> SemanticState | None:
    """The project's stored semantic index state, if an operator ever enabled it."""
    row = connection.execute(
        select(states).where(
            partition_criterion(states, capture_context(principal_id)),
            states.c.project_id == project_id,
        )
    ).first()
    if row is None:
        return None
    return SemanticState(
        project_id=row.project_id,
        enabled=row.enabled,
        enabled_at=row.enabled_at,
        passes=row.passes,
        failures=row.failures,
        last_pass_at=row.last_pass_at,
        last_outcome=row.last_outcome,
        last_success_at=row.last_success_at,
        model=row.model,
        runtime_version=row.runtime_version,
        index_version=row.index_version,
        eligible_passages=row.eligible_passages,
        indexed_passages=row.indexed_passages,
    )


class SqlProjectDocumentSemanticStore(SqlProjectDocumentStore):
    """The semantic index state over one transaction's connection."""

    def enabled_projects(self, principal_id: str) -> list[str]:
        rows = self._connection.execute(
            select(states.c.project_id)
            .where(
                partition_criterion(states, capture_context(principal_id)),
                states.c.enabled.is_(True),
            )
            .order_by(states.c.project_id)
        ).all()
        return [row.project_id for row in rows]

    def known_projects(self, principal_id: str) -> list[str]:
        rows = self._connection.execute(
            select(states.c.project_id)
            .where(partition_criterion(states, capture_context(principal_id)))
            .order_by(states.c.project_id)
        ).all()
        return [row.project_id for row in rows]

    def set_semantic_enabled(
        self, principal_id: str, project_id: str, enabled: bool, now: datetime
    ) -> None:
        values = principal_bound_values(
            {
                "project_id": project_id,
                "enabled": enabled,
                "enabled_at": now,
                "passes": 0,
                "failures": 0,
                "updated_at": now,
            },
            states,
            capture_context(principal_id),
        )
        self._connection.execute(
            pg_insert(states)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[states.c.principal_id, states.c.project_id],
                set_={"enabled": enabled, "enabled_at": now, "updated_at": now},
            )
        )

    def semantic_state(self, principal_id: str, project_id: str) -> SemanticState | None:
        return semantic_state(self._connection, principal_id, project_id)

    def purge_semantic(self, principal_id: str, project_id: str) -> tuple[int, int]:
        """Delete one project's passage chunk rows (every model) and its state row.

        Returns `(chunk rows, state rows)` deleted. The caller refuses while the
        project is enabled and holds the pass lock.
        """
        context = capture_context(principal_id)
        removed = self._connection.execute(
            delete(chunks).where(
                partition_criterion(chunks, context),
                chunks.c.source_kind == _KIND,
                chunks.c.source_id.startswith(f"{project_id}:", autoescape=True),
            )
        ).rowcount
        dropped = self._connection.execute(
            delete(states).where(
                partition_criterion(states, context), states.c.project_id == project_id
            )
        ).rowcount
        return removed, dropped

    def semantic_coverage(
        self, principal_id: str, project_id: str, *, model: str
    ) -> SemanticCoverage:
        return semantic_coverage(self._connection, principal_id, project_id, model=model)

    def record_pass(
        self,
        principal_id: str,
        project_id: str,
        *,
        outcome: str,
        failed: bool,
        model: str,
        runtime_version: str | None,
        coverage: SemanticCoverage | None,
        now: datetime,
    ) -> None:
        """One pass's outcome for one enabled project (counts are the live coverage).

        Without `coverage` (WP-PDI-13: a pass that failed before measuring it)
        only the failure is written: the model, runtime and index version stay
        those of the pass that measured the stored counts, so the row never
        pairs a new model's identity with an older model's counts.
        """
        changes: dict[str, Any] = {
            "passes": states.c.passes + 1,
            "failures": states.c.failures + 1 if failed else literal(0),
            "last_pass_at": now,
            "last_outcome": outcome,
            "updated_at": now,
        }
        if coverage is not None:
            changes["model"] = model
            changes["index_version"] = PASSAGE_INDEX_VERSION
            changes["eligible_passages"] = coverage.eligible
            changes["indexed_passages"] = min(coverage.indexed, coverage.eligible)
            if runtime_version is not None:
                changes["runtime_version"] = runtime_version[:128]
        if not failed:
            changes["last_success_at"] = now
        self._connection.execute(
            update(states)
            .where(self._mine(states, principal_id, project_id), states.c.enabled.is_(True))
            .values(**changes)
        )

"""`MeetingPrepRepository` over the general unit of work's connection (PREPLOOP WP2/WP3).

The prep plans, runs, items and the extraction ledger, plus the evidence
existence check a submit makes. Every SELECT composes `principal_scoped` over
the table it reads, every INSERT `principal_bound_values`; the three evidence
tables refuse UPDATE and DELETE, and the one DELETE here (expired `gave_up`
ledger rows) reaches the partition through `partition_criterion`. The ledger's one row per
key changes only through its own INSERT's `ON CONFLICT DO UPDATE` (the conflict
target includes `principal_id`, so an attempt can only reach its own
partition's row): a failure counts an attempt, a success replaces an incomplete
row. Nothing here commits: the caller owns the transaction.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from sqlalchemy import Column, Connection, Row, Table, case, delete, insert, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.contracts.ports import (
    MeetingPrepRepository,
    PrepExtractionRecord,
    PrepItemRecord,
    PrepPlanRecord,
    PrepRunRecord,
)
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    captures,
    communication_messages,
    knowledge_assertions,
    meetings,
    prep_extractions,
    prep_items,
    prep_plans,
    prep_runs,
    project_constraints,
    project_report_records,
)

__all__ = ["SqlMeetingPrepRepository"]

#: Each my-pa evidence kind and the id column of the table its records live in.
_EVIDENCE_COLUMNS: Final[Mapping[str, tuple[Table, str]]] = MappingProxyType(
    {
        "communication_message": (communication_messages, "message_id"),
        "meeting": (meetings, "meeting_id"),
        "capture": (captures, "capture_id"),
        "constraint": (project_constraints, "constraint_id"),
        "knowledge_assertion": (knowledge_assertions, "assertion_id"),
        "project_report": (project_report_records, "record_id"),
    }
)

#: The ledger's key: one row per (record version, model, prompt, extractor).
_EXTRACTION_KEY: Final = "one_prep_extraction_per_record_version_and_extractor_key"


def _scoped(columns: Sequence[Column[Any]], table: Table, principal_id: str) -> Any:  # noqa: ANN401
    return principal_scoped(select(*columns), table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, table, capture_context(principal_id))


def _plan(row: Row[Any]) -> PrepPlanRecord:
    terms = row.refine_terms if isinstance(row.refine_terms, list) else []
    return PrepPlanRecord(
        plan_id=row.plan_id,
        meeting_id=row.meeting_id,
        version_number=row.version_number,
        plan_rule=row.plan_rule,
        content_sha256=row.content_sha256,
        plan_document=dict(row.plan_document),
        refine_terms=tuple(str(term) for term in terms),
        created_at=row.created_at,
    )


def _run(row: Row[Any]) -> PrepRunRecord:
    return PrepRunRecord(
        run_id=row.run_id,
        meeting_id=row.meeting_id,
        prep_platform=row.prep_platform,
        writer_ref=row.writer_ref,
        plan_id=row.plan_id,
        plan_version=row.plan_version,
        item_rule=row.item_rule,
        render_rule=row.render_rule,
        content_sha256=row.content_sha256,
        prep_version_id=row.prep_version_id,
        item_count=row.item_count,
        created_at=row.created_at,
        brief_sha256=row.brief_sha256,
    )


def _item(row: Row[Any]) -> PrepItemRecord:
    return PrepItemRecord(
        item_id=row.item_id,
        run_id=row.run_id,
        ordinal=row.ordinal,
        kind=row.kind,
        title=row.title,
        rationale=row.rationale,
        expected_discussion=row.expected_discussion,
        evidence=tuple(dict(entry) for entry in row.evidence),
    )


def _extraction(row: Row[Any]) -> PrepExtractionRecord:
    return PrepExtractionRecord(
        extraction_id=row.extraction_id,
        meeting_id=row.meeting_id,
        source=row.source,
        source_version_id=row.source_version_id,
        source_sha256=row.source_sha256,
        model=row.model,
        prompt_version=row.prompt_version,
        runtime_version=row.runtime_version,
        extractor_version=row.extractor_version,
        items=tuple(dict(entry) for entry in row.items),
        chunk_count=row.chunk_count,
        bad_output_chunks=row.bad_output_chunks,
        unlocated_items=row.unlocated_items,
        truncated=row.truncated,
        created_at=row.created_at,
        state=row.state,
        attempts=row.attempts,
        failure_reason=row.failure_reason,
        updated_at=row.updated_at,
    )


def _extraction_values(record: PrepExtractionRecord) -> dict[str, object]:
    return {
        "extraction_id": record.extraction_id,
        "meeting_id": record.meeting_id,
        "source": record.source,
        "source_version_id": record.source_version_id,
        "source_sha256": record.source_sha256,
        "model": record.model,
        "prompt_version": record.prompt_version,
        "runtime_version": record.runtime_version,
        "extractor_version": record.extractor_version,
        "items": [dict(entry) for entry in record.items],
        "chunk_count": record.chunk_count,
        "bad_output_chunks": record.bad_output_chunks,
        "unlocated_items": record.unlocated_items,
        "truncated": record.truncated,
        "created_at": record.created_at,
        "state": record.state,
        "attempts": record.attempts,
        "failure_reason": record.failure_reason,
        "updated_at": record.updated_at or record.created_at,
    }


#: The columns an attempt rewrites on its key's row (never the id, key or `created_at`).
_ATTEMPT_COLUMNS: Final = (
    "meeting_id",
    "source_sha256",
    "runtime_version",
    "items",
    "chunk_count",
    "bad_output_chunks",
    "unlocated_items",
    "truncated",
    "failure_reason",
    "updated_at",
)


class SqlMeetingPrepRepository(MeetingPrepRepository):
    """`MeetingPrepRepository` on one transaction's connection."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- plans -------------------------------------------------------------

    def latest_plan(self, principal_id: str, meeting_id: str) -> PrepPlanRecord | None:
        row = self._connection.execute(
            _scoped(list(prep_plans.c), prep_plans, principal_id)
            .where(prep_plans.c.meeting_id == meeting_id)
            .order_by(prep_plans.c.version_number.desc())
            .limit(1)
        ).first()
        return None if row is None else _plan(row)

    def read_plan(
        self, principal_id: str, plan_id: str, version_number: int | None = None
    ) -> PrepPlanRecord | None:
        statement = _scoped(list(prep_plans.c), prep_plans, principal_id).where(
            prep_plans.c.plan_id == plan_id
        )
        if version_number is not None:
            statement = statement.where(prep_plans.c.version_number == version_number)
        row = self._connection.execute(
            statement.order_by(prep_plans.c.version_number.desc()).limit(1)
        ).first()
        return None if row is None else _plan(row)

    def insert_plan(self, principal_id: str, record: PrepPlanRecord) -> None:
        self._connection.execute(
            insert(prep_plans).values(
                _bound(
                    prep_plans,
                    principal_id,
                    {
                        "plan_id": record.plan_id,
                        "version_number": record.version_number,
                        "meeting_id": record.meeting_id,
                        "plan_rule": record.plan_rule,
                        "content_sha256": record.content_sha256,
                        "plan_document": dict(record.plan_document),
                        "refine_terms": list(record.refine_terms),
                        "created_at": record.created_at,
                    },
                )
            )
        )

    # --- runs --------------------------------------------------------------

    def run_by_content(
        self, principal_id: str, meeting_id: str, content_sha256: str
    ) -> PrepRunRecord | None:
        row = self._connection.execute(
            _scoped(list(prep_runs.c), prep_runs, principal_id).where(
                prep_runs.c.meeting_id == meeting_id,
                prep_runs.c.content_sha256 == content_sha256,
            )
        ).first()
        return None if row is None else _run(row)

    def insert_run(
        self, principal_id: str, run: PrepRunRecord, items: Sequence[PrepItemRecord]
    ) -> None:
        self._connection.execute(
            insert(prep_runs).values(
                _bound(
                    prep_runs,
                    principal_id,
                    {
                        "run_id": run.run_id,
                        "meeting_id": run.meeting_id,
                        "prep_platform": run.prep_platform,
                        "writer_ref": run.writer_ref,
                        "plan_id": run.plan_id,
                        "plan_version": run.plan_version,
                        "item_rule": run.item_rule,
                        "render_rule": run.render_rule,
                        "content_sha256": run.content_sha256,
                        "prep_version_id": run.prep_version_id,
                        "item_count": run.item_count,
                        "created_at": run.created_at,
                        "brief_sha256": run.brief_sha256,
                    },
                )
            )
        )
        if items:
            self._connection.execute(
                insert(prep_items),
                [
                    _bound(
                        prep_items,
                        principal_id,
                        {
                            "item_id": item.item_id,
                            "run_id": item.run_id,
                            "ordinal": item.ordinal,
                            "kind": item.kind,
                            "title": item.title,
                            "rationale": item.rationale,
                            "expected_discussion": item.expected_discussion,
                            "evidence": [dict(entry) for entry in item.evidence],
                        },
                    )
                    for item in items
                ],
            )

    def list_runs(
        self, principal_id: str, meeting_id: str, *, limit: int
    ) -> tuple[PrepRunRecord, ...]:
        rows = self._connection.execute(
            _scoped(list(prep_runs.c), prep_runs, principal_id)
            .where(prep_runs.c.meeting_id == meeting_id)
            .order_by(prep_runs.c.created_at.desc(), prep_runs.c.run_id.desc())
            .limit(limit)
        ).all()
        return tuple(_run(row) for row in rows)

    def list_items(self, principal_id: str, run_ids: Sequence[str]) -> tuple[PrepItemRecord, ...]:
        if not run_ids:
            return ()
        rows = self._connection.execute(
            _scoped(list(prep_items.c), prep_items, principal_id)
            .where(prep_items.c.run_id.in_(list(run_ids)))
            .order_by(prep_items.c.run_id, prep_items.c.ordinal)
        ).all()
        return tuple(_item(row) for row in rows)

    # --- evidence ----------------------------------------------------------

    def existing_records(
        self, principal_id: str, kind: str, record_ids: Sequence[str]
    ) -> frozenset[str]:
        if not record_ids:
            return frozenset()
        table, column = _EVIDENCE_COLUMNS[kind]
        id_column = table.c[column]
        rows = self._connection.execute(
            _scoped([id_column], table, principal_id).where(id_column.in_(list(record_ids)))
        ).all()
        return frozenset(str(row[0]) for row in rows)

    # --- the extraction ledger ---------------------------------------------

    def extractions(
        self,
        principal_id: str,
        versions: Sequence[tuple[str, str]],
        *,
        model: str,
        prompt_version: str,
        extractor_version: str,
    ) -> dict[tuple[str, str], PrepExtractionRecord]:
        if not versions:
            return {}
        rows = self._connection.execute(
            _scoped(list(prep_extractions.c), prep_extractions, principal_id).where(
                tuple_(prep_extractions.c.source, prep_extractions.c.source_version_id).in_(
                    [tuple(version) for version in versions]
                ),
                prep_extractions.c.model == model,
                prep_extractions.c.prompt_version == prompt_version,
                prep_extractions.c.extractor_version == extractor_version,
            )
        ).all()
        return {(row.source, row.source_version_id): _extraction(row) for row in rows}

    def insert_extraction(self, principal_id: str, record: PrepExtractionRecord) -> bool:
        statement = pg_insert(prep_extractions).values(
            _bound(prep_extractions, principal_id, _extraction_values(record))
        )
        excluded = statement.excluded
        stored = self._connection.execute(
            statement.on_conflict_do_update(
                constraint=_EXTRACTION_KEY,
                set_={
                    **{name: excluded[name] for name in _ATTEMPT_COLUMNS},
                    "state": excluded.state,
                    "attempts": prep_extractions.c.attempts + 1,
                },
                # A complete row is the cache; only an incomplete one is replaced.
                where=prep_extractions.c.state != "complete",
            ).returning(prep_extractions.c.extraction_id)
        ).first()
        return stored is not None

    def record_extraction_failure(
        self, principal_id: str, record: PrepExtractionRecord, *, max_attempts: int
    ) -> str | None:
        first = "gave_up" if max_attempts <= 1 else "failed"
        statement = pg_insert(prep_extractions).values(
            _bound(
                prep_extractions,
                principal_id,
                {**_extraction_values(record), "state": first, "attempts": 1, "items": []},
            )
        )
        excluded = statement.excluded
        attempts = prep_extractions.c.attempts + 1
        row = self._connection.execute(
            statement.on_conflict_do_update(
                constraint=_EXTRACTION_KEY,
                set_={
                    **{name: excluded[name] for name in _ATTEMPT_COLUMNS},
                    "attempts": attempts,
                    "state": case((attempts >= max_attempts, "gave_up"), else_="failed"),
                },
                # Only a retried row counts on; complete and given-up rows stay.
                where=prep_extractions.c.state == "failed",
            ).returning(prep_extractions.c.state)
        ).first()
        return None if row is None else str(row[0])

    def clear_gave_up_extractions(self, principal_id: str, *, before: datetime) -> int:
        cleared = self._connection.execute(
            delete(prep_extractions).where(
                partition_criterion(prep_extractions, capture_context(principal_id)),
                prep_extractions.c.state == "gave_up",
                prep_extractions.c.updated_at < before,
            )
        )
        return int(cleared.rowcount or 0)

    def meeting_exists(self, principal_id: str, meeting_id: str) -> bool:
        row = self._connection.execute(
            _scoped([meetings.c.meeting_id], meetings, principal_id).where(
                meetings.c.meeting_id == meeting_id
            )
        ).first()
        return row is not None

    def meetings_starting(
        self, principal_id: str, *, start: datetime, until: datetime, limit: int
    ) -> tuple[str, ...]:
        rows = self._connection.execute(
            _scoped([meetings.c.meeting_id], meetings, principal_id)
            .where(
                meetings.c.start_at >= start,
                meetings.c.start_at < until,
                meetings.c.status != MeetingStatus.CANCELLED.value,
            )
            .order_by(meetings.c.start_at, meetings.c.meeting_id)
            .limit(limit)
        ).all()
        return tuple(str(row[0]) for row in rows)

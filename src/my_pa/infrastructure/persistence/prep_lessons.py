"""`PrepLessonRepository` over the general unit of work's connection (PREPLOOP WP5/WP6).

Gap searches, gap reports, lessons and lesson events. Every SELECT composes
`principal_scoped` over the table it reads (a join or correlated subquery also
matches the partition through `matching_partition_criterion`), every INSERT
`principal_bound_values`, and the one UPDATE (a lesson's state, compare-and-set
on its `revision`) reaches the partition through `partition_criterion`. Gap
searches, gap reports and events are only inserted; a lesson is inserted `ON
CONFLICT DO NOTHING` against the one-live-lesson-per-identity partial UNIQUE,
so two passes racing to create one lesson store exactly one. Nothing here
commits: the caller owns the transaction.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Row, Table, and_, exists, func, null, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DataError, IntegrityError

from my_pa.contracts.ports import (
    PrepGapReportRecord,
    PrepGapSearchRecord,
    PrepLessonApplication,
    PrepLessonEventRecord,
    PrepLessonRecord,
    PrepLessonRepository,
    PrepLessonRowRefused,
    PrepLessonRunRecord,
    PrepReviewRulingRecord,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    meeting_transcripts,
    meetings,
    prep_gap_reports,
    prep_gap_searches,
    prep_grades,
    prep_grading_failures,
    prep_lesson_events,
    prep_lessons,
    prep_plans,
    prep_review_rulings,
    prep_runs,
)

__all__ = ["SqlPrepLessonRepository"]


def _scoped(columns: Sequence[Any], table: Table, principal_id: str) -> Any:  # noqa: ANN401
    return principal_scoped(select(*columns), table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, table, capture_context(principal_id))


@contextmanager
def _refusable(connection: Connection) -> Iterator[None]:
    """One lesson write in its own savepoint (D-1).

    A CHECK (or a value the column refuses) rolls back only this savepoint and
    surfaces as `PrepLessonRowRefused` naming the constraint, so one poisoned
    row never aborts the whole pass's transaction.
    """
    try:
        with connection.begin_nested():
            yield
    except (IntegrityError, DataError) as error:
        diag = getattr(error.orig, "diag", None)
        raise PrepLessonRowRefused(getattr(diag, "constraint_name", None)) from None


def _lesson(row: Row[Any]) -> PrepLessonRecord:
    return PrepLessonRecord(
        lesson_id=row.lesson_id,
        identity_sha256=row.identity_sha256,
        scope=row.scope,
        scope_key=row.scope_key,
        kind=row.kind,
        payload=dict(row.payload),
        status=row.status,
        grade_ids=tuple(str(grade) for grade in row.grade_ids),
        evidence=tuple(dict(entry) for entry in row.evidence),
        confirmations=row.confirmations,
        revision=row.revision,
        created_at=row.created_at,
        last_confirmed_at=row.last_confirmed_at,
        expires_at=row.expires_at,
        activated_at=row.activated_at,
        reverted_at=row.reverted_at,
        ended_at=row.ended_at,
        end_reason=row.end_reason,
        held_grade_ids=tuple(str(grade) for grade in row.held_grade_ids),
        reverted_grade_ids=(
            None
            if row.reverted_grade_ids is None
            else tuple(str(grade) for grade in row.reverted_grade_ids)
        ),
    )


def _lesson_values(record: PrepLessonRecord) -> dict[str, object]:
    return {
        "status": record.status,
        "grade_ids": list(record.grade_ids),
        "evidence": [dict(entry) for entry in record.evidence],
        "confirmations": record.confirmations,
        "last_confirmed_at": record.last_confirmed_at,
        "expires_at": record.expires_at,
        "activated_at": record.activated_at,
        "reverted_at": record.reverted_at,
        "ended_at": record.ended_at,
        "end_reason": record.end_reason,
        "held_grade_ids": list(record.held_grade_ids),
        # SQL NULL, never JSON `null`: the CHECK pairs it with `reverted_at`.
        "reverted_grade_ids": (
            null() if record.reverted_grade_ids is None else list(record.reverted_grade_ids)
        ),
    }


class SqlPrepLessonRepository(PrepLessonRepository):
    """`PrepLessonRepository` on one transaction's connection."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- runs --------------------------------------------------------------

    def lesson_runs(
        self,
        principal_id: str,
        *,
        run_ids: Sequence[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        meeting_series_id: str | None = None,
        limit: int,
    ) -> tuple[PrepLessonRunRecord, ...]:
        statement = (
            _scoped(
                [
                    prep_runs.c.run_id,
                    prep_runs.c.meeting_id,
                    prep_runs.c.plan_id,
                    prep_runs.c.plan_version,
                    prep_runs.c.prep_platform,
                    prep_runs.c.created_at,
                    meetings.c.title,
                    meetings.c.start_at,
                    meetings.c.meeting_series_id,
                    meetings.c.project_id,
                    meeting_transcripts.c.transcript_id,
                ],
                prep_runs,
                principal_id,
            )
            .join(
                meetings,
                and_(
                    meetings.c.meeting_id == prep_runs.c.meeting_id,
                    matching_partition_criterion(meetings, prep_runs),
                ),
            )
            .join(
                meeting_transcripts,
                and_(
                    meeting_transcripts.c.meeting_id == prep_runs.c.meeting_id,
                    matching_partition_criterion(meeting_transcripts, prep_runs),
                    meeting_transcripts.c.is_current,
                ),
            )
            .where(
                exists(
                    select(prep_grades.c.grade_id).where(
                        prep_grades.c.run_id == prep_runs.c.run_id,
                        matching_partition_criterion(prep_grades, prep_runs),
                    )
                )
            )
            .order_by(meetings.c.start_at.desc(), prep_runs.c.run_id)
            .limit(limit)
        )
        if run_ids is not None:
            if not run_ids:
                return ()
            statement = statement.where(prep_runs.c.run_id.in_(list(run_ids)))
        if since is not None:
            statement = statement.where(meetings.c.start_at >= since)
        if until is not None:
            statement = statement.where(meetings.c.start_at < until)
        if meeting_series_id is not None:
            statement = statement.where(meetings.c.meeting_series_id == meeting_series_id)
        return tuple(
            PrepLessonRunRecord(
                run_id=row.run_id,
                meeting_id=row.meeting_id,
                meeting_title=row.title,
                meeting_start_at=row.start_at,
                meeting_series_id=row.meeting_series_id,
                project_id=row.project_id,
                project_number=None,
                transcript_id=row.transcript_id,
                plan_id=row.plan_id,
                plan_version=row.plan_version,
                prep_platform=row.prep_platform,
                run_created_at=row.created_at,
            )
            for row in self._connection.execute(statement).all()
        )

    def runs_with_grading_failures(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> frozenset[str]:
        if not run_ids:
            return frozenset()
        rows = self._connection.execute(
            _scoped([prep_grading_failures.c.run_id], prep_grading_failures, principal_id).where(
                prep_grading_failures.c.run_id.in_(list(run_ids))
            )
        ).all()
        return frozenset(row.run_id for row in rows)

    def rulings(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> dict[str, PrepReviewRulingRecord]:
        if not run_ids:
            return {}
        rows = self._connection.execute(
            _scoped(list(prep_review_rulings.c), prep_review_rulings, principal_id).where(
                prep_review_rulings.c.run_id.in_(list(run_ids))
            )
        ).all()
        return {
            row.run_id: PrepReviewRulingRecord(
                ruling_id=row.ruling_id,
                run_id=row.run_id,
                verdicts=tuple(dict(entry) for entry in row.verdicts),
                useful=row.useful,
                content_sha256=row.content_sha256,
                ruled_by=row.ruled_by,
                created_at=row.created_at,
            )
            for row in rows
        }

    # --- gap searches and reports -----------------------------------------

    def gap_searches(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> tuple[PrepGapSearchRecord, ...]:
        if not run_ids:
            return ()
        rows = self._connection.execute(
            _scoped(list(prep_gap_searches.c), prep_gap_searches, principal_id)
            .where(prep_gap_searches.c.run_id.in_(list(run_ids)))
            .order_by(prep_gap_searches.c.created_at, prep_gap_searches.c.search_id)
        ).all()
        return tuple(
            PrepGapSearchRecord(
                search_id=row.search_id,
                run_id=row.run_id,
                meeting_id=row.meeting_id,
                grades_key=row.grades_key,
                model=row.model,
                subjects=tuple(dict(entry) for entry in row.subjects),
                finds=tuple(dict(entry) for entry in row.finds),
                meeting_start_at=row.meeting_start_at,
                created_at=row.created_at,
            )
            for row in rows
        )

    def insert_gap_search(self, principal_id: str, record: PrepGapSearchRecord) -> bool:
        values: dict[str, object] = {
            "search_id": record.search_id,
            "run_id": record.run_id,
            "meeting_id": record.meeting_id,
            "grades_key": record.grades_key,
            "model": record.model,
            "subjects": [dict(entry) for entry in record.subjects],
            "finds": [dict(entry) for entry in record.finds],
            "meeting_start_at": record.meeting_start_at,
            "created_at": record.created_at,
        }
        stored = self._connection.execute(
            pg_insert(prep_gap_searches)
            .values(_bound(prep_gap_searches, principal_id, values))
            .on_conflict_do_nothing()
            .returning(prep_gap_searches.c.search_id)
        ).first()
        return stored is not None

    def gap_reports(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> tuple[PrepGapReportRecord, ...]:
        if not run_ids:
            return ()
        rows = self._connection.execute(
            _scoped(list(prep_gap_reports.c), prep_gap_reports, principal_id)
            .where(prep_gap_reports.c.run_id.in_(list(run_ids)))
            .order_by(prep_gap_reports.c.created_at, prep_gap_reports.c.report_id)
        ).all()
        return tuple(
            PrepGapReportRecord(
                report_id=row.report_id,
                run_id=row.run_id,
                writer_ref=row.writer_ref,
                platform=row.platform,
                content_sha256=row.content_sha256,
                finds=tuple(dict(entry) for entry in row.finds),
                created_at=row.created_at,
            )
            for row in rows
        )

    def insert_gap_report(self, principal_id: str, record: PrepGapReportRecord) -> bool:
        values: dict[str, object] = {
            "report_id": record.report_id,
            "run_id": record.run_id,
            "writer_ref": record.writer_ref,
            "platform": record.platform,
            "content_sha256": record.content_sha256,
            "finds": [dict(entry) for entry in record.finds],
            "created_at": record.created_at,
        }
        stored = self._connection.execute(
            pg_insert(prep_gap_reports)
            .values(_bound(prep_gap_reports, principal_id, values))
            .on_conflict_do_nothing()
            .returning(prep_gap_reports.c.report_id)
        ).first()
        return stored is not None

    # --- lessons -----------------------------------------------------------

    def lessons(
        self,
        principal_id: str,
        *,
        scopes: Sequence[tuple[str, str]] | None = None,
        statuses: Sequence[str] | None = None,
        identities: Sequence[str] | None = None,
        lesson_ids: Sequence[str] | None = None,
        limit: int,
    ) -> tuple[PrepLessonRecord, ...]:
        statement = (
            _scoped(list(prep_lessons.c), prep_lessons, principal_id)
            .order_by(prep_lessons.c.created_at, prep_lessons.c.lesson_id)
            .limit(limit)
        )
        for values, column in ((statuses, prep_lessons.c.status),):
            if values is not None:
                statement = statement.where(column.in_(list(values)))
        if identities is not None:
            if not identities:
                return ()
            statement = statement.where(prep_lessons.c.identity_sha256.in_(list(identities)))
        if lesson_ids is not None:
            if not lesson_ids:
                return ()
            statement = statement.where(prep_lessons.c.lesson_id.in_(list(lesson_ids)))
        if scopes is not None:
            if not scopes:
                return ()
            statement = statement.where(
                tuple_(prep_lessons.c.scope, prep_lessons.c.scope_key).in_(list(scopes))
            )
        return tuple(_lesson(row) for row in self._connection.execute(statement).all())

    def insert_lesson(self, principal_id: str, record: PrepLessonRecord) -> bool:
        values: dict[str, object] = {
            "lesson_id": record.lesson_id,
            "identity_sha256": record.identity_sha256,
            "scope": record.scope,
            "scope_key": record.scope_key,
            "kind": record.kind,
            "payload": dict(record.payload),
            "revision": record.revision,
            "created_at": record.created_at,
            **_lesson_values(record),
        }
        with _refusable(self._connection):
            stored = self._connection.execute(
                pg_insert(prep_lessons)
                .values(_bound(prep_lessons, principal_id, values))
                .on_conflict_do_nothing()
                .returning(prep_lessons.c.lesson_id)
            ).first()
        return stored is not None

    def update_lesson(
        self, principal_id: str, record: PrepLessonRecord, *, expected_revision: int
    ) -> bool:
        with _refusable(self._connection):
            result = self._connection.execute(
                update(prep_lessons)
                .where(
                    partition_criterion(prep_lessons, capture_context(principal_id)),
                    prep_lessons.c.lesson_id == record.lesson_id,
                    prep_lessons.c.revision == expected_revision,
                )
                .values(revision=expected_revision + 1, **_lesson_values(record))
            )
        return result.rowcount == 1

    def insert_lesson_event(self, principal_id: str, record: PrepLessonEventRecord) -> None:
        values: dict[str, object] = {
            "event_id": record.event_id,
            "lesson_id": record.lesson_id,
            "event": record.event,
            "reason": record.reason,
            "detail": dict(record.facts),
            "actor": record.actor,
            "created_at": record.created_at,
        }
        self._connection.execute(
            pg_insert(prep_lesson_events).values(_bound(prep_lesson_events, principal_id, values))
        )

    def lesson_events(
        self, principal_id: str, lesson_ids: Sequence[str], *, before: datetime | None = None
    ) -> tuple[PrepLessonEventRecord, ...]:
        if not lesson_ids:
            return ()
        statement = (
            _scoped(
                [
                    *(c for c in prep_lesson_events.c if c.name != "detail"),
                    prep_lesson_events.c["detail"].label("facts"),
                ],
                prep_lesson_events,
                principal_id,
            )
            .where(prep_lesson_events.c.lesson_id.in_(list(lesson_ids)))
            .order_by(prep_lesson_events.c.created_at, prep_lesson_events.c.event_id)
        )
        if before is not None:
            statement = statement.where(prep_lesson_events.c.created_at < before)
        return tuple(
            PrepLessonEventRecord(
                event_id=row.event_id,
                lesson_id=row.lesson_id,
                event=row.event,
                reason=row.reason,
                facts=dict(row.facts),
                actor=row.actor,
                created_at=row.created_at,
            )
            for row in self._connection.execute(statement).all()
        )

    def vetoed_identities(
        self, principal_id: str, *, before: datetime
    ) -> dict[str, frozenset[str]]:
        rows = self._connection.execute(
            _scoped(
                [prep_lessons.c.identity_sha256, prep_lessons.c.held_grade_ids],
                prep_lessons,
                principal_id,
            )
            .join(
                prep_lesson_events,
                and_(
                    prep_lesson_events.c.lesson_id == prep_lessons.c.lesson_id,
                    matching_partition_criterion(prep_lesson_events, prep_lessons),
                ),
            )
            .where(
                prep_lesson_events.c.event == "vetoed",
                prep_lesson_events.c.created_at < before,
            )
        ).all()
        found: dict[str, set[str]] = {}
        for row in rows:
            found.setdefault(row.identity_sha256, set()).update(str(g) for g in row.held_grade_ids)
        return {identity: frozenset(grades) for identity, grades in found.items()}

    def applied_runs(
        self, principal_id: str, *, limit: int
    ) -> dict[str, tuple[PrepLessonApplication, ...]]:
        applied = prep_plans.c.plan_document["lessons_applied"]
        rows = self._connection.execute(
            _scoped(
                [
                    prep_runs.c.run_id,
                    prep_plans.c.created_at.label("plan_created_at"),
                    applied.label("applied"),
                ],
                prep_runs,
                principal_id,
            )
            .join(
                prep_plans,
                and_(
                    prep_plans.c.plan_id == prep_runs.c.plan_id,
                    prep_plans.c.version_number == prep_runs.c.plan_version,
                    matching_partition_criterion(prep_plans, prep_runs),
                ),
            )
            .where(func.jsonb_array_length(applied) > 0)
            .order_by(prep_runs.c.created_at.desc(), prep_runs.c.run_id)
            .limit(limit)
        ).all()
        found: dict[str, list[PrepLessonApplication]] = {}
        for row in rows:
            for entry in row.applied if isinstance(row.applied, list) else []:
                lesson_id = entry.get("lesson_id") if isinstance(entry, dict) else None
                if isinstance(lesson_id, str):
                    found.setdefault(lesson_id, []).append(
                        PrepLessonApplication(row.run_id, row.plan_created_at)
                    )
        return {lesson_id: tuple(runs) for lesson_id, runs in found.items()}

"""`PrepReviewRepository` over the general unit of work's connection (PREPLOOP WP4).

Grades, reviewer leases, operator rulings and the local grading step's counted
failures. Every SELECT composes `principal_scoped` over the table it reads (a
join also matches `principal_id` on the joined table), every INSERT
`principal_bound_values`, and the two UPDATEs (a lease's state) reach the
partition through `partition_criterion`. Grades and rulings are only inserted
(`ON CONFLICT DO NOTHING` against their UNIQUEs, so a concurrent duplicate stores
nothing and the caller re-reads); a lease is inserted the same way against its
two partial UNIQUEs (one active lease per run, one per writer), which is what
makes two sessions racing for one run end with exactly one lease. Nothing here
commits: the caller owns the transaction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    Column,
    Connection,
    Row,
    Table,
    and_,
    case,
    delete,
    exists,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert

from my_pa.contracts.ports import (
    PrepGradeRecord,
    PrepGradingFailureRecord,
    PrepReviewCandidate,
    PrepReviewLeaseRecord,
    PrepReviewRepository,
    PrepReviewRulingRecord,
)
from my_pa.domain.meeting.prep_review import REVIEWER_PLATFORMS
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    meeting_prep_versions,
    meeting_transcripts,
    meetings,
    prep_grades,
    prep_grading_failures,
    prep_review_leases,
    prep_review_rulings,
    prep_runs,
)

__all__ = ["SqlPrepReviewRepository"]

_FAILURE_KEY: Final = "one_prep_grading_failure_per_ledger_key"


def _scoped(columns: Sequence[Any], table: Table, principal_id: str) -> Any:  # noqa: ANN401
    return principal_scoped(select(*columns), table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, values: dict[str, object]) -> dict[str, object]:
    return principal_bound_values(values, table, capture_context(principal_id))


def _grade(row: Row[Any]) -> PrepGradeRecord:
    return PrepGradeRecord(
        grade_id=row.grade_id,
        run_id=row.run_id,
        meeting_id=row.meeting_id,
        grader_kind=row.grader_kind,
        grader_platform=row.grader_platform,
        writer_ref=row.writer_ref,
        model=row.model,
        runtime_version=row.runtime_version,
        prompt_version=row.prompt_version,
        transcript_id=row.transcript_id,
        content_sha256=row.content_sha256,
        verdicts=tuple(dict(entry) for entry in row.verdicts),
        unanticipated=tuple(dict(entry) for entry in row.unanticipated),
        useful=row.useful,
        useful_reasons=tuple(str(reason) for reason in row.useful_reasons),
        counts={str(key): int(value) for key, value in dict(row.counts).items()},
        created_at=row.created_at,
    )


def _lease(row: Row[Any]) -> PrepReviewLeaseRecord:
    return PrepReviewLeaseRecord(
        lease_id=row.lease_id,
        run_id=row.run_id,
        writer_ref=row.writer_ref,
        platform=row.platform,
        state=row.state,
        created_at=row.created_at,
        expires_at=row.expires_at,
        ended_at=row.ended_at,
    )


def _failure(row: Row[Any]) -> PrepGradingFailureRecord:
    return PrepGradingFailureRecord(
        failure_id=row.failure_id,
        run_id=row.run_id,
        transcript_id=row.transcript_id,
        model=row.model,
        prompt_version=row.prompt_version,
        failure_reason=row.failure_reason,
        created_at=row.created_at,
        attempts=row.attempts,
        gave_up=row.gave_up,
        calls_needed=row.calls_needed,
    )


class SqlPrepReviewRepository(PrepReviewRepository):
    """`PrepReviewRepository` on one transaction's connection."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- candidates --------------------------------------------------------

    def review_candidates(
        self,
        principal_id: str,
        *,
        run_ids: Sequence[str] | None = None,
        limit: int,
        gradable_only: bool = True,
        open_since: datetime | None = None,
        without_client_grade: bool = False,
        disputable: bool = False,
        reviewable_by: str | None = None,
        own_platform_reviewable: bool = False,
        ungraded_locally: tuple[str, str] | None = None,
    ) -> tuple[PrepReviewCandidate, ...]:
        columns: list[Column[Any]] = [
            prep_runs.c.run_id,
            prep_runs.c.meeting_id,
            prep_runs.c.prep_platform,
            prep_runs.c.item_count,
            prep_runs.c.created_at,
            meetings.c.title,
            meetings.c.start_at,
            meeting_transcripts.c.transcript_id,
            meeting_transcripts.c.character_count,
            meeting_transcripts.c.utterance_count,
        ]
        statement = (
            _scoped(columns, prep_runs, principal_id)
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
            .order_by(meetings.c.start_at, prep_runs.c.run_id)
            .limit(limit)
        )
        if gradable_only:
            # Gradable: the run wrote the Meeting's current prep (nothing supersedes it).
            statement = statement.where(
                ~exists(
                    select(meeting_prep_versions.c.prep_version_id).where(
                        meeting_prep_versions.c.supersedes_prep_version_id
                        == prep_runs.c.prep_version_id,
                        matching_partition_criterion(meeting_prep_versions, prep_runs),
                    )
                )
            )
        graded = prep_grades

        def any_grade(*criteria: Any) -> Any:  # noqa: ANN401
            return exists(
                select(graded.c.grade_id).where(
                    graded.c.run_id == prep_runs.c.run_id,
                    matching_partition_criterion(graded, prep_runs),
                    *criteria,
                )
            )

        if open_since is not None:
            # Closed: the run's first grade is older than the deadline.
            statement = statement.where(~any_grade(graded.c.created_at <= open_since))
        if without_client_grade:
            statement = statement.where(~any_grade(graded.c.grader_kind == "client"))
        if disputable:
            statement = statement.where(
                any_grade(graded.c.grader_kind == "client"),
                any_grade(graded.c.grader_kind == "local_judge"),
                ~exists(
                    select(prep_review_rulings.c.ruling_id).where(
                        prep_review_rulings.c.run_id == prep_runs.c.run_id,
                        matching_partition_criterion(prep_review_rulings, prep_runs),
                    )
                ),
            )
        if reviewable_by is not None:
            # B-3: the caller's own platform and unmapped preparers are never due,
            # so they are left out before the limit, never filling the window.
            others = sorted(
                name
                for name in REVIEWER_PLATFORMS
                if name != reviewable_by or own_platform_reviewable
            )
            statement = statement.where(prep_runs.c.prep_platform.in_(others))
        if ungraded_locally is not None:
            # B-3: a run already graded, or given up, under the ledger key on the
            # current transcript is left out before the limit.
            model, prompt_version = ungraded_locally
            statement = statement.where(
                ~any_grade(
                    graded.c.grader_kind == "local_judge",
                    graded.c.model == model,
                    graded.c.prompt_version == prompt_version,
                    graded.c.transcript_id == meeting_transcripts.c.transcript_id,
                ),
                ~exists(
                    select(prep_grading_failures.c.failure_id).where(
                        prep_grading_failures.c.run_id == prep_runs.c.run_id,
                        matching_partition_criterion(prep_grading_failures, prep_runs),
                        prep_grading_failures.c.transcript_id
                        == meeting_transcripts.c.transcript_id,
                        prep_grading_failures.c.model == model,
                        prep_grading_failures.c.prompt_version == prompt_version,
                        prep_grading_failures.c.gave_up,
                    )
                ),
                # D-1 (cycle 2): a run whose grades already pair (a local and a
                # client grade on one transcript version) or that the operator
                # ruled is never regraded on a newer version, so a settled or
                # disputed pair is never displaced by a lone new local grade.
                ~exists(
                    select(graded.c.transcript_id)
                    .where(
                        graded.c.run_id == prep_runs.c.run_id,
                        matching_partition_criterion(graded, prep_runs),
                    )
                    .group_by(graded.c.transcript_id)
                    .having(func.count(func.distinct(graded.c.grader_kind)) >= 2)
                ),
                ~exists(
                    select(prep_review_rulings.c.ruling_id).where(
                        prep_review_rulings.c.run_id == prep_runs.c.run_id,
                        matching_partition_criterion(prep_review_rulings, prep_runs),
                    )
                ),
            )
        if run_ids is not None:
            if not run_ids:
                return ()
            statement = statement.where(prep_runs.c.run_id.in_(list(run_ids)))
        rows = self._connection.execute(statement).all()
        return tuple(
            PrepReviewCandidate(
                run_id=row.run_id,
                meeting_id=row.meeting_id,
                prep_platform=row.prep_platform,
                item_count=row.item_count,
                run_created_at=row.created_at,
                meeting_title=row.title,
                meeting_start_at=row.start_at,
                transcript_id=row.transcript_id,
                transcript_characters=row.character_count,
                transcript_utterances=row.utterance_count,
            )
            for row in rows
        )

    # --- grades ------------------------------------------------------------

    def grades(self, principal_id: str, run_ids: Sequence[str]) -> tuple[PrepGradeRecord, ...]:
        if not run_ids:
            return ()
        rows = self._connection.execute(
            _scoped(list(prep_grades.c), prep_grades, principal_id)
            .where(prep_grades.c.run_id.in_(list(run_ids)))
            .order_by(prep_grades.c.created_at, prep_grades.c.grade_id)
        ).all()
        return tuple(_grade(row) for row in rows)

    def insert_grade(self, principal_id: str, record: PrepGradeRecord) -> bool:
        values: dict[str, object] = {
            "grade_id": record.grade_id,
            "run_id": record.run_id,
            "meeting_id": record.meeting_id,
            "grader_kind": record.grader_kind,
            "grader_platform": record.grader_platform,
            "writer_ref": record.writer_ref,
            "model": record.model,
            "runtime_version": record.runtime_version,
            "prompt_version": record.prompt_version,
            "transcript_id": record.transcript_id,
            "content_sha256": record.content_sha256,
            "verdicts": [dict(entry) for entry in record.verdicts],
            "unanticipated": [dict(entry) for entry in record.unanticipated],
            "useful": record.useful,
            "useful_reasons": list(record.useful_reasons),
            "counts": dict(record.counts),
            "created_at": record.created_at,
        }
        stored = self._connection.execute(
            pg_insert(prep_grades)
            .values(_bound(prep_grades, principal_id, values))
            .on_conflict_do_nothing()
            .returning(prep_grades.c.grade_id)
        ).first()
        return stored is not None

    # --- leases ------------------------------------------------------------

    def expire_leases(self, principal_id: str, *, now: datetime) -> int:
        result = self._connection.execute(
            update(prep_review_leases)
            .where(
                partition_criterion(prep_review_leases, capture_context(principal_id)),
                prep_review_leases.c.state == "active",
                prep_review_leases.c.expires_at <= now,
            )
            .values(state="expired", ended_at=prep_review_leases.c.expires_at)
        )
        return int(result.rowcount or 0)

    def insert_lease(self, principal_id: str, record: PrepReviewLeaseRecord) -> bool:
        stored = self._connection.execute(
            pg_insert(prep_review_leases)
            .values(
                _bound(
                    prep_review_leases,
                    principal_id,
                    {
                        "lease_id": record.lease_id,
                        "run_id": record.run_id,
                        "writer_ref": record.writer_ref,
                        "platform": record.platform,
                        "state": "active",
                        "created_at": record.created_at,
                        "expires_at": record.expires_at,
                        "ended_at": None,
                    },
                )
            )
            # Either partial UNIQUE (one active lease per run, one per writer)
            # turns a second lease into nothing stored.
            .on_conflict_do_nothing()
            .returning(prep_review_leases.c.lease_id)
        ).first()
        return stored is not None

    def active_leases(self, principal_id: str) -> tuple[PrepReviewLeaseRecord, ...]:
        rows = self._connection.execute(
            _scoped(list(prep_review_leases.c), prep_review_leases, principal_id)
            .where(prep_review_leases.c.state == "active")
            .order_by(prep_review_leases.c.created_at, prep_review_leases.c.lease_id)
        ).all()
        return tuple(_lease(row) for row in rows)

    def read_lease(
        self, principal_id: str, lease_id: str, *, for_update: bool = False
    ) -> PrepReviewLeaseRecord | None:
        statement = _scoped(list(prep_review_leases.c), prep_review_leases, principal_id).where(
            prep_review_leases.c.lease_id == lease_id
        )
        if for_update:
            statement = statement.with_for_update()
        row = self._connection.execute(statement).first()
        return None if row is None else _lease(row)

    def end_lease(self, principal_id: str, lease_id: str, *, state: str, at: datetime) -> None:
        self._connection.execute(
            update(prep_review_leases)
            .where(
                partition_criterion(prep_review_leases, capture_context(principal_id)),
                prep_review_leases.c.lease_id == lease_id,
                prep_review_leases.c.state == "active",
            )
            .values(state=state, ended_at=at)
        )

    # --- rulings -----------------------------------------------------------

    def ruling(self, principal_id: str, run_id: str) -> PrepReviewRulingRecord | None:
        row = self._connection.execute(
            _scoped(list(prep_review_rulings.c), prep_review_rulings, principal_id).where(
                prep_review_rulings.c.run_id == run_id
            )
        ).first()
        if row is None:
            return None
        return PrepReviewRulingRecord(
            ruling_id=row.ruling_id,
            run_id=row.run_id,
            verdicts=tuple(dict(entry) for entry in row.verdicts),
            useful=row.useful,
            content_sha256=row.content_sha256,
            ruled_by=row.ruled_by,
            created_at=row.created_at,
        )

    def insert_ruling(self, principal_id: str, record: PrepReviewRulingRecord) -> bool:
        stored = self._connection.execute(
            pg_insert(prep_review_rulings)
            .values(
                _bound(
                    prep_review_rulings,
                    principal_id,
                    {
                        "ruling_id": record.ruling_id,
                        "run_id": record.run_id,
                        "verdicts": [dict(entry) for entry in record.verdicts],
                        "useful": record.useful,
                        "content_sha256": record.content_sha256,
                        "ruled_by": record.ruled_by,
                        "created_at": record.created_at,
                    },
                )
            )
            .on_conflict_do_nothing()
            .returning(prep_review_rulings.c.ruling_id)
        ).first()
        return stored is not None

    # --- grading failures --------------------------------------------------

    def grading_failures(
        self, principal_id: str, *, model: str, prompt_version: str
    ) -> dict[tuple[str, str], PrepGradingFailureRecord]:
        rows = self._connection.execute(
            _scoped(list(prep_grading_failures.c), prep_grading_failures, principal_id).where(
                prep_grading_failures.c.model == model,
                prep_grading_failures.c.prompt_version == prompt_version,
            )
        ).all()
        return {(row.run_id, row.transcript_id): _failure(row) for row in rows}

    def record_grading_failure(
        self, principal_id: str, record: PrepGradingFailureRecord, *, max_attempts: int
    ) -> bool:
        statement = pg_insert(prep_grading_failures).values(
            _bound(
                prep_grading_failures,
                principal_id,
                {
                    "failure_id": record.failure_id,
                    "run_id": record.run_id,
                    "transcript_id": record.transcript_id,
                    "model": record.model,
                    "prompt_version": record.prompt_version,
                    "attempts": 1,
                    "gave_up": max_attempts <= 1,
                    "failure_reason": record.failure_reason,
                    "calls_needed": record.calls_needed,
                    "created_at": record.created_at,
                    "updated_at": record.created_at,
                },
            )
        )
        excluded = statement.excluded
        attempts = prep_grading_failures.c.attempts + 1
        row = self._connection.execute(
            statement.on_conflict_do_update(
                constraint=_FAILURE_KEY,
                set_={
                    "attempts": attempts,
                    "gave_up": case((attempts >= max_attempts, True), else_=False),
                    "failure_reason": excluded.failure_reason,
                    "calls_needed": excluded.calls_needed,
                    "updated_at": excluded.updated_at,
                },
                # A key that gave up stays given up.
                where=~prep_grading_failures.c.gave_up,
            ).returning(prep_grading_failures.c.gave_up)
        ).first()
        return True if row is None else bool(row[0])

    def reopen_over_budget(
        self, principal_id: str, *, model: str, prompt_version: str, max_calls: int
    ) -> int:
        # D-5: reopening takes back only the `over_budget` count itself. A key
        # whose only count it was is deleted; one with earlier counted attempts
        # keeps them, given up no longer, and is not reopened again.
        reopenable = (
            partition_criterion(prep_grading_failures, capture_context(principal_id)),
            prep_grading_failures.c.model == model,
            prep_grading_failures.c.prompt_version == prompt_version,
            prep_grading_failures.c.failure_reason == "over_budget",
            prep_grading_failures.c.gave_up,
            prep_grading_failures.c.calls_needed <= max_calls,
        )
        deleted = self._connection.execute(
            delete(prep_grading_failures).where(*reopenable, prep_grading_failures.c.attempts <= 1)
        )
        kept = self._connection.execute(
            update(prep_grading_failures)
            .where(*reopenable, prep_grading_failures.c.attempts > 1)
            .values(
                attempts=prep_grading_failures.c.attempts - 1,
                gave_up=False,
                calls_needed=None,
            )
        )
        return int(deleted.rowcount or 0) + int(kept.rowcount or 0)

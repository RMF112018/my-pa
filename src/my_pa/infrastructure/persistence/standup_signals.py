"""Persistence for WP-SUS-2 standup update signals: runs, signals, their review and reads.

One `Connection` (one transaction) per store. Every statement is partitioned
through `principal_scope`: reads through `principal_scoped`, joins through
`matching_partition_criterion`, updates and deletes through `partition_criterion`,
inserts through `principal_bound_values`.

**Runs.** One row per idempotency key (the Meeting, snapshot, transcript and
notebook versions, every rule, prompt and model version and the pass's settings):
the pass resumes a `running` one unit at a time. Opening a run deletes nothing:
until it completes, the reads keep serving the Meeting's last complete run.
Completing a run supersedes: it deletes the undecided signals of the Meeting's
other runs, and its own undecided signals whose subject and kind were decided
meanwhile (derived; the completed run replaces them).

**Decisions are permanent.** A signal is written only when no `applied` or
`dismissed` signal of the same Meeting, subject and kind exists (`written`), else
it is skipped (`kept_decided`); the partial unique index makes the rule structural.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Final, cast

from sqlalchemy import Table, and_, delete, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Select

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.standup_list import SnapshotSummary, StandupItem
from my_pa.domain.meeting.standup_signals import REVIEW_DECISIONS, SignalDraft, SignalState
from my_pa.domain.search.entity_links import DirectoryEntry
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.constraint_signals import (
    linked_messages,
    semantic_message_text,
    semantic_project_labels,
    semantic_self_addresses,
)
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.standup_snapshots import SqlStandupSnapshotStore
from my_pa.infrastructure.persistence.tables import (
    meeting_transcripts,
    meetings,
    standup_list_snapshots,
    standup_signal_runs,
    standup_signals,
)

__all__ = ["NewSignal", "RunRow", "SqlStandupSignalStore", "StandupMeetingRow"]

runs = standup_signal_runs
sigs = standup_signals
snaps = standup_list_snapshots


@dataclass(frozen=True, slots=True)
class StandupMeetingRow:
    """A standup Meeting the pass may read: its time and its current transcript."""

    meeting_id: str
    title: str
    start_at: datetime
    timezone_name: str
    project_id: str | None
    transcript_id: str | None


@dataclass(frozen=True, slots=True)
class RunRow:
    """One run, as the pass and the reads need it."""

    run_id: str
    meeting_id: str
    snapshot_id: str
    state: str
    done_units: tuple[str, ...]
    bad_outputs: Mapping[str, int]
    items_total: int
    items_done: int
    signals_written: int
    judge_model: str
    item_prompt_version: str
    created_at: datetime
    completed_at: datetime | None


#: One signal to write: the domain's draft.
NewSignal = SignalDraft


def _run(row: Row[Any]) -> RunRow:
    return RunRow(
        run_id=row.run_id,
        meeting_id=row.meeting_id,
        snapshot_id=row.snapshot_id,
        state=row.state,
        done_units=tuple(row.done_units),
        bad_outputs={str(key): int(value) for key, value in dict(row.bad_outputs).items()},
        items_total=row.items_total,
        items_done=row.items_done,
        signals_written=row.signals_written,
        judge_model=row.judge_model,
        item_prompt_version=row.item_prompt_version,
        created_at=row.created_at,
        completed_at=row.completed_at,
    )


def signal_payload(row: Row[Any]) -> dict[str, object]:
    """One stored signal as plain data (dates as ISO strings)."""
    return {
        "signal_id": row.signal_id,
        "run_id": row.run_id,
        "meeting_id": row.meeting_id,
        "snapshot_id": row.snapshot_id,
        "item_key": row.item_key,
        "signal_kind": row.signal_kind,
        "suggested_status": row.suggested_status,
        "draft_update": row.draft_update,
        "blocker": row.blocker,
        "project_suggestion": row.project_suggestion,
        "draft_row": row.draft_row,
        "confidence": row.confidence,
        "evidence": list(row.evidence),
        "state": row.state,
        "version": row.version,
        "created_at": row.created_at.isoformat(),
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }


_SIGNAL_ORDER: Final = (sigs.c.signal_id,)


class SqlStandupSignalStore:
    """The signal tables (and the sources the pass reads) over one connection."""

    def __init__(
        self,
        connection: Connection,
        *,
        mention_exclude: frozenset[str] = frozenset(),
        crowded_organization_persons: int = 2,
    ) -> None:
        self._connection = connection
        self._snapshots = SqlStandupSnapshotStore(connection)
        self._mention_exclude = mention_exclude
        self._crowded = crowded_organization_persons

    # --- the entity directory (WP-ELR-2b name checks) ------------------------------

    def name_check_directory(
        self, principal_id: str
    ) -> tuple[list[DirectoryEntry], frozenset[str]]:
        """The entity link layer's directory rows and its mention exclusions (the
        configured ids plus the crowded organizations), read as the link pass reads
        them. Read only."""
        links = SqlEntityLinkStore(self._connection)
        excluded = self._mention_exclude
        if self._crowded > 0:
            excluded = excluded | links.crowded_organizations(principal_id, self._crowded)
        return links.directory(principal_id), excluded

    # --- the standups --------------------------------------------------------------

    def standup_meetings(
        self,
        principal_id: str,
        *,
        series_ids: Sequence[str],
        since: datetime,
        until: datetime,
    ) -> list[StandupMeetingRow]:
        """Standup Meetings starting in `[since, until)`, newest first.

        A standup is a Meeting of one of `series_ids`, or one a list snapshot was
        linked to. Cancelled Meetings are not standups.
        """
        context = capture_context(principal_id)
        m, t = meetings, meeting_transcripts
        linked = (
            select(literal(1))
            .select_from(snaps)
            .where(matching_partition_criterion(snaps, m), snaps.c.meeting_id == m.c.meeting_id)
            .exists()
        )
        transcript = (
            select(t.c.transcript_id)
            .where(
                matching_partition_criterion(t, m),
                t.c.meeting_id == m.c.meeting_id,
                t.c.is_current,
            )
            .limit(1)
            .scalar_subquery()
        )
        standup = or_(linked, m.c.meeting_series_id.in_(list(series_ids))) if series_ids else linked
        rows = self._connection.execute(
            principal_scoped(
                select(
                    m.c.meeting_id,
                    m.c.title,
                    m.c.start_at,
                    m.c.timezone_name,
                    m.c.project_id,
                    transcript.label("transcript_id"),
                ),
                m,
                context,
            )
            .where(
                standup,
                m.c.status != "cancelled",
                m.c.start_at >= since,
                m.c.start_at < until,
            )
            .order_by(m.c.start_at.desc(), m.c.meeting_id)
        ).all()
        return [
            StandupMeetingRow(
                meeting_id=row.meeting_id,
                title=row.title,
                start_at=row.start_at,
                timezone_name=row.timezone_name,
                project_id=row.project_id,
                transcript_id=row.transcript_id,
            )
            for row in rows
        ]

    def meeting(self, principal_id: str, meeting_id: str) -> StandupMeetingRow | None:
        """One Meeting of the Principal (any series), with its current transcript."""
        context = capture_context(principal_id)
        m, t = meetings, meeting_transcripts
        transcript = (
            select(t.c.transcript_id)
            .where(
                matching_partition_criterion(t, m),
                t.c.meeting_id == m.c.meeting_id,
                t.c.is_current,
            )
            .limit(1)
            .scalar_subquery()
        )
        row = self._connection.execute(
            principal_scoped(
                select(
                    m.c.meeting_id,
                    m.c.title,
                    m.c.start_at,
                    m.c.timezone_name,
                    m.c.project_id,
                    transcript.label("transcript_id"),
                ),
                m,
                context,
            ).where(m.c.meeting_id == meeting_id)
        ).one_or_none()
        if row is None:
            return None
        return StandupMeetingRow(
            meeting_id=row.meeting_id,
            title=row.title,
            start_at=row.start_at,
            timezone_name=row.timezone_name,
            project_id=row.project_id,
            transcript_id=row.transcript_id,
        )

    def transcript_text(self, principal_id: str, transcript_id: str) -> str | None:
        """One transcript's stored text, or `None` when it is no longer current."""
        t = meeting_transcripts
        row = self._connection.execute(
            principal_scoped(select(t.c.content_text), t, capture_context(principal_id)).where(
                t.c.transcript_id == transcript_id, t.c.is_current
            )
        ).one_or_none()
        return None if row is None else str(row.content_text)

    def snapshot_for(
        self, principal_id: str, meeting_id: str, on: date
    ) -> tuple[SnapshotSummary, SnapshotSummary | None] | None:
        """The snapshot a standup reads and the one before it on the same list.

        The newest snapshot with items linked to the Meeting, else the newest with
        items dated on or before `on` (any list). `None` when there is none.
        """
        context = capture_context(principal_id)
        base = principal_scoped(select(snaps), snaps, context).where(snaps.c.row_count > 0)
        order = (snaps.c.as_of_date.desc(), snaps.c.exported_at.desc(), snaps.c.snapshot_id.desc())
        row = self._connection.execute(
            base.where(snaps.c.meeting_id == meeting_id).order_by(*order).limit(1)
        ).first()
        if row is None:
            row = self._connection.execute(
                base.where(snaps.c.as_of_date <= on).order_by(*order).limit(1)
            ).first()
        if row is None:
            return None
        current = self._summary(row)
        earlier = self._connection.execute(
            base.where(
                snaps.c.list_name == row.list_name,
                tuple_(snaps.c.as_of_date, snaps.c.exported_at, snaps.c.snapshot_id)
                < tuple_(row.as_of_date, row.exported_at, row.snapshot_id),
            )
            .order_by(*order)
            .limit(1)
        ).first()
        return current, (self._summary(earlier) if earlier is not None else None)

    def snapshot(self, principal_id: str, snapshot_id: str) -> SnapshotSummary | None:
        row = self._connection.execute(
            principal_scoped(select(snaps), snaps, capture_context(principal_id)).where(
                snaps.c.snapshot_id == snapshot_id
            )
        ).one_or_none()
        return None if row is None else self._summary(row)

    @staticmethod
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

    def items(self, principal_id: str, snapshot_id: str) -> tuple[StandupItem, ...]:
        return self._snapshots.items(principal_id, snapshot_id)

    # --- mail (the semantic sweep's links, reused) -----------------------------------

    def linked_messages(
        self,
        principal_id: str,
        project_ids: Sequence[str],
        *,
        since: datetime,
        until: datetime,
        as_of: datetime,
        exclude_addresses: Sequence[str],
    ) -> list[tuple[str, str]]:
        return linked_messages(
            self._connection,
            principal_id,
            project_ids,
            since=since,
            until=until,
            as_of=as_of,
            exclude_addresses=exclude_addresses,
        )

    def self_addresses(self, principal_id: str) -> tuple[str, ...]:
        return semantic_self_addresses(self._connection, principal_id)

    def message_text(
        self, principal_id: str, message_id: str
    ) -> tuple[str | None, str | None] | None:
        return semantic_message_text(self._connection, principal_id, message_id)

    def project_labels(self, principal_id: str) -> dict[str, tuple[str, str | None]]:
        return semantic_project_labels(self._connection, principal_id)

    # --- runs ---------------------------------------------------------------------

    def run_by_key(self, principal_id: str, idempotency_key: str) -> RunRow | None:
        row = self._connection.execute(
            principal_scoped(select(runs), runs, capture_context(principal_id)).where(
                runs.c.idempotency_key == idempotency_key
            )
        ).one_or_none()
        return None if row is None else _run(row)

    def open_run(
        self,
        principal_id: str,
        *,
        meeting_id: str,
        snapshot_id: str,
        idempotency_key: str,
        transcript_id: str | None,
        notebook_sha256: str | None,
        rule_version: str,
        item_prompt_version: str,
        mail_prompt_version: str,
        new_items_prompt_version: str,
        judge_model: str,
        items_total: int,
        at: datetime,
    ) -> RunRow:
        """The run for this key, opened when absent (nothing is superseded until it completes)."""
        context = capture_context(principal_id)
        values = principal_bound_values(
            {
                "run_id": issue_identifier(IdKind.STANDUP_SIGNAL_RUN),
                "meeting_id": meeting_id,
                "snapshot_id": snapshot_id,
                "idempotency_key": idempotency_key,
                "transcript_id": transcript_id,
                "notebook_sha256": notebook_sha256,
                "rule_version": rule_version,
                "item_prompt_version": item_prompt_version,
                "mail_prompt_version": mail_prompt_version,
                "new_items_prompt_version": new_items_prompt_version,
                "judge_model": judge_model,
                "state": "running",
                "items_total": items_total,
                "created_at": at,
                "updated_at": at,
            },
            runs,
            context,
        )
        self._connection.execute(
            pg_insert(runs)
            .values(values)
            .on_conflict_do_nothing(constraint="one_standup_signal_run_per_key_and_principal")
        )
        found = self.run_by_key(principal_id, idempotency_key)
        if found is None:  # pragma: no cover - the insert or the conflict guarantees a row
            raise LookupError("run")
        return found

    def record_unit(
        self,
        principal_id: str,
        run_id: str,
        unit: str,
        signals: Sequence[NewSignal],
        *,
        item: bool,
        judge_calls: int,
        bad_outputs: int,
        done: bool,
        at: datetime,
    ) -> dict[str, int]:
        """One unit's signals and progress in one statement group; counts by outcome."""
        context = capture_context(principal_id)
        run = self._connection.execute(
            principal_scoped(select(runs), runs, context)
            .where(runs.c.run_id == run_id)
            .with_for_update()
        ).one()
        counts = {"written": 0, "kept_decided": 0}
        for signal in signals:
            decided = self._connection.execute(
                principal_scoped(select(sigs.c.signal_id), sigs, context).where(
                    sigs.c.meeting_id == run.meeting_id,
                    sigs.c.subject_key == signal.subject_key,
                    sigs.c.signal_kind == signal.signal_kind,
                    sigs.c.state != SignalState.NEW.value,
                )
            ).first()
            if decided is not None:
                counts["kept_decided"] += 1
                continue
            values = principal_bound_values(
                {
                    "signal_id": issue_identifier(IdKind.STANDUP_SIGNAL),
                    "run_id": run.run_id,
                    "meeting_id": run.meeting_id,
                    "snapshot_id": run.snapshot_id,
                    "subject_key": signal.subject_key,
                    "item_key": signal.item_key,
                    "signal_kind": signal.signal_kind,
                    "suggested_status": signal.suggested_status,
                    "draft_update": signal.draft_update,
                    "blocker": signal.blocker,
                    "project_suggestion": signal.project_suggestion,
                    "confidence": signal.confidence,
                    "evidence": [dict(entry) for entry in signal.evidence],
                    "created_at": at,
                    "updated_at": at,
                    # Omitted rather than bound to `None`: a bound `None` on bare
                    # `JSONB` stores a JSON null, not SQL NULL.
                    **(
                        {"draft_row": dict(signal.draft_row)}
                        if signal.draft_row is not None
                        else {}
                    ),
                },
                sigs,
                context,
            )
            written = self._connection.execute(
                pg_insert(sigs)
                .values(values)
                .on_conflict_do_nothing(
                    index_elements=["principal_id", "run_id", "subject_key", "signal_kind"]
                )
                .returning(sigs.c.signal_id)
            ).first()
            counts["written" if written is not None else "kept_decided"] += 1
        bad = {str(key): int(value) for key, value in dict(run.bad_outputs).items()}
        if bad_outputs:
            bad[unit] = bad.get(unit, 0) + bad_outputs
        self._connection.execute(
            update(runs)
            .where(partition_criterion(runs, context), runs.c.run_id == run.run_id)
            .values(
                done_units=(
                    func.array_append(runs.c.done_units, unit)
                    if done and unit not in run.done_units
                    else runs.c.done_units
                ),
                bad_outputs=bad,
                items_done=runs.c.items_done + (1 if done and item else 0),
                signals_written=runs.c.signals_written + counts["written"],
                judge_calls=runs.c.judge_calls + judge_calls,
                judge_bad_outputs=runs.c.judge_bad_outputs + bad_outputs,
                updated_at=func.greatest(runs.c.created_at, at),
            )
        )
        return counts

    def complete_run(self, principal_id: str, run_id: str, at: datetime) -> None:
        """Mark the run complete and supersede (module docstring), in one transaction."""
        context = capture_context(principal_id)
        meeting_id = self._connection.execute(
            update(runs)
            .where(partition_criterion(runs, context), runs.c.run_id == run_id)
            .values(
                state="complete",
                completed_at=func.greatest(runs.c.created_at, at),
                updated_at=func.greatest(runs.c.created_at, at),
            )
            .returning(runs.c.meeting_id)
        ).scalar_one_or_none()
        if meeting_id is None:
            return
        self._connection.execute(
            delete(sigs).where(
                partition_criterion(sigs, context),
                sigs.c.meeting_id == meeting_id,
                sigs.c.run_id != run_id,
                sigs.c.state == SignalState.NEW.value,
            )
        )
        decided = cast(Table, sigs.alias("decided_standup_signals"))
        self._connection.execute(
            delete(sigs).where(
                partition_criterion(sigs, context),
                sigs.c.run_id == run_id,
                sigs.c.state == SignalState.NEW.value,
                select(literal(1))
                .select_from(decided)
                .where(
                    matching_partition_criterion(decided, sigs),
                    decided.c.meeting_id == sigs.c.meeting_id,
                    decided.c.subject_key == sigs.c.subject_key,
                    decided.c.signal_kind == sigs.c.signal_kind,
                    decided.c.state != SignalState.NEW.value,
                )
                .exists(),
            )
        )

    # --- the reads --------------------------------------------------------------------

    def latest_run(self, principal_id: str, meeting_id: str | None) -> RunRow | None:
        """The run the reads serve: the newest complete run of the Meeting (of the
        latest standup with one when `None`), else the newest running one."""
        statement = principal_scoped(select(runs), runs, capture_context(principal_id))
        if meeting_id is not None:
            statement = statement.where(runs.c.meeting_id == meeting_id)
            order: tuple[Any, ...] = (
                (runs.c.state == "complete").desc(),
                runs.c.completed_at.desc().nulls_last(),
                runs.c.created_at.desc(),
                runs.c.run_id.desc(),
            )
        else:
            m = meetings
            statement = statement.join(
                m,
                and_(matching_partition_criterion(m, runs), m.c.meeting_id == runs.c.meeting_id),
            )
            order = (
                (runs.c.state == "complete").desc(),
                m.c.start_at.desc(),
                runs.c.completed_at.desc().nulls_last(),
                runs.c.created_at.desc(),
                runs.c.run_id.desc(),
            )
        row = self._connection.execute(statement.order_by(*order).limit(1)).first()
        return None if row is None else _run(row)

    def run_signals(
        self, principal_id: str, run_id: str, *, decided: bool = False
    ) -> list[dict[str, object]]:
        """The undecided signals of one run (every state with `decided`), by subject and kind."""
        statement = principal_scoped(select(sigs), sigs, capture_context(principal_id)).where(
            sigs.c.run_id == run_id
        )
        if not decided:
            statement = statement.where(sigs.c.state == SignalState.NEW.value)
        rows = self._connection.execute(
            statement.order_by(sigs.c.subject_key, sigs.c.signal_kind)
        ).all()
        return [signal_payload(row) for row in rows]

    def list_signals(
        self,
        principal_id: str,
        meeting_id: str,
        *,
        state: str | None,
        signal_kind: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, object]:
        """One keyset page of the Meeting's signals by signal id."""
        statement: Select[Any] = principal_scoped(
            select(sigs), sigs, capture_context(principal_id)
        ).where(sigs.c.meeting_id == meeting_id)
        if state is not None:
            statement = statement.where(sigs.c.state == state)
        if signal_kind is not None:
            statement = statement.where(sigs.c.signal_kind == signal_kind)
        if cursor is not None:
            statement = statement.where(sigs.c.signal_id > cursor)
        rows = self._connection.execute(statement.order_by(*_SIGNAL_ORDER).limit(limit + 1)).all()
        page = rows[:limit]
        return {
            "signals": [signal_payload(row) for row in page],
            "next_cursor": page[-1].signal_id if len(rows) > limit else None,
        }

    def review(
        self,
        principal_id: str,
        reviews: Sequence[Mapping[str, object]],
        *,
        origin: str,
        at: datetime,
    ) -> list[dict[str, object]]:
        """Decide each signal in request order; one outcome per review, never a batch failure.

        Outcomes: `applied`, `dismissed`, `unchanged` (already decided the same way),
        `already_decided` (decided the other way, or the same subject and kind was
        decided on another signal of the Meeting), `stale` (the version moved) and
        `not_found`.
        """
        context = capture_context(principal_id)
        answers: list[dict[str, object]] = []
        for review in reviews:
            signal_id = str(review["signal_id"])
            decision = str(review["decision"])
            answer: dict[str, object] = {"signal_id": signal_id, "decision": decision}
            locked = self._connection.execute(
                principal_scoped(select(sigs), sigs, context)
                .where(sigs.c.signal_id == signal_id)
                .with_for_update()
            ).one_or_none()
            if locked is None:
                answer["outcome"] = "not_found"
                answers.append(answer)
                continue
            wanted = REVIEW_DECISIONS[decision]
            answer["state"], answer["version"] = locked.state, locked.version
            if locked.state != SignalState.NEW.value:
                answer["outcome"] = (
                    "unchanged" if locked.state == wanted.value else "already_decided"
                )
                answers.append(answer)
                continue
            if locked.version != review["expected_version"]:
                answer["outcome"] = "stale"
                answers.append(answer)
                continue
            try:
                with self._connection.begin_nested():
                    self._connection.execute(
                        update(sigs)
                        .where(partition_criterion(sigs, context), sigs.c.signal_id == signal_id)
                        .values(
                            state=wanted.value,
                            version=locked.version + 1,
                            reviewed_at=at,
                            reviewed_origin=origin,
                            updated_at=func.greatest(sigs.c.created_at, at),
                        )
                    )
            except IntegrityError:
                answer["outcome"] = "already_decided"
                answers.append(answer)
                continue
            answer["outcome"] = wanted.value
            answer["state"] = wanted.value
            answer["version"] = locked.version + 1
            answers.append(answer)
        return answers

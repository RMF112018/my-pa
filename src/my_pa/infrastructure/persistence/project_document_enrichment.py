"""Persistence of whole-document enrichment (EIX-1, PDI 7b).

Revision c7e4a1d9b263. `SqlProjectDocumentEnrichmentStore` is the queue the
enrichment pass (`application.project_document_enrichment`) composes. It reads
WP-PDI-10's extraction jobs and staged passages and WP-PDI-9's stable
observations (through `SqlProjectDocumentExtractionStore`), and writes only the
three `pdi_enrichment_*` tables. It never writes a classification row, a legacy
ENRICHMENT row, a head or the current projection. No read port serves the
tables yet (EIX-2); every model text in them is `private_local`.

EIX-1b (revision 8b3d5f1e9c27): a job may rest `summary_unavailable`, and each
job keeps its `telemetry` (counts only: cumulative fact and summary counts, the
latest run's quality bands and part statuses). The passages it reads carry
their extraction method (an OCR'd identifier or amount is withheld).

Every statement is partitioned as the WP-PDI-1 catalog's are: reads and updates
through `partition_criterion` (the inherited `_mine`, or directly for the
Principal's whole queue), inserts through `principal_bound_values`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import and_, delete, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row
from sqlalchemy.sql.elements import ColumnElement

from my_pa.domain.project_documents.classification import (
    MAX_FAILURES,
    Passage,
    backoff,
)
from my_pa.domain.project_documents.enrichment import (
    CLAIMABLE,
    ENRICHER_ID,
    ENRICHER_VERSION,
    TELEMETRY_SNAPSHOT_PREFIXES,
    ChunkRecord,
    EnrichmentKey,
    Fact,
    JobRow,
    JobState,
    ModelState,
    RunResult,
)
from my_pa.domain.project_documents.extraction import (
    PAGE_PENDING_METHOD,
    JobKey,
    ObservedFile,
    select_extractor,
)
from my_pa.domain.project_documents.extraction import JobRow as ExtractionJob
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_document_classification import CURRENT_PROFILES
from my_pa.infrastructure.persistence.project_document_extraction import (
    SqlProjectDocumentExtractionStore,
)
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    pdi_enrichment_chunks,
    pdi_enrichment_facts,
    pdi_enrichment_jobs,
    project_document_extraction_passages,
)

__all__ = ["SqlProjectDocumentEnrichmentStore"]

jobs = pdi_enrichment_jobs
chunks_ = pdi_enrichment_chunks
facts_ = pdi_enrichment_facts
passages = project_document_extraction_passages

_BATCH: Final = 500
_CLAIMABLE: Final = tuple(state.value for state in CLAIMABLE)
_RESTING: Final = (*_CLAIMABLE, JobState.EMPTY.value, JobState.FAILED.value)


def _batches[T](rows: Sequence[T]) -> list[Sequence[T]]:
    return [rows[start : start + _BATCH] for start in range(0, len(rows), _BATCH)]


def _key_of(row: Row[Any]) -> EnrichmentKey:
    mapping = row._mapping
    return (
        mapping["project_id"],
        mapping["sha256"],
        mapping["extractor_id"],
        mapping["extractor_version"],
        mapping["enricher_id"],
        mapping["enricher_version"],
    )


def _job_row(row: Row[Any]) -> JobRow:
    mapping = row._mapping
    state = mapping["model_state"]
    return JobRow(
        key=_key_of(row),
        status=JobState(mapping["status"]),
        input_marker=mapping["input_marker"],
        attempts=mapping["attempts"],
        failures=mapping["failures"],
        next_attempt_at=mapping["next_attempt_at"],
        plan_marker=mapping["plan_marker"],
        model_state=ModelState.PENDING if state is None else ModelState(state),
        model_failures=mapping["model_failures"],
        model_outages=mapping["model_outages"],
        model_next_attempt_at=mapping["model_next_attempt_at"],
        prompt_version=mapping["prompt_version"],
        model=mapping["model_name"],
        chunks_total=mapping["chunks_total"],
        chunks_done=mapping["chunks_done"],
        complete=mapping["complete"],
        synthesized=mapping["summary_scope"] is not None and mapping["status"] != "empty",
    )


def _strings(raw: object) -> tuple[str, ...]:
    return tuple(str(item) for item in raw) if isinstance(raw, list) else ()


def _chunk_of(row: Row[Any]) -> ChunkRecord:
    mapping = row._mapping
    raw = mapping["facts"]
    return ChunkRecord(
        level=mapping["level"],
        index=mapping["chunk_index"],
        first_ordinal=mapping["first_ordinal"],
        last_ordinal=mapping["last_ordinal"],
        chars=mapping["chars"],
        notes_text=mapping["notes_text"],
        notes_evidence=_strings(mapping["notes_evidence"]),
        facts=tuple(
            Fact.from_json(item)
            for item in (raw if isinstance(raw, list) else [])
            if isinstance(item, Mapping)
        ),
        covers=_strings(mapping["covers"]),
        prompt_version=mapping["prompt_version"],
        model=mapping["model_name"],
        done_at=mapping["done_at"],
        read=mapping["read"],
        failures=mapping["failures"],
    )


#: The columns a reset (or an empty document) returns to their first values.
_CLEARED: Final[Mapping[str, object]] = {
    "failures": 0,
    "next_attempt_at": None,
    "plan_marker": None,
    "model_failures": 0,
    "model_outages": 0,
    "model_next_attempt_at": None,
    "prompt_version": None,
    "model_name": None,
    "runtime_version": None,
    "tier": None,
    "chars_total": 0,
    "chars_read": 0,
    "passages_total": 0,
    "passages_read": 0,
    "chunks_total": 0,
    "chunks_done": 0,
    "chunks_failed": 0,
    "sections_total": 0,
    "sections_read": 0,
    "complete": False,
    "next_chunk": 0,
    "summary_text": None,
    "summary_scope": None,
    "summary_evidence": [],
    "topics": [],
    "dropped": {},
    "telemetry": {},
    "enriched_at": None,
}


def _telemetry(stored: Mapping[str, object], run: Mapping[str, int]) -> dict[str, int]:
    """The job's telemetry after a run: counts added; a snapshot family the run
    measured anew (`enrichment.TELEMETRY_SNAPSHOT_PREFIXES`) replaces the stored one."""
    fresh = {
        prefix for prefix in TELEMETRY_SNAPSHOT_PREFIXES for name in run if name.startswith(prefix)
    }
    kept: Counter[str] = Counter(
        {
            str(name): count
            for name, count in stored.items()
            if isinstance(count, int) and not str(name).startswith(tuple(fresh))
        }
    )
    for name, count in run.items():
        kept[name] += count
    return dict(sorted(kept.items()))


class SqlProjectDocumentEnrichmentStore(SqlProjectDocumentStore):
    """The enrichment queue over one connection (one transaction), partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)
        self._extraction = SqlProjectDocumentExtractionStore(connection)

    def _all(self, principal_id: str) -> ColumnElement[bool]:
        return partition_criterion(jobs, capture_context(principal_id))

    def _of(self, table: Any, principal_id: str, key: EnrichmentKey) -> ColumnElement[bool]:  # noqa: ANN401
        project, sha, extractor, version, enricher, enricher_version = key
        return and_(
            self._mine(table, principal_id, project),
            table.c.sha256 == sha,
            table.c.extractor_id == extractor,
            table.c.extractor_version == version,
            table.c.enricher_id == enricher,
            table.c.enricher_version == enricher_version,
        )

    # --- the inputs ---------------------------------------------------------------

    def stable_observations(self, principal_id: str) -> list[ObservedFile]:
        return self._extraction.stable_observations(principal_id)

    def extraction_jobs(self, principal_id: str) -> dict[JobKey, ExtractionJob]:
        return self._extraction.jobs(principal_id, CURRENT_PROFILES)

    def passages(self, principal_id: str, key: JobKey) -> list[Passage]:
        """Every staged passage of one extraction job, in order (never a held page's marker)."""
        project, sha, extractor, version = key
        rows = self._connection.execute(
            select(
                passages.c.ordinal,
                passages.c.locator,
                passages.c.text,
                passages.c.extraction_method,
            )
            .where(
                self._mine(passages, principal_id, project),
                passages.c.sha256 == sha,
                passages.c.extractor_id == extractor,
                passages.c.extractor_version == version,
                passages.c.extraction_method != PAGE_PENDING_METHOD,
            )
            .order_by(passages.c.ordinal)
        ).all()
        return [
            Passage(
                row._mapping["ordinal"],
                row._mapping["locator"],
                row._mapping["text"],
                row._mapping["extraction_method"] or "",
            )
            for row in rows
        ]

    # --- the queue ----------------------------------------------------------------

    def jobs(self, principal_id: str) -> dict[EnrichmentKey, JobRow]:
        """The Principal's jobs under the current enricher version."""
        rows = self._connection.execute(
            select(jobs).where(
                self._all(principal_id),
                jobs.c.enricher_id == ENRICHER_ID,
                jobs.c.enricher_version == ENRICHER_VERSION,
            )
        ).all()
        return {_key_of(row): _job_row(row) for row in rows}

    def chunks(self, principal_id: str, key: EnrichmentKey) -> list[ChunkRecord]:
        rows = self._connection.execute(
            select(chunks_)
            .where(self._of(chunks_, principal_id, key))
            .order_by(chunks_.c.level, chunks_.c.chunk_index)
        ).all()
        return [_chunk_of(row) for row in rows]

    def facts(self, principal_id: str, key: EnrichmentKey) -> list[dict[str, Any]]:
        """The stored facts of one job, in order (for status and tests; ids and values)."""
        rows = self._connection.execute(
            select(facts_).where(self._of(facts_, principal_id, key)).order_by(facts_.c.ordinal)
        ).all()
        return [dict(row._mapping) for row in rows]

    def insert_jobs(
        self, principal_id: str, new: Sequence[tuple[EnrichmentKey, str]], now: datetime
    ) -> int:
        context = capture_context(principal_id)
        rows = [
            principal_bound_values(
                {
                    "project_id": key[0],
                    "sha256": key[1],
                    "extractor_id": key[2],
                    "extractor_version": key[3],
                    "enricher_id": key[4],
                    "enricher_version": key[5],
                    "status": JobState.QUEUED.value,
                    "attempts": 0,
                    "input_marker": marker,
                    "model_state": ModelState.PENDING.value,
                    "model_calls": 0,
                    "model_ms": 0,
                    **_CLEARED,
                    "created_at": now,
                    "updated_at": now,
                    "content_at": now,
                },
                jobs,
                context,
            )
            for key, marker in new
        ]
        inserted = 0
        for batch in _batches(rows):
            # Counted from the returned rows: a single-row multi-VALUES insert that
            # conflicts reports a rowcount of -1, never 0.
            inserted += len(
                self._connection.execute(
                    pg_insert(jobs)
                    .values(list(batch))
                    .on_conflict_do_nothing(constraint="pdi_enrichment_jobs_pkey")
                    .returning(jobs.c.sha256)
                ).all()
            )
        return inserted

    def _clear(self, principal_id: str, key: EnrichmentKey) -> None:
        self._connection.execute(delete(facts_).where(self._of(facts_, principal_id, key)))
        self._connection.execute(delete(chunks_).where(self._of(chunks_, principal_id, key)))

    def reset_jobs(
        self,
        principal_id: str,
        changed: Sequence[tuple[EnrichmentKey, str, str, JobState]],
        now: datetime,
    ) -> int:
        """The input, prompt version or model changed: drop the work, start again.

        Only a resting job is reset; a leased one is left to its pass, and the next
        pass sees the change again.
        """
        reset = 0
        for key, marker, reason, status in changed:
            row = self._connection.execute(
                update(jobs)
                .where(self._of(jobs, principal_id, key), jobs.c.status.in_(_RESTING))
                .values(
                    **_CLEARED,
                    status=status.value,
                    input_marker=marker,
                    reason=reason,
                    model_state=None if status is JobState.EMPTY else ModelState.PENDING.value,
                    updated_at=now,
                    content_at=now,
                )
                .returning(jobs.c.sha256)
            ).first()
            if row is not None:
                self._clear(principal_id, key)
                reset += 1
        return reset

    def claim(
        self,
        principal_id: str,
        keys: Sequence[EnrichmentKey],
        *,
        lease_until: datetime,
        now: datetime,
    ) -> set[EnrichmentKey]:
        """Lease the picked jobs (`claimed`, remembering the status each was claimed from)."""
        claimed: set[EnrichmentKey] = set()
        for key in keys:
            row = self._connection.execute(
                update(jobs)
                .where(self._of(jobs, principal_id, key), jobs.c.status.in_(_CLAIMABLE))
                .values(
                    status=JobState.CLAIMED.value,
                    claimed_from=jobs.c.status,
                    lease_until=lease_until,
                    updated_at=now,
                )
                .returning(jobs.c.sha256)
            ).first()
            if row is not None:
                claimed.add(key)
        return claimed

    def start(
        self, principal_id: str, key: EnrichmentKey, *, lease_until: datetime, now: datetime
    ) -> bool:
        return bool(
            self._connection.execute(
                update(jobs)
                .where(self._of(jobs, principal_id, key), jobs.c.status == JobState.CLAIMED.value)
                .values(
                    status=JobState.ENRICHING.value,
                    lease_until=lease_until,
                    started_at=now,
                    updated_at=now,
                )
            ).rowcount
        )

    def release(self, principal_id: str, keys: Sequence[EnrichmentKey], now: datetime) -> int:
        """Return unstarted (`claimed`) claims to the status they were claimed from."""
        released = 0
        for key in keys:
            released += self._connection.execute(
                update(jobs)
                .where(self._of(jobs, principal_id, key), jobs.c.status == JobState.CLAIMED.value)
                .values(
                    status=func.coalesce(jobs.c.claimed_from, JobState.QUEUED.value),
                    claimed_from=None,
                    lease_until=None,
                    updated_at=now,
                )
            ).rowcount
        return released

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]:
        """Expired leases: `claimed` back to its prior status; `enriching` is a counted
        failure (`failed` after `MAX_FAILURES`); the stored notes and summary stand."""
        recovered: Counter[str] = Counter()
        recovered["lease_requeued"] += self._connection.execute(
            update(jobs)
            .where(
                self._all(principal_id),
                jobs.c.status == JobState.CLAIMED.value,
                jobs.c.lease_until < now,
            )
            .values(
                status=func.coalesce(jobs.c.claimed_from, JobState.QUEUED.value),
                claimed_from=None,
                lease_until=None,
                updated_at=now,
            )
        ).rowcount
        stuck = self._connection.execute(
            select(jobs)
            .where(
                self._all(principal_id),
                jobs.c.status == JobState.ENRICHING.value,
                jobs.c.lease_until < now,
            )
            .with_for_update()
        ).all()
        for row in stuck:
            mapping = row._mapping
            key = _key_of(row)
            failures = mapping["failures"] + 1
            exhausted = failures >= MAX_FAILURES
            self._connection.execute(
                update(jobs)
                .where(self._of(jobs, principal_id, key))
                .values(
                    status=(
                        JobState.FAILED.value
                        if exhausted
                        else mapping["claimed_from"] or JobState.QUEUED.value
                    ),
                    reason="retries_exhausted" if exhausted else "lease_expired",
                    attempts=mapping["attempts"] + 1,
                    failures=failures,
                    next_attempt_at=None if exhausted else backoff(failures, now),
                    lease_until=None,
                    claimed_from=None,
                    finished_at=now,
                    updated_at=now,
                )
            )
            recovered["lease_retries_exhausted" if exhausted else "lease_expired"] += 1
        return recovered

    # --- one run ------------------------------------------------------------------

    def _upsert_chunks(
        self, principal_id: str, key: EnrichmentKey, records: Sequence[ChunkRecord]
    ) -> None:
        context = capture_context(principal_id)
        for record in records:
            values = principal_bound_values(
                {
                    "project_id": key[0],
                    "sha256": key[1],
                    "extractor_id": key[2],
                    "extractor_version": key[3],
                    "enricher_id": key[4],
                    "enricher_version": key[5],
                    "level": record.level,
                    "chunk_index": record.index,
                    "first_ordinal": record.first_ordinal,
                    "last_ordinal": record.last_ordinal,
                    "chars": record.chars,
                    "covers": list(record.covers),
                    "notes_text": record.notes_text,
                    "notes_evidence": list(record.notes_evidence),
                    "facts": [fact.to_json() for fact in record.facts],
                    "prompt_version": record.prompt_version,
                    "model_name": record.model,
                    "done_at": record.done_at,
                    "read": record.read,
                    "failures": record.failures,
                },
                chunks_,
                context,
            )
            statement = pg_insert(chunks_).values(values)
            changed = {
                name: statement.excluded[name]
                for name in (
                    "first_ordinal",
                    "last_ordinal",
                    "chars",
                    "covers",
                    "notes_text",
                    "notes_evidence",
                    "facts",
                    "prompt_version",
                    "model_name",
                    "done_at",
                    "read",
                    "failures",
                )
            }
            self._connection.execute(
                statement.on_conflict_do_update(
                    constraint="pdi_enrichment_chunks_pkey", set_=changed
                )
            )

    def _replace_facts(self, principal_id: str, key: EnrichmentKey, result: RunResult) -> None:
        stored = result.facts or ()
        self._connection.execute(delete(facts_).where(self._of(facts_, principal_id, key)))
        context = capture_context(principal_id)
        rows = [
            principal_bound_values(
                {
                    "project_id": key[0],
                    "sha256": key[1],
                    "extractor_id": key[2],
                    "extractor_version": key[3],
                    "enricher_id": key[4],
                    "enricher_version": key[5],
                    "fact_id": item.fact_id,
                    "ordinal": ordinal,
                    "kind": item.fact.kind.value,
                    "subject": item.fact.subject,
                    "value": item.fact.value,
                    "unit": item.fact.unit,
                    "date": item.fact.date,
                    "condition": item.fact.condition,
                    "modality": item.fact.modality.value,
                    "polarity": item.fact.polarity.value,
                    "conflict_group": item.conflict_group,
                    "evidence": [ref.to_json() for ref in item.fact.evidence],
                    "method": "local_model",
                    "model_name": item.fact.model,
                    "prompt_version": item.fact.prompt_version,
                },
                facts_,
                context,
            )
            for ordinal, item in enumerate(stored, 1)
        ]
        for batch in _batches(rows):
            self._connection.execute(facts_.insert(), list(batch))

    def finish(self, principal_id: str, key: EnrichmentKey, result: RunResult) -> None:
        """Record one run: its chunks, facts and summary, and the job's new state."""
        row = self._connection.execute(
            select(jobs).where(self._of(jobs, principal_id, key)).with_for_update()
        ).first()
        if row is None:
            return
        mapping = row._mapping
        finished = result.finished_at or result.started_at
        values: dict[str, object] = {
            "status": result.status.value,
            "reason": result.reason,
            "lease_until": None,
            "claimed_from": None,
            "attempts": mapping["attempts"] + 1,
            "next_attempt_at": result.next_attempt_at,
            "model_state": None if result.model_state is None else result.model_state.value,
            "model_failures": result.model_failures,
            "model_outages": result.model_outages,
            "model_next_attempt_at": result.model_next_attempt_at,
            "model_calls": mapping["model_calls"] + result.calls,
            "model_ms": mapping["model_ms"] + result.model_ms,
            "prompt_version": result.prompt_version,
            "model_name": result.model,
            "finished_at": finished,
            "updated_at": finished,
        }
        if result.failure:
            failures = mapping["failures"] + 1
            values["failures"] = failures
            if failures >= MAX_FAILURES:
                values.update(
                    status=JobState.FAILED.value, reason="retries_exhausted", next_attempt_at=None
                )
            self._connection.execute(
                update(jobs).where(self._of(jobs, principal_id, key)).values(values)
            )
            return
        values["failures"] = 0
        if result.runtime_version:
            values["runtime_version"] = result.runtime_version[:128]
        if result.reset_chunks:
            self._clear(principal_id, key)
            values.update(_CLEARED)
            values.update(
                prompt_version=result.prompt_version,
                model_name=result.model,
                model_failures=result.model_failures,
                model_outages=result.model_outages,
                model_next_attempt_at=result.model_next_attempt_at,
                runtime_version=(result.runtime_version or None),
            )
        if result.chunks:
            self._upsert_chunks(principal_id, key, result.chunks)
        if result.keep_digests is not None:
            kept = sorted(result.keep_digests)
            stale = delete(chunks_).where(self._of(chunks_, principal_id, key), chunks_.c.level > 1)
            if kept:
                stale = stale.where(tuple_(chunks_.c.level, chunks_.c.chunk_index).not_in(kept))
            self._connection.execute(stale)
        if result.facts is not None:
            self._replace_facts(principal_id, key, result)
        changed = result.reset_chunks or result.facts is not None or result.summary is not None
        if changed and finished is not None:
            values["content_at"] = finished
        coverage = result.coverage
        if coverage is not None:
            values.update(
                plan_marker=result.plan_marker,
                tier=coverage.tier.value,
                chars_total=coverage.chars_total,
                chars_read=coverage.chars_read,
                passages_total=coverage.passages_total,
                passages_read=coverage.passages_read,
                chunks_total=coverage.chunks_total,
                chunks_done=coverage.chunks_done,
                chunks_failed=coverage.chunks_failed,
                sections_total=coverage.sections_total,
                sections_read=coverage.sections_read,
                complete=coverage.complete,
                next_chunk=coverage.chunks_done,
            )
        summary = result.summary
        if summary is not None:
            values.update(
                summary_text=summary.text,
                summary_scope=summary.scope,
                summary_evidence=[dict(item) for item in summary.evidence],
                topics=list(summary.topics),
            )
            if result.status is JobState.ENRICHED:
                values["enriched_at"] = finished
        dropped = Counter({str(k): int(v) for k, v in (mapping["dropped"] or {}).items()})
        if result.reset_chunks:
            dropped = Counter()
        dropped.update(result.dropped)
        values["dropped"] = dict(sorted(dropped.items()))
        values["telemetry"] = _telemetry(
            {} if result.reset_chunks else (mapping["telemetry"] or {}), result.telemetry
        )
        self._connection.execute(
            update(jobs).where(self._of(jobs, principal_id, key)).values(values)
        )

    # --- status -------------------------------------------------------------------

    def library_counts(
        self, principal_id: str, project_id: str | None, *, extended: bool = False
    ) -> list[dict[str, object]]:
        """Per library: files by enrichment job status, model stage and coverage.

        A file counts under the job its bytes and current extractor profile key to,
        under the current enricher version; a stably hashed file without one is
        `not_enqueued`. Ids and counts only.
        """
        queue = self.jobs(principal_id)
        libraries: dict[tuple[str, str], dict[str, Counter[str]]] = {}
        for file in self.stable_observations(principal_id):
            if project_id is not None and file.project_id != project_id:
                continue
            entry = libraries.setdefault(
                (file.project_id, file.drive_id),
                {"by_status": Counter(), "by_model": Counter(), "by_coverage": Counter()},
            )
            extractor, _ = select_extractor(file.path, extended=extended)
            job = queue.get(
                (
                    file.project_id,
                    file.sha256,
                    extractor.extractor_id,
                    extractor.version,
                    ENRICHER_ID,
                    ENRICHER_VERSION,
                )
            )
            if job is None:
                entry["by_status"]["not_enqueued"] += 1
                continue
            entry["by_status"][job.status.value] += 1
            if job.status is not JobState.EMPTY:
                entry["by_model"][job.model_state.value] += 1
            if job.complete:
                entry["by_coverage"]["complete"] += 1
            elif job.chunks_done:
                entry["by_coverage"]["partial"] += 1
            else:
                entry["by_coverage"]["unread"] += 1
        return [
            {
                "project_id": project,
                "drive_id": drive,
                "by_status": dict(sorted(entry["by_status"].items())),
                "by_model_state": dict(sorted(entry["by_model"].items())),
                "by_coverage": dict(sorted(entry["by_coverage"].items())),
            }
            for (project, drive), entry in sorted(libraries.items())
        ]

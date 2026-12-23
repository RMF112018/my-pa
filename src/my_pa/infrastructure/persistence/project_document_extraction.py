"""Persistence of native extraction jobs, attempts and staged passages (WP-PDI-10).

Revision 6a1d0c3e9b47. `SqlProjectDocumentExtractionStore` is the store
`application.project_document_extraction` composes: it reads WP-PDI-9's stable
observations of enabled mirror roots (and whether a `verified` binding names
each exact path and version), and writes the job queue, its attempts and the
privately staged passages. Nothing here is read by the WP-PDI-3 reads: staged
passages are never current content.

Every statement is partitioned as the WP-PDI-1 catalog's are: reads and
updates through `partition_criterion` (the inherited `_mine`, which also names
the project, or directly for the Principal's whole queue), joins through
`matching_partition_criterion`, inserts through `principal_bound_values`.
"""

from __future__ import annotations

import itertools
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    Text,
    and_,
    case,
    cast,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row
from sqlalchemy.sql.elements import ColumnElement

from my_pa.domain.project_documents.containers import ITEM_LOCATOR, SPAN_LOCATOR
from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    CONTAINER_EXTRACTORS,
    COVERAGE_METADATA_ONLY,
    COVERAGE_UNAVAILABLE,
    HELD_MEMORY,
    LEASE_SUSPECTED,
    LEGACY_ENCRYPTED,
    LEGACY_GAP_PATTERN,
    LEGACY_RESUMABLE,
    LIMIT_ONLY_FAILURE_REASONS,
    MAX_FAILURES,
    PAGE_PENDING_METHOD,
    PAGES_PENDING,
    PENDING,
    PROGRESS_LOCATOR,
    RETRIES_EXHAUSTED,
    Candidate,
    CheckpointSource,
    JobKey,
    JobOutcome,
    JobRow,
    JobStatus,
    NewJob,
    ObservedFile,
    PageCheckpoint,
    ResumableDocument,
    Unit,
    backoff,
    select_extractor,
    staged_gaps,
)
from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.mirror_sync import LocalState
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    project_document_extraction_attempts,
    project_document_extraction_checkpoints,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_mirror_bindings,
    project_document_mirror_observations,
    project_document_mirror_roots,
)

__all__ = ["SqlProjectDocumentExtractionStore", "resumable_documents"]

jobs = project_document_extraction_jobs
attempts = project_document_extraction_attempts
passages = project_document_extraction_passages
checkpoints = project_document_extraction_checkpoints
observations = project_document_mirror_observations
roots = project_document_mirror_roots
bindings = project_document_mirror_bindings

_BATCH: Final = 1000
_HOLDS_CURRENT_PASSAGES: Final = frozenset({JobStatus.STAGED, JobStatus.PARTIAL})
#: The statuses no later pass resumes: a job in one holds no checkpoints.
_TERMINAL: Final = (JobStatus.FAILED.value, JobStatus.UNSUPPORTED.value)
#: The resting statuses a pass may claim; the claim remembers which (`claimed_from`).
_CLAIMABLE: Final = (
    JobStatus.ELIGIBLE.value,
    JobStatus.DEFERRED.value,
    JobStatus.PARTIAL.value,
)


def _batches[T](rows: Sequence[T]) -> list[Sequence[T]]:
    return [rows[start : start + _BATCH] for start in range(0, len(rows), _BATCH)]


def _limit_failure() -> ColumnElement[bool]:
    """WP-NIX-6: a job `failed` (`retries_exhausted`) whose every earlier attempt
    was deferred by a limit (`LIMIT_ONLY_FAILURE_REASONS`), so it failed only under
    the rule before WP-PDI-20d (`due(..., limit_failure=True)`)."""
    other = exists(
        select(attempts.c.attempt).where(
            attempts.c.principal_id == jobs.c.principal_id,
            attempts.c.project_id == jobs.c.project_id,
            attempts.c.sha256 == jobs.c.sha256,
            attempts.c.extractor_id == jobs.c.extractor_id,
            attempts.c.extractor_version == jobs.c.extractor_version,
            attempts.c.reason != RETRIES_EXHAUSTED,
            or_(
                attempts.c.reason.is_(None),
                attempts.c.reason.not_in(sorted(LIMIT_ONLY_FAILURE_REASONS)),
            ),
        )
    )
    return and_(
        jobs.c.status == JobStatus.FAILED.value,
        jobs.c.reason == RETRIES_EXHAUSTED,
        ~other,
    )


def _key_of(row: Row[Any]) -> JobKey:
    return (row.project_id, row.sha256, row.extractor_id, row.extractor_version)


class SqlProjectDocumentExtractionStore(SqlProjectDocumentStore):
    """The extraction queue over one connection (one transaction), partitioned per call."""

    def __init__(self, connection: Connection) -> None:
        super().__init__(connection)

    def _all(self, principal_id: str) -> ColumnElement[bool]:
        return partition_criterion(jobs, capture_context(principal_id))

    def _job(self, principal_id: str, key: JobKey) -> ColumnElement[bool]:
        project, sha, extractor, version = key
        return and_(
            self._mine(jobs, principal_id, project),
            jobs.c.sha256 == sha,
            jobs.c.extractor_id == extractor,
            jobs.c.extractor_version == version,
        )

    # --- the input: stable observations -----------------------------------------

    def stable_observations(self, principal_id: str) -> list[ObservedFile]:
        """Every hashed observation of an enabled root, with its binding and age class."""
        context = capture_context(principal_id)
        verified = exists(
            select(bindings.c.item_id).where(
                matching_partition_criterion(bindings, observations),
                bindings.c.project_id == observations.c.project_id,
                bindings.c.drive_id == observations.c.drive_id,
                bindings.c.mirror_path == observations.c.path,
                bindings.c.local_version == observations.c.version,
                bindings.c.status == BindingStatus.VERIFIED.value,
            )
        )
        first = (
            select(jobs.c.project_id, func.min(jobs.c.created_at).label("began"))
            .where(partition_criterion(jobs, context))
            .group_by(jobs.c.project_id)
            .subquery("began")
        )
        rows = self._connection.execute(
            select(
                observations.c.project_id,
                observations.c.drive_id,
                roots.c.workspace_id,
                observations.c.path,
                observations.c.version,
                observations.c.size,
                observations.c.sha256,
                observations.c.version_seen_at,
                verified.label("verified"),
                first.c.began,
            )
            .select_from(
                observations.join(
                    roots,
                    and_(
                        matching_partition_criterion(roots, observations),
                        roots.c.project_id == observations.c.project_id,
                        roots.c.drive_id == observations.c.drive_id,
                    ),
                ).outerjoin(first, first.c.project_id == observations.c.project_id)
            )
            .where(
                partition_criterion(observations, context),
                observations.c.state == LocalState.HASHED.value,
                observations.c.sha256.is_not(None),
                roots.c.enabled.is_(True),
            )
            .order_by(observations.c.project_id, observations.c.drive_id, observations.c.path)
        ).all()
        return [
            ObservedFile(
                project_id=row.project_id,
                drive_id=row.drive_id,
                workspace_id=row.workspace_id,
                path=row.path,
                version=row.version,
                size=row.size,
                sha256=row.sha256,
                seen_at=row.version_seen_at,
                verified=bool(row.verified),
                fresh=row.began is not None and row.version_seen_at > row.began,
            )
            for row in rows
        ]

    # --- the queue ----------------------------------------------------------------

    def jobs(self, principal_id: str, profiles: Sequence[tuple[str, str]]) -> dict[JobKey, JobRow]:
        """The Principal's jobs under the current profiles."""
        rows = self._connection.execute(
            select(jobs, _limit_failure().label("limit_failure")).where(
                self._all(principal_id),
                tuple_(jobs.c.extractor_id, jobs.c.extractor_version).in_(list(profiles)),
            )
        ).all()
        return {
            _key_of(row): JobRow(
                key=_key_of(row),
                size=row.size,
                status=JobStatus(row.status),
                reason=row.reason,
                next_attempt_at=row.next_attempt_at,
                attempts=row.attempts,
                failures=row.failures,
                passages=row.passages,
                staged_attempt=row.staged_attempt,
                inspected_units=row.inspected_units,
                gaps=tuple(str(gap) for gap in row.gaps or ()),
                lease_expiries=row.lease_expiries,
                password_set=row.password_set,
                limit_failure=bool(row.limit_failure),
            )
            for row in rows
        }

    def insert_jobs(self, principal_id: str, new: Sequence[NewJob], now: datetime) -> int:
        context = capture_context(principal_id)
        values = [
            principal_bound_values(
                {
                    "project_id": job.key[0],
                    "sha256": job.key[1],
                    "extractor_id": job.key[2],
                    "extractor_version": job.key[3],
                    "size": job.size,
                    "status": job.status.value,
                    "reason": job.reason,
                    "attempts": 0,
                    "failures": 0,
                    "coverage": (
                        COVERAGE_METADATA_ONLY if job.status is JobStatus.UNSUPPORTED else None
                    ),
                    "pages": 0,
                    "ocr_pages": 0,
                    "passages": 0,
                    "chars": 0,
                    "truncated": False,
                    "gaps": [],
                    "created_at": now,
                    "updated_at": now,
                },
                jobs,
                context,
            )
            for job in new
        ]
        inserted = 0
        for batch in _batches(values):
            inserted += self._connection.execute(
                pg_insert(jobs)
                .values(list(batch))
                .on_conflict_do_nothing(constraint="project_document_extraction_jobs_pkey")
            ).rowcount
        return inserted

    def claim(
        self, principal_id: str, keys: Sequence[JobKey], *, lease_until: datetime, now: datetime
    ) -> set[JobKey]:
        """Lease the picked jobs (`queued`, remembering the status each was claimed from).

        WP-PDI-20e corrective 1: a job `failed` on `archive_limits_exceeded` (before
        an archive bound only deferred) is claimable too, reopened as `deferred`
        (`claimed_from`), so a released claim leaves it waiting, never failed.
        WP-PDI-22: a job `unsupported` on the legacy `encrypted` reason is
        claimable too, reopened as `eligible`, so a released claim leaves it due.
        """
        claimed: set[JobKey] = set()
        reopened = or_(
            and_(
                jobs.c.status == JobStatus.FAILED.value,
                jobs.c.reason == ARCHIVE_LIMITS_EXCEEDED,
            ),
            and_(
                jobs.c.status == JobStatus.UNSUPPORTED.value,
                jobs.c.reason == LEGACY_ENCRYPTED,
            ),
            # WP-NIX-6: failed on limits alone, before a limit only deferred.
            _limit_failure(),
        )
        for key in keys:
            row = self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key), or_(jobs.c.status.in_(_CLAIMABLE), reopened))
                .values(
                    status=JobStatus.QUEUED.value,
                    claimed_from=case(
                        (jobs.c.status == JobStatus.FAILED.value, JobStatus.DEFERRED.value),
                        (jobs.c.status == JobStatus.UNSUPPORTED.value, JobStatus.ELIGIBLE.value),
                        else_=jobs.c.status,
                    ),
                    lease_until=lease_until,
                    updated_at=now,
                    # WP-NIX-6: a limit-only failure starts its count again.
                    failures=case((_limit_failure(), 0), else_=jobs.c.failures),
                )
                .returning(jobs.c.sha256)
            ).first()
            if row is not None:
                claimed.add(key)
        return claimed

    def start(
        self,
        principal_id: str,
        key: JobKey,
        source: Candidate,
        *,
        lease_until: datetime,
        now: datetime,
    ) -> bool:
        return bool(
            self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key), jobs.c.status == JobStatus.QUEUED.value)
                .values(
                    status=JobStatus.EXTRACTING.value,
                    lease_until=lease_until,
                    source_drive_id=source.drive_id,
                    source_path=source.path,
                    source_version=source.version,
                    updated_at=now,
                )
            ).rowcount
        )

    def release(self, principal_id: str, keys: Sequence[JobKey], now: datetime) -> int:
        """Return unstarted (`queued`) claims to the status they were claimed from.

        Their retry time is kept. A job already `extracting` is never released: the
        pass records its outcome (a counted failure if it raised), or, if the pass
        died, lease recovery counts the failure.
        """
        released = 0
        for key in keys:
            released += self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key), jobs.c.status == JobStatus.QUEUED.value)
                .values(
                    status=func.coalesce(jobs.c.claimed_from, JobStatus.ELIGIBLE.value),
                    claimed_from=None,
                    lease_until=None,
                    updated_at=now,
                )
            ).rowcount
        return released

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]:
        """Expired leases: `queued` back to its prior status; `extracting` is a counted failure."""
        recovered: Counter[str] = Counter()
        recovered["lease_requeued"] += self._connection.execute(
            update(jobs)
            .where(
                self._all(principal_id),
                jobs.c.status == JobStatus.QUEUED.value,
                jobs.c.lease_until < now,
            )
            .values(
                status=func.coalesce(jobs.c.claimed_from, JobStatus.ELIGIBLE.value),
                claimed_from=None,
                lease_until=None,
                updated_at=now,
            )
        ).rowcount
        stuck = self._connection.execute(
            select(jobs)
            .where(
                self._all(principal_id),
                jobs.c.status == JobStatus.EXTRACTING.value,
                jobs.c.lease_until < now,
            )
            .with_for_update()
        ).all()
        context = capture_context(principal_id)
        for row in stuck:
            # WP-PDI-20d corrective 2: a lease that ran out (a restart, a deploy, the
            # pass process killed) is infrastructure, never a counted failure: the
            # job is deferred with its checkpoints kept, never `failed`. Corrective
            # 3: its expiries in a row back it off (capped at `BACKOFF_CAP`), so a
            # document that kills the pass process is not retried every pass.
            status = JobStatus.DEFERRED
            reason = "lease_expired"
            key = _key_of(row)
            expiries = row.lease_expiries + 1
            self._connection.execute(
                update(jobs)
                .where(self._job(principal_id, key))
                .values(
                    status=status.value,
                    reason=reason,
                    attempts=row.attempts + 1,
                    lease_expiries=expiries,
                    next_attempt_at=backoff(expiries, now),
                    lease_until=None,
                    claimed_from=None,
                    coverage=COVERAGE_UNAVAILABLE if row.coverage is None else row.coverage,
                    updated_at=now,
                )
            )
            self._connection.execute(
                attempts.insert().values(
                    principal_bound_values(
                        {
                            "project_id": key[0],
                            "sha256": key[1],
                            "extractor_id": key[2],
                            "extractor_version": key[3],
                            "attempt": row.attempts + 1,
                            "status": status.value,
                            "reason": reason,
                            "source_drive_id": row.source_drive_id,
                            "source_path": row.source_path,
                            "source_version": row.source_version,
                            "bytes_read": 0,
                            "pages": 0,
                            "ocr_pages": 0,
                            "engine_version": row.engine_version,
                            "started_at": min(row.updated_at, now),
                            "finished_at": now,
                            "duration_ms": 0,
                        },
                        attempts,
                        context,
                    )
                )
            )
            recovered[f"lease_{reason}"] += 1
            if expiries >= LEASE_SUSPECTED:
                recovered["lease_expired_suspected"] += 1
        return recovered

    def finish(
        self, principal_id: str, key: JobKey, source: Candidate | None, outcome: JobOutcome
    ) -> None:
        """Record one attempt and the job's new state; staged passages replace the old ones.

        An attempt that stages nothing (`deferred`, `failed`) keeps any passages an
        earlier attempt staged, with that attempt's coverage, counts and gaps:
        `staged_attempt` (below `attempts`) marks them as from the earlier attempt.
        A counted failure that is the `MAX_FAILURES`-th becomes `failed`
        (`retries_exhausted`). A job that ends `failed` or `unsupported` by a
        refusal of its bytes drops its checkpoints (WP-PDI-20b): no later pass
        resumes it. One that ran out of retries keeps them (WP-PDI-20d corrective
        2): settled pages are never discarded for a failure.
        """
        context = capture_context(principal_id)
        row = self._connection.execute(
            select(jobs).where(self._job(principal_id, key)).with_for_update()
        ).first()
        if row is None:
            return
        attempt = row.attempts + 1
        failures = row.failures + (1 if outcome.failure else 0)
        result = outcome.result
        staged = outcome.staged
        status, reason, retry_at = outcome.status, outcome.reason, outcome.next_attempt_at
        if outcome.failure and status is JobStatus.DEFERRED and failures >= MAX_FAILURES:
            # The `MAX_FAILURES`-th counted failure: no further retry.
            status, reason, retry_at = JobStatus.FAILED, "retries_exhausted", None
        values: dict[str, object] = {
            "status": status.value,
            "reason": reason,
            "attempts": attempt,
            "failures": failures,
            "lease_expiries": 0,  # finished: no lease ran out
            "next_attempt_at": retry_at,
            "lease_until": None,
            "claimed_from": None,
            "engine_version": outcome.engine_version,
            "updated_at": outcome.finished_at,
            # WP-PDI-22: which password set (its metadata fingerprint) was tried.
            "password_set": outcome.password_set,
        }
        if source is not None:
            values.update(
                source_drive_id=source.drive_id,
                source_path=source.path,
                source_version=source.version,
            )
        if result is not None and (staged is not None or row.passages == 0 or outcome.progress):
            values.update(
                total_units=result.total_units,
                inspected_units=result.inspected_units,
                pages=result.pages,
                ocr_pages=result.ocr_pages,
            )
        if staged is not None:
            self._connection.execute(delete(passages).where(self._passages_of(principal_id, key)))
            # Written in bounded batches as they are produced (WP-PDI-20e corrective
            # 1): a streamed staging (`StreamedStaging`) is never held whole; the
            # passage count and characters are counted as they are written.
            written = chars = 0
            rows = (
                principal_bound_values(
                    {
                        "project_id": key[0],
                        "sha256": key[1],
                        "extractor_id": key[2],
                        "extractor_version": key[3],
                        "ordinal": passage.ordinal,
                        "locator": passage.locator,
                        "text": passage.text,
                        "char_count": len(passage.text),
                        "char_start": passage.char_start,
                        "extraction_method": passage.extraction_method,
                        "coverage": passage.coverage,
                        "truncated": passage.truncated,
                        "ocr_confidence": passage.confidence,
                    },
                    passages,
                    context,
                )
                for passage in staged.passages
            )
            for batch in itertools.batched(rows, _BATCH):
                self._connection.execute(passages.insert(), list(batch))
                for staged_row in batch:
                    if staged_row["extraction_method"] != PAGE_PENDING_METHOD:
                        # Held pages' placeholders are staged as markers, never
                        # content (corrective 4): a job of them alone has no passages.
                        written += 1
                        chars += int(str(staged_row["char_count"]))
            values.update(
                coverage=staged.coverage,
                passages=written,
                chars=chars,
                truncated=staged.truncated,
                gaps=list(staged.gaps),
                staged_at=outcome.finished_at,
                staged_attempt=attempt,
            )
        elif outcome.progress and result is not None:
            # A deferred restage (WP-PDI-20e corrective 2): the job's gaps say how
            # far the attempt read; the staged passages stay as they are.
            values.update(gaps=list(staged_gaps(result.gaps)))
        elif row.passages == 0:
            values.update(
                coverage=(
                    COVERAGE_METADATA_ONLY
                    if outcome.status is JobStatus.UNSUPPORTED
                    else COVERAGE_UNAVAILABLE
                ),
                # Bounded as a staging's (`staged_gaps`): the table admits 1000.
                gaps=list(staged_gaps(result.gaps)) if result is not None else [],
            )
        self._connection.execute(update(jobs).where(self._job(principal_id, key)).values(values))
        if status.value in _TERMINAL and reason != "retries_exhausted":
            # Never resumed: a later version or extractor is another job.
            self.drop_checkpoints(principal_id, key)
        self._connection.execute(
            attempts.insert().values(
                principal_bound_values(
                    {
                        "project_id": key[0],
                        "sha256": key[1],
                        "extractor_id": key[2],
                        "extractor_version": key[3],
                        "attempt": attempt,
                        "status": status.value,
                        "reason": reason,
                        "source_drive_id": None if source is None else source.drive_id,
                        "source_path": None if source is None else source.path,
                        "source_version": None if source is None else source.version,
                        "bytes_read": outcome.bytes_read,
                        "pages": 0 if result is None else result.pages,
                        "ocr_pages": 0 if result is None else result.ocr_pages,
                        "engine_version": outcome.engine_version,
                        "started_at": outcome.started_at,
                        "finished_at": outcome.finished_at,
                        "duration_ms": outcome.duration_ms,
                    },
                    attempts,
                    context,
                )
            )
        )

    def _passages_of(self, principal_id: str, key: JobKey) -> ColumnElement[bool]:
        project, sha, extractor, version = key
        return and_(
            self._mine(passages, principal_id, project),
            passages.c.sha256 == sha,
            passages.c.extractor_id == extractor,
            passages.c.extractor_version == version,
        )

    # --- coverage -----------------------------------------------------------------

    def library_counts(
        self,
        principal_id: str,
        profiles: Sequence[tuple[str, str]],
        project_id: str | None,
        *,
        extended: bool = False,
    ) -> list[dict[str, object]]:
        """Per enabled library: files observed, awaiting a stable hash, and by job status.

        A file counts under the status of the job its bytes and current profile
        key to; a hashed file with no job yet is `not_enqueued`. Ids and counts only.
        """
        context = capture_context(principal_id)
        criterion = (
            partition_criterion(observations, context)
            if project_id is None
            else self._mine(observations, principal_id, project_id)
        )
        states = self._connection.execute(
            select(
                observations.c.project_id,
                observations.c.drive_id,
                observations.c.state,
                func.count(),
            )
            .select_from(
                observations.join(
                    roots,
                    and_(
                        matching_partition_criterion(roots, observations),
                        roots.c.project_id == observations.c.project_id,
                        roots.c.drive_id == observations.c.drive_id,
                    ),
                )
            )
            .where(criterion, roots.c.enabled.is_(True))
            .group_by(observations.c.project_id, observations.c.drive_id, observations.c.state)
        ).all()
        libraries: dict[tuple[str, str], dict[str, Any]] = defaultdict(
            lambda: {
                "files": 0,
                "awaiting_stable_hash": 0,
                "earlier_attempt_passages": 0,
                "by_status": Counter(),
            }
        )
        for project, drive, state, count in states:
            entry = libraries[(project, drive)]
            entry["files"] += count
            if state != LocalState.HASHED.value:
                entry["awaiting_stable_hash"] += count
        queue = self.jobs(principal_id, profiles)
        for file in self.stable_observations(principal_id):
            if project_id is not None and file.project_id != project_id:
                continue
            extractor, _ = select_extractor(file.path, extended=extended)
            job = queue.get(
                (file.project_id, file.sha256, extractor.extractor_id, extractor.version)
            )
            status = "not_enqueued" if job is None else job.status.value
            entry = libraries[(file.project_id, file.drive_id)]
            entry["by_status"][status] += 1
            if job is not None and job.passages and job.status not in _HOLDS_CURRENT_PASSAGES:
                # A retried `partial` that ended `deferred`/`failed` keeps the passages an
                # earlier attempt staged (`staged_attempt`): counted here, not hidden.
                entry["earlier_attempt_passages"] += 1
        return [
            {
                "project_id": project,
                "drive_id": drive,
                "files": entry["files"],
                "awaiting_stable_hash": entry["awaiting_stable_hash"],
                "earlier_attempt_passages": entry["earlier_attempt_passages"],
                "by_status": dict(sorted(entry["by_status"].items())),
            }
            for (project, drive), entry in sorted(libraries.items())
        ]

    def staged_passages(
        self, principal_id: str, key: JobKey
    ) -> list[dict[str, object]]:  # used by tests and WP-PDI-12
        rows = self._connection.execute(
            select(passages)
            .where(
                self._passages_of(principal_id, key),
                passages.c.extraction_method != PAGE_PENDING_METHOD,
            )
            .order_by(passages.c.ordinal)
        ).all()
        return [dict(row._mapping) for row in rows]

    # --- resumable page-range checkpoints (WP-PDI-20) -------------------------------

    def _checkpoints_of(self, principal_id: str, key: JobKey) -> ColumnElement[bool]:
        project, sha, extractor, version = key
        return and_(
            self._mine(checkpoints, principal_id, project),
            checkpoints.c.sha256 == sha,
            checkpoints.c.extractor_id == extractor,
            checkpoints.c.extractor_version == version,
        )

    def checkpoints(
        self,
        principal_id: str,
        key: JobKey,
        *,
        units: bool = True,
        after: int = 0,
        limit: int | None = None,
    ) -> list[tuple[CheckpointSource, PageCheckpoint]]:
        """The job's checkpoints in page order, each with the source it was read from.

        WP-PDI-20e corrective 1: `units=False` reads every column but the units
        (each checkpoint's `units` is empty), so a pass learns where it resumes
        without loading the text; `after` (a `first_page`) and `limit` read the
        checkpoints in bounded batches, to stage a long document from them.
        Corrective 2: a page's progress row (`progress_checkpoint`, one
        `PROGRESS_LOCATOR` unit: its read regions, never text) keeps its unit,
        so a paged document resumes its held pages from the light read too.
        """
        first = checkpoints.c.units.op("->")(0)
        progress_only = case(
            (
                # WP-PDI-25: a container's row keeps its state (`containers`), its
                # first unit, and none of the content units after it.
                first.op("->>")(0).in_([SPAN_LOCATOR, ITEM_LOCATOR]),
                func.jsonb_build_array(first),
            ),
            (
                and_(
                    func.jsonb_array_length(checkpoints.c.units) == 1,
                    checkpoints.c.units.op("->")(0).op("->>")(0) == PROGRESS_LOCATOR,
                ),
                checkpoints.c.units,
            ),
            else_=cast(literal("[]"), JSONB),
        ).label("units")
        columns = [c if units or c.name != "units" else progress_only for c in checkpoints.c]
        statement = (
            select(*columns)
            .where(self._checkpoints_of(principal_id, key), checkpoints.c.first_page > after)
            .order_by(checkpoints.c.first_page)
        )
        if limit is not None:
            statement = statement.limit(limit)
        rows = self._connection.execute(statement).all()
        return [
            (
                CheckpointSource(
                    row.source_drive_id, row.source_path, row.source_version, row.profile
                ),
                PageCheckpoint(
                    first_page=row.first_page,
                    last_page=row.last_page,
                    total_pages=row.total_pages,
                    units=tuple(
                        Unit(
                            str(locator),
                            str(text),
                            str(method),
                            None if score is None else float(score),
                        )
                        for locator, text, method, score in row.units
                    ),
                    inspected=row.inspected,
                    ocr_pages=row.ocr_pages,
                    gaps=tuple(str(gap) for gap in row.gaps),
                    truncated=row.truncated,
                ),
            )
            for row in rows
        ]

    def save_checkpoint(
        self,
        principal_id: str,
        key: JobKey,
        source: CheckpointSource,
        checkpoint: PageCheckpoint,
        now: datetime,
        *,
        lease_until: datetime,
        progressed: bool = True,
    ) -> bool:
        """Persist one settled range while this attempt holds the job.

        The attempt is named by its lease (`start` set `lease_until`, distinct per
        pass). `False` (nothing written) when the job is no longer `extracting` or
        is held under another lease: its lease was recovered and another attempt
        owns it, so a stale writer never adds a range. A row that records progress
        (`progressed`: settled pages or more reads, not only a held page's retry
        state) resets the job's counted failures (WP-PDI-20d corrective 2): its
        content is readable, so earlier crashes never add up to `failed`.
        """
        held = self._connection.execute(
            select(jobs.c.status)
            .where(
                self._job(principal_id, key),
                jobs.c.status == JobStatus.EXTRACTING.value,
                jobs.c.lease_until == lease_until,
            )
            .with_for_update()
        ).first()
        if held is None:
            return False
        values = principal_bound_values(
            {
                "project_id": key[0],
                "sha256": key[1],
                "extractor_id": key[2],
                "extractor_version": key[3],
                "first_page": checkpoint.first_page,
                "last_page": checkpoint.last_page,
                "total_pages": checkpoint.total_pages,
                "source_drive_id": source.drive_id,
                "source_path": source.path,
                "source_version": source.version,
                "profile": source.profile,
                "units": [
                    [unit.locator, unit.text, unit.method, unit.confidence]
                    for unit in checkpoint.units
                ],
                "inspected": checkpoint.inspected,
                "ocr_pages": checkpoint.ocr_pages,
                "gaps": list(checkpoint.gaps),
                "truncated": checkpoint.truncated,
                "created_at": now,
            },
            checkpoints,
            capture_context(principal_id),
        )
        statement = pg_insert(checkpoints).values(values)
        self._connection.execute(
            statement.on_conflict_do_update(
                constraint="project_document_extraction_checkpoints_pkey",
                set_={
                    name: statement.excluded[name]
                    for name in values
                    if name not in {"principal_id", "project_id", "sha256", "first_page"}
                    and not name.startswith("extractor_")
                },
            )
        )
        if progressed:
            # Progress resets the counted failures, never the lease expiries
            # (corrective 4): a document that reads a page and then kills the pass
            # process each time must still be backed off and scheduled last; only
            # a finished attempt (`finish`) resets them.
            self._connection.execute(
                update(jobs).where(self._job(principal_id, key)).values(failures=0)
            )
        return True

    def drop_checkpoints(self, principal_id: str, key: JobKey) -> int:
        return self._connection.execute(
            delete(checkpoints).where(self._checkpoints_of(principal_id, key))
        ).rowcount

    def prune_checkpoints(self, principal_id: str, live: Iterable[JobKey]) -> int:
        """Drop the checkpoints of jobs no current observation names (new bytes)."""
        current = set(live)
        held = self._connection.execute(
            select(
                checkpoints.c.project_id,
                checkpoints.c.sha256,
                checkpoints.c.extractor_id,
                checkpoints.c.extractor_version,
            )
            .where(partition_criterion(checkpoints, capture_context(principal_id)))
            .distinct()
        ).all()
        dropped = 0
        for row in held:
            key = (row.project_id, row.sha256, row.extractor_id, row.extractor_version)
            if key not in current:
                dropped += self.drop_checkpoints(principal_id, key)
        return dropped

    def resumable_documents(
        self,
        principal_id: str,
        profiles: Sequence[tuple[str, str]],
        project_id: str | None,
        checkpoint_profiles: Mapping[str, str] | None = None,
    ) -> list[ResumableDocument]:
        return resumable_documents(
            self._connection, principal_id, profiles, project_id, checkpoint_profiles
        )


def resumable_documents(
    connection: Connection,
    principal_id: str,
    profiles: Sequence[tuple[str, str]],
    project_id: str | None,
    checkpoint_profiles: Mapping[str, str] | None = None,
) -> list[ResumableDocument]:
    """Every job of `profiles` still being extracted over passes (`ResumableDocument`).

    A job holding current checkpoints while not terminal (`extracting` mid-resume,
    `deferred` on the page budget, `partial`, ...; never `failed` or
    `unsupported`), or a `partial` job whose reason is `pages_pending` or
    legacy-resumable (`LEGACY_RESUMABLE`). A checkpoint is current when it was
    read from the job's source (drive, path, local version) and, when
    `checkpoint_profiles` names the extractor's `checkpoint_profile`, under that
    profile: a stale one is discarded by the next pass, never resumed from.
    Shared by the extraction and the CONTENT writer status (WP-PDI-20b).
    """
    context = capture_context(principal_id)
    job_scope = and_(
        partition_criterion(jobs, context),
        tuple_(jobs.c.extractor_id, jobs.c.extractor_version).in_(list(profiles)),
    )
    if project_id is not None:
        job_scope = and_(job_scope, jobs.c.project_id == project_id)
    current = and_(
        matching_partition_criterion(checkpoints, jobs),
        checkpoints.c.project_id == jobs.c.project_id,
        checkpoints.c.sha256 == jobs.c.sha256,
        checkpoints.c.extractor_id == jobs.c.extractor_id,
        checkpoints.c.extractor_version == jobs.c.extractor_version,
        checkpoints.c.source_drive_id == jobs.c.source_drive_id,
        checkpoints.c.source_path == jobs.c.source_path,
        checkpoints.c.source_version == jobs.c.source_version,
        jobs.c.status.not_in(_TERMINAL),
    )
    if checkpoint_profiles:
        current = and_(
            current,
            or_(
                *(
                    and_(checkpoints.c.extractor_id == extractor, checkpoints.c.profile == profile)
                    for extractor, profile in sorted(checkpoint_profiles.items())
                )
            ),
        )
    rows = connection.execute(
        select(
            jobs.c.project_id,
            jobs.c.sha256,
            jobs.c.extractor_id,
            jobs.c.extractor_version,
            jobs.c.gaps,
        ).where(
            job_scope,
            or_(
                and_(
                    jobs.c.status == JobStatus.PARTIAL.value,
                    jobs.c.reason.in_(sorted({PAGES_PENDING, *LEGACY_RESUMABLE})),
                ),
                select(checkpoints.c.first_page).where(current).exists(),
            ),
        )
    ).all()
    ranges: dict[JobKey, list[tuple[int, int]]] = defaultdict(list)
    held: dict[JobKey, list[int]] = defaultdict(list)
    memory: dict[JobKey, list[int]] = defaultdict(list)
    totals: dict[JobKey, int] = {}
    for row in connection.execute(
        select(
            checkpoints.c.project_id,
            checkpoints.c.sha256,
            checkpoints.c.extractor_id,
            checkpoints.c.extractor_version,
            checkpoints.c.first_page,
            checkpoints.c.last_page,
            checkpoints.c.total_pages,
            # A page read in part is not a settled range (WP-PDI-20d, `progress_checkpoint`),
            # nor is a range holding a legacy gap a later pass reads again
            # (`holds_legacy_ocr_failure`); both still carry the page count.
            func.coalesce(
                func.jsonb_extract_path_text(checkpoints.c.units, "0", "0") == PROGRESS_LOCATOR,
                False,
            ).label("in_part"),
            cast(checkpoints.c.gaps, Text).op("~")(LEGACY_GAP_PATTERN).label("legacy"),
            # A page held for a later attempt (corrective 2): its progress JSON names
            # why (`held`); the settled chain steps over it. Parsed only for a
            # progress row (`CASE` evaluates the chosen branch alone): a settled
            # range's first unit is page text, not JSON.
            case(
                (
                    func.jsonb_extract_path_text(checkpoints.c.units, "0", "0") == PROGRESS_LOCATOR,
                    cast(func.jsonb_extract_path_text(checkpoints.c.units, "0", "1"), JSONB)
                    .op("->>")("held")
                    .is_not(None),
                ),
                else_=False,
            ).label("held"),
            # Why it is held (`HELD_MEMORY` is shown on its own, corrective 4).
            case(
                (
                    func.jsonb_extract_path_text(checkpoints.c.units, "0", "0") == PROGRESS_LOCATOR,
                    cast(func.jsonb_extract_path_text(checkpoints.c.units, "0", "1"), JSONB).op(
                        "->>"
                    )("held"),
                ),
                else_=None,
            ).label("held_why"),
            # WP-PDI-25: a container's rows are positions, never pages (`containers`).
            case(
                (
                    func.jsonb_extract_path_text(checkpoints.c.units, "0", "0") == ITEM_LOCATOR,
                    cast(func.jsonb_extract_path_text(checkpoints.c.units, "0", "1"), JSONB).op(
                        "->>"
                    )("cause"),
                ),
                else_=None,
            ).label("walk_cause"),
        )
        .select_from(checkpoints.join(jobs, current))
        .where(job_scope)
        .order_by(checkpoints.c.first_page)
    ):
        key = _key_of(row)
        if row.extractor_id in CONTAINER_EXTRACTORS:
            if row.walk_cause not in (None, PENDING):
                held[key].append(row.first_page)
            continue
        totals[key] = row.total_pages
        if not row.in_part and not row.legacy:
            ranges[key].append((row.first_page, row.last_page))
        elif row.in_part and row.held:
            held[key].append(row.first_page)
            if row.held_why == HELD_MEMORY:
                memory[key].append(row.first_page)
    return [
        ResumableDocument(
            gaps=tuple(str(gap) for gap in row.gaps or ()),
            ranges=tuple(ranges.get(_key_of(row), ())),
            total_pages=totals.get(_key_of(row)),
            held=tuple(held.get(_key_of(row), ())),
            held_memory=tuple(memory.get(_key_of(row), ())),
        )
        for row in rows
    ]

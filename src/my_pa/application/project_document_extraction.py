"""WP-PDI-10: durable native extraction and OCR of mirrored project documents (PDI-PLAT-21).

The input is WP-PDI-9's stable local observations: every `hashed` file of an
enabled mirror root (SHA-256 of bytes that did not change while read). This
service turns them into private staged passages, read only, through the same
composed files workspace store the mirror pass uses. It never writes the
workspace, never calls a model and never makes staged text current content.

**Jobs** are keyed by (project, SHA-256 of the stable bytes, extractor id,
extractor profile version) (`domain.project_documents.extraction`): the same
bytes under the same profile are extracted once, whatever their path, a move,
a new source eTag over identical bytes, or how many items bind to them; a
profile version bump re-queues only that extractor's documents. A file with no
real parser here gets an `unsupported` job with its reason and is never read.

**One pass** (`run`), under the step's lock, in order and each step restart-safe:

1. *Recover leases.* A `queued` job whose lease ran out returns to the status
   it was claimed from; an `extracting` one (a crash mid-document) is `deferred` (`lease_expired`)
   with backoff and counts as a failure, `failed` (`retries_exhausted`) after
   `MAX_FAILURES`.
2. *Enqueue* a job for each stably hashed observation whose key has none
   (bounded per pass).
3. *Schedule* the due jobs (`extraction.schedule`): verified current bindings
   first, then other hashed observations (private unbound staging); new or
   changed before backfill (an observation first seen after the project's
   first job is new); due retries after fresh work; round-robin across
   libraries. Each job is read from its best current observation.
4. *Extract,* within the pass budgets (files, bytes, pages, OCR pages, wall
   clock; a document is started only while time remains and then runs to its
   own per-document caps): the bytes are streamed from the store pinned to the
   observation's version into protected scratch while hashed; bytes that do not
   hash to the observation's SHA-256, or a version that moved, defer the job
   (`bytes_changed`) and nothing is staged. The scratch copy is deleted
   whatever happens. The result is staged in one transaction with its attempt.
   Each document runs in its own child process with a hard wall clock and
   memory and CPU limits (`isolated.IsolatedExtractors`): a document that
   overruns is killed and `deferred` (`extraction_timeout`, `resource_limit`),
   a counted failure. Every byte read counts against the byte budget whatever
   the outcome; a PDF or image is not read once the pass's page or OCR
   allowance is spent; the pass deadline is checked between documents and
   between OCR pages (the rest of a document's pages are a retryable
   `pass_deadline` gap). Once a job is started its outcome is always recorded:
   anything that raises (extractor, staging, recording) is a counted
   `extractor_error`. A scratch directory that cannot be made or is not private
   stops the pass (`scratch_unavailable`).
5. *Release* the claims the pass did not start (still `queued`) to the status
   each was claimed from (a `partial` or `deferred` job stays so).

`run(dry_run=True)` reads the queue and prints what would be enqueued and
extracted, with the budgets; it writes nothing and reads no file.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final, Protocol

from my_pa.contracts.ports import FileWorkspaceStore, FileWorkspaceUnavailableError
from my_pa.domain.common.time import utc_now
from my_pa.domain.files.errors import FilesDomainError, FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.project_documents.extraction import (
    COUNTED_FAILURES,
    EXTRACTORS,
    SOURCE_RETRY,
    BudgetWaitError,
    Candidate,
    ExtractionLimits,
    ExtractionResult,
    JobKey,
    JobOutcome,
    JobRow,
    JobStatus,
    NewJob,
    ObservedFile,
    PassAllowance,
    ScratchUnavailableError,
    StagedDocument,
    backoff,
    due,
    schedule,
    select_extractor,
    stage,
)

__all__ = [
    "CURRENT_PROFILES",
    "CapturedFile",
    "DocumentExtractors",
    "ExtractionLockedError",
    "ExtractionReport",
    "ExtractionSettings",
    "ExtractionStore",
    "ProjectDocumentExtraction",
    "ScratchSpace",
]

#: Every extractor's current `(id, version)`: only these jobs are worked and counted.
CURRENT_PROFILES: Final = tuple(
    (extractor.extractor_id, extractor.version) for extractor in EXTRACTORS.values()
)
#: How long a claimed job is leased beyond the pass budget (a document overruns by one).
LEASE_MARGIN: Final = timedelta(minutes=30)
#: A job too large for any pass waits here until the limits change.
OVER_LIMIT: Final = "exceeds_file_byte_limit"
#: A store refusal that means the observed bytes are no longer at the path.
_CHANGED: Final = frozenset({FilesReason.EXTERNAL_CHANGE_DETECTED, FilesReason.NOT_FOUND})


class ExtractionLockedError(Exception):
    """Another pass holds the extraction lock."""


@dataclass(frozen=True, slots=True)
class ExtractionSettings:
    """The pass budgets and per-document limits (`MY_PA_PDI_EXTRACTION_*`)."""

    max_files: int = 50
    max_bytes: int = 1024**3
    max_pages: int = 2000
    max_ocr_pages: int = 100
    max_seconds: float = 120.0
    max_file_bytes: int = 256 * 1024**2
    max_enqueue: int = 20_000
    limits: ExtractionLimits = field(default_factory=ExtractionLimits)

    @property
    def document_limits(self) -> ExtractionLimits:
        """Per-document caps never above the pass budgets (so nothing waits forever)."""
        return replace(
            self.limits,
            max_document_pages=min(self.limits.max_document_pages, self.max_pages),
            max_document_ocr_pages=min(self.limits.max_document_ocr_pages, self.max_ocr_pages),
        )

    @property
    def file_byte_limit(self) -> int:
        return min(self.max_file_bytes, self.max_bytes)


class ExtractionStore(Protocol):
    """The persistence the service needs (`SqlProjectDocumentExtractionStore`)."""

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]: ...

    def stable_observations(self, principal_id: str) -> list[ObservedFile]: ...

    def jobs(
        self, principal_id: str, profiles: Sequence[tuple[str, str]]
    ) -> dict[JobKey, JobRow]: ...

    def insert_jobs(self, principal_id: str, jobs: Sequence[NewJob], now: datetime) -> int: ...

    def claim(
        self, principal_id: str, keys: Sequence[JobKey], *, lease_until: datetime, now: datetime
    ) -> set[JobKey]: ...

    def start(
        self,
        principal_id: str,
        key: JobKey,
        source: Candidate,
        *,
        lease_until: datetime,
        now: datetime,
    ) -> bool: ...

    def finish(
        self, principal_id: str, key: JobKey, source: Candidate | None, outcome: JobOutcome
    ) -> None: ...

    def release(self, principal_id: str, keys: Sequence[JobKey], now: datetime) -> int: ...

    def library_counts(
        self, principal_id: str, profiles: Sequence[tuple[str, str]], project_id: str | None
    ) -> list[dict[str, object]]: ...


class CapturedFile(Protocol):
    @property
    def path(self) -> Path: ...

    @property
    def size(self) -> int: ...

    @property
    def sha256(self) -> str: ...


class ScratchSpace(Protocol):
    """Protected private scratch (`infrastructure.document_extraction.scratch`).

    `prepare` and `capture` raise `ScratchUnavailableError` when the directory
    cannot be made or is not private.
    """

    def prepare(self) -> None: ...

    def capture(
        self, chunks: Iterable[bytes], *, max_bytes: int
    ) -> AbstractContextManager[CapturedFile]: ...


class DocumentExtractors(Protocol):
    """The native extractors (`infrastructure.document_extraction.extractors`)."""

    @property
    def ocr_available(self) -> bool: ...

    def engine_versions(self) -> Mapping[str, str | None]: ...

    def engine_version(self, extractor_id: str) -> str | None: ...

    def extract(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None = None,
    ) -> ExtractionResult: ...


@dataclass(slots=True)
class ExtractionReport:
    """Counts of one pass (ids, states and counts only), and a dry run's plan."""

    counts: Counter[str] = field(default_factory=Counter)
    plan: list[dict[str, object]] = field(default_factory=list)
    budgets: dict[str, object] = field(default_factory=dict)


class _ChangedError(Exception):
    """The bytes read are not the observation's stable bytes."""


class ProjectDocumentExtraction:
    """The bounded extraction pass (module docstring)."""

    def __init__(
        self,
        *,
        stores: Callable[[str], FileWorkspaceStore],
        sessions: Callable[[], AbstractContextManager[ExtractionStore]],
        extractors: DocumentExtractors,
        scratch: ScratchSpace,
        settings: ExtractionSettings,
        clock: Callable[[], datetime] = utc_now,
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        self._stores = stores
        self._sessions = sessions
        self._extractors = extractors
        self._scratch = scratch
        self._settings = settings
        self._clock = clock
        self._lock = lock if lock is not None else (lambda: nullcontext(True))

    # --- reporting ----------------------------------------------------------------

    def budgets(self) -> dict[str, object]:
        settings = self._settings
        limits = settings.document_limits
        versions = self._extractors.engine_versions()
        return {
            "max_files": settings.max_files,
            "max_bytes": settings.max_bytes,
            "max_pages": settings.max_pages,
            "max_ocr_pages": settings.max_ocr_pages,
            "max_seconds": settings.max_seconds,
            "max_file_bytes": settings.file_byte_limit,
            "max_document_pages": limits.max_document_pages,
            "max_document_ocr_pages": limits.max_document_ocr_pages,
            "max_passages": limits.max_passages,
            "max_passage_chars": limits.max_passage_chars,
            "max_document_chars": limits.max_document_chars,
            "ocr_engine": versions.get("ocr") or "unavailable",
            "pdf_engine": versions.get("pdf"),
            "profiles": dict(sorted(CURRENT_PROFILES)),
        }

    def status(self, principal_id: str, project_id: str | None = None) -> dict[str, object]:
        """Counts by job status per library (current profiles only), and the budgets."""
        with self._sessions() as session:
            libraries = session.library_counts(principal_id, CURRENT_PROFILES, project_id)
        total: Counter[str] = Counter()
        earlier = 0
        for library in libraries:
            counts = library.get("by_status")
            if isinstance(counts, Mapping):
                total.update({str(k): int(v) for k, v in counts.items()})
            earlier += int(str(library.get("earlier_attempt_passages") or 0))
        return {
            "by_status": dict(sorted(total.items())),
            # Files whose kept passages came from an earlier attempt (`JobRow.passages`).
            "earlier_attempt_passages": earlier,
            "libraries": libraries,
            "budgets": self.budgets(),
        }

    # --- the pass -----------------------------------------------------------------

    def run(self, principal_id: str, *, dry_run: bool = False) -> ExtractionReport:
        """One bounded pass (module docstring), for a caller already holding the lock.

        The cycle scheduler takes the step's lock (`PDI_EXTRACTION_LOCK_KEY`) on its
        own connection before it calls this; taking it again here would refuse every
        scheduled pass. A dry run reads only and needs no lock.
        """
        return self._pass(principal_id, dry_run=dry_run)

    def run_exclusive(self, principal_id: str) -> ExtractionReport:
        """One pass under the step's lock (the operator CLI); `ExtractionLockedError` if held."""
        with self._lock() as held:
            if not held:
                raise ExtractionLockedError
            return self._pass(principal_id, dry_run=False)

    def _pass(self, principal_id: str, *, dry_run: bool) -> ExtractionReport:
        report = ExtractionReport(budgets=self.budgets())
        settings = self._settings
        deadline = time.monotonic() + settings.max_seconds
        now = self._clock()
        ocr = self._extractors.ocr_available
        with self._sessions() as session:
            if not dry_run:
                report.counts.update(session.recover_leases(principal_id, now))
            observed = session.stable_observations(principal_id)
            jobs = session.jobs(principal_id, CURRENT_PROFILES)
        groups, new = self._enqueue(observed, jobs, report)
        if new and not dry_run:
            with self._sessions() as session:
                session.insert_jobs(principal_id, new, now)
        for job in new:
            jobs.setdefault(job.key, JobRow(job.key, job.size, job.status, job.reason, None, 0, 0))
        ordered = self._candidates(jobs, groups, now, ocr, report)
        picked = ordered[: settings.max_files]
        report.counts["due"] += len(ordered)
        if dry_run:
            report.plan = [_plan(candidate) for candidate in picked]
            return report
        if not picked:
            return report
        lease = now + timedelta(seconds=settings.max_seconds) + LEASE_MARGIN
        with self._sessions() as session:
            claimed = session.claim(
                principal_id, [_key(c) for c in picked], lease_until=lease, now=now
            )
        allowance = PassAllowance(pages=settings.max_pages, ocr_pages=settings.max_ocr_pages)
        bytes_left = settings.max_bytes
        try:
            self._scratch.prepare()
            for candidate in picked:
                if _key(candidate) not in claimed:
                    continue
                if time.monotonic() >= deadline:
                    report.counts["deferred_deadline"] += 1
                    continue
                if candidate.size > bytes_left:
                    report.counts["deferred_byte_budget"] += 1
                    continue
                if _out_of_pages(candidate, allowance):
                    # Never read a document the pass could not render or recognise.
                    report.counts["deferred_page_budget"] += 1
                    continue
                read: Counter[str] = Counter()
                self._one(principal_id, candidate, allowance, lease, report, read, deadline)
                # Every byte read counts against the pass, whatever the outcome.
                bytes_left -= read["bytes"]
                report.counts["bytes_read"] += read["bytes"]
                claimed.discard(_key(candidate))
        except ScratchUnavailableError:
            report.counts["scratch_unavailable"] += 1
        finally:
            if claimed:
                with self._sessions() as session:
                    session.release(principal_id, sorted(claimed), self._clock())
        report.counts["pages"] += allowance.used_pages
        report.counts["ocr_pages"] += allowance.used_ocr_pages
        return report

    def _enqueue(
        self,
        observed: Sequence[ObservedFile],
        jobs: Mapping[JobKey, JobRow],
        report: ExtractionReport,
    ) -> tuple[dict[JobKey, list[ObservedFile]], list[NewJob]]:
        groups: dict[JobKey, list[ObservedFile]] = {}
        new: dict[JobKey, NewJob] = {}
        for file in observed:
            extractor, unsupported = select_extractor(file.path)
            key = (file.project_id, file.sha256, extractor.extractor_id, extractor.version)
            groups.setdefault(key, []).append(file)
            if key in jobs or key in new:
                continue
            if len(new) >= self._settings.max_enqueue:
                report.counts["enqueue_deferred"] += 1
                continue
            status = JobStatus.UNSUPPORTED if unsupported else JobStatus.ELIGIBLE
            new[key] = NewJob(key, file.size, status, unsupported)
            report.counts[f"enqueued_{status.value}"] += 1
        return groups, list(new.values())

    def _candidates(
        self,
        jobs: Mapping[JobKey, JobRow],
        groups: Mapping[JobKey, list[ObservedFile]],
        now: datetime,
        ocr: bool,
        report: ExtractionReport,
    ) -> list[Candidate]:
        found: list[Candidate] = []
        for key, job in jobs.items():
            over_limit = job.reason == OVER_LIMIT and job.status is JobStatus.DEFERRED
            if over_limit:
                if job.size > self._settings.file_byte_limit:
                    continue
            elif not due(job.status, job.next_attempt_at, job.reason, now=now, ocr_available=ocr):
                if job.reason == "ocr_engine_unavailable" and not ocr:
                    report.counts["waiting_for_ocr_engine"] += 1
                continue
            files = groups.get(key)
            if not files:
                report.counts["no_current_observation"] += 1
                continue
            best = min(files, key=lambda f: (not f.verified, not f.fresh, f.drive_id, f.path))
            found.append(
                Candidate(
                    project_id=key[0],
                    sha256=key[1],
                    extractor_id=key[2],
                    extractor_version=key[3],
                    size=job.size,
                    status=job.status,
                    reason=job.reason,
                    drive_id=best.drive_id,
                    path=best.path,
                    version=best.version,
                    workspace_id=best.workspace_id,
                    verified=any(f.verified for f in files),
                    fresh=any(f.fresh for f in files),
                    seen_at=min(f.seen_at for f in files),
                    failures=job.failures,
                    attempts=job.attempts,
                )
            )
        return schedule(found)

    # --- one job ------------------------------------------------------------------

    def _one(
        self,
        principal_id: str,
        candidate: Candidate,
        allowance: PassAllowance,
        lease: datetime,
        report: ExtractionReport,
        read: Counter[str],
        deadline: float | None = None,
    ) -> None:
        """Extract one claimed job and record its outcome; `read["bytes"]` is what was read.

        Once the job is `started` (`extracting`) its outcome is always recorded: an
        exception from the source, the extractor, staging or `finish` itself becomes
        a counted `extractor_error` (backoff, then `failed`), never a silent release.
        `ScratchUnavailableError` is recorded (not counted) and stops the pass.
        """
        key = _key(candidate)
        started = self._clock()
        clock = time.monotonic()
        engine = self._extractors.engine_version(candidate.extractor_id)

        def finish(
            status: JobStatus,
            reason: str | None,
            *,
            next_attempt_at: datetime | None = None,
            failure: bool = False,
            result: ExtractionResult | None = None,
            staged: StagedDocument | None = None,
        ) -> None:
            finished = self._clock()
            outcome = JobOutcome(
                status=status,
                reason=reason,
                next_attempt_at=next_attempt_at,
                failure=failure,
                result=result,
                staged=staged,
                bytes_read=read["bytes"],
                engine_version=engine,
                started_at=started,
                finished_at=max(finished, started),
                duration_ms=int((time.monotonic() - clock) * 1000),
            )
            with self._sessions() as session:
                session.finish(principal_id, key, candidate, outcome)
            report.counts[f"job_{status.value}"] += 1
            if reason:
                report.counts[f"reason_{reason}"] += 1

        if candidate.size > self._settings.file_byte_limit:
            finish(JobStatus.DEFERRED, OVER_LIMIT)
            return
        if candidate.extractor_id == "image" and not self._extractors.ocr_available:
            finish(
                JobStatus.DEFERRED,
                "ocr_engine_unavailable",
                next_attempt_at=backoff(candidate.attempts + 1, started),
            )
            return
        with self._sessions() as session:
            if not session.start(principal_id, key, candidate, lease_until=lease, now=started):
                report.counts["claim_lost"] += 1
                return
        try:
            self._started(candidate, allowance, report, read, deadline, started, finish)
        except ScratchUnavailableError:
            finish(
                JobStatus.DEFERRED, "scratch_unavailable", next_attempt_at=started + SOURCE_RETRY
            )
            raise
        except Exception:
            # The extractor, staging or recording raised after `start`: a counted failure.
            report.counts["extractor_raised"] += 1
            finish(
                JobStatus.DEFERRED,
                "extractor_error",
                next_attempt_at=backoff(candidate.failures + 1, started),
                failure=True,
            )

    def _started(
        self,
        candidate: Candidate,
        allowance: PassAllowance,
        report: ExtractionReport,
        read: Counter[str],
        deadline: float | None,
        started: datetime,
        finish: Callable[..., None],
    ) -> None:
        try:
            store = self._stores(candidate.workspace_id)
        except LookupError:
            finish(JobStatus.DEFERRED, "source_unavailable", next_attempt_at=started + SOURCE_RETRY)
            return
        try:
            with self._scratch.capture(
                _counted(_chunks(store, candidate), read), max_bytes=candidate.size
            ) as captured:
                if (
                    captured.size != candidate.size
                    or captured.sha256 != candidate.sha256
                    or store.stat(candidate.path).version != candidate.version
                ):
                    raise _ChangedError
                limits = self._settings.document_limits
                try:
                    result = self._extractors.extract(
                        captured.path, candidate.extractor_id, limits, allowance, deadline
                    )
                except BudgetWaitError:
                    # Started, so not released: deferred (uncounted), due at the next pass.
                    report.counts["deferred_page_budget"] += 1
                    finish(JobStatus.DEFERRED, "page_budget", next_attempt_at=started)
                    return
        except ScratchUnavailableError:
            raise
        except _ChangedError:
            finish(JobStatus.DEFERRED, "bytes_changed", next_attempt_at=started + SOURCE_RETRY)
            return
        except FilesRefusal as refusal:
            code = "bytes_changed" if refusal.reason in _CHANGED else "source_unavailable"
            finish(JobStatus.DEFERRED, code, next_attempt_at=started + SOURCE_RETRY)
            return
        except (FilesDomainError, FileWorkspaceUnavailableError, OSError):
            finish(JobStatus.DEFERRED, "source_unavailable", next_attempt_at=started + SOURCE_RETRY)
            return
        except ValueError:
            # The scratch refused the stream (longer than the observed size): never staged.
            finish(JobStatus.DEFERRED, "bytes_changed", next_attempt_at=started + SOURCE_RETRY)
            return
        if result.status in (JobStatus.STAGED, JobStatus.PARTIAL):
            staged = stage(result, self._settings.document_limits)
            status = JobStatus.PARTIAL if staged.coverage == "partial" else JobStatus.STAGED
            retry = backoff(candidate.attempts + 1, started) if result.retry else None
            reason = result.reason if status is JobStatus.PARTIAL else None
            if status is JobStatus.PARTIAL and reason is None:
                reason = "document_limit"
            finish(status, reason, next_attempt_at=retry, result=result, staged=staged)
            return
        if result.status is JobStatus.DEFERRED:
            counted = result.reason in COUNTED_FAILURES
            failures = candidate.failures + 1 if counted else candidate.attempts + 1
            finish(
                JobStatus.DEFERRED,
                result.reason,
                next_attempt_at=backoff(failures, started),
                failure=counted,
                result=result,
            )
            return
        finish(
            result.status,
            result.reason,
            failure=result.status is JobStatus.FAILED,
            result=result,
        )


def _key(candidate: Candidate) -> JobKey:
    return (
        candidate.project_id,
        candidate.sha256,
        candidate.extractor_id,
        candidate.extractor_version,
    )


def _out_of_pages(candidate: Candidate, allowance: PassAllowance) -> bool:
    if candidate.extractor_id == "pdf":
        return allowance.pages_left == 0
    if candidate.extractor_id == "image":
        return allowance.ocr_pages_left == 0
    return False


def _counted(chunks: Iterator[bytes], read: Counter[str]) -> Iterator[bytes]:
    for chunk in chunks:
        read["bytes"] += len(chunk)
        yield chunk


def _chunks(store: FileWorkspaceStore, candidate: Candidate) -> Iterator[bytes]:
    """The observation's bytes, pinned to its version (each chunk re-checks it)."""
    reader = store.open_download(candidate.path, expected_version=candidate.version)
    try:
        yield from reader.read_range(0, candidate.size)
    finally:
        reader.close()


def _plan(candidate: Candidate) -> dict[str, object]:
    return {
        "project_id": candidate.project_id,
        "drive_id": candidate.drive_id,
        "extractor_id": candidate.extractor_id,
        "extractor_version": candidate.extractor_version,
        "size": candidate.size,
        "priority": "verified" if candidate.verified else "unbound_staging",
        "fresh": candidate.fresh,
        "retry": candidate.retry,
        "status": candidate.status.value,
    }

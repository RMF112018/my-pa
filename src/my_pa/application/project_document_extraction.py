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
   never a counted failure (WP-PDI-20d: a limit only defers). Every byte
   read counts against the byte budget whatever the outcome; a PDF or image
   is not read once the pass's page or OCR allowance is spent; the pass
   deadline is checked between documents and between OCR pages (the rest of
   a document's pages are a retryable `pass_deadline` gap). Once a job is
   started its outcome is always recorded: anything that raises (extractor,
   staging, recording) is a counted `extractor_error`. A scratch directory
   that cannot be made or is not private stops the pass (`scratch_unavailable`).
5. *Release* the claims the pass did not start (still `queued`) to the status
   each was claimed from (a `partial` or `deferred` job stays so).

**Resumable paged extraction** (WP-PDI-20). A PDF or image is extracted in page
windows of `checkpoint_pages`, each in its own child, and every settled window
is persisted at once as a checkpoint (`..._extraction_checkpoints`, its own
transaction) keyed by the job, the observation read (drive, path, local
version) and the extraction profile digest (`checkpoint_profile`). A later
pass resumes at the first unsettled page; a checkpoint of another source
version or profile is dropped first (`checkpoints_invalidated`), and the
checkpoints of jobs no current observation names are pruned. A crash loses at
most the window in flight. The job's result is assembled from its checkpoints
(`extraction.assemble`): while pages remain it is `partial` (`pages_pending`,
gap `pages N-M: pending`), due again at the next pass when this one made
progress; inspected units never decrease (a re-extraction that has not yet
caught up with the staged passages keeps them). Completion stages one
`complete_for_profile` result and drops the checkpoints.

**Fair OCR** (WP-PDI-20). Documents with no staged content at all are served
first (`Candidate.tier`); a resumable document then gets at most
`resumable_ocr_share` of the OCR allowance left when it starts (and never more
than `max_document_ocr_pages`). A tiled page costs one unit per tile.

**Encrypted documents** (WP-PDI-22). An extractor decrypts with the owner's
candidate passwords (`MY_PA_PDI_EXTRACTION_PASSWORD_FILE`, read in the child).
A document none opens is `deferred` `password_required`: never final, never a
counted failure, its kept scratch copy released. The pass reads the password
set's non-secret fingerprint once (`password_set`, a digest of the file's
metadata, never of a password) and records it on the job; the job is due again
only when the fingerprint differs (`extraction.due`), so it is tried once per
change of the set and otherwise waits, visibly (`waiting_for_password`).

`run(dry_run=True)` reads the queue and prints what would be enqueued and
extracted, with the budgets; it writes nothing and reads no file.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import math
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
from my_pa.domain.project_documents.containers import (
    PDF_OPEN_FAILED,
    Settled,
    WalkItem,
    WalkPart,
    WalkSpan,
    due_item,
    held_reason,
    item_row,
    merge_spans,
    next_hold,
    ordered,
    read_row,
    settle_or_hold,
    settled_reason,
    span_row,
    span_units,
)
from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    CHAIN_CHANGED,
    CONTAINER_EXTRACTORS,
    COUNTED_FAILURES,
    COVERAGE_PARTIAL,
    EXTRACTION_GAPS,
    EXTRACTORS,
    HELD_MEMORY,
    HELD_PLAN,
    HOLD_REASONS,
    IMAGE_EXTRACTORS,
    LEASE_SUSPECTED,
    MAX_FAILURES,
    PAGE_CRASHED,
    PAGE_RENDER_FAILED,
    PAGED_EXTRACTORS,
    PAGES_PENDING,
    PASSWORD_REQUIRED,
    PENDING,
    SOURCE_RETRY,
    AssemblyPlan,
    BudgetWaitError,
    Candidate,
    CheckpointSource,
    ExtractionLimits,
    ExtractionResult,
    JobKey,
    JobOutcome,
    JobRow,
    JobStatus,
    NewJob,
    ObservedFile,
    PageCheckpoint,
    PageProgress,
    PassAllowance,
    ResumableDocument,
    ScratchUnavailableError,
    StagedDocument,
    StreamedStaging,
    Unit,
    backoff,
    checkpoint_of,
    checkpoint_profile,
    contiguous,
    due,
    elevated_archive_limits,
    holds_legacy_ocr_failure,
    interleave,
    memory_file_cap,
    partial_reason,
    plan_assembly,
    progress_checkpoint,
    resumable_counts,
    schedule,
    select_extractor,
    settled_through,
    split_progress,
    stage,
    stage_stream,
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
_LOGGER: Final = logging.getLogger("my_pa.pdi.extraction")
#: A job too large for any pass waits here until the limits change.
OVER_LIMIT: Final = "exceeds_file_byte_limit"
#: A document of units read over passes is staged again at most every this many
#: windows (and when it completes, or on its first window when it holds no
#: content yet), WP-PDI-20e corrective 1: between those points a pass only
#: checkpoints its window, so a long document is never rewritten whole each pass.
UNIT_RESTAGE_WINDOWS: Final = 10
#: Scratch space kept free beyond a document's own copy (its child's renders,
#: decodes and result): a document that would leave less waits, visibly
#: (`scratch_headroom`), corrective 1.
SCRATCH_HEADROOM_BYTES: Final = 256 * 1024**2
SCRATCH_HEADROOM: Final = "scratch_headroom"
#: Checkpoints read per batch when a document of units is staged from them (each
#: is one window: at most the pass's share of units and characters).
UNIT_STAGE_BATCH: Final = 1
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
    #: WP-PDI-20e corrective 1: the largest PDF or image file read (paged: a pass
    #: reads only its window of pages, so the file size never sizes the work). A
    #: larger one waits (`exceeds_file_byte_limit`); one over the pass byte budget
    #: is read alone, by a pass that has read nothing else yet.
    #: WP-NIX-3 (owner decision 2026-12-22, full capture): 64 GiB.
    paged_max_file_bytes: int = 64 * 1024**3
    max_enqueue: int = 20_000
    #: WP-NIX-4: roots (drive ids) whose backlog is served first, in this order
    #: (`MY_PA_PDI_ROOT_PRIORITY`); new and changed files still come first.
    root_priority: tuple[str, ...] = ()
    limits: ExtractionLimits = field(default_factory=ExtractionLimits)
    #: Pages per checkpoint window of a paged document (WP-PDI-20).
    checkpoint_pages: int = 25
    #: The most of the OCR allowance left that one resumable document may take.
    resumable_ocr_share: float = 0.5
    #: WP-PDI-20d B: the longest one extraction child may run once started (its
    #: watchdog's absolute ceiling): a pass may overrun its deadline by that
    #: much, so every lease covers it.
    child_ceiling_seconds: float = 0.0
    #: WP-PDI-25: `MY_PA_PDI_EXTRACTION_EXTENDED_FORMATS_ENABLED` -- route files by
    #: `select_extractor(..., extended=True)`. Off (the default), routing and
    #: results are exactly those before WP-PDI-25.
    extended_formats: bool = False

    def __post_init__(self) -> None:
        if self.checkpoint_pages < 1:
            raise ValueError("checkpoint_pages must be positive")
        if not 0.0 < self.resumable_ocr_share <= 1.0:
            raise ValueError("resumable_ocr_share must be in (0, 1]")
        if self.child_ceiling_seconds < 0:
            raise ValueError("child_ceiling_seconds must not be negative")
        if self.paged_max_file_bytes < 1:
            raise ValueError("paged_max_file_bytes must be positive")

    @property
    def document_limits(self) -> ExtractionLimits:
        """Per-document caps never above the pass budgets (so nothing waits forever).

        The OCR cap is also never above what a resumable document's share of a
        whole pass can afford (`resumable_ocr_share`), so a page whose tiles cost
        more is charged that cap and paced (WP-PDI-20d: never a limit gap).
        """
        share = max(1, math.ceil(self.resumable_ocr_share * self.max_ocr_pages))
        return replace(
            self.limits,
            max_document_pages=min(self.limits.max_document_pages, self.max_pages),
            max_document_ocr_pages=min(
                self.limits.max_document_ocr_pages, self.max_ocr_pages, share
            ),
        )

    @property
    def file_byte_limit(self) -> int:
        return min(self.max_file_bytes, self.max_bytes)

    def file_limit_for(self, extractor_id: str) -> int:
        """The largest file this extractor reads (`paged_max_file_bytes` for paged).

        WP-NIX-6: a `.zip` too: it is read from disk member by member, each member
        bounded on its own (`max_part_bytes`), so its size never sizes the work.
        """
        if extractor_id in PAGED_EXTRACTORS or extractor_id == "zip":
            return self.paged_max_file_bytes
        return self.file_byte_limit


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
        self,
        principal_id: str,
        profiles: Sequence[tuple[str, str]],
        project_id: str | None,
        *,
        extended: bool = False,
    ) -> list[dict[str, object]]: ...

    def checkpoints(
        self,
        principal_id: str,
        key: JobKey,
        *,
        units: bool = True,
        after: int = 0,
        limit: int | None = None,
    ) -> list[tuple[CheckpointSource, PageCheckpoint]]: ...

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
    ) -> bool: ...

    def drop_checkpoints(self, principal_id: str, key: JobKey) -> int: ...

    def prune_checkpoints(self, principal_id: str, live: Iterable[JobKey]) -> int: ...

    def resumable_documents(
        self,
        principal_id: str,
        profiles: Sequence[tuple[str, str]],
        project_id: str | None,
        checkpoint_profiles: Mapping[str, str] | None = None,
    ) -> list[ResumableDocument]: ...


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

    def free_bytes(self) -> int | None:
        """The bytes free where copies are made (`None`: unknown)."""
        ...

    def ensure_room(self, job: str, version: str, size: int, headroom: int) -> bool:
        """Whether the job's copy fits with `headroom` (its kept copy needs none)."""
        ...

    def kept(
        self,
        job: str,
        version: str,
        chunks: Iterable[bytes],
        *,
        max_bytes: int,
        size: int,
        sha256: str,
    ) -> AbstractContextManager[CapturedFile]:
        """The job's copy, made once and kept across its passes (corrective 2)."""
        ...

    def release(self, job: str) -> None:
        """Remove the job's kept copy."""
        ...

    def sweep(self, prefix: str, live: Iterable[str]) -> int:
        """Remove the kept copies under `prefix` whose job is not `live`; how many."""
        ...

    def memory_backed(self) -> tuple[str, int | None, int | None] | None:
        """`(fstype, file system bytes, cgroup memory bytes)` when in memory, else `None`."""
        ...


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
        window: tuple[int, int] | None = None,
        *,
        progress: PageProgress | None = None,
        elevated: bool = False,
        walk: Sequence[WalkItem] | None = None,
    ) -> ExtractionResult: ...


@dataclass(slots=True)
class ExtractionReport:
    """Counts of one pass (ids, states and counts only), and a dry run's plan."""

    counts: Counter[str] = field(default_factory=Counter)
    plan: list[dict[str, object]] = field(default_factory=list)
    budgets: dict[str, object] = field(default_factory=dict)


class _ChainChangedError(Exception):
    """A streamed staging found the checkpoint chain changed (`CHAIN_CHANGED`)."""


class _ChangedError(Exception):
    """The bytes read are not the observation's stable bytes."""


class _ClaimLostError(Exception):
    """The job is no longer this pass's (`extracting`): its checkpoint was not kept."""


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
        password_set: Callable[[], str | None] | None = None,
    ) -> None:
        self._stores = stores
        self._sessions = sessions
        self._extractors = extractors
        self._scratch = scratch
        self._settings = settings
        self._clock = clock
        # Whether the attempt under way saved progress, which resets the job's
        # counted failures in the store (`save_checkpoint`): its exhaustion is
        # judged from the reset count (WP-PDI-20d corrective 2).
        self._saved_progress = False
        self._lock = lock if lock is not None else (lambda: nullcontext(True))
        #: The largest file a scratch in memory can take (`_probe_scratch`).
        self._file_cap: int | None = None
        #: WP-PDI-22: the owner's password set's fingerprint now (`None`: no usable
        #: file), and as read at the start of the pass under way.
        self._password_set = password_set if password_set is not None else (lambda: None)
        self._passwords: str | None = None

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
            "paged_max_file_bytes": settings.paged_max_file_bytes,
            "max_document_pages": limits.max_document_pages,
            "max_document_ocr_pages": limits.max_document_ocr_pages,
            "max_passages": limits.max_passages,
            "max_passage_chars": limits.max_passage_chars,
            "max_document_chars": limits.max_document_chars,
            "max_page_pixels": limits.max_page_pixels,
            "ocr_tile_pixels": limits.ocr_tile_pixels,
            "checkpoint_pages": settings.checkpoint_pages,
            "resumable_ocr_share": settings.resumable_ocr_share,
            "ocr_engine": versions.get("ocr") or "unavailable",
            "pdf_engine": versions.get("pdf"),
            "profiles": dict(sorted(CURRENT_PROFILES)),
        }

    def status(self, principal_id: str, project_id: str | None = None) -> dict[str, object]:
        """Counts by job status per library (current profiles only), and the budgets."""
        with self._sessions() as session:
            libraries = session.library_counts(
                principal_id,
                CURRENT_PROFILES,
                project_id,
                extended=self._settings.extended_formats,
            )
            limits = self._settings.document_limits
            resumable = session.resumable_documents(
                principal_id,
                CURRENT_PROFILES,
                project_id,
                {
                    extractor: checkpoint_profile(limits, extractor)
                    for extractor in PAGED_EXTRACTORS | CONTAINER_EXTRACTORS
                },
            )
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
            # Paged documents still being extracted over passes (WP-PDI-20, 20b): those
            # holding checkpoints (mid-resume, whatever their status) and the `partial`
            # ones with pages pending or a legacy-resumable reason; and the pages a
            # later pass still extracts from them (`pending_of`).
            **resumable_counts(resumable),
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

    def _probe_scratch(self, report: ExtractionReport) -> None:
        """Cap the files read when the scratch is in memory (WP-PDI-20e corrective 3).

        On `tmpfs` a copy is container memory: a file larger than the file system
        less `SCRATCH_HEADROOM_BYTES`, or than half the cgroup's memory, waits
        `deferred` `exceeds_file_byte_limit` instead of the worker being killed.
        A disk-backed scratch (`MY_PA_PDI_EXTRACTION_SCRATCH_DIR`) has no cap.
        """
        memory = self._scratch.memory_backed()
        if memory is None:
            self._file_cap = None
            return
        fstype, size, cgroup = memory
        self._file_cap = memory_file_cap(fstype, size, cgroup, SCRATCH_HEADROOM_BYTES)
        report.counts["pdi_scratch_on_tmpfs"] += 1
        _LOGGER.warning(
            "pdi_scratch_on_tmpfs: the PDI scratch is on %s (%s bytes; cgroup memory %s): "
            "files over %s bytes wait; set MY_PA_PDI_EXTRACTION_SCRATCH_DIR to a disk",
            fstype,
            size,
            cgroup,
            self._file_cap,
        )

    def _file_limit(self, extractor_id: str) -> int:
        """The largest file read: the setting, capped by a scratch in memory."""
        limit = self._settings.file_limit_for(extractor_id)
        return limit if self._file_cap is None else min(limit, self._file_cap)

    def run_exclusive(self, principal_id: str) -> ExtractionReport:
        """One pass under the step's lock (the operator CLI); `ExtractionLockedError` if held."""
        with self._lock() as held:
            if not held:
                raise ExtractionLockedError
            return self._pass(principal_id, dry_run=False)

    def _pass(self, principal_id: str, *, dry_run: bool) -> ExtractionReport:
        report = ExtractionReport(budgets=self.budgets())
        settings = self._settings
        self._probe_scratch(report)
        deadline = time.monotonic() + settings.max_seconds
        now = self._clock()
        ocr = self._extractors.ocr_available
        # Read before any child reads the file: a set changed during the pass is
        # recorded as the older one and so tried again by the next pass.
        self._passwords = self._password_set()
        with self._sessions() as session:
            if not dry_run:
                report.counts.update(session.recover_leases(principal_id, now))
            observed = session.stable_observations(principal_id)
            jobs = session.jobs(principal_id, CURRENT_PROFILES)
        groups, new = self._enqueue(observed, jobs, report)
        if new and not dry_run:
            with self._sessions() as session:
                session.insert_jobs(principal_id, new, now)
        if not dry_run:
            # Checkpoints of bytes no current observation names (a new SHA-256).
            with self._sessions() as session:
                pruned = session.prune_checkpoints(principal_id, groups)
            if pruned:
                report.counts["checkpoints_pruned"] += pruned
        for job in new:
            jobs.setdefault(job.key, JobRow(job.key, job.size, job.status, job.reason, None, 0, 0))
        if not dry_run:
            # Corrective 3: kept copies of jobs that settled, failed, lost their
            # observation or wait over the file limit (a copy a pass did not
            # release: a crash, a lost claim, a failure recorded by the store).
            live = [
                _job_token(principal_id, key)
                for key, job in jobs.items()
                if key in groups and _kept_live(job, self._file_limit(key[2]))
            ]
            swept = self._scratch.sweep(_principal_token(principal_id), live)
            if swept:
                report.counts["scratch_kept_swept"] += swept
        ordered = self._candidates(jobs, groups, now, ocr, report)
        picked = ordered[: settings.max_files]
        report.counts["due"] += len(ordered)
        if dry_run:
            report.plan = [_plan(candidate) for candidate in picked]
            return report
        if not picked:
            return report
        lease = (
            now
            + timedelta(seconds=settings.max_seconds + settings.child_ceiling_seconds)
            + LEASE_MARGIN
        )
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
                alone = bytes_left == settings.max_bytes and candidate.size <= (
                    self._file_limit(candidate.extractor_id)
                )
                if candidate.size > bytes_left and not alone:
                    # A paged file over the whole budget is read by a pass that has
                    # read nothing else yet (`paged_max_file_bytes`, corrective 1).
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
            extractor, unsupported = select_extractor(
                file.path, extended=self._settings.extended_formats
            )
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
                if job.size > self._file_limit(key[2]):
                    continue
            elif not due(
                job.status,
                job.next_attempt_at,
                job.reason,
                now=now,
                ocr_available=ocr,
                # Only gaps its latest attempt recorded: a job kept on older passages
                # (`kept_more_complete_passages`) is never reopened by them again.
                gaps=job.gaps if job.staged_attempt == job.attempts else (),
                password_set=self._passwords,
                tried_password_set=job.password_set,
                limit_failure=job.limit_failure,
            ):
                if job.reason == "ocr_engine_unavailable" and not ocr:
                    report.counts["waiting_for_ocr_engine"] += 1
                if job.reason == PASSWORD_REQUIRED:
                    report.counts["waiting_for_password"] += 1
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
                    has_content=job.passages > 0,
                    inspected_units=job.inspected_units,
                    lease_expiries=job.lease_expiries,
                    staged_attempt=job.staged_attempt,
                )
            )
            if job.lease_expiries >= LEASE_SUSPECTED:
                report.counts["scheduled_last_lease_suspected"] += 1
        return schedule(found, self._settings.root_priority)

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
            staged: StagedDocument | StreamedStaging | None = None,
            progress: bool = False,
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
                progress=progress,
                engine_version=engine,
                started_at=started,
                finished_at=max(finished, started),
                duration_ms=int((time.monotonic() - clock) * 1000),
                password_set=self._passwords,
            )
            with self._sessions() as session:
                session.finish(principal_id, key, candidate, outcome)
            exhausted = failure and status is JobStatus.DEFERRED and self._exhausts(candidate)
            if _settles(status, reason, next_attempt_at) or exhausted:
                # Corrective 2: the copy kept across passes goes with the job's last
                # pass, or with its source. Corrective 3: and with a counted failure
                # the store makes `failed` (`retries_exhausted`).
                self._scratch.release(_kept_tokens(principal_id, candidate)[0])
            report.counts[f"job_{status.value}"] += 1
            if reason:
                report.counts[f"reason_{reason}"] += 1

        if candidate.size > self._file_limit(candidate.extractor_id):
            finish(JobStatus.DEFERRED, OVER_LIMIT)
            return
        job, version = _kept_tokens(principal_id, candidate)
        if not self._scratch.ensure_room(job, version, candidate.size, SCRATCH_HEADROOM_BYTES):
            # Corrective 1: never a copy the scratch cannot hold with room to work
            # (corrective 2: its own kept copy needs none; others' make way first).
            report.counts["deferred_scratch_headroom"] += 1
            finish(JobStatus.DEFERRED, SCRATCH_HEADROOM, next_attempt_at=started + SOURCE_RETRY)
            return
        if candidate.extractor_id in IMAGE_EXTRACTORS and not self._extractors.ocr_available:
            finish(
                JobStatus.DEFERRED,
                "ocr_engine_unavailable",
                next_attempt_at=backoff(candidate.attempts + 1, started),
            )
            return
        with self._sessions() as session:
            if not session.start(principal_id, key, candidate, lease_until=lease, now=started):
                report.counts["claim_lost"] += 1
                self._scratch.release(job)  # corrective 3: another pass owns the job now
                return
        self._saved_progress = False
        try:
            self._started(
                principal_id, candidate, allowance, report, read, deadline, started, finish, lease
            )
        except ScratchUnavailableError:
            finish(
                JobStatus.DEFERRED, "scratch_unavailable", next_attempt_at=started + SOURCE_RETRY
            )
            raise
        except _ClaimLostError:
            report.counts["claim_lost"] += 1
            self._scratch.release(job)  # corrective 3: another pass owns the job now
        except _ChainChangedError:
            # Corrective 2: the checkpoints changed under the streamed staging (its
            # transaction rolled back); read again at the next pass, never counted.
            report.counts[CHAIN_CHANGED] += 1
            finish(JobStatus.DEFERRED, CHAIN_CHANGED, next_attempt_at=started)
        except Exception:
            # The extractor, staging or recording raised after `start`: a counted failure.
            report.counts["extractor_raised"] += 1
            if self._stage_settled_on_exhaustion(principal_id, candidate, finish, report):
                return
            finish(
                JobStatus.DEFERRED,
                "extractor_error",
                next_attempt_at=backoff(candidate.failures + 1, started),
                failure=True,
            )

    def _exhausts(self, candidate: Candidate) -> bool:
        """Whether one more counted failure is the job's `MAX_FAILURES`-th."""
        failures = 0 if self._saved_progress else candidate.failures
        return failures + 1 >= MAX_FAILURES

    def _stage_settled_on_exhaustion(
        self,
        principal_id: str,
        candidate: Candidate,
        finish: Callable[..., None],
        report: ExtractionReport,
    ) -> bool:
        """The `MAX_FAILURES`-th counted failure of a paged job holding settled pages.

        WP-PDI-20d corrective 2: staged `partial` (`retries_exhausted`) from its
        checkpoints, which are kept, instead of `failed` with them dropped. `False`
        (the failure is recorded as before; the store keeps the checkpoints of a
        `retries_exhausted` job) when there is nothing settled or this raises too.
        """
        if candidate.extractor_id not in PAGED_EXTRACTORS or not self._exhausts(candidate):
            return False
        try:
            key = _key(candidate)
            with self._sessions() as session:
                stored = session.checkpoints(principal_id, key, units=False)
            settled, partial = split_progress(checkpoint for _source, checkpoint in stored)
            kept = [c for c in settled if not holds_legacy_ocr_failure(c)]
            held = {page for page, progress in partial.items() if progress.held is not None}
            if not stored or not (kept or held):
                return False
            plan = plan_assembly(
                kept,
                total=stored[0][1].total_pages,
                stopped="retries_exhausted",
                holes=held,
                memory=_held_memory(partial, held),
                plans=_held_for(partial, held, HELD_PLAN),
            )
            result = replace(
                plan.result, status=JobStatus.PARTIAL, reason="retries_exhausted", retry=False
            )
            staged = self._stream_plan(principal_id, key, plan, report)
            finish(
                JobStatus.PARTIAL,
                "retries_exhausted",
                result=result,
                staged=staged,
                failure=True,
            )
        except _ChainChangedError:
            # Corrective 2: changed under the staging (rolled back): read again, uncounted.
            report.counts[CHAIN_CHANGED] += 1
            finish(JobStatus.DEFERRED, CHAIN_CHANGED, next_attempt_at=self._clock())
            return True
        except Exception:
            return False
        report.counts["kept_checkpoints_on_failure"] += 1
        return True

    def _started(
        self,
        principal_id: str,
        candidate: Candidate,
        allowance: PassAllowance,
        report: ExtractionReport,
        read: Counter[str],
        deadline: float | None,
        started: datetime,
        finish: Callable[..., None],
        lease: datetime,
    ) -> None:
        try:
            store = self._stores(candidate.workspace_id)
        except LookupError:
            finish(JobStatus.DEFERRED, "source_unavailable", next_attempt_at=started + SOURCE_RETRY)
            return
        try:
            job, version = _kept_tokens(principal_id, candidate)
            with self._scratch.kept(
                job,
                version,
                _counted(_chunks(store, candidate), read),
                max_bytes=candidate.size,
                size=candidate.size,
                sha256=candidate.sha256,
            ) as captured:
                # Corrective 2: the source is read once per job, not once per pass.
                copied = read["bytes"] > 0 or candidate.size == 0
                report.counts["scratch_copied" if copied else "scratch_reused"] += 1
                if (
                    captured.size != candidate.size
                    or captured.sha256 != candidate.sha256
                    or store.stat(candidate.path).version != candidate.version
                ):
                    raise _ChangedError
                outcome = _Paged(ExtractionResult(JobStatus.DEFERRED, None), False)
                try:
                    read_document: Callable[..., _Paged]
                    if candidate.extractor_id in PAGED_EXTRACTORS:
                        read_document = self._paged
                    elif candidate.extractor_id in CONTAINER_EXTRACTORS:
                        read_document = self._container
                    else:
                        read_document = self._units
                    outcome = read_document(
                        principal_id,
                        candidate,
                        captured.path,
                        allowance,
                        report,
                        deadline,
                        lease,
                    )
                    result, progressed = outcome.result, outcome.progressed
                except BudgetWaitError:
                    # Started, so not released: deferred (uncounted), due at the next pass.
                    report.counts["deferred_page_budget"] += 1
                    finish(JobStatus.DEFERRED, "page_budget", next_attempt_at=started)
                    return
        except (ScratchUnavailableError, _ClaimLostError):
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
            staged: StagedDocument | StreamedStaging | None = outcome.staged
            if staged is None and outcome.restage:
                staged = stage(result, self._settings.document_limits)
            coverage = COVERAGE_PARTIAL if staged is None else staged.coverage
            status = JobStatus.PARTIAL if coverage == COVERAGE_PARTIAL else JobStatus.STAGED
            retry = backoff(candidate.attempts + 1, started) if result.retry else None
            paged = candidate.extractor_id in PAGED_EXTRACTORS
            if result.retry and result.reason == PAGES_PENDING:
                # Resumable: due at the next pass, or a little later if this one made no way.
                retry = started if progressed else started + SOURCE_RETRY
                if outcome.retry_at is not None:
                    # Only held pages are left: due when the first of them is (its own
                    # backoff, by attempts in a row that read nothing more).
                    retry = max(started, outcome.retry_at)
            elif result.retry and candidate.extractor_id in CONTAINER_EXTRACTORS:
                # WP-PDI-25: only held members are left, each with its own backoff.
                retry = None if outcome.retry_at is None else max(started, outcome.retry_at)
            reason = result.reason if status is JobStatus.PARTIAL else None
            if status is JobStatus.PARTIAL and reason is None:
                reason = EXTRACTION_GAPS
            kept = (
                paged
                and candidate.has_content
                and (result.inspected_units or 0) < (candidate.inspected_units or 0)
            )
            if kept:
                # Monotonic coverage: the staged passages inspected more; keep them
                # (the result is recorded, not staged). While pages are unsettled the
                # checkpoints are kept and the job stays due, so resumption goes on
                # past the legacy coverage. Once every page is settled nothing more
                # can be extracted from these bytes under this profile: parked (not
                # due; new bytes or a new profile are another job), checkpoints dropped.
                report.counts["kept_more_complete_passages"] += 1
                status, staged = JobStatus.PARTIAL, None
                reason = reason or EXTRACTION_GAPS
                if not result.retry:
                    report.counts["kept_settled_parked"] += 1
            finish(
                status,
                reason,
                next_attempt_at=retry,
                result=result,
                staged=staged,
                failure=outcome.failure,
                # A deferred restage still records how far it read (corrective 2),
                # unless it is kept on more complete legacy passages.
                progress=staged is None and not outcome.restage and not kept,
            )
            if not result.retry and not outcome.keep:
                # Settled: the staged passages hold everything the checkpoints did
                # (or, kept, more than the settled checkpoints ever will). Every
                # extractor checkpoints since WP-PDI-20e (unit windows).
                with self._sessions() as session:
                    session.drop_checkpoints(principal_id, _key(candidate))
            return
        if result.status is JobStatus.DEFERRED and result.reason == PASSWORD_REQUIRED:
            # WP-PDI-22: no candidate opened it. Never counted, never final, no retry
            # time: due again only when the password set changes (`due`).
            report.counts["password_required"] += 1
            finish(JobStatus.DEFERRED, PASSWORD_REQUIRED, result=result)
            return
        if result.status is JobStatus.DEFERRED:
            counted = result.reason in COUNTED_FAILURES
            failures = candidate.failures + 1 if counted else candidate.attempts + 1
            retry_at = backoff(failures, started)
            if outcome.retry_at is not None:
                retry_at = max(started, outcome.retry_at)  # only held pages: their own backoff
            finish(
                JobStatus.DEFERRED,
                result.reason,
                next_attempt_at=retry_at,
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

    def _units(
        self,
        principal_id: str,
        candidate: Candidate,
        path: Path,
        allowance: PassAllowance,
        report: ExtractionReport,
        deadline: float | None,
        lease: datetime,
    ) -> _Paged:
        """A document of units (`docx`, `xlsx`, `pptx`, `text`, `eml`) read in unit windows.

        WP-PDI-20e: a pass reads one window -- the units after those already
        settled, up to the pass's share (`max_passages` units,
        `max_document_chars` characters) -- in one child, and checkpoints it
        (ordinals as the checkpoint's range, its units as `inspected`); what is
        left is `pending` (`units N+: pending`, `pages_pending`, due at the
        next pass). The units before the window are parsed again and skipped
        (`UnitCollector`, beating the heartbeat). A result that is not extracted
        (`failed`, `unsupported`, `deferred`) is recorded as before, the
        checkpoints kept for a later attempt.

        Corrective 1: the pass reads where it resumes without loading any
        checkpoint's units; it stages the document only on its first window
        (no content yet), every `UNIT_RESTAGE_WINDOWS` windows and when it
        completes -- then streamed from the checkpoints in bounded batches
        (`UNIT_STAGE_BATCH`, `stage_stream`), never assembled whole. Between
        those points the job is recorded `partial` on its earlier passages
        (`unit_restage_deferred`).
        """
        key = _key(candidate)
        limits = self._settings.document_limits
        source = CheckpointSource(
            candidate.drive_id,
            candidate.path,
            candidate.version,
            checkpoint_profile(limits, candidate.extractor_id),
        )
        with self._sessions() as session:
            stored = session.checkpoints(principal_id, key, units=False)
        if any(found != source for found, _checkpoint in stored):
            with self._sessions() as session:
                session.drop_checkpoints(principal_id, key)
            report.counts["checkpoints_invalidated"] += 1
            stored = []
        chain = contiguous(checkpoint for _source, checkpoint in stored)
        start = chain[-1].last_page + 1 if chain else 1
        result = self._extractors.extract(
            path,
            candidate.extractor_id,
            limits,
            allowance,
            deadline,
            (start, start + limits.max_passages - 1),
        )
        if result.status is JobStatus.DEFERRED and result.reason == ARCHIVE_LIMITS_EXCEEDED:
            # Corrective 1: once more in an elevated child, bounds raised
            # (`elevated_archive_limits`); still past them, held visibly.
            report.counts["archive_elevated_retry"] += 1
            result = self._extractors.extract(
                path,
                candidate.extractor_id,
                elevated_archive_limits(limits),
                allowance,
                deadline,
                (start, start + limits.max_passages - 1),
                elevated=True,
            )
            if result.status is JobStatus.DEFERRED and result.reason == ARCHIVE_LIMITS_EXCEEDED:
                report.counts["archive_held"] += 1
                gap = f"archive: {ARCHIVE_LIMITS_EXCEEDED}"
                return _Paged(replace(result, gaps=(*result.gaps, gap)), False)
        _count_ocr(report, result)
        if result.status not in (JobStatus.STAGED, JobStatus.PARTIAL):
            return _Paged(result, False)
        done = result.done_through if result.done_through is not None else start - 1
        progressed = done >= start
        # A window's gaps are the document's so far; earlier windows' are kept too.
        gaps = tuple(dict.fromkeys((*(g for c in chain for g in c.gaps), *result.gaps)))
        if not result.retry:
            # Read to the end: staged whole now, so nothing more is checkpointed.
            final = replace(result, gaps=gaps, done_through=None)
            if gaps:
                final = replace(final, status=JobStatus.PARTIAL, reason=partial_reason(gaps))
            if not chain:
                return _Paged(final, progressed)
            units = itertools.chain(
                self._settled_units(principal_id, key, chain, report), result.units
            )
            partial = result.status is JobStatus.PARTIAL
            streamed = stage_stream(units, gaps, partial=partial, limits=limits)
            return _Paged(replace(final, units=()), progressed, staged=streamed)
        windows = len(chain)
        if progressed:
            checkpoint = PageCheckpoint(
                first_page=start,
                last_page=done,
                total_pages=done,  # never pages: `pending_of` counts none of a unit range
                units=result.units,
                # The units of the window: the ordered-range CHECK bounds `inspected`
                # by the range (corrective 1; never the extractor's own count).
                inspected=len(result.units),
                ocr_pages=0,
                gaps=result.gaps,
            )
            with self._sessions() as session:
                if not session.save_checkpoint(
                    principal_id,
                    key,
                    source,
                    checkpoint,
                    self._clock(),
                    lease_until=lease,
                    progressed=True,
                ):
                    raise _ClaimLostError
            self._saved_progress = True
            report.counts["checkpoints_saved"] += 1
            windows += 1
            chain = [*chain, replace(checkpoint, units=())]
        report.counts["documents_paced"] += 1
        report.counts["units_paced"] += len(result.units)
        pending = replace(
            result,
            status=JobStatus.PARTIAL,
            reason=PAGES_PENDING,
            units=(),
            gaps=(*gaps, f"units {done + 1}+: {PENDING}"),
            # The units settled so far: the content writer's republish throttle
            # measures a growing unit document by them (corrective 1).
            inspected_units=done,
            done_through=None,
        )
        if candidate.has_content and windows % UNIT_RESTAGE_WINDOWS:
            report.counts["unit_restage_deferred"] += 1
            return _Paged(pending, progressed, restage=False)
        report.counts["unit_restaged"] += 1
        streamed = stage_stream(
            self._settled_units(principal_id, key, chain, report),
            pending.gaps,
            partial=True,
            limits=limits,
        )
        return _Paged(pending, progressed, staged=streamed)

    def _container(
        self,
        principal_id: str,
        candidate: Candidate,
        path: Path,
        allowance: PassAllowance,
        report: ExtractionReport,
        deadline: float | None,
        lease: datetime,
    ) -> _Paged:
        """A container (`.msg`, `.zip`) read member by member (WP-PDI-25, `containers`).

        Its state is its open items and settled spans, one checkpoint row each. A
        pass gives a child the items that are due -- what is still `pending`
        first, then the holds -- and stores what became of them in one
        transaction; the items that need an elevated child (raised archive
        bounds, no address-space limit) go to one after it. Settled spans are
        never read again. The job is staged from its spans in position order, on
        its first pass, every `UNIT_RESTAGE_WINDOWS` attempts, and whenever new
        content came and nothing is pending; between those only how far it read
        is recorded. With only holds left it is `partial` and due again when the
        first of them is (`held_reason`, `next_hold`).
        """
        key = _key(candidate)
        limits = self._settings.document_limits
        source = CheckpointSource(
            candidate.drive_id,
            candidate.path,
            candidate.version,
            checkpoint_profile(limits, candidate.extractor_id),
        )
        rows = self._walk_rows(principal_id, key, source, report)
        fresh = not rows
        if fresh:
            rows = {1: WalkItem()}
        mine = PassAllowance(
            pages=self._page_share(candidate, allowance),
            ocr_pages=self._ocr_share(candidate, allowance),
        )
        ocr = self._extractors.ocr_available
        settled = moved = 0
        pages = ocr_pages = 0
        tried: set[int] = set()
        for elevated in (False, True):
            now = self._clock()
            due = sorted(
                (
                    (number, row)
                    for number, row in rows.items()
                    if isinstance(row, WalkItem)
                    and row.elevate is elevated
                    and number not in tried
                    and due_item(row, now, ocr=ocr, password_set=self._passwords)
                ),
                key=lambda entry: (not entry[1].pending, entry[1].at, entry[0]),
            )
            if not due or (tried and deadline is not None and time.monotonic() >= deadline):
                continue
            if elevated:
                report.counts["container_elevated_retry"] += 1
            result = self._extractors.extract(
                path,
                candidate.extractor_id,
                elevated_archive_limits(limits) if elevated else limits,
                mine,
                deadline,
                elevated=elevated,
                walk=tuple(row for _number, row in due),
            )
            _count_ocr(report, result)
            if result.walk is None:
                # The container itself was not read (malformed, a dead child).
                if fresh and not tried:
                    self._charge(allowance, mine)
                    return _Paged(result, False)
                report.counts["container_attempt_failed"] += 1
                break
            pages += result.pages
            ocr_pages += result.ocr_pages
            replaced = self._replaced(result.walk, due, rows, now, elevated=elevated)
            self._save_walk(principal_id, key, source, replaced, lease)
            tried.update(number for number, _row in due)
            spans = [row for row in replaced.values() if isinstance(row, WalkSpan)]
            settled += len(spans)
            moved += sum(1 for part in result.walk if part.spans)
            report.counts["checkpoints_saved"] += len(replaced)
            for number, row in replaced.items():
                rows[number] = (
                    Settled(row.at, len(row.units), row.gaps) if isinstance(row, WalkSpan) else row
                )
        self._charge(allowance, mine)
        return self._walked(
            principal_id,
            candidate,
            key,
            rows,
            report,
            settled=settled,
            progressed=moved > 0,
            pages=pages,
            ocr_pages=ocr_pages,
        )

    @staticmethod
    def _charge(allowance: PassAllowance, mine: PassAllowance) -> None:
        """What a document used of its own share, charged to the pass."""
        allowance.used_pages = min(allowance.pages, allowance.used_pages + mine.used_pages)
        allowance.used_ocr_pages = min(
            allowance.ocr_pages, allowance.used_ocr_pages + mine.used_ocr_pages
        )

    def _walk_rows(
        self, principal_id: str, key: JobKey, source: CheckpointSource, report: ExtractionReport
    ) -> dict[int, WalkItem | Settled]:
        """A container's stored state; `{}` when there is none for these bytes and profile."""
        with self._sessions() as session:
            stored = session.checkpoints(principal_id, key, units=False)
        try:
            if any(found != source for found, _checkpoint in stored):
                raise ValueError("checkpoint_source")
            return {checkpoint.first_page: read_row(checkpoint) for _source, checkpoint in stored}
        except ValueError:
            with self._sessions() as session:
                session.drop_checkpoints(principal_id, key)
            report.counts["checkpoints_invalidated"] += 1
            return {}

    def _replaced(
        self,
        walk: Sequence[WalkPart],
        due: Sequence[tuple[int, WalkItem]],
        rows: Mapping[int, WalkItem | Settled],
        now: datetime,
        *,
        elevated: bool,
    ) -> dict[int, WalkItem | WalkSpan]:
        """The rows a child's parts replace: each item's own number first, then new ones."""
        free = itertools.count(max(rows, default=0) + 1)
        replaced: dict[int, WalkItem | WalkSpan] = {}
        for part in walk:
            number, prior = due[part.index]
            held = [
                settle_or_hold(prior, item, now, elevated=elevated, password_set=self._passwords)
                for item in part.items
            ]
            records: list[WalkItem | WalkSpan] = [
                *merge_spans(part.spans, [item.at for item in part.items]),
                *held,
            ]
            for position, record in enumerate(records or [WalkSpan(prior.at)]):
                replaced[number if position == 0 else next(free)] = record
        return replaced

    def _save_walk(
        self,
        principal_id: str,
        key: JobKey,
        source: CheckpointSource,
        replaced: Mapping[int, WalkItem | WalkSpan],
        lease: datetime,
    ) -> None:
        """Store one child's rows in one transaction: all of them or none."""
        now = self._clock()
        progressed = any(isinstance(row, WalkSpan) and row.units for row in replaced.values())
        with self._sessions() as session:
            for number, row in sorted(replaced.items()):
                stored = (
                    span_row(number, row) if isinstance(row, WalkSpan) else (item_row(number, row))
                )
                if not session.save_checkpoint(
                    principal_id,
                    key,
                    source,
                    stored,
                    now,
                    lease_until=lease,
                    progressed=progressed,
                ):
                    raise _ClaimLostError
        self._saved_progress = self._saved_progress or progressed

    def _walked(
        self,
        principal_id: str,
        candidate: Candidate,
        key: JobKey,
        rows: Mapping[int, WalkItem | Settled],
        report: ExtractionReport,
        *,
        settled: int,
        progressed: bool,
        pages: int,
        ocr_pages: int,
    ) -> _Paged:
        """The attempt's outcome from the container's rows (`_container`)."""
        limits = self._settings.document_limits
        chain = ordered(rows)
        items = sorted(
            (row for row in rows.values() if isinstance(row, WalkItem)), key=lambda i: i.at
        )
        pending = [item for item in items if item.pending]
        holds = [item for item in items if not item.pending]
        count = sum(row.count for _number, row in chain)
        if holds:
            report.counts["container_places_held"] += len(holds)
        gaps = tuple(
            dict.fromkeys(
                (
                    *(item.gap for item in holds),
                    *(gap for _number, row in chain for gap in row.gaps),
                    *((f"units {count + 1}+: {PENDING}",) if pending else ()),
                )
            )
        )
        if pending:
            reason: str | None = PAGES_PENDING
            report.counts["documents_paced"] += 1
        else:
            reason = held_reason(holds) if holds else settled_reason(gaps)
        retry_at = (
            None if pending else next_hold(holds, self._clock(), ocr=self._extractors.ocr_available)
        )
        result = ExtractionResult(
            status=JobStatus.PARTIAL if items or gaps else JobStatus.STAGED,
            reason=reason,
            total_units=None if items else count,
            inspected_units=count,
            gaps=gaps,
            pages=pages,
            ocr_pages=ocr_pages,
            retry=bool(items),
        )
        since = candidate.attempts + 1 - (candidate.staged_attempt or 0)
        if (
            items
            and candidate.has_content
            and since < UNIT_RESTAGE_WINDOWS
            and (pending or not settled)
        ):
            report.counts["unit_restage_deferred"] += 1
            return _Paged(result, progressed, retry_at, restage=False)
        report.counts["unit_restaged"] += 1
        streamed = stage_stream(
            self._walk_units(principal_id, key, chain, report),
            gaps,
            partial=bool(items),
            limits=limits,
        )
        return _Paged(result, progressed, retry_at, staged=streamed)

    def _walk_units(
        self,
        principal_id: str,
        key: JobKey,
        chain: Sequence[tuple[int, Settled]],
        report: ExtractionReport,
    ) -> Iterator[Unit]:
        """The units of a container's spans in position order, one row held at a time.

        A row gone or changed meanwhile rolls the staging back (`_ChainChangedError`),
        as for any other checkpointed document (`_chain`).
        """
        for number, expected in chain:
            if not expected.count:
                continue
            with self._sessions() as session:
                batch = session.checkpoints(principal_id, key, after=number - 1, limit=1)
            report.counts["unit_stage_batches"] += 1
            if not batch or batch[0][1].first_page != number:
                raise _ChainChangedError
            checkpoint = batch[0][1]
            try:
                stored = read_row(checkpoint)
            except ValueError:
                raise _ChainChangedError from None
            if stored != expected:
                raise _ChainChangedError
            yield from span_units(checkpoint)

    def _settled_units(
        self,
        principal_id: str,
        key: JobKey,
        chain: Sequence[PageCheckpoint],
        report: ExtractionReport,
    ) -> Iterator[Unit]:
        """The units of the settled `chain`, in order (`_chain`)."""
        for checkpoint in self._chain(principal_id, key, chain, report):
            yield from checkpoint.units

    def _chain(
        self,
        principal_id: str,
        key: JobKey,
        chain: Sequence[PageCheckpoint],
        report: ExtractionReport,
    ) -> Iterator[PageCheckpoint]:
        """The settled `chain`'s checkpoints with their units, read back
        `UNIT_STAGE_BATCH` at a time (corrective 1): only one batch is ever held
        (`unit_stage_batches`). Rows outside the chain (a held page's progress, a
        legacy range read again) are stepped over.

        Corrective 2: a chain checkpoint missing or changed meanwhile (a
        concurrent drop) raises `_ChainChangedError`, so the staging is rolled
        back and the job deferred uncounted (`chain_changed`), never written
        with a hole.
        """
        expected = [(c.first_page, c.last_page) for c in chain]
        at = 0
        after = 0
        while at < len(expected):
            with self._sessions() as session:
                batch = session.checkpoints(principal_id, key, after=after, limit=UNIT_STAGE_BATCH)
            report.counts["unit_stage_batches"] += 1
            if not batch:
                raise _ChainChangedError
            for _source, checkpoint in batch:
                if at == len(expected):
                    return
                if checkpoint.first_page < expected[at][0]:
                    continue  # not part of the chain
                if (checkpoint.first_page, checkpoint.last_page) != expected[at]:
                    raise _ChainChangedError
                at += 1
                yield checkpoint
            after = batch[-1][1].first_page

    def _page_share(self, candidate: Candidate, allowance: PassAllowance) -> int:
        """The pages this document may read in this pass (fair scheduling, WP-PDI-20e).

        A document already holding content (resumed) takes at most the
        resumable share of the pages left (`resumable_ocr_share`), as for OCR,
        so one very long document paced over many passes never starves the
        others behind it; a document with none yet may take all that is left.
        """
        left = allowance.pages_left
        if candidate.has_content:
            return min(left, max(1, math.ceil(self._settings.resumable_ocr_share * left)))
        return left

    def _ocr_share(self, candidate: Candidate, allowance: PassAllowance) -> int:
        """The OCR units this document may spend in this pass (fair scheduling)."""
        left = allowance.ocr_pages_left
        share = min(self._settings.document_limits.max_document_ocr_pages, left)
        if candidate.has_content:
            # A page costs at most `document_limits.max_document_ocr_pages`, which a
            # whole pass's share affords: reached early enough, every page fits.
            share = min(share, max(1, math.ceil(self._settings.resumable_ocr_share * left)))
        return share

    def _paged(
        self,
        principal_id: str,
        candidate: Candidate,
        path: Path,
        allowance: PassAllowance,
        report: ExtractionReport,
        deadline: float | None,
        lease: datetime,
    ) -> _Paged:
        """A paged document resumed window by window (`_Paged`).

        Each settled window is checkpointed in its own transaction before the next
        starts. A window that is not extracted (a counted failure, `failed`,
        `unsupported`) ends the attempt with that result; its earlier windows are
        kept (WP-PDI-20d corrective 2: when settled pages are held, the attempt
        stages them `partial` and keeps them, never `failed` with them dropped).
        A page held for a later attempt (`HOLD_REASONS`) is stepped over: the
        pages after it are read on (forward), then each held page that is due is
        retried on its own, once a pass. `BudgetWaitError` when nothing was ever
        settled and nothing could be.
        """
        key = _key(candidate)
        limits = self._settings.document_limits
        source = CheckpointSource(
            candidate.drive_id,
            candidate.path,
            candidate.version,
            checkpoint_profile(limits, candidate.extractor_id),
        )
        with self._sessions() as session:
            # Corrective 2: no settled page's text is read here (progress rows
            # keep their regions); the units are streamed when the document is staged.
            stored = session.checkpoints(principal_id, key, units=False)
        if any(found != source for found, _checkpoint in stored):
            with self._sessions() as session:
                session.drop_checkpoints(principal_id, key)
            report.counts["checkpoints_invalidated"] += 1
            stored = []
        settled, partial = split_progress(checkpoint for _source, checkpoint in stored)
        # Pages the OCR before WP-PDI-20d gave up on (`ocr_failed`) are read again,
        # once: their range is resumed from (its successor codes are settled).
        checkpoints = [c for c in settled if not holds_legacy_ocr_failure(c)]
        if len(checkpoints) < len(settled):
            report.counts["checkpoints_legacy_ocr_failed"] += len(settled) - len(checkpoints)
        held = {page for page, progress in partial.items() if progress.held is not None}
        total = stored[0][1].total_pages if stored else None
        share = self._ocr_share(candidate, allowance)
        mine = PassAllowance(pages=self._page_share(candidate, allowance), ocr_pages=share)
        state = _PagedState(principal_id, key, source, lease, report, checkpoints, partial, held)
        stopped: str | None = None
        tried: set[int] = set()
        paced = False
        try:
            # Forward: the pages after the frontier, stepping over held pages.
            while True:
                first = settled_through(checkpoints, held) + 1
                if total is not None and first > total:
                    break
                # WP-PDI-20e: the per-document caps are this pass's share of the
                # document (pacing), never how much of it is read: the rest is
                # `pending` and read on by the next passes.
                if (
                    state.pages >= limits.max_document_pages
                    or state.units >= limits.max_passages
                    or state.chars >= limits.max_document_chars
                ):
                    paced = True
                    break
                if (
                    (checkpoints or state.advanced or tried)
                    and deadline is not None
                    and time.monotonic() >= deadline
                ):
                    break
                size = min(self._settings.checkpoint_pages, limits.max_document_pages - state.pages)
                window = (first, first + size - 1)
                later = [page for page in partial if first < page <= window[1]]
                if later:
                    # A page read in part ends the window before it: the pages ahead
                    # settle in their own child (a child stopped in that page loses
                    # nothing settled, `isolated._journal`), then it resumes first.
                    window = (first, min(later) - 1)
                bounded = replace(
                    limits,
                    max_passages=limits.max_passages - state.units,
                    max_document_chars=limits.max_document_chars - state.chars,
                )
                # A PDF pdfium could not open last attempt, with nothing read: opened
                # again in an elevated child, so a limit is never judged `malformed`.
                reopen = (
                    candidate.extractor_id == "pdf"
                    and candidate.reason == PDF_OPEN_FAILED
                    and not (checkpoints or partial or tried or state.advanced)
                )
                if reopen:
                    report.counts["pdf_open_elevated_retry"] += 1
                    state.open_elevated = True
                result = self._window(
                    path,
                    candidate,
                    bounded,
                    mine,
                    deadline,
                    window,
                    partial,
                    report,
                    elevated=reopen,
                )
                if result.done_through is None:
                    return self._unextracted(candidate, result, state, total)
                total = result.total_units
                checkpoint = self._settle(state, result, first)
                stopped_in: PageProgress | None = result.progress  # typed: `.page`
                if result.reason in HOLD_REASONS and stopped_in is not None:
                    tried.add(stopped_in.page)
                    if self._hold(state, result, total):
                        tried.discard(stopped_in.page)  # its elevated retry, below
                    continue  # the pages after it are read on
                moved = self._keep_progress(
                    principal_id, key, source, result, partial, total, lease, report
                )
                state.advanced = state.advanced or moved
                if result.reason == "ocr_engine_unavailable":
                    stopped = result.reason
                    break
                settled_all = checkpoint is not None and checkpoint.last_page >= min(
                    window[1], total or 0
                )
                if not settled_all and not moved:
                    # Deadline, allowance or the pass's share (`full` between pages,
                    # WP-PDI-20e): a later pass goes on.
                    paced = paced or (
                        checkpoint is not None
                        and (
                            state.units >= limits.max_passages
                            or state.chars >= limits.max_document_chars
                        )
                    )
                    break
            # Then each held page that is due, on its own, once a pass; a page that
            # crashed twice is retried with the elevated memory limit first
            # (corrective 3), at once if its second crash was in this pass.
            queue = sorted(held - tried)
            while queue:
                page = queue.pop(0)
                progress = partial.get(page)
                if progress is None or page not in held:
                    continue
                if stopped is not None or total is None:
                    break
                if progress.not_before is not None and progress.not_before > self._clock():
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    break
                crashed = progress.crashes >= PAGE_CRASH_SETTLES
                # A page a normal child ran out of memory on (`elevate`, corrective
                # 5) is retried elevated too.
                elevated = crashed or progress.elevate
                tried.add(page)
                if crashed:
                    report.counts["page_crash_elevated_retry"] += 1
                elif elevated:
                    report.counts["held_memory_elevated_retry"] += 1
                else:
                    report.counts["pages_held_retried"] += 1
                result = self._window(
                    path,
                    candidate,
                    limits,
                    mine,
                    deadline,
                    (page, page),
                    partial,
                    report,
                    elevated=elevated,
                )
                if result.done_through is None:
                    if elevated:
                        continue  # the elevated child died with no journal: still held
                    return self._unextracted(candidate, result, state, total)
                total = result.total_units
                if self._settle(state, result, page) is not None:
                    held.discard(page)
                    report.counts["pages_held_settled"] += 1
                    continue
                if result.reason in HOLD_REASONS and result.progress is not None:
                    if self._hold(state, result, total, elevated=elevated):
                        queue.append(page)  # now its elevated retry
                    continue
                if result.reason == "ocr_engine_unavailable":
                    stopped = result.reason
                    break
                # Stopped by the deadline or the allowance with more read: still held.
                again: PageProgress | None = result.progress  # typed: `.page` is its field
                if again is not None and again.page == page:
                    self._hold(state, result, total, attempt=False)
        finally:
            allowance.used_pages = min(allowance.pages, allowance.used_pages + mine.used_pages)
            allowance.used_ocr_pages = min(
                allowance.ocr_pages, allowance.used_ocr_pages + mine.used_ocr_pages
            )
        retry_at = _held_retry(partial, held, self._clock())
        memory = _held_memory(partial, held)
        if memory:
            # Pages a child ran out of memory on, every time (corrective 4): held
            # (never settled) until the container affords them; watched by this count.
            report.counts["pages_held_memory"] += len(memory)
        if total is None or (not checkpoints and total > 0 and not state.advanced):
            if held and total is not None:
                # Nothing settled, only held pages: deferred (never counted) until the
                # first of them is due.
                reason = partial[min(held)].held or PAGES_HELD
                return _Paged(
                    ExtractionResult(JobStatus.DEFERRED, reason, retry=True), False, retry_at
                )
            if stopped is not None:
                return _Paged(ExtractionResult(JobStatus.DEFERRED, stopped, retry=True), False)
            raise BudgetWaitError
        plan = plan_assembly(
            checkpoints,
            total=total,
            stopped=stopped,
            holes=held,
            memory=memory,
            plans=_held_for(partial, held, HELD_PLAN),
        )
        frontier = settled_through(checkpoints, held)
        if paced and frontier < total:
            # Visible pacing (WP-PDI-20e): the pages this pass's share left for later.
            report.counts["documents_paced"] += 1
            report.counts["pages_pending_paced"] += total - frontier
        only_held = bool(held) and frontier >= total
        result = replace(plan.result, pages=state.pages, ocr_pages=state.ocr_pages)
        progressed = state.pages > 0 or state.advanced
        retry_at = retry_at if only_held else None
        # Corrective 2: staged as a document of units is -- on its first pass
        # (no content yet), once `UNIT_RESTAGE_WINDOWS` attempts have passed
        # since its last staging, and when it is settled -- streamed from the
        # checkpoints; between those points only how far it read is recorded.
        # A unit document reads one window a pass; a paged pass reads many
        # (`checkpoint_pages` each), so its cadence counts attempts, never
        # windows. Corrective 3: counted from the attempt that last staged it
        # (`staged_attempt`), so deferrals between passes can delay a restage
        # by at most that many attempts, never skip it.
        since = candidate.attempts + 1 - (candidate.staged_attempt or 0)
        if result.retry and candidate.has_content and since < UNIT_RESTAGE_WINDOWS:
            report.counts["paged_restage_deferred"] += 1
            return _Paged(result, progressed, retry_at, restage=False)
        report.counts["paged_restaged"] += 1
        staged = self._stream_plan(principal_id, key, plan, report)
        return _Paged(result, progressed, retry_at, staged=staged)

    def _stream_plan(
        self, principal_id: str, key: JobKey, plan: AssemblyPlan, report: ExtractionReport
    ) -> StreamedStaging:
        """A paged document's staging, streamed from its stored chain (corrective 2):
        each checkpoint's units are read when the store writes them, merged in page
        order with the held pages' placeholders (`interleave`)."""
        chain = self._chain(principal_id, key, plan.ordered, report)
        return stage_stream(
            interleave(chain, plan.waiting),
            plan.result.gaps,
            partial=plan.result.status is JobStatus.PARTIAL,
            limits=self._settings.document_limits,
        )

    def _window(
        self,
        path: Path,
        candidate: Candidate,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None,
        window: tuple[int, int],
        partial: dict[int, PageProgress],
        report: ExtractionReport,
        *,
        elevated: bool = False,
    ) -> ExtractionResult:
        """One window in its child, resuming its first page when it was read in part.

        `elevated`: in a child with the elevated memory limit (a page that
        crashed twice, corrective 3).
        """
        resumed = partial.get(window[0])
        if elevated:
            result = self._extractors.extract(
                path,
                candidate.extractor_id,
                limits,
                allowance,
                deadline,
                window,
                progress=resumed,
                elevated=True,
            )
        elif resumed is None:
            result = self._extractors.extract(
                path, candidate.extractor_id, limits, allowance, deadline, window
            )
        else:
            report.counts["pages_resumed_in_part"] += 1
            result = self._extractors.extract(
                path,
                candidate.extractor_id,
                limits,
                allowance,
                deadline,
                window,
                progress=resumed,
            )
        _count_ocr(report, result)
        return result

    def _settle(
        self, state: _PagedState, result: ExtractionResult, first: int
    ) -> PageCheckpoint | None:
        """Save the window's settled pages, if any (`checkpoint_of`)."""
        checkpoint = checkpoint_of(result, first)
        if checkpoint is None:
            return None
        self._save(state, checkpoint, progressed=True)
        # Only its metadata is kept for the pass (corrective 2): staging streams
        # the units back from the store.
        state.checkpoints.append(replace(checkpoint, units=()))
        state.pages += checkpoint.last_page - checkpoint.first_page + 1
        state.ocr_pages += checkpoint.ocr_pages
        state.units += len(checkpoint.units)
        state.chars += sum(len(unit.text) for unit in checkpoint.units)
        state.report.counts["checkpoints_saved"] += 1
        for page in range(checkpoint.first_page, checkpoint.last_page + 1):
            state.partial.pop(page, None)
            state.held.discard(page)
        return checkpoint

    def _save(self, state: _PagedState, checkpoint: PageCheckpoint, *, progressed: bool) -> None:
        with self._sessions() as session:
            if not session.save_checkpoint(
                state.principal,
                state.key,
                state.source,
                checkpoint,
                self._clock(),
                lease_until=state.lease,
                progressed=progressed,
            ):
                raise _ClaimLostError
        self._saved_progress = self._saved_progress or progressed

    def _hold(
        self,
        state: _PagedState,
        result: ExtractionResult,
        total: int | None,
        *,
        attempt: bool = True,
        elevated: bool = False,
    ) -> bool:
        """Hold a page for a later attempt, or settle it alone after a repeated crash.

        WP-PDI-20d corrective 2. The page keeps every region it read (a stop
        outside any recognition keeps the earlier row's reads), counts the
        attempts in a row that settled no more regions (`idle`, the backoff) and
        the children that died on it outside any recognition (`crashes`): the
        second is settled as a `page_render_failed` gap of that page alone; the
        document's other pages are never affected. `attempt=False`: a held page
        stopped by the deadline or the allowance keeps its reason, uncounted.

        Corrective 3: a page is settled only when a child with the elevated
        memory limit (`elevated`) crashed on it too; its second crash in a normal
        child holds it, due at once, and returns `True`: the caller retries it so
        (`page_crash_elevated_retry`). A limit in the elevated child (a resource
        signal, the cgroup's OOM kill) holds it, never settles it.

        Corrective 4: the child (`isolated._journal`) reports an elevated crash
        as `page_crashed` only for a fault signal with its peak well under the
        container's memory; anything else there is `held_memory`.
        """
        found: PageProgress | None = result.progress  # typed: `.page` is its field
        if found is None or total is None or result.reason is None:
            return False
        page, reason, report = found.page, result.reason, state.report
        prior = state.partial.get(page)
        newer = not found.fresh and (prior is None or found.reads >= prior.reads)
        base = found if newer or prior is None else prior
        progressed = _regions(base) > (0 if prior is None else _regions(prior))
        crashes = 0 if prior is None else prior.crashes
        if not attempt:
            reason = (prior.held if prior is not None else None) or reason
        else:
            report.counts[reason] += 1
        if attempt and reason == PAGE_CRASHED:
            crashes += 1
            report.counts["page_render_failed_strike"] += 1
            if crashes >= PAGE_CRASH_SETTLES and elevated:
                gone = PageCheckpoint(
                    first_page=page,
                    last_page=page,
                    total_pages=total,
                    units=(),
                    inspected=0,
                    ocr_pages=0,
                    gaps=(f"pages {page}: {PAGE_RENDER_FAILED}",),
                )
                self._save(state, gone, progressed=False)
                state.checkpoints.append(gone)
                state.partial.pop(page, None)
                state.held.discard(page)
                report.counts["page_render_failed_settled"] += 1
                report.counts["page_crash_elevated_settled"] += 1
                return False
        if not attempt and not progressed:
            return False  # nothing more read and no attempt made: the row stands
        idle = 0 if progressed else (0 if prior is None else prior.idle) + 1
        # A second crash, or (corrective 5) running out of memory, outside the
        # elevated child: due at once, retried elevated, and from then on always
        # elevated after memory (`elevate`). Only once an elevated attempt ends
        # `held_memory` too does the idle backoff apply.
        memory = attempt and reason == HELD_MEMORY
        elevate = (attempt and reason == PAGE_CRASHED and crashes >= PAGE_CRASH_SETTLES) or memory
        flag = (prior is not None and prior.elevate) or base.elevate or memory
        now_due = elevate and not elevated
        kept = replace(
            base,
            held=reason,
            idle=idle,
            crashes=crashes,
            not_before=None if progressed or now_due else backoff(idle, self._clock()),
            elevate=flag,
        )
        self._save(state, progress_checkpoint(kept, total), progressed=progressed)
        state.partial[page] = kept
        state.held.add(page)
        state.advanced = state.advanced or progressed
        if attempt:
            report.counts["pages_held"] += 1
        return now_due

    def _unextracted(
        self,
        candidate: Candidate,
        result: ExtractionResult,
        state: _PagedState,
        total: int | None,
    ) -> _Paged:
        """A window that was not extracted, as the attempt's outcome.

        With nothing settled it stands (a counted failure, a limit, `failed`,
        `unsupported`). With settled or held pages, a document-level end that
        would make the job `failed` (a refusal, or the `MAX_FAILURES`-th counted
        failure) stages what was read `partial` and keeps the checkpoints
        (WP-PDI-20d corrective 2): settled pages are never discarded.

        A PDF pdfium could not open (`malformed`) is no verdict on bytes it
        already read pages of (corrective 3): with checkpoints or a page's
        progress it is an uncounted `resource_limit` deferral (an allocation
        failure at open looks the same). With none it is judged `malformed`
        only when the previous attempt failed to open it too
        (`PDF_OPEN_FAILED`, uncounted, first) and this one, in an elevated child
        (corrective 4: `open_elevated`), failed to open it again: a clean
        verdict, not a resource death (which is a `resource_limit` deferral).
        """
        if candidate.extractor_id == "pdf" and (
            result.status is JobStatus.FAILED and result.reason == "malformed"
        ):
            retry_at = self._clock() + SOURCE_RETRY
            if state.checkpoints or state.partial:
                state.report.counts["pdf_open_failed_deferred"] += 1
                deferred = ExtractionResult(JobStatus.DEFERRED, "resource_limit", retry=True)
                return _Paged(deferred, False, retry_at)
            if candidate.reason != PDF_OPEN_FAILED or not state.open_elevated:
                state.report.counts["pdf_open_failed_deferred"] += 1
                deferred = ExtractionResult(JobStatus.DEFERRED, PDF_OPEN_FAILED, retry=True)
                return _Paged(deferred, False, retry_at)
        counted = result.status is JobStatus.DEFERRED and result.reason in COUNTED_FAILURES
        exhausting = counted and self._exhausts(candidate)
        ending = result.status in (JobStatus.FAILED, JobStatus.UNSUPPORTED) or exhausting
        if not ending or total is None or not (state.checkpoints or state.held):
            return _Paged(result, False)
        reason = "retries_exhausted" if exhausting else result.reason or "extractor_error"
        plan = plan_assembly(
            state.checkpoints,
            total=total,
            stopped=reason,
            holes=state.held,
            memory=_held_memory(state.partial, state.held),
            plans=_held_for(state.partial, state.held, HELD_PLAN),
        )
        state.report.counts["kept_checkpoints_on_failure"] += 1
        return _Paged(
            replace(
                plan.result,
                status=JobStatus.PARTIAL,
                reason=reason,
                retry=False,
                pages=state.pages,
                ocr_pages=state.ocr_pages,
            ),
            False,
            keep=True,
            failure=counted or result.status is JobStatus.FAILED,
            staged=self._stream_plan(state.principal, state.key, plan, state.report),
        )

    def _keep_progress(
        self,
        principal_id: str,
        key: JobKey,
        source: CheckpointSource,
        result: ExtractionResult,
        partial: dict[int, PageProgress],
        total: int | None,
        lease: datetime,
        report: ExtractionReport,
    ) -> bool:
        """Persist a page left unfinished (WP-PDI-20d); whether it read more than before.

        Its progress row (`progress_checkpoint`) is saved at once, like a settled
        range, so a later window or pass resumes it with every read kept. A
        settled range starting at that page replaces the row.
        """
        if result.progress is None or total is None:
            return False
        progress: PageProgress = result.progress  # typed: `.page` is its field
        before = partial.get(progress.page)
        if progress.fresh:
            # A page a child was stopped on outside any recognition: remembered so
            # the next window ends before it and then reads it fresh, but never
            # over a row that holds reads.
            if before is not None:
                return False
        elif progress.reads <= 0 or (before is not None and progress.reads <= before.reads):
            return False
        with self._sessions() as session:
            if not session.save_checkpoint(
                principal_id,
                key,
                source,
                progress_checkpoint(progress, total),
                self._clock(),
                lease_until=lease,
                # More regions settled (read or lost), not only more attempts.
                progressed=(
                    progressed := _regions(progress) > (0 if before is None else _regions(before))
                ),
            ):
                raise _ClaimLostError
        self._saved_progress = self._saved_progress or progressed
        partial[progress.page] = progress
        report.counts["pages_saved_in_part"] += 1
        return not progress.fresh


#: A page a child died on outside any recognition this many times is settled alone.
PAGE_CRASH_SETTLES: Final = 2
#: The deferral reason of a document whose only unfinished pages are held.
PAGES_HELD: Final = "pages_held"
#: Child events also counted by their own name (WP-PDI-20d corrective 3).
_BARE_EVENTS: Final = frozenset(
    {
        "page_crash_resource_suspected",
        "page_crash_elevated_held_memory",
        "child_teardown_crashed",
        # Corrective 5.
        "image_over_budget_held",
        "image_over_budget_elevated_settled",
        "page_plan_reduced_scale",
        "page_plan_held",
        "image_plan_held",
        # WP-PDI-20e: pages recognised below full resolution (their method says so).
        "page_ocr_reduced_dpi",
        "image_over_budget_elevated_held",
        "page_ocr_reduced_scale",
    }
)


@dataclass(slots=True)
class _PagedState:
    """One attempt's paged bookkeeping, shared by its windows (`_paged`).

    `principal`: the server-resolved Principal the pass runs as (never caller-stated).
    """

    principal: str
    key: JobKey
    source: CheckpointSource
    lease: datetime
    report: ExtractionReport
    checkpoints: list[PageCheckpoint]
    partial: dict[int, PageProgress]
    held: set[int]
    pages: int = 0
    ocr_pages: int = 0
    #: Units and characters this attempt settled (the pass's share, WP-PDI-20e).
    units: int = 0
    chars: int = 0
    advanced: bool = False
    #: This attempt opened the PDF in an elevated child (`PDF_OPEN_FAILED`, corrective 4).
    open_elevated: bool = False


@dataclass(frozen=True, slots=True)
class _Paged:
    """An attempt's outcome: its result, whether it progressed, and how it is recorded.

    `retry_at`: when only held pages are left, the first of them is due then.
    `keep`: settled checkpoints are kept though the result is settled (a
    document-level failure with pages settled). `failure`: a counted failure.
    """

    result: ExtractionResult
    progressed: bool
    retry_at: datetime | None = None
    keep: bool = False
    failure: bool = False
    #: Passages staged already (streamed from the checkpoints, corrective 1).
    staged: StreamedStaging | None = None
    #: `False`: record the result but keep the staged passages (no restage).
    restage: bool = True


def _regions(progress: PageProgress) -> int:
    """The regions a page has settled (read or lost): its progress, not its attempts."""
    return len(progress.read) + len(progress.lost)


def _held_retry(
    partial: Mapping[int, PageProgress], held: Iterable[int], now: datetime
) -> datetime | None:
    """When the first held page is due again (now when one is due already)."""
    times = [partial[page].not_before or now for page in held if page in partial]
    return min(times) if times else None


def _held_memory(partial: Mapping[int, PageProgress], held: Iterable[int]) -> set[int]:
    """The held pages a child ran out of memory on (`HELD_MEMORY`, corrective 4)."""
    return _held_for(partial, held, HELD_MEMORY)


def _held_for(partial: Mapping[int, PageProgress], held: Iterable[int], reason: str) -> set[int]:
    """The held pages held for `reason`."""
    return {page for page in held if page in partial and partial[page].held == reason}


def _principal_token(principal_id: str) -> str:
    """The opaque prefix of one principal's kept copies (`ScratchSpace.sweep`)."""
    return hashlib.sha256(f"kept\0{principal_id}".encode()).hexdigest()[:12]


def _job_token(principal_id: str, key: JobKey) -> str:
    """A job's kept-copy token: its principal's prefix, then the job's own digest."""
    digest = hashlib.sha256("\0".join((principal_id, *key)).encode()).hexdigest()
    return _principal_token(principal_id) + digest[:28]


def _kept_tokens(principal_id: str, candidate: Candidate) -> tuple[str, str]:
    """Opaque names of a job's kept copy: the job, and its source's version and size."""
    version = hashlib.sha256(f"{candidate.version}\0{candidate.size}".encode()).hexdigest()
    return _job_token(principal_id, _key(candidate)), version[:40]


def _kept_live(job: JobRow, limit: int) -> bool:
    """Whether a job may still be read again (its kept copy stays; corrective 3)."""
    if job.status in (JobStatus.STAGED, JobStatus.FAILED, JobStatus.UNSUPPORTED):
        return False
    if job.status is JobStatus.PARTIAL and job.next_attempt_at is None:
        return False
    if job.status is JobStatus.DEFERRED and job.reason == PASSWORD_REQUIRED:
        return False  # WP-PDI-22: it may wait long; read again when the set changes
    return not (job.status is JobStatus.DEFERRED and job.reason == OVER_LIMIT and job.size > limit)


#: Deferrals that mean the copy no longer stands for the source, or (WP-PDI-22)
#: that it waits for the owner rather than for a later pass.
_SOURCE_GONE: Final = frozenset({"bytes_changed", "source_unavailable", PASSWORD_REQUIRED})


def _settles(status: JobStatus, reason: str | None, retry: datetime | None) -> bool:
    """Whether a finish ends the job's passes over these bytes (its kept copy goes)."""
    if status is JobStatus.DEFERRED:
        return reason in _SOURCE_GONE
    if status is JobStatus.PARTIAL:
        return retry is None
    return True


def _key(candidate: Candidate) -> JobKey:
    return (
        candidate.project_id,
        candidate.sha256,
        candidate.extractor_id,
        candidate.extractor_version,
    )


def _count_ocr(report: ExtractionReport, result: ExtractionResult) -> None:
    """What OCR recovery did, as run counts (`ocr_failed_ocr_timeout`, `ocr_split`, ...).

    WP-PDI-20d: why a recognition failed (timeout, engine error, output too
    large), how often a region was split and re-read, and the area lost, so a
    `partial` page is diagnosable from the pass's log without re-running it.
    """
    for name, count in result.ocr_events:
        report.counts[f"ocr_{name}"] += count
        if name in _BARE_EVENTS:
            report.counts[name] += count  # a code the deploy watches by its own name
        if name == "engine_cli" and count:
            _LOGGER.warning(
                "PDI extraction read with the tesseract command line, not libtesseract: "
                "OCR runs under blanket timeouts (the library did not load in the "
                "extraction child, or MY_PA_PDI_EXTRACTION_OCR_CEILING_SECONDS is 0)"
            )


def _out_of_pages(candidate: Candidate, allowance: PassAllowance) -> bool:
    if candidate.extractor_id == "pdf":
        return allowance.pages_left == 0
    if candidate.extractor_id in IMAGE_EXTRACTORS:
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

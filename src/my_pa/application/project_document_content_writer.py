"""The native CONTENT writer and its admission (WP-PDI-12, PDI-PLAT-23).

One pass, per writer-claimed project (`project_document_content_writer_states`,
the operator's claim that My PA is the *single* writer of that project's
CONTENT head), in queue order (due first, least recently passed first):

1. **Preconditions.** The CONTENT kind is registered and enabled, the
   Principal owns the project, the registered workspace is the approved one
   (`workspace_id`, `workspace_not_approved`) and is configured `direct`
   (writable) and the project root is not inside any of the project's
   mirror roots (CONTENT is never written to the source mirror). The root
   registry is read back and must be the registered one (`registry_changed`).
   An admitted capture INDEX must exist (the dependency every object needs).
2. **Ownership.** `CONTENT/manifest.json` and the active head are read. A
   pointer naming a generation the writer did not record, or a head another
   producer published, is refused `ownership_conflict` and nothing is written:
   adopting another producer's chain is an operator decision.
3. **Recovery.** A pointer the writer committed but did not admit (a crash
   between commit and admission) is admitted first, through the same promotion
   path as step 7. Only if the writer's own promotion policy refuses it
   (`binding_changed`) is the next generation written on top of it, carrying
   only the corrective invalidation rows (at most `max_generations` in the
   chain); any other refusal stops the pass with its code and backs off.
   Generation records the chain no longer reaches (never admitted) are
   forgotten; their immutable files are reused byte-identically by the retry.
   A live lease of another pass on the project is never taken over.
   **Abandonment** (WP-PDI-19): a recovery refused with a code in
   `ABANDONABLE_REFUSALS` (a contract failure of the chain's own bytes against
   the admitted catalog, which no retry and no stacked generation can cure) is
   never retried and never re-admitted. Every generation from the head to the
   pointer is marked `refused` with that code in the writer's own records (kept
   for audit, never forgotten), and the pass plans from the last *admitted*
   publication: the next generation's predecessor is the active head, and the
   pointer is compare-and-swapped over the refused one (its preimage
   preserved). With nothing to publish, the pointer is set back to the active
   head itself. A dry run plans the same when the admission's recorded failure
   is such a refusal of this very pointer version.
4. **Plan.** Every eligible current item (the store's join: current in the
   active INDEX, binding `verified` at its current eTag over hashed local
   bytes, staged extraction text under a current profile) whose built object is
   not already valid. New items before rebuilds, round-robin across drives
   (fairness across libraries), within the document, byte and time budgets.
   Failed builds back off per build key. Every valid object of ours whose exact
   version is still current but whose binding no longer verifies those bytes
   is invalidated (`binding_<status>`); a rebuild of the same version and
   profile invalidates its predecessor (`superseded_by_rebuild`) only when it
   is strictly more complete (`domain...content_writer.more_complete`, WP-PDI-19);
   otherwise the valid object is kept, no row is written and the build is
   recorded `kept_not_more_complete` (not rebuilt while the item has a valid
   object; a new staged extraction is a new build key). A rebuild whose version
   key is already stored is upserted citing the *stored* metadata, and one whose
   folder is already written adopts that folder's metadata
   (`adopt_metadata`): a row never cites metadata other than the object's own. Neither reason
   withholds the item (they are not `WITHHOLDING_REASONS`). A generation
   carries at most `max_rows` delta rows, invalidations first; the rest waits.
   Its bytes stay within half the admission unit budget.
   **Set aside** (WP-PDI-21): before anything is built, a candidate whose exact
   source version (drive, item, eTag) already has a stored object of other
   source bytes (SharePoint rewrote the file without a new eTag) is recorded
   `failed` / `source_bytes_changed_same_version` with no retry time and left
   out of the generation: the admission refuses any generation introducing it
   (`source_version_conflict`, still enforced there), and the item would be
   rebuilt into every generation. Counted `item_set_aside_<reason>`; re-checked
   every pass and eligible again once its eTag changes (a new build key; the
   stale record is forgotten) or nothing stored conflicts. Its old object is
   invalidated as usual (`binding_bytes_changed`).
5. **Build** (`domain.project_documents.content_writer`): staged passages and
   the eligible native classification only -- never a re-sync, re-extraction
   or re-classification. Same input, same bytes.
6. **Commit**: objects create-only (an equal existing file is reused, any
   other is `object_conflict`) with digest readback, each object only while
   the pass's projected cost still fits `max_seconds` (checked before every
   object after the first: the object's write and the admission's read of it,
   the read of every object already written and the fixed publish tail, all
   at the measured cost of a file); the rows of the objects not written are
   deferred to the next pass and the generation is rebuilt over the rest.
   Then the delta and the
   registry copy, all without the lock; then, under the files workspace lock,
   the envelope *last* and the pointer compare-and-swap against the version
   observed in step 2 (create when absent, else replace with that `expected_version`, preserving the
   preimage as a `project_documents.content_pointer` file version). A moved
   pointer is `pointer_conflict`. Then the pointer is read back byte-exact
   (`readback_mismatch`: the generation stays `committed`, the pointer is not
   restored, since the bytes found may be another writer's).
7. **Admission**: `ProjectDocumentAdmission.admit_written`, at once and
   atomically, with every WP-PDI-2 rule, the chain whole or not at all. Its
   promotion policy, run inside the activation transaction, re-verifies the
   writer claim, the head's ownership and a `verified` binding over the same
   bytes for every object the chain makes valid (at its own eTag, current or
   not) and every other valid object still current (rows locked `FOR SHARE`);
   a refusal admits nothing and the last good head stays.

`dry_run` does steps 1-5 and validates the generation it would write, writing
nothing (not even attempt counters). Failures are closed codes with backoff
(`retry_base_seconds` doubling to `retry_max_seconds`); a pass never raises on
one project's failure. The writer never reads or writes outside the registered
project root of a configured `direct` workspace.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol, cast

from my_pa.application.project_documents import (
    DEFAULT_MAX_UNIT_BYTES,
    MAX_POINTER_BYTES,
    ProjectDocumentAdmission,
    ProjectDocumentStore,
    RegistrationRefusedError,
)
from my_pa.contracts.ports import (
    FileWorkspaceEntry,
    FileWorkspaceRepository,
    FileWorkspaceStore,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesDomainError, FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.project_documents import content, contract
from my_pa.domain.project_documents.catalog import KindState
from my_pa.domain.project_documents.content import ObjectIdentity
from my_pa.domain.project_documents.content_writer import (
    PRODUCER_NAME,
    BindingFact,
    BuiltGeneration,
    BuiltObject,
    Candidate,
    ClassificationValue,
    Completeness,
    DeltaOp,
    GenerationRecord,
    IndexDependency,
    ItemRecord,
    NativeObject,
    StagedExtraction,
    StagedText,
    UnboundSourceError,
    WriterState,
    adopt_metadata,
    binding_violation,
    build_generation,
    build_object,
    fold,
    more_complete,
    over_content_limits,
    pointer_bytes,
    strict_binding_violation,
    validate_generation,
)
from my_pa.domain.project_documents.contract import ContractError, PublicationKind, Registry
from my_pa.domain.project_documents.extraction import (
    ResumableDocument,
    pending_pages,
    placeholder_page,
    resumable_counts,
)
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "ABANDONABLE_REFUSALS",
    "KEPT_REASON",
    "MAX_ROWS",
    "POINTER_CAUSE",
    "SAME_VERSION_REASON",
    "SET_ASIDE_REASONS",
    "TAIL_FILES",
    "WRITE_SHARE",
    "ContentWriterLockedError",
    "ContentWriterSettings",
    "ContentWriterStore",
    "ProjectDocumentContentWriter",
    "WriterReport",
]

#: The file-version cause of a replaced pointer's preserved preimage.
POINTER_CAUSE: Final = "project_documents.content_pointer"
#: The share of `max_seconds` planning and building may use before the first
#: object is written: the rest is for writing, publishing and admitting (WP-PDI-13).
WRITE_SHARE: Final = 0.5
#: The publish tail's file operations, charged at the measured cost of one object
#: file before each object is written (WP-PDI-13 corrective cycle 1): the delta,
#: registry, envelope and pointer writes, the pointer readback, and the
#: admission's reads of the pointer, envelope, delta and registry.
TAIL_FILES: Final = 9
#: The most delta rows one generation carries (the consumer refuses over 10 000).
MAX_ROWS: Final = 5_000
_POINTER: Final = "CONTENT/manifest.json"
_DIRECT: Final = "direct"
#: The writer's own promotion-policy refusal: the only one corrected by stacking.
_POLICY_REFUSAL: Final = "binding_changed"
#: Admission outcomes that moved the head (no failure, no backoff).
_PROGRESS: Final = frozenset({"admitted", "admitted_pointer_advanced", "advanced"})
#: The writer's record state of an abandoned (refused, never re-admitted) generation.
_REFUSED: Final = "refused"
#: Admission refusals of the writer's own committed chain that are terminal
#: (WP-PDI-19): contract failures of the chain's own delta and object bytes
#: against the admitted catalog. The bytes are immutable, so no retry and no
#: stacked generation admits them; the chain is abandoned instead. Refusals that
#: may pass later (files, budgets, dependencies, bindings, pointer moves) are
#: not here and keep their backoff.
ABANDONABLE_REFUSALS: Final = frozenset(
    {
        "object_mismatch",
        "object_unknown",
        "artifact_unreferenced",
        "count_mismatch",
        "delta_invalid",
        "metadata_invalid",
        "passage_invalid",
        "classification_invalid",
        "duplicate_locator",
        "evidence_unlocated",
        "version_key_mismatch",
        "payload_mismatch",
        "source_version_conflict",
    }
)
#: The item reason of a build kept out of the delta: not more complete than the
#: valid object of the same source version (WP-PDI-19).
KEPT_REASON: Final = "kept_not_more_complete"
#: WP-PDI-21: the item reason of a candidate set aside before it is built: its exact
#: source version (drive, item, eTag) already has a stored object of other bytes
#: (SharePoint changed the file without a new eTag). The admission refuses any
#: generation introducing it (`source_version_conflict`), and the item would be
#: rebuilt into every generation, so it is kept out instead; it is eligible again
#: once its eTag changes (a new source version) or no stored object conflicts.
SAME_VERSION_REASON: Final = "source_bytes_changed_same_version"
#: The settled per-item reasons a candidate is set aside for (recorded `failed`
#: with no retry time: re-checked every pass, never backed off, never retried on
#: a timer). A per-item cause of an admission refusal the writer can detect
#: before building belongs here, never in a whole-writer backoff.
SET_ASIDE_REASONS: Final = frozenset({SAME_VERSION_REASON})


class ContentWriterLockedError(Exception):
    """Another pass holds the writer's single-flight lock."""


class _ObjectConflictError(ValueError):
    """The version key's written folder holds metadata of another object."""


class _RefusedError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ContentWriterStore(ProjectDocumentStore, Protocol):
    """The catalog plus the writer's own records (`SqlProjectDocumentContentWriterStore`)."""

    @property
    def file_workspace(self) -> FileWorkspaceRepository: ...

    def writer_state(self, principal_id: str, project_id: str) -> WriterState | None: ...

    def writer_states(self, principal_id: str) -> list[WriterState]: ...

    def set_claim(
        self, principal_id: str, project_id: str, enabled: bool, now: datetime
    ) -> None: ...

    def begin(
        self, principal_id: str, project_id: str, *, lease_until: datetime, now: datetime
    ) -> str: ...

    def finish(
        self,
        principal_id: str,
        project_id: str,
        *,
        outcome: str,
        failure_code: str | None,
        next_attempt_at: datetime | None,
        now: datetime,
        published: str | None = None,
        admitted: str | None = None,
    ) -> None: ...

    def mirror_roots(self, principal_id: str, project_id: str) -> list[tuple[str, str]]: ...

    def index_dependency(self, principal_id: str, project_id: str) -> IndexDependency | None: ...

    def producer_of(
        self, principal_id: str, project_id: str, publication_id: str
    ) -> str | None: ...

    def native_valid(self, principal_id: str, project_id: str) -> dict[str, NativeObject]: ...

    def stored_objects(
        self, principal_id: str, project_id: str, version_keys: Sequence[str]
    ) -> dict[str, NativeObject]: ...

    def object_completeness(
        self, principal_id: str, project_id: str, version_keys: Sequence[str]
    ) -> dict[str, Completeness]: ...

    def binding_facts(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str]],
        *,
        lock: bool = False,
    ) -> dict[tuple[str, str], BindingFact]: ...

    def candidates(self, principal_id: str, project_id: str) -> list[Candidate]: ...

    def resumable_documents(self, principal_id: str, project_id: str) -> list[ResumableDocument]:
        """The project's documents still being extracted over passes (`resumable_counts`)."""
        ...

    def staged_text(
        self, principal_id: str, project_id: str, candidate: Candidate
    ) -> tuple[StagedText, ...] | None: ...

    def classification_values(
        self, principal_id: str, project_id: str, candidate: Candidate
    ) -> list[ClassificationValue]: ...

    def items(
        self, principal_id: str, project_id: str, build_keys: Sequence[str]
    ) -> dict[str, ItemRecord]: ...

    def built_sources(
        self, principal_id: str, project_id: str, version_keys: Sequence[str]
    ) -> dict[str, tuple[str, str]]: ...

    def recorded_object(
        self, principal_id: str, project_id: str, version_key: str
    ) -> ItemRecord | None: ...

    def record_item(
        self,
        principal_id: str,
        project_id: str,
        candidate: Candidate,
        *,
        status: str,
        now: datetime,
        reason: str | None = None,
        next_attempt_at: datetime | None = None,
        built: dict[str, object] | None = None,
    ) -> None: ...

    def keep_item(
        self, principal_id: str, project_id: str, build_key: str, reason: str, now: datetime
    ) -> None: ...

    def mark_published(
        self, principal_id: str, project_id: str, version_keys: Sequence[str], publication: str
    ) -> None: ...

    def release_set_aside(
        self, principal_id: str, project_id: str, reasons: Sequence[str], keep: Sequence[str]
    ) -> None:
        """Forget `failed` records with one of `reasons` whose build key is not in `keep`."""
        ...

    def generations(
        self, principal_id: str, project_id: str, states_: Sequence[str] | None = None
    ) -> list[GenerationRecord]: ...

    def record_generation(
        self,
        principal_id: str,
        project_id: str,
        *,
        publication_id: str,
        predecessor: str | None,
        index_publication_id: str,
        ops: Sequence[DeltaOp],
        objects_count: int,
        size: int,
        envelope_sha256: str,
        now: datetime,
    ) -> None: ...

    def set_generation_state(
        self,
        principal_id: str,
        project_id: str,
        publication_id: str,
        state: str,
        now: datetime,
        *,
        pointer_version: str | None = None,
        failure_code: str | None = None,
    ) -> None: ...

    def drop_unreached(
        self, principal_id: str, project_id: str, publication_ids: Sequence[str]
    ) -> None: ...

    def writer_counts(self, principal_id: str, project_id: str) -> dict[str, object]: ...


type WriterSessions = Callable[[], AbstractContextManager[ContentWriterStore]]


@dataclass(frozen=True, slots=True)
class ContentWriterSettings:
    """The pass budgets (`MY_PA_PDI_CONTENT_WRITER_*`) and the admission limits they fit.

    `max_unit_bytes` and `max_generations` are the admission's
    (`MY_PA_PDI_ADMISSION_MAX_UNIT_BYTES`, `..._CONTENT_GENERATIONS_PER_PASS`): a
    chain is admitted whole or not at all, so the writer keeps one generation's
    object bytes within half the unit budget (the rest is headroom for the
    delta, the envelopes and the corrective generations stacked on a refused
    chain) and never stacks more generations than one pass admits. `max_rows`
    stays below the delta row limit the consumer enforces. Composition refuses
    settings that break these bounds (`ValueError`).
    """

    max_documents: int = 100
    max_bytes: int = 64 * 1024 * 1024
    max_seconds: float = 120.0
    retry_base_seconds: int = 900
    retry_max_seconds: int = 86_400
    lease_seconds: int = 900
    max_rows: int = MAX_ROWS
    #: The one files workspace CONTENT may be written to (`MY_PA_PDI_CONTENT_WRITER_WORKSPACE_ID`).
    workspace_id: str = "mcp"
    max_unit_bytes: int = DEFAULT_MAX_UNIT_BYTES
    max_generations: int = content.ContentLimits().generations_per_pass
    max_delta_rows: int = content.ContentLimits().max_delta_rows
    #: WP-PDI-20: a growing partial (pages still `pending` in a resumable
    #: extraction) replaces the valid object of its own source version only once
    #: this many more units are inspected; its completion always does.
    partial_republish_pages: int = 100
    #: The admission's object bounds (WP-PDI-20e corrective 2): an object past
    #: them is refused here (`contract_content_too_large`), before it is built.
    content_limits: content.ContentLimits = field(default_factory=content.ContentLimits)

    def __post_init__(self) -> None:
        if not 1 <= self.max_rows < self.max_delta_rows:
            raise ValueError("max_rows must stay below the consumer's delta row limit")
        if self.max_bytes * 2 > self.max_unit_bytes:
            raise ValueError("max_bytes must be at most half the admission unit budget")
        if self.max_documents * 2 > self.max_rows:
            raise ValueError("max_documents must leave room for an upsert and a supersede each")
        if self.max_generations < 1:
            raise ValueError("max_generations must be positive")
        if self.partial_republish_pages < 1:
            raise ValueError("partial_republish_pages must be positive")


@dataclass(slots=True)
class WriterReport:
    """One pass: closed counts, and in a dry run the plan (ids and sizes only)."""

    counts: Counter[str] = field(default_factory=Counter)
    plan: list[dict[str, object]] = field(default_factory=list)
    #: Per project: build time and object sizes of this pass (measurements).
    measurements: list[dict[str, object]] = field(default_factory=list)


@dataclass(slots=True)
class _Context:
    principal: str
    project_id: str
    registry: Registry
    registry_bytes: bytes
    root: str
    workspace_id: str
    store: FileWorkspaceStore
    index: IndexDependency
    pointer_entry: FileWorkspaceEntry | None
    pointer_id: str | None
    active: str | None
    now: datetime
    #: Committed generations of ours from the active head to the pointer, oldest first.
    pending: list[GenerationRecord] = field(default_factory=list)
    #: The next generation's predecessor: the pointer's, or after an abandonment
    #: the active head (the last admitted publication).
    base: str | None = None
    #: The abandoned (`refused`) generations from the head to the pointer.
    abandoned: tuple[str, ...] = ()
    #: The admission's recorded terminal refusal of this pointer version, if any.
    refusal: str | None = None
    #: Every generation id the writer ever abandoned: never published again.
    refused: frozenset[str] = frozenset()


def _refusal_of(
    kind: KindState | None, pointer_id: str | None, entry: FileWorkspaceEntry | None
) -> str | None:
    """A terminal refusal the admission recorded against this pointer id and version."""
    if (
        kind is not None
        and entry is not None
        and kind.failure_code in ABANDONABLE_REFUSALS
        and kind.failure_publication_id == pointer_id
        and kind.failure_pointer_version == entry.version
    ):
        return kind.failure_code
    return None


def _abandoned(context: _Context, publications: Sequence[str]) -> _Context:
    """`context` planned over the active head, the chain to the pointer abandoned."""
    return replace(context, pending=[], base=context.active, abandoned=tuple(publications))


def _backoff(base: int, cap: int, failures: int) -> int:
    return int(min(base * 2 ** min(max(failures, 0), 16), cap))


def _inside(path: str, root: str) -> bool:
    path, root = path.strip("/"), root.strip("/")
    return root == "" or path == root or path.startswith(root + "/")


class ProjectDocumentContentWriter:
    """The writer pass, its claim and its status (module docstring)."""

    def __init__(
        self,
        *,
        sessions: WriterSessions,
        stores: Callable[[str], FileWorkspaceStore],
        admission: ProjectDocumentAdmission,
        write_mode: Callable[[str], str | None],
        settings: ContentWriterSettings,
        clock: Callable[[], datetime],
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._stores = stores
        self._admission = admission
        self._write_mode = write_mode
        self._settings = settings
        self._clock = clock
        self._lock = lock
        self._monotonic = monotonic

    # --- the claim ----------------------------------------------------------------

    def set_claim(self, principal_id: str, project_id: str, *, enabled: bool) -> None:
        """Claim (or release) the project's CONTENT head for the native writer."""
        with self._sessions() as session:
            if session.registration(principal_id, project_id) is None:
                raise RegistrationRefusedError("not_found")
            if enabled and not session.owns_project(principal_id, project_id):
                raise RegistrationRefusedError("not_found")
            session.set_claim(principal_id, project_id, enabled, self._clock())

    # --- status -------------------------------------------------------------------

    def status(self, principal_id: str, project_id: str | None = None) -> dict[str, object]:
        """Per claimed project: claim, last outcome, generations, items, sizes. Ids only."""
        projects: list[dict[str, object]] = []
        with self._sessions() as session:
            for state in session.writer_states(principal_id):
                if project_id is not None and state.project_id != project_id:
                    continue
                head = session.head(principal_id, state.project_id, PublicationKind.CONTENT)
                counts = session.writer_counts(principal_id, state.project_id)
                projects.append(
                    {
                        "project_id": state.project_id,
                        "claimed": state.enabled,
                        "attempts": state.attempts,
                        "failures": state.failures,
                        "failure_code": state.failure_code,
                        "next_attempt_at": state.next_attempt_at,
                        "last_outcome": state.last_outcome,
                        "last_publication_id": state.last_publication_id,
                        "last_admitted_publication_id": state.last_admitted_publication_id,
                        "active_content_publication_id": (
                            None if head is None else head.active_publication_id
                        ),
                        **counts,
                        "items_set_aside": _set_aside_counts(counts),
                        **resumable_counts(
                            session.resumable_documents(principal_id, state.project_id)
                        ),
                    }
                )
        return {
            "projects": projects,
            "budgets": {
                "max_documents": self._settings.max_documents,
                "max_bytes": self._settings.max_bytes,
                "max_seconds": self._settings.max_seconds,
            },
        }

    # --- the pass -----------------------------------------------------------------

    def run_exclusive(self, principal_id: str, project_id: str | None = None) -> WriterReport:
        """One pass under the single-flight lock (`ContentWriterLockedError` when held)."""
        if self._lock is None:
            return self.run(principal_id, project_id=project_id)
        with self._lock() as acquired:
            if not acquired:
                raise ContentWriterLockedError
            return self.run(principal_id, project_id=project_id)

    def run(
        self, principal_id: str, *, dry_run: bool = False, project_id: str | None = None
    ) -> WriterReport:
        """One bounded pass over the claimed projects; never raises on one project."""
        report = WriterReport()
        started = self._monotonic()
        with self._sessions() as session:
            claimed = [s for s in session.writer_states(principal_id) if s.enabled]
        if project_id is not None:
            claimed = [s for s in claimed if s.project_id == project_id]
            if not claimed:
                report.counts["project_not_claimed"] += 1
                return report
        epoch = datetime.min.replace(tzinfo=self._clock().tzinfo)
        claimed.sort(key=lambda s: (s.next_attempt_at or epoch, s.project_id))
        budget = _Budget(self._settings, started, self._monotonic)
        for state in claimed:
            if budget.exhausted():
                report.counts["projects_deferred"] += 1
                continue
            now = self._clock()
            if (
                not dry_run
                and project_id is None
                and state.next_attempt_at is not None
                and now < state.next_attempt_at
            ):
                report.counts["retry_wait"] += 1
                continue
            outcome = self._project(principal_id, state, now, budget, report, dry_run=dry_run)
            report.counts[outcome] += 1
        return report

    def _project(
        self,
        principal: str,
        state: WriterState,
        now: datetime,
        budget: _Budget,
        report: WriterReport,
        *,
        dry_run: bool,
    ) -> str:
        project = state.project_id
        if not dry_run:
            with self._sessions() as session:
                lease = session.begin(
                    principal,
                    project,
                    lease_until=now + timedelta(seconds=self._settings.lease_seconds),
                    now=now,
                )
            if lease == "held":
                # Another pass holds a live lease on this project: leave it alone
                # (no write, no counter, and its lease is not released here).
                return "lease_held"
            if lease == "recovered":
                report.counts["lease_recovered"] += 1
        published: str | None = None
        admitted: str | None = None
        try:
            outcome, published, admitted = self._pass(
                principal, project, now, budget, report, dry_run
            )
            failure: str | None = None
        except _RefusedError as refusal:
            outcome, failure = refusal.code, refusal.code
        except Exception:  # one project's failure never stops the pass
            outcome, failure = "internal_error", "internal_error"
        if dry_run:
            return outcome
        retry_at = None
        if failure is not None:
            delay = _backoff(
                self._settings.retry_base_seconds,
                self._settings.retry_max_seconds,
                state.failures,
            )
            retry_at = now + timedelta(seconds=delay)
        with self._sessions() as session:
            session.finish(
                principal,
                project,
                outcome=outcome,
                failure_code=failure,
                next_attempt_at=retry_at,
                now=self._clock(),
                published=published,
                admitted=admitted,
            )
        return outcome

    # --- one project ----------------------------------------------------------------

    def _pass(
        self,
        principal: str,
        project: str,
        now: datetime,
        budget: _Budget,
        report: WriterReport,
        dry_run: bool,
    ) -> tuple[str, str | None, str | None]:
        context = self._context(principal, project, now, dry_run)
        admitted: str | None = None
        corrective = False
        if context.abandoned:
            report.counts["head_abandoned"] += 1  # never re-admitted: planned over the head
        elif context.pointer_id is not None and context.pointer_id != context.active:
            if dry_run and context.refusal is not None:
                report.counts["would_abandon"] += 1
                context = _abandoned(context, [r.publication_id for r in context.pending])
            elif dry_run or context.pointer_entry is None:
                report.counts["would_recover"] += 1
            else:
                outcome = self._admit(context, context.pointer_entry.version, ())
                report.counts[f"recovery_{outcome}"[:64]] += 1
                if outcome == "admitted":
                    admitted = context.pointer_id
                    context = self._context(principal, project, now, dry_run)
                elif outcome in _PROGRESS:
                    # The head moved, but the pointer did too (or only a prefix was
                    # reached): progress, never a failure; the next pass continues.
                    reached = None if outcome == "advanced" else context.pointer_id
                    return f"recovered_{outcome}"[:64], None, reached
                elif outcome == "pointer_moved":
                    raise _RefusedError("pointer_conflict")
                elif outcome == _POLICY_REFUSAL:
                    # Only the writer's own binding policy is corrected by stacking
                    # (invalidation rows on top of the refused chain); any other
                    # refusal would refuse the longer chain too.
                    if len(context.pending) >= self._settings.max_generations:
                        raise _RefusedError("chain_too_long")
                    corrective = True
                elif outcome in ABANDONABLE_REFUSALS:
                    # Only a refusal recorded against this very pointer version
                    # and generation is abandoned (the dry run's check, too).
                    if self._refusal(context) != outcome:
                        raise _RefusedError(outcome)
                    context = self._abandon(context, outcome)
                    report.counts["head_abandoned"] += 1
                else:
                    raise _RefusedError(outcome)
        plan = self._plan(context, budget, report, dry_run, corrective=corrective)
        if plan is None:
            if context.abandoned and not dry_run:
                restored = self._restore_head(context)
                return restored, None, (context.active if restored == "head_restored" else None)
            return ("recovered" if admitted else "idle"), None, admitted
        generation = plan.generation
        if generation.publication_id in context.refused:
            # The same rows over the same predecessor are the refused generation
            # itself (the id covers both): never pointed at or admitted again. The
            # pointer goes back to the admitted head and the project backs off
            # until its inputs change (new staging, bindings or items).
            if dry_run:
                return "would_repeat_refused", None, admitted
            if context.abandoned:
                self._restore_head(context)
            raise _RefusedError("refused_repeat")
        if dry_run:
            report.plan.append(
                {
                    "project_id": project,
                    "publication_id": generation.publication_id,
                    "predecessor": generation.predecessor,
                    "abandoned": list(context.abandoned),
                    "rows": len(generation.ops),
                    "objects": len(generation.objects),
                    "bytes": sum(o.size for o in generation.objects)
                    + len(generation.delta)
                    + len(generation.envelope),
                    "operations": dict(Counter(op.operation for op in generation.ops)),
                }
            )
            return "would_publish", None, admitted
        generation, version = self._commit(context, plan, budget, report)
        outcome = self._admit(context, version, generation.ops, generation.publication_id)
        publication = generation.publication_id
        if outcome == "admitted":
            return "published", publication, publication
        if outcome == "admitted_pointer_advanced":
            return "published_pointer_advanced", publication, publication
        if outcome == "advanced":
            return "published_advanced", publication, None
        raise _RefusedError(outcome if outcome != "failed" else "admission_failed")

    def _context(self, principal: str, project: str, now: datetime, dry_run: bool) -> _Context:
        with self._sessions() as session:
            registration = session.registration(principal, project)
            if registration is None:
                raise _RefusedError("not_registered")
            kind = session.kind_states(principal, project).get(PublicationKind.CONTENT)
            if kind is None or not kind.enabled:
                raise _RefusedError("content_not_enabled")
            if not session.owns_project(principal, project):
                raise _RefusedError("not_found")
            mirrors = session.mirror_roots(principal, project)
            index = session.index_dependency(principal, project)
            head = session.head(principal, project, PublicationKind.CONTENT)
            records = session.generations(principal, project)
        workspace = registration.workspace_id
        if workspace != self._settings.workspace_id:
            raise _RefusedError("workspace_not_approved")
        if self._write_mode(workspace) != _DIRECT:
            raise _RefusedError("workspace_not_writable")
        root = registration.project_root
        for mirror_workspace, mirror_root in mirrors:
            if mirror_workspace == workspace and (
                _inside(f"{root}/CONTENT", mirror_root) or _inside(mirror_root, root)
            ):
                raise _RefusedError("content_root_is_mirror")
        if index is None:
            raise _RefusedError("index_not_admitted")
        try:
            store = self._stores(workspace)
        except LookupError:
            raise _RefusedError("workspace_unavailable") from None
        registry_bytes = _read_file(store, f"{root}/registry.json", MAX_POINTER_BYTES * 16)
        if registry_bytes is None:
            raise _RefusedError("registry_unavailable")
        if contract.sha256_hex(registry_bytes) != registration.registry_sha256:
            raise _RefusedError("registry_changed")
        try:
            registry = contract.registry(registry_bytes)
        except ContractError as error:
            raise _RefusedError(error.code.value) from None
        pointer_entry = _stat(store, f"{root}/{_POINTER}")
        pointer_id: str | None = None
        if pointer_entry is not None:
            data = _read_file(store, f"{root}/{_POINTER}", MAX_POINTER_BYTES, pointer_entry)
            if data is None:
                raise _RefusedError("pointer_changing")
            try:
                pointer_id = contract.pointer(
                    data, PublicationKind.CONTENT, registry
                ).publication_id
            except ContractError as error:
                raise _RefusedError(f"pointer_{error.code.value}"[:64]) from None
        active = None if head is None else head.active_publication_id
        ours = {record.publication_id: record for record in records}
        with self._sessions() as session:
            if (
                active is not None
                and session.producer_of(principal, project, active) != PRODUCER_NAME
            ):
                raise _RefusedError("ownership_conflict")
        # Every generation from the head to the pointer must be one the writer
        # recorded: a pointer it did not write is never written over.
        pending: list[GenerationRecord] = []
        cursor = pointer_id
        while cursor is not None and cursor != active:
            record = ours.get(cursor)
            if record is None:
                raise _RefusedError("ownership_conflict")
            pending.append(record)
            cursor = record.predecessor
        if cursor != active:
            raise _RefusedError("chain_broken")
        pending.reverse()
        refusal = _refusal_of(kind, pointer_id, pointer_entry)
        if not dry_run:
            # A record the head and the pointer no longer reach (staged and never
            # committed, or committed or refused off the current chain) is
            # forgotten, so the one-successor rule never wedges the next
            # generation; its immutable files stay and a retry reuses them.
            reached = {record.publication_id for record in pending}
            unreached = [
                record.publication_id
                for record in records
                if record.state not in ("admitted", _REFUSED)
                and record.publication_id not in reached
            ]
            if unreached:
                with self._sessions() as session:
                    session.drop_unreached(principal, project, unreached)
        context = _Context(
            principal=principal,
            project_id=project,
            registry=registry,
            registry_bytes=registry_bytes,
            root=root,
            workspace_id=workspace,
            store=store,
            index=index,
            pointer_entry=pointer_entry,
            pointer_id=pointer_id,
            active=active,
            now=now,
            pending=pending,
            base=pointer_id,
            refusal=refusal,
            refused=frozenset(r.publication_id for r in records if r.state == _REFUSED),
        )
        if any(record.state == _REFUSED for record in pending):
            # An abandoned chain is never admitted: plan over the last admitted head.
            return _abandoned(context, [record.publication_id for record in pending])
        return context

    def _refusal(self, context: _Context) -> str | None:
        """The admission's terminal refusal of exactly this pointer version, read now."""
        with self._sessions() as session:
            kind = session.kind_states(context.principal, context.project_id).get(
                PublicationKind.CONTENT
            )
        return _refusal_of(kind, context.pointer_id, context.pointer_entry)

    def _abandon(self, context: _Context, code: str) -> _Context:
        """Mark the refused chain `refused` with its code; plan over the active head."""
        abandoned = [record.publication_id for record in context.pending]
        with self._sessions() as session:
            for publication in abandoned:
                session.set_generation_state(
                    context.principal,
                    context.project_id,
                    publication,
                    _REFUSED,
                    self._clock(),
                    failure_code=code,
                )
        return replace(
            _abandoned(context, abandoned), refused=context.refused | frozenset(abandoned)
        )

    def _restore_head(self, context: _Context) -> str:
        """Nothing to publish over an abandoned chain: point back at the active head.

        The pointer is compare-and-swapped (its preimage preserved) to name the
        last admitted publication again, read back, and admitted (`unchanged`,
        which clears the admission's recorded failure). With no admitted head at
        all the refused pointer stays (`abandoned_idle`): it is never admitted.
        """
        active = context.active
        if active is None or context.pointer_entry is None:
            return "abandoned_idle"
        prefix = contract.publication_prefix(PublicationKind.CONTENT, active)
        envelope = _read_file(
            context.store, f"{context.root}/{prefix}/publication.json", MAX_POINTER_BYTES * 16
        )
        if envelope is None:
            raise _RefusedError("head_envelope_unavailable")
        try:
            parsed = contract.envelope(
                envelope,
                PublicationKind.CONTENT,
                context.registry,
                contract.sha256_hex(context.registry_bytes),
                expected_publication_id=active,
            )
        except ContractError as error:
            raise _RefusedError(f"head_{error.code.value}"[:64]) from None
        previous = next((d for d in parsed.dependencies if d.startswith("cnt_")), None)
        pointer = pointer_bytes(
            context.registry,
            active,
            envelope,
            committed=self._clock(),
            source_observed=parsed.source_observed_utc,
            previous=previous,
        )
        observed = context.pointer_entry
        try:
            with self._sessions() as session:
                session.file_workspace.lock_workspace(context.workspace_id)
                entry, preimage = self._swap_pointer(context, pointer)
                if preimage is not None:
                    session.file_workspace.record_version(
                        version_id=preimage,
                        principal_id=context.principal,
                        workspace_id=context.workspace_id,
                        path=observed.path,
                        version=observed.version,
                        size=0 if observed.size is None else observed.size,
                        sha256=observed.sha256,
                        cause=POINTER_CAUSE,
                        captured_at=self._clock(),
                    )
        except FilesRefusal as refusal:
            raise _RefusedError(f"files_{refusal.reason.value}"[:64]) from None
        except FilesDomainError:
            raise _RefusedError("files_unavailable") from None
        back = _read_file(context.store, f"{context.root}/{_POINTER}", MAX_POINTER_BYTES, entry)
        if back != pointer:
            raise _RefusedError("readback_mismatch")
        outcome = self._admit(context, entry.version, (), active)
        if outcome != "admitted":
            raise _RefusedError(outcome if outcome != "failed" else "admission_failed")
        return "head_restored"

    # --- planning and building ------------------------------------------------------

    def _plan(
        self,
        context: _Context,
        budget: _Budget,
        report: WriterReport,
        dry_run: bool,
        *,
        corrective: bool = False,
    ) -> _Planned | None:
        principal, project = context.principal, context.project_id
        limit = self._settings.max_rows
        with self._sessions() as session:
            admitted = session.native_valid(principal, project)
            pending_ops = [op for record in context.pending for op in record.ops]
            known = _known(session, principal, project, admitted, pending_ops)
            valid = fold(admitted, pending_ops, known)
            candidates = [] if corrective else session.candidates(principal, project)
            records = session.items(principal, project, [c.build_key for c in candidates])
            # WP-PDI-21: the source hashes stored objects record for each candidate's
            # exact source version (the admission's own `source_version_conflict` input).
            stored_hashes = session.content_source_hashes(
                principal, project, [_identity(c) for c in candidates]
            )
            facts = session.binding_facts(
                principal, project, sorted({(o.drive_id, o.item_id) for o in valid.values()})
            )
        # Invalidations first (they are what makes a refused chain admissible),
        # within the row cap; the rest wait for the next pass.
        promoted = _upserted(pending_ops)
        ops: list[DeltaOp] = []
        for held in sorted(valid.values(), key=lambda o: o.version_key):
            fact = facts.get((held.drive_id, held.item_id))
            check = strict_binding_violation if held.version_key in promoted else binding_violation
            reason = check(held, fact)
            if reason is None:
                continue
            if len(ops) >= limit:
                report.counts["rows_deferred"] += 1
                continue
            ops.append(held.invalidate(reason))
            report.counts["invalidated_binding"] += 1
        if corrective and not ops:
            # Nothing left to correct here: the refusal came from a binding that
            # changed since; the next pass re-runs the recovery admission.
            raise _RefusedError(_POLICY_REFUSAL)
        has_valid = {(o.drive_id, o.item_id) for o in valid.values()}
        published = self._published_units(principal, project, candidates, valid)
        queue: dict[str, list[Candidate]] = defaultdict(list)
        reuse: list[Candidate] = []
        planned_hashes: dict[ObjectIdentity, str] = {}
        set_aside: list[str] = []
        for candidate in candidates:
            record = records.get(candidate.build_key)
            if _same_version_conflict(candidate, stored_hashes, planned_hashes):
                # Same source version, other bytes: the admission refuses any
                # generation introducing it, so it is set aside, never built.
                self._set_aside(context, candidate, record, SAME_VERSION_REASON, report, dry_run)
                set_aside.append(candidate.build_key)
                continue
            planned_hashes[_identity(candidate)] = candidate.sha256
            if record is not None and record.status == "built" and record.version_key in valid:
                continue
            if (
                record is not None
                and record.status == "built"
                and record.reason == KEPT_REASON
                and (candidate.drive_id, candidate.item_id) in has_valid
            ):
                # Kept out once: the same staged input builds the same object.
                report.counts["item_kept"] += 1
                continue
            if (
                record is not None
                and record.status == "failed"
                and record.next_attempt_at is not None
                and context.now < record.next_attempt_at
            ):
                report.counts["item_retry_wait"] += 1
                continue
            shown = published.get(candidate.build_key)
            if (
                shown is not None
                and pending_pages(candidate.gaps)
                and (candidate.inspected_units or 0) - shown
                < self._settings.partial_republish_pages
            ):
                # A growing partial: republished every K pages, or on completion.
                report.counts["item_republish_throttled"] += 1
                continue
            if record is not None and record.status == "built":
                reuse.append(candidate)  # built earlier, not yet valid: same bytes again
                continue
            queue[candidate.drive_id].append(candidate)
        if not dry_run and not corrective:
            # A set-aside record no candidate is set aside for any more (a new eTag
            # is a new build key; the item left the index) is history: forgotten,
            # so the status counts only what is set aside now.
            with self._sessions() as session:
                session.release_set_aside(
                    principal, project, sorted(SET_ASIDE_REASONS), sorted(set_aside)
                )
        ordered = reuse + _round_robin(queue, has_valid)
        built: list[BuiltObject] = []
        sources: dict[str, Candidate] = {}
        measurements: list[dict[str, object]] = []
        for candidate in ordered:
            if (
                len(ops) + 2 * (len(built) + 1) > limit
                or budget.exhausted_documents(len(built))
                or budget.write_exhausted()
            ):
                report.counts["items_deferred"] += 1
                continue
            started = self._monotonic()
            obj = self._build(context, candidate, report, dry_run)
            if obj is None:
                continue
            if not budget.spend(obj.size):
                report.counts["items_deferred"] += 1
                continue
            built.append(obj)
            sources.setdefault(obj.version_key, candidate)
            elapsed = int((self._monotonic() - started) * 1000)
            measurements.append({"build_ms": elapsed, "bytes": obj.size, "passages": obj.passages})
        if measurements:
            report.measurements.append({"project_id": project, "objects": measurements})
        fresh_keys = {obj.version_key for obj in built}

        def replaced(obj: BuiltObject) -> list[NativeObject]:
            return [
                old
                for old in valid.values()
                if old.version_key not in fresh_keys
                and (old.drive_id, old.item_id, old.source_etag, old.extraction_profile)
                == (obj.drive_id, obj.item_id, obj.source_etag, obj.extraction_profile)
            ]

        compared = sorted({old.version_key for obj in built for old in replaced(obj)} | fresh_keys)
        with self._sessions() as session:
            stored = session.stored_objects(principal, project, sorted(fresh_keys))
            completeness = session.object_completeness(principal, project, compared)
        included: set[str] = set()
        kept: list[Candidate] = []
        fixed = len(ops)  # the binding invalidations: they never wait on an object write
        groups: list[tuple[BuiltObject, tuple[DeltaOp, ...]]] = []
        for obj in built:
            if obj.version_key in valid:
                continue
            olds = replaced(obj)
            # The same source version (bytes included) is superseded only by a
            # strictly more complete build; an unknown completeness never is.
            if any(
                old.source_sha256 == obj.source_sha256
                and (
                    old.version_key not in completeness
                    or not more_complete(
                        # A stored key is the stored object, whatever this build says.
                        completeness.get(obj.version_key, obj.completeness)
                        if obj.version_key in stored
                        else obj.completeness,
                        completeness[old.version_key],
                    )
                )
                for old in olds
            ):
                report.counts["items_kept"] += 1
                kept.append(sources[obj.version_key])
                continue
            # A stored object is upserted with its own stored metadata, never a rebuild's.
            prior = stored.get(obj.version_key)
            rows = [obj.upsert() if prior is None else prior.upsert()]
            rows.extend(old.invalidate("superseded_by_rebuild") for old in olds)
            if len(ops) + len(rows) > limit:
                report.counts["rows_deferred"] += len(rows)
                continue  # built and recorded: the next pass reuses the same bytes
            ops.extend(rows)
            groups.append((obj, tuple(rows)))
            included.add(obj.version_key)
            report.counts["invalidated_superseded"] += len(rows) - 1
        if kept and not dry_run:
            with self._sessions() as session:
                for candidate in kept:
                    session.keep_item(
                        principal, project, candidate.build_key, KEPT_REASON, context.now
                    )
        built = [obj for obj in built if obj.version_key in included]
        if not ops:
            return None
        # An object a pending generation already introduced is listed by its envelope.
        pending_keys = {op.version_key for record in context.pending for op in record.ops}
        new_objects = [
            obj
            for obj in built
            if obj.version_key not in stored and obj.version_key not in pending_keys
        ]
        planned = _Planned(
            generation=self._generation(context, ops, new_objects),
            fixed=tuple(ops[:fixed]),
            groups=tuple(groups),
        )
        return planned

    def _set_aside(
        self,
        context: _Context,
        candidate: Candidate,
        record: ItemRecord | None,
        reason: str,
        report: WriterReport,
        dry_run: bool,
    ) -> None:
        """Keep one candidate out of every generation with a settled reason (WP-PDI-21).

        Recorded `failed` with the reason and no retry time (so no item or writer
        backoff); recorded once, not on every pass. Re-checked each pass: once
        the cause is gone the record is no barrier and the item is built.
        """
        report.counts[f"item_set_aside_{reason}"[:64]] += 1
        if dry_run or (
            record is not None
            and record.status == "failed"
            and record.reason == reason
            and record.next_attempt_at is None
        ):
            return
        with self._sessions() as session:
            session.record_item(
                context.principal,
                context.project_id,
                candidate,
                status="failed",
                reason=reason,
                now=context.now,
                next_attempt_at=None,
            )

    def _published_units(
        self,
        principal: str,
        project: str,
        candidates: Sequence[Candidate],
        valid: Mapping[str, NativeObject],
    ) -> dict[str, int]:
        """`build key -> inspected units` of the valid object of each growing partial's
        own source version (drive, item, eTag, SHA-256, profile), when there is one."""
        growing = [c for c in candidates if pending_pages(c.gaps)]
        if not growing:
            return {}
        held: dict[str, str] = {}
        for candidate in growing:
            for old in valid.values():
                if (
                    old.drive_id,
                    old.item_id,
                    old.source_etag,
                    old.source_sha256,
                    old.extraction_profile,
                ) == (
                    candidate.drive_id,
                    candidate.item_id,
                    candidate.source_etag,
                    candidate.sha256,
                    candidate.profile,
                ):
                    held[candidate.build_key] = old.version_key
                    break
        if not held:
            return {}
        with self._sessions() as session:
            completeness = session.object_completeness(
                principal, project, sorted(set(held.values()))
            )
        return {
            key: completeness[version].inspected_units or 0
            for key, version in held.items()
            if version in completeness
        }

    def _generation(
        self, context: _Context, ops: Sequence[DeltaOp], new_objects: Sequence[BuiltObject]
    ) -> BuiltGeneration:
        """One validated generation over `ops` introducing `new_objects`, within half the unit."""
        try:
            generation = build_generation(
                context.registry,
                context.registry_bytes,
                context.index,
                context.base,
                ops,
                new_objects,
                created=context.now,
                run_reference=None,
            )
        except (ContractError, ValueError) as error:
            code = error.code.value if isinstance(error, ContractError) else "generation_invalid"
            raise _RefusedError(f"generation_{code}"[:64]) from None
        size = (
            sum(o.size for o in generation.objects)
            + len(generation.delta)
            + len(generation.envelope)
            + len(context.registry_bytes)
        )
        if size * 2 > self._settings.max_unit_bytes:
            # Admission reads a chain whole within its unit budget: a generation
            # over half of it could never be admitted with its corrections.
            raise _RefusedError("publication_too_large")
        return generation

    def _refuse_build(
        self,
        context: _Context,
        candidate: Candidate,
        report: WriterReport,
        dry_run: bool,
        code: str,
    ) -> None:
        """A build refused (`item_failed_{code}`), recorded failed with its backoff."""
        report.counts[f"item_failed_{code}"[:64]] += 1
        if dry_run:
            return
        principal, project = context.principal, context.project_id
        with self._sessions() as session:
            failures = session.items(principal, project, [candidate.build_key])
            prior = failures.get(candidate.build_key)
            delay = _backoff(
                self._settings.retry_base_seconds,
                self._settings.retry_max_seconds,
                0 if prior is None else prior.failures,
            )
            session.record_item(
                principal,
                project,
                candidate,
                status="failed",
                reason=code,
                now=context.now,
                next_attempt_at=context.now + timedelta(seconds=delay),
            )

    def _build(
        self, context: _Context, candidate: Candidate, report: WriterReport, dry_run: bool
    ) -> BuiltObject | None:
        principal, project = context.principal, context.project_id
        limits = self._settings.content_limits
        if over_content_limits(candidate, limits):
            # Corrective 2: refused visibly before its text is read or built.
            self._refuse_build(context, candidate, report, dry_run, "contract_content_too_large")
            return None
        with self._sessions() as session:
            passages = session.staged_text(principal, project, candidate)
            values = session.classification_values(principal, project, candidate)
        if passages is None:
            report.counts["item_restaged"] += 1
            return None
        if all(placeholder_page(p.locator, p.extraction_method) is not None for p in passages):
            # Nothing but held pages' placeholders (WP-PDI-20d corrective 3; the
            # store reads none since corrective 4): nothing to publish yet, the
            # job is still being extracted.
            report.counts["item_only_pending_pages"] += 1
            return None
        staged = StagedExtraction(
            extractor_id=candidate.extractor_id,
            profile=candidate.profile,
            engine_version=candidate.engine_version,
            coverage=candidate.coverage,
            inspected_units=candidate.inspected_units,
            total_units=candidate.total_units,
            gaps=candidate.gaps,
            truncated=candidate.truncated,
            passages=passages,
        )
        started = self._monotonic()
        try:
            obj = build_object(context.registry, candidate.source(), staged, values, limits=limits)
            with self._sessions() as session:
                recorded = session.recorded_object(principal, project, obj.version_key)
                stored = session.stored_objects(principal, project, [obj.version_key])
            if recorded is not None and (recorded.verified_utc, recorded.web_url) != (
                obj.verified_utc,
                obj.web_url,
            ):
                obj = build_object(
                    context.registry,
                    candidate.source(),
                    staged,
                    values,
                    recorded_verified_utc=recorded.verified_utc,
                    recorded_web_url=recorded.web_url,
                    reuse_recorded=True,
                    limits=limits,
                )
            if obj.version_key not in stored:
                # Not in the catalog: its write-once folder may still be on disk
                # (an abandoned or interrupted generation, with or without a build
                # record). Adopt that metadata; a row never cites other metadata.
                # A stored key's row cites the catalog (`_plan`).
                path = f"{context.root}/{obj.metadata_path}"
                if _stat(context.store, path) is not None:
                    existing = _read_file(context.store, path, contract.MAX_JSON_BYTES)
                    if existing is None:
                        report.counts["item_existing_unreadable"] += 1
                        return None
                    try:
                        obj = adopt_metadata(context.registry, obj, existing)
                    except ContractError:
                        # Not this object's metadata: never overwritten, never cited.
                        raise _ObjectConflictError from None
        except (UnboundSourceError, ContractError, ValueError) as error:
            code = (
                "object_conflict"
                if isinstance(error, _ObjectConflictError)
                else "unbound"
                if isinstance(error, UnboundSourceError)
                else (
                    f"contract_{error.code.value}"[:64]
                    if isinstance(error, ContractError)
                    else "build_invalid"
                )
            )
            self._refuse_build(context, candidate, report, dry_run, code)
            return None
        elapsed = int((self._monotonic() - started) * 1000)
        report.counts["item_built"] += 1
        if not dry_run:
            with self._sessions() as session:
                session.record_item(
                    principal,
                    project,
                    candidate,
                    status="built",
                    now=context.now,
                    built={
                        "version_key": obj.version_key,
                        "verified_utc": obj.verified_utc,
                        "web_url": obj.web_url,
                        "metadata_sha256": obj.metadata_sha256,
                        "object_bytes": obj.size,
                        "passages": obj.passages,
                        "has_classification": content.CLASSIFICATION in obj.files,
                        "coverage": obj.coverage,
                        "build_ms": elapsed,
                    },
                )
        return obj

    # --- commit -------------------------------------------------------------------

    def _commit(
        self, context: _Context, plan: _Planned, budget: _Budget, report: WriterReport
    ) -> tuple[BuiltGeneration, str]:
        """Write the objects within the time budget, then publish what was written.

        The create-only objects are written first, without the workspace lock
        (nothing names them until an envelope does, and an equal file is
        reused). The first object is always written, so a pass always
        progresses. Before each later one the pass projects what is left to
        spend if it is written (`_Budget.fits`), at the measured cost of one
        file so far (a write with its digest readback): this object's files
        written and read back by the admission, every file already written read
        back by the admission, and the fixed publish tail (`TAIL_FILES`). On a
        NAS a read costs about what a write does, so that is the charge. Once
        the projection passes `max_seconds`, the remaining objects and their
        rows are deferred (`items_deferred`; their items stay recorded `built`,
        so the next pass reuses them first) and the generation is rebuilt over
        the rows whose objects are on disk -- never empty, since the first
        object's rows are always among them. Then the generation is recorded
        and published (`_publish`). A pass therefore ends within `max_seconds`
        plus at most one object's write and read plus the fixed tail, give or
        take the error of the per-file estimate.
        """
        generation = plan.generation
        written: set[str] = set()
        deferred: set[str] = set()
        files = 0
        started = self._monotonic()
        try:
            for obj in generation.objects:
                if written:
                    per_file = (self._monotonic() - started) / max(files, 1)
                    charge = files + 2 * len(obj.files) + TAIL_FILES
                    if not budget.fits(per_file * charge):
                        deferred.add(obj.version_key)
                        continue
                for name, data in sorted(obj.files.items()):
                    _put_immutable(
                        context.store, f"{context.root}/CONTENT/{obj.artifact_name(name)}", data
                    )
                files += len(obj.files)
                written.add(obj.version_key)
        except _RefusedError:
            raise
        except FilesRefusal as refusal:
            raise _RefusedError(f"files_{refusal.reason.value}"[:64]) from None
        except FilesDomainError:
            raise _RefusedError("files_unavailable") from None
        if deferred:
            report.counts["items_deferred"] += len(deferred)
            report.counts["write_budget_exhausted"] += 1
            ops = list(plan.fixed)
            for obj, rows in plan.groups:
                if obj.version_key not in deferred:
                    ops.extend(rows)
            kept = [obj for obj in generation.objects if obj.version_key in written]
            generation = self._generation(context, ops, kept)
        return generation, self._publish(context, generation)

    def _publish(self, context: _Context, generation: BuiltGeneration) -> str:
        """Record, publish the envelope last, CAS the pointer and read it back.

        Every object is already on disk (`_commit`); the delta and the registry
        copy are written without the workspace lock; the lock is held only for
        the envelope and the pointer compare-and-swap. If the session fails
        after the pointer was replaced, its preimage and the generation's state
        are recorded again in a fresh session, so the preserved version is never
        left unrecorded.
        """
        principal, project, store = context.principal, context.project_id, context.store
        if generation.publication_id in context.refused:
            raise _RefusedError("refused_repeat")  # never recorded, pointed at or admitted
        generation = self._reuse_envelope(context, generation)
        size = sum(o.size for o in generation.objects) + len(generation.delta)
        with self._sessions() as session:
            session.record_generation(
                principal,
                project,
                publication_id=generation.publication_id,
                predecessor=generation.predecessor,
                index_publication_id=generation.index_publication_id,
                ops=generation.ops,
                objects_count=len(generation.objects),
                size=size + len(generation.envelope),
                envelope_sha256=contract.sha256_hex(generation.envelope),
                now=context.now,
            )
        pointer = pointer_bytes(
            context.registry,
            generation.publication_id,
            generation.envelope,
            committed=self._clock(),
            source_observed=context.index.source_observed_utc,
            previous=generation.predecessor,
        )
        prefix = f"{context.root}/{generation.prefix}"
        swapped: list[tuple[FileWorkspaceEntry, str | None]] = []
        try:
            _put_immutable(store, f"{prefix}/{contract.CONTENT_DELTA}", generation.delta)
            _put_immutable(store, f"{prefix}/registry.json", context.registry_bytes)
            try:
                with self._sessions() as session:
                    session.file_workspace.lock_workspace(context.workspace_id)
                    _put_immutable(store, f"{prefix}/publication.json", generation.envelope)
                    swapped.append(self._swap_pointer(context, pointer))
                    self._record_commit(session, context, generation, *swapped[0])
            except (_RefusedError, FilesRefusal, FilesDomainError):
                raise
            except Exception:
                if not swapped:
                    raise
                # The pointer was replaced but the session did not commit: record
                # the preserved preimage and the commit once more, without the lock
                # (the pointer is ours now; nothing else is written).
                with self._sessions() as session:
                    self._record_commit(session, context, generation, *swapped[0])
        except _RefusedError:
            raise
        except FilesRefusal as refusal:
            raise _RefusedError(f"files_{refusal.reason.value}"[:64]) from None
        except FilesDomainError:
            raise _RefusedError("files_unavailable") from None
        entry = swapped[0][0]
        back = _read_file(store, f"{context.root}/{_POINTER}", MAX_POINTER_BYTES, entry)
        if back != pointer:
            # The pointer stays as it is: the bytes at that path are not the ones
            # written, so they may be another writer's, and replacing them (even by
            # compare-and-swap against this version) could destroy them. The
            # generation is recorded as what it is -- committed, the pointer
            # swapped -- with the failure; the next pass re-reads the pointer and
            # admits nothing it cannot validate whole.
            with self._sessions() as session:
                session.set_generation_state(
                    principal,
                    project,
                    generation.publication_id,
                    "committed",
                    self._clock(),
                    pointer_version=entry.version,
                    failure_code="readback_mismatch",
                )
            raise _RefusedError("readback_mismatch")
        return entry.version

    def _record_commit(
        self,
        session: ContentWriterStore,
        context: _Context,
        generation: BuiltGeneration,
        entry: FileWorkspaceEntry,
        preimage: str | None,
    ) -> None:
        """The replaced pointer's preimage, the generation committed, its objects published."""
        principal, project = context.principal, context.project_id
        observed = context.pointer_entry
        if preimage is not None and observed is not None:
            session.file_workspace.record_version(
                version_id=preimage,
                principal_id=principal,
                workspace_id=context.workspace_id,
                path=observed.path,
                version=observed.version,
                size=0 if observed.size is None else observed.size,
                sha256=observed.sha256,
                cause=POINTER_CAUSE,
                captured_at=self._clock(),
            )
        session.set_generation_state(
            principal,
            project,
            generation.publication_id,
            "committed",
            self._clock(),
            pointer_version=entry.version,
        )
        session.mark_published(
            principal,
            project,
            [o.version_key for o in generation.objects],
            generation.publication_id,
        )

    def _reuse_envelope(self, context: _Context, generation: BuiltGeneration) -> BuiltGeneration:
        """A retry keeps the envelope already staged for this generation id.

        The id covers the artifacts and dependencies, not `created_utc`, so an
        earlier attempt's envelope that the consumer validates for this id is
        this generation; it is reused byte-identically (envelopes are immutable).
        Anything else at that path is left for `_put_immutable` to refuse.
        """
        path = f"{context.root}/{generation.prefix}/publication.json"
        existing = _read_file(context.store, path, MAX_POINTER_BYTES * 16)
        if existing is None or existing == generation.envelope:
            return generation
        candidate = replace(generation, envelope=existing)
        try:
            validate_generation(context.registry, context.registry_bytes, candidate)
        except ContractError:
            return generation
        return candidate

    def _swap_pointer(
        self, context: _Context, data: bytes
    ) -> tuple[FileWorkspaceEntry, str | None]:
        """Compare-and-swap `CONTENT/manifest.json` against the version step 2 observed.

        The new entry, and the preserved preimage's version id when one was replaced.
        """
        store, path = context.store, f"{context.root}/{_POINTER}"
        observed = context.pointer_entry
        upload_id = issue_identifier(IdKind.FILE_UPLOAD)
        store.begin_upload(upload_id)
        try:
            store.append_upload(upload_id, 0, (data,), limit=len(data))
            length, digest, staged = store.upload_digest(upload_id)
            if (length, digest) != (len(data), contract.sha256_hex(data)):
                raise _RefusedError("staging_digest_mismatch")
            try:
                if observed is None:
                    published = store.publish_upload(
                        upload_id, path, length=length, sha256=digest, staged_version=staged
                    )
                    return published.entry, None
                version_id = issue_identifier(IdKind.FILE_VERSION)
                published = store.publish_upload(
                    upload_id,
                    path,
                    length=length,
                    sha256=digest,
                    expected_version=observed.version,
                    preimage_version_id=version_id,
                    staged_version=staged,
                )
                return published.entry, published.preimage_version_id or version_id
            except FilesRefusal as refusal:
                if refusal.reason in (FilesReason.EXISTS, FilesReason.VERSION_CONFLICT):
                    raise _RefusedError("pointer_conflict") from None
                raise
        finally:
            store.discard_upload(upload_id)

    # --- admission ----------------------------------------------------------------

    def _admit(
        self,
        context: _Context,
        version: str,
        ops: Sequence[DeltaOp],
        publication: str | None = None,
    ) -> str:
        principal, project = context.principal, context.project_id
        try:
            outcome = self._admission.admit_written(
                principal,
                project,
                pointer_version=version,
                policy=lambda store: self._policy(
                    cast(ContentWriterStore, store),
                    context,
                    [op for record in context.pending for op in record.ops] + list(ops),
                ),
            )
        except RegistrationRefusedError as refusal:
            raise _RefusedError(refusal.code) from None
        target = publication or context.pointer_id
        if outcome in ("admitted", "unchanged", "admitted_pointer_advanced") and target:
            # The whole chain is now the head (admission takes it whole or not at all).
            with self._sessions() as session:
                session.set_generation_state(principal, project, target, "admitted", self._clock())
                for record in context.pending:
                    session.set_generation_state(
                        principal, project, record.publication_id, "admitted", self._clock()
                    )
            return (
                "admitted_pointer_advanced"
                if outcome == "admitted_pointer_advanced"
                else "admitted"
            )
        if outcome == "failed":
            with self._sessions() as session:
                kind = session.kind_states(principal, project).get(PublicationKind.CONTENT)
            code = None if kind is None else kind.failure_code
            return code or "admission_failed"
        return outcome

    def _policy(
        self, session: ContentWriterStore, context: _Context, ops: Sequence[DeltaOp]
    ) -> str | None:
        """The promotion recheck, inside the activation transaction (module docstring)."""
        principal, project = context.principal, context.project_id
        state = session.writer_state(principal, project)
        if state is None or not state.enabled:
            return "writer_claim_withdrawn"
        kind = session.kind_states(principal, project).get(PublicationKind.CONTENT)
        if kind is None or not kind.enabled:
            return "content_not_enabled"
        head = session.head(principal, project, PublicationKind.CONTENT)
        active = None if head is None else head.active_publication_id
        if active is not None and session.producer_of(principal, project, active) != PRODUCER_NAME:
            return "ownership_conflict"
        # The state this promotion makes current: the chain's rows replayed over the
        # catalog (idempotent whether or not activation has applied them yet).
        # `ops` are exactly the rows of the generations this activation applies:
        # admission takes the chain whole or refuses it (`chain_too_large`).
        admitted = session.native_valid(principal, project)
        valid = fold(admitted, ops, _known(session, principal, project, admitted, ops))
        facts = session.binding_facts(
            principal, project, sorted({(o.drive_id, o.item_id) for o in valid.values()}), lock=True
        )
        promoted = _upserted(ops)
        for obj in valid.values():
            fact = facts.get((obj.drive_id, obj.item_id))
            # Every object the chain makes valid needs a verified binding at its own
            # eTag over the same bytes, current or not; an object already valid
            # before only while its version is still current.
            check = strict_binding_violation if obj.version_key in promoted else binding_violation
            if check(obj, fact) is not None:
                return _POLICY_REFUSAL
        return None


def _set_aside_counts(counts: Mapping[str, object]) -> dict[str, int]:
    """`reason -> items` set aside (WP-PDI-21), from the writer's item counts."""
    found: dict[str, int] = {}
    items = counts.get("items")
    if isinstance(items, Mapping):
        for key, value in items.items():
            status, _, reason = str(key).partition(":")
            if status == "failed" and reason in SET_ASIDE_REASONS and isinstance(value, int):
                found[reason] = found.get(reason, 0) + value
    return found


def _identity(candidate: Candidate) -> ObjectIdentity:
    """The exact source version the admission keys stored source hashes by."""
    return ObjectIdentity(candidate.drive_id, candidate.item_id, candidate.source_etag)


def _same_version_conflict(
    candidate: Candidate,
    stored: Mapping[ObjectIdentity, set[str]],
    planned: Mapping[ObjectIdentity, str],
) -> bool:
    """Whether the admission would refuse this candidate's object `source_version_conflict`.

    The admission's own rule (`ProjectDocumentAdmission`, CONTENT objects): an
    exact source version (drive, item, eTag) whose stored objects, or an earlier
    object of the same generation, record other source bytes is refused.
    """
    identity = _identity(candidate)
    hashes = set(stored.get(identity, set()))
    if identity in planned:
        hashes.add(planned[identity])
    return bool(hashes - {candidate.sha256})


def _upserted(ops: Sequence[DeltaOp]) -> set[str]:
    """The objects these rows upsert (whatever later rows do to them)."""
    return {op.version_key for op in ops if op.operation == "upsert"}


def _known(
    session: ContentWriterStore,
    principal: str,
    project: str,
    admitted: Mapping[str, NativeObject],
    ops: Sequence[DeltaOp],
) -> dict[str, NativeObject]:
    """Every object the rows name: stored in the catalog, or built by this writer.

    A committed generation the head has not reached introduced objects the
    catalog does not hold yet; their identity is the row plus the build record.
    """
    keys = sorted({op.version_key for op in ops} - set(admitted))
    known = dict(admitted)
    known.update(session.stored_objects(principal, project, keys))
    sources = session.built_sources(principal, project, [k for k in keys if k not in known])
    for op in ops:
        source = sources.get(op.version_key)
        if op.version_key in known or source is None:
            continue
        known[op.version_key] = NativeObject(
            version_key=op.version_key,
            library=op.library,
            drive_id=op.drive_id,
            item_id=op.item_id,
            source_etag=op.source_etag,
            source_sha256=source[0],
            extraction_profile=source[1],
            metadata_path=op.metadata_path,
            metadata_sha256=op.metadata_sha256,
        )
    return known


@dataclass(frozen=True, slots=True)
class _Planned:
    """A planned generation and how its rows map to the objects it introduces."""

    generation: BuiltGeneration
    #: The rows that name no object written by this pass (binding invalidations).
    fixed: tuple[DeltaOp, ...]
    #: Per built object, its upsert and the `superseded_by_rebuild` rows it brings.
    groups: tuple[tuple[BuiltObject, tuple[DeltaOp, ...]], ...]


class _Budget:
    """The pass's document, byte and time budgets."""

    def __init__(
        self, settings: ContentWriterSettings, started: float, monotonic: Callable[[], float]
    ) -> None:
        self._settings = settings
        self._started = started
        self._monotonic = monotonic
        self._bytes = 0

    def exhausted(self) -> bool:
        return self._monotonic() - self._started >= self._settings.max_seconds

    def write_exhausted(self) -> bool:
        """Past the planning deadline: the rest of the budget is for writing and publishing."""
        elapsed = self._monotonic() - self._started
        return elapsed >= self._settings.max_seconds * WRITE_SHARE

    def fits(self, cost: float) -> bool:
        """Whether `cost` more seconds still end the pass within `max_seconds`."""
        return self._monotonic() - self._started + cost <= self._settings.max_seconds

    def exhausted_documents(self, built: int) -> bool:
        return built >= self._settings.max_documents

    def spend(self, size: int) -> bool:
        if self._bytes + size > self._settings.max_bytes and self._bytes > 0:
            return False
        self._bytes += size
        return True


def _round_robin(
    queue: Mapping[str, Sequence[Candidate]],
    has_valid: set[tuple[str, str]],
) -> list[Candidate]:
    """New items (no valid object yet) before rebuilds, alternating drives within each."""

    def fresh(candidate: Candidate) -> bool:
        return (candidate.drive_id, candidate.item_id) not in has_valid

    def interleave(groups: list[list[Candidate]]) -> Iterator[Candidate]:
        depth = max((len(group) for group in groups), default=0)
        for index in range(depth):
            for group in groups:
                if index < len(group):
                    yield group[index]

    drives = sorted(queue)
    first = [[c for c in queue[d] if fresh(c)] for d in drives]
    later = [[c for c in queue[d] if not fresh(c)] for d in drives]
    return [*interleave(first), *interleave(later)]


def _stat(store: FileWorkspaceStore, path: str) -> FileWorkspaceEntry | None:
    try:
        return store.stat(path)
    except FilesRefusal as refusal:
        if refusal.reason is FilesReason.NOT_FOUND:
            return None
        raise _RefusedError(f"files_{refusal.reason.value}"[:64]) from None
    except FilesDomainError:
        raise _RefusedError("files_unavailable") from None


def _read_file(
    store: FileWorkspaceStore, path: str, limit: int, entry: FileWorkspaceEntry | None = None
) -> bytes | None:
    """One whole file bound to its version, or `None` when absent, too large or changing."""
    observed = entry if entry is not None else _stat(store, path)
    if observed is None or observed.size is None or observed.size > limit:
        return None
    reader = None
    try:
        reader = store.open_download(path, expected_version=observed.version)
        data = b"".join(reader.read_range(0, observed.size))
    except (FilesRefusal, FilesDomainError):
        return None
    finally:
        if reader is not None:
            reader.close()
    return data if len(data) == observed.size else None


def _put_immutable(store: FileWorkspaceStore, path: str, data: bytes) -> None:
    """Create one immutable file, or reuse an equal one; read its digest back."""
    digest = contract.sha256_hex(data)
    try:
        existing = store.stat(path, include_sha256=True)
    except FilesRefusal as refusal:
        if refusal.reason is not FilesReason.NOT_FOUND:
            raise
        existing = None
    if existing is not None:
        if (existing.size, existing.sha256) != (len(data), digest):
            raise _RefusedError("object_conflict")
        return
    folder = path.rsplit("/", 1)[0]
    try:
        store.mkdir(folder, parents=True)
    except FilesRefusal as refusal:
        if refusal.reason is not FilesReason.EXISTS:
            raise
    upload_id = issue_identifier(IdKind.FILE_UPLOAD)
    store.begin_upload(upload_id)
    try:
        store.append_upload(upload_id, 0, (data,), limit=len(data))
        length, staged_digest, staged = store.upload_digest(upload_id)
        if (length, staged_digest) != (len(data), digest):
            raise _RefusedError("staging_digest_mismatch")
        try:
            store.publish_upload(
                upload_id, path, length=length, sha256=digest, staged_version=staged
            )
        except FilesRefusal as refusal:
            if refusal.reason is not FilesReason.EXISTS:
                raise
            # Created meanwhile (objects are written without the lock): equal
            # bytes are the same object, anything else is never overwritten.
            raced = store.stat(path, include_sha256=True)
            if (raced.size, raced.sha256) != (len(data), digest):
                raise _RefusedError("object_conflict") from None
    finally:
        store.discard_upload(upload_id)
    back = store.stat(path, include_sha256=True)
    if (back.size, back.sha256) != (len(data), digest):
        raise _RefusedError("readback_mismatch")

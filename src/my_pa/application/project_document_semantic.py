"""WP-PDI-4: the PDI passage semantic index pass (PDI-PLAT-09).

One bounded pass per interval on the cycles plane, under its own lock and switch
(`MY_PA_PDI_SEMANTIC_ENABLED`, default off). It reuses the WP-LMR-1
machinery end to end: the shared vector index (`embedding_chunks`), its source
registry (the `project_document_passage` reader reads current eligible passages
through the PDI store's own query-time guard), the domain chunker
(`split_passage` slices), the model port and configuration
(`MY_PA_LOCAL_MODEL_*`), and `IndexSweep` itself, composed for this one kind:

* only projects an operator enabled (`enable`), whose CONTENT kind is enabled,
  are read; disabling a project makes its passages vanish and its rows go at
  the next pass;
* only changed eligible passages are embedded: a passage is indexed once per
  (source id, passage index version, model); a new eTag, profile or variant is a
  new source id, and its chunk vectors are copied from an identical stored text
  of the same Principal and model rather than re-embedded (`chunks_reused`);
* the budget bounds passages, characters sent to the model and wall clock;
* the model asleep ends the pass at once (`model_unavailable`); every row
  already built is kept, nothing is retried but the still-pending passages, and
  lexical search is unaffected. There is no other model and no cloud fallback.

After the sweep, each enabled project's live coverage (eligible and indexed
passages, `semantic_coverage`) and the pass outcome, model and runtime version
are recorded in `project_document_semantic_states` for the status reads.

A dry run reads the same plan (pending passages, chunks and characters within
the budget) and writes nothing and calls no model.

Counts are closed names and integers; no text or identifier is logged.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Protocol

from my_pa.application.embedding_sweep import IndexBudget, IndexSweep, round_robin
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelError,
    LocalModelPort,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.semantic import (
    MODEL_UNAVAILABLE,
    SemanticCoverage,
    SemanticReadiness,
    SemanticState,
    semantic_readiness,
)
from my_pa.domain.search.semantic_sources import (
    CHUNKING_VERSION,
    PASSAGE_INDEX_VERSION,
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)

__all__ = [
    "KIND",
    "OUTCOMES",
    "ProjectDocumentSemanticIndex",
    "ProjectSemanticStatus",
    "SemanticIndexLockedError",
    "SemanticIndexSettings",
    "SemanticPassFailedError",
    "SemanticPassReport",
    "failure_cause",
    "outcome_of",
]

KIND: Final = SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE
#: The closed pass outcomes recorded per project.
OUTCOMES: Final = ("indexed", "idle", "budget_exhausted", MODEL_UNAVAILABLE, "sources_failed")


class SemanticIndexLockedError(Exception):
    """Another pass holds the semantic index step's single-flight lock."""


#: SQLSTATE -> closed cause of a failed pass (WP-PDI-13).
_SQLSTATE_CAUSES: Final = {
    "57014": "db_statement_timeout",
    "55P03": "db_lock_timeout",
    "40P01": "db_deadlock",
    "40001": "db_serialization_failure",
    "25P03": "db_idle_transaction_timeout",
    "53300": "db_too_many_connections",
}
_CODE: Final = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


def failure_cause(error: BaseException) -> str:
    """A closed, sanitized cause of one pass failure: never a message or a value.

    Duck-typed like `contracts.ports.is_transaction_conflict`, so this layer
    imports no driver: the first SQLSTATE on the error's `orig` or its
    cause/context chain names a database cause (`db_statement_timeout`, ...;
    class 08 is `db_connection_lost`, any other `db_<sqlstate>`); a local model
    error is `model_<its closed code>`; a `TimeoutError` is `timeout`; anything
    else is `internal`. Cycle-safe.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    model: str | None = None
    timed_out = False
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        for candidate in (getattr(current, "orig", None), current):
            state = getattr(candidate, "sqlstate", None)
            if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state):
                if state in _SQLSTATE_CAUSES:
                    return _SQLSTATE_CAUSES[state]
                return "db_connection_lost" if state.startswith("08") else f"db_{state.lower()}"
        if model is None and isinstance(current, LocalModelError):
            code = str(current)
            model = f"model_{code}" if _CODE.match(code) else "model_error"
        timed_out = timed_out or isinstance(current, TimeoutError)
        pending.extend(
            linked for linked in (current.__cause__, current.__context__) if linked is not None
        )
    if model is not None:
        return model[:48]
    return "timeout" if timed_out else "internal"


class SemanticPassFailedError(Exception):
    """A pass that failed unexpectedly: its stage, error class and closed cause only.

    The message is `<stage>:<error class>:<cause>`; the original error (whose
    message may quote a value) stays the `__cause__` and is never logged.
    """

    def __init__(self, stage: str, error: BaseException) -> None:
        self.stage = stage
        self.error = type(error).__name__[:64]
        self.cause = failure_cause(error)
        #: Whether the failed pass reached the state rows (`_record_failure`).
        self.recorded = False
        super().__init__(f"{self.stage}:{self.error}:{self.cause}")

    @property
    def outcome(self) -> str:
        """The recorded `last_outcome` (`run_failed_<cause>`, a closed code)."""
        return f"run_failed_{self.cause}"[:64]


@dataclass(frozen=True, slots=True)
class SemanticIndexSettings:
    """`MY_PA_PDI_SEMANTIC_*` (bootstrap settings)."""

    enabled: bool = False
    seconds: int = 900
    max_passages: int = 2000
    max_chars: int = 2_000_000
    max_seconds: int = 120

    def __post_init__(self) -> None:
        if min(self.seconds, self.max_passages, self.max_chars, self.max_seconds) < 1:
            raise ValueError("semantic index bounds are positive")

    def budget(self) -> IndexBudget:
        return IndexBudget(
            max_items=self.max_passages,
            max_seconds=float(self.max_seconds),
            max_chars=self.max_chars,
        )


class _ChunkSource(Protocol):
    """The slice of `SqlChunkRepository` the dry run reads."""

    def current_sources(
        self, principal_id: str, kind: SemanticSourceKind
    ) -> list[tuple[str, str]]: ...

    def indexed_versions(
        self, principal_id: str, kind: SemanticSourceKind, model: str
    ) -> dict[str, set[tuple[str, str]]]: ...

    def load_sources(
        self, principal_id: str, kind: SemanticSourceKind, source_ids: Sequence[str]
    ) -> list[SourceDocument]: ...


class SemanticStateStore(Protocol):
    """`infrastructure.persistence.project_document_semantic.SqlProjectDocumentSemanticStore`."""

    def owns_project(self, principal_id: str, project_id: str) -> bool: ...

    def registration(self, principal_id: str, project_id: str) -> object | None: ...

    def enabled_projects(self, principal_id: str) -> list[str]: ...

    def known_projects(self, principal_id: str) -> list[str]: ...

    def set_semantic_enabled(
        self, principal_id: str, project_id: str, enabled: bool, now: datetime
    ) -> None: ...

    def semantic_state(self, principal_id: str, project_id: str) -> SemanticState | None: ...

    def purge_semantic(self, principal_id: str, project_id: str) -> tuple[int, int]: ...

    def semantic_coverage(
        self, principal_id: str, project_id: str, *, model: str
    ) -> SemanticCoverage: ...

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
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class SemanticPassReport:
    """One pass: the sweep's closed counts, its outcome and the projects it covered."""

    outcome: str
    model: str
    index_version: str
    counts: Mapping[str, int]
    projects: int
    dry_run: bool = False
    #: Each enabled project's own recorded outcome (`project_outcome`).
    outcomes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProjectSemanticStatus:
    """One project's semantic index status (operator CLI and diagnostics)."""

    project_id: str
    readiness: SemanticReadiness
    coverage: SemanticCoverage
    state: SemanticState | None


class _RecordingModel:
    """The model port, remembering the runtime version of the last embed answer."""

    def __init__(self, model: LocalModelPort) -> None:
        self._model = model
        self.runtime_version: str | None = None

    def available(self, *, fresh: bool = False) -> bool:
        return self._model.available(fresh=fresh)

    def embed(self, request: EmbedRequest) -> EmbedResult:
        result = self._model.embed(request)
        self.runtime_version = result.runtime_version or result.model or None
        return result

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise NotImplementedError


def outcome_of(counts: Mapping[str, int]) -> tuple[str, bool]:
    """A pass's closed outcome and whether it counts as a failure, from its counts."""
    if counts.get("skipped_unavailable") or counts.get(MODEL_UNAVAILABLE):
        return MODEL_UNAVAILABLE, True
    if counts.get("sources_failed"):
        return "sources_failed", True
    if counts.get("budget_exhausted"):
        return "budget_exhausted", False
    if counts.get("sources_indexed") or counts.get("sources_removed"):
        return "indexed", False
    return "idle", False


def passage_project(source_id: str) -> str:
    """The project of one passage source id (`<project>:<version key>:<ordinal>`)."""
    return source_id.split(":", 1)[0]


def project_outcome(own: Mapping[str, int], counts: Mapping[str, int]) -> tuple[str, bool]:
    """One project's own outcome of a pass, from its own source counts.

    A failed source of its own is `sources_failed`. Pending sources of its own
    left unhandled are `model_unavailable` when the model went away, otherwise
    `budget_exhausted` (the pass's budget went to other projects or ran out).
    Otherwise `indexed` when anything of its own was indexed or removed, else
    `idle`.
    """
    if own.get("sources_failed"):
        return "sources_failed", True
    handled = sum(own.get(name, 0) for name in ("sources_indexed", "sources_empty"))
    if handled < own.get("sources_pending", 0):
        if counts.get("skipped_unavailable") or counts.get(MODEL_UNAVAILABLE):
            return MODEL_UNAVAILABLE, True
        return "budget_exhausted", False
    if own.get("sources_indexed") or own.get("sources_removed"):
        return "indexed", False
    return "idle", False


class ProjectDocumentSemanticIndex:
    """The PDI passage semantic index: bounded passes, status and enablement."""

    def __init__(
        self,
        *,
        chunk_session: Callable[[], AbstractContextManager[_ChunkSource]],
        state_session: Callable[[], AbstractContextManager[SemanticStateStore]],
        model: LocalModelPort | None,
        model_name: str,
        settings: SemanticIndexSettings,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] | None = None,
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        self._lock = lock
        self._chunks = chunk_session
        self._states = state_session
        self._model_name = model_name
        self._settings = settings
        self._clock = clock
        self._recording = None if model is None else _RecordingModel(model)
        self._sweep: IndexSweep | None = None
        if self._recording is not None:
            # Composed once, so its in-process skip of failing sources persists
            # across passes (the WP-LMR-1 retry convention: after a restart).
            self._sweep = IndexSweep(
                session=chunk_session,  # type: ignore[arg-type]
                model=self._recording,
                model_name=model_name,
                budget=settings.budget(),
                clock=clock,
                kinds=(KIND,),
                reuse_identical=True,
                group_of=passage_project,
                monotonic=monotonic or time.monotonic,
            )

    @property
    def model_name(self) -> str:
        return self._model_name

    # --- enablement -------------------------------------------------------------

    def set_enabled(self, principal_id: str, project_id: str, *, enabled: bool) -> bool:
        """Enable or disable one owned, registered project; `False` when not found."""
        with self._states() as store:
            if not store.owns_project(principal_id, project_id):
                return False
            if store.registration(principal_id, project_id) is None:
                return False
            store.set_semantic_enabled(principal_id, project_id, enabled, self._clock())
        return True

    def purge(self, principal_id: str, project_id: str) -> tuple[int, int] | str:
        """Delete a disabled project's chunk rows and state row, under the pass lock.

        Returns `(chunk rows, state rows)` deleted, or a closed refusal:
        `not_found` (no state row) or `still_enabled`; `SemanticIndexLockedError`
        while a pass holds the lock.
        """
        if self._lock is None:
            return self._purge(principal_id, project_id)
        with self._lock() as acquired:
            if not acquired:
                raise SemanticIndexLockedError
            return self._purge(principal_id, project_id)

    def _purge(self, principal_id: str, project_id: str) -> tuple[int, int] | str:
        with self._states() as store:
            state = store.semantic_state(principal_id, project_id)
            if state is None:
                return "not_found"
            if state.enabled:
                return "still_enabled"
            return store.purge_semantic(principal_id, project_id)

    # --- the pass ---------------------------------------------------------------

    def run_exclusive(self, principal_id: str) -> SemanticPassReport:
        """One pass under the step's single-flight lock (`SemanticIndexLockedError`)."""
        if self._lock is None:
            return self.run(principal_id)
        with self._lock() as acquired:
            if not acquired:
                raise SemanticIndexLockedError
            return self.run(principal_id)

    def run(self, principal_id: str, *, dry_run: bool = False) -> SemanticPassReport:
        """One bounded pass (the caller holds the step lock), or its dry-run plan.

        WP-PDI-13: an unexpected error in the sweep or in recording the outcome
        is recorded on every enabled project as the failed pass
        `run_failed_<cause>` (`failure_cause`, the coverage counts kept as they
        were), then raised as `SemanticPassFailedError` naming the stage, the
        error class and the cause, never its message.
        """
        if dry_run:
            return self._plan(principal_id)
        with self._states() as store:
            projects = store.enabled_projects(principal_id)
        if self._sweep is None or self._recording is None:
            raise RuntimeError("no local model is composed")
        stage = "sweep"
        try:
            report = self._sweep.sweep(principal_id)
            outcome, _ = outcome_of(report.counts)
            now = self._clock()
            outcomes: dict[str, str] = {}
            stage = "record"
            with self._states() as store:
                for project_id in projects:
                    own, failed = project_outcome(report.groups.get(project_id, {}), report.counts)
                    outcomes[project_id] = own
                    coverage = store.semantic_coverage(
                        principal_id, project_id, model=self._model_name
                    )
                    store.record_pass(
                        principal_id,
                        project_id,
                        outcome=own,
                        failed=failed,
                        model=self._model_name,
                        runtime_version=self._recording.runtime_version,
                        coverage=coverage,
                        now=now,
                    )
        except Exception as error:
            failure = SemanticPassFailedError(stage, error)
            self._record_failure(principal_id, projects, failure)
            raise failure from error
        return SemanticPassReport(
            outcome=outcome,
            model=self._model_name,
            index_version=PASSAGE_INDEX_VERSION,
            counts=report.counts,
            projects=len(projects),
            outcomes=outcomes,
        )

    def _record_failure(
        self, principal_id: str, projects: Sequence[str], failure: SemanticPassFailedError
    ) -> None:
        """The failed pass on each enabled project, in a fresh transaction (best effort).

        Only the failure is written: the coverage counts and the model, runtime
        and index version that measured them stay as the last pass recorded
        them (the store's `coverage=None` contract). When even this
        write fails (the database itself is the cause), the error still reaches
        the step's log line; nothing here raises.
        """
        try:
            with self._states() as store:
                for project_id in projects:
                    store.record_pass(
                        principal_id,
                        project_id,
                        outcome=failure.outcome,
                        failed=True,
                        model=self._model_name,
                        runtime_version=None
                        if self._recording is None
                        else self._recording.runtime_version,
                        coverage=None,
                        now=self._clock(),
                    )
        except Exception:  # the original failure is what gets reported
            failure.recorded = False
        else:
            failure.recorded = True

    def _plan(self, principal_id: str) -> SemanticPassReport:
        """What the next pass would embed, within the budget; writes and embeds nothing."""
        counts: Counter[str] = Counter()
        with self._states() as store:
            projects = store.enabled_projects(principal_id)
        with self._chunks() as repository:
            current = repository.current_sources(principal_id, KIND)
            indexed = repository.indexed_versions(principal_id, KIND, self._model_name)
            live = {source_id for source_id, _ in current}
            pending = [
                source_id
                for source_id, _ in round_robin(
                    [
                        (source_id, version)
                        for source_id, version in current
                        if (version, CHUNKING_VERSION) not in indexed.get(source_id, set())
                    ],
                    passage_project,
                )
            ]
            counts["sources_current"] = len(current)
            counts["sources_pending"] = len(pending)
            counts["sources_vanished"] = len(set(indexed) - live)
            budget = self._settings
            planned = pending[: budget.max_passages]
            chars = 0
            for document in repository.load_sources(principal_id, KIND, planned):
                pieces = document_chunks(document)
                size = sum(len(piece.text) for piece in pieces)
                if chars + size > budget.max_chars and counts["sources_planned"]:
                    counts["budget_exhausted"] = 1
                    break
                chars += size
                counts["sources_planned"] += 1
                counts["chunks_planned"] += len(pieces)
            counts["chars_planned"] = chars
            if len(pending) > budget.max_passages:
                counts["budget_exhausted"] = 1
        return SemanticPassReport(
            outcome="dry_run",
            model=self._model_name,
            index_version=PASSAGE_INDEX_VERSION,
            counts={name: value for name, value in sorted(counts.items()) if value},
            projects=len(projects),
            dry_run=True,
        )

    # --- status -----------------------------------------------------------------

    def status(
        self, principal_id: str, project_id: str | None = None
    ) -> list[ProjectSemanticStatus]:
        """Each known project's (or one project's) live readiness and stored state."""
        found: list[ProjectSemanticStatus] = []
        with self._states() as store:
            projects = [project_id] if project_id else store.known_projects(principal_id)
            for project in projects:
                state = store.semantic_state(principal_id, project)
                coverage = store.semantic_coverage(principal_id, project, model=self._model_name)
                found.append(
                    ProjectSemanticStatus(
                        project_id=project,
                        readiness=semantic_readiness(
                            switch_on=self._settings.enabled,
                            project_enabled=state is not None and state.enabled,
                            eligible=coverage.eligible,
                            indexed=coverage.indexed,
                            last_outcome=None if state is None else state.last_outcome,
                        ),
                        coverage=coverage,
                        state=state,
                    )
                )
        return found

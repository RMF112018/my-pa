"""WP-PDI-11: native classification of staged project documents (PDI-PLAT-22).

The input is WP-PDI-10's extraction jobs and their privately staged passages,
keyed by the exact scoped version (Principal, project, SHA-256 of the stable
bytes, extractor id and profile version). This service builds a native,
version-bound classification of each (`domain.project_documents.classification`)
and stores it apart from the legacy ENRICHMENT rows, which it never reads as its
own and never writes. It reads no file and writes no workspace.

**Jobs** are keyed by the extraction job's key plus the classifier id and
version. Unchanged bytes under an unchanged profile and classifier version are
classified once; a classifier version bump re-queues every job under the new
version, an extractor profile bump only that extractor's (its extraction jobs
are new), and a prompt-version or model change re-runs only the model stage
(`classification.model_due`). A job is built from its extraction job's current
input (`input_marker`): when PDI-10 re-stages the bytes, or a deferred
extraction stages them at last, the classification is reset and re-built, and
no read serves it in between.

**One pass** (`run`), under the step's lock, in order and each step restart-safe:

1. *Recover leases.* A `queued` job whose lease ran out returns to the status it
   was claimed from; a `classifying` one (a crash mid-document) counts a
   failure, `failed` (`retries_exhausted`) after `MAX_FAILURES`. A crashed
   model-only run (claimed from `classified`) is the model stage's failure
   instead: the job stays `classified` with its deterministic values, and the
   model stage retries with backoff (`exhausted` after `MAX_MODEL_FAILURES`).
2. *Enqueue* a job for every settled extraction job (`SETTLED_EXTRACTION`:
   staged, partial, unsupported, failed, deferred) with a current stable
   observation; *reset* a job whose input changed.
3. *Schedule* the due jobs (`classification.schedule`): verified current
   bindings first, then other observations; new or changed before backfill;
   fresh work before retries; round-robin across libraries.
4. *Classify,* within the budgets (documents, model documents, wall clock):
   the deterministic stage (path and lexical rules over at most
   `max_scan_chars` of staged text) and, when the model stage is switched on and
   the document has content, one bounded local-model judgement
   (`classification_model`): selected passages only, a versioned prompt, a
   strict parse, no value without a shown passage it cites. A model call starts
   only while `model_reserve_seconds` (two call timeouts and a probe) of the
   pass remain.
5. *Release* the claims the pass did not start.

**The model unavailable.** The deterministic results are kept and the document's
model stage is queued for retry with backoff (`retry`); an outage (the runtime
does not answer, and a fresh probe agrees) is not a failure and ends the model
stage for the rest of the pass. A failed call while the runtime answers, or an
answer that does not parse, or any fault raised inside the model stage, is a
counted model failure (the deterministic result is always kept), and the model stage
gives up (`exhausted`, `bad_output`) after `MAX_MODEL_FAILURES` until the prompt
version or model changes. There is no cloud fallback: the only model this
service can reach is the local-model port it is given.

`run(dry_run=True)` reads the queue and reports what would be enqueued and
classified, with the budgets; it writes nothing and calls no model.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.contracts.local_model import (
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelError,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.classification import (
    CLASSIFIER_ID,
    CLASSIFIER_VERSION,
    MAX_FAILURES,
    MAX_MODEL_FAILURES,
    SETTLED_EXTRACTION,
    Candidate,
    ClassificationKey,
    ClassifiedValue,
    ContentBasis,
    DocumentInput,
    JobRow,
    JobState,
    KnownParty,
    Method,
    ModelResult,
    ModelState,
    Passage,
    ShownRecord,
    StageResult,
    backoff,
    basis_of,
    classify,
    input_marker,
    model_due,
    schedule,
    signal_passages,
    status_of,
)
from my_pa.domain.project_documents.classification_model import (
    MODEL_TASK,
    OUTPUT_SCHEMA,
    PROMPT_VERSION,
    ModelLimits,
    ModelOutputError,
    csi_reference,
    parse_output,
    select_passages,
    system_prompt,
    user_prompt,
)
from my_pa.domain.project_documents.csi_catalog import CsiCatalog
from my_pa.domain.project_documents.extraction import JobKey, ObservedFile, select_extractor
from my_pa.domain.project_documents.extraction import JobRow as ExtractionJob

__all__ = [
    "ClassificationLockedError",
    "ClassificationReport",
    "ClassificationSettings",
    "ClassificationStore",
    "ProjectDocumentClassification",
]

#: The local-model availability probe's own bound (it never waits longer).
MODEL_PROBE_SECONDS: Final = 3.0
#: How long a claimed job is leased beyond the pass budget.
LEASE_MARGIN: Final = timedelta(minutes=30)


class ClassificationLockedError(Exception):
    """Another pass holds the classification lock."""


@dataclass(frozen=True, slots=True)
class ClassificationSettings:
    """The pass budgets and the model stage (`MY_PA_PDI_CLASSIFICATION_*`)."""

    max_documents: int = 200
    max_seconds: float = 240.0
    max_scan_chars: int = 200_000
    max_enqueue: int = 20_000
    model_enabled: bool = False
    model_max_documents: int = 10
    #: The local-model call timeout. A model call starts only while
    #: `model_reserve_seconds` of the pass remain, so the pass never overruns.
    model_call_seconds: float = 60.0
    model_limits: ModelLimits = field(default_factory=ModelLimits)
    #: The configured judge model's name (recorded on every model value).
    judge_model: str = ""
    #: WP-PDI-25: the extraction step's routing (`MY_PA_PDI_EXTRACTION_EXTENDED_FORMATS_ENABLED`),
    #: so a file keys to the extraction job its bytes were read under.
    extended_formats: bool = False

    @property
    def model_reserve_seconds(self) -> float:
        """The worst case of one judgement: the runtime may retry a non-JSON answer
        once (two calls) and a failed call is followed by an availability probe."""
        return 2 * self.model_call_seconds + MODEL_PROBE_SECONDS


class ClassificationStore(Protocol):
    """The persistence the service needs (`SqlProjectDocumentClassificationStore`)."""

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]: ...

    def stable_observations(self, principal_id: str) -> list[ObservedFile]: ...

    def extraction_jobs(self, principal_id: str) -> dict[JobKey, ExtractionJob]: ...

    def jobs(self, principal_id: str) -> dict[ClassificationKey, JobRow]: ...

    def values(self, principal_id: str, key: ClassificationKey) -> list[ClassifiedValue]: ...

    def passages(self, principal_id: str, key: JobKey, max_chars: int) -> list[Passage]: ...

    def known_parties(self, principal_id: str, project_id: str) -> list[KnownParty]: ...

    def csi_catalog(self) -> CsiCatalog | None: ...

    def insert_jobs(
        self, principal_id: str, new: Sequence[tuple[ClassificationKey, str]], now: datetime
    ) -> int: ...

    def reset_jobs(
        self, principal_id: str, changed: Sequence[tuple[ClassificationKey, str]], now: datetime
    ) -> int: ...

    def claim(
        self,
        principal_id: str,
        keys: Sequence[ClassificationKey],
        *,
        lease_until: datetime,
        now: datetime,
    ) -> set[ClassificationKey]: ...

    def start(
        self, principal_id: str, key: ClassificationKey, *, lease_until: datetime, now: datetime
    ) -> bool: ...

    def finish(self, principal_id: str, key: ClassificationKey, result: StageResult) -> None: ...

    def release(
        self, principal_id: str, keys: Sequence[ClassificationKey], now: datetime
    ) -> int: ...

    def library_counts(
        self, principal_id: str, project_id: str | None, *, extended: bool = False
    ) -> list[dict[str, object]]: ...


@dataclass(slots=True)
class ClassificationReport:
    """Counts of one pass (ids, states and counts only), and a dry run's plan."""

    counts: Counter[str] = field(default_factory=Counter)
    plan: list[dict[str, object]] = field(default_factory=list)
    budgets: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class _Pass:
    """The running pass's model allowance and state."""

    deadline: float
    model_left: int
    model_down: bool = False
    parties: dict[str, tuple[KnownParty, ...]] = field(default_factory=dict)
    #: WP-NIX-5: the MasterFormat edition read once per pass (`None`: not loaded).
    catalog: CsiCatalog | None = None


class ProjectDocumentClassification:
    """The bounded classification pass (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Callable[[], AbstractContextManager[ClassificationStore]],
        model: LocalModelPort | None,
        settings: ClassificationSettings,
        clock: Callable[[], datetime] = utc_now,
        lock: Callable[[], AbstractContextManager[bool]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._model = model
        self._settings = settings
        self._clock = clock
        self._lock = lock if lock is not None else (lambda: nullcontext(True))
        self._monotonic = monotonic

    @property
    def _model_on(self) -> bool:
        return self._settings.model_enabled and self._model is not None

    # --- reporting ----------------------------------------------------------------

    def budgets(self) -> dict[str, object]:
        settings = self._settings
        limits = settings.model_limits
        return {
            "classifier_id": CLASSIFIER_ID,
            "classifier_version": CLASSIFIER_VERSION,
            "max_documents": settings.max_documents,
            "max_seconds": settings.max_seconds,
            "max_scan_chars": settings.max_scan_chars,
            "model_enabled": self._model_on,
            "model": settings.judge_model or None,
            "prompt_version": PROMPT_VERSION,
            "model_max_documents": settings.model_max_documents,
            "model_call_seconds": settings.model_call_seconds,
            "model_reserve_seconds": settings.model_reserve_seconds,
            "model_first_passages": limits.first_passages,
            "model_max_passages": limits.max_passages,
            "model_max_passage_chars": limits.max_passage_chars,
            "model_max_chars": limits.max_chars,
        }

    def status(self, principal_id: str, project_id: str | None = None) -> dict[str, object]:
        """Counts by job status, classification state and model stage per library."""
        with self._sessions() as session:
            libraries = session.library_counts(
                principal_id, project_id, extended=self._settings.extended_formats
            )
        totals: dict[str, Counter[str]] = {
            "by_status": Counter(),
            "by_classification": Counter(),
            "by_model_state": Counter(),
        }
        for library in libraries:
            for name, total in totals.items():
                counts = library.get(name)
                if isinstance(counts, Mapping):
                    total.update({str(k): int(v) for k, v in counts.items()})
        return {
            **{name: dict(sorted(total.items())) for name, total in totals.items()},
            "libraries": libraries,
            "budgets": self.budgets(),
        }

    # --- the pass -----------------------------------------------------------------

    def run(self, principal_id: str, *, dry_run: bool = False) -> ClassificationReport:
        """One bounded pass, for a caller already holding the lock (the scheduler step)."""
        return self._pass(principal_id, dry_run=dry_run)

    def run_exclusive(self, principal_id: str) -> ClassificationReport:
        """One pass under the step's lock (the operator CLI); refused if it is held."""
        with self._lock() as held:
            if not held:
                raise ClassificationLockedError
            return self._pass(principal_id, dry_run=False)

    def _pass(self, principal_id: str, *, dry_run: bool) -> ClassificationReport:
        report = ClassificationReport(budgets=self.budgets())
        settings = self._settings
        state = _Pass(
            deadline=self._monotonic() + settings.max_seconds,
            model_left=settings.model_max_documents if self._model_on else 0,
        )
        now = self._clock()
        with self._sessions() as session:
            if not dry_run:
                report.counts.update(session.recover_leases(principal_id, now))
            observed = session.stable_observations(principal_id)
            extraction = session.extraction_jobs(principal_id)
            queue = session.jobs(principal_id)
            state.catalog = session.csi_catalog()
        groups: dict[JobKey, list[ObservedFile]] = {}
        for file in observed:
            extractor, _ = select_extractor(file.path, extended=settings.extended_formats)
            key = (file.project_id, file.sha256, extractor.extractor_id, extractor.version)
            groups.setdefault(key, []).append(file)
        new, changed = self._enqueue(extraction, groups, queue, report)
        if not dry_run and (new or changed):
            with self._sessions() as session:
                if new:
                    session.insert_jobs(principal_id, new, now)
                if changed:
                    report.counts["reset_input_changed"] += session.reset_jobs(
                        principal_id, changed, now
                    )
        for queued, marker in (*new, *changed):
            queue[queued] = JobRow(queued, JobState.ELIGIBLE, marker)
        ordered = self._candidates(queue, extraction, groups, now, report)
        picked = self._pick(ordered)
        report.counts["due"] += len(ordered)
        if dry_run:
            report.plan = [_plan(candidate) for candidate in picked]
            return report
        if not picked:
            return report
        lease = now + timedelta(seconds=settings.max_seconds) + LEASE_MARGIN
        with self._sessions() as session:
            claimed = session.claim(
                principal_id, [c.key for c in picked], lease_until=lease, now=now
            )
        try:
            wants_model = any(
                c.model or (c.deterministic and c.extraction_passages > 0) for c in picked
            )
            model = self._model
            if self._model_on and model is not None and wants_model and not model.available():
                state.model_down = True
                report.counts["model_unavailable"] += 1
            for candidate in picked:
                if candidate.key not in claimed:
                    continue
                if self._monotonic() >= state.deadline:
                    report.counts["deferred_deadline"] += 1
                    continue
                self._one(principal_id, candidate, state, lease, report)
                claimed.discard(candidate.key)
        finally:
            if claimed:
                with self._sessions() as session:
                    session.release(principal_id, sorted(claimed), self._clock())
        return report

    def _enqueue(
        self,
        extraction: Mapping[JobKey, ExtractionJob],
        groups: Mapping[JobKey, list[ObservedFile]],
        queue: Mapping[ClassificationKey, JobRow],
        report: ClassificationReport,
    ) -> tuple[list[tuple[ClassificationKey, str]], list[tuple[ClassificationKey, str]]]:
        new: list[tuple[ClassificationKey, str]] = []
        changed: list[tuple[ClassificationKey, str]] = []
        for key, job in sorted(extraction.items()):
            if job.status not in SETTLED_EXTRACTION:
                continue
            if key not in groups:
                report.counts["no_current_observation"] += 1
                continue
            marker = input_marker(job.status, job.passages, job.staged_attempt)
            classification: ClassificationKey = (*key, CLASSIFIER_ID, CLASSIFIER_VERSION)
            existing = queue.get(classification)
            if existing is None:
                if len(new) >= self._settings.max_enqueue:
                    report.counts["enqueue_deferred"] += 1
                    continue
                new.append((classification, marker))
                report.counts["enqueued"] += 1
            elif existing.input_marker != marker and existing.status in (
                JobState.ELIGIBLE,
                JobState.CLASSIFIED,
                JobState.FAILED,
            ):
                changed.append((classification, marker))
        return new, changed

    def _candidates(
        self,
        queue: Mapping[ClassificationKey, JobRow],
        extraction: Mapping[JobKey, ExtractionJob],
        groups: Mapping[JobKey, list[ObservedFile]],
        now: datetime,
        report: ClassificationReport,
    ) -> list[Candidate]:
        found: list[Candidate] = []
        current = (PROMPT_VERSION, self._settings.judge_model)
        for key, job in queue.items():
            extraction_key: JobKey = (key[0], key[1], key[2], key[3])
            source = extraction.get(extraction_key)
            files = groups.get(extraction_key)
            if source is None or not files:
                continue
            deterministic = job.status is JobState.ELIGIBLE and (
                job.next_attempt_at is None or job.next_attempt_at <= now
            )
            model = job.status is JobState.CLASSIFIED and model_due(
                enabled=self._model_on,
                basis=job.content_basis,
                state=job.model_state,
                next_attempt_at=job.model_next_attempt_at,
                recorded=(job.model_prompt_version, job.model_name),
                current=current,
                now=now,
            )
            if not (deterministic or model):
                continue
            best = min(files, key=lambda f: (not f.verified, not f.fresh, f.drive_id, f.path))
            found.append(
                Candidate(
                    key=key,
                    job=job,
                    deterministic=deterministic,
                    model=model,
                    extraction_status=source.status,
                    extraction_passages=source.passages,
                    drive_id=best.drive_id,
                    path=best.path,
                    verified=any(f.verified for f in files),
                    fresh=any(f.fresh for f in files),
                    seen_at=min(f.seen_at for f in files),
                )
            )
        if not self._model_on:
            report.counts["model_stage_off"] += 1
        return schedule(found)

    def _pick(self, ordered: Sequence[Candidate]) -> list[Candidate]:
        """Up to `max_documents`; model-only work only within the model budget."""
        picked: list[Candidate] = []
        model_only = 0
        for candidate in ordered:
            if len(picked) >= self._settings.max_documents:
                break
            if not candidate.deterministic:
                if model_only >= self._settings.model_max_documents:
                    continue
                model_only += 1
            picked.append(candidate)
        return picked

    # --- one job ------------------------------------------------------------------

    def _one(
        self,
        principal_id: str,
        candidate: Candidate,
        state: _Pass,
        lease: datetime,
        report: ClassificationReport,
    ) -> None:
        started = self._clock()
        clock = self._monotonic()
        with self._sessions() as session:
            if not session.start(principal_id, candidate.key, lease_until=lease, now=started):
                report.counts["claim_lost"] += 1
                return
        try:
            result = self._classify(principal_id, candidate, state, report, started, clock)
        except Exception:
            # Anything after `start` that raised is recorded, never a silent release.
            report.counts["classifier_raised"] += 1
            result = self._failed(candidate, started, clock)
        with self._sessions() as session:
            session.finish(principal_id, candidate.key, result)
        report.counts[f"job_{result.status.value}"] += 1
        if result.classification_status is not None and result.deterministic is not None:
            report.counts[f"classified_{result.classification_status.value}"] += 1
        if result.model is not None and result.model.outcome is not None:
            report.counts[f"model_{result.model.outcome}"] += 1

    def _failed(self, candidate: Candidate, started: datetime, clock: float) -> StageResult:
        finished = max(self._clock(), started)
        duration = int((self._monotonic() - clock) * 1000)
        if candidate.deterministic:
            failures = candidate.job.failures + 1
            return StageResult(
                status=JobState.ELIGIBLE,
                reason="classifier_error",
                classification_status=None,
                basis=None,
                deterministic=None,
                path_basis=None,
                scanned_passages=0,
                scanned_chars=0,
                failure=True,
                next_attempt_at=None if failures >= MAX_FAILURES else backoff(failures, finished),
                model=None,
                started_at=started,
                finished_at=finished,
                duration_ms=duration,
            )
        model = self._model_failure(candidate.job, "classifier_error", finished, bad=False)
        return StageResult(
            status=JobState.CLASSIFIED,
            reason=None,
            classification_status=None,
            basis=None,
            deterministic=None,
            path_basis=None,
            scanned_passages=0,
            scanned_chars=0,
            failure=False,
            next_attempt_at=None,
            model=replace_times(model, started, finished, duration),
            started_at=started,
            finished_at=finished,
            duration_ms=duration,
        )

    def _classify(
        self,
        principal_id: str,
        candidate: Candidate,
        state: _Pass,
        report: ClassificationReport,
        started: datetime,
        clock: float,
    ) -> StageResult:
        settings = self._settings
        extraction_key: JobKey = (
            candidate.key[0],
            candidate.key[1],
            candidate.key[2],
            candidate.key[3],
        )
        basis = basis_of(candidate.extraction_status, candidate.extraction_passages)
        project = candidate.key[0]
        with self._sessions() as session:
            passages = (
                session.passages(principal_id, extraction_key, settings.max_scan_chars)
                if basis is ContentBasis.CONTENT
                else []
            )
            if project not in state.parties:
                state.parties[project] = tuple(session.known_parties(principal_id, project))
            existing = (
                [] if candidate.deterministic else session.values(principal_id, candidate.key)
            )
        if candidate.deterministic:
            document = DocumentInput(
                basis, candidate.path, tuple(passages), state.parties[project], state.catalog
            )
            deterministic = classify(document, max_scan_chars=settings.max_scan_chars)
        else:
            # A model-only run: the stored deterministic values stand, unchanged.
            deterministic = tuple(v for v in existing if v.method is not Method.LOCAL_MODEL)
        if passages and basis is ContentBasis.CONTENT:
            report.counts["passages_scanned"] += len(passages)
        try:
            model = self._model_stage(candidate, basis, passages, deterministic, state, report)
        except Exception:
            # A model-stage fault is the model stage's counted failure; the
            # deterministic classification is kept, never discarded with it.
            report.counts["model_stage_raised"] += 1
            model = self._model_failure(candidate.job, "model_error", self._clock(), bad=False)
        kept_model = (
            model.values
            if model is not None and model.values is not None
            else tuple(value for value in existing if value.method is Method.LOCAL_MODEL)
        )
        classification = status_of(basis, (*deterministic, *kept_model))
        finished = max(self._clock(), started)
        return StageResult(
            status=JobState.CLASSIFIED,
            reason=None,
            classification_status=classification,
            basis=basis,
            deterministic=deterministic if candidate.deterministic else None,
            path_basis=candidate.path[:4096] if candidate.deterministic else None,
            scanned_passages=len(passages),
            scanned_chars=sum(len(p.text) for p in passages),
            failure=False,
            next_attempt_at=None,
            model=model,
            started_at=started,
            finished_at=finished,
            duration_ms=int((self._monotonic() - clock) * 1000),
        )

    def _model_stage(
        self,
        candidate: Candidate,
        basis: ContentBasis,
        passages: Sequence[Passage],
        deterministic: Sequence[ClassifiedValue],
        state: _Pass,
        report: ClassificationReport,
    ) -> ModelResult | None:
        settings = self._settings
        name = settings.judge_model
        if basis is not ContentBasis.CONTENT:
            return ModelResult(ModelState.NOT_APPLICABLE, None, None, None, PROMPT_VERSION, name)
        if not self._model_on or self._model is None:
            if not candidate.deterministic:
                return None
            return ModelResult(ModelState.NOT_REQUESTED, None, None, None, PROMPT_VERSION, name)
        now = self._clock()
        if state.model_down:
            outages = candidate.job.model_outages + 1
            report.counts["model_deferred_outage"] += 1
            return ModelResult(
                ModelState.RETRY,
                None,
                None,
                "model_unavailable",
                PROMPT_VERSION,
                name,
                outage=True,
                next_attempt_at=backoff(outages, now),
            )
        remaining = state.deadline - self._monotonic()
        if state.model_left <= 0 or remaining < settings.model_reserve_seconds:
            report.counts["model_deferred_budget"] += 1
            if not candidate.deterministic:
                return None
            return ModelResult(ModelState.PENDING, None, None, "model_budget", PROMPT_VERSION, name)
        state.model_left -= 1
        shown = select_passages(passages, signal_passages(deterministic), settings.model_limits)
        user = user_prompt(shown, csi_reference(state.catalog, candidate.path, shown))
        records = tuple(ShownRecord(s.label, s.ordinal, len(s.text)) for s in shown)
        started = self._clock()
        clock = self._monotonic()

        def timed(result: ModelResult) -> ModelResult:
            return replace_times(
                result,
                started,
                max(self._clock(), started),
                int((self._monotonic() - clock) * 1000),
            )

        request = JudgeRequest(
            task=MODEL_TASK,
            prompt_version=PROMPT_VERSION,
            system=system_prompt(),
            user=user,
            json_schema=OUTPUT_SCHEMA,
            max_input_chars=max(1, len(user)),
        )
        try:
            answer = self._model.judge(request)
        except LocalModelUnavailable:
            if not self._model.available(fresh=True):
                state.model_down = True
                outages = candidate.job.model_outages + 1
                return timed(
                    ModelResult(
                        ModelState.RETRY,
                        None,
                        "unavailable",
                        "model_unavailable",
                        PROMPT_VERSION,
                        name,
                        shown=records,
                        outage=True,
                        next_attempt_at=backoff(outages, now),
                    )
                )
            return timed(self._model_failure(candidate.job, "call_failed", now, records=records))
        except LocalModelBadOutput:
            return timed(self._model_failure(candidate.job, "bad_output", now, records=records))
        except LocalModelError:
            return timed(self._model_failure(candidate.job, "call_failed", now, records=records))
        model_name = answer.model or name
        try:
            parsed = parse_output(
                answer.output,
                shown,
                model=model_name,
                prompt_version=PROMPT_VERSION,
                catalog=state.catalog,
            )
        except ModelOutputError as error:
            report.counts["model_parse_refused"] += 1
            return timed(
                self._model_failure(
                    candidate.job, "bad_output", now, records=records, reason=str(error)
                )
            )
        for code, count in parsed.dropped.items():
            report.counts[f"model_dropped_{code}"] += count
        return timed(
            ModelResult(
                ModelState.DONE,
                parsed.values,
                "done",
                None,
                PROMPT_VERSION,
                model_name,
                runtime_version=answer.runtime_version or None,
                latency_ms=answer.latency_ms,
                shown=records,
                dropped=dict(parsed.dropped),
            )
        )

    def _model_failure(
        self,
        job: JobRow,
        outcome: str,
        now: datetime,
        *,
        records: tuple[ShownRecord, ...] = (),
        reason: str | None = None,
        bad: bool | None = None,
    ) -> ModelResult:
        """A counted model failure: retry with backoff, or give up at the bound."""
        name = self._settings.judge_model
        same = (job.model_prompt_version, job.model_name) == (PROMPT_VERSION, name)
        failures = (job.model_failures if same else 0) + 1
        is_bad = outcome == "bad_output" if bad is None else bad
        if failures >= MAX_MODEL_FAILURES:
            final = ModelState.BAD_OUTPUT if is_bad else ModelState.EXHAUSTED
            return ModelResult(
                final,
                None,
                outcome,
                reason or outcome,
                PROMPT_VERSION,
                name,
                shown=records,
                failure=True,
            )
        return ModelResult(
            ModelState.RETRY,
            None,
            outcome,
            reason or outcome,
            PROMPT_VERSION,
            name,
            shown=records,
            failure=True,
            next_attempt_at=backoff(failures, now),
        )


def replace_times(
    result: ModelResult, started: datetime, finished: datetime, duration_ms: int
) -> ModelResult:
    """`result` with its attempt's timing."""
    return replace(
        result, started_at=started, finished_at=finished, duration_ms=max(0, duration_ms)
    )


def _plan(candidate: Candidate) -> dict[str, object]:
    return {
        "project_id": candidate.key[0],
        "drive_id": candidate.drive_id,
        "extractor_id": candidate.key[2],
        "extractor_version": candidate.key[3],
        "stage": "deterministic" if candidate.deterministic else "model",
        "content": candidate.extraction_passages > 0,
        "priority": "verified" if candidate.verified else "unbound_staging",
        "fresh": candidate.fresh,
        "extraction_status": candidate.extraction_status.value,
    }

"""EIX-1: whole-document summaries and grounded key facts for staged documents (PDI 7b).

The input is WP-PDI-10's extraction jobs and their privately staged passages,
keyed by the exact scoped version (Principal, project, SHA-256 of the stable
bytes, extractor id and profile version). This service writes, for each
document, a model summary with its deterministic scope line, its topics, its
key facts (each tied to the exact passage span that prints it) and the coverage
of what the model read (`domain.project_documents.enrichment`). It reads no
file, writes no workspace and does not need classification (enrichment is
independent of it).

**Jobs** are keyed by the extraction job's key plus `ENRICHER_ID` and
`ENRICHER_VERSION`. A job is built from its extraction job's current input
(`classification.input_marker`): when PDI-10 re-stages the bytes the job is
reset and re-built, and nothing stale is served in between. A job whose stored
work was made under another prompt version (`PROMPT_VERSION`) or model is reset
the same way. Only a settled extraction job with staged content is enqueued,
and none still staging pages (`pending` gaps): its passages would change.

**One pass** (`run`), under the step's lock, in order and each step restart-safe:

1. *Recover leases.* A `claimed` job whose lease ran out returns to the state it
   was claimed from; an `enriching` one (a crash mid-document) counts a failure,
   `failed` (`retries_exhausted`) after `MAX_FAILURES`. Its stored notes stand.
2. *Enqueue* a job per ready extraction job; *reset* a job whose input, prompt
   version or model changed.
3. *Schedule* the due jobs (`enrichment.schedule`): verified current bindings
   first, then new or changed before backfill, fresh work before retries,
   round-robin across libraries.
4. *Enrich,* within the budgets (documents, calls, calls per document, wall
   clock): the planner's chunks in balanced order, one notes call each, resuming
   where the last pass stopped; then digests if the notes are too long for one
   call; then the synthesis. A call starts only while `model_reserve_seconds`
   (two call timeouts and a probe) of the pass remain.
5. *Release* the claims the pass did not start.

**The model unavailable.** An outage (the runtime does not answer, and a fresh
probe agrees) is not a failure: the document's notes so far are kept, its model
stage retries with backoff (`retry`), and the pass ends its model work. A failed
call while the runtime answers, or an answer that does not parse, is a counted
model failure; `MAX_MODEL_FAILURES` in a row give up (`exhausted`, `bad_output`)
until the prompt version or model changes. Any other fault is the job's counted
failure. There is no cloud fallback: the only model this service reaches is the
local-model port it is given.

**One part never stops a document.** A notes call that fails (refused answer,
or a failed call while the runtime answers) marks that part failed and the run
goes on to the next part; the part is tried again at later passes, at most
`MAX_PART_FAILURES` times, then the synthesis runs over the parts read and the
gap is shown (`Coverage.chunks_failed`); the document is never `complete`. Two
failed calls in a row end the run (the model may be failing as a whole), and a
run that read nothing counts a model failure as above, so a model that answers
nothing usable still gives up.

**One job never stops the pass.** Anything raised after a job is started, in
the enrichment or in recording it (`finish`), is that job's counted failure,
recorded in a fresh transaction; the pass goes on to the next job and no job is
left leased by it.

`run(dry_run=True)` reads the queue and reports what would be enqueued and
enriched, with the budgets; it writes nothing and calls no model.

**EIX-1b.** The plan carries the document's family, its tables' headers, each
passage's text quality and the part inventory (the extraction's gaps among
them). A synthesis whose text is refused (bounds, assertion or unstorable text)
is asked once more under the stricter prompt; refused again, the document rests
`summary_unavailable` (its facts stand, it is never `complete`, the scope line
says so). An identifier or amount read by OCR is kept in its part's notes record
but never merged into the served facts (`ocr_unverified`). Every run records its
telemetry (counts only): facts admitted, refused, downgraded and withheld by
code, summary retries and unavailability, passages per text-quality band and
parts per read status (`RunResult.telemetry`, and the pass report's counts).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.contracts.local_model import (
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelError,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.classification import (
    MAX_FAILURES,
    MAX_MODEL_FAILURES,
    SETTLED_EXTRACTION,
    ContentBasis,
    Passage,
    backoff,
    basis_of,
    input_marker,
)
from my_pa.domain.project_documents.enrichment import (
    BLOCK_SEPARATOR,
    ENRICHER_ID,
    ENRICHER_VERSION,
    Candidate,
    Chunk,
    ChunkRecord,
    Coverage,
    EnrichmentKey,
    Fact,
    JobRow,
    JobState,
    ModelState,
    Plan,
    RunResult,
    StoredFact,
    Summary,
    Tier,
    Unit,
    chunk_units,
    coverage_of,
    digest_groups,
    due,
    family_of,
    inventory_block,
    inventory_room,
    merge_facts,
    outline_of,
    part_statuses,
    plan_document,
    schedule,
    units_chars,
)
from my_pa.domain.project_documents.enrichment_model import (
    DIGEST_HEAD,
    DIGEST_SCHEMA,
    DIGEST_TASK,
    NOTES_SCHEMA,
    NOTES_TASK,
    PROMPT_VERSION,
    SUMMARY_TASK,
    FactCounts,
    ModelOutputError,
    ParsedSummary,
    Shown,
    digest_prompt,
    notes_prompt,
    parse_digest,
    parse_notes,
    parse_summary,
    shown_pieces,
    shown_units,
    summary_prompt,
    summary_schema,
    synthesis_notes_head,
    system_prompt,
)
from my_pa.domain.project_documents.extraction import (
    JobKey,
    JobStatus,
    ObservedFile,
    pending_pages,
    select_extractor,
)
from my_pa.domain.project_documents.extraction import JobRow as ExtractionJob

__all__ = [
    "EnrichmentLockedError",
    "EnrichmentReport",
    "EnrichmentSettings",
    "EnrichmentStore",
    "ProjectDocumentEnrichment",
]

#: The local-model availability probe's own bound (it never waits longer).
MODEL_PROBE_SECONDS: Final = 3.0
#: How long a claimed job is leased beyond the pass budget.
LEASE_MARGIN: Final = timedelta(minutes=30)
#: The scope line of a document with nothing to read.
EMPTY_SCOPE: Final = "No usable passage to read"


#: The reason of a run that only failed parts of a document that has notes: no failure
#: of the document, a retry of those parts later (each part bounded by `MAX_PART_FAILURES`).
PART_RETRY: Final = "part_retry"


class EnrichmentLockedError(Exception):
    """Another pass holds the enrichment lock."""


@dataclass(frozen=True, slots=True)
class EnrichmentSettings:
    """The pass budgets (`MY_PA_PDI_ENRICHMENT_*`)."""

    max_documents: int = 20
    max_calls: int = 60
    max_seconds: float = 900.0
    chunk_chars: int = 16_000
    max_calls_per_document: int = 12
    max_chunks_per_document: int = 400
    num_ctx: int = 16_384
    #: The local-model call timeout (`MY_PA_LOCAL_MODEL_TIMEOUT_S`).
    model_call_seconds: float = 60.0
    #: The configured judge model's name (the model stage's identity).
    judge_model: str = ""
    max_enqueue: int = 20_000
    #: WP-PDI-25: the extraction step's routing, so a file keys to its extraction job.
    extended_formats: bool = False

    @property
    def model_reserve_seconds(self) -> float:
        """The worst case of one call: the runtime may retry a non-JSON answer once
        (two calls) and a failed call is followed by an availability probe."""
        return 2 * self.model_call_seconds + MODEL_PROBE_SECONDS


class EnrichmentStore(Protocol):
    """The persistence the service needs (`SqlProjectDocumentEnrichmentStore`)."""

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]: ...

    def stable_observations(self, principal_id: str) -> list[ObservedFile]: ...

    def extraction_jobs(self, principal_id: str) -> dict[JobKey, ExtractionJob]: ...

    def jobs(self, principal_id: str) -> dict[EnrichmentKey, JobRow]: ...

    def passages(self, principal_id: str, key: JobKey) -> list[Passage]: ...

    def chunks(self, principal_id: str, key: EnrichmentKey) -> list[ChunkRecord]: ...

    def insert_jobs(
        self, principal_id: str, new: Sequence[tuple[EnrichmentKey, str]], now: datetime
    ) -> int: ...

    def reset_jobs(
        self,
        principal_id: str,
        changed: Sequence[tuple[EnrichmentKey, str, str, JobState]],
        now: datetime,
    ) -> int: ...

    def claim(
        self,
        principal_id: str,
        keys: Sequence[EnrichmentKey],
        *,
        lease_until: datetime,
        now: datetime,
    ) -> set[EnrichmentKey]: ...

    def start(
        self, principal_id: str, key: EnrichmentKey, *, lease_until: datetime, now: datetime
    ) -> bool: ...

    def finish(self, principal_id: str, key: EnrichmentKey, result: RunResult) -> None: ...

    def release(self, principal_id: str, keys: Sequence[EnrichmentKey], now: datetime) -> int: ...

    def library_counts(
        self, principal_id: str, project_id: str | None, *, extended: bool = False
    ) -> list[dict[str, object]]: ...


@dataclass(slots=True)
class EnrichmentReport:
    """Counts of one pass (ids, states and counts only), and a dry run's plan."""

    counts: Counter[str] = field(default_factory=Counter)
    plan: list[dict[str, object]] = field(default_factory=list)
    budgets: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class _Pass:
    """The running pass's call allowance and state."""

    deadline: float
    calls_left: int
    model_down: bool = False


@dataclass(slots=True)
class _Run:
    """One job's run: its call allowance and what its calls produced."""

    calls_left: int
    calls: int = 0
    successes: int = 0
    model_ms: int = 0
    runtime_version: str | None = None
    #: `None` while every call answered usably; else `budget`, `outage`,
    #: `call_failed` or `bad_output` (the run stops there).
    stop: str | None = None
    dropped: Counter[str] = field(default_factory=Counter)
    #: Notes calls that failed (each part recorded failed), and the last reason.
    part_failures: int = 0
    in_a_row: int = 0
    last_failure: str | None = None
    #: The run was stopped by its parts' failures (two in a row), not by another call.
    part_stop: bool = False
    #: EIX-1b: the run's telemetry (counts only; `RunResult.telemetry`).
    telemetry: Counter[str] = field(default_factory=Counter)

    def count_facts(self, counts: FactCounts) -> None:
        self.telemetry["facts.admitted"] += counts.admitted
        for prefix, found in (
            ("facts.refused", counts.refused),
            ("facts.downgraded", counts.downgraded),
            ("facts.withheld", counts.withheld),
        ):
            for code, count in found.items():
                self.telemetry[f"{prefix}.{code}"] += count


class _Stop(Exception):  # noqa: N818 - control flow, never escapes the service
    """A call could not be made or did not answer usably; `_Run.stop` says why."""


class ProjectDocumentEnrichment:
    """The bounded enrichment pass (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Callable[[], AbstractContextManager[EnrichmentStore]],
        model: LocalModelPort,
        settings: EnrichmentSettings,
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
    def _identity(self) -> tuple[str, str]:
        return (PROMPT_VERSION, self._settings.judge_model)

    # --- reporting ----------------------------------------------------------------

    def budgets(self) -> dict[str, object]:
        settings = self._settings
        return {
            "enricher_id": ENRICHER_ID,
            "enricher_version": ENRICHER_VERSION,
            "prompt_version": PROMPT_VERSION,
            "model": settings.judge_model or None,
            "max_documents": settings.max_documents,
            "max_calls": settings.max_calls,
            "max_seconds": settings.max_seconds,
            "chunk_chars": settings.chunk_chars,
            "max_calls_per_document": settings.max_calls_per_document,
            "max_chunks_per_document": settings.max_chunks_per_document,
            "num_ctx": settings.num_ctx,
            "model_call_seconds": settings.model_call_seconds,
            "model_reserve_seconds": settings.model_reserve_seconds,
        }

    def status(self, principal_id: str, project_id: str | None = None) -> dict[str, object]:
        """Counts by job status, model stage and completeness per library."""
        with self._sessions() as session:
            libraries = session.library_counts(
                principal_id, project_id, extended=self._settings.extended_formats
            )
        totals: dict[str, Counter[str]] = {
            "by_status": Counter(),
            "by_model_state": Counter(),
            "by_coverage": Counter(),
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

    def run(self, principal_id: str, *, dry_run: bool = False) -> EnrichmentReport:
        """One bounded pass, for a caller already holding the lock (the scheduler step)."""
        return self._pass(principal_id, dry_run=dry_run)

    def run_exclusive(self, principal_id: str) -> EnrichmentReport:
        """One pass under the step's lock (the operator CLI); refused if it is held."""
        with self._lock() as held:
            if not held:
                raise EnrichmentLockedError
            return self._pass(principal_id, dry_run=False)

    def _pass(self, principal_id: str, *, dry_run: bool) -> EnrichmentReport:
        report = EnrichmentReport(budgets=self.budgets())
        settings = self._settings
        state = _Pass(
            deadline=self._monotonic() + settings.max_seconds, calls_left=settings.max_calls
        )
        now = self._clock()
        with self._sessions() as session:
            if not dry_run:
                report.counts.update(session.recover_leases(principal_id, now))
            observed = session.stable_observations(principal_id)
            extraction = session.extraction_jobs(principal_id)
            queue = session.jobs(principal_id)
        groups: dict[JobKey, list[ObservedFile]] = {}
        for file in observed:
            extractor, _ = select_extractor(file.path, extended=settings.extended_formats)
            key = (file.project_id, file.sha256, extractor.extractor_id, extractor.version)
            groups.setdefault(key, []).append(file)
        ready = {key for key, job in extraction.items() if _ready(job)}
        new, changed = self._enqueue(extraction, groups, ready, queue, report)
        if not dry_run and (new or changed):
            with self._sessions() as session:
                if new:
                    session.insert_jobs(principal_id, new, now)
                if changed:
                    session.reset_jobs(principal_id, changed, now)
        for queued, marker in new:
            queue[queued] = JobRow(queued, JobState.QUEUED, marker)
        for queued, marker, _, status in changed:
            queue[queued] = JobRow(queued, status, marker)
        ordered = self._candidates(queue, extraction, groups, ready, now)
        picked = ordered[: settings.max_documents]
        report.counts["due"] += len(ordered)
        if dry_run:
            report.plan = [_plan(candidate) for candidate in picked]
            return report
        if not picked:
            return report
        if not self._model.available():
            report.counts["model_unavailable"] += 1
            return report
        lease = now + timedelta(seconds=settings.max_seconds) + LEASE_MARGIN
        with self._sessions() as session:
            claimed = session.claim(
                principal_id, [c.key for c in picked], lease_until=lease, now=now
            )
        try:
            for candidate in picked:
                if candidate.key not in claimed:
                    continue
                if state.model_down:
                    report.counts["deferred_outage"] += 1
                    continue
                if state.calls_left <= 0:
                    report.counts["deferred_calls"] += 1
                    continue
                if self._monotonic() + settings.model_reserve_seconds >= state.deadline:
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
        ready: set[JobKey],
        queue: Mapping[EnrichmentKey, JobRow],
        report: EnrichmentReport,
    ) -> tuple[list[tuple[EnrichmentKey, str]], list[tuple[EnrichmentKey, str, str, JobState]]]:
        new: list[tuple[EnrichmentKey, str]] = []
        changed: list[tuple[EnrichmentKey, str, str, JobState]] = []
        resting = (*_RESTING, JobState.EMPTY, JobState.FAILED)
        for key, job in sorted(extraction.items()):
            if job.status not in SETTLED_EXTRACTION:
                continue
            if key not in groups:
                report.counts["no_current_observation"] += 1
                continue
            marker = input_marker(job.status, job.passages, job.staged_attempt)
            enrichment: EnrichmentKey = (*key, ENRICHER_ID, ENRICHER_VERSION)
            existing = queue.get(enrichment)
            content = basis_of(job.status, job.passages) is ContentBasis.CONTENT
            if existing is None:
                if not content:
                    continue
                if key not in ready:
                    report.counts["waiting_extraction"] += 1
                    continue
                if len(new) >= self._settings.max_enqueue:
                    report.counts["enqueue_deferred"] += 1
                    continue
                new.append((enrichment, marker))
                report.counts["enqueued"] += 1
                continue
            if existing.status not in resting:
                continue
            after = JobState.QUEUED if content else JobState.EMPTY
            if existing.input_marker != marker:
                changed.append((enrichment, marker, "input_changed", after))
                report.counts["reset_input_changed"] += 1
            elif existing.identity is not None and existing.identity != self._identity:
                changed.append((enrichment, marker, "model_changed", after))
                report.counts["reset_model_changed"] += 1
        return new, changed

    def _candidates(
        self,
        queue: Mapping[EnrichmentKey, JobRow],
        extraction: Mapping[JobKey, ExtractionJob],
        groups: Mapping[JobKey, list[ObservedFile]],
        ready: set[JobKey],
        now: datetime,
    ) -> list[Candidate]:
        found: list[Candidate] = []
        for key, job in queue.items():
            extraction_key: JobKey = (key[0], key[1], key[2], key[3])
            source = extraction.get(extraction_key)
            files = groups.get(extraction_key)
            if source is None or not files or extraction_key not in ready:
                continue
            if job.input_marker != input_marker(
                source.status, source.passages, source.staged_attempt
            ):
                continue
            if not due(job, now):
                continue
            best = min(files, key=lambda f: (not f.verified, not f.fresh, f.drive_id, f.path))
            found.append(
                Candidate(
                    key=key,
                    job=job,
                    extraction_passages=source.passages,
                    drive_id=best.drive_id,
                    path=best.path,
                    verified=any(f.verified for f in files),
                    fresh=any(f.fresh for f in files),
                    seen_at=min(f.seen_at for f in files),
                    gaps=tuple(source.gaps),
                )
            )
        return schedule(found)

    # --- one job ------------------------------------------------------------------

    def _one(
        self,
        principal_id: str,
        candidate: Candidate,
        state: _Pass,
        lease: datetime,
        report: EnrichmentReport,
    ) -> None:
        started = self._clock()
        clock = self._monotonic()
        with self._sessions() as session:
            if not session.start(principal_id, candidate.key, lease_until=lease, now=started):
                report.counts["claim_lost"] += 1
                return
        try:
            result = self._enrich(principal_id, candidate, state, report, started, clock)
        except Exception:
            # Anything after `start` that raised is recorded, never a silent release.
            report.counts["enricher_raised"] += 1
            result = self._failed(candidate.job, started, clock)
        try:
            with self._sessions() as session:
                session.finish(principal_id, candidate.key, result)
        except Exception:
            # Recording the run failed (its transaction rolled back): record the job's
            # counted failure alone, in a fresh transaction, and go on to the next job.
            report.counts["finish_raised"] += 1
            result = self._failed(candidate.job, started, clock)
            try:
                with self._sessions() as session:
                    session.finish(principal_id, candidate.key, result)
            except Exception:
                # Even that failed: the lease runs out and recovery counts the failure.
                report.counts["failure_unrecorded"] += 1
                return
        report.counts[f"job_{result.status.value}"] += 1
        if result.coverage is not None and result.coverage.complete:
            report.counts["job_complete"] += 1
        for code, count in result.dropped.items():
            report.counts[f"model_dropped_{code}"] += count
        for name, count in result.telemetry.items():
            report.counts[f"telemetry_{name.replace('.', '_')}"] += count

    def _failed(self, job: JobRow, started: datetime, clock: float) -> RunResult:
        finished = max(self._clock(), started)
        failures = job.failures + 1
        return RunResult(
            status=job.status,
            reason="enricher_error",
            model_state=job.model_state,
            model_failures=job.model_failures,
            model_outages=job.model_outages,
            model_next_attempt_at=job.model_next_attempt_at,
            failure=True,
            next_attempt_at=None if failures >= MAX_FAILURES else backoff(failures, finished),
            prompt_version=job.prompt_version,
            model=job.model,
            runtime_version=None,
            plan_marker=job.plan_marker,
            coverage=None,
            started_at=started,
            finished_at=finished,
            duration_ms=int((self._monotonic() - clock) * 1000),
        )

    def _enrich(
        self,
        principal_id: str,
        candidate: Candidate,
        state: _Pass,
        report: EnrichmentReport,
        started: datetime,
        clock: float,
    ) -> RunResult:
        settings = self._settings
        job = candidate.job
        key = candidate.key
        extraction_key: JobKey = (key[0], key[1], key[2], key[3])
        with self._sessions() as session:
            passages = session.passages(principal_id, extraction_key)
            stored = session.chunks(principal_id, key)
        plan = plan_document(
            passages, settings.chunk_chars, family=family_of(key[2]), gaps=candidate.gaps
        )
        if not plan.chunks:
            return self._empty(started, clock)
        reset = job.plan_marker != plan.marker
        if reset:
            stored = []
        notes = {record.index: record for record in stored if record.level == 1 and record.read}
        failed = {r.index: r for r in stored if r.level == 1 and not r.read}
        unreadable = {index for index, record in failed.items() if record.unreadable}
        digests = {(r.level, r.index): r for r in stored if r.level >= 2}
        run = _Run(calls_left=min(settings.max_calls_per_document, state.calls_left))
        new_chunks: list[ChunkRecord] = []
        total = len(plan.chunks)
        over_cap = total > settings.max_chunks_per_document
        synthesized_before = job.synthesized and not reset
        if plan.tier is Tier.HIERARCHICAL:
            # Parts never tried first, then the failed parts still to be retried.
            fresh = [i for i in plan.order if i not in notes and i not in failed]
            retry = [i for i in plan.order if i in failed and i not in unreadable]
            for index in (*fresh, *retry):
                if (
                    over_cap
                    and not synthesized_before
                    and len(notes) + len(unreadable) >= settings.max_chunks_per_document
                ):
                    break
                record = self._notes(plan, index, failed.get(index), state, run, report)
                if record is None:
                    break
                new_chunks.append(record)
                if record.read:
                    notes[index] = record
                    failed.pop(index, None)
                else:
                    failed[index] = record
                    if record.unreadable:
                        unreadable.add(index)
                if run.stop is not None:
                    break
        settled = len(notes) + len(unreadable) == total
        want_summary = run.stop is None and (
            plan.tier is Tier.WHOLE
            or settled
            or (
                over_cap
                and not synthesized_before
                and len(notes) + len(unreadable) >= settings.max_chunks_per_document
            )
        )
        summary: Summary | None = None
        whole_facts: tuple[Fact, ...] = ()
        used: set[tuple[int, int]] = set()
        unavailable = False
        if want_summary:
            built = self._synthesis(
                plan, passages, notes, digests, unreadable, used, new_chunks, state, run
            )
            if built is not None:
                summary, whole_facts, unavailable = built
        synthesized = (summary is not None and len(notes) == total) or (
            plan.tier is Tier.WHOLE and summary is not None
        )
        complete = synthesized and not unavailable
        if not complete and not reset and summary is None:
            complete = job.complete
        if (
            notes
            and not run.successes
            and run.part_failures
            and (run.stop is None or run.part_stop)
        ):
            # The document has notes under this plan: its failing parts are each bounded
            # (`MAX_PART_FAILURES`), so a run that only failed parts is no failure of the
            # document; it retries later and the synthesis runs once every part settles.
            run.stop = PART_RETRY
        elif run.stop is None and not run.successes and run.part_failures:
            # A run that read nothing is the model's failure, as one stopped by it.
            run.stop = run.last_failure
        coverage = coverage_of(
            plan,
            notes,
            # A summary refused twice is named even when some parts were unreadable
            # (review R01 item 5): the synthesis ran, its text is unavailable.
            synthesized=complete or unavailable,
            failed=unreadable,
            summary_available=not unavailable,
        )
        if summary is not None:
            summary = Summary(summary.text, coverage.scope, summary.evidence, summary.topics)
        facts = None
        # A failed part adds no fact: the stored facts (and the facts read's cursor) stand.
        if any(record.read for record in new_chunks) or summary is not None or reset:
            chunk_facts = (fact for record in notes.values() for fact in record.facts)
            # EIX-1b E: an OCR'd identifier or amount stays in its part's notes record
            # (stored, unverified) and is never merged into the served facts.
            facts = merge_facts(
                key, (f for f in (*chunk_facts, *whole_facts) if f.withheld is None)
            )
        self._snapshot(plan, coverage, run)
        if unavailable:
            run.telemetry["summary.unavailable"] += 1
        return self._result(
            job,
            plan,
            coverage,
            run,
            # A whole-tier read has no notes: its one synthesis settles it.
            settled=summary is not None and (settled or plan.tier is Tier.WHOLE),
            reset=reset,
            has_summary=summary is not None or synthesized_before,
            unavailable=unavailable
            or (summary is None and not reset and job.status is JobState.SUMMARY_UNAVAILABLE),
            summary=summary,
            chunks=tuple(new_chunks),
            keep=frozenset(used) if summary is not None else None,
            facts=facts,
            started=started,
            clock=clock,
        )

    @staticmethod
    def _snapshot(plan: Plan, coverage: Coverage, run: _Run) -> None:
        """EIX-1b G: passages per text-quality band and parts per read status."""
        bands = Counter(
            piece.quality.value
            for chunk in plan.chunks
            for piece in chunk.pieces
            if piece.start == 0
        )
        for band, count in bands.items():
            run.telemetry[f"quality.{band}"] = count
        for status, count in coverage.part_counts:
            run.telemetry[f"parts.{status.replace(' ', '_')}"] = count

    def _result(
        self,
        job: JobRow,
        plan: Plan,
        coverage: Coverage,
        run: _Run,
        *,
        settled: bool,
        reset: bool,
        has_summary: bool,
        summary: Summary | None,
        unavailable: bool = False,
        chunks: tuple[ChunkRecord, ...],
        keep: frozenset[tuple[int, int]] | None,
        facts: tuple[StoredFact, ...] | None,
        started: datetime,
        clock: float,
    ) -> RunResult:
        finished = max(self._clock(), started)
        now = finished
        base_failures = 0 if run.successes or reset else job.model_failures
        base_outages = 0 if run.successes or reset else job.model_outages
        next_at: datetime | None = None
        failures, outages = base_failures, base_outages
        if run.stop == "outage":
            outages = base_outages + 1
            model_state = ModelState.RETRY
            next_at = backoff(outages, now)
        elif run.stop == PART_RETRY:
            model_state = ModelState.RETRY
            next_at = backoff(1, now)
        elif run.stop in ("call_failed", "bad_output"):
            failures = base_failures + 1
            if failures >= MAX_MODEL_FAILURES:
                model_state = (
                    ModelState.BAD_OUTPUT if run.stop == "bad_output" else ModelState.EXHAUSTED
                )
            else:
                model_state = ModelState.RETRY
                next_at = backoff(failures, now)
        elif coverage.complete or settled:
            # Every part read, or the parts left unreadable, and the synthesis stored.
            model_state = ModelState.DONE
        else:
            model_state = ModelState.PENDING
        if unavailable and (summary is None or summary.text is None):
            # EIX-1b D1: the synthesis text was refused twice: no silent empty summary.
            status = JobState.SUMMARY_UNAVAILABLE
        elif has_summary:
            status = JobState.ENRICHED
        elif coverage.chunks_done:
            status = JobState.PARTIAL
        else:
            status = JobState.QUEUED
        identity: tuple[str | None, str | None] = (job.prompt_version, job.model)
        if run.successes:
            identity = self._identity
        elif reset:
            identity = (None, None)
        reason = run.stop if run.stop not in (None, "budget") else None
        if reason is None and status is JobState.SUMMARY_UNAVAILABLE:
            reason = "summary_unavailable"
        return RunResult(
            status=status,
            reason=reason,
            model_state=model_state,
            model_failures=failures,
            model_outages=outages,
            model_next_attempt_at=next_at,
            failure=False,
            next_attempt_at=None,
            prompt_version=identity[0],
            model=identity[1],
            runtime_version=run.runtime_version,
            plan_marker=plan.marker,
            coverage=coverage,
            reset_chunks=reset,
            chunks=chunks,
            keep_digests=keep,
            facts=facts,
            summary=summary,
            dropped=dict(sorted(run.dropped.items())),
            telemetry=dict(sorted(run.telemetry.items())),
            calls=run.calls,
            model_ms=run.model_ms,
            started_at=started,
            finished_at=finished,
            duration_ms=int((self._monotonic() - clock) * 1000),
        )

    def _empty(self, started: datetime, clock: float) -> RunResult:
        finished = max(self._clock(), started)
        return RunResult(
            status=JobState.EMPTY,
            reason="no_usable_passage",
            model_state=None,
            model_failures=0,
            model_outages=0,
            model_next_attempt_at=None,
            failure=False,
            next_attempt_at=None,
            prompt_version=None,
            model=None,
            runtime_version=None,
            plan_marker=None,
            coverage=None,
            reset_chunks=True,
            facts=(),
            summary=Summary(None, EMPTY_SCOPE),
            started_at=started,
            finished_at=finished,
            duration_ms=int((self._monotonic() - clock) * 1000),
        )

    # --- the calls ----------------------------------------------------------------

    def _judge(
        self,
        task: str,
        system: str,
        user: str,
        schema: Mapping[str, object],
        state: _Pass,
        run: _Run,
    ) -> JudgeResult:
        """One call within the budgets; raises `_Stop` (with `run.stop` set) otherwise."""
        settings = self._settings
        if run.calls_left <= 0 or state.calls_left <= 0:
            run.stop = "budget"
            raise _Stop
        if self._monotonic() + settings.model_reserve_seconds >= state.deadline:
            run.stop = "budget"
            raise _Stop
        run.calls_left -= 1
        state.calls_left -= 1
        run.calls += 1
        request = JudgeRequest(
            task=task,
            prompt_version=PROMPT_VERSION,
            system=system,
            user=user,
            json_schema=schema,
            # The planned bound, never the prompt's own length: a prompt longer than
            # planned is cut by the runtime and reported (`input_truncated`), below.
            max_input_chars=settings.chunk_chars,
            num_ctx=settings.num_ctx,
        )
        try:
            answer = self._model.judge(request)
        except LocalModelUnavailable:
            if not self._model.available(fresh=True):
                state.model_down = True
                run.stop = "outage"
            else:
                run.stop = "call_failed"
            raise _Stop from None
        except LocalModelBadOutput:
            run.stop = "bad_output"
            raise _Stop from None
        except LocalModelError:
            run.stop = "call_failed"
            raise _Stop from None
        if answer.input_truncated:
            # Never a cut input: the request sized it, so this is the runtime's fault.
            run.stop = "call_failed"
            raise _Stop
        run.model_ms += max(0, answer.latency_ms)
        run.runtime_version = answer.runtime_version or run.runtime_version
        return answer

    def _notes(
        self,
        plan: Plan,
        index: int,
        before: ChunkRecord | None,
        state: _Pass,
        run: _Run,
        report: EnrichmentReport,
    ) -> ChunkRecord | None:
        """The part's notes, or its failure record; `None` when the run stopped first."""
        chunk = plan.chunks[index]
        shown = shown_pieces(chunk.pieces)
        failures = 0 if before is None else before.failures
        try:
            answer = self._judge(
                NOTES_TASK,
                system_prompt("notes"),
                notes_prompt(shown),
                NOTES_SCHEMA,
                state,
                run,
            )
            parsed = parse_notes(answer.output, shown, model=self._settings.judge_model)
        except _Stop:
            if run.stop not in ("bad_output", "call_failed"):
                return None
            return self._part_failed(chunk, failures, run, report)
        except ModelOutputError:
            report.counts["model_parse_refused"] += 1
            run.stop = "bad_output"
            return self._part_failed(chunk, failures, run, report)
        report.counts["calls_notes"] += 1
        run.successes += 1
        run.in_a_row = 0
        run.dropped.update(parsed.dropped)
        run.count_facts(parsed.counts)
        return ChunkRecord(
            level=1,
            index=index,
            first_ordinal=chunk.first_ordinal,
            last_ordinal=chunk.last_ordinal,
            chars=chunk.chars,
            notes_text=parsed.text,
            notes_evidence=parsed.evidence,
            facts=parsed.facts,
            prompt_version=PROMPT_VERSION,
            model=self._settings.judge_model,
            done_at=self._clock(),
            failures=failures,
        )

    def _part_failed(
        self, chunk: Chunk, failures: int, run: _Run, report: EnrichmentReport
    ) -> ChunkRecord:
        """One part's failed notes call: recorded, and the run goes on unless it was the
        second failure in a row (`run.stop` is kept set then)."""
        reason = run.stop or "bad_output"
        run.part_failures += 1
        run.in_a_row += 1
        run.last_failure = reason
        run.stop = reason if run.in_a_row >= 2 else None
        run.part_stop = run.stop is not None
        record = ChunkRecord(
            level=1,
            index=chunk.index,
            first_ordinal=chunk.first_ordinal,
            last_ordinal=chunk.last_ordinal,
            chars=chunk.chars,
            notes_text=None,
            prompt_version=PROMPT_VERSION,
            model=self._settings.judge_model,
            done_at=self._clock(),
            read=False,
            failures=failures + 1,
        )
        report.counts[f"part_{reason}"] += 1
        if record.unreadable:
            report.counts["part_unreadable"] += 1
        return record

    def _synthesis(
        self,
        plan: Plan,
        passages: Sequence[Passage],
        notes: Mapping[int, ChunkRecord],
        digests: Mapping[tuple[int, int], ChunkRecord],
        unreadable: set[int],
        used: set[tuple[int, int]],
        new_chunks: list[ChunkRecord],
        state: _Pass,
        run: _Run,
    ) -> tuple[Summary, tuple[Fact, ...], bool] | None:
        """Digests as needed, then the synthesis; `None` if a call stopped the run.

        EIX-1b D1: a refused summary text is asked for once more under the stricter
        prompt; refused again, the third element is true (`summary_unavailable`).
        """
        outline = outline_of(passages)
        units: tuple[Unit, ...] = ()
        shown: tuple[Shown, ...]
        if plan.tier is Tier.WHOLE:
            read_ordinals = {piece.ordinal for piece in plan.chunks[0].pieces}
            failed_ordinals: set[int] = set()
        else:
            read_ordinals = {
                piece.ordinal for index in notes for piece in plan.chunks[index].pieces
            }
            failed_ordinals = {
                piece.ordinal for index in unreadable for piece in plan.chunks[index].pieces
            }
        inventory = inventory_block(
            plan.parts,
            part_statuses(plan, read_ordinals - failed_ordinals, failed_ordinals),
            inventory_room(plan.chunk_chars),
        )
        if plan.tier is Tier.WHOLE:
            shown = shown_pieces(plan.chunks[0].pieces)
        else:
            units = chunk_units(notes.values())
            level = 1
            # The synthesis prompt (outline, inventory, head and every unit) fits
            # `chunk_chars`, and so does each digest prompt; a level that folds nothing
            # ends the folding.
            room = (
                plan.chunk_chars
                - len(synthesis_notes_head(outline, inventory))
                + len(BLOCK_SEPARATOR)
            )
            digest_room = plan.chunk_chars - len(DIGEST_HEAD) + len(BLOCK_SEPARATOR)
            while units_chars(units) > room and len(units) > 1:
                groups = digest_groups(units, digest_room)
                if len(groups) == len(units):
                    break
                level += 1
                folded: list[Unit] = []
                for position, group in enumerate(groups):
                    covers = tuple(unit.label for unit in group)
                    record = digests.get((level, position))
                    if record is None or record.covers != covers:
                        record = self._digest(level, position, group, state, run)
                        if record is None:
                            return None
                        new_chunks.append(record)
                    used.add((level, position))
                    folded.append(
                        Unit(
                            f"G{level}.{position + 1}",
                            level,
                            position,
                            record.first_ordinal,
                            record.last_ordinal,
                            record.notes_text or "(no digest kept for these parts)",
                            covers,
                        )
                    )
                units = tuple(folded)
            shown = shown_units(units)
        task = "summary_whole" if plan.tier is Tier.WHOLE else "summary_notes"
        user = summary_prompt(plan.tier, outline, shown, units, inventory)
        parsed = self._summary_call(task, user, shown, plan.tier, state, run)
        if parsed is None:
            return None
        unavailable = False
        if parsed.text is None:
            # The text was refused (bounds, assertion, unstorable or empty): once more
            # under the stricter prompt, never a silent empty summary.
            run.telemetry["summary.retried"] += 1
            retried = self._summary_call(f"{task}_strict", user, shown, plan.tier, state, run)
            if retried is None:
                return None
            parsed = retried
            unavailable = parsed.text is None
        # Only the kept answer's facts count (review R01 item 6): a retried answer's
        # first facts are discarded, never admitted.
        run.count_facts(parsed.counts)
        by_label = {item.label: item for item in shown}
        evidence = tuple(
            {
                "label": label,
                "first": by_label[label].first_ordinal,
                "last": by_label[label].last_ordinal,
            }
            for label in parsed.evidence
        )
        if unavailable:
            return Summary(None, "", (), ()), parsed.facts, True
        return Summary(parsed.text, "", evidence, parsed.topics), parsed.facts, False

    def _summary_call(
        self,
        task: str,
        user: str,
        shown: Sequence[Shown],
        tier: Tier,
        state: _Pass,
        run: _Run,
    ) -> ParsedSummary | None:
        """One synthesis call and its parse; `None` when the run stopped."""
        try:
            answer = self._judge(
                SUMMARY_TASK,
                system_prompt(task),
                user,
                summary_schema(tier),
                state,
                run,
            )
            parsed = parse_summary(answer.output, shown, tier, model=self._settings.judge_model)
        except _Stop:
            return None
        except ModelOutputError:
            run.stop = "bad_output"
            return None
        run.successes += 1
        run.dropped.update(parsed.dropped)
        return parsed

    def _digest(
        self, level: int, position: int, group: Sequence[Unit], state: _Pass, run: _Run
    ) -> ChunkRecord | None:
        shown = shown_units(group)
        try:
            answer = self._judge(
                DIGEST_TASK,
                system_prompt("digest"),
                digest_prompt(group),
                DIGEST_SCHEMA,
                state,
                run,
            )
            parsed = parse_digest(answer.output, shown, model=self._settings.judge_model)
        except _Stop:
            return None
        except ModelOutputError:
            run.stop = "bad_output"
            return None
        run.successes += 1
        run.dropped.update(parsed.dropped)
        return ChunkRecord(
            level=level,
            index=position,
            first_ordinal=group[0].first_ordinal,
            last_ordinal=group[-1].last_ordinal,
            chars=sum(len(unit.text) for unit in group),
            notes_text=parsed.text,
            notes_evidence=parsed.evidence,
            covers=tuple(unit.label for unit in group),
            prompt_version=PROMPT_VERSION,
            model=self._settings.judge_model,
            done_at=self._clock(),
        )


#: The resting states a job is reset from when its input or model changes.
_RESTING: Final = (
    JobState.QUEUED,
    JobState.PARTIAL,
    JobState.ENRICHED,
    JobState.SUMMARY_UNAVAILABLE,
)


def _ready(job: ExtractionJob) -> bool:
    """A settled extraction job with staged content, not still staging pages."""
    if job.status not in SETTLED_EXTRACTION:
        return False
    if basis_of(job.status, job.passages) is not ContentBasis.CONTENT:
        return False
    return not (job.status is JobStatus.PARTIAL and pending_pages(job.gaps) > 0)


def _plan(candidate: Candidate) -> dict[str, object]:
    job = candidate.job
    return {
        "project_id": candidate.key[0],
        "drive_id": candidate.drive_id,
        "extractor_id": candidate.key[2],
        "extractor_version": candidate.key[3],
        "status": job.status.value,
        "chunks_done": job.chunks_done,
        "chunks_total": job.chunks_total,
        "priority": "verified" if candidate.verified else "unbound_staging",
        "fresh": candidate.fresh,
    }

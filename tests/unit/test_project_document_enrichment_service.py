"""EIX-1: the enrichment pass over an in-memory queue and a scripted local model.

FAST: no database, no runtime. The fake store keeps the same state the SQL store
does (`tests/database/test_project_document_enrichment.py` drives the real one);
the scripted model answers from the passages it is shown. Synthetic documents
only. Covered: outages, bad output, budgets and resumption, prompt/model and
input changes, dry runs, digests, over-cap documents, and a fact planted in the
last chunk of a long document.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.application.project_document_enrichment import (
    EnrichmentLockedError,
    EnrichmentSettings,
    EnrichmentStore,
    ProjectDocumentEnrichment,
)
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.project_documents.classification import Passage
from my_pa.domain.project_documents.enrichment import (
    ENRICHER_ID,
    ENRICHER_VERSION,
    ChunkRecord,
    EnrichmentKey,
    JobRow,
    JobState,
    ModelState,
    RunResult,
    StoredFact,
    Summary,
    plan_document,
)
from my_pa.domain.project_documents.extraction import JobKey, JobStatus, ObservedFile
from my_pa.domain.project_documents.extraction import JobRow as ExtractionJob

PRINCIPAL: Final = "prn_enrichservice01"
PROJECT: Final = "prj_enrichservice01"
JUDGE: Final = "synthetic-judge:1b"
T0: Final = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
PLANT: Final = "Liquidated damages: $2,500 per calendar day."


def _sha(n: int) -> str:
    return f"{n:064x}"


# --- the fakes --------------------------------------------------------------------------


@dataclass
class _Stored:
    job: JobRow
    chunks: dict[tuple[int, int], ChunkRecord] = field(default_factory=dict)
    facts: tuple[StoredFact, ...] = ()
    summary: Summary | None = None
    coverage_complete: bool = False
    claimed_from: JobState | None = None
    lease_until: datetime | None = None
    dropped: Counter[str] = field(default_factory=Counter)
    #: EIX-1b: the job's telemetry as the SQL store keeps it (counts added).
    telemetry: Counter[str] = field(default_factory=Counter)


class FakeStore:
    """The `EnrichmentStore` in memory, with the SQL store's state rules."""

    def __init__(self) -> None:
        self.observed: list[ObservedFile] = []
        self.extraction: dict[JobKey, ExtractionJob] = {}
        self.texts: dict[JobKey, list[Passage]] = {}
        self.rows: dict[EnrichmentKey, _Stored] = {}
        self.writes = 0

    def add(self, n: int, passages: Sequence[Passage], *, attempt: int = 1) -> EnrichmentKey:
        sha = _sha(n)
        key: JobKey = (PROJECT, sha, "pdf", "pdi-pdf-v1")
        self.observed.append(
            ObservedFile(
                project_id=PROJECT,
                drive_id="drv_synthetic01",
                workspace_id="mcp",
                path=f"Synthetic/doc-{n}.pdf",
                version="v1",
                size=10,
                sha256=sha,
                seen_at=T0,
                verified=True,
                fresh=True,
            )
        )
        self.texts[key] = list(passages)
        self.restage(key, attempt)
        return (*key, ENRICHER_ID, ENRICHER_VERSION)

    def restage(self, key: JobKey, attempt: int) -> None:
        self.extraction[key] = ExtractionJob(
            key=key,
            size=10,
            status=JobStatus.STAGED,
            reason=None,
            next_attempt_at=None,
            attempts=attempt,
            failures=0,
            passages=len(self.texts[key]),
            staged_attempt=attempt,
        )

    # --- the protocol ---

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]:
        found: Counter[str] = Counter()
        for stored in self.rows.values():
            expired = stored.lease_until is not None and stored.lease_until < now
            if stored.job.status is JobState.CLAIMED and expired:
                stored.job = replace(stored.job, status=stored.claimed_from or JobState.QUEUED)
                found["lease_requeued"] += 1
            if stored.job.status is JobState.ENRICHING and expired:
                stored.job = replace(
                    stored.job,
                    status=stored.claimed_from or JobState.QUEUED,
                    failures=stored.job.failures + 1,
                )
                found["lease_expired"] += 1
        return found

    def stable_observations(self, principal_id: str) -> list[ObservedFile]:
        return list(self.observed)

    def extraction_jobs(self, principal_id: str) -> dict[JobKey, ExtractionJob]:
        return dict(self.extraction)

    def jobs(self, principal_id: str) -> dict[EnrichmentKey, JobRow]:
        return {key: stored.job for key, stored in self.rows.items()}

    def passages(self, principal_id: str, key: JobKey) -> list[Passage]:
        return list(self.texts[key])

    def chunks(self, principal_id: str, key: EnrichmentKey) -> list[ChunkRecord]:
        return [self.rows[key].chunks[k] for k in sorted(self.rows[key].chunks)]

    def insert_jobs(
        self, principal_id: str, new: Sequence[tuple[EnrichmentKey, str]], now: datetime
    ) -> int:
        self.writes += 1
        for key, marker in new:
            self.rows.setdefault(key, _Stored(JobRow(key, JobState.QUEUED, marker)))
        return len(new)

    def reset_jobs(
        self,
        principal_id: str,
        changed: Sequence[tuple[EnrichmentKey, str, str, JobState]],
        now: datetime,
    ) -> int:
        self.writes += 1
        for key, marker, _, status in changed:
            self.rows[key] = _Stored(JobRow(key, status, marker))
        return len(changed)

    def claim(
        self,
        principal_id: str,
        keys: Sequence[EnrichmentKey],
        *,
        lease_until: datetime,
        now: datetime,
    ) -> set[EnrichmentKey]:
        self.writes += 1
        found: set[EnrichmentKey] = set()
        for key in keys:
            stored = self.rows[key]
            if stored.job.status in (
                JobState.QUEUED,
                JobState.PARTIAL,
                JobState.ENRICHED,
                JobState.SUMMARY_UNAVAILABLE,
            ):
                stored.claimed_from = stored.job.status
                stored.lease_until = lease_until
                stored.job = replace(stored.job, status=JobState.CLAIMED)
                found.add(key)
        return found

    def start(
        self, principal_id: str, key: EnrichmentKey, *, lease_until: datetime, now: datetime
    ) -> bool:
        stored = self.rows[key]
        if stored.job.status is not JobState.CLAIMED:
            return False
        stored.job = replace(stored.job, status=JobState.ENRICHING)
        return True

    def finish(self, principal_id: str, key: EnrichmentKey, result: RunResult) -> None:
        self.writes += 1
        stored = self.rows[key]
        job = stored.job
        if result.failure:
            stored.job = replace(
                job,
                status=result.status,
                failures=job.failures + 1,
                next_attempt_at=result.next_attempt_at,
            )
            return
        if result.reset_chunks:
            stored.chunks = {}
            stored.facts = ()
            stored.summary = None
            stored.dropped = Counter()
        for record in result.chunks:
            stored.chunks[(record.level, record.index)] = record
        if result.keep_digests is not None:
            stored.chunks = {
                k: v for k, v in stored.chunks.items() if k[0] == 1 or k in result.keep_digests
            }
        if result.facts is not None:
            stored.facts = result.facts
        if result.summary is not None:
            stored.summary = result.summary
        stored.dropped.update(result.dropped)
        stored.telemetry.update(result.telemetry)
        coverage = result.coverage
        stored.job = replace(
            job,
            status=result.status,
            failures=0,
            next_attempt_at=result.next_attempt_at,
            plan_marker=result.plan_marker if coverage is not None else None,
            model_state=result.model_state or ModelState.PENDING,
            model_failures=result.model_failures,
            model_outages=result.model_outages,
            model_next_attempt_at=result.model_next_attempt_at,
            prompt_version=result.prompt_version,
            model=result.model,
            chunks_total=0 if coverage is None else coverage.chunks_total,
            chunks_done=0 if coverage is None else coverage.chunks_done,
            complete=False if coverage is None else coverage.complete,
            synthesized=stored.summary is not None and result.status is JobState.ENRICHED,
        )

    def release(self, principal_id: str, keys: Sequence[EnrichmentKey], now: datetime) -> int:
        for key in keys:
            stored = self.rows[key]
            if stored.job.status is JobState.CLAIMED:
                stored.job = replace(stored.job, status=stored.claimed_from or JobState.QUEUED)
        return len(keys)

    def library_counts(
        self, principal_id: str, project_id: str | None, *, extended: bool = False
    ) -> list[dict[str, object]]:
        counts = Counter(stored.job.status.value for stored in self.rows.values())
        return [{"project_id": PROJECT, "drive_id": "drv_synthetic01", "by_status": counts}]


_LABEL: Final = re.compile(r"^\[([PCG][0-9.]+)\] \(([^)]*)\)$", re.MULTILINE)
_LIQUIDATED: Final = re.compile(r"Liquidated damages: \$2,500 per calendar day")


@dataclass
class ScriptedModel:
    """A `LocalModelPort` answering from what it is shown.

    `mode`: `ok`; `down` (unreachable, the probe agrees); `bad` (no JSON object);
    `junk` (a JSON object outside the schema). `down_after` turns it `down` after
    that many answers.
    """

    mode: str = "ok"
    down_after: int | None = None
    #: The runtime reports it cut the input (it never may: the request sizes it).
    truncated: bool = False
    #: EIX-1b: this many summary answers assert a decision (their text is refused).
    refuse_summaries: int = 0
    calls: list[JudgeRequest] = field(default_factory=list)

    def available(self, *, fresh: bool = False) -> bool:
        return self.mode != "down"

    def embed(self, request: EmbedRequest) -> EmbedResult:  # pragma: no cover - never called
        raise AssertionError

    def judge(self, request: JudgeRequest) -> JudgeResult:
        if self.down_after is not None and len(self.calls) >= self.down_after:
            self.mode = "down"
        self.calls.append(request)
        if self.mode == "down":
            raise LocalModelUnavailable
        if self.mode == "bad":
            raise LocalModelBadOutput
        output: Mapping[str, object] = (
            {"summary": 1} if self.mode == "junk" else self._answer(request)
        )
        return JudgeResult(
            output=output,
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="0.0-synthetic",
            latency_ms=5,
            input_truncated=self.truncated,
        )

    def _answer(self, request: JudgeRequest) -> Mapping[str, object]:
        blocks = _blocks(request.user)
        labels = [label for label, _ in blocks]
        facts: list[dict[str, object]] = []
        for label, text in blocks:
            if _LIQUIDATED.search(text):
                facts.append(
                    {
                        "kind": "amount",
                        "subject": "Liquidated damages",
                        "value": "$2,500",
                        # EIX-1b B3: a rate keeps its printed basis as its unit.
                        "unit": "per calendar day",
                        "date": None,
                        "condition": None,
                        "modality": "stated",
                        "polarity": "affirmed",
                        "quote": "Liquidated damages: $2,500 per calendar day",
                        "evidence": [label],
                    }
                )
        cited = {"text": f"Synthetic notes on {labels[0]}.", "evidence": labels[:3]}
        if request.task == "pdi_document_notes":
            return {"notes": cited, "facts": facts}
        if request.task == "pdi_document_digest":
            return {"notes": cited}
        summary = {"text": "A synthetic document.", "evidence": labels[:2]}
        if self.refuse_summaries > 0:
            self.refuse_summaries -= 1
            summary = {"text": "The document is approved.", "evidence": labels[:2]}
        if "Passages:" in request.user:
            return {"summary": summary, "topics": ["synthetic"], "facts": facts}
        return {"summary": summary, "topics": ["synthetic"]}

    def tasks(self) -> list[str]:
        return [request.task.removeprefix("pdi_document_") for request in self.calls]


def _blocks(user: str) -> list[tuple[str, str]]:
    found = list(_LABEL.finditer(user))
    blocks: list[tuple[str, str]] = []
    for index, match in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(user)
        blocks.append((match.group(1), user[match.end() : end]))
    return blocks


@dataclass
class Clock:
    now: datetime = T0
    seconds: float = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.seconds

    def tick(self, delta: timedelta = timedelta(minutes=1)) -> None:
        self.now += delta


@dataclass
class World:
    store: FakeStore = field(default_factory=FakeStore)
    model: ScriptedModel = field(default_factory=ScriptedModel)
    clock: Clock = field(default_factory=Clock)

    def service(self, **overrides: object) -> ProjectDocumentEnrichment:
        settings = EnrichmentSettings(
            **{"judge_model": JUDGE, "model_call_seconds": 1.0, **overrides}  # type: ignore[arg-type]
        )

        @contextmanager
        def sessions() -> Iterator[EnrichmentStore]:
            yield self.store

        return ProjectDocumentEnrichment(
            sessions=sessions,
            model=self.model,
            settings=settings,
            clock=self.clock,
            monotonic=self.clock.monotonic,
        )

    def run(self, **overrides: object) -> Counter[str]:
        self.clock.tick()
        return self.service(**overrides).run(PRINCIPAL).counts

    def job(self, key: EnrichmentKey) -> JobRow:
        return self.store.rows[key].job

    def stored(self, key: EnrichmentKey) -> _Stored:
        return self.store.rows[key]


def _pages(count: int, size: int = 400, *, plant_last: bool = False) -> list[Passage]:
    passages = []
    for n in range(1, count + 1):
        head = f"PAGE {n}\nSynthetic specification text for page {n}. "
        body = head + "y" * max(0, size - len(head))
        if plant_last and n == count:
            body = body[: size - len(PLANT) - 1] + "\n" + PLANT
        passages.append(Passage(n, f"page {n}", body))
    return passages


# --- the tiers ---------------------------------------------------------------------------


def test_a_short_document_is_summarised_in_one_call() -> None:
    world = World()
    key = world.store.add(1, _pages(3))
    counts = world.run()
    assert counts["enqueued"] == 1 and counts["job_enriched"] == 1
    assert world.model.tasks() == ["summary"]
    job = world.job(key)
    assert (job.status, job.model_state, job.complete) == (
        JobState.ENRICHED,
        ModelState.DONE,
        True,
    )
    summary = world.stored(key).summary
    assert summary is not None and summary.text == "A synthetic document."
    assert summary.scope == "Based on 100% of 3 passages"
    assert [item["label"] for item in summary.evidence] == ["P1", "P2"]
    assert world.run()["due"] == 0


def test_a_long_document_resumes_each_pass_exactly_where_it_stopped() -> None:
    world = World()
    key = world.store.add(1, _pages(10))
    plan = plan_document(_pages(10), 1000)
    assert len(plan.chunks) == 5
    world.run(chunk_chars=1000, max_calls_per_document=2)
    assert world.job(key).status is JobState.PARTIAL
    assert sorted(world.stored(key).chunks) == sorted((1, i) for i in plan.order[:2])
    world.run(chunk_chars=1000, max_calls_per_document=2)
    assert sorted(world.stored(key).chunks) == sorted((1, i) for i in plan.order[:4])
    world.run(chunk_chars=1000, max_calls_per_document=2)
    job = world.job(key)
    assert (job.status, job.complete, job.chunks_done) == (JobState.ENRICHED, True, 5)
    assert world.model.tasks() == ["notes"] * 5 + ["summary"]
    # Every chunk was read once, in the balanced order.
    read = [int(re.findall(r"\[P(\d+)\]", request.user)[0]) for request in world.model.calls[:5]]
    assert read == [plan.chunks[i].first_ordinal for i in plan.order]


def test_a_fact_planted_in_the_last_chunk_is_found() -> None:
    world = World()
    key = world.store.add(1, _pages(40, plant_last=True))
    for _ in range(3):
        world.run(chunk_chars=2000)
    job = world.job(key)
    assert job.complete
    facts = world.stored(key).facts
    assert [(f.fact.subject, f.fact.value) for f in facts] == [("Liquidated damages", "$2,500")]
    (ref,) = facts[0].fact.evidence
    assert ref.passage == 40 and ref.quote == "Liquidated damages: $2,500 per calendar day"
    text = _pages(40, plant_last=True)[-1].text
    assert ref.start is not None and text[ref.start : ref.end] == ref.quote


def test_notes_too_long_for_one_call_are_folded_into_digests() -> None:
    world = World()
    key = world.store.add(1, _pages(12, size=150))
    counts = world.run(chunk_chars=150, max_calls_per_document=40)
    assert counts["job_enriched"] == 1
    tasks = world.model.tasks()
    assert tasks[:12] == ["notes"] * 12 and "digest" in tasks and tasks[-1] == "summary"
    summary = world.stored(key).summary
    assert summary is not None
    assert all(str(item["label"]).startswith("G") for item in summary.evidence)
    digests = [k for k in world.stored(key).chunks if k[0] > 1]
    assert digests


def test_an_over_cap_document_is_summarised_with_a_visible_gap_then_finished() -> None:
    world = World()
    key = world.store.add(1, _pages(8))
    world.run(chunk_chars=900, max_chunks_per_document=2, max_calls_per_document=3)
    job = world.job(key)
    assert (job.status, job.complete, job.chunks_done, job.chunks_total) == (
        JobState.ENRICHED,
        False,
        2,
        4,
    )
    summary = world.stored(key).summary
    assert summary is not None and summary.scope.endswith("2 of 4 parts not yet read")
    world.run(chunk_chars=900, max_chunks_per_document=2, max_calls_per_document=3)
    job = world.job(key)
    assert (job.status, job.complete, job.model_state) == (
        JobState.ENRICHED,
        True,
        ModelState.DONE,
    )
    final = world.stored(key).summary
    assert final is not None and final.scope == "Based on 100% of 8 passages"


# --- budgets ---------------------------------------------------------------------------


def test_the_pass_budgets_bound_documents_and_calls() -> None:
    world = World()
    for n in range(1, 5):
        world.store.add(n, _pages(2))
    counts = world.run(max_documents=3, max_calls=2, max_calls_per_document=1)
    assert counts["due"] == 4
    assert counts["job_enriched"] == 2 and counts["deferred_calls"] == 1
    assert len(world.model.calls) == 2
    assert sum(1 for s in world.store.rows.values() if s.job.status is JobState.QUEUED) == 2


def test_a_call_starts_only_while_the_wall_clock_reserve_remains() -> None:
    world = World()
    world.store.add(1, _pages(2))
    counts = world.run(max_seconds=2.0)  # one call needs 2 x 1 s and a 3 s probe
    assert counts["deferred_deadline"] == 1 and world.model.calls == []


@dataclass
class SlowModel(ScriptedModel):
    """Each answer takes `seconds` of the pass's wall clock."""

    clock: Clock | None = None
    seconds: float = 10.0

    def judge(self, request: JudgeRequest) -> JudgeResult:
        assert self.clock is not None
        self.clock.seconds += self.seconds
        return super().judge(request)


def test_the_wall_clock_reserve_stops_a_document_between_its_calls() -> None:
    clock = Clock()
    world = World(model=SlowModel(clock=clock), clock=clock)
    key = world.store.add(1, _pages(10))
    # Calls start at 0, 10 and 20 s; at 30 s the 5 s reserve no longer fits in 30 s.
    counts = world.run(chunk_chars=1000, max_seconds=30.0)
    assert world.model.tasks() == ["notes"] * 3
    job = world.job(key)
    assert (job.status, job.chunks_done, job.complete) == (JobState.PARTIAL, 3, False)
    assert job.failures == 0 and counts["job_partial"] == 1


def test_a_changed_plan_drops_the_notes_of_the_old_one() -> None:
    world = World()
    key = world.store.add(1, _pages(10))
    world.run(chunk_chars=1000, max_calls_per_document=2)
    assert len(world.stored(key).chunks) == 2
    wider = plan_document(_pages(10), 2000)
    world.run(chunk_chars=2000, max_calls_per_document=2)
    # Both of the wider plan's parts are read afresh: an old note never stands in.
    assert world.model.tasks() == ["notes"] * 4
    stored = world.stored(key).chunks
    assert sorted(stored) == sorted((1, i) for i in wider.order[:2])
    for (_, index), record in stored.items():
        chunk = wider.chunks[index]
        assert (record.first_ordinal, record.last_ordinal) == (
            chunk.first_ordinal,
            chunk.last_ordinal,
        )
    job = world.job(key)
    assert (job.chunks_total, job.chunks_done) == (len(wider.chunks), 2)


def test_a_dry_run_writes_nothing_and_calls_no_model() -> None:
    world = World()
    world.store.add(1, _pages(3))
    report = world.service().run(PRINCIPAL, dry_run=True)
    assert report.counts["enqueued"] == 1 and report.counts["due"] == 1
    assert [item["status"] for item in report.plan] == ["queued"]
    assert world.store.writes == 0 and world.model.calls == []
    assert world.store.rows == {}


def test_the_exclusive_pass_refuses_a_held_lock() -> None:
    world = World()

    @contextmanager
    def held() -> Iterator[bool]:
        yield False

    service = ProjectDocumentEnrichment(
        sessions=world.service()._sessions,
        model=world.model,
        settings=EnrichmentSettings(judge_model=JUDGE),
        lock=held,
    )
    with pytest.raises(EnrichmentLockedError):
        service.run_exclusive(PRINCIPAL)


# --- the model unavailable or wrong -----------------------------------------------------


def test_a_sleeping_model_at_the_start_claims_nothing() -> None:
    world = World(model=ScriptedModel(mode="down"))
    key = world.store.add(1, _pages(3))
    counts = world.run()
    assert counts["model_unavailable"] == 1
    assert world.job(key).status is JobState.QUEUED and world.model.calls == []


def test_an_outage_mid_pass_keeps_the_notes_and_is_not_a_failure() -> None:
    world = World(model=ScriptedModel(down_after=2))
    key = world.store.add(1, _pages(10))
    other = world.store.add(2, _pages(2))
    counts = world.run(chunk_chars=1000)
    job = world.job(key)
    assert (job.status, job.model_state, job.failures, job.model_failures) == (
        JobState.PARTIAL,
        ModelState.RETRY,
        0,
        0,
    )
    assert job.model_outages == 1 and job.model_next_attempt_at is not None
    assert len(world.stored(key).chunks) == 2
    # The outage ends the pass's model work: the next document is not tried.
    assert world.job(other).status is JobState.QUEUED
    assert counts["deferred_outage"] == 1
    # Once the runtime is back and the backoff passed, the job resumes.
    world.model.mode, world.model.down_after = "ok", None
    world.clock.tick(timedelta(hours=1))
    world.run(chunk_chars=1000)
    assert world.job(key).complete


@pytest.mark.parametrize(("mode", "final"), [("junk", "bad_output"), ("bad", "bad_output")])
def test_bad_output_counts_a_failure_and_gives_up_at_the_bound(mode: str, final: str) -> None:
    world = World(model=ScriptedModel(mode=mode))
    key = world.store.add(1, _pages(3))
    states = []
    for _ in range(4):
        world.run()
        states.append((world.job(key).model_state.value, world.job(key).model_failures))
        world.clock.tick(timedelta(days=2))
    assert states[:3] == [("retry", 1), ("retry", 2), (final, 3)]
    assert states[3] == (final, 3)
    assert len(world.model.calls) == 3
    assert world.job(key).failures == 0


def test_an_answer_to_a_cut_input_is_a_failed_call_and_never_kept() -> None:
    world = World(model=ScriptedModel(truncated=True))
    key = world.store.add(1, _pages(3))
    world.run()
    job = world.job(key)
    assert (job.status, job.model_state, job.model_failures) == (
        JobState.QUEUED,
        ModelState.RETRY,
        1,
    )
    assert world.stored(key).summary is None


def test_a_prompt_or_model_change_re_runs_the_document() -> None:
    world = World()
    key = world.store.add(1, _pages(3))
    world.run()
    assert world.job(key).model == JUDGE and world.job(key).complete
    counts = world.run(judge_model="synthetic-judge:2b")
    assert counts["reset_model_changed"] == 1 and counts["job_enriched"] == 1
    assert world.job(key).model == "synthetic-judge:2b"
    # An exhausted job waits for a change, then runs again.
    world.model.mode = "bad"
    world.store.rows[key].job = replace(world.job(key), model="old", complete=False)
    counts = world.run(judge_model="synthetic-judge:2b")
    assert counts["reset_model_changed"] == 1


def test_a_re_staged_document_is_reset_and_nothing_stale_stays() -> None:
    world = World()
    key = world.store.add(1, _pages(10, plant_last=True))
    for _ in range(2):
        world.run(chunk_chars=1000, max_calls_per_document=3)
    assert world.stored(key).chunks
    extraction_key: JobKey = (key[0], key[1], key[2], key[3])
    world.store.texts[extraction_key] = _pages(2)
    world.store.restage(extraction_key, attempt=2)
    counts = world.run(chunk_chars=1000, max_calls_per_document=3)
    assert counts["reset_input_changed"] == 1
    stored = world.stored(key)
    assert stored.job.input_marker == "content:2"
    assert stored.job.complete and stored.facts == ()
    assert all(record.last_ordinal <= 2 for record in stored.chunks.values())


def test_a_document_without_text_is_empty() -> None:
    world = World()
    key = world.store.add(1, [Passage(1, "page 1", "  \n  ")])
    counts = world.run()
    assert counts["job_empty"] == 1
    assert world.job(key).status is JobState.EMPTY and world.model.calls == []


def test_a_document_still_staging_pages_waits() -> None:
    world = World()
    key = world.store.add(1, _pages(3))
    extraction_key: JobKey = (key[0], key[1], key[2], key[3])
    world.store.extraction[extraction_key] = replace(
        world.store.extraction[extraction_key],
        status=JobStatus.PARTIAL,
        gaps=("pages 4-9: pending",),
    )
    counts = world.run()
    assert counts["waiting_extraction"] == 1 and world.store.rows == {}


def test_status_reports_counts_and_budgets() -> None:
    world = World()
    world.store.add(1, _pages(3))
    world.run()
    status = world.service().status(PRINCIPAL)
    assert status["by_status"] == {"enriched": 1}
    budgets = status["budgets"]
    assert isinstance(budgets, dict)
    assert (budgets["enricher_version"], budgets["prompt_version"]) == (
        "pdi-enrich-v1",
        "pdi-enrich-prompt-v2",
    )


# --- one bad part, one bad job, and the prompt bound (review R01) ------------------------


@dataclass
class OneBadPart(ScriptedModel):
    """Every notes call over the part holding `label` is refused (bad output)."""

    label: str = "[P3]"

    def judge(self, request: JudgeRequest) -> JudgeResult:
        if request.task == "pdi_document_notes" and self.label in request.user:
            self.calls.append(request)
            raise LocalModelBadOutput
        return super().judge(request)


def test_one_part_that_always_fails_never_stops_the_rest_of_the_document() -> None:
    world = World(model=OneBadPart())
    key = world.store.add(1, _pages(10))
    plan = plan_document(_pages(10), 1000)
    bad = next(c.index for c in plan.chunks if any(p.label == "P3" for p in c.pieces))
    assert len(plan.chunks) == 5
    counts = world.run(chunk_chars=1000)
    job = world.job(key)
    # The first pass reads every other part; the bad one is recorded failed, once.
    assert (job.status, job.model_state, job.chunks_done) == (
        JobState.PARTIAL,
        ModelState.PENDING,
        4,
    )
    assert counts["part_bad_output"] == 1 and job.model_failures == 0
    record = world.stored(key).chunks[(1, bad)]
    assert (record.read, record.failures, record.notes_text, record.facts) == (
        False,
        1,
        None,
        (),
    )
    # A run whose only call is the failing part read nothing: the document has notes, so
    # this is no failure of the document (the part is bounded), but a retry with backoff,
    # never an immediate retry at every pass.
    world.clock.tick(timedelta(days=5))
    world.run(chunk_chars=1000)
    job = world.job(key)
    assert (job.model_state, job.model_failures) == (ModelState.RETRY, 0)
    assert job.model_next_attempt_at is not None
    for _ in range(5):
        world.clock.tick(timedelta(days=5))
        world.run(chunk_chars=1000)
    job = world.job(key)
    tries = [r for r in world.model.calls if r.task == "pdi_document_notes" and "[P3]" in r.user]
    assert len(tries) == 3  # MAX_PART_FAILURES, then never again
    assert (job.status, job.model_state, job.complete, job.chunks_done) == (
        JobState.ENRICHED,
        ModelState.DONE,
        False,
        4,
    )
    assert world.stored(key).chunks[(1, bad)].unreadable
    summary = world.stored(key).summary
    assert summary is not None and summary.text == "A synthetic document."
    assert summary.scope.endswith("; 1 of 5 parts could not be read")
    assert world.model.tasks().count("summary") == 1
    # Settled: never due again until the input, prompt or model changes.
    assert world.run(chunk_chars=1000)["due"] == 0


def test_a_part_read_at_its_retry_is_read_and_the_document_complete() -> None:
    model = OneBadPart()
    world = World(model=model)
    key = world.store.add(1, _pages(10))
    world.run(chunk_chars=1000)
    model.label = "[never]"
    world.clock.tick(timedelta(days=1))
    world.run(chunk_chars=1000)
    job = world.job(key)
    assert (job.status, job.complete, job.chunks_done) == (JobState.ENRICHED, True, 5)
    summary = world.stored(key).summary
    assert summary is not None and summary.scope == "Based on 100% of 10 passages"


def test_a_model_that_answers_nothing_usable_still_gives_up() -> None:
    world = World(model=OneBadPart(label="[P"))
    key = world.store.add(1, _pages(10))
    states = []
    for _ in range(4):
        counts = world.run(chunk_chars=1000)
        job = world.job(key)
        states.append((job.model_state.value, job.model_failures))
        world.clock.tick(timedelta(days=5))
    # Two failed parts in a row end each run; three runs that read nothing give up.
    assert counts["due"] == 0
    assert states == [("retry", 1), ("retry", 2), ("bad_output", 3), ("bad_output", 3)]
    assert len(world.model.calls) == 6 and world.job(key).chunks_done == 0


class FailingFinish(FakeStore):
    """`finish` raises for the jobs in `refuse` (once each, or always)."""

    def __init__(self, refuse: set[EnrichmentKey], *, always: bool = False) -> None:
        super().__init__()
        self.refuse = refuse
        self.always = always

    def finish(self, principal_id: str, key: EnrichmentKey, result: RunResult) -> None:
        if key in self.refuse:
            if not self.always:
                self.refuse.discard(key)
            raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
        super().finish(principal_id, key, result)


def test_a_job_whose_record_cannot_be_written_never_stops_the_pass() -> None:
    store = FailingFinish(set())
    world = World(store=store)
    first = store.add(1, _pages(3))
    second = store.add(2, _pages(3))
    store.refuse.add(first)
    counts = world.run()
    assert counts["finish_raised"] == 1 and counts["job_enriched"] == 1
    # The first job's run is recorded as its counted failure; it holds no lease.
    job = world.job(first)
    assert (job.status, job.failures) == (JobState.QUEUED, 1)
    assert world.job(second).status is JobState.ENRICHED and world.job(second).complete
    store.always, store.refuse = True, {second}
    world.store.rows[second].job = replace(
        world.job(second), complete=False, model_state=ModelState.PENDING
    )
    assert world.run()["failure_unrecorded"] == 1


def test_every_prompt_fits_chunk_chars_and_a_cut_would_be_reported() -> None:
    passages = [
        Passage(
            n,
            f"Synthetic/very/long/member/path/for/an/archive/file-{n}.txt#page 1",
            "a short passage of text " + str(n),
        )
        for n in range(1, 700)
    ]
    world = World()
    key = world.store.add(1, passages)
    for _ in range(4):
        world.run(chunk_chars=4000, max_calls_per_document=40, max_calls=60)
    assert world.job(key).complete
    assert {"notes", "summary"} <= set(world.model.tasks())
    for request in world.model.calls:
        # The runtime is told the planned bound, never the prompt's own length.
        assert request.max_input_chars == 4000
        assert len(request.user) <= 4000, request.task


@dataclass
class LongNotes(ScriptedModel):
    """Notes and digests as long as the schema allows (700 characters)."""

    def _answer(self, request: JudgeRequest) -> Mapping[str, object]:
        answer = dict(super()._answer(request))
        if request.task in ("pdi_document_notes", "pdi_document_digest"):
            notes = answer["notes"]
            assert isinstance(notes, Mapping)
            answer["notes"] = {**notes, "text": "n" * 700}
        return answer


def test_long_notes_and_a_long_outline_still_fit_every_prompt() -> None:
    passages = [
        Passage(
            n,
            f"page {n}",
            f"SECTION 0{n % 10} {n:02d} 00 - CAST IN PLACE CONCRETE PART {n}\nPART 1 GENERAL\n"
            f"1.1 SUMMARY\nA. Section includes work {n}. " + "text " * 40,
        )
        for n in range(1, 60)
    ]
    world = World(model=LongNotes())
    key = world.store.add(1, passages)
    world.run(chunk_chars=5000, max_calls_per_document=40)
    assert world.job(key).complete
    tasks = world.model.tasks()
    assert "digest" in tasks and tasks[-1] == "summary"
    assert max(len(request.user) for request in world.model.calls) <= 5000


class _BadPages(ScriptedModel):
    """Answers every notes call that shows one of `bad` pages with unusable output."""

    def __init__(self, bad: set[int]) -> None:
        super().__init__()
        self.bad = bad

    def judge(self, request: JudgeRequest) -> JudgeResult:
        if request.task == "pdi_document_notes" and any(
            f"[P{n}]" in request.user for n in self.bad
        ):
            self.calls.append(request)
            raise LocalModelBadOutput("unusable")
        return super().judge(request)


@pytest.mark.parametrize(
    "bad",
    [
        (3,),
        (3, 9, 15),
        (3, 9, 15, 21, 27),
        (3, 9, 15, 21, 27, 33, 39),
        (1, 2, 3, 4, 5, 6, 7, 8, 9, 10),
    ],
    ids=["one", "three_scattered", "five_scattered", "seven_scattered", "ten_adjacent"],
)
def test_failing_parts_of_a_document_with_notes_never_give_up_on_its_summary(
    bad: tuple[int, ...],
) -> None:
    model = _BadPages(set(bad))
    world = World(model=model)
    pages = _pages(60)
    key = world.store.add(1, pages)
    for _ in range(40):
        world.run(chunk_chars=1000)
        world.clock.tick(timedelta(days=5))
        if world.job(key).model_state not in (ModelState.PENDING, ModelState.RETRY):
            break
    job = world.job(key)
    assert job.synthesized and job.model_state is ModelState.DONE
    assert not job.complete
    assert job.chunks_done < job.chunks_total


# --- EIX-1b: the summary retry, summary_unavailable and telemetry ------------------------


def test_a_refused_summary_is_asked_for_once_more_under_the_strict_prompt() -> None:
    world = World(model=ScriptedModel(refuse_summaries=1))
    key = world.store.add(1, _pages(3))
    counts = world.run()
    assert world.model.tasks() == ["summary", "summary"]
    first, second = world.model.calls
    refused = "Your previous summary was refused."
    assert refused not in first.system and refused in second.system
    job = world.job(key)
    assert (job.status, job.complete) == (JobState.ENRICHED, True)
    summary = world.stored(key).summary
    assert summary is not None and summary.text == "A synthetic document."
    assert world.stored(key).telemetry["summary.retried"] == 1
    assert counts["telemetry_summary_retried"] == 1


def test_a_summary_refused_twice_is_summary_unavailable_never_complete() -> None:
    world = World(model=ScriptedModel(refuse_summaries=2))
    key = world.store.add(1, _pages(3))
    counts = world.run()
    assert world.model.tasks() == ["summary", "summary"]
    job = world.job(key)
    assert (job.status, job.complete, job.model_state) == (
        JobState.SUMMARY_UNAVAILABLE,
        False,
        ModelState.DONE,
    )
    summary = world.stored(key).summary
    assert summary is not None and summary.text is None
    assert summary.scope == "Based on 100% of 3 passages; summary unavailable"
    stored = world.stored(key)
    assert stored.dropped["assertion_refused"] == 2
    assert stored.telemetry["summary.unavailable"] == 1
    assert counts["telemetry_summary_unavailable"] == 1
    # Settled: the next pass has nothing due, and makes no call.
    assert world.run()["due"] == 0 and len(world.model.calls) == 2


def test_an_unavailable_summary_is_enriched_again_when_its_input_changes() -> None:
    world = World(model=ScriptedModel(refuse_summaries=2))
    key = world.store.add(1, _pages(3))
    world.run()
    assert world.job(key).status is JobState.SUMMARY_UNAVAILABLE
    world.store.texts[key[:4]] = _pages(4)
    world.store.restage(key[:4], 2)
    world.run()
    job = world.job(key)
    assert (job.status, job.complete) == (JobState.ENRICHED, True)


def test_the_telemetry_counts_admitted_refused_and_downgraded_facts() -> None:
    world = World()
    key = world.store.add(1, _pages(2, plant_last=True))
    world.run()
    telemetry = world.stored(key).telemetry
    assert telemetry["facts.admitted"] == 1
    assert telemetry["quality.high"] == 2
    # Every count is a non-negative integer; no content is kept in telemetry.
    assert all(isinstance(v, int) and v >= 0 for v in telemetry.values())
    assert all(k.split(".")[0] in {"facts", "quality", "parts", "summary"} for k in telemetry)


def test_an_ocr_amount_stays_in_its_notes_and_is_never_a_served_fact() -> None:
    world = World()
    passages = [replace(p, method="ocr_tesseract_v1") for p in _pages(40, plant_last=True)]
    key = world.store.add(1, passages)
    for _ in range(3):
        world.run(chunk_chars=2000)
    stored = world.stored(key)
    assert stored.job.complete and stored.facts == ()
    kept = [fact for record in stored.chunks.values() for fact in record.facts]
    assert [(f.value, f.withheld) for f in kept] == [("$2,500", "ocr_unverified")]
    assert stored.telemetry["facts.withheld.ocr_unverified"] == 1


def test_a_summary_refused_twice_beside_an_unreadable_part_says_so_in_the_scope() -> None:
    # Review R01 item 5: an unreadable part never hides the unavailable summary.
    world = World(model=OneBadPart(refuse_summaries=2))
    key = world.store.add(1, _pages(10))
    for _ in range(8):
        world.run(chunk_chars=1000)
        world.clock.tick(timedelta(days=5))
    job = world.job(key)
    assert (job.status, job.complete) == (JobState.SUMMARY_UNAVAILABLE, False)
    summary = world.stored(key).summary
    assert summary is not None and summary.text is None
    assert summary.scope.endswith("; 1 of 5 parts could not be read; summary unavailable")


def test_a_retried_summary_counts_only_the_kept_answers_facts() -> None:
    # Review R01 item 6: the first answer's facts are discarded, never counted admitted.
    world = World(model=ScriptedModel(refuse_summaries=1))
    key = world.store.add(1, _pages(2, plant_last=True))
    world.run()
    assert world.model.tasks() == ["summary", "summary"]
    stored = world.stored(key)
    assert len(stored.facts) == 1
    assert stored.telemetry["facts.admitted"] == 1

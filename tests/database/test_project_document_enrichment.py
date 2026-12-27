"""EIX-1: durable document enrichment against a live server (PDI 7b).

The `database` tier, on a disposable head-migrated clone: the WP-PDI-10 world
(a real admission, a synthetic mirror, the real mirror and extraction passes)
and then the real enrichment pass through `SqlProjectDocumentEnrichmentStore`,
with a scripted local-model port in place of a runtime. Every name, id, path and
byte is SYNTHETIC.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select, update

from my_pa.application.project_document_enrichment import (
    EnrichmentLockedError,
    EnrichmentSettings,
    ProjectDocumentEnrichment,
)
from my_pa.bootstrap.project_document_enrichment import (
    PDI_ENRICHMENT_LOCK_KEY,
    enrichment_sessions,
)
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.project_documents.classification import Evidence
from my_pa.domain.project_documents.enrichment import (
    ChunkRecord,
    Coverage,
    EnrichmentKey,
    Fact,
    FactKind,
    JobState,
    Modality,
    ModelState,
    Polarity,
    RunResult,
    StoredFact,
    Summary,
    Tier,
)
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.project_document_enrichment import (
    SqlProjectDocumentEnrichmentStore,
)
from my_pa.infrastructure.persistence.tables import (
    pdi_enrichment_chunks,
    pdi_enrichment_facts,
    pdi_enrichment_jobs,
    project_document_classification_jobs,
    project_document_enrichment_rows,
    project_document_extraction_jobs,
    project_document_extraction_passages,
)
from tests.database.test_project_document_extraction import XWorld
from tests.database.test_project_document_extraction import (
    xworld as xworld,
)
from tests.database.test_project_documents import PRINCIPAL

pytestmark = pytest.mark.database

JUDGE: Final = "synthetic-judge:1b"
_LABEL: Final = re.compile(r"^\[([PCG][0-9.]+)\] \(", re.MULTILINE)


@dataclass
class ScriptedModel:
    """A `LocalModelPort` citing the labels it is shown: `ok` or `down`."""

    mode: str = "ok"
    calls: list[JudgeRequest] = field(default_factory=list)

    def available(self, *, fresh: bool = False) -> bool:
        return self.mode != "down"

    def embed(self, request: EmbedRequest) -> EmbedResult:  # pragma: no cover - never called
        raise AssertionError

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.calls.append(request)
        if self.mode == "down":
            raise LocalModelUnavailable
        labels = _LABEL.findall(request.user)
        cited = {"text": f"Synthetic notes on {labels[0]}.", "evidence": labels[:2]}
        output: Mapping[str, object]
        if request.task == "pdi_document_notes":
            output = {"notes": cited, "facts": []}
        elif request.task == "pdi_document_digest":
            output = {"notes": cited}
        elif "Passages:" in request.user:
            output = {"summary": cited, "topics": ["synthetic"], "facts": []}
        else:
            output = {"summary": cited, "topics": ["synthetic"]}
        return JudgeResult(
            output=output,
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="0.0-synthetic",
            latency_ms=5,
            input_truncated=False,
        )


@dataclass
class EWorld:
    x: XWorld
    model: ScriptedModel = field(default_factory=ScriptedModel)

    @property
    def engine(self) -> Engine:
        return self.x.engine

    def service(self, **overrides: Any) -> ProjectDocumentEnrichment:  # noqa: ANN401
        settings = EnrichmentSettings(
            **{"judge_model": JUDGE, "model_call_seconds": 1.0, **overrides}
        )
        return ProjectDocumentEnrichment(
            sessions=enrichment_sessions(self.engine),
            model=self.model,
            settings=settings,
            clock=self.x.world.clock,
            lock=lambda: single_flight(self.engine, key=PDI_ENRICHMENT_LOCK_KEY),
        )

    def run(self, **overrides: Any) -> dict[str, int]:  # noqa: ANN401
        self.x.world.clock.tick()
        return dict(self.service(**overrides).run(PRINCIPAL).counts)

    def jobs(self) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(pdi_enrichment_jobs).order_by(
                    pdi_enrichment_jobs.c.extractor_id, pdi_enrichment_jobs.c.sha256
                )
            ).all()
        return [dict(row._mapping) for row in rows]

    def count(self, table: Any) -> int:  # noqa: ANN401
        with self.engine.connect() as connection:
            return int(connection.execute(select(func.count()).select_from(table)).scalar_one())


@pytest.fixture
def eworld(xworld: XWorld) -> Iterator[EWorld]:
    xworld.run()
    yield EWorld(xworld)


def _content_jobs(eworld: EWorld) -> int:
    with eworld.engine.connect() as connection:
        rows = connection.execute(
            select(
                project_document_extraction_jobs.c.status,
                project_document_extraction_jobs.c.passages,
            )
        ).all()
    return sum(
        1
        for row in rows
        if row.status in ("staged", "partial", "failed", "deferred") and row.passages > 0
    )


def test_one_pass_enriches_every_staged_document_and_writes_nothing_else(
    eworld: EWorld,
) -> None:
    legacy = eworld.count(project_document_enrichment_rows)
    classified = eworld.count(project_document_classification_jobs)
    counts = eworld.run()
    jobs = eworld.jobs()
    assert jobs, "the synthetic world stages content"
    assert counts["enqueued"] == len(jobs) <= _content_jobs(eworld)
    for job in jobs:
        assert job["status"] == "enriched", job["extractor_id"]
        assert job["model_state"] == "done" and job["complete"] is True
        assert job["summary_text"] and job["summary_scope"].startswith("Based on 100% of ")
        assert job["chars_read"] == job["chars_total"] > 0
        assert job["passages_read"] == job["passages_total"] > 0
        assert job["summary_evidence"] and job["topics"] == ["synthetic"]
        assert (job["prompt_version"], job["model_name"]) == ("pdi-enrich-prompt-v2", JUDGE)
        assert job["lease_until"] is None and job["claimed_from"] is None
    assert eworld.count(project_document_enrichment_rows) == legacy
    assert eworld.count(project_document_classification_jobs) == classified
    # Unchanged bytes are enriched once: the next pass enqueues and calls nothing.
    calls = len(eworld.model.calls)
    again = eworld.run()
    assert again.get("enqueued", 0) == 0 and again.get("due", 0) == 0
    assert len(eworld.model.calls) == calls


def test_enqueue_is_idempotent_and_a_dry_run_writes_nothing(eworld: EWorld) -> None:
    report = eworld.service().run(PRINCIPAL, dry_run=True)
    assert report.counts["enqueued"] > 0 and report.plan
    assert eworld.count(pdi_enrichment_jobs) == 0 and eworld.model.calls == []
    service = eworld.service()
    with enrichment_sessions(eworld.engine)() as store:
        jobs = store.jobs(PRINCIPAL)
    assert jobs == {}
    eworld.run(max_documents=1)
    first = eworld.count(pdi_enrichment_jobs)
    with enrichment_sessions(eworld.engine)() as store:
        keys = list(store.jobs(PRINCIPAL))
        assert store.insert_jobs(PRINCIPAL, [(keys[0], "content:1")], eworld.x.world.clock()) == 0
    assert eworld.count(pdi_enrichment_jobs) == first
    assert service.status(PRINCIPAL)["by_status"]


def _lengthen_the_report(eworld: EWorld, extra: int) -> tuple[str, str]:
    """Append `extra` synthetic pages of staged text to the staged PDF report."""
    passages = project_document_extraction_passages
    with eworld.engine.begin() as connection:
        last = connection.execute(
            select(passages)
            .where(passages.c.extractor_id == "pdf")
            .order_by(passages.c.ordinal.desc())
            .limit(1)
        ).one()
        for offset in range(1, extra + 1):
            body = f"Synthetic section {offset}: the panel schedule lists breaker {offset}. " * 2
            connection.execute(
                passages.insert().values(
                    {
                        **{k: v for k, v in last._mapping.items() if k != "search_vector"},
                        "ordinal": last.ordinal + offset,
                        "locator": f"page {100 + offset}",
                        "text": body,
                        "char_count": len(body),
                        "char_start": 0,
                    }
                )
            )
    return last.sha256, last.extractor_id


def test_a_long_document_is_read_across_passes_and_its_chunks_persist(eworld: EWorld) -> None:
    sha, extractor = _lengthen_the_report(eworld, 12)
    budgets = {"chunk_chars": 300, "max_calls_per_document": 1, "max_calls": 500}
    eworld.run(**budgets)
    [job] = [j for j in eworld.jobs() if (j["sha256"], j["extractor_id"]) == (sha, extractor)]
    assert job["status"] == "partial"
    assert job["chunks_done"] == 1 < job["chunks_total"] and not job["complete"]
    assert job["model_state"] == "pending" and job["plan_marker"]
    for _ in range(job["chunks_total"] + 3):
        eworld.run(**budgets)
    done = {(j["extractor_id"], j["sha256"]): j for j in eworld.jobs()}
    final = done[(job["extractor_id"], job["sha256"])]
    assert final["complete"] and final["chunks_done"] == final["chunks_total"]
    assert final["summary_scope"] == f"Based on 100% of {final['passages_total']} passages"
    with eworld.engine.connect() as connection:
        notes = connection.execute(
            select(func.count())
            .select_from(pdi_enrichment_chunks)
            .where(
                pdi_enrichment_chunks.c.sha256 == job["sha256"],
                pdi_enrichment_chunks.c.level == 1,
            )
        ).scalar_one()
    assert notes == final["chunks_total"]


def test_an_outage_keeps_the_work_and_is_not_a_failure(eworld: EWorld) -> None:
    eworld.model.mode = "down"
    counts = eworld.run()
    assert counts["model_unavailable"] == 1
    assert all(job["status"] == "queued" for job in eworld.jobs())
    assert all(job["failures"] == 0 for job in eworld.jobs())


def test_an_expired_lease_is_recovered_and_counted(eworld: EWorld) -> None:
    eworld.run(max_documents=1, max_calls=1, max_calls_per_document=1)
    clock = eworld.x.world.clock
    with eworld.engine.begin() as connection:
        connection.execute(
            update(pdi_enrichment_jobs)
            .where(pdi_enrichment_jobs.c.status == "queued")
            .values(
                status="enriching",
                claimed_from="queued",
                lease_until=clock() - timedelta(minutes=1),
            )
        )
    stuck = sum(1 for job in eworld.jobs() if job["status"] == "enriching")
    assert stuck
    with enrichment_sessions(eworld.engine)() as store:
        recovered = store.recover_leases(PRINCIPAL, clock())
    assert recovered["lease_expired"] == stuck
    for job in eworld.jobs():
        assert job["status"] != "enriching" and job["lease_until"] is None
    failed = [job for job in eworld.jobs() if job["failures"] == 1]
    assert len(failed) == stuck and all(job["next_attempt_at"] for job in failed)


def test_the_lock_refuses_a_second_pass(eworld: EWorld) -> None:
    with single_flight(eworld.engine, key=PDI_ENRICHMENT_LOCK_KEY) as held:
        assert held
        with pytest.raises(EnrichmentLockedError):
            eworld.service().run_exclusive(PRINCIPAL)


def test_a_restaged_extraction_resets_its_enrichment(eworld: EWorld) -> None:
    eworld.run()
    job = eworld.jobs()[0]
    extraction = project_document_extraction_jobs
    with eworld.engine.begin() as connection:
        connection.execute(
            update(extraction)
            .where(
                extraction.c.sha256 == job["sha256"],
                extraction.c.extractor_id == job["extractor_id"],
            )
            .values(
                attempts=extraction.c.attempts + 7, staged_attempt=extraction.c.staged_attempt + 7
            )
        )
    counts = eworld.run()
    assert counts["reset_input_changed"] == 1
    again = {(j["extractor_id"], j["sha256"]): j for j in eworld.jobs()}
    rebuilt = again[(job["extractor_id"], job["sha256"])]
    assert rebuilt["input_marker"] != job["input_marker"]
    assert rebuilt["status"] == "enriched" and rebuilt["complete"]


def test_the_store_round_trips_a_run(eworld: EWorld) -> None:
    eworld.run(max_documents=1, max_calls=1, max_calls_per_document=1)
    with eworld.engine.begin() as connection:
        store = SqlProjectDocumentEnrichmentStore(connection)
        assert isinstance(store, SqlProjectDocumentEnrichmentStore)
        key = next(iter(store.jobs(PRINCIPAL)))
    clock = eworld.x.world.clock
    clock.tick()
    now = clock()
    evidence = (Evidence(passage=1, locator="page 1", start=0, end=4, quote="$1.0"),)
    fact = Fact(
        FactKind.AMOUNT,
        "Contract sum",
        "$1.0",
        "USD",
        None,
        None,
        Modality.STATED,
        Polarity.AFFIRMED,
        evidence,
        JUDGE,
        "pdi-enrich-prompt-v1",
    )
    record = ChunkRecord(
        1, 0, 1, 1, 4, "Notes.", ("P1",), (fact,), (), "pdi-enrich-prompt-v1", JUDGE, now
    )
    digest = ChunkRecord(
        2, 0, 1, 1, 4, "Digest.", ("C1",), (), ("C1",), "pdi-enrich-prompt-v1", JUDGE, now
    )
    coverage = Coverage(Tier.HIERARCHICAL, 4, 4, 1, 1, 1, 1, 1, 1, True)
    result = RunResult(
        status=JobState.ENRICHED,
        reason=None,
        model_state=ModelState.DONE,
        model_failures=0,
        model_outages=0,
        model_next_attempt_at=None,
        failure=False,
        next_attempt_at=None,
        prompt_version="pdi-enrich-prompt-v1",
        model=JUDGE,
        runtime_version="0.0-synthetic",
        plan_marker="hierarchical:1:abc",
        coverage=coverage,
        reset_chunks=True,
        chunks=(record, digest),
        keep_digests=frozenset(),
        facts=(StoredFact("f" * 32, fact, None),),
        summary=Summary(
            "A summary.",
            "Based on 100% of 1 passage",
            ({"label": "C1", "first": 1, "last": 1},),
            ("synthetic",),
        ),
        dropped={"unshown_ref": 2},
        calls=2,
        model_ms=10,
        started_at=now,
        finished_at=now,
    )

    def content_at() -> Any:  # noqa: ANN401
        return next(
            j["content_at"]
            for j in eworld.jobs()
            if j["sha256"] == key[1] and j["extractor_id"] == key[2]
        )

    before = content_at()
    with eworld.engine.begin() as connection:
        store = SqlProjectDocumentEnrichmentStore(connection)
        assert store.claim(PRINCIPAL, [key], lease_until=now + timedelta(hours=1), now=now)
        assert store.start(PRINCIPAL, key, lease_until=now + timedelta(hours=1), now=now)
    # A claim and a start change no served content.
    assert content_at() == before < now
    with eworld.engine.begin() as connection:
        store = SqlProjectDocumentEnrichmentStore(connection)
        store.finish(PRINCIPAL, key, result)
    assert content_at() == now
    with eworld.engine.begin() as connection:
        store = SqlProjectDocumentEnrichmentStore(connection)
        job = store.jobs(PRINCIPAL)[key]
        chunks = store.chunks(PRINCIPAL, key)
        assert isinstance(store, SqlProjectDocumentEnrichmentStore)
        facts = store.facts(PRINCIPAL, key)
    assert (job.status, job.model_state, job.complete, job.synthesized) == (
        JobState.ENRICHED,
        ModelState.DONE,
        True,
        True,
    )
    # The digest was not kept by the synthesis: only the chunk's notes remain.
    assert chunks == [record]
    assert chunks[0].facts == (fact,)
    assert [(f["fact_id"], f["value"], f["evidence"][0]["quote"]) for f in facts] == [
        ("f" * 32, "$1.0", "$1.0")
    ]
    row = next(j for j in eworld.jobs() if j["sha256"] == key[1] and j["extractor_id"] == key[2])
    assert row["dropped"] == {"unshown_ref": 2} and row["model_calls"] >= 2
    assert row["summary_evidence"] == [{"label": "C1", "first": 1, "last": 1}]


def test_status_counts_every_library_file(eworld: EWorld) -> None:
    before = eworld.service().status(PRINCIPAL)
    assert before["by_status"].get("not_enqueued", 0) > 0  # type: ignore[union-attr]
    eworld.run()
    after = eworld.service().status(PRINCIPAL)
    by_status = after["by_status"]
    assert isinstance(by_status, dict)
    # Every file whose bytes were enqueued counts under its job (copies count each).
    assert by_status.get("enriched", 0) >= len(eworld.jobs())
    assert after["by_coverage"] == {"complete": by_status["enriched"]}
    assert after["by_model_state"] == {"done": by_status["enriched"]}


# --- review R01: one bad answer, part or record never stops the pass -------------------


@dataclass
class _Unstorable(ScriptedModel):
    """The first synthesis answer carries text PostgreSQL cannot store."""

    char: str = "\x00"
    hits: int = 0

    def judge(self, request: JudgeRequest) -> JudgeResult:
        answer = super().judge(request)
        output = dict(answer.output)
        if "summary" in output and not self.hits:
            self.hits = 1
            summary = output["summary"]
            assert isinstance(summary, Mapping)
            output["summary"] = {**summary, "text": f"bad{self.char}text"}
            output["topics"] = [f"topic{self.char}", "synthetic"]
            return JudgeResult(
                output=output,
                model=answer.model,
                prompt_version=answer.prompt_version,
                runtime_version=answer.runtime_version,
                latency_ms=answer.latency_ms,
                input_truncated=False,
            )
        return answer


def _resting(eworld: EWorld) -> None:
    for job in eworld.jobs():
        assert job["status"] not in ("claimed", "enriching"), job["extractor_id"]
        assert job["lease_until"] is None and job["claimed_from"] is None


@pytest.mark.parametrize("char", ["\x00", "\ud800"])
def test_an_answer_with_text_postgresql_cannot_store_never_stops_the_pass(
    eworld: EWorld, char: str
) -> None:
    eworld.model = _Unstorable(char=char)
    counts = eworld.run()
    _resting(eworld)
    jobs = eworld.jobs()
    assert counts["model_dropped_unstorable_text"] == 2
    assert all(job["status"] == "enriched" and job["complete"] for job in jobs)
    # EIX-1b D1: the refused text is asked for once more and the retry is stored.
    assert all(job["summary_text"] for job in jobs)
    [bad] = [job for job in jobs if job["telemetry"].get("summary.retried")]
    assert bad["summary_scope"].startswith("Based on 100% of ") and bad["topics"] == ["synthetic"]
    assert bad["dropped"] == {"unstorable_text": 2}


def test_a_record_postgresql_refuses_is_one_job_s_failure_and_the_pass_goes_on(
    eworld: EWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = SqlProjectDocumentEnrichmentStore._replace_facts
    refused: list[str] = []

    def refuse_once(
        self: SqlProjectDocumentEnrichmentStore,
        principal_id: str,
        key: EnrichmentKey,
        result: RunResult,
    ) -> None:
        if not refused:
            refused.append(key[1])
            # A real server-side error: the run's transaction is aborted and rolled back.
            self._connection.execute(select(func.sqrt(-1)))
        original(self, principal_id, key, result)

    monkeypatch.setattr(SqlProjectDocumentEnrichmentStore, "_replace_facts", refuse_once)
    counts = eworld.run()
    assert counts["finish_raised"] == 1 and refused
    _resting(eworld)
    jobs = eworld.jobs()
    [failed] = [job for job in jobs if job["sha256"] == refused[0] and job["failures"]]
    assert failed["status"] == "queued" and failed["failures"] == 1
    assert failed["summary_text"] is None and failed["next_attempt_at"] is not None
    others = [job for job in jobs if job is not failed]
    assert others and all(job["status"] == "enriched" for job in others)
    with eworld.engine.connect() as connection:
        kept = connection.execute(
            select(func.count())
            .select_from(pdi_enrichment_facts)
            .where(pdi_enrichment_facts.c.sha256 == refused[0])
        ).scalar_one()
    assert kept == 0  # nothing of the refused run was kept


@dataclass
class _BadSecondPassage(ScriptedModel):
    """Every notes call showing passage 2 (or one of its parts) is refused."""

    def judge(self, request: JudgeRequest) -> JudgeResult:
        shown = ("[P2]" in request.user) or ("[P2.1]" in request.user)
        if request.task == "pdi_document_notes" and shown:
            self.calls.append(request)
            raise LocalModelBadOutput
        return super().judge(request)


def test_an_unreadable_part_is_stored_shown_and_never_complete(eworld: EWorld) -> None:
    sha, extractor = _lengthen_the_report(eworld, 6)
    eworld.model = _BadSecondPassage()
    budgets = {"chunk_chars": 300, "max_calls": 500, "max_calls_per_document": 40}
    for _ in range(4):
        eworld.run(**budgets)
        eworld.x.world.clock.tick(5 * 24 * 3600)
    _resting(eworld)
    [job] = [j for j in eworld.jobs() if (j["sha256"], j["extractor_id"]) == (sha, extractor)]
    assert (job["status"], job["model_state"], job["complete"]) == ("enriched", "done", False)
    assert job["chunks_failed"] == 1 and job["chunks_done"] == job["chunks_total"] - 1
    assert job["summary_scope"].endswith(f"; 1 of {job['chunks_total']} parts could not be read")
    with eworld.engine.connect() as connection:
        failed = connection.execute(
            select(pdi_enrichment_chunks).where(
                pdi_enrichment_chunks.c.sha256 == sha,
                pdi_enrichment_chunks.c.extractor_id == extractor,
                pdi_enrichment_chunks.c.read.is_(False),
            )
        ).all()
    [row] = failed
    assert (row.failures, row.notes_text, row.facts, row.notes_evidence) == (3, None, [], [])


# --- EIX-1b: summary_unavailable and telemetry, through the real store -------------------


class _RefusedSummary(ScriptedModel):
    """Every summary answer asserts a decision: its text is refused, twice."""

    def judge(self, request: JudgeRequest) -> JudgeResult:
        result = super().judge(request)
        if request.task in ("pdi_document_notes", "pdi_document_digest"):
            return result
        output = dict(result.output)
        output["summary"] = {"text": "The document is approved.", "evidence": ["P1"]}
        return replace(result, output=output)


def test_a_summary_refused_twice_rests_summary_unavailable_with_its_telemetry(
    eworld: EWorld,
) -> None:
    eworld.model = _RefusedSummary()
    eworld.run(max_calls=500, max_documents=100)
    jobs = eworld.jobs()
    assert jobs
    for job in jobs:
        assert (job["status"], job["model_state"], job["complete"]) == (
            "summary_unavailable",
            "done",
            False,
        ), job["extractor_id"]
        assert job["summary_text"] is None and job["reason"] == "summary_unavailable"
        assert job["summary_scope"].endswith("; summary unavailable")
        assert job["dropped"]["assertion_refused"] >= 2
        telemetry = job["telemetry"]
        assert telemetry["summary.retried"] == 1 and telemetry["summary.unavailable"] == 1
        assert sum(v for k, v in telemetry.items() if k.startswith("quality.")) >= 1
    # Settled: the next pass has nothing due and makes no call.
    calls = len(eworld.model.calls)
    again = eworld.run()
    assert again.get("due", 0) == 0 and len(eworld.model.calls) == calls


def test_telemetry_accumulates_counts_and_replaces_snapshots(eworld: EWorld) -> None:
    sha, extractor = _lengthen_the_report(eworld, 6)
    budgets = {"chunk_chars": 300, "max_calls": 500, "max_calls_per_document": 2}
    eworld.run(**budgets)
    [first] = [j for j in eworld.jobs() if (j["sha256"], j["extractor_id"]) == (sha, extractor)]
    assert first["status"] == "partial"
    bands = {k: v for k, v in first["telemetry"].items() if k.startswith("quality.")}
    assert bands and all(isinstance(v, int) for v in first["telemetry"].values())
    for _ in range(6):
        eworld.run(**budgets)
    [last] = [j for j in eworld.jobs() if (j["sha256"], j["extractor_id"]) == (sha, extractor)]
    assert last["status"] == "enriched"
    # A snapshot (passages per band) is replaced, never added across passes.
    assert {k: v for k, v in last["telemetry"].items() if k.startswith("quality.")} == bands

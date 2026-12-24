"""WP-PDI-11: durable native classification against a live server (PDI-PLAT-22).

The `database` tier, on a disposable head-migrated clone: the WP-PDI-10 world
(a real admission, a synthetic mirror, the real mirror and extraction passes)
and then the real classification pass through
`SqlProjectDocumentClassificationStore`, with a scripted local-model port in
place of a runtime. Every name, id, path and byte is SYNTHETIC.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select, text, update

from my_pa.application import project_document_classification as service_module
from my_pa.application.project_document_classification import (
    ClassificationLockedError,
    ClassificationSettings,
    ProjectDocumentClassification,
)
from my_pa.application.project_document_reads import (
    CoverageRequest,
    ProjectDocumentReads,
    ReadRequest,
)
from my_pa.bootstrap.project_document_classification import (
    PDI_CLASSIFICATION_LOCK_KEY,
    classification_sessions,
)
from my_pa.contracts.local_model import (
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.project_document_classification import (
    SqlProjectDocumentClassificationReads,
)
from my_pa.infrastructure.persistence.project_document_mirror import (
    SqlProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    project_document_classification_attempts,
    project_document_classification_jobs,
    project_document_classification_values,
    project_document_enrichment_rows,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_mirror_bindings,
)
from tests.database.test_project_document_extraction import XWorld
from tests.database.test_project_document_extraction import (
    xworld as xworld,
)
from tests.database.test_project_document_mirror import TEAM as TEAM_DRIVE
from tests.database.test_project_document_mirror import g
from tests.database.test_project_documents import PRINCIPAL
from tests.pdi_publication_samples import Enrichment

pytestmark = pytest.mark.database

JUDGE: Final = "synthetic-judge:1b"


@dataclass
class ScriptedModel:
    """A `LocalModelPort` that answers from a script: `ok`, `down`, `flaky`, `bad`, `junk`."""

    mode: str = "ok"
    calls: list[JudgeRequest] = field(default_factory=list)
    probes: int = 0

    def available(self, *, fresh: bool = False) -> bool:
        self.probes += 1
        return self.mode not in ("down",)

    def embed(self, request: object) -> object:  # pragma: no cover - never called
        raise AssertionError

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.calls.append(request)
        if self.mode in ("down", "flaky"):
            raise LocalModelUnavailable
        if self.mode == "bad":
            raise LocalModelBadOutput
        if self.mode == "boom":
            raise RuntimeError("an adapter fault")
        output: Mapping[str, object]
        if self.mode == "junk":
            output = {"doc_type": "Proposal"}
        else:
            evidenced = "sheet pile" in request.user
            label = ["P1"] if evidenced else []
            output = {
                "doc_type": {"value": "Proposal", "evidence": label, "confidence": "high"},
                "csi_division": {"value": None, "evidence": [], "confidence": "low"},
                "vendor": {"value": None, "evidence": [], "confidence": "low"},
                "roles": [],
                "identifiers": [],
                "keywords": [{"value": "sheet pile", "evidence": label}],
                # Cites a label it was never shown: refused, never stored.
                "summary": {"text": "A synthetic sheet pile proposal.", "evidence": ["P99"]},
            }
        return JudgeResult(
            output=output,
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="0.0-synthetic",
            latency_ms=5,
            input_truncated=False,
        )


@dataclass
class CWorld:
    x: XWorld
    model: ScriptedModel = field(default_factory=ScriptedModel)

    @property
    def engine(self) -> Engine:
        return self.x.engine

    def service(self, *, model: bool = False, **overrides: Any) -> ProjectDocumentClassification:  # noqa: ANN401
        settings = ClassificationSettings(
            model_enabled=model, **{"judge_model": JUDGE, "model_call_seconds": 1.0, **overrides}
        )
        return ProjectDocumentClassification(
            sessions=classification_sessions(self.engine),
            model=self.model,  # the port is wired; only the switch gates it
            settings=settings,
            clock=self.x.world.clock,
            lock=lambda: single_flight(self.engine, key=PDI_CLASSIFICATION_LOCK_KEY),
        )

    def run(self, *, model: bool = False, **overrides: Any) -> dict[str, int]:  # noqa: ANN401
        self.x.world.clock.tick()
        return dict(self.service(model=model, **overrides).run(PRINCIPAL).counts)

    def jobs(self) -> dict[tuple[str, str], dict[str, Any]]:
        """`(extractor, sha prefix) -> the job's columns` (current classifier only)."""
        table = project_document_classification_jobs
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(table).where(table.c.classifier_version == service_module.CLASSIFIER_VERSION)
            ).all()
        return {(row.extractor_id, row.sha256[:8]): dict(row._mapping) for row in rows}

    def by_extractor(self) -> dict[str, list[tuple[str, str | None, str | None, str | None]]]:
        found: dict[str, list[tuple[str, str | None, str | None, str | None]]] = {}
        for (extractor, _), job in self.jobs().items():
            found.setdefault(extractor, []).append(
                (
                    job["status"],
                    job["content_basis"],
                    job["classification_status"],
                    job["model_state"],
                )
            )
        return {key: sorted(value) for key, value in found.items()}

    def values(self, **where: str) -> list[dict[str, Any]]:
        table = project_document_classification_values
        query = select(table).order_by(table.c.sha256, table.c.ordinal)
        for name, value in where.items():
            query = query.where(table.c[name] == value)
        with self.engine.connect() as connection:
            return [dict(row._mapping) for row in connection.execute(query).all()]

    def count(self, table: Any) -> int:  # noqa: ANN401
        with self.engine.connect() as connection:
            return int(connection.execute(select(func.count()).select_from(table)).scalar_one())


@pytest.fixture
def cworld(xworld: XWorld) -> Iterator[CWorld]:
    xworld.run()
    yield CWorld(xworld)


# --- deterministic classification ------------------------------------------------------


def test_one_pass_classifies_every_settled_version_and_never_content_classifies_no_content(
    cworld: CWorld,
) -> None:
    legacy_before = cworld.count(project_document_enrichment_rows)
    counts = cworld.run()
    states = cworld.by_extractor()
    # Staged text: content-classified (or unresolved when no rule fires).
    for extractor in ("pdf", "xlsx", "docx"):
        for status, basis, classification, model in states[extractor]:
            if basis != "content":
                continue
            assert status == "classified"
            assert classification in ("content_classified", "unresolved")
            assert model == "not_requested"
    # A deferred image (no OCR) and a drawing: never content-classified.
    assert states["image"], "the synthetic world has a deferred image"
    assert states["none"], "the synthetic world has a drawing"
    for extractor in ("image", "none"):
        for status, basis, classification, model in states[extractor]:
            assert status == "classified"
            assert basis in ("no_content", "unsupported")
            assert classification != "content_classified"
            assert model == "not_applicable"
    assert ("classified", "unsupported", "unsupported", "not_applicable") in states["none"]
    assert counts["enqueued"] == sum(len(v) for v in states.values())
    # The legacy ENRICHMENT rows are never written.
    assert cworld.count(project_document_enrichment_rows) == legacy_before


def test_the_report_is_classified_from_its_staged_text_with_located_evidence(
    cworld: CWorld,
) -> None:
    cworld.run()
    values = cworld.values(extractor_id="pdf", field="keyword")
    assert values, "frequency keywords from the staged text"
    for value in values:
        assert value["method"] == "lexical_rule"
        assert value["rule_id"] and value["rule_version"]
        assert 1 <= len(value["evidence"]) <= 3
        for ref in value["evidence"]:
            assert ref["locator"]
            assert ref["quote"]
    # Every value carries its provenance; nothing is a model value with the model off.
    assert all(v["method"] != "local_model" for v in cworld.values())


def test_a_held_pages_placeholder_is_never_read_as_text_to_classify(cworld: CWorld) -> None:
    """WP-PDI-20d corrective 4: a `page_pending` placeholder is a marker, not text."""
    passages = project_document_extraction_passages
    with cworld.engine.begin() as connection:
        last = connection.execute(
            select(passages)
            .where(passages.c.extractor_id == "pdf")
            .order_by(passages.c.ordinal.desc())
            .limit(1)
        ).one()
        marker = "[page 999: not yet extracted]"
        connection.execute(
            passages.insert().values(
                {
                    # every column but the generated `search_vector` (WP-NIX-2)
                    **{k: v for k, v in last._mapping.items() if k != "search_vector"},
                    "ordinal": last.ordinal + 1,
                    "locator": "page 999",
                    "text": marker,
                    "char_count": len(marker),
                    "char_start": 0,
                    "extraction_method": "page_pending",
                    "coverage": "partial",
                    "truncated": False,
                    "ocr_confidence": None,
                }
            )
        )
    key = (last.project_id, last.sha256, last.extractor_id, last.extractor_version)
    with classification_sessions(cworld.engine)() as store:
        read = store.passages(PRINCIPAL, key, 10_000_000)
    assert read, "the job's real passages are read"
    assert all(p.locator != "page 999" for p in read)
    assert all("not yet extracted" not in p.text for p in read)


def test_unchanged_bytes_are_classified_once(cworld: CWorld) -> None:
    cworld.run()
    attempts = cworld.count(project_document_classification_attempts)
    values = cworld.count(project_document_classification_values)
    counts = cworld.run()
    assert counts.get("enqueued", 0) == 0
    assert counts.get("job_classified", 0) == 0
    assert cworld.count(project_document_classification_attempts) == attempts
    assert cworld.count(project_document_classification_values) == values


def test_a_classifier_version_bump_requeues_under_the_new_version_and_keeps_the_old(
    cworld: CWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    cworld.run()
    before = len(cworld.jobs())
    monkeypatch.setattr(service_module, "CLASSIFIER_VERSION", "pdi-classify-v9999")
    counts = cworld.run()
    assert counts["enqueued"] == before
    assert len(cworld.jobs()) == before
    table = project_document_classification_jobs
    with cworld.engine.connect() as connection:
        old = connection.execute(
            select(func.count())
            .select_from(table)
            .where(table.c.classifier_version == "pdi-classify-v3")
        ).scalar_one()
    assert old == before


def test_a_restaged_extraction_resets_its_classification(cworld: CWorld) -> None:
    cworld.run()
    extraction = project_document_extraction_jobs
    with cworld.engine.begin() as connection:
        connection.execute(
            update(extraction)
            .where(extraction.c.extractor_id == "xlsx")
            .values(
                attempts=extraction.c.attempts + 7,
                staged_attempt=extraction.c.staged_attempt + 7,
            )
        )
    counts = cworld.run()
    assert counts["reset_input_changed"] == 1
    [(_, job)] = [(k, v) for k, v in cworld.jobs().items() if k[0] == "xlsx"]
    assert job["status"] == "classified"
    assert job["input_marker"] == "content:8"


def test_an_expired_classifying_lease_counts_a_failure(cworld: CWorld) -> None:
    cworld.run(max_documents=1)
    table = project_document_classification_jobs
    clock = cworld.x.world.clock
    with cworld.engine.begin() as connection:
        connection.execute(
            update(table)
            .where(table.c.status == "eligible")
            .values(
                status="classifying",
                claimed_from="eligible",
                lease_until=clock() - timedelta(seconds=1),
            )
        )
    counts = cworld.run(max_documents=1)
    assert counts["lease_expired"] >= 1
    with cworld.engine.connect() as connection:
        failed = connection.execute(
            select(func.count()).select_from(table).where(table.c.failures == 1)
        ).scalar_one()
    assert failed >= 1


def test_a_dry_run_writes_nothing(cworld: CWorld) -> None:
    report = cworld.service().run(PRINCIPAL, dry_run=True)
    assert report.plan
    assert {row["stage"] for row in report.plan} == {"deterministic"}
    assert cworld.count(project_document_classification_jobs) == 0


def test_run_exclusive_refuses_while_the_lock_is_held(cworld: CWorld) -> None:
    with single_flight(cworld.engine, key=PDI_CLASSIFICATION_LOCK_KEY) as held:
        assert held
        with pytest.raises(ClassificationLockedError):
            cworld.service().run_exclusive(PRINCIPAL)


# --- the bounded model stage -----------------------------------------------------------


def test_the_model_adds_only_values_it_was_shown_evidence_for(cworld: CWorld) -> None:
    counts = cworld.run(model=True)
    assert cworld.model.calls, "content documents were judged"
    for request in cworld.model.calls:
        assert len(request.user) <= 6000 + 400
    model_values = cworld.values(method="local_model")
    assert model_values
    for value in model_values:
        assert value["prompt_version"] == "pdi-classify-prompt-v3"
        assert value["model_name"] == JUDGE
        assert value["label"] == "advisory"
        assert value["evidence"]
    # The summary cited an unshown label: refused, counted, never stored.
    assert not [v for v in model_values if v["field"] == "summary"]
    assert counts["model_dropped_unshown_ref"] >= 1
    done = [job for job in cworld.jobs().values() if job["model_state"] == "done"]
    assert done
    assert all(job["model_name"] == JUDGE for job in done)


def test_a_sleeping_model_keeps_the_rules_and_queues_a_bounded_retry(cworld: CWorld) -> None:
    cworld.model.mode = "down"
    counts = cworld.run(model=True)
    assert counts["model_unavailable"] == 1
    assert cworld.model.calls == []
    content = [j for j in cworld.jobs().values() if j["content_basis"] == "content"]
    assert content
    for job in content:
        assert job["status"] == "classified"
        assert job["model_state"] == "retry"
        assert job["model_failures"] == 0
        assert job["model_outages"] == 1
        assert job["model_next_attempt_at"] > cworld.x.world.clock()
    assert cworld.values(method="lexical_rule")
    # Not due yet: the next pass leaves them alone.
    cworld.model.mode = "ok"
    early = cworld.service(model=True).run(PRINCIPAL).counts
    assert early.get("job_classified", 0) == 0
    assert cworld.model.calls == []
    # Once due, the model stage alone re-runs; the rule values are kept.
    rules = cworld.count(project_document_classification_values)
    cworld.x.world.clock.tick(3600)
    cworld.run(model=True)
    assert cworld.values(method="local_model")
    assert cworld.count(project_document_classification_values) > rules


def test_a_model_that_fails_while_answering_counts_and_gives_up_at_the_bound(
    cworld: CWorld,
) -> None:
    cworld.model.mode = "junk"
    cworld.run(model=True)
    for _ in range(4):
        cworld.x.world.clock.tick(86_400 * 2)
        cworld.run(model=True)
    content = [j for j in cworld.jobs().values() if j["content_basis"] == "content"]
    assert content
    for job in content:
        assert job["model_state"] == "bad_output"
        assert job["model_failures"] == 3
        assert job["classification_status"] in ("content_classified", "unresolved")
    assert not cworld.values(method="local_model")
    # Given up: no further calls until the prompt version or model changes.
    calls = len(cworld.model.calls)
    cworld.x.world.clock.tick(86_400 * 2)
    cworld.run(model=True)
    assert len(cworld.model.calls) == calls


def test_a_prompt_version_bump_reruns_only_the_model_stage(
    cworld: CWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    cworld.run(model=True)
    rule_attempts = _attempts(cworld, "deterministic")
    monkeypatch.setattr(service_module, "PROMPT_VERSION", "pdi-classify-prompt-v2")
    cworld.run(model=True)
    assert _attempts(cworld, "deterministic") == rule_attempts
    versions = {v["prompt_version"] for v in cworld.values(method="local_model")}
    assert versions == {"pdi-classify-prompt-v2"}


def test_the_model_never_runs_without_its_switch(cworld: CWorld) -> None:
    cworld.run(model=False)
    assert cworld.model.calls == []
    assert cworld.model.probes == 0


def _attempts(cworld: CWorld, stage: str) -> int:
    table = project_document_classification_attempts
    with cworld.engine.connect() as connection:
        return int(
            connection.execute(
                select(func.count()).select_from(table).where(table.c.stage == stage)
            ).scalar_one()
        )


# --- the read path: explainable selection and coverage ---------------------------------


def _with_legacy(cworld: CWorld, *, content: bool = True) -> None:
    """A legacy ENRICHMENT generation: the report content-classified, the sheet by path.

    With `content`, the CONTENT kind is enabled for reads (not yet published),
    so content-derived native values may be shown; without it, CONTENT stays
    disabled and they are withheld.
    """
    world = cworld.x.world
    if content:
        world.admission.set_enabled(
            PRINCIPAL, world.project_id, PublicationKind.CONTENT, enabled=True
        )
    idx = list(world.project.index_facts)[-1]
    enr = world.project.enrichment(
        {
            "Team": (
                Enrichment("R-1", g(21, 1), doc_type="Submittal", keywords="legacy keyword"),
                Enrichment("X-1", g(22, 1), method="path_fallback", confidence=""),
            ),
            "Shared": (),
        },
        dependency=idx,
        observed="2026-12-01T00:00:00Z",
    )
    world.project.point(PublicationKind.ENRICHMENT, enr)
    world.admission.set_enabled(
        PRINCIPAL, world.project_id, PublicationKind.ENRICHMENT, enabled=True
    )
    for _ in range(2):
        world.clock.tick()
        world.admission.run(PRINCIPAL)


def _reads(cworld: CWorld, connection: Any, *, native: bool = True) -> ProjectDocumentReads:  # noqa: ANN401
    return ProjectDocumentReads(
        SqlProjectDocumentReads(connection),
        principal_id=PRINCIPAL,
        grants=None,
        now=cworld.x.world.clock(),
        mirror=SqlProjectDocumentMirror(connection),
        classifications=SqlProjectDocumentClassificationReads(connection) if native else None,
    )


def _read(cworld: CWorld, item: str, *, native: bool = True) -> dict[str, Any]:
    request = ReadRequest.build(
        project_id=cworld.x.world.project_id, drive_id=TEAM_DRIVE, item_id=item
    )
    with cworld.engine.begin() as connection:
        result: dict[str, Any] = _reads(cworld, connection, native=native).read(request)
    return result


def test_a_read_explains_the_native_and_legacy_selection_beside_the_unchanged_legacy_block(
    cworld: CWorld,
) -> None:
    _with_legacy(cworld)
    before = _read(cworld, "R-1")
    cworld.run()
    after = _read(cworld, "R-1")
    # The legacy enrichment block is byte-for-byte what it was.
    assert after["current"] == before["current"]
    block = after["classification"]
    assert block["advisory"] is True
    assert block["coverage"]["legacy"] == "current_content"
    assert block["coverage"]["native"] in ("content_classified", "unresolved")
    native = block["native"]
    assert (native["extractor_id"], native["classifier_version"]) == ("pdf", "pdi-classify-v3")
    keywords = block["fields"]["keywords"]
    assert keywords["selected"]["origin"] == "native"
    assert keywords["selected"]["evidence_quality"] == "content_rule"
    assert [c["origin"] for c in keywords["competing"]] == ["legacy"]
    # Refs locate the passage; they never carry the staged text or the mirror path.
    for ref in keywords["selected"]["refs"]:
        assert set(ref) <= {"passage", "locator", "start", "end", "segment"}
        assert ref["locator"]


def test_without_a_native_record_the_legacy_values_stand_alone(cworld: CWorld) -> None:
    _with_legacy(cworld)
    block = _read(cworld, "R-1")["classification"]
    assert block["coverage"]["native"] == "none"
    assert block["native"] is None
    assert block["fields"]["doc_type"]["selected"]["origin"] == "legacy"
    assert block["fields"]["doc_type"]["competing"] == []
    unbuilt = _read(cworld, "R-1", native=False)["classification"]
    assert unbuilt["coverage"]["native"] == "not_built"


def test_a_native_record_for_other_bytes_is_never_served(cworld: CWorld) -> None:
    _with_legacy(cworld)
    cworld.run()
    extraction = project_document_extraction_jobs
    with cworld.engine.begin() as connection:
        connection.execute(
            update(extraction)
            .where(extraction.c.extractor_id == "pdf")
            .values(
                attempts=extraction.c.attempts + 1, staged_attempt=extraction.c.staged_attempt + 1
            )
        )
    # Re-staged but not yet re-classified: the old record's marker no longer matches.
    block = _read(cworld, "R-1")["classification"]
    assert block["coverage"]["native"] == "none"


def test_coverage_counts_legacy_native_and_overlap_apart(cworld: CWorld) -> None:
    _with_legacy(cworld)
    cworld.run()
    request = CoverageRequest.build(project_id=cworld.x.world.project_id)
    with cworld.engine.begin() as connection:
        coverage = _reads(cworld, connection).coverage(request)["classification"]
    # Both legacy rows are eligible joins (content, path fallback); both are native too.
    assert coverage["legacy"] == 2
    assert coverage["native"] >= 3
    assert coverage["overlap"] == 2
    assert coverage["legacy_only"] == 0
    assert coverage["native_only"] == coverage["native"] - 2
    assert sum(coverage["native_by_status"].values()) == coverage["native"]


def test_while_content_is_disabled_content_derived_native_values_are_withheld(
    cworld: CWorld,
) -> None:
    _with_legacy(cworld, content=False)
    cworld.run()
    block = _read(cworld, "R-1")["classification"]
    native = block["native"]
    assert native is not None
    assert native["content_withheld"] > 0
    # Only path values may remain, and no passage ref or span is shown.
    for entry in block["fields"].values():
        if entry is None:
            continue
        for candidate in (entry["selected"], *entry["competing"]):
            if candidate["origin"] != "native":
                continue
            assert candidate["method"] == "path_metadata"
            for ref in candidate["refs"]:
                assert "passage" not in ref and "start" not in ref
    # The legacy candidate and the coverage are unchanged.
    assert block["fields"]["keywords"]["selected"]["origin"] == "legacy"
    assert block["coverage"]["native"] in ("content_classified", "unresolved")


def test_a_native_record_is_never_served_for_bytes_the_binding_no_longer_names(
    cworld: CWorld,
) -> None:
    _with_legacy(cworld)
    cworld.run()
    assert _read(cworld, "R-1")["classification"]["native"] is not None
    bindings = project_document_mirror_bindings
    with cworld.engine.begin() as connection:
        connection.execute(
            update(bindings).where(bindings.c.item_id == "R-1").values(sha256="e" * 64)
        )
    block = _read(cworld, "R-1")["classification"]
    assert block["coverage"]["native"] == "none"
    assert block["native"] is None


def test_native_reads_and_coverage_stay_inside_one_principal_and_project(
    cworld: CWorld,
) -> None:
    _with_legacy(cworld)
    cworld.run()
    world = cworld.x.world
    before = _read(cworld, "R-1")["classification"]
    request = CoverageRequest.build(project_id=world.project_id)
    with cworld.engine.begin() as connection:
        coverage_before = _reads(cworld, connection).coverage(request)["classification"]
    # Another Principal's project holding a classified job and values for the SAME bytes.
    jobs_table = project_document_classification_jobs
    bindings = project_document_mirror_bindings
    with cworld.engine.connect() as connection:
        sha = connection.execute(
            select(bindings.c.sha256).where(bindings.c.item_id == "R-1")
        ).scalar_one()
        found = connection.execute(
            select(jobs_table).where(jobs_table.c.extractor_id == "pdf", jobs_table.c.sha256 == sha)
        ).one()
    mine = found._mapping
    _foreign_record(cworld.engine, mine, principal=OTHER_PRINCIPAL, project=OTHER_PROJECT)
    after = _read(cworld, "R-1")["classification"]
    assert after == before
    with cworld.engine.begin() as connection:
        reads = _reads(cworld, connection)
        assert reads.coverage(request)["classification"] == coverage_before
        native = SqlProjectDocumentClassificationReads(connection)
        # Nothing of ours is visible to another Principal, or under another project.
        assert (
            native.current_classification(OTHER_PRINCIPAL, world.project_id, TEAM_DRIVE, "R-1")
            is None
        )
        assert native.current_classification(PRINCIPAL, OTHER_PROJECT, TEAM_DRIVE, "R-1") is None
        other = native.classification_coverage(OTHER_PRINCIPAL, world.project_id)
        assert other.native == 0 and other.current_files == 0


OTHER_PRINCIPAL: Final = "prn_pdiclassother01"
OTHER_PROJECT: Final = "prj_pdiclassother01"


def _foreign_record(
    engine: Engine, mine: Mapping[str, Any], *, principal: str, project: str
) -> None:
    """A classified job with one value under another Principal and project (same sha)."""
    key = {
        "p": principal,
        "j": project,
        "s": mine["sha256"],
        "e": mine["extractor_id"],
        "v": mine["extractor_version"],
        "ci": mine["classifier_id"],
        "cv": mine["classifier_version"],
        "m": mine["input_marker"],
    }
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.projects (project_id, principal_id, name, state, "
                "participants, opened_at, created_at, updated_at) VALUES (:j, :p, 'Other', "
                "'active', '[]', now(), now(), now())"
            ),
            key,
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_registrations (principal_id, "
                "project_id, project_number, folder_code, workspace_id, project_root, "
                "registry_path, registry_revision, registry_sha256, registry_version, "
                "registered_at, updated_at) VALUES (:p, :j, 'T000009', 'OTH', 'mcp', "
                "'Other/Root', 'Other/Root/registry.json', '1.0.0', :rs, :rv, now(), now())"
            ),
            {**key, "rs": "0" * 64, "rv": "fv1_" + "0" * 64},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_extraction_jobs (principal_id, "
                "project_id, sha256, extractor_id, extractor_version, size, status, attempts, "
                "failures, coverage, pages, ocr_pages, passages, chars, truncated, gaps, "
                "created_at, updated_at, staged_at, staged_attempt) VALUES (:p, :j, :s, :e, "
                ":v, 10, 'staged', 1, 0, 'complete_for_profile', 1, 0, 1, 10, false, '[]', "
                "now(), now(), now(), 1)"
            ),
            key,
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_classification_jobs (principal_id, "
                "project_id, sha256, extractor_id, extractor_version, classifier_id, "
                "classifier_version, status, attempts, failures, input_marker, content_basis, "
                "classification_status, scanned_passages, scanned_chars, model_state, "
                "model_attempts, model_failures, model_outages, model_input, model_dropped, "
                "created_at, updated_at, classified_at) VALUES (:p, :j, :s, :e, :v, :ci, :cv, "
                "'classified', 1, 0, :m, 'content', 'content_classified', 1, 10, "
                "'not_requested', 0, 0, 0, '[]', '{}', now(), now(), now())"
            ),
            key,
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_classification_values (principal_id, "
                "project_id, sha256, extractor_id, extractor_version, classifier_id, "
                "classifier_version, ordinal, field, value, method, rule_id, rule_version, "
                "confidence, label, uncertainty, evidence) VALUES (:p, :j, :s, :e, :v, :ci, "
                ":cv, 1, 'doc_type', 'Invoice', 'lexical_rule', 'doctype.invoice', 'v1', 0.99, "
                "'advisory', 'rule_match', "
                '\'[{"passage": 1, "locator": "page 1", "quote": "x"}]\')'
            ),
            key,
        )


def test_lease_recovery_of_a_model_only_run_keeps_the_classification(cworld: CWorld) -> None:
    cworld.run()
    table = project_document_classification_jobs
    clock = cworld.x.world.clock
    rules = len(cworld.values(method="lexical_rule"))
    with cworld.engine.begin() as connection:
        stuck = connection.execute(
            update(table)
            .where(table.c.status == "classified", table.c.content_basis == "content")
            .values(
                status="classifying",
                claimed_from="classified",
                lease_until=clock() - timedelta(seconds=1),
            )
        ).rowcount
    assert stuck >= 1
    counts = cworld.run()  # the model stage is off: only recovery acts on them
    assert counts["lease_model_expired"] == stuck
    content = [j for j in cworld.jobs().values() if j["content_basis"] == "content"]
    for job in content:
        assert job["status"] == "classified"
        assert job["failures"] == 0
        assert job["next_attempt_at"] is None
        assert job["model_state"] == "retry"
        assert job["model_failures"] == 1
        assert job["model_next_attempt_at"] > clock()
    assert len(cworld.values(method="lexical_rule")) == rules


def test_a_model_stage_fault_keeps_the_deterministic_classification(cworld: CWorld) -> None:
    cworld.model.mode = "boom"
    counts = cworld.run(model=True)
    assert counts["model_stage_raised"] >= 1
    assert counts.get("classifier_raised", 0) == 0
    content = [j for j in cworld.jobs().values() if j["content_basis"] == "content"]
    assert content
    for job in content:
        assert job["status"] == "classified"
        assert job["classification_status"] in ("content_classified", "unresolved")
        assert job["model_state"] == "retry"
        assert job["model_failures"] == 1
    assert cworld.values(method="lexical_rule")


def test_a_model_only_run_classifies_from_the_stored_deterministic_values(
    cworld: CWorld,
) -> None:
    cworld.run()
    table = project_document_classification_values
    with cworld.engine.begin() as connection:
        connection.execute(table.delete().where(table.c.extractor_id == "pdf"))
    before = [
        j for k, j in cworld.jobs().items() if k[0] == "pdf" and j["content_basis"] == "content"
    ]
    assert "content_classified" in {j["classification_status"] for j in before}
    cworld.model.mode = "junk"  # the model stage runs and keeps nothing
    cworld.run(model=True)
    after = [
        j for k, j in cworld.jobs().items() if k[0] == "pdf" and j["content_basis"] == "content"
    ]
    # Not re-derived from a fresh rule run: the stored (now empty) values stand.
    assert {j["classification_status"] for j in after} == {"unresolved"}
    assert cworld.values(extractor_id="pdf", method="lexical_rule") == []


def test_a_model_call_needs_two_call_timeouts_and_a_probe_of_the_pass_left(
    cworld: CWorld,
) -> None:
    # 2 x 2 s + 3 s = 7 s reserve, more than the 5 s pass: no model call starts.
    counts = cworld.run(model=True, model_call_seconds=2.0, max_seconds=5.0)
    assert cworld.model.calls == []
    assert counts["model_deferred_budget"] >= 1
    pending = [j for j in cworld.jobs().values() if j["content_basis"] == "content"]
    assert pending and {j["model_state"] for j in pending} == {"pending"}

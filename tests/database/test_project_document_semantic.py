"""WP-PDI-4: the PDI passage semantic index and hybrid `content_search` (PDI-PLAT-09/13).

The `database` tier, on a disposable head-migrated clone: real admission of a
synthetic project (the WP-PDI-3 read scene), the real `IndexSweep` composed by
`ProjectDocumentSemanticIndex` over the shared `embedding_chunks` index, and
the real reads. The model is a deterministic concept embedder: no model runtime
is called. Every name, id, eTag and passage here is SYNTHETIC.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import IntegrityError

from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    CoverageRequest,
    PassageSemantics,
    ProjectDocumentReads,
    StatusRequest,
)
from my_pa.application.project_document_semantic import (
    ProjectDocumentSemanticIndex,
    SemanticIndexSettings,
    SemanticPassFailedError,
    SemanticStateStore,
)
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelUnavailable,
)
from my_pa.domain.search.semantic_sources import PASSAGE_INDEX_VERSION
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.project_document_semantic import (
    SqlProjectDocumentSemanticStore,
)
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    embedding_chunks,
    project_document_admissions,
    project_document_content_withheld,
    project_document_semantic_states,
)
from tests.database.test_project_document_reads import (
    CONTENT,
    E1_PASSAGES,
    INDEX,
    SHARED_ITEMS,
    TEAM,
    TEAM_ITEMS,
    _move_e1,
    _ready,
)
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Item, two_libraries

pytestmark = pytest.mark.database

MODEL: Final = "concepts:test"
NOW: Final = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
#: The concept embedder's vocabulary: a text's vector is its concept counts (and a
#: small constant component), L2-normalised. Words outside every concept add nothing.
CONCEPTS: Final = (
    frozenset({"switchgear", "conduit", "lighting", "electrical", "panel", "circuits", "power"}),
    frozenset({"trenching", "excavation", "digging", "utility", "soil"}),
    frozenset({"filler"}),
    frozenset({"exclusions", "excluded", "fees"}),
)


def concept_vector(value: str) -> tuple[float, ...]:
    words = re.findall(r"[a-z]+", value.lower())
    raw = [0.05] + [float(sum(word in concept for word in words)) for concept in CONCEPTS]
    norm = math.sqrt(sum(part * part for part in raw))
    return tuple(part / norm for part in raw)


class ConceptModel:
    """A `LocalModelPort` answering from `concept_vector`, recording every text sent."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.up = True
        self.probes = 0

    def available(self, *, fresh: bool = False) -> bool:
        self.probes += 1
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:
        if not self.up:
            raise LocalModelUnavailable("down")
        self.texts.extend(request.texts)
        return EmbedResult(
            vectors=tuple(concept_vector(value) for value in request.texts),
            model=MODEL,
            dims=len(CONCEPTS) + 1,
            truncated=tuple(False for _ in request.texts),
            runtime_version="synthetic-runtime-1",
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise AssertionError


def semantic_index(
    engine: Engine,
    model: ConceptModel | None,
    *,
    max_passages: int = 2000,
    enabled: bool = True,
    model_name: str = MODEL,
) -> ProjectDocumentSemanticIndex:
    @contextmanager
    def chunks() -> Iterator[SqlChunkRepository]:
        with engine.begin() as connection:
            yield SqlChunkRepository(connection)

    @contextmanager
    def states() -> Iterator[SemanticStateStore]:
        with engine.begin() as connection:
            yield SqlProjectDocumentSemanticStore(connection)

    return ProjectDocumentSemanticIndex(
        chunk_session=chunks,
        state_session=states,
        model=model,
        model_name=model_name,
        settings=SemanticIndexSettings(enabled=enabled, max_passages=max_passages),
        clock=lambda: NOW,
    )


def _semantics(query: str, *, vector: bool = True) -> PassageSemantics:
    return PassageSemantics(
        model=MODEL, for_query=query, query_vector=concept_vector(query) if vector else None
    )


def _reads(scene: Scene, method: str, request: object, semantic: PassageSemantics | None) -> Any:  # noqa: ANN401
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=PRINCIPAL,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            semantic=semantic,
        )
        return getattr(reads, method)(request)


def _content(
    scene: Scene, query: str, *, vector: bool = True, switch: bool = True, **fields: object
) -> dict[str, Any]:
    request = ContentSearchRequest.build(project_id=scene.project_id, query=query, **fields)
    semantic = _semantics(query, vector=vector) if switch else None
    result: dict[str, Any] = _reads(scene, "content_search", request, semantic)
    return result


def _chunk_rows(scene: Scene) -> int:
    count: int = scene.scalar(
        select(func.count()).where(embedding_chunks.c.source_kind == "project_document_passage")
    )
    return count


@pytest.fixture
def model() -> ConceptModel:
    return ConceptModel()


def _indexed(scene: Scene, model: ConceptModel) -> ProjectDocumentSemanticIndex:
    _ready(scene)
    service = semantic_index(scene.engine, model)
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    report = service.run(PRINCIPAL)
    assert report.outcome == "indexed", report
    return service


# --- index and search ---------------------------------------------------------------------


def test_semantic_search_returns_the_stored_passage_at_its_locator(
    scene: Scene, model: ConceptModel
) -> None:
    _indexed(scene, model)
    # No lexical match at all: the query shares only a concept with the passages.
    assert _content(scene, "digging excavation", mode="lexical")["hits"] == []
    result = _content(scene, "digging excavation", mode="semantic", excerpt_chars=120)
    assert result["mode_applied"] == "semantic"
    assert result["semantic_readiness"] == "ready"
    top = result["hits"][0]
    assert (top["item_id"], top["locator"], top["retrieval"]) == ("E-1", "page:2", "semantic")
    stored = E1_PASSAGES[1][1]
    # The excerpt is the stored text at the matched chunk's offset, never generated.
    assert stored[top["excerpt_start"] : top["excerpt_end"]] == top["excerpt"]
    assert "trenching" in top["excerpt"]
    assert top["matched_span"]["start_char"] == top["excerpt_start"]
    assert 0 < top["semantic_score"] <= 1
    assert top["citation"]
    assert result["semantic"]["model"] == MODEL
    assert result["semantic"]["index_version"] == PASSAGE_INDEX_VERSION


def test_hybrid_ranks_lexical_matches_first_then_semantic_neighbours(
    scene: Scene, model: ConceptModel
) -> None:
    _indexed(scene, model)
    result = _content(scene, "switchgear", mode="hybrid")
    assert result["mode_applied"] == "hybrid"
    retrievals = [hit["retrieval"] for hit in result["hits"]]
    lexical = {(hit["item_id"], hit["locator"]) for hit in result["hits"][:2]}
    assert lexical == {("E-1", "page:1"), ("P-1", "page:1")}
    assert set(retrievals[:2]) == {"hybrid"}
    assert all(r == "semantic" for r in retrievals[2:])
    assert all(
        result["hits"][i]["score"] > result["hits"][i + 1]["score"]
        or result["hits"][i]["score"] == result["hits"][i + 1]["score"]
        for i in range(len(result["hits"]) - 1)
    )


def test_semantic_ranking_never_defeats_an_item_or_version_constraint(
    scene: Scene, model: ConceptModel
) -> None:
    _indexed(scene, model)
    # The semantic best match is E-1, but the request names P-1: only P-1 answers.
    named = _content(scene, "digging excavation", mode="semantic", drive_id=TEAM, item_id="P-1")
    assert {hit["item_id"] for hit in named["hits"]} == {"P-1"}
    # Historical versions are never in the semantic index: refused, not approximated.
    historical = _content(scene, "digging", mode="semantic", versions="historical")
    assert historical["hits"] == []
    assert historical["warnings"] == ["semantic_unavailable", "semantic_current_versions_only"]
    hybrid = _content(scene, "switchgear", mode="hybrid", versions="historical")
    assert hybrid["mode_applied"] == "lexical"
    assert "semantic_current_versions_only" in hybrid["warnings"]


def test_a_semantic_only_hit_must_still_name_the_query_identifier(
    scene: Scene, model: ConceptModel
) -> None:
    _indexed(scene, model)
    # Without the identifier, the earthwork passage is the hybrid answer by meaning.
    loose = _content(scene, "excavation", mode="hybrid")
    assert ("E-1", "page:2") in {(hit["item_id"], hit["locator"]) for hit in loose["hits"]}
    # `RFI-012` names one exact thing no passage contains: meaning cannot stand in.
    exact = _content(scene, "excavation RFI-012", mode="hybrid")
    assert exact["mode_applied"] == "hybrid"
    assert exact["hits"] == []


def test_a_chunk_whose_text_no_longer_matches_is_never_scored(
    scene: Scene, model: ConceptModel
) -> None:
    _indexed(scene, model)
    with scene.engine.begin() as connection:
        connection.execute(
            embedding_chunks.update()
            .where(embedding_chunks.c.source_kind == "project_document_passage")
            .values(text_digest="0" * 64)
        )
    assert _content(scene, "digging excavation", mode="semantic")["hits"] == []


def test_a_version_change_removes_passages_before_any_cleanup(
    scene: Scene, model: ConceptModel
) -> None:
    _indexed(scene, model)
    rows = _chunk_rows(scene)
    _move_e1(scene)  # E-1 is now at an eTag no CONTENT covers.
    assert _chunk_rows(scene) == rows  # the index still holds E-1's vectors
    result = _content(scene, "digging excavation", mode="semantic")
    assert "E-1" not in {hit["item_id"] for hit in result["hits"]}
    hybrid = _content(scene, "switchgear", mode="hybrid")
    assert "E-1" not in {hit["item_id"] for hit in hybrid["hits"]}


def test_a_withheld_item_is_excluded_before_any_cleanup(scene: Scene, model: ConceptModel) -> None:
    _indexed(scene, model)
    rows = _chunk_rows(scene)
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "E-1", "access_revoked")
    assert _chunk_rows(scene) == rows
    result = _content(scene, "digging excavation", mode="semantic")
    assert "E-1" not in {hit["item_id"] for hit in result["hits"]}
    # A disabled CONTENT kind serves nothing, semantic included.
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=False)
    assert _content(scene, "switchgear", mode="semantic")["hits"] == []


def test_a_producer_removed_withholding_excludes_a_still_present_item(
    scene: Scene, model: ConceptModel
) -> None:
    """A producer `removed` invalidation withholds E-1 while its INDEX presence stays
    `current`; its vectors are still in the index until the next pass."""
    _indexed(scene, model)
    rows = _chunk_rows(scene)
    previous = scene.head(CONTENT)
    e1 = scene.project.content_object("Team", "E-1", "etag-e1", E1_PASSAGES)
    removed = scene.project.content(
        [e1.invalidate("removed")],
        [],
        index=scene.head(INDEX),
        predecessor=previous,
        observed="2026-12-04T00:00:00Z",
    )
    scene.project.point(CONTENT, removed, previous=previous)
    assert scene.settle()["content_admitted"] == 1
    assert _chunk_rows(scene) == rows
    for mode in ("semantic", "hybrid"):
        result = _content(scene, "digging excavation switchgear", mode=mode)
        assert "E-1" not in {hit["item_id"] for hit in result["hits"]}, mode


def test_the_guards_hold_even_with_a_stale_projection(
    scene: Scene, model: ConceptModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read query itself withdraws a withheld item, a changed version and a
    disabled kind: with the CONTENT projection left stale (its rebuild skipped) and
    the vectors still indexed, semantic and hybrid serve none of them."""
    _indexed(scene, model)
    monkeypatch.setattr(SqlProjectDocumentStore, "_rebuild_content_current", lambda *a, **k: None)
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "E-1", "access_revoked")
    for mode in ("semantic", "hybrid"):
        found = _content(scene, "digging excavation switchgear", mode=mode)["hits"]
        assert "E-1" not in {hit["item_id"] for hit in found}, mode
        assert "P-1" in {hit["item_id"] for hit in found}, mode
    team = tuple(
        Item(i.item_id, i.path, "etag-p1b", kind=i.kind) if i.item_id == "P-1" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    for mode in ("semantic", "hybrid"):
        assert _content(scene, "digging excavation switchgear", mode=mode)["hits"] == [], mode


def test_a_producer_withholding_holds_with_a_stale_projection(
    scene: Scene, model: ConceptModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the withholding guard: a producer withholding row, the projection stale,
    the item still `current` and its object still `valid`."""
    _indexed(scene, model)
    monkeypatch.setattr(SqlProjectDocumentStore, "_rebuild_content_current", lambda *a, **k: None)
    admission = scene.rows(
        select(project_document_admissions).where(
            project_document_admissions.c.project_id == scene.project_id,
            project_document_admissions.c.publication_id == scene.head(CONTENT),
        )
    )[0]
    with scene.engine.begin() as connection:
        connection.execute(
            project_document_content_withheld.insert().values(
                principal_id=PRINCIPAL,
                project_id=scene.project_id,
                drive_id=TEAM,
                item_id="E-1",
                withholding="removed",
                admission_id=admission.admission_id,
                row_no=1,
                withheld_at=NOW,
            )
        )
    for mode in ("semantic", "hybrid"):
        found = _content(scene, "digging excavation switchgear", mode=mode)["hits"]
        assert "E-1" not in {hit["item_id"] for hit in found}, mode
        assert "P-1" in {hit["item_id"] for hit in found}, mode


def test_the_model_asleep_keeps_the_index_and_lexical_answers(
    scene: Scene, model: ConceptModel
) -> None:
    service = _indexed(scene, model)
    rows = _chunk_rows(scene)
    model.up = False
    probes = model.probes
    report = service.run(PRINCIPAL)
    # Nothing is pending, so the pass never asks whether the model is there.
    assert report.outcome == "idle"
    assert model.probes == probes
    assert _chunk_rows(scene) == rows
    # The query could not be embedded: semantic says so, hybrid is labelled lexical.
    semantic = _content(scene, "switchgear", mode="semantic", vector=False)
    assert semantic["hits"] == []
    assert semantic["warnings"] == ["semantic_unavailable", "model_unavailable"]
    hybrid = _content(scene, "switchgear", mode="hybrid", vector=False)
    assert hybrid["mode_applied"] == "lexical"
    assert hybrid["warnings"][:2] == ["semantic_unavailable_lexical_fallback", "model_unavailable"]
    assert {hit["item_id"] for hit in hybrid["hits"]} == {"E-1", "P-1"}
    assert {hit["retrieval"] for hit in hybrid["hits"]} == {"lexical"}
    # Everything indexed is still indexed, and the project's own outcome is
    # `idle` like the pass's, since nothing was pending.
    status = service.status(PRINCIPAL, scene.project_id)[0]
    assert status.readiness.value == "ready"
    assert report.outcomes == {scene.project_id: "idle"}
    assert status.state is not None and status.state.last_outcome == "idle"


def test_the_model_asleep_with_work_pending_is_reported(scene: Scene, model: ConceptModel) -> None:
    """The counterpart: with something to embed, the pass does say the model was away."""
    _ready(scene)
    service = semantic_index(scene.engine, model)
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    model.up = False
    report = service.run(PRINCIPAL)
    assert report.outcome == "model_unavailable"
    assert model.probes > 0 and model.texts == [] and _chunk_rows(scene) == 0


def test_unchanged_passages_are_never_re_embedded_and_identical_text_is_reused(
    scene: Scene, model: ConceptModel
) -> None:
    service = _indexed(scene, model)
    sent = len(model.texts)
    assert sent > 0
    again = service.run(PRINCIPAL)
    assert again.outcome == "idle"
    assert len(model.texts) == sent
    # A new eTag whose CONTENT has the same passages: new source ids, the same
    # bytes, so the vectors are copied, not re-embedded.
    team = tuple(
        Item(i.item_id, i.path, "etag-e1b", kind=i.kind) if i.item_id == "E-1" else i
        for i in TEAM_ITEMS
    )
    index = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-06T00:00:00Z")
    e1b = scene.project.content_object("Team", "E-1", "etag-e1b", E1_PASSAGES)
    previous = scene.head(CONTENT)
    generation = scene.project.content(
        [e1b.upsert()],
        [e1b],
        index=index,
        predecessor=previous,
        observed="2026-12-06T00:00:00Z",
    )
    scene.project.point(INDEX, index)
    scene.project.point(CONTENT, generation, previous=previous)
    assert scene.settle()["content_admitted"] == 1
    moved = service.run(PRINCIPAL)
    assert moved.counts.get("chunks_reused", 0) > 0, moved
    assert len(model.texts) == sent
    result = _content(scene, "digging excavation", mode="semantic")
    assert result["hits"][0]["source_etag"] == "etag-e1b"


# --- readiness ------------------------------------------------------------------------------


def test_readiness_is_reported_apart_from_lexical_and_content_coverage(
    scene: Scene, model: ConceptModel
) -> None:
    _ready(scene)
    service = semantic_index(scene.engine, model, max_passages=1)
    coverage_request = CoverageRequest.build(project_id=scene.project_id)
    semantics = _semantics("x")
    assert _reads(scene, "coverage", coverage_request, None)["semantic_readiness"] == "disabled"
    before = _reads(scene, "coverage", coverage_request, semantics)
    assert before["semantic_readiness"] == "not_enabled"
    assert before["lexical_readiness"] == "ready"
    refused = _content(scene, "switchgear", mode="semantic")
    assert refused["warnings"] == ["semantic_unavailable", "semantic_not_enabled"]
    service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert _reads(scene, "coverage", coverage_request, semantics)["semantic_readiness"] == (
        "not_ready"
    )
    assert _content(scene, "switchgear", mode="semantic")["warnings"][1] == "semantic_not_ready"
    first = service.run(PRINCIPAL)
    assert first.outcome == "budget_exhausted"
    partial = _reads(scene, "coverage", coverage_request, semantics)["semantic"]
    assert partial["readiness"] == "partial"
    assert 0 < partial["indexed_passages"] < partial["eligible_passages"] == 3
    searched = _content(scene, "switchgear", mode="hybrid")
    assert "semantic_partial_coverage" in searched["warnings"]
    while service.run(PRINCIPAL).outcome == "budget_exhausted":
        pass
    status = _reads(scene, "status", StatusRequest.build(project_id=scene.project_id), semantics)
    assert status["downstream"]["semantic"] == "ready"
    assert status["semantic"]["runtime_version"] == "synthetic-runtime-1"
    assert status["downstream"]["lexical_passages"] == "ready"


def test_a_dry_run_writes_nothing_and_calls_no_model(scene: Scene, model: ConceptModel) -> None:
    _ready(scene)
    service = semantic_index(scene.engine, model)
    service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    plan = service.run(PRINCIPAL, dry_run=True)
    assert plan.dry_run and plan.counts["sources_pending"] == 3
    assert plan.counts["sources_planned"] == 3 and plan.counts["chars_planned"] > 0
    assert model.texts == []
    assert _chunk_rows(scene) == 0
    stored = scene.rows(select(project_document_semantic_states.c.passes))
    assert [row.passes for row in stored] == [0]


def test_disabling_a_project_vanishes_its_rows_at_the_next_pass(
    scene: Scene, model: ConceptModel
) -> None:
    service = _indexed(scene, model)
    assert _chunk_rows(scene) > 0
    service.set_enabled(PRINCIPAL, scene.project_id, enabled=False)
    assert _content(scene, "switchgear", mode="semantic")["hits"] == []
    service.run(PRINCIPAL)
    assert _chunk_rows(scene) == 0


def test_the_semantic_state_table_refuses_inconsistent_counts(scene: Scene) -> None:
    _ready(scene)
    values = {
        "principal_id": PRINCIPAL,
        "project_id": scene.project_id,
        "enabled": True,
        "enabled_at": NOW,
        "passes": 0,
        "failures": 1,
        "eligible_passages": 0,
        "indexed_passages": 0,
        "updated_at": NOW,
    }
    counted = pytest.raises(IntegrityError, match="a_pdi_semantic_state_is_counted")
    with counted, scene.engine.begin() as connection:
        connection.execute(project_document_semantic_states.insert().values(**values))
    says_when = pytest.raises(IntegrityError, match="a_pdi_semantic_pass_says_when")
    with says_when, scene.engine.begin() as connection:
        connection.execute(
            project_document_semantic_states.insert().values(
                **{**values, "passes": 1, "failures": 0, "last_outcome": "idle"}
            )
        )


# --- WP-PDI-13 (F2): a failed pass is recorded and shown -------------------------------------


def test_a_failed_pass_keeps_the_identity_of_the_pass_that_measured_the_counts(
    scene: Scene, model: ConceptModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrective cycle 1: the configured model changes and the next pass fails.

    The failure is recorded (outcome, failures, passes), but the row keeps the
    model, runtime and index version of the good pass whose counts it shows, so
    status never pairs a new model's name with the old model's coverage.
    """
    _indexed(scene, model)
    other = semantic_index(scene.engine, model, model_name="synthetic-other-embedder:1")
    before = other.status(PRINCIPAL, scene.project_id)[0].state
    assert before is not None and before.model == MODEL and before.runtime_version

    def broken(self: SqlProjectDocumentSemanticStore, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self._connection.execute(text("SET LOCAL statement_timeout = '50ms'"))
        self._connection.execute(text("SELECT pg_sleep(1)"))
        raise AssertionError  # pragma: no cover - cancelled above

    monkeypatch.setattr(SqlProjectDocumentSemanticStore, "semantic_coverage", broken)
    with pytest.raises(SemanticPassFailedError) as raised:
        other.run(PRINCIPAL)
    monkeypatch.undo()
    assert raised.value.recorded is True
    state = other.status(PRINCIPAL, scene.project_id)[0].state
    assert state is not None
    assert state.last_outcome == "run_failed_db_statement_timeout"
    assert (state.passes, state.failures) == (before.passes + 1, 1)
    assert (state.model, state.runtime_version, state.index_version) == (
        before.model,
        before.runtime_version,
        before.index_version,
    )
    assert (state.eligible_passages, state.indexed_passages) == (
        before.eligible_passages,
        before.indexed_passages,
    )


def test_a_failed_pass_is_recorded_with_its_cause_and_shown_by_status(
    scene: Scene, model: ConceptModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real PostgreSQL statement timeout after the sweep: the pass is recorded as
    failed with its closed cause, the counts the last pass measured are kept, and
    both status surfaces show it; the next good pass clears it."""
    service = _indexed(scene, model)
    before = service.status(PRINCIPAL, scene.project_id)[0].state
    assert before is not None and before.failures == 0
    real = SqlProjectDocumentSemanticStore.semantic_coverage

    def slow(self: SqlProjectDocumentSemanticStore, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self._connection.execute(text("SET LOCAL statement_timeout = '50ms'"))
        self._connection.execute(text("SELECT pg_sleep(1)"))
        return real(self, *args, **kwargs)  # pragma: no cover - cancelled above

    monkeypatch.setattr(SqlProjectDocumentSemanticStore, "semantic_coverage", slow)
    with pytest.raises(SemanticPassFailedError) as raised:
        service.run(PRINCIPAL)
    failure = raised.value
    assert (failure.stage, failure.error, failure.cause, failure.recorded) == (
        "record",
        "OperationalError",
        "db_statement_timeout",
        True,
    )
    monkeypatch.undo()
    state = service.status(PRINCIPAL, scene.project_id)[0].state
    assert state is not None
    assert state.last_outcome == "run_failed_db_statement_timeout"
    assert (state.passes, state.failures) == (before.passes + 1, 1)
    assert (state.eligible_passages, state.indexed_passages) == (
        before.eligible_passages,
        before.indexed_passages,
    )
    assert state.last_success_at == before.last_success_at
    shown = _reads(
        scene, "status", StatusRequest.build(project_id=scene.project_id), _semantics("x")
    )
    assert shown["semantic"]["last_outcome"] == "run_failed_db_statement_timeout"
    assert service.run(PRINCIPAL).outcome == "idle"
    after = service.status(PRINCIPAL, scene.project_id)[0].state
    assert after is not None and after.last_outcome == "idle" and after.failures == 0

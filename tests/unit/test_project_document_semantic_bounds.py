"""WP-PDI-4 cycle 2: the semantic index's bounds and wiring, over in-memory fakes.

The character budget that no batch passes, the round-robin share across
projects with each project's own outcome, the hybrid score bands that page tier
A past the fused pool, the cursor generation, the semantic constraint, the
query embedded only for a ready project, and the one composition predicate the
gateway and the worker share. Every text and id is SYNTHETIC; no model runtime
is called.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest

from my_pa.application import service as service_module
from my_pa.application.commands import SearchProjectDocumentContent
from my_pa.application.embedding_sweep import IndexBudget, IndexSweep, round_robin
from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    _band,
    _semantic_constraint,
    _semantic_generation,
)
from my_pa.application.project_document_semantic import passage_project, project_outcome
from my_pa.bootstrap.local_model import pdi_semantic_composed
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.local_model import EmbedRequest, EmbedResult, JudgeRequest, JudgeResult
from my_pa.domain.project_documents.semantic import (
    HYBRID_TIER,
    LEXICAL_TAIL_TIER,
    Retrieval,
    hybrid_order,
    lexical_tail,
    semantic_score,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from tests.unit.test_embedding_sweep import _Repository as _SweepRepository

KIND: Final = SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE
NOW: Final = datetime(2026, 12, 12, tzinfo=UTC)
MODEL: Final = "embedder:test"
PRINCIPAL: Final = "prn_semanticbounds01"
PROJECT: Final = "prj_semanticbounds0001"
DATABASE: Final = "postgresql+psycopg://synthetic@127.0.0.1:1/synthetic"
REPO: Final = Path(__file__).resolve().parents[2]


class _Repository(_SweepRepository):
    def delete_other_models(self, principal_id: str, model: str, **_: object) -> int:
        return 0


class _Model:
    """Records every text sent; answers a constant vector."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.probes: list[bool] = []

    def available(self, *, fresh: bool = False) -> bool:
        self.probes.append(fresh)
        return True

    def embed(self, request: EmbedRequest) -> EmbedResult:
        self.calls.append(tuple(request.texts))
        return EmbedResult(
            vectors=tuple((1.0, 0.0) for _ in request.texts),
            model=MODEL,
            dims=2,
            truncated=tuple(False for _ in request.texts),
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise AssertionError

    @property
    def chars(self) -> int:
        return sum(len(text) for call in self.calls for text in call)


def _passages(project: str, count: int, size: int) -> dict[str, tuple[str, str]]:
    return {
        f"{project}:v_{n:04d}:0": ("pdi_passage_v1", f"{n:04d} " + "x" * (size - 5))
        for n in range(count)
    }


def _sweep(repository: _Repository, model: _Model, **budget: Any) -> IndexSweep:  # noqa: ANN401
    @contextmanager
    def session() -> Iterator[_Repository]:
        yield repository

    return IndexSweep(
        session=session,  # type: ignore[arg-type]
        model=model,
        model_name=MODEL,
        budget=IndexBudget(**budget),
        clock=lambda: NOW,
        kinds=(KIND,),
        group_of=passage_project,
    )


# --- the character budget ---------------------------------------------------------------


def test_no_batch_takes_a_pass_past_its_character_budget() -> None:
    repository = _Repository({KIND: _passages("prj_a", 40, 100)})
    model = _Model()
    sweep = _sweep(repository, model, max_chars=1_050)
    report = sweep.sweep(PRINCIPAL)
    # Ten 100-character passages fit; the eleventh would pass 1 050 and is never sent.
    assert model.chars == 1_000
    assert report.counts["sources_indexed"] == 10
    assert report.counts["budget_exhausted"] == 1
    again = sweep.sweep(PRINCIPAL)
    assert again.counts["sources_indexed"] == 10
    assert model.chars == 2_000


def test_one_source_larger_than_the_whole_budget_is_sent_alone_first() -> None:
    sources = _passages("prj_a", 1, 20_000) | _passages("prj_b", 3, 100)
    repository = _Repository({KIND: sources})
    model = _Model()
    report = _sweep(repository, model, max_chars=10_000).sweep(PRINCIPAL)
    # The oversized source goes first and alone; nothing follows it in that pass.
    assert report.counts["sources_indexed"] == 1
    assert report.counts["budget_exhausted"] == 1
    assert model.chars >= 20_000
    assert all(len(call) <= 32 for call in model.calls)


# --- the round-robin share and each project's own outcome ----------------------------------


def test_round_robin_takes_one_source_per_group_in_turn() -> None:
    todo = [("prj_a:1", "v"), ("prj_a:2", "v"), ("prj_a:3", "v"), ("prj_b:1", "v")]
    assert round_robin(todo, passage_project) == [
        ("prj_a:1", "v"),
        ("prj_b:1", "v"),
        ("prj_a:2", "v"),
        ("prj_a:3", "v"),
    ]


def test_a_large_project_does_not_starve_a_small_one() -> None:
    sources = _passages("prj_a", 30, 100) | _passages("prj_b", 3, 100)
    repository = _Repository({KIND: sources})
    report = _sweep(repository, _Model(), max_items=6).sweep(PRINCIPAL)
    assert report.groups["prj_a"]["sources_indexed"] == 3
    assert report.groups["prj_b"]["sources_indexed"] == 3
    assert project_outcome(report.groups["prj_b"], report.counts) == ("indexed", False)
    assert project_outcome(report.groups["prj_a"], report.counts) == ("budget_exhausted", False)


@pytest.mark.parametrize(
    ("own", "counts", "expected"),
    [
        ({}, {}, ("idle", False)),
        ({}, {"skipped_unavailable": 1}, ("idle", False)),
        ({"sources_pending": 2}, {"skipped_unavailable": 1}, ("model_unavailable", True)),
        (
            {"sources_pending": 2, "sources_indexed": 1},
            {"model_unavailable": 1},
            ("model_unavailable", True),
        ),
        (
            {"sources_pending": 2, "sources_indexed": 1},
            {"budget_exhausted": 1},
            ("budget_exhausted", False),
        ),
        ({"sources_pending": 2, "sources_indexed": 2}, {"budget_exhausted": 1}, ("indexed", False)),
        ({"sources_removed": 1}, {}, ("indexed", False)),
        ({"sources_pending": 1, "sources_failed": 1}, {}, ("sources_failed", True)),
    ],
)
def test_each_project_records_its_own_outcome(
    own: dict[str, int], counts: dict[str, int], expected: tuple[str, bool]
) -> None:
    assert project_outcome(own, counts) == expected


# --- hybrid bands ---------------------------------------------------------------------------


def test_the_bands_order_fused_then_lexical_tail_then_semantic_only() -> None:
    fused = hybrid_order(["a", "b"], {"a": 0.1, "c": 0.9}, {k: (k,) for k in "abc"})
    tail = lexical_tail([("d", 5_000_000), ("e", 0)])
    assert min(found.score for found in fused if found.lexical_rank) >= HYBRID_TIER
    assert max(found.score for found in tail) < HYBRID_TIER
    assert min(found.score for found in tail) >= LEXICAL_TAIL_TIER > semantic_score(1.0)
    assert [found.retrieval for found in tail] == [Retrieval.LEXICAL, Retrieval.LEXICAL]
    assert tail[0].score - tail[1].score == 5_000_000  # the lexical order, exactly
    assert [_band(found.score) for found in (*fused, *tail)] == [
        "fused",
        "fused",
        "others",
        "tail",
        "tail",
    ]


# --- the cursor generation and the constraint -----------------------------------------------


def _request(query: str, **fields: object) -> ContentSearchRequest:
    return ContentSearchRequest.build(project_id=PROJECT, query=query, **fields)


def test_the_cursor_generation_keys_on_model_text_and_index_not_the_vector() -> None:
    block = {"eligible_passages": 10, "indexed_passages": 9}
    one = _semantic_generation(MODEL, _request("Switchgear  RFI-012").query, block)
    assert one == _semantic_generation(MODEL, _request("switchgear rfi-012").query, block)
    assert one != _semantic_generation("other:model", _request("switchgear rfi-012").query, block)
    assert one != _semantic_generation(MODEL, _request("switchgear").query, block)
    grown = {"eligible_passages": 10, "indexed_passages": 10}
    assert one != _semantic_generation(MODEL, _request("switchgear rfi-012").query, grown)


def test_match_all_constrains_on_every_required_group_and_auto_on_identifiers() -> None:
    every, name = _semantic_constraint(_request("trenching RFI-012", match="all"))
    assert name == "all_required_groups"
    assert every is not None and len(every.required) == 2
    identifiers, name = _semantic_constraint(_request("trenching RFI-012"))
    assert name == "identifiers"
    assert identifiers is not None and len(identifiers.required) == 1
    assert _semantic_constraint(_request("trenching")) == (None, None)


# --- the query is embedded only when it can serve -------------------------------------------


def _prepared(command: object, model: _Model, *, ready: bool, **kwargs: Any) -> tuple[Any, bool]:  # noqa: ANN401
    with service_module._semantic_query_prepared(
        command, model, None, pdi_semantic=True, pdi_ready=lambda _project: ready, **kwargs
    ):
        return service_module._PREPARED_QUERY.get(), service_module._PDI_QUERY_SKIPPED.get()


def _search(**fields: object) -> SearchProjectDocumentContent:
    return SearchProjectDocumentContent(project_id=PROJECT, query="switchgear", **fields)  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_a_ready_project_query_is_embedded_before_the_transaction(mode: str) -> None:
    model = _Model()
    prepared, skipped = _prepared(_search(mode=mode), model, ready=True)
    assert model.calls == [("switchgear",)]
    assert prepared is not None and prepared.for_query == "switchgear"
    assert skipped is False


def test_a_project_not_enabled_or_not_ready_never_wakes_the_model() -> None:
    model = _Model()
    prepared, skipped = _prepared(_search(mode="hybrid"), model, ready=False)
    assert (model.calls, model.probes) == ([], [])
    assert prepared is None and skipped is True


@pytest.mark.parametrize(
    "command",
    [_search(mode="lexical"), _search(mode="semantic", versions="historical")],
    ids=["lexical", "historical"],
)
def test_lexical_and_historical_searches_are_never_embedded(command: object) -> None:
    model = _Model()
    assert _prepared(command, model, ready=True) == (None, False)
    assert model.calls == []


def test_a_remote_caller_without_the_grant_is_never_embedded() -> None:
    model = _Model()
    with service_module._semantic_query_prepared(
        _search(mode="semantic"), model, frozenset(), pdi_semantic=True, pdi_ready=lambda _: True
    ):
        assert service_module._PREPARED_QUERY.get() is None
    assert model.calls == []


def test_the_read_receives_the_prepared_vector_and_the_skip() -> None:
    owner = SimpleNamespace(
        _pdi_semantic_enabled=True, _local_model=_Model(), _local_model_embed_model=MODEL
    )
    command = _search(mode="hybrid")
    pdi_semantics = service_module.ApplicationService._pdi_semantics
    with service_module._semantic_query_prepared(
        command, owner._local_model, None, pdi_semantic=True, pdi_ready=lambda _: True
    ):
        found = pdi_semantics(owner, command)  # type: ignore[arg-type]
    assert found is not None
    assert (found.model, found.for_query, found.query_vector, found.skipped) == (
        MODEL,
        "switchgear",
        (1.0, 0.0),
        False,
    )
    with service_module._semantic_query_prepared(
        command, owner._local_model, None, pdi_semantic=True, pdi_ready=lambda _: False
    ):
        skipped = pdi_semantics(owner, command)  # type: ignore[arg-type]
    assert skipped is not None and skipped.query_vector is None and skipped.skipped
    assert (
        pdi_semantics(SimpleNamespace(**{**vars(owner), "_pdi_semantic_enabled": False}), command)
        is None
    )  # type: ignore[arg-type]


# --- one composition predicate ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "model", "restricted", "expected"),
    [
        (True, True, False, True),
        (True, True, True, False),
        (True, False, False, False),
        (False, True, False, False),
    ],
)
def test_semantic_scoring_is_composed_only_with_the_switch_and_the_model(
    switch: bool, model: bool, restricted: bool, expected: bool
) -> None:
    settings = SimpleNamespace(pdi_semantic_enabled=switch, local_model_enabled=model)
    assert pdi_semantic_composed(settings, restricted=restricted) is expected  # type: ignore[arg-type]


def test_the_gateway_and_the_worker_compose_by_the_one_predicate() -> None:
    gateway = (REPO / "src/my_pa/bootstrap/gateway.py").read_text(encoding="utf-8")
    worker = (REPO / "apps/worker.py").read_text(encoding="utf-8")
    assert "pdi_semantic_enabled=pdi_semantic_composed(\n" in gateway
    assert "restricted=data_engine is not None" in gateway
    assert "if pdi_semantic_composed(settings):" in worker
    # A real `Settings` reads the same two fields the predicate does.
    assert pdi_semantic_composed(Settings(database_url=DATABASE)) is False

"""WP-PDI-4 cycle 2: hybrid paging past the fused pool, isolation, constraints, purge.

The `database` tier on a disposable head-migrated clone, with the deterministic
concept embedder of `test_project_document_semantic` (no model runtime). Every
name, id, eTag and passage here is SYNTHETIC.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import func, select

from my_pa.application.errors import NotFoundError
from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    PassageSemantics,
    ProjectDocumentReads,
)
from my_pa.domain.project_documents.reads import MatchMode, parse_query
from my_pa.domain.project_documents.semantic import LEXICAL_POOL
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    embedding_chunks,
    project_document_semantic_states,
)
from tests.database.test_project_document_reads import (
    ALL,
    CONTENT,
    ENRICHMENT,
    INDEX,
    OTHER,
    _ready,
    _second_scene,
)
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_semantic import (
    MODEL,
    NOW,
    ConceptModel,
    concept_vector,
    semantic_index,
)
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Item, two_libraries

pytestmark = pytest.mark.database

#: Lexical matches for `concrete`: the fused pool and more than two pages past it.
MATCHING_ITEMS: Final = 60
PER_ITEM: Final = 5


def _call(
    scene: Scene,
    request: ContentSearchRequest,
    semantic: PassageSemantics | None,
    *,
    principal: str = PRINCIPAL,
) -> dict[str, Any]:
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=principal,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            semantic=semantic,
        )
        result: dict[str, Any] = reads.content_search(request)
        return result


def _semantics(query: str, *, nudge: float = 0.0) -> PassageSemantics:
    vector = concept_vector(query)
    return PassageSemantics(
        model=MODEL, for_query=query, query_vector=(vector[0] + nudge, *vector[1:])
    )


def _search(scene: Scene, query: str, **fields: object) -> dict[str, Any]:
    request = ContentSearchRequest.build(project_id=scene.project_id, query=query, **fields)
    return _call(scene, request, _semantics(query))


def _many(scene: Scene) -> None:
    """60 items of 5 `concrete` passages each, and one item of 5 without the word."""
    team = (
        *(
            Item(f"C-{i}", f"Team/Concrete/Pour {i}.pdf", f"etag-c{i}")
            for i in range(MATCHING_ITEMS)
        ),
        Item("S-1", "Team/Electrical/Switchgear.pdf", "etag-s1"),
    )
    idx = scene.project.index(two_libraries(team, ()), observed="2026-12-01T00:00:00Z")
    enr = scene.project.enrichment({}, dependency=idx, observed="2026-12-01T00:00:00Z")
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    objects = [
        scene.project.content_object(
            "Team",
            f"C-{i}",
            f"etag-c{i}",
            tuple(
                (f"page:{j + 1}", f"Concrete pour note {i}.{j} for the slab.")
                for j in range(PER_ITEM)
            ),
        )
        for i in range(MATCHING_ITEMS)
    ]
    objects.append(
        scene.project.content_object(
            "Team",
            "S-1",
            "etag-s1",
            tuple(
                (f"page:{j + 1}", f"Switchgear panel {j} with conduit.") for j in range(PER_ITEM)
            ),
        )
    )
    scene.project.point(
        CONTENT, scene.project.content([o.upsert() for o in objects], objects, index=idx)
    )
    scene.register(enable=ALL)
    scene.settle()
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"


def test_hybrid_pages_every_lexical_match_past_the_pool_before_any_semantic_only_hit(
    scene: Scene,
) -> None:
    _many(scene)
    matches = MATCHING_ITEMS * PER_ITEM
    assert matches > LEXICAL_POOL
    hits: list[dict[str, Any]] = []
    cursor = None
    pages = 0
    while True:
        request = ContentSearchRequest.build(
            project_id=scene.project_id, query="concrete", mode="hybrid", limit=30, cursor=cursor
        )
        # Each page's query vector differs in the last digits: the cursor still holds.
        page = _call(scene, request, _semantics("concrete", nudge=pages * 1e-5))
        assert page["cursor_state"] is None, pages
        assert "hybrid_lexical_pool_truncated" not in page["warnings"]
        hits.extend(page["hits"])
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    keys = [(hit["item_id"], hit["locator"]) for hit in hits]
    assert len(keys) == len(set(keys)) == matches + PER_ITEM
    # Every lexical match comes first, the fused pool then the lexical tail...
    assert all(item.startswith("C-") for item, _ in keys[:matches])
    assert [hit["retrieval"] for hit in hits[:LEXICAL_POOL]] == ["hybrid"] * LEXICAL_POOL
    assert {hit["retrieval"] for hit in hits[LEXICAL_POOL:matches]} == {"lexical"}
    # ...and only then the semantic-only passages.
    assert {item for item, _ in keys[matches:]} == {"S-1"}
    assert {hit["retrieval"] for hit in hits[matches:]} == {"semantic"}
    scores = [hit["score"] for hit in hits]
    assert scores == sorted(scores, reverse=True)
    # The same lexical matches as lexical mode.
    lexical: set[tuple[str, str]] = set()
    cursor = None
    while True:
        page = _search(scene, "concrete", limit=30, cursor=cursor)
        lexical |= {(hit["item_id"], hit["locator"]) for hit in page["hits"]}
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert lexical == set(keys[:matches])


def test_semantic_candidates_never_cross_a_project_or_a_principal(
    scene: Scene, tmp_path: Path
) -> None:
    _ready(scene)
    other = _second_scene(scene, tmp_path)
    service = semantic_index(scene.engine, ConceptModel())
    for project_id in (scene.project_id, other.project_id):
        assert service.set_enabled(PRINCIPAL, project_id, enabled=True)
    report = service.run(PRINCIPAL)
    assert set(report.outcomes.values()) == {"indexed"}
    for mode in ("semantic", "hybrid"):
        mine = _search(scene, "switchgear", mode=mode)["hits"]
        assert mine and "etag-x1" not in {hit["source_etag"] for hit in mine}, mode
        theirs = _search(other, "switchgear", mode=mode)["hits"]
        assert {hit["source_etag"] for hit in theirs} == {"etag-x1"}, mode
    # Another Principal: the project is not found, and the repository yields nothing.
    request = ContentSearchRequest.build(
        project_id=scene.project_id, query="switchgear", mode="semantic"
    )
    with pytest.raises(NotFoundError):
        _call(scene, request, _semantics("switchgear"), principal=OTHER)
    with scene.engine.connect() as connection:
        found, truncated = SqlProjectDocumentReads(connection).semantic_candidates(
            OTHER,
            scene.project_id,
            query_vector=concept_vector("switchgear"),
            model=MODEL,
            drive_id=None,
            item_id=None,
            prefer=parse_query("switchgear", MatchMode.AUTO),
            must_match=None,
            candidate_limit=100,
            keep=10,
        )
    assert (found, truncated) == ([], False)


def test_the_constraint_holds_in_semantic_mode_and_under_match_all(
    scene: Scene,
) -> None:
    _ready(scene)
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    service.run(PRINCIPAL)
    # Semantic mode applies the identifier constraint too: meaning cannot stand in.
    exact = _search(scene, "excavation RFI-012", mode="semantic")
    assert (exact["mode_applied"], exact["hits"]) == ("semantic", [])
    assert exact["semantic_constraint"] == "identifiers"
    # Without it, the earthwork passage answers by meaning alone.
    assert _search(scene, "excavation", mode="semantic")["hits"]
    # `match = all`: a passage found by meaning must hold every required group.
    every = _search(scene, "trenching utility", mode="hybrid", match="all")
    assert every["semantic_constraint"] == "all_required_groups"
    assert every["hits"]
    for hit in every["hits"]:
        assert hit["retrieval"] != "semantic"
    loose = _search(scene, "trenching switchgear", mode="semantic", match="all")
    assert loose["hits"] == []


def test_a_lexical_search_never_counts_the_live_coverage(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready(scene)
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    service.run(PRINCIPAL)
    calls: list[str] = []
    real = SqlProjectDocumentReads.semantic_coverage

    def counted(self: SqlProjectDocumentReads, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        calls.append("coverage")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(SqlProjectDocumentReads, "semantic_coverage", counted)
    lexical = _search(scene, "switchgear")
    assert calls == []
    assert lexical["semantic"]["counts"] == "last_pass"
    assert lexical["semantic"]["readiness"] == "ready"
    hybrid = _search(scene, "switchgear", mode="hybrid")
    assert calls == ["coverage"]
    assert hybrid["semantic"]["counts"] == "live"


def test_purge_refuses_an_enabled_project_then_removes_its_rows_and_state(
    scene: Scene,
) -> None:
    _ready(scene)
    service = semantic_index(scene.engine, ConceptModel())
    assert service.purge(PRINCIPAL, scene.project_id) == "not_found"
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    service.run(PRINCIPAL)

    def rows() -> tuple[int, int]:
        chunks = scene.scalar(
            select(func.count()).where(embedding_chunks.c.source_kind == "project_document_passage")
        )
        states = scene.scalar(select(func.count()).select_from(project_document_semantic_states))
        return chunks, states

    built = rows()
    assert built[0] > 0 and built[1] == 1
    assert service.purge(PRINCIPAL, scene.project_id) == "still_enabled"
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=False)
    assert service.purge(PRINCIPAL, scene.project_id) == built
    assert rows() == (0, 0)

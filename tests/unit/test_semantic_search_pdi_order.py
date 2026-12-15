"""WP-PDI-16 (N5): `knowledge.semantic_search` keeps PDI ranking v4's passage order."""

from __future__ import annotations

from my_pa.application.semantic_search import _merge_in_order


def _hit(source: str, score: float) -> dict[str, object]:
    return {"source_id": source, "score": score}


def test_the_passages_keep_their_own_order_whatever_their_cosines() -> None:
    shared = [_hit("s1", 0.9), _hit("s2", 0.5)]
    # Ranking v4 put p-best first although its cosine is lower than p-near's.
    passages = [_hit("p-best", 0.6), _hit("p-near", 0.7), _hit("p-last", 0.1)]
    merged = [hit["source_id"] for hit in _merge_in_order(shared, passages)]
    assert merged == ["s1", "p-best", "p-near", "s2", "p-last"]
    assert [s for s in merged if s.startswith("p-")] == ["p-best", "p-near", "p-last"]


def test_equal_scores_keep_the_shared_hit_first_and_nothing_is_lost() -> None:
    merged = _merge_in_order([_hit("s", 0.5)], [_hit("p", 0.5)])
    assert [hit["source_id"] for hit in merged] == ["s", "p"]
    assert _merge_in_order([], [_hit("p", 0.1)]) == [_hit("p", 0.1)]
    assert _merge_in_order([_hit("s", 0.1)], []) == [_hit("s", 0.1)]


def test_semantic_search_serves_the_passages_in_their_pdi_order() -> None:
    from my_pa.application.semantic_search import (
        KindAdmission,
        PassageAnswer,
        SemanticSearchRequest,
        SemanticSourceKind,
        semantic_search,
    )

    kind = SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE
    request = SemanticSearchRequest.build(
        query="pump control",
        source_kinds=[kind.value],
        project_id="prj_semanticorder01",
        from_utc=None,
        to_utc=None,
        include_derived=False,
        limit=10,
    )
    # Ranking v4's order; a cosine sort would put p-near first.
    passages = (_hit("p-best", 0.6), _hit("p-near", 0.7), _hit("p-last", 0.1))
    answer = semantic_search(
        request,
        principal_id="prn_semanticorder01",
        admission=KindAdmission(searched=(kind,), excluded=()),
        model=None,
        embed_model="embedder:test",
        index=None,
        remote=False,
        project_documents=lambda _request, _vector: PassageAnswer(passages, (), {"state": "ok"}),
    )
    hits = answer["hits"]
    assert isinstance(hits, list)
    assert [hit["source_id"] for hit in hits] == ["p-best", "p-near", "p-last"]

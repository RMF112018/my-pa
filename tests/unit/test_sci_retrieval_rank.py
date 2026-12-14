"""SCI-WP07 slice 1: deterministic ranking, exact fusion and bounded expansion (SCI-T042).

Oracles are hand-computed: with `rrf_k = 60`, rank 1 contributes 1/61, rank 2
1/62, rank 3 1/63. All data is synthetic and invented.
"""

from __future__ import annotations

from fractions import Fraction

import pytest

from my_pa.domain.sci_retrieval.facts import Candidate, Edge, RetrievalInputError, RetrievalMethod
from my_pa.domain.sci_retrieval.rank import Provenance, Ranked, fuse, lanes, rank
from my_pa.domain.sci_retrieval.scope import admit
from tests.unit.sci_retrieval_scene import OTHER, bounds, cand, edge, query


def summary(results: tuple[Ranked, ...]) -> list[tuple[str, str, Fraction, str, int]]:
    return [
        (
            item.candidate.source_id,
            item.candidate.locator,
            item.fused,
            item.provenance.value,
            item.hops,
        )
        for item in results
    ]


def hybrid_pool() -> list[Candidate]:
    return [
        cand("rec-1", source_kind="record", method="exact", score=1),
        cand("doc-1", method="lexical", score=9),
        cand("doc-2", method="lexical", score=5),
        cand("rec-1", source_kind="record", method="lexical", score=3),
        cand("doc-2", method="vector", score="0.90"),
        cand("doc-1", method="vector", score="0.80"),
    ]


def test_lanes_order_by_raw_score_then_passage_id() -> None:
    ordered = lanes(admit(hybrid_pool(), query()))
    assert {method.value: [p[0] for p in passages] for method, passages in ordered.items()} == {
        "exact": ["rec-1"],
        "lexical": ["doc-1", "doc-2", "rec-1"],
        "vector": ["doc-2", "doc-1"],
    }


def test_hybrid_fusion_is_exact_reciprocal_rank() -> None:
    fused = fuse(lanes(admit(hybrid_pool(), query())), 60)
    assert fused == {
        ("rec-1", "v1", "p1"): Fraction(124, 3843),  # 1/61 + 1/63
        ("doc-1", "v1", "p1"): Fraction(123, 3782),  # 1/61 + 1/62
        ("doc-2", "v1", "p1"): Fraction(123, 3782),  # 1/62 + 1/61
    }


def test_authority_tier_then_fused_score_then_passage_id() -> None:
    results = rank(hybrid_pool(), [], query())
    assert summary(results) == [
        ("rec-1", "p1", Fraction(124, 3843), "direct", 0),  # tier 0 (record) first
        ("doc-1", "p1", Fraction(123, 3782), "direct", 0),  # tie on fused: id decides
        ("doc-2", "p1", Fraction(123, 3782), "direct", 0),
    ]
    assert [m.value for m in results[0].methods] == ["exact", "lexical"]
    assert [(m.value, str(s)) for m, s in results[1].scores] == [
        ("lexical", "9"),
        ("vector", "0.80"),
    ]


def test_ranking_is_stable_under_input_order() -> None:
    pool = hybrid_pool()
    assert rank(pool, [], query()) == rank(list(reversed(pool)), [], query())


def test_equal_lane_scores_break_ties_by_passage_id() -> None:
    pool = [cand("b-doc", score=5), cand("a-doc", score=5), cand("c-doc", score=5)]
    assert summary(rank(pool, [], query())) == [
        ("a-doc", "p1", Fraction(1, 61), "direct", 0),
        ("b-doc", "p1", Fraction(1, 62), "direct", 0),
        ("c-doc", "p1", Fraction(1, 63), "direct", 0),
    ]


def test_a_repeated_passage_keeps_its_best_lane_score() -> None:
    pool = [cand("doc-1", score=2), cand("doc-1", score=8), cand("doc-2", score=5)]
    assert [(r.candidate.source_id, r.fused) for r in rank(pool, [], query())] == [
        ("doc-1", Fraction(1, 61)),
        ("doc-2", Fraction(1, 62)),
    ]


def test_one_result_per_source_its_best_passage() -> None:
    pool = [
        cand("doc-1", locator="p2", score=4),
        cand("doc-1", locator="p1", score=9),
        cand("doc-2", score=6),
    ]
    assert summary(rank(pool, [], query())) == [
        ("doc-1", "p1", Fraction(1, 61), "direct", 0),
        ("doc-2", "p1", Fraction(1, 62), "direct", 0),
    ]


def test_scope_is_applied_before_ranking() -> None:
    """Out-of-scope, staged and later-indexed items never occupy a lane rank."""
    allowed = [cand("doc-2", score=5)]
    hidden = [
        cand("doc-1", score=9, project=OTHER),
        cand("doc-0", score=99, status="staged"),
        cand("doc-3", score=50, indexed_at="2027-03-01T00:00"),
    ]
    assert summary(rank(hidden + allowed, [], query())) == [
        ("doc-2", "p1", Fraction(1, 61), "direct", 0)
    ]


def expansion_pool() -> list[Candidate]:
    return [
        cand("doc-1", score=9),
        cand("mail-1", source_kind="email", method="relationship", score=4),
        cand("doc-4", method="relationship", score=1),
        cand("doc-5", method="relationship", score=1),
        cand("rec-2", source_kind="record", method="relationship", score=2),
        cand("doc-9", method="relationship", score=50, project=OTHER),
        cand("doc-3", method="relationship", score=7),
        cand("doc-7", method="relationship", score=70),  # no edge reaches it
    ]


def expansion_edges(rec_label: str = "proposed") -> list[Edge]:
    return [
        edge("doc-1", "mail-1"),
        edge("mail-1", "doc-4", relation="attached_to"),
        edge("doc-4", "doc-5"),  # a third hop
        edge("doc-1", "rec-2", label=rec_label, relation="same_subject"),
        edge("doc-1", "doc-9"),  # out of scope
        edge("doc-9", "doc-3"),  # only through the out-of-scope source
    ]


def test_relationship_expansion_is_bounded_and_labeled() -> None:
    results = rank(expansion_pool(), expansion_edges(), query())
    assert summary(results) == [
        ("doc-1", "p1", Fraction(1, 61), "direct", 0),
        ("doc-4", "p1", Fraction(1, 62), "via_accepted_edge", 2),
        ("mail-1", "p1", Fraction(1, 61), "via_accepted_edge", 1),
        ("rec-2", "p1", Fraction(1, 61), "via_proposed_edge", 1),
    ]
    assert [e.canonical() for e in results[1].chain] == [
        {"src": "doc-1", "dst": "mail-1", "label": "accepted", "relation": "references"},
        {"src": "mail-1", "dst": "doc-4", "label": "accepted", "relation": "attached_to"},
    ]


def test_a_proposed_edge_never_outranks_direct_evidence() -> None:
    """A tier-0 record reached by a proposed edge stays below a tier-3 direct email."""
    pool = [
        cand("mail-9", source_kind="email", score=1),
        cand("rec-2", source_kind="record", method="relationship", score=99),
    ]
    proposed = rank(pool, [edge("mail-9", "rec-2", label="proposed")], query())
    assert [(r.candidate.source_id, r.provenance.value) for r in proposed] == [
        ("mail-9", "direct"),
        ("rec-2", "via_proposed_edge"),
    ]
    accepted = rank(pool, [edge("mail-9", "rec-2")], query())
    assert [(r.candidate.source_id, r.provenance.value) for r in accepted] == [
        ("rec-2", "via_accepted_edge"),
        ("mail-9", "direct"),
    ]


def test_candidate_versus_accepted_edge() -> None:
    proposed = {
        r.candidate.source_id: r for r in rank(expansion_pool(), expansion_edges(), query())
    }
    accepted = {
        r.candidate.source_id: r
        for r in rank(expansion_pool(), expansion_edges("accepted"), query())
    }
    assert proposed["rec-2"].provenance is Provenance.VIA_PROPOSED_EDGE
    assert accepted["rec-2"].provenance is Provenance.VIA_ACCEPTED_EDGE
    assert [
        r.candidate.source_id for r in rank(expansion_pool(), expansion_edges("accepted"), query())
    ] == [
        "rec-2",  # tier 0
        "doc-1",
        "doc-4",
        "mail-1",
    ]


def test_an_edge_never_grants_access() -> None:
    results = rank(expansion_pool(), expansion_edges(), query())
    found = {r.candidate.source_id for r in results}
    named = {e.src for r in results for e in r.chain} | {e.dst for r in results for e in r.chain}
    assert "doc-9" not in found | named  # the out-of-scope target and node
    assert "doc-3" not in found  # reachable only through the out-of-scope node


def test_an_out_of_scope_edge_target_is_admitted_once_in_scope() -> None:
    q = query(grants=["proj-alpha", OTHER], cross_project={"requested": True, "authorized": True})
    found = [r.candidate.source_id for r in rank(expansion_pool(), expansion_edges(), q)]
    assert "doc-9" in found and "doc-3" in found


def test_a_relationship_candidate_without_an_edge_is_never_returned() -> None:
    found = {r.candidate.source_id for r in rank(expansion_pool(), expansion_edges(), query())}
    assert "doc-7" not in found
    assert rank([cand("doc-7", method="relationship", score=70)], [], query()) == ()


def test_max_hops_and_max_expansion_bound_the_walk() -> None:
    one_hop = rank(expansion_pool(), expansion_edges(), query(bounds=bounds(max_hops=1)))
    assert [r.candidate.source_id for r in one_hop] == ["doc-1", "mail-1", "rec-2"]
    three = rank(expansion_pool(), expansion_edges(), query(bounds=bounds(max_hops=3)))
    assert [(r.candidate.source_id, r.hops) for r in three] == [
        ("doc-1", 0),
        ("doc-4", 2),
        ("doc-5", 3),
        ("mail-1", 1),
        ("rec-2", 1),
    ]
    capped = rank(expansion_pool(), expansion_edges(), query(bounds=bounds(max_expansion=1)))
    assert [r.candidate.source_id for r in capped] == ["doc-1", "mail-1"]
    none = rank(expansion_pool(), expansion_edges(), query(bounds=bounds(max_hops=0)))
    assert [r.candidate.source_id for r in none] == ["doc-1"]


def test_a_directly_found_source_keeps_direct_provenance() -> None:
    pool = [cand("doc-1", score=9), cand("doc-2", score=3), cand("doc-2", method="relationship")]
    results = rank(pool, [edge("doc-1", "doc-2")], query())
    assert [(r.candidate.source_id, r.provenance.value, r.hops) for r in results] == [
        ("doc-1", "direct", 0),
        ("doc-2", "direct", 0),
    ]


def test_relationship_lane_needs_its_method_eligible() -> None:
    q = query(methods=["lexical"])
    assert [r.candidate.source_id for r in rank(expansion_pool(), expansion_edges(), q)] == [
        "doc-1"
    ]
    assert RetrievalMethod.RELATIONSHIP not in q.methods


def test_non_edges_are_refused() -> None:
    with pytest.raises(RetrievalInputError) as raised:
        rank([cand()], [("doc-1", "doc-2")], query())  # type: ignore[list-item]
    assert raised.value.code == "edge_invalid"

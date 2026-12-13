"""SCI-R042: deterministic ranking, exact hybrid fusion and bounded relationship expansion.

Everything here runs on `scope.admit` output only; `rank` calls it first.

* Lanes: each direct lane (exact, lexical, vector) orders its passages by the
  lane's own raw score, highest first, then by passage id. A passage found
  twice in one lane keeps its best score. Raw scores are never compared
  across lanes.
* Hybrid fusion: reciprocal rank fusion with exact `Fraction` arithmetic,
  `fused = sum(1 / (rrf_k + rank))` over the lanes that found the passage
  (rank is 1-based). No float.
* Relationship expansion: a bounded search (at most `max_hops` edges, at most
  `max_expansion` added sources) from the sources found directly. It walks
  only through admitted sources, so an edge never grants access and a chain
  never names a source outside the principal's scope. A source reached over
  accepted edges only is `via_accepted_edge` and joins the fusion as the
  relationship lane (ordered by hops, then raw score, then passage id). A
  source reachable only through a proposed edge is `via_proposed_edge`
  (candidate provenance): it is listed after every direct and accepted-edge
  result and can never outrank evidence found directly. Only `relationship`
  lane passages of a reached source are added.
* Order: proposed-edge results last (fused among themselves, by the same rule
  as the accepted relationship lane), then evidence authority tier (lower is
  more authoritative), then fused score (higher first), then hops, then
  passage id. One result per source: its best passage.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.sci_retrieval.facts import (
    DIRECT_METHODS,
    Candidate,
    Edge,
    EdgeLabel,
    Query,
    RetrievalInputError,
    RetrievalMethod,
)
from my_pa.domain.sci_retrieval.scope import admit

__all__ = ["Provenance", "Ranked", "expand", "fuse", "lanes", "rank"]

Passage = tuple[str, str, str]
Chain = tuple[Edge, ...]


class Provenance(StrEnum):
    DIRECT = "direct"
    VIA_ACCEPTED_EDGE = "via_accepted_edge"
    VIA_PROPOSED_EDGE = "via_proposed_edge"


_METHOD_ORDER: Final = tuple(RetrievalMethod)


@dataclass(frozen=True, slots=True)
class Ranked:
    """One ranked result: the best passage of one source, with its provenance."""

    candidate: Candidate
    methods: tuple[RetrievalMethod, ...]
    scores: tuple[tuple[RetrievalMethod, Decimal], ...]
    fused: Fraction
    provenance: Provenance
    chain: Chain

    @property
    def hops(self) -> int:
        return len(self.chain)

    def order(self) -> tuple[bool, int, Fraction, int, Passage]:
        return (
            self.provenance is Provenance.VIA_PROPOSED_EDGE,
            self.candidate.tier,
            -self.fused,
            self.hops,
            self.candidate.passage,
        )


def _best(candidates: Iterable[Candidate]) -> dict[tuple[RetrievalMethod, Passage], Candidate]:
    best: dict[tuple[RetrievalMethod, Passage], Candidate] = {}
    for item in candidates:
        slot = (item.method, item.passage)
        held = best.get(slot)
        if held is None or item.score > held.score:
            best[slot] = item
    return best


def lanes(admitted: Iterable[Candidate]) -> dict[RetrievalMethod, tuple[Passage, ...]]:
    """Per direct lane: passages by raw score (highest first), then by passage id."""
    best = _best(item for item in admitted if item.method in DIRECT_METHODS)
    ordered: dict[RetrievalMethod, tuple[Passage, ...]] = {}
    for method in _METHOD_ORDER:
        entries = [item for (lane, _), item in best.items() if lane is method]
        if entries:
            entries.sort(key=lambda item: (-item.score, item.passage))
            ordered[method] = tuple(item.passage for item in entries)
    return ordered


def fuse(
    ranked_lanes: Mapping[RetrievalMethod, tuple[Passage, ...]], k: int
) -> dict[Passage, Fraction]:
    """Exact reciprocal rank fusion: `sum(Fraction(1, k + rank))`, rank 1-based."""
    fused: dict[Passage, Fraction] = {}
    for passages in ranked_lanes.values():
        for position, passage in enumerate(passages, start=1):
            fused[passage] = fused.get(passage, Fraction(0)) + Fraction(1, k + position)
    return fused


def _search(
    origins: Mapping[str, Chain],
    edges: tuple[Edge, ...],
    labels: frozenset[EdgeLabel],
    nodes: frozenset[str],
    max_hops: int,
) -> dict[str, Chain]:
    chains = dict(origins)
    frontier = sorted(origins)
    while frontier:
        reached: list[str] = []
        for node in frontier:
            if len(chains[node]) >= max_hops:
                continue
            for edge in edges:
                if edge.src != node or edge.label not in labels:
                    continue
                if edge.dst not in nodes or edge.dst in chains:
                    continue
                chains[edge.dst] = (*chains[node], edge)
                reached.append(edge.dst)
        frontier = sorted(reached)
    return chains


def expand(
    admitted: tuple[Candidate, ...], edges: Iterable[Edge], query: Query
) -> dict[str, tuple[Provenance, Chain]]:
    """Sources added by bounded expansion from the directly found sources."""
    edge_list = tuple(edges)
    if not all(isinstance(edge, Edge) for edge in edge_list):
        raise RetrievalInputError("edge_invalid", "edges")
    bounds = query.bounds
    if bounds.max_hops == 0 or bounds.max_expansion == 0:
        return {}
    ordered = tuple(sorted(set(edge_list), key=Edge.sort_key))
    nodes = frozenset(item.source_id for item in admitted)
    targets = frozenset(
        item.source_id for item in admitted if item.method is RetrievalMethod.RELATIONSHIP
    )
    direct = {item.source_id: () for item in admitted if item.method in DIRECT_METHODS}
    accepted = _search(direct, ordered, frozenset({EdgeLabel.ACCEPTED}), nodes, bounds.max_hops)
    every = _search(accepted, ordered, frozenset(EdgeLabel), nodes, bounds.max_hops)
    found: list[tuple[Provenance, Chain, str]] = []
    for source, chain in every.items():
        if source in direct or source not in targets:
            continue
        provenance = (
            Provenance.VIA_ACCEPTED_EDGE if source in accepted else Provenance.VIA_PROPOSED_EDGE
        )
        found.append((provenance, chain, source))
    found.sort(
        key=lambda entry: (entry[0] is Provenance.VIA_PROPOSED_EDGE, len(entry[1]), entry[2])
    )
    return {
        source: (provenance, chain) for provenance, chain, source in found[: bounds.max_expansion]
    }


def _results(
    best: Mapping[tuple[RetrievalMethod, Passage], Candidate],
    fused: Mapping[Passage, Fraction],
    origin: Mapping[str, tuple[Provenance, Chain]],
) -> list[Ranked]:
    by_passage: dict[Passage, list[Candidate]] = {}
    for item in best.values():
        by_passage.setdefault(item.passage, []).append(item)
    results: list[Ranked] = []
    for passage, found in by_passage.items():
        found.sort(key=lambda item: _METHOD_ORDER.index(item.method))
        provenance, chain = origin.get(passage[0], (Provenance.DIRECT, ()))
        results.append(
            Ranked(
                candidate=found[0],
                methods=tuple(item.method for item in found),
                scores=tuple((item.method, item.score) for item in found),
                fused=fused.get(passage, Fraction(0)),
                provenance=provenance,
                chain=chain,
            )
        )
    return results


def _relationship_lane(
    best: Mapping[tuple[RetrievalMethod, Passage], Candidate],
    added: Mapping[str, tuple[Provenance, Chain]],
    provenance: Provenance,
) -> tuple[Passage, ...]:
    """Relationship passages of one provenance: by hops, then raw score, then passage id."""
    entries = [item for item in best.values() if added[item.source_id][0] is provenance]
    entries.sort(key=lambda item: (len(added[item.source_id][1]), -item.score, item.passage))
    return tuple(item.passage for item in entries)


def rank(
    candidates: Iterable[Candidate], edges: Iterable[Edge], query: Query
) -> tuple[Ranked, ...]:
    """Admit, rank, fuse and expand; one result (the best passage) per source."""
    admitted = admit(candidates, query)
    direct_lanes = lanes(admitted)
    added = expand(admitted, edges, query)
    relation_best = _best(
        item
        for item in admitted
        if item.method is RetrievalMethod.RELATIONSHIP and item.source_id in added
    )
    accepted_lane = _relationship_lane(relation_best, added, Provenance.VIA_ACCEPTED_EDGE)
    all_lanes = dict(direct_lanes)
    if accepted_lane:
        all_lanes[RetrievalMethod.RELATIONSHIP] = accepted_lane
    fused = fuse(all_lanes, query.bounds.rrf_k)
    proposed_lane = _relationship_lane(relation_best, added, Provenance.VIA_PROPOSED_EDGE)
    # Proposed-edge results are fused on their own: they never join the direct fusion.
    fused.update(fuse({RetrievalMethod.RELATIONSHIP: proposed_lane}, query.bounds.rrf_k))
    direct_best = {
        slot: item for slot, item in _best(admitted).items() if item.method in DIRECT_METHODS
    }
    results = _results({**direct_best, **relation_best}, fused, added)
    results.sort(key=Ranked.order)
    seen: set[str] = set()
    per_source: list[Ranked] = []
    for result in results:
        if result.candidate.source_id not in seen:
            seen.add(result.candidate.source_id)
            per_source.append(result)
    return tuple(per_source)

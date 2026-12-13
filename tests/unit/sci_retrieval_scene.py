"""Synthetic, invented builders for the SCI-WP07 retrieval tests (no real project data)."""

from __future__ import annotations

from my_pa.domain.sci_retrieval.facts import (
    Candidate,
    Edge,
    Query,
    parse_candidate,
    parse_edge,
    parse_query,
)

HOME = "proj-alpha"
OTHER = "proj-beta"
FOREIGN = "proj-gamma"
AS_OF = "2027-02-01T00:00"


def cand_doc(source_id: str = "doc-1", **overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "source_kind": "document",
        "source_id": source_id,
        "version": "v1",
        "project": HOME,
        "role": "engineer",
        "locator": "p1",
        "indexed_at": "2027-01-10T09:00",
        "available_from": "2027-01-10T09:00",
        "status": "current",
        "method": "lexical",
        "score": 10,
        "excerpt": "synthetic passage text",
    }
    document.update(overrides)
    return document


def cand(source_id: str = "doc-1", **overrides: object) -> Candidate:
    return parse_candidate(cand_doc(source_id, **overrides))


def edge(src: str, dst: str, label: str = "accepted", relation: str = "references") -> Edge:
    return parse_edge({"src": src, "dst": dst, "label": label, "relation": relation})


def query_doc(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "project": HOME,
        "grants": [HOME],
        "cross_project": {"requested": False, "authorized": False},
        "unknown_scope": {"requested": False, "authorized": False},
        "as_of": AS_OF,
        "kinds": ["record", "document", "knowledge", "email", "transcript"],
        "roles": None,
        "methods": ["exact", "lexical", "vector", "relationship"],
        "version_pins": [],
        "corpus_present": ["record", "document", "knowledge", "email", "transcript"],
        "bounds": {
            "max_items": 10,
            "max_chars_per_item": 200,
            "max_hops": 2,
            "max_expansion": 10,
            "rrf_k": 60,
        },
    }
    document.update(overrides)
    return document


def query(**overrides: object) -> Query:
    return parse_query(query_doc(**overrides))


def bounds(**overrides: int) -> dict[str, int]:
    values = {"max_items": 10, "max_chars_per_item": 200, "max_hops": 2, "max_expansion": 10}
    values["rrf_k"] = 60
    values.update(overrides)
    return values

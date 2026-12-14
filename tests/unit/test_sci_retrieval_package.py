"""SCI-WP07 slice 1: the bounded evidence package, provenance, abstention, no-leak (SCI-T042).

All data is synthetic and invented.
"""

from __future__ import annotations

import hashlib
import json

from my_pa.domain.sci_retrieval.facts import Candidate, SourceKind
from my_pa.domain.sci_retrieval.package import (
    ITEM_DIGEST_PREFIX,
    PACKAGE_DIGEST_PREFIX,
    AbstainReason,
    assemble,
)
from tests.unit.sci_retrieval_scene import FOREIGN, HOME, OTHER, bounds, cand, edge, query

ITEM = {
    "candidate": False,
    "chain": [],
    "excerpt": "abcde",
    "fused": "1/61",
    "indexed_at": "2027-01-10T09:00",
    "locator": "p1",
    "methods": ["lexical"],
    "project": "proj-alpha",
    "provenance": "direct",
    "role": "engineer",
    "scores": {"lexical": "9"},
    "source_id": "doc-1",
    "source_kind": "document",
    "truncated": True,
    "version": "v1",
}


def canonical(document: object) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")


def test_a_package_item_carries_source_and_candidate_provenance_and_digests() -> None:
    package = assemble(
        [cand("doc-1", score=9, excerpt="abcdefgh")],
        [],
        query(kinds=["document"], corpus_present=["document"], bounds=bounds(max_chars_per_item=5)),
    )
    item_digest = hashlib.sha256(ITEM_DIGEST_PREFIX + canonical(ITEM)).hexdigest()
    expected = {
        "abstained": None,
        "as_of": "2027-02-01T00:00",
        "bounds": {
            "max_chars_per_item": 5,
            "max_expansion": 10,
            "max_hops": 2,
            "max_items": 10,
            "rrf_k": 60,
        },
        "items": [{**ITEM, "digest": item_digest}],
        "missing_eligible_corpus": False,
        "missing_kinds": [],
    }
    assert package.canonical() == expected
    assert package.items[0].digest == item_digest
    assert package.digest == hashlib.sha256(PACKAGE_DIGEST_PREFIX + canonical(expected)).hexdigest()


def test_the_package_is_bounded_in_items_and_characters() -> None:
    pool = [cand(f"doc-{n}", score=n, excerpt="x" * (n * 100)) for n in range(1, 6)]
    package = assemble(pool, [], query(bounds=bounds(max_items=2, max_chars_per_item=300)))
    assert [(i.ranked.candidate.source_id, len(i.excerpt), i.truncated) for i in package.items] == [
        ("doc-5", 300, True),
        ("doc-4", 300, True),
    ]
    exact = assemble([cand(excerpt="x" * 300)], [], query(bounds=bounds(max_chars_per_item=300)))
    assert (len(exact.items[0].excerpt), exact.items[0].truncated) == (300, False)


def test_a_relationship_item_records_its_edge_chain_and_candidate_flag() -> None:
    pool = [
        cand("doc-1", score=9),
        cand("mail-1", source_kind="email", method="relationship", score=4),
        cand("rec-2", source_kind="record", method="relationship", score=2),
    ]
    edges = [edge("doc-1", "mail-1"), edge("doc-1", "rec-2", label="proposed")]
    items = [i.canonical() for i in assemble(pool, edges, query()).items]
    assert [(i["source_id"], i["provenance"], i["candidate"], i["chain"]) for i in items] == [
        ("doc-1", "direct", False, []),
        (
            "mail-1",
            "via_accepted_edge",
            False,
            [{"src": "doc-1", "dst": "mail-1", "label": "accepted", "relation": "references"}],
        ),
        (
            "rec-2",
            "via_proposed_edge",
            True,
            [{"src": "doc-1", "dst": "rec-2", "label": "proposed", "relation": "references"}],
        ),
    ]


def test_the_package_digest_does_not_depend_on_input_order() -> None:
    pool = [
        cand("doc-1", score=9),
        cand("doc-2", method="vector", score="0.5"),
        cand("mail-1", source_kind="email", method="relationship", score=4),
    ]
    edges = [edge("doc-1", "mail-1"), edge("doc-2", "mail-1", label="proposed")]
    forward = assemble(pool, edges, query())
    backward = assemble(list(reversed(pool)), list(reversed(edges)), query())
    assert forward.canonical_bytes() == backward.canonical_bytes()
    assert forward.digest == backward.digest


def in_scope_corpus() -> list[Candidate]:
    return [
        cand("doc-1", score=9),
        cand("doc-2", score=4, method="vector"),
        cand("mail-1", source_kind="email", method="relationship", score=4),
    ]


def out_of_scope_items() -> list[Candidate]:
    return [
        cand("doc-0", score=99, project=OTHER),  # would take lexical rank 1
        cand("doc-x", score=100, project="unknown"),
        cand("doc-y", score="0.99", method="vector", project=FOREIGN),
        cand("doc-1", score=99, project=OTHER, locator="p9"),
        cand("mail-9", source_kind="email", method="relationship", score=99, project=OTHER),
    ]


def test_out_of_scope_items_leave_the_output_byte_identical() -> None:
    edges = [edge("doc-1", "mail-1"), edge("doc-1", "mail-9"), edge("doc-0", "mail-1")]
    q = query(grants=[HOME, OTHER])  # granted, but cross-project not requested
    clean = assemble(in_scope_corpus(), edges, q)
    polluted = assemble(in_scope_corpus() + out_of_scope_items(), edges, q)
    assert clean.canonical_bytes() == polluted.canonical_bytes()
    assert clean.digest == polluted.digest
    assert [i.ranked.candidate.source_id for i in clean.items] == ["doc-1", "doc-2", "mail-1"]
    text = polluted.canonical_bytes().decode()
    assert all(name not in text for name in ("doc-0", "doc-x", "doc-y", "mail-9", "p9", OTHER))


def test_a_denied_lookup_is_indistinguishable_from_not_found() -> None:
    denied_query = query(project=FOREIGN, grants=[HOME])
    existing = [cand("doc-f", project=FOREIGN, score=9), cand("doc-g", project=FOREIGN)]
    denied = assemble(existing, [], denied_query)
    not_found = assemble([], [], denied_query)
    assert denied.canonical_bytes() == not_found.canonical_bytes()
    assert denied.abstained is AbstainReason.NO_RELEVANT_EVIDENCE
    assert denied.items == ()


def test_staged_content_is_not_current() -> None:
    pool = [
        cand("doc-1", version="v1", score=3, excerpt="current text"),
        cand("doc-1", version="v2", score=9, status="staged", excerpt="staged text"),
        cand("doc-2", status="staged", score=9),
    ]
    package = assemble(pool, [], query())
    assert [(i.ranked.candidate.source_id, i.ranked.candidate.version) for i in package.items] == [
        ("doc-1", "v1")
    ]
    assert package.items[0].excerpt == "current text"


def test_abstention_names_a_missing_corpus_apart_from_no_relevant_hit() -> None:
    no_corpus = assemble([], [], query(kinds=["document"], corpus_present=["email"]))
    assert no_corpus.abstained is AbstainReason.MISSING_ELIGIBLE_CORPUS
    assert no_corpus.missing_eligible_corpus
    assert no_corpus.missing_kinds == (SourceKind.DOCUMENT,)
    assert no_corpus.canonical()["abstained"] == "missing_eligible_corpus"

    no_hit = assemble([], [], query(kinds=["document"], corpus_present=["document"]))
    assert no_hit.abstained is AbstainReason.NO_RELEVANT_EVIDENCE
    assert not no_hit.missing_eligible_corpus

    partial = assemble([], [], query(kinds=["document", "email"], corpus_present=["email"]))
    assert partial.abstained is AbstainReason.NO_RELEVANT_EVIDENCE
    assert partial.missing_kinds == (SourceKind.DOCUMENT,)

    found = assemble(
        [cand("mail-1", source_kind="email")],
        [],
        query(kinds=["document", "email"], corpus_present=["email"]),
    )
    assert found.abstained is None
    assert found.canonical()["missing_eligible_corpus"] is True
    assert [i.ranked.candidate.source_id for i in found.items] == ["mail-1"]


def test_an_as_of_query_abstains_rather_than_seeing_a_later_passage() -> None:
    late = cand("doc-1", indexed_at="2027-01-20T00:00", available_from="2027-01-20T00:00")
    package = assemble([late], [], query(as_of="2027-01-15T00:00"))
    assert package.abstained is AbstainReason.NO_RELEVANT_EVIDENCE
    assert package.items == ()

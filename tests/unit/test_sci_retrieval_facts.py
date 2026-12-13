"""SCI-WP07 slice 1: strict parsing of retrieval candidates, edges and queries (SCI-T042).

The parsers fail closed on every unknown key, token, malformed instant or
score, float, missing field and out-of-range bound. `unknown` availability is a
status, never current; `unknown` project is a scope token, never a project id.
All data is synthetic and invented.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import cast

import pytest

from my_pa.domain.schedule.scenario.model import parse_instant
from my_pa.domain.sci_retrieval.facts import (
    Availability,
    Bounds,
    Candidate,
    EdgeLabel,
    RelationKind,
    RetrievalInputError,
    RetrievalMethod,
    Role,
    ScopeGrant,
    SourceKind,
    parse_candidate,
    parse_edge,
    parse_query,
)
from tests.unit.sci_retrieval_scene import HOME, OTHER, cand, cand_doc, query_doc


def test_a_complete_candidate_parses_into_typed_facts() -> None:
    item = parse_candidate(cand_doc("doc-7", score="12.50", method="vector"))
    assert item == Candidate(
        source_kind=SourceKind.DOCUMENT,
        source_id="doc-7",
        version="v1",
        project=HOME,
        role=Role.ENGINEER,
        locator="p1",
        indexed_at=parse_instant("2027-01-10T09:00"),
        available_from=parse_instant("2027-01-10T09:00"),
        status=Availability.CURRENT,
        method=RetrievalMethod.VECTOR,
        score=Decimal("12.50"),
        excerpt="synthetic passage text",
    )
    assert item.passage == ("doc-7", "v1", "p1")
    assert item.tier == 1


def test_an_integer_score_is_exact() -> None:
    assert cand(score=7).score == Decimal(7)
    assert cand(score=-3).score == Decimal(-3)
    assert cand(score="0.000000001").score == Decimal("0.000000001")


def test_the_unknown_project_token_is_scope_not_an_id() -> None:
    assert cand(project="unknown").project is None


def test_the_unknown_availability_is_a_status_never_current() -> None:
    item = cand(status="unknown")
    assert item.status is Availability.UNKNOWN
    assert item.status.value != "current"


def test_the_authority_tiers_are_fixed() -> None:
    tiers = {kind.value: cand(source_kind=kind.value).tier for kind in SourceKind}
    assert tiers == {"record": 0, "document": 1, "knowledge": 2, "email": 3, "transcript": 3}


BAD = [
    ("status", "draft", "token_unknown"),
    ("status", "CURRENT", "token_unknown"),
    ("status", None, "token_unknown"),
    ("source_kind", "pdf", "token_unknown"),
    ("role", "inspector", "token_unknown"),
    ("method", "hybrid", "token_unknown"),
    ("method", "ann", "token_unknown"),
    ("score", 0.5, "score_invalid"),
    ("score", "1e3", "score_invalid"),
    ("score", "+1", "score_invalid"),
    ("score", "NaN", "score_invalid"),
    ("score", "01", "score_invalid"),
    ("score", True, "score_invalid"),
    ("score", 10**18, "score_invalid"),
    ("score", "1.0000000001", "score_invalid"),
    ("indexed_at", "2027-01-10", "instant_invalid"),
    ("available_from", "2027-13-01T00:00", "instant_invalid"),
    ("project", "", "key_invalid"),
    ("project", "proj alpha", "key_invalid"),
    ("source_id", "a" * 65, "key_invalid"),
    ("version", None, "key_invalid"),
    ("locator", "", "text_expected"),
    ("excerpt", 5, "text_expected"),
]


@pytest.mark.parametrize(("field", "value", "code"), BAD)
def test_bad_candidate_values_fail_closed(field: str, value: object, code: str) -> None:
    with pytest.raises(RetrievalInputError) as raised:
        parse_candidate({**cand_doc(), field: value})
    assert raised.value.code == code
    assert raised.value.path == f"candidate.{field}"


def test_an_unknown_or_missing_candidate_key_fails_closed() -> None:
    extra = cand_doc()
    extra["embedding"] = [1, 2]
    with pytest.raises(RetrievalInputError) as raised:
        parse_candidate(extra)
    assert (raised.value.code, raised.value.path) == ("key_unknown", "candidate.embedding")
    missing = cand_doc()
    del missing["status"]
    with pytest.raises(RetrievalInputError) as raised:
        parse_candidate(missing)
    assert (raised.value.code, raised.value.path) == ("key_missing", "candidate.status")
    with pytest.raises(RetrievalInputError) as raised:
        parse_candidate(["not", "an", "object"])
    assert raised.value.code == "object_expected"


def test_a_float_score_is_refused_at_construction() -> None:
    good = cand()
    with pytest.raises(RetrievalInputError) as raised:
        replace(good, score=cast(Decimal, 0.5))
    assert raised.value.code == "score_invalid"


def test_an_edge_parses_with_its_label() -> None:
    item = parse_edge({"src": "a", "dst": "b", "label": "proposed", "relation": "responds_to"})
    assert (item.label, item.relation) == (EdgeLabel.PROPOSED, RelationKind.RESPONDS_TO)
    assert item.canonical() == {
        "src": "a",
        "dst": "b",
        "label": "proposed",
        "relation": "responds_to",
    }


@pytest.mark.parametrize(
    ("document", "code"),
    [
        ({"src": "a", "dst": "b", "label": "rejected", "relation": "references"}, "token_unknown"),
        ({"src": "a", "dst": "b", "label": "accepted", "relation": "causes"}, "token_unknown"),
        ({"src": "a", "dst": "a", "label": "accepted", "relation": "references"}, "edge_self"),
        ({"src": "a b", "dst": "b", "label": "accepted", "relation": "references"}, "key_invalid"),
        ({"src": "a", "dst": "b", "label": "accepted"}, "key_missing"),
        (
            {"src": "a", "dst": "b", "label": "accepted", "relation": "references", "w": 1},
            "key_unknown",
        ),
    ],
)
def test_bad_edges_fail_closed(document: dict[str, object], code: str) -> None:
    with pytest.raises(RetrievalInputError) as raised:
        parse_edge(document)
    assert raised.value.code == code


def test_a_complete_query_parses() -> None:
    item = parse_query(
        query_doc(
            grants=[HOME, OTHER],
            cross_project={"requested": True, "authorized": False},
            roles=["owner", "engineer"],
            kinds=["document"],
            methods=["exact", "vector"],
            version_pins=[{"source_id": "doc-1", "version": "v2"}],
            corpus_present=[],
        )
    )
    assert item.grants == frozenset({HOME, OTHER})
    assert item.cross_project == ScopeGrant(requested=True, authorized=False)
    assert not item.cross_project.effective
    assert item.roles == frozenset({Role.OWNER, Role.ENGINEER})
    assert item.kinds == frozenset({SourceKind.DOCUMENT})
    assert item.methods == frozenset({RetrievalMethod.EXACT, RetrievalMethod.VECTOR})
    assert dict(item.version_pins) == {"doc-1": "v2"}
    assert item.corpus_present == frozenset()
    assert item.bounds == Bounds(10, 200, 2, 10, 60)
    assert item.as_of == parse_instant("2027-02-01T00:00")


def test_a_scope_grant_is_effective_only_when_requested_and_authorized() -> None:
    assert [
        ScopeGrant(requested, authorized).effective
        for requested in (False, True)
        for authorized in (False, True)
    ] == [False, False, False, True]


BAD_QUERIES = [
    ({"project": "unknown"}, "key_invalid", "query.project"),
    ({"grants": ["unknown"]}, "key_invalid", "query.grants[0]"),
    ({"grants": [HOME, HOME]}, "grant_duplicate", "query.grants"),
    ({"grants": HOME}, "list_expected", "query.grants"),
    (
        {"cross_project": {"requested": 1, "authorized": True}},
        "bool_expected",
        "query.cross_project.requested",
    ),
    ({"unknown_scope": {"requested": True}}, "key_missing", "query.unknown_scope.authorized"),
    ({"as_of": "2027-02-01"}, "instant_invalid", "query.as_of"),
    ({"kinds": []}, "list_empty", "query.kinds"),
    ({"kinds": ["document", "document"]}, "token_duplicate", "query.kinds"),
    ({"kinds": ["pdf"]}, "token_unknown", "query.kinds[0]"),
    ({"roles": []}, "token_unknown", "query.roles"),
    ({"methods": ["relationship"]}, "direct_method_missing", "query.methods"),
    ({"methods": ["hybrid"]}, "token_unknown", "query.methods[0]"),
    (
        {
            "version_pins": [
                {"source_id": "a", "version": "v1"},
                {"source_id": "a", "version": "v2"},
            ]
        },
        "pin_duplicate",
        "query.version_pins[1].source_id",
    ),
    ({"corpus_present": ["mailbox"]}, "token_unknown", "query.corpus_present[0]"),
]


@pytest.mark.parametrize(("override", "code", "path"), BAD_QUERIES)
def test_bad_queries_fail_closed(override: dict[str, object], code: str, path: str) -> None:
    with pytest.raises(RetrievalInputError) as raised:
        parse_query(query_doc(**override))
    assert (raised.value.code, raised.value.path) == (code, path)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("max_items", 0),
        ("max_items", 51),
        ("max_chars_per_item", 0),
        ("max_chars_per_item", 4001),
        ("max_hops", -1),
        ("max_hops", 4),
        ("max_expansion", 51),
        ("rrf_k", 0),
        ("rrf_k", 1001),
        ("max_items", True),
        ("max_items", "10"),
    ],
)
def test_bounds_out_of_range_fail_closed(name: str, value: object) -> None:
    document = query_doc()
    bounds = dict(document["bounds"])  # type: ignore[call-overload]
    bounds[name] = value
    with pytest.raises(RetrievalInputError) as raised:
        parse_query({**document, "bounds": bounds})
    assert (raised.value.code, raised.value.path) == ("bound_invalid", f"query.bounds.{name}")


def test_an_unbounded_query_is_refused() -> None:
    document = query_doc()
    bounds = dict(document["bounds"])  # type: ignore[call-overload]
    del bounds["max_items"]
    with pytest.raises(RetrievalInputError) as raised:
        parse_query({**document, "bounds": bounds})
    assert (raised.value.code, raised.value.path) == ("key_missing", "query.bounds.max_items")

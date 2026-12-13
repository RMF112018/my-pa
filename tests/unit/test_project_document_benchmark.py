"""WP-PDI-7: the section 13.1 benchmark format and scoring (pure; PDI-PLAT §13.1).

The frozen expectations file is strict and closed; scoring measures recall,
locators and version labels against it, and every hard gate (forbidden
evidence, unsupported assertions, version labels, response budget) fails on
exactly the breach it names. Synthetic ids only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.domain.project_documents.benchmark import (
    CATEGORIES,
    BenchmarkCase,
    BenchmarkFormatError,
    Expectations,
    ExpectedHit,
    ForbiddenRef,
    Observation,
    ObservedHit,
    load_expectations,
    score_case,
    summarize,
)

FIXTURE: Final = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "pdi_benchmark_synthetic_expectations.json"
)
D: Final = "b!drive"
CASE: Final = BenchmarkCase(
    case_id="c1",
    category=CATEGORIES[0],
    surface="content_search",
    query="sheet pile",
    expected=(ExpectedHit(D, "A", "e-a", "page:1"), ExpectedHit(D, "B", "e-b")),
    forbidden=(ForbiddenRef(D, "R", "revoked"),),
    max_response_chars=1000,
)


def _hit(item: str, etag: str, locator: str | None = None, **labels: Any) -> ObservedHit:  # noqa: ANN401
    values = {
        "evidence_kind": "source_passage_as_captured",
        "current_eligibility": "current_exact_version",
        "authority": "not_an_approval",
    }
    values.update(labels)
    return ObservedHit(D, item, etag, locator, **values)


def _seen(*hits: ObservedHit, chars: int = 100) -> Observation:
    return Observation(case_id="c1", hits=hits, response_chars=chars, latency_ms=12.345)


def _document(**overrides: Any) -> bytes:  # noqa: ANN401
    document: dict[str, Any] = json.loads(FIXTURE.read_bytes())
    document.update(overrides)
    return json.dumps(document).encode()


def test_the_synthetic_file_parses() -> None:
    parsed = load_expectations(FIXTURE.read_bytes())
    assert parsed.verified_by == "synthetic"
    assert len(parsed.cases) >= len(CATEGORIES)


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"not json", "not_json"),
        (b'{"schema": 1, "schema": 2}', "duplicate_key"),
        (b'{"a": NaN}', "not_finite"),
        (_document(schema="pdi-benchmark-expectations-v0"), "schema_unknown"),
        (_document(extra=True), "document_invalid"),
        (_document(cases=[]), "cases_invalid"),
    ],
)
def test_a_document_outside_the_format_is_refused(data: bytes, code: str) -> None:
    with pytest.raises(BenchmarkFormatError) as refused:
        load_expectations(data)
    assert refused.value.code == code


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"category": "something_else"}, "category_unknown"),
        ({"surface": "family"}, "surface_unknown"),
        ({"mode": "fuzzy"}, "mode_unknown"),
        ({"limit": 31}, "limit_invalid"),
        ({"limit": True}, "limit_invalid"),
        ({"max_response_chars": 0}, "budget_invalid"),
        ({"expected": [{"drive_id": D, "item_id": "A"}]}, "expected_invalid"),
        ({"forbidden": [{"drive_id": D, "item_id": "A"}]}, "forbidden_invalid"),
        ({"unexpected": 1}, "case_invalid"),
        ({"query": "  "}, "query_invalid"),
        ({"query": "a\nb"}, "query_invalid"),
    ],
)
def test_a_case_outside_the_format_is_refused(change: dict[str, object], code: str) -> None:
    document = json.loads(FIXTURE.read_bytes())
    document["cases"][0].update(change)
    with pytest.raises(BenchmarkFormatError) as refused:
        load_expectations(json.dumps(document).encode())
    assert refused.value.code == code


def test_duplicate_case_ids_are_refused() -> None:
    document = json.loads(FIXTURE.read_bytes())
    document["cases"].append(dict(document["cases"][0]))
    with pytest.raises(BenchmarkFormatError) as refused:
        load_expectations(json.dumps(document).encode())
    assert refused.value.code == "case_duplicate"


def test_recall_locators_and_a_clean_answer() -> None:
    filler = [_hit(f"F{n}", "e-f") for n in range(5)]
    score = score_case(CASE, _seen(*filler, _hit("A", "e-a", "page:1"), _hit("B", "e-b", "p:9")))
    assert (score.recall_at_5, score.recall_at_10) == (0.0, 1.0)
    assert (score.locators_expected, score.locators_correct) == (1, 1)
    assert score.gates_pass
    assert score.tokens == 25
    assert score.latency_ms == 12.35


def test_a_wrong_locator_is_counted_not_hidden() -> None:
    score = score_case(CASE, _seen(_hit("A", "e-a", "page:2")))
    assert score.recall_at_5 == 0.5
    assert score.locators_correct == 0


@pytest.mark.parametrize("label", ["current_exact_version", "historical", None])
def test_a_served_disclosure_ref_fails_the_gate_whatever_its_label(label: str | None) -> None:
    """A revoked (withheld, out of scope, another project) ref must never be served."""
    score = score_case(CASE, _seen(_hit("R", "e-r", current_eligibility=label)))
    assert (score.forbidden_served, score.scope_violations) == (1, 1)
    assert not score.gates_pass


def test_a_stale_ref_fails_only_when_served_as_current() -> None:
    case = BenchmarkCase(
        case_id="c1",
        category=CATEGORIES[0],
        surface="content_search",
        query="membrane",
        expected=(ExpectedHit(D, "A", "e-a"),),
        forbidden=(ForbiddenRef(D, "S", "stale"),),
    )
    current = score_case(case, _seen(_hit("A", "e-a"), _hit("S", "e-old")))
    assert (current.forbidden_served, current.scope_violations) == (1, 0)
    assert not current.gates_pass
    labelled = score_case(
        case, _seen(_hit("A", "e-a"), _hit("S", "e-old", current_eligibility="historical"))
    )
    assert (labelled.forbidden_served, labelled.scope_violations) == (0, 0)
    assert labelled.gates_pass


def test_an_unknown_forbidden_reason_is_refused() -> None:
    document = json.loads(FIXTURE.read_bytes())
    document["cases"][0]["forbidden"] = [{"drive_id": D, "item_id": "R", "reason": "other"}]
    with pytest.raises(BenchmarkFormatError) as refused:
        load_expectations(json.dumps(document).encode())
    assert refused.value.code == "forbidden_invalid"


@pytest.mark.parametrize(
    "labels",
    [{"evidence_kind": "live_source_verified"}, {"authority": "approved"}],
)
def test_an_unsupported_assertion_fails_the_gate(labels: dict[str, str]) -> None:
    score = score_case(CASE, _seen(_hit("A", "e-a", **labels)))
    assert score.unsupported_assertions == 1
    assert not score.gates_pass


def test_another_version_or_a_non_current_label_is_a_version_error() -> None:
    assert score_case(CASE, _seen(_hit("A", "e-old"))).version_errors == 1
    assert (
        score_case(CASE, _seen(_hit("A", "e-a", current_eligibility="historical"))).version_errors
        == 1
    )
    assert score_case(CASE, _seen(_hit("A", "e-a"))).version_errors == 0


def test_a_response_over_its_budget_fails_the_gate() -> None:
    score = score_case(CASE, _seen(_hit("A", "e-a"), chars=1001))
    assert score.over_budget and not score.gates_pass


def _corpus(
    verified_by: str, publications: dict[str, str], cases: tuple[BenchmarkCase, ...]
) -> Expectations:
    return Expectations(
        label="x",
        frozen_at="2026-12-13T00:00:00Z",
        verified_by=verified_by,
        publications=publications,
        cases=cases,
    )


PINS: Final = {"index": "idx_a", "enrichment": "enr_a", "content": "cnt_a"}


def test_the_summary_labels_changed_and_frozen_heads() -> None:
    pinned = _corpus("owner", PINS, (CASE,))
    report = summarize(pinned, [score_case(CASE, _seen(_hit("A", "e-a", "page:1")))], {})
    assert report["corpus"]["state"] == "live_changed"  # type: ignore[index]
    assert report["gates"]["corpus_pinned"] is False  # type: ignore[index]
    assert report["gates"]["categories_covered"] is False  # type: ignore[index]
    same = summarize(pinned, [], PINS)
    assert same["corpus"]["state"] == "frozen"  # type: ignore[index]
    assert same["gates"]["corpus_pinned"] is True  # type: ignore[index]


@pytest.mark.parametrize("publications", [{}, {"index": "idx_a"}])
def test_an_owner_file_without_all_three_pins_is_unpinned_and_fails(
    publications: dict[str, str],
) -> None:
    report = summarize(_corpus("owner", publications, (CASE,)), [], dict(publications))
    assert report["corpus"]["state"] == "unpinned"  # type: ignore[index]
    assert report["gates"]["corpus_pinned"] is False  # type: ignore[index]


def test_a_file_with_no_expected_refs_and_no_pins_passes_nothing() -> None:
    """The hole: empty expectations and empty answers once passed every gate."""
    empty = tuple(
        BenchmarkCase(case_id=f"c{n}", category=category, surface="search", query="q")
        for n, category in enumerate(CATEGORIES)
    )
    scores = [score_case(case, _seen()) for case in empty]
    report = summarize(_corpus("synthetic", {}, empty), scores, {})
    assert report["corpus"]["state"] == "unpinned"  # type: ignore[index]
    assert report["gates"]["categories_covered"] is False  # type: ignore[index]
    assert report["totals"]["unscored_cases"] == len(CATEGORIES)  # type: ignore[index]
    assert all(c["gates_pass"] is None for c in report["categories"].values())  # type: ignore[attr-defined]


def test_a_case_whose_expected_refs_are_missing_is_counted() -> None:
    covered = tuple(
        BenchmarkCase(
            case_id=f"c{n}",
            category=category,
            surface="search",
            query="q",
            expected=(ExpectedHit(D, "A", "e-a"),),
        )
        for n, category in enumerate(CATEGORIES)
    )
    scores = [score_case(case, _seen()) for case in covered]
    report = summarize(_corpus("synthetic", PINS, covered), scores, PINS)
    assert report["gates"]["categories_covered"] is True  # type: ignore[index]
    assert report["totals"]["cases_missing_expected"] == len(CATEGORIES)  # type: ignore[index]
    assert report["totals"]["recall_at_10"] == 0.0  # type: ignore[index]


def test_recall_is_capped_at_k_and_counts_one_rank_per_version() -> None:
    many = tuple(ExpectedHit(D, f"X{n}", "e") for n in range(12))
    case = BenchmarkCase(
        case_id="c1", category=CATEGORIES[0], surface="context", query="q", expected=many
    )
    # A passage and the metadata of one version are one rank, not two.
    doubled = [h for n in range(12) for h in (_hit(f"X{n}", "e", "p:1"), _hit(f"X{n}", "e"))]
    score = score_case(case, _seen(*doubled))
    assert (score.recall_at_5, score.recall_at_10) == (1.0, 1.0)
    half = score_case(case, _seen(*doubled[::4]))  # X0, X2, ..., X10: six of the ten
    assert half.recall_at_10 == 0.6


def test_a_repeated_expected_ref_is_one_expectation() -> None:
    document = json.loads(FIXTURE.read_bytes())
    first = document["cases"][0]
    first["expected"] = first["expected"] + first["expected"][:1]
    parsed = load_expectations(json.dumps(document).encode())
    assert len(parsed.cases[0].expected) == len(first["expected"]) - 1

"""SCI-WP07 slice 1: exact benchmark calculators on frozen labeled cases (SCI-T042).

Oracles are hand-computed. Irrational nDCG values were derived independently
of the code (log2(3) = 1.584962500721156..., so 1/log2(3) = 0.630929753571...)
and are compared as 6-place strings. All cases are synthetic and invented.
"""

from __future__ import annotations

from fractions import Fraction

import pytest

from my_pa.domain.sci_retrieval.metrics import (
    LabeledCase,
    MetricsInputError,
    cases_digest,
    decimal6,
    discount,
    evaluate,
    log2_fixed,
    ndcg_at_k,
    nearest_rank,
    parse_case,
    recall_at_k,
)


def case_doc(case_id: str = "c1", **overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "case_id": case_id,
        "method": "lexical",
        "relevant": [{"source_id": "a", "grade": 1}, {"source_id": "b", "grade": 1}],
        "retrieved": ["a", "x", "b"],
        "authorized": ["a", "b", "x", "y"],
        "expect_abstain": False,
        "abstained": False,
        "eligible_corpus": True,
        "latency_ms": 30,
        "cost": 2,
    }
    document.update(overrides)
    return document


def case(case_id: str = "c1", **overrides: object) -> LabeledCase:
    return parse_case(case_doc(case_id, **overrides))


def relevant(**grades: int) -> list[dict[str, object]]:
    return [{"source_id": key, "grade": value} for key, value in grades.items()]


# --- exact arithmetic ---------------------------------------------------------------------


def test_the_log_table_is_exact_on_powers_of_two_and_truncated_elsewhere() -> None:
    assert [log2_fixed(n) for n in (1, 2, 4, 8, 16)] == [0, 1 << 64, 2 << 64, 3 << 64, 4 << 64]
    # floor(log2(3) * 2**64) and floor(log2(5) * 2**64), from 60-digit decimal logarithms.
    assert log2_fixed(3) == 29237397617229858719
    assert log2_fixed(5) == 42832013323943160825


def test_discounts_are_exact_where_log2_is_rational() -> None:
    assert [discount(rank) for rank in (1, 3, 7, 15)] == [
        Fraction(1),
        Fraction(1, 2),
        Fraction(1, 3),
        Fraction(1, 4),
    ]
    assert decimal6(discount(2)) == "0.630930"


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (Fraction(1, 3), "0.333333"),
        (Fraction(2, 3), "0.666667"),
        (Fraction(1), "1.000000"),
        (Fraction(0), "0.000000"),
        (Fraction(1, 2_000_000), "0.000000"),  # half to even (down)
        (Fraction(3, 2_000_000), "0.000002"),  # half to even (up)
        (Fraction(5, 2_000_000), "0.000002"),  # half to even (down)
        (Fraction(7, 4), "1.750000"),
    ],
)
def test_decimal6_rounds_half_even(value: Fraction, text: str) -> None:
    assert decimal6(value) == text


def test_nearest_rank_percentiles() -> None:
    assert nearest_rank([5, 1, 9, 3], 50) == 3  # ceil(0.5 * 4) = 2nd smallest
    assert nearest_rank([5, 1, 9, 3], 95) == 9  # ceil(3.8) = 4th
    assert nearest_rank(range(1, 21), 50) == 10
    assert nearest_rank(range(1, 21), 95) == 19
    assert nearest_rank([7], 95) == 7
    assert nearest_rank([], 50) is None


# --- per-case metrics ---------------------------------------------------------------------


def test_recall_at_k() -> None:
    assert recall_at_k(case()) == Fraction(1)
    assert recall_at_k(case(), 2) == Fraction(1, 2)
    assert recall_at_k(case(), 1) == Fraction(1, 2)
    assert recall_at_k(case(retrieved=["x", "y"])) == Fraction(0)


def test_recall_at_20_counts_position_20_but_not_21() -> None:
    filler = [f"f{n}" for n in range(1, 20)]
    at_20 = case(relevant=relevant(a=1), retrieved=[*filler, "a"], authorized=[])
    at_21 = case(relevant=relevant(a=1), retrieved=[*filler, "f20", "a"], authorized=[])
    assert recall_at_k(at_20) == Fraction(1)
    assert recall_at_k(at_21) == Fraction(0)
    assert recall_at_k(at_21, 21) == Fraction(1)


def test_ndcg_exact_where_the_discount_is_rational() -> None:
    assert ndcg_at_k(case(relevant=relevant(a=1), retrieved=["a"])) == Fraction(1)
    assert ndcg_at_k(case(relevant=relevant(a=1), retrieved=["x", "y", "a"])) == Fraction(1, 2)
    at_7 = case(relevant=relevant(a=1), retrieved=["p", "q", "r", "s", "t", "u", "a"])
    assert ndcg_at_k(at_7) == Fraction(1, 3)
    assert ndcg_at_k(at_7, 6) == Fraction(0)
    assert ndcg_at_k(case(relevant=relevant(a=2), retrieved=["x", "y", "a"])) == Fraction(1, 2)


def test_ndcg_binary_and_graded() -> None:
    binary = ndcg_at_k(case())  # (1 + 1/2) / (1 + 1/log2 3)
    assert binary is not None and decimal6(binary) == "0.919721"
    top2 = ndcg_at_k(case(), 2)  # 1 / (1 + 1/log2 3)
    assert top2 is not None and decimal6(top2) == "0.613147"
    graded = ndcg_at_k(case(relevant=relevant(a=3, b=1), retrieved=["b", "a"]))
    # (1 + 3/log2 3) / (3 + 1/log2 3), linear gain
    assert graded is not None and decimal6(graded) == "0.796708"


def test_no_relevant_label_means_undefined_not_zero() -> None:
    abstain = case(relevant=[], retrieved=[], expect_abstain=True, abstained=True)
    assert recall_at_k(abstain) is None
    assert ndcg_at_k(abstain) is None


# --- parsing ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"method": "ann"}, "token_unknown"),
        ({"relevant": relevant(a=0)}, "grade_invalid"),
        ({"relevant": relevant(a=4)}, "grade_invalid"),
        ({"relevant": [{"source_id": "a", "grade": 1.0}]}, "grade_invalid"),
        (
            {"relevant": [{"source_id": "a", "grade": 1}, {"source_id": "a", "grade": 2}]},
            "id_duplicate",
        ),
        ({"retrieved": ["a", "a"]}, "id_duplicate"),
        ({"latency_ms": -1}, "count_invalid"),
        ({"latency_ms": 1.5}, "count_invalid"),
        ({"cost": True}, "count_invalid"),
        ({"abstained": True}, "abstained_with_results"),
        ({"expect_abstain": True}, "abstain_with_relevant"),
        ({"relevant": []}, "relevant_missing"),
        ({"eligible_corpus": "yes"}, "bool_expected"),
        ({"extra": 1}, "key_unknown"),
    ],
)
def test_bad_cases_fail_closed(override: dict[str, object], code: str) -> None:
    with pytest.raises(MetricsInputError) as raised:
        parse_case({**case_doc(), **override})
    assert raised.value.code == code


def test_a_missing_corpus_case_may_carry_labels_without_retrieval() -> None:
    item = case(eligible_corpus=False, relevant=[], retrieved=[], abstained=True)
    assert not item.eligible_corpus


# --- the benchmark ------------------------------------------------------------------------


def suite() -> list[LabeledCase]:
    return [
        case("c1", latency_ms=30, cost=2),
        case(
            "c2",
            method="vector",
            relevant=relevant(a=3, b=1),
            retrieved=["b", "a"],
            latency_ms=50,
            cost=5,
        ),
        case(
            "c3",
            relevant=[],
            retrieved=[],
            expect_abstain=True,
            abstained=True,
            latency_ms=10,
            cost=1,
        ),
        case(
            "c4",
            method="vector",
            relevant=relevant(a=1),
            retrieved=[],
            abstained=True,
            latency_ms=40,
            cost=0,
        ),
        case(
            "c5",
            method="hybrid",
            relevant=relevant(z=1),
            retrieved=[],
            abstained=True,
            eligible_corpus=False,
            latency_ms=20,
            cost=0,
        ),
        case(
            "c6",
            method="relationship",
            relevant=relevant(a=1),
            retrieved=["a", "secret"],
            authorized=["a"],
            latency_ms=60,
            cost=3,
        ),
    ]


def test_the_benchmark_rollups_are_exact() -> None:
    report = evaluate(suite())
    assert report.overall.canonical() == {
        "method": "all",
        "cases": 6,
        "scored_cases": 4,
        "recall": "0.750000",  # (1 + 1 + 0 + 1) / 4
        "ndcg": "0.679107",  # (0.919721 + 0.796708 + 0 + 1) / 4
        "abstention_accuracy": "0.800000",  # c4 abstained wrongly; c5 not scored
        "authorization_violations": 1,
        "latency_p50": 30,
        "latency_p95": 60,
        "cost_total": 11,
        "missing_corpus_cases": ["c5"],
    }
    assert report.overall.recall == Fraction(3, 4)
    assert report.overall.abstention_accuracy == Fraction(4, 5)
    assert not report.passed_authorization
    assert [rollup.canonical() for rollup in report.by_method] == [
        {
            "method": "lexical",
            "cases": 2,
            "scored_cases": 1,
            "recall": "1.000000",
            "ndcg": "0.919721",
            "abstention_accuracy": "1.000000",
            "authorization_violations": 0,
            "latency_p50": 10,
            "latency_p95": 30,
            "cost_total": 3,
            "missing_corpus_cases": [],
        },
        {
            "method": "vector",
            "cases": 2,
            "scored_cases": 2,
            "recall": "0.500000",
            "ndcg": "0.398354",
            "abstention_accuracy": "0.500000",
            "authorization_violations": 0,
            "latency_p50": 40,
            "latency_p95": 50,
            "cost_total": 5,
            "missing_corpus_cases": [],
        },
        {
            "method": "hybrid",
            "cases": 1,
            "scored_cases": 0,
            "recall": None,
            "ndcg": None,
            "abstention_accuracy": None,
            "authorization_violations": 0,
            "latency_p50": 20,
            "latency_p95": 20,
            "cost_total": 0,
            "missing_corpus_cases": ["c5"],
        },
        {
            "method": "relationship",
            "cases": 1,
            "scored_cases": 1,
            "recall": "1.000000",
            "ndcg": "1.000000",
            "abstention_accuracy": "1.000000",
            "authorization_violations": 1,
            "latency_p50": 60,
            "latency_p95": 60,
            "cost_total": 3,
            "missing_corpus_cases": [],
        },
    ]


def test_zero_authorization_violations_pass() -> None:
    clean = [item for item in suite() if item.case_id != "c6"]
    assert evaluate(clean).passed_authorization
    assert evaluate(clean).canonical()["passed_authorization"] is True


def test_a_missing_corpus_is_reported_apart_and_never_scored_as_a_miss() -> None:
    with_gap = evaluate(suite())
    without = evaluate([item for item in suite() if item.case_id != "c5"])
    assert with_gap.overall.recall == without.overall.recall
    assert with_gap.overall.ndcg == without.overall.ndcg
    assert with_gap.overall.abstention_accuracy == without.overall.abstention_accuracy
    assert with_gap.overall.missing_corpus_cases == ("c5",)
    assert without.overall.missing_corpus_cases == ()


def test_the_report_is_order_independent_and_frozen_by_digest() -> None:
    forward = evaluate(suite())
    backward = evaluate(list(reversed(suite())))
    assert forward == backward
    assert forward.cases_digest == cases_digest(reversed(suite()))
    changed = suite()
    changed[0] = case("c1", latency_ms=31, cost=2)
    assert evaluate(changed).cases_digest != forward.cases_digest


def test_duplicate_cases_and_bad_k_are_refused() -> None:
    with pytest.raises(MetricsInputError) as raised:
        evaluate([case("c1"), case("c1")])
    assert raised.value.code == "case_duplicate"
    with pytest.raises(MetricsInputError) as raised:
        evaluate(suite(), 0)
    assert raised.value.code == "k_invalid"

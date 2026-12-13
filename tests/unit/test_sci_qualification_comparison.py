"""SCI-WP12 fair comparison: one frozen case set, baseline mandatory, exact metrics (FAST).

Synthetic categorical set (10 cases, 4 `late`): the baseline always predicts
`on_time` (6/10 right); the candidate gets 8/10 with TP=3, FP=1, FN=1. Paired:
3 wins, 1 loss, 6 ties, so the one-sided sign test is (C(4,3)+C(4,4))/16 = 5/16.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from fractions import Fraction

import pytest

from my_pa.domain.sci_qualification.cases import EvidenceUse, FrozenCaseSet, LabeledCase
from my_pa.domain.sci_qualification.comparison import (
    ComparisonRefusal,
    ComparisonRequest,
    ComparisonResult,
    MethodRun,
    Prediction,
    compare_methods,
)
from my_pa.domain.sci_qualification.registration import (
    BaselineCriterion,
    CandidateMethod,
    Comparator,
    CutoffPolicy,
    LabelProvenance,
    LabelSource,
    Metric,
    OutcomeKind,
    PreRegistration,
    SampleSizeRule,
    ThresholdCriterion,
)

T0 = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
BASELINE = CandidateMethod("baseline-majority", "1", baseline=True)
CANDIDATE = CandidateMethod("cand-a", "2")
ACCURACY = ThresholdCriterion(
    "acc-floor", "cand-a", Metric.ACCURACY, Comparator.AT_LEAST, Fraction(3, 5)
)


def registration(**overrides: object) -> PreRegistration:
    fields: dict[str, object] = {
        "protocol_id": "proto-cmp",
        "question_family": "long_lead_release",
        "outcome_kind": OutcomeKind.CATEGORICAL,
        "methods": (BASELINE, CANDIDATE),
        "metrics": (Metric.ACCURACY, Metric.PRECISION, Metric.RECALL, Metric.F1),
        "criteria": (ACCURACY, BaselineCriterion("beats", "cand-a", Fraction(1, 20))),
        "sample_size": SampleSizeRule(5),
        "label_source": LabelSource("owner-labels", LabelProvenance.INDEPENDENT),
        "cutoff_policy": CutoffPolicy(4, 2, 2, 3),
        "confidence_z": Fraction(49, 25),
        "frozen_at": T0 - 30 * DAY,
        "positive_label": "late",
    }
    fields.update(overrides)
    return PreRegistration(**fields)  # type: ignore[arg-type]


def labeled(index: int, *, label: str | None = None, actual: Fraction | None = None) -> LabeledCase:
    as_of = T0 + index * DAY
    return LabeledCase(
        case_id=f"c{index:02d}",
        as_of=as_of,
        evidence=(EvidenceUse(f"ev-{index}", as_of - timedelta(hours=1)),),
        label_determined_at=as_of + 2 * DAY,
        label_evidence_ids=frozenset({f"lab-{index}"}),
        label_provenance=LabelProvenance.INDEPENDENT,
        label=label,
        actual=actual,
    )


LABELS = ["late"] * 4 + ["on_time"] * 6
CANDIDATE_PREDICTIONS = ["late", "late", "late", "on_time", "late"] + ["on_time"] * 5
CASES = FrozenCaseSet(tuple(labeled(i, label=label) for i, label in enumerate(LABELS)))


def run(method: CandidateMethod, labels: list[str], case_set: FrozenCaseSet = CASES) -> MethodRun:
    return MethodRun(
        method.method_id,
        method.version,
        case_set.digest,
        tuple(Prediction(f"c{i:02d}", label=value) for i, value in enumerate(labels)),
    )


BASELINE_RUN = run(BASELINE, ["on_time"] * 10)
CANDIDATE_RUN = run(CANDIDATE, CANDIDATE_PREDICTIONS)


def request(*runs: MethodRun, reg: PreRegistration | None = None) -> ComparisonRequest:
    return ComparisonRequest((reg or registration()).digest, CASES.digest, runs)


def compared(*runs: MethodRun, reg: PreRegistration | None = None) -> ComparisonResult:
    result = compare_methods(reg or registration(), CASES, request(*runs, reg=reg))
    assert isinstance(result, ComparisonResult), result
    return result


def refused(result: ComparisonResult | ComparisonRefusal) -> str:
    assert isinstance(result, ComparisonRefusal), result
    return str(result.reason)


def test_exact_categorical_metrics_and_paired_sign_test() -> None:
    result = compared(BASELINE_RUN, CANDIDATE_RUN)
    candidate = result.method("cand-a")
    baseline = result.method("baseline-majority")
    assert candidate is not None and baseline is not None
    assert candidate.value(Metric.ACCURACY) == Fraction(4, 5)
    assert candidate.value(Metric.PRECISION) == Fraction(3, 4)
    assert candidate.value(Metric.RECALL) == Fraction(3, 4)
    assert candidate.value(Metric.F1) == Fraction(3, 4)
    assert baseline.value(Metric.ACCURACY) == Fraction(3, 5)
    assert baseline.value(Metric.PRECISION) is None  # never predicts `late`: undefined, not 0
    assert baseline.support(Metric.PRECISION) == 0
    assert baseline.value(Metric.RECALL) == 0
    assert baseline.value(Metric.F1) == 0
    pair = result.pair("cand-a")
    assert pair is not None
    assert (pair.test.wins, pair.test.losses, pair.test.ties) == (3, 1, 6)
    assert pair.test.p_one_sided == Fraction(5, 16)
    assert result.pair("baseline-majority") is None
    assert result.registration_digest == registration().digest
    assert result.case_set_digest == CASES.digest
    assert result.label_provenance is LabelProvenance.INDEPENDENT


def test_the_comparison_does_not_depend_on_run_or_prediction_order() -> None:
    shuffled = list(CANDIDATE_RUN.predictions)
    shuffled = shuffled[4:][::-1] + shuffled[:4]
    reordered = dataclasses.replace(CANDIDATE_RUN, predictions=tuple(shuffled))
    assert compared(reordered, BASELINE_RUN) == compared(BASELINE_RUN, CANDIDATE_RUN)


@pytest.mark.parametrize(
    "changed",
    [
        registration(
            criteria=(
                dataclasses.replace(ACCURACY, threshold=Fraction(1, 2)),
                BaselineCriterion("beats", "cand-a", Fraction(1, 20)),
            )
        ),
        registration(metrics=(Metric.ACCURACY, Metric.PRECISION, Metric.RECALL)),
        registration(methods=(BASELINE, CandidateMethod("cand-a", "2"), CandidateMethod("b", "1"))),
    ],
)
def test_a_run_against_the_old_digest_is_refused_after_a_post_freeze_change(
    changed: PreRegistration,
) -> None:
    old = request(BASELINE_RUN, CANDIDATE_RUN)  # references the original digest
    assert refused(compare_methods(changed, CASES, old)) == "protocol_changed_after_freeze"


def test_a_registration_frozen_after_a_label_was_determined_is_refused() -> None:
    late = registration(frozen_at=T0 + 400 * DAY)
    result = compare_methods(
        late, CASES, ComparisonRequest(late.digest, CASES.digest, (BASELINE_RUN, CANDIDATE_RUN))
    )
    assert refused(result) == "registration_after_label"


def test_the_pre_registration_ordering_rule_has_one_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from my_pa.domain.sci_qualification import comparison

    late = registration(frozen_at=T0 + 400 * DAY)
    req = ComparisonRequest(late.digest, CASES.digest, (BASELINE_RUN, CANDIDATE_RUN))
    monkeypatch.setattr(comparison, "PRE_REGISTRATION_MUST_PRECEDE_LABELS", False)
    assert isinstance(compare_methods(late, CASES, req), ComparisonResult)


def test_a_missing_baseline_is_refused() -> None:
    reg = registration()
    result = compare_methods(
        reg, CASES, ComparisonRequest(reg.digest, CASES.digest, (CANDIDATE_RUN,))
    )
    assert refused(result) == "baseline_absent"


def test_a_registered_candidate_cannot_be_dropped() -> None:
    reg = registration()
    result = compare_methods(
        reg, CASES, ComparisonRequest(reg.digest, CASES.digest, (BASELINE_RUN,))
    )
    assert refused(result) == "registered_method_absent"


@pytest.mark.parametrize(
    ("runs", "reason"),
    [
        (
            (BASELINE_RUN, CANDIDATE_RUN, run(CandidateMethod("cand-x", "1"), ["late"] * 10)),
            "unregistered_method",
        ),
        (
            (BASELINE_RUN, run(CandidateMethod("cand-a", "3"), CANDIDATE_PREDICTIONS)),
            "method_version_mismatch",
        ),
        ((BASELINE_RUN, CANDIDATE_RUN, CANDIDATE_RUN), "duplicate_method_run"),
    ],
)
def test_method_identity_must_match_the_registration(
    runs: tuple[MethodRun, ...], reason: str
) -> None:
    assert refused(compare_methods(registration(), CASES, request(*runs))) == reason


def test_methods_that_saw_different_case_sets_are_refused() -> None:
    short = dataclasses.replace(CANDIDATE_RUN, predictions=CANDIDATE_RUN.predictions[:9])
    assert refused(compare_methods(registration(), CASES, request(BASELINE_RUN, short))) == (
        "case_set_mismatch"
    )
    extra = dataclasses.replace(
        CANDIDATE_RUN,
        predictions=(*CANDIDATE_RUN.predictions, Prediction("c99", label="late")),
    )
    assert refused(compare_methods(registration(), CASES, request(BASELINE_RUN, extra))) == (
        "case_set_mismatch"
    )
    other_set = FrozenCaseSet(CASES.cases[:9])
    elsewhere = dataclasses.replace(CANDIDATE_RUN, case_set_digest=other_set.digest)
    assert refused(compare_methods(registration(), CASES, request(BASELINE_RUN, elsewhere))) == (
        "case_set_mismatch"
    )
    reg = registration()
    wrong_request = ComparisonRequest(reg.digest, other_set.digest, (BASELINE_RUN, CANDIDATE_RUN))
    assert refused(compare_methods(reg, CASES, wrong_request)) == "case_set_mismatch"


def test_a_case_predicted_twice_is_refused() -> None:
    doubled = dataclasses.replace(
        CANDIDATE_RUN,
        predictions=(*CANDIDATE_RUN.predictions, Prediction("c00", label="on_time")),
    )
    assert refused(compare_methods(registration(), CASES, request(BASELINE_RUN, doubled))) == (
        "duplicate_prediction"
    )


def test_an_interval_prediction_for_a_categorical_question_is_refused() -> None:
    wrong = dataclasses.replace(
        CANDIDATE_RUN,
        predictions=(
            *CANDIDATE_RUN.predictions[:9],
            Prediction("c09", lower=Fraction(0), upper=Fraction(1)),
        ),
    )
    assert refused(compare_methods(registration(), CASES, request(BASELINE_RUN, wrong))) == (
        "prediction_shape_invalid"
    )


ACTUALS = [Fraction(10), Fraction(20), Fraction(30), Fraction(40)]
INTERVAL_CASES = FrozenCaseSet(tuple(labeled(i, actual=value) for i, value in enumerate(ACTUALS)))


def interval_registration() -> PreRegistration:
    return registration(
        outcome_kind=OutcomeKind.INTERVAL,
        metrics=(Metric.COVERAGE, Metric.MEAN_INTERVAL_WIDTH),
        criteria=(
            ThresholdCriterion(
                "width", "cand-a", Metric.MEAN_INTERVAL_WIDTH, Comparator.AT_MOST, Fraction(10)
            ),
        ),
        positive_label=None,
    )


def interval_run(method: CandidateMethod, bounds: list[tuple[int, int]]) -> MethodRun:
    return MethodRun(
        method.method_id,
        method.version,
        INTERVAL_CASES.digest,
        tuple(
            Prediction(f"c{i:02d}", lower=Fraction(low), upper=Fraction(high))
            for i, (low, high) in enumerate(bounds)
        ),
    )


def test_interval_coverage_and_mean_width_are_exact() -> None:
    reg = interval_registration()
    candidate = interval_run(CANDIDATE, [(8, 12), (15, 25), (31, 35), (38, 44)])
    wide = interval_run(BASELINE, [(0, 100)] * 4)
    result = compare_methods(
        reg, INTERVAL_CASES, ComparisonRequest(reg.digest, INTERVAL_CASES.digest, (candidate, wide))
    )
    assert isinstance(result, ComparisonResult)
    mine = result.method("cand-a")
    theirs = result.method("baseline-majority")
    assert mine is not None and theirs is not None
    assert mine.value(Metric.COVERAGE) == Fraction(3, 4)  # 30 is not in [31, 35]
    assert mine.value(Metric.MEAN_INTERVAL_WIDTH) == 6  # (4 + 10 + 4 + 6) / 4
    assert theirs.value(Metric.COVERAGE) == 1
    assert theirs.value(Metric.MEAN_INTERVAL_WIDTH) == 100
    pair = result.pair("cand-a")
    assert pair is not None
    assert (pair.test.wins, pair.test.losses, pair.test.ties) == (0, 1, 3)


def test_interval_bounds_at_the_actual_are_covered_and_inverted_bounds_refused() -> None:
    reg = interval_registration()
    closed = interval_run(CANDIDATE, [(10, 10), (20, 21), (29, 30), (40, 40)])
    base = interval_run(BASELINE, [(0, 100)] * 4)
    result = compare_methods(
        reg, INTERVAL_CASES, ComparisonRequest(reg.digest, INTERVAL_CASES.digest, (closed, base))
    )
    assert isinstance(result, ComparisonResult)
    mine = result.method("cand-a")
    assert mine is not None and mine.value(Metric.COVERAGE) == 1
    inverted = interval_run(CANDIDATE, [(12, 8), (15, 25), (31, 35), (38, 44)])
    refusal = compare_methods(
        reg, INTERVAL_CASES, ComparisonRequest(reg.digest, INTERVAL_CASES.digest, (inverted, base))
    )
    assert refused(refusal) == "prediction_shape_invalid"


def test_a_case_set_of_the_wrong_outcome_kind_is_refused() -> None:
    reg = registration()
    result = compare_methods(
        reg, INTERVAL_CASES, ComparisonRequest(reg.digest, INTERVAL_CASES.digest, ())
    )
    assert refused(result) == "outcome_shape_mismatch"

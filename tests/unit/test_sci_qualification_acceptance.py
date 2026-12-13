"""SCI-WP12 acceptance ledger: closed outcomes, closed verdict, provenance rule (FAST).

Synthetic scenarios: every case is labeled `late`; a method is right when it
predicts `late`. A scenario is (both right, candidate-only right = wins,
baseline-only right = losses, both wrong).
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from fractions import Fraction

import pytest

from my_pa.domain.sci_qualification.acceptance import (
    CriterionOutcome,
    ProtocolMismatchError,
    Verdict,
    evaluate_acceptance,
)
from my_pa.domain.sci_qualification.cases import EvidenceUse, FrozenCaseSet, LabeledCase
from my_pa.domain.sci_qualification.comparison import (
    ComparisonRequest,
    ComparisonResult,
    MethodRun,
    Prediction,
    compare_methods,
)
from my_pa.domain.sci_qualification.registration import (
    AcceptanceCriterion,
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
    Statistic,
    ThresholdCriterion,
    ThresholdSource,
    ThresholdSourceKind,
)

T0 = datetime(2026, 4, 6, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
RUN_AT = T0 + 400 * DAY  # after the freeze and after every label
BASELINE = CandidateMethod("baseline-majority", "1", baseline=True)
CANDIDATE = CandidateMethod("cand-a", "2")
ACC = ThresholdCriterion(
    "acc-floor", "cand-a", Metric.ACCURACY, Comparator.AT_LEAST, Fraction(3, 5)
)
BEATS = BaselineCriterion("beats", "cand-a", Fraction(1, 20))


def registration(
    criteria: tuple[AcceptanceCriterion, ...] = (ACC, BEATS),
    minimum: int = 5,
    **ordering: object,
) -> PreRegistration:
    fields: dict[str, object] = {"frozen_at": T0 - 30 * DAY, **ordering}
    return PreRegistration(
        protocol_id="proto-acc",
        question_family="long_lead_release",
        outcome_kind=OutcomeKind.CATEGORICAL,
        methods=(BASELINE, CANDIDATE),
        metrics=(Metric.ACCURACY, Metric.PRECISION, Metric.RECALL, Metric.F1),
        criteria=criteria,
        sample_size=SampleSizeRule(minimum),
        label_source=LabelSource("owner-labels", LabelProvenance.INDEPENDENT, False),
        cutoff_policy=CutoffPolicy(4, 2, 2, 3),
        confidence_z=Fraction(49, 25),
        positive_label="late",
        **fields,  # type: ignore[arg-type]
    )


def scenario(
    reg: PreRegistration,
    *,
    both: int,
    wins: int,
    losses: int = 0,
    neither: int = 0,
    model_assisted: int = 0,
) -> ComparisonResult:
    flags = _flags(both, wins, losses, neither)
    case_set = _case_set(len(flags), model_assisted)

    def run(method: CandidateMethod, position: int) -> MethodRun:
        return MethodRun(
            method.method_id,
            method.version,
            case_set.digest,
            tuple(
                Prediction(f"c{i:03d}", label="late" if flag[position] else "on_time")
                for i, flag in enumerate(flags)
            ),
            RUN_AT,
        )

    result = compare_methods(
        reg,
        case_set,
        ComparisonRequest(reg.digest, case_set.digest, (run(CANDIDATE, 0), run(BASELINE, 1))),
    )
    assert isinstance(result, ComparisonResult), result
    return result


def _flags(both: int, wins: int, losses: int, neither: int) -> list[tuple[bool, bool]]:
    return (
        [(True, True)] * both
        + [(True, False)] * wins
        + [(False, True)] * losses
        + [(False, False)] * neither
    )


def _case_set(size: int, model_assisted: int = 0) -> FrozenCaseSet:
    cases = []
    for index in range(size):
        as_of = T0 + index * DAY
        cases.append(
            LabeledCase(
                case_id=f"c{index:03d}",
                as_of=as_of,
                evidence=(EvidenceUse(f"ev-{index}", as_of - timedelta(hours=1)),),
                label_determined_at=as_of + 2 * DAY,
                label_evidence_ids=frozenset({f"lab-{index}"}),
                label_provenance=LabelProvenance.MODEL_ASSISTED
                if index < model_assisted
                else LabelProvenance.INDEPENDENT,
                label="late",
            )
        )
    return FrozenCaseSet(tuple(cases))


def outcomes(reg: PreRegistration, result: ComparisonResult) -> dict[str, str]:
    ledger = evaluate_acceptance(reg, result)
    return {item.criterion_id: str(item.outcome) for item in ledger.results}


def test_all_hard_criteria_passing_is_accepted() -> None:
    reg = registration()
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2))
    assert ledger.verdict is Verdict.ACCEPTED
    assert {item.criterion_id: item.outcome for item in ledger.results} == {
        "acc-floor": CriterionOutcome.PASS,
        "beats": CriterionOutcome.PASS,
    }
    beats = next(item for item in ledger.results if item.criterion_id == "beats")
    assert beats.observed == Fraction(1, 256)
    assert beats.observed_text == "0.0039"
    acc = next(item for item in ledger.results if item.criterion_id == "acc-floor")
    assert (acc.observed, acc.observed_text) == (Fraction(9, 10), "0.9000")
    assert ledger.registration_digest == reg.digest
    assert ledger.label_provenance is LabelProvenance.INDEPENDENT
    assert ledger.labels_predate_registration is False
    assert ledger.reasons == ()


def test_a_failing_hard_threshold_is_rejected() -> None:
    reg = registration((dataclasses.replace(ACC, threshold=Fraction(19, 20)), BEATS))
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2))
    assert ledger.verdict is Verdict.REJECTED
    assert ledger.reasons == ("hard_failed:acc-floor",)


def test_a_tiny_sample_is_never_a_pass() -> None:
    reg = registration()
    result = scenario(reg, both=2, wins=2)
    assert outcomes(reg, result) == {
        "acc-floor": "insufficient_sample",
        "beats": "insufficient_sample",
    }
    ledger = evaluate_acceptance(reg, result)
    assert ledger.verdict is Verdict.INCONCLUSIVE
    assert ledger.reasons == ("hard_inconclusive:acc-floor,beats",)
    acc = next(item for item in ledger.results if item.criterion_id == "acc-floor")
    assert acc.reasons == ("support 4 < 5",)


def test_all_ties_leave_the_baseline_criterion_inconclusive() -> None:
    reg = registration()
    result = scenario(reg, both=12, wins=0)
    pair = result.pair("cand-a")
    assert pair is not None and (pair.test.pairs, pair.test.ties) == (0, 12)
    assert outcomes(reg, result) == {"acc-floor": "pass", "beats": "insufficient_sample"}
    assert evaluate_acceptance(reg, result).verdict is Verdict.INCONCLUSIVE


def test_an_unattainable_alpha_is_insufficient_not_a_failure() -> None:
    reg = registration(minimum=1)
    ledger = evaluate_acceptance(reg, scenario(reg, both=5, wins=3))
    beats = next(item for item in ledger.results if item.criterion_id == "beats")
    assert beats.outcome is CriterionOutcome.INSUFFICIENT_SAMPLE
    assert beats.reasons == ("alpha 1/20 unattainable",)
    assert ledger.verdict is Verdict.INCONCLUSIVE


def test_a_non_significant_sign_test_fails() -> None:
    reg = registration()
    result = scenario(reg, both=10, wins=6, losses=4)
    ledger = evaluate_acceptance(reg, result)
    beats = next(item for item in ledger.results if item.criterion_id == "beats")
    assert beats.observed == Fraction(386, 1024)
    assert beats.outcome is CriterionOutcome.FAIL
    assert ledger.verdict is Verdict.REJECTED


def test_model_assisted_labels_never_accept_a_criterion_needing_independent_labels() -> None:
    reg = registration()
    result = scenario(reg, both=10, wins=8, neither=2, model_assisted=1)
    assert result.label_provenance is LabelProvenance.MODEL_ASSISTED
    ledger = evaluate_acceptance(reg, result)
    assert ledger.verdict is Verdict.INCONCLUSIVE
    assert all(item.outcome is CriterionOutcome.INSUFFICIENT_SAMPLE for item in ledger.results)
    assert all(item.reasons == ("independent_labels_required",) for item in ledger.results)
    assert ledger.label_provenance is LabelProvenance.MODEL_ASSISTED


def test_one_hard_independent_criterion_blocks_acceptance_on_model_assisted_labels() -> None:
    relaxed = dataclasses.replace(ACC, requires_independent_labels=False)
    reg = registration((relaxed, BEATS))
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2, model_assisted=3))
    assert {item.criterion_id: item.outcome for item in ledger.results} == {
        "acc-floor": CriterionOutcome.PASS,
        "beats": CriterionOutcome.INSUFFICIENT_SAMPLE,
    }
    assert ledger.verdict is Verdict.INCONCLUSIVE


def test_model_assisted_labels_may_pass_criteria_that_do_not_need_independence() -> None:
    reg = registration(
        (
            dataclasses.replace(ACC, requires_independent_labels=False),
            dataclasses.replace(BEATS, requires_independent_labels=False),
        )
    )
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2, model_assisted=20))
    assert ledger.verdict is Verdict.ACCEPTED
    assert ledger.label_provenance is LabelProvenance.MODEL_ASSISTED


def test_a_soft_criterion_is_reported_but_does_not_change_the_verdict() -> None:
    soft = ThresholdCriterion(
        "soft-recall", "cand-a", Metric.RECALL, Comparator.AT_LEAST, Fraction(1), hard=False
    )
    reg = registration((ACC, BEATS, soft))
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2))
    assert ledger.verdict is Verdict.ACCEPTED
    assert ledger.reasons == ("soft_not_passed:soft-recall",)


def test_without_a_hard_criterion_the_verdict_is_inconclusive() -> None:
    reg = registration((dataclasses.replace(ACC, hard=False),))
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2))
    assert ledger.verdict is Verdict.INCONCLUSIVE
    assert ledger.reasons == ("no_hard_criterion",)


def test_a_wilson_bound_is_stricter_than_the_point_estimate() -> None:
    point = dataclasses.replace(ACC, threshold=Fraction(9, 10))
    bound = dataclasses.replace(point, criterion_id="acc-wilson", statistic=Statistic.WILSON_BOUND)
    reg = registration((point, bound))
    ledger = evaluate_acceptance(reg, scenario(reg, both=10, wins=8, neither=2))
    results = {item.criterion_id: item for item in ledger.results}
    assert results["acc-floor"].outcome is CriterionOutcome.PASS  # 9/10 >= 9/10
    assert results["acc-wilson"].outcome is CriterionOutcome.FAIL  # lower bound ~0.699
    assert results["acc-wilson"].observed_text == "0.6990"
    assert ledger.verdict is Verdict.REJECTED


def test_a_wilson_upper_bound_serves_an_at_most_criterion() -> None:
    error_ceiling = ThresholdCriterion(
        "acc-ceiling",
        "baseline-majority",
        Metric.ACCURACY,
        Comparator.AT_MOST,
        Fraction(7, 10),
        statistic=Statistic.WILSON_BOUND,
    )
    reg = registration((error_ceiling,))
    # Baseline right on 10 of 20: point 0.5, Wilson upper ~0.70071 > 0.7.
    ledger = evaluate_acceptance(reg, scenario(reg, both=0, wins=10, losses=10))
    assert ledger.results[0].outcome is CriterionOutcome.FAIL
    assert ledger.results[0].observed_text == "0.7007"


def test_an_interval_width_ceiling_is_evaluated_exactly() -> None:
    reg = PreRegistration(
        protocol_id="proto-int",
        question_family="long_lead_release",
        outcome_kind=OutcomeKind.INTERVAL,
        methods=(BASELINE, CANDIDATE),
        metrics=(Metric.COVERAGE, Metric.MEAN_INTERVAL_WIDTH),
        criteria=(
            ThresholdCriterion(
                "width", "cand-a", Metric.MEAN_INTERVAL_WIDTH, Comparator.AT_MOST, Fraction(6)
            ),
        ),
        sample_size=SampleSizeRule(4),
        label_source=LabelSource("owner-labels", LabelProvenance.INDEPENDENT, False),
        cutoff_policy=CutoffPolicy(4, 2, 2, 3),
        confidence_z=Fraction(49, 25),
        frozen_at=T0 - 30 * DAY,
    )
    cases = FrozenCaseSet(
        tuple(
            LabeledCase(
                case_id=f"c{i}",
                as_of=T0 + i * DAY,
                evidence=(),
                label_determined_at=T0 + (i + 2) * DAY,
                label_evidence_ids=frozenset(),
                label_provenance=LabelProvenance.INDEPENDENT,
                actual=Fraction(10 * (i + 1)),
            )
            for i in range(4)
        )
    )
    bounds = [(8, 12), (15, 25), (31, 35), (38, 44)]
    candidate = MethodRun(
        "cand-a",
        "2",
        cases.digest,
        tuple(
            Prediction(f"c{i}", lower=Fraction(low), upper=Fraction(high))
            for i, (low, high) in enumerate(bounds)
        ),
        RUN_AT,
    )
    wide = MethodRun(
        "baseline-majority",
        "1",
        cases.digest,
        tuple(Prediction(f"c{i}", lower=Fraction(0), upper=Fraction(100)) for i in range(4)),
        RUN_AT,
    )
    result = compare_methods(
        reg, cases, ComparisonRequest(reg.digest, cases.digest, (wide, candidate))
    )
    assert isinstance(result, ComparisonResult)
    ledger = evaluate_acceptance(reg, result)
    assert ledger.results[0].observed == 6
    assert ledger.verdict is Verdict.ACCEPTED


def test_a_comparison_from_another_registration_is_refused() -> None:
    reg = registration()
    result = scenario(reg, both=10, wins=8, neither=2)
    changed = registration((dataclasses.replace(ACC, threshold=Fraction(1, 2)), BEATS))
    with pytest.raises(ProtocolMismatchError, match="protocol_changed_after_freeze"):
        evaluate_acceptance(changed, result)


SPEC = ThresholdSource(ThresholdSourceKind.SPEC, "spec:SCI-v1.0.1")
SECOND = timedelta(seconds=1)


def test_labels_that_predate_the_registration_are_surfaced_in_the_ledger() -> None:
    pinned = _case_set(20).digest
    reg = registration(frozen_at=RUN_AT, label_set_digest=pinned, threshold_source=SPEC)
    result = scenario(reg, both=10, wins=8, neither=2)
    assert result.labels_predate_registration is True
    ledger = evaluate_acceptance(reg, result)
    assert ledger.verdict is Verdict.ACCEPTED
    assert ledger.labels_predate_registration is True
    assert ledger.reasons == ("labels_predate_registration",)


def test_a_score_that_predates_the_registration_refuses_an_outcome() -> None:
    reg = registration()
    early = dataclasses.replace(
        scenario(reg, both=10, wins=8, neither=2), earliest_run_at=reg.frozen_at - SECOND
    )
    ledger = evaluate_acceptance(reg, early)
    assert ledger.verdict is Verdict.REFUSED
    assert ledger.results == ()
    assert ledger.reasons == ("score_predates_registration",)
    at_freeze = dataclasses.replace(early, earliest_run_at=reg.frozen_at)
    assert evaluate_acceptance(reg, at_freeze).verdict is Verdict.ACCEPTED


def test_a_ledger_refuses_a_comparison_over_another_label_set() -> None:
    reg = registration(label_set_digest=_case_set(20).digest)
    result = scenario(reg, both=10, wins=8, neither=2)
    assert evaluate_acceptance(reg, result).verdict is Verdict.ACCEPTED
    relabeled = dataclasses.replace(result, case_set_digest="cd" * 32)
    ledger = evaluate_acceptance(reg, relabeled)
    assert (ledger.verdict, ledger.reasons) == (Verdict.REFUSED, ("label_set_changed",))


def test_a_ledger_refuses_labels_first_without_a_fixed_threshold_source() -> None:
    reg = registration()
    first = dataclasses.replace(
        scenario(reg, both=10, wins=8, neither=2), labels_predate_registration=True
    )
    ledger = evaluate_acceptance(reg, first)
    assert (ledger.verdict, ledger.reasons) == (Verdict.REFUSED, ("threshold_source_required",))
    assert ledger.labels_predate_registration is True
    derived = registration(
        threshold_source=ThresholdSource(ThresholdSourceKind.DERIVED_FROM_LABELS, "labels:median")
    )
    from_labels = dataclasses.replace(first, registration_digest=derived.digest)
    ledger = evaluate_acceptance(derived, from_labels)
    assert (ledger.verdict, ledger.reasons) == (
        Verdict.REFUSED,
        ("threshold_source_derived_from_labels",),
    )

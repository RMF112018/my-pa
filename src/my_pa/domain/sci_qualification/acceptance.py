"""SCI-R062: the acceptance ledger evaluator.

`evaluate_acceptance` applies each registered criterion to a comparison result
and returns one `CriterionResult` per criterion, with an outcome in the closed
vocabulary `pass`, `fail`, `insufficient_sample`:

* a threshold criterion compares the exact metric (or, for `wilson_bound`, the
  Wilson lower bound for `at_least` and the upper bound for `at_most`) with
  the exact threshold; it is `insufficient_sample` when the metric's support
  is below the registered minimum or the metric is undefined;
* a beats-baseline criterion passes when the exact one-sided sign test p-value
  is at most `alpha`; it is `insufficient_sample` when the non-tied pairs are
  below the minimum support or when even a clean sweep could not reach
  `alpha` (`2**-n > alpha`), and `fail` otherwise;
* a criterion that requires independent labels is `insufficient_sample` with
  reason `independent_labels_required` when any label in the case set is
  `model_assisted`: there is no independent sample to evaluate it on, so it
  can neither pass nor be held against the method.

Before any criterion is evaluated the ledger re-checks the ordering rule
(owner ruling, 2026-12-13) on the comparison it is given, and refuses an
outcome with verdict `refused`, no criterion results and one closed reason
when:

* `score_predates_registration`: the earliest run or score is strictly
  before the registration's `frozen_at`;
* `label_set_changed`: the registration pinned a label-set digest and the
  comparison's case set is another;
* `threshold_source_derived_from_labels` / `threshold_source_required`: the
  thresholds came from the labels, or the labels predate the registration
  and no fixed threshold source is named.

`insufficient_sample` never passes. The overall verdict is closed too:
`refused` as above; `rejected` when any hard criterion fails; otherwise `inconclusive` when any
hard criterion is `insufficient_sample` or there is no hard criterion;
otherwise `accepted`. So `accepted` is impossible while any hard criterion is
inconclusive, and impossible for a model-assisted label set wherever a hard
criterion requires independent labels. Soft criteria are reported, and a
failing soft criterion is named in the reasons, but they never change the
verdict. The ledger carries the registration and case-set digests, the label
provenance and `labels_predate_registration` (also named in the reasons when
true, so the report shows that the labels came first); a comparison produced
under another registration raises `ProtocolMismatchError`. A ledger is
technical evidence only, never source readiness, owner acceptance or release
(SCI-SR-F005, F009).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.sci_qualification.comparison import ComparisonResult
from my_pa.domain.sci_qualification.exact import round_half_even, wilson_interval
from my_pa.domain.sci_qualification.registration import (
    AcceptanceCriterion,
    BaselineCriterion,
    Comparator,
    LabelProvenance,
    PreRegistration,
    Statistic,
    ThresholdSourceKind,
    encode_fraction,
)

__all__ = [
    "REPORT_PLACES",
    "AcceptanceLedger",
    "CriterionOutcome",
    "CriterionResult",
    "ProtocolMismatchError",
    "Verdict",
    "evaluate_acceptance",
]

#: Decimal places of the rendered observed value (half-even).
REPORT_PLACES: Final = 4


class CriterionOutcome(StrEnum):
    PASS = "pass"  # noqa: S105 - an outcome token, not a credential
    FAIL = "fail"
    INSUFFICIENT_SAMPLE = "insufficient_sample"


class Verdict(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"
    REFUSED = "refused"


class ProtocolMismatchError(ValueError):
    """The comparison was not produced under this registration."""


@dataclass(frozen=True)
class CriterionResult:
    criterion_id: str
    method_id: str
    hard: bool
    outcome: CriterionOutcome
    observed: Fraction | None
    observed_text: str | None
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class AcceptanceLedger:
    registration_digest: str
    case_set_digest: str
    label_provenance: LabelProvenance
    labels_predate_registration: bool
    results: tuple[CriterionResult, ...]
    verdict: Verdict
    reasons: tuple[str, ...]


def _result(
    criterion: AcceptanceCriterion,
    outcome: CriterionOutcome,
    observed: Fraction | None,
    *reasons: str,
) -> CriterionResult:
    return CriterionResult(
        criterion_id=criterion.criterion_id,
        method_id=criterion.method_id,
        hard=criterion.hard,
        outcome=outcome,
        observed=observed,
        observed_text=None if observed is None else round_half_even(observed, REPORT_PLACES),
        reasons=tuple(reasons),
    )


def _evaluate(
    registration: PreRegistration,
    comparison: ComparisonResult,
    criterion: AcceptanceCriterion,
) -> CriterionResult:
    insufficient = CriterionOutcome.INSUFFICIENT_SAMPLE
    if (
        criterion.requires_independent_labels
        and comparison.label_provenance is not LabelProvenance.INDEPENDENT
    ):
        return _result(criterion, insufficient, None, "independent_labels_required")
    minimum = registration.sample_size.minimum_support

    if isinstance(criterion, BaselineCriterion):
        pair = comparison.pair(criterion.method_id)
        if pair is None:  # registration validation makes this unreachable
            return _result(criterion, insufficient, None, "no_paired_comparison")
        test = pair.test
        observed = test.p_one_sided
        if test.pairs < minimum:
            return _result(criterion, insufficient, observed, f"pairs {test.pairs} < {minimum}")
        if test.min_attainable_one_sided > criterion.alpha:
            return _result(
                criterion,
                insufficient,
                observed,
                f"alpha {encode_fraction(criterion.alpha)} unattainable",
            )
        if observed <= criterion.alpha:
            return _result(criterion, CriterionOutcome.PASS, observed, "sign_test_significant")
        return _result(criterion, CriterionOutcome.FAIL, observed, "sign_test_not_significant")

    metrics = comparison.method(criterion.method_id)
    if metrics is None:  # registration validation makes this unreachable
        return _result(criterion, insufficient, None, "no_method_metrics")
    support = metrics.support(criterion.metric)
    point = metrics.value(criterion.metric)
    if support < minimum:
        return _result(criterion, insufficient, point, f"support {support} < {minimum}")
    if point is None:
        return _result(criterion, insufficient, None, "metric_undefined")
    observed = point
    if criterion.statistic is Statistic.WILSON_BOUND:
        successes, trials = metrics.proportion(criterion.metric)
        interval = wilson_interval(successes, trials, registration.confidence_z)
        observed = interval.lower if criterion.comparator is Comparator.AT_LEAST else interval.upper
    if criterion.comparator is Comparator.AT_LEAST:
        passed = observed >= criterion.threshold
    else:
        passed = observed <= criterion.threshold
    outcome = CriterionOutcome.PASS if passed else CriterionOutcome.FAIL
    return _result(criterion, outcome, observed, f"{criterion.statistic}_{criterion.comparator}")


def _ordering_refusal(registration: PreRegistration, comparison: ComparisonResult) -> str | None:
    if comparison.earliest_run_at < registration.frozen_at:
        return "score_predates_registration"
    pinned = registration.label_set_digest
    if pinned is not None and pinned != comparison.case_set_digest:
        return "label_set_changed"
    source = registration.threshold_source
    if source is not None and source.kind is ThresholdSourceKind.DERIVED_FROM_LABELS:
        return "threshold_source_derived_from_labels"
    if comparison.labels_predate_registration and source is None:
        return "threshold_source_required"
    return None


def evaluate_acceptance(
    registration: PreRegistration, comparison: ComparisonResult
) -> AcceptanceLedger:
    """Per-criterion outcomes and the closed overall verdict."""
    if comparison.registration_digest != registration.digest:
        raise ProtocolMismatchError("protocol_changed_after_freeze")
    refusal = _ordering_refusal(registration, comparison)
    if refusal is not None:
        return AcceptanceLedger(
            registration_digest=registration.digest,
            case_set_digest=comparison.case_set_digest,
            label_provenance=comparison.label_provenance,
            labels_predate_registration=comparison.labels_predate_registration,
            results=(),
            verdict=Verdict.REFUSED,
            reasons=(refusal,),
        )
    results = tuple(
        _evaluate(registration, comparison, criterion) for criterion in registration.criteria
    )
    hard = [item for item in results if item.hard]
    failed = [item.criterion_id for item in hard if item.outcome is CriterionOutcome.FAIL]
    open_ = [
        item.criterion_id for item in hard if item.outcome is CriterionOutcome.INSUFFICIENT_SAMPLE
    ]
    soft_failed = [
        item.criterion_id
        for item in results
        if not item.hard and item.outcome is not CriterionOutcome.PASS
    ]
    reasons: list[str] = []
    if failed:
        verdict = Verdict.REJECTED
        reasons.append(f"hard_failed:{','.join(failed)}")
    elif not hard:
        verdict = Verdict.INCONCLUSIVE
        reasons.append("no_hard_criterion")
    elif open_:
        verdict = Verdict.INCONCLUSIVE
    else:
        verdict = Verdict.ACCEPTED
    if open_:
        reasons.append(f"hard_inconclusive:{','.join(open_)}")
    if soft_failed:
        reasons.append(f"soft_not_passed:{','.join(soft_failed)}")
    if comparison.labels_predate_registration:
        reasons.append("labels_predate_registration")
    return AcceptanceLedger(
        registration_digest=registration.digest,
        case_set_digest=comparison.case_set_digest,
        label_provenance=comparison.label_provenance,
        labels_predate_registration=comparison.labels_predate_registration,
        results=results,
        verdict=verdict,
        reasons=tuple(reasons),
    )

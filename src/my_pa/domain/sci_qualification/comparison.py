"""SCI-R059 / SCI-R062: fair comparison of registered methods on one frozen case set.

`compare_methods` takes the pre-registration, the frozen case set and a
`ComparisonRequest` (the registration digest and the case-set digest it was
run against, and one `MethodRun` per method, with the instant it was run and
scored). It refuses, with a closed reason and no numbers:

* `protocol_changed_after_freeze`: the request's registration digest is not
  the registration's current digest;
* `case_set_mismatch`: the request, or any run, names another case-set
  digest, or a run's predicted case ids are not exactly the set's;
* `label_set_changed`: the registration pinned a label-set digest and the
  case set's digest differs (any label changed after the freeze voids the
  registration; a new registration is needed);
* `label_set_unregistered`: a label predates `frozen_at` but the
  registration pinned no label-set digest;
* `labeller_not_blind`: the registered labeller saw candidate outputs while
  the case set claims independent labels;
* `threshold_source_derived_from_labels`: the registered threshold source
  is the label data (refused whenever it is named);
* `threshold_source_required`: a label predates `frozen_at` and the
  registration names no threshold source;
* `score_predates_registration`: a run was run or scored strictly before
  `frozen_at` (a run at exactly `frozen_at` is allowed);
* `baseline_absent`: no run of the registered baseline;
* `registered_method_absent`: a registered candidate has no run (a candidate
  cannot be dropped after the fact);
* `unregistered_method` / `method_version_mismatch` / `duplicate_method_run`;
* `duplicate_prediction` / `prediction_shape_invalid`: a case predicted
  twice, a category for an interval question (or the reverse), or an
  interval whose lower end exceeds its upper end;
* `outcome_shape_mismatch`: a case's label does not fit the outcome kind.

Otherwise it returns exact per-method counts (`MethodMetrics`) and, for every
non-baseline method, an exact sign test against the baseline on per-case
success (categorical: the prediction equals the label; interval: the actual
lies in the closed interval). Precision, recall and F1 are one-vs-rest for
the registered positive label. A metric whose denominator is zero is
undefined (`None`), never zero. Results are sorted by method id and do not
depend on the order of runs or predictions.

Ordering (owner ruling, 2026-12-13): registration must precede every run and
score, not label determination. Labels determined before `frozen_at` are
allowed; the result records `labels_predate_registration` (computed from the
cases, never asserted by the caller) and the earliest run instant, which the
acceptance ledger checks again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from fractions import Fraction

from my_pa.domain.sci_qualification.cases import FrozenCaseSet, LabeledCase
from my_pa.domain.sci_qualification.exact import SignTest, ratio, sign_test
from my_pa.domain.sci_qualification.registration import (
    LabelProvenance,
    Metric,
    OutcomeKind,
    PreRegistration,
    ThresholdSourceKind,
    is_exact,
    require_aware,
)

__all__ = [
    "ComparisonRefusal",
    "ComparisonRefusalReason",
    "ComparisonRequest",
    "ComparisonResult",
    "MethodMetrics",
    "MethodRun",
    "PairedComparison",
    "Prediction",
    "compare_methods",
]


class ComparisonRefusalReason(StrEnum):
    PROTOCOL_CHANGED_AFTER_FREEZE = "protocol_changed_after_freeze"
    CASE_SET_MISMATCH = "case_set_mismatch"
    LABEL_SET_CHANGED = "label_set_changed"
    LABEL_SET_UNREGISTERED = "label_set_unregistered"
    LABELLER_NOT_BLIND = "labeller_not_blind"
    THRESHOLD_SOURCE_DERIVED_FROM_LABELS = "threshold_source_derived_from_labels"
    THRESHOLD_SOURCE_REQUIRED = "threshold_source_required"
    SCORE_PREDATES_REGISTRATION = "score_predates_registration"
    BASELINE_ABSENT = "baseline_absent"
    REGISTERED_METHOD_ABSENT = "registered_method_absent"
    UNREGISTERED_METHOD = "unregistered_method"
    METHOD_VERSION_MISMATCH = "method_version_mismatch"
    DUPLICATE_METHOD_RUN = "duplicate_method_run"
    DUPLICATE_PREDICTION = "duplicate_prediction"
    PREDICTION_SHAPE_INVALID = "prediction_shape_invalid"
    OUTCOME_SHAPE_MISMATCH = "outcome_shape_mismatch"


@dataclass(frozen=True)
class Prediction:
    """A method's prediction for one case: a category, or a closed interval."""

    case_id: str
    label: str | None = None
    lower: Fraction | None = None
    upper: Fraction | None = None


@dataclass(frozen=True)
class MethodRun:
    """One method's predictions over the case set, and when it was run and scored."""

    method_id: str
    version: str
    case_set_digest: str
    predictions: tuple[Prediction, ...]
    run_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.run_at, "run_at")


@dataclass(frozen=True)
class ComparisonRequest:
    registration_digest: str
    case_set_digest: str
    runs: tuple[MethodRun, ...]


@dataclass(frozen=True)
class ComparisonRefusal:
    reason: ComparisonRefusalReason
    detail: str


@dataclass(frozen=True)
class MethodMetrics:
    """Exact counts for one method over the frozen case set."""

    method_id: str
    version: str
    cases: int
    successes: int
    true_positives: int
    false_positives: int
    false_negatives: int
    width_total: Fraction
    per_case_success: tuple[bool, ...]

    def proportion(self, metric: Metric) -> tuple[int, int]:
        """`(successes, trials)` of a proportion metric."""
        if metric in (Metric.ACCURACY, Metric.COVERAGE):
            return (self.successes, self.cases)
        if metric is Metric.PRECISION:
            return (self.true_positives, self.true_positives + self.false_positives)
        if metric is Metric.RECALL:
            return (self.true_positives, self.true_positives + self.false_negatives)
        raise ValueError(f"{metric} is not a proportion")

    def support(self, metric: Metric) -> int:
        """The metric's denominator count (see `SampleSizeRule`)."""
        if metric is Metric.F1:
            return self.true_positives + self.false_positives + self.false_negatives
        if metric is Metric.MEAN_INTERVAL_WIDTH:
            return self.cases
        return self.proportion(metric)[1]

    def value(self, metric: Metric) -> Fraction | None:
        """The exact metric, or `None` when its denominator is zero."""
        if metric is Metric.MEAN_INTERVAL_WIDTH:
            return ratio(self.width_total, self.cases) if self.cases else None
        if metric is Metric.F1:
            denominator = 2 * self.true_positives + self.false_positives + self.false_negatives
            return ratio(2 * self.true_positives, denominator) if denominator else None
        successes, trials = self.proportion(metric)
        return ratio(successes, trials) if trials else None


@dataclass(frozen=True)
class PairedComparison:
    method_id: str
    baseline_id: str
    test: SignTest


@dataclass(frozen=True)
class ComparisonResult:
    registration_digest: str
    case_set_digest: str
    outcome_kind: OutcomeKind
    label_provenance: LabelProvenance
    methods: tuple[MethodMetrics, ...]
    paired: tuple[PairedComparison, ...]
    earliest_run_at: datetime
    labels_predate_registration: bool

    def method(self, method_id: str) -> MethodMetrics | None:
        return next((item for item in self.methods if item.method_id == method_id), None)

    def pair(self, method_id: str) -> PairedComparison | None:
        return next((item for item in self.paired if item.method_id == method_id), None)


def _shape_problem(kind: OutcomeKind, prediction: Prediction) -> str | None:
    interval = prediction.lower is not None or prediction.upper is not None
    if kind is OutcomeKind.CATEGORICAL:
        if prediction.label is None or interval:
            return f"{prediction.case_id}: a categorical question needs a label only"
        return None
    if prediction.label is not None or prediction.lower is None or prediction.upper is None:
        return f"{prediction.case_id}: an interval question needs lower and upper only"
    if not is_exact(prediction.lower) or not is_exact(prediction.upper):
        return f"{prediction.case_id}: interval ends must be Fractions"
    if prediction.lower > prediction.upper:
        return f"{prediction.case_id}: lower exceeds upper"
    return None


def _outcome_fits(kind: OutcomeKind, case: LabeledCase) -> bool:
    if kind is OutcomeKind.CATEGORICAL:
        return case.label is not None
    return case.actual is not None


def _metrics(
    registration: PreRegistration,
    run: MethodRun,
    cases: tuple[LabeledCase, ...],
    by_case: dict[str, Prediction],
) -> MethodMetrics:
    successes = true_positives = false_positives = false_negatives = 0
    width_total = Fraction(0)
    per_case: list[bool] = []
    positive = registration.positive_label
    for case in cases:
        prediction = by_case[case.case_id]
        if registration.outcome_kind is OutcomeKind.CATEGORICAL:
            success = prediction.label == case.label
            if positive is not None:
                predicted_positive = prediction.label == positive
                actually_positive = case.label == positive
                true_positives += predicted_positive and actually_positive
                false_positives += predicted_positive and not actually_positive
                false_negatives += actually_positive and not predicted_positive
        else:
            if prediction.lower is None or prediction.upper is None or case.actual is None:
                raise ValueError(f"{case.case_id}: interval shape was not checked")
            success = prediction.lower <= case.actual <= prediction.upper
            width_total += prediction.upper - prediction.lower
        successes += success
        per_case.append(success)
    return MethodMetrics(
        method_id=run.method_id,
        version=run.version,
        cases=len(cases),
        successes=successes,
        true_positives=true_positives,
        false_positives=false_positives,
        false_negatives=false_negatives,
        width_total=width_total,
        per_case_success=tuple(per_case),
    )


def _pair(candidate: MethodMetrics, baseline: MethodMetrics) -> PairedComparison:
    wins = losses = ties = 0
    for mine, theirs in zip(candidate.per_case_success, baseline.per_case_success, strict=True):
        if mine and not theirs:
            wins += 1
        elif theirs and not mine:
            losses += 1
        else:
            ties += 1
    return PairedComparison(candidate.method_id, baseline.method_id, sign_test(wins, losses, ties))


def _refuse(reason: ComparisonRefusalReason, detail: str) -> ComparisonRefusal:
    return ComparisonRefusal(reason, detail)


def compare_methods(
    registration: PreRegistration,
    case_set: FrozenCaseSet,
    request: ComparisonRequest,
) -> ComparisonResult | ComparisonRefusal:
    """Exact per-method metrics and paired tests, or one refusal."""
    reason = ComparisonRefusalReason
    if request.registration_digest != registration.digest:
        return _refuse(reason.PROTOCOL_CHANGED_AFTER_FREEZE, request.registration_digest)
    if request.case_set_digest != case_set.digest:
        return _refuse(reason.CASE_SET_MISMATCH, "request names another case set")
    early = sorted(
        case.case_id for case in case_set.cases if case.label_determined_at < registration.frozen_at
    )
    if registration.label_set_digest is not None:
        if registration.label_set_digest != case_set.digest:
            return _refuse(reason.LABEL_SET_CHANGED, "the case set is not the registered one")
    elif early:
        return _refuse(reason.LABEL_SET_UNREGISTERED, ",".join(early))
    if (
        registration.label_source.labeller_saw_candidate_outputs
        and case_set.label_provenance is LabelProvenance.INDEPENDENT
    ):
        return _refuse(reason.LABELLER_NOT_BLIND, registration.label_source.source_id)
    source = registration.threshold_source
    if source is not None and source.kind is ThresholdSourceKind.DERIVED_FROM_LABELS:
        return _refuse(reason.THRESHOLD_SOURCE_DERIVED_FROM_LABELS, source.reference)
    if early and source is None:
        return _refuse(reason.THRESHOLD_SOURCE_REQUIRED, ",".join(early))
    premature = sorted(run.method_id for run in request.runs if run.run_at < registration.frozen_at)
    if premature:
        return _refuse(reason.SCORE_PREDATES_REGISTRATION, ",".join(premature))
    for case in case_set.cases:
        if not _outcome_fits(registration.outcome_kind, case):
            return _refuse(reason.OUTCOME_SHAPE_MISMATCH, case.case_id)

    runs = sorted(request.runs, key=lambda run: run.method_id)
    run_ids = [run.method_id for run in runs]
    duplicates = sorted({item for item in run_ids if run_ids.count(item) > 1})
    if duplicates:
        return _refuse(reason.DUPLICATE_METHOD_RUN, ",".join(duplicates))
    baseline = registration.baseline
    if baseline.method_id not in run_ids:
        return _refuse(reason.BASELINE_ABSENT, baseline.method_id)
    for run in runs:
        registered = registration.method(run.method_id)
        if registered is None:
            return _refuse(reason.UNREGISTERED_METHOD, run.method_id)
        if registered.version != run.version:
            return _refuse(reason.METHOD_VERSION_MISMATCH, f"{run.method_id}@{run.version}")
    missing = sorted({method.method_id for method in registration.methods} - set(run_ids))
    if missing:
        return _refuse(reason.REGISTERED_METHOD_ABSENT, ",".join(missing))

    expected = set(case_set.case_ids)
    metrics: list[MethodMetrics] = []
    for run in runs:
        if run.case_set_digest != case_set.digest:
            return _refuse(reason.CASE_SET_MISMATCH, f"{run.method_id} saw another case set")
        by_case: dict[str, Prediction] = {}
        for prediction in sorted(run.predictions, key=lambda item: item.case_id):
            if prediction.case_id in by_case:
                return _refuse(reason.DUPLICATE_PREDICTION, f"{run.method_id}:{prediction.case_id}")
            problem = _shape_problem(registration.outcome_kind, prediction)
            if problem is not None:
                return _refuse(reason.PREDICTION_SHAPE_INVALID, f"{run.method_id}: {problem}")
            by_case[prediction.case_id] = prediction
        if set(by_case) != expected:
            return _refuse(
                reason.CASE_SET_MISMATCH,
                f"{run.method_id}: missing {sorted(expected - set(by_case))}, "
                f"extra {sorted(set(by_case) - expected)}",
            )
        metrics.append(_metrics(registration, run, case_set.cases, by_case))

    baseline_metrics = next(item for item in metrics if item.method_id == baseline.method_id)
    paired = tuple(
        _pair(item, baseline_metrics) for item in metrics if item.method_id != baseline.method_id
    )
    return ComparisonResult(
        registration_digest=registration.digest,
        case_set_digest=case_set.digest,
        outcome_kind=registration.outcome_kind,
        label_provenance=case_set.label_provenance,
        methods=tuple(metrics),
        paired=paired,
        earliest_run_at=min(run.run_at for run in runs).astimezone(UTC),
        labels_predate_registration=bool(early),
    )

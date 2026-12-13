"""SCI-R059: the immutable pre-registration of a qualification protocol.

A `PreRegistration` fixes, before any comparison is run, the question family,
the outcome kind, the candidate methods (each `method_id` and `version`, with
exactly one simple baseline), the metrics, the acceptance criteria and their
thresholds, the sample-size rule, the label source and its provenance, the
cutoff policy for rolling-origin splits, the confidence critical value and the
`frozen_at` instant.

Ordering (owner ruling, 2026-12-13): the registration must precede any
candidate run or scoring against the cases, not the determination of the
labels. So it also records the digest of the label set it was frozen against
(`label_set_digest`, the `FrozenCaseSet.digest`) when the labels already
exist, and the named fixed source of its thresholds (`threshold_source`).
When any label predates `frozen_at` the registration must pin the label set
and name a fixed threshold source that is not the label data;
`comparison.compare_methods` enforces both, refuses any label change after
the freeze (`label_set_changed`) and any run before it
(`score_predates_registration`). A label source whose labeller saw candidate
outputs cannot claim `independent` provenance (`labeller_not_blind`).

Its `digest` is `sha256(b"sci-qualification-registration-v1\\n" +
canonical_json(document))` over the lineage package's canonical JSON encoder
(ADR-014 decision 6). Every collection is stored sorted, so the same protocol
written in any order has the same digest, and any change to a method, version,
metric, criterion, threshold or rule gives a different one. A comparison names
the digest it was run against; `comparison.compare_methods` refuses a run whose
digest is not the current registration's with `protocol_changed_after_freeze`.

Thresholds and the critical value are `Fraction`s, encoded as the string
`"numerator/denominator"` in lowest terms; instants are timezone-aware and
encoded as UTC ISO-8601 text. A malformed protocol raises
`InvalidRegistrationError` with a closed `code` at construction, so no
comparison can reference one.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json

__all__ = [
    "CATEGORICAL_METRICS",
    "INTERVAL_METRICS",
    "REGISTRATION_DIGEST_PREFIX",
    "WILSON_METRICS",
    "AcceptanceCriterion",
    "BaselineCriterion",
    "CandidateMethod",
    "Comparator",
    "CutoffPolicy",
    "InvalidRegistrationError",
    "LabelProvenance",
    "LabelSource",
    "Metric",
    "OutcomeKind",
    "PreRegistration",
    "SampleSizeRule",
    "Statistic",
    "ThresholdCriterion",
    "ThresholdSource",
    "ThresholdSourceKind",
    "encode_fraction",
    "encode_instant",
    "is_exact",
    "require_aware",
]

REGISTRATION_DIGEST_PREFIX: Final = b"sci-qualification-registration-v1\n"
_SCHEMA_VERSION: Final = 2
_IDENTIFIER: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_FAMILY: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")


class InvalidRegistrationError(ValueError):
    """A pre-registration (or a value it holds) is malformed."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class OutcomeKind(StrEnum):
    CATEGORICAL = "categorical"
    INTERVAL = "interval"


class Metric(StrEnum):
    ACCURACY = "accuracy"
    PRECISION = "precision"
    RECALL = "recall"
    F1 = "f1"
    COVERAGE = "coverage"
    MEAN_INTERVAL_WIDTH = "mean_interval_width"


CATEGORICAL_METRICS: Final = frozenset(
    {Metric.ACCURACY, Metric.PRECISION, Metric.RECALL, Metric.F1}
)
INTERVAL_METRICS: Final = frozenset({Metric.COVERAGE, Metric.MEAN_INTERVAL_WIDTH})
#: Metrics that are a binomial proportion (successes over trials).
WILSON_METRICS: Final = frozenset(
    {Metric.ACCURACY, Metric.PRECISION, Metric.RECALL, Metric.COVERAGE}
)
_POSITIVE_LABEL_METRICS: Final = frozenset({Metric.PRECISION, Metric.RECALL, Metric.F1})


class Comparator(StrEnum):
    AT_LEAST = "at_least"
    AT_MOST = "at_most"


class Statistic(StrEnum):
    """What a threshold is compared with: the point estimate or a Wilson bound.

    `WILSON_BOUND` uses the lower bound for `AT_LEAST` and the upper bound for
    `AT_MOST`, so a pass holds at the registered confidence.
    """

    POINT = "point"
    WILSON_BOUND = "wilson_bound"


class LabelProvenance(StrEnum):
    INDEPENDENT = "independent"
    MODEL_ASSISTED = "model_assisted"


class ThresholdSourceKind(StrEnum):
    """Where the registered thresholds come from.

    Every kind but `derived_from_labels` is a fixed source named before the
    comparison; `derived_from_labels` exists so that the comparison can
    refuse it by name.
    """

    SPEC = "spec"
    PRIOR_REGISTERED_PROTOCOL = "prior_registered_protocol"
    EXTERNAL_STANDARD = "external_standard"
    OWNER_DECISION = "owner_decision"
    DERIVED_FROM_LABELS = "derived_from_labels"


def require_aware(value: datetime, what: str) -> datetime:
    """`value` itself, refusing a naive instant."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidRegistrationError("naive_instant", f"{what} must be timezone-aware")
    return value


def encode_instant(value: datetime) -> str:
    """UTC ISO-8601 text of an aware instant."""
    return require_aware(value, "instant").astimezone(UTC).isoformat()


def encode_fraction(value: Fraction) -> str:
    """`"numerator/denominator"` in lowest terms."""
    return f"{value.numerator}/{value.denominator}"


def is_exact(value: object) -> bool:
    """`value` is a `Fraction` (a `float` or `Decimal` never is)."""
    return isinstance(value, Fraction)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _identifier(value: object, what: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise InvalidRegistrationError("invalid_identifier", f"{what} {value!r}")
    return value


@dataclass(frozen=True)
class CandidateMethod:
    """A registered method, pinned by id and version; one is the baseline."""

    method_id: str
    version: str
    baseline: bool = False

    def __post_init__(self) -> None:
        _identifier(self.method_id, "method_id")
        _identifier(self.version, "version")

    def canonical(self) -> dict[str, object]:
        return {"baseline": self.baseline, "method_id": self.method_id, "version": self.version}


@dataclass(frozen=True)
class ThresholdCriterion:
    """`metric` of `method_id` compared with `threshold`."""

    criterion_id: str
    method_id: str
    metric: Metric
    comparator: Comparator
    threshold: Fraction
    statistic: Statistic = Statistic.POINT
    hard: bool = True
    requires_independent_labels: bool = True

    def __post_init__(self) -> None:
        _identifier(self.criterion_id, "criterion_id")
        _identifier(self.method_id, "method_id")
        if not is_exact(self.threshold):
            raise InvalidRegistrationError("threshold_not_exact", self.criterion_id)
        if self.metric is Metric.MEAN_INTERVAL_WIDTH:
            if self.threshold < 0:
                raise InvalidRegistrationError("threshold_out_of_range", self.criterion_id)
        elif not 0 <= self.threshold <= 1:
            raise InvalidRegistrationError("threshold_out_of_range", self.criterion_id)
        if self.statistic is Statistic.WILSON_BOUND and self.metric not in WILSON_METRICS:
            raise InvalidRegistrationError("wilson_needs_a_proportion", self.criterion_id)

    def canonical(self) -> dict[str, object]:
        return {
            "comparator": str(self.comparator),
            "criterion_id": self.criterion_id,
            "hard": self.hard,
            "kind": "threshold",
            "method_id": self.method_id,
            "metric": str(self.metric),
            "requires_independent_labels": self.requires_independent_labels,
            "statistic": str(self.statistic),
            "threshold": encode_fraction(self.threshold),
        }


@dataclass(frozen=True)
class BaselineCriterion:
    """`method_id` must beat the baseline: exact one-sided sign test p <= `alpha`."""

    criterion_id: str
    method_id: str
    alpha: Fraction
    hard: bool = True
    requires_independent_labels: bool = True

    def __post_init__(self) -> None:
        _identifier(self.criterion_id, "criterion_id")
        _identifier(self.method_id, "method_id")
        if not is_exact(self.alpha) or not 0 < self.alpha < 1:
            raise InvalidRegistrationError("alpha_out_of_range", self.criterion_id)

    def canonical(self) -> dict[str, object]:
        return {
            "alpha": encode_fraction(self.alpha),
            "criterion_id": self.criterion_id,
            "hard": self.hard,
            "kind": "beats_baseline",
            "method_id": self.method_id,
            "requires_independent_labels": self.requires_independent_labels,
        }


AcceptanceCriterion = ThresholdCriterion | BaselineCriterion


@dataclass(frozen=True)
class SampleSizeRule:
    """A criterion is evaluated only when its metric's support reaches the minimum.

    Support is the metric's denominator count: cases for accuracy, coverage and
    width; predicted positives for precision; actual positives for recall;
    `TP + FP + FN` for F1; non-tied pairs for the sign test.
    """

    minimum_support: int

    def __post_init__(self) -> None:
        if not _is_count(self.minimum_support) or self.minimum_support < 1:
            raise InvalidRegistrationError("minimum_support_out_of_range", "minimum_support")

    def canonical(self) -> dict[str, object]:
        return {"minimum_support": self.minimum_support}


@dataclass(frozen=True)
class LabelSource:
    """Where the labels come from, the provenance expected, and labeller blindness.

    `labeller_saw_candidate_outputs` has no default: blindness is recorded,
    never assumed. A labeller who saw any candidate output is not blind, so
    such a source cannot be `independent` (`labeller_not_blind`).
    """

    source_id: str
    provenance: LabelProvenance
    labeller_saw_candidate_outputs: bool

    def __post_init__(self) -> None:
        _identifier(self.source_id, "label source_id")
        if not isinstance(self.labeller_saw_candidate_outputs, bool):
            raise InvalidRegistrationError("labeller_blindness_unrecorded", self.source_id)
        if self.labeller_saw_candidate_outputs and self.provenance is LabelProvenance.INDEPENDENT:
            raise InvalidRegistrationError("labeller_not_blind", self.source_id)

    def canonical(self) -> dict[str, object]:
        return {
            "labeller_saw_candidate_outputs": self.labeller_saw_candidate_outputs,
            "provenance": str(self.provenance),
            "source_id": self.source_id,
        }


@dataclass(frozen=True)
class ThresholdSource:
    """The named fixed source of the thresholds, e.g. `spec` / `spec:SCI-v1.0.1`."""

    kind: ThresholdSourceKind
    reference: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ThresholdSourceKind):
            raise InvalidRegistrationError("invalid_threshold_source", repr(self.kind))
        _identifier(self.reference, "threshold source reference")

    def canonical(self) -> dict[str, object]:
        return {"kind": str(self.kind), "reference": self.reference}


@dataclass(frozen=True)
class CutoffPolicy:
    """Rolling-origin folds: `initial_train` cases, then `test_size` per fold.

    Fold `k` tests the cases at time-ordered positions `initial_train + k *
    step` onward; at most `max_folds` folds.
    """

    initial_train: int
    test_size: int
    step: int
    max_folds: int

    def __post_init__(self) -> None:
        for name in ("initial_train", "test_size", "step", "max_folds"):
            value = getattr(self, name)
            if not _is_count(value) or value < 1:
                raise InvalidRegistrationError("cutoff_policy_out_of_range", name)

    def canonical(self) -> dict[str, object]:
        return {
            "initial_train": self.initial_train,
            "max_folds": self.max_folds,
            "step": self.step,
            "test_size": self.test_size,
        }


@dataclass(frozen=True)
class PreRegistration:
    """An immutable qualification protocol; see the module docstring."""

    protocol_id: str
    question_family: str
    outcome_kind: OutcomeKind
    methods: tuple[CandidateMethod, ...]
    metrics: tuple[Metric, ...]
    criteria: tuple[AcceptanceCriterion, ...]
    sample_size: SampleSizeRule
    label_source: LabelSource
    cutoff_policy: CutoffPolicy
    confidence_z: Fraction
    frozen_at: datetime
    positive_label: str | None = None
    label_set_digest: str | None = None
    threshold_source: ThresholdSource | None = None

    def __post_init__(self) -> None:
        _identifier(self.protocol_id, "protocol_id")
        if (
            self.label_set_digest is not None
            and _SHA256_HEX.fullmatch(str(self.label_set_digest)) is None
        ):
            raise InvalidRegistrationError("invalid_label_set_digest", repr(self.label_set_digest))
        if self.threshold_source is not None and not isinstance(
            self.threshold_source, ThresholdSource
        ):
            raise InvalidRegistrationError("invalid_threshold_source", "threshold_source")
        if _FAMILY.fullmatch(self.question_family) is None:
            raise InvalidRegistrationError("invalid_question_family", self.question_family)
        require_aware(self.frozen_at, "frozen_at")
        if not is_exact(self.confidence_z) or self.confidence_z <= 0:
            raise InvalidRegistrationError("confidence_z_out_of_range", "confidence_z")

        methods = tuple(sorted(self.methods, key=lambda method: method.method_id))
        ids = [method.method_id for method in methods]
        if len(set(ids)) != len(ids):
            raise InvalidRegistrationError("duplicate_method", ",".join(ids))
        baselines = [method for method in methods if method.baseline]
        if len(baselines) != 1:
            raise InvalidRegistrationError("exactly_one_baseline", str(len(baselines)))
        if len(methods) < 2:
            raise InvalidRegistrationError("no_candidate_method", "only the baseline")

        metrics = tuple(sorted(set(self.metrics)))
        if len(metrics) != len(self.metrics) or not metrics:
            raise InvalidRegistrationError("metrics_not_a_set", ",".join(self.metrics))
        allowed = (
            CATEGORICAL_METRICS
            if self.outcome_kind is OutcomeKind.CATEGORICAL
            else INTERVAL_METRICS
        )
        if not set(metrics) <= allowed:
            raise InvalidRegistrationError("metric_not_for_outcome_kind", str(self.outcome_kind))
        if set(metrics) & _POSITIVE_LABEL_METRICS and self.positive_label is None:
            raise InvalidRegistrationError("positive_label_required", "precision/recall/f1")
        if self.positive_label is not None and self.outcome_kind is OutcomeKind.INTERVAL:
            raise InvalidRegistrationError("positive_label_not_for_intervals", "positive_label")

        criteria = tuple(sorted(self.criteria, key=lambda criterion: criterion.criterion_id))
        criterion_ids = [criterion.criterion_id for criterion in criteria]
        if len(set(criterion_ids)) != len(criterion_ids):
            raise InvalidRegistrationError("duplicate_criterion", ",".join(criterion_ids))
        baseline_id = baselines[0].method_id
        for criterion in criteria:
            if criterion.method_id not in ids:
                raise InvalidRegistrationError(
                    "criterion_method_unregistered", criterion.criterion_id
                )
            if isinstance(criterion, BaselineCriterion) and criterion.method_id == baseline_id:
                raise InvalidRegistrationError("baseline_against_itself", criterion.criterion_id)
            if isinstance(criterion, ThresholdCriterion) and criterion.metric not in metrics:
                raise InvalidRegistrationError(
                    "criterion_metric_unregistered", criterion.criterion_id
                )

        object.__setattr__(self, "methods", methods)
        object.__setattr__(self, "metrics", metrics)
        object.__setattr__(self, "criteria", criteria)

    @property
    def baseline(self) -> CandidateMethod:
        return next(method for method in self.methods if method.baseline)

    def method(self, method_id: str) -> CandidateMethod | None:
        return next((method for method in self.methods if method.method_id == method_id), None)

    def canonical(self) -> dict[str, object]:
        return {
            "confidence_z": encode_fraction(self.confidence_z),
            "criteria": [criterion.canonical() for criterion in self.criteria],
            "cutoff_policy": self.cutoff_policy.canonical(),
            "frozen_at": encode_instant(self.frozen_at),
            "label_set_digest": self.label_set_digest,
            "label_source": self.label_source.canonical(),
            "methods": [method.canonical() for method in self.methods],
            "metrics": [str(metric) for metric in self.metrics],
            "outcome_kind": str(self.outcome_kind),
            "positive_label": self.positive_label,
            "protocol_id": self.protocol_id,
            "question_family": self.question_family,
            "sample_size": self.sample_size.canonical(),
            "schema_version": _SCHEMA_VERSION,
            "threshold_source": None
            if self.threshold_source is None
            else self.threshold_source.canonical(),
        }

    def canonical_text(self) -> str:
        return canonical_json(self.canonical())

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            REGISTRATION_DIGEST_PREFIX + self.canonical_text().encode("utf-8")
        ).hexdigest()

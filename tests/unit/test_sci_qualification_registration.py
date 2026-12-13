"""SCI-WP12 pre-registration: immutable, canonical, digested; changes are visible (FAST).

Synthetic protocol only.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

import pytest

from my_pa.domain.sci_qualification.registration import (
    BaselineCriterion,
    CandidateMethod,
    Comparator,
    CutoffPolicy,
    InvalidRegistrationError,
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

FROZEN = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
BASELINE = CandidateMethod("baseline-majority", "1", baseline=True)
CANDIDATE = CandidateMethod("cand-a", "2")
ACCURACY = ThresholdCriterion(
    "acc-floor", "cand-a", Metric.ACCURACY, Comparator.AT_LEAST, Fraction(3, 5)
)
BEATS = BaselineCriterion("beats-baseline", "cand-a", Fraction(1, 20))
LABEL_SET = "ab" * 32
SPEC = ThresholdSource(ThresholdSourceKind.SPEC, "spec:SCI-v1.0.1")


def make(**overrides: object) -> PreRegistration:
    fields: dict[str, object] = {
        "protocol_id": "proto-1",
        "question_family": "long_lead_release",
        "outcome_kind": OutcomeKind.CATEGORICAL,
        "methods": (BASELINE, CANDIDATE),
        "metrics": (Metric.ACCURACY, Metric.PRECISION, Metric.RECALL, Metric.F1),
        "criteria": (ACCURACY, BEATS),
        "sample_size": SampleSizeRule(5),
        "label_source": LabelSource("owner-labels", LabelProvenance.INDEPENDENT, False),
        "cutoff_policy": CutoffPolicy(initial_train=4, test_size=2, step=2, max_folds=3),
        "confidence_z": Fraction(49, 25),
        "frozen_at": FROZEN,
        "positive_label": "late",
    }
    fields.update(overrides)
    return PreRegistration(**fields)  # type: ignore[arg-type]


def test_digest_is_a_stable_sha256_over_canonical_json() -> None:
    registration = make()
    assert len(registration.digest) == 64
    assert registration.digest == make().digest
    text = registration.canonical_text()
    assert '"frozen_at":"2026-01-05T09:00:00+00:00"' in text
    assert '"threshold":"3/5"' in text
    assert '"confidence_z":"49/25"' in text
    assert '"label_set_digest":null' in text
    assert '"threshold_source":null' in text
    assert '"labeller_saw_candidate_outputs":false' in text
    assert " " not in text
    pinned = make(label_set_digest=LABEL_SET, threshold_source=SPEC).canonical_text()
    assert f'"label_set_digest":"{LABEL_SET}"' in pinned
    assert '"threshold_source":{"kind":"spec","reference":"spec:SCI-v1.0.1"}' in pinned


@pytest.mark.parametrize(
    "ordering",
    [{}, {"label_set_digest": LABEL_SET, "threshold_source": SPEC}],
)
def test_reordering_gives_an_identical_digest(ordering: dict[str, Any]) -> None:
    reordered = make(
        methods=(CANDIDATE, BASELINE),
        metrics=(Metric.F1, Metric.RECALL, Metric.ACCURACY, Metric.PRECISION),
        criteria=(BEATS, ACCURACY),
        **ordering,
    )
    assert reordered.digest == make(**ordering).digest
    assert reordered.canonical_text() == make(**ordering).canonical_text()


def test_equal_values_written_differently_give_an_identical_digest() -> None:
    same_instant = FROZEN.astimezone(timezone(timedelta(hours=-5)))
    threshold = dataclasses.replace(ACCURACY, threshold=Fraction(6, 10))
    assert make(frozen_at=same_instant, criteria=(threshold, BEATS)).digest == make().digest


@pytest.mark.parametrize(
    "change",
    [
        {"criteria": (dataclasses.replace(ACCURACY, threshold=Fraction(1, 2)), BEATS)},
        {"criteria": (dataclasses.replace(ACCURACY, comparator=Comparator.AT_MOST), BEATS)},
        {"criteria": (dataclasses.replace(ACCURACY, statistic=Statistic.WILSON_BOUND), BEATS)},
        {"criteria": (dataclasses.replace(ACCURACY, hard=False), BEATS)},
        {"criteria": (ACCURACY, dataclasses.replace(BEATS, alpha=Fraction(1, 10)))},
        {"criteria": (ACCURACY,)},
        {"metrics": (Metric.ACCURACY, Metric.PRECISION, Metric.RECALL)},
        {"methods": (BASELINE, CandidateMethod("cand-a", "3"))},
        {"methods": (BASELINE, CANDIDATE, CandidateMethod("cand-b", "1"))},
        {"sample_size": SampleSizeRule(6)},
        {"label_source": LabelSource("owner-labels", LabelProvenance.MODEL_ASSISTED, False)},
        {"label_source": LabelSource("owner-labels", LabelProvenance.MODEL_ASSISTED, True)},
        {"label_set_digest": LABEL_SET},
        {"label_set_digest": "cd" * 32},
        {"threshold_source": SPEC},
        {"threshold_source": ThresholdSource(ThresholdSourceKind.SPEC, "spec:SCI-v1.0.2")},
        {"threshold_source": ThresholdSource(ThresholdSourceKind.OWNER_DECISION, "owner:2026-12")},
        {"cutoff_policy": CutoffPolicy(initial_train=5, test_size=2, step=2, max_folds=3)},
        {"frozen_at": FROZEN + timedelta(seconds=1)},
        {"confidence_z": Fraction(5, 2)},
        {"positive_label": "on_time"},
        {"question_family": "procurement_risk"},
    ],
)
def test_any_change_after_freeze_changes_the_digest(change: dict[str, Any]) -> None:
    assert make(**change).digest != make().digest


@pytest.mark.parametrize(
    "change",
    [
        {"label_set_digest": "cd" * 32},
        {"threshold_source": ThresholdSource(ThresholdSourceKind.EXTERNAL_STANDARD, "iso:9001")},
    ],
)
def test_a_changed_label_set_or_threshold_source_changes_a_pinned_digest(
    change: dict[str, Any],
) -> None:
    pinned = {"label_set_digest": LABEL_SET, "threshold_source": SPEC}
    assert make(**{**pinned, **change}).digest != make(**pinned).digest


def test_a_registration_is_immutable() -> None:
    registration = make()
    with pytest.raises(dataclasses.FrozenInstanceError):
        registration.confidence_z = Fraction(1)  # type: ignore[misc]
    assert isinstance(registration.methods, tuple)
    assert isinstance(registration.criteria, tuple)


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"methods": (CANDIDATE, CandidateMethod("cand-b", "1"))}, "exactly_one_baseline"),
        (
            {"methods": (BASELINE, CandidateMethod("other-base", "1", baseline=True), CANDIDATE)},
            "exactly_one_baseline",
        ),
        ({"methods": (BASELINE,), "criteria": ()}, "no_candidate_method"),
        ({"methods": (BASELINE, CANDIDATE, CandidateMethod("cand-a", "9"))}, "duplicate_method"),
        ({"frozen_at": datetime(2026, 1, 5, 9, 0)}, "naive_instant"),
        ({"positive_label": None}, "positive_label_required"),
        ({"metrics": (Metric.ACCURACY, Metric.COVERAGE)}, "metric_not_for_outcome_kind"),
        ({"metrics": (Metric.ACCURACY, Metric.ACCURACY)}, "metrics_not_a_set"),
        ({"criteria": (ACCURACY, ACCURACY)}, "duplicate_criterion"),
        (
            {"criteria": (dataclasses.replace(ACCURACY, method_id="cand-z"),)},
            "criterion_method_unregistered",
        ),
        (
            {"criteria": (dataclasses.replace(BEATS, method_id="baseline-majority"),)},
            "baseline_against_itself",
        ),
        (
            {
                "outcome_kind": OutcomeKind.INTERVAL,
                "metrics": (Metric.F1,),
                "criteria": (BEATS,),
                "positive_label": None,
            },
            "metric_not_for_outcome_kind",
        ),
        (
            {"metrics": (Metric.PRECISION,), "criteria": (ACCURACY,)},
            "criterion_metric_unregistered",
        ),
        ({"confidence_z": Fraction(0)}, "confidence_z_out_of_range"),
        ({"question_family": "Bad Family"}, "invalid_question_family"),
        ({"protocol_id": " proto"}, "invalid_identifier"),
        ({"label_set_digest": "AB" * 32}, "invalid_label_set_digest"),
        ({"label_set_digest": "ab" * 31}, "invalid_label_set_digest"),
        ({"threshold_source": "spec:SCI-v1.0.1"}, "invalid_threshold_source"),
    ],
)
def test_a_malformed_protocol_is_refused(overrides: dict[str, Any], code: str) -> None:
    with pytest.raises(InvalidRegistrationError) as raised:
        make(**overrides)
    assert raised.value.code == code


def test_interval_protocols_take_interval_metrics_only() -> None:
    width = ThresholdCriterion(
        "width", "cand-a", Metric.MEAN_INTERVAL_WIDTH, Comparator.AT_MOST, Fraction(10)
    )
    registration = make(
        outcome_kind=OutcomeKind.INTERVAL,
        metrics=(Metric.COVERAGE, Metric.MEAN_INTERVAL_WIDTH),
        criteria=(width,),
        positive_label=None,
    )
    assert registration.metrics == (Metric.COVERAGE, Metric.MEAN_INTERVAL_WIDTH)
    with pytest.raises(InvalidRegistrationError) as raised:
        make(
            outcome_kind=OutcomeKind.INTERVAL,
            metrics=(Metric.COVERAGE,),
            criteria=(),
            positive_label="late",
        )
    assert raised.value.code == "positive_label_not_for_intervals"


@pytest.mark.parametrize(
    ("build", "code"),
    [
        (
            lambda: ThresholdCriterion(
                "c",
                "m",
                Metric.ACCURACY,
                Comparator.AT_LEAST,
                0.6,  # type: ignore[arg-type]
            ),
            "threshold_not_exact",
        ),
        (
            lambda: ThresholdCriterion(
                "c", "m", Metric.ACCURACY, Comparator.AT_LEAST, Fraction(3, 2)
            ),
            "threshold_out_of_range",
        ),
        (
            lambda: ThresholdCriterion(
                "c", "m", Metric.MEAN_INTERVAL_WIDTH, Comparator.AT_MOST, Fraction(-1)
            ),
            "threshold_out_of_range",
        ),
        (
            lambda: ThresholdCriterion(
                "c", "m", Metric.F1, Comparator.AT_LEAST, Fraction(1, 2), Statistic.WILSON_BOUND
            ),
            "wilson_needs_a_proportion",
        ),
        (lambda: BaselineCriterion("c", "m", Fraction(1)), "alpha_out_of_range"),
        (lambda: BaselineCriterion("c", "m", 0.05), "alpha_out_of_range"),  # type: ignore[arg-type]
        (lambda: SampleSizeRule(0), "minimum_support_out_of_range"),
        (lambda: CutoffPolicy(0, 1, 1, 1), "cutoff_policy_out_of_range"),
        (lambda: CandidateMethod("m", ""), "invalid_identifier"),
        (
            lambda: LabelSource("owner-labels", LabelProvenance.INDEPENDENT, True),
            "labeller_not_blind",
        ),
        (
            lambda: LabelSource(
                "owner-labels",
                LabelProvenance.MODEL_ASSISTED,
                None,  # type: ignore[arg-type]
            ),
            "labeller_blindness_unrecorded",
        ),
        (
            lambda: ThresholdSource("spec", "spec:SCI-v1.0.1"),  # type: ignore[arg-type]
            "invalid_threshold_source",
        ),
        (
            lambda: ThresholdSource(ThresholdSourceKind.SPEC, ""),
            "invalid_identifier",
        ),
    ],
)
def test_parts_refuse_inexact_or_out_of_range_values(
    build: Callable[[], object], code: str
) -> None:
    with pytest.raises(InvalidRegistrationError) as raised:
        build()
    assert raised.value.code == code

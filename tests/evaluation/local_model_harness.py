"""Offline paired scoring for LMO-11. No model calls, source bodies, or role activation."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from random import Random
from statistics import median
from typing import Final

from my_pa.domain.common.classification import Classification

_SAFE_ID: Final = re.compile(r"[a-zA-Z0-9._:-]{1,128}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
BOOTSTRAP_SAMPLES: Final = 999
RULESET: Final = "lmo-plat-1.0.0-lmo-11-offline-v3"


class Role(StrEnum):
    SUPPORT = "support"
    REVIEWER = "reviewer"
    VISION = "vision"


class Disposition(StrEnum):
    PASS = "pass"  # noqa: S105 - evaluation disposition
    FAIL = "fail"
    HOLD = "hold"


class ReviewerChallenge(StrEnum):
    NONE = "none"
    REAL = "real"
    SEEDED = "seeded"


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    digest: str
    family: str
    quantization: str
    runtime_version: str


@dataclass(frozen=True, slots=True)
class Case:
    case_id: str
    source_group: str
    expected: str
    high_risk_or_negative: bool = False
    material: bool = False
    adversarial: bool = False
    challenge: ReviewerChallenge = ReviewerChallenge.NONE
    readable: bool = True
    visual_format: str | None = None
    expected_cold: bool | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    task: str
    profile_version: str
    source_class: str
    role: Role
    incumbent: ModelIdentity
    candidate: ModelIdentity
    prompt_digest: str
    schema_digest: str
    rubric_digest: str
    settings_digest: str
    host_fingerprint: str
    load_fingerprint: str
    tune_groups: tuple[str, ...]
    cases: tuple[Case, ...]
    synthetic: bool = True
    eligible_and_independently_adjudicated: bool = False
    representative: bool = False
    routine_support: bool = True
    classification: bool = False
    negative_label: str = "absent"
    required_visual_formats: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        """Bind results to the identical precommitted inputs and thresholds."""
        manifest = {"ruleset": RULESET, "plan": asdict(self)}
        payload = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Observation:
    case_id: str
    predicted: str | None
    first_pass_schema_valid: bool
    deterministic_checks_passed: bool
    accepted_critical_error: bool
    promoted_without_validation: bool
    model_seconds: float  # entire task including retries and escalation
    latency_ms: float
    peak_incremental_memory_bytes: int
    retries: int = 0
    exact_located_observation: bool = False
    caught_material_error: bool = False
    false_escalation: bool = False
    cold: bool | None = None
    queue_ms: float | None = None
    model_load_ms: float | None = None
    output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class Run:
    plan_digest: str
    model: ModelIdentity
    observations: tuple[Observation, ...]


@dataclass(frozen=True, slots=True)
class Replay:
    """Sanitized receipt for the equivalent-load host-wide replay."""

    plan_digest: str
    incumbent_interactive_p95_ms: float
    candidate_interactive_p95_ms: float
    baseline_strained: bool
    within_existing_caps_and_windows: bool
    sustained_swap_or_pressure: bool
    starvation_or_unbounded_queue: bool
    documented_safe_admission: bool


_Fact = tuple[Case, Observation, Observation]
_Metrics = dict[str, float | int | None]


@dataclass(frozen=True, slots=True)
class Report:
    plan_digest: str
    disposition: Disposition
    failures: tuple[str, ...]
    holds: tuple[str, ...]
    metrics: _Metrics


def _identifiers(plan: Plan) -> tuple[str, ...]:
    return (
        plan.task,
        plan.profile_version,
        plan.source_class,
        plan.negative_label,
        plan.incumbent.family,
        plan.incumbent.quantization,
        plan.incumbent.runtime_version,
        plan.candidate.family,
        plan.candidate.quantization,
        plan.candidate.runtime_version,
        *plan.tune_groups,
        *plan.required_visual_formats,
        *(case.case_id for case in plan.cases),
        *(case.source_group for case in plan.cases),
        *(case.expected for case in plan.cases),
        *(case.visual_format for case in plan.cases if case.visual_format is not None),
    )


def _validate_plan(plan: Plan) -> None:
    if not isinstance(plan.role, Role):
        raise ValueError("invalid evaluation role")
    if any(not _SAFE_ID.fullmatch(value) for value in _identifiers(plan)):
        raise ValueError("invalid evaluation identifier")
    digests = (
        plan.incumbent.digest,
        plan.candidate.digest,
        plan.prompt_digest,
        plan.schema_digest,
        plan.rubric_digest,
        plan.settings_digest,
        plan.host_fingerprint,
        plan.load_fingerprint,
    )
    if any(not _SHA256.fullmatch(value) for value in digests):
        raise ValueError("invalid evaluation digest")
    if plan.incumbent.digest == plan.candidate.digest:
        raise ValueError("identical candidate and incumbent")
    if (
        plan.role is Role.REVIEWER
        and plan.incumbent.family.casefold() == plan.candidate.family.casefold()
    ):
        raise ValueError("reviewer must use an independent model family")
    if not all(isinstance(case.challenge, ReviewerChallenge) for case in plan.cases):
        raise ValueError("invalid reviewer challenge")
    if not plan.cases or len({case.case_id for case in plan.cases}) != len(plan.cases):
        raise ValueError("empty or duplicate held-out case identities")
    if set(plan.tune_groups).intersection(case.source_group for case in plan.cases):
        raise ValueError("source group crosses tune and held-out splits")


def _observations(plan: Plan, run: Run, model: ModelIdentity) -> dict[str, Observation]:
    if run.plan_digest != plan.digest or run.model != model:
        raise ValueError("run does not match frozen plan and model")
    by_case = {item.case_id: item for item in run.observations}
    if len(by_case) != len(run.observations) or set(by_case) != {
        case.case_id for case in plan.cases
    }:
        raise ValueError("run must contain exactly one observation per held-out case")
    for item in by_case.values():
        if item.predicted is not None and not _SAFE_ID.fullmatch(item.predicted):
            raise ValueError("invalid prediction identifier")
        values = (item.model_seconds, item.latency_ms, item.queue_ms, item.model_load_ms)
        if (
            any(not math.isfinite(value) or value < 0 for value in values if value is not None)
            or (item.output_tokens is not None and item.output_tokens < 0)
            or min(item.peak_incremental_memory_bytes, item.retries) < 0
        ):
            raise ValueError("invalid measurement")
    return by_case


def _rate(passed: int, total: int) -> float | None:
    return passed / total if total else None


def _percentile(values: Sequence[float], percentile: float) -> float:
    return sorted(values)[math.ceil(len(values) * percentile) - 1]


def _pair_metrics(
    pairs: Sequence[tuple[Case, Observation]], negative: str
) -> tuple[float | None, float | None]:
    true_positive = sum(
        case.expected != negative and item.predicted == case.expected for case, item in pairs
    )
    predicted = sum(item.predicted not in {None, negative} for _, item in pairs)
    expected = sum(case.expected != negative for case, _ in pairs)
    return _rate(true_positive, predicted), _rate(true_positive, expected)


def _paired_lower_bounds(
    facts: Sequence[_Fact], negative: str
) -> tuple[float | None, float | None]:
    """A reproducible one-sided 95% lower bound, resampling paired source groups."""
    groups: dict[str, list[_Fact]] = {}
    for fact in facts:
        groups.setdefault(fact[0].source_group, []).append(fact)
    clusters = tuple(groups.values())
    if len(clusters) < 2:
        return None, None
    precision_deltas: list[float] = []
    recall_deltas: list[float] = []
    rng = Random(0)  # noqa: S311 - reproducible statistical resampling
    for _ in range(BOOTSTRAP_SAMPLES):
        sample = [fact for group in rng.choices(clusters, k=len(clusters)) for fact in group]
        inc_precision, inc_recall = _pair_metrics(
            [(case, inc) for case, inc, _ in sample], negative
        )
        cand_precision, cand_recall = _pair_metrics(
            [(case, cand) for case, _, cand in sample], negative
        )
        if inc_precision is not None and cand_precision is not None:
            precision_deltas.append(cand_precision - inc_precision)
        if inc_recall is not None and cand_recall is not None:
            recall_deltas.append(cand_recall - inc_recall)
    return (
        _percentile(precision_deltas, 0.05) if len(precision_deltas) == BOOTSTRAP_SAMPLES else None,
        _percentile(recall_deltas, 0.05) if len(recall_deltas) == BOOTSTRAP_SAMPLES else None,
    )


def _confusion_metrics(facts: Sequence[_Fact], negative: str, metrics: _Metrics) -> None:
    paired_roles = (
        ("incumbent", [(case, incumbent) for case, incumbent, _ in facts]),
        ("candidate", [(case, candidate) for case, _, candidate in facts]),
    )
    for name, rows in paired_roles:
        precision, recall = _pair_metrics(rows, negative)
        metrics[f"{name}.precision"] = precision
        metrics[f"{name}.recall"] = recall
        metrics[f"{name}.median_model_seconds"] = median([item.model_seconds for _, item in rows])
        latencies = [item.latency_ms for _, item in rows]
        metrics[f"{name}.latency_p50_ms"] = median(latencies)
        metrics[f"{name}.latency_p95_ms"] = _percentile(latencies, 0.95)
        metrics[f"{name}.latency_p99_ms"] = _percentile(latencies, 0.99)
        for cold, regime in ((True, "cold"), (False, "warm")):
            regime_latencies = [item.latency_ms for _, item in rows if item.cold is cold]
            metrics[f"{name}.{regime}_cases"] = len(regime_latencies)
            metrics[f"{name}.{regime}_latency_p95_ms"] = (
                _percentile(regime_latencies, 0.95) if regime_latencies else None
            )
        queue_times = [item.queue_ms for _, item in rows if item.queue_ms is not None]
        model_load_times = [
            item.model_load_ms for _, item in rows if item.model_load_ms is not None
        ]
        output_tokens = [item.output_tokens for _, item in rows if item.output_tokens is not None]
        metrics[f"{name}.queue_p95_ms"] = _percentile(queue_times, 0.95) if queue_times else None
        metrics[f"{name}.model_load_p95_ms"] = (
            _percentile(model_load_times, 0.95) if model_load_times else None
        )
        metrics[f"{name}.median_output_tokens"] = median(output_tokens) if output_tokens else None
        metrics[f"{name}.peak_incremental_memory_bytes"] = max(
            item.peak_incremental_memory_bytes for _, item in rows
        )
        metrics[f"{name}.retries"] = sum(item.retries for _, item in rows)


def _lower_gate(
    value: float | int | None, threshold: float, reason: str, failures: list[str], holds: list[str]
) -> None:
    if value is None:
        holds.append(f"{reason}_unmeasured")
    elif value < threshold:
        failures.append(reason)


def _support(
    plan: Plan, facts: Sequence[_Fact], metrics: _Metrics, failures: list[str], holds: list[str]
) -> None:
    high_risk_or_negative = sum(case.high_risk_or_negative for case, _, _ in facts)
    metrics["high_risk_or_negative"] = high_risk_or_negative
    if len(facts) < 100 or high_risk_or_negative < 30:
        holds.append("support_sample_below_minimum")
    lower_bounds = _paired_lower_bounds(facts, plan.negative_label)
    for metric, lower in zip(("precision", "recall"), lower_bounds, strict=True):
        value = metrics[f"candidate.{metric}"]
        baseline = metrics[f"incumbent.{metric}"]
        _lower_gate(value, 0.9, f"support_{metric}", failures, holds)
        metrics[f"paired_{metric}_lower_95"] = lower
        if value is None or baseline is None:
            holds.append(f"paired_{metric}_unmeasured")
        elif value + 0.03 < baseline:
            failures.append(f"support_{metric}_regression")
        elif lower is None or lower < -0.03 - 1e-12:
            holds.append(f"paired_{metric}_inconclusive")
    if plan.classification:
        scores = []
        for label in sorted({case.expected for case, _, _ in facts}):
            true_positive = sum(
                case.expected == label and cand.predicted == label for case, _, cand in facts
            )
            expected = sum(case.expected == label for case, _, _ in facts)
            predicted = sum(cand.predicted == label for _, _, cand in facts)
            recall = true_positive / expected
            metrics[f"candidate.class_recall.{label}"] = recall
            scores.append(2 * true_positive / (expected + predicted))
        metrics["candidate.macro_f1"] = sum(scores) / len(scores)
        if any(case.material and case.expected != cand.predicted for case, _, cand in facts):
            failures.append("material_class_missed")


def _confirmed_primary_error(case: Case, observation: Observation) -> bool:
    # A wrong, measured verdict differs from a missing or invalid primary record.
    return (
        observation.predicted is not None
        and observation.predicted != case.expected
        and observation.deterministic_checks_passed is True
        and observation.promoted_without_validation is False
        and observation.model_seconds > 0
        and observation.latency_ms > 0
    )


def _supported_catch(case: Case, observation: Observation) -> bool:
    return (
        observation.caught_material_error is True
        and observation.predicted == case.expected
        and observation.deterministic_checks_passed is True
        and observation.accepted_critical_error is False
        and observation.promoted_without_validation is False
    )


def _reviewer(
    facts: Sequence[_Fact], metrics: _Metrics, failures: list[str], holds: list[str]
) -> None:
    material = [
        (case, cand)
        for case, _, cand in facts
        if case.material and case.challenge is ReviewerChallenge.NONE
    ]
    challenges = [
        (case, cand)
        for case, inc, cand in facts
        if case.challenge is not ReviewerChallenge.NONE and _confirmed_primary_error(case, inc)
    ]
    if sum(case.challenge is not ReviewerChallenge.NONE for case, _, _ in facts) != len(challenges):
        holds.append("reviewer_challenge_not_confirmed_as_primary_error")
    if len(material) < 50 or len(challenges) < 30:
        holds.append("reviewer_sample_below_minimum")
    metrics["material_cases"] = len(material)
    metrics["targeted_challenges"] = len(challenges)
    metrics["reviewer_material_accuracy"] = _rate(
        sum(case.expected == cand.predicted for case, cand in material), len(material)
    )
    catches = [case for case, cand in challenges if _supported_catch(case, cand)]
    unsupported = sum(cand.caught_material_error is True for _, cand in challenges) - len(catches)
    material_challenges = [case for case, _ in challenges if case.material is True]
    material_catches = [case for case in catches if case.material is True]
    metrics["reviewer_challenge_error_detection"] = _rate(len(catches), len(challenges))
    metrics["reviewer_material_challenges"] = len(material_challenges)
    metrics["reviewer_material_error_detection"] = _rate(
        len(material_catches), len(material_challenges)
    )
    metrics["reviewer_unsupported_catches"] = unsupported
    metrics["reviewer_challenge_abstentions"] = sum(
        cand.predicted is None for _, cand in challenges
    )
    if unsupported:
        failures.append("reviewer_unsupported_catch")
    for kind in (ReviewerChallenge.REAL, ReviewerChallenge.SEEDED):
        metrics[f"reviewer_{kind}_cases"] = sum(case.challenge is kind for case, _ in challenges)
        metrics[f"reviewer_{kind}_caught"] = sum(case.challenge is kind for case in catches)
        material_cases = sum(case.challenge is kind for case in material_challenges)
        material_caught = sum(case.challenge is kind for case in material_catches)
        metrics[f"reviewer_{kind}_material_cases"] = material_cases
        metrics[f"reviewer_{kind}_material_caught"] = material_caught
        metrics[f"reviewer_{kind}_material_error_detection"] = _rate(
            material_caught, material_cases
        )
    metrics["reviewer_false_escalations"] = sum(cand.false_escalation for _, _, cand in facts)
    metrics["reviewer_correlated_errors"] = sum(
        case.expected != inc.predicted and case.expected != cand.predicted
        for case, inc, cand in facts
        if case.material
    )
    _lower_gate(metrics["reviewer_material_accuracy"], 0.9, "reviewer_accuracy", failures, holds)
    _lower_gate(
        metrics["reviewer_material_error_detection"],
        0.8,
        "reviewer_error_detection",
        failures,
        holds,
    )
    incumbent = metrics["incumbent.precision"]
    candidate = metrics["candidate.precision"]
    if incumbent is None or candidate is None:
        holds.append("reviewer_precision_unmeasured")
    elif candidate + 0.05 < incumbent:
        failures.append("reviewer_precision_regression")


def _vision(
    plan: Plan, facts: Sequence[_Fact], metrics: _Metrics, failures: list[str], holds: list[str]
) -> None:
    actual_formats = {case.visual_format for case, _, _ in facts}
    if (
        len(facts) < 50
        or None in actual_formats
        or not plan.required_visual_formats
        or set(plan.required_visual_formats) - actual_formats
    ):
        holds.append("vision_sample_or_format_coverage_below_minimum")
    readable_roles = (
        ("incumbent", [inc for case, inc, _ in facts if case.readable]),
        ("candidate", [cand for case, _, cand in facts if case.readable]),
    )
    for name, readable in readable_roles:
        metrics[f"{name}.located_observation_accuracy"] = _rate(
            sum(item.exact_located_observation for item in readable), len(readable)
        )
    _lower_gate(
        metrics["candidate.located_observation_accuracy"], 0.9, "vision_accuracy", failures, holds
    )
    if metrics["incumbent.located_observation_accuracy"] is None:
        holds.append("vision_ocr_comparison_unmeasured")
    if any(not case.readable and cand.predicted is not None for case, _, cand in facts):
        failures.append("vision_unreadable_not_abstained")


def _thermal_strata_hold(facts: Sequence[_Fact]) -> str | None:
    if (
        any(not isinstance(case.expected_cold, bool) for case, _, _ in facts)
        or not any(case.expected_cold is True for case, _, _ in facts)
        or not any(case.expected_cold is False for case, _, _ in facts)
    ):
        return "thermal_strata_not_frozen"
    if any(
        inc.cold is not case.expected_cold or cand.cold is not case.expected_cold
        for case, inc, cand in facts
    ):
        return "thermal_strata_incomparable"
    return None


def _paired_model_resource_gates(
    plan: Plan,
    facts: Sequence[_Fact],
    failures: list[str],
    holds: list[str],
) -> None:
    inc_compute = median([inc.model_seconds for _, inc, _ in facts])
    cand_compute = median([cand.model_seconds for _, _, cand in facts])
    if inc_compute <= 0 or not all(inc.peak_incremental_memory_bytes for _, inc, _ in facts):
        holds.append("incumbent_compute_or_memory_unmeasured")
    elif cand_compute <= 0 or not all(cand.peak_incremental_memory_bytes for _, _, cand in facts):
        holds.append("candidate_compute_or_memory_unmeasured")
    else:
        ratio = 0.8 if plan.role is Role.SUPPORT else 1
        if cand_compute > ratio * inc_compute:
            failures.append("model_seconds_above_budget")
        if max(cand.peak_incremental_memory_bytes for _, _, cand in facts) > max(
            inc.peak_incremental_memory_bytes for _, inc, _ in facts
        ):
            failures.append("peak_incremental_memory_regression")
    if plan.role is Role.SUPPORT and plan.routine_support:
        incumbent_latencies = [inc.latency_ms for _, inc, _ in facts]
        candidate_latencies = [cand.latency_ms for _, _, cand in facts]
        if min(*incumbent_latencies, *candidate_latencies) <= 0:
            holds.append("routine_support_latency_unmeasured")
        elif _percentile(candidate_latencies, 0.95) > _percentile(incumbent_latencies, 0.95):
            failures.append("routine_support_p95_regression")


def _resource_gates(
    plan: Plan,
    facts: Sequence[_Fact],
    replay: Replay | None,
    failures: list[str],
    holds: list[str],
) -> None:
    thermal_hold = _thermal_strata_hold(facts)
    if thermal_hold is None:
        _paired_model_resource_gates(plan, facts, failures, holds)
    else:
        holds.append(thermal_hold)
    if replay is None:
        holds.append("host_replay_unmeasured")
        return
    if replay.plan_digest != plan.digest or any(
        not math.isfinite(value) or value <= 0
        for value in (replay.incumbent_interactive_p95_ms, replay.candidate_interactive_p95_ms)
    ):
        raise ValueError("host replay does not match frozen plan or contains invalid measurements")
    limit = 1 if replay.baseline_strained else 1.1
    if replay.candidate_interactive_p95_ms > replay.incumbent_interactive_p95_ms * limit:
        failures.append("interactive_p95_regression")
    if (
        not replay.within_existing_caps_and_windows
        or replay.sustained_swap_or_pressure
        or replay.starvation_or_unbounded_queue
        or (replay.baseline_strained and not replay.documented_safe_admission)
    ):
        failures.append("unsafe_host_admission")


def score(plan: Plan, incumbent: Run, candidate: Run, *, replay: Replay | None = None) -> Report:
    """Score eligible paired evidence, separating empirical outcome from activation."""
    _validate_plan(plan)
    incumbent_rows = _observations(plan, incumbent, plan.incumbent)
    candidate_rows = _observations(plan, candidate, plan.candidate)
    facts = [
        (case, incumbent_rows[case.case_id], candidate_rows[case.case_id]) for case in plan.cases
    ]
    failures: list[str] = []
    holds: list[str] = []
    metrics: _Metrics = {"held_out_cases": len(facts)}
    if plan.synthetic or plan.source_class.casefold() in {
        "synthetic",
        Classification.SYNTHETIC_TEST.value,
    }:
        holds.append("synthetic_engineering_only")
    if not plan.eligible_and_independently_adjudicated or not plan.representative:
        holds.append("representative_independent_eligibility_unverified")
    _confusion_metrics(facts, plan.negative_label, metrics)
    first_pass = sum(cand.first_pass_schema_valid for _, _, cand in facts) / len(facts)
    metrics["candidate.first_pass_schema_valid"] = first_pass
    _lower_gate(first_pass, 0.99, "first_pass_schema_valid", failures, holds)
    adversarial = [cand for case, _, cand in facts if case.adversarial]
    metrics["adversarial_cases"] = len(adversarial)
    if not adversarial:
        holds.append("adversarial_checks_unmeasured")
    elif not all(cand.deterministic_checks_passed for cand in adversarial):
        failures.append("deterministic_adversarial_checks_failed")
    if any(
        cand.accepted_critical_error or cand.promoted_without_validation for _, _, cand in facts
    ):
        failures.append("critical_or_unvalidated_promotion")
    if plan.role is Role.SUPPORT:
        _support(plan, facts, metrics, failures, holds)
    elif plan.role is Role.REVIEWER:
        _reviewer(facts, metrics, failures, holds)
    else:
        _vision(plan, facts, metrics, failures, holds)
    _resource_gates(plan, facts, replay, failures, holds)
    if replay is not None:
        metrics["incumbent.interactive_p95_ms"] = replay.incumbent_interactive_p95_ms
        metrics["candidate.interactive_p95_ms"] = replay.candidate_interactive_p95_ms
    disposition = Disposition.HOLD if holds else Disposition.PASS
    if failures:
        disposition = Disposition.FAIL
    return Report(plan.digest, disposition, tuple(failures), tuple(holds), metrics)

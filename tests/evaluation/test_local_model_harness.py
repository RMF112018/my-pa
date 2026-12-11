"""Synthetic boundary cases for the LMO-11 offline scorer."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from my_pa.domain.common.classification import Classification
from tests.evaluation.local_model_harness import (
    Case,
    Disposition,
    ModelIdentity,
    Observation,
    Plan,
    Replay,
    ReviewerChallenge,
    Role,
    Run,
    score,
)

pytestmark = pytest.mark.evaluation


def _plan(role: Role = Role.SUPPORT, count: int = 100) -> Plan:
    return Plan(
        task="classification",
        profile_version="1",
        source_class="synthetic",
        role=role,
        incumbent=ModelIdentity("a" * 64, "incumbent", "q4", "runtime"),
        candidate=ModelIdentity("b" * 64, "candidate", "q4", "runtime"),
        prompt_digest="1" * 64,
        schema_digest="2" * 64,
        rubric_digest="3" * 64,
        settings_digest="4" * 64,
        host_fingerprint="5" * 64,
        load_fingerprint="6" * 64,
        tune_groups=("tune",),
        cases=tuple(
            Case(
                case_id=f"case-{n}",
                source_group=f"source-{n}",
                expected="present" if n % 2 == 0 else "absent",
                high_risk_or_negative=n % 2 != 0,
                adversarial=n % 7 == 0,
                expected_cold=n % 3 == 0,
            )
            for n in range(count)
        ),
    )


def _runs(plan: Plan) -> tuple[Run, Run, Replay]:
    incumbent_rows = tuple(
        Observation(
            case_id=case.case_id,
            predicted=case.expected if case.challenge is ReviewerChallenge.NONE else "incorrect",
            first_pass_schema_valid=True,
            deterministic_checks_passed=True,
            accepted_critical_error=False,
            promoted_without_validation=False,
            model_seconds=10,
            latency_ms=50,
            peak_incremental_memory_bytes=20,
            exact_located_observation=case.readable,
            cold=case.expected_cold,
        )
        for case in plan.cases
    )
    candidate_rows = tuple(
        replace(
            row,
            predicted=case.expected if case.readable else None,
            model_seconds=8,
            latency_ms=45,
            peak_incremental_memory_bytes=19,
            caught_material_error=case.challenge is not ReviewerChallenge.NONE,
        )
        for case, row in zip(plan.cases, incumbent_rows, strict=True)
    )
    return (
        Run(plan.digest, plan.incumbent, incumbent_rows),
        Run(plan.digest, plan.candidate, candidate_rows),
        Replay(plan.digest, 100, 110, False, True, False, False, True),
    )


def _replace_row(run: Run, index: int, change: Callable[[Observation], Observation]) -> Run:
    rows = list(run.observations)
    rows[index] = change(rows[index])
    return replace(run, observations=tuple(rows))


def test_synthetic_support_meets_thresholds_but_cannot_qualify() -> None:
    plan = _plan()
    incumbent, candidate, replay = _runs(plan)
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.disposition is Disposition.HOLD
    assert report.failures == ()
    assert report.holds == (
        "synthetic_engineering_only",
        "representative_independent_eligibility_unverified",
    )
    assert report.metrics["paired_recall_lower_95"] == 0
    assert report.metrics["candidate.median_model_seconds"] == 8


def test_support_reports_quality_safety_and_resource_failures() -> None:
    plan = _plan()
    incumbent, candidate, replay = _runs(plan)
    for index in range(0, 16, 2):
        candidate = _replace_row(
            candidate,
            index,
            lambda row: replace(row, predicted=None, first_pass_schema_valid=False),
        )
    candidate = _replace_row(
        candidate,
        0,
        lambda row: replace(
            row, promoted_without_validation=True, deterministic_checks_passed=False
        ),
    )
    candidate = replace(
        candidate,
        observations=tuple(replace(row, model_seconds=8.01) for row in candidate.observations),
    )
    report = score(
        plan,
        incumbent,
        candidate,
        replay=replace(replay, candidate_interactive_p95_ms=100.01, baseline_strained=True),
    )
    assert report.disposition is Disposition.FAIL
    assert {
        "critical_or_unvalidated_promotion",
        "deterministic_adversarial_checks_failed",
        "first_pass_schema_valid",
        "support_recall_regression",
        "model_seconds_above_budget",
        "interactive_p95_regression",
    } <= set(report.failures)


def test_support_with_few_cases_or_no_host_replay_stays_on_hold() -> None:
    plan = _plan(count=12)
    incumbent, candidate, _ = _runs(plan)
    report = score(plan, incumbent, candidate)
    assert report.disposition is Disposition.HOLD
    assert {"support_sample_below_minimum", "host_replay_unmeasured"} <= set(report.holds)


def test_split_groups_and_run_identity_are_checked() -> None:
    plan = _plan()
    incumbent, candidate, replay = _runs(plan)
    with pytest.raises(ValueError, match="source group crosses"):
        score(replace(plan, tune_groups=("source-5",)), incumbent, candidate)
    with pytest.raises(ValueError, match="frozen plan and model"):
        score(plan, incumbent, replace(candidate, model=plan.incumbent))
    with pytest.raises(ValueError, match="frozen plan and model"):
        score(replace(plan, schema_digest="0" * 64), incumbent, candidate)
    with pytest.raises(ValueError, match="exactly one observation"):
        score(plan, incumbent, replace(candidate, observations=candidate.observations[:-1]))
    with pytest.raises(ValueError, match="host replay does not match"):
        score(plan, incumbent, candidate, replay=replace(replay, plan_digest="8" * 64))


def test_independent_reviewer_counts_real_and_seeded_errors_separately() -> None:
    plan = _plan(Role.REVIEWER, count=80)
    plan = replace(
        plan,
        cases=tuple(
            replace(
                case,
                material=True,
                challenge=ReviewerChallenge.NONE
                if number < 50
                else (ReviewerChallenge.REAL if number < 65 else ReviewerChallenge.SEEDED),
            )
            for number, case in enumerate(plan.cases)
        ),
    )
    incumbent, candidate, replay = _runs(plan)
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.failures == ()
    assert report.metrics["reviewer_real_caught"] == 15
    assert report.metrics["reviewer_seeded_caught"] == 15
    for index in range(50, 57):
        candidate = _replace_row(
            candidate, index, lambda row: replace(row, caught_material_error=False)
        )
    assert "reviewer_error_detection" in score(plan, incumbent, candidate, replay=replay).failures
    with pytest.raises(ValueError, match="independent model family"):
        score(
            replace(plan, candidate=replace(plan.candidate, family=plan.incumbent.family)),
            incumbent,
            candidate,
        )


def test_vision_requires_coverage_abstention_and_no_critical_fabrication() -> None:
    plan = _plan(Role.VISION, count=50)
    plan = replace(
        plan,
        required_visual_formats=("scan", "drawing"),
        cases=tuple(
            replace(case, readable=n != 0, visual_format="scan" if n % 2 else "drawing")
            for n, case in enumerate(plan.cases)
        ),
    )
    incumbent, candidate, replay = _runs(plan)
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.failures == ()
    assert report.metrics["candidate.located_observation_accuracy"] == 1
    candidate = _replace_row(
        candidate, 0, lambda row: replace(row, predicted="present", accepted_critical_error=True)
    )
    assert {
        "critical_or_unvalidated_promotion",
        "vision_unreadable_not_abstained",
    } <= set(score(plan, incumbent, candidate, replay=replay).failures)
    plan = replace(plan, required_visual_formats=("handwriting", "scan", "drawing"))
    assert "vision_sample_or_format_coverage_below_minimum" in score(plan, *_runs(plan)[:2]).holds


@pytest.mark.parametrize("source_class", ["SYNTHETIC", Classification.SYNTHETIC_TEST])
def test_synthetic_source_class_cannot_be_relabelled_by_flags(source_class: str) -> None:
    plan = replace(
        _plan(),
        source_class=source_class,
        synthetic=False,
        eligible_and_independently_adjudicated=True,
        representative=True,
    )
    incumbent, candidate, replay = _runs(plan)
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.disposition is Disposition.HOLD
    assert report.holds == ("synthetic_engineering_only",)


def test_positive_mock_receipt_can_pass_and_zero_latency_blocks_it() -> None:
    # This engineering fixture exercises the disposition logic with asserted provenance.
    plan = replace(
        _plan(),
        source_class="mock-adjudicated",
        synthetic=False,
        eligible_and_independently_adjudicated=True,
        representative=True,
    )
    incumbent, candidate, replay = _runs(plan)
    assert score(plan, incumbent, candidate, replay=replay).disposition is Disposition.PASS
    report = score(
        plan,
        incumbent,
        _replace_row(candidate, 0, lambda row: replace(row, latency_ms=0)),
        replay=replay,
    )
    assert report.disposition is Disposition.HOLD
    assert report.holds == ("routine_support_latency_unmeasured",)


def test_reviewer_model_family_case_cannot_bypass_independence() -> None:
    plan = _plan(Role.REVIEWER)
    incumbent, candidate, _ = _runs(plan)
    with pytest.raises(ValueError, match="independent model family"):
        score(
            replace(plan, candidate=replace(plan.candidate, family=plan.incumbent.family.upper())),
            incumbent,
            candidate,
        )


def test_cold_incumbent_and_warm_candidate_cannot_qualify() -> None:
    plan = replace(
        _plan(),
        source_class="mock-adjudicated",
        synthetic=False,
        eligible_and_independently_adjudicated=True,
        representative=True,
    )
    incumbent, candidate, replay = _runs(plan)
    incumbent = replace(
        incumbent, observations=tuple(replace(row, cold=True) for row in incumbent.observations)
    )
    candidate = replace(
        candidate,
        observations=tuple(
            replace(row, cold=False, model_seconds=99, latency_ms=99)
            for row in candidate.observations
        ),
    )
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.disposition is Disposition.HOLD
    assert "thermal_strata_incomparable" in report.holds
    assert report.failures == ()


@pytest.mark.parametrize("issue", ["unfrozen", "only_cold", "missing", "out_of_stratum"])
def test_incomplete_thermal_pairing_stays_on_hold(issue: str) -> None:
    plan = replace(
        _plan(),
        source_class="mock-adjudicated",
        synthetic=False,
        eligible_and_independently_adjudicated=True,
        representative=True,
    )
    if issue in {"unfrozen", "only_cold"}:
        expected_cold = None if issue == "unfrozen" else True
        plan = replace(
            plan, cases=tuple(replace(case, expected_cold=expected_cold) for case in plan.cases)
        )
    incumbent, candidate, replay = _runs(plan)
    if issue == "missing":
        candidate = _replace_row(candidate, 0, lambda row: replace(row, cold=None))
    if issue == "out_of_stratum":
        incumbent = _replace_row(incumbent, 0, lambda row: replace(row, cold=False))
        candidate = _replace_row(candidate, 0, lambda row: replace(row, cold=False))
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.disposition is Disposition.HOLD
    assert report.holds == (
        "thermal_strata_not_frozen"
        if issue in {"unfrozen", "only_cold"}
        else "thermal_strata_incomparable",
    )


@pytest.mark.parametrize(
    ("prediction", "validated"), [(None, True), ("incorrect", True), (None, False)]
)
def test_reviewer_unsupported_catch_cannot_qualify(prediction: str | None, validated: bool) -> None:
    plan = replace(
        _plan(Role.REVIEWER, count=80),
        source_class="mock-adjudicated",
        synthetic=False,
        eligible_and_independently_adjudicated=True,
        representative=True,
    )
    plan = replace(
        plan,
        cases=tuple(
            replace(
                case,
                material=True,
                challenge=ReviewerChallenge.NONE if index < 50 else ReviewerChallenge.SEEDED,
            )
            for index, case in enumerate(plan.cases)
        ),
    )
    incumbent, candidate, replay = _runs(plan)
    candidate = replace(
        candidate,
        observations=tuple(
            replace(
                row,
                predicted=prediction if validated else row.predicted,
                deterministic_checks_passed=validated,
            )
            if index >= 50
            else row
            for index, row in enumerate(candidate.observations)
        ),
    )
    report = score(plan, incumbent, candidate, replay=replay)
    assert report.disposition is Disposition.FAIL
    assert "reviewer_unsupported_catch" in report.failures
    assert report.metrics["reviewer_material_error_detection"] == 0


def _mock_reviewer_challenges(material_challenges: int = 0) -> Plan:
    plan = _plan(Role.REVIEWER, count=80)
    return replace(
        plan,
        source_class="mock-adjudicated",
        synthetic=False,
        eligible_and_independently_adjudicated=True,
        representative=True,
        cases=tuple(
            replace(
                case,
                material=index < 50 + material_challenges,
                challenge=(
                    ReviewerChallenge.NONE
                    if index < 50
                    else ReviewerChallenge.REAL
                    if index % 2 == 0
                    else ReviewerChallenge.SEEDED
                ),
            )
            for index, case in enumerate(plan.cases)
        ),
    )


def test_nonmaterial_challenges_cannot_supply_material_detection_denominator() -> None:
    plan = _mock_reviewer_challenges()
    incumbent, candidate, replay = _runs(plan)
    report = score(plan, incumbent, candidate, replay=replay)

    assert report.disposition is Disposition.HOLD
    assert report.metrics["targeted_challenges"] == 30
    assert report.metrics["reviewer_challenge_error_detection"] == 1.0
    assert report.metrics["reviewer_material_challenges"] == 0
    assert report.metrics["reviewer_material_error_detection"] is None
    assert "reviewer_error_detection_unmeasured" in report.holds


def test_material_challenge_rate_excludes_nonmaterial_catches_and_errors() -> None:
    plan = _mock_reviewer_challenges(material_challenges=10)
    incumbent, candidate, replay = _runs(plan)
    missed = {50, 52, 53}
    candidate = replace(
        candidate,
        observations=tuple(
            replace(row, caught_material_error=False) if index in missed else row
            for index, row in enumerate(candidate.observations)
        ),
    )
    report = score(plan, incumbent, candidate, replay=replay)

    assert report.disposition is Disposition.FAIL
    assert report.metrics["targeted_challenges"] == 30
    assert report.metrics["reviewer_challenge_error_detection"] == 27 / 30
    assert report.metrics["reviewer_material_challenges"] == 10
    assert report.metrics["reviewer_material_error_detection"] == 7 / 10
    assert report.metrics["reviewer_real_material_error_detection"] == 3 / 5
    assert report.metrics["reviewer_seeded_material_error_detection"] == 4 / 5


@pytest.mark.parametrize("issue", ["absent", "unvalidated", "unmeasured"])
def test_unconfirmed_primary_observation_cannot_supply_material_challenge(issue: str) -> None:
    plan = _mock_reviewer_challenges(material_challenges=30)
    incumbent, candidate, replay = _runs(plan)
    if issue == "absent":
        incumbent = _replace_row(incumbent, 50, lambda row: replace(row, predicted=None))
    elif issue == "unvalidated":
        incumbent = _replace_row(
            incumbent, 50, lambda row: replace(row, deterministic_checks_passed=False)
        )
    else:
        incumbent = _replace_row(incumbent, 50, lambda row: replace(row, model_seconds=0))
    report = score(plan, incumbent, candidate, replay=replay)

    assert report.disposition is Disposition.HOLD
    assert report.metrics["targeted_challenges"] == 29
    assert report.metrics["reviewer_material_challenges"] == 29
    assert "reviewer_challenge_not_confirmed_as_primary_error" in report.holds

"""SCI-WP04: scenario comparison and finish variance over in-memory `run_cpm` (SCI-T026, SCI-T027).

Network (calendar `std`, Monday-Friday 08:00-16:00, data date Mon 2027-01-04
08:00): A (2 days) feeds B (3 days) and C (3 days), both feed the finish
milestone END; D (1 day) also feeds END. Hand oracle: A runs Mon-Tue, B and C
Wed-Fri, so END is Fri 2027-01-08 16:00 on two tied critical paths A-B-END and
A-C-END; D ends Mon 16:00 with 4 days (1920 min) of float. Every value below
is computed by hand from that; all data is synthetic.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from my_pa.domain.schedule.scenario.model import (
    ActivityKind,
    LagCalendar,
    RelationshipType,
    ScenarioActivity,
    ScenarioCalendar,
    ScenarioContent,
    ScenarioRelationship,
    ScenarioSettings,
    parse_instant,
)
from my_pa.domain.sci.receipt import (
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    InputRef,
    RefusalReason,
)
from my_pa.domain.sci.scenarios import (
    AuthoredSchedule,
    NetworkCoverage,
    ScenarioAlternative,
    ScenarioComparisonRequest,
    ScenarioComparisonResult,
    VariancePurpose,
    compare_scenarios,
    finish_variance,
)

DAY: Final = 480
STD: Final = ScenarioCalendar("std", (((480, 960),),) * 5 + ((), ()))
SOURCE: Final = InputRef("synthetic_fixture", "network-1", "v1")


def t(text: str) -> int:
    return parse_instant(text)


def task(key: str, minutes: int) -> ScenarioActivity:
    return ScenarioActivity(key, f"Activity {key}", ActivityKind.TASK, minutes, minutes)


def network(
    durations: Mapping[str, int] | None = None, *, calendar: ScenarioCalendar = STD
) -> ScenarioContent:
    sizes = {"x:A": 2 * DAY, "x:B": 3 * DAY, "x:C": 3 * DAY, "x:D": DAY, **(durations or {})}
    return ScenarioContent(
        data_date=t("2027-01-04T08:00"),
        settings=ScenarioSettings(
            default_calendar=calendar.key, lag_calendar=LagCalendar.PREDECESSOR
        ),
        calendars=(calendar,),
        activities=(
            *(task(key, minutes) for key, minutes in sizes.items()),
            ScenarioActivity("x:END", "Finish", ActivityKind.MILESTONE, 0, 0),
        ),
        relationships=tuple(
            ScenarioRelationship(pred, succ, RelationshipType.FS)
            for pred, succ in (
                ("x:A", "x:B"),
                ("x:A", "x:C"),
                ("x:B", "x:END"),
                ("x:C", "x:END"),
                ("x:D", "x:END"),
            )
        ),
    )


def compare(
    *alternatives: ScenarioAlternative, **changes: object
) -> CalculationReceipt[ScenarioComparisonResult]:
    fields: dict[str, object] = {
        "no_action": network(),
        "authority": AuthorityClass.WORKING_SCHEDULE,
        "source": SOURCE,
        "coverage": NetworkCoverage.COMPLETE,
        "alternatives": alternatives,
        "near_critical_threshold_minutes": 2000,
    }
    fields.update(changes)
    return compare_scenarios(ScenarioComparisonRequest(**fields))


def alt(name: str, *ops: dict[str, object]) -> ScenarioAlternative:
    return ScenarioAlternative(name, tuple(ops), f"synthetic {name}")


TIED: Final = (("x:A", "x:B", "x:END"), ("x:A", "x:C", "x:END"))


def test_no_action_reports_both_tied_critical_paths_and_near_critical_float() -> None:
    """SCI-T026: two equal paths are two critical paths; D (1920 min float) is near-critical."""
    receipt = compare()
    assert receipt.status is CalculationStatus.EXACT
    no_action = receipt.result.no_action
    assert no_action.finish == t("2027-01-08T16:00")
    assert no_action.critical_paths == TIED
    assert no_action.critical_path_count == 2
    assert no_action.critical == ("x:A", "x:B", "x:C", "x:END")
    assert no_action.near_critical == ("x:D",)


def test_expediting_one_tied_path_moves_criticality_but_not_the_finish() -> None:
    """SCI-T027: B to 2 days leaves C critical; finish delta 0; B leaves (480 min float)."""
    receipt = compare(
        alt("expedite_b", {"op": "duration.set", "key": "x:B", "remaining_minutes": 960})
    )
    assert receipt.status is CalculationStatus.CONDITIONAL
    outcome = receipt.result.alternatives[0]
    assert outcome.status is CalculationStatus.CONDITIONAL
    assert outcome.finish == t("2027-01-08T16:00")
    assert outcome.finish_delta_working_minutes == 0
    assert outcome.critical_paths == (("x:A", "x:C", "x:END"),)
    assert outcome.critical_path_changed is True
    assert outcome.left_critical == ("x:B",)
    assert outcome.near_critical == ("x:B", "x:D")


def test_expediting_both_tied_paths_gains_one_day() -> None:
    """SCI-T027 known finish delta: B and C to 2 days -> END Thu 01-07 16:00,
    -480 working minutes and -1440 calendar minutes; both paths stay critical."""
    receipt = compare(
        alt(
            "expedite_b_and_c",
            {"op": "duration.set", "key": "x:B", "remaining_minutes": 960},
            {"op": "duration.set", "key": "x:C", "remaining_minutes": 960},
        )
    )
    outcome = receipt.result.alternatives[0]
    assert outcome.finish == t("2027-01-07T16:00")
    assert outcome.finish_delta_working_minutes == -480
    assert outcome.finish_delta_calendar_minutes == -1440
    assert outcome.critical_paths == TIED
    assert outcome.critical_path_changed is False


def test_a_lag_on_one_branch_delays_the_finish_across_a_weekend() -> None:
    """SCI-T027: A->C lag 1 day: C starts Thu 08:00, ends Mon 01-11 16:00; +480 working,
    +4320 calendar minutes; only A-C-END stays critical, B gains 480 min float."""
    receipt = compare(
        alt("lag_c", {"op": "relationship.edit", "pred": "x:A", "succ": "x:C", "lag_minutes": 480})
    )
    outcome = receipt.result.alternatives[0]
    assert outcome.finish == t("2027-01-11T16:00")
    assert outcome.finish_delta_working_minutes == 480
    assert outcome.finish_delta_calendar_minutes == 4320
    assert outcome.critical_paths == (("x:A", "x:C", "x:END"),)
    assert outcome.left_critical == ("x:B",)


def test_a_start_constraint_makes_a_third_path_critical() -> None:
    """SCI-T027: D start-no-earlier-than Fri 01-08 08:00 -> D ends Fri 16:00 with zero float."""
    receipt = compare(
        alt(
            "hold_d",
            {"op": "constraint.set", "key": "x:D", "type": "SNET", "at": "2027-01-08T08:00"},
        )
    )
    outcome = receipt.result.alternatives[0]
    assert outcome.finish_delta_working_minutes == 0
    assert outcome.critical_paths == (*TIED, ("x:D", "x:END"))
    assert outcome.entered_critical == ("x:D",)
    assert outcome.near_critical == ()


def test_refused_alternatives_carry_no_number_and_do_not_block_the_others() -> None:
    """SCI-T027: altered actuals, a moved data date, a grammar refusal and a cycle."""
    receipt = compare(
        alt(
            "touch_actuals",
            {"op": "progress.set", "key": "x:A", "actual_start": "2027-01-04T08:00"},
        ),
        alt("move_data_date", {"op": "data_date.set", "at": "2027-01-05T08:00"}),
        alt("unknown_key", {"op": "duration.set", "key": "x:Q", "remaining_minutes": 1}),
        alt(
            "close_a_loop", {"op": "relationship.add", "pred": "x:END", "succ": "x:A", "type": "FS"}
        ),
        alt("expedite_b", {"op": "duration.set", "key": "x:B", "remaining_minutes": 960}),
    )
    assert receipt.status is CalculationStatus.CONDITIONAL
    outcomes = {item.name: item for item in receipt.result.alternatives}
    expected = {
        "touch_actuals": (CalculationStatus.UNSUPPORTED, RefusalReason.ACTUALS_ALTERED),
        "move_data_date": (CalculationStatus.UNSUPPORTED, RefusalReason.COMPARISON_BASIS_ALTERED),
        "unknown_key": (CalculationStatus.UNSUPPORTED, RefusalReason.CHANGE_SET_REFUSED),
        "close_a_loop": (CalculationStatus.NOT_REPORTABLE, RefusalReason.CYCLE),
    }
    for name, (status, reason) in expected.items():
        outcome = outcomes[name]
        assert (outcome.status, outcome.refusal.reason) == (status, reason), name
        assert outcome.finish is None and outcome.finish_delta_working_minutes is None
        assert outcome.critical_paths == () and outcome.critical == ()
    assert outcomes["unknown_key"].refusal.detail == ("0:key_absent",)
    assert outcomes["expedite_b"].finish == t("2027-01-08T16:00")


def test_a_partial_network_makes_no_global_criticality_claim() -> None:
    """SCI-T026: an extract of a schedule is not reportable for criticality."""
    receipt = compare(coverage=NetworkCoverage.PARTIAL)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal.reason is RefusalReason.PARTIAL_GRAPH
    assert receipt.result is None


def test_an_unresolved_external_dependency_is_not_reportable() -> None:
    """SCI-T026: an external predecessor without a date blocks the whole comparison."""
    receipt = compare(unresolved_external_dependencies=("utility-energization",))
    assert receipt.refusal.reason is RefusalReason.EXTERNAL_DEPENDENCY_UNRESOLVED
    assert receipt.refusal.detail == ("utility-energization",)
    assert receipt.result is None


def test_a_dangling_no_action_network_is_not_reportable() -> None:
    """SCI-T026: a relationship to an activity the network does not hold."""
    base = network()
    dangling = ScenarioContent(
        data_date=base.data_date,
        settings=base.settings,
        calendars=base.calendars,
        activities=base.activities,
        relationships=(
            *base.relationships,
            ScenarioRelationship("x:Z", "x:END", RelationshipType.FS),
        ),
    )
    receipt = compare(no_action=dangling)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal.reason is RefusalReason.DANGLING_DEPENDENCY
    assert receipt.refusal.detail == ("x:Z->x:END",)


def test_missing_authority_is_unsupported() -> None:
    """SCI-T024/T026: no authority class, no comparison."""
    receipt = compare(authority=None)
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal.reason is RefusalReason.AUTHORITY_MISSING


def test_comparison_is_deterministic_and_names_each_change_set() -> None:
    """SCI-T024/T027: same request, same digest; the change set's digest is an input."""
    first = compare(
        alt("expedite_b", {"op": "duration.set", "key": "x:B", "remaining_minutes": 960})
    )
    second = compare(
        alt("expedite_b", {"op": "duration.set", "key": "x:B", "remaining_minutes": 960})
    )
    third = compare(
        alt("expedite_b", {"op": "duration.set", "key": "x:B", "remaining_minutes": 959})
    )
    assert first.digest == second.digest
    assert first.digest != third.digest
    families = {item.family for item in first.inputs}
    assert families == {"synthetic_fixture", "sci_change_set"}


# --- finish variance (SCI-T026) -----------------------------------------------------------------


def schedule(
    authority: AuthorityClass | None, durations: Mapping[str, int] | None = None
) -> AuthoredSchedule:
    return AuthoredSchedule(
        network(durations), authority, InputRef("synthetic_fixture", str(authority), "v1")
    )


def test_governing_variance_against_a_governing_baseline_is_exact() -> None:
    """SCI-T026: update with B at 4 days ends Mon 01-11 16:00: +480 working, +4320 calendar."""
    receipt = finish_variance(
        schedule(AuthorityClass.GOVERNING_BASELINE),
        schedule(AuthorityClass.WORKING_SCHEDULE, {"x:B": 4 * DAY}),
        VariancePurpose.GOVERNING_VARIANCE,
    )
    assert receipt.status is CalculationStatus.EXACT
    assert receipt.result is not None
    assert receipt.result.current_finish == t("2027-01-11T16:00")
    assert receipt.result.variance_working_minutes == 480
    assert receipt.result.variance_calendar_minutes == 4320


def test_governing_variance_must_not_be_computed_from_a_working_schedule() -> None:
    """SCI-T026 (R026): a working schedule as the reference yields no governing number."""
    receipt = finish_variance(
        schedule(AuthorityClass.WORKING_SCHEDULE),
        schedule(AuthorityClass.WORKING_SCHEDULE, {"x:B": 4 * DAY}),
        VariancePurpose.GOVERNING_VARIANCE,
    )
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.GOVERNING_BASELINE_REQUIRED
    assert receipt.result is None


def test_governing_variance_refuses_a_scenario_as_the_current_schedule() -> None:
    """SCI-T026/T027: a hypothetical scenario is not a governing update."""
    receipt = finish_variance(
        schedule(AuthorityClass.GOVERNING_BASELINE),
        schedule(AuthorityClass.SCENARIO, {"x:B": 4 * DAY}),
        VariancePurpose.GOVERNING_VARIANCE,
    )
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.SCENARIO_NOT_GOVERNING_INPUT


def test_working_comparison_is_conditional_and_says_it_is_not_governing() -> None:
    """SCI-T026: the same arithmetic between working schedules is only CONDITIONAL."""
    receipt = finish_variance(
        schedule(AuthorityClass.WORKING_SCHEDULE),
        schedule(AuthorityClass.WORKING_SCHEDULE, {"x:B": 4 * DAY}),
        VariancePurpose.WORKING_COMPARISON,
    )
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert receipt.assumptions == ("working comparison; not a governing variance",)
    assert receipt.result is not None and receipt.result.variance_working_minutes == 480


def test_variance_across_different_default_calendars_is_not_reportable() -> None:
    """SCI-T026: versions on different calendars are not comparable by subtraction."""
    six_day = ScenarioCalendar("std", (((480, 960),),) * 6 + ((),))
    reference = schedule(AuthorityClass.GOVERNING_BASELINE)
    current = AuthoredSchedule(network(calendar=six_day), AuthorityClass.WORKING_SCHEDULE, SOURCE)
    receipt = finish_variance(reference, current, VariancePurpose.GOVERNING_VARIANCE)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.INCOMPARABLE_INPUTS

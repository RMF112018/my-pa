"""SCI-WP04: calendar-aware forward and backward planning (SCI-T024, SCI-T025, SCI-T026).

Every oracle below is a literal instant or minute count computed by hand from
the calendar written next to it, never by calling the code under test.
Calendar `std` is Monday-Friday 08:00-16:00 (480 working minutes a day);
2027-01-04, 01-11, 01-18 and 01-25 are Mondays, and `hol` is `std` with
2027-01-18 a holiday. All data is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Final

import pytest

from my_pa.domain.schedule.scenario.model import (
    ActivityConstraint,
    ActivityProgress,
    CalendarException,
    ConstraintType,
    LagCalendar,
    RelationshipType,
    ScenarioCalendar,
    parse_instant,
)
from my_pa.domain.sci.planning import (
    BackplanLink,
    BackplanRequest,
    BackplanResult,
    BackplanStep,
    BackplanStepResult,
    CalendarOffsetRequest,
    CalendarOffsetResult,
    Direction,
    ExternalDependency,
    StepKind,
    backplan,
    offset_on_calendar,
)
from my_pa.domain.sci.receipt import (
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    Duration,
    DurationUnit,
    InputRef,
    RefusalReason,
)

WORKDAY: Final = ((480, 960),)
STD: Final = ScenarioCalendar("std", (WORKDAY,) * 5 + ((), ()))
HOL: Final = ScenarioCalendar(
    "hol", (WORKDAY,) * 5 + ((), ()), (CalendarException(date(2027, 1, 18), ()),)
)
WORKING: Final = AuthorityClass.WORKING_SCHEDULE


def t(text: str) -> int:
    return parse_instant(text)


def minutes(value: str) -> Duration:
    return Duration(Decimal(value), DurationUnit.WORKING_MINUTES)


def src(name: str) -> InputRef:
    return InputRef("synthetic_fixture", name, "v1")


def step(key: str, duration: str | None = None, **extra: object) -> BackplanStep:
    durations = () if duration is None else (minutes(duration),)
    fields: dict[str, object] = {"durations": durations, "source": src(key)}
    fields.update(extra)
    return BackplanStep(key, f"Step {key}", **fields)


def ms(key: str, **extra: object) -> BackplanStep:
    return BackplanStep(key, f"Step {key}", StepKind.MILESTONE, source=src(key), **extra)


def results(receipt: CalculationReceipt[BackplanResult]) -> dict[str, BackplanStepResult]:
    assert receipt.result is not None
    return {item.key: item for item in receipt.result.steps}


# --- forward / backward offsets (SCI-T025) ------------------------------------------------


def offset(
    origin: str, duration: Duration, direction: Direction, **extra: object
) -> CalculationReceipt[CalendarOffsetResult]:
    fields: dict[str, object] = {"calendar": STD, "authority": WORKING}
    fields.update(extra)
    return offset_on_calendar(CalendarOffsetRequest(t(origin), duration, direction, **fields))


def test_backward_offset_crosses_a_partial_day_into_the_previous_evening() -> None:
    """SCI-T025: 200 working minutes back from Fri 10:30 = 150 on Friday + 50 on Thursday."""
    receipt = offset("2027-01-08T10:30", minutes("200"), Direction.BACKWARD)
    assert receipt.status is CalculationStatus.EXACT
    result = receipt.result
    assert result.instant == t("2027-01-07T15:10")
    assert result.working_minutes == 200
    assert result.elapsed_minutes == 1160  # Thu 15:10 -> Fri 10:30 is 19h20m


def test_forward_offset_in_hours_is_the_exact_inverse() -> None:
    """SCI-T025: 3.5 working hours (210 min) forward from Thu 15:10 = 50 Thu + 160 Fri."""
    receipt = offset(
        "2027-01-07T15:10", Duration(Decimal("3.5"), DurationUnit.WORKING_HOURS), Direction.FORWARD
    )
    assert receipt.result.instant == t("2027-01-08T10:40")


def test_backward_offset_skips_a_holiday() -> None:
    """SCI-T025: 3 days (1440 min at a declared 480/day) back from Tue 01-19 12:00.

    Tue 240 + Mon 01-18 holiday 0 + Fri 480 + Thu 480 = 1200; 240 more on Wed -> Wed 12:00.
    On `std` (no holiday) the same request lands Thu 01-14 12:00.
    """
    three_days = Duration(Decimal("3"), DurationUnit.WORKING_DAYS)
    on_hol = offset(
        "2027-01-19T12:00",
        three_days,
        Direction.BACKWARD,
        calendar=HOL,
        minutes_per_working_day=480,
    )
    on_std = offset("2027-01-19T12:00", three_days, Direction.BACKWARD, minutes_per_working_day=480)
    assert on_hol.result.instant == t("2027-01-13T12:00")
    assert on_std.result.instant == t("2027-01-14T12:00")


def test_offset_refuses_days_without_a_declared_working_day_length() -> None:
    """SCI-T024: a day is not silently 8 hours."""
    receipt = offset(
        "2027-01-19T12:00", Duration(Decimal("3"), DurationUnit.WORKING_DAYS), Direction.BACKWARD
    )
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal.reason is RefusalReason.DURATION_UNIT_UNCONVERTIBLE
    assert receipt.result is None


def test_offset_refuses_a_fractional_minute() -> None:
    """SCI-T024: 0.01 h is 0.6 min; never rounded."""
    receipt = offset(
        "2027-01-08T10:30", Duration(Decimal("0.01"), DurationUnit.WORKING_HOURS), Direction.FORWARD
    )
    assert receipt.refusal.reason is RefusalReason.DURATION_UNIT_UNCONVERTIBLE


def test_offset_without_a_calendar_or_authority_is_unsupported() -> None:
    """SCI-T024/T025: a missing calendar or authority produces no number."""
    no_calendar = offset("2027-01-08T10:30", minutes("60"), Direction.FORWARD, calendar=None)
    no_authority = offset("2027-01-08T10:30", minutes("60"), Direction.FORWARD, authority=None)
    assert no_calendar.refusal.reason is RefusalReason.CALENDAR_MISSING
    assert no_authority.refusal.reason is RefusalReason.AUTHORITY_MISSING
    assert no_calendar.result is None and no_authority.result is None


def test_offset_past_the_axis_is_not_reportable() -> None:
    """SCI-T025: a result beyond 2100-01-01 is a refusal, not a clipped date."""
    receipt = offset("2099-12-31T08:00", minutes("2000"), Direction.FORWARD)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal.reason is RefusalReason.HORIZON_EXCEEDED


# --- backward planning (SCI-T025, SCI-T026) -------------------------------------------------


def chain_request(**changes: object) -> BackplanRequest:
    """APPROVE (600 min) -FS-> FAB (3360 min) -FS lag 480-> READY (milestone), on `hol`."""
    request = BackplanRequest(
        required_by=t("2027-01-29T16:00"),
        as_of=t("2027-01-11T08:00"),
        authority=WORKING,
        calendars=(HOL,),
        default_calendar="hol",
        steps=(step("x:APPROVE", "600"), step("x:FAB", "3360"), ms("x:READY")),
        links=(
            BackplanLink("x:APPROVE", "x:FAB"),
            BackplanLink("x:FAB", "x:READY", lag=minutes("480")),
        ),
        lag_calendar=LagCalendar.PREDECESSOR,
    )
    return replace(request, **changes)


def test_backplan_chain_with_holiday_partial_day_and_lag() -> None:
    """SCI-T025 known answer.

    Backward from READY 01-29 16:00: FAB's bound is 480 lag back = Fri 08:00,
    snapped back to Thu 01-28 16:00; 7 days back (28,27,26,25,22,21,20) -> Wed
    01-20 08:00. APPROVE ends Tue 01-19 16:00; 600 min back = Tue 480 + (Mon
    holiday) + Fri 120 -> Fri 01-15 14:00. Forward from Mon 01-11 08:00:
    APPROVE ends Tue 10:00, FAB ends Fri 01-22 10:00 (holiday skipped), READY
    is Mon 01-25 10:00 after the 480 lag. Every step has 2280 min of float.
    """
    receipt = backplan(chain_request())
    assert receipt.status is CalculationStatus.EXACT
    result = receipt.result
    assert result is not None
    by_key = results(receipt)
    assert by_key["x:APPROVE"].latest_start == t("2027-01-15T14:00")
    assert by_key["x:FAB"].latest_start == t("2027-01-20T08:00")
    assert by_key["x:FAB"].latest_finish == t("2027-01-28T16:00")
    assert by_key["x:APPROVE"].earliest_finish == t("2027-01-12T10:00")
    assert by_key["x:FAB"].earliest_finish == t("2027-01-22T10:00")
    assert result.earliest_finish == t("2027-01-25T10:00")
    assert result.must_start_by == t("2027-01-15T14:00")
    assert result.must_start_step == "x:APPROVE"
    assert result.window_minutes == 2280
    assert result.feasible is True
    assert result.binding_steps == ("x:APPROVE", "x:FAB", "x:READY")
    assert result.binding_paths == (("x:APPROVE", "x:FAB", "x:READY"),)


def test_backplan_without_the_holiday_moves_the_release_date() -> None:
    """SCI-T025: on `std` FAB still starts Wed 01-20 08:00 (no holiday in its range),
    APPROVE ends Tue 01-19 16:00, and 600 min back is Tue 480 + Mon 120 -> Mon 01-18
    14:00. The holiday is worth exactly one working day of release time.
    """
    receipt = backplan(chain_request(calendars=(STD,), default_calendar="std"))
    assert results(receipt)["x:APPROVE"].latest_start == t("2027-01-18T14:00")


def parallel_request(*steps: BackplanStep, **changes: object) -> BackplanRequest:
    """A (960) and B (1920) both FS into MS, due Fri 01-15 16:00 on `std`, as of Mon 01-11."""
    request = BackplanRequest(
        required_by=t("2027-01-15T16:00"),
        as_of=t("2027-01-11T08:00"),
        authority=WORKING,
        calendars=(STD,),
        default_calendar="std",
        steps=steps or (step("x:A", "960"), step("x:B", "1920"), ms("x:MS")),
        links=(BackplanLink("x:A", "x:MS"), BackplanLink("x:B", "x:MS")),
    )
    return replace(request, **changes)


def test_backplan_uses_the_network_not_the_sum_of_parallel_durations() -> None:
    """SCI-T025/T026: A must start by Thu 01-14 08:00, B by Tue 01-12 08:00 (a summed chain
    of 2880 min would claim Mon 01-11 08:00). Earliest: B ends Thu 16:00, MS Thu 16:00,
    so MS and B have 480 min of float and A 1440."""
    receipt = backplan(parallel_request())
    by_key = results(receipt)
    assert by_key["x:A"].latest_start == t("2027-01-14T08:00")
    assert by_key["x:B"].latest_start == t("2027-01-12T08:00")
    assert by_key["x:A"].total_float_minutes == 1440
    result = receipt.result
    assert result is not None
    assert result.earliest_finish == t("2027-01-14T16:00")
    assert result.window_minutes == 480
    assert result.binding_steps == ("x:B", "x:MS")
    assert result.binding_paths == (("x:B", "x:MS"),)
    assert result.must_start_step == "x:B"


def test_backplan_finish_no_later_than_constraint_binds_and_ties() -> None:
    """SCI-T025/T026: FNLT Wed 01-13 16:00 on A pulls A's latest start to Tue 01-12 08:00
    and its float to 480, tying B: two binding paths, (A) and (B, MS)."""
    constrained = step(
        "x:A",
        "960",
        constraints=(ActivityConstraint(ConstraintType.FNLT, t("2027-01-13T16:00")),),
    )
    receipt = backplan(parallel_request(constrained, step("x:B", "1920"), ms("x:MS")))
    by_key = results(receipt)
    assert by_key["x:A"].latest_start == t("2027-01-12T08:00")
    result = receipt.result
    assert result is not None
    assert result.binding_steps == ("x:A", "x:B", "x:MS")
    assert result.binding_paths == (("x:A",), ("x:B", "x:MS"))


def test_backplan_must_finish_on_pins_the_step() -> None:
    """SCI-T025: MFO Wed 01-13 16:00 on A pins A to Tue 08:00-Wed 16:00 with zero float."""
    pinned = step(
        "x:A", "960", constraints=(ActivityConstraint(ConstraintType.MFO, t("2027-01-13T16:00")),)
    )
    receipt = backplan(parallel_request(pinned, step("x:B", "1920"), ms("x:MS")))
    by_key = results(receipt)
    assert by_key["x:A"].earliest_start == t("2027-01-12T08:00")
    assert by_key["x:A"].total_float_minutes == 0
    assert receipt.result is not None and receipt.result.binding_steps == ("x:A",)


def test_backplan_counts_actual_progress() -> None:
    """SCI-T025/T026: A complete (01-04..01-05), B started 01-04 with 960 min left.

    B resumes at the as-of Mon 01-11 08:00 and ends Tue 01-12 16:00; MS can be
    Tue 16:00; B and MS have 3 days (1440 min) of float. A has no float (done)."""
    complete = step(
        "x:A",
        progress=ActivityProgress(t("2027-01-04T08:00"), t("2027-01-05T16:00")),
    )
    started = step("x:B", "960", progress=ActivityProgress(t("2027-01-04T08:00")))
    receipt = backplan(parallel_request(complete, started, ms("x:MS")))
    by_key = results(receipt)
    assert by_key["x:B"].earliest_finish == t("2027-01-12T16:00")
    assert by_key["x:A"].total_float_minutes is None
    assert by_key["x:A"].state == "complete"
    result = receipt.result
    assert result is not None
    assert result.window_minutes == 1440
    assert result.binding_steps == ("x:B", "x:MS")


def test_progress_after_the_as_of_instant_is_unsupported() -> None:
    """SCI-T026: an actual start after the data date is invalid input, not a result."""
    future = step("x:B", "960", progress=ActivityProgress(t("2027-01-12T08:00")))
    receipt = backplan(parallel_request(step("x:A", "960"), future, ms("x:MS")))
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.CONTENT_INVALID
    assert receipt.result is None


def test_resolved_external_dependency_is_conditional_and_can_make_the_date_infeasible() -> None:
    """SCI-T025/T026: a permit available Wed 01-13 08:00 gates B: B ends Mon 01-18 16:00,
    two days after nothing, so the plan is 480 min late (negative float) and CONDITIONAL."""
    request = parallel_request(
        external_dependencies=(
            ExternalDependency("permit-1", "x:B", t("2027-01-13T08:00"), src("permit-1")),
        )
    )
    receipt = backplan(request)
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert any("permit-1" in item for item in receipt.assumptions)
    result = receipt.result
    assert result is not None
    assert results(receipt)["x:B"].earliest_finish == t("2027-01-18T16:00")
    assert result.window_minutes == -480
    assert result.feasible is False
    assert "must_finish_by_violated" in result.warnings


def test_unresolved_external_dependency_is_not_reportable() -> None:
    """SCI-T026: an external predecessor without a date leaves no reportable plan."""
    request = parallel_request(external_dependencies=(ExternalDependency("utility-7", "x:B"),))
    receipt = backplan(request)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.EXTERNAL_DEPENDENCY_UNRESOLVED
    assert receipt.refusal.detail == ("utility-7",)
    assert receipt.result is None


def test_dangling_dependency_is_not_reportable_with_its_subject() -> None:
    """SCI-T026: a link to a step that is not in the network."""
    request = parallel_request(links=(BackplanLink("x:A", "x:MS"), BackplanLink("x:Z", "x:MS")))
    receipt = backplan(request)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.DANGLING_DEPENDENCY
    assert receipt.refusal.detail == ("x:Z->x:MS",)


def test_cycle_is_not_reportable_with_its_keys() -> None:
    """SCI-T026: A -> B -> A."""
    request = parallel_request(
        links=(BackplanLink("x:A", "x:B"), BackplanLink("x:B", "x:A"), BackplanLink("x:B", "x:MS"))
    )
    receipt = backplan(request)
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.CYCLE
    assert set(receipt.refusal.detail) == {"x:A", "x:B"}
    assert receipt.result is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"calendars": ()}, RefusalReason.CALENDAR_MISSING),
        ({"default_calendar": None}, RefusalReason.CALENDAR_MISSING),
        ({"default_calendar": "nope"}, RefusalReason.CALENDAR_MISSING),
        ({"authority": None}, RefusalReason.AUTHORITY_MISSING),
        ({"required_by": None}, RefusalReason.REQUIRED_BY_MISSING),
    ],
)
def test_missing_calendar_authority_or_required_by_is_unsupported(
    changes: dict[str, object], reason: RefusalReason
) -> None:
    """SCI-T024/T025: refuse rather than assume a calendar, an authority or a target."""
    receipt = backplan(parallel_request(**changes))
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None and receipt.refusal.reason is reason
    assert receipt.result is None


def test_step_on_an_unknown_calendar_is_unsupported() -> None:
    """SCI-T025: a step's own calendar must be supplied."""
    receipt = backplan(
        parallel_request(step("x:A", "960", calendar="night"), step("x:B", "1920"), ms("x:MS"))
    )
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.CALENDAR_MISSING
    assert receipt.refusal.detail == ("x:A",)


def test_two_calendars_with_one_key_and_different_holidays_conflict() -> None:
    """SCI-T025: never union two holiday sets under one key."""
    other = ScenarioCalendar("std", STD.week, (CalendarException(date(2027, 1, 13), ()),))
    receipt = backplan(parallel_request(calendars=(STD, other)))
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.CALENDAR_CONFLICT


def test_conflicting_duration_units_abstain() -> None:
    """SCI-T024/T025: 2 days (960 min at 480/day) and 20 hours (1200 min) for one step."""
    conflicting = BackplanStep(
        "x:A",
        "Step A",
        durations=(
            Duration(Decimal("2"), DurationUnit.WORKING_DAYS, src("schedule")),
            Duration(Decimal("20"), DurationUnit.WORKING_HOURS, src("vendor-quote")),
        ),
        source=src("x:A"),
    )
    receipt = backplan(
        parallel_request(conflicting, step("x:B", "1920"), ms("x:MS"), minutes_per_working_day=480)
    )
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.DURATION_CONFLICT
    assert receipt.refusal.detail == ("x:A",)


def test_corroborating_duration_units_agree() -> None:
    """SCI-T024: 2 days at 480/day and 16 hours are the same 960 minutes."""
    agreeing = BackplanStep(
        "x:A",
        "Step A",
        durations=(
            Duration(Decimal("2"), DurationUnit.WORKING_DAYS),
            Duration(Decimal("16"), DurationUnit.WORKING_HOURS),
        ),
        source=src("x:A"),
    )
    receipt = backplan(
        parallel_request(agreeing, step("x:B", "1920"), ms("x:MS"), minutes_per_working_day=480)
    )
    assert results(receipt)["x:A"].latest_start == t("2027-01-14T08:00")


def test_missing_duration_is_unsupported() -> None:
    """SCI-T025: show the missing fact, not a calculated latest start."""
    receipt = backplan(parallel_request(step("x:A"), step("x:B", "1920"), ms("x:MS")))
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.DURATION_MISSING
    assert receipt.refusal.detail == ("x:A",)


def test_a_nonzero_lag_needs_a_stated_lag_calendar() -> None:
    """SCI-T025/T026: the lag calendar is a setting, never a default."""
    receipt = backplan(chain_request(lag_calendar=None))
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.LAG_CALENDAR_MISSING


def test_negative_lag_overlaps_the_successor() -> None:
    """SCI-T025: A (960) -FS with a 240-minute lead-> B (480).

    A ends Tue 01-12 16:00; B may start 240 min earlier, Tue 12:00, and ends
    Wed 01-13 12:00 (the earliest finish of the network)."""
    request = BackplanRequest(
        required_by=t("2027-01-15T16:00"),
        as_of=t("2027-01-11T08:00"),
        authority=WORKING,
        calendars=(STD,),
        default_calendar="std",
        steps=(step("x:A", "960"), step("x:B", "480")),
        links=(BackplanLink("x:A", "x:B", RelationshipType.FS, minutes("-240")),),
        lag_calendar=LagCalendar.PREDECESSOR,
    )
    receipt = backplan(request)
    by_key = results(receipt)
    assert by_key["x:B"].earliest_start == t("2027-01-12T12:00")
    assert receipt.result is not None
    assert receipt.result.earliest_finish == t("2027-01-13T12:00")


def test_scenario_authority_and_unsourced_steps_make_the_plan_conditional() -> None:
    """SCI-T024: exact arithmetic, but not an EXACT claim, without authority and sources."""
    scenario = backplan(parallel_request(authority=AuthorityClass.SCENARIO))
    unsourced = backplan(
        parallel_request(
            BackplanStep("x:A", "Step A", durations=(minutes("960"),)),
            step("x:B", "1920"),
            ms("x:MS"),
        )
    )
    assert scenario.status is CalculationStatus.CONDITIONAL
    assert "scenario_authority" in scenario.assumptions
    assert unsourced.status is CalculationStatus.CONDITIONAL
    assert [(gap.code, gap.subject) for gap in unsourced.gaps] == [("unsourced_step", "x:A")]

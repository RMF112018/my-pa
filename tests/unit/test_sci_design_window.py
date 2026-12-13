"""SCI-WP05 slice 2: response / latest-decision window and bounded options (SCI-T029).

Every oracle is a literal instant or minute count computed by hand from the
calendar written here. Calendar `std` is Monday-Friday 08:00-16:00 (480
working minutes a day, declared). 2027-01-04, 01-11, 01-18, 01-25, 02-01,
02-08, 02-15, 02-22 and 03-01 are Mondays.

Decision RFI-7 (requested Mon 01-04 08:00) confirmedly drives procurement 5
days -> fabrication 10 -> installation 3 -> testing 1 -> the energisation
target Mon 2027-03-01 08:00 (19 working days). Backward from the target:
testing starts Fri 02-26 08:00, installation Tue 02-23 08:00, fabrication
Tue 02-09 08:00, procurement Tue 02-02 08:00, so the latest decision is Tue
02-02 08:00. From as_of Mon 01-04 08:00 that is 21 working days of float
(Jan 4-29 and Feb 1). The 10-working-day response period ends Fri 01-15
16:00. All data is synthetic and invented.
"""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Final

from my_pa.domain.schedule.scenario.model import CalendarException, ScenarioCalendar, parse_instant
from my_pa.domain.sci.receipt import (
    AuthorityClass,
    CalculationStatus,
    CoverageGap,
    Duration,
    DurationUnit,
    InputRef,
    RefusalReason,
)
from my_pa.domain.sci_design.facts import (
    AuthorityRole,
    Binding,
    DatedFact,
    DateKind,
    DesignItem,
    ItemKind,
    ItemStatus,
    NativeRefs,
    Provenance,
    Relation,
    RelationKind,
    SourceStamp,
)
from my_pa.domain.sci_design.window import (
    DESIGN_AUTHORITY_STATEMENT,
    DecisionTarget,
    DownstreamStep,
    OptionCode,
    Phase,
    WindowAbstain,
    WindowAssessment,
    WindowRequest,
    decision_window,
)

WORKDAY: Final = ((480, 960),)
STD: Final = ScenarioCalendar("std", (WORKDAY,) * 5 + ((), ()))
STD_HOLIDAY: Final = ScenarioCalendar(
    "std", (WORKDAY,) * 5 + ((), ()), (CalendarException(date(2027, 2, 15), ()),)
)
DAY: Final = 480
AS_OF: Final = "2027-01-04T08:00"
CHAIN: Final = (
    ("proc", Phase.PROCUREMENT, "5"),
    ("fab", Phase.FABRICATION, "10"),
    ("inst", Phase.INSTALLATION, "3"),
    ("test", Phase.TESTING, "1"),
)


def t(text: str) -> int:
    return parse_instant(text)


def stamp(name: str, as_of: str = AS_OF) -> SourceStamp:
    return SourceStamp(InputRef("synthetic_fixture", name, "v1"), t(as_of))


def decision() -> DesignItem:
    return DesignItem(
        key="rfi7-0",
        kind=ItemKind.RFI,
        subject="level2.duct-main",
        native_number="RFI-7",
        revision=0,
        revision_scheme="numeric",
        status=ItemStatus.OPEN,
        authority=AuthorityRole.ENGINEER,
        source=stamp("rfi7-0"),
        locator="RFI-7 question 1",
        binding=Binding.SOURCE_BOUND,
        current_verified=True,
        pdi_enrolled=True,
        hold_point=True,
        requirement=None,
        dates=(DatedFact(DateKind.REQUESTED, t(AS_OF)),),
        refs=NativeRefs("pkg-mech", "wf-l2", "act-200"),
    )


def steps() -> tuple[DownstreamStep, ...]:
    return tuple(
        DownstreamStep(key, phase, Duration(Decimal(days), DurationUnit.WORKING_DAYS), stamp(key))
        for key, phase, days in CHAIN
    )


def affects(source: str, target: str, provenance: Provenance = Provenance.SOURCE_LINK) -> Relation:
    evidence = None if provenance is Provenance.CANDIDATE else stamp(f"link-{source}-{target}")
    return Relation(RelationKind.AFFECTS, source, target, provenance, evidence)


def chain_relations() -> tuple[Relation, ...]:
    keys = ["rfi7-0", *(key for key, _, _ in CHAIN), "ms-energize"]
    return tuple(affects(a, b) for a, b in itertools.pairwise(keys))


def target(provenance: Provenance = Provenance.HUMAN_CONFIRMED) -> DecisionTarget:
    return DecisionTarget("ms-energize", t("2027-03-01T08:00"), stamp("ms-energize"), provenance)


def request(**changes: object) -> WindowRequest:
    base = WindowRequest(
        decision=decision(),
        as_of=t(AS_OF),
        authority=AuthorityClass.WORKING_SCHEDULE,
        calendars=(STD,),
        calendar_id="std",
        minutes_per_working_day=DAY,
        target=target(),
        steps=steps(),
        relations=chain_relations(),
        response_period=Duration(
            Decimal("10"),
            DurationUnit.WORKING_DAYS,
            InputRef("synthetic_fixture", "contract", "v1"),
        ),
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def codes(assessment: WindowAssessment) -> list[tuple[WindowAbstain, str]]:
    return [(item.code, item.subject) for item in assessment.abstentions]


def unmet(assessment: WindowAssessment) -> dict[OptionCode, tuple[str, ...]]:
    return {item.code: item.unmet for item in assessment.options}


def assert_abstains_without_numbers(assessment: WindowAssessment) -> None:
    assert assessment.window is None
    assert assessment.receipt.refusal is not None
    assert not assessment.deterministic
    assert not assessment.no_action.computed
    assert assessment.no_action.float_minutes is None
    assert assessment.no_action.latest_decision is None


# --- verified consequence ---------------------------------------------------------------------


def test_a_verified_chain_gives_the_latest_decision_float_response_due_and_affected_work() -> None:
    assessment = decision_window(request())
    window = assessment.window
    assert window is not None
    assert assessment.receipt.status is CalculationStatus.EXACT
    assert assessment.deterministic
    assert window.latest_decision == t("2027-02-02T08:00")
    assert window.float_minutes == 21 * DAY
    assert window.response_due == t("2027-01-15T16:00")
    assert window.response_after_latest_decision is False
    assert [(s.key, s.phase, s.latest_start) for s in window.affected] == [
        ("fab", Phase.FABRICATION, t("2027-02-09T08:00")),
        ("inst", Phase.INSTALLATION, t("2027-02-23T08:00")),
        ("proc", Phase.PROCUREMENT, t("2027-02-02T08:00")),
        ("test", Phase.TESTING, t("2027-02-26T08:00")),
    ]
    assert window.path_relations == (
        "affects:fab->inst",
        "affects:inst->test",
        "affects:proc->fab",
        "affects:rfi7-0->proc",
        "affects:test->ms-energize",
    )
    assert assessment.notes == ()
    assert [ref.identity for ref in assessment.receipt.inputs] == sorted(
        [
            "contract",
            "fab",
            "inst",
            "link-fab-inst",
            "link-inst-test",
            "link-proc-fab",
            "link-rfi7-0-proc",
            "link-test-ms-energize",
            "ms-energize",
            "proc",
            "rfi7-0",
            "test",
        ]
    )
    assert [calendar.key for calendar in assessment.receipt.calendars] == ["std"]


def test_the_no_action_comparator_and_bounded_options_never_approve_or_instruct() -> None:
    assessment = decision_window(request())
    no_action = assessment.no_action
    assert (
        no_action.computed,
        no_action.float_minutes,
        no_action.target_missed_by_working_minutes,
    ) == (
        True,
        21 * DAY,
        0,
    )
    assert no_action.latest_decision == t("2027-02-02T08:00")
    assert [item.code for item in assessment.options] == [
        OptionCode.OBTAIN_CLARIFICATION_OR_OWNER_DECISION,
        OptionCode.CONDITIONAL_ALTERNATE_RESEQUENCE_OR_EARLY_RELEASE,
        OptionCode.MITIGATE_REWORK,
        OptionCode.DEFER,
    ]
    assert unmet(assessment) == {
        OptionCode.OBTAIN_CLARIFICATION_OR_OWNER_DECISION: (),
        OptionCode.CONDITIONAL_ALTERNATE_RESEQUENCE_OR_EARLY_RELEASE: ("design_authority_review",),
        OptionCode.MITIGATE_REWORK: (),
        OptionCode.DEFER: (),
    }
    assert all(item.requires_authority_review for item in assessment.options)
    assert assessment.design_approval_given is False
    assert assessment.build_instruction_given is False
    assert assessment.statement == DESIGN_AUTHORITY_STATEMENT
    canonical = assessment.canonical()
    assert canonical["design_approval_given"] is False
    assert canonical["build_instruction_given"] is False


def test_an_unknown_accountable_authority_leaves_the_clarification_prerequisite_unmet() -> None:
    subject = replace(decision(), authority=AuthorityRole.UNKNOWN)
    assessment = decision_window(request(decision=subject))
    assert unmet(assessment)[OptionCode.OBTAIN_CLARIFICATION_OR_OWNER_DECISION] == (
        "accountable_authority_named",
    )


def test_a_holiday_moves_the_latest_decision_one_working_day_earlier() -> None:
    """Mon 02-15 a holiday: fabrication starts Mon 02-08, procurement Mon 02-01."""
    window = decision_window(request(calendars=(STD_HOLIDAY,))).window
    assert window is not None
    assert window.latest_decision == t("2027-02-01T08:00")
    assert window.float_minutes == 20 * DAY


def test_at_the_latest_decision_there_is_no_float_to_defer_into() -> None:
    assessment = decision_window(request(as_of=t("2027-02-02T08:00")))
    assert assessment.window is not None and assessment.window.float_minutes == 0
    assert assessment.no_action.target_missed_by_working_minutes == 0
    assert unmet(assessment)[OptionCode.DEFER] == ("positive_float",)


def test_past_the_latest_decision_the_no_action_comparator_misses_the_target() -> None:
    """as_of Mon 02-08 08:00 is 4 working days (02-02..02-05) past the latest decision."""
    later = "2027-02-08T08:00"
    assessment = decision_window(request(as_of=t(later)))
    window = assessment.window
    assert window is not None
    assert window.float_minutes == -4 * DAY
    assert assessment.no_action.target_missed_by_working_minutes == 4 * DAY
    assert unmet(assessment)[OptionCode.DEFER] == ("positive_float",)


def test_a_response_period_running_past_the_latest_decision_is_flagged() -> None:
    """25 working days from Mon 01-04 08:00 end Fri 02-05 16:00, after Tue 02-02 08:00."""
    longer = Duration(
        Decimal("25"), DurationUnit.WORKING_DAYS, InputRef("synthetic_fixture", "contract", "v1")
    )
    window = decision_window(request(response_period=longer)).window
    assert window is not None
    assert window.response_due == t("2027-02-05T16:00")
    assert window.response_after_latest_decision is True


def test_without_a_response_period_the_window_is_conditional_on_that_gap() -> None:
    assessment = decision_window(request(response_period=None))
    assert assessment.window is not None and assessment.window.response_due is None
    assert assessment.receipt.status is CalculationStatus.CONDITIONAL
    assert assessment.receipt.gaps == (
        CoverageGap("response_due_not_computed", "response_period_missing"),
    )
    assert not assessment.deterministic


def test_an_unenrolled_unverified_or_staged_decision_record_is_a_coverage_gap() -> None:
    subject = replace(
        decision(), pdi_enrolled=False, current_verified=False, binding=Binding.STAGED
    )
    assessment = decision_window(request(decision=subject))
    assert assessment.window is not None
    assert assessment.receipt.status is CalculationStatus.CONDITIONAL
    assert assessment.receipt.gaps == (
        CoverageGap("currentness_unverified", "rfi7-0"),
        CoverageGap("pdi_not_enrolled", "rfi7-0"),
        CoverageGap("staged_not_current", "rfi7-0"),
    )


def test_without_a_requested_date_the_response_due_is_not_computed() -> None:
    subject = replace(decision(), dates=(DatedFact(DateKind.DUE, t("2027-01-15T16:00")),))
    assessment = decision_window(request(decision=subject))
    assert assessment.window is not None and assessment.window.response_due is None
    assert assessment.receipt.gaps == (
        CoverageGap("response_due_not_computed", "requested_date_missing"),
    )


# --- abstentions: unverified target, calendar, duration ---------------------------------------


def test_a_missing_calendar_is_never_defaulted() -> None:
    for changes in ({"calendar_id": None}, {"calendar_id": "night"}, {"calendars": ()}):
        assessment = decision_window(request(**changes))
        assert_abstains_without_numbers(assessment)
        assert [code for code, _ in codes(assessment)] == [WindowAbstain.CALENDAR_MISSING]
        assert assessment.receipt.refusal is not None
        assert assessment.receipt.refusal.reason is RefusalReason.CALENDAR_MISSING
        assert unmet(assessment)[OptionCode.DEFER] == (
            "verified_latest_decision_window",
            "positive_float",
        )


def test_two_definitions_of_the_calendar_abstain() -> None:
    assessment = decision_window(request(calendars=(STD, STD_HOLIDAY)))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(WindowAbstain.CALENDAR_CONFLICT, "std")]


def test_a_missing_or_candidate_target_abstains() -> None:
    missing = decision_window(request(target=None))
    assert_abstains_without_numbers(missing)
    assert codes(missing) == [(WindowAbstain.TARGET_MISSING, "rfi7-0")]
    candidate = decision_window(request(target=target(Provenance.CANDIDATE)))
    assert_abstains_without_numbers(candidate)
    assert codes(candidate) == [(WindowAbstain.TARGET_UNVERIFIED, "ms-energize")]


def test_a_missing_authority_abstains() -> None:
    assessment = decision_window(request(authority=None))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(WindowAbstain.AUTHORITY_MISSING, "rfi7-0")]


def test_days_without_a_declared_working_day_length_are_refused_not_defaulted() -> None:
    assessment = decision_window(request(minutes_per_working_day=None))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(WindowAbstain.PLAN_REFUSED, "duration_unit_unconvertible")]


def test_a_source_stated_after_the_evaluation_instant_abstains() -> None:
    late = (*steps()[:3], replace(steps()[3], source=stamp("test", "2027-01-05T08:00")))
    assessment = decision_window(request(steps=late))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(WindowAbstain.SOURCE_AFTER_AS_OF, "synthetic_fixture:test@v1")]


def test_a_confirmed_path_through_an_unstated_step_abstains() -> None:
    assessment = decision_window(request(steps=steps()[1:]))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(WindowAbstain.STEP_MISSING, "proc")]


# --- explicit link versus text-only candidate (false causality) ------------------------------


def test_a_text_only_candidate_link_cannot_complete_the_chain() -> None:
    """False-causality abstention: fab -> inst only by text match gives no consequence."""
    relations = tuple(
        affects(r.from_key, r.to_key, Provenance.CANDIDATE) if r.from_key == "fab" else r
        for r in chain_relations()
    )
    assessment = decision_window(request(relations=relations))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [
        (WindowAbstain.DEPENDENCY_UNSUPPORTED, "rfi7-0->ms-energize:candidate_only")
    ]
    assert assessment.notes == ("candidate_unconfirmed:affects:fab->inst",)
    assert not assessment.no_action.computed


def test_no_path_at_all_is_not_inferred_from_the_shared_subject() -> None:
    assessment = decision_window(request(relations=()))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [
        (WindowAbstain.DEPENDENCY_UNSUPPORTED, "rfi7-0->ms-energize:no_confirmed_path")
    ]


def test_a_candidate_branch_never_extends_the_confirmed_chain() -> None:
    """A 30-day `paint` step reached only by candidate links does not move any date."""
    paint = DownstreamStep(
        "paint",
        Phase.INSTALLATION,
        Duration(Decimal("30"), DurationUnit.WORKING_DAYS),
        stamp("paint"),
    )
    relations = (
        *chain_relations(),
        affects("rfi7-0", "paint", Provenance.CANDIDATE),
        affects("paint", "ms-energize", Provenance.CANDIDATE),
    )
    assessment = decision_window(request(steps=(*steps(), paint), relations=relations))
    window = assessment.window
    assert window is not None
    assert window.latest_decision == t("2027-02-02T08:00")
    assert window.float_minutes == 21 * DAY
    assert "paint" not in [item.key for item in window.affected]
    assert assessment.notes == (
        "candidate_unconfirmed:affects:paint->ms-energize",
        "candidate_unconfirmed:affects:rfi7-0->paint",
    )


def test_the_same_branch_confirmed_by_a_human_does_drive_the_window() -> None:
    """Confirmed, the 30-day paint branch binds: latest decision 30 days before Mon 03-01
    08:00 is Mon 01-18 08:00, 10 working days after as_of."""
    paint = DownstreamStep(
        "paint",
        Phase.INSTALLATION,
        Duration(Decimal("30"), DurationUnit.WORKING_DAYS),
        stamp("paint"),
    )
    relations = (
        *chain_relations(),
        affects("rfi7-0", "paint", Provenance.HUMAN_CONFIRMED),
        affects("paint", "ms-energize", Provenance.HUMAN_CONFIRMED),
    )
    window = decision_window(request(steps=(*steps(), paint), relations=relations)).window
    assert window is not None
    assert window.latest_decision == t("2027-01-18T08:00")
    assert window.float_minutes == 10 * DAY


# --- determinism ---------------------------------------------------------------------------------


def test_input_order_does_not_change_the_assessment() -> None:
    base = decision_window(request())
    for shift in range(len(chain_relations())):
        relations = [*chain_relations()[shift:], *chain_relations()[:shift]]
        ordered_steps = [*steps()[shift % 4 :], *steps()[: shift % 4]]
        if shift % 2:
            relations.reverse()
        again = decision_window(request(relations=tuple(relations), steps=tuple(ordered_steps)))
        assert again.canonical() == base.canonical()
        assert again.receipt.digest == base.receipt.digest


def test_the_assessment_is_repeatable_and_tracks_one_minute() -> None:
    first, second = decision_window(request()), decision_window(request())
    assert first.receipt.digest == second.receipt.digest
    later = decision_window(request(as_of=t("2027-01-04T08:01")))
    assert later.receipt.digest != first.receipt.digest

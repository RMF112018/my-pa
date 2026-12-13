"""SCI-WP05 slice 1: UC01 long-lead latest responsible release (SCI-T028).

Every oracle is a literal instant or minute count computed by hand from the
calendar written here, never by calling the code under test. Calendar `std` is
Monday-Friday 08:00-16:00 (480 working minutes a day, declared). 2027-01-04,
01-11, 01-18, 01-25, 02-01, 02-08, 02-15, 02-22 and 03-01 are Mondays.

The base item needs to be on site Mon 2027-03-01 08:00 and its chain is
submittal preparation 2 days, review 3, fabrication 10, shipping 2,
inspection 1 (18 working days). Backward from the need instant: delivery
(inspection start) Fri 02-26 08:00, ship Wed 02-24 08:00, fabrication start
Wed 02-10 08:00, review decision Tue 02-09 16:00, submittal Fri 02-05 08:00,
latest release Wed 02-03 08:00. All data is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Final

import pytest

from my_pa.domain.schedule.scenario.model import CalendarException, ScenarioCalendar, parse_instant
from my_pa.domain.sci.receipt import (
    AuthorityClass,
    CalculationStatus,
    Duration,
    DurationUnit,
    InputRef,
    RefusalReason,
)
from my_pa.domain.sci_procurement.facts import (
    CHAIN_ORDER,
    ApprovalStatus,
    LeadComponent,
    LeadComponentKind,
    LongLeadItem,
    ReleaseStatus,
    SourceStamp,
)
from my_pa.domain.sci_procurement.release import (
    AbstainCode,
    LongLeadAssessment,
    LongLeadRequest,
    Milestone,
    ReleaseClassification,
    assess_long_lead,
)

WORKDAY: Final = ((480, 960),)
STD: Final = ScenarioCalendar("std", (WORKDAY,) * 5 + ((), ()))
#: `std` with Mon 2027-02-15 a holiday (inside the fabrication window).
STD_HOLIDAY: Final = ScenarioCalendar(
    "std", (WORKDAY,) * 5 + ((), ()), (CalendarException(date(2027, 2, 15), ()),)
)
DAY: Final = 480
K: Final = LeadComponentKind
BASE_DAYS: Final = {
    K.SUBMITTAL_PREPARATION: "2",
    K.SUBMITTAL_REVIEW: "3",
    K.FABRICATION: "10",
    K.SHIPPING: "2",
    K.INSPECTION: "1",
}
AS_OF: Final = "2027-01-04T08:00"


def t(text: str) -> int:
    return parse_instant(text)


def stamp(name: str, as_of: str = AS_OF, version: str = "v1") -> SourceStamp:
    return SourceStamp(InputRef("synthetic_fixture", name, version), t(as_of))


def component(
    kind: LeadComponentKind,
    days: str,
    *,
    unit: DurationUnit = DurationUnit.WORKING_DAYS,
    source: str | None = None,
    as_of: str = AS_OF,
    calendar_id: str | None = None,
) -> LeadComponent:
    return LeadComponent(
        kind,
        Duration(Decimal(days), unit),
        stamp(source or kind.value, as_of),
        calendar_id,
    )


def item(**changes: object) -> LongLeadItem:
    base = LongLeadItem(
        item_key="ahu-1",
        need_by=t("2027-03-01T08:00"),
        need_source=stamp("need"),
        components=tuple(component(kind, days) for kind, days in BASE_DAYS.items()),
        release_status=ReleaseStatus.NOT_RELEASED,
        approval_status=ApprovalStatus.NOT_SUBMITTED,
        calendar_id="std",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def without(kind: LeadComponentKind) -> tuple[LeadComponent, ...]:
    return tuple(component(k, d) for k, d in BASE_DAYS.items() if k is not kind)


def replaced(kind: LeadComponentKind, *extra: LeadComponent) -> tuple[LeadComponent, ...]:
    return (*without(kind), *extra)


def request(subject: LongLeadItem | None = None, **changes: object) -> LongLeadRequest:
    base = LongLeadRequest(
        item=item() if subject is None else subject,
        as_of=t(AS_OF),
        calendars=(STD,),
        authority=AuthorityClass.WORKING_SCHEDULE,
        at_risk_threshold_minutes=5 * DAY,
        freshness_bound_minutes=30 * 24 * 60,
        minutes_per_working_day=DAY,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def latest(assessment: LongLeadAssessment) -> dict[Milestone, int]:
    assert assessment.plan is not None
    return {entry.milestone: entry.instant for entry in assessment.plan.latest}


def codes(assessment: LongLeadAssessment) -> list[tuple[AbstainCode, str]]:
    return [(entry.code, entry.subject) for entry in assessment.abstentions]


def assert_abstains_without_numbers(assessment: LongLeadAssessment) -> None:
    assert assessment.classification is ReleaseClassification.INDETERMINATE
    assert assessment.receipt.result is None
    assert assessment.float_minutes is None
    assert assessment.receipt.refusal is not None
    assert not assessment.deterministic


# --- positive ---------------------------------------------------------------------------


def test_base_item_backplans_every_latest_date_and_is_on_track() -> None:
    """SCI-T028: 22 working days (Jan 4-29, Feb 1-2) from as_of to the latest release."""
    assessment = assess_long_lead(request())
    assert assessment.classification is ReleaseClassification.ON_TRACK
    assert assessment.receipt.status is CalculationStatus.EXACT
    assert assessment.deterministic
    assert latest(assessment) == {
        Milestone.RELEASE: t("2027-02-03T08:00"),
        Milestone.SUBMITTAL: t("2027-02-05T08:00"),
        Milestone.DECISION: t("2027-02-09T16:00"),
        Milestone.FABRICATION_START: t("2027-02-10T08:00"),
        Milestone.SHIP: t("2027-02-24T08:00"),
        Milestone.DELIVERY: t("2027-02-26T08:00"),
        Milestone.NEED: t("2027-03-01T08:00"),
    }
    assert assessment.float_minutes == 22 * DAY
    plan = assessment.plan
    assert plan is not None
    assert plan.projected_on_site == t("2027-01-27T16:00")  # 18 working days from Jan 4
    assert plan.anchor == t(AS_OF)
    assert plan.anchor_basis == "as_of"


def test_receipt_names_inputs_versions_calendar_and_as_of() -> None:
    """SCI-T028 / SCI-T024 envelope: every source, its version, the calendar, the instant."""
    receipt = assess_long_lead(request()).receipt
    assert receipt.method == "sci.long_lead_release"
    assert receipt.as_of == t(AS_OF)
    assert [(ref.identity, ref.version) for ref in receipt.inputs] == sorted(
        [(kind.value, "v1") for kind in CHAIN_ORDER] + [("need", "v1")]
    )
    assert [calendar.key for calendar in receipt.calendars] == ["std"]
    assert receipt.engine_version is not None
    assert receipt.assumptions == ()
    assert receipt.gaps == ()


def test_weekend_as_of_and_weekend_need_date_roll_to_working_time() -> None:
    """SCI-T028: as_of Sat 01-02 10:00 starts work Mon 01-04 08:00; a need of Sun 02-28
    12:00 is reached by the end of Fri 02-26, so every latest date equals the base case."""
    weekend = "2027-01-02T10:00"
    subject = item(
        need_by=t("2027-02-28T12:00"),
        need_source=stamp("need", weekend),
        components=tuple(component(k, d, as_of=weekend) for k, d in BASE_DAYS.items()),
    )
    assessment = assess_long_lead(request(subject, as_of=t(weekend)))
    assert assessment.classification is ReleaseClassification.ON_TRACK
    assert latest(assessment)[Milestone.RELEASE] == t("2027-02-03T08:00")
    assert latest(assessment)[Milestone.DELIVERY] == t("2027-02-26T08:00")
    assert assessment.float_minutes == 22 * DAY


def test_a_holiday_inside_fabrication_moves_the_release_one_working_day_earlier() -> None:
    """SCI-T028: with Mon 02-15 a holiday, fabrication (10 days back from Wed 02-24) starts
    Tue 02-09, the submittal Thu 02-04 and the release Tue 02-02; float 21 days."""
    assessment = assess_long_lead(request(calendars=(STD_HOLIDAY,)))
    dates = latest(assessment)
    assert dates[Milestone.SHIP] == t("2027-02-24T08:00")
    assert dates[Milestone.FABRICATION_START] == t("2027-02-09T08:00")
    assert dates[Milestone.SUBMITTAL] == t("2027-02-04T08:00")
    assert dates[Milestone.RELEASE] == t("2027-02-02T08:00")
    assert assessment.float_minutes == 21 * DAY
    assert assessment.receipt.digest != assess_long_lead(request()).receipt.digest


def test_a_zero_lead_component_is_stated_not_missing() -> None:
    """SCI-T028: inspection 0 days makes delivery the need instant and the release a day later."""
    subject = item(
        components=replaced(K.INSPECTION, component(K.INSPECTION, "0")),
    )
    assessment = assess_long_lead(request(subject))
    dates = latest(assessment)
    assert dates[Milestone.DELIVERY] == t("2027-03-01T08:00")
    assert dates[Milestone.SHIP] == t("2027-02-25T08:00")
    assert dates[Milestone.RELEASE] == t("2027-02-04T08:00")
    assert assessment.float_minutes == 23 * DAY
    assert assessment.classification is ReleaseClassification.ON_TRACK


def test_at_risk_is_strictly_below_the_caller_threshold() -> None:
    """SCI-T028: from Wed 01-27 08:00 the float is 5 days (01-27..29, 02-01..02)."""
    later = "2027-01-27T08:00"
    at_five = assess_long_lead(request(as_of=t(later), at_risk_threshold_minutes=5 * DAY))
    assert at_five.float_minutes == 5 * DAY
    assert at_five.classification is ReleaseClassification.ON_TRACK
    above = assess_long_lead(request(as_of=t(later), at_risk_threshold_minutes=5 * DAY + 1))
    assert above.classification is ReleaseClassification.AT_RISK


def test_late_when_the_latest_release_has_passed_and_the_item_is_not_released() -> None:
    """SCI-T028: as_of Thu 02-04 08:00 is one working day past the Wed 02-03 release."""
    assessment = assess_long_lead(request(as_of=t("2027-02-04T08:00")))
    assert assessment.float_minutes == -DAY
    assert assessment.classification is ReleaseClassification.LATE
    plan = assessment.plan
    assert plan is not None
    assert plan.projected_on_site == t("2027-03-01T16:00")  # 18 days from Thu 02-04


def test_released_on_time_is_already_released_ok() -> None:
    """SCI-T028: released exactly at the latest release instant is zero float, not late."""
    subject = item(release_status=ReleaseStatus.RELEASED, released_at=t("2027-02-03T08:00"))
    assessment = assess_long_lead(request(subject, as_of=t("2027-02-10T08:00")))
    assert assessment.classification is ReleaseClassification.ALREADY_RELEASED_OK
    assert assessment.float_minutes == 0
    plan = assessment.plan
    assert plan is not None
    assert plan.anchor == t("2027-02-03T08:00")
    assert plan.anchor_basis == "released_at"


def test_already_released_late_is_late_with_negative_float() -> None:
    """SCI-T028: released Thu 02-04 08:00 against a Wed 02-03 latest release: -1 day,
    arriving Mon 03-01 16:00 after the 08:00 need."""
    subject = item(release_status=ReleaseStatus.RELEASED, released_at=t("2027-02-04T08:00"))
    assessment = assess_long_lead(request(subject, as_of=t("2027-02-10T08:00")))
    assert assessment.classification is ReleaseClassification.LATE
    assert assessment.float_minutes == -DAY
    plan = assessment.plan
    assert plan is not None
    assert plan.projected_on_site == t("2027-03-01T16:00")


def test_delivered_is_judged_by_its_release_instant() -> None:
    subject = item(release_status=ReleaseStatus.DELIVERED, released_at=t("2027-01-20T08:00"))
    assessment = assess_long_lead(request(subject, as_of=t("2027-02-10T08:00")))
    assert assessment.classification is ReleaseClassification.ALREADY_RELEASED_OK
    assert assessment.float_minutes == 10 * DAY  # Jan 20-22, 25-29, Feb 1-2


def test_stale_source_makes_the_receipt_conditional_not_deterministic() -> None:
    """SCI-T028: fabrication stated 2026-11-02, 63 days before as_of, bound 30 days."""
    subject = item(
        components=replaced(K.FABRICATION, component(K.FABRICATION, "10", as_of="2026-11-02T08:00"))
    )
    assessment = assess_long_lead(request(subject))
    assert assessment.receipt.status is CalculationStatus.CONDITIONAL
    assert not assessment.deterministic
    assert [(gap.code, gap.subject) for gap in assessment.receipt.gaps] == [
        ("stale_source", "synthetic_fixture:fabrication@v1")
    ]
    assert assessment.classification is ReleaseClassification.ON_TRACK
    assert latest(assessment)[Milestone.RELEASE] == t("2027-02-03T08:00")


def test_freshness_bound_is_inclusive() -> None:
    """A source exactly `bound` minutes old is fresh; one minute older is stale."""
    old = "2026-12-05T08:00"  # 30 days before as_of
    subject = item(components=replaced(K.SHIPPING, component(K.SHIPPING, "2", as_of=old)))
    bound = 30 * 24 * 60
    assert assess_long_lead(request(subject, freshness_bound_minutes=bound)).deterministic
    assert not assess_long_lead(request(subject, freshness_bound_minutes=bound - 1)).deterministic


def test_corroborating_statements_in_different_units_agree() -> None:
    """10 working days and 4800 working minutes are one fabrication duration."""
    subject = item(
        components=replaced(
            K.FABRICATION,
            component(K.FABRICATION, "10", source="po"),
            component(K.FABRICATION, "4800", unit=DurationUnit.WORKING_MINUTES, source="shop"),
        )
    )
    assessment = assess_long_lead(request(subject))
    assert assessment.classification is ReleaseClassification.ON_TRACK
    assert latest(assessment)[Milestone.RELEASE] == t("2027-02-03T08:00")


def test_input_reordering_gives_an_identical_digest() -> None:
    """SCI-T028: components and calendars in any order give the same receipt and digest."""
    forward = item()
    backward = item(components=tuple(reversed(forward.components)))
    other = ScenarioCalendar("other", (WORKDAY,) * 7)
    one = assess_long_lead(request(forward, calendars=(STD, other)))
    two = assess_long_lead(request(backward, calendars=(other, STD)))
    assert one.receipt.digest == two.receipt.digest
    assert one.digest == two.digest
    assert one == two


def test_a_one_minute_change_and_a_source_as_of_change_both_change_the_digest() -> None:
    base = assess_long_lead(request())
    longer = item(
        components=replaced(
            K.SHIPPING,
            component(K.SHIPPING, "961", unit=DurationUnit.WORKING_MINUTES),
        )
    )
    restated = item(need_source=stamp("need", "2027-01-03T08:00"))
    assert assess_long_lead(request(longer)).digest != base.digest
    assert assess_long_lead(request(restated)).digest != base.digest


# --- adverse: explicit abstention, never a guess -------------------------------------------


def test_missing_component_abstains() -> None:
    """SCI-T028: no shipping statement is a missing input, not zero."""
    assessment = assess_long_lead(request(item(components=without(K.SHIPPING))))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(AbstainCode.COMPONENT_MISSING, "shipping")]
    refusal = assessment.receipt.refusal
    assert refusal is not None
    assert refusal.reason is RefusalReason.DURATION_MISSING
    assert assessment.receipt.status is CalculationStatus.UNSUPPORTED


def test_conflicting_component_sources_abstain_naming_the_conflict() -> None:
    """SCI-T028: the PO says 10 fabrication days, the shop says 12: no pick."""
    subject = item(
        components=replaced(
            K.FABRICATION,
            component(K.FABRICATION, "10", source="po"),
            component(K.FABRICATION, "12", source="shop"),
        )
    )
    assessment = assess_long_lead(request(subject))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [
        (
            AbstainCode.COMPONENT_CONFLICT,
            "fabrication:synthetic_fixture:po@v1=4800;synthetic_fixture:shop@v1=5760",
        )
    ]
    refusal = assessment.receipt.refusal
    assert refusal is not None
    assert refusal.reason is RefusalReason.DURATION_CONFLICT


def test_two_calendars_abstain() -> None:
    """SCI-T028: shipping stated on a carrier calendar while the item plans on `std`."""
    subject = item(
        components=replaced(K.SHIPPING, component(K.SHIPPING, "2", calendar_id="carrier"))
    )
    assessment = assess_long_lead(
        request(subject, calendars=(STD, ScenarioCalendar("carrier", (WORKDAY,) * 7)))
    )
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(AbstainCode.TWO_CALENDARS, "shipping:carrier!=std")]


def test_two_definitions_of_the_item_calendar_abstain() -> None:
    assessment = assess_long_lead(request(calendars=(STD, STD_HOLIDAY)))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(AbstainCode.CALENDAR_CONFLICT, "std")]


def test_missing_calendar_and_authority_abstain_together() -> None:
    other = ScenarioCalendar("other", (WORKDAY,) * 5 + ((), ()))
    assessment = assess_long_lead(request(calendars=(other,), authority=None))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [
        (AbstainCode.AUTHORITY_MISSING, "ahu-1"),
        (AbstainCode.CALENDAR_MISSING, "std"),
    ]


def test_days_without_a_declared_working_day_length_abstain() -> None:
    assessment = assess_long_lead(request(minutes_per_working_day=None))
    assert_abstains_without_numbers(assessment)
    assert {code for code, _ in codes(assessment)} == {AbstainCode.DURATION_UNCONVERTIBLE}
    assert len(assessment.abstentions) == len(CHAIN_ORDER)


def test_lead_longer_than_the_horizon_is_not_reportable() -> None:
    """SCI-T028: an 18-day chain due 2000-01-20 would start before the axis (2000-01-01)."""
    start = "2000-01-03T08:00"
    subject = item(
        need_by=t("2000-01-20T08:00"),
        need_source=stamp("need", start),
        components=tuple(component(k, d, as_of=start) for k, d in BASE_DAYS.items()),
    )
    assessment = assess_long_lead(request(subject, as_of=t(start)))
    assert_abstains_without_numbers(assessment)
    assert assessment.receipt.status is CalculationStatus.NOT_REPORTABLE
    assert codes(assessment) == [(AbstainCode.PLAN_REFUSED, "horizon_exceeded")]


def test_unknown_release_status_is_never_treated_as_released() -> None:
    """SCI-T028: the latest dates stand (they do not depend on status); no float, no class."""
    assessment = assess_long_lead(request(item(release_status=ReleaseStatus.UNKNOWN)))
    assert assessment.classification is ReleaseClassification.INDETERMINATE
    assert codes(assessment) == [(AbstainCode.RELEASE_STATUS_UNKNOWN, "ahu-1")]
    assert assessment.float_minutes is None
    plan = assessment.plan
    assert plan is not None
    assert plan.projected_on_site is None
    assert plan.anchor is None
    assert latest(assessment)[Milestone.RELEASE] == t("2027-02-03T08:00")


def test_unknown_status_with_a_released_at_is_still_not_released_ok() -> None:
    subject = item(release_status=ReleaseStatus.UNKNOWN, released_at=t("2027-01-05T08:00"))
    assessment = assess_long_lead(request(subject))
    assert assessment.classification is ReleaseClassification.INDETERMINATE


def test_release_status_contradicted_by_its_dates_abstains() -> None:
    cases = {
        "released_at_missing": item(release_status=ReleaseStatus.RELEASED),
        "released_at_without_release": item(released_at=t("2027-01-04T08:00")),
    }
    for subject_code, subject in cases.items():
        assessment = assess_long_lead(request(subject))
        assert_abstains_without_numbers(assessment)
        assert codes(assessment) == [(AbstainCode.RELEASE_STATUS_CONTRADICTION, subject_code)]
    future = item(release_status=ReleaseStatus.RELEASED, released_at=t("2027-01-05T08:00"))
    assessment = assess_long_lead(request(future))
    assert codes(assessment) == [(AbstainCode.RELEASE_STATUS_CONTRADICTION, "released_after_as_of")]


def test_a_source_stated_after_the_evaluation_instant_abstains() -> None:
    subject = item(need_source=stamp("need", "2027-01-05T08:00"))
    assessment = assess_long_lead(request(subject))
    assert_abstains_without_numbers(assessment)
    assert codes(assessment) == [(AbstainCode.SOURCE_AFTER_AS_OF, "synthetic_fixture:need@v1")]


def test_every_abstention_is_collected_in_a_fixed_order() -> None:
    subject = item(
        components=without(K.SHIPPING),
        release_status=ReleaseStatus.RELEASED,
    )
    assessment = assess_long_lead(request(subject, authority=None))
    assert codes(assessment) == [
        (AbstainCode.AUTHORITY_MISSING, "ahu-1"),
        (AbstainCode.COMPONENT_MISSING, "shipping"),
        (AbstainCode.RELEASE_STATUS_CONTRADICTION, "released_at_missing"),
    ]
    refusal = assessment.receipt.refusal
    assert refusal is not None
    assert refusal.reason is RefusalReason.AUTHORITY_MISSING
    assert refusal.detail == (
        "authority_missing:ahu-1",
        "component_missing:shipping",
        "release_status_contradiction:released_at_missing",
    )


def test_scenario_authority_is_conditional() -> None:
    assessment = assess_long_lead(request(authority=AuthorityClass.SCENARIO))
    assert assessment.receipt.status is CalculationStatus.CONDITIONAL
    assert "scenario_authority" in assessment.receipt.assumptions


def test_negative_policy_values_are_refused_at_construction() -> None:
    for name in ("at_risk_threshold_minutes", "freshness_bound_minutes", "as_of"):
        with pytest.raises(ValueError, match=name):
            request(None, **{name: -1})


def test_abstentions_are_ordered_by_code_not_by_discovery() -> None:
    """Preparation (in days, no declared day length) is found before the missing review,
    but `component_missing` sorts first and names the refusal."""
    in_minutes = tuple(
        component(k, str(int(d) * DAY), unit=DurationUnit.WORKING_MINUTES)
        for k, d in BASE_DAYS.items()
        if k not in (K.SUBMITTAL_PREPARATION, K.SUBMITTAL_REVIEW)
    )
    subject = item(components=(component(K.SUBMITTAL_PREPARATION, "2"), *in_minutes))
    assessment = assess_long_lead(request(subject, minutes_per_working_day=None))
    assert codes(assessment) == [
        (AbstainCode.COMPONENT_MISSING, "submittal_review"),
        (
            AbstainCode.DURATION_UNCONVERTIBLE,
            "submittal_preparation:synthetic_fixture:submittal_preparation@v1",
        ),
    ]
    refusal = assessment.receipt.refusal
    assert refusal is not None
    assert refusal.reason is RefusalReason.DURATION_MISSING

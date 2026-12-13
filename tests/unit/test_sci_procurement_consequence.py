"""SCI-WP05 slice 1: the typed consequence of a long-lead release slip (SCI-T028).

Same synthetic item and hand oracles as `test_sci_procurement_release.py`:
calendar `std` Monday-Friday 08:00-16:00 (480 minutes a day, declared), an
18-working-day chain (2+3+10+2+1) needed on site Mon 2027-03-01 08:00, latest
release Wed 02-03 08:00. Releasing at as_of Mon 01-04 08:00 puts the item on
site Wed 01-27 16:00 with 22 days of float.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Final

from my_pa.domain.schedule.scenario.model import CalendarException, ScenarioCalendar, parse_instant
from my_pa.domain.sci.receipt import (
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    Duration,
    DurationUnit,
    InputRef,
    RefusalReason,
)
from my_pa.domain.sci_procurement.consequence import SlipConsequence, release_slip_consequence
from my_pa.domain.sci_procurement.facts import (
    ApprovalStatus,
    LeadComponent,
    LeadComponentKind,
    LongLeadItem,
    ReleaseStatus,
    SourceStamp,
)
from my_pa.domain.sci_procurement.release import (
    LongLeadRequest,
    Milestone,
    ReleaseClassification,
)

WORKDAY: Final = ((480, 960),)
STD: Final = ScenarioCalendar("std", (WORKDAY,) * 5 + ((), ()))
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


def stamp(name: str) -> SourceStamp:
    return SourceStamp(InputRef("synthetic_fixture", name, "v1"), t(AS_OF))


def components(unit: DurationUnit = DurationUnit.WORKING_DAYS) -> tuple[LeadComponent, ...]:
    scale = 1 if unit is DurationUnit.WORKING_DAYS else DAY
    return tuple(
        LeadComponent(kind, Duration(Decimal(days) * scale, unit), stamp(kind.value))
        for kind, days in BASE_DAYS.items()
    )


def item(**changes: object) -> LongLeadItem:
    base = LongLeadItem(
        item_key="ahu-1",
        need_by=t("2027-03-01T08:00"),
        need_source=stamp("need"),
        components=components(),
        release_status=ReleaseStatus.NOT_RELEASED,
        approval_status=ApprovalStatus.UNDER_REVIEW,
        calendar_id="std",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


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


def result(receipt: CalculationReceipt[SlipConsequence]) -> SlipConsequence:
    assert receipt.result is not None, receipt.refusal
    return receipt.result


def test_a_three_day_slip_moves_every_downstream_date_and_consumes_float() -> None:
    """SCI-T028: release Mon 01-04 -> Thu 01-07; on site Wed 01-27 16:00 -> Mon 02-01 16:00
    (3 working days, 5 calendar days across a weekend); float 22 -> 19 days."""
    receipt = release_slip_consequence(request(), 3)
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert receipt.assumptions[0].startswith("hypothetical release slip of 3 business days")
    consequence = result(receipt)
    release = consequence.moved_of(Milestone.RELEASE)
    assert (release.before, release.after) == (t("2027-01-04T08:00"), t("2027-01-07T08:00"))
    on_site = consequence.moved_of(Milestone.NEED)
    assert (on_site.before, on_site.after) == (t("2027-01-27T16:00"), t("2027-02-01T16:00"))
    assert on_site.delta_calendar_minutes == 5 * 24 * 60
    fabrication = consequence.moved_of(Milestone.FABRICATION_START)
    assert (fabrication.before, fabrication.after) == (
        t("2027-01-11T08:00"),
        t("2027-01-14T08:00"),
    )
    assert consequence.float_before == 22 * DAY
    assert consequence.float_after == 19 * DAY
    assert consequence.on_site_delta_working_minutes == 3 * DAY
    assert consequence.need_missed_by_working_minutes == 0
    assert consequence.classification_after is ReleaseClassification.ON_TRACK


def test_a_slip_past_the_float_misses_the_need_date_by_the_excess() -> None:
    """SCI-T028: from Wed 01-27 (5 days float) a 6-day slip misses the need by one day."""
    consequence = result(release_slip_consequence(request(as_of=t("2027-01-27T08:00")), 6))
    assert consequence.float_before == 5 * DAY
    assert consequence.float_after == -DAY
    assert consequence.need_missed_by_working_minutes == DAY
    assert consequence.classification_before is ReleaseClassification.ON_TRACK
    assert consequence.classification_after is ReleaseClassification.LATE
    on_site = consequence.moved_of(Milestone.NEED)
    assert on_site.after == t("2027-03-01T16:00")  # 18 days from Fri 02-04 08:00


def test_a_zero_slip_moves_nothing() -> None:
    consequence = result(release_slip_consequence(request(), 0))
    assert all(item.delta_calendar_minutes == 0 for item in consequence.moved)
    assert consequence.on_site_delta_working_minutes == 0


def test_a_slip_across_a_holiday_counts_business_days() -> None:
    """Fri 02-12 + 1 business day with Mon 02-15 a holiday is Tue 02-16 (4 calendar days)."""
    subject = item(need_by=t("2027-04-01T08:00"))
    receipt = release_slip_consequence(
        request(subject, calendars=(STD_HOLIDAY,), as_of=t("2027-02-12T08:00")), 1
    )
    consequence = result(receipt)
    release = consequence.moved_of(Milestone.RELEASE)
    assert release.after == t("2027-02-16T08:00")
    assert release.delta_calendar_minutes == 4 * 24 * 60
    assert consequence.on_site_delta_working_minutes == DAY


def test_a_released_item_cannot_slip() -> None:
    subject = item(release_status=ReleaseStatus.RELEASED, released_at=t("2027-01-04T08:00"))
    receipt = release_slip_consequence(request(subject), 2)
    assert receipt.result is None
    assert receipt.refusal is not None
    assert receipt.refusal.detail == ("release_status:released",)


def test_an_unknown_release_status_is_refused() -> None:
    receipt = release_slip_consequence(request(item(release_status=ReleaseStatus.UNKNOWN)), 2)
    assert receipt.result is None
    assert receipt.refusal is not None
    assert receipt.refusal.detail == ("release_status:unknown",)


def test_an_abstaining_assessment_refuses_with_its_own_refusal() -> None:
    subject = item(components=components()[:-1])  # no inspection
    receipt = release_slip_consequence(request(subject), 2)
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.DURATION_MISSING


def test_business_days_need_a_declared_working_day_length() -> None:
    subject = item(components=components(DurationUnit.WORKING_MINUTES))
    receipt = release_slip_consequence(request(subject, minutes_per_working_day=None), 2)
    assert receipt.refusal is not None
    assert receipt.refusal.reason is RefusalReason.DURATION_UNIT_UNCONVERTIBLE


def test_a_negative_or_non_integer_slip_is_refused() -> None:
    for slip in (-1, True, 1001):
        receipt = release_slip_consequence(request(), slip)
        assert receipt.refusal is not None, slip
        assert receipt.refusal.detail == ("slip_business_days",)


def test_the_consequence_is_deterministic() -> None:
    one = release_slip_consequence(request(), 4)
    two = release_slip_consequence(request(item(components=components()[::-1])), 4)
    assert one.digest == two.digest
    assert one.digest != release_slip_consequence(request(), 5).digest

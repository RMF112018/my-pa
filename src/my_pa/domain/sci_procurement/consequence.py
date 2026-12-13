"""SCI-R028 (UC01): the typed consequence of a release slip, in memory.

`release_slip_consequence` answers "if this item's release slips by N business
days, which downstream dates move, and by how much?" as typed data. It is a
hypothetical, so its receipt is always `CONDITIONAL`.

The baseline is the item released at the evaluation instant (`as_of`, its
earliest possible release). The slipped release is the WP04 forward calendar
offset of N working days from that instant on the item calendar, at the
caller's declared working-day length (no default length; without one the
receipt is `UNSUPPORTED`). Both releases are planned by the same WP04
`backplan` of the lead chain (`chain_backplan`), so each milestone's earliest
date, the projected on-site date and the float come from the unchanged CPM
engine, never from local date arithmetic.

It refuses (numberless) when the assessment abstains, when the release status
is `unknown`, and when the item is already released or delivered (a release
that happened cannot slip).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from my_pa.domain.schedule.scenario.model import format_instant
from my_pa.domain.sci.planning import (
    BackplanResult,
    CalendarOffsetRequest,
    Direction,
    offset_on_calendar,
)
from my_pa.domain.sci.receipt import (
    AnalyticalClass,
    CalculationReceipt,
    Duration,
    DurationUnit,
    Refusal,
    RefusalReason,
    calendar_identity,
    refused_receipt,
    reportable_receipt,
)
from my_pa.domain.sci_procurement.facts import ReleaseStatus
from my_pa.domain.sci_procurement.release import (
    LongLeadRequest,
    Milestone,
    ReleaseClassification,
    assess_long_lead,
    chain_backplan,
    classify_release,
    milestone_dates,
)

__all__ = [
    "SLIP_METHOD",
    "SLIP_METHOD_VERSION",
    "MovedDate",
    "SlipConsequence",
    "release_slip_consequence",
]

SLIP_METHOD: Final = "sci.long_lead_release_slip"
SLIP_METHOD_VERSION: Final = "sci-long-lead-release-slip-v1"
MAX_SLIP_BUSINESS_DAYS: Final = 1000


@dataclass(frozen=True, slots=True)
class MovedDate:
    """One projected (earliest) milestone date before and after the slip."""

    milestone: Milestone
    before: int
    after: int

    @property
    def delta_calendar_minutes(self) -> int:
        return self.after - self.before

    def canonical(self) -> dict[str, object]:
        return {
            "milestone": self.milestone.value,
            "before": format_instant(self.before),
            "after": format_instant(self.after),
            "delta_calendar_minutes": self.delta_calendar_minutes,
        }


@dataclass(frozen=True, slots=True)
class SlipConsequence:
    """What a slip of `slip_business_days` does downstream.

    `on_site_delta_working_minutes` is the float consumed (before minus after,
    working minutes on the item calendar). `need_missed_by_working_minutes` is
    `0` while the need date still holds.
    """

    item_key: str
    slip_business_days: int
    minutes_per_working_day: int
    need_by: int
    moved: tuple[MovedDate, ...]
    float_before: int
    float_after: int
    on_site_delta_working_minutes: int
    need_missed_by_working_minutes: int
    classification_before: ReleaseClassification
    classification_after: ReleaseClassification
    backplan_digests: tuple[str, str]

    def moved_of(self, milestone: Milestone) -> MovedDate:
        return next(item for item in self.moved if item.milestone is milestone)

    def canonical(self) -> dict[str, object]:
        return {
            "item_key": self.item_key,
            "slip_business_days": self.slip_business_days,
            "minutes_per_working_day": self.minutes_per_working_day,
            "need_by": format_instant(self.need_by),
            "moved": [item.canonical() for item in self.moved],
            "float_before": self.float_before,
            "float_after": self.float_after,
            "on_site_delta_working_minutes": self.on_site_delta_working_minutes,
            "need_missed_by_working_minutes": self.need_missed_by_working_minutes,
            "classification_before": self.classification_before.value,
            "classification_after": self.classification_after.value,
            "backplan_digests": list(self.backplan_digests),
        }


def _earliest(result: BackplanResult) -> dict[Milestone, int]:
    return {
        milestone: step.earliest_finish if finish else step.earliest_start
        for milestone, step, finish in milestone_dates(result)
    }


def release_slip_consequence(
    request: LongLeadRequest, slip_business_days: int
) -> CalculationReceipt[SlipConsequence]:
    """Downstream dates before and after a release slip of N business days."""
    assessment = assess_long_lead(request)
    base = assessment.receipt
    item = request.item

    def refused(refusal: Refusal) -> CalculationReceipt[SlipConsequence]:
        return refused_receipt(
            method=SLIP_METHOD,
            method_version=SLIP_METHOD_VERSION,
            authority=request.authority,
            as_of=request.as_of,
            inputs=base.inputs,
            calendars=base.calendars,
            engine_version=base.engine_version,
            refusal=refusal,
        )

    if type(slip_business_days) is not int or not 0 <= slip_business_days <= MAX_SLIP_BUSINESS_DAYS:
        return refused(Refusal(RefusalReason.CONTENT_INVALID, ("slip_business_days",)))
    if base.refusal is not None:
        return refused(base.refusal)
    if item.release_status is not ReleaseStatus.NOT_RELEASED:
        return refused(
            Refusal(RefusalReason.CONTENT_INVALID, (f"release_status:{item.release_status.value}",))
        )
    calendar = next(entry for entry in request.calendars if entry.key == item.calendar_id)
    per_day = request.minutes_per_working_day
    shifted = offset_on_calendar(
        CalendarOffsetRequest(
            origin=request.as_of,
            duration=Duration(Decimal(slip_business_days), DurationUnit.WORKING_DAYS),
            direction=Direction.FORWARD,
            calendar=calendar,
            authority=request.authority,
            minutes_per_working_day=per_day,
        )
    )
    if shifted.refusal is not None or shifted.result is None:
        return refused(shifted.refusal or Refusal(RefusalReason.ENGINE_REJECTED))
    before = chain_backplan(request, request.as_of)
    after = chain_backplan(request, shifted.result.instant)
    for plan in (before, after):
        if plan.refusal is not None:
            return refused(plan.refusal)
    if (
        before.result is None
        or after.result is None
        or before.result.window_minutes is None
        or after.result.window_minutes is None
        or request.authority is None
        or per_day is None
    ):
        raise AssertionError("a computed chain plan has a window; the authority was checked")
    early_before, early_after = _earliest(before.result), _earliest(after.result)
    float_before, float_after = before.result.window_minutes, after.result.window_minutes
    threshold = request.at_risk_threshold_minutes
    consequence = SlipConsequence(
        item_key=item.item_key,
        slip_business_days=slip_business_days,
        minutes_per_working_day=per_day,
        need_by=item.need_by,
        moved=tuple(
            MovedDate(milestone, early_before[milestone], early_after[milestone])
            for milestone in early_before
        ),
        float_before=float_before,
        float_after=float_after,
        on_site_delta_working_minutes=float_before - float_after,
        need_missed_by_working_minutes=max(0, -float_after),
        classification_before=classify_release(ReleaseStatus.NOT_RELEASED, float_before, threshold),
        classification_after=classify_release(ReleaseStatus.NOT_RELEASED, float_after, threshold),
        backplan_digests=(before.digest, after.digest),
    )
    assumption = (
        f"hypothetical release slip of {slip_business_days} business days "
        f"at {per_day} working minutes each from {format_instant(request.as_of)}"
    )
    return reportable_receipt(
        method=SLIP_METHOD,
        method_version=SLIP_METHOD_VERSION,
        analytical_class=AnalyticalClass.DETERMINISTIC_CONDITIONAL,
        authority=request.authority,
        as_of=request.as_of,
        inputs=base.inputs,
        calendars=(calendar_identity(calendar),),
        engine_version=before.engine_version,
        assumptions=(assumption, *base.assumptions),
        gaps=base.gaps,
        result=consequence,
    )

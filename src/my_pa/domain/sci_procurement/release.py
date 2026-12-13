"""SCI-R028 (UC01): latest responsible release of one long-lead item, with a receipt.

`assess_long_lead` backward-plans the item's lead chain from its need
(required-on-site) instant on the item's calendar. It does not do its own
calendar arithmetic: the chain (submittal preparation, submittal review,
fabrication, shipping, inspection, then a zero-duration need milestone) is
handed to the SCI-WP04 `backplan`, which compiles it to an in-memory
`ScenarioContent` and runs the unchanged CPM engine with `must_finish_by`
set to the need instant. From that plan it reads:

* the latest responsible dates: release (latest start of submittal
  preparation), submittal (latest start of review), decision (latest finish
  of review), fabrication start, ship, delivery (latest start of inspection)
  and the need instant itself;
* the float: the plan's controlling total float in working minutes on the
  item calendar, measured from the anchor. The anchor is the evaluation
  `as_of` for an item not yet released, and the stated `released_at` for a
  released or delivered one;
* the classification: `on_track`, `at_risk` (float below the caller's
  threshold), `late` (negative float: the latest release has passed and the
  item is not released, or it was released after it),
  `already_released_ok`, or `indeterminate`.

`indeterminate` is an explicit abstention with typed reasons, never a guess.
Missing or contradicting inputs (no authority, no calendar, two calendars,
a missing component, two sources that disagree on a component, an
unconvertible unit, a release status contradicted by its own dates, a source
stated after the evaluation instant) give a numberless `UNSUPPORTED` receipt.
An `unknown` release status keeps the exact latest dates (they do not depend
on the status) but claims no float and no classification: it is never
treated as released.

A source older than the caller's freshness bound is a coverage gap: the
receipt is `CONDITIONAL`, never `EXACT`, and names the stale source.
"""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.canonical import canonical_json_bytes
from my_pa.domain.schedule.scenario.model import ScenarioCalendar, format_instant
from my_pa.domain.sci.planning import (
    BackplanLink,
    BackplanRequest,
    BackplanResult,
    BackplanStep,
    BackplanStepResult,
    StepKind,
    backplan,
)
from my_pa.domain.sci.receipt import (
    AnalyticalClass,
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    CoverageGap,
    Duration,
    InputRef,
    Refusal,
    RefusalReason,
    calendar_identity,
    duration_minutes,
    refused_receipt,
    reportable_receipt,
)
from my_pa.domain.sci_procurement.facts import (
    CHAIN_ORDER,
    LeadComponent,
    LeadComponentKind,
    LongLeadItem,
    ReleaseStatus,
    SourceStamp,
)

__all__ = [
    "ASSESSMENT_DIGEST_PREFIX",
    "RELEASE_METHOD",
    "RELEASE_METHOD_VERSION",
    "AbstainCode",
    "Abstention",
    "LatestDate",
    "LongLeadAssessment",
    "LongLeadPlan",
    "LongLeadRequest",
    "Milestone",
    "ReleaseClassification",
    "assess_long_lead",
    "chain_backplan",
    "classify_release",
    "milestone_dates",
]

RELEASE_METHOD: Final = "sci.long_lead_release"
RELEASE_METHOD_VERSION: Final = "sci-long-lead-release-v1"
ASSESSMENT_DIGEST_PREFIX: Final = b"sci-long-lead-assessment-v1\n"
NEED_STEP: Final = "x:need"
_SUBJECT_LIMIT: Final = 256


class ReleaseClassification(StrEnum):
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    LATE = "late"
    ALREADY_RELEASED_OK = "already_released_ok"
    INDETERMINATE = "indeterminate"


class AbstainCode(StrEnum):
    AUTHORITY_MISSING = "authority_missing"
    CALENDAR_MISSING = "calendar_missing"
    CALENDAR_CONFLICT = "calendar_conflict"
    TWO_CALENDARS = "two_calendars"
    COMPONENT_MISSING = "component_missing"
    COMPONENT_CONFLICT = "component_conflict"
    DURATION_UNCONVERTIBLE = "duration_unconvertible"
    RELEASE_STATUS_CONTRADICTION = "release_status_contradiction"
    SOURCE_AFTER_AS_OF = "source_after_as_of"
    RELEASE_STATUS_UNKNOWN = "release_status_unknown"
    PLAN_REFUSED = "plan_refused"


#: The WP04 refusal each pre-plan abstention is reported under.
_REFUSAL_FOR: Final[dict[AbstainCode, RefusalReason]] = {
    AbstainCode.AUTHORITY_MISSING: RefusalReason.AUTHORITY_MISSING,
    AbstainCode.CALENDAR_MISSING: RefusalReason.CALENDAR_MISSING,
    AbstainCode.CALENDAR_CONFLICT: RefusalReason.CALENDAR_CONFLICT,
    AbstainCode.TWO_CALENDARS: RefusalReason.CALENDAR_CONFLICT,
    AbstainCode.COMPONENT_MISSING: RefusalReason.DURATION_MISSING,
    AbstainCode.COMPONENT_CONFLICT: RefusalReason.DURATION_CONFLICT,
    AbstainCode.DURATION_UNCONVERTIBLE: RefusalReason.DURATION_UNIT_UNCONVERTIBLE,
    AbstainCode.RELEASE_STATUS_CONTRADICTION: RefusalReason.CONTENT_INVALID,
    AbstainCode.SOURCE_AFTER_AS_OF: RefusalReason.CONTENT_INVALID,
}


@dataclass(frozen=True, slots=True)
class Abstention:
    code: AbstainCode
    subject: str

    def canonical(self) -> dict[str, object]:
        return {"code": self.code.value, "subject": self.subject}

    def sort_key(self) -> tuple[int, str]:
        return (list(AbstainCode).index(self.code), self.subject)


class Milestone(StrEnum):
    RELEASE = "release"
    SUBMITTAL = "submittal"
    DECISION = "decision"
    FABRICATION_START = "fabrication_start"
    SHIP = "ship"
    DELIVERY = "delivery"
    NEED = "need"


@dataclass(frozen=True, slots=True)
class LatestDate:
    milestone: Milestone
    instant: int

    def canonical(self) -> dict[str, object]:
        return {"milestone": self.milestone.value, "instant": format_instant(self.instant)}


@dataclass(frozen=True, slots=True)
class LongLeadRequest:
    """One evaluation. `as_of` is the evaluation instant (never read from a clock).

    `at_risk_threshold_minutes` and `freshness_bound_minutes` are the caller's
    policy: float below the threshold is `at_risk`; a source stated more than
    the bound (elapsed minutes) before `as_of` is stale.
    """

    item: LongLeadItem
    as_of: int
    calendars: tuple[ScenarioCalendar, ...]
    authority: AuthorityClass | None
    at_risk_threshold_minutes: int
    freshness_bound_minutes: int
    minutes_per_working_day: int | None = None

    def __post_init__(self) -> None:
        for name in ("as_of", "at_risk_threshold_minutes", "freshness_bound_minutes"):
            value: object = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} is a non-negative integer")


@dataclass(frozen=True, slots=True)
class LongLeadPlan:
    """The typed result. A `None` float or projection means "not claimed"."""

    item_key: str
    classification: ReleaseClassification
    release_status: str
    approval_status: str
    need_by: int
    anchor: int | None
    anchor_basis: str | None
    latest: tuple[LatestDate, ...]
    projected_on_site: int | None
    float_minutes: int | None
    at_risk_threshold_minutes: int
    freshness_bound_minutes: int
    abstentions: tuple[Abstention, ...]
    sources: tuple[SourceStamp, ...]
    backplan_digest: str

    def latest_of(self, milestone: Milestone) -> int:
        return next(item.instant for item in self.latest if item.milestone is milestone)

    def canonical(self) -> dict[str, object]:
        return {
            "item_key": self.item_key,
            "classification": self.classification.value,
            "release_status": self.release_status,
            "approval_status": self.approval_status,
            "need_by": format_instant(self.need_by),
            "anchor": None if self.anchor is None else format_instant(self.anchor),
            "anchor_basis": self.anchor_basis,
            "latest": [item.canonical() for item in self.latest],
            "projected_on_site": (
                None if self.projected_on_site is None else format_instant(self.projected_on_site)
            ),
            "float_minutes": self.float_minutes,
            "at_risk_threshold_minutes": self.at_risk_threshold_minutes,
            "freshness_bound_minutes": self.freshness_bound_minutes,
            "abstentions": [item.canonical() for item in self.abstentions],
            "sources": [item.canonical() for item in self.sources],
            "backplan_digest": self.backplan_digest,
        }


@dataclass(frozen=True, slots=True)
class LongLeadAssessment:
    """The receipt plus the classification and abstentions a caller acts on."""

    item_key: str
    classification: ReleaseClassification
    abstentions: tuple[Abstention, ...]
    receipt: CalculationReceipt[LongLeadPlan]

    @property
    def plan(self) -> LongLeadPlan | None:
        return self.receipt.result

    @property
    def float_minutes(self) -> int | None:
        return None if self.receipt.result is None else self.receipt.result.float_minutes

    @property
    def deterministic(self) -> bool:
        """`True` only for an `EXACT` receipt; `CONDITIONAL` is the other label."""
        return self.receipt.status is CalculationStatus.EXACT

    def canonical(self) -> dict[str, object]:
        return {
            "schema": "sci-long-lead-assessment-v1",
            "item_key": self.item_key,
            "classification": self.classification.value,
            "abstentions": [item.canonical() for item in self.abstentions],
            "receipt": self.receipt.canonical(),
        }

    @property
    def digest(self) -> str:
        return _sha256(ASSESSMENT_DIGEST_PREFIX, self.canonical())


def _sha256(prefix: bytes, document: dict[str, object]) -> str:
    return hashlib.sha256(prefix + canonical_json_bytes(document)).hexdigest()


# --- checks --------------------------------------------------------------------------------


def _bounded(text: str, fallback: str) -> str:
    return text if len(text) <= _SUBJECT_LIMIT else fallback


def _stamp_text(stamp: SourceStamp) -> str:
    ref = stamp.ref
    return f"{ref.family}:{ref.identity}@{ref.version}"


def _item_calendars(request: LongLeadRequest) -> tuple[ScenarioCalendar, ...]:
    return tuple({item: None for item in request.calendars if item.key == request.item.calendar_id})


def _component_minutes(component: LeadComponent, minutes_per_day: int | None) -> int | None:
    return duration_minutes(component.duration, minutes_per_day)


def _abstentions(request: LongLeadRequest) -> list[Abstention]:
    """Every missing or contradicting input, collected (not first-only)."""
    item = request.item
    found: list[Abstention] = []
    if request.authority is None:
        found.append(Abstention(AbstainCode.AUTHORITY_MISSING, item.item_key))
    calendars = _item_calendars(request)
    if not calendars:
        found.append(Abstention(AbstainCode.CALENDAR_MISSING, item.calendar_id))
    elif len(calendars) > 1:
        found.append(Abstention(AbstainCode.CALENDAR_CONFLICT, item.calendar_id))
    for component in item.components:
        if component.calendar_id is not None and component.calendar_id != item.calendar_id:
            found.append(
                Abstention(
                    AbstainCode.TWO_CALENDARS,
                    _bounded(
                        f"{component.kind.value}:{component.calendar_id}!={item.calendar_id}",
                        component.kind.value,
                    ),
                )
            )
    for kind in CHAIN_ORDER:
        statements = [entry for entry in item.components if entry.kind is kind]
        if not statements:
            found.append(Abstention(AbstainCode.COMPONENT_MISSING, kind.value))
            continue
        stated: dict[int, list[str]] = {}
        for entry in statements:
            minutes = _component_minutes(entry, request.minutes_per_working_day)
            if minutes is None:
                found.append(
                    Abstention(
                        AbstainCode.DURATION_UNCONVERTIBLE,
                        _bounded(f"{kind.value}:{_stamp_text(entry.source)}", kind.value),
                    )
                )
                continue
            stated.setdefault(minutes, []).append(_stamp_text(entry.source))
        if len(stated) > 1:
            claims = ";".join(
                f"{','.join(sorted(sources))}={minutes}"
                for minutes, sources in sorted(stated.items())
            )
            found.append(
                Abstention(
                    AbstainCode.COMPONENT_CONFLICT,
                    _bounded(f"{kind.value}:{claims}", f"{kind.value}:{len(statements)}_sources"),
                )
            )
    status, released_at = item.release_status, item.released_at
    if status in (ReleaseStatus.RELEASED, ReleaseStatus.DELIVERED) and released_at is None:
        found.append(Abstention(AbstainCode.RELEASE_STATUS_CONTRADICTION, "released_at_missing"))
    if status is ReleaseStatus.NOT_RELEASED and released_at is not None:
        found.append(
            Abstention(AbstainCode.RELEASE_STATUS_CONTRADICTION, "released_at_without_release")
        )
    if released_at is not None and released_at > request.as_of:
        found.append(Abstention(AbstainCode.RELEASE_STATUS_CONTRADICTION, "released_after_as_of"))
    for stamp in _stamps(item):
        if stamp.as_of > request.as_of:
            found.append(Abstention(AbstainCode.SOURCE_AFTER_AS_OF, _stamp_text(stamp)))
    return sorted(set(found), key=Abstention.sort_key)


def _stamps(item: LongLeadItem) -> tuple[SourceStamp, ...]:
    stamps = {item.need_source: None}
    stamps.update({entry.source: None for entry in item.components})
    return tuple(sorted(stamps, key=lambda stamp: (*stamp.ref.sort_key(), stamp.as_of)))


def _inputs(item: LongLeadItem) -> tuple[InputRef, ...]:
    return tuple(stamp.ref for stamp in _stamps(item))


# --- the plan --------------------------------------------------------------------------------


def _step_key(kind: LeadComponentKind) -> str:
    return f"x:{kind.value}"


def chain_backplan(request: LongLeadRequest, anchor: int) -> CalculationReceipt[BackplanResult]:
    """The WP04 backplan of the lead chain from `anchor` to the need instant.

    Callers run `assess_long_lead` first; this assumes its checks passed.
    """
    item = request.item
    steps = [
        BackplanStep(
            key=_step_key(kind),
            name=kind.value,
            durations=tuple(
                Duration(entry.duration.value, entry.duration.unit, entry.source.ref)
                for entry in item.components
                if entry.kind is kind
            ),
            source=next(entry.source.ref for entry in item.components if entry.kind is kind),
        )
        for kind in CHAIN_ORDER
    ]
    steps.append(BackplanStep(NEED_STEP, "need", StepKind.MILESTONE, source=item.need_source.ref))
    keys = [step.key for step in steps]
    return backplan(
        BackplanRequest(
            required_by=item.need_by,
            as_of=anchor,
            authority=request.authority,
            calendars=_item_calendars(request),
            default_calendar=item.calendar_id,
            steps=tuple(steps),
            links=tuple(BackplanLink(pred, succ) for pred, succ in itertools.pairwise(keys)),
            minutes_per_working_day=request.minutes_per_working_day,
        )
    )


def milestone_dates(
    result: BackplanResult,
) -> tuple[tuple[Milestone, BackplanStepResult, bool], ...]:
    """Each milestone, the chain step it is read from, and whether it is the step's finish."""
    steps = {item.key: item for item in result.steps}
    kind = LeadComponentKind
    return (
        (Milestone.RELEASE, steps[_step_key(kind.SUBMITTAL_PREPARATION)], False),
        (Milestone.SUBMITTAL, steps[_step_key(kind.SUBMITTAL_REVIEW)], False),
        (Milestone.DECISION, steps[_step_key(kind.SUBMITTAL_REVIEW)], True),
        (Milestone.FABRICATION_START, steps[_step_key(kind.FABRICATION)], False),
        (Milestone.SHIP, steps[_step_key(kind.SHIPPING)], False),
        (Milestone.DELIVERY, steps[_step_key(kind.INSPECTION)], False),
        (Milestone.NEED, steps[NEED_STEP], True),
    )


def classify_release(
    status: ReleaseStatus, window: int | None, threshold: int
) -> ReleaseClassification:
    if window is None or status is ReleaseStatus.UNKNOWN:
        return ReleaseClassification.INDETERMINATE
    if status is not ReleaseStatus.NOT_RELEASED:
        return (
            ReleaseClassification.ALREADY_RELEASED_OK if window >= 0 else ReleaseClassification.LATE
        )
    if window < 0:
        return ReleaseClassification.LATE
    if window < threshold:
        return ReleaseClassification.AT_RISK
    return ReleaseClassification.ON_TRACK


def assess_long_lead(request: LongLeadRequest) -> LongLeadAssessment:
    """Latest responsible release, float and classification of one long-lead item."""
    item = request.item
    inputs = _inputs(item)
    calendars = tuple(calendar_identity(entry) for entry in _item_calendars(request))

    def abstain(refusal: Refusal, reasons: list[Abstention]) -> LongLeadAssessment:
        receipt: CalculationReceipt[LongLeadPlan] = refused_receipt(
            method=RELEASE_METHOD,
            method_version=RELEASE_METHOD_VERSION,
            authority=request.authority,
            as_of=request.as_of,
            inputs=inputs,
            calendars=calendars,
            engine_version=None,
            refusal=refusal,
        )
        return LongLeadAssessment(
            item.item_key, ReleaseClassification.INDETERMINATE, tuple(reasons), receipt
        )

    reasons = _abstentions(request)
    if reasons:
        detail = tuple(
            _bounded(f"{entry.code.value}:{entry.subject}", entry.code.value) for entry in reasons
        )
        return abstain(Refusal(_REFUSAL_FOR[reasons[0].code], detail), reasons)
    released = item.release_status in (ReleaseStatus.RELEASED, ReleaseStatus.DELIVERED)
    anchor = item.released_at if released and item.released_at is not None else request.as_of
    plan = chain_backplan(request, anchor)
    if plan.result is None or plan.refusal is not None:
        refusal = plan.refusal or Refusal(RefusalReason.ENGINE_REJECTED)
        return abstain(refusal, [Abstention(AbstainCode.PLAN_REFUSED, refusal.reason.value)])
    result = plan.result
    known = item.release_status is not ReleaseStatus.UNKNOWN
    abstentions: tuple[Abstention, ...] = (
        () if known else (Abstention(AbstainCode.RELEASE_STATUS_UNKNOWN, item.item_key),)
    )
    window = result.window_minutes if known else None
    classification = classify_release(
        item.release_status, window, request.at_risk_threshold_minutes
    )
    latest = tuple(
        LatestDate(milestone, step.latest_finish if finish else step.latest_start)
        for milestone, step, finish in milestone_dates(result)
    )
    stale = [
        CoverageGap("stale_source", _stamp_text(stamp))
        for stamp in _stamps(item)
        if request.as_of - stamp.as_of > request.freshness_bound_minutes
    ]
    need_step = next(step for step in result.steps if step.key == NEED_STEP)
    payload = LongLeadPlan(
        item_key=item.item_key,
        classification=classification,
        release_status=item.release_status.value,
        approval_status=item.approval_status.value,
        need_by=item.need_by,
        anchor=anchor if known else None,
        anchor_basis=("released_at" if released else "as_of") if known else None,
        latest=latest,
        projected_on_site=need_step.earliest_finish if known else None,
        float_minutes=window,
        at_risk_threshold_minutes=request.at_risk_threshold_minutes,
        freshness_bound_minutes=request.freshness_bound_minutes,
        abstentions=abstentions,
        sources=_stamps(item),
        backplan_digest=plan.digest,
    )
    if request.authority is None:  # checked above; narrows the type
        raise AssertionError("authority was checked")
    receipt = reportable_receipt(
        method=RELEASE_METHOD,
        method_version=RELEASE_METHOD_VERSION,
        analytical_class=(
            AnalyticalClass.DETERMINISTIC_CONDITIONAL
            if plan.assumptions
            else AnalyticalClass.DERIVATION
        ),
        authority=request.authority,
        as_of=request.as_of,
        inputs=inputs,
        calendars=calendars,
        engine_version=plan.engine_version,
        assumptions=plan.assumptions,
        gaps=(*plan.gaps, *stale),
        result=payload,
    )
    return LongLeadAssessment(item.item_key, classification, abstentions, receipt)

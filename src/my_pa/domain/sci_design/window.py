"""SCI-R029: response / latest-decision window, verified consequence and bounded options.

`decision_window` answers "by when must this design decision be made so that
the downstream work it confirmedly drives still meets its verified target?"
only when everything it needs is verified:

* a target (instant, versioned source, `source_link` or `human_confirmed`
  provenance) — a candidate target is unverified;
* the decision's calendar, named and supplied exactly once — never defaulted;
* a dependency path from the decision to the target made only of confirmed
  `affects` relations, through downstream steps that each state a sourced
  duration. Candidate (lexical / fuzzy / text-only) relations never extend the
  chain: they give a `candidate_unconfirmed` note, and a target reachable only
  through one is a `dependency_unsupported` abstention with no consequence
  (false-causality abstention). No path is ever inferred from subject, age or
  priority.

The window is the SCI-WP04 `backplan` of that network (decision milestone,
downstream steps, target milestone) with `must_finish_by` the target, so the
latest decision instant, the float and each affected step's latest start come
from the unchanged CPM engine. The response due instant is the WP04
`offset_on_calendar` of the stated response period from the stated `requested`
date; when either is missing it is not computed and the receipt is
`conditional` on that gap.

Every assessment also carries the no-action comparator and a bounded option
list (obtain a specific design clarification or owner decision; a conditional
alternate, resequence or early release with review; mitigate rework; defer),
each with its prerequisites and which of them are unmet. It never approves a
design and never instructs anyone to build.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.scenario.model import ScenarioCalendar, format_instant
from my_pa.domain.sci.planning import (
    BackplanLink,
    BackplanRequest,
    BackplanStep,
    CalendarOffsetRequest,
    Direction,
    StepKind,
    backplan,
    offset_on_calendar,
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
    refused_receipt,
    reportable_receipt,
)
from my_pa.domain.sci_design.facts import (
    CONFIRMED,
    AuthorityRole,
    Binding,
    DateKind,
    DesignInputError,
    DesignItem,
    Provenance,
    Relation,
    RelationKind,
    SourceStamp,
)

__all__ = [
    "DESIGN_AUTHORITY_STATEMENT",
    "WINDOW_METHOD",
    "WINDOW_METHOD_VERSION",
    "AffectedStep",
    "DecisionOption",
    "DecisionTarget",
    "DecisionWindow",
    "DownstreamStep",
    "NoActionComparator",
    "OptionCode",
    "Phase",
    "WindowAbstain",
    "WindowAbstention",
    "WindowAssessment",
    "WindowRequest",
    "decision_window",
]

WINDOW_METHOD: Final = "sci.design_decision_window"
WINDOW_METHOD_VERSION: Final = "sci-design-decision-window-v1"
DESIGN_AUTHORITY_STATEMENT: Final = (
    "no design approval and no instruction to build is given; every option needs "
    "the accountable design or owner authority"
)
_DETAIL_LIMIT: Final = 256


class Phase(StrEnum):
    PROCUREMENT = "procurement"
    FABRICATION = "fabrication"
    INSTALLATION = "installation"
    TESTING = "testing"


class WindowAbstain(StrEnum):
    AUTHORITY_MISSING = "authority_missing"
    TARGET_MISSING = "target_missing"
    TARGET_UNVERIFIED = "target_unverified"
    CALENDAR_MISSING = "calendar_missing"
    CALENDAR_CONFLICT = "calendar_conflict"
    DEPENDENCY_UNSUPPORTED = "dependency_unsupported"
    STEP_MISSING = "step_missing"
    STEP_CONFLICT = "step_conflict"
    SOURCE_AFTER_AS_OF = "source_after_as_of"
    PLAN_REFUSED = "plan_refused"


_REFUSAL_FOR: Final[dict[WindowAbstain, RefusalReason]] = {
    WindowAbstain.AUTHORITY_MISSING: RefusalReason.AUTHORITY_MISSING,
    WindowAbstain.TARGET_MISSING: RefusalReason.REQUIRED_BY_MISSING,
    WindowAbstain.TARGET_UNVERIFIED: RefusalReason.REQUIRED_BY_MISSING,
    WindowAbstain.CALENDAR_MISSING: RefusalReason.CALENDAR_MISSING,
    WindowAbstain.CALENDAR_CONFLICT: RefusalReason.CALENDAR_CONFLICT,
    WindowAbstain.DEPENDENCY_UNSUPPORTED: RefusalReason.PARTIAL_GRAPH,
    WindowAbstain.STEP_MISSING: RefusalReason.DURATION_MISSING,
    WindowAbstain.STEP_CONFLICT: RefusalReason.CONTENT_INVALID,
    WindowAbstain.SOURCE_AFTER_AS_OF: RefusalReason.CONTENT_INVALID,
}


def _bounded(text: str, fallback: str) -> str:
    return text if len(text) <= _DETAIL_LIMIT else fallback


@dataclass(frozen=True, slots=True)
class WindowAbstention:
    code: WindowAbstain
    subject: str

    def canonical(self) -> dict[str, object]:
        return {"code": self.code.value, "subject": self.subject}

    def sort_key(self) -> tuple[int, str]:
        return (list(WindowAbstain).index(self.code), self.subject)


@dataclass(frozen=True, slots=True)
class DownstreamStep:
    """One sourced downstream work step (a node of the dependency network)."""

    key: str
    phase: Phase
    duration: Duration
    source: SourceStamp

    def __post_init__(self) -> None:
        if not isinstance(self.phase, Phase):
            raise DesignInputError("token_unknown", "step.phase")
        if self.duration.value < 0:
            raise DesignInputError("duration_negative", f"step.{self.key}")


@dataclass(frozen=True, slots=True)
class DecisionTarget:
    """The verified applicable target the downstream work must meet."""

    key: str
    instant: int
    source: SourceStamp
    provenance: Provenance

    def __post_init__(self) -> None:
        if type(self.instant) is not int:
            raise DesignInputError("instant_invalid", "target.instant")
        if not isinstance(self.provenance, Provenance):
            raise DesignInputError("token_unknown", "target.provenance")


@dataclass(frozen=True, slots=True)
class WindowRequest:
    """One evaluation. `as_of` is the evaluation instant (never read from a clock).

    `calendar_id` and `minutes_per_working_day` are the caller's verified
    calendar facts; neither has a default. `response_period` is the stated
    contractual response period (its `source` names where it is stated).
    """

    decision: DesignItem
    as_of: int
    authority: AuthorityClass | None
    calendars: tuple[ScenarioCalendar, ...]
    calendar_id: str | None
    minutes_per_working_day: int | None
    target: DecisionTarget | None
    steps: tuple[DownstreamStep, ...]
    relations: tuple[Relation, ...]
    response_period: Duration | None

    def __post_init__(self) -> None:
        if type(self.as_of) is not int or self.as_of < 0:
            raise DesignInputError("integer_invalid", "as_of")


@dataclass(frozen=True, slots=True)
class AffectedStep:
    key: str
    phase: Phase
    latest_start: int
    earliest_start: int

    def canonical(self) -> dict[str, object]:
        return {
            "key": self.key,
            "phase": self.phase.value,
            "latest_start": format_instant(self.latest_start),
            "earliest_start": format_instant(self.earliest_start),
        }


@dataclass(frozen=True, slots=True)
class DecisionWindow:
    """The typed window. `response_due` `None` means "not computed" (a named gap)."""

    decision_key: str
    target_key: str
    target_at: int
    latest_decision: int
    float_minutes: int
    response_due: int | None
    response_after_latest_decision: bool | None
    affected: tuple[AffectedStep, ...]
    path_relations: tuple[str, ...]
    backplan_digest: str

    def canonical(self) -> dict[str, object]:
        due = self.response_due
        return {
            "decision_key": self.decision_key,
            "target_key": self.target_key,
            "target_at": format_instant(self.target_at),
            "latest_decision": format_instant(self.latest_decision),
            "float_minutes": self.float_minutes,
            "response_due": None if due is None else format_instant(due),
            "response_after_latest_decision": self.response_after_latest_decision,
            "affected": [item.canonical() for item in self.affected],
            "path_relations": list(self.path_relations),
            "backplan_digest": self.backplan_digest,
        }


class OptionCode(StrEnum):
    OBTAIN_CLARIFICATION_OR_OWNER_DECISION = "obtain_clarification_or_owner_decision"
    CONDITIONAL_ALTERNATE_RESEQUENCE_OR_EARLY_RELEASE = (
        "conditional_alternate_resequence_or_early_release_with_review"
    )
    MITIGATE_REWORK = "mitigate_rework"
    DEFER = "defer"


@dataclass(frozen=True, slots=True)
class DecisionOption:
    code: OptionCode
    prerequisites: tuple[str, ...]
    unmet: tuple[str, ...]
    requires_authority_review: bool = True

    def canonical(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "prerequisites": list(self.prerequisites),
            "unmet": list(self.unmet),
            "requires_authority_review": self.requires_authority_review,
        }


@dataclass(frozen=True, slots=True)
class NoActionComparator:
    """If nothing is done: the float and how far the target is missed (when computed)."""

    computed: bool
    latest_decision: int | None
    float_minutes: int | None
    target_missed_by_working_minutes: int | None

    def canonical(self) -> dict[str, object]:
        latest = self.latest_decision
        return {
            "computed": self.computed,
            "latest_decision": None if latest is None else format_instant(latest),
            "float_minutes": self.float_minutes,
            "target_missed_by_working_minutes": self.target_missed_by_working_minutes,
        }


@dataclass(frozen=True, slots=True)
class WindowAssessment:
    decision_key: str
    receipt: CalculationReceipt[DecisionWindow]
    abstentions: tuple[WindowAbstention, ...]
    notes: tuple[str, ...]
    no_action: NoActionComparator
    options: tuple[DecisionOption, ...]
    design_approval_given: bool = False
    build_instruction_given: bool = False
    statement: str = DESIGN_AUTHORITY_STATEMENT

    @property
    def window(self) -> DecisionWindow | None:
        return self.receipt.result

    @property
    def deterministic(self) -> bool:
        return self.receipt.status is CalculationStatus.EXACT

    def canonical(self) -> dict[str, object]:
        return {
            "schema": "sci-design-decision-window-v1",
            "decision_key": self.decision_key,
            "receipt": self.receipt.canonical(),
            "abstentions": [item.canonical() for item in self.abstentions],
            "notes": list(self.notes),
            "no_action": self.no_action.canonical(),
            "options": [item.canonical() for item in self.options],
            "design_approval_given": self.design_approval_given,
            "build_instruction_given": self.build_instruction_given,
            "statement": self.statement,
        }


# --- the dependency network ------------------------------------------------------------


def _reach(start: str, edges: dict[str, set[str]]) -> set[str]:
    seen = {start}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for succ in sorted(edges.get(node, ())):
            if succ not in seen:
                seen.add(succ)
                queue.append(succ)
    return seen


def _edges(relations: list[Relation], provenances: frozenset[Provenance]) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {}
    for relation in relations:
        if relation.kind is RelationKind.AFFECTS and relation.provenance in provenances:
            edges.setdefault(relation.from_key, set()).add(relation.to_key)
    return edges


def _reverse(edges: dict[str, set[str]]) -> dict[str, set[str]]:
    back: dict[str, set[str]] = {}
    for pred, succs in edges.items():
        for succ in succs:
            back.setdefault(succ, set()).add(pred)
    return back


def _decision_calendars(request: WindowRequest) -> tuple[ScenarioCalendar, ...]:
    return tuple({item: None for item in request.calendars if item.key == request.calendar_id})


def _options(request: WindowRequest, window: DecisionWindow | None) -> tuple[DecisionOption, ...]:
    def option(code: OptionCode, needs: dict[str, bool]) -> DecisionOption:
        return DecisionOption(
            code, tuple(needs), tuple(name for name, met in needs.items() if not met)
        )

    decision = request.decision
    return (
        option(
            OptionCode.OBTAIN_CLARIFICATION_OR_OWNER_DECISION,
            {
                "accountable_authority_named": decision.authority is not AuthorityRole.UNKNOWN,
                "exact_locator": True,
            },
        ),
        option(
            OptionCode.CONDITIONAL_ALTERNATE_RESEQUENCE_OR_EARLY_RELEASE,
            {"design_authority_review": False, "verified_dependency_chain": window is not None},
        ),
        option(
            OptionCode.MITIGATE_REWORK,
            {"affected_work_identified": window is not None and bool(window.affected)},
        ),
        option(
            OptionCode.DEFER,
            {
                "verified_latest_decision_window": window is not None,
                "positive_float": window is not None and window.float_minutes > 0,
            },
        ),
    )


def _no_action(window: DecisionWindow | None) -> NoActionComparator:
    if window is None:
        return NoActionComparator(False, None, None, None)
    return NoActionComparator(
        True, window.latest_decision, window.float_minutes, max(0, -window.float_minutes)
    )


def decision_window(request: WindowRequest) -> WindowAssessment:
    """The latest-decision window of one design decision, or a named abstention."""
    decision = request.decision
    target = request.target
    relations = sorted(set(request.relations), key=Relation.sort_key)
    notes = sorted(
        {
            f"candidate_unconfirmed:{relation.text()}"
            for relation in relations
            if not relation.confirmed
        }
    )
    stamps: dict[SourceStamp, None] = {decision.source: None}
    stamps.update({step.source: None for step in request.steps})
    if target is not None:
        stamps[target.source] = None
    stamps.update({rel.evidence: None for rel in relations if rel.evidence is not None})
    inputs: tuple[InputRef, ...] = tuple(stamp.ref for stamp in stamps)
    calendars = _decision_calendars(request)
    identities = tuple(calendar_identity(item) for item in calendars)

    found: list[WindowAbstention] = []
    if request.authority is None:
        found.append(WindowAbstention(WindowAbstain.AUTHORITY_MISSING, decision.key))
    if target is None:
        found.append(WindowAbstention(WindowAbstain.TARGET_MISSING, decision.key))
    elif target.provenance not in CONFIRMED:
        found.append(WindowAbstention(WindowAbstain.TARGET_UNVERIFIED, target.key))
    if request.calendar_id is None or not calendars:
        found.append(WindowAbstention(WindowAbstain.CALENDAR_MISSING, request.calendar_id or "-"))
    elif len(calendars) > 1:
        found.append(WindowAbstention(WindowAbstain.CALENDAR_CONFLICT, request.calendar_id))
    for stamp in stamps:
        if stamp.as_of > request.as_of:
            found.append(WindowAbstention(WindowAbstain.SOURCE_AFTER_AS_OF, stamp.text()))
    confirmed = _edges(relations, CONFIRMED)
    steps_by_key: dict[str, list[DownstreamStep]] = {}
    for step in request.steps:
        steps_by_key.setdefault(step.key, []).append(step)
    path_nodes: set[str] = set()
    if target is not None:
        forward = _reach(decision.key, confirmed)
        if target.key not in forward:
            everything = _edges(relations, frozenset(Provenance))
            reason = (
                "candidate_only"
                if target.key in _reach(decision.key, everything)
                else "no_confirmed_path"
            )
            found.append(
                WindowAbstention(
                    WindowAbstain.DEPENDENCY_UNSUPPORTED,
                    _bounded(f"{decision.key}->{target.key}:{reason}", reason),
                )
            )
        else:
            backward = _reach(target.key, _reverse(confirmed))
            path_nodes = (forward & backward) - {decision.key, target.key}
            for node in sorted(path_nodes):
                if node not in steps_by_key:
                    found.append(WindowAbstention(WindowAbstain.STEP_MISSING, node))
                elif len({entry.phase for entry in steps_by_key[node]}) > 1:
                    found.append(WindowAbstention(WindowAbstain.STEP_CONFLICT, node))
    reasons = sorted(set(found), key=WindowAbstention.sort_key)

    def assessment(
        receipt: CalculationReceipt[DecisionWindow],
        abstentions: list[WindowAbstention],
        window: DecisionWindow | None,
    ) -> WindowAssessment:
        return WindowAssessment(
            decision_key=decision.key,
            receipt=receipt,
            abstentions=tuple(abstentions),
            notes=tuple(notes),
            no_action=_no_action(window),
            options=_options(request, window),
        )

    def refused(refusal: Refusal, abstentions: list[WindowAbstention]) -> WindowAssessment:
        receipt: CalculationReceipt[DecisionWindow] = refused_receipt(
            method=WINDOW_METHOD,
            method_version=WINDOW_METHOD_VERSION,
            authority=request.authority,
            as_of=request.as_of,
            inputs=inputs,
            calendars=identities,
            engine_version=None,
            refusal=refusal,
        )
        return assessment(receipt, abstentions, None)

    if reasons:
        detail = tuple(
            _bounded(f"{item.code.value}:{item.subject}", item.code.value) for item in reasons
        )
        return refused(Refusal(_REFUSAL_FOR[reasons[0].code], detail), reasons)
    if target is None or request.authority is None or request.calendar_id is None:
        raise AssertionError("target, authority and calendar were checked")

    # Scenario activity keys are `x:` plus a short token: number the nodes, keep names.
    decision_step, target_step = "x:decision", "x:target"
    numbered = {node: f"x:s{index}" for index, node in enumerate(sorted(path_nodes))}
    numbered[decision.key] = decision_step
    numbered[target.key] = target_step

    def step_key(node: str) -> str:
        return numbered[node]

    plan_steps = [
        BackplanStep(decision_step, "decision", StepKind.MILESTONE, source=decision.source.ref)
    ]
    for node in sorted(path_nodes):
        stated = steps_by_key[node]
        plan_steps.append(
            BackplanStep(
                key=step_key(node),
                name=node,
                durations=tuple(
                    Duration(entry.duration.value, entry.duration.unit, entry.source.ref)
                    for entry in stated
                ),
                source=min((entry.source.ref for entry in stated), key=InputRef.sort_key),
            )
        )
    plan_steps.append(
        BackplanStep(target_step, "target", StepKind.MILESTONE, source=target.source.ref)
    )
    in_plan = path_nodes | {decision.key, target.key}
    links: list[BackplanLink] = []
    path_relations: list[str] = []
    for relation in relations:
        if (
            relation.kind is RelationKind.AFFECTS
            and relation.confirmed
            and relation.from_key in in_plan
            and relation.to_key in in_plan
        ):
            links.append(BackplanLink(step_key(relation.from_key), step_key(relation.to_key)))
            path_relations.append(relation.text())
    plan = backplan(
        BackplanRequest(
            required_by=target.instant,
            as_of=request.as_of,
            authority=request.authority,
            calendars=calendars,
            default_calendar=request.calendar_id,
            steps=tuple(plan_steps),
            links=tuple(links),
            minutes_per_working_day=request.minutes_per_working_day,
        )
    )
    result = plan.result
    if result is None or plan.refusal is not None or result.window_minutes is None:
        refusal = plan.refusal or Refusal(RefusalReason.ENGINE_REJECTED)
        return refused(
            refusal, [WindowAbstention(WindowAbstain.PLAN_REFUSED, refusal.reason.value)]
        )
    float_minutes = result.window_minutes
    by_step = {item.key: item for item in result.steps}
    gaps = list(plan.gaps)
    if not decision.pdi_enrolled:
        gaps.append(CoverageGap("pdi_not_enrolled", decision.key))
    if not decision.current_verified:
        gaps.append(CoverageGap("currentness_unverified", decision.key))
    if decision.binding is Binding.STAGED:
        gaps.append(CoverageGap("staged_not_current", decision.key))
    response_due: int | None = None
    requested = decision.date_of(DateKind.REQUESTED)
    if request.response_period is None:
        gaps.append(CoverageGap("response_due_not_computed", "response_period_missing"))
    elif requested is None:
        gaps.append(CoverageGap("response_due_not_computed", "requested_date_missing"))
    else:
        offset = offset_on_calendar(
            CalendarOffsetRequest(
                origin=requested,
                duration=request.response_period,
                direction=Direction.FORWARD,
                calendar=calendars[0],
                authority=request.authority,
                minutes_per_working_day=request.minutes_per_working_day,
            )
        )
        if offset.result is None:
            reason = offset.refusal.reason.value if offset.refusal else "refused"
            gaps.append(CoverageGap("response_due_not_computed", reason))
        else:
            response_due = offset.result.instant
            gaps.extend(offset.gaps)
            if request.response_period.source is not None:
                inputs = (*inputs, request.response_period.source)
    latest_decision = by_step[decision_step].latest_finish
    window = DecisionWindow(
        decision_key=decision.key,
        target_key=target.key,
        target_at=target.instant,
        latest_decision=latest_decision,
        float_minutes=float_minutes,
        response_due=response_due,
        response_after_latest_decision=(
            None if response_due is None else response_due > latest_decision
        ),
        affected=tuple(
            AffectedStep(
                node,
                steps_by_key[node][0].phase,
                by_step[step_key(node)].latest_start,
                by_step[step_key(node)].earliest_start,
            )
            for node in sorted(path_nodes)
        ),
        path_relations=tuple(path_relations),
        backplan_digest=plan.digest,
    )
    receipt = reportable_receipt(
        method=WINDOW_METHOD,
        method_version=WINDOW_METHOD_VERSION,
        analytical_class=(
            AnalyticalClass.DETERMINISTIC_CONDITIONAL
            if plan.assumptions
            else AnalyticalClass.DERIVATION
        ),
        authority=request.authority,
        as_of=request.as_of,
        inputs=inputs,
        calendars=identities,
        engine_version=plan.engine_version,
        assumptions=plan.assumptions,
        gaps=gaps,
        result=window,
    )
    return assessment(receipt, [], window)

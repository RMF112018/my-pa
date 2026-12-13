"""SCI-R025: calendar-aware forward and backward planning, with receipts.

Two services, both pure and in memory:

* `offset_on_calendar`: one forward (`advance`) or backward (`retreat`) offset
  of an exact duration on one `CompiledCalendar`, with partial-day minutes,
  holidays and non-working exceptions as the calendar defines them.
* `backplan`: the latest start ("must release by") and earliest finish of
  every step of a dependency network that must be done by a required-by
  instant. It is the existing CPM backward pass, not a sum of durations: the
  request is compiled into an in-memory `ScenarioContent` whose
  `must_finish_by` is the required-by instant and run through `run_cpm`, so
  parallel branches, relationship types, lags and their lag calendar,
  constraints (SNET, FNET, SNLT, FNLT, MSO, MFO) and actual progress are the
  engine's own semantics. Nothing is stored.

The services refuse instead of guessing. A missing authority, required-by
instant, calendar, duration or lag calendar is `UNSUPPORTED`; so is a working
day whose length the input did not state, a fractional minute, two calendars
with one key and different definitions, and two source durations for one step
that disagree. A cycle, a dangling or unresolved external dependency, or an
engine rejection is `NOT_REPORTABLE`. An external dependency with a stated
availability instant is modelled as a start-no-earlier-than constraint on its
successor and makes the receipt `CONDITIONAL` on that assumption.

The legacy project-controls business-time helper (Monday-Friday `WORKDAY`
arithmetic) is not used and not changed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.scenario.calendar import (
    CalendarHorizonError,
    advance,
    compile_calendar,
    retreat,
)
from my_pa.domain.schedule.scenario.cpm import (
    CpmIssueCode,
    CpmResult,
    CpmStatus,
    run_cpm,
)
from my_pa.domain.schedule.scenario.model import (
    MAX_CRITICAL_FLOAT_THRESHOLD_MINUTES,
    ActivityConstraint,
    ActivityKind,
    ActivityProgress,
    ConstraintType,
    LagCalendar,
    LagCalendarSetting,
    ProgressPolicy,
    RelationshipType,
    ScenarioActivity,
    ScenarioCalendar,
    ScenarioContent,
    ScenarioRelationship,
    ScenarioSettings,
    content_problem,
    format_instant,
)
from my_pa.domain.sci.receipt import (
    AnalyticalClass,
    AuthorityClass,
    CalculationReceipt,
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

__all__ = [
    "BACKPLAN_METHOD",
    "BACKPLAN_METHOD_VERSION",
    "OFFSET_METHOD",
    "OFFSET_METHOD_VERSION",
    "BackplanLink",
    "BackplanRequest",
    "BackplanResult",
    "BackplanStep",
    "BackplanStepResult",
    "CalendarOffsetRequest",
    "CalendarOffsetResult",
    "Direction",
    "ExternalDependency",
    "StepKind",
    "backplan",
    "content_refusal",
    "cpm_refusal",
    "offset_on_calendar",
    "unversioned_gaps",
]

OFFSET_METHOD: Final = "sci.calendar_offset"
OFFSET_METHOD_VERSION: Final = "sci-calendar-offset-v1"
BACKPLAN_METHOD: Final = "sci.backplan"
BACKPLAN_METHOD_VERSION: Final = "sci-backplan-v1"

#: `content_problem` messages that `run_cpm` reports precisely (dangling, cycle).
_ENGINE_REPORTED_PROBLEMS: Final = frozenset(
    {"a relationship joins two different activities", "both relationship ends exist"}
)


def unversioned_gaps(inputs: tuple[InputRef, ...]) -> tuple[CoverageGap, ...]:
    """An input without a version cannot back an `EXACT` claim."""
    return tuple(
        CoverageGap("unversioned_input", f"{item.family}:{item.identity}")
        for item in inputs
        if item.version is None
    )


def _instant(value: int | None) -> str | None:
    return None if value is None else format_instant(value)


# --- forward / backward offset ---------------------------------------------------------


class Direction(StrEnum):
    FORWARD = "forward"
    BACKWARD = "backward"


@dataclass(frozen=True, slots=True)
class CalendarOffsetRequest:
    origin: int
    duration: Duration
    direction: Direction
    calendar: ScenarioCalendar | None
    authority: AuthorityClass | None
    minutes_per_working_day: int | None = None
    inputs: tuple[InputRef, ...] = ()


@dataclass(frozen=True, slots=True)
class CalendarOffsetResult:
    origin: int
    instant: int
    working_minutes: int
    elapsed_minutes: int

    def canonical(self) -> dict[str, object]:
        return {
            "origin": format_instant(self.origin),
            "instant": format_instant(self.instant),
            "working_minutes": self.working_minutes,
            "elapsed_minutes": self.elapsed_minutes,
        }


def offset_on_calendar(
    request: CalendarOffsetRequest,
) -> CalculationReceipt[CalendarOffsetResult]:
    """`advance` (forward) or `retreat` (backward) of an exact working duration."""
    inputs = (*request.inputs, *_sources(request.duration))
    calendars = () if request.calendar is None else (calendar_identity(request.calendar),)

    def refused(reason: RefusalReason, *detail: str) -> CalculationReceipt[CalendarOffsetResult]:
        return refused_receipt(
            method=OFFSET_METHOD,
            method_version=OFFSET_METHOD_VERSION,
            authority=request.authority,
            as_of=request.origin,
            inputs=inputs,
            calendars=calendars,
            engine_version=None,
            refusal=Refusal(reason, detail),
        )

    if request.authority is None:
        return refused(RefusalReason.AUTHORITY_MISSING)
    if request.calendar is None:
        return refused(RefusalReason.CALENDAR_MISSING)
    minutes = duration_minutes(request.duration, request.minutes_per_working_day)
    if minutes is None:
        return refused(RefusalReason.DURATION_UNIT_UNCONVERTIBLE, request.duration.unit.value)
    if minutes < 0:
        return refused(RefusalReason.CONTENT_INVALID, "negative_duration")
    compiled = compile_calendar(request.calendar)
    try:
        if request.direction is Direction.FORWARD:
            instant = advance(compiled, request.origin, minutes)
        else:
            instant = retreat(compiled, request.origin, minutes)
    except CalendarHorizonError:
        return refused(RefusalReason.HORIZON_EXCEEDED)
    result = CalendarOffsetResult(
        origin=request.origin,
        instant=instant,
        working_minutes=minutes,
        elapsed_minutes=abs(instant - request.origin),
    )
    return reportable_receipt(
        method=OFFSET_METHOD,
        method_version=OFFSET_METHOD_VERSION,
        analytical_class=AnalyticalClass.DERIVATION,
        authority=request.authority,
        as_of=request.origin,
        inputs=inputs,
        calendars=calendars,
        engine_version=None,
        assumptions=(),
        gaps=unversioned_gaps(inputs),
        result=result,
    )


# --- backward planning over the CPM engine -----------------------------------------------


class StepKind(StrEnum):
    TASK = "task"
    MILESTONE = "milestone"


@dataclass(frozen=True, slots=True)
class BackplanStep:
    """One step (activity) of the chain; `key` is an `x:<token>` or `sact_` key.

    `durations` are every source's statement of the remaining duration; two that
    disagree after exact conversion are a conflict, never a pick.
    """

    key: str
    name: str
    kind: StepKind = StepKind.TASK
    durations: tuple[Duration, ...] = ()
    calendar: str | None = None
    constraints: tuple[ActivityConstraint, ...] = ()
    progress: ActivityProgress | None = None
    source: InputRef | None = None


@dataclass(frozen=True, slots=True)
class BackplanLink:
    pred: str
    succ: str
    type: RelationshipType = RelationshipType.FS
    lag: Duration | None = None


@dataclass(frozen=True, slots=True)
class ExternalDependency:
    """A predecessor outside the network (permit, utility, owner decision).

    Without a stated `available_at` it cannot be scheduled and the plan is
    not reportable; with one, it is an explicit assumption.
    """

    identity: str
    successor: str
    available_at: int | None = None
    source: InputRef | None = None


@dataclass(frozen=True, slots=True)
class BackplanRequest:
    required_by: int | None
    as_of: int
    authority: AuthorityClass | None
    calendars: tuple[ScenarioCalendar, ...]
    default_calendar: str | None
    steps: tuple[BackplanStep, ...]
    links: tuple[BackplanLink, ...] = ()
    external_dependencies: tuple[ExternalDependency, ...] = ()
    lag_calendar: LagCalendarSetting | None = None
    progress_policy: ProgressPolicy = ProgressPolicy.RETAINED_LOGIC
    minutes_per_working_day: int | None = None
    inputs: tuple[InputRef, ...] = ()


@dataclass(frozen=True, slots=True)
class BackplanStepResult:
    key: str
    state: str
    earliest_start: int
    earliest_finish: int
    latest_start: int
    latest_finish: int
    total_float_minutes: int | None
    binding: bool

    def canonical(self) -> dict[str, object]:
        return {
            "key": self.key,
            "state": self.state,
            "earliest_start": format_instant(self.earliest_start),
            "earliest_finish": format_instant(self.earliest_finish),
            "latest_start": format_instant(self.latest_start),
            "latest_finish": format_instant(self.latest_finish),
            "total_float_minutes": self.total_float_minutes,
            "binding": self.binding,
        }


@dataclass(frozen=True, slots=True)
class BackplanResult:
    """The plan. `window_minutes` is the controlling (smallest) total float in
    working minutes; negative means the required-by instant is not reachable.
    `binding_paths` are the engine's critical paths at threshold
    `max(0, window_minutes)` inside the supplied network only (no global claim)."""

    required_by: int
    earliest_finish: int
    must_start_by: int | None
    must_start_step: str | None
    window_minutes: int | None
    feasible: bool
    binding_steps: tuple[str, ...]
    binding_paths: tuple[tuple[str, ...], ...]
    steps: tuple[BackplanStepResult, ...]
    warnings: tuple[str, ...]
    lag_calendar: str
    progress_policy: str
    content_sha256: str

    def canonical(self) -> dict[str, object]:
        return {
            "required_by": format_instant(self.required_by),
            "earliest_finish": format_instant(self.earliest_finish),
            "must_start_by": _instant(self.must_start_by),
            "must_start_step": self.must_start_step,
            "window_minutes": self.window_minutes,
            "feasible": self.feasible,
            "binding_steps": list(self.binding_steps),
            "binding_paths": [list(path) for path in self.binding_paths],
            "steps": [item.canonical() for item in self.steps],
            "warnings": list(self.warnings),
            "lag_calendar": self.lag_calendar,
            "progress_policy": self.progress_policy,
            "content_sha256": self.content_sha256,
        }


def _sources(*durations: Duration | None) -> tuple[InputRef, ...]:
    return tuple(item.source for item in durations if item is not None and item.source is not None)


def _request_inputs(request: BackplanRequest) -> tuple[InputRef, ...]:
    found = list(request.inputs)
    for step in request.steps:
        if step.source is not None:
            found.append(step.source)
        found += _sources(*step.durations)
    for link in request.links:
        found += _sources(link.lag)
    found += [item.source for item in request.external_dependencies if item.source is not None]
    return tuple(found)


class _RefusedError(Exception):
    def __init__(self, reason: RefusalReason, *detail: str) -> None:
        super().__init__(reason.value)
        self.refusal = Refusal(reason, detail)


def _check_calendars(request: BackplanRequest) -> None:
    by_key: dict[str, ScenarioCalendar] = {}
    for calendar in request.calendars:
        held = by_key.setdefault(calendar.key, calendar)
        if held != calendar:
            raise _RefusedError(RefusalReason.CALENDAR_CONFLICT, calendar.key)
    default = request.default_calendar
    if not by_key or default is None:
        raise _RefusedError(RefusalReason.CALENDAR_MISSING, "default")
    if default not in by_key:
        raise _RefusedError(RefusalReason.CALENDAR_MISSING, default)
    for step in request.steps:
        if step.calendar is not None and step.calendar not in by_key:
            raise _RefusedError(RefusalReason.CALENDAR_MISSING, step.key)


def _step_minutes(step: BackplanStep, minutes_per_day: int | None) -> int:
    """The one remaining duration in minutes (0 when complete or a milestone), or a refusal."""
    converted: set[int] = set()
    for duration in step.durations:
        minutes = duration_minutes(duration, minutes_per_day)
        if minutes is None:
            raise _RefusedError(RefusalReason.DURATION_UNIT_UNCONVERTIBLE, step.key)
        converted.add(minutes)
    if len(converted) > 1:
        raise _RefusedError(RefusalReason.DURATION_CONFLICT, step.key)
    complete = step.progress is not None and step.progress.actual_finish is not None
    stated = next(iter(converted), None)
    if complete or step.kind is StepKind.MILESTONE:
        if stated not in (None, 0):
            reason = RefusalReason.DURATION_CONFLICT if complete else RefusalReason.CONTENT_INVALID
            raise _RefusedError(reason, step.key)
        return 0
    if stated is None:
        raise _RefusedError(RefusalReason.DURATION_MISSING, step.key)
    if stated < 0:
        raise _RefusedError(RefusalReason.CONTENT_INVALID, step.key)
    return stated


def _lag_minutes(link: BackplanLink, minutes_per_day: int | None) -> int:
    if link.lag is None:
        return 0
    minutes = duration_minutes(link.lag, minutes_per_day)
    if minutes is None:
        raise _RefusedError(RefusalReason.DURATION_UNIT_UNCONVERTIBLE, f"{link.pred}->{link.succ}")
    return minutes


_EARLY_OR_MANDATORY: Final = frozenset(
    {ConstraintType.SNET, ConstraintType.FNET, ConstraintType.MSO, ConstraintType.MFO}
)


def _external_constraints(request: BackplanRequest) -> tuple[dict[str, int], tuple[str, ...]]:
    """Each successor's availability floor, and the assumptions that state them."""
    keys = {step.key for step in request.steps}
    floors: dict[str, int] = {}
    assumptions: list[str] = []
    for item in request.external_dependencies:
        if item.available_at is None:
            raise _RefusedError(RefusalReason.EXTERNAL_DEPENDENCY_UNRESOLVED, item.identity)
        if item.successor not in keys:
            raise _RefusedError(
                RefusalReason.DANGLING_DEPENDENCY, f"{item.identity}->{item.successor}"
            )
        floors[item.successor] = max(
            floors.get(item.successor, item.available_at), item.available_at
        )
        assumptions.append(
            f"external_dependency {item.identity} available at {format_instant(item.available_at)}"
        )
    return floors, tuple(assumptions)


def _activity(step: BackplanStep, minutes: int, floor: int | None) -> ScenarioActivity:
    constraints = step.constraints
    if floor is not None:
        if any(item.type in _EARLY_OR_MANDATORY for item in constraints):
            raise _RefusedError(RefusalReason.CONTENT_INVALID, f"{step.key}:constraint_slot")
        constraints = (*constraints, ActivityConstraint(ConstraintType.SNET, floor))
    milestone = step.kind is StepKind.MILESTONE
    try:
        return ScenarioActivity(
            key=step.key,
            name=step.name,
            kind=ActivityKind.MILESTONE if milestone else ActivityKind.TASK,
            remaining_minutes=minutes,
            original_minutes=0 if milestone else minutes,
            calendar=step.calendar,
            constraints=constraints,
            progress=step.progress,
        )
    except ValueError:
        raise _RefusedError(RefusalReason.CONTENT_INVALID, "activity_record_invalid") from None


def _content(request: BackplanRequest, required_by: int) -> tuple[ScenarioContent, tuple[str, ...]]:
    keys = [step.key for step in request.steps]
    if not keys:
        raise _RefusedError(RefusalReason.CONTENT_INVALID, "empty_network")
    if len(set(keys)) != len(keys):
        raise _RefusedError(RefusalReason.DUPLICATE_STEP)
    per_day = request.minutes_per_working_day
    minutes = {step.key: _step_minutes(step, per_day) for step in request.steps}
    lags = [_lag_minutes(link, per_day) for link in request.links]
    lag_calendar = request.lag_calendar
    if lag_calendar is None:
        if any(lags):
            raise _RefusedError(RefusalReason.LAG_CALENDAR_MISSING)
        lag_calendar = LagCalendar.PREDECESSOR  # inert: every lag is zero
    floors, assumptions = _external_constraints(request)
    activities = tuple(
        _activity(step, minutes[step.key], floors.get(step.key)) for step in request.steps
    )
    try:
        relationships = tuple(
            ScenarioRelationship(link.pred, link.succ, link.type, lag)
            for link, lag in zip(request.links, lags, strict=True)
        )
        content = ScenarioContent(
            data_date=request.as_of,
            settings=ScenarioSettings(
                default_calendar=request.default_calendar or "",
                lag_calendar=lag_calendar,
                progress_policy=request.progress_policy,
                must_finish_by=required_by,
            ),
            calendars=tuple({item.key: item for item in request.calendars}.values()),
            activities=activities,
            relationships=relationships,
        )
    except ValueError:
        raise _RefusedError(RefusalReason.CONTENT_INVALID, "network_record_invalid") from None
    refusal = content_refusal(content)
    if refusal is not None:
        raise _RefusedError(refusal.reason, *refusal.detail)
    return content, assumptions


def content_refusal(content: ScenarioContent) -> Refusal | None:
    """`content_problem` as a refusal, except what `run_cpm` reports precisely.

    `run_cpm` requires a content that passed `content_problem` (duplicate keys
    would collapse silently); a dangling relationship or a self-loop is left
    to the engine, which names it as a dangling dependency or a cycle.
    """
    problem = content_problem(content)
    if problem is None or problem in _ENGINE_REPORTED_PROBLEMS:
        return None
    return Refusal(RefusalReason.CONTENT_INVALID, (problem,))


def cpm_refusal(result: CpmResult) -> Refusal:
    """A rejected run's first error, as an SCI refusal with its exact subject."""
    issue = result.issues[0]
    code = issue.code
    if code is CpmIssueCode.CYCLE_DETECTED:
        return Refusal(RefusalReason.CYCLE, tuple(result.summary.cycle or ()))
    if code is CpmIssueCode.DANGLING_RELATIONSHIP:
        return Refusal(
            RefusalReason.DANGLING_DEPENDENCY,
            tuple(f"{item.pred}->{item.succ}" for item in result.issues if item.code is code),
        )
    if code is CpmIssueCode.HORIZON_EXCEEDED:
        return Refusal(RefusalReason.HORIZON_EXCEEDED)
    if code is CpmIssueCode.UNKNOWN_CALENDAR:
        return Refusal(RefusalReason.CALENDAR_MISSING)
    if code is CpmIssueCode.MISSING_DURATION:
        return Refusal(RefusalReason.DURATION_MISSING)
    return Refusal(RefusalReason.ENGINE_REJECTED, (code.value,))


def _binding_paths(content: ScenarioContent, window: int) -> tuple[tuple[str, ...], ...] | None:
    threshold = max(0, window)
    if threshold > MAX_CRITICAL_FLOAT_THRESHOLD_MINUTES:
        return None
    settings = replace(content.settings, critical_float_threshold_minutes=threshold)
    rerun = run_cpm(replace(content, settings=settings))
    return rerun.critical_paths


def backplan(request: BackplanRequest) -> CalculationReceipt[BackplanResult]:
    """Latest starts and earliest finishes of a network due by `required_by`."""
    inputs = _request_inputs(request)
    calendars = tuple(calendar_identity(item) for item in request.calendars)
    try:
        if request.authority is None:
            raise _RefusedError(RefusalReason.AUTHORITY_MISSING)
        if request.required_by is None:
            raise _RefusedError(RefusalReason.REQUIRED_BY_MISSING)
        _check_calendars(request)
        content, assumptions = _content(request, request.required_by)
    except _RefusedError as refused:
        return refused_receipt(
            method=BACKPLAN_METHOD,
            method_version=BACKPLAN_METHOD_VERSION,
            authority=request.authority,
            as_of=request.as_of,
            inputs=inputs,
            calendars=calendars,
            engine_version=None,
            refusal=refused.refusal,
        )
    run = run_cpm(content)
    if run.status is CpmStatus.REJECTED:
        return refused_receipt(
            method=BACKPLAN_METHOD,
            method_version=BACKPLAN_METHOD_VERSION,
            authority=request.authority,
            as_of=request.as_of,
            inputs=inputs,
            calendars=calendars,
            engine_version=run.engine_version,
            refusal=cpm_refusal(run),
        )
    floats = [item.total_float_minutes for item in run.activities]
    open_floats = [value for value in floats if value is not None]
    window = min(open_floats) if open_floats else None
    binding = {
        item.key
        for item in run.activities
        if window is not None and item.total_float_minutes == window
    }
    gaps = list(unversioned_gaps(inputs))
    gaps += [
        CoverageGap("unsourced_step", step.key) for step in request.steps if step.source is None
    ]
    paths: tuple[tuple[str, ...], ...] = ()
    if window is not None:
        found = _binding_paths(content, window)
        if found is None:
            gaps.append(CoverageGap("binding_paths_beyond_threshold", str(window)))
        else:
            paths = found
    open_steps = [item for item in run.activities if item.total_float_minutes is not None]
    first = min(open_steps, key=lambda item: (item.late_start, item.key), default=None)
    if request.authority is AuthorityClass.SCENARIO:
        assumptions = (*assumptions, "scenario_authority")
    summary = run.summary
    result = BackplanResult(
        required_by=request.required_by,
        earliest_finish=(
            content.data_date if summary.project_finish is None else summary.project_finish
        ),
        must_start_by=None if first is None else first.late_start,
        must_start_step=None if first is None else first.key,
        window_minutes=window,
        feasible=window is None or window >= 0,
        binding_steps=tuple(sorted(binding)),
        binding_paths=paths,
        steps=tuple(
            BackplanStepResult(
                key=item.key,
                state=item.state.value,
                earliest_start=item.early_start,
                earliest_finish=item.early_finish,
                latest_start=item.late_start,
                latest_finish=item.late_finish,
                total_float_minutes=item.total_float_minutes,
                binding=item.key in binding,
            )
            for item in run.activities
        ),
        warnings=tuple(
            issue.code.value
            if issue.activity_key is None and issue.pred is None
            else f"{issue.code.value}:{issue.activity_key or f'{issue.pred}->{issue.succ}'}"
            for issue in run.issues
        ),
        lag_calendar=content.settings.lag_calendar.value,
        progress_policy=content.settings.progress_policy.value,
        content_sha256=run.input_content_sha256,
    )
    analytical = (
        AnalyticalClass.DETERMINISTIC_CONDITIONAL if assumptions else AnalyticalClass.DERIVATION
    )
    return reportable_receipt(
        method=BACKPLAN_METHOD,
        method_version=BACKPLAN_METHOD_VERSION,
        analytical_class=analytical,
        authority=request.authority,
        as_of=request.as_of,
        inputs=inputs,
        calendars=calendars,
        engine_version=run.engine_version,
        assumptions=assumptions,
        gaps=gaps,
        result=result,
    )

"""SCI-R026 and SCI-R027: native network fidelity, finish variance and scenarios.

`compare_scenarios` runs a no-action network and one or more alternatives
through the existing CPM engine, in memory. An alternative is a change set
in the existing scenario grammar (`apply_change_set`: changed durations,
lags, relationship types, constraints, calendars, added or removed logic),
applied to a copy of the no-action content; nothing is stored, and no
scenario version or CPM run is created. For each it reports the finish, the
finish delta against no-action in working minutes (on the no-action default
calendar) and in calendar minutes, every critical path (ties included), the
critical and near-critical sets, and what entered or left the critical set.

Refusals are explicit and numberless:

* a declared partial network or an unresolved external dependency is
  `NOT_REPORTABLE` as a whole (criticality from a partial graph is never a
  global claim), and so is a no-action run the engine rejects (cycle,
  dangling dependency, horizon, budget), with the exact subject;
* an alternative that alters actual progress is `UNSUPPORTED`
  (`actuals_altered`), one that moves the data date or the settings is
  `UNSUPPORTED` (`comparison_basis_altered`), one the change-set grammar
  refuses is `UNSUPPORTED` (`change_set_refused`, with the op index and
  error), and one the engine rejects (a resequence that closes a cycle) is
  `NOT_REPORTABLE`. A refused alternative never blocks the others.

`finish_variance` measures a current schedule's finish against a reference.
A governing variance needs a governing-baseline reference and a non-scenario
current schedule; a comparison of working schedules is only ever
`CONDITIONAL` and is labelled as not a governing variance.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.scenario.calendar import compile_calendar, working_minutes
from my_pa.domain.schedule.scenario.canonical import change_set_sha256
from my_pa.domain.schedule.scenario.changeset import (
    ChangeOp,
    ChangeSetRefusal,
    apply_change_set,
)
from my_pa.domain.schedule.scenario.cpm import CpmResult, CpmStatus, run_cpm
from my_pa.domain.schedule.scenario.model import ScenarioCalendar, ScenarioContent, format_instant
from my_pa.domain.sci.planning import content_refusal, cpm_refusal, unversioned_gaps
from my_pa.domain.sci.receipt import (
    AnalyticalClass,
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    InputRef,
    Refusal,
    RefusalReason,
    calendar_identity,
    refused_receipt,
    reportable_receipt,
)

__all__ = [
    "COMPARE_METHOD",
    "COMPARE_METHOD_VERSION",
    "VARIANCE_METHOD",
    "VARIANCE_METHOD_VERSION",
    "AuthoredSchedule",
    "FinishVarianceResult",
    "NetworkCoverage",
    "ScenarioAlternative",
    "ScenarioComparisonRequest",
    "ScenarioComparisonResult",
    "ScenarioOutcome",
    "VariancePurpose",
    "compare_scenarios",
    "finish_variance",
]

COMPARE_METHOD: Final = "sci.scenario_compare"
COMPARE_METHOD_VERSION: Final = "sci-scenario-compare-v1"
VARIANCE_METHOD: Final = "sci.finish_variance"
VARIANCE_METHOD_VERSION: Final = "sci-finish-variance-v1"
NO_ACTION: Final = "no_action"

_ACTUALS_OPS: Final = frozenset({ChangeOp.PROGRESS_SET.value, ChangeOp.PROGRESS_CLEAR.value})
_BASIS_OPS: Final = frozenset({ChangeOp.DATA_DATE_SET.value, ChangeOp.SETTINGS_SET.value})
_HYPOTHETICAL: Final = "alternatives are hypothetical change sets; feasibility is not approval"
_NOT_GOVERNING: Final = "working comparison; not a governing variance"


class NetworkCoverage(StrEnum):
    """Whether the supplied network is the whole schedule or an extract of it."""

    COMPLETE = "complete"
    PARTIAL = "partial"


@dataclass(frozen=True, slots=True)
class ScenarioAlternative:
    name: str
    ops: tuple[Mapping[str, object], ...]
    reason: str


@dataclass(frozen=True, slots=True)
class ScenarioComparisonRequest:
    no_action: ScenarioContent
    authority: AuthorityClass | None
    source: InputRef
    coverage: NetworkCoverage
    alternatives: tuple[ScenarioAlternative, ...]
    near_critical_threshold_minutes: int
    unresolved_external_dependencies: tuple[str, ...] = ()
    inputs: tuple[InputRef, ...] = ()

    def __post_init__(self) -> None:
        threshold: object = self.near_critical_threshold_minutes
        if type(threshold) is not int or threshold < 0:
            raise ValueError("the near-critical threshold is a non-negative integer")
        names = [NO_ACTION, *(item.name for item in self.alternatives)]
        if len(set(names)) != len(names):
            raise ValueError("alternative names are unique and not no_action")


@dataclass(frozen=True, slots=True)
class ScenarioOutcome:
    """One run of the comparison. A refused outcome carries no number."""

    name: str
    status: CalculationStatus
    refusal: Refusal | None = None
    content_sha256: str | None = None
    finish: int | None = None
    finish_delta_working_minutes: int | None = None
    finish_delta_calendar_minutes: int | None = None
    critical_paths: tuple[tuple[str, ...], ...] = ()
    critical_path_count: int | None = None
    critical_path_changed: bool | None = None
    critical: tuple[str, ...] = ()
    near_critical: tuple[str, ...] = ()
    entered_critical: tuple[str, ...] = ()
    left_critical: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        refused = self.status in (CalculationStatus.UNSUPPORTED, CalculationStatus.NOT_REPORTABLE)
        if refused:
            numbers = (self.finish, self.finish_delta_working_minutes, self.critical_path_count)
            if self.refusal is None or any(value is not None for value in numbers):
                raise ValueError("a refused outcome has a refusal and no number")
            if self.critical_paths or self.critical or self.near_critical:
                raise ValueError("a refused outcome makes no criticality claim")
        elif self.refusal is not None or self.finish is None:
            raise ValueError("a computed outcome has a finish and no refusal")

    def canonical(self) -> dict[str, object]:
        return {
            "name": self.name,
            "status": self.status.value,
            "refusal": None if self.refusal is None else self.refusal.canonical(),
            "content_sha256": self.content_sha256,
            "finish": None if self.finish is None else format_instant(self.finish),
            "finish_delta_working_minutes": self.finish_delta_working_minutes,
            "finish_delta_calendar_minutes": self.finish_delta_calendar_minutes,
            "critical_paths": [list(path) for path in self.critical_paths],
            "critical_path_count": self.critical_path_count,
            "critical_path_changed": self.critical_path_changed,
            "critical": list(self.critical),
            "near_critical": list(self.near_critical),
            "entered_critical": list(self.entered_critical),
            "left_critical": list(self.left_critical),
        }


@dataclass(frozen=True, slots=True)
class ScenarioComparisonResult:
    near_critical_threshold_minutes: int
    no_action: ScenarioOutcome
    alternatives: tuple[ScenarioOutcome, ...]

    def canonical(self) -> dict[str, object]:
        return {
            "near_critical_threshold_minutes": self.near_critical_threshold_minutes,
            "no_action": self.no_action.canonical(),
            "alternatives": [item.canonical() for item in self.alternatives],
        }


def _default_calendar(content: ScenarioContent) -> ScenarioCalendar:
    key = content.settings.default_calendar
    return next(item for item in content.calendars if item.key == key)


def _critical(run: CpmResult) -> tuple[str, ...]:
    return tuple(item.key for item in run.activities if item.critical)


def _near_critical(run: CpmResult, threshold: int) -> tuple[str, ...]:
    return tuple(
        item.key
        for item in run.activities
        if not item.critical
        and item.total_float_minutes is not None
        and item.total_float_minutes <= threshold
    )


def _alternative_outcome(
    alternative: ScenarioAlternative,
    base_content: ScenarioContent,
    base_run: CpmResult,
    threshold: int,
) -> ScenarioOutcome:
    ops: tuple[object, ...] = alternative.ops  # a transport may hand over anything
    names = {op.get("op") for op in ops if isinstance(op, Mapping)}
    if names & _ACTUALS_OPS:
        refusal = Refusal(RefusalReason.ACTUALS_ALTERED)
        return ScenarioOutcome(alternative.name, refusal.status, refusal)
    if names & _BASIS_OPS:
        refusal = Refusal(RefusalReason.COMPARISON_BASIS_ALTERED)
        return ScenarioOutcome(alternative.name, refusal.status, refusal)
    applied = apply_change_set(base_content, alternative.ops)
    if isinstance(applied, ChangeSetRefusal):
        refusal = Refusal(
            RefusalReason.CHANGE_SET_REFUSED, (f"{applied.op_index}:{applied.op_error.value}",)
        )
        return ScenarioOutcome(alternative.name, refusal.status, refusal)
    run = run_cpm(applied.content)
    if run.status is CpmStatus.REJECTED:
        refusal = cpm_refusal(run)
        return ScenarioOutcome(alternative.name, refusal.status, refusal)
    base_finish = base_run.summary.project_finish
    finish = run.summary.project_finish
    if base_finish is None or finish is None:  # a computed run always has a finish
        raise AssertionError("a computed CPM run has a project finish")
    calendar = compile_calendar(_default_calendar(base_content))
    base_critical, critical = set(_critical(base_run)), set(_critical(run))
    return ScenarioOutcome(
        name=alternative.name,
        status=CalculationStatus.CONDITIONAL,
        content_sha256=run.input_content_sha256,
        finish=finish,
        finish_delta_working_minutes=working_minutes(calendar, base_finish, finish),
        finish_delta_calendar_minutes=finish - base_finish,
        critical_paths=run.critical_paths,
        critical_path_count=run.summary.critical_path_count,
        critical_path_changed=set(run.critical_paths) != set(base_run.critical_paths),
        critical=tuple(sorted(critical)),
        near_critical=_near_critical(run, threshold),
        entered_critical=tuple(sorted(critical - base_critical)),
        left_critical=tuple(sorted(base_critical - critical)),
    )


def _change_set_inputs(alternatives: tuple[ScenarioAlternative, ...]) -> list[InputRef]:
    found: list[InputRef] = []
    for item in alternatives:
        try:
            digest = change_set_sha256(item.ops)
        except (TypeError, ValueError):
            continue  # the grammar refuses it; the outcome says so
        found.append(InputRef("sci_change_set", item.name, digest))
    return found


def compare_scenarios(
    request: ScenarioComparisonRequest,
) -> CalculationReceipt[ScenarioComparisonResult]:
    """No-action versus each alternative over in-memory `run_cpm` runs."""
    content = request.no_action
    inputs = [request.source, *request.inputs, *_change_set_inputs(request.alternatives)]
    calendars = [calendar_identity(item) for item in content.calendars]

    def refused(
        refusal: Refusal, engine: str | None = None
    ) -> CalculationReceipt[ScenarioComparisonResult]:
        return refused_receipt(
            method=COMPARE_METHOD,
            method_version=COMPARE_METHOD_VERSION,
            authority=request.authority,
            as_of=content.data_date,
            inputs=inputs,
            calendars=calendars,
            engine_version=engine,
            refusal=refusal,
        )

    if request.authority is None:
        return refused(Refusal(RefusalReason.AUTHORITY_MISSING))
    if request.coverage is not NetworkCoverage.COMPLETE:
        return refused(Refusal(RefusalReason.PARTIAL_GRAPH, (request.coverage.value,)))
    if request.unresolved_external_dependencies:
        return refused(
            Refusal(
                RefusalReason.EXTERNAL_DEPENDENCY_UNRESOLVED,
                tuple(sorted(request.unresolved_external_dependencies)),
            )
        )
    problem = content_refusal(content)
    if problem is not None:
        return refused(problem)
    base_run = run_cpm(content)
    if base_run.status is CpmStatus.REJECTED:
        return refused(cpm_refusal(base_run), base_run.engine_version)
    threshold = request.near_critical_threshold_minutes
    base_status = (
        CalculationStatus.CONDITIONAL
        if request.authority is AuthorityClass.SCENARIO
        else CalculationStatus.EXACT
    )
    no_action = ScenarioOutcome(
        name=NO_ACTION,
        status=base_status,
        content_sha256=base_run.input_content_sha256,
        finish=base_run.summary.project_finish,
        finish_delta_working_minutes=0,
        finish_delta_calendar_minutes=0,
        critical_paths=base_run.critical_paths,
        critical_path_count=base_run.summary.critical_path_count,
        critical_path_changed=False,
        critical=_critical(base_run),
        near_critical=_near_critical(base_run, threshold),
    )
    outcomes = tuple(
        _alternative_outcome(item, content, base_run, threshold) for item in request.alternatives
    )
    assumptions: list[str] = [_HYPOTHETICAL] if request.alternatives else []
    if request.authority is AuthorityClass.SCENARIO:
        assumptions.append("scenario_authority")
    return reportable_receipt(
        method=COMPARE_METHOD,
        method_version=COMPARE_METHOD_VERSION,
        analytical_class=AnalyticalClass.DETERMINISTIC_CONDITIONAL,
        authority=request.authority,
        as_of=content.data_date,
        inputs=inputs,
        calendars=calendars,
        engine_version=base_run.engine_version,
        assumptions=assumptions,
        gaps=unversioned_gaps(tuple(inputs)),
        result=ScenarioComparisonResult(threshold, no_action, outcomes),
    )


# --- finish variance -----------------------------------------------------------------------


class VariancePurpose(StrEnum):
    GOVERNING_VARIANCE = "governing_variance"
    WORKING_COMPARISON = "working_comparison"


@dataclass(frozen=True, slots=True)
class AuthoredSchedule:
    content: ScenarioContent
    authority: AuthorityClass | None
    source: InputRef


@dataclass(frozen=True, slots=True)
class FinishVarianceResult:
    purpose: VariancePurpose
    reference_finish: int
    current_finish: int
    variance_working_minutes: int
    variance_calendar_minutes: int

    def canonical(self) -> dict[str, object]:
        return {
            "purpose": self.purpose.value,
            "reference_finish": format_instant(self.reference_finish),
            "current_finish": format_instant(self.current_finish),
            "variance_working_minutes": self.variance_working_minutes,
            "variance_calendar_minutes": self.variance_calendar_minutes,
        }


def _variance_refusal(
    reference: AuthoredSchedule, current: AuthoredSchedule, purpose: VariancePurpose
) -> Refusal | None:
    if reference.authority is None or current.authority is None:
        return Refusal(RefusalReason.AUTHORITY_MISSING)
    if purpose is VariancePurpose.GOVERNING_VARIANCE:
        if reference.authority is not AuthorityClass.GOVERNING_BASELINE:
            return Refusal(RefusalReason.GOVERNING_BASELINE_REQUIRED, (reference.authority.value,))
        if current.authority is AuthorityClass.SCENARIO:
            return Refusal(RefusalReason.SCENARIO_NOT_GOVERNING_INPUT)
    for schedule in (reference, current):
        problem = content_refusal(schedule.content)
        if problem is not None:
            return problem
    defaults = {
        calendar_identity(_default_calendar(schedule.content))
        for schedule in (reference, current)
        if schedule.content.settings.default_calendar
        in {item.key for item in schedule.content.calendars}
    }
    if len(defaults) != 1:
        return Refusal(RefusalReason.INCOMPARABLE_INPUTS, ("default_calendar",))
    return None


def finish_variance(
    reference: AuthoredSchedule, current: AuthoredSchedule, purpose: VariancePurpose
) -> CalculationReceipt[FinishVarianceResult]:
    """The current finish minus the reference finish, both recomputed by `run_cpm`."""
    inputs = [reference.source, current.source]
    calendars = [
        calendar_identity(item)
        for schedule in (reference, current)
        for item in schedule.content.calendars
    ]

    def refused(
        refusal: Refusal, engine: str | None = None
    ) -> CalculationReceipt[FinishVarianceResult]:
        return refused_receipt(
            method=VARIANCE_METHOD,
            method_version=VARIANCE_METHOD_VERSION,
            authority=reference.authority,
            as_of=current.content.data_date,
            inputs=inputs,
            calendars=calendars,
            engine_version=engine,
            refusal=refusal,
        )

    problem = _variance_refusal(reference, current, purpose)
    if problem is not None:
        return refused(problem)
    runs = (run_cpm(reference.content), run_cpm(current.content))
    for run in runs:
        if run.status is CpmStatus.REJECTED:
            return refused(cpm_refusal(run), run.engine_version)
    reference_finish, current_finish = (run.summary.project_finish for run in runs)
    if reference_finish is None or current_finish is None or reference.authority is None:
        raise AssertionError("computed runs have finishes and the authority was checked")
    calendar = compile_calendar(_default_calendar(reference.content))
    governing = purpose is VariancePurpose.GOVERNING_VARIANCE
    engines = sorted({run.engine_version for run in runs})
    return reportable_receipt(
        method=VARIANCE_METHOD,
        method_version=VARIANCE_METHOD_VERSION,
        analytical_class=AnalyticalClass.DERIVATION,
        authority=reference.authority,
        as_of=current.content.data_date,
        inputs=inputs,
        calendars=calendars,
        engine_version="+".join(engines),
        assumptions=() if governing else (_NOT_GOVERNING,),
        gaps=unversioned_gaps(tuple(inputs)),
        result=FinishVarianceResult(
            purpose=purpose,
            reference_finish=reference_finish,
            current_finish=current_finish,
            variance_working_minutes=working_minutes(calendar, reference_finish, current_finish),
            variance_calendar_minutes=current_finish - reference_finish,
        ),
    )

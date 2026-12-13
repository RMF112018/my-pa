"""SCI-R038 and SCI-R040: constrained evaluation of a small set of options.

Method (`sci-constrained-options-v1`), exact and deterministic. Each option
has a cost (a `Decimal` amount in one currency), a finish instant on the
integer scenario axis, and integer resource demands. The hard constraints are
an optional budget ceiling, an optional must-finish-by instant and optional
per-resource caps; constraint keys are `budget`, `must_finish_by` and
`resource:<name>`. The result has:

* **feasibility**: per option, every violated constraint with its exact
  excess, or the slack on every constraint when it is feasible;
* **dominance** among feasible options on the two objectives (lower cost,
  earlier finish): an option is dominated when another is no worse on both
  and strictly better on one; the **Pareto frontier** is the rest (options
  with identical cost and finish are both on it);
* a **ranking** of feasible options, lexicographic by the caller's stated
  priority (`finish_first`: finish then cost; `cost_first`: cost then finish),
  with competition ranks (1, 1, 3) and the tied names stated, never broken
  silently;
* the **binding constraints** of the top option: each constraint that
  excludes an infeasible option the priority would have ranked above it,
  with those options named;
* **opportunities** (the positive mechanism, SCI-R040 / F005): the feasible
  options that dominate a named reference (for example `no_action`);
* when **no option is feasible**: the Pareto-minimal relaxations (excess
  vectors no other option's vector is componentwise at or below), and one
  headline relaxation chosen by fewest constraints relaxed, then the
  priority key, then name.

Refusals carry no number: `empty_option_set` and `mixed_units` (a currency
differs from another option's or from the budget's). `options_from_scenarios`
reads the options' finishes from a SCI-WP04 scenario comparison receipt
(read-only): a refused receipt, or a cost for a refused alternative, is
`duration_effect_refused`; a computed outcome without a cost is
`cost_missing`. The options are hypothetical, so a result is always
`deterministic_conditional`: feasibility is not approval.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, Inexact, localcontext
from enum import StrEnum
from typing import Final

from my_pa.domain.sci.receipt import CalculationReceipt, CalculationStatus, InputRef
from my_pa.domain.sci.scenarios import ScenarioComparisonResult
from my_pa.domain.sci_forecast.envelope import (
    AnalysisBasis,
    AnalysisReceipt,
    AnalysisRefusal,
    AnalysisRefusalReason,
    decimal_text,
)

__all__ = [
    "OPTIONS_METHOD",
    "OPTIONS_METHOD_VERSION",
    "Binding",
    "Constraints",
    "Money",
    "OptionCandidate",
    "OptionEvaluation",
    "OptionRequest",
    "OptionsResult",
    "Priority",
    "RankEntry",
    "Relaxation",
    "ScenarioOptions",
    "Slack",
    "evaluate_options",
    "options_from_scenarios",
]

OPTIONS_METHOD: Final = "sci.constrained_options"
OPTIONS_METHOD_VERSION: Final = "sci-constrained-options-v1"
HYPOTHETICAL: Final = "options are hypothetical; feasibility is not approval"
BUDGET: Final = "budget"
DEADLINE: Final = "must_finish_by"
MINUTES: Final = "minutes"
UNITS: Final = "units"
#: Bounds every amount so `_sub` at 200 digits of precision is always exact.
MAX_AMOUNT_DIGITS: Final = 60
_CURRENCY: Final = re.compile(r"[A-Z]{3}")
_NAME: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _check_name(value: object, what: str) -> None:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"{what} is a 1..64 character token")


def _sub(left: Decimal, right: Decimal) -> Decimal:
    """Exact `left - right`; an inexact difference raises rather than rounds."""
    with localcontext() as context:
        context.prec = 200
        context.traps[Inexact] = True
        return left - right


class Priority(StrEnum):
    FINISH_FIRST = "finish_first"
    COST_FIRST = "cost_first"


@dataclass(frozen=True, slots=True)
class Money:
    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        amount: object = self.amount
        if not isinstance(amount, Decimal) or not amount.is_finite():
            raise ValueError("an amount is a finite Decimal")
        shape = amount.as_tuple()
        if len(shape.digits) > MAX_AMOUNT_DIGITS or not -30 <= int(shape.exponent) <= 30:
            raise ValueError("an amount has at most 60 digits and an exponent within 30")
        currency: object = self.currency
        if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
            raise ValueError("a currency is a three-letter upper-case code")


@dataclass(frozen=True, slots=True)
class OptionCandidate:
    name: str
    cost: Money
    finish: int
    resources: Mapping[str, int] = field(default_factory=dict)
    source: InputRef | None = None

    def __post_init__(self) -> None:
        _check_name(self.name, "an option name")
        if type(self.finish) is not int:
            raise ValueError("a finish is an integer instant")
        for resource, units in self.resources.items():
            _check_name(resource, "a resource name")
            if type(units) is not int or units < 0:
                raise ValueError("a resource demand is a non-negative integer")


@dataclass(frozen=True, slots=True)
class Constraints:
    budget_ceiling: Money | None = None
    must_finish_by: int | None = None
    resource_caps: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.must_finish_by is not None and type(self.must_finish_by) is not int:
            raise ValueError("a must-finish-by is an integer instant")
        for resource, cap in self.resource_caps.items():
            _check_name(resource, "a resource name")
            if type(cap) is not int or cap < 0:
                raise ValueError("a resource cap is a non-negative integer")


@dataclass(frozen=True, slots=True)
class OptionRequest:
    options: tuple[OptionCandidate, ...]
    constraints: Constraints
    priority: Priority
    reference: str | None = None
    assumptions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        names = [item.name for item in self.options]
        if len(set(names)) != len(names):
            raise ValueError("option names are unique")
        if self.reference is not None and self.reference not in names:
            raise ValueError("the reference names one of the options")
        if not isinstance(self.priority, Priority):
            raise ValueError("a priority is a Priority")


@dataclass(frozen=True, slots=True)
class Slack:
    """A constraint's margin (`slack`, >= 0) or its violation (`excess`, > 0)."""

    constraint: str
    amount: Decimal
    unit: str

    def canonical(self) -> dict[str, object]:
        return {
            "constraint": self.constraint,
            "amount": decimal_text(self.amount),
            "unit": self.unit,
        }


@dataclass(frozen=True, slots=True)
class OptionEvaluation:
    name: str
    cost: Decimal
    finish: int
    feasible: bool
    violations: tuple[Slack, ...]
    slack: tuple[Slack, ...]
    dominated_by: tuple[str, ...]

    def canonical(self) -> dict[str, object]:
        return {
            "name": self.name,
            "cost": decimal_text(self.cost),
            "finish": self.finish,
            "feasible": self.feasible,
            "violations": [item.canonical() for item in self.violations],
            "slack": [item.canonical() for item in self.slack],
            "dominated_by": list(self.dominated_by),
        }


@dataclass(frozen=True, slots=True)
class RankEntry:
    rank: int
    name: str
    tied_with: tuple[str, ...]

    def canonical(self) -> dict[str, object]:
        return {"rank": self.rank, "name": self.name, "tied_with": list(self.tied_with)}


@dataclass(frozen=True, slots=True)
class Binding:
    constraint: str
    excludes: tuple[str, ...]

    def canonical(self) -> dict[str, object]:
        return {"constraint": self.constraint, "excludes": list(self.excludes)}


@dataclass(frozen=True, slots=True)
class Relaxation:
    option: str
    relax: tuple[Slack, ...]

    def canonical(self) -> dict[str, object]:
        return {"option": self.option, "relax": [item.canonical() for item in self.relax]}


@dataclass(frozen=True, slots=True)
class OptionsResult:
    currency: str
    priority: Priority
    evaluations: tuple[OptionEvaluation, ...]
    feasible: tuple[str, ...]
    dominated: tuple[str, ...]
    pareto: tuple[str, ...]
    ranking: tuple[RankEntry, ...]
    binding: tuple[Binding, ...]
    reference: str | None
    opportunities: tuple[str, ...]
    no_feasible_option: bool
    relaxations: tuple[Relaxation, ...]
    minimal_relaxation: Relaxation | None

    def canonical(self) -> dict[str, object]:
        return {
            "method_version": OPTIONS_METHOD_VERSION,
            "currency": self.currency,
            "priority": self.priority.value,
            "evaluations": [item.canonical() for item in self.evaluations],
            "feasible": list(self.feasible),
            "dominated": list(self.dominated),
            "pareto": list(self.pareto),
            "ranking": [item.canonical() for item in self.ranking],
            "binding": [item.canonical() for item in self.binding],
            "reference": self.reference,
            "opportunities": list(self.opportunities),
            "no_feasible_option": self.no_feasible_option,
            "relaxations": [item.canonical() for item in self.relaxations],
            "minimal_relaxation": (
                None if self.minimal_relaxation is None else self.minimal_relaxation.canonical()
            ),
        }


def _margins(option: OptionCandidate, constraints: Constraints, currency: str) -> list[Slack]:
    """Signed margins: `limit - use` per constraint (negative means violated)."""
    margins: list[Slack] = []
    if constraints.budget_ceiling is not None:
        margins.append(
            Slack(BUDGET, _sub(constraints.budget_ceiling.amount, option.cost.amount), currency)
        )
    if constraints.must_finish_by is not None:
        margins.append(
            Slack(DEADLINE, Decimal(constraints.must_finish_by - option.finish), MINUTES)
        )
    for resource in sorted(constraints.resource_caps):
        use = option.resources.get(resource, 0)
        margins.append(
            Slack(f"resource:{resource}", Decimal(constraints.resource_caps[resource] - use), UNITS)
        )
    return margins


def _dominates(left: OptionEvaluation, right: OptionEvaluation) -> bool:
    no_worse = left.cost <= right.cost and left.finish <= right.finish
    return no_worse and (left.cost < right.cost or left.finish < right.finish)


def _excess_dominates(left: Relaxation, right: Relaxation, keys: Sequence[str]) -> bool:
    """`left` needs no more relaxation than `right` on every key, and less on one."""
    lhs = {item.constraint: item.amount for item in left.relax}
    rhs = {item.constraint: item.amount for item in right.relax}
    pairs = [(lhs.get(key, Decimal(0)), rhs.get(key, Decimal(0))) for key in keys]
    return all(a <= b for a, b in pairs) and any(a < b for a, b in pairs)


def evaluate_options(request: OptionRequest) -> AnalysisReceipt[OptionsResult]:
    inputs = tuple(item.source for item in request.options if item.source is not None)

    def refused(refusal: AnalysisRefusal) -> AnalysisReceipt[OptionsResult]:
        return AnalysisReceipt(
            method=OPTIONS_METHOD,
            method_version=OPTIONS_METHOD_VERSION,
            basis=AnalysisBasis.DETERMINISTIC_CONDITIONAL,
            status=refusal.status,
            as_of=None,
            inputs=inputs,
            assumptions=(),
            refusal=refusal,
            result=None,
        )

    if not request.options:
        return refused(AnalysisRefusal(AnalysisRefusalReason.EMPTY_OPTION_SET))
    constraints = request.constraints
    currencies = {item.cost.currency for item in request.options}
    if constraints.budget_ceiling is not None:
        currencies.add(constraints.budget_ceiling.currency)
    if len(currencies) > 1:
        return refused(
            AnalysisRefusal(AnalysisRefusalReason.MIXED_UNITS, tuple(sorted(currencies)))
        )
    currency = currencies.pop()

    def key(item: OptionEvaluation) -> tuple[Decimal, Decimal]:
        if request.priority is Priority.FINISH_FIRST:
            return (Decimal(item.finish), item.cost)
        return (item.cost, Decimal(item.finish))

    drafts: list[OptionEvaluation] = []
    for option in sorted(request.options, key=lambda item: item.name):
        margins = _margins(option, constraints, currency)
        violations = tuple(
            Slack(item.constraint, -item.amount, item.unit) for item in margins if item.amount < 0
        )
        drafts.append(
            OptionEvaluation(
                name=option.name,
                cost=option.cost.amount,
                finish=option.finish,
                feasible=not violations,
                violations=violations,
                slack=() if violations else tuple(margins),
                dominated_by=(),
            )
        )
    feasible = [item for item in drafts if item.feasible]
    evaluations = tuple(
        OptionEvaluation(
            name=item.name,
            cost=item.cost,
            finish=item.finish,
            feasible=item.feasible,
            violations=item.violations,
            slack=item.slack,
            dominated_by=tuple(
                other.name for other in feasible if item.feasible and _dominates(other, item)
            ),
        )
        for item in drafts
    )
    feasible = [item for item in evaluations if item.feasible]
    ordered = sorted(feasible, key=lambda item: (key(item), item.name))
    ranking: list[RankEntry] = []
    for position, item in enumerate(ordered, start=1):
        tied = tuple(
            other.name for other in ordered if other is not item and key(other) == key(item)
        )
        rank = ranking[-1].rank if ranking and key(ordered[position - 2]) == key(item) else position
        ranking.append(RankEntry(rank, item.name, tied))
    binding: list[Binding] = []
    if ordered:
        top = key(ordered[0])
        better = [item for item in evaluations if not item.feasible and key(item) < top]
        constraint_keys = sorted({v.constraint for item in better for v in item.violations})
        binding = [
            Binding(
                name,
                tuple(
                    item.name
                    for item in better
                    if any(v.constraint == name for v in item.violations)
                ),
            )
            for name in constraint_keys
        ]
    opportunities: tuple[str, ...] = ()
    if request.reference is not None:
        reference = next(item for item in evaluations if item.name == request.reference)
        opportunities = tuple(item.name for item in feasible if _dominates(item, reference))
    relaxations: tuple[Relaxation, ...] = ()
    minimal: Relaxation | None = None
    if not feasible:
        candidates = [Relaxation(item.name, item.violations) for item in evaluations]
        all_keys = sorted({v.constraint for item in candidates for v in item.relax})
        relaxations = tuple(
            item
            for item in candidates
            if not any(_excess_dominates(other, item, all_keys) for other in candidates)
        )
        by_name = {item.name: item for item in evaluations}
        minimal = min(
            relaxations,
            key=lambda item: (len(item.relax), key(by_name[item.option]), item.option),
        )
    return AnalysisReceipt(
        method=OPTIONS_METHOD,
        method_version=OPTIONS_METHOD_VERSION,
        basis=AnalysisBasis.DETERMINISTIC_CONDITIONAL,
        status=CalculationStatus.CONDITIONAL,
        as_of=None,
        inputs=inputs,
        assumptions=(
            HYPOTHETICAL,
            *request.assumptions,
            *(
                f"unversioned option: {item.name}"
                for item in request.options
                if item.source is None
            ),
        ),
        refusal=None,
        result=OptionsResult(
            currency=currency,
            priority=request.priority,
            evaluations=evaluations,
            feasible=tuple(item.name for item in feasible),
            dominated=tuple(item.name for item in feasible if item.dominated_by),
            pareto=tuple(item.name for item in ordered if not item.dominated_by),
            ranking=tuple(ranking),
            binding=tuple(binding),
            reference=request.reference,
            opportunities=opportunities,
            no_feasible_option=not feasible,
            relaxations=relaxations,
            minimal_relaxation=minimal,
        ),
    )


@dataclass(frozen=True, slots=True)
class ScenarioOptions:
    """Options read from a WP04 comparison, with that receipt's assumptions."""

    options: tuple[OptionCandidate, ...]
    assumptions: tuple[str, ...]


def options_from_scenarios(
    receipt: CalculationReceipt[ScenarioComparisonResult],
    costs: Mapping[str, Money],
    resources: Mapping[str, Mapping[str, int]] | None = None,
) -> ScenarioOptions | AnalysisRefusal:
    """One option per computed outcome (no-action included), finish from the run."""
    if receipt.result is None:
        reason = "unknown" if receipt.refusal is None else receipt.refusal.reason.value
        return AnalysisRefusal(AnalysisRefusalReason.DURATION_EFFECT_REFUSED, (reason,))
    outcomes = (receipt.result.no_action, *receipt.result.alternatives)
    computed = {item.name: item for item in outcomes if item.finish is not None}
    refused_named = sorted(name for name in costs if name not in computed)
    if refused_named:
        return AnalysisRefusal(AnalysisRefusalReason.DURATION_EFFECT_REFUSED, tuple(refused_named))
    unpriced = sorted(name for name in computed if name not in costs)
    if unpriced:
        return AnalysisRefusal(AnalysisRefusalReason.COST_MISSING, tuple(unpriced))
    demand = resources or {}
    options = []
    for name in sorted(computed):
        finish = computed[name].finish
        if finish is None:  # filtered above
            raise AssertionError("a computed outcome has a finish")
        options.append(
            OptionCandidate(
                name=name,
                cost=costs[name],
                finish=finish,
                resources=dict(demand.get(name, {})),
                source=InputRef(
                    "sci_calculation_receipt", f"{receipt.method}:{name}", receipt.digest
                ),
            )
        )
    return ScenarioOptions(tuple(options), receipt.assumptions)

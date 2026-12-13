"""SCI-WP06: constrained option evaluation (SCI-T038, SCI-T040).

Oracles are hand-derived in the comments. All data is synthetic.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

import pytest

from my_pa.domain.sci.receipt import (
    AnalyticalClass,
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    InputRef,
    Refusal,
    RefusalReason,
    refused_receipt,
    reportable_receipt,
)
from my_pa.domain.sci.scenarios import ScenarioComparisonResult, ScenarioOutcome
from my_pa.domain.sci_forecast.envelope import (
    AnalysisBasis,
    AnalysisReceipt,
    AnalysisRefusal,
    AnalysisRefusalReason,
)
from my_pa.domain.sci_forecast.options import (
    HYPOTHETICAL,
    Binding,
    Constraints,
    Money,
    OptionCandidate,
    OptionRequest,
    OptionsResult,
    Priority,
    RankEntry,
    ScenarioOptions,
    Slack,
    evaluate_options,
    options_from_scenarios,
)


def usd(amount: int | str) -> Money:
    return Money(Decimal(amount), "USD")


def option(name: str, cost: int | str, finish: int, crew: int = 2) -> OptionCandidate:
    return OptionCandidate(
        name, usd(cost), finish, {"crew": crew}, InputRef("synthetic_fixture", name, "v1")
    )


# A: 100 @ 1000, B: 80 @ 1200, C: 120 @ 900 with 4 crew, D: 130 @ 1100,
# no_action: 90 @ 1500. Budget 125, finish by 1300, crew cap 3.
OPTIONS: Final = (
    option("A", 100, 1000),
    option("B", 80, 1200),
    option("C", 120, 900, crew=4),
    option("D", 130, 1100),
    option("no_action", 90, 1500, crew=0),
)
LIMITS: Final = Constraints(usd(125), 1300, {"crew": 3})


def run(
    options: tuple[OptionCandidate, ...] = OPTIONS,
    priority: Priority = Priority.FINISH_FIRST,
    constraints: Constraints = LIMITS,
    reference: str | None = "no_action",
) -> AnalysisReceipt[OptionsResult]:
    return evaluate_options(OptionRequest(options, constraints, priority, reference))


def test_feasible_dominated_pareto_and_ranking() -> None:
    receipt = run()
    result = receipt.result
    assert result is not None
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert receipt.basis is AnalysisBasis.DETERMINISTIC_CONDITIONAL
    assert HYPOTHETICAL in receipt.assumptions
    assert result.feasible == ("A", "B")
    assert result.dominated == ()
    assert result.pareto == ("A", "B")
    assert result.ranking == (RankEntry(1, "A", ()), RankEntry(2, "B", ()))
    by_name = {item.name: item for item in result.evaluations}
    assert by_name["A"].slack == (
        Slack("budget", Decimal(25), "USD"),
        Slack("must_finish_by", Decimal(300), "minutes"),
        Slack("resource:crew", Decimal(1), "units"),
    )
    assert by_name["C"].violations == (Slack("resource:crew", Decimal(1), "units"),)
    assert by_name["D"].violations == (Slack("budget", Decimal(5), "USD"),)
    assert by_name["no_action"].violations == (Slack("must_finish_by", Decimal(200), "minutes"),)
    assert result.no_feasible_option is False
    assert result.relaxations == ()
    assert result.minimal_relaxation is None


def test_the_binding_constraint_names_the_better_option_it_excludes() -> None:
    finish_first = run().result
    assert finish_first is not None
    # C finishes at 900, before A's 1000, but needs 4 crew against a cap of 3.
    assert finish_first.binding == (Binding("resource:crew", ("C",)),)
    cost_first = run(priority=Priority.COST_FIRST).result
    assert cost_first is not None
    assert cost_first.ranking[0] == RankEntry(1, "B", ())
    # Nothing infeasible is cheaper than B (80): no constraint binds.
    assert cost_first.binding == ()


def test_a_cheaper_infeasible_option_binds_on_the_deadline() -> None:
    cheap_late = option("E", 50, 1400)
    result = run((*OPTIONS, cheap_late), priority=Priority.COST_FIRST).result
    assert result is not None
    assert result.binding == (Binding("must_finish_by", ("E",)),)


def test_dominated_feasible_options_name_who_dominates_them() -> None:
    limits = Constraints(usd(200), 1300, {"crew": 3})
    result = run(constraints=limits).result
    assert result is not None
    # D (130 @ 1100) is beaten by A (100 @ 1000).
    by_name = {item.name: item for item in result.evaluations}
    assert by_name["D"].dominated_by == ("A",)
    assert result.dominated == ("D",)
    assert "D" not in result.pareto


def test_opportunity_is_a_feasible_option_that_dominates_the_reference() -> None:
    result = run().result
    assert result is not None
    # B (80 @ 1200) is cheaper and earlier than no_action (90 @ 1500); A costs more.
    assert result.opportunities == ("B",)
    none = run(reference=None).result
    assert none is not None and none.opportunities == ()


def test_ties_share_a_rank_and_are_named() -> None:
    twins = (option("P", 100, 1000), option("Q", 100, 1000), option("R", 100, 1100))
    result = run(twins, reference=None).result
    assert result is not None
    assert result.ranking == (
        RankEntry(1, "P", ("Q",)),
        RankEntry(1, "Q", ("P",)),
        RankEntry(3, "R", ()),
    )
    assert result.pareto == ("P", "Q")
    assert result.dominated == ("R",)


def test_no_feasible_option_reports_the_minimal_relaxations() -> None:
    # X: 10 over budget. Y: 100 minutes late. Z: 20 over and 50 late (X needs less of both).
    # W: 10 over and 30 late (X needs as much budget and less time).
    infeasible = (
        option("X", 135, 1000),
        option("Y", 100, 1400),
        option("Z", 145, 1350),
        option("W", 135, 1330),
    )
    receipt = run(infeasible, reference=None)
    result = receipt.result
    assert result is not None
    assert result.no_feasible_option is True
    assert result.feasible == () and result.ranking == () and result.binding == ()
    assert [item.option for item in result.relaxations] == ["X", "Y"]
    assert result.minimal_relaxation is not None
    # One constraint each; finish-first prefers X (1000) to Y (1400).
    assert result.minimal_relaxation.option == "X"
    assert result.minimal_relaxation.relax == (Slack("budget", Decimal(10), "USD"),)
    cost_first = run(infeasible, priority=Priority.COST_FIRST, reference=None).result
    assert cost_first is not None and cost_first.minimal_relaxation is not None
    assert cost_first.minimal_relaxation.option == "Y"  # 100 is cheaper than 135


def test_without_constraints_everything_is_feasible() -> None:
    result = run(constraints=Constraints()).result
    assert result is not None
    assert result.feasible == ("A", "B", "C", "D", "no_action")
    assert result.pareto == ("C", "A", "B")
    assert result.binding == ()


def test_input_order_does_not_change_the_receipt() -> None:
    forward = run()
    backward = run(tuple(reversed(OPTIONS)))
    assert forward == backward
    assert forward.digest == backward.digest


def test_one_cost_changes_the_digest() -> None:
    changed = (option("A", "100.01", 1000), *OPTIONS[1:])
    assert run(changed).digest != run().digest


def test_decimal_costs_are_exact() -> None:
    result = run(
        (option("A", "124.99", 1000), option("B", "125.000001", 1000)), reference=None
    ).result
    assert result is not None
    by_name = {item.name: item for item in result.evaluations}
    assert by_name["A"].slack[0] == Slack("budget", Decimal("0.01"), "USD")
    assert by_name["B"].violations == (Slack("budget", Decimal("0.000001"), "USD"),)


def test_long_decimal_margins_are_not_rounded() -> None:
    ceiling = Money(Decimal("10000000000000000000000000000.01"), "USD")
    result = run(
        (option("A", "0.001", 1000),), constraints=Constraints(ceiling), reference=None
    ).result
    assert result is not None
    assert result.evaluations[0].slack == (
        Slack("budget", Decimal("10000000000000000000000000000.009"), "USD"),
    )


def test_a_constraint_met_exactly_is_feasible_with_zero_slack() -> None:
    result = run((option("A", 125, 1300, crew=3),), reference=None).result
    assert result is not None
    assert result.feasible == ("A",)
    assert result.evaluations[0].slack == (
        Slack("budget", Decimal(0), "USD"),
        Slack("must_finish_by", Decimal(0), "minutes"),
        Slack("resource:crew", Decimal(0), "units"),
    )


def test_an_empty_set_is_refused() -> None:
    receipt = run((), reference=None)
    assert receipt.result is None
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.EMPTY_OPTION_SET


def test_mixed_currencies_are_refused() -> None:
    euro = OptionCandidate("E", Money(Decimal(1), "EUR"), 1000)
    receipt = run((*OPTIONS, euro))
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.MIXED_UNITS
    assert receipt.refusal.detail == ("EUR", "USD")
    budget = run(constraints=Constraints(Money(Decimal(1), "CAD")))
    assert budget.refusal is not None
    assert budget.refusal.reason is AnalysisRefusalReason.MIXED_UNITS


def test_an_unversioned_option_is_stated() -> None:
    bare = OptionCandidate("U", usd(1), 1000)
    receipt = run((bare,), reference=None)
    assert "unversioned option: U" in receipt.assumptions


@pytest.mark.parametrize(
    "build",
    [
        lambda: OptionRequest((option("A", 1, 1), option("A", 2, 2)), LIMITS, Priority.COST_FIRST),
        lambda: OptionRequest((option("A", 1, 1),), LIMITS, Priority.COST_FIRST, "missing"),
        lambda: Money(Decimal("NaN"), "USD"),
        lambda: Money(Decimal(1), "usd"),
        lambda: Money(Decimal("1" * 61), "USD"),
        lambda: Money(Decimal("1E-31"), "USD"),
        lambda: Money(1.5, "USD"),  # type: ignore[arg-type]
        lambda: OptionCandidate("A", usd(1), 1, {"crew": -1}),
        lambda: OptionCandidate("bad name", usd(1), 1),
        lambda: OptionCandidate("A", usd(1), 1.0),  # type: ignore[arg-type]
        lambda: Constraints(resource_caps={"crew": -1}),
        lambda: Constraints(must_finish_by=1.0),  # type: ignore[arg-type]
    ],
)
def test_malformed_requests_are_rejected(build: object) -> None:
    with pytest.raises(ValueError):
        build()  # type: ignore[operator]


# --- reuse of the SCI-WP04 scenario comparison receipt ---------------------------------------


def comparison(*, refuse_b: bool = False) -> CalculationReceipt[ScenarioComparisonResult]:
    base = ScenarioOutcome("no_action", CalculationStatus.EXACT, finish=1500)
    a = ScenarioOutcome("expedite", CalculationStatus.CONDITIONAL, finish=1000)
    refusal = Refusal(RefusalReason.CHANGE_SET_REFUSED, ("0:unknown_op",))
    b = (
        ScenarioOutcome("resequence", refusal.status, refusal)
        if refuse_b
        else ScenarioOutcome("resequence", CalculationStatus.CONDITIONAL, finish=1200)
    )
    return reportable_receipt(
        method="sci.scenario_compare",
        method_version="sci-scenario-compare-v1",
        analytical_class=AnalyticalClass.DETERMINISTIC_CONDITIONAL,
        authority=AuthorityClass.WORKING_SCHEDULE,
        as_of=0,
        inputs=[InputRef("synthetic_fixture", "schedule", "v1")],
        calendars=[],
        engine_version="synthetic",
        assumptions=["alternatives are hypothetical change sets; feasibility is not approval"],
        gaps=[],
        result=ScenarioComparisonResult(0, base, (a, b)),
    )


COSTS: Final = {"no_action": usd(0), "expedite": usd(40), "resequence": usd(10)}


def test_options_read_their_finish_from_a_scenario_comparison() -> None:
    source = comparison()
    read = options_from_scenarios(source, COSTS, {"expedite": {"crew": 4}})
    assert isinstance(read, ScenarioOptions)
    options = read.options
    assert [(item.name, item.finish) for item in options] == [
        ("expedite", 1000),
        ("no_action", 1500),
        ("resequence", 1200),
    ]
    assert all(item.source is not None and item.source.version == source.digest for item in options)
    request = OptionRequest(
        options,
        Constraints(usd(50), 1300, {"crew": 3}),
        Priority.FINISH_FIRST,
        "no_action",
        read.assumptions,
    )
    result = evaluate_options(request).result
    assert result is not None
    assert result.ranking[0].name == "resequence"
    assert result.binding == (Binding("resource:crew", ("expedite",)),)
    # resequence (10 @ 1200) finishes earlier than no_action (0 @ 1500) but costs more.
    assert result.opportunities == ()
    assert result.feasible == ("resequence",)


def test_a_refused_alternative_cannot_be_priced() -> None:
    read = options_from_scenarios(comparison(refuse_b=True), COSTS)
    assert isinstance(read, AnalysisRefusal)
    assert read.reason is AnalysisRefusalReason.DURATION_EFFECT_REFUSED
    assert read.detail == ("resequence",)


def test_an_unpriced_outcome_is_refused() -> None:
    costs = {"no_action": usd(0), "expedite": usd(40)}
    read = options_from_scenarios(comparison(), costs)
    assert isinstance(read, AnalysisRefusal)
    assert read.reason is AnalysisRefusalReason.COST_MISSING
    assert read.detail == ("resequence",)


def test_a_refused_comparison_gives_no_options() -> None:
    refused: CalculationReceipt[ScenarioComparisonResult] = refused_receipt(
        method="sci.scenario_compare",
        method_version="sci-scenario-compare-v1",
        authority=None,
        as_of=None,
        inputs=[],
        calendars=[],
        engine_version=None,
        refusal=Refusal(RefusalReason.AUTHORITY_MISSING),
    )
    read = options_from_scenarios(refused, COSTS)
    assert isinstance(read, AnalysisRefusal)
    assert read.reason is AnalysisRefusalReason.DURATION_EFFECT_REFUSED
    assert read.detail == ("authority_missing",)

"""SCI-WP06 slice 2: portfolio ranking and exposure synthesis (SCI-T039).

Oracles are hand-derived in the comments. All data is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Final

import pytest

from my_pa.domain.sci.receipt import CalculationStatus, InputRef
from my_pa.domain.sci_forecast.envelope import AnalysisBasis
from my_pa.domain.sci_forecast.options import Money
from my_pa.domain.sci_incremental.vocabulary import Severity
from my_pa.domain.sci_portfolio.ranking import (
    PORTFOLIO_SCOPE,
    Abstention,
    AbstentionReason,
    ConfidenceClass,
    Criterion,
    CurrencyTotal,
    ExposureItem,
    Flag,
    Incomparable,
    NotComparablePair,
    Precedence,
    RankingRequest,
    RankingResult,
    TimeToConsequence,
    TimeUnit,
    Unpriced,
    rank_portfolio,
)
from my_pa.domain.sci_portfolio.receipt import PortfolioReceipt, PortfolioRefusalReason

NOW: Final = 10_000
DAYS: Final = TimeUnit.BUSINESS_DAYS
MINUTES: Final = TimeUnit.BUSINESS_MINUTES
DET: Final = ConfidenceClass.DETERMINISTIC_CONDITIONAL


def usd(amount: int | str) -> Money:
    return Money(Decimal(amount), "USD")


def item(
    ref: str,
    project: str,
    severity: Severity,
    days: int,
    exposure: Money | Unpriced,
    *,
    as_of: int = 9_500,
    conditional: bool = False,
    unit: TimeUnit = DAYS,
    confidence: ConfidenceClass = DET,
) -> ExposureItem:
    return ExposureItem(
        ref=ref,
        project=project,
        severity=severity,
        time_to_consequence=TimeToConsequence(days, unit),
        exposure=exposure,
        confidence=confidence,
        as_of=as_of,
        conditional=conditional,
        source=InputRef("synthetic_fixture", ref, "v1"),
    )


# A: 3 days, USD 500, high. B: 5 days, USD 200, critical. C: 3 days, USD 500,
# medium, conditional. D: 3 days, unpriced, low. E: 10 days, EUR 900, high.
# F is stale (age 2000 > 1000); G is dated after the evaluation instant.
ITEMS: Final = (
    item("A", "p1", Severity.HIGH, 3, usd(500)),
    item("B", "p1", Severity.CRITICAL, 5, usd(200)),
    item("C", "p2", Severity.MEDIUM, 3, usd(500), conditional=True),
    item("D", "p2", Severity.LOW, 3, Unpriced("no_estimate")),
    item("E", "p2", Severity.HIGH, 10, Money(Decimal(900), "EUR")),
    item("F", "p1", Severity.CRITICAL, 1, usd(10_000), as_of=8_000),
    item("G", "p2", Severity.CRITICAL, 1, usd(10_000), as_of=10_001),
)


def rank(items: tuple[ExposureItem, ...], per_day: int | None = None) -> RankingResult:
    receipt = rank_portfolio(RankingRequest(items, NOW, 1_000, per_day))
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert receipt.basis is AnalysisBasis.DETERMINISTIC_CONDITIONAL
    assert receipt.result is not None
    return receipt.result


def by_ref(result: RankingResult) -> dict[str, tuple[int, tuple[str, ...]]]:
    return {entry.ref: (entry.rank, entry.tied_with) for entry in result.ranking}


def test_ranking_follows_the_documented_criteria_with_typed_rationale() -> None:
    # A vs C: same time and USD 500, severity high beats medium -> A ahead.
    # D is unpriced: equal time to A and C, so exposure cannot compare them.
    # D has nothing strictly ahead -> rank 1 alongside A, without a tie.
    # B (5 days) is behind A, C, D on time; E (10 days) is behind all four.
    result = rank(ITEMS)
    assert [(entry.ref, entry.rank) for entry in result.ranking] == [
        ("A", 1),
        ("D", 1),
        ("C", 2),
        ("B", 4),
        ("E", 5),
    ]
    entries = {entry.ref: entry for entry in result.ranking}
    assert entries["C"].ahead == (Precedence("A", Criterion.SEVERITY),)
    assert entries["B"].ahead == (
        Precedence("A", Criterion.TIME_TO_CONSEQUENCE),
        Precedence("C", Criterion.TIME_TO_CONSEQUENCE),
        Precedence("D", Criterion.TIME_TO_CONSEQUENCE),
    )
    assert entries["A"].not_comparable_with == (Incomparable("D", Criterion.EXPOSURE),)
    assert entries["D"].not_comparable_with == (
        Incomparable("A", Criterion.EXPOSURE),
        Incomparable("C", Criterion.EXPOSURE),
    )
    assert entries["C"].flags == (Flag.CONDITIONAL_INPUT,)
    assert entries["D"].flags == (Flag.UNPRICED,)
    assert entries["A"].flags == ()
    assert result.rank_one == ("A", "D")


def test_not_comparable_is_reported_instead_of_a_forced_total_order() -> None:
    result = rank(ITEMS)
    assert result.total_order is False
    assert result.not_comparable == (
        NotComparablePair("A", "D", Criterion.EXPOSURE),
        NotComparablePair("C", "D", Criterion.EXPOSURE),
    )


def test_stale_and_future_items_abstain_and_are_never_added() -> None:
    result = rank(ITEMS)
    assert result.abstained == (
        Abstention("F", "p1", AbstentionReason.STALE, 2_000),
        Abstention("G", "p2", AbstentionReason.AS_OF_AFTER_EVALUATION, -1),
    )
    assert "F" not in by_ref(result) and "G" not in by_ref(result)
    # F and G carry USD 10,000 each; neither reaches a subtotal.
    assert result.portfolio.subtotals == (
        CurrencyTotal("EUR", Decimal(900), 1),
        CurrencyTotal("USD", Decimal(1_200), 3),
    )
    assert result.portfolio.abstained == ("F", "G")


def test_the_staleness_bound_is_inclusive() -> None:
    edge = item("H", "p1", Severity.LOW, 1, usd(1), as_of=NOW - 1_000)
    assert by_ref(rank((edge,))) == {"H": (1, ())}


def test_exposure_is_added_only_within_one_currency() -> None:
    result = rank(ITEMS)
    p1, p2 = result.projects
    # p1: A 500 + B 200 USD; one currency, nothing unpriced.
    assert p1.scope == "p1"
    assert p1.total == CurrencyTotal("USD", Decimal(700), 2)
    assert p1.not_added == () and p1.unpriced == () and p1.complete
    assert p1.abstained == ("F",)
    # p2: C 500 USD, E 900 EUR, D unpriced -> separate subtotals, refused total.
    assert p2.subtotals == (
        CurrencyTotal("EUR", Decimal(900), 1),
        CurrencyTotal("USD", Decimal(500), 1),
    )
    assert p2.total is None
    assert p2.not_added == ("EUR", "USD")
    assert p2.unpriced == ("D",)
    assert not p2.complete
    assert result.portfolio.scope == PORTFOLIO_SCOPE
    assert result.portfolio.total is None
    assert result.portfolio.not_added == ("EUR", "USD")
    canonical = result.portfolio.canonical()
    assert canonical["unpriced_count"] == 1


def test_an_all_unpriced_scope_has_no_total_never_zero() -> None:
    result = rank((item("U", "p9", Severity.LOW, 1, Unpriced("pending_quote")),))
    scope = result.projects[0]
    assert scope.subtotals == () and scope.total is None
    assert scope.unpriced == ("U",) and not scope.complete


def test_two_unpriced_items_are_not_comparable_not_tied() -> None:
    result = rank(
        (
            item("U1", "p1", Severity.CRITICAL, 2, Unpriced("pending_quote")),
            item("U2", "p1", Severity.LOW, 2, Unpriced("pending_quote")),
        )
    )
    assert result.not_comparable == (NotComparablePair("U1", "U2", Criterion.EXPOSURE),)
    assert by_ref(result) == {"U1": (1, ()), "U2": (1, ())}


def test_exact_decimal_addition() -> None:
    result = rank(
        (
            item("X", "p1", Severity.LOW, 1, usd("0.1")),
            item("Y", "p1", Severity.LOW, 2, usd("0.2")),
        )
    )
    assert result.portfolio.total == CurrencyTotal("USD", Decimal("0.3"), 2)
    assert result.portfolio.canonical()["total"] == {
        "currency": "USD",
        "amount": "0.3",
        "item_count": 2,
    }


def test_full_equality_is_a_stated_tie() -> None:
    result = rank(
        (
            item("T1", "p1", Severity.HIGH, 2, usd(100)),
            item("T2", "p2", Severity.HIGH, 2, usd(100)),
            item("T3", "p2", Severity.HIGH, 4, usd(100)),
        )
    )
    assert by_ref(result) == {"T1": (1, ("T2",)), "T2": (1, ("T1",)), "T3": (3, ())}
    assert result.total_order is True


def test_mixed_time_units_are_not_comparable_without_a_conversion() -> None:
    day = item("X", "p1", Severity.LOW, 1, usd(1))
    minutes = item("Y", "p1", Severity.LOW, 300, usd(1), unit=MINUTES)
    result = rank((day, minutes))
    assert result.not_comparable == (NotComparablePair("X", "Y", Criterion.TIME_TO_CONSEQUENCE),)
    # 1 day = 480 minutes > 300 -> Y first; 1 day = 240 minutes < 300 -> X first.
    assert rank((day, minutes), per_day=480).rank_one == ("Y",)
    assert rank((day, minutes), per_day=240).rank_one == ("X",)


def test_mechanism_an_earlier_consequence_takes_rank_one() -> None:
    # F005 positive mechanism: B moves from 5 days to 1 day -> rank 1 alone.
    base = rank(ITEMS)
    assert base.rank_one == ("A", "D")
    moved = rank(
        tuple(
            replace(x, time_to_consequence=TimeToConsequence(1, DAYS)) if x.ref == "B" else x
            for x in ITEMS
        )
    )
    assert moved.rank_one == ("B",)
    assert by_ref(moved)["A"] == (2, ())


def test_mechanism_pricing_the_unknown_resolves_not_comparable() -> None:
    # D priced at USD 600 > 500: D ahead of A and C, and the order is total.
    priced = rank(tuple(replace(x, exposure=usd(600)) if x.ref == "D" else x for x in ITEMS))
    assert priced.total_order is True
    assert priced.rank_one == ("D",)
    assert by_ref(priced)["A"] == (2, ())
    assert priced.projects[1].unpriced == ()


def test_reordering_the_input_gives_an_identical_digest() -> None:
    forward = rank_portfolio(RankingRequest(ITEMS, NOW, 1_000))
    backward = rank_portfolio(RankingRequest(tuple(reversed(ITEMS)), NOW, 1_000))
    assert forward.digest == backward.digest
    assert forward.canonical() == backward.canonical()
    moved = rank_portfolio(RankingRequest((replace(ITEMS[0], as_of=9_501), *ITEMS[1:]), NOW, 1_000))
    assert moved.digest != forward.digest


def test_empty_input_is_refused_with_no_result() -> None:
    receipt: PortfolioReceipt[RankingResult] = rank_portfolio(RankingRequest((), NOW, 1_000))
    assert receipt.result is None
    assert receipt.refusal is not None
    assert receipt.refusal.reason is PortfolioRefusalReason.EMPTY_INPUT
    assert receipt.status is CalculationStatus.UNSUPPORTED


def test_every_item_abstaining_leaves_an_empty_ranking() -> None:
    result = rank((ITEMS[5], ITEMS[6]))
    assert result.ranking == () and result.rank_one == ()
    assert result.portfolio.total is None and not result.portfolio.complete


def test_unversioned_items_are_named_in_the_assumptions() -> None:
    bare = replace(ITEMS[0], source=None)
    receipt = rank_portfolio(RankingRequest((bare,), NOW, 1_000, 480))
    assert "unversioned item: A" in receipt.assumptions
    assert "one business day is 480 business minutes" in receipt.assumptions


@pytest.mark.parametrize(
    "build",
    [
        lambda: item("A", "p1", Severity.LOW, 1, usd(-1)),
        lambda: item("A", "p1", Severity.LOW, -1, usd(1)),
        lambda: item("A", "p 1", Severity.LOW, 1, usd(1)),
        lambda: replace(ITEMS[0], severity="urgent"),  # type: ignore[arg-type]
        lambda: replace(ITEMS[0], as_of="9500"),  # type: ignore[arg-type]
        lambda: replace(ITEMS[0], exposure=Decimal(5)),  # type: ignore[arg-type]
        lambda: Unpriced(""),
        lambda: RankingRequest((ITEMS[0], ITEMS[0]), NOW, 1_000),
        lambda: RankingRequest(ITEMS, NOW, -1),
        lambda: RankingRequest(ITEMS, NOW, 1_000, 0),
    ],
)
def test_malformed_inputs_fail_closed(build: object) -> None:
    with pytest.raises(ValueError):
        build()  # type: ignore[operator]


def test_equal_time_different_currencies_are_not_comparable() -> None:
    # Same 2 days; USD 500 vs EUR 900 cannot be ordered by amount.
    result = rank(
        (
            item("M", "p1", Severity.LOW, 2, usd(500)),
            item("N", "p1", Severity.CRITICAL, 2, Money(Decimal(900), "EUR")),
        )
    )
    assert result.not_comparable == (NotComparablePair("M", "N", Criterion.EXPOSURE),)
    assert result.rank_one == ("M", "N")

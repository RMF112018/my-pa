"""SCI-R039: portfolio ranking and exposure synthesis.

Method (`sci-portfolio-ranking-v1`), exact and deterministic. Each item is a
situation or exposure in one project, with a stable `ref`, a severity token
(the SCI-WP10 `Severity` vocabulary), a time to consequence (an integer amount
in `business_minutes` or `business_days`), an exposure (a `Money` amount of at
least zero, or a typed `Unpriced` with its reason), a confidence class, an
`as_of` instant and an optional `conditional` mark.

**Admission.** An item whose `as_of` is more than `max_age` before the
request's `evaluated_at` is **stale**; one whose `as_of` is after
`evaluated_at` cannot be placed. Both are abstained: listed with their reason,
never ranked and never added into an exposure total. A `conditional` item, a
`statistical_uncalibrated` one and an unpriced one are ranked but flagged.

**Criteria (lexicographic, in this order).** Item `a` ranks ahead of `b` on the
first criterion that separates them:

1. `time_to_consequence`: the earlier consequence ranks ahead. Two amounts in
   the same unit compare directly; `business_days` compare with
   `business_minutes` only through the request's `minutes_per_business_day`.
   Without it the two units are **not comparable**.
2. `exposure`: the larger amount ranks ahead, only between two priced
   exposures in the same currency. A different currency, or an unpriced
   exposure on either side (including both), is **not comparable**: an unknown
   exposure is never treated as zero or as equal.
3. `severity`: `critical`, then `high`, `medium`, `low`.

The first criterion that cannot compare the pair ends the comparison: the pair
is recorded as not comparable at that criterion, and no later criterion is
consulted. Equal on all three is a **tie**. This lexicographic product of
per-criterion orders is a strict partial order, so it is transitive and the
result does not depend on input order.

**Rank.** An item's rank is one plus the number of items strictly ahead of it.
With a total order this is the competition rank (1, 1, 3). Where pairs are not
comparable two items can share a rank without being tied; each item's
rationale names the items ahead of it (with the deciding criterion), the items
tied with it and the items it is not comparable with (with the criterion that
stopped the comparison). `total_order` is false whenever any pair is not
comparable. No total order is forced.

**Exposure synthesis.** Per project and for the whole portfolio, over ranked
items only: one subtotal per currency (exact `Decimal` addition), a `total`
only when exactly one currency is present, and otherwise the currencies it
refused to add. Unpriced items are counted and listed by ref; a scope with an
unpriced item or a refused addition is not `complete`. A scope with no priced
item has no total, never a zero.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from enum import StrEnum
from typing import Final

from my_pa.domain.sci.receipt import CalculationStatus, InputRef
from my_pa.domain.sci_forecast.envelope import AnalysisBasis, decimal_text
from my_pa.domain.sci_forecast.options import Money
from my_pa.domain.sci_incremental.vocabulary import SEVERITY_RANK, Severity
from my_pa.domain.sci_portfolio.receipt import (
    PortfolioReceipt,
    PortfolioRefusal,
    PortfolioRefusalReason,
    check_token,
)

__all__ = [
    "MAX_ITEMS",
    "PORTFOLIO_SCOPE",
    "RANKING_METHOD",
    "RANKING_METHOD_VERSION",
    "Abstention",
    "AbstentionReason",
    "ConfidenceClass",
    "Criterion",
    "CurrencyTotal",
    "ExposureItem",
    "ExposureScope",
    "Flag",
    "Incomparable",
    "NotComparablePair",
    "Precedence",
    "RankedItem",
    "RankingRequest",
    "RankingResult",
    "TimeToConsequence",
    "TimeUnit",
    "Unpriced",
    "rank_portfolio",
]

RANKING_METHOD: Final = "sci.portfolio_ranking"
RANKING_METHOD_VERSION: Final = "sci-portfolio-ranking-v1"
#: The scope name of the whole-portfolio exposure synthesis.
PORTFOLIO_SCOPE: Final = "*portfolio*"
STATED_TIMES: Final = (
    "time to consequence is compared as stated at each item's as_of; "
    "drift within max_age is not corrected"
)
#: Bounds the pairwise comparison (n squared) and keeps every sum exact.
MAX_ITEMS: Final = 500


def _add(left: Decimal, right: Decimal) -> Decimal:
    """Exact `left + right`; amounts are bounded by `Money`, so never inexact."""
    with localcontext() as context:
        context.prec = 200
        context.traps[Inexact] = True
        return left + right


class TimeUnit(StrEnum):
    BUSINESS_MINUTES = "business_minutes"
    BUSINESS_DAYS = "business_days"


class ConfidenceClass(StrEnum):
    """The uncertainty class of the receipt an item was derived from."""

    EXACT = "exact"
    DETERMINISTIC_CONDITIONAL = "deterministic_conditional"
    STATISTICAL_CONDITIONAL = "statistical_conditional"
    STATISTICAL_UNCALIBRATED = "statistical_uncalibrated"


class Criterion(StrEnum):
    TIME_TO_CONSEQUENCE = "time_to_consequence"
    EXPOSURE = "exposure"
    SEVERITY = "severity"


class Flag(StrEnum):
    CONDITIONAL_INPUT = "conditional_input"
    STATISTICAL_UNCALIBRATED = "statistical_uncalibrated"
    UNPRICED = "unpriced"


class AbstentionReason(StrEnum):
    STALE = "stale"
    AS_OF_AFTER_EVALUATION = "as_of_after_evaluation"


@dataclass(frozen=True, slots=True)
class TimeToConsequence:
    amount: int
    unit: TimeUnit

    def __post_init__(self) -> None:
        if type(self.amount) is not int or self.amount < 0:
            raise ValueError("a time to consequence is a non-negative integer")
        if not isinstance(self.unit, TimeUnit):
            raise ValueError("a time unit is a TimeUnit")

    def canonical(self) -> dict[str, object]:
        return {"amount": self.amount, "unit": self.unit.value}


@dataclass(frozen=True, slots=True)
class Unpriced:
    """An exposure with no amount; it is counted and listed, never zero."""

    reason: str

    def __post_init__(self) -> None:
        check_token(self.reason, "an unpriced reason")


@dataclass(frozen=True, slots=True)
class ExposureItem:
    ref: str
    project: str
    severity: Severity
    time_to_consequence: TimeToConsequence
    exposure: Money | Unpriced
    confidence: ConfidenceClass
    as_of: int
    conditional: bool = False
    source: InputRef | None = None

    def __post_init__(self) -> None:
        check_token(self.ref, "an item ref")
        check_token(self.project, "a project id")
        if not isinstance(self.severity, Severity):
            raise ValueError("a severity is a Severity")
        if not isinstance(self.time_to_consequence, TimeToConsequence):
            raise ValueError("a time to consequence is a TimeToConsequence")
        if isinstance(self.exposure, Money):
            if self.exposure.amount < 0:
                raise ValueError("an exposure amount is at least zero")
        elif not isinstance(self.exposure, Unpriced):
            raise ValueError("an exposure is Money or Unpriced")
        if not isinstance(self.confidence, ConfidenceClass):
            raise ValueError("a confidence is a ConfidenceClass")
        if type(self.as_of) is not int:
            raise ValueError("an as_of is an integer instant")
        if type(self.conditional) is not bool:
            raise ValueError("conditional is a bool")

    def canonical(self) -> dict[str, object]:
        exposure = self.exposure
        return {
            "ref": self.ref,
            "project": self.project,
            "severity": self.severity.value,
            "time_to_consequence": self.time_to_consequence.canonical(),
            "exposure": (
                {"amount": decimal_text(exposure.amount), "currency": exposure.currency}
                if isinstance(exposure, Money)
                else {"unpriced": exposure.reason}
            ),
            "confidence": self.confidence.value,
            "as_of": self.as_of,
            "conditional": self.conditional,
        }


@dataclass(frozen=True, slots=True)
class RankingRequest:
    items: tuple[ExposureItem, ...]
    evaluated_at: int
    max_age: int
    minutes_per_business_day: int | None = None
    assumptions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if len(self.items) > MAX_ITEMS:
            raise ValueError(f"at most {MAX_ITEMS} items")
        refs = [item.ref for item in self.items]
        if len(set(refs)) != len(refs):
            raise ValueError("item refs are unique")
        if type(self.evaluated_at) is not int:
            raise ValueError("evaluated_at is an integer instant")
        if type(self.max_age) is not int or self.max_age < 0:
            raise ValueError("max_age is a non-negative integer")
        per_day = self.minutes_per_business_day
        if per_day is not None and (type(per_day) is not int or per_day <= 0):
            raise ValueError("minutes_per_business_day is a positive integer")


@dataclass(frozen=True, slots=True)
class Precedence:
    """`ref` ranks ahead, separated by `criterion`."""

    ref: str
    criterion: Criterion

    def canonical(self) -> dict[str, object]:
        return {"ref": self.ref, "criterion": self.criterion.value}


@dataclass(frozen=True, slots=True)
class Incomparable:
    """`ref` cannot be ordered against this item; `criterion` stopped it."""

    ref: str
    criterion: Criterion

    def canonical(self) -> dict[str, object]:
        return {"ref": self.ref, "criterion": self.criterion.value}


@dataclass(frozen=True, slots=True)
class NotComparablePair:
    left: str
    right: str
    criterion: Criterion

    def canonical(self) -> dict[str, object]:
        return {"left": self.left, "right": self.right, "criterion": self.criterion.value}


@dataclass(frozen=True, slots=True)
class RankedItem:
    ref: str
    project: str
    rank: int
    ahead: tuple[Precedence, ...]
    tied_with: tuple[str, ...]
    not_comparable_with: tuple[Incomparable, ...]
    flags: tuple[Flag, ...]

    def canonical(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "project": self.project,
            "rank": self.rank,
            "ahead": [item.canonical() for item in self.ahead],
            "tied_with": list(self.tied_with),
            "not_comparable_with": [item.canonical() for item in self.not_comparable_with],
            "flags": [item.value for item in self.flags],
        }


@dataclass(frozen=True, slots=True)
class Abstention:
    ref: str
    project: str
    reason: AbstentionReason
    age: int

    def canonical(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "project": self.project,
            "reason": self.reason.value,
            "age": self.age,
        }


@dataclass(frozen=True, slots=True)
class CurrencyTotal:
    currency: str
    amount: Decimal
    item_count: int

    def canonical(self) -> dict[str, object]:
        return {
            "currency": self.currency,
            "amount": decimal_text(self.amount),
            "item_count": self.item_count,
        }


@dataclass(frozen=True, slots=True)
class ExposureScope:
    """Exposure of one project, or of the portfolio (`scope == PORTFOLIO_SCOPE`)."""

    scope: str
    subtotals: tuple[CurrencyTotal, ...]
    total: CurrencyTotal | None
    not_added: tuple[str, ...]
    unpriced: tuple[str, ...]
    abstained: tuple[str, ...]
    complete: bool

    def canonical(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "subtotals": [item.canonical() for item in self.subtotals],
            "total": None if self.total is None else self.total.canonical(),
            "not_added": list(self.not_added),
            "unpriced": list(self.unpriced),
            "unpriced_count": len(self.unpriced),
            "abstained": list(self.abstained),
            "complete": self.complete,
        }


@dataclass(frozen=True, slots=True)
class RankingResult:
    items: tuple[ExposureItem, ...]
    ranking: tuple[RankedItem, ...]
    rank_one: tuple[str, ...]
    total_order: bool
    not_comparable: tuple[NotComparablePair, ...]
    abstained: tuple[Abstention, ...]
    projects: tuple[ExposureScope, ...]
    portfolio: ExposureScope

    def canonical(self) -> dict[str, object]:
        return {
            "method_version": RANKING_METHOD_VERSION,
            "criteria": [item.value for item in Criterion],
            "items": [item.canonical() for item in self.items],
            "ranking": [item.canonical() for item in self.ranking],
            "rank_one": list(self.rank_one),
            "total_order": self.total_order,
            "not_comparable": [item.canonical() for item in self.not_comparable],
            "abstained": [item.canonical() for item in self.abstained],
            "projects": [item.canonical() for item in self.projects],
            "portfolio": self.portfolio.canonical(),
        }


def _minutes(value: TimeToConsequence, per_day: int | None) -> int | None:
    if value.unit is TimeUnit.BUSINESS_MINUTES:
        return value.amount
    return None if per_day is None else value.amount * per_day


def _sign(left: int | Decimal, right: int | Decimal) -> int:
    return (left > right) - (left < right)


def _compare(
    left: ExposureItem, right: ExposureItem, per_day: int | None
) -> tuple[int | None, Criterion]:
    """-1: `left` ahead, 1: `right` ahead, 0: tied, None: not comparable."""
    a, b = left.time_to_consequence, right.time_to_consequence
    if a.unit is b.unit:
        order = _sign(a.amount, b.amount)
    else:
        a_minutes, b_minutes = _minutes(a, per_day), _minutes(b, per_day)
        if a_minutes is None or b_minutes is None:
            return None, Criterion.TIME_TO_CONSEQUENCE
        order = _sign(a_minutes, b_minutes)
    if order:
        return order, Criterion.TIME_TO_CONSEQUENCE
    x, y = left.exposure, right.exposure
    if not isinstance(x, Money) or not isinstance(y, Money) or x.currency != y.currency:
        return None, Criterion.EXPOSURE
    order = _sign(y.amount, x.amount)
    if order:
        return order, Criterion.EXPOSURE
    return _sign(SEVERITY_RANK[left.severity], SEVERITY_RANK[right.severity]), Criterion.SEVERITY


def _flags(item: ExposureItem) -> tuple[Flag, ...]:
    flags: list[Flag] = []
    if item.conditional:
        flags.append(Flag.CONDITIONAL_INPUT)
    if item.confidence is ConfidenceClass.STATISTICAL_UNCALIBRATED:
        flags.append(Flag.STATISTICAL_UNCALIBRATED)
    if isinstance(item.exposure, Unpriced):
        flags.append(Flag.UNPRICED)
    return tuple(sorted(flags))


def _synthesize(
    scope: str, items: Sequence[ExposureItem], abstained: Sequence[Abstention]
) -> ExposureScope:
    sums: dict[str, tuple[Decimal, int]] = {}
    unpriced: list[str] = []
    for item in items:
        exposure = item.exposure
        if isinstance(exposure, Money):
            amount, count = sums.get(exposure.currency, (Decimal(0), 0))
            sums[exposure.currency] = (_add(amount, exposure.amount), count + 1)
        else:
            unpriced.append(item.ref)
    subtotals = tuple(
        CurrencyTotal(currency, amount, count) for currency, (amount, count) in sorted(sums.items())
    )
    single = len(subtotals) == 1
    return ExposureScope(
        scope=scope,
        subtotals=subtotals,
        total=subtotals[0] if single else None,
        not_added=() if len(subtotals) <= 1 else tuple(item.currency for item in subtotals),
        unpriced=tuple(sorted(unpriced)),
        abstained=tuple(sorted(item.ref for item in abstained)),
        complete=single and not unpriced,
    )


def rank_portfolio(request: RankingRequest) -> PortfolioReceipt[RankingResult]:
    inputs = tuple(item.source for item in request.items if item.source is not None)
    if not request.items:
        refusal = PortfolioRefusal(PortfolioRefusalReason.EMPTY_INPUT, ("no items",))
        return PortfolioReceipt(
            method=RANKING_METHOD,
            method_version=RANKING_METHOD_VERSION,
            basis=AnalysisBasis.DETERMINISTIC_CONDITIONAL,
            status=refusal.status,
            as_of=request.evaluated_at,
            inputs=inputs,
            assumptions=(),
            refusal=refusal,
            result=None,
        )
    ranked: list[ExposureItem] = []
    abstained: list[Abstention] = []
    for item in sorted(request.items, key=lambda entry: entry.ref):
        age = request.evaluated_at - item.as_of
        if age < 0:
            abstained.append(
                Abstention(item.ref, item.project, AbstentionReason.AS_OF_AFTER_EVALUATION, age)
            )
        elif age > request.max_age:
            abstained.append(Abstention(item.ref, item.project, AbstentionReason.STALE, age))
        else:
            ranked.append(item)
    per_day = request.minutes_per_business_day
    entries: list[RankedItem] = []
    pairs: list[NotComparablePair] = []
    for item in ranked:
        ahead: list[Precedence] = []
        tied: list[str] = []
        incomparable: list[Incomparable] = []
        for other in ranked:
            if other is item:
                continue
            order, criterion = _compare(other, item, per_day)
            if order is None:
                incomparable.append(Incomparable(other.ref, criterion))
                if item.ref < other.ref:
                    pairs.append(NotComparablePair(item.ref, other.ref, criterion))
            elif order < 0:
                ahead.append(Precedence(other.ref, criterion))
            elif order == 0:
                tied.append(other.ref)
        entries.append(
            RankedItem(
                ref=item.ref,
                project=item.project,
                rank=1 + len(ahead),
                ahead=tuple(ahead),
                tied_with=tuple(tied),
                not_comparable_with=tuple(incomparable),
                flags=_flags(item),
            )
        )
    entries.sort(key=lambda entry: (entry.rank, entry.ref))
    projects = sorted({item.project for item in request.items})
    assumptions = [
        STATED_TIMES,
        *request.assumptions,
        *(f"unversioned item: {item.ref}" for item in request.items if item.source is None),
    ]
    if per_day is not None:
        assumptions.append(f"one business day is {per_day} business minutes")
    return PortfolioReceipt(
        method=RANKING_METHOD,
        method_version=RANKING_METHOD_VERSION,
        basis=AnalysisBasis.DETERMINISTIC_CONDITIONAL,
        status=CalculationStatus.CONDITIONAL,
        as_of=request.evaluated_at,
        inputs=inputs,
        assumptions=tuple(assumptions),
        refusal=None,
        result=RankingResult(
            items=tuple(sorted(request.items, key=lambda entry: entry.ref)),
            ranking=tuple(entries),
            rank_one=tuple(entry.ref for entry in entries if entry.rank == 1),
            total_order=not pairs,
            not_comparable=tuple(pairs),
            abstained=tuple(abstained),
            projects=tuple(
                _synthesize(
                    project,
                    [item for item in ranked if item.project == project],
                    [item for item in abstained if item.project == project],
                )
                for project in projects
            ),
            portfolio=_synthesize(PORTFOLIO_SCOPE, ranked, abstained),
        ),
    )

"""Exact rational statistics for SCI qualification (SCI-R059, SCI-R062).

Every quantity is an `int` or a `Fraction`; there is no `float` and no `/`
operator (division goes through `ratio`, which builds the quotient from
numerators and denominators). Rounding happens only at the edge, when a value
is rendered as text:

* `round_half_even` renders a point estimate (ties to the even digit);
* `round_down` and `round_up` render an interval's lower and upper bound
  outward, so the rendered interval always contains the exact one.

**Sign test.** `sign_test` is the exact binomial sign test on paired per-case
outcomes: a *win* is a case the candidate got right and the baseline wrong, a
*loss* the reverse, and a *tie* (both right or both wrong) carries no
information and is dropped. Under the null hypothesis that wins and losses are
equally likely, the number of wins among `n = wins + losses` is Binomial(n,
1/2). The one-sided p-value is `P(X >= wins) = sum(C(n, k), k = wins..n) /
2**n`, computed exactly by enumeration; the two-sided value is twice the
smaller tail, capped at 1. Limits, stated: the test ignores ties (so many ties
leave a small `n` and little power), it says nothing about the size of an
improvement, and the smallest attainable one-sided p-value is `2**-n`, so
with `n` non-tied pairs no result below that can ever be shown
(`min_attainable_one_sided`). It assumes cases are independent, which a
rolling-origin backtest over one project does not guarantee.

**Wilson score interval.** For `x` successes in `n` trials and a critical
value `z` (a `Fraction`, e.g. `Fraction(49, 25)` for 1.96)::

    centre = (p + z**2 / (2n)) / (1 + z**2 / n)
    half   = z * sqrt(p (1 - p) / n + z**2 / (4 n**2)) / (1 + z**2 / n)

with `p = x / n`. Everything except the square root is an exact `Fraction`.
The square root is bounded *above* by integer arithmetic: with resolution
`S = 10**12`, `b = ceil(isqrt(ceil(r * S**2)))` satisfies `b / S >= sqrt(r)`
and `b / S - sqrt(r) <= 1 / S` (plus the ceiling). Using that upper bound for
both ends makes the returned interval contain the exact Wilson interval and
exceed it by less than `2 z / (S (1 + z**2 / n))` on each side; it is then
clamped to `[0, 1]`. So the interval is conservative (never narrower than the
true Wilson interval), which is the safe direction for an acceptance bound.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

__all__ = [
    "SQRT_RESOLUTION",
    "SignTest",
    "WilsonInterval",
    "ratio",
    "round_down",
    "round_half_even",
    "round_up",
    "sign_test",
    "sqrt_upper_bound",
    "wilson_interval",
]

#: Resolution of the integer square-root bound used by the Wilson interval.
SQRT_RESOLUTION: Final = 10**12


def ratio(numerator: int | Fraction, denominator: int | Fraction) -> Fraction:
    """`numerator` divided by `denominator`, exactly, without the `/` operator."""
    top = Fraction(numerator)
    bottom = Fraction(denominator)
    if bottom == 0:
        raise ZeroDivisionError("ratio with a zero denominator")
    return Fraction(top.numerator * bottom.denominator, top.denominator * bottom.numerator)


def _render(scaled: int, places: int) -> str:
    sign = "-" if scaled < 0 else ""
    digits = str(abs(scaled)).rjust(places + 1, "0")
    if places == 0:
        return f"{sign}{digits}"
    return f"{sign}{digits[:-places]}.{digits[-places:]}"


def _checked_places(places: int) -> int:
    if places < 0:
        raise ValueError("places must be zero or more")
    return places


def round_half_even(value: Fraction, places: int) -> str:
    """`value` as a decimal string with `places` digits, ties to the even digit."""
    places = _checked_places(places)
    # `round` on a Fraction with no digit count is round-half-even to an int.
    return _render(round(value * 10**places), places)


def round_down(value: Fraction, places: int) -> str:
    """`value` rounded toward negative infinity (an interval's lower bound)."""
    places = _checked_places(places)
    return _render(math.floor(value * 10**places), places)


def round_up(value: Fraction, places: int) -> str:
    """`value` rounded toward positive infinity (an interval's upper bound)."""
    places = _checked_places(places)
    return _render(math.ceil(value * 10**places), places)


@dataclass(frozen=True)
class SignTest:
    """The exact binomial sign test of a candidate against a baseline."""

    wins: int
    losses: int
    ties: int
    p_one_sided: Fraction
    p_two_sided: Fraction
    min_attainable_one_sided: Fraction

    @property
    def pairs(self) -> int:
        """The non-tied pairs the test is computed over."""
        return self.wins + self.losses


def sign_test(wins: int, losses: int, ties: int) -> SignTest:
    """One- and two-sided exact sign test p-values, by enumeration."""
    if wins < 0 or losses < 0 or ties < 0:
        raise ValueError("counts must be zero or more")
    pairs = wins + losses
    total = 2**pairs
    upper_tail = sum(math.comb(pairs, k) for k in range(wins, pairs + 1))
    lower_tail = sum(math.comb(pairs, k) for k in range(0, wins + 1))
    return SignTest(
        wins=wins,
        losses=losses,
        ties=ties,
        p_one_sided=Fraction(upper_tail, total),
        p_two_sided=min(Fraction(1), Fraction(2 * min(upper_tail, lower_tail), total)),
        min_attainable_one_sided=Fraction(1, total),
    )


def sqrt_upper_bound(value: Fraction) -> Fraction:
    """A rational `b / SQRT_RESOLUTION >= sqrt(value)`, within `1 / SQRT_RESOLUTION`."""
    if value < 0:
        raise ValueError("square root of a negative value")
    scaled = math.ceil(value * SQRT_RESOLUTION * SQRT_RESOLUTION)
    root = math.isqrt(scaled)
    if root * root < scaled:
        root += 1
    return Fraction(root, SQRT_RESOLUTION)


@dataclass(frozen=True)
class WilsonInterval:
    """A conservative Wilson score interval for `successes` in `trials`."""

    successes: int
    trials: int
    z: Fraction
    lower: Fraction
    upper: Fraction


def wilson_interval(successes: int, trials: int, z: Fraction) -> WilsonInterval:
    """The Wilson score interval, widened outward by the square-root bound."""
    if trials <= 0:
        raise ValueError("a Wilson interval needs at least one trial")
    if not 0 <= successes <= trials:
        raise ValueError("successes must lie between zero and the trials")
    if z <= 0:
        raise ValueError("the critical value must be positive")
    n = Fraction(trials)
    p = Fraction(successes, trials)
    z_squared = z * z
    scale = 1 + ratio(z_squared, n)
    centre = ratio(p + ratio(z_squared, 2 * n), scale)
    radicand = ratio(p * (1 - p), n) + ratio(z_squared, 4 * n * n)
    half = ratio(z * sqrt_upper_bound(radicand), scale)
    return WilsonInterval(
        successes=successes,
        trials=trials,
        z=z,
        lower=max(Fraction(0), centre - half),
        upper=min(Fraction(1), centre + half),
    )

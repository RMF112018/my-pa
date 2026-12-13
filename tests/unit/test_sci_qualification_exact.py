"""SCI-WP12 exact statistics: ratio, edge rounding, sign test, Wilson interval (FAST).

Oracles are hand-computed binomial sums and an independent 60-digit `Decimal`
evaluation of the Wilson formula (the test, not the package, may use
`Decimal.sqrt`).
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from my_pa.domain.sci_qualification.exact import (
    SQRT_RESOLUTION,
    ratio,
    round_down,
    round_half_even,
    round_up,
    sign_test,
    sqrt_upper_bound,
    wilson_interval,
)

Z_196 = Fraction(49, 25)


def test_ratio_is_exact_and_refuses_zero() -> None:
    assert ratio(2, 6) == Fraction(1, 3)
    assert ratio(Fraction(3, 4), Fraction(-3, 8)) == -2
    with pytest.raises(ZeroDivisionError):
        ratio(1, 0)


@pytest.mark.parametrize(
    ("value", "places", "expected"),
    [
        (Fraction(1, 8), 2, "0.12"),  # 12.5 -> 12 (even)
        (Fraction(3, 8), 2, "0.38"),  # 37.5 -> 38 (even)
        (Fraction(5, 2), 0, "2"),
        (Fraction(7, 2), 0, "4"),
        (Fraction(-1, 8), 2, "-0.12"),
        (Fraction(2, 3), 4, "0.6667"),
        (Fraction(1, 1000), 2, "0.00"),
        (Fraction(7, 128), 4, "0.0547"),
        (Fraction(5, 16), 4, "0.3125"),
    ],
)
def test_round_half_even_at_the_edge(value: Fraction, places: int, expected: str) -> None:
    assert round_half_even(value, places) == expected


def test_outward_rounding_brackets_the_value() -> None:
    assert (round_down(Fraction(1, 3), 2), round_up(Fraction(1, 3), 2)) == ("0.33", "0.34")
    assert (round_down(Fraction(-1, 3), 2), round_up(Fraction(-1, 3), 2)) == ("-0.34", "-0.33")
    assert round_down(Fraction(1, 4), 2) == round_up(Fraction(1, 4), 2) == "0.25"
    with pytest.raises(ValueError, match="places"):
        round_half_even(Fraction(1), -1)


def test_sign_test_is_the_exact_binomial_tail() -> None:
    result = sign_test(wins=8, losses=2, ties=5)
    # (C(10,8) + C(10,9) + C(10,10)) / 2**10 = 56 / 1024
    assert result.p_one_sided == Fraction(56, 1024) == Fraction(7, 128)
    assert result.p_two_sided == Fraction(7, 64)
    assert result.min_attainable_one_sided == Fraction(1, 1024)
    assert (result.pairs, result.ties) == (10, 5)


def test_sign_test_two_sided_uses_the_smaller_tail() -> None:
    result = sign_test(wins=2, losses=8, ties=0)
    assert result.p_one_sided == Fraction(1013, 1024)
    assert result.p_two_sided == Fraction(7, 64)


def test_sign_test_balanced_and_all_ties() -> None:
    balanced = sign_test(wins=5, losses=5, ties=0)
    assert balanced.p_one_sided == Fraction(638, 1024)
    assert balanced.p_two_sided == 1
    only_ties = sign_test(wins=0, losses=0, ties=7)
    assert only_ties.pairs == 0
    assert only_ties.p_one_sided == only_ties.p_two_sided == 1
    assert only_ties.min_attainable_one_sided == 1
    with pytest.raises(ValueError, match="counts"):
        sign_test(-1, 0, 0)


def test_sqrt_upper_bound_is_exact_on_squares_and_tight_otherwise() -> None:
    assert sqrt_upper_bound(Fraction(4)) == 2
    assert sqrt_upper_bound(Fraction(9, 16)) == Fraction(3, 4)
    bound = sqrt_upper_bound(Fraction(2))
    assert bound * bound >= 2
    assert (bound - Fraction(1, SQRT_RESOLUTION)) ** 2 < 2
    with pytest.raises(ValueError, match="negative"):
        sqrt_upper_bound(Fraction(-1))


def _oracle(successes: int, trials: int) -> tuple[Decimal, Decimal]:
    with localcontext() as context:
        context.prec = 60
        n = Decimal(trials)
        p = Decimal(successes) / n
        z = Decimal(49) / Decimal(25)
        scale = 1 + z * z / n
        centre = (p + z * z / (2 * n)) / scale
        half = z * (p * (1 - p) / n + z * z / (4 * n * n)).sqrt() / scale
        return centre - half, centre + half


def _decimal(value: Fraction) -> Decimal:
    with localcontext() as context:
        context.prec = 60
        return Decimal(value.numerator) / Decimal(value.denominator)


@pytest.mark.parametrize(("successes", "trials"), [(8, 10), (3, 7), (1, 20), (50, 100)])
def test_wilson_interval_contains_the_exact_interval_and_is_tight(
    successes: int, trials: int
) -> None:
    interval = wilson_interval(successes, trials, Z_196)
    lower, upper = _oracle(successes, trials)
    tolerance = Decimal(1) / Decimal(10**11)
    assert _decimal(interval.lower) <= lower
    assert lower - _decimal(interval.lower) < tolerance
    assert _decimal(interval.upper) >= upper
    assert _decimal(interval.upper) - upper < tolerance


def test_wilson_interval_known_values_and_edges() -> None:
    interval = wilson_interval(8, 10, Z_196)
    # Published 95% Wilson interval for 8/10: [0.4902, 0.9433] (rounded nearest).
    assert round_down(interval.lower, 4) == "0.4901"
    assert round_up(interval.upper, 4) == "0.9434"
    assert wilson_interval(0, 5, Z_196).lower == 0
    assert wilson_interval(5, 5, Z_196).upper == 1


@pytest.mark.parametrize(
    ("successes", "trials", "z"),
    [(1, 0, Z_196), (6, 5, Z_196), (-1, 5, Z_196), (1, 5, Fraction(0))],
)
def test_wilson_interval_refuses_bad_inputs(successes: int, trials: int, z: Fraction) -> None:
    with pytest.raises(ValueError):
        wilson_interval(successes, trials, z)

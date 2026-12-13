"""SCI-R037: a validated observation series and its empirical quantiles.

Method (`sci-empirical-quantile-v1`): the inverse of the empirical
distribution function, Hyndman and Fan (1996) definition 1. For `n` sorted
values `x(1) <= ... <= x(n)` and a level `0 < p < 1`, the quantile is
`x(k)` with `k = ceil(n * p)`. It returns an observed value, so it needs no
interpolation, no rounding and no randomness, and it is exact for `int` and
`Decimal` inputs (`n * p` is a `Fraction`).

A band `[Q(lo), Q(hi)]` is only claimed when neither edge is a sample
extreme: `ceil(n * lo) >= 2` and `ceil(n * hi) <= n - 1`, that is
`n > 1 / lo` and `n * (1 - hi) >= 1`. Below that size the band would be the
sample range relabelled as a probability, so it is refused
(`band_unresolvable`).

`validate_series` is the one gate both the forecast and the backtest use. An
observation is `(observed_at, value, unit)` on the integer scenario axis
(minutes); the series is sorted by `observed_at`, so caller order never
matters. It refuses, never coerces:

* `future_observation`: any observation after the `as_of` cutoff (it is not
  dropped silently: a future value in the input is a provenance error);
* `non_monotone_times`: two observations at the same instant, so the series
  has no strict time order for a rolling origin;
* `mixed_units`: more than one unit (no conversion is attempted; convert
  upstream with the WP04 `duration_minutes`).
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Final

from my_pa.domain.sci.receipt import InputRef
from my_pa.domain.sci_forecast.envelope import (
    AnalysisRefusal,
    AnalysisRefusalReason,
    decimal_text,
)

__all__ = [
    "MAX_OBSERVATIONS",
    "MIN_SAMPLE_FLOOR",
    "QUANTILE_METHOD_VERSION",
    "Observation",
    "ValidSeries",
    "band_resolvable",
    "check_levels",
    "empirical_quantile",
    "required_sample",
    "validate_series",
]

QUANTILE_METHOD_VERSION: Final = "sci-empirical-quantile-v1"
#: No caller may set a minimum sample below this.
MIN_SAMPLE_FLOOR: Final = 5
#: Inputs are bounded; a longer series is a caller error.
MAX_OBSERVATIONS: Final = 5000
_UNIT: Final = re.compile(r"[a-z][a-z0-9_:]{0,63}")


@dataclass(frozen=True, slots=True)
class Observation:
    """One historical value with its unit and the instant it was observed."""

    observed_at: int
    value: Decimal
    unit: str
    source: InputRef | None = None

    def __post_init__(self) -> None:
        if type(self.observed_at) is not int:
            raise ValueError("an observation time is an integer instant")
        value: object = self.value
        if type(value) is int:
            object.__setattr__(self, "value", Decimal(value))
        elif not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError("an observation value is an int or a finite Decimal")
        unit: object = self.unit
        if not isinstance(unit, str) or not _UNIT.fullmatch(unit):
            raise ValueError("a unit is an explicit lower-case token")


@dataclass(frozen=True, slots=True)
class ValidSeries:
    unit: str
    observations: tuple[Observation, ...]

    @property
    def values(self) -> tuple[Decimal, ...]:
        return tuple(item.value for item in self.observations)

    def inputs(self) -> tuple[InputRef, ...]:
        return tuple(item.source for item in self.observations if item.source is not None)


def check_levels(levels: Sequence[Decimal]) -> tuple[Decimal, ...]:
    """Sorted, unique, at least two, each a Decimal strictly between 0 and 1."""
    candidates: Sequence[object] = levels
    for level in candidates:
        if not isinstance(level, Decimal) or not level.is_finite() or not 0 < level < 1:
            raise ValueError("a quantile level is a Decimal strictly between 0 and 1")
    ordered = tuple(sorted(levels))
    if len(set(ordered)) != len(ordered) or len(ordered) < 2:
        raise ValueError("quantile levels are unique and at least two")
    return ordered


def validate_series(
    observations: Sequence[Observation], as_of: int
) -> ValidSeries | AnalysisRefusal:
    if len(observations) > MAX_OBSERVATIONS:
        raise ValueError(f"a series has at most {MAX_OBSERVATIONS} observations")
    future = sorted({item.observed_at for item in observations if item.observed_at > as_of})
    if future:
        return AnalysisRefusal(
            AnalysisRefusalReason.FUTURE_OBSERVATION, tuple(str(item) for item in future[:8])
        )
    units = sorted({item.unit for item in observations})
    if len(units) > 1:
        return AnalysisRefusal(AnalysisRefusalReason.MIXED_UNITS, tuple(units[:8]))
    ordered = tuple(
        sorted(observations, key=lambda item: (item.observed_at, decimal_text(item.value)))
    )
    repeated = sorted(
        {
            later.observed_at
            for earlier, later in itertools.pairwise(ordered)
            if later.observed_at == earlier.observed_at
        }
    )
    if repeated:
        return AnalysisRefusal(
            AnalysisRefusalReason.NON_MONOTONE_TIMES, tuple(str(item) for item in repeated[:8])
        )
    return ValidSeries(units[0] if units else "", ordered)


def empirical_quantile(ordered: Sequence[Decimal], level: Decimal) -> Decimal:
    """Hyndman-Fan definition 1 over already sorted values."""
    if not ordered:
        raise ValueError("a quantile needs at least one value")
    k = max(1, math.ceil(len(ordered) * Fraction(level)))
    return ordered[k - 1]


def band_resolvable(size: int, lower: Decimal, upper: Decimal) -> bool:
    """Neither band edge is the sample minimum or maximum."""
    return math.ceil(size * Fraction(lower)) >= 2 and math.ceil(size * Fraction(upper)) <= size - 1


def required_sample(levels: Sequence[Decimal], min_sample: int) -> int:
    """The smallest size at least `min_sample` whose band is resolvable."""
    lower, upper = Fraction(min(levels)), Fraction(max(levels))
    below = math.floor(Fraction(lower.denominator, lower.numerator)) + 1
    above_tail = 1 - upper
    above = math.ceil(Fraction(above_tail.denominator, above_tail.numerator))
    return max(min_sample, below, above)

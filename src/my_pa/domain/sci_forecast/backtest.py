"""SCI-R037: rolling-origin calibration of the empirical-quantile forecast.

Method (`sci-rolling-origin-v1`), deterministic and exact: sort the series by
time; for each origin `t` from `r` to `n - 1` (0-based), where `r` is
`required_sample(levels, min_sample)`, forecast from the expanding window of
the `t` earlier observations and score the observation at `t`:

* **coverage**: the fraction of origins whose observation lies inside the
  closed band `[Q(lo), Q(hi)]`, against the nominal `hi - lo`;
* **mean pinball loss** over every origin and every requested level `p`,
  with loss `p * (y - q)` when `y >= q` and `(1 - p) * (q - y)` otherwise,
  in the series unit;
* **mean band width** `Q(hi) - Q(lo)`, in the series unit.

Sums are exact `Fraction`s; the reported means are rounded half-even to
`RATIO_PLACES`. A forecast is `uncalibrated` while fewer than
`MIN_BACKTEST_ORIGINS` (20) origins have been scored; at or above it the
state is `backtested`, which reports the measured coverage and never implies
that it matched the nominal coverage.
"""

from __future__ import annotations

from bisect import insort
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Final

from my_pa.domain.sci.receipt import CalculationStatus
from my_pa.domain.sci_forecast.envelope import (
    AnalysisBasis,
    AnalysisReceipt,
    AnalysisRefusal,
    AnalysisRefusalReason,
    decimal_text,
    quantize_ratio,
)
from my_pa.domain.sci_forecast.series import (
    MIN_SAMPLE_FLOOR,
    QUANTILE_METHOD_VERSION,
    Observation,
    check_levels,
    empirical_quantile,
    required_sample,
    validate_series,
)

__all__ = [
    "BACKTEST_METHOD",
    "BACKTEST_METHOD_VERSION",
    "MIN_BACKTEST_ORIGINS",
    "BacktestRequest",
    "BacktestResult",
    "CalibrationState",
    "backtest",
    "rolling_origin",
]

BACKTEST_METHOD: Final = "sci.forecast_backtest"
BACKTEST_METHOD_VERSION: Final = "sci-rolling-origin-v1"
#: Below this many scored origins a forecast is labelled `uncalibrated`.
MIN_BACKTEST_ORIGINS: Final = 20
EXCHANGEABLE: Final = "past observations are representative of the next observation"


class CalibrationState(StrEnum):
    UNCALIBRATED = "uncalibrated"
    BACKTESTED = "backtested"


@dataclass(frozen=True, slots=True)
class BacktestResult:
    method_version: str
    quantile_method_version: str
    unit: str
    levels: tuple[Decimal, ...]
    required_sample: int
    min_origins: int
    origins: int
    inside: int
    nominal_coverage: Decimal
    coverage: Decimal | None
    mean_pinball_loss: Decimal | None
    mean_band_width: Decimal | None
    calibration: CalibrationState

    def canonical(self) -> dict[str, object]:
        def text(value: Decimal | None) -> str | None:
            return None if value is None else decimal_text(value)

        return {
            "method_version": self.method_version,
            "quantile_method_version": self.quantile_method_version,
            "unit": self.unit,
            "levels": [decimal_text(item) for item in self.levels],
            "required_sample": self.required_sample,
            "min_origins": self.min_origins,
            "origins": self.origins,
            "inside": self.inside,
            "nominal_coverage": decimal_text(self.nominal_coverage),
            "coverage": text(self.coverage),
            "mean_pinball_loss": text(self.mean_pinball_loss),
            "mean_band_width": text(self.mean_band_width),
            "calibration": self.calibration.value,
        }


def _pinball(observed: Fraction, predicted: Fraction, level: Fraction) -> Fraction:
    if observed >= predicted:
        return level * (observed - predicted)
    return (1 - level) * (predicted - observed)


def rolling_origin(
    values: Sequence[Decimal], unit: str, levels: tuple[Decimal, ...], min_sample: int
) -> BacktestResult:
    """Score every admissible origin of a time-sorted, validated series."""
    start = required_sample(levels, min_sample)
    lower, upper = levels[0], levels[-1]
    window = sorted(values[:start])
    origins = inside = 0
    loss = width = Fraction(0)
    for observed in values[start:]:
        quantiles = [empirical_quantile(window, level) for level in levels]
        low, high = quantiles[0], quantiles[-1]
        origins += 1
        inside += int(low <= observed <= high)
        width += Fraction(high) - Fraction(low)
        loss += sum(
            (
                _pinball(Fraction(observed), Fraction(q), Fraction(p))
                for q, p in zip(quantiles, levels, strict=True)
            ),
            Fraction(0),
        )
        insort(window, observed)
    scored = origins > 0
    return BacktestResult(
        method_version=BACKTEST_METHOD_VERSION,
        quantile_method_version=QUANTILE_METHOD_VERSION,
        unit=unit,
        levels=levels,
        required_sample=start,
        min_origins=MIN_BACKTEST_ORIGINS,
        origins=origins,
        inside=inside,
        nominal_coverage=upper - lower,
        coverage=quantize_ratio(Fraction(inside, origins)) if scored else None,
        mean_pinball_loss=(
            quantize_ratio(loss * Fraction(1, origins * len(levels))) if scored else None
        ),
        mean_band_width=quantize_ratio(width * Fraction(1, origins)) if scored else None,
        calibration=(
            CalibrationState.BACKTESTED
            if origins >= MIN_BACKTEST_ORIGINS
            else CalibrationState.UNCALIBRATED
        ),
    )


@dataclass(frozen=True, slots=True)
class BacktestRequest:
    observations: tuple[Observation, ...]
    as_of: int
    levels: tuple[Decimal, ...]
    min_sample: int

    def __post_init__(self) -> None:
        if type(self.as_of) is not int:
            raise ValueError("the as_of cutoff is an integer instant")
        if type(self.min_sample) is not int or self.min_sample < MIN_SAMPLE_FLOOR:
            raise ValueError(f"the minimum sample is an integer of at least {MIN_SAMPLE_FLOOR}")
        object.__setattr__(self, "levels", check_levels(self.levels))


def backtest(request: BacktestRequest) -> AnalysisReceipt[BacktestResult]:
    """A standalone backtest; zero scorable origins is `insufficient_sample`."""
    inputs = tuple(item.source for item in request.observations if item.source is not None)

    def refused(refusal: AnalysisRefusal) -> AnalysisReceipt[BacktestResult]:
        return AnalysisReceipt(
            method=BACKTEST_METHOD,
            method_version=BACKTEST_METHOD_VERSION,
            basis=AnalysisBasis.STATISTICAL_CONDITIONAL,
            status=refusal.status,
            as_of=request.as_of,
            inputs=inputs,
            assumptions=(),
            refusal=refusal,
            result=None,
        )

    series = validate_series(request.observations, request.as_of)
    if isinstance(series, AnalysisRefusal):
        return refused(series)
    result = rolling_origin(series.values, series.unit, request.levels, request.min_sample)
    if result.origins == 0:
        return refused(
            AnalysisRefusal(
                AnalysisRefusalReason.INSUFFICIENT_SAMPLE,
                (f"size={len(series.observations)}", f"required={result.required_sample + 1}"),
            )
        )
    return AnalysisReceipt(
        method=BACKTEST_METHOD,
        method_version=BACKTEST_METHOD_VERSION,
        basis=AnalysisBasis.STATISTICAL_CONDITIONAL,
        status=CalculationStatus.CONDITIONAL,
        as_of=request.as_of,
        inputs=inputs,
        assumptions=(EXCHANGEABLE,),
        refusal=None,
        result=result,
    )

"""SCI-R037: the empirical statistical baseline forecast with an explicit band.

`forecast` treats the historical values (durations, slips or quantities in one
stated unit) as draws from the distribution of the next value, and reports
the empirical quantiles at the requested levels (`series` module docstring:
Hyndman-Fan definition 1, exact, seed-free). The band is the outermost pair
of levels, with nominal coverage `hi - lo`.

The result always states its method and version, sample size, the minimum
sample threshold and the size the band actually needed, the levels, the
`as_of` cutoff, the unit, its basis (`statistical_conditional`: never exact)
and its calibration: the same series is backtested by rolling origin
(`backtest` module), and the forecast is `uncalibrated` until at least
`MIN_BACKTEST_ORIGINS` origins were scored.

Refusals carry no number: `future_observation`, `mixed_units`,
`non_monotone_times` (all `unsupported`), `insufficient_sample` below the
caller's minimum and `band_unresolvable` when a band edge would be a sample
extreme (both `not_reportable`).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from my_pa.domain.sci.receipt import CalculationStatus
from my_pa.domain.sci_forecast.backtest import (
    EXCHANGEABLE,
    MIN_BACKTEST_ORIGINS,
    BacktestResult,
    CalibrationState,
    rolling_origin,
)
from my_pa.domain.sci_forecast.envelope import (
    AnalysisBasis,
    AnalysisReceipt,
    AnalysisRefusal,
    AnalysisRefusalReason,
    decimal_text,
)
from my_pa.domain.sci_forecast.series import (
    MIN_SAMPLE_FLOOR,
    QUANTILE_METHOD_VERSION,
    Observation,
    band_resolvable,
    check_levels,
    empirical_quantile,
    required_sample,
    validate_series,
)

__all__ = [
    "FORECAST_METHOD",
    "FORECAST_METHOD_VERSION",
    "ForecastRequest",
    "ForecastResult",
    "forecast",
]

FORECAST_METHOD: Final = "sci.empirical_forecast"
FORECAST_METHOD_VERSION: Final = QUANTILE_METHOD_VERSION


@dataclass(frozen=True, slots=True)
class ForecastRequest:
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


@dataclass(frozen=True, slots=True)
class ForecastResult:
    method_version: str
    unit: str
    as_of: int
    sample_size: int
    min_sample: int
    required_sample: int
    first_observed_at: int
    last_observed_at: int
    quantiles: tuple[tuple[Decimal, Decimal], ...]
    band_lower: Decimal
    band_upper: Decimal
    nominal_coverage: Decimal
    calibration: BacktestResult
    min_backtest_origins: int = MIN_BACKTEST_ORIGINS

    def canonical(self) -> dict[str, object]:
        return {
            "method_version": self.method_version,
            "unit": self.unit,
            "as_of": self.as_of,
            "sample_size": self.sample_size,
            "min_sample": self.min_sample,
            "required_sample": self.required_sample,
            "first_observed_at": self.first_observed_at,
            "last_observed_at": self.last_observed_at,
            "quantiles": [
                [decimal_text(level), decimal_text(value)] for level, value in self.quantiles
            ],
            "band_lower": decimal_text(self.band_lower),
            "band_upper": decimal_text(self.band_upper),
            "nominal_coverage": decimal_text(self.nominal_coverage),
            "calibration": self.calibration.canonical(),
            "min_backtest_origins": self.min_backtest_origins,
        }


def forecast(request: ForecastRequest) -> AnalysisReceipt[ForecastResult]:
    inputs = tuple(item.source for item in request.observations if item.source is not None)

    def refused(refusal: AnalysisRefusal) -> AnalysisReceipt[ForecastResult]:
        return AnalysisReceipt(
            method=FORECAST_METHOD,
            method_version=FORECAST_METHOD_VERSION,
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
    size = len(series.observations)
    if size < request.min_sample:
        return refused(
            AnalysisRefusal(
                AnalysisRefusalReason.INSUFFICIENT_SAMPLE,
                (f"size={size}", f"min_sample={request.min_sample}"),
            )
        )
    levels = request.levels
    if not band_resolvable(size, levels[0], levels[-1]):
        return refused(
            AnalysisRefusal(
                AnalysisRefusalReason.BAND_UNRESOLVABLE,
                (f"size={size}", f"required={required_sample(levels, request.min_sample)}"),
            )
        )
    ordered = sorted(series.values)
    quantiles = tuple((level, empirical_quantile(ordered, level)) for level in levels)
    calibration = rolling_origin(series.values, series.unit, levels, request.min_sample)
    assumptions = [EXCHANGEABLE]
    if calibration.calibration is CalibrationState.UNCALIBRATED:
        assumptions.append("uncalibrated: fewer than the minimum backtest origins were scored")
    return AnalysisReceipt(
        method=FORECAST_METHOD,
        method_version=FORECAST_METHOD_VERSION,
        basis=AnalysisBasis.STATISTICAL_CONDITIONAL,
        status=CalculationStatus.CONDITIONAL,
        as_of=request.as_of,
        inputs=inputs,
        assumptions=tuple(assumptions),
        refusal=None,
        result=ForecastResult(
            method_version=FORECAST_METHOD_VERSION,
            unit=series.unit,
            as_of=request.as_of,
            sample_size=size,
            min_sample=request.min_sample,
            required_sample=required_sample(levels, request.min_sample),
            first_observed_at=series.observations[0].observed_at,
            last_observed_at=series.observations[-1].observed_at,
            quantiles=quantiles,
            band_lower=quantiles[0][1],
            band_upper=quantiles[-1][1],
            nominal_coverage=levels[-1] - levels[0],
            calibration=calibration,
        ),
    )

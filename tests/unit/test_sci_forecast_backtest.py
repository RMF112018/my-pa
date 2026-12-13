"""SCI-WP06: rolling-origin calibration of the baseline forecast (SCI-T037).

The trend case is computed by hand in the comments; the periodic case is
checked against a deliberately naive re-statement of the method (re-sort the
whole window at every origin). All data is synthetic.
"""

from __future__ import annotations

import math
from decimal import Decimal
from fractions import Fraction
from typing import Final

from my_pa.domain.sci.receipt import CalculationStatus
from my_pa.domain.sci_forecast.backtest import (
    BACKTEST_METHOD_VERSION,
    MIN_BACKTEST_ORIGINS,
    BacktestRequest,
    BacktestResult,
    CalibrationState,
    backtest,
)
from my_pa.domain.sci_forecast.baseline import ForecastRequest, forecast
from my_pa.domain.sci_forecast.envelope import AnalysisReceipt, AnalysisRefusalReason
from my_pa.domain.sci_forecast.series import Observation

LEVELS: Final = (Decimal("0.2"), Decimal("0.5"), Decimal("0.8"))


def series(values: list[int]) -> tuple[Observation, ...]:
    return tuple(
        Observation(60 * (i + 1), Decimal(v), "working_days") for i, v in enumerate(values)
    )


def run(values: list[int], min_sample: int = 5) -> AnalysisReceipt[BacktestResult]:
    return backtest(BacktestRequest(series(values), 1_000_000, LEVELS, min_sample))


def test_a_rising_series_is_never_inside_its_band() -> None:
    receipt = run(list(range(1, 11)))
    result = receipt.result
    assert result is not None
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert result.method_version == BACKTEST_METHOD_VERSION
    # Origins t = 6..9 (0-based) forecast 7, 8, 9, 10 from windows 1..6, ..., 1..9.
    # Bands: [2, 5], [2, 6], [2, 7], [2, 8]; widths 3, 4, 5, 6 (mean 4.5).
    # Pinball sums: 1 + 2 + 1.6, 1.2 + 2 + 1.6, 1.4 + 2.5 + 1.6, 1.6 + 2.5 + 1.6
    # = 20.6 over 12 terms = 1.71666... -> 1.716667.
    assert (result.required_sample, result.origins, result.inside) == (6, 4, 0)
    assert result.coverage == Decimal("0.000000")
    assert result.nominal_coverage == Decimal("0.6")
    assert result.mean_band_width == Decimal("4.500000")
    assert result.mean_pinball_loss == Decimal("1.716667")
    assert result.calibration is CalibrationState.UNCALIBRATED


def _naive(values: list[int], start: int) -> tuple[int, int, Fraction]:
    inside = origins = 0
    loss = Fraction(0)
    for t in range(start, len(values)):
        window = sorted(values[:t])
        qs = [window[math.ceil(len(window) * Fraction(p)) - 1] for p in LEVELS]
        y = values[t]
        origins += 1
        inside += qs[0] <= y <= qs[-1]
        for q, p in zip(qs, LEVELS, strict=True):
            f = Fraction(p)
            loss += f * (y - q) if y >= q else (1 - f) * (q - y)
    return origins, inside, loss


def test_a_periodic_series_is_backtested_and_matches_a_naive_restatement() -> None:
    values = [1, 6, 3, 8, 5, 10, 2, 7, 4, 9] * 4
    receipt = run(values)
    result = receipt.result
    assert result is not None
    origins, inside, loss = _naive(values, 6)
    assert (result.origins, result.inside) == (origins, inside)
    assert origins == 34
    assert result.calibration is CalibrationState.BACKTESTED
    assert result.coverage is not None
    assert abs(Fraction(result.coverage) - Fraction(inside, origins)) <= Fraction(1, 2_000_000)
    mean = loss * Fraction(1, origins * len(LEVELS))
    assert result.mean_pinball_loss is not None
    assert abs(Fraction(result.mean_pinball_loss) - mean) <= Fraction(1, 2_000_000)


def test_an_observation_on_a_band_edge_counts_as_inside() -> None:
    # A constant series: every band is [3, 3] and every next value is 3.
    result = run([3] * 10).result
    assert result is not None
    assert (result.origins, result.inside) == (4, 4)
    assert result.coverage == Decimal("1.000000")
    assert result.mean_band_width == Decimal("0.000000")


def test_the_calibration_threshold_is_exactly_the_documented_origin_count() -> None:
    assert MIN_BACKTEST_ORIGINS == 20
    values = [1, 6, 3, 8, 5, 10, 2, 7, 4, 9] * 3
    below = run(values[: 6 + MIN_BACKTEST_ORIGINS - 1]).result
    at = run(values[: 6 + MIN_BACKTEST_ORIGINS]).result
    assert below is not None and at is not None
    assert below.origins == 19 and below.calibration is CalibrationState.UNCALIBRATED
    assert at.origins == 20 and at.calibration is CalibrationState.BACKTESTED


def test_a_long_enough_series_makes_the_forecast_backtested() -> None:
    values = [1, 6, 3, 8, 5, 10, 2, 7, 4, 9] * 3
    receipt = forecast(ForecastRequest(series(values), 1_000_000, LEVELS, 5))
    assert receipt.result is not None
    assert receipt.result.calibration.calibration is CalibrationState.BACKTESTED
    assert receipt.result.calibration.origins == 24
    assert not any(item.startswith("uncalibrated") for item in receipt.assumptions)


def test_no_scorable_origin_is_refused() -> None:
    receipt = run([1, 2, 3, 4, 5, 6])
    assert receipt.result is None
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.INSUFFICIENT_SAMPLE
    assert receipt.refusal.detail == ("size=6", "required=7")


def test_the_backtest_shares_the_series_gate() -> None:
    mixed = (*series([1, 2, 3, 4, 5, 6, 7]), Observation(10_000, Decimal(1), "working_minutes"))
    receipt = backtest(BacktestRequest(mixed, 1_000_000, LEVELS, 5))
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.MIXED_UNITS
    future = backtest(BacktestRequest(series(list(range(1, 11))), 599, LEVELS, 5))
    assert future.refusal is not None
    assert future.refusal.reason is AnalysisRefusalReason.FUTURE_OBSERVATION


def test_the_backtest_is_deterministic_under_input_reordering() -> None:
    values = [1, 6, 3, 8, 5, 10, 2, 7, 4, 9] * 3
    forward = backtest(BacktestRequest(series(values), 1_000_000, LEVELS, 5))
    backward = backtest(BacktestRequest(tuple(reversed(series(values))), 1_000_000, LEVELS, 5))
    assert forward == backward
    assert forward.digest == backward.digest

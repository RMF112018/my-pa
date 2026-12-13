"""SCI-WP06: the empirical-quantile baseline forecast (SCI-T037).

Oracles are hand-computed from Hyndman-Fan definition 1 (`x(ceil(n * p))`).
All data is synthetic.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

import pytest

from my_pa.domain.sci.receipt import CalculationStatus, InputRef
from my_pa.domain.sci_forecast.backtest import CalibrationState
from my_pa.domain.sci_forecast.baseline import (
    FORECAST_METHOD,
    FORECAST_METHOD_VERSION,
    ForecastRequest,
    ForecastResult,
    forecast,
)
from my_pa.domain.sci_forecast.envelope import (
    AnalysisBasis,
    AnalysisReceipt,
    AnalysisRefusalReason,
)
from my_pa.domain.sci_forecast.series import Observation, empirical_quantile, required_sample

LEVELS: Final = (Decimal("0.2"), Decimal("0.5"), Decimal("0.8"))


def obs(at: int, value: int | Decimal, unit: str = "working_days") -> Observation:
    return Observation(at, Decimal(value), unit, InputRef("synthetic_fixture", f"o{at}", "v1"))


def ten() -> tuple[Observation, ...]:
    """Values 1..10 observed in a scrambled time order."""
    values = (7, 3, 10, 1, 6, 9, 2, 8, 5, 4)
    return tuple(obs(100 * (i + 1), v) for i, v in enumerate(values))


def run(
    observations: tuple[Observation, ...],
    *,
    as_of: int = 10_000,
    levels: tuple[Decimal, ...] = LEVELS,
    min_sample: int = 5,
) -> AnalysisReceipt[ForecastResult]:
    return forecast(ForecastRequest(observations, as_of, levels, min_sample))


def test_quantiles_and_band_are_observed_values() -> None:
    receipt = run(ten())
    result = receipt.result
    assert result is not None
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert receipt.basis is AnalysisBasis.STATISTICAL_CONDITIONAL
    assert receipt.method == FORECAST_METHOD
    assert receipt.method_version == FORECAST_METHOD_VERSION == "sci-empirical-quantile-v1"
    # n = 10: ceil(2) = 2, ceil(5) = 5, ceil(8) = 8.
    assert result.quantiles == (
        (Decimal("0.2"), Decimal(2)),
        (Decimal("0.5"), Decimal(5)),
        (Decimal("0.8"), Decimal(8)),
    )
    assert (result.band_lower, result.band_upper) == (Decimal(2), Decimal(8))
    assert result.nominal_coverage == Decimal("0.6")
    assert result.sample_size == 10
    assert result.min_sample == 5
    assert result.required_sample == 6
    assert result.unit == "working_days"
    assert result.as_of == 10_000
    assert (result.first_observed_at, result.last_observed_at) == (100, 1000)
    assert len(receipt.inputs) == 10


def test_a_short_backtest_marks_the_forecast_uncalibrated() -> None:
    receipt = run(ten())
    assert receipt.result is not None
    calibration = receipt.result.calibration
    assert calibration.origins == 4  # 10 observations, 6 needed for the first origin
    assert calibration.calibration is CalibrationState.UNCALIBRATED
    assert any(item.startswith("uncalibrated") for item in receipt.assumptions)


def test_decimal_quantities_keep_their_exact_value() -> None:
    values = ("12.25", "9.10", "15.75", "11.00", "13.40", "10.05", "14.30")
    series = tuple(obs(i + 1, Decimal(v), "usd_thousands") for i, v in enumerate(values))
    receipt = run(series, levels=(Decimal("0.25"), Decimal("0.75")))
    assert receipt.result is not None
    # n = 7: ceil(1.75) = 2 -> 10.05; ceil(5.25) = 6 -> 14.30.
    assert receipt.result.band_lower == Decimal("10.05")
    assert receipt.result.band_upper == Decimal("14.30")


def test_input_order_does_not_change_the_receipt() -> None:
    forward = run(ten())
    backward = run(tuple(reversed(ten())))
    assert forward == backward
    assert forward.digest == backward.digest


def test_the_same_request_is_reproducible() -> None:
    assert run(ten()).digest == run(ten()).digest


def test_one_value_changes_the_digest() -> None:
    changed = (*ten()[:-1], obs(1000, 40))
    assert run(changed).digest != run(ten()).digest


def test_below_the_minimum_sample_is_refused_without_a_number() -> None:
    receipt = run(ten()[:5], min_sample=6)
    assert receipt.status is CalculationStatus.NOT_REPORTABLE
    assert receipt.result is None
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.INSUFFICIENT_SAMPLE


def test_an_empty_series_is_insufficient() -> None:
    receipt = run(())
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.INSUFFICIENT_SAMPLE


def test_a_band_whose_edge_would_be_a_sample_extreme_is_refused() -> None:
    receipt = run(ten(), levels=(Decimal("0.1"), Decimal("0.9")))
    assert receipt.result is None
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.BAND_UNRESOLVABLE
    assert "required=11" in receipt.refusal.detail


def test_required_sample_matches_the_edge_rule() -> None:
    assert required_sample((Decimal("0.1"), Decimal("0.9")), 5) == 11
    assert required_sample((Decimal("0.2"), Decimal("0.8")), 5) == 6
    assert required_sample((Decimal("0.05"), Decimal("0.5")), 5) == 21
    assert required_sample((Decimal("0.5"), Decimal("0.95")), 5) == 20
    assert required_sample((Decimal("0.2"), Decimal("0.8")), 30) == 30


def test_quantile_definition_one() -> None:
    ordered = [Decimal(v) for v in (1, 2, 3, 4)]
    assert empirical_quantile(ordered, Decimal("0.25")) == 1  # ceil(1) = 1
    assert empirical_quantile(ordered, Decimal("0.26")) == 2  # ceil(1.04) = 2
    assert empirical_quantile(ordered, Decimal("0.5")) == 2
    assert empirical_quantile(ordered, Decimal("0.99")) == 4


def test_mixed_units_are_refused() -> None:
    series = (*ten()[:-1], obs(1000, 4, "working_minutes"))
    receipt = run(series)
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.MIXED_UNITS
    assert receipt.refusal.detail == ("working_days", "working_minutes")


def test_two_observations_at_one_instant_are_refused() -> None:
    series = (*ten(), obs(500, 11))
    receipt = run(series)
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.NON_MONOTONE_TIMES
    assert receipt.refusal.detail == ("500",)


def test_an_observation_after_the_cutoff_is_refused_not_dropped() -> None:
    receipt = run(ten(), as_of=999)
    assert receipt.status is CalculationStatus.UNSUPPORTED
    assert receipt.result is None
    assert receipt.refusal is not None
    assert receipt.refusal.reason is AnalysisRefusalReason.FUTURE_OBSERVATION
    assert receipt.refusal.detail == ("1000",)


def test_an_observation_at_the_cutoff_is_admitted() -> None:
    assert run(ten(), as_of=1000).result is not None


@pytest.mark.parametrize(
    "build",
    [
        lambda: ForecastRequest((), 0, LEVELS, 4),
        lambda: ForecastRequest((), 0, (Decimal("0.5"),), 5),
        lambda: ForecastRequest((), 0, (Decimal("0.5"), Decimal("0.5")), 5),
        lambda: ForecastRequest((), 0, (Decimal(0), Decimal("0.5")), 5),
        lambda: ForecastRequest((), 0, (Decimal("0.5"), Decimal(1)), 5),
        lambda: ForecastRequest((), 0, (Decimal("NaN"), Decimal("0.5")), 5),
        lambda: Observation(1, 0.5, "working_days"),  # type: ignore[arg-type]
        lambda: Observation(1, True, "working_days"),  # type: ignore[arg-type]
        lambda: Observation(1, Decimal("Infinity"), "working_days"),
        lambda: Observation(1, Decimal(1), ""),
        lambda: Observation(1, Decimal(1), "Working Days"),
        lambda: Observation(1.0, Decimal(1), "working_days"),  # type: ignore[arg-type]
    ],
)
def test_malformed_requests_are_rejected(build: object) -> None:
    with pytest.raises(ValueError):
        build()  # type: ignore[operator]


def test_an_integer_value_becomes_a_decimal() -> None:
    item = Observation(1, 3, "working_minutes")  # type: ignore[arg-type]
    assert isinstance(item.value, Decimal)
    assert item.value == 3

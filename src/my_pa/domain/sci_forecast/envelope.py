"""The receipt envelope shared by the SCI-WP06 forecast and option services.

It mirrors the SCI-WP04 `CalculationReceipt` invariants and reuses its
`CalculationStatus` and `InputRef` unchanged, but carries its own closed
refusal vocabulary (the WP04 `RefusalReason` set is pinned to calculation
refusals) and a basis label saying what kind of claim the result is:

* `statistical_conditional`: an empirical estimate that holds only if the
  past observations are representative of the next one. Never `EXACT`.
* `deterministic_conditional`: an exact derivation over hypothetical options
  (feasibility is not approval). Never `EXACT` either.

A refused receipt carries a refusal and no result; a reportable one carries a
result, no refusal and its stated assumptions (so its status is always
`CONDITIONAL`). Every collection is stored sorted, so the same inputs in any
order give the same `digest`:
`sha256(b"sci-analysis-receipt-v1\\n" + canonical)` over the schedule
package's one canonical JSON encoder. Public numbers are `int` or `Decimal`
(rendered as strings in the canonical form), never `float`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Final, Protocol

from my_pa.domain.schedule.canonical import canonical_json_bytes
from my_pa.domain.sci.receipt import CalculationStatus, InputRef

__all__ = [
    "ANALYSIS_DIGEST_PREFIX",
    "RATIO_PLACES",
    "REFUSAL_STATUS",
    "AnalysisBasis",
    "AnalysisReceipt",
    "AnalysisRefusal",
    "AnalysisRefusalReason",
    "CanonicalResult",
    "decimal_text",
    "quantize_ratio",
]

ANALYSIS_DIGEST_PREFIX: Final = b"sci-analysis-receipt-v1\n"
#: Derived ratios (coverage, mean losses) are rounded half-even to this many places.
RATIO_PLACES: Final = 6


class AnalysisBasis(StrEnum):
    STATISTICAL_CONDITIONAL = "statistical_conditional"
    DETERMINISTIC_CONDITIONAL = "deterministic_conditional"


class AnalysisRefusalReason(StrEnum):
    """Why a WP06 receipt has no result; each reason has exactly one status."""

    INSUFFICIENT_SAMPLE = "insufficient_sample"
    BAND_UNRESOLVABLE = "band_unresolvable"
    MIXED_UNITS = "mixed_units"
    NON_MONOTONE_TIMES = "non_monotone_times"
    FUTURE_OBSERVATION = "future_observation"
    EMPTY_OPTION_SET = "empty_option_set"
    COST_MISSING = "cost_missing"
    DURATION_EFFECT_REFUSED = "duration_effect_refused"


_NOT_REPORTABLE: Final = frozenset(
    {
        AnalysisRefusalReason.INSUFFICIENT_SAMPLE,
        AnalysisRefusalReason.BAND_UNRESOLVABLE,
        AnalysisRefusalReason.DURATION_EFFECT_REFUSED,
    }
)
REFUSAL_STATUS: Final[Mapping[AnalysisRefusalReason, CalculationStatus]] = {
    reason: CalculationStatus.NOT_REPORTABLE
    if reason in _NOT_REPORTABLE
    else CalculationStatus.UNSUPPORTED
    for reason in AnalysisRefusalReason
}
_REPORTABLE: Final = frozenset({CalculationStatus.EXACT, CalculationStatus.CONDITIONAL})


def decimal_text(value: Decimal) -> str:
    """The canonical text of a Decimal (no exponent drift between equal values)."""
    return format(value.normalize(), "f") if value else "0"


def quantize_ratio(value: Fraction) -> Decimal:
    """`value` rounded half-even to `RATIO_PLACES`, by integer arithmetic only."""
    scale = 10**RATIO_PLACES
    quotient, remainder = divmod(value.numerator * scale, value.denominator)
    twice = 2 * remainder
    if twice > value.denominator or (twice == value.denominator and quotient % 2):
        quotient += 1
    return Decimal(quotient).scaleb(-RATIO_PLACES)


@dataclass(frozen=True, slots=True)
class AnalysisRefusal:
    reason: AnalysisRefusalReason
    detail: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.reason, AnalysisRefusalReason):
            raise ValueError("a refusal reason is an AnalysisRefusalReason")
        details: tuple[object, ...] = self.detail
        for item in details:
            if not isinstance(item, str) or not 1 <= len(item) <= 256:
                raise ValueError("a refusal detail is 1..256 characters")

    @property
    def status(self) -> CalculationStatus:
        return REFUSAL_STATUS[self.reason]

    def canonical(self) -> dict[str, object]:
        return {"reason": self.reason.value, "detail": list(self.detail)}


class CanonicalResult(Protocol):
    def canonical(self) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class AnalysisReceipt[R: CanonicalResult]:
    method: str
    method_version: str
    basis: AnalysisBasis
    status: CalculationStatus
    as_of: int | None
    inputs: tuple[InputRef, ...]
    assumptions: tuple[str, ...]
    refusal: AnalysisRefusal | None
    result: R | None

    def __post_init__(self) -> None:
        if self.status in _REPORTABLE:
            if self.result is None or self.refusal is not None:
                raise ValueError("a reportable receipt has a result and no refusal")
            if self.status is not CalculationStatus.CONDITIONAL or not self.assumptions:
                raise ValueError("a WP06 result is conditional on stated assumptions")
        else:
            if self.result is not None:
                raise ValueError("a refused receipt has no result")
            if self.refusal is None or self.refusal.status is not self.status:
                raise ValueError("a refused receipt carries a refusal of its own status")
        object.__setattr__(self, "inputs", tuple(sorted(set(self.inputs), key=InputRef.sort_key)))
        object.__setattr__(self, "assumptions", tuple(sorted(set(self.assumptions))))

    def canonical(self) -> dict[str, object]:
        return {
            "schema": "sci-analysis-receipt-v1",
            "method": self.method,
            "method_version": self.method_version,
            "basis": self.basis.value,
            "status": self.status.value,
            "as_of": self.as_of,
            "inputs": [item.canonical() for item in self.inputs],
            "assumptions": list(self.assumptions),
            "refusal": None if self.refusal is None else self.refusal.canonical(),
            "result": None if self.result is None else self.result.canonical(),
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            ANALYSIS_DIGEST_PREFIX + canonical_json_bytes(self.canonical())
        ).hexdigest()

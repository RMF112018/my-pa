"""The receipt envelope of the SCI-WP06 portfolio and workload analyses.

It follows the slice 1 `AnalysisReceipt` invariants and reuses its
`AnalysisBasis` and the SCI-WP04 `CalculationStatus` and `InputRef`
unchanged. It carries its own closed refusal vocabulary, because the slice 1
`AnalysisRefusalReason` set is pinned to forecast and option refusals.

A refused receipt carries a refusal and no result; a reportable one carries a
result, no refusal and its stated assumptions, and its status is always
`CONDITIONAL` (a ranking or a schedule over caller-supplied inputs is never an
exact or approved fact). Every collection is stored sorted, so the same inputs
in any order give the same `digest`:
`sha256(b"sci-portfolio-receipt-v1\\n" + canonical)` over the schedule
package's one canonical JSON encoder.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.canonical import canonical_json_bytes
from my_pa.domain.sci.receipt import CalculationStatus, InputRef
from my_pa.domain.sci_forecast.envelope import AnalysisBasis, CanonicalResult

__all__ = [
    "PORTFOLIO_DIGEST_PREFIX",
    "REFUSAL_STATUS",
    "PortfolioReceipt",
    "PortfolioRefusal",
    "PortfolioRefusalReason",
    "check_token",
]

PORTFOLIO_DIGEST_PREFIX: Final = b"sci-portfolio-receipt-v1\n"
_TOKEN: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def check_token(value: object, what: str) -> None:
    """Refuse anything but a 1..64 character token (refs, projects, reasons)."""
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError(f"{what} is a 1..64 character token")


class PortfolioRefusalReason(StrEnum):
    """Why a portfolio or workload receipt has no result."""

    EMPTY_INPUT = "empty_input"
    DANGLING_DEPENDENCY = "dangling_dependency"
    DEPENDENCY_CYCLE = "dependency_cycle"


REFUSAL_STATUS: Final[Mapping[PortfolioRefusalReason, CalculationStatus]] = {
    PortfolioRefusalReason.EMPTY_INPUT: CalculationStatus.UNSUPPORTED,
    PortfolioRefusalReason.DANGLING_DEPENDENCY: CalculationStatus.UNSUPPORTED,
    PortfolioRefusalReason.DEPENDENCY_CYCLE: CalculationStatus.NOT_REPORTABLE,
}
_REPORTABLE: Final = frozenset({CalculationStatus.EXACT, CalculationStatus.CONDITIONAL})


@dataclass(frozen=True, slots=True)
class PortfolioRefusal:
    reason: PortfolioRefusalReason
    detail: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.reason, PortfolioRefusalReason):
            raise ValueError("a refusal reason is a PortfolioRefusalReason")
        details: tuple[object, ...] = self.detail
        for item in details:
            if not isinstance(item, str) or not 1 <= len(item) <= 256:
                raise ValueError("a refusal detail is 1..256 characters")
        object.__setattr__(self, "detail", tuple(sorted(set(self.detail))))

    @property
    def status(self) -> CalculationStatus:
        return REFUSAL_STATUS[self.reason]

    def canonical(self) -> dict[str, object]:
        return {"reason": self.reason.value, "detail": list(self.detail)}


@dataclass(frozen=True, slots=True)
class PortfolioReceipt[R: CanonicalResult]:
    method: str
    method_version: str
    basis: AnalysisBasis
    status: CalculationStatus
    as_of: int | None
    inputs: tuple[InputRef, ...]
    assumptions: tuple[str, ...]
    refusal: PortfolioRefusal | None
    result: R | None

    def __post_init__(self) -> None:
        if self.status in _REPORTABLE:
            if self.result is None or self.refusal is not None:
                raise ValueError("a reportable receipt has a result and no refusal")
            if self.status is not CalculationStatus.CONDITIONAL or not self.assumptions:
                raise ValueError("a portfolio result is conditional on stated assumptions")
        else:
            if self.result is not None:
                raise ValueError("a refused receipt has no result")
            if self.refusal is None or self.refusal.status is not self.status:
                raise ValueError("a refused receipt carries a refusal of its own status")
        object.__setattr__(self, "inputs", tuple(sorted(set(self.inputs), key=InputRef.sort_key)))
        object.__setattr__(self, "assumptions", tuple(sorted(set(self.assumptions))))

    def canonical(self) -> dict[str, object]:
        return {
            "schema": "sci-portfolio-receipt-v1",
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
            PORTFOLIO_DIGEST_PREFIX + canonical_json_bytes(self.canonical())
        ).hexdigest()

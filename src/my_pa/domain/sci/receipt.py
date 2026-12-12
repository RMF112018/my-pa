"""SCI-R024: the shared typed calculation input and receipt contract.

Every SCI calculation returns one `CalculationReceipt`. A receipt states the
method and its version, the analytical class, the authority of the schedule
it read, its typed inputs (with source and version identity), the calendars
it used, its assumptions and coverage gaps, and an explicit status:

* `EXACT`: an exact derivation of versioned inputs under a declared
  authority, with no assumption the calculation itself introduced. `EXACT`
  is not "governing": the authority class says which schedule it is.
* `CONDITIONAL`: exact arithmetic that holds only under the stated
  assumptions (a hypothetical change set, an assumed external date, an
  unversioned input, a working-schedule comparison).
* `UNSUPPORTED`: a required input, unit, calendar or authority is missing or
  contradictory. There is no result.
* `NOT_REPORTABLE`: the inputs are present but the network or engine cannot
  support a claim (cycle, dangling or unresolved external dependency, partial
  graph, engine rejection, incomparable inputs). There is no result.

The construction invariants make the last two numberless: a refused receipt
carries a refusal and no result, and a reportable one carries a result and no
refusal. Receipts are deterministic: every collection is stored sorted, so the
same inputs in any order give the same `digest`, which is
`sha256(b"sci-calculation-receipt-v1\\n" + canonical)` over the schedule
package's one canonical JSON encoder.

Durations are exact: a `Duration` is a `Decimal` value and a unit, converted to
integer working minutes only through `duration_minutes`, which refuses a
fractional minute and a working day whose length the input did not declare.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol

from my_pa.domain.schedule.canonical import canonical_json_bytes
from my_pa.domain.schedule.scenario.model import ScenarioCalendar

__all__ = [
    "MAX_REF_CHARACTERS",
    "RECEIPT_DIGEST_PREFIX",
    "REFUSAL_STATUS",
    "TIME_BASIS",
    "AnalyticalClass",
    "AuthorityClass",
    "CalculationReceipt",
    "CalculationStatus",
    "CalendarIdentity",
    "CanonicalResult",
    "CoverageGap",
    "Duration",
    "DurationUnit",
    "InputRef",
    "Refusal",
    "RefusalReason",
    "calendar_identity",
    "duration_minutes",
]

RECEIPT_DIGEST_PREFIX: Final = b"sci-calculation-receipt-v1\n"
#: Instants are integer minutes on the scenario axis, read as the project's local
#: wall clock. DST and UTC offsets are not modelled (a stated limitation).
TIME_BASIS: Final = "scenario-axis-local-minutes-v1"
MAX_REF_CHARACTERS: Final = 256


class CalculationStatus(StrEnum):
    EXACT = "exact"
    CONDITIONAL = "conditional"
    UNSUPPORTED = "unsupported"
    NOT_REPORTABLE = "not_reportable"


_REPORTABLE: Final = frozenset({CalculationStatus.EXACT, CalculationStatus.CONDITIONAL})


class AnalyticalClass(StrEnum):
    """SCI-R024's declared class. WP04 produces `D` and `DC` only."""

    DERIVATION = "D"
    DETERMINISTIC_CONDITIONAL = "DC"


class AuthorityClass(StrEnum):
    """Which schedule a calculation read (SCI-R026)."""

    GOVERNING_BASELINE = "governing_baseline"
    WORKING_SCHEDULE = "working_schedule"
    SCENARIO = "scenario"


class RefusalReason(StrEnum):
    """Why a receipt has no result; each reason has exactly one status."""

    AUTHORITY_MISSING = "authority_missing"
    CALENDAR_MISSING = "calendar_missing"
    CALENDAR_CONFLICT = "calendar_conflict"
    LAG_CALENDAR_MISSING = "lag_calendar_missing"
    REQUIRED_BY_MISSING = "required_by_missing"
    DURATION_MISSING = "duration_missing"
    DURATION_UNIT_UNCONVERTIBLE = "duration_unit_unconvertible"
    DURATION_CONFLICT = "duration_conflict"
    DUPLICATE_STEP = "duplicate_step"
    CONTENT_INVALID = "content_invalid"
    GOVERNING_BASELINE_REQUIRED = "governing_baseline_required"
    SCENARIO_NOT_GOVERNING_INPUT = "scenario_not_governing_input"
    ACTUALS_ALTERED = "actuals_altered"
    COMPARISON_BASIS_ALTERED = "comparison_basis_altered"
    CHANGE_SET_REFUSED = "change_set_refused"
    CYCLE = "cycle"
    DANGLING_DEPENDENCY = "dangling_dependency"
    EXTERNAL_DEPENDENCY_UNRESOLVED = "external_dependency_unresolved"
    PARTIAL_GRAPH = "partial_graph"
    ENGINE_REJECTED = "engine_rejected"
    HORIZON_EXCEEDED = "horizon_exceeded"
    INCOMPARABLE_INPUTS = "incomparable_inputs"


_NOT_REPORTABLE_REASONS: Final = frozenset(
    {
        RefusalReason.CYCLE,
        RefusalReason.DANGLING_DEPENDENCY,
        RefusalReason.EXTERNAL_DEPENDENCY_UNRESOLVED,
        RefusalReason.PARTIAL_GRAPH,
        RefusalReason.ENGINE_REJECTED,
        RefusalReason.HORIZON_EXCEEDED,
        RefusalReason.INCOMPARABLE_INPUTS,
    }
)
#: The one status each refusal reason carries.
REFUSAL_STATUS: Final[Mapping[RefusalReason, CalculationStatus]] = {
    reason: CalculationStatus.NOT_REPORTABLE
    if reason in _NOT_REPORTABLE_REASONS
    else CalculationStatus.UNSUPPORTED
    for reason in RefusalReason
}


def _check_text(value: object, what: str) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_REF_CHARACTERS:
        raise ValueError(f"{what} is 1..{MAX_REF_CHARACTERS} characters")


@dataclass(frozen=True, slots=True)
class InputRef:
    """One input's source identity. `version` null is an unversioned input."""

    family: str
    identity: str
    version: str | None = None

    def __post_init__(self) -> None:
        _check_text(self.family, "an input family")
        _check_text(self.identity, "an input identity")
        if self.version is not None:
            _check_text(self.version, "an input version")

    def canonical(self) -> dict[str, object]:
        return {"family": self.family, "identity": self.identity, "version": self.version}

    def sort_key(self) -> tuple[str, str, str]:
        return (self.family, self.identity, self.version or "")


@dataclass(frozen=True, slots=True)
class CalendarIdentity:
    """A calendar named by its key and the digest of its whole definition."""

    key: str
    sha256: str

    def canonical(self) -> dict[str, object]:
        return {"key": self.key, "sha256": self.sha256}


def calendar_identity(calendar: ScenarioCalendar) -> CalendarIdentity:
    """Key plus `sha256(b"sci-calendar-v1\\n" + canonical week and exceptions)`."""
    document = {
        "key": calendar.key,
        "week": [[list(interval) for interval in day] for day in calendar.week],
        "exceptions": [
            {
                "date": item.day.isoformat(),
                "intervals": [list(interval) for interval in item.intervals],
            }
            for item in calendar.exceptions
        ],
    }
    digest = hashlib.sha256(b"sci-calendar-v1\n" + canonical_json_bytes(document)).hexdigest()
    return CalendarIdentity(calendar.key, digest)


@dataclass(frozen=True, slots=True)
class CoverageGap:
    """A known hole in the inputs that the result does not cover."""

    code: str
    subject: str

    def __post_init__(self) -> None:
        _check_text(self.code, "a gap code")
        _check_text(self.subject, "a gap subject")

    def canonical(self) -> dict[str, object]:
        return {"code": self.code, "subject": self.subject}


@dataclass(frozen=True, slots=True)
class Refusal:
    reason: RefusalReason
    detail: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.reason, RefusalReason):
            raise ValueError("a refusal reason is a RefusalReason")
        for item in self.detail:
            _check_text(item, "a refusal detail")

    @property
    def status(self) -> CalculationStatus:
        return REFUSAL_STATUS[self.reason]

    def canonical(self) -> dict[str, object]:
        return {"reason": self.reason.value, "detail": list(self.detail)}


class DurationUnit(StrEnum):
    WORKING_MINUTES = "working_minutes"
    WORKING_HOURS = "working_hours"
    WORKING_DAYS = "working_days"


@dataclass(frozen=True, slots=True)
class Duration:
    """An exact duration (or signed lag) as stated by its source."""

    value: Decimal
    unit: DurationUnit
    source: InputRef | None = None

    def __post_init__(self) -> None:
        value: object = self.value
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError("a duration value is a finite Decimal")
        unit: object = self.unit
        if not isinstance(unit, DurationUnit):
            raise ValueError("a duration unit is a DurationUnit")


def duration_minutes(duration: Duration, minutes_per_working_day: int | None) -> int | None:
    """Exact integer working minutes, or `None` when the unit cannot be converted.

    Hours convert at 60 minutes. Days convert only with a declared positive
    working-day length (never a default). A result that is not a whole minute is
    unconvertible rather than rounded.
    """
    if duration.unit is DurationUnit.WORKING_MINUTES:
        minutes = duration.value
    elif duration.unit is DurationUnit.WORKING_HOURS:
        minutes = duration.value * 60
    else:
        if type(minutes_per_working_day) is not int or minutes_per_working_day <= 0:
            return None
        minutes = duration.value * minutes_per_working_day
    if minutes != minutes.to_integral_value():
        return None
    return int(minutes)


class CanonicalResult(Protocol):
    """A typed result that renders its own canonical JSON object."""

    def canonical(self) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class CalculationReceipt[R: CanonicalResult]:
    """One calculation's immutable receipt (SCI-R024 output envelope)."""

    method: str
    method_version: str
    analytical_class: AnalyticalClass
    status: CalculationStatus
    authority: AuthorityClass | None
    as_of: int | None
    inputs: tuple[InputRef, ...]
    calendars: tuple[CalendarIdentity, ...]
    engine_version: str | None
    assumptions: tuple[str, ...]
    gaps: tuple[CoverageGap, ...]
    refusal: Refusal | None
    result: R | None
    time_basis: str = TIME_BASIS

    def __post_init__(self) -> None:
        _check_text(self.method, "a method")
        _check_text(self.method_version, "a method version")
        if not isinstance(self.status, CalculationStatus):
            raise ValueError("a status is a CalculationStatus")
        if self.status in _REPORTABLE:
            if self.result is None or self.refusal is not None:
                raise ValueError("a reportable receipt has a result and no refusal")
            if self.authority is None:
                raise ValueError("a reportable receipt names its authority")
            conditional = bool(self.assumptions) or bool(self.gaps)
            if (self.status is CalculationStatus.CONDITIONAL) is not conditional:
                raise ValueError("a receipt is conditional exactly when it states assumptions")
        else:
            if self.result is not None:
                raise ValueError("an unsupported or not-reportable receipt has no result")
            if self.refusal is None or self.refusal.status is not self.status:
                raise ValueError("a refused receipt carries a refusal of its own status")
        for item in self.assumptions:
            _check_text(item, "an assumption")
        object.__setattr__(self, "inputs", _sorted_unique(self.inputs, InputRef.sort_key))
        object.__setattr__(
            self, "calendars", _sorted_unique(self.calendars, lambda item: (item.key, item.sha256))
        )
        object.__setattr__(self, "assumptions", tuple(sorted(set(self.assumptions))))
        object.__setattr__(
            self, "gaps", _sorted_unique(self.gaps, lambda item: (item.code, item.subject))
        )

    def canonical(self) -> dict[str, object]:
        return {
            "schema": "sci-calculation-receipt-v1",
            "method": self.method,
            "method_version": self.method_version,
            "analytical_class": self.analytical_class.value,
            "status": self.status.value,
            "authority": None if self.authority is None else self.authority.value,
            "as_of": self.as_of,
            "time_basis": self.time_basis,
            "inputs": [item.canonical() for item in self.inputs],
            "calendars": [item.canonical() for item in self.calendars],
            "engine_version": self.engine_version,
            "assumptions": list(self.assumptions),
            "gaps": [item.canonical() for item in self.gaps],
            "refusal": None if self.refusal is None else self.refusal.canonical(),
            "result": None if self.result is None else self.result.canonical(),
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            RECEIPT_DIGEST_PREFIX + canonical_json_bytes(self.canonical())
        ).hexdigest()


def _sorted_unique[T](items: Sequence[T], key: Callable[[T], tuple[str, ...]]) -> tuple[T, ...]:
    return tuple(sorted(set(items), key=key))


def refused_receipt[R: CanonicalResult](
    *,
    method: str,
    method_version: str,
    authority: AuthorityClass | None,
    as_of: int | None,
    inputs: Sequence[InputRef],
    calendars: Sequence[CalendarIdentity],
    engine_version: str | None,
    refusal: Refusal,
) -> CalculationReceipt[R]:
    """An `UNSUPPORTED` or `NOT_REPORTABLE` receipt: the refusal, never a number."""
    return CalculationReceipt(
        method=method,
        method_version=method_version,
        analytical_class=AnalyticalClass.DERIVATION,
        status=refusal.status,
        authority=authority,
        as_of=as_of,
        inputs=tuple(inputs),
        calendars=tuple(calendars),
        engine_version=engine_version,
        assumptions=(),
        gaps=(),
        refusal=refusal,
        result=None,
    )


def reportable_receipt[R: CanonicalResult](
    *,
    method: str,
    method_version: str,
    analytical_class: AnalyticalClass,
    authority: AuthorityClass,
    as_of: int | None,
    inputs: Sequence[InputRef],
    calendars: Sequence[CalendarIdentity],
    engine_version: str | None,
    assumptions: Sequence[str],
    gaps: Sequence[CoverageGap],
    result: R,
) -> CalculationReceipt[R]:
    """`EXACT` without assumptions or gaps, else `CONDITIONAL` on them."""
    conditional = bool(assumptions) or bool(gaps)
    return CalculationReceipt(
        method=method,
        method_version=method_version,
        analytical_class=analytical_class,
        status=CalculationStatus.CONDITIONAL if conditional else CalculationStatus.EXACT,
        authority=authority,
        as_of=as_of,
        inputs=tuple(inputs),
        calendars=tuple(calendars),
        engine_version=engine_version,
        assumptions=tuple(assumptions),
        gaps=tuple(gaps),
        refusal=None,
        result=result,
    )

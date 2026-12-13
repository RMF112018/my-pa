"""SCI-WP04: the shared calculation receipt contract (SCI-T024).

Repeatability, input order, single-input sensitivity, exact units and the
numberless-refusal invariant. All data is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Final

import pytest

from my_pa.domain.schedule.scenario.model import (
    CalendarException,
    LagCalendar,
    ScenarioCalendar,
    parse_instant,
)
from my_pa.domain.sci.planning import (
    BackplanLink,
    BackplanRequest,
    BackplanStep,
    StepKind,
    backplan,
)
from my_pa.domain.sci.receipt import (
    REFUSAL_STATUS,
    AnalyticalClass,
    AuthorityClass,
    CalculationReceipt,
    CalculationStatus,
    Duration,
    DurationUnit,
    InputRef,
    Refusal,
    RefusalReason,
    calendar_identity,
    duration_minutes,
)

STD: Final = ScenarioCalendar("std", (((480, 960),),) * 5 + ((), ()))


def src(name: str, version: str | None = "v1") -> InputRef:
    return InputRef("synthetic_fixture", name, version)


def request(*steps: BackplanStep, links: tuple[BackplanLink, ...] | None = None) -> BackplanRequest:
    default_steps = (
        BackplanStep(
            "x:A",
            "A",
            durations=(Duration(Decimal(960), DurationUnit.WORKING_MINUTES),),
            source=src("a"),
        ),
        BackplanStep(
            "x:B",
            "B",
            durations=(Duration(Decimal(1920), DurationUnit.WORKING_MINUTES),),
            source=src("b"),
        ),
        BackplanStep("x:MS", "MS", StepKind.MILESTONE, source=src("ms")),
    )
    return BackplanRequest(
        required_by=parse_instant("2027-01-15T16:00"),
        as_of=parse_instant("2027-01-11T08:00"),
        authority=AuthorityClass.WORKING_SCHEDULE,
        calendars=(STD,),
        default_calendar="std",
        steps=steps or default_steps,
        links=links
        if links is not None
        else (BackplanLink("x:A", "x:MS"), BackplanLink("x:B", "x:MS")),
        lag_calendar=LagCalendar.PREDECESSOR,
        inputs=(src("plan"),),
    )


def test_same_inputs_give_the_same_digest() -> None:
    """SCI-T024 repeatability."""
    assert backplan(request()).digest == backplan(request()).digest


def test_input_order_does_not_change_the_receipt() -> None:
    """SCI-T024: permuted steps, links and inputs are one receipt."""
    base = request()
    permuted = replace(
        base,
        steps=tuple(reversed(base.steps)),
        links=tuple(reversed(base.links)),
        inputs=(src("plan"), src("plan")),
    )
    first, second = backplan(base), backplan(permuted)
    assert first.canonical() == second.canonical()
    assert first.digest == second.digest


def test_one_minute_of_one_duration_changes_the_result_and_digest() -> None:
    """SCI-T024 single-input sensitivity: B 1921 min starts one minute earlier."""
    base = request()
    longer = replace(
        base,
        steps=(
            base.steps[0],
            replace(
                base.steps[1], durations=(Duration(Decimal(1921), DurationUnit.WORKING_MINUTES),)
            ),
            base.steps[2],
        ),
    )
    first, second = backplan(base), backplan(longer)
    assert first.digest != second.digest
    starts = {item.key: item.latest_start for item in second.result.steps}
    assert starts["x:B"] == parse_instant("2027-01-11T15:59")


def test_a_source_version_change_changes_the_digest_only() -> None:
    """SCI-T024: a new source version is a different receipt with the same numbers."""
    base = request()
    revised = replace(base, inputs=(src("plan", "v2"),))
    first, second = backplan(base), backplan(revised)
    assert first.digest != second.digest
    assert first.result == second.result


def test_an_unversioned_input_cannot_be_exact() -> None:
    """SCI-T024: invalid/absent version identity downgrades to CONDITIONAL with a gap."""
    receipt = backplan(replace(request(), inputs=(src("plan", None),)))
    assert receipt.status is CalculationStatus.CONDITIONAL
    assert [(gap.code, gap.subject) for gap in receipt.gaps] == [
        ("unversioned_input", "synthetic_fixture:plan")
    ]


def test_a_calendar_identity_tracks_its_holidays() -> None:
    """SCI-T024/T025: one key, two definitions, two identities."""
    holiday = ScenarioCalendar("std", STD.week, (CalendarException(date(2027, 1, 13), ()),))
    assert calendar_identity(STD).key == calendar_identity(holiday).key
    assert calendar_identity(STD).sha256 != calendar_identity(holiday).sha256
    assert calendar_identity(STD) == calendar_identity(ScenarioCalendar("std", STD.week))


@pytest.mark.parametrize(
    ("value", "unit", "per_day", "expected"),
    [
        ("150", DurationUnit.WORKING_MINUTES, None, 150),
        ("2.5", DurationUnit.WORKING_HOURS, None, 150),
        ("-4", DurationUnit.WORKING_HOURS, None, -240),
        ("1.25", DurationUnit.WORKING_DAYS, 480, 600),
        ("1.25", DurationUnit.WORKING_DAYS, 600, 750),
        ("1", DurationUnit.WORKING_DAYS, None, None),
        ("1", DurationUnit.WORKING_DAYS, 0, None),
        ("0.5", DurationUnit.WORKING_MINUTES, None, None),
        ("0.001", DurationUnit.WORKING_DAYS, 480, None),
    ],
)
def test_duration_conversion_is_exact_or_refused(
    value: str, unit: DurationUnit, per_day: int | None, expected: int | None
) -> None:
    """SCI-T024: exact Decimal units; no default day length, no rounding."""
    assert duration_minutes(Duration(Decimal(value), unit), per_day) == expected


def test_a_duration_refuses_a_non_decimal_value() -> None:
    """SCI-T024: no float reaches a calculation."""
    with pytest.raises(ValueError, match="finite Decimal"):
        Duration(1.5, DurationUnit.WORKING_HOURS)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite Decimal"):
        Duration(Decimal("NaN"), DurationUnit.WORKING_HOURS)


def _receipt(**changes: object) -> CalculationReceipt[_Number]:
    fields: dict[str, object] = {
        "method": "sci.test",
        "method_version": "v1",
        "analytical_class": AnalyticalClass.DERIVATION,
        "status": CalculationStatus.UNSUPPORTED,
        "authority": AuthorityClass.WORKING_SCHEDULE,
        "as_of": 0,
        "inputs": (),
        "calendars": (),
        "engine_version": None,
        "assumptions": (),
        "gaps": (),
        "refusal": Refusal(RefusalReason.CALENDAR_MISSING),
        "result": None,
    }
    fields.update(changes)
    return CalculationReceipt(**fields)


class _Number:
    def canonical(self) -> dict[str, object]:
        return {"minutes": 1}


def test_an_unsupported_receipt_cannot_carry_a_result() -> None:
    """SCI-T024: unsupported cases never produce a number."""
    with pytest.raises(ValueError, match="no result"):
        _receipt(result=_Number())
    with pytest.raises(ValueError, match="no result"):
        _receipt(
            status=CalculationStatus.NOT_REPORTABLE,
            refusal=Refusal(RefusalReason.CYCLE),
            result=_Number(),
        )


def test_a_refusal_carries_its_own_status() -> None:
    """SCI-T024: a cycle is NOT_REPORTABLE, a missing calendar UNSUPPORTED; never crossed."""
    assert REFUSAL_STATUS[RefusalReason.CYCLE] is CalculationStatus.NOT_REPORTABLE
    assert REFUSAL_STATUS[RefusalReason.CALENDAR_MISSING] is CalculationStatus.UNSUPPORTED
    with pytest.raises(ValueError, match="its own status"):
        _receipt(status=CalculationStatus.NOT_REPORTABLE)


def test_a_reportable_receipt_needs_a_result_and_an_authority() -> None:
    """SCI-T024: no EXACT receipt without authority; CONDITIONAL iff assumptions."""
    with pytest.raises(ValueError, match="result and no refusal"):
        _receipt(status=CalculationStatus.EXACT)
    with pytest.raises(ValueError, match="names its authority"):
        _receipt(status=CalculationStatus.EXACT, refusal=None, result=_Number(), authority=None)
    with pytest.raises(ValueError, match="conditional exactly"):
        _receipt(status=CalculationStatus.EXACT, refusal=None, result=_Number(), assumptions=("x",))
    with pytest.raises(ValueError, match="conditional exactly"):
        _receipt(status=CalculationStatus.CONDITIONAL, refusal=None, result=_Number())

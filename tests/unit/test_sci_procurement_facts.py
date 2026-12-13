"""SCI-WP05 slice 1: strict parsing of UC01 long-lead facts (SCI-T028).

The parser fails closed on every unknown key, token, unit, malformed instant,
non-decimal or negative duration and unversioned source. All data is synthetic.
"""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest

from my_pa.domain.schedule.scenario.model import parse_instant
from my_pa.domain.sci.receipt import Duration, DurationUnit, InputRef
from my_pa.domain.sci_procurement.facts import (
    CHAIN_ORDER,
    ApprovalStatus,
    LeadComponent,
    LeadComponentKind,
    ProcurementInputError,
    ReleaseStatus,
    SourceStamp,
    parse_long_lead_item,
)


def source(name: str) -> dict[str, object]:
    return {
        "family": "synthetic_fixture",
        "identity": name,
        "version": "v1",
        "as_of": "2027-01-04T08:00",
    }


def document() -> dict[str, object]:
    return {
        "item_key": "ahu-1",
        "need_by": "2027-03-01T08:00",
        "need_source": source("need"),
        "calendar_id": "std",
        "release_status": "not_released",
        "released_at": None,
        "approval_status": "not_submitted",
        "components": [
            {"kind": kind.value, "value": "2", "unit": "working_days", "source": source(kind.value)}
            for kind in reversed(CHAIN_ORDER)
        ],
    }


def refusal(value: object) -> tuple[str, str]:
    with pytest.raises(ProcurementInputError) as raised:
        parse_long_lead_item(value)
    return raised.value.code, raised.value.path


def test_a_complete_document_parses_into_typed_facts_in_chain_order() -> None:
    item = parse_long_lead_item(document())
    assert item.need_by == parse_instant("2027-03-01T08:00")
    assert item.release_status is ReleaseStatus.NOT_RELEASED
    assert item.approval_status is ApprovalStatus.NOT_SUBMITTED
    assert [entry.kind for entry in item.components] == list(CHAIN_ORDER)
    assert item.components[0].duration == Duration(Decimal("2"), DurationUnit.WORKING_DAYS)
    assert item.need_source == SourceStamp(
        InputRef("synthetic_fixture", "need", "v1"), parse_instant("2027-01-04T08:00")
    )


def test_the_unknown_token_is_a_status_not_a_release() -> None:
    raw = document()
    raw["release_status"] = "unknown"
    raw["approval_status"] = "unknown"
    item = parse_long_lead_item(raw)
    assert item.release_status is ReleaseStatus.UNKNOWN
    assert item.approval_status is ApprovalStatus.UNKNOWN


def test_released_at_and_a_component_calendar_parse() -> None:
    raw = document()
    raw["release_status"] = "released"
    raw["released_at"] = "2027-01-05T08:00"
    components = raw["components"]
    assert isinstance(components, list)
    components[0]["calendar_id"] = "carrier"
    item = parse_long_lead_item(raw)
    assert item.released_at == parse_instant("2027-01-05T08:00")
    assert {entry.calendar_id for entry in item.components} == {None, "carrier"}


def _mutated(path: tuple[object, ...], value: object, *, delete: bool = False) -> object:
    raw: object = copy.deepcopy(document())
    target = raw
    for step in path[:-1]:
        target = target[step]  # type: ignore[index]
    if delete:
        del target[path[-1]]  # type: ignore[attr-defined]
    else:
        target[path[-1]] = value  # type: ignore[index]
    return raw


@pytest.mark.parametrize(
    ("path", "value", "expected"),
    [
        (("release_status",), "partially_released", ("token_unknown", "item.release_status")),
        (("release_status",), "Released", ("token_unknown", "item.release_status")),
        (("release_status",), None, ("token_unknown", "item.release_status")),
        (("approval_status",), "approved_as_noted", ("token_unknown", "item.approval_status")),
        (
            ("components", 0, "kind"),
            "installation",
            ("token_unknown", "item.components[0].kind"),
        ),
        (
            ("components", 0, "unit"),
            "calendar_days",
            ("token_unknown", "item.components[0].unit"),
        ),
        (("components", 0, "value"), 2.5, ("decimal_invalid", "item.components[0].value")),
        (("components", 0, "value"), 2, ("decimal_invalid", "item.components[0].value")),
        (("components", 0, "value"), "-1", ("decimal_invalid", "item.components[0].value")),
        (("components", 0, "value"), "1e3", ("decimal_invalid", "item.components[0].value")),
        (("components", 0, "value"), "NaN", ("decimal_invalid", "item.components[0].value")),
        (
            ("components", 0, "source", "version"),
            None,
            ("text_expected", "item.components[0].source.version"),
        ),
        (
            ("components", 0, "calendar_id"),
            "Not A Key",
            ("calendar_invalid", "item.components[0].calendar_id"),
        ),
        (("need_by",), "2027-03-01", ("instant_invalid", "item.need_by")),
        (("need_by",), "2101-01-01T00:00", ("instant_invalid", "item.need_by")),
        (("released_at",), "soon", ("instant_invalid", "item.released_at")),
        (("need_source", "as_of"), 0, ("instant_invalid", "item.need_source.as_of")),
        (("need_source", "extra"), "x", ("key_unknown", "item.need_source.extra")),
        (("surprise",), "x", ("key_unknown", "item.surprise")),
        (("calendar_id",), "", ("calendar_invalid", "item.calendar_id")),
        (("components",), {"kind": "fabrication"}, ("list_expected", "item.components")),
        (("item_key",), "has space", ("item_key_invalid", "item_key")),
    ],
)
def test_bad_values_fail_closed(
    path: tuple[object, ...], value: object, expected: tuple[str, str]
) -> None:
    assert refusal(_mutated(path, value)) == expected


@pytest.mark.parametrize(
    "field", ["need_by", "need_source", "released_at", "components", "approval_status"]
)
def test_a_missing_field_fails_closed(field: str) -> None:
    assert refusal(_mutated((field,), None, delete=True)) == ("key_missing", f"item.{field}")


def test_a_non_mapping_fails_closed() -> None:
    assert refusal(["item"]) == ("object_expected", "item")


def test_an_unversioned_source_is_refused_at_construction() -> None:
    with pytest.raises(ProcurementInputError, match="version_missing"):
        SourceStamp(InputRef("synthetic_fixture", "need"), 0)


def test_a_negative_component_is_refused_at_construction() -> None:
    with pytest.raises(ProcurementInputError, match="duration_negative"):
        LeadComponent(
            LeadComponentKind.SHIPPING,
            Duration(Decimal("-1"), DurationUnit.WORKING_DAYS),
            SourceStamp(InputRef("synthetic_fixture", "x", "v1"), 0),
        )


def test_the_chain_order_is_spelled_and_complete() -> None:
    assert [kind.value for kind in CHAIN_ORDER] == [
        "submittal_preparation",
        "submittal_review",
        "fabrication",
        "shipping",
        "inspection",
    ]
    assert set(CHAIN_ORDER) == set(LeadComponentKind)

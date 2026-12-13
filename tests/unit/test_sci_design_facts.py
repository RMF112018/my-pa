"""SCI-WP05 slice 2: strict parsing of UC02/11/12 design facts (SCI-T029).

The parsers fail closed on every unknown key, token, malformed instant,
duplicated date kind, unversioned source and unevidenced confirmed relation.
The `unknown` status is a status, never closed or approved. All data is
synthetic and invented.
"""

from __future__ import annotations

import copy

import pytest

from my_pa.domain.schedule.scenario.model import parse_instant
from my_pa.domain.sci.receipt import InputRef
from my_pa.domain.sci_design.facts import (
    DECIDED_STATUSES,
    AuthorityRole,
    Binding,
    DatedFact,
    DateKind,
    DesignInputError,
    ItemKind,
    ItemStatus,
    Provenance,
    Relation,
    RelationKind,
    SourceStamp,
    parse_design_item,
    parse_relation,
)


def source(name: str = "a-101") -> dict[str, object]:
    return {
        "family": "synthetic_fixture",
        "identity": name,
        "version": "v1",
        "as_of": "2027-01-04T08:00",
    }


def document() -> dict[str, object]:
    return {
        "key": "dwg-a101-r2",
        "kind": "drawing",
        "subject": "level2.duct-main",
        "native_number": "A-101",
        "revision": 2,
        "revision_scheme": "numeric",
        "status": "approved",
        "authority": "engineer",
        "source": source(),
        "locator": "sheet A-101 detail 4",
        "binding": "source_bound",
        "current_verified": True,
        "pdi_enrolled": True,
        "hold_point": False,
        "requirement": {"attribute": "duct_size", "value": "600x400"},
        "dates": [
            {"kind": "issued", "at": "2027-01-04T08:00"},
            {"kind": "approved", "at": "2027-01-01T08:00"},
        ],
        "refs": {"package": "pkg-mech", "workfront": None, "activity": "act-200"},
    }


def relation_document() -> dict[str, object]:
    return {
        "kind": "relies_on",
        "from_key": "sub-17",
        "to_key": "dwg-a101-r2",
        "provenance": "source_link",
        "evidence": source("link-1"),
        "relied_at": "2027-01-05T08:00",
    }


def refusal(value: object, parser: object = parse_design_item) -> tuple[str, str]:
    assert callable(parser)
    with pytest.raises(DesignInputError) as raised:
        parser(value)
    return raised.value.code, raised.value.path


def test_a_complete_document_parses_into_typed_facts() -> None:
    item = parse_design_item(document())
    assert item.kind is ItemKind.DRAWING
    assert item.status is ItemStatus.APPROVED
    assert item.authority is AuthorityRole.ENGINEER
    assert item.binding is Binding.SOURCE_BOUND
    assert item.source.ref == InputRef("synthetic_fixture", "a-101", "v1")
    assert item.locator == "sheet A-101 detail 4"
    assert item.family == ("drawing", "A-101")
    assert item.requirement is not None
    assert (item.requirement.attribute, item.requirement.value) == ("duct_size", "600x400")
    # dates are stored in DateKind order, and each kind is read only as itself
    assert [fact.kind for fact in item.dates] == [DateKind.APPROVED, DateKind.ISSUED]
    assert item.date_of(DateKind.ISSUED) == parse_instant("2027-01-04T08:00")
    assert item.date_of(DateKind.APPROVED) == parse_instant("2027-01-01T08:00")
    assert item.date_of(DateKind.RESPONDED) is None
    assert item.date_of(DateKind.DUE) is None
    assert (item.refs.package, item.refs.workfront, item.refs.activity) == (
        "pkg-mech",
        None,
        "act-200",
    )


def test_the_unknown_status_is_a_status_never_decided() -> None:
    value = document()
    value["status"] = "unknown"
    item = parse_design_item(value)
    assert item.status is ItemStatus.UNKNOWN
    assert item.status not in DECIDED_STATUSES
    assert frozenset({ItemStatus.APPROVED, ItemStatus.CLOSED}) == DECIDED_STATUSES


def test_an_identity_missing_rfi_and_a_null_revision_parse_as_facts() -> None:
    value = document()
    value.update(kind="rfi", native_number=None, revision=None, status="open", requirement=None)
    item = parse_design_item(value)
    assert item.native_number is None
    assert item.revision is None
    assert item.family == ("rfi", "")


def _set(path: tuple[str, ...], new: object) -> dict[str, object]:
    value = copy.deepcopy(document())
    target: dict[str, object] = value
    for key in path[:-1]:
        inner = target[key]
        assert isinstance(inner, dict)
        target = inner
    target[path[-1]] = new
    return value


BAD: list[tuple[tuple[str, ...], object, str]] = [
    (("kind",), "sketch", "token_unknown"),
    (("status",), "issued_for_construction", "token_unknown"),
    (("status",), "UNKNOWN", "token_unknown"),
    (("authority",), "foreman", "token_unknown"),
    (("binding",), "draft", "token_unknown"),
    (("revision",), -1, "revision_invalid"),
    (("revision",), "2", "revision_invalid"),
    (("revision",), True, "revision_invalid"),
    (("current_verified",), "yes", "bool_expected"),
    (("pdi_enrolled",), 1, "bool_expected"),
    (("hold_point",), None, "bool_expected"),
    (("source", "version"), None, "text_expected"),
    (("source", "as_of"), "2027-01-04", "instant_invalid"),
    (("locator",), "", "text_expected"),
    (("subject",), "level 2", "key_invalid"),
    (("native_number",), "", "key_invalid"),
    (("requirement",), {"attribute": "duct_size"}, "key_missing"),
    (("requirement",), {"attribute": "duct size", "value": "x"}, "key_invalid"),
    (("dates",), [{"kind": "decided", "at": "2027-01-04T08:00"}], "token_unknown"),
    (("dates",), [{"kind": "due", "at": "tomorrow"}], "instant_invalid"),
    (("dates",), "2027-01-04T08:00", "list_expected"),
    (("refs", "workfront"), "wf 1", "key_invalid"),
    (("surprise",), 1, "key_unknown"),
]


@pytest.mark.parametrize(("path", "value", "code"), BAD)
def test_bad_values_fail_closed(path: tuple[str, ...], value: object, code: str) -> None:
    assert refusal(_set(path, value))[0] == code


def test_a_duplicated_date_kind_fails_closed() -> None:
    value = document()
    value["dates"] = [
        {"kind": "issued", "at": "2027-01-04T08:00"},
        {"kind": "issued", "at": "2027-01-05T08:00"},
    ]
    assert refusal(value) == ("date_duplicate", "item.dates[1].kind")


def test_a_missing_field_fails_closed() -> None:
    for name in document():
        value = document()
        del value[name]
        assert refusal(value) == ("key_missing", f"item.{name}")


def test_an_unversioned_source_is_refused_at_construction() -> None:
    with pytest.raises(DesignInputError):
        SourceStamp(InputRef("synthetic_fixture", "a-101"), 0)


def test_a_date_fact_must_be_an_integer_instant() -> None:
    with pytest.raises(DesignInputError):
        DatedFact(DateKind.DUE, "2027-01-04")  # type: ignore[arg-type]


def test_a_relation_parses_with_its_provenance() -> None:
    relation = parse_relation(relation_document())
    assert relation.kind is RelationKind.RELIES_ON
    assert relation.provenance is Provenance.SOURCE_LINK
    assert relation.confirmed
    assert relation.relied_at == parse_instant("2027-01-05T08:00")


def test_a_text_only_candidate_relation_needs_no_evidence_and_is_not_confirmed() -> None:
    value = relation_document()
    value.update(kind="affects", provenance="candidate", evidence=None, relied_at=None)
    relation = parse_relation(value)
    assert relation.provenance is Provenance.CANDIDATE
    assert not relation.confirmed


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"provenance": "source_link", "evidence": None}, "evidence_missing"),
        ({"provenance": "human_confirmed", "evidence": None}, "evidence_missing"),
        ({"provenance": "inferred"}, "token_unknown"),
        ({"kind": "causes"}, "token_unknown"),
        ({"relied_at": None}, "instant_invalid"),
        ({"kind": "affects"}, "relied_at_unexpected"),
        ({"to_key": "sub-17"}, "relation_self"),
        (
            {"evidence": {"family": "f", "identity": "i", "as_of": "2027-01-04T08:00"}},
            "key_missing",
        ),
        ({"extra": 1}, "key_unknown"),
    ],
)
def test_bad_relations_fail_closed(changes: dict[str, object], code: str) -> None:
    value = relation_document()
    value.update(changes)
    assert refusal(value, parse_relation)[0] == code


def test_a_confirmed_relation_without_evidence_is_refused_at_construction() -> None:
    with pytest.raises(DesignInputError) as raised:
        Relation(RelationKind.AFFECTS, "a", "b", Provenance.HUMAN_CONFIRMED, None)
    assert raised.value.code == "evidence_missing"

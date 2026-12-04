"""WP-CSIG: the two `constraint_signals.*` commands and what they sit in.

Pure construction tests: no database, no transport. A malformed request reaches
`InvalidRequestError` before any handler runs, and nothing server-owned (a
principal, a key, a state, a score) is a field a caller can set.
"""

from __future__ import annotations

from typing import Any, Final

import pytest

from my_pa.application.commands import ListConstraintSignals, ReviewConstraintSignals
from my_pa.application.errors import InvalidRequestError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import (
    Capability,
    is_destructive_capability,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.project_controls.signals import MAX_SIGNAL_REVIEW_BATCH
from my_pa.domain.source.registry import issue_identifier

PROJECT: Final = issue_identifier(IdKind.PROJECT)
CONSTRAINT: Final = issue_identifier(IdKind.PROJECT_CONSTRAINT)
SIGNAL: Final = issue_identifier(IdKind.CONSTRAINT_SIGNAL)


def _review(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "signal_id": SIGNAL,
        "decision": "confirm",
        "expected_version": 1,
    }
    values.update(overrides)
    return values


# --- list ----------------------------------------------------------------------------


def test_list_defaults_to_the_undecided_signals_of_a_project() -> None:
    command = ListConstraintSignals(project_id=PROJECT)
    assert command.state == "new"
    assert command.signal_kind is None
    assert command.constraint_id is None


def test_list_accepts_every_state_every_kind_and_all_states() -> None:
    for state in ("new", "confirmed", "dismissed", None):
        assert ListConstraintSignals(project_id=PROJECT, state=state).state == state
    for kind in ("match", "candidate"):
        assert ListConstraintSignals(project_id=PROJECT, signal_kind=kind).signal_kind == kind
    assert ListConstraintSignals(project_id=PROJECT, constraint_id=CONSTRAINT, limit=10)


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_id": "prj_not-an-id"},
        {"project_id": CONSTRAINT},
        {"state": "reviewed"},
        {"state": ""},
        {"signal_kind": "maybe"},
        {"constraint_id": PROJECT},
        {"limit": 0},
        {"cursor": 7},
    ],
)
def test_list_refuses_a_malformed_selector(overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {"project_id": PROJECT}
    values.update(overrides)
    with pytest.raises(InvalidRequestError):
        ListConstraintSignals(**values)


# --- review ----------------------------------------------------------------------------


def test_review_takes_one_to_a_hundred_decisions() -> None:
    assert ReviewConstraintSignals(PROJECT, (_review(),)).reviews
    many = tuple(
        _review(signal_id=issue_identifier(IdKind.CONSTRAINT_SIGNAL))
        for _ in range(MAX_SIGNAL_REVIEW_BATCH)
    )
    assert len(ReviewConstraintSignals(PROJECT, many).reviews) == MAX_SIGNAL_REVIEW_BATCH


@pytest.mark.parametrize(
    "review",
    [
        _review(decision="maybe"),
        _review(decision="Confirm"),
        _review(signal_id="csg_short"),
        _review(signal_id=CONSTRAINT),
        _review(expected_version=0),
        _review(expected_version=-1),
        _review(expected_version=True),
        _review(expected_version="1"),
        {"signal_id": SIGNAL, "decision": "confirm"},
        {"decision": "confirm", "expected_version": 1},
        _review(principal_id="prn_forged"),
        _review(state="confirmed"),
        _review(evidence_link_id="cevd_forged"),
    ],
)
def test_review_refuses_a_malformed_or_extra_field_decision(review: dict[str, object]) -> None:
    with pytest.raises(InvalidRequestError):
        ReviewConstraintSignals(PROJECT, (review,))


@pytest.mark.parametrize("count", [0, MAX_SIGNAL_REVIEW_BATCH + 1])
def test_review_refuses_an_empty_or_oversized_batch(count: int) -> None:
    reviews = tuple(
        _review(signal_id=issue_identifier(IdKind.CONSTRAINT_SIGNAL)) for _ in range(count)
    )
    with pytest.raises(InvalidRequestError):
        ReviewConstraintSignals(PROJECT, reviews)


def test_review_refuses_a_signal_decided_twice_in_one_call() -> None:
    with pytest.raises(InvalidRequestError):
        ReviewConstraintSignals(PROJECT, (_review(), _review(decision="dismiss")))


def test_review_refuses_a_list_that_is_not_a_tuple() -> None:
    with pytest.raises(InvalidRequestError):
        ReviewConstraintSignals(PROJECT, [_review()])  # type: ignore[arg-type]


def test_the_review_schema_is_closed_and_names_both_decisions() -> None:
    schema: Any = ReviewConstraintSignals.mcp_payload_properties["reviews"]
    item = schema["items"]
    assert item["additionalProperties"] is False
    assert set(item["required"]) == {"signal_id", "decision", "expected_version"}
    assert item["properties"]["decision"]["enum"] == ["confirm", "dismiss"]
    assert schema["maxItems"] == MAX_SIGNAL_REVIEW_BATCH


# --- nothing server-owned is a field --------------------------------------------------


@pytest.mark.parametrize("command", [ListConstraintSignals, ReviewConstraintSignals])
def test_no_command_carries_a_principal_key_or_origin(command: type) -> None:
    fields = set(command.__dataclass_fields__)  # type: ignore[attr-defined]
    assert not fields & {"principal_id", "idempotency_key", "request_id", "purpose", "origin"}


# --- the vocabulary each capability sits in -------------------------------------------


def test_list_is_a_constraint_read_and_review_a_destructive_authoring_write() -> None:
    listing = Capability.CONSTRAINT_SIGNALS_LIST
    review = Capability.CONSTRAINT_SIGNALS_REVIEW
    assert permitted_purposes(listing) == frozenset({Purpose.CONSTRAINT_READ})
    assert permitted_purposes(review) == frozenset({Purpose.CONSTRAINT_AUTHORING})
    assert not is_write_capability(listing)
    assert is_write_capability(review)
    # A review changes an existing row, so it is not an additive write.
    assert is_destructive_capability(review)


def test_the_family_is_its_own_and_not_under_constraints() -> None:
    for capability in (Capability.CONSTRAINT_SIGNALS_LIST, Capability.CONSTRAINT_SIGNALS_REVIEW):
        assert capability.value.startswith("constraint_signals.")
        assert not capability.value.startswith("constraints.")

"""WP-SUS-2: the three `standup_signals.*` commands refuse what the store never accepts."""

from __future__ import annotations

import pytest

from my_pa.adapters.normalization import _BUILDERS
from my_pa.application.commands import (
    ListStandupSignals,
    PackStandupSignals,
    ReviewStandupSignals,
)
from my_pa.application.errors import InvalidRequestError
from my_pa.domain.identity.operation import Capability

SIGNAL = "stsg_0123456789abcdef"


def test_the_pack_defaults_and_bounds() -> None:
    command = PackStandupSignals()
    assert (command.meeting_id, command.limit, command.cursor) == ("latest", 60, None)
    PackStandupSignals(meeting_id="mtg_0123456789abcdef", team_member="Jo", limit=200)
    for bad in (
        {"meeting_id": "nope"},
        {"limit": 0},
        {"limit": 201},
        {"limit": True},
        {"team_member": "  "},
        {"project": "x" * 201},
        {"cursor": ""},
    ):
        with pytest.raises(InvalidRequestError):
            PackStandupSignals(**bad)  # type: ignore[arg-type]


def test_the_list_takes_closed_states_and_kinds() -> None:
    assert ListStandupSignals().state == "new"
    ListStandupSignals(state=None, signal_kind="new_item", cursor=SIGNAL)
    for bad in ({"state": "done"}, {"signal_kind": "x"}, {"cursor": "o1"}, {"limit": 51}):
        with pytest.raises(InvalidRequestError):
            ListStandupSignals(**bad)  # type: ignore[arg-type]


def test_a_review_is_a_bounded_batch_of_distinct_decisions() -> None:
    good = {"signal_id": SIGNAL, "decision": "apply", "expected_version": 1}
    ReviewStandupSignals(reviews=(good,))
    for bad in (
        (),
        tuple({**good, "signal_id": f"stsg_{index:016d}"} for index in range(101)),
        (good, good),
        ({**good, "decision": "accept"},),
        ({**good, "expected_version": 0},),
        ({**good, "expected_version": True},),
        ({**good, "signal_id": "stsr_0123456789abcdef"},),
        ({**good, "extra": 1},),
    ):
        with pytest.raises(InvalidRequestError):
            ReviewStandupSignals(reviews=bad)  # type: ignore[arg-type]


def test_the_wire_array_becomes_a_tuple() -> None:
    build = _BUILDERS[Capability.STANDUP_SIGNALS_REVIEW]
    command = build(
        {"reviews": [{"signal_id": SIGNAL, "decision": "dismiss", "expected_version": 2}]}
    )
    assert isinstance(command, ReviewStandupSignals) and isinstance(command.reviews, tuple)

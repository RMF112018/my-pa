"""Why a Meeting's record is missing before a cutoff, and who can supply it."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest

from my_pa.domain.meeting.availability import (
    Binding,
    MeetingAvailability,
    MeetingFacts,
    Original,
    Statement,
    availability,
    bind,
    next_step,
    outcome,
)

CUTOFF: Final = datetime(2026, 11, 20, 8, tzinfo=UTC)
HELD: Final = MeetingFacts(
    cancelled=False,
    start_at=CUTOFF - timedelta(hours=20),
    end_at=CUTOFF - timedelta(hours=19),
    updated_at=CUTOFF - timedelta(days=2),
    version=1,
)


@pytest.mark.parametrize(
    ("facts", "notes", "transcript", "expected"),
    [
        (HELD, True, True, MeetingAvailability.READY),
        (HELD, True, False, MeetingAvailability.NOTES_ONLY),
        (HELD, False, True, MeetingAvailability.TRANSCRIPT_ONLY),
        (HELD, False, False, MeetingAvailability.NOTHING_RECORDED),
        (replace(HELD, cancelled=True), False, False, MeetingAvailability.CANCELLED),
        # A cancelled Meeting that was held after all: the record decides, not the calendar.
        (replace(HELD, cancelled=True), True, False, MeetingAvailability.NOTES_ONLY),
        (replace(HELD, later_transcripts=1), False, False, MeetingAvailability.AFTER_CUTOFF),
        (replace(HELD, pending_handwriting=2), False, False, "handwriting_pending"),
        # Rescheduled to a later day: it has not been held.
        (
            replace(HELD, start_at=CUTOFF + timedelta(days=1), end_at=None, version=2),
            False,
            False,
            MeetingAvailability.NOT_ENDED,
        ),
        (replace(HELD, end_at=CUTOFF), False, False, MeetingAvailability.NOT_ENDED),
    ],
)
def test_each_reason_is_named(
    facts: MeetingFacts, notes: bool, transcript: bool, expected: str
) -> None:
    found = availability(facts, has_notes=notes, has_transcript=transcript, cutoff=CUTOFF)
    assert found == expected


def test_every_gap_has_a_next_step() -> None:
    settled = {
        MeetingAvailability.READY,
        MeetingAvailability.TRANSCRIPT_ONLY,
        MeetingAvailability.CANCELLED,
    }
    for state in MeetingAvailability:
        assert (next_step(state).probe is None) == (state in settled)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"held_at": HELD.start_at}, Binding.BOUND),
        ({"meeting_id": "mtg_a"}, Binding.BOUND),
        ({"meeting_id": "mtg_a", "held_at": HELD.start_at}, Binding.BOUND),
        # The same subject at another Meeting, by its id or by its start.
        ({"meeting_id": "mtg_b"}, Binding.OTHER_OCCURRENCE),
        ({"held_at": HELD.start_at + timedelta(days=7)}, Binding.OTHER_OCCURRENCE),
        # It says two things, or nothing: a title is no identity.
        ({"meeting_id": "mtg_a", "held_at": CUTOFF}, Binding.UNRESOLVED),
        ({}, Binding.UNRESOLVED),
        ({"meeting_id": "mtg_a", "readable_by": None}, Binding.UNRESOLVED),
        ({"meeting_id": "mtg_a", "readable_by": CUTOFF}, Binding.AFTER_CUTOFF),
    ],
)
def test_original_minutes_bind_only_to_their_own_occurrence(
    change: dict[str, Any], expected: Binding
) -> None:
    minutes = replace(Original("file 7, version 2", CUTOFF - timedelta(hours=1)), **change)
    assert bind(minutes, "mtg_a", HELD, cutoff=CUTOFF) is expected


def test_only_a_stated_decision_is_an_outcome() -> None:
    said = {one: outcome(one, binding=Binding.BOUND, facts=HELD) for one in Statement}
    assert said == {
        Statement.AGENDA: None,
        Statement.DISCUSSED: None,
        Statement.DECIDED: "reported",
        Statement.SIGNED: "corroborated",
    }
    for binding in Binding:
        if binding is not Binding.BOUND:
            assert outcome(Statement.SIGNED, binding=binding, facts=HELD) is None
    cancelled = replace(HELD, cancelled=True)
    assert outcome(Statement.DECIDED, binding=Binding.BOUND, facts=cancelled) is None

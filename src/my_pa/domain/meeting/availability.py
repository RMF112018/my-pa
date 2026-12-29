"""What a Meeting's record held before a cutoff, and what its absence does and does not say.

`record_state` says which halves of a record exist now. A reader that works to a cutoff also
has to know why something is missing, because each reason has another owner and another next
step. Nothing here says what happened in a Meeting: an empty record is no proof that it was
not held, and a cancelled one has no outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

__all__ = [
    "Binding",
    "MeetingAvailability",
    "MeetingFacts",
    "NextStep",
    "Original",
    "Statement",
    "availability",
    "bind",
    "next_step",
    "outcome",
]


class MeetingAvailability(StrEnum):
    READY = "ready"
    NOTES_ONLY = "notes_only"
    TRANSCRIPT_ONLY = "transcript_only"
    #: Nothing before the cutoff, and something after it: for the next edition.
    AFTER_CUTOFF = "after_cutoff"
    #: Handwriting on its notebook was pulled and did not reach its notes: not read yet,
    #: read and not added, or failed.
    HANDWRITING_PENDING = "handwriting_pending"
    CANCELLED = "cancelled"
    #: It had not ended at the cutoff.
    NOT_ENDED = "not_ended"
    #: Its time has passed and nothing is stored: held or not, nobody knows.
    NOTHING_RECORDED = "nothing_recorded"


@dataclass(frozen=True, slots=True)
class MeetingFacts:
    """One Meeting's schedule as stored now, and its record as it was before the cutoff."""

    cancelled: bool
    start_at: datetime
    end_at: datetime | None
    #: When the Meeting's own row last changed. At or after the cutoff, what its schedule
    #: said before is not stored.
    updated_at: datetime
    version: int
    later_notes: int = 0
    later_transcripts: int = 0
    #: Its notebooks with handwriting that did not reach the notes.
    pending_handwriting: int = 0


@dataclass(frozen=True, slots=True)
class NextStep:
    #: Who can supply what is missing; `None` when nothing is.
    owner: str | None
    probe: str | None


_NEXT: Final = {
    MeetingAvailability.READY: NextStep(None, None),
    MeetingAvailability.NOTES_ONLY: NextStep(
        "transcript publisher", "look for this Meeting's published transcript that is not attached"
    ),
    MeetingAvailability.TRANSCRIPT_ONLY: NextStep(None, None),
    MeetingAvailability.AFTER_CUTOFF: NextStep("next edition", "read it for the next edition"),
    MeetingAvailability.HANDWRITING_PENDING: NextStep(
        "handwriting reader",
        "handwriting is stored and not in the notes: see how far its reading got",
    ),
    MeetingAvailability.CANCELLED: NextStep(None, None),
    MeetingAvailability.NOT_ENDED: NextStep(None, "read the record after the Meeting ends"),
    MeetingAvailability.NOTHING_RECORDED: NextStep(
        "meeting owner", "ask whether it was held; look for minutes that name this occurrence"
    ),
}


def availability(
    facts: MeetingFacts, *, has_notes: bool, has_transcript: bool, cutoff: datetime
) -> MeetingAvailability:
    """`has_notes` and `has_transcript` are what was stored before `cutoff`."""
    if has_notes and has_transcript:
        return MeetingAvailability.READY
    if has_notes:
        return MeetingAvailability.NOTES_ONLY
    if has_transcript:
        return MeetingAvailability.TRANSCRIPT_ONLY
    if facts.cancelled:
        return MeetingAvailability.CANCELLED
    if facts.later_notes or facts.later_transcripts:
        return MeetingAvailability.AFTER_CUTOFF
    if facts.pending_handwriting:
        return MeetingAvailability.HANDWRITING_PENDING
    if (facts.end_at or facts.start_at) >= cutoff:
        return MeetingAvailability.NOT_ENDED
    return MeetingAvailability.NOTHING_RECORDED


def next_step(state: MeetingAvailability) -> NextStep:
    return _NEXT[state]


# --- original minutes outside the record --------------------------------------------------------


class Binding(StrEnum):
    BOUND = "bound"
    #: It names another occurrence: the same subject there is another Meeting's.
    OTHER_OCCURRENCE = "other_occurrence"
    AFTER_CUTOFF = "after_cutoff"
    #: It does not name its occurrence, or when it was readable is not proven.
    UNRESOLVED = "unresolved"


class Statement(StrEnum):
    """What a passage of notes, a transcript or minutes is."""

    AGENDA = "agenda"
    DISCUSSED = "discussed"
    DECIDED = "decided"
    #: Minutes that carry the signature or written acceptance of who may decide.
    SIGNED = "signed"


@dataclass(frozen=True, slots=True)
class Original:
    """One exact file version of minutes; its text is not here."""

    evidence: str
    readable_by: datetime | None
    #: The Meeting id it states, or the exact start it states. A title or a subject alone
    #: is no occurrence.
    meeting_id: str | None = None
    held_at: datetime | None = None


def bind(original: Original, meeting_id: str, facts: MeetingFacts, *, cutoff: datetime) -> Binding:
    """Whether these minutes are of this occurrence. It attaches nothing."""
    if original.readable_by is None:
        return Binding.UNRESOLVED
    if original.readable_by >= cutoff:
        return Binding.AFTER_CUTOFF
    if original.meeting_id is not None:
        same = original.meeting_id == meeting_id
        # The id and the start it states disagree: a person has to look.
        if same and original.held_at not in (None, facts.start_at):
            return Binding.UNRESOLVED
        return Binding.BOUND if same else Binding.OTHER_OCCURRENCE
    if original.held_at is None:
        return Binding.UNRESOLVED
    return Binding.BOUND if original.held_at == facts.start_at else Binding.OTHER_OCCURRENCE


def outcome(statement: Statement, *, binding: Binding, facts: MeetingFacts) -> str | None:
    """`reported` or `corroborated` for an outcome a source states, `None` when it is none.

    An agenda and a discussion are no outcome, and neither is anything of a source that is
    not bound. A cancelled Meeting has none of its own unless its minutes are signed.
    """
    if binding is not Binding.BOUND:
        return None
    if statement is Statement.SIGNED:
        return "corroborated"
    return "reported" if statement is Statement.DECIDED and not facts.cancelled else None

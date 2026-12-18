"""Verify a pinned Meeting note revision back to its first stored version.

Internal read only. The caller supplies an authorized principal and a repository
in the same read transaction. This proves revision ancestry, not historical
visibility, currentness or permission to disclose a note.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from my_pa.domain.meeting.model import note_content_sha256

if TYPE_CHECKING:
    from my_pa.contracts.ports import MeetingRepository


@dataclass(frozen=True, slots=True)
class NoteRevision:
    """Metadata in a verified, newest-first chain. Never retain the note body."""

    note_version_id: str
    version_number: int
    content_sha256: str


def verified_note_lineage(
    meetings: MeetingRepository,
    *,
    principal_id: str,
    meeting_id: str,
    note_version_id: str,
    expected_sha256: str,
    max_versions: int,
) -> tuple[NoteRevision, ...] | None:
    """Return a complete chain or None when the pin cannot be substantiated.

    Each predecessor is read under the same principal and meeting. Never fall
    back to the current note. A missing row, inconsistent chain or insufficient
    budget is unknown, never evidence that the note was absent. Store failures
    propagate to the transaction owner.
    """
    if type(max_versions) is not int or max_versions < 1:
        raise ValueError("max_versions must be a positive integer")
    if not principal_id or not meeting_id or not note_version_id:
        return None

    chain: list[NoteRevision] = []
    seen: set[str] = set()
    cursor = note_version_id
    while len(chain) < max_versions:
        if cursor in seen:
            return None
        seen.add(cursor)
        row = meetings.read_note_version(principal_id, meeting_id, cursor)
        if row is None or row.meeting_id != meeting_id or row.note_version_id != cursor:
            return None
        number = row.version_number
        if number < 1 or number > max_versions:
            return None
        if chain:
            if number != chain[-1].version_number - 1:
                return None
        elif row.content_sha256 != expected_sha256:
            return None
        if row.content_sha256 != note_content_sha256(row.body):
            return None
        chain.append(NoteRevision(cursor, number, row.content_sha256))
        previous = row.supersedes_note_version_id
        if number == 1:
            return tuple(chain) if previous is None else None
        if not previous:
            return None
        cursor = previous
    return None

"""Verify an exact Meeting prep revision through the native read port."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from my_pa.domain.meeting.model import note_content_sha256

if TYPE_CHECKING:
    from my_pa.contracts.ports import MeetingRepository


@dataclass(frozen=True, slots=True)
class PrepVersionMetadata:
    """The verified pin and native currentness in the caller's read snapshot."""

    meeting_id: str
    prep_version_id: str
    version_number: int
    content_sha256: str
    supersedes_prep_version_id: str | None
    is_current: bool


def verify_prep_version_pin(
    meetings: MeetingRepository,
    *,
    principal_id: str,
    meeting_id: str,
    prep_version_id: str,
    version_number: int,
    expected_sha256: str,
) -> PrepVersionMetadata | None:
    """Return exact metadata or None without falling back to the current prep.

    Use the same caller-authorized read snapshot for the revision and its
    immediate predecessor. A superseded revision can still satisfy its pin.
    Missing or inconsistent evidence yields None. Store failures propagate.
    """
    if (
        type(version_number) is not int
        or version_number < 1
        or not principal_id
        or not meeting_id
        or not prep_version_id
        or not expected_sha256
    ):
        return None

    row = meetings.read_prep_version(principal_id, meeting_id, version_number)
    if (
        row is None
        or row.meeting_id != meeting_id
        or row.prep_version_id != prep_version_id
        or row.version_number != version_number
        or row.content_sha256 != expected_sha256
        or note_content_sha256(row.body) != expected_sha256
    ):
        return None

    previous_id = row.supersedes_prep_version_id
    if version_number == 1:
        if previous_id is not None:
            return None
    else:
        if not previous_id or previous_id == prep_version_id:
            return None
        previous = meetings.read_prep_version(principal_id, meeting_id, version_number - 1)
        if (
            previous is None
            or previous.meeting_id != meeting_id
            or previous.prep_version_id != previous_id
            or previous.version_number != version_number - 1
            or previous.is_current
        ):
            return None

    return PrepVersionMetadata(
        meeting_id=meeting_id,
        prep_version_id=prep_version_id,
        version_number=version_number,
        content_sha256=expected_sha256,
        supersedes_prep_version_id=previous_id,
        is_current=row.is_current,
    )

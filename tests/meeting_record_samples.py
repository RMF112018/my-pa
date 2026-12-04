"""Synthetic sample payloads for the PREPLOOP WP1 Meeting record capabilities.

The transport suites keep one valid payload (and one built command) per
handler-backed capability. Every id and digest here is synthetic; each payload
passes its command's own validation, so a transport reaches authorization and
the handler. The synthetic worlds compose no transcript folder, so
`meetings.transcript.attach` answers `unavailable` there
(`MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD`); `meetings.record.read` answers
the named Meeting in `not_found` or with its record.
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import AttachMeetingTranscript, ReadMeetingRecords
from my_pa.domain.identity.operation import Capability

__all__ = [
    "MEETING_RECORD_CAPABILITIES",
    "MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD",
    "meeting_record_commands",
    "meeting_record_payloads",
]

#: The attach and the read, both always composed (chatllm-data-v25: no switch).
MEETING_RECORD_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {Capability.MEETINGS_TRANSCRIPT_ATTACH, Capability.MEETINGS_RECORD_READ}
)

#: The attach answers `unavailable` while no transcript folder is configured.
MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {Capability.MEETINGS_TRANSCRIPT_ATTACH}
)

_DIGEST: Final = "0" * 64


def _meeting(tag: str) -> str:
    return f"mtg_{tag}record0001"


def meeting_record_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload per capability; `tag` (alphanumeric) marks the suite."""
    return {
        Capability.MEETINGS_TRANSCRIPT_ATTACH: {
            "meeting_id": _meeting(tag),
            "workspace_path": "20261203-Synthetic/transcript.md",
            "sha256": _DIGEST,
            "size_bytes": 10,
            "format": "timestamped_md_v1",
            "recording": {"source": "plaud"},
        },
        Capability.MEETINGS_RECORD_READ: {
            "meeting_ids": [_meeting(tag)],
            "transcript_limit": 1000,
        },
    }


def meeting_record_commands(tag: str) -> dict[Capability, Any]:
    """The same samples as built commands."""
    return {
        Capability.MEETINGS_TRANSCRIPT_ATTACH: AttachMeetingTranscript(
            meeting_id=_meeting(tag),
            workspace_path="20261203-Synthetic/transcript.md",
            sha256=_DIGEST,
            size_bytes=10,
            format="timestamped_md_v1",
            recording={"source": "plaud"},
        ),
        Capability.MEETINGS_RECORD_READ: ReadMeetingRecords(
            meeting_ids=(_meeting(tag),), transcript_limit=1000
        ),
    }

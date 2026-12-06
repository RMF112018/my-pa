"""Synthetic sample payloads for the WP-SUS-2 standup signal capabilities.

The transport suites keep one valid payload (and one built command) per
handler-backed capability. The synthetic worlds compose no standup signal store,
so every `standup_signals.*` name answers `unavailable` there
(`STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD`).
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import (
    ListStandupSignals,
    PackStandupSignals,
    ReviewStandupSignals,
)
from my_pa.domain.identity.operation import Capability

__all__ = [
    "STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD",
    "standup_signals_commands",
    "standup_signals_payloads",
]

#: No standup signal store is composed in a synthetic world.
STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {
        Capability.STANDUP_SIGNALS_PACK,
        Capability.STANDUP_SIGNALS_LIST,
        Capability.STANDUP_SIGNALS_REVIEW,
    }
)

_SIGNAL: Final = "stsg_00000000synthetic01"


def standup_signals_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload each; `tag` marks the suite (unused: no record is named)."""
    del tag
    return {
        Capability.STANDUP_SIGNALS_PACK: {"meeting_id": "latest", "limit": 20},
        Capability.STANDUP_SIGNALS_LIST: {"meeting_id": "latest", "state": "new"},
        Capability.STANDUP_SIGNALS_REVIEW: {
            "reviews": [{"signal_id": _SIGNAL, "decision": "dismiss", "expected_version": 1}]
        },
    }


def standup_signals_commands(tag: str) -> dict[Capability, Any]:
    """The same samples as built commands."""
    del tag
    return {
        Capability.STANDUP_SIGNALS_PACK: PackStandupSignals(meeting_id="latest", limit=20),
        Capability.STANDUP_SIGNALS_LIST: ListStandupSignals(meeting_id="latest", state="new"),
        Capability.STANDUP_SIGNALS_REVIEW: ReviewStandupSignals(
            reviews=({"signal_id": _SIGNAL, "decision": "dismiss", "expected_version": 1},)
        ),
    }

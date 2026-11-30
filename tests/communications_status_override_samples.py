"""Synthetic sample payloads for the 2 mail status override writes (WP-MS3).

The transport-parity, negative-evidence and policy suites keep one valid
payload per handler-backed capability. Every id here is synthetic; each payload
passes its command's own validation (D0 section 6), so a transport reaches
authorization and the communications switch's composition check (off in those
worlds: the names are withheld with the 3 `communications.*` reads, ruling Q9).
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import (
    ClearCommunicationStatusOverride,
    SetCommunicationStatusOverride,
)
from my_pa.domain.identity.operation import Capability

__all__ = [
    "STATUS_OVERRIDE_CAPABILITIES",
    "status_override_commands",
    "status_override_payloads",
]

#: The 2 writes, withheld unless `MY_PA_COMMUNICATIONS_ENABLED` is on.
STATUS_OVERRIDE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
    }
)


def status_override_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload per write; `tag` (alphanumeric) marks the suite."""
    return {
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE: {
            "message_id": f"cmsg_{tag}message0001",
            "status": "no_action_needed",
            "reason": "Handled by phone.",
            "idempotency_key": f"idk_{tag}set0001",
        },
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE: {
            "conversation_id": f"conv-{tag}-0001",
            "reason": "Back on my list.",
            "idempotency_key": f"idk_{tag}clear0001",
        },
    }


def status_override_commands(tag: str) -> dict[Capability, Any]:
    """The same samples as built commands."""
    return {
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE: SetCommunicationStatusOverride(
            message_id=f"cmsg_{tag}message0001",
            status="no_action_needed",
            reason="Handled by phone.",
            idempotency_key=f"idk_{tag}set0001",
        ),
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE: ClearCommunicationStatusOverride(
            conversation_id=f"conv-{tag}-0001",
            reason="Back on my list.",
            idempotency_key=f"idk_{tag}clear0001",
        ),
    }

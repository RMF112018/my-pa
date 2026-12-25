"""Synthetic sample payloads for the 6 `files.publication.*` capabilities (BWFP WP6, WP7).

Used as `tests.files_workspace_samples` is: each payload passes its command's own
validation, so a transport reaches authorization and the composition check.
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import (
    BeginFilePublication,
    CancelFilePublication,
    FinalizeFilePublication,
    GetFilePublicationStatus,
    MonitorFilePublications,
    StageFilePublication,
)
from my_pa.domain.identity.operation import Capability

__all__ = [
    "FILE_PUBLICATION_CAPABILITIES",
    "FILE_PUBLICATION_COMMAND_TYPES",
    "publication_commands",
    "publication_payloads",
]

FILE_PUBLICATION_COMMAND_TYPES: Final[dict[Capability, type[Any]]] = {
    Capability.FILES_PUBLICATION_BEGIN: BeginFilePublication,
    Capability.FILES_PUBLICATION_STAGE: StageFilePublication,
    Capability.FILES_PUBLICATION_FINALIZE: FinalizeFilePublication,
    Capability.FILES_PUBLICATION_STATUS: GetFilePublicationStatus,
    Capability.FILES_PUBLICATION_CANCEL: CancelFilePublication,
    Capability.FILES_PUBLICATION_MONITOR: MonitorFilePublications,
}
FILE_PUBLICATION_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    FILE_PUBLICATION_COMMAND_TYPES
)

_SHA256: Final = "c" * 64


def publication_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload per capability; `tag` (alphanumeric) marks the suite."""
    named = {"publication_id": f"fwpub_{tag}file0001"}
    return {
        Capability.FILES_PUBLICATION_BEGIN: {
            "workspace_id": "mcp",
            "destination_root": "Synthetic",
            "schema_version": 1,
            "request_key": "fpk1_1798200000_" + "d" * 32,
            "entries": [
                {
                    "item_id": "one",
                    "relative_path": "one.txt",
                    "byte_length": 3,
                    "sha256": _SHA256,
                    "intent": "create",
                }
            ],
        },
        Capability.FILES_PUBLICATION_STAGE: {
            **named,
            "manifest_sha256": _SHA256,
            "items": [
                {
                    "item_id": "one",
                    "issuance_id": "synthetic-issuance-0001",
                    "expected_generation": 0,
                    "text": "one",
                }
            ],
        },
        Capability.FILES_PUBLICATION_FINALIZE: {**named, "manifest_sha256": _SHA256},
        Capability.FILES_PUBLICATION_STATUS: dict(named),
        Capability.FILES_PUBLICATION_CANCEL: dict(named),
        Capability.FILES_PUBLICATION_MONITOR: dict(named),
    }


def publication_commands(tag: str) -> dict[Capability, Any]:
    """The same samples as commands."""
    return {
        capability: FILE_PUBLICATION_COMMAND_TYPES[capability](
            **{
                name: tuple(value) if isinstance(value, list) else value
                for name, value in payload.items()
            }
        )
        for capability, payload in publication_payloads(tag).items()
    }

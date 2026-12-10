"""Synthetic sample payloads for the WP-RMNT-1 notebook transcription capabilities.

The transport suites keep one valid payload (and one built command) per
handler-backed capability. The synthetic worlds compose no notebook read store,
so every `notebooks.transcription.*` name answers `unavailable` there
(`NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD`).
"""

from __future__ import annotations

from typing import Any, Final

from my_pa.application.commands import (
    ListPendingNotebookTranscriptions,
    ReadNotebookTranscriptionPages,
    SubmitNotebookTranscription,
)
from my_pa.domain.identity.operation import Capability
from tests.notebook_reads_fixtures import transcription

__all__ = [
    "NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD",
    "notebook_reads_commands",
    "notebook_reads_payloads",
]

#: No notebook read store is composed in a synthetic world.
NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES,
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT,
    }
)

_READ: Final = "nbrd_00000000synthetic01"
_DIGEST: Final = "a" * 64


def notebook_reads_payloads(tag: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload each; `tag` marks the suite (unused: no record is named)."""
    del tag
    return {
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING: {"limit": 20},
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES: {"read_id": _READ, "version": 1, "pages": [2]},
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: {
            "read_id": _READ,
            "version": 1,
            "ink_set_sha256": _DIGEST,
            "transcription": transcription(),
        },
    }


def notebook_reads_commands(tag: str) -> dict[Capability, Any]:
    """The same samples as built commands."""
    del tag
    return {
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING: ListPendingNotebookTranscriptions(limit=20),
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES: ReadNotebookTranscriptionPages(
            read_id=_READ, version=1, pages=(2,)
        ),
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: SubmitNotebookTranscription(
            read_id=_READ, version=1, ink_set_sha256=_DIGEST, transcription=transcription()
        ),
    }

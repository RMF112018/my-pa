"""MPI-DDEP 08: what is to be read for one Meeting: a list with an end, made by My PA itself.

Owner, 2026-12-31: My PA prepares the reading list of each Meeting, and the researchers read all of
it. They may suggest more. My PA opens a suggestion itself before it puts it on the next list.

Plain values. Which sources stand on a list is decided in `application.reading_list`, and
`infrastructure.persistence.reading_sources` makes them from the rows.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

__all__ = [
    "ReadingLimits",
    "SourceRef",
    "SourceText",
    "Subject",
    "file_names",
]

_EXTENSIONS: Final = (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".dwg", ".msg", ".txt")
_WORDS: Final = 12


@dataclass(frozen=True, slots=True, order=True)
class SourceRef:
    lane: str
    source_id: str


@dataclass(frozen=True, slots=True)
class SourceText:
    """One source as it was opened. Its bytes are made of `parts` and of nothing else."""

    ref: SourceRef
    version: str
    #: As a person would cite it, from My PA's own rows. No id.
    title: str
    available_at: datetime
    effective_at: datetime | None
    #: Text by the place it stands at ("" for a source without places of its own).
    parts: tuple[tuple[str, str], ...] = field(repr=False)
    #: `False`: My PA itself has only a part of its text. It stands on no list.
    whole: bool = True

    @property
    def size(self) -> int:
        return sum(len(text) for _, text in self.parts)


@dataclass(frozen=True, slots=True)
class Subject:
    """The Meeting that is prepared, as its own row says."""

    meeting_id: str
    version: int
    project_id: str | None
    series_id: str | None
    description: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ReadingLimits:
    """What does not fit is counted and said, never cut in silence."""

    conversations: int = 12
    messages_each: int = 4
    documents: int = 8
    suggestions: int = 8
    #: Bytes of one lane's file. A source is taken whole or not at all.
    lane_bytes: int = 300_000
    agenda: int = 6

    def __post_init__(self) -> None:
        if min(self.conversations, self.messages_each, self.documents, self.lane_bytes) < 1:
            raise ValueError("a reading list has room for something")
        if min(self.suggestions, self.agenda) < 0:
            raise ValueError("no limit is negative")


def file_names(texts: Mapping[SourceRef, str]) -> frozenset[str]:
    """Every name of a file that a text may mean, in lower case. "see Gate log.pdf" can mean
    "gate log.pdf" or "log.pdf"; which of them exists is for the project's register to say."""
    found = set()
    for text in texts.values():
        for line in text.casefold().splitlines():
            words = line.split()
            for end, word in enumerate(words):
                last = word.rstrip(".,;:!?)]>\"'")
                if not last.endswith(_EXTENSIONS):
                    continue
                for start in range(max(0, end - _WORDS), end + 1):
                    found.add(" ".join([*words[start:end], last]).lstrip("([<\"'"))
    return frozenset(found)

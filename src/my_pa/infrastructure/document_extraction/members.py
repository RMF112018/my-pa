"""The members of a container document (WP-PDI-25): what `.msg` and `.zip` give the walk.

A container (`archive.ZipContainer`, `msg.MessageContainer`) numbers its members
from 1 in an order its bytes alone fix, and hands each over as a `Member`: the
place its units are located under, the name that chooses its reader, how to
write its bytes to a private work file -- or why it cannot be read at all
(`gap`, settled) or not now (`hold`, retried). `walk.Walk` does the reading.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, Final, Protocol

from my_pa.domain.project_documents.extraction import MAX_NESTING_DEPTH, UnitCollector

__all__ = ["Container", "Member", "UnreadableMemberError", "member_name", "nested_too_deep"]

#: The most characters of a member name kept in a locator.
_NAME_CHARS: Final = 120
#: `#` separates the levels of a nested locator: never part of a name.
_UNSAFE: Final = re.compile(r"[\x00-\x1f\x7f#]")


class UnreadableMemberError(Exception):
    """A member's own bytes cannot be read (a bad CRC, a truncated stream): settled."""


@dataclass(frozen=True, slots=True)
class Member:
    """One member of a container (module docstring)."""

    place: str
    name: str = ""
    size: int = 0
    gap: str | None = None
    hold: str | None = None
    write: Callable[[BinaryIO], None] | None = None
    #: A member that is itself a container in place (an attached message).
    container: Container | None = None


class Container(Protocol):
    """An open container; `close` releases it."""

    @property
    def count(self) -> int:
        """How many members it has (numbered from 1)."""
        ...

    @property
    def has_own(self) -> bool:
        """Whether it has content of its own (member 0: a message's headers and body)."""
        ...

    def own(self, collector: UnitCollector, gaps: list[str]) -> None: ...

    def member(self, number: int) -> Member: ...

    def close(self) -> None: ...


def member_name(name: str, limit: int = _NAME_CHARS) -> str:
    """`name` safe for a locator: no control characters or `#`, its last `limit` characters."""
    cleaned = _UNSAFE.sub("_", name).strip() or "unnamed"
    return cleaned[-limit:]


def nested_too_deep(depth: int) -> bool:
    """Whether a member at `depth` (the top-level document is 0) is past the bound."""
    return depth > MAX_NESTING_DEPTH

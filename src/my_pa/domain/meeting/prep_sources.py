"""MPI-DDEP SI-04: what a reader of My PA hands inward: prep versions, sources, a register.

Plain values. The rules over them are in `application` (`prep_dispatch`, `joint_research`,
`open_items`), and `infrastructure.persistence.prep_sources` makes them from the rows.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from my_pa.domain.common.citation import OPEN_ITEMS_CITATION

__all__ = [
    "AUTHORITIES",
    "OPEN_ITEMS_SCHEMA",
    "REGISTER_NAME",
    "NativePrepVersion",
    "OpenItemsError",
    "Passages",
    "RegisterReading",
    "SourceReceipt",
    "SubmitRefusedError",
    "no_register_id",
    "register_id",
]

OPEN_ITEMS_SCHEMA: Final = "open-items-v1"
#: What a lane may say of a source: it rules, a newer one took its place, it was taken back.
AUTHORITIES: Final = frozenset({"controlling", "superseded", "withdrawn"})


#: What every row of the open items is cited as.
REGISTER_NAME: Final = OPEN_ITEMS_CITATION
_TURN_TO: Final = re.compile(r"(page|slide|rows?)[: ](\d+(?:-\d+)?)\b")


@dataclass(frozen=True, slots=True)
class SourceReceipt:
    """One version of one source, as the reader found it. No worker makes one."""

    lane: str
    scope_id: str
    source_id: str
    version: str
    #: Of the bytes that were opened, not of what an index says.
    content_sha256: str
    size: int
    #: Of the words alone, for `same_but_for_form`.
    words_sha256: str
    origin_id: str
    origin_relation: str
    authority: str | None
    available_at: datetime
    effective_at: datetime | None
    observed_at: datetime
    #: Each place that was found in it, with the digest of what stands there.
    places: tuple[tuple[str, str], ...]
    #: What the source calls itself. `None`: the reader does not know; then nobody can quote it.
    title: str | None = None

    def __post_init__(self) -> None:
        if self.authority is not None and self.authority not in AUTHORITIES:
            raise ValueError("an authority is one of the known words")
        if not self.places:
            raise ValueError("a source has a place that can be cited")
        if self.observed_at < self.available_at:
            raise ValueError("nothing is seen before it is there")

    @property
    def key(self) -> str:
        return f"{self.source_id}@{self.version}"

    def cited(self, place: str) -> str:
        """The source as a reader of the notebook knows it (the owner, 2026-12-31): no id, no
        version, and of its place only what a person can turn to. "" if it has no name."""
        if self.lane == "PROJECT_CONTROLS":
            return REGISTER_NAME
        if not self.title:
            return ""
        at = _TURN_TO.match(place)
        return f"{self.title}, {at.group(1)} {at.group(2)}" if at else self.title


class OpenItemsError(ValueError):
    """The structured record is not one that was admitted. `reason` is a closed code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class Passages:
    """What the reader itself found: the text at each place, and each source's own title."""

    #: By ("id@version", place). Each has the digest that the reader's receipt has.
    texts: Mapping[tuple[str, str], str]
    #: By "id@version".
    titles: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class RegisterReading:
    """The open items of one project, as its register had them when it was read."""

    record: bytes
    source_id: str
    version: str
    passages: Passages
    #: For the reader's evidence: the register and each item in it, as sources.
    receipts: tuple[SourceReceipt, ...]


def register_id(project_id: str) -> str:
    """The register of a project, as a source."""
    return f"open-items:{project_id}"


def no_register_id(meeting_id: str) -> str:
    """The record that a Meeting is of no project, and that no register applies to it."""
    return f"open-items:none:{meeting_id}"


class SubmitRefusedError(Exception):
    """The native write was refused and certainly not stored. `reason` is a closed code."""

    def __init__(self, reason: str = "refused") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class NativePrepVersion:
    version: int
    #: Digest of the submitted content (`prep.run.read`), not of the rendered body.
    digest: str
    written_at: datetime
    #: Digest of the text as stored, which a notebook is built from. `None`: not read.
    body_sha256: str | None = None
    #: Its own id and that of the run that wrote it. `None`: not read, or written by no run.
    prep_version_id: str | None = None
    prep_run_id: str | None = None

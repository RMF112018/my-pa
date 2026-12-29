"""What a refresh of a prep found, said once and in closed words.

MPI-DDEP 07 COR-02. The comparison of the sources makes one `RefreshResult`. The envelope, the
job, the stored prep and the notebook all say what it says; none of them works it out again.

* `VERIFIED_NO_CHANGE`: every source was read again and the brief stands. A source may have
  another form of the same words, or a new record may have been set aside with a reason; both
  are listed, and neither makes it a change.
* `MATERIAL_CHANGE`: what a source says now is another, and `delta` tells what. It has at least
  one item, each with an id that does not depend on wording, order or the worker's numbering.

A result that contradicts itself cannot be made.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = ["Delta", "DeltaItem", "DeltaKind", "RefreshKind", "RefreshResult"]


class RefreshKind(StrEnum):
    """The two ends of a finished refresh, in the words of the hand-over contract."""

    MATERIAL_CHANGE = "material_delta"
    VERIFIED_NO_CHANGE = "verified_no_change"


class DeltaKind(StrEnum):
    #: A controlling source has a new version, or another standing.
    GOVERNING = "governing"
    NEW = "new"
    CHANGED = "changed"
    #: The earlier prep said it, and no source says it any more.
    REMOVED = "removed"
    #: What the change leaves open.
    OPEN = "open"


@dataclass(frozen=True, slots=True)
class DeltaItem:
    item_id: str
    kind: DeltaKind
    topic: str
    says: str
    #: What it means for the Meeting, and what to ask. Empty when nobody said.
    means: str
    ask: str
    #: What the earlier notebook rests on instead.
    before: str
    citations: tuple[str, ...]
    #: The ways forward that the synthesis gives for this change. Never a decision.
    options: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Delta:
    items: tuple[DeltaItem, ...]
    #: Findings and sources that the change does not touch. They are counted, not repeated.
    findings_unchanged: int
    sources_unchanged: int

    def __post_init__(self) -> None:
        if not self.items:
            raise ValueError("a change says what has changed")
        if len({item.item_id for item in self.items}) != len(self.items):
            raise ValueError("each item of a change has its own id")


_SAME: Final = "same"
_FORM: Final = "form"


@dataclass(frozen=True, slots=True)
class RefreshResult:
    kind: RefreshKind
    occurrence_id: str
    #: Digest of the stored text of the prep that was compared.
    prior_body_sha256: str
    #: What became of each source, by "lane id/source id".
    changes: Mapping[str, str]
    #: New records that do not matter, each with its reason.
    set_aside: Mapping[str, str]
    delta: Delta | None = None

    def __post_init__(self) -> None:
        if (self.kind is RefreshKind.MATERIAL_CHANGE) is not (self.delta is not None):
            raise ValueError("a change has a delta, and only a change has one")
        if not self.unsettled and self.kind is RefreshKind.MATERIAL_CHANGE:
            raise ValueError("a change is shown by a source")
        if self.unsettled and self.kind is RefreshKind.VERIFIED_NO_CHANGE:
            raise ValueError("no change while a source says something else")

    @property
    def unsettled(self) -> frozenset[str]:
        """The sources that differ in more than form and were not set aside."""
        return frozenset(
            key
            for key, change in self.changes.items()
            if change not in (_SAME, _FORM)
            and not (change == "new" and self.set_aside.get(key, "").strip())
        )

    @property
    def differing(self) -> frozenset[str]:
        """Every source that is not exactly as it was."""
        return frozenset(key for key, change in self.changes.items() if change != _SAME)

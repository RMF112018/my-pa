"""What a reader of the capture and knowledge planes covered, plane by plane.

Pure. Each plane answers for itself: standalone captures by a finished `capture.list` walk,
the enrolled corpus by its own coverage state, the derived graph by its own clock, and the
marks on the daily notebook by theirs. One never stands in for another, so a corpus that is
not enrolled is not an empty one, and a graph of October says nothing about December.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from my_pa.domain.common.coverage import CoverageState

__all__ = ["CaptureRoot", "Coverage", "Plane", "captures_read", "corpus", "graph"]


class Plane(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    #: Nothing is there, and that is proven.
    EMPTY = "empty"
    NOT_ENROLLED = "not_enrolled"
    #: It is derived, and not from everything known now.
    STALE = "stale"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class CaptureRoot:
    capture_id: str
    versions: int


@dataclass(frozen=True, slots=True)
class Coverage:
    state: Plane
    roots: int
    versions: int
    read: int
    #: `(capture_id, version_number)` seen in the list and not read to the end.
    unread: tuple[tuple[str, int], ...]
    #: Reads the policy refused: they exist, and are counted, never described.
    denied: tuple[tuple[str, int], ...]


def captures_read(
    listed: Iterable[CaptureRoot],
    read: Collection[tuple[str, int]],
    *,
    walk_finished: bool,
    denied: Collection[tuple[str, int]] = (),
    cut: Collection[tuple[str, int]] = (),
) -> Coverage:
    """`cut` were read, but not to their end. A read of what was never listed is refused."""
    # A root revised during the walk is one root, with its highest count.
    roots: dict[str, int] = {}
    for one in listed:
        roots[one.capture_id] = max(one.versions, roots.get(one.capture_id, 0))
    known = {(name, n) for name, many in roots.items() for n in range(1, many + 1)}
    if stray := (set(read) | set(denied) | set(cut)) - known:
        raise ValueError(f"{len(stray)} versions were read and not listed")
    whole = set(read) - set(cut) - set(denied)
    unread = tuple(sorted(known - whole - set(denied)))
    if not walk_finished or unread or denied:
        state = Plane.PARTIAL
    else:
        state = Plane.COMPLETE if known else Plane.EMPTY
    return Coverage(state, len(roots), len(known), len(whole), unread, tuple(sorted(denied)))


def corpus(state: CoverageState, eligible: int) -> Plane:
    """The enrolled corpus by its disclosure: a zero of nothing enrolled proves nothing."""
    if state is CoverageState.NOT_ENROLLED:
        return Plane.NOT_ENROLLED
    if state is CoverageState.STALE:
        return Plane.STALE
    if state is CoverageState.PARTIALLY_PROCESSED:
        return Plane.PARTIAL
    if state is CoverageState.PROCESSED:
        return Plane.COMPLETE if eligible else Plane.EMPTY
    return Plane.UNKNOWN


def graph(derived_through: datetime | None, newest_source: datetime | None) -> Plane:
    """A derived graph against the newest thing it should be derived from."""
    if derived_through is None or newest_source is None:
        return Plane.UNKNOWN
    return Plane.COMPLETE if derived_through >= newest_source else Plane.STALE

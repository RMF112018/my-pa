"""Reads a container document's open items, member by member (WP-PDI-25).

One child is given the items of a container still to read (`containers.WalkItem`)
and reads them in turn until the pass's share or its time is used. Each member
goes through its own reader, chosen by its name as a top-level file's is, in
the same child, under the pass's own limits and allowance: a member's pages and
units are windowed and paced exactly as a document's of its own are.

* **Settled content is never read again.** A walk starts at the item's
  position: the members before it are not inflated, opened or converted. A
  member read in part resumes at its next page or unit.
* **A temporary failure holds that place alone** (`hold`): one page (with what
  was read of it), or the member. The rest of the container is read on.
* **It stops before the deadline** and says where (`pending`): between members,
  between a member's page windows, or inside a page, whose regions are kept. A
  converter or a parser that ran out of time or memory behind other members is
  not held either: the walk stops at it and the next child reads it first.
* **Every settled step is journalled** (`Journal`, `STEPS_NAME`) before the next
  begins, with the place now being read. When the child is killed, the parent
  keeps every step and holds only the place it died in (`isolated`).

Bounds per child: `max_passages` units, `max_document_chars` characters,
`max_archive_entries` members and `max_archive_bytes` inflated bytes, whichever
comes first; every member counts, one that yields no unit too. The first member
of a child is always read, so every child makes way. Nesting is bounded by
`MAX_NESTING_DEPTH`.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Protocol

from my_pa.domain.project_documents.containers import (
    PDF_OPEN_FAILED,
    WalkItem,
    WalkPart,
    WalkSpan,
)
from my_pa.domain.project_documents.extraction import (
    CONTAINER_EXTRACTORS,
    HOLD_REASONS,
    NESTING_DEPTH_EXCEEDED,
    OCR_ENGINE_UNAVAILABLE,
    PAGED_EXTRACTORS,
    PENDING,
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PageProgress,
    PassAllowance,
    ScratchUnavailableError,
    Unit,
    UnitCollector,
    partial_reason,
    select_extractor,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.archive import open_zip
from my_pa.infrastructure.document_extraction.members import (
    Container,
    Member,
    UnreadableMemberError,
    nested_too_deep,
)
from my_pa.infrastructure.document_extraction.msg import open_msg
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

__all__ = [
    "MEMBER_PAGES",
    "STEPS_NAME",
    "Journal",
    "ReadMember",
    "Steps",
    "Walk",
    "flat",
    "read_container",
    "read_steps",
    "stopped",
]

#: The journal of settled steps, in the child's private directory.
STEPS_NAME: Final = "steps.jsonl"
#: Pages of a paged member read (and settled) at a time.
MEMBER_PAGES: Final = 25
#: Characters of a member's name suffix kept on its scratch work file.
_SUFFIX_CHARS: Final = 16
#: Scratch kept free beyond a member's own work file.
_HEADROOM: Final = 64 * 1024 * 1024
#: Failures that may be the earlier members' doing: retried first in a new child
#: before they are held.
_CROWDED: Final = frozenset({"extraction_timeout", "resource_limit"})
_NO_ROOM: Final = frozenset({errno.EFBIG, errno.ENOSPC, errno.EDQUOT, errno.ENOMEM})


class ReadMember(Protocol):
    """One member read by its own reader (`extractors.NativeExtractors.extract`)."""

    def __call__(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        window: tuple[int, int],
        progress: PageProgress | None,
    ) -> ExtractionResult: ...


class Journal:
    """The settled steps of a child, appended to `path` one JSON line each."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def write(self, record: dict[str, object]) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(self._path, flags, 0o600), "ab") as handle:
            handle.write(json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n")


class _Pause(Exception):  # noqa: N818 - control flow, not an error
    """The child's share or time is used: the walk goes on from `at` in a later one."""

    def __init__(self, at: tuple[int, ...], progress: PageProgress | None = None) -> None:
        super().__init__("paused")
        self.at = at
        self.progress = progress


def read_container(path: Path, kind: str, limits: ExtractionLimits) -> Container | ExtractionResult:
    return open_zip(path, limits) if kind == "zip" else open_msg(path, limits)


class Walk:
    """One child's walk over a container's open items (module docstring)."""

    def __init__(
        self,
        read: ReadMember,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        scratch: ProtectedScratch,
        *,
        deadline: float | None = None,
        elevated: bool = False,
        journal: Journal | None = None,
    ) -> None:
        self._read = read
        self._limits = limits
        self._allowance = allowance
        self._scratch = scratch
        self._deadline = deadline
        self._elevated = elevated
        self._journal = journal
        self._units = self._chars = self._entries = self._bytes = 0
        #: A member was already read in this child (its share may end, module docstring).
        self._warm = False
        self._item = WalkItem()
        self._at: tuple[int, ...] = ()
        self._spans: list[WalkSpan] = []
        self._holds: list[WalkItem] = []
        self.pages = self.ocr_pages = 0
        self.events: list[tuple[str, int]] = []

    # --- the walk -------------------------------------------------------------------

    def run(self, root: Container, items: Sequence[WalkItem]) -> tuple[WalkPart, ...]:
        """What became of each item, in order, until the child's share or time is used."""
        parts: list[WalkPart] = []
        for index, item in enumerate(items):
            if self._spent():
                break
            self._item, self._at = item, item.at
            self._spans, self._holds = [], []
            self._write({"begin": index})
            try:
                self._members(root, (), "", item.at, item.scope)
            except _Pause as pause:
                rest = replace(item, at=pause.at, cause=PENDING, progress=pause.progress, crashes=0)
                self._holds.append(rest)
                self._write({"item": rest.to_json()})
            self._write({"end": index})
            parts.append(WalkPart(index, tuple(self._spans), tuple(self._holds)))
        return tuple(parts)

    def _members(
        self,
        container: Container,
        path: tuple[int, ...],
        where: str,
        at: tuple[int, ...],
        scope: tuple[int, ...],
    ) -> None:
        """The members of `container` from `at` on, only `scope`'s when it names one."""
        first = at[0] if at else 0 if container.has_own else 1
        last = scope[0] if scope else container.count
        for number in range(first, last + 1):
            rest = at[1:] if at and number == at[0] else ()
            here = (*path, number)
            self._gate((*here, *rest))
            self._begin(here, (*here, *rest), where)
            place = where
            try:
                if number == 0:
                    self._own(container, here, where, rest[0] if rest else 1)
                    self._warm = True
                    continue
                member = container.member(number)
                place = f"{where}#{member.place}" if where else member.place
                self._begin(here, (*here, *rest), place)
                self._member(member, here, place, rest, scope[1:])
            except (_Pause, BudgetWaitError, ScratchUnavailableError):
                raise
            except UnreadableMemberError:
                self._settle(self._at, (), (f"{place}: malformed",))
            except (MemoryError, RecursionError):
                self._fail(here, place, "resource_limit")
            except OSError as error:
                full = error.errno in _NO_ROOM
                self._fail(here, place, "resource_limit" if full else "extractor_error")
            except Exception:
                self._fail(here, place, "extractor_error")
            self._warm = True

    def _own(self, container: Container, here: tuple[int, ...], where: str, start: int) -> None:
        """A message's headers and body, in unit windows as a document of units is."""
        limits = self._share()
        collector = UnitCollector.of(limits, (start, start + limits.max_passages - 1))
        gaps: list[str] = []
        container.own(collector, gaps)
        self._settle((*here, start), self._named(where, collector.units), self._gaps(where, gaps))
        if collector.more:
            raise _Pause((*here, start + len(collector.units)))

    def _member(
        self,
        member: Member,
        here: tuple[int, ...],
        place: str,
        rest: tuple[int, ...],
        scope: tuple[int, ...],
    ) -> None:
        self._entries += 1
        if member.gap is not None:
            self._settle(here, (), (f"{place}: {member.gap}",))
            return
        if nested_too_deep(len(here)):
            self._settle(here, (), (f"{place}: {NESTING_DEPTH_EXCEEDED}",))
            return
        if member.hold is not None:
            self._hold(here, here, place, member.hold)
            return
        if member.container is not None:
            self._members(member.container, here, place, rest, scope)
            return
        extractor, unsupported = select_extractor(member.name, extended=True)
        if unsupported is not None or member.write is None:
            self._settle(here, (), (f"{place}: {unsupported or 'unreadable'}",))
            return
        room = self._scratch.free_bytes()
        if room is not None and member.size + _HEADROOM > room:
            self._hold(here, (*here, *rest), place, "resource_limit")
            return
        self._bytes += member.size
        kind = extractor.extractor_id
        with self._scratch.workfile(_suffix(member.name)) as path:
            with path.open("wb") as handle:
                member.write(handle)
            if kind not in CONTAINER_EXTRACTORS:
                self._leaf(path, kind, here, place, rest[0] if rest else 1)
                return
            inner = read_container(path, kind, self._limits)
            if isinstance(inner, ExtractionResult):
                self._unread(inner, here, (*here, *rest), place)
                return
            with contextlib.closing(inner):
                self._members(inner, here, place, rest, scope)

    def _leaf(self, path: Path, kind: str, here: tuple[int, ...], place: str, start: int) -> None:
        """One member that is a document, window by window from `start`."""
        paged = kind in PAGED_EXTRACTORS
        through = self._item.through if paged and self._item.scope == here else None
        progress = self._item.progress if paged and self._item.at == (*here, start) else None
        position = start
        while True:
            if position > start:
                self._gate((*here, position))
            limits = self._share()
            size = MEMBER_PAGES if paged else limits.max_passages
            end = position + size - 1
            window = (position, end if through is None else min(end, through))
            self._begin(here, (*here, position), place, window if paged else None)
            result = self._read(path, kind, limits, window, progress)
            self._count(result)
            if result.done_through is None or result.status not in _READ:
                self._unread(result, here, (*here, position), place, kind)
                return
            done = result.done_through
            self._settle(
                (*here, position), self._named(place, result.units), self._gaps(place, result.gaps)
            )
            self._warm = self._warm or done >= position
            if paged:
                # A pdfium document is closed only once its pages are journalled: a
                # crash there resumes after them.
                self._begin(here, (*here, done + 1), place)
                heartbeat.teardown()
            if not paged:
                if result.retry:
                    raise _Pause((*here, done + 1))
                return
            last = result.total_units or 0
            last = last if through is None else min(last, through)
            position, progress = done + 1, None
            left: PageProgress | None = result.progress  # typed: `.page` is its field
            if result.reason in HOLD_REASONS and left is not None:
                self._hold(
                    here, (*here, left.page), place, str(result.reason), left, through=left.page
                )
                position = left.page + 1
            elif result.reason == OCR_ENGINE_UNAVAILABLE:
                self._hold(here, (*here, position), place, OCR_ENGINE_UNAVAILABLE, through=through)
                return
            elif position <= min(window[1], last):
                # Its time, its OCR allowance or its share is used.
                raise _Pause((*here, position), left)
            if position > last:
                return

    # --- what became of a place -------------------------------------------------------

    def _settle(self, at: tuple[int, ...], units: Sequence[Unit], gaps: Sequence[str]) -> None:
        if not units and not gaps:
            return
        span = WalkSpan(at, tuple(units), tuple(dict.fromkeys(gaps)))
        self._spans.append(span)
        self._units += len(units)
        self._chars += sum(len(unit.text) for unit in units)
        self._write(
            {
                "span": list(at),
                "units": [[u.locator, u.text, u.method, u.confidence] for u in span.units],
                "gaps": list(span.gaps),
            }
        )

    def _hold(
        self,
        scope: tuple[int, ...],
        at: tuple[int, ...],
        place: str,
        cause: str,
        progress: PageProgress | None = None,
        *,
        through: int | None = None,
    ) -> None:
        item = WalkItem(
            scope=scope, at=at, through=through, place=place, cause=cause, progress=progress
        )
        self._holds.append(item)
        self._write({"item": item.to_json()})

    def _fail(self, here: tuple[int, ...], place: str, cause: str) -> None:
        """A member whose attempt failed: held where it was, or first in the next child."""
        inside = self._at[: len(here)] == here
        at = self._at if inside else here
        if cause in _CROWDED and self._warm:
            raise _Pause(at)
        through = self._item.through if self._item.scope == here else None
        self._hold(here, at, place, cause, through=through)

    def _unread(
        self,
        result: ExtractionResult,
        here: tuple[int, ...],
        at: tuple[int, ...],
        place: str,
        kind: str = "",
    ) -> None:
        """A member its reader did not read: held for a temporary reason, else a gap."""
        reason = result.reason or "unreadable"
        if result.status is JobStatus.DEFERRED:
            self._fail(here, place, reason)
            return
        if kind == "pdf" and reason == "malformed":
            # Never a verdict on pages already read, nor on one failed open: pdfium
            # reports an allocation failure the same way (as at top level).
            if at[-1] > 1:
                self._hold(here, at, place, "resource_limit")
                return
            if not self._elevated:
                self._hold(here, at, place, PDF_OPEN_FAILED)
                return
        self._settle(at, (), (f"{place}: {reason}",))

    # --- pacing ---------------------------------------------------------------------

    def _spent(self) -> bool:
        if not self._warm:
            return False
        limits = self._limits
        return (
            self._units >= limits.max_passages
            or self._chars >= limits.max_document_chars
            or self._entries >= limits.max_archive_entries
            or self._bytes >= limits.max_archive_bytes
            or (self._deadline is not None and time.monotonic() >= self._deadline)
        )

    def _gate(self, at: tuple[int, ...]) -> None:
        if self._spent():
            raise _Pause(at)

    def _share(self) -> ExtractionLimits:
        """What is left of the child's share, as one reader's limits."""
        return replace(
            self._limits,
            max_passages=max(1, self._limits.max_passages - self._units),
            max_document_chars=max(1, self._limits.max_document_chars - self._chars),
        )

    # --- records ----------------------------------------------------------------------

    def _begin(
        self,
        here: tuple[int, ...],
        at: tuple[int, ...],
        place: str,
        window: tuple[int, int] | None = None,
    ) -> None:
        self._at = at
        heartbeat.clear()
        self._write(
            {
                "now": list(here),
                "at": list(at),
                "place": place,
                "window": None if window is None else list(window),
                "warm": self._warm,
                "used": [self._allowance.used_pages, self._allowance.used_ocr_pages],
            }
        )

    def _write(self, record: dict[str, object]) -> None:
        if self._journal is not None:
            self._journal.write(record)

    def _count(self, result: ExtractionResult) -> None:
        self.pages += result.pages
        self.ocr_pages += result.ocr_pages
        self.events.extend(result.ocr_events)

    @staticmethod
    def _named(place: str, units: Sequence[Unit]) -> tuple[Unit, ...]:
        if not place:
            return tuple(units)
        return tuple(replace(unit, locator=f"{place}#{unit.locator}") for unit in units)

    @staticmethod
    def _gaps(place: str, gaps: Sequence[str]) -> tuple[str, ...]:
        return tuple(f"{place}#{gap}" for gap in gaps) if place else tuple(gaps)


_READ: Final = frozenset({JobStatus.STAGED, JobStatus.PARTIAL})


def _suffix(name: str) -> str:
    dot = name.rfind(".")
    suffix = name[dot:].lower() if dot > 0 else ""
    return suffix if suffix[1:].isalnum() and len(suffix) <= _SUFFIX_CHARS else ""


def flat(parts: Sequence[WalkPart]) -> ExtractionResult:
    """A walk as one plain result: its units in order, every hold a gap."""
    spans = sorted((span for part in parts for span in part.spans), key=lambda s: s.at)
    open_items = [item for part in parts for item in part.items]
    more = any(item.pending for item in open_items)
    gaps = tuple(
        dict.fromkeys(
            (
                *(gap for span in spans for gap in span.gaps),
                *(item.gap for item in open_items if not item.pending),
            )
        )
    )
    units = tuple(unit for span in spans for unit in span.units)
    return ExtractionResult(
        status=JobStatus.PARTIAL if more or gaps else JobStatus.STAGED,
        reason=partial_reason(gaps, more=more),
        units=units,
        gaps=gaps,
        retry=bool(open_items),
        walk=tuple(parts),
    )


# --- the parent's side ----------------------------------------------------------------


@dataclass(slots=True)
class Steps:
    """A child's journal, read back: its finished parts, and the one it stopped in."""

    parts: list[WalkPart]
    #: The part begun and not ended: its settled steps so far.
    spans: list[WalkSpan]
    holds: list[WalkItem]
    index: int | None = None
    #: Where the child was (`_begin`'s record), and the allowance it had used.
    here: tuple[int, ...] = ()
    at: tuple[int, ...] = ()
    place: str = ""
    window: tuple[int, int] | None = None
    warm: bool = False
    used: tuple[int, int] = (0, 0)


def read_steps(path: Path, most: int) -> Steps | None:
    """The journal at `path`, if it is one of at most `most` bytes that began a part.

    A last line cut short by the child's death is dropped: its step is read
    again. Anything else malformed is no journal (`None`).
    """
    try:
        if path.stat().st_size > most:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    lines = data.split(b"\n")[:-1]
    steps = Steps([], [], [])
    try:
        for line in lines:
            _apply(steps, json.loads(line))
    except (ValueError, KeyError, TypeError):
        return None
    return steps if steps.parts or steps.index is not None else None


def _apply(steps: Steps, record: dict[str, Any]) -> None:
    if "begin" in record:
        steps.index = int(record["begin"])
        steps.spans, steps.holds = [], []
        steps.here = steps.at = ()
        steps.place, steps.window = "", None
    elif "end" in record:
        if steps.index is None or steps.index != record["end"]:
            raise ValueError("steps")
        steps.parts.append(WalkPart(steps.index, tuple(steps.spans), tuple(steps.holds)))
        steps.index = None
        steps.spans, steps.holds = [], []
    elif "now" in record:
        steps.here = tuple(int(part) for part in record["now"])
        steps.at = tuple(int(part) for part in record["at"])
        steps.place = str(record["place"])
        window = record["window"]
        steps.window = None if window is None else (int(window[0]), int(window[1]))
        steps.warm = record["warm"] is True
        steps.used = (int(record["used"][0]), int(record["used"][1]))
    elif "span" in record:
        steps.spans.append(
            WalkSpan(
                tuple(int(part) for part in record["span"]),
                tuple(
                    Unit(str(locator), str(text), str(method), None if score is None else score)
                    for locator, text, method, score in record["units"]
                ),
                tuple(str(gap) for gap in record["gaps"]),
            )
        )
    else:
        steps.holds.append(WalkItem.from_json(record["item"]))


def stopped(
    steps: Steps, item: WalkItem, cause: str, page: ExtractionResult | None
) -> tuple[WalkPart, ...]:
    """The parts of a child that died inside `item` (`steps.index`).

    Every settled step is kept. `page` is the page it died in, when it was in
    one (`isolated._journal`): held alone, the pages of its window before it
    read again and those after it read on. Otherwise the member it was reading
    is held (`cause`) and the walk goes on after it -- or, when other members
    were read before it in the same child, is only read first by the next one
    (`warm`): what they left behind may be what killed it.
    """
    if steps.index is None:
        return tuple(steps.parts)
    spans, holds = list(steps.spans), list(steps.holds)
    here, at = steps.here, steps.at
    left = None if page is None else page.progress
    if left is not None and steps.window is not None and page is not None:
        number = left.page
        through = item.through if item.scope == here else None
        if number > at[-1]:
            holds.append(
                replace(
                    item,
                    scope=here,
                    at=at,
                    through=number - 1,
                    place=steps.place,
                    cause=PENDING,
                    progress=None,
                )
            )
        holds.append(
            WalkItem(
                scope=here,
                at=(*here, number),
                through=number,
                place=steps.place,
                cause=page.reason or cause,
                progress=left,
            )
        )
        if through is None or number < through:
            holds.append(replace(item, at=(*here, number + 1), cause=PENDING, progress=None))
    elif not here or steps.warm:
        holds.append(replace(item, at=at or item.at, cause=PENDING, progress=None))
    else:
        through = item.through if item.scope == here else None
        progress = item.progress if item.at == at else None
        holds.append(
            WalkItem(
                scope=here,
                at=at,
                through=through,
                place=steps.place,
                cause=cause,
                progress=progress,
            )
        )
        if item.scope != here:
            after = (*here[:-1], here[-1] + 1)
            holds.append(replace(item, at=after, cause=PENDING, progress=None))
    return (*steps.parts, WalkPart(steps.index, tuple(spans), tuple(holds)))

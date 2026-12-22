"""How far a container document (`.msg`, `.zip`) has been read (WP-PDI-25).

A container is read over many passes and many children, and any part of it can
fail for a reason a later attempt can fix, so its state is not one ordinal but
two kinds of record, both kept in the extraction checkpoints table (WP-PDI-20):

* a *span* (`WalkSpan`): content settled in one stretch, its units and gaps;
* an *open item* (`WalkItem`): a part still to read -- the rest of the document
  after the last member read (`pending`), or one member, or one page of a
  member, whose attempt failed for a temporary reason (a *hold*: its cause).

**Positions.** Members are numbered from 1 in the container's own fixed order;
0 is a message's own headers and body. A position is the member numbers from the
outermost container down, then the page or unit ordinal inside the innermost
reader: `(3, 2, 51)` is page 51 of the second member of the third member. It
comes from the bytes alone, so the same place has the same position in every
pass, and spans sorted by position are the document in reading order whatever
order they were read in: filling a hold never moves, shifts or repeats another
span. An item covers its `scope` (a member's path; `()` is the whole document)
from `at` on, up to page `through` when it is one page or a run of them.

**Rows.** Each record is one checkpoint row. The row number (`first_page`) is
only its name: a new record takes the next free number and a finished item's
number passes to what replaced it. The record itself is the row's first unit
(`SPAN_LOCATOR` or `ITEM_LOCATOR`), so no column is added.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final

from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    BACKOFF_CAP,
    COUNTED_FAILURES,
    EXTRACTION_GAPS,
    HELD_MEMORY,
    LEGACY_RESUMABLE,
    MAX_FAILURES,
    OCR_ENGINE_UNAVAILABLE,
    PAGE_CRASHED,
    PAGE_RENDER_FAILED,
    PASSWORD_REQUIRED,
    PENDING,
    PageCheckpoint,
    PageProgress,
    Unit,
    backoff,
    partial_reason,
    staged_gaps,
)

__all__ = [
    "ITEM_LOCATOR",
    "PDF_OPEN_FAILED",
    "SPAN_LOCATOR",
    "Settled",
    "WalkItem",
    "WalkPart",
    "WalkSpan",
    "due_item",
    "held_reason",
    "item_row",
    "merge_spans",
    "next_hold",
    "ordered",
    "read_row",
    "settle_or_hold",
    "settled_reason",
    "span_row",
    "span_units",
]

SPAN_LOCATOR: Final = "container span"
ITEM_LOCATOR: Final = "container item"
_METHOD: Final = "container_state"
#: A PDF pdfium could not open: opened once more, elevated, before `malformed` stands.
PDF_OPEN_FAILED: Final = "pdf_open_failed"
#: Causes whose next attempt runs in an elevated child (raised archive bounds, no
#: address-space limit), at once the first time.
_ELEVATES: Final = frozenset({ARCHIVE_LIMITS_EXCEEDED, HELD_MEMORY, PDF_OPEN_FAILED})
#: Crashes on one page outside a recognition before its elevated retry (WP-PDI-20d).
_PAGE_CRASHES: Final = 2
#: Gaps one row holds (the table's CHECK admits 1000).
_ROW_GAPS: Final = 900


@dataclass(frozen=True, slots=True)
class WalkItem:
    """A part of a container still to read (module docstring)."""

    scope: tuple[int, ...] = ()
    at: tuple[int, ...] = ()
    #: The last page it covers (`None`: to the end of its scope).
    through: int | None = None
    #: The locator prefix of its member (`""`: the container itself).
    place: str = ""
    #: `pending`, or why it is held.
    cause: str = PENDING
    progress: PageProgress | None = None
    #: Read only in an elevated child.
    elevate: bool = False
    attempts: int = 0
    failures: int = 0
    crashes: int = 0
    #: The password set tried (`password_required`).
    tried: str | None = None
    not_before: datetime | None = None

    @property
    def pending(self) -> bool:
        return self.cause == PENDING

    @property
    def gap(self) -> str:
        """The hold as a gap: `<member>: <cause>`, or `<member>#pages N: <cause>`."""
        if self.through is not None and self.at:
            first = self.at[-1]
            pages = f"{first}" if first == self.through else f"{first}-{self.through}"
            return f"{self.place}#pages {pages}: {self.cause}"
        return f"{self.place or 'document'}: {self.cause}"

    def to_json(self) -> dict[str, object]:
        return {
            "scope": list(self.scope),
            "at": list(self.at),
            "through": self.through,
            "place": self.place,
            "cause": self.cause,
            "progress": None if self.progress is None else self.progress.to_json(),
            "elevate": self.elevate,
            "attempts": self.attempts,
            "failures": self.failures,
            "crashes": self.crashes,
            "tried": self.tried,
            "not_before": None if self.not_before is None else self.not_before.isoformat(),
        }

    @staticmethod
    def from_json(value: object) -> WalkItem:
        """The inverse of `to_json`; `ValueError` on anything malformed."""
        if not isinstance(value, dict):
            raise ValueError("walk_item")
        try:
            through, progress = value["through"], value["progress"]
            tried, not_before = value["tried"], value["not_before"]
            return WalkItem(
                scope=_position(value["scope"]),
                at=_position(value["at"]),
                through=None if through is None else _count(through),
                place=str(value["place"]),
                cause=str(value["cause"]),
                progress=None if progress is None else PageProgress.from_json(progress),
                elevate=value["elevate"] is True,
                attempts=_count(value["attempts"]),
                failures=_count(value["failures"]),
                crashes=_count(value["crashes"]),
                tried=None if tried is None else str(tried),
                not_before=None if not_before is None else datetime.fromisoformat(str(not_before)),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("walk_item") from error


@dataclass(frozen=True, slots=True)
class WalkSpan:
    """Content settled in one stretch, from position `at`."""

    at: tuple[int, ...]
    units: tuple[Unit, ...] = ()
    gaps: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WalkPart:
    """What one child made of the item at `index` of those it was given.

    The item is replaced by `spans` and `items`; one with neither was finished
    and held nothing. An item the child did not reach has no part and stands.
    """

    index: int
    spans: tuple[WalkSpan, ...] = ()
    items: tuple[WalkItem, ...] = ()


@dataclass(frozen=True, slots=True)
class Settled:
    """A stored span without its units: its position, unit count and gaps."""

    at: tuple[int, ...]
    count: int = 0
    gaps: tuple[str, ...] = field(default=())


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("walk_item")
    return value


def _position(value: object) -> tuple[int, ...]:
    if not isinstance(value, list | tuple):
        raise ValueError("walk_item")
    return tuple(_count(part) for part in value)


# --- rows ------------------------------------------------------------------------------


def _row(number: int, units: tuple[Unit, ...], gaps: Sequence[str]) -> PageCheckpoint:
    return PageCheckpoint(
        first_page=number,
        last_page=number,
        total_pages=number,
        units=units,
        inspected=0,
        ocr_pages=0,
        gaps=staged_gaps(gaps),
    )


def item_row(number: int, item: WalkItem) -> PageCheckpoint:
    state = json.dumps(item.to_json(), separators=(",", ":"))
    return _row(number, (Unit(ITEM_LOCATOR, state, _METHOD),), ())


def span_row(number: int, span: WalkSpan) -> PageCheckpoint:
    state = json.dumps({"at": list(span.at), "count": len(span.units)}, separators=(",", ":"))
    return _row(number, (Unit(SPAN_LOCATOR, state, _METHOD), *span.units), span.gaps)


def read_row(checkpoint: PageCheckpoint) -> WalkItem | Settled:
    """A stored row's record (its span's units left out); `ValueError` if it is not one."""
    if not checkpoint.units:
        raise ValueError("walk_row")
    head = checkpoint.units[0]
    if head.locator == ITEM_LOCATOR:
        return WalkItem.from_json(json.loads(head.text))
    if head.locator != SPAN_LOCATOR:
        raise ValueError("walk_row")
    state = json.loads(head.text)
    if not isinstance(state, dict):
        raise ValueError("walk_row")
    return Settled(_position(state.get("at")), _count(state.get("count")), checkpoint.gaps)


def span_units(checkpoint: PageCheckpoint) -> tuple[Unit, ...]:
    """The content units of a stored span."""
    return checkpoint.units[1:]


def merge_spans(spans: Iterable[WalkSpan], stops: Iterable[tuple[int, ...]]) -> list[WalkSpan]:
    """Neighbouring spans joined into one row each, never across a stop.

    `stops` are the positions of the open items of the same part: content after
    a hold is a row of its own, so what fills the hold sorts before it.
    """
    cuts = sorted(stops)
    merged: list[WalkSpan] = []
    for span in sorted(spans, key=lambda s: s.at):
        last = merged[-1] if merged else None
        if (
            last is None
            or any(last.at <= cut <= span.at for cut in cuts)
            or len(last.gaps) + len(span.gaps) > _ROW_GAPS
        ):
            merged.append(span)
        else:
            merged[-1] = replace(
                last, units=(*last.units, *span.units), gaps=(*last.gaps, *span.gaps)
            )
    return merged


# --- holds -----------------------------------------------------------------------------


def due_item(item: WalkItem, now: datetime, *, ocr: bool, password_set: str | None) -> bool:
    """Whether an open item may be tried now, as `extraction.due` treats its cause."""
    if item.cause == PASSWORD_REQUIRED:
        return password_set is not None and password_set != item.tried
    if item.cause == OCR_ENGINE_UNAVAILABLE:
        return ocr
    return item.not_before is None or item.not_before <= now


def _regions(progress: PageProgress | None) -> int:
    return 0 if progress is None else len(progress.read) + len(progress.lost)


def settle_or_hold(
    prior: WalkItem, found: WalkItem, now: datetime, *, elevated: bool, password_set: str | None
) -> WalkItem | WalkSpan:
    """The hold `found` with its history, or the gap it settles as.

    `prior` is the item the child was given; `found` continues its history when
    it is the same place held again. As at top level: a counted failure settles
    at the `MAX_FAILURES`-th, a page a child crashed on twice settles only after
    an elevated child crashed on it too, and every other cause waits for ever:
    for its password set, its engine, or a growing backoff.
    """
    if found.pending:
        return replace(found, attempts=0, not_before=None, tried=None)
    again = not prior.pending and prior.scope == found.scope and prior.through == found.through
    history = prior if again else WalkItem()
    moved = _regions(found.progress) > _regions(history.progress)
    attempts = 1 if moved else history.attempts + 1
    failures = history.failures + (1 if found.cause in COUNTED_FAILURES else 0)
    crashes = history.crashes + (1 if found.cause == PAGE_CRASHED else 0)
    if failures >= MAX_FAILURES:
        return WalkSpan(found.at, gaps=(found.gap,))
    if crashes >= _PAGE_CRASHES and elevated:
        return WalkSpan(found.at, gaps=(replace(found, cause=PAGE_RENDER_FAILED).gap,))
    elevate = (
        history.elevate
        or found.elevate
        or found.cause in _ELEVATES
        or (crashes >= _PAGE_CRASHES and found.cause == PAGE_CRASHED)
    )
    at_once = (elevate and not elevated) or moved
    return replace(
        found,
        progress=found.progress if found.progress is not None else history.progress,
        elevate=elevate,
        attempts=attempts,
        failures=failures,
        crashes=crashes,
        tried=password_set if found.cause == PASSWORD_REQUIRED else None,
        not_before=None if at_once else backoff(attempts, now),
    )


def held_reason(holds: Iterable[WalkItem]) -> str:
    """The job's reason when only holds are left.

    `password_required` first (it alone reopens the job on a password-set
    change), an absent OCR engine only when nothing else waits (it alone makes
    the job wait on the engine rather than on time).
    """
    causes = [item.cause for item in sorted(holds, key=lambda item: item.at)]
    if PASSWORD_REQUIRED in causes:
        return PASSWORD_REQUIRED
    others = [cause for cause in causes if cause != OCR_ENGINE_UNAVAILABLE]
    return others[0] if others else OCR_ENGINE_UNAVAILABLE


def settled_reason(gaps: Sequence[str]) -> str | None:
    """`partial_reason`, never one that would reopen a settled job (`due`)."""
    reason = partial_reason(gaps)
    return EXTRACTION_GAPS if reason in LEGACY_RESUMABLE else reason


def next_hold(holds: Iterable[WalkItem], now: datetime, *, ocr: bool) -> datetime | None:
    """When the job is next worth a pass; `None` when only a password can move it.

    A page that waits for an absent OCR engine is looked at again after the
    longest backoff at the latest, never at each pass.
    """
    times = [
        now + BACKOFF_CAP
        if item.cause == OCR_ENGINE_UNAVAILABLE and not ocr
        else item.not_before or now
        for item in holds
        if item.cause != PASSWORD_REQUIRED
    ]
    return min(times) if times else None


def ordered(rows: Mapping[int, WalkItem | Settled]) -> list[tuple[int, Settled]]:
    """The stored spans in reading order."""
    spans = [(number, row) for number, row in rows.items() if isinstance(row, Settled)]
    return sorted(spans, key=lambda entry: (entry[1].at, entry[0]))

"""The notebook of a daily report (delivery contract R06): its own pages, the same renderer.

Pure: no I/O. The body is the enriched Markdown of one exact report version, in the layout
codes a Meeting's prep brief uses (`domain.meeting.notebook_enriched`: the grammar, the
tables, the charts and the page breaking are that module's). What differs is a report's:

* **The opening**: pages 1 and 2 at most say who owes what today (`OPENING`), drawn as the
  body's own tables. The four topics are a strip across the top of page 1. There is no
  cover, no dashboard and no list of contents before them. Ruled lines for notes fill what
  the opening leaves free.
* **Page references**: a table's last column named `Detail` holds a heading's title in the
  report, and is drawn as that heading's page, a link. The PDF outline names every section.
* **Rows**: where every block and every table row lies is kept (`bounds`), so that
  handwriting can be tied to what it stands on.
* **Cards and charts**: cards stand three to a row; a chart that prints every one of its
  values is not repeated as a table under it (the report itself keeps the table).
* **No second-best layout**: whatever a Meeting's notebook would show another way (a chart
  as its table, the standard layout) is a `ContentHoldError` here, and there is no notebook.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import astuple, dataclass, replace
from datetime import date
from itertools import pairwise
from typing import Final, NoReturn

from my_pa.domain.meeting import notebook as nb
from my_pa.domain.meeting import notebook_enriched as coded
from my_pa.domain.meeting.notebook import Font, Line, Link, Measure, Operation, Page, Rect, Text
from my_pa.domain.meeting.notebook_enriched import Block, Brief, ContentHoldError, Topic

__all__ = [
    "DETAIL",
    "MY_DAY_TOO_LONG",
    "OPENING",
    "PROFILE",
    "REPORT_TITLE",
    "TOPICS",
    "Banner",
    "Bounds",
    "ReportNotebook",
    "build_report_notebook",
    "layout_sha256",
    "missing_words",
    "report_file_name",
]

REPORT_TITLE: Final = "TBR Daily Executive Briefing"
#: Names these pages in a READY and a receipt: raise it when this module changes them.
PROFILE: Final = f"tbr-daily-notebook/2+{coded.CODES_VERSION}"
OPENING: Final = ("My day", "Team and issues requiring intervention")
#: The strip of page 1: each question, and the section that answers it.
TOPICS: Final[Mapping[str, str]] = {
    "My actions": OPENING[0],
    "Replies I owe": OPENING[0],
    "Team": OPENING[1],
    "Issues": OPENING[1],
}
#: The hold when page 1 has no room for all of "My day".
MY_DAY_TOO_LONG: Final = "my_day_over_one_page"
#: The name of a table's last column that is drawn as page numbers.
DETAIL: Final = "Detail"

_X0: Final = nb.LEFT
_WIDTH: Final = nb.RIGHT - nb.LEFT
_GAP: Final = 8.0
_SMALL: Final = 8.0
#: Page 1's strip: its top, its type, and what stands under it.
_STRIP_TOP: Final = 617.0
_STRIP_HEAD, _STRIP_SAID = 9.0, 8.3
#: Lines for notes: their distance, and the fewest worth drawing.
_RULE: Final = 17.0
_LEAST_RULES: Final = 3


@dataclass(frozen=True, slots=True)
class Banner:
    """A strip on page 1, and a line on every other page, that qualifies the whole report."""

    left: str
    right: str = ""


@dataclass(frozen=True, slots=True)
class Bounds:
    """Where one block, or one row of its table, is drawn: a piece for each page it is on."""

    block: int
    row: int | None
    page: int
    top: float
    bottom: float


@dataclass(frozen=True, slots=True)
class ReportNotebook:
    layout: nb.NotebookLayout
    #: The first and the last page of every block of the body, in the body's order.
    block_pages: tuple[tuple[int, int], ...]
    brief: Brief
    bounds: tuple[Bounds, ...]
    #: `(page, top, bottom)` of the ruled lines.
    notes: tuple[tuple[int, float, float], ...]
    #: How many pages the opening takes: one or two.
    opening: int


def _hold(code: str) -> NoReturn:
    raise ContentHoldError(code)


def report_file_name(day: date) -> str:
    return f"{day.isoformat()} - {REPORT_TITLE}"


def _day(day: date) -> str:
    return f"{day:%A, %B} {day.day}, {day.year}"


def _displayed(raw: str, unit: str) -> str:
    """The table's own digits, all of them, as a reader expects a sum or a share to look."""
    sign, digits = ("-", raw[1:]) if raw.startswith("-") else ("", raw.removeprefix("+"))
    whole, point, rest = digits.partition(".")
    text = f"{int(whole or '0'):,}{point}{rest}"
    if unit == "USD":
        return f"{sign}${text}"
    return f"{sign}{text}%" if unit == "%" or unit.startswith("% ") else f"{sign}{text}"


class _ReportPages(coded._Pages):
    def __init__(
        self, measure: Measure, sections: Sequence[str], pages: Mapping[str, int], *, top: float
    ) -> None:
        super().__init__(measure)
        self.sections = tuple(sections)
        self.known = pages
        self.y = top
        self.links: dict[int, list[Link]] = {}
        self.block_pages: list[tuple[int, int]] = []
        self.bounds: list[Bounds] = []
        #: The page of every heading, by its title.
        self.found: dict[str, int] = {}
        #: How far down each page is filled.
        self.filled: list[float] = []
        self.last_cards = ""
        self.begun: tuple[int, int, float, Block] | None = None
        self.detail: Sequence[str] | None = None

    # ---- blocks

    def turn(self) -> None:
        if self.ops:
            self.filled.append(self.y)
        elif len(self.pages) == 1:
            return  # page 1 begins under its strip
        super().turn()

    def begin(self, block: Block) -> None:
        before = self.begun
        self.end()
        if before is not None and before[3].level == 2 and before[3].text == self.sections[2]:
            self.contents(self.sections[3:])
        if block.kind != "metrics":
            self.last_cards = ""
        self.begun = (len(self.pages), len(self.ops), self.y, block)

    def end(self) -> None:
        """Notes where the block just laid is."""
        if self.begun is None:
            return
        page, before, top, block = self.begun
        here = len(self.pages[page - 1]) > before
        first, last = page if here else page + 1, len(self.pages)
        at = len(self.block_pages)
        self.block_pages.append((first, last))
        for number in range(first, last + 1):
            self.bounds.append(
                Bounds(
                    at,
                    None,
                    number,
                    top if number == page else coded._TOP,
                    self.y if number == last else coded._BOTTOM,
                )
            )
        if block.kind == "heading":
            self.found[block.text] = first
        self.begun = None

    # ---- tables

    def shown(self, rows: Sequence[Sequence[str]]) -> Sequence[Sequence[str]]:
        """The rows as drawn: a detail's title is its page."""
        if rows[0][-1] != DETAIL:
            return rows
        drawn = [rows[0]]
        for row in rows[1:]:
            page = self.known.get(nb.plain_text(row[-1]), 0)
            drawn.append((*row[:-1], f"p. {page}" if row[-1] else ""))
        return drawn

    def widths(self, rows: Sequence[Sequence[str]]) -> list[float]:
        if rows[0][-1] == DETAIL:
            # As wide whatever the page is, so that the second drawing is like the first.
            rows = [rows[0], *((*row[:-1], "p. 000") for row in rows[1:])]
        return super().widths(rows)

    def table(self, rows: Sequence[Sequence[str]], align: Mapping[str, str]) -> None:
        drawn = self.shown(rows)
        self.detail = [row[-1] for row in drawn[1:]] if rows[0][-1] == DETAIL else None
        self.wide = self.widths(drawn)[-1]
        super().table(drawn, align)

    def laid_row(self, index: int, top: float) -> None:
        page = len(self.pages)
        self.bounds.append(Bounds(len(self.block_pages), index, page, top, self.y))
        if self.detail is not None and self.detail[index]:
            target = int(self.detail[index].removeprefix("p. "))
            link = Link(nb.RIGHT - self.wide, self.y, self.wide, top - self.y, target)
            self.links.setdefault(page, []).append(link)

    def body(self, block: Block, *, x: float = _X0, bar: bool = False) -> None:
        if block.kind == "text" and block.text.startswith("Source: "):
            self.write(block.text, size=_SMALL, x=x, gray=nb.GRAY, gap=6, bar=bar)
            return
        super().body(block, x=x, bar=bar)

    def contents(self, sections: Sequence[str]) -> None:
        """The other sections and their pages, two to a line, each a link."""
        if not sections:
            return
        rows = (len(sections) + 1) // 2
        self.reserve(min(20 + 13.0 * rows, coded._ROOM))
        self.write("In this briefing", size=9.5, bold=True, gap=3)
        width = (_WIDTH - 16) / 2
        for row in range(rows):
            self.reserve(13)
            self.y -= 13
            for column in range(2):
                at = row + rows * column
                if at >= len(sections):
                    continue
                x = _X0 + column * (width + 16)
                page = self.known.get(sections[at], 0)
                label = f"p. {page}"
                right = self.measure(label, Font.BOLD, 8.3)
                name = nb.truncate(sections[at], Font.REGULAR, 8.3, width - 36, self.measure)
                self.ops.append(Text(x, self.y + 3, name, Font.REGULAR, 8.3, nb.INK))
                self.ops.append(Text(x + width - right, self.y + 3, label, Font.BOLD, 8.3, nb.INK))
                self.ops.append(Line(x, self.y, x + width, self.y, 0.35, nb.LIGHT))
                self.links.setdefault(len(self.pages), []).append(Link(x, self.y, width, 13, page))
        self.y -= 6

    def callout(self, block: Block) -> None:
        """A framed box while it fits a page; a longer one runs on as a Meeting's does."""
        inner = _WIDTH - 24
        title = self.lines(block.props["title"], 10.5, inner, bold=True)
        said = [
            self.lines(
                child.text if child.kind == "text" else f"{child.marker} {child.text}",
                coded._BODY,
                inner,
            )
            for child in block.children
        ]
        height = 14 + 13.5 * len(title) + sum(12.0 * len(lines) + 3 for lines in said)
        if height > coded._ROOM - coded._HEADINGS:
            super().callout(block)
            return
        self.y -= 3
        self.reserve(height + 8)
        self.ops.append(Rect(_X0, self.y - height, _WIDTH, height, 0.95))
        self.ops.append(Rect(_X0, self.y - height, _WIDTH, height, nb.LIGHT, stroke_width=0.6))
        self.ops.append(Line(_X0 + 1.2, self.y - height, _X0 + 1.2, self.y, 2.4, nb.INK))
        y = self.y - 5
        for line in title:
            y -= 13.5
            self.draw(line, _X0 + 12, y + 1, 10.5, nb.INK)
        for lines in said:
            y -= 3
            for line in lines:
                y -= 12
                self.draw(line, _X0 + 12, y, coded._BODY, nb.INK)
        self.y -= height + 8

    # ---- cards

    def as_table(self, block: Block) -> NoReturn:
        _hold("cards_not_drawable" if block.kind == "metrics" else "chart_not_drawable")

    def tiles(
        self, block: Block
    ) -> list[tuple[list[nb.WrappedLine], float, list[nb.WrappedLine], list[nb.WrappedLine]]]:
        props, headers, data = block.props, block.rows[0], block.rows[1:]
        names = [props[key] for key in ("value", "label", "unit")]
        if sorted(names) != sorted(headers) or not 1 <= len(data) <= 4:
            self.as_table(block)
        inner = self.tile_width(len(data)) - 14
        tiles = []
        for row in data:
            value, label, unit = (row[headers.index(name)] for name in names)
            if not value.strip() or not label.strip():
                _hold("card_without_a_value")
            size = next(
                (
                    size
                    for size in (17.0, 15.0, 13.0, 11.5)
                    if self.measure(nb.plain_text(value), Font.BOLD, size) <= inner
                ),
                11.0,
            )
            tiles.append(
                (
                    self.lines(value, size, inner, bold=True),
                    size,
                    self.lines(label, 8.8, inner, bold=True),
                    self.lines(unit, _SMALL, inner) if unit.strip() else [],
                )
            )
        return tiles

    @staticmethod
    def tile_width(count: int) -> float:
        across = 2 if count in (2, 4) else 3
        return (_WIDTH - _GAP * (across - 1)) / across

    @staticmethod
    def tile_height(
        tile: tuple[
            Sequence[nb.WrappedLine], float, Sequence[nb.WrappedLine], Sequence[nb.WrappedLine]
        ],
    ) -> float:
        value, size, label, unit = tile
        return 13 + len(value) * (size + 3) + 11.5 * len(label) + 10.5 * len(unit)

    def start_height(self, block: Block) -> float:
        if block.kind == "metrics":
            tiles = self.tiles(block)
            across = 2 if len(tiles) in (2, 4) else 3
            rows = [tiles[at : at + across] for at in range(0, len(tiles), across)]
            title = 0 if block.props["title"] == self.last_cards else 22
            return title + sum(max(map(self.tile_height, row)) + _GAP for row in rows)
        if block.kind == "table":  # as drawn: a page number, not the title it stands for
            block = replace(block, rows=tuple(tuple(row) for row in self.shown(block.rows)))
        return super().start_height(block)

    def metrics(self, block: Block) -> None:
        self.reserve(self.start_height(block))
        tiles = self.tiles(block)
        if block.props["title"] != self.last_cards:
            self.write(block.props["title"], size=10.5, bold=True, gap=7)
        self.last_cards = block.props["title"]
        across = 2 if len(tiles) in (2, 4) else 3
        width = self.tile_width(len(tiles))
        for at in range(0, len(tiles), across):
            row = tiles[at : at + across]
            height = max(map(self.tile_height, row))
            for index, (value, size, label, unit) in enumerate(row):
                x = _X0 + index * (width + _GAP)
                self.ops.append(Rect(x, self.y - height, width, height, 0.93))
                y = self.y - 5
                for lines, points, lead, gray in (
                    (value, size, size + 3, nb.INK),
                    (label, 8.8, 11.5, nb.INK),
                    (unit, _SMALL, 10.5, nb.GRAY),
                ):
                    for line in lines:
                        y -= lead
                        self.draw(line, x + 7, y, points, gray)
            self.y -= height + _GAP

    # ---- charts

    def values_below(self, block: Block) -> bool:
        """Only when the chart does not print each of its table's cells itself."""
        kind, props = block.props["type"], block.props
        keys = props.get("series") or [
            props[key] for key in ("value", "low", "high") if key in props
        ]
        if len(block.rows[0]) != 1 + len(keys):
            return True
        if kind == "stacked-bar":
            return len(block.rows) != 2
        return kind == "line" and len(keys) > 1

    def numbers(self, block: Block) -> coded._Chart | None:
        chart = coded._numbers(block)
        if chart is None or block.props["type"] == "stacked-bar":
            return chart
        unit = block.props["unit"]
        return replace(
            chart, raw=tuple(tuple(_displayed(cell, unit) for cell in row) for row in chart.raw)
        )

    def chart_height(self, block: Block) -> float:
        if block.props["type"] == "stacked-bar" and len(block.rows) == 2:
            return 21.5 + 24 + 13.0 * ((len(block.props["series"]) + 1) // 2)
        return super().chart_height(block) - (28.0 if block.props["type"] == "line" else 0.0)

    # A report's bars and lines are drawn as when its pages were approved (2026-12-28), and a
    # producer's kit draws the same: `layout_sha256` is compared. A Meeting's have changed since.

    def values_at(self, shown: Sequence[str]) -> float | None:
        room = nb.RIGHT - coded._VALUES_X
        fits = all(self.measure(text, Font.BOLD, 7.0) <= room for text in shown)
        return coded._VALUES_X if fits else None

    def value(self, text: str, beside: float, base: float) -> None:
        size = coded._CELL
        while size > 7 and self.measure(text, Font.BOLD, size) > nb.RIGHT - beside:
            size = max(7.0, size - 0.5)
        # An integer, as it was: the digest tells 390 from 390.0.
        self.ops.append(Text(int(beside), base + 3, text, Font.BOLD, size, nb.INK))

    def trend_ends(self, chart: coded._Chart) -> tuple[float, float] | None:
        wide = [self.measure(name, Font.REGULAR, coded._CELL) for name in chart.names]
        if len(chart.keys) == 1:
            values = [self.measure(row[0], Font.BOLD, 7.5) for row in chart.raw]
            wide = [max(pair) for pair in zip(wide, values, strict=True)]
        left = _X0 + max(14.0, wide[0] / 2)
        right = nb.RIGHT - max(14.0, wide[-1] / 2)
        if len(wide) == 1:
            if wide[0] > _WIDTH - 28:
                return None
            return (left + right) / 2, (left + right) / 2
        step = (right - left) / (len(wide) - 1)
        if any((a + b) / 2 + 4 > step for a, b in pairwise(wide)):
            return None
        return left, right

    def trend(self, chart: coded._Chart, unit: str) -> None:
        left, right = self.trend_ends(chart) or (_X0, nb.RIGHT)
        values = [value for row in chart.values for value in row]
        low, high = min(values), max(values)
        if low == high:
            pad = max(0.5, abs(low) * 0.1)
            low, high = low - pad, high + pad
        base = self.y - 130
        step = (right - left) / max(1, len(chart.names) - 1)
        self.ops.append(Line(_X0, base, nb.RIGHT, base, 0.6, nb.GRAY))
        for series in range(len(chart.keys)):
            points = [
                (left + step * i, base + 8 + 108 * (row[series] - low) / (high - low))
                for i, row in enumerate(chart.values)
            ]
            for start, end in pairwise(points):
                self.dashed(start, end, series)
            for x, y in points:
                self.ops.append(Rect(x - 2.2, y - 2.2, 4.4, 4.4, nb.INK))
            if len(chart.keys) == 1:
                for (x, y), row in zip(points, chart.raw, strict=True):
                    width = self.measure(row[0], Font.BOLD, 7.5)
                    self.ops.append(Text(x - width / 2, y + 5, row[0], Font.BOLD, 7.5, nb.INK))
        for index, name in enumerate(chart.names):
            x = left + step * index - self.measure(name, Font.REGULAR, coded._CELL) / 2
            self.ops.append(Text(x, base - 12, name, Font.REGULAR, coded._CELL, nb.INK))
        self.y = base - 16

    def chart(self, block: Block) -> None:
        if block.props["type"] == "stacked-bar" and len(block.rows) == 2:
            self.composition(block)
        else:
            super().chart(block)

    def composition(self, block: Block) -> None:
        """One whole across the page, its parts named with their values under it."""
        chart, unit = self.numbers(block), block.props["unit"]
        if chart is None or len(chart.keys) > len(coded._SHADES):
            self.as_table(block)
        values = chart.values[0]
        total = sum(values)
        if total <= 0:
            self.as_table(block)
        self.reserve(self.start_height(block))
        said = coded._shown("stacked-bar", chart)[0]
        # The whole is named: a part means nothing without its denominator.
        self.write(
            f"{block.props['title']}: {chart.names[0]}, {_displayed(said, unit)} {unit}",
            size=10.5,
            bold=True,
            gap=8,
        )
        x = _X0
        for shade, value in zip(coded._SHADES, values, strict=False):
            width = _WIDTH * value / total
            if width:
                self.swatch(x, self.y - 14, width, 14, shade)
            x += width
        self.y -= 20
        width = _WIDTH / 2
        for index, (key, raw) in enumerate(zip(chart.keys, chart.raw[0], strict=True)):
            if index % 2 == 0:
                self.y -= 13
            left = _X0 + width * (index % 2)
            self.swatch(left, self.y, 8, 8, coded._SHADES[index])
            text = f"{key}: {_displayed(raw, unit)}"
            if self.measure(text, Font.REGULAR, 8.3) > width - 18:
                self.as_table(block)
            self.ops.append(Text(left + 13, self.y + 1, text, Font.REGULAR, 8.3, nb.INK))
        self.y -= 10
        if self.values_below(block):
            self.table(block.rows, dict.fromkeys(chart.keys, "right"))


# --- the notebook ------------------------------------------------------------------------


def _head(day: date, as_of: str, banner: Banner | None, measure: Measure) -> list[Operation]:
    said = f"{day:%b} {day.day}, {day.year}"
    status = banner.left if banner is not None else as_of
    return [
        Text(nb.LEFT, 651.127, REPORT_TITLE.upper(), Font.BOLD, 9, nb.INK),
        Text(nb.RIGHT - measure(said, Font.REGULAR, 8.4), 651.127, said, Font.REGULAR, 8.4, nb.INK),
        Text(nb.LEFT, 635.127, status, Font.BOLD if banner else Font.REGULAR, 7.6, nb.GRAY),
        Line(nb.LEFT, 627.127, nb.RIGHT, 627.127, 0.67, nb.DARK),
    ]


def _strip(
    topics: Sequence[tuple[Topic, int]], measure: Measure
) -> tuple[list[Operation], list[Link], float]:
    """The four questions side by side, each a link to its answer; and where they end."""
    width = (_WIDTH - _GAP * (len(topics) - 1)) / len(topics)
    cells = []
    for topic, page in topics:
        head = nb.wrap(((nb.plain_text(topic.title), Font.BOLD),), _STRIP_HEAD, width - 10, measure)
        runs = ((nb.plain_text(topic.summary), Font.REGULAR),)
        cells.append((head, nb.wrap(runs, _STRIP_SAID, width - 10, measure), page))
    height = 9 + max(11.5 * len(head) + 10.6 * len(said) for head, said, _ in cells)
    ops: list[Operation] = []
    links: list[Link] = []
    for index, (head, said, page) in enumerate(cells):
        x, y = _X0 + index * (width + _GAP), _STRIP_TOP - 2
        ops.append(Rect(x, _STRIP_TOP - height, width, height, 0.93))
        for lines, size, lead in ((head, _STRIP_HEAD, 11.5), (said, _STRIP_SAID, 10.6)):
            for line in lines:
                y -= lead
                ops.extend(nb._draw_line(line, x + 5, y, size, nb.INK, measure))
        links.append(Link(x, _STRIP_TOP - height, width, height, page))
    return ops, links, _STRIP_TOP - height - 4


def _first_head(day: date, as_of: str, banner: Banner | None, measure: Measure) -> list[Operation]:
    ops: list[Operation] = [
        Text(nb.LEFT, 652.127, REPORT_TITLE, Font.BOLD, 17, nb.INK),
        Text(nb.LEFT, 639.127, f"{_day(day)}  |  {as_of}", Font.REGULAR, 8.4, nb.INK),
    ]
    if banner is None:
        return [*ops, Line(nb.LEFT, 627.127, nb.RIGHT, 627.127, 0.67, nb.DARK)]
    right = nb.RIGHT - 6 - measure(banner.right, Font.REGULAR, 7.6)
    return [
        *ops,
        Rect(nb.LEFT, 622.627, nb.RIGHT - nb.LEFT, 12, 0.16),
        Text(nb.LEFT + 6, 625.827, banner.left, Font.BOLD, 7.6, 1.0),
        Text(right, 625.827, banner.right, Font.REGULAR, 7.6, 1.0),
    ]


def _ruled(filled: float) -> tuple[list[Operation], tuple[float, float] | None]:
    """Lines for notes on what an opening page leaves free, if that is worth it."""
    top = filled - 20
    count = int((top - 8 - coded._BOTTOM) // _RULE)
    if count < _LEAST_RULES:
        return [], None
    ops: list[Operation] = [Text(nb.LEFT, top, "Notes", Font.BOLD, 9.5, nb.INK)]
    ends = [top - 8 - _RULE * (n + 1) for n in range(count)]
    ops += [Line(nb.LEFT, y, nb.RIGHT, y, 0.38, nb.LIGHT) for y in ends]
    return ops, (top + 10, ends[-1])


def build_report_notebook(
    day: date, body: str, measure: Measure, *, as_of: str, banner: Banner | None = None
) -> ReportNotebook:
    """The notebook of a report's body, or a `ContentHoldError`: there is no third answer."""
    brief = coded.parse_brief(body, most_topics=len(TOPICS))
    if brief.title != REPORT_TITLE:
        _hold("title_is_not_the_report")
    if brief.blocks[0].kind != "heading" or brief.blocks[0].level != 2:
        _hold("text_before_the_first_section")
    sections = [
        block.text for block in brief.blocks if block.kind == "heading" and block.level == 2
    ]
    if tuple(sections[:2]) != OPENING or len(sections) < 3:
        _hold("not_the_opening")
    if {topic.title: topic.target for topic in brief.topics} != dict(TOPICS):
        _hold("not_the_opening")
    # Laid twice: a page reference takes the same room whatever the page is.
    known: dict[str, int] = {}
    for _ in range(2):
        topics = [(topic, known.get(topic.target, 1)) for topic in brief.topics]
        strip, strip_links, top = _strip(topics, measure)
        laid = _ReportPages(measure, sections, known, top=top)
        laid.lay(brief.blocks)
        laid.end()
        before, known = known, laid.found
    if before != known or laid.warnings:
        _hold("layout_did_not_settle")
    # Every page reference names a page: a title that no heading has would be page 0.
    if any(link.page < 1 for links in laid.links.values() for link in links):
        _hold("detail_without_its_page")
    details = laid.pages if laid.ops else laid.pages[:-1]
    if not all(details):
        _hold("empty_page")
    opening = known[sections[2]] - 1
    if _pages_of(brief, laid, 0) != {1}:
        _hold(MY_DAY_TOO_LONG)
    if opening > 2:
        _hold("opening_over_two_pages")
    total = len(details)
    if total > coded._MAX_PAGES:
        _hold("too_long")
    laid.links.setdefault(1, []).extend(strip_links)
    filled = [*laid.filled, laid.y]
    pages: list[Page] = []
    notes: list[tuple[int, float, float]] = []
    for number, ops in enumerate(details, start=1):
        first = number == 1
        rules, area = _ruled(filled[number - 1]) if number <= opening else ([], None)
        if area is not None:
            notes.append((number, *area))
        head = _first_head(day, as_of, banner, measure) + strip if first else None
        foot = "MY DAY" if first else "MY PA  /  DAILY EXECUTIVE BRIEFING"
        pages.append(
            Page(
                kind="opening" if number <= opening else "detail",
                operations=(
                    *(head or _head(day, as_of, banner, measure)),
                    *ops,
                    *rules,
                    *nb._footer(foot, number, total, measure),
                ),
                links=tuple(laid.links.get(number, ())),
            )
        )
    starts = tuple((name, known[name]) for name in sections)
    layout = nb.NotebookLayout(
        name=report_file_name(day),
        title=f"{REPORT_TITLE} - {_day(day)}",
        author=nb.AUTHOR,
        subject=f"Daily report notebook {day.isoformat()}",
        pages=tuple(pages),
        detail_pages=total - opening,
        section_pages=starts,
        outline=starts,
    )
    return ReportNotebook(
        layout, tuple(laid.block_pages), brief, tuple(laid.bounds), tuple(notes), opening
    )


def _pages_of(brief: Brief, laid: _ReportPages, section: int) -> set[int]:
    """The pages that the `section`th section is on."""
    at = -1
    pages: set[int] = set()
    for block, (first, last) in zip(brief.blocks, laid.block_pages, strict=True):
        at += block.kind == "heading" and block.level == 2
        if at == section:
            pages |= {first, last}
    return pages


def layout_sha256(layout: nb.NotebookLayout) -> str:
    """The digest of what is drawn and where: equal wherever the same body is laid out.

    A PDF's bytes also depend on the library that writes them; this does not.
    """

    def plain(value: object) -> object:
        if isinstance(value, float):
            return round(value, 3) + 0.0
        return [plain(item) for item in value] if isinstance(value, tuple | list) else value

    pages = [
        [
            page.kind,
            [[type(op).__name__, plain(astuple(op))] for op in page.operations],
            [plain(astuple(link)) for link in page.links],
        ]
        for page in layout.pages
    ]
    said = json.dumps([layout.title, pages, layout.outline], ensure_ascii=False)
    return hashlib.sha256(said.encode("utf-8")).hexdigest()


def changed_texts(brief: Brief, texts: Sequence[str]) -> tuple[str, ...]:
    """The projection's own `texts` that the body, read back, does not hold word for word.

    `missing_words` compares the drawing with the body; this compares the body with what it
    was made from, so that nothing Markdown reads away goes unseen.
    """
    there: Counter[str] = Counter()

    def read(block: Block) -> None:
        there.update({block.text, f"{block.marker} {block.text}", nb.plain_text(block.text)})
        there.update(nb.plain_text(cell) for row in block.rows for cell in row)
        for prop in block.props.values():
            there.update(str(name) for name in (prop if isinstance(prop, list | tuple) else [prop]))
        for child in block.children:
            read(child)

    for topic in brief.topics:
        there.update((nb.plain_text(topic.title), nb.plain_text(topic.summary)))
    for block in brief.blocks:
        read(block)
    wanted = Counter(texts)
    return tuple(
        sorted(
            text for text, count in wanted.items() if there[text] + there[f"Source: {text}"] < count
        )
    )


def missing_words(brief: Brief, texts: Sequence[str]) -> tuple[str, ...]:
    """The words of the body that the drawn `texts` do not hold as often: a check, not a view.

    A word too long for its column is drawn in pieces, so a word counts as there when the
    drawn text, read without spaces, holds it.
    """

    def said(block: Block) -> list[str]:
        chart = block.kind == "chart"
        cells = [] if chart else [cell for row in block.rows for cell in row]
        if block.kind == "table" and block.rows[0][-1] == DETAIL:  # drawn as pages
            cells = [cell for row in block.rows for cell in (*row[:-1], "")] + [DETAIL]
        if block.kind == "metrics":
            cells = [cell for row in block.rows[1:] for cell in row]
        if chart:
            cells = [row[0] for row in block.rows[1:]] + [str(block.props["unit"])]
            names = block.props.get("series") or ()
            if len(names) > 1:  # one alone has no legend: the title and unit say what it is
                cells += [str(name) for name in names]
        own = [block.text, *cells, str(block.props.get("title", ""))]
        return own + [text for child in block.children for text in said(child)]

    wanted: Counter[str] = Counter()
    for topic in brief.topics:
        wanted.update(f"{nb.plain_text(topic.title)} {nb.plain_text(topic.summary)}".split())
    before = ""
    for block in brief.blocks:
        title = str(block.props.get("title", "")) if block.kind == "metrics" else ""
        if title and title == before:  # the title of a run of cards is drawn once
            block = replace(block, props={**block.props, "title": ""})
        before = title
        for text in said(block):
            wanted.update(nb.plain_text(text).split())
    drawn = Counter(word for text in texts for word in text.split())
    solid = "".join("".join(text.split()) for text in texts)
    return tuple(
        sorted(
            word
            for word, count in wanted.items()
            if drawn[word] < count and solid.count(word) < count
        )
    )

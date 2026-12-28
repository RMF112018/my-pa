"""The notebook of a daily report (delivery contract R06): its own pages, the same renderer.

Pure: no I/O. The body is the enriched Markdown of one exact report version, in the layout
codes a Meeting's prep brief uses (`domain.meeting.notebook_enriched`: the grammar, the
tables, the charts and the page breaking are that module's). What differs is a report's:

* **Page 1**: the same note lines and to-do rows as a Meeting's page 1, and up to ten topics
  (a Meeting has nine), each with its page. There is no page 2 of notes and no blank page.
* **Links**: a topic, and every section in the list after the first section, opens its page;
  the PDF outline names every section.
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
from typing import Final, NoReturn

from my_pa.domain.meeting import notebook as nb
from my_pa.domain.meeting import notebook_enriched as coded
from my_pa.domain.meeting.notebook import Font, Line, Link, Measure, Operation, Page, Rect, Text
from my_pa.domain.meeting.notebook_enriched import Block, Brief, ContentHoldError, Topic

__all__ = [
    "MOST_TOPICS",
    "PROFILE",
    "REPORT_TITLE",
    "Banner",
    "ReportNotebook",
    "build_report_notebook",
    "layout_sha256",
    "missing_words",
    "report_file_name",
]

REPORT_TITLE: Final = "TBR Daily Executive Briefing"
#: Names these pages in a READY and a receipt: raise it when this module changes them.
PROFILE: Final = f"tbr-daily-notebook/1+{coded.CODES_VERSION}"
MOST_TOPICS: Final = 10

_X0: Final = nb.LEFT
_WIDTH: Final = nb.RIGHT - nb.LEFT
_GAP: Final = 8.0
#: Page 1's type, largest first: topic, summary, the space under a topic.
_RAIL_SIZES: Final = ((9.5, 8.5, 9.0), (9.0, 8.25, 7.0), (8.5, 8.0, 5.5))
_RAIL_LOWEST: Final = 36.0
_SMALL: Final = 8.0


@dataclass(frozen=True, slots=True)
class Banner:
    """A strip on page 1, and a line on every other page, that qualifies the whole report."""

    left: str
    right: str = ""


@dataclass(frozen=True, slots=True)
class ReportNotebook:
    layout: nb.NotebookLayout
    #: The first and the last page of every block of the body, in the body's order.
    block_pages: tuple[tuple[int, int], ...]
    brief: Brief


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
    def __init__(self, measure: Measure, sections: Sequence[str], pages: Mapping[str, int]) -> None:
        super().__init__(measure)
        self.sections = tuple(sections)
        self.known = pages
        self.links: dict[int, list[Link]] = {}
        self.block_pages: list[tuple[int, int]] = []
        self.last_cards = ""
        self.begun: tuple[int, int] | None = None

    # ---- blocks

    def begin(self, block: Block) -> None:
        self.end()
        second = self.sections[1:2]
        if block.kind == "heading" and block.level == 2 and (block.text,) == second:
            self.contents(self.sections[1:])
        if block.kind != "metrics":
            self.last_cards = ""
        self.begun = (len(self.pages), len(self.ops))

    def end(self) -> None:
        """Notes the pages of the block just laid; page 1 of the notebook is the notes."""
        if self.begun is None:
            return
        page, before = self.begun
        here = len(self.pages[page - 1]) > before
        self.block_pages.append((page + (1 if here else 2), len(self.pages) + 1))
        self.begun = None

    def body(self, block: Block, *, x: float = _X0, bar: bool = False) -> None:
        if block.kind == "text" and block.text.startswith("Source: "):
            self.write(block.text, size=_SMALL, x=x, gray=nb.GRAY, gap=6, bar=bar)
            return
        super().body(block, x=x, bar=bar)

    def contents(self, sections: Sequence[str]) -> None:
        """The other sections and their pages, two to a line, each a link."""
        self.y -= 4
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
        return super().chart_height(block)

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


def _rail(
    topics: Sequence[tuple[Topic, int]], measure: Measure
) -> tuple[list[Operation], list[Link]]:
    """The topics in the largest type they all fit in, each a link; none is ever cut."""
    for title_size, size, gap in _RAIL_SIZES:
        ops: list[Operation] = []
        links: list[Link] = []
        y = 598.0
        for topic, page in topics:
            top = y
            see = f"p. {page}"
            ops.append(Line(nb.RAIL_X, y, nb.RIGHT, y, 0.45, nb.GRAY))
            y -= 2
            title = nb.wrap(
                ((nb.plain_text(topic.title), Font.BOLD),),
                title_size,
                nb.RAIL_WIDTH - measure(see, Font.BOLD, title_size) - 8,
                measure,
            )
            for index, line in enumerate(title):
                y -= title_size + 2.2
                ops.extend(nb._draw_line(line, nb.RAIL_X, y, title_size, nb.INK, measure))
                if index == 0:
                    x = nb.RIGHT - measure(see, Font.BOLD, title_size)
                    ops.append(Text(x, y, see, Font.BOLD, title_size, nb.INK))
            said = ((nb.plain_text(topic.summary), Font.REGULAR),)
            for line in nb.wrap(said, size, nb.RAIL_WIDTH, measure):
                y -= size + 2.3
                ops.extend(nb._draw_line(line, nb.RAIL_X, y, size, nb.INK, measure))
            links.append(Link(nb.RAIL_X, y - 3, nb.RAIL_WIDTH, top - y + 3, page))
            y -= gap
        if y + gap >= _RAIL_LOWEST:
            return ops, links
    _hold("topics_do_not_fit")


def _first_page(
    day: date,
    as_of: str,
    banner: Banner | None,
    topics: Sequence[tuple[Topic, int]],
    total: int,
    measure: Measure,
) -> Page:
    ops: list[Operation] = [
        Text(nb.LEFT, 652.127, REPORT_TITLE, Font.BOLD, 17, nb.INK),
        Text(nb.LEFT, 639.127, f"{_day(day)}  |  {as_of}", Font.REGULAR, 8.4, nb.INK),
    ]
    if banner is None:
        ops.append(Line(nb.LEFT, 627.127, nb.RIGHT, 627.127, 0.67, nb.DARK))
    else:
        ops += [
            Rect(nb.LEFT, 622.627, nb.RIGHT - nb.LEFT, 12, 0.16),
            Text(nb.LEFT + 6, 625.827, banner.left, Font.BOLD, 7.6, 1.0),
            Text(
                nb.RIGHT - 6 - measure(banner.right, Font.REGULAR, 7.6),
                625.827,
                banner.right,
                Font.REGULAR,
                7.6,
                1.0,
            ),
        ]
    # The writing space is a Meeting's page 1, line for line.
    ops += [
        Text(nb.LEFT, 608.127, "Notes", Font.BOLD, 11, nb.INK),
        Text(nb.RAIL_X, 608.127, "Key topics", Font.BOLD, 11, nb.INK),
        Line(278, 619.127, 278, 34.127, 0.45, nb.DARK),
        Line(nb.LEFT, 222.127, 268, 222.127, 0.65, nb.DARK),
        Text(nb.LEFT, 208.127, "My To-Do & Action Items", Font.BOLD, 9.5, nb.INK),
    ]
    for k in range(22):
        ops.append(Line(nb.LEFT, 593.127 - 17 * k, 268, 593.127 - 17 * k, 0.38, nb.LIGHT))
    for k in range(10):
        y = 187.127 - 17 * k
        ops.append(Rect(nb.LEFT, y + 2, 6, 6, nb.DARK, stroke_width=0.5))
        ops.append(Line(35, y, 268, y, 0.38, nb.LIGHT))
    rail, links = _rail(topics, measure)
    ops += rail
    ops += nb._footer("NOTES + KEY TOPICS", 1, total, measure)
    return Page(kind="topics", operations=tuple(ops), links=tuple(links))


def build_report_notebook(
    day: date, body: str, measure: Measure, *, as_of: str, banner: Banner | None = None
) -> ReportNotebook:
    """The notebook of a report's body, or a `ContentHoldError`: there is no third answer."""
    brief = coded.parse_brief(body, most_topics=MOST_TOPICS)
    if brief.title != REPORT_TITLE:
        _hold("title_is_not_the_report")
    if brief.blocks[0].kind != "heading" or brief.blocks[0].level != 2:
        _hold("text_before_the_first_section")
    sections = [
        block.text for block in brief.blocks if block.kind == "heading" and block.level == 2
    ]
    # Laid twice: the list of sections takes the same room whatever the page numbers are.
    known: dict[str, int] = {}
    for _ in range(2):
        laid = _ReportPages(measure, sections, known)
        laid.lay(brief.blocks)
        laid.end()
        before, known = known, {name: at + 2 for name, at in laid.starts.items()}
    if before != known or laid.warnings:
        _hold("layout_did_not_settle")
    details = laid.pages if laid.ops else laid.pages[:-1]
    if not all(details):
        _hold("empty_page")
    total = 1 + len(details)
    if total > coded._MAX_PAGES:
        _hold("too_long")
    pages = [
        Page(
            kind="detail",
            operations=(
                *_head(day, as_of, banner, measure),
                *ops,
                *nb._footer("MY PA  /  DAILY EXECUTIVE BRIEFING", number, total, measure),
            ),
            links=tuple(laid.links.get(number - 1, ())),
        )
        for number, ops in enumerate(details, start=2)
    ]
    topics = [(topic, known[topic.target]) for topic in brief.topics]
    layout = nb.NotebookLayout(
        name=report_file_name(day),
        title=f"{REPORT_TITLE} - {_day(day)}",
        author=nb.AUTHOR,
        subject=f"Daily report notebook {day.isoformat()}",
        pages=(_first_page(day, as_of, banner, topics, total, measure), *pages),
        detail_pages=len(pages),
        section_pages=tuple(known.items()),
        outline=(("Notes and key topics", 1), *known.items()),
    )
    return ReportNotebook(layout, tuple(laid.block_pages), brief)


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

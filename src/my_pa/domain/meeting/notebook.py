"""Meeting notebooks: the layout of one notebook PDF, exactly to the Assembly Spec (WP-RMNB N1).

Pure and deterministic. This module turns a Meeting (title, start, end, zone)
and its prep markdown into a `NotebookLayout`: pages of vector drawing
operations (text at a baseline, lines, rectangles) in PDF points with the
origin at the bottom-left. A rendering adapter
(`infrastructure.meeting_notebooks.render`) draws them; nothing here imports a
PDF library. Text widths come from an injected `Measure` (the renderer's font
metrics), so wrapping, truncation and pagination are computed here and the
renderer only places what it is told.

Every coordinate, size, colour and rule is the "Meeting Notebook Assembly
Spec" (reMarkable Paper Pro portrait, 509.345 x 679.127 pt), cited by section:

* section 4: page size, content edges x 24..465, DejaVu Sans regular/bold only,
  the five greys;
* section 5: the regular page order (page 1 rail, page 2 notes, the Prep
  Detail pages, two blank notes pages);
* section 6: header, footer and the To-Do and Questions block;
* section 7: each page, including the rail (priority, round-robin, the 105
  character cut and the 341.127 pt height budget, skip-and-continue) and the
  detail-page pagination;
* section 8: markdown parsing; source tags leave the rail and keep their readable
  label on the detail pages (MPI-DDEP R02A).

The spec's Author "Grok Bot for RMF" is `my-pa for RMF` here (WP-RMNB N1).

Standup mode (section 9, WP-RMNB N4) is history: no new notebook uses it
(MPI-DDEP R02). It builds only page 1 (pointer "Full prep on
page 2.") and the detail pages, with no Notes / Updates block and footers
counted against the combined total; the merge with the Field Notes is the
renderer's.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.domain.common.citation import (
    FILE_TAG,
    escape_field,
    human_readable,
    shown_file_tags,
    shown_words,
    unescape_field,
    without_plain_citations,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.prep import RUN_FOOTER_START

__all__ = [
    "AUTHOR",
    "BAR",
    "DARK",
    "FIELD_NOTES_MISSING_MARKER",
    "GRAY",
    "INK",
    "LAYOUT_VERSION",
    "LIGHT",
    "NO_PREP_MARKDOWN",
    "OWNER_ZONE",
    "PAGE_HEIGHT",
    "PAGE_WIDTH",
    "TAG_CLOSE",
    "TAG_OPEN",
    "DetailItem",
    "FieldNotesInfo",
    "Font",
    "Line",
    "Measure",
    "NotebookLayout",
    "NotebookMeeting",
    "Page",
    "PrepSection",
    "RailSection",
    "Rect",
    "Text",
    "build_ordinary_notebook",
    "build_regular_notebook",
    "build_standup_prep",
    "date_label",
    "is_weekend",
    "marked_source_tags",
    "notebook_file_name",
    "parse_prep",
    "rail_item_text",
    "rail_sections",
    "readable_source_tags",
    "standup_file_name",
    "strip_source_tags",
    "time_label",
    "without_sources",
]

# --- section 4: the page, the content box, the colours ---------------------------------

PAGE_WIDTH: Final = 509.345
PAGE_HEIGHT: Final = 679.127
LEFT: Final = 24.0
RIGHT: Final = 465.0

INK: Final = 0.0902
GRAY: Final = 0.3373
DARK: Final = 0.3176
LIGHT: Final = 0.7020
BAR: Final = 0.9529

AUTHOR: Final = "my-pa for RMF"
#: The zone whose Saturday and Sunday are without notebooks, wherever a Meeting is.
OWNER_ZONE: Final = "America/New_York"
#: The builder-and-renderer version, part of every notebook's input digest (review
#: round 1, finding 2): bump it whenever a change to this module or to the renderer
#: changes the bytes built from the same inputs, so existing notebooks are rebuilt.
#: MPI-DDEP R02A changed the detail pages and did not bump it on purpose: a delivered
#: notebook is the primary and must not be rebuilt and re-put because of a release.
LAYOUT_VERSION: Final = "rmnb-layout-1"

#: Section 2.4: the exact markdown used when a Meeting has no current prep.
NO_PREP_MARKDOWN: Final = (
    "## Meeting prep\n\nNo meeting prep is available in My PA for this meeting."
)

#: WP-RMNB N4: page 1 of a prep-only standup notebook says the Field Notes are missing.
FIELD_NOTES_MISSING_MARKER: Final = "Field notes not yet published"

ELLIPSIS: Final = "\u2026"
EN_DASH: Final = "\u2013"
EM_DASH: Final = "\u2014"
BULLET: Final = "\u2022"


class Font(StrEnum):
    """The two faces section 4 admits; the renderer maps them to DejaVu Sans."""

    REGULAR = "regular"
    BOLD = "bold"


#: `measure(text, font, size)`: the advance width of `text` in points.
type Measure = Callable[[str, Font, float], float]


# --- the drawing operations ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Text:
    """One run of text whose baseline starts at `(x, y)` (already right-aligned if asked)."""

    x: float
    y: float
    text: str
    font: Font
    size: float
    gray: float


@dataclass(frozen=True, slots=True)
class Line:
    """A stroked straight line."""

    x0: float
    y0: float
    x1: float
    y1: float
    width: float
    gray: float


@dataclass(frozen=True, slots=True)
class Rect:
    """A rectangle at `(x, y)` (bottom-left): filled with no stroke, or stroked with no fill."""

    x: float
    y: float
    width: float
    height: float
    gray: float
    stroke_width: float | None = None  # None: filled, no stroke


type Operation = Text | Line | Rect


@dataclass(frozen=True, slots=True)
class Link:
    """An area of a page, `(x, y)` its bottom-left, that opens another page (1-based)."""

    x: float
    y: float
    width: float
    height: float
    page: int


@dataclass(frozen=True, slots=True)
class Page:
    """One page's operations, in drawing order. `kind` names the page for the checks."""

    kind: str
    operations: tuple[Operation, ...]
    #: Daily report notebooks only; a Meeting's notebook has none.
    links: tuple[Link, ...] = ()


@dataclass(frozen=True, slots=True)
class NotebookLayout:
    """A whole notebook: its pages, PDF metadata and file name (without `.pdf`)."""

    name: str
    title: str
    author: str
    subject: str
    pages: tuple[Page, ...]
    detail_pages: int
    #: A brief with layout codes: what is not drawn as asked, and each section's first page.
    warnings: tuple[str, ...] = ()
    section_pages: tuple[tuple[str, int], ...] = ()
    #: The PDF outline, `(title, page)`; empty for a Meeting's notebook.
    outline: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class NotebookMeeting:
    """What the layout needs of a Meeting (section 2.3)."""

    meeting_id: str
    title: str
    start_at: datetime
    end_at: datetime | None
    timezone_name: str


# --- section 3: naming and metadata --------------------------------------------------

_NAME_FORBIDDEN: Final = re.compile(r'[/\\:*?"<>|]')


def is_weekend(moment: datetime) -> bool:
    """A Saturday or Sunday where the owner is: no notebook is sent then (owner, 2026-12-30)."""
    return _local(moment, OWNER_ZONE).weekday() >= 5


def _local(moment: datetime, zone: str) -> datetime:
    return moment.astimezone(ZoneInfo(zone))


def notebook_file_name(meeting: NotebookMeeting) -> str:
    """`{yyyymmdd}-{hhmm}-{title}` in the Meeting's local zone; only `/ \\ : * ? " < > |` removed.

    Control characters are removed too (they cannot appear in a file name a
    tablet shows), which the spec does not list but never contradicts.
    """
    start = _local(meeting.start_at, meeting.timezone_name)
    title = _NAME_FORBIDDEN.sub("", meeting.title)
    title = "".join(ch for ch in title if unicodedata.category(ch) != "Cc").strip()
    return f"{start:%Y%m%d}-{start:%H%M}-{title}"


def standup_file_name(meeting: NotebookMeeting) -> str:
    """Section 9 / WP-RMNB Q3: the standup notebook is `{yyyymmdd}-tbr-standup`."""
    return f"{_local(meeting.start_at, meeting.timezone_name):%Y%m%d}-tbr-standup"


def _subject(meeting: NotebookMeeting) -> str:
    """The document subject; WP-CITE: the Meeting as its citation, without its id."""
    start = _local(meeting.start_at, meeting.timezone_name)
    cited = human_readable(IdKind.MEETING, {"title": meeting.title, "start_at": meeting.start_at})
    return f"Meeting notebook {start.isoformat()} {cited}"


_ZONE_LABELS: Final = {
    "EST": "ET",
    "EDT": "ET",
    "CST": "CT",
    "CDT": "CT",
    "MST": "MT",
    "MDT": "MT",
    "PST": "PT",
    "PDT": "PT",
}


def _clock(moment: datetime) -> tuple[str, str]:
    """`("9:30", "AM")`: 12-hour, no leading zero."""
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d}", "AM" if moment.hour < 12 else "PM"


def time_label(meeting: NotebookMeeting) -> str:
    """Section 6.1's time string, with an en dash: `9:30-10:00 AM ET`, `11:30 AM-12:30 PM ET`.

    No end time: `9:30 AM ET`.
    """
    start = _local(meeting.start_at, meeting.timezone_name)
    abbreviation = start.tzname() or ""
    zone = _ZONE_LABELS.get(abbreviation, abbreviation)
    begin, begin_half = _clock(start)
    if meeting.end_at is None:
        return f"{begin} {begin_half} {zone}".strip()
    end, end_half = _clock(_local(meeting.end_at, meeting.timezone_name))
    if begin_half == end_half:
        return f"{begin}{EN_DASH}{end} {end_half} {zone}".strip()
    return f"{begin} {begin_half}{EN_DASH}{end} {end_half} {zone}".strip()


def date_label(meeting: NotebookMeeting) -> str:
    """Section 6.1: `Date` + three spaces + `MM/DD/YY` in the Meeting's local zone."""
    return f"Date   {_local(meeting.start_at, meeting.timezone_name):%m/%d/%y}"


# --- section 8.2: source tags ---------------------------------------------------------

#: One record id as it is written in a tag: any issued kind with a digit in its
#: suffix (`task_elevation` is a word), or the looser `cmsg_`/`mtg_` forms.
_KINDS: Final = "|".join(sorted((re.escape(kind.value) for kind in IdKind), key=len, reverse=True))
_TAG_ID: Final = (
    # Atomic: an id that can be read by both parts would double the work with each id of a list.
    rf"(?>(?:cmsg|mtg)_[A-Za-z0-9\u2026]*|(?:{_KINDS})_(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{{8,64}})"
)
#: The blanks before a tag are taken from their start only: a long run of them costs nothing.
#: `[id | label]`, `[id, label]`, `[id; id | label]` or `[id]`; the label may hold `\]`.
_ID_TAG: Final = re.compile(
    rf"(?<![ \t])([ \t]*)\[[ \t]*{_TAG_ID}(?:\s*[,;]\s*{_TAG_ID})*(?![A-Za-z0-9_])"
    r"\s*(?:\\?\||[,;:\u2013\u2014-])?\s*((?:\\.|[^\\\]\n])*)\]"
)
_BRACKETED_TAG: Final = re.compile(r"(?<![ \t])[ \t]*\[(?:notes|PULSE)[^\]\n]*\]")
_EMPTY_TAG: Final = re.compile(r"(?<![ \t])[ \t]*\[(?:notes|PULSE)[\s:]*\]")
#: Section 8.2 says "8 or more hex characters"; my-pa identifiers are
#: `[A-Za-z0-9]{8,64}`, so the bare form admits the whole alphabet (a hex-only
#: pattern would strip a prefix and leave the identifier's tail behind). The
#: other kinds are matched as issued (24 or more hex characters).
_BARE_ID: Final = re.compile(
    rf"(?<![ \t])[ \t]*\b(?:(?:cmsg|mtg)_[A-Za-z0-9]{{8,}}|(?:{_KINDS})_[0-9a-f]{{24,64}})\b"
)
#: `[text](https://...)`: paper shows the text, never the raw address.
_LINK: Final = re.compile(
    r"\[((?:\\.|[^\[\]\\\n])+)\]\(<?[A-Za-z][A-Za-z0-9+.-]*:[^\s)]+"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)"
)


#: Stand in for the brackets of a source tag, so that a tag can be told from the text.
TAG_OPEN: Final = "\ue000"
TAG_CLOSE: Final = "\ue001"


def strip_source_tags(markdown: str) -> str:
    """Section 8.2: drop every source tag, label and all, and every bare id (the rail)."""
    text = FILE_TAG.sub("", _LINK.sub(r"\1", markdown))
    return _BARE_ID.sub("", _BRACKETED_TAG.sub("", _ID_TAG.sub("", text)))


def without_sources(markdown: str) -> str:
    """Page 1: neither a source tag nor a citation written as a plain sentence."""
    return without_plain_citations(strip_source_tags(markdown))


def readable_source_tags(markdown: str) -> str:
    """Section 8.2 for the detail pages: a tag keeps its readable label and loses its id.

    `[cmsg_... | Email from Alice ...]` is `[Email from Alice ...]`, and words of before
    2026-12-31 are said in the new form (`citation.shown_words`); a tag with no
    label, and a bare id, name nothing a reader can use and are dropped.
    """

    def label(match: re.Match[str]) -> str:
        text = _BARE_ID.sub("", match.group(2)).strip()
        if text:
            first = re.search(_TAG_ID, match.group(0))
            assert first is not None  # noqa: S101 - `_ID_TAG` begins with one
            text = escape_field(shown_words(first.group(0), unescape_field(text)))
        return f"{match.group(1)}[{text}]" if text else ""

    text = _EMPTY_TAG.sub("", _ID_TAG.sub(label, _LINK.sub(r"\1", markdown)))
    text = shown_file_tags(text)
    return _BARE_ID.sub("", text)


def marked_source_tags(markdown: str) -> str:
    """As `readable_source_tags`, with every tag in `TAG_OPEN` and `TAG_CLOSE`."""

    def mark(match: re.Match[str]) -> str:
        whole = match.group(0)
        tag = whole.lstrip(" \t")
        gap = whole[: len(whole) - len(tag)]
        shown = readable_source_tags(tag).strip()
        return f"{gap}{TAG_OPEN}{shown[1:-1]}{TAG_CLOSE}" if shown.startswith("[") else ""

    text = _EMPTY_TAG.sub("", _LINK.sub(r"\1", markdown))
    for pattern in (_ID_TAG, FILE_TAG, _BRACKETED_TAG):
        text = pattern.sub(mark, text)
    return _BARE_ID.sub("", text)


# --- section 8.1: parsing ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DetailItem:
    """One parsed line: a `bullet`, a `subheading` or a `paragraph`.

    `level` is the indentation. Only a bullet is drawn with it.
    """

    kind: str
    text: str
    level: int = 0
    #: A blank line stands before it. It is not drawn, and is no difference.
    apart: bool = field(default=False, compare=False)
    #: How many `#` a subheading has. Every subheading is drawn alike.
    depth: int = field(default=0, compare=False)


@dataclass(frozen=True, slots=True)
class PrepSection:
    """One `##` section (`title` None: the untitled content before the first `##`)."""

    title: str | None
    items: tuple[DetailItem, ...]
    #: A `#` line inside the document, above the `##` sections that follow.
    top: bool = field(default=False, compare=False)


HEADING: Final = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_LINE: Final = re.compile(r"^( *)[-*+]\s+(.*)$")


_TABLE_RULE: Final = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_CELL_BREAK: Final = re.compile(r"(?<!\\)\|")
_ESCAPED: Final = re.compile(r"\\([|\[\]])")


def _cells(line: str) -> list[str]:
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip() for cell in _CELL_BREAK.split(row)]


def _is_table(lines: Sequence[str], index: int) -> bool:
    """A header line with its `|---|---|` rule right under it."""
    if index + 1 >= len(lines) or "|" not in lines[index] or "|" not in lines[index + 1]:
        return False
    rule = lines[index + 1]
    return _TABLE_RULE.match(rule) is not None and len(_cells(rule)) == len(_cells(lines[index]))


def _is_row(line: str) -> bool:
    """A line of an open table: a bullet or a heading ends the table, whatever it holds.

    `- | x` is a row whose first cell is a dash, not a bullet.
    """
    bullet = _BULLET_LINE.match(line)
    if bullet is not None and not bullet.group(2).startswith("|"):
        return False
    return "|" in line and HEADING.match(line.strip()) is None


def _table_row(headers: Sequence[str], line: str) -> str:
    """`Header: value; Header: value`: a row that reads on its own; an empty cell is a dash."""
    cells = _cells(line)
    cells += [""] * (len(headers) - len(cells))
    names = [*headers, *[""] * (len(cells) - len(headers))]
    pairs = zip(names, cells, strict=True)
    return "; ".join(
        f"{name}: {cell or EM_DASH}" if name else cell for name, cell in pairs if name or cell
    )


def parse_prep(markdown: str, *, citations: bool = False) -> tuple[PrepSection, ...]:
    """Section 8.1, after section 8.2. Empty sections are kept (the rail drops them).

    `citations` keeps the readable source labels and the Sources section (the
    detail pages); without it both go (the rail). A table row is a bullet naming its columns. The
    document's title (a `#` line before anything else) is not content; a later
    `#` line starts a section like `##`.
    """
    clean = readable_source_tags if citations else without_sources
    lines = clean(markdown.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
    sections: list[PrepSection] = []
    title: str | None = None
    items: list[DetailItem] = []
    headers: list[str] | None = None
    seen = top = apart = False

    def close() -> None:
        if title is not None and title.casefold() == "sources" and not (citations and items):
            return
        if title is not None or items:
            sections.append(PrepSection(title=title, items=tuple(items), top=top))

    def add(kind: str, text: str, level: int = 0, depth: int = 0) -> None:
        text = _ESCAPED.sub(r"\1", text)
        items.append(DetailItem(kind, text, level, apart, depth))

    for index, raw in enumerate(lines):
        if not raw.strip():
            headers = None
            continue
        apart = index > 0 and not lines[index - 1].strip()
        expanded = raw.replace("\t", "  ")
        if headers is not None:
            if index > 0 and _is_table(lines, index - 1):
                continue  # the rule under the header
            if _is_row(expanded):
                add("bullet", _table_row(headers, raw))
                continue
            headers = None
        if _is_table(lines, index):
            headers = _cells(raw)
            seen = True
            if index + 2 >= len(lines) or not _is_row(lines[index + 2]):
                add("paragraph", "; ".join(header for header in headers if header))
            continue
        first, seen = not seen, True
        heading = HEADING.match(expanded.strip())
        if heading is not None:
            level = len(heading.group(1))
            name = heading.group(2).strip()
            if level == 1 and (first or not name):
                continue
            if level <= 2:
                close()
                title, items, top = _ESCAPED.sub(r"\1", name), [], level == 1
            elif name:
                add("subheading", name, depth=level)
            continue
        bullet = _BULLET_LINE.match(expanded)
        if bullet is not None and bullet.group(2).strip():
            add("bullet", bullet.group(2).strip(), len(bullet.group(1)) // 2)
        elif expanded.strip() not in ("-", "*", "+"):  # a bullet that was only a tag
            add("paragraph", expanded.strip(), (len(expanded) - len(expanded.lstrip())) // 2)
    close()
    return tuple(sections)


# --- inline styling (section 7, detail pages, item 4) ------------------------------------

_EMPHASIS: Final = re.compile(r"(?<![*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])")


def _plain(segment: str) -> str:
    """`code` becomes plain text and single `*emphasis*` loses its markers."""
    return _EMPHASIS.sub(r"\1", segment.replace("`", ""))


def inline_runs(text: str) -> tuple[tuple[str, Font], ...]:
    """`**bold**` runs in Bold, everything else Regular; an unpaired `**` stays literal."""
    parts = text.split("**")
    if len(parts) % 2 == 0:  # an odd number of markers: the last one is literal
        parts = [*parts[:-2], parts[-2] + "**" + parts[-1]]
    runs: list[tuple[str, Font]] = []
    for index, part in enumerate(parts):
        plain = _plain(part)
        if plain:
            runs.append((plain, Font.BOLD if index % 2 else Font.REGULAR))
    return tuple(runs)


def plain_text(text: str) -> str:
    """The rail's form of an item: section 7.5d's `**` removed, code and emphasis plain."""
    return "".join(run for run, _ in inline_runs(text))


# --- wrapping ---------------------------------------------------------------------------


type Word = tuple[tuple[str, Font], ...]
type WrappedLine = tuple[tuple[str, Font], ...]


def _words(runs: Sequence[tuple[str, Font]]) -> list[Word]:
    """Split styled runs into words at spaces; a word may mix fonts (`**bold**ly`)."""
    words: list[list[tuple[str, Font]]] = [[]]
    for run, font in runs:
        pieces = run.split(" ")
        for index, piece in enumerate(pieces):
            if index > 0:
                words.append([])
            if piece:
                words[-1].append((piece, font))
    return [tuple(word) for word in words if word]


def _width(pieces: Sequence[tuple[str, Font]], size: float, measure: Measure) -> float:
    return sum(measure(text, font, size) for text, font in pieces)


def _split_word(word: Word, size: float, width: float, measure: Measure) -> list[Word]:
    """A word wider than the line, cut at characters so no piece is wider than `width`."""
    out: list[Word] = []
    current: list[tuple[str, Font]] = []
    used = 0.0
    for text, font in word:
        for char in text:
            advance = measure(char, font, size)
            if current and used + advance > width:
                out.append(tuple(current))
                current, used = [], 0.0
            if current and current[-1][1] is font:
                current[-1] = (current[-1][0] + char, font)
            else:
                current.append((char, font))
            used += advance
    if current:
        out.append(tuple(current))
    return out


def wrap(
    runs: Sequence[tuple[str, Font]], size: float, width: float, measure: Measure
) -> list[WrappedLine]:
    """Word-by-word wrap at `width`, mixing fonts on one line.

    A space is joined to the run before it (`_merge`) and so is drawn, and measured by
    `_draw_line`, in that run's font; the wrap budgets it the same way. Counting every
    space as Regular under-counts a bold line (a Bold space is wider), and a long bold
    line then ran past the right edge and failed the N5 `text_outside_box` check.
    """
    lines: list[WrappedLine] = []
    current: list[tuple[str, Font]] = []
    used = 0.0
    for word in _words(runs):
        pieces = [word]
        if _width(word, size, measure) > width:
            pieces = _split_word(word, size, width, measure)
        for piece in pieces:
            piece_width = _width(piece, size, measure)
            space = measure(" ", current[-1][1], size) if current else 0.0
            if current and used + space + piece_width > width:
                lines.append(_merge(current))
                current, used = [], 0.0
                space = 0.0
            if current:
                current.append((" ", current[-1][1]))
                used += space
            current.extend(piece)
            used += piece_width
    if current:
        lines.append(_merge(current))
    return lines or [()]


def _merge(pieces: Sequence[tuple[str, Font]]) -> WrappedLine:
    """Adjacent pieces of one font as one run (a space joins the run before it)."""
    merged: list[tuple[str, Font]] = []
    for text, font in pieces:
        if merged and (merged[-1][1] is font or text == " "):
            merged[-1] = (merged[-1][0] + text, merged[-1][1])
        else:
            merged.append((text, font))
    return tuple(merged)


def _draw_line(
    line: WrappedLine, x: float, y: float, size: float, gray: float, measure: Measure
) -> list[Text]:
    out: list[Text] = []
    for text, font in line:
        if text.strip():
            out.append(Text(x=x, y=y, text=text, font=font, size=size, gray=gray))
        x += measure(text, font, size)
    return out


def truncate(text: str, font: Font, size: float, width: float, measure: Measure) -> str:
    """`text`, or as much of it as fits in `width` followed by `…`."""
    if measure(text, font, size) <= width:
        return text
    cut = text
    while cut and measure(cut.rstrip() + ELLIPSIS, font, size) > width:
        cut = cut[:-1]
    return cut.rstrip() + ELLIPSIS


# --- section 6: the shared elements ---------------------------------------------------------


def _header(meeting: NotebookMeeting, page_title: str, measure: Measure) -> list[Operation]:
    """Section 6.1."""
    time = time_label(meeting)
    date = date_label(meeting)
    time_width = measure(time, Font.REGULAR, 8.4)
    title_width = RIGHT - time_width - 12 - 105
    return [
        Text(LEFT, 650.127, page_title, Font.BOLD, 17, INK),
        Text(RIGHT - measure(date, Font.REGULAR, 9), 651.127, date, Font.REGULAR, 9, INK),
        Text(LEFT, 635.127, "Meeting / Topic", Font.REGULAR, 7.6, GRAY),
        Text(
            105,
            634.127,
            truncate(meeting.title, Font.BOLD, 9.4, title_width, measure),
            Font.BOLD,
            9.4,
            INK,
        ),
        Text(RIGHT - time_width, 634.127, time, Font.REGULAR, 8.4, INK),
        Line(LEFT, 627.127, RIGHT, 627.127, 0.67, DARK),
    ]


def _footer(left: str, number: int, total: int, measure: Measure) -> list[Operation]:
    """Section 6.2."""
    right = f"{number} / {total}"
    x = RIGHT - measure(right, Font.REGULAR, 7)
    return [
        Line(LEFT, 23.127, RIGHT, 23.127, 0.38, LIGHT),
        Text(LEFT, FOOTER_BASELINE, left, Font.BOLD, 7, GRAY),
        Text(x, FOOTER_BASELINE, right, Font.REGULAR, 7, GRAY),
    ]


def _todo_block(divider_y: float, rule_top: float, head_y: float) -> list[Operation]:
    """Section 6.3."""
    ops: list[Operation] = [
        Line(LEFT, divider_y, RIGHT, divider_y, 0.65, DARK),
        Line(244, divider_y, 244, 34.127, 0.42, DARK),
        Text(LEFT, head_y, "My To-Do & Action Items", Font.BOLD, 9.5, INK),
        Text(251, head_y, "Questions", Font.BOLD, 9.5, INK),
    ]
    for k in range(10):
        y = rule_top - 17 * k
        ops.append(Rect(LEFT, y + 2, 6, 6, DARK, stroke_width=0.5))
        ops.append(Line(35, y, 237, y, 0.38, LIGHT))
        ops.append(Line(251, y, RIGHT, y, 0.38, LIGHT))
    return ops


_PAGE1_TODO: Final = (222.127, 187.127, 208.127)
_PAGE2_TODO: Final = (224.2, 188.8, 210.0)


def _notes_body() -> list[Operation]:
    """Page 2's body (section 7): the Notes label, 23 lines and the To-Do block."""
    ops: list[Operation] = [Text(LEFT, 614.3, "Notes", Font.BOLD, 11, INK)]
    ops.extend(Line(23, 608.5 - 17 * k, RIGHT, 608.5 - 17 * k, 0.38, LIGHT) for k in range(23))
    ops.extend(_todo_block(*_PAGE2_TODO))
    return ops


# --- section 7.5: the rail ------------------------------------------------------------

_RAIL_EXCLUDED: Final = frozenset({"purpose", "gaps", "sources", "project status (pulse)"})
_RAIL_PRIORITY: Final = (
    "questions to raise",
    "decisions to bring back",
    "waiting on me",
    "since last meeting",
    "waiting on others",
    "recent developments",
    "meeting goal",
)
RAIL_TOP: Final = 588.127
RAIL_BOTTOM: Final = 247.0
RAIL_BUDGET: Final = 341.127
RAIL_X: Final = 290.0
RAIL_TEXT_X: Final = 298.0
RAIL_WIDTH: Final = 175.0
RAIL_TEXT_WIDTH: Final = 167.0
RAIL_ITEM_MAX: Final = 105


@dataclass(frozen=True, slots=True)
class RailSection:
    """One rail section as drawn: its heading and the items that fit, each pre-wrapped."""

    title: str
    items: tuple[tuple[str, ...], ...] = field(default_factory=tuple)


def rail_item_text(text: str, limit: int = RAIL_ITEM_MAX) -> str:
    """Section 7.5d: plain text, cut at 105 characters on a word, never inside an open `(`."""
    item = plain_text(text).strip()
    if len(item) <= limit:
        return item
    cut = item[:limit]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    if cut.count("(") > cut.count(")"):
        depth = 0
        for index in range(len(cut) - 1, -1, -1):
            if cut[index] == ")":
                depth += 1
            elif cut[index] == "(":
                if depth == 0:
                    cut = cut[:index]
                    break
                depth -= 1
    return cut.rstrip(" ,;:—-") + ELLIPSIS


def _rank(title: str) -> int:
    key = title.casefold()
    return _RAIL_PRIORITY.index(key) if key in _RAIL_PRIORITY else len(_RAIL_PRIORITY)


def _rail_lines(text: str, measure: Measure) -> tuple[str, ...]:
    lines = wrap(((text, Font.REGULAR),), 8.35, RAIL_TEXT_WIDTH, measure)
    return tuple("".join(piece for piece, _ in line) for line in lines)


def rail_sections(
    sections: Sequence[PrepSection],
    measure: Measure,
    *,
    budget: float = RAIL_BUDGET,
    item_max: int = RAIL_ITEM_MAX,
) -> tuple[RailSection, ...]:
    """Section 7.5a-f: candidates, priority, item cut, round-robin under the budget."""
    candidates = [
        section
        for section in sections
        if section.title is not None and section.title.casefold() not in _RAIL_EXCLUDED
    ]
    # `sorted` is stable: unlisted sections keep their original order after the listed ones.
    ordered = sorted(candidates, key=lambda section: _rank(section.title or ""))
    pools = [
        [
            _rail_lines(rail_item_text(item.text, item_max), measure)
            for item in section.items
            if item.kind in ("bullet", "paragraph")
            and plain_text(item.text).strip()
            # How the prep was made is in the detail; page 1 is for the Meeting.
            and not item.text.startswith(RUN_FOOTER_START)
            # "Options:" without the options says nothing there.
            and not plain_text(item.text).rstrip().endswith(":")
        ]
        for section in ordered
    ]
    chosen: list[list[tuple[str, ...]]] = [[] for _ in ordered]
    used = 0.0
    for round_index in range(max((len(pool) for pool in pools), default=0)):
        for index, pool in enumerate(pools):
            if round_index >= len(pool):
                continue
            lines = pool[round_index]
            cost = len(lines) * 11 + 3 + (0 if chosen[index] else 14 + 12)
            if used + cost > budget:
                continue  # skip it, and keep trying later items
            chosen[index].append(lines)
            used += cost
    return tuple(
        RailSection(title=section.title or "", items=tuple(items))
        for section, items in zip(ordered, chosen, strict=True)
        if items
    )


def _rail_ops(rail: Sequence[RailSection], measure: Measure) -> list[Operation]:
    """Section 7.5g."""
    ops: list[Operation] = []
    y = RAIL_TOP
    for index, section in enumerate(rail):
        if index > 0:
            ops.append(Line(RAIL_X, y + 2, RIGHT, y + 2, 0.38, LIGHT))
            y -= 12
        heading = truncate(section.title, Font.BOLD, 8.55, RAIL_WIDTH, measure)
        ops.append(Text(RAIL_X, y, heading, Font.BOLD, 8.55, INK))
        y -= 14
        for lines in section.items:
            ops.append(Text(RAIL_X, y, BULLET, Font.REGULAR, 7.8, GRAY))
            for line in lines:
                if line.strip():
                    ops.append(Text(RAIL_TEXT_X, y, line, Font.REGULAR, 8.35, INK))
                y -= 11
            y -= 3
    return ops


# --- section 7: page 1 -----------------------------------------------------------------


def _page_one(
    meeting: NotebookMeeting,
    sections: Sequence[PrepSection],
    *,
    pointer: str,
    marker: str | None,
    number: int,
    total: int,
    measure: Measure,
    item_max: int = RAIL_ITEM_MAX,
) -> Page:
    ops = _header(meeting, "Meeting Notes", measure)
    ops.append(Text(LEFT, 610.127, "Notes", Font.BOLD, 11, INK))
    ops.append(Text(RAIL_X, 610.127, "Meeting Prep", Font.BOLD, 11, INK))
    if marker is not None:
        width = measure(marker, Font.REGULAR, 7.4)
        ops.append(Text(268 - width, 610.127, marker, Font.REGULAR, 7.4, GRAY))
    ops.append(Line(278, 621.127, 278, 222.127, 0.45, DARK))
    ops.extend(Line(LEFT, 593.127 - 17 * k, 268, 593.127 - 17 * k, 0.38, LIGHT) for k in range(22))
    ops.extend(_rail_ops(rail_sections(sections, measure, item_max=item_max), measure))
    ops.append(Text(RAIL_X, 232.127, pointer, Font.REGULAR, 7.4, GRAY))
    ops.extend(_todo_block(*_PAGE1_TODO))
    footer_title = truncate(meeting.title.upper(), Font.BOLD, 7, 260, measure)
    ops.extend(_footer(f"NOTES + PREP RAIL  /  {footer_title}", number, total, measure))
    return Page(kind="rail", operations=tuple(ops))


def _page_two(meeting: NotebookMeeting, measure: Measure) -> Page:
    ops = _header(meeting, "Meeting Notes", measure)
    ops.extend(_notes_body())
    return Page(kind="notes", operations=tuple(ops))


def _blank_page() -> Page:
    """Section 7, last two pages."""
    ops: list[Operation] = [
        Text(LEFT, 650.127, "Meeting Notes", Font.BOLD, 17, INK),
        Text(351, 651.127, "Date", Font.REGULAR, 9, INK),
        Line(376.6, 648.3, RIGHT, 648.3, 0.6, LIGHT),
        Text(LEFT, 635.127, "Meeting / Topic", Font.REGULAR, 7.6, GRAY),
        Line(LEFT, 626.8, RIGHT, 626.8, 0.67, DARK),
    ]
    ops.extend(_notes_body())
    return Page(kind="blank", operations=tuple(ops))


# --- section 7: the Prep Detail pages ----------------------------------------------------

DETAIL_TOP: Final = 600.127
DETAIL_BOTTOM: Final = 38.0
#: The baseline of every footer (section 6.2).
FOOTER_BASELINE: Final = 11.127


@dataclass(frozen=True, slots=True)
class _Block:
    """One laid-out detail item: its height and how to draw it with its top at `y`."""

    height: float
    draw: Callable[[float], list[Operation]]
    kind: str
    #: For a too-tall text block: the wrapped lines, so it can be split across pages.
    lines: tuple[WrappedLine, ...] = ()
    x0: float = 0.0


def _text_block(
    lines: list[WrappedLine], x0: float, bullet_x: float | None, measure: Measure
) -> _Block:
    def draw(top: float, lines: Sequence[WrappedLine] = tuple(lines)) -> list[Operation]:
        ops: list[Operation] = []
        if bullet_x is not None:
            ops.append(Text(bullet_x, top - 9, BULLET, Font.REGULAR, 7.8, GRAY))
        for index, line in enumerate(lines):
            ops.extend(_draw_line(line, x0, top - 9 - 11.4 * index, 8.25, INK, measure))
        return ops

    return _Block(
        height=len(lines) * 11.4 + 3,
        draw=draw,
        kind="bullet" if bullet_x is not None else "paragraph",
        lines=tuple(lines),
        x0=x0,
    )


#: The most lines one detail heading is drawn on. A heading block is never split
#: over pages, so the rest of a longer one follows as a (splittable) paragraph.
_MAXHEADING_LINES: Final = 4


def _heading_lines(
    text: str, size: float, x0: float, width: float, measure: Measure
) -> tuple[tuple[str, ...], list[_Block]]:
    """A detail heading in full, never cut: its lines, and the paragraph of any overflow."""
    lines = wrap(((plain_text(text), Font.BOLD),), size, width, measure)
    head = tuple("".join(piece for piece, _ in line) for line in lines[:_MAXHEADING_LINES])
    rest = list(lines[_MAXHEADING_LINES:])
    return head, [_text_block(rest, x0, None, measure)] if rest else []


def _detail_blocks(sections: Sequence[PrepSection], measure: Measure) -> list[_Block]:
    blocks: list[_Block] = []
    for section in sections:
        if section.title is not None:
            bar_lines, more = _heading_lines(section.title, 8.75, 30, RIGHT - 30 - 6, measure)
            extra = 11.4 * (len(bar_lines) - 1)

            def bar(
                top: float, lines: tuple[str, ...] = bar_lines, extra: float = extra
            ) -> list[Operation]:
                return [
                    Rect(LEFT, top - 15 - extra, RIGHT - LEFT, 15 + extra, BAR),
                    *(
                        Text(30, top - 10.7 - 11.4 * index, line, Font.BOLD, 8.75, INK)
                        for index, line in enumerate(lines)
                    ),
                ]

            blocks.append(_Block(height=18 + extra, draw=bar, kind="bar"))
            blocks.extend(more)
        for item in section.items:
            if item.kind == "subheading":
                sub_lines, more = _heading_lines(item.text, 8.25, 28, RIGHT - 28, measure)

                def sub(top: float, lines: tuple[str, ...] = sub_lines) -> list[Operation]:
                    return [
                        Text(28, top - 12.5 - 11.4 * index, line, Font.BOLD, 8.25, INK)
                        for index, line in enumerate(lines)
                    ]

                height = 15.5 + 11.4 * (len(sub_lines) - 1)
                blocks.append(_Block(height=height, draw=sub, kind="subheading"))
                blocks.extend(more)
            elif item.kind == "bullet":
                x0 = 39 + 12 * min(item.level, 8)
                lines = wrap(inline_runs(item.text), 8.25, RIGHT - x0, measure)
                blocks.append(_text_block(lines, x0, x0 - 11, measure))
            else:
                lines = wrap(inline_runs(item.text), 8.25, RIGHT - LEFT, measure)
                blocks.append(_text_block(lines, LEFT, None, measure))
    return blocks


def _paginate(blocks: list[_Block], measure: Measure) -> list[tuple[list[Operation], float]]:
    """Section 7 detail pages, items 2-3: each page's operations and its last item's bottom."""
    pages: list[tuple[list[Operation], float]] = []
    ops: list[Operation] = []
    y = DETAIL_TOP
    first = True

    def new_page() -> None:
        nonlocal ops, y, first
        pages.append((ops, y))
        ops, y, first = [], DETAIL_TOP, True

    index = 0
    while index < len(blocks):
        block = blocks[index]
        gap = 18.0 if block.kind == "bar" and not first else 0.0
        # What must fit with this block: a bar keeps the first item's lines with it
        # (one line of a text block is enough to start it), a sub-heading 22.8 pt.
        follow = 0.0
        if block.kind == "bar" and index + 1 < len(blocks):
            follow = blocks[index + 1].height
        elif block.kind == "subheading":
            follow = 22.8
        need = gap + block.height + follow
        if y - need < DETAIL_BOTTOM and not first:
            new_page()
            continue
        if block.kind in ("bullet", "paragraph") and y - block.height < DETAIL_BOTTOM:
            # Taller than a whole page: draw the lines that fit, carry the rest.
            room = int((y - DETAIL_BOTTOM - 3) // 11.4)
            if room >= 1:
                head = _text_block(
                    list(block.lines[:room]),
                    block.x0,
                    block.x0 - 11 if block.kind == "bullet" else None,
                    measure,
                )
                ops.extend(head.draw(y))
                rest = _text_block(list(block.lines[room:]), block.x0, None, measure)
                blocks[index] = _Block(
                    height=rest.height,
                    draw=rest.draw,
                    kind="paragraph",
                    lines=rest.lines,
                    x0=rest.x0,
                )
                new_page()
                continue
        y -= gap
        ops.extend(block.draw(y))
        y -= block.height
        first = False
        index += 1
    pages.append((ops, y))
    return pages


def _detail_pages(
    sections: Sequence[PrepSection],
    *,
    notes_block: bool,
    first_number: int,
    total: Callable[[int], int],
    measure: Measure,
    meeting: NotebookMeeting,
) -> list[Page]:
    laid = _paginate(_detail_blocks(sections, measure), measure)
    count = len(laid)
    pages: list[Page] = []
    for index, (body, bottom) in enumerate(laid):
        title = "Prep Detail" if index == 0 else "Prep Detail (cont.)"
        ops = _header(meeting, title, measure)
        ops.extend(body)
        if notes_block and index == count - 1:
            top = bottom - 14
            if top > 150:
                ops.append(Text(LEFT, top - 11, "Notes / Updates", Font.BOLD, 9.5, INK))
                rule = top - 33
                while rule > 50:
                    ops.append(Line(LEFT, rule, RIGHT, rule, 0.38, LIGHT))
                    rule -= 17
        ops.extend(_footer("COMPANION  /  MY PA PREP", first_number + index, total(count), measure))
        pages.append(Page(kind="detail", operations=tuple(ops)))
    return pages


# --- the two notebooks ----------------------------------------------------------------


def build_regular_notebook(
    meeting: NotebookMeeting,
    prep_markdown: str | None,
    measure: Measure,
    *,
    marker: str | None = None,
) -> NotebookLayout:
    """Section 5: page 1, page 2, the detail pages, two blank pages (total = 4 + detail).

    `marker` is a short notice above the notes on page 1.
    """
    markdown = NO_PREP_MARKDOWN if prep_markdown is None else prep_markdown
    return build_ordinary_notebook(
        meeting,
        parse_prep(markdown),
        parse_prep(markdown, citations=True),
        measure,
        name=notebook_file_name(meeting),
        marker=marker,
    )


def build_ordinary_notebook(
    meeting: NotebookMeeting,
    rail: Sequence[PrepSection],
    detail: Sequence[PrepSection],
    measure: Measure,
    *,
    name: str,
    pointer: str = "Full prep on page 3.",
    item_max: int = RAIL_ITEM_MAX,
    marker: str | None = None,
) -> NotebookLayout:
    """The ordinary notebook over parsed sections: `rail` on page 1, `detail` in full.

    `item_max`: where an item of the rail is cut. An update has few items, each to be read.
    """
    details = _detail_pages(
        detail,
        notes_block=True,
        first_number=3,
        total=lambda count: 4 + count,
        measure=measure,
        meeting=meeting,
    )
    total = 4 + len(details)
    pages = (
        _page_one(
            meeting,
            rail,
            pointer=pointer,
            marker=marker,
            number=1,
            total=total,
            measure=measure,
            item_max=item_max,
        ),
        _page_two(meeting, measure),
        *details,
        _blank_page(),
        _blank_page(),
    )
    return NotebookLayout(
        name=name,
        title=meeting.title,
        author=AUTHOR,
        subject=_subject(meeting),
        pages=pages,
        detail_pages=len(details),
    )


def build_standup_prep(
    meeting: NotebookMeeting,
    prep_markdown: str | None,
    measure: Measure,
    *,
    original_pages: int,
) -> NotebookLayout:
    """Section 9.2-9.3: page 1 (pointer page 2) and the detail pages, counted against the total.

    `original_pages` is the Field Notes page count (0 when they are missing: the
    prep-only notebook, whose page 1 carries `FIELD_NOTES_MISSING_MARKER`).
    """
    sections = parse_prep(NO_PREP_MARKDOWN if prep_markdown is None else prep_markdown)
    details = _detail_pages(
        sections,
        notes_block=False,
        first_number=2,
        total=lambda count: 1 + count + original_pages,
        measure=measure,
        meeting=meeting,
    )
    total = 1 + len(details) + original_pages
    page_one = _page_one(
        meeting,
        sections,
        pointer="Full prep on page 2.",
        marker=FIELD_NOTES_MISSING_MARKER if original_pages == 0 else None,
        number=1,
        total=total,
        measure=measure,
    )
    return NotebookLayout(
        name=standup_file_name(meeting),
        title=meeting.title,
        author=AUTHOR,
        subject=_subject(meeting),
        pages=(page_one, *details),
        detail_pages=len(details),
    )


@dataclass(frozen=True, slots=True)
class FieldNotesInfo:
    """What the merge needs to know of a Field Notes PDF before it builds."""

    page_count: int
    width: float
    height: float
    #: Its first page already is a "Meeting Notes" prep page (never prepend twice).
    already_prepended: bool

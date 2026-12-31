"""The notebook of a prep brief that carries layout codes (MPI-NCS 1.0).

Pure: no I/O. A coded brief starts with `<!-- notebook:document {"version":"1.0"} -->`,
then its title, a `## Key topics` section and the detail sections; more codes ask for page
breaks, callouts, metrics, charts and repeated table headers. A brief without a code never
gets here (`has_codes`), and its notebook is built as before.

* **Page 1** shows the Key topics alone, down to the footer, each with the page its detail
  starts on. The pages are laid out first, so the number is the real one.
* **Not followed** (`ContentHoldError`): a brief that cannot be laid out faithfully -- a broken
  or unknown code, a topic whose section is not there, topics that do not fit in readable
  type. Nothing is guessed or cut. A hold's text is one of the closed codes below, never the
  brief's own words. The caller then builds `build_uncoded_notebook`: the standard layout of
  the same content, with a line on page 1 that says so. Only a body that is not the one its
  prep run sent gets no notebook at all.
* **Warnings**: the content is all there, but not as asked: a chart that cannot be drawn is
  its table with a line saying so.
* **Checked for the immutable editions** (`check_brief`, MPI-DDEP): there every rule of the
  contract counts, also those that this module can lay out without. There is no other layout.
* Source tags lose their ids in the detail and go from page 1, as in every notebook.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import pairwise
from typing import Any, Final, NoReturn

from my_pa.domain.meeting import notebook as nb
from my_pa.domain.meeting.notebook import Font, Line, Measure, Operation, Page, Rect, Text

__all__ = [
    "CODES_VERSION",
    "CONTRACT",
    "NOT_THE_BRIEF_SENT",
    "STANDARD_LAYOUT_MARKER",
    "ContentHoldError",
    "build_coded_notebook",
    "build_uncoded_notebook",
    "check_brief",
    "has_codes",
    "own_text",
    "parse_brief",
]

#: Part of a coded notebook's input digest: raise it when this module changes the pages.
CODES_VERSION: Final = "ncs-1.0/1"

CONTRACT: Final = "1.0"
_MAX_CODE: Final = 1_000
_MAX_BLOCKS: Final = 2_000
_MAX_COLUMNS: Final = 15
_MAX_TOPICS: Final = 9
_KEY_TOPICS: Final = "Key topics"

#: The one hold with no notebook at all: the content itself is in doubt.
NOT_THE_BRIEF_SENT: Final = "brief_is_not_the_one_sent"
#: On page 1 of a coded brief's notebook in the standard layout.
STANDARD_LAYOUT_MARKER: Final = "Layout codes failed: standard layout shown"

#: Characters that print nothing: one inside a code would make the code print as text.
_HIDDEN: Final = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_OPENING: Final = r"(?:\\?<|&lt;)\s*\\?!\s*-+\s*notebook\s*:"
_ANY_CODE: Final = re.compile(_OPENING, re.IGNORECASE)
#: A code's name outside a code: a marker too damaged to be read as one.
_LEFTOVER: Final = re.compile(
    r"notebook:(?:document|page-break|keep-next|callout|end-callout|metrics|chart|table)\b",
    re.IGNORECASE,
)
#: A code however damaged, in a brief that has codes: a comment to its end mark; with no end
#: mark, what is left of its name and of its settings. Words after those are never taken.
_BROKEN_CODE: Final = re.compile(
    r"(?:(?:\\?<|&lt;)\s{0,4}\\?!\s{0,4}-{1,8}"
    r"|(?:\\?<|&lt;)?\s{0,4}!?\s{0,4}-{1,8}\s{0,4}(?=notebook\s{0,4}:))"
    r"(?:.{0,1500}?--\s{0,4}\\?(?:>|&gt;)"
    r"|\s*(?:[\w:-]+(?=\s*(?:\{|-*$))|n?o?t?e?b?o?o?k?:?"
    r"(?:document|page-break|keep-next|callout|end-callout|metrics|chart|table)?\b)?"
    r"\s*(?:\{(?:\"(?:[^\"\\]|\\.)*(?:\"|\\?$)|[\s:,{}\[\]]|true\b)*)?(?:\s*-+>?$)?)",
    re.IGNORECASE,
)
_TITLE_FIELD: Final = re.compile(r'"(type|title|unit)"\s*:\s*"((?:[^"\\]|\\.)*)(?:"|\\?$)')
_CODE: Final = re.compile(r"<!-- notebook:([a-z-]+)(?: (\{.*\}))? -->")
_HEADING: Final = re.compile(r"(#{1,6})\s+(.*?)(?:\s+#+)?")
_ITEM: Final = re.compile(r"( *)(?:([-*+])|(\d{1,3}[.)]))\s+(.*)")
_RULE_CELL: Final = re.compile(r":?-+:?")
_CELL_BREAK: Final = re.compile(r"(?<!\\)\|")
_ESCAPED: Final = re.compile(r"\\([|\[\]<>*_#`])")
_QUOTE: Final = re.compile(r"^\s*(?:>(?![=\d])\s?)+")
_NUMBER: Final = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)")
_CODE_SPAN: Final = re.compile(r"\\<|`[^`]*`|<(?:https?://|mailto:)[^>\s]*>|<[^<>@\s]+@[^<>\s]+>")
_TAG: Final = re.compile(
    r"<!--|</?(?:a|audio|b|big|blockquote|body|br|button|center|code|dd|del|details|div|dl|dt|em"
    r"|embed|font|form|h[1-6]|head|hr|html|i|iframe|img|input|ins|li|link|mark|meta|object|ol|p"
    r"|pre|s|script|small|span|strong|style|sub|summary|sup|svg|table|tbody|td|th|thead|tr|u|ul"
    r"|video)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)
_RUN_FOOTER: Final = re.compile(
    r"\n\n_Prep run: (?:items not counted|\d+ items, (?:\d+ expected to be discussed"
    r"|number expected to be discussed not known)) \(prep_render_v\d+\)\._\Z"
)


class ContentHoldError(ValueError):
    """This brief gets no notebook; `code` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _hold(code: str) -> NoReturn:
    raise ContentHoldError(code)


@dataclass(frozen=True, slots=True)
class Topic:
    title: str
    summary: str
    target: str


@dataclass(frozen=True, slots=True)
class Block:
    """`heading`, `text`, `item`, `table`, `chart`, `metrics` or `callout`."""

    kind: str
    text: str = ""
    level: int = 0
    marker: str = ""
    props: Mapping[str, Any] = field(default_factory=dict)
    rows: tuple[tuple[str, ...], ...] = ()
    children: tuple[Block, ...] = ()
    #: A heading that starts a page.
    page_break: bool = False
    #: Stays with the block after it.
    keep: bool = False


@dataclass(frozen=True, slots=True)
class Brief:
    topics: tuple[Topic, ...]
    blocks: tuple[Block, ...]
    #: The brief's own title, its one level-1 heading.
    title: str = ""


def has_codes(markdown: str | None) -> bool:
    return markdown is not None and _ANY_CODE.search(_HIDDEN.sub("", markdown)) is not None


def own_text(body: str, brief_sha256: str | None) -> str:
    """The brief without the line the server adds, proved by the digest its prep run kept."""
    if brief_sha256 is None:
        return body
    for text in (body, _RUN_FOOTER.sub("", body)):
        if hashlib.sha256(text.encode("utf-8")).hexdigest() == brief_sha256:
            return text
    _hold(NOT_THE_BRIEF_SENT)


# --- reading -----------------------------------------------------------------------------


def _name(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", _ESCAPED.sub(r"\1", text)).split())


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        _hold("bad_code")
    return out


def _code(line: str) -> tuple[str, dict[str, Any]]:
    match = _CODE.fullmatch(line)
    if match is None or len(line) > _MAX_CODE:
        _hold("bad_code")
    name, raw = match.groups()
    if name in ("page-break", "keep-next", "end-callout"):
        if raw is not None:
            _hold("bad_code")
        return name, {}
    fields = _FIELDS.get(name)
    if fields is None:
        _hold("unknown_code")
    try:
        props = json.loads(raw or "", object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        _hold("bad_code")
    if name == "chart":
        mapped = _CHARTS.get(props.get("type")) if isinstance(props.get("type"), str) else None
        if mapped is None:
            _hold("unknown_code")
        fields = fields | mapped
    if not fields <= set(props) or set(props) - fields - _OPTIONAL.get(name, frozenset()):
        _hold("bad_code")
    for key, value in props.items():
        if key == "repeat_header":
            good = value is True
        elif key == "align":
            good = isinstance(value, dict) and all(
                side in ("left", "right", "center") for side in value.values()
            )
        elif key == "series":
            good = (
                isinstance(value, list)
                and bool(value)
                and all(isinstance(entry, str) and entry.strip() for entry in value)
            )
        else:
            good = isinstance(value, str) and bool(value.strip())
        if not good:
            _hold("bad_code")
    if "title" in props:
        props["title"] = _name(nb.strip_source_tags(props["title"])) or props["title"]
    if props.get("data", "next-table") != "next-table":
        _hold("bad_code")
    if name == "callout" and props["type"] not in _CALLOUTS:
        _hold("unknown_code")
    return name, props


_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "document": frozenset({"version"}),
    "callout": frozenset({"type", "title"}),
    "metrics": frozenset({"title", "data", "label", "value", "unit"}),
    "chart": frozenset({"type", "title", "unit", "data", "category"}),
    "table": frozenset({"repeat_header"}),
}
_OPTIONAL: Final[Mapping[str, frozenset[str]]] = {"table": frozenset({"align"})}
_CHARTS: Final[Mapping[str, frozenset[str]]] = {
    "horizontal-bar": frozenset({"value"}),
    "stacked-bar": frozenset({"series"}),
    "line": frozenset({"series"}),
    "range-bar": frozenset({"low", "high"}),
}
_CALLOUTS: Final = ("decision", "risk", "action", "evidence", "qualification")


def _cells(line: str) -> list[str]:
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [_ESCAPED.sub(r"\1", cell.strip()) for cell in _CELL_BREAK.split(row)]


def _is_table(lines: Sequence[str], at: int) -> bool:
    if at + 1 >= len(lines) or "|" not in lines[at] or "|" not in lines[at + 1]:
        return False
    rule = _cells(lines[at + 1])
    return len(rule) == len(_cells(lines[at])) and all(map(_RULE_CELL.fullmatch, rule))


def _table(lines: Sequence[str], at: int) -> tuple[tuple[tuple[str, ...], ...], int]:
    """The table that starts at `at`, and the line after it. No cell is ever dropped."""
    header = _cells(lines[at])
    if len(header) > _MAX_COLUMNS:
        _hold("table_too_wide")
    rows = [tuple(header)]
    at += 2
    while at < len(lines) and lines[at].strip() and "|" in lines[at]:
        if _HEADING.fullmatch(lines[at].strip()) or lines[at].startswith("<!--"):
            break
        item = _ITEM.fullmatch(lines[at])
        if item is not None and not item.group(4).startswith("|"):
            break
        cells = _cells(lines[at])
        cells += [""] * (len(header) - len(cells))
        last = " | ".join(cells[len(header) - 1 :])
        rows.append((*cells[: len(header) - 1], last))
        at += 1
    return tuple(rows), at


def _body_line(line: str) -> Block:
    item = _ITEM.fullmatch(line)
    if item is not None and item.group(4).strip():
        marker = item.group(3) or nb.BULLET
        text = _ESCAPED.sub(r"\1", item.group(4).strip())
        return Block("item", text, min(len(item.group(1)) // 2, 6), marker)
    return Block("text", _ESCAPED.sub(r"\1", _QUOTE.sub("", line)).strip())


def _checked_lines(body: str) -> list[str]:
    lines: list[str] = []
    on_page_one = False
    for raw in body.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "  ").split("\n"):
        line = raw.rstrip()
        if has_codes(line):
            line = _HIDDEN.sub("", line)
        if line.lstrip().startswith("<!--"):
            lines.append(line.strip())
            continue
        if has_codes(line) or _LEFTOVER.search(_HIDDEN.sub("", line)):
            _hold("bad_code")
        if line.lstrip().startswith(("```", "~~~")) or "![" in line:
            _hold("unsupported_markdown")
        if line.startswith("## "):
            on_page_one = line == f"## {_KEY_TOPICS}"
        # As in every notebook: page 1 has no source tags, and the detail keeps their labels.
        # A tag may hold a `|`, so this comes before the tables are read.
        plain = on_page_one or line.startswith("## ")
        tagless = nb.strip_source_tags(line).strip()
        line = (nb.without_sources if plain else nb.readable_source_tags)(line).rstrip()
        if on_page_one and not line.strip(" .;,") and _is_topic(lines):
            line = tagless  # all that the topic says: a topic without words would cost the notebook
        if line.strip(" >") in ("", "-", "*", "+"):  # an empty quote line, or only a tag
            line = ""
        if _TAG.search(_CODE_SPAN.sub("", line)):
            _hold("html")
        lines.append(line)
    return lines


def _is_topic(lines: Sequence[str]) -> bool:
    """Whether the last line with text is the name of a topic."""
    return next((line for line in reversed(lines) if line.strip()), "").startswith("### ")


def _topics(lines: Sequence[str], at: int, most: int) -> tuple[list[Topic], int]:
    topics: list[Topic] = []
    while at < len(lines):
        line = lines[at].strip()
        if not line:
            at += 1
            continue
        if not line.startswith("### "):
            break
        title, said, target = line[4:].strip(), [], ""
        at += 1
        while at < len(lines) and not target:
            line = lines[at].strip()
            if line.startswith(("<!--", "|")) or _HEADING.fullmatch(line):
                break
            at += 1
            if line.startswith("Detail:"):
                target = _name(line.removeprefix("Detail:"))
            elif line:
                said.append(line)
        summary = _name(" ".join(said))
        if not title or not summary or not target:
            _hold("incomplete_topic")
        topics.append(Topic(_name(title), summary, target))
    if not 1 <= len(topics) <= most:
        _hold("number_of_topics")
    return topics, at


def parse_brief(body: str, *, most_topics: int = _MAX_TOPICS) -> Brief:
    lines = _checked_lines(body)
    filled = [index for index, line in enumerate(lines) if line.strip()]
    if len(filled) < 3:
        _hold("no_key_topics")
    if _code(lines[filled[0]]) != ("document", {"version": CONTRACT}):
        _hold("unknown_version")
    title, key = lines[filled[1]].strip(), lines[filled[2]].strip()
    if not title.startswith("# ") or key != f"## {_KEY_TOPICS}":
        _hold("no_key_topics")
    topics, at = _topics(lines, filled[2] + 1, most_topics)
    blocks: list[Block] = []
    names: set[str] = set()
    page_break = keep = False

    def add(block: Block) -> None:
        nonlocal keep
        if not names:
            _hold("text_before_the_first_section")
        if page_break or len(blocks) >= _MAX_BLOCKS:
            _hold("misplaced_code" if page_break else "too_long")
        blocks.append(block if not keep else _kept(block))
        keep = False

    while at < len(lines):
        line = lines[at]
        if not line.strip():
            at += 1
            continue
        if line.startswith("<!--"):
            name, props = _code(line)
            at += 1
            while at < len(lines) and not lines[at].strip():
                at += 1
            if name == "page-break":
                page_break = True
            elif name == "keep-next":
                keep = True
            elif name == "callout":
                children: list[Block] = []
                while at < len(lines) and not lines[at].startswith("<!--"):
                    if lines[at].strip():
                        if _HEADING.fullmatch(lines[at].strip()) or _is_table(lines, at):
                            _hold("misplaced_code")
                        children.append(_body_line(lines[at]))
                    at += 1
                if at >= len(lines) or _code(lines[at])[0] != "end-callout" or not children:
                    _hold("open_callout")
                at += 1
                add(Block("callout", props=props, children=tuple(children)))
            elif name in ("table", "chart", "metrics"):
                if not _is_table(lines, at):
                    _hold("code_without_its_table")
                rows, at = _table(lines, at)
                add(Block(name, props=props, rows=rows))
            else:
                _hold("misplaced_code")
            continue
        heading = _HEADING.fullmatch(line.strip())
        if heading is not None:
            level, text = len(heading.group(1)), _name(heading.group(2))
            at += 1
            if not text:
                continue
            if level == 1:
                _hold("second_title")
            if level == 2:
                if text in names or text == _KEY_TOPICS:
                    _hold("section_named_twice")
                names.add(text)
            starts, page_break = page_break, False
            add(Block("heading", text, level, page_break=starts))
        elif _is_table(lines, at):
            rows, at = _table(lines, at)
            add(Block("table", rows=rows))
        else:
            add(_body_line(line))
            at += 1
    if page_break or keep:
        _hold("misplaced_code")
    if any(topic.target not in names for topic in topics):
        _hold("topic_without_its_section")
    return Brief(tuple(topics), tuple(blocks), _name(title.removeprefix("# ")))


def _kept(block: Block) -> Block:
    return Block(
        block.kind,
        block.text,
        block.level,
        block.marker,
        block.props,
        block.rows,
        block.children,
        block.page_break,
        keep=True,
    )


# --- every rule of the contract ----------------------------------------------------------

_CONTROL: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
#: What page 1 never has: a source, a date, or a page number that somebody wrote.
_NOT_ON_PAGE_ONE: Final = re.compile(
    r"\[[^\]]+\]|\b(?:source|citation):|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b\d{4}-\d\d-\d\d\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2}\b"
    r"|\b(?:page|pg\.?|p\.)\s*\d+",
    re.IGNORECASE,
)
_MAX_ROWS: Final = 200
_MAX_CELL: Final = 10_000


def check_brief(body: str, title: str) -> Brief:
    """The brief of the Meeting called `title`, by every rule of the contract, or a hold.

    Stricter than `parse_brief`: what that one would lay out in some other way is refused,
    so that whoever wrote the brief corrects it.
    """
    if not body.startswith("<!-- notebook:document ") or _CONTROL.search(body):
        _hold("bad_code")
    brief = parse_brief(body)
    lines = _checked_lines(body)
    at_title = next(index for index, line in enumerate(lines) if line.startswith("# "))
    if _name(lines[at_title][2:]) != _name(nb.strip_source_tags(title)):
        _hold("title_of_another_meeting")
    if len({topic.title for topic in brief.topics}) != len(brief.topics):
        _hold("topic_named_twice")
    on_page_one = False
    for line in body.split("\n"):
        if line.startswith("## "):
            on_page_one = line.strip() == f"## {_KEY_TOPICS}"
        elif on_page_one and not line.startswith("Detail:") and _NOT_ON_PAGE_ONE.search(line):
            _hold("source_date_or_page_on_page_one")
    _even_tables(lines)
    if len(brief.blocks) > _MAX_BLOCKS // 4:
        _hold("too_long")
    for block, after in zip(brief.blocks, (*brief.blocks[1:], None), strict=True):
        if block.kind == "heading":
            if block.level > 4:
                _hold("heading_too_deep")
            if after is None or (after.kind == "heading" and after.level <= block.level):
                _hold("section_without_content")
        if block.rows:
            _checked_table(block)
    return brief


def _even_tables(lines: Sequence[str]) -> None:
    at = 0
    while at < len(lines):
        if not _is_table(lines, at):
            at += 1
            continue
        wide = len(_cells(lines[at]))
        while at < len(lines) and lines[at].startswith("|"):
            if len(_cells(lines[at])) != wide:
                _hold("table_row_of_another_width")
            at += 1
        if at < len(lines) and "|" in lines[at] and not lines[at].startswith("<!--"):
            _hold("table_row_of_another_width")


def _checked_table(block: Block) -> None:
    headers, data = block.rows[0], block.rows[1:]
    if not all(headers) or len(set(headers)) != len(headers):
        _hold("table_headers")
    if not 1 <= len(data) <= _MAX_ROWS or any(len(c) > _MAX_CELL for row in data for c in row):
        _hold("table_size")
    if set(block.props.get("align", ())) - set(headers):
        _hold("table_headers")
    if block.kind == "metrics":
        names = [block.props[key] for key in ("label", "value", "unit")]
        if sorted(names) != sorted(headers) or len(data) > 4 or not all(map(all, data)):
            _hold("metrics_data")
    if block.kind == "chart" and _numbers(block) is None:
        _hold("chart_data")


# --- the detail pages --------------------------------------------------------------------

_X0: Final = nb.LEFT
_WIDTH: Final = nb.RIGHT - nb.LEFT
_TOP: Final = nb.DETAIL_TOP
_BOTTOM: Final = nb.DETAIL_BOTTOM + 4
_ROOM: Final = _TOP - _BOTTOM
#: Kept free above a block that fills a page, so its headings are never alone on one.
_HEADINGS: Final = 84.0
_MAX_PAGES: Final = 500
_BODY: Final = 9.0
_CELL: Final = 8.3
_CELL_LEAD: Final = 11.2
#: A line chart's series, told apart without colour: the drawn and the empty length.
_DASHES: Final = ((1.0, 0.0), (7.0, 3.0), (2.0, 2.5), (14.0, 3.0), (4.0, 7.0))
_SHADES: Final = (0.16, 0.45, 0.65, 0.80, 0.92)
_HEAD_SIZES: Final[Mapping[int, float]] = {2: 13.0, 3: 10.5}
#: The smallest type of a chart's own words. What does not fit is moved or wrapped.
_CHART_TYPE: Final = 7.5
#: Where bars begin, how short their scale may get, and the least room for their values.
_BARS_LEFT: Final = 170.0
_BARS_WIDTH: Final = 100.0
_VALUES_X: Final = 390.0
_NO_CHART: Final = "Chart unavailable; values shown in table"


@dataclass(frozen=True, slots=True)
class _Chart:
    names: tuple[str, ...]
    keys: tuple[str, ...]
    raw: tuple[tuple[str, ...], ...]
    values: tuple[tuple[float, ...], ...]


def _numbers(block: Block) -> _Chart | None:
    """The chart's data, or `None` when the table does not hold what the code says it does."""
    props, headers, data = block.props, block.rows[0], block.rows[1:]
    keys = tuple(props.get("series") or ())
    keys = keys or tuple(props[key] for key in ("value", "low", "high") if key in props)
    wanted = (props["category"], *keys)
    if len(set(wanted)) != len(wanted) or any(headers.count(name) != 1 for name in wanted):
        return None
    names = tuple(row[headers.index(props["category"])] for row in data)
    raw = tuple(tuple(row[headers.index(key)] for key in keys) for row in data)
    if not data or not all(names) or len(set(names)) != len(names):
        return None
    if not all(_NUMBER.fullmatch(cell) and len(cell) <= 24 for row in raw for cell in row):
        return None
    values = tuple(tuple(float(cell) for cell in row) for row in raw)
    kind = props["type"]
    if kind == "stacked-bar" and any(value < 0 for row in values for value in row):
        return None
    if kind == "range-bar" and any(low > high for low, high in values):
        return None
    return _Chart(names, keys, raw, values)


def _shown(kind: str, chart: _Chart) -> list[str]:
    """The value printed beside each bar, in the table's own digits."""
    if kind == "range-bar":
        return [
            raw[0] if low == high else f"{raw[0]} to {raw[1]}"
            for raw, (low, high) in zip(chart.raw, chart.values, strict=True)
        ]
    return [raw[0] if len(raw) == 1 else format(sum(map(Decimal, raw)), "f") for raw in chart.raw]


def _said_number(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def _axis(chart: _Chart) -> tuple[tuple[Decimal, ...], str]:
    """The marks of a line chart's one scale, and what is said of it.

    Round steps around every value. The scale starts at zero unless all values lie so close
    together, far from zero, that their course could not be seen; then it says so.
    """
    values = [Decimal(cell) for row in chart.raw for cell in row]
    low, high = min(values), max(values)
    if low == high:
        low, high = min(low, Decimal(0)), max(high, Decimal(0))
        if low == high:
            high = Decimal(1)
    if (low > 0 and high - low >= high / 4) or low == 0:
        low = Decimal(0)
    elif (high < 0 and high - low >= -low / 4) or high == 0:
        high = Decimal(0)
    rough = (high - low) / 4
    size = Decimal(1).scaleb(rough.adjusted())
    step = next(size * n for n in (1, 2, Decimal("2.5"), 5, 10) if size * n >= rough)
    first = (low / step).to_integral_value(ROUND_FLOOR)
    last = (high / step).to_integral_value(ROUND_CEILING)
    marks = tuple(step * n for n in range(int(first), int(last) + 1))
    ends = f"{_said_number(marks[0])} to {_said_number(marks[-1])}"
    if marks[0] <= 0 <= marks[-1]:
        return marks, f"Scale: {ends}."
    return marks, f"Scale: {ends}. It does not start at zero, so heights are not in proportion."


class _Pages:
    """Lays blocks down the detail pages; `starts` is the page index of each section."""

    def __init__(self, measure: Measure) -> None:
        self.measure = measure
        self.pages: list[list[Operation]] = [[]]
        self.y = _TOP
        self.starts: dict[str, int] = {}
        self.section = ""
        self.warnings: list[str] = []

    @property
    def ops(self) -> list[Operation]:
        return self.pages[-1]

    def turn(self) -> None:
        if self.ops:
            self.pages.append([])
        self.y = _TOP

    def reserve(self, height: float) -> None:
        if self.y - min(height, _ROOM) < _BOTTOM:
            self.turn()

    def lines(
        self, text: str, size: float, width: float, *, bold: bool = False
    ) -> list[nb.WrappedLine]:
        runs = ((nb.plain_text(text), Font.BOLD),) if bold else nb.inline_runs(text)
        return nb.wrap(runs, size, width, self.measure)

    def draw(self, line: nb.WrappedLine, x: float, y: float, size: float, gray: float) -> None:
        self.ops.extend(nb._draw_line(line, x, y, size, gray, self.measure))

    def write(
        self,
        text: str,
        *,
        size: float = _BODY,
        x: float = _X0,
        bold: bool = False,
        gap: float = 4.0,
        gray: float = nb.INK,
        marker: str = "",
        bar: bool = False,
    ) -> None:
        for index, line in enumerate(self.lines(text, size, nb.RIGHT - x, bold=bold)):
            self.reserve(size + 3)
            top = self.y
            self.y -= size + 3
            if marker and index == 0:
                self.ops.append(Text(x - 11, self.y, marker, Font.REGULAR, size - 1, nb.GRAY))
            self.draw(line, x, self.y, size, gray)
            if bar:
                self.ops.append(Line(_X0 + 2, top, _X0 + 2, self.y - gap, 2.3, nb.GRAY))
        self.y -= gap

    def body(self, block: Block, *, x: float = _X0, bar: bool = False) -> None:
        if block.kind == "item":
            marker = "" if block.marker != nb.BULLET else nb.BULLET
            text = block.text if marker else f"{block.marker} {block.text}"
            self.write(text, x=x + 11 + 12 * block.level, marker=marker, gap=3, bar=bar)
        else:
            self.write(block.text, x=x, bar=bar)

    # What a block needs on the page before it is worth starting.
    def start_height(self, block: Block) -> float:
        if block.kind == "heading":
            return self.heading_height(block)
        if block.kind == "callout":
            height = self.callout_height(block)
            return height if height <= _ROOM - _HEADINGS else 4 * (_BODY + 3)
        if block.kind == "metrics":
            return self.metrics_height(self.cards(block))
        if block.kind == "chart":
            table = 0.0
            if self.values_below(block):
                table = self.start_height(Block("table", rows=block.rows))
            return min(self.chart_height(block) + 14 + table, _ROOM - _HEADINGS)
        if block.kind == "table":
            widths = self.widths(block.rows)
            tall = sum(self.row_height(row, widths, bold=True) for row in block.rows[:2]) + 4
            return min(tall, _ROOM - _HEADINGS)
        return 2 * (_BODY + 3)

    # What a report's notebook does its own way (`domain.reports.daily_brief_notebook`).
    def begin(self, block: Block) -> None:
        """Called before each block is laid."""

    def laid_row(self, index: int, top: float) -> None:
        """Called after each row of a table, or each part of a long one, is drawn."""

    def values_below(self, block: Block) -> bool:
        """Whether a drawn chart is followed by its table."""
        return True

    def numbers(self, block: Block) -> _Chart | None:
        return _numbers(block)

    def chart_height(self, block: Block) -> float:
        """A chart's title, legend and plot; its table follows."""
        props = block.props
        title = self.lines(f"{props['title']} ({props['unit']})", 10.5, _WIDTH, bold=True)
        height = 13.5 * len(title) + 4
        series = props.get("series", ())
        if len(series) > 1:
            height += sum(11.3 * len(self.lines(key, _CELL, _WIDTH - 30)) + 1.7 for key in series)
        return height + (178.0 if props["type"] == "line" else 24.0 * (len(block.rows) - 1))

    def cards(self, block: Block) -> list[tuple[list[nb.WrappedLine], list[nb.WrappedLine]]]:
        """Each metric's label and value lines; none when the table does not fit the code."""
        props, headers, data = block.props, block.rows[0], block.rows[1:]
        names = [props[key] for key in ("label", "value", "unit")]
        if sorted(names) != sorted(headers) or not 1 <= len(data) <= 4:
            return []
        width = self.card_width(len(data)) - 16
        cards = []
        for row in data:
            label, value, unit = (row[headers.index(name)] for name in names)
            shown = self.lines(f"{value} {unit}".strip(), 12, width, bold=True)
            cards.append((self.lines(label, _BODY, width), shown))
        return cards

    @staticmethod
    def card_width(count: int) -> float:
        return _WIDTH if count == 1 else (_WIDTH - 10) / 2

    @staticmethod
    def card_heights(
        cards: Sequence[tuple[Sequence[nb.WrappedLine], Sequence[nb.WrappedLine]]],
    ) -> list[float]:
        return [
            max(12.0 * len(a) + 15 * len(b) + 14 for a, b in cards[at : at + 2])
            for at in range(0, len(cards), 2)
        ]

    def metrics_height(
        self, cards: Sequence[tuple[Sequence[nb.WrappedLine], Sequence[nb.WrappedLine]]]
    ) -> float:
        return min(sum(height + 10 for height in self.card_heights(cards)) + 40, _ROOM - _HEADINGS)

    def heading_height(self, block: Block) -> float:
        size = _HEAD_SIZES.get(block.level, _BODY + 0.5)
        return len(self.lines(block.text, size, _WIDTH, bold=True)) * (size + 3) + 10

    def callout_height(self, block: Block) -> float:
        inner = _WIDTH - 21
        lines = sum(len(self.lines(child.text, _BODY, inner)) for child in block.children)
        return 20 + lines * (_BODY + 3) + 4 * len(block.children)

    def lay(self, blocks: Sequence[Block]) -> None:
        for index, block in enumerate(blocks):
            self.begin(block)
            after = blocks[index + 1 :]
            lead_in = block.kind == "text" and re.fullmatch(r"\*\*[^*]+\*\*:?", block.text)
            if block.kind == "heading":
                if block.page_break:
                    self.turn()
                need = self.heading_height(block)
                for following in after:
                    need += self.start_height(following)
                    if following.kind != "heading":
                        break
                self.reserve(need)
                if block.level == 2:
                    self.section = block.text
                if self.y < _TOP:
                    self.y -= 7 if block.level == 2 else 3
                if block.level == 2:
                    self.starts[block.text] = len(self.pages) - 1
                self.write(
                    block.text, size=_HEAD_SIZES.get(block.level, _BODY + 0.5), bold=True, gap=5
                )
                continue
            if (block.keep or lead_in) and after:
                self.reserve(self.start_height(block) + self.start_height(after[0]))
            if block.kind == "table":
                self.table(block.rows, block.props.get("align", {}))
            elif block.kind == "chart":
                self.chart(block)
            elif block.kind == "metrics":
                self.metrics(block)
            elif block.kind == "callout":
                self.callout(block)
            else:
                self.body(block)

    def callout(self, block: Block) -> None:
        self.y -= 3
        height = self.callout_height(block)
        self.reserve(height if height <= _ROOM - _HEADINGS else 4 * (_BODY + 3))
        title = f"{block.props['type'].capitalize()}: {block.props['title']}"
        self.write(title, size=9.5, x=_X0 + 10, bold=True, bar=True)
        for child in block.children:
            self.body(child, x=_X0 + 10, bar=True)
        self.y -= 5

    # ---- tables

    def widths(self, rows: Sequence[Sequence[str]]) -> list[float]:
        """Each column's width: its longest word whole where it can be, then by content."""
        least: list[float] = []
        most: list[float] = []
        for column in zip(*rows, strict=True):
            texts = [nb.plain_text(cell) for cell in column]
            words = [word for text in texts for word in text.split()] or [""]
            least.append(max(self.measure(word, Font.BOLD, _CELL) for word in words) + 10)
            most.append(max(self.measure(text, Font.BOLD, _CELL) for text in texts) + 10)
        # A short column (an owner, a date) stays on one line while there is room for it.
        whole = [high if high <= 90 else low for low, high in zip(least, most, strict=True)]
        if sum(whole) <= 0.8 * _WIDTH:
            least = whole
        if sum(least) > _WIDTH:
            fair = _WIDTH / len(least)
            small = [min(width, fair) for width in least]
            spare = _WIDTH - sum(small)
            over = [width - low for width, low in zip(least, small, strict=True)]
            return [low + spare * more / sum(over) for low, more in zip(small, over, strict=True)]
        room = _WIDTH - sum(least)
        wish = [(high - low) ** 0.5 for low, high in zip(least, most, strict=True)]
        if not sum(wish):
            return [low + room / len(least) for low in least]
        return [low + room * more / sum(wish) for low, more in zip(least, wish, strict=True)]

    def cells(
        self, row: Sequence[str], widths: Sequence[float], *, bold: bool
    ) -> list[list[nb.WrappedLine]]:
        return [
            self.lines(cell, _CELL, width - 9, bold=bold)
            for cell, width in zip(row, widths, strict=True)
        ]

    def row_height(self, row: Sequence[str], widths: Sequence[float], *, bold: bool) -> float:
        return max(map(len, self.cells(row, widths, bold=bold))) * _CELL_LEAD + 8

    def row(
        self,
        cells: Sequence[Sequence[nb.WrappedLine]],
        widths: Sequence[float],
        sides: Sequence[str],
        fill: float | None,
    ) -> None:
        height = max(map(len, cells)) * _CELL_LEAD + 8
        if fill is not None:
            self.ops.append(Rect(_X0, self.y - height, _WIDTH, height, fill))
        x = _X0
        for lines, width, side in zip(cells, widths, sides, strict=True):
            for index, line in enumerate(lines):
                spare = width - 9 - nb._width(line, _CELL, self.measure)
                shift = {"left": 0.0, "center": spare / 2}.get(side, spare)
                self.draw(line, x + 4 + shift, self.y - 11 - _CELL_LEAD * index, _CELL, nb.INK)
            x += width
        self.y -= height
        self.ops.append(Line(_X0, self.y, nb.RIGHT, self.y, 0.35, nb.LIGHT))

    def table(self, rows: Sequence[Sequence[str]], align: Mapping[str, str]) -> None:
        widths = self.widths(rows)
        sides = [align.get(name, "left") for name in rows[0]]
        header = self.cells(rows[0], widths, bold=True)
        head = max(map(len, header)) * _CELL_LEAD + 8
        # A row stays whole; only one that would fill a page goes on over the next.
        most = int((_ROOM - _HEADINGS - head - 8) // _CELL_LEAD)
        if most < 4:
            _hold("table_header_too_tall")
        first = self.row_height(rows[1], widths, bold=False) if rows[1:] else 0.0
        self.reserve(head + min(first, most * _CELL_LEAD + 8))
        self.row(header, widths, sides, 0.89)
        for index, row in enumerate(rows[1:]):
            cells = self.cells(row, widths, bold=False)
            for start in range(0, max(map(len, cells)), most):
                part = [lines[start : start + most] for lines in cells]
                if self.y - max(map(len, part)) * _CELL_LEAD - 8 < _BOTTOM:
                    self.turn()
                    room = _WIDTH - self.measure(" (continued)", Font.BOLD, 9.5)
                    name = nb.truncate(self.section, Font.BOLD, 9.5, room, self.measure)
                    self.write(f"{name} (continued)", size=9.5, bold=True)
                    self.row(header, widths, sides, 0.89)
                top = self.y
                self.row(part, widths, sides, 0.96 if index % 2 else None)
                self.laid_row(index, top)
        self.y -= 8

    # ---- metrics and charts

    def as_table(self, block: Block) -> None:
        self.warnings.append("chart_as_table")
        self.reserve(40 + self.start_height(Block("table", rows=block.rows)))
        unit = f" ({block.props['unit']})" if block.kind == "chart" else ""
        self.write(f"{block.props['title']}{unit}", size=10.5, bold=True)
        self.write(_NO_CHART, size=8.3, gray=nb.GRAY)
        self.table(block.rows, {})

    def metrics(self, block: Block) -> None:
        cards = self.cards(block)
        if not cards:
            self.as_table(block)
            return
        self.reserve(self.metrics_height(cards))
        self.write(block.props["title"], size=10.5, bold=True)
        width = self.card_width(len(cards))
        for at, height in enumerate(self.card_heights(cards)):
            self.reserve(height + 10)
            for index, (label_lines, value_lines) in enumerate(cards[2 * at : 2 * at + 2]):
                x = _X0 + index * (width + 10)
                self.ops.append(Rect(x, self.y - height, width, height, 0.94))
                y = self.y - 13
                for line in label_lines:
                    self.draw(line, x + 8, y, _BODY, nb.GRAY)
                    y -= 12
                for line in value_lines:
                    self.draw(line, x + 8, y - 3, 12, nb.INK)
                    y -= 15
            self.y -= height + 10

    def chart(self, block: Block) -> None:
        kind, chart = block.props["type"], self.numbers(block)
        most = 8 if kind == "line" else 12
        if chart is None or len(chart.names) > most or len(chart.keys) > len(_SHADES):
            self.as_table(block)
            return
        labels = [self.lines(name, _CELL, 136) for name in chart.names]
        shown = _shown(kind, chart)
        if kind == "line":
            fits = self.trend_ends(chart) is not None
        else:
            fits = max(map(len, labels)) <= 2 and self.values_at(shown) is not None
        if not fits:
            self.as_table(block)
            return
        legend = kind != "range-bar" and len(chart.keys) > 1
        if self.chart_height(block) + 20 > _ROOM - _HEADINGS:
            self.as_table(block)
            return
        self.reserve(self.start_height(block))
        title = f"{block.props['title']} ({block.props['unit']})"
        self.write(title, size=10.5, bold=True)
        if legend:
            for index, key in enumerate(chart.keys):
                if kind == "line":
                    self.dashed((_X0, self.y - 7), (_X0 + 24, self.y - 7), index)
                else:
                    self.swatch(_X0, self.y - 9, 9, 8, _SHADES[index])
                self.write(key, size=_CELL, x=_X0 + 30, gap=1.7)
        ends = [value for row in chart.values for value in row]
        if kind == "stacked-bar":
            ends = [sum(row) for row in chart.values]
        low, high = min(ends), max(ends)
        if kind in ("horizontal-bar", "stacked-bar"):
            low, high = min(low, 0.0), max(high, 0.0)
        if low == high:
            pad = max(0.5, abs(low) * 0.1)
            low, high = low - pad, high + pad
        if kind == "line":
            self.trend(chart, block.props["unit"])
        else:
            self.bars(kind, chart, labels, shown, low, high)
        self.y -= 6
        if self.values_below(block):
            self.table(block.rows, dict.fromkeys(chart.keys, "right"))

    def swatch(self, x: float, y: float, width: float, height: float, shade: float) -> None:
        self.ops.append(Rect(x, y, width, height, shade))
        self.ops.append(Rect(x, y, width, height, nb.GRAY, stroke_width=0.4))

    def bars(
        self,
        kind: str,
        chart: _Chart,
        labels: Sequence[Sequence[nb.WrappedLine]],
        shown: Sequence[str],
        low: float,
        high: float,
    ) -> None:
        beside = self.values_at(shown) or _VALUES_X
        left, right = _BARS_LEFT, beside - 10

        def at(value: float) -> float:
            return left + (right - left) * (value - low) / (high - low)

        if kind != "range-bar":
            zero = at(0.0)
            bottom = self.y - 24 * len(chart.names)
            self.ops.append(Line(zero, bottom, zero, self.y, 0.45, nb.GRAY))
        for label, text, row in zip(labels, shown, chart.values, strict=True):
            top = 9.0 if len(label) > 1 else 14.0
            for index, line in enumerate(label):
                self.draw(line, _X0, self.y - top - 10 * index, _CELL, nb.INK)
            base = self.y - 18
            if kind == "range-bar":
                start, end = at(row[0]), at(row[1])
                self.ops.append(Line(start, base + 6, end, base + 6, 2, nb.INK))
                for x in (start, end):
                    self.ops.append(Line(x, base + 1, x, base + 11, 1.2, nb.INK))
            else:
                before = 0.0
                for shade, value in zip(_SHADES, row, strict=False):
                    start, end = sorted((at(before), at(before + value)))
                    if start == end and len(row) > 1:
                        continue
                    if start == end:
                        self.ops.append(Line(start, base, start, base + 11, 1, nb.INK))
                    else:
                        self.swatch(start, base, end - start, 11, shade)
                    before += value
            self.value(text, beside, base)
            self.y -= 24

    def value(self, text: str, beside: float, base: float) -> None:
        told = self.lines(text, _CELL, nb.RIGHT - beside, bold=True)
        for index, line in enumerate(told):
            self.draw(line, beside, base + (8 if len(told) > 1 else 3) - 10 * index, _CELL, nb.INK)

    def values_at(self, shown: Sequence[str]) -> float | None:
        """Where the values beside the bars begin: the bars make room for a long one, which may
        take two lines. `None`: then there is no room for bars."""
        for lines in (1, 2):
            widest = 0.0
            for text in shown:
                parts = [text] if lines == 1 else re.split(r"(?<= to) ", text)
                widest = max(widest, *(self.measure(p, Font.BOLD, _CELL) for p in parts))
            at = min(_VALUES_X, nb.RIGHT - widest - 1)
            if at - 10 - _BARS_LEFT >= _BARS_WIDTH:
                return at
        return None

    def trend_ends(self, chart: _Chart) -> tuple[float, float] | None:
        """The first and the last point's x, or `None` when the labels would not fit."""
        wide = [self.measure(name, Font.REGULAR, _CELL) for name in chart.names]
        if len(chart.keys) == 1:
            values = [self.measure(row[0], Font.BOLD, _CHART_TYPE) for row in chart.raw]
            wide = [max(pair) for pair in zip(wide, values, strict=True)]
        marks = max(
            self.measure(_said_number(m), Font.REGULAR, _CHART_TYPE) for m in _axis(chart)[0]
        )
        left = _X0 + marks + 5 + max(14.0, wide[0] / 2)
        right = nb.RIGHT - max(14.0, wide[-1] / 2)
        if len(wide) == 1:
            if wide[0] > _WIDTH - marks - 33:
                return None
            return (left + right) / 2, (left + right) / 2
        step = (right - left) / (len(wide) - 1)
        if any((a + b) / 2 + 4 > step for a, b in pairwise(wide)):
            return None
        return left, right

    def dashed(self, start: tuple[float, float], end: tuple[float, float], series: int) -> None:
        (x0, y0), (x1, y1) = start, end
        length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        drawn, empty = _DASHES[series]
        if not empty:
            drawn = length
        at = 0.0
        while at < length:
            a, b = at / length, min(at + drawn, length) / length
            self.ops.append(
                Line(
                    x0 + (x1 - x0) * a,
                    y0 + (y1 - y0) * a,
                    x0 + (x1 - x0) * b,
                    y0 + (y1 - y0) * b,
                    1.4,
                    nb.INK,
                )
            )
            at += drawn + empty

    def trend(self, chart: _Chart, unit: str) -> None:
        """Every series over one scale, whose marks are printed. A single one has its values
        at its points too; those of several stand in the table below, which is never left out."""
        left, right = self.trend_ends(chart) or (_X0, nb.RIGHT)
        self.write(unit, size=_CHART_TYPE, gray=nb.GRAY, gap=0)
        base = self.y - 130
        step = (right - left) / max(1, len(chart.names) - 1)
        marks, note = _axis(chart)
        low, high = float(marks[0]), float(marks[-1])
        edge = max(self.measure(_said_number(m), Font.REGULAR, _CHART_TYPE) for m in marks) + _X0
        for mark in marks:
            y = base + 8 + 108 * (float(mark) - low) / (high - low)
            said = _said_number(mark)
            x = edge - self.measure(said, Font.REGULAR, _CHART_TYPE)
            self.ops.append(Text(x, y - 2.6, said, Font.REGULAR, _CHART_TYPE, nb.INK))
            strong = (0.6, nb.GRAY) if mark == 0 else (0.35, nb.LIGHT)
            self.ops.append(Line(edge + 5, y, nb.RIGHT, y, *strong))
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
                    width = self.measure(row[0], Font.BOLD, _CHART_TYPE)
                    self.ops.append(
                        Text(x - width / 2, y + 5, row[0], Font.BOLD, _CHART_TYPE, nb.INK)
                    )
        for index, name in enumerate(chart.names):
            x = left + step * index - self.measure(name, Font.REGULAR, _CELL) / 2
            self.ops.append(Text(x, base - 12, name, Font.REGULAR, _CELL, nb.INK))
        self.y = base - 16
        if len(chart.keys) > 1:
            note = f"{note} The same scale for every series; exact values in the table."
        self.write(note, size=_CHART_TYPE, gray=nb.GRAY, gap=0)


# --- the notebook ------------------------------------------------------------------------

#: Page 1's type, largest first: topic, summary, the space under a topic.
_RAIL_SIZES: Final = ((9.5, 8.5, 9.0), (9.0, 8.25, 7.0), (8.5, 8.0, 6.0))
_RAIL_LOWEST: Final = 36.0


def _rail(topics: Sequence[tuple[Topic, int]], measure: Measure) -> list[Operation]:
    """The Key topics in the largest type they all fit in; none is ever cut."""
    for title_size, size, gap in _RAIL_SIZES:
        ops: list[Operation] = []
        y = 598.0
        for index, (topic, page) in enumerate(topics):
            if index:
                ops.append(Line(nb.RAIL_X, y - 1, nb.RIGHT, y - 1, 0.35, nb.LIGHT))
                y -= gap - 5
            title = nb.wrap(
                ((nb.plain_text(topic.title), Font.BOLD),), title_size, nb.RAIL_WIDTH, measure
            )
            see = f"See\u00a0Page\u00a0{page}"
            said = ((nb.plain_text(topic.summary), Font.REGULAR), (f" {see}", Font.BOLD))
            for line in title:
                y -= title_size + 2.2
                ops.extend(nb._draw_line(line, nb.RAIL_X, y, title_size, nb.INK, measure))
            for line in nb.wrap(said, size, nb.RAIL_WIDTH, measure):
                y -= size + 2.3
                ops.extend(nb._draw_line(line, nb.RAIL_X, y, size, nb.INK, measure))
            y -= 5
        if y + 5 >= _RAIL_LOWEST:
            return ops
    _hold("topics_do_not_fit")


def _first_page(
    meeting: nb.NotebookMeeting,
    topics: Sequence[tuple[Topic, int]],
    total: int,
    measure: Measure,
) -> Page:
    ops = nb._header(meeting, "Meeting Notes", measure)
    ops += [
        Text(nb.LEFT, 610.127, "Notes", Font.BOLD, 11, nb.INK),
        Text(nb.RAIL_X, 610.127, _KEY_TOPICS, Font.BOLD, 11, nb.INK),
        Line(278, 621.127, 278, 34.127, 0.45, nb.DARK),
        Line(nb.LEFT, 222.127, 268, 222.127, 0.65, nb.DARK),
        Text(nb.LEFT, 208.127, "My To-Do & Action Items", Font.BOLD, 9.5, nb.INK),
    ]
    for k in range(22):
        ops.append(Line(nb.LEFT, 593.127 - 17 * k, 268, 593.127 - 17 * k, 0.38, nb.LIGHT))
    for k in range(10):
        y = 187.127 - 17 * k
        ops.append(Rect(nb.LEFT, y + 2, 6, 6, nb.DARK, stroke_width=0.5))
        ops.append(Line(35, y, 268, y, 0.38, nb.LIGHT))
    ops += _rail(topics, measure)
    name = nb.truncate(meeting.title.upper(), Font.BOLD, 7, 260, measure)
    ops += nb._footer(f"NOTES + KEY TOPICS  /  {name}", 1, total, measure)
    return Page(kind="topics", operations=tuple(ops))


def build_coded_notebook(
    meeting: nb.NotebookMeeting, body: str, measure: Measure, *, brief_sha256: str | None
) -> nb.NotebookLayout:
    """The notebook of a coded brief: the same pages in the same order as every other one."""
    brief = parse_brief(own_text(body, brief_sha256))
    laid = _Pages(measure)
    laid.lay(brief.blocks)
    details = [ops for ops in laid.pages if ops]
    total = 4 + len(details)
    if total > _MAX_PAGES:
        _hold("too_long")
    pages: list[Page] = []
    for index, body_ops in enumerate(details):
        title = "Prep Detail" if index == 0 else "Prep Detail (cont.)"
        ops = nb._header(meeting, title, measure) + body_ops
        if index == len(details) - 1 and laid.y > 164:
            ops.append(Text(nb.LEFT, laid.y - 25, "Notes / Updates", Font.BOLD, 9.5, nb.INK))
            rule = laid.y - 47
            while rule > 50:
                ops.append(Line(nb.LEFT, rule, nb.RIGHT, rule, 0.38, nb.LIGHT))
                rule -= 17
        ops += nb._footer("COMPANION  /  MY PA PREP", 3 + index, total, measure)
        pages.append(Page(kind="detail", operations=tuple(ops)))
    topics = [(topic, 3 + laid.starts[topic.target]) for topic in brief.topics]
    return nb.NotebookLayout(
        name=nb.notebook_file_name(meeting),
        title=meeting.title,
        author=nb.AUTHOR,
        subject=nb._subject(meeting),
        pages=(
            _first_page(meeting, topics, total, measure),
            nb._page_two(meeting, measure),
            *pages,
            nb._blank_page(),
            nb._blank_page(),
        ),
        detail_pages=len(pages),
        warnings=tuple(laid.warnings),
        section_pages=tuple((name, 3 + at) for name, at in laid.starts.items()),
    )


# --- the same content in the standard layout ---------------------------------------------


def _said(code: re.Match[str]) -> str:
    """What a removed code said to the reader: its title, as a line of its own."""
    fields = dict(_TITLE_FIELD.findall(code.group(0)))
    title = " ".join(re.sub(r"\\(.)", r"\1", fields.get("title", "")).split())
    if not title:
        return ""
    if fields.get("type", "") in _CALLOUTS:
        title = f"{fields['type'].capitalize()}: {title}"
    elif fields.get("unit") and "type" in fields:
        title = f"{title} ({fields['unit']})"
    return f"\n\n**{title}**\n\n"


def without_codes(body: str) -> str:
    """The brief without its layout codes; every other character stays, and so do titles."""
    lines = []
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        bare = _HIDDEN.sub("", line)
        lines.append(_BROKEN_CODE.sub(_said, bare) if _BROKEN_CODE.search(bare) else line)
    return "\n".join(lines).lstrip("\n")


def build_uncoded_notebook(
    meeting: nb.NotebookMeeting, body: str, measure: Measure, *, brief_sha256: str | None
) -> nb.NotebookLayout:
    """The standard layout of a brief whose codes cannot be followed; page 1 says so."""
    text = without_codes(own_text(body, brief_sha256))
    return nb.build_regular_notebook(meeting, text, measure, marker=STANDARD_LAYOUT_MARKER)

"""One day's structured projection as the daily report's body (delivery contract R06).

Pure and deterministic: the same projection is always the same Markdown, byte for byte, so
the worker can compose it again and prove that a published body is its projection and
nothing else. The synthesis writes the projection (what is said, and which cards and charts
say it); nothing here selects, summarizes, computes or rounds. What cannot be said exactly is
refused (`ProjectionError`), never repaired.

A projection:

```json
{"schema": "tbr-daily-projection/2.0", "operating_date": "2026-12-29",
 "topics": [{"title": "My actions", "summary": "...", "section": "My day"}],
 "sections": [{"title": "My day", "blocks": [...]}]}
```

The four topics (`TOPICS`) and the first two sections (`OPENING`) are fixed: they are the
one or two pages that say who owes what today, and `daily_opening` makes them. A section
begins a page, except one with `continues`.

Its blocks, by `type` (every one may carry `placements`, the stable ids of what it places,
and `item`, the one action it shows):

* `heading` (`text`, `level` 3 or 4), `text` (`text`), `source` (`text`), `list` (`items`);
* `entry` (`title`, `text`, `reference`): a finding, an action or an obligation;
* `table` (`headers`, `rows`, and `right`, the headers of right-aligned columns). A last
  column named `Detail` holds the title of a section or heading, and is drawn as its page;
  `row_items` names, row for row, the action a row shows (or `null`);
* `metrics` (`title`, `items` of `value`, `label`, `basis`), any number of cards;
* `chart` (`kind`, `title`, `unit`, `category`, `series`, `rows` of a name and its decimal
  strings); an unknown value is not zero, so a chart with one is refused: use a table;
* `callout` (`kind`, `title`, `lines`).
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final, NoReturn

from my_pa.domain.common.citation import misworded_email, without_plain_citations
from my_pa.domain.meeting import notebook as nb
from my_pa.domain.reports.daily_brief_notebook import (
    DETAIL,
    OPENING,
    REPORT_TITLE,
    TOPICS,
)

__all__ = [
    "COMPOSER",
    "OWN_WORDING",
    "PROJECTION_SCHEMA",
    "Composed",
    "Item",
    "Placement",
    "ProjectionError",
    "compose",
]

#: Names the text this module makes: raise it when the text changes.
COMPOSER: Final = "tbr-daily-composer/4"
#: Behind an email that the producer worded itself. The report goes out all the same.
OWN_WORDING: Final = "(source wording not checked)"
#: The columns of the action tables that name a source.
_SOURCE_COLUMNS: Final = frozenset({"Evidence", "Latest evidence"})
PROJECTION_SCHEMA: Final = "tbr-daily-projection/2.0"

_CHARTS: Final[Mapping[str, tuple[str, ...]]] = {
    "horizontal-bar": ("value",),
    "stacked-bar": (),
    "line": (),
    "range-bar": ("low", "high"),
}
_CALLOUTS: Final = ("decision", "risk", "action", "evidence", "qualification")
_NUMBER: Final = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?")
#: Bold marks around whole words. `2**3` is not bold, and is refused below.
_BOLD: Final = re.compile(r"(?<!\w)\*\*(?=\S)(.+?)(?<=\S)\*\*(?!\w)")
#: Characters that print nothing, and would hide in a reader's text.
_HIDDEN: Final = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def _own_words(source: str) -> bool:
    """Whether the producer named an email itself. What came from the earlier action list says
    that it did; it has no sender, time and subject to cite, and nobody can put it right."""
    return misworded_email(source) and not source.startswith("Earlier action list, ")


class ProjectionError(ValueError):
    """The projection cannot be said exactly; `code` is closed, `where` names the block."""

    def __init__(self, code: str, where: str) -> None:
        super().__init__(f"{code} at {where}")
        self.code = code
        self.where = where


@dataclass(frozen=True, slots=True)
class Placement:
    """Where one placed item stands: its section, and the body's blocks `first` to `last`."""

    placement: str
    section: str
    first: int
    last: int


@dataclass(frozen=True, slots=True)
class Item:
    """One place that shows an action: a block of the body, or one row of its table."""

    item: str
    block: int
    row: int | None


@dataclass(frozen=True, slots=True)
class Composed:
    body: str
    placements: tuple[Placement, ...]
    #: How many blocks the body has: the notebook must read back as many.
    blocks: int
    #: Every text and number of the projection, as the reader must find it.
    texts: tuple[str, ...]
    items: tuple[Item, ...] = ()
    #: Each source line that names an email in other words than My PA's: where it is and its
    #: words. The producer copies the `citation` that `records.cite` answers, and hands in again.
    own_wording: tuple[tuple[str, str], ...] = ()

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body.encode("utf-8")).hexdigest()


def _without_citations(value: object) -> object:
    """A summary as page 1 reads it back; one that is nothing but a citation stays."""
    if not isinstance(value, str):
        return value
    text = _BOLD.sub(r"\1", _one_line(value))
    while (left := without_plain_citations(text).strip()) != text and left.strip(" .;,"):
        text = left
    return text


def _one_line(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", _HIDDEN.sub("", value)).split())


class _Writer:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.blocks = 0
        self.texts: list[str] = []
        self.where = "projection"
        self.items_shown: list[Item] = []
        self.targets: list[tuple[str, str]] = []
        self.names: list[str] = []
        self.own_wording: list[tuple[str, str]] = []

    def refuse(self, code: str) -> NoReturn:
        raise ProjectionError(code, self.where)

    def fields(self, value: object, needed: Sequence[str], optional: Sequence[str] = ()) -> Any:  # noqa: ANN401
        if not isinstance(value, dict):
            self.refuse("not_an_object")
        if set(needed) - set(value) or set(value) - set(needed) - set(optional):
            self.refuse("wrong_fields")
        return value

    def items(self, value: object) -> list[Any]:
        if not isinstance(value, list) or not value:
            self.refuse("empty_list")
        return value

    def said(self, value: object, *, empty: bool = False) -> str:
        """Reader's text on one line, with nothing in it that Markdown would read.

        Bold marks and characters that print nothing are left out. Any other mark that the
        drawing would eat is refused, not eaten.
        """
        if not isinstance(value, str):
            self.refuse("not_text")
        text = _one_line(value)
        if not text and not empty:
            self.refuse("empty_text")
        if "notebook:" in text.casefold():
            self.refuse("layout_code_in_text")
        if nb.readable_source_tags(text) != text:
            self.refuse("machine_identifier")
        text = _BOLD.sub(r"\1", text)
        escaped = re.sub(r"([|<`*_\[\]])", r"\\\1", text)
        if (
            "\\" in text
            or nb.plain_text(text) != text
            or nb.readable_source_tags(escaped) != escaped
        ):
            self.refuse("markup_in_text")
        if text:
            self.texts.append(text)
        return escaped

    def line(self, value: object) -> str:
        """Text that is a line of its own: a heading or a quote it would begin is escaped."""
        text = self.said(value)
        if re.match(r"[-+*•]( |$)", text.removeprefix("\\")):
            self.refuse("markup_in_text")
        # `3. Item` reads as a list line, which loses nothing.
        return f"\\{text}" if text.startswith(("#", ">")) else text

    def heading_text(self, value: object) -> str:
        """A heading, a title or a name: compared later letter by letter, so it stays plain."""
        text = self.said(value)
        if "\\" in text or nb.strip_source_tags(text) != text or '"' in text or text.endswith("#"):
            self.refuse("name_not_plain")
        return text

    def add(self, *lines: str, blocks: int = 1) -> None:
        self.lines += [*lines, ""]
        self.blocks += blocks

    def paragraph(self, value: object) -> None:
        self.add(self.line(value))

    @staticmethod
    def code(name: str, props: Mapping[str, object] | None = None) -> str:
        said = "" if props is None else " " + json.dumps(props, ensure_ascii=False)
        return f"<!-- notebook:{name}{said} -->"

    def table(
        self, headers: Sequence[str], rows: Sequence[Sequence[str]], right: set[str]
    ) -> list[str]:
        if len(set(headers)) != len(headers) or not 2 <= len(headers) <= 15:
            self.refuse("table_headers")
        if any(len(row) != len(headers) for row in rows):
            self.refuse("table_row_width")

        def line(cells: Sequence[str]) -> str:
            return "| " + " | ".join(cells) + " |"

        rule = ["---:" if name in right else "---" for name in headers]
        return [line(headers), "|" + "|".join(rule) + "|", *map(line, rows)]

    # ---- the blocks

    def block(self, value: object) -> list[str]:
        """Writes one block; the ids of what it places."""
        kind = value.get("type") if isinstance(value, dict) else None
        write = getattr(self, f"_{kind}", None) if kind in _KINDS else None
        if write is None or not isinstance(value, dict):
            self.refuse("unknown_block")
        value = dict(value)
        del value["type"]
        placed, item = value.pop("placements", []), value.pop("item", None)
        if not isinstance(placed, list) or not all(isinstance(p, str) and p for p in placed):
            self.refuse("bad_placements")
        first = self.blocks
        write(value)
        if item is not None:
            if not isinstance(item, str) or not item:
                self.refuse("bad_item")
            self.items_shown += [Item(item, block, None) for block in range(first, self.blocks)]
        return placed

    def _heading(self, value: dict[str, Any]) -> None:
        self.fields(value, ("text", "level"))
        if value["level"] not in (3, 4) or isinstance(value["level"], bool):
            self.refuse("heading_level")
        self.add(f"{'#' * value['level']} {self.headline(value['text'])}")

    def headline(self, value: object) -> str:
        text = self.said(value)
        if text.endswith("#"):  # Markdown reads those as the end of the heading
            self.refuse("name_not_plain")
        self.names.append(text)
        return text

    def _text(self, value: dict[str, Any]) -> None:
        self.paragraph(self.fields(value, ("text",))["text"])

    def source_line(self, value: object) -> None:
        """One `Source: ` line; a reference that already begins with the word keeps its own.

        An email is named in the words of the shared table. One that is not is marked and told
        to the producer, all of them at once; no day's report is lost for its wording."""
        text = self.said(value)
        said = _BOLD.sub(r"\1", _one_line(str(value)))
        if _own_words(said):
            self.own_wording.append((self.where, said))
            text = f"{text} {OWN_WORDING}"
            self.texts[-1] = f"{self.texts[-1]} {OWN_WORDING}"  # as the page is read back
        self.add(text if text.startswith("Source: ") else f"Source: {text}")

    def cell(self, value: object, column: str | None) -> str:
        """One cell of a table. A source in it is judged like a source's own line, and told once:
        the action's own line may already have said it."""
        text = self.said(value, empty=True)
        if not text or column not in _SOURCE_COLUMNS:
            return text
        said = self.texts[-1]
        if not _own_words(said):
            return text
        if not any(f"{told} ".startswith(f"{said} ") for _, told in self.own_wording):
            self.own_wording.append((self.where, said))
        self.texts[-1] = f"{said} {OWN_WORDING}"  # as the page is read back
        return f"{text} {OWN_WORDING}"

    def _source(self, value: dict[str, Any]) -> None:
        self.source_line(self.fields(value, ("text",))["text"])

    def _list(self, value: dict[str, Any]) -> None:
        said = [self.said(item) for item in self.items(self.fields(value, ("items",))["items"])]
        self.add(*(f"- {text}" for text in said), blocks=len(said))

    def _entry(self, value: dict[str, Any]) -> None:
        self.fields(value, ("title", "text"), ("reference",))
        self.add(f"#### {self.headline(value['title'])}")
        self.paragraph(value["text"])
        if value.get("reference"):
            self.source_line(value["reference"])

    def _table(self, value: dict[str, Any]) -> None:
        self.fields(value, ("headers", "rows"), ("right", "row_items"))
        headers = [self.heading_text(name) for name in self.items(value["headers"])]
        named = dict(enumerate(headers))
        rows = [
            [self.cell(cell, named.get(at)) for at, cell in enumerate(self.items(row))]
            for row in self.items(value["rows"])
        ]
        if headers[-1] == DETAIL:
            self.targets += [(row[-1], self.where) for row in rows if row[-1]]
        shown = value.get("row_items", [None] * len(rows))
        if (
            not isinstance(shown, list)
            or len(shown) != len(rows)
            or not all(item is None or (isinstance(item, str) and item) for item in shown)
        ):
            self.refuse("bad_item")
        self.items_shown += [
            Item(item, self.blocks, row) for row, item in enumerate(shown) if item is not None
        ]
        aligned = value.get("right", [])
        if not isinstance(aligned, list) or not all(isinstance(name, str) for name in aligned):
            self.refuse("table_alignment")
        right = set(aligned)
        if right - set(headers):
            self.refuse("table_alignment")
        props: dict[str, object] = {"repeat_header": True}
        if right:
            props["align"] = {name: "right" for name in headers if name in right}
        self.add(self.code("table", props), *self.table(headers, rows, right))

    def _metrics(self, value: dict[str, Any]) -> None:
        self.fields(value, ("title", "items"))
        title, cards = self.heading_text(value["title"]), []
        for item in self.items(value["items"]):
            self.fields(item, ("value", "label"), ("basis",))
            cards.append(
                [
                    self.said(item["value"]),
                    self.said(item["label"]),
                    self.said(item.get("basis", ""), empty=True),
                ]
            )
        props = {
            "title": title,
            "data": "next-table",
            "label": "Measure",
            "value": "Value",
            "unit": "Unit and basis",
        }
        while cards:
            # Three to a row, and never one card alone after them: four stand two by two.
            many = min(len(cards), 3) if len(cards) != 4 else 4
            row, cards = cards[:many], cards[many:]
            self.add(
                self.code("metrics", props),
                *self.table(["Value", "Measure", "Unit and basis"], row, {"Value"}),
            )

    def _chart(self, value: dict[str, Any]) -> None:
        self.fields(value, ("kind", "title", "unit", "category", "series", "rows"))
        if not isinstance(value["kind"], str) or value["kind"] not in _CHARTS:
            self.refuse("unknown_chart")
        series = [self.heading_text(name) for name in self.items(value["series"])]
        category, rows = self.heading_text(value["category"]), []
        for row in self.items(value["rows"]):
            name, *numbers = self.items(row)
            if len(numbers) != len(series) or not all(
                isinstance(number, str) and _NUMBER.fullmatch(number) for number in numbers
            ):
                self.refuse("chart_value")
            if value["kind"] == "range-bar" and _one_amount_two_ways(numbers):
                self.refuse("chart_value")
            rows.append([self.said(name), *numbers])
            self.texts += numbers
        fixed = _CHARTS[value["kind"]]
        if fixed and len(series) != len(fixed):
            self.refuse("chart_series")
        props: dict[str, object] = {
            "type": value["kind"],
            "title": self.heading_text(value["title"]),
            "unit": self.heading_text(value["unit"]),
            "data": "next-table",
            "category": category,
        }
        props |= dict(zip(fixed, series, strict=True)) if fixed else {"series": series}
        self.lines += [self.code("keep-next"), ""]
        self.add(self.code("chart", props), *self.table([category, *series], rows, set(series)))

    def _callout(self, value: dict[str, Any]) -> None:
        self.fields(value, ("kind", "title", "lines"))
        if not isinstance(value["kind"], str) or value["kind"] not in _CALLOUTS:
            self.refuse("unknown_callout")
        props = {"type": value["kind"], "title": self.heading_text(value["title"])}
        lines = [self.line(line) for line in self.items(value["lines"])]
        self.add(
            self.code("callout", props),
            *(part for line in lines for part in (line, "")),
            self.code("end-callout"),
        )


def _one_amount_two_ways(numbers: Sequence[str]) -> bool:
    """`31` to `31.00`: one amount is drawn once, so its two spellings must agree."""
    return len({Decimal(number) for number in numbers}) == 1 and len(set(numbers)) > 1


_KINDS: Final = (
    "heading",
    "text",
    "source",
    "list",
    "entry",
    "table",
    "metrics",
    "chart",
    "callout",
)


def compose(projection: object, *, day: date) -> Composed:
    """The body of `day`'s report, and where each placed item stands in it."""
    out = _Writer()
    out.fields(projection, ("schema", "operating_date", "topics", "sections"))
    if not isinstance(projection, dict):
        out.refuse("wrong_fields")
    if projection["schema"] != PROJECTION_SCHEMA:
        out.refuse("unknown_schema")
    if projection["operating_date"] != day.isoformat():
        out.refuse("another_day")
    topics = out.items(projection["topics"])
    sections = [
        out.fields(section, ("title", "blocks"), ("continues",))
        for section in out.items(projection["sections"])
    ]
    names = [out.heading_text(section["title"]) for section in sections]
    if len(set(names)) != len(names) or "Key topics" in names:
        out.refuse("section_named_twice")
    # The answers come first: no cover, no dashboard and no list of contents before them.
    if tuple(names[:2]) != OPENING or tuple(
        topic.get("title") if isinstance(topic, dict) else None for topic in topics
    ) != tuple(TOPICS):
        out.refuse("not_the_opening")
    if any(topic["section"] != TOPICS[topic["title"]] for topic in topics):
        out.refuse("not_the_opening")
    out.lines += [
        out.code("document", {"version": "1.0"}),
        f"# {REPORT_TITLE}",
        "",
        "## Key topics",
        "",
    ]
    for index, topic in enumerate(topics):
        out.where = f"topics[{index}]"
        out.fields(topic, ("title", "summary", "section"))
        # The page is read back without the citations in it: here they go before, and are no change.
        summary = out.said(_without_citations(topic["summary"]))
        # Page 1 has no source tags at all, so a summary must not look like one.
        if summary.startswith(("Detail:", "#", ">", "|", "-", "+")) or (
            nb.strip_source_tags(summary) != summary
        ):
            out.refuse("name_not_plain")
        out.lines += [
            f"### {out.heading_text(topic['title'])}",
            summary,
            "",
            f"Detail: {topic['section']}",
            "",
        ]
    placements: list[Placement] = []
    seen: set[str] = set()
    for at, (name, section) in enumerate(zip(names, sections, strict=True)):
        out.where = f"sections[{at}]"
        if section.get("continues", False) not in (True, False):
            out.refuse("wrong_fields")
        if not section.get("continues"):
            out.lines += [out.code("page-break")]
        out.names.append(name)
        out.add(f"## {name}")
        for index, block in enumerate(out.items(section["blocks"])):
            out.where = f"sections[{at}].blocks[{index}]"
            first = out.blocks
            for placed in out.block(block):
                if placed in seen:
                    out.refuse("placed_twice")
                seen.add(placed)
                placements.append(Placement(placed, name, first, out.blocks - 1))
    for target, where in out.targets:
        out.where = where
        if out.names.count(target) != 1:
            out.refuse("detail_without_its_heading")
    body = "\n".join(out.lines).rstrip("\n") + "\n"
    return Composed(
        body,
        tuple(placements),
        out.blocks,
        tuple(out.texts),
        tuple(out.items_shown),
        tuple(out.own_wording),
    )

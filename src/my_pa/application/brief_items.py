"""MPI-DDEP 07: what a brief says of tracked items, held to the project's register.

It reads the brief's own Markdown, so layout codes, their absence and their place make no
difference. Every new brief is checked, whoever laid it out, before its prep may be written.

**A line that names a tracked item is made of fixed fields and nothing else.** An item is named
by its id, in any spelling of it, or by the very words of its action. The whole paragraph, list
line, heading or table row then has to be read to its end as such fields, and each has to be
the register's own. What is left over is refused, so an unknown person, another verb or a new
phrase needs no list of its own: it is not one of the fields.

    Order the gate hinge. Owner: Ada Moss. Status: In progress. Due: 01/20/27.
        Source: the project's list of open items.

* **Fields**: the id, the action's words (also after `Action:` or `Question:`), `Owner:`,
  `Status:`, `Due:`, `Source:` and `Overdue`. Any of them may be left out. Between them stand
  `.`, `,`, `;`, `:`, a dash, brackets or "and". `project_item` writes them.
* **No id is written** (the owner, 2026-12-31). One that stands in a text is still read as its item.
* **Unknown** is written: `Owner: Not on record.`, `Due: No due date.`
* **Several items** in one line: `Items: ACC-001, ACC-002.`, or each with its own fields.
* **Below an item** (a list line under it, a section whose heading names it) stand its fields.
* **Another record** that says something else is quoted, never told in other words:
  `Other record: "..." (title, version, place)`, behind a field of the item. The quotation is
  exactly what the reader found at that place.
* **A closed item** may be named with `Status:` alone.
* **Tables**: a row that names an item has only columns for these fields. A table of open items
  shows each one once; without a column of ids each row is found by its words.
* **Counts of items** are the register's own; one that cannot be told is refused.

All other text is free. **This is no reading of meaning**: a sentence that names no item, by id
or by the words of its action, is not known to be about one.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

from my_pa.application.open_items import (
    DAY,
    NO_DATE,
    NOBODY,
    OpenItem,
    OpenItems,
    day_of,
    plain,
    same_due,
    same_field,
    source_words,
    words,
)
from my_pa.domain.meeting.notebook_enriched import has_codes
from my_pa.domain.meeting.prep import MAX_BRIEF_CHARACTERS
from my_pa.domain.meeting.prep_sources import REGISTER_NAME

if TYPE_CHECKING:  # it reaches this module again by way of the hand-over check
    from my_pa.application.joint_research import Evidence, SourceReceipt

__all__ = [
    "ItemCheck",
    "check_items",
    "count_text",
    "names_an_item",
    "project_item",
    "project_row",
]


@dataclass(frozen=True, slots=True)
class ItemCheck:
    """`reasons` is empty when nothing in exactly this brief differs from the register."""

    brief_sha256: str
    reasons: tuple[str, ...]
    #: The register, its sources and the rows that were compared: ids, digests and numbers.
    record: Mapping[str, object] = field(default_factory=dict)


def project_item(
    item: OpenItem, zone: str, *, source: bool = True, fields: Sequence[str] | None = None
) -> str:
    """One item in its fixed form, as a brief may say it. `fields`: only these of it. It is named
    by its words: no reader has to know an id (the owner, 2026-12-31)."""
    shown = ("asks", "owner", "status", "due", *("source",) * source) if fields is None else fields
    said = {
        "owner": f" Owner: {item.owner or 'Not on record'}.",
        "status": f" Status: {item.status}.",
        "due": f" Due: {_shown_due(item, zone) or 'No due date'}.",
        "source": f" Source: {REGISTER_NAME}.",
    }
    return f"{item.asks.rstrip('.')}." + "".join(said[name] for name in shown if name != "asks")


def _shown_due(item: OpenItem, zone: str) -> str | None:
    if item.due is None:
        return None
    if isinstance(item.due, datetime):
        local = item.due.astimezone(ZoneInfo(zone))
        return f"{local:%m/%d/%y} {local.hour % 12 or 12}:{local:%M %p}"
    return f"{item.due:%m/%d/%y}"


def project_row(item: OpenItem, zone: str) -> str:
    """The same item as a row of the table of open items."""
    cells = (
        item.asks, item.owner or "Not stated", item.status,
        _shown_due(item, zone) or "Not stated",
    )  # fmt: skip
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


def count_text(many: int, of: str) -> str:
    """A count of the register's items (`open` or `overdue`)."""
    return f"{many} item{'' if many == 1 else 's'} {'is' if many == 1 else 'are'} {of}."


def names_an_item(text: str, admitted: OpenItems) -> bool:
    """Whether a text names an item of the register, or one of its kind that is not there."""
    return any(_Names(admitted).in_text(plain(text)))


def check_items(
    body: bytes,
    admitted: OpenItems,
    evidence: Evidence,
    zone: str,
    operating_date: date,
    title: str = "",
) -> ItemCheck:
    """`operating_date`: the day, in the Meeting's zone, on which the brief is read. `title`:
    the Meeting's own, which is not the author's to choose."""
    digest = hashlib.sha256(body).hexdigest()
    try:
        text = body.decode()
    except UnicodeDecodeError:
        return ItemCheck(digest, ("brief_not_utf8",))
    if len(text) > MAX_BRIEF_CHARACTERS:
        return ItemCheck(digest, ("brief_too_long",))
    reader = _Reader(admitted, evidence, zone, operating_date, words(title))
    reader.read(list(_units(text)), complete=has_codes(text))
    record = {
        "record": admitted.record_key,
        "record_sha256": admitted.record_sha256,
        "sources": dict(admitted.sources),
        "operating_date": operating_date.isoformat(),
        "shown_once": len(reader.crosswalk),
        "rows": reader.crosswalk,
    }
    return ItemCheck(digest, tuple(dict.fromkeys(reader.faults)), record)


# ----------------------------------------------------------------- the parts of a Markdown text

_HIDDEN: Final = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_ESCAPE: Final = re.compile(r"\\([!-/:-@\[-`{-~])")
_UNICODE: Final = re.compile(r"\\u([0-9a-fA-F]{4})")
_HEADING: Final = re.compile(r" {0,3}(#{1,6})(?:\s+(.*?))?(?:\s+#+)?\s*")
_ITEM: Final = re.compile(r"(\s*)(?:[-*+]|\d{1,9}[.)])\s+(.*)")
_TAG: Final = re.compile(r"<!--.*?-->|</?[A-Za-z][^<>]*>", re.S)
#: A word of Latin letters with one of another alphabet in it that looks the same.
_OTHER: Final = (
    "[\u0391\u0392\u0395-\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7\u0400-\u04ff]"
)
_LOOKALIKE: Final = re.compile(rf"[A-Za-z0-9]-?{_OTHER}|{_OTHER}-?[A-Za-z0-9]")
_BAR: Final = re.compile(r"(?<!\\)\|")
_RULE: Final = re.compile(r"\s*:?-+:?\s*")


@dataclass(frozen=True, slots=True)
class _Unit:
    """`text`, `item`, `heading`, `code` or `table`. A paragraph over several lines is one."""

    number: int
    kind: str
    text: str = ""
    level: int = 0
    rows: tuple[tuple[str, ...], ...] = ()
    #: The code that stands above a table.
    code: Mapping[str, Any] = field(default_factory=dict)


def _clean(text: str) -> str:
    """As a reader sees the letters: no invisible one, no entity, no escape. What stands in a
    tag is put behind the text."""
    text = _UNICODE.sub(lambda found: chr(int(found.group(1), 16)), html.unescape(text))
    text = _HIDDEN.sub("", _ESCAPE.sub(r"\1", text))
    if text.lstrip().startswith("<!--"):
        return text
    within = [tag.strip("<>!-/ ") for tag in _TAG.findall(text)]
    return " ".join([_TAG.sub("", text), *(one for one in within if " " in one)])


def _cells(line: str) -> list[str]:
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [_clean(cell).strip() for cell in _BAR.split(row)]


def _starts_table(lines: Sequence[str], at: int) -> bool:
    if at + 1 >= len(lines) or "|" not in lines[at] or "|" not in lines[at + 1]:
        return False
    rule = _cells(lines[at + 1])
    return len(rule) == len(_cells(lines[at])) and all(map(_RULE.fullmatch, rule))


def _props(line: str) -> Mapping[str, Any]:
    first, last = line.find("{"), line.rfind("}")
    try:
        found = json.loads(line[first : last + 1]) if 0 <= first < last else {}
    except (ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def _units(body: str) -> Iterator[_Unit]:
    lines = [
        re.sub(r"^\s*(?:>\s?)+", "", line)
        for line in body.expandtabs(2).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    at, number, code = 0, 0, ""
    while at < len(lines):
        line = lines[at]
        if not line.strip():
            at += 1
            continue
        number += 1
        if line.lstrip().startswith("<!--"):
            held = [line]
            while "-->" not in held[-1] and at + 1 < len(lines):
                at += 1
                held.append(lines[at])
            at, code = at + 1, " ".join(held)
            yield _Unit(number, "code", _clean(code))
            continue
        if _starts_table(lines, at):
            rows, at = [tuple(_cells(line))], at + 2
            while at < len(lines) and "|" in lines[at]:
                rows.append(tuple(_cells(lines[at])))
                at += 1
            yield _Unit(number, "table", rows=tuple(rows), code=_props(code))
            code = ""
            continue
        code, at = "", at + 1
        heading = _HEADING.fullmatch(line)
        if heading is not None:
            yield _Unit(number, "heading", _clean(heading.group(2) or ""), len(heading.group(1)))
            continue
        item = _ITEM.fullmatch(line)
        kind, level = ("text", 0) if item is None else ("item", len(item.group(1)) + 1)
        if item is None and line[:1] == " ":
            level = len(line) - len(line.lstrip()) + 1
        held = [line if item is None else item.group(2)]
        while (
            not line.startswith("Detail:")
            and at < len(lines)
            and lines[at].strip()
            and not _own_line(lines, at)
        ):
            held.append(lines[at].strip())
            at += 1
        yield _Unit(number, kind, _clean("\n".join(held)), level)


def _own_line(lines: Sequence[str], at: int) -> bool:
    line = lines[at]
    return (
        line.lstrip().startswith(("<!--", "Detail:"))
        or _HEADING.fullmatch(line) is not None
        or _ITEM.fullmatch(line) is not None
        or _starts_table(lines, at)
    )


# --------------------------------------------------------------------------- one item named

_COLUMNS: Final[Mapping[str, frozenset[str]]] = {
    "id": frozenset({"id", "item", "item id"}),
    "asks": frozenset({"action", "question", "action or question"}),
    "owner": frozenset({"owner", "who", "responsible", "responsible party", "assigned to"}),
    "status": frozenset({"status"}),
    "due": frozenset({"due", "due date", "due by", "when"}),
    "source": frozenset({"source"}),
}
#: The columns that a table of open items has.
_WANTED: Final = ("asks", "owner", "status", "due", "source")
#: The columns of one that has no ids: each row is found by its words (`project_row`).
_BY_WORDS: Final = ("asks", "owner", "status", "due")
_BETWEEN: Final = re.compile(r"(?:[\s.,;:()|-]|and\b|&)*")
_LEAD: Final = re.compile(r"(?:detail|items?|open items?|constraints?):")
_LABEL: Final = re.compile(r"(owner|status|due(?: date)?|source|action|question):\s*")
_FIELD: Final = {"due date": "due", "action": "asks", "question": "asks"}
_LATE: Final = re.compile(r"overdue\b")
_QUOTED: Final = re.compile(
    r"\W{0,3}\bother record:\W{0,3}[\"\u201c](.{1,2000}?)[\"\u201d]\s{0,3}"
    # The name of a source can have brackets of its own.
    r"\(((?:[^()]|\([^()]{0,200}\)){0,400})\)",
    re.IGNORECASE | re.S,
)
_MONTHS: Final = {
    name: number
    for number, full in enumerate(
        ("january", "february", "march", "april", "may", "june", "july", "august",
         "september", "october", "november", "december"), 1,
    )
    for name in (full, full[:3])
}  # fmt: skip
_NAMED_DAY: Final = re.compile(
    r"(?<!\w)(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.? (\d{1,2})"
    r"(?:st|nd|rd|th)?(?:,? (\d{4}))?(?!\w)"
)
_ISO_DAY: Final = re.compile(r"\d{4}-\d\d-\d\d(?!\d)")


def _code(text: str) -> str:
    """An id that nobody admitted may be any text: only its digest is told."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _spelling(item_id: str) -> tuple[str, str] | None:
    """How an id with letters may also be written, and how any id of its kind is. Its last
    number may have other zeros, and between its parts may stand something else."""
    runs = re.findall(r"[a-z]+|\d+", plain(item_id))
    if len(runs) < 2 or not runs[0].isalpha() or not runs[-1].isdigit():
        return None
    gap = r"[\s_.#/-]*" if len(runs[0]) > 1 else r"[_#/-]"

    def number(run: str) -> str:  # 0 and O, 1 and l look the same
        return "[0o]*" + str(int(run)).replace("0", "[0o]").replace("1", "[1il]")

    head = gap.join(number(run) if run.isdigit() else r"\s?".join(run) for run in runs[:-1])
    edge = r"(?<![a-z0-9])", r"(?![a-z0-9])"
    return (
        f"{edge[0]}{head}{gap}{number(runs[-1])}{edge[1]}",
        rf"{edge[0]}{head}{gap}\d+[a-z]?{edge[1]}",
    )


class _Names:
    """Finds the items of a register in a text."""

    def __init__(self, admitted: OpenItems) -> None:
        self.items = {item.item_id: item for item in admitted.items}
        ids = [*self.items, *admitted.others]
        self._ways: list[tuple[str, re.Pattern[str]]] = []
        kinds: set[str] = set()
        for name in ids:
            # An id of numbers only ("7.03") is no part of a longer number or of an amount.
            ways = [rf"(?<![\w$.,/-]){re.escape(plain(name))}(?!\w|[/,.-]\w|%)"]
            spelling = _spelling(name)
            if spelling is not None:
                ways.append(spelling[0])
                kinds.add(spelling[1])
            elif re.fullmatch(r"\d+(?:\.\d+)+", name):
                kinds.add(r"(?<=constraint )\d+(?:\.\d+)+(?!\w)")
            self._ways.append((name, re.compile("|".join(ways))))
        for prefix in admitted.prefixes:
            # Of a category without any published item too: its ids are of this register.
            spelling = _spelling(f"{prefix}-1")
            if spelling is not None:
                kinds.add(spelling[1])
        self._kinds = re.compile("|".join(sorted(kinds))) if kinds else None
        self._asks = [
            (item.item_id, re.compile(rf"(?<!\w){tokens}(?!\w)"))
            for item in admitted.items
            # Its words in their order, whatever marks stand between them.
            if (tokens := r"[\W_]*".join(re.findall(r"[^\W\d_]+|\d+", words(item.asks))))
        ]

    def in_text(self, said: str) -> tuple[list[str], list[str]]:
        """The ids of the items that a plain text names, and names of that kind of no item."""
        found, rest = [], said
        for name, way in self._ways:
            if way.search(said):
                found.append(name)
                rest = way.sub(" ", rest)
        found += [name for name, way in self._asks if name not in found and way.search(said)]
        strays = [] if self._kinds is None else self._kinds.findall(rest)
        return found, strays


class _Reader:
    def __init__(
        self, admitted: OpenItems, evidence: Evidence, zone: str, today: date, title: str
    ) -> None:
        self.admitted, self.evidence, self.zone = admitted, evidence, zone
        self.today, self.title = today, title
        self.names = _Names(admitted)
        self.items = self.names.items
        self.counts = _counts(admitted)
        self.counted = self._counted()
        self.days = [day_of(item, zone) for item in admitted.items]
        self.faults: list[str] = []
        self.crosswalk: list[dict[str, object]] = []
        self.shown: Counter[str] = Counter()

    def fault(self, code: str, about: str) -> None:
        self.faults.append(f"{code}:{about}")

    # ---- the whole brief ---------------------------------------------------------------

    def read(self, units: Sequence[_Unit], *, complete: bool) -> None:
        names = {words(unit.text) for unit in units if unit.kind == "heading"}
        sections: list[tuple[int, str | None]] = []  # the headings above, and the item of each
        above: list[tuple[int, str]] = []  # the list lines above that name one
        for unit in units:
            if _LOOKALIKE.search(
                " ".join([unit.text, *(cell for row in unit.rows for cell in row)])
            ):
                self.fault("open_item_letters", f"part-{unit.number}")
        last: str | None = None  # of the text just before
        listed = False
        for unit in units:
            if unit.kind == "heading":
                sections = [one for one in sections if one[0] < unit.level]
                above, last = [], None
                if unit.level == 1 and self.title and words(unit.text) == self.title:
                    continue
                named = self.line(unit, self._under(sections), below=bool(sections))
                if named:
                    # Below several items a field could be of any of them.
                    sections.append((unit.level, named[0] if len(named) == 1 else None))
                continue
            above = [one for one in above if unit.kind != "table" and one[0] < unit.level]
            in_section = bool(sections)
            under = above[-1][1] if above else self._under(sections)
            if unit.kind == "table":
                listed |= self.table(unit, in_section)
                last = None
                continue
            if unit.kind == "code":
                named, strays = self.names.in_text(plain(unit.text))
                if named or strays or (in_section and '"title"' in unit.text):
                    self.fault("open_item_form", named[0] if named else f"part-{unit.number}")
                self.sums(f"part-{unit.number}", plain(str(_props(unit.text).get("title", ""))))
                continue
            target = words(unit.text.removeprefix("Detail:"))
            if target in names and target != words(unit.text) and not self._names_any(target):
                continue  # it says where the detail is
            if under is None and not in_section and _LABEL.match(plain(unit.text)):
                under = last
            named = self.line(unit, under, below=in_section or bool(above))
            last = named[0] if len(named) == 1 else None
            if unit.kind == "item" and last is not None:
                above.append((unit.level, last))
        if listed or complete:
            for name in sorted(self.items.keys() - self.shown.keys()):
                self.fault("open_item_missing", name)
        for name, times in sorted(self.shown.items()):
            if times > 1:
                self.fault("open_item_twice", _code(name))

    @staticmethod
    def _under(sections: Sequence[tuple[int, str | None]]) -> str | None:
        return sections[-1][1] if sections else None

    def _names_any(self, text: str) -> bool:
        return any(self.names.in_text(plain(text)))

    # ---- a paragraph, a list line or a heading -----------------------------------------

    def line(self, unit: _Unit, under: str | None, *, below: bool = False) -> list[str]:
        """Check one text, and say which items it names. `under`: the item that it stands
        below. `below`: it stands below one or several."""
        quotes = _QUOTED.findall(unit.text)
        rest = _QUOTED.sub(" ", unit.text)
        said = plain(rest)
        named, strays = self.names.in_text(said)
        if strays:
            for stray in strays:
                self.fault("open_item_not_in_the_record", _code(stray))
            return named
        if not named and under is None and not below:
            if quotes:
                self.fault("other_record_without_its_item", f"part-{unit.number}")
            self.sums(f"part-{unit.number}", said)
            return []
        fields = self.statement(unit.number, said, named, under)
        for quoted, cited in quotes:
            if not fields:
                self.fault("other_record_without_its_item", f"part-{unit.number}")
            elif not self._was_found(quoted, cited):
                self.fault("other_record_not_found", f"part-{unit.number}")
        return named or ([under] if under is not None else [])

    def _was_found(self, quoted: str, cited: str) -> bool:
        """Whether a source says exactly this at the place that is named."""
        sha = hashlib.sha256(" ".join(quoted.split()).encode()).hexdigest()
        return any(
            sha == found
            and source_words(cited)
            in (source_words(f"{one.title} {one.version} {at}"), source_words(one.cited(at)))
            for one in self.evidence.receipts
            if self._may_be_quoted(one)
            for at, found in one.places
        )

    def _may_be_quoted(self, one: SourceReceipt) -> bool:
        return (
            one.title is not None
            and one.key != self.admitted.record_key
            and one.available_at < self.admitted.cutoff
            and one.authority not in ("superseded", "withdrawn")
        )

    def statement(self, number: int, said: str, named: Sequence[str], under: str | None) -> int:
        """Read the text to its end as fields of items. The number of fields that stood there."""
        at = _BETWEEN.match(said).end()  # type: ignore[union-attr]
        if (lead := _LEAD.match(said, at)) is not None:
            at = lead.end()
        about = under
        heads: list[str] = []  # each item named here, in turn
        fields: Counter[str] = Counter()
        late = False  # "Overdue: ACC-001"
        faults = len(self.faults)
        while (at := _BETWEEN.match(said, at).end()) < len(said):  # type: ignore[union-attr]
            if (found := _LATE.match(said, at)) is not None:
                at = found.end()
                if about is None or said[at : at + 1] == ":":
                    late = True
                else:
                    self._overdue(about)
                    fields[about] += 1
                continue
            if (head := self._head(said, at)) is not None:
                about, at = head
                heads.append(about)
                if late:
                    self._overdue(about)
                continue
            if about is not None and (end := self._asks(said, at, about)) is not None:
                at = end
                continue
            if (label := _LABEL.match(said, at)) is not None and about is not None:
                if set(heads[:-1]) - {about} - fields.keys():
                    break  # of which of them? It is told below
                name = _FIELD.get(label.group(1), label.group(1))
                fields[about] += 1
                end = self._value(name, said, label.end(), about)
                if end is None:
                    self.fault(f"open_item_{name}_differs", about)
                    end = self._next_label(said, label.end())
                at = end
                continue
            other = self._other_asks(said, at)
            if other is not None and about is None:
                about, at = other
                heads.append(about)
                if late:
                    self._overdue(about)
                continue
            if other is not None:
                self.fault("open_item_asks_differs", str(about))
            else:
                self.fault("open_item_form", about or (named[0] if named else f"part-{number}"))
            break
        several = set(heads)
        unread = at < len(said) and len(self.faults) == faults
        if unread or (len(several) > 1 and 0 < len(several & fields.keys()) < len(several)):
            self.fault("open_item_ambiguous", f"part-{number}")
        if len(self.faults) == faults and late and not heads:
            self.fault("open_item_form", f"part-{number}")
        return sum(fields.values())

    def _head(self, said: str, at: int) -> tuple[str, int] | None:
        """The item whose id stands here exactly, and where it ends."""
        found = [
            name
            for name in (*self.items, *self.admitted.others)
            if said.startswith(plain(name), at)
            and re.match(r"(?!\w|[/.,-]\w)", said[at + len(plain(name)) :])
        ]
        return max(((n, at + len(plain(n))) for n in found), key=lambda x: x[1], default=None)

    def _asks(self, said: str, at: int, about: str) -> int | None:
        item = self.items.get(about)
        return None if item is None else _after(said, at, [words(item.asks)])

    def _other_asks(self, said: str, at: int) -> tuple[str, int] | None:
        ends = ((name, self._asks(said, at, name)) for name in self.items)
        return max(((n, e) for n, e in ends if e is not None), key=lambda x: x[1], default=None)

    @staticmethod
    def _next_label(said: str, at: int) -> int:
        found = re.compile(r"(?<!\w)" + _LABEL.pattern).search(said, at)
        return len(said) if found is None else found.start()

    def _value(self, name: str, said: str, at: int, about: str) -> int | None:
        """Where the register's own value for this field ends here; `None`: another stands."""
        item = self.items.get(about)
        if item is None:
            closed = self.admitted.others[about]
            return _after(said, at, [words(closed)]) if name == "status" else None
        if name == "asks":
            return _after(said, at, [words(item.asks)])
        if name == "owner":
            return _after(said, at, NOBODY if item.owner is None else [words(item.owner)])
        if name == "status":
            return _after(said, at, [words(item.status)])
        if name == "due":
            return self._due(said, at, item)
        if (end := _after(said, at, [words(REGISTER_NAME)])) is not None:
            return end
        wanted = source_words(f"{item.source_title} {item.source_version} {item.locator}")
        for word in wanted:
            found = re.compile(rf"\W*{re.escape(word)}(?!\w)").match(said, at)
            if found is None:
                return None
            at = found.end()
        return at

    def _due(self, said: str, at: int, item: OpenItem) -> int | None:
        if item.due is None:
            return _after(said, at, NO_DATE)
        for pattern in (DAY, _ISO_DAY):
            found = pattern.match(said, at)
            if found is not None and same_due(found.group(0), item.due, self.zone):
                return found.end()
        found = _NAMED_DAY.match(said, at)
        if found is None or found.group(3) is None or isinstance(item.due, datetime):
            return None
        day = (int(found.group(3)), _MONTHS[found.group(1)], int(found.group(2)))
        return found.end() if day == (item.due.year, item.due.month, item.due.day) else None

    def _overdue(self, about: str) -> None:
        item = self.items.get(about)
        day = None if item is None else day_of(item, self.zone)
        if day is None or day >= self.today:
            self.fault("open_item_due_differs", about)

    # ---- a table -----------------------------------------------------------------------

    def table(self, unit: _Unit, in_section: bool) -> bool:
        """Check it, and say whether it is a table of open items."""
        header = [words(cell) for cell in unit.rows[0]]
        columns = [next((f for f, n in _COLUMNS.items() if name in n), None) for name in header]
        if self._names_any(" | ".join(unit.rows[0])):
            self.fault("open_item_form", f"part-{unit.number}")
            return False
        if columns[0] == "id" and {"owner", "status"} <= set(columns):
            self._item_table(unit, columns)
            return True
        if columns == list(_BY_WORDS):
            self._item_table(unit, columns)
            return True
        for row in unit.rows[1:]:
            self._row(unit, columns, row, in_section)
        if unit.code:
            self._drawn(unit)
        return False

    def _item_table(self, unit: _Unit, columns: Sequence[str | None]) -> None:
        by_words = columns[0] == "asks"
        for name in _BY_WORDS if by_words else _WANTED:
            if columns.count(name) != 1:
                self.fault("open_item_column_missing", name)
        if None in columns or (not by_words and columns.count("id") != 1):
            self.fault("open_item_column_not_known", f"part-{unit.number}")
        for row in unit.rows[1:]:
            item = self._by_words(row) if by_words else self.items.get(row[0])
            self.shown[row[0] if item is None else item.item_id] += 1
            if item is None:
                self.fault("open_item_not_in_the_record", _code(row[0]))
                continue
            before = len(self.faults)
            known = [n for n, name in enumerate(columns) if name not in (None, "id")]
            self._fields(
                item,
                [columns[n] for n in known],
                [row[n] if n < len(row) else "" for n in known],
            )
            if len(row) > len(columns):
                self.fault("open_item_column_not_known", item.item_id)
            self.crosswalk.append(
                {
                    "item_id": item.item_id,
                    "row_sha256": hashlib.sha256("\x1f".join(row).encode()).hexdigest(),
                    "source": f"{item.source_id}@{item.source_version}",
                    "locator": item.locator,
                    "owner_known": item.owner is not None,
                    "due_known": item.due is not None,
                    "agrees": len(self.faults) == before,
                }
            )

    def _by_words(self, row: Sequence[str]) -> OpenItem | None:
        """The item that this row has the words of. Several can have the same: then the one that
        was not shown yet and has the row's other values, too."""
        found = [one for one in self.items.values() if same_field("asks", row[0], one, self.zone)]

        def fits(one: OpenItem) -> tuple[bool, bool]:
            cells = zip(_BY_WORDS, row, strict=False)
            agrees = all(same_field(name, cell, one, self.zone) for name, cell in cells)
            return agrees and not self.shown[one.item_id], agrees

        return max(found, key=fits, default=None)

    def _row(
        self, unit: _Unit, columns: Sequence[str | None], row: Sequence[str], in_section: bool
    ) -> None:
        said = plain(" | ".join(row))
        named, strays = self.names.in_text(said)
        for stray in strays:
            self.fault("open_item_not_in_the_record", _code(stray))
        if len(named) > 1:
            self.fault("open_item_ambiguous", f"part-{unit.number}")
        elif named and named[0] not in self.items:
            self.fault("open_item_form", named[0])
        elif named:
            self._fields(self.items[named[0]], columns, row)
        elif in_section:
            self.fault("open_item_form", f"part-{unit.number}")
        elif not strays:
            for cell in row:
                self.sums(f"part-{unit.number}", plain(cell))

    def _fields(self, item: OpenItem, columns: Sequence[str | None], row: Sequence[str]) -> None:
        if len(row) > len(columns):
            self.fault("open_item_column_not_known", item.item_id)
        for name, cell in zip(columns, (*row, *[""] * len(columns)), strict=False):
            if name is None:
                self.fault("open_item_column_not_known", item.item_id)
            elif name == "id":
                if words(cell) != plain(item.item_id):
                    self.fault("open_item_form", item.item_id)
            elif not same_field(name, cell, item, self.zone):
                self.fault(f"open_item_{name}_differs", item.item_id)

    # ---- counts ------------------------------------------------------------------------

    def _drawn(self, unit: _Unit) -> None:
        """The numbers of a card or chart that are counts of items."""
        try:
            pairs = _drawn_pairs(unit)
        except (KeyError, IndexError, TypeError, ValueError):
            self.fault("open_item_sum_not_known", f"part-{unit.number}")
            return
        for label, value in pairs:
            name = words(label)
            wanted = self.counts.get(name)
            if wanted is None:
                wanted = _timed_count(name, self.days, self.today)
            if wanted is None:
                self.fault("open_item_sum_not_known", f"part-{unit.number}")
            elif not value.strip().isdecimal() or int(value) != wanted:
                self.fault("open_item_sum_differs", f"part-{unit.number}")

    def sums(self, where: str, said: str) -> None:
        """What a free text counts. Each count that is told is taken out; what is left of
        items in some number is one that nobody can check."""
        total = len(self.items)
        for pattern in (_TIMED, _OF, _ARE_OPEN, _ALL_OPEN, self.counted):
            left, end = [], 0
            for found in pattern.finditer(said):
                fault = self._sum_of(pattern, found, total)
                if fault is None:
                    continue
                if fault:
                    self.fault(fault, where)
                left.append(said[end : found.start()])
                end = found.end()
            said = " ".join([*left, said[end:]])
        if _VAGUE.search(said):
            self.fault("open_item_sum_not_known", where)

    def _counted(self) -> re.Pattern[str]:
        """For "9 items are blocked": any label of the register, the longest first."""
        names = sorted((n for n in self.counts if _LABELS.get(n) != "all"), key=len, reverse=True)
        return re.compile(
            rf"{_N}(?: items?| constraints?)?(?: are| is| still| now)*"
            rf" ({'|'.join(map(re.escape, names))})"
            r"(?=\s*(?:items?\b|constraints?\b|and\b|[.,;:)]|$))"
        )

    def _sum_of(self, pattern: re.Pattern[str], found: re.Match[str], total: int) -> str | None:
        """A fault, "" for a count that is right, `None` for one that is not of these items."""
        if pattern is _OF:
            part, whole, rest = found.groups()
            about = _label(rest, self.counts)
            if _number(whole) != total and "item" not in rest and "constraint" not in rest:
                return None
            if about is None or _LABELS.get(about) == "all":
                return "open_item_sum_not_known"
            right = (_number(part), _number(whole)) == (self.counts[about], total)
        elif pattern is _TIMED:
            count = _timed_count(words(found.group(2)), self.days, self.today)
            if count is None:
                return "open_item_sum_not_known"
            right = _number(found.group(1)) == count
        elif pattern is _ARE_OPEN:
            word = found.group(2)
            if word in self.counts and word not in _LABELS:
                return None  # the register has that word as a status: it is counted as one
            right = _number(found.group(1)) == total
        elif pattern is _ALL_OPEN:
            right = _number(found.group(1)) == total
        else:
            word = found.group(2)
            if word in _ENDED and not self.counts[word] and not re.search(_THINGS, found.group(0)):
                return None  # "Phase 2 complete"
            right = _number(found.group(1)) == self.counts[word]
        return "" if right else "open_item_sum_differs"


def _after(said: str, at: int, values: Sequence[str] | frozenset[str]) -> int | None:
    """The end of the longest of the values that stands here whole."""
    ends = [
        at + len(value)
        for value in values
        if said.startswith(value, at) and not re.match(r"\w", said[at + len(value) :])
    ]
    return max(ends, default=None)


# ------------------------------------------------------------------------------------- counts

_LABELS: Final[Mapping[str, str]] = {
    "assigned": "owned", "with an owner": "owned", "have an owner": "owned",
    "has an owner": "owned",
    "unassigned": "unowned", "not assigned": "unowned", "without an owner": "unowned",
    "have no owner": "unowned", "has no owner": "unowned", "no owner": "unowned",
    "owner not known": "unowned", "no known owner": "unowned",
    "undated": "undated", "without a due date": "undated", "no due date": "undated",
    "have no due date": "undated", "dated": "dated", "with a due date": "dated",
    "have a due date": "dated",
    "outstanding": "all", "total": "all", "all items": "all", "open items": "all",
    "items": "all",
}  # fmt: skip
#: Words for an item that is over. Where the register has none such, the count is none.
_ENDED: Final = ("closed", "complete", "completed", "done", "resolved", "cancelled", "void")
_COUNTED: Final = frozenset({"items", "item", "open items", "obligations", "issues", "actions"})
_WEEKDAYS: Final = (
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
)  # fmt: skip
_ONES: Final = {
    name: number
    for number, name in enumerate(
        ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
         "eighteen", "nineteen", "twenty")
    )
}  # fmt: skip
_TENS: Final = (
    "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
)  # fmt: skip
_SMALL: Final = (
    _ONES
    | {ten: at * 10 for at, ten in enumerate(_TENS, 2)}
    | {
        f"{ten}{mark}{one}": at * 10 + number
        for at, ten in enumerate(_TENS, 2)
        for one, number in list(_ONES.items())[1:10]
        for mark in "- "
    }
    | {"a hundred": 100, "one hundred": 100, "a dozen": 12, "dozen": 12, "a couple of": 2}
)
_N: Final = rf"(?<![\w/.-])(\d{{1,6}}|{'|'.join(_SMALL)})"
_THINGS: Final = r"(?:items?|constraints?)\b"
_OF: Final = re.compile(
    rf"{_N} (?:of|out of) (?:the |all )?(\d{{1,6}}|{'|'.join(_SMALL)})\b"
    r"([^.;,\n]*?)(?= and |[.;,\n]|$)"
)
_ALL_OPEN: Final = re.compile(rf"{_N} (?:open|outstanding) {_THINGS}")
_ARE_OPEN: Final = re.compile(
    rf"{_N} {_THINGS} (?:are |is |still |remains? )+(open|outstanding)(?=\s*(?:and\b|[.,;:)]|$))"
)
#: "due" and until when, or that the time is over.
_WHEN: Final = (
    r"overdue|past due|due(?! dates?\b)"
    r"(?: (?:by|before|on|this|next|in|within|today|tomorrow|soon)\b[^.;,()\n]*)"
)
_TIMED: Final = re.compile(
    rf"{_N}(?: (?:of|out of) (?:the |all )?\d{{1,6}})? "
    r"(?:open |outstanding )?(?:items? |constraints? |actions? |obligations? |issues? )?"
    rf"(?:(?:are|is|still|now|fall|falls|come|comes) )*({_WHEN})"
)
#: Some number of items, in words that nobody can count.
_VAGUE: Final = re.compile(
    rf"{_N}(?: [\w'-]+){{0,3}} {_THINGS}"
    rf"|\b\d+ ?(?:%|percent) of (?:[\w'-]+ ){{0,3}}{_THINGS}"
    r"|\b(?:all|most|every|each|none|half|both|some|several|few|many|majority)"
    rf" (?:of )?(?:(?:the|these|those|our) )?(?:open |tracked )?{_THINGS}"
    r" (?:are|is|have|has|were|was|remains?|stays?|got)\b"
)


def _number(text: str) -> int:
    return _SMALL[text] if text in _SMALL else int(text)


def _counts(admitted: OpenItems) -> dict[str, int]:
    items = admitted.items
    owned = sum(item.owner is not None for item in items)
    dated = sum(item.due is not None for item in items)
    basis = {
        "all": len(items), "owned": owned, "unowned": len(items) - owned,
        "dated": dated, "undated": len(items) - dated,
    }  # fmt: skip
    counts = dict.fromkeys(_ENDED, 0) | {label: basis[name] for label, name in _LABELS.items()}
    counts.update(Counter(words(status) for status in admitted.others.values()))
    counts.update(Counter(words(item.owner) for item in items if item.owner is not None))
    counts.update(Counter(words(item.status) for item in items))
    return counts


def _label(text: str, counts: Mapping[str, int]) -> str | None:
    """The one label that the words name; the longest where one is part of another."""
    found = [name for name in counts if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text)]
    found = [a for a in found if not any(a != b and a in b for b in found)]
    exact = [name for name in found if _LABELS.get(name) != "all"]
    if len(exact) == 1:
        return exact[0]
    return found[0] if found and not exact else None


def _drawn_pairs(unit: _Unit) -> list[tuple[str, str]]:
    props, header = unit.code, list(unit.rows[0])
    if {"label", "value", "unit"} <= props.keys():
        at = [header.index(props[key]) for key in ("label", "value", "unit")]
        return [
            (row[at[0]], row[at[1]])
            for row in unit.rows[1:]
            if words(row[at[2]]) in _COUNTED
            or words(row[at[0]]) in _LABELS
            or re.fullmatch(_WHEN, words(row[at[0]]))
        ]
    if "category" not in props or words(str(props["unit"])) not in _COUNTED:
        return []
    keys = props.get("series") or [props[k] for k in ("value", "low", "high") if k in props]
    names = header.index(props["category"])
    return [
        (row[names] if len(keys) == 1 else f"{row[names]} {key}", row[header.index(key)])
        for row in unit.rows[1:]
        for key in keys
    ]


def _due_within(when: str, today: date) -> tuple[date, date] | None:
    """The first and the last day that the words name, or `None`: they name none."""
    when = " ".join(when.split())
    if when in ("overdue", "past due"):
        return date.min, today - timedelta(days=1)
    if when == "due today":
        return today, today
    if when == "due tomorrow":
        return today + timedelta(days=1), today + timedelta(days=1)
    if when == "due this week":
        first = today - timedelta(days=today.weekday())
        return first, first + timedelta(days=6)
    found = re.fullmatch(r"due (by|before|on) (.+)", when)
    if found is None:
        return None
    how, name = found.groups()
    if name in ("today", "tomorrow"):
        day = today + timedelta(days=name == "tomorrow")
    elif name in _WEEKDAYS:
        day = today + timedelta(days=(_WEEKDAYS.index(name) - today.weekday()) % 7)
    elif (at := DAY.fullmatch(name)) is not None and at.group(4) is None:
        month, number, year = (int(at.group(n)) for n in (1, 2, 3))
        day = date(year + 2000 if year < 100 else year, month, number)
    elif (at := _NAMED_DAY.fullmatch(name)) is not None:
        day = date(int(at.group(3) or today.year), _MONTHS[at.group(1)], int(at.group(2)))
    else:
        return None
    if how == "on":
        return day, day
    return date.min, day if how == "by" else day - timedelta(days=1)


def _timed_count(when: str, days: Sequence[date | None], today: date) -> int | None:
    try:
        span = _due_within(when, today)
    except ValueError:  # no such day
        return None
    return None if span is None else sum(d is not None and span[0] <= d <= span[1] for d in days)

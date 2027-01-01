"""MPI-DDEP: the open items of a project as admitted, and what counts as saying the same.

COR/NCS R02 (F3). `admitted_items` reads the structured record that the reader opened: its
bytes must be the ones of a receipt of `Evidence`, and every item in it must rest on a passage
of a receipt, by source, version, place and the digest of what stands there. A record whose
owner, status, due date, words or title is not what its own passage says is not admitted.

`same_field` says whether a text gives one field as the record has it. **Another form is no
fault**: letter case, spacing, emphasis, `01/12/27` for `2027-01-12`, a time in the Meeting's
own zone. **Other words are**: nothing is taken for nearly the same. **Unknown is said**: an
owner or a due date that the record does not have is written as unknown, never left empty.

What a brief says of the items is checked in `brief_items`. Nothing here writes a record.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

from my_pa.domain.meeting.prep_sources import OPEN_ITEMS_SCHEMA as SCHEMA
from my_pa.domain.meeting.prep_sources import REGISTER_NAME, OpenItemsError, Passages

if TYPE_CHECKING:  # it reaches this module again by way of the hand-over check
    from my_pa.application.joint_research import Evidence, SourceReceipt

__all__ = [
    "DAY",
    "NOBODY",
    "NO_DATE",
    "OpenItem",
    "OpenItems",
    "OpenItemsError",
    "Passages",
    "admitted_items",
    "day_of",
    "is_of",
    "plain",
    "same_due",
    "same_field",
    "source_words",
    "words",
]

_ITEM_KEYS: Final = frozenset({"item_id", "asks", "owner", "status", "due", "source"})
_SOURCE_KEYS: Final = frozenset({"source_id", "version", "title", "locator", "passage_sha256"})
_UNKNOWN: Final = frozenset({"unknown", "not known", "not stated"})
NO_DATE: Final = _UNKNOWN | {"undated", "no date", "no date is given", "no due date"}
NOBODY: Final = _UNKNOWN | {
    "nobody", "nobody is named", "no one", "none", "not on record", "owner not on record",
    "unassigned", "not assigned", "no owner",
}  # fmt: skip
DAY: Final = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})(?:,? (\d{1,2}):(\d{2}) ?(am|pm))?")


@dataclass(frozen=True, slots=True)
class OpenItem:
    item_id: str
    asks: str
    #: `None`: the record says that nobody is known.
    owner: str | None
    status: str
    due: date | datetime | None
    source_id: str
    source_version: str
    source_title: str
    locator: str


@dataclass(frozen=True, slots=True)
class OpenItems:
    """Every open item of one Meeting as admitted, and the record that they come from."""

    items: tuple[OpenItem, ...]
    record_key: str
    record_sha256: str
    #: Each source that an item rests on, by "id@version", with the digest of its bytes.
    sources: Mapping[str, str]
    cutoff: datetime
    #: Items of the same register that are no longer open, by id, with their status.
    others: Mapping[str, str] = field(default_factory=dict)
    #: The code prefixes of the register's categories, also of those without any item.
    prefixes: tuple[str, ...] = ()
    #: `project`, or `not_applicable`: the Meeting is of no project, and that was read too.
    scope: str = "project"


def _found(evidence: Evidence, source_id: str, version: str) -> SourceReceipt | None:
    for one in evidence.receipts:
        if (one.source_id, one.version) == (source_id, version):
            return one
    return None


def admitted_items(
    record: bytes,
    source_id: str,
    version: str,
    evidence: Evidence,
    cutoff: datetime,
    passages: Passages,
) -> OpenItems:
    """The items of the record, or `OpenItemsError`. No worker's text is asked."""
    digest = hashlib.sha256(record).hexdigest()
    register = _found(evidence, source_id, version)
    if register is None or register.content_sha256 != digest or register.available_at >= cutoff:
        raise OpenItemsError("record_not_admitted")
    sources = {register.key: digest}
    items: list[OpenItem] = []
    try:
        body = json.loads(record)
        if body["schema"] != SCHEMA:
            raise OpenItemsError("another_schema")
        for row in body["items"]:
            if row.keys() != _ITEM_KEYS or row["source"].keys() != _SOURCE_KEYS:
                raise OpenItemsError("item_not_complete")
            at = row["source"]
            found = _found(evidence, at["source_id"], at["version"])
            if (
                found is None
                or found.available_at >= cutoff
                or dict(found.places).get(at["locator"]) != at["passage_sha256"]
            ):
                raise OpenItemsError("item_without_its_passage")
            if not all(words(row[k]) for k in ("item_id", "asks", "status")):
                raise OpenItemsError("item_not_complete")
            if row["owner"] is not None and not words(row["owner"]):
                raise OpenItemsError("item_not_complete")
            sources[found.key] = found.content_sha256
            item = OpenItem(
                row["item_id"], row["asks"], row["owner"], row["status"], _due(row["due"]),
                at["source_id"], at["version"], at["title"], at["locator"],
            )  # fmt: skip
            _as_its_passage(item, found, at["passage_sha256"], passages)
            items.append(item)
        others = {row["item_id"]: row["status"] for row in body.get("others", ())}
        prefixes = tuple(body.get("prefixes", ()))
        scope = body.get("scope", "project")
        if scope not in ("project", "not_applicable") or not all(map(words, prefixes)):
            raise OpenItemsError("record_not_readable")
        if scope == "not_applicable" and (body["items"] or others or prefixes):
            raise OpenItemsError("record_not_readable")
        if not all(words(text) for pair in others.items() for text in pair):
            raise OpenItemsError("item_not_complete")
    except OpenItemsError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise OpenItemsError("record_not_readable") from None
    ids = {item.item_id for item in items}
    if len(ids) != len(items) or ids & others.keys():
        raise OpenItemsError("item_twice_in_the_record")
    return OpenItems(
        tuple(items), register.key, digest, dict(sorted(sources.items())), cutoff, others,
        prefixes, scope,
    )  # fmt: skip


_LABELLED: Final = re.compile(r"(?:(?<=[.;|\n])|^)\s*(owner|status|due):\s*", re.IGNORECASE)


def _as_its_passage(item: OpenItem, found: SourceReceipt, sha: str, passages: Passages) -> None:
    """Refuse a record that says something else than the place that it names.

    A passage names the item and what is asked, and then `Owner:`, `Status:` and `Due:`. What
    it does not state must be unknown in the record too, and the status is always stated.
    """
    text = passages.texts.get((found.key, item.locator))
    if text is None or hashlib.sha256(text.encode()).hexdigest() != sha:
        raise OpenItemsError("passage_not_read")
    if words(passages.titles.get(found.key, "")) != words(item.source_title):
        raise OpenItemsError("item_of_another_title")
    head, *parts = _LABELLED.split(text)
    names = [name.casefold() for name in parts[::2]]
    if len(names) != len(set(names)):
        raise OpenItemsError("passage_not_clear")
    said = dict(zip(names, (words(value) for value in parts[1::2]), strict=True))
    asked = plain(head).removeprefix(f"{plain(item.locator)}: ")
    if words(asked) != words(f"{item.item_id}. {item.asks}"):
        raise OpenItemsError("item_differs_from_its_passage")
    owner, due = said.get("owner", "unknown"), said.get("due", "unknown")
    if (
        said.get("status") != words(item.status)
        or (owner in NOBODY if item.owner is None else owner == words(item.owner)) is False
        or not _same_moment(due, item.due)
    ):
        raise OpenItemsError("item_differs_from_its_passage")


def _same_moment(said: str, due: date | datetime | None) -> bool:
    if due is None:
        return said in NO_DATE
    try:
        return _due(said.upper()) == due
    except ValueError:
        return False


def _due(value: str | None) -> date | datetime | None:
    if value is None:
        return None
    if "T" not in value:
        return date.fromisoformat(value)
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("a due time has its zone")
    return at


def plain(text: str) -> str:
    """Without what is only form: emphasis, spacing, letter case, the kind of a dash."""
    text = unicodedata.normalize("NFKC", text).translate(
        {
            0x2010: "-",
            0x2011: "-",
            0x2012: "-",
            0x2013: "-",
            0x2014: "-",
            0x2212: "-",
            0x2018: "'",
            0x2019: "'",
            0x201C: '"',
            0x201D: '"',
        }
    )
    return " ".join(re.sub(r"[*`]|(?<!\w)_|_(?!\w)", "", text).split()).casefold()


def words(text: str) -> str:
    """As `plain`, without a mark at the end."""
    return plain(text).rstrip(".;:, ")


def same_due(shown: str, due: date | datetime | None, zone: str) -> bool:
    said = words(shown)
    if due is None:
        return said in NO_DATE
    found = DAY.fullmatch(said)
    if found is None:
        return not isinstance(due, datetime) and said == due.isoformat()
    month, day, year = (int(found.group(n)) for n in (1, 2, 3))
    year += 2000 if year < 100 else 0
    if not isinstance(due, datetime):
        return found.group(4) is None and (year, month, day) == (due.year, due.month, due.day)
    if found.group(4) is None:
        return False  # the record has a time, and the row leaves it out
    local = due.astimezone(ZoneInfo(zone))
    hour = int(found.group(4)) % 12 + (12 if found.group(6) == "pm" else 0)
    return (year, month, day, hour, int(found.group(5))) == (
        local.year, local.month, local.day, local.hour, local.minute,
    )  # fmt: skip


def source_words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[\w./#&-]*\w", plain(text)))


def day_of(item: OpenItem, zone: str) -> date | None:
    if isinstance(item.due, datetime):
        return item.due.astimezone(ZoneInfo(zone)).date()
    return item.due


def same_field(name: str, text: str, item: OpenItem, zone: str) -> bool:
    if name == "asks":
        return words(text) == words(item.asks)
    if name == "owner":
        said = words(text)
        return said in NOBODY if item.owner is None else said == words(item.owner)
    if name == "status":
        return words(text) == words(item.status)
    if name == "due":
        return same_due(text, item.due, zone)
    if words(text) == words(REGISTER_NAME):
        return True
    wanted = f"{item.source_title} {item.source_version} {item.locator}"
    return source_words(text) == source_words(wanted)


def is_of(record: Mapping[str, Any], evidence: Evidence) -> bool:
    """Whether what a layout check compared with is what this research read."""
    mine = {one.key: one.content_sha256 for one in evidence.receipts}
    return all(mine.get(key) == sha for key, sha in record["sources"].items())

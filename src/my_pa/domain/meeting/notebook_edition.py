"""Immutable notebook editions of one Meeting: what they are and what may be said of them.

MPI-DDEP D3 R02B. A Meeting has at most one **primary** notebook. From the first moment at
which the provider may have it, nothing changes it: no replacement, no deletion, no second
primary. When the prep changes materially afterwards, a **Prep Update** says what changed,
as a separate notebook in the ordinary layout.

This module decides nothing about time or order and touches nothing outside: it names
editions, compares two preps, builds the update's content and derives the status answer.
The service is `application.meeting_notebook_editions`.

What is known of an edition is kept apart, stage by stage: the prep it was built from, the
NAS copy as read back, the provider's acknowledgement, the remote document's identity and
content as read back, and when that was last seen. Nothing here can observe a tablet, so a
device is always `unknown`.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from my_pa.domain.meeting.held_refresh import HeldOutcome, HeldRefresh, notice_of
from my_pa.domain.meeting.model import MeetingStatus
from my_pa.domain.meeting.notebook import (
    EN_DASH,
    HEADING,
    TAG_CLOSE,
    TAG_OPEN,
    DetailItem,
    Measure,
    NotebookLayout,
    NotebookMeeting,
    PrepSection,
    build_ordinary_notebook,
    build_regular_notebook,
    date_label,
    is_weekend,
    marked_source_tags,
    notebook_file_name,
    parse_prep,
    plain_text,
    time_label,
)
from my_pa.domain.meeting.notebook_enriched import (
    ContentHoldError,
    build_coded_notebook,
    has_codes,
)
from my_pa.domain.meeting.prep import RUN_FOOTER_START
from my_pa.domain.meeting.refresh_result import Delta, DeltaItem, DeltaKind

__all__ = [
    "LEGACY_ID",
    "RULED_NO_CHANGE",
    "Changes",
    "Edition",
    "EditionEvent",
    "EditionPhase",
    "EditionPolicy",
    "EditionState",
    "ItemChange",
    "Occurrence",
    "PrepItem",
    "RefreshCheck",
    "RemoteState",
    "build_edition",
    "candidate_names",
    "compare_preps",
    "edition_id",
    "held_refresh",
    "is_cancelled",
    "occurrence_status",
    "reading_role",
    "schedule_digest",
    "stored_answer",
]

UNKNOWN: Final = "unknown"
#: The `edition_id` of a notebook that only the older ledger knows.
LEGACY_ID: Final = "legacy"


class EditionPhase(StrEnum):
    PRIMARY = "primary"
    UPDATE = "update"


class EditionState(StrEnum):
    #: Nothing was sent; it may still change or be dropped.
    PLANNED = "planned"
    HELD = "held"
    OBSOLETE = "obsolete"
    MISSED = "missed"
    #: From here on the provider may have it: it never changes and is never sent again.
    SENDING = "sending"
    UNCERTAIN = "uncertain"
    CONFIRMED = "confirmed"
    #: Delivered by the older step and kept as the primary, as it is.
    LEGACY = "legacy"

    @property
    def possibly_sent(self) -> bool:
        return self.unsettled or self.settled

    @property
    def unsettled(self) -> bool:
        return self in (EditionState.SENDING, EditionState.UNCERTAIN)

    @property
    def settled(self) -> bool:
        return self in (EditionState.CONFIRMED, EditionState.LEGACY)


class RemoteState(StrEnum):
    """The remote document when it was last looked at."""

    NOT_CHECKED = "not_checked"
    PRESENT = "present"
    #: The same document (its id), touched since: probably handwriting.
    CHANGED = "changed"
    ABSENT = "absent"
    #: Another document has the name.
    OTHER = "other"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class EditionPolicy:
    """Times before the start. Owner targets: `primary_target` and `update_target`."""

    opens: timedelta = timedelta(minutes=180)
    primary_target: timedelta = timedelta(minutes=120)
    update_target: timedelta = timedelta(minutes=45)
    #: A Meeting without prep gets its plain notebook only from here on.
    without_prep: timedelta = timedelta(minutes=45)
    #: Not confirmed this long before its target: at risk.
    at_risk: timedelta = timedelta(minutes=20)

    def target(self, phase: EditionPhase, start_at: datetime) -> datetime:
        before = self.primary_target if phase is EditionPhase.PRIMARY else self.update_target
        return start_at - before


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One Meeting as read in one moment, with its current prep."""

    meeting: NotebookMeeting
    version: int
    status: MeetingStatus
    attendee_emails: tuple[str | None, ...]
    #: 0 and `None`: there is no prep.
    prep_version: int = 0
    prep_markdown: str | None = field(repr=False, default=None)
    prep_recorded_at: datetime | None = None
    #: The prep run that wrote it; `None` when it was stored without a run.
    prep_run_id: str | None = None
    #: The stored version's own id, and the digest that its run kept of the brief it sent.
    prep_version_id: str | None = None
    prep_brief_sha256: str | None = None
    #: The run's own digest over its items and its brief. Evidence only.
    prep_run_content_sha256: str | None = None
    meeting_series_id: str | None = None

    @property
    def meeting_id(self) -> str:
        return self.meeting.meeting_id

    @property
    def start_at(self) -> datetime:
        return self.meeting.start_at


@dataclass(frozen=True, slots=True)
class EditionEvent:
    at: datetime
    state: EditionState
    reason: str


@dataclass(frozen=True, slots=True)
class Edition:
    """One notebook, planned or sent. No title or prep text beside its file name."""

    edition_id: str
    meeting_id: str
    phase: EditionPhase
    state: EditionState
    reason: str
    #: The edition that this one is compared with.
    parent_id: str | None
    occurrence_version: int
    schedule_digest: str
    start_at: datetime
    prep_version: int
    prep_sha256: str | None
    prep_run_id: str | None
    #: When the prep of this edition was recorded: what it knows.
    cutoff_at: datetime | None
    name: str = field(repr=False)
    folder: str
    nas_path: str = field(repr=False)
    pdf_sha256: str
    pdf_bytes: int
    page_count: int
    created_at: datetime
    updated_at: datetime
    row_version: int = 1
    attempts: int = 0
    next_attempt_at: datetime | None = None
    nas_state: str = "not_written"
    nas_version: str | None = None
    nas_verified_at: datetime | None = None
    possible_effect_at: datetime | None = None
    acknowledged_at: datetime | None = None
    remote_id: str | None = None
    remote_version: int | None = None
    remote_modified: str | None = None
    #: When the remote content was read back and was this edition's.
    confirmed_at: datetime | None = None
    remote_state: RemoteState = RemoteState.NOT_CHECKED
    remote_checked_at: datetime | None = None
    #: How many other documents had the notebook's name when it was last looked at.
    remote_twins: int = 0
    #: When a look last found more of them than the look before it.
    remote_twins_at: datetime | None = None
    events: tuple[EditionEvent, ...] = ()
    #: Of a brief with layout codes: `notebook_binding.layout_receipt`.
    layout: Mapping[str, object] | None = None
    #: Later preps that are not on the tablet, the newest last. The notebook itself never changes.
    held_refreshes: tuple[HeldRefresh, ...] = ()

    @property
    def read_back_since(self) -> datetime:
        """The later of the sending and the start it was sent for."""
        return max(self.possible_effect_at or self.created_at, self.start_at)

    @property
    def remote_path(self) -> str:
        return f"{self.folder}/{self.name}"


@dataclass(frozen=True, slots=True)
class RefreshCheck:
    """What a refresh of the prep reported: that it looked again, and at what.

    "No change" is a finding only when every controlling source was read, up to a known
    cutoff, for exactly this text of the prep, and left a receipt.
    """

    meeting_id: str
    prep_version: int
    checked_at: datetime
    every_source_checked: bool
    #: Digest of the prep's text that was found to stand.
    prep_sha256: str | None = None
    source_cutoff_at: datetime | None = None
    receipt_sha256: str | None = None
    #: A source differs although the text was judged to stand.
    sources_changed: bool = False


# ---------------------------------------------------------------------- identity


def _digest(*parts: object) -> str:
    return hashlib.sha256("\x1f".join(str(part) for part in parts).encode()).hexdigest()


def edition_id(meeting_id: str, phase: EditionPhase, parent: str = "", prep: str = "") -> str:
    """One primary per Meeting, whatever its time or title; one update per parent and prep."""
    return "ned_" + _digest(meeting_id, phase.value, parent, prep)[:32]


def schedule_digest(meeting: NotebookMeeting) -> str:
    end = "" if meeting.end_at is None else meeting.end_at.isoformat()
    return _digest(meeting.start_at.isoformat(), end, meeting.timezone_name, meeting.title)


#: As `prep_roster` of D2 reads a title: "Cancelled: ...", "[Canceled] ...", "Canceled - ...".
_CANCELLED_TITLE: Final = re.compile(
    r"\A\s*(?:\[\s*cancell?ed\s*\]|\(\s*cancell?ed\s*\)|cancell?ed\s*(?::|\s[-\u2013\u2014]\s))",
    re.IGNORECASE,
)


def is_cancelled(seen: Occurrence) -> bool:
    return (
        seen.status is MeetingStatus.CANCELLED
        or _CANCELLED_TITLE.match(seen.meeting.title) is not None
    )


#: Bytes of a document name; file systems and the provider allow 255 with a suffix.
_NAME_BYTES: Final = 200


def _short(text: str, limit: int) -> str:
    while len(text.encode()) > limit:
        text = text[:-1]
    return text.rstrip(" .")


def candidate_names(
    meeting: NotebookMeeting, phase: EditionPhase, as_of: datetime | None, key: str
) -> tuple[str, ...]:
    """The plain name, then with a part of the edition id, for when the name is taken."""
    base = notebook_file_name(meeting)
    suffix = ""
    if phase is EditionPhase.UPDATE:
        suffix = f" {EN_DASH} Prep Update"
        if as_of is not None:
            suffix += f" {as_of.astimezone(ZoneInfo(meeting.timezone_name)):%m-%d %H%M}"
    digest = key.removeprefix("ned_")
    tails = (suffix, f"{suffix} ({digest[:4]})", f"{suffix} ({digest[:16]})")
    return tuple(_short(base, _NAME_BYTES - len(tail.encode())) + tail for tail in tails)


# -------------------------------------------------------------- what has changed


@dataclass(frozen=True, slots=True)
class PrepItem:
    """One line of a prep and what it stands under, which is part of what it says."""

    section: str
    #: The subheading, lead-in line and parent items, outermost first.
    under: tuple[str, ...]
    item: DetailItem
    wording: str

    @property
    def place(self) -> tuple[str, ...]:
        return (self.section.casefold(), *self.under)

    @property
    def key(self) -> tuple[str, ...]:
        return (*self.place, self.wording)


@dataclass(frozen=True, slots=True)
class ItemChange:
    """One item: `old` alone is gone, `new` alone is added. Tags are still marked."""

    old: PrepItem | None
    new: PrepItem | None


@dataclass(frozen=True, slots=True)
class Changes:
    items: tuple[ItemChange, ...]
    #: Same wording; only citations, spacing, order or emphasis differ.
    only_form: bool
    #: More than citations and emphasis differs: order, a number, a blank line, the title.
    #: Where no item is told, the two are then still not proven to say the same.
    unproven: bool = False

    @property
    def material(self) -> bool:
        return bool(self.items)


_TAG: Final = re.compile(f"{TAG_OPEN}[^{TAG_CLOSE}]*{TAG_CLOSE}")
_SOURCES: Final = "sources"
#: Below this likeness two items are one gone and one added, not one changed.
_ALIKE: Final = 0.55


#: The number of a list item, which is its place and not what it says.
_NUMBER: Final = re.compile(r"^\(?(?:\d{1,3}|[a-z])[.)]\s+(?=\S)")
#: How many old items of a section are compared letter by letter with a new one.
_CLOSEST: Final = 8


#: The run's own last line: how it was made, never what it says.
_RUN_FOOTER: Final = re.compile(rf"\n+{re.escape(RUN_FOOTER_START)}[^\n]*\)\._\s*\Z")


def _said(markdown: str | None) -> str:
    return _RUN_FOOTER.sub("\n", markdown or "")


def _wording(item: DetailItem) -> str:
    text = unicodedata.normalize("NFC", plain_text(_TAG.sub(" ", item.text)))
    text = re.sub(r"\s+([.,;:!?)])", r"\1", " ".join(text.split()))
    return text if item.kind == "bullet" else _NUMBER.sub("", text)


def _ranks(items: Sequence[DetailItem]) -> list[tuple[int, int]]:
    """Where each line stands: a line is under the last one before it with a lower rank.

    At one indentation a lead-in is above a numbered item, that above a bullet, and that
    above a plain line that directly follows, which may be its continuation. A lead-in is
    a line before a list, one that ends with a colon, or one that is bold as a whole.
    """
    ranks = []
    for n, item in enumerate(items):
        after = items[n + 1] if n + 1 < len(items) else None
        if item.kind == "bullet":
            kind = 2
        elif _NUMBER.match(item.text):
            kind = 1
        else:
            lists = after is not None and (after.kind == "bullet" or _NUMBER.match(after.text))
            bare = _TAG.sub("", item.text).strip()
            bold = re.fullmatch(r"\*\*[^*]+\*\*:?", bare) is not None
            kind = 0 if lists or bold or bare.endswith(":") else 1 if item.apart else 3
        ranks.append((item.level, kind))
    return ranks


def _items(markdown: str | None) -> list[PrepItem]:
    if markdown is None:
        return []
    found: list[PrepItem] = []
    top: tuple[str, ...] = ()
    for section in parse_prep(marked_source_tags(_said(markdown)), citations=True):
        title = _wording(DetailItem("subheading", section.title or ""))
        if title.casefold() == _SOURCES:
            continue
        if title and not section.items:
            found.append(
                PrepItem(title, () if section.top else top, DetailItem("section", title), title)
            )
        if section.top:
            top = (title,)
        above = () if section.top else top
        headings: list[tuple[int, str]] = []
        parents: list[tuple[tuple[int, int], str]] = []
        for item, rank in zip(section.items, _ranks(section.items), strict=True):
            wording = _wording(item)
            if not wording:
                continue
            if item.kind == "subheading":
                headings = [outer for outer in headings if outer[0] < item.depth]
                found.append(PrepItem(title, (*above, *(h for _, h in headings)), item, wording))
                headings.append((item.depth, wording))
                parents = []
                continue
            parents = [parent for parent in parents if parent[0] < rank]
            under = (*above, *(h for _, h in headings), *(p for _, p in parents))
            found.append(PrepItem(title, under, item, wording))
            if item.kind == "bullet" or rank[1] == 0 or _NUMBER.match(item.text):
                parents.append((rank, wording))
    return found


def _alike(old: str, new: str) -> float:
    match = difflib.SequenceMatcher(None, old, new, autojunk=False)
    if match.real_quick_ratio() < _ALIKE or match.quick_ratio() < _ALIKE:
        return 0.0
    return match.ratio()


def _left(rows: Sequence[PrepItem], others: Sequence[PrepItem]) -> list[PrepItem]:
    """The rows that `others` does not hold, each as often as it is written."""
    spare = Counter(row.key for row in others)
    left = []
    for row in rows:
        if spare[row.key] > 0:
            spare[row.key] -= 1
        else:
            left.append(row)
    return left


def _pairs(gone: Sequence[PrepItem], added: Sequence[PrepItem]) -> dict[int, int]:
    """Which gone item each added one replaces: its own place first, then the most alike.

    In a large section only the items that share the most words are compared.
    """
    ranked = []
    words = [set(was.wording.casefold().split()) for was in gone]
    for j, now in enumerate(added):
        mine = set(now.wording.casefold().split())
        inside = [i for i, was in enumerate(gone) if was.place[0] == now.place[0]]
        inside.sort(key=lambda i: (gone[i].place != now.place, -len(words[i] & mine), i))
        same = {i for i, was in enumerate(gone) if was.wording == now.wording}
        for i in same | set(inside[:_CLOSEST]):
            was = gone[i]
            section = was.place[0] == now.place[0]
            alike = _alike(was.wording, now.wording)
            if alike >= _ALIKE and (was.item.kind == "subheading") == (
                now.item.kind == "subheading"
            ):
                ranked.append((was.place != now.place, not section, -alike, i, j))
    old_of: dict[int, int] = {}
    used: set[int] = set()
    for *_, i, j in sorted(ranked):
        if i not in used and j not in old_of:
            old_of[j] = i
            used.add(i)
    return old_of


def _bare(markdown: str | None) -> list[str]:
    """Every line with its indentation, without citations, emphasis and Sources.

    A section begins where `parse_prep` begins one: a `#` or `##` line, but the first
    line with one `#` is the title.
    """
    lines: list[str] = []
    sources = False
    for raw in marked_source_tags(_said(markdown)).splitlines():
        text = _wording(DetailItem("bullet", raw))
        heading = HEADING.match(raw.expandtabs(2).strip())
        if heading is not None and len(heading.group(1)) <= 2:
            title = len(heading.group(1)) == 1 and not any(lines)
            name = _wording(DetailItem("subheading", heading.group(2)))
            sources = not title and name.casefold() == _SOURCES
        if not sources:
            line = raw.expandtabs(2)
            lines.append(" " * (len(line) - len(line.lstrip())) * bool(text) + text)
    return "\n".join(lines).strip("\n").split("\n")


def compare_preps(old: str | None, new: str | None) -> Changes:
    """What a reader of `old` must be told to know what `new` says.

    An item is its wording and what it stands under: its section, subheading, lead-in line
    and parent items. A changed citation, spacing, emphasis, order or list number is no
    change; a changed figure, name or date is, and so is the same line under another
    heading. The document's title, the Sources section and an empty section whose name
    remains elsewhere are not told. Whatever is not told but may still mean something, such
    as a new order of lines that nothing links, a number or the title, makes `unproven`
    true; only a changed citation, link target or emphasis does not.
    A line that is bold as a whole is a heading, so there emphasis counts. The lines below
    a parent that was only reworded are not repeated; those below a renamed section, or a
    parent that cannot be recognised, are.
    A bracketed status tag such as `[PULSE: ...]` counts as a citation. The last line about the
    prep run says nothing of the Meeting and is left out.

    A brief with layout codes is never compared line by line: codes, charts and the topics of
    page 1 are form. Two different ones, or one of each kind, are `unproven` and no change.
    """
    if has_codes(old) or has_codes(new):
        return Changes((), only_form=False, unproven=old != new)
    before, after = _items(old), _items(new)
    gone, added = _left(before, after), _left(after, before)
    old_of = _pairs(gone, added)
    renamed = {
        (*gone[i].place, gone[i].wording): (*added[j].place, added[j].wording)
        for j, i in old_of.items()
    }

    def followed(place: tuple[str, ...]) -> tuple[str, ...]:
        """Where a place of the old prep is in the new one, after its parents' changes."""
        for depth in range(2, len(place) + 1):
            place = renamed.get(place[:depth], place[:depth]) + place[depth:]
        return place

    items = [
        ItemChange(gone[old_of[j]] if j in old_of else None, now)
        for j, now in enumerate(added)
        if j not in old_of
        or gone[old_of[j]].wording != now.wording
        or followed(gone[old_of[j]].place) != now.place
    ]
    paired = set(old_of.values())
    items.extend(ItemChange(was, None) for i, was in enumerate(gone) if i not in paired)
    # An empty section that is filled, or the other way round, is still there.
    kept = {row.place[0] for row in before} & {row.place[0] for row in after}
    items = [
        change
        for change in items
        if (change.old is not None and change.new is not None)
        or (row := change.new or change.old) is None
        or row.item.kind != "section"
        or row.place[0] not in kept
    ]
    return Changes(tuple(items), not items and old != new, _bare(old) != _bare(new))


# ------------------------------------------------------------------ the notebook


def _shown(
    row: PrepItem, label: str = "", *, tags: bool, level: int = 0, moved_from: str = ""
) -> DetailItem:
    text = row.item.text
    if tags:
        text = text.replace(TAG_OPEN, "[").replace(TAG_CLOSE, "]")
    else:
        text = re.sub(r"\s+([.,;:!?)])", r"\1", _TAG.sub("", text))
    under = "".join(f"{part} \u203a " for part in (moved_from, *row.under) if part)
    return DetailItem("bullet", f"{label}{under}{' '.join(text.split())}", level)


def _by_section(changes: Iterable[ItemChange], *, tags: bool) -> tuple[DetailItem, ...]:
    """The changes under their section's name; each says what it stands under."""
    out: list[DetailItem] = []
    last = ""
    for change in changes:
        row = change.new or change.old
        assert row is not None  # noqa: S101 - one of the two is always there
        if row.section != last and row.section:
            out.append(DetailItem("subheading", row.section))
        last = row.section
        if change.new is not None:
            out.append(_shown(change.new, "**Now:** " if change.old else "", tags=tags))
            if change.old is not None:
                old = change.old
                moved = old.section if old.section.casefold() != row.section.casefold() else ""
                out.append(_shown(old, "**Was:** ", tags=tags, level=1, moved_from=moved))
        else:
            out.append(_shown(row, tags=tags))
    return tuple(out)


def _moment(at: datetime | None, zone: str) -> str:
    if at is None:
        return "an unknown time"
    local = at.astimezone(ZoneInfo(zone))
    half = "AM" if local.hour < 12 else "PM"
    return f"{local:%m/%d/%y} {local.hour % 12 or 12}:{local.minute:02d} {half}"


_KIND_TITLES: Final = {
    DeltaKind.GOVERNING: "Governing source: new version",
    DeltaKind.NEW: "New information",
    DeltaKind.CHANGED: "Changed",
    DeltaKind.REMOVED: "No longer stands",
    DeltaKind.OPEN: "Still open",
}


def _about(seen: Occurrence, parent: Edition | None) -> PrepSection:
    zone = seen.meeting.timezone_name
    lines = [
        f"This adds to your notebook for **{seen.meeting.title}**, "
        f"{date_label(seen.meeting).removeprefix('Date').strip()}, {time_label(seen.meeting)}. "
        "That notebook and your notes in it are unchanged.",
        f"This update knows the prep of {_moment(seen.prep_recorded_at, zone)}.",
    ]
    if parent is not None:
        lines.append(
            f"It compares with **{parent.name}**, which knows the prep of "
            f"{_moment(parent.cutoff_at, zone)}."
            if parent.prep_version
            else f"**{parent.name}** was made before there was any prep."
        )
    return PrepSection("About this update", tuple(DetailItem("paragraph", t) for t in lines))


def _unchanged(delta: Delta) -> PrepSection:
    findings, sources = delta.findings_unchanged, delta.sources_unchanged
    said = (
        f"{findings} finding{'s' * (findings != 1)} and {sources} source{'s' * (sources != 1)} "
        "are as in your notebook and are not repeated here."
    )
    return PrepSection("Not changed", (DetailItem("paragraph", said),))


def _asked(one: DeltaItem) -> str:
    """The question without a second "Ask" in front of a name."""
    return re.sub(r"\AAsk (?=[A-Z])", "", one.ask)


def _delta_rail(delta: Delta) -> tuple[PrepSection, ...]:
    """Page 1: what is new and what to do about it, the most important first.

    What has not changed, and how the update was made, are for the detail pages.
    """
    sections = []
    for kind, title in _KIND_TITLES.items():
        items: list[DetailItem] = []
        for one in delta.items:
            if one.kind is not kind:
                continue
            items.append(DetailItem("bullet", one.says))
            # What is open is a question already; the detail has its reasons.
            if one.means and kind is not DeltaKind.OPEN:
                items.append(DetailItem("bullet", f"So: {one.means}"))
            if one.ask:
                items.append(DetailItem("bullet", f"Ask: {_asked(one)}"))
        if items:
            sections.append(PrepSection(title, tuple(items)))
    return tuple(sections)


def _delta_detail(delta: Delta) -> tuple[PrepSection, ...]:
    def lines(one: DeltaItem) -> Iterable[DetailItem]:
        if one.topic:
            yield DetailItem("subheading", one.topic)
        old = one.kind is DeltaKind.REMOVED
        yield DetailItem("bullet", f"**{'Was' if old else 'Now'}:** {one.says}")
        if one.before and one.kind not in (DeltaKind.REMOVED, DeltaKind.OPEN):
            yield DetailItem("bullet", f"**Before:** {one.before}.", 1)
        if one.means:
            yield DetailItem("bullet", f"**What it means:** {one.means}", 1)
        for option in one.options:
            yield DetailItem("bullet", f"**Way forward:** {option}", 1)
        if one.ask:
            yield DetailItem("bullet", f"**Ask:** {_asked(one)}", 1)
        if one.citations:
            yield DetailItem("bullet", f"**Source:** [{'; '.join(one.citations)}]", 1)

    sections = [
        PrepSection(title, tuple(line for one in found for line in lines(one)))
        for kind, title in _KIND_TITLES.items()
        if (found := [one for one in delta.items if one.kind is kind])
    ]
    return (*sections, _unchanged(delta))


#: So many statements of each kind stand on page 1 of an update, if there is room.
_UPDATE_ITEMS: Final = 12
#: Where an item on page 1 of an update is cut: a whole condition has to be readable there.
_UPDATE_ITEM_MAX: Final = 260


def _update_sections(
    seen: Occurrence, changes: Changes, parent: Edition | None, *, tags: bool
) -> tuple[PrepSection, ...]:
    groups = (
        ("Changed", [c for c in changes.items if c.old and c.new]),
        ("New", [c for c in changes.items if c.old is None]),
        ("No longer in the prep", [c for c in changes.items if c.new is None]),
    )
    sections = [
        PrepSection(title, _by_section(items, tags=tags)) for title, items in groups if items
    ]
    about = _about(seen, parent)
    # The rail has room for few items: it starts with what changed.
    return (about, *sections) if tags else (*sections, about)


def build_edition(
    seen: Occurrence,
    phase: EditionPhase,
    name: str,
    measure: Measure,
    *,
    changes: Changes | None = None,
    parent: Edition | None = None,
    delta: Delta | None = None,
    brief: str | None = None,
) -> NotebookLayout:
    """The primary is the ordinary notebook as it is today; an update has its layout too.

    `brief`: of a prep with layout codes, the brief that was admitted (`admitted_brief`).
    Without it, and for an update, such a prep has no notebook (`ContentHoldError`).

    `delta`: what the refresh found in its sources. With it the update tells that and nothing
    of the worker's new wording; without it (nobody compared) it tells the lines that differ.
    """
    if has_codes(seen.prep_markdown):
        if phase is EditionPhase.UPDATE:
            raise ContentHoldError("update_not_qualified")
        if brief is None:
            raise ContentHoldError("not_admitted")
        return replace(
            build_coded_notebook(seen.meeting, brief, measure, brief_sha256=None), name=name
        )
    # Without anything to tell apart there is nothing to update.
    if phase is EditionPhase.PRIMARY or (changes is None and delta is None):
        layout = build_regular_notebook(seen.meeting, seen.prep_markdown, measure)
        return NotebookLayout(
            name=name,
            title=layout.title,
            author=layout.author,
            subject=layout.subject,
            pages=layout.pages,
            detail_pages=layout.detail_pages,
        )
    zone = seen.meeting.timezone_name
    # The Meeting's own date is beside the title; the line has room for little else.
    as_of = _moment(seen.prep_recorded_at, zone).removeprefix(
        f"{seen.start_at.astimezone(ZoneInfo(zone)):%m/%d/%y} "
    )
    title = f"Prep Update {EN_DASH} {as_of}: {seen.meeting.title}"
    headed = NotebookMeeting(
        meeting_id=seen.meeting_id,
        title=title,
        start_at=seen.start_at,
        end_at=seen.meeting.end_at,
        timezone_name=zone,
    )
    if delta is not None:
        about = _about(seen, parent)
        return build_ordinary_notebook(
            headed,
            _delta_rail(delta),
            (*_delta_detail(delta), about),
            measure,
            name=name,
            item_max=_UPDATE_ITEM_MAX,
            most_items=_UPDATE_ITEMS,
        )
    told = changes or Changes((), only_form=False)
    return build_ordinary_notebook(
        headed,
        _update_sections(seen, told, parent, tags=False),
        _update_sections(seen, told, parent, tags=True),
        measure,
        name=name,
    )


# --------------------------------------------------------------- what may be said


def reading_role(edition: Edition) -> str:
    """How the handwriting readback may use this notebook.

    An update's own handwriting is read and filed under the same Meeting as its addendum.
    The Meeting's summary and transcript belong to the primary alone.
    """
    if not edition.state.settled:
        return "none"
    return "primary" if edition.phase is EditionPhase.PRIMARY else "addendum_ink_only"


def _stages(edition: Edition, policy: EditionPolicy) -> dict[str, object]:
    target = policy.target(edition.phase, edition.start_at)
    return {
        "edition_id": edition.edition_id,
        "phase": edition.phase.value,
        "state": edition.state.value,
        "reason": edition.reason,
        "parent_id": edition.parent_id,
        "built_from": {
            "meeting_version": edition.occurrence_version,
            "prep_version": edition.prep_version,
            "prep_sha256": edition.prep_sha256,
            "prep_run_id": edition.prep_run_id,
            "prep_recorded_at": edition.cutoff_at,
        },
        "prep_ready": edition.prep_version > 0,
        "nas": {
            "state": edition.nas_state,
            "version": edition.nas_version,
            "sha256": edition.pdf_sha256 if edition.nas_state == "verified" else None,
            "verified_at": edition.nas_verified_at,
        },
        "provider": {
            "possible_effect_at": edition.possible_effect_at,
            "acknowledged_at": edition.acknowledged_at,
        },
        "remote": {
            "confirmed_at": edition.confirmed_at,
            "last_seen": edition.remote_state.value,
            "last_checked_at": edition.remote_checked_at,
            "duplicates": edition.remote_twins,
        },
        "device": UNKNOWN,
        "target_at": target,
        "remote_by_target": None
        if edition.confirmed_at is None
        else edition.confirmed_at <= target,
        "attempts": edition.attempts,
        "next_attempt_at": edition.next_attempt_at,
        "reading": reading_role(edition),
        **({} if edition.layout is None else {"layout": dict(edition.layout)}),
    }


def held_refresh(
    seen: Occurrence,
    last: Edition,
    changes: Changes | None,
    policy: EditionPolicy,
    now: datetime,
    *,
    proven: bool = False,
    admitted: bool = True,
    refused: bool = False,
) -> HeldRefresh | None:
    """The current prep, when it is another than the notebook's and no update can tell it.

    `proven`: the refresh that wrote it found a change in its sources, against the very prep
    that the notebook shows. A layout or an order alone never proves one. `refused`: no update
    will be made of this prep, because no job wrote it, for example when somebody else did.
    `None`: there is nothing to hold, or an update is due and says it.
    """
    if not last.state.settled or seen.prep_version == last.prep_version:
        return None
    stays_unsaid = refused and changes is not None and changes.material
    if changes is not None and not stays_unsaid and (changes.material or not changes.unproven):
        return None
    if seen.prep_markdown is None:
        return None
    outcome = HeldOutcome.UNPROVEN_COMPARISON
    coded = has_codes(seen.prep_markdown)
    if stays_unsaid:
        outcome, reason = HeldOutcome.MATERIAL_CHANGE, "prep_not_admitted"
    elif changes is None:
        reason = "prior_prep_not_readable"
    elif last.prep_version == 0:
        # There was no prep, and now there is one: that needs no comparison.
        outcome, reason = HeldOutcome.MATERIAL_CHANGE, "first_prep_has_no_update_layout"
    elif proven:
        outcome, reason = HeldOutcome.MATERIAL_CHANGE, "update_not_qualified"
    else:
        reason = "coded_prep_not_comparable" if coded else "wording_not_comparable"
    return HeldRefresh(
        outcome=outcome,
        reason=reason,
        meeting_id=seen.meeting_id,
        meeting_version=seen.version,
        edition_id=last.edition_id,
        prior_prep_version=last.prep_version,
        prior_prep_run_id=last.prep_run_id,
        prior_sha256=last.prep_sha256,
        prior_recorded_at=last.cutoff_at,
        prep_version=seen.prep_version,
        prep_version_id=seen.prep_version_id,
        prep_run_id=seen.prep_run_id,
        prep_sha256=hashlib.sha256(seen.prep_markdown.encode()).hexdigest(),
        prep_recorded_at=seen.prep_recorded_at,
        prep_admitted=admitted,
        deadline_at=policy.target(EditionPhase.UPDATE, seen.start_at),
        start_at=seen.start_at,
        found_at=now,
    )


def stored_answer(seen: Occurrence, last: Edition) -> HeldRefresh | None:
    """What was stored of exactly the current prep, open or settled by a ruling."""
    if seen.prep_markdown is None:
        return None
    digest = hashlib.sha256(seen.prep_markdown.encode()).hexdigest()
    found = [
        held
        for held in last.held_refreshes
        if (held.prep_version, held.prep_sha256) == (seen.prep_version, digest)
        and (held.is_open or held.resolution == RULED_NO_CHANGE)
    ]
    return found[-1] if found else None


#: The one ending of a held refresh that also says that the notebook stands.
RULED_NO_CHANGE: Final = "ruled_no_change"


def _refresh(
    seen: Occurrence,
    last: Edition | None,
    changes: Changes | None,
    check: RefreshCheck | None,
    now: datetime,
    held: HeldRefresh | None,
) -> str:
    if last is None or not last.state.possibly_sent:
        return "nothing_delivered_yet"
    if last.state.unsettled:
        return "delivery_uncertain"
    if changes is not None and changes.material:
        return "material_change_not_delivered"
    if last.remote_state in (RemoteState.ABSENT, RemoteState.OTHER):
        return "delivered_notebook_not_there"
    if held is not None:
        return held.outcome.value if held.is_open else "no_change_verified"
    if last.prep_version == 0:
        return "no_prep"
    verified = (
        check is not None
        and check.meeting_id == seen.meeting_id
        and check.prep_version == seen.prep_version
        and check.every_source_checked
        and last.state is EditionState.CONFIRMED
        and last.remote_state in (RemoteState.PRESENT, RemoteState.CHANGED)
        and last.confirmed_at is not None
        and last.confirmed_at <= check.checked_at <= now
        and seen.prep_markdown is not None
        and check.prep_sha256 == hashlib.sha256(seen.prep_markdown.encode()).hexdigest()
        and check.source_cutoff_at is not None
        and check.source_cutoff_at <= check.checked_at
        and check.receipt_sha256 is not None
    )
    if check is None:
        return "not_checked"
    if not verified:
        return "not_verified"
    # The notebook's text stands, but not all it was read from: never called "no change".
    return "source_change_not_delivered" if check.sources_changed else "no_change_verified"


def occurrence_status(
    seen: Occurrence,
    editions: Sequence[Edition],
    policy: EditionPolicy,
    now: datetime,
    *,
    changes: Changes | None = None,
    check: RefreshCheck | None = None,
    wanted: bool = True,
    one_only: bool = False,
) -> dict[str, object]:
    """The read-only answer for one Meeting: ids, times and closed words, no name or text.

    `changes` compares the last sent edition's prep with the current one. `wanted`: the
    Meeting is one that gets a notebook, so a missing one is worth an alert. None is sent on
    a weekend, so a Meeting on one misses nothing. `one_only`: it gets no update, so none is late.
    """
    wanted = wanted and not is_weekend(seen.start_at)
    sent = [edition for edition in editions if edition.state.possibly_sent]
    primary = next((e for e in editions if e.phase is EditionPhase.PRIMARY), None)
    last = sent[-1] if sent else None
    current = schedule_digest(seen.meeting)
    alerts: list[str] = []
    cancelled = is_cancelled(seen)
    # What was stored knows more than the two texts: whether the sources proved a change.
    held = None if last is None else stored_answer(seen, last)
    recorded = held is not None
    if held is None and last is not None:
        held = held_refresh(seen, last, changes, policy, now)
    if held is not None and held.is_open and wanted and not cancelled:
        alerts.append(held.outcome.value)
    done = primary is not None and primary.state.settled
    if any(e.state.unsettled for e in sent):
        alerts.append("delivery_uncertain")
    if any(e.state is EditionState.HELD for e in editions):
        alerts.append("held")
    if any(e.remote_state is RemoteState.ABSENT for e in sent):
        alerts.append("remote_absent")
    if any(e.remote_state is RemoteState.OTHER for e in sent):
        alerts.append("remote_is_another")
    if any(e.remote_twins for e in sent):
        alerts.append("duplicate_notebook")
    if any(e.nas_state != "verified" for e in sent if e.edition_id != LEGACY_ID):
        alerts.append("nas_not_verified")
    if sent and (cancelled or any(e.schedule_digest not in ("", current) for e in sent)):
        alerts.append("sent_before_the_meeting_changed")
    if wanted and not cancelled and not done:
        target = policy.target(EditionPhase.PRIMARY, seen.start_at)
        if now >= seen.start_at:
            alerts.append("missed")
        elif now >= target:
            alerts.append("target_passed")
        elif now >= target - policy.at_risk:
            alerts.append("at_risk")
    late = now >= policy.target(EditionPhase.UPDATE, seen.start_at)
    due = wanted and not cancelled and late and not one_only
    if changes is not None and changes.material and due:
        alerts.append("update_target_passed")
    return {
        "schema": "notebook_occurrence_status_v1",
        "read_at": now,
        "meeting": {
            "meeting_id": seen.meeting_id,
            "version": seen.version,
            "cancelled": cancelled,
            "gets_a_notebook": wanted and not cancelled,
            "start_at": seen.start_at,
        },
        "prep": {
            "version": seen.prep_version,
            "present": seen.prep_version > 0,
            "recorded_at": seen.prep_recorded_at,
        },
        "editions": [_stages(edition, policy) for edition in editions],
        "refresh": _refresh(seen, last, changes, check, now, held),
        "held_refresh": None
        if held is None or not held.is_open
        else {
            **notice_of(held, held.passed(now)[-1]),
            "found_at": held.found_at if recorded else None,
            "told": [milestone.value for milestone in held.told],
            "recorded": recorded,
        },
        "device": UNKNOWN,
        "alerts": alerts,
    }

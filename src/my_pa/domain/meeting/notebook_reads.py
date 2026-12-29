"""Notebook reads: ink sets of a reMarkable notebook and client transcriptions (WP-RMNT-1).

Pure. Nothing here opens a file, a socket or a database; the rmapi adapter hands
over the `.rmdoc` archive's members and the application hands over a client's
submitted JSON.

**The ink set** (design T1). A `.rmdoc` is a zip of one document: `<doc>.content`
(the page order), `<doc>.pdf` (the document's own PDF, if it has one) and
`<doc>/<page id>.rm` (one per page with handwriting). The ink set is the sorted
list of (page id, SHA-256 of that `.rm`). Its digest (`ink_set_sha256`) is the
SHA-256, as compact JSON, of each `.rm`'s (1-based position, page id, SHA-256)
in position order (0 for a `.rm` of a deleted page). Positions are in it on
purpose (WP-RMNT-1 corrective cycle 1, D3): the design's id-and-hash digest
stays equal when a page is inserted before an inked page or pages are
reordered, and a read's `ink_pages`, PNGs and any transcription's page numbers
are positional. Any such move is a new ink set, so a new version. The page
count is deliberately *not* in it (corrective cycle 2, D4): a page added after
the last inked page moves no inked page, so it changes nothing a read or a
transcription refers to, and WP-RMNT-2's append adds exactly such pages. The
ink pages
are the 1-based positions, in the document's page order, of the pages that have
a `.rm`.

**my-pa's own pages** (WP-RMNT-2). `ink_set(..., own_pages=...)` takes the page
ids my-pa inserted itself (the Plaud summary pages it put in front). They are
not numbered: positions count the user's pages only, so a front insert moves no
position and the digest of identical ink is unchanged. Should one of them carry
a `.rm` (the user wrote on a summary page), the exclusion is dropped for that
whole download and every page is numbered: the digest then changes, which is
right, since that is new ink, and no ink is ever left out of the set. Each page
also keeps its `tablet_position` (its place in the document as the tablet shows
it), which is what the annotations PDF and a typed page label use.

Both `.content` formats are read:

* `formatVersion` 2: `cPages.pages`, each `{id, idx: {value}, redir?: {value},
  deleted?: {value}}`, ordered by `idx.value` (then id) with deleted pages
  dropped. `redir` is the PDF page the page shows; a page without one is a
  blank page inserted on the tablet.
* `formatVersion` 1 (or absent): `pages`, a list of ids in order, and
  `redirectionPageMap` (the PDF page of each, `-1` for an inserted page).

Anything else is `NotebookFormatError` with a closed code; the pull records
nothing for such a notebook rather than guess at its pages. One such case is
not an error (WP-RMNT-2b): a delivered notebook never opened on the tablet has
`pages` null, `pageCount` 0 and no `.rm`. That is `notebook_unopened`, which
every caller treats as "nothing to read yet" and retries on a later run.

**A transcription** (design T2) is the client's `notebook_transcription_v1`
document (the field set of `client-notebook-transcription-prompt.md`). It is
validated whole -- every key known, every page an ink page of the read, every
value bounded, the closed section and confidence sets -- and reduced to its
canonical JSON and digest, which is what makes a submit idempotent by content.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final

__all__ = [
    "CONFIDENCES",
    "MAX_CALL_PNG_BYTES",
    "MAX_INK_PAGES",
    "MAX_PAGES_PER_CALL",
    "MAX_PAGE_PNG_BYTES",
    "MAX_TRANSCRIPTION_BYTES",
    "MAX_TYPED_TEXT",
    "PAGES_SCHEMA",
    "PAGE_LONG_SIDES",
    "SECTIONS",
    "TRANSCRIPTION_SCHEMA",
    "DueNotebook",
    "EditionAtPath",
    "InkSet",
    "NotebookFormatError",
    "NotebookPage",
    "NotebookReadPage",
    "NotebookReadRecord",
    "NotebookReadStatus",
    "NotebookTranscriptionRecord",
    "PageImage",
    "TranscriptionError",
    "ValidTranscription",
    "document_id_of",
    "heading_of",
    "ink_set",
    "ink_set_digest",
    "transcription_markdown",
    "validate_transcription",
]

#: The client's transcription schema (the prompt's field set, unchanged).
TRANSCRIPTION_SCHEMA: Final = "notebook_transcription_v1"
#: The `notebooks.transcription.pages` answer's schema: the MCP transport matches
#: it to append one image block per page (`adapters/mcp/server.py`).
PAGES_SCHEMA: Final = "notebook_transcription_pages_v1"

#: At most this many pages per `pages` call; page through for more.
MAX_PAGES_PER_CALL: Final = 4
#: A notebook with more ink pages than this is not pulled (`too_many_ink_pages`).
MAX_INK_PAGES: Final = 200
#: The long side of a page PNG, tried in order until one fits `MAX_PAGE_PNG_BYTES`.
PAGE_LONG_SIDES: Final = (1600, 1280, 1024)
#: The hard cap of one stored page PNG (the table's CHECK says the same).
MAX_PAGE_PNG_BYTES: Final = 1_500_000
#: The hard cap of the PNG bytes one `pages` answer carries; pages past it are
#: left for the next call (`next_pages`), never truncated.
MAX_CALL_PNG_BYTES: Final = 4_000_000
#: The typed context text of one page (pdfium's text of the document's own PDF page).
MAX_TYPED_TEXT: Final = 8_000
#: The canonical JSON of one submitted transcription.
MAX_TRANSCRIPTION_BYTES: Final = 256_000

SECTIONS: Final = (
    "weekly_objectives",
    "daily_objectives",
    "open_action_items",
    "notes",
    "todo",
    "questions",
    "prep_margin",
)
CONFIDENCES: Final = ("high", "medium", "low")

_MAX_ENTRIES_PER_PAGE: Final = 500
_MAX_ENTRIES: Final = 2_000
_MAX_UNREADABLE: Final = 200
_MAX_TEXT: Final = 2_000
_MAX_NOTE: Final = 500
_MAX_PERSON: Final = 200
_MAX_ROW: Final = 16
_MAX_ITEM_ID: Final = 64
_MAX_PROJECT: Final = 64
_MAX_SOURCE_FILE: Final = 255
_MAX_TRANSCRIBER: Final = 200
_MAX_TRANSCRIBED_AT: Final = 40
_MAX_PAGE_ID: Final = 64
_MAX_RM_MEMBERS: Final = 2_000
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_PAGE_ID: Final = re.compile(r"[A-Za-z0-9-]{1,64}")


class NotebookReadStatus(StrEnum):
    """A read's state (design T4); `appended` and `failed` are the append step's (RMNT-2)."""

    PENDING = "pending"
    TRANSCRIBED = "transcribed"
    APPENDED = "appended"
    STALE = "stale"
    FAILED = "failed"


class NotebookFormatError(ValueError):
    """The archive is not a document this reads; `code` is closed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TranscriptionError(ValueError):
    """A submitted transcription is refused; `code` is closed, `field` names where."""

    def __init__(self, code: str, field: str) -> None:
        super().__init__(code)
        self.code = code
        self.field = field


@dataclass(frozen=True, slots=True)
class NotebookPage:
    """One page in the document's order: its id, positions and PDF page (0-based).

    `position` is the 1-based number among the user's pages (0 for a page my-pa
    inserted, module docstring); `tablet_position` its 1-based place among all
    live pages.
    """

    page_id: str
    position: int
    pdf_index: int | None
    tablet_position: int = 0


@dataclass(frozen=True, slots=True)
class InkSet:
    """The ink of one notebook download (module docstring)."""

    document_id: str
    pages: tuple[NotebookPage, ...]
    #: (page id, SHA-256 of its `.rm`), sorted by page id.
    ink: tuple[tuple[str, str], ...]
    #: The 1-based positions of the pages with ink, ascending.
    ink_pages: tuple[int, ...]
    sha256: str
    #: The member name of the document's own PDF, if the archive has one.
    pdf_member: str | None

    def at(self, position: int) -> NotebookPage:
        """The page at user `position` (module docstring); `KeyError` when none."""
        for page in self.pages:
            if page.position == position:
                return page
        raise KeyError(position)

    def tablet_position(self, position: int) -> int:
        """The tablet's 1-based place of the page at user `position`."""
        return self.at(position).tablet_position


def ink_set_digest(ink: Iterable[tuple[str, str]], *, positions: Mapping[str, int]) -> str:
    """The digest of each `.rm`'s (position, page id, SHA-256), in position order.

    `positions` maps a live page id to its 1-based position; a `.rm` of a page
    not in it (a deleted page) takes position 0.
    """
    entries = sorted((positions.get(page_id, 0), page_id, digest) for page_id, digest in ink)
    encoded = json.dumps([list(entry) for entry in entries], separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def _is_deleted(page: Mapping[str, object]) -> bool:
    deleted = page.get("deleted")
    if deleted is None:
        return False
    if isinstance(deleted, Mapping):
        value = deleted.get("value", 0)
        return bool(value) and value != 0
    return bool(deleted)


def _int_value(holder: object) -> int | None:
    if isinstance(holder, Mapping):
        holder = holder.get("value")
    if isinstance(holder, bool) or not isinstance(holder, int) or holder < 0:
        return None
    return holder


def _checked_page_id(value: object) -> str:
    if not isinstance(value, str) or not _PAGE_ID.fullmatch(value):
        raise NotebookFormatError("content_unreadable")
    return value


def _ordered_pages(content: Mapping[str, object]) -> tuple[NotebookPage, ...]:
    version = content.get("formatVersion", 1)
    if version == 2:
        c_pages = content.get("cPages")
        raw = c_pages.get("pages") if isinstance(c_pages, Mapping) else None
        if not isinstance(raw, list):
            raise NotebookFormatError("content_unreadable")
        live: list[tuple[str, str, int | None]] = []
        for page in raw:
            if not isinstance(page, Mapping):
                raise NotebookFormatError("content_unreadable")
            if _is_deleted(page):
                continue
            idx = page.get("idx")
            order = idx.get("value") if isinstance(idx, Mapping) else None
            if not isinstance(order, str):
                raise NotebookFormatError("content_unreadable")
            live.append((order, _checked_page_id(page.get("id")), _int_value(page.get("redir"))))
        live.sort(key=lambda entry: (entry[0], entry[1]))
        return tuple(
            NotebookPage(
                page_id=page_id, position=index + 1, pdf_index=pdf, tablet_position=index + 1
            )
            for index, (_order, page_id, pdf) in enumerate(live)
        )
    if version == 1:
        ids = content.get("pages")
        if not isinstance(ids, list):
            raise NotebookFormatError("content_unreadable")
        redirect = content.get("redirectionPageMap")
        if redirect is None:
            redirect = list(range(len(ids)))
        if not isinstance(redirect, list) or len(redirect) != len(ids):
            raise NotebookFormatError("content_unreadable")
        pages = []
        for index, (page_id, pdf) in enumerate(zip(ids, redirect, strict=True)):
            pdf_index = pdf if isinstance(pdf, int) and not isinstance(pdf, bool) else None
            pages.append(
                NotebookPage(
                    page_id=_checked_page_id(page_id),
                    position=index + 1,
                    pdf_index=pdf_index if pdf_index is not None and pdf_index >= 0 else None,
                    tablet_position=index + 1,
                )
            )
        return tuple(pages)
    raise NotebookFormatError("content_format_unknown")


def _numbered(
    pages: tuple[NotebookPage, ...], own_pages: frozenset[str], inked: set[str]
) -> tuple[NotebookPage, ...]:
    """Number the user's pages, skipping my-pa's own unless one of them has ink."""
    if not own_pages or own_pages & inked:
        return pages
    numbered: list[NotebookPage] = []
    position = 0
    for page in pages:
        if page.page_id in own_pages:
            numbered.append(
                NotebookPage(page.page_id, 0, page.pdf_index, tablet_position=page.tablet_position)
            )
            continue
        position += 1
        numbered.append(
            NotebookPage(
                page.page_id, position, page.pdf_index, tablet_position=page.tablet_position
            )
        )
    return tuple(numbered)


def _is_unopened(content: Mapping[str, object]) -> bool:
    """A delivered PDF the tablet never opened: `fileType` pdf, no page list, `pageCount` 0.

    The cloud keeps such a document's `.content` as uploaded: `pages` null (or
    absent), no `cPages.pages` and `pageCount` 0 (WP-RMNT-2b, seen on 16
    delivered notebooks). Not malformed, just not laid out yet: the caller
    also requires that no `.rm` member exists, and anything else that lacks a
    page list stays `content_unreadable`.
    """
    if content.get("fileType") != "pdf":
        return False
    page_count = content.get("pageCount")
    if isinstance(page_count, bool) or page_count != 0:
        return False
    if content.get("pages") is not None:
        return False
    c_pages = content.get("cPages")
    if c_pages is None:
        return True
    return isinstance(c_pages, Mapping) and c_pages.get("pages") is None


def document_id_of(members: Mapping[str, bytes]) -> str:
    """The document id of one `.rmdoc` (its single top-level `.content`)."""
    contents = [name for name in members if "/" not in name and name.endswith(".content")]
    if len(contents) != 1:
        raise NotebookFormatError("content_missing")
    document_id = contents[0][: -len(".content")]
    if not _PAGE_ID.fullmatch(document_id):
        raise NotebookFormatError("content_missing")
    return document_id


def ink_set(members: Mapping[str, bytes], *, own_pages: frozenset[str] = frozenset()) -> InkSet:
    """The ink set of one `.rmdoc`'s members (name -> bytes); `NotebookFormatError` if not one.

    `own_pages`: the page ids my-pa inserted (module docstring), not numbered.
    """
    document_id = document_id_of(members)
    try:
        content = json.loads(members[f"{document_id}.content"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise NotebookFormatError("content_unreadable") from None
    if not isinstance(content, Mapping):
        raise NotebookFormatError("content_unreadable")
    prefix = f"{document_id}/"
    if _is_unopened(content) and not any(
        name.startswith(prefix) and name.endswith(".rm") for name in members
    ):
        raise NotebookFormatError("notebook_unopened")
    pages = _ordered_pages(content)
    ink: list[tuple[str, str]] = []
    for name, data in members.items():
        if not (name.startswith(prefix) and name.endswith(".rm")):
            continue
        page_id = name[len(prefix) : -len(".rm")]
        if "/" in page_id or not _PAGE_ID.fullmatch(page_id):
            raise NotebookFormatError("content_unreadable")
        ink.append((page_id, hashlib.sha256(data).hexdigest()))
    if len(ink) > _MAX_RM_MEMBERS:
        raise NotebookFormatError("too_many_ink_pages")
    ink.sort()
    inked = {page_id for page_id, _ in ink}
    pages = _numbered(pages, own_pages, inked)
    ink_pages = tuple(page.position for page in pages if page.page_id in inked)
    pdf_member = f"{document_id}.pdf"
    return InkSet(
        document_id=document_id,
        pages=pages,
        ink=tuple(ink),
        ink_pages=ink_pages,
        sha256=ink_set_digest(
            ink,
            positions={page.page_id: page.position for page in pages if page.position},
        ),
        pdf_member=pdf_member if pdf_member in members else None,
    )


def heading_of(typed_text: str) -> str | None:
    """The page's first non-empty typed line (a Field Notes page's team member), bounded."""
    for line in typed_text.splitlines():
        stripped = " ".join(line.split())
        if stripped:
            return stripped[:120]
    return None


# ---- transcriptions -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ValidTranscription:
    """A validated transcription: its canonical JSON, digest and size."""

    canonical: str
    sha256: str
    document: Mapping[str, object]
    entry_count: int
    pages: tuple[int, ...]


_TOP_KEYS: Final = frozenset(
    {
        "schema",
        "source_file",
        "source_sha256",
        "transcribed_at",
        "transcriber",
        "pages",
        "unreadable",
    }
)
_PAGE_KEYS: Final = frozenset({"page", "person", "entries"})
_ENTRY_KEYS: Final = frozenset(
    {
        "section",
        "row",
        "item_id",
        "text",
        "project",
        "blocked",
        "done",
        "cancel",
        "confidence",
    }
)
_UNREADABLE_KEYS: Final = frozenset({"page", "note"})


def _has_control(text: str) -> bool:
    return any((ord(char) < 32 and char not in "\n\t") or ord(char) == 127 for char in text)


def _optional_text(value: object, limit: int, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or _has_control(value):
        raise TranscriptionError("invalid_field", field)
    return value


def _flag(value: object, field: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise TranscriptionError("invalid_field", field)
    return value


def _page_number(value: object, ink_pages: frozenset[int], field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TranscriptionError("invalid_field", field)
    if value not in ink_pages:
        raise TranscriptionError("not_ink_page", field)
    return value


def _entry(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping) or set(raw) - _ENTRY_KEYS:
        raise TranscriptionError("invalid_field", "entries")
    section = raw.get("section")
    if section not in SECTIONS:
        raise TranscriptionError("invalid_field", "section")
    confidence = raw.get("confidence")
    if confidence not in CONFIDENCES:
        raise TranscriptionError("invalid_field", "confidence")
    row = _optional_text(raw.get("row"), _MAX_ROW, "row")
    item_id = _optional_text(raw.get("item_id"), _MAX_ITEM_ID, "item_id")
    blocked = _flag(raw.get("blocked"), "blocked")
    done = _flag(raw.get("done"), "done")
    cancel = _flag(raw.get("cancel"), "cancel")
    text = _optional_text(raw.get("text"), _MAX_TEXT, "text")
    if text is not None and not text.strip():
        text = None
    # A tick with no writing beside it is a whole entry: the mark says what
    # happened and the row or item says to what. Anything else needs text.
    if text is None and not ((blocked or done or cancel) and (row or item_id)):
        raise TranscriptionError("invalid_field", "text")
    return {
        "section": section,
        "row": row,
        "item_id": item_id,
        "text": text,
        "project": _optional_text(raw.get("project"), _MAX_PROJECT, "project"),
        "blocked": blocked,
        "done": done,
        "cancel": cancel,
        "confidence": confidence,
    }


def validate_transcription(document: object, *, ink_pages: Sequence[int]) -> ValidTranscription:
    """Validate a `notebook_transcription_v1` document against one read's ink pages."""
    if not isinstance(document, Mapping):
        raise TranscriptionError("invalid_field", "transcription")
    if set(document) - _TOP_KEYS:
        raise TranscriptionError("invalid_field", "transcription")
    if document.get("schema") != TRANSCRIPTION_SCHEMA:
        raise TranscriptionError("invalid_field", "schema")
    allowed = frozenset(ink_pages)
    source_sha = document.get("source_sha256")
    if source_sha is not None and (
        not isinstance(source_sha, str) or not _SHA256.fullmatch(source_sha)
    ):
        raise TranscriptionError("invalid_field", "source_sha256")
    raw_pages = document.get("pages")
    if not isinstance(raw_pages, list) or len(raw_pages) > MAX_INK_PAGES:
        raise TranscriptionError("invalid_field", "pages")
    pages: list[dict[str, object]] = []
    seen: set[int] = set()
    total = 0
    for raw in raw_pages:
        if not isinstance(raw, Mapping) or set(raw) - _PAGE_KEYS:
            raise TranscriptionError("invalid_field", "pages")
        number = _page_number(raw.get("page"), allowed, "page")
        if number in seen:
            raise TranscriptionError("invalid_field", "page")
        seen.add(number)
        entries = raw.get("entries", [])
        if not isinstance(entries, list) or len(entries) > _MAX_ENTRIES_PER_PAGE:
            raise TranscriptionError("invalid_field", "entries")
        total += len(entries)
        if total > _MAX_ENTRIES:
            raise TranscriptionError("too_large", "entries")
        pages.append(
            {
                "page": number,
                "person": _optional_text(raw.get("person"), _MAX_PERSON, "person"),
                "entries": [_entry(entry) for entry in entries],
            }
        )
    raw_unreadable = document.get("unreadable", [])
    if not isinstance(raw_unreadable, list) or len(raw_unreadable) > _MAX_UNREADABLE:
        raise TranscriptionError("invalid_field", "unreadable")
    unreadable = []
    for raw in raw_unreadable:
        if not isinstance(raw, Mapping) or set(raw) - _UNREADABLE_KEYS:
            raise TranscriptionError("invalid_field", "unreadable")
        unreadable.append(
            {
                "page": _page_number(raw.get("page"), allowed, "page"),
                "note": _optional_text(raw.get("note"), _MAX_NOTE, "note"),
            }
        )
    if not pages and not unreadable:
        raise TranscriptionError("invalid_field", "pages")
    pages.sort(key=lambda page: page["page"])  # type: ignore[arg-type,return-value]
    canonical_document: dict[str, object] = {
        "schema": TRANSCRIPTION_SCHEMA,
        "source_file": _optional_text(document.get("source_file"), _MAX_SOURCE_FILE, "source_file"),
        "source_sha256": source_sha,
        "transcribed_at": _optional_text(
            document.get("transcribed_at"), _MAX_TRANSCRIBED_AT, "transcribed_at"
        ),
        "transcriber": _optional_text(document.get("transcriber"), _MAX_TRANSCRIBER, "transcriber"),
        "pages": pages,
        "unreadable": unreadable,
    }
    canonical = json.dumps(
        canonical_document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    if len(canonical.encode("utf-8")) > MAX_TRANSCRIPTION_BYTES:
        raise TranscriptionError("too_large", "transcription")
    # The digest (the replay key) leaves out `transcribed_at`: a client that
    # restamps the time on a retry replays rather than storing a second row.
    keyed = json.dumps(
        {key: value for key, value in canonical_document.items() if key != "transcribed_at"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return ValidTranscription(
        canonical=canonical,
        sha256=hashlib.sha256(keyed.encode("utf-8")).hexdigest(),
        document=canonical_document,
        entry_count=total,
        pages=tuple(sorted(seen)),
    )


def transcription_markdown(
    document: Mapping[str, object], *, title: str, version: int, client: str
) -> str:
    """A short readable rendering of a validated transcription, by page and person."""
    lines = [f"# Transcription: {title}", "", f"Version {version}, by {client}.", ""]
    pages = document.get("pages")
    for page in pages if isinstance(pages, list) else []:
        if not isinstance(page, Mapping):
            continue
        person = page.get("person")
        heading = f"## Page {page.get('page')}"
        if isinstance(person, str) and person:
            heading += f" - {person}"
        lines += [heading, ""]
        entries = page.get("entries")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, Mapping):
                continue
            marks = [name.upper() for name in ("blocked", "done", "cancel") if entry.get(name)]
            parts = [f"[{entry.get('section')}]"]
            if entry.get("row"):
                parts.append(str(entry.get("row")))
            if entry.get("item_id"):
                parts.append(str(entry.get("item_id")))
            if entry.get("text"):
                parts.append(str(entry.get("text")))
            if entry.get("project"):
                parts.append(f"({entry.get('project')})")
            if marks:
                parts.append(" ".join(marks))
            if entry.get("confidence") == "low":
                parts.append("(low confidence)")
            lines.append("- " + " ".join(parts))
        lines.append("")
    unreadable = document.get("unreadable")
    if isinstance(unreadable, list) and unreadable:
        lines += ["## Unreadable", ""]
        for item in unreadable:
            if isinstance(item, Mapping):
                lines.append(f"- page {item.get('page')}: {item.get('note') or ''}".rstrip())
        lines.append("")
    return "\n".join(lines)


# ---- stored records --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DueNotebook:
    """A delivered notebook to read: a Meeting's inside the pull window, or a daily report's.

    A daily report's (`operating_date`) has no Meeting; it is the one cloud document, with
    the one PDF, that its delivery recorded, and is read as long as it exists.
    """

    meeting_id: str | None
    remote_path: str
    title: str
    start_at: datetime
    end_at: datetime
    timezone_name: str | None
    operating_date: date | None = None
    document_id: str | None = None
    pdf_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class EditionAtPath:
    """The immutable notebook edition that has a cloud path (MPI-DDEP), as it was confirmed.

    It is read like every notebook, but only when the document there is exactly this one, and
    nothing is ever written into it.
    """

    edition_id: str
    meeting_id: str
    #: The cloud's own id of the document that was read back when it was confirmed.
    document_id: str | None
    #: Another ledger, the older step's or the daily report's, has the same path as well.
    also_older: bool


@dataclass(frozen=True, slots=True)
class NotebookReadRecord:
    """One stored read (`meeting_notebook_reads`), without its page images."""

    read_id: str
    meeting_id: str | None
    remote_path: str
    notebook_name: str
    version: int
    status: NotebookReadStatus
    reason_code: str | None
    ink_set_sha256: str
    ink_pages: tuple[int, ...]
    page_count: int
    document_id: str
    remote_modified_client: str | None
    annotations_sha256: str
    nas_folder: str | None
    exported_transcription_id: str | None
    created_at: datetime
    updated_at: datetime
    #: The Meeting's title and start, joined on read for the client listing.
    meeting_title: str | None = None
    meeting_start_at: datetime | None = None
    #: A permanent refusal of the page copy, and the export pass's last try.
    nas_refusal: str | None = None
    export_attempted_at: datetime | None = None
    #: The Meeting's own time zone, joined on read (the typed pages' header).
    meeting_timezone: str | None = None
    #: WP-RMNT-2: what the append step put into the notebook, if anything.
    appended_transcription_id: str | None = None
    appended_first_page: int | None = None
    appended_page_count: int | None = None
    #: A daily report's notebook instead of a Meeting's: its day, and for each page to read
    #: its printed page and where its ink lies (`application.daily_notebook_feedback`).
    operating_date: date | None = None
    daily_pages: Sequence[Mapping[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class NotebookReadPage:
    """One ink page of a read: its 1-based position (`number`), the PNG and its typed context."""

    number: int
    png: bytes = field(repr=False)
    png_sha256: str
    width: int
    height: int
    typed_text: str = field(repr=False)
    heading: str | None


@dataclass(frozen=True, slots=True)
class PageImage:
    """One rendered page of the annotations PDF: 1-based position, PNG, digest and size."""

    position: int
    png: bytes = field(repr=False)
    sha256: str
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class NotebookTranscriptionRecord:
    """One stored client submission (`meeting_notebook_transcriptions`)."""

    transcription_id: str
    read_id: str
    version: int
    ink_set_sha256: str
    client_id: str
    document: Mapping[str, object] = field(repr=False)
    document_sha256: str
    entry_count: int
    created_at: datetime

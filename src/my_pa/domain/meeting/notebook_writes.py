"""Writing back into a reMarkable notebook: the typed pages my-pa adds (WP-RMNT-2).

Pure. Nothing here opens a file, a socket or a database, draws a PDF or makes
an id: the application hands over the `.rmdoc` members, the rendered PDF and
the fresh UUIDs, and the renderer (`infrastructure.meeting_notebooks.typed_pages`)
draws the items built here.

**Two writes** (design T3 and "Plaud summary as page 1"):

* *The transcription append* adds typed "Transcription" pages at the END of a
  notebook. Only the document's own PDF changes (`rmapi put --content-only`):
  the `.content`, every page id and every `.rm` stay as they are, so the ink
  digest (`notebook_reads.ink_set`) is unchanged and an appended read stays
  `appended`. Those pages are recognised again by their footer
  (`TRANSCRIPTION_MARKER`), which is how a re-transcription replaces them
  instead of stacking.
* *The summary insert* puts the Meeting's Plaud summary in FRONT as typed
  pages. The ink is bound to page ids that `redir` to PDF page indexes, so a
  plain PDF swap would move every stroke onto the wrong page; instead the
  `.rmdoc` is rebuilt (`rebuild_front`): a new document id, the summary pages
  first with new page ids whose `idx` sorts before every existing page, every
  existing page's `redir` shifted by the number of pages added, `.pagedata`
  prepended and every `.rm` copied byte for byte. The new page ids are
  recorded so the pull does not number them (`notebook_reads` module
  docstring), and a revised summary replaces exactly those pages.

**A Plaud summary** (`is_plaud_summary`) is a Meeting note whose markdown has a
`Plaud Summary` heading or a `plaud://` link, the shape the Plaud client
publishes. `clean_summary` strips the `plaud://` cards, the Recording Details
block and anything a bot appended after it (a dated `## ... · mm/dd/yy`
notebook section or `### Handwritten Notes`), as the 2026-12-05 pilot did.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from my_pa.domain.meeting.notebook_reads import (
    InkSet,
    NotebookFormatError,
    document_id_of,
)

__all__ = [
    "MAX_SUMMARY_CHARACTERS",
    "MAX_SUMMARY_PAGES",
    "MAX_TRANSCRIPTION_PAGES",
    "SECTION_LABELS",
    "SUMMARY_FOOTER",
    "SUMMARY_MARKER",
    "TRANSCRIPTION_MARKER",
    "LayoutItem",
    "NotebookWriteError",
    "NotebookWriteState",
    "clean_summary",
    "ink_sequence",
    "is_plaud_summary",
    "is_transcription_page",
    "printed_titles",
    "rebuild_front",
    "summary_digest",
    "summary_items",
    "trailing_marked",
    "transcription_footer",
    "transcription_items",
]

#: The footer of every summary page; its presence on page 1 means "already has one".
SUMMARY_MARKER: Final = "PLAUD SUMMARY"
SUMMARY_FOOTER: Final = "PLAUD SUMMARY  /  TYPED BY MY PA"
#: Text every transcription page carries in its footer (and a user page never does).
TRANSCRIPTION_MARKER: Final = "NOT HANDWRITING"
#: The whole phrase a transcription page is recognised by: the marker, then
#: `TYPED BY MY PA` (any dash between). It opens the footer, so a long client
#: id can never truncate it away (only the client segment is cut).
_TYPED_PHRASE: Final = re.compile(r"NOT HANDWRITING\W{1,8}TYPED BY MY PA")
#: Bounds: summary pages are numbered `a` + one letter, so at most 26 fit before
#: an existing page; 20 is the cap. A summary longer than that is not inserted.
MAX_SUMMARY_PAGES: Final = 20
MAX_TRANSCRIPTION_PAGES: Final = 60
MAX_SUMMARY_CHARACTERS: Final = 200_000
#: The `.content` CRDT timestamp the pilot wrote on every value it set.
_TIMESTAMP: Final = "1:3"
_PAGE_ID: Final = re.compile(r"[A-Za-z0-9-]{1,64}")
_MAX_PAGEDATA_LINES: Final = 5_000

#: A transcription's section keys as printed (the pilot's labels, plus the rest).
SECTION_LABELS: Final[Mapping[str, str]] = {
    "weekly_objectives": "WEEKLY OBJECTIVES",
    "daily_objectives": "DAILY OBJECTIVES",
    "open_action_items": "OPEN ACTION ITEMS",
    "notes": "NOTES / SUPPORT / BLOCKERS",
    "todo": "TO-DO",
    "questions": "QUESTIONS",
    "prep_margin": "PREP MARGIN",
}


class NotebookWriteError(ValueError):
    """A write is refused before anything is uploaded; `code` is closed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class NotebookWriteState:
    """What my-pa wrote into one notebook (`meeting_notebook_writes`).

    `summary_page_ids`: the summary pages in front now; `pending_page_ids`: an
    insert's new ids, recorded before the upload; `blocked_reason`: set when a
    write could not be verified, and every further write waits for the
    operator; `summary_blocked_reason`: a refusal of the summary insert only
    (the append still runs).
    """

    remote_path: str
    meeting_id: str
    summary_page_ids: tuple[str, ...] = ()
    pending_page_ids: tuple[str, ...] = ()
    summary_sha256: str | None = None
    summary_source: str | None = None
    summary_document_id: str | None = None
    blocked_reason: str | None = None
    summary_blocked_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LayoutItem:
    """One block of a typed page: `bar` (a shaded heading), `sub`, `bullet`, `para`, `entry`."""

    kind: str
    text: str


# ---- the Plaud summary ------------------------------------------------------------------

_SUMMARY_HEADING: Final = re.compile(r"^#{1,4}\s*plaud summary\b", re.IGNORECASE | re.MULTILINE)
_BOT_SECTION: Final = re.compile(r"^##\s+.+·\s*\d\d/\d\d/\d\d")
_LINK: Final = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_TABLE_RULE: Final = re.compile(r"^\|[\s:|-]+\|$")


def is_plaud_summary(markdown: str) -> bool:
    """A Meeting note the Plaud client published: it has a `Plaud Summary` heading.

    A `plaud://` link alone is not enough (a note that only points at a
    recording is not its summary).
    """
    return bool(_SUMMARY_HEADING.search(markdown))


def clean_summary(markdown: str) -> tuple[str, ...]:
    """The summary's lines without Plaud cards, Recording Details or bot sections."""
    out: list[str] = []
    skipping = False
    for line in markdown.splitlines():
        stripped = line.strip()
        if _BOT_SECTION.match(stripped) or stripped.startswith("### Handwritten Notes"):
            break
        if "plaud://" in stripped or stripped == "---":
            continue
        if _SUMMARY_HEADING.match(stripped):
            continue
        if stripped.startswith("## Recording Details"):
            skipping = True
            continue
        if skipping:
            if stripped.startswith("#"):
                skipping = False
            else:
                continue
        out.append(_LINK.sub(r"\1", stripped))
    return tuple(out)


def summary_items(lines: Sequence[str]) -> tuple[LayoutItem, ...]:
    """The summary's blocks (the pilot's `render_summary` reading of the markdown)."""
    items: list[LayoutItem] = []
    for line in lines:
        if not line:
            continue
        if line.startswith("# "):
            items.append(LayoutItem("sub", line[2:]))
        elif line.startswith("## "):
            items.append(LayoutItem("bar", line[3:]))
        elif line.startswith(("### ", "#### ")):
            items.append(LayoutItem("sub", line.lstrip("#").strip()))
        elif re.match(r"^[-*]\s", line):
            items.append(LayoutItem("bullet", line[2:]))
        elif re.match(r"^\d+\.\s", line):
            items.append(LayoutItem("bullet", line))
        elif line.startswith("|"):
            if _TABLE_RULE.match(line):
                continue
            cells = " · ".join(cell.strip() for cell in line.strip("|").split("|"))
            items.append(LayoutItem("bullet", cells))
        else:
            items.append(LayoutItem("para", line))
    return tuple(items)


def summary_digest(items: Sequence[LayoutItem]) -> str:
    """What makes two summaries the same insert: the SHA-256 of their blocks."""
    encoded = json.dumps(
        [[item.kind, item.text] for item in items], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ---- the transcription pages ------------------------------------------------------------

_ROW: Final = re.compile(r"^\s*(\+\s*)?(\d\d)\s{2,}(\S.*?)(\s{2,}|$)")


def printed_titles(typed_text: str) -> dict[tuple[str, str], str]:
    """(section, row) -> the printed item title on a Field Notes page (the pilot's `titles`)."""
    titles: dict[tuple[str, str], str] = {}
    section: str | None = None
    for line in typed_text.splitlines():
        upper = line.strip().upper()
        for key, label in SECTION_LABELS.items():
            if upper.startswith(label.split(" /")[0]):
                section = key
        match = _ROW.match(line)
        if match and section:
            row = ("+" if match.group(1) else "") + match.group(2)
            title = match.group(3).strip()
            if not title.lower().startswith("new commitment"):
                titles[(section, row)] = title
    return titles


def _entry_line(entry: Mapping[str, object], printed: Mapping[tuple[str, str], str]) -> str:
    section = str(entry.get("section"))
    row = str(entry.get("row") or "")
    head = " · ".join(
        part
        for part in (row, str(entry.get("item_id") or ""), str(entry.get("project") or ""))
        if part
    )
    title = printed.get((section, row.replace(" ", "")))
    body = str(entry.get("text") or "").strip()
    line = head
    if title:
        line += f" — {title}" if line else title
    if body:
        joiner = " — handwritten: " if title else " — "
        line = f"{line}{joiner}{body}" if line else body
    marks = [
        label
        for label, key in (("DONE", "done"), ("BLOCKED", "blocked"), ("CANCEL", "cancel"))
        if entry.get(key)
    ]
    if marks:
        line += "  [" + ", ".join(marks) + "]"
    confidence = entry.get("confidence")
    if confidence not in (None, "high"):
        line += f"  ({confidence} confidence)"
    return line


def transcription_items(
    document: Mapping[str, object],
    *,
    tablet_pages: Mapping[int, int],
    typed_texts: Mapping[int, str],
) -> tuple[LayoutItem, ...]:
    """A validated transcription as blocks, by page and person (the pilot's layout).

    `tablet_pages` maps a read's page number to the page the tablet shows it
    as; `typed_texts` a page number to its typed text (for the printed titles).
    `[?]` and `[illegible]` are kept as written.
    """
    items: list[LayoutItem] = []
    pages = document.get("pages")
    for page in pages if isinstance(pages, list) else []:
        if not isinstance(page, Mapping):
            continue
        number = page.get("page")
        if not isinstance(number, int):
            continue
        label = f"Page {tablet_pages.get(number, number)}"
        person = page.get("person")
        if isinstance(person, str) and person:
            label += f"  ·  {person}"
        items.append(LayoutItem("bar", label))
        printed = printed_titles(typed_texts.get(number, ""))
        current: str | None = None
        entries = page.get("entries")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, Mapping):
                continue
            section = str(entry.get("section"))
            if section != current:
                current = section
                items.append(LayoutItem("sub", SECTION_LABELS.get(section, section).title()))
            items.append(LayoutItem("entry", _entry_line(entry, printed)))
    unreadable = document.get("unreadable")
    if isinstance(unreadable, list) and unreadable:
        items.append(LayoutItem("bar", "Unreadable"))
        for item in unreadable:
            if isinstance(item, Mapping):
                number = item.get("page")
                shown = tablet_pages.get(number, number) if isinstance(number, int) else number
                items.append(
                    LayoutItem("entry", f"Page {shown}: {item.get('note') or ''}".rstrip())
                )
    return tuple(items)


def transcription_footer(client: str, version: int) -> str:
    """The typed-page marker first, then `TRANSCRIPTION / v{version} / {client}`.

    The marker leads so the renderer's truncation of a long footer can only
    ever cut the client id (the last segment), never the marker.
    """
    return f"{TRANSCRIPTION_MARKER} — TYPED BY MY PA  /  TRANSCRIPTION  /  v{version}  /  {client}"


def is_transcription_page(text: str) -> bool:
    """A page my-pa (or the 2026-12-05 pilot) typed: its footer's whole marker phrase."""
    return bool(_TYPED_PHRASE.search(text))


def trailing_marked(texts: Sequence[str], marker: str) -> int:
    """How many pages at the end of a PDF carry `marker` (its trailing typed block).

    For the transcription marker the whole footer phrase is required
    (`is_transcription_page`), not the bare words anywhere on the page.
    """
    count = 0
    for text in reversed(texts):
        matched = is_transcription_page(text) if marker == TRANSCRIPTION_MARKER else marker in text
        if not matched:
            break
        count += 1
    return count


# ---- ink, positionally ------------------------------------------------------------------


def ink_sequence(ink: InkSet) -> tuple[str, ...]:
    """Each `.rm`'s SHA-256 in tablet order, page ids and positions left out.

    Only for telling *why* a verify failed: equal sequences with unequal
    digests mean the cloud renamed the pages (the ink itself is intact).
    """
    places = {page.page_id: page.tablet_position for page in ink.pages}
    return tuple(
        digest
        for _place, _page_id, digest in sorted(
            (places.get(page_id, 10_000), page_id, digest) for page_id, digest in ink.ink
        )
    )


# ---- the front rebuild ------------------------------------------------------------------


def _value(holder: object) -> object:
    return holder.get("value") if isinstance(holder, Mapping) else holder


def _redir(page: Mapping[str, object]) -> int | None:
    if "redir" not in page:
        return None
    value = _value(page["redir"])
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise NotebookWriteError("content_unreadable")
    return value


def _front_index(index: int) -> str:
    return "a" + chr(ord("a") + index)


def _rebuild_v2(
    content: dict[str, object],
    *,
    old_front: Sequence[str],
    old_pdf_front: int,
    page_ids: Sequence[str],
    pdf_pages: int,
) -> None:
    c_pages = content.get("cPages")
    pages = c_pages.get("pages") if isinstance(c_pages, dict) else None
    if not isinstance(c_pages, dict) or not isinstance(pages, list):
        raise NotebookWriteError("content_unreadable")
    dropped = set(old_front)
    if not dropped <= {page.get("id") for page in pages if isinstance(page, dict)}:
        raise NotebookWriteError("summary_pages_missing")
    kept: list[dict[str, object]] = []
    found: list[int] = []
    named: list[int | None] = []
    for page in pages:
        if not isinstance(page, dict):
            raise NotebookWriteError("content_unreadable")
        redir = _redir(page)
        if page.get("id") in dropped:
            found.append(-1 if redir is None else redir)
            continue
        order = _value(page.get("idx"))
        if not isinstance(order, str) or order < "b":
            # Only pages after my-pa's own front pages are known to sort after
            # `a?`; anything else would interleave with the summary.
            raise NotebookWriteError("front_order_unknown")
        named.append(redir)
        if redir is not None:
            if redir < old_pdf_front:
                raise NotebookWriteError("front_redir_conflict")
            page["redir"] = {
                "timestamp": _TIMESTAMP,
                "value": redir - old_pdf_front + len(page_ids),
            }
        kept.append(page)
    if sorted(found) != list(range(old_pdf_front)) or len(found) != len(old_front):
        raise NotebookWriteError("summary_pages_missing")
    _check_covered(
        [*found, *named],
        old_pdf_pages=pdf_pages - len(page_ids) + old_pdf_front,
    )
    front: list[dict[str, object]] = [
        {
            "id": page_id,
            "idx": {"timestamp": _TIMESTAMP, "value": _front_index(index)},
            "redir": {"timestamp": _TIMESTAMP, "value": index},
        }
        for index, page_id in enumerate(page_ids)
    ]
    c_pages["pages"] = front + kept
    c_pages["original"] = {"timestamp": _TIMESTAMP, "value": pdf_pages}
    if "originalPageCount" in content:
        content["originalPageCount"] = pdf_pages
    live = [page for page in front + kept if not _deleted(page)]
    content["pageCount"] = len(live)


def _check_covered(redirs: Sequence[int | None], *, old_pdf_pages: int) -> None:
    """Every page of the old PDF is named by exactly one page (`content_incomplete`).

    A `.content` that leaves a PDF page out (or names one twice) is not one
    the rebuild understands: its shifted pages could not be checked.
    """
    named = sorted(redir for redir in redirs if redir is not None and redir >= 0)
    if named != list(range(old_pdf_pages)):
        raise NotebookWriteError("content_incomplete")


def _deleted(page: Mapping[str, object]) -> bool:
    value = _value(page.get("deleted"))
    return bool(value) and value != 0


def _rebuild_v1(
    content: dict[str, object],
    *,
    old_front: Sequence[str],
    old_pdf_front: int,
    page_ids: Sequence[str],
    pdf_pages: int,
) -> None:
    ids = content.get("pages")
    if not isinstance(ids, list):
        raise NotebookWriteError("content_unreadable")
    redirect = content.get("redirectionPageMap")
    if redirect is None:
        redirect = list(range(len(ids)))
    if not isinstance(redirect, list) or len(redirect) != len(ids):
        raise NotebookWriteError("content_unreadable")
    count = len(old_front)
    if list(ids[:count]) != list(old_front) or list(redirect[:count]) != list(range(count)):
        raise NotebookWriteError("summary_pages_missing")
    if count != old_pdf_front:
        raise NotebookWriteError("summary_pages_missing")
    shifted: list[int] = []
    for value in redirect[count:]:
        if isinstance(value, bool) or not isinstance(value, int):
            raise NotebookWriteError("content_unreadable")
        if value < 0:
            shifted.append(value)  # a page inserted on the tablet: no PDF page
            continue
        if value < old_pdf_front:
            raise NotebookWriteError("front_redir_conflict")
        shifted.append(value - old_pdf_front + len(page_ids))
    _check_covered(
        [value for value in redirect if isinstance(value, int)],
        old_pdf_pages=pdf_pages - len(page_ids) + old_pdf_front,
    )
    content["pages"] = list(page_ids) + list(ids[count:])
    content["redirectionPageMap"] = list(range(len(page_ids))) + shifted
    content["originalPageCount"] = pdf_pages
    content["pageCount"] = len(content["pages"])  # type: ignore[arg-type]


def rebuild_front(
    members: Mapping[str, bytes],
    *,
    pdf: bytes,
    pdf_pages: int,
    old_front: Sequence[str],
    old_pdf_front: int,
    document_id: str,
    page_ids: Sequence[str],
) -> dict[str, bytes]:
    """The `.rmdoc` with `page_ids` as its front pages (module docstring).

    `pdf` is the new document PDF: the front pages' PDF pages, then the old
    PDF without its first `old_pdf_front` pages (`pdf_pages` in all).
    `old_front` names the page ids of a previous summary to replace (empty for
    a first insert). Every member under the old document's folder (`.rm` and
    per-page metadata) and under any `{old}.<suffix>/` folder (highlights,
    thumbnails, text conversion) is copied unchanged under the new document
    id; any other member refuses (`member_unknown`), and so does ink on a
    page being replaced (`summary_pages_inked`).
    """
    if not page_ids or len(page_ids) > MAX_SUMMARY_PAGES:
        raise NotebookWriteError("summary_too_long")
    if not _PAGE_ID.fullmatch(document_id) or any(
        not _PAGE_ID.fullmatch(page_id) for page_id in page_ids
    ):
        raise NotebookWriteError("identifier_invalid")
    try:
        old = document_id_of(members)
    except NotebookFormatError as error:
        raise NotebookWriteError(error.code) from None
    if old == document_id:
        raise NotebookWriteError("identifier_invalid")
    inked_front = [page_id for page_id in old_front if f"{old}/{page_id}.rm" in members]
    if inked_front:
        # Someone wrote on a summary page: replacing it would leave that `.rm`
        # attached to no page (ink made invisible). Never rebuilt over.
        raise NotebookWriteError("summary_pages_inked")
    try:
        content = json.loads(members[f"{old}.content"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise NotebookWriteError("content_unreadable") from None
    if not isinstance(content, dict):
        raise NotebookWriteError("content_unreadable")
    arguments = {
        "old_front": old_front,
        "old_pdf_front": old_pdf_front,
        "page_ids": page_ids,
        "pdf_pages": pdf_pages,
    }
    version = content.get("formatVersion", 1)
    if version == 2:
        _rebuild_v2(content, **arguments)  # type: ignore[arg-type]
    elif version == 1:
        _rebuild_v1(content, **arguments)  # type: ignore[arg-type]
    else:
        raise NotebookWriteError("content_format_unknown")
    content["sizeInBytes"] = str(len(pdf))
    rebuilt: dict[str, bytes] = {
        f"{document_id}.content": json.dumps(content).encode("utf-8"),
        f"{document_id}.pdf": pdf,
    }
    metadata_name = f"{old}.metadata"
    if metadata_name in members:
        try:
            metadata = json.loads(members[metadata_name].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise NotebookWriteError("metadata_unreadable") from None
        if not isinstance(metadata, dict):
            raise NotebookWriteError("metadata_unreadable")
        metadata.pop("source", None)
        metadata["lastOpenedPage"] = 0
        rebuilt[f"{document_id}.metadata"] = json.dumps(metadata).encode("utf-8")
    pagedata_name = f"{old}.pagedata"
    if pagedata_name in members:
        try:
            lines = members[pagedata_name].decode("utf-8").split("\n")
        except UnicodeDecodeError:
            raise NotebookWriteError("pagedata_unreadable") from None
        if len(lines) > _MAX_PAGEDATA_LINES:
            raise NotebookWriteError("pagedata_unreadable")
        dropped = lines[: len(old_front)]
        if any(line not in ("", "Blank") for line in dropped):
            raise NotebookWriteError("pagedata_unreadable")
        rebuilt[pagedata_name.replace(old, document_id, 1)] = "\n".join(
            [""] * len(page_ids) + lines[len(old_front) :]
        ).encode("utf-8")
    known = {f"{old}.{suffix}" for suffix in ("content", "pdf", "metadata", "pagedata")}
    replaced_ids = tuple(old_front)
    for name, data in members.items():
        if name in known:
            continue
        head, slash, rest = name.partition("/")
        if not slash or not (head == old or head.startswith(f"{old}.")):
            # Not a member this rebuild knows how to carry: refuse rather than
            # silently leave it out of the new document.
            raise NotebookWriteError("member_unknown")
        if head == old and rest.startswith(replaced_ids):
            continue  # the replaced summary pages' own per-page files
        rebuilt[f"{document_id}{head[len(old) :]}/{rest}"] = data
    return rebuilt

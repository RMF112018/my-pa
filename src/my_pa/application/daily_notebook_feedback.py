"""The daily report notebook's own part of the notebook reads (`meeting_notebook_reads`).

The pull, the pages, the transcription and the lock are the Meetings' own. A daily notebook
adds three things:

* it is found by the document id and the PDF digest its delivery recorded, for as long as
  the notebook exists, and only read: nothing is ever written into it;
* only pages whose ink changed since they were last read are put before a client
  (`changed_pages`), each with the printed page it is and where its new ink lies
  (`located`): a page put in by hand moves the others, and is no printed page;
* once the transcription is there, its notes are tied to the printed actions
  (`feedback_of`) and kept as `feedback-{transcription id}.json` beside it, for the next
  day's research.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final
from zoneinfo import ZoneInfo

from my_pa.domain.meeting.notebook_reads import (
    InkSet,
    NotebookReadPage,
    NotebookReadRecord,
    NotebookTranscriptionRecord,
    PageImage,
)
from my_pa.domain.reports.daily_feedback import (
    AnchorsError,
    Note,
    carried,
    erased,
    feedback_document,
    interpret,
    no_ink,
    read_anchors,
    read_feedback,
)

__all__ = ["RECENT_NOTEBOOKS", "changed_pages", "feedback_name", "feedback_of", "located"]

#: How many of the newest daily notebooks are looked at in every run; of the older ones,
#: the ones looked at longest ago, this many a run.
RECENT_NOTEBOOKS: Final = 7
_ZONE: Final = ZoneInfo("America/New_York")

type Bands = Sequence[tuple[float, float]] | None
#: The bands where two images of a page differ; the last argument: the first is as printed.
type Compare = Callable[[bytes, bytes, bool], Bands]


def changed_pages(ink: InkSet, history: Sequence[NotebookReadRecord]) -> tuple[int, ...]:
    """The positions whose ink is not what was last read; a page wiped clean is one of them.

    `history` is the notebook's reads whose feedback is kept, newest first.
    """
    last: dict[str, str] = {}
    for read in history:
        for page in read.daily_pages or ():
            if page["page"] in read.ink_pages:
                last.setdefault(page["page_id"], page["ink"])
    now = dict(ink.ink)
    return tuple(
        page.position
        for page in ink.pages
        if page.position and now.get(page.page_id, "") != last.get(page.page_id, "")
    )


def located(
    ink: InkSet,
    images: Sequence[PageImage],
    changed: Sequence[int],
    *,
    printed: Callable[[int, int], bytes],
    before: Callable[[str], bytes | None],
    compare: Compare,
) -> list[dict[str, Any]]:
    """For each changed page: its id, its printed page, its ink, and where the ink lies.

    `bands` is the ink against the printed page, `fresh` against the page as last read;
    each is `None` where it could not be told.
    """
    now = dict(ink.ink)
    out = []
    for position, image in zip(changed, images, strict=True):
        page = ink.at(position)
        number = None if page.pdf_index is None else page.pdf_index + 1
        bands: Bands = None
        if number is not None:
            bands = compare(printed(number, max(image.width, image.height)), image.png, True)
        earlier = before(page.page_id)
        out.append(
            {
                "page": position,
                "page_id": page.page_id,
                "printed": number,
                "ink": now.get(page.page_id, ""),
                "bands": _rounded(bands),
                "fresh": None if earlier is None else _rounded(compare(earlier, image.png, False)),
            }
        )
    return out


def _rounded(bands: Bands) -> list[list[float]] | None:
    return None if bands is None else [[round(a, 1), round(b, 1)] for a, b in bands]


def _added(page_id: str) -> int:
    """The number of a page put in by hand: below zero, its own, and the same on every read."""
    return -1 - int(hashlib.sha256(page_id.encode()).hexdigest()[:12], 16)


def feedback_name(transcription_id: str) -> str:
    return f"feedback-{transcription_id}.json"


def _pairs(bands: Any) -> Bands:  # noqa: ANN401 - as stored
    return None if bands is None else tuple((top, bottom) for top, bottom in bands)


def feedback_of(
    read: NotebookReadRecord,
    transcription: NotebookTranscriptionRecord,
    stored: Sequence[NotebookReadPage],
    *,
    anchors: bytes,
    pdf_sha256: str,
    earlier: Sequence[bytes],
) -> bytes:
    """The feedback file of one transcription; `earlier` is the notebook's, newest first."""
    found = read_anchors(anchors)
    if found.binding["pdf_sha256"] != pdf_sha256:
        raise AnchorsError("the anchors of another notebook")
    if read.operating_date is None or found.binding["operating_date"] != str(read.operating_date):
        raise AnchorsError("the anchors of another day")
    number = {
        page["page"]: page["printed"] or _added(page["page_id"]) for page in read.daily_pages or ()
    }
    ink: dict[int, Bands] = {}
    fresh: dict[int, Bands] = {}
    for page in read.daily_pages or ():
        if page["printed"]:
            ink[page["printed"]] = _pairs(page["bands"])
            fresh[page["printed"]] = _pairs(page["fresh"])
        else:  # nothing is printed on it: its ink is anywhere, or gone
            ink[number[page["page"]]] = ((found.page_height, 0.0),) if page["ink"] else ()
    pages = sorted(set(number.values()))
    before = _last_read(earlier, pages)
    document: dict[str, Any] = dict(transcription.document)
    told = {page["page"] for page in document["pages"]}
    told -= {page["page"] for page in document.get("unreadable") or ()}
    # A page wiped clean has nothing to read: only what stood there is asked about.
    unread = {n for at, n in number.items() if at not in told and not no_ink(ink.get(n))}
    said = {"pages": [{**page, "page": number[page["page"]]} for page in document["pages"]]}
    at = transcription.created_at.isoformat()
    notes = interpret(
        found,
        said,
        ink=ink,
        fresh=fresh,
        before=before,
        typed={number[page.number]: page.typed_text for page in stored if page.number in number},
        observed=read.created_at.astimezone(_ZONE).date(),
        observed_at=read.created_at.isoformat(),
        available_at=at,
        read_version=read.version,
        unread=unread,
    )
    notes = (*notes, *carried(found, before, notes, fresh=fresh, unread=unread))
    whole = [page for page in pages if page not in unread]
    gone = erased(found, before, notes, fresh=fresh, pages=whole, available_at=at)
    gone = tuple(replace(note, observed_at=read.created_at.isoformat()) for note in gone)
    binding: Mapping[str, Any] = {
        **found.binding,
        "read_id": read.read_id,
        "read_version": read.version,
        "ink_set_sha256": read.ink_set_sha256,
        "document_id": read.document_id,
        "transcription_id": transcription.transcription_id,
        "transcription_sha256": transcription.document_sha256,
        "pages": pages,
    }
    made = feedback_document(binding, (*notes, *gone))
    return json.dumps(made, sort_keys=True, indent=2, ensure_ascii=False).encode()


def _last_read(earlier: Sequence[bytes], pages: Sequence[int]) -> tuple[Note, ...]:
    """What each of `pages` said when it was last read."""
    left, found = set(pages), []
    for data in earlier:
        binding, notes = read_feedback(data)
        here = left & set(binding["pages"])
        found += [note for note in notes if note.page in here and note.reason != "erased"]
        left -= here
    return tuple(found)

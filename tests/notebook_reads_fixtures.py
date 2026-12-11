"""Synthetic inputs for the WP-RMNT-1 notebook read tests. No real notebook content.

* `typed_pdf(n)`: an n-page PDF with typed lines ("Field Notes - Person k"), the
  document's own PDF inside an `.rmdoc`.
* `annotated_pdf(n)`: the same pages with drawn "strokes", standing in for
  rmapi `geta`'s annotations PDF.
* `rmdoc(...)`: a zip shaped as a reMarkable `.rmdoc` (`<doc>.content`, `<doc>.pdf`,
  `<doc>.metadata`, `<doc>/<page>.rm`), the `.rm` files fake bytes.
* `unopened_rmdoc(...)`: a delivered notebook never opened on the tablet
  (`pages` null, `pageCount` 0, no `.rm`; WP-RMNT-2b), or a variant of it.
* `transcription(...)`: a minimal valid `notebook_transcription_v1` document.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Mapping, Sequence
from typing import Final

from reportlab.pdfgen import canvas

__all__ = [
    "DOCUMENT_ID",
    "PAGE_IDS",
    "annotated_pdf",
    "rmdoc",
    "transcription",
    "typed_pdf",
    "unopened_rmdoc",
]

DOCUMENT_ID: Final = "0b1d2c3e-4f50-6172-8394-a5b6c7d8e9f0"
PAGE_IDS: Final = tuple(f"aa00{index:04d}-0000-4000-8000-00000000{index:04d}" for index in range(8))


def _pdf(pages: int, *, strokes: bool) -> bytes:
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=(445, 594), invariant=1)
    for index in range(pages):
        page.drawString(40, 550, f"Field Notes - Person {index + 1}")
        page.drawString(40, 530, f"TBR-ST-{index:04d} Synthetic item")
        if strokes:
            page.setLineWidth(2)
            page.line(60, 400 - index, 300, 380 + index)
            page.bezier(60, 300, 120, 340, 180, 260, 260, 310)
        page.showPage()
    page.save()
    return buffer.getvalue()


def typed_pdf(pages: int) -> bytes:
    return _pdf(pages, strokes=False)


def annotated_pdf(pages: int) -> bytes:
    return _pdf(pages, strokes=True)


def rmdoc(
    *,
    pages: int = 4,
    inked: Mapping[int, bytes] | None = None,
    format_version: int = 2,
    pdf: bytes | None = None,
    deleted: Sequence[int] = (),
    extra_blank_after: int | None = None,
    swap: tuple[int, int] | None = None,
) -> bytes:
    """A synthetic `.rmdoc` of `pages` PDF pages; `inked` maps 0-based page -> `.rm` bytes.

    `deleted` marks those 0-based pages deleted (format 2); `extra_blank_after`
    inserts a blank tablet page (no PDF page) after that 0-based page; `swap`
    exchanges the tablet order of two 0-based pages (format 2).
    """
    inked = dict(inked if inked is not None else {1: b"ink-one", 3: b"ink-three"})
    ids = list(PAGE_IDS[:pages])
    order = list(range(pages))
    if swap is not None:
        order[swap[0]], order[swap[1]] = order[swap[1]], order[swap[0]]
    entries: list[dict[str, object]] = []
    for index, page_id in enumerate(ids):
        entry: dict[str, object] = {
            "id": page_id,
            "idx": {"timestamp": "1:2", "value": f"b{chr(ord('a') + order[index] * 2)}"},
            "redir": {"timestamp": "1:2", "value": index},
        }
        if index in deleted:
            entry["deleted"] = {"timestamp": "1:2", "value": 1}
        entries.append(entry)
    if extra_blank_after is not None:
        entries.append(
            {
                "id": PAGE_IDS[7],
                "idx": {
                    "timestamp": "1:2",
                    "value": f"b{chr(ord('a') + extra_blank_after * 2 + 1)}",
                },
            }
        )
    if format_version == 2:
        content: dict[str, object] = {
            "formatVersion": 2,
            "cPages": {"pages": entries, "original": {"timestamp": "1:2", "value": pages}},
            "fileType": "pdf",
            "pageCount": pages,
        }
    else:
        content = {
            "formatVersion": 1,
            "fileType": "pdf",
            "pages": ids,
            "redirectionPageMap": list(range(pages)),
            "pageCount": pages,
        }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{DOCUMENT_ID}.content", json.dumps(content))
        archive.writestr(f"{DOCUMENT_ID}.metadata", json.dumps({"visibleName": "Synthetic"}))
        archive.writestr(f"{DOCUMENT_ID}.pdf", pdf if pdf is not None else typed_pdf(pages))
        for index, data in inked.items():
            page_id = PAGE_IDS[7] if index == -1 else ids[index]
            archive.writestr(f"{DOCUMENT_ID}/{page_id}.rm", data)
    return buffer.getvalue()


def unopened_rmdoc(
    *,
    page_count: int = 0,
    inked: bool = False,
    content: Mapping[str, object] | None = None,
    pdf_pages: int = 4,
) -> bytes:
    """A delivered `.rmdoc` the tablet never opened (WP-RMNT-2b): the cloud's `.content`.

    `pages` is null and `pageCount` 0, as observed on delivered notebooks;
    `page_count`, `inked` (one `.rm`) and `content` (the whole `.content`)
    make the malformed variants that must stay `content_unreadable`.
    """
    shape = dict(
        content
        if content is not None
        else {"fileType": "pdf", "pages": None, "pageCount": page_count}
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{DOCUMENT_ID}.content", json.dumps(shape))
        archive.writestr(f"{DOCUMENT_ID}.metadata", json.dumps({"visibleName": "Synthetic"}))
        archive.writestr(f"{DOCUMENT_ID}.pdf", typed_pdf(pdf_pages))
        if inked:
            archive.writestr(f"{DOCUMENT_ID}/{PAGE_IDS[0]}.rm", b"ink")
    return buffer.getvalue()


def transcription(
    pages: Sequence[int] = (2,), text: str = "Synthetic line [?]"
) -> dict[str, object]:
    return {
        "schema": "notebook_transcription_v1",
        "transcriber": "synthetic client",
        "pages": [
            {
                "page": page,
                "person": None,
                "entries": [
                    {
                        "section": "notes",
                        "row": None,
                        "item_id": None,
                        "text": text,
                        "project": None,
                        "blocked": False,
                        "done": False,
                        "cancel": False,
                        "confidence": "medium",
                    }
                ],
            }
            for page in pages
        ],
        "unreadable": [],
    }

"""Simulated handwriting on a delivered daily notebook: never a real device, page or hand.

`Tablet` keeps one notebook as a tablet would: the PDF's own pages, any put in between, and
marks on them. `archive` is its `.rmdoc`, `annotated` the PDF with the marks drawn.
"""

from __future__ import annotations

import ctypes
import io
import json
import zipfile
from dataclasses import dataclass, field

import pypdfium2 as pdfium
import pypdfium2.raw as raw

__all__ = ["Tablet"]

type Mark = tuple[float, float, float, float]


@dataclass
class Tablet:
    pdf: bytes
    document_id: str = "0b1d2c3e-4f50-6172-8394-a5b6c7d8e9f0"
    #: Each page: its id, and its PDF page or `None`.
    pages: list[tuple[str, int | None]] = field(default_factory=list)
    marks: dict[str, list[Mark]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        document = pdfium.PdfDocument(self.pdf)
        self.pages = [(f"aa{n:06d}-0000-4000-8000-0000000000aa", n) for n in range(len(document))]
        document.close()

    def write(self, position: int, top: float, bottom: float, *, left: float = 300) -> None:
        """A tick of pen strokes between `top` and `bottom` on the page at `position`."""
        middle = (top + bottom) / 2
        page_id = self.pages[position - 1][0]
        self.marks.setdefault(page_id, []).append((left, middle - 3, left + 40, middle + 3))

    def wipe(self, position: int) -> None:
        self.marks.pop(self.pages[position - 1][0])

    def insert(self, after: int) -> None:
        added = sum(index is None for _, index in self.pages)
        self.pages.insert(after, (f"bb{added:06d}-0000-4000-8000-0000000000bb", None))

    def archive(self) -> bytes:
        entries = [
            {"id": page_id, "idx": {"timestamp": "1:2", "value": f"b{n:04d}"}}
            | ({} if index is None else {"redir": {"timestamp": "1:2", "value": index}})
            for n, (page_id, index) in enumerate(self.pages)
        ]
        content = {
            "formatVersion": 2,
            "cPages": {"pages": entries},
            "fileType": "pdf",
            "pageCount": len(entries),
        }
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as made:
            made.writestr(f"{self.document_id}.content", json.dumps(content))
            made.writestr(f"{self.document_id}.pdf", self.pdf)
            for page_id, marks in self.marks.items():
                made.writestr(f"{self.document_id}/{page_id}.rm", repr(marks).encode())
        return out.getvalue()

    def annotated(self) -> bytes:
        source, made = pdfium.PdfDocument(self.pdf), pdfium.PdfDocument.new()
        width, height = source[0].get_size()
        for at, (page_id, index) in enumerate(self.pages):
            if index is None:
                page = made.new_page(width, height)
            else:
                made.import_pages(source, [index])
                page = made[at]
            for left, bottom, right, top in self.marks.get(page_id, ()):
                box = raw.FPDFPageObj_CreateNewRect(left, bottom, right - left, top - bottom)
                raw.FPDFPageObj_SetFillColor(box, 0, 0, 0, 255)
                raw.FPDFPath_SetDrawMode(box, raw.FPDF_FILLMODE_ALTERNATE, ctypes.c_int(0))
                raw.FPDFPage_InsertObject(page, box)
            page.gen_content()
            page.close()
        out = io.BytesIO()
        made.save(out)
        return out.getvalue()

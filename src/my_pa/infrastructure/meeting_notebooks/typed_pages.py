"""Typed pages my-pa writes into a notebook, and the PDF splicing around them (WP-RMNT-2).

The production port of the 2026-12-05 manual pilot (`render_summary.py` and
`transcription_pages.py`), with the notebooks' embedded DejaVu Sans fonts in
place of Helvetica. reportlab draws, pdfium reads back and splices; both stay
in this subtree (`tests/architecture/test_scope_and_hygiene.py`).

* `summary_pdf` draws the "Meeting Summary" pages from `notebook_writes`
  blocks, footer `PLAUD SUMMARY / TYPED BY MY PA` and `SUMMARY i / n`.
* `transcription_pdf` draws the "Transcription" pages, footer
  `TRANSCRIPTION / {client} / v{n} / NOT HANDWRITING - TYPED BY MY PA` and the
  page's number in the whole notebook.
* `page_texts` is each page's text (how the typed blocks are found again), and
  `compose` concatenates page ranges of several PDFs.

Every page is drawn at the size the caller passes (the notebook's own), with
the pilot's margins and type sizes. The canvas is `invariant`, so the same
blocks always draw the same bytes.
"""

from __future__ import annotations

import io
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final

import pypdfium2 as pdfium  # type: ignore[import-untyped]
from reportlab.pdfbase import pdfmetrics  # type: ignore[import-untyped]
from reportlab.pdfbase.ttfonts import TTFont  # type: ignore[import-untyped]
from reportlab.pdfgen import canvas  # type: ignore[import-untyped]

from my_pa.domain.meeting.notebook_writes import SUMMARY_FOOTER, LayoutItem
from my_pa.infrastructure.meeting_notebooks.render import FontFiles

__all__ = ["TypedPageError", "TypedPages"]

_REGULAR: Final = "DejaVuSans"
_BOLD: Final = "DejaVuSans-Bold"
_INK: Final = 0.0902
_GRAY: Final = 0.3373
_RULE: Final = 0.3176
_LIGHT: Final = 0.7020
_BAR: Final = 0.9529
_MARGIN: Final = 24.0
_TOP: Final = 75.0
_BOTTOM: Final = 38.0


class TypedPageError(ValueError):
    """A typed page could not be drawn or a PDF read; `code` is closed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@contextmanager
def _document(data: bytes) -> Iterator[Any]:
    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError:
        raise TypedPageError("pdf_unreadable") from None
    try:
        yield document
    finally:
        document.close()


def _runs(text: str) -> list[tuple[str, bool]]:
    parts = re.split(r"(\*\*[^*]+\*\*)", text)
    return [
        (part[2:-2], True) if part.startswith("**") else (part.replace("**", ""), False)
        for part in parts
        if part
    ]


class TypedPages:
    """The two typed page kinds over one pair of DejaVu fonts (module docstring)."""

    def __init__(self, fonts: FontFiles) -> None:
        registered = set(pdfmetrics.getRegisteredFontNames())
        for name, path in ((_REGULAR, fonts.regular), (_BOLD, fonts.bold)):
            if name not in registered:
                pdfmetrics.registerFont(TTFont(name, os.fspath(path)))

    # ---- reading and splicing --------------------------------------------------------

    def page_count(self, pdf: bytes) -> int:
        with _document(pdf) as document:
            return len(document)

    def page_size(self, pdf: bytes, index: int) -> tuple[float, float]:
        """The size of page `index` (0-based; negative from the end)."""
        with _document(pdf) as document:
            if not len(document):
                raise TypedPageError("pdf_empty")
            page = document[index]
            try:
                width, height = page.get_size()
            finally:
                # Else the garbage collector closes it, in any thread; pdfium is not safe for that.
                page.close()
            return float(width), float(height)

    def page_texts(self, pdf: bytes) -> tuple[str, ...]:
        texts: list[str] = []
        with _document(pdf) as document:
            for index in range(len(document)):
                page = document[index]
                try:
                    textpage = page.get_textpage()
                    try:
                        texts.append(str(textpage.get_text_range()))
                    finally:
                        textpage.close()
                finally:
                    page.close()
        return tuple(texts)

    def compose(self, parts: Sequence[tuple[bytes, int, int]]) -> bytes:
        """Pages `[start, stop)` of each PDF in turn, as one PDF."""
        output = pdfium.PdfDocument.new()
        try:
            for data, start, stop in parts:
                if stop <= start:
                    continue
                with _document(data) as source:
                    if not 0 <= start < stop <= len(source):
                        raise TypedPageError("page_range_invalid")
                    output.import_pages(source, pages=list(range(start, stop)))
            buffer = io.BytesIO()
            output.save(buffer)
            return buffer.getvalue()
        finally:
            output.close()

    # ---- drawing ---------------------------------------------------------------------

    def _width(self, text: str, font: str, size: float) -> float:
        return float(pdfmetrics.stringWidth(text, font, size))

    def _wrap_runs(
        self, runs: Sequence[tuple[str, bool]], size: float, width: float
    ) -> list[list[tuple[str, bool]]]:
        words = [(word, bold) for text, bold in runs for word in re.findall(r"\S+\s*", text)]
        lines: list[list[tuple[str, bool]]] = []
        current: list[tuple[str, bool]] = []
        used = 0.0
        for word, bold in words:
            font = _BOLD if bold else _REGULAR
            if current and used + self._width(word.rstrip(), font, size) > width:
                lines.append(current)
                current, used = [], 0.0
            current.append((word, bold))
            used += self._width(word, font, size)
        if current:
            lines.append(current)
        return lines or [[("", False)]]

    def _fit(self, text: str, font: str, size: float, width: float) -> str:
        if self._width(text, font, size) <= width:
            return text
        while text and self._width(text + "…", font, size) > width:
            text = text[:-1]
        return text.rstrip() + "…"

    def _header(
        self,
        pdf: Any,  # noqa: ANN401 - a reportlab canvas
        size: tuple[float, float],
        title: str,
        topic: str,
        date_label: str,
        time_label: str,
    ) -> None:
        width, height = size
        right = width - _MARGIN
        pdf.setFillGray(_INK)
        pdf.setFont(_BOLD, 17)
        pdf.drawString(_MARGIN, height - 29, title)
        date_text = f"Date   {date_label}"
        pdf.setFont(_REGULAR, 9)
        pdf.drawString(right - self._width(date_text, _REGULAR, 9), height - 28, date_text)
        pdf.setFillGray(_GRAY)
        pdf.setFont(_REGULAR, 7.6)
        pdf.drawString(_MARGIN, height - 44, "Meeting / Topic")
        room = right - 105 - self._width(time_label, _REGULAR, 8.4) - 12
        pdf.setFillGray(_INK)
        pdf.setFont(_BOLD, 9.4)
        pdf.drawString(105, height - 45, self._fit(topic, _BOLD, 9.4, room))
        pdf.setFont(_REGULAR, 8.4)
        pdf.drawString(right - self._width(time_label, _REGULAR, 8.4), height - 45, time_label)
        pdf.setStrokeGray(_RULE)
        pdf.setLineWidth(0.67)
        pdf.line(_MARGIN, height - 52, right, height - 52)

    def _footer(
        self,
        pdf: Any,  # noqa: ANN401 - a reportlab canvas
        size: tuple[float, float],
        left: str,
        right_text: str,
    ) -> None:
        width = size[0]
        right = width - _MARGIN
        pdf.setStrokeGray(_LIGHT)
        pdf.setLineWidth(0.38)
        pdf.line(_MARGIN, 23.127, right, 23.127)
        pdf.setFillGray(_GRAY)
        pdf.setFont(_BOLD, 7)
        room = right - _MARGIN - self._width(right_text, _REGULAR, 7) - 10
        pdf.drawString(_MARGIN, 11.127, self._fit(left, _BOLD, 7, room))
        pdf.setFont(_REGULAR, 7)
        pdf.drawString(right - self._width(right_text, _REGULAR, 7), 11.127, right_text)

    def _height(self, item: LayoutItem, width: float) -> float:
        right = width - _MARGIN
        if item.kind == "bar":
            return 22
        if item.kind == "sub":
            return len(self._wrap_runs([(item.text, True)], 8.6, right - 28)) * 11.6 + 5
        indent = 39 if item.kind in ("bullet", "entry") else 28
        return len(self._wrap_runs(_runs(item.text), 8.25, right - indent)) * 11.4 + 3

    def _paginate(
        self, items: Sequence[LayoutItem], size: tuple[float, float]
    ) -> list[list[LayoutItem]]:
        width, height = size
        pages: list[list[LayoutItem]] = []
        current: list[LayoutItem] = []
        y = height - _TOP
        for item in items:
            needed = self._height(item, width)
            heading = item.kind in ("bar", "sub")
            if current and (y - needed < _BOTTOM or (heading and y - needed - 25 < _BOTTOM)):
                pages.append(current)
                current, y = [], height - _TOP
            current.append(item)
            y -= needed
        pages.append(current)
        return pages

    def _body(
        self,
        pdf: Any,  # noqa: ANN401 - a reportlab canvas
        size: tuple[float, float],
        items: Sequence[LayoutItem],
    ) -> None:
        width, height = size
        right = width - _MARGIN
        y = height - _TOP
        for item in items:
            if item.kind == "bar":
                y -= 4
                pdf.setFillGray(_BAR)
                pdf.rect(_MARGIN, y - 15, right - _MARGIN, 15, stroke=0, fill=1)
                pdf.setFillGray(_INK)
                pdf.setFont(_BOLD, 8.75)
                pdf.drawString(30, y - 10.7, self._fit(item.text, _BOLD, 8.75, right - 36))
                y -= 18
                continue
            bold_all = item.kind == "sub"
            indent = 39 if item.kind in ("bullet", "entry") else 28
            font_size = 8.6 if bold_all else 8.25
            if indent == 39:
                pdf.setFillGray(_GRAY)
                pdf.setFont(_REGULAR, 7.8)
                pdf.drawString(28, y - 9, "•")
            if bold_all:
                y -= 2
            lines = self._wrap_runs(
                [(item.text, True)] if bold_all else _runs(item.text), font_size, right - indent
            )
            for number, line in enumerate(lines):
                x = float(indent)
                for word, bold in line:
                    font = _BOLD if bold else _REGULAR
                    pdf.setFillGray(_INK)
                    pdf.setFont(font, font_size)
                    pdf.drawString(x, y - 9 - 11.4 * number, word)
                    x += self._width(word, font, font_size)
            y -= len(lines) * 11.4 + 3

    def _canvas(self, buffer: io.BytesIO, size: tuple[float, float], title: str) -> Any:  # noqa: ANN401
        pdf = canvas.Canvas(
            buffer, pagesize=size, invariant=1, pageCompression=1, initialFontName=_REGULAR
        )
        pdf.setTitle(title)
        pdf.setAuthor("my-pa")
        pdf.setCreator("my-pa")
        pdf.setProducer("my-pa")
        return pdf

    def summary_pdf(
        self,
        items: Sequence[LayoutItem],
        *,
        size: tuple[float, float],
        topic: str,
        date_label: str,
        time_label: str,
    ) -> bytes:
        """The Plaud summary pages (module docstring)."""
        pages = self._paginate(items, size)
        buffer = io.BytesIO()
        pdf = self._canvas(buffer, size, "Meeting Summary")
        for index, page in enumerate(pages):
            title = "Meeting Summary" if index == 0 else "Meeting Summary (cont.)"
            self._header(pdf, size, title, topic, date_label, time_label)
            self._body(pdf, size, page)
            self._footer(pdf, size, SUMMARY_FOOTER, f"SUMMARY {index + 1} / {len(pages)}")
            pdf.showPage()
        pdf.save()
        return buffer.getvalue()

    def transcription_pdf(
        self,
        items: Sequence[LayoutItem],
        *,
        size: tuple[float, float],
        topic: str,
        date_label: str,
        time_label: str,
        footer: str,
        first_page: int,
        total_pages: int | None = None,
    ) -> bytes:
        """The typed transcription pages; `first_page` is the first one's number in the notebook.

        `total_pages` is the notebook's page count after the append; `None`
        draws one pass to count the pages first.
        """
        pages = self._paginate(items, size)
        total = total_pages if total_pages is not None else first_page - 1 + len(pages)
        buffer = io.BytesIO()
        pdf = self._canvas(buffer, size, "Transcription")
        for index, page in enumerate(pages):
            title = "Transcription" if index == 0 else "Transcription (cont.)"
            self._header(pdf, size, title, topic, date_label, time_label)
            self._body(pdf, size, page)
            self._footer(pdf, size, footer, f"{first_page + index} / {total}")
            pdf.showPage()
        pdf.save()
        return buffer.getvalue()

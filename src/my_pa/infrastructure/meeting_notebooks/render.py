"""Draw a `NotebookLayout` as a vector PDF, merge a standup notebook, and check one (WP-RMNB).

The only place reportlab is imported. A layout (from
`application.meeting_notebooks`) is already fully placed: this module maps
`Font.REGULAR`/`Font.BOLD` to embedded DejaVu Sans and DejaVu Sans Bold
subsets, draws each operation, and sets the metadata. The canvas is built with
`invariant=1`, so the same layout always renders to the same bytes (no creation
date, no random document id): that is what lets the ledger say "these bytes were
already uploaded".

**Fonts.** DejaVu Sans 2.37 (`DejaVuSans.ttf`, `DejaVuSans-Bold.ttf`). The
image installs them at `/usr/share/fonts/truetype/dejavu` (the Debian
`fonts-dejavu-core` location, `ops/docker/app.Dockerfile`); `locate_fonts`
also looks in an explicit directory and the usual macOS and Homebrew places.
No font is ever fetched at run time.

**Standup merge** uses pypdfium2: the Field Notes document is loaded, the prep
pages are imported before its first page, and the result is saved. The Field
Notes pages are not re-drawn, so their content streams and their order stay
exactly as published, and the document's Info dictionary (Title, Author,
Subject) is the original's. When the Field Notes page size differs from the
notebook's, the prep pages are drawn scaled uniformly (the smaller ratio) and
centred on a page of that size (spec section 9.4).
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Final

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]
import reportlab  # type: ignore[import-untyped]
from reportlab.pdfbase import pdfmetrics  # type: ignore[import-untyped]
from reportlab.pdfbase.ttfonts import TTFont  # type: ignore[import-untyped]
from reportlab.pdfgen import canvas  # type: ignore[import-untyped]

from my_pa.domain.common import citation
from my_pa.domain.meeting import notebook, notebook_enriched
from my_pa.domain.meeting.notebook import (
    DETAIL_BOTTOM,
    FOOTER_BASELINE,
    PAGE_HEIGHT,
    PAGE_WIDTH,
    RAIL_BUDGET,
    RAIL_TOP,
    RAIL_X,
    FieldNotesInfo,
    Font,
    Line,
    NotebookLayout,
    Rect,
    Text,
)
from my_pa.domain.meeting.notebook_binding import LayoutIdentity

__all__ = [
    "FONT_FILES",
    "FONT_SEARCH_PATH",
    "FontFiles",
    "NotebookPdf",
    "PdfText",
    "layout_identity",
    "locate_fonts",
    "page_texts",
]

FONT_FILES: Final = {Font.REGULAR: "DejaVuSans.ttf", Font.BOLD: "DejaVuSans-Bold.ttf"}
_FONT_NAMES: Final = {Font.REGULAR: "DejaVuSans", Font.BOLD: "DejaVuSans-Bold"}

#: Where `locate_fonts` looks after an explicit directory, in order.
FONT_SEARCH_PATH: Final = (
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/dejavu",
    "/usr/share/fonts/TTF",
    str(Path.home() / "Library" / "Fonts"),
    "/Library/Fonts",
    "/opt/homebrew/share/fonts",
)


@dataclass(frozen=True, slots=True)
class FontFiles:
    """The two DejaVu files the notebooks embed."""

    regular: Path
    bold: Path


def locate_fonts(directory: str | None = None) -> FontFiles | None:
    """The first directory (the explicit one first) holding both DejaVu files, or `None`."""
    candidates = ([directory] if directory else []) + list(FONT_SEARCH_PATH)
    for candidate in candidates:
        root = Path(candidate)
        regular, bold = root / FONT_FILES[Font.REGULAR], root / FONT_FILES[Font.BOLD]
        if regular.is_file() and bold.is_file():
            return FontFiles(regular=regular, bold=bold)
    return None


@dataclass(frozen=True, slots=True)
class PdfText:
    """One text object as pdfium reads it back: origin, bounds, font and text.

    pdfium answers in single precision; the origin and size are rounded to
    0.001 pt, the precision the spec states its coordinates in.
    """

    text: str
    x: float
    y: float
    left: float
    bottom: float
    right: float
    top: float
    font_name: str
    embedded: bool
    size: float


@contextmanager
def _document(data: bytes) -> Iterator[Any]:
    document = pdfium.PdfDocument(data)
    try:
        yield document
    finally:
        document.close()


@contextmanager
def _page(document: Any, index: int) -> Iterator[Any]:  # noqa: ANN401 - pdfium handles
    """One page, closed here. A page that nobody closes refers to itself, so the garbage
    collector closes it, in whatever thread it runs, and pdfium is not safe for threads."""
    page = document[index]
    try:
        yield page
    finally:
        page.close()


def _text_of(obj: Any, textpage: Any) -> str:  # noqa: ANN401 - pdfium handles
    length = pdfium_c.FPDFTextObj_GetText(obj.raw, textpage.raw, None, 0)
    if length <= 0:
        return ""
    buffer = ctypes.create_string_buffer(length)
    pdfium_c.FPDFTextObj_GetText(
        obj.raw, textpage.raw, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)), length
    )
    return buffer.raw[: length - 2].decode("utf-16-le", errors="replace")


def page_texts(page: Any) -> list[PdfText]:  # noqa: ANN401 - a pdfium page
    """Every text object on a pdfium page, in content order, whitespace-normalized."""
    textpage = page.get_textpage()
    out: list[PdfText] = []
    try:
        for obj in page.get_objects():
            if obj.type != pdfium_c.FPDF_PAGEOBJ_TEXT:
                continue
            font = pdfium_c.FPDFTextObj_GetFont(obj.raw)
            name = ctypes.create_string_buffer(256)
            pdfium_c.FPDFFont_GetBaseFontName(font, name, 256)
            size = ctypes.c_float()
            pdfium_c.FPDFTextObj_GetFontSize(obj.raw, ctypes.byref(size))
            matrix = obj.get_matrix().get()
            left, bottom, right, top = obj.get_bounds()
            out.append(
                PdfText(
                    # pdfium pads a run with a space and folds repeated
                    # spaces; the checks compare whitespace-normalized text.
                    text=" ".join(_text_of(obj, textpage).split()),
                    x=round(float(matrix[4]), 3),
                    y=round(float(matrix[5]), 3),
                    left=float(left),
                    bottom=float(bottom),
                    right=float(right),
                    top=float(top),
                    font_name=name.value.decode("latin-1"),
                    embedded=bool(pdfium_c.FPDFFont_GetIsEmbedded(font)),
                    size=round(float(size.value), 3),
                )
            )
    finally:
        textpage.close()
    return out


def layout_identity(fonts: FontFiles) -> LayoutIdentity:
    """What this process draws coded notebooks with, from the installed files themselves."""

    def digest(*parts: bytes) -> str:
        whole = hashlib.sha256()
        for part in parts:
            whole.update(len(part).to_bytes(8, "big") + part)
        return whole.hexdigest()

    def source(module: ModuleType) -> bytes:
        return Path(str(module.__file__)).read_bytes()

    return LayoutIdentity(
        template_sha256=digest(source(notebook)),
        renderer_sha256=digest(
            source(notebook_enriched),
            source(citation),  # the words of every source
            Path(__file__).read_bytes(),
            fonts.regular.read_bytes(),
            fonts.bold.read_bytes(),
            reportlab.Version.encode(),
        ),
    )


class NotebookPdf:
    """The renderer, the standup merge and the pre-upload checks over one pair of fonts."""

    def __init__(self, fonts: FontFiles) -> None:
        self._names = {font: f"{_FONT_NAMES[font]}" for font in Font}
        registered = set(pdfmetrics.getRegisteredFontNames())
        for font, path in ((Font.REGULAR, fonts.regular), (Font.BOLD, fonts.bold)):
            if self._names[font] not in registered:
                pdfmetrics.registerFont(TTFont(self._names[font], os.fspath(path)))

    # ---- metrics ------------------------------------------------------------------

    def measure(self, text: str, font: Font, size: float) -> float:
        """The advance width of `text` in points, from the embedded font's own metrics."""
        return float(pdfmetrics.stringWidth(text, self._names[font], size))

    # ---- drawing ------------------------------------------------------------------

    def render(
        self,
        layout: NotebookLayout,
        *,
        page_size: tuple[float, float] | None = None,
    ) -> bytes:
        """The layout as PDF bytes; `page_size` scales and centres every page onto that size."""
        width, height = page_size or (PAGE_WIDTH, PAGE_HEIGHT)
        scale = min(width / PAGE_WIDTH, height / PAGE_HEIGHT)
        buffer = io.BytesIO()
        pdf = canvas.Canvas(
            buffer,
            pagesize=(width, height),
            invariant=1,
            pageCompression=1,
            initialFontName=self._names[Font.REGULAR],
            initialFontSize=9,
        )
        pdf.setTitle(layout.title)
        pdf.setAuthor(layout.author)
        pdf.setSubject(layout.subject)
        pdf.setCreator("my-pa")
        pdf.setProducer("my-pa")
        # Links and an outline are a daily report's; without them nothing here is drawn,
        # so a Meeting's notebook keeps its bytes.
        linked = bool(layout.outline) or any(page.links for page in layout.pages)
        if linked and page_size is not None:
            raise ValueError("a notebook with links is drawn at its own size")
        for number, page in enumerate(layout.pages, start=1):
            if page_size is not None:
                pdf.translate((width - PAGE_WIDTH * scale) / 2, (height - PAGE_HEIGHT * scale) / 2)
                pdf.scale(scale, scale)
            for operation in page.operations:
                if isinstance(operation, Text):
                    pdf.setFillGray(operation.gray)
                    pdf.setFont(self._names[operation.font], operation.size)
                    pdf.drawString(operation.x, operation.y, operation.text)
                elif isinstance(operation, Line):
                    pdf.setStrokeGray(operation.gray)
                    pdf.setLineWidth(operation.width)
                    pdf.line(operation.x0, operation.y0, operation.x1, operation.y1)
                elif isinstance(operation, Rect):
                    if operation.stroke_width is None:
                        pdf.setFillGray(operation.gray)
                        pdf.rect(
                            operation.x,
                            operation.y,
                            operation.width,
                            operation.height,
                            stroke=0,
                            fill=1,
                        )
                    else:
                        pdf.setStrokeGray(operation.gray)
                        pdf.setLineWidth(operation.stroke_width)
                        pdf.rect(
                            operation.x,
                            operation.y,
                            operation.width,
                            operation.height,
                            stroke=1,
                            fill=0,
                        )
            if linked:
                pdf.bookmarkPage(f"page-{number}")
                for link in page.links:
                    area = (link.x, link.y, link.x + link.width, link.y + link.height)
                    pdf.linkAbsolute("", f"page-{link.page}", area, Border="[0 0 0]")
                for title, target in layout.outline:
                    if target == number:
                        pdf.addOutlineEntry(title, f"page-{number}", level=0)
            pdf.showPage()
        pdf.save()
        return buffer.getvalue()

    # ---- standup ------------------------------------------------------------------

    def field_notes_info(self, data: bytes) -> FieldNotesInfo:
        """Page count, first page size and whether it already starts with a prep page.

        A prep page 1 is recognised by its own header and column label
        ("Meeting Notes" with "Meeting Prep" on the same page), which a Field
        Notes page does not carry. Raises on an empty file, a PDF pdfium cannot
        open, or one without a page; pages of other sizes are fine (finding 9).
        """
        if not data:
            raise ValueError("the Field Notes file is empty")
        with _document(data) as document:
            count = len(document)
            if count == 0:
                raise ValueError("the Field Notes PDF has no page")
            with _page(document, 0) as first:
                width, height = first.get_size()
                texts = {text.text.strip() for text in page_texts(first)}
            return FieldNotesInfo(
                page_count=count,
                width=float(width),
                height=float(height),
                already_prepended="Meeting Notes" in texts and "Meeting Prep" in texts,
            )

    def merge(self, prep_pdf: bytes, field_notes: bytes) -> bytes:
        """The prep pages before every Field Notes page; the original pages untouched."""
        with _document(field_notes) as original, _document(prep_pdf) as prep:
            original.import_pages(prep, index=0)
            buffer = io.BytesIO()
            original.save(buffer)
            merged = buffer.getvalue()
        return _fixed_trailer_id(merged, hashlib.sha256(prep_pdf + b"|" + field_notes).digest())

    # ---- checks (WP-RMNB N5) --------------------------------------------------------

    def check(
        self,
        layout: NotebookLayout,
        native: bytes,
        final: bytes,
        *,
        expected_pages: int,
        page_size: tuple[float, float],
        regular: bool,
    ) -> tuple[str, ...]:
        """The closed codes of every failed N5 check (empty: the upload may go ahead).

        `native` is the prep render at the notebook's own size, where the layout
        checks are made; `final` is what would be uploaded (the same bytes for a
        regular notebook, the scaled and merged standup for a standup one).
        """
        failures: list[str] = []
        with _document(final) as document:
            if len(document) != expected_pages:
                failures.append("page_count")
            # Only the prep pages are ours to size; the Field Notes pages after them
            # are as published, whatever their size (review round 1, finding 9).
            for index in range(min(len(layout.pages), len(document))):
                with _page(document, index) as page:
                    width, height = page.get_size()
                if abs(width - page_size[0]) > 0.01 or abs(height - page_size[1]) > 0.01:
                    failures.append("page_size")
                    break
            for index in range(min(len(layout.pages), len(document))):
                with _page(document, index) as page:
                    texts = page_texts(page)
                if any(not text.embedded or not _is_dejavu(text.font_name) for text in texts):
                    failures.append("fonts")
                    break
        with _document(native) as document:
            pages = []
            for index in range(len(document)):
                with _page(document, index) as page:
                    pages.append(page_texts(page))
        failures.extend(_layout_failures(layout, pages, regular=regular))
        return tuple(dict.fromkeys(failures))


def _is_dejavu(name: str) -> bool:
    base = name.split("+", 1)[-1]
    return base in ("DejaVuSans", "DejaVuSans-Bold")


#: How the last line of page 1 begins: an update has no full prep to point at.
_POINTERS: Final = ("Full prep on page", "Details and sources on page")
#: The content box text must stay inside, with half a point for glyph overhang.
_BOX: Final = (23.5, 465.5)
#: The lowest rail baseline the section 7 budget allows (588.127 - 341.127).
RAIL_FLOOR: Final = RAIL_TOP - RAIL_BUDGET


def _layout_failures(
    layout: NotebookLayout, pages: Sequence[list[PdfText]], *, regular: bool
) -> list[str]:
    failures: list[str] = []
    for page, texts in zip(layout.pages, pages, strict=False):
        if any(t.left < _BOX[0] or t.right > _BOX[1] for t in texts if t.text.strip()):
            failures.append("text_outside_box")
        if page.kind in ("detail", "opening") and any(
            t.y < DETAIL_BOTTOM - 0.01 and abs(t.y - FOOTER_BASELINE) > 0.01 for t in texts
        ):
            failures.append("text_below_page")
        if page.kind in ("rail", "topics", "notes", "detail"):
            row = [t for t in texts if abs(t.y - 634.127) < 0.01]
            title = [t for t in row if abs(t.x - 105) < 0.01]
            times = [t for t in row if t.x > 105.01]
            if title and times and title[0].right >= min(t.left for t in times):
                failures.append("header_overlap")
        if page.kind == "topics":
            rail = [t for t in texts if t.x >= RAIL_X - 0.01 and FOOTER_BASELINE + 1 < t.y < 600]
            if not rail or min(t.y for t in rail) < DETAIL_BOTTOM - 2.01:
                failures.append("rail_overrun")
            if any(
                not 1 <= number <= len(layout.pages) or layout.pages[number - 1].kind != "detail"
                for _, number in layout.section_pages
            ):
                failures.append("pointer_missing")
        if any(not 1 <= link.page <= len(layout.pages) for link in page.links):
            failures.append("pointer_missing")
        if page.kind == "rail":
            pointer = [t for t in texts if t.text.startswith(_POINTERS)]
            rail = [t for t in texts if t.x >= 289.99 and 240 < t.y < 600]
            if not pointer:
                failures.append("pointer_missing")
            elif rail and (
                min(t.y for t in rail) < RAIL_FLOOR - 0.01
                or min(t.bottom for t in rail) <= pointer[0].top
            ):
                failures.append("rail_overrun")
        if page.kind == "notes" and regular:
            allowed = {
                "Meeting Notes",
                "Meeting / Topic",
                "Notes",
                "My To-Do & Action Items",
                "Questions",
            }
            header = {
                t.text for t in texts if abs(t.y - 634.127) < 0.01 or abs(t.y - 651.127) < 0.01
            }
            if any(t.text not in allowed and t.text not in header for t in texts):
                failures.append("page_two_content")
            if len(header) != 3:
                failures.append("page_two_content")
    return failures


_TRAILER_ID: Final = re.compile(rb"/ID\s*\[\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\]")


def _fixed_trailer_id(pdf: bytes, seed: bytes) -> bytes:
    """Replace pdfium's random trailer `/ID` with one derived from the inputs.

    pdfium writes a fresh random `/ID` on every save, so the same prep and Field
    Notes merged twice gave different bytes, and the same-bytes rule re-uploaded
    the standup every tick (review round 1, finding 2). The replacement keeps
    each hex string's length, so no cross-reference offset moves.
    """
    matches = list(_TRAILER_ID.finditer(pdf))
    if not matches:
        return pdf
    hexes = (hashlib.sha256(seed).hexdigest() * 4).upper().encode()
    out = bytearray(pdf)
    for match in matches:
        for group in (1, 2):
            start, end = match.span(group)
            out[start:end] = hexes[: end - start]
    return bytes(out)

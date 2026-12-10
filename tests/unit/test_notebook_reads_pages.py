"""WP-RMNT-1: rendering synthetic annotation PDFs to bounded grayscale PNGs; typed page text."""

from __future__ import annotations

import hashlib
import struct
import zlib

import pytest

from my_pa.domain.meeting.notebook_reads import PAGE_LONG_SIDES
from my_pa.infrastructure.meeting_notebooks import pages as pages_module
from my_pa.infrastructure.meeting_notebooks.pages import (
    PageImageError,
    grayscale_png,
    page_count,
    render_pages,
    typed_text,
)
from tests.notebook_reads_fixtures import annotated_pdf, typed_pdf


def _ihdr(png: bytes) -> tuple[int, int, int, int]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, depth, colour = struct.unpack(">IIBB", png[16:26])
    return width, height, depth, colour


def test_the_ink_pages_render_grayscale_at_the_long_side() -> None:
    pdf = annotated_pdf(4)
    images = render_pages(pdf, (2, 4))
    assert [image.position for image in images] == [2, 4]
    for image in images:
        width, height, depth, colour = _ihdr(image.png)
        assert (width, height) == (image.width, image.height)
        assert max(width, height) == PAGE_LONG_SIDES[0]
        assert (depth, colour) == (8, 0)  # 8-bit grayscale
        assert image.sha256 == hashlib.sha256(image.png).hexdigest()


def test_rendering_is_deterministic() -> None:
    pdf = annotated_pdf(2)
    assert render_pages(pdf, (1,))[0].png == render_pages(pdf, (1,))[0].png


def test_an_oversize_page_falls_back_to_a_smaller_long_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = render_pages(annotated_pdf(1), (1,))[0]
    monkeypatch.setattr(pages_module, "MAX_PAGE_PNG_BYTES", len(first.png) - 1)
    smaller = render_pages(annotated_pdf(1), (1,))[0]
    assert max(smaller.width, smaller.height) < PAGE_LONG_SIDES[0]


def test_a_page_too_large_at_every_side_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pages_module, "MAX_PAGE_PNG_BYTES", 10)
    with pytest.raises(PageImageError) as raised:
        render_pages(annotated_pdf(1), (1,))
    assert raised.value.code == "page_too_large"


@pytest.mark.parametrize(
    ("pdf", "positions", "code"),
    [
        (b"not a pdf", (1,), "pdf_unreadable"),
        (None, (3,), "page_missing"),
        (None, (0,), "page_missing"),
    ],
)
def test_unreadable_input_is_a_closed_code(
    pdf: bytes | None, positions: tuple[int, ...], code: str
) -> None:
    with pytest.raises(PageImageError) as raised:
        render_pages(pdf if pdf is not None else annotated_pdf(2), positions)
    assert raised.value.code == code


def test_page_count_and_typed_text() -> None:
    pdf = typed_pdf(3)
    assert page_count(pdf) == 3
    text = typed_text(pdf, 1)
    assert "Field Notes - Person 2" in text
    assert "TBR-ST-0001" in text
    assert typed_text(None, 0) == ""
    assert typed_text(pdf, None) == ""
    assert typed_text(pdf, 9) == ""


def test_the_png_encoder_round_trips() -> None:
    pixels = bytes(range(12))
    png = grayscale_png(pixels, 4, 3)
    assert _ihdr(png)[:2] == (4, 3)
    start = png.index(b"IDAT") + 4
    length = struct.unpack(">I", png[start - 8 : start - 4])[0]
    raw = zlib.decompress(png[start : start + length])
    assert raw == b"".join(b"\x00" + pixels[row * 4 : row * 4 + 4] for row in range(3))

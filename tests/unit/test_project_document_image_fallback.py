"""WP-PDI-20c: image layouts the PDF wrapper refuses are decoded by Pillow, within budget.

Synthetic images only, written here with Pillow or by hand (a tiled TIFF, and an
`ExtraSamples` value patched into a Pillow-written TIFF). Production (2026-12-16)
held 59 MP RGB-plus-extra-sample LZW TIFFs in 463 strips of 14 rows that the
wrapper refused; the memory test decodes that exact layout in a child process
and bounds its peak resident memory by the estimate the decode is admitted on.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Final

import pytest
from PIL import Image, ImageDraw

import my_pa
from my_pa.domain.project_documents.extraction import (
    IMAGE_UNDECODABLE,
    IMAGE_UNRENDERABLE,
    LEGACY_RESUMABLE,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrPage,
    PassAllowance,
    due,
)
from my_pa.infrastructure.document_extraction import image_pillow, image_raster, images
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.image_pillow import (
    PillowRefusal,
    bomb_limit,
    decode_buffer,
    pillow_cost,
    pillow_gray,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from tests.unit.test_project_document_resumable_extraction import NOW

#: Small caps: a few hundred kilopixels is "over the tile size" or "over the page cap".
TILED: Final = replace(
    ExtractionLimits(), max_ocr_pixels=100_000, ocr_tile_pixels=60_000, max_page_pixels=2_000_000
)
SCALED: Final = replace(TILED, max_page_pixels=150_000)


class GrayOcr:
    """Records every tile raster it is given (8-bit PGM), and reports one word."""

    def __init__(self) -> None:
        self.tiles: list[tuple[int, int, bytes]] = []

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "gray-ocr 1.0"

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
        magic, size, depth, pixels = image.read_bytes().split(b"\n", 3)
        assert (magic, depth) == (b"P5", b"255")
        columns, rows = (int(value) for value in size.split())
        self.tiles.append((columns, rows, pixels))
        return OcrPage("SHEET", 90.0)

    @property
    def values(self) -> set[int]:
        return {value for _, _, pixels in self.tiles for value in pixels}


def _extract(path: Path, limits: ExtractionLimits, tmp: Path) -> tuple[ExtractionResult, GrayOcr]:
    ocr = GrayOcr()
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp / "s"))
    return native.extract(path, "image", limits, PassAllowance(10, 100)), ocr


def _sheet(mode: str, size: tuple[int, int], paper: object, ink: object) -> Image.Image:
    """A `paper` sheet with an `ink` block and a one-pixel `ink` line."""
    image = Image.new(mode, size, paper)  # type: ignore[arg-type]
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 60, 40), fill=ink)  # type: ignore[arg-type]
    draw.line((0, size[1] // 2, size[0], size[1] // 2), fill=ink)  # type: ignore[arg-type]
    return image


def _rgba_tiff(path: Path, size: tuple[int, int], rows_per_strip: int = 14) -> Path:
    """The production layout: RGB plus an alpha sample, LZW, strips of 14 rows.

    Transparent white paper with opaque near-black ink.
    """
    image = _sheet("RGBA", size, (255, 255, 255, 0), (20, 20, 20, 255))
    image.save(path, compression="tiff_lzw", tiffinfo={278: rows_per_strip})
    return path


def _patch_short(path: Path, tag: int, value: int) -> None:
    """Rewrite the one-SHORT value of `tag` in a little-endian TIFF's first IFD."""
    data = bytearray(path.read_bytes())
    assert data[:4] == b"II*\x00"
    (ifd,) = struct.unpack_from("<I", data, 4)
    (count,) = struct.unpack_from("<H", data, ifd)
    for index in range(count):
        at = ifd + 2 + 12 * index
        found, kind, number = struct.unpack_from("<HHI", data, at)
        if found == tag:
            assert (kind, number) == (3, 1)
            struct.pack_into("<H", data, at + 8, value)
            path.write_bytes(bytes(data))
            return
    raise KeyError(tag)


def _tiled_tiff(
    path: Path, size: tuple[int, int], tile: int, pixel: bytes, *, depth: int = 8
) -> Path:
    """An uncompressed, chunky, tiled TIFF (gray or RGB, 8 or 16 bits) of one colour."""
    width, height = size
    samples = len(pixel) * 8 // depth
    count = -(-width // tile) * -(-height // tile)
    tile_bytes = tile * tile * len(pixel)
    entries = [
        (256, 4, 1, width),
        (257, 4, 1, height),
        (258, 3, 1, depth),
        (259, 3, 1, 1),
        (262, 3, 1, 2 if samples == 3 else 1),
        (277, 3, 1, samples),
        (284, 3, 1, 1),
        (322, 3, 1, tile),
        (323, 3, 1, tile),
    ]
    ifd = 8
    arrays = ifd + 2 + 12 * (len(entries) + 2) + 4
    data = arrays + 8 * count
    entries += [(324, 4, count, arrays), (325, 4, count, arrays + 4 * count)]
    body = bytearray(b"II*\x00" + struct.pack("<I", ifd) + struct.pack("<H", len(entries)))
    for tag, kind, number, value in entries:
        packed = struct.pack("<I", value) if kind == 4 else struct.pack("<HH", value, 0)
        body += struct.pack("<HHI", tag, kind, number) + packed
    body += struct.pack("<I", 0)
    body += struct.pack(f"<{count}I", *(data + i * tile_bytes for i in range(count)))
    body += struct.pack(f"<{count}I", *([tile_bytes] * count))
    body += pixel * (tile * tile) * count
    path.write_bytes(bytes(body))
    return path


# --- the layouts ------------------------------------------------------------------------


def test_an_rgba_lzw_tiff_in_many_strips_is_decoded_and_tiled(tmp_path: Path) -> None:
    """The production layout, smaller: the wrapper refuses it, Pillow decodes it."""
    path = _rgba_tiff(tmp_path / "sheet.tif", (700, 400))
    with Image.open(path) as written:
        assert (written.mode, len(written.tag_v2[273]), written.tag_v2[338]) == ("RGBA", 29, (2,))  # type: ignore[attr-defined]
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    result, ocr = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert len(ocr.tiles) > 1
    assert all(columns * rows <= TILED.ocr_tile_pixels for columns, rows, _ in ocr.tiles)
    # Transparent paper composited on white; opaque ink kept dark.
    assert ocr.values == {255, 20}


def test_an_rgba_tiff_over_the_page_cap_is_scaled_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _rgba_tiff(tmp_path / "sheet.tif", (700, 400))
    decoded: list[tuple[int, int]] = []

    def recording(*args: object) -> tuple[int, int, bytes]:
        columns, rows, pixels = pillow_gray(*args)  # type: ignore[arg-type]
        decoded.append((columns, rows))
        return columns, rows, pixels

    monkeypatch.setattr(images, "pillow_gray", recording)
    result, ocr = _extract(path, SCALED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    [(columns, rows)] = decoded
    assert columns * rows <= SCALED.max_page_pixels < 700 * 400
    assert abs(columns / rows - 700 / 400) < 0.01
    # The one-pixel line survives the box filter as gray, not dropped.
    assert min(ocr.values) < 200 and max(ocr.values) == 255


@pytest.mark.parametrize(
    ("extra", "ink"),
    [(0, 0), (1, 127), (2, 127)],
    ids=["unspecified extra sample", "associated alpha", "unassociated alpha"],
)
def test_every_extra_sample_kind_is_decoded(tmp_path: Path, extra: int, ink: int) -> None:
    """A 4th sample: ignored when unspecified (0), else alpha composited on white."""
    path = tmp_path / "sheet.tif"
    Image.new("RGBA", (300, 200), (0, 0, 0, 128)).save(
        path, compression="tiff_lzw", tiffinfo={278: 14}
    )
    _patch_short(path, 338, extra)
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    _, _, pixels = pillow_gray(path, "tiff", 0, (300, 200), (300, 200), 1 << 30)
    assert set(pixels) == {ink}


def test_a_ccitt_group_3_tiff_is_decoded(tmp_path: Path) -> None:
    path = tmp_path / "fax.tif"
    _sheet("1", (700, 400), 1, 0).save(path, compression="group3")
    with Image.open(path) as written:
        assert written.tag_v2[259] == 3  # type: ignore[attr-defined]
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    result, ocr = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert ocr.values == {0, 255}


@pytest.mark.parametrize(("pixel", "gray"), [(b"\x5a", 90), (b"\xff\x00\x00", 76)])
def test_a_tiled_tiff_is_decoded(tmp_path: Path, pixel: bytes, gray: int) -> None:
    path = _tiled_tiff(tmp_path / "tiled.tif", (700, 400), 64, pixel)
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    result, ocr = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert ocr.values == {gray}


def test_a_16_bit_tiled_tiff_is_scaled_to_8_bits(tmp_path: Path) -> None:
    path = _tiled_tiff(tmp_path / "tiled.tif", (700, 400), 64, struct.pack("<H", 0x5A7F), depth=16)
    with Image.open(path) as written:
        assert written.mode == "I;16"
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    result, ocr = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert ocr.values == {0x5A}


def test_a_cmyk_tiff_is_decoded(tmp_path: Path) -> None:
    path = tmp_path / "cmyk.tif"
    _sheet("CMYK", (700, 400), (0, 0, 0, 0), (0, 0, 0, 255)).save(path, compression="tiff_lzw")
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    result, ocr = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert ocr.values == {0, 255}


def test_a_png_with_alpha_is_decoded(tmp_path: Path) -> None:
    path = tmp_path / "sheet.png"
    _sheet("LA", (700, 400), (0, 0), (0, 255)).save(path)
    assert image_raster.wrap_outcome(path, "png", 0) == "layout"
    result, ocr = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert ocr.values == {0, 255}


def test_a_layout_pillow_cannot_decode_stays_a_settled_gap(tmp_path: Path) -> None:
    """A tiled TIFF whose tiles lie past the end of the file: neither decoder reads it."""
    path = _tiled_tiff(tmp_path / "tiled.tif", (700, 400), 64, b"\x5a")
    path.write_bytes(path.read_bytes()[: -64 * 64 * 20])
    result, _ = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (
        JobStatus.PARTIAL,
        (f"pages 1: {IMAGE_UNDECODABLE}",),
    )
    assert result.reason == IMAGE_UNDECODABLE
    assert IMAGE_UNDECODABLE not in LEGACY_RESUMABLE


def test_a_frame_of_another_size_than_its_header_declared_is_refused(tmp_path: Path) -> None:
    path = _rgba_tiff(tmp_path / "sheet.tif", (300, 200))
    with pytest.raises(PillowRefusal) as refused:
        pillow_gray(path, "tiff", 0, (300, 201), (300, 201), 1 << 30)
    assert refused.value.reason == "layout"


@pytest.mark.parametrize("orientation", [3, 6])
def test_the_orientation_tag_is_ignored_as_the_wrapper_ignores_it(
    tmp_path: Path, orientation: int
) -> None:
    """Stored order at the header size, on every supported Pillow (no transpose, no copy).

    Pillow 11+ reports a 5-8 orientation's swapped size at open; older releases
    transpose in `load`. Either would turn the ink block's corner or squash the page.
    """
    path = tmp_path / "turned.tif"
    _sheet("RGBA", (700, 400), (255, 255, 255, 255), (0, 0, 0, 255)).save(
        path, compression="tiff_lzw", tiffinfo={274: orientation, 278: 14}
    )
    with Image.open(path) as written:
        assert written.tag_v2[274] == orientation  # type: ignore[attr-defined]
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    columns, rows, pixels = pillow_gray(path, "tiff", 0, (700, 400), (700, 400), 1 << 30)
    assert (columns, rows) == (700, 400)
    # The ink block (10-60, 10-40) stays top-left; turned, it would be bottom-right.
    assert (pixels[20 * 700 + 20], pixels[380 * 700 + 680]) == (0, 255)
    result, _ = _extract(path, TILED, tmp_path)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())


def test_the_wrapper_path_also_draws_a_turned_tiff_in_stored_order(tmp_path: Path) -> None:
    path = tmp_path / "turned.tif"
    _sheet("1", (304, 200), 1, 0).save(path, compression="group4", tiffinfo={274: 6})
    wrapped = image_raster.wrap_outcome(path, "tiff", 0)
    assert isinstance(wrapped, image_raster.WrappedImage)
    columns, rows, pixels = image_raster.render_image(wrapped.document, 304, 200)
    assert (columns, rows) == (304, 200)
    assert (pixels[20 * 304 + 20], pixels[180 * 304 + 284]) == (0, 255)


def test_a_16_bit_white_is_zero_page_is_inverted(tmp_path: Path) -> None:
    """Pillow leaves 16-bit `WhiteIsZero` samples as stored; they are inverted here."""
    path = _tiled_tiff(tmp_path / "tiled.tif", (300, 200), 64, struct.pack("<H", 0x1000), depth=16)
    _patch_short(path, 262, 0)
    _, _, pixels = pillow_gray(path, "tiff", 0, (300, 200), (300, 200), 1 << 30)
    assert set(pixels) == {255 - 0x10}


def test_a_malformed_tiff_that_makes_pillow_raise_anything_is_a_layout_refusal(
    tmp_path: Path,
) -> None:
    """StripOffsets typed ASCII: Pillow raises `TypeError`, not `OSError`."""
    path = _tiled_tiff(tmp_path / "tiled.tif", (300, 200), 64, b"\x10")
    data = bytearray(path.read_bytes())
    (ifd,) = struct.unpack_from("<I", data, 4)
    (count,) = struct.unpack_from("<H", data, ifd)
    for index in range(count):
        at = ifd + 2 + 12 * index
        if struct.unpack_from("<H", data, at)[0] == 324:
            struct.pack_into("<H", data, at + 2, 2)  # ASCII
    path.write_bytes(bytes(data))
    with pytest.raises(TypeError), Image.open(path) as raw:
        raw.load()
    with pytest.raises(PillowRefusal) as refused:
        pillow_gray(path, "tiff", 0, (300, 200), (300, 200), 1 << 30)
    assert refused.value.reason == "layout"


@pytest.mark.parametrize("kind", ["tiff", "png", "jpeg", "bmp"])
def test_only_the_plugin_the_magic_bytes_named_is_tried(tmp_path: Path, kind: str) -> None:
    """A TGA (which Pillow opens when any plugin may be probed) is never decoded."""
    path = tmp_path / "sheet.tga"
    Image.new("L", (300, 200), 90).save(path, format="TGA")
    with Image.open(path) as probed:
        assert probed.format == "TGA"
    with pytest.raises(PillowRefusal) as refused:
        pillow_gray(path, kind, 0, (300, 200), (300, 200), 1 << 30)
    assert refused.value.reason == "layout"


def test_libtiffs_strip_or_tile_buffer_is_costed_at_the_source_depth() -> None:
    """One whole strip (or tile) is decoded at a time, at the source's bits a pixel."""
    rgba = {277: 4, 258: (8, 8, 8, 8)}
    assert decode_buffer({**rgba, 278: 6000}, 6000, 6000) == 6000 * 6000 * 4
    assert decode_buffer({**rgba, 278: 14}, 9072, 6480) == 14 * 9072 * 4
    assert decode_buffer(rgba, 6000, 6000) == 6000 * 6000 * 4  # no RowsPerStrip: one strip
    assert decode_buffer({**rgba, 322: 256, 323: 256}, 6000, 6000) == 256 * 256 * 4
    assert decode_buffer({277: 1, 258: 1, 278: 64}, 1001, 900) == 64 * 126
    # A 16-bit CMYK single strip of 134 MP: under the budget without the strip, over with it.
    cmyk16 = decode_buffer({277: 4, 258: (16, 16, 16, 16)}, 11_600, 11_600)
    assert cmyk16 == 11_600 * 11_600 * 8
    pixels = 11_600 * 11_600
    without = pillow_cost("CMYK", pixels, 99_000_000)
    with_strip = pillow_cost("CMYK", pixels, 99_000_000, 0, cmyk16)
    assert without is not None and with_strip is not None
    assert without < image_raster.MAX_RENDER_BYTES < with_strip


# --- the cost guard and Pillow's bomb limit ---------------------------------------------


def test_the_fallback_is_refused_when_its_estimate_exceeds_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _rgba_tiff(tmp_path / "sheet.tif", (700, 400))
    strip = 14 * 700 * 4  # libtiff's buffer: one 14-row strip at 4 x 8 bits a pixel
    cost = pillow_cost("RGBA", 700 * 400, 700 * 400, path.stat().st_size, strip)
    assert cost == 700 * 400 * (4 + 3) + path.stat().st_size + strip + 4 * 700 * 400
    seen: list[int] = []
    load = Image.Image.load

    def loading(image: Image.Image) -> object:
        seen.append(image.width)
        return load(image)

    monkeypatch.setattr(Image.Image, "load", loading)
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", cost - 1)
    refused, _ = _extract(path, TILED, tmp_path)
    assert refused.gaps == (f"pages 1: {IMAGE_UNDECODABLE}",)
    assert seen == []  # refused before any pixel was decoded
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", cost)
    admitted, _ = _extract(path, TILED, tmp_path)
    assert admitted.status is JobStatus.STAGED


def test_pillows_bomb_limit_is_set_from_the_budget_for_each_call_and_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _rgba_tiff(tmp_path / "sheet.tif", (300, 200))
    limits: list[int | None] = []
    opening = Image.open

    def spying(*args: object, **kwargs: object) -> Image.Image:
        limits.append(Image.MAX_IMAGE_PIXELS)
        return opening(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Image, "open", spying)
    before = Image.MAX_IMAGE_PIXELS
    pillow_gray(path, "tiff", 0, (300, 200), (300, 200), 1 << 30)
    assert limits == [bomb_limit(1 << 30)] == [(1 << 30) // 2]
    assert before == Image.MAX_IMAGE_PIXELS


def test_pillows_bomb_limit_refuses_a_frame_even_without_the_cost_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated from `pillow_cost` (forced to zero): the limit alone refuses, as cost."""
    path = _rgba_tiff(tmp_path / "sheet.tif", (300, 200))
    monkeypatch.setattr(image_pillow, "pillow_cost", lambda *args: 0)
    budget = 2 * 300 * 200 - 2  # one pixel under the cheapest decode of 60 000 pixels
    with pytest.raises(PillowRefusal) as refused:
        pillow_gray(path, "tiff", 0, (300, 200), (300, 200), budget)
    assert refused.value.reason == "cost"
    assert pillow_gray(path, "tiff", 0, (300, 200), (300, 200), budget + 2)[:2] == (300, 200)


def test_a_wrapper_cost_refusal_is_not_retried_with_pillow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a layout refusal falls back: Pillow never decodes what the wrapper costed out."""
    path = tmp_path / "sheet.tif"
    _sheet("L", (700, 400), 255, 0).save(path, compression="tiff_lzw")
    assert isinstance(image_raster.wrap_outcome(path, "tiff", 0), image_raster.WrappedImage)
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", 1)
    called: list[Path] = []

    def decoding(path: Path, *args: object) -> tuple[int, int, bytes]:
        called.append(path)
        return 1, 1, b"\xff"

    monkeypatch.setattr(images, "pillow_gray", decoding)
    refused, _ = _extract(path, TILED, tmp_path)
    assert refused.gaps == (f"pages 1: {IMAGE_UNDECODABLE}",)
    assert called == []


# --- the re-queue of `image_unrenderable` -----------------------------------------------


def test_image_unrenderable_is_due_once_and_its_successor_is_settled() -> None:
    """A job WP-PDI-20b settled is due again; what this revision writes is not."""
    assert IMAGE_UNRENDERABLE in LEGACY_RESUMABLE
    assert due(JobStatus.PARTIAL, None, IMAGE_UNRENDERABLE, now=NOW, ocr_available=True)
    later = NOW + timedelta(days=365)
    assert not due(JobStatus.PARTIAL, None, IMAGE_UNDECODABLE, now=later, ocr_available=True)


# --- memory -----------------------------------------------------------------------------

_MAKE: Final = r"""
import sys
from PIL import Image, ImageDraw
WIDTH, HEIGHT = 9072, 6480  # the production layout: 58.8 MP
image = Image.new("RGBA", (WIDTH, HEIGHT), (255, 255, 255, 0))
draw = ImageDraw.Draw(image)
for x in range(0, WIDTH, 97):
    draw.line([(x, 0), (x, HEIGHT)], fill=(20, 20, 20, 255), width=1)
for y in range(0, HEIGHT, 101):
    draw.line([(0, y), (WIDTH, y)], fill=(200, 30, 30, 255), width=2)
image.save(sys.argv[1], compression="tiff_lzw", tiffinfo={278: 14})
"""

_MAKE_SINGLE_STRIP: Final = r"""
import sys
from PIL import Image, ImageDraw
SIDE = 6000  # 36 MP RGBA, LZW, one strip: libtiff decodes all of it at once
image = Image.new("RGBA", (SIDE, SIDE), (255, 255, 255, 0))
draw = ImageDraw.Draw(image)
for x in range(0, SIDE, 97):
    draw.line([(x, 0), (x, SIDE)], fill=(20, 20, 20, 255), width=1)
image.save(sys.argv[1], compression="tiff_lzw", tiffinfo={278: SIDE})
"""

_MEASURE: Final = r"""
import json, resource, sys
from dataclasses import replace
from pathlib import Path
from my_pa.domain.project_documents.extraction import ExtractionLimits, OcrPage, PassAllowance
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch


class Ocr:
    available, version = True, "fake 1"
    def __init__(self):
        self.sizes = []
    def recognize(self, image, *, page=None):
        header = Path(image).read_bytes()[:64].split(b"\n")
        self.sizes.append(tuple(int(v) for v in header[1].split()))
        return OcrPage("SHEET", 90.0)


path = Path(sys.argv[1])
limits = ExtractionLimits()
if len(sys.argv) > 2:
    limits = replace(limits, max_page_pixels=int(sys.argv[2]))
# This process's resident peak. On Linux `ru_maxrss` survives `execve` (it would
# report the forking test worker's peak), so read `VmHWM` there instead.
def high_water() -> int:
    if sys.platform == "darwin":
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) * 1024  # KiB
    raise RuntimeError("no VmHWM")


before = high_water()
ocr = Ocr()
native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(path.parent / "s"))
result = native.extract(path, "image", limits, PassAllowance(10, 100))
peak = high_water()
print(json.dumps({"status": result.status.value, "gaps": list(result.gaps),
                  "tiles": ocr.sizes, "before": before, "peak": peak}))
"""


def _child(script: str, *args: str) -> str:
    source = str(Path(my_pa.__file__).resolve().parent.parent)
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": source},
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def test_a_59_megapixel_rgba_scan_is_ocred_within_its_estimate(tmp_path: Path) -> None:
    """Written in one child, decoded in a fresh one, so the peak is the decode's alone."""
    path = tmp_path / "sheet.tif"
    _child(_MAKE, str(path))
    with Image.open(path) as written:
        tags = written.tag_v2  # type: ignore[attr-defined]
        layout = (tags[262], tags[277], tags[259], tags[278], len(tags[273]), written.size)
    assert layout == (2, 4, 5, 14, 463, (9072, 6480))
    assert image_raster.wrap_outcome(path, "tiff", 0) == "layout"
    measured = json.loads(_child(_MEASURE, str(path)).strip().splitlines()[-1])
    assert (measured["status"], measured["gaps"]) == ("staged", [])
    assert measured["tiles"] and all(w * h <= 16_000_000 for w, h in measured["tiles"])
    pixels = 9072 * 6480
    estimate = pillow_cost("RGBA", pixels, pixels, path.stat().st_size)
    assert estimate is not None and estimate < image_raster.MAX_RENDER_BYTES
    added = measured["peak"] - measured["before"]
    print(
        f"peak RSS {measured['peak'] / 2**20:.0f} MiB, added {added / 2**20:.0f} MiB, "
        f"estimate {estimate / 2**20:.0f} MiB"
    )
    assert added < estimate, (added, estimate)


def test_a_single_strip_rgba_scan_scaled_down_stays_within_its_estimate(tmp_path: Path) -> None:
    """The strip buffer is the whole page here: without it the estimate is under the peak."""
    path = tmp_path / "sheet.tif"
    _child(_MAKE_SINGLE_STRIP, str(path))
    with Image.open(path) as written:
        tags = written.tag_v2  # type: ignore[attr-defined]
        assert (len(tags[273]), tags[278], written.mode) == (1, 6000, "RGBA")
    cap = 9_000_000  # scaled to about half each way
    measured = json.loads(_child(_MEASURE, str(path), str(cap)).strip().splitlines()[-1])
    assert (measured["status"], measured["gaps"]) == ("staged", [])
    limits = replace(ExtractionLimits(), max_page_pixels=cap)
    scale = images.image_scale(6000, 6000, limits)
    assert scale is not None and scale < 0.6
    columns, rows = images._scaled(6000, 6000, scale)
    buffer = decode_buffer(tags, 6000, 6000)
    estimate = pillow_cost("RGBA", 6000 * 6000, columns * rows, path.stat().st_size, buffer)
    assert estimate is not None
    added = measured["peak"] - measured["before"]
    print(f"added {added / 2**20:.0f} MiB, estimate {estimate / 2**20:.0f} MiB")
    assert estimate - buffer < added < estimate, (added, estimate, buffer)

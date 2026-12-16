"""WP-PDI-20b: an image over `max_page_pixels` is rendered scaled down and OCR'd, not a gap.

Synthetic images only (hand-built PNG and 1-bit TIFF bytes); a fake OCR engine
records the tile rasters it is given. The memory test renders a ~280 MP bilevel
drawing scan (36 x 48.6 in at 400 dpi) in a child process and bounds its peak
resident memory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pytest

import my_pa
from my_pa.domain.project_documents.extraction import ExtractionLimits, JobStatus, PassAllowance
from my_pa.infrastructure.document_extraction import image_raster, images, raster
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.image_raster import image_pdf, render_image
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from tests.unit.test_project_document_resumable_extraction import TileOcr, gray_png, tiff

#: Small caps so a synthetic image is "over the page cap" at a few hundred kilopixels.
SMALL: Final = replace(
    ExtractionLimits(), max_ocr_pixels=100_000, ocr_tile_pixels=60_000, max_page_pixels=400_000
)


def _bilevel_lines(width: int, height: int, step: int) -> tuple[list[bytes], list[int]]:
    """WhiteIsZero 1-bit rows with a one-pixel black vertical line every `step` columns."""
    row = bytearray((width + 7) // 8)
    columns = list(range(3, width, step))
    for x in columns:
        row[x // 8] |= 0x80 >> (x % 8)
    return [bytes(row)] * height, columns


def test_an_image_over_the_page_cap_is_rendered_smaller_and_tiled(tmp_path: Path) -> None:
    path = tmp_path / "sheet.png"
    path.write_bytes(gray_png(900, 700))  # 630 kP: over the 400 kP page cap
    ocr = TileOcr()
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp_path / "s"))
    result = native.extract(path, "image", SMALL, PassAllowance(10, 100))
    assert (result.status, result.gaps, result.inspected_units) == (JobStatus.STAGED, (), 1)
    planned = images.image_plan(900, 700, SMALL)
    assert planned is not None
    scale, tiles = planned
    assert 0.0 < scale < 1.0
    assert len(ocr.sizes) == len(tiles) > 1
    assert all(w * h <= SMALL.ocr_tile_pixels for w, h in ocr.sizes)
    # The tiles' cores cover the scaled raster: under the cap, aspect ratio kept.
    columns = max(tile.core_right for tile in tiles)
    rows = max(tile.core_bottom for tile in tiles)
    assert columns * rows <= SMALL.max_page_pixels
    assert abs(columns / rows - 900 / 700) < 0.01


def test_thin_lines_of_a_bilevel_scan_survive_the_downscale(tmp_path: Path) -> None:
    """Area averaging, not nearest-neighbour sampling: no one-pixel line drops out."""
    width, height = 1000, 1100
    rows, lines = _bilevel_lines(width, height, step=7)
    path = tmp_path / "drawing.tif"
    path.write_bytes(tiff(width, height, rows, depth=1, photometric=0, rows_per_strip=64))
    scale = images.image_scale(width, height, SMALL)
    assert scale < 0.7
    wrapped = image_pdf(path, "tiff", 0)
    assert wrapped is not None
    columns, raster_rows, pixels = render_image(wrapped, width, height, scale=scale)
    middle = pixels[(raster_rows // 2) * columns : (raster_rows // 2 + 1) * columns]
    darkest = [min(middle[max(0, round(x * scale) - 1) : round(x * scale) + 2]) for x in lines]
    # Every line is still visibly darker than the white sheet (255).
    assert max(darkest) < 200, darkest


def test_a_scaled_render_limits_pdfiums_image_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each image XObject is released once drawn, so a TIFF's strips never pile up."""
    seen: list[bool] = []
    real = raster.render_gray

    def spy(page: Any, scale: float, *, limit_image_cache: bool = False) -> Any:  # noqa: ANN401
        seen.append(limit_image_cache)
        return real(page, scale, limit_image_cache=limit_image_cache)

    monkeypatch.setattr(image_raster, "render_gray", spy)
    wrapped = image_pdf(_write(tmp_path / "a.png", gray_png(40, 30)), "png", 0)
    assert wrapped is not None
    render_image(wrapped, 40, 30)
    render_image(wrapped, 40, 30, scale=0.5)
    assert seen == [False, True]


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_an_image_too_costly_to_decode_stays_unrenderable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "sheet.png", gray_png(900, 700))
    native = NativeExtractors(ocr=TileOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    wrapped = image_raster.wrap_image(path, "png", 0)
    assert wrapped is not None
    assert wrapped.decode_bytes == 900 * 700 * 3  # 8-bit gray: 3 bytes a pixel
    monkeypatch.setattr(images, "MAX_DECODE_BYTES", wrapped.decode_bytes - 1)
    refused = native.extract(path, "image", SMALL, PassAllowance(10, 100))
    assert (refused.status, refused.gaps) == (
        JobStatus.PARTIAL,
        ("pages 1: image_unrenderable",),
    )
    monkeypatch.setattr(images, "MAX_DECODE_BYTES", wrapped.decode_bytes)
    assert native.extract(path, "image", SMALL, PassAllowance(10, 100)).status is (JobStatus.STAGED)


_MEASURE: Final = r"""
import json, resource, struct, sys, zlib
from pathlib import Path
from my_pa.domain.project_documents.extraction import ExtractionLimits, OcrPage, PassAllowance
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

WIDTH, HEIGHT, STRIP = 14_400, 19_440, 512  # 36 x 48.6 in at 400 dpi: 279.9 MP
work = Path(sys.argv[1])
line = bytearray(WIDTH // 8)
for x in range(0, WIDTH, 97):
    line[x // 8] |= 0x80 >> (x % 8)
rows = [b"\xff" * (WIDTH // 8) if y % 101 == 0 else bytes(line) for y in range(STRIP)]
block = zlib.compress(b"".join(rows), 6)
count = -(-HEIGHT // STRIP)
last = zlib.compress(b"".join(rows[: HEIGHT - STRIP * (count - 1)]), 6)
strips = [block] * (count - 1) + [last]
offsets, at = [], 8
for strip in strips:
    offsets.append(at)
    at += len(strip)
arrays, sizes = at, at + 4 * count
ifd = sizes + 4 * count
entries = [(256, 4, 1, WIDTH), (257, 4, 1, HEIGHT), (258, 3, 1, 1), (259, 3, 1, 8),
           (262, 3, 1, 0), (273, 4, count, arrays), (277, 3, 1, 1), (278, 4, 1, STRIP),
           (279, 4, count, sizes)]
body = bytearray(b"II*\x00" + struct.pack("<I", ifd))
body += b"".join(strips)
body += struct.pack(f"<{count}I", *offsets) + struct.pack(f"<{count}I", *map(len, strips))
body += struct.pack("<H", len(entries))
for tag, kind, number, value in entries:
    packed = struct.pack("<I", value) if kind == 4 else struct.pack("<HH", value, 0)
    body += struct.pack("<HHI", tag, kind, number) + packed
body += struct.pack("<I", 0)
path = work / "sheet.tif"
path.write_bytes(bytes(body))
del body, strips, rows, block


class Ocr:
    available, version = True, "fake 1"
    def __init__(self):
        self.sizes = []
    def recognize(self, image, *, page=None):
        header = Path(image).read_bytes()[:64].split(b"\n")
        self.sizes.append(tuple(int(v) for v in header[1].split()))
        return OcrPage("SHEET", 90.0)


unit = 1 if sys.platform == "darwin" else 1024  # ru_maxrss: bytes on macOS, KiB on Linux
before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit
ocr = Ocr()
native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(work / "s"))
result = native.extract(path, "image", ExtractionLimits(), PassAllowance(10, 100))
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit
print(json.dumps({"status": result.status.value, "gaps": list(result.gaps),
                  "tiles": ocr.sizes, "before": before, "peak": peak}))
"""

#: The most the render and tiled OCR of the ~280 MP bilevel scan may add to the
#: child's peak resident memory. Measured at about 330 MiB (a 100 MP raster held
#: twice while copied out of pdfium, plus pdfium's work); a full-size render
#: would need about 580 MiB. Well inside the 2 GiB extraction child.
PEAK_BOUND: Final = 450 * 1024 * 1024


def test_a_280_megapixel_bilevel_scan_is_ocred_within_bounded_memory(tmp_path: Path) -> None:
    source = str(Path(my_pa.__file__).resolve().parent.parent)
    environment = {**os.environ, "PYTHONPATH": source}
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", _MEASURE, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=120,
        env=environment,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    measured = json.loads(done.stdout.strip().splitlines()[-1])
    assert (measured["status"], measured["gaps"]) == ("staged", [])
    assert measured["tiles"] and all(w * h <= 16_000_000 for w, h in measured["tiles"])
    added = measured["peak"] - measured["before"]
    print(f"peak RSS {measured['peak'] / 2**20:.0f} MiB, added {added / 2**20:.0f} MiB")
    assert added < PEAK_BOUND, added

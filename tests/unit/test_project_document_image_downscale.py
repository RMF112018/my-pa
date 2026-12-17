"""WP-PDI-20b: an image over `max_page_pixels` is rendered scaled down and OCR'd, not a gap.

Synthetic images only (hand-built PNG and 1-bit TIFF bytes); a fake OCR engine
records the tile rasters it is given. The memory test renders a ~280 MP bilevel
drawing scan (36 x 48.6 in at 400 dpi) in a child process and bounds its peak
resident memory.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pytest

import my_pa
from my_pa.domain.project_documents.extraction import ExtractionLimits, JobStatus, PassAllowance
from my_pa.infrastructure.document_extraction import image_raster, images, raster
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.image_raster import (
    image_pdf,
    render_cost,
    render_image,
)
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


def test_an_image_too_costly_to_render_stays_undecodable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "sheet.png", gray_png(900, 700))
    native = NativeExtractors(ocr=TileOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    wrapped = image_raster.wrap_image(path, "png", 0)
    assert wrapped is not None
    assert wrapped.decode_bytes == 900 * 700 * 3  # 8-bit gray: 3 bytes a pixel
    planned = images.image_plan(900, 700, SMALL)
    assert planned is not None
    output = max(t.core_right for t in planned[1]) * max(t.core_bottom for t in planned[1])
    cost = render_cost(wrapped.decode_bytes, wrapped.data_bytes, output)
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", cost - 1)
    refused = native.extract(path, "image", SMALL, PassAllowance(10, 100))
    assert (refused.status, refused.gaps) == (
        JobStatus.PARTIAL,
        ("pages 1: image_undecodable",),
    )
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", cost)
    assert native.extract(path, "image", SMALL, PassAllowance(10, 100)).status is (JobStatus.STAGED)


def _png(width: int, height: int, color: int, depth: int) -> bytes:
    """A white PNG: gray (0), RGB (2) or palette (3) at `depth` bits a sample."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    samples = {0: 1, 2: 3, 3: 1}[color]
    row = b"\x00" + b"\xff" * ((width * samples * depth + 7) // 8)
    palette = chunk(b"PLTE", b"\xff\xff\xff" * 2) if color == 3 else b""
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, 0))
        + palette
        + chunk(b"IDAT", zlib.compress(row * height))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    ("color", "depth", "per_pixel"),
    [(0, 1, 1), (0, 8, 3), (0, 16, 6), (2, 8, 6), (2, 16, 12), (3, 8, 6)],
    ids=["bilevel", "gray 8", "gray 16", "rgb 8", "rgb 16", "palette"],
)
def test_the_decode_estimate_scales_with_bytes_a_sample(
    tmp_path: Path, color: int, depth: int, per_pixel: int
) -> None:
    """A 16-bit sample costs twice an 8-bit one; a palette is decoded to colour."""
    path = _write(tmp_path / "a.png", _png(30, 20, color, depth))
    wrapped = image_raster.wrap_image(path, "png", 0)
    assert wrapped is not None
    assert wrapped.decode_bytes == 30 * 20 * per_pixel


def test_an_uncompressed_tiff_too_large_to_wrap_is_refused_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """120 MP of uncompressed RGB (a 363 MB file, sparse here): a gap, its strips never read.

    Wrapping alone would hold about five copies of the strips (the review
    measured 1.4 GiB for this size), so the wrapper refuses on the strip byte
    counts before it reads any.
    """
    width = height = 11_000
    strip_rows = 64
    count = -(-height // strip_rows)
    strip = width * 3 * strip_rows
    data_at = 8
    arrays = data_at + strip * count
    ifd = arrays + 8 * count
    entries = [
        (256, 4, 1, width),
        (257, 4, 1, height),
        (258, 3, 3, ifd + 2 + 12 * 9 + 4),
        (259, 3, 1, 1),
        (262, 3, 1, 2),
        (273, 4, count, arrays),
        (277, 3, 1, 3),
        (278, 4, 1, strip_rows),
        (279, 4, count, arrays + 4 * count),
    ]
    path = tmp_path / "raw.tif"
    with path.open("wb") as handle:
        handle.write(b"II*\x00" + struct.pack("<I", ifd))
        handle.seek(arrays)  # the strips themselves stay a hole: never written, never read
        handle.write(struct.pack(f"<{count}I", *(data_at + n * strip for n in range(count))))
        handle.write(struct.pack(f"<{count}I", *([strip] * count)))
        handle.write(struct.pack("<H", len(entries)))
        for tag, kind, number, value in entries:
            packed = (
                struct.pack("<I", value)
                if kind == 4 or number > 1
                else struct.pack("<HH", value, 0)
            )
            handle.write(struct.pack("<HHI", tag, kind, number) + packed)
        handle.write(struct.pack("<I", 0) + struct.pack("<3H", 8, 8, 8))
    assert path.stat().st_size > 360_000_000

    def never(*_args: object) -> bytes:
        raise AssertionError("the wrapper built a PDF of a refused image")

    monkeypatch.setattr(image_raster, "_pdf", never)
    native = NativeExtractors(ocr=TileOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    refused = native.extract(path, "image", ExtractionLimits(), PassAllowance(10, 100))
    assert (refused.status, refused.gaps) == (
        JobStatus.PARTIAL,
        ("pages 1: image_undecodable",),
    )


_ESTIMATE: Final = r"""
import json, resource, struct, sys, zlib
from pathlib import Path

if sys.platform.startswith("linux"):  # the extraction child's own address-space limit
    resource.setrlimit(resource.RLIMIT_AS, (2048 * 1024 * 1024, 2048 * 1024 * 1024))
from my_pa.domain.project_documents.extraction import ExtractionLimits, OcrPage, PassAllowance
from my_pa.infrastructure.document_extraction import image_raster, images
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

work, side = Path(sys.argv[1]), int(sys.argv[2])
row = b"\xff" * (side * 3)
packer = zlib.compressobj(1)
data = b"".join(packer.compress(row) for _ in range(side)) + packer.flush()
entries = [(256, 4, 1, side), (257, 4, 1, side), (258, 3, 3, 0), (259, 3, 1, 8),
           (262, 3, 1, 2), (273, 4, 1, 8), (277, 3, 1, 3), (278, 4, 1, side),
           (279, 4, 1, len(data))]
ifd = 8 + len(data) + len(data) % 2
depths = ifd + 2 + 12 * len(entries) + 4
body = bytearray(b"II*\x00" + struct.pack("<I", ifd) + data + b"\x00" * (len(data) % 2))
body += struct.pack("<H", len(entries))
for tag, kind, number, value in entries:
    value = depths if tag == 258 else value
    packed = struct.pack("<I", value) if kind == 4 or number > 1 else struct.pack("<HH", value, 0)
    body += struct.pack("<HHI", tag, kind, number) + packed
body += struct.pack("<I", 0) + struct.pack("<3H", 8, 8, 8)
path = work / "colour.tif"
path.write_bytes(bytes(body))
del body, data
limits = ExtractionLimits()
scale, tiles = images.image_plan(side, side, limits)
wrapped = image_raster.wrap_image(path, "tiff", 0)
columns, rows = images._scaled(side, side, scale)
estimate = image_raster.render_cost(wrapped.decode_bytes, wrapped.data_bytes, columns * rows)
del wrapped


class Ocr:
    available, version = True, "fake 1"
    def recognize(self, image, *, page=None):
        return OcrPage("SHEET", 90.0)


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
native = NativeExtractors(ocr=Ocr(), scratch=ProtectedScratch(work / "s"))
result = native.extract(path, "image", limits, PassAllowance(10, 100))
peak = high_water()
print(json.dumps({"status": result.status.value, "gaps": list(result.gaps),
                  "estimate": estimate, "budget": image_raster.MAX_RENDER_BYTES,
                  "before": before, "peak": peak}))
"""


def _run(script: str, *args: str) -> dict[str, Any]:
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
    measured: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return measured


@pytest.mark.parametrize("side", [8000, 10500], ids=["64 MP whole size", "110 MP scaled"])
def test_a_single_strip_colour_scan_stays_within_its_render_estimate(
    tmp_path: Path, side: int
) -> None:
    """A real estimate against a real render: RGB in one strip, at scale 1 and scaled down.

    The decode of one colour XObject is the costliest case per pixel. Its
    resident peak must not exceed `render_cost`, which must fit the budget (on
    Linux the child runs under the extraction child's 2 GiB `RLIMIT_AS`).
    """
    measured = _run(_ESTIMATE, str(tmp_path), str(side))
    assert (measured["status"], measured["gaps"]) == ("staged", [])
    added = measured["peak"] - measured["before"]
    print(f"estimate {measured['estimate'] / 2**20:.0f} MiB, measured {added / 2**20:.0f} MiB")
    assert added <= measured["estimate"] <= measured["budget"], measured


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
native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(work / "s"))
result = native.extract(path, "image", ExtractionLimits(), PassAllowance(10, 100))
peak = high_water()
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


def test_an_image_no_scale_can_fit_under_the_cap_has_no_scale(tmp_path: Path) -> None:
    """A sliver: every side keeps at least one pixel, so no factor fits it; a gap."""
    tiny = replace(SMALL, max_ocr_pixels=10, ocr_tile_pixels=10, max_page_pixels=100)
    assert images.image_scale(1, 5000, tiny) is None
    assert images.image_plan(1, 5000, tiny) is None
    assert images.image_scale(5000, 1, tiny) is None
    fitted = images.image_scale(200, 100, tiny)
    assert fitted is not None and 0.0 < fitted < 1.0
    path = _write(tmp_path / "sliver.png", gray_png(1, 5000))
    native = NativeExtractors(ocr=TileOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    refused = native.extract(path, "image", tiny, PassAllowance(10, 100))
    assert refused.gaps == ("pages 1: image_undecodable",)

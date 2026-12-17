"""WP-PDI-20d: a failed OCR tile is re-read in sub-tiles, and what still fails is kept partial.

Synthetic rasters only. `MarkerOcr` reads each PGM it is given: every pixel
darker than white is a word (its value names it), and `BAD` pixels make the
recognition slow (pattern b) or hang (pattern a) depending on the region's
area, as production's 59 MP scans did; a fake clock moves by the time each
recognition would take, so timeouts, budgets and deadlines are exact.
"""

from __future__ import annotations

import json
import math
import re
import struct
import zlib
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest

from my_pa.domain.project_documents.extraction import (
    LEGACY_RESUMABLE,
    OCR_FAILED,
    OCR_REGION_FAILED,
    PAGE_RENDER_FAILED,
    ExtractionLimits,
    ExtractionResult,
    JobKey,
    JobStatus,
    NewJob,
    OcrPage,
    OcrWord,
    PageProgress,
    PassAllowance,
    Tile,
    checkpoint_profile,
    due,
    is_progress,
    plan_tiles,
)
from my_pa.infrastructure.document_extraction import images as images_module
from my_pa.infrastructure.document_extraction import isolated as isolated_module
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction import raster
from my_pa.infrastructure.document_extraction.images import extract_image
from my_pa.infrastructure.document_extraction.raster import (
    PageRecovery,
    PageUnfinishedError,
    page_recovery,
    recognition_gate,
    recognize_raster,
    sub_timeout,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError, TesseractOcr
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    NOW,
    PRINCIPAL,
    WIDTHS,
    FailingOcr,
    PageOcr,
    Passes,
    TileOcr,
    _pgm_size,
    scanned_pdf,
)

#: A pixel that makes its region slow or hang (production's hatching or noise).
BAD: Final = 250
#: Seconds per megapixel: a normal region (27-33 s for a 15 MP tile in
#: production) and a slow one (177.5 s for one).
NORMAL_RATE: Final = 2.0
SLOW_RATE: Final = 11.7
#: The OCR engine's own timeout, production's `pdi_extraction_ocr_timeout_seconds`.
T0: Final = 60.0
SIDE: Final = 2048
OVERLAP: Final = 64
TILE_PIXELS: Final = 1_200_000
#: The child limits as `isolated` sets them in production (480 s child, 60 s timeout).
CHILD: Final = replace(
    DEFAULTS,
    max_ocr_pixels=TILE_PIXELS,
    ocr_tile_pixels=TILE_PIXELS,
    ocr_tile_overlap=OVERLAP,
    ocr_seconds=int(T0),
    ocr_window_seconds=418,
)


@dataclass
class Clock:
    now: float = 1000.0

    def monotonic(self) -> float:
        return self.now


def _read_pgm(path: Path) -> tuple[int, int, bytes]:
    data = path.read_bytes()
    magic, size, _depth, body = data.split(b"\n", 3)
    assert magic == b"P5"
    columns, rows = (int(value) for value in size.split())
    return columns, rows, body


#: A failure the same content always repeats: settled as lost at the deepest level.
UNREADABLE: Final = "ocr_output_too_large"


@dataclass
class MarkerOcr:
    """Reads markers from PGMs; slow or hanging where `BAD` pixels are (module docstring).

    `hang_over`: a region holding a `BAD` pixel hangs when its area is over this
    (pattern a); otherwise it runs at `SLOW_RATE` (pattern b). `whole_file`: the
    code a direct file recognition fails with (`None`: it is refused as unreadable).
    `code`: what a region over its time fails with (`UNREADABLE` for content the
    engine can never read, which is settled as lost at the deepest level; a
    timeout is only ever deferred there).
    """

    clock: Clock
    hang_over: int | None = None
    whole_file: str = "ocr_timeout"
    code: str = "ocr_timeout"
    unavailable_after: int | None = None
    calls: list[tuple[int, int, float | None]] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "marker-ocr 1"

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        limit = T0 if timeout is None else min(T0, timeout)
        if self.unavailable_after is not None and len(self.calls) >= self.unavailable_after:
            raise OcrFailedError("ocr_engine_unavailable")
        if image.suffix != ".pgm":
            self.calls.append((0, 0, timeout))
            self.clock.now += limit
            raise OcrFailedError(self.whole_file)
        columns, rows, body = _read_pgm(image)
        self.calls.append((columns, rows, timeout))
        bad = BAD in body
        if bad and self.hang_over is not None and columns * rows > self.hang_over:
            seconds = math.inf
        else:
            seconds = columns * rows / 1e6 * (SLOW_RATE if bad else NORMAL_RATE)
        if seconds > limit:
            self.clock.now += limit
            raise OcrFailedError(self.code)
        self.clock.now += seconds
        words: list[OcrWord] = []
        for found in re.finditer(rb"[^\xff]", body):
            value = found.group()[0]
            if value == BAD:
                continue
            y, x = divmod(found.start(), columns)
            words.append(OcrWord(f"w{value}", x, y, 1, 1, (1, 1, len(words) + 1), 90.0))
        return OcrPage(" ".join(word.text for word in words), 90.0, tuple(words))


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


def _raster(bad: tuple[int, int] | None = None) -> tuple[bytes, list[str]]:
    """A white `SIDE` square with 144 markers on a grid, and an optional `BAD` pixel."""
    pixels = bytearray(b"\xff" * (SIDE * SIDE))
    names = []
    for row in range(12):
        for column in range(12):
            value = 1 + row * 12 + column
            x, y = 40 + column * 170, 40 + row * 170
            pixels[y * SIDE + x] = value
            names.append(f"w{value}")
    if bad is not None:
        pixels[bad[1] * SIDE + bad[0]] = BAD
    return bytes(pixels), names


def _tiles() -> tuple[Tile, ...]:
    tiles = plan_tiles(SIDE, SIDE, tile_pixels=TILE_PIXELS, overlap=OVERLAP)
    assert len(tiles) == 4
    return tiles


def _words(page: OcrPage) -> list[str]:
    return [word.text for word in page.words]


def _recover(
    ocr: MarkerOcr,
    tmp: Path,
    pixels: bytes,
    *,
    limits: ExtractionLimits = CHILD,
    deadline: float | None = None,
    hard_deadline: float | None = None,
    allowance: PassAllowance | None = None,
    progress: PageProgress | None = None,
) -> tuple[raster.RasterText, PageRecovery]:
    tiles = _tiles()
    clock = ocr.clock
    recovery = page_recovery(limits, None if allowance is None else allowance.spend_ocr)
    gate = recognition_gate(deadline, hard_deadline, limits, clock.monotonic)
    scratch = ProtectedScratch(tmp / "s")
    scratch.prepare()
    read = recognize_raster(
        SIDE,
        SIDE,
        pixels,
        tiles,
        ocr,
        scratch,
        gate,
        recovery=recovery,
        overlap=OVERLAP,
        progress=progress,
    )
    return read, recovery


def _passes(
    ocr: MarkerOcr, tmp: Path, pixels: bytes, seconds: float, limit: int = 20
) -> tuple[raster.RasterText, list[PageProgress]]:
    """Pass after pass of `seconds` each, resuming the page, until it settles."""
    left: list[PageProgress] = []
    progress = None
    for _ in range(limit):
        try:
            read, _ = _recover(
                ocr, tmp, pixels, deadline=ocr.clock.now + seconds, progress=progress
            )
        except PageUnfinishedError as unfinished:
            assert unfinished.progress is not None
            progress = unfinished.progress
            left.append(progress)
            continue
        return read, left
    raise AssertionError("the page never settled")


# --- split and retry, breadth first -----------------------------------------------------


def test_a_slow_region_is_split_and_every_word_is_read(tmp_path: Path) -> None:
    """A tile that times out whole is read in full as sixteen sub-tiles.

    The fake hangs on a region over 0.6 MP holding the bad pixel, so the planned
    tile times out and its sixteenths (~0.09 MP) read, each under its own timeout.
    """
    clean, names = _raster()
    pixels, _ = _raster(bad=(300, 300))
    ocr_slow = MarkerOcr(Clock(), hang_over=600_000)
    read, _ = _recover(ocr_slow, tmp_path, pixels)
    whole, _ = _recover(MarkerOcr(Clock()), tmp_path, clean)
    assert sorted(_words(read.page)) == sorted(names) == sorted(_words(whole.page))
    assert len(_words(read.page)) == len(set(_words(read.page)))
    assert read.lost_pixels == 0
    events = dict(read.events)
    assert (events["failed_ocr_timeout"], events["split"], events["subtile_read"]) == (1, 1, 16)
    assert "region_lost" not in events
    # Planned tiles run at the engine's own timeout; sub-tiles at their own, shorter one.
    assert [timeout for *_, timeout in ocr_slow.calls[:4]] == [None] * 4
    assert {timeout for *_, timeout in ocr_slow.calls[4:]} == {T0 / 3}


def test_words_come_in_reading_order_tile_by_tile_whatever_their_level(tmp_path: Path) -> None:
    """Planned tile 0's sub-tiles come before tile 1's words, in their own grid order."""
    pixels, _ = _raster(bad=(300, 300))
    read, _ = _recover(MarkerOcr(Clock(), hang_over=600_000), tmp_path, pixels)
    tiles = _tiles()
    owners = [
        next(n for n, tile in enumerate(tiles) if tile.owns(word.left, word.top))
        for word in read.page.words
    ]
    assert owners == sorted(owners)
    # Within tile 0, the sixteen sub-tiles in row-major order: lines keyed in that order.
    keys = [word.line[0] // 1_000_000 for word in read.page.words]
    assert keys == sorted(keys)
    first = [word for word in read.page.words if word.line[0] // 1_000_000 < 16]
    assert [(w.top // 256, w.left // 256) for w in first] == sorted(
        (w.top // 256, w.left // 256) for w in first
    )


def test_sub_tile_timeouts_scale_with_area_within_their_bounds() -> None:
    tile = 4600 * 3304  # production's tile
    assert sub_timeout(T0, tile // 16, tile) == T0 / 3  # 7.5 s by area: the floor
    assert sub_timeout(T0, tile // 4, tile) == T0 / 2  # 2 x a quarter of 60 s
    assert sub_timeout(T0, tile, tile) == T0  # never above the engine's
    assert sub_timeout(0, tile // 16, tile) is None  # in process: no timeout at all
    # Production's slow tile (177.5 s for 15.2 MP) is ~14.3 s for a sixteenth with its
    # band (1278 x 954), under the 20 s a sub-tile gets; a normal one (~33 s) is ~2.5 s.
    assert 177.5 / (tile / 1e6) * (1278 * 954 / 1e6) < T0 / 3


def test_split_depth_and_size_are_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreadable region is split twice and no further, then lost alone."""
    monkeypatch.setattr(raster, "MIN_SIDE", 64)
    pixels, names = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=0, code=UNREADABLE)
    read, _ = _recover(ocr, tmp_path, pixels)
    events = dict(read.events)
    # 4 planned + 16 at depth 1 + 4 at depth 2; the hanging 2 x 2 child is not split again.
    assert len(ocr.calls) == 4 + 16 + 4
    assert (events["split"], events["lost_depth"], events["region_lost"]) == (2, 1, 1)
    assert read.lost_pixels == 128 * 128
    # Only the marker in the lost 128 x 128 core [256, 384) is missing: (380, 380), w27.
    assert sorted(_words(read.page)) == sorted(set(names) - {"w27"})
    assert min(min(columns, rows) for columns, rows, _ in ocr.calls[4:]) >= 64


def test_no_sub_tile_core_is_cut_below_the_minimum_side(tmp_path: Path) -> None:
    """At the default `MIN_SIDE` (256) a 1024 core splits into 256 cores and stops there."""
    pixels, _ = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=0, code=UNREADABLE)
    read, _ = _recover(ocr, tmp_path, pixels)
    events = dict(read.events)
    assert len(ocr.calls) == 4 + 16
    assert (events["split"], events["lost_size"]) == (1, 1)
    assert read.lost_pixels == 256 * 256


def test_breadth_first_reads_every_clean_sibling_before_a_dense_spot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One hanging spot in tile 0 does not starve its fifteen clean siblings.

    Planned tiles take 60 s (tile 0 times out) + 3 x ~2.4 s; the first level 20 s
    (the dense sub-tile) + 15 x ~0.2 s, to ~90 s; the pass ends at 95 s, during
    the second level. Every clean sibling is read; only the dense spot's own
    children wait. Depth first would have spent 20 s on each of those children
    before any sibling, and been cut off with fifteen siblings unread.
    """
    monkeypatch.setattr(raster, "MIN_SIDE", 64)
    pixels, _ = _raster(bad=(100, 100))
    ocr = MarkerOcr(Clock(), hang_over=0, code=UNREADABLE)
    with pytest.raises(PageUnfinishedError) as stopped:
        _recover(ocr, tmp_path, pixels, deadline=ocr.clock.now + 95)
    progress = stopped.value.progress
    assert progress is not None
    depths = sorted(len(path) - 1 for path, _, _ in progress.read)
    assert depths == [0, 0, 0] + [1] * 15
    assert [len(path) - 1 for path, _, _ in progress.pending] == [2, 2, 2]
    assert [len(path) - 1 for path, _ in progress.lost] == [2]  # the dense grandchild


def test_words_outside_a_lost_region_are_kept(tmp_path: Path) -> None:
    """The unreadable 256 x 256 core [0, 256) loses its four markers; the other 140 stay."""
    pixels, names = _raster(bad=(100, 100))
    ocr = MarkerOcr(Clock(), hang_over=0, code=UNREADABLE)
    read, _ = _recover(ocr, tmp_path, pixels)
    assert read.lost_pixels == 256 * 256
    assert sorted(_words(read.page)) == sorted(set(names) - {"w1", "w2", "w13", "w14"})
    events = dict(read.events)
    assert (events["region_lost_pixels"], events["page_pixels"]) == (256 * 256, SIDE * SIDE)


def test_without_recovery_a_failed_tile_still_fails_the_raster(tmp_path: Path) -> None:
    pixels, _ = _raster(bad=(300, 300))
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    with pytest.raises(OcrFailedError, match="ocr_timeout"):
        recognize_raster(SIDE, SIDE, pixels, _tiles(), MarkerOcr(Clock(), hang_over=0), scratch)


# --- defer, never drop -------------------------------------------------------------------


def _all_tiles_hang() -> bytes:
    pixels = bytearray(_raster()[0])
    # Each in the middle of one sub-tile's core, outside its neighbours' bands.
    for x, y in ((384, 384), (1408, 384), (384, 1408), (1408, 1408)):
        pixels[y * SIDE + x] = BAD
    return bytes(pixels)


def test_a_page_deferred_pass_after_pass_keeps_every_read_and_settles(tmp_path: Path) -> None:
    """Four hanging tiles in 200 s passes: never thrown away, and settled in the second.

    Before, the planned reads were discarded at the deadline and the page was
    deferred on every attempt. Now each pass adds reads (monotonic) and the page
    settles with every word but the four lost 256 x 256 cores' markers.
    """
    ocr = MarkerOcr(Clock(), hang_over=0, code=UNREADABLE)
    read, deferred = _passes(ocr, tmp_path, _all_tiles_hang(), seconds=200)
    reads = [progress.reads for progress in deferred]
    assert reads == sorted(set(reads)) and reads[0] == 4  # pass 1: four timeouts
    assert len(ocr.calls) == 4 + 4 * 16  # no region is read twice
    assert read.lost_pixels == 4 * 256 * 256
    assert len(_words(read.page)) == 144 - 4  # four lost cores, one marker each
    assert dict(read.events)["resumed"] == 1


def test_a_page_left_at_the_child_window_keeps_its_reads(tmp_path: Path) -> None:
    pixels, names = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=600_000)
    with pytest.raises(PageUnfinishedError) as stopped:
        _recover(ocr, tmp_path, pixels, hard_deadline=ocr.clock.now + 65)
    progress = stopped.value.progress
    # Tile 0 timed out (60 s), tiles 1-3 started before 65 s; its sub-tiles wait.
    assert progress is not None and (progress.reads, len(progress.pending)) == (4, 16)
    read, _ = _recover(ocr, tmp_path, pixels, progress=progress)
    assert sorted(_words(read.page)) == sorted(names)
    assert len(ocr.calls) == 4 + 16


def test_the_engine_going_away_defers_the_page_with_its_reads(tmp_path: Path) -> None:
    pixels, _ = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=600_000, unavailable_after=6)
    with pytest.raises(PageUnfinishedError) as stopped:
        _recover(ocr, tmp_path, pixels)
    assert stopped.value.reason == "ocr_engine_unavailable"
    assert stopped.value.progress is not None and stopped.value.progress.reads == 6


def test_a_page_resumes_only_its_own_progress(tmp_path: Path) -> None:
    pixels, _ = _raster()
    with pytest.raises(ValueError, match="another_page"):
        _recover(MarkerOcr(Clock()), tmp_path, pixels, progress=PageProgress(page=2))


def test_page_progress_round_trips_and_refuses_anything_malformed(tmp_path: Path) -> None:
    pixels, _ = _raster(bad=(300, 300))
    with pytest.raises(PageUnfinishedError) as stopped:
        _recover(
            MarkerOcr(Clock(), hang_over=600_000),
            tmp_path,
            pixels,
            deadline=Clock().now + 70,
        )
    progress = stopped.value.progress
    assert progress is not None and progress.read and progress.pending
    assert PageProgress.from_json(json.loads(json.dumps(progress.to_json()))) == progress
    good = progress.to_json()
    for bad in (
        {**good, "page": 0},
        {**good, "reads": -1},
        {**good, "pending": [[[0], [0, 0, 0, 0, 10, 10, 5, 5, 4, 4], 1]]},  # core outside
        {**good, "read": [[[], good["read"][0][1], good["read"][0][2]]]},  # type: ignore[index]
        {key: value for key, value in good.items() if key != "lost"},
        [good],
    ):
        with pytest.raises(ValueError, match="progress"):
            PageProgress.from_json(bad)


def test_sub_tiles_are_charged_to_the_allowance_by_area_and_never_wait(tmp_path: Path) -> None:
    pixels, _ = _raster(bad=(300, 300))
    allowance = PassAllowance(pages=0, ocr_pages=10)
    _, recovery = _recover(
        MarkerOcr(Clock(), hang_over=600_000), tmp_path, pixels, allowance=allowance
    )
    # Sixteen sub-tiles with their bands (~1.4 MP in all) are two units of 1.2 MP.
    assert (recovery.units, recovery.spent_units, allowance.used_ocr_pages) == (2, 2, 2)
    empty = PassAllowance(pages=0, ocr_pages=0)
    read, recovery = _recover(
        MarkerOcr(Clock(), hang_over=600_000), tmp_path, pixels, allowance=empty
    )
    assert read.lost_pixels == 0 and recovery.spent_units == 0


# --- images and PDFs --------------------------------------------------------------------


def _png(width: int, height: int, dark: tuple[int, int, int] | None = None) -> bytes:
    """A white grayscale PNG, with an optional black square `(left, top, side)`."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = []
    for y in range(height):
        row = bytearray(b"\xff" * width)
        if dark is not None and dark[1] <= y < dark[1] + dark[2]:
            row[dark[0] : dark[0] + dark[2]] = b"\x00" * dark[2]
        rows.append(b"\x00" + bytes(row))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 1))
        + chunk(b"IEND", b"")
    )


@dataclass
class DarkOcr:
    """Fails a whole file; reads a PGM as one word, and hangs on any holding a dark pixel."""

    clock: Clock
    code: str = "ocr_timeout"
    calls: list[tuple[int, int, float | None]] = field(default_factory=list)

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "dark-ocr 1"

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        limit = T0 if timeout is None else timeout
        if image.suffix != ".pgm":
            self.calls.append((0, 0, timeout))
            self.clock.now += limit
            raise OcrFailedError("ocr_timeout")
        columns, rows, body = _read_pgm(image)
        self.calls.append((columns, rows, timeout))
        if min(body) < 128:
            self.clock.now += limit
            raise OcrFailedError(self.code)
        self.clock.now += 1.0
        word = OcrWord(f"r{len(self.calls)}", columns // 2, rows // 2, 2, 2, (1, 1, 1), 90.0)
        return OcrPage(word.text, 90.0, (word,))


IMAGE_LIMITS: Final = replace(CHILD, max_ocr_pixels=2_000_000, ocr_tile_pixels=2_000_000)


def _image(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, dark: tuple[int, int, int] | None
) -> tuple[Path, Clock, ProtectedScratch]:
    clock = Clock()
    monkeypatch.setattr(images_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    scratch = ProtectedScratch(tmp / "s")
    scratch.prepare()
    path = tmp / "s" / "capture-scan.png"
    path.write_bytes(_png(1024, 1024, dark))
    return path, clock, scratch


def test_an_image_whose_whole_recognition_times_out_is_read_in_sub_tiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, clock, scratch = _image(tmp_path, monkeypatch, None)
    ocr = DarkOcr(clock)
    allowance = PassAllowance(pages=0, ocr_pages=10)
    result = extract_image(
        path, IMAGE_LIMITS, allowance, ocr, clock.now + 600, scratch, (1, 1), clock.now + 418
    )
    assert (result.status, result.gaps, result.done_through) == (JobStatus.STAGED, (), 1)
    assert len(result.units) == 1 and len(result.units[0].text.split()) == 16
    events = dict(result.ocr_events)
    assert (events["failed_ocr_timeout"], events["subtile_read"]) == (1, 16)


def test_an_image_keeps_its_text_around_a_lost_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, clock, scratch = _image(tmp_path, monkeypatch, (400, 400, 20))
    ocr = DarkOcr(clock, UNREADABLE)
    result = extract_image(
        path,
        IMAGE_LIMITS,
        PassAllowance(pages=0, ocr_pages=10),
        ocr,
        clock.now + 600,
        scratch,
        (1, 1),
        clock.now + 418,
    )
    assert result.status is JobStatus.PARTIAL
    assert (result.reason, result.gaps) == (OCR_REGION_FAILED, ("pages 1: ocr_region_failed",))
    assert result.done_through == 1 and result.ocr_pages == 1
    assert len(result.units[0].text.split()) == 15
    events = dict(result.ocr_events)
    assert (events["region_lost"], events["region_lost_pixels"]) == (1, 256 * 256)


def test_an_unfinished_image_resumes_in_a_later_pass_and_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole-file read times out past the pass deadline: kept, then resumed in sub-tiles."""
    path, clock, scratch = _image(tmp_path, monkeypatch, None)
    allowance = PassAllowance(pages=0, ocr_pages=10)
    first = extract_image(
        path, IMAGE_LIMITS, allowance, DarkOcr(clock), clock.now + 30, scratch, (1, 1)
    )
    assert (first.done_through, first.status, allowance.used_ocr_pages) == (
        0,
        JobStatus.PARTIAL,
        1,
    )
    assert first.progress is not None
    assert (first.progress.reads, len(first.progress.pending)) == (1, 16)
    assert dict(first.ocr_events)["deferred"] == 1
    again = DarkOcr(clock)
    later = extract_image(
        path,
        IMAGE_LIMITS,
        allowance,
        again,
        clock.now + 600,
        scratch,
        (1, 1),
        progress=first.progress,
    )
    assert (later.done_through, later.status, later.progress) == (1, JobStatus.STAGED, None)
    assert len(again.calls) == 16 and (0, 0, None) not in again.calls  # the file is not re-read


def test_the_engine_going_away_mid_recovery_stops_the_window_for_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr(images_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path = tmp_path / "s" / "capture-scan.png"
    path.write_bytes(_png(1024, 1024))
    ocr = MarkerOcr(clock, unavailable_after=3)
    allowance = PassAllowance(pages=0, ocr_pages=10)
    result = extract_image(
        path, IMAGE_LIMITS, allowance, ocr, clock.now + 600, scratch, (1, 1), clock.now + 418
    )
    assert (result.reason, result.retry, result.done_through) == ("ocr_engine_unavailable", True, 0)
    # The whole file and two sub-tiles were read: kept for when the engine is back.
    assert result.progress is not None and result.progress.reads == 3
    assert allowance.used_ocr_pages == 2  # the page, and its sub-tiles' first unit


def test_a_pdf_page_failing_whole_is_recovered_or_settled_with_its_text(passes: Passes) -> None:
    """In process (no timeouts): a page whose raster fails is read in sub-tiles."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))
    width = int(WIDTHS[1] * 200 / 72) + 1
    passes.ocr = FailingOcr({width, width - 1}, UNREADABLE)  # the page and every sub-tile
    counts = passes.run(max_seconds=100.0, checkpoint_pages=25)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["gaps"]) == (
        "partial",
        OCR_REGION_FAILED,
        ["pages 2: ocr_region_failed"],
    )
    assert counts["ocr_failed_ocr_output_too_large"] >= 1 and counts["ocr_region_lost"] >= 1
    assert counts["ocr_region_lost_pixels"] > 0 and counts["ocr_split"] >= 1


# --- the one re-run of legacy `ocr_failed` partials --------------------------------------


def test_ocr_failed_is_legacy_and_its_successors_are_settled() -> None:
    assert OCR_FAILED in LEGACY_RESUMABLE
    assert due(JobStatus.PARTIAL, None, OCR_FAILED, now=NOW, ocr_available=True)
    for code in (OCR_REGION_FAILED, PAGE_RENDER_FAILED):
        assert code not in LEGACY_RESUMABLE
        assert not due(JobStatus.PARTIAL, None, code, now=NOW, ocr_available=True)
    # Not by a profile bump: only checkpoints holding `ocr_failed` are read again.
    assert checkpoint_profile(DEFAULTS, "image").startswith("cp3-")
    assert checkpoint_profile(DEFAULTS, "pdf").startswith("cp1-")


def _legacy_ocr_failed(passes: Passes) -> JobKey:
    data = scanned_pdf(WIDTHS[:3])
    key = passes.add("A/scan.pdf", data)
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    passes.store.rows[key].update(status="partial", reason=OCR_FAILED, gaps=["pages 2: ocr_failed"])
    return key


def test_a_legacy_ocr_failed_pdf_is_read_once_more_and_staged(passes: Passes) -> None:
    key = _legacy_ocr_failed(passes)
    passes.run(max_seconds=100.0, checkpoint_pages=25)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["gaps"], row["attempts"]) == ("staged", None, [], 1)
    passes.now = NOW + timedelta(days=30)
    assert passes.run(max_seconds=100.0, checkpoint_pages=25)["due"] == 0


def test_a_legacy_ocr_failed_pdf_still_failing_is_settled_after_one_retry(passes: Passes) -> None:
    key = _legacy_ocr_failed(passes)
    width = int(WIDTHS[1] * 200 / 72) + 1
    passes.ocr = FailingOcr({width, width - 1}, UNREADABLE)
    passes.run(max_seconds=100.0, checkpoint_pages=25)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["attempts"]) == ("partial", OCR_REGION_FAILED, 1)
    passes.now = NOW + timedelta(days=30)
    assert passes.run(max_seconds=100.0, checkpoint_pages=25)["due"] == 0
    assert passes.store.rows[key]["attempts"] == 1


# --- the reason reaches the run counts ---------------------------------------------------


def _payload(result: ExtractionResult, **extra: object) -> bytes:
    document = {
        **{key: value for key, value in asdict(result).items() if key != "units"},
        "status": result.status.value,
        "units": [],
        "used_pages": 0,
        "used_ocr_pages": 0,
        **extra,
    }
    return json.dumps(document).encode("utf-8")


def test_the_childs_ocr_events_cross_to_the_parent_validated() -> None:
    result = ExtractionResult(
        JobStatus.PARTIAL,
        OCR_REGION_FAILED,
        gaps=("pages 1: ocr_region_failed",),
        ocr_events=(("failed_ocr_timeout", 2), ("region_lost_pixels", 65536)),
    )
    allowance = PassAllowance(pages=1, ocr_pages=1)
    decoded = isolated_module._decode(_payload(result), allowance)
    assert decoded.ocr_events == result.ocr_events
    for bad in ([["Bad-Name", 1]], [["ok", -1]], [["ok", 1.5]], [["ok", True]], "x"):
        decoded = isolated_module._decode(_payload(result, ocr_events=bad), allowance)
        assert (decoded.status, decoded.reason) == (JobStatus.DEFERRED, "extractor_error")


# --- the engine's per-recognition timeout -------------------------------------------------


def _sleeping_engine(tmp: Path) -> Path:
    script = tmp / "fake-tesseract"
    script.write_text("#!/bin/sh\nsleep 5\n")
    script.chmod(0o700)
    return script


@pytest.mark.parametrize(("engine", "call"), [(30.0, 0.3), (0.3, 30.0)])
def test_a_recognition_timeout_only_ever_shortens_the_engines(
    tmp_path: Path, engine: float, call: float
) -> None:
    import time

    image = tmp_path / "s" / "capture-page.pgm"
    image.parent.mkdir()
    image.write_bytes(b"P5 1 1 255 \x00")
    ocr = TesseractOcr(str(_sleeping_engine(tmp_path)), timeout_seconds=engine, known_version="1")
    started = time.monotonic()
    with pytest.raises(OcrFailedError, match="ocr_timeout"):
        ocr.recognize(image, timeout=call)
    assert time.monotonic() - started < 3.0


# --- PDF pages: render failures, and the engine going away -------------------------------


@dataclass
class LostOcr:
    """The page times out, then the engine is gone (its binary removed mid-pass)."""

    calls: int = 0

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "lost-ocr 1"

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        self.calls += 1
        raise OcrFailedError("ocr_timeout" if self.calls == 1 else "ocr_engine_unavailable")


def _pdf(tmp: Path) -> tuple[Path, ProtectedScratch]:
    scratch = ProtectedScratch(tmp / "s")
    scratch.prepare()
    path = tmp / "s" / "capture-scan.pdf"
    path.write_bytes(scanned_pdf(WIDTHS[:2]))
    return path, scratch


def test_a_pdf_page_pdfium_cannot_plan_is_a_settled_render_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, scratch = _pdf(tmp_path)
    real = pdf_module.page_plan

    def plan(document: object, index: int, limits: ExtractionLimits, *args: object) -> object:
        if index == 1:
            raise ValueError("unrenderable")
        return real(document, index, limits, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(pdf_module, "page_plan", plan)
    allowance = PassAllowance(pages=10, ocr_pages=10)
    result = pdf_module.extract_pdf(path, DEFAULTS, allowance, TileOcr(), scratch, None, (1, 2))
    assert (result.reason, result.gaps, result.done_through) == (
        PAGE_RENDER_FAILED,
        ("pages 2: page_render_failed",),
        2,
    )


def test_the_engine_going_away_mid_recovery_stops_a_pdf_window_for_a_retry(
    tmp_path: Path,
) -> None:
    path, scratch = _pdf(tmp_path)
    allowance = PassAllowance(pages=10, ocr_pages=10)
    ocr = LostOcr()
    result = pdf_module.extract_pdf(path, CHILD, allowance, ocr, scratch, None, (1, 2))
    assert (result.reason, result.retry, result.done_through) == ("ocr_engine_unavailable", True, 0)
    assert ocr.calls == 2  # the page, then its first sub-tile
    # The page's timeout split it: its sixteen sub-tiles wait for the engine.
    assert result.progress is not None
    assert (result.progress.page, result.progress.reads, len(result.progress.pending)) == (
        1,
        1,
        12,
    )


# --- the service: a page read in part is kept and resumed (WP-PDI-20d) --------------------


class WholePageFails(PageOcr):
    """Page 2's whole raster times out; each of its sub-tiles reads, one second each."""

    def __init__(self, clock: Any, page_width: int) -> None:  # noqa: ANN401
        super().__init__(clock)
        self.page_width = page_width
        self.sub_tiles: list[tuple[int, int, int, int]] = []

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        width = _pgm_size(image)[0]
        if width == self.page_width:
            self.clock.now += 1.0
            raise OcrFailedError("ocr_timeout")
        if width >= FailingOcr.SUBTILE_WIDTH:
            return super().recognize(image, page=page)
        self.clock.now += 1.0
        self.calls.append((width, _pgm_size(image)[1]))
        self.sub_tiles.append((*_pgm_size(image), len(self.sub_tiles), page or 0))
        return OcrPage(f"SUB {len(self.sub_tiles)}", 90.0)


def test_a_page_read_in_part_is_kept_across_passes_and_settles(passes: Passes) -> None:
    """Each pass reads two sub-tiles of page 2; no sub-tile is read twice; it settles staged."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))
    width = int(WIDTHS[1] * 200 / 72) + 1
    ocr = WholePageFails(passes.clock, width)
    passes.ocr = ocr
    states = []
    saved = resumed = 0
    for _ in range(12):
        counts = passes.run(max_seconds=3.5, checkpoint_pages=25)
        saved += counts["pages_saved_in_part"]
        resumed += counts["pages_resumed_in_part"]
        row = passes.store.rows[key]
        states.append((row["status"], tuple(row["gaps"])))
        if row["status"] == "staged":
            break
        held = passes.store.saved.get(key, {})
        assert any(is_progress(c) for _source, c in held.values())
    assert states[0] == ("partial", ("pages 2: pending",))
    assert states[-1] == ("staged", ())
    assert len(states) >= 3 and saved >= 2 and resumed == saved, (states, saved, resumed)
    assert len(ocr.sub_tiles) >= 4
    # Every sub-tile read exactly once, and all of them are in the page's text.
    sizes = [(w, h, n) for w, h, n, _ in ocr.sub_tiles]
    assert len({n for *_, n in sizes}) == len(sizes)
    row = passes.store.rows[key]
    assert [locator for locator, _text in row["passages"]] == ["page 1", "page 2"]
    text = " ".join(text for _locator, text in row["passages"])
    assert all(f"SUB {n + 1}" in text for n in range(len(sizes)))
    assert key not in passes.store.saved  # the progress row went with the job's checkpoints


def test_a_resumable_documents_ranges_never_count_a_page_read_in_part(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))
    passes.ocr = WholePageFails(passes.clock, int(WIDTHS[1] * 200 / 72) + 1)
    passes.run(max_seconds=3.5, checkpoint_pages=25)
    assert any(is_progress(c) for _source, c in passes.store.saved[key].values())
    (document,) = passes.store.resumable_documents(PRINCIPAL, [], None)
    assert document.ranges == ((1, 1),)


def test_only_checkpoints_holding_ocr_failed_are_read_again(passes: Passes) -> None:
    """A PDF mid-resume keeps its clean range; its legacy `ocr_failed` range is re-read."""
    data = scanned_pdf(WIDTHS[:4])
    key = passes.add("A/scan.pdf", data)
    passes.run(max_seconds=1.5, checkpoint_pages=2)  # pages 1-2 settled, pending 3-4
    source, clean = passes.store.saved[key][1]
    legacy = replace(clean, gaps=("pages 2: ocr_failed",))
    passes.store.saved[key][1] = (source, legacy)
    before = len(passes.ocr.calls)
    counts = passes.run(max_seconds=100.0, checkpoint_pages=2)
    assert counts["checkpoints_legacy_ocr_failed"] == 1
    assert len(passes.ocr.calls) - before == 4  # pages 1-2 again, then 3-4
    assert passes.store.rows[key]["status"] == "staged"
    # A clean range is kept: only pages 3-4 are read in the next case.
    key2 = passes.add("B/scan.pdf", scanned_pdf(WIDTHS[2:6]), tag="v2")
    passes.run(max_seconds=1.5, checkpoint_pages=2)
    before = len(passes.ocr.calls)
    counts = passes.run(max_seconds=100.0, checkpoint_pages=2)
    assert counts["checkpoints_legacy_ocr_failed"] == 0
    assert len(passes.ocr.calls) - before == 2
    assert passes.store.rows[key2]["status"] == "staged"


def test_the_childs_page_progress_crosses_to_the_parent_validated() -> None:
    tile = plan_tiles(1024, 1024, tile_pixels=1_200_000, overlap=0)[0]
    progress = PageProgress(
        page=3,
        read=(((0,), tile, OcrPage("w", 90.0)),),
        pending=(((1,), tile, 1),),
        lost=(),
        reads=1,
    )
    result = ExtractionResult(JobStatus.PARTIAL, "pages_pending", progress=progress)
    allowance = PassAllowance(pages=1, ocr_pages=1)
    payload = _payload(result, progress=progress.to_json())
    assert isolated_module._decode(payload, allowance).progress == progress
    broken = {**progress.to_json(), "page": "3"}
    decoded = isolated_module._decode(_payload(result, progress=broken), allowance)
    assert (decoded.status, decoded.reason) == (JobStatus.DEFERRED, "extractor_error")


def test_a_region_gap_names_only_a_page_that_was_settled(tmp_path: Path) -> None:
    """Both pages lose the region of their dark box; page 2 is past the passage limit.

    Its `ocr_region_failed` would name a page never settled (it is read again
    later): only page 1's is a gap, and page 2 is left for the next window.
    """
    path, scratch = _pdf(tmp_path)
    limits = replace(DEFAULTS, max_passages=1)
    allowance = PassAllowance(pages=10, ocr_pages=10)
    result = pdf_module.extract_pdf(
        path, limits, allowance, DarkOcr(Clock(), UNREADABLE), scratch, None, (1, 2)
    )
    assert (result.done_through, result.gaps) == (1, ("pages 1: ocr_region_failed",))


def test_a_recognition_value_error_is_never_a_render_gap(tmp_path: Path) -> None:
    class Broken(TileOcr):
        def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
            raise ValueError("engine bug")

    path, scratch = _pdf(tmp_path)
    allowance = PassAllowance(pages=10, ocr_pages=10)
    with pytest.raises(ValueError, match="engine bug"):
        pdf_module.extract_pdf(path, DEFAULTS, allowance, Broken(), scratch, None, (1, 2))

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
from typing import Final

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
    PassAllowance,
    Tile,
    checkpoint_profile,
    due,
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
    Passes,
    TileOcr,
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


@dataclass
class MarkerOcr:
    """Reads markers from PGMs; slow or hanging where `BAD` pixels are (module docstring).

    `hang_over`: a region holding a `BAD` pixel hangs when its area is over this
    (pattern a); otherwise it runs at `SLOW_RATE` (pattern b). `whole_file`: the
    code a direct file recognition fails with (`None`: it is refused as unreadable).
    """

    clock: Clock
    hang_over: int | None = None
    whole_file: str = "ocr_timeout"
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
            raise OcrFailedError("ocr_timeout")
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
) -> tuple[raster.RasterText, PageRecovery]:
    tiles = _tiles()
    clock = ocr.clock
    recovery = page_recovery(
        limits,
        len(tiles),
        clock.monotonic,
        deadline=deadline,
        hard_deadline=hard_deadline,
        charge=None if allowance is None else allowance.spend_ocr,
    )
    gate = recognition_gate(deadline, hard_deadline, limits, clock.monotonic)
    scratch = ProtectedScratch(tmp / "s")
    scratch.prepare()
    read = recognize_raster(
        SIDE, SIDE, pixels, tiles, ocr, scratch, gate, recovery=recovery, overlap=OVERLAP
    )
    return read, recovery


# --- split and retry ------------------------------------------------------------------


def test_a_slow_region_is_split_and_every_word_is_read(tmp_path: Path) -> None:
    """A tile that times out whole is read in full as sixteen sub-tiles.

    The fake hangs on a region over 0.6 MP holding the bad pixel, so the planned
    tile times out and its sixteenth (~0.09 MP) reads, each under its own timeout.
    """
    clean, names = _raster()
    pixels, _ = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock())
    ocr_slow = MarkerOcr(Clock(), hang_over=600_000)
    read, recovery = _recover(ocr_slow, tmp_path, pixels)
    whole, _ = _recover(ocr, tmp_path, clean)
    assert sorted(_words(read.page)) == sorted(names) == sorted(_words(whole.page))
    assert len(_words(read.page)) == len(set(_words(read.page)))
    assert read.lost_pixels == 0
    events = dict(read.events)
    assert events["failed_ocr_timeout"] == 1
    assert (events["split"], events["subtile_read"], events["region_recovered"]) == (1, 16, 1)
    assert "region_lost" not in events
    # Planned tiles run at the engine's own timeout; sub-tiles at their own, shorter one.
    assert [timeout for *_, timeout in ocr_slow.calls[:4]] == [None] * 4
    assert {timeout for *_, timeout in ocr_slow.calls[4:]} == {T0 / 3}
    assert recovery.recognitions == 16


def test_a_recovered_tiles_lines_stay_in_its_own_place_in_reading_order(tmp_path: Path) -> None:
    """Each word's line is keyed by the planned tile that owns it, recovered or not."""
    pixels, _ = _raster(bad=(300, 300))
    read, _ = _recover(MarkerOcr(Clock(), hang_over=600_000), tmp_path, pixels)
    tiles = sorted(_tiles(), key=lambda tile: (tile.row, tile.column))
    for word in read.page.words:
        owner = next(n for n, tile in enumerate(tiles) if tile.owns(word.left, word.top))
        assert word.line[0] // 1_000_000 == owner, word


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
    """Pattern a: a hanging region is split twice and no further, then lost alone."""
    monkeypatch.setattr(raster, "MIN_SIDE", 64)
    pixels, names = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=0)
    read, _ = _recover(ocr, tmp_path, pixels)
    events = dict(read.events)
    # 4 planned + 16 at depth 1 + 4 at depth 2; the hanging 2 x 2 child is not split again.
    assert len(ocr.calls) == 4 + 16 + 4
    assert (events["split"], events["lost_depth"], events["region_lost"]) == (2, 1, 1)
    core = 1024 // 4 // 2
    assert read.lost_pixels == core * core
    # Only the marker in the lost 128 x 128 core [256, 384) is missing: (380, 380), w27.
    assert sorted(_words(read.page)) == sorted(set(names) - {"w27"})
    sides = [min(columns, rows) for columns, rows, _ in ocr.calls[4:]]
    assert min(sides) >= 64


def test_no_sub_tile_core_is_cut_below_the_minimum_side(tmp_path: Path) -> None:
    """At the default `MIN_SIDE` (256) a 1024 core splits into 256 cores and stops there."""
    pixels, _ = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=0)
    read, _ = _recover(ocr, tmp_path, pixels)
    events = dict(read.events)
    assert len(ocr.calls) == 4 + 16
    assert (events["split"], events["lost_depth"]) == (1, 1)
    assert read.lost_pixels == 256 * 256


# --- keep what was read -----------------------------------------------------------------


def test_words_outside_a_lost_region_are_kept(tmp_path: Path) -> None:
    """The hanging 256 x 256 core [0, 256) loses its four markers; the other 140 stay."""
    pixels, names = _raster(bad=(100, 100))
    ocr = MarkerOcr(Clock(), hang_over=0)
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


# --- budgets and deadlines --------------------------------------------------------------


def test_the_recovery_budget_bounds_the_page(tmp_path: Path) -> None:
    """Two OCR timeouts at most, and never more than the window leaves after the plan."""
    assert page_recovery(CHILD, 4, Clock().monotonic).budget == 2 * T0
    tight = replace(CHILD, ocr_window_seconds=300)
    assert page_recovery(tight, 4, Clock().monotonic).budget == 300 - 4 * T0
    assert page_recovery(replace(CHILD, ocr_window_seconds=200), 4, Clock().monotonic).budget == 0
    assert page_recovery(DEFAULTS, 4, Clock().monotonic).budget == math.inf
    # Every sub-tile hangs (a bad pixel in each): 20 s each, so six fit 120 s.
    pixels = bytearray(_raster()[0])
    for row in range(4):
        for column in range(4):
            pixels[(100 + row * 256) * SIDE + 100 + column * 256] = BAD
    ocr = MarkerOcr(Clock(), hang_over=0)
    read, recovery = _recover(ocr, tmp_path, bytes(pixels))
    events = dict(read.events)
    assert recovery.recognitions == 6
    assert events["lost_budget"] == 10
    assert ocr.clock.now - recovery.began <= 2 * T0  # type: ignore[operator]


def test_recovery_waits_for_a_later_pass_after_the_pass_deadline(tmp_path: Path) -> None:
    """The last planned tile times out past the pass deadline: no sub-tile starts."""
    pixels, _ = _raster(bad=(1800, 1800))
    clock = Clock()
    ocr = MarkerOcr(clock, hang_over=600_000)
    # Three tiles of ~2.4 s, then the fourth times out at 60 s: 30 s is long past.
    with pytest.raises(PageUnfinishedError):
        _recover(ocr, tmp_path, pixels, deadline=clock.now + 30)
    assert len(ocr.calls) == 4


def _all_tiles_hang() -> bytes:
    pixels = bytearray(_raster()[0])
    for x, y in ((300, 300), (1800, 300), (300, 1800), (1800, 1800)):
        pixels[y * SIDE + x] = BAD
    return bytes(pixels)


def test_recovery_needs_its_whole_budget_inside_the_child(tmp_path: Path) -> None:
    """Planned tiles may start (`ocr_may_start`), but 4 x 60 s + 120 s would overrun the child."""
    clock = Clock()
    ocr = MarkerOcr(clock, hang_over=600_000)
    with pytest.raises(PageUnfinishedError):
        _recover(ocr, tmp_path, _all_tiles_hang(), hard_deadline=clock.now + 181)
    assert len(ocr.calls) == 4
    clock.now = 1000.0
    ocr = MarkerOcr(clock, hang_over=600_000)
    _recover(ocr, tmp_path, _all_tiles_hang(), hard_deadline=clock.now + 418)
    assert len(ocr.calls) > 4


def test_once_begun_recovery_is_not_cut_by_the_pass_deadline(tmp_path: Path) -> None:
    """The page settles: a page cut mid-recovery would be read again for ever."""
    pixels, names = _raster(bad=(300, 300))
    clock = Clock()
    ocr = MarkerOcr(clock, hang_over=600_000)
    # The deadline falls just after the planned tiles, inside the recovery.
    planned = 3 * 1.0961 * 1.0961 * NORMAL_RATE + T0
    read, _ = _recover(ocr, tmp_path, pixels, deadline=clock.now + planned + 1)
    assert clock.now > 1000.0 + planned + 1
    assert sorted(_words(read.page)) == sorted(names)


def test_sub_tiles_are_charged_to_the_allowance_by_area_and_never_wait(tmp_path: Path) -> None:
    pixels, _ = _raster(bad=(300, 300))
    allowance = PassAllowance(pages=0, ocr_pages=10)
    read, recovery = _recover(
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
            raise OcrFailedError("ocr_timeout")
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
    ocr = DarkOcr(clock)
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
    path, clock, scratch = _image(tmp_path, monkeypatch, None)
    allowance = PassAllowance(pages=0, ocr_pages=10)
    # The whole-file recognition runs to the pass deadline: recovery waits.
    first = extract_image(
        path, IMAGE_LIMITS, allowance, DarkOcr(clock), clock.now + 30, scratch, (1, 1)
    )
    assert (first.done_through, first.status, allowance.used_ocr_pages) == (
        0,
        JobStatus.PARTIAL,
        0,
    )
    assert dict(first.ocr_events)["recovery_deferred"] == 1
    later = extract_image(
        path, IMAGE_LIMITS, allowance, DarkOcr(clock), clock.now + 600, scratch, (1, 1)
    )
    assert (later.done_through, later.status) == (1, JobStatus.STAGED)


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
    assert allowance.used_ocr_pages == 0


def test_a_pdf_page_failing_whole_is_recovered_or_settled_with_its_text(passes: Passes) -> None:
    """In process (no timeouts): a page whose raster fails is read in sub-tiles."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))
    width = int(WIDTHS[1] * 200 / 72) + 1
    passes.ocr = FailingOcr({width, width - 1})  # the page, and every sub-tile of it
    counts = passes.run(max_seconds=100.0, checkpoint_pages=25)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["gaps"]) == (
        "partial",
        OCR_REGION_FAILED,
        ["pages 2: ocr_region_failed"],
    )
    assert counts["ocr_failed_ocr_timeout"] >= 1 and counts["ocr_region_lost"] >= 1
    assert counts["ocr_region_lost_pixels"] > 0 and counts["ocr_split"] >= 1


# --- the one re-run of legacy `ocr_failed` partials --------------------------------------


def test_ocr_failed_is_legacy_and_its_successors_are_settled() -> None:
    assert OCR_FAILED in LEGACY_RESUMABLE
    assert due(JobStatus.PARTIAL, None, OCR_FAILED, now=NOW, ocr_available=True)
    for code in (OCR_REGION_FAILED, PAGE_RENDER_FAILED):
        assert code not in LEGACY_RESUMABLE
        assert not due(JobStatus.PARTIAL, None, code, now=NOW, ocr_available=True)
    assert checkpoint_profile(DEFAULTS, "image").startswith("cp4-")
    assert checkpoint_profile(DEFAULTS, "pdf").startswith("cp2-")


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
    passes.ocr = FailingOcr({width, width - 1})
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

    def plan(document: object, index: int, limits: ExtractionLimits) -> object:
        if index == 1:
            raise ValueError("unrenderable")
        return real(document, index, limits)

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
    assert allowance.used_ocr_pages == 0  # the page and its sub-tile's unit, refunded

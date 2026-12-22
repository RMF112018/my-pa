"""WP-PDI-20: resumable page-range extraction and tiled OCR of large rasters.

FAST tier, every document SYNTHETIC and generated here (PDFs with reportlab,
PNG and TIFF bytes by hand). OCR runs through fake engines that record what
they were given (the tile sizes, the page each image is); the passes run the
real `ProjectDocumentExtraction` over the real in-process extractors and an
in-memory store that keeps the store protocol's contract (claims, leases,
checkpoints only while `extracting`). Time is a fake monotonic clock that only
OCR advances, so "a deadline that allows k pages per pass" is exact.
"""

from __future__ import annotations

import hashlib
import io
import math
import struct
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest

from my_pa.application import project_document_extraction as service_module
from my_pa.application.project_document_extraction import (
    ExtractionSettings,
    ProjectDocumentExtraction,
)
from my_pa.domain.project_documents.containers import ITEM_LOCATOR, SPAN_LOCATOR
from my_pa.domain.project_documents.extraction import (
    COVERAGE_COMPLETE,
    LEGACY_RESUMABLE,
    MAX_FAILURES,
    Candidate,
    CheckpointSource,
    ExtractionLimits,
    JobKey,
    JobOutcome,
    JobRow,
    JobStatus,
    NewJob,
    ObservedFile,
    OcrPage,
    OcrWord,
    PageCheckpoint,
    PassAllowance,
    ResumableDocument,
    Tile,
    Unit,
    assemble,
    backoff,
    checkpoint_profile,
    contiguous,
    holds_legacy_ocr_failure,
    is_progress,
    merge_tiles,
    ocr_cost,
    ocr_plan,
    pending_of,
    pending_pages,
    plan_tiles,
    resumable_counts,
    schedule,
    settled_through,
    split_progress,
    unsettled_pages,
)
from my_pa.infrastructure.document_extraction import images as images_module
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction import walk as walk_module
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.image_raster import image_pdf, render_image
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError
from tests.unit.test_project_document_extraction import png

NOW: Final = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
PRINCIPAL: Final = "prn_resumable0001"
PROJECT: Final = "prj_resumable0001"
DEFAULTS: Final = ExtractionLimits()


# --- synthetic documents ------------------------------------------------------------------


def scanned_pdf(
    widths: Sequence[float], height: float = 400.0, *, encrypt: str | None = None
) -> bytes:
    """One page per width, no text layer (a drawn box): every page goes to OCR.

    Each page has its own width, so its rendered raster tells the fake engine
    which page it is. `encrypt`: a (fake) user password (WP-PDI-22).
    """
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    encryption = StandardEncryption(encrypt, canPrint=1) if encrypt else None
    pdf = canvas.Canvas(buffer, invariant=1, encrypt=encryption)
    for width in widths:
        pdf.setPageSize((width, height))
        pdf.rect(10, 10, 20, 20, fill=1)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def _pgm_size(path: Path) -> tuple[int, int]:
    header = path.read_bytes()[:64].split(b"\n")
    columns, rows = header[1].split()
    return int(columns), int(rows)


class PageOcr:
    """Names each page by its raster width; advances the fake clock by one per call."""

    def __init__(self, clock: FakeMonotonic | None = None) -> None:
        self.clock = clock
        self.calls: list[tuple[int, int]] = []

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "page-ocr 1.0"

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
        size = _pgm_size(image)
        self.calls.append(size)
        if self.clock is not None:
            self.clock.now += 1.0
        return OcrPage(f"SYNTHETIC PAGE WIDTH {size[0]}", 90.0)


class TileOcr:
    """Records every tile's size; reports one word in the middle of each tile."""

    def __init__(self) -> None:
        self.sizes: list[tuple[int, int]] = []

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "tile-ocr 1.0"

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
        columns, rows = _pgm_size(image)
        self.sizes.append((columns, rows))
        word = OcrWord(f"T{len(self.sizes)}", columns // 2, rows // 2, 4, 4, (1, 1, 1), 88.0)
        return OcrPage(word.text, 88.0, (word,))


@dataclass
class FakeMonotonic:
    now: float = 1000.0

    def monotonic(self) -> float:
        return self.now


# --- tiles (domain) -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("width", "height", "cap", "overlap"),
    [(7200, 9600, 16_000_000, 128), (5000, 300, 400_000, 64), (999, 1001, 90_000, 20)],
)
def test_tiles_fit_the_cap_and_their_cores_partition_the_page(
    width: int, height: int, cap: int, overlap: int
) -> None:
    tiles = plan_tiles(width, height, tile_pixels=cap, overlap=overlap)
    assert len(tiles) > 1
    assert all(tile.pixels <= cap for tile in tiles)
    assert (
        sum((t.core_right - t.core_left) * (t.core_bottom - t.core_top) for t in tiles)
        == width * height
    )
    # Neighbours overlap by the band, and every tile stays on the page.
    for tile in tiles:
        assert 0 <= tile.left <= tile.core_left < tile.core_right <= tile.right <= width
        assert 0 <= tile.top <= tile.core_top < tile.core_bottom <= tile.bottom <= height
        if tile.core_left > 0:
            assert tile.core_left - tile.left == overlap // 2
    # Reading order: row by row, left to right.
    assert [(t.row, t.column) for t in tiles] == sorted((t.row, t.column) for t in tiles)


def test_an_arch_e_sheet_at_the_defaults_is_tiled_and_a_larger_image_is_a_gap() -> None:
    arch_e = (36 * 200, 48 * 200)
    assert arch_e[0] * arch_e[1] > DEFAULTS.max_ocr_pixels
    tiles = ocr_plan(*arch_e, DEFAULTS)
    assert tiles is not None and len(tiles) > 1
    assert all(tile.pixels <= DEFAULTS.ocr_tile_pixels for tile in tiles)
    assert ocr_plan(2000, 2000, DEFAULTS) == ()
    assert ocr_plan(11_000, 10_000, DEFAULTS) is None
    # Each tile is one unit of the OCR allowance: the true count, whatever the cap.
    assert ocr_cost(tiles, DEFAULTS) == len(tiles)
    assert ocr_cost((), DEFAULTS) == 1
    assert ocr_cost(tiles, replace(DEFAULTS, max_document_ocr_pages=2)) == len(tiles)


def test_tiles_merge_in_reading_order_and_the_overlap_band_is_kept_once() -> None:
    (left, right) = plan_tiles(200, 100, tile_pixels=12_000, overlap=40)
    assert (left.core_right, right.core_left) == (100, 100)

    def word(text: str, x: int, line: int = 1) -> OcrWord:
        return OcrWord(text, x, 10 + line * 20, 10, 10, (1, 1, line), 80.0)

    # "SHARED" sits in the band (page x 100..110): both tiles see it, its centre
    # (105) is in the right tile's core, so only the right tile keeps it.
    left_page = OcrPage("", 80.0, (word("LEFT", 10), word("SHARED", 100)))
    right_page = OcrPage("", 80.0, (word("SHARED", 100 - right.left), word("RIGHT", 60)))
    merged = merge_tiles([(right, right_page), (left, left_page)])
    assert merged.text.split() == ["LEFT", "SHARED", "RIGHT"]
    assert merged.text.count("SHARED") == 1
    assert merged.confidence == 80.0


# --- checkpoints and assembly (domain) -----------------------------------------------------


def _checkpoint(first: int, last: int, total: int = 10, **kw: Any) -> PageCheckpoint:  # noqa: ANN401
    units = tuple(Unit(f"page {n}", f"text {n}", "ocr_tesseract") for n in range(first, last + 1))
    return PageCheckpoint(first, last, total, units, last - first + 1, last - first + 1, **kw)


def test_assembly_is_monotonic_and_lists_the_pending_pages() -> None:
    first = assemble([_checkpoint(1, 3)], total=10, limits=DEFAULTS)
    assert (first.status, first.reason, first.retry) == (JobStatus.PARTIAL, "pages_pending", True)
    assert first.gaps == ("pages 4-10: pending",)
    assert pending_pages(first.gaps) == 7
    more = assemble(
        [_checkpoint(1, 3), _checkpoint(4, 6, gaps=("pages 5: ocr_failed",))],
        total=10,
        limits=DEFAULTS,
    )
    assert (more.inspected_units or 0) > (first.inspected_units or 0)
    assert more.gaps == ("pages 5: ocr_failed", "pages 7-10: pending")
    done = assemble([_checkpoint(1, 5), _checkpoint(6, 10)], total=10, limits=DEFAULTS)
    assert (done.status, done.reason, done.retry, done.gaps) == (JobStatus.STAGED, None, False, ())
    assert [u.locator for u in done.units] == [f"page {n}" for n in range(1, 11)]
    # A range after a hole is not resumed from.
    assert settled_through([_checkpoint(1, 2), _checkpoint(5, 6)]) == 2
    # WP-PDI-20e: a cap paces; the pages past it are pending, never `page_limit`.
    capped = assemble([_checkpoint(1, 4)], total=10, limits=replace(DEFAULTS, max_document_pages=4))
    assert capped.gaps == ("pages 5-10: pending",) and capped.retry


def test_the_checkpoint_profile_changes_with_what_the_units_depend_on() -> None:
    base = checkpoint_profile(DEFAULTS, "pdf")
    assert base == checkpoint_profile(replace(DEFAULTS, max_passages=7), "pdf")
    assert base != checkpoint_profile(replace(DEFAULTS, ocr_dpi=300), "pdf")
    assert base != checkpoint_profile(replace(DEFAULTS, ocr_tile_pixels=8_000_000), "pdf")


# --- large rasters (infrastructure) --------------------------------------------------------


def test_a_page_over_40_megapixels_is_tiled_within_the_cap(tmp_path: Path) -> None:
    """An Arch-E sheet (36 x 48 in, about 69 MP at 200 dpi) at the default limits."""
    path = tmp_path / "sheet.pdf"
    path.write_bytes(scanned_pdf([36 * 72.0], height=48 * 72.0))
    ocr = TileOcr()
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp_path / "s"))
    allowance = PassAllowance(pages=10, ocr_pages=100)
    result = native.extract(path, "pdf", DEFAULTS, allowance, None, (1, 1))
    assert result.status is JobStatus.STAGED and result.done_through == 1
    assert len(ocr.sizes) > 1
    assert all(w * h <= DEFAULTS.ocr_tile_pixels for w, h in ocr.sizes)
    assert sum(w * h for w, h in ocr.sizes) > DEFAULTS.max_ocr_pixels
    # Every tile spent one unit of the pass's OCR allowance.
    assert allowance.used_ocr_pages == len(ocr.sizes)
    assert result.units[0].text.split() == [f"T{n}" for n in range(1, len(ocr.sizes) + 1)]
    # Too little allowance left for the sheet's tiles: stopped, never a gap.
    short = native.extract(path, "pdf", DEFAULTS, PassAllowance(10, 2), None, (1, 1))
    assert (short.done_through, short.gaps, short.units) == (0, (), ())


def gray_png(width: int, height: int, value: int = 255) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes([value]) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


def test_a_large_image_is_tiled_and_one_over_the_page_cap_is_scaled_down(tmp_path: Path) -> None:
    limits = replace(
        DEFAULTS, max_ocr_pixels=100_000, ocr_tile_pixels=60_000, max_page_pixels=400_000
    )
    big = tmp_path / "big.png"
    big.write_bytes(gray_png(600, 500))
    ocr = TileOcr()
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp_path / "s"))
    result = native.extract(big, "image", limits, PassAllowance(10, 100))
    assert result.status is JobStatus.STAGED
    assert len(ocr.sizes) > 1 and all(w * h <= 60_000 for w, h in ocr.sizes)
    huge = tmp_path / "huge.png"
    huge.write_bytes(gray_png(700, 600))
    # Over `max_page_pixels` (WP-PDI-20b): rendered scaled down to the cap, then tiled.
    scaled = native.extract(huge, "image", limits, PassAllowance(10, 100))
    assert (scaled.status, scaled.gaps, scaled.inspected_units) == (JobStatus.STAGED, (), 1)
    # At the default limits: a header over `max_page_pixels` with no image data
    # cannot be rendered; it stays a gap, never guessed.
    claimed = tmp_path / "claimed.png"
    claimed.write_bytes(png(11_000, 10_000)[:33] + b"\x00\x00\x00\x00IEND\xaeB`\x82")
    refused = native.extract(claimed, "image", DEFAULTS, PassAllowance(10, 100))
    assert refused.gaps == ("pages 1: image_undecodable",)


def tiff(
    width: int,
    height: int,
    rows: list[bytes],
    *,
    compression: int = 1,
    photometric: int = 1,
    depth: int = 8,
    rows_per_strip: int = 3,
    predictor: int = 1,
) -> bytes:
    """A little-endian TIFF of the given rows, in strips, uncompressed or compressed."""

    def encode(data: bytes) -> bytes:
        if compression == 8:
            return zlib.compress(data)
        if compression == 32773:  # PackBits: literal runs of at most 128 bytes
            out = bytearray()
            for start in range(0, len(data), 128):
                part = data[start : start + 128]
                out += bytes([len(part) - 1]) + part
            return bytes(out)
        return data

    strips: list[bytes] = []
    for start in range(0, height, rows_per_strip):
        block = rows[start : start + rows_per_strip]
        if predictor == 2:
            block = [
                bytes([row[0]] + [(row[i] - row[i - 1]) & 0xFF for i in range(1, len(row))])
                for row in block
            ]
        strips.append(encode(b"".join(block)))
    data = b"".join(strips)
    offsets, position = [], 8
    for strip in strips:
        offsets.append(position)
        position += len(strip)
    arrays_at = position
    count_at = arrays_at + 4 * len(strips)
    ifd_at = count_at + 4 * len(strips)
    entries = [
        (256, 4, 1, width),
        (257, 4, 1, height),
        (258, 3, 1, depth),
        (259, 3, 1, compression),
        (262, 3, 1, photometric),
        (273, 4, len(strips), arrays_at),
        (277, 3, 1, 1),
        (278, 4, 1, rows_per_strip),
        (279, 4, len(strips), count_at),
        (317, 3, 1, predictor),
    ]
    body = b"II*\x00" + struct.pack("<I", ifd_at) + data
    body += struct.pack(f"<{len(strips)}I", *offsets)
    body += struct.pack(f"<{len(strips)}I", *(len(s) for s in strips))
    body += struct.pack("<H", len(entries))
    for tag, kind, count, value in entries:
        packed = (
            struct.pack("<I", value) if kind == 4 or count > 1 else struct.pack("<HH", value, 0)
        )
        body += struct.pack("<HHI", tag, kind, count) + packed
    return body + struct.pack("<I", 0)


def _pattern(width: int, height: int) -> list[bytes]:
    return [bytes((x * 7 + y * 13) % 256 for x in range(width)) for y in range(height)]


@pytest.mark.parametrize(
    ("compression", "photometric", "predictor"),
    [(1, 1, 1), (1, 0, 1), (8, 1, 2), (32773, 1, 1), (8, 0, 1)],
)
def test_a_tiff_page_is_wrapped_and_rendered_pixel_exact(
    tmp_path: Path, compression: int, photometric: int, predictor: int
) -> None:
    width, height = 23, 10
    rows = _pattern(width, height)
    path = tmp_path / "scan.tif"
    path.write_bytes(
        tiff(
            width,
            height,
            rows,
            compression=compression,
            photometric=photometric,
            predictor=predictor,
        )
    )
    wrapped = image_pdf(path, "tiff", 0)
    assert wrapped is not None
    columns, lines, pixels = render_image(wrapped, width, height)
    assert (columns, lines) == (width, height)
    expected = b"".join(rows)
    if photometric == 0:  # WhiteIsZero
        expected = bytes(255 - value for value in expected)
    differences = [abs(a - b) for a, b in zip(pixels, expected, strict=True)]
    assert max(differences) <= 2


def test_a_png_is_wrapped_and_rendered_pixel_exact(tmp_path: Path) -> None:
    path = tmp_path / "scan.png"
    path.write_bytes(gray_png(31, 17, value=90))
    wrapped = image_pdf(path, "png", 0)
    assert wrapped is not None
    columns, rows, pixels = render_image(wrapped, 31, 17)
    assert (columns, rows) == (31, 17)
    assert max(abs(value - 90) for value in pixels) <= 2


def test_an_encoding_that_cannot_be_wrapped_is_refused(tmp_path: Path) -> None:
    # Group 3 fax, or any layout not listed, is never guessed at: the page stays a gap.
    group3 = tmp_path / "g3.tif"
    group3.write_bytes(tiff(8, 4, _pattern(8, 4), compression=3))
    assert image_pdf(group3, "tiff", 0) is None
    assert image_pdf(tmp_path / "missing.tif", "tiff", 0) is None
    alpha = tmp_path / "alpha.png"
    header = struct.pack(">IIBBBBB", 4, 4, 8, 0, 0, 0, 0)
    with_alpha = struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
    alpha.write_bytes(gray_png(4, 4).replace(header, with_alpha))
    assert image_pdf(alpha, "png", 0) is None


# --- the passes: an in-memory store keeping the protocol's contract ------------------------


class _Reader:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read_range(self, start: int, size: int) -> Iterator[bytes]:
        yield self._data[start : start + size]

    def close(self) -> None:
        pass


class FakeWorkspace:
    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str]] = {}

    def stat(self, path: str) -> Any:  # noqa: ANN401
        return SimpleNamespace(version=self.files[path][1])

    def open_download(self, path: str, *, expected_version: str) -> _Reader:
        data, version = self.files[path]
        assert version == expected_version
        return _Reader(data)


def _version(tag: str) -> str:
    return "fv1_" + hashlib.sha256(tag.encode()).hexdigest()


class CheckViolationError(Exception):
    """The fake store refused a row the table's CHECK refuses."""


def _light(checkpoint: PageCheckpoint) -> PageCheckpoint:
    """No content units; a container's row keeps its state, its first (WP-PDI-25)."""
    state = checkpoint.units[:1]
    kept = state and state[0].locator in (SPAN_LOCATOR, ITEM_LOCATOR)
    return replace(checkpoint, units=state if kept else ())


@dataclass
class MemoryStore:
    """The `ExtractionStore` protocol over dictionaries (one shared state)."""

    observed: list[ObservedFile] = field(default_factory=list)
    rows: dict[JobKey, dict[str, Any]] = field(default_factory=dict)
    saved: dict[JobKey, dict[int, tuple[CheckpointSource, PageCheckpoint]]] = field(
        default_factory=dict
    )
    inspected: dict[JobKey, list[int | None]] = field(default_factory=dict)
    #: Every checkpoint read: `(key, with units, batch limit)` (corrective 1).
    reads: list[tuple[JobKey, bool, int | None]] = field(default_factory=list)
    #: The type of each staging written (a streamed one is consumed once).
    stagings: list[type] = field(default_factory=list)
    #: The checkpoints vanish for the batched reads of a staging (`chain_changed`).
    drop_on_batch: str = ""

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]:
        recovered: Counter[str] = Counter()
        for row in self.rows.values():
            if row["status"] == "extracting" and row["lease_until"] < now:
                # As the SQL store (corrective 2): never counted, never `failed`;
                # backed off by its expiries in a row (corrective 3).
                row.update(status="deferred", reason="lease_expired", lease_until=None)
                row["attempts"] += 1
                row["lease_expiries"] = row.get("lease_expiries", 0) + 1
                row["next_attempt_at"] = backoff(row["lease_expiries"], now)
                recovered["lease_lease_expired"] += 1
        return recovered

    def stable_observations(self, principal_id: str) -> list[ObservedFile]:
        return list(self.observed)

    def jobs(self, principal_id: str, profiles: Sequence[tuple[str, str]]) -> dict[JobKey, JobRow]:
        return {
            key: JobRow(
                key,
                row["size"],
                JobStatus(row["status"]),
                row["reason"],
                row["next_attempt_at"],
                row["attempts"],
                row["failures"],
                # As the SQL store: a held page's placeholder is never a passage.
                passages=sum(
                    1 for loc, text in row["passages"] if text != f"[{loc}: not yet extracted]"
                ),
                staged_attempt=row.get("staged_attempt"),
                inspected_units=row["inspected_units"],
                gaps=tuple(row["gaps"]),
                lease_expiries=row.get("lease_expiries", 0),
                password_set=row.get("password_set"),
            )
            for key, row in self.rows.items()
        }

    def insert_jobs(self, principal_id: str, jobs: Sequence[NewJob], now: datetime) -> int:
        for job in jobs:
            self.rows.setdefault(
                job.key,
                {
                    "size": job.size,
                    "status": job.status.value,
                    "reason": job.reason,
                    "next_attempt_at": None,
                    "attempts": 0,
                    "failures": 0,
                    "passages": [],
                    "inspected_units": None,
                    "gaps": [],
                    "coverage": None,
                    "lease_until": None,
                    "claimed_from": None,
                },
            )
        return len(jobs)

    def claim(
        self, principal_id: str, keys: Sequence[JobKey], *, lease_until: datetime, now: datetime
    ) -> set[JobKey]:
        claimed = set()
        for key in keys:
            row = self.rows[key]
            if row["status"] in ("eligible", "deferred", "partial"):
                row.update(claimed_from=row["status"], status="queued", lease_until=lease_until)
                claimed.add(key)
            elif (row["status"], row["reason"]) == ("failed", "archive_limits_exceeded"):
                # As the SQL store (corrective 1): reopened as `deferred`.
                row.update(claimed_from="deferred", status="queued", lease_until=lease_until)
                claimed.add(key)
            elif (row["status"], row["reason"]) == ("unsupported", "encrypted"):
                # As the SQL store (WP-PDI-22): the legacy reason reopened as `eligible`.
                row.update(claimed_from="eligible", status="queued", lease_until=lease_until)
                claimed.add(key)
        return claimed

    def start(
        self,
        principal_id: str,
        key: JobKey,
        source: Candidate,
        *,
        lease_until: datetime,
        now: datetime,
    ) -> bool:
        row = self.rows[key]
        if row["status"] != "queued":
            return False
        row.update(status="extracting", lease_until=lease_until)
        return True

    def finish(
        self, principal_id: str, key: JobKey, source: Candidate | None, outcome: JobOutcome
    ) -> None:
        row = self.rows[key]
        # Consumed first, as the SQL store's transaction: a staging that raises
        # midway (`chain_changed`) changes nothing.
        staged_passages = (
            None
            if outcome.staged is None
            else [(p.locator, p.text) for p in outcome.staged.passages]
        )
        row.update(
            status=outcome.status.value,
            reason=outcome.reason,
            next_attempt_at=outcome.next_attempt_at,
            lease_until=None,
            claimed_from=None,
            password_set=outcome.password_set,
        )
        row["attempts"] += 1
        row["lease_expiries"] = 0
        row["failures"] += 1 if outcome.failure else 0
        if outcome.failure and row["status"] == "deferred" and row["failures"] >= MAX_FAILURES:
            row.update(status="failed", reason="retries_exhausted", next_attempt_at=None)
        if outcome.staged is not None and outcome.result is not None:
            self.stagings.append(type(outcome.staged))
            row["passages"] = staged_passages
            row["inspected_units"] = outcome.result.inspected_units
            row["gaps"] = list(outcome.staged.gaps)
            row["coverage"] = outcome.staged.coverage
            row["staged_attempt"] = row["attempts"]
        elif outcome.progress and outcome.result is not None:
            # As the SQL store (corrective 2): a deferred restage records how far
            # it read; the staged passages stay.
            row["inspected_units"] = outcome.result.inspected_units
            row["total_units"] = outcome.result.total_units
            row["gaps"] = list(outcome.result.gaps)
        elif outcome.result is not None and not row.get("passages"):
            # As the SQL store: a job with nothing staged shows the attempt's gaps.
            row["gaps"] = list(outcome.result.gaps)
        self.inspected.setdefault(key, []).append(row["inspected_units"])
        if row["status"] in ("failed", "unsupported") and row["reason"] != "retries_exhausted":
            self.saved.pop(key, None)

    def release(self, principal_id: str, keys: Sequence[JobKey], now: datetime) -> int:
        released = 0
        for key in keys:
            row = self.rows[key]
            if row["status"] == "queued":
                row.update(status=row["claimed_from"], claimed_from=None, lease_until=None)
                released += 1
        return released

    def library_counts(
        self,
        principal_id: str,
        profiles: Sequence[tuple[str, str]],
        project_id: str | None,
        *,
        extended: bool = False,
    ) -> list[dict[str, object]]:
        return []

    def checkpoints(
        self,
        principal_id: str,
        key: JobKey,
        *,
        units: bool = True,
        after: int = 0,
        limit: int | None = None,
    ) -> list[tuple[CheckpointSource, PageCheckpoint]]:
        # As the SQL store: `units=False` reads no units; `after`/`limit` batch.
        self.reads.append((key, units, limit))
        if limit is not None and self.drop_on_batch == "drop":
            return []  # dropped meanwhile (a concurrent writer, corrective 2)
        found = [
            self.saved[key][first] for first in sorted(self.saved.get(key, {})) if first > after
        ]
        if limit is not None:
            found = found[:limit]
        if limit is not None and self.drop_on_batch == "replace":
            # Replaced meanwhile by a wider range from the same page (corrective 2).
            found = [
                (source, replace(checkpoint, last_page=checkpoint.last_page + 1))
                for source, checkpoint in found
            ]
        if not units:
            # A progress row keeps its one unit (its regions, corrective 2).
            found = [
                (source, checkpoint if is_progress(checkpoint) else _light(checkpoint))
                for source, checkpoint in found
            ]
        return found

    def save_checkpoint(
        self,
        principal_id: str,
        key: JobKey,
        source: CheckpointSource,
        checkpoint: PageCheckpoint,
        now: datetime,
        *,
        lease_until: datetime,
        progressed: bool = True,
    ) -> bool:
        row = self.rows[key]
        if row["status"] != "extracting" or row["lease_until"] != lease_until:
            return False
        # The table's CHECKs (`a_pdi_extraction_checkpoint_range_is_ordered`,
        # `..._lists_are_lists`), enforced here as the database does (WP-PDI-20e
        # corrective 1): a fake that admits what the table refuses hid a
        # unit window saved with the extractor's own line count as `inspected`.
        span = checkpoint.last_page - checkpoint.first_page + 1
        if not (
            checkpoint.first_page >= 1
            and checkpoint.last_page >= checkpoint.first_page
            and checkpoint.total_pages >= checkpoint.last_page
            and 0 <= checkpoint.inspected <= span
            and 0 <= checkpoint.ocr_pages <= span
            and len(checkpoint.gaps) <= 1000
        ):
            raise CheckViolationError("a_pdi_extraction_checkpoint_range_is_ordered")
        self.saved.setdefault(key, {})[checkpoint.first_page] = (source, checkpoint)
        if progressed:
            # As the SQL store: progress resets counted failures, never the lease
            # expiries (corrective 4: only a finish does).
            row["failures"] = 0
        return True

    def drop_checkpoints(self, principal_id: str, key: JobKey) -> int:
        return len(self.saved.pop(key, {}))

    def prune_checkpoints(self, principal_id: str, live: Iterable[JobKey]) -> int:
        current = set(live)
        return sum(
            self.drop_checkpoints(principal_id, key)
            for key in list(self.saved)
            if key not in current
        )

    def resumable_documents(
        self,
        principal_id: str,
        profiles: Sequence[tuple[str, str]],
        project_id: str | None,
        checkpoint_profiles: Mapping[str, str] | None = None,
    ) -> list[ResumableDocument]:
        found: list[ResumableDocument] = []
        for key, row in self.rows.items():
            held = [
                checkpoint
                for source, checkpoint in self.saved.get(key, {}).values()
                if row["status"] not in ("failed", "unsupported")
                and (not checkpoint_profiles or source.profile == checkpoint_profiles.get(key[2]))
            ]
            resumable = row["status"] == "partial" and row["reason"] in {
                "pages_pending",
                *LEGACY_RESUMABLE,
            }
            if held or resumable:
                found.append(
                    ResumableDocument(
                        gaps=tuple(row["gaps"]),
                        ranges=tuple(
                            (c.first_page, c.last_page)
                            for c in held
                            if not is_progress(c) and not holds_legacy_ocr_failure(c)
                        ),
                        held=tuple(
                            page
                            for page, progress in split_progress(held)[1].items()
                            if progress.held is not None
                        ),
                        held_memory=tuple(
                            page
                            for page, progress in split_progress(held)[1].items()
                            if progress.held == "held_memory"
                        ),
                        total_pages=held[0].total_pages if held else None,
                    )
                )
        return found


@dataclass
class Passes:
    """One synthetic library, the in-memory store and a service per pass."""

    tmp: Path
    monkeypatch: pytest.MonkeyPatch
    clock: FakeMonotonic = field(default_factory=FakeMonotonic)
    store: MemoryStore = field(default_factory=MemoryStore)
    workspace: FakeWorkspace = field(default_factory=FakeWorkspace)
    now: datetime = NOW
    wrap: Any = None

    def __post_init__(self) -> None:
        fake = SimpleNamespace(monotonic=self.clock.monotonic)
        self.monkeypatch.setattr(service_module, "time", fake)
        self.monkeypatch.setattr(pdf_module, "time", fake)
        self.monkeypatch.setattr(walk_module, "time", fake)
        self.ocr = PageOcr(self.clock)

    def add(self, path: str, data: bytes, *, verified: bool = True, tag: str = "v1") -> JobKey:
        version = _version(path + tag)
        self.workspace.files[path] = (data, version)
        sha = hashlib.sha256(data).hexdigest()
        self.store.observed = [o for o in self.store.observed if o.path != path]
        self.store.observed.append(
            ObservedFile(
                PROJECT, "drv_synthetic", "work", path, version, len(data), sha, NOW, verified, True
            )
        )
        return (PROJECT, sha, "pdf", "pdi-pdf-v1")

    def service(self, **overrides: Any) -> ProjectDocumentExtraction:  # noqa: ANN401
        @contextmanager
        def session() -> Iterator[MemoryStore]:
            yield self.store

        # One scratch, as composed in production: the capture outlives every window.
        scratch = ProtectedScratch(self.tmp / "s")
        native = NativeExtractors(ocr=self.ocr, scratch=scratch)
        return ProjectDocumentExtraction(
            stores=lambda _workspace: self.workspace,  # type: ignore[arg-type,return-value]
            sessions=session,
            extractors=native if self.wrap is None else self.wrap(native),
            scratch=scratch,
            settings=ExtractionSettings(**overrides),
            clock=lambda: self.now,
        )

    def run(self, **overrides: Any) -> Counter[str]:  # noqa: ANN401
        return self.service(**overrides).run(PRINCIPAL).counts


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


WIDTHS: Final = [300.0 + 10 * n for n in range(7)]
#: Three OCR pages per pass: the fake clock moves one second per page.
THREE_PAGES: Final = {"max_seconds": 2.5, "checkpoint_pages": 2}


def _unbounded(tmp: Path, data: bytes) -> list[tuple[str, str]]:
    """The same document in one unbounded call: what the passes must end with."""
    path = tmp / "whole.pdf"
    path.write_bytes(data)
    native = NativeExtractors(ocr=PageOcr(), scratch=ProtectedScratch(tmp / "w"))
    result = native.extract(path, "pdf", DEFAULTS, PassAllowance(10_000, 10_000))
    assert result.status is JobStatus.STAGED
    return [(unit.locator, unit.text) for unit in result.units]


def test_successive_passes_resume_and_complete_without_ocr_twice(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    states = []
    for _ in range(6):
        counts = passes.run(**THREE_PAGES)
        row = passes.store.rows[key]
        states.append((row["status"], row["reason"], tuple(row["gaps"])))
        if row["status"] == "staged":
            break
    assert states == [
        ("partial", "pages_pending", ("pages 4-7: pending",)),
        ("partial", "pages_pending", ("pages 7: pending",)),
        ("staged", None, ()),
    ]
    assert counts["checkpoints_saved"] == 1
    # Every page OCR'd exactly once over the three passes.
    widths = sorted(size[0] for size in passes.ocr.calls)
    assert len(widths) == len(WIDTHS) == len(set(widths))
    row = passes.store.rows[key]
    assert row["passages"] == _unbounded(passes.tmp, data)
    assert row["coverage"] == COVERAGE_COMPLETE
    # Monotonic, and the checkpoints are gone once the job is complete.
    assert passes.store.inspected[key] == [3, 6, 7]
    assert key not in passes.store.saved


def test_status_counts_the_resumable_documents_and_their_pending_pages(passes: Passes) -> None:
    passes.add("A/scan.pdf", scanned_pdf(WIDTHS))
    passes.run(**THREE_PAGES)
    status = passes.service(**THREE_PAGES).status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 4)


class _CrashError(BaseException):
    """The worker process dies (not an `Exception`: nothing records an outcome)."""


def test_a_crash_between_batches_resumes_after_the_last_checkpoint(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)

    class Crashing:
        def __init__(self, native: NativeExtractors) -> None:
            self.native, self.calls = native, 0

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.native, name)

        def extract(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            self.calls += 1
            if self.calls == 2:
                raise _CrashError
            return self.native.extract(*args, **kwargs)

    passes.wrap = Crashing
    with pytest.raises(_CrashError):
        passes.run(max_seconds=100.0, checkpoint_pages=2)
    assert passes.store.rows[key]["status"] == "extracting"
    assert sorted(passes.store.saved[key]) == [1]
    passes.wrap = None
    # The lease runs out; the next passes recover it and resume at page 3.
    passes.now = NOW + timedelta(days=1)
    passes.run(max_seconds=100.0, checkpoint_pages=2)
    assert passes.store.rows[key]["reason"] == "lease_expired"
    passes.now = NOW + timedelta(days=2)
    passes.run(max_seconds=100.0, checkpoint_pages=2)
    row = passes.store.rows[key]
    assert row["status"] == "staged"
    widths = [size[0] for size in passes.ocr.calls]
    assert len(widths) == len(WIDTHS) == len(set(widths))
    assert row["passages"] == _unbounded(passes.tmp, data)


def test_a_new_version_invalidates_and_new_bytes_prune_the_checkpoints(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    passes.run(**THREE_PAGES)
    assert passes.store.inspected[key] == [3]
    # The same bytes under a new local version (a new source eTag): never resumed from.
    passes.add("A/scan.pdf", data, tag="v2")
    counts = passes.run(**THREE_PAGES)
    assert counts["checkpoints_invalidated"] == 1
    first_page = passes.ocr.calls[0][0]
    assert [size[0] for size in passes.ocr.calls].count(first_page) == 2
    # Re-extracted from page 1 and caught up, so the staged passages never shrank.
    assert passes.store.inspected[key] == [3, 3]
    assert {source.version for source, _ in passes.store.checkpoints(PRINCIPAL, key)} == {
        _version("A/scan.pdfv2")
    }
    # New bytes at the path: another job; the old one's checkpoints are pruned.
    passes.add("A/scan.pdf", scanned_pdf([*WIDTHS, 500.0]), tag="v3")
    counts = passes.run(**THREE_PAGES)
    assert counts["checkpoints_pruned"] >= 1
    assert key not in passes.store.saved


def test_a_resumed_extraction_never_shrinks_the_staged_passages(passes: Passes) -> None:
    """A partial staged before WP-PDI-20 (deadline gap) that inspected more pages."""
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    legacy = [(f"page {n}", "LEGACY") for n in range(1, 6)]
    passes.store.rows[key].update(
        status="partial",
        reason="pass_deadline",
        passages=legacy,
        inspected_units=5,
        gaps=["pages 6-7: pass_deadline"],
    )
    counts = passes.run(**THREE_PAGES)
    row = passes.store.rows[key]
    assert counts["kept_more_complete_passages"] == 1
    assert (row["status"], row["reason"], row["passages"]) == ("partial", "pages_pending", legacy)
    counts = passes.run(**THREE_PAGES)
    # WP-PDI-20e corrective 2: a restage between cadence points is deferred, but
    # how far the attempt read is recorded on the job.
    assert counts["paged_restage_deferred"] == 1
    assert passes.store.rows[key]["inspected_units"] == 6
    assert passes.store.rows[key]["gaps"] == ["pages 7: pending"]
    assert passes.store.rows[key]["passages"] == legacy
    passes.run(**THREE_PAGES)
    assert passes.store.rows[key]["inspected_units"] == 7
    assert passes.store.rows[key]["passages"] != legacy


def test_a_huge_resumable_document_does_not_starve_the_small_ones(passes: Passes) -> None:
    data = scanned_pdf([300.0 + n for n in range(40)])
    huge = passes.add("A/huge.pdf", data, verified=True)
    passes.store.insert_jobs(PRINCIPAL, [NewJob(huge, len(data), JobStatus.ELIGIBLE, None)], NOW)
    passes.store.rows[huge].update(
        status="partial",
        reason="pages_pending",
        next_attempt_at=NOW,
        passages=[("page 1", "EARLIER")],
        inspected_units=1,
    )
    small = [
        passes.add(f"B/small-{n}.pdf", scanned_pdf([200.0 + n]), verified=False) for n in range(6)
    ]
    counts = passes.run(max_ocr_pages=8, max_seconds=1000.0)
    assert [passes.store.rows[key]["status"] for key in small] == ["staged"] * 6
    # The resumable document had at most its share of what was left (ceil(0.5 * 2)).
    assert counts["ocr_pages"] == 7


def test_documents_with_no_content_are_scheduled_first() -> None:
    def candidate(path: str, *, content: bool, verified: bool) -> Candidate:
        return Candidate(
            PROJECT, path.ljust(64, "0")[:64], "pdf", "pdi-pdf-v1", 1, JobStatus.ELIGIBLE,
            None, "drv", path, _version(path), "work", verified, True, NOW,
            has_content=content,
        )  # fmt: skip

    ordered = schedule(
        [
            candidate("a", content=True, verified=True),
            candidate("b", content=False, verified=False),
            candidate("c", content=False, verified=True),
        ]
    )
    assert [c.path for c in ordered] == ["c", "b", "a"]


def test_a_tile_costs_the_pass_one_unit_each_and_a_share_is_bounded() -> None:
    allowance = PassAllowance(pages=10, ocr_pages=10)
    assert allowance.take_ocr(6) and not allowance.take_ocr(5) and allowance.take_ocr(4)
    assert allowance.grant_pages_upto(25) == 10 and allowance.grant_pages_upto(1) == 0
    settings = ExtractionSettings(max_ocr_pages=100)
    service = ProjectDocumentExtraction(
        stores=lambda _w: None,  # type: ignore[arg-type,return-value]
        sessions=None,  # type: ignore[arg-type]
        extractors=None,  # type: ignore[arg-type]
        scratch=None,  # type: ignore[arg-type]
        settings=settings,
    )
    left = PassAllowance(pages=10, ocr_pages=100)
    left.used_ocr_pages = 60
    base = Candidate(
        PROJECT, "0" * 64, "pdf", "pdi-pdf-v1", 1, JobStatus.PARTIAL, "pages_pending", "drv",
        "a", _version("a"), "work", True, False, NOW,
    )  # fmt: skip
    assert service._ocr_share(base, left) == 40
    assert service._ocr_share(replace(base, has_content=True), left) == math.ceil(0.5 * 40)


def test_tiles_are_named_by_their_place() -> None:
    tile = Tile(0, 1, 90, 0, 200, 100, 100, 0, 200, 100)
    assert (tile.width, tile.height, tile.pixels) == (110, 100, 11_000)
    assert tile.owns(100, 0) and not tile.owns(99, 0)


# --- review fixes: settled counts, tile timing, kept legacy coverage, contiguity ----------


def test_a_window_paced_by_the_document_limits_stops_before_its_next_page(
    tmp_path: Path,
) -> None:
    """Two passages a pass (WP-PDI-20e): page 3 is not read, never refused or cut."""
    path = tmp_path / "scan.pdf"
    path.write_bytes(scanned_pdf(WIDTHS))
    native = NativeExtractors(ocr=PageOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    limits = replace(DEFAULTS, max_passages=2)
    result = native.extract(path, "pdf", limits, PassAllowance(100, 100), None, (1, 4))
    assert (result.done_through, result.inspected_units, result.ocr_pages) == (2, 2, 2)
    assert (result.status, result.reason, result.gaps) == (JobStatus.PARTIAL, None, ())
    checkpoint = checkpoint_of_window(result, 1)
    assert checkpoint.ocr_pages <= checkpoint.last_page - checkpoint.first_page + 1


def checkpoint_of_window(result: Any, first: int) -> PageCheckpoint:  # noqa: ANN401
    from my_pa.domain.project_documents.extraction import checkpoint_of

    checkpoint = checkpoint_of(result, first)
    assert checkpoint is not None
    return checkpoint


class SlowOcr:
    """Each recognition takes `seconds` on the fake clock (or the next of `durations`)."""

    def __init__(
        self, clock: FakeMonotonic, seconds: float, durations: Sequence[float] = ()
    ) -> None:
        self.clock, self.seconds, self.durations = clock, seconds, list(durations)
        self.calls = 0

    @property
    def available(self) -> bool:
        return True

    @property
    def version(self) -> str | None:
        return "slow-ocr 1.0"

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
        self.calls += 1
        self.clock.now += self.durations.pop(0) if self.durations else self.seconds
        return OcrPage(f"SLOW {_pgm_size(image)[0]}", 80.0)


#: Pages of `WIDTHS` at 200 dpi are about 0.9 MP: four tiles each at these limits.
TILED: Final = replace(
    DEFAULTS,
    max_ocr_pixels=400_000,
    ocr_tile_pixels=400_000,
    max_page_pixels=2_000_000,
    ocr_seconds=10,
    ocr_window_seconds=100,
)


def _tiled_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ocr_factory: Any,  # noqa: ANN401
    limits: ExtractionLimits,
    hard_after: float | None,
    pass_after: float | None = None,
) -> tuple[Any, Any, PassAllowance]:
    clock = FakeMonotonic()
    monkeypatch.setattr(pdf_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    path = tmp_path / "scan.pdf"
    path.write_bytes(scanned_pdf(WIDTHS[:3]))
    ocr = ocr_factory(clock)
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp_path / "s"))
    allowance = PassAllowance(100, 100)
    hard = None if hard_after is None else clock.now + hard_after
    deadline = None if pass_after is None else clock.now + pass_after
    result = native.extract(path, "pdf", limits, allowance, deadline, (1, 3), hard)
    return result, ocr, allowance


def test_a_slow_tile_stops_the_window_before_the_child_clock_and_keeps_settled_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Page 2's first tile takes 45 s: its fourth could not start in time, so it stops.

    Since WP-PDI-20d the three tiles read are kept (`progress`), never thrown away.
    """
    result, ocr, allowance = _tiled_window(
        tmp_path,
        monkeypatch,
        lambda clock: SlowOcr(clock, 10, durations=[10, 10, 10, 10, 45]),
        TILED,
        hard_after=100,
    )
    assert ocr.calls == 7  # page 1's four tiles, then page 2's first three (85 s, 95 s)
    assert (result.done_through, result.gaps, result.ocr_pages) == (1, (), 1)
    assert [unit.locator for unit in result.units] == ["page 1"]
    assert result.progress is not None
    assert (result.progress.page, result.progress.reads) == (2, 3)
    assert len(result.progress.read) == 3 and len(result.progress.pending) == 1
    assert allowance.used_ocr_pages == 8  # page 2 read in part: its units are spent


def test_a_page_starts_while_one_recognition_fits_and_keeps_what_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """45 s of start window: page 1 runs; page 2 reads one tile (at 40 s) and is kept.

    Before WP-PDI-20d page 2 started only with time for all four tiles; it now
    resumes where it stopped, so one recognition that fits is never wasted.
    """
    result, ocr, _allowance = _tiled_window(
        tmp_path, monkeypatch, lambda clock: SlowOcr(clock, 10), TILED, hard_after=45
    )
    assert ocr.calls == 5
    assert (result.done_through, result.gaps) == (1, ())
    assert result.progress is not None and result.progress.reads == 1


def test_a_page_longer_than_a_child_is_read_across_children_never_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP-PDI-20d corrective: no `ocr_time_limit` gap; the page goes on in the next child."""
    limits = replace(TILED, ocr_window_seconds=30)  # four 10 s tiles do not fit one child
    result, ocr, _allowance = _tiled_window(
        tmp_path, monkeypatch, lambda clock: SlowOcr(clock, 10), limits, hard_after=30
    )
    assert (result.status, result.gaps, result.done_through) == (JobStatus.PARTIAL, (), 0)
    # Three tiles start in this child; the fourth waits for the next.
    assert result.progress is not None
    assert (ocr.calls, result.progress.reads, len(result.progress.pending)) == (3, 3, 1)


def test_a_page_costing_more_than_a_document_may_spend_is_read_and_charged_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP-PDI-20d corrective: never an `ocr_tile_limit` gap; charged the cap (3 of 4)."""
    limits = replace(TILED, max_document_ocr_pages=3)  # four tiles a page
    result, ocr, allowance = _tiled_window(
        tmp_path, monkeypatch, lambda clock: SlowOcr(clock, 10), limits, hard_after=None
    )
    assert ocr.calls == 12
    assert (result.done_through, result.gaps, result.status) == (3, (), JobStatus.STAGED)
    assert allowance.used_ocr_pages == 9


def test_contiguity_is_one_definition_for_resume_and_assembly() -> None:
    """A stale writer's overlapping range never makes the job look further than it is."""
    stale = [_checkpoint(1, 10, 50), _checkpoint(11, 35, 50), _checkpoint(26, 50, 50)]
    assert [c.first_page for c in contiguous(stale)] == [1, 11]
    assert settled_through(stale) == 35
    assembled = assemble(stale, total=50, limits=DEFAULTS)
    assert assembled.gaps == ("pages 36-50: pending",)
    assert assembled.done_through == settled_through(stale)
    done = assemble([*stale, _checkpoint(36, 50, 50)], total=50, limits=DEFAULTS)
    assert (done.status, done.gaps) == (JobStatus.STAGED, ())
    assert [unit.locator for unit in done.units] == [f"page {n}" for n in range(1, 51)]


def test_a_stale_writer_cannot_add_a_checkpoint(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS))
    passes.run(**THREE_PAGES)
    row = passes.store.rows[key]
    row.update(status="extracting", lease_until=NOW + timedelta(hours=2))
    source, checkpoint = passes.store.checkpoints(PRINCIPAL, key)[0]
    # A one-page range the table admits (`inspected`, `ocr_pages` within it).
    late = replace(checkpoint, first_page=4, last_page=4, inspected=1, ocr_pages=1)
    assert not passes.store.save_checkpoint(
        PRINCIPAL, key, source, late, NOW, lease_until=NOW + timedelta(hours=1)
    )
    assert passes.store.save_checkpoint(
        PRINCIPAL, key, source, late, NOW, lease_until=NOW + timedelta(hours=2)
    )


class FailingOcr(PageOcr):
    """Fails the pages whose raster width is listed, and every sub-tile of them.

    Since WP-PDI-20d a failed page is re-read in sub-tiles (`raster`); those are
    narrower than any page here (under `SUBTILE_WIDTH`), so they fail too. With
    `code` a timeout (the default) the deepest regions are held and the page
    deferred; with `ocr_output_too_large` (unreadable content) it is a settled
    `ocr_region_failed` gap.
    """

    SUBTILE_WIDTH: Final = 700

    def __init__(self, failing: set[int], code: str = "ocr_timeout") -> None:
        super().__init__()
        self.failing = failing
        self.code = code

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
        width = _pgm_size(image)[0]
        if width in self.failing or width < self.SUBTILE_WIDTH:
            raise OcrFailedError(self.code)
        return super().recognize(image, page=page)


def _legacy(passes: Passes, inspected: int, gaps: list[str]) -> tuple[JobKey, list[Any]]:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    legacy = [(f"page {n}", "LEGACY") for n in range(1, inspected + 1)]
    passes.store.rows[key].update(
        status="partial",
        reason="pass_deadline",
        passages=legacy,
        inspected_units=inspected,
        gaps=gaps,
    )
    return key, legacy


def test_a_kept_result_with_pages_unsettled_keeps_its_checkpoints_and_stays_due(
    passes: Passes,
) -> None:
    """Three pages a pass, fewer than the legacy five: kept, checkpoints kept, due again."""
    key, legacy = _legacy(passes, 5, ["pages 6-7: pass_deadline"])
    counts = passes.run(**THREE_PAGES)
    row = passes.store.rows[key]
    assert counts["kept_more_complete_passages"] == 1
    assert (row["status"], row["reason"], row["passages"]) == ("partial", "pages_pending", legacy)
    assert row["next_attempt_at"] is not None
    assert sorted(passes.store.saved[key]) == [1, 3]


def test_a_kept_result_with_every_page_settled_is_parked(passes: Passes) -> None:
    """Fewer pages inspected than the legacy partial, none left to extract: parked for good.

    Never due again for these bytes and this profile (re-reading the file could
    extract nothing more), and its checkpoints are dropped.
    """
    key, legacy = _legacy(passes, 5, ["pages 6-7: pass_deadline"])
    widths = [int(width * 200 / 72) + 1 for width in WIDTHS[1:5]]
    passes.ocr = FailingOcr({*widths, *(w - 1 for w in widths)}, "ocr_output_too_large")
    counts = passes.run(max_seconds=100.0, checkpoint_pages=25)
    row = passes.store.rows[key]
    assert (counts["kept_more_complete_passages"], counts["kept_settled_parked"]) == (1, 1)
    assert (row["status"], row["passages"], row["next_attempt_at"]) == ("partial", legacy, None)
    assert key not in passes.store.saved
    passes.now = NOW + timedelta(days=30)
    counts = passes.run(max_seconds=100.0, checkpoint_pages=25)
    assert counts["due"] == 0


def test_status_counts_the_pages_a_kept_legacy_partial_still_extracts(passes: Passes) -> None:
    """Before it resumes, the legacy gap's pages; once it holds checkpoints, the pages after them.

    WP-PDI-20b: `pending_pages` is the work a later pass still does. A kept job
    resumes after its checkpoints (pages 1-3), so pages 4-7 are still extracted
    even though the staged legacy passages lack only 6-7.
    """
    key, _legacy_passages = _legacy(passes, 5, ["pages 6-7: pass_deadline"])
    status = passes.service(**THREE_PAGES).status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 2)
    passes.run(**THREE_PAGES)
    assert passes.store.rows[key]["reason"] == "pages_pending"
    assert sorted(passes.store.saved[key]) == [1, 3]
    status = passes.service(**THREE_PAGES).status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 4)
    assert unsettled_pages(["pages 6-7: pass_deadline", "pages 9: pending"]) == 3


def test_a_pass_reads_at_least_one_page_whatever_its_share(tmp_path: Path) -> None:
    """WP-PDI-20e: a share of nothing still reads one page, so every pass makes way."""
    path = tmp_path / "scan.png"
    path.write_bytes(gray_png(40, 30))
    ocr = SlowOcr(FakeMonotonic(), 1)
    ocr.recognize = lambda image, *, page=None: OcrPage("SYNTHETIC IMAGE", 90.0)  # type: ignore[method-assign]
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp_path / "s"))
    limits = replace(DEFAULTS, max_document_chars=0)
    result = native.extract(path, "image", limits, PassAllowance(10, 10), None, (1, 1))
    assert (result.done_through, result.inspected_units, result.ocr_pages) == (1, 1, 1)
    assert result.status is JobStatus.STAGED


def test_the_child_is_told_its_ocr_time_bounds(tmp_path: Path) -> None:
    """The isolation adapter puts one recognition's bound and the start window in the limits."""
    import json

    from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors
    from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr

    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    isolated = IsolatedExtractors(
        ocr=TesseractOcr("definitely-not-a-real-ocr-binary", timeout_seconds=60.0),
        tesseract="definitely-not-a-real-ocr-binary",
        ocr_timeout_seconds=60.0,
        scratch=scratch,
        child=ChildLimits(seconds=480.0),
    )
    sent: list[dict[str, Any]] = []

    def spawn(request: bytes) -> str:
        sent.append(json.loads(request))
        return "extraction_timeout"

    isolated._spawn = spawn  # type: ignore[method-assign]
    path = tmp_path / "scan.pdf"
    path.write_bytes(scanned_pdf(WIDTHS[:1]))
    isolated.extract(path, "pdf", DEFAULTS, PassAllowance(10, 10), None, (1, 1))
    (request,) = sent
    assert (request["limits"]["ocr_seconds"], request["limits"]["ocr_window_seconds"]) == (60, 418)
    # Its deadlines are measured from just before the parent started it (and its kill timer).
    assert isinstance(request["spawned_at"], float)


def test_no_tile_starts_after_the_pass_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass ends 15 s in: page 1's third tile would start after it, so the page stops.

    The child's own clock (1000 s) would allow all four; the pass overruns its
    deadline by less than one recognition (10 s), and the page is given back.
    """
    started: list[float] = []

    def factory(clock: FakeMonotonic) -> SlowOcr:
        started.append(clock.now)
        return SlowOcr(clock, 10)

    result, ocr, allowance = _tiled_window(
        tmp_path, monkeypatch, factory, TILED, hard_after=1000, pass_after=15
    )
    assert ocr.calls == 2
    assert ocr.clock.now - (started[0] + 15) <= TILED.ocr_seconds
    assert (result.done_through, result.gaps, result.units) == (0, (), ())
    # The two tiles read are kept for the next pass, and their units are spent.
    assert result.progress is not None and result.progress.reads == 2
    assert allowance.used_ocr_pages == 4


def test_the_child_measures_its_deadlines_from_the_parents_spawn() -> None:
    from my_pa.infrastructure.document_extraction.child import deadlines

    request: dict[str, object] = {"seconds_left": 30, "spawned_at": 100.0}
    # Started 1.5 s after the parent's kill timer: both deadlines from the spawn.
    assert deadlines(request, 50, 101.5) == (130.0, 150.0)
    # Not a plausible reading of the same clock: measured from the child's own start.
    for spawned in (105.0, -5000.0):
        assert deadlines({**request, "spawned_at": spawned}, 50, 101.5) == (131.5, 151.5)
    assert deadlines({"seconds_left": None}, 0, 7.0) == (None, None)


def test_a_page_no_pass_share_could_afford_is_read_at_the_cap_over_passes(
    passes: Passes,
) -> None:
    """Five OCR units a pass: a resumable document's share is at most 3, a page costs 4.

    WP-PDI-20d corrective: never an `ocr_tile_limit` gap. Each page is charged
    the most a document may spend (3) and every page is read, a page a pass.
    """
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS))
    limits = replace(TILED, ocr_seconds=0, ocr_window_seconds=0)
    for _ in range(12):
        passes.run(max_ocr_pages=5, max_seconds=100.0, limits=limits)
        if passes.store.rows[key]["status"] == "staged":
            break
        passes.now += timedelta(hours=1)
    row = passes.store.rows[key]
    assert (row["status"], row["gaps"]) == ("staged", [])
    assert len(passes.ocr.calls) == 4 * len(WIDTHS)


# --- WP-PDI-20b: legacy page_too_large images and the status counts ----------------------


def test_a_legacy_page_too_large_image_is_due_again_and_ocred_scaled_down(
    passes: Passes,
) -> None:
    """A job left `partial` / `page_too_large` by WP-PDI-20 is re-extracted, not parked."""
    data = gray_png(900, 700)
    _pdf_key = passes.add("A/sheet.png", data)
    key: JobKey = (PROJECT, hashlib.sha256(data).hexdigest(), "image", "pdi-image-v1")
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    passes.store.rows[key].update(
        status="partial", reason="page_too_large", gaps=["pages 1: page_too_large"]
    )
    status = passes.service().status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 1)
    passes.ocr = TileOcr()  # type: ignore[assignment]
    limits = replace(
        DEFAULTS, max_ocr_pixels=100_000, ocr_tile_pixels=60_000, max_page_pixels=400_000
    )
    # The image extractor reads the same (fake) clock as the pass.
    passes.monkeypatch.setattr(
        images_module, "time", SimpleNamespace(monotonic=passes.clock.monotonic)
    )
    passes.run(limits=limits)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["gaps"]) == ("staged", None, [])
    assert row["inspected_units"] == 1
    status = passes.service().status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (0, 0)


# --- WP-PDI-20c: legacy image_unrenderable images are retried once ----------------------


def _rgba_tiff_bytes(tmp: Path, size: tuple[int, int]) -> bytes:
    """RGB plus alpha, LZW, 14-row strips: the layout the PDF wrapper refused."""
    from PIL import Image

    path = tmp / "rgba.tif"
    Image.new("RGBA", size, (0, 0, 0, 255)).save(path, compression="tiff_lzw", tiffinfo={278: 14})
    return path.read_bytes()


def _legacy_unrenderable(passes: Passes, name: str, data: bytes) -> JobKey:
    passes.add(name, data)
    key: JobKey = (PROJECT, hashlib.sha256(data).hexdigest(), "image", "pdi-image-v1")
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    passes.store.rows[key].update(
        status="partial", reason="image_unrenderable", gaps=["pages 1: image_unrenderable"]
    )
    return key


def _image_pass(passes: Passes) -> None:
    passes.ocr = TileOcr()  # type: ignore[assignment]
    passes.monkeypatch.setattr(
        images_module, "time", SimpleNamespace(monotonic=passes.clock.monotonic)
    )
    passes.run(
        limits=replace(
            DEFAULTS, max_ocr_pixels=100_000, ocr_tile_pixels=60_000, max_page_pixels=400_000
        )
    )


def test_a_legacy_unrenderable_image_is_due_again_once_and_decoded_by_pillow(
    passes: Passes,
) -> None:
    """A job WP-PDI-20b settled as `image_unrenderable` (alpha) is re-extracted, then done."""
    key = _legacy_unrenderable(passes, "A/scan.tif", _rgba_tiff_bytes(passes.tmp, (700, 400)))
    status = passes.service().status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 1)
    _image_pass(passes)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["gaps"], row["attempts"]) == ("staged", None, [], 1)
    _image_pass(passes)
    assert passes.store.rows[key]["attempts"] == 1
    status = passes.service().status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (0, 0)


def test_a_legacy_unrenderable_image_still_undecodable_is_settled_after_one_retry(
    passes: Passes,
) -> None:
    """No loop: the retry writes `image_undecodable`, which is never due again."""
    # JPEG 2000 strips (compression 34712): neither the wrapper nor Pillow decodes them.
    broken = tiff(700, 400, [bytes(700)] * 400, compression=34712, rows_per_strip=64)
    key = _legacy_unrenderable(passes, "A/broken.tif", broken)
    for _ in range(3):
        _image_pass(passes)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["gaps"]) == (
        "partial",
        "image_undecodable",
        ["pages 1: image_undecodable"],
    )
    assert row["attempts"] == 1
    status = passes.service().status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (0, 0)


def test_status_counts_documents_mid_resume_and_legacy_partials(passes: Passes) -> None:
    """Checkpoints count whatever the job's status; so do legacy-resumable partials."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS))
    passes.run(**THREE_PAGES)
    assert sorted(passes.store.saved[key]) == [1, 3]
    # Another pass has claimed it and is extracting: no pending gap recorded yet.
    passes.store.rows[key].update(status="extracting", reason=None, gaps=[])
    for number, (reason, gaps) in enumerate(
        [
            ("image_too_large", ["pages 1: image_too_large"]),
            ("pass_deadline", ["pages 4-9: pass_deadline"]),
            ("ocr_region_failed", ["pages 2: ocr_region_failed"]),  # settled: not counted
        ]
    ):
        legacy: JobKey = (PROJECT, f"{number:064x}", "pdf", "pdi-pdf-v1")
        passes.store.insert_jobs(PRINCIPAL, [NewJob(legacy, 10, JobStatus.ELIGIBLE, None)], NOW)
        passes.store.rows[legacy].update(status="partial", reason=reason, gaps=gaps)
    status = passes.service(**THREE_PAGES).status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (3, 4 + 1 + 6)


def test_the_pending_pages_of_a_resumable_document() -> None:
    assert pending_of(ResumableDocument(("pages 3-5: pending", "pages 7: pass_deadline"))) == 4
    # Checkpoints are the truth once held: the pages after the contiguous chain.
    held = ResumableDocument((), ((1, 25), (26, 50), (76, 100)), 120)
    assert pending_of(held) == 70
    # WP-PDI-20e: pages a cap left (`page_limit`) are read now: pending too.
    capped = ResumableDocument(("pages 101-120: page_limit",), ((1, 50),), 120)
    assert pending_of(capped) == 70
    assert pending_of(ResumableDocument(("pages 101-120: page_limit",))) == 20
    assert resumable_counts([held, capped, ResumableDocument(())]) == {
        "resumable_documents": 3,
        "pending_pages": 140,
        "held_memory_pages": 0,
    }


def test_checkpoints_written_before_images_were_scaled_down_are_discarded() -> None:
    """WP-PDI-20b changed the units of images over the page cap: their profile moved on.

    A PDF's units did not change: its profile, and so its checkpoints, are kept.
    WP-PDI-20d moves neither (only `ocr_failed` checkpoints are read again).
    """
    fields = (
        "min_page_text_chars",
        "ocr_dpi",
        "max_ocr_pixels",
        "max_page_pixels",
        "ocr_tile_pixels",
        "ocr_tile_overlap",
    )
    values = ",".join(f"{name}={getattr(DEFAULTS, name)}" for name in fields)
    earlier = "cp1-" + hashlib.sha256(values.encode("ascii")).hexdigest()[:16]
    image = checkpoint_profile(DEFAULTS, "image")
    assert image != earlier
    # cp2 since WP-PDI-20b (scaled down), cp3 since WP-PDI-20c (Pillow fallback).
    assert image.startswith("cp3-") and image[4:] == earlier[4:]
    assert checkpoint_profile(DEFAULTS, "pdf") == earlier

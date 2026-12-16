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
from collections.abc import Iterable, Iterator, Sequence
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
from my_pa.domain.project_documents.extraction import (
    COVERAGE_COMPLETE,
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
    Tile,
    Unit,
    assemble,
    checkpoint_profile,
    merge_tiles,
    ocr_cost,
    ocr_plan,
    pending_pages,
    plan_tiles,
    schedule,
    settled_through,
)
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.image_raster import image_pdf, render_image
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from tests.unit.test_project_document_extraction import png

NOW: Final = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
PRINCIPAL: Final = "prn_resumable0001"
PROJECT: Final = "prj_resumable0001"
DEFAULTS: Final = ExtractionLimits()


# --- synthetic documents ------------------------------------------------------------------


def scanned_pdf(widths: Sequence[float], height: float = 400.0) -> bytes:
    """One page per width, no text layer (a drawn box): every page goes to OCR.

    Each page has its own width, so its rendered raster tells the fake engine
    which page it is.
    """
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, invariant=1)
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
    # Each tile is one unit of the OCR allowance, never more than a document's cap.
    assert ocr_cost(tiles, DEFAULTS) == len(tiles)
    assert ocr_cost((), DEFAULTS) == 1
    assert ocr_cost(tiles, replace(DEFAULTS, max_document_ocr_pages=2)) == 2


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
    capped = assemble([_checkpoint(1, 4)], total=10, limits=replace(DEFAULTS, max_document_pages=4))
    assert capped.gaps == ("pages 5-10: page_limit",) and not capped.retry


def test_the_checkpoint_profile_changes_with_what_the_units_depend_on() -> None:
    base = checkpoint_profile(DEFAULTS)
    assert base == checkpoint_profile(replace(DEFAULTS, max_passages=7))
    assert base != checkpoint_profile(replace(DEFAULTS, ocr_dpi=300))
    assert base != checkpoint_profile(replace(DEFAULTS, ocr_tile_pixels=8_000_000))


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


def test_a_large_image_is_tiled_and_one_over_the_page_cap_stays_a_gap(tmp_path: Path) -> None:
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
    gap = native.extract(huge, "image", limits, PassAllowance(10, 100))
    assert (gap.status, gap.gaps) == (JobStatus.PARTIAL, ("pages 1: page_too_large",))
    # At the default limits: a header over `max_page_pixels` is a gap, never decoded.
    claimed = tmp_path / "claimed.png"
    claimed.write_bytes(png(11_000, 10_000)[:33] + b"\x00\x00\x00\x00IEND\xaeB`\x82")
    refused = native.extract(claimed, "image", DEFAULTS, PassAllowance(10, 100))
    assert refused.gaps == ("pages 1: page_too_large",)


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


@dataclass
class MemoryStore:
    """The `ExtractionStore` protocol over dictionaries (one shared state)."""

    observed: list[ObservedFile] = field(default_factory=list)
    rows: dict[JobKey, dict[str, Any]] = field(default_factory=dict)
    saved: dict[JobKey, dict[int, tuple[CheckpointSource, PageCheckpoint]]] = field(
        default_factory=dict
    )
    inspected: dict[JobKey, list[int | None]] = field(default_factory=dict)

    def recover_leases(self, principal_id: str, now: datetime) -> Counter[str]:
        recovered: Counter[str] = Counter()
        for row in self.rows.values():
            if row["status"] == "extracting" and row["lease_until"] < now:
                row.update(status="deferred", reason="lease_expired", lease_until=None)
                row["failures"] += 1
                row["attempts"] += 1
                row["next_attempt_at"] = now + timedelta(minutes=15)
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
                passages=len(row["passages"]),
                inspected_units=row["inspected_units"],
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
        row.update(
            status=outcome.status.value,
            reason=outcome.reason,
            next_attempt_at=outcome.next_attempt_at,
            lease_until=None,
            claimed_from=None,
        )
        row["attempts"] += 1
        row["failures"] += 1 if outcome.failure else 0
        if outcome.staged is not None and outcome.result is not None:
            row["passages"] = [(p.locator, p.text) for p in outcome.staged.passages]
            row["inspected_units"] = outcome.result.inspected_units
            row["gaps"] = list(outcome.staged.gaps)
            row["coverage"] = outcome.staged.coverage
        self.inspected.setdefault(key, []).append(row["inspected_units"])

    def release(self, principal_id: str, keys: Sequence[JobKey], now: datetime) -> int:
        released = 0
        for key in keys:
            row = self.rows[key]
            if row["status"] == "queued":
                row.update(status=row["claimed_from"], claimed_from=None, lease_until=None)
                released += 1
        return released

    def library_counts(
        self, principal_id: str, profiles: Sequence[tuple[str, str]], project_id: str | None
    ) -> list[dict[str, object]]:
        return []

    def checkpoints(
        self, principal_id: str, key: JobKey
    ) -> list[tuple[CheckpointSource, PageCheckpoint]]:
        return [self.saved[key][first] for first in sorted(self.saved.get(key, {}))]

    def save_checkpoint(
        self,
        principal_id: str,
        key: JobKey,
        source: CheckpointSource,
        checkpoint: PageCheckpoint,
        now: datetime,
    ) -> bool:
        if self.rows[key]["status"] != "extracting":
            return False
        self.saved.setdefault(key, {})[checkpoint.first_page] = (source, checkpoint)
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

    def resumable_gaps(
        self, principal_id: str, profiles: Sequence[tuple[str, str]], project_id: str | None
    ) -> list[list[str]]:
        return [
            list(row["gaps"])
            for row in self.rows.values()
            if row["status"] == "partial" and row["reason"] == "pages_pending"
        ]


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

        def extract(self, *args: Any) -> Any:  # noqa: ANN401
            self.calls += 1
            if self.calls == 2:
                raise _CrashError
            return self.native.extract(*args)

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
    passes.run(**THREE_PAGES)
    assert passes.store.rows[key]["inspected_units"] == 6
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

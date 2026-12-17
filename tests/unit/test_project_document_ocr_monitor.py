"""WP-PDI-20d B: OCR stopped only when it stops advancing, and a child only when it stops beating.

Synthetic data only. The progress watch and the library engine run against
fake clocks and a fake library; the real libtesseract (when this machine has
it: Homebrew locally, not CI, whose runners install no tesseract) is checked
for output equal to the command line's on synthetic images. The child
watchdog runs real child processes that beat, hang or run past the old
blanket clock.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application import project_document_extraction as service_module
from my_pa.domain.project_documents.extraction import (
    ExtractionLimits,
    JobStatus,
    OcrPage,
    PageProgress,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction import isolated as isolated_module
from my_pa.infrastructure.document_extraction.isolated import ChildLimits, _journal, _watch
from my_pa.infrastructure.document_extraction.libtesseract import (
    TSV_HEADER,
    LibTesseractOcr,
    ProgressWatch,
    load_api,
)
from my_pa.infrastructure.document_extraction.raster import recognize_raster, whole_tile
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import (
    OcrFailedError,
    TesseractOcr,
    parse_tsv,
)
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    NOW,
    WIDTHS,
    PageOcr,
    Passes,
    _pgm_size,
    scanned_pdf,
)

ROWS: Final = (
    "5\t1\t1\t1\t1\t1\t10\t20\t30\t12\t91.5\tSynthetic\n"
    "5\t1\t1\t1\t1\t2\t50\t20\t30\t12\t88.0\tnote\n"
)


@dataclass
class Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


# --- the progress watch -------------------------------------------------------------------


def test_a_slow_recognition_that_keeps_advancing_is_never_stopped() -> None:
    """One text line every 100 s for 1700 s: no blanket clock stops it."""
    clock = Clock()
    watch = ProgressWatch(stall_seconds=120, ceiling_seconds=1800, clock=clock)
    watch.start()
    for line in range(1, 18):
        clock.now += 100
        assert watch.check(line * 5, line) is None


def test_a_recognition_that_stops_advancing_is_stopped_after_the_stall_window() -> None:
    clock = Clock()
    watch = ProgressWatch(stall_seconds=120, ceiling_seconds=1800, clock=clock)
    watch.start()
    clock.now += 10
    assert watch.check(30, 4) is None
    clock.now += 119
    assert watch.check(30, 4) is None  # 119 s without an advance
    clock.now += 1
    assert watch.check(30, 4) == "ocr_stalled"
    # Either count advancing is progress.
    watch.start()
    for step in range(1, 6):
        clock.now += 100
        assert watch.check(30, step) is None


def test_the_ceiling_stops_even_a_recognition_that_advances() -> None:
    clock = Clock()
    watch = ProgressWatch(stall_seconds=120, ceiling_seconds=1800, clock=clock)
    watch.start()
    for line in range(1, 18):
        clock.now += 100
        assert watch.check(line, line) is None
    clock.now += 100
    assert watch.check(99, 99) == "ocr_timeout"


# --- the library engine over a fake library -------------------------------------------------


@dataclass
class FakeApi:
    """Calls `cancel` once per (progress, lines, seconds) step, advancing the clock."""

    clock: Clock
    steps: list[tuple[int, int, float]]
    rows: str = ROWS
    calls: list[tuple[Path, int | None]] = field(default_factory=list)

    @property
    def version(self) -> str:
        return "5.3.0"

    def recognize(
        self, image: Path, page: int | None, cancel: Callable[[int, int], bool]
    ) -> str | None:
        self.calls.append((image, page))
        for progress, lines, seconds in self.steps:
            self.clock.now += seconds
            if cancel(progress, lines):
                return None
        return self.rows


def _engine(steps: list[tuple[int, int, float]], **kwargs: Any) -> tuple[LibTesseractOcr, Any]:  # noqa: ANN401
    clock = Clock()
    api = FakeApi(clock, steps)
    return LibTesseractOcr(api, version="tesseract 5.3.0", clock=clock, **kwargs), api


def test_the_library_engine_reads_a_slow_page_to_the_end_and_parses_it_as_the_cli(
    tmp_path: Path,
) -> None:
    engine, api = _engine([(n, n, 100.0) for n in range(1, 10)])
    # The command line's sub-tile timeout (20 s) is not applied: the page advances.
    page = engine.recognize(tmp_path / "a.pgm", timeout=20.0)
    assert page == parse_tsv(f"{TSV_HEADER}\n{ROWS}")
    assert page.text == "Synthetic note" and page.confidence == 89.75
    assert api.calls == [(tmp_path / "a.pgm", None)]
    assert engine.recognize(tmp_path / "t.tif", page=2) == page
    assert api.calls[-1] == (tmp_path / "t.tif", 2)


def test_the_library_engine_stops_a_stalled_page_as_a_recoverable_failure(
    tmp_path: Path,
) -> None:
    engine, _ = _engine([(10, 1, 5.0), (10, 1, 60.0), (10, 1, 60.0), (90, 9, 1.0)])
    with pytest.raises(OcrFailedError) as stalled:
        engine.recognize(tmp_path / "a.pgm")
    assert stalled.value.code == "ocr_stalled"
    engine, _ = _engine([(n, n, 100.0) for n in range(1, 30)], ceiling_seconds=1800)
    with pytest.raises(OcrFailedError) as ceiling:
        engine.recognize(tmp_path / "a.pgm")
    assert ceiling.value.code == "ocr_timeout"
    unavailable = LibTesseractOcr(FakeApi(Clock(), []), version=None)
    assert not unavailable.available
    with pytest.raises(OcrFailedError, match="ocr_engine_unavailable"):
        unavailable.recognize(tmp_path / "a.pgm")


def test_a_stalled_region_is_split_and_read_in_sub_tiles(tmp_path: Path) -> None:
    """The engine's `ocr_stalled` is `RECOVERABLE`: the region is split, never dropped."""

    class Stalls:
        available = True
        version = "fake"

        def __init__(self) -> None:
            self.sizes: list[tuple[int, int]] = []

        def recognize(
            self, image: Path, *, page: int | None = None, timeout: float | None = None
        ) -> OcrPage:
            size = _pgm_size(image)
            self.sizes.append(size)
            if size == (1024, 1024):
                raise OcrFailedError("ocr_stalled")
            return OcrPage(f"sub {len(self.sizes)}", 90.0)

    from my_pa.infrastructure.document_extraction.raster import page_recovery

    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    engine = Stalls()
    read = recognize_raster(
        1024,
        1024,
        bytes(1024 * 1024),
        (),
        engine,
        scratch,
        recovery=page_recovery(DEFAULTS),
    )
    assert len(engine.sizes) == 1 + 16 and read.lost_pixels == 0
    assert dict(read.events)["failed_ocr_stalled"] == 1


# --- the real library, when this machine has it -------------------------------------------

_API = load_api()
_CLI = shutil.which("tesseract")
needs_library = pytest.mark.skipif(
    _API is None or _CLI is None,
    reason="libtesseract and the tesseract CLI are both needed (CI installs neither)",
)


def _synthetic_text(tmp: Path) -> dict[str, Path]:
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(size=36)
    pages = []
    for lines in (
        ("Synthetic drawing note 42: check the", "beam schedule on sheet S-201 today."),
        ("Second synthetic page, grid line C4", "revision 7 issued for coordination."),
    ):
        image = Image.new("L", (1200, 400), 255)
        draw = ImageDraw.Draw(image)
        for row, line in enumerate(lines):
            draw.text((40, 40 + 80 * row), line, fill=0, font=font)
        pages.append(image)
    paths = {name: tmp / f"capture-text.{name}" for name in ("pgm", "png", "tif")}
    pages[0].save(paths["pgm"])
    pages[0].convert("RGB").save(paths["png"])
    pages[0].save(paths["tif"], save_all=True, append_images=[pages[1]])
    return paths


@needs_library
def test_the_library_engine_reads_exactly_what_the_cli_reads(tmp_path: Path) -> None:
    assert _API is not None and _CLI is not None
    cli = TesseractOcr(_CLI, timeout_seconds=60.0)
    library = LibTesseractOcr(_API, version=cli.version)
    paths = _synthetic_text(tmp_path)
    for name, page in (("pgm", None), ("png", None), ("tif", 0), ("tif", 1)):
        expected = cli.recognize(paths[name], page=page)
        assert expected.words, name
        assert library.recognize(paths[name], page=page) == expected, (name, page)
    assert "S-201" in library.recognize(paths["pgm"]).text
    assert "C4" in library.recognize(paths["tif"], page=1).text


@needs_library
def test_the_real_monitor_cancels_a_recognition_through_its_callback(tmp_path: Path) -> None:
    assert _API is not None
    paths = _synthetic_text(tmp_path)
    stopped = LibTesseractOcr(_API, version="t", stall_seconds=0.0)
    with pytest.raises(OcrFailedError, match="ocr_stalled"):
        stopped.recognize(paths["pgm"])
    seen: list[tuple[int, int]] = []

    def record(progress: int, lines: int) -> bool:
        seen.append((progress, lines))
        return False

    assert _API.recognize(paths["pgm"], None, record) is not None
    assert seen  # libtesseract called the monitor at least once per text line


@needs_library
def test_an_image_leptonica_cannot_read_is_an_engine_error(tmp_path: Path) -> None:
    assert _API is not None
    bad = tmp_path / "capture-bad.png"
    bad.write_bytes(b"not an image")
    with pytest.raises(OcrFailedError, match="ocr_engine_error"):
        LibTesseractOcr(_API, version="t").recognize(bad)


def test_the_child_uses_the_library_when_it_loads_and_the_cli_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from my_pa.infrastructure.document_extraction import child, libtesseract

    request: dict[str, object] = {
        "ocr_version": "tesseract 5.3.0",
        "tesseract": "tesseract",
        "ocr_timeout": 60.0,
        "ocr_stall_seconds": 90.0,
        "ocr_ceiling_seconds": 600.0,
    }
    fake = FakeApi(Clock(), [])
    monkeypatch.setattr(libtesseract, "load_api", lambda: fake)
    chosen = child.engine(request)
    assert isinstance(chosen, LibTesseractOcr)
    assert (chosen._watch.stall_seconds, chosen._watch.ceiling_seconds) == (90.0, 600.0)
    assert isinstance(child.engine({**request, "ocr_library": False}), TesseractOcr)
    monkeypatch.setattr(libtesseract, "load_api", lambda: None)
    assert isinstance(child.engine(request), TesseractOcr)
    assert not child.engine({**request, "ocr_version": None}).available


# --- the journal --------------------------------------------------------------------------


@pytest.fixture
def installed(tmp_path: Path) -> Iterator[tuple[heartbeat.Heartbeat, int, Path]]:
    reader, writer = os.pipe()
    directory = tmp_path / "doc"
    directory.mkdir()
    beat = heartbeat.Heartbeat(writer, directory)
    heartbeat.install(beat)
    try:
        yield beat, reader, directory
    finally:
        heartbeat.install(None)
        os.close(reader)
        os.close(writer)


def test_each_recognition_is_journalled_before_it_starts_and_cleared_after(
    installed: tuple[heartbeat.Heartbeat, int, Path], tmp_path: Path
) -> None:
    _beat, reader, directory = installed
    journals: list[dict[str, Any]] = []

    class Peeks:
        available = True
        version = "fake"

        def recognize(
            self, image: Path, *, page: int | None = None, timeout: float | None = None
        ) -> OcrPage:
            journals.append(json.loads((directory / heartbeat.JOURNAL_NAME).read_text()))
            return OcrPage("w", 90.0)

    heartbeat.total(9)
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    recognize_raster(64, 64, bytes(64 * 64), (), Peeks(), scratch, page=3)
    (journal,) = journals
    progress = PageProgress.from_json(journal["progress"])
    assert (journal["total"], progress.page, progress.stalled, progress.reads) == (9, 3, (0,), 1)
    assert progress.pending == (((0,), whole_tile(64, 64), 0),)
    # After it, the journal names only the page (work outside any recognition).
    after = json.loads((directory / heartbeat.JOURNAL_NAME).read_text())
    assert (after["kind"], after["page"], journal["kind"]) == ("page", 3, "region")
    beats = os.read(reader, 64)
    assert beats.startswith(heartbeat.RECOGNITION) and beats.endswith(heartbeat.WORK)


def test_a_stopped_childs_journal_resumes_its_page_with_the_region_split(
    tmp_path: Path,
) -> None:
    tile = whole_tile(1024, 1024)
    progress = PageProgress(page=2, pending=(((0,), tile, 0),), reads=1, stalled=(0,))
    directory = tmp_path / "doc"
    directory.mkdir()
    journal = directory / heartbeat.JOURNAL_NAME
    journal.write_text(json.dumps({"total": 3, "progress": progress.to_json()}))
    result = _journal(directory, DEFAULTS, (1, 3))
    assert result is not None
    assert (result.status, result.reason, result.done_through, result.total_units) == (
        JobStatus.PARTIAL,
        "ocr_stalled",
        0,
        3,
    )
    assert result.progress == replace(progress, cause="ocr_stalled")
    assert _journal(directory, DEFAULTS, None) is None
    assert _journal(directory, DEFAULTS, (3, 3)) is None  # another window's page
    journal.write_text("{not json")
    assert _journal(directory, DEFAULTS, (1, 3)) is None
    # The resume splits the stalled region: sixteen sub-tiles, not the whole again.
    sizes: list[tuple[int, int]] = []

    class Reads:
        available = True
        version = "fake"

        def recognize(
            self, image: Path, *, page: int | None = None, timeout: float | None = None
        ) -> OcrPage:
            sizes.append(_pgm_size(image))
            return OcrPage("w", 90.0)

    from my_pa.infrastructure.document_extraction.raster import page_recovery

    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    read = recognize_raster(
        1024,
        1024,
        bytes(1024 * 1024),
        (),
        Reads(),
        scratch,
        recovery=page_recovery(DEFAULTS),
        progress=progress,
        page=2,
    )
    assert len(sizes) == 16 and (1024, 1024) not in sizes
    assert dict(read.events)["failed_ocr_stalled"] == 1
    other = PageProgress(page=2, pending=(((0,), tile, 0),), reads=1, stalled=(5,))
    with pytest.raises(ValueError, match="stalled_region_not_next"):
        recognize_raster(
            1024,
            1024,
            bytes(1024 * 1024),
            (),
            Reads(),
            scratch,
            recovery=page_recovery(DEFAULTS),
            progress=other,
            page=2,
        )


def test_page_progress_without_a_stalled_region_still_decodes() -> None:
    """A row written by the first rework commit has no `stalled` key."""
    tile = whole_tile(64, 64)
    stored = PageProgress(page=1, pending=(((0,), tile, 0),)).to_json()
    del stored["stalled"]
    assert PageProgress.from_json(stored).stalled is None
    with pytest.raises(ValueError, match="progress"):
        PageProgress.from_json({**stored, "stalled": []})


# --- the child watchdog -------------------------------------------------------------------


def _child(body: str) -> tuple[subprocess.Popen[bytes], int]:
    reader, writer = os.pipe()
    script = "import os, sys, time\nfd = int(sys.argv[1])\nsys.stdin.buffer.read()\n" + body
    process = subprocess.Popen(  # noqa: S603 - fixed argument vector, no shell
        [sys.executable, "-I", "-c", script, str(writer)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(writer,),
        start_new_session=True,
    )
    os.close(writer)
    return process, reader


def _watched(body: str, limits: ChildLimits) -> tuple[str | None, float, int | None]:
    process, reader = _child(body)
    started = time.monotonic()
    try:
        stopped = _watch(process, b"{}", reader, limits)
    finally:
        os.close(reader)
        if process.returncode is None:
            process.kill()
            process.wait()
    return stopped, time.monotonic() - started, process.returncode


#: A child that beats every 0.1 s for 2 s, then exits 0.
_BEATING: Final = "for _ in range(20):\n    os.write(fd, b'.')\n    time.sleep(0.1)\n"


def test_a_child_that_keeps_beating_runs_past_the_old_blanket_clock() -> None:
    limits = ChildLimits(seconds=0.5, stall_seconds=1.0, ocr_ceiling_seconds=30.0)
    stopped, took, code = _watched(_BEATING, limits)
    assert (stopped, code) == (None, 0) and took >= 1.9


def test_without_a_stall_window_the_child_is_stopped_at_its_seconds() -> None:
    stopped, took, _ = _watched(_BEATING, ChildLimits(seconds=0.5))
    assert stopped == "ceiling" and took < 1.5


def test_a_child_whose_heartbeats_stop_is_stopped_after_the_stall_window() -> None:
    body = "os.write(fd, b'.')\ntime.sleep(0.3)\nos.write(fd, b'.')\ntime.sleep(60)\n"
    limits = ChildLimits(seconds=0.5, stall_seconds=1.0, ocr_ceiling_seconds=30.0)
    stopped, took, _ = _watched(body, limits)
    assert stopped == "stalled" and 1.2 <= took < 3.0


def test_the_ceiling_stops_a_child_that_beats_for_ever() -> None:
    body = "while True:\n    os.write(fd, b'.')\n    time.sleep(0.05)\n"
    limits = ChildLimits(seconds=0.5, stall_seconds=1.0, ocr_ceiling_seconds=1.0)
    stopped, took, _ = _watched(body, limits)
    assert stopped == "ceiling" and 1.4 <= took < 3.0


def test_a_child_that_exits_without_beating_is_waited_for() -> None:
    limits = ChildLimits(seconds=0.5, stall_seconds=1.0, ocr_ceiling_seconds=30.0)
    stopped, _took, code = _watched("raise SystemExit(3)\n", limits)
    assert (stopped, code) == (None, 3)


def test_the_stall_window_must_cover_a_command_line_recognition(tmp_path: Path) -> None:
    scratch = ProtectedScratch(tmp_path / "s")
    with pytest.raises(ValueError, match="stall window"):
        isolated_module.IsolatedExtractors(
            ocr=TesseractOcr("", timeout_seconds=60.0),
            tesseract="",
            ocr_timeout_seconds=60.0,
            scratch=scratch,
            child=ChildLimits(seconds=480, stall_seconds=62.0, ocr_ceiling_seconds=1800),
        )
    limits = ChildLimits(seconds=480, stall_seconds=150.0, ocr_ceiling_seconds=1800)
    assert (limits.ceiling, limits.cpu_seconds, limits.library) == (2280.0, 2281, True)
    assert (ChildLimits(seconds=480).cpu_seconds, ChildLimits(seconds=480).library) == (481, False)


def test_a_stopped_child_inside_a_recognition_is_a_resumable_partial(tmp_path: Path) -> None:
    """The parent finds the journal of the child it stopped: progress, not a failure."""
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    isolated = isolated_module.IsolatedExtractors(
        ocr=TesseractOcr("", timeout_seconds=60.0),
        tesseract="",
        ocr_timeout_seconds=60.0,
        scratch=scratch,
        child=ChildLimits(seconds=480, stall_seconds=150.0, ocr_ceiling_seconds=1800),
    )
    progress = PageProgress(
        page=4, pending=(((0,), whole_tile(900, 1100), 0),), reads=1, stalled=(0,)
    )

    def spawn(request: bytes) -> str:
        directory = Path(json.loads(request)["scratch"])
        (directory / heartbeat.JOURNAL_NAME).write_text(
            json.dumps({"total": 7, "progress": progress.to_json()})
        )
        return "extraction_stalled"

    isolated._spawn = spawn  # type: ignore[method-assign]
    path = tmp_path / "s" / "capture-scan.pdf"
    path.write_bytes(scanned_pdf(WIDTHS[:1]))
    from my_pa.domain.project_documents.extraction import PassAllowance

    result = isolated.extract(path, "pdf", DEFAULTS, PassAllowance(10, 10), None, (3, 7))
    assert (result.status, result.reason, result.done_through, result.progress) == (
        JobStatus.PARTIAL,
        "ocr_stalled",
        2,
        replace(progress, cause="ocr_stalled"),
    )

    def dies(request: bytes) -> str:
        return "extraction_timeout"

    isolated._spawn = dies  # type: ignore[method-assign]
    result = isolated.extract(path, "pdf", DEFAULTS, PassAllowance(10, 10), None, (3, 7))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "extraction_timeout")


# --- the service: a child stopped mid-page loses nothing and the page settles --------------


class _StoppedError(BaseException):
    """The extraction child stopped by its parent (never caught by an extractor)."""


class HangsOnce(PageOcr):
    """Page 2's whole raster hangs the first time (the child is stopped in it)."""

    def __init__(self, clock: Any, width: int) -> None:  # noqa: ANN401
        super().__init__(clock)
        self.width = width
        self.hung = 0
        self.sub_tiles = 0

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        width = _pgm_size(image)[0]
        if width == self.width and not self.hung:
            self.hung += 1
            raise _StoppedError
        if width < 700:
            self.sub_tiles += 1
            self.calls.append(_pgm_size(image))
            return OcrPage(f"SUB {self.sub_tiles}", 90.0)
        return super().recognize(image, page=page)


def test_a_child_stopped_mid_page_resumes_it_split_and_settles(
    passes: Passes, tmp_path: Path
) -> None:
    width = int(WIDTHS[1] * 200 / 72) + 1
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    ocr = HangsOnce(passes.clock, width)
    passes.ocr = ocr
    directory = tmp_path / "child"
    directory.mkdir()
    reader, writer = os.pipe()

    class Child:
        """The native extractors as a child: journalled, and stopped when the engine hangs."""

        def __init__(self, native: Any) -> None:  # noqa: ANN401
            self.native = native

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.native, name)

        def extract(
            self,
            path: Path,
            extractor_id: str,
            limits: ExtractionLimits,
            *args: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> Any:  # noqa: ANN401
            heartbeat.install(heartbeat.Heartbeat(writer, directory))
            try:
                return self.native.extract(path, extractor_id, limits, *args, **kwargs)
            except _StoppedError:
                stopped = _journal(directory, limits, args[2])
                assert stopped is not None
                return stopped
            finally:
                heartbeat.install(None)
                (directory / heartbeat.JOURNAL_NAME).unlink(missing_ok=True)

    passes.wrap = Child
    try:
        counts = passes.run(max_seconds=100.0, checkpoint_pages=25)
    finally:
        os.close(reader)
        os.close(writer)
    row = passes.store.rows[key]
    assert (row["status"], row["gaps"]) == ("staged", [])
    assert counts["ocr_child_stopped"] == 1 and counts["ocr_failed_ocr_stalled"] == 1
    assert counts["pages_saved_in_part"] == 1 and counts["pages_resumed_in_part"] == 1
    assert ocr.hung == 1 and ocr.sub_tiles >= 4
    widths = [w for w, _h in ocr.calls if w >= 700]
    # Page 1 twice (its first read was in the stopped child), page 3 once.
    first = int(WIDTHS[0] * 200 / 72) + 1
    assert sorted({w: widths.count(w) for w in widths}.items())[0][1] == 2
    assert widths.count(first) + widths.count(first - 1) == 2
    assert [locator for locator, _ in row["passages"]] == ["page 1", "page 2", "page 3"]


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


def test_every_lease_covers_a_child_running_to_its_ceiling(passes: Passes) -> None:
    passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:1]))
    leases: list[Any] = []
    claim = passes.store.claim

    def spy(principal_id: str, keys: Any, *, lease_until: Any, now: Any) -> Any:  # noqa: ANN401
        leases.append(lease_until)
        return claim(principal_id, keys, lease_until=lease_until, now=now)

    passes.store.claim = spy  # type: ignore[method-assign]
    passes.run(max_seconds=100.0, child_ceiling_seconds=2280.0)
    assert leases == [NOW + timedelta(seconds=100 + 2280) + service_module.LEASE_MARGIN]


def test_the_watchdog_and_monitor_reach_the_child_from_settings(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from my_pa.bootstrap.project_document_extraction import (
        child_limits,
        extraction_settings,
        native_extractors,
    )
    from my_pa.bootstrap.settings import Settings

    database = "postgresql+psycopg://user@db.invalid/my_pa"
    settings = Settings(database_url=database)
    limits = child_limits(settings)
    assert (limits.seconds, limits.stall_seconds, limits.ocr_stall_seconds) == (480, 150, 120)
    assert (limits.ocr_ceiling_seconds, limits.ceiling) == (1800, 2280)
    assert extraction_settings(settings).child_ceiling_seconds == 2280
    built = native_extractors(settings, ProtectedScratch(tmp_path / "s"))
    assert built._child == limits
    cli_only = child_limits(Settings(database_url=database, pdi_extraction_ocr_ceiling_seconds=0))
    assert (cli_only.library, cli_only.ceiling) == (False, 480)
    with pytest.raises(ValidationError, match="OCR_STALL_SECONDS must exceed"):
        Settings(database_url=database, pdi_extraction_ocr_stall_seconds=62)
    Settings(database_url=database, pdi_extraction_ocr_stall_seconds=63)


@needs_library
def test_a_real_child_reads_with_the_library_under_its_watchdog(tmp_path: Path) -> None:
    from my_pa.domain.project_documents.extraction import PassAllowance

    assert _CLI is not None
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    paths = _synthetic_text(tmp_path / "s")
    results = {}
    for library in (True, False):
        isolated = isolated_module.IsolatedExtractors(
            ocr=TesseractOcr(_CLI, timeout_seconds=60.0),
            tesseract=_CLI,
            ocr_timeout_seconds=60.0,
            scratch=scratch,
            child=ChildLimits(
                seconds=480,
                stall_seconds=150.0,
                ocr_ceiling_seconds=1800.0 if library else 0.0,
            ),
        )
        result = isolated.extract(
            paths["png"], "image", DEFAULTS, PassAllowance(10, 10), None, (1, 1)
        )
        assert (result.status, result.done_through) == (JobStatus.STAGED, 1), result
        events = dict(result.ocr_events)
        assert events == {f"engine_{'library' if library else 'cli'}": 1}
        results[library] = result.units
    # The same text through either engine, and no journal or file left behind.
    assert results[True] == results[False]
    assert "S-201" in results[True][0].text
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == sorted(
        p.name for p in paths.values()
    )


def test_an_image_whose_whole_file_read_never_returned_resumes_in_sub_tiles(
    installed: tuple[heartbeat.Heartbeat, int, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The direct read of the file is journalled too: the resume decodes and splits it."""
    from my_pa.domain.project_documents.extraction import PassAllowance
    from my_pa.infrastructure.document_extraction.images import extract_image
    from tests.unit.test_project_document_ocr_recovery import IMAGE_LIMITS, _png

    _beat, _reader, directory = installed
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path = tmp_path / "s" / "capture-scan.png"
    path.write_bytes(_png(1024, 1024))
    sizes: list[tuple[int, int]] = []

    class HangsOnTheFile:
        available = True
        version = "fake"

        def recognize(
            self, image: Path, *, page: int | None = None, timeout: float | None = None
        ) -> OcrPage:
            if image.suffix != ".pgm":
                raise _StoppedError
            sizes.append(_pgm_size(image))
            return OcrPage("w", 90.0)

    with pytest.raises(_StoppedError):
        extract_image(
            path, IMAGE_LIMITS, PassAllowance(0, 10), HangsOnTheFile(), None, scratch, (1, 1)
        )
    stopped = _journal(directory, IMAGE_LIMITS, (1, 1))
    assert stopped is not None and stopped.progress is not None
    assert (stopped.progress.stalled, stopped.total_units) == ((0,), 1)
    resumed = extract_image(
        path,
        IMAGE_LIMITS,
        PassAllowance(0, 10),
        HangsOnTheFile(),
        None,
        scratch,
        (1, 1),
        progress=stopped.progress,
    )
    assert (resumed.status, resumed.done_through) == (JobStatus.STAGED, 1)
    assert len(sizes) == 16 and dict(resumed.ocr_events)["failed_ocr_stalled"] == 1

"""WP-PDI-20d corrective: a limit only defers; a gap only for truly unreadable content.

Owner policy: a time, memory, pass or resource limit may only *defer*. A region
is settled as lost only for a failure the same content repeats: output too
large at once, a stall or an engine crash only on a repeat in a later child.
A timeout (the command line's, the library's ceiling) or a child stopped for
any other reason (a resource limit, a crash, its ceiling) is held and read
again later, never settled. Outside a recognition the child beats per page and
around every render, decode and text step, under its own longer stall window;
a stop there resumes the page fresh and is never a counted failure.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import select
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application import project_document_extraction as service_module
from my_pa.domain.project_documents.extraction import (
    COUNTED_FAILURES,
    LIMIT_DEFERRALS,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PageProgress,
    PassAllowance,
    ResumableDocument,
    pending_of,
)
from my_pa.infrastructure.document_extraction import heartbeat, raster
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction.isolated import ChildLimits, _journal, _watch
from my_pa.infrastructure.document_extraction.raster import (
    HELD_DEPTH,
    INTERRUPTED,
    REGIONS_DEFERRED,
    STALLED,
    PageUnfinishedError,
    whole_tile,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from tests.unit.test_project_document_ocr_recovery import (
    SIDE,
    UNREADABLE,
    Clock,
    MarkerOcr,
    _raster,
    _recover,
    _words,
)
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    WIDTHS,
    FakeMonotonic,
    PageOcr,
    Passes,
    scanned_pdf,
)

SRC: Final = str(Path(service_module.__file__).resolve().parents[2])


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


def _deferred(call: Any) -> PageProgress:  # noqa: ANN401
    with pytest.raises(PageUnfinishedError) as stopped:
        call()
    assert stopped.value.reason == REGIONS_DEFERRED
    assert stopped.value.progress is not None
    return stopped.value.progress


# --- item 1/4/6: the deepest level defers every limit; only the unreadable is lost --------


def test_a_timeout_at_the_deepest_level_is_held_and_never_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command-line sub-tile timeout (or the library's ceiling) at depth 2 defers.

    The rest of the page is read; the region is held with its reads, and every
    retry gives it the engine's own full timeout (`None`), pass after pass,
    without ever settling it. Once it reads, the page settles whole.
    """
    monkeypatch.setattr(raster, "MIN_SIDE", 64)
    pixels, names = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=0)
    progress = _deferred(lambda: _recover(ocr, tmp_path, pixels))
    assert progress.lost == () and len(progress.pending) == 1
    ((path, _tile, depth),) = progress.pending
    assert (len(path), depth) == (3, HELD_DEPTH)
    assert len(ocr.calls) == 4 + 16 + 4
    for _ in range(3):
        before = len(ocr.calls)
        progress = _deferred(lambda held=progress: _recover(ocr, tmp_path, pixels, progress=held))
        assert progress.lost == () and len(ocr.calls) == before + 1
        assert ocr.calls[-1][2] is None  # the full engine timeout, not a sub-tile's
    readable = MarkerOcr(Clock(), hang_over=None)
    read, _ = _recover(readable, tmp_path, pixels, progress=progress)
    assert read.lost_pixels == 0
    assert sorted(_words(read.page)) == sorted(names)


def _stopped_in(path: tuple[int, ...], cause: str, **extra: Any) -> PageProgress:  # noqa: ANN401
    """A page whose child was stopped reading region `path` at the deepest level."""
    tile = whole_tile(512, 512)
    return PageProgress(
        page=1,
        pending=((path, tile, 2),),
        reads=5,
        stalled=path,
        cause=cause,
        **extra,
    )


def _resume(tmp_path: Path, progress: PageProgress) -> Any:  # noqa: ANN401
    ocr = MarkerOcr(Clock())
    return _recover(ocr, tmp_path, b"\xff" * (SIDE * SIDE), progress=progress)


def test_a_resource_kill_at_the_deepest_level_stays_pending(tmp_path: Path) -> None:
    """A child killed for a resource limit (or a crash, or its ceiling) never loses it."""
    path = (0, 1, 2)
    progress = _stopped_in(path, INTERRUPTED)
    for _ in range(4):
        progress = _deferred(lambda held=progress: _resume(tmp_path, held))
        assert progress.lost == () and [p for p, _, _ in progress.pending] == [path]
        assert progress.strikes == ()  # an interruption is never a strike
        progress = replace(progress, stalled=path, cause=INTERRUPTED, reads=progress.reads + 1)


def test_an_interrupted_region_above_the_deepest_level_is_split(tmp_path: Path) -> None:
    tile = whole_tile(1024, 1024)
    progress = PageProgress(1, (), (((0, 1), tile, 1),), (), 3, (0, 1), INTERRUPTED)
    read, _ = _resume(tmp_path, progress)
    events = dict(read.events)
    assert (events["failed_ocr_interrupted"], events["split"], read.lost_pixels) == (1, 1, 0)
    assert events["subtile_read"] == 4


def test_a_stall_is_settled_only_when_the_same_region_stalls_again(tmp_path: Path) -> None:
    path = (2, 0, 3)
    first = _deferred(lambda: _resume(tmp_path, _stopped_in(path, STALLED)))
    assert first.lost == () and first.strikes == (path,)
    # A later child stalls in exactly that region again: now it is settled.
    again = replace(first, stalled=path, cause=STALLED, reads=first.reads + 1)
    read, _ = _resume(tmp_path, again)
    assert read.lost_pixels == 512 * 512
    assert dict(read.events)["region_lost"] == 1
    # A strike on another region does not count for this one.
    other = _deferred(lambda: _resume(tmp_path, _stopped_in(path, STALLED, strikes=((9, 9),))))
    assert other.lost == () and set(other.strikes) == {path, (9, 9)}


def test_an_engine_error_is_lost_only_on_a_repeat_in_a_later_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(raster, "MIN_SIDE", 64)
    pixels, names = _raster(bad=(300, 300))
    ocr = MarkerOcr(Clock(), hang_over=0, code="ocr_engine_error")
    progress = _deferred(lambda: _recover(ocr, tmp_path, pixels))
    assert progress.lost == () and len(progress.strikes) == 1
    read, _ = _recover(ocr, tmp_path, pixels, progress=progress)
    assert read.lost_pixels == 128 * 128
    assert sorted(_words(read.page)) == sorted(set(names) - {"w27"})


def test_unreadable_output_is_still_lost_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(raster, "MIN_SIDE", 64)
    pixels, _ = _raster(bad=(300, 300))
    read, _ = _recover(MarkerOcr(Clock(), hang_over=0, code=UNREADABLE), tmp_path, pixels)
    assert dict(read.events)["region_lost"] == 1


# --- item 1/7: the parent reads the cause and the allowance out of the journal -----------


def _journalled(directory: Path, document: dict[str, Any]) -> None:
    directory.mkdir(exist_ok=True)
    (directory / heartbeat.JOURNAL_NAME).write_text(json.dumps(document))


def test_only_a_heartbeat_stall_is_journalled_as_a_stall(tmp_path: Path) -> None:
    progress = _stopped_in((0,), STALLED)
    progress = replace(progress, cause=None)
    directory = tmp_path / "doc"
    _journalled(directory, {"kind": "region", "total": 3, "progress": progress.to_json()})
    expected = {
        "extraction_stalled": "ocr_stalled",
        "extraction_timeout": "ocr_interrupted",
        "resource_limit": "ocr_interrupted",
        "extractor_error": "ocr_interrupted",
    }
    for outcome, reason in expected.items():
        result = _journal(directory, DEFAULTS, (1, 3), None, outcome)
        assert result is not None and result.progress is not None
        assert (result.reason, result.progress.cause, result.retry) == (reason, reason, True)
        assert (f"child_{outcome}", 1) in result.ocr_events


def test_a_stopped_childs_ocr_is_charged_to_the_pass(tmp_path: Path) -> None:
    directory = tmp_path / "doc"
    progress = _stopped_in((0,), STALLED)
    document = {"kind": "region", "total": 3, "progress": progress.to_json(), "used": [2, 7]}
    _journalled(directory, document)
    allowance = PassAllowance(pages=10, ocr_pages=10)
    allowance.used_ocr_pages = 3
    assert _journal(directory, DEFAULTS, (1, 3), allowance, "resource_limit") is not None
    # Only its OCR: the pages it was granted and did not settle are read again.
    assert (allowance.used_pages, allowance.used_ocr_pages) == (0, 7)
    # Never past the allowance, whatever the journal says.
    _journalled(directory, {**document, "used": [50, 50]})
    _journal(directory, DEFAULTS, (1, 3), allowance, "resource_limit")
    assert (allowance.used_pages, allowance.used_ocr_pages) == (0, 10)


def test_the_window_allowance_reaches_every_journal(tmp_path: Path) -> None:
    reader, writer = os.pipe()
    directory = tmp_path / "doc"
    directory.mkdir()
    heartbeat.install(heartbeat.Heartbeat(writer, directory))
    try:
        allowance = PassAllowance(pages=10, ocr_pages=10)
        heartbeat.total(4, allowance)
        allowance.used_pages, allowance.used_ocr_pages = 1, 6
        heartbeat.before(_stopped_in((0,), STALLED))
        journal = json.loads((directory / heartbeat.JOURNAL_NAME).read_text())
        assert journal["used"] == [1, 6]
    finally:
        heartbeat.install(None)
        os.close(reader)
        os.close(writer)


def test_a_child_stopped_outside_a_recognition_resumes_the_page_fresh(tmp_path: Path) -> None:
    directory = tmp_path / "doc"
    _journalled(directory, {"kind": "page", "total": 5, "page": 3})
    # Corrective 4: a memory death there (an OOM kill, a `MemoryError`, or an
    # unknown exit) is `held_memory`; a CPU or file-size signal is `work_stalled`.
    for outcome, returncode, held in (
        ("extraction_stalled", None, "work_stalled"),
        ("extraction_timeout", None, "work_stalled"),
        ("resource_limit", None, "held_memory"),
        ("resource_limit", -signal.SIGKILL, "held_memory"),
        ("resource_limit", 3, "held_memory"),
        ("resource_limit", -signal.SIGXCPU, "work_stalled"),
    ):
        result = _journal(directory, DEFAULTS, (2, 5), None, outcome, returncode=returncode)
        assert result is not None
        assert (result.status, result.reason, result.done_through) == (
            JobStatus.PARTIAL,
            held,
            1,
        )
        assert result.progress == PageProgress(page=3) and result.progress.fresh
    # Corrective 2: any other death there is a strike on that page alone, never a
    # failure of the document.
    crashed = _journal(directory, DEFAULTS, (2, 5), None, "extractor_error")
    assert crashed is not None and crashed.progress == PageProgress(page=3)
    assert (crashed.status, crashed.reason, crashed.retry) == (
        JobStatus.PARTIAL,
        "page_crashed",
        True,
    )
    assert _journal(directory, DEFAULTS, (4, 5), None, "resource_limit") is None


# --- item 2: the watchdog gives work outside a recognition its own window -----------------


def _real_child(body: str, directory: Path) -> tuple[subprocess.Popen[bytes], int]:
    """A child that installs the real `Heartbeat` on the watchdog's pipe, then runs `body`."""
    reader, writer = os.pipe()
    script = (
        "import sys, time\n"
        f"sys.path.insert(0, {SRC!r})\n"
        "from pathlib import Path\n"
        "from my_pa.infrastructure.document_extraction import heartbeat\n"
        "from my_pa.domain.project_documents.extraction import PageProgress\n"
        "sys.stdin.buffer.read()\n"
        "heartbeat.install(heartbeat.Heartbeat(int(sys.argv[1]), Path(sys.argv[2])))\n"
        "heartbeat.total(3)\n" + body
    )
    process = subprocess.Popen(  # noqa: S603 - fixed argument vector, no shell
        [sys.executable, "-c", script, str(writer), str(directory)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(writer,),
        start_new_session=True,
    )
    os.close(writer)
    return process, reader


@pytest.fixture
def child_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "child"
    directory.mkdir()
    return directory


def _watched(
    body: str, limits: ChildLimits, directory: Path
) -> tuple[str | None, float, int | None]:
    process, reader = _real_child(body, directory)
    started = time.monotonic()
    try:
        stopped = _watch(process, b"{}", reader, limits)
    finally:
        os.close(reader)
        if process.returncode is None:
            process.kill()
            process.wait()
    return stopped, time.monotonic() - started, process.returncode


#: OCR stall 0.5 s, work stall 3 s.
WINDOWS: Final = ChildLimits(
    seconds=0.5, stall_seconds=0.5, work_stall_seconds=3.0, ocr_ceiling_seconds=60.0
)
#: A slow render or text step: 1.5 s without a beat, past the OCR window.
_SLOW_WORK: Final = (
    "heartbeat.stage(1)\ntime.sleep(1.5)\nheartbeat.stage(2)\ntime.sleep(1.5)\nheartbeat.stage(3)\n"
)


def test_a_slow_render_outlives_the_ocr_stall_window(child_dir: Path) -> None:
    stopped, took, code = _watched(_SLOW_WORK, WINDOWS, child_dir)
    assert (stopped, code) == (None, 0) and took >= 2.9
    journal = json.loads((child_dir / heartbeat.JOURNAL_NAME).read_text())
    assert (journal["kind"], journal["page"]) == ("page", 3)


def test_without_its_own_window_slow_work_would_be_stopped(child_dir: Path) -> None:
    stopped, took, _ = _watched(_SLOW_WORK, replace(WINDOWS, work_stall_seconds=None), child_dir)
    assert stopped == "stalled" and took < 1.4


def test_a_recognition_still_gets_only_the_ocr_window(child_dir: Path) -> None:
    body = (
        "from my_pa.infrastructure.document_extraction.raster import whole_tile\n"
        "heartbeat.stage(1)\n"
        "pending = (((0,), whole_tile(64, 64), 0),)\n"
        "heartbeat.before(PageProgress(page=1, pending=pending, reads=1, stalled=(0,)))\n"
        "time.sleep(60)\n"
    )
    stopped, took, _ = _watched(body, WINDOWS, child_dir)
    assert stopped == "stalled" and took < 1.5


def test_work_that_stops_beating_is_stopped_after_the_work_window(child_dir: Path) -> None:
    stopped, took, _ = _watched("heartbeat.stage(1)\ntime.sleep(60)\n", WINDOWS, child_dir)
    assert stopped == "stalled" and 2.9 <= took < 5.0


def test_the_work_window_is_never_shorter_than_the_ocr_window() -> None:
    limits = replace(WINDOWS, work_stall_seconds=0.1)
    assert limits.stall_for(heartbeat.WORK) == 0.5
    assert limits.stall_for(heartbeat.RECOGNITION) == 0.5
    assert WINDOWS.stall_for(heartbeat.WORK) == 3.0


def _beats(reader: int) -> bytes:
    data = b""
    while select.select([reader], [], [], 0)[0]:
        data += os.read(reader, 4096)
    return data


@pytest.fixture
def installed(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    reader, writer = os.pipe()
    directory = tmp_path / "doc"
    directory.mkdir()
    heartbeat.install(heartbeat.Heartbeat(writer, directory))
    try:
        yield reader, directory
    finally:
        heartbeat.install(None)
        os.close(reader)
        os.close(writer)


def _window(tmp_path: Path, data: bytes, limits: ExtractionLimits = DEFAULTS) -> ExtractionResult:
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path = tmp_path / "s" / "capture-scan.pdf"
    path.write_bytes(data)
    allowance = PassAllowance(pages=10, ocr_pages=10)
    return pdf_module.extract_pdf(
        path, limits, allowance, PageOcr(FakeMonotonic()), scratch, None, (1, 3)
    )


def test_a_slow_text_only_window_beats_and_journals_every_page(
    installed: tuple[int, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, directory = installed
    seen: list[tuple[int, bytes, Any]] = []

    def slow_text(document: Any, index: int) -> str:  # noqa: ANN401
        journal = json.loads((directory / heartbeat.JOURNAL_NAME).read_text())
        seen.append((index + 1, _beats(reader)[-1:], (journal["kind"], journal["page"])))
        return "text layer " * 40

    monkeypatch.setattr(pdf_module, "_page_text", slow_text)
    result = _window(tmp_path, scanned_pdf(WIDTHS[:3]))
    assert result.status is JobStatus.STAGED
    assert seen == [(n, heartbeat.WORK, ("page", n)) for n in (1, 2, 3)]


def test_a_slow_render_is_beaten_around_under_the_work_window(
    installed: tuple[int, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each page: a stage, the text, a beat, then a beat right before and after its render."""
    reader, directory = installed
    log: list[str] = []
    seen: list[tuple[bytes, Any]] = []
    render, beat, stage = raster.render_gray, heartbeat.beat, heartbeat.stage

    def slow_render(page: Any, scale: float) -> Any:  # noqa: ANN401
        journal = json.loads((directory / heartbeat.JOURNAL_NAME).read_text())
        seen.append((_beats(reader)[-1:], (journal["kind"], journal["page"])))
        log.append("render")
        return render(page, scale)

    def logged_beat() -> None:
        log.append("beat")
        beat()

    def logged_stage(page: int) -> None:
        log.append("stage")
        stage(page)

    monkeypatch.setattr(pdf_module, "render_gray", slow_render)
    monkeypatch.setattr(heartbeat, "beat", logged_beat)
    monkeypatch.setattr(heartbeat, "stage", logged_stage)
    result = _window(tmp_path, scanned_pdf(WIDTHS[:3]))
    assert result.status is JobStatus.STAGED
    assert seen == [(heartbeat.WORK, ("page", n)) for n in (1, 2, 3)]
    pages = " ".join(log).split("stage")[1:]
    assert [page.split() for page in pages] == [["beat", "beat", "render", "beat"]] * 3
    assert _beats(reader).endswith(heartbeat.WORK)  # and after the last recognition


# --- item 2: a stop outside a recognition is an uncounted deferral from that page ---------


class _StoppedError(BaseException):
    """The extraction child stopped by its parent (never caught by an extractor)."""


def test_a_work_stall_resumes_from_its_page_and_never_counts(
    passes: Passes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    text = pdf_module._page_text
    stalls = Counter[int]()

    def hangs_on_page_two(document: Any, index: int) -> str:  # noqa: ANN401
        if index == 1 and stalls[index] < 2:
            stalls[index] += 1
            raise _StoppedError
        return text(document, index)

    monkeypatch.setattr(pdf_module, "_page_text", hangs_on_page_two)
    directory = tmp_path / "child"
    directory.mkdir()
    reader, writer = os.pipe()

    class Child:
        def __init__(self, native: Any) -> None:  # noqa: ANN401
            self.native = native

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.native, name)

        def extract(
            self,
            path: Path,
            extractor_id: str,
            limits: Any,  # noqa: ANN401
            *args: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> Any:  # noqa: ANN401
            """As in a child: its own copy of the allowance, returned only with a result."""
            heartbeat.install(heartbeat.Heartbeat(writer, directory))
            allowance = args[0]
            mine = copy.copy(allowance)
            try:
                result = self.native.extract(path, extractor_id, limits, mine, *args[1:], **kwargs)
                allowance.used_pages, allowance.used_ocr_pages = (
                    mine.used_pages,
                    mine.used_ocr_pages,
                )
                return result
            except _StoppedError:
                stopped = _journal(directory, limits, args[2], allowance, "extraction_stalled")
                assert stopped is not None
                return stopped
            finally:
                heartbeat.install(None)
                (directory / heartbeat.JOURNAL_NAME).unlink(missing_ok=True)

    passes.wrap = Child
    try:
        first = passes.run(max_seconds=100.0, checkpoint_pages=25)
        row = passes.store.rows[key]
        # Corrective 2: page 2 is held; pages 1 and 3 are read on and staged, page 2
        # marked in the text, never joined across.
        assert (row["status"], row["reason"], row["failures"]) == ("partial", "pages_pending", 0)
        assert (first["work_stalled"], first["pages_held"]) == (1, 1)
        assert [locator for locator, _ in row["passages"]] == ["page 1", "page 2", "page 3"]
        assert row["passages"][1][1] == "[page 2: not yet extracted]"
        assert row["gaps"] == ["pages 2: pending"]
        assert row["next_attempt_at"] > passes.now  # page 2's own backoff
        for _ in range(4):
            passes.now = passes.store.rows[key]["next_attempt_at"] or passes.now
            passes.run(max_seconds=100.0, checkpoint_pages=25)
            if passes.store.rows[key]["status"] == "staged":
                break
    finally:
        os.close(reader)
        os.close(writer)
    row = passes.store.rows[key]
    assert (row["status"], row["gaps"], row["failures"]) == ("staged", [], 0)
    assert [locator for locator, _ in row["passages"]] == ["page 1", "page 2", "page 3"]
    assert stalls[1] == 2


def test_no_limit_is_a_counted_failure() -> None:
    assert not LIMIT_DEFERRALS & COUNTED_FAILURES
    assert {
        "resource_limit",
        "extraction_timeout",
        "extraction_stalled",
        "lease_expired",
        "archive_limits_exceeded",  # WP-PDI-20e
        "chain_changed",  # WP-PDI-20e corrective 2
    } == LIMIT_DEFERRALS


def test_repeated_limit_kills_never_fail_the_job_or_drop_its_checkpoints(
    passes: Passes,
) -> None:
    """Far more limit deferrals than `MAX_FAILURES`: still deferred, checkpoints kept."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    outcomes = iter(["extraction_timeout", "resource_limit", "extraction_stalled"] * 3)
    real: list[Any] = []

    class Limited:
        def __init__(self, native: Any) -> None:  # noqa: ANN401
            self.native = native
            real.append(native)

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.native, name)

        def extract(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            reason = next(outcomes, None)
            if reason is None:
                return self.native.extract(*args, **kwargs)
            return ExtractionResult(JobStatus.DEFERRED, reason)

    passes.wrap = Limited
    for _ in range(9):
        passes.run(max_seconds=100.0, checkpoint_pages=25)
        row = passes.store.rows[key]
        assert (row["status"], row["failures"]) == ("deferred", 0)
        passes.now = row["next_attempt_at"]
    passes.run(max_seconds=100.0, checkpoint_pages=25)
    assert passes.store.rows[key]["status"] == "staged"


# --- item 3: no page is a limit gap any more ---------------------------------------------


def test_no_window_records_a_limit_gap(tmp_path: Path) -> None:
    limits = replace(DEFAULTS, max_document_ocr_pages=1, ocr_window_seconds=1)
    result = _window(tmp_path, scanned_pdf(WIDTHS[:3]), limits)
    assert not any("ocr_t" in gap for gap in result.gaps)


# --- item 8: pending pages, saved progress -----------------------------------------------


def test_pending_counts_a_document_holding_only_a_progress_row() -> None:
    document = ResumableDocument(gaps=(), ranges=(), total_pages=7)
    assert pending_of(document) == 7
    assert pending_of(replace(document, ranges=((1, 2),))) == 5


def test_a_result_that_read_nothing_saves_no_progress(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    empty = PageProgress(page=1, pending=(((0,), whole_tile(64, 64), 0),), reads=0)

    class Nothing:
        def __init__(self, native: Any) -> None:  # noqa: ANN401
            self.native = native

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.native, name)

        def extract(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return ExtractionResult(
                JobStatus.PARTIAL, None, total_units=3, retry=True, done_through=0, progress=empty
            )

    passes.wrap = Nothing
    counts = passes.run(max_seconds=100.0, checkpoint_pages=25)
    assert counts["pages_saved_in_part"] == 0
    assert not passes.store.saved.get(key)


# --- item 4: the command-line fallback is loud --------------------------------------------


def test_a_pass_on_the_command_line_fallback_logs_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    report = service_module.ExtractionReport()
    with caplog.at_level(logging.WARNING, logger="my_pa.pdi.extraction"):
        service_module._count_ocr(
            report, ExtractionResult(JobStatus.STAGED, None, ocr_events=(("engine_cli", 1),))
        )
        service_module._count_ocr(
            report, ExtractionResult(JobStatus.STAGED, None, ocr_events=(("engine_library", 1),))
        )
    assert report.counts["ocr_engine_cli"] == 1
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "command line" in caplog.records[0].getMessage()


def test_the_image_build_fails_without_the_library() -> None:
    """The build runs `smoke`: the library loads and an engine opens English."""
    dockerfile = (Path(SRC).parent / "ops" / "docker" / "app.Dockerfile").read_text()
    assert (
        'RUN python -c "import sys; from my_pa.infrastructure.document_extraction.libtesseract'
        ' import smoke; sys.exit(smoke())"'
    ) in dockerfile.splitlines()


def test_the_smoke_check_initialises_ends_and_deletes_an_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from my_pa.infrastructure.document_extraction import libtesseract

    calls: list[str] = []

    class Tess:
        def __init__(self, init: int) -> None:
            self.init = init

        def TessBaseAPICreate(self) -> int:  # noqa: N802 - the C name
            calls.append("create")
            return 7

        def TessBaseAPIInit3(self, handle: int, path: object, language: bytes) -> int:  # noqa: N802
            calls.append(f"init {language.decode()}")
            return self.init

        def TessBaseAPIEnd(self, handle: int) -> None:  # noqa: N802
            calls.append("end")

        def TessBaseAPIDelete(self, handle: int) -> None:  # noqa: N802
            calls.append("delete")

    api = object.__new__(libtesseract._CApi)
    for init, expected in ((0, None), (-1, "language data")):
        api._tess = Tess(init)  # type: ignore[assignment]
        monkeypatch.setattr(libtesseract, "load_api", lambda: api)
        calls.clear()
        outcome = libtesseract.smoke()
        assert outcome is None if expected is None else expected in (outcome or "")
        assert calls == ["create", "init eng", "end", "delete"]
    monkeypatch.setattr(libtesseract, "load_api", lambda: None)
    assert libtesseract.smoke() == "libtesseract or leptonica did not load"


def test_the_work_stall_setting_reaches_the_watchdog_and_is_validated() -> None:
    from pydantic import ValidationError

    from my_pa.bootstrap.project_document_extraction import child_limits
    from my_pa.bootstrap.settings import Settings

    database = "postgresql+psycopg://user@db.invalid/my_pa"
    limits = child_limits(Settings(database_url=database))
    assert (limits.work_stall_seconds, limits.stall_for(heartbeat.WORK)) == (480.0, 480.0)
    assert limits.stall_for(heartbeat.RECOGNITION) == 150.0
    with pytest.raises(ValidationError, match="WORK_STALL_SECONDS must not be below"):
        Settings(database_url=database, pdi_extraction_work_stall_seconds=119)
    Settings(database_url=database, pdi_extraction_work_stall_seconds=120)


def test_the_child_dies_with_its_parent_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    from my_pa.infrastructure.document_extraction import child

    calls: list[tuple[int, ...]] = []

    class Libc:
        def prctl(self, *args: int) -> int:
            calls.append(args)
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("ctypes.CDLL", lambda *_a, **_k: Libc())
    child._die_with_parent()
    assert calls == [(1, 9, 0, 0, 0)]
    monkeypatch.setattr(sys, "platform", "darwin")
    child._die_with_parent()
    assert len(calls) == 1

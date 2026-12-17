"""WP-PDI-20d corrective 4: a page's memory is never a verdict on the page.

The container's cgroup, not `RLIMIT_AS`, bounds an extraction child: every
child asks the OOM killer to take it first, the elevated retry sets no address
space limit, and an elevated child's crash is settled only for a fault signal
with its last journalled peak well under a readable cgroup limit. Anything
else holds the page as `held_memory`, shown on the job's gaps, in the status
and in a per-pass count. A fresh PDF is reopened in an elevated child before
it may be judged `malformed`. Synthetic documents only.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

import pytest

from my_pa.domain.project_documents.extraction import (
    HELD_MEMORY,
    ExtractionResult,
    JobStatus,
    PageProgress,
    PassAllowance,
    ResumableDocument,
    assemble,
    resumable_counts,
)
from my_pa.infrastructure.document_extraction import child, heartbeat, isolated
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction.isolated import (
    ChildLimits,
    IsolatedExtractors,
    _journal,
    cgroup_memory_limit,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from tests.unit.test_project_document_image_fallback import TILED, _extract, _sheet
from tests.unit.test_project_document_page_holds import _OnPage
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    PRINCIPAL,
    WIDTHS,
    FakeMonotonic,
    PageOcr,
    Passes,
    scanned_pdf,
)

ONE_PAGE: dict[str, Any] = {"max_seconds": 100.0, "checkpoint_pages": 1}
MIB = 1024 * 1024
#: The production container's `mem_limit` (768 MiB).
CGROUP = 768 * MIB


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


def _cgroup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, v2: str | None, v1: str | None
) -> None:
    paths = []
    for name, text in (("memory.max", v2), ("memory.limit_in_bytes", v1)):
        path = tmp_path / "cgroup" / name
        if text is not None:
            path.parent.mkdir(exist_ok=True)
            path.write_text(text + "\n")
        paths.append(path)
    monkeypatch.setattr(isolated, "_CGROUP_LIMITS", tuple(paths))


def _page_journal(directory: Path, peak: int | None) -> None:
    directory.mkdir(exist_ok=True)
    document: dict[str, object] = {"kind": "page", "total": 5, "page": 3}
    if peak is not None:
        document["vm_peak"] = peak
    (directory / heartbeat.JOURNAL_NAME).write_text(json.dumps(document))


# --- item 1: the cgroup bounds the elevated child; only a clear fault settles ------------


@pytest.mark.parametrize(
    ("v2", "v1", "expected"),
    [
        ("805306368", None, CGROUP),
        ("max", "805306368", None),  # v2 present and unlimited: no limit to compare with
        (None, "805306368", CGROUP),  # cgroup v1
        (None, str(1 << 62), None),  # v1's "unlimited"
        ("junk", None, None),
        (None, None, None),
    ],
)
def test_the_cgroup_limit_is_read_from_v2_then_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, v2: str | None, v1: str | None, expected: int
) -> None:
    _cgroup(monkeypatch, tmp_path, v2, v1)
    assert cgroup_memory_limit() == expected


@pytest.mark.parametrize(
    ("outcome", "returncode", "peak", "limit", "reason"),
    [
        ("extractor_error", -signal.SIGSEGV, 100 * MIB, "805306368", "page_crashed"),
        # Corrective 5: an abort, an illegal instruction or a trap is memory's
        # (a C++ `bad_alloc`, pdfium's out-of-memory terminate), whatever the peak.
        ("extractor_error", -signal.SIGABRT, 100 * MIB, "805306368", HELD_MEMORY),
        ("extractor_error", -signal.SIGILL, 100 * MIB, "805306368", HELD_MEMORY),
        ("extractor_error", -signal.SIGTRAP, 100 * MIB, "805306368", HELD_MEMORY),
        ("extractor_error", -signal.SIGFPE, 100 * MIB, "805306368", "page_crashed"),
        ("extractor_error", -signal.SIGBUS, 383 * MIB, "805306368", "page_crashed"),
        # At half the container's memory or more: a failed allocation, held.
        ("extractor_error", -signal.SIGABRT, 384 * MIB, "805306368", HELD_MEMORY),
        ("extractor_error", -signal.SIGSEGV, 700 * MIB, "805306368", HELD_MEMORY),
        # No readable limit, no peak, no fault signal, or an unknown exit: held.
        ("extractor_error", -signal.SIGSEGV, 100 * MIB, None, HELD_MEMORY),
        ("extractor_error", -signal.SIGSEGV, 100 * MIB, "max", HELD_MEMORY),
        ("extractor_error", -signal.SIGSEGV, None, "805306368", HELD_MEMORY),
        ("extractor_error", 1, 100 * MIB, "805306368", HELD_MEMORY),
        ("extractor_error", None, 100 * MIB, "805306368", HELD_MEMORY),
        # The cgroup's OOM kill or a `MemoryError` in the elevated child.
        ("resource_limit", -signal.SIGKILL, 100 * MIB, "805306368", HELD_MEMORY),
        ("resource_limit", 3, 100 * MIB, "805306368", HELD_MEMORY),
    ],
)
def test_an_elevated_crash_settles_only_as_a_fault_well_under_the_cgroup_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    returncode: int | None,
    peak: int | None,
    limit: str | None,
    reason: str,
) -> None:
    _cgroup(monkeypatch, tmp_path, limit, None)
    directory = tmp_path / "doc"
    _page_journal(directory, peak)
    result = _journal(
        directory, DEFAULTS, (2, 5), None, outcome, 0, elevated=True, returncode=returncode
    )
    assert result is not None and result.reason == reason
    held = ("page_crash_elevated_held_memory", 1) in result.ocr_events
    assert held is (reason == HELD_MEMORY)


def test_a_normal_childs_fault_is_still_a_strike(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cgroup(monkeypatch, tmp_path, None, None)  # unreadable: matters only when elevated
    directory = tmp_path / "doc"
    _page_journal(directory, 700 * MIB)
    result = _journal(
        directory, DEFAULTS, (2, 5), None, "extractor_error", 2048 * MIB, returncode=-11
    )
    assert result is not None and result.reason == "page_crashed"
    assert ("page_crash_elevated_held_memory", 1) not in result.ocr_events


def _isolated(tmp_path: Path) -> IsolatedExtractors:
    scratch = ProtectedScratch(tmp_path / "iso")
    scratch.prepare()
    return IsolatedExtractors(
        ocr=TesseractOcr("tesseract-absent-in-this-test"),
        tesseract="tesseract",
        ocr_timeout_seconds=10.0,
        scratch=scratch,
        child=ChildLimits(seconds=120.0, memory_bytes=2048 * MIB),
    )


@pytest.mark.parametrize(
    ("elevated", "returncode", "outcome", "reason", "memory"),
    [
        (True, -signal.SIGSEGV, "extractor_error", "page_crashed", 0),
        (True, -signal.SIGKILL, "resource_limit", HELD_MEMORY, 0),
        (True, 1, "extractor_error", HELD_MEMORY, 0),
        (False, 1, "extractor_error", "page_crashed", 2048 * MIB),
    ],
)
def test_the_childs_exit_and_limit_reach_the_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    elevated: bool,
    returncode: int,
    outcome: str,
    reason: str,
    memory: int,
) -> None:
    _cgroup(monkeypatch, tmp_path, "805306368", None)
    extractors = _isolated(tmp_path)
    seen: list[int] = []

    def spawn(request: bytes) -> str:
        document = json.loads(request)
        seen.append(document["memory_bytes"])
        _page_journal(Path(document["scratch"]), 50 * MIB)
        extractors._exit = returncode
        return outcome

    monkeypatch.setattr(extractors, "_spawn", spawn)
    source = tmp_path / "scan.pdf"
    source.write_bytes(scanned_pdf(WIDTHS[:5]))
    result = extractors.extract(
        source, "pdf", DEFAULTS, PassAllowance(10, 10), None, (3, 3), elevated=elevated
    )
    assert (result.status, result.reason) == (JobStatus.PARTIAL, reason)
    assert seen == [memory]  # the elevated child: no `RLIMIT_AS` by default


def test_the_watchdog_records_the_childs_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extractors = _isolated(tmp_path)
    monkeypatch.setattr(
        isolated, "_BOOT", "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"
    )
    assert extractors._spawn(b"{}") == "extractor_error"
    assert extractors._exit == -signal.SIGSEGV


def test_every_child_asks_the_oom_killer_to_take_it_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adjust = tmp_path / "oom_score_adj"
    adjust.write_text("0")
    monkeypatch.setattr(child, "_OOM_SCORE_ADJ", str(adjust))
    monkeypatch.setattr(sys, "platform", "linux")
    child._oom_first()
    assert adjust.read_text() == "1000"
    # Refused or absent: ignored, the child goes on.
    monkeypatch.setattr(child, "_OOM_SCORE_ADJ", str(tmp_path / "absent" / "oom_score_adj"))
    child._oom_first()
    # Elsewhere nothing is written.
    adjust.write_text("0")
    monkeypatch.setattr(child, "_OOM_SCORE_ADJ", str(adjust))
    monkeypatch.setattr(sys, "platform", "darwin")
    child._oom_first()
    assert adjust.read_text() == "0"


def test_the_child_adjusts_its_oom_score_before_it_reads_its_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AdjustedError(Exception):
        pass

    def adjusted() -> None:
        raise AdjustedError

    monkeypatch.setattr(child, "_die_with_parent", lambda: None)
    monkeypatch.setattr(child, "_oom_first", adjusted)
    with pytest.raises(AdjustedError):
        child.main()


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    reader, writer = os.pipe()
    directory = tmp_path / "doc"
    directory.mkdir()
    status = tmp_path / "status"
    status.write_text("VmPeak:\t  1000 kB\n")
    monkeypatch.setattr(heartbeat, "_STATUS", status)
    beat = heartbeat.Heartbeat(writer, directory)
    heartbeat.install(beat)
    try:
        yield beat, directory, status
    finally:
        heartbeat.install(None)
        os.close(reader)
        os.close(writer)


def test_measure_journals_the_page_again_with_its_new_peak(installed: Any) -> None:  # noqa: ANN401
    _beat, directory, status = installed
    journal = directory / heartbeat.JOURNAL_NAME
    heartbeat.total(5)
    heartbeat.stage(3)
    assert json.loads(journal.read_text())["vm_peak"] == 1000 * 1024
    status.write_text("VmPeak:\t  9000 kB\n")  # the render's allocation
    heartbeat.measure()
    assert json.loads(journal.read_text()) == {
        "kind": "page",
        "total": 5,
        "page": 3,
        "vm_peak": 9000 * 1024,
    }
    # Inside a recognition the region journal stands.
    heartbeat.before(PageProgress(page=3))
    region = journal.read_text()
    heartbeat.measure()
    assert journal.read_text() == region


def test_a_render_and_a_decode_each_journal_their_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measured: list[bool] = []
    monkeypatch.setattr(heartbeat, "measure", lambda: measured.append(True))
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path = tmp_path / "s" / "capture-scan.pdf"
    path.write_bytes(scanned_pdf(WIDTHS[:2]))
    result = pdf_module.extract_pdf(
        path,
        DEFAULTS,
        PassAllowance(pages=10, ocr_pages=10),
        PageOcr(FakeMonotonic()),
        scratch,
        None,
        (1, 2),
    )
    assert result.status is JobStatus.STAGED
    assert len(measured) == 2  # one render a page
    measured.clear()
    sheet = tmp_path / "sheet.png"
    _sheet("L", (700, 400), 255, 0).save(sheet)
    image, _ocr = _extract(sheet, TILED, tmp_path / "img")
    assert image.status is JobStatus.STAGED
    assert len(measured) == 1  # one decode


# --- item 2: a page held for memory is visible ------------------------------------------


def _starved(window: tuple[int, int]) -> ExtractionResult:
    return ExtractionResult(
        JobStatus.PARTIAL,
        HELD_MEMORY,
        total_units=3,
        retry=True,
        done_through=window[0] - 1,
        progress=PageProgress(page=2),
        ocr_events=(("page_crash_elevated_held_memory", 1),),
    )


def test_a_page_that_never_fits_is_held_and_shown_as_held_memory(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made: list[_OnPage] = []

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        made.append(_OnPage(native, 2, _starved))
        return made[-1]

    passes.wrap = wrap
    for _ in range(5):
        counts = passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        assert (row["status"], row["reason"], row["failures"]) == ("partial", "pages_pending", 0)
        assert "pages 2: pending" in row["gaps"] and "pages 2: held_memory" in row["gaps"]
        assert counts["pages_held_memory"] == 1
        assert counts["page_render_failed_settled"] == 0
        passes.now = row["next_attempt_at"] or passes.now
    assert counts["page_crash_elevated_held_memory"] == 1
    status = passes.service(**ONE_PAGE).status(PRINCIPAL)
    assert status["held_memory_pages"] == 1


def test_only_pages_held_for_memory_are_listed_as_such() -> None:
    from my_pa.domain.project_documents.extraction import ExtractionLimits, PageCheckpoint, Unit

    def page(number: int) -> PageCheckpoint:
        unit = Unit(f"page {number}", f"page {number} text", "pdf_text", None)
        return PageCheckpoint(number, number, 5, (unit,), 1, 0)

    result = assemble(
        [page(1), page(3), page(5)],
        total=5,
        limits=ExtractionLimits(),
        holes=(2, 4),
        memory=(4,),
    )
    assert "pages 2, 4: pending" in result.gaps
    assert "pages 4: held_memory" in result.gaps
    counted = resumable_counts([ResumableDocument((), ((1, 1),), 5, (2, 4), (4,))])
    assert counted["held_memory_pages"] == 1


# --- item 5: a fresh PDF is reopened in an elevated child before it is malformed ------------


def _unopenable(window: tuple[int, int]) -> ExtractionResult:
    return ExtractionResult(JobStatus.FAILED, "malformed")


def test_a_fresh_pdf_is_reopened_elevated_before_it_is_malformed(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made: list[_OnPage] = []

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        made.append(_OnPage(native, 1, _unopenable))
        return made[-1]

    passes.wrap = wrap
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("deferred", "pdf_open_failed")
    assert made[-1].elevated == []
    passes.now = row["next_attempt_at"]
    counts = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert made[-1].elevated == [(1, 1)]
    assert counts["pdf_open_elevated_retry"] == 1
    assert (row["status"], row["reason"]) == ("failed", "malformed")


def test_a_resource_death_in_the_elevated_reopen_is_never_malformed(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))

    def outcome(window: tuple[int, int]) -> ExtractionResult:
        return ExtractionResult(JobStatus.FAILED, "malformed")

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        wrapper = _OnPage(native, 1, outcome)
        original = wrapper.extract

        def extract(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("elevated"):
                wrapper.elevated.append(args[5])
                return ExtractionResult(JobStatus.DEFERRED, "resource_limit")
            return original(*args, **kwargs)

        wrapper.extract = extract  # type: ignore[method-assign]
        return wrapper

    passes.wrap = wrap
    reasons = []
    for _ in range(4):
        passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        reasons.append(row["reason"])
        assert row["status"] == "deferred" and row["failures"] == 0
        passes.now = row["next_attempt_at"]
    assert reasons == ["pdf_open_failed", "resource_limit", "pdf_open_failed", "resource_limit"]

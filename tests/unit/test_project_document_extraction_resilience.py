"""WP-PDI-20d corrective 3: limits never settle a page, teardown never strikes one.

A page that crashed twice is retried alone with an elevated memory limit before
it may be settled; a crash at its address-space limit, or any limit in the
elevated child, holds it. A death after the window's pages are done
(`kind: done`) strikes no page. A PDF that cannot be opened is no verdict on
pages already read, and a fresh one is judged `malformed` only on a repeat. A
held page's placeholder is never counted or published as content. A job whose
lease keeps running out goes last. Synthetic documents only.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from my_pa.domain.project_documents.content_writer import StagedExtraction, StagedText
from my_pa.domain.project_documents.content_writer import (
    without_placeholders as drop_placeholders,
)
from my_pa.domain.project_documents.extraction import (
    LEASE_SUSPECTED,
    PAGE_PENDING_METHOD,
    Candidate,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PageCheckpoint,
    PassAllowance,
    Unit,
    assemble,
    schedule,
    stage,
)
from my_pa.infrastructure.document_extraction import heartbeat, isolated
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction.isolated import (
    ChildLimits,
    IsolatedExtractors,
    _journal,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from tests.unit.test_project_document_page_holds import _crash, _locators, _OnPage
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    NOW,
    WIDTHS,
    FakeMonotonic,
    PageOcr,
    Passes,
    scanned_pdf,
)

ONE_PAGE: dict[str, Any] = {"max_seconds": 100.0, "checkpoint_pages": 1}
LIMIT = 2048 * 1024 * 1024


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


def _wrap(passes: Passes, page: int, outcome: Any) -> list[_OnPage]:  # noqa: ANN401
    made: list[_OnPage] = []

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        made.append(_OnPage(native, page, outcome))
        return made[-1]

    passes.wrap = wrap
    return made


# --- item 2: the elevated retry before a page is settled ---------------------------------


def test_a_limit_in_the_elevated_child_holds_the_page_and_never_settles_it(
    passes: Passes,
) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    crash = _crash(2, 3)
    made: list[_OnPage] = []

    def limited(native: Any) -> _OnPage:  # noqa: ANN401
        wrapper = _OnPage(native, 2, crash)
        original = wrapper.extract

        def extract(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("elevated"):
                wrapper.elevated.append(args[5])
                # The elevated child killed by a resource signal (the cgroup's OOM
                # kill) while on the page: `work_stalled`, like `resource_limit`.
                result = crash(args[5])
                return ExtractionResult(
                    JobStatus.PARTIAL,
                    "work_stalled",
                    total_units=3,
                    retry=True,
                    done_through=result.done_through,
                    progress=result.progress,
                )
            return original(*args, **kwargs)

        wrapper.extract = extract  # type: ignore[method-assign]
        made.append(wrapper)
        return wrapper

    passes.wrap = limited
    for _ in range(6):
        counts = passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        assert counts["page_render_failed_settled"] == 0
        assert (row["status"], row["reason"], row["failures"]) == ("partial", "pages_pending", 0)
        passes.now = row["next_attempt_at"] or passes.now
    assert any(wrapper.elevated for wrapper in made)
    assert row["passages"][1][1] == "[page 2: not yet extracted]"
    assert _locators(passes, key) == ["page 1", "page 2", "page 3"]


def test_an_elevated_child_dying_without_a_journal_keeps_the_page_held(
    passes: Passes,
) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    crash = _crash(2, 3)

    def limited(native: Any) -> _OnPage:  # noqa: ANN401
        wrapper = _OnPage(native, 2, crash)
        original = wrapper.extract

        def extract(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("elevated"):
                return ExtractionResult(JobStatus.DEFERRED, "resource_limit")
            return original(*args, **kwargs)

        wrapper.extract = extract  # type: ignore[method-assign]
        return wrapper

    passes.wrap = limited
    for _ in range(4):
        counts = passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        assert counts["page_render_failed_settled"] == 0
        assert (row["status"], row["failures"]) == ("partial", 0)
        passes.now = row["next_attempt_at"] or passes.now
    assert sorted(passes.store.saved[key]) == [1, 2, 3]


def _page_journal(directory: Path, **extra: Any) -> None:  # noqa: ANN401
    directory.mkdir(exist_ok=True)
    document = {"kind": "page", "total": 5, "page": 3, **extra}
    (directory / heartbeat.JOURNAL_NAME).write_text(json.dumps(document))


@pytest.mark.parametrize(
    ("peak", "limit", "reason", "suspected"),
    [
        (int(0.95 * LIMIT), LIMIT, "held_memory", True),
        (int(0.90 * LIMIT) + 1, LIMIT, "held_memory", True),
        (int(0.80 * LIMIT), LIMIT, "page_crashed", False),
        (int(0.95 * LIMIT), None, "page_crashed", False),
        (None, LIMIT, "page_crashed", False),
    ],
)
def test_a_crash_at_the_address_space_limit_is_a_limit_not_a_strike(
    tmp_path: Path, peak: int | None, limit: int | None, reason: str, suspected: bool
) -> None:
    directory = tmp_path / "doc"
    _page_journal(directory, **({} if peak is None else {"vm_peak": peak}))
    result = _journal(directory, DEFAULTS, (2, 5), None, "extractor_error", limit)
    assert result is not None and result.reason == reason
    assert (("page_crash_resource_suspected", 1) in result.ocr_events) is suspected


def test_the_elevated_limit_is_unset_by_default_or_as_configured() -> None:
    limits = ChildLimits(memory_bytes=LIMIT)
    assert limits.memory_for(elevated=False) == LIMIT
    assert limits.memory_for(elevated=True) == 0  # corrective 4: the cgroup bounds it
    configured = ChildLimits(memory_bytes=LIMIT, elevated_memory_bytes=3 * LIMIT)
    assert configured.memory_for(elevated=True) == 3 * LIMIT


def test_an_unset_elevated_limit_sets_no_address_space_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import resource

    from my_pa.infrastructure.document_extraction import child

    set_: list[str] = []

    def setrlimit(limit: int, values: tuple[int, int]) -> None:
        set_.append(next(n for n in dir(resource) if getattr(resource, n) == limit))

    monkeypatch.setattr(resource, "setrlimit", setrlimit)
    child._limit(0, 100, 1000)
    assert "RLIMIT_AS" not in set_ and "RLIMIT_CPU" in set_
    set_.clear()
    child._limit(LIMIT, 100, 1000)
    assert "RLIMIT_AS" in set_


def test_the_elevated_setting_is_validated_and_reaches_the_child() -> None:
    from pydantic import ValidationError

    from my_pa.bootstrap.project_document_extraction import child_limits
    from my_pa.bootstrap.settings import Settings

    database = "postgresql+psycopg://user@db.invalid/my_pa"
    limits = child_limits(Settings(database_url=database))
    assert limits.memory_for(elevated=True) == 0  # corrective 4: unset by default
    with pytest.raises(ValidationError, match="ELEVATED_MEMORY_MB must be 0"):
        Settings(database_url=database, pdi_extraction_elevated_memory_mb=1024)
    set_ = child_limits(Settings(database_url=database, pdi_extraction_elevated_memory_mb=4096))
    assert set_.memory_for(elevated=True) == 4096 * 1024 * 1024


def test_the_elevated_retry_and_the_suspicion_are_counted_by_name(passes: Passes) -> None:
    passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))

    def outcome(window: tuple[int, int]) -> ExtractionResult:
        return ExtractionResult(
            JobStatus.PARTIAL,
            "work_stalled",
            total_units=2,
            retry=True,
            done_through=window[0] - 1,
            progress=_crash(1, 2)(window).progress,
            ocr_events=(("page_crash_resource_suspected", 1),),
        )

    _wrap(passes, 1, outcome)
    counts = passes.run(**ONE_PAGE)
    assert counts["page_crash_resource_suspected"] == 1


def test_vm_peak_is_read_from_proc_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmPeak:\t  204800 kB\nVmSize:\t 1024 kB\n")
    monkeypatch.setattr(heartbeat, "_STATUS", status)
    assert heartbeat.vm_peak_bytes() == 204800 * 1024
    monkeypatch.setattr(heartbeat, "_STATUS", tmp_path / "absent")
    assert heartbeat.vm_peak_bytes() is None


# --- item 3: a death after the window's pages strikes no page ---------------------------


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
        yield beat, directory
    finally:
        heartbeat.install(None)
        os.close(reader)
        os.close(writer)


def test_a_window_journals_done_and_closes_the_document_only_at_teardown(
    installed: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    beat, directory = installed
    stages: list[dict[str, Any]] = []
    real_stage = beat.stage

    def stage_and_look(page: int) -> None:
        real_stage(page)
        stages.append(json.loads((directory / heartbeat.JOURNAL_NAME).read_text()))

    monkeypatch.setattr(beat, "stage", stage_and_look)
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
    assert all(s["vm_peak"] == 1000 * 1024 for s in stages if s["kind"] == "page")
    journal = json.loads((directory / heartbeat.JOURNAL_NAME).read_text())
    assert journal["kind"] == "done"
    assert len(beat.teardowns) == 1  # the document's close, not yet run
    heartbeat.teardown()
    assert beat.teardowns == []


def test_outside_a_child_the_document_is_closed_at_once() -> None:
    closed: list[bool] = []
    heartbeat.release(lambda: closed.append(True))
    assert closed == [True]


def _isolated(tmp_path: Path) -> IsolatedExtractors:
    scratch = ProtectedScratch(tmp_path / "iso")
    scratch.prepare()
    return IsolatedExtractors(
        ocr=TesseractOcr("tesseract-absent-in-this-test"),
        tesseract="tesseract",
        ocr_timeout_seconds=10.0,
        scratch=scratch,
        child=ChildLimits(seconds=120.0),
    )


def _died_after_done(write_result: bool) -> Any:  # noqa: ANN401
    def spawn(request: bytes) -> str:
        document = json.loads(request)
        scratch = Path(document["scratch"])
        (scratch / heartbeat.JOURNAL_NAME).write_text(json.dumps({"kind": "done", "total": 2}))
        if write_result:
            Path(document["result"]).write_text(
                json.dumps(
                    {
                        "status": "staged",
                        "reason": None,
                        "units": [["page 1", "SYNTHETIC", "pdf_text", None]],
                        "gaps": [],
                        "total_units": 2,
                        "inspected_units": 2,
                        "pages": 2,
                        "ocr_pages": 0,
                        "retry": False,
                        "done_through": 2,
                        "ocr_events": [],
                        "progress": None,
                        "used_pages": 2,
                        "used_ocr_pages": 0,
                    }
                )
            )
        return "extractor_error"  # an abort in teardown

    return spawn


@pytest.mark.parametrize("write_result", [True, False])
def test_a_death_after_the_pages_are_done_strikes_no_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_result: bool
) -> None:
    extractors = _isolated(tmp_path)
    monkeypatch.setattr(extractors, "_spawn", _died_after_done(write_result))
    source = tmp_path / "scan.pdf"
    source.write_bytes(scanned_pdf(WIDTHS[:2]))
    result = extractors.extract(source, "pdf", DEFAULTS, PassAllowance(10, 10), None, (1, 2))
    assert ("child_teardown_crashed", 1) in result.ocr_events
    assert result.reason != "page_crashed"
    if write_result:
        assert (result.status, result.done_through) == (JobStatus.STAGED, 2)
    else:
        assert (result.status, result.reason) == (JobStatus.DEFERRED, isolated.TEARDOWN_CRASHED)


def test_a_teardown_rerun_is_never_a_counted_failure(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))

    def outcome(window: tuple[int, int]) -> ExtractionResult:
        return ExtractionResult(
            JobStatus.DEFERRED,
            isolated.TEARDOWN_CRASHED,
            retry=True,
            ocr_events=(("child_teardown_crashed", 1),),
        )

    _wrap(passes, 1, outcome)
    counts = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["failures"]) == ("deferred", 0)
    assert counts["child_teardown_crashed"] == 1


# --- item 4: an open failure is no verdict on pages already read --------------------------


def _unopenable(window: tuple[int, int]) -> ExtractionResult:
    return ExtractionResult(JobStatus.FAILED, "malformed")


def test_an_open_failure_after_pages_settled_only_defers(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    _wrap(passes, 2, _unopenable)  # page 1 settles; every window from page 2 cannot open
    for _ in range(6):
        passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        assert (row["status"], row["reason"], row["failures"]) == (
            "deferred",
            "resource_limit",
            0,
        )
        assert sorted(passes.store.saved[key]) == [1]
        passes.now = row["next_attempt_at"]


def test_a_fresh_pdf_is_judged_malformed_only_on_a_repeat(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    _wrap(passes, 1, _unopenable)
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["failures"]) == ("deferred", "pdf_open_failed", 0)
    passes.now = row["next_attempt_at"]
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("failed", "malformed")


# --- item 5: a placeholder is never content ---------------------------------------------


def _placeholder(page: int) -> Unit:
    return Unit(f"page {page}", f"[page {page}: not yet extracted]", PAGE_PENDING_METHOD, None)


def test_placeholders_never_count_against_the_passage_limit() -> None:
    limits = ExtractionLimits(max_passages=2)
    result = ExtractionResult(
        JobStatus.PARTIAL,
        "pages_pending",
        units=(
            Unit("page 1", "first page text", "pdf_text", None),
            _placeholder(2),
            _placeholder(3),
            Unit("page 4", "fourth page text", "pdf_text", None),
        ),
    )
    staged = stage(result, limits)
    assert not staged.truncated
    assert [p.locator for p in staged.passages] == ["page 1", "page 2", "page 3", "page 4"]
    assert staged.chars == len("first page text") + len("fourth page text")


def _staged(*passages: StagedText, gaps: tuple[str, ...] = ()) -> StagedExtraction:
    return StagedExtraction(
        extractor_id="pdf",
        profile="pdi-pdf-v1",
        engine_version=None,
        coverage="partial",
        inspected_units=3,
        total_units=4,
        gaps=gaps,
        truncated=False,
        passages=passages,
    )


def test_the_content_writer_drops_placeholders_and_lists_their_pages_pending() -> None:
    text = StagedText("page 1", "SYNTHETIC", "pdf_text", "complete_for_profile", False)
    marker = StagedText(
        "page 2", "[page 2: not yet extracted]", PAGE_PENDING_METHOD, "partial", False
    )
    kept = drop_placeholders(_staged(text, marker))
    assert kept.passages == (text,)
    assert kept.gaps == ("pages 2: pending",)
    already = drop_placeholders(_staged(text, marker, gaps=("pages 2: pending",)))
    assert already.gaps == ("pages 2: pending",)
    assert drop_placeholders(_staged(text)) == _staged(text)


# --- item 1: a job whose lease keeps running out goes last -------------------------------


def _candidate(path: str, expiries: int) -> Candidate:
    return Candidate(
        project_id="prj_synthetic0001",
        sha256=path * 64,
        extractor_id="pdf",
        extractor_version="pdi-pdf-v1",
        size=10,
        status=JobStatus.ELIGIBLE,
        reason=None,
        drive_id="drv_synthetic",
        path=path,
        version="v",
        workspace_id="work",
        verified=True,
        fresh=True,
        seen_at=NOW,
        lease_expiries=expiries,
    )


def test_a_job_suspected_of_killing_the_pass_is_scheduled_after_every_other() -> None:
    suspect = _candidate("a", LEASE_SUSPECTED)
    once = _candidate("b", LEASE_SUSPECTED - 1)
    resumable = replace(_candidate("c", 0), has_content=True)
    ordered = schedule([suspect, once, resumable])
    assert ordered[-1] is suspect
    assert ordered[0] is once


def test_a_placeholder_never_fills_the_documents_passage_limit() -> None:
    def page(number: int) -> PageCheckpoint:
        unit = Unit(f"page {number}", f"page {number} text", "pdf_text", None)
        return PageCheckpoint(number, number, 4, (unit,), 1, 0)

    result = assemble(
        [page(1), page(3)], total=4, limits=ExtractionLimits(max_passages=3), holes=(2,)
    )
    assert "pages 4: pending" in result.gaps
    assert not any("document_limit" in gap for gap in result.gaps)

"""WP-PDI-20d corrective 2: one page never costs a document its other pages.

A child that dies on a page (`page_crashed`) strikes that page; a repeat in a
later child settles it alone (`page_render_failed`). A page held for a later
attempt is stepped over: the pages after it are read and staged, the held page
marked in the text, and it is retried on its own with a backoff by attempts in
a row that read nothing more. A counted failure that exhausts a job holding
settled pages stages them `partial` and keeps its checkpoints. Synthetic
documents only.
"""

from __future__ import annotations

import signal
import stat
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from my_pa.domain.project_documents.extraction import (
    BACKOFF_BASE,
    LIMIT_DEFERRALS,
    MAX_FAILURES,
    ExtractionResult,
    JobStatus,
    PageProgress,
    ResumableDocument,
    due,
    pending_of,
)
from my_pa.infrastructure.document_extraction import raster
from my_pa.infrastructure.document_extraction.tesseract import OcrFailedError, TesseractOcr
from tests.unit.test_project_document_resumable_extraction import (
    NOW,
    WIDTHS,
    Passes,
    scanned_pdf,
)

ONE_PAGE: dict[str, Any] = {"max_seconds": 100.0, "checkpoint_pages": 1}


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


class _OnPage:
    """Wraps the real extractors; a window covering `page` gets `outcome` instead."""

    def __init__(self, native: Any, page: int, outcome: Any) -> None:  # noqa: ANN401
        self.native, self.page, self.outcome = native, page, outcome
        self.windows: list[tuple[int, int] | None] = []
        self.elevated: list[tuple[int, int] | None] = []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self.native, name)

    def extract(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        window = args[5] if len(args) > 5 else kwargs.get("window")
        self.windows.append(window)
        if kwargs.get("elevated"):
            self.elevated.append(window)
        if window is not None and window[0] <= self.page <= window[1]:
            found = self.outcome(window)
            if found is not None:
                return found
        return self.native.extract(*args, **kwargs)


def _crash(page: int, total: int) -> Any:  # noqa: ANN401
    """As `isolated._journal` reports a child dead on `page` outside any recognition."""

    def outcome(window: tuple[int, int]) -> ExtractionResult:
        return ExtractionResult(
            JobStatus.PARTIAL,
            "page_crashed",
            total_units=total,
            retry=True,
            done_through=window[0] - 1,
            progress=PageProgress(page=page),
        )

    return outcome


def _wrap(passes: Passes, page: int, outcome: Any) -> list[_OnPage]:  # noqa: ANN401
    made: list[_OnPage] = []

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        made.append(_OnPage(native, page, outcome))
        return made[-1]

    passes.wrap = wrap
    return made


def _locators(passes: Passes, key: Any) -> list[str]:  # noqa: ANN401
    return [locator for locator, _ in passes.store.rows[key]["passages"]]


# --- item 1: a page a child dies on --------------------------------------------------------


def test_a_page_crashing_in_two_children_is_settled_alone_and_the_rest_staged(
    passes: Passes,
) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made = _wrap(passes, 2, _crash(2, 3))
    first = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    # Page 2 is struck and held; pages 1 and 3 are read and staged around it.
    assert (first["page_crashed"], first["page_render_failed_strike"]) == (1, 1)
    assert first["page_render_failed_settled"] == 0
    assert (row["status"], row["reason"], row["failures"]) == ("partial", "pages_pending", 0)
    assert _locators(passes, key) == ["page 1", "page 2", "page 3"]
    assert row["passages"][1][1] == "[page 2: not yet extracted]"
    assert sorted(passes.store.saved[key]) == [1, 2, 3]  # page 2: its progress row
    passes.now = row["next_attempt_at"]
    second = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    # Its second crash (a normal child) holds it and retries it at once, alone, with
    # the elevated memory limit; only that crash settles it (corrective 3).
    assert made[-1].windows == [(2, 2), (2, 2)]
    assert made[-1].elevated == [(2, 2)]
    assert second["page_crash_elevated_retry"] == 1
    assert (second["page_render_failed_strike"], second["page_render_failed_settled"]) == (2, 1)
    assert second["page_crash_elevated_settled"] == 1
    assert row["status"] == "partial" and row["failures"] == 0
    assert row["gaps"] == ["pages 2: page_render_failed"]
    assert _locators(passes, key) == ["page 1", "page 3"]


def test_a_crash_is_never_a_counted_failure_however_often(passes: Passes) -> None:
    """Every window that reaches page 2 dies: never `failed`, nothing settled dropped."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:4]))
    _wrap(passes, 2, _crash(2, 4))
    for _ in range(MAX_FAILURES + 2):
        passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        assert row["failures"] == 0 and row["status"] == "partial"
        if row["reason"] == "pages_pending":  # resuming: every settled page kept
            assert {1, 3, 4} <= set(passes.store.saved[key])
        passes.now = row["next_attempt_at"] or passes.now
    assert _locators(passes, key) == ["page 1", "page 3", "page 4"]


def _failing(how: str) -> Any:  # noqa: ANN401
    def outcome(window: tuple[int, int]) -> ExtractionResult:
        if how == "raised":
            raise RuntimeError("synthetic")
        return ExtractionResult(JobStatus.DEFERRED, "extractor_error")

    return outcome


@pytest.mark.parametrize("how", ["deferred", "raised"])
def test_exhausted_retries_stage_the_settled_pages_and_keep_them(passes: Passes, how: str) -> None:
    """Page 3 fails without a journal every time: pages 1-2 are staged, never dropped."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:4]))
    _wrap(passes, 3, _failing(how))
    for attempt in range(1, MAX_FAILURES + 1):
        passes.run(**ONE_PAGE)
        row = passes.store.rows[key]
        assert row["failures"] == attempt, attempt  # the first attempt's saves reset it to 0
        passes.now = row["next_attempt_at"] or passes.now
        if attempt < MAX_FAILURES:
            assert row["status"] == "deferred"
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["next_attempt_at"]) == (
        "partial",
        "retries_exhausted",
        None,
    )
    assert _locators(passes, key)[:2] == ["page 1", "page 2"]
    assert sorted(passes.store.saved[key]) == [1, 2]  # kept


def test_a_save_of_progress_resets_the_counted_failures(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made = _wrap(passes, 1, _failing("deferred"))
    for _ in range(MAX_FAILURES - 1):
        passes.run(**ONE_PAGE)
        passes.now = passes.store.rows[key]["next_attempt_at"]
    assert passes.store.rows[key]["failures"] == MAX_FAILURES - 1
    made.clear()
    passes.wrap = None
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["failures"]) == ("staged", 0)


# --- item 3: a held page is stepped over and retried on its own ---------------------------


def _stall(page: int, times: list[int]) -> Any:  # noqa: ANN401
    """`work_stalled` on `page` the first `times[0]` attempts, then the real extraction."""

    def outcome(window: tuple[int, int]) -> ExtractionResult | None:
        if times[0] <= 0:
            return None
        times[0] -= 1
        return ExtractionResult(
            JobStatus.PARTIAL,
            "work_stalled",
            total_units=4,
            retry=True,
            done_through=window[0] - 1,
            progress=PageProgress(page=page),
        )

    return outcome


def test_a_held_pages_backoff_counts_its_idle_attempts_not_the_jobs(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:4]))
    times = [2]
    made = _wrap(passes, 2, _stall(2, times))
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    # Pages 1, 3 and 4 settled around page 2; due when page 2 is (one idle attempt).
    assert _locators(passes, key) == ["page 1", "page 2", "page 3", "page 4"]
    assert row["gaps"] == ["pages 2: pending"]
    assert row["next_attempt_at"] == passes.now + BACKOFF_BASE
    # A mature job (many attempts) is not pushed out by its lifetime attempts.
    row["attempts"] = 40
    passes.now = row["next_attempt_at"]
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert made[-1].windows == [(2, 2)]  # only the held page, on its own
    assert row["next_attempt_at"] == passes.now + 2 * BACKOFF_BASE  # two idle attempts
    passes.now = row["next_attempt_at"]
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["gaps"]) == ("staged", [])
    assert _locators(passes, key) == ["page 1", "page 2", "page 3", "page 4"]


def test_a_held_page_is_not_retried_before_it_is_due(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made = _wrap(passes, 2, _stall(2, [5]))
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    passes.now = row["next_attempt_at"] - timedelta(seconds=1)
    passes.run(**ONE_PAGE)
    assert made[-1].windows == []  # not due: never claimed again


# --- the domain -----------------------------------------------------------------------------


def test_pending_counts_a_held_page_and_the_pages_after_it_as_settled_around_it() -> None:
    document = ResumableDocument(gaps=(), ranges=((1, 1), (3, 5)), total_pages=6)
    assert pending_of(document) == 5  # the chain stops at page 2: 2-6
    held = ResumableDocument(gaps=(), ranges=((1, 1), (3, 5)), total_pages=6, held=(2,))
    assert pending_of(held) == 2  # page 2 held and page 6: 3-5 settled past it


def test_a_lease_that_ran_out_is_never_counted() -> None:
    assert "lease_expired" in LIMIT_DEFERRALS


@pytest.mark.parametrize("code", ["ocr_time_limit", "ocr_tile_limit"])
def test_a_settled_job_with_a_limit_gap_reopens_whatever_its_reason(code: str) -> None:
    gaps = (f"pages 3: {code}", "pages 4: ocr_region_failed")
    assert due(
        JobStatus.PARTIAL,
        None,
        "ocr_region_failed",
        now=NOW,
        ocr_available=True,
        gaps=gaps,
    )
    assert not due(
        JobStatus.PARTIAL,
        None,
        "ocr_region_failed",
        now=NOW,
        ocr_available=True,
        gaps=("pages 4: ocr_region_failed",),
    )


# --- item 6: the command-line engine killed by a signal -------------------------------------


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGSEGV, signal.SIGABRT])
def test_a_cli_engine_killed_by_a_signal_is_interrupted_not_an_engine_error(
    tmp_path: Path, sig: signal.Signals
) -> None:
    binary = tmp_path / "tesseract"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "tesseract 5.0.0"; exit 0; fi\n'
        'if [ "$1" = "--list-langs" ]; then echo eng; exit 0; fi\n'
        f"kill -{int(sig)} $$\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    image = tmp_path / "page.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    ocr = TesseractOcr(str(binary), timeout_seconds=30.0)
    with pytest.raises(OcrFailedError) as raised:
        ocr.recognize(image)
    assert raised.value.code == "ocr_interrupted"


def test_an_interrupted_region_is_split_then_held_never_settled() -> None:
    assert "ocr_interrupted" in raster.RECOVERABLE
    assert "ocr_interrupted" not in raster.SETTLE_ON_REPEAT | raster.SETTLE_AT_ONCE


def test_a_child_limit_is_counted_by_its_code(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:2]))

    def outcome(window: tuple[int, int]) -> ExtractionResult:
        return ExtractionResult(
            JobStatus.DEFERRED,
            "extraction_timeout",
            ocr_events=(("child_extraction_timeout", 1),),
        )

    _wrap(passes, 1, outcome)
    counts: Counter[str] = passes.run(**ONE_PAGE)
    assert counts["ocr_child_extraction_timeout"] == 1
    assert passes.store.rows[key]["failures"] == 0


def test_a_failure_after_progress_counts_from_the_reset_not_the_old_count(
    passes: Passes,
) -> None:
    """Failures at `MAX_FAILURES - 1`, then a pass saves pages and fails on a later one:
    the store reset the count, so this is the first failure, not the exhausting one."""
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:4]))
    _wrap(passes, 1, _failing("deferred"))
    for _ in range(MAX_FAILURES - 1):
        passes.run(**ONE_PAGE)
        passes.now = passes.store.rows[key]["next_attempt_at"]
    _wrap(passes, 3, _failing("deferred"))
    passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"], row["failures"]) == ("deferred", "extractor_error", 1)
    assert sorted(passes.store.saved[key]) == [1, 2]

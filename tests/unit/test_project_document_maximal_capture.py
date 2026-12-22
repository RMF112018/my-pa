"""WP-PDI-20e maximal capture: a per-document cap paces passes, it never cuts content.

`max_document_pages`, `max_passages` and `max_document_chars` bound what one
pass reads of one document; the rest is `pending` and read by the next passes,
what is read is staged as it goes, and the final staged result holds
everything. Documents of units (`docx`, `xlsx`, `pptx`, `text`, `eml`) are read
in unit windows and checkpointed by unit ordinals. A job a cap cut before is
reopened once. Synthetic documents only.
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.project_document_extraction import ExtractionSettings
from my_pa.domain.project_documents import extraction as extraction_module
from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    MAX_UNIT_CHARS,
    Candidate,
    ExtractionLimits,
    ExtractionResult,
    JobKey,
    JobStatus,
    NewJob,
    PassAllowance,
    Unit,
    UnitCollector,
    checkpoint_profile,
    reduced_ocr_method,
    stage,
    unit_page,
)
from my_pa.infrastructure.document_extraction import images, isolated, ooxml, textfiles
from tests.unit.test_project_document_extraction import xlsx
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    NOW,
    PRINCIPAL,
    PROJECT,
    WIDTHS,
    Passes,
    _unbounded,
    scanned_pdf,
)


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


# --- the collector: unit windows ----------------------------------------------------------


def _collect(limits: ExtractionLimits, count: int, **window: Any) -> UnitCollector:  # noqa: ANN401
    collector = UnitCollector(limits, **window)
    for number in range(1, count + 1):
        if not collector.add(f"line {number}", f"text {number}", "text_decode"):
            break
    return collector


def test_a_collector_keeps_its_share_and_says_more_is_left() -> None:
    share = _collect(replace(DEFAULTS, max_passages=3), 10, start=1, end=100)
    assert [u.locator for u in share.units] == ["line 1", "line 2", "line 3"]
    assert (share.more, share.done_through) == (True, 3)
    resumed = _collect(replace(DEFAULTS, max_passages=3), 10, start=4, end=100)
    assert [u.locator for u in resumed.units] == ["line 4", "line 5", "line 6"]
    last = _collect(replace(DEFAULTS, max_passages=3), 10, start=10, end=100)
    assert ([u.locator for u in last.units], last.more, last.done_through) == (
        ["line 10"],
        False,
        10,
    )


def test_a_collector_always_keeps_one_unit_and_never_cuts_one() -> None:
    nothing = _collect(replace(DEFAULTS, max_document_chars=0), 3, start=1, end=10)
    assert [u.text for u in nothing.units] == ["text 1"]  # whole, past a share of nothing
    assert nothing.more


def test_a_unit_longer_than_the_unit_bound_is_kept_in_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extraction_module, "MAX_UNIT_CHARS", 4)
    collector = UnitCollector(replace(DEFAULTS, max_passages=2), start=1, end=10)
    assert collector.add("lines 1-1", "abcdefghij", "text_decode") is False
    assert [(u.locator, u.text) for u in collector.units] == [
        ("lines 1-1", "abcd"),
        ("lines 1-1 (part 2)", "efgh"),
    ]
    rest = UnitCollector(replace(DEFAULTS, max_passages=2), start=3, end=10)
    assert rest.add("lines 1-1", "abcdefghij", "text_decode") is True
    assert [(u.locator, u.text) for u in rest.units] == [("lines 1-1 (part 3)", "ij")]
    assert unit_page("page 7 (part 2)") == 7
    assert MAX_UNIT_CHARS == 16 * 1024 * 1024


def test_a_paged_window_collector_never_refuses_inside_a_page() -> None:
    collector = UnitCollector(replace(DEFAULTS, max_passages=1), gate=False)
    assert collector.add("page 1", "one", "ocr") and collector.full
    assert collector.add("page 2", "two", "ocr")  # the window asks `full` before a page


def test_staging_lists_every_gap_or_says_how_many_more() -> None:
    gaps = tuple(f"sheet {n}: unreadable_cell" for n in range(1, 1003))
    staged = stage(ExtractionResult(JobStatus.PARTIAL, "unreadable_cell", gaps=gaps), DEFAULTS)
    assert len(staged.gaps) == 1000 and staged.gaps[-1] == "gaps_truncated: 3 more"
    assert staged.gaps[:999] == gaps[:999]


def test_the_unit_profile_never_depends_on_a_pacing_setting() -> None:
    base = checkpoint_profile(DEFAULTS, "text")
    for paced in (
        replace(DEFAULTS, max_passages=7),
        replace(DEFAULTS, max_document_chars=1000),
        replace(DEFAULTS, max_document_pages=3),
    ):
        assert checkpoint_profile(paced, "text") == base
    assert checkpoint_profile(replace(DEFAULTS, target_passage_chars=99), "text") != base


# --- documents of units, paced over passes -------------------------------------------------


def _text_job(passes: Passes, name: str, data: bytes) -> JobKey:
    passes.add(name, data)
    return (PROJECT, hashlib.sha256(data).hexdigest(), "text", EXTRACTORS["text"].version)


TEXT = "".join(f"synthetic line {n:03d} of the register\n" for n in range(1, 41)).encode()
PACED: dict[str, Any] = {
    "limits": replace(DEFAULTS, max_passages=3, target_passage_chars=60),
}


def test_a_text_document_is_paced_over_passes_and_ends_whole(passes: Passes) -> None:
    key = _text_job(passes, "A/register.txt", TEXT)
    whole = textfiles.extract_text(_write(passes.tmp / "w.txt", TEXT), PACED["limits"])
    assert whole.status is JobStatus.PARTIAL  # one share: the rest is for later passes
    seen: list[int] = []
    for _ in range(20):
        counts = passes.run(**PACED)
        row = passes.store.rows[key]
        seen.append(len(row["passages"]))
        if row["status"] == "staged":
            break
        assert (row["status"], row["reason"]) == ("partial", "pages_pending")
        assert any(gap.startswith("units ") and gap.endswith(": pending") for gap in row["gaps"])
        assert counts["documents_paced"] == 1 and counts["units_paced"] == 3
        assert row["next_attempt_at"] == passes.now  # due again at the next pass
        passes.now = row["next_attempt_at"]
    row = passes.store.rows[key]
    assert row["status"] == "staged" and row["gaps"] == []
    assert seen == sorted(seen) and len(seen) > 3  # what is read is staged as it goes
    text = "\n".join(passage for _locator, passage in row["passages"])
    assert all(f"synthetic line {n:03d}" in text for n in range(1, 41))
    assert passes.store.saved.get(key, {}) == {}  # settled: checkpoints dropped


def test_a_huge_sheet_is_read_to_its_last_row(passes: Passes, tmp_path: Path) -> None:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>row {n} synthetic</t></is></c></row>'
        for n in range(1, 401)
    )
    limits = replace(DEFAULTS, max_passages=2, target_passage_chars=500)
    path = _write(tmp_path / "s.xlsx", xlsx(rows))
    collected: list[Unit] = []
    start = 1
    for _ in range(100):
        result = ooxml.extract_xlsx(path, limits, (start, start + 1))
        collected.extend(result.units)
        if not result.retry:
            break
        assert result.reason == "pages_pending" and result.done_through == start + 1
        start = (result.done_through or 0) + 1
    text = "\n".join(unit.text for unit in collected)
    assert "row 1 synthetic" in text and "row 400 synthetic" in text
    assert len({unit.locator for unit in collected}) == len(collected)


def test_shared_strings_are_bounded_by_the_part_not_by_a_pass_share(tmp_path: Path) -> None:
    shared = [f"shared synthetic string number {n}" for n in range(200)]
    rows = "".join(
        f'<row r="{n + 1}"><c r="A{n + 1}" t="s"><v>{n}</v></c></row>' for n in range(200)
    )
    path = _write(tmp_path / "s.xlsx", xlsx(rows, shared=shared))
    result = ooxml.extract_xlsx(path, replace(DEFAULTS, max_document_chars=1000))
    assert result.status is not JobStatus.FAILED and result.reason != "archive_limits_exceeded"
    assert "shared synthetic string number 0" in result.units[0].text


# --- paged documents, paced over passes ----------------------------------------------------


def test_a_pdf_past_the_page_cap_is_paced_and_ends_whole(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    settings: dict[str, Any] = {
        "limits": replace(DEFAULTS, max_document_pages=2),
        "checkpoint_pages": 2,
        "max_seconds": 100.0,
    }
    counts = passes.run(**settings)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("partial", "pages_pending")
    assert "pages 3-7: pending" in row["gaps"]
    assert not any("page_limit" in gap or "document_limit" in gap for gap in row["gaps"])
    assert (counts["documents_paced"], counts["pages_pending_paced"]) == (1, 5)
    for _ in range(6):
        if passes.store.rows[key]["status"] == "staged":
            break
        passes.now = passes.store.rows[key]["next_attempt_at"]
        passes.run(**settings)
    row = passes.store.rows[key]
    assert (row["status"], row["gaps"]) == ("staged", [])
    assert row["passages"] == _unbounded(passes.tmp, data)


def test_a_pdf_past_the_passage_cap_is_paced_not_cut(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    settings: dict[str, Any] = {"limits": replace(DEFAULTS, max_passages=3), "max_seconds": 100.0}
    counts = passes.run(**settings)
    assert counts["documents_paced"] == 1 and counts["pages_pending_paced"] == 4
    for _ in range(6):
        if passes.store.rows[key]["status"] == "staged":
            break
        passes.now = passes.store.rows[key]["next_attempt_at"]
        passes.run(**settings)
    assert passes.store.rows[key]["passages"] == _unbounded(passes.tmp, data)


def test_a_job_a_cap_cut_is_reopened_and_read_to_the_end(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    passes.store.rows[key].update(
        status="partial",
        reason="ocr_region_failed",
        gaps=["pages 2: ocr_region_failed", "pages 6-7: page_limit"],
        passages=[("page 1", "OLD")],
        inspected_units=1,
        staged_attempt=passes.store.rows[key].get("attempts", 0),
    )
    counts = passes.run(max_seconds=100.0)
    row = passes.store.rows[key]
    assert counts["due"] == 1
    assert (row["status"], row["gaps"]) == ("staged", [])
    assert row["passages"] == _unbounded(passes.tmp, data)


def test_a_resumed_document_takes_only_its_share_of_the_pass_pages() -> None:
    from my_pa.application.project_document_extraction import ProjectDocumentExtraction

    service = ProjectDocumentExtraction.__new__(ProjectDocumentExtraction)
    service._settings = ExtractionSettings(resumable_ocr_share=0.5)  # type: ignore[attr-defined]
    allowance = PassAllowance(pages=101, ocr_pages=10)
    fresh = _candidate(has_content=False)
    assert service._page_share(fresh, allowance) == 101
    resumed = _candidate(has_content=True)
    assert service._page_share(resumed, allowance) == math.ceil(0.5 * 101)


def _candidate(*, has_content: bool) -> Candidate:
    return Candidate(
        project_id=PROJECT,
        sha256="0" * 64,
        extractor_id="pdf",
        extractor_version="pdi-pdf-v1",
        size=1,
        status=JobStatus.PARTIAL,
        reason="pages_pending",
        drive_id="drv",
        path="A/a.pdf",
        version="v1",
        workspace_id="work",
        verified=True,
        fresh=False,
        seen_at=NOW,
        has_content=has_content,
    )


# --- bounds that are not caps ---------------------------------------------------------------


def test_a_child_result_bound_holds_its_share_and_one_whole_unit() -> None:
    bound = isolated._result_bound(DEFAULTS)
    assert bound >= (DEFAULTS.max_document_chars + MAX_UNIT_CHARS) * 4


def test_a_tiff_of_more_pages_than_the_old_cap_lists_every_page(tmp_path: Path) -> None:
    count = 2100
    body = bytearray(b"II*\x00" + struct.pack("<I", 8))
    for number in range(count):
        here = len(body)
        following = here + 2 + 2 * 12 + 4 if number < count - 1 else 0
        body += struct.pack("<H", 2)
        body += struct.pack("<HHII", 256, 3, 1, 10)
        body += struct.pack("<HHII", 257, 3, 1, 20)
        body += struct.pack("<I", following)
    path = _write(tmp_path / "many.tif", bytes(body))
    assert len(images.image_pages(path)[1]) == count


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


# --- 20d follow-ups: reduced resolution recorded, an elevated cap holds -----------------------


def test_a_page_read_at_a_reduced_scale_says_so_in_its_method(tmp_path: Path) -> None:
    from tests.unit.test_project_document_extraction_limits import STRIPS, _narrow

    result, _ocr = _narrow(tmp_path, STRIPS)
    assert [unit.method for unit in result.units] == ["ocr_tesseract_at_180dpi"]
    assert ("page_ocr_reduced_dpi", 1) in result.ocr_events
    staged = stage(result, STRIPS)
    assert {p.extraction_method for p in staged.passages} == {"ocr_tesseract_at_180dpi"}
    full, _ = _narrow(tmp_path / "full", DEFAULTS)
    assert [unit.method for unit in full.units] == ["ocr_tesseract"]


def test_an_image_scaled_down_to_fit_says_so_in_its_method(tmp_path: Path) -> None:
    from tests.unit.test_project_document_extraction_limits import _image, _window

    path = _image(tmp_path)  # 700 x 400
    limits = replace(DEFAULTS, max_page_pixels=70_000)
    result = images.extract_image(
        path,
        limits,
        PassAllowance(10, 100),
        _gray(),
        None,
        _scratch(tmp_path),
        (1, 1),
    )
    method = result.units[0].method
    assert method.startswith("ocr_tesseract_at_") and method.endswith("pct")
    assert ("page_ocr_reduced_scale", 1) in result.ocr_events
    assert _window(path, tmp_path, None).units[0].method == "ocr_tesseract"


def _gray() -> Any:  # noqa: ANN401
    from tests.unit.test_project_document_image_fallback import GrayOcr

    return GrayOcr()


def _scratch(tmp_path: Path) -> Any:  # noqa: ANN401
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

    return ProtectedScratch(tmp_path / "scaled")


def test_no_passage_chunk_is_ever_cut_by_the_embedding_bound() -> None:
    """A passage is indexed in chunks of at most `MAX_CHUNK_CHARS`, under the model's bound.

    The embedding adapter cuts a text past `DEFAULT_MAX_EMBED_CHARS`; no passage
    chunk reaches it, so a long passage is split into more chunks, never cut.
    """
    from my_pa.domain.search.semantic_sources import (
        MAX_CHUNK_CHARS,
        SemanticSourceKind,
        SourceDocument,
        document_chunks,
    )
    from my_pa.infrastructure.local_model.ollama import DEFAULT_MAX_EMBED_CHARS

    assert MAX_CHUNK_CHARS < DEFAULT_MAX_EMBED_CHARS
    body = " ".join(f"synthetic{n}" for n in range(6000))
    chunks = document_chunks(
        SourceDocument(
            kind=SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE,
            source_id="pas_synthetic",
            source_version="v1",
            title=None,
            body=body,
            derived=False,
        )
    )
    assert max(len(chunk.text) for chunk in chunks) <= MAX_CHUNK_CHARS
    assert "".join(chunk.text for chunk in chunks) == body


def test_a_partial_result_never_takes_a_limit_reason_by_default() -> None:
    from my_pa.domain.project_documents.extraction import partial_reason

    assert partial_reason(("a free-text gap with no code",)) == "extraction_gaps"
    assert partial_reason((), more=True) == "pages_pending"
    assert partial_reason(()) is None


def test_an_image_window_stops_between_pages_at_the_pass_share(tmp_path: Path) -> None:
    from PIL import Image

    from tests.unit.test_project_document_image_fallback import _sheet

    class AnyOcr:
        available = True
        version = "any-ocr 1.0"

        def recognize(self, image: Path, *, page: int | None = None) -> Any:  # noqa: ANN401
            from my_pa.domain.project_documents.extraction import OcrPage

            return OcrPage(f"SYNTHETIC TIFF PAGE {page}", 90.0)

    path = tmp_path / "two.tif"
    first = _sheet("L", (300, 200), 255, 0)
    first.save(path, save_all=True, append_images=[_sheet("L", (300, 200), 255, 0)])
    assert isinstance(Image.open(path).n_frames, int)
    result = images.extract_image(
        path,
        replace(DEFAULTS, max_passages=1),
        PassAllowance(10, 100),
        AnyOcr(),
        None,
        _scratch(tmp_path),
        (1, 2),
    )
    assert (result.done_through, len(result.units), result.status) == (1, 1, JobStatus.PARTIAL)
    assert result.gaps == ()


# --- WP-PDI-20e corrective 1 ------------------------------------------------------------------

LINES = "".join(f"synthetic row {n:03d}\n" for n in range(1, 41)).encode()
#: One line per unit, two units a pass: twenty windows.
TWO_A_PASS: dict[str, Any] = {"limits": replace(DEFAULTS, max_passages=2, target_passage_chars=10)}


def test_a_unit_window_checkpoint_counts_its_own_units_as_inspected(passes: Passes) -> None:
    """The ordered-range CHECK bounds `inspected` by the window (the fake enforces it)."""
    key = _text_job(passes, "A/register.txt", TEXT)
    passes.run(**PACED)
    ((_source, checkpoint),) = passes.store.checkpoints(PRINCIPAL, key)
    assert (checkpoint.first_page, checkpoint.last_page) == (1, 3)
    assert checkpoint.inspected == len(checkpoint.units) == 3


def test_a_unit_document_is_restaged_only_at_its_restage_points(passes: Passes) -> None:
    from my_pa.application.project_document_extraction import (
        UNIT_RESTAGE_WINDOWS,
        UNIT_STAGE_BATCH,
    )
    from my_pa.domain.project_documents.extraction import StreamedStaging

    key = _text_job(passes, "A/rows.txt", LINES)
    staged_counts: list[int] = []
    restaged: list[int] = []
    for _ in range(30):
        counts = passes.run(**TWO_A_PASS)
        row = passes.store.rows[key]
        staged_counts.append(len(row["passages"]))
        restaged.append(counts["unit_restaged"])
        if row["status"] == "staged":
            break
        passes.now = row["next_attempt_at"]
    row = passes.store.rows[key]
    assert row["status"] == "staged" and len(staged_counts) == 20
    # Staged on the first window, every `UNIT_RESTAGE_WINDOWS` windows and at the end.
    assert UNIT_RESTAGE_WINDOWS == 10
    assert restaged[:19] == [1] + [0] * 8 + [1] + [0] * 9
    assert staged_counts[:19] == [2] * 9 + [20] * 10
    assert staged_counts[19] == 40
    text = "\n".join(passage for _locator, passage in row["passages"])
    assert all(f"synthetic row {n:03d}" in text for n in range(1, 41))
    # Never materialised whole: every read of units is one bounded batch, and
    # every staging after the first window is streamed from the checkpoints.
    with_units = [limit for read, units, limit in passes.store.reads if read == key and units]
    assert with_units and all(limit == UNIT_STAGE_BATCH for limit in with_units)
    assert passes.store.stagings[1:] == [StreamedStaging, StreamedStaging]


def test_a_restaged_unit_document_records_the_units_it_holds(passes: Passes) -> None:
    key = _text_job(passes, "A/rows.txt", LINES)
    passes.run(**TWO_A_PASS)
    row = passes.store.rows[key]
    assert row["gaps"] == ["units 3+: pending"] and row["inspected_units"] == 2


def test_a_unit_document_pending_is_counted_and_read_by_the_writer_throttle() -> None:
    from my_pa.domain.project_documents.extraction import (
        ResumableDocument,
        pending_of,
        pending_pages,
        pending_units_from,
        units_pending,
        unsettled_pages,
    )

    gaps = ("chart: chart_not_extracted", "units 21+: pending")
    assert units_pending(gaps) == 1 and pending_units_from(gaps) == 21
    assert pending_pages(gaps) == 1 and unsettled_pages(gaps) == 1
    assert pending_pages(("pages 3-4: pending", *gaps)) == 3
    held = ResumableDocument(gaps=gaps, ranges=((1, 10), (11, 20)), total_pages=20)
    assert pending_of(held) == 1
    assert pending_of(ResumableDocument(gaps=(), ranges=((1, 20),), total_pages=20)) == 0


class _Beats:
    """A heartbeat whose clock always moves past its throttle: every call writes."""

    def __init__(self, tmp: Path) -> None:
        import os

        from my_pa.infrastructure.document_extraction import heartbeat

        self.read_end, write_end = os.pipe()
        os.set_blocking(self.read_end, False)
        ticks = iter(range(0, 10**9, 1000))
        self.beat = heartbeat.Heartbeat(write_end, tmp, clock=lambda: float(next(ticks)))

    def count(self) -> int:
        import os

        total = 0
        while True:
            try:
                chunk = os.read(self.read_end, 65536)
            except BlockingIOError:
                return total
            if not chunk:
                return total
            total += len(chunk)


@pytest.fixture
def beats(tmp_path: Path) -> Iterator[_Beats]:
    from my_pa.infrastructure.document_extraction import heartbeat

    found = _Beats(tmp_path)
    heartbeat.install(found.beat)
    try:
        yield found
    finally:
        heartbeat.install(None)


def test_a_text_window_beats_while_it_skips_the_units_read_before(
    beats: _Beats, tmp_path: Path
) -> None:
    data = "".join(f"synthetic row {n:05d}\n" for n in range(1, 20_001)).encode()
    path = _write(tmp_path / "t.txt", data)
    limits = replace(DEFAULTS, max_passages=1, target_passage_chars=10)
    result = textfiles.extract_text(path, limits, (19_999, 19_999))
    assert [unit.locator for unit in result.units] == ["line 19999"]
    # Every skipped unit offered pulses (`UnitCollector`), the line loop beats too.
    assert beats.count() >= 19_998


def test_an_xlsx_window_beats_while_it_skips_the_rows_read_before(
    beats: _Beats, tmp_path: Path
) -> None:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>row {n} synthetic</t></is></c></row>'
        for n in range(1, 401)
    )
    path = _write(tmp_path / "s.xlsx", xlsx(rows))
    limits = replace(DEFAULTS, max_passages=1, target_passage_chars=10)
    result = ooxml.extract_xlsx(path, limits, (390, 390))
    assert len(result.units) == 1
    assert beats.count() >= 389


def test_the_unit_profile_names_the_segmentation(monkeypatch: pytest.MonkeyPatch) -> None:
    from my_pa.domain.project_documents.extraction import UNIT_SEGMENTATION

    before = {name: checkpoint_profile(DEFAULTS, name) for name in UNIT_SEGMENTATION}
    paged = checkpoint_profile(DEFAULTS, "pdf")
    monkeypatch.setitem(UNIT_SEGMENTATION, "xlsx", UNIT_SEGMENTATION["xlsx"] + 1)
    assert checkpoint_profile(DEFAULTS, "xlsx") != before["xlsx"]
    assert checkpoint_profile(DEFAULTS, "docx") == before["docx"]
    assert checkpoint_profile(DEFAULTS, "pdf") == paged
    monkeypatch.setattr(extraction_module, "MAX_UNIT_CHARS", 1024)
    assert checkpoint_profile(DEFAULTS, "docx") != before["docx"]


def test_a_new_segmentation_drops_the_unit_checkpoints_of_the_old(
    passes: Passes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.domain.project_documents.extraction import UNIT_SEGMENTATION

    key = _text_job(passes, "A/rows.txt", LINES)
    passes.run(**TWO_A_PASS)
    passes.now = passes.store.rows[key]["next_attempt_at"]
    monkeypatch.setitem(UNIT_SEGMENTATION, "text", UNIT_SEGMENTATION["text"] + 1)
    counts = passes.run(**TWO_A_PASS)
    assert counts["checkpoints_invalidated"] == 1
    ((_source, checkpoint),) = passes.store.checkpoints(PRINCIPAL, key)
    assert (checkpoint.first_page, checkpoint.last_page) == (1, 2)  # read again from 1


def test_an_ooxml_document_lists_a_thousand_gaps() -> None:
    gaps = ooxml._Gaps()
    for number in range(1, 1501):
        gaps.add(f"sheet {number}", "chart_not_extracted")
    rendered = gaps.render()
    assert len(rendered) == 1000 and rendered[-1] == "more gaps: gaps_truncated"
    assert rendered[998] == "sheet 999: chart_not_extracted"


def test_a_paged_file_has_its_own_size_limit() -> None:
    settings = ExtractionSettings()
    assert settings.file_limit_for("pdf") == settings.file_limit_for("image") == 64 * 1024**3
    assert settings.file_limit_for("text") == settings.file_byte_limit == 256 * 1024**2
    with pytest.raises(ValueError, match="paged_max_file_bytes"):
        ExtractionSettings(paged_max_file_bytes=0)


def test_a_pdf_over_the_unit_file_limit_and_the_pass_budget_is_read_alone(
    passes: Passes,
) -> None:
    data = scanned_pdf(WIDTHS[:2])
    key = passes.add("A/scan.pdf", data)
    # Over the (unit) file limit and the whole pass byte budget: read, alone.
    counts = passes.run(max_file_bytes=len(data) - 1, max_bytes=len(data) - 1, max_seconds=100.0)
    assert passes.store.rows[key]["status"] == "staged"
    assert counts["deferred_byte_budget"] == 0


def test_a_pdf_over_the_paged_file_limit_waits(passes: Passes) -> None:
    data = scanned_pdf(WIDTHS[:2])
    key = passes.add("A/scan.pdf", data)
    passes.run(paged_max_file_bytes=len(data) - 1, max_seconds=100.0)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("deferred", "exceeds_file_byte_limit")


def test_a_document_the_scratch_cannot_hold_waits_visibly(
    passes: Passes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

    key = _text_job(passes, "A/rows.txt", LINES)
    monkeypatch.setattr(ProtectedScratch, "free_bytes", lambda _self: 1024)
    counts = passes.run()
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("deferred", "scratch_headroom")
    assert counts["deferred_scratch_headroom"] == 1
    assert row["next_attempt_at"] > passes.now


def _wide_xlsx() -> bytes:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>row {n} synthetic</t></is></c></row>'
        for n in range(1, 6)
    )
    return xlsx(rows)


def _xlsx_job(passes: Passes, name: str, data: bytes) -> JobKey:
    passes.add(name, data)
    return (PROJECT, hashlib.sha256(data).hexdigest(), "xlsx", EXTRACTORS["xlsx"].version)


def test_an_archive_past_its_bounds_is_retried_elevated(passes: Passes) -> None:
    key = _xlsx_job(passes, "A/book.xlsx", _wide_xlsx())
    elevated: list[bool] = []

    class Recording:
        def __init__(self, inner: Any) -> None:  # noqa: ANN401
            self.inner = inner

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.inner, name)

        def extract(self, *args: Any, **kwargs: Any) -> ExtractionResult:  # noqa: ANN401
            elevated.append(bool(kwargs.get("elevated")))
            return self.inner.extract(*args, **kwargs)

    passes.wrap = Recording
    # Five entries in the package: past 1, within the elevated 8.
    counts = passes.run(limits=replace(DEFAULTS, max_archive_entries=1))
    row = passes.store.rows[key]
    assert row["status"] == "staged" and elevated == [False, True]
    assert counts["archive_elevated_retry"] == 1 and counts["archive_held"] == 0
    assert "row 5 synthetic" in "\n".join(text for _locator, text in row["passages"])


def test_an_archive_past_its_elevated_bounds_is_held_visibly_never_failed(
    passes: Passes,
) -> None:
    from my_pa.domain.project_documents.extraction import elevated_archive_limits

    key = _xlsx_job(passes, "A/book.xlsx", _wide_xlsx())
    limits = replace(DEFAULTS, max_archive_bytes=16)
    assert elevated_archive_limits(limits).max_archive_bytes == 128
    assert elevated_archive_limits(limits).max_compression_ratio == 1000
    counts = passes.run(limits=limits)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("deferred", "archive_limits_exceeded")
    assert row["gaps"] == ["archive: archive_limits_exceeded"]
    assert counts["archive_held"] == 1 and row["failures"] == 0
    assert row["next_attempt_at"] is not None and row["next_attempt_at"] > passes.now


def test_a_job_failed_on_archive_bounds_is_reopened() -> None:
    from my_pa.domain.project_documents.extraction import due

    reopened = due(JobStatus.FAILED, None, "archive_limits_exceeded", now=NOW, ocr_available=True)
    assert reopened
    assert not due(JobStatus.FAILED, None, "malformed", now=NOW, ocr_available=True)


def test_no_embedding_chunk_of_dense_text_is_ever_reported_truncated() -> None:
    """`texts_truncated` stays 0: every chunk is under the adapter's character bound."""
    from my_pa.contracts.local_model import EmbedRequest
    from my_pa.domain.search.semantic_sources import (
        MAX_CHUNK_CHARS,
        SemanticSourceKind,
        SourceDocument,
        document_chunks,
    )
    from my_pa.infrastructure.local_model.ollama import OllamaLocalModel

    body = "".join(chr(0x4E00 + (n % 20_000)) for n in range(25_000))  # dense CJK, no spaces
    chunks = document_chunks(
        SourceDocument(
            kind=SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE,
            source_id="pas_synthetic",
            source_version="v1",
            title=None,
            body=body,
            derived=False,
        )
    )
    assert max(len(chunk.text) for chunk in chunks) <= MAX_CHUNK_CHARS
    model = OllamaLocalModel(
        base_url="http://127.0.0.1:9", embed_model="m", judge_model="j", timeout_s=1.0
    )
    texts = tuple(chunk.text for chunk in chunks)
    model._call = lambda *_a, **_k: {"embeddings": [[0.5, 0.5]] * len(texts)}  # type: ignore[method-assign]
    result = model.embed(EmbedRequest(texts=texts, purpose="pdi_passages"))
    assert sum(result.truncated) == 0


def test_a_job_failed_on_archive_bounds_is_claimed_as_deferred_and_read(passes: Passes) -> None:
    data = _wide_xlsx()
    key = _xlsx_job(passes, "A/book.xlsx", data)
    passes.store.insert_jobs(PRINCIPAL, [NewJob(key, len(data), JobStatus.ELIGIBLE, None)], NOW)
    passes.store.rows[key].update(status="failed", reason="archive_limits_exceeded")
    counts = passes.run()
    assert counts["due"] == 1 and passes.store.rows[key]["status"] == "staged"


def test_an_ooxml_part_beats_for_every_chunk_parsed(beats: _Beats) -> None:
    chunks = iter([b"<a>", *([b"<b>synthetic</b>" * 4096] * 40), b"</a>"])
    ooxml.parse(chunks, lambda _tag, _attrs: None, lambda _tag: None, lambda _text: None)
    assert beats.count() >= 40


def test_packing_lines_beats_without_any_unit_kept(beats: _Beats) -> None:
    from my_pa.infrastructure.document_extraction.textfiles import _BEAT_LINES

    collector = UnitCollector(replace(DEFAULTS, max_passages=1, target_passage_chars=10**6))
    textfiles.pack_lines(collector, "x\n" * (_BEAT_LINES * 5), "text_decode")
    assert beats.count() >= 5


def test_the_gaps_of_earlier_windows_stay_on_the_document(passes: Passes) -> None:
    key = _text_job(passes, "A/rows.txt", LINES)
    passes.run(**TWO_A_PASS)
    ((source, first),) = passes.store.checkpoints(PRINCIPAL, key)
    passes.store.saved[key][1] = (source, replace(first, gaps=("lines 1: synthetic_gap",)))
    for _ in range(30):
        if passes.store.rows[key]["reason"] != "pages_pending":
            break
        passes.now = passes.store.rows[key]["next_attempt_at"]
        passes.run(**TWO_A_PASS)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("partial", "synthetic_gap")
    assert row["gaps"] == ["lines 1: synthetic_gap"] and len(row["passages"]) == 40


# --- WP-PDI-20e corrective 2 ------------------------------------------------------------------


def _embedder(**overrides: Any) -> tuple[Any, list[dict[str, Any]], dict[str, Any]]:  # noqa: ANN401
    from my_pa.infrastructure.local_model.ollama import OllamaLocalModel

    model = OllamaLocalModel(
        base_url="http://127.0.0.1:9", embed_model="m", judge_model="j", timeout_s=1.0, **overrides
    )
    sent: list[dict[str, Any]] = []
    answer: dict[str, Any] = {}

    def call(_method: str, _path: str, payload: dict[str, Any], **_kwargs: Any) -> Any:  # noqa: ANN401
        sent.append(payload)
        return {"embeddings": [[0.5, 0.5]] * len(payload["input"]), **answer}

    model._call = call
    return model, sent, answer


def test_an_embedding_call_asks_for_its_token_context() -> None:
    from my_pa.contracts.local_model import EmbedRequest
    from my_pa.infrastructure.local_model.ollama import DEFAULT_EMBED_NUM_CTX

    model, sent, _answer = _embedder()
    model.embed(EmbedRequest(texts=("a", "b"), purpose="pdi_passages"))
    assert DEFAULT_EMBED_NUM_CTX == 8192
    assert sent[0]["options"] == {"num_ctx": 8192} and sent[0]["truncate"] is True
    model, sent, _answer = _embedder(embed_num_ctx=16_384)
    model.embed(EmbedRequest(texts=("a",), purpose="pdi_passages"))
    assert sent[0]["options"] == {"num_ctx": 16_384}
    with pytest.raises(ValueError, match="positive"):
        _embedder(embed_num_ctx=0)


def test_a_runtime_token_cut_is_counted_never_silent() -> None:
    from my_pa.contracts.local_model import EmbedRequest

    model, _sent, answer = _embedder(embed_num_ctx=1000)
    texts = ("a", "b", "c")
    assert model.embed(EmbedRequest(texts=texts, purpose="p")).token_truncated == 0
    answer["prompt_eval_count"] = 999
    assert model.embed(EmbedRequest(texts=texts, purpose="p")).token_truncated == 0
    answer["prompt_eval_count"] = 2100  # at most two texts filled a whole context
    assert model.embed(EmbedRequest(texts=texts, purpose="p")).token_truncated == 2
    answer["prompt_eval_count"] = 10_000
    assert model.embed(EmbedRequest(texts=texts, purpose="p")).token_truncated == 3


def test_the_embedding_context_setting_is_bounded_and_wired() -> None:
    from pydantic import ValidationError

    from my_pa.bootstrap.local_model import local_model
    from my_pa.bootstrap.settings import Settings

    fields = Settings.model_fields
    assert fields["local_model_embed_num_ctx"].default == 8192
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql+psycopg://x@localhost/x", local_model_embed_num_ctx=100)
    settings = Settings(
        database_url="postgresql+psycopg://x@localhost/x",
        local_model_enabled=True,
        local_model_url="http://127.0.0.1:9",
        local_model_embed_num_ctx=4096,
    )
    built = local_model(settings)
    assert built is not None and built._embed_num_ctx == 4096
    # Corrective 3: 0 sends no context, the payload exactly as before.
    unset = local_model(settings.model_copy(update={"local_model_embed_num_ctx": 0}))
    assert unset._embed_num_ctx is None
    Settings(database_url="postgresql+psycopg://x@localhost/x", local_model_embed_num_ctx=0)


def test_no_context_setting_sends_the_payload_as_before() -> None:
    from my_pa.contracts.local_model import EmbedRequest

    model, sent, answer = _embedder(embed_num_ctx=None)
    answer["prompt_eval_count"] = 10**6
    result = model.embed(EmbedRequest(texts=("a",), purpose="p"))
    assert sent[0] == {"model": "m", "input": ["a"], "truncate": True}
    assert result.token_truncated == 0


def _until_staged(passes: Passes, key: JobKey, settings: dict[str, Any], most: int) -> list[Any]:
    """Runs passes until the job is staged; each pass's counts."""
    runs: list[Any] = []
    for _ in range(most):
        runs.append(passes.run(**settings))
        row = passes.store.rows[key]
        if row["status"] == "staged":
            break
        passes.now = row["next_attempt_at"]
    return runs


#: One page a pass: one window a pass.
ONE_PAGE: dict[str, Any] = {
    "limits": replace(DEFAULTS, max_document_pages=1),
    "checkpoint_pages": 1,
    "max_seconds": 100.0,
}


def test_a_paged_document_is_restaged_only_at_its_restage_points(passes: Passes) -> None:
    """Corrective 2: the paged path stages as the unit path does, streamed."""
    from my_pa.application.project_document_extraction import UNIT_STAGE_BATCH
    from my_pa.domain.project_documents.extraction import StreamedStaging

    data = scanned_pdf([300.0 + 5 * n for n in range(22)])
    key = passes.add("A/scan.pdf", data)
    staged_counts: list[int] = []
    inspected: list[int] = []
    runs = []
    for _ in range(25):
        runs.append(passes.run(**ONE_PAGE))
        row = passes.store.rows[key]
        staged_counts.append(len(row["passages"]))
        inspected.append(row["inspected_units"])
        if row["status"] == "staged":
            break
        passes.now = row["next_attempt_at"]
    row = passes.store.rows[key]
    assert row["status"] == "staged" and len(runs) == 22
    # Corrective 3: ten attempts after the one that last staged it.
    assert [run["paged_restaged"] for run in runs] == [1] + [0] * 9 + [1] + [0] * 9 + [1, 1]
    assert staged_counts[:21] == [1] * 10 + [11] * 10 + [21]
    assert row["passages"] == _unbounded(passes.tmp, data)
    # Each deferred restage still recorded how far it read (corrective 2).
    assert inspected == list(range(1, 23))
    # Never materialised whole: no read of every checkpoint with its units.
    with_units = [limit for read, units, limit in passes.store.reads if read == key and units]
    assert with_units and all(limit == UNIT_STAGE_BATCH for limit in with_units)
    assert set(passes.store.stagings) == {StreamedStaging}


def test_a_deferred_paged_restage_records_its_gaps_and_keeps_the_passages(
    passes: Passes,
) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    passes.run(**ONE_PAGE)
    first = passes.store.rows[key]["passages"]
    assert passes.store.rows[key]["gaps"] == ["pages 2-7: pending"]
    passes.now = passes.store.rows[key]["next_attempt_at"]
    counts = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert counts["paged_restage_deferred"] == 1
    assert (row["gaps"], row["inspected_units"], row["passages"]) == (
        ["pages 3-7: pending"],
        2,
        first,
    )


def test_a_deferred_unit_restage_records_how_far_it_read(passes: Passes) -> None:
    key = _text_job(passes, "A/rows.txt", LINES)
    passes.run(**TWO_A_PASS)
    passes.now = passes.store.rows[key]["next_attempt_at"]
    counts = passes.run(**TWO_A_PASS)
    row = passes.store.rows[key]
    assert counts["unit_restage_deferred"] == 1
    assert (row["gaps"], row["inspected_units"], len(row["passages"])) == (
        ["units 5+: pending"],
        4,
        2,
    )


def test_held_pages_stream_in_page_order() -> None:
    from my_pa.domain.project_documents.extraction import PageCheckpoint, Unit, interleave

    def window(first: int, last: int) -> PageCheckpoint:
        units = tuple(Unit(f"page {p}", f"text {p}", "native") for p in range(last, first - 1, -1))
        return PageCheckpoint(first, last, 9, units, last - first + 1, 0, ())

    stream = interleave(iter([window(1, 2), window(5, 6), window(8, 8)]), [3, 4, 7, 9])
    assert [unit.locator for unit in stream] == [f"page {p}" for p in range(1, 10)]


@pytest.mark.parametrize("change", ["drop", "replace"])
@pytest.mark.parametrize("kind", ["paged", "units"])
def test_a_chain_changed_under_the_staging_defers_uncounted(
    passes: Passes, kind: str, change: str
) -> None:
    """Corrective 2: a checkpoint dropped under the stream rolls the staging back."""
    if kind == "paged":
        key = passes.add("A/scan.pdf", scanned_pdf([300.0 + 5 * n for n in range(14)]))
        settings = ONE_PAGE
    else:
        key = _text_job(passes, "A/rows.txt", LINES)
        settings = TWO_A_PASS
    passes.run(**settings)
    before = dict(passes.store.rows[key])
    for _ in range(9 if kind == "paged" else 8):  # to the pass before the next restage
        passes.now = passes.store.rows[key]["next_attempt_at"]
        passes.run(**settings)
    passes.store.drop_on_batch = change
    passes.now = passes.store.rows[key]["next_attempt_at"]
    counts = passes.run(**settings)
    row = passes.store.rows[key]
    assert counts["chain_changed"] == 1
    assert (row["status"], row["reason"], row["failures"]) == ("deferred", "chain_changed", 0)
    assert row["passages"] == before["passages"]
    passes.store.drop_on_batch = ""
    passes.now = row["next_attempt_at"]
    counts = passes.run(**settings)
    assert counts.get("chain_changed", 0) == 0
    assert passes.store.rows[key]["failures"] == 0


# --- the source copied once per job (corrective 2) ---------------------------------------------


def _kept_files(passes: Passes) -> list[str]:
    return sorted(
        p.name
        for p in (passes.tmp / "s").iterdir()
        if p.name.startswith("kept-") and not p.name.endswith(".meta")
    )


def test_a_paged_document_is_copied_once_and_its_copy_goes_when_it_settles(
    passes: Passes,
) -> None:
    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    runs = _until_staged(passes, key, ONE_PAGE, 10)
    assert passes.store.rows[key]["status"] == "staged" and len(runs) == 7
    assert [run["scratch_copied"] for run in runs] == [1] + [0] * 6
    assert [run["scratch_reused"] for run in runs] == [0] + [1] * 6
    assert _kept_files(passes) == []  # settled: the copy is gone


def test_a_kept_copy_is_replaced_when_the_source_changes(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS))
    passes.run(**ONE_PAGE)
    (first,) = _kept_files(passes)
    # The same bytes at a new version: the old copy never stands for it.
    passes.add("A/scan.pdf", scanned_pdf(WIDTHS), tag="v2")
    passes.now = passes.store.rows[key]["next_attempt_at"]
    counts = passes.run(**ONE_PAGE)
    assert counts["scratch_copied"] == 1
    (second,) = _kept_files(passes)
    assert second != first and second.split("-")[1] == first.split("-")[1]


def test_a_copy_that_does_not_hash_to_the_job_is_never_kept(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

    scratch = ProtectedScratch(tmp_path / "s")
    data = b"synthetic bytes"
    with scratch.kept("job", "v1", [data], max_bytes=99, size=len(data), sha256="0" * 64) as got:
        assert got.sha256 != "0" * 64  # the caller sees the change
    assert not any(p.name.startswith("kept-") for p in (tmp_path / "s").iterdir())
    sha = hashlib.sha256(data).hexdigest()
    with scratch.kept("job", "v1", [data], max_bytes=99, size=len(data), sha256=sha) as got:
        assert got.path.read_bytes() == data
    with scratch.kept("job", "v1", iter(()), max_bytes=99, size=len(data), sha256=sha) as got:
        assert got.path.read_bytes() == data  # reused: the source is not read again
    assert (scratch.copied, scratch.reused) == (1, 1)
    # The source changed (a new version): the old copy never stays beside the new.
    with scratch.kept("job", "v2", [data], max_bytes=99, size=len(data), sha256=sha):
        pass
    assert _names(tmp_path) == ["kept-job-v2"]
    assert scratch.ensure_room("job", "v3", len(data), 0)
    assert _names(tmp_path) == []  # its own old copy goes first, whatever the room
    with scratch.kept("job", "v2", [data], max_bytes=99, size=len(data), sha256=sha):
        pass
    scratch.release("job")
    assert not any(p.name.startswith("kept-") for p in (tmp_path / "s").iterdir())


def test_kept_copies_make_room_oldest_first_and_expire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from my_pa.infrastructure.document_extraction import scratch as scratch_module

    scratch = scratch_module.ProtectedScratch(tmp_path / "s")
    for n, job in enumerate(("aaa", "bbb", "ccc")):
        data = job.encode() * 10
        sha = hashlib.sha256(data).hexdigest()
        with scratch.kept(job, "v1", [data], max_bytes=99, size=30, sha256=sha):
            pass
        os.utime(tmp_path / "s" / f"kept-{job}-v1.meta", (1e9 + n, 1e9 + n))
    room = {"free": 50}

    def free(_self: Any) -> int:  # noqa: ANN401
        kept = len(_names(tmp_path))
        return room["free"] + 30 * (3 - kept)

    monkeypatch.setattr(scratch_module.ProtectedScratch, "free_bytes", free)
    monkeypatch.setattr(scratch_module.time, "time", lambda: 1e9 + 10)
    # Its own copy needs no room; another job's makes way, oldest first.
    assert scratch.ensure_room("ccc", "v1", 30, 1000)
    assert scratch.ensure_room("ddd", "v1", 30, 40)
    assert _names(tmp_path) == ["kept-bbb-v1", "kept-ccc-v1"]
    assert not scratch.ensure_room("ddd", "v1", 30, 10_000)
    assert _names(tmp_path) == []
    with scratch.kept("eee", "v1", [b"x"], max_bytes=9, size=1, sha256=_sha(b"x")):
        pass
    os.utime(tmp_path / "s" / "kept-eee-v1.meta", (1e9 + 20, 1e9 + 20))
    monkeypatch.setattr(
        scratch_module.time, "time", lambda: 1e9 + 20 + scratch_module.KEPT_MAX_AGE_SECONDS * 2
    )
    assert scratch.ensure_room("fff", "v1", 1, 0)
    assert _names(tmp_path) == []  # untouched past the age bound


def _names(tmp_path: Path) -> list[str]:
    return sorted(
        p.name
        for p in (tmp_path / "s").iterdir()
        if p.name.startswith("kept-") and not p.name.endswith(".meta")
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_deferrals_between_paged_passes_never_skip_a_restage(passes: Passes) -> None:
    """Corrective 3: a deferred attempt between every two passes (here over the
    file limit) delays the restage by those attempts but never skips it."""
    key = passes.add("A/scan.pdf", scanned_pdf([300.0 + 5 * n for n in range(14)]))
    restaged: list[int] = []
    staged_counts: list[int] = []
    for _ in range(13):
        counts = passes.run(**ONE_PAGE)
        restaged.append(counts["paged_restaged"])
        staged_counts.append(len(passes.store.rows[key]["passages"]))
        passes.now = passes.store.rows[key]["next_attempt_at"]
        deferred = passes.run(**ONE_PAGE, paged_max_file_bytes=1)
        assert passes.store.rows[key]["reason"] == "exceeds_file_byte_limit", deferred
    # Real passes are attempts 1, 3, 5, ...: restaged at attempt 1 and attempt 11.
    assert restaged == [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0]
    assert staged_counts[5] == 6 and staged_counts[10] == 11


# --- corrective 3: kept copies released, swept and verified; a scratch in memory ------------


def _all_kept(passes: Passes) -> list[str]:
    return sorted(p.name for p in (passes.tmp / "s").iterdir() if p.name.startswith("kept-"))


def test_a_job_failed_by_its_last_counted_failure_releases_its_copy(passes: Passes) -> None:
    from my_pa.domain.project_documents.extraction import MAX_FAILURES

    key = _text_job(passes, "A/rows.txt", LINES)
    passes.run(**TWO_A_PASS)
    assert _kept_files(passes)
    passes.store.rows[key]["failures"] = MAX_FAILURES - 1

    def broken(native: Any) -> Any:  # noqa: ANN401
        def extract(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
            raise RuntimeError("synthetic extractor failure")

        native.extract = extract
        return native

    passes.wrap = broken
    passes.now = passes.store.rows[key]["next_attempt_at"]
    counts = passes.run(**TWO_A_PASS)
    row = passes.store.rows[key]
    assert counts["extractor_raised"] == 1
    assert (row["status"], row["reason"]) == ("failed", "retries_exhausted")
    assert _all_kept(passes) == []


@pytest.mark.parametrize("lost_at", ["start", "save_checkpoint"])
def test_a_lost_claim_releases_the_copy(
    passes: Passes, monkeypatch: pytest.MonkeyPatch, lost_at: str
) -> None:
    key = _text_job(passes, "A/rows.txt", LINES)
    passes.run(**TWO_A_PASS)
    assert _kept_files(passes)
    monkeypatch.setattr(type(passes.store), lost_at, lambda *_args, **_kwargs: False)
    passes.now = passes.store.rows[key]["next_attempt_at"]
    counts = passes.run(**TWO_A_PASS)
    assert counts["claim_lost"] == 1
    assert _all_kept(passes) == []


def test_kept_copies_of_jobs_no_longer_due_or_bound_are_swept(passes: Passes) -> None:
    rows_key = _text_job(passes, "A/rows.txt", LINES)
    pdf_key = passes.add("A/scan.pdf", scanned_pdf([300.0 + 5 * n for n in range(12)]))
    passes.run(**TWO_A_PASS, **{k: v for k, v in ONE_PAGE.items() if k != "limits"})
    assert len(_kept_files(passes)) == 2
    # Another principal's copy is never this pass's to sweep.
    other = passes.tmp / "s" / ("kept-" + "f" * 40 + "-" + "e" * 40)
    other.write_bytes(b"synthetic")
    # One job failed meanwhile (recorded elsewhere); the other lost its observation.
    passes.store.rows[rows_key].update(status="failed", reason="synthetic", next_attempt_at=None)
    passes.store.observed = [o for o in passes.store.observed if o.path != "A/scan.pdf"]
    counts = passes.run(**TWO_A_PASS)
    assert counts["scratch_kept_swept"] == 2
    assert _kept_files(passes) == [other.name]
    assert pdf_key in passes.store.rows


def _kept_job(tmp_path: Path, data: bytes) -> tuple[Any, Path, str]:
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

    scratch = ProtectedScratch(tmp_path / "s")
    sha = _sha(data)
    with scratch.kept("job", "v1", [data], max_bytes=99, size=len(data), sha256=sha) as got:
        path = got.path
    return scratch, path, sha


def test_a_kept_copy_is_reused_only_while_it_is_still_the_job_s_bytes(tmp_path: Path) -> None:
    """Corrective 3: a record (digest, size, mtime, inode) beside the copy; a copy
    that no longer matches it is hashed again, and copied again unless it hashes."""
    import os

    data = b"synthetic kept bytes"
    scratch, path, sha = _kept_job(tmp_path, data)

    def again(source: bytes = data) -> bytes:
        with scratch.kept("job", "v1", [source], max_bytes=99, size=len(data), sha256=sha) as got:
            return got.path.read_bytes()

    assert again(b"") == data and (scratch.reused, scratch.rehashed) == (1, 0)  # trusted
    path.write_bytes(data[:-3])  # truncated
    assert again() == data and scratch.copied == 2
    path.write_bytes(b"X" * len(data))  # replaced, same size
    assert again() == data and scratch.copied == 3 and scratch.rehashed == 1
    path.write_bytes(data)  # rewritten with the same bytes: hashed, then trusted again
    os.utime(path, (1e9, 1e9))
    assert again(b"") == data and (scratch.copied, scratch.rehashed) == (3, 2)
    assert again(b"") == data and scratch.rehashed == 2


def test_the_mount_of_the_scratch_is_read_from_mountinfo() -> None:
    from my_pa.infrastructure.document_extraction.scratch import mount_fstype

    mountinfo = (
        "22 1 0:21 / / ro,relatime - overlay overlay rw\n"
        "30 22 0:25 / /scratch rw,nosuid - tmpfs tmpfs rw,size=16384k\n"
        "31 22 0:26 / /run/my-pa-notebooks rw - tmpfs tmpfs rw,size=262144k\n"
        "32 22 8:1 /scratch /var/my\\040pdi rw - ext4 /dev/sda1 rw\n"
        # A shallower mount listed after the deeper one: the deepest still wins.
        "33 22 8:2 / /var rw - xfs /dev/sdb1 rw\n"
    )
    assert mount_fstype(Path("/run/my-pa-notebooks/my-pa-pdi-extraction"), mountinfo) == "tmpfs"
    assert mount_fstype(Path("/scratch"), mountinfo) == "tmpfs"
    assert mount_fstype(Path("/scratchy/a"), mountinfo) == "overlay"
    assert mount_fstype(Path("/var/my pdi/x"), mountinfo) == "ext4"
    assert mount_fstype(Path("/var/other"), mountinfo) == "xfs"
    assert mount_fstype(Path("/x"), "garbage\n") is None


def test_a_scratch_in_memory_caps_the_files_read() -> None:
    from my_pa.domain.project_documents.extraction import memory_file_cap

    mib, gib = 1024**2, 1024**3
    assert memory_file_cap("ext4", 10 * gib, 3 * gib, 256 * mib) is None
    assert memory_file_cap("tmpfs", 256 * mib, 3 * gib, 256 * mib) == 0
    assert memory_file_cap("tmpfs", 2 * gib, 3 * gib, 256 * mib) == 1536 * mib
    assert memory_file_cap("tmpfs", 8 * gib, 3 * gib, 256 * mib) == 1536 * mib
    assert memory_file_cap("ramfs", 1 * gib, None, 256 * mib) == 768 * mib
    assert memory_file_cap("tmpfs", None, 2 * gib, 256 * mib) == gib


def test_a_document_over_the_memory_cap_waits_visibly(
    passes: Passes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

    data = scanned_pdf(WIDTHS)
    key = passes.add("A/scan.pdf", data)
    mib = 1024**2
    # A 256 MiB tmpfs (no room past the headroom) in a 3 GiB container.
    monkeypatch.setattr(
        ProtectedScratch, "memory_backed", lambda _self: ("tmpfs", 256 * mib, 3 * 1024 * mib)
    )
    with caplog.at_level("WARNING"):
        counts = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert (row["status"], row["reason"]) == ("deferred", "exceeds_file_byte_limit")
    assert counts["pdi_scratch_on_tmpfs"] == 1
    assert "pdi_scratch_on_tmpfs" in caplog.text
    # Room on the tmpfs: read, the cap past the file.
    monkeypatch.setattr(
        ProtectedScratch, "memory_backed", lambda _self: ("tmpfs", 512 * mib, 3 * 1024 * mib)
    )
    passes.run(**ONE_PAGE)
    assert passes.store.rows[key]["reason"] != "exceeds_file_byte_limit"


def test_reduced_ocr_methods_are_database_method_codes() -> None:
    """Every reduced-OCR method satisfies the passages/units method CHECK (6a1d0c3e9b47)."""
    code = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
    for method in (
        reduced_ocr_method(dpi=1),
        reduced_ocr_method(dpi=180),
        reduced_ocr_method(dpi=299),
        reduced_ocr_method(percent=1),
        reduced_ocr_method(percent=99),
    ):
        assert code.fullmatch(method), method

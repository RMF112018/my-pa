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
import struct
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
    assert [unit.method for unit in result.units] == ["ocr_tesseract@180dpi"]
    assert ("page_ocr_reduced_dpi", 1) in result.ocr_events
    staged = stage(result, STRIPS)
    assert {p.extraction_method for p in staged.passages} == {"ocr_tesseract@180dpi"}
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
    assert method.startswith("ocr_tesseract@") and method.endswith("pct")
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

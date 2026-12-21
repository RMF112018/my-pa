"""WP-PDI-20d corrective 5: a limit never settles a gap.

A page a normal child ran out of memory on is retried alone in an elevated
child at once, and always elevated after; only an elevated `held_memory` backs
off. An image over the decode budget is held and decoded again elevated with
the budget lifted (`MY_PA_PDI_EXTRACTION_ELEVATED_RENDER_MB`). A page no tile
grid fits is planned again at a reduced scale, never below the engine's least
legible resolution, and otherwise held (`held_plan`). Synthetic documents only.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from my_pa.domain.project_documents.extraction import (
    HELD_MEMORY,
    HELD_PLAN,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PageProgress,
    PassAllowance,
    split_progress,
)
from my_pa.infrastructure.document_extraction import child, extractors, images
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.image_raster import MAX_RENDER_BYTES
from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from tests.unit.test_project_document_image_fallback import TILED, GrayOcr, _rgba_tiff, _sheet
from tests.unit.test_project_document_page_holds import _OnPage
from tests.unit.test_project_document_resumable_extraction import (
    DEFAULTS,
    WIDTHS,
    FakeMonotonic,
    PageOcr,
    Passes,
    scanned_pdf,
)

ONE_PAGE: dict[str, Any] = {"max_seconds": 100.0, "checkpoint_pages": 1}


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


def _progress(passes: Passes, key: Any, page: int) -> PageProgress:  # noqa: ANN401
    _settled, partial = split_progress(c for _s, c in passes.store.saved[key].values())
    return partial[page]


def _starved(window: tuple[int, int]) -> ExtractionResult:
    return ExtractionResult(
        JobStatus.PARTIAL,
        HELD_MEMORY,
        total_units=3,
        retry=True,
        done_through=window[0] - 1,
        progress=PageProgress(page=window[0]),
    )


# --- item 1: a page held for memory gets the elevated retry ----------------------------------


def test_a_page_held_for_memory_is_retried_elevated_at_once(passes: Passes) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made: list[_OnPage] = []

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        wrapper = _OnPage(native, 2, _starved)
        original = wrapper.extract

        def extract(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("elevated"):
                wrapper.elevated.append(args[5])
                return native.extract(*args, **kwargs)  # the elevated child fits it
            return original(*args, **kwargs)

        wrapper.extract = extract  # type: ignore[method-assign]
        made.append(wrapper)
        return wrapper

    passes.wrap = wrap
    counts = passes.run(**ONE_PAGE)
    row = passes.store.rows[key]
    assert made[-1].elevated == [(2, 2)]
    assert counts["held_memory_elevated_retry"] == 1
    assert (row["status"], row["reason"]) == ("staged", None)
    assert sorted(passes.store.saved.get(key, {})) == []  # settled: checkpoints dropped


def test_only_an_elevated_held_memory_backs_off_and_the_page_stays_elevated(
    passes: Passes,
) -> None:
    key = passes.add("A/scan.pdf", scanned_pdf(WIDTHS[:3]))
    made: list[_OnPage] = []

    def wrap(native: Any) -> _OnPage:  # noqa: ANN401
        made.append(_OnPage(native, 2, _starved))  # every child, elevated or not
        return made[-1]

    passes.wrap = wrap
    counts = passes.run(**ONE_PAGE)
    held = _progress(passes, key, 2)
    assert made[-1].elevated == [(2, 2)]  # the normal child's hold, then at once elevated
    assert counts["held_memory_elevated_retry"] == 1
    assert (held.held, held.elevate) == (HELD_MEMORY, True)
    assert held.not_before is not None and held.not_before > passes.now  # backed off
    row = passes.store.rows[key]
    assert (row["status"], row["failures"]) == ("partial", 0)
    for _ in range(3):
        passes.now = held.not_before
        before = len(made)
        counts = passes.run(**ONE_PAGE)
        assert len(made) == before + 1
        assert made[-1].windows == [(2, 2)] and made[-1].elevated == [(2, 2)]
        assert counts["held_memory_elevated_retry"] == 1
        assert counts["page_render_failed_settled"] == 0
        held = _progress(passes, key, 2)
        assert held.not_before is not None


def test_the_elevate_flag_round_trips_and_is_optional() -> None:
    page = PageProgress(page=3, held=HELD_MEMORY, elevate=True)
    assert PageProgress.from_json(page.to_json()) == page
    legacy = {key: value for key, value in page.to_json().items() if key != "elevate"}
    assert PageProgress.from_json(legacy).elevate is False
    with pytest.raises(ValueError, match="progress"):
        PageProgress.from_json({**page.to_json(), "elevate": 1})


# --- item 3: an image over the decode budget is held, then decoded elevated ------------------


def _image(tmp_path: Path) -> Path:
    path = tmp_path / "sheet.png"
    _sheet("L", (700, 400), 255, 0).save(path)
    return path


def _window(path: Path, tmp_path: Path, render_bytes: int | None) -> ExtractionResult:
    return images.extract_image(
        path,
        TILED,
        PassAllowance(10, 100),
        GrayOcr(),
        None,
        ProtectedScratch(tmp_path / "s"),
        (1, 1),
        render_bytes=render_bytes,
    )


@pytest.mark.parametrize("layout", ["wrapper", "pillow"])
def test_an_image_over_the_budget_is_held_and_decoded_with_it_lifted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    path = _image(tmp_path) if layout == "wrapper" else _rgba_tiff(tmp_path / "s.tif", (700, 400))
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", 1)
    held = _window(path, tmp_path, None)
    assert (held.status, held.reason, held.gaps, held.done_through) == (
        JobStatus.PARTIAL,
        HELD_MEMORY,
        (),
        0,
    )
    assert held.progress == PageProgress(page=1) and held.retry
    assert ("image_over_budget_held", 1) in held.ocr_events
    lifted = _window(path, tmp_path, 0)  # elevated, no cap
    assert (lifted.status, lifted.gaps) == (JobStatus.STAGED, ())
    # Over even an elevated cap above 0 (WP-PDI-20e): held again, never settled.
    capped = _window(path, tmp_path, 1)
    assert (capped.reason, capped.gaps, capped.done_through) == (HELD_MEMORY, (), 0)
    assert capped.progress == PageProgress(page=1) and capped.retry
    assert ("image_over_budget_elevated_held", 1) in capped.ocr_events


def test_an_elevated_extraction_carries_the_lifted_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _image(tmp_path)
    monkeypatch.setattr(images, "MAX_RENDER_BYTES", 1)
    native = NativeExtractors(ocr=GrayOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    allowance = PassAllowance(10, 100)
    normal = native.extract(path, "image", TILED, allowance, None, (1, 1))
    assert normal.reason == HELD_MEMORY
    elevated = native.extract(path, "image", TILED, allowance, None, (1, 1), elevated=True)
    assert elevated.status is JobStatus.STAGED
    capped = NativeExtractors(
        ocr=GrayOcr(), scratch=ProtectedScratch(tmp_path / "s"), elevated_render_bytes=1
    )
    held = capped.extract(path, "image", TILED, allowance, None, (1, 1), elevated=True)
    assert (held.reason, held.gaps) == (HELD_MEMORY, ())


def test_the_child_request_names_the_elevation_and_its_render_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = ProtectedScratch(tmp_path / "iso")
    scratch.prepare()
    isolated = IsolatedExtractors(
        ocr=TesseractOcr("tesseract-absent-in-this-test"),
        tesseract="tesseract",
        ocr_timeout_seconds=10.0,
        scratch=scratch,
        child=ChildLimits(seconds=120.0, elevated_render_bytes=5 * 1024**3),
    )
    seen: list[dict[str, Any]] = []

    def spawn(request: bytes) -> str:
        seen.append(json.loads(request))
        return "extraction_timeout"

    monkeypatch.setattr(isolated, "_spawn", spawn)
    source = tmp_path / "sheet.png"
    source.write_bytes(b"\x89PNG")
    isolated.extract(source, "image", DEFAULTS, PassAllowance(1, 1), None, (1, 1), elevated=True)
    isolated.extract(source, "image", DEFAULTS, PassAllowance(1, 1), None, (1, 1))
    assert [(r["elevated"], r["elevated_render_bytes"]) for r in seen] == [
        (True, 5 * 1024**3),
        (False, 5 * 1024**3),
    ]


def test_the_child_hands_the_elevation_and_budget_to_its_extractors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, bool]] = []

    class Recording:
        def __init__(
            self,
            *,
            ocr: object,
            scratch: object,
            elevated_render_bytes: int,
            passwords: object = None,
            mpxj: object = None,
            office: object = None,
        ) -> None:
            self.render = elevated_render_bytes
            assert passwords is None  # WP-PDI-22: no password file in the request
            # WP-PDI-25: no converter paths in the request: none is available.
            assert mpxj is not None and not mpxj.available  # type: ignore[attr-defined]
            assert office is not None and not office.available  # type: ignore[attr-defined]

        def extract(self, *args: object, elevated: bool = False, **kwargs: object) -> object:
            calls.append((self.render, elevated))
            return ExtractionResult(JobStatus.STAGED, None)

    monkeypatch.setattr(extractors, "NativeExtractors", Recording)
    result = tmp_path / "result.json"
    result.write_bytes(b"")
    request: dict[str, object] = {
        "limits": asdict(DEFAULTS),
        "allowance": {"pages": 1, "ocr_pages": 1, "used_pages": 0, "used_ocr_pages": 0},
        "scratch": str(tmp_path),
        "path": str(tmp_path / "sheet.png"),
        "extractor_id": "image",
        "result": str(result),
        "ocr_version": None,
        "heartbeat_fd": -1,
        "window": [1, 1],
        "elevated": True,
        "elevated_render_bytes": 7,
    }
    assert child._extract(request) == 0
    assert calls == [(7, True)]
    assert json.loads(result.read_text())["status"] == "staged"


def test_the_elevated_render_setting_is_validated_and_wired() -> None:
    from pydantic import ValidationError

    from my_pa.bootstrap import settings as settings_module
    from my_pa.bootstrap.project_document_extraction import child_limits
    from my_pa.bootstrap.settings import Settings

    assert settings_module._NORMAL_RENDER_MB * 1024 * 1024 == MAX_RENDER_BYTES
    database = "postgresql+psycopg://user@db.invalid/my_pa"
    assert child_limits(Settings(database_url=database)).elevated_render_bytes == 0
    with pytest.raises(ValidationError, match="ELEVATED_RENDER_MB must be 0"):
        Settings(database_url=database, pdi_extraction_elevated_render_mb=512)
    wired = child_limits(Settings(database_url=database, pdi_extraction_elevated_render_mb=4096))
    assert wired.elevated_render_bytes == 4096 * 1024 * 1024


# --- item 4: an extreme aspect ratio is planned smaller, or held, never settled --------------

#: A 1:300 page (10 x 3000 pt): at 200 dpi 28 x 8334 pixels.
NARROW = scanned_pdf([10.0], height=3000.0)
#: No grid of at most `MAX_TILES` fits it at 200 dpi (298 strips); at 180 dpi 235 do.
STRIPS = replace(DEFAULTS, max_ocr_pixels=800, ocr_tile_pixels=800, ocr_tile_overlap=0)
#: Not even at 70 dpi.
UNPLANNABLE = replace(DEFAULTS, max_ocr_pixels=100, ocr_tile_pixels=100, ocr_tile_overlap=0)


def _narrow(tmp_path: Path, limits: ExtractionLimits) -> tuple[ExtractionResult, PageOcr]:
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path = tmp_path / "s" / "capture-narrow.pdf"
    path.write_bytes(NARROW)
    ocr = PageOcr(FakeMonotonic())
    allowance = PassAllowance(pages=10, ocr_pages=1000)
    return pdf_module.extract_pdf(path, limits, allowance, ocr, scratch, None, (1, 1)), ocr


def test_a_1_to_300_page_is_planned_at_a_reduced_scale(tmp_path: Path) -> None:
    result, ocr = _narrow(tmp_path, STRIPS)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert ("page_plan_reduced_scale", 1) in result.ocr_events
    widths = {size[0] for size in ocr.calls}
    assert widths == {25}  # one strip wide, at 180 dpi
    assert len(ocr.calls) <= 256


def test_a_page_no_plan_fits_even_at_the_least_legible_scale_is_held(tmp_path: Path) -> None:
    result, ocr = _narrow(tmp_path, UNPLANNABLE)
    assert (result.status, result.reason, result.gaps, result.done_through) == (
        JobStatus.PARTIAL,
        HELD_PLAN,
        (),
        0,
    )
    assert result.progress == PageProgress(page=1) and result.retry
    assert ("page_plan_held", 1) in result.ocr_events
    assert ocr.calls == []
    assert pdf_module.MIN_LEGIBLE_DPI == 70


def _texted_around_narrow() -> bytes:
    """Pages 1 and 3 with a text layer, page 2 the 1:300 scan between them."""
    import io

    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, invariant=1)
    for number, size in enumerate(((300.0, 400.0), (10.0, 3000.0), (300.0, 400.0)), start=1):
        pdf.setPageSize(size)
        if number == 2:
            pdf.rect(1, 10, 5, 20, fill=1)
        else:
            pdf.drawString(10, 200, f"Synthetic text layer of page {number}, long enough.")
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def test_a_held_plan_page_is_shown_and_never_settled(passes: Passes) -> None:
    key = passes.add("A/narrow.pdf", _texted_around_narrow())
    for _ in range(3):
        counts = passes.run(**ONE_PAGE, limits=UNPLANNABLE)
        row = passes.store.rows[key]
        assert (row["status"], row["reason"], row["failures"]) == ("partial", "pages_pending", 0)
        assert "pages 2: pending" in row["gaps"] and "pages 2: held_plan" in row["gaps"]
        assert not any("page_render_failed" in gap for gap in row["gaps"])
        assert counts["page_render_failed_settled"] == 0
        assert counts["page_plan_held"] == 1 and counts["held_plan"] == 1
        passes.now = row["next_attempt_at"] or passes.now
    assert _progress(passes, key, 2).held == HELD_PLAN


def test_an_image_page_no_plan_fits_is_held_not_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(images, "image_plan", lambda *_args: None)
    result = _window(_image(tmp_path), tmp_path, None)
    assert (result.status, result.reason, result.gaps, result.done_through) == (
        JobStatus.PARTIAL,
        HELD_PLAN,
        (),
        0,
    )
    assert result.progress == PageProgress(page=1)
    assert ("image_plan_held", 1) in result.ocr_events

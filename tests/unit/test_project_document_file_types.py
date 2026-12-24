"""WP-NIX-6: the failing file types, resolved. Synthetic files only.

Owner direction 2026-12-23: resolve what the native register could not read.
Non-documents are labelled (video and audio as media, never transcribed);
a file whose bytes are another format than its name says is read by the reader
of what it is; HEIC photos are converted and OCR'd; a job failed only on limits
before a limit only deferred is reopened once; chart, SmartArt, threaded
comment and text-box text is read; a huge "viewer" HTML page is streamed; a
large `.zip` is read member by member.
"""

from __future__ import annotations

import io
import stat
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest

from my_pa.application.project_document_extraction import ExtractionSettings
from my_pa.domain.project_documents.extraction import (
    APPLICATION_DATA,
    INCOMPLETE_DOWNLOAD,
    MEDIA_FORMAT,
    MEDIA_SIGNATURE,
    NOW_READ_PART_CODES,
    SHORTCUT_FILE,
    TAKEOFF_PROJECT_FORMAT,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PassAllowance,
    content_signature,
    due,
    select_extractor,
)
from my_pa.infrastructure.document_extraction import markup
from my_pa.infrastructure.document_extraction.convert import Converter
from my_pa.infrastructure.document_extraction.engines import (
    Engines,
    HeifTool,
    LibreOffice,
    MpxjTool,
)
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from tests.unit.pdi_converter_harness import FakeRunner, LocalConverter
from tests.unit.test_project_document_extraction import (
    ANS,
    OFFICE,
    FakeOcr,
    docx,
    package,
    png,
    pptx,
    rels,
    xlsx,
)

NOW: Final = datetime(2026, 12, 23, 12, tzinfo=UTC)
LIMITS: Final = ExtractionLimits()
#: ISO base media headers: an iPhone HEIC photo and a QuickTime movie.
HEIC_HEAD: Final = bytes.fromhex("00000024667479706865696300000000") + b"\x00" * 64
MOV_HEAD: Final = bytes.fromhex("00000014667479707174202000000000") + b"\x00" * 64
CHART_NS: Final = "http://schemas.openxmlformats.org/drawingml/2006/chart"
DGM_NS: Final = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
TC_NS: Final = "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments"
XDR_NS: Final = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"


def _read(
    tmp_path: Path,
    name: str,
    data: bytes,
    *,
    ocr: FakeOcr | None = None,
    converter: Converter | None = None,
) -> ExtractionResult:
    path = tmp_path / name
    path.write_bytes(data)
    extractor, _ = select_extractor(name, extended=True)
    native = NativeExtractors(
        ocr=ocr or FakeOcr(),
        scratch=ProtectedScratch(tmp_path / "scratch"),
        converter=converter,
    )
    return native.extract(
        path, extractor.extractor_id, LIMITS, PassAllowance(pages=1000, ocr_pages=1000)
    )


# --- routing and labels ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "extractor", "reason"),
    [
        ("IMG_0001.MOV", "none", MEDIA_FORMAT),
        ("walkthrough.mp4", "none", MEDIA_FORMAT),
        ("memo.m4a", "none", MEDIA_FORMAT),
        ("Project - Shortcut.lnk", "none", SHORTCUT_FILE),
        ("Unconfirmed 123.crdownload", "none", INCOMPLETE_DOWNLOAD),
        ("Takeoff - Units.osp", "none", TAKEOFF_PROJECT_FORMAT),
        ("photo.HEIC", "heif", None),
        ("scan.jfif", "image", None),
        ("elemtable.0001.dat", "appdata", None),
        ("plan.dwg", "none", "drawing_format"),
    ],
)
def test_non_documents_are_labelled_and_new_formats_routed(
    name: str, extractor: str, reason: str | None
) -> None:
    chosen, why = select_extractor(name, extended=True)
    assert (chosen.extractor_id, why) == (extractor, reason)


def test_labels_apply_only_with_the_extended_formats() -> None:
    chosen, why = select_extractor("IMG_0001.MOV")
    assert (chosen.extractor_id, why) == ("none", "unknown_format")


def test_the_unread_profile_is_v2_so_every_unread_file_takes_todays_reason() -> None:
    chosen, _ = select_extractor("clip.mov", extended=True)
    assert chosen.version == "pdi-none-v2"


@pytest.mark.parametrize(
    ("head", "found"),
    [
        (b"%PDF-1.7\n", "pdf"),
        (png(2, 2), "image"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image"),
        (b"II*\x00\x08\x00\x00\x00", "image"),
        (b"GIF89a\x01\x00\x01\x00", "gif"),
        (HEIC_HEAD, "heif"),
        (MOV_HEAD, MEDIA_SIGNATURE),
        (b"RIFF\x00\x00\x00\x00AVI LIST", MEDIA_SIGNATURE),
        (b"ID3\x03\x00", MEDIA_SIGNATURE),
        (b"PK\x03\x04", None),
        (b"plain text", None),
    ],
)
def test_the_content_signature_names_what_the_bytes_are(head: bytes, found: str | None) -> None:
    assert content_signature(head[:16]) == found


# --- reopened once --------------------------------------------------------------------


def test_a_job_failed_only_on_limits_is_reopened_once() -> None:
    assert due(
        JobStatus.FAILED, None, "retries_exhausted", now=NOW, ocr_available=True, limit_failure=True
    )
    assert not due(JobStatus.FAILED, None, "retries_exhausted", now=NOW, ocr_available=True)
    assert not due(
        JobStatus.FAILED, None, "malformed", now=NOW, ocr_available=True, limit_failure=True
    )


@pytest.mark.parametrize("code", sorted(NOW_READ_PART_CODES))
def test_a_partial_job_with_a_part_read_now_is_due_once(code: str) -> None:
    assert due(JobStatus.PARTIAL, None, code, now=NOW, ocr_available=True)
    gaps = (f"'Bid Level': {code}",)
    assert due(
        JobStatus.PARTIAL, None, "macros_not_executed", now=NOW, ocr_available=True, gaps=gaps
    )
    unreadable = (f"'Bid Level': {code.replace('_not_extracted', '_unreadable')}",)
    assert not due(
        JobStatus.PARTIAL, None, "chart_unreadable", now=NOW, ocr_available=True, gaps=unreadable
    )


# --- misnamed files, HEIC, media ------------------------------------------------------


def test_a_pdf_named_file_that_is_a_png_is_ocrd_as_the_image_it_is(tmp_path: Path) -> None:
    ocr = FakeOcr()
    result = _read(tmp_path, "Drawing.pdf", png(40, 30), ocr=ocr)
    assert result.status is JobStatus.STAGED
    assert [unit.locator for unit in result.units] == ["image"]
    assert ocr.calls


def test_a_jpg_holding_video_is_labelled_media(tmp_path: Path) -> None:
    result = _read(tmp_path, "IMG_0002.JPG", MOV_HEAD)
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, MEDIA_FORMAT)


def test_an_unrecognised_mismatch_still_fails_as_before(tmp_path: Path) -> None:
    result = _read(tmp_path, "notes.pdf", b"just some text, not a pdf")
    assert (result.status, result.reason) == (JobStatus.FAILED, "content_type_mismatch")


def _heif_converter(tmp_path: Path, *, several: bool = False) -> tuple[LocalConverter, FakeRunner]:
    program = tmp_path / "heif-convert"
    program.write_text("#!/bin/sh\nexit 0\n")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)

    def act(argv: list[str], _home: Path) -> None:
        target = Path(argv[2])
        if several:
            target = target.with_name(f"{target.stem}-1{target.suffix}")
        target.write_bytes(png(40, 30))

    runner = FakeRunner(act)
    engines = Engines(MpxjTool(None, None), LibreOffice(None), HeifTool(str(program)))
    return LocalConverter(engines, runner), runner


@pytest.mark.parametrize("name", ["IMG_1234.HEIC", "DWRQ0001.JPG"])
def test_a_heic_photo_is_converted_and_ocrd(tmp_path: Path, name: str) -> None:
    converter, runner = _heif_converter(tmp_path)
    result = _read(tmp_path, name, HEIC_HEAD, converter=converter)
    assert result.status is JobStatus.STAGED
    assert [unit.locator for unit in result.units] == ["image"]
    [(argv, _seconds, _home)] = runner.calls
    assert argv[0].endswith("heif-convert") and argv[1].endswith("document.heic")


def test_a_heic_with_several_images_keeps_the_first(tmp_path: Path) -> None:
    converter, _runner = _heif_converter(tmp_path, several=True)
    result = _read(tmp_path, "burst.heic", HEIC_HEAD, converter=converter)
    assert result.status is JobStatus.STAGED


def test_a_heic_waits_without_the_converter(tmp_path: Path) -> None:
    result = _read(tmp_path, "IMG_1234.HEIC", HEIC_HEAD)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "converter_unavailable")


def test_the_engine_reports_libheif_only_when_installed(tmp_path: Path) -> None:
    assert "libheif" not in Engines(MpxjTool(None, None), LibreOffice(None)).versions()
    converter, _ = _heif_converter(tmp_path)
    assert "libheif" in converter.versions()


# --- application data -----------------------------------------------------------------


def test_a_binary_dat_is_application_data_and_a_text_dat_is_read(tmp_path: Path) -> None:
    binary = _read(
        tmp_path, "elemtable.0001.dat", b"\x00" * 8 + b"\x1f\x8b\x08" + bytes(range(200))
    )
    assert (binary.status, binary.reason) == (JobStatus.UNSUPPORTED, APPLICATION_DATA)
    text = _read(tmp_path, "export.dat", b"ROOM,AREA\n101,250\n")
    assert text.status is JobStatus.STAGED


# --- OOXML parts read now ---------------------------------------------------------------


def _chart(title: str, name: str, cats: list[str], vals: list[str]) -> str:
    points = "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(cats))
    numbers = "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(vals))
    return (
        f'<c:chartSpace xmlns:c="{CHART_NS}" xmlns:a="{ANS}"><c:chart>'
        f"<c:title><c:tx><c:rich><a:p><a:r><a:t>{title}</a:t></a:r></a:p></c:rich></c:tx></c:title>"
        "<c:plotArea><c:barChart><c:ser>"
        f'<c:tx><c:strRef><c:strCache><c:pt idx="0"><c:v>{name}</c:v></c:pt></c:strCache>'
        "</c:strRef></c:tx>"
        f"<c:cat><c:strRef><c:strCache>{points}</c:strCache></c:strRef></c:cat>"
        f"<c:val><c:numRef><c:numCache>{numbers}</c:numCache></c:numRef></c:val>"
        "</c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>"
    )


def _parts(data: bytes) -> dict[str, str | bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def _workbook_with_extras(chart: str) -> bytes:
    base = xlsx('<row r="1"><c r="A1" t="inlineStr"><is><t>Trade</t></is></c></row>')
    parts = _parts(base)
    parts["xl/worksheets/_rels/sheet1.xml.rels"] = rels(
        [
            (
                "rId1",
                "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment",
                "../threadedComments/threadedComment1.xml",
            ),
            ("rId2", f"{OFFICE}/drawing", "../drawings/drawing1.xml"),
        ]
    )
    parts["xl/threadedComments/threadedComment1.xml"] = (
        f'<ThreadedComments xmlns="{TC_NS}">'
        '<threadedComment ref="B2" id="{1}"><text>Confirm the allowance</text></threadedComment>'
        '<threadedComment ref="B2" id="{2}" parentId="{1}"><text>Confirmed</text>'
        "</threadedComment></ThreadedComments>"
    )
    parts["xl/drawings/drawing1.xml"] = (
        f'<xdr:wsDr xmlns:xdr="{XDR_NS}" xmlns:a="{ANS}"><xdr:twoCellAnchor><xdr:sp><xdr:txBody>'
        "<a:p><a:r><a:t>Note: excludes </a:t></a:r><a:r><a:t>permits</a:t></a:r></a:p>"
        "</xdr:txBody></xdr:sp></xdr:twoCellAnchor></xdr:wsDr>"
    )
    parts["xl/drawings/_rels/drawing1.xml.rels"] = rels(
        [("rId1", f"{OFFICE}/chart", "../charts/chart1.xml")]
    )
    parts["xl/charts/chart1.xml"] = chart
    return package(parts)


def test_xlsx_threaded_comments_text_boxes_and_charts_are_read(tmp_path: Path) -> None:
    chart = _chart("Cost by trade", "Budget", ["Concrete", "Steel"], ["100", "250"])
    result = _read(tmp_path, "Budget.xlsx", _workbook_with_extras(chart))
    assert result.status is JobStatus.STAGED, result.gaps
    found = {unit.locator: unit.text for unit in result.units}
    assert found["'Bid Level' threaded comments"] == "B2: Confirm the allowance\nB2: Confirmed"
    assert found["'Bid Level' drawing text"] == "Note: excludes permits"
    assert found["'Bid Level' chart 1"] == (
        "title: Cost by trade\nBudget: Concrete = 100; Steel = 250"
    )
    # The new units come after every sheet unit, so no earlier ordinal moves.
    assert [unit.locator for unit in result.units][-3:] == [
        "'Bid Level' threaded comments",
        "'Bid Level' drawing text",
        "'Bid Level' chart 1",
    ]
    assert not any(code in gap for gap in result.gaps for code in NOW_READ_PART_CODES)


def test_an_unparseable_chart_is_a_settled_unreadable_gap(tmp_path: Path) -> None:
    result = _read(tmp_path, "Budget.xlsx", _workbook_with_extras("<c:chartSpace"))
    assert result.status is JobStatus.PARTIAL
    assert any(gap.endswith("chart_unreadable") for gap in result.gaps)
    assert not due(
        result.status, None, result.reason, now=NOW, ocr_available=True, gaps=result.gaps
    )


def test_pptx_charts_and_smartart_are_read_per_slide(tmp_path: Path) -> None:
    base = pptx([("Schedule", None)])
    parts = _parts(base)
    parts["ppt/slides/_rels/slide1.xml.rels"] = rels(
        [
            ("rId1", f"{OFFICE}/chart", "../charts/chart1.xml"),
            ("rId2", f"{OFFICE}/diagramData", "../diagrams/data1.xml"),
        ]
    )
    parts["ppt/charts/chart1.xml"] = _chart("Progress", "Done", ["Q1"], ["40"])
    parts["ppt/diagrams/data1.xml"] = (
        f'<dgm:dataModel xmlns:dgm="{DGM_NS}" xmlns:a="{ANS}"><dgm:ptLst>'
        "<dgm:pt><dgm:t><a:p><a:r><a:t>Design</a:t></a:r></a:p></dgm:t></dgm:pt>"
        "<dgm:pt><dgm:t><a:p><a:r><a:t>Build</a:t></a:r></a:p></dgm:t></dgm:pt>"
        "</dgm:ptLst></dgm:dataModel>"
    )
    result = _read(tmp_path, "Update.pptx", package(parts))
    found = {unit.locator: unit.text for unit in result.units}
    assert found["slide 1 chart 1"] == "title: Progress\nDone: Q1 = 40"
    assert found["slide 1 smartart 1"] == "Design\nBuild"
    assert result.status is JobStatus.STAGED, result.gaps


def test_a_docx_chart_is_read(tmp_path: Path) -> None:
    base = docx("<w:p><w:r><w:t>Body</w:t></w:r></w:p>")
    parts = _parts(base)
    parts["word/_rels/document.xml.rels"] = rels([("rId1", f"{OFFICE}/chart", "charts/chart1.xml")])
    parts["word/charts/chart1.xml"] = _chart("Cash flow", "Spend", ["Jan"], ["10"])
    result = _read(tmp_path, "Report.docx", package(parts))
    found = {unit.locator: unit.text for unit in result.units}
    assert found["document chart 1"] == "title: Cash flow\nSpend: Jan = 10"


# --- streamed HTML, large zips -----------------------------------------------------------


def test_a_huge_viewer_page_is_streamed_to_the_same_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = (
        "<html><head><title>Team Viewer</title><style>b{}</style></head><body>"
        "<h1>Project Team</h1><script>var model='" + "x" * 200_000 + "</p>';</script>"
        "<table><tr><td>Owner</td><td>Moss</td></tr></table></body></html>"
    ).encode()
    whole = _read(tmp_path, "small.html", page)
    monkeypatch.setattr(markup, "STREAM_HTML_BYTES", 1024)
    monkeypatch.setattr(markup, "_STREAM_CHUNK", 777)
    streamed = _read(tmp_path, "viewer.html", page)
    assert streamed.status is JobStatus.STAGED
    assert [u.text for u in streamed.units] == [u.text for u in whole.units]
    assert "Owner | Moss" in "\n".join(u.text for u in streamed.units)


def test_a_zip_is_read_up_to_the_large_file_limit() -> None:
    settings = ExtractionSettings()
    assert settings.file_limit_for("zip") == settings.paged_max_file_bytes
    assert settings.file_limit_for("html") == settings.file_byte_limit

"""WP-PDI-10: the pure extraction rules and the native extractors (PDI-PLAT-21).

FAST tier: every document is SYNTHETIC and generated here (PDFs with reportlab,
OOXML packages with `zipfile`, images as hand-written PGM/PNG bytes), including
the adversarial cases: a zip bomb, a DTD/entity package, an encrypted PDF and
OOXML, a huge sheet, malformed files. OCR runs through a fake engine here; the
real `tesseract` adapter has its own tests, skipped when the binary is absent.
"""

from __future__ import annotations

import io
import shutil
import struct
import zipfile
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol

import pytest

from my_pa.domain.project_documents.extraction import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    EXTRACTORS,
    BudgetWaitError,
    Candidate,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrPage,
    PassAllowance,
    Unit,
    UnitCollector,
    backoff,
    decode_text,
    due,
    page_ranges,
    schedule,
    select_extractor,
    stage,
)
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import (
    CaptureTooLargeError,
    ProtectedScratch,
)
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr, parse_tsv

NOW: Final = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
LIMITS: Final = ExtractionLimits()


class FakeOcr:
    """Recognises every image as one fixed line; or is absent."""

    def __init__(self, *, available: bool = True, text: str = "SCANNED SYNTHETIC TEXT") -> None:
        self._available = available
        self.text = text
        self.calls: list[tuple[Path, int | None]] = []

    @property
    def available(self) -> bool:
        return self._available

    @property
    def version(self) -> str | None:
        return "fake-ocr 1.0" if self._available else None

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:
        assert image.exists()
        self.calls.append((image, page))
        return OcrPage(self.text, 91.5)


# --- synthetic documents --------------------------------------------------------------


def pdf_bytes(pages: list[str | None], *, encrypt: str | None = None) -> bytes:
    """One page per entry: its text, or `None` for a page with only a drawn box (no text)."""
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    encryption = StandardEncryption(encrypt, canPrint=1) if encrypt else None
    pdf = canvas.Canvas(buffer, invariant=1, encrypt=encryption)
    for text in pages:
        if text is None:
            pdf.rect(100, 100, 200, 200, fill=1)
        else:
            pdf.drawString(72, 720, text)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def package(parts: dict[str, str | bytes], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def rels(entries: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f'<Relationship Id="{rid}" Type="{kind}" Target="{target}"/>'
        for rid, kind, target in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns='
        f'"http://schemas.openxmlformats.org/package/2006/relationships">{body}</Relationships>'
    )


OFFICE: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WNS: Final = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SNS: Final = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
PNS: Final = "http://schemas.openxmlformats.org/presentationml/2006/main"
ANS: Final = "http://schemas.openxmlformats.org/drawingml/2006/main"


def docx(body: str, *, prolog: str = "") -> bytes:
    document = (
        f'<?xml version="1.0" encoding="UTF-8"?>{prolog}<w:document xmlns:w="{WNS}">'
        f"<w:body>{body}</w:body></w:document>"
    )
    return package(
        {
            "_rels/.rels": rels([("rId1", f"{OFFICE}/officeDocument", "word/document.xml")]),
            "word/document.xml": document,
        }
    )


def para(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def xlsx(rows: str, *, shared: list[str] | None = None, sheet: str = "Bid Level") -> bytes:
    parts: dict[str, str | bytes] = {
        "_rels/.rels": rels([("rId1", f"{OFFICE}/officeDocument", "xl/workbook.xml")]),
        "xl/workbook.xml": (
            f'<workbook xmlns="{SNS}" xmlns:r="{OFFICE}"><sheets>'
            f'<sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": rels(
            [
                ("rId1", f"{OFFICE}/worksheet", "worksheets/sheet1.xml"),
                ("rId2", f"{OFFICE}/sharedStrings", "sharedStrings.xml"),
            ]
        ),
        "xl/worksheets/sheet1.xml": (
            f'<worksheet xmlns="{SNS}"><sheetData>{rows}</sheetData></worksheet>'
        ),
    }
    strings = "".join(f"<si><t>{value}</t></si>" for value in shared or [])
    parts["xl/sharedStrings.xml"] = f'<sst xmlns="{SNS}">{strings}</sst>'
    return package(parts)


def pptx(slides: list[tuple[str, str | None]]) -> bytes:
    parts: dict[str, str | bytes] = {
        "_rels/.rels": rels([("rId1", f"{OFFICE}/officeDocument", "ppt/presentation.xml")]),
    }
    ids = "".join(f'<p:sldId id="{256 + n}" r:id="rId{n}"/>' for n in range(1, len(slides) + 1))
    parts["ppt/presentation.xml"] = (
        f'<p:presentation xmlns:p="{PNS}" xmlns:r="{OFFICE}"><p:sldIdLst>{ids}</p:sldIdLst>'
        "</p:presentation>"
    )
    parts["ppt/_rels/presentation.xml.rels"] = rels(
        [(f"rId{n}", f"{OFFICE}/slide", f"slides/slide{n}.xml") for n in range(1, len(slides) + 1)]
    )
    for n, (text, notes) in enumerate(slides, start=1):
        parts[f"ppt/slides/slide{n}.xml"] = (
            f'<p:sld xmlns:p="{PNS}" xmlns:a="{ANS}"><a:p><a:r><a:t>{text}</a:t></a:r></a:p>'
            "</p:sld>"
        )
        if notes is not None:
            parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = rels(
                [("rId1", f"{OFFICE}/notesSlide", f"../notesSlides/notesSlide{n}.xml")]
            )
            parts[f"ppt/notesSlides/notesSlide{n}.xml"] = (
                f'<p:notes xmlns:p="{PNS}" xmlns:a="{ANS}"><a:p><a:r><a:t>{notes}</a:t></a:r>'
                "</a:p></p:notes>"
            )
    return package(parts)


def png(width: int, height: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class Extract(Protocol):
    def __call__(
        self,
        name: str,
        data: bytes,
        *,
        ocr: FakeOcr | None = ...,
        limits: ExtractionLimits = ...,
        allowance: PassAllowance | None = ...,
    ) -> ExtractionResult: ...


@pytest.fixture
def extract(tmp_path: Path) -> Extract:
    def run(
        name: str,
        data: bytes,
        *,
        ocr: FakeOcr | None = None,
        limits: ExtractionLimits = LIMITS,
        allowance: PassAllowance | None = None,
    ) -> ExtractionResult:
        path = tmp_path / name
        path.write_bytes(data)
        extractor, _ = select_extractor(name)
        native = NativeExtractors(
            ocr=ocr or FakeOcr(available=False), scratch=ProtectedScratch(tmp_path / "scratch")
        )
        return native.extract(
            path,
            extractor.extractor_id,
            limits,
            allowance or PassAllowance(pages=10_000, ocr_pages=10_000),
        )

    return run


# --- extractor selection ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "extractor", "reason"),
    [
        ("A/Spec.PDF", "pdf", None),
        ("Letter.docx", "docx", None),
        ("Bid.xlsx", "xlsx", None),
        ("Deck.pptx", "pptx", None),
        ("notes.md", "text", None),
        ("rows.csv", "text", None),
        ("mail.eml", "eml", None),
        ("scan.TIFF", "image", None),
        ("old.doc", "none", "legacy_binary_format"),
        ("book.xls", "none", "legacy_binary_format"),
        ("macro.xlsm", "none", "macro_enabled_format"),
        ("macro.docm", "none", "macro_enabled_format"),
        ("binary.xlsb", "none", "binary_workbook_format"),
        ("Plan.dwg", "none", "drawing_format"),
        ("model.rvt", "none", "drawing_format"),
        ("noextension", "none", "unknown_format"),
        (".hidden", "none", "unknown_format"),
    ],
)
def test_an_extractor_is_chosen_by_name_and_unsupported_formats_say_why(
    name: str, extractor: str, reason: str | None
) -> None:
    chosen, unsupported = select_extractor(name)
    assert chosen.extractor_id == extractor
    assert unsupported == reason


def test_every_profile_is_versioned() -> None:
    for extractor in EXTRACTORS.values():
        assert extractor.version == f"pdi-{extractor.extractor_id}-v1"


# --- PDF ----------------------------------------------------------------------------------


def test_a_pdf_text_layer_is_extracted_per_page(extract: Extract) -> None:
    result = extract(
        "a.pdf", pdf_bytes(["Synthetic page one body text", "Page two synthetic body text"])
    )
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.method) for u in result.units] == [
        ("page 1", "pdf_text_layer"),
        ("page 2", "pdf_text_layer"),
    ]
    assert "Synthetic page one" in result.units[0].text
    assert (result.total_units, result.inspected_units, result.pages) == (2, 2, 2)


def test_a_page_without_text_goes_to_ocr(extract: Extract) -> None:
    ocr = FakeOcr()
    result = extract("a.pdf", pdf_bytes(["Synthetic page one body text", None]), ocr=ocr)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.method, u.confidence) for u in result.units] == [
        ("page 1", "pdf_text_layer", None),
        ("page 2", "ocr_tesseract", 91.5),
    ]
    assert len(ocr.calls) == 1
    assert ocr.calls[0][0].suffix == ".pgm"
    assert result.ocr_pages == 1
    # The rendered page image lived only in scratch: nothing is left behind.
    assert not list(ocr.calls[0][0].parent.iterdir())


def test_without_an_ocr_engine_a_scanned_page_is_a_retried_gap_never_faked(
    extract: Extract,
) -> None:
    result = extract("a.pdf", pdf_bytes(["Synthetic page one body text", None, None]))
    assert result.status is JobStatus.PARTIAL
    assert result.reason == "ocr_engine_unavailable"
    assert result.retry is True
    assert result.gaps == ("pages 2-3: ocr_engine_unavailable",)
    assert [u.locator for u in result.units] == ["page 1"]


def test_an_encrypted_pdf_is_unsupported(extract: Extract) -> None:
    result = extract("a.pdf", pdf_bytes(["Secret synthetic text here"], encrypt="pw"))
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, "encrypted")
    assert result.units == ()


def test_a_pdf_with_only_an_owner_password_is_unsupported(extract: Extract) -> None:
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(
        buffer, invariant=1, encrypt=StandardEncryption("", ownerPassword="synthetic-owner")
    )
    pdf.drawString(72, 720, "Readable but restricted synthetic text")
    pdf.showPage()
    pdf.save()
    result = extract("a.pdf", buffer.getvalue())
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, "encrypted")


def test_a_malformed_or_mislabelled_pdf_fails(extract: Extract) -> None:
    assert extract("a.pdf", b"%PDF-1.7\n garbage").status is JobStatus.FAILED
    mismatch = extract("b.pdf", b"<html>not a pdf</html>")
    assert (mismatch.status, mismatch.reason) == (JobStatus.FAILED, "content_type_mismatch")


def test_pages_beyond_the_document_cap_are_a_gap(extract: Extract) -> None:
    pages: list[str | None] = [f"Synthetic body text page {n}" for n in range(1, 6)]
    result = extract("a.pdf", pdf_bytes(pages), limits=ExtractionLimits(max_document_pages=3))
    assert result.status is JobStatus.PARTIAL
    assert result.gaps == ("pages 4-5: page_limit",)
    assert len(result.units) == 3


def test_ocr_pages_beyond_the_document_ocr_cap_are_a_gap(extract: Extract) -> None:
    result = extract(
        "a.pdf",
        pdf_bytes([None, None, None]),
        ocr=FakeOcr(),
        limits=ExtractionLimits(max_document_ocr_pages=1),
    )
    assert result.status is JobStatus.PARTIAL
    assert result.gaps == ("pages 2-3: ocr_page_limit",)


def test_a_document_that_fits_a_later_pass_waits(extract: Extract) -> None:
    allowance = PassAllowance(pages=4, ocr_pages=10)
    allowance.used_pages = 3
    with pytest.raises(BudgetWaitError):
        extract("a.pdf", pdf_bytes(["One page text", "Two page text"]), allowance=allowance)


# --- OOXML --------------------------------------------------------------------------------


def test_docx_paragraphs_and_tables_have_their_own_locators(extract: Extract) -> None:
    table = (
        "<w:tbl><w:tr><w:tc>" + para("Item") + "</w:tc><w:tc>" + para("Qty") + "</w:tc></w:tr>"
        "<w:tr><w:tc>" + para("Sheet pile") + "</w:tc><w:tc>" + para("12") + "</w:tc></w:tr>"
        "</w:tbl>"
    )
    result = extract("a.docx", docx(para("Scope of work") + para("Exclusions") + table))
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        ("paragraphs 1-2", "Scope of work\nExclusions"),
        ("table 1 rows 1-2", "Item | Qty\nSheet pile | 12"),
    ]


def test_a_dtd_or_entity_is_refused(extract: Extract) -> None:
    laughs = '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
    result = extract("a.docx", docx(para("&lol2;"), prolog=laughs))
    assert (result.status, result.reason) == (JobStatus.FAILED, "xml_dtd_refused")
    bare = extract("c.docx", docx(para("plain"), prolog="<!DOCTYPE d>"))
    assert bare.reason == "xml_dtd_refused"
    external = '<!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
    assert extract("b.docx", docx(para("&x;"), prolog=external)).reason == "xml_dtd_refused"


def test_a_zip_bomb_is_refused_before_it_is_inflated(extract: Extract) -> None:
    bomb = package(
        {
            "_rels/.rels": rels([("rId1", f"{OFFICE}/officeDocument", "word/document.xml")]),
            "word/document.xml": b"\x00" * (64 * 1024 * 1024),
        }
    )
    assert len(bomb) < 1024 * 1024
    result = extract("a.docx", bomb)
    assert (result.status, result.reason) == (JobStatus.FAILED, "archive_limits_exceeded")


def test_too_many_entries_is_refused(extract: Extract) -> None:
    parts: dict[str, str | bytes] = {f"x/{n}": b"" for n in range(30)}
    result = extract("a.docx", package(parts), limits=ExtractionLimits(max_archive_entries=10))
    assert result.reason == "archive_limits_exceeded"


def test_an_encrypted_or_legacy_office_container_is_unsupported(extract: Extract) -> None:
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
    result = extract("a.xlsx", ole)
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, "encrypted")


def test_a_malformed_package_fails(extract: Extract) -> None:
    assert extract("a.docx", b"PK\x03\x04 truncated").reason == "malformed"
    assert extract("b.pptx", b"plain text").reason == "content_type_mismatch"


def test_xlsx_cached_values_and_formulas_are_recorded_never_evaluated(extract: Extract) -> None:
    rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>1250.5</v></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>Total</t></is></c>'
        '<c r="B3"><f>SUM(B2:B2)</f><v>1250.5</v></c>'
        '<c r="C3"><f>B3*2</f></c><c r="D3" t="b"><v>1</v></c></row>'
    )
    result = extract("a.xlsx", xlsx(rows, shared=["Trade", "Amount", "Electrical"]))
    assert result.status is JobStatus.STAGED
    assert len(result.units) == 1
    unit = result.units[0]
    assert unit.locator == "'Bid Level'!A1:D3"
    assert unit.text.splitlines() == [
        "A1: Trade",
        "B1: Amount",
        "A2: Electrical",
        "B2: 1250.5",
        "A3: Total",
        "B3: 1250.5 [formula: =SUM(B2:B2)]",
        "C3: [formula: =B3*2] [no cached value]",
        "D3: TRUE",
    ]


def test_a_huge_sheet_stops_at_the_document_limits(extract: Extract) -> None:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>row {n} synthetic text</t></is></c></row>'
        for n in range(1, 20_001)
    )
    limits = ExtractionLimits(max_passages=3, target_passage_chars=200)
    result = extract("a.xlsx", xlsx(rows), limits=limits)
    assert result.status is JobStatus.PARTIAL
    assert result.reason == "document_limit"
    assert len(result.units) == 3
    assert result.units[0].locator.startswith("'Bid Level'!A1:A")


def test_pptx_slides_and_notes_in_presentation_order(extract: Extract) -> None:
    result = extract("a.pptx", pptx([("Opening", "Speaker note"), ("Schedule", None)]))
    assert [(u.locator, u.text) for u in result.units] == [
        ("slide 1", "Opening"),
        ("slide 1 notes", "Speaker note"),
        ("slide 2", "Schedule"),
    ]


# --- text and e-mail ----------------------------------------------------------------------


def test_text_is_decoded_and_located_by_lines(extract: Extract) -> None:
    data = "Line one\r\nCafé line two\n".encode("cp1252")
    result = extract("a.txt", data)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [("lines 1-2", "Line one\nCafé line two")]
    assert extract("b.csv", b"a,b\x00c").reason == "binary_content"


def test_an_eml_keeps_its_subject_and_plain_body_only(extract: Extract) -> None:
    message = (
        b"From: a@example.invalid\r\nSubject: Synthetic RFI\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPlain body line\r\n"
        b"--b\r\nContent-Type: text/html\r\n\r\n<p>html</p>\r\n--b--\r\n"
    )
    result = extract("a.eml", message)
    assert [(u.locator, u.text) for u in result.units] == [
        ("subject", "Synthetic RFI"),
        ("body line 1", "Plain body line"),
    ]
    html_only = b"Subject: x\r\nContent-Type: text/html\r\n\r\n<p>only</p>\r\n"
    assert extract("b.eml", html_only).reason == "no_plain_text_body"


@pytest.mark.parametrize(
    ("data", "text", "encoding"),
    [
        (b"\xef\xbb\xbfplain", "plain", "utf-8-sig"),
        ("é".encode("utf-16-le").join([b"\xff\xfe", b""]), "é", "utf-16-le"),
        ("Café".encode(), "Café", "utf-8"),
        ("Caf\u00e9 \u2013 x".encode("cp1252"), "Caf\u00e9 \u2013 x", "cp1252"),
        (b"\x81\x8d", "\x81\x8d", "latin-1"),
    ],
)
def test_decoding_is_deterministic(data: bytes, text: str, encoding: str) -> None:
    assert decode_text(data) == (text, encoding)


# --- images -------------------------------------------------------------------------------


def test_an_image_is_ocrd_with_an_image_locator(extract: Extract) -> None:
    ocr = FakeOcr()
    result = extract("scan.png", png(40, 20), ocr=ocr)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.method) for u in result.units] == [("image", "ocr_tesseract")]
    assert result.ocr_pages == 1


def test_an_image_without_an_engine_is_deferred_and_too_large_is_a_gap(extract: Extract) -> None:
    absent = extract("scan.png", png(40, 20))
    assert (absent.status, absent.reason, absent.retry) == (
        JobStatus.DEFERRED,
        "ocr_engine_unavailable",
        True,
    )
    large = extract(
        "big.png", png(40, 20), ocr=FakeOcr(), limits=ExtractionLimits(max_ocr_pixels=10)
    )
    assert large.status is JobStatus.PARTIAL
    assert large.gaps == ("pages 1: image_too_large",)
    assert extract("x.jpg", b"not an image", ocr=FakeOcr()).reason == "content_type_mismatch"


# --- staging ------------------------------------------------------------------------------


def test_a_long_unit_splits_at_stable_offsets_with_suffixed_locators() -> None:
    text = ("word " * 30).strip()
    result = ExtractionResult(JobStatus.STAGED, units=(Unit("page 1", text, "pdf_text_layer"),))
    staged = stage(result, ExtractionLimits(max_passage_chars=60))
    assert [p.locator for p in staged.passages] == ["page 1", "page 1 #2", "page 1 #3"]
    assert "".join(p.text for p in staged.passages) == text
    assert [p.char_start for p in staged.passages] == [0, 60, 120]
    assert staged.coverage == COVERAGE_COMPLETE


def test_the_document_limits_truncate_and_say_so() -> None:
    units = tuple(Unit(f"page {n}", "x" * 50, "pdf_text_layer") for n in range(1, 5))
    staged = stage(
        ExtractionResult(JobStatus.STAGED, units=units), ExtractionLimits(max_document_chars=120)
    )
    assert [len(p.text) for p in staged.passages] == [50, 50, 20]
    assert staged.passages[-1].truncated is True
    assert staged.truncated is True
    assert staged.coverage == COVERAGE_PARTIAL
    capped = stage(
        ExtractionResult(JobStatus.STAGED, units=units), ExtractionLimits(max_passages=2)
    )
    assert len(capped.passages) == 2 and capped.coverage == COVERAGE_PARTIAL


def test_control_characters_and_nul_never_reach_a_passage() -> None:
    collector = UnitCollector(LIMITS)
    collector.add("page 1", "a\x00b\x07c\r\nd", "pdf_text_layer")
    assert collector.units[0].text == "abc\nd"
    assert collector.add("page 2", "   \n", "pdf_text_layer") is True
    assert len(collector.units) == 1


def test_a_long_locator_is_bounded_and_unique() -> None:
    units = (Unit("x" * 400, "one", "m"), Unit("x" * 399 + "y", "two", "m"))
    staged = stage(ExtractionResult(JobStatus.STAGED, units=units), LIMITS)
    assert all(len(p.locator) <= 300 for p in staged.passages)
    assert len({p.locator for p in staged.passages}) == 2


# --- scheduling, budgets, retry -----------------------------------------------------------


def candidate(
    path: str,
    *,
    drive: str = "d1",
    verified: bool = False,
    fresh: bool = False,
    status: JobStatus = JobStatus.ELIGIBLE,
    seen: int = 0,
) -> Candidate:
    return Candidate(
        project_id="prj_synthetic01",
        sha256=path.ljust(64, "0")[:64],
        extractor_id="pdf",
        extractor_version="pdi-pdf-v1",
        size=10,
        status=status,
        reason=None,
        drive_id=drive,
        path=path,
        version="fv1_" + "0" * 64,
        workspace_id="work",
        verified=verified,
        fresh=fresh,
        seen_at=NOW + timedelta(seconds=seen),
    )


def test_verified_first_then_fresh_then_backfill_with_retries_last_in_a_tier() -> None:
    ordered = schedule(
        [
            candidate("a", status=JobStatus.DEFERRED),
            candidate("b"),
            candidate("c", fresh=True),
            candidate("d", verified=True),
            candidate("e", verified=True, fresh=True),
        ]
    )
    assert [c.path for c in ordered] == ["e", "d", "c", "b", "a"]


def test_libraries_are_served_round_robin_within_a_tier() -> None:
    ordered = schedule(
        [candidate(f"a{n}", drive="big", seen=n) for n in range(4)]
        + [candidate("b0", drive="small")]
    )
    assert [c.path for c in ordered] == ["a0", "b0", "a1", "a2", "a3"]


def test_the_allowance_grants_caps_and_waits() -> None:
    allowance = PassAllowance(pages=10, ocr_pages=5)
    assert allowance.grant_pages(100, cap=4) == 4
    assert allowance.grant_pages(6, cap=8) == 6
    with pytest.raises(BudgetWaitError):
        allowance.grant_pages(1, cap=8)
    assert allowance.grant_ocr_pages(3, cap=3) == 3
    allowance.refund_ocr_pages(2)
    assert allowance.used_ocr_pages == 1


def test_backoff_doubles_and_is_capped() -> None:
    assert backoff(1, NOW) == NOW + timedelta(minutes=15)
    assert backoff(3, NOW) == NOW + timedelta(minutes=60)
    assert backoff(40, NOW) == NOW + timedelta(hours=24)


def test_what_is_due() -> None:
    later = NOW + timedelta(hours=1)
    assert due(JobStatus.ELIGIBLE, None, None, now=NOW, ocr_available=False)
    assert not due(JobStatus.STAGED, None, None, now=NOW, ocr_available=True)
    assert not due(JobStatus.DEFERRED, later, "bytes_changed", now=NOW, ocr_available=True)
    assert due(JobStatus.DEFERRED, NOW, "bytes_changed", now=NOW, ocr_available=True)
    assert due(JobStatus.PARTIAL, later, "ocr_engine_unavailable", now=NOW, ocr_available=True)
    assert not due(JobStatus.PARTIAL, NOW, "ocr_engine_unavailable", now=NOW, ocr_available=False)
    assert not due(JobStatus.PARTIAL, None, "ocr_page_limit", now=NOW, ocr_available=True)


def test_page_ranges() -> None:
    assert page_ranges([7, 1, 2, 3, 9, 10]) == "1-3, 7, 9-10"


# --- scratch and the OCR adapter ----------------------------------------------------------


def test_the_scratch_is_private_bounded_and_always_cleaned(tmp_path: Path) -> None:
    scratch = ProtectedScratch(tmp_path / "s")
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "capture-leftover").write_bytes(b"crash")
    with scratch.capture([b"ab", b"cd"], max_bytes=4) as captured:
        assert captured.path.read_bytes() == b"abcd"
        assert captured.size == 4
        assert captured.path.stat().st_mode & 0o777 == 0o600
        assert (tmp_path / "s").stat().st_mode & 0o777 == 0o700
        assert not (tmp_path / "s" / "capture-leftover").exists()
    assert list((tmp_path / "s").iterdir()) == []
    with pytest.raises(CaptureTooLargeError), scratch.capture([b"abcde"], max_bytes=4):
        pass
    assert list((tmp_path / "s").iterdir()) == []


def test_tesseract_tsv_is_read_into_lines_and_a_mean_confidence() -> None:
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "1\t1\t0\t0\t0\t0\t0\t0\t9\t9\t-1\t\n"
        "5\t1\t1\t1\t1\t1\t0\t0\t9\t9\t90\tHello\n"
        "5\t1\t1\t1\t1\t2\t0\t0\t9\t9\t80\tworld\n"
        "5\t1\t2\t1\t1\t1\t0\t0\t9\t9\t70\tNext\n"
    )
    page = parse_tsv(tsv)
    assert page.text == "Hello world\n\nNext"
    assert page.confidence == 80.0


def test_an_absent_engine_is_unavailable() -> None:
    absent = TesseractOcr("definitely-not-a-real-ocr-binary")
    assert absent.available is False
    assert absent.version is None


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed")
def test_the_real_engine_reads_a_rendered_pdf_page(tmp_path: Path) -> None:
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, invariant=1)
    pdf.setFont("Helvetica", 40)
    pdf.drawString(72, 600, "SYNTHETIC")
    pdf.showPage()
    pdf.save()
    path = tmp_path / "scan.pdf"
    path.write_bytes(buffer.getvalue())
    native = NativeExtractors(ocr=TesseractOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    result = native.extract(
        path, "pdf", ExtractionLimits(min_page_text_chars=100), PassAllowance(10, 10)
    )
    assert result.units[0].method == "ocr_tesseract"
    assert "SYNTHETIC" in result.units[0].text
    assert result.units[0].confidence is not None

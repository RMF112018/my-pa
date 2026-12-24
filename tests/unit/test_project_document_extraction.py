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
    # WP-NIX-6 bumped `none` to v2 so every unread file takes today's reason.
    bumped = {"none": 2}
    for extractor in EXTRACTORS.values():
        number = bumped.get(extractor.extractor_id, 1)
        assert extractor.version == f"pdi-{extractor.extractor_id}-v{number}"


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


def test_an_encrypted_pdf_without_a_password_waits(extract: Extract) -> None:
    """WP-PDI-22: never final; it waits for the owner's password (`password_required`)."""
    result = extract("a.pdf", pdf_bytes(["Secret synthetic text here"], encrypt="pw"))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "password_required")
    assert result.units == ()


def test_a_pdf_with_only_an_owner_password_is_read(extract: Extract) -> None:
    """WP-PDI-22: readable with the empty user password, so read; marked decrypted."""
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
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text, u.method) for u in result.units] == [
        ("page 1", "Readable but restricted synthetic text", "pdf_text_layer_decrypted")
    ]


def test_a_malformed_or_mislabelled_pdf_fails(extract: Extract) -> None:
    assert extract("a.pdf", b"%PDF-1.7\n garbage").status is JobStatus.FAILED
    mismatch = extract("b.pdf", b"<html>not a pdf</html>")
    assert (mismatch.status, mismatch.reason) == (JobStatus.FAILED, "content_type_mismatch")


def test_pages_beyond_the_document_cap_are_pending_never_a_limit_gap(extract: Extract) -> None:
    """WP-PDI-20e: the cap paces (the rest is for a later pass), it never cuts."""
    pages: list[str | None] = [f"Synthetic body text page {n}" for n in range(1, 6)]
    result = extract("a.pdf", pdf_bytes(pages), limits=ExtractionLimits(max_document_pages=3))
    assert (result.status, result.reason, result.retry) == (
        JobStatus.PARTIAL,
        "pages_pending",
        True,
    )
    assert result.gaps == ("pages 4-5: pending",)
    assert len(result.units) == 3


def test_ocr_pages_beyond_the_document_ocr_cap_are_pending(extract: Extract) -> None:
    result = extract(
        "a.pdf",
        pdf_bytes([None, None, None]),
        ocr=FakeOcr(),
        limits=ExtractionLimits(max_document_ocr_pages=1),
    )
    assert (result.status, result.reason) == (JobStatus.PARTIAL, "pages_pending")
    assert result.gaps == ("pages 2-3: pending",)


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
    # WP-PDI-20e: a bound, not the content: deferred (retried, never counted), never failed.
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "archive_limits_exceeded")


def test_too_many_entries_is_refused(extract: Extract) -> None:
    parts: dict[str, str | bytes] = {f"x/{n}": b"" for n in range(30)}
    result = extract("a.docx", package(parts), limits=ExtractionLimits(max_archive_entries=10))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "archive_limits_exceeded")


def test_an_unreadable_office_container_is_malformed(extract: Extract) -> None:
    """WP-PDI-22: an OLE header with no compound file behind it is no encryption."""
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
    result = extract("a.xlsx", ole)
    assert (result.status, result.reason) == (JobStatus.FAILED, "malformed")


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


def test_a_huge_sheet_is_paced_by_the_document_limits(extract: Extract) -> None:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>row {n} synthetic text</t></is></c></row>'
        for n in range(1, 20_001)
    )
    limits = ExtractionLimits(max_passages=3, target_passage_chars=200)
    result = extract("a.xlsx", xlsx(rows), limits=limits)
    assert (result.status, result.reason, result.retry) == (
        JobStatus.PARTIAL,
        "pages_pending",
        True,
    )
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
        "big.png",
        png(40, 20),
        ocr=FakeOcr(),
        limits=ExtractionLimits(max_ocr_pixels=10, max_page_pixels=100),
    )
    assert large.status is JobStatus.PARTIAL
    # Over `max_page_pixels` it is scaled down (WP-PDI-20b); this one is too small
    # to be tiled at a 10-pixel tile cap, so it cannot be rendered for OCR.
    assert large.gaps == ("pages 1: image_undecodable",)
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


def test_staging_never_truncates_whatever_the_document_limits() -> None:
    """WP-PDI-20e: the caps pace the passes that read units; staging keeps them all."""
    units = tuple(Unit(f"page {n}", "x" * 50, "pdf_text_layer") for n in range(1, 5))
    for limits in (ExtractionLimits(max_document_chars=120), ExtractionLimits(max_passages=2)):
        staged = stage(ExtractionResult(JobStatus.STAGED, units=units), limits)
        assert [len(p.text) for p in staged.passages] == [50, 50, 50, 50]
        assert not staged.truncated and not any(p.truncated for p in staged.passages)
        assert (staged.coverage, staged.gaps) == (COVERAGE_COMPLETE, ())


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
    # WP-PDI-20e: a job a cap cut is reopened once (its reason, or either gap form).
    assert due(JobStatus.PARTIAL, None, "document_limit", now=NOW, ocr_available=True)
    assert due(JobStatus.PARTIAL, None, "page_limit", now=NOW, ocr_available=True)
    for gap in ("pages 4-9: page_limit", "document_limit: passages or characters beyond"):
        assert due(
            JobStatus.PARTIAL, None, "ocr_region_failed", now=NOW, ocr_available=True, gaps=(gap,)
        )
    assert not due(JobStatus.PARTIAL, None, "extraction_gaps", now=NOW, ocr_available=True)
    # WP-PDI-20: a gap recorded before resumable extraction is resumed at once.
    legacy_codes = (
        "ocr_page_limit",
        "image_too_large",
        "pass_deadline",
        "page_too_large",
        "image_unrenderable",  # WP-PDI-20c: retried once with the Pillow fallback
    )
    for legacy in legacy_codes:
        assert due(JobStatus.PARTIAL, None, legacy, now=NOW, ocr_available=True)
    # Its successor is settled: never due again on its own (no requeue loop).
    assert not due(JobStatus.PARTIAL, None, "image_undecodable", now=NOW, ocr_available=True)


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


# --- corrective cycle 1: linear parsing, honest coverage, isolation ----------------------

MC_NS: Final = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WPS_NS: Final = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"


def _office(main: str, parts: dict[str, str | bytes], *, kind: str = "word") -> bytes:
    """A package whose main part is `main`; `parts` adds or replaces any part."""
    targets = {"word": "word/document.xml", "xl": "xl/workbook.xml", "ppt": "ppt/presentation.xml"}
    base: dict[str, str | bytes] = {
        "_rels/.rels": rels([("rId1", f"{OFFICE}/officeDocument", targets[kind])]),
        targets[kind]: main,
    }
    return package({**base, **parts})


def _document(body: str) -> str:
    return (
        f'<w:document xmlns:w="{WNS}" xmlns:mc="{MC_NS}" xmlns:wps="{WPS_NS}">'
        f"<w:body>{body}</w:body></w:document>"
    )


def test_many_empty_paragraphs_parse_in_linear_time(extract: Extract) -> None:
    # The review's docxdos input: 40,000 `<w:p/>` in about 240 KB took 12.6 s.
    import time

    data = package(
        {
            "_rels/.rels": rels([("rId1", f"{OFFICE}/officeDocument", "word/document.xml")]),
            "word/document.xml": _document("<w:p/>" * 40_000),
        },
        compression=zipfile.ZIP_STORED,
    )
    started = time.perf_counter()
    result = extract("a.docx", data)
    assert time.perf_counter() - started < 2.0
    assert result.status is JobStatus.STAGED


def test_a_block_is_flushed_by_paragraph_count_as_well_as_by_size(extract: Extract) -> None:
    body = "".join(para(f"p{n}") for n in range(1, 1201))
    result = extract("a.docx", docx(body), limits=ExtractionLimits(max_block_units=500))
    assert [u.locator for u in result.units] == [
        "paragraphs 1-500",
        "paragraphs 501-1000",
        "paragraphs 1001-1200",
    ]


def test_table_rows_are_flushed_by_row_count(extract: Extract) -> None:
    rows = "".join(f"<w:tr><w:tc>{para(f'r{n}')}</w:tc></w:tr>" for n in range(1, 8))
    result = extract(
        "a.docx", docx(f"<w:tbl>{rows}</w:tbl>"), limits=ExtractionLimits(max_block_units=3)
    )
    assert [u.locator for u in result.units] == [
        "table 1 rows 1-3",
        "table 1 rows 4-6",
        "table 1 row 7",
    ]


def test_alternate_content_is_read_once_and_a_text_box_keeps_its_place(
    extract: Extract,
) -> None:
    box = f"<wps:txbx><w:txbxContent>{para('Boxed note')}</w:txbxContent></wps:txbx>"
    alternate = (
        f'<mc:AlternateContent><mc:Choice Requires="wps">{box}</mc:Choice>'
        f"<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent>"
    )
    holder = f"<w:p><w:r><w:t>Before box</w:t></w:r><w:r>{alternate}</w:r></w:p>"
    data = _office(_document(para("First") + holder + para("Last")), {})
    result = extract("a.docx", data)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        ("paragraphs 1-3", "First\nBefore box\nBoxed note\nLast"),
    ]


def _docx_with(parts: dict[str, str | bytes], related: list[tuple[str, str, str]]) -> bytes:
    return _office(
        _document(para("Body")),
        {"word/_rels/document.xml.rels": rels(related), **parts},
    )


def test_docx_headers_footers_notes_and_comments_are_extracted(extract: Extract) -> None:
    header = f'<w:hdr xmlns:w="{WNS}">{para("Synthetic header")}</w:hdr>'
    footer = f'<w:ftr xmlns:w="{WNS}">{para("Page footer")}</w:ftr>'
    notes = (
        f'<w:footnotes xmlns:w="{WNS}">'
        f'<w:footnote w:type="separator" w:id="-1">{para("----")}</w:footnote>'
        f'<w:footnote w:id="1">{para("See clause 4")}</w:footnote></w:footnotes>'
    )
    endnotes = (
        f'<w:endnotes xmlns:w="{WNS}"><w:endnote w:id="2">{para("End")}</w:endnote></w:endnotes>'
    )
    comments = (
        f'<w:comments xmlns:w="{WNS}"><w:comment w:id="7">{para("Check quantity")}'
        "</w:comment></w:comments>"
    )
    data = _docx_with(
        {
            "word/header1.xml": header,
            "word/footer1.xml": footer,
            "word/footnotes.xml": notes,
            "word/endnotes.xml": endnotes,
            "word/comments.xml": comments,
        },
        [
            ("rId1", f"{OFFICE}/header", "header1.xml"),
            ("rId2", f"{OFFICE}/footer", "footer1.xml"),
            ("rId3", f"{OFFICE}/footnotes", "footnotes.xml"),
            ("rId4", f"{OFFICE}/endnotes", "endnotes.xml"),
            ("rId5", f"{OFFICE}/comments", "comments.xml"),
        ],
    )
    result = extract("a.docx", data)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        ("paragraph 1", "Body"),
        ("header 1", "Synthetic header"),
        ("footer 1", "Page footer"),
        ("footnote 1", "See clause 4"),
        ("endnote 2", "End"),
        ("comment 7", "Check quantity"),
    ]


def test_an_embedded_object_is_a_gap_and_an_empty_chart_is_nothing(extract: Extract) -> None:
    data = _docx_with(
        {"word/charts/chart1.xml": "<c/>", "word/embeddings/x.bin": b"\x00"},
        [
            ("rId1", f"{OFFICE}/chart", "charts/chart1.xml"),
            ("rId2", f"{OFFICE}/oleObject", "embeddings/x.bin"),
        ],
    )
    result = extract("a.docx", data)
    assert result.status is JobStatus.PARTIAL
    # WP-NIX-6: a chart is read; this one parses and holds no text, so adds nothing.
    assert result.gaps == ("document: embedded_object_not_extracted",)
    assert result.reason == "embedded_object_not_extracted"


def test_cell_references_are_validated_against_excel_limits() -> None:
    from my_pa.infrastructure.document_extraction.ooxml import cell_reference

    assert cell_reference("A1") == (1, 1)
    assert cell_reference("XFD1048576") == (16_384, 1_048_576)
    for invalid in ("XFE1", "A1048577", "AAAA1", "A0", "a1", "1A", "", "Z" * 50 + "1", "A-1"):
        assert cell_reference(invalid) is None, invalid


def test_an_absurd_cell_reference_is_ignored_quickly(extract: Extract) -> None:
    # The review's xlsxdos input: `r="ZZZ...Z1"` made a 26**n integer.
    import time

    rows = f'<row r="1"><c r="{"Z" * 40_000}1"><v>1</v></c></row>'
    started = time.perf_counter()
    result = extract("a.xlsx", xlsx(rows))
    assert time.perf_counter() - started < 1.0
    assert [(u.locator, u.text) for u in result.units] == [("'Bid Level'!A1:A1", "A1: 1")]


def test_cells_without_references_are_placed_by_position(extract: Extract) -> None:
    rows = (
        '<row><c t="inlineStr"><is><t>a</t></is></c><c><v>2</v></c></row>'
        '<row><c><v>3</v></c><c r="D2"><v>4</v></c><c r="B2"><v>5</v></c></row>'
        '<row r="2"><c><v>6</v></c></row>'
    )
    result = extract("a.xlsx", xlsx(rows))
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        ("'Bid Level'!A1:E3", "A1: a\nB1: 2\nA2: 3\nD2: 4\nE2: 5\nA3: 6"),
    ]


def test_a_negative_shared_string_index_is_ignored(extract: Extract) -> None:
    rows = '<row r="1"><c r="A1" t="s"><v>-1</v></c><c r="B1" t="s"><v>0</v></c></row>'
    result = extract("a.xlsx", xlsx(rows, shared=["first", "last"]))
    assert [u.text for u in result.units] == ["B1: first"]


def _workbook_with(sheet_parts: dict[str, str], sheet_rels: list[tuple[str, str, str]]) -> bytes:
    data: dict[str, str | bytes] = {
        "xl/workbook.xml": (
            f'<workbook xmlns="{SNS}" xmlns:r="{OFFICE}"><sheets>'
            '<sheet name="S" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": rels([("rId1", f"{OFFICE}/worksheet", "worksheets/s.xml")]),
        "xl/worksheets/s.xml": (
            f'<worksheet xmlns="{SNS}"><sheetData><row r="1"><c r="A1"><v>1</v></c></row>'
            "</sheetData></worksheet>"
        ),
        "xl/worksheets/_rels/s.xml.rels": rels(sheet_rels),
        **sheet_parts,
    }
    return _office(str(data.pop("xl/workbook.xml")), data, kind="xl")


def test_xlsx_notes_are_extracted_and_an_empty_thread_adds_nothing(extract: Extract) -> None:
    notes = (
        f'<comments xmlns="{SNS}"><commentList><comment ref="A1">'
        "<text><r><t>Synthetic note</t></r></text></comment></commentList></comments>"
    )
    data = _workbook_with(
        {"xl/comments1.xml": notes, "xl/threadedComments/t1.xml": "<x/>"},
        [
            ("rId1", f"{OFFICE}/comments", "../comments1.xml"),
            (
                "rId2",
                "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment",
                "../threadedComments/t1.xml",
            ),
        ],
    )
    result = extract("a.xlsx", data)
    assert [(u.locator, u.text) for u in result.units] == [
        ("'S'!A1:A1", "A1: 1"),
        ("'S' comments", "A1: Synthetic note"),
    ]
    # WP-NIX-6: threads are read; this part parses and holds none.
    assert result.status is JobStatus.STAGED
    assert result.gaps == ()


def test_pptx_charts_and_smartart_that_are_absent_are_gaps_by_slide(extract: Extract) -> None:
    source = zipfile.ZipFile(io.BytesIO(pptx([("One", None), ("Two", None)])))
    parts: dict[str, str | bytes] = {name: source.read(name) for name in source.namelist()}
    for n in (1, 2):
        parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = rels(
            [
                ("rId1", f"{OFFICE}/chart", "../charts/c.xml"),
                ("rId2", f"{OFFICE}/diagramData", "../diagrams/d.xml"),
            ]
        )
    result = extract("a.pptx", package(parts))
    assert result.status is JobStatus.PARTIAL
    assert result.gaps == (
        "slides 1-2: chart_unreadable",
        "slides 1-2: smartart_unreadable",
    )


def test_one_oversized_part_is_refused_from_its_declared_size(extract: Extract) -> None:
    data = docx(para("x" * 5000))
    assert extract("a.docx", data).status is JobStatus.STAGED
    limits = ExtractionLimits(max_part_bytes=4096, max_archive_bytes=10 * 1024 * 1024)
    assert extract("b.docx", data, limits=limits).reason == "archive_limits_exceeded"


def test_the_declared_archive_total_is_bounded(extract: Extract) -> None:
    parts: dict[str, str | bytes] = {f"pad/{n}": b"y" * 3000 for n in range(4)}
    data = _office(_document(para("Body")), parts)
    limits = ExtractionLimits(max_part_bytes=4096, max_archive_bytes=10_000)
    assert extract("a.docx", data, limits=limits).reason == "archive_limits_exceeded"
    roomy = ExtractionLimits(max_part_bytes=4096, max_archive_bytes=20_000)
    assert extract("b.docx", data, limits=roomy).status is JobStatus.STAGED


def test_reading_one_part_again_and_again_is_bounded(extract: Extract) -> None:
    # A presentation listing the same slide over and over: every read counts.
    slide = (
        f'<p:sld xmlns:p="{PNS}" xmlns:a="{ANS}"><a:p><a:r><a:t>{"s" * 2000}</a:t></a:r></a:p>'
        "</p:sld>"
    )
    ids = "".join(f'<p:sldId id="{256 + n}" r:id="rId1"/>' for n in range(50))
    main = (
        f'<p:presentation xmlns:p="{PNS}" xmlns:r="{OFFICE}"><p:sldIdLst>{ids}</p:sldIdLst>'
        "</p:presentation>"
    )
    data = _office(
        main,
        {
            "ppt/_rels/presentation.xml.rels": rels([("rId1", f"{OFFICE}/slide", "slides/1.xml")]),
            "ppt/slides/1.xml": slide,
        },
        kind="ppt",
    )
    limits = ExtractionLimits(max_archive_bytes=40_000)
    assert extract("a.pptx", data, limits=limits).reason == "archive_limits_exceeded"


def test_an_unexpected_extractor_error_is_a_counted_deferral(
    extract: Extract, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.domain.project_documents.extraction import COUNTED_FAILURES
    from my_pa.infrastructure.document_extraction import ooxml

    def boom(*_args: object) -> ExtractionResult:
        raise KeyError("synthetic")

    monkeypatch.setattr(ooxml, "extract_docx", boom)
    result = extract("a.docx", docx(para("x")))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "extractor_error")
    assert result.reason in COUNTED_FAILURES


def test_ocr_stops_at_the_pass_deadline_with_a_retryable_gap(tmp_path: Path) -> None:
    path = tmp_path / "a.pdf"
    path.write_bytes(pdf_bytes([None, None, None]))
    native = NativeExtractors(ocr=FakeOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    allowance = PassAllowance(pages=10, ocr_pages=10)
    result = native.extract(path, "pdf", LIMITS, allowance, deadline=0.0)
    assert result.status is JobStatus.PARTIAL
    assert (result.reason, result.retry) == ("pass_deadline", True)
    assert result.gaps == ("pages 1-3: pass_deadline",)
    assert allowance.used_ocr_pages == 0
    image = tmp_path / "a.png"
    image.write_bytes(png(10, 10))
    late = native.extract(image, "image", LIMITS, PassAllowance(10, 10), deadline=0.0)
    assert (late.status, late.reason, late.retry) == (JobStatus.PARTIAL, "pass_deadline", True)


def test_pages_are_refunded_when_the_ocr_grant_waits(extract: Extract) -> None:
    allowance = PassAllowance(pages=10, ocr_pages=2)
    allowance.used_ocr_pages = 1
    with pytest.raises(BudgetWaitError):
        extract("a.pdf", pdf_bytes([None, None]), ocr=FakeOcr(), allowance=allowance)
    assert (allowance.used_pages, allowance.used_ocr_pages) == (0, 1)


def test_a_workfile_is_created_private_and_exclusively(tmp_path: Path) -> None:
    scratch = ProtectedScratch(tmp_path / "s")
    with scratch.workfile(".pgm") as target:
        assert target.exists()
        assert target.stat().st_mode & 0o777 == 0o600
    assert not target.exists()


def test_a_scratch_that_is_not_a_private_directory_is_unavailable(tmp_path: Path) -> None:
    from my_pa.domain.project_documents.extraction import ScratchUnavailableError

    (tmp_path / "file").write_bytes(b"")
    with pytest.raises(ScratchUnavailableError):
        ProtectedScratch(tmp_path / "file").prepare()
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(ScratchUnavailableError):
        ProtectedScratch(tmp_path / "link").prepare()
    shared = ProtectedScratch(tmp_path / "real", purge=False)
    (tmp_path / "real" / "capture-other").write_bytes(b"in use")
    shared.prepare()
    assert (tmp_path / "real" / "capture-other").exists()


def _fake_engine(tmp_path: Path, output_bytes: int) -> Path:
    script = tmp_path / "fake-tesseract"
    script.write_text(f"#!/bin/sh\nhead -c {output_bytes} /dev/zero | tr '\\0' 'a'\n")
    script.chmod(0o700)
    return script


def test_the_ocr_output_is_bounded_on_disk_and_removed(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.tesseract import (
        MAX_OUTPUT_BYTES,
        OcrFailedError,
    )

    image = tmp_path / "s" / "capture-page.pgm"
    image.parent.mkdir()
    image.write_bytes(b"P5 1 1 255 \x00")
    big = TesseractOcr(str(_fake_engine(tmp_path, MAX_OUTPUT_BYTES + 1)), known_version="fake 1")
    with pytest.raises(OcrFailedError, match="ocr_output_too_large"):
        big.recognize(image)
    assert sorted(p.name for p in image.parent.iterdir()) == ["capture-page.pgm"]


def test_a_child_failure_maps_to_a_counted_code() -> None:
    import signal

    from my_pa.domain.project_documents.extraction import COUNTED_FAILURES
    from my_pa.infrastructure.document_extraction.isolated import child_failure

    assert child_failure(-signal.SIGKILL) == "resource_limit"
    assert child_failure(-signal.SIGXCPU) == "resource_limit"
    assert child_failure(3) == "resource_limit"
    assert child_failure(1) == "extractor_error"
    assert child_failure(-signal.SIGSEGV) == "extractor_error"
    # WP-PDI-20d corrective: a limit only defers; it never counts towards `failed`.
    from my_pa.domain.project_documents.extraction import LIMIT_DEFERRALS

    # Corrective 2: a lease that ran out (a restart) is infrastructure too.
    assert {"extractor_error"} == COUNTED_FAILURES
    assert {
        "resource_limit",
        "extraction_timeout",
        "extraction_stalled",
        "lease_expired",
        "archive_limits_exceeded",  # WP-PDI-20e
        "chain_changed",  # WP-PDI-20e corrective 2
    } == LIMIT_DEFERRALS
    assert not LIMIT_DEFERRALS & COUNTED_FAILURES


def _isolated(
    tmp_path: Path,
    seconds: float,
    *,
    engine: str = "definitely-not-a-real-ocr-binary",
    ocr_timeout: float = 5.0,
    python: str | None = None,
) -> object:
    """A child runner; a wall clock below the OCR window is forced in after validation."""
    from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors

    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    from my_pa.domain.project_documents.extraction import CHILD_MARGIN_SECONDS

    valid = seconds if seconds > ocr_timeout + CHILD_MARGIN_SECONDS else ocr_timeout + 10.0
    isolated = IsolatedExtractors(
        ocr=TesseractOcr(engine, timeout_seconds=ocr_timeout),
        tesseract=engine,
        ocr_timeout_seconds=ocr_timeout,
        scratch=scratch,
        child=ChildLimits(seconds=valid),
        python=python,
    )
    isolated._child = ChildLimits(seconds=seconds)
    return isolated


def test_a_document_is_extracted_in_a_child_process(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.isolated import IsolatedExtractors

    isolated = _isolated(tmp_path, 60.0)
    assert isinstance(isolated, IsolatedExtractors)
    path = tmp_path / "s" / "capture-a.pdf"
    path.write_bytes(pdf_bytes(["Synthetic child page text", "Second synthetic page"]))
    allowance = PassAllowance(pages=10, ocr_pages=0)
    result = isolated.extract(path, "pdf", LIMITS, allowance)
    assert result.status is JobStatus.STAGED
    assert [u.locator for u in result.units] == ["page 1", "page 2"]
    assert allowance.used_pages == 2
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["capture-a.pdf"]
    waits = PassAllowance(pages=4, ocr_pages=0)
    waits.used_pages = 3
    with pytest.raises(BudgetWaitError):
        isolated.extract(path, "pdf", LIMITS, waits)


def test_a_document_over_its_wall_clock_is_killed_and_a_counted_timeout(tmp_path: Path) -> None:
    import time

    from my_pa.infrastructure.document_extraction.isolated import IsolatedExtractors

    isolated = _isolated(tmp_path, 0.01)
    assert isinstance(isolated, IsolatedExtractors)
    path = tmp_path / "s" / "capture-a.docx"
    path.write_bytes(docx(para("Synthetic")))
    started = time.perf_counter()
    result = isolated.extract(path, "docx", LIMITS, PassAllowance(10, 10))
    assert time.perf_counter() - started < 5.0
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "extraction_timeout")
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["capture-a.docx"]


def test_a_malformed_child_result_is_an_extractor_error() -> None:
    from my_pa.infrastructure.document_extraction.isolated import _decode

    allowance = PassAllowance(10, 10)
    for payload in (b"not json", b"{}", b'{"status": "staged", "units": [[1]]}'):
        result = _decode(payload, allowance)
        assert (result.status, result.reason) == (JobStatus.DEFERRED, "extractor_error")
    assert (allowance.used_pages, allowance.used_ocr_pages) == (0, 0)


# --- corrective cycle 2: the child's deadline, scratch, spawn and file size ---------------


def _engine(tmp_path: Path, name: str, body: str) -> str:
    """A fake OCR engine: answers the probes, then runs `body` (stdout is the TSV)."""
    script = tmp_path / name
    script.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  --version) echo "tesseract 9.9.9-fake"; exit 0;;\n'
        '  --list-langs) echo "List of available languages (1):"; echo eng; exit 0;;\n'
        "esac\n" + body
    )
    script.chmod(0o700)
    return str(script)


_TSV_LINE: Final = (
    "printf 'level\\tpage_num\\tblock_num\\tpar_num\\tline_num\\tword_num\\tleft\\ttop"
    "\\twidth\\theight\\tconf\\ttext\\n5\\t1\\t1\\t1\\t1\\t1\\t0\\t0\\t1\\t1\\t90\\tWORD\\n'\n"
)


def test_a_child_clock_must_leave_room_for_one_ocr_page() -> None:
    from my_pa.domain.project_documents.extraction import CHILD_MARGIN_SECONDS
    from my_pa.infrastructure.document_extraction.isolated import ChildLimits

    assert ChildLimits(seconds=120).ocr_window(60) == 60 - CHILD_MARGIN_SECONDS
    for seconds in (60.0, 60.0 + CHILD_MARGIN_SECONDS, 10.0):
        with pytest.raises(ValueError, match="OCR timeout"):
            ChildLimits(seconds=seconds).ocr_window(60)


def test_a_slow_scan_stops_starting_pages_in_time_and_keeps_them(tmp_path: Path) -> None:
    # The review's h3b: a slow engine used to be killed on every attempt and lose
    # its pages; now the child stops starting pages early and ends `partial`.
    import time

    from my_pa.infrastructure.document_extraction.isolated import IsolatedExtractors

    engine = _engine(tmp_path, "slow-tesseract", "sleep 0.5\n" + _TSV_LINE)
    isolated = _isolated(tmp_path, 6.0, engine=engine, ocr_timeout=2.0)
    assert isinstance(isolated, IsolatedExtractors)
    path = tmp_path / "s" / "capture-scan.pdf"
    path.write_bytes(pdf_bytes([None] * 12))
    started = time.perf_counter()
    result = isolated.extract(path, "pdf", LIMITS, PassAllowance(100, 100))
    assert time.perf_counter() - started < 6.0
    assert (result.status, result.reason, result.retry) == (
        JobStatus.PARTIAL,
        "pass_deadline",
        True,
    )
    assert 1 <= len(result.units) < 12
    assert all(unit.method == "ocr_tesseract" for unit in result.units)
    assert result.gaps[-1].endswith(": pass_deadline")


def test_a_killed_child_leaves_no_scratch_files_or_processes(tmp_path: Path) -> None:
    import os
    import time

    from my_pa.infrastructure.document_extraction.isolated import IsolatedExtractors

    marker = tmp_path / "pids"
    engine = _engine(tmp_path, "hung-tesseract", f'echo $$ >> "{marker}"\nexec sleep 1000\n')
    isolated = _isolated(tmp_path, 3.0, engine=engine, ocr_timeout=500.0)
    assert isinstance(isolated, IsolatedExtractors)
    isolated._window = 500.0
    path = tmp_path / "s" / "capture-scan.pdf"
    path.write_bytes(pdf_bytes([None]))
    result = isolated.extract(path, "pdf", LIMITS, PassAllowance(10, 10))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "extraction_timeout")
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["capture-scan.pdf"]
    time.sleep(0.2)
    pids = marker.read_text().split()
    assert pids
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_a_child_that_cannot_start_is_a_counted_extractor_error(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.isolated import IsolatedExtractors

    isolated = _isolated(tmp_path, 60.0, python=str(tmp_path / "no-such-python"))
    assert isinstance(isolated, IsolatedExtractors)
    path = tmp_path / "s" / "capture-a.docx"
    path.write_bytes(docx(para("Synthetic")))
    result = isolated.extract(path, "docx", LIMITS, PassAllowance(10, 10))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "extractor_error")
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["capture-a.docx"]


def test_an_engine_writing_past_the_file_size_limit_is_a_resource_limit(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.isolated import (
        IsolatedExtractors,
        file_size_limit,
    )

    # 50 dpi keeps the letter page under `max_ocr_pixels`: one whole-page recognition.
    limits = ExtractionLimits(
        max_document_chars=1000, max_passages=1, max_ocr_pixels=400_000, ocr_dpi=50
    )
    too_much = file_size_limit(limits) * 2
    engine = _engine(tmp_path, "big-tesseract", f"exec head -c {too_much} /dev/zero\n")
    isolated = _isolated(tmp_path, 60.0, engine=engine)
    assert isinstance(isolated, IsolatedExtractors)
    path = tmp_path / "s" / "capture-scan.pdf"
    path.write_bytes(pdf_bytes([None]))
    result = isolated.extract(path, "pdf", limits, PassAllowance(10, 10))
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "resource_limit")
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["capture-scan.pdf"]


def test_a_crashed_workers_document_directories_are_purged(tmp_path: Path) -> None:
    left = tmp_path / "s" / "capture-doc-leftover"
    left.mkdir(parents=True)
    (left / "capture-page.pgm").write_bytes(b"P5")
    other = tmp_path / "s" / "not-ours"
    other.mkdir()
    ProtectedScratch(tmp_path / "s").prepare()
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["not-ours"]

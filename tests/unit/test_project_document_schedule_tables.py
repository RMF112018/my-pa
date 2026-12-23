"""WP-PDI-26: ruled vector schedules of a PDF page, one unit per row (switch off by default).

Every sheet here is invented and drawn by reportlab: no project document is read.
"""

from __future__ import annotations

import io
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pypdfium2 as pdfium  # type: ignore[import-untyped]
import pytest
from reportlab.pdfgen import canvas

from my_pa.domain.project_documents.extraction import (
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    OcrPage,
    PassAllowance,
    checkpoint_profile,
    unit_page,
)
from my_pa.infrastructure.document_extraction import schedules
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

Draw = Callable[[canvas.Canvas], None]

HEADERS: tuple[tuple[str, ...], ...] = (
    ("TAG", "AIRFLOW", "", "ELECTRICAL", "", "REMARKS"),
    ("", "SUPPLY (L/s)", "RETURN (L/s)", "VOLTS", "PHASE", ""),
)
ROWS: tuple[tuple[str, ...], ...] = (
    ("AHU-1", "1200", "950", "460", "3", "ROOF MOUNTED"),
    ("AHU-2", "800", "-", "208", "1", "PROVIDE WITH FACTORY MOUNTED DISCONNECT"),
    ("FCU-3", "350", "300", "120", "1", ""),
    ("EF-4", "600", "N/A", "460", "3", "SEE DETAIL 4"),
)
WIDTHS = (60, 70, 70, 50, 50, 120)
WRAP = 60.0  # remarks wider than this wrap onto a second line


def _lines(text: str, width: float, size: float = 7) -> list[str]:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    out: list[str] = []
    for word in text.split():
        if out and stringWidth(f"{out[-1]} {word}", "Helvetica", size) <= width:
            out[-1] = f"{out[-1]} {word}"
        else:
            out.append(word)
    return out or [""]


def schedule(pdf: canvas.Canvas, left: float, top: float, title: str = "FAN SCHEDULE") -> None:
    """A ruled schedule: two header rows (a spanned group heading), data rows, wrapped remarks."""
    size, pitch = 7.0, 14.0
    xs = [left]
    for w in WIDTHS:
        xs.append(xs[-1] + w)
    heights = [pitch, pitch] + [pitch + (len(_lines(r[-1], WRAP)) - 1) * size * 1.25 for r in ROWS]
    ys = [top]
    for h in heights:
        ys.append(ys[-1] - h)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(left, top + 6, title)
    pdf.setFont("Helvetica", size)
    pdf.setLineWidth(0.6)
    for y in ys:
        pdf.line(xs[0], y, xs[-1], y)
    for i, x in enumerate(xs):
        for r in range(len(heights)):
            spanned = r == 0 and i in (2, 4)  # the group headings span two columns
            if not spanned:
                pdf.line(x, ys[r], x, ys[r + 1])
    for r, row in enumerate(HEADERS + ROWS):
        for c, value in enumerate(row):
            lines = _lines(value, WRAP) if c == len(row) - 1 else [value]
            for k, line in enumerate(lines):
                pdf.drawString(xs[c] + 3, ys[r] - 10 - k * size * 1.25, line)


def plan(pdf: canvas.Canvas) -> None:
    """A floor-plan fragment: walls, a structural grid, room labels; no schedule."""
    pdf.setLineWidth(1.2)
    for k in range(6):
        pdf.line(80, 120 + 80 * k, 540, 120 + 80 * k)
        pdf.line(80 + 92 * k, 120, 80 + 92 * k, 520)
    pdf.setFont("Helvetica", 8)
    for k in range(5):
        for j in range(5):
            pdf.drawString(100 + 92 * k, 150 + 80 * j, f"ROOM {k}{j}0")
    for k in range(6):
        pdf.drawString(76 + 92 * k, 530, chr(65 + k))


def sheet(*draws: Draw, rotate: int = 0, size: tuple[float, float] = (612, 792)) -> bytes:
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=size, invariant=1)
    if rotate:
        pdf.setPageRotation(rotate)
    for draw in draws:
        draw(pdf)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def read(data: bytes) -> tuple[list[schedules.Schedule], Counter[str]]:
    document = pdfium.PdfDocument(data)
    try:
        page = document[0]
        textpage = page.get_textpage()
        events: Counter[str] = Counter()
        try:
            return schedules.page_schedules(page.raw, textpage.raw, events), events
        finally:
            textpage.close()
            page.close()
    finally:
        document.close()


def facts(found: list[schedules.Schedule]) -> list[tuple[str, str]]:
    return schedules.schedule_units(1, found)


EXPECTED_ROW_2 = (
    "FAN SCHEDULE | AHU-2 | AIRFLOW / SUPPLY (L/s): 800; AIRFLOW / RETURN (L/s): -; "
    "ELECTRICAL / VOLTS: 460"
)


def test_a_ruled_schedule_becomes_one_unit_per_row_bound_to_its_headers() -> None:
    found, events = read(sheet(lambda p: schedule(p, 60, 700)))
    assert len(found) == 1
    assert found[0].title == "FAN SCHEDULE"
    units = facts(found)
    assert [locator for locator, _ in units] == [f"schedule 1 row {r} page 1" for r in range(1, 5)]
    assert units[0][1] == (
        "FAN SCHEDULE | AHU-1 | AIRFLOW / SUPPLY (L/s): 1200; AIRFLOW / RETURN (L/s): 950; "
        "ELECTRICAL / VOLTS: 460; ELECTRICAL / PHASE: 3; REMARKS: ROOF MOUNTED"
    )
    # the wrapped remark is one value; the printed dash is kept; the empty cell is absent
    assert "REMARKS: PROVIDE WITH FACTORY MOUNTED DISCONNECT" in units[1][1]
    assert "AIRFLOW / RETURN (L/s): -;" in units[1][1]
    assert "REMARKS" not in units[2][1]
    assert events["schedule_tables"] == 1


GridRows = tuple[tuple[str | None, ...], ...]

SPANNED_ROWS: GridRows = (
    ("TAG", "CFM", "HP", "VOLTS", "AREA"),
    ("AHU-1", "1200", "5", "480", "EAST"),
    ("AHU-2", "SEE NOTE 3", None, None, "WEST"),
    ("LEVEL 2 UNITS", None, None, None, None),
)


def _spanned_schedule(pdf: canvas.Canvas, rows: GridRows) -> None:
    """A ruled grid; a `None` cell has no vertical rule on its left (the cell before it spans)."""
    xs = [60 + 80 * c for c in range(len(rows[0]) + 1)]
    ys = [700 - 14 * r for r in range(len(rows) + 1)]
    pdf.setLineWidth(0.6)
    pdf.setFont("Helvetica", 7)
    for y in ys:
        pdf.line(xs[0], y, xs[-1], y)
    for r, row in enumerate(rows):
        pdf.line(xs[-1], ys[r], xs[-1], ys[r + 1])
        for c, value in enumerate(row):
            if value is not None:
                pdf.line(xs[c], ys[r], xs[c], ys[r + 1])
                pdf.drawString(xs[c] + 3, ys[r] - 10, value)


def test_a_spanned_data_cell_never_takes_a_value_from_the_row_above() -> None:
    found, _ = read(sheet(lambda p: _spanned_schedule(p, SPANNED_ROWS)))
    assert len(found) == 1
    assert found[0].grid[2] == ("AHU-2", "SEE NOTE 3", None, None, "WEST")
    assert [text for _, text in facts(found)] == [
        "schedule 1 | AHU-1 | CFM: 1200; HP: 5; VOLTS: 480; AREA: EAST",
        # the note covers all three columns
        "schedule 1 | AHU-2 | CFM: SEE NOTE 3; HP: SEE NOTE 3; VOLTS: SEE NOTE 3; AREA: WEST",
        # a band that starts in the tag column is the row's key, not a value of every column
        "schedule 1 | LEVEL 2 UNITS | ",
    ]


def test_a_row_cut_off_by_a_spanned_row_keeps_its_own_cells() -> None:
    # The rules of the last row are one row tall: too short to find a column, enough to divide one.
    rows = (*SPANNED_ROWS, ("AHU-3", "900", "", "208", "NORTH"))
    found, _ = read(sheet(lambda p: _spanned_schedule(p, rows)))
    assert len(found) == 1
    assert found[0].grid[4] == ("AHU-3", "900", "", "208", "NORTH")
    assert facts(found)[3][1] == "schedule 1 | AHU-3 | CFM: 900; VOLTS: 208; AREA: NORTH"


def test_a_title_block_divided_only_by_short_rules_is_never_a_table() -> None:
    # Each row's text runs across the one divider's position, so only the divider's length
    # (one row of five) keeps it from being read as a column of a two-column table.
    def title_block(pdf: canvas.Canvas) -> None:
        rows: GridRows = (
            ("PROJECT 100 SYNTHETIC TOWER EAST WING", None),
            ("SHEET", "M-101"),
            ("MECHANICAL FLOOR PLAN LEVEL 1 NORTH", None),
            ("ISSUED FOR CONSTRUCTION 2026 SET 4", None),
            ("REVISION 2 COORDINATION UPDATE ALL", None),
        )
        pdf.translate(300, -590)
        _spanned_schedule(pdf, rows)

    found, events = read(sheet(plan, title_block))
    assert found == []
    assert events["schedule_tables"] == 0


def test_a_plan_with_a_regular_grid_is_never_a_table() -> None:
    found, events = read(sheet(plan))
    assert found == []
    assert events["schedule_tables"] == 0


def test_a_schedule_on_a_plan_inside_a_sheet_border_is_read_alone() -> None:
    def border(pdf: canvas.Canvas) -> None:
        pdf.setLineWidth(2)
        pdf.rect(20, 20, 572, 752)

    found, _ = read(sheet(border, plan, lambda p: schedule(p, 80, 760)))
    assert len(found) == 1
    assert found[0].bbox[0] == pytest.approx(80, abs=0.5)
    assert len(facts(found)) == len(ROWS)


def test_a_rotated_sheet_is_read_in_its_reading_orientation() -> None:
    def turned(pdf: canvas.Canvas) -> None:
        pdf.translate(612, 0)
        pdf.rotate(90)
        schedule(pdf, 60, 560)

    upright = facts(read(sheet(lambda p: schedule(p, 60, 700)))[0])
    rotated = facts(read(sheet(turned, rotate=270, size=(612, 792)))[0])
    assert [text for _, text in rotated] == [text for _, text in upright]


def test_invisible_text_is_not_read_into_a_cell() -> None:
    def hidden(pdf: canvas.Canvas) -> None:
        text = pdf.beginText(63, 700 - 28 - 10 - 14 + 4)
        text.setTextRenderMode(3)
        text.setFont("Helvetica", 7)
        text.textOut("HIDDEN-99")
        pdf.drawText(text)

    units = facts(read(sheet(lambda p: schedule(p, 60, 700), hidden))[0])
    assert all("HIDDEN" not in text for _, text in units)


def test_an_oversized_grid_is_withheld_before_any_cell_exists() -> None:
    def mesh(pdf: canvas.Canvas) -> None:
        pdf.setLineWidth(0.3)
        for k in range(80):
            pdf.line(20, 20 + 9 * k, 580.5, 20 + 9 * k)
        for k in range(60):
            pdf.line(20 + 9.5 * k, 20, 20 + 9.5 * k, 731)
        pdf.setFont("Helvetica", 5)
        for k in range(79):
            pdf.drawString(22, 22 + 9 * k, str(k))

    found, events = read(sheet(mesh))
    assert found == []
    assert events["schedule_candidates_withheld"] >= 1


# --- the switch through the extractor -----------------------------------------------------


class _NoOcr:
    available = False
    version = None

    def recognize(self, image: Path, *, page: int | None = None) -> OcrPage:  # pragma: no cover
        raise AssertionError("no page here needs OCR")


def _extract(tmp_path: Path, data: bytes, limits: ExtractionLimits) -> ExtractionResult:
    path = tmp_path / "sheet.pdf"
    path.write_bytes(data)
    native = NativeExtractors(ocr=_NoOcr(), scratch=ProtectedScratch(tmp_path / "scratch"))
    return native.extract(path, "pdf", limits, PassAllowance(pages=100, ocr_pages=100))


def test_off_the_pdf_units_are_exactly_the_page_units(tmp_path: Path) -> None:
    result = _extract(tmp_path, sheet(plan, lambda p: schedule(p, 60, 760)), ExtractionLimits())
    assert result.status is JobStatus.STAGED
    assert [u.locator for u in result.units] == ["page 1"]


def test_on_each_schedule_row_follows_its_page_unit(tmp_path: Path) -> None:
    limits = ExtractionLimits(schedule_tables=1)
    result = _extract(tmp_path, sheet(plan, lambda p: schedule(p, 60, 760)), limits)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.method) for u in result.units] == [("page 1", "pdf_text_layer")] + [
        (f"schedule 1 row {r} page 1", schedules.SCHEDULE_METHOD) for r in range(1, 5)
    ]
    assert result.units[2].text.startswith(EXPECTED_ROW_2.rsplit(": ", 1)[0])
    assert all(unit_page(u.locator) == 1 for u in result.units)


def test_on_a_windowed_pass_keeps_schedule_rows_with_their_page(tmp_path: Path) -> None:
    path = tmp_path / "two.pdf"
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, invariant=1)
    pdf.drawString(72, 720, "Synthetic cover page body text")
    pdf.showPage()
    schedule(pdf, 60, 700)
    pdf.showPage()
    pdf.save()
    path.write_bytes(buffer.getvalue())
    native = NativeExtractors(ocr=_NoOcr(), scratch=ProtectedScratch(tmp_path / "scratch"))
    result = native.extract(
        path,
        "pdf",
        ExtractionLimits(schedule_tables=1),
        PassAllowance(pages=100, ocr_pages=100),
        window=(2, 2),
    )
    assert [u.locator for u in result.units][:2] == ["page 2", "schedule 1 row 1 page 2"]
    assert {unit_page(u.locator) for u in result.units} == {2}


def test_the_checkpoint_profile_changes_only_when_the_switch_is_on() -> None:
    off = checkpoint_profile(ExtractionLimits(), "pdf")
    assert off == checkpoint_profile(ExtractionLimits(schedule_tables=0), "pdf")
    assert checkpoint_profile(ExtractionLimits(schedule_tables=1), "pdf") != off
    image = checkpoint_profile(ExtractionLimits(), "image")
    assert checkpoint_profile(ExtractionLimits(schedule_tables=1), "image") == image

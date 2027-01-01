"""WP-RMNB: the renderer, the standup merge (AC-N4) and the pre-upload checks (N5).

Rendering needs DejaVu Sans; every test here skips, saying so, when the fonts
are absent (`tests.meeting_notebook_fixtures.notebook_fonts`).
"""

from __future__ import annotations

import gc
import hashlib
import re
import threading
from collections.abc import Callable
from dataclasses import replace

import pypdfium2 as pdfium
import pytest

from my_pa.domain.meeting.notebook import (
    PAGE_HEIGHT,
    PAGE_WIDTH,
    Font,
    NotebookLayout,
    Page,
    Text,
    build_regular_notebook,
    build_standup_prep,
)
from my_pa.infrastructure.meeting_notebooks.render import page_texts
from my_pa.infrastructure.meeting_notebooks.typed_pages import TypedPages
from tests.meeting_notebook_fixtures import (
    LONG_PREP,
    MEETING,
    SHORT_PREP,
    field_notes_pdf,
    notebook_fonts,
    notebook_pdf,
)


def _streams(data: bytes) -> list[bytes]:
    """Every stream body in a PDF file, in file order (content streams included)."""
    return [s.rstrip(b"\r\n") for s in re.findall(rb"stream\r?\n(.*?)endstream", data, re.S)]


def _page_text(data: bytes) -> list[str]:
    document = pdfium.PdfDocument(data)
    try:
        return [
            " ".join(t.text for t in page_texts(document[index])) for index in range(len(document))
        ]
    finally:
        document.close()


def _sizes(data: bytes) -> list[tuple[float, float]]:
    document = pdfium.PdfDocument(data)
    try:
        return [tuple(round(v, 3) for v in document[i].get_size()) for i in range(len(document))]  # type: ignore[misc]
    finally:
        document.close()


def test_rendering_is_deterministic_and_embeds_only_dejavu() -> None:
    pdf = notebook_pdf()
    layout = build_regular_notebook(MEETING, LONG_PREP, pdf.measure)
    first, second = pdf.render(layout), pdf.render(layout)
    assert first == second  # invariant: no date, no random id
    document = pdfium.PdfDocument(first)
    try:
        assert document.get_metadata_dict()["Author"] == "my-pa for RMF"
        assert document.get_metadata_dict()["Title"] == MEETING.title
        assert document.get_metadata_dict()["Subject"] == (
            # WP-CITE: the Meeting as its citation, never a bare id.
            "Meeting notebook 2026-12-04T15:30:00-05:00 Notes from the "
            "meeting [In Person] Synthetic Coordination - Example Builders & Partners - Riverside "
            "Phase 2 at 3:30 PM on 12/04/2026"
        )
        fonts = {
            (t.font_name.split("+", 1)[-1], t.embedded)
            for i in range(len(document))
            for t in page_texts(document[i])
        }
    finally:
        document.close()
    assert fonts == {("DejaVuSans", True), ("DejaVuSans-Bold", True)}
    assert (
        pdf.check(
            layout,
            first,
            first,
            expected_pages=len(layout.pages),
            page_size=(PAGE_WIDTH, PAGE_HEIGHT),
            regular=True,
        )
        == ()
    )


# ---- AC-N4: standup ----------------------------------------------------------------------


def _standup(original: bytes) -> tuple[bytes, NotebookLayout]:
    pdf = notebook_pdf()
    info = pdf.field_notes_info(original)
    layout = build_standup_prep(MEETING, SHORT_PREP, pdf.measure, original_pages=info.page_count)
    scaled = pdf.render(layout, page_size=(info.width, info.height))
    return pdf.merge(scaled, original), layout


def test_standup_prepends_once_keeping_the_originals_byte_identical_and_in_order() -> None:
    original = field_notes_pdf(3)
    combined, layout = _standup(original)
    prep_pages = len(layout.pages)
    texts = _page_text(combined)
    assert len(texts) == prep_pages + 3
    assert texts[0].startswith("Meeting Notes")
    assert [t.split("Synthetic member ")[1] for t in texts[prep_pages:]] == ["1", "2", "3"]
    # Every stream of the original (its page content streams) is in the merged file unchanged.
    assert set(_streams(original)) <= set(_streams(combined))
    # The originals render pixel-identical too.
    merged, source = pdfium.PdfDocument(combined), pdfium.PdfDocument(original)
    try:
        for index in range(3):
            a = merged[prep_pages + index].render(scale=1).to_pil().tobytes()
            b = source[index].render(scale=1).to_pil().tobytes()
            assert hashlib.sha256(a).digest() == hashlib.sha256(b).digest()
        metadata = merged.get_metadata_dict()
    finally:
        merged.close()
        source.close()
    assert metadata["Title"] == "TBR Standup Field Notes"
    assert metadata["Author"] == "Synthetic Field Notes Bot"
    assert metadata["Subject"] == "Synthetic standup field notes"
    total = prep_pages + 3
    for number in range(1, prep_pages + 1):
        assert f"{number} / {total}" in texts[number - 1]
    # Never twice: the merged file now starts with a prep page.
    assert notebook_pdf().field_notes_info(combined).already_prepended is True
    assert notebook_pdf().field_notes_info(original).already_prepended is False


def test_standup_prep_pages_are_scaled_uniformly_and_centred_to_the_original_size() -> None:
    combined, _ = _standup(field_notes_pdf(2, size=(514.0, 685.0)))
    assert set(_sizes(combined)) == {(514.0, 685.0)}
    scale = min(514 / PAGE_WIDTH, 685 / PAGE_HEIGHT)
    document = pdfium.PdfDocument(combined)
    try:
        heading = next(t for t in page_texts(document[0]) if t.text == "Meeting Notes")
    finally:
        document.close()
    offset_x = (514 - PAGE_WIDTH * scale) / 2
    offset_y = (685 - PAGE_HEIGHT * scale) / 2
    assert heading.x == pytest.approx(offset_x + 24 * scale, abs=0.01)
    assert heading.y == pytest.approx(offset_y + 650.127 * scale, abs=0.01)
    assert heading.size * scale == pytest.approx(17 * scale, abs=0.01) or heading.size == 17


def test_a_page_one_without_prep_column_is_not_mistaken_for_a_prep_page() -> None:
    info = notebook_pdf().field_notes_info(field_notes_pdf(1, first_page_text="Meeting Notes"))
    assert info.already_prepended is True  # header and the "Meeting Prep" column label
    plain = notebook_pdf().field_notes_info(field_notes_pdf(1))
    assert (plain.page_count, plain.width, plain.height) == (1, 514.0, 685.0)


# ---- N5: checks ---------------------------------------------------------------------------


def _check(layout: NotebookLayout, data: bytes, *, pages: int | None = None) -> tuple[str, ...]:
    return notebook_pdf().check(
        layout,
        data,
        data,
        expected_pages=len(layout.pages) if pages is None else pages,
        page_size=(PAGE_WIDTH, PAGE_HEIGHT),
        regular=True,
    )


def test_checks_catch_each_failure() -> None:
    pdf = notebook_pdf()
    layout = build_regular_notebook(MEETING, SHORT_PREP, pdf.measure)
    good = pdf.render(layout)
    assert _check(layout, good) == ()
    assert "page_count" in _check(layout, good, pages=len(layout.pages) + 1)
    # A run past the right edge.
    wide = replace(
        layout,
        pages=(
            replace(
                layout.pages[0],
                operations=(
                    *layout.pages[0].operations,
                    Text(400, 300, "overflowing synthetic text", Font.REGULAR, 9, 0.09),
                ),
            ),
            *layout.pages[1:],
        ),
    )
    assert "text_outside_box" in _check(wide, pdf.render(wide))
    # Prep text on page 2.
    leaked = replace(
        layout,
        pages=(
            layout.pages[0],
            Page(
                "notes", (*layout.pages[1].operations, Text(30, 400, "prep", Font.REGULAR, 8, 0.09))
            ),
            *layout.pages[2:],
        ),
    )
    assert "page_two_content" in _check(leaked, pdf.render(leaked))
    # A topic below the lowest line, on the page of today and on that of the earlier standup one.
    was = build_standup_prep(MEETING, SHORT_PREP, pdf.measure, original_pages=0)
    for made, y in ((layout, 30), (was, 241)):
        low = replace(
            made,
            pages=(
                replace(
                    made.pages[0],
                    operations=(
                        *made.pages[0].operations,
                        Text(298, y, "low", Font.REGULAR, 8.35, 0.09),
                    ),
                ),
                *made.pages[1:],
            ),
        )
        assert "rail_overrun" in _check(low, pdf.render(low))
    # A reference to a page that has no details.
    lost = replace(layout, section_pages=(("Topic", 2),))
    assert "pointer_missing" in _check(lost, good)
    # A header title running over the time string.
    over = replace(
        layout,
        pages=(
            Page(
                "topics",
                tuple(
                    replace(op, text=op.text + " WWWWWWWWWWWWWWWWWWWWWWWWWW")
                    if isinstance(op, Text) and op.x == 105
                    else op
                    for op in layout.pages[0].operations
                ),
            ),
            *layout.pages[1:],
        ),
    )
    assert "header_overlap" in _check(over, pdf.render(over))


def test_checks_refuse_a_foreign_font_and_a_wrong_page_size() -> None:
    pdf = notebook_pdf()
    original = field_notes_pdf(2)
    layout = build_standup_prep(MEETING, SHORT_PREP, pdf.measure, original_pages=2)
    native = pdf.render(layout)
    combined = pdf.merge(pdf.render(layout, page_size=(514, 685)), original)
    expected = len(layout.pages) + 2
    ok = pdf.check(
        layout, native, combined, expected_pages=expected, page_size=(514, 685), regular=False
    )
    assert ok == ()
    wrong = pdf.check(
        layout,
        native,
        combined,
        expected_pages=expected,
        page_size=(PAGE_WIDTH, PAGE_HEIGHT),
        regular=False,
    )
    assert "page_size" in wrong
    # Prepending the Helvetica Field Notes as if they were prep pages fails the font check.
    foreign = pdf.merge(original, original)
    assert "fonts" in pdf.check(
        layout, native, foreign, expected_pages=4, page_size=(514, 685), regular=False
    )


def test_the_standup_merge_is_deterministic_for_the_same_inputs() -> None:
    """Review round 1, finding 2: pdfium writes a random trailer /ID on every save."""
    import time

    original = field_notes_pdf(3)
    first, _ = _standup(original)
    time.sleep(1.1)
    second, _ = _standup(original)
    assert first == second
    other, _ = _standup(field_notes_pdf(2))
    assert other != first


def test_field_notes_with_pages_of_another_size_pass_and_stay_as_published() -> None:
    """Review round 1, finding 9: only the prep pages must match; originals are as published."""
    pdf = notebook_pdf()
    original = field_notes_pdf(3, odd_sizes={1: (792.0, 612.0), 2: (400.0, 500.0)})
    combined, layout = _standup(original)
    native = pdf.render(layout)
    expected = len(layout.pages) + 3
    assert (
        pdf.check(
            layout, native, combined, expected_pages=expected, page_size=(514, 685), regular=False
        )
        == ()
    )
    document = pdfium.PdfDocument(combined)
    try:
        sizes = [tuple(round(v) for v in document[i].get_size()) for i in range(len(document))]
    finally:
        document.close()
    assert sizes == [(514, 685)] * len(layout.pages) + [(514, 685), (792, 612), (400, 500)]


def test_an_empty_or_unreadable_field_notes_file_is_refused() -> None:
    pdf = notebook_pdf()
    with pytest.raises(ValueError):
        pdf.field_notes_info(b"")
    with pytest.raises(Exception):  # noqa: B017 - pdfium's own error type
        pdf.field_notes_info(b"%PDF-1.4 not really")


def test_every_page_is_closed_where_it_is_used_and_by_no_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pdfium is not safe for threads, and a page that is left open is closed by the garbage
    collector in whatever thread it runs: a crash of the process that draws notebooks."""
    real, closed_in = pdfium.PdfPage._close_impl, []

    def close(*given: object, **more: object) -> None:
        closed_in.append(threading.get_ident())
        real(*given, **more)

    original = field_notes_pdf()
    data, layout = _standup(original)
    gc.collect()
    opened: list[int] = []
    take, shut = pdfium.PdfDocument.get_page, pdfium.PdfDocument.close

    def collect_elsewhere() -> None:
        collector = threading.Thread(target=gc.collect)
        collector.start()
        collector.join()

    def get_page(document: pdfium.PdfDocument, index: int) -> pdfium.PdfPage:
        collect_elsewhere()
        opened.append(index)
        return take(document, index)

    def close_document(document: pdfium.PdfDocument, **more: object) -> bool:
        # It closes the pages that are still there: the danger is before it.
        collect_elsewhere()
        return bool(shut(document, **more))

    monkeypatch.setattr(pdfium.PdfPage, "_close_impl", staticmethod(close))
    monkeypatch.setattr(pdfium.PdfDocument, "get_page", get_page)
    monkeypatch.setattr(pdfium.PdfDocument, "__getitem__", get_page)
    monkeypatch.setattr(pdfium.PdfDocument, "close", close_document)
    uses: tuple[Callable[[], object], ...] = (
        lambda: notebook_pdf().field_notes_info(original),
        lambda: _check(layout, data),
        lambda: TypedPages(notebook_fonts()).page_size(original, 0),
    )
    gc.disable()
    try:
        for use in uses:
            opened.clear()
            closed_in.clear()
            use()
            assert opened and len(closed_in) == len(opened)
            assert set(closed_in) == {threading.get_ident()}
    finally:
        gc.enable()

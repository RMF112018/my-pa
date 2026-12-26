"""WP-RMNB AC-N1 and AC-N2: the notebook layout matches the Assembly Spec.

The pure half (parsing, tags, the rail) runs on a fixed-advance measure, so it
needs no font. The structural half renders the three synthetic prep bodies
(none, short, long) with the real DejaVu fonts and reads the PDF back through
pdfium: every assertion is on a drawn text object's origin, font and size, or
on a drawn line or rectangle of the layout -- never on pixels.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Final

import pypdfium2 as pdfium
import pytest

from my_pa.domain.meeting.notebook import (
    BAR,
    DARK,
    GRAY,
    INK,
    LIGHT,
    PAGE_HEIGHT,
    PAGE_WIDTH,
    DetailItem,
    Font,
    Line,
    NotebookMeeting,
    PrepSection,
    Rect,
    Text,
    build_regular_notebook,
    build_standup_prep,
    date_label,
    inline_runs,
    notebook_file_name,
    parse_prep,
    rail_item_text,
    rail_sections,
    standup_file_name,
    strip_source_tags,
    time_label,
    wrap,
)
from my_pa.infrastructure.meeting_notebooks.render import PdfText, page_texts
from tests.meeting_notebook_fixtures import LONG_PREP, MEETING, SHORT_PREP, notebook_pdf

PREPS: Final = {"none": None, "short": SHORT_PREP, "long": LONG_PREP}


def fixed(text: str, font: Font, size: float) -> float:
    """A font-free measure: every character is half its size wide (bold a little wider)."""
    return len(text) * size * (0.55 if font is Font.BOLD else 0.5)


# ---- section 3 and 6.1: naming, date and time ------------------------------------------


def _meeting(start: datetime, end: datetime | None, title: str = "T") -> NotebookMeeting:
    return NotebookMeeting("mtg_Synthetic0002", title, start, end, "America/New_York")


def test_file_name_keeps_everything_but_the_nine_forbidden_characters() -> None:
    meeting = _meeting(
        datetime(2026, 12, 4, 20, 30, tzinfo=UTC),
        None,
        ' [In Person] A/B\\C:D*E?F"G<H>I|J & K - L ',
    )
    assert notebook_file_name(meeting) == "20261204-1530-[In Person] ABCDEFGHIJ & K - L"
    assert standup_file_name(meeting) == "20261204-tbr-standup"


@pytest.mark.parametrize(
    ("start", "end", "label"),
    [
        ((14, 30), (15, 0), "9:30\u201310:00 AM ET"),
        ((16, 30), (17, 30), "11:30 AM\u201312:30 PM ET"),
        ((14, 30), None, "9:30 AM ET"),
        ((17, 5), (18, 0), "12:05\u20131:00 PM ET"),
    ],
)
def test_time_label_is_twelve_hour_with_an_en_dash(
    start: tuple[int, int], end: tuple[int, int] | None, label: str
) -> None:
    begin = datetime(2026, 12, 4, *start, tzinfo=UTC)
    finish = None if end is None else datetime(2026, 12, 4, *end, tzinfo=UTC)
    assert time_label(_meeting(begin, finish)) == label


def test_date_label_is_local_mm_dd_yy_after_three_spaces() -> None:
    late = _meeting(datetime(2026, 12, 5, 2, 0, tzinfo=UTC), None)  # 9 PM on the 4th, ET
    assert date_label(late) == "Date   12/04/26"


# ---- section 8: parsing and tags ---------------------------------------------------------


def test_source_tags_and_bare_ids_are_stripped_with_the_space_before_them() -> None:
    text = (
        "Line one [cmsg_abc123] and [mtg_x] and [notes: a] [PULSE: b] end "
        "cmsg_0123456789abcdef mtg_AbCdEf123456 kept_word"
    )
    assert strip_source_tags(text) == "Line one and and end kept_word"


def test_parsing_follows_section_8_1() -> None:
    sections = parse_prep(
        "# Title ignored\r\n"
        "Untitled paragraph\r\n"
        "\n"
        "## First\n"
        "- top\n"
        "  - nested\n"
        "    + deeper\n"
        "* star bullet\n"
        "### Sub\n"
        "#### Deeper sub\n"
        "Plain paragraph\n"
        "## Sources\n"
        "- dropped\n"
        "### dropped sub\n"
        "## Second\n"
        "**bold line** is a paragraph\n"
    )
    assert sections == (
        PrepSection(None, (DetailItem("paragraph", "Untitled paragraph"),)),
        PrepSection(
            "First",
            (
                DetailItem("bullet", "top", 0),
                DetailItem("bullet", "nested", 1),
                DetailItem("bullet", "deeper", 2),
                DetailItem("bullet", "star bullet", 0),
                DetailItem("subheading", "Sub"),
                DetailItem("subheading", "Deeper sub"),
                DetailItem("paragraph", "Plain paragraph"),
            ),
        ),
        PrepSection("Second", (DetailItem("paragraph", "**bold line** is a paragraph"),)),
    )


def test_inline_bold_code_and_emphasis() -> None:
    assert inline_runs("a **b** `c` *d* e*f") == (
        ("a ", Font.REGULAR),
        ("b", Font.BOLD),
        (" c d e*f", Font.REGULAR),
    )
    assert inline_runs("unpaired **marker") == (("unpaired **marker", Font.REGULAR),)


# ---- AC-N2: the rail -------------------------------------------------------------------


def test_rail_item_is_cut_at_105_on_a_word_and_never_inside_an_open_paren() -> None:
    assert rail_item_text("short **item**") == "short item"
    long = "word " * 30
    cut = rail_item_text(long)
    assert cut.endswith("…") and len(cut) <= 106 and not cut[:-1].endswith(" ")
    parens = "a" * 60 + " (opened but the cut lands inside this parenthetical, so it goes) tail"
    assert rail_item_text(parens) == "a" * 60 + "…"
    trailing = "x" * 98 + " yy, zz" + " more" * 10
    # Cut at 105 ("...yy, zz"), back up to the last space, strip the comma.
    assert rail_item_text(trailing) == "x" * 98 + " yy\u2026"


def test_rail_strips_trailing_punctuation_before_the_ellipsis() -> None:
    text = "y" * 100 + ", abcdefgh ij"
    assert rail_item_text(text) == "y" * 100 + "…"


def test_rail_excludes_sorts_and_round_robins() -> None:
    sections = parse_prep(
        "## Purpose\n- p\n## Unlisted\n- u1\n- u2\n## Meeting goal\n- g1\n"
        "## Gaps\n- gap\n## Questions to raise\n- q1\n- q2\n- q3\n## Project status (PULSE)\n- s\n"
        "## Waiting on me\n- w1\n## Empty\n### only a sub-heading\n"
    )
    rail = rail_sections(sections, fixed)
    assert [section.title for section in rail] == [
        "Questions to raise",
        "Waiting on me",
        "Meeting goal",
        "Unlisted",
    ]
    assert [len(section.items) for section in rail] == [3, 1, 1, 2]


def test_rail_round_robin_fills_first_items_first_under_the_budget() -> None:
    # Each section costs 14 + 12 for its first item plus 11 + 3 per one-line item.
    sections = parse_prep(
        "## Questions to raise\n"
        + "".join(f"- q{n}\n" for n in range(20))
        + "## Waiting on me\n"
        + "".join(f"- w{n}\n" for n in range(20))
    )
    rail = rail_sections(sections, fixed, budget=26 + 14 + 26 + 14 + 14)
    # Round 1: q0 (40), w0 (80); round 2: q1 (94); w1 would make 108 > 94.
    assert [[lines[0] for lines in section.items] for section in rail] == [["q0", "q1"], ["w0"]]


def test_rail_skips_an_item_that_does_not_fit_and_keeps_trying_later_ones() -> None:
    long = "word " * 20  # 100 characters: three lines in 167 pt at 8.35 pt, half advance
    sections = parse_prep(f"## Questions to raise\n- a\n- {long}\n- b\n")
    assert len(rail_lines := rail_sections(sections, fixed)[0].items[1]) > 1  # it wraps
    budget = 26 + 14 + 14 + 14  # room for three one-line items, not for the wrapped one
    rail = rail_sections(sections, fixed, budget=budget)
    assert [lines[0] for lines in rail[0].items] == ["a", "b"]
    assert rail_lines


def test_rail_drops_sections_left_without_items() -> None:
    sections = parse_prep("## Questions to raise\n- a\n## Waiting on me\n- b\n")
    rail = rail_sections(sections, fixed, budget=26 + 14)
    assert [section.title for section in rail] == ["Questions to raise"]


def test_the_drawn_rail_stays_within_its_budget_for_the_long_prep() -> None:
    layout = build_regular_notebook(MEETING, LONG_PREP, fixed)
    rail = [
        op
        for op in layout.pages[0].operations
        if isinstance(op, Text) and op.x >= 290 and 240 < op.y < 600
    ]
    assert min(op.y for op in rail) >= 247
    assert max(op.y for op in rail) == pytest.approx(588.127)


# ---- AC-N1: the drawn operators of each page -----------------------------------------------


def _ops(layout_page: object, kind: type) -> list:  # type: ignore[type-arg]
    return [op for op in layout_page.operations if isinstance(op, kind)]  # type: ignore[attr-defined]


@pytest.mark.parametrize("name", PREPS)
def test_page_order_and_count_follow_section_5(name: str) -> None:
    layout = build_regular_notebook(MEETING, PREPS[name], fixed)
    kinds = [page.kind for page in layout.pages]
    assert kinds == ["rail", "notes"] + ["detail"] * layout.detail_pages + ["blank", "blank"]
    assert len(layout.pages) == 4 + layout.detail_pages
    assert layout.detail_pages >= 1
    if name == "long":
        assert layout.detail_pages >= 2


def test_page_one_lines_and_blocks_are_at_the_spec_coordinates() -> None:
    page = build_regular_notebook(MEETING, SHORT_PREP, fixed).pages[0]
    lines = _ops(page, Line)
    assert Line(24, 627.127, 465, 627.127, 0.67, DARK) in lines  # header rule
    assert Line(278, 621.127, 278, 222.127, 0.45, DARK) in lines  # column divider
    notes = [line for line in lines if line.x0 == 24 and line.x1 == 268]
    assert [line.y0 for line in notes] == pytest.approx([593.127 - 17 * k for k in range(22)])
    assert all(line.width == 0.38 and line.gray == LIGHT for line in notes)
    assert Line(24, 222.127, 465, 222.127, 0.65, DARK) in lines  # To-Do divider
    assert Line(244, 222.127, 244, 34.127, 0.42, DARK) in lines
    boxes = _ops(page, Rect)
    assert [box.y for box in boxes] == pytest.approx([187.127 - 17 * k + 2 for k in range(10)])
    assert all((box.x, box.width, box.height, box.stroke_width) == (24, 6, 6, 0.5) for box in boxes)
    assert Line(24, 23.127, 465, 23.127, 0.38, LIGHT) in lines  # footer rule


def test_page_two_and_blank_pages_use_the_page_two_values() -> None:
    layout = build_regular_notebook(MEETING, None, fixed)
    for page in (layout.pages[1], layout.pages[-1]):
        lines = _ops(page, Line)
        notes = [line for line in lines if line.x0 == 23 and line.x1 == 465]
        assert [line.y0 for line in notes] == pytest.approx([608.5 - 17 * k for k in range(23)])
        assert Line(24, 224.2, 465, 224.2, 0.65, DARK) in lines
        assert [box.y for box in _ops(page, Rect)] == pytest.approx(
            [188.8 - 17 * k + 2 for k in range(10)]
        )
        assert Line(24, 23.127, 465, 23.127, 0.38, LIGHT) not in lines  # no footer
    blank = _ops(layout.pages[-1], Line)
    assert Line(376.6, 648.3, 465, 648.3, 0.6, LIGHT) in blank
    assert Line(24, 626.8, 465, 626.8, 0.67, DARK) in blank


def test_detail_section_bars_and_notes_block() -> None:
    layout = build_regular_notebook(MEETING, SHORT_PREP, fixed)
    detail = layout.pages[2]
    bars = _ops(detail, Rect)
    assert bars and all(
        (b.x, b.width, b.height, b.gray, b.stroke_width) == (24, 441, 15, BAR, None) for b in bars
    )
    assert bars[0].y + 15 == pytest.approx(600.127)  # the first item's top
    names = [t for t in _ops(detail, Text) if t.font is Font.BOLD and t.size == 8.75]
    assert names[0].x == 30 and names[0].y == pytest.approx(600.127 - 10.7)
    assert [t.text for t in names] == [
        "Purpose",
        "Meeting goal",
        "Questions to raise",
        "Waiting on me",
        "Sources",
    ]
    notes = [t for t in _ops(detail, Text) if t.text == "Notes / Updates"]
    assert notes and notes[0].size == 9.5 and notes[0].font is Font.BOLD


def test_standup_prep_has_no_notes_pages_and_counts_the_originals() -> None:
    layout = build_standup_prep(MEETING, SHORT_PREP, fixed, original_pages=5)
    assert [page.kind for page in layout.pages] == ["rail"] + ["detail"] * layout.detail_pages
    texts = [t.text for page in layout.pages for t in _ops(page, Text)]
    assert "Full prep on page 2." in texts
    assert f"1 / {1 + layout.detail_pages + 5}" in texts
    assert "Notes / Updates" not in texts
    assert "Field notes not yet published" not in texts
    alone = build_standup_prep(MEETING, SHORT_PREP, fixed, original_pages=0)
    assert "Field notes not yet published" in [t.text for t in _ops(alone.pages[0], Text)]
    assert alone.name == "20261204-tbr-standup"


# ---- AC-N1 rendered: read back through pdfium ----------------------------------------------


@pytest.fixture(scope="module")
def rendered() -> Iterator[dict[str, tuple[object, list[list[PdfText]]]]]:
    pdf = notebook_pdf()
    out: dict[str, tuple[object, list[list[PdfText]]]] = {}
    for name, prep in PREPS.items():
        layout = build_regular_notebook(MEETING, prep, pdf.measure)
        document = pdfium.PdfDocument(pdf.render(layout))
        try:
            pages = [page_texts(document[i]) for i in range(len(document))]
            sizes = {
                tuple(round(v, 3) for v in document[i].get_size()) for i in range(len(document))
            }
        finally:
            document.close()
        assert sizes == {(round(PAGE_WIDTH, 3), round(PAGE_HEIGHT, 3))}
        out[name] = (layout, pages)
    yield out


def _at(texts: list[PdfText], text: str) -> PdfText:
    found = [t for t in texts if t.text == text]
    assert found, (text, [t.text for t in texts])
    return found[0]


def _font(t: PdfText) -> str:
    return t.font_name.split("+", 1)[-1]


@pytest.mark.parametrize("name", PREPS)
def test_rendered_header_on_every_header_page(rendered: dict, name: str) -> None:  # type: ignore[type-arg]
    layout, pages = rendered[name]
    for index, texts in enumerate(pages):
        kind = layout.pages[index].kind  # type: ignore[attr-defined]
        if kind == "blank":
            continue
        title = {"rail": "Meeting Notes", "notes": "Meeting Notes"}.get(
            kind,
            "Prep Detail" if layout.pages[index - 1].kind != "detail" else "Prep Detail (cont.)",  # type: ignore[attr-defined]
        )
        heading = _at(texts, title)
        assert (heading.x, heading.size, _font(heading)) == (24, 17, "DejaVuSans-Bold")
        assert heading.y == pytest.approx(650.127)
        date = _at(texts, "Date 12/04/26")
        assert date.y == pytest.approx(651.127) and date.size == 9
        assert date.x + date_width(date) == pytest.approx(465, abs=0.05)
        label = _at(texts, "Meeting / Topic")
        assert (label.x, label.size) == (24, 7.6) and label.y == pytest.approx(635.127)
        time = _at(texts, "3:30\u20134:30 PM ET")
        assert time.y == pytest.approx(634.127) and time.size == 8.4
        title_text = [
            t for t in texts if t.x == pytest.approx(105) and t.y == pytest.approx(634.127)
        ]
        assert (
            title_text and title_text[0].size == 9.4 and _font(title_text[0]) == "DejaVuSans-Bold"
        )
        assert title_text[0].text.endswith("…")  # the long synthetic title is cut
        assert title_text[0].right < time.left


def date_width(text: PdfText) -> float:
    return notebook_pdf().measure("Date   12/04/26", Font.REGULAR, 9)


@pytest.mark.parametrize("name", PREPS)
def test_rendered_page_one(rendered: dict, name: str) -> None:  # type: ignore[type-arg]
    layout, pages = rendered[name]
    texts = pages[0]
    notes, prep = _at(texts, "Notes"), _at(texts, "Meeting Prep")
    assert (notes.x, prep.x, notes.size) == (24, 290, 11)
    assert notes.y == pytest.approx(610.127) == prep.y
    pointer = _at(texts, "Full prep on page 3.")
    assert (pointer.x, pointer.size) == (290, 7.4) and pointer.y == pytest.approx(232.127)
    todo, questions = _at(texts, "My To-Do & Action Items"), _at(texts, "Questions")
    assert (todo.x, questions.x, todo.size) == (24, 251, 9.5)
    assert todo.y == pytest.approx(208.127) == questions.y
    total = len(layout.pages)  # type: ignore[attr-defined]
    number = _at(texts, f"1 / {total}")
    assert number.y == pytest.approx(11.127) and number.size == 7
    footer = [t for t in texts if t.text.startswith("NOTES + PREP RAIL / ")]
    assert footer and footer[0].x == 24 and footer[0].size == 7
    rail = [t for t in texts if t.x >= 289.99 and 240 < t.y < 600]
    assert rail[0].y == pytest.approx(588.127) and rail[0].size == 8.55
    assert min(t.bottom for t in rail) > pointer.top
    bullets = [t for t in rail if t.text == "•"]
    assert all(b.x == 290 and b.size == 7.8 for b in bullets)
    items = [t for t in rail if t.x == pytest.approx(298)]
    assert all(t.size == 8.35 and t.right <= 465.5 for t in items)
    assert not any("source" in t.text.lower() for t in rail)


@pytest.mark.parametrize("name", PREPS)
def test_rendered_page_two_shows_only_title_date_and_time(rendered: dict, name: str) -> None:  # type: ignore[type-arg]
    _, pages = rendered[name]
    texts = {t.text for t in pages[1]}
    assert texts - {
        "Meeting Notes",
        "Meeting / Topic",
        "Notes",
        "My To-Do & Action Items",
        "Questions",
    } == {
        "Date 12/04/26",
        "3:30\u20134:30 PM ET",
        next(t.text for t in pages[1] if t.x == pytest.approx(105)),
    }
    notes = _at(pages[1], "Notes")
    assert notes.y == pytest.approx(614.3)


@pytest.mark.parametrize("name", PREPS)
def test_rendered_detail_pages(rendered: dict, name: str) -> None:  # type: ignore[type-arg]
    layout, pages = rendered[name]
    total = len(layout.pages)  # type: ignore[attr-defined]
    for number, texts in enumerate(pages[2:-2], start=3):
        assert _at(texts, f"{number} / {total}").size == 7
        assert _at(texts, "COMPANION / MY PA PREP").x == 24
        body = [t for t in texts if 38 <= t.y <= 600.127 and t.text not in ("•",)]
        assert all(t.left >= 23.5 and t.right <= 465.5 for t in body)
        assert all(_font(t) in ("DejaVuSans", "DejaVuSans-Bold") and t.embedded for t in texts)
        assert min(t.y for t in texts if t.y > 30) >= 38 - 0.01 or name == "none"
    all_text = " ".join(t.text for texts in pages for t in texts)
    assert "cmsg_" not in all_text and "mtg_" not in all_text
    # MPI-DDEP R02A: the detail pages keep Sources and readable tags; the rail has neither.
    kept = {
        "short": ("[notes: synthetic source line that reads as a source]",),
        "long": ("[PULSE: tag]", "a source with its id dropped"),
    }
    detail = " ".join(t.text for texts in pages[2:-2] for t in texts)
    rail = " ".join(t.text for t in pages[0])
    for text in kept.get(name, ()):
        assert text in detail and text not in rail
    if name == "none":
        assert "No meeting prep is available in My PA for this meeting." in all_text
    if name == "long":
        assert any(t.text == "Prep Detail (cont.)" for texts in pages for t in texts)
        bold = [t for texts in pages[2:-2] for t in texts if t.text == "bold"]
        assert bold and _font(bold[0]) == "DejaVuSans-Bold" and bold[0].size == 8.25
        nested = [t for texts in pages for t in texts if t.text.startswith("Nested synthetic")]
        deeper = [t for texts in pages for t in texts if t.text.startswith("Deeper nested")]
        assert nested[0].x == pytest.approx(39 + 12) and deeper[0].x == pytest.approx(39 + 24)
        sub = [t for texts in pages for t in texts if t.text == "Sub-heading inside developments"]
        assert sub[0].x == 28 and sub[0].size == 8.25


def test_rendered_colours_are_the_spec_greys() -> None:
    layout = build_regular_notebook(MEETING, SHORT_PREP, fixed)
    greys = {op.gray for page in layout.pages for op in page.operations}
    assert greys <= {INK, GRAY, DARK, LIGHT, BAR}


def _wide_bold_space(text: str, font: Font, size: float) -> float:
    """Five points a glyph; a Bold space is wider than a Regular one, as in DejaVu."""
    return sum(7.0 if (font is Font.BOLD and ch == " ") else 5.0 for ch in text) * size / 8.0


@pytest.mark.parametrize("width", [150.0, 200.0, 333.0, 441.0])
def test_wrapped_bold_lines_fit_as_drawn(width: float) -> None:
    """A space joins the run before it, so a bold line is measured with Bold spaces.

    The wrap used to budget every space as Regular; a long bold line then drew wider
    than the width it was wrapped to and ran past the right edge (N5 text_outside_box).
    """
    words = " ".join(f"word{index % 7}x" for index in range(60))
    for runs in (
        ((words, Font.BOLD),),
        ((words, Font.REGULAR),),
        (("lead ", Font.REGULAR), (words, Font.BOLD), (" tail end", Font.REGULAR)),
    ):
        lines = wrap(runs, 8.0, width, _wide_bold_space)
        assert len(lines) > 1
        for line in lines:
            drawn = sum(_wide_bold_space(text, font, 8.0) for text, font in line)
            assert drawn <= width + 1e-9

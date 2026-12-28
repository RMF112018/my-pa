"""A prep brief with layout codes (MPI-NCS 1.0): the pages, the holds and the worker.

Fictional content only. The real renderer, no rmapi, no cloud.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pypdfium2 as pdfium
import pytest

from my_pa.application.meeting_notebook_delivery import input_digest
from my_pa.contracts.ports import NotebookDeliveryKind, NotebookDeliveryStatus
from my_pa.domain.meeting.notebook import (
    PAGE_HEIGHT,
    PAGE_WIDTH,
    NotebookLayout,
    NotebookMeeting,
    Text,
)
from my_pa.domain.meeting.notebook_enriched import (
    ContentHoldError,
    build_coded_notebook,
    has_codes,
    parse_brief,
)
from tests.meeting_notebook_fixtures import notebook_pdf
from tests.unit.test_meeting_notebook_delivery import NOW, PRINCIPAL, World, _meeting

FIXTURE: Final = Path(__file__).parents[1] / "fixtures" / "notebook_codes" / "harbor_standup.md"
HARBOR: Final = FIXTURE.read_text(encoding="utf-8")
FOOTER: Final = "\n\n_Prep run: 14 items, 9 expected to be discussed (prep_render_v3)._"
MEETING: Final = NotebookMeeting(
    meeting_id="mtg_Synthetic0001",
    title="Fictional Harbor Standup",
    start_at=datetime(2026, 12, 28, 13, 15, tzinfo=UTC),
    end_at=datetime(2026, 12, 28, 14, 0, tzinfo=UTC),
    timezone_name="America/New_York",
)
SMALL: Final = """<!-- notebook:document {"version":"1.0"} -->
# Fictional review

## Key topics

### First thing
Decide the first thing.

Detail: The first thing

## The first thing

Something to read.
"""
CHART: Final = (
    '<!-- notebook:chart {"type":"horizontal-bar","title":"Bars","unit":"items",'
    '"data":"next-table","category":"Kind","value":"Count"} -->\n'
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _layout(brief: str) -> NotebookLayout:
    pdf = notebook_pdf()
    return build_coded_notebook(MEETING, brief + FOOTER, pdf.measure, brief_sha256=_sha(brief))


def _words(layout: NotebookLayout, page: int) -> str:
    texts = (op.text for op in layout.pages[page - 1].operations if isinstance(op, Text))
    return " ".join(" ".join(texts).split())


def _all(layout: NotebookLayout) -> str:
    return " ".join(_words(layout, page) for page in range(1, len(layout.pages) + 1))


def test_the_notebook_passes_the_upload_checks_and_shows_no_code() -> None:
    pdf, layout = notebook_pdf(), _layout(HARBOR)
    data = pdf.render(layout)
    assert data == pdf.render(_layout(HARBOR))
    assert (
        pdf.check(
            layout,
            data,
            data,
            expected_pages=4 + layout.detail_pages,
            page_size=(PAGE_WIDTH, PAGE_HEIGHT),
            regular=True,
        )
        == ()
    )
    with pdfium.PdfDocument(data) as document:
        shown = "".join(page.get_textpage().get_text_range() for page in document)
    assert "notebook:" not in shown and "<!--" not in shown and "cmsg_" not in shown
    assert "Prep run" not in shown


def test_page_one_is_the_key_topics_with_the_page_each_detail_starts_on() -> None:
    layout = _layout(HARBOR)
    first = _words(layout, 1)
    topics = parse_brief(HARBOR).topics
    pages = dict(layout.section_pages)
    assert len(topics) == 9
    at = 0
    for topic in topics:
        at = first.index(topic.title, at)
        assert f"See Page {pages[topic.target]}" in first[at:]
        heads = [
            op.text
            for op in layout.pages[pages[topic.target] - 1].operations
            if isinstance(op, Text) and op.size == 13.0
        ]
        assert topic.target in heads
    assert first.count("See Page") == 9
    assert "Questions" not in first and "Meeting Prep" not in first and "email_" not in first
    assert "Notes" in first and "My To-Do & Action Items" in first
    smallest = min(
        op.size for op in layout.pages[0].operations if isinstance(op, Text) and 30 < op.y < 600
    )
    assert smallest >= 8.0


def test_every_row_and_value_is_in_the_detail() -> None:
    shown = _all(_layout(HARBOR))
    for number in range(1, 61):
        assert f"Fictional obligation {number} for" in shown
    assert "Short row" in shown and "END-OF-LONG-ROW" in shown
    assert shown.count("keep") >= 180 and shown.count("very long cell") >= 150
    assert "Closeout tracker (continued)" in shown
    for value in ("1475.5", "2 to 4.5", "-75", "41.95 million USD", "$1,250,000", "not received"):
        assert value in shown
    assert "email_Reed_Dana_12/21/26" in shown
    assert "Decision: Who closes the two conditions" in shown


def test_a_chart_that_cannot_be_drawn_is_its_table_and_a_warning() -> None:
    layout = _layout(HARBOR)
    assert layout.warnings == ("chart_as_table",)
    assert _all(layout).count("Chart unavailable; values shown in table") == 1
    many = "".join(f"| Kind {n} | {n} |\n" for n in range(13))
    crowded = _layout(SMALL + "\n" + CHART + "| Kind | Count |\n|---|---|\n" + many)
    assert crowded.warnings == ("chart_as_table",) and "Kind 12" in _all(crowded)


def test_a_date_or_a_number_in_a_topic_is_not_a_reason_to_hold() -> None:
    brief = SMALL.replace("Decide the first thing.", "Decision 2 is due Dec 30; see page 4 of it.")
    assert "Decision 2 is due Dec 30; see page 4 of it. See Page 3" in _words(_layout(brief), 1)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda s: s.replace('"1.0"', '"2.0"'), "unknown_version"),
        (lambda s: s.replace("## Key topics", "## Topics"), "no_key_topics"),
        (lambda s: s.replace("Detail: The first thing", "Detail: Another"), "topic_without_its"),
        (lambda s: s.replace("Detail: The first thing\n", ""), "incomplete_topic"),
        (lambda s: s + '\n<!-- notebook:map {"a":"b"} -->\n', "unknown_code"),
        (lambda s: s + "\n<!-- notebook:chart {bad} -->\n", "bad_code"),
        (lambda s: s + "\n<!-- a note -->\n", "bad_code"),
        (lambda s: s + "\n" + CHART + "\nNo table here.\n", "code_without_its_table"),
        (lambda s: s + "\n" + CHART.replace("horizontal-bar", "pie"), "unknown_code"),
        (lambda s: s + "\n" + CHART.replace('"unit"', '"colour"'), "bad_code"),
        (lambda s: s + "\n" + CHART.replace('"title"', '"type":"line","title"'), "bad_code"),
        (
            lambda s: s + '\n<!-- notebook:callout {"type":"risk","title":"T"} -->\nOpen.\n',
            "open_callout",
        ),
        (lambda s: s + "\n<!-- notebook:page-break -->\n", "misplaced_code"),
        (lambda s: s + "\n<script>alert(1)</script>\n", "html"),
        (lambda s: s + "\n![x](https://example.com/x.png)\n", "unsupported_markdown"),
        (lambda s: s + "\n## The first thing\n\nAgain.\n", "section_named_twice"),
        (lambda s: s.replace("the first thing.", "a thing. " * 400), "topics_do_not_fit"),
    ],
)
def test_a_brief_that_cannot_be_laid_out_faithfully_is_held(
    change: Callable[[str], str], code: str
) -> None:
    assert _layout(SMALL).detail_pages == 1
    with pytest.raises(ContentHoldError) as held:
        _layout(change(SMALL))
    assert held.value.code.startswith(code)


def _line_chart(rows: str, series: str = '"A"', columns: str = "A") -> str:
    code = CHART.replace("horizontal-bar", "line").replace(
        '"value":"Count"', f'"series":[{series}]'
    )
    head = "| Kind | " + columns + " |\n" + "|---" * (columns.count("|") + 2) + "|\n"
    return SMALL + "\n" + code + head + rows


def _bars(title: str, rows: str, kind: str = "horizontal-bar") -> str:
    code = CHART.replace('"Bars"', f'"{title}"').replace("horizontal-bar", kind)
    head = "| Kind | Count |\n|---|---|\n"
    if kind == "range-bar":
        code = code.replace('"value":"Count"', '"low":"Low","high":"High"')
        head = "| Kind | Low | High |\n|---|---|---|\n"
    return code + head + rows


@pytest.mark.parametrize(
    "brief",
    [
        _line_chart("| November 30 | 1 |\n| December 14 | 3 |\n| December 28 | 141950000.25 |\n"),
        _line_chart("| One | 10000000000000000000 |\n| Two | 10000000000000000000 |\n"),
        _line_chart("| Only | 5 |\n"),
        _line_chart("| " + "A long label " * 12 + "| 5 |\n"),
        _line_chart(
            "| One | 1 | 2 | 3 | 4 | 5 |\n| Two | 2 | 3 | 4 | 5 | 6 |\n",
            '"A","B","C","D","E"',
            "A | B | C | D | E",
        ),
        SMALL + "\n" + _bars("Range", "| X | 1234567890.12 | 2234567890.12 |\n", "range-bar"),
        *(
            SMALL + "\nLine.\n" * lines + "\n" + _bars("Long title " * 45, "| X | 5 |\n")
            for lines in range(0, 34, 3)
        ),
        *(
            SMALL
            + "\nLine.\n" * lines
            + "\n### Sub\n\n| "
            + "head " * 30
            + "| B |\n|---|---|\n| "
            + "word " * 900
            + "| LAST |\n"
            for lines in range(0, 34, 5)
        ),
    ],
)
def test_no_label_title_or_row_leaves_the_page(brief: str) -> None:
    pdf, layout = notebook_pdf(), _layout(brief)
    data = pdf.render(layout)
    size = (PAGE_WIDTH, PAGE_HEIGHT)
    pages = 4 + layout.detail_pages
    assert pdf.check(layout, data, data, expected_pages=pages, page_size=size, regular=True) == ()
    for page in layout.pages[2:-2]:  # a heading is never left alone on a page
        assert sum(isinstance(op, Text) for op in page.operations) > 10


@pytest.mark.parametrize(
    "name", ["Cost \\| schedule", "\\[draft\\] plan", "RFI\\_12", "Notes in C#", "Plan [notes: x]"]
)
def test_a_topic_finds_its_section_however_the_name_is_written(name: str) -> None:
    layout = _layout(SMALL.replace("The first thing", name))
    assert "\\" not in _all(layout) and "See Page 3" in _words(layout, 1)


def test_literal_text_is_shown_and_empty_lines_are_not() -> None:
    brief = (
        SMALL.replace("Decide the first thing.", "#12 is open.")
        + "\nUse the \\<owner\\> field, <TBD> and a <b, and c> d.\n\n> Quoted\n>\n>again\n\n"
        + "| A | B |\n|---|---|\n| 1 | 2 |\n- after | the table\n- [cmsg_abcdef0123456789]\n"
    )
    layout = _layout(brief)
    assert "Use the <owner> field, <TBD> and a <b, and c> d." in _words(layout, 3)
    assert "Quoted again" in _words(layout, 3) and "after | the table" in _words(layout, 3)
    assert "#12 is open." in _words(layout, 1)
    assert not any(
        isinstance(op, Text) and op.text.strip() in (">", "-") for op in layout.pages[2].operations
    )


TAG: Final = "[cmsg_abcdef0123456789 | email_Reed_Dana_12/21/26]"


def test_only_a_section_name_loses_its_source_label() -> None:
    lines = f"### Part {TAG}\n\n#12 is open {TAG}\n\n| A | B |\n|---|---|\n#2 | Ann {TAG}\n"
    layout = _layout(SMALL.replace("## The first thing", f"## The first thing {TAG}") + lines)
    assert _words(layout, 3).count("[email_Reed_Dana_12/21/26]") == 3


def test_a_comparison_is_not_a_quote() -> None:
    shown = _words(_layout(SMALL + "\n>= 5 days late\n\n>50% complete\n\n> Quoted\n"), 3)
    assert ">= 5 days late" in shown and ">50% complete" in shown and "> Quoted" not in shown


METRICS: Final = (
    '<!-- notebook:metrics {"title":"Four","data":"next-table","label":"M","value":"V",'
    '"unit":"U"} -->\n| M | V | U |\n|---|---|---|\n'
    + "".join(f"| Metric {n} | {n} | items |\n" for n in range(4))
)


@pytest.mark.parametrize("block", ["line", "stacked-bar", "metrics"])
def test_a_heading_is_on_the_page_of_what_it_names(block: str) -> None:
    rows = "".join(f"| K{n} | {n} | 2 | 3 |\n" for n in range(5))
    body = METRICS if block == "metrics" else _line_chart(rows, '"A","B","C"', "A | B | C")
    body = body.removeprefix(SMALL).replace('"line"', f'"{block}"')
    for lines in range(40):
        layout = _layout(SMALL + "\nLine.\n" * lines + "\n### Sub\n\n" + body)
        page = next(n for n in range(3, 9) if "Sub" in _words(layout, n))
        assert ("Four" if block == "metrics" else "Bars (items)") in _words(layout, page), lines


def test_only_the_brief_its_prep_run_sent_is_laid_out() -> None:
    measure = notebook_pdf().measure
    with pytest.raises(ContentHoldError, match="brief_is_not_the_one_sent"):
        build_coded_notebook(MEETING, SMALL + "More." + FOOTER, measure, brief_sha256=_sha(SMALL))
    # A prep written without a run has no digest and no added line.
    assert build_coded_notebook(MEETING, SMALL, measure, brief_sha256=None).detail_pages == 1


# --- the worker --------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = tmp_path / "workspace"
    root.mkdir()
    world = World(root)
    world.pdf = notebook_pdf()  # type: ignore[assignment]
    return world


def test_the_worker_delivers_a_coded_brief_once(world: World) -> None:
    meeting = replace(_meeting(prep=HARBOR + FOOTER), prep_brief_sha256=_sha(HARBOR))
    world.meetings[meeting.meeting_id] = meeting
    service = world.service()
    assert service.run_due(PRINCIPAL).counts == {"delivered": 1}
    assert service.run_due(PRINCIPAL).counts == {"unchanged": 1}
    built = service.build(meeting)
    assert built.failures == () and built.layout.pages[0].kind == "topics"
    warned = [e for e in world.logs if e["event"] == "meeting_notebooks.layout_warnings"]
    assert [e["warnings"] for e in warned] == [["chart_as_table"]]


def test_the_worker_holds_a_broken_brief_and_sends_the_corrected_one(world: World) -> None:
    broken = SMALL.replace("Detail: The first thing", "Detail: Another")
    meeting = replace(_meeting(prep=broken + FOOTER), prep_brief_sha256=_sha(broken))
    world.meetings[meeting.meeting_id] = meeting
    service = world.service()
    assert service.run_due(PRINCIPAL).counts == {"failed_check": 1}
    row = world.rows[(meeting.meeting_id, 1, NotebookDeliveryKind.REGULAR)]
    assert (row.status, row.reason_code) == (NotebookDeliveryStatus.FAILED, "check")
    assert service.run_due(PRINCIPAL).counts == {"failed_check": 1}
    held = [e for e in world.logs if e["event"] == "meeting_notebooks.layout_held"]
    assert [e["reason"] for e in held] == ["topic_without_its_section"]
    fixed = replace(meeting, prep_version_number=2, prep_markdown=SMALL, prep_brief_sha256=None)
    world.meetings[meeting.meeting_id] = fixed
    assert service.run_due(PRINCIPAL).counts == {"delivered": 1}


def test_an_error_in_the_layout_is_recorded_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> NotebookLayout:
        raise ZeroDivisionError

    monkeypatch.setattr("my_pa.application.meeting_notebook_delivery.build_coded_notebook", broken)
    world.meetings["mtg_Synthetic0001"] = _meeting(prep=SMALL)
    service = world.service()
    assert [service.run_due(PRINCIPAL).counts for _ in range(2)] == [{"failed_check": 1}] * 2
    held = [e["reason"] for e in world.logs if e["event"] == "meeting_notebooks.layout_held"]
    assert held == ["layout_error"]


def test_a_brief_without_codes_keeps_its_notebook_and_its_digest(world: World) -> None:
    plain = _meeting(start=NOW + timedelta(minutes=45))
    assert not has_codes(plain.prep_markdown)
    assert world.service().build(plain).layout.pages[0].kind == "rail"
    # The digest the installed release computes for the same inputs.
    assert input_digest(plain, NotebookDeliveryKind.REGULAR, "/Folder") == PLAIN_DIGEST


PLAIN_DIGEST: Final = "3ae5ef38f65a9a17989536a0e3ab3b082fb911809e062c6a3bb8beb57b28a2d0"

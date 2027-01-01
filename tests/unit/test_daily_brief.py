"""The daily report's body, notebook and readiness gate (delivery contract R06): pure parts.

Every name and number is fictional. The renderer is the real one (skipped without DejaVu).
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import pytest

from my_pa.domain.meeting.notebook import PAGE_HEIGHT, PAGE_WIDTH, Text, plain_text
from my_pa.domain.meeting.notebook_enriched import ContentHoldError, build_coded_notebook
from my_pa.domain.reports.content import content_of
from my_pa.domain.reports.daily_brief import (
    DailyBriefHold,
    Preflight,
    RegisterRef,
    ReportRef,
    admit,
    canonical,
    check_placed,
    client_intent_id,
    day_times,
    is_operating_day,
    next_day,
    notebook_of,
    report_title,
    strict_json,
)
from my_pa.domain.reports.daily_brief_markdown import (
    OWN_WORDING,
    PROJECTION_SCHEMA,
    ProjectionError,
    compose,
)
from my_pa.domain.reports.daily_brief_notebook import (
    OPENING,
    PROFILE,
    TOPICS,
    changed_texts,
    layout_sha256,
    missing_words,
)
from my_pa.domain.reports.daily_qualification import (
    AMENDMENT_SHA256,
    OVERLAY_SHA256,
    RECORD_NAME,
    check_record,
)
from my_pa.domain.reports.daily_start import Start, read_start, start_document
from my_pa.domain.reports.vocabulary import ContentFormat
from my_pa.infrastructure.meeting_notebooks.render import page_texts
from tests.daily_accountability_fixtures import EXPECTED, full_day
from tests.daily_brief_fixtures import DAY, day_files, file_ref, projection
from tests.daily_qualification_fixtures import AMENDMENT, OVERLAY, notebook_day
from tests.meeting_notebook_fixtures import MEETING, notebook_fonts, notebook_pdf

ROOT = "DAYS/2027-02-09"
NOW = day_times(DAY).cutoff + timedelta(minutes=80)


def _one(*blocks: dict[str, Any], sections: int = 1) -> dict[str, Any]:
    """The least opening, on page 1, then the blocks in each section from page 2 on."""
    said = [{"type": "text", "text": "Nothing is due."}]
    first, second = OPENING
    names = [f"Part {n}" for n in range(1, sections + 1)]
    return {
        "schema": PROJECTION_SCHEMA,
        "operating_date": DAY.isoformat(),
        "topics": [
            {"title": title, "summary": "None today", "section": section}
            for title, section in TOPICS.items()
        ],
        "sections": [
            {"title": first, "blocks": said},
            {"title": second, "blocks": said, "continues": True},
            *(
                {"title": name, "blocks": list(blocks) or [{"type": "text", "text": "Body."}]}
                for name in names
            ),
        ],
    }


def _draw(value: dict[str, Any], *, limited: bool = False) -> Any:  # noqa: ANN401
    return notebook_of(DAY, compose(value, day=DAY).body, notebook_pdf().measure, limited=limited)


def _bars(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "type": "chart",
        "kind": "horizontal-bar",
        "title": "Costs",
        "unit": "USD",
        "category": "Item",
        "series": ["Cost"],
        "rows": [["Before", "342766.91"], ["After", "422766.91"]],
    } | changes


# --- the body ------------------------------------------------------------------------------


def test_the_body_is_the_projection_word_for_word_and_the_same_each_time() -> None:
    value = projection()
    first, second = compose(value, day=DAY), compose(copy.deepcopy(value), day=DAY)
    assert first == second
    assert first.body.startswith(
        '<!-- notebook:document {"version": "1.0"} -->\n# TBR Daily Executive Briefing\n'
    )
    placed = [p for s in value["sections"] for b in s["blocks"] for p in b.get("placements", [])]
    assert [p.placement for p in first.placements] == placed
    assert len(placed) == 1 + 8 + 13 + 36 + 40 + 20
    for section in value["sections"]:
        for block in section["blocks"]:
            if block["type"] == "entry":
                assert block["title"].replace("|", "\\|") in first.body
                assert block["text"].strip() in first.body


def test_an_email_in_other_words_is_marked_and_told_and_stops_no_report() -> None:
    wrong = ("Email from Lee, 02/03/27", "Mail from Kim Park, Feb. 8, 4:10 p.m.")
    right = "Email from Lee Arden at 4:10 PM on 02/08/2027 with subject Gate"
    old = (
        "Earlier action list, February 8, 2027: email, Email from Lee, RE: Slab (not checked since)"
    )
    entry = {"type": "entry", "title": "T", "text": "x", "reference": wrong[1]}
    given = [{"type": "source", "text": text} for text in (wrong[0], right, old)]
    made = compose(_one(*given, entry), day=DAY)
    lines = [line for line in made.body.splitlines() if line.startswith("Source: ")]
    assert lines == [
        f"Source: {wrong[0]} {OWN_WORDING}", f"Source: {right}", f"Source: {old}",
        f"Source: {wrong[1]} {OWN_WORDING}",
    ]  # fmt: skip
    # Every one at once, with its place.
    assert [text for _, text in made.own_wording] == list(wrong)
    assert [where[-9:] for where, _ in made.own_wording] == ["blocks[0]", "blocks[3]"]
    drawn = notebook_of(DAY, made.body, notebook_pdf().measure, limited=False)
    assert changed_texts(drawn.brief, made.texts) == ()
    # Ten of them are named in one answer, and an id is refused all the same.
    ten = [{"type": "source", "text": f"Email from Lee, 02/{n:02}/27"} for n in range(1, 11)]
    assert len(compose(_one(*ten), day=DAY).own_wording) == 10
    hidden = {"type": "source", "text": "Email from Lee, cmsg_0123456789abcdef01"}
    with pytest.raises(ProjectionError, match="machine_identifier"):
        compose(_one(*ten, hidden), day=DAY)


@pytest.mark.parametrize(
    ("block", "code"),
    [
        ({"type": "video"}, "unknown_block"),
        ({"type": "text", "text": ""}, "empty_text"),
        ({"type": "text", "text": "x", "colour": "red"}, "wrong_fields"),
        ({"type": "text", "text": "See <!-- notebook:page-break -->"}, "layout_code_in_text"),
        ({"type": "text", "text": "From mtg_ABCDEFGH12345678 today"}, "machine_identifier"),
        ({"type": "table", "headers": ["A", "B"], "rows": [["only one"]]}, "table_row_width"),
        ({"type": "table", "headers": ["A", "A"], "rows": [["1", "2"]]}, "table_headers"),
        (_bars(rows=[["Before", "Unknown"]]), "chart_value"),
        (_bars(rows=[["Before", "NaN"]]), "chart_value"),
        (_bars(rows=[["Before", "1e3"]]), "chart_value"),
        (_bars(rows=[["Before", 3]]), "chart_value"),
        (_bars(rows=[["Before", "007"]]), "chart_value"),
        (
            _bars(kind="range-bar", series=["Low", "High"], rows=[["A", "31", "31.00"]]),
            "chart_value",
        ),
        (_bars(kind=[]), "unknown_chart"),
        (
            {"type": "table", "headers": ["A", "B"], "rows": [["1", "2"]], "right": 5},
            "table_alignment",
        ),
        ({"type": "text", "text": "grid 2**3 and 4**5 done"}, "markup_in_text"),
        ({"type": "text", "text": "Area *A* and *B*"}, "markup_in_text"),
        ({"type": "text", "text": "use `x` tick"}, "markup_in_text"),
        ({"type": "text", "text": "C:\\Users"}, "markup_in_text"),
        ({"type": "text", "text": "- dash first"}, "markup_in_text"),
        ({"type": "callout", "kind": "risk", "title": "T", "lines": ["-"]}, "markup_in_text"),
        ({"type": "heading", "text": "Open lots #", "level": 3}, "name_not_plain"),
        ({"type": "entry", "title": "RFI count ##", "text": "x"}, "name_not_plain"),
        (_bars(kind="pie"), "unknown_chart"),
        ({"type": "callout", "kind": "party", "title": "T", "lines": ["x"]}, "unknown_callout"),
        ({"type": "heading", "text": "T", "level": 2}, "heading_level"),
    ],
)
def test_what_cannot_be_said_exactly_is_refused(block: dict[str, Any], code: str) -> None:
    with pytest.raises(ProjectionError) as refused:
        compose(_one(block), day=DAY)
    assert refused.value.code == code


def test_a_projection_is_of_one_day_and_places_an_item_once() -> None:
    with pytest.raises(ProjectionError, match="another_day"):
        compose(projection(), day=DAY + timedelta(days=1))
    twice = {"type": "text", "text": "x", "placements": ["one"]}
    with pytest.raises(ProjectionError, match="placed_twice"):
        compose(_one(twice, twice), day=DAY)
    lost = _one()
    lost["topics"][0]["section"] = "Nowhere"
    with pytest.raises(ProjectionError, match="not_the_opening"):
        compose(lost, day=DAY)


def test_an_email_in_other_words_is_marked_in_the_tables_too_and_told_once() -> None:
    """The register on page 10 repeated, without the mark, what page 3 had marked."""
    wrong, only_here = "Mail from Lee [HB], Feb. 8, 4:10 p.m.", "Email from Kim, 02/08/27"
    right = "Email from Lee Arden at 4:10 PM on 02/08/2027 with subject Gate"
    unknown = f"{right} (when it reached us is not known)"
    line = {"type": "source", "text": f"{wrong} (record)"}
    tables = [
        {
            "type": "table",
            "headers": ["No.", "What is owed", column],
            "rows": [
                ["1", only_here, wrong],
                ["2", "x", right],
                ["3", "x", ""],
                ["4", "x", unknown],
                ["5", "x", only_here],
            ],
        }
        for column in ("Latest evidence", "Evidence", "Basis and driver")
    ]
    made = compose(_one(line, *tables), day=DAY)
    cells = [row.split(" | ")[1:] for row in made.body.splitlines() if re.match(r"\| \d \|", row)]
    shown = wrong.replace("[", "\\[").replace("]", "\\]")
    marked = [
        [only_here, f"{shown} {OWN_WORDING} |"], ["x", f"{right} |"], ["x", " |"],
        ["x", f"{unknown} |"], ["x", f"{only_here} {OWN_WORDING} |"],
    ]  # fmt: skip
    assert [[c.strip() for c in row] for row in cells[:10]] == [
        [c.strip() for c in row] for row in marked * 2
    ]
    # Another column is a sentence of its own, and a title is the action's.
    assert cells[10][1] == f"{shown} |"
    assert [text for _, text in made.own_wording] == [f"{wrong} (record)", only_here]
    drawn = notebook_of(DAY, made.body, notebook_pdf().measure, limited=False)
    assert changed_texts(drawn.brief, made.texts) == ()


def test_a_section_or_a_topic_in_the_words_of_a_citation_costs_no_day() -> None:
    title = "Notes from the meeting OAC at 9:30 AM on 02/08/2027"
    value = _one({"type": "text", "text": "The pour moves."})
    value["sections"][-1]["title"] = title
    for topic, words in zip(value["topics"], (title, f"The pour moves. {title}"), strict=False):
        topic["summary"] = words
    made = compose(value, day=DAY)
    drawn = notebook_of(DAY, made.body, notebook_pdf().measure, limited=False)
    assert changed_texts(drawn.brief, made.texts) == ()
    assert f"\n## {title}\n" in made.body
    assert [topic.summary for topic in drawn.brief.topics][:2] == [title, "The pour moves."]


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("Pour. {}", "Pour."),
        ("Pour. {}. {}", "Pour."),
        ("Pour.\n{}", "Pour."),
        ("Pour. **Email** {rest}", "Pour."),
        ("Pour. \u200b{}", "Pour."),
        ("Pour ({}) ({})", "Pour"),
        ("Pour. Notes from the meeting OAC at 9:30 AM on 02/08/2027 ({})", "Pour."),
        ("({})", "({})"),
        ("Source: {}", "Source: {}"),
        ("[{}]", "[{}]"),
        ("Answer {}", "Answer {}"),
    ],
)
def test_a_summary_with_a_citation_is_read_back_as_it_was_written(said: str, shown: str) -> None:
    mail = "Email from Alice at 9:14\u00a0AM on 12/30/2026 with subject Crane"
    value = _one({"type": "text", "text": "The pour moves."})
    value["topics"][0]["summary"] = said.format(mail, mail, rest=mail.removeprefix("Email "))
    made = compose(value, day=DAY)
    drawn = notebook_of(DAY, made.body, notebook_pdf().measure, limited=False)
    assert changed_texts(drawn.brief, made.texts) == ()
    summary = plain_text(drawn.brief.topics[0].summary)
    assert summary == shown.format(mail.replace("\u00a0", " "))


def test_a_source_on_a_line_of_its_own_is_kept_only_where_the_topic_has_no_other_text() -> None:
    source = "Source: Notes from the meeting OAC at 9:30 AM on 02/08/2027"
    value = _one({"type": "text", "text": "The pour moves."})
    value["topics"][0]["summary"] = "Pour."
    body = compose(value, day=DAY).body
    for said, shown in ((f"Pour.\n{source}", "Pour."), (source, source)):
        text = body.replace("\nPour.\n", f"\n{said}\n", 1)
        assert text != body
        drawn = notebook_of(DAY, text, notebook_pdf().measure, limited=False)
        assert drawn.brief.topics[0].summary == shown


def test_nothing_comes_before_the_answers() -> None:
    cover = _one()
    cover["sections"].insert(0, {"title": "Dashboard", "blocks": [{"type": "text", "text": "x"}]})
    with pytest.raises(ProjectionError, match="not_the_opening"):
        compose(cover, day=DAY)
    lost = {"type": "table", "headers": ["No.", "Detail"], "rows": [["1", "Nowhere"]]}
    with pytest.raises(ProjectionError, match="detail_without_its_heading"):
        compose(_one(lost), day=DAY)


def test_text_that_looks_like_markdown_stays_text() -> None:
    said = "Use A|B, <5 days, [draft] 2*3, snake_case and 50%"
    table = {"type": "table", "headers": ["Name", "Text"], "rows": [["a|b", said]]}
    late = {"type": "callout", "kind": "risk", "title": "T", "lines": ["> 5 days late", "#7 open"]}
    lines = [{"type": "text", "text": text} for text in (said, "# 3", "3. Third", "> 9 is a lot")]
    bold = {"type": "text", "text": "Release **to ownership** first"}
    value = _one(*lines, table, late, bold)
    drawn, composed = _draw(value), compose(value, day=DAY)
    assert changed_texts(drawn.brief, composed.texts) == ()
    words = [t.text for page in drawn.layout.pages for t in page.operations if isinstance(t, Text)]
    text = " ".join(words)
    for word in (
        "A|B,",
        "<5",
        "[draft]",
        "2*3,",
        "a|b",
        "# 3",
        "> 5 days late",
        "> 9 is",
        "to ownership",
    ):
        assert word in text


def test_a_source_says_so_once() -> None:
    said = [
        {"type": "source", "text": "Source: One."},
        {"type": "source", "text": "Two."},
        {"type": "entry", "title": "T", "text": "x", "reference": "Source: Three."},
    ]
    lines = compose(_one(*said), day=DAY).body.splitlines()
    assert [line for line in lines if "Source" in line] == [
        "Source: One.",
        "Source: Two.",
        "Source: Three.",
    ]


def test_a_summary_that_page_one_would_shorten_is_refused() -> None:
    for summary in ("Decide [notes: owner has not agreed] on steel", "> late", "- late"):
        value = _one()
        value["topics"][0]["summary"] = summary
        with pytest.raises(ProjectionError):
            compose(value, day=DAY)


def test_the_body_is_compared_with_the_projection_itself() -> None:
    value = projection()
    composed, drawn = compose(value, day=DAY), _draw(value, limited=True)
    limits = ["The mail review is not complete."]
    placed = len(composed.placements)
    check_placed(composed, drawn, limitations=limits, placed=placed)
    lost = replace(composed, texts=(*composed.texts, "Never written down"))
    fewer = replace(composed, blocks=composed.blocks + 1)
    for made, limitations, count, code in (
        (composed, limits, placed - 1, "coverage"),
        (composed, ["Not in the report."], placed, "limitation_not_said"),
        (fewer, limits, placed, "blocks_differ"),
        (lost, limits, placed, "text_changed"),
    ):
        with pytest.raises(DailyBriefHold, match=code):
            check_placed(made, drawn, limitations=limitations, placed=count)


def test_a_name_that_stands_twice_is_not_read() -> None:
    with pytest.raises(DailyBriefHold, match="projection_unreadable"):
        strict_json(b'{"text": "Steel is late", "text": "Steel is fine"}', "projection_unreadable")


# --- the notebook --------------------------------------------------------------------------


def test_the_whole_day_is_drawn_linked_and_checked() -> None:
    composed = compose(projection(), day=DAY)
    drawn = _draw(projection(), limited=True)
    layout = drawn.layout
    assert layout.name == "2027-02-09 - TBR Daily Executive Briefing"
    assert len(drawn.brief.blocks) == composed.blocks == len(drawn.block_pages)
    renderer = notebook_pdf()
    pdf = renderer.render(layout)
    assert pdf == renderer.render(layout)
    size = (PAGE_WIDTH, PAGE_HEIGHT)
    count = len(layout.pages)
    assert (
        renderer.check(layout, pdf, pdf, expected_pages=count, page_size=size, regular=True) == ()
    )
    document = pdfium.PdfDocument(pdf)
    texts = [[t.text for t in page_texts(document[n])] for n in range(count)]
    # From the PDF itself, not from the layout: every word of the body was drawn.
    assert missing_words(drawn.brief, [t for page in texts for t in page]) == ()
    for name, page in layout.section_pages:
        assert name in texts[page - 1], (name, page)
    outline = [(i.get_title(), i.get_dest().get_index() + 1) for i in document.get_toc()]
    assert outline == [*layout.section_pages]
    # Every placed item is on the page the map says.
    for placement in composed.placements:
        first, last = drawn.block_pages[placement.first][0], drawn.block_pages[placement.last][1]
        assert 1 <= first <= last <= count
    entry = next(p for p in composed.placements if p.placement == "action-HB-030")
    assert any("HB-030" in text for text in texts[drawn.block_pages[entry.first][0] - 1])


def test_links_open_the_printed_pages() -> None:
    drawn = _draw(projection())
    document = pdfium.PdfDocument(notebook_pdf().render(drawn.layout))
    pages = dict(drawn.layout.section_pages)

    def targets(number: int) -> list[int]:
        page, at, found = document[number - 1], pdfium_c.c_int(0), []
        link = pdfium_c.FPDF_LINK()
        while pdfium_c.FPDFLink_Enumerate(page.raw, at, link):
            dest = pdfium_c.FPDFLink_GetDest(document.raw, link)
            found.append(pdfium_c.FPDFDest_GetDestPageIndex(document.raw, dest) + 1)
        return found

    detail = pages["Action register"]
    assert sorted(targets(1)) == [1, 1, 2, 2, detail, detail, detail]
    # The first page after the answers says where the rest is.
    assert set(targets(pages["Executive dashboard"])) >= set(list(pages.values())[3:])
    printed = " ".join(t.text for t in drawn.layout.pages[0].operations if isinstance(t, Text))
    assert re.findall(r"p\. (\d+)", printed)[-3:] == [str(pages["Action register"])] * 3


def test_a_meeting_still_has_nine_topics_at_most() -> None:
    topics = "".join(f"### Topic {n}\nSummary.\nDetail: One\n" for n in range(10))
    body = (
        f'<!-- notebook:document {{"version":"1.0"}} -->\n# T\n## Key topics\n{topics}## One\nx\n'
    )
    with pytest.raises(ContentHoldError, match="number_of_topics"):
        build_coded_notebook(MEETING, body, notebook_pdf().measure, brief_sha256=None)


@pytest.mark.parametrize(
    ("block", "code"),
    [
        (_bars(rows=[[f"Item {n}", "1"] for n in range(13)]), "chart_not_drawable"),
        (_bars(rows=[["Same", "1"], ["Same", "2"]]), "chart_not_drawable"),
        (_bars(kind="stacked-bar", rows=[["All", "-1"]]), "chart_not_drawable"),
        (_bars(kind="stacked-bar", rows=[["All", "0"]]), "chart_not_drawable"),
        (
            _bars(
                kind="range-bar", series=["Low", "High"], rows=[["A", "1191168.00", "1394188.25"]]
            ),
            "chart_not_drawable",
        ),
        (
            _bars(kind="range-bar", series=["Low", "High"], rows=[["A", "2", "1"]]),
            "chart_not_drawable",
        ),
    ],
)
def test_a_chart_that_cannot_be_drawn_holds_the_notebook(block: dict[str, Any], code: str) -> None:
    with pytest.raises(ContentHoldError) as held:
        _draw(_one(block))
    assert held.value.code == code


def test_a_chart_prints_every_digit_of_its_table() -> None:
    share = _bars(title="Shares", unit="%", rows=[["Model", "83.959"], ["Paid", "-0.5"]])
    parts = _bars(
        kind="stacked-bar",
        title="All",
        unit="items",
        series=["Open", "Shut"],
        rows=[["Now", "23", "34"]],
    )
    drawn = _draw(_one(_bars(), share, parts))
    texts = {t.text for t in drawn.layout.pages[1].operations if isinstance(t, Text)}
    assert {"$342,766.91", "$422,766.91", "83.959%", "-0.5%", "Open: 23", "Shut: 34"} <= texts
    assert "All: Now, 57 items" in texts


def test_a_change_to_a_meetings_charts_leaves_a_reports_charts_alone() -> None:
    """Its line has no printed scale, and a value stands where the approved pages have it."""
    line = _bars(kind="line", title="Trend", rows=[["Mon", "1001"], ["Tue", "1004.50"]])
    drawn = _draw(_one(_bars(), line)).layout
    texts = [t for t in drawn.pages[1].operations if isinstance(t, Text)]
    said = {t.text for t in texts}
    assert {"$1,001", "$1,004.50", "Mon", "Tue"} <= said
    assert not [text for text in said if text.startswith("Scale:")]
    assert {t.x for t in texts if t.text in ("$342,766.91", "$422,766.91")} == {390}


def test_a_body_of_another_title_or_with_a_broken_code_holds() -> None:
    body, measure = compose(_one(_bars()), day=DAY).body, notebook_pdf().measure
    for old, new, code in (
        ("# TBR Daily Executive Briefing", "# Another title", "title_is_not_the_report"),
        ('"version": "1.0"', '"version": "9.0"', "unknown_version"),
        ("notebook:chart {", "notebook:grafic {", "unknown_code"),
        ('"data": "next-table"', '"data": "next-table", "data": "x"', "bad_code"),
        ("Detail: My day", "Detail: My week", "topic_without_its_section"),
    ):
        assert old in body
        with pytest.raises(ContentHoldError) as held:
            notebook_of(DAY, body.replace(old, new), measure, limited=False)
        assert held.value.code == code


def test_a_long_table_repeats_its_header_and_keeps_every_row() -> None:
    rows = [[f"Row {n}", "word " * (n % 40 + 1)] for n in range(300)]
    drawn = _draw(_one({"type": "table", "headers": ["Name", "Text"], "rows": rows}))
    pages = [[t.text for t in p.operations if isinstance(t, Text)] for p in drawn.layout.pages[1:]]
    assert len(pages) > 5 and all("Name" in page and len(page) > 6 for page in pages)
    assert [t for page in pages for t in page if t.startswith("Row ")] == [r[0] for r in rows]


# --- the calendar --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "operating"),
    [
        ("2026-12-28", True),
        ("2026-12-24", False),
        ("2026-12-25", False),
        ("2026-12-26", False),
        ("2026-12-31", False),
        ("2027-01-01", False),
        ("2027-05-31", False),
        ("2027-07-05", False),
        ("2027-07-02", True),
        ("2027-09-06", False),
        ("2027-11-25", False),
        ("2027-11-26", False),
        ("2027-12-24", False),
        ("2027-12-27", True),
        # New Year's Day 2028 is a Saturday: kept on the Friday, in the year before.
        ("2027-12-31", False),
        ("2026-07-03", False),
    ],
)
def test_operating_days(day: str, operating: bool) -> None:
    assert is_operating_day(date.fromisoformat(day)) is operating


def test_the_days_moments_follow_new_york_through_the_clock_change() -> None:
    winter, summer = day_times(date(2027, 3, 12)), day_times(date(2027, 3, 15))
    assert winter.cutoff == datetime(2027, 3, 12, 7, 45, tzinfo=UTC)
    assert summer.cutoff == datetime(2027, 3, 15, 6, 45, tzinfo=UTC)
    assert summer.recovery_stops - summer.cutoff == timedelta(hours=2, minutes=45)
    assert client_intent_id(DAY) == "tbr-briefing-2027-02-09"
    assert report_title(DAY) == "TBR Daily Executive Briefing - Tuesday, February 9, 2027"


# --- the gate ------------------------------------------------------------------------------


def _files(**changes: Any) -> tuple[bytes, bytes, dict[str, Any]]:  # noqa: ANN401
    values: dict[str, Any] = {
        "report": ReportRef("grpt_Fictional01", "grver_Fictional01", 1, "a" * 64, "b" * 64, 9),
        "action_register": RegisterRef("grpt_Fictional02", "grver_Fictional02", 4, "c" * 64),
        "pulse_register": RegisterRef("grpt_Fictional03", "grver_Fictional03", 4, "d" * 64),
        "preflight": Preflight(PROFILE, "e" * 64, 19),
        "projection_bytes": b"{}",
        "placed": 5,
    }
    return day_files(ROOT, **(values | changes))


def _again(manifest: dict[str, Any], **ready_changes: Any) -> tuple[bytes, bytes]:  # noqa: ANN401
    """READY for a changed manifest, both consistent with each other."""
    from my_pa.domain.reports.daily_brief import ready_document
    from tests.daily_brief_fixtures import file_ref

    data = canonical(manifest)
    ref = file_ref(ROOT, "RUNS/20270209-R06-FICTIONAL/MANIFEST.json", data)
    ready = ready_document(manifest, manifest_ref=ref, ready_at=NOW - timedelta(minutes=10))
    return canonical(ready | ready_changes), data


def test_only_a_limited_day_has_a_private_file_and_an_absent_lane() -> None:
    absent = {"status": "ABSENT", "receipt": None}
    _, _, manifest = _files()
    manifest["lanes"]["MEETINGS"] = absent
    admitted = admit(*_again(manifest), day=DAY, root=ROOT, now=NOW)
    assert admitted.lanes["MEETINGS"] == "ABSENT"
    assert admitted.qualification is not None
    manifest["qualification"] = None
    with pytest.raises(DailyBriefHold, match="qualification"):
        admit(*_again(manifest), day=DAY, root=ROOT, now=NOW)
    _, _, whole = _files(limitations=())
    assert admit(*_again(whole), day=DAY, root=ROOT, now=NOW).qualification is None
    whole["lanes"]["MEETINGS"] = absent
    with pytest.raises(DailyBriefHold, match="limitation_not_said"):
        admit(*_again(whole), day=DAY, root=ROOT, now=NOW)


def test_a_whole_day_is_admitted_and_a_late_one_says_so() -> None:
    ready, manifest, _ = _files()
    admitted = admit(ready, manifest, day=DAY, root=ROOT, now=NOW)
    assert admitted.report.version_id == "grver_Fictional01" and not admitted.late
    late_at = day_times(DAY).publish_by + timedelta(seconds=1)
    ready, manifest, _ = _files(ready_at=late_at)
    assert admit(ready, manifest, day=DAY, root=ROOT, now=late_at).late


def _change(path: str, value: Any) -> Any:  # noqa: ANN401
    def change(manifest: dict[str, Any]) -> None:
        *parents, last = path.split(".")
        at: Any = manifest
        for name in parents:
            at = at[name]
        if value is None:
            del at[last]
        else:
            at[last] = value

    return change


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        ("lanes.MEETINGS", None, "research_lanes"),
        ("lanes.MEETINGS.status", "RUNNING", "research_not_finished"),
        ("lanes.EXTRA", {"status": "COMPLETE"}, "research_lanes"),
        ("lanes.MEETINGS.receipt.path", "DAYS/2027-02-08/x.json", "research_lanes"),
        ("synthesis.receipt", None, "synthesis"),
        ("coverage.placed", 4, "coverage"),
        ("coverage.placed", 0, "coverage"),
        ("correspondence", {"status": "QUALIFIED", "limitation": None}, "correspondence"),
        ("correspondence.status", "MISSING", "correspondence"),
        ("limitations", [], "limitation_not_said"),
        ("qualification", None, "manifest_fields"),
        ("qualification.path", "DAYS/2027-02-08/x.json", "qualification"),
        ("lanes.MEETINGS", {"status": "ABSENT", "receipt": {}}, "research_lanes"),
        ("qa.status", "FAIL", "qa"),
        ("composer", "another/1", "another_renderer"),
        ("preflight.profile", "another/1", "another_renderer"),
        ("preflight.pages", 0, "preflight"),
        ("report.version_id", "latest", "report_reference"),
        ("report.report_id", "mtg_Fictional01", "report_reference"),
        ("report.body_sha256", "short", "report_reference"),
        ("action_register.content_sha256", "short", "register_reference"),
        ("cutoff_at", "2027-02-09T07:46:00+00:00", "cutoff_time"),
        ("schema", "tbr-daily-manifest/0.9", "manifest_fields"),
        ("run_id", "x", "run_id"),
        ("email", "someone", "manifest_fields"),
    ],
)
def test_a_day_that_is_not_whole_is_held(path: str, value: Any, code: str) -> None:  # noqa: ANN401
    _, _, manifest = _files()
    _change(path, value)(manifest)
    ready, data = _again(manifest)
    with pytest.raises(DailyBriefHold) as held:
        admit(ready, data, day=DAY, root=ROOT, now=NOW)
    assert held.value.code == code


def test_a_ready_of_another_kind_day_or_moment_is_held() -> None:
    _, _, manifest = _files()
    old = {"schema_version": "1.4", "delivery_contract_revision": "R05", "status": "READY"}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"delivery_contract_revision": "R05"}, "another_delivery_contract"),
        ({"schema_version": "1.4"}, "another_delivery_contract"),
        ({"operating_date": "2027-02-08"}, "another_day"),
        ({"timezone": "UTC"}, "another_day"),
        ({"status": "PROVISIONAL"}, "not_ready"),
        ({"status": "READY"}, "limitations"),
        ({"html": {}}, "ready_fields"),
        ({"ready_at": "2027-02-09T07:45:00+00:00"}, "ready_time"),
        ({"ready_at": "2027-02-09T10:30:01+00:00"}, "ready_time"),
        ({"ready_at": "2027-02-09T09:00:00"}, "ready_time"),
        ({"ready_at": (NOW + timedelta(seconds=1)).isoformat()}, "ready_time"),
        ({"run_id": "20270209-R06-ANOTHER"}, "ready_and_manifest_differ"),
    ]
    for changes, code in cases:
        ready, data = _again(manifest, **changes)
        with pytest.raises(DailyBriefHold) as held:
            admit(ready, data, day=DAY, root=ROOT, now=NOW)
        assert held.value.code == code, changes
    for raw in (json.dumps(old).encode(), b"[]", b"{", b'{"a":1,"a":2}'):
        with pytest.raises(DailyBriefHold):
            admit(raw, b"", day=DAY, root=ROOT, now=NOW)
    ready, data = _again(manifest)
    with pytest.raises(DailyBriefHold, match="manifest_mismatch"):
        admit(ready, data + b" ", day=DAY, root=ROOT, now=NOW)


# --- the producer's kit --------------------------------------------------------------------


def _say(text: str) -> Callable[[dict[str, Any]], None]:
    def change(projection: dict[str, Any]) -> None:
        projection["sections"][-1]["blocks"].append({"type": "text", "text": text})

    return change


def _measure_said(value: str) -> Callable[[dict[str, Any]], None]:
    def change(projection: dict[str, Any]) -> None:
        for section in projection["sections"]:
            for block in section["blocks"]:
                if "pulse:TBRG.labor_hours" in block.get("placements", ()):
                    row = block["placements"].index("pulse:TBRG.labor_hours")
                    block["rows"][row][1] = value

    return change


def _quiet(projection: dict[str, Any]) -> None:
    """The first page and the coverage page forget what is missing."""
    for section in projection["sections"]:
        for block in section["blocks"]:
            if "Documents gave no result" in block.get("text", ""):
                block["text"] = "All six lanes were read."


NOT_CHECKED = "The calendar was not checked: meetings are as entered in My PA."


def _silent(projection: dict[str, Any]) -> None:
    """The coverage page forgets what nobody looked at."""
    for section in projection["sections"]:
        for block in section["blocks"]:
            if block.get("text") == NOT_CHECKED:
                block["text"] = "The calendar was read."


@pytest.mark.parametrize(
    ("limited", "begun"), [(False, ""), (True, ""), (False, "early"), (True, "late")]
)
def test_the_kit_alone_makes_the_one_notebook_of_the_day(
    tmp_path: Path, limited: bool, begun: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "build_daily_brief_kit.py"
    spec = importlib.util.spec_from_file_location("kit", script)
    assert spec is not None and spec.loader is not None
    kit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kit)
    fonts = notebook_fonts().regular.parent
    one = kit.build(tmp_path / "a.zip", fonts=fonts, revision="r")
    assert one == kit.build(tmp_path / "b.zip", fonts=fonts, revision="r")
    with zipfile.ZipFile(io.BytesIO((tmp_path / "a.zip").read_bytes())) as archive:
        names = archive.namelist()
        archive.extractall(tmp_path / "kit")
    assert not [n for n in names if "rmapi" in n or "settings" in n or "persistence" in n]
    out = tmp_path / "out"
    out.mkdir()
    tool = str(tmp_path / "kit" / "daily_brief_producer.py")

    def run(*arguments: str) -> tuple[int, dict[str, Any]]:
        # `-I`, away from the checkout: only the kit's own modules can be imported.
        command = [sys.executable, "-I", tool, *arguments, "--out", str(out)]
        done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
        assert not done.stderr, done.stderr
        return done.returncode, json.loads(done.stdout)

    # The two controlling documents are private: the fictional day has stand-ins for them.
    module = tmp_path / "kit" / "my_pa" / "domain" / "reports" / "daily_qualification.py"
    source = module.read_text()
    for real, stand_in in ((OVERLAY_SHA256, OVERLAY), (AMENDMENT_SHA256, AMENDMENT)):
        source = source.replace(real, hashlib.sha256(stand_in).hexdigest())
    module.write_text(source)
    # The synthesis's own gap comes after what the decision says.
    gaps = ("Two attachments were not opened.",) if limited else ()
    day, found = DAY.isoformat(), full_day(gaps=gaps)
    began: list[str] = []
    cutoff = None
    if begun:
        # My PA started the day itself: when all was in, or at 4:00 without its mail.
        late = begun == "late"
        cutoff = datetime(2027, 2, 9, 9 if late else 8, 0 if late else 12, tzinfo=UTC)
        said_late = ("E-mail: late.",) if late else ()
        start = Start(DAY, cutoff, not late, said_late, notes=(NOT_CHECKED,))
        (tmp_path / "START.json").write_bytes(canonical(start_document(start, [])))
        began = ["--start", "START.json"]
        # It came after 2:45 and before this day's own cutoff: it is used today.
        found["proposals"][0]["evidence"][0]["available_at"] = "2027-02-09T07:50:00Z"
    began_at = cutoff or day_times(DAY).cutoff
    now = began_at + timedelta(minutes=80)
    whole = notebook_day(found, limited=limited, cutoff=began_at.isoformat())
    # One that the synthesis left out itself: counted at the end, and no gap.
    aside = {"id": "HB-ASIDE", "title": "An old note", "use": "exclude", "reason": "Old."}
    whole.items.append(whole.items[0] | aside)
    case, files = whole.build()
    (tmp_path / "case.json").write_text(json.dumps(case))
    (tmp_path / "files").mkdir()
    for name, data in files.held.items():
        (tmp_path / "files" / name).write_bytes(data)
    judged = ["--case", "case.json", "--files", "files", *began]
    code, said = run("qualify", day, *judged)
    assert (code, said["refused"]) == (0, [])
    decision = json.loads((out / "DECISION.json").read_bytes())
    limits = decision["limitations"]
    assert (len(limits), (out / RECORD_NAME).exists()) == (
        (1 + (begun == "late"), True) if limited else (0, False)
    )
    assert (limits[:1] == ["E-mail: late."]) == (begun == "late")

    # The day's plan: the synthesis's findings on yesterday's register.
    (tmp_path / "found.json").write_text(json.dumps(found))
    (tmp_path / "register.json").write_bytes(canonical(whole.register()))
    asked = ["plan", day, "--accountability", "found.json", "--register", "register.json", *judged]
    today = sum(tier <= 1 for tier, _ in EXPECTED.values())
    code, said = run(*asked)
    assert (code, said) == (0, {"obligations": len(EXPECTED), "today": today, "notes": 0})
    raw = (out / "PROJECTION.json").read_bytes()
    register_bytes = (out / "REGISTER.json").read_bytes()
    planned = json.loads(raw)
    here = next_day(
        DAY,
        found,
        prior=whole.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=limits,
        cutoff=cutoff,
        absent=["DOCUMENTS"] if limited else [],
        set_aside=1,
        unchecked=(NOT_CHECKED,) if begun else (),
    )
    # Said at the end, no gap of the day: a confirmed one stays without limitations.
    assert raw.count(NOT_CHECKED.encode()) == bool(begun)
    assert b"The synthesis itself left out 1 finding" in raw
    assert raw == canonical(here[1].projection)
    assert len(json.loads((out / "PLAN.json").read_bytes())["numbers"]) == len(EXPECTED)
    first = planned["sections"][0]["blocks"][0]["text"]
    assert first == (
        f"Not complete: {' '.join(limits)} Two attachments were not opened."
        if limited
        else "Checked: all six research lanes, complete."
    )
    (tmp_path / "bad.json").write_text("{}")
    assert run(*asked, "--feedback", "bad.json") == (1, {"refused": "feedback_unreadable"})
    assert run(*asked, "--feedback", "none.json") == (1, {"refused": "file_or_folder"})
    # Nothing is written over, and a step that stops leaves none of its files.
    assert run(*asked) == (1, {"refused": "output_exists"})
    (out / "DECISION.json").unlink()
    assert run("qualify", day, *judged)[0] == (1 if limited else 0)
    assert (out / "DECISION.json").exists() is not limited
    # The register and the actions are those of the decision.
    (tmp_path / "other.json").write_text(json.dumps(whole.register()))
    other = ["other.json" if name == "register.json" else name for name in asked]
    assert run(*other) == (1, {"refused": "another_earlier_register"})

    # What the decision left out, a value it does not give and a page without its limits.
    for change, refused in (
        (_say("The crane base drawing is void"), "left_out_item_shown:HB-GONE"),
        (_say("Nothing owed."), "all_clear"),
        (_measure_said("77"), "measure_not_shown:TBRG.labor_hours"),
        (_quiet, "limitation_not_said"),
        (_silent, "start_note_not_said"),
    ):
        always = refused == "measure_not_shown:TBRG.labor_hours"
        if not (begun if change is _silent else limited or always):
            continue
        wrong = json.loads(raw)
        change(wrong)
        (tmp_path / "wrong.json").write_bytes(canonical(wrong))
        # Words put in after `plan` are refused as such; the page's own check stands behind it.
        planned_ = ["--plan", "out/PLAN.json"]
        code, said = run("body", day, "--projection", "wrong.json", *planned_, *judged)
        assert (code, said) == (1, {"refused": "another_projection"})
        plan_ = json.loads((out / "PLAN.json").read_bytes())
        plan_["projection_sha256"] = hashlib.sha256(canonical(wrong)).hexdigest()
        (tmp_path / "plan.json").write_text(json.dumps(plan_))
        planned_ = ["--plan", "plan.json"]
        code, said = run("body", day, "--projection", "wrong.json", *planned_, *judged)
        assert (code, said) == (1, {"refused": refused})

    # Emails in other words: all named at once, marked in the body, and the files are written.
    other_words = json.loads(raw)
    mails = [f"Email from Lee, 02/{n:02}/27" for n in range(1, 11)]
    other_words["sections"][-1]["blocks"] += [{"type": "source", "text": one} for one in mails]
    (tmp_path / "wrong.json").write_bytes(canonical(other_words))
    plan_ = json.loads((out / "PLAN.json").read_bytes())
    plan_["projection_sha256"] = hashlib.sha256(canonical(other_words)).hexdigest()
    (tmp_path / "plan.json").write_text(json.dumps(plan_))
    code, said = run("body", day, "--projection", "wrong.json", "--plan", "plan.json", *judged)
    assert code == 3
    told = said["emails_not_as_cited"]
    assert ([one["text"] for one in told["lines"]], told["count"]) == (mails, 10)
    assert all(one["where"] for one in told["lines"]) and "records.cite" in told["wanted"]
    assert json.loads((out / "PREFLIGHT.json").read_bytes())["emails_not_as_cited"] == told
    written = (out / "BODY.md").read_text()
    assert written == compose(other_words, day=DAY).body
    assert all(f"Source: {one} {OWN_WORDING}" in written for one in mails)
    for name in ("BODY.md", "DATA.json", "NOTEBOOK.pdf", "PREFLIGHT.json"):
        (out / name).unlink()

    asked = ["body", day, "--projection", "out/PROJECTION.json", "--plan", "out/PLAN.json"]
    code, said = run(*asked, *judged)
    drawn = notebook_of(
        DAY,
        compose(planned, day=DAY).body,
        notebook_pdf().measure,
        limited=limited,
        cutoff=cutoff,
    ).layout
    texts = " ".join(op.text for op in drawn.pages[0].operations if hasattr(op, "text"))
    until = {"early": "3:12", "late": "4:00"}.get(begun, "2:45")
    assert f"Information before {until} a.m. ET" in texts
    assert (code, said["pages"]) == (0, len(drawn.pages))
    assert (out / "BODY.md").read_text() == compose(planned, day=DAY).body
    preflight = json.loads((out / "PREFLIGHT.json").read_bytes())
    assert preflight["preflight"]["layout_sha256"] == layout_sha256(drawn)
    assert len(preflight["source_to_page"]) == preflight["placed"]
    body = {name: preflight[name] for name in ("body_sha256", "body_bytes")}
    _, _, manifest = _files(
        preflight=Preflight(**preflight["preflight"]),
        projection_bytes=raw,
        placed=preflight["placed"],
        report=ReportRef("grpt_Fictional01", "grver_Fictional01", 1, "a" * 64, **body),
        limitations=tuple(limits),
    )
    shared = "lanes correspondence report action_register pulse_register preflight"
    facts = {name: manifest[name] for name in f"{shared} limitations times".split()} | {
        "run_id": case["run_id"],
        "synthesis": {
            name: case["synthesis"]["receipt"][name] for name in ("path", "bytes", "sha256")
        },
        "projection": manifest["synthesis"]["projection"],
        "qa": manifest["qa"]["receipt"],
        "placed": manifest["coverage"]["placed"],
        "expected": manifest["coverage"]["expected"],
        "qualification": None,
    }
    notebook = (out / "NOTEBOOK.pdf").read_bytes()
    assert preflight["notebook"] == {
        "bytes": len(notebook),
        "sha256": hashlib.sha256(notebook).hexdigest(),
    }
    look = {
        "status": "PASS",
        "operating_date": day,
        "run_id": case["run_id"],
        "notebook_sha256": preflight["notebook"]["sha256"],
        "pages_looked_at": list(range(1, preflight["preflight"]["pages"] + 1)),
    }
    # What My PA answers for exactly the planned register, saved as JSON.
    saved = content_of(ContentFormat.JSON, body=None, data=json.loads(register_bytes))
    kept = facts["action_register"]["content_sha256"]
    facts["action_register"] = facts["action_register"] | {"content_sha256": saved.decoded_sha256}
    looked = canonical(look)
    (tmp_path / "qa.json").write_bytes(looked)
    facts["qa"] = asdict(file_ref(ROOT, "QA.json", looked))
    heads = preflight["heads"]
    registers = ("action_register", "pulse_register")
    facts["commits"] = {
        name: {
            "before": {
                "version_id": heads[name],
                "version_number": facts[name]["version_number"] - 1,
            },
            "answer": {k: v for k, v in facts[name].items() if k != "content_sha256"}
            | {
                "outcome": "applied",
                "receipt": {"expected_version": facts[name]["version_number"] - 1},
            },
        }
        for name in registers
    }
    asked = ["ready", day, "--facts", "facts.json", "--preflight", "out/PREFLIGHT.json"]
    asked += ["--qa", "qa.json"]
    asked += ["--root", ROOT, "--now", now.isoformat(), *began]

    def made_ready(**changes: Any) -> tuple[int, dict[str, Any]]:  # noqa: ANN401
        (tmp_path / "facts.json").write_text(json.dumps(facts | changes))
        return run(*asked)

    if limited:
        # A lane that gave nothing is not called complete, and the private file is named.
        assert made_ready() == (1, {"refused": "another_lanes"})
        facts["lanes"]["DOCUMENTS"] = {"status": "ABSENT", "receipt": None}
        assert made_ready() == (1, {"refused": "another_qualification"})
        record = (out / RECORD_NAME).read_bytes()
        facts["qualification"] = asdict(file_ref(ROOT, RECORD_NAME, record))
    status = "READY_WITH_LIMITATIONS" if limited else "READY"
    path = f"{ROOT}/RUNS/{case['run_id']}/MANIFEST.json"
    assert made_ready(run_id="ANOTHER-2027-02-09") == (1, {"refused": "another_run_id"})
    assert made_ready(placed=1) == (1, {"refused": "another_placed"})
    other = manifest["synthesis"]["receipt"]
    assert made_ready(synthesis=other) == (1, {"refused": "another_synthesis"})
    # A register somebody else changed since, and a look that did not pass, are no notebook.
    moved = facts["commits"] | {"pulse_register": facts["commits"]["action_register"]}
    assert made_ready(commits=moved) == (1, {"refused": "register_moved:pulse_register"})
    assert made_ready(commits=None) == (1, {"refused": "facts_fields"})
    other_ = facts["action_register"] | {"content_sha256": kept}
    assert made_ready(action_register=other_) == (1, {"refused": "register_not_saved"})
    (tmp_path / "qa.json").write_bytes(b'{"status": "FAIL"}')
    assert made_ready() == (1, {"refused": "another_qa"})
    failed = asdict(file_ref(ROOT, "QA.json", b'{"status": "FAIL"}'))
    assert made_ready(qa=failed) == (1, {"refused": "qa_not_passed"})
    short = canonical(look | {"pages_looked_at": [1]})
    (tmp_path / "qa.json").write_bytes(short)
    part = asdict(file_ref(ROOT, "QA.json", short))
    assert made_ready(qa=part) == (1, {"refused": "qa_of_another_notebook"})
    (tmp_path / "qa.json").write_bytes(looked)
    if begun:
        # The day's own file asks for its own words.
        other_start = Start(DAY, datetime(2027, 2, 9, 9, tzinfo=UTC), False, ("The calendar: x.",))
        if begun == "late":
            (tmp_path / "OTHER.json").write_bytes(canonical(start_document(other_start, [])))
            real, asked[-1] = asked[-1], "OTHER.json"
            assert made_ready() == (1, {"refused": "start_not_said"})
            asked[-1] = real
    assert made_ready() == (0, {"status": status, "late": False, "manifest_path": path})
    ready, data = (out / "READY.json").read_bytes(), (out / "MANIFEST.json").read_bytes()
    began_ = read_start((tmp_path / "START.json").read_bytes(), DAY) if begun else None
    times = began_ and began_.times
    admitted = admit(ready, data, day=DAY, root=ROOT, now=now, times=times)
    if begun:
        with pytest.raises(DailyBriefHold, match="cutoff_time"):
            admit(ready, data, day=DAY, root=ROOT, now=now)
    assert admitted.status == status
    if limited:
        for name, stand_in in (("OVERLAY_SHA256", OVERLAY), ("AMENDMENT_SHA256", AMENDMENT)):
            digest = hashlib.sha256(stand_in).hexdigest()
            monkeypatch.setattr(f"my_pa.domain.reports.daily_qualification.{name}", digest)
        check_record(
            record,
            day=DAY,
            run_id=admitted.run_id,
            limitations=admitted.limitations,
            lanes=admitted.lanes,
            synthesis_sha256=admitted.synthesis.sha256,
            cutoff=admitted.cutoff,
        )

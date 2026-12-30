"""MPI-DDEP NCS: a brief with layout codes on the way to an immutable notebook.

NCS-01 to NCS-09 of the integration directive. The refusals of the published R01A candidate
are repeated here one by one, over the parser that is installed. Fictional content only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace

import pypdfium2 as pdfium
import pytest

from my_pa.application.meeting_notebook_editions import MeetingNotebookEditions
from my_pa.application.notebook_preflight import check_layout
from my_pa.domain.meeting.held_refresh import ComparisonRuling
from my_pa.domain.meeting.notebook import PAGE_HEIGHT, PAGE_WIDTH, Text
from my_pa.domain.meeting.notebook_binding import (
    LayoutIdentity,
    PrepBinding,
    admitted_brief,
)
from my_pa.domain.meeting.notebook_edition import (
    EditionPhase,
    EditionState,
    Occurrence,
    build_edition,
    compare_preps,
)
from my_pa.domain.meeting.notebook_enriched import (
    ContentHoldError,
    _axis,
    _Chart,
    _said_number,
    check_brief,
)
from my_pa.domain.meeting.refresh_result import Delta, DeltaItem, DeltaKind, RefreshKind
from my_pa.infrastructure.meeting_notebooks.render import layout_identity
from tests.ddep_integration.enriched import BRIEFS, items_of, sections_of
from tests.ddep_integration.envelopes import sha
from tests.meeting_notebook_fixtures import notebook_pdf, required_notebook_fonts
from tests.unit.test_meeting_notebook_editions import MINUTE, NEWER, PREP, World, occurrence

TITLE = "Fictional OAC"
OAC = BRIEFS[TITLE]
FOOTERS = (
    "\n\n_Prep run: 5 items, 5 expected to be discussed (prep_render_v3)._",
    "\n\n_Prep run: 5 items, number expected to be discussed not known (prep_render_v3)._",
    "\n\n_Prep run: items not counted (prep_render_v3)._",
)
PIN = LayoutIdentity("a" * 64, "b" * 64)
ID = "mprep_" + "1" * 32
RUN = "prun_" + "2" * 32


def chart(kind: str, table: str, **more: object) -> str:
    props = {
        "type": kind,
        "title": "T",
        "unit": "items",
        "data": "next-table",
        "category": "Category",
        **more,
    }
    return f"\n<!-- notebook:chart {json.dumps(props, separators=(',', ':'))} -->\n{table}\n"


def rows(*lines: str) -> str:
    wide = lines[0].count("|") - 1
    return "\n".join([lines[0], "|" + " --- |" * wide, *lines[1:]])


SUMMARY = "Confirm the outstanding decision and owner."
MARK = '"1.0"'
CHANGES: dict[str, tuple[Callable[[str], str], str]] = {
    "version": (lambda x: x.replace(MARK, '"2.0"', 1), "unknown_version"),
    "key_twice": (lambda x: x.replace(MARK, '"1.0","version":"1.0"', 1), "bad_code"),
    "nan": (lambda x: x.replace(MARK, "NaN", 1), "bad_code"),
    "no_topics": (lambda x: x.replace("## Key topics", "## Wrong", 1), "no_key_topics"),
    "target": (
        lambda x: x.replace("Detail: Workstream 1", "Detail: X"),
        "topic_without_its_section",
    ),
    "topic_twice": (lambda x: x.replace("### Topic 2", "### Topic 1"), "topic_named_twice"),
    "section_twice": (
        lambda x: x.replace("\n## Workstream 2", "\n## Workstream 1"),
        "section_named_twice",
    ),
    "page": (
        lambda x: x.replace(SUMMARY, "Confirm on page 7.", 1),
        "source_date_or_page_on_page_one",
    ),
    "source": (
        lambda x: x.replace(SUMMARY, "Source: made up", 1),
        "source_date_or_page_on_page_one",
    ),
    "date": (
        lambda x: x.replace(SUMMARY, "Decide by 01/15/27.", 1),
        "source_date_or_page_on_page_one",
    ),
    "html": (lambda x: x + "\n<script>unsafe</script>\n", "html"),
    "unknown": (lambda x: x + "\n<!-- notebook:unknown {} -->\n", "unknown_code"),
    "break_at_end": (lambda x: x + "\n<!-- notebook:page-break -->\n", "misplaced_code"),
    "open_callout": (
        lambda x: x + '\n<!-- notebook:callout {"type":"risk","title":"R"} -->\nx\n',
        "open_callout",
    ),
    "negative_stack": (
        lambda x: x + chart("stacked-bar", rows("| Category | A |", "| X | -1 |"), series=["A"]),
        "chart_data",
    ),
    "range_reversed": (
        lambda x: (
            x + chart("range-bar", rows("| Category | L | H |", "| X | 5 | 1 |"), low="L", high="H")
        ),
        "chart_data",
    ),
    "missing_value": (
        lambda x: x + chart("line", rows("| Category | A |", "| X | none |"), series=["A"]),
        "chart_data",
    ),
    "comma": (
        lambda x: x + chart("horizontal-bar", rows("| Category | A |", "| X | 1,000 |"), value="A"),
        "chart_data",
    ),
    "category_twice": (
        lambda x: (
            x
            + chart("horizontal-bar", rows("| Category | A |", "| X | 1 |", "| X | 2 |"), value="A")
        ),
        "chart_data",
    ),
    "header_not_repeated": (
        lambda x: (
            x + '\n<!-- notebook:table {"repeat_header":false} -->\n' + rows("| A |", "| X |")
        ),
        "bad_code",
    ),
    "late_start": (lambda x: "\n" + x, "bad_code"),
    "html_block": (
        lambda x: x.replace("## Workstream 1\n", "## Workstream 1\n\n<div>x</div>\n"),
        "html",
    ),
    "metrics_field": (
        lambda x: (
            x + '\n<!-- notebook:metrics {"title":"M","data":"next-table","label":"A",'
            '"value":"B","unit":"C","extra":true} -->\n' + rows("| A | B | C |", "| X | 1 | i |")
        ),
        "bad_code",
    ),
    "metrics_columns": (
        lambda x: (
            x + '\n<!-- notebook:metrics {"title":"M","data":"next-table","label":"A",'
            '"value":"B","unit":"Z"} -->\n' + rows("| A | B | C |", "| X | 1 | i |")
        ),
        "metrics_data",
    ),
    "other_meeting": (
        lambda x: x.replace("# Fictional OAC", "# Another"),
        "title_of_another_meeting",
    ),
    "uneven_table": (
        lambda x: x + "\n" + rows("| A | B |", "| 1 | 2 | 3 |"),
        "table_row_of_another_width",
    ),
    "header_twice": (lambda x: x + "\n" + rows("| A | A |", "| 1 | 2 |"), "table_headers"),
    "alignment": (
        lambda x: (
            x
            + '\n<!-- notebook:table {"repeat_header":true,"align":{"Z":"left"}} -->\n'
            + rows("| A |", "| X |")
        ),
        "table_headers",
    ),
    "empty_section": (lambda x: x + "\n## Nothing here\n", "section_without_content"),
    "deep": (lambda x: x + "\n##### Deep\n\nText.\n", "heading_too_deep"),
}


@pytest.mark.parametrize("name", CHANGES)
def test_ncs01_every_rule_of_the_contract_counts(name: str) -> None:
    change, code = CHANGES[name]
    with pytest.raises(ContentHoldError) as held:
        check_brief(change(OAC), TITLE)
    assert held.value.code == code


def topics(count: int) -> str:
    first, rest = OAC.split("### Topic 1", 1)
    rail = "".join(
        f"### Topic {n}\n\n{SUMMARY}\n\nDetail: Part {n}\n\n" for n in range(1, count + 1)
    )
    assert rest
    return first + rail + "".join(f"## Part {n}\n\nText {n}.\n\n" for n in range(1, count + 1))


def test_ncs02_five_nine_and_fewer_topics_are_shown_whole_and_ten_are_not() -> None:
    pdf, seen = notebook_pdf(), occurrence(title=TITLE)
    for count in (1, 2, 5, 9):
        brief = topics(count)
        assert len(check_brief(brief, TITLE).topics) == count
        layout = build_edition(
            replace(seen, prep_markdown=brief), EditionPhase.PRIMARY, "n", pdf.measure, brief=brief
        )
        with pdfium.PdfDocument(pdf.render(layout)) as document:
            page = " ".join(document[0].get_textpage().get_text_range().split())
        assert all(f"Topic {n} " in page for n in range(1, count + 1))
        assert "…" not in page and page.count("See") == count
    with pytest.raises(ContentHoldError, match="number_of_topics"):
        check_brief(topics(10), TITLE)
    long = topics(9).replace(SUMMARY, "One long summary of open obligations. " * 35)
    with pytest.raises(ContentHoldError, match="topics_do_not_fit"):
        build_edition(
            replace(seen, prep_markdown=long), EditionPhase.PRIMARY, "n", pdf.measure, brief=long
        )


@pytest.mark.parametrize("title", BRIEFS)
def test_ncs03_to_06_the_four_published_briefs_on_real_pages(title: str) -> None:
    brief, pdf = BRIEFS[title], notebook_pdf()
    seen = occurrence(title=title, prep=brief)
    layout = build_edition(seen, EditionPhase.PRIMARY, "n", pdf.measure, brief=brief)
    data = pdf.render(layout)
    assert data == pdf.render(layout) and layout.warnings == ()
    assert (
        pdf.check(
            layout, data, data, expected_pages=4 + layout.detail_pages,
            page_size=(PAGE_WIDTH, PAGE_HEIGHT), regular=True,
        ) == ()
    )  # fmt: skip
    with pdfium.PdfDocument(data) as document:
        texts = [page.get_textpage().get_text_range() for page in document]
    pages = dict(layout.section_pages)
    rail = " ".join(texts[0].split())
    for topic in check_brief(brief, title).topics:
        assert topic.target in texts[pages[topic.target] - 1]
        assert not any(topic.target in text for text in texts[: pages[topic.target] - 1])
        assert f"See Page {pages[topic.target]}" in rail.replace("\u00a0", " ")
    whole = "\n".join(texts)
    assert "notebook:" not in whole
    if title == "Fictional Standup":
        table = "\n".join(texts[pages["Complete open items"] - 1 :])
        assert all(table.count(f"FICT-{n:03d}") == 1 for n in range(1, 61))
        held = [text for text in texts[pages["Complete open items"] - 1 :] if "FICT-" in text]
        assert len(held) > 1 and all("Owner" in text and "Due" in text for text in held)


# ------------------------------------------------------------------ the exact version


def binding(brief: str = OAC, footer: str = FOOTERS[0], **changes: object) -> PrepBinding:
    whole = PrepBinding(
        meeting_id="mtg_1", version_number=1, prep_version_id=ID, prep_run_id=RUN,
        brief_sha256=sha(brief), stored_body_sha256=sha(brief + footer),
        template_sha256=PIN.template_sha256, renderer_sha256=PIN.renderer_sha256,
    )  # fmt: skip
    return replace(whole, **changes)  # type: ignore[arg-type]


@pytest.mark.parametrize("footer", [*FOOTERS, ""])
def test_ncs07_only_the_servers_own_last_line_is_taken_off(footer: str) -> None:
    same = binding(footer=footer)
    assert admitted_brief(same, same, OAC + footer) == OAC


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("meeting_id", "mtg_2"), ("version_number", 2), ("prep_version_id", "mprep_other"),
        ("prep_run_id", "prun_other"), ("prep_run_id", None), ("brief_sha256", "0" * 64),
        ("brief_sha256", None), ("stored_body_sha256", "0" * 64), ("template_sha256", "c" * 64),
        ("renderer_sha256", "c" * 64),
    ],
)  # fmt: skip
def test_ncs07_any_other_identity_is_held(field: str, other: object) -> None:
    good, body = binding(), OAC + FOOTERS[0]
    for expected, observed in (
        (good, binding(**{field: other})),
        (binding(**{field: other}), good),
    ):
        with pytest.raises(ContentHoldError, match=f"another_{field}"):
            admitted_brief(expected, observed, body)


def test_ncs07_what_both_sides_do_not_know_proves_nothing() -> None:
    neither = binding(prep_run_id=None)
    with pytest.raises(ContentHoldError, match="another_prep_run_id"):
        admitted_brief(neither, neither, OAC + FOOTERS[0])


@pytest.mark.parametrize(
    "footer", [FOOTERS[0] + "x", FOOTERS[0] * 2, "\n\n_Prep run: many items._", "\n"]
)
def test_ncs07_a_wrong_or_second_last_line_is_another_brief(footer: str) -> None:
    same = binding(footer=footer)
    with pytest.raises(ContentHoldError, match="brief_is_not_the_one_sent"):
        admitted_brief(same, same, OAC + footer)


# ----------------------------------------------------------------------- the service


class Coded(World):
    """The edition service with a job that knows what it wrote, and pinned pages."""

    def __init__(self, brief: str = OAC, title: str = TITLE) -> None:
        self.installed: LayoutIdentity | None = PIN
        self.job: dict[str, object] = {}
        self.delta: Delta | None = None
        self.ruling: ComparisonRuling | None = None
        self.brief, self.title = brief, title
        super().__init__(layout=PIN)
        self.pdf = notebook_pdf()  # type: ignore[assignment]
        self.restart()

    def restart(self) -> None:
        self.service = MeetingNotebookEditions(
            store=self.store, nas=self.nas, pdf=self.pdf, provider=self.provider,
            settings=self.settings, clock=self.clock, monotonic=self.clock.monotonic,
            log=lambda fields: self.logged.append(dict(fields)),
            expect=lambda seen, pin: self.expected(seen), installed=lambda: self.installed,
            delta=lambda seen, parent: self.delta, ruling=lambda held: self.ruling,
        )  # fmt: skip

    def expected(self, seen: Occurrence) -> PrepBinding | None:
        if self.job.get("nobody"):
            return None
        return binding(self.brief, meeting_id=seen.meeting_id, **self.job)

    def seen(self, **changes: object) -> Occurrence:
        first = occurrence(title=self.title, prep=self.brief + FOOTERS[0])
        whole = replace(
            first, prep_version_id=ID, prep_run_id=RUN, prep_brief_sha256=sha(self.brief)
        )
        return replace(whole, **changes)  # type: ignore[arg-type]


def test_ncs08_the_exact_brief_goes_out_once_with_its_receipt() -> None:
    world = Coded()
    world.store.put(world.seen())
    assert (world.tick(), world.tick(MINUTE)) == ({"confirmed": 1}, {})
    edition = world.edition()
    receipt = edition.layout
    assert receipt is not None and len(world.cloud.calls) == 1
    assert receipt["status"] == "isolated_render_only" and receipt["warnings"] == []
    assert receipt["brief_sha256"] == sha(OAC) != receipt["stored_body_sha256"]
    assert receipt["stored_body_sha256"] == edition.prep_sha256
    assert (receipt["pdf_sha256"], receipt["page_count"]) == (edition.pdf_sha256, 5)
    assert receipt["sections"][0] == [sha("Workstream 1"), 3]  # type: ignore[index]
    assert receipt["topic_pages"] == [3] * 5 and "Workstream" not in json.dumps(receipt)
    (stages,) = world.status()["editions"]  # type: ignore[misc]
    assert stages["layout"] == dict(receipt)


HELD: dict[str, tuple[Callable[[Coded], object], str]] = {
    "nothing_pinned": (
        lambda w: setattr(w, "settings", replace(w.settings, layout=None)),
        "no_layout_identity",
    ),
    "nothing_installed": (lambda w: setattr(w, "installed", None), "no_layout_identity"),
    "other_renderer": (
        lambda w: setattr(w, "installed", replace(PIN, renderer_sha256="c" * 64)),
        "another_renderer_sha256",
    ),
    "other_template": (
        lambda w: setattr(w, "installed", replace(PIN, template_sha256="c" * 64)),
        "another_template_sha256",
    ),
    "no_job": (lambda w: w.job.update(nobody=True), "no_job_wrote_it"),
    "other_version": (lambda w: w.job.update(prep_version_id="mprep_x"), "another_prep_version_id"),
    "other_run": (lambda w: w.job.update(prep_run_id="prun_x"), "another_prep_run_id"),
    "other_brief": (lambda w: w.job.update(brief_sha256="0" * 64), "another_brief_sha256"),
    "other_text": (
        lambda w: w.store.put(w.seen(prep_markdown=OAC + "\nmore" + FOOTERS[0])),
        "another_stored_body_sha256",
    ),
    "no_run": (
        lambda w: w.store.put(w.seen(prep_run_id=None, prep_brief_sha256=None)),
        "another_prep_run_id",
    ),
    "other_title": (
        lambda w: w.store.put(w.seen(meeting=replace(w.seen().meeting, title="Renamed"))),
        "title_of_another_meeting",
    ),
}


@pytest.mark.parametrize("name", HELD)
def test_ncs08_a_mismatch_is_held_with_its_reason_and_no_effect(name: str) -> None:
    world = Coded()
    world.store.put(world.seen())
    change, code = HELD[name]
    change(world)
    world.restart()
    assert (world.tick(), world.tick(MINUTE), world.tick(MINUTE)) == ({"held": 1}, {}, {})
    edition = world.edition()
    assert (edition.state, edition.reason) == (EditionState.HELD, f"layout_{code}")
    assert (edition.pdf_sha256, edition.page_count, edition.layout) == ("", 0, None)
    assert world.cloud.calls == [] and world.nas.files == {}
    assert "held" in world.status()["alerts"]  # type: ignore[operator]
    assert world.logged[-1]["reason"] == f"layout_{code}"


BROKEN = {
    "bad_code": (OAC + "\n<!-- notebook:chart {bad} -->\n", "bad_code"),
    "overflow": (OAC.replace(SUMMARY, "Long words of one topic. " * 60), "topics_do_not_fit"),
    "degraded": (
        OAC
        + chart(
            "horizontal-bar",
            rows("| Category | N |", *[f"| C{n} | {n} |" for n in range(13)]),
            value="N",
        ),
        "degraded",
    ),
}


@pytest.mark.parametrize("name", BROKEN)
def test_ncs08_a_brief_that_cannot_be_laid_out_has_no_other_layout(name: str) -> None:
    brief, code = BROKEN[name]
    world = Coded(brief)
    world.store.put(world.seen())
    assert world.tick() == {"held": 1}
    assert world.edition().reason == f"layout_{code}" and world.cloud.calls == []
    receipt = world.edition().layout
    assert (receipt is None) if name != "degraded" else (receipt or {})["status"] == "degraded_hold"


def test_ncs08_a_held_notebook_is_made_when_the_accepted_renderer_is_back() -> None:
    world = Coded()
    world.installed = replace(PIN, renderer_sha256="c" * 64)
    world.store.put(world.seen())
    assert (world.tick(), world.tick(MINUTE)) == ({"held": 1}, {})
    world.installed = PIN
    assert world.tick(MINUTE) == {"confirmed": 1} and len(world.cloud.calls) == 1


def test_ncs08_a_newer_head_just_before_the_sending_stops_it() -> None:
    world = Coded()
    world.store.put(world.seen())
    world.store.before_send = lambda: world.store.put(world.seen(prep_version=2))
    assert world.tick() == {"changed_before_sending": 1} and world.cloud.calls == []


def test_ncs09_two_different_coded_briefs_are_unproven_and_never_an_update() -> None:
    other = OAC.replace("Confirm responsibility", "Confirm the budget")
    for old, new in ((OAC, other), (PREP, OAC), (OAC, PREP), (OAC, "\n" + OAC)):
        changes = compare_preps(old, new)
        assert (changes.items, changes.material, changes.unproven) == ((), False, True)
    same = compare_preps(OAC, OAC)
    assert not same.material and not same.unproven
    assert compare_preps(PREP, NEWER).material  # without codes nothing is different
    world = Coded()
    world.store.put(world.seen())
    world.tick()
    before = dict(world.nas.files), dict(world.cloud.docs)
    world.store.put(world.seen(prep_markdown=other + FOOTERS[0], prep_version=2))
    assert (world.tick(MINUTE), world.tick(MINUTE)) == ({}, {})
    assert (dict(world.nas.files), dict(world.cloud.docs)) == before
    assert (world.status()["refresh"], len(world.store.rows)) == ("held_unproven_comparison", 1)
    for phase, code in (
        (EditionPhase.UPDATE, "update_not"),
        (EditionPhase.PRIMARY, "not_admitted"),
    ):
        with pytest.raises(ContentHoldError, match=code):
            build_edition(world.seen(), phase, "n", world.pdf.measure)


CHANGED = OAC.replace("Confirm responsibility", "The gate is closed on the day: confirm who")


def held_world() -> tuple[Coded, Occurrence]:
    world = Coded()
    world.store.put(world.seen())
    world.tick()
    later = world.seen(prep_markdown=CHANGED + FOOTERS[0], prep_version=2)
    world.store.put(later)
    return world, later


def test_f1_the_reviewers_case_is_told_three_times_and_no_more() -> None:
    world, later = held_world()
    before = dict(world.nas.files), dict(world.cloud.docs), world.edition().pdf_sha256
    told = []
    for left in (110, 109, 46, 45, 40, 10, 2, 0, -5):
        world.clock.now = later.start_at - left * MINUTE
        world.restart()
        tick = world.service.run()
        told += [(left, n["milestone"], n["message"]) for n in tick.notices]
        assert tick.outcomes in ({}, {"looked_again": 1})
        if left >= 0:
            assert ("held_unproven_comparison", later.meeting_id) in tick.alerts
    text_ = "Updated prep exists; materiality unverified; notebook not updated."
    assert told == [
        (110, "found", text_), (45, "update_deadline", text_), (0, "meeting_start", text_),
    ]  # fmt: skip
    assert (dict(world.nas.files), dict(world.cloud.docs), world.edition().pdf_sha256) == before
    said = [line for line in world.logged if line["event"].endswith("refresh_held")]  # type: ignore[attr-defined]
    assert len(said) == 3 and "gate" not in str(said) + str(world.edition().held_refreshes)


def test_f1_found_late_it_is_told_once() -> None:
    world, later = held_world()
    world.clock.now = later.start_at - 5 * MINUTE
    assert [n["milestone"] for n in world.service.run().notices] == ["update_deadline"]
    assert world.service.run().notices == ()


def test_f1_a_change_that_the_sources_prove_is_held_under_its_own_name() -> None:
    world, _ = held_world()
    assert [n["code"] for n in world.service.run().notices] == ["held_unproven_comparison"]
    item = DeltaItem("d1", DeltaKind.CHANGED, "Gate", "s", "m", "a", "b", ("c",))
    world.delta = Delta((item,), 0, 0)
    (notice,) = world.service.run().notices
    assert (notice["code"], notice["reason"]) == ("held_material_change", "update_not_qualified")
    assert world.service.run().notices == ()
    status = world.status()
    assert status["refresh"] == "held_material_change"
    assert "held_unproven_comparison" not in status["alerts"]  # type: ignore[operator]
    assert [h.resolution for h in world.edition().held_refreshes] == ["change_verified", None]


@pytest.mark.parametrize(
    "wrong",
    [{}, {"current_sha256": "0" * 64}, {"prior_sha256": "0" * 64}, {"edition_id": "ned_x"},
     {"meeting_id": "mtg_x"}, {"ruled_by": " "}, {"receipt_sha256": "x"}, {"early": True}],
)  # fmt: skip
def test_f1_only_a_ruling_on_exactly_these_texts_ends_it(wrong: dict[str, object]) -> None:
    world, later = held_world()
    world.service.run()
    (held,) = world.edition().held_refreshes
    early = wrong.pop("early", False)
    assert held.prior_sha256 is not None and later.prep_recorded_at is not None
    at = later.prep_recorded_at - MINUTE if early else world.clock.now
    right = ComparisonRuling(
        later.meeting_id, held.edition_id, held.prior_sha256, held.prep_sha256,
        RefreshKind.VERIFIED_NO_CHANGE, "simulated-controller", at, "7" * 64,
    )  # fmt: skip
    world.ruling = replace(right, **wrong)  # type: ignore[arg-type]
    assert world.service.run().notices == ()
    settled = not wrong and not early
    assert world.edition().held_refreshes[-1].is_open is not settled
    expected = "no_change_verified" if settled else "held_unproven_comparison"
    assert world.status()["refresh"] == expected
    version = world.edition().row_version
    world.restart()
    world.service.run()
    assert world.edition().row_version == version  # nothing is stored twice


def test_f1_a_newer_prep_takes_the_place_of_the_held_one() -> None:
    world, _ = held_world()
    world.service.run()
    world.store.put(world.seen(prep_markdown="\n" + CHANGED + FOOTERS[0], prep_version=3))
    (notice,) = world.service.run().notices
    assert notice["prep_version"] == 3
    # The first prep comes back as a version of its own: the notebook is right again.
    world.store.put(world.seen(prep_version=4))
    assert world.service.run().notices == ()
    assert [h.resolution for h in world.edition().held_refreshes] == [
        "newer_prep", "nothing_held_any_more",
    ]  # fmt: skip
    assert world.status()["refresh"] == "not_checked"


def test_ncs09_a_missing_copy_is_written_again_only_from_the_same_prep() -> None:
    world = Coded()
    world.nas.down = True
    world.store.put(world.seen())
    world.tick()
    assert world.edition().nas_state == "unavailable"
    world.nas.down = False
    world.tick(16 * MINUTE)
    assert world.edition().nas_state == "verified" and len(world.nas.files) == 1


# --------------------------------------------------------------------- the composer's check


def test_the_composer_learns_before_the_write_what_would_be_held() -> None:
    pdf, meeting = notebook_pdf(), occurrence(title=TITLE).meeting
    real = layout_identity(required_notebook_fonts())
    where = sections_of(OAC)

    def check(brief: str = OAC, **changes: object) -> tuple[str, ...]:
        given: dict[str, object] = {
            "pinned": real,
            "installed": real,
            "topics": where,
            "sections": where,
            **changes,
        }
        return check_layout(brief.encode(), meeting, pdf, **given).reasons  # type: ignore[arg-type]

    assert check() == () and len(items_of(OAC)) == 5
    assert check(installed=PIN) == check(pinned=None) == ("no_layout_identity",)
    assert check(topics=[*where, "topic-9"]) == ("topic_without_a_section:topic-9",)
    assert check(sections={**where, "topic-1": "Nowhere"}) == ("section_not_in_the_brief:topic-1",)
    assert check(topics=[t for t in where if t != "topic-2"]) == (
        "section_of_no_answered_topic:topic-2",
    )
    for name, (brief, code) in BROKEN.items():
        assert check(brief, topics=where) == (code,), name
    claims = [{"claim_id": "c2", "topic_id": "topic-1"}, {"claim_id": "c1", "topic_id": "topic-1"}]
    found = check_layout(
        OAC.encode(), meeting, pdf, pinned=real, installed=real, topics=where, sections=where,
        claims=claims,
    )  # fmt: skip
    first = found.record["topics"][0]  # type: ignore[index]
    assert (first["claim_ids"], first["page"]) == (["c1", "c2"], 3)
    assert found.record["status"] == "laid_out_not_approved"


# ---- COR/NCS R02, F6: what is written in a chart can be read -------------------------------


@pytest.mark.parametrize(
    ("values", "marks", "said"),
    [
        ([["60", "60"], ["410", "455"]], ["0", "200", "400", "600"], "Scale: 0 to 600."),
        ([["-3.5"], ["5"]], ["-5", "-2.5", "0", "2.5", "5"], "Scale: -5 to 5."),
        ([["-9"], ["-1"]], ["-10", "-7.5", "-5", "-2.5", "0"], "Scale: -10 to 0."),
        ([["0"], ["0"]], ["0", "0.25", "0.5", "0.75", "1"], "Scale: 0 to 1."),
        ([["1000000"], ["1000001"]],
         ["1000000", "1000000.25", "1000000.5", "1000000.75", "1000001"],
         "Scale: 1000000 to 1000001. It does not start at zero, so heights are not in proportion."),
    ],
)  # fmt: skip
def test_f6_a_line_chart_has_round_marks_and_says_when_it_leaves_out_zero(
    values: list[list[str]], marks: list[str], said: str
) -> None:
    names = tuple(f"Day {n}" for n in range(len(values)))
    raw = tuple(tuple(row) for row in values)
    data = _Chart(names, ("A", "B")[: len(raw[0])], raw,
                  tuple(tuple(float(cell) for cell in row) for row in raw))  # fmt: skip
    found, note = _axis(data)
    assert [_said_number(mark) for mark in found] == marks and note == said


@pytest.mark.parametrize(
    ("kind", "table", "more", "shown"),
    [
        ("line", rows("| Category | Placed | Planned |", "| Week 1 | 60 | 60 |",
                      "| Week 2 | 410 | 455 |"), {"series": ["Placed", "Planned"]},
         ("Placed", "Planned", "Scale: 0 to 600.", "items")),
        ("horizontal-bar", rows("| Category | A |", "| X | 123456789012.25 |"), {"value": "A"},
         ("123456789012.25",)),
        ("range-bar", rows("| Category | L | H |", "| X | -1234567.5 | 7654321.25 |"),
         {"low": "L", "high": "H"}, ("-1234567.5", "7654321.25")),
    ],
)  # fmt: skip
def test_f6_nothing_in_a_chart_is_smaller_than_it_may_be(
    kind: str, table: str, more: dict[str, object], shown: tuple[str, ...]
) -> None:
    brief, pdf = OAC + chart(kind, table, **more), notebook_pdf()
    seen = replace(occurrence(title=TITLE), prep_markdown=brief)
    layout = build_edition(seen, EditionPhase.PRIMARY, "n", pdf.measure, brief=brief)
    assert layout.warnings == ()
    detail = [op for page in layout.pages[2:-2] for op in page.operations if isinstance(op, Text)]
    small = {op.text for op in detail if op.size < 7.5}
    # Only the page's own footer, which is as it was.
    assert all(re.fullmatch(r"COMPANION.*|\d+ / \d+", t) for t in small)
    with pdfium.PdfDocument(pdf.render(layout)) as document:
        whole = " ".join(
            " ".join(page.get_textpage().get_text_range().split()) for page in document
        )
    assert all(text in whole for text in shown) and "…" not in whole

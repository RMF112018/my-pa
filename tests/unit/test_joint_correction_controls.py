"""MPI-DDEP 07 COR: the controls of the corrections. Everything here is invented."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.joint_research import (
    ALL_DATES,
    Plan,
    Window,
    check_historical,
    coverage_rows,
    digest,
)
from my_pa.application.joint_research_bridge import Earlier, _delta, compare, prep_items
from my_pa.application.joint_research_closure import Closures, account
from my_pa.domain.meeting.notebook_edition import EditionPhase, build_edition
from my_pa.domain.meeting.prep import PrepRunRequest, render_prep_markdown
from my_pa.domain.meeting.refresh_result import (
    Delta,
    DeltaItem,
    DeltaKind,
    RefreshKind,
    RefreshResult,
)
from tests.ddep_joint.daily import Day, observe_day, request_for_day
from tests.ddep_joint.invented import (
    CARRIED,
    LATE,
    LOG,
    SOURCES,
    answer,
    day_answers,
    day_folder,
    packet,
    source,
)
from tests.ddep_joint.packets import MINUTE, observe, request_for
from tests.ddep_joint.returns import joined, read_return, records
from tests.unit.test_joint_research import world
from tests.unit.test_joint_restatement import raw
from tests.unit.test_meeting_notebook_editions import Pdf, occurrence

START = "2027-01-12T05:00:00Z"
NONE = Closures([], None, None, {})  # type: ignore[arg-type]


def a_day(
    tmp_path: Path, read_from: str | None = START, change: Callable[[Path], object] = id
) -> tuple[Any, Any, tuple[str, ...]]:
    folder = day_folder(tmp_path / "day")
    change(folder)
    day = Day.load(folder)
    request = request_for_day(day, CARRIED)
    plan = Plan.freeze(request)
    given, attempts = joined(day_answers(day, request, read_from))
    got = records(read_return(raw(given), day, plan), day, plan, None, attempts)
    evidence = observe_day(day, request, plan.cutoff)
    return got, evidence, judge(got, evidence)


def judge(got: Any, evidence: Any, plan: Plan | None = None) -> tuple[str, ...]:  # noqa: ANN401
    return tuple(
        check_historical(
            plan or got.plan, got.reports, got.synthesis, evidence, parent_attempt_id=None,
            used_attempts=(), now=got.finished,
        )
    )  # fmt: skip


def kinds(reasons: tuple[str, ...]) -> set[str]:
    return {reason.split(":")[0] for reason in reasons}


# ---- COR-03: the window ----------------------------------------------------------------


def test_a_window_that_is_asked_stated_and_read_conforms(tmp_path: Path) -> None:
    got, evidence, reasons = a_day(tmp_path)
    assert reasons == ()
    rows = coverage_rows(got.plan, got.reports, evidence)
    assert len(rows) == len(got.plan.cells()) and {r["status"] for r in rows} == {"conformant"}
    assert {(r["asked_start"], r["stated_start"], r["read_start"]) for r in rows} == {(START,) * 3}


def test_silence_is_shown_as_silence_and_never_filled_in(tmp_path: Path) -> None:
    got, evidence, reasons = a_day(tmp_path, None)
    assert kinds(reasons) == {"no_coverage_start"}
    rows = coverage_rows(got.plan, got.reports, evidence)
    assert {(r["status"], r["asked_start"], r["stated_start"]) for r in rows} == {
        ("supported_not_stated", START, None)
    }


@pytest.mark.parametrize("said", ["2027-01-12T05:00:01Z", "2027-01-01T00:00:00Z"])
def test_another_start_than_asked_is_held(tmp_path: Path, said: str) -> None:
    got, evidence, reasons = a_day(tmp_path, said)
    assert kinds(reasons) == {"another_coverage_start"}
    assert {r["status"] for r in coverage_rows(got.plan, got.reports, evidence)} == {"held"}


@pytest.mark.parametrize("read", ["not told", "from later", "to earlier"])
def test_a_window_that_the_reader_did_not_go_through_is_held(tmp_path: Path, read: str) -> None:
    got, evidence, _ = a_day(tmp_path)

    def other(window: Window) -> Window | None:
        assert window.start is not None
        late, early = window.start + MINUTE, window.end - MINUTE
        return {"not told": None, "from later": Window(late, window.end),
                "to earlier": Window(window.start, early)}[read]  # fmt: skip

    listings = tuple(replace(one, window=other(one.window)) for one in evidence.enumerations)
    assert kinds(judge(got, replace(evidence, enumerations=listings))) == {"window_not_read"}


@pytest.mark.parametrize(
    ("start", "rule"),
    [(None, "whatever seems right"), (None, ALL_DATES), ("2027-01-19T12:45:00Z", "one week"),
     ("2027-01-20T00:00:00Z", "one week")],
    ids=["none", "all dates of a day", "empty", "inverted"],
)  # fmt: skip
def test_a_day_without_a_valid_window_is_held(tmp_path: Path, start: str | None, rule: str) -> None:
    got, evidence, _ = a_day(tmp_path)
    request = copy.deepcopy(dict(got.plan.request))
    for topic in request["topics"]:
        for asked in topic["assignments"]:
            asked.update(search_window_start=start, history_rule=rule)
    assert "no_valid_window_asked" in kinds(
        judge(got, evidence, replace(got.plan, request=request))
    )


def test_only_the_exact_rule_lets_a_meeting_be_read_over_all_dates(tmp_path: Path) -> None:
    plan = world(tmp_path)[1].plan
    cell = min(plan.cells())
    assert plan.window(cell) == Window(None, plan.cutoff)
    request = copy.deepcopy(dict(plan.request))
    request["topics"][0]["assignments"][0]["history_rule"] = "all dates"
    changed = replace(plan, request=request)
    assert None in {changed.window(one) for one in plan.cells()}


# ---- COR-03: every question has its account ----------------------------------------------


def question(name: str, topic: str = "T", asks: str | None = "Who signs?") -> dict[str, Any]:
    return {
        "claim_id": name, "topic_id": topic, "classification": "unresolved", "assertion": name,
        "source_ref_ids": [], "next_question": asks,
    }  # fmt: skip


def told(
    questions: list[str], ids: list[str], *claims: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    report = {"phase": "final", "lane": "DOCUMENTS", "sources": [], "claims": list(claims)}
    topic = {"topic_id": "T", "questions": questions, "claim_ids": ids}
    plan = type("P", (), {"cells": lambda self: frozenset()})()
    closures = Closures([], plan, None, {})  # type: ignore[arg-type]
    return account([report], {"topic_results": [topic]}, closures)


def test_an_open_question_stays_open_under_its_own_name() -> None:
    rows, faults = told(["Who signs?"], ["Q1", "Q2"], question("Q1"), question("Q2"))
    assert [row["status"] for row in rows] == ["open", "open"] and faults == []


def test_another_question_of_the_topic_does_not_speak_for_a_dropped_one() -> None:
    rows, faults = told(["Who signs?"], ["Q1"], question("Q1"), question("Q2"))
    assert [row["status"] for row in rows] == ["open", "unaccounted"]
    assert faults == ["open_question_dropped:Q2"]
    assert told([], ["Q1"], question("Q1"))[1] == ["open_question_dropped:Q1"]
    assert told(["x"], ["Q1"], question("Q1", asks=" "))[1] == [
        "open_question_without_its_question:Q1"
    ]


def test_a_closure_of_a_question_that_nobody_asked_is_a_fault() -> None:
    plan = type("P", (), {"cells": lambda self: frozenset()})()
    closures = Closures([{"question": "Q9"}], plan, None, {})  # type: ignore[arg-type]
    assert account([], {"topic_results": []}, closures) == (
        [], ["closure_of_no_open_question:Q9"],
    )  # fmt: skip


# ---- COR-02: one result ------------------------------------------------------------------

ITEM = DeltaItem("dlt_1", DeltaKind.NEW, "Gate", "Gate B opens later.", "The lift waits.",
                 "Who tells the crew?", "", ("Log, line 3",))  # fmt: skip
CHANGE = Delta((ITEM,), 3, 1)


@pytest.mark.parametrize(
    ("kind", "changes", "aside", "delta"),
    [
        (RefreshKind.VERIFIED_NO_CHANGE, {"a": "content"}, {}, None),
        (RefreshKind.VERIFIED_NO_CHANGE, {"a": "content"}, {"a": "no matter"}, None),
        (RefreshKind.VERIFIED_NO_CHANGE, {"a": "new"}, {}, None),
        (RefreshKind.VERIFIED_NO_CHANGE, {"a": "gone"}, {}, None),
        (RefreshKind.VERIFIED_NO_CHANGE, {"a": "form"}, {}, CHANGE),
        (RefreshKind.MATERIAL_CHANGE, {"a": "content"}, {}, None),
        (RefreshKind.MATERIAL_CHANGE, {"a": "form"}, {}, CHANGE),
        (RefreshKind.MATERIAL_CHANGE, {"a": "new"}, {"a": "no matter"}, CHANGE),
    ],
)
def test_a_result_that_contradicts_itself_cannot_be_made(
    kind: RefreshKind, changes: dict[str, str], aside: dict[str, str], delta: Delta | None
) -> None:
    with pytest.raises(ValueError):
        RefreshResult(kind, "mtg_1", "0" * 64, changes, aside, delta)


# ---- COR-04: what has changed ------------------------------------------------------------


def two(
    tmp_path: Path, *sources: dict[str, Any], spoil: Callable[[dict[str, Any]], object] = id
) -> Delta:
    """The first prep on `SOURCES`, then a refresh that also has these."""
    old_of, old_got, old_evidence = world(tmp_path / "one")
    of = packet(tmp_path / "two", "refresh", (*SOURCES, *sources))
    prior = {"occurrence_id": old_of.meeting_id, "prep_run_id": "r", "prep_version": "1",
             "body_sha256": "0" * 64,
             "source_cutoff_at": "2027-01-19T11:00:00Z", "receipt_sha256": "0" * 64,
             "primary_edition_id": "e", "receipt_id": "c",
             "synthesis_pin": {"workspace_id": "mcp", "path": "p", "version": "v",
                               "sha256": "0" * 64, "bytes": 1}}  # fmt: skip
    request = request_for(of, prior, occurrence_version=1)
    plan = Plan.freeze(request)
    given = answer(of, request, "material_delta", cites=sources[0]["source_id"])
    spoil(given)
    got = records(read_return(raw(given), of, plan), of, plan, "w0")
    evidence = observe(of, request, of.cutoff)
    earlier = Earlier(old_evidence, old_of.cutoff, b"", old_got.reports)
    changes = compare(old_evidence, old_of.cutoff, evidence, of.cutoff, got.plan)
    return _delta(got.plan, changes, got.reports, got.synthesis, evidence, earlier)


NEWER = SOURCES[1] | {"version": "2", "available_at": LATE}


def test_the_change_is_what_the_new_passage_says_and_its_id_is_not_its_wording(
    tmp_path: Path,
) -> None:
    newer = NEWER | {"text": LOG.replace("22", "25")}
    one = two(tmp_path / "a", newer)
    (changed, *rest) = one.items
    assert changed.says.startswith("Gate B opens") and changed.citations
    assert changed.kind is DeltaKind.GOVERNING
    assert changed.before == "Your notebook rests on an earlier version of this record"

    def reworded(given: dict[str, Any]) -> None:
        given["claims"][0].update(assertion="The gate opens on another day.", claim_id="C77")

    other = two(tmp_path / "b", newer, spoil=reworded)
    assert [i.item_id for i in other.items] == [changed.item_id, *(i.item_id for i in rest)]


def test_a_new_record_is_new_information(tmp_path: Path) -> None:
    mail = source("fern-new", "CORRESPONDENCE", "Gate B\n\nThe hinge must be tested first.\n",
                  available_at=LATE, effective_at=None)  # fmt: skip
    delta = two(tmp_path, mail)
    assert [one.kind for one in delta.items] == [DeltaKind.NEW]
    assert delta.sources_unchanged == len(SOURCES)


def _words(layout: Any, *pages: int) -> str:  # noqa: ANN401
    return " ".join(
        op.text for n in pages for op in layout.pages[n - 1].operations if hasattr(op, "text")
    )


def test_page_one_of_an_update_leads_with_the_change_and_not_with_its_title() -> None:
    seen = occurrence(1)
    layout = build_edition(seen, EditionPhase.UPDATE, "u", Pdf().measure, delta=CHANGE)
    first = _words(layout, 1)
    said = ("New information", "Gate B opens", "So: The lift waits", "Ask: Who tells")
    where = [first.index(text) for text in said]
    assert where == sorted(where)
    assert not any(text in first for text in ("Prep run", "findings", "About this update"))
    assert "3 findings and 1 source" in _words(layout, 3)


def test_what_nobody_counted_is_not_nought(tmp_path: Path) -> None:
    got = world(tmp_path)[1]
    plan = got.plan
    items = prep_items(plan, got.synthesis)
    assert len(items) == len(plan.topics)
    run = PrepRunRequest("mtg_1", None, None, items, "# Prep")
    assert "2 items, 1 expected" in render_prep_markdown(run)
    assert "expected to be discussed not known" in render_prep_markdown(run, expected_known=False)
    assert digest([one.title for one in items])


def test_page_one_shows_neither_the_run_nor_a_bare_lead_in() -> None:
    prep = "## Decisions\n\n- Gate B opens.\n\nOptions:\n\n- Wait.\n\n_Prep run: 2 items, 1 (v3)._"
    layout = build_edition(occurrence(1, prep=prep), EditionPhase.PRIMARY, "p", Pdf().measure)
    first, detail = _words(layout, 1), _words(layout, 3)
    assert "Gate B opens." in first and "Wait." in first
    assert "Options:" not in first and "Prep run" not in first
    assert "Options:" in detail and "Prep run" in detail


def test_a_question_that_the_synthesis_repeats_is_one_question_and_a_reported_one_counts() -> None:
    rows, faults = told(["Who signs?"], ["Q1", "S1"], question("Q1"), question("S1") | {
        "assertion": "Q1"})  # fmt: skip
    assert [(row["question"], row["also"]) for row in rows] == [("Q1", ["S1"])] and not faults
    reported = question("Q3") | {"classification": "reported"}
    assert told(["Who signs?"], ["Q1"], reported)[1] == ["open_question_dropped:Q3"]
    assert told(["x"], ["Q3"], reported | {"next_question": None}) == ([], [])

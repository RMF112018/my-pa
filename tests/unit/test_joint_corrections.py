"""MPI-DDEP 07 COR: what the graded run got wrong, as rules that hold for any Meeting or day.

Written before the corrections. Nothing here names a graded case or its answer.
"""

from __future__ import annotations

import importlib
from pathlib import Path

from my_pa.application.joint_research import Plan, check_historical, stored
from my_pa.application.prep_handoff import Refused
from my_pa.domain.meeting.notebook_edition import compare_preps
from my_pa.domain.meeting.prep import PrepRunRequest, render_prep_markdown
from tests.ddep_joint.daily import Day, observe_day, request_for_day
from tests.ddep_joint.invented import CARRIED, day_answers, day_folder
from tests.ddep_joint.returns import joined, read_return, records
from tests.unit.test_prep_handoff import BRIEF, CHANGED, ask, refresh


def test_cor02_a_change_is_never_handed_over_with_the_brief_that_still_stands() -> None:
    world, job, envelope = refresh(CHANGED["new_version"], BRIEF)
    answer = ask(world, job, envelope, BRIEF)
    assert isinstance(answer, Refused)
    assert "material_change_without_an_update" in answer.reasons


def test_cor03_a_lane_that_does_not_say_from_when_it_read_is_not_complete(tmp_path: Path) -> None:
    day = Day.load(day_folder(tmp_path / "day"))
    request = request_for_day(day, CARRIED)
    plan = Plan.freeze(request)
    given, attempts = joined(day_answers(day, request))
    got = records(read_return(stored(given), day, plan), day, plan, None, attempts)
    assert all(row["coverage_start_at"] is None for r in got.reports for row in r["coverage"])
    reasons = check_historical(
        got.plan, got.reports, got.synthesis, observe_day(day, request, plan.cutoff),
        parent_attempt_id=None, used_attempts=(), now=got.finished,
    )  # fmt: skip
    held = [why for why in reasons if why.startswith("no_coverage_start:")]
    assert len(held) == len(plan.cells())


def test_cor03_the_rule_for_closing_a_question_is_part_of_the_product() -> None:
    assert importlib.import_module("my_pa.application.joint_research_closure").Closures


def test_cor04_a_brief_without_structured_items_does_not_claim_that_there_are_none() -> None:
    text = render_prep_markdown(PrepRunRequest("mtg_1", None, None, (), "# Prep"))
    assert "0 items" not in text and "0 expected" not in text


def test_cor04_the_footer_of_the_run_is_no_change_of_the_prep() -> None:
    old = "# Prep\n\n- Gate B opens.\n\n_Prep run: 0 items, 0 expected to be discussed (v3)._"
    new = old.replace("0 items, 0", "4 items, 1")
    assert not compare_preps(old, new).material

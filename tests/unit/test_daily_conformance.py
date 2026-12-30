"""The shared consumer contract's cases, as issued, at the daily decision's own boundary.

Each test takes the case's fictional fixture and its control, both, and gives them to the
code that answers here. A case that needs a part this feature does not have (a calculation,
a calendar, a cache, the reader's own trace) is not here, and not claimed. The author wrote
these tests: they are no independent proof. The two native cases, T19 and T26, are in
`tests/database/test_daily_registers.py`. No database.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import pytest

from my_pa.domain.reports import daily_qualification
from my_pa.domain.reports.daily_brief import LANES, DailyBriefHold
from my_pa.domain.reports.daily_candidates import Finding, Ledger, Seen, plan, settle, unsettled
from my_pa.domain.reports.daily_qualification import Decision, Disposition, decide
from tests.daily_qualification_fixtures import AMENDMENT, CUTOFF, OVERLAY, Day, item, sha

QUALIFIED, LIMITED, BLOCKED = Disposition


@pytest.fixture(autouse=True)
def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daily_qualification, "OVERLAY_SHA256", sha(OVERLAY))
    monkeypatch.setattr(daily_qualification, "AMENDMENT_SHA256", sha(AMENDMENT))


def _decided(day: Day) -> Decision:
    return decide(*day.build())


def _used(made: Decision) -> set[str]:
    return {one["id"] for one in made.included}


def _day_of(**readable: str | None) -> Day:
    """One item for each version of one record, with the moment from which it was readable."""
    day = Day()
    for name, at in readable.items():
        one = item(name, "DOCUMENTS", f"What version {name} of the plan says")
        one["source"] |= {"record": "rec-plan", "version": f"plan-{name}", "available_at": at}
        day.items.append(one)
    day.synthesis["consumer_eligible"] = all(
        at is not None and at < CUTOFF for at in readable.values()
    )
    return day


def test_t07_a_version_at_the_very_cutoff_does_not_displace_the_one_before() -> None:
    before, just = "2027-02-09T05:45:00Z", "2027-02-09T07:44:59Z"
    made = _decided(_day_of(A=before, B=CUTOFF, C=None))
    # The issued case censors an unknown time. The owner ruled otherwise for the briefing
    # (December 29 and 30, 2026): it is used, marked and counted, and never as proven.
    assert _used(made) & {"A", "B", "C"} == {"A", "C"}
    assert made.excluded == {"B": "readable_only_after_the_cutoff"}
    assert made.undated == {"C": "What version C of the plan says"}
    assert made.disposition is LIMITED
    control = _decided(_day_of(A=before, B=just, C=None))
    assert _used(control) & {"A", "B", "C"} == {"A", "B", "C"}
    assert (control.excluded, set(control.undated)) == ({}, {"C"})


def _roots(x: dict[str, Any], y: dict[str, Any]) -> Day:
    """Two roots of the correspondence lane, and nothing found in either."""
    day = Day()
    day.items = [one for one in day.items if one["lane"] != "CORRESPONDENCE"]
    lane = day.lanes["CORRESPONDENCE"]
    lane["cells"] = [
        {"name": name, "required": True, "reason": ""} | cell
        for name, cell in (("root X", x), ("root Y", y))
    ]
    if any(cell["state"] != "complete" for cell in (x, y)):
        lane["because"] = "One root was not read to its end."
        day.synthesis["consumer_eligible"] = False
    return day


def test_t08_a_full_count_of_one_root_does_not_speak_for_the_other() -> None:
    read = {"state": "complete", "known": 12, "read": 12}
    gone = {"state": "unavailable", "known": None, "read": None, "reason": "No access."}
    made = _decided(_roots(read, gone))
    assert made.disposition is LIMITED  # partial
    assert made.lanes["CORRESPONDENCE"] != "COMPLETE"
    assert any("root Y" in text for text in made.limitations)
    assert made.ordinary["complete_through"] is None  # so no negative can rest on it
    control = _decided(_roots(read, {"state": "complete", "known": 0, "read": 0}))
    assert (control.disposition, control.limitations) == (QUALIFIED, ())


def test_t09_what_another_source_shows_stands_and_completes_nothing() -> None:
    half = {"state": "partial", "known": 2, "read": 1, "reason": "The second page waits."}
    whole = {"state": "complete", "known": 1, "read": 1}
    day = _roots(half, whole)
    day.items.append(item("Y", "CORRESPONDENCE", "The second root names the crane"))
    made = _decided(day)
    assert made.lanes["CORRESPONDENCE"] != "COMPLETE"
    assert "Y" in _used(made)
    # "No change" needs the whole read.
    lane = day.lanes["CORRESPONDENCE"]
    lane["cells"][0]["state"] = "complete"
    with pytest.raises(DailyBriefHold, match="case_"):
        _decided(day)
    control = _roots({"state": "complete", "known": 2, "read": 2}, whole)
    control.items.append(item("Y", "CORRESPONDENCE", "The second root names the crane"))
    made = _decided(control)
    assert made.lanes["CORRESPONDENCE"] == "COMPLETE" and "Y" in _used(made)


def test_t16_a_true_flag_over_a_partial_part_is_refused_and_the_other_fact_is_kept() -> None:
    half = {"state": "partial", "known": 2, "read": 1, "reason": "One file was locked."}
    day = _roots(half, {"state": "complete", "known": 1, "read": 1})
    day.items.append(item("Y", "DOCUMENTS", "The pier drawing has a new date"))
    made = _decided(day)  # the lane's own receipt still says eligible: it is not believed
    assert made.lanes["CORRESPONDENCE"] != "COMPLETE"
    assert made.ordinary == {
        "consumer_eligible": False,
        "result_kind": "none",
        "complete_through": None,
    }
    assert "Y" in _used(made)
    assert any("root X" in text for text in made.limitations)
    day.synthesis["consumer_eligible"] = True
    assert _decided(day).reasons == ("incomplete_day_called_complete",)
    assert _decided(Day()).ordinary == {"consumer_eligible": True}


D1, D2 = date(2027, 2, 9), date(2027, 2, 10)
EVE = "2027-02-08T20:00:00+00:00"


def test_t18_one_task_with_two_questions_is_not_closed_by_silence() -> None:
    task = Seen("T", "MEETINGS", "4", EVE)
    empty, cutoff = Ledger("2027-02-08"), datetime(2027, 2, 9, 7, 45, tzinfo=UTC)
    work = plan(empty, [task], cutoff=cutoff, enumerated=LANES)
    both = Finding("T", "new", ("delivery", "access"))
    first = settle(empty, work, [both], day=D1, expected=empty.digest)
    (line,) = first.lines
    assert (line.candidate, line.obligations) == ("T", ("delivery", "access"))
    # Absent from the next meeting: not closed, and both questions stay.
    later = cutoff.replace(day=10)
    work = plan(first, [], cutoff=later, enumerated=LANES)
    second = settle(first, work, [], day=D2, expected=first.digest)
    (line,) = second.lines
    assert (line.disposition, line.obligations) == ("not_observed", ("delivery", "access"))
    assert unsettled(second) == {"MEETINGS": 1}
    done = replace(task, version="5", readable_by="2027-02-09T20:00:00+00:00")
    work = plan(first, [done], cutoff=later, enumerated=LANES)
    proof = Finding("T", "resolved", ("delivery", "access"), "The signed receipt of Feb. 9.")
    third = settle(first, work, [proof], day=D2, expected=first.digest)
    assert [one.disposition for one in third.lines] == ["resolved"]


def test_t20_prose_on_an_old_version_does_not_come_back() -> None:
    day = Day()
    old = item("OLD", "DOCUMENTS", "The lead time is 10 days")
    new = item("NEW", "DOCUMENTS", "The lead time is 15 days")
    new["source"] = old["source"] | {"version": "V2"}
    day.items += [old, new]
    case, files = day.build()
    # The lane's file was written on V2 alone: the sentence made on V1 is still queued.
    old["source"] = old["source"] | {"version": "V1"}
    case["items"] = [
        one | {"source": old["source"]} if one["id"] == "OLD" else one for one in case["items"]
    ]
    made = decide(case, files)
    assert "OLD" in made.excluded
    assert {"NEW", "HB-1", "HB-3"} <= _used(made)


def test_t22_a_bare_machine_name_is_no_citation_for_a_reader() -> None:
    for title in ("See cmsg_0123456789abcdef01", "Per " + "0" * 64):
        day = Day()
        day.items[0]["title"] = title
        with pytest.raises(DailyBriefHold, match="case_items"):
            _decided(day)
    day = Day()
    for name in ("record", "version", "locator"):
        lost = Day()
        lost.items[0]["source"][name] = ""
        with pytest.raises(DailyBriefHold, match="case_"):
            _decided(lost)
    assert "HB-1" in _used(_decided(day))


def test_t23_an_extra_field_is_refused_where_it_is_and_nothing_can_be_switched_on() -> None:
    day = Day()
    day.items[0]["extra"] = "x"
    with pytest.raises(DailyBriefHold, match="case_items"):
        _decided(day)
    case, files = Day().build()
    case["items"][0]["evidence"]["extra"] = "x"
    with pytest.raises(DailyBriefHold, match="case_items"):
        decide(case, files)
    case, files = Day().build()
    case["enable_switch"] = True
    with pytest.raises(DailyBriefHold, match="case_"):
        decide(case, files)

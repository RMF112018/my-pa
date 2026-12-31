"""QUALIFIED, QUALIFIED_WITH_LIMITATIONS or BLOCKED (R05D), and what the notebook must say.

Every day here is fictional and complete in memory: no source, no register and no report is
read or written.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from my_pa.domain.reports import daily_qualification
from my_pa.domain.reports.daily_authority import (
    Basis,
    Question,
    Source,
    Standing,
    resolve,
)
from my_pa.domain.reports.daily_brief import LANES, DailyBriefHold, admit, canonical, day_times
from my_pa.domain.reports.daily_notebook_check import check_commits, check_notebook, check_qa
from my_pa.domain.reports.daily_opening import NOTHING_NEW, PULSE_KEYS
from my_pa.domain.reports.daily_qualification import (
    Decision,
    Disposition,
    check_record,
    decide,
    ordinary,
)
from my_pa.domain.reports.daily_start import Start
from tests.daily_qualification_fixtures import (
    AMENDMENT,
    CUTOFF,
    DAY,
    NOW,
    OVERLAY,
    RUN,
    Day,
    item,
    mail,
    meeting,
    sha,
    source,
)

QUALIFIED, LIMITED, BLOCKED = Disposition
ROOT = Path(__file__).resolve().parents[2]
#: What an incomplete day leaves in the shared packet, whatever the daily briefing does.
REFUSED = {"consumer_eligible": False, "result_kind": "none", "complete_through": None}


@pytest.fixture(autouse=True)
def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two controlling documents are private: stand-ins take their place."""
    monkeypatch.setattr(daily_qualification, "OVERLAY_SHA256", sha(OVERLAY))
    monkeypatch.setattr(daily_qualification, "AMENDMENT_SHA256", sha(AMENDMENT))


def _decided(day: Day) -> Decision:
    return decide(*day.build())


def _debt(**given: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": "older-threads",
        "what": "threads",
        "count": 40,
        "last_checked": "2027-02-01",
        "next": "From the oldest one on.",
        "material": True,
        "because": "A reply may be owed in one of them.",
    } | given


# --- the three answers ---------------------------------------------------------------------


def test_a_complete_day_is_ready() -> None:
    made = _decided(Day())
    assert (made.disposition, made.reasons, made.limitations) == (QUALIFIED, (), ())
    assert made.ordinary == {"consumer_eligible": True}
    assert made.record is None  # nothing private is needed on a complete day


def test_a_quiet_day_that_was_fully_checked_is_ready() -> None:
    day = Day().quiet()
    day.useful_because = None
    assert _decided(day).disposition is QUALIFIED


def test_an_open_question_or_an_unknown_measure_is_no_missing_part() -> None:
    day = Day()
    day.metrics[2] |= {"state": "unknown", "value": None, "reason": "Three rows have no class."}
    assert day.lanes["CORRESPONDENCE"]["review"]["unresolved"] == 1
    assert _decided(day).disposition is QUALIFIED


def test_a_lane_rejected_for_coverage_still_gives_its_checked_items() -> None:
    day = Day().limited(
        "CORRESPONDENCE",
        status="BLOCKED_QUALIFIED_PARTIAL_NON_CONSUMABLE",
        rejected_for="coverage",
        because="Older threads were not all read.",
    )
    made = _decided(day)
    assert made.disposition is LIMITED
    assert {one["id"] for one in made.included} >= {"HB-1", "HB-2"}
    assert made.ordinary == REFUSED
    assert made.record is not None
    record = json.loads(made.record)
    assert record["ordinary"] == REFUSED
    assert record["disposition"] == "QUALIFIED_WITH_LIMITATIONS"
    # The rejected lane stays rejected, and its watermark where it was.
    lane = record["lanes"]["CORRESPONDENCE"]
    assert (lane["usable"], lane["complete"], lane["watermark"]) == (True, False, None)
    assert lane["status"] == "BLOCKED_QUALIFIED_PARTIAL_NON_CONSUMABLE"


@pytest.mark.parametrize("state", ["missing", "failed", "late"])
def test_a_lane_that_gave_nothing_is_accounted_for_and_gives_no_claim(state: str) -> None:
    made = _decided(Day().without("DOCUMENTS", state=state))
    assert made.disposition is LIMITED
    assert made.excluded == {"HB-3": "lane_not_usable"}
    assert made.limitations[0].startswith("Documents ")
    assert "How many items it had is not known." in made.limitations[0]
    assert made.record is not None
    slot = json.loads(made.record)["lanes"]["DOCUMENTS"]
    assert slot["state"] == state
    assert "receipt" not in slot  # none is made up
    assert set(json.loads(made.record)["lanes"]) == set(LANES)


def test_missing_is_not_said_before_the_lanes_were_due() -> None:
    early = {"waited_until": "2027-02-09T08:24:00Z", "observed_at": "2027-02-09T08:30:00Z"}
    with pytest.raises(DailyBriefHold, match="case_lane_not_waited_for"):
        _decided(Day().without("DOCUMENTS", **early))
    # A lane that reports its own failure is not waited for.
    assert _decided(Day().without("DOCUMENTS", state="failed", **early)).disposition is LIMITED


def test_all_lanes_but_one_may_be_absent_when_what_is_left_is_useful() -> None:
    day = Day()
    for lane in LANES:
        if lane != "CORRESPONDENCE":
            day.without(lane)
    day.carried[0] |= {"state": "open_not_checked", "because": "Its lane gave nothing."}
    made = _decided(day)
    assert made.disposition is LIMITED
    assert {one["id"] for one in made.included} == {"HB-1", "HB-2"}
    assert {one["state"] for one in made.metrics} == {"unavailable"}


# --- the shared packet keeps its own rule (CC-04, CC-06) -----------------------------------


@pytest.mark.parametrize("lane", LANES)
def test_one_incomplete_lane_leaves_the_shared_packet_refused(lane: str) -> None:
    complete = dict.fromkeys(LANES, True)
    assert ordinary(complete, synthesis_eligible=True) == {"consumer_eligible": True}
    assert ordinary(complete | {lane: False}, synthesis_eligible=True) == REFUSED
    del complete[lane]
    assert ordinary(complete, synthesis_eligible=True) == REFUSED
    assert _decided(Day().limited(lane)).ordinary == REFUSED


def test_the_shared_packet_needs_its_own_synthesis_too() -> None:
    assert ordinary(dict.fromkeys(LANES, True), synthesis_eligible=False) == REFUSED
    day = Day()
    day.synthesis["consumer_eligible"] = False
    assert (_decided(day).disposition, _decided(day).ordinary) == (LIMITED, REFUSED)


def test_a_complete_flag_on_an_incomplete_day_is_refused() -> None:
    day = Day().limited()
    day.synthesis["consumer_eligible"] = True
    made = _decided(day)
    assert made.disposition is BLOCKED
    assert "incomplete_day_called_complete" in made.reasons
    # On one lane, the flag is not believed; the lane is incomplete all the same.
    made = _decided(Day().limited(consumer_eligible=True))
    assert (made.disposition, made.ordinary) == (LIMITED, REFUSED)
    assert made.record is not None
    assert json.loads(made.record)["lanes"]["ENTITY_RELATIONSHIP"]["flag_refused"] is True


@pytest.mark.parametrize(
    "change",
    [
        {"status": "RESEARCH_READY_WITH_LIMITATIONS"},
        {"consumer_eligible": None},
        {"complete_through": None},
        {"complete_through": "2027-02-09T07:45:01Z"},
    ],
)
def test_a_lane_is_complete_only_when_its_receipt_says_so_in_every_part(
    change: dict[str, Any],
) -> None:
    day = Day()
    day.lanes["DOCUMENTS"] |= change | {"because": "Its own receipt does not say complete."}
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert (made.disposition, made.ordinary) == (LIMITED, REFUSED)
    assert made.record is not None
    assert json.loads(made.record)["lanes"]["DOCUMENTS"]["complete"] is False


def test_nobody_else_takes_the_daily_file() -> None:
    made = _decided(Day().limited())
    assert made.record is not None
    with pytest.raises(DailyBriefHold, match="another_delivery_contract"):
        admit(made.record, made.record, day=DAY, root="DAYS/2027-02-09", now=NOW)
    names = ("daily_qualification", "daily_notebook_check", "limited-qualification")
    users = {
        path.name
        for path in (ROOT / "src").rglob("*.py")
        if any(name in path.read_text(encoding="utf-8") for name in names)
    }
    # The one reader outside is the daily notebook's own worker.
    assert users == {
        "daily_qualification.py",
        "daily_notebook_check.py",
        "report_notebook_delivery.py",
    }


# --- blocked -------------------------------------------------------------------------------


def _head(day: Day) -> None:
    case, _ = day.build()
    case["heads"][0]["found"] = "another"
    day.case = {"heads": case["heads"]}


def _control(day: Day) -> None:
    case, _ = day.build()
    case["control"][0]["sha256"] = "0" * 64
    day.case = {"control": case["control"]}


def _policy_of(day: Day) -> None:
    day.case = {"policy": {"overlay_sha256": "0" * 64, "amendment_sha256": sha(AMENDMENT)}}


def _projection(day: Day) -> None:
    case, _ = day.build()
    case["synthesis"]["projection"]["bytes"] += 1
    day.case = {"synthesis": case["synthesis"]}


def _other_receipts(day: Day) -> None:
    day.synthesis["source_final_receipts"] = []


def _other_run(day: Day) -> None:
    day.synthesis["run_id"] = "ANOTHER-2027-02-09"


def _twice(day: Day) -> None:
    day.items.append(day.items[0])


def _lost(day: Day) -> None:
    day.carried = []


def _closed(day: Day) -> None:
    day.carried[0] |= {"state": "closed", "proof": None}


def _renamed(day: Day) -> None:
    day.item("HB-OLD")["review"] = "new"


def _measures(day: Day) -> None:
    del day.metrics[4]


def _inseparable(day: Day) -> None:
    day.items[0] |= {"separable": False, "source": source("rec-HB-1", as_of=None)}


def _no_reason(day: Day) -> None:
    day.useful_because = None


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_head, "head_moved:action_register"),
        (_control, "control_not_verified:A.md"),
        (_policy_of, "another_policy"),
        (_projection, "synthesis_projection"),
        (_other_receipts, "synthesis_of_other_receipts"),
        (_other_run, "synthesis_receipt"),
        (_twice, "item_named_twice:HB-1"),
        (_lost, "prior_item_lost:HB-OLD"),
        (_closed, "closed_without_proof:HB-OLD"),
        (_renamed, "item_identity:HB-OLD"),
        (_measures, "not_the_13_measures"),
        (_inseparable, "cannot_be_separated:HB-1"),
        (_no_reason, "no_reason_why_it_is_useful"),
    ],
)
def test_what_cannot_be_trusted_blocks_the_day(change: Callable[[Day], None], reason: str) -> None:
    day = Day().limited()
    assert _decided(day).disposition is LIMITED
    change(day)
    made = _decided(day)
    assert (made.disposition, made.ordinary, made.record) == (BLOCKED, REFUSED, None)
    assert reason in made.reasons


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"cutoff_at": "2027-02-09T07:46:00Z"}, "another_cutoff"),
        ({"decided_at": "2027-02-09T10:31:00Z"}, "decided_outside_the_day"),
        ({"decided_at": CUTOFF}, "decided_outside_the_day"),
    ],
)
def test_the_day_keeps_its_own_times(change: dict[str, str], reason: str) -> None:
    day = Day()
    day.case = change
    assert _decided(day).reasons == (reason,)


def test_no_day_before_the_first_one_is_judged_again(monkeypatch: pytest.MonkeyPatch) -> None:
    assert date(2027, 1, 4) == daily_qualification.EFFECTIVE_FROM
    monkeypatch.setattr(daily_qualification, "EFFECTIVE_FROM", date(2027, 2, 10))
    assert _decided(Day().limited()).reasons == ("before_the_first_limited_day",)
    assert _decided(Day()).disposition is QUALIFIED


# --- one receipt, one item -----------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"lane": "MEETINGS"},
        {"role": "MEETINGS"},
        {"run_id": "ANOTHER"},
        {"operating_date": "2027-02-08"},
        {"source_cutoff": "2027-02-09T07:46:00Z"},
        {"source_cutoff_exclusive": "2027-02-09T08:45:00Z"},
        {"status": "SOMETHING_ELSE"},
    ],
)
def test_a_lane_whose_receipt_is_not_valid_is_left_out_whole(change: dict[str, Any]) -> None:
    day = Day()
    day.receipts["DOCUMENTS"] = change
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert made.disposition is LIMITED
    assert made.excluded == {"HB-3": "lane_not_usable"}
    assert made.limitations[0] == "Documents: its result could not be verified and is not used."


@pytest.mark.parametrize(
    ("status", "why"),
    [
        ("BLOCKED", None),
        ("BLOCKED", "integrity"),
        ("RESEARCH_READY_WITH_LIMITATIONS", "integrity"),
    ],
)
def test_a_rejected_lane_opens_only_when_coverage_was_the_reason(
    status: str, why: str | None
) -> None:
    made = _decided(Day().limited("DOCUMENTS", status=status, rejected_for=why))
    assert made.excluded == {"HB-3": "lane_not_usable"}


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"source": source("rec-HB-3", basis="index")}, "index_alone"),
        ({"source": source("rec-HB-3", basis="earlier_report")}, "earlier_report_alone"),
        ({"source": source("rec-HB-3", as_of=None)}, "without_a_date"),
        ({"needs_current": True, "source_current": "older"}, "older_source_shown_as_current"),
        ({"needs_current": True, "source_current": "unknown"}, "older_source_shown_as_current"),
        ({"authority": "not_verified"}, "authority_not_shown"),
    ],
)
def test_one_item_without_its_proof_is_left_out_and_the_rest_stands(
    change: dict[str, Any], why: str
) -> None:
    day = Day()
    day.item("HB-3").update(change)
    day.items.append(item("HB-4", "MEETINGS", "Hold the pour until then", rests_on=["HB-3"]))
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert made.excluded == {"HB-3": why, "HB-4": "rests_on_what_is_left_out"}
    assert made.disposition is LIMITED
    assert any(text.startswith("2 findings are left out") for text in made.limitations)
    # What is left out stands nowhere in the finished day.


@pytest.mark.parametrize("at", [CUTOFF, "2027-02-09T07:45:01Z", "2027-02-09T03:00:00-05:00"])
def test_what_came_at_or_after_the_cutoff_waits_and_is_no_gap(at: str) -> None:
    day = Day()
    day.item("HB-3")["source"]["available_at"] = at
    made = _decided(day)
    assert made.excluded == {"HB-3": "readable_only_after_the_cutoff"}
    assert (made.disposition, made.limitations) == (QUALIFIED, ())


def test_evidence_must_be_the_file_the_receipt_names_and_hold_the_record() -> None:
    day = Day().limited()
    case, files = day.build()
    good = case["items"][2]["evidence"]
    case["items"][2]["evidence"] = case["items"][0]["evidence"]  # another lane's file
    assert decide(case, files).excluded == {"HB-3": "evidence_not_named_by_the_receipt"}
    case["items"][2]["evidence"] = good | {"sha256": "0" * 64}
    assert decide(case, files).excluded == {"HB-3": "evidence_not_read_back"}
    for name in ("record", "version"):
        case, files = day.build()
        case["items"][2]["source"][name] = "another"
        assert decide(case, files).excluded == {"HB-3": "source_not_in_the_evidence"}


def test_the_same_passage_does_not_stand_twice() -> None:
    day = Day()
    day.items.append(day.item("HB-3") | {"id": "HB-5"})
    made = _decided(day)
    assert made.excluded == {"HB-5": "same_evidence_twice"}
    assert made.disposition is QUALIFIED


def test_an_item_that_is_not_in_the_synthesis_blocks() -> None:
    day = Day().limited()
    case, files = day.build()
    extra = case["items"][2] | {"id": "HB-6", "title": "Another statement", "owner": "Robin Vale"}
    case["items"].append(extra | {"owner_basis": "verified"})
    made = decide(case, files)
    assert made.reasons == ("not_in_the_projection:HB-6", "not_in_the_crosswalk:HB-6")


# --- P1: each source by its own timetable --------------------------------------------------


def test_the_hours_since_the_two_oclock_update_are_no_gap() -> None:
    day = Day()
    day.sources[0]["gaps"] = [{"from": "2027-02-09T06:58:00Z", "to": CUTOFF}]
    assert _decided(day).disposition is QUALIFIED


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"cycle": "failed"}, "its last expected update is failed; it holds what came up to"),
        ({"cycle": "missing", "captured_through": None}, "its last expected update is missing."),
        ({"cycle": "partial"}, "its last expected update is partial"),
        ({"proved_at": None}, "it is not proven that its last update was in before 2:45 a.m. ET"),
        ({"proved_at": CUTOFF}, "it is not proven that its last update was in"),
        ({"captured_through": "2027-02-08T22:00:00Z"}, "does not reach as far as expected"),
        (
            {"gaps": [{"from": "2027-02-07T05:00:00Z", "to": "2027-02-08T05:00:00Z"}]},
            "nothing from February 7, 12:00 a.m. ET to February 8, 12:00 a.m. ET.",
        ),
        ({"unsupported": "Earlier wordings of a mail are not kept."}, "Earlier wordings"),
        ({"cadence": "unknown"}, "whether last night's mail update ran is not known."),
    ],
)
def test_a_real_gap_in_the_mail_is_said(change: dict[str, Any], said: str) -> None:
    day = Day()
    day.sources[0] |= change
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert made.disposition is LIMITED
    assert any(text.startswith("Mail: ") and said in text for text in made.limitations)


def test_other_sources_keep_their_own_timetable() -> None:
    day = Day()
    # Files of three weeks ago that nobody changed: no gap, and no 2 a.m. rule.
    assert day.sources[1]["last_date"] == "2027-01-20"
    weekly = mail(name="Schedule export", family="schedule", lane="PROJECT_CONTROLS")
    weekly |= {
        "expected_through": "2027-02-05T22:00:00Z",
        "captured_through": "2027-02-05T22:00:00Z",
    }
    unknown = mail(name="Photos", family="photos", lane="DOCUMENTS", cadence="unknown")
    unknown |= {"material": False, "last_date": None}
    day.sources += [weekly, unknown]
    assert _decided(day).disposition is QUALIFIED
    unknown["material"] = True
    day.synthesis["consumer_eligible"] = False
    said = "Photos: how often it is updated is not known (no date is known)."
    assert any(text.startswith(said) for text in _decided(day).limitations)


def test_both_workspaces_and_the_mail_are_accounted_for() -> None:
    day = Day()
    day.sources, day.synthesis["consumer_eligible"] = [], False
    said = " ".join(_decided(day).limitations)
    assert "when its mail was last updated is not stated" in said
    assert "My PA's own workspace" in said
    assert "My PA's work workspace" in said


# --- P2: today's review and older work -----------------------------------------------------


def test_older_work_is_counted_and_limits_only_when_it_matters_today() -> None:
    day = Day()
    day.lanes["MEETINGS"]["debt"] = [
        _debt(material=False, because="All of it is settled in later minutes.")
    ]
    assert _decided(day).disposition is QUALIFIED
    day.lanes["MEETINGS"]["debt"] = [_debt()]
    day.lanes["MEETINGS"]["because"] = "Older threads wait."
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert made.disposition is LIMITED
    assert any("40 older threads still to be checked" in text for text in made.limitations)
    assert made.record is not None
    assert json.loads(made.record)["lanes"]["MEETINGS"]["debt"][0]["count"] == 40


def test_what_was_not_checked_is_not_what_stayed_open() -> None:
    day = Day()
    review = day.lanes["MEETINGS"]["review"]
    review |= {"reviewed": 1, "unresolved": 5}
    assert _decided(day).disposition is QUALIFIED
    review |= {"unresolved": 1, "unperformed": 4}
    day.lanes["MEETINGS"]["because"] = "Four notes were not opened."
    day.synthesis["consumer_eligible"] = False
    said = "Meetings: 4 of 6 items of today are not checked yet."
    assert said in _decided(day).limitations
    review["found"] = 7
    with pytest.raises(DailyBriefHold, match="case_review"):
        _decided(day)


def test_an_earlier_open_item_is_never_lost_or_quietly_checked() -> None:
    day = Day().limited()
    day.carried[0] |= {"state": "open_not_checked", "because": "Its lane had no time."}
    said = "1 earlier open item could not be checked again today; still open."
    assert said in _decided(day).limitations
    # Its proof is left out: then it was not checked either.
    day.carried[0] |= {"state": "open_checked"}
    day.item("HB-OLD")["source"]["as_of"] = None
    assert said in _decided(day).limitations
    # Closed with a proof that stands: today's change of that very item.
    day = Day()
    day.carried[0] |= {"state": "closed"}
    day.item("HB-OLD").update(kind="change", review="changed")
    assert _decided(day).disposition is QUALIFIED


@pytest.mark.parametrize(
    ("review", "blocked"),
    [("new", False), ("changed", False), ("unchanged", False), ("known_open", True)],
)
def test_a_finding_that_was_no_open_item_may_change(review: str, blocked: bool) -> None:
    """A risk seen before is not in the register of open items; only `known_open` says it is."""
    day = Day()
    day.item("HB-3")["review"] = review
    made = _decided(day)
    assert made.reasons == (("item_identity:HB-3",) if blocked else ())
    assert (made.disposition is BLOCKED) is blocked


def test_the_same_case_gives_the_same_record_and_a_changed_one_another() -> None:
    day = Day().limited()
    one, two = _decided(day), _decided(day)
    assert one.record == two.record
    day.items[2]["title"] = "Two pile drawings disagree on the length"
    assert _decided(day).record != one.record


# --- P3: meetings --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "given",
    [
        # Before recordings began; and later ones that were not recorded, or not attended.
        {"recording": "not_expected", "because": "Recordings began later.", "records": ["minutes"]},
        {"recording": "not_expected", "because": "It was not recorded.", "records": ["notes"]},
        {"attended": "no", "because": "Regrets were sent.", "records": ["mail"]},
        {"recording": "unknown"},
        {"recording": "unknown", "records": ["notes"], "held": "held"},
        {"recording": "expected", "because": "The recorder ran.", "records": ["transcript"]},
        {"recording": "expected", "because": "Planned.", "held": "cancelled"},
    ],
)
def test_a_missing_recording_alone_is_no_gap(given: dict[str, Any]) -> None:
    day = Day()
    day.meetings.append(meeting("B", **given))
    assert _decided(day).disposition is QUALIFIED


@pytest.mark.parametrize("records", [[], ["notes"], ["partial_transcript"]])
def test_an_expected_recording_that_is_missing_is_a_gap(records: list[str]) -> None:
    day = Day()
    day.meetings.append(
        meeting("B", recording="expected", because="The recorder ran.", records=records)
    )
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert made.disposition is LIMITED
    assert any("Meeting Dock review B: a recording was expected" in t for t in made.limitations)
    assert made.record is not None
    counts = json.loads(made.record)["recordings"]
    assert counts == {"expected": 1, "expected_missing": 1, "not_expected": 0, "unknown": 1}


@pytest.mark.parametrize(
    "given",
    [
        {"recording": "expected"},
        {"held": "cancelled"},
        {"held": "held"},
        {"attended": "yes"},
        {"attended": "no"},
    ],
)
def test_nothing_is_said_of_a_meeting_without_proof(given: dict[str, Any]) -> None:
    day = Day()
    day.meetings.append(meeting("B", **given))
    with pytest.raises(DailyBriefHold, match="case_meeting_said_without_proof"):
        _decided(day)


# --- P4, P5, documents and controls --------------------------------------------------------


def _cell(state: str, *, required: bool, known: int | None, read: int | None) -> dict[str, Any]:
    said = {"name": "the knowledge library", "reason": "It is switched off."}
    return said | {"state": state, "required": required, "known": known, "read": read}


def test_an_unavailable_library_does_not_hide_a_valid_capture() -> None:
    day = Day()
    day.items.append(item("HB-7", "KNOWLEDGE_CAPTURE", "The dive team is free on Friday"))
    cells = day.lanes["KNOWLEDGE_CAPTURE"]["cells"]
    for state in ("not_enrolled", "unavailable", "held", "stale", "optional"):
        cells[1:] = [_cell(state, required=False, known=None, read=None)]
        assert _decided(day).disposition is QUALIFIED
    cells[1:] = [_cell("partial", required=True, known=181, read=179)]
    day.lanes["KNOWLEDGE_CAPTURE"]["because"] = "Two captures could not be read."
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert "HB-7" in {one["id"] for one in made.included}
    assert any("(179 of 181 read)" in text for text in made.limitations)
    # Not switched on is not the same as empty.
    cells[1:] = [_cell("not_enrolled", required=False, known=0, read=0)]
    with pytest.raises(DailyBriefHold, match="case_unavailable_is_not_empty"):
        _decided(day)


def test_a_complete_part_was_read_to_its_end() -> None:
    day = Day()
    day.lanes["DOCUMENTS"]["cells"][0]["read"] = 5
    with pytest.raises(DailyBriefHold, match="case_cells"):
        _decided(day)


def test_a_partial_list_of_signers_touches_only_what_needs_it() -> None:
    """The answer of `daily_authority` for one act decides that act's item, and no other."""
    cutoff = datetime(2027, 2, 9, 7, 45, tzinfo=UTC)
    shown = Source(
        "ent_dana",
        Basis.EXECUTED_INSTRUMENT,
        "Harbor",
        "Delegation",
        datetime(2027, 2, 1, tzinfo=UTC),
        acts=frozenset({"field order"}),
        in_force_from=date(2027, 1, 1),
    )

    def standing(act: str) -> str:
        return resolve(Question("ent_dana", act, "Harbor", DAY, cutoff), [shown]).standing.value

    day = Day().limited()
    day.items += [
        item("HB-8", "ENTITY_RELATIONSHIP", "Dana may sign it", authority=standing("field order")),
        item("HB-9", "ENTITY_RELATIONSHIP", "Dana may sign that", authority=standing("contract")),
    ]
    made = _decided(day)
    assert made.excluded == {"HB-9": "authority_not_shown"}
    assert standing("field order") == Standing.AUTHORIZED


def test_an_exact_original_counts_though_its_index_is_old() -> None:
    day = Day()
    cells = day.lanes["DOCUMENTS"]["cells"]
    cells.append(_cell("stale", required=False, known=None, read=None) | {"name": "the file index"})
    day.item("HB-3").update(needs_current=True, source_current="current")
    assert _decided(day).disposition is QUALIFIED


def test_all_13_measures_stand_with_a_value_or_a_reason() -> None:
    day = Day()
    day.metrics[7] |= {"state": "unavailable", "value": None, "reason": "4 drafts have no class."}
    day.metrics[8]["source"]["as_of"] = None
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert [one["key"] for one in made.metrics] == list(PULSE_KEYS)
    assert [one["key"] for one in made.metrics if one["value"] is None] == list(PULSE_KEYS[7:9])
    said = "2 of the 13 measures are not available"
    assert any(text.startswith(said) for text in made.limitations)
    # A wrong value, a made-up zero, a missing reason, a missing row.
    case, _ = day.build()
    projection, texts = _page(made)
    check_notebook(made, case, projection, texts)
    rows = projection["sections"][0]["blocks"][1]["rows"]
    for at, bad in (
        (7, ["H", "0", "4 drafts have no class."]),
        (7, ["H", "", ""]),
        (7, []),
        (0, ["A", "4", "", "Feb. 8"]),
    ):
        kept, rows[at] = rows[at], bad
        with pytest.raises(DailyBriefHold, match=f"measure_not_shown:{PULSE_KEYS[at]}"):
            check_notebook(made, case, projection, texts)
        rows[at] = kept


def test_a_measure_without_a_value_never_carries_one() -> None:
    day = Day()
    day.metrics[0] |= {"state": "unknown", "value": "0", "reason": "Nobody knows."}
    with pytest.raises(DailyBriefHold, match="case_metrics"):
        _decided(day)


# --- the finished notebook -----------------------------------------------------------------


def _page(decision: Decision) -> tuple[dict[str, Any], list[str]]:
    """The projection's Pulse table and the texts that a careful producer writes."""
    rows = [
        [m["label"], m["value"] or "Not available", m["reason"], "Feb. 8"] for m in decision.metrics
    ]
    places = [f"pulse:{one['key']}" for one in decision.metrics]
    table = {"type": "table", "placements": places, "rows": rows}
    texts = [one["title"] for one in decision.included]
    return {"sections": [{"blocks": [{"type": "text", "text": "Checked."}, table]}]}, texts


def test_the_notebook_shows_what_was_kept_and_nothing_that_was_left_out() -> None:
    day = Day().limited().without("DOCUMENTS")
    case, files = day.build()
    made = decide(case, files)
    projection, texts = _page(made)
    check_notebook(made, case, projection, texts)
    gone = day.item("HB-3")["title"]
    for said, fault in (
        (texts[1:], "item_missing:HB-1"),
        ([*texts, gone], "left_out_item_shown:HB-3"),
    ):
        with pytest.raises(DailyBriefHold, match=fault):
            check_notebook(made, case, projection, said)
    first = projection["sections"][0]["blocks"][0]
    first["text"] = "You owe nothing."
    with pytest.raises(DailyBriefHold, match="all_clear"):
        check_notebook(made, case, projection, texts)
    first["text"] = "Checked."
    projection["sections"][0]["blocks"][1]["rows"][0][1] = "77"
    with pytest.raises(DailyBriefHold, match="measure_not_shown"):
        check_notebook(made, case, projection, texts)


def test_a_blocked_day_has_no_notebook() -> None:
    day = Day()
    _lost(day)
    case, files = day.build()
    made = decide(case, files)
    with pytest.raises(DailyBriefHold, match="blocked_by_the_decision"):
        check_notebook(made, case, *_page(made))


HEADS_READ = {"action_register": "a-7", "pulse_register": "p-7"}
REF = {"report_id": "rep-a", "version_id": "a-8", "version_number": 8, "content_sha256": "0" * 64}
#: The part of the real `reports.update` answer that is read; `test_daily_registers` has all.
ANSWER = {
    "report_id": "rep-a",
    "outcome": "applied",
    "receipt": {"expected_version": 7},
    "version_id": "a-8",
    "version_number": 8,
}
BEFORE = {"version_id": "a-7", "version_number": 7}


def _commits(ref: dict[str, Any], before: object, answer: object) -> None:
    said = {"action_register": {"before": before, "answer": answer}}
    check_commits(HEADS_READ, {"action_register": ref}, said)


def test_a_register_moves_from_the_version_the_day_was_made_on() -> None:
    _commits(REF, BEFORE, ANSWER)
    # One without a change keeps its version, asked for or not.
    kept = REF | BEFORE
    _commits(kept, BEFORE, None)
    _commits(kept, BEFORE, ANSWER | BEFORE | {"outcome": "no_op"})


@pytest.mark.parametrize(
    ("ref", "before", "answer"),
    [
        ({}, {"version_id": "a-6"}, {}),
        ({}, {}, {"receipt": {"expected_version": 6}}),
        ({}, {"version_number": 6}, {}),
        ({}, {"version_number": 6}, {"receipt": {"expected_version": 6}}),
        ({}, {}, {"outcome": "no_op"}),
        ({}, {}, {"outcome": "conflict"}),
        ({}, {}, {"receipt": None}),
        ({}, {}, {"report_id": "rep-b"}),
        ({"version_id": "a-9"}, {}, {}),
        ({"version_number": 9}, {}, {}),
        ({"version_id": "a-7"}, {}, {"version_id": "a-7"}),
    ],
)
def test_a_register_that_moved_in_between_blocks(
    ref: dict[str, Any], before: dict[str, Any], answer: dict[str, Any]
) -> None:
    with pytest.raises(DailyBriefHold, match="register_moved:action_register"):
        _commits(REF | ref, BEFORE | before, ANSWER | answer)


def test_a_register_nobody_speaks_of_blocks() -> None:
    for before, answer in ((None, ANSWER), (BEFORE, None), ({}, None)):
        with pytest.raises(DailyBriefHold, match="register_moved"):
            _commits(REF, before, answer)
    with pytest.raises(DailyBriefHold, match="register_moved"):
        check_commits({}, {"action_register": REF}, {})


def test_the_producers_own_look_must_have_passed_on_this_very_notebook() -> None:
    asked = {"day": DAY, "run_id": RUN, "notebook_sha256": "a" * 64, "pages": 3}
    right = {
        "status": "PASS",
        "operating_date": DAY.isoformat(),
        "run_id": RUN,
        "notebook_sha256": "a" * 64,
        "pages_looked_at": [1, 2, 3],
    }
    check_qa(canonical(right | {"note": "Looked at on a screen."}), **asked)
    for change in (
        {"status": "FAIL"},
        {"status": "PASS_NOT_RUN"},
        {"status": None},
        {"operating_date": "2027-02-08"},
        {"run_id": "ANOTHER"},
        {"notebook_sha256": "b" * 64},
        {"pages_looked_at": [1, 2]},
        {"pages_looked_at": None},
    ):
        with pytest.raises(DailyBriefHold, match=r"qa_not_passed|qa_of_another_notebook"):
            check_qa(canonical(right | change), **asked)
    for data in (b"[]", b"{"):
        with pytest.raises(DailyBriefHold, match="qa_"):
            check_qa(data, **asked)


# --- the producer's own tool ---------------------------------------------------------------


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stored(folder: Path, day: Day) -> tuple[dict[str, Any], daily_qualification.Files]:
    case, files = day.build()
    (folder / "files").mkdir()
    (folder / "out").mkdir()
    (folder / "case.json").write_text(json.dumps(case))
    for name, data in files.held.items():
        (folder / "files" / name).write_bytes(data)
    return case, files


@pytest.mark.parametrize("limited", [False, True])
def test_the_producer_decides_on_real_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], limited: bool
) -> None:
    tool = _script("daily_brief_producer")
    day = Day().limited().without("DOCUMENTS") if limited else Day()
    case, files = _stored(tmp_path, day)
    made = decide(case, files)
    out = tmp_path / "out"
    asked = ["qualify", DAY.isoformat(), "--case", str(tmp_path / "case.json")]
    asked += ["--files", str(tmp_path / "files"), "--out", str(out)]
    assert tool.main(asked) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["disposition"] == made.disposition.value
    record = out / daily_qualification.RECORD_NAME
    assert record.exists() is limited
    if limited:
        assert record.read_bytes() == made.record
    decision = json.loads((out / "DECISION.json").read_text())
    assert decision["ordinary"] == made.ordinary
    assert decision["status"] == ("READY_WITH_LIMITATIONS" if limited else "READY")


def test_there_is_one_product_and_no_step_for_another() -> None:
    """The notebook replaced the HTML and the two PDFs: nothing here makes or checks them."""
    tool = _script("daily_brief_producer")
    with pytest.raises(SystemExit) as usage:
        tool.main(["edition", DAY.isoformat()])
    assert usage.value.code == 2
    day = Day()
    day.items[0]["placement"] = ["html"]
    with pytest.raises(DailyBriefHold, match="case_items"):
        _decided(day)


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "another/1.0"},
        {"disposition": "QUALIFIED"},
        {"ordinary": {"consumer_eligible": True}},
        {"policy": {}},
        {"operating_date": "2027-02-08"},
        {"run_id": "ANOTHER"},
        {"limitations": []},
        {"lanes": {}},
        {"lanes": {"MEETINGS": "complete"}},
        {"lanes": {name: {"usable": True} for name in LANES}},
        {"cutoff_at": "2027-02-09T09:00:00Z"},
        {"cutoff_at": None},
        {"decided_at": "yesterday"},
        {"synthesis": None},
        {"synthesis": {"receipt": {"sha256": "0" * 64}}},
        {"heads": []},
        {"included": []},
        {"extra": 1},
    ],
)
def test_the_worker_takes_only_this_days_private_file(change: dict[str, Any]) -> None:
    made = _decided(Day().without("DOCUMENTS"))
    assert made.record is not None
    assert made.lanes == dict.fromkeys(LANES, "COMPLETE") | {"DOCUMENTS": "ABSENT"}
    receipt = json.loads(made.record)["synthesis"]["receipt"]
    said = {"day": DAY, "run_id": RUN, "limitations": made.limitations, "lanes": made.lanes}
    said |= {"synthesis_sha256": receipt["sha256"], "cutoff": day_times(DAY).cutoff}
    check_record(made.record, **said)
    with pytest.raises(DailyBriefHold, match="another_qualification"):
        check_record(canonical(json.loads(made.record) | change), **said)


def test_two_measures_may_share_a_name() -> None:
    day = Day()
    day.metrics[1]["label"] = day.metrics[0]["label"]
    case, files = day.build()
    made = decide(case, files)
    assert made.disposition is QUALIFIED
    check_notebook(made, case, *_page(made))


def test_the_kit_alone_decides_and_trusts_only_the_real_documents(tmp_path: Path) -> None:
    """In the kit nothing stands in for the two documents: the fictional ones are refused."""
    kit = _script("build_daily_brief_kit")
    kit.build(tmp_path / "kit.zip", fonts=None, revision="r")
    with zipfile.ZipFile(tmp_path / "kit.zip") as archive:
        archive.extractall(tmp_path / "kit")
    _stored(tmp_path, Day())
    tool = str(tmp_path / "kit" / "daily_brief_producer.py")
    asked = ["qualify", DAY.isoformat(), "--case", "case.json", "--files", "files", "--out", "out"]
    command = [sys.executable, "-I", tool, *asked]
    done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)  # noqa: S603
    assert (done.returncode, done.stderr) == (1, "")
    said = json.loads(done.stdout)
    assert said["disposition"] == "BLOCKED"
    assert said["refused"] == ["another_policy", "policy_not_read_back"]
    assert not (tmp_path / "out" / daily_qualification.RECORD_NAME).exists()


@pytest.mark.parametrize("text", ["", "  ", "See cmsg_0123456789abcdef01", "0" * 64])
def test_the_reader_never_sees_a_machine_name(text: str) -> None:
    with pytest.raises(DailyBriefHold, match="case_lanes"):
        _decided(Day().without("DOCUMENTS", reason=text))


def test_a_day_that_my_pa_started_has_its_own_cutoff() -> None:
    """My PA started it at 3:12: nothing of 3:12 or later counts, and 2:45 is not said."""
    start = Start(DAY, datetime(2027, 2, 9, 8, 12, tzinfo=UTC), True, ())
    day = Day()
    day.cutoff = start.cutoff.isoformat()
    day.without("ENTITY_RELATIONSHIP")
    day.item("HB-3")["source"]["available_at"] = "2027-02-09T08:12:00Z"
    day.metrics[8]["source"]["available_at"] = "2027-02-09T08:12:00Z"
    bare = [
        {name: one["source"][name] for name in ("record", "version", "locator")}
        for one in [*day.items, *day.metrics]
        if one.get("lane", "PROJECT_CONTROLS") == "PROJECT_CONTROLS"
    ]
    day.evidence["PROJECT_CONTROLS"] = {"findings": bare}
    made = decide(*day.build(), start)
    assert made.disposition is LIMITED, made.refused
    assert made.excluded["HB-3"] == "readable_only_after_the_cutoff"
    assert [one["state"] for one in made.metrics if one["key"] == PULSE_KEYS[8]] == ["unavailable"]
    said = " ".join(made.limitations)
    assert "Arrival time unknown for 12 measures" in said and "2:45" not in said

    assert made.record is not None
    receipt = json.loads(made.record)["synthesis"]["receipt"]["sha256"]
    told = {"day": DAY, "run_id": RUN, "limitations": made.limitations, "lanes": made.lanes}
    check_record(made.record, **told, synthesis_sha256=receipt, cutoff=start.cutoff)
    with pytest.raises(DailyBriefHold, match="another_qualification"):
        check_record(made.record, **told, synthesis_sha256=receipt, cutoff=day_times(DAY).cutoff)


def test_on_a_day_without_a_finding_that_comes_before_what_was_not_confirmed() -> None:
    night = ("E-mail: late.", "The calendar: late.")
    start = Start(DAY, datetime(2027, 2, 9, 9, tzinfo=UTC), False, night)
    day = Day().quiet()
    day.cutoff = start.cutoff.isoformat()
    made = decide(*day.build(), start)
    assert made.disposition is LIMITED
    assert made.limitations[:3] == (NOTHING_NEW, *night)

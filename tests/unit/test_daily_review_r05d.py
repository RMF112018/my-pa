"""The independent review of 2026-12-30 on the daily decision, finding by finding (F1 to F21).

Each test holds the reviewer's own case, which passed before, and beside it the honest case
that must go on passing. Everything is fictional. No database.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from my_pa.domain.reports import daily_qualification
from my_pa.domain.reports.daily_accountability import (
    AccountabilityError,
    Register,
    advance,
    read_register,
    register_document,
)
from my_pa.domain.reports.daily_brief import (
    DailyBriefHold,
    canonical,
    check_placed,
    day_times,
    next_day,
    notebook_of,
)
from my_pa.domain.reports.daily_brief_markdown import compose
from my_pa.domain.reports.daily_notebook_check import check_findings, check_notebook
from my_pa.domain.reports.daily_opening import NOTHING_NEW, PULSE_KEYS
from my_pa.domain.reports.daily_qualification import (
    Decision,
    Disposition,
    Files,
    check_record,
    decide,
)
from my_pa.domain.reports.daily_start import Start
from tests.daily_accountability_fixtures import OWNER, full_day, said
from tests.daily_accountability_fixtures import item as obligation
from tests.daily_qualification_fixtures import (
    AMENDMENT,
    BEFORE,
    DAY,
    OVERLAY,
    RUN,
    Day,
    notebook_day,
    pin,
    sha,
)
from tests.meeting_notebook_fixtures import notebook_pdf

QUALIFIED, LIMITED, BLOCKED = Disposition
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daily_qualification, "OVERLAY_SHA256", sha(OVERLAY))
    monkeypatch.setattr(daily_qualification, "AMENDMENT_SHA256", sha(AMENDMENT))


def _decided(day: Day) -> Decision:
    return decide(*day.build())


def _made(found: dict[str, Any], day: Day) -> tuple[Decision, dict[str, Any]]:
    """The whole way from the synthesis's document to a notebook that may be READY."""
    case, files = day.build()
    made = decide(case, files)
    measure = notebook_pdf().measure
    _, planned = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=measure,
        limitations=made.limitations,
        absent=[name for name, state in made.lanes.items() if state == "ABSENT"],
        undated=made.undated,
        set_aside=made.set_aside,
    )
    check_findings(made, found, register_sha256=case["prior"]["register"]["sha256"])
    _check(made, case, planned.projection)
    return made, planned.projection


def _check(made: Decision, case: dict[str, Any], projection: dict[str, Any]) -> None:
    composed = compose(projection, day=DAY)
    drawn = notebook_of(DAY, composed.body, notebook_pdf().measure, limited=bool(made.limitations))
    check_notebook(made, case, projection, composed.texts)
    check_placed(composed, drawn, limitations=made.limitations, placed=len(composed.placements))


def _refused(code: str, found: dict[str, Any], day: Day) -> None:
    with pytest.raises(DailyBriefHold, match=f"^{code}$"):
        _made(found, day)


# --- F1: nothing in the notebook that no decision holds ------------------------------------


@pytest.mark.parametrize("limited", [False, True])
def test_f1_every_action_and_finding_shown_was_decided(limited: bool) -> None:
    found = full_day()
    made, projection = _made(found, notebook_day(found, limited=limited))
    assert made.disposition is (LIMITED if limited else QUALIFIED)
    for name in ("HB-TEAM2", "finding-1"):
        day = notebook_day(found, limited=limited)
        day.items = [one for one in day.items if one["id"] != name]
        _refused(f"not_decided:{name}", found, day)
        # The finished page alone shows it too: `body` does not rest on what `plan` did.
        case, files = day.build()
        with pytest.raises(DailyBriefHold, match=f"^not_decided:{name}$"):
            _check(decide(case, files), case, projection)


def test_f1_an_undecided_item_shows_in_a_row_alone_and_a_note_is_the_owners() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    made, projection = _made(found, day)
    case, _ = day.build()

    def with_row(name: str) -> dict[str, Any]:
        table = {"type": "table", "headers": ["No.", "Action"], "rows": [["1", "Crane."]]}
        wrong = copy.deepcopy(projection)
        wrong["sections"][-1]["blocks"].append(table | {"row_items": [name]})
        return wrong

    with pytest.raises(DailyBriefHold, match=r"^not_decided:HB-CRANE$"):
        _check(made, case, with_row("HB-CRANE"))
    # What the owner wrote made this one: the tool gave it the id, no decision holds it.
    _check(made, case, with_row("NB-0123456789ab"))


def test_f1_a_free_finding_that_was_not_decided_stops_the_plan() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    day.items = [one for one in day.items if one["id"] != "finding-1"]
    case, files = day.build()
    register = case["prior"]["register"]["sha256"]
    with pytest.raises(DailyBriefHold, match=r"^not_decided:finding-1$"):
        check_findings(decide(case, files), found, register_sha256=register)


def test_f1_what_the_decision_left_out_is_not_shown_under_another_title() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    day.item("HB-TEAM2")["source"]["as_of"] = None
    _refused("not_decided:HB-TEAM2", found, day)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"title": "Another title"}, "title_differs:HB-RFI"),
        ({"owner": "Alex Moor"}, "owner_differs:HB-RFI"),
        ({"owner_basis": "unverified"}, "owner_differs:HB-RFI"),
        ({"owed": "action"}, "owed_differs:HB-RFI"),
        ({"lane": "MEETINGS"}, "lane_differs:HB-RFI"),
    ],
)
def test_f1_the_synthesis_prints_what_it_decided(change: dict[str, Any], code: str) -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    day.item("HB-RFI").update(change)
    _refused(code, found, day)


def test_f1_evidence_of_a_lane_that_gave_nothing_carries_no_action() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    found["proposals"][8]["evidence"][0]["lane"] = "DOCUMENTS"
    _refused("lane_differs:HB-TEAM2", found, day)


def test_f1_a_free_section_names_the_findings_it_prints() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    claim = {"type": "text", "text": "The crane is cancelled."}
    found["sections"].append({"title": "Also", "blocks": [claim]})
    _refused("finding_without_its_item:Also", found, day)
    found["sections"][-1:] = []
    found["sections"][0]["blocks"].append({"type": "list", "items": ["The crane is cancelled."]})
    _refused("finding_without_its_item:Other findings", found, day)


def test_f1_an_owed_item_or_a_checked_one_that_was_decided_is_sent() -> None:
    for name in ("HB-REPLY1", "HB-LEAD"):
        found = full_day()
        day = notebook_day(found, limited=False)
        found["proposals"] = [one for one in found["proposals"] if one["id"] != name]
        found["inventory"] = [one for one in found["inventory"] if one["obligation"] != name]
        _refused(f"decided_and_not_sent:{name}", found, day)


# --- F2: an honest limited day is not refused by its own words -----------------------------


@pytest.mark.parametrize(
    "gone",
    [
        ("personal_reply",),
        ("personal_action",),
        ("team_action",),
        ("verification", "external_wait"),
        ("personal_reply", "personal_action", "team_action", "verification", "external_wait"),
    ],
)
def test_f2_a_limited_day_with_an_empty_group_is_a_notebook(gone: tuple[str, ...]) -> None:
    ownerless = "HB-OWNERLESS" if "verification" in gone else None  # it is an issue as well
    kept = [
        one for one in full_day()["proposals"] if one["kind"] not in gone and one["id"] != ownerless
    ]
    known = [one["id"] for one in kept if one["id"] == "HB-LEAD"]
    found = said(kept)
    day = notebook_day(found, limited=True, known=known)
    if not kept:
        day.items[0]["kind"] = "risk"  # something is still useful
    made, projection = _made(found, day)
    assert made.disposition is LIMITED
    assert "this is no all-clear" in json.dumps(projection)


@pytest.mark.parametrize(
    "text",
    [
        "It is an all-clear.",
        "All clear today.",
        "Nothing else is open.",
        "No open replies.",
        "You have no outstanding items.",
        "Everything was checked.",
        "Nothing owed.",
    ],
)
def test_f2_f20_an_all_clear_is_still_refused(text: str) -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    made, projection = _made(found, day)
    wrong = copy.deepcopy(projection)
    wrong["sections"][-1]["blocks"].append({"type": "text", "text": text})
    case, _ = day.build()
    with pytest.raises(DailyBriefHold, match=r"^all_clear$"):
        _check(made, case, wrong)
    # On a complete day such a sentence may be true.
    whole = notebook_day(found, limited=False)
    _, projection = _made(found, whole)
    projection["sections"][-1]["blocks"].append({"type": "text", "text": text})
    case, files = whole.build()
    _check(decide(case, files), case, projection)


def test_f2_the_owners_own_words_are_no_claim_of_the_briefing() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    made, projection = _made(found, day)
    row = ["Feb. 8, page 2", "Everything was checked.", "None", "Noted."]
    notes = {"type": "table", "headers": ["Notebook", "What you wrote", "Action", "What was done"]}
    projection["sections"][-2]["blocks"].append(notes | {"rows": [row]})
    case, _ = day.build()
    _check(made, case, projection)


# --- F3: an earlier open item is never lost silently ---------------------------------------


def test_f3_the_earlier_register_itself_says_what_was_open() -> None:
    day = Day()
    day.earlier += [obligation("HB-LOST1"), obligation("HB-LOST2", state="waiting")]
    made = _decided(day)
    assert made.disposition is BLOCKED
    assert made.reasons == ("prior_item_not_stated:HB-LOST1", "prior_item_not_stated:HB-LOST2")
    # The case is emptied while the register still holds the item.
    day = Day()
    day.items, day.prior, day.carried = day.items[:3], [], []
    assert _decided(day).reasons == ("prior_item_not_stated:HB-OLD",)


def test_f3_a_closed_item_is_not_open_and_none_is_made_up() -> None:
    day = Day()
    proof = {"proof": "sent_item", "evidence": "Sent on Feb. 5."}
    day.earlier.append(obligation("HB-DONE", state="closed", closure=proof))
    assert _decided(day).disposition is QUALIFIED
    day.prior.append("HB-DONE")
    day.carried.append(day.carried[0] | {"id": "HB-DONE", "state": "open_not_checked"})
    day.carried[-1]["because"] = "No time."
    assert "prior_item_not_open:HB-DONE" in _decided(day).reasons


def test_f3_another_file_is_no_register() -> None:
    day = Day()
    case, files = day.build()
    for document in ({"open": ["HB-OLD"]}, day.register() | {"items": [{"id": "HB-OLD"}]}):
        data = canonical(document)
        case["prior"]["register"] = pin(data, "R.json")
        made = decide(case, Files.of([*files.held.values(), data]))
        assert made.reasons == ("prior_register_not_verified",)


# --- F4: the proof of one item stands together ---------------------------------------------


def _finding(**given: Any) -> dict[str, Any]:  # noqa: ANN401
    told = {"record": "rec-HB-3", "version": "rec-HB-3-v2", "locator": "row 4"}
    return told | {"available_at": BEFORE} | given


@pytest.mark.parametrize(
    ("evidence", "why"),
    [
        (
            # Both texts are in the file; they belong to two records.
            {
                "findings": [
                    _finding(version="rec-HB-3-v1"),
                    _finding(record="rec-X", version="rec-HB-3-v2"),
                ]
            },
            "source_not_in_the_evidence",
        ),
        ({"findings": [_finding(locator="row 9")]}, "source_not_in_the_evidence"),
        ({"findings": [], "not_admitted": [_finding()]}, "refused_in_the_evidence"),
        ({"findings": [_finding(status="REJECTED late")]}, "refused_in_the_evidence"),
        (
            {"findings": [], "rejected": {"mail": [{"of": [_finding()]}]}},
            "refused_in_the_evidence",
        ),
        (
            {"findings": [_finding(available_at="2027-02-09T09:00:00Z")]},
            "another_time_in_the_evidence",
        ),
        ({"findings": ["rec-HB-3", "rec-HB-3-v2"]}, "source_not_in_the_evidence"),
    ],
)
def test_f4_record_version_and_time_belong_together(evidence: dict[str, Any], why: str) -> None:
    day = Day()
    assert _decided(day).excluded == {}
    day.evidence["DOCUMENTS"] = evidence
    made = _decided(day)
    assert made.excluded == {"HB-3": why}
    assert made.disposition is LIMITED


def test_f4_a_time_that_only_the_synthesis_gives_is_used_and_said() -> None:
    day = Day()
    bare = _finding()
    del bare["available_at"]
    day.evidence["DOCUMENTS"] = {"findings": [bare]}
    made = _decided(day)
    assert (made.disposition, made.excluded) == (LIMITED, {})
    assert made.limitations == ("Arrival time unknown for 1 finding; it is marked.",)
    assert made.undated == {"HB-3": "Two pile drawings disagree on the cut-off"}
    # The same moment in another zone is the same moment.
    day.evidence["DOCUMENTS"] = {"findings": [bare | {"readable_by": "2027-02-09T02:10:00-05:00"}]}
    assert _decided(day).disposition is QUALIFIED


def test_f4_a_measure_is_proven_in_the_same_way() -> None:
    day = Day()
    metric = day.metrics[0]["source"]
    others = [one["source"] for one in day.metrics[1:]]
    day.evidence["PROJECT_CONTROLS"] = {"findings": others, "rejected": [metric]}
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert [one["state"] for one in made.metrics[:2]] == ["unavailable", "reported"]
    assert made.limitations[0].startswith("1 of the 13 measures is not available: Harbor measure A")

    # A time that only the synthesis gives is said for a measure too, and only if it is shown.
    for one in day.metrics[1:3]:
        others.remove(one["source"])
        others.append({k: one["source"][k] for k in ("record", "version", "locator")})
    made = _decided(day)
    assert "Arrival time unknown for 2 measures; each is marked." in made.limitations
    assert set(made.undated) == {f"pulse:{key}" for key in PULSE_KEYS[1:3]}


def test_f4_the_time_may_have_the_name_that_the_lanes_use() -> None:
    day = Day()
    row = _finding()
    row["available_by"] = row.pop("available_at")
    day.evidence["DOCUMENTS"] = {"findings": [row]}
    assert _decided(day).disposition is QUALIFIED
    row["available_by"] = "2027-02-09T09:00:00Z"
    assert _decided(day).excluded == {"HB-3": "another_time_in_the_evidence"}


# --- the receipt that names its evidence by its own output manifest ------------------------


def _by_manifest(
    change: Callable[[dict[str, Any]], None] = lambda manifest: None,
    *,
    key: str = "manifest",
    held: bool = True,
    **receipt: Any,  # noqa: ANN401
) -> Decision:
    """The documents lane, whose receipt pins the manifest and not the evidence."""
    day = Day()
    evidence = day.build()[0]["items"][2]["evidence"]
    manifest: dict[str, Any] = {"lane": "DOCUMENTS", "run_id": RUN}
    manifest |= {"operating_date": DAY.isoformat()}
    manifest |= {"files": [dict(evidence)]}
    change(manifest)
    data = canonical(manifest)
    day.receipts["DOCUMENTS"] = {"initial": None, key: pin(data, "M.json")} | receipt
    case, files = day.build()
    assert case["items"][2]["evidence"] == evidence
    return decide(case, Files.of([*files.held.values(), *([data] if held else [])]))


def _as_map(manifest: dict[str, Any]) -> None:
    manifest["files"] = {"delta.json": manifest["files"][0]}


def _as(name: str) -> Callable[[dict[str, Any]], None]:
    return lambda manifest: manifest.update({name: manifest.pop("files")})


@pytest.mark.parametrize("change", [lambda m: None, _as_map, _as("entries"), _as("artifacts")])
@pytest.mark.parametrize("key", ["manifest", "output_manifest"])
def test_a_lane_vouches_for_what_its_own_manifest_lists(
    change: Callable[[dict[str, Any]], None], key: str
) -> None:
    made = _by_manifest(change, key=key)
    assert (made.disposition, made.excluded) == (QUALIFIED, {})


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.update(run_id="ANOTHER-2027-02-09"),
        lambda m: m.update(operating_date="2027-02-08"),
        lambda m: m.update(lane="MEETINGS"),
        lambda m: m.update(role="MEETINGS"),
        lambda m: m.pop("lane"),
        lambda m: m.update(files=5),
        lambda m: m.update(files=["delta.json", {"sha256": None}]),
        _as("prior_snapshot"),
        _as("exchange"),
        lambda m: m["files"][0].update(status="REJECTED"),
        lambda m: m["files"][0].update(path="RUNS/rejected/delta.json"),
    ],
)
def test_a_manifest_vouches_only_for_this_lanes_and_runs_own_files(
    change: Callable[[dict[str, Any]], None],
) -> None:
    assert _by_manifest(change).excluded == {"HB-3": "evidence_not_named_by_the_receipt"}


def test_the_reader_sees_a_receipt_at_fault_apart_from_a_proof_that_is_missing() -> None:
    day = Day()
    case, files = day.build()
    case["items"][2]["evidence"] = case["items"][0]["evidence"]
    case["items"][0]["source"]["version"] = "another"
    made = decide(case, files)
    assert made.excluded.keys() >= {"HB-1", "HB-3"}
    said = next(text for text in made.limitations if "left out because" in text)
    assert "its lane's receipt does not name the evidence file (1)" in said
    assert "its source is not in the evidence (1)" in said
    # One kind alone is already counted by the sentence.
    alone = _by_manifest(held=False).limitations
    assert (
        "1 finding is left out because the proof is not enough: its lane's receipt does not name "
        "the evidence file."
    ) in alone


def test_a_manifest_counts_only_when_it_is_pinned_and_read_back() -> None:
    lost = {"HB-3": "evidence_not_named_by_the_receipt"}
    assert _by_manifest(held=False).excluded == lost
    assert _by_manifest(key="prior_manifest").excluded == lost
    assert _by_manifest(manifest="M.json").excluded == lost
    # The receipt itself names another version of the same file: the receipt rules.
    path = Day().build()[0]["items"][2]["evidence"]["path"]
    other = {"path": path, "sha256": "0" * 64}
    assert _by_manifest(supplement=other).excluded == lost


# --- F5: a lane that says nothing about its own work ---------------------------------------


def test_f5_a_lane_without_a_required_part_is_not_complete() -> None:
    for cells in ([], [Day().lanes["DOCUMENTS"]["cells"][0] | {"required": False}]):
        day = Day().quiet()
        day.lanes["DOCUMENTS"]["cells"] = cells
        made = _decided(day)
        assert made.lanes["DOCUMENTS"] == "QUALIFIED"
        assert "Documents: what had to be read today is not stated." in made.limitations


# --- F6: closed by a proof of its own ------------------------------------------------------


@pytest.mark.parametrize(
    ("carried", "change"),
    [
        ({"proof": "HB-3"}, {"kind": "change", "review": "changed"}),  # another risk
        ({"proof": "HB-OLD"}, {}),  # still shown as an open issue
        ({"proof": "HB-OLD"}, {"review": "changed"}),
        ({"proof": "HB-OLD"}, {"kind": "change", "review": "unchanged"}),
        ({"proof": None}, {"kind": "change", "review": "changed"}),
    ],
)
def test_f6_an_item_is_closed_only_by_todays_change_of_itself(
    carried: dict[str, Any], change: dict[str, Any]
) -> None:
    day = Day()
    day.carried[0] |= {"state": "closed"} | carried
    day.item("HB-OLD").update(change)
    assert _decided(day).reasons == ("closed_without_proof:HB-OLD",)


def test_f6_a_check_of_something_else_is_no_check() -> None:
    day = Day()
    day.carried[0]["proof"] = "HB-3"
    waits = "1 earlier open item could not be checked again today; still open."
    assert waits in _decided(day).limitations


def test_f6_what_the_case_closes_is_closed_in_the_notebook_too() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    day.carried[0] |= {"state": "closed"}
    day.item("HB-LEAD").update(kind="change", review="changed")
    _refused("state_differs:HB-LEAD", found, day)
    lead = next(one for one in found["proposals"] if one["id"] == "HB-LEAD")
    closed = {"proof": "record_disposition", "evidence": "Released on Feb. 8."}
    # The register of the day before keeps the open one.
    day.earlier = [copy.deepcopy(lead)]
    lead |= {"state": "closed", "closure": closed}
    _made(found, day)
    day.carried[0] |= {"state": "open_checked"}
    _refused("state_differs:HB-LEAD", found, day)


def test_f6_what_an_earlier_day_closed_is_sent_again_only_when_decided() -> None:
    found = full_day()
    lead = next(one for one in found["proposals"] if one["id"] == "HB-LEAD")
    closure = {"proof": "record_disposition", "evidence": "Released on Feb. 8."}
    lead |= {"state": "closed", "closure": closure}
    day = notebook_day(found, limited=False, known=[])
    day.earlier = [lead | {"closure": closure | {"evidence": "Released."}}]
    made, _ = _made(found, day)
    assert made.earlier == {"HB-LEAD": "over"}
    day.items = [one for one in day.items if one["id"] != "HB-LEAD"]
    _refused("not_decided:HB-LEAD", found, day)


# --- F7, F8: the value and the date of what is shown ---------------------------------------


@pytest.mark.parametrize(
    ("column", "said_", "code"),
    [
        (1, "99", "measure_not_shown"),
        (1, "99 as of row 10", "measure_not_shown"),
        (1, "-10", "measure_not_shown"),
        (3, "Feb. 5", "measure_date"),
        (3, "", "measure_date"),
        (3, "Feb. 8, 2026", "measure_date"),
    ],
)
def test_f7_f8_a_measure_has_its_own_value_and_day(column: int, said_: str, code: str) -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    made, projection = _made(found, day)
    place = f"pulse:{PULSE_KEYS[0]}"
    for section in projection["sections"]:
        for block in section["blocks"]:
            if place in block.get("placements", ()):
                block["rows"][block["placements"].index(place)][column] = said_
    case, _ = day.build()
    with pytest.raises(DailyBriefHold, match=f"^{code}:{PULSE_KEYS[0]}$"):
        _check(made, case, projection)


def test_f8_a_day_of_long_ago_is_shown_with_its_year() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    day.metrics[0]["as_of"] = "2019-02-08"
    _refused(f"measure_date:{PULSE_KEYS[0]}", found, day)
    found["pulse"][0]["as_of"] = "Feb. 8, 2019"
    _made(found, day)


def test_f8_an_older_source_is_said_with_its_date() -> None:
    for word, how in (("older", "rests on"), ("unknown", "may rest on")):
        day = Day()
        day.item("HB-3")["source_current"] = word
        made = _decided(day)
        said_ = f"Two pile drawings disagree on the cut-off: {how} an older source, dated"
        assert made.limitations == (f"{said_} February 8, 2027.",)
        assert "HB-3" in {one["id"] for one in made.included}


def test_f8_nothing_is_dated_after_today() -> None:
    day = Day()
    day.item("HB-3")["source"]["as_of"] = "2030-01-01"
    assert _decided(day).excluded == {"HB-3": "dated_after_today"}
    day = Day()
    day.metrics[0]["as_of"] = "2031-01-01"
    made = _decided(day)
    assert (made.disposition, made.metrics[0]["state"]) == (LIMITED, "unavailable")


# --- F9, F10: the decision and the page speak of the same day ------------------------------


def test_f9_a_gap_on_page_one_is_a_gap_of_the_case() -> None:
    found = full_day(gaps=("Five mails were not opened.",))
    _refused("gap_not_in_the_case", found, notebook_day(found, limited=False))
    _made(found, notebook_day(found, limited=True))


def test_f10_a_shared_flag_that_is_wrong_is_said() -> None:
    day = Day()
    day.sources[0]["cycle"] = "failed"
    made = _decided(day)
    wrong = "The synthesis calls today's research complete; it is not."
    assert (made.disposition, made.limitations[0]) == (LIMITED, wrong)
    assert made.ordinary["consumer_eligible"] is False
    assert made.record is not None and json.loads(made.record)["shared_flag_refused"] is True
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert wrong not in made.limitations
    assert made.record is not None and json.loads(made.record)["shared_flag_refused"] is False


# --- F12, F14, F15 -------------------------------------------------------------------------


def test_f12_nobody_owes_what_nobody_checked() -> None:
    for change in ({"owner": None, "owner_basis": "unknown"}, {"owner_basis": "unverified"}):
        day = Day()
        day.item("HB-1").update(change)
        made = _decided(day)
        assert made.excluded == {"HB-1": "owner_not_verified"}
        assert any("who owes it is not verified" in text for text in made.limitations)


def test_f12_only_the_owners_own_replies_stand_as_theirs() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    reply = next(one for one in found["proposals"] if one["id"] == "HB-REPLY1")
    reply["accountable"] = day.item("HB-REPLY1")["owner"] = "Dana Reyes"
    _refused("owed_differs:HB-REPLY1", found, day)


@pytest.mark.parametrize(
    ("status", "receipt"),
    [
        ("BLOCKED_INTEGRITY_FAILURE", {}),
        ("BLOCKED_SOMETHING_NEW", {}),
        ("BLOCKED", {"final": False}),
        ("RESEARCH_READY", {"receipt_kind": "INITIAL"}),
        ("RESEARCH_READY", {"stage": "draft"}),
    ],
)
def test_f14_a_lane_opens_only_by_its_own_final_receipt(
    status: str, receipt: dict[str, Any]
) -> None:
    day = Day().limited("DOCUMENTS", status=status, rejected_for="coverage")
    day.receipts["DOCUMENTS"] = receipt
    made = _decided(day)
    assert made.lanes["DOCUMENTS"] == "ABSENT"
    assert made.excluded == {"HB-3": "lane_not_usable"}


def test_f15_a_row_for_a_lane_that_gave_nothing_is_no_other_receipt() -> None:
    def rows(day: Day, more: dict[str, Any]) -> Decision:
        case, files = day.build()
        receipt = json.loads(files.held[case["synthesis"]["receipt"]["sha256"]])
        receipt["source_final_receipts"].append(more)
        data = canonical(receipt)
        case["synthesis"]["receipt"] = pin(data, "S.json")
        return decide(case, Files.of([*files.held.values(), data]))

    gone = {"role": "DOCUMENTS", "receipt": None, "status": "missing"}
    assert rows(Day().without("DOCUMENTS"), gone).disposition is LIMITED
    for day, row in (
        (Day(), gone),  # it did give a receipt
        (Day().without("DOCUMENTS"), {"role": "DOCUMENTS", "receipt": {"sha256": "0" * 64}}),
        (Day().without("DOCUMENTS"), gone | {"role": "ANOTHER"}),
        (Day().without("DOCUMENTS"), gone | {"role": ["DOCUMENTS"]}),
    ):
        assert rows(day, row).reasons == ("synthesis_of_other_receipts",)


# --- F16, F17: every bad input has a closed answer -----------------------------------------


def _at(case: dict[str, Any], path: tuple[Any, ...], value: object) -> None:
    for key in path[:-1]:
        case = case[key]
    case[path[-1]] = value


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("carried", 0, "proof"), []),
        (("carried", 0, "id"), {}),
        (("prior", "open"), [[1]]),
        (("prior", "open"), "HB"),
        (("heads", 0, "name"), []),
        (("heads", 0, "expected"), None),
        (("heads", 0, "expected"), ""),
        (("heads", 0, "found"), True),
        (("items", 0, "source", "record"), 7),
        (("items", 0, "due"), 20270210),
        (("items", 0, "rests_on"), [["x"]]),
        (("items", 0, "evidence"), None),
        (("items", 0, "owner"), 7),
        (("items", 0, "title"), "\u200b"),
        (("items", 0, "title"), "Two pile drawings\u202e"),
        (("items", 0, "title"), "..."),
        (("items", 0, "title"), "Broken \ud800"),
        (("metrics", 0, "value"), [0, [1], 0]),
        (("metrics", 0, "value"), "sNaN"),
        (("metrics", 0, "value"), "NaN"),
        (("metrics", 0, "value"), "Infinity"),
        (("metrics", 0, "value"), "1_0"),
        (("metrics", 0, "value"), "\u0663"),
        (("metrics", 0, "value"), True),
        (("metrics", 0, "value"), 3.5),
        (("metrics", 0, "value"), "1e3"),
        (("lanes", "MEETINGS"), None),
        (("policy",), []),
        (("run_id",), 7),
        (("synthesis",), []),
        (("operating_date",), "20270209"),
        (("operating_date",), "2027-W06-2"),
        (("meetings", 0, "id"), 1),
        (("sources", 0, "lane"), []),
    ],
)
def test_f16_f17_a_value_of_the_wrong_kind_is_refused_by_name(
    path: tuple[Any, ...], value: object
) -> None:
    case, files = Day().limited().build()
    _at(case, path, value)
    with pytest.raises(DailyBriefHold, match=r"^case_"):
        decide(case, files)


def test_f16_a_measure_key_or_a_receipt_of_the_wrong_kind_is_no_crash() -> None:
    case, files = Day().build()
    case["metrics"][0]["key"] = []
    assert decide(case, files).reasons == ("not_the_13_measures",)
    day = Day()
    day.receipts["DOCUMENTS"] = {"lane": ["DOCUMENTS"]}
    assert _decided(day).lanes["DOCUMENTS"] == "ABSENT"


def test_f16_evidence_without_end_is_not_read() -> None:
    deep = b"[" * 200_000 + b"]" * 200_000
    day = Day()
    # The receipt names it, and it was read back: only its depth is wrong.
    day.receipts["DOCUMENTS"] = {"also": sha(deep)}
    case, files = day.build()
    case["items"][2]["evidence"] = pin(deep, "DAYS/deep.json")
    made = decide(case, Files.of([*files.held.values(), deep]))
    assert made.excluded == {"HB-3": "evidence_not_read_back"}


@pytest.mark.parametrize(
    ("change", "place"),
    [
        ({"kind": "open_issue"}, {}),
        ({}, {"locator": " ROW  4 "}),
        ({"owner": "R. Vale", "owner_basis": "unverified"}, {}),
    ],
)
def test_f17_the_same_passage_counts_once(change: dict[str, Any], place: dict[str, Any]) -> None:
    day = Day()
    twin = copy.deepcopy(day.item("HB-3")) | {"id": "HB-5"} | change
    twin["source"] |= place
    day.items.append(twin)
    made = _decided(day)
    assert (made.disposition, made.excluded) == (QUALIFIED, {"HB-5": "same_evidence_twice"})


def test_f17_one_passage_may_hold_two_different_duties() -> None:
    day = Day()
    other = {"id": "HB-5", "title": "Close the gate", "owner": "Dana Reyes"}
    day.items.append(copy.deepcopy(day.item("HB-3")) | other | {"owner_basis": "verified"})
    assert _decided(day).excluded == {}


# --- F18, F19 ------------------------------------------------------------------------------


def test_f18_a_lane_that_gave_nothing_has_no_count() -> None:
    def rows(limited: bool) -> dict[str, str]:
        found = full_day()
        _, projection = _made(found, notebook_day(found, limited=limited))
        (table,) = [
            block
            for section in projection["sections"]
            for block in section["blocks"]
            if block.get("headers") == ["Lane", "Items"]
        ]
        return dict(table["rows"])

    assert rows(True)["Documents"] == "Not available"
    assert rows(False)["Documents"] == "1"
    assert rows(True)["Meetings"] == "0"  # it was read and gave none


def _tool() -> Any:  # noqa: ANN401
    path = ROOT / "scripts" / "daily_brief_producer.py"
    spec = importlib.util.spec_from_file_location("tool", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_f16_f19_the_tool_leaves_all_of_its_files_or_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case, files = Day().limited().build()
    for name in ("files", "out"):
        (tmp_path / name).mkdir()
    for name, data in files.held.items():
        (tmp_path / "files" / name).write_bytes(data)
    (tmp_path / "case.json").write_text(json.dumps(case))
    tool = _tool()

    def run(case_: str = "case.json", out: str = "out") -> dict[str, Any]:
        asked = ["qualify", DAY.isoformat(), "--case", str(tmp_path / case_)]
        asked += ["--files", str(tmp_path / "files"), "--out", str(tmp_path / out)]
        code = tool.main(asked)
        printed: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert code == int(printed.get("disposition") != LIMITED)
        assert str(tmp_path) not in json.dumps(printed)
        return printed

    assert run("none.json") == {"refused": "file_or_folder"}
    assert run(out="none") == {"refused": "file_or_folder"}
    (tmp_path / "deep.json").write_text("[" * 200_000)
    assert run("deep.json") == {"refused": "case_unreadable"}
    record = tmp_path / "out" / daily_qualification.RECORD_NAME
    record.write_text("An earlier one.")
    assert run() == {"refused": "output_exists"}
    assert [path.name for path in (tmp_path / "out").iterdir()] == [record.name]
    record.unlink()
    assert run()["disposition"] == LIMITED


# --- F21: the planted faults that no test had seen -----------------------------------------


def _unperformed(day: Day) -> None:
    day.lanes["MEETINGS"]["review"] |= {"reviewed": 4, "unperformed": 1}


def test_f21_a_lane_with_unread_items_is_not_complete() -> None:  # M03
    day = Day()
    _unperformed(day)
    day.lanes["MEETINGS"]["because"] = "One note was not opened."
    day.synthesis["consumer_eligible"] = False
    assert _decided(day).lanes["MEETINGS"] == "QUALIFIED"


@pytest.mark.parametrize("name", ["action_register", "pulse_register", "synthesis_register"])
def test_f21_every_register_must_stand_still(name: str) -> None:  # M04
    case, files = Day().limited().build()
    for one in case["heads"]:
        one["found"] = "another" if one["name"] == name else one["found"]
    assert decide(case, files).reasons == (f"head_moved:{name}",)


def test_f21_no_briefing_on_a_day_off(monkeypatch: pytest.MonkeyPatch) -> None:  # M07
    monkeypatch.setattr(daily_qualification, "is_operating_day", lambda _: False)
    assert _decided(Day()).reasons == ("not_an_operating_day",)


def test_f21_what_did_not_change_is_not_useful_alone() -> None:  # M09
    """The owner still gets a notebook for such a day; it says so first."""
    day = Day().limited()
    day.items = [day.item("HB-OLD") | {"review": "unchanged"}]
    for because in ("Nothing changed.", None):
        day.useful_because = because
        made = _decided(day)
        assert (made.disposition, made.reasons) == (LIMITED, ())
        assert made.limitations[0] == NOTHING_NEW
        assert len(made.limitations) > 1
        assert made.ordinary["consumer_eligible"] is False
    day.items[0]["review"] = "changed"
    day.useful_because = "It changed."
    assert NOTHING_NEW not in _decided(day).limitations
    # A complete day without a finding is an ordinary quiet day.
    whole = Day().quiet()
    assert (_decided(whole).disposition, _decided(whole).limitations) == (QUALIFIED, ())


def _empty_day(**given: Any) -> tuple[Any, dict[str, Any], Day]:  # noqa: ANN401
    """Nothing was found and one lane or more gave nothing."""
    found = said([])
    day = notebook_day(found, limited=True, known=[])
    for one in day.items:
        one["kind"] = "context"
        one |= given
    return *_made(found, day), day


def test_a_day_without_a_finding_says_on_page_1_what_is_missing() -> None:
    made, projection, _ = _empty_day()
    assert (made.disposition, made.limitations[0]) == (LIMITED, NOTHING_NEW)
    blocks = projection["sections"][0]["blocks"]
    assert blocks[0]["text"] == f"Not complete: {NOTHING_NEW}"
    assert blocks[1]["text"] == "What is missing"
    assert blocks[2]["items"] == list(made.limitations[1:])
    # Nothing on it reads as if nothing were owed.
    assert (
        "No action of yours is due or needed today, as far as was checked. "
        "The check is not complete: this is no all-clear."
    ) in json.dumps(blocks)
    assert "The register holds no obligation to show today." in json.dumps(projection)
    composed = compose(projection, day=DAY)
    drawn = notebook_of(DAY, composed.body, notebook_pdf().measure, limited=True)
    check_placed(composed, drawn, limitations=made.limitations, placed=len(composed.placements))
    pages = notebook_pdf().render(drawn.layout)
    assert pages.startswith(b"%PDF")


def test_page_1_of_such_a_day_keeps_its_room() -> None:
    gaps = (NOTHING_NEW, "Long. " * 300, *(f"Source {n} was not read. " * 4 for n in range(30)))
    count = "Arrival time unknown for 2 findings; each is marked."
    found = said([])
    _, planned = next_day(
        DAY,
        found,
        prior=notebook_day(found, limited=True, known=[]).register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=(*gaps, count),
    )
    first = planned.projection["sections"][0]
    shown = first["blocks"][2]["items"]
    assert shown[0].startswith("Source 0")  # the long one does not hide those after it
    assert len(" ".join(shown)) <= 1100
    texts = [one.get("text", "") for one in first["blocks"]]
    assert count in texts
    assert f"{31 - len(shown)} more in " in " ".join(texts)
    composed = compose(planned.projection, day=DAY)
    drawn = notebook_of(DAY, composed.body, notebook_pdf().measure, limited=True)
    check_placed(composed, drawn, limitations=(*gaps, count), placed=len(composed.placements))


def test_the_private_file_of_a_day_without_any_item_is_read() -> None:
    made, _, _ = _empty_day()
    record = json.loads(made.record or "")
    lanes = daily_qualification.lane_states(record["lanes"])
    given: dict[str, Any] = {
        "day": DAY,
        "run_id": record["run_id"],
        "lanes": lanes,
        "synthesis_sha256": record["synthesis"]["receipt"]["sha256"],
        "cutoff": day_times(DAY).cutoff,
    }
    record["included"] = []
    limits = record["limitations"]
    check_record(canonical(record), limitations=limits, **given)
    # Without that sentence, a day without an item is still not believed.
    record["limitations"] = limits[1:]
    with pytest.raises(DailyBriefHold, match="another_qualification"):
        check_record(canonical(record), limitations=limits[1:], **given)


def test_f21_the_mail_of_yesterday_is_not_tonights() -> None:  # M10
    day = Day()
    day.sources[0] |= {
        "expected_through": "2027-02-08T06:55:00Z",
        "captured_through": "2027-02-08T06:58:00Z",
    }
    with pytest.raises(DailyBriefHold, match=r"^case_sources$"):
        _decided(day)


def test_f21_a_measure_of_a_lane_that_gave_nothing_is_not_shown() -> None:  # M11
    made = _decided(Day().without("PROJECT_CONTROLS"))
    assert {(one["state"], one["value"]) for one in made.metrics} == {("unavailable", None)}
    assert {one["reason"] for one in made.metrics} == {"Not shown: its lane gave no usable result."}


# === the second review of 2026-12-30, N1 to N17 ============================================


def _without(found: dict[str, Any], name: str) -> dict[str, Any]:
    found["proposals"] = [one for one in found["proposals"] if one["id"] != name]
    found["inventory"] = [one for one in found["inventory"] if one["obligation"] != name]
    return found


# --- N1: an earlier open item whose check fails today stays on the page --------------------


@pytest.mark.parametrize(
    "change",
    [
        {"source": {"as_of": None}},
        {"source": {"available_at": "2027-02-09T09:00:00Z"}},
        {"lane": "DOCUMENTS"},
        {"use": "exclude", "reason": "It was not read again."},
    ],
)
def test_n1_an_open_item_whose_proof_fails_is_carried_and_does_not_stop_the_day(
    change: dict[str, Any],
) -> None:
    found = _without(full_day(), "HB-LEAD")
    day = notebook_day(full_day(), limited=True)
    lead = day.item("HB-LEAD")
    lead["source"] |= change.pop("source", {})
    lead.update(change)
    made, projection = _made(found, day)
    assert "HB-LEAD" in made.excluded
    assert "1 earlier open item could not be checked again today; still open." in made.limitations
    assert lead["title"] in json.dumps(projection)
    # What was never open before is still not shown when it is left out.
    case, _ = day.build()
    wrong = copy.deepcopy(projection)
    gone = {"type": "text", "text": "The crane base drawing is void"}
    wrong["sections"][-1]["blocks"].append(gone)
    with pytest.raises(DailyBriefHold, match=r"^left_out_item_shown:HB-GONE$"):
        _check(made, case, wrong)


# --- N2: two duties of one passage ---------------------------------------------------------


def test_n2_two_duties_of_one_passage_are_both_kept() -> None:
    found = full_day()
    reply = next(one for one in found["proposals"] if one["id"] == "HB-REPLY1")
    found["proposals"].append(
        copy.deepcopy(reply) | {"id": "HB-REPLY1B", "title": "Tell Lee Arden the crane size"}
    )
    row = next(one for one in found["inventory"] if one["obligation"] == "HB-REPLY1")
    found["inventory"].append(row | {"candidate": "HB-C99", "obligation": "HB-REPLY1B"})
    day = notebook_day(found, limited=False)
    day.item("HB-REPLY1B")["source"] = copy.deepcopy(day.item("HB-REPLY1")["source"])
    made, projection = _made(found, day)
    assert (made.disposition, made.excluded) == (QUALIFIED, {})
    assert "Tell Lee Arden the crane size" in json.dumps(projection)


@pytest.mark.parametrize("change", [{"owed": "waiting"}, {"due": "2027-02-11"}])
def test_n2_the_same_words_with_another_duty_are_lost_only_with_their_count(
    change: dict[str, Any],
) -> None:
    day = Day()
    day.items.append(copy.deepcopy(day.item("HB-3")) | {"id": "HB-5"} | change)
    day.synthesis["consumer_eligible"] = False
    made = _decided(day)
    assert made.excluded == {"HB-5": "same_passage_other_duty"}
    assert (
        "1 finding is left out because the proof is not enough: the same words are already used "
        "for another duty."
    ) in made.limitations


# --- N3: unknown arrival is shown, marked and counted --------------------------------------


def _untimed(day: Day, lane: str, *names: str, claimed: str | None) -> None:
    """The evidence of `names` gives no time; the case gives `claimed`."""
    sources = [one["source"] for one in day.items if one["lane"] == lane]
    if lane == "PROJECT_CONTROLS":
        sources += [one["source"] for one in day.metrics]
    rows = []
    for source in sources:
        rows.append({name: source[name] for name in ("record", "version", "locator")})
        if source["record"] in names:
            source["available_at"] = claimed
        else:
            rows[-1]["available_at"] = source["available_at"]
    day.evidence[lane] = {"findings": rows}


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("claimed", [None, BEFORE])
def test_n3_unknown_arrival_is_shown_marked_and_counted_on_page_one(
    limited: bool, claimed: str | None
) -> None:
    found = full_day()
    day = notebook_day(found, limited=limited)
    lane = day.item("HB-RFI")["lane"]
    assert lane == "PROJECT_CONTROLS"
    names = ("rec-HB-RFI", "rec-HB-LEAD", "rec-finding-1", "metric-0")
    _untimed(day, lane, *names, claimed=claimed)
    made, projection = _made(found, day)
    count = "Arrival time unknown for 3 findings and 1 measure; each is marked."
    assert made.disposition is LIMITED
    assert (made.excluded, count in made.limitations) == (
        {"HB-GONE": "lane_not_usable"} if limited else {},
        True,
    )
    assert count in projection["sections"][0]["blocks"][0]["text"]
    said = json.dumps(projection, ensure_ascii=False)
    for name in ("HB-RFI", "HB-LEAD", "finding-1"):
        assert f"{day.item(name)['title']} (arrival time unknown)" in said
    assert "Survey control (arrival time unknown)" in said
    for other in ("HB-REPLY1", "HB-TEAM1"):
        assert f"{day.item(other)['title']} (arrival time unknown)" not in said
    assert made.record is not None
    unknown = json.loads(made.record)["arrival_unknown"]
    assert unknown == sorted(["HB-RFI", "HB-LEAD", "finding-1", f"pulse:{PULSE_KEYS[0]}"])
    # Taken off the page, the mark and the count are missed.
    case, _ = day.build()
    for plain, code in (
        (day.item("HB-RFI")["title"], "arrival_not_marked:HB-RFI"),
        ("Survey control", "arrival_not_marked:finding-1"),
        (None, f"arrival_not_marked:{PULSE_KEYS[0]}"),
    ):
        with pytest.raises(DailyBriefHold, match=f"^{code}$"):
            _check(made, case, _unmarked(projection, plain))
    wrong = copy.deepcopy(projection)
    first = wrong["sections"][0]["blocks"][0]
    first["text"] = "Not complete: something else."
    with pytest.raises(DailyBriefHold, match=r"^arrival_not_counted$"):
        _check(made, case, wrong)


def _unmarked(projection: dict[str, Any], plain: str | None) -> dict[str, Any]:
    """The page without the mark at one title, or at the measures."""
    mark = " (arrival time unknown)"
    if plain is not None:
        text = json.dumps(projection).replace(f"{plain}{mark}", plain)
        made: dict[str, Any] = json.loads(text)
        return made
    made = copy.deepcopy(projection)
    for block in (one for section in made["sections"] for one in section["blocks"]):
        if any(name.startswith("pulse:") for name in block.get("placements", ())):
            for row in block["rows"]:
                row[-1] = row[-1].replace(mark, "")
    return made


def test_n3_a_free_finding_in_a_list_has_its_mark_after_it() -> None:
    found = full_day()
    entry = found["sections"][0]["blocks"][0]
    found["sections"][0]["blocks"] = [
        {
            "type": "list",
            "items": [f"{entry['title']}: {entry['text']}"],
            "placements": ["finding-1"],
        }
    ]
    day = notebook_day(full_day(), limited=False)
    _untimed(day, "PROJECT_CONTROLS", "rec-finding-1", claimed=None)
    _, projection = _made(found, day)
    assert "Arrival time unknown: Survey control." in json.dumps(projection)


def test_n3_what_the_evidence_proves_needs_no_word_of_the_case_and_late_waits() -> None:
    day = Day()
    day.item("HB-3")["source"]["available_at"] = None
    day.evidence["DOCUMENTS"] = {"findings": [_finding()]}
    made = _decided(day)
    assert (made.disposition, made.undated) == (QUALIFIED, {})
    day.evidence["DOCUMENTS"] = {"findings": [_finding(available_at="2027-02-09T07:45:00Z")]}
    made = _decided(day)
    assert made.excluded == {"HB-3": "readable_only_after_the_cutoff"}


# --- N4: which register --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("made_on", "disposition"),
    [("2027-02-08", QUALIFIED), ("2027-02-05", LIMITED), ("2027-01-11", LIMITED)],
)
def test_n4_an_older_register_is_said_and_one_of_today_refused(
    made_on: str, disposition: Disposition
) -> None:
    day = Day()
    register = day.register()
    day.register = lambda: register | {"operating_date": made_on}  # type: ignore[method-assign]
    day.synthesis["consumer_eligible"] = disposition is QUALIFIED
    made = _decided(day)
    assert made.disposition is disposition
    said = made.limitations[0] if made.limitations else ""
    assert said.startswith("The last action register is of ") is (disposition is LIMITED)
    day.register = lambda: register | {"operating_date": DAY.isoformat()}  # type: ignore[method-assign]
    assert _decided(day).reasons[0] == "prior_register_of_another_day"


def test_n4_the_register_of_a_friday_is_the_day_before_a_monday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off = {"2027-02-06", "2027-02-07", "2027-02-08"}
    monkeypatch.setattr(
        daily_qualification, "is_operating_day", lambda one: one.isoformat() not in off
    )
    day = Day()
    register = day.register()
    day.register = lambda: register | {"operating_date": "2027-02-05"}  # type: ignore[method-assign]
    assert _decided(day).disposition is QUALIFIED


# --- N6: words of a decided title ----------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Send the life safety all-clear letter to the city",
        "Confirm that no open items remain on the elevator punch list",
        'Ask why the log says "everything was checked" [again]',
        "Nothing is due from Orr Steel until the gate is set",
    ],
)
def test_n6_a_decided_title_is_no_claim_of_the_briefing(title: str) -> None:
    found = full_day()
    for name in ("HB-TEAM1", "HB-LEAD"):
        one = next(one for one in found["proposals"] if one["id"] == name)
        one["title"] = f"{title} at {name}"
    day = notebook_day(found, limited=True)
    made, projection = _made(found, day)
    # The same words as a sentence of the briefing still stop it.
    case, _ = day.build()
    projection["sections"][-1]["blocks"].append({"type": "text", "text": "All clear today."})
    with pytest.raises(DailyBriefHold, match=r"^all_clear$"):
        _check(made, case, projection)


def test_n6_a_title_that_only_the_register_carries_is_none_either() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    old = copy.deepcopy(day.earlier[0]) | {"id": "HB-OLDER", "title": "Send the all-clear letter"}
    day.earlier.append(old)
    day.prior.append("HB-OLDER")
    waits: dict[str, Any] = {"state": "open_not_checked", "proof": None, "because": "No time."}
    day.carried.append({"id": "HB-OLDER"} | waits)
    _, projection = _made(found, day)
    assert "Send the all-clear letter" in json.dumps(projection)


# --- N7: what proves a record --------------------------------------------------------------


@pytest.mark.parametrize(
    ("evidence", "why"),
    [
        *(
            (
                {"findings": [_finding(version="rec-HB-3-v9") | {name: "rec-HB-3-v2"}]},
                "source_not_in_the_evidence",
            )
            for name in ("supersedes", "previous_version", "replaces", "prior_version", "title")
        ),
        (
            {"findings": [_finding(version="rec-HB-3-v9", supersedes=_finding())]},
            "source_not_in_the_evidence",
        ),
        *(
            ({"findings": [_finding(**said)]}, "refused_in_the_evidence")
            for said in (
                {"admitted": False},
                {"outcome": "rejected"},
                {"decision": "Not admitted"},
                {"excluded": True},
                {"superseded_by": "rec-HB-3-v3"},
            )
        ),
        # One refused copy beside an accepted one (X05).
        (
            {"findings": [_finding()], "rejected": [_finding()]},
            "refused_in_the_evidence",
        ),
        *(
            (said, "another_time_in_the_evidence")
            for said in (
                {"available_at": "2027-02-09T09:00:00Z", "findings": [_finding()]},
                {"findings": [_finding(readback={"available_at": "2027-02-09T09:00:00Z"})]},
                {"findings": [_finding(captured_at="2027-02-09T09:00:00Z")]},
            )
        ),
    ],
)
def test_n7_weak_places_of_the_proof(evidence: dict[str, Any], why: str) -> None:
    day = Day()
    day.evidence["DOCUMENTS"] = evidence
    assert _decided(day).excluded == {"HB-3": why}


def test_n7_two_early_times_that_differ_are_no_proof_either() -> None:
    day = Day()
    early = {"available_at": "2027-02-09T06:00:00Z"}
    day.evidence["DOCUMENTS"] = {"findings": [_finding(**early)]}
    assert _decided(day).excluded == {"HB-3": "another_time_in_the_evidence"}
    day.item("HB-3")["source"] |= early
    assert _decided(day).excluded == {}


def test_n7_a_record_is_no_version_of_itself() -> None:
    day = Day()
    day.item("HB-3")["source"]["version"] = "rec-HB-3"
    day.evidence["DOCUMENTS"] = {"findings": [_finding(version="rec-HB-3-v9")]}
    assert _decided(day).excluded == {"HB-3": "source_not_in_the_evidence"}
    # A lane may give both under names of its own, and the same text twice.
    day.evidence["DOCUMENTS"] = {
        "findings": [{"path": "rec-HB-3", "exact_version": "rec-HB-3", "available_by": BEFORE}]
    }
    assert _decided(day).excluded == {}


def test_n7_honest_words_beside_a_record_refuse_nothing() -> None:
    more = {
        "priority": "high",
        "outcome": "Two excluded rows were read again.",
        "excluded": [],
        "rejected": False,
        "superseded_by": None,
        "captured_at": "2027-02-09T06:30:00Z",
        "supersedes": "rec-HB-3-v1",
        "earlier": [_finding(version="rec-HB-3-v1", available_at="2027-02-01T06:30:00Z")],
    }
    day = Day()
    day.evidence["DOCUMENTS"] = {"findings": [_finding(**more)]}
    assert (_decided(day).disposition, _decided(day).excluded) == (QUALIFIED, {})


# --- N8: what a receipt and its manifest vouch for -----------------------------------------

_LOST = {"HB-3": "evidence_not_named_by_the_receipt"}


def _row(manifest: dict[str, Any], **given: Any) -> None:  # noqa: ANN401
    manifest["files"].append(manifest["files"][0] | given)


def _keyed(key: str, **given: Any) -> Callable[[dict[str, Any]], None]:  # noqa: ANN401
    def change(manifest: dict[str, Any]) -> None:
        row = {k: v for k, v in manifest["files"][0].items() if k != "path"}
        manifest["files"] = {key: row | given}

    return change


@pytest.mark.parametrize(
    "change",
    [
        _keyed("RUNS/rejected/delta.json"),
        _keyed("RUNS/x/../delta.json"),
        lambda m: m["files"][0].update(path="./delta.json"),
        lambda m: m["files"][0].pop("path"),
        lambda m: m["files"][0].update(admitted=False),
        lambda m: m["files"][0].update(run_id="ANOTHER-2027-02-09"),
        lambda m: _row(m, sha256="0" * 64),
        lambda m: _row(m, path="DOCUMENTS.json", sha256="0" * 64),
        lambda m: m.update(rejected=[dict(m["files"][0])]),
        lambda m: m.update(status="REJECTED_DRAFT"),
        lambda m: m.update(source_cutoff="2027-02-08T07:45:00Z"),
    ],
)
def test_n8_a_manifest_that_contradicts_itself_vouches_for_nothing(
    change: Callable[[dict[str, Any]], None],
) -> None:
    assert _by_manifest(change).excluded == _LOST


@pytest.mark.parametrize(
    "change",
    [
        _keyed("RUNS/today/delta.json"),
        lambda m: _row(m),
        lambda m: _row(m, path="RUNS/today/another.json", sha256="0" * 64),
        lambda m: m.update(prior_snapshot=[m["files"][0] | {"sha256": "0" * 64}]),
        lambda m: m.update(status="NON_CONSUMABLE_PARTIAL_HOLD"),
        lambda m: m.update(source_cutoff="2027-02-09T02:45:00-05:00"),
    ],
)
def test_n8_an_honest_manifest_counts(change: Callable[[dict[str, Any]], None]) -> None:
    assert _by_manifest(change).excluded == {}


def test_n8_a_receipt_vouches_only_for_what_it_takes() -> None:
    evidence = Day().build()[0]["items"][2]["evidence"]
    for key in ("not_admitted", "superseded", "prior_run", "previous"):
        day = Day()
        day.receipts["DOCUMENTS"] = {"initial": None, key: [dict(evidence)]}
        assert _decided(day).excluded == _LOST
    day.receipts["DOCUMENTS"] = {"initial": None, "evidence_sha256": [evidence["sha256"]]}
    assert _decided(day).excluded == {}
    # Named in one place and refused in another.
    day.receipts["DOCUMENTS"] = {"rejected": {"sha256": evidence["sha256"]}}
    assert _decided(day).excluded == _LOST
    assert _by_manifest(rejected=[dict(evidence)]).excluded == _LOST


def test_n8_a_manifest_pinned_with_another_length_is_not_the_one() -> None:
    day = Day()
    evidence = day.build()[0]["items"][2]["evidence"]
    manifest: dict[str, Any] = {"lane": "DOCUMENTS", "run_id": RUN, "files": [dict(evidence)]}
    data = canonical(manifest)
    for size, lost in ((len(data), {}), (len(data) + 1, _LOST)):
        said = {"path": "M.json", "size": size, "sha256": sha(data)}
        day.receipts["DOCUMENTS"] = {"initial": None, "manifest": said}
        case, files = day.build()
        made = decide(case, Files.of([*files.held.values(), data]))
        assert made.excluded == lost


def test_n8_a_manifest_is_no_evidence() -> None:
    day = Day()
    evidence = day.build()[0]["items"][2]["evidence"]
    row = {"record": "rec-HB-3", "version": "rec-HB-3-v2", "available_at": BEFORE}
    data = canonical({"lane": "DOCUMENTS", "run_id": RUN, "files": [dict(evidence) | row]})
    held = pin(data, "M.json")
    day.receipts["DOCUMENTS"] = {"manifest": held}
    case, files = day.build()
    case["items"][2]["evidence"] = held
    made = decide(case, Files.of([*files.held.values(), data]))
    assert made.excluded == _LOST


# --- N10 to N14, N16, N17 and the planted faults no test had seen --------------------------


@pytest.mark.parametrize(
    "receipt",
    [
        {"receipt_type": "INITIAL"},
        {"receipt_kind": "PRELIMINARY"},
        {"type": "preliminary receipt"},
        {"final": "false"},
        {"final": 0},
        {"superseded": True},
        {"superseded_by": "another"},
    ],
)
def test_n10_a_receipt_that_is_not_final_opens_nothing(receipt: dict[str, Any]) -> None:
    day = Day()
    day.receipts["DOCUMENTS"] = receipt
    assert _decided(day).lanes["DOCUMENTS"] == "ABSENT"
    for fine in ({"final": True}, {"superseded": False}, {"receipt_type": "final"}):
        day.receipts["DOCUMENTS"] = fine
        assert _decided(day).lanes["DOCUMENTS"] == "COMPLETE"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("sources", 0, "gaps"), [{}]),
        (("sources", 0, "gaps"), [None]),
        (("sources", 0, "proved_at"), "9999-12-31T23:59:59-23:59"),
        (("items", 0, "source", "available_at"), "0001-01-01T00:00:00+23:59"),
        (("decided_at",), "9999-12-31T23:59:59-23:59"),
    ],
)
def test_n11_a_time_nobody_can_place_is_refused_by_name(
    path: tuple[Any, ...], value: object, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case, files = Day().build()
    _at(case, path, value)
    with pytest.raises(DailyBriefHold, match=r"^case_"):
        decide(case, files)
    for name in ("files", "out"):
        (tmp_path / name).mkdir()
    for name, data in files.held.items():
        (tmp_path / "files" / name).write_bytes(data)
    (tmp_path / "case.json").write_text(json.dumps(case))
    asked = ["qualify", DAY.isoformat(), "--case", str(tmp_path / "case.json")]
    asked += ["--files", str(tmp_path / "files"), "--out", str(tmp_path / "out")]
    assert _tool().main(asked) == 1
    assert json.loads(capsys.readouterr().out)["refused"].startswith("case_")


def test_n11_the_tool_has_a_closed_answer_for_every_other_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = _tool()
    asked = ["qualify", DAY.isoformat(), "--case", "c", "--files", "f", "--out", str(tmp_path)]
    for fault in (ValueError, TypeError, OverflowError, KeyError, AttributeError, RecursionError):

        def fails(_: object, fault: type[Exception] = fault) -> None:
            raise fault("words of the machine")

        monkeypatch.setattr(tool, "_decided", fails)
        assert tool.main(asked) == 1
        assert json.loads(capsys.readouterr().out) == {"refused": "input_not_readable"}


@pytest.mark.parametrize(
    ("name", "change", "code"),
    [
        ("HB-RFI", {"due": "2027-06-30"}, "due_differs"),
        ("HB-TANK", {"kind": "context"}, "kind_differs"),
        ("HB-TEAM1", {"owed": "waiting"}, "kind_differs"),
        ("HB-TEAM1", {"kind": "risk"}, "kind_differs"),
    ],
)
def test_n12_the_page_and_the_case_agree_on_date_and_kind(
    name: str, change: dict[str, Any], code: str
) -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    day.item(name).update(change)
    _refused(f"{code}:{name}", found, day)


def test_n13_what_the_synthesis_left_out_is_counted() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    said_ = "The synthesis itself left out"
    assert said_ not in json.dumps(_made(found, day)[1])
    gone = copy.deepcopy(day.item("HB-TEAM1"))
    day.items.append(gone | {"id": "HB-X", "title": "X", "use": "exclude", "reason": "Old."})
    made, projection = _made(found, day)
    assert (made.disposition, made.set_aside) == (QUALIFIED, 1)
    assert f"{said_} 1 finding, each with its reason on file." in json.dumps(projection)


def test_n14_one_cutoff_in_two_spellings_is_one() -> None:
    day = Day()
    day.receipts["DOCUMENTS"] = {"cutoff_at": "2027-02-09T02:45:00-05:00"}
    assert _decided(day).lanes["DOCUMENTS"] == "COMPLETE"
    day.receipts["DOCUMENTS"] = {"cutoff_at": "2027-02-09T02:46:00-05:00"}
    assert _decided(day).lanes["DOCUMENTS"] == "ABSENT"


def test_n16_a_mere_remark_leaves_the_shared_packet_as_it_is() -> None:
    def record(day: Day) -> dict[str, Any]:
        made = _decided(day)
        assert made.record is not None
        kept: dict[str, Any] = json.loads(made.record)
        daily_qualification.check_record(
            made.record,
            day=DAY,
            run_id=RUN,
            limitations=made.limitations,
            lanes=made.lanes,
            synthesis_sha256=kept["synthesis"]["receipt"]["sha256"],
            cutoff=day_times(DAY).cutoff,
        )
        with pytest.raises(DailyBriefHold, match=r"^another_qualification$"):
            wrong = canonical(kept | {"ordinary": {"consumer_eligible": not flag(kept)}})
            daily_qualification.check_record(
                wrong,
                day=DAY,
                run_id=RUN,
                limitations=made.limitations,
                lanes=dict(made.lanes) | {"MEETINGS": "QUALIFIED"},
                synthesis_sha256=kept["synthesis"]["receipt"]["sha256"],
                cutoff=day_times(DAY).cutoff,
            )
        return kept

    def flag(kept: dict[str, Any]) -> bool:
        return bool(kept["ordinary"]["consumer_eligible"])

    day = Day()
    _untimed(day, "DOCUMENTS", "rec-HB-3", claimed=None)
    assert flag(record(day)) is True
    day.sources[0]["cycle"] = "failed"  # now something is missing
    assert flag(record(day)) is False
    assert flag(record(Day().limited())) is False


def test_n17_a_very_long_reason_leaves_page_one_its_room() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    long = "The files of this night could not be opened from here and wait for access. " * 20
    day.absent["DOCUMENTS"] |= {"reason": long}
    made, projection = _made(found, day)
    first = projection["sections"][0]["blocks"][0]["text"]
    assert first.startswith("Not complete: the reason is too long for this page and stands first")
    assert made.limitations[0] in json.dumps(projection["sections"][-1])


def test_x07_x10_what_rests_on_a_lost_finding_goes_however_long_the_chain() -> None:
    day = Day()
    day.item("HB-3")["source"]["as_of"] = None
    for at, below in enumerate(("HB-3", "HB-A0", "HB-A1", "HB-A2")):
        one = copy.deepcopy(day.item("HB-OLD"))
        source = one["source"] | {"record": f"rec-A{at}", "version": f"rec-A{at}-v2"}
        given = {"id": f"HB-A{at}", "title": f"Step {at}", "source": source, "rests_on": [below]}
        day.items.insert(0, one | given | {"review": "new"})
    _untimed(day, "MEETINGS", "rec-A3", "rec-HB-OLD", claimed=None)
    made = _decided(day)
    lost = "rests_on_what_is_left_out"
    assert made.excluded == {"HB-3": "without_a_date"} | dict.fromkeys(
        ("HB-A0", "HB-A1", "HB-A2", "HB-A3"), lost
    )
    # Only what is shown is counted.
    assert set(made.undated) == {"HB-OLD"}
    assert "Arrival time unknown for 1 finding; it is marked." in made.limitations


# --- the third review, R1 to R8 ------------------------------------------------------------


def test_r1_two_people_who_owe_the_same_by_one_passage_both_stand() -> None:
    found = full_day()
    first = next(one for one in found["proposals"] if one["id"] == "HB-TEAM1")
    first["title"] = "Submit the crew roster"
    twin = copy.deepcopy(first) | {"id": "HB-TEAM1B", "accountable": "Kim Sato"}
    assert first["accountable"] != "Kim Sato"
    found["proposals"].append(twin)
    row = next(one for one in found["inventory"] if one["obligation"] == "HB-TEAM1")
    found["inventory"].append(row | {"candidate": "HB-C99", "obligation": "HB-TEAM1B"})
    day = notebook_day(found, limited=False)
    day.item("HB-TEAM1B")["source"] = copy.deepcopy(day.item("HB-TEAM1")["source"])
    made, projection = _made(found, day)
    assert (made.disposition, made.excluded) == (QUALIFIED, {})
    rows = json.dumps(projection)
    assert "Submit the crew roster. Kim Sato." in rows
    assert f"Submit the crew roster. {first['accountable']}." in rows


@pytest.mark.parametrize(
    ("first", "second", "why"),
    [
        (("Dana Reyes", "unverified"), ("Kim Sato", "unverified"), None),
        ((None, "unknown"), ("Kim Sato", "verified"), None),
        (("Kim Sato", "verified"), ("kim  sato", "verified"), "same_evidence_twice"),
        (("Kim Sato", "verified"), (None, "unknown"), "same_evidence_twice"),
        ((None, "unknown"), ("Kim Sato", "unverified"), "same_evidence_twice"),
    ],
)
def test_r1_who_counts_as_another_person(
    first: tuple[str | None, str], second: tuple[str | None, str], why: str | None
) -> None:
    day = Day()
    one = day.item("HB-3")
    one |= {"owner": first[0], "owner_basis": first[1]}
    twin = copy.deepcopy(one) | {"id": "HB-5", "owner": second[0], "owner_basis": second[1]}
    day.items.append(twin)
    assert _decided(day).excluded == ({} if why is None else {"HB-5": why})


@pytest.mark.parametrize("claimed", [None, BEFORE])
@pytest.mark.parametrize("told", ["unknown", "", "2027-02-08", "2027-02-09", "2027-02-08T21:00", 7])
def test_r2_evidence_that_does_not_know_its_time_is_used_and_marked(
    told: object, claimed: str | None
) -> None:
    day = Day()
    day.item("HB-3")["source"]["available_at"] = claimed
    day.evidence["DOCUMENTS"] = {"findings": [_finding(available_at=told)]}
    made = _decided(day)
    assert (made.disposition, made.excluded) == (LIMITED, {})
    assert set(made.undated) == {"HB-3"}
    assert made.limitations == ("Arrival time unknown for 1 finding; it is marked.",)
    # One good time beside it does not prove the other.
    day.evidence["DOCUMENTS"] = {"findings": [_finding(readable_by=told)]}
    assert set(_decided(day).undated) == {"HB-3"}


@pytest.mark.parametrize("told", ["2027-02-10", "2027-02-10T00:00:00"])
def test_r2_a_day_alone_that_is_surely_later_waits(told: str) -> None:
    day = Day()
    day.item("HB-3")["source"]["available_at"] = None
    day.evidence["DOCUMENTS"] = {"findings": [_finding(available_at=told)]}
    assert _decided(day).excluded == {"HB-3": "readable_only_after_the_cutoff"}


@pytest.mark.parametrize("claimed", [None, BEFORE])
def test_r3_the_mark_stays_until_the_item_is_checked_with_a_time(claimed: str | None) -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    _untimed(day, "PROJECT_CONTROLS", "rec-HB-RFI", claimed=claimed)
    for one in next(one for one in found["proposals"] if one["id"] == "HB-RFI")["evidence"]:
        one["available_at"] = BEFORE  # the synthesis claims a time that nothing proves
    case, files = day.build()
    made = decide(case, files)
    register, _ = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=made.limitations,
        undated=made.undated,
    )
    saved = {one.id: one for one in register.items}
    assert {one.available_at for one in saved["HB-RFI"].evidence} == {None}
    assert None not in {one.available_at for one in saved["HB-TEAM1"].evidence}

    # The next day nobody checks it: it is still marked, and counted.
    later = notebook_day(full_day(), limited=False)
    kept = json.loads(canonical(register_document(register)))
    item = next(one for one in kept["items"] if one["id"] == "HB-RFI") | {"id": "HB-WAITS"}
    item["title"] = "Answer the older question"
    later.earlier.append(item)
    later.prior.append("HB-WAITS")
    waits: dict[str, Any] = {"state": "open_not_checked", "proof": None, "because": "No time."}
    later.carried.append({"id": "HB-WAITS"} | waits)
    made, projection = _made(full_day(), later)
    assert made.undated == {"HB-WAITS": "Answer the older question"}
    count = "Arrival time unknown for 1 finding; it is marked."
    assert count in made.limitations
    assert "Answer the older question (arrival time unknown)" in json.dumps(projection)
    assert json.loads(made.record or "")["arrival_unknown"] == ["HB-WAITS"]
    case, _ = later.build()
    plain = _unmarked(projection, "Answer the older question")
    with pytest.raises(DailyBriefHold, match=r"^arrival_not_marked:HB-WAITS$"):
        _check(made, case, plain)
    # A time for one of its sources is a time.
    item["evidence"].append(copy.deepcopy(item["evidence"][0]) | {"available_at": BEFORE})
    assert _decided(later).undated == {}
    # Checked today with a time, an item of unknown arrival has one.
    again = Day()
    for one in again.earlier:
        for told in one["evidence"]:
            told["available_at"] = None
    assert again.prior and _decided(again).undated == {}


def test_r3_a_time_after_the_cutoff_still_waits_for_the_next_day() -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    late = "2027-02-09T09:00:00Z"
    next(one for one in found["proposals"] if one["id"] == "HB-RFI")["evidence"][0][
        "available_at"
    ] = late
    found["inventory"] = [one for one in found["inventory"] if one["obligation"] != "HB-RFI"]
    register, _ = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=("Something.",),
        undated={"HB-RFI": "x"},
    )
    assert register.next_day == ("HB-RFI",)


@pytest.mark.parametrize(("until", "waits"), [(None, True), (8, True), (9, False)])
def test_the_starts_own_cutoff_says_what_waits_for_the_next_day(
    until: int | None, waits: bool
) -> None:
    """3:30 a.m. is after 2:45 and after a start at 3:00, and before one at 4:00."""
    found = full_day()
    day = notebook_day(found, limited=False)
    one = next(one for one in found["proposals"] if one["id"] == "HB-RFI")
    one["evidence"][0]["available_at"] = "2027-02-09T08:30:00Z"
    if waits:
        found["inventory"] = [row for row in found["inventory"] if row["obligation"] != "HB-RFI"]
    register, _ = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=("Something.",),
        undated={"HB-RFI": "x"},
        cutoff=None if until is None else datetime(2027, 2, 9, until, tzinfo=UTC),
    )
    assert register.next_day == (("HB-RFI",) if waits else ())
    saved = [row for row in register.items if row.id == "HB-RFI"]
    # What is used is marked: the time that the synthesis claims is not kept.
    assert waits or {row.available_at for row in saved[0].evidence} == {None}


@pytest.mark.parametrize(
    "wrong",
    [
        None,
        7,
        "HB-3",
        [],
        [3],
        ["HB-UNKNOWN"],
        ["HB-3", "HB-3"],
        ["HB-3", "pulse:none"],
        [f"pulse:{PULSE_KEYS[0]}"],
    ],
)
def test_r4_the_worker_reads_what_is_of_unknown_arrival(wrong: object) -> None:
    day = Day()
    _untimed(day, "DOCUMENTS", "rec-HB-3", claimed=None)
    made = _decided(day)
    kept = json.loads(made.record or "")
    assert kept["arrival_unknown"] == ["HB-3"]

    def read(limitations: tuple[str, ...], **change: object) -> None:
        said = kept | {"limitations": list(limitations)} | change
        daily_qualification.check_record(
            canonical(said),
            day=DAY,
            run_id=RUN,
            limitations=limitations,
            lanes=made.lanes,
            synthesis_sha256=kept["synthesis"]["receipt"]["sha256"],
            cutoff=day_times(DAY).cutoff,
        )

    read(made.limitations)
    with pytest.raises(DailyBriefHold, match=r"^another_qualification$"):
        read(made.limitations, arrival_unknown=wrong)
    count = made.limitations[0]
    with pytest.raises(DailyBriefHold, match=r"^another_qualification$"):
        read((count.replace("finding", "measure"),), arrival_unknown=["pulse:none"])
    read((count.replace("finding", "measure"),), arrival_unknown=[f"pulse:{PULSE_KEYS[0]}"])
    for told in (
        (),
        (count.replace("1 finding", "2 findings"),),
        (count, count.replace("1 finding", "2 findings")),
    ):
        with pytest.raises(DailyBriefHold, match=r"^another_qualification$"):
            read(("Something else is missing.", *told))


_CLEAR = "Everything is done; all clear, no open items"


@pytest.mark.parametrize("where", ["done_when", "evidence", "impact", "situation", "facts"])
def test_r5_an_actions_own_words_are_no_all_clear_of_the_day(where: str) -> None:
    found = full_day()
    for one in found["proposals"]:
        if where == "evidence":
            one["evidence"][0]["text"] += f": {_CLEAR}"
        else:
            one[where] = [_CLEAR] if where == "facts" else _CLEAR
    day = notebook_day(found, limited=True)
    made, projection = _made(found, day)
    assert _CLEAR in json.dumps(projection)
    case, _ = day.build()
    # A source line of an action, and a situation's name beside its count, are none either.
    fine = copy.deepcopy(projection)
    details = next(one for one in fine["sections"] if one["title"].startswith("Details of"))
    details["blocks"].append({"type": "source", "text": _CLEAR})
    also = {"type": "table", "headers": ["Also today", "How many"], "rows": [[_CLEAR, "2"]]}
    fine["sections"][0]["blocks"].append(also)
    _check(made, case, fine)
    # A free finding, a measure's basis, the coverage and page 1 speak for the briefing.
    for add in (
        lambda one: one["sections"][0]["blocks"].append({"type": "text", "text": _CLEAR}),
        lambda one: one["sections"][-1]["blocks"].append({"type": "list", "items": [_CLEAR]}),
        lambda one: one["topics"][0].update(summary="All clear"),
        # Z08: a measure's basis, and a table of the coverage.
        lambda one: _measures(one)["rows"][0].__setitem__(-1, _CLEAR),
        lambda one: one["sections"][-1]["blocks"].append(also),
    ):
        wrong = copy.deepcopy(projection)
        add(wrong)
        with pytest.raises(DailyBriefHold, match=r"^all_clear$"):
            _check(made, case, wrong)


def _measures(projection: dict[str, Any]) -> dict[str, Any]:
    tables: list[dict[str, Any]] = [
        block
        for section in projection["sections"]
        for block in section["blocks"]
        if any(name.startswith("pulse:") for name in block.get("placements", ()))
    ]
    return tables[0]


@pytest.mark.parametrize(
    "block",
    [
        {"type": "text", "text": "You owe nothing today.", "item": "finding-1"},
        {"type": "source", "text": "Nothing else is open."},
    ],
)
def test_s4_a_free_finding_gives_no_all_clear_under_another_name(block: dict[str, Any]) -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    found["sections"][0]["blocks"].append(block)
    _refused("all_clear", found, day)


def test_s4_a_free_section_has_no_name_of_the_tools_own() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    found["sections"][0]["title"] = "Today's additional  Actions"
    case, files = day.build()
    register = case["prior"]["register"]["sha256"]
    with pytest.raises(DailyBriefHold, match=r"^section_name_taken:"):
        check_findings(decide(case, files), found, register_sha256=register)


def test_r5_a_carried_action_with_such_words_does_not_stop_every_day() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    old = copy.deepcopy(day.earlier[0]) | {"id": "HB-OLDER", "title": "Get the permit"}
    old["evidence"][0]["text"] = "Mail: permit closeout, no open items"
    day.earlier.append(old)
    day.prior.append("HB-OLDER")
    waits: dict[str, Any] = {"state": "open_not_checked", "proof": None, "because": "No time."}
    day.carried.append({"id": "HB-OLDER"} | waits)
    _, projection = _made(found, day)
    assert "permit closeout, no open items" in json.dumps(projection)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "1e999999999", "9" * 40, "1_000", True])
def test_r7_a_measure_that_is_no_plain_number_is_refused(value: object) -> None:
    found = full_day()
    day = notebook_day(found, limited=False)
    found["pulse"][0]["value"] = value
    with pytest.raises(AccountabilityError, match="bad_number"):
        _made(found, day)


@pytest.mark.parametrize(
    "name",
    [
        *("base_version", "from_version", "parent_version", "original_version", "last_version"),
        "compared_with",
    ],
)
def test_r8_a_field_that_names_another_version_proves_nothing(name: str) -> None:
    day = Day()
    row = _finding(version="rec-HB-3-v9") | {name: "rec-HB-3-v2"}
    day.evidence["DOCUMENTS"] = {"findings": [row]}
    assert _decided(day).excluded == {"HB-3": "source_not_in_the_evidence"}


def test_r8_an_answer_to_a_record_is_not_the_record() -> None:
    day = Day()
    row = _finding(record="rec-X", in_reply_to="rec-HB-3")
    day.evidence["DOCUMENTS"] = {"findings": [row]}
    assert _decided(day).excluded == {"HB-3": "source_not_in_the_evidence"}


@pytest.mark.parametrize(
    "evidence",
    [
        {"findings": [_finding(state="current, not superseded")]},
        {"findings": [], "prior_open_items_checked": [_finding()]},
        {"findings": [], "earlier_open_items": [_finding()]},
        {
            "findings": [
                {"estate_no": "rec-HB-3"} | {k: v for k, v in _finding().items() if k != "record"}
            ]
        },
    ],
)
def test_r8_honest_names_are_accepted(evidence: dict[str, Any]) -> None:
    day = Day()
    day.evidence["DOCUMENTS"] = evidence
    assert _decided(day).excluded == {}


def _own_due(due: dict[str, Any] | None) -> str:
    """Page 1 with one own action of that date, which is not for today."""
    found = full_day()
    base = next(one for one in found["proposals"] if one["kind"] == "personal_action")
    mine = copy.deepcopy(base) | {"id": "HB-MINE", "title": "Order the gate", "due": due}
    mine |= {"act_today": None, "intervene": None, "state": "open", "closure": None}
    found["proposals"].append(mine)
    row = next(one for one in found["inventory"] if one["obligation"] == base["id"])
    found["inventory"].append(row | {"candidate": "HB-C98", "obligation": "HB-MINE"})
    empty = notebook_day(full_day(), limited=False).register()
    _, planned = next_day(DAY, found, prior=empty, feedback=[], measure=notebook_pdf().measure)
    return json.dumps(planned.projection["sections"][0])


@pytest.mark.parametrize(
    ("day", "precision", "kind", "unsure"),
    [
        ("2027-02-08", "week", "committed", False),
        ("2027-02-01", "month", "contractual", False),
        ("2027-02-08", "week", "target", False),  # its week is not over
        ("2027-02-01", "week", "target", True),
        ("2027-02-08", "day", "target", True),
        ("2027-02-09", "day", "target", False),  # Z11: the day itself is not past
    ],
)
def test_s1_a_date_is_not_confirmed_only_when_it_is_past_and_not_firm(
    day: str, precision: str, kind: str, unsure: bool
) -> None:
    due = {"day": day, "kind": kind, "evidence": "Mail of Feb. 1", "precision": precision}
    assert ("date not confirmed" in _own_due(due)) is unsure


@pytest.mark.parametrize(
    ("text", "came", "state", "said_"),
    [
        ("The very record", None, "closed", ""),
        ("The very record", "2027-02-05T15:00:00Z", "closed", ""),
        ("An older row", "2027-02-04T15:00:00Z", "closed", ""),
        ("Another row", None, "open", "Open again; when this evidence came is not known."),
        ("A later row", "2027-02-08T15:00:00Z", "open", "Open again on later evidence."),
        ("The very record", "2027-02-08T15:00:00Z", "open", "Open again on later evidence."),
    ],
)
def test_s2_only_new_evidence_opens_a_closed_item_and_its_time_is_said(
    text: str, came: str | None, state: str, said_: str
) -> None:
    proposal = next(one for one in full_day()["proposals"] if one["id"] == "HB-TEAM1")
    lane = proposal["evidence"][0]["lane"]
    row = {"text": "The very record", "lane": lane, "basis": "record"}
    proof = {"proof": "record_disposition", "evidence": "Signed."}
    old = copy.deepcopy(proposal) | {"state": "closed", "closure": proof}
    old["evidence"] = [row | {"available_at": "2027-02-05T15:00:00Z"}]
    empty = json.loads(canonical(register_document(Register("2027-02-05", ()))))

    def day_of(day: date, proposals: list[dict[str, Any]], prior: object) -> Register:
        return advance(
            read_register(prior),
            day=day,
            cutoff=day_times(day).cutoff,
            owner=OWNER,
            proposals=proposals,
            notes=[],
            answers={},
            rechecks={},
            roster=[],
        )

    closed = day_of(date(2027, 2, 8), [old], empty)
    before = json.loads(canonical(register_document(closed)))
    again = copy.deepcopy(proposal) | {"state": "open", "closure": None}
    again["evidence"] = [row | {"text": text, "available_at": came}]
    (made,) = day_of(DAY, [again], before).items
    assert (made.state, made.change_said) == (state, said_)


def test_s5_a_title_that_begins_like_the_count_is_no_count() -> None:
    day = Day()
    item = day.item("HB-3")
    item |= {"title": "Arrival time unknown for the crane mast", "source_current": "older"}
    _untimed(day, "DOCUMENTS", "rec-HB-3", claimed=None)
    made = _decided(day)
    assert [one.startswith("Arrival time unknown for") for one in made.limitations] == [True, True]
    _read_by_the_worker(made)


def _read_by_the_worker(made: Decision) -> None:
    kept = json.loads(made.record or "")
    check_record(
        made.record or b"",
        day=DAY,
        run_id=RUN,
        limitations=made.limitations,
        lanes=made.lanes,
        synthesis_sha256=kept["synthesis"]["receipt"]["sha256"],
        cutoff=day_times(DAY).cutoff,
    )


def test_z05_z06_a_carried_item_is_counted_and_accepted_and_a_closed_one_not() -> None:
    day = notebook_day(full_day(), limited=False)
    waits: dict[str, Any] = {"state": "open_not_checked", "proof": None, "because": "No time."}
    for name, state in (("HB-WAITS", "open"), ("HB-OVER", "closed")):
        old = copy.deepcopy(day.earlier[0]) | {"id": name, "title": f"Older {name}"}
        old["state"] = state
        old["closure"] = None
        if state == "closed":
            old["closure"] = {"proof": "record_disposition", "evidence": "Signed."}
        for one in old["evidence"]:
            one["available_at"] = None
        day.earlier.append(old)
    day.prior.append("HB-WAITS")
    day.carried.append({"id": "HB-WAITS"} | waits)
    made = _decided(day)
    assert (made.reasons, set(made.undated)) == ((), {"HB-WAITS"})
    _read_by_the_worker(made)


@pytest.mark.parametrize(
    ("told", "late"),
    [("2027-02-09T09:00:00", False), ("2027-02-09T21:44:59", False), ("2027-02-09T21:45:00", True)],
)
def test_z03_a_time_without_its_zone_is_late_only_wherever_it_was_written(
    told: str, late: bool
) -> None:
    day = Day()
    day.item("HB-3")["source"]["available_at"] = None
    day.evidence["DOCUMENTS"] = {"findings": [_finding(available_at=told)]}
    made = _decided(day)
    assert made.excluded == ({"HB-3": "readable_only_after_the_cutoff"} if late else {})
    assert set(made.undated) == (set() if late else {"HB-3"})


def test_z14_the_owners_own_words_keep_their_time() -> None:
    found = full_day()
    one = next(one for one in found["proposals"] if one["id"] == "HB-RFI")
    row = one["evidence"][0]
    one["evidence"] = [row, row | {"text": "Your note", "basis": "owner_reported"}]
    for told in one["evidence"]:
        told["available_at"] = BEFORE
    day = notebook_day(full_day(), limited=False)
    register, _ = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=("Something.",),
        undated={"HB-RFI": "x"},
    )
    saved = next(one for one in register.items if one.id == "HB-RFI")
    assert [told.available_at for told in saved.evidence] == [None, BEFORE]


def test_page_one_names_what_is_missing_as_far_as_it_fits_and_counts_the_rest() -> None:
    found = full_day()
    day = notebook_day(found, limited=True)
    gaps = [f"Source {n}: {'not current ' * 12}since the sync." for n in range(1, 9)]
    _, plan = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=gaps,
    )
    text = plan.projection["sections"][0]["blocks"][0]["text"]
    named = [gap for gap in gaps if gap in text]
    assert named == gaps[: len(named)] and 3 <= len(named) < 8
    rest = int(text.rsplit(" more in", 1)[0].rsplit(" ", 1)[1])
    assert rest >= 8 - len(named)
    assert len(text) < 1100


@pytest.mark.parametrize("away", [False, True])
@pytest.mark.parametrize("missing", [5, 6, 8, 18])
def test_a_quiet_day_with_much_missing_still_has_its_page(missing: int, away: bool) -> None:
    gaps = tuple(
        f"Source {n}: My PA had not looked since the 2:00 a.m. sync." for n in range(missing)
    )
    start = Start(DAY, datetime(2027, 2, 9, 9, tzinfo=UTC), False, gaps)
    found = full_day()
    known = [one["id"] for one in found["proposals"]]
    cutoff = start.cutoff.isoformat()
    day = notebook_day(found, limited=True, known=known, cutoff=cutoff)
    for one in day.items:
        one["review"] = "unchanged"
    used = {one["lane"] for one in day.items}
    for lane in ("ENTITY_RELATIONSHIP", "MEETINGS", "CORRESPONDENCE", "PROJECT_CONTROLS"):
        if away and lane not in used and lane not in day.absent:
            day.without(lane)
    day.case["decided_at"] = "2027-02-09T09:50:00Z"
    made = decide(*day.build(), start)
    _, plan = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=made.limitations,
        absent=[lane for lane, state in made.lanes.items() if state == "ABSENT"],
        undated=made.undated,
        set_aside=made.set_aside,
        cutoff=start.cutoff,
    )
    blocks = plan.projection["sections"][0]["blocks"]
    assert blocks[0]["text"] == f"Not complete: {NOTHING_NEW}"
    named = next(block["items"] for block in blocks if block["type"] == "list")
    texts = [block["text"] for block in blocks if block["type"] == "text"]
    rest = sum(int(text.split()[0]) for text in texts if " more in Coverage" in text)
    # As many as fit, the most important first, and none is lost.
    assert len(named) >= 3 and named == list(made.limitations[1 : len(named) + 1])
    assert len(named) + rest == len(made.limitations) - 1
    assert str(plan.projection).count(gaps[-1]) >= 1

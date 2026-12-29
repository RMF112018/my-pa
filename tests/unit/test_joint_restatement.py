"""MPI-DDEP 07: a second statement of the same reading, and what it may not do."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.joint_research import Plan, check_historical, moment
from tests.ddep_joint.daily import Day, observe_day, request_for_day, restated_day
from tests.ddep_joint.invented import (
    CARRIED,
    SCOPE,
    answer,
    day_answers,
    day_folder,
    packet,
)
from tests.ddep_joint.packets import MINUTE, Packet, PacketError, iso, observe, request_for
from tests.ddep_joint.restate import Restated, restated
from tests.ddep_joint.returns import SECOND, ReturnError, joined, read_return, records

PARENT = "job#1"
UNSIGNED = "No signed release is in the log."
LOG, MAIL = ("DOCUMENTS", "fern-log@1"), ("CORRESPONDENCE", "fern-mail@1")
Change = Callable[[dict[str, Any]], object]


def raw(given: object) -> bytes:
    return json.dumps(given).encode()


def lane_of(given: dict[str, Any], lane: str) -> dict[str, Any]:
    return next(row for row in given["lanes"] if row["lane"] == lane)  # type: ignore[no-any-return]


def again(old: dict[str, Any], **block: Any) -> dict[str, Any]:  # noqa: ANN401
    """The same return in the second form, ten minutes after the first, with nothing changed."""
    began = moment(old["times"]["finished"]) + 10 * MINUTE
    new = copy.deepcopy(old)
    if new["result"] is not None:
        new["result"].setdefault("set_aside_notes", [])
    return new | {
        "schema": SECOND, "attempt_id": f"{old['attempt_id']}-again",
        "restatement": {
            "of_attempt": old["attempt_id"],
            "of_return_sha256": hashlib.sha256(raw(old)).hexdigest(),
            "of_prep_sha256": None, "started": iso(began), "finished": iso(began + 3 * MINUTE),
            "gaps": [], "supporting": [], "changes": [], **block,
        },
    }  # fmt: skip


def pair(tmp_path: Path) -> tuple[Packet, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """A first return that calls an open fact a gap, and its restatement as an open question."""
    of = packet(tmp_path / "p")
    request = request_for(of)
    old = answer(of, request)
    gap = {"cause": "missing", "description": UNSIGNED, "material": True, "next_probe": "ask Ada"}
    lane_of(old, LOG[0])["gaps"] = [gap]
    new = again(
        old,
        gaps=[{"lane": LOG[0], "scope_id": SCOPE, "original": UNSIGNED,
               "disposition": "open_question", "basis": "the log is read to its end",
               "claim_ids": ["C2"], "follow_up": "ask Ada Moss"}],
        changes=[{"part": "claims", "id": "C2", "what": "added", "reason": "it was a gap"}],
    )  # fmt: skip
    lane_of(new, LOG[0])["gaps"] = []
    new["claims"].append(
        {**new["claims"][0], "claim_id": "C2", "classification": "unresolved",
         "assertion": "The sources do not say that the release is signed.",
         "limitations": ["only the log was there"], "next_question": "Is it signed?"}
    )  # fmt: skip
    return of, request, old, new


def compare(of: Packet, old: dict[str, Any], new: dict[str, Any]) -> Restated:
    families = {f"{s['source_id']}@{s['version']}": s["family"] for s in of.document["sources"]}
    return restated(raw(old), raw(new), None, None, families, of.excluded)


def admit(of: Packet, request: dict[str, Any], given: dict[str, Any], more: float = 0.0) -> Any:  # noqa: ANN401
    plan = Plan.freeze(request)
    got = records(read_return(raw(given), of, plan), of, plan, PARENT, restating=more)
    evidence = observe(of, request, of.cutoff)
    reasons = check_historical(
        got.plan, got.reports, got.synthesis, evidence, parent_attempt_id=PARENT,
        used_attempts=(), now=got.finished,
    )  # fmt: skip
    return got, (*got.shape, *reasons)


def test_an_open_fact_qualifies_once_it_is_said_as_one_and_its_time_counts(tmp_path: Path) -> None:
    of, request, old, new = pair(tmp_path)
    assert f"cell_incomplete:{LOG[0]}:T1" in admit(of, request, old)[1]
    result = compare(of, old, new)
    assert (result.faults, result.review, result.seconds) == ((), (), 180.0)
    got, reasons = admit(of, request, new, result.seconds)
    assert reasons == () and got.synthesis["producer_eligible"]
    assert got.seconds["restatement"] == 180.0 and got.seconds["total"] == 15 * 60
    # The first times stay as they were, under their own names.
    assert got.seconds["synthesis_started_to_finished"] == 180.0


def _gap(new: dict[str, Any], **changes: Any) -> None:  # noqa: ANN401
    new["restatement"]["gaps"][0].update(changes)


def _keep(new: dict[str, Any], material: bool) -> None:
    lane_of(new, LOG[0])["gaps"] = [
        {"cause": "missing", "description": UNSIGNED, "material": material, "next_probe": None}
    ]


@pytest.mark.parametrize(
    ("change", "fault"),
    [
        (lambda n: n["restatement"].update(gaps=[]), "gaps_not_each_answered_once:1:0"),
        (lambda n: _gap(n, original="No release."), "gaps_not_each_answered_once:1:1"),
        (lambda n: _gap(n, basis=" "), f"gap_without_a_disposition:{LOG[0]}:0"),
        (lambda n: _gap(n, disposition="fine"), f"gap_without_a_disposition:{LOG[0]}:0"),
        # Only the flag turned, and nothing said.
        (lambda n: (_keep(n, False), _gap(n, disposition="caveat")),
         f"material_gap_called_a_caveat:{LOG[0]}:0"),
        (lambda n: _keep(n, False), f"gap_is_not_where_its_disposition_says:{LOG[0]}:0"),
        (lambda n: _gap(n, disposition="coverage_gap"),
         f"gap_is_not_where_its_disposition_says:{LOG[0]}:0"),
        (lambda n: _gap(n, disposition="excluded_source"), f"nothing_is_excluded:{LOG[0]}:0"),
        (lambda n: _gap(n, claim_ids=[]), f"open_question_without_a_claim:{LOG[0]}:0"),
        (lambda n: _gap(n, follow_up=None), f"open_question_without_a_claim:{LOG[0]}:0"),
        (lambda n: n["claims"][1].update(next_question=None),
         f"open_question_not_said_as_open:{LOG[0]}:0"),
        (lambda n: n["claims"][1].update(limitations=[]),
         f"open_question_not_said_as_open:{LOG[0]}:0"),
        (lambda n: n["topics"][0].update(questions=[]),
         f"open_question_not_in_its_topic:{LOG[0]}:0"),
        (lambda n: n["claims"][0].update(assertion="Gate B opens on January 25."),
         "change_not_said:claims:C1"),
        (lambda n: n["claims"].pop(0), "change_not_said:claims:C1"),
        (lambda n: n["restatement"]["changes"].append(
            {"part": "topics", "id": "T1", "what": "x", "reason": "y"}),
         "change_not_found:topics:T1"),
        (lambda n: n["restatement"]["changes"][0].update(reason=""),
         "a_change_twice_or_without_its_reason"),
        (lambda n: n["times"].update(finished="2026-12-27T20:13:00Z"), "first_times_changed"),
        (lambda n: n["restatement"].update(started="2026-12-27T20:00:00Z"),
         "impossible_times_of_the_restatement"),
        (lambda n: n.update(attempt_id="w1"), "attempt_used_before"),
        (lambda n: n["restatement"].update(of_return_sha256="0" * 64), "restates_another_return"),
        (lambda n: lane_of(n, LOG[0])["read"].pop(),
         f"other_sources_than_before:{LOG[0]}:{SCOPE}"),
        (lambda n: lane_of(n, LOG[0]).update(found=2),
         f"other_count_than_before:{LOG[0]}:{SCOPE}"),
    ],
)  # fmt: skip
def test_a_restatement_that_changes_more_than_it_says_is_refused(
    tmp_path: Path, change: Change, fault: str
) -> None:
    of, _, old, new = pair(tmp_path)
    change(new)
    assert fault in compare(of, old, new).faults


def test_a_gap_of_reading_holds_the_result_whatever_it_is_called(tmp_path: Path) -> None:
    of, request, old, new = pair(tmp_path)
    _keep(new, True)
    _gap(new, disposition="coverage_gap", claim_ids=[])
    assert compare(of, old, new).faults == ()
    assert f"cell_incomplete:{LOG[0]}:T1" in admit(of, request, new)[1]
    # Called an open question, but the reader could not open a source either.
    of = packet(tmp_path / "less", unavailable={LOG[0]: "the signed release"})
    request = request_for(of)
    new = {**pair(tmp_path / "x")[3], "request_sha256": Plan.freeze(request).head}
    assert f"source_unavailable:{LOG[0]}:T1" in admit(of, request, new)[1]


@pytest.mark.parametrize(
    ("lane", "current", "good"),
    [("DOCUMENTS", "verified", True), ("DOCUMENTS", "not_applicable", False),
     ("DOCUMENTS", "stale", False), ("DOCUMENTS", "unknown", False),
     ("KNOWLEDGE_CAPTURE", "not_applicable", True), ("KNOWLEDGE_CAPTURE", "verified", False)],
)  # fmt: skip
def test_not_applicable_is_only_for_a_lane_that_holds_nothing(
    tmp_path: Path, lane: str, current: str, good: bool
) -> None:
    of = packet(tmp_path / "p")
    request = request_for(of)
    given = answer(of, request)
    lane_of(given, lane)["current"] = current
    reasons = admit(of, request, given)[1]
    assert (f"not_known_to_be_current:{lane}:T1" not in reasons) is good


def test_a_new_topic_keeps_its_support_from_another_lane_as_a_claim_there(tmp_path: Path) -> None:
    of, request, old, new = pair(tmp_path)
    log = {"source": LOG[1], "place": "line:3"}
    mail = {"source": MAIL[1], "place": "line:3"}
    topic = {"id": "X1", "title": "The hinge", "decision_question": "On time?", "reason": "gate",
             "sources": [log, mail], "lane": LOG[0], "scope_id": SCOPE,
             "material": True}  # fmt: skip
    claim = {**old["claims"][0], "claim_id": "C9", "topic_id": "X1"}
    for given in (old, new):
        given["new_topics"] = [copy.deepcopy(topic)]
        given["claims"].append(copy.deepcopy(claim))
        given["topics"].append({**given["topics"][0], "topic_id": "X1"})
    new["restatement"]["of_return_sha256"] = hashlib.sha256(raw(old)).hexdigest()
    faults = compare(of, old, new).faults
    assert set(faults) == {
        "new_topic_with_a_source_of_another_lane:X1",
        f"support_dropped:X1:{MAIL[1]}",
    }
    new["new_topics"][0]["sources"] = [log]
    assert compare(of, old, new).faults == (
        f"support_dropped:X1:{MAIL[1]}", "change_not_said:new_topics:X1")  # fmt: skip
    new["claims"].append({**claim, "claim_id": "C10", "lane": MAIL[0],
                          "sources": [{**mail, "readable": "Mail, line 3"}]})  # fmt: skip
    new["restatement"]["supporting"] = [
        {"new_topic": "X1", **mail, "lane": MAIL[0], "claim_id": "C10"}]  # fmt: skip
    new["restatement"]["changes"] += [
        {"part": "claims", "id": "C10", "what": "added", "reason": "its own lane"},
        {"part": "new_topics", "id": "X1", "what": "one source", "reason": "it is mail"},
    ]
    assert compare(of, old, new).faults == ()
    assert admit(of, request, new)[1] == ()


def test_old_data_stay_old_and_a_basis_keeps_all_that_it_had(tmp_path: Path) -> None:
    of, _, old, new = pair(tmp_path)
    basis = {"metric_key": "X.labor", "value": None, "unit": "entries", "data_date": "2027-01-11"}
    old["claims"][0]["numeric_basis"] = basis
    lane_of(old, LOG[0])["current"] = "stale"
    new["restatement"]["of_return_sha256"] = hashlib.sha256(raw(old)).hexdigest()
    new["restatement"]["changes"] += [
        {"part": "claims", "id": "C1", "what": "the basis as text", "reason": "the format"},
        {"part": "lanes", "id": f"{LOG[0]}/{SCOPE}", "what": "current", "reason": "newest read"},
    ]
    new["claims"][0]["numeric_basis"] = json.dumps(basis | {"value": 0})
    lost = {"numeric_basis_not_kept:C1", f"old_data_not_said:{LOG[0]}:{SCOPE}"}
    assert set(compare(of, old, new).faults) == lost
    new["claims"][0].update(numeric_basis=json.dumps(basis), limitations=["stale: January 11"])
    assert compare(of, old, new).faults == ()


def _shut_out(folder: Path, **changes: Any) -> Packet:  # noqa: ANN401
    """The mail is another bidder's: named in the packet, and not supplied."""
    of = packet(folder)
    document = json.loads(json.dumps(of.document))
    mail = next(s for s in document["sources"] if s["source_id"] == "fern-mail")
    (folder / mail["file"]).unlink()
    document["sources"].remove(mail)
    for row in document["enumeration"]:
        row["source_ids"] = [key for key in row["source_ids"] if key != MAIL[1]]
    document["scopes"][0]["exclusions"] = ["Another bidder's prices"]
    document["excluded"] = [
        {"source_id": "fern-mail", "version": "1", "family": MAIL[0], "scope_id": SCOPE,
         "exclusion": "Another bidder's prices", "content": "not supplied", **changes}
    ]  # fmt: skip
    document["request_revision"] = 2
    document["supersedes_request"] = {"workspace_id": "mcp", "path": "x", "version": "1",
                                      "sha256": "0" * 64, "bytes": 1}  # fmt: skip
    (folder / "PACKET.json").write_text(json.dumps(document))
    return Packet.load(folder)


def test_an_excluded_source_is_named_and_neither_supplied_nor_counted(tmp_path: Path) -> None:
    of = _shut_out(tmp_path / "p")
    request = request_for(of)
    assert (request["revision"], request["supersedes"]["sha256"]) == (2, "0" * 64)
    given = answer(of, request)
    assert admit(of, request, given)[1] == ()
    for change in (
        lambda g: lane_of(g, MAIL[0])["read"].append({"source": MAIL[1], "sha256": "0" * 64}),
        lambda g: g["claims"][0]["sources"].append(
            {"source": MAIL[1], "place": "line:3", "readable": "Mail"}),
    ):  # fmt: skip
        wrong = copy.deepcopy(given)
        change(wrong)
        with pytest.raises(ReturnError, match="not in the packet"):
            admit(of, request, wrong)
    counted = copy.deepcopy(given)
    lane_of(counted, MAIL[0])["found"] += 1
    assert f"wrong_count:{MAIL[0]}:T1" in admit(of, request, counted)[1]
    # What is there and in scope cannot be shut out to hide that it was not read.
    with pytest.raises(PacketError, match="by no rule"):
        _shut_out(tmp_path / "q", exclusion="it was long")
    with pytest.raises(PacketError, match="excluded and supplied"):
        _shut_out(tmp_path / "r", source_id="fern-log")
    (tmp_path / "p" / "sources").mkdir()
    (tmp_path / "p" / "sources" / "left-behind.txt").write_text("a price")
    with pytest.raises(PacketError, match="no source names"):
        Packet.load(tmp_path / "p")


def test_a_day_is_restated_lane_by_lane_and_then_by_its_synthesis(tmp_path: Path) -> None:
    day = Day.load(day_folder(tmp_path / "day"))
    request = request_for_day(day, CARRIED)
    plan = Plan.freeze(request)
    evidence = observe_day(day, request, plan.cutoff)
    families = {receipt.key: receipt.lane for receipt in evidence.receipts}
    old = day_answers(day, request, "2027-01-12T05:00:00Z")
    end = max(moment(part["times"]["finished"]) for part in old)
    new = [again(part) for part in old]
    for part in new:
        late = 5 * MINUTE if part["result"] else 0 * MINUTE
        part["restatement"] |= {
            "started": iso(end + late),
            "finished": iso(end + late + 2 * MINUTE),
        }
    first = [raw(part) for part in old]
    assert restated_day([raw(p) for p in new], first, families) == ([], [], 240.0, {})
    given, attempts = joined(new)
    got = records(read_return(raw(given), day, plan), day, plan, None, attempts, 240.0)
    assert (got.shape, got.seconds["restatement"]) == ((), 240.0)
    assert check_historical(
        got.plan, got.reports, got.synthesis, evidence, parent_attempt_id=None, used_attempts=(),
        now=got.finished,
    ) == ()  # fmt: skip
    new[-1]["restatement"]["started"] = iso(end)
    faults = restated_day([raw(p) for p in new[1:]], first, families)[0]
    assert faults == [f"not_restated:{old[0]['attempt_id']}", "synthesis_before_its_lanes"]

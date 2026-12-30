"""MPI-DDEP 07: only the exact answer closes an open question of a lane."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.joint_research import Plan, digest
from my_pa.application.joint_research_closure import Closures
from tests.ddep_joint.daily import (
    Day,
    _source,
    observe_day,
    receipt_of,
    request_for_day,
    restated_day,
)
from tests.ddep_joint.invented import CARRIED, day_answers, day_folder
from tests.ddep_joint.packets import MINUTE, iso
from tests.unit.test_joint_restatement import again, raw

TEXT = "Received the requested final record. Nothing further needed on this item."
AT = "/records/7/payload"
Case = dict[str, Any]
Change = Callable[[Case], object]


def _case(tmp_path: Path) -> Case:
    """A question of the documents, and the mail in which the recipient answers it."""
    day = Day.load(day_folder(tmp_path / "day"))
    request = request_for_day(day, CARRIED)
    lanes = {"DOCUMENTS", "CORRESPONDENCE"}
    topic = next(t["topic_id"] for t in request["topics"]
                 if lanes <= {a["lane"] for a in t["assignments"]})  # fmt: skip
    return {
        "day": day, "request": request, "plan": Plan.freeze(request), "scope": "s-main",
        "record": {
            "source_id": "M", "version": "1", "family": "correspondence", "scope_id": "s-main",
            "authority": "original_correspondence", "origin_id": "M", "title": "Gate record",
            "available_at": "2027-01-18T12:00:00Z", "effective_at": None,
            "payload": {"subject": "Gate record", "messages": [
                {"message_id": "M-m1", "body": "Please send the gate access record.",
                 "from": "L", "to": ["B"], "sent_at": "2027-01-17T12:00:00Z"},
                {"message_id": "M-m2", "body": TEXT, "from": "L", "to": ["B"],
                 "sent_at": "2027-01-18T12:00:00Z"},
            ]},
        },
        "question": {
            "claim_id": "Q", "topic_id": topic, "lane": "DOCUMENTS",
            "assertion": "No document shows that the gate-access record was sent.",
            "next_question": "Find the transmission of the gate access record.",
        },
        "claim": {
            "claim_id": "SYNTHESIS-4", "topic_id": topic, "lane": "CORRESPONDENCE",
            "assertion": "The record was received.", "classification": "confirmed_primary",
            "sources": [{"source": "M@1", "place": f"{AT}/messages"}],
        },
        "topic": {"topic_id": topic, "questions": [], "changes": "Answered: yes (SYNTHESIS-4)."},
        "row": {
            "question": "Q", "topic_id": topic, "record": "gate access record", "asks": "receipt",
            "claim_id": "SYNTHESIS-4", "source": "M@1", "place": f"{AT}/messages/1/body",
            "quote": TEXT, "reason": "The recipient confirms it.",
            "does_not_show": ["an approval"], "written_by": "a test",
        },
        "later": None, "own": None, "seen": True,
    }  # fmt: skip


def observed(case: Case) -> tuple[Any, dict[str, tuple[str, Any]]]:
    day, plan = case["day"], case["plan"]
    evidence = observe_day(day, case["request"], plan.cutoff)
    records = [r for r in (case["record"], case["later"]) if r] if case["seen"] else []
    records += [case["own"]] if case["own"] else []
    payloads = day.payloads()
    for record in records:
        source = _source(record | {"payload_sha256": digest(record["payload"])},
                         record["family"].upper(), "/records/7")  # fmt: skip
        found = receipt_of(source, plan.cutoff)
        evidence = replace(evidence, receipts=(*evidence.receipts, found))
        payloads[found.key] = (AT, record["payload"])
    return evidence, payloads


def _run(case: Case) -> tuple[list[str], dict[str, Any]]:
    evidence, payloads = observed(case)
    plan = case["plan"]
    closures = Closures([case["row"]] if case["row"] else [], plan, evidence, payloads)
    return closures.check(
        case["question"], "DOCUMENTS", case["scope"], case["topic"], [case["claim"]]
    )


def _says(text: str) -> Change:
    def change(case: Case) -> None:
        case["record"]["payload"]["messages"][1]["body"] = case["row"]["quote"] = text

    return change


def _newer(case: Case) -> None:
    case["later"] = copy.deepcopy(case["record"]) | {
        "version": "2", "available_at": "2027-01-18T13:00:00Z",
    }  # fmt: skip


def test_the_exact_confirmed_answer_closes_the_question_and_leaves_a_trace(tmp_path: Path) -> None:
    case = _case(tmp_path)
    why, trace = _run(case)
    assert why == []
    assert trace["question_said"] == case["question"]["assertion"]
    assert (trace["quote"], trace["message"]["message_id"]) == (TEXT, "M-m2")
    assert (trace["question_lane"], trace["answer_lane"]) == ("DOCUMENTS", "CORRESPONDENCE")
    case["question"]["assertion"] += " It cites M-m2."
    assert _run(case)[0] == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda c: c.update(row=None), "no single resolution"),
        (lambda c: c["row"].update(reason=""), "the resolution is not whole"),
        (lambda c: c["row"].update(does_not_show=[]), "the resolution is not whole"),
        # wrong item
        (lambda c: c["row"].update(record="scope matrix"), "the question names another record"),
        (lambda c: c["question"].update(assertion="Was the scope matrix sent?",
                                        next_question="Find its transmission."),
         "the question names another record"),
        (lambda c: c["record"]["payload"]["messages"][0].update(body="Please send the matrix."),
         "the source is about another record"),
        (lambda c: c["question"].update(assertion="The gate access record: M-m1 is not seen."),
         "the question names another message"),
        # wrong version
        (lambda c: c["row"].update(source="M@2"), "the claim does not cite this place and version"),
        (_newer, "there is a newer version"),
        # wrong scope
        (lambda c: c["record"].update(scope_id="s-other"),
         "the source is outside the scope of the topic"),
        (lambda c: c.update(scope="s-other"), "the question is outside its scope"),
        # wrong topic or lane
        (lambda c: c["row"].update(topic_id="D99"), "another topic"),
        (lambda c: c["claim"].update(topic_id="D99"), "the claim is of another topic"),
        (lambda c: c["claim"].update(lane="DOCUMENTS"), "the claim is of the same lane"),
        (lambda c: c["topic"].update(changes="See SYNTHESIS-4."),
         "the topic does not link the answer"),
        (lambda c: c["topic"].update(changes="Not answered: SYNTHESIS-4."),
         "the topic does not link the answer"),
        # ambiguous acknowledgment
        (_says("Received your message. I will look for the gate access record."),
         "the answer is no clear receipt"),
        (_says("I think we received it."), "the answer is no clear receipt"),
        (_says("Received, but page 2 is missing."), "the answer is no clear receipt"),
        (_says("Not received."), "the answer is no clear receipt"),
        (_says("Received?"), "the answer is no clear receipt"),
        (_says("Thank you."), "the answer is no clear receipt"),
        (lambda c: c["row"].update(quote="Received the requested final record."),
         "the quote is not the whole text of the place"),
        # unverified or not primary
        (lambda c: c.update(seen=False), "the source is not verified"),
        (lambda c: c["claim"].update(classification="reported"), "the claim is not confirmed"),
        (lambda c: c["record"].update(authority="noncontrolling_copy"),
         "the source is no original"),
        (lambda c: c["row"].update(place=f"{AT}/messages/9/body"), "the place is not there"),
        (lambda c: c["claim"].update(sources=[{"source": "M@1", "place": f"{AT}/subject"}]),
         "the claim does not cite this place and version"),
        # late, or at the cutoff
        (lambda c: c["record"].update(available_at="2027-01-19T07:45:00Z"),
         "the source is not before the cutoff"),
        (lambda c: c["record"].update(available_at="2027-01-19T08:00:00Z"),
         "the source is not before the cutoff"),
        (lambda c: c["record"]["payload"]["messages"][1].update(sent_at="2027-01-19T07:45:00Z"),
         "the answer is not before the cutoff"),
        # a receipt is no approval
        (lambda c: c["question"].update(next_question="Was the gate access record approved?"),
         "the question asks for more than a receipt"),
        (lambda c: c["question"].update(
            next_question="Was the signed gate access record sent and the gate released?"),
         "the question asks for more than a receipt"),
        (lambda c: c["row"].update(asks="approval"), "the question asks for more than a receipt"),
    ],
)  # fmt: skip
def test_anything_less_than_the_exact_answer_leaves_the_question_open(
    tmp_path: Path, change: Change, reason: str
) -> None:
    case = _case(tmp_path)
    change(case)
    why, trace = _run(case)
    assert reason in why
    assert trace == {}


def _from_another_scope(case: Case) -> None:
    """The question is asked in `s-side`, on a register there that names the message."""
    case["scope"] = "s-side"
    case["own"] = {
        "source_id": "R", "version": "1", "family": "documents", "scope_id": "s-side",
        "authority": "original_controlling", "origin_id": "R", "title": "Register",
        "available_at": "2027-01-18T12:30:00Z", "effective_at": None,
        "payload": {"rows": [{"item": "T1", "evidence": "M-m2"}, {"item": "T2"}]},
    }  # fmt: skip
    case["question"]["sources"] = [{"source": "R@1", "place": f"{AT}/rows/0"}]


def test_an_answer_from_another_scope_closes_only_over_a_verified_link(tmp_path: Path) -> None:
    case = _case(tmp_path)
    _from_another_scope(case)
    why, trace = _run(case)
    assert why == []
    assert (trace["question_scope"], trace["answer_scope"]) == ("s-side", "s-main")
    assert (trace["link"]["source"], trace["link"]["names"]) == ("R@1", "M-m2")
    assert trace["link_sha256"] == digest(trace["link"])


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c["question"].pop("sources"),
        lambda c: c["question"].update(sources=[{"source": "R@1", "place": f"{AT}/rows/1"}]),
        lambda c: c["question"].update(sources=[{"source": "R@1", "place": f"{AT}/rows/9"}]),
        lambda c: c["question"].update(sources=[{"source": "R@2", "place": f"{AT}/rows/0"}]),
        lambda c: c["own"]["payload"]["rows"][0].update(evidence="M-m1"),
        lambda c: c["own"].update(scope_id="s-main"),
        lambda c: c["own"].update(family="correspondence"),
        lambda c: c["own"].update(available_at="2027-01-19T07:45:00Z"),
    ],
    ids=["cites nothing", "another row", "no such row", "another version", "another message",
         "another scope", "another lane", "too late"],
)  # fmt: skip
def test_without_the_link_the_other_scope_does_not_answer(tmp_path: Path, change: Change) -> None:
    case = _case(tmp_path)
    _from_another_scope(case)
    change(case)
    assert _run(case) == (["nothing links the question to the other scope"], {})


def test_a_dropped_question_holds_the_day(tmp_path: Path) -> None:
    day = Day.load(day_folder(tmp_path / "day"))
    request = request_for_day(day, CARRIED)
    plan = Plan.freeze(request)
    evidence = observe_day(day, request, plan.cutoff)
    families = {receipt.key: receipt.lane for receipt in evidence.receipts}
    old = day_answers(day, request, "2027-01-12T05:00:00Z")
    new = [again(part) for part in old]
    lane = next(part for part in new if part["claims"])
    claim = lane["claims"][0]
    lane["restatement"]["gaps"] = [{
        "lane": claim["lane"], "scope_id": "s-main", "original": "x", "basis": "read",
        "disposition": "open_question", "claim_ids": [claim["claim_id"]], "follow_up": "ask",
    }]  # fmt: skip
    new[-1]["restatement"]["started"] = iso(plan.cutoff + 60 * 24 * 365 * MINUTE)
    first = [raw(part) for part in old]

    def faults(rows: list[dict[str, Any]]) -> list[str]:
        closures = Closures(rows, plan, evidence, day.payloads())
        return restated_day([raw(json.loads(raw(p))) for p in new], first, families, closures)[0]

    name = claim["claim_id"]
    assert f"open_question_not_in_its_topic:{name}" in faults([])
    assert "resolution_of_no_open_question:Z" in faults([{"question": "Z"}])
    topic = next(t for t in new[-1]["topics"] if t["topic_id"] == claim["topic_id"])
    topic["questions"] = ["Still open?"]
    assert not any(name in fault and "not_in_its_topic" in fault for fault in faults([]))

"""MPI-DDEP 07, service: receipts are opened before they count, in both pipelines (C2, C3).

All stores and people here are invented. What each case spoils was right before.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from my_pa.application import sci_receipts
from my_pa.application.joint_research import (
    Cell,
    Evidence,
    Plan,
    Verdict,
    cell_terms,
    check_research,
    digest,
    not_admitted,
    subject_of,
)
from my_pa.application.joint_research_bridge import to_daily
from my_pa.application.research_admission import admit_research
from tests.ddep_joint.authority import OWNER, READER, Stores, kept, simulated_authority
from tests.ddep_joint.daily import Day, observe_day, request_for_day
from tests.ddep_joint.invented import CARRIED, day_answers, day_folder
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.receipts import simulated
from tests.ddep_joint.returns import Records, joined, records
from tests.unit.test_joint_research import PARENT, _found, world

Change = Callable[[dict[str, Any]], object]
TABLE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "research_receipts_v1_cases.json").read_text()
)


# ---- the SCI side's form, taken over once ------------------------------------------------


def _assignment(row: dict[str, Any]) -> dict[str, Any]:
    return {"link": {"request_id": row["request_id"]}, "attempt_id": row["attempt_id"],
            "topic_id": row["topic_id"], "lane": row["lane"], "scope_id": row["scope_id"],
            "search_window_start": row["window_start"], "cutoff_at": row["cutoff_at"]}  # fmt: skip


def in_sci_words(x: dict[str, Any]) -> dict[str, Any]:
    """The transposition of the SCI return's own run (`run_sci_frozen_cases.py`)."""
    asked = _assignment(x["asked"])
    asked["history_rule"] = (
        sci_receipts.ALL_HISTORY if x["asked"]["all_dates"] is True else "bounded"
    )
    added = _assignment(x["cell"])
    added["link"].update(request_revision=x["cell"]["request_revision"],
                         plan_pin={"sha256": x["cell"]["plan_sha256"]})  # fmt: skip
    added.update(scope={"subject_id": x["cell"]["project_id"]},
                 receipt_source_ids=x["cell"]["source_ids"],
                 added_topics_count=x["cell"]["added_topics"])  # fmt: skip
    report = trace = None
    if x["stated"] is not None:
        sources = [
            {"source_ref_id": f"ref-{n}", "record_id": one["source_id"], "scope_id":
             asked["scope_id"], "version": one["version"], "content_sha256": one["sha256"]}
            for n, one in enumerate(x["stated"]["sources"])
        ]  # fmt: skip
        report = {
            "schema": "shared-research-v1", "kind": "lane_report", "link": asked["link"],
            "lane": asked["lane"], "attempt_id": asked["attempt_id"], "sources": sources,
            "coverage": [{"topic_id": asked["topic_id"], "scope_id": asked["scope_id"],
                          "coverage_start_at": x["stated"]["coverage_start_at"],
                          "coverage_end_at": x["stated"]["coverage_end_at"],
                          "source_ref_ids": [one["source_ref_id"] for one in sources]}],
        }  # fmt: skip
    if (r := x["read"]) is not None:
        same = ("schema", "attempt_id", "topic_id", "lane", "scope_id", "reader", "basis",
                "read_from", "read_end", "started_at", "finished_at", "terminal")  # fmt: skip
        trace = {
            **{name: r[name] for name in same}, "link": {"request_id": r["request_id"]},
            "all_history": r["all_dates"], "trace_pin": {"sha256": r["trace_sha256"]},
            "sources": [{"record_id": one["source_id"], "version": one["version"],
                         "content_sha256": one["sha256"]} for one in r["sources"]],
        }  # fmt: skip
    return {
        "schema": sci_receipts.SCHEMA, "extension_assignment": added,
        "coverage_assignment": asked, "lane_report": report, "independent_read": trace,
        "controller_authorization": x["authorization"], "controller_policy": x["policy"],
        "policy_pin": {"sha256": x["policy_sha256"]}, "workers": x["workers"],
    }  # fmt: skip


def _given(change: dict[str, Any]) -> dict[str, Any]:
    made: dict[str, Any] = copy.deepcopy(TABLE["base"])
    for path, value in change.items():
        *head, last = path.split(".")
        at = made
        for part in head:
            at = at[part]
        at[last] = copy.deepcopy(value)
    return made


def test_the_71_common_cases_say_the_same_through_the_sci_form() -> None:
    assert len(TABLE["cases"]) == 71
    for case in TABLE["cases"]:
        said = sci_receipts.evaluate(in_sci_words(_given(case["change"])))
        assert said == (tuple(case["authorization"]), tuple(case["coverage"])), case["name"]


def test_an_envelope_that_is_none_grants_nothing() -> None:
    both = (("authorization_not_complete",), ("receipt_not_complete",))
    whole = in_sci_words(_given({}))
    for wrong in (None, {}, {**whole, "schema": "x"}, {**whole, "workers": "w1"}):
        assert sci_receipts.evaluate(wrong) == both


# ---- the wired way -----------------------------------------------------------------------


def a_day(folder: Path) -> tuple[Records, Evidence]:
    day = Day.load(day_folder(folder / "day"))
    request = request_for_day(day, CARRIED)
    plan = Plan.freeze(request)
    given, attempts = joined(day_answers(day, request, "2027-01-12T05:00:00Z"))
    return records(given, day, plan, None, attempts), observe_day(day, request, plan.cutoff)


def judged(
    got: Records,
    evidence: Evidence,
    change: Change = id,
    after: Callable[[list[dict[str, Any]], Stores], object] = lambda reads, stores: None,
    parent: str | None = PARENT,
) -> Verdict:
    reads, stores = simulated_authority(got, evidence, simulated(got, evidence), change)
    after(reads, stores)
    return admit_research(
        got.plan, got.reports, got.synthesis, evidence, reads=reads, authority=stores,
        parent_attempt_id=parent, used_attempts=(), now=got.finished,
    )  # fmt: skip


def test_a_prep_with_opened_receipts_is_admitted_for_its_own_records_only(tmp_path: Path) -> None:
    _, got, evidence = world(tmp_path, _found)
    said = judged(got, evidence)
    assert said == () and said.proof is not None
    assert not_admitted(said, got.plan, got.reports, got.synthesis) is None
    other = {**got.synthesis, "limitations": ["changed afterwards"]}
    assert not_admitted(said, got.plan, got.reports, other) == "admitted_for_other_records"
    # The same records, only compared: no fault, and no admission.
    compared = check_research(
        got.plan, got.reports, got.synthesis, evidence, parent_attempt_id=PARENT,
        used_attempts=(), now=got.finished, receipts=simulated(got, evidence),
    )  # fmt: skip
    assert compared == () and compared.proof is None
    refused = not_admitted(compared, got.plan, got.reports, got.synthesis)
    assert refused == "not_admitted_by_its_receipts"
    more = said.and_also("something_else")
    assert more.proof is None and more == ("something_else",)


def test_a_day_is_admitted_through_the_sci_form(tmp_path: Path) -> None:
    got, evidence = a_day(tmp_path)
    said = judged(got, evidence, parent=None)
    assert said == () and said.subject == subject_of(got.plan, got.reports, got.synthesis)
    done = to_daily(got.plan, got.reports, got.synthesis, said)
    assert (done.admitted, len(done.receipts)) == (True, 6)
    # A fault that only the opened capture shows holds the day as well.
    held = judged(got, evidence, lambda p: p["captures"][0].update(descriptor="x"), parent=None)
    assert not to_daily(got.plan, got.reports, got.synthesis, held).admitted


def _capture(**fields: object) -> Change:
    return lambda p: [body.update(copy.deepcopy(fields)) for body in p["captures"]]


def _source(**fields: object) -> Change:
    return lambda p: [row.update(fields) for body in p["captures"] for row in body["sources"]]


def _authorized(**fields: object) -> Change:
    return lambda p: [one.update(fields) for one in p["authorizations"]]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (_capture(reader="somebody"), "trace_of_another_reader"),
        (lambda p: p.update(reader="simulated-worker"), "trace_of_another_reader"),
        (_capture(request_sha256="0" * 64), "trace_of_another_request"),
        (_capture(request_id="other"), "receipt_differs_from_its_trace:request_id"),
        (_capture(attempt_id="w9"), "receipt_differs_from_its_trace:attempt_id"),
        (_capture(read_from="2027-01-02T00:00:00Z", all_dates=False),
         "receipt_differs_from_its_trace:read_from"),
        (_capture(read_end="2027-01-02T00:00:00Z"), "receipt_differs_from_its_trace:read_end"),
        (_capture(terminal=False), "receipt_differs_from_its_trace:terminal"),
        (_capture(schema="x"), "trace_not_captured"),
        (_capture(descriptor="another listing"), "trace_of_other_evidence"),
        (_source(version="99"), "trace_of_other_evidence"),
        (_source(sha256="0" * 64), "trace_of_other_evidence"),
        (_source(bytes=1), "trace_of_other_evidence"),
        (_source(places=[["line 1", "0" * 64]]), "trace_of_other_evidence"),
        (_source(sha256="0" * 64), "receipt_differs_from_its_trace:sources"),
        (lambda p: [b["sources"].pop() for b in p["captures"] if b["sources"]],
         "trace_not_complete"),
        (_capture(partitions=[]), "trace_not_complete"),
        (_capture(partitions=[{"name": "all", "count": 99, "terminal": True}]),
         "trace_not_complete"),
        (_capture(unavailable=["the log"]), "trace_not_complete"),
        (_authorized(approved_by=READER), "not_stored_by_its_controller"),
        (lambda p: (p.update(controller=READER), _authorized(approved_by=READER)(p)),
         "approver_is_the_reader"),
        (lambda p: (p.update(controller="w1"), _authorized(approved_by="w1")(p)),
         "not_stored_by_its_controller"),
        (lambda p: p.update(authorized_later=timedelta(hours=2)),
         "authorized_after_the_reading_began"),
        (_authorized(policy_revision=9), "policy_not_found"),
        (_authorized(policy_sha256="0" * 64), "policy_is_not_the_stored_one"),
        (lambda p: p["policy"].update(lanes=["DOCUMENTS"]), "policy_is_not_the_stored_one"),
        (lambda p: p["approval"].update(policy_sha256="0" * 64),
         "owner_approval_of_another_policy"),
        (lambda p: p["approval"].update(revision=2), "owner_approval_of_another_policy"),
        (lambda p: p["approval"].update(approved_at="2027-01-01T00:00:00Z"),
         "owner_approval_of_another_policy"),
        (lambda p: p["approval"].update(approved_by="somebody"), "not_approved_by_the_owner"),
        (lambda p: p.update(owner="simulated-controller"), "not_approved_by_the_owner"),
        (lambda p: p.update(people=None), "roster_not_known"),
        (lambda p: p.update(people=replace(p["people"], workers=frozenset({READER}))),
         "roles_not_separate"),
        (lambda p: p.update(people=replace(p["people"], controllers=frozenset({OWNER}))),
         "roles_not_separate"),
    ],
)  # fmt: skip
def test_a_receipt_that_its_stores_do_not_bear_out_admits_nothing(
    tmp_path: Path, change: Change, why: str
) -> None:
    _, got, evidence = world(tmp_path, _found)
    said = judged(got, evidence, change)
    assert said.proof is None
    assert any(one.startswith(why) for one in said), said


@pytest.mark.parametrize(
    ("after", "why"),
    [
        (lambda reads, stores: reads[0].update(trace_sha256="a" * 64), "trace_not_captured"),
        (lambda reads, stores: stores.read.clear(), "trace_not_captured"),
        (lambda reads, stores: reads.pop(), "no_read_receipt"),
        (lambda reads, stores: stores.policies.clear(), "policy_not_found"),
        (lambda reads, stores: stores.approvals.clear(), "owner_approval_not_found"),
        (lambda reads, stores: stores.given.clear(), "authorization_not_established"),
        (lambda reads, stores: reads[0].pop("reader"), "receipts_malformed"),
    ],
)
def test_a_digest_or_reference_that_nobody_can_open_admits_nothing(
    tmp_path: Path, after: Callable[[list[dict[str, Any]], Stores], object], why: str
) -> None:
    _, got, evidence = world(tmp_path, _found)
    said = judged(got, evidence, after=after)
    assert said.proof is None and any(one.startswith(why) for one in said), said


def test_an_earlier_reading_counts_although_no_receipt_names_it(tmp_path: Path) -> None:
    """The reader looked before the approval, and handed in only what it read afterwards."""
    _, got, evidence = world(tmp_path, _found)

    def before(reads: list[dict[str, Any]], stores: Stores) -> None:
        added = {t["topic_id"] for e in got.plan.extensions for t in e["added_topics"]}
        body = next(b for b in (json.loads(k.body) for k in stores.read)
                    if b["topic_id"] in added)  # fmt: skip
        early = got.plan.cutoff - 5 * MINUTE
        body.update(started_at=early.isoformat(), finished_at=early.isoformat())
        stores.read.append(kept(body, READER, early))

    said = judged(got, evidence, after=before)
    assert [one.split(":")[0] for one in said] == ["authorized_after_the_reading_began"]


def test_both_assignments_must_be_those_of_the_frozen_plan(tmp_path: Path) -> None:
    got, _ = a_day(tmp_path)
    report = next(r for r in got.reports if r["phase"] == "final")
    cell = next(c for c in sorted(got.plan.cells()) if c.lane == report["lane"])
    asked, added = cell_terms(got.plan, cell, report, None)
    assert added is None
    same = {
        "link": {"request_id": asked["request_id"]}, "attempt_id": asked["attempt_id"],
        **Cell(*cell)._asdict(), "search_window_start": asked["window_start"],
        "history_rule": sci_receipts.ALL_HISTORY if asked["all_dates"] else "bounded",
        "cutoff_at": asked["cutoff_at"],
    }  # fmt: skip
    assert sci_receipts.bound_to({"coverage_assignment": same}, asked, None)
    for name, value in (("scope_id", "other"), ("cutoff_at", "2027-01-01T00:00:00Z")):
        wrong = {**same, name: value}
        assert not sci_receipts.bound_to({"coverage_assignment": wrong}, asked, None)
    extended = in_sci_words(_given({}))
    x = _given({})
    assert sci_receipts.bound_to(extended, x["asked"], x["cell"])
    extended["extension_assignment"]["link"]["plan_pin"]["sha256"] = digest("another plan")
    assert not sci_receipts.bound_to(extended, x["asked"], x["cell"])

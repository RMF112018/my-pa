"""MPI-DDEP 07: the common research request, the reader's evidence and the two bridges."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.joint_research import (
    ChildSlots,
    Evidence,
    HistoricalCheck,
    Plan,
    PlanError,
    ResearchReceipts,
    Verdict,
    check_historical,
    check_research,
    coverage_rows,
    digest,
    moment,
    numbers_to_review,
    same_but_for_form,
    subject_of,
)
from my_pa.application.joint_research_bridge import compare, to_daily
from my_pa.domain.meeting.prep_dispatch import Phase
from tests.ddep_joint import invented
from tests.ddep_joint.capacity import compared
from tests.ddep_joint.daily import (
    Day,
    differences,
    observe_day,
    request_for_day,
    withheld_refusals,
)
from tests.ddep_joint.daily import (
    _source as daily_source,
)
from tests.ddep_joint.invented import (
    CARRIED,
    LATE,
    SOURCES,
    answer,
    daily,
    day_answers,
    day_folder,
    packet,
    source,
    spoil,
)
from tests.ddep_joint.packets import (
    MINUTE,
    Packet,
    PacketError,
    iso,
    observe,
    pin,
    place_text,
    request_for,
)
from tests.ddep_joint.receipts import simulated
from tests.ddep_joint.returns import (
    Records,
    ReturnError,
    joined,
    read_return,
    records,
    shape_faults,
)
from tests.unit.test_prep_dispatch import et, meeting
from tests.unit.test_prep_dispatch_report import Shadow

Change = Callable[[dict[str, Any]], object]
PARENT = "job#1"


def world(
    tmp_path: Path, change: Change | None = None, **made: Any  # noqa: ANN401
) -> tuple[Packet, Records, Evidence]:  # fmt: skip
    of = packet(tmp_path / "p", **made)
    request = request_for(of)
    plan = Plan.freeze(request)
    given = spoil(answer(of, request), change or (lambda _: None))
    got = records(given, of, plan, PARENT)
    return of, got, observe(of, request, of.cutoff)


def check(got: Records, evidence: Evidence, **other: Any) -> tuple[str, ...]:  # noqa: ANN401
    given = {"parent_attempt_id": PARENT, "used_attempts": (), "now": got.finished, **other}
    return check_historical(got.plan, got.reports, got.synthesis, evidence, **given)


def test_a_return_that_fits_has_the_peers_shape_and_no_fault(tmp_path: Path) -> None:
    of, got, evidence = world(tmp_path)
    assert got.shape == () and check(got, evidence) == ()
    assert {r["lane"] for r in got.reports} == set(invented.FAMILIES)
    assert len(got.plan.cells()) == 2 * len(invented.FAMILIES)
    assert numbers_to_review(got.reports, of.texts()) == ()
    assert got.finished - got.plan.cutoff == timedelta(seconds=got.seconds["total"])


# ------------------------------------------------------------------ the request


def _set(*path: str | int, to: object) -> Change:
    def change(record: dict[str, Any]) -> None:
        place: Any = record
        for step in path[:-1]:
            place = place[step]
        place[path[-1]] = to

    return change


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (_set("synthetic", to=False), "not_synthetic"),
        (_set("pipeline_id", to="SCI-EB"), "pipeline_of_another_kind"),
        (_set("revision", to=2), "revision_without_its_predecessor"),
        (_set("binding", "eligibility", to="ambiguous"), "not_eligible"),
        (_set("binding", "phase", to="refresh"), "phase_and_prior_disagree"),
        (_set("deadlines", "lane_final_due_at", to="2027-01-19T10:00:00Z"),
         "deadlines_out_of_order"),
        (_set("deadlines", "producer_due_at", to="2027-01-19T12:30:00Z"),
         "composed_after_the_native_deadline"),
        (_set("topics", 0, "assignments", 0, "source_scope_ids", to=["other"]),
         "unknown_scope:T1"),
        (_set("topics", 0, "assignments", 0, "requirement", to="optional"), "no_lead_lane:T1"),
        (_set("topics", 0, "dependencies", to=["T2"]), None),
        (_set("topics", 0, "dependencies", to=["T1"]), "circular_dependency"),
        (_set("topics", 1, "topic_id", to="T1"), "topic_twice:T1"),
        (_set("scope", 0, "allowed_source_families", to=["MEETINGS"]),
         "lane_not_allowed:T1:DOCUMENTS:scope-fern"),
    ],
)  # fmt: skip
def test_a_request_that_breaks_the_contract_is_no_plan(
    tmp_path: Path, change: Change, why: str | None
) -> None:
    request = spoil(request_for(packet(tmp_path / "p")), change)
    if why is None:
        assert Plan.freeze(request).chain == (digest(request),)
        return
    with pytest.raises(PlanError) as error:
        Plan.freeze(request)
    assert why in error.value.reasons


@pytest.mark.parametrize("of", ["report", "synthesis"])
@pytest.mark.parametrize("mark", [False, 1, None])
def test_what_comes_back_carries_the_mark_of_its_request(
    tmp_path: Path, of: str, mark: object
) -> None:
    _, got, evidence = world(tmp_path)
    reports, synthesis = copy.deepcopy(got.reports), copy.deepcopy(got.synthesis)
    record, name = (reports[-1], reports[-1]["lane"]) if of == "report" else (synthesis, of)
    record["synthetic"] = mark
    reasons = check_historical(
        got.plan, reports, synthesis, evidence, parent_attempt_id=PARENT, used_attempts=(),
        now=got.finished,
    )  # fmt: skip
    assert f"another_mark_than_the_request:{name}" in reasons


def test_a_frozen_plan_does_not_follow_the_request_it_was_made_from(tmp_path: Path) -> None:
    request = request_for(packet(tmp_path / "p"))
    plan = Plan.freeze(request)
    before = plan.head
    request["topics"].clear()
    assert plan.head == before and plan.cells()


def _found(given: dict[str, Any]) -> None:
    """A worker that finds a topic of its own, in the mail."""
    place = {"source": "fern-mail@1", "place": "line:3"}
    given["new_topics"] = [
        {"id": "X1", "title": "The hinge", "decision_question": "Is it on time?",
         "reason": "the gate needs it", "sources": [place], "lane": "CORRESPONDENCE",
         "scope_id": invented.SCOPE, "material": True}
    ]  # fmt: skip
    claim = copy.deepcopy(given["claims"][0])
    given["claims"].append(
        {**claim, "claim_id": "C2", "topic_id": "X1", "lane": "CORRESPONDENCE",
         "assertion": "The hinge arrives on January 20.",
         "sources": [{**place, "readable": "Mail, 15 January 2027, line 3"}]}
    )  # fmt: skip
    given["topics"].append({**given["topics"][0], "topic_id": "X1"})


def test_a_material_find_extends_the_plan_and_every_lane_answers_the_new_one(
    tmp_path: Path,
) -> None:
    _, got, evidence = world(tmp_path, _found)
    assert got.shape == () and check(got, evidence) == ()
    assert len(got.plan.chain) == 2 and got.plan.chain[0] == evidence.request_sha256
    assert [r["phase"] for r in got.reports].count("initial") == 1
    # A report of the plan before stands only while its own cells are the same.
    old = pin(got.plan.request, "x")
    late = copy.deepcopy(got.reports)
    late[-1]["link"]["plan_pin"] = old
    reasons = check_historical(
        got.plan, late, got.synthesis, evidence, parent_attempt_id=PARENT, used_attempts=(),
        now=got.finished,
    )  # fmt: skip
    assert f"another_plan:{late[-1]['lane']}" in reasons
    extension = dict(got.plan.extensions[0])
    for change, why in (
        (_set("sequence", to=2), "extension_out_of_order"),
        (_set("previous_plan_pin", "sha256", to="0" * 64), "extension_of_another_plan"),
        (_set("added_topics", 0, "topic_id", to="T1"), "topic_twice:T1"),
        (_set("added_topics", 0, "scope_keys", to=["other"]), "unknown_scope:X1"),
    ):
        with pytest.raises(PlanError) as error:
            Plan(got.plan.request).extend(spoil(extension, change))
        assert why in error.value.reasons


# -------------------------------------------------------- what the worker says of sources


def _drop(lane: str) -> Change:
    """The worker leaves out a source and says that there was one fewer."""

    def change(given: dict[str, Any]) -> None:
        row = next(row for row in given["lanes"] if row["lane"] == lane)
        row["read"].pop()

    return change


def _lane(name: str, **values: object) -> Change:
    return lambda given: next(r for r in given["lanes"] if r["lane"] == name).update(values)


def _claim(**values: object) -> Change:
    return lambda given: given["claims"][0].update(values)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (_drop("CORRESPONDENCE"), "source_left_out:CORRESPONDENCE:T1"),
        (_lane("CORRESPONDENCE", found=0), "wrong_count:CORRESPONDENCE:T1"),
        (_lane("DOCUMENTS", read_to_the_end=False), "cell_incomplete:DOCUMENTS:T1"),
        (_lane("DOCUMENTS", current="stale"), "not_known_to_be_current:DOCUMENTS:T1"),
        (lambda g: g["lanes"][0]["read"][0].update(sha256="0" * 64),
         "source_is_not_as_found:DOCUMENTS:fern-log@1"),
        (lambda g: g["claims"][0]["sources"][0].update(place="line:99"),
         "place_not_found:DOCUMENTS:fern-log@1"),
        (_claim(sources=[]), "claim_without_a_source:C1"),
        (_claim(classification="derived"), "derived_from_nothing_said:C1"),
        (_claim(owner_basis=None), "owner_without_a_basis:C1"),
        (lambda g: g["claims"][0]["sources"][0].update(readable=" "), "no_readable_citation:C1"),
        (lambda g: g["topics"].pop(), "topic_missing:T2"),
        (lambda g: g["topics"][0].update(complete=False), "topic_partial:T1"),
        (_lane("DOCUMENTS", lane="CORRESPONDENCE"), None),
        (_claim(lane="CORRESPONDENCE"), "source_outside_the_assignment"),
    ],
)  # fmt: skip
def test_what_the_reader_did_not_find_is_refused(
    tmp_path: Path, change: Change, why: str | None
) -> None:
    if why is None:
        with pytest.raises(ReturnError):
            world(tmp_path, change)
        return
    _, got, evidence = world(tmp_path, change)
    assert any(reason.startswith(why) for reason in check(got, evidence))


def test_a_source_that_nobody_has_cannot_even_be_named(tmp_path: Path) -> None:
    with pytest.raises(ReturnError, match="not in the packet"):
        world(tmp_path, lambda g: g["claims"][0]["sources"][0].update(source="fern-log@7"))


@pytest.mark.parametrize("seconds", [-1, 0])
def test_a_source_at_the_cutoff_itself_does_not_count(tmp_path: Path, seconds: int) -> None:
    edge = iso(invented.FIRST + timedelta(seconds=seconds))
    more = (*SOURCES, source("edge", "DOCUMENTS", "Edge\n\nA fact.\n", available_at=edge,
                             effective_at=None))  # fmt: skip

    def also_read(given: dict[str, Any]) -> None:
        row = given["lanes"][0]
        row["found"], known = 2, {one["source"] for one in row["read"]}
        if "edge@1" not in known:
            row["read"].append({"source": "edge@1", "sha256": None})

    _, got, evidence = world(tmp_path, also_read, sources=more)
    reasons = check(got, evidence)
    if seconds:
        assert reasons == ()
    else:
        assert "source_not_before_the_cutoff:DOCUMENTS:edge@1" in reasons
        assert "covers_what_it_did_not_find:DOCUMENTS:T1" in reasons


def test_a_missing_source_is_not_called_not_applicable(tmp_path: Path) -> None:
    _, got, evidence = world(tmp_path, unavailable={"KNOWLEDGE_CAPTURE": "the site notes"})
    assert "source_unavailable:KNOWLEDGE_CAPTURE:T1" in check(got, evidence)
    reports = copy.deepcopy(got.reports)
    for report in reports:
        if report["lane"] in ("KNOWLEDGE_CAPTURE", "DOCUMENTS"):
            for row in report["coverage"]:
                row.update(disposition="not_applicable", not_applicable_reason="not needed")
    reasons = check_historical(
        got.plan, reports, got.synthesis, evidence, parent_attempt_id=PARENT, used_attempts=(),
        now=got.finished,
    )  # fmt: skip
    assert {f"called_not_applicable:{lane}:T1" for lane in ("KNOWLEDGE_CAPTURE", "DOCUMENTS")} <= (
        set(reasons)
    )


def test_the_reader_opens_the_files_and_does_not_believe_the_packet(tmp_path: Path) -> None:
    of = packet(tmp_path / "p")
    request = request_for(of)
    (of.folder / "fern-log.v1.txt").write_text("Gate B opens on January 29.\n")
    evidence = observe(of, request, of.cutoff)
    listing = evidence.listing("DOCUMENTS", invented.SCOPE)
    assert listing is not None and (listing.terminal, listing.sources) == (False, ())
    got = records(answer(of, request), of, Plan.freeze(request), PARENT)
    reasons = check(got, evidence)
    assert "not_read_to_the_end:DOCUMENTS:T1" in reasons
    assert "source_not_found:DOCUMENTS:fern-log@1" in reasons


# --------------------------------------------- whose answer it is, and when it came


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda r, s: r[0]["link"].update(request_id="other"), "another_request:"),
        (lambda r, s: r[0]["link"].update(request_revision=2), "another_revision:"),
        (lambda r, s: r[0]["link"].update(parent_attempt_id="job#2"), "another_parent:"),
        (lambda r, s: s["link"].update(plan_pin=pin({}, "x")), "another_plan:synthesis"),
        (lambda r, s: r[0].update(cutoff_at="2027-01-19T10:59:00Z"), "another_cutoff:"),
        (lambda r, s: r[0].update(cutoff_confirmed_at="2027-01-19T10:59:00Z"),
         "cutoff_not_confirmed:"),
        (lambda r, s: r[0].update(started_at="2027-01-19T10:00:00Z"), "began_before_its_release:"),
        (lambda r, s: r.pop(), "lane_missing:"),
        (lambda r, s: r.append(r[0]), "attempt_used_before"),
        (lambda r, s: r[0].update(limitations=["added later"]), "receipt_of_another_report:"),
        (lambda r, s: s.update(prior_binding={}), "another_prior"),
        (lambda r, s: s.update(result_kind="daily"), "result_of_another_kind"),
        (lambda r, s: s["topic_results"][0].update(claim_ids=[], citation_crosswalk=[]),
         "material_claim_dropped:C1"),
        (lambda r, s: s.pop("link"), "malformed"),
    ],
)  # fmt: skip
def test_the_answer_to_something_else_is_refused(
    tmp_path: Path, change: Callable[[list[dict[str, Any]], dict[str, Any]], object], why: str
) -> None:
    _, got, evidence = world(tmp_path)
    reports, synthesis = copy.deepcopy(list(got.reports)), copy.deepcopy(got.synthesis)
    change(reports, synthesis)
    reasons = check_historical(
        got.plan, reports, synthesis, evidence, parent_attempt_id=PARENT, used_attempts=(),
        now=got.finished,
    )  # fmt: skip
    assert any(reason.startswith(why) for reason in reasons)


def test_a_report_counts_once_and_a_late_one_is_late(tmp_path: Path) -> None:
    _, got, evidence = world(tmp_path)
    used = {got.reports[0]["attempt_id"]}
    assert check(got, evidence, used_attempts=used) == ("attempt_used_before",)
    of = packet(tmp_path / "late")
    request = request_for(of)
    slow = records(answer(of, request, minutes=55), of, Plan.freeze(request), PARENT)
    reasons = check(slow, observe(of, request, of.cutoff))
    assert "late:synthesis" in reasons and "late:DOCUMENTS" in reasons


def test_a_return_with_a_key_too_many_or_another_request_is_not_read(tmp_path: Path) -> None:
    of = packet(tmp_path / "p")
    request = request_for(of)
    plan = Plan.freeze(request)
    good = answer(of, request)
    import json

    assert read_return(json.dumps(good).encode(), of, plan) == good
    for change in (
        _set("extra", to=1),
        _set("request_sha256", to="0" * 64),
        _set("packet_id", to="M9"),
        _set("times", "finished", to="2026-12-27T19:00:00Z"),
        lambda g: g["claims"][0].pop("owner"),
    ):
        with pytest.raises(ReturnError):
            read_return(json.dumps(spoil(good, change)).encode(), of, plan)
    assert numbers_to_review(
        records(spoil(good, _claim(assertion="It costs $40.")), of, plan, PARENT).reports,
        of.texts(),
    ) == (("C1", "40"),)


# ------------------------------------------------------------- what became of a source


@pytest.mark.parametrize(
    ("changes", "found"),
    [
        ({}, "same"),
        ({"version": "2", "text": invented.LOG.replace("Gate B", "**Gate  B**")}, "form"),
        ({"version": "2", "authority": "superseded"}, "standing"),
        ({"version": "2", "effective_at": LATE}, "standing"),
        ({"version": "2", "text": invented.LOG.replace("22", "25")}, "content"),
        ({"version": "2", "text": invented.LOG.replace("January 22", "1/22")}, "content"),
        ({"text": invented.LOG.replace("22", "25")}, "changed_without_a_new_version"),
        ({"authority": "withdrawn"}, "changed_without_a_new_version"),
    ],
)
def test_two_versions_of_a_source_are_compared_and_not_judged(
    tmp_path: Path, changes: dict[str, Any], found: str
) -> None:
    first, later = packet(tmp_path / "a"), SOURCES[1] | changes
    if changes.get("version"):
        later |= {"available_at": LATE}
    again = packet(tmp_path / "b", "refresh", (SOURCES[0], later, SOURCES[2]))
    plan = Plan.freeze(request_for(first))
    answer_ = compare(
        observe(first, {}, first.cutoff), first.cutoff, observe(again, {}, again.cutoff),
        again.cutoff, plan,
    )  # fmt: skip
    assert answer_["DOCUMENTS:scope-fern:fern-log"] == found
    assert set(answer_.values()) == {found, "same"}


def test_form_is_only_how_the_words_are_set() -> None:
    same = same_but_for_form("## Gate B \u2013 opens\non  **January 22**")
    assert same == same_but_for_form("gate b - opens on January 22")
    assert same != same_but_for_form("gate b - opens on January 23")
    assert same_but_for_form("1.5") != same_but_for_form("15")


def test_a_place_in_a_workbook_copy_is_found_by_its_cells() -> None:
    copy_ = "Log!A2\ts\tGate B\t\nLog!C2\tn\t46044\t=B2+1\nLog!A3\ts\tHinge\t"
    assert place_text(copy_, "Log!A2:C2") == "Log!A2=Gate B\nLog!C2=46044"
    assert place_text(copy_, "Log!D9") is None and place_text(copy_, "Other!A2") is None
    assert place_text("a\n\nb", "line:3") == "b" and place_text("a\n\nb", "line:2") is None


# ---------------------------------------------------------------- a parent's workers


def test_a_child_runs_after_its_release_for_a_live_parent_in_a_free_slot(tmp_path: Path) -> None:
    plan = Plan.freeze(request_for(packet(tmp_path / "p")))
    times = plan.request["deadlines"]
    release, due = moment(times["release_at"]), moment(times["lane_final_due_at"])
    slots = ChildSlots(limit=2)

    def start(name: str, lane: str = "DOCUMENTS", at: Any = release, **o: Any) -> str | None:  # noqa: ANN401
        return slots.start(name, o.get("parent", "p1"), lane, plan, at, live=o.get("live", True))

    assert start("a", at=release - timedelta(seconds=1)) == "not_released"
    assert start("a", live=False) == "parent_has_no_claim"
    assert start("a", "PROJECT_CONTROLS") == "lane_not_asked"
    assert start("a", at=due) == "too_late"
    assert start("a") is None
    assert start("a", "MEETINGS") == "attempt_used_before"
    assert start("b") == "lane_already_running"
    assert start("b", "MEETINGS") is None
    assert start("c", "CORRESPONDENCE", parent="p2") == "no_free_slot"
    assert slots.finish("a", release + 5 * MINUTE) == 5 * MINUTE
    assert start("a") == "attempt_used_before"
    assert start("c", "CORRESPONDENCE", parent="p2") is None
    assert slots.stop("p1", release + 6 * MINUTE) == ("b",)
    assert set(slots.running) == {"c"} and slots.most == 2


# ---------------------------------------------------------------- the other pipeline


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (_set("deadlines", "cutoff_at", to="2027-01-19T07:44:00Z"), "daily_times_changed"),
        (_set("binding", "baseline_metric_keys", to=["TBRR.coord_open"]), "metric_keys_changed"),
        (lambda r: r["topics"].pop(), "standing_topic_missing"),
        (_set("pipeline_id", to="MPI-DDEP"), "pipeline_of_another_kind"),
        (lambda r: [t["assignments"].pop() for t in r["topics"]], "daily_lane_missing"),
    ],
)
def test_the_daily_request_keeps_its_own_times_topics_metrics_and_lanes(
    change: Change, why: str
) -> None:
    assert shape_faults(daily()) == [] and Plan.freeze(daily()).cells()
    with pytest.raises(PlanError) as error:
        Plan.freeze(spoil(daily(), change))
    assert why in error.value.reasons


def test_the_daily_producer_gets_six_receipts_and_no_other_pipelines_result(
    tmp_path: Path,
) -> None:
    plan = Plan.freeze(daily())
    reports = [{"lane": lane, "phase": "final"} for lane in invented.LANES]
    done = {"finished_at": "2027-01-19T08:30:00Z", "disposition": "qualified"}

    def told(result: dict[str, Any], *why: str, proof: str | None = "p") -> Verdict:
        return Verdict(why, subject_of(plan, reports, result), proof)

    good = to_daily(plan, reports, done, told(done))
    assert (good.admitted, good.late, len(good.receipts)) == (True, False, 6)
    assert to_daily(plan, reports[1:], done, told(done)).reasons == (
        "admitted_for_other_records", "six_final_receipts_needed",
    )  # fmt: skip
    # An empty list is no admission, wherever it comes from (C3).
    for said_so in ((), told(done, proof=None), HistoricalCheck()):
        refused = to_daily(plan, reports, done, said_so)
        assert (refused.admitted, refused.reasons) == (False, ("not_admitted_by_its_receipts",))
    late = "late:synthesis"
    assert not to_daily(plan, reports, done, told(done, late)).admitted
    said = {**done, "disposition": "late", "finished_at": "2027-01-19T10:00:00Z"}
    recovered = to_daily(plan, reports, said, told(said, late, "synthesis_late"))
    assert (recovered.admitted, recovered.late) == (True, True)
    next_day = {**said, "finished_at": "2027-01-20T10:00:00Z"}
    assert "too_late_for_its_day" in to_daily(plan, reports, next_day, told(next_day, late)).reasons
    _, got, _ = world(tmp_path)
    other = to_daily(got.plan, got.reports, got.synthesis, ())
    assert not other.admitted and other.reasons == ("request_of_another_pipeline",)


# ----------------------------------------------------------------- capacity


def test_d2_never_starts_before_a_release_and_the_leads_replay_agrees() -> None:
    """Six Meetings that overlap, two slots: the load of the older forecast."""
    shadow = Shadow()
    starts = (et(2027, 1, 11, 9), et(2027, 1, 11, 10), et(2027, 1, 11, 11))
    shadow.source.put(*(meeting(n, starts[n // 2]) for n in range(6)))
    report = shadow.at(shadow.clock.now)
    answer_ = compared(report, shadow.policy)
    assert (answer_["prior_pre_release_rows"], answer_["pre_release_rows"]) == (0, 0)
    assert len(answer_["jobs"]) == answer_["d2_jobs_forecast"] == 12
    assert min(row["queue_wait"] for row in answer_["jobs"]) >= 0
    on_time = sum(f.finishes is not None and f.finishes <= f.native_deadline
                  for f in report.forecasts)  # fmt: skip
    assert answer_["native_targets_met"] == on_time
    assert answer_["child_capacity"] == "unmeasured" and answer_["actual_device_ready"] == "unknown"
    assert answer_["durations"]["initial"] == {"basis": "assumed by the policy", "n": 0}
    measured = compared(report, shadow.policy, {Phase.INITIAL: [10.0, 14.0, 30.0]})
    assert measured["durations"]["initial"]["median_minutes"] == 14.0
    assert {r["duration"] for r in measured["jobs"]} == {14.0, 20.0}


# --------------------------------------------------- the daily pipeline's own files


def test_a_day_goes_through_the_same_checks_with_a_worker_for_each_lane(tmp_path: Path) -> None:
    day = Day.load(day_folder(tmp_path / "day"))
    request = request_for_day(day, CARRIED)
    assert shape_faults(request) == []
    plan = Plan.freeze(request)
    evidence = observe_day(day, request, plan.cutoff)
    assert len(evidence.receipts) == 6 and all(row.terminal for row in evidence.enumerations)
    parts = day_answers(day, request, "2027-01-12T05:00:00Z")
    given, attempts = joined(parts)
    got = records(given, day, plan, None, attempts)
    reasons = check(got, evidence, parent_attempt_id=None)
    assert (got.shape, reasons) == ((), ())
    # Judged as a run of before the receipts: that never admits (test_research_admission does).
    done = to_daily(got.plan, got.reports, got.synthesis, reasons)
    assert (done.admitted, done.reasons) == (False, ("not_admitted_by_its_receipts",))
    assert len({r["attempt_id"].partition(":")[0] for r in got.reports}) == 6
    for change in (
        lambda p: p.pop(),
        lambda p: p[1].update(attempt_id=p[0]["attempt_id"]),
        lambda p: p[1].update(lanes=p[0]["lanes"]),
        lambda p: p[1]["claims"].extend(p[0]["claims"]),
        lambda p: p[1].update(request_sha256="0" * 64),
        lambda p: p[1].update(topics=p[-1]["topics"]),
    ):
        wrong = copy.deepcopy(parts)
        change(wrong)
        with pytest.raises(ReturnError):
            joined(wrong)


def _day_find(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """A lane that does not work on the last topic finds one; the synthesis lists it again."""
    lane = next(p for p in parts if p["claims"] and p["lanes"][0]["lane"] == "DOCUMENTS")
    claim = lane["claims"][0]
    place = {k: v for k, v in claim["sources"][0].items() if k != "readable"}
    source = {
        "id": "DOC-NEW", "title": "The hinge", "decision_question": "Is it on time?",
        "reason": "the gate needs it", "sources": [place], "lane": "DOCUMENTS",
        "scope_id": lane["lanes"][0]["scope_id"], "material": True,
    }  # fmt: skip
    lane["new_topics"] = [source]
    lane["claims"].append({**claim, "claim_id": "NEW-1", "topic_id": "DOC-NEW"})
    parts[-1]["new_topics"] = [copy.deepcopy(source)]
    parts[-1]["topics"].append({**parts[-1]["topics"][0], "topic_id": "DOC-NEW"})
    return source


def test_a_lanes_new_topic_that_the_synthesis_lists_again_counts_once(tmp_path: Path) -> None:
    day = Day.load(day_folder(tmp_path / "day"))
    request = request_for_day(day, CARRIED)
    last = request["topics"][-1]
    last["assignments"] = [a for a in last["assignments"] if a["lane"] != "DOCUMENTS"]
    plan = Plan.freeze(request)
    evidence = observe_day(day, request, plan.cutoff)
    parts = day_answers(day, request, "2027-01-12T05:00:00Z")
    source = _day_find(parts)
    record = json.loads((tmp_path / "day" / "DOCUMENTS.json").read_bytes())["records"][0]
    copied = daily_source({**record, "authority": "noncontrolling_copy"}, "DOCUMENTS", "/x")
    assert copied["origin_relation"] == "derivative"  # a word of the common schema
    parts[-1]["result"]["set_aside"] = ["the archive copy does not control"]
    given, attempts = joined(parts)
    assert given["new_topics"] == [source]
    got = records(given, day, plan, None, attempts)
    assert (got.shape, check(got, evidence, parent_attempt_id=None)) == ((), ())
    assert (got.set_aside, got.notes) == ({}, ("the archive copy does not control",))
    added = got.plan.topics[-1]
    assert (added["topic_key"], added["scope_keys"]) == (None, [source["scope_id"]])
    assert {a["lane"] for a in added["assignments"]} == {
        c.lane for c in plan.cells() if c.scope_id == source["scope_id"]
    }
    parts[-1]["new_topics"][0]["title"] = "Another title"
    with pytest.raises(ReturnError, match="changed the new topic"):
        joined(parts)


def test_a_day_is_read_from_its_files_and_the_peers_cells_are_only_compared(
    tmp_path: Path,
) -> None:
    folder = day_folder(tmp_path / "day")
    day = Day.load(folder)
    request = request_for_day(day, CARRIED)
    plan = Plan.freeze(request)
    evidence = observe_day(day, request, plan.cutoff)
    cells = [
        {"topic_key": {t["topic_id"]: t["topic_key"] for t in plan.topics}[c.topic_id],
         "lane": c.lane, "scope_id": c.scope_id, "coverage_end_exclusive": iso(plan.cutoff),
         "coverage_start": "2027-01-12T05:00:00Z",
         "candidate_count": int(c.scope_id == "s-main"),
         "expected_enumerated_sources": [
             {"source_id": s["source_id"], "version": "1", "available_at": s["available_at"],
              "payload_sha256": s["payload_sha256"]}
             for s in day.document["sources"] if s["family"] == c.lane and c.scope_id == "s-main"]}
        for c in plan.cells()
    ]  # fmt: skip
    assert differences(plan, evidence, cells) == []
    assert differences(plan, evidence, cells[1:]) and differences(
        plan, evidence, [{**cells[0], "candidate_count": 7}, *cells[1:]]
    )
    seen = dict(day.document["sources"][0])
    record = {**seen, "family": "documents", "authority": "original_controlling", "version": "2"}
    answer_ = withheld_refusals(
        day, plan, evidence,
        [{**record, "available_at": iso(plan.cutoff)},
         {**record, "source_id": "before", "available_at": iso(plan.cutoff - MINUTE)},
         {**record, "source_id": "other", "scope_id": "elsewhere"}],
    )  # fmt: skip
    assert [text[:7] for text in answer_.values()] == ["not cou", "COUNTED", "refused"]
    (folder / "DOCUMENTS.json").write_text("{}")
    broken = observe_day(day, request, plan.cutoff)
    listing = broken.listing("DOCUMENTS", "s-main")
    assert listing is not None and not listing.terminal
    with pytest.raises(PacketError, match="not as listed"):
        Day.load(folder)


# ---- COR/NCS R02: authorized before it is read, and read as asked ------------------------


def _strict(got: Records, evidence: Evidence, given: ResearchReceipts | None) -> set[str]:
    reasons = check_research(
        got.plan, got.reports, got.synthesis, evidence, parent_attempt_id=PARENT,
        used_attempts=(), now=got.finished, receipts=given,
    )  # fmt: skip
    return {reason.split(":")[0] for reason in reasons}


def test_f2_an_added_topic_counts_when_its_controller_was_before_the_reader(
    tmp_path: Path,
) -> None:
    _, got, evidence = world(tmp_path, _found)
    given = simulated(got, evidence)
    assert _strict(got, evidence, given) == set() and given.authorizations
    assert _strict(got, evidence, None) == {"no_receipts"}
    rows = coverage_rows(got.plan, got.reports, evidence, given)
    assert {(r["from"], r["authorization"]) for r in rows} == {
        ("request", "asked_for_in_the_request"), ("extension", "established"),
    }  # fmt: skip
    # As the runs of before are told: their status stands, and nobody is said to have allowed it.
    old = coverage_rows(got.plan, got.reports, evidence)
    assert [r["status"] for r in old] == [r["status"] for r in rows]
    assert {r["authorization"] for r in old if r["from"] == "extension"} == {
        "in_scope_authorization_not_established"
    }


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda p: p["authorizations"].clear(), "authorization_not_established"),
        (lambda p: p["authorizations"].extend(p["authorizations"][:]),
         "authorization_not_established"),
        (lambda p: p["authorizations"][0].update(approved_by="w1"), "approved_by"),
        (lambda p: p["authorizations"][0].update(approved_at="2027-01-19T23:00:00Z"),
         "authorized_after_the_reading_began"),
        (lambda p: p["policy"].update(lanes=[]), "outside_the_policy"),
        (lambda p: p["reads"].clear(), "no_read_receipt"),
        (lambda p: [r.update(basis="planned") for r in p["reads"]], "read_not_observed"),
        (lambda p: p["reads"][0].update(read_from="2027-01-01T00:00:00Z", all_dates=False),
         "window_not_read"),
        (lambda p: [r["sources"].clear() for r in p["reads"]], "receipt_of_other_evidence"),
    ],
)  # fmt: skip
def test_f2_f5_what_is_not_authorized_or_not_observed_is_held(
    tmp_path: Path, change: Change, why: str
) -> None:
    _, got, evidence = world(tmp_path, _found)
    found = _strict(got, evidence, simulated(got, evidence, change))
    assert any(one.startswith(why) for one in found)

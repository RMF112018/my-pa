"""MPI-DDEP 07: the daily pipeline's own fictional day, read by the same adapter.

The day belongs to the daily pipeline and stays in its folder; no copy of it is kept here. This
module opens it from a folder, makes the common request of its planner's standing catalog, reads
every record itself, and gives the worker's return the same way as a Meeting's packet.

    PYTHONPATH=src:. python -m tests.ddep_joint.daily --fixture FOLDER --carry FILE --out FOLDER \
        [--controls FILE] [--expected FILE ...] [--withheld FILE] [--return RETURN.json ...]

`--carry` is the peer's own file of assignments for carried issues. Only its topic, lane and
scope are used; its expected sources are compared with what the reader found. `--return` takes
one whole return, or one for each lane worker and one for the synthesis.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from my_pa.application.joint_research import (
    DAILY_PIPELINE,
    LANES,
    Enumeration,
    Evidence,
    Plan,
    SourceReceipt,
    Window,
    check_historical,
    coverage_rows,
    digest,
    moment,
    numbers_to_review,
    same_but_for_form,
    stored,
)
from my_pa.application.joint_research_bridge import to_daily
from my_pa.application.joint_research_closure import Closures, account
from tests.ddep_joint.packets import Packet, PacketError, iso, pin
from tests.ddep_joint.restate import restated
from tests.ddep_joint.returns import joined, read_return, records, shape_faults

ROOT = (
    "SDCR/30-Features/Strategic Construction Intelligence/EXECUTIVE_BRIEFING/RESEARCH/REHEARSALS/"
    "MPI-DDEP-07-JOINT-RESEARCH-COMPOSITION-MEASUREMENT-R01/20261227T180406Z-GPT-JOINT-905a7f85/"
)
OBSERVER = "FIC-SCI-OBSERVER"
#: The peer's words for a record's standing, in the closed ones. A copy never rules.
AUTHORITY = {
    "original_controlling": "controlling", "noncontrolling_copy": None,
    "original_supporting": None, "original_correspondence": None, "attributed_observation": None,
}  # fmt: skip
_D, _C, _M, _P, _K, _E = LANES
#: Section C of the daily planner: the lead lane first, then every lane that is asked with it.
#: A lane that is asked "as needed" is asked: whether it was needed is known only afterwards.
CATALOG: dict[str, tuple[str, tuple[str, ...], str]] = {
    "DEVELOPMENTS": ("What changed", (_P, _D, _C, _M, _K, _E),
                     "What changed that matters since the last completed day?"),
    "RECONCILE": ("Open items", (_P, _D, _C, _M, _K, _E),
                  "What is the status of every open or unclear item, with its evidence?"),
    "CORRESPONDENCE": ("Correspondence", (_C, _E, _D, _M, _P),
                       "What does each relevant thread ask, of whom, and by when?"),
    "MEETING_OUTCOMES": ("Meeting outcomes", (_M, _C, _E),
                         "What did completed meetings decide, propose or leave open?"),
    "DOCUMENT_CHANGE": ("Documents", (_D, _C, _P),
                        "What changed in a governing document, and which version rules?"),
    "SCHEDULE_CONSTRAINT": ("Schedule and constraints", (_P, _D, _M, _C),
                            "What changed in schedule, constraints, buyout or commitments?"),
    "PULSE": ("Project Pulse", (_P, _D),
              "What is each of the 13 measures, with its date, unit and definition?"),
    "CAPTURE": ("Notes and captures", (_K, _E),
                "Which notes change an issue, a preference or a decision?"),
    "ENTITY": ("People and authority", (_E, _C, _M, _D),
               "Which change of a person, role or authority alters a decision?"),
}  # fmt: skip
#: Where the observer project is looked at: relevance and people only, never its operations.
_OBSERVED = {"DEVELOPMENTS", "RECONCILE", "CORRESPONDENCE", "ENTITY"}


def _pointers(value: object, at: str) -> Iterator[tuple[str, object]]:
    yield at, value
    rows = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(
        value, list) else ()  # fmt: skip
    for name, inner in rows:
        yield from _pointers(inner, f"{at}/{str(name).replace('~', '~0').replace('/', '~1')}")


def _payload(record: Mapping[str, Any]) -> str:
    return digest(record["payload"])


class Day(Packet):
    """The day in the terms of a packet: its records are the sources, a JSON pointer a place."""

    @classmethod
    def load(cls, folder: Path) -> Day:
        """`folder` is the peer's `source_only`. Each file is checked against the allowlists."""
        listed = {}
        for manifest in sorted(folder.glob("ROLE_*_MANIFEST.json")):
            for row in json.loads(manifest.read_bytes())["authorized_source_files"]:
                listed[Path(row["path"]).name] = row
        for name, row in listed.items():
            data = (folder / name).read_bytes()
            if (hashlib.sha256(data).hexdigest(), len(data)) != (row["sha256"], row["bytes"]):
                raise PacketError(f"not as listed: {name}")
        context = json.loads((folder / "PLANNER_CONTEXT.json").read_bytes())
        planes = {lane: json.loads((folder / f"{lane}.json").read_bytes()) for lane in LANES}
        if not all(one["synthetic"] is True for one in (context, *planes.values())):
            raise PacketError("not a fictional day")
        sources = [
            _source(record, lane, f"/records/{n}")
            for lane, plane in planes.items()
            for n, record in enumerate(plane["records"])
        ]
        document = {
            "packet_id": context["case_id"], "context": context, "planes": planes,
            "listed": listed, "cutoff_at": context["current_cutoff_exclusive"],
            "sources": sources,
            "enumeration": [
                {"family": lane, "scope_id": scope,
                 "descriptor": f"{lane}.json, every page of {scope}"}
                for lane, plane in planes.items() for scope in plane["enumeration"]["partitions"]
            ],
        }  # fmt: skip
        sha = hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()
        return cls(folder, document, sha)

    def text_of(self, source: Mapping[str, Any]) -> str:
        return json.dumps(source["payload"], ensure_ascii=False)

    def payloads(self) -> dict[str, tuple[str, Any]]:
        return {f"{s['source_id']}@{s['version']}": (f"{s['record_at']}/payload", s["payload"])
                for s in self.document["sources"]}  # fmt: skip


def _source(record: Mapping[str, Any], lane: str, at: str) -> dict[str, Any]:
    if record["family"].upper() != lane:
        raise PacketError("a record of another plane")
    return {
        **record, "family": lane, "sha256": record["payload_sha256"], "record_at": at,
        "authority": AUTHORITY[record["authority"]] if "authority" in record else None,
        "origin_id": record.get("origin_id", record["source_id"]),
        "origin_relation": "derivative" if record.get("authority") == "noncontrolling_copy"
        else "original",
        "locators": [name for name, _ in _pointers(record["payload"], f"{at}/payload")],
    }  # fmt: skip


def receipt_of(source: Mapping[str, Any], at: datetime) -> SourceReceipt:
    text = stored(source["payload"])
    effective, available = source.get("effective_at"), moment(source["available_at"])
    return SourceReceipt(
        lane=source["family"], scope_id=source["scope_id"], source_id=source["source_id"],
        version=str(source["version"]), content_sha256=_payload(source), size=len(text),
        words_sha256=same_but_for_form(text.decode()), origin_id=source["origin_id"],
        origin_relation=source["origin_relation"], authority=source["authority"],
        available_at=available, effective_at=None if effective is None else moment(effective),
        observed_at=max(at, available),
        places=tuple((name, digest(value)) for name, value in
                     _pointers(source["payload"], f"{source['record_at']}/payload")),
    )  # fmt: skip


def observe_day(day: Day, request: Mapping[str, Any], at: datetime) -> Evidence:
    """Go through every page of every partition and open each record that a page names.

    The dates are those that the index itself says it lists. The planner's start is what was
    asked, so it proves nothing about what was read: an index that is silent leaves `None`.
    """
    receipts, rows = [], []
    sources = {(s["family"], s["record_at"]): s for s in day.document["sources"]}
    for lane, plane in day.document["planes"].items():
        # From the disk again: the reader does not take the planner's copy.
        data = (day.folder / f"{lane}.json").read_bytes()
        same = hashlib.sha256(data).hexdigest() == day.document["listed"][f"{lane}.json"]["sha256"]
        size = plane["enumeration"]["page_size"]
        for scope, part in plane["enumeration"]["partitions"].items():
            named = [one for page in part["pages"] for one in page]
            keys = []
            for one in named if same else ():
                source = sources.get((lane, one["record_locator"]))
                if source is None or _payload(source) != source["payload_sha256"]:
                    continue
                said = (source["source_id"], source["version"], source["scope_id"])
                if said != (one["source_id"], one["version"], scope):
                    continue
                receipts.append(receipt_of(source, at))
                keys.append(receipts[-1].key)
            whole = (
                part["terminal"] is True
                and len(set(keys)) == len(named) == part["candidate_count"]
                and all(len(page) == size for page in part["pages"][:-1])
                and len(part["pages"][-1]) <= size
            )
            told = part.get("window")
            window = None if told is None else Window(moment(told["start"]), moment(told["end"]))
            rows.append(
                Enumeration(lane, scope, f"{lane}.json, every page of {scope}",
                            tuple(sorted(keys)), whole, (), at, window)
            )  # fmt: skip
    return Evidence(digest(request), tuple(receipts), tuple(rows))


def request_for_day(
    day: Day, carried: Sequence[Mapping[str, Any]], controls: Sequence[Mapping[str, Any]] = ()
) -> dict[str, Any]:
    context, listed = day.document["context"], day.document["listed"]

    def file(name: str) -> dict[str, Any]:
        row = listed[name]
        return {k: row[k] for k in ("workspace_id", "path", "version", "sha256", "bytes")}

    heads = json.loads((day.folder / "PRIOR_MOCK_HEADS.json").read_bytes())["heads"]
    scopes = [row["scope_id"] for row in context["project_mapping"]]
    operated = [scope for scope in scopes if scope != OBSERVER]

    def assigned(lane: str, where: list[str], lead: bool, question: str) -> dict[str, Any]:
        return {
            "lane": lane, "requirement": "required",
            "reason": "leads this topic" if lead else "its sources can bear on this topic",
            "source_scope_ids": where, "questions": [question],
            "closure_criteria": ["every page read to its end", "an open item stays open without "
                                 "proof that it is closed"],
            "search_window_start": context["coverage_start"],
            "history_rule": "older items that are still open are read again",
            "required_source_designations": [],
        }  # fmt: skip

    def topic(
        name: str, key: str, title: str, question: str, origin: dict[str, Any],
        lanes: Mapping[str, list[str]], lead: str,
    ) -> dict[str, Any]:  # fmt: skip
        return {
            "topic_id": name, "topic_key": key, "title": title, "origin": origin,
            "scope_keys": [s for s in scopes if any(s in where for where in lanes.values())],
            "decision_question": question, "priority": "normal", "required": True,
            "lead_lane": lead, "dependencies": [], "exclusions": [],
            "assignments": [assigned(lane, where, lane == lead, question)
                            for lane, where in lanes.items()],
            "output_requirements": ["findings with their sources", "what is not known"],
        }  # fmt: skip

    topics = []
    for n, (key, (title, lanes, question)) in enumerate(CATALOG.items(), 1):
        where = {
            lane: scopes if key in _OBSERVED and lane in (_C, _E) else operated for lane in lanes
        }
        origin: dict[str, Any] = {
            "kind": "standing", "basis": "the daily planner's catalog", "refs": [],
            "confidence": "authoritative",
        }  # fmt: skip
        topics.append(
            topic(f"D{n}", f"EB.STANDING.{key}", title, question, origin, where, lanes[0])
        )
    findings = {f"EB.CARRY.{f['action_id']}": f for f in heads["ACTION"]["body"]["findings"]}
    if findings.keys() != {cell["topic_key"] for cell in carried}:
        raise PacketError("the carried issues are not those of the earlier register")
    for n, (key, finding) in enumerate(findings.items(), len(topics) + 1):
        asked: dict[str, list[str]] = {}
        for cell in carried:
            if cell["topic_key"] == key:
                asked.setdefault(cell["lane"], []).append(cell["scope_id"])
        origin = {
            "kind": "carry_forward", "basis": "open in the earlier register",
            "confidence": "supported",
            "refs": [{"system": "synthetic_mock_register", "record_id": finding["action_id"],
                      "version": str(heads["ACTION"]["body"]["version"]),
                      "sha256": heads["ACTION"]["body_sha256"], "locator": finding["source"]}],
        }  # fmt: skip
        question = f"What is the status of this now, with proof: {finding['summary']}?"
        topics.append(topic(f"D{n}", key, finding["summary"], question, origin, asked,
                            next(iter(asked))))  # fmt: skip
    times = {
        "release_at": "simulated_release_at", "cutoff_at": "current_cutoff_exclusive",
        **{k: k for k in ("initial_receipt_target_at", "followup_request_target_at",
                          "lane_final_due_at", "synthesis_due_at", "producer_due_at",
                          "hard_stop_at")},
    }  # fmt: skip
    return {
        "schema": "shared-research-v1", "kind": "request", "synthetic": True,
        "request_id": f"{context['case_id']}-REQUEST", "pipeline_id": DAILY_PIPELINE,
        "pipeline_run_id": context["case_id"], "revision": 1, "supersedes": None,
        "created_at": context["simulated_release_at"], "requester": "daily planner (simulated)",
        "purpose": "Research for one fictional daily briefing", "priority": "high",
        "binding": {
            "kind": "daily_briefing", "operating_date": context["operating_date"],
            "timezone": context["timezone"], "previous_ready": file("PRIOR_READY.json"),
            "heads": [
                {"system": "synthetic_mock_register", "record_id": head["body"]["mock_head_id"],
                 "version": str(head["body"]["version"]), "sha256": head["body_sha256"],
                 "locator": f"/heads/{name}/body"}
                for name, head in sorted(heads.items())
            ],
            "control_pins": [*controls, file("PLANNER_CONTEXT.json")],
            "baseline_metric_keys": context["standing_metric_keys"], "bootstrap_gap": None,
        },
        "scope": [
            {"scope_id": row["scope_id"], "kind": "project", "subject_id": row["scope_id"],
             "relationship": row["R04_semantic_role"],
             "access_policy_ref": file("PLANNER_CONTEXT.json"),
             "allowed_source_families": [_C, _E] if row["scope_id"] == OBSERVER else list(LANES),
             "exclusions": ["its operations and measures"] if row["scope_id"] == OBSERVER
             else ["Meeting preparation"]}
            for row in context["project_mapping"]
        ],
        "authority_pins": [file("PLANNER_CONTEXT.json")],
        "source_boundary": "my_pa_authorized_only",
        "deadlines": {name: context[theirs] for name, theirs in times.items()},
        "topics": topics, "producer_id": "daily producer (simulated)",
        "return_route_id": f"day-exchange/{context['operating_date']}/simulated",
    }  # fmt: skip


def differences(
    plan: Plan, evidence: Evidence, expected: Sequence[Mapping[str, Any]]
) -> list[str]:  # fmt: skip
    """Where the peer's frozen cells and what was planned and found here are not the same."""
    keys = {topic["topic_id"]: topic["topic_key"] for topic in plan.topics}
    made = {(keys[cell.topic_id], cell.lane, cell.scope_id) for cell in plan.cells()}
    wanted = {(c["topic_key"], c["lane"], c["scope_id"]): c for c in expected}
    faults = [f"only here: {cell}" for cell in sorted(made - wanted.keys())]
    faults += [f"only there: {cell}" for cell in sorted(wanted.keys() - made)]
    for (key, lane, scope), cell in wanted.items():
        found = evidence.listing(lane, scope)
        seen = {
            (r.source_id, r.version, r.content_sha256, r.available_at)
            for r in evidence.before(moment(cell["coverage_end_exclusive"]), lane, scope)
        }
        theirs = {(s["source_id"], s["version"], s["payload_sha256"], moment(s["available_at"]))
                  for s in cell["expected_enumerated_sources"]}  # fmt: skip
        if found is None or not found.terminal or seen != theirs:
            faults.append(f"other sources: {key} {lane} {scope}")
        elif found.window is not None and found.window != Window(
            moment(cell["coverage_start"]), moment(cell["coverage_end_exclusive"])
        ):
            faults.append(f"another window: {key} {lane} {scope}")
        elif len(seen) != cell["candidate_count"]:
            faults.append(f"another count: {key} {lane} {scope}")
    return faults


def withheld_refusals(
    day: Day, plan: Plan, evidence: Evidence, held_back: Sequence[Mapping[str, Any]]
) -> dict[str, str]:  # fmt: skip
    """What happens to each record that must not count, when it turns up all the same."""
    answer = {}
    allowed = {cell.scope_id for cell in plan.cells()}
    for n, record in enumerate(held_back):
        name = f"{record['source_id']}@{record['version']}"
        if record["scope_id"] not in allowed:
            answer[name] = "refused before its text: a scope that was not asked"
            continue
        source = _source(record, record["family"].upper(), f"/records/{900 + n}")
        found = receipt_of(source, plan.cutoff + timedelta(hours=1))
        more = replace(evidence, receipts=(*evidence.receipts, found))
        counted = found in more.before(plan.cutoff, found.lane, found.scope_id)
        answer[name] = "COUNTED" if counted else "not counted: not before the cutoff"
    return answer


def restated_day(
    parts: Sequence[bytes], first: Sequence[bytes], families: Mapping[str, str],
    closures: Closures | None = None,
) -> tuple[list[str], list[tuple[str, str]], float, dict[str, dict[str, Any]]]:  # fmt: skip
    """Each worker's second statement beside its first.

    Gives faults, changed numbers, real seconds, and the open questions of a lane that another
    lane answers, each with the trace of its resolution, for a person to read.

    The lanes restate side by side and the synthesis after them, so the longest lane counts.
    """
    old = {json.loads(data)["attempt_id"]: data for data in first}
    faults: list[str] = []
    review: list[tuple[str, str]] = []
    lanes, last = [0.0], 0.0
    asked: dict[str, tuple[str, str]] = {}
    questions: dict[str, dict[str, Any]] = {}
    said: list[dict[str, Any]] = []
    topics: dict[str, Any] = {}
    ended: list[datetime] = []
    began: datetime | None = None
    for data in parts:
        new = json.loads(data)
        block = new.get("restatement") or {}
        was = old.pop(block.get("of_attempt"), None)
        if was is None:
            faults.append(f"restates_no_first_return:{new['attempt_id']}")
            continue
        got = restated(was, data, None, None, families)
        faults += [f"{new['attempt_id']}:{fault}" for fault in got.faults]
        review += got.review
        if new["result"] is None:
            lanes.append(got.seconds)
            ended.append(moment(block["finished"]))
        else:
            last, began = got.seconds, moment(block["started"])
            topics = {topic["topic_id"]: topic for topic in new["topics"]}
        said += new["claims"]
        questions |= {claim["claim_id"]: claim for claim in new["claims"]}
        asked |= {name: (gap["lane"], gap["scope_id"]) for gap in block["gaps"]
                  if gap["disposition"] == "open_question"
                  for name in gap["claim_ids"]}  # fmt: skip
    faults += [f"not_restated:{name}" for name in sorted(old)]
    if began is None or any(began < end for end in ended):
        faults.append("synthesis_before_its_lanes")
    closed: dict[str, dict[str, Any]] = {}
    used = set()
    for name, (lane, scope) in asked.items():
        question = questions.get(name, {})
        topic = topics.get(str(question.get("topic_id")), {})
        if topic.get("questions"):
            continue
        why = ["no single resolution"]
        trace: dict[str, Any] = {}
        if question and topic and closures is not None:
            why, trace = closures.check(question, lane, scope, topic, said)
            used.add(name)
        if why:
            faults.append(f"open_question_not_in_its_topic:{name}")
            faults += [f"not_closed:{name}:{reason}" for reason in why]
        else:
            closed[name] = trace
    faults += [f"resolution_of_no_open_question:{row.get('question')}"
               for row in (closures.rows if closures else ())
               if row.get("question") not in used]  # fmt: skip
    return faults, review, max(lanes) + last, closed


def _take(
    paths: Sequence[Path],
    first: Sequence[Path],
    day: Day,
    plan: Plan,
    evidence: Evidence,
    save: Callable[[str, object], None],
    resolutions: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    faults: list[str] = []
    changed: list[tuple[str, str]] = []
    closed: dict[str, dict[str, Any]] = {}
    more = 0.0
    try:
        parts = [path.read_bytes() for path in paths]
        if first or any(json.loads(part).get("restatement") for part in parts):
            families = {receipt.key: receipt.lane for receipt in evidence.receipts}
            faults, changed, more, closed = restated_day(
                parts, [path.read_bytes() for path in first], families,
                Closures(resolutions, plan, evidence, day.payloads()),
            )  # fmt: skip
        given, attempts = joined([json.loads(part) for part in parts])
        read = read_return(json.dumps(given).encode(), day, plan)
        got = records(read, day, plan, None, attempts, more)
    except (ValueError, KeyError, TypeError) as error:
        return {"admitted": False, "reasons": [f"unreadable: {error!r}"]}
    reasons = check_historical(
        got.plan, got.reports, got.synthesis, evidence,
        parent_attempt_id=None, used_attempts=(), now=got.finished,
    )  # fmt: skip
    save("RECORDS.json", {"reports": got.reports, "synthesis": got.synthesis})
    rows = coverage_rows(got.plan, got.reports, evidence)
    save("COVERAGE_CROSSWALK.json", rows)
    questions, lost = account(
        got.reports, got.synthesis, Closures(resolutions, got.plan, evidence, day.payloads())
    )
    save("CLOSURE_CROSSWALK.json", {"questions": questions, "faults": lost})
    done = to_daily(got.plan, got.reports, got.synthesis, (*faults, *got.shape, *reasons, *lost))
    return {
        "admitted": done.admitted, "late": done.late, "reasons": list(done.reasons),
        "numbers_to_review": numbers_to_review(got.reports, day.texts()),
        "numbers_changed_since_the_first_return": changed,
        "questions_answered_by_another_lane": closed,
        "seconds": got.seconds, "set_aside_notes": list(got.notes),
    }  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--carry", type=Path, required=True)
    parser.add_argument("--controls", type=Path, help="pins of the specifications in force")
    parser.add_argument("--expected", type=Path, nargs="*", default=[])
    parser.add_argument("--withheld", type=Path)
    parser.add_argument("--return", dest="returns", type=Path, nargs="*", default=[])
    parser.add_argument("--restates", type=Path, nargs="*", default=[])
    parser.add_argument("--resolutions", type=Path, help="how each closed question was closed")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out: Path = args.out
    out.mkdir(parents=True)

    def save(name: str, record: object) -> None:
        (out / name).write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")

    day = Day.load(args.fixture)
    request = request_for_day(
        day,
        json.loads(args.carry.read_bytes())["cells"],
        json.loads(args.controls.read_bytes()) if args.controls else (),
    )
    plan = Plan.freeze(request)
    evidence = observe_day(day, request, plan.cutoff)
    (out / "REQUEST.json").write_bytes(stored(request))
    (out / "REQUEST.sha256").write_text(digest(request) + "\n")
    expected = [c for path in args.expected for c in json.loads(path.read_bytes())["cells"]]
    report: dict[str, Any] = {
        "request": pin(request, "REQUEST.json"), "shape_faults": shape_faults(request),
        "topics": len(plan.topics), "cells": len(plan.cells()),
        "records_read": len(evidence.receipts), "partitions": len(evidence.enumerations),
        "partitions_read_to_the_end": sum(e.terminal for e in evidence.enumerations),
        "expected_cells": len(expected),
        "differences": differences(plan, evidence, expected) if expected else None,
    }  # fmt: skip
    if args.withheld:
        held_back = json.loads(args.withheld.read_bytes())["records"]
        report["withheld"] = withheld_refusals(day, plan, evidence, held_back)
    save("SOURCE_RECEIPTS.json", [
        {"source": r.key, "lane": r.lane, "scope_id": r.scope_id, "payload_sha256":
         r.content_sha256, "bytes": r.size, "authority": r.authority, "origin": r.origin_relation,
         "available_at": iso(r.available_at), "observed_at": iso(r.observed_at),
         "places": len(r.places)}
        for r in evidence.receipts
    ])  # fmt: skip
    if args.returns:
        report["return"] = _take(
            args.returns, args.restates, day, plan, evidence, save,
            json.loads(args.resolutions.read_bytes())["rows"] if args.resolutions else (),
        )  # fmt: skip
    save("CHECK.json", report)
    print(json.dumps(report, indent=1)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

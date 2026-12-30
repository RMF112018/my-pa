"""MPI-DDEP 07: what a worker wrote back, turned into the records of the common contract.

Nothing is added for the worker: a value that it left out is refused, not filled in. The pins and
the shape are made here; digests, counts and places stay as the worker gave them, so that
`check_research` compares them with what the independent reader found.

**Two clocks.** A worker works in real time and a packet is in invented time. The work is taken
to begin at the packet's cutoff, and each real duration is added to it unchanged. So a worker
that takes too long is late in the packet's time as well.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from itertools import pairwise
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from my_pa.application.joint_research import Plan, digest, moment
from tests.ddep_joint.packets import Packet, iso, pin

SCHEMA = Path(__file__).parent / "fixtures" / "12_COMMON_RESEARCH_SCHEMA_V1.json"
METHOD = "mpi-ddep-07-local-adapter-1"
_TIMES = ("started", "first_source_opened", "last_source_read", "synthesis_started", "finished")
_KEYS = {
    "": {"schema", "packet_id", "request_sha256", "attempt_id", "worker", "times", "lanes",
         "claims", "new_topics", "topics", "result"},
    "lanes": {"lane", "scope_id", "found", "read", "read_to_the_end", "current", "gaps"},
    "claims": {"claim_id", "topic_id", "lane", "assertion", "classification", "sources",
               "contrary", "authority_basis", "chronology", "owner", "owner_basis", "due_at",
               "date_class", "numeric_basis", "material", "implication", "limitations",
               "next_question"},
    "new_topics": {"id", "title", "decision_question", "reason", "sources", "lane", "scope_id",
                   "material"},
    "topics": {"topic_id", "complete", "decision_context", "chronology", "changes", "conflicts",
               "options", "questions", "ownership_and_dates", "implications"},
}  # fmt: skip
#: The second form of a return adds what was missing in the first; the first stays readable.
FIRST, SECOND = "mpi-ddep-07-worker-return-v1", "mpi-ddep-07-worker-return-v2"
_RESULT = {"kind", "basis", "set_aside", "set_aside_notes", "limitations"}
_ASIDE = {"source", "lane", "scope_id", "reason"}


class ReturnError(ValueError):
    """The worker's return cannot be read as one. Its own bytes are kept as they are."""


@cache
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA.read_text()))


def shape_faults(record: object) -> list[str]:
    """Against the peer's own schema file, unchanged."""
    kind = record.get("kind") if isinstance(record, dict) else None
    schema = {"$ref": f"#/$defs/{kind}", "$defs": _validator().schema["$defs"]}
    found = Draft202012Validator(schema).iter_errors(record)
    return [f"{'.'.join(map(str, e.absolute_path))}: {e.message[:160]}" for e in found]


@dataclass(frozen=True)
class Records:
    plan: Plan
    reports: tuple[dict[str, Any], ...]
    synthesis: dict[str, Any]
    set_aside: dict[str, str]
    #: What a daily synthesis says there in plain words. It decides nothing; it is only kept.
    notes: tuple[str, ...]
    #: Real seconds between the worker's own five times.
    seconds: dict[str, float]
    finished: datetime
    shape: tuple[str, ...]


def _exact(value: Mapping[str, Any], keys: set[str], where: str) -> None:
    if not isinstance(value, dict) or set(value) != keys:
        odd = sorted(set(value) ^ keys) if isinstance(value, dict) else "no object"
        raise ReturnError(f"{where}: {odd}")


def read_return(data: bytes, packet: Packet, plan: Plan) -> dict[str, Any]:
    try:
        given = json.loads(data)
    except ValueError as error:
        raise ReturnError("not JSON") from error
    new = isinstance(given, dict) and given.get("schema") == SECOND
    _exact(given, _KEYS[""] | ({"restatement"} if new else set()), "return")
    if new and given["result"] is not None:
        _exact(given["result"], _RESULT, "result")
        for n, row in enumerate(given["result"]["set_aside"]):
            _exact(row, _ASIDE, f"set_aside[{n}]")
    for part in ("lanes", "claims", "new_topics", "topics"):
        for n, row in enumerate(given[part]):
            stated = {"read_from"} & row.keys() if part == "lanes" else set()
            _exact(row, _KEYS[part] | stated, f"{part}[{n}]")
    if given["schema"] not in (FIRST, SECOND):
        raise ReturnError("another schema")
    if (given["packet_id"], given["request_sha256"]) != (packet.packet_id, plan.chain[0]):
        raise ReturnError("the return of another packet or request")
    times = [moment(given["times"][name]) for name in _TIMES]
    if times != sorted(times):
        raise ReturnError("its times do not follow each other")
    return dict(given)


def joined(parts: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], dict[str, str]]:
    """The returns of separate lane workers and of the synthesis worker, as one return.

    A lane worker leaves `topics` empty and gives `result` as `null`; the synthesis worker, the
    last in time, gives both and no lanes. The second answer names each lane's own attempt.
    """
    if len(parts) == 1:
        return dict(parts[0]), {}
    last = [part for part in parts if part["result"] is not None]
    lanes = [part for part in parts if part["result"] is None]
    if len(last) != 1 or last[0]["lanes"] or any(part["topics"] for part in lanes):
        raise ReturnError("one synthesis, and lanes without one, are needed")
    attempts: dict[str, str] = {}
    for part in lanes:
        names = {row["lane"] for row in part["lanes"]}
        if len(names) != 1 or names & attempts.keys():
            raise ReturnError("a lane worker answers one lane, and no other answers it")
        if any(row["lane"] not in names for row in (*part["claims"], *part["new_topics"])):
            raise ReturnError("a lane worker that speaks for another lane")
        attempts[names.pop()] = part["attempt_id"]
    if len({*attempts.values(), last[0]["attempt_id"]}) != len(parts):
        raise ReturnError("each worker has its own attempt")
    for name in ("packet_id", "request_sha256", "schema"):
        if len({part[name] for part in parts}) != 1:
            raise ReturnError(f"parts of different work: {name}")
    topics = [row for part in lanes for row in part["new_topics"]]
    proposed = {row["id"]: row for row in topics}
    for row in last[0]["new_topics"]:
        # The synthesis answers what the lanes found, and may list it again as it was.
        if row["id"] not in proposed:
            topics.append(row)
        elif row != proposed[row["id"]]:
            raise ReturnError(f"the synthesis changed the new topic {row['id']}")
    times = dict(last[0]["times"])
    times["started"] = min(part["times"]["started"] for part in lanes)
    times["first_source_opened"] = min(p["times"]["first_source_opened"] for p in lanes)
    times["last_source_read"] = max(part["times"]["last_source_read"] for part in lanes)
    return {
        **last[0], "times": times,
        "lanes": [row for part in lanes for row in part["lanes"]],
        "claims": [row for part in parts for row in part["claims"]],
        "new_topics": topics,
    }, attempts  # fmt: skip


def records(
    given: Mapping[str, Any],
    packet: Packet,
    plan: Plan,
    parent: str | None,
    attempts: Mapping[str, str] | None = None,
    restating: float = 0.0,
) -> Records:
    """`restating`: real seconds that a second statement took, after the first had finished."""
    try:
        return _records(given, packet, plan, parent, attempts or {}, restating)
    except (KeyError, TypeError, AttributeError) as error:
        raise ReturnError(f"not as described: {error!r}") from error


def _records(
    given: Mapping[str, Any],
    packet: Packet,
    plan: Plan,
    parent: str | None,
    attempts: Mapping[str, str],
    restating: float,
) -> Records:
    real = {name: moment(given["times"][name]) for name in _TIMES}

    more = timedelta(seconds=restating)

    def at(name: str) -> str:
        after = more if name == "finished" else timedelta(0)
        return iso(plan.cutoff + (real[name] - real["started"]) + after)

    base = {"schema": "shared-research-v1", "synthetic": True}
    where = f"runs/{packet.packet_id}/{given['attempt_id']}"

    def link(of: Plan) -> dict[str, Any]:
        head = of.extensions[-1] if of.extensions else of.request
        return {
            "request_id": of.request["request_id"], "pipeline_id": of.request["pipeline_id"],
            "pipeline_run_id": of.request["pipeline_run_id"],
            "request_revision": of.request["revision"],
            "request_pin": pin(of.request, f"{where}/request.json"),
            "plan_pin": pin(head, f"{where}/plan.json"), "parent_attempt_id": parent,
        }  # fmt: skip

    lanes = _Lanes(given, packet, at("last_source_read"), attempts)
    head, early = plan, []
    if given["new_topics"]:
        # The proposals come first, under the plan as it was; then the plan is extended.
        for lane in sorted({topic["lane"] for topic in given["new_topics"]}):
            early.append(lanes.report(base, link(plan), plan, lane, "initial", at))
        material = [topic for topic in given["new_topics"] if topic["material"]]
        if material:
            head = plan.extend(
                {
                    **base, "kind": "extension", "link": link(plan), "sequence": 1,
                    "previous_plan_pin": link(plan)["plan_pin"],
                    "created_at": at("last_source_read"),
                    "approved_by": "simulated controller: scope unchanged",
                    "added_topics": [_added(topic, plan) for topic in material],
                    "proposal_pins": [pin(r, f"{where}/{r['lane']}.initial.json") for r in early],
                    "reason": "; ".join(topic["reason"] for topic in material),
                }
            )  # fmt: skip
    asked = sorted({cell.lane for cell in head.cells()})
    final = [lanes.report(base, link(head), head, lane, "final", at) for lane in asked]
    synthesis = _synthesis(given, base, link(head), head, final, at, where)
    shape = [f"{r['kind']}:{r.get('lane', '')}: {why}" for r in (*early, *final, synthesis,
             *head.extensions, head.request) for why in shape_faults(r)]  # fmt: skip
    seconds = {f"{a}_to_{b}": (real[b] - real[a]).total_seconds() for a, b in pairwise(_TIMES)}
    if restating:
        seconds["restatement"] = restating
    seconds["total"] = (real["finished"] - real["started"] + more).total_seconds()
    daily = plan.request["binding"]["kind"] == "daily_briefing"
    aside = {
        f"{row['lane']}:{row['scope_id']}:{row['source'].rpartition('@')[0]}": row["reason"]
        for row in given["result"]["set_aside"]
        if not (daily and isinstance(row, str))
    }
    notes = (
        *(row for row in given["result"]["set_aside"] if daily and isinstance(row, str)),
        *given["result"].get("set_aside_notes", ()),
    )
    return Records(
        head, (*early, *final), synthesis, aside, notes, seconds,
        plan.cutoff + timedelta(seconds=seconds["total"]), tuple(shape),
    )  # fmt: skip


def _added(topic: Mapping[str, Any], plan: Plan) -> dict[str, Any]:
    """The worker's topic, asked of every lane that the request already asks in its scope."""
    scope, question = topic["scope_id"], topic["decision_question"]
    asked: dict[str, dict[str, Any]] = {}
    for known in plan.request["topics"]:
        for one in known["assignments"]:
            if scope in one["source_scope_ids"]:
                asked.setdefault(one["lane"], one)
    like: dict[str, Any] = json.loads(json.dumps(plan.request["topics"][-1]))
    return {
        **like, "topic_id": topic["id"], "topic_key": None, "title": topic["title"],
        "dependencies": [], "decision_question": question, "lead_lane": topic["lane"],
        "scope_keys": [scope],
        "assignments": [
            {**one, "source_scope_ids": [scope], "questions": [question],
             "requirement": "required", "reason": "its sources can bear on this new topic"}
            for one in asked.values()
        ],
        "origin": {"kind": "discovered", "basis": topic["reason"], "refs": [],
                   "confidence": "supported"},
    }  # fmt: skip


class _Lanes:
    def __init__(
        self, given: Mapping[str, Any], packet: Packet, seen: str, attempts: Mapping[str, str]
    ) -> None:
        self.attempts = attempts
        self.given, self.seen = given, seen
        self.known = {f"{s['source_id']}@{s['version']}": s for s in packet.document["sources"]}
        self.descriptors = packet.descriptors
        self.rows = {(row["lane"], row["scope_id"]): row for row in given["lanes"]}
        if len(self.rows) != len(given["lanes"]):
            raise ReturnError("a lane twice")

    def _source(self, key: str, place: str | None, sha: str | None) -> dict[str, Any]:
        source = self.known.get(key)
        if source is None:
            raise ReturnError(f"a source that is not in the packet: {key}")
        place = place or source["locators"][0]
        return {
            "source_ref_id": f"{key}#{place}", "scope_id": source["scope_id"],
            "family": source["family"], "record_id": source["source_id"],
            "version": str(source["version"]), "content_sha256": sha or source["sha256"],
            "locator": place, "citation": f"{source['title']}, {place}",
            "origin_id": source["origin_id"], "origin_relation": source["origin_relation"],
            "effective_at": source["effective_at"], "available_at": source["available_at"],
            "observed_at": self.seen,
            "verification_class": "original_read" if source["origin_relation"] == "original"
            else "reported",
            "authority_basis": source["authority"] or "not stated",
        }  # fmt: skip

    def report(
        self, base: dict[str, Any], link: dict[str, Any], plan: Plan, lane: str, phase: str,
        at: Any,  # noqa: ANN401
    ) -> dict[str, Any]:  # fmt: skip
        topics = {cell.topic_id for cell in plan.cells(lane)}
        claims = [c for c in self.given["claims"] if c["lane"] == lane and c["topic_id"] in topics]
        proposals = [t for t in self.given["new_topics"] if t["lane"] == lane]
        sources: dict[str, dict[str, Any]] = {}
        shas = {}
        for (name, _), row in self.rows.items():
            for one in row["read"] if name == lane else ():
                shas[one["source"]] = one["sha256"]
                made = self._source(one["source"], None, one["sha256"])
                sources[made["source_ref_id"]] = made
        used = claims if phase == "final" else []
        cited = [c for claim in used for c in (*claim["sources"], *claim["contrary"])]
        if phase == "initial":
            cited = [c for topic in proposals for c in topic["sources"]]
        for one in cited:
            made = self._source(one["source"], one["place"], shas.get(one["source"]))
            sources.setdefault(made["source_ref_id"], made)
        coverage = []
        for cell in sorted(plan.cells(lane)):
            row = self.rows.get((lane, cell.scope_id))
            if row is None:
                raise ReturnError(f"no answer for {lane} in {cell.scope_id}")
            mine = {one["source"] for one in row["read"]}
            gaps = [
                {**gap, "gap_id": f"{lane}-{cell.scope_id}-{n}", "owner_lane": lane}
                for n, gap in enumerate(row["gaps"], 1)
            ]
            whole = row["read_to_the_end"] is True and not any(g["material"] for g in gaps)
            coverage.append(
                {
                    "topic_id": cell.topic_id, "scope_id": cell.scope_id,
                    "query_or_read_descriptor": self.descriptors[(lane, cell.scope_id)],
                    # As the worker says it. A return without it is silent, and stays so.
                    "coverage_start_at": row.get("read_from"), "coverage_end_at": iso(plan.cutoff),
                    "checked_at": at("last_source_read"),
                    "terminal_complete": row["read_to_the_end"],
                    "controlling_source_currentness": row["current"],
                    "candidate_count": row["found"], "read_count": len(mine),
                    "source_ref_ids": [ref for ref, source in sources.items()
                                       if f"{source['record_id']}@{source['version']}" in mine],
                    "gaps": gaps, "disposition": "complete" if whole else "partial",
                    "not_applicable_reason": None,
                }
            )  # fmt: skip
        whole = all(row["disposition"] == "complete" for row in coverage)
        attempt = self.attempts.get(lane, self.given["attempt_id"])
        return {
            **base, "kind": "lane_report", "link": link, "lane": lane,
            "attempt_id": f"{attempt}:{lane}:{phase}", "phase": phase,
            "probe_pin": None, "cutoff_at": iso(plan.cutoff), "started_at": at("started"),
            "finished_at": at("last_source_read"), "cutoff_confirmed_at": at("last_source_read"),
            "disposition": "complete" if whole else "partial", "coverage": coverage,
            "sources": list(sources.values()),
            "claims": [_claim(claim, plan) for claim in used],
            "discoveries": [
                {
                    "proposal_id": topic["id"], "related_topic_id": None,
                    "proposed_topic_key": None, "title": topic["title"],
                    "decision_question": topic["decision_question"],
                    "source_ref_ids": [f"{s['source']}#{s['place']}" for s in topic["sources"]],
                    "reason": topic["reason"], "scope_keys": [topic["scope_id"]],
                    "suggested_lanes": [lane], "material": topic["material"],
                }
                for topic in (proposals if phase == "initial" else ())
            ],
            "limitations": [], "method_version": METHOD,
        }  # fmt: skip


def _claim(claim: Mapping[str, Any], plan: Plan) -> dict[str, Any]:
    kept = {k: v for k, v in claim.items() if k not in ("lane", "sources", "contrary")}
    return {
        **kept, "as_of": iso(plan.cutoff),
        "source_ref_ids": sorted({f"{s['source']}#{s['place']}" for s in claim["sources"]}),
        "contrary_source_ref_ids": sorted(
            {f"{s['source']}#{s['place']}" for s in claim["contrary"]}
        ),
    }  # fmt: skip


def _synthesis(
    given: Mapping[str, Any], base: dict[str, Any], link: dict[str, Any], plan: Plan,
    final: list[dict[str, Any]], at: Any, where: str,  # noqa: ANN401
) -> dict[str, Any]:  # fmt: skip
    result = given["result"]
    held = result["kind"] == "held"
    whole = all(topic["complete"] is True for topic in given["topics"])
    good = not held and whole and all(report["disposition"] == "complete" for report in final)
    results = []
    for topic in given["topics"]:
        mine = [claim for claim in given["claims"] if claim["topic_id"] == topic["topic_id"]]
        told = {k: v for k, v in topic.items() if k != "complete"}
        results.append(
            {
                **told, "disposition": "complete" if topic["complete"] is True else "partial",
                "claim_ids": [claim["claim_id"] for claim in mine], "gaps": [],
                "citation_crosswalk": [
                    {"claim_id": claim["claim_id"],
                     "source_ref_ids": sorted({f"{s['source']}#{s['place']}"
                                               for s in claim["sources"]}),
                     "readable_citations": [s["readable"] for s in claim["sources"]]}
                    for claim in mine
                ],
            }
        )  # fmt: skip
    manifest = {"reports": [digest(report) for report in final],
                "claims": sorted(claim["claim_id"] for claim in given["claims"])}  # fmt: skip
    return {
        **base, "kind": "synthesis", "link": link, "synthesis_revision": 1,
        "cutoff_at": iso(plan.cutoff), "cutoff_confirmed_at": at("last_source_read"),
        "finished_at": at("finished"),
        "disposition": "held" if held else "qualified" if good else "partial",
        "result_kind": result["kind"] if good else "none",
        "final_lane_receipts": [
            {"lane": report["lane"],
             "report_pin": pin(report, f"{where}/{report['lane']}.final.json"),
             "disposition": report["disposition"],
             "covered_topic_ids": sorted({row["topic_id"] for row in report["coverage"]}),
             "cutoff_confirmed_at": report["cutoff_confirmed_at"]}
            for report in final
        ],
        "probe_and_response_pins": [], "topic_results": results,
        "source_and_claim_manifest": pin(manifest, f"{where}/manifest.json"),
        "new_topic_dispositions": [
            {"proposal_id": topic["id"], "disposition": "promoted" if topic["material"]
             else "deferred", "reason": topic["reason"],
             "topic_id": topic["id"] if topic["material"] else None}
            for topic in given["new_topics"]
        ],
        "material_change_basis": result["basis"],
        "prior_binding": plan.request["binding"].get("prior_prep"),
        "limitations": list(result["limitations"]), "producer_eligible": good,
        "method_version": METHOD,
    }  # fmt: skip

"""A small invented packet and scripted returns, for the mechanical checks only.

It is none of the curated packets, and a scripted return says nothing about how well a worker
does. Each test spoils one thing in one that fits.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from my_pa.application.joint_research import LANES, digest, moment
from tests.ddep_joint.packets import MINUTE, Packet, iso

SCOPE = "scope-fern"
START = moment("2027-01-19T15:00:00Z")
FIRST, SECOND = START - 240 * MINUTE, START - 75 * MINUTE
FAMILIES = ("DOCUMENTS", "CORRESPONDENCE", "MEETINGS", "KNOWLEDGE_CAPTURE")
OLD, LATE = "2027-01-15T12:00:00Z", iso(SECOND - 10 * MINUTE)
LOG = "Fern Hall access log\n\nGate B opens on January 22.\nOwner: Ada Moss.\n"
BRIEF = b"## Purpose\n- Agree when Gate B opens\n## Decisions\n- Gate B opens on January 22 (Fern Hall access log, line 3)\n"  # noqa: E501
UPDATE = BRIEF.replace(b"January 22", b"January 25")


def source(name: str, family: str, text: str, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"source_id": name, "version": "1", "family": family, "text": text,
            "available_at": OLD, "effective_at": OLD, "authority": None, **changes}  # fmt: skip


SOURCES = (
    source("fern-invite", "MEETINGS", "Fern Hall access\n\nPurpose: agree the gate date.\n"),
    source("fern-log", "DOCUMENTS", LOG, authority="controlling"),
    source("fern-mail", "CORRESPONDENCE", "From Ada Moss\n\nThe hinge arrives on January 20.\n"),
)


def packet(
    folder: Path,
    phase: str = "initial",
    sources: tuple[dict[str, Any], ...] = SOURCES,
    unavailable: Mapping[str, str] | None = None,
) -> Packet:
    folder.mkdir(parents=True)
    rows = []
    for one in sources:
        data = one["text"].encode()
        name = f"{one['source_id']}.v{one['version']}.txt"
        (folder / name).write_bytes(data)
        first = next(n for n, line in enumerate(one["text"].splitlines(), 1) if n > 1 and line)
        rows.append(
            {k: v for k, v in one.items() if k != "text"} | {
                "scope_id": SCOPE, "title": one["source_id"], "file": name, "text_file": None,
                "media_type": "text/plain", "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data), "text_sha256": None, "origin_id": one["source_id"],
                "origin_relation": "original", "locators": [f"line:{first}", "line:1"],
            }
        )  # fmt: skip
    cutoff = FIRST if phase == "initial" else SECOND
    document = {
        "schema": "mpi-ddep-07-source-packet-v1", "packet_id": f"T-{phase}", "synthetic": True,
        "phase": phase, "paired_initial_packet": None if phase == "initial" else "T-initial",
        "occurrence": {
            "occurrence_id": "occ-fern", "occurrence_version": "1", "schedule_revision": 1,
            "series_id": None, "project_id": "proj-fern", "title": "Fern Hall access",
            "description": "", "start_at": iso(START), "end_at": iso(START + 60 * MINUTE),
            "zone": "America/New_York", "attendees": [], "invite_source_id": "fern-invite",
        },
        "roster_receipt": {"id": f"roster-{phase}", "observed_at": iso(cutoff - MINUTE)},
        "cutoff_at": iso(cutoff),
        "scopes": [{"scope_id": SCOPE, "kind": "project", "subject_id": "proj-fern",
                    "relationship": "its project", "allowed_source_families": list(FAMILIES),
                    "exclusions": []}],
        "sources": rows,
        "enumeration": [
            {"family": family, "scope_id": SCOPE, "descriptor": f"{family}, all dates",
             "source_ids": [f"{r['source_id']}@{r['version']}" for r in rows
                            if r["family"] == family],
             "terminal": True,
             "unavailable": [{"designation": unavailable[family], "cause": "unavailable"}]
             if unavailable and family in unavailable else []}
            for family in FAMILIES
        ],
    }  # fmt: skip
    (folder / "PACKET.json").write_text(json.dumps(document))
    return Packet.load(folder)


def answer(
    of: Packet, request: Mapping[str, Any], kind: str = "initial", *, attempt: str = "w1",
    minutes: int = 12, cites: str | None = None, **result: Any,  # noqa: ANN401
) -> dict[str, Any]:  # fmt: skip
    """A return that fits the packet: it read all that counts, and makes one claim."""
    counted = [s for s in of.document["sources"] if moment(s["available_at"]) < of.cutoff]
    newest = {s["source_id"]: s for s in counted}
    cited = newest[cites or "fern-log"]
    began = moment("2026-12-27T20:00:00Z")
    place = {"source": f"{cited['source_id']}@{cited['version']}", "place": cited["locators"][0],
             "readable": f"{cited['title']}, 15 January 2027, line 3"}  # fmt: skip
    text = {"decision_context": "the gate", "chronology": "one date", "changes": "see the claim",
            "conflicts": [], "options": [], "questions": ["Is the hinge there?"],
            "ownership_and_dates": "Ada Moss", "implications": "the lift waits"}  # fmt: skip
    return {
        "schema": "mpi-ddep-07-worker-return-v1", "packet_id": of.packet_id,
        "request_sha256": digest(request), "attempt_id": attempt,
        "worker": {"model": "none: scripted for a mechanical check", "effort": None, "tools": [],
                   "skill_version": None},
        "times": {"started": iso(began), "first_source_opened": iso(began + MINUTE),
                  "last_source_read": iso(began + (minutes - 4) * MINUTE),
                  "synthesis_started": iso(began + (minutes - 3) * MINUTE),
                  "finished": iso(began + minutes * MINUTE)},
        "lanes": [
            {"lane": lane, "scope_id": SCOPE,
             "found": (n := sum(s["family"] == lane for s in counted)),
             "read": [{"source": f"{s['source_id']}@{s['version']}", "sha256": s["sha256"]}
                      for s in counted if s["family"] == lane],
             "read_to_the_end": True, "current": "verified" if n else "not_applicable", "gaps": []}
            for lane in FAMILIES
        ],
        "claims": [
            {"claim_id": "C1", "topic_id": "T1", "lane": cited["family"],
             "assertion": "Gate B opens on January 22.", "classification": "confirmed_primary",
             "sources": [place], "contrary": [], "authority_basis": "the log", "chronology": "-",
             "owner": "Ada Moss", "owner_basis": "the log names them", "due_at": None,
             "date_class": "target", "numeric_basis": None, "material": True,
             "implication": "the lift waits", "limitations": [], "next_question": None}
        ],
        "new_topics": [],
        "topics": [{"topic_id": t["topic_id"], "complete": True, **text}
                   for t in request["topics"]],
        "result": {"kind": kind, "basis": None if kind == "initial" else "each source read again",
                   "set_aside": [], "limitations": [], **result},
    }  # fmt: skip


def spoil(given: dict[str, Any], change: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    changed = copy.deepcopy(given)
    change(changed)
    return changed


def daily() -> dict[str, Any]:
    """The least daily request that keeps to that pipeline's own contract. No fixture of a day:
    that one belongs to the daily pipeline."""
    from my_pa.application.joint_research import PULSE_KEYS, STANDING_KEYS

    one = {"workspace_id": "mcp", "path": "x", "version": "1", "sha256": "0" * 64, "bytes": 1}

    def at(hour: int, minute: int) -> str:
        return f"2027-01-19T{hour + 5:02d}:{minute:02d}:00Z"

    return {
        "schema": "shared-research-v1", "kind": "request", "synthetic": True,
        "request_id": "req-daily", "pipeline_id": "SCI-EB",
        "pipeline_run_id": "SCI-EB-CUTOVER-R01-2027-01-19", "revision": 1, "supersedes": None,
        "created_at": at(2, 0), "requester": "daily (simulated)", "purpose": "one invented day",
        "priority": "high",
        "binding": {"kind": "daily_briefing", "operating_date": "2027-01-19",
                    "timezone": "America/New_York", "previous_ready": None, "heads": [],
                    "control_pins": [one], "baseline_metric_keys": sorted(PULSE_KEYS),
                    "bootstrap_gap": "invented; no day before"},
        "scope": [{"scope_id": "s", "kind": "project", "subject_id": "p", "relationship": "own",
                   "access_policy_ref": one, "allowed_source_families": list(LANES),
                   "exclusions": []}],
        "authority_pins": [one], "source_boundary": "my_pa_authorized_only",
        "deadlines": {"release_at": at(2, 45), "cutoff_at": at(2, 45),
                      "initial_receipt_target_at": at(3, 0),
                      "followup_request_target_at": at(3, 10), "lane_final_due_at": at(3, 25),
                      "synthesis_due_at": at(3, 35), "producer_due_at": at(4, 0),
                      "hard_stop_at": at(4, 15)},
        "topics": [
            {"topic_id": key, "topic_key": key, "title": key,
             "origin": {"kind": "standing", "basis": "catalog", "refs": [],
                        "confidence": "authoritative"},
             "scope_keys": ["s"], "decision_question": "What changed?", "priority": "normal",
             "required": True, "lead_lane": "DOCUMENTS",
             "assignments": [{"lane": lane, "requirement": "required", "reason": "standing",
                              "source_scope_ids": ["s"], "questions": ["What changed?"],
                              "closure_criteria": ["all read"],
                              "search_window_start": "2027-01-12T05:00:00Z",
                              "history_rule": "one week", "required_source_designations": []}
                             for lane in LANES],
             "dependencies": [], "exclusions": [], "output_requirements": ["a finding"]}
            for key in sorted(STANDING_KEYS)
        ],
        "producer_id": "daily (simulated)", "return_route_id": "day",
    }  # fmt: skip


#: What the invented index says of itself. It is no copy of the request.
WINDOW = {"start": "2027-01-12T05:00:00Z", "end": "2027-01-19T07:45:00Z"}


def day_folder(folder: Path) -> Path:
    """The peer's file form with next to nothing in it: one record in each plane."""
    folder.mkdir(parents=True)
    from tests.ddep_joint.daily import OBSERVER

    scopes, zulu = ["s-main", "s-side", OBSERVER], "2027-01-19T{}:00Z".format
    head = {"body": {"findings": [{"action_id": "A1", "source": "x", "summary": "Send the log"}],
                     "mock_head_id": "H", "version": 1}, "body_sha256": "0" * 64}  # fmt: skip
    files: dict[str, Any] = {
        "PLANNER_CONTEXT": {
            "case_id": "T-day", "synthetic": True, "operating_date": "2027-01-19",
            "timezone": "America/New_York", "coverage_start": "2027-01-12T05:00:00Z",
            "simulated_release_at": zulu("07:45"), "current_cutoff_exclusive": zulu("07:45"),
            "initial_receipt_target_at": zulu("08:00"), "synthesis_due_at": zulu("08:35"),
            "followup_request_target_at": zulu("08:10"), "lane_final_due_at": zulu("08:25"),
            "producer_due_at": zulu("09:00"), "hard_stop_at": zulu("09:15"),
            "standing_metric_keys": daily()["binding"]["baseline_metric_keys"],
            "project_mapping": [{"scope_id": s, "R04_semantic_role": s} for s in scopes],
        },
        "PRIOR_MOCK_HEADS": {"heads": {"ACTION": head}}, "PRIOR_READY": {},
    }  # fmt: skip
    for lane in LANES:
        payload = {"rows": [{"text": f"{lane} says that Gate B opens."}]}
        files[lane] = {
            "synthetic": True,
            "records": [
                {"source_id": f"{lane}-1", "version": "1", "family": lane.lower(),
                 "scope_id": "s-main", "title": lane, "authority": "original_controlling",
                 "origin_id": f"{lane}-1", "available_at": "2027-01-18T12:00:00Z",
                 "effective_at": None, "payload": payload, "payload_sha256": digest(payload)}
            ],
            "enumeration": {"page_size": 3, "partitions": {
                scope: {"candidate_count": n, "terminal": True, "window": WINDOW, "pages": [[
                    {"source_id": f"{lane}-1", "version": "1", "record_locator": "/records/0"}
                ][:n]]} for scope, n in zip(scopes, (1, 0, 0), strict=True)
            }},
        }  # fmt: skip
    rows = []
    for name, record in files.items():
        data = json.dumps(record).encode()
        (folder / f"{name}.json").write_bytes(data)
        rows.append({"workspace_id": "mcp", "path": f"day/{name}.json", "version": "1",
                     "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})  # fmt: skip
    (folder / "ROLE_ALL_MANIFEST.json").write_text(json.dumps({"authorized_source_files": rows}))
    return folder


CARRIED = ({"topic_key": "EB.CARRY.A1", "lane": "CORRESPONDENCE", "scope_id": "s-main"},)


def day_answers(
    of: Packet, request: Mapping[str, Any], read_from: str | None = None
) -> list[dict[str, Any]]:
    """Six lane workers and one synthesis worker, each with its own return."""
    began = moment("2026-12-27T20:00:00Z")
    base = {
        "schema": "mpi-ddep-07-worker-return-v1", "packet_id": of.packet_id,
        "request_sha256": digest(request),
        "worker": {"model": "none: scripted for a mechanical check", "effort": None, "tools": [],
                   "skill_version": None},
    }  # fmt: skip

    def times(*minutes: int) -> dict[str, str]:
        names = ("started", "first_source_opened", "last_source_read", "synthesis_started",
                 "finished")  # fmt: skip
        return {n: iso(began + m * MINUTE) for n, m in zip(names, minutes, strict=True)}

    parts: list[dict[str, Any]] = []
    window = {} if read_from is None else {"read_from": read_from}
    for lane in LANES:
        cells = {scope for topic in request["topics"] for asked in topic["assignments"]
                 if asked["lane"] == lane for scope in asked["source_scope_ids"]}  # fmt: skip
        source = next(s for s in of.document["sources"] if s["family"] == lane)
        key, place = f"{source['source_id']}@1", "/records/0/payload/rows/0/text"
        about = next(t["topic_id"] for t in request["topics"]
                     if lane in {a["lane"] for a in t["assignments"]})  # fmt: skip
        parts.append({
            **base, "attempt_id": f"child-{lane}", "times": times(0, 1, 9, 9, 10),
            "lanes": [
                {"lane": lane, "scope_id": scope, "found": int(scope == "s-main"),
                 "read": [{"source": key, "sha256": source["sha256"]}]
                 if scope == "s-main" else [],
                 "read_to_the_end": True, "gaps": [], **window,
                 "current": "verified" if scope == "s-main" else "not_applicable"}
                for scope in sorted(cells)
            ],
            "claims": [
                {"claim_id": f"C-{lane}", "topic_id": about, "lane": lane,
                 "assertion": "Gate B opens.", "classification": "confirmed_primary",
                 "sources": [{"source": key, "place": place, "readable": f"{lane}, first row"}],
                 "contrary": [], "authority_basis": "its own record", "chronology": "-",
                 "owner": None, "owner_basis": None, "due_at": None, "date_class": "unknown",
                 "numeric_basis": None, "material": True, "implication": "-", "limitations": [],
                 "next_question": None}
            ],
            "new_topics": [], "topics": [], "result": None,
        })  # fmt: skip
    told = {"decision_context": "-", "chronology": "-", "changes": "-", "conflicts": [],
            "options": [], "questions": [], "ownership_and_dates": "-",
            "implications": "-"}  # fmt: skip
    parts.append({
        **base, "attempt_id": "child-synthesis", "times": times(0, 0, 10, 11, 20), "lanes": [],
        "claims": [], "new_topics": [],
        "topics": [{"topic_id": t["topic_id"], "complete": True, **told}
                   for t in request["topics"]],
        "result": {"kind": "daily", "basis": None, "set_aside": [], "limitations": []},
    })  # fmt: skip
    return parts

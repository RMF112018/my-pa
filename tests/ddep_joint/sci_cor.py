"""MPI-DDEP 07 COR R01: the SCI side's correction, taken over once and used as it came.

`fixtures/sci_cor_r01/*.py.txt` are the SCI side's files, byte for byte, and are loaded, not
copied into other code. They belong to the SCI side, whose rehearsal producer they are; nothing
here is an installed runtime. A change to them is made there and is a new set of pins.

    contract   identity of an obligation (COR-01), coverage and closures (COR-03)
    renderer   the briefing as HTML (COR-05)
    adapter    the one derivative of the frozen producer projection

There is one gate, and it is `check_research`. The two functions below put this repository's
records in the words of the SCI contract, so that both can be asked about the same record.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any, Final, NamedTuple

from my_pa.application.joint_research import ALL_DATES, LANES, Cell, Evidence, Plan, digest
from my_pa.application.research_receipts import authorization_faults, coverage_faults
from tests.ddep_joint.packets import iso

FOLDER = Path(__file__).parent / "fixtures" / "sci_cor_r01"
PINS: Final = {
    "sci_cor_contract": "002f5ecc7bc819795d24fcc34d14cba2d876bd9c8de898b21838bf22942d26b3",
    "sci_html_renderer": "68871533495319efc16faeee6f7ff7e3ed3971136ce58e6a606f833c757afce2",
    "apply_sci_correction": "af23526d11aa25ff3990f36054ea0b28d014fc1c94f38d6800635ff290ca364d",
}


class Peer(NamedTuple):
    contract: ModuleType
    renderer: ModuleType
    adapter: ModuleType


def load() -> Peer:
    """The three files, checked, in the order in which they import each other."""
    made: dict[str, ModuleType] = {}
    was = {name: sys.modules.get(name) for name in PINS}
    try:
        for name, sha in PINS.items():
            data = (FOLDER / f"{name}.py.txt").read_bytes()
            if hashlib.sha256(data).hexdigest() != sha:
                raise RuntimeError(f"not the SCI side's file: {name}")
            made[name] = sys.modules[name] = ModuleType(name)
            exec(compile(data, name, "exec"), made[name].__dict__)  # noqa: S102
    finally:
        for name, old in was.items():
            sys.modules.pop(name, None)
            if old is not None:
                sys.modules[name] = old
    return Peer(*made.values())


def coverage_terms(
    plan: Plan, report: Mapping[str, Any], evidence: Evidence, cell: Cell
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """What was asked, stated and read of one cell, for `verify_coverage`.

    An added topic gets no authority of its own here: this repository holds the proposal and
    the plan that took it in, not a separate authorization. The contract then refuses it.
    """
    (topic,) = (t for t in plan.topics if t["topic_id"] == cell.topic_id)
    (asked,) = (a for a in topic["assignments"] if a["lane"] == cell.lane)
    (said,) = (
        row for row in report["coverage"]
        if (row["topic_id"], row["scope_id"]) == (cell.topic_id, cell.scope_id)
    )  # fmt: skip
    added = {t["topic_id"]: digest(e) for e in plan.extensions for t in e["added_topics"]}
    part = f"{cell.lane}/{cell.scope_id}"
    name = {**cell._asdict(), "extension_id": added.get(cell.topic_id)}
    listing = evidence.listing(cell.lane, cell.scope_id)
    window = None if listing is None else listing.window
    found = evidence.before(plan.cutoff, cell.lane, cell.scope_id)

    def rows(keys: Sequence[str]) -> list[dict[str, Any]]:
        return [
            {"source_id": one.source_id, "version": one.version, "sha256": one.content_sha256,
             "locator": one.places[0][0], "partition": part, "scope_id": one.scope_id,
             "available_at": iso(one.available_at)}
            for one in found if one.key in keys
        ]  # fmt: skip

    refs = {s["source_ref_id"]: f"{s['record_id']}@{s['version']}" for s in report["sources"]}
    mine = rows([refs[ref] for ref in said["source_ref_ids"]])
    whole = rows([one.key for one in found])
    assignment = {
        **name, "search_window_start": asked["search_window_start"],
        "history_rule": asked["history_rule"], "partitions": [part],
    }  # fmt: skip
    stated = {
        **name, "coverage_start_at": said["coverage_start_at"],
        "coverage_end_at": said["coverage_end_at"], "terminal": said["terminal_complete"],
        "partitions": [part], "sources": mine, "read_count": said["read_count"],
        "candidate_count": said["candidate_count"],
    }  # fmt: skip
    read = {
        **name,
        "read_from": None if window is None or window.start is None else iso(window.start),
        "read_end": None if window is None else iso(window.end),
        "all_history": window is not None and window.start is None,
        "actual_read_evidence_verified": window is not None,
        "trace_pin": None if listing is None or window is None else digest(
            [listing.descriptor, *listing.sources]
        ),
        "terminal": listing is not None and listing.terminal, "partitions": [part],
        "sources": whole, "read_count": len(whole), "candidate_count": len(whole),
    }  # fmt: skip
    return assignment, stated, read


def in_their_words(
    given: Mapping[str, Any],
) -> tuple[Any, Any, Any, Any, Any, Mapping[str, Any]]:
    """A case of the common table in the field names that `verify_coverage` uses."""
    asked, stated, read = given["asked"], given["stated"], given["read"]
    cell = {k: asked[k] for k in ("lane", "topic_id", "scope_id")}
    assignment = {
        **cell, "search_window_start": asked["window_start"], "extension_id": "e1",
        "history_rule": ALL_DATES if asked["all_dates"] else "one week",
    }  # fmt: skip
    report = None if stated is None else {
        **cell, **{k: stated[k] for k in ("coverage_start_at", "coverage_end_at", "sources")},
    }  # fmt: skip
    independent = None if read is None else {
        **{k: v for k, v in read.items() if k not in ("all_dates", "basis", "trace_sha256")},
        "all_history": read["all_dates"], "trace_pin": read["trace_sha256"],
        "actual_read_evidence_verified": read["basis"] == "observed",
    }  # fmt: skip
    return assignment, report, independent, given["authorization"], given["policy"], given


def shared_faults(
    assignment: Mapping[str, Any],
    report: Mapping[str, Any] | None,
    independent: Mapping[str, Any] | None,
    authorization: Mapping[str, Any] | None,
    policy: Mapping[str, Any] | None,
    of: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The shared rule over the SCI side's records. A proposal: that side has to confirm it."""
    read = None
    if independent is not None:
        kept = {
            k: v
            for k, v in independent.items()
            if k not in ("all_history", "trace_pin", "actual_read_evidence_verified")
        }
        read = {
            **kept, "all_dates": independent["all_history"],
            "trace_sha256": independent["trace_pin"],
            "basis": "observed" if independent["actual_read_evidence_verified"] else "unknown",
        }  # fmt: skip
    asked = {
        **{k: of["asked"][k] for k in ("request_id", "attempt_id", "cutoff_at")},
        **{k: assignment[k] for k in ("lane", "topic_id", "scope_id")},
        "window_start": assignment["search_window_start"],
        "all_dates": assignment["history_rule"] == ALL_DATES,
    }  # fmt: skip
    return (
        authorization_faults(
            authorization, of["cell"], policy, policy_sha256=of["policy_sha256"],
            workers=of["workers"], first_read_at=None if read is None else read["started_at"],
        ),
        coverage_faults(asked, report, read, workers=of["workers"]),
    )  # fmt: skip


def edge_terms(
    trace: Mapping[str, Any], evidence: Evidence
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """A closure of `Closures.check` as question, edge and source, for `verify_question_edge`."""
    (found,) = (r for r in evidence.receipts if r.key == trace["source"])
    about = digest([trace["question_said"], trace["question_next"]])
    question = {
        "question_id": trace["question"], "topic_id": trace["topic_id"],
        "record_id": trace["record"], "proposition_key": about,
        "question_scope": trace["question_scope"], "dependency_pin": trace["link_sha256"],
        "permitted_closure_kind": "transmission_receipt_only",
    }  # fmt: skip
    source = {
        "source_id": found.source_id, "version": found.version, "sha256": found.content_sha256,
        "locator": trace["place"] if trace["place"] in dict(found.places) else None,
        "scope": found.scope_id, "available_at": iso(found.available_at), "independent": True,
        "affirmative_receipt": True,  # `check` has read the words
    }  # fmt: skip
    name, _, version = trace["source"].rpartition("@")
    edge = {
        **question, "answer_scope": trace["answer_scope"], "source_id": name, "version": version,
        "sha256": trace["payload_sha256"], "locator": trace["place"],
        "available_at": iso(found.available_at), "closure_kind": "transmission_receipt_only",
    }  # fmt: skip
    return question, edge, source


def adjudicate(
    rows: Sequence[Mapping[str, Any]], sidecars: Sequence[bytes], returns: Mapping[str, str]
) -> dict[str, Any]:
    """The one adjudication of the six clarifications beside the crosswalk of coverage.

    `returns`: the digest of each lane's final report as it stands. A clarification that says
    `unknown` proves nothing and changes nothing. One that states a start is not taken here:
    it would need evidence of the reading itself, and that is for a person to rule on.
    """
    faults: list[str] = []
    told: dict[tuple[str, str, str], str] = {}
    lanes: Counter[str] = Counter()
    pins = {}
    for data in sidecars:
        one = json.loads(data)
        lane = one["role"]
        lanes[lane] += 1
        pins[lane] = hashlib.sha256(data).hexdigest()
        if one["status"] != "UNKNOWN_NO_ATTESTATION" or one["attestation_utc"] is not None:
            faults.append(f"states_a_start:{lane}")
        if returns.get(lane) not in {pin["sha256"] for pin in one["original_return_pins"]}:
            faults.append(f"of_another_return:{lane}")
        for row in one["rows"]:
            cell = (row["topic_id"], row["lane"], row["scope_id"])
            if cell in told or row["lane"] != lane:
                faults.append(f"cell_twice_or_of_another_lane:{lane}:{row['topic_id']}")
            if row["original_reported_start"] or row["independently_observed_start"]:
                faults.append(f"states_a_start:{lane}:{row['topic_id']}")
            told[cell] = "request" if row["kind"] == "standing_or_carry" else "extension"
    if lanes != Counter(LANES):
        faults.append("not_one_for_each_lane")
    mine = {(row["topic_id"], row["lane"], row["scope_id"]): row["from"] for row in rows}
    if told != mine:
        faults.append("other_cells_than_the_crosswalk")
    if any(row["status"] == "conformant" and row["stated_start"] is None for row in rows):
        faults.append("conformant_without_a_stated_start")
    counts = Counter((row["from"], row["status"]) for row in rows)
    kinds = {
        kind: {"rows": sum(n for (of, _), n in counts.items() if of == kind),
               "conformant": counts[(kind, "conformant")],
               "held": sum(n for (of, status), n in counts.items()
                           if of == kind and status != "conformant")}
        for kind in ("request", "extension")
    }  # fmt: skip
    return {
        "faults": faults, "clarifications": dict(sorted(pins.items())),
        "standing_and_carried": kinds["request"],
        "extensions": {**kinds["extension"], "assignment_independently_verified": 0},
        "daily_return": "held" if faults or kinds["request"]["held"] or kinds["extension"]["held"]
        else "not held for coverage",
    }  # fmt: skip

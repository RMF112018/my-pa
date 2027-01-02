"""MPI-DDEP 07: whether research may be handed over: the one way to a finished result.

`check_research` compares records with each other. That is not enough: a digest that nobody
can open, a policy that only names an approval, or a reader who approves its own work would
agree as well. `admit_research` therefore opens what each record points at, in stores that the
workers cannot write (`Authority`), and only its answer has a `proof`, which `to_handoff` and
`to_daily` ask for.

* **The trace.** A read receipt names a digest. The capture with that digest must be stored, by
  the reader that the receipt names, and everything in the receipt must be what the capture
  says: the cell, the window, the moments, the end, and every source with its version. The
  capture must agree with the evidence too: descriptor, partitions, counts and places.
* **The policy.** The controller's authorization names one revision of one policy. That very text
  is read from the store, and the owner's approval that it refers to is a record of its own,
  written by the owner, for exactly these bytes.
* **The order.** The authorization was stored, and says so itself, before the first capture of
  the added topic began. The first one, not the one that the receipt happens to name.
* **Four roles.** Owner, controller, reader and worker are different names. `written_by` is what
  the store authenticated; what a record says of its author has to be the same.

The daily pipeline's receipts pass through the SCI side's own mapping (`sci_receipts`), the
Meeting's through `receipt_faults`; the rule behind both is one. Nothing here writes, and no
real store is behind `Authority` yet.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Protocol

from my_pa.application import sci_receipts
from my_pa.application.joint_research import (
    DAILY_PIPELINE,
    Cell,
    Evidence,
    Plan,
    ResearchReceipts,
    Verdict,
    cell_terms,
    check_research,
    digest,
    moment,
)
from my_pa.application.real_research import INVENTED, Gate
from my_pa.domain.meeting.research_record import Kept, Roster

__all__ = ["APPROVAL", "CAPTURE", "Authority", "Kept", "Roster", "admit_research", "bind_receipts"]

CAPTURE: Final = "research-read-capture-v1"
APPROVAL: Final = "research-policy-owner-approval-v1"


class Authority(Protocol):
    """What the owner, the controller and the reader stored. No worker writes here."""

    def roster(self, request_id: str) -> Roster | None: ...

    def capture(self, sha256: str) -> Kept | None: ...

    def kept_reads(self, request_id: str) -> Sequence[Kept]:
        """Every capture of the request, also of attempts that came to nothing."""
        ...

    def authorizations(self, request_id: str) -> Sequence[Kept]: ...

    def policy(self, policy_id: str, revision: int) -> Kept | None: ...

    def approval(self, reference: str) -> Kept | None: ...

    def judgements(self, request_id: str) -> Sequence[Kept]:
        """What the reader judged of single texts (`brief_document`), withdrawals too."""
        ...


def admit_research(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    evidence: Evidence,
    *,
    reads: Sequence[Mapping[str, Any]],
    authority: Authority,
    parent_attempt_id: str | None,
    used_attempts: Collection[str],
    now: datetime,
    gate: Gate = INVENTED,
) -> Verdict:
    """`reads` are the read receipts as they were handed in. Nothing in them is believed."""
    try:
        receipts, faults, opened = bind_receipts(plan, reports, evidence, reads, authority, now)
        request = plan.request
        if why := gate.fault(request["synthetic"], request["pipeline_id"]):
            faults.append(why)
        if request["pipeline_id"] == DAILY_PIPELINE:
            faults += _daily(plan, reports, receipts)
    except (KeyError, TypeError, ValueError, AttributeError):
        return Verdict(("receipts_malformed",), "")
    checked = check_research(
        plan,
        reports,
        synthesis,
        evidence,
        parent_attempt_id=parent_attempt_id,
        used_attempts=used_attempts,
        now=now,
        receipts=receipts,
    )
    return Verdict((*checked, *faults), checked.subject, digest(sorted(opened)))


def _json(kept: Kept) -> dict[str, Any]:
    found = json.loads(kept.body)
    if not isinstance(found, dict):
        raise ValueError("no record")
    return found


def bind_receipts(
    plan: Plan,
    reports: Sequence[Mapping[str, Any]],
    evidence: Evidence,
    reads: Sequence[Mapping[str, Any]],
    authority: Authority,
    now: datetime,
) -> tuple[ResearchReceipts, list[str], set[str]]:
    """The receipts for the shared rule, what the stores do not bear out, and what was opened."""
    request_id = plan.request["request_id"]
    roster = authority.roster(request_id)
    if roster is None:
        return ResearchReceipts(), ["roster_not_known"], set()
    attempts = {report["attempt_id"] for report in reports}
    faults = [] if roster.separate(attempts) else ["roles_not_separate"]
    opened: set[str] = set()
    for read in reads:
        kept = authority.capture(read["trace_sha256"])
        where = f"{read['lane']}:{read['topic_id']}:{read['scope_id']}"
        if kept is None or kept.sha256 != read["trace_sha256"]:
            faults.append(f"trace_not_captured:{where}")
            continue
        opened.add(kept.sha256)
        faults += [
            f"{why}:{where}" for why in _trace_faults(plan, evidence, read, kept, roster, now)
        ]
    begun = _first_reads(authority.kept_reads(request_id))
    given: list[Mapping[str, Any]] = []
    policies: dict[str, Mapping[str, Any]] = {}
    added = {t["topic_id"] for extension in plan.extensions for t in extension["added_topics"]}
    for kept in authority.authorizations(request_id):
        record = _json(kept)
        cell = Cell(record["topic_id"], record["lane"], record["scope_id"])
        if cell.topic_id not in added:
            continue  # it authorizes nothing that this plan has
        where = f"{cell.lane}:{cell.topic_id}:{cell.scope_id}"
        given.append(record)
        opened.add(kept.sha256)
        if kept.written_by != record["approved_by"] or kept.written_by not in roster.controllers:
            faults.append(f"not_stored_by_its_controller:{where}")
        if kept.written_by in roster.readers:
            faults.append(f"approver_is_the_reader:{where}")
        first = begun.get(cell)
        if first is None or not (kept.written_at < first and moment(record["approved_at"]) < first):
            faults.append(f"authorized_after_the_reading_began:{where}")
        policy, why = _policy(record, authority, roster)
        faults += [f"{one}:{where}" for one in why]
        if policy is not None:
            policies[digest(policy)] = policy
    if len(policies) > 1:
        faults.append("more_than_one_policy")
    policy = next(iter(policies.values()), None)
    opened |= policies.keys()
    receipts = ResearchReceipts(policy, tuple(given), tuple(reads), roster.workers)
    return receipts, faults, opened


def _first_reads(reads: Sequence[Kept]) -> dict[Cell, datetime]:
    first: dict[Cell, datetime] = {}
    for kept in reads:
        body = _json(kept)
        cell = Cell(body["topic_id"], body["lane"], body["scope_id"])
        at = moment(body["started_at"])
        first[cell] = min(at, first.get(cell, at))
    return first


def _policy(
    record: Mapping[str, Any], authority: Authority, roster: Roster
) -> tuple[Mapping[str, Any] | None, list[str]]:
    """The policy as it is stored, with the owner's own approval of exactly these bytes."""
    kept = authority.policy(record["policy_id"], record["policy_revision"])
    if kept is None:
        return None, ["policy_not_found"]
    policy = _json(kept)
    if (policy["policy_id"], policy["revision"], digest(policy)) != (
        record["policy_id"], record["policy_revision"], record["policy_sha256"],
    ):  # fmt: skip
        return None, ["policy_is_not_the_stored_one"]
    if set(policy["controllers"]) - roster.controllers:
        return None, ["policy_for_other_controllers"]
    approval = authority.approval(policy["owner_approval_ref"])
    if approval is None:
        return None, ["owner_approval_not_found"]
    said = _json(approval)
    if approval.written_by != roster.owner or said["approved_by"] != roster.owner:
        return None, ["not_approved_by_the_owner"]
    wanted = (APPROVAL, policy["policy_id"], policy["revision"], digest(policy))
    if (said["schema"], said["policy_id"], said["revision"], said["policy_sha256"]) != wanted or (
        moment(said["approved_at"]) != moment(policy["owner_approved_at"])
        or approval.written_at < kept.written_at
    ):
        return None, ["owner_approval_of_another_policy"]
    return policy, []


def _trace_faults(
    plan: Plan,
    evidence: Evidence,
    read: Mapping[str, Any],
    kept: Kept,
    roster: Roster,
    now: datetime,
) -> list[str]:
    body = _json(kept)
    if body["schema"] != CAPTURE:
        return ["trace_not_captured"]
    faults = []
    reader = {kept.written_by, body["reader"], read["reader"]}
    if len(reader) != 1 or not reader <= roster.readers:
        faults.append("trace_of_another_reader")
    if body["request_sha256"] != plan.chain[0]:
        faults.append("trace_of_another_request")
    same = ("request_id", "attempt_id", "topic_id", "lane", "scope_id", "read_from", "all_dates",
            "read_end", "started_at", "finished_at", "terminal")  # fmt: skip
    faults += [f"receipt_differs_from_its_trace:{n}" for n in same if body[n] != read[n]]
    if not moment(body["finished_at"]) <= kept.written_at <= now:
        faults.append("trace_not_kept_when_it_was_read")
    rows = body["sources"]
    names = {(row["source_id"], row["version"]) for row in rows}
    counted = {
        (row["source_id"], row["version"], row["sha256"])
        for row in rows
        if moment(row["available_at"]) < plan.cutoff
    }
    if counted != {(s["source_id"], s["version"], s["sha256"]) for s in read["sources"]}:
        faults.append("receipt_differs_from_its_trace:sources")
    parts = body["partitions"]
    if (
        not parts
        or len({part["name"] for part in parts}) != len(parts)
        or len(names) != len(rows)
        or sum(part["count"] for part in parts) != len(rows)
        or not all(part["terminal"] is True for part in parts)
        or body["unavailable"]
    ):
        faults.append("trace_not_complete")
    listing = evidence.listing(read["lane"], read["scope_id"])
    window = None if listing is None else listing.window
    found = {
        (one.source_id, one.version, one.content_sha256, one.size, one.places)
        for one in evidence.of(read["lane"], read["scope_id"])
    }
    traced = {
        (row["source_id"], row["version"], row["sha256"], row["bytes"],
         tuple((place, sha) for place, sha in row["places"]))
        for row in rows
    }  # fmt: skip
    if (
        listing is None
        or window is None
        or listing.descriptor != body["descriptor"]
        or listing.terminal is not body["terminal"]
        or set(listing.sources) != {f"{name}@{version}" for name, version in names}
        or found != traced
        or window.end != moment(body["read_end"])
        or window.start != (None if body["read_from"] is None else moment(body["read_from"]))
    ):
        faults.append("trace_of_other_evidence")
    return faults


# ------------------------------------------------------------ the daily pipeline


def _daily(
    plan: Plan, reports: Sequence[Mapping[str, Any]], receipts: ResearchReceipts
) -> list[str]:
    """The same receipts in the SCI side's form, each bound to its cell of the plan."""
    final = {report["lane"]: report for report in reports if report["phase"] == "final"}
    workers = sorted(receipts.workers | {report["attempt_id"] for report in reports})
    faults = []
    for cell in sorted(plan.cells()):
        report = final.get(cell.lane)
        read = next((r for r in receipts.reads if _is(r, cell)), None)
        given = next((g for g in receipts.authorizations if _is(g, cell)), None)
        asked, added = cell_terms(plan, cell, report, read)
        envelope = _envelope(plan, cell, asked, added, report, read, given, receipts, workers)
        where = f"{cell.lane}:{cell.topic_id}:{cell.scope_id}"
        if not sci_receipts.bound_to(envelope, asked, added):
            faults.append(f"assignment_of_another_plan:{where}")
            continue
        authorization, coverage = sci_receipts.evaluate(envelope)
        faults += [f"{why}:{where}" for why in coverage]
        faults += [f"{why}:{where}" for why in authorization if added is not None]
    return faults


def _is(record: Mapping[str, Any], cell: Cell) -> bool:
    return (record.get("topic_id"), record.get("lane"), record.get("scope_id")) == cell


def _envelope(
    plan: Plan,
    cell: Cell,
    asked: Mapping[str, Any],
    added: Mapping[str, Any] | None,
    report: Mapping[str, Any] | None,
    read: Mapping[str, Any] | None,
    given: Mapping[str, Any] | None,
    receipts: ResearchReceipts,
    workers: Sequence[str],
) -> dict[str, Any]:
    """`sci-research-receipt-admission-r02`, each assignment from the frozen plan itself."""
    topic = next(t for t in plan.topics if t["topic_id"] == cell.topic_id)
    row = next(a for a in topic["assignments"] if a["lane"] == cell.lane)
    assignment = {
        "link": {"request_id": plan.request["request_id"]},
        "attempt_id": asked["attempt_id"],
        **cell._asdict(),
        "search_window_start": row["search_window_start"],
        "history_rule": row["history_rule"],
        "cutoff_at": plan.request["deadlines"]["cutoff_at"],
    }
    extension = None
    if added is not None:
        extension = {
            **assignment,
            "link": {
                "request_id": plan.request["request_id"],
                "request_revision": plan.request["revision"],
                "plan_pin": {"sha256": added["plan_sha256"]},
            },
            "scope": {"subject_id": plan.scopes[cell.scope_id]["subject_id"]},
            "receipt_source_ids": added["source_ids"],
            "added_topics_count": added["added_topics"],
        }
    trace = None
    if read is not None:
        trace = {
            **{name: read[name] for name in (
                "schema", "attempt_id", "topic_id", "lane", "scope_id", "reader", "basis",
                "read_from", "read_end", "started_at", "finished_at", "terminal")},
            "link": {"request_id": read["request_id"]},
            "all_history": read["all_dates"],
            "trace_pin": {"sha256": read["trace_sha256"]},
            "sources": [
                {"record_id": s["source_id"], "version": s["version"],
                 "content_sha256": s["sha256"]}
                for s in read["sources"]
            ],
        }  # fmt: skip
    return {
        "schema": sci_receipts.SCHEMA,
        "coverage_assignment": assignment,
        "extension_assignment": extension,
        "lane_report": report,
        "controller_authorization": given,
        "controller_policy": receipts.policy,
        "policy_pin": {"sha256": None if receipts.policy is None else digest(receipts.policy)},
        "independent_read": trace,
        "workers": list(workers),
    }

"""Simulated receipts of `research-receipts-v1` for the invented packets. None is historical.

The controller here is a test. The read receipt is made from what `observe` found when it opened
the files, not from the report; only the moments of the reading are invented, after the cutoff.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from my_pa.application.joint_research import Evidence, ResearchReceipts, digest
from my_pa.application.research_receipts import AUTHORIZATION, POLICY, READ
from tests.ddep_joint.packets import MINUTE, iso
from tests.ddep_joint.returns import Records

CONTROLLER = "simulated-controller"


def simulated(
    got: Records, evidence: Evidence, change: Callable[[dict[str, Any]], object] = id
) -> ResearchReceipts:
    """`change` spoils the parts before they are sealed."""
    plan, times = got.plan, got.plan.request["deadlines"]
    final = {r["lane"]: r["attempt_id"] for r in got.reports if r["phase"] == "final"}
    first = plan.cutoff + MINUTE
    policy: dict[str, Any] = {
        "schema": POLICY, "policy_id": "simulated-policy", "revision": 1,
        "owner_approval_ref": "simulated owner approval",
        "owner_approved_at": iso(plan.cutoff - 600 * MINUTE), "controllers": [CONTROLLER],
        "lanes": sorted(final), "scope_ids": sorted(plan.scopes),
        "project_ids": sorted(s["subject_id"] for s in plan.scopes.values()),
        "source_categories": ["project_records"], "earliest_window_start": None,
        "max_added_topics": 3,
    }  # fmt: skip
    reads, given = [], []
    for cell in sorted(plan.cells()):
        name = {"request_id": plan.request["request_id"], "attempt_id": final[cell.lane],
                **cell._asdict()}  # fmt: skip
        listing = evidence.listing(cell.lane, cell.scope_id)
        assert listing is not None
        window = listing.window
        sources = [
            {"source_id": one.source_id, "version": one.version, "sha256": one.content_sha256}
            for one in evidence.before(plan.cutoff, cell.lane, cell.scope_id)
        ]
        start = None if window is None or window.start is None else iso(window.start)
        reads.append(
            {"schema": READ, "simulation": True, **name, "reader": "simulated-reader",
             "basis": "unknown" if window is None else "observed", "read_from": start,
             "all_dates": window is not None and window.start is None,
             "read_end": None if window is None else iso(window.end),
             "started_at": iso(first), "finished_at": iso(first + MINUTE),
             "trace_sha256": digest([listing.descriptor, *listing.sources]),
             "terminal": listing.terminal, "sources": sources}
        )  # fmt: skip
    for extension in plan.extensions:
        added = {topic["topic_id"] for topic in extension["added_topics"]}
        for read in reads:
            if read["topic_id"] not in added:
                continue
            given.append(
                {"schema": AUTHORIZATION, "simulation": True,
                 **{k: read[k] for k in ("request_id", "attempt_id", "topic_id", "lane",
                                         "scope_id")},
                 "request_revision": plan.request["revision"],
                 "plan_sha256": extension["previous_plan_pin"]["sha256"],
                 "project_id": plan.scopes[read["scope_id"]]["subject_id"],
                 "source_ids": [s["source_id"] for s in read["sources"]],
                 "source_categories": ["project_records"], "window_start": read["read_from"],
                 "cutoff_at": times["cutoff_at"], "approved_by": CONTROLLER,
                 "approved_at": iso(first - MINUTE / 2), "policy_id": policy["policy_id"],
                 "policy_revision": policy["revision"]}
            )  # fmt: skip
    parts = {"policy": policy, "reads": reads, "authorizations": given, "seal": True}
    change(parts)
    if parts["seal"]:
        sha = digest(parts["policy"])
        given = [{**one, "policy_sha256": sha} for one in parts["authorizations"]]
    return ResearchReceipts(parts["policy"], tuple(given), tuple(parts["reads"]))

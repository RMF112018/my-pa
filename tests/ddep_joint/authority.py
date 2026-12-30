"""Simulated stores of what the owner, the controller and the reader recorded.

Everybody in them is invented, and so is their authority. The captures are made from what
`observe` found when it opened the files, never from a report or from a receipt.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from my_pa.application.joint_research import Evidence, ResearchReceipts, digest, moment
from my_pa.application.research_admission import APPROVAL, CAPTURE, Kept, Roster
from tests.ddep_joint.packets import MINUTE, iso
from tests.ddep_joint.returns import Records

OWNER, CONTROLLER, READER = "simulated-owner", "simulated-controller", "simulated-reader"


def kept(body: object, by: str, at: datetime) -> Kept:
    return Kept(json.dumps(body, sort_keys=True).encode(), by, at)


@dataclass
class Stores:
    """`Authority`, in memory."""

    people: Roster | None
    read: list[Kept] = field(default_factory=list)
    given: list[Kept] = field(default_factory=list)
    policies: dict[tuple[str, int], Kept] = field(default_factory=dict)
    approvals: dict[str, Kept] = field(default_factory=dict)
    judged: list[Kept] = field(default_factory=list)

    def roster(self, request_id: str) -> Roster | None:
        return self.people

    def capture(self, sha256: str) -> Kept | None:
        return next((one for one in self.read if one.sha256 == sha256), None)

    def kept_reads(self, request_id: str) -> Sequence[Kept]:
        return tuple(self.read)

    def authorizations(self, request_id: str) -> Sequence[Kept]:
        return tuple(self.given)

    def policy(self, policy_id: str, revision: int) -> Kept | None:
        return self.policies.get((policy_id, revision))

    def approval(self, reference: str) -> Kept | None:
        return self.approvals.get(reference)

    def judgements(self, request_id: str) -> Sequence[Kept]:
        return tuple(self.judged)


def capture_of(got: Records, evidence: Evidence, read: dict[str, Any]) -> dict[str, Any]:
    """What the reader kept of one cell: the listing as it came, and what it opened."""
    listing = evidence.listing(read["lane"], read["scope_id"])
    assert listing is not None
    rows = [
        {"source_id": one.source_id, "version": one.version, "sha256": one.content_sha256,
         "bytes": one.size, "available_at": iso(one.available_at), "places": list(one.places)}
        for one in evidence.of(read["lane"], read["scope_id"])
    ]  # fmt: skip
    same = ("request_id", "attempt_id", "topic_id", "lane", "scope_id", "reader", "read_from",
            "all_dates", "read_end", "started_at", "finished_at", "terminal")  # fmt: skip
    return {
        "schema": CAPTURE, "request_sha256": got.plan.chain[0], **{n: read[n] for n in same},
        "descriptor": listing.descriptor, "unavailable": list(listing.unavailable),
        "partitions": [{"name": "all", "count": len(rows), "terminal": listing.terminal}],
        "sources": rows,
    }  # fmt: skip


def simulated_authority(
    got: Records,
    evidence: Evidence,
    receipts: ResearchReceipts,
    change: Callable[[dict[str, Any]], object] = id,
) -> tuple[list[dict[str, Any]], Stores]:
    """The read receipts, each with the digest of its capture, and the stores behind them.

    `change` spoils `captures`, `approval`, `policy` or `people` before they are sealed, and
    `stores` and `reads` can be spoiled afterwards by the caller.
    """
    reads = [copy.deepcopy(dict(read)) for read in receipts.reads]
    policy = copy.deepcopy(dict(receipts.policy or {}))
    approved = moment(policy["owner_approved_at"])
    parts: dict[str, Any] = {
        "captures": [capture_of(got, evidence, read) for read in reads],
        "policy": policy,
        "approval": {
            "schema": APPROVAL, "policy_id": policy["policy_id"], "revision": policy["revision"],
            "policy_sha256": digest(policy), "approved_by": OWNER, "approved_at": iso(approved),
        },
        "authorizations": [copy.deepcopy(dict(one)) for one in receipts.authorizations],
        "owner": OWNER, "controller": CONTROLLER, "reader": READER,
        "people": Roster(OWNER, frozenset({CONTROLLER}), frozenset({READER}),
                         frozenset({"simulated-worker"})),
        "authorized_later": timedelta(0),
    }  # fmt: skip
    change(parts)
    stores = Stores(parts["people"])
    for read, body in zip(reads, parts["captures"], strict=True):
        one = kept(body, parts["reader"], moment(body["finished_at"]))
        stores.read.append(one)
        read["trace_sha256"] = one.sha256
    named = (policy["policy_id"], policy["revision"])
    stores.policies[named] = kept(parts["policy"], parts["controller"], approved - MINUTE)
    stores.approvals[policy["owner_approval_ref"]] = kept(
        parts["approval"], parts["owner"], approved
    )
    for given in parts["authorizations"]:
        at = moment(given["approved_at"]) + parts["authorized_later"]
        stores.given.append(kept(given, parts["controller"], at))
    return reads, stores

"""One fictional day for the daily briefing's decision (R05D).

No project, person, record or number is real. `Day` holds the parts of a day as plain values;
a test changes one and `build()` makes the files, their pins and the case from it.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from my_pa.domain.reports.daily_accountability import REGISTER_SCHEMA
from my_pa.domain.reports.daily_brief import LANES, canonical
from my_pa.domain.reports.daily_opening import PULSE_KEYS
from my_pa.domain.reports.daily_qualification import (
    CASE_SCHEMA,
    HEADS,
    Files,
)
from tests.daily_accountability_fixtures import item as obligation

__all__ = ["AMENDMENT", "DAY", "NOW", "OVERLAY", "RUN", "Day", "notebook_day", "pin", "sha"]

#: A Tuesday with nothing closed, in winter time: 2:45 a.m. is 07:45 UTC.
DAY: Final = date(2027, 2, 9)
RUN: Final = f"HARBOR-{DAY}"
CUTOFF: Final = "2027-02-09T07:45:00Z"
BEFORE: Final = "2027-02-09T07:10:00Z"
NOW: Final = datetime(2027, 2, 9, 9, 0, tzinfo=UTC)
#: Stand-ins for the two controlling documents; the tests pin these instead.
OVERLAY: Final = b"A fictional overlay."
AMENDMENT: Final = b"A fictional amendment."


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pin(data: bytes, path: str) -> dict[str, Any]:
    digest = sha(data)
    return {"path": path, "version": f"fv1_{digest}", "bytes": len(data), "sha256": digest}


def source(record: str, **given: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "record": record,
        "version": f"{record}-v2",
        "locator": "row 4",
        "basis": "original",
        "workspace": "mcp",
        "available_at": BEFORE,
        "as_of": "2027-02-08",
    } | given


def item(name: str, lane: str, title: str, **given: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": name,
        "lane": lane,
        "kind": "action",
        "title": title,
        "source": source(f"rec-{name}"),
        "review": "new",
        "needs_current": False,
        "source_current": "current",
        "authority": None,
        "owed": None,
        "owner": None,
        "owner_basis": "unknown",
        "due": None,
        "rests_on": [],
        "separable": True,
        "use": "include",
        "reason": "",
    } | given


def mail(**given: Any) -> dict[str, Any]:  # noqa: ANN401
    """The mail as the night's 2 a.m. update left it: up to 1:58, and not to 2:45."""
    return {
        "name": "Mail",
        "family": "mail",
        "lane": "CORRESPONDENCE",
        "workspace": "mcp",
        "cadence": "known",
        "cycle": "succeeded",
        "proved_at": BEFORE,
        "expected_through": "2027-02-09T06:55:00Z",
        "captured_through": "2027-02-09T06:58:00Z",
        "last_date": None,
        "gaps": [],
        "unsupported": None,
        "material": True,
        "effect": "Later mail is read tomorrow.",
    } | given


def meeting(name: str, **given: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": name,
        "name": f"Dock review {name}",
        "held": "unknown",
        "attended": "unknown",
        "recording": "unknown",
        "because": None,
        "records": [],
        "effect": "Its outcome is not used.",
    } | given


class Day:
    """A complete day with two owed items, one risk and one known open issue."""

    def __init__(self) -> None:
        self.lanes: dict[str, dict[str, Any]] = {
            lane: {
                "status": "RESEARCH_READY",
                "consumer_eligible": True,
                "complete_through": "2027-02-09T06:58:00Z",
                "rejected_for": None,
                "because": None,
                "cells": [
                    {
                        "name": "today's changes",
                        "required": True,
                        "state": "complete",
                        "known": 6,
                        "read": 6,
                        "reason": "",
                    }
                ],
                "review": {
                    "found": 6,
                    "reviewed": 5,
                    "unresolved": 1,
                    "not_applicable": 0,
                    "excluded": 0,
                    "unperformed": 0,
                },
                "debt": [],
            }
            for lane in LANES
        }
        #: Lanes with no receipt: name to the terminal observation.
        self.absent: dict[str, dict[str, Any]] = {}
        #: Fields of a receipt that differ from the plain one.
        self.receipts: dict[str, dict[str, Any]] = {}
        self.items = [
            item(
                "HB-1",
                "CORRESPONDENCE",
                "Answer the harbor master about the crane window",
                owed="reply",
                owner="Robin Vale",
                owner_basis="verified",
            ),
            item(
                "HB-2",
                "CORRESPONDENCE",
                "Send the signed berth plan",
                owed="action",
                owner="Robin Vale",
                owner_basis="verified",
                due="2027-02-10",
            ),
            item("HB-3", "DOCUMENTS", "Two pile drawings disagree on the cut-off", kind="risk"),
            item(
                "HB-OLD",
                "MEETINGS",
                "The tank pad load is still not confirmed",
                kind="open_issue",
                review="known_open",
            ),
        ]
        #: What the case says was open, and the earlier register, which says it itself.
        self.prior = ["HB-OLD"]
        self.earlier: list[dict[str, Any]] = [obligation("HB-OLD")]
        #: Fields of a lane's own evidence file that differ from the plain one.
        self.evidence: dict[str, dict[str, Any]] = {}
        self.carried = [{"id": "HB-OLD", "state": "open_checked", "proof": "HB-OLD", "because": ""}]
        self.sources = [
            mail(),
            mail(
                name="Project files",
                family="files",
                lane="DOCUMENTS",
                workspace="work",
                cadence="none",
                cycle=None,
                proved_at=None,
                expected_through=None,
                captured_through=None,
                last_date="2027-01-20",
                material=False,
                effect="Only changed files are read.",
            ),
        ]
        self.meetings = [meeting("A", records=["notes"], held="held")]
        self.metrics: list[dict[str, Any]] = [
            {
                "key": key,
                "label": f"Harbor measure {chr(65 + at)}",
                "state": "reported",
                "value": str(at * 10 + 3),
                "unit": "count",
                "as_of": "2027-02-08",
                "source": source(f"metric-{at}"),
                "reason": "",
            }
            for at, key in enumerate(PULSE_KEYS)
        ]
        self.synthesis: dict[str, Any] = {"consumer_eligible": True}
        self.useful_because: str | None = "It names today's crane reply and the open pile risk."
        #: The day's cutoff: 2:45, or that of its START.json.
        self.cutoff = CUTOFF
        #: The last word on the case, just before it is used.
        self.case: dict[str, Any] = {}

    def after(self, minutes: int) -> str:
        """That long after the day's cutoff."""
        return f"{datetime.fromisoformat(self.cutoff) + timedelta(minutes=minutes):%FT%TZ}"

    def item(self, name: str) -> dict[str, Any]:
        return next(one for one in self.items if one["id"] == name)

    def limited(self, lane: str = "ENTITY_RELATIONSHIP", **given: Any) -> Day:  # noqa: ANN401
        """`lane` delivered with gaps: useful, and not complete."""
        self.lanes[lane] |= {
            "status": "RESEARCH_READY_WITH_LIMITATIONS",
            "consumer_eligible": False,
            "complete_through": None,
            "because": "The full list of who may sign was not available.",
        } | given
        self.synthesis["consumer_eligible"] = False
        return self

    def without(self, lane: str, **given: Any) -> Day:  # noqa: ANN401
        """`lane` gave nothing by the time it was waited for."""
        self.absent[lane] = {
            "state": "missing",
            "observed_at": self.after(45),
            "waited_until": self.after(44),
            "reason": "No final result was published.",
            "scope": "New and changed records of this night.",
            "known_items": None,
            "effect": "Changes there may be unknown.",
        } | given
        self.synthesis["consumer_eligible"] = False
        return self

    def quiet(self) -> Day:
        """Nothing found, nothing open from before."""
        self.items, self.prior, self.earlier, self.carried = [], [], [], []
        return self

    def register(self) -> dict[str, Any]:
        """The action register of the day before."""
        return {
            "schema": REGISTER_SCHEMA,
            "operating_date": "2027-02-08",
            "items": self.earlier,
            "notes": [],
            "asked": [],
            "next_day": [],
        }

    def build(self) -> tuple[dict[str, Any], Files]:
        data = [OVERLAY, AMENDMENT]

        def file(document: Mapping[str, Any], path: str) -> dict[str, Any]:
            data.append(canonical(document))
            return pin(data[-1], f"DAYS/{DAY}/{path}")

        head = {"run_id": RUN, "operating_date": DAY.isoformat(), "source_cutoff": self.cutoff}
        evidence: dict[str, Any] = {}
        slots: dict[str, Any] = {}
        for lane, said in self.lanes.items():
            sources = [one["source"] for one in self.items if one["lane"] == lane]
            if lane == "PROJECT_CONTROLS":
                sources += [one["source"] for one in self.metrics if one.get("source")]
            told = ("record", "version", "locator", "available_at")
            found = [{name: one[name] for name in told} for one in sources]
            written = {"lane": lane, "findings": found} | self.evidence.get(lane, {})
            evidence[lane] = file(written, f"{lane}.json")
            if lane in self.absent:
                slots[lane] = self.absent[lane]
                continue
            flags = {k: said[k] for k in ("status", "consumer_eligible", "complete_through")}
            receipt = head | {"lane": lane, "initial": evidence[lane]} | flags
            receipt |= self.receipts.get(lane, {})
            slots[lane] = {
                "state": "receipt",
                "receipt": file(receipt, f"{lane}_FINAL_RECEIPT.json"),
            } | {k: said[k] for k in ("rejected_for", "because", "cells", "review", "debt")}
        names = [one["id"] for one in self.items]
        projection = file({"items": names}, "SYNTHESIS.json")
        crosswalk = file({"placed": names, "of": RUN}, "CROSSWALK.json")
        receipt = head | {
            "role": "SYNTHESIS",
            "synthesis": projection,
            "action_placement_crosswalk": crosswalk,
            "source_final_receipts": [
                {"role": lane, "receipt": slot["receipt"]}
                for lane, slot in slots.items()
                if "receipt" in slot
            ],
        }
        case = {
            "schema": CASE_SCHEMA,
            "operating_date": DAY.isoformat(),
            "run_id": RUN,
            "cutoff_at": self.cutoff,
            "decided_at": self.after(55),
            "policy": {"overlay_sha256": sha(OVERLAY), "amendment_sha256": sha(AMENDMENT)},
            "control": [pin(OVERLAY, "CONTROL/A.md"), pin(AMENDMENT, "CONTROL/B.md")],
            "heads": [{"name": n, "expected": f"{n}-7", "found": f"{n}-7"} for n in HEADS],
            "synthesis": {
                "receipt": file(receipt | self.synthesis, "SYNTHESIS_RECEIPT.json"),
                "projection": projection,
                "crosswalk": crosswalk,
            },
            "prior": {
                "register": file(self.register(), "PRIOR_REGISTER.json"),
                "open": self.prior,
            },
            "lanes": slots,
            "sources": self.sources,
            "meetings": self.meetings,
            "items": [one | {"evidence": evidence[one["lane"]]} for one in self.items],
            "carried": self.carried,
            "metrics": [
                {"evidence": evidence["PROJECT_CONTROLS"] if one["value"] is not None else None}
                | one
                for one in self.metrics
            ],
            "useful_because": self.useful_because,
        } | self.case
        return copy.deepcopy(case), Files.of(data)


def notebook_day(
    accountability: Mapping[str, Any],
    *,
    limited: bool,
    known: Sequence[str] = ("HB-LEAD",),
    cutoff: str = CUTOFF,
) -> Day:
    """A day that decided every action, finding and measure of the synthesis's own document,
    for the one notebook; `known` were open before. On a limited day the documents lane gave
    nothing, and what it had is left out."""
    day = Day().quiet()
    day.cutoff = cutoff
    kinds = {"Decision": "decision", "Risk": "risk"}
    owed = {
        "personal_reply": "reply",
        "personal_action": "action",
        "team_action": "team",
        "external_wait": "waiting",
    }
    for one in accountability["proposals"]:
        old = {"kind": "open_issue", "review": "known_open"} if one["id"] in known else {}
        given = {
            "kind": kinds.get(one["category"], "action"),
            "owed": owed.get(one["kind"]),
            "owner": one.get("accountable"),
            "owner_basis": one.get("owner_basis", "unknown"),
            "due": None if one.get("due") is None else one["due"]["day"],
        }
        lane = one["evidence"][0]["lane"]
        day.items.append(item(one["id"], lane, one["title"], **given | old))
    for section in accountability["sections"]:
        for block in section["blocks"]:
            for name in block.get("placements", ()):
                day.items.append(item(name, "PROJECT_CONTROLS", block["title"], kind="context"))
    day.earlier = [one for one in accountability["proposals"] if one["id"] in known]
    day.prior = [one["id"] for one in day.earlier]
    day.carried = [
        {"id": name, "state": "open_checked", "proof": name, "because": ""} for name in day.prior
    ]
    for shown, one in zip(day.metrics, accountability["pulse"], strict=True):
        shown |= {name: one[name] for name in ("key", "label", "unit", "value")}
        if one["value"] is None:
            shown |= {"state": "unknown", "reason": one["basis"]}
    if limited:
        day.without("DOCUMENTS")
        day.items.append(item("HB-GONE", "DOCUMENTS", "The crane base drawing is void"))
    return day

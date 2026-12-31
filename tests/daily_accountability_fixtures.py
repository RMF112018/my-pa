"""Fictional days with known answers, for the action-first daily report.

No project, person, record or number is real. `EXPECTED` was written down before the code
was run on these days, and says what a careful reader would put where.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Final

from my_pa.domain.reports.daily_accountability import REGISTER_SCHEMA, THREAD_CLASSES
from my_pa.domain.reports.daily_brief import ACCOUNTABILITY_SCHEMA, LANES
from my_pa.domain.reports.daily_opening import PULSE_KEYS

__all__ = [
    "DAY",
    "EXPECTED",
    "OWNER",
    "busy_day",
    "empty_register",
    "full_day",
    "item",
    "pulse",
    "quiet_day",
    "said",
]

#: A Tuesday with nothing closed.
DAY: Final = date(2027, 2, 9)
OWNER: Final = "Robin Vale"
_BEFORE: Final = "2027-02-08T20:00:00+00:00"

_ROSTER: Final = [
    {"name": "Alex Moor", "known_as": ["Al"]},
    {"name": "Dana Reyes", "known_as": []},
    {"name": "Kim Sato", "known_as": []},
    {"name": "Kim Osei", "known_as": []},
]


def item(name: str, **given: Any) -> dict[str, Any]:  # noqa: ANN401
    """One proposed obligation of a fictional harbor job."""
    base: dict[str, Any] = {
        "id": name,
        "project": "Harbor Hall",
        "situation": "Harbor Hall",
        "title": f"Settle {name}",
        "kind": "team_action",
        "category": "Action",
        "done_when": "The recipient confirms it in writing.",
        "evidence": [
            {
                "text": f"Harbor register, row for {given.get('title', name)}, Feb. 8.",
                "lane": "PROJECT_CONTROLS",
                "basis": "record",
                "available_at": _BEFORE,
            }
        ],
    }
    kind = given.get("kind", base["kind"])
    if kind in ("personal_action", "personal_reply"):
        base |= {"accountable": OWNER, "owner_basis": "verified"}
    return base | given


def _due(day: str, kind: str = "committed", **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"day": day, "kind": kind, "evidence": f"Stated in the {kind} record."} | more


def _full() -> list[dict[str, Any]]:
    """Sixteen obligations; `EXPECTED` says where each belongs."""
    return [
        item(
            "HB-TANK",
            situation="Tank pad",
            title="Release or stop the tank pad pour",
            kind="verification",
            category="Decision",
            accountable="Dana Reyes",
            owner_basis="verified",
            due=_due("2027-02-09", precision="time", at="2 p.m. ET"),
            intervene={
                "why": "Concrete is booked for 2 p.m. and the design reply covers the old load.",
                "evidence": "Pour booking of Feb. 8; the reply of Feb. 3 names load case A, not B.",
                "verify": True,
            },
            impact="A pour on the wrong load means removal and a two-week loss.",
            facts=["The design reply of Feb. 3 covers load case A only."],
        ),
        item(
            "HB-PRICE",
            situation="Curtain wall price",
            title="Decide the curtain wall alternate",
            kind="personal_action",
            category="Decision",
            requester="Pat Lund",
            due=_due("2027-02-05"),
            impact="The mill slot lapses on Feb. 12.",
            facts=["The alternate saves 3 weeks and adds $41,000."],
        ),
        item(
            "HB-SIGN",
            situation="Permit set",
            title="Sign the permit resubmittal",
            kind="personal_action",
            requester="City desk",
            due=_due("2027-02-09", "contractual"),
            impact="The review clock starts only on receipt.",
        ),
        item(
            "HB-BUYOUT",
            situation="Elevator buyout",
            title="Choose the elevator bidder to interview first",
            kind="personal_action",
            category="Decision",
            due=_due("2027-02-19", "target"),
            act_today={
                "why": "The first bidder's hold ends tomorrow.",
                "evidence": "Bidder letter of Feb. 1.",
            },
        ),
        item(
            "HB-REPLY1",
            situation="Mockup",
            title="Answer whether the mockup may move to Friday",
            kind="personal_reply",
            recipient="Lee Arden",
            requester="Lee Arden",
            due=_due("2027-02-09", "requested"),
            impact="The mockup crew is released at noon without an answer.",
            evidence=[
                {
                    "text": "Email from Lee Arden at 4:10 PM on 02/08/2027 with subject Gate",
                    "lane": "CORRESPONDENCE",
                    "basis": "record",
                    "available_at": _BEFORE,
                }
            ],
        ),
        item(
            "HB-REPLY2",
            situation="Insurance",
            title="Send the signed insurance rider",
            kind="personal_reply",
            recipient="Noor Hale",
            due=_due("2027-02-04", "requested"),
            impact="Their site access ends without it.",
        ),
        item(
            "HB-REPLY3",
            situation="Lunch talk",
            title="Tell Jo whether you will speak in March",
            kind="personal_reply",
            recipient="Jo Finch",
        ),
        item(
            "HB-TEAM1",
            situation="Tank pad",
            title="Get the revised footing calculation sealed",
            accountable="Dana Reyes",
            owner_basis="verified",
            due=_due("2027-02-09"),
        ),
        item(
            "HB-TEAM2",
            situation="Roof drains",
            title="Return the roof drain submittal",
            accountable="Dana Reyes",
            owner_basis="verified",
            due=_due("2027-02-03"),
        ),
        item(
            "HB-TEAM3",
            situation="Site survey",
            title="Post the as-built survey",
            accountable="Alex Moor",
            owner_basis="verified",
            due=_due("2027-02-09"),
        ),
        item(
            "HB-TEAM4",
            situation="Site survey",
            title="Order the gate hardware",
            accountable="Alex Moor",
            owner_basis="verified",
            due=_due("2027-02-11"),
        ),
        item(
            "HB-OWNERLESS",
            situation="Fire main",
            title="Find who restores the fire main valve",
            category="Risk",
            act_today={
                "why": "The watch that covers it ends tonight.",
                "evidence": "Fire watch log, Feb. 8.",
                "verify": True,
            },
        ),
        item(
            "HB-RFI",
            situation="Slab edge",
            title="Settle the slab edge question",
            kind="verification",
            category="Constraint",
            accountable="Kim Sato",
            owner_basis="verified",
            controlling_record="RFI 114",
            due=_due("2027-02-08", "contractual"),
        ),
        item(
            "HB-WAIT",
            situation="Steel",
            title="Mill certificates for the second delivery",
            kind="external_wait",
            accountable="Orr Steel",
            owner_basis="verified",
            due=_due("2027-02-09"),
        ),
        item(
            "HB-LEAD",
            situation="Switchgear",
            title="Start the switchgear release",
            accountable="Alex Moor",
            owner_basis="verified",
            due=_due("2027-03-15"),
            start_by="2027-02-11",
        ),
        item(
            "HB-LATER",
            situation="Closeout",
            title="Draft the closeout list",
            accountable="Alex Moor",
            owner_basis="verified",
            due=_due("2027-02-01", "suggested"),
        ),
    ]


#: Tier, then the opening's section for tiers 0 and 1. Fixed before the first run.
EXPECTED: Final[dict[str, tuple[int, str | None]]] = {
    "HB-TANK": (0, "My day"),
    "HB-PRICE": (1, "My day"),
    "HB-SIGN": (1, "My day"),
    "HB-BUYOUT": (1, "My day"),
    "HB-REPLY1": (1, "My day"),
    "HB-REPLY2": (1, "My day"),
    "HB-REPLY3": (3, None),
    "HB-TEAM1": (1, "Team and issues requiring intervention"),
    "HB-TEAM2": (1, "Team and issues requiring intervention"),
    "HB-TEAM3": (1, "Team and issues requiring intervention"),
    "HB-TEAM4": (2, None),
    "HB-OWNERLESS": (1, "Team and issues requiring intervention"),
    "HB-RFI": (1, "Team and issues requiring intervention"),
    "HB-WAIT": (1, "Team and issues requiring intervention"),
    "HB-LEAD": (2, None),
    # Its date is only a suggestion: nobody is late.
    "HB-LATER": (3, None),
}


def pulse() -> list[dict[str, Any]]:
    """The 13 measures: a fall below zero, an unknown, a zero before, and a plain change."""
    special: dict[str, tuple[str | None, str | None]] = {
        "TBRR.coord_unknown": (None, None),
        "TBRG.prime_approved": ("-12500.50", "4000"),
        "TBRG.commitment_pending": ("3", "0"),
        "TBRR.observation_records": ("41", None),
    }
    out = []
    for number, key in enumerate(PULSE_KEYS, start=1):
        value, prior = special.get(key, (str(number * 10), str(number * 8)))
        money = any(part in key for part in ("cost", "revenue", "prime", "commitment"))
        out.append(
            {
                "key": key,
                "label": key.partition(".")[2].replace("_", " ").capitalize(),
                "unit": "USD" if money else "count",
                "value": value,
                "as_of": None if value is None else "Feb. 8",
                "prior": None if prior is None else {"value": prior, "as_of": "Feb. 5"},
                "basis": "Fictional export; driver: two new lines.",
            }
        )
    return out


def said(
    proposals: list[dict[str, Any]],
    *,
    day: date = DAY,
    gaps: tuple[str, ...] = (),
    **more: Any,  # noqa: ANN401
) -> dict[str, Any]:
    """What the synthesis writes about one day."""
    known = not gaps
    inventory = [
        {
            "candidate": f"cand-{one['id']}",
            "lane": one["evidence"][0]["lane"],
            "goes_to": "obligation",
            "obligation": one["id"],
            "reason": "",
        }
        for one in proposals
    ]
    inventory.append(
        {
            "candidate": "cand-other-job",
            "lane": "DOCUMENTS",
            "goes_to": "excluded",
            "obligation": None,
            "reason": "Another job's drawing with a like name.",
        }
    )
    assert {one["lane"] for one in inventory} <= set(LANES)
    return {
        "schema": ACCOUNTABILITY_SCHEMA,
        "operating_date": day.isoformat(),
        "owner": OWNER,
        "roster": [dict(person) for person in _ROSTER],
        "proposals": proposals,
        "answers": {},
        "rechecks": {},
        "inventory": inventory,
        "threads": dict(zip(THREAD_CLASSES, (2, 3, 1, 4, 20), strict=True)),
        "coverage": {"actions": known, "replies": known, "others": known, "gaps": list(gaps)},
        "pulse": pulse(),
        "sections": [
            {
                "title": "Other findings",
                "blocks": [
                    {
                        "type": "entry",
                        "placements": ["finding-1"],
                        "title": "Survey control",
                        "text": "Two control points moved by less than the tolerance.",
                        "reference": "Survey note of Feb. 8.",
                    }
                ],
            }
        ],
    } | more


def empty_register(day: str = "2027-02-08") -> dict[str, Any]:
    return {
        "schema": REGISTER_SCHEMA,
        "operating_date": day,
        "items": [],
        "notes": [],
        "asked": [],
        "next_day": [],
    }


def full_day(**more: Any) -> dict[str, Any]:  # noqa: ANN401
    return said(_full(), **more)


def quiet_day() -> dict[str, Any]:
    keep = ("HB-SIGN", "HB-REPLY1", "HB-TEAM3", "HB-LATER")
    return said([one for one in _full() if one["id"] in keep])


def busy_day(many: int = 60) -> dict[str, Any]:
    """`many` more obligations due or overdue today than any two pages can show."""
    people = ("Dana Reyes", "Alex Moor", "Kim Sato", "Kim Osei")
    kinds = ("personal_action", "personal_reply", "team_action", "verification")
    more = []
    for n in range(many):
        kind = kinds[n % 4]
        given: dict[str, Any] = {
            "kind": kind,
            "title": f"Return package {n:02} with every comment closed and the stamp page signed",
            "situation": f"Package group {n % 3 + 1}",
            "due": _due("2027-02-08" if n % 3 else "2027-02-09"),
            "impact": "The next trade waits for it.",
        }
        if kind == "personal_reply":
            given["recipient"] = ("Lee Arden", "Noor Hale", "Jo Finch")[n // 4 % 3]
        elif kind in ("team_action", "verification"):
            given |= {"accountable": people[n // 4 % 4], "owner_basis": "verified"}
        more.append(item(f"HB-BUSY{n:02}", **given))
    return said([*_full(), *more])

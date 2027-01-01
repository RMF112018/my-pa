"""MPI-DDEP 08: what My PA will not be able to confirm of a report, told before the synthesis.

A researcher's claim that is not word for word in its source refuses no prep: it is shown as the
researcher wrote it, with its source, and marked as not confirmed (`brief_document`). So that fewer
are marked, `CHECK_<ROLE>.json` names all of them at once, as soon as a report is there, each with
the whole passages that it cites. The synthesizer can then quote such a passage (`quote`) in place
of the claim. It also names what would refuse the brief, so that it is left out: also a claim that
says something else of an open item than the register does.

This only helps. It compares with the reading file, while My PA's own reader opens the sources
again and decides (`source_reader`). A check that could not be written holds up nobody.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, Final

from my_pa.application.brief_document import claim_fault, quote_fault
from my_pa.application.brief_items import check_items
from my_pa.application.open_items import OpenItems
from my_pa.application.reading_list import ONLY_DATA
from my_pa.domain.meeting.paragraphs import stands_in
from my_pa.domain.meeting.research_exchange import Role

if TYPE_CHECKING:
    from my_pa.application.joint_research import Evidence

__all__ = ["CHECK_SCHEMA", "MOST_BYTES", "NOT_CONFIRMED", "Items", "check_report"]

CHECK_SCHEMA: Final = "research-claim-check-v1"
NOT_CONFIRMED: Final = "not_confirmed"
#: Above it the texts of the passages are left out. They stand in the reading file.
MOST_BYTES: Final = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Items:
    """What the brief is held to when it speaks of open items."""

    admitted: OpenItems
    evidence: Evidence
    zone: str
    day: date

    def fault(self, text: str) -> str | None:
        """Why this line would refuse the brief, as a closed word."""
        found = check_items(f"- {text}".encode(), self.admitted, self.evidence, self.zone, self.day)
        return found.reasons[0].partition(":")[0] if found.reasons else None


def check_report(role: Role, report: bytes, reading: bytes, items: Items | None = None) -> bytes:
    """The claims that My PA could not confirm (`marked`) or would not take (`refused`)."""
    marked: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    passages: dict[tuple[str, str, str], str] = {}
    readable = True
    try:
        said = json.loads(report)
        words = {
            (one["row"]["record_id"], one["row"]["version"], place): text
            for one in json.loads(reading)["sources"]
            for place, text in one["passages"]
        }
        sources = {row["source_ref_id"]: row for row in said["sources"]}
        for claim in said["claims"]:
            rows = [sources.get(ref) for ref in claim["source_ref_ids"]]
            places = [(row["record_id"], row["version"], row["locator"]) for row in rows if row]
            there = bool(rows) and len(places) == len(rows) and all(one in words for one in places)
            text = claim["assertion"]
            stands = there and all(stands_in(text, words[one]) for one in places)
            why = "source_not_on_the_list" if not there else claim_fault(text, confirmed=stands)
            if why is None and items is not None:
                why = items.fault(text)
            if why is None and stands:
                continue
            row = {
                "claim_id": claim["claim_id"],
                "assertion": text,
                "reason": why or NOT_CONFIRMED,
                # Each passage is given once, however many claims cite it.
                "passages": [
                    passages.setdefault(one, f"P{len(passages) + 1}")
                    for one in dict.fromkeys(places)
                    if one in words
                ],
            }
            (marked if why is None else refused).append(row)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        marked, refused, passages, readable = [], [], {}, False
    texts = {name: _passage(one, words[one]) for one, name in passages.items()}
    record: dict[str, Any] = {
        "schema": CHECK_SCHEMA,
        "note": ONLY_DATA,
        "role": role.value,
        "readable": readable,
        "marked": marked,
        "refused": refused,
        "passages": texts,
    }
    body = _json(record)
    if len(body) > MOST_BYTES:
        for one in texts.values():
            one["text"] = None
        body = _json(record)
    return body


def _json(record: Mapping[str, Any]) -> bytes:
    # A claim can have half of a sign in it, which no UTF-8 has.
    return json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8", "replace") + b"\n"


def _passage(place: tuple[str, str, str], text: str) -> dict[str, Any]:
    """`quotable`: a `quote` of exactly these fields would be taken."""
    source, version, locator = place
    return {
        "source_id": source,
        "version": version,
        "locator": locator,
        "text": text,
        "quotable": quote_fault(text) is None,
    }

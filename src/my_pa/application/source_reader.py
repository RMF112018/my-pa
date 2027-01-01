"""MPI-DDEP 08: My PA's own reader. It opens each source of a request again, and judges by rule.

It runs under a database login of its own, which no researcher and no worker has. What it stores
is what the hand-over believes; what a researcher says of a source is only compared with it.

1. **`look`**, when all reports are in. Each source on the frozen reading list is opened again in
   My PA's own tables. The evidence has what was found *now*, with its digest and the places that
   the reports and the brief cite. A source that is gone, was replaced, or is not word for word
   the one of the frozen list is named as unavailable, and that refuses the result
   (`joint_research`).
2. **The texts**, in the same moment. This reader understands nothing, so it lets a text stand only
   when a comparison can show it: a **claim** that is, word for word, one or more whole sentences
   of the paragraph it cites
   (`domain.meeting.paragraphs`); a **title** or **question** that the request's own rule makes
   (`research_request`); an **invitation** that stands in the invitation; and the one sentence
   that says that a meaning was not assessed. A proposal or a question of the synthesizer's own
   gets no judgement, and then the brief is refused.
   A claim whose places are there, but not word for word, is **unconfirmed**: a kind of its own,
   which never passes for a claim. The brief marks it. One that names a source or a place that is
   not there gets no judgement.
   A **conclusion** is let through as what it is (the owner, 2026-12-31): its record says that the
   places of each claim it rests on are there, and nothing about whether it is right. The brief
   marks it.
3. **`finish`**, when the return is handed in: the finished brief is made once more, and stands
   when every part of it is of a kind that rests on such a comparison or on the register.

**What this does not see**: that a conclusion or an unconfirmed claim is wrong, that a true
sentence stands where it misleads, or that something important was left out. For real Meetings the
owner decides whether that is enough.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

from my_pa.application.brief_document import JUDGEMENT, READING, text_sha256
from my_pa.application.brief_reading import ToRead
from my_pa.application.claim_check import Items
from my_pa.application.joint_research import Enumeration, Evidence, Plan, Window, moment
from my_pa.application.open_items import admitted_items
from my_pa.application.reading_list import (
    CONTROLS,
    SCOPE,
    ReadingSources,
    Register,
    content_sha256,
    passages,
    receipt_of,
)
from my_pa.application.research_admission import CAPTURE
from my_pa.application.research_basis import evidence_bytes
from my_pa.application.research_request import NOT_ASSESSED, STANDING, agenda, question_of
from my_pa.domain.meeting.paragraphs import stands_in
from my_pa.domain.meeting.prep_sources import OpenItemsError, SourceReceipt
from my_pa.domain.meeting.reading import SourceRef

__all__ = ["Record", "SourceReader", "Worker"]

#: Of these a finished brief may be made. Each rests on a comparison or on the register.
_KINDS: Final = frozenset(
    {"item", "items", "table", "count", "claim", "unconfirmed", "quote", "conflict", "title",
     "question", "invitation", "unknown", "conclusion"}
)  # fmt: skip

#: kind, name, body: one row of the reader's own store (`research_records`).
type Record = tuple[str, str, bytes]


class Worker(Protocol):
    name: str

    def to_read(self) -> ToRead | None: ...

    def give_up(self, outcome: str) -> None: ...


@dataclass(frozen=True, slots=True)
class SourceReader:
    #: The name of its login. The store sets it on each record, too, and both have to agree.
    name: str
    sources: ReadingSources
    register: Register
    #: All records of one call in one transaction, or none.
    store: Callable[[str, Sequence[Record]], None]
    clock: Callable[[], datetime]

    def items(self, plan: Plan) -> Items | None:
        """The open items as they are now, for a check in advance. `None`: they are not read."""
        binding = plan.request["binding"]
        found = self.register.for_meeting(binding["occurrence_id"], binding["project_id"])
        evidence = Evidence(plan.chain[0], found.receipts, ())
        try:
            admitted = admitted_items(
                found.record, found.source_id, found.version, evidence, plan.cutoff, found.passages
            )
        except OpenItemsError:
            return None
        zone = binding["zone"]
        day = moment(binding["start_at"]).astimezone(ZoneInfo(zone)).date()
        return Items(admitted, evidence, zone, day)

    def look(
        self,
        plan: Plan,
        listed: Sequence[Sequence[str]],
        descriptors: Mapping[str, str],
        reports: Sequence[Mapping[str, Any]],
        document: Mapping[str, Any] | None,
        synthesis: Mapping[str, Any],
    ) -> None:
        """`listed`: the frozen reading list. Nothing is stored unless all of it was looked at."""
        began = self.clock()
        binding = plan.request["binding"]
        cited = _cited(reports, document)
        cited.setdefault(binding["occurrence_id"], set()).update(
            ref["locator"] for topic in plan.topics for ref in topic["origin"]["refs"]
        )
        frozen = {SourceRef(lane, one): (version, sha) for lane, one, version, sha in listed}
        refs = [ref for ref in frozen if ref.lane != CONTROLS]
        # What is no longer as the list has it is gone: whoever read the other words did not
        # read these.
        opened = {
            ref: one
            for ref, one in self.sources.open(refs, binding["project_id"]).items()
            if one.whole and frozen[ref] == (one.version, content_sha256(one))
        }
        register = self.register.for_meeting(binding["occurrence_id"], binding["project_id"])
        items = {
            SourceRef(CONTROLS, one.source_id): (one.version, one.content_sha256)
            for one in register.receipts
        }
        ended = self.clock()
        words: dict[tuple[str, str, str], str] = {}
        receipts: list[SourceReceipt] = []
        for ref in refs:
            if (one := opened.get(ref)) is None:
                continue
            receipts.append(receipt_of(one, ended, cited.get(ref.source_id, ())))
            for place, text in passages(one).items():
                words[ref.source_id, one.version, place] = text
        for row in register.receipts:
            receipts.append(_seen(row, ended))
            place = row.places[0][0]
            if (said := register.passages.texts.get((row.key, place))) is not None:
                words[row.source_id, row.version, place] = said
        gone = {ref.lane: [r.source_id for r in refs if r.lane == ref.lane and r not in opened]
                for ref in refs}  # fmt: skip
        if changed := [r.source_id for r in frozen if r.lane == CONTROLS
                       and items.get(r) != frozen[r]]:  # fmt: skip
            gone[CONTROLS] = changed
        window = Window(None, plan.cutoff)
        listings = tuple(
            Enumeration(
                lane=lane,
                scope_id=SCOPE,
                descriptor=said,
                sources=tuple(sorted(one.key for one in receipts if one.lane == lane)),
                terminal=not gone.get(lane),
                unavailable=tuple(gone.get(lane, ())),
                observed_at=ended,
                window=window,
            )
            for lane, said in sorted(descriptors.items())
        )
        evidence = Evidence(plan.chain[0], tuple(receipts), listings)
        rows: list[Record] = [("evidence", "found", evidence_bytes(evidence))]
        rows += self._texts(plan, reports, document, synthesis, evidence, words, began, ended)
        # Last: whoever finds what was read of a cell finds everything else, too.
        attempts = {report["lane"]: report["attempt_id"] for report in reports}
        for cell in sorted(plan.cells()):
            listing = evidence.listing(cell.lane, SCOPE)
            if cell.lane not in attempts or listing is None:
                continue
            found = [one for one in receipts if one.lane == cell.lane]
            body = _bytes(
                {
                    "schema": CAPTURE,
                    "request_sha256": plan.chain[0],
                    "request_id": plan.request["request_id"],
                    "attempt_id": attempts[cell.lane],
                    **cell._asdict(),
                    "reader": self.name,
                    "read_from": None,
                    "all_dates": True,
                    "read_end": plan.cutoff.isoformat(),
                    "started_at": began.isoformat(),
                    "finished_at": ended.isoformat(),
                    "terminal": listing.terminal,
                    "descriptor": listing.descriptor,
                    "unavailable": list(listing.unavailable),
                    "partitions": [
                        {"name": "all", "count": len(found), "terminal": listing.terminal}
                    ],
                    "sources": [
                        {
                            "source_id": one.source_id,
                            "version": one.version,
                            "sha256": one.content_sha256,
                            "bytes": one.size,
                            "available_at": one.available_at.isoformat(),
                            "places": [list(place) for place in one.places],
                        }
                        for one in found
                    ],
                }
            )
            rows.append(("capture", hashlib.sha256(body).hexdigest(), body))
        self.store(plan.request["request_id"], rows)

    def finish(self, plan: Plan, returned_sha256: str, worker: Worker) -> str:
        """Once for a return. A brief that does not come to be is told by the hand-over."""
        read, at = worker.to_read(), self.clock().isoformat()
        rows: list[Record] = []
        if read is not None and _by_comparison(read):
            body = _bytes({"schema": READING, "brief": dict(read.subject), "verdict": "stands",
                           "reader": self.name, "started_at": at, "finished_at": at})  # fmt: skip
            rows.append(("judgement", hashlib.sha256(body).hexdigest(), body))
        rows.append(("finished", returned_sha256, b"{}"))
        self.store(plan.request["request_id"], rows)
        return "read" if len(rows) > 1 else "nothing_to_read"

    def _texts(
        self,
        plan: Plan,
        reports: Sequence[Mapping[str, Any]],
        document: Mapping[str, Any] | None,
        synthesis: Mapping[str, Any],
        evidence: Evidence,
        words: Mapping[tuple[str, str, str], str],
        began: datetime,
        ended: datetime,
    ) -> Iterable[Record]:
        there = {
            (one.source_id, one.version, place): sha
            for one in evidence.receipts
            for place, sha in one.places
        }
        made: dict[tuple[str, str], bytes] = {}

        def stands(kind: str, text: str, places: Iterable[tuple[str, str, str]] = ()) -> None:
            body = {
                "schema": JUDGEMENT,
                "request_sha256": plan.chain[0],
                "scope_id": SCOPE,
                "kind": kind,
                "text_sha256": text_sha256(text),
                "verdict": "stands",
                "sources": [
                    {"source_id": source, "version": version, "locator": place,
                     "passage_sha256": there[source, version, place]}
                    for source, version, place in sorted(set(places))
                ],
                "reader": self.name,
                "started_at": began.isoformat(),
                "finished_at": ended.isoformat(),
            }  # fmt: skip
            made[kind, text] = _bytes(body)

        standing: dict[str, list[tuple[str, str, str]]] = {}
        # Researchers can say the same of different places. One record then names them all.
        said: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        for report in reports:
            sources = {row["source_ref_id"]: row for row in report["sources"]}
            for claim in report["claims"]:
                rows = [sources.get(ref) for ref in claim["source_ref_ids"]]
                places = [(row["record_id"], row["version"], row["locator"]) for row in rows if row]
                if (
                    rows
                    and len(places) == len(rows)
                    and all(one in there and one in words for one in places)
                ):
                    text = claim["assertion"]
                    found = all(stands_in(text, words[one]) for one in places)
                    kind = "claim" if found else "unconfirmed"
                    said.setdefault((kind, text), set()).update(places)
                    stands(kind, text, said[kind, text])
                    standing[claim["claim_id"]] = places
        # The last one counts for the same words: those of the brief itself.
        for text, claim_ids, items in _conclusions(reports, synthesis, document):
            if text and (claim_ids or items) and all(one in standing for one in claim_ids):
                stands("conclusion", text, [p for one in claim_ids for p in standing[one]])
        self._of_the_request(plan, words, there, stands)
        return [("judgement", hashlib.sha256(body).hexdigest(), body) for body in made.values()]

    @staticmethod
    def _of_the_request(
        plan: Plan,
        words: Mapping[tuple[str, str, str], str],
        there: Mapping[tuple[str, str, str], str],
        stands: Callable[..., None],
    ) -> None:
        """The title of the Meeting, and each topic, if the rule makes exactly this of it."""
        stands("unknown", NOT_ASSESSED)
        meeting = plan.request["binding"]["occurrence_id"]
        spots = [key for key in words if key[0] == meeting]
        lines = [words[key] for key in spots]
        items = {text: spots[n] for n, text in agenda(lines, len(lines))}
        if spots and spots[0] in there:
            stands("invitation", lines[0], [spots[0]])
        for topic in plan.topics:
            title = topic["title"]
            if topic["decision_question"] != question_of(title):
                continue
            if title in STANDING:
                stands("title", title)
            elif title in items and items[title] in there:
                stands("invitation", title, [items[title]])
            else:
                continue
            stands("question", topic["decision_question"])


def _conclusions(
    reports: Sequence[Mapping[str, Any]],
    synthesis: Mapping[str, Any],
    document: Mapping[str, Any] | None,
) -> Iterable[tuple[str, Sequence[str], Sequence[str]]]:
    """What the client says in its own words, the claims that it rests on, and the items."""
    for report in reports:
        for claim in report["claims"]:
            yield claim["implication"] or "", [claim["claim_id"]], ()
    for result in synthesis["topic_results"]:
        yield result["decision_context"] or "", result["claim_ids"], ()
    said = document or {}
    for section in (*said.get("sections", ()), *said.get("key_topics", ())):
        for part in section["parts"]:
            if part.get("kind") == "conclusion":
                yield part["text"], part["claim_ids"], part["item_ids"]


def _cited(
    reports: Sequence[Mapping[str, Any]], document: Mapping[str, Any] | None
) -> dict[str, set[str]]:
    """The places by source that anybody speaks of, whether they exist or not."""
    found: dict[str, set[str]] = {}
    for report in reports:
        for row in report["sources"]:
            found.setdefault(str(row["record_id"]), set()).add(str(row["locator"]))
    said = document or {}
    for section in (*said.get("sections", ()), *said.get("key_topics", ())):
        for part in section["parts"]:
            if "locator" in part:
                found.setdefault(str(part["source_id"]), set()).add(str(part["locator"]))
    return found


def _seen(row: SourceReceipt, at: datetime) -> SourceReceipt:
    return replace(row, observed_at=max(at, row.available_at))


def _by_comparison(read: ToRead) -> bool:
    whole = read.subject["brief_sha256"] == hashlib.sha256(read.body).hexdigest()
    return whole and all(part["kind"] in _KINDS for part in read.bound)


def _bytes(record: Mapping[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, ensure_ascii=False).encode()

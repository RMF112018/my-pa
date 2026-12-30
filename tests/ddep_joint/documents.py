"""Invented briefs as documents of bound parts, and the simulated reader who judges their texts.

The reader here is strict and stupid. It passes a claim only when exactly its words stand at the
place that is cited, and an invitation only when its line has them. Of a question, a proposal or a
title it passes what is in `HARMLESS`, which was written before the tests ran. It never passes a
text because a test needs it to pass: a test that wants a mistake of the reader makes it itself.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from my_pa.application.brief_document import DOCUMENT, JUDGEMENT, READING, text_sha256
from my_pa.application.joint_research import Evidence, Plan
from my_pa.application.research_admission import Kept
from tests.ddep_joint.packets import MINUTE, iso

READER = "simulated-reader"

ASK = "Ask how the crew gets in when the gate is shut."
HARMLESS: frozenset[tuple[str, str]] = frozenset(
    {
        ("title", "Open points of the series"),
        ("title", "Anything else that matters"),
        ("question", ASK),
        ("question", "Is the hinge there?"),
        ("question", "Which points of the last Meeting are still open?"),
        ("question", "What does this Meeting have to settle: Fern Hall access?"),
        ("question",
         "What does the owner have to know, decide or ask about this: agree the gate date?"),
        ("question",
         "Which commitments, decisions and questions of earlier Meetings are still open?"),
        ("question",
         "Which other facts, changes, conflicts or risks in the sources matter here?"),
        ("proposal", "Settle the gate date first."),
        ("proposal", "the gate"),
        ("unknown", "Who opens the gate."),
    }
)  # fmt: skip


def part(kind: str, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"kind": kind, **more}


CLAIM = part("claim", claim_id="C1")
FIRST_ITEM = part("item", item_id="ACC-001", fields=["asks", "owner", "status", "due", "source"])
SECOND_ITEM = part("item", item_id="ACC-002", fields=["asks", "owner", "status", "due"])


def plain(*more: Mapping[str, Any]) -> bytes:
    """T1 with the one claim, T2 and T3 with words that claim nothing; `more` goes to T3."""
    return json.dumps(
        {
            "schema": DOCUMENT, "layout": "plain",
            "sections": [
                {"topic_id": "T1", "parts": [CLAIM]},
                {"topic_id": "T2", "parts": [
                    part("question", text="Which points of the last Meeting are still open?")]},
                {"topic_id": "T3", "parts": [
                    part("proposal", text="Settle the gate date first."), *more]},
            ],
        }
    ).encode()  # fmt: skip


def coded(*more: Mapping[str, Any], front: Sequence[Mapping[str, Any]] = ()) -> bytes:
    """The same with layout codes: page 1, a table of the open items, and their count."""
    return json.dumps(
        {
            "schema": DOCUMENT, "layout": "coded",
            "key_topics": [
                {"topic_id": "T1", "parts": [part("proposal", text="Settle the gate date first.")]},
                {"topic_id": "T2", "parts": [part("count", of="open"), *front]},
                {"topic_id": "T3", "parts": [part("question", text=ASK)]},
            ],
            "sections": [
                {"topic_id": "T1", "parts": [CLAIM]},
                {"topic_id": "T2", "heading": "Open items", "parts": [part("table")]},
                {"topic_id": "T3", "parts": [part("question", text=ASK), *more]},
            ],
        }
    ).encode()  # fmt: skip


@dataclass
class Reader:
    """What the simulated reader keeps for one request."""

    plan: Plan
    evidence: Evidence
    #: Texts of packets: ("id@version", place) to the words there.
    words: Mapping[tuple[str, str], str]
    kept: list[Kept] = field(default_factory=list)

    def judge(
        self, kind: str, text: str, places: Iterable[tuple[str, str, str]] = (), *,
        verdict: str = "stands", by: str = READER, minutes: float = 2, **change: Any,  # noqa: ANN401
    ) -> None:  # fmt: skip
        at: datetime = self.plan.cutoff + MINUTE
        done = self.plan.cutoff + minutes * MINUTE
        rows = []
        for source_id, version, locator in places:
            found = next(
                one for one in self.evidence.receipts
                if (one.source_id, one.version) == (source_id, version)
            )  # fmt: skip
            rows.append(
                {"source_id": source_id, "version": version, "locator": locator,
                 "passage_sha256": dict(found.places)[locator]}
            )  # fmt: skip
        body = {
            "schema": JUDGEMENT, "request_sha256": self.plan.chain[0],
            "scope_id": min(self.plan.scopes), "kind": kind, "text_sha256": text_sha256(text),
            "verdict": verdict, "sources": rows, "reader": by, "started_at": iso(at),
            "finished_at": iso(done), **change,
        }  # fmt: skip
        self.kept.append(Kept(json.dumps(body, sort_keys=True).encode(), by, done))

    def judge_whole(
        self, subject: Mapping[str, object], at: datetime, *, verdict: str = "stands",
        by: str = READER, **change: Any,  # noqa: ANN401
    ) -> Kept:  # fmt: skip
        """The finished brief, as this reader was given it (`PrepHandover.to_read`)."""
        body = {
            "schema": READING, "brief": dict(subject), "verdict": verdict, "reader": by,
            "started_at": iso(at), "finished_at": iso(at), **change,
        }  # fmt: skip
        self.kept.append(Kept(json.dumps(body, sort_keys=True).encode(), by, at))
        return self.kept[-1]

    def read(self, reports: Sequence[Mapping[str, Any]], texts: Iterable[tuple[str, str]]) -> None:
        """Every text that was handed to it, each judged by the rule above."""
        for report in reports:
            rows = {row["source_ref_id"]: row for row in report["sources"]}
            for claim in report["claims"]:
                places = [
                    (rows[ref]["record_id"], rows[ref]["version"], rows[ref]["locator"])
                    for ref in claim["source_ref_ids"]
                ]
                if places and all(
                    self.words.get((f"{one}@{version}", at)) == claim["assertion"]
                    for one, version, at in places
                ):
                    self.judge("claim", claim["assertion"], places)
        for kind, text in dict.fromkeys(texts):
            if (kind, text) in HARMLESS:
                self.judge(kind, text)
            if kind != "title":
                continue
            for (key, at), words in self.words.items():
                name, _, version = key.partition("@")
                if text in words and name == "fern-invite":
                    self.judge("invitation", text, [(name, version, at)])


def texts_of(plan: Plan, document: bytes | None) -> list[tuple[str, str]]:
    """Every free text of a plan and a document, with what it is said to be."""
    found = [("title", topic["title"]) for topic in plan.topics]
    found += [("question", topic["decision_question"]) for topic in plan.topics]
    found += [("proposal", "the gate"), ("question", "Is the hinge there?")]
    if document is None:
        return found
    said = json.loads(document)
    for section in (*said["sections"], *said.get("key_topics", ())):
        found += [
            ("title" if one["kind"] == "invitation" else one["kind"], one["text"])
            for one in section["parts"]
            if one["kind"] in ("question", "proposal", "unknown", "invitation")
        ]
    return found

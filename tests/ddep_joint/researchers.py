"""MPI-DDEP 08: stand-ins for the researchers and the synthesizer, who know only the folder.

They read `REQUEST.json` and the reading files, copy what they are given, and say sentences that a
test names. Nothing here opens a database or a source, and none of it is research.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from my_pa.application.brief_document import DOCUMENT
from my_pa.application.joint_research import digest, stored
from my_pa.application.meeting_research_exchange import BRIEF_SCHEMA
from my_pa.application.reading_list import SUGGESTION_SCHEMA
from my_pa.application.research_request import NOT_ASSESSED
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    REQUEST,
    SYNTHESIS,
    Role,
    lane,
    suggest,
    taken,
)
from tests.ddep_joint.packets import iso
from tests.ddep_joint.returns import METHOD, shape_faults

#: The topic's title, and the sentences to say of it: the lane, the words, and what they stand in.
type Say = Mapping[str, Sequence[tuple[str, str, str]]]


@dataclass
class Team:
    folder: Path
    now: datetime

    def __post_init__(self) -> None:
        self.given = json.loads((self.folder / REQUEST).read_text())
        self.request = self.given["request"]
        if faults := shape_faults(self.request):
            raise ValueError(faults)
        self.reading = {
            name: json.loads((self.folder / one["file"]).read_text())
            for name, one in self.given["reading"].items()
        }

    @property
    def base(self) -> dict[str, object]:
        """The mark is the request's own: a researcher only copies it."""
        return {"schema": "shared-research-v1", "synthetic": self.request["synthetic"]}

    def titles(self) -> list[str]:
        return [topic["title"] for topic in self.request["topics"]]

    def suggest(self, role: str, *ids: tuple[str, str]) -> None:
        rows = [{"family": family, "source_id": one} for family, one in ids]
        body = {"schema": SUGGESTION_SCHEMA, "sources": rows}
        (self.folder / suggest(Role(role))).write_text(json.dumps(body))

    def work(
        self, say: Say, kind: str = "initial", parts: Sequence[Any] = (),
        means: Mapping[str, str] | None = None,
    ) -> None:  # fmt: skip
        """All lanes and the synthesis. `parts` go to the last section of the brief; `means`: what
        the synthesizer says of a topic in its own words."""
        cutoff, at = self.request["deadlines"]["cutoff_at"], iso(self.now)
        topics = {topic["title"]: topic["topic_id"] for topic in self.request["topics"]}
        claims: dict[str, list[dict[str, Any]]] = {name: [] for name in self.given["roles"]}
        reports = []
        for title, sentences in say.items():
            for name, words, stands_in in sentences:
                claims[name].append(self._claim(topics[title], name, words, stands_in, cutoff))
        for name in self.given["roles"]:
            report = self._report(name, claims[name], cutoff, at)
            (self.folder / taken(Role(name), 1)).write_text("{}")
            (self.folder / lane(Role(name))).write_bytes(stored(report))
            reports.append(report)
        said = [{**claim, "lane": name} for name, rows in claims.items() for claim in rows]
        synthesis = self._synthesis(said, reports, cutoff, at, kind)
        for title, words in (means or {}).items():
            (result,) = [
                one for one in synthesis["topic_results"] if one["topic_id"] == topics[title]
            ]
            result["decision_context"] = words
        faults = [why for one in (*reports, synthesis) for why in shape_faults(one)]
        if faults:
            raise ValueError(faults)
        (self.folder / SYNTHESIS).write_bytes(stored(synthesis))
        sections = [
            {
                "topic_id": topic,
                "parts": [
                    {"kind": "claim", "claim_id": one["claim_id"]}
                    for one in said
                    if one["topic_id"] == topic
                ],
            }
            for topic in topics.values()
        ]
        sections[-1]["parts"] += list(parts)
        document: dict[str, Any] | None = {
            "schema": DOCUMENT, "layout": "plain", "sections": sections,
        }  # fmt: skip
        if kind == "verified_no_change":
            document = None
        brief = {"schema": BRIEF_SCHEMA, "document": document, "set_aside": {}}
        (self.folder / BRIEF).write_bytes(stored(brief))

    def _claim(
        self, topic: str, name: str, words: str, stands_in: str, cutoff: str
    ) -> dict[str, Any]:
        (source, place) = next(
            (one, place)
            for one in self.reading[name]["sources"]
            for place, text in one["passages"]
            if stands_in in text
        )
        self._n = getattr(self, "_n", 0) + 1
        return {
            "claim_id": f"C{self._n}", "topic_id": topic, "assertion": words,
            "classification": "confirmed_primary",
            "source_ref_ids": [self._ref(source["row"], place)], "contrary_source_ref_ids": [],
            "authority_basis": "the source", "chronology": "-", "as_of": cutoff, "owner": None,
            "owner_basis": None, "due_at": None, "date_class": "not_applicable",
            "numeric_basis": None, "material": True, "implication": NOT_ASSESSED,
            "limitations": [], "next_question": None,
        }  # fmt: skip

    @staticmethod
    def _ref(row: Mapping[str, Any], place: str) -> str:
        return f"{row['record_id']}@{row['version']}#{place}"

    def _report(
        self, name: str, claims: Sequence[Mapping[str, Any]], cutoff: str, at: str
    ) -> dict[str, Any]:
        reading = self.reading[name]
        used = {ref for claim in claims for ref in claim["source_ref_ids"]}
        sources = []
        for one in reading["sources"]:
            first = one["passages"][0][0]
            for place, _ in one["passages"]:
                ref = self._ref(one["row"], place)
                if place == first or ref in used:
                    sources.append(
                        {**one["row"], "source_ref_id": ref, "locator": place,
                         "citation": f"{one['title']}, {place}", "observed_at": at,
                         "verification_class": "original_read", "authority_basis": "not stated"}
                    )  # fmt: skip
        coverage = [
            {
                "topic_id": topic["topic_id"], "scope_id": reading["scope_id"],
                "query_or_read_descriptor": reading["descriptor"], "coverage_start_at": None,
                "coverage_end_at": cutoff, "checked_at": at, "terminal_complete": True,
                "controlling_source_currentness": "verified",
                "candidate_count": len(reading["sources"]), "read_count": len(reading["sources"]),
                "source_ref_ids": [one["source_ref_id"] for one in sources], "gaps": [],
                "disposition": "complete", "not_applicable_reason": None,
            }
            for topic in self.request["topics"]
        ]  # fmt: skip
        return {
            **self.base, "kind": "lane_report", "link": self.given["link"], "lane": name,
            "attempt_id": self.given["attempt_ids"][name][0], "phase": "final",
            "probe_pin": None, "cutoff_at": cutoff, "started_at": at, "finished_at": at,
            "cutoff_confirmed_at": at, "disposition": "complete", "coverage": coverage,
            "sources": sources, "claims": list(claims), "discoveries": [], "limitations": [],
            "method_version": METHOD,
        }  # fmt: skip

    def _synthesis(
        self, claims: Sequence[Mapping[str, Any]], reports: Sequence[Mapping[str, Any]],
        cutoff: str, at: str, kind: str,
    ) -> dict[str, Any]:  # fmt: skip
        def pin(record: Mapping[str, Any], name: str) -> dict[str, Any]:
            sha = digest(record)
            path = f"{self.given['exchange_id']}/{name}"
            return {"workspace_id": "mcp", "path": path, "version": f"sha256:{sha}",
                    "sha256": sha, "bytes": len(stored(record))}  # fmt: skip

        citations = {
            source["source_ref_id"]: source["citation"]
            for report in reports
            for source in report["sources"]
        }
        words = {"decision_context": NOT_ASSESSED, "chronology": "-", "changes": "-",
                 "conflicts": [], "options": [], "questions": [], "ownership_and_dates": "-",
                 "implications": "-"}  # fmt: skip
        results = []
        for topic in self.request["topics"]:
            mine = [one for one in claims if one["topic_id"] == topic["topic_id"]]
            results.append(
                {
                    **words, "topic_id": topic["topic_id"], "disposition": "complete",
                    "claim_ids": [one["claim_id"] for one in mine], "gaps": [],
                    "citation_crosswalk": [
                        {"claim_id": one["claim_id"], "source_ref_ids": one["source_ref_ids"],
                         "readable_citations": [citations[ref] for ref in one["source_ref_ids"]]}
                        for one in mine
                    ],
                }
            )  # fmt: skip
        manifest = {"reports": [digest(one) for one in reports],
                    "claims": sorted(one["claim_id"] for one in claims)}  # fmt: skip
        return {
            **self.base, "kind": "synthesis", "link": self.given["link"], "synthesis_revision": 1,
            "cutoff_at": cutoff, "cutoff_confirmed_at": at, "finished_at": at,
            "disposition": "qualified", "result_kind": kind,
            "final_lane_receipts": [
                {"lane": one["lane"], "report_pin": pin(one, lane(Role(one["lane"]))),
                 "disposition": "complete",
                 "covered_topic_ids": sorted({row["topic_id"] for row in one["coverage"]}),
                 "cutoff_confirmed_at": at}
                for one in reports
            ],
            "probe_and_response_pins": [], "topic_results": results,
            "source_and_claim_manifest": pin(manifest, "manifest"), "new_topic_dispositions": [],
            "material_change_basis": None if kind == "initial" else "each source read again",
            "prior_binding": self.request["binding"]["prior_prep"], "limitations": [],
            "producer_eligible": True, "method_version": METHOD,
        }  # fmt: skip

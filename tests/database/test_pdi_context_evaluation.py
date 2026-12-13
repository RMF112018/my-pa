"""WP-PDI-6 evaluation: three synthetic prep use cases, scored against independent expectations.

The `database` tier, on a disposable head-migrated clone. One SYNTHETIC
project holds documents for three meeting-prep use cases: design coordination
(a mockup), procurement and financial review (switchgear and bid leveling),
and a permit and constraint discussion (fire marshal comments). The expected
evidence of each case is written down here from the fixture definitions alone
(which file, which locator, read or metadata only), never derived from an
answer. Each case runs the same gathering the prep planner runs (the guarded
`project_documents.*` reads, lexical: no model is called) and reports:

* **captured**: passages served as `source_passage_as_captured` (read text);
* **derived**: relation and family candidates (never approvals), after one
  real WP-PDI-5 relation pass;
* **unknown**: documents served as metadata only (content not read) plus
  expected evidence the answer did not contain;

with recall and precision against the expectation, the gathering latency
(median of five warm runs, `time.perf_counter`) and the prep token cost
(excerpt characters / 4, and the whole plan section's canonical JSON / 4).
Thresholds are deliberately loose (this is synthetic data on a laptop); the
numbers are printed for the handoff. No model, no network.
"""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import Engine

from my_pa.application.meeting_prep import documents_section
from my_pa.application.project_document_context import (
    ContextQuery,
    PdiAccess,
    gather_project_evidence,
)
from my_pa.application.project_document_reads import ProjectDocumentReads
from my_pa.application.project_document_relations import (
    ProjectDocumentRelationPass,
    RelationSettings,
)
from my_pa.domain.meeting.prep_plan import Topic, TopicKind, topic_id
from my_pa.domain.project_documents.context_evidence import CHARS_PER_TOKEN, EvidenceBudget
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from tests.database.test_project_document_reads import ALL, CONTENT, ENRICHMENT, INDEX, NOW
from tests.database.test_project_documents import (
    PRINCIPAL,
    Scene,
    _Clock,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import Enrichment, Item, SyntheticProject, two_libraries

pytestmark = pytest.mark.database

EVERY: Final = PdiAccess(search=True, content=True, related=True, family=True, changes=True)

TEAM: Final = (
    Item("D-1", "Team/Design/Mockup Review Minutes.pdf", "etag-d1"),
    Item("D-2", "Team/Design/Mockup Photos.zip", "etag-d2"),
    Item("D-3", "Team/Design/Lobby Finish Schedule.pdf", "etag-d3"),
    Item("F-1", "Team/Bids/Electrical Bid Leveling.pdf", "etag-f1"),
    Item("F-2", "Team/Bids/Bid Leveling Summary.xlsx", "etag-f2"),
    Item("F-3", "Team/Procurement/Switchgear Release Log.pdf", "etag-f3"),
    Item("C-1", "Team/Permits/Building Permit Comments.pdf", "etag-c1"),
    Item("C-2", "Team/Permits/Permit Application.pdf", "etag-c2"),
    Item("N-1", "Team/General/Parking Plan.pdf", "etag-n1"),
)
ENRICHED: Final = {"Team": (Enrichment("F-1", "etag-f1", doc_type="Bid Leveling"),)}
TEXT: Final = {
    "D-1": (
        ("page:1", "Mockup panel A accepted for color; sealant joint width to be revised."),
        ("page:2", "Mockup window flashing detail requires a second review."),
    ),
    "D-3": (("page:1", "Lobby finish schedule lists stone and wood veneer."),),
    "F-1": (
        ("page:1", "Electrical bid leveling: switchgear carried by two of three bidders."),
        ("page:2", "Alternate 2 deducts the generator; financial impact pending review."),
    ),
    "F-3": (("page:1", "Switchgear procurement release required by March; lead time 38 weeks."),),
    "C-1": (
        ("page:1", "Fire marshal comment 4: hydrant flow test required before permit issuance."),
        ("page:2", "Zoning comment 2: the setback constraint is resolved by the variance."),
    ),
    "N-1": (("page:1", "Parking plan for staff vehicles."),),
}


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    topics: tuple[str, ...]
    #: Written from the fixture definitions: (item, locator) read, or (item, None) metadata only.
    expected: frozenset[tuple[str, str | None]]


CASES: Final = (
    Case(
        "design_coordination_mockup",
        ("mockup",),
        frozenset({("D-1", "page:1"), ("D-1", "page:2"), ("D-2", None)}),
    ),
    Case(
        "procurement_financial_review",
        ("switchgear procurement", "bid leveling"),
        frozenset({("F-1", "page:1"), ("F-3", "page:1"), ("F-2", None)}),
    ),
    Case(
        "permit_constraint_discussion",
        ("permit", "hydrant flow"),
        frozenset({("C-1", "page:1"), ("C-2", None)}),
    ),
)


@pytest.fixture
def scene(migrated_engine: Engine, tmp_path: Path) -> Iterator[Scene]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = SyntheticProject(workspace, _project(migrated_engine))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    yield Scene(
        migrated_engine,
        workspace,
        project,
        clock,
        store,
        _service(migrated_engine, store, clock),  # type: ignore[arg-type]
    )


def _ready(scene: Scene) -> None:
    observed = "2026-12-01T00:00:00Z"
    idx = scene.project.index(two_libraries(TEAM), observed=observed)
    enr = scene.project.enrichment(ENRICHED, dependency=idx, observed=observed)
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    etags = {item.item_id: item.etag for item in TEAM}
    objects = [
        scene.project.content_object("Team", item, etags[item], passages)
        for item, passages in TEXT.items()
    ]
    scene.project.point(
        CONTENT, scene.project.content([o.upsert() for o in objects], objects, index=idx)
    )
    scene.register(enable=ALL)
    report = scene.settle()
    assert report["index_admitted"] == 1 and report["content_admitted"] == 1, report

    @contextmanager
    def session() -> Iterator[SqlProjectDocumentRelations]:
        with scene.engine.begin() as connection:
            yield SqlProjectDocumentRelations(connection)

    ProjectDocumentRelationPass(
        session=session, settings=RelationSettings(enabled=True), clock=lambda: NOW
    ).run(PRINCIPAL)


def _topics(case: Case) -> tuple[Topic, ...]:
    return tuple(
        Topic(topic_id(TopicKind.REFINE_TERM, text), TopicKind.REFINE_TERM, text, None)
        for text in case.topics
    )


def _gather(scene: Scene, case: Case) -> dict[str, object]:
    with scene.engine.begin() as connection:
        repository = SqlProjectDocumentRelations(connection)
        reads = ProjectDocumentReads(
            repository,
            principal_id=PRINCIPAL,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            relations=repository,
        )
        return dict(
            gather_project_evidence(
                lambda _key, _text: reads,
                project_id=scene.project_id,
                queries=tuple(ContextQuery(t.topic_id, t.text) for t in _topics(case)),
                access=EVERY,
                budget=EvidenceBudget(),
                changes=True,
            )
        )


def _served(answer: dict[str, object]) -> set[tuple[str, str | None]]:
    served: set[tuple[str, str | None]] = set()
    for entry in answer["evidence"]:  # type: ignore[attr-defined]
        ref = entry["ref"]
        served.add((ref["item_id"], ref["locator"] if entry["content"] == "read_passage" else None))
    return served


def test_three_prep_use_cases_against_independent_expectations(scene: Scene) -> None:
    _ready(scene)
    report: dict[str, object] = {}
    for case in CASES:
        answer = _gather(scene, case)
        timings = []
        for _ in range(5):
            started = time.perf_counter()
            _gather(scene, case)
            timings.append((time.perf_counter() - started) * 1000)
        served = _served(answer)
        hits = served & case.expected
        relations = answer["relations"]
        derived = len(relations["alternates"]) + len(relations["record_links"])  # type: ignore[index]
        captured = sum(1 for _item, locator in served if locator is not None)
        metadata_only = sum(1 for _item, locator in served if locator is None)
        missed = len(case.expected - served)
        section = documents_section(
            answer, topics=_topics(case), project_id=scene.project_id, latest=None
        )
        section_chars = len(json.dumps(section, sort_keys=True, separators=(",", ":")))
        counts = answer["counts"]
        report[case.name] = {
            "expected": len(case.expected),
            "served": len(served),
            "recall": round(len(hits) / len(case.expected), 3),
            "precision": round(len(hits) / len(served), 3) if served else None,
            "captured": captured,
            "derived": derived,
            "unknown": {"metadata_only": metadata_only, "expected_missed": missed},
            "latency_ms_median": round(statistics.median(timings), 2),
            "excerpt_tokens": counts["estimated_tokens"],  # type: ignore[index]
            "plan_section_tokens": -(-section_chars // CHARS_PER_TOKEN),
        }
        # Loose floors: every expected passage is found; nothing unrelated dominates.
        expected_passages = {pair for pair in case.expected if pair[1] is not None}
        assert expected_passages <= served, case.name
        assert ("N-1", "page:1") not in served and ("N-1", None) not in served, case.name
        assert all(
            entry["current_eligibility"] == "current_exact_version"
            for entry in answer["evidence"]  # type: ignore[attr-defined]
        )
        assert statistics.median(timings) < 2000, case.name
    print("PDI6_EVALUATION " + json.dumps(report, sort_keys=True))

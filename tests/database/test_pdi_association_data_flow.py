"""WP-PDI-14 corrective cycle 1 (F6): the association data-flow contract.

The architecture guard (`tests/architecture/test_pdi_association_policy_point.py`)
proves every PDI serving path *reaches* the policy; it cannot prove the
policy's answer is what is served (a read that screens and then serves the
unscreened list stays green there). This test is the data-flow half: one
synthetic corpus with one `unrelated` document (P-2) and one
`external_reference` document (P-1), and every PDI read surface called on it:

* search, content_search (lexical, hybrid fallback, semantic, hybrid);
* read (current, history, variants, passages) of every document;
* family (by item and by id) and related, changes (events and counts),
  status and coverage;
* gather_project_evidence (context and meeting prep), semantic_passage_answer
  (`knowledge.semantic_search`'s kind), check_current_version and the meeting
  prep documents section.

Every answer is serialized whole: the unrelated document's item id, eTags,
name, path, URL and captured text appear nowhere (rows, aggregates,
citations, URLs, names, counts), and the external document is never subject
evidence and never controlling. Everything here is SYNTHETIC.
"""

from __future__ import annotations

import json
import re
from typing import Any, Final

import pytest

from my_pa.application.errors import NotFoundError
from my_pa.application.meeting_prep import documents_section
from my_pa.application.project_document_context import (
    check_current_version,
    semantic_passage_answer,
)
from my_pa.application.project_document_reads import (
    ChangesRequest,
    ContentSearchRequest,
    CoverageRequest,
    FamilyRequest,
    ProjectDocumentReads,
    ReadRequest,
    RelatedRequest,
    SearchRequest,
    StatusRequest,
)
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from tests.database.test_project_document_associations import (
    NOW,
    A,
    U,
    _call,
    _decide,
    _gather,
    _reads,
)
from tests.database.test_project_document_reads import (
    CONTENT,
    E1_PASSAGES,
    ENRICHED,
    ENRICHMENT,
    INDEX,
    SHARED_ITEMS,
    SITE,
    TEAM,
    TEAM_ITEMS,
)
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_relations import D1_TEXT, P1_TEXT, _pass
from tests.database.test_project_document_semantic import (
    ConceptModel,
    _semantics,
    semantic_index,
)
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Item, two_libraries

pytestmark = pytest.mark.database

#: The unrelated document: a second E-101 family member with its own text.
P2: Final = Item("P-2", "Team/Electrical/Panel Schedule E-101 alternate.pdf", "etag-p2")
P2_TEXT: Final = (
    ("page:1", "Sheet E-101 alternate generator tie-in: switchgear power circuits, panel conduit."),
)
P2_LATER: Final = Item("P-2", "Team/Electrical/Panel Schedule E-101 alternate.pdf", "etag-p2b")
#: What would disclose P-2 anywhere in a serialized answer.
FORBIDDEN: Final = (
    '"P-2"',
    "etag-p2",
    "E-101 alternate",
    "generator tie-in",
)
_P2_URL: Final = re.compile(re.escape(f"{SITE}/P-2") + r"(?![\w-])")


def _corpus(scene: Scene) -> None:
    project = scene.project
    observed = "2026-12-01T00:00:00Z"
    idx = project.index(two_libraries((*TEAM_ITEMS, P2), SHARED_ITEMS), observed=observed)
    project.point(INDEX, idx)
    project.point(ENRICHMENT, project.enrichment(ENRICHED, dependency=idx, observed=observed))
    objects = [
        project.content_object("Team", "E-1", "etag-e1", E1_PASSAGES),
        project.content_object("Team", "P-1", "etag-p1", P1_TEXT),
        project.content_object("Team", "P-2", "etag-p2", P2_TEXT),
        project.content_object("Team", "D-1", "etag-d1", D1_TEXT),
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    scene.register(enable=(INDEX, ENRICHMENT, CONTENT))
    assert scene.settle()["index_admitted"] == 1
    _pass(scene.engine).run(PRINCIPAL)


def _advance(scene: Scene) -> None:
    """A second admission in which E-1 (served) and P-2 (unrelated) both changed."""
    e1 = Item("E-1", "Team/Bids/Electrical bid leveling.pdf", "etag-e1b")
    team = tuple(e1 if item.item_id == "E-1" else item for item in TEAM_ITEMS)
    newer = scene.project.index(
        two_libraries((*team, P2_LATER), SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    assert scene.settle()["index_admitted"] == 1


def _leaks(answer: object) -> list[str]:
    served = json.dumps(answer, default=str)
    found = [token for token in FORBIDDEN if token in served]
    if _P2_URL.search(served):
        found.append("p2_url")
    return found


def _documents(answer: object) -> list[dict[str, Any]]:
    """Every served document block that carries an association."""
    found: list[dict[str, Any]] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("association"), dict) and "item_id" in value:
                found.append(value)
            for entry in value.values():
                walk(entry)
        elif isinstance(value, list):
            for entry in value:
                walk(entry)

    walk(answer)
    return found


def _external_never_controlling(answer: object) -> None:
    for document in _documents(answer):
        association = document["association"]
        assert association.get("association_class") != "unrelated", document
        if document["item_id"] == "P-1":
            assert association["association_class"] == "external_reference"
            assert association["evidence_role"] == "reference"
            assert association["authority"] != "controlling"


def _surfaces(scene: Scene) -> dict[str, object]:
    """Every PDI read surface on the corpus (semantic ones apart)."""
    project = scene.project_id
    answers: dict[str, object] = {}
    for query in ("electrical", "panel schedule", "E-101"):
        answers[f"search:{query}"] = _call(
            scene, "search", SearchRequest.build(project_id=project, query=query)
        )
    for query in ("switchgear", "sheet panel", "generator"):
        for mode in ("lexical", "hybrid"):
            for versions in ("current", "historical"):
                if mode == "hybrid" and versions == "historical":
                    continue
                answers[f"content:{query}:{mode}:{versions}"] = _call(
                    scene,
                    "content_search",
                    ContentSearchRequest.build(
                        project_id=project, query=query, mode=mode, versions=versions
                    ),
                )
    for drive, item in ((TEAM, "E-1"), (TEAM, "P-1"), (TEAM, "D-1")):
        answers[f"read:{item}"] = _call(
            scene,
            "read",
            ReadRequest.build(
                project_id=project,
                drive_id=drive,
                item_id=item,
                include_history=True,
                locators=["page:1", "page:4"],
            ),
        )
        answers[f"related:{item}"] = _call(
            scene, "related", RelatedRequest.build(project_id=project, drive_id=drive, item_id=item)
        )
    family = _call(
        scene,
        "family",
        FamilyRequest.build(project_id=project, drive_id=TEAM, item_id="P-1", include_history=True),
    )
    answers["family:item"] = family
    for summary in family["families"]:
        answers[f"family:{summary['family_id']}"] = _call(
            scene,
            "family",
            FamilyRequest.build(project_id=project, family_id=summary["family_id"]),
        )
    answers["status"] = _call(scene, "status", StatusRequest.build(project_id=project))
    answers["coverage"] = _call(scene, "coverage", CoverageRequest.build(project_id=project))
    gathered = _gather(scene, "switchgear", "panel schedule", "generator", "E-101")
    answers["gather"] = gathered
    answers["prep"] = documents_section(gathered, topics=[], project_id=project, latest=None)
    with _reads(scene) as reads:
        scored, fallback, _ = semantic_passage_answer(
            lambda _key, _text: reads,
            project_id=project,
            query="switchgear generator",
            limit=10,
            vector_available=False,
            time_filtered=False,
        )
        answers["semantic_passage_answer"] = [*scored, *fallback]
        check = check_current_version(
            reads, project_id=project, drive_id=TEAM, item_id="P-1", source_etag="etag-p1"
        )
    answers["check:P-1"] = {
        "current": check.current,
        "citation": check.citation,
        "association_class": check.association_class,
        "evidence_role": check.evidence_role,
    }
    return answers


def test_an_unrelated_document_reaches_no_output_and_external_is_never_controlling(
    scene: Scene,
) -> None:
    _corpus(scene)
    # The corpus serves P-2 everywhere before any decision (so the test can fail).
    baseline = _surfaces(scene)
    assert {name for name, answer in baseline.items() if _leaks(answer)} >= {
        "search:electrical",
        "search:panel schedule",
        "search:E-101",
        "content:switchgear:lexical:current",
        "content:switchgear:hybrid:current",
        "content:generator:lexical:current",
        "content:generator:hybrid:current",
        "family:item",
        "related:D-1",
        "related:P-1",
        "gather",
        "prep",
        "semantic_passage_answer",
    }
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    answers = _surfaces(scene)
    leaked = {name: found for name, answer in answers.items() if (found := _leaks(answer))}
    assert leaked == {}
    for answer in answers.values():
        _external_never_controlling(answer)
    # The external one is served, as reference only, never as subject evidence.
    gathered: Any = answers["gather"]
    assert "P-1" not in {entry["ref"]["item_id"] for entry in gathered["evidence"]}
    assert "P-1" in {entry["ref"]["item_id"] for entry in gathered["reference_evidence"]}
    prep: Any = answers["prep"]
    assert all(entry["ref"]["item_id"] != "P-1" for entry in prep["evidence"])
    assert answers["check:P-1"]["evidence_role"] == "reference"  # type: ignore[index]
    # Aggregates: a family of P-1 alone; coverage names the one withheld file.
    family: Any = answers["family:item"]
    assert [summary["current_members"] for summary in family["families"]] == [1]
    coverage: Any = answers["coverage"]
    team = next(row for row in coverage["libraries"] if row["drive_id"] == TEAM)
    assert team["inventory"]["association_excluded_current_files"] == 1
    assert team["inventory"]["served_current_files"] == team["inventory"]["current_files"] - 1
    # The read of the unrelated document itself is an exclusion, and says nothing.
    excluded = _call(
        scene, "read", ReadRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-2")
    )
    assert excluded["explanation"] == "association_excluded"
    assert [token for token in FORBIDDEN[1:] if token in json.dumps(excluded)] == []
    with pytest.raises(NotFoundError):
        _call(
            scene,
            "related",
            RelatedRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-2"),
        )
    # Related is screened before its limit too (P-1's first relation is to P-2):
    # one row a page, never the hidden endpoint.
    walked: list[str] = []
    cursor = None
    for _ in range(20):
        page = _call(
            scene,
            "related",
            RelatedRequest.build(
                project_id=scene.project_id, drive_id=TEAM, item_id="P-1", limit=1, cursor=cursor
            ),
        )
        assert _leaks(page) == [] and len(page["related"]) <= 1
        # Screened before the limit: a page is never empty while more follows.
        assert page["related"] or page["next_cursor"] is None
        walked += [row["relation_id"] for row in page["related"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    shown: Any = answers["related:P-1"]
    assert walked == [row["relation_id"] for row in shown["related"]] and walked
    # Changes: events and counts over the visible ones only.
    _advance(scene)
    changes = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert _leaks(changes) == []
    assert {event["item_id"] for event in changes["events"]} == {"E-1"}
    assert sum(changes["counts"].values()) == len(changes["events"])
    paged = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id, limit=1))
    assert [event["item_id"] for event in paged["events"]] == ["E-1"]


def _scored(scene: Scene, query: str, mode: str, limit: int) -> dict[str, Any]:
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentRelations(connection),
            principal_id=PRINCIPAL,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            semantic=_semantics(query),
        )
        found: dict[str, Any] = reads.content_search(
            ContentSearchRequest.build(
                project_id=scene.project_id, query=query, mode=mode, limit=limit
            )
        )
    assert found["mode_applied"] == mode
    return found


def test_semantic_and_hybrid_never_score_or_serve_the_unrelated_document(scene: Scene) -> None:
    _corpus(scene)
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"
    queries = ("switchgear power circuits panel conduit", "generator", "sheet panel")
    # Before any decision P-2 tops at least one ranking per mode (so a page of
    # one that is screened after its limit would come back empty).
    for mode in ("semantic", "hybrid"):
        tops = {_scored(scene, query, mode, 1)["hits"][0]["item_id"] for query in queries}
        assert "P-2" in tops, (mode, tops)
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    for query in queries:
        for mode in ("semantic", "hybrid"):
            for limit in (1, 10):
                found = _scored(scene, query, mode, limit)
                assert _leaks(found) == []
                _external_never_controlling(found)
                if limit == 1:
                    assert len(found["hits"]) == 1, (query, mode)

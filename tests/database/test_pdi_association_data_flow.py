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
from pathlib import Path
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
from my_pa.contracts.ports import ProjectDocumentMirrorRepository
from my_pa.domain.project_documents.association import DecidedBy, OtherProject, Scope
from my_pa.domain.project_documents.mirror import BindingStatus, MirrorBinding, MirrorCoverage
from my_pa.domain.project_documents.reads import PassageHit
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
    _second_scene,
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
#: WP-PDI-16 cc1 (F6): a revision family, V-2 the newer revision of V-1. Hidden
#: with P-2 in every way `_hide` knows, V-2 must decide no revision of V-1.
R1: Final = Item("V-1", "Team/Electrical/Riser diagram Rev 1.pdf", "etag-v1")
R1_TEXT: Final = (("page:1", "Riser diagram: the fire alarm riser climbs the north stair."),)
R2: Final = Item("V-2", "Team/Electrical/Riser diagram Rev 2.pdf", "etag-v2")
R2_TEXT: Final = (("page:1", "Riser diagram: the fire alarm riser now climbs the south stair."),)
#: What would disclose V-2 (or a revision basis derived from it).
R2_FORBIDDEN: Final = ('"V-2"', "etag-v2", "Riser diagram Rev 2", "south stair", '"rev 2"')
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
    idx = project.index(two_libraries((*TEAM_ITEMS, P2, R1, R2), SHARED_ITEMS), observed=observed)
    project.point(INDEX, idx)
    project.point(ENRICHMENT, project.enrichment(ENRICHED, dependency=idx, observed=observed))
    objects = [
        project.content_object("Team", "E-1", "etag-e1", E1_PASSAGES),
        project.content_object("Team", "P-1", "etag-p1", P1_TEXT),
        project.content_object("Team", "P-2", "etag-p2", P2_TEXT),
        project.content_object("Team", "D-1", "etag-d1", D1_TEXT),
        project.content_object("Team", "V-1", "etag-v1", R1_TEXT),
        project.content_object("Team", "V-2", "etag-v2", R2_TEXT),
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
        two_libraries((*team, P2_LATER, R1, R2), SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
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


# --- WP-PDI-16 (R1): the same contract for every way a document is hidden ---------------

#: The mirrored copies a registered mirror holds, P-2's at a path naming it.
_MIRRORED: Final = {
    "E-1": ("Mirror/TST/Team/Bids/Electrical bid leveling.pdf", "etag-e1"),
    "P-1": ("Mirror/TST/Team/Electrical/Panel Schedule E-101.pdf", "etag-p1"),
    "P-2": ("Mirror/TST/Team/Electrical/Panel Schedule E-101 alternate.pdf", "etag-p2"),
}


class _RegisteredMirror(ProjectDocumentMirrorRepository):
    """A registered mirror with a verified binding for E-1, P-1 and P-2."""

    def mirror_registered(self, principal_id: str, project_id: str) -> bool:
        return True

    def mirror_binding(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> MirrorBinding | None:
        found = _MIRRORED.get(item_id) if drive_id == TEAM else None
        if found is None:
            return None
        path, etag = found
        return MirrorBinding(
            status=BindingStatus.VERIFIED,
            workspace_id="mcp",
            path=path,
            local_version=f"fv1_{item_id.replace('-', '').lower()}",
            sha256="c" * 64,
            source_etag=etag,
            observed_utc=NOW,
        )

    def mirror_coverage(self, principal_id: str, project_id: str) -> MirrorCoverage | None:
        return MirrorCoverage(
            verified=len(_MIRRORED), unbound=0, conflicting=0, missing=0, last_sync_observed_utc=NOW
        )


def _hide(scene: Scene, how: str, tmp_path: Path) -> None:
    """P-2 and V-2 hidden from the subject project in one of five ways."""
    if how in ("item", "item_mirrored"):
        _decide(scene, "P-2", A.UNRELATED, U.NONE)
        _decide(scene, "V-2", A.UNRELATED, U.NONE)
    elif how == "version":
        # Every version the corpus will hold, each by its own version-scoped record.
        for etag in ("etag-p2", "etag-p2b"):
            _decide(scene, "P-2", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag=etag)
        _decide(scene, "V-2", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-v2")
    elif how == "path_rule":
        for path in (P2.path, R2.path):
            _decide(
                scene,
                None,
                A.UNRELATED,
                U.NONE,
                scope=Scope.PATH_RULE,
                prefix=path,
                decided_by=DecidedBy.RULE,
            )
    elif how == "inherited":
        # Another project of the Principal decides them and names the subject as unrelated.
        other = _second_scene(scene, tmp_path)
        for item in ("P-2", "V-2"):
            _decide(
                other,
                item,
                A.EXTERNAL_REFERENCE,
                U.REFERENCE_ONLY,
                project=other.project_id,
                others=(OtherProject(scene.project_id, A.UNRELATED, U.NONE),),
            )
    elif how == "withheld":
        for item in ("P-2", "V-2"):
            scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, item, "access_revoked")
    else:  # pragma: no cover - parametrization only
        raise AssertionError(how)


def _riser(scene: Scene) -> dict[str, Any]:
    found: dict[str, Any] = _call(
        scene,
        "content_search",
        ContentSearchRequest.build(project_id=scene.project_id, query="riser diagram"),
    )
    return found


@pytest.mark.parametrize("how", ["item_mirrored", "version", "path_rule", "inherited", "withheld"])
def test_every_way_of_hiding_reaches_no_output(
    scene: Scene, tmp_path: Path, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: a registered mirror (mirrored-original resolution of an unrelated item), a
    version-scoped decision, a path rule and an inherited exclusion: every surface,
    every aggregate (coverage, change counts) and every mirror reference."""
    _corpus(scene)
    if how == "item_mirrored":
        from tests.database import test_project_document_associations as associations

        monkeypatch.setattr(associations, "UnregisteredProjectDocumentMirror", _RegisteredMirror)
        baseline = _call(
            scene,
            "read",
            ReadRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-2"),
        )
        # Before any decision the mirror serves P-2's original (so the test can fail).
        assert baseline["original_mirror"]["status"] == "available" and _leaks(baseline)
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"
    # Before any decision V-2 supersedes V-1 (so the revision checks can fail).
    before = {hit["item_id"]: hit for hit in _riser(scene)["hits"]}
    assert before["V-1"]["revision_basis"]["superseded_by"] == "rev 2"
    _hide(scene, how, tmp_path)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    answers = _surfaces(scene)
    answers["content:riser"] = _riser(scene)
    for mode in ("hybrid", "semantic"):
        answers[f"content:riser:{mode}"] = _scored(scene, "riser diagram fire alarm", mode, 10)
    answers["gather:riser"] = _gather(scene, "riser diagram")
    answers["read:P-2"] = _call(
        scene, "read", ReadRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-2")
    )
    leaked = {name: found for name, answer in answers.items() if (found := _leaks(answer))}
    assert leaked == {}, (how, sorted(leaked))
    revealed = {
        name: found
        for name, answer in answers.items()
        if (found := [token for token in R2_FORBIDDEN if token in json.dumps(answer, default=str)])
    }
    assert revealed == {}, (how, revealed)
    # No revision basis derives from the hidden newer revision.
    riser = {hit["item_id"]: hit for hit in answers["content:riser"]["hits"]}  # type: ignore[index]
    assert (riser["V-1"]["revision_state"], riser["V-1"]["revision_basis"]) == ("unknown", None)
    for answer in answers.values():
        _external_never_controlling(answer)
    coverage: Any = answers["coverage"]
    team = next(row for row in coverage["libraries"] if row["drive_id"] == TEAM)
    # A withheld item is no current file at all; the other ways exclude by association.
    excluded = 0 if how == "withheld" else 2
    assert team["inventory"]["association_excluded_current_files"] == excluded, how
    _advance(scene)
    changes = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert _leaks(changes) == [], how
    assert {event["item_id"] for event in changes["events"]} == {"E-1"}, how
    assert sum(changes["counts"].values()) == len(changes["events"]), (how, changes["counts"])


def test_a_hidden_older_version_is_never_the_before_block_of_a_change(scene: Scene) -> None:
    """WP-PDI-16 cc1 (the WP-PDI-14 invariant on `changes`): P-2's `etag-p2` is
    decided `unrelated` at version scope; in the next generation P-2 is a
    non-LIVE row (`etag-p2b`). The event is judged at the version it shows (the
    non-LIVE `after` row, not hidden), and its `before` block, the hidden
    version, is withheld: no eTag, name, path or modified time of it."""
    _corpus(scene)
    _decide(scene, "P-2", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-p2")
    gone = Item(P2.item_id, P2.path, "etag-p2b", status="NOT_FOUND")
    newer = scene.project.index(
        two_libraries((*TEAM_ITEMS, gone, R1, R2), SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    assert scene.settle()["index_admitted"] == 1
    changes = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    shown = [event for event in changes["events"] if event["item_id"] == "P-2"]
    assert shown, changes["events"]
    for event in shown:
        assert event["before"] is None, event
        assert "etag-p2" not in json.dumps({**event, "after": None}, default=str), event
    assert sum(changes["counts"].values()) == len(changes["events"]), changes["counts"]


def _pool_hit(item: Item) -> PassageHit:
    """A pool passage of `item` as the ranked SQL returns it (the fields the
    revision judgment reads; the rest are placeholders)."""
    return PassageHit(
        score=1,
        drive_id=TEAM,
        item_id=item.item_id,
        library_side="Team",
        item_name=item.path.rsplit("/", 1)[1],
        web_url=None,
        source_etag=item.etag,
        source_sha256="0" * 64,
        version_key=f"vk-{item.item_id}",
        extraction_profile="synthetic",
        extractor_version="synthetic",
        object_coverage="complete",
        inspected_units=None,
        total_units=None,
        source_verified_utc=NOW,
        ordinal=0,
        locator="page:1",
        text="",
        extraction_method="synthetic",
        passage_coverage="complete",
        selected_variant=True,
        content_publication_id="synthetic",
        index_publication_id=None,
        historical=False,
        tree_path=item.path,
    )


@pytest.mark.parametrize("how", ["version", "path_rule"])
def test_a_hidden_pool_hit_never_joins_a_revision_family(
    scene: Scene, tmp_path: Path, how: str
) -> None:
    """cc1 F6 (P2): the revision judgment of a ranked pool that still holds a
    hidden version (the pool is screened before ranking, F2, so this is the
    judgment's own defence) gives the hidden version no family and lets it
    decide nothing about its visible sibling."""
    _corpus(scene)
    _hide(scene, how, tmp_path)
    with _reads(scene) as reads:
        policy = reads._policy(scene.project_id)
        reads._revision_status(policy, scene.project_id, [_pool_hit(R1), _pool_hit(R2)])
        judged = reads._revisions
        visible = judged[(scene.project_id, TEAM, "V-1", "vk-V-1")]
        hidden = judged[(scene.project_id, TEAM, "V-2", "vk-V-2")]
    assert (visible.state.value, visible.superseded_by) == ("unknown", None), visible
    assert (hidden.state.value, hidden.source) == ("unknown", None), hidden


# --- WP-PDI-18: a scoped controlling document out of its scope ------------------------------

#: E-1 is the subject's controlling evidence *for site environmental and dewatering
#: conditions only*; every query of `_surfaces` is about electrical work, a panel
#: schedule, a generator or names no area at all.
_E1_SCOPE: Final = ("site_environmental", "dewatering")


def _served(answer: object, item: str) -> list[dict[str, Any]]:
    """Every block serving `item` with an association: hits (`item_id`) and context
    and prep entries (`ref.item_id`)."""
    found: list[dict[str, Any]] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            ref = value.get("ref")
            named = value.get("item_id") or (ref.get("item_id") if isinstance(ref, dict) else None)
            if isinstance(value.get("association"), dict) and named == item:
                found.append(value)
            for entry in value.values():
                walk(entry)
        elif isinstance(value, list):
            for entry in value:
                walk(entry)

    walk(answer)
    return found


def _e1_presented_as_controlling(answers: dict[str, object]) -> dict[str, list[str]]:
    """Every surface that serves E-1 as controlling (block, context entry or check)."""
    found: dict[str, list[str]] = {}
    for name, answer in answers.items():
        for document in _served(answer, "E-1"):
            association = document["association"]
            if association.get("contextual_authority", association["authority"]) == "controlling":
                found.setdefault(name, []).append("block")
            if association["authority"] == "controlling":  # the served authority
                found.setdefault(name, []).append("served_authority")
            if document.get("controlling") is True:
                found.setdefault(name, []).append("context_entry")
    return found


def _with_e1_check(scene: Scene) -> dict[str, object]:
    answers = _surfaces(scene)
    with _reads(scene) as reads:
        for locator in (None, "page:1"):
            check = check_current_version(
                reads,
                project_id=scene.project_id,
                drive_id=TEAM,
                item_id="E-1",
                source_etag="etag-e1",
                locator=locator,
            )
            answers[f"check:E-1:{locator}"] = {
                "item_id": "E-1",
                # `VersionCheck.authority` is the decision's own (re-judged per
                # request by `contextual_for`); what it serves is the contextual one.
                "association": {
                    "authority": check.contextual_authority,
                    "stored_authority": check.authority,
                    "contextual_authority": check.contextual_authority,
                },
            }
    return answers


def test_a_scoped_controlling_document_is_never_controlling_out_of_its_scope(
    scene: Scene,
) -> None:
    """WP-PDI-18: the scope only narrows, on every surface. Unscoped, E-1 is served
    as controlling (so the test can fail); scoped to site environmental and
    dewatering, no surface serves it as controlling for these questions, and it is
    still served (subject evidence, contextual authority `supporting`)."""
    _corpus(scene)
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING)
    before = _with_e1_check(scene)
    serving = {name for name, answer in before.items() if _served(answer, "E-1")}
    baseline = _e1_presented_as_controlling(before)
    assert {"search:electrical", "gather", "prep", "read:E-1", "check:E-1:None"} <= set(baseline), (
        sorted(baseline)
    )
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, authority_scope=_E1_SCOPE)
    answers = _with_e1_check(scene)
    assert _e1_presented_as_controlling(answers) == {}
    # Still served on every surface it was (the scope only labels its authority).
    assert {name for name, answer in answers.items() if _served(answer, "E-1")} == serving
    served = [document for answer in answers.values() for document in _served(answer, "E-1")]
    for document in served:
        association = document["association"]
        # Corrective cycle 1: `authority` is what is served; the decision is stored.
        assert association["stored_authority"] == "controlling"
        assert association["authority"] == association["contextual_authority"] == "supporting"
    gathered: Any = answers["gather"]
    assert "E-1" in {entry["ref"]["item_id"] for entry in gathered["evidence"]}
    # Reference, unrelated and admission invariants hold with the scope present.
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    answers = _with_e1_check(scene)
    assert {name: found for name, answer in answers.items() if (found := _leaks(answer))} == {}
    assert _e1_presented_as_controlling(answers) == {}
    for answer in answers.values():
        _external_never_controlling(answer)

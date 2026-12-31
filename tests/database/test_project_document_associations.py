"""WP-PDI-14: project association and evidentiary authority on a live server.

The `database` tier, on a disposable head-migrated clone: real admission of a
synthetic project (the WP-PDI-3 read scene), decisions recorded through the
real `AssociationService` over `SqlProjectDocumentAssociations`, and every PDI
surface read through the real `ProjectDocumentReads`: search, read,
content_search (lexical, semantic, hybrid), family, related, changes, status,
the context/meeting-prep gatherer and the knowledge semantic-search kind.
Every name, id, eTag, path and passage here is SYNTHETIC.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, insert, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.errors import NotFoundError
from my_pa.application.meeting_prep import documents_section
from my_pa.application.project_document_associations import AssociationService, _place
from my_pa.application.project_document_context import (
    ContextQuery,
    PdiAccess,
    check_current_version,
    gather_project_evidence,
    semantic_passage_answer,
)
from my_pa.application.project_document_reads import (
    ChangesRequest,
    ContentSearchRequest,
    FamilyRequest,
    ProjectDocumentReads,
    ReadRequest,
    RelatedRequest,
    SearchRequest,
    StatusRequest,
)
from my_pa.bootstrap import project_document_associations as cli
from my_pa.bootstrap.gateway import local_principal
from my_pa.contracts.ports import ProjectDocumentAssociationRepository
from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationError,
    Authority,
    BasisRef,
    DecidedBy,
    ImportedDecision,
    OtherProject,
    Scope,
    Target,
    path_rule_excludes,
    path_rule_grants_control,
)
from my_pa.domain.project_documents.context_evidence import EvidenceBudget
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_document_association_store import (
    SqlProjectDocumentAssociations,
)
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from my_pa.infrastructure.persistence.tables import projects
from tests.database.test_project_document_reads import (
    CONTENT,
    ENRICHED,
    ENRICHMENT,
    INDEX,
    SHARED,
    SHARED_ITEMS,
    TEAM,
    TEAM_ITEMS,
    _move_e1,
    _ready,
    _second_scene,
)
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_relations import (
    D1_TEXT,
    P1_TEXT,
    SAME_BYTES,
    _pass,
)
from tests.database.test_project_document_semantic import (
    ConceptModel,
    _indexed,
    _semantics,
)
from tests.database.test_project_documents import (
    OTHER,
    PRINCIPAL,
    T0,
    Scene,
    _Clock,
    _CountingStore,
    _project,
)
from tests.database.test_project_documents import _service as _admission
from tests.pdi_publication_samples import SYNTHETIC_ROOT, Item, SyntheticProject, two_libraries

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
OWNER: Final = DecidedBy.OWNER
A: Final = AssociationClass
U: Final = Authority


# --- helpers ---------------------------------------------------------------------------------


def _service(engine: Engine) -> AssociationService:
    @contextmanager
    def session() -> Iterator[ProjectDocumentAssociationRepository]:
        with engine.begin() as connection:
            yield SqlProjectDocumentAssociations(connection)

    return AssociationService(session, clock=lambda: NOW)


def _decide(
    scene: Scene,
    item: str | None,
    klass: AssociationClass | None,
    authority: Authority | None,
    *,
    decided_by: DecidedBy = OWNER,
    scope: Scope = Scope.ITEM,
    drive: str = TEAM,
    etag: str | None = None,
    prefix: str | None = None,
    others: tuple[OtherProject, ...] = (),
    project: str | None = None,
    qualifier: str | None = None,
    principal: str = PRINCIPAL,
    authority_scope: tuple[str, ...] = (),
) -> dict[str, object]:
    decision = ImportedDecision(
        target=Target(scope, drive, item, etag, prefix),
        association_class=klass,
        authority=authority,
        decided_by=decided_by,
        actor_id="synthetic-owner",
        authority_qualifier=qualifier,
        other_projects=others,
        basis=(BasisRef("note", "synthetic decision"),),
        authority_scope=authority_scope,
    )
    if scope is Scope.PATH_RULE and (
        path_rule_excludes(klass, authority) or path_rule_grants_control(authority, others)
    ):
        return _legacy_path_rule(scene, decision, principal, project or scene.project_id)
    report = _service(scene.engine).apply(
        principal, project or scene.project_id, [decision], dry_run=False
    )
    return report.document()


def _legacy_path_rule(
    scene: Scene, decision: ImportedDecision, principal: str, project: str
) -> dict[str, object]:
    """A path rule that hides or downgrades its subtree, stored as one written
    before WP-PDI-18 corrective cycle 2 (owner decision D1) would be: the
    service now refuses such a rule (`path_rule_exclusion_refused`), but a
    stored one is still read and served, which these tests exercise."""
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentAssociations(connection)
        placed = _place(store, principal, project, decision, NOW)
        assert placed.record is not None
        store.append_association(principal, placed.record)
    return {"dry_run": False, "outcomes": {"appended": 1}, "appended": 1}


@contextmanager
def _reads(scene: Scene, principal: str = PRINCIPAL) -> Iterator[ProjectDocumentReads]:
    with scene.engine.begin() as connection:
        repository = SqlProjectDocumentRelations(connection)
        yield ProjectDocumentReads(
            repository,
            principal_id=principal,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            relations=repository,
        )


def _call(scene: Scene, method: str, request: object, **kwargs: Any) -> Any:  # noqa: ANN401
    with _reads(scene, **kwargs) as reads:
        return getattr(reads, method)(request)


def _search(scene: Scene, query: str) -> dict[str, Any]:
    result: dict[str, Any] = _call(
        scene, "search", SearchRequest.build(project_id=scene.project_id, query=query)
    )
    return result


def _content(scene: Scene, query: str, **fields: object) -> dict[str, Any]:
    result: dict[str, Any] = _call(
        scene,
        "content_search",
        ContentSearchRequest.build(project_id=scene.project_id, query=query, **fields),
    )
    return result


def _read(scene: Scene, item: str, **fields: object) -> dict[str, Any]:
    result: dict[str, Any] = _call(
        scene,
        "read",
        ReadRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id=item, **fields),
    )
    return result


def _items(result: dict[str, Any]) -> set[str]:
    return {hit["item_id"] for hit in result["hits"]}


def _by_item(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {hit["item_id"]: hit for hit in result["hits"]}


def _gather(scene: Scene, *queries: str) -> dict[str, Any]:
    with _reads(scene) as reads:
        return dict(
            gather_project_evidence(
                lambda _key, _text: reads,
                project_id=scene.project_id,
                queries=[ContextQuery(f"q{n}", q) for n, q in enumerate(queries, 1)],
                access=PdiAccess(search=True, content=True, related=True, family=True),
                budget=EvidenceBudget(),
            )
        )


# --- the default ------------------------------------------------------------------------------


def test_without_a_decision_every_document_is_served_as_before(scene: Scene) -> None:
    _ready(scene)
    found = _search(scene, "electrical")
    assert _items(found) == {"E-1", "P-1", "S-1"}
    for hit in found["hits"]:
        association = hit["association"]
        assert association["association_class"] == "primary"
        assert association["authority"] == "supporting"
        assert association["defaulted"] is True and association["label"] is None
        assert hit["authority"] == "not_an_approval"
        assert "primary" not in hit["citation"]
    assert found["association_policy"]["excluded_unrelated"] == 0
    status = _call(scene, "status", StatusRequest.build(project_id=scene.project_id))
    association = status["association"]
    assert association["current_items"]["defaulted"] == association["current_items"]["total"]
    assert association["current_items"]["by_class"] == {
        "primary": association["current_items"]["total"]
    }
    assert association["decisions"]["live_by_class"] == {}
    assert association["policy_exclusions"] == {"served_blocked_items": 0}


# --- mixed folders and labels -----------------------------------------------------------------


def test_a_mixed_folder_serves_valid_documents_and_labels_the_external_one(
    scene: Scene,
) -> None:
    _ready(scene)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    found = _by_item(_search(scene, "electrical"))
    assert set(found) == {"E-1", "P-1", "S-1"}
    external = found["P-1"]["association"]
    assert external["association_class"] == "external_reference"
    assert external["evidence_role"] == "reference"
    assert external["label"] == "external_reference_reference_only"
    assert "(external reference reference only)" in found["P-1"]["citation"]
    assert found["E-1"]["association"]["defaulted"] is True
    passages = _by_item(_content(scene, "switchgear"))
    assert passages["P-1"]["association"]["label"] == "external_reference_reference_only"
    assert passages["P-1"]["citation"].endswith(", page 1")
    assert "external reference" in passages["P-1"]["citation"]
    assert passages["E-1"]["association"]["label"] is None
    read = _read(scene, "P-1", locators=["page:1"])
    assert read["item"]["association"]["label"] == "external_reference_reference_only"
    assert read["current"]["association"]["association_class"] == "external_reference"
    assert read["passages"][0]["association"]["authority"] == "reference_only"


def test_an_unrelated_document_is_never_served_on_any_surface(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "E-1", A.UNRELATED, U.NONE)
    search = _search(scene, "electrical")
    assert "E-1" not in _items(search) and _items(search) == {"P-1", "S-1"}
    assert search["association_policy"]["excluded_unrelated"] == 1
    for mode in ("lexical", "hybrid"):
        assert "E-1" not in _items(_content(scene, "switchgear", mode=mode))
    read = _read(scene, "E-1", locators=["page:1"])
    assert read["item"] is None and read["explanation"] == "association_excluded"
    assert read["association"]["association_class"] == "unrelated"
    assert "passages" not in read and "current" not in read
    with _reads(scene) as reads:
        check = check_current_version(
            reads, project_id=scene.project_id, drive_id=TEAM, item_id="E-1", source_etag="etag-e1"
        )
    assert (check.current, check.reason) == (False, "association_excluded")
    with pytest.raises(NotFoundError):
        _call(
            scene,
            "related",
            RelatedRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="E-1"),
        )
    gathered = _gather(scene, "switchgear", "electrical bid leveling")
    cited = {entry["ref"]["item_id"] for entry in gathered["evidence"]}
    referenced = {entry["ref"]["item_id"] for entry in gathered["reference_evidence"]}
    assert "E-1" not in cited | referenced
    with _reads(scene) as reads:
        scored, fallback, _ = semantic_passage_answer(
            lambda _key, _text: reads,
            project_id=scene.project_id,
            query="switchgear",
            limit=10,
            vector_available=False,
            time_filtered=False,
        )
    assert all(hit["project_document"]["item_id"] != "E-1" for hit in [*scored, *fallback])
    assert any(hit["project_document"]["item_id"] == "P-1" for hit in fallback)
    status = _call(scene, "status", StatusRequest.build(project_id=scene.project_id))
    assert status["association"]["policy_exclusions"] == {"served_blocked_items": 1}
    assert status["association"]["decisions"]["live_by_class"] == {"unrelated": 1}
    assert status["association"]["decisions"]["live_by_decided_by"] == {"owner": 1}


def test_an_unrelated_document_is_never_scored_semantically(scene: Scene) -> None:
    _indexed(scene, ConceptModel())
    _decide(scene, "E-1", A.UNRELATED, U.NONE)
    for mode in ("semantic", "hybrid"):
        with scene.engine.begin() as connection:
            reads = ProjectDocumentReads(
                SqlProjectDocumentRelations(connection),
                principal_id=PRINCIPAL,
                grants=None,
                now=NOW,
                mirror=UnregisteredProjectDocumentMirror(),
                semantic=_semantics("switchgear lighting"),
            )
            found = reads.content_search(
                ContentSearchRequest.build(
                    project_id=scene.project_id, query="switchgear lighting", mode=mode
                )
            )
        assert found["mode_applied"] == mode
        assert found["hits"] and "E-1" not in _items(found)
        assert found["association_policy"]["excluded_unrelated"] >= 1


def test_an_unrelated_change_and_relation_endpoint_are_not_served(scene: Scene) -> None:
    _ready(scene)
    _move_e1(scene)
    changes = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert "E-1" in {event["item_id"] for event in changes["events"]}
    _decide(scene, "E-1", A.UNRELATED, U.NONE)
    changes = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert "E-1" not in {event["item_id"] for event in changes["events"]}
    assert changes["association_policy"]["excluded_unrelated"] == 1


P2: Final = Item("P-2", "Team/Electrical/Panel Schedule E-101 alternate.pdf", "etag-p2")


@pytest.fixture
def related_scene(scene: Scene) -> Scene:
    """The WP-PDI-5 relation scene plus P-2, a second E-101 family member."""
    project = scene.project
    observed = "2026-12-01T00:00:00Z"
    idx = project.index(two_libraries((*TEAM_ITEMS, P2), SHARED_ITEMS), observed=observed)
    project.point(INDEX, idx)
    project.point(ENRICHMENT, project.enrichment(ENRICHED, dependency=idx, observed=observed))
    objects = [
        project.content_object("Team", "P-1", "etag-p1", P1_TEXT),
        project.content_object("Team", "P-2", "etag-p2", P1_TEXT),
        project.content_object("Team", "D-1", "etag-d1", D1_TEXT),
        project.content_object(
            "Team", "SAME", "etag-same-team", (("page:1", "Copy."),), source_sha256=SAME_BYTES
        ),
        project.content_object(
            "Shared", "SAME", "etag-same-shared", (("page:1", "Copy."),), source_sha256=SAME_BYTES
        ),
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    scene.register(enable=(INDEX, ENRICHMENT, CONTENT))
    assert scene.settle()["index_admitted"] == 1
    _pass(scene.engine).run(PRINCIPAL)
    return scene


def test_related_and_family_drop_unrelated_endpoints_and_label_the_rest(
    related_scene: Scene,
) -> None:
    scene = related_scene
    request = RelatedRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="SAME")
    (row,) = _call(scene, "related", request)["related"]
    assert row["other"]["drive_id"] == SHARED and row["other"]["association"]["defaulted"]
    _decide(scene, "SAME", A.RELATED, U.REFERENCE_ONLY, drive=SHARED)
    (row,) = _call(scene, "related", request)["related"]
    assert row["other"]["association"]["label"] == "related_reference_only"
    assert "(related reference only)" in row["other"]["citation"]
    _decide(scene, "SAME", A.UNRELATED, U.NONE, drive=SHARED)
    answer = _call(scene, "related", request)
    assert answer["related"] == [] and answer["association_policy"]["excluded_unrelated"] == 1
    family = FamilyRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-1")
    members = {m["item_id"] for m in _call(scene, "family", family)["members"]}
    assert members == {"P-1", "P-2"}
    _decide(scene, "P-2", A.RELATED, U.NONE)
    labelled = {m["item_id"]: m for m in _call(scene, "family", family)["members"]}
    assert labelled["P-2"]["association"]["label"] == "related_none"
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    answer = _call(scene, "family", family)
    assert {m["item_id"] for m in answer["members"]} == {"P-1"}
    assert answer["association_policy"]["excluded_unrelated"] == 1


# --- corrective cycle 1: every version-scoped thing a read serves (F1) ----------------------


def _version_key(scene: Scene, etag: str) -> str:
    variants = _read(scene, "E-1")["content"]["variants"]
    key: str = next(v["version_key"] for v in variants if v["source_etag"] == etag)
    return key


def test_read_never_serves_an_unrelated_old_version(scene: Scene) -> None:
    """Probe 1: the old `etag-e1` is `unrelated`; the renamed current one is served."""
    _ready(scene)
    old_key = _version_key(scene, "etag-e1")
    _move_e1(scene, renamed=True)
    before = _read(scene, "E-1", include_history=True)
    assert "etag-e1" in {row["source_etag"] for row in before["history"]}
    _decide(scene, "E-1", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-e1")
    read = _read(scene, "E-1", include_history=True)
    assert read["current"]["source_etag"] == "etag-e1b"
    assert {row["source_etag"] for row in read["history"]} == {"etag-e1b"}
    assert all(row["association"]["association_class"] == "primary" for row in read["history"])
    assert [v["source_etag"] for v in read["content"]["variants"]] == []
    assert "E-1-v2" in read["item"]["citation_tag"]
    served = json.dumps(read)
    assert "Electrical bid leveling" not in served and '"etag-e1"' not in served
    assert old_key not in served
    assert read["association_policy"]["excluded_unrelated"] >= 1
    # The unrelated version's variant and passages are as unknown as a missing one.
    with pytest.raises(NotFoundError):
        _read(scene, "E-1", version_key=old_key, locators=["page:1"])
    assert _read(scene, "E-1", source_etag="etag-e1")["explanation"] == "association_excluded"


def test_read_never_cites_an_item_by_an_unrelated_current_version(scene: Scene) -> None:
    """Probe 2: the current `etag-e1b` is `unrelated`; a read of the old one never shows it."""
    _ready(scene)
    _move_e1(scene, renamed=True)
    _decide(scene, "E-1", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-e1b")
    assert _read(scene, "E-1")["explanation"] == "association_excluded"
    read = _read(scene, "E-1", source_etag="etag-e1", include_history=True)
    assert read["item"] is not None and read["current"] is None
    assert read["version"]["source_etag"] == "etag-e1"
    assert {row["source_etag"] for row in read["history"]} == {"etag-e1"}
    assert {v["source_etag"] for v in read["content"]["variants"]} == {"etag-e1"}
    assert "/E-1 | " in read["item"]["citation_tag"]  # the served old version's URL
    served = json.dumps(read)
    for leaked in ("E-1-v2", "Electrical leveling v2", "etag-e1b"):
        assert leaked not in served, leaked


def test_an_excluded_read_discloses_the_class_only(scene: Scene) -> None:
    """N1: no record id, decider, basis or other project on an excluded read."""
    _ready(scene)
    _decide(scene, "E-1", A.UNRELATED, U.NONE)
    read = _read(scene, "E-1")
    assert read["association"] == {
        "association_class": "unrelated",
        "policy_version": "pdi-association-v3",
    }


# --- families and relations over visible members only (F2) ---------------------------------


def test_family_summaries_and_ids_count_only_visible_members(related_scene: Scene) -> None:
    scene = related_scene
    by_item = FamilyRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-1")
    (summary,) = _call(scene, "family", by_item)["families"]
    assert summary["current_members"] == 2
    family_id = summary["family_id"]
    by_id = FamilyRequest.build(project_id=scene.project_id, family_id=family_id)
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    for request in (by_item, by_id):
        answer = _call(scene, "family", request)
        (summary,) = answer["families"]
        assert summary["current_members"] == 1
        assert {m["item_id"] for m in answer["members"]} == {"P-1"}
        assert "P-2" not in json.dumps(answer)
    # Every member unrelated: the family is as unknown as an id never issued.
    _decide(scene, "P-1", A.UNRELATED, U.NONE)
    with pytest.raises(NotFoundError):
        _call(scene, "family", by_id)
    with pytest.raises(NotFoundError):
        _call(scene, "family", by_item)


def test_a_family_reached_through_a_visible_item_is_unknown_when_no_member_is_visible(
    related_scene: Scene,
) -> None:
    """F2: P-1 moved on; its family's members (the old P-1 and P-2) are all `unrelated`."""
    scene = related_scene
    moved = Item("P-1", "Team/Electrical/Panel Schedule E-101.pdf", "etag-p1b")
    team = tuple(moved if item.item_id == "P-1" else item for item in TEAM_ITEMS)
    newer = scene.project.index(
        two_libraries((*team, P2), SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    assert scene.settle()["index_admitted"] == 1
    request = FamilyRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-1")
    assert _call(scene, "family", request)["families"]
    _decide(scene, "P-1", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-p1")
    _decide(scene, "P-2", A.UNRELATED, U.NONE)
    answer = _call(scene, "family", request)
    assert answer["families"] == [] and answer["members"] == []
    assert "E101" not in json.dumps(answer) and "E-101" not in json.dumps(answer)


# --- aggregates and refill (F3, F4) ----------------------------------------------------------


def test_change_counts_count_only_visible_events(scene: Scene) -> None:
    """Probe 3: counts never include an `unrelated` event."""
    _ready(scene)
    _move_e1(scene)
    request = ChangesRequest.build(project_id=scene.project_id)
    before = _call(scene, "changes", request)
    assert sum(before["counts"].values()) == len(before["events"]) >= 1
    _decide(scene, "E-1", A.UNRELATED, U.NONE)
    after = _call(scene, "changes", request)
    assert after["events"] == [] and after["counts"] == {}
    # Once no decision excludes anything, the SQL counts are kept as they were.
    _decide(scene, "E-1", A.RELATED, U.REFERENCE_ONLY)
    assert _call(scene, "changes", request)["counts"] == before["counts"]


def _pages(scene: Scene, method: str, build: Any, limit: int = 1) -> list[dict[str, Any]]:  # noqa: ANN401
    pages: list[dict[str, Any]] = []
    cursor = None
    while True:
        page = _call(scene, method, build(limit=limit, cursor=cursor))
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None or len(pages) > 20:
            return pages


def test_a_page_of_only_unrelated_hits_still_returns_the_next_visible_ones(scene: Scene) -> None:
    """Probe 7: screened before the limit; the cursor walk is complete and repeats nothing."""
    _ready(scene)
    project = scene.project_id
    surfaces = {
        "search": lambda **f: SearchRequest.build(project_id=project, query="electrical", **f),
        "content_search": lambda **f: ContentSearchRequest.build(
            project_id=project, query="switchgear", **f
        ),
    }
    for method, build in surfaces.items():
        top = _call(scene, method, build(limit=1))["hits"][0]["item_id"]
        everything = _items(_call(scene, method, build(limit=25)))
        assert top in everything and len(everything) >= 2
        _decide(scene, top, A.UNRELATED, U.NONE)
        first = _call(scene, method, build(limit=1))
        assert len(first["hits"]) == 1 and first["hits"][0]["item_id"] != top
        assert first["explanation"] == "matched"
        walked = [hit["item_id"] for page in _pages(scene, method, build) for hit in page["hits"]]
        assert top not in walked and len(walked) == len(set(walked))
        assert set(walked) == everything - {top}
        _decide(scene, top, None, None)  # revoke, for the next surface
    # context gets a full top-k when visible hits exist.
    _decide(scene, "E-1", A.UNRELATED, U.NONE)
    gathered = _gather(scene, "switchgear")
    assert {entry["ref"]["item_id"] for entry in gathered["evidence"]} >= {"P-1"}


# --- inherited records (F5) ------------------------------------------------------------------


def test_the_subjects_own_decision_beats_an_inherited_one_and_both_show(
    scene: Scene, tmp_path: Path
) -> None:
    """Probe 5: another project's owner record never overturns the subject's operator one."""
    _ready(scene)
    other = _second_scene(scene, tmp_path)
    _decide(
        other,
        "E-1",
        A.EXTERNAL_REFERENCE,
        U.REFERENCE_ONLY,
        decided_by=DecidedBy.OPERATOR,
        project=other.project_id,
    )
    _decide(
        scene,
        "E-1",
        A.MULTI_PROJECT,
        U.CONTROLLING,
        others=(OtherProject(other.project_id, A.PRIMARY, U.CONTROLLING),),
    )
    theirs = _by_item(_search(other, "electrical"))["E-1"]["association"]
    assert (theirs["association_class"], theirs["authority"]) == (
        "external_reference",
        "reference_only",
    )
    assert theirs["decided_by"] == "operator" and theirs["via_project_id"] is None
    status = _call(other, "status", StatusRequest.build(project_id=other.project_id))
    inherited = status["association"]["inherited"]
    assert inherited == {"live_records": 1, "live_by_class": {"primary": 1}}
    assert status["association"]["current_items"]["inherited"] == 0
    history = _service(scene.engine).history(PRINCIPAL, other.project_id, TEAM, "E-1")
    assert [(e["inherited"], e.get("source_project_id")) for e in history] == [
        (False, None),
        (True, scene.project_id),
    ]
    # With no own decision left, the inherited record applies, and status says so.
    _decide(other, "E-1", None, None, decided_by=DecidedBy.OPERATOR, project=other.project_id)
    theirs = _by_item(_search(other, "electrical"))["E-1"]["association"]
    assert theirs["via_project_id"] == scene.project_id
    status = _call(other, "status", StatusRequest.build(project_id=other.project_id))
    assert status["association"]["current_items"]["inherited"] == 1


# --- the evidence role a prep run records (F7) -----------------------------------------------


def test_check_current_version_returns_the_association(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    with _reads(scene) as reads:
        check = check_current_version(
            reads, project_id=scene.project_id, drive_id=TEAM, item_id="P-1", source_etag="etag-p1"
        )
    assert check.current
    assert (check.association_class, check.authority, check.evidence_role) == (
        "external_reference",
        "reference_only",
        "reference",
    )


# --- context and meeting prep -----------------------------------------------------------------


def test_external_reference_is_never_cited_as_controlling_in_context_or_prep(
    scene: Scene,
) -> None:
    _ready(scene)
    _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING)
    gathered = _gather(scene, "switchgear")
    evidence = {entry["ref"]["item_id"]: entry for entry in gathered["evidence"]}
    reference = {entry["ref"]["item_id"]: entry for entry in gathered["reference_evidence"]}
    assert "P-1" not in evidence and "P-1" in reference
    assert reference["P-1"]["association"]["label"] == "external_reference_reference_only"
    assert evidence["E-1"]["association"]["authority"] == "controlling"
    assert gathered["counts"]["reference"] == 1
    section = documents_section(gathered, topics=[], project_id=scene.project_id, latest=None)
    assert {e["ref"]["item_id"] for e in section["evidence"]} == {"E-1"}
    (shown,) = section["reference_evidence"]
    assert shown["ref"]["item_id"] == "P-1" and shown["reference_only"] is True


# --- versions, rules, precedence, history ---------------------------------------------------


def test_a_version_decision_binds_that_version_only(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "E-1", A.UNRELATED, U.NONE, scope=Scope.VERSION, etag="etag-e1")
    assert "E-1" not in _items(_search(scene, "electrical"))
    _move_e1(scene)
    # The new version is not the one decided about: served, by default.
    found = _by_item(_search(scene, "electrical"))
    assert found["E-1"]["source_etag"] == "etag-e1b"
    assert found["E-1"]["association"]["defaulted"] is True
    # The decided version stays excluded as history.
    read = _read(scene, "E-1", source_etag="etag-e1")
    assert read["explanation"] == "association_excluded"


def test_a_path_rule_declared_as_data_labels_its_subtree(scene: Scene) -> None:
    _ready(scene)
    _decide(
        scene,
        None,
        A.EXTERNAL_REFERENCE,
        U.REFERENCE_ONLY,
        decided_by=DecidedBy.RULE,
        scope=Scope.PATH_RULE,
        prefix="Team/Bids",
    )
    leveling = _by_item(_search(scene, "leveling"))
    assert leveling["E-1"]["association"]["scope"] == "path_rule"
    assert leveling["G-1"]["association"]["label"] == "external_reference_reference_only"
    assert leveling["G-2"]["association"]["defaulted"] is True  # Team/Mechanical
    # Passage hits carry no path: the policy reads the current one.
    passages = _by_item(_content(scene, "switchgear"))
    assert passages["E-1"]["association"]["scope"] == "path_rule"
    assert passages["P-1"]["association"]["defaulted"] is True
    # An operator's item decision outranks the rule.
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING, decided_by=DecidedBy.OPERATOR)
    leveling = _by_item(_search(scene, "leveling"))
    assert leveling["E-1"]["association"]["decided_by"] == "operator"
    assert leveling["G-1"]["association"]["decided_by"] == "rule"


def test_an_owner_decision_overrides_an_operator_one_on_a_live_server(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "E-1", A.UNRELATED, U.NONE, decided_by=DecidedBy.OPERATOR)
    assert "E-1" not in _items(_search(scene, "electrical"))
    _decide(scene, "E-1", A.PRIMARY, U.CONTROLLING)
    assert "E-1" in _items(_search(scene, "electrical"))
    # The ranking hook itself: tests/unit/test_project_document_association_policy.py.


def test_supersession_and_revocation_keep_the_whole_history(scene: Scene) -> None:
    _ready(scene)
    service = _service(scene.engine)
    assert _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)["outcomes"] == {
        "appended": 1
    }
    # The same decision again is unchanged (idempotent).
    assert _decide(scene, "P-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)["outcomes"] == {
        "unchanged": 1
    }
    _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING)
    revoked = service.revoke(
        PRINCIPAL,
        scene.project_id,
        decided_by=OWNER,
        target=Target(Scope.ITEM, TEAM, "P-1"),
        actor_id="synthetic-owner",
        note="decided in error",
        dry_run=False,
    )
    assert revoked.document()["outcomes"] == {"appended": 1}
    history = service.history(PRINCIPAL, scene.project_id, TEAM, "P-1")
    assert [entry["association_class"] for entry in history] == [
        "external_reference",
        "primary",
        None,
    ]
    assert [entry["live_head"] for entry in history] == [False, False, True]
    assert history[1]["supersedes"] == history[0]["record_id"]
    assert history[2]["supersedes"] == history[1]["record_id"] and history[2]["revoked"]
    # Revoked: back to the default.
    assert _by_item(_search(scene, "electrical"))["P-1"]["association"]["defaulted"] is True
    again = service.revoke(
        PRINCIPAL,
        scene.project_id,
        decided_by=OWNER,
        target=Target(Scope.ITEM, TEAM, "P-1"),
        actor_id="synthetic-owner",
        note=None,
        dry_run=False,
    )
    assert again.document()["outcomes"] == {"nothing_to_revoke": 1}


def test_the_records_are_append_only_in_the_database(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "P-1", A.RELATED, U.NONE)
    for statement in (
        "UPDATE knowledge.project_document_associations SET authority = 'controlling'",
        "DELETE FROM knowledge.project_document_associations",
        "TRUNCATE knowledge.project_document_associations",
    ):
        with pytest.raises(DBAPIError, match="refuses"), scene.engine.begin() as connection:
            connection.execute(text(statement))


def test_a_slot_is_one_linear_chain(scene: Scene) -> None:
    _ready(scene)
    _decide(scene, "P-1", A.RELATED, U.NONE)
    with scene.engine.begin() as connection:
        row = connection.execute(
            text("SELECT * FROM knowledge.project_document_associations")
        ).one()
    values = dict(row._mapping)
    # A second genesis of the same slot, and a second successor of one record, are refused.
    with pytest.raises(DBAPIError, match="one_genesis_per_slot"), scene.engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO knowledge.project_document_associations SELECT principal_id, "
                "project_id, 'asc_' || repeat('1', 32), slot_key, scope, drive_id, item_id, "
                "source_etag, path_prefix, association_class, authority, authority_qualifier, "
                "other_projects, basis, decided_by, actor_id, decided_at, NULL, recorded_at "
                "FROM knowledge.project_document_associations"
            )
        )
    for successor in ("2", "3"):
        statement = (
            "INSERT INTO knowledge.project_document_associations SELECT principal_id, "  # noqa: S608
            f"project_id, 'asc_' || repeat('{successor}', 32), slot_key, scope, drive_id, "
            "item_id, source_etag, path_prefix, association_class, authority, "
            "authority_qualifier, other_projects, basis, decided_by, actor_id, decided_at, "
            f"'{values['record_id']}', recorded_at FROM knowledge.project_document_associations "
            f"WHERE record_id = '{values['record_id']}'"
        )
        if successor == "2":
            with scene.engine.begin() as c:
                c.execute(text(statement))
        else:
            with pytest.raises(DBAPIError, match="one_successor"), scene.engine.begin() as c:
                c.execute(text(statement))


# --- multi-project and never widening ----------------------------------------------------------


def test_multi_project_is_served_for_each_listed_project_only_where_registered(
    scene: Scene, tmp_path: Path
) -> None:
    _ready(scene)
    other = _second_scene(scene, tmp_path)  # holds its own E-1 (same drive and item id)
    unregistered = _project(scene.engine)
    _decide(
        scene,
        "E-1",
        A.MULTI_PROJECT,
        U.CONTROLLING,
        others=(
            OtherProject(other.project_id, A.MULTI_PROJECT, U.SUPPORTING),
            OtherProject(unregistered, A.MULTI_PROJECT, U.SUPPORTING),
        ),
    )
    mine = _by_item(_search(scene, "electrical"))["E-1"]["association"]
    assert (mine["association_class"], mine["authority"]) == ("multi_project", "controlling")
    theirs = _by_item(_search(other, "electrical"))["E-1"]["association"]
    assert (theirs["association_class"], theirs["authority"]) == ("multi_project", "supporting")
    assert theirs["via_project_id"] == scene.project_id
    # The other project serves only its own catalog: never this project's E-1 version.
    assert _by_item(_search(other, "electrical"))["E-1"]["source_etag"] == "etag-x1"
    # A listed project without its own registration serves nothing at all.
    with pytest.raises(NotFoundError):
        _call(other, "search", SearchRequest.build(project_id=unregistered, query="electrical"))


def test_an_association_never_widens_authorization(scene: Scene, tmp_path: Path) -> None:
    _ready(scene)
    other = _second_scene(scene, tmp_path)
    # A decision naming the other project for a document only this project holds
    # (P-1) never makes it visible there.
    _decide(
        scene,
        "P-1",
        A.MULTI_PROJECT,
        U.CONTROLLING,
        others=(OtherProject(other.project_id, A.PRIMARY, U.CONTROLLING),),
    )
    assert "P-1" not in _items(_search(other, "panel"))
    with pytest.raises(NotFoundError):
        _call(
            other,
            "read",
            ReadRequest.build(project_id=other.project_id, drive_id=TEAM, item_id="P-1"),
        )
    # A withheld (revoked) item stays withheld whatever the decision says.
    _decide(scene, "G-1", A.PRIMARY, U.CONTROLLING)
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "G-1", "access_revoked")
    assert "G-1" not in _items(_search(scene, "leveling"))
    assert _read(scene, "G-1")["explanation"] == "permission_unavailable"
    # Another Principal can neither decide about this project nor read it.
    with pytest.raises(AssociationError, match="not_found"):
        _decide(scene, "P-1", A.PRIMARY, U.CONTROLLING, principal=OTHER)
    with pytest.raises(NotFoundError):
        _call(
            scene,
            "search",
            SearchRequest.build(project_id=scene.project_id, query="x"),
            principal=OTHER,
        )
    # Another Principal's own records (their partition) never touch this one.
    with scene.engine.begin() as connection:
        connection.execute(
            insert(projects).values(
                project_id="prj_assocotherprin01",
                principal_id=OTHER,
                name="Other Principal Project",
                state="active",
                participants=[],
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_associations VALUES (:principal, "
                ":project, :record, repeat('a', 64), 'item', :drive, 'E-1', NULL, NULL, "
                "'unrelated', 'none', NULL, '[]'::jsonb, '[]'::jsonb, 'owner', 'x', now(), NULL, "
                "now())"
            ),
            {
                "principal": OTHER,
                "project": scene.project_id,
                "record": "asc_" + "f" * 32,
                "drive": TEAM,
            },
        )
    assert "E-1" in _items(_search(scene, "electrical"))
    # Only the Principal's own projects can be named.
    with pytest.raises(AssociationError, match="other_project_not_found"):
        _decide(
            scene,
            "P-1",
            A.MULTI_PROJECT,
            U.CONTROLLING,
            others=(OtherProject("prj_assocotherprin01", A.PRIMARY, U.CONTROLLING),),
        )


# --- proposals and import ----------------------------------------------------------------------

R1_TEXT: Final = (("page:1", "Geotechnical report prepared for Harbor Works at 9 Sample Road."),)


def test_proposals_flag_mismatches_and_never_change_serving(scene: Scene) -> None:
    project = scene.project
    idx = project.index(two_libraries(TEAM_ITEMS, SHARED_ITEMS), observed="2026-12-01T00:00:00Z")
    enr = project.enrichment(ENRICHED, dependency=idx, observed="2026-12-01T00:00:00Z")
    project.point(INDEX, idx)
    project.point(ENRICHMENT, enr)
    r1 = project.content_object("Team", "R-1", "etag-r1", R1_TEXT)
    project.point(CONTENT, project.content([r1.upsert()], [r1], index=idx))
    scene.register(enable=(INDEX, ENRICHMENT, CONTENT))
    assert scene.settle()["index_admitted"] == 1
    with scene.engine.begin() as connection:
        connection.execute(
            insert(projects).values(
                project_id="prj_assocharborwk01",
                principal_id=PRINCIPAL,
                name="Harbor Works",
                address="9 Sample Road",
                state="active",
                participants=[],
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
    service = _service(scene.engine)
    dry = service.propose(PRINCIPAL, scene.project_id, dry_run=True).document()
    assert dry["outcomes"]["proposal_appended"] == 1 and dry["dry_run"]
    assert service.listing(PRINCIPAL, scene.project_id) == []
    first = service.propose(PRINCIPAL, scene.project_id, dry_run=False).document()
    assert first["outcomes"]["proposal_appended"] == 1
    again = service.propose(PRINCIPAL, scene.project_id, dry_run=False).document()
    assert again["outcomes"]["proposal_unchanged"] == 1
    (proposal,) = service.listing(PRINCIPAL, scene.project_id)
    assert proposal["decided_by"] == "proposal" and proposal["item_id"] == "R-1"
    assert proposal["association_class"] == "unresolved" and proposal["scope"] == "version"
    assert {"kind": "signal", "value": "content_names_other_project"} in proposal["basis"]
    assert proposal["other_projects"] == [
        {
            "project_id": "prj_assocharborwk01",
            "association_class": "unresolved",
            "authority": "none",
        }
    ]
    # Serving is unchanged by a proposal.
    hit = _by_item(_search(scene, "RFI-012"))["R-1"]
    assert hit["association"]["defaulted"] is True
    assert service.status(PRINCIPAL, scene.project_id)["proposals_pending"] == 1
    # Once the owner decides, the item is no longer pending or proposed.
    _decide(scene, "R-1", A.EXTERNAL_REFERENCE, U.REFERENCE_ONLY)
    assert service.status(PRINCIPAL, scene.project_id)["proposals_pending"] == 0
    third = service.propose(PRINCIPAL, scene.project_id, dry_run=False).document()
    assert third["outcomes"]["already_decided"] == 1
    assert "proposal_appended" not in third["outcomes"]


def test_an_import_is_validated_whole_dry_run_first_and_idempotent(scene: Scene) -> None:
    _ready(scene)
    service = _service(scene.engine)
    decisions = (
        b'{"schema": "pdi-association-decisions-v1", "project_id": "%s", "decisions": ['
        b'{"scope": "item", "drive_id": "%s", "item_id": "P-1", "association_class": '
        b'"external_reference", "authority": "reference_only", "decided_by": "owner", '
        b'"actor_id": "synthetic-owner", "basis": [{"kind": "note", "value": "x"}]},'
        b'{"scope": "path_rule", "drive_id": "%s", "path_prefix": "Team/Bids", '
        b'"association_class": "primary", "authority": "supporting", "decided_by": "rule", '
        b'"actor_id": "synthetic-owner"}]}'
    ) % (scene.project_id.encode(), TEAM.encode(), TEAM.encode())
    dry = service.import_file(PRINCIPAL, decisions, dry_run=True).document()
    assert dry == {"dry_run": True, "outcomes": {"appended": 2}, "appended": 2}
    assert service.listing(PRINCIPAL, scene.project_id) == []
    assert service.import_file(PRINCIPAL, decisions, dry_run=False).document()["appended"] == 2
    assert service.import_file(PRINCIPAL, decisions, dry_run=False).document() == {
        "dry_run": False,
        "outcomes": {"unchanged": 2},
        "appended": 0,
    }
    assert len(service.listing(PRINCIPAL, scene.project_id)) == 2
    # One invalid decision refuses the whole file: nothing is written.
    bad = decisions.replace(b'"reference_only"', b'"controlling"')
    with pytest.raises(AssociationError, match="authority_for_class"):
        service.import_file(PRINCIPAL, bad, dry_run=False)
    assert len(service.listing(PRINCIPAL, scene.project_id)) == 2


def test_an_imported_decided_at_is_never_in_the_future_or_before_its_predecessor(
    scene: Scene,
) -> None:
    """N4: a file-supplied time cannot reorder a chain or win a tie by forward-dating."""
    _ready(scene)
    service = _service(scene.engine)

    def decision(at: datetime) -> ImportedDecision:
        return ImportedDecision(
            target=Target(Scope.ITEM, TEAM, "P-1"),
            association_class=A.RELATED,
            authority=U.REFERENCE_ONLY,
            decided_by=OWNER,
            actor_id="synthetic-owner",
            decided_at=at,
        )

    with pytest.raises(AssociationError, match="decided_at_in_future"):
        service.apply(
            PRINCIPAL, scene.project_id, [decision(NOW + timedelta(hours=1))], dry_run=True
        )
    service.apply(PRINCIPAL, scene.project_id, [decision(NOW)], dry_run=False)
    later = replace(decision(NOW - timedelta(days=1)), association_class=A.EXTERNAL_REFERENCE)
    with pytest.raises(AssociationError, match="decided_at_before_predecessor"):
        service.apply(PRINCIPAL, scene.project_id, [later], dry_run=False)
    assert len(service.history(PRINCIPAL, scene.project_id, TEAM, "P-1")) == 1


# --- the operator CLI -------------------------------------------------------------------------


def _cli(
    argv: list[str], url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setenv("MY_PA_DATABASE_URL", url)
    code = cli.main(argv)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0])


def _decide_argv(project: str, *extra: str) -> list[str]:
    return [
        "decide",
        "--project-id",
        project,
        "--scope",
        "item",
        "--drive-id",
        TEAM,
        "--item-id",
        "P-1",
        "--decided-by",
        "operator",
        "--actor",
        "synthetic-operator",
        "--class",
        "external_reference",
        "--authority",
        "reference_only",
        *extra,
    ]


@pytest.mark.parametrize(
    "argv",
    [
        _decide_argv("prj_assoccli0000001"),
        [
            "revoke",
            "--project-id",
            "prj_assoccli0000001",
            "--scope",
            "item",
            "--drive-id",
            TEAM,
            "--item-id",
            "P-1",
            "--decided-by",
            "owner",
            "--actor",
            "x",
        ],
        ["propose", "--project-id", "prj_assoccli0000001"],
        ["import", "--file", "/nonexistent/decisions.json"],
    ],
    ids=["decide", "revoke", "propose", "import"],
)
def test_every_cli_write_refuses_another_database(
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    url = migrated_engine.url.render_as_string(hide_password=False)
    code, line = _cli([*argv, "--expected-database", "not_this_one"], url, monkeypatch, capsys)
    assert (code, line) == (1, {"refused": "target_mismatch"})
    # A write names its mode: neither `--dry-run` nor `--expected-database` is refused.
    with pytest.raises(SystemExit):
        cli.main(argv)


def test_the_cli_decides_lists_and_reports_for_the_local_principal(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    principal = local_principal().principal_id
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = SyntheticProject(workspace, _project(migrated_engine, principal))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    local = Scene(
        migrated_engine,
        workspace,
        project,
        clock,
        store,
        _admission(migrated_engine, store, clock),  # type: ignore[arg-type]
    )
    idx = project.index(two_libraries(TEAM_ITEMS, SHARED_ITEMS), observed="2026-12-01T00:00:00Z")
    project.point(INDEX, idx)
    local.service.register(
        principal, local.project_id, workspace_id="mcp", project_root=SYNTHETIC_ROOT
    )
    local.service.set_enabled(principal, local.project_id, INDEX, enabled=True)
    url = migrated_engine.url.render_as_string(hide_password=False)
    database = migrated_engine.url.database
    assert database is not None
    code, dry = _cli([*_decide_argv(local.project_id), "--dry-run"], url, monkeypatch, capsys)
    assert code == 0 and dry["dry_run"] is True and dry["outcomes"] == {"appended": 1}
    code, line = _cli(["list", "--project-id", local.project_id], url, monkeypatch, capsys)
    assert (code, line) == (0, {"records": []})
    code, wrote = _cli(
        [*_decide_argv(local.project_id), "--expected-database", database],
        url,
        monkeypatch,
        capsys,
    )
    assert code == 0 and wrote["outcomes"] == {"appended": 1}
    code, status = _cli(["status", "--project-id", local.project_id], url, monkeypatch, capsys)
    assert code == 0
    assert status["decisions"]["live_by_class"] == {"external_reference": 1}
    assert status["decisions"]["live_by_decided_by"] == {"operator": 1}
    code, history = _cli(
        ["history", "--project-id", local.project_id, "--drive-id", TEAM, "--item-id", "P-1"],
        url,
        monkeypatch,
        capsys,
    )
    assert code == 0 and len(history["records"]) == 1
    # A refusal is one closed code, never a traceback.
    code, line = _cli(
        [
            *_decide_argv(local.project_id, "--other-project", "prj_x:bogus:none"),
            "--dry-run",
        ],
        url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "other_project"})
    bad = tmp_path / "decisions.json"
    bad.write_bytes(b'{"schema": "pdi-association-decisions-v0"}')
    code, line = _cli(["import", "--file", str(bad), "--dry-run"], url, monkeypatch, capsys)
    assert (code, line) == (1, {"refused": "schema"})
    code, line = _cli(["status", "--project-id", "prj_assoccli0000001"], url, monkeypatch, capsys)
    assert (code, line) == (1, {"refused": "not_found"})

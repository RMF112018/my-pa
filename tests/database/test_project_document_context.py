"""WP-PDI-6: project documents in retrieval, `context.prepare` and meeting prep, on a live server.

The `database` tier, on a disposable head-migrated clone: real admission (the
WP-PDI-1/2 service over a synthetic files workspace), the real reads, then the
gatherer directly and every surface through `normalize` and
`ApplicationService.invoke` on the production SQL unit of work, with the
deterministic fake `LocalModelPort` (never a real runtime). Every name, id,
eTag and passage here is SYNTHETIC.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select

from my_pa.adapters.normalization import normalize
from my_pa.application.errors import ApplicationError, ConflictError, SafeDetail
from my_pa.application.project_document_context import (
    ContextQuery,
    GatherState,
    PdiAccess,
    check_current_version,
    gather_project_evidence,
)
from my_pa.application.project_document_reads import ProjectDocumentReads
from my_pa.application.project_document_relations import (
    ProjectDocumentRelationPass,
    RelationSettings,
)
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.local_model import index_reader
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.project_documents.association import AssociationClass, Authority
from my_pa.domain.project_documents.context_evidence import EvidenceBudget
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from my_pa.infrastructure.persistence.tables import (
    commitments,
    context_run_items,
    prep_items,
    prep_plans,
    projects,
    tasks,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_transport_parity import document
from tests.database.test_embedding_chunks import MODEL, FakeModel
from tests.database.test_project_document_associations import _decide
from tests.database.test_project_document_reads import (
    CONTENT,
    ENRICHED,
    ENRICHMENT,
    INDEX,
    NOW,
    SHARED,
    SHARED_ITEMS,
    TEAM,
    TEAM_ITEMS,
    _ready,
)
from tests.database.test_project_documents import (
    OTHER,
    PRINCIPAL,
    Scene,
    _Clock,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import Item, SyntheticProject, two_libraries

pytestmark = pytest.mark.database

CLIENT: Final = "synthetic-pdi6-client"
BOTH: Final = (ContextQuery("q1", "switchgear"), ContextQuery("q2", "electrical bid leveling"))
EVERY: Final = PdiAccess(search=True, content=True, related=True, family=True, changes=True)
#: P-1 after a revision: a new eTag and new text (the old version is no longer current).
P1_REVISED: Final = (("page:1", "Panel schedule revised; switchgear relocated to room 102."),)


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


def _revise(scene: Scene) -> str:
    """Publish P-1 at a new eTag with new text and settle; returns the new INDEX id."""
    team = tuple(
        Item("P-1", "Team/Electrical/Panel Schedule E-101.pdf", "etag-p1-r2")
        if item.item_id == "P-1"
        else item
        for item in TEAM_ITEMS
    )
    observed = "2026-12-08T00:00:00Z"
    idx = scene.project.index(two_libraries(team, SHARED_ITEMS), observed=observed)
    enr = scene.project.enrichment(ENRICHED, dependency=idx, observed=observed)
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    first = scene.head(CONTENT)
    p1 = scene.project.content_object("Team", "P-1", "etag-p1-r2", P1_REVISED)
    following = scene.project.content([p1.upsert()], [p1], index=idx, predecessor=first)
    scene.project.point(CONTENT, following, previous=first)
    report = scene.settle()
    assert report["index_admitted"] == 1 and report["content_admitted"] == 1, report
    return idx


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


def _gather(scene: Scene, principal: str = PRINCIPAL, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    with _reads(scene, principal) as reads:
        values: dict[str, Any] = {
            "project_id": scene.project_id,
            "queries": BOTH,
            "access": EVERY,
            "budget": EvidenceBudget(),
            "changes": True,
        }
        values.update(fields)
        return dict(gather_project_evidence(lambda _key, _text: reads, **values))


# --- the gatherer -----------------------------------------------------------------------


def test_the_gatherer_cites_exact_current_passages_and_labels_metadata_as_unread(
    scene: Scene,
) -> None:
    _ready(scene)
    answer = _gather(scene)
    assert answer["state"] == GatherState.SEARCHED
    evidence = answer["evidence"]
    passages = [entry for entry in evidence if entry["content"] == "read_passage"]
    metadata = [entry for entry in evidence if entry["content"] == "metadata_only"]
    assert {entry["ref"]["item_id"] for entry in passages} == {"E-1", "P-1"}
    for entry in passages:
        assert entry["evidence_kind"] == "source_passage_as_captured"
        assert entry["current_eligibility"] == "current_exact_version"
        ref = entry["ref"]
        assert ref["version_key"].startswith("v_") and ref["locator"] == "page:1"
        assert ref["ordinal"] == 1 and ref["source_etag"].startswith("etag-")
        assert entry["excerpt"]
    # The one Letter.docx hit has no content: metadata only, never an excerpt.
    (letter,) = metadata
    assert letter["ref"]["item_id"] == "S-1" and letter["ref"]["drive_id"] == SHARED
    assert letter["evidence_kind"] == "indexed_metadata"
    assert letter["excerpt"] is None
    assert letter["ref"]["version_key"] is None and letter["ref"]["locator"] is None
    # E-1's passage matched both queries: one entry, both query ids; no duplicates.
    keys = [
        (e["ref"]["drive_id"], e["ref"]["item_id"], e["ref"]["version_key"], e["ref"]["ordinal"])
        for e in passages
    ]
    assert len(keys) == len(set(keys))
    e1 = next(entry for entry in passages if entry["ref"]["item_id"] == "E-1")
    assert e1["query_ids"] == ["q1", "q2"]
    assert answer["counts"]["metadata_covered_by_passage"] >= 1
    assert answer["retrieval"]["mode_applied"] == "lexical"
    assert answer["relations"]["note"] == "candidates_only_never_an_approval_or_controlling_version"


def test_evidence_found_by_an_in_scope_and_an_out_of_scope_query_is_never_controlling(
    scene: Scene,
) -> None:
    """WP-PDI-18 corrective cycle 1 (B-1): E-1 is controlling for `mep`. The same
    text (no area of its own) is asked for two topics: one whose context is
    inside that scope and one whose context is outside it. The merged entry is as
    weak as its weakest query, in either query order."""
    _ready(scene)
    _decide(scene, "E-1", AssociationClass.PRIMARY, Authority.CONTROLLING, authority_scope=("mep",))
    inside = ContextQuery("q_in", "bid leveling", context="Switchgear room")
    outside = ContextQuery("q_out", "bid leveling", context="Dewatering plan")

    def e1(*queries: ContextQuery) -> dict[str, Any]:
        evidence = _gather(scene, queries=queries)["evidence"]
        (entry,) = [e for e in evidence if e["ref"]["item_id"] == "E-1"]
        return dict(entry)

    alone = e1(inside)
    assert alone["controlling"] is True
    assert alone["association"]["authority"] == "controlling"
    for order in ((inside, outside), (outside, inside)):
        entry = e1(*order)
        assert sorted(entry["query_ids"]) == ["q_in", "q_out"]
        assert entry["controlling"] is False
        block = entry["association"]
        assert block["authority"] == block["contextual_authority"] == "supporting"
        assert block["stored_authority"] == "controlling"
        assert block["contextual_basis"]["rule"] == "request_out_of_scope"
        judged = entry["contextual_by_query"]
        assert judged["q_in"]["contextual_authority"] == "controlling"
        assert judged["q_out"]["contextual_authority"] == "supporting"


def test_an_unknown_or_foreign_project_is_one_safe_answer(scene: Scene) -> None:
    _ready(scene)
    unknown = _gather(scene, project_id=issue_identifier(IdKind.PROJECT))
    assert unknown["state"] == GatherState.NOT_REGISTERED and unknown["evidence"] == []
    foreign = _gather(scene, principal=OTHER)
    assert foreign["state"] == GatherState.NOT_REGISTERED and foreign["evidence"] == []
    ungranted = _gather(
        scene,
        access=PdiAccess(search=False, content=False, related=False, family=False, changes=False),
    )
    assert ungranted["state"] == GatherState.NOT_GRANTED and ungranted["evidence"] == []


def test_a_superseded_version_is_never_cited_and_changes_are_listed(scene: Scene) -> None:
    first = _ready(scene)
    _revise(scene)
    answer = _gather(scene, changes_since=first)
    p1 = [entry for entry in answer["evidence"] if entry["ref"]["item_id"] == "P-1"]
    assert p1 and all(entry["ref"]["source_etag"] == "etag-p1-r2" for entry in p1)
    changes = answer["changes"]
    assert changes["from_publication_id"] == first
    assert any(event["item_id"] == "P-1" for event in changes["events"])
    with _reads(scene) as reads:
        old = check_current_version(
            reads,
            project_id=scene.project_id,
            drive_id=TEAM,
            item_id="P-1",
            source_etag="etag-p1",
        )
        new = check_current_version(
            reads,
            project_id=scene.project_id,
            drive_id=TEAM,
            item_id="P-1",
            source_etag="etag-p1-r2",
        )
    assert (old.current, old.reason) == (False, "not_current")
    assert new.current and new.citation is not None


def test_relations_are_candidates_with_record_links_never_approvals(scene: Scene) -> None:
    _ready(scene)

    @contextmanager
    def session() -> Iterator[SqlProjectDocumentRelations]:
        with scene.engine.begin() as connection:
            yield SqlProjectDocumentRelations(connection)

    ProjectDocumentRelationPass(
        session=session, settings=RelationSettings(enabled=True), clock=lambda: NOW
    ).run(PRINCIPAL)
    relations = _gather(scene)["relations"]
    assert relations["readiness"] == "ready"
    for alternate in relations["alternates"]:
        assert alternate["status"] == "candidate_only"


# --- the application surfaces -------------------------------------------------------------


class Surfaces:
    def __init__(self, scene: Scene) -> None:
        self.scene = scene
        self.model = FakeModel()

    def service(self, *, enabled: bool) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.scene.engine)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.scene.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            local_model=self.model,
            local_model_embed_model=MODEL,
            semantic_index=index_reader(self.scene.engine),
            pdi_context_enabled=enabled,
        )

    def call(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        enabled: bool = True,
        grants: tuple[str, ...] | None = None,
    ) -> ResponseEnvelope:
        principal = Principal(PRINCIPAL, PrincipalKind.OPERATOR, authenticated=True)
        capability = Capability(name)
        metadata, command = normalize(name, document(capability, PRINCIPAL, payload))
        service = self.service(enabled=enabled)
        if grants is None:
            return service.invoke(metadata, command, principal=principal)
        held = frozenset(
            (Capability(granted), sorted(permitted_purposes(Capability(granted)))[0])
            for granted in (name, *grants)
        )
        return service.invoke(
            metadata,
            command,
            principal=principal,
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=held,
            authenticated_client_id=CLIENT,
        )

    def ok(self, name: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        envelope = self.call(name, payload, **kwargs)
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result

    def refused(self, name: str, payload: dict[str, Any], **kwargs: Any) -> tuple[str, list[str]]:  # noqa: ANN401
        try:
            envelope = self.call(name, payload, **kwargs)
        except ApplicationError as error:
            return error.code.value, [detail.value for detail in error.safe_details]
        assert envelope.error is not None, name
        found = envelope.to_canonical_dict()["error"]
        assert isinstance(found, dict)
        return str(found["code"]), list(found.get("safe_details") or [])

    def meeting(self, title: str, project_id: str | None = None) -> str:
        created = self.ok(
            "meetings.create",
            {
                "title": title,
                "start_at": "2026-12-15T15:00:00Z",
                "timezone_name": "UTC",
                "project_id": project_id or self.scene.project_id,
                "idempotency_key": issue_identifier(IdKind.CORRELATION),
            },
        )
        return str(created["meeting"]["meeting_id"])


@pytest.fixture
def surfaces(scene: Scene) -> Surfaces:
    _ready(scene)
    return Surfaces(scene)


def _without_timing(result: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in result.items() if key not in {"elapsed_ms"}}


def test_a_semantic_search_without_the_opt_in_kind_is_unchanged(surfaces: Surfaces) -> None:
    """PLAT-15: a caller that does not name the PDI kind sees exactly today's answer."""
    payload = {"query": "switchgear", "limit": 10}
    off = surfaces.ok("knowledge.semantic_search", payload, enabled=False)
    on = surfaces.ok("knowledge.semantic_search", payload, enabled=True)
    assert _without_timing(on) == _without_timing(off)
    assert "project_document" not in on
    assert all(hit["source_kind"] != "project_document_passage" for hit in on["hits"])


def test_the_opt_in_kind_serves_permission_checked_cited_passages(surfaces: Surfaces) -> None:
    scene = surfaces.scene
    payload = {
        "query": "switchgear",
        "source_kinds": ["project_document_passage"],
        "project_id": scene.project_id,
    }
    off = surfaces.ok("knowledge.semantic_search", payload, enabled=False)
    assert off["hits"] == [] and "project_document" not in off
    on = surfaces.ok("knowledge.semantic_search", payload)
    block = on["project_document"]
    # PDI-4 semantic is off here: a clearly labelled lexical fallback, never a score.
    assert block["fallback"] == "lexical_fallback"
    fallback = on["project_document_fallback_hits"]
    assert {hit["project_document"]["item_id"] for hit in fallback} == {"E-1", "P-1"}
    for hit in fallback:
        assert hit["source_kind"] == "project_document_passage"
        assert hit["score"] is None and hit["derived"] is False
        assert hit["project_document"]["evidence_kind"] == "source_passage_as_captured"
        assert hit["retrieval"] == "lexical_fallback"
        assert hit["locator"]["locator"] == "page:1"
    foreign = dict(payload, project_id=issue_identifier(IdKind.PROJECT))
    answer = surfaces.ok("knowledge.semantic_search", foreign)
    assert answer["hits"] == [] and answer["project_document_fallback_hits"] == []
    assert surfaces.refused(
        "knowledge.semantic_search", {"query": "x", "source_kinds": ["project_document_passage"]}
    ) == ("invalid_request", ["project_id"])


def _items(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(select(context_run_items)).mappings().all()
    return [dict(row) for row in rows]


def test_context_prepare_answers_the_plane_only_when_named(surfaces: Surfaces) -> None:
    scene = surfaces.scene
    plain = {"query": "switchgear", "subject_hints": [scene.project_id]}
    before = surfaces.ok("context.prepare", plain, enabled=False)
    after = surfaces.ok("context.prepare", plain)
    assert "project_document" not in after
    assert [c["plane"] for c in after["coverage"]] == [c["plane"] for c in before["coverage"]]
    assert all(item["plane"] != "project_document" for item in after["evidence"])

    named = dict(plain, requested_planes=["project_document"])
    answer = surfaces.ok("context.prepare", named)
    items = [item for item in answer["evidence"] if item["plane"] == "project_document"]
    assert items
    for item in items:
        assert item["authority_class"] == "project_document_capture"
        assert item["classification"] == "private_local"
        ref = item["project_document"]
        assert ref["project_id"] == scene.project_id and ref["source_etag"].startswith("etag-")
        if ref["evidence_kind"] == "indexed_metadata":
            assert ref["content"] == "metadata_only" and ref["version_key"] is None
            assert item["text"].startswith("Catalog metadata only, content not read: ")
        else:
            assert ref["content"] == "read_passage" and ref["locator"] == "page:1"
    summary = answer["project_document"]
    assert summary["cloud_eligible"] is False and summary["classification"] == "private_local"
    persisted = [row for row in _items(scene.engine) if row["plane"] == "project_document"]
    assert len(persisted) == len(items)
    for row in persisted:
        ref = json.loads(row["project_document_ref"])
        assert ref["project_id"] == scene.project_id and "excerpt" not in ref
        assert row["source_id"] is None and row["knowledge_id"] is None
    version: tuple[str, ...] = ("item_id", "source_etag", "version_key", "locator", "ordinal")
    assert {
        tuple(json.loads(row["project_document_ref"])[key] for key in version) for row in persisted
    } == {tuple(item["project_document"][key] for key in version) for item in items}

    off = surfaces.ok("context.prepare", named, enabled=False)
    (coverage,) = [c for c in off["coverage"] if c["plane"] == "project_document"]
    assert coverage["state"] == "not_admitted"
    assert all(item["plane"] != "project_document" for item in off["evidence"])
    unscoped = surfaces.ok(
        "context.prepare", {"query": "switchgear", "requested_planes": ["project_document"]}
    )
    (coverage,) = [c for c in unscoped["coverage"] if c["plane"] == "project_document"]
    assert coverage["state"] == "not_admitted"


def _record_state(engine: Engine) -> tuple[int, ...]:
    with engine.connect() as connection:
        return tuple(
            int(connection.execute(select(func.count()).select_from(table)).scalar_one())
            for table in (projects, tasks, commitments)
        )


def test_meeting_prep_selects_versioned_evidence_and_flags_changes(surfaces: Surfaces) -> None:
    scene = surfaces.scene
    meeting = surfaces.meeting("Switchgear")
    records = _record_state(scene.engine)
    plan = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    section = plan["project_documents"]
    assert section["state"] == "searched"
    assert section["since_prior_plan"]["prior_had_documents"] is False
    p1 = next(e for e in section["evidence"] if e["ref"]["item_id"] == "P-1")
    assert p1["since_prior_plan"] == "new" and p1["content"] == "read_passage"
    # The same evidence again mints no plan version and copies nothing again.
    again = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    assert again["version"] == plan["version"]
    with scene.engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(prep_plans)).scalar_one() == 1

    _revise(scene)
    revised = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    assert revised["version"] == plan["version"] + 1
    section = revised["project_documents"]
    p1 = next(e for e in section["evidence"] if e["ref"]["item_id"] == "P-1")
    assert p1["since_prior_plan"] == "changed_version"
    assert p1["ref"]["source_etag"] == "etag-p1-r2"
    assert section["document_changes"]["from_publication_id"] is not None

    current = {
        "kind": "project_document",
        "project_id": scene.project_id,
        "drive_id": TEAM,
        "item_id": "P-1",
        "source_etag": "etag-p1-r2",
        "locator": "page:1",
    }
    run = {
        "meeting_id": meeting,
        "items": [
            {
                "kind": "decision_pending",
                "title": "Switchgear room",
                "expected_discussion": True,
                "evidence": [current],
            }
        ],
    }
    stored = surfaces.ok("prep.run.submit", run)
    (evidence,) = stored["run"]["items"][0]["evidence"]
    # WP-PDI-14 cc1 (F7): the cited version's association is recorded with it.
    recorded = dict(
        current,
        association_class="primary",
        authority="supporting",
        evidence_role="subject",
        downgraded_to_reference=False,
        controlling=False,
        # WP-PDI-18: the contextual authority (unscoped: the stored one).
        authority_scope=None,
        contextual_authority="supporting",
        contextual_basis={"rule": "unscoped"},
        downgraded_by_scope=False,
    )
    assert evidence == recorded
    with scene.engine.connect() as connection:
        (row,) = connection.execute(select(prep_items.c.evidence)).all()
    assert row.evidence == [recorded]
    stale = dict(current, source_etag="etag-p1")
    assert surfaces.refused(
        "prep.run.submit", dict(run, items=[dict(run["items"][0], evidence=[stale])])
    ) == ("conflict", ["evidence_id"])
    foreign = dict(current, project_id=issue_identifier(IdKind.PROJECT))
    assert surfaces.refused(
        "prep.run.submit", dict(run, items=[dict(run["items"][0], evidence=[foreign])])
    ) == ("not_found", ["evidence_id"])
    # The same manifest again is a replay (idempotency), never a second copy.
    assert surfaces.ok("prep.run.submit", run)["outcome"] == "replayed"
    other = dict(run, items=[dict(run["items"][0], title="Switchgear room, again")])
    assert surfaces.refused("prep.run.submit", other, enabled=False) == (
        "invalid_request",
        ["evidence_kind"],
    )
    # Nothing here wrote a project record.
    assert _record_state(scene.engine) == records


def test_a_caller_without_the_document_reads_gets_a_safe_status(surfaces: Surfaces) -> None:
    meeting = surfaces.meeting("Switchgear")
    plan = surfaces.ok(
        "prep.plan.read",
        {"meeting_id": meeting},
        grants=("meetings.read", "meetings.record.read"),
    )
    section = plan["project_documents"]
    assert section["state"] == "not_granted" and section["evidence"] == []
    off = surfaces.ok("prep.plan.read", {"meeting_id": meeting}, enabled=False)
    assert "project_documents" not in off


# --- review cycle 2 (F1, F2, F5, F7) ------------------------------------------------------


def _run(meeting: str, *refs: dict[str, Any], title: str = "Switchgear room") -> dict[str, Any]:
    return {
        "meeting_id": meeting,
        "items": [
            {
                "kind": "decision_pending",
                "title": title,
                "expected_discussion": True,
                "evidence": list(refs),
            }
        ],
    }


def _ref(scene: Scene, item: str, etag: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    ref = {
        "kind": "project_document",
        "project_id": scene.project_id,
        "drive_id": TEAM,
        "item_id": item,
        "source_etag": etag,
        "locator": "page:1",
    }
    ref.update(fields)
    return ref


def _plane(answer: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    (coverage,) = [c for c in answer["coverage"] if c["plane"] == "project_document"]
    items = [item for item in answer["evidence"] if item["plane"] == "project_document"]
    return coverage["state"], items


def test_a_version_forced_by_another_change_labels_documents_against_the_prior_plan(
    surfaces: Surfaces,
) -> None:
    """F1: v2 minted by a non-PDI change says `unchanged`, relative to v1, never `new`."""
    meeting = surfaces.meeting("Switchgear")
    first = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    assert {e["since_prior_plan"] for e in first["project_documents"]["evidence"]} == {"new"}
    version = surfaces.ok("meetings.read", {"meeting_id": meeting})["meeting"]["version"]
    surfaces.ok(
        "meetings.update",
        {
            "meeting_id": meeting,
            "expected_version": version,
            "idempotency_key": issue_identifier(IdKind.CORRELATION),
            "start_at": "2026-12-16T15:00:00Z",
        },
    )
    second = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    assert second["version"] == first["version"] + 1
    section = second["project_documents"]
    assert section["evidence"]
    assert {e["since_prior_plan"] for e in section["evidence"]} == {"unchanged"}
    since = section["since_prior_plan"]
    assert since["labels_relative_to_version"] == first["version"]
    assert since["new"] == 0 and since["unchanged"] == len(section["evidence"])
    # Unchanged again: still no new version (idempotency kept).
    assert surfaces.ok("prep.plan.read", {"meeting_id": meeting})["version"] == second["version"]


@pytest.mark.parametrize("presence", ["out_of_scope", "access_revoked"])
def test_a_withheld_or_revoked_document_is_absent_from_every_surface(
    surfaces: Surfaces, presence: str
) -> None:
    """F5/F6: withheld (out of scope) or revoked, E-1 is never served, cited or named."""
    scene = surfaces.scene
    meeting = surfaces.meeting("Switchgear")
    first = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    e1 = next(e for e in first["project_documents"]["evidence"] if e["ref"]["item_id"] == "E-1")
    etag = e1["ref"]["source_etag"]
    assert surfaces.ok("prep.run.submit", _run(meeting, _ref(scene, "E-1", etag)))["run"]
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "E-1", presence)

    semantic = surfaces.ok(
        "knowledge.semantic_search",
        {
            "query": "switchgear",
            "source_kinds": ["project_document_passage"],
            "project_id": scene.project_id,
        },
    )
    served = semantic["hits"] + semantic["project_document_fallback_hits"]
    assert served and all(hit["project_document"]["item_id"] != "E-1" for hit in served)
    _state, items = _plane(
        surfaces.ok(
            "context.prepare",
            {
                "query": "switchgear",
                "subject_hints": [scene.project_id],
                "requested_planes": ["project_document"],
            },
        )
    )
    assert items and all(item["project_document"]["item_id"] != "E-1" for item in items)
    plan = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    section = plan["project_documents"]
    assert all(e["ref"]["item_id"] != "E-1" for e in section["evidence"])
    since = section["since_prior_plan"]
    assert all(gone["item_id"] != "E-1" for gone in since["no_longer_selected"])
    assert since["no_longer_selected_unreadable"] >= 1
    assert "E-1" not in json.dumps(section["since_prior_plan"])
    # The same current version, now withheld: one answer, `not_found`.
    assert surfaces.refused(
        "prep.run.submit", _run(meeting, _ref(scene, "E-1", etag), title="Again")
    ) == ("not_found", ["evidence_id"])


def test_a_stale_version_is_absent_from_every_surface(surfaces: Surfaces) -> None:
    scene = surfaces.scene
    _revise(scene)
    semantic = surfaces.ok(
        "knowledge.semantic_search",
        {
            "query": "switchgear",
            "source_kinds": ["project_document_passage"],
            "project_id": scene.project_id,
        },
    )
    for hit in semantic["hits"] + semantic["project_document_fallback_hits"]:
        assert hit["project_document"]["source_etag"] != "etag-p1"
    _state, items = _plane(
        surfaces.ok(
            "context.prepare",
            {
                "query": "switchgear relocated",
                "subject_hints": [scene.project_id],
                "requested_planes": ["project_document"],
            },
        )
    )
    assert all(item["project_document"]["source_etag"] != "etag-p1" for item in items)
    meeting = surfaces.meeting("Switchgear")
    section = surfaces.ok("prep.plan.read", {"meeting_id": meeting})["project_documents"]
    assert all(e["ref"]["source_etag"] != "etag-p1" for e in section["evidence"])
    assert surfaces.refused("prep.run.submit", _run(meeting, _ref(scene, "P-1", "etag-p1"))) == (
        "conflict",
        ["evidence_id"],
    )


def test_an_unbound_project_and_a_foreign_ref_or_locator_are_not_found(
    surfaces: Surfaces,
) -> None:
    """F2/F5: the Meeting's own project only, and a locator that names a captured passage."""
    scene = surfaces.scene
    unbound = _project(scene.engine)
    meeting = surfaces.meeting("Switchgear", project_id=unbound)
    section = surfaces.ok("prep.plan.read", {"meeting_id": meeting})["project_documents"]
    assert section["state"] == "not_registered" and section["evidence"] == []
    state, items = _plane(
        surfaces.ok(
            "context.prepare",
            {
                "query": "switchgear",
                "subject_hints": [unbound],
                "requested_planes": ["project_document"],
            },
        )
    )
    assert (state, items) == ("not_admitted", [])
    current = _ref(scene, "P-1", "etag-p1")
    # A current, readable version of another project than the Meeting's: not_found.
    assert surfaces.refused("prep.run.submit", _run(meeting, current)) == (
        "not_found",
        ["evidence_id"],
    )
    assert surfaces.refused(
        "prep.run.submit", _run(meeting, dict(current, project_id=unbound))
    ) == ("not_found", ["evidence_id"])
    own = surfaces.meeting("Switchgear")
    # A locator with no captured passage of that version: not_found, nothing stored.
    assert surfaces.refused("prep.run.submit", _run(own, dict(current, locator="page:99"))) == (
        "not_found",
        ["evidence_id"],
    )
    with scene.engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(prep_items)).scalar_one() == 0
    assert surfaces.ok("prep.run.submit", _run(own, current))["run"]


def test_a_remote_context_prepare_without_document_grants_is_not_admitted(
    surfaces: Surfaces,
) -> None:
    scene = surfaces.scene
    answer = surfaces.ok(
        "context.prepare",
        {
            "query": "switchgear",
            "subject_hints": [scene.project_id],
            "requested_planes": ["project_document"],
        },
        grants=("knowledge.search",),
    )
    assert _plane(answer) == ("not_admitted", [])
    assert "project_document" not in answer


@pytest.mark.parametrize(
    ("error", "plan_state"),
    [
        (RuntimeError("synthetic fault"), "internal_fault"),
        (ConflictError(SafeDetail.QUERY), "unavailable"),
    ],
    ids=["fault", "refusal"],
)
def test_a_failed_document_read_keeps_the_rest_of_prepare_and_the_plan(
    surfaces: Surfaces,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    plan_state: str,
) -> None:
    """F7: a non-NotFound failure of a PDI read degrades its plane/section only."""
    scene = surfaces.scene
    meeting = surfaces.meeting("Switchgear")

    def fail(self: ProjectDocumentReads, request: object) -> dict[str, object]:
        raise error

    monkeypatch.setattr(ProjectDocumentReads, "content_search", fail)
    answer = surfaces.ok(
        "context.prepare",
        {
            "query": "switchgear",
            "subject_hints": [scene.project_id],
            "requested_planes": ["project_document", "capture", "continuity"],
        },
    )
    assert _plane(answer) == ("unavailable", [])
    kept = {c["plane"]: c["state"] for c in answer["coverage"]}
    assert kept["capture"] != "unavailable" and kept["continuity"] != "unavailable"
    plan = surfaces.ok("prep.plan.read", {"meeting_id": meeting})
    assert plan["project_documents"]["state"] == plan_state
    assert plan["project_documents"]["evidence"] == []
    assert plan["meeting"]["meeting_id"] == meeting


# --- WP-PDI-14 corrective cycle 1 (F7) --------------------------------------------------------


def test_a_prep_run_records_each_documents_role_and_never_reference_as_controlling(
    surfaces: Surfaces,
) -> None:
    """F7: the stored run carries each cited version's association; reference is never
    controlling; an `unrelated` version is `not_found` like any unknown one."""
    scene = surfaces.scene
    meeting = surfaces.meeting("Switchgear")
    _decide(scene, "P-1", AssociationClass.EXTERNAL_REFERENCE, Authority.REFERENCE_ONLY)
    _decide(scene, "E-1", AssociationClass.PRIMARY, Authority.CONTROLLING)
    stored = surfaces.ok(
        "prep.run.submit",
        _run(meeting, _ref(scene, "P-1", "etag-p1"), _ref(scene, "E-1", "etag-e1")),
    )
    by_item = {entry["item_id"]: entry for entry in stored["run"]["items"][0]["evidence"]}
    assert by_item["P-1"]["evidence_role"] == "reference"
    assert by_item["P-1"]["association_class"] == "external_reference"
    assert by_item["P-1"]["controlling"] is False
    assert by_item["E-1"]["evidence_role"] == "subject" and by_item["E-1"]["controlling"] is True
    # Subject class below supporting: recorded as reference, flagged as downgraded.
    _decide(scene, "P-1", AssociationClass.PRIMARY, Authority.REFERENCE_ONLY)
    again = surfaces.ok(
        "prep.run.submit", _run(meeting, _ref(scene, "P-1", "etag-p1"), title="Panel")
    )
    (p1,) = again["run"]["items"][0]["evidence"]
    assert (p1["evidence_role"], p1["downgraded_to_reference"], p1["controlling"]) == (
        "reference",
        True,
        False,
    )
    _decide(scene, "P-1", AssociationClass.UNRELATED, Authority.NONE)
    assert surfaces.refused(
        "prep.run.submit", _run(meeting, _ref(scene, "P-1", "etag-p1"), title="Panel 2")
    ) == ("not_found", ["evidence_id"])


# --- WP-PDI-18: the contextual authority a prep run records -----------------------------------


def test_a_prep_run_records_the_contextual_authority_of_each_cited_document(
    surfaces: Surfaces,
) -> None:
    """A scoped controlling document is recorded as controlling only by an item whose
    subject (its title, else the Meeting's) is inside the scope and whose cited
    passage is not about something else; otherwise as subject evidence with
    `contextual_authority: supporting` and `downgraded_by_scope`. `page:1` of E-1 is
    about switchgear and conduit (`mep`)."""
    scene = surfaces.scene
    meeting = surfaces.meeting("Weekly coordination")

    def recorded(title: str) -> dict[str, Any]:
        stored = surfaces.ok(
            "prep.run.submit", _run(meeting, _ref(scene, "E-1", "etag-e1"), title=title)
        )
        (entry,) = stored["run"]["items"][0]["evidence"]
        return dict(entry)

    _decide(scene, "E-1", AssociationClass.PRIMARY, Authority.CONTROLLING, authority_scope=("mep",))
    inside = recorded("Switchgear room")
    assert (inside["controlling"], inside["contextual_authority"]) == (True, "controlling")
    assert inside["authority_scope"] == ["mep"] and not inside["downgraded_by_scope"]
    outside = recorded("Dewatering plan")
    assert (outside["controlling"], outside["contextual_authority"]) == (False, "supporting")
    assert outside["evidence_role"] == "subject" and outside["downgraded_by_scope"] is True
    assert outside["contextual_basis"]["rule"] == "request_out_of_scope"
    unknown = recorded("Open items")
    assert unknown["contextual_basis"]["rule"] == "request_scope_unknown"
    assert unknown["controlling"] is False
    # In scope by the question, out of scope by the cited passage itself.
    _decide(
        scene,
        "E-1",
        AssociationClass.PRIMARY,
        Authority.CONTROLLING,
        authority_scope=("dewatering",),
    )
    appendix = recorded("Dewatering wells")
    assert appendix["contextual_basis"]["rule"] == "passage_out_of_scope"
    assert appendix["controlling"] is False

"""WP-PDI-5: the family and relation pass and the two reads against a live server.

The `database` tier, on a disposable head-migrated clone: real admission (the
WP-PDI-1/2 service over a synthetic files workspace), the real derivation pass
over `SqlProjectDocumentRelations`, then `project_documents.family` / `.related`
through `ProjectDocumentReads` on one transaction. Every name, id, eTag and
passage here is SYNTHETIC.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, insert, select, update

from my_pa.application import project_document_relation_reads as relation_reads
from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError
from my_pa.application.project_document_reads import (
    CoverageRequest,
    FamilyRequest,
    ProjectDocumentReads,
    RelatedRequest,
)
from my_pa.application.project_document_relation_reads import NativeAccess
from my_pa.application.project_document_relations import (
    ProjectDocumentRelationPass,
    RelationSettings,
    StoredOutcome,
    unit_hash,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_documents.classification import Passage
from my_pa.domain.project_documents.reads import EvidenceKind
from my_pa.domain.project_documents.relations import (
    CONTENT_METHODS,
    Coverage,
    Derivation,
    EndpointKind,
    derive,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from my_pa.infrastructure.persistence.tables import (
    commitments,
    project_document_family_members,
    project_document_relations,
    tasks,
)
from tests import pdi_publication_samples as samples
from tests.database.test_commitment_entity_counterparty import seed_counterparty_entity
from tests.database.test_project_document_reads import (
    ALL,
    CONTENT,
    ENRICHED,
    ENRICHMENT,
    INDEX,
    SECOND_ROOT,
    SHARED,
    SHARED_ITEMS,
    TEAM,
    TEAM_ITEMS,
    _second_scene,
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


NOW: Final = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)
WHEN: Final = datetime(2026, 12, 1, tzinfo=UTC)
SAME_BYTES: Final = "d" * 64

P1_TEXT: Final = (("page:1", "Sheet E-101 Panel schedule for lighting circuits."),)
D1_TEXT: Final = (
    ("page:1", "Site drawing general notes."),
    ("page:2", "Grading."),
    ("page:3", "Paving."),
    ("page:4", "Refer to Sheet E-101 for the panel feeds."),
)
E1_TEXT: Final = (("page:1", "Electrical bid leveling for switchgear."),)


def _publish(
    scene: Scene, *, team: tuple[Item, ...] = TEAM_ITEMS, observed: str = "2026-12-01T00:00:00Z"
) -> str:
    project = scene.project
    idx = project.index(two_libraries(team, SHARED_ITEMS), observed=observed)
    enr = project.enrichment(ENRICHED, dependency=idx, observed=observed)
    project.point(INDEX, idx)
    project.point(ENRICHMENT, enr)
    objects = [
        project.content_object("Team", "P-1", "etag-p1", P1_TEXT),
        project.content_object("Team", "D-1", "etag-d1", D1_TEXT),
        project.content_object("Team", "E-1", "etag-e1", E1_TEXT),
        project.content_object(
            "Team", "SAME", "etag-same-team", (("page:1", "Copy."),), source_sha256=SAME_BYTES
        ),
        project.content_object(
            "Shared", "SAME", "etag-same-shared", (("page:1", "Copy."),), source_sha256=SAME_BYTES
        ),
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    return idx


def _ready(scene: Scene) -> None:
    _publish(scene)
    scene.register(enable=ALL)
    assert scene.settle()["index_admitted"] == 1


def _pass(engine: Engine, **settings: Any) -> ProjectDocumentRelationPass:  # noqa: ANN401
    @contextmanager
    def session() -> Iterator[SqlProjectDocumentRelations]:
        with engine.begin() as connection:
            yield SqlProjectDocumentRelations(connection)

    return ProjectDocumentRelationPass(
        session=session,
        settings=RelationSettings(enabled=True, **settings),
        clock=lambda: NOW,
    )


def _cite(ids: Sequence[str]) -> Mapping[str, str | None]:
    return {record_id: f"[{record_id} | task_synthetic]" for record_id in ids}


def _call(
    scene: Scene,
    method: str,
    request: object,
    *,
    native: NativeAccess | None = None,
) -> Any:  # noqa: ANN401
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentRelations(connection),
            principal_id=PRINCIPAL,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            relations=SqlProjectDocumentRelations(connection),
            native=native,
        )
        return getattr(reads, method)(request)


def _related(scene: Scene, drive: str, item: str, **fields: object) -> dict[str, Any]:
    native = fields.pop("native", None)
    request = RelatedRequest.build(
        project_id=scene.project_id, drive_id=drive, item_id=item, **fields
    )
    result: dict[str, Any] = _call(
        scene,
        "related",
        request,
        native=native,  # type: ignore[arg-type]
    )
    return result


def _others(result: Mapping[str, Any]) -> set[tuple[str, str, str]]:
    return {
        (
            row["relation_type"],
            row["other"].get("item_id") or row["other"].get("record_id") or row["other"]["role"],
            row["status"],
        )
        for row in result["related"]
    }


def _task(engine: Engine, project_id: str, title: str) -> str:
    task_id = issue_identifier(IdKind.TASK)
    with engine.begin() as connection:
        connection.execute(
            insert(tasks).values(
                task_id=task_id,
                principal_id=PRINCIPAL,
                title=title,
                origin_kind="direct_principal",
                project_id=project_id,
                opened_at=WHEN,
                created_at=WHEN,
                updated_at=WHEN,
            )
        )
    return task_id


# --- the pass ---------------------------------------------------------------------------------


def test_the_reads_say_not_built_until_a_pass_then_serve_typed_relations(scene: Scene) -> None:
    _ready(scene)
    before = _related(scene, TEAM, "P-1")
    assert before["readiness"] == "relations_not_built"
    report = _pass(scene.engine).run(PRINCIPAL)
    assert report.outcome == "done"
    assert report.outcomes == {scene.project_id: "derived"}
    related = _related(scene, TEAM, "P-1")
    assert related["readiness"] == "ready"
    assert ("references_document", "D-1", "candidate") in _others(related)
    for row in related["related"]:
        assert row["authority"] == "not_an_approval"
        assert all("quote" not in ref for ref in row["evidence"])
    family = _call(
        scene,
        "family",
        FamilyRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-1"),
    )
    assert family["readiness"] == "ready"
    (summary,) = family["families"]
    assert summary["key"] == {"kind": "drawing_number", "value": "E101"}
    assert summary["latest"] is None and summary["controlling"] is None
    (member,) = family["members"]
    assert member["membership"]["status"] == "candidate"
    assert member["membership"]["reason"] == "content_and_name_agree"
    assert member["membership"]["basis"] == "content_and_name_identifier"
    assert member["formal_issue"] == "unknown" and member["execution"] == "unknown"
    coverage = _call(scene, "coverage", CoverageRequest.build(project_id=scene.project_id))
    assert coverage["relation_readiness"] == "ready"


def test_equal_bytes_are_a_verified_duplicate_never_a_family(scene: Scene) -> None:
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    related = _related(scene, TEAM, "SAME")
    assert _others(related) == {("duplicate_bytes", "SAME", "verified")}
    (row,) = related["related"]
    assert row["other"]["drive_id"] == SHARED
    assert row["status_reason"] == "equal_sha256_not_same_authority"
    family = _call(
        scene,
        "family",
        FamilyRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="SAME"),
    )
    assert family["families"] == [] and family["members"] == []


def test_an_unchanged_pass_writes_nothing_and_rebuild_rederives(scene: Scene) -> None:
    _ready(scene)
    service = _pass(scene.engine)
    service.run(PRINCIPAL)
    with scene.engine.connect() as connection:
        first = connection.execute(
            select(func.count()).select_from(project_document_relations)
        ).scalar_one()
    assert first > 0
    assert service.run(PRINCIPAL).outcomes == {scene.project_id: "unchanged"}
    assert service.run(PRINCIPAL, force=True).outcomes == {scene.project_id: "derived"}
    with scene.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_relations)
            ).scalar_one()
            == first
        )
    dry = service.run(PRINCIPAL, dry_run=True, force=True)
    assert dry.dry_run and dry.outcomes == {scene.project_id: "derived"}
    (status,) = service.status(PRINCIPAL)
    assert status["readiness"] == "ready" and status["passes"] == 3


def test_a_version_change_is_stale_at_once_in_reads(scene: Scene) -> None:
    """D-1 moves to a new eTag: no pass has run, its relation is stale immediately."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    team = tuple(
        Item(i.item_id, i.path, "etag-d1b", kind=i.kind) if i.item_id == "D-1" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    current = _related(scene, TEAM, "P-1")
    assert ("references_document", "D-1", "candidate") not in _others(current)
    stale = _related(scene, TEAM, "P-1", statuses=["stale"], current_only=False)
    (row,) = [r for r in stale["related"] if r["other"].get("item_id") == "D-1"]
    assert row["status"] == "stale"
    assert row["stored_status"] == "candidate"
    assert row["status_reason"] == "endpoint_version_changed"
    # The next complete pass stores it stale (never deleted) and derives the new version.
    _pass(scene.engine).run(PRINCIPAL)
    with scene.engine.connect() as connection:
        stored = {
            (r.source_version, r.status)
            for r in connection.execute(
                select(project_document_relations).where(
                    project_document_relations.c.source_item_id == "D-1"
                )
            )
        }
    assert ("etag-d1", "stale") in stored


def test_a_withheld_item_hides_its_relations_from_every_read(scene: Scene) -> None:
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "D-1", "access_revoked")
    for statuses in (None, ["candidate", "verified", "rejected", "stale"]):
        found = _related(scene, TEAM, "P-1", statuses=statuses, current_only=False)
        assert all(r["other"].get("item_id") != "D-1" for r in found["related"])


def test_native_records_link_only_within_the_project_and_are_never_counted_elsewhere(
    scene: Scene, tmp_path: Path
) -> None:
    _ready(scene)
    other = _second_scene(scene, tmp_path)
    mine = _task(scene.engine, scene.project_id, "Update Panel Schedule E-101.pdf feeds")
    theirs = _task(scene.engine, other.project_id, "Update Panel Schedule E-101.pdf feeds")
    with scene.engine.connect() as connection:
        before = {
            tuple(row)
            for row in connection.execute(select(tasks.c.task_id, tasks.c.version, tasks.c.state))
        }
    _pass(scene.engine).run(PRINCIPAL)
    native = NativeAccess(frozenset({EndpointKind.TASK}), _cite)
    related = _related(scene, TEAM, "P-1", native=native)
    records = {r["other"].get("record_id") for r in related["related"]}
    assert mine in records
    assert theirs not in records
    with scene.engine.connect() as connection:
        stored = connection.execute(
            select(func.count())
            .select_from(project_document_relations)
            .where(project_document_relations.c.source_record_id == theirs)
            .where(project_document_relations.c.project_id == scene.project_id)
        ).scalar_one()
        after = {
            tuple(row)
            for row in connection.execute(select(tasks.c.task_id, tasks.c.version, tasks.c.state))
        }
    assert stored == 0
    assert after == before  # no native record was created, changed or closed
    # Without the caller's grant for the kind, the row is not read at all.
    ungranted = NativeAccess(frozenset(), _cite)
    for access in (None, ungranted):
        shown = _related(scene, TEAM, "P-1", native=access)
        assert mine not in {r["other"].get("record_id") for r in shown["related"]}
    # The task moves to the other project: hidden, not stale, and not counted.
    with scene.engine.begin() as connection:
        connection.execute(
            update(tasks).where(tasks.c.task_id == mine).values(project_id=other.project_id)
        )
    for statuses in (None, ["candidate", "verified", "rejected", "stale"]):
        moved = _related(scene, TEAM, "P-1", native=native, statuses=statuses, current_only=False)
        assert mine not in {r["other"].get("record_id") for r in moved["related"]}
        assert theirs not in repr(moved)


def test_disabled_content_hides_passage_evidenced_rows(scene: Scene) -> None:
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=False)
    found = _related(
        scene,
        TEAM,
        "P-1",
        statuses=["candidate", "verified", "rejected", "stale"],
        current_only=False,
    )
    captured = EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED.value
    assert all(r["evidence_kind"] != captured for r in found["related"])
    assert all(r["other"].get("item_id") != "D-1" for r in found["related"])


def test_no_row_is_ever_deleted_by_a_pass(scene: Scene) -> None:
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    with scene.engine.connect() as connection:
        members = connection.execute(
            select(func.count()).select_from(project_document_family_members)
        ).scalar_one()
        relations = connection.execute(
            select(func.count()).select_from(project_document_relations)
        ).scalar_one()
    team = tuple(i for i in TEAM_ITEMS if i.item_id != "P-1")
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    _pass(scene.engine).run(PRINCIPAL)
    with scene.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_family_members)
            ).scalar_one()
            == members
        )
        statuses = set(
            connection.execute(select(project_document_family_members.c.status)).scalars()
        )
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_relations)
            ).scalar_one()
            >= relations
        )
        gone = set(
            connection.execute(
                select(
                    project_document_relations.c.status, project_document_relations.c.status_reason
                ).where(
                    (project_document_relations.c.source_item_id == "P-1")
                    | (project_document_relations.c.target_item_id == "P-1")
                )
            ).tuples()
        )
    assert "stale" in statuses
    assert gone == {("stale", "no_longer_derived")}


# --- review cycle 2 ---------------------------------------------------------------------------


def _family(scene: Scene, **fields: object) -> dict[str, Any]:
    request = FamilyRequest.build(project_id=scene.project_id, **fields)
    result: dict[str, Any] = _call(scene, "family", request)
    return result


def test_a_family_id_resolves_only_through_a_visible_member(scene: Scene) -> None:
    """MAJOR-1: withholding the only member makes the family exactly as unknown as a
    never-issued id; no key, no count."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    (summary,) = _family(scene, drive_id=TEAM, item_id="P-1")["families"]
    family_id = summary["family_id"]
    by_id = _family(scene, family_id=family_id)
    assert [m["item_id"] for m in by_id["members"]] == ["P-1"]
    assert by_id["families"][0]["key"] == {"kind": "drawing_number", "value": "E101"}
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "P-1", "access_revoked")
    errors = []
    for probe in (family_id, "fam_" + "0" * 32):
        with pytest.raises(NotFoundError) as caught:
            _family(scene, family_id=probe)
        errors.append((type(caught.value), caught.value.safe_details, str(caught.value)))
    assert errors[0] == errors[1]


def test_a_content_based_family_key_is_hidden_while_content_is_off(scene: Scene) -> None:
    """MAJOR-1: P-1's membership rests on its passages too; with CONTENT off it is
    not read, and the family resolves to nothing."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    (summary,) = _family(scene, drive_id=TEAM, item_id="P-1")["families"]
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=False)
    assert _family(scene, drive_id=TEAM, item_id="P-1")["families"] == []
    with pytest.raises(NotFoundError):
        _family(scene, family_id=summary["family_id"])


def test_related_pages_follow_the_order_without_repeats(scene: Scene) -> None:
    _ready(scene)
    for n in range(3):
        _task(scene.engine, scene.project_id, f"Check Panel Schedule E-101.pdf item {n}")
    _pass(scene.engine).run(PRINCIPAL)
    native = NativeAccess(frozenset({EndpointKind.TASK}), _cite)
    full = [r["relation_id"] for r in _related(scene, TEAM, "P-1", native=native)["related"]]
    assert len(full) >= 4
    seen: list[str] = []
    cursor = None
    while True:
        page = _related(scene, TEAM, "P-1", native=native, limit=1, cursor=cursor)
        seen.extend(r["relation_id"] for r in page["related"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == full


def test_a_commitment_in_the_project_is_linked_and_gated_by_its_read(scene: Scene) -> None:
    _ready(scene)
    entity = seed_counterparty_entity(scene.engine, PRINCIPAL)
    commitment_id = issue_identifier(IdKind.COMMITMENT)
    with scene.engine.begin() as connection:
        connection.execute(
            insert(commitments).values(
                commitment_id=commitment_id,
                principal_id=PRINCIPAL,
                counterparty_entity_id=entity,
                direction="owed_to_principal",
                summary="Send the updated Panel Schedule E-101.pdf",
                origin_evidence_ref="Synthetic origin.",
                project_id=scene.project_id,
                opened_at=WHEN,
                created_at=WHEN,
                updated_at=WHEN,
            )
        )
    _pass(scene.engine).run(PRINCIPAL)
    granted = NativeAccess(frozenset({EndpointKind.COMMITMENT}), _cite)
    shown = _related(scene, TEAM, "P-1", native=granted)
    assert ("references_document", commitment_id, "candidate") in _others(shown)
    ungranted = NativeAccess(frozenset(), _cite)
    hidden = _related(scene, TEAM, "P-1", native=ungranted)
    assert commitment_id not in repr(hidden)


def test_a_content_change_at_the_same_etag_is_not_unchanged(scene: Scene) -> None:
    """MAJOR-4: the probe digests the guarded content object versions, so a
    re-extraction of the same eTag is derived again, not skipped."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    assert _pass(scene.engine).run(PRINCIPAL).outcomes == {scene.project_id: "unchanged"}
    first = scene.head(CONTENT)
    redone = scene.project.content_object(
        "Team",
        "P-1",
        "etag-p1",
        (("page:1", "Sheet E-101 Panel schedule. Revision 3"),),
        extractor="synthetic-extractor-2",
    )
    following = scene.project.content(
        [redone.upsert()], [redone], index=scene.head(INDEX), predecessor=first
    )
    scene.project.point(CONTENT, following, previous=first)
    assert scene.settle()["content_admitted"] == 1
    assert _pass(scene.engine).run(PRINCIPAL).outcomes == {scene.project_id: "derived"}


def test_a_family_counts_only_its_visible_members(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MAJOR-1: a withheld member is never read, so it never makes a summary
    `members_truncated`, and is never listed."""
    extra = Item("P-2", "Team/Electrical/Panel Schedule E-101 Rev 2.pdf", "etag-p2")
    _publish(scene, team=(*TEAM_ITEMS, extra))
    scene.register(enable=ALL)
    assert scene.settle()["index_admitted"] == 1
    _pass(scene.engine).run(PRINCIPAL)
    (summary,) = _family(scene, drive_id=TEAM, item_id="P-1")["families"]
    both = _family(scene, family_id=summary["family_id"])
    assert {m["item_id"] for m in both["members"]} == {"P-1", "P-2"}
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "P-2", "access_revoked")
    monkeypatch.setattr(relation_reads, "SUMMARY_MEMBERS", 1)
    shown = _family(scene, family_id=summary["family_id"])
    assert [m["item_id"] for m in shown["members"]] == ["P-1"]
    assert shown["families"][0]["members_truncated"] is False


def test_an_unchanged_project_reads_no_text(scene: Scene) -> None:
    """MAJOR-4: the second pass answers from the probe alone."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    calls: list[str] = []

    class Spy(SqlProjectDocumentRelations):
        def head_passages(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append("head_passages")
            return super().head_passages(*args, **kwargs)

        def document_passages(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append("document_passages")
            return super().document_passages(*args, **kwargs)

        def native_texts(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            calls.append("native_texts")
            return super().native_texts(*args, **kwargs)

    @contextmanager
    def session() -> Iterator[SqlProjectDocumentRelations]:
        with scene.engine.begin() as connection:
            yield Spy(connection)

    spied = ProjectDocumentRelationPass(
        session=session, settings=RelationSettings(enabled=True), clock=lambda: NOW
    )
    assert spied.run(PRINCIPAL).outcomes == {scene.project_id: "unchanged"}
    assert calls == []
    _task(scene.engine, scene.project_id, "A new task naming nothing")
    assert spied.run(PRINCIPAL).outcomes == {scene.project_id: "derived"}
    assert calls == ["head_passages", "document_passages", "native_texts"]


def _stored(scene: Scene, item: str) -> dict[str, tuple[str, str]]:
    with scene.engine.connect() as connection:
        return {
            r.relation_id: (r.status, r.status_reason)
            for r in connection.execute(
                select(project_document_relations).where(
                    (project_document_relations.c.source_item_id == item)
                    | (project_document_relations.c.target_item_id == item)
                )
            )
        }


def _live(scene: Scene) -> dict[str, tuple[str, str]]:
    with scene.engine.connect() as connection:
        return {
            r.relation_id: (r.status, r.status_reason)
            for r in connection.execute(
                select(project_document_relations).where(
                    project_document_relations.c.status.in_(("candidate", "verified"))
                )
            )
        }


def test_a_document_past_a_small_window_settles_whole(scene: Scene) -> None:
    """WP-PDI-24 (was MINOR 1's cut): a window smaller than D-1 no longer cuts it; its
    body reference on page 4 is still derived and the sweep is complete."""
    _ready(scene)
    report = _pass(scene.engine, max_chars_per_document=30).run(PRINCIPAL)
    assert report.outcomes == {scene.project_id: "derived"}
    assert "documents_content_cut" not in report.counts
    d1 = {status for status, _ in _stored(scene, "D-1").values()}
    assert "candidate" in d1
    assert ("references_document", "D-1", "candidate") in _others(_related(scene, TEAM, "P-1"))


def test_a_paced_sweep_resumes_and_settles_what_one_pass_would(scene: Scene) -> None:
    """WP-PDI-24: one version per pass; the same-digest pass after a partial one
    resumes (never `unchanged`) until the sweep is complete."""
    _ready(scene)
    _task(scene.engine, scene.project_id, "Update Panel Schedule E-101.pdf feeds")
    whole = _pass(scene.engine)
    whole.run(PRINCIPAL)
    expected = _live(scene)
    paced = _pass(scene.engine, max_documents=1, max_native_per_kind=1)
    outcomes = [paced.run(PRINCIPAL, force=True).outcomes[scene.project_id]]
    block = _call(scene, "coverage", CoverageRequest.build(project_id=scene.project_id))[
        "relations"
    ]
    assert block["readiness"] == "ready" and block["sweep"] == "resuming"
    assert block["documents_settled"] == 1
    assert block["documents_total"] > 1 and block["native_records_total"] >= 1
    while outcomes[-1] == "resuming" and len(outcomes) < 30:
        outcomes.append(paced.run(PRINCIPAL).outcomes[scene.project_id])
    assert outcomes[0] == "resuming" and outcomes[-1] == "derived"
    assert "unchanged" not in outcomes
    assert len(outcomes) >= 3
    assert _live(scene) == expected
    assert paced.run(PRINCIPAL).outcomes == {scene.project_id: "unchanged"}
    (status,) = paced.status(PRINCIPAL)
    assert status["sweep"] == "complete" and status["documents_remaining"] == 0


def test_a_truncated_unchanged_state_is_resumed_not_skipped(scene: Scene) -> None:
    """The production shape: `unchanged` + `truncated` at the probe's digest."""
    _ready(scene)
    service = _pass(scene.engine)
    service.run(PRINCIPAL)
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentRelations(connection)
        probe = store.probe(PRINCIPAL, scene.project_id, window=service.settings.window_key())
        store.record_pass(
            PRINCIPAL,
            scene.project_id,
            now=NOW,
            outcome="unchanged",
            success=True,
            input_digest=probe.digest,
            counts={"documents": len(probe.documents), "native_records": 0},
            truncated=True,
            duration_ms=1,
        )
    report = service.run(PRINCIPAL)
    assert report.outcomes == {scene.project_id: "derived"}
    counts = report.project_counts[scene.project_id]
    assert counts["documents_scanned"] == counts["documents"]
    assert counts["sweep_restarted"] == 1
    (status,) = service.status(PRINCIPAL)
    assert status["truncated"] is False and status["last_outcome"] == "derived"


def test_rows_outside_the_window_keep_their_state(scene: Scene) -> None:
    """A pass answers only for its layout and its window: a version not read keeps
    its content rows, live, until the window that reads it."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    before = _stored(scene, "D-1")
    assert any(status == "candidate" for status, _ in before.values())
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentRelations(connection)
        probe = store.probe(PRINCIPAL, scene.project_id, window="t")
        coverage = Coverage(
            documents=frozenset(d.key for d in probe.documents),
            natives=frozenset((n.kind, n.record_id or "") for n in probe.natives),
        )
        empty = Derivation(relations=(), members=(), counts={})
        store.apply(PRINCIPAL, scene.project_id, empty, NOW, coverage=coverage)
    with scene.engine.connect() as connection:
        rows = {
            r.relation_id: (r.method, r.status)
            for r in connection.execute(
                select(project_document_relations).where(
                    project_document_relations.c.source_item_id == "D-1"
                )
            )
        }
    content = {k: status for k, (method, status) in rows.items() if method in CONTENT_METHODS}
    assert content
    assert all(status == before[k][0] == "candidate" for k, status in content.items())


def test_heads_and_whole_passages_stream_in_the_probe_order(scene: Scene) -> None:
    _ready(scene)
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentRelations(connection)
        probe = store.probe(PRINCIPAL, scene.project_id, window="t")
        heads = dict(
            store.head_passages(
                PRINCIPAL, scene.project_id, probe.documents, content_keys=probe.content_keys
            )
        )
        rows = list(
            store.document_passages(
                PRINCIPAL, scene.project_id, probe.documents, content_keys=probe.content_keys
            )
        )
    d1 = (TEAM, "D-1")
    assert [p.ordinal for p in heads[d1]] == sorted(p.ordinal for p in heads[d1])
    assert len(heads[d1]) == 3
    whole = [p for key, p in rows if key == d1]
    assert len(whole) == 4 and whole[-1].text == "Refer to Sheet E-101 for the panel feeds."
    order = [d.key for d in probe.documents]
    seen = [key for key, _ in rows]
    assert seen == sorted(seen, key=order.index)


def test_a_native_record_is_read_whole(scene: Scene) -> None:
    """WP-PDI-24: a task's name of a file past the old per-record cut still links."""
    _ready(scene)
    padding = "Coordination note. " * 40
    mine = _task(scene.engine, scene.project_id, f"{padding}Update Panel Schedule E-101.pdf feeds")
    _pass(scene.engine, max_native_chars=200).run(PRINCIPAL)
    with scene.engine.connect() as connection:
        found = connection.execute(
            select(func.count())
            .select_from(project_document_relations)
            .where(project_document_relations.c.source_record_id == mine)
        ).scalar_one()
    assert found == 1


def test_apply_refreshes_changed_rows_and_revives_a_rederived_one(scene: Scene) -> None:
    """MINOR 3/4: evidence and confidence follow the derivation; a stale row that is
    derived again is live again (looked up by id, not loaded with every row)."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentRelations(connection)
        probe = store.probe(PRINCIPAL, scene.project_id, window="t")
        texts: dict[tuple[str, str], list[Passage]] = {}
        for key, passage in store.document_passages(
            PRINCIPAL, scene.project_id, probe.documents, content_keys=probe.content_keys
        ):
            texts.setdefault(key, []).append(passage)
    documents = [replace(d, passages=tuple(texts.get(d.key, ()))) for d in probe.documents]
    derivation = derive(scene.project_id, documents)
    complete = Coverage(
        documents=frozenset(d.key for d in documents),
        scanned_documents=frozenset(d.key for d in documents),
    )
    changed = Derivation(
        relations=tuple(
            replace(r, confidence=0.11, evidence=({"segment": "name"},))
            for r in derivation.relations
        ),
        members=derivation.members,
        counts=derivation.counts,
    )
    with scene.engine.begin() as connection:
        counts = SqlProjectDocumentRelations(connection).apply(
            PRINCIPAL, scene.project_id, changed, NOW, coverage=complete
        )
    assert counts["relations_refreshed"] == len(derivation.relations)
    with scene.engine.connect() as connection:
        stored = list(connection.execute(select(project_document_relations)))
    assert {float(r.confidence) for r in stored} == {0.11}
    assert all(r.evidence == [{"segment": "name"}] for r in stored)
    empty = Derivation(relations=(), members=(), counts={})
    with scene.engine.begin() as connection:
        SqlProjectDocumentRelations(connection).apply(
            PRINCIPAL, scene.project_id, empty, NOW, coverage=complete
        )
    assert set(_stored(scene, "P-1").values()) <= {("stale", "no_longer_derived")}
    with scene.engine.begin() as connection:
        SqlProjectDocumentRelations(connection).apply(
            PRINCIPAL, scene.project_id, derivation, NOW, coverage=complete
        )
    assert all(status != "stale" for status, _ in _stored(scene, "P-1").values())


def test_another_principal_sees_and_derives_nothing(scene: Scene) -> None:
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    request = RelatedRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-1")
    with pytest.raises(NotFoundError), scene.engine.begin() as connection:
        ProjectDocumentReads(
            SqlProjectDocumentRelations(connection),
            principal_id=OTHER,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            relations=SqlProjectDocumentRelations(connection),
            native=None,
        ).related(request)
    assert _pass(scene.engine).run(OTHER).outcome == "no_projects"
    with scene.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count())
                .select_from(project_document_relations)
                .where(project_document_relations.c.principal_id == OTHER)
            ).scalar_one()
            == 0
        )


# --- measurements (synthetic; printed, not asserted) -------------------------------------------


def test_derivation_and_read_timings_are_reported(scene: Scene) -> None:
    _ready(scene)
    started = time.perf_counter()
    _pass(scene.engine).run(PRINCIPAL)
    derived = time.perf_counter() - started
    started = time.perf_counter()
    _related(scene, TEAM, "P-1")
    read = time.perf_counter() - started
    print(f"pdi5 small scene: derive {derived * 1000:.1f} ms, related {read * 1000:.1f} ms")


FAMILY_TEAM: Final = (
    *TEAM_ITEMS,
    Item("P-2", "Team/Electrical/Panel Schedule E-101 Rev 2.pdf", "etag-p2"),
)


def _paged_project(scene: Scene, root: str | None = None) -> None:
    _publish(scene, team=FAMILY_TEAM)
    if root is None:
        scene.register(enable=ALL)
    else:
        scene.service.register(PRINCIPAL, scene.project_id, workspace_id="mcp", project_root=root)
        for kind in ALL:
            scene.service.set_enabled(PRINCIPAL, scene.project_id, kind, enabled=True)
    assert scene.settle()["index_admitted"] == 1
    for n in range(3):
        _task(scene.engine, scene.project_id, f"Check Panel Schedule E-101.pdf item {n}")


def _rebind(token: str) -> str:
    """The same position and check under another binding: a forged continuation."""
    raw = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    raw["b"] = "0" * len(raw["b"])
    return base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")


def test_family_and_related_cursors_are_bound_to_their_project(
    scene: Scene, tmp_path: Path
) -> None:
    """WP-PDI-7 (PLAT-17): a family or related continuation never crosses a project,
    and an edited or cut one is refused."""
    _paged_project(scene)
    del tmp_path
    workspace = scene.workspace  # one `mcp` workspace, two roots (as `_second_scene`)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(samples, "SYNTHETIC_ROOT", SECOND_ROOT)
        project = SyntheticProject(workspace, _project(scene.engine))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    other = Scene(
        scene.engine,
        workspace,
        project,
        clock,
        store,
        _service(scene.engine, store, clock),  # type: ignore[arg-type]
    )
    _paged_project(other, SECOND_ROOT)
    _pass(scene.engine).run(PRINCIPAL)
    native = NativeAccess(frozenset({EndpointKind.TASK}), _cite)

    family = _family(scene, drive_id=TEAM, item_id="P-1", limit=1)["next_cursor"]
    related = _related(scene, TEAM, "P-1", native=native, limit=1)["next_cursor"]
    assert family is not None and related is not None
    # Another project of the same Principal, with the same drive and item ids.
    with pytest.raises(ConflictError):
        _family(other, drive_id=TEAM, item_id="P-1", limit=1, cursor=family)
    with pytest.raises(ConflictError):
        _related(other, TEAM, "P-1", native=native, limit=1, cursor=related)
    # A forged binding fails the token's own check; a cut or edited token is malformed.
    with pytest.raises(InvalidRequestError):
        _family(scene, drive_id=TEAM, item_id="P-1", limit=1, cursor=_rebind(family))
    with pytest.raises(InvalidRequestError):
        _related(scene, TEAM, "P-1", native=native, limit=1, cursor=_rebind(related))
    for cut in (family[:-3], family[:-3] + "AAA"):
        with pytest.raises(InvalidRequestError):
            _family(scene, drive_id=TEAM, item_id="P-1", limit=1, cursor=cut)
    for cut in (related[:-3], related[:-3] + "AAA"):
        with pytest.raises(InvalidRequestError):
            _related(scene, TEAM, "P-1", native=native, limit=1, cursor=cut)
    # The genuine continuation still works in its own project.
    assert _family(scene, drive_id=TEAM, item_id="P-1", limit=1, cursor=family)["members"]


def test_unit_failures_are_recorded_and_shown(scene: Scene) -> None:
    """WP-PDI-24: the longest outcome code passes the state's check; status names
    the failing unit by the tag the code carries."""
    _ready(scene)
    service = _pass(scene.engine, max_documents=1)
    service.run(PRINCIPAL)
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentRelations(connection)
        state = store.relation_state(PRINCIPAL, scene.project_id)
        assert state is not None and state.truncated
        probe = store.probe(PRINCIPAL, scene.project_id, window=service.settings.window_key())
        document = probe.documents[state.documents or 0]
        unit = f"{document.drive_id}/{document.item_id}"
        tag = unit_hash(unit)
        longest = StoredOutcome("unchanged", 99, tag, 9999, 9999, tag, tag).code()
        assert len(longest) == 60, longest
        assert StoredOutcome.parse(longest) == StoredOutcome(
            "unchanged", 99, tag, 9999, 9999, tag, tag
        )
        code = longest  # recorded by a failed pass: the CHECK sees the longest code
        store.record_pass(
            PRINCIPAL,
            scene.project_id,
            now=NOW,
            outcome=code,
            success=False,
            input_digest=None,
            counts={},
            truncated=False,
            duration_ms=1,
        )
    (status,) = service.status(PRINCIPAL)
    assert status["last_outcome"] == code and status["unit_failures"] == 99
    assert status["stuck_at"] == unit and status["truncated"] is True
    assert status["units_unreadable"] == 9999 + 9999


def test_a_held_version_keeps_its_rows_and_memberships(scene: Scene) -> None:
    """WP-PDI-24 (review round 4): a version whose head a pass could not read for a
    store fault is not answered for: every row and membership with it keeps state."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    r, m = project_document_relations, project_document_family_members
    with scene.engine.connect() as connection:
        drive, item = connection.execute(
            select(m.c.drive_id, m.c.item_id).where(m.c.status.in_(("candidate", "verified")))
        ).first() or ("", "")
        assert item, "the scene lays out at least one family"
        touching = {
            row.relation_id: row.status
            for row in connection.execute(
                select(r).where((r.c.source_item_id == item) | (r.c.target_item_id == item))
            )
        }
        members = {
            row.family_id: row.status
            for row in connection.execute(select(m).where(m.c.item_id == item))
        }
    assert touching and members
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentRelations(connection)
        probe = store.probe(PRINCIPAL, scene.project_id, window="t")
        keys = frozenset(d.key for d in probe.documents)
        coverage = Coverage(
            documents=keys,
            natives=frozenset((n.kind, n.record_id or "") for n in probe.natives),
            scanned_documents=keys,
            held=frozenset({(drive, item)}),
        )
        empty = Derivation(relations=(), members=(), counts={})
        store.apply(PRINCIPAL, scene.project_id, empty, NOW, coverage=coverage)
    with scene.engine.connect() as connection:
        after = {
            row.relation_id: row.status
            for row in connection.execute(select(r).where(r.c.relation_id.in_(list(touching))))
        }
        kept = {
            row.family_id: row.status
            for row in connection.execute(select(m).where(m.c.item_id == item))
        }
    assert after == touching
    assert kept == members


def test_a_held_versions_rows_are_not_refreshed(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP-PDI-24 (review round 5): the layout ran without the held version's head,
    so a re-derived row with it at either end keeps its stored state (a verified
    row is not refreshed back to candidate)."""
    _ready(scene)
    _pass(scene.engine).run(PRINCIPAL)
    r, m = project_document_relations, project_document_family_members
    with scene.engine.connect() as connection:
        drive, item = connection.execute(
            select(m.c.drive_id, m.c.item_id).where(m.c.status == "candidate")
        ).first() or ("", "")
    assert item
    touching = (r.c.source_item_id == item) | (r.c.target_item_id == item)
    with scene.engine.begin() as connection:
        connection.execute(update(r).where(touching).values(status="verified"))
        connection.execute(update(m).where(m.c.item_id == item).values(status="verified"))
    original = SqlProjectDocumentRelations.head_passages

    def head_passages(self: SqlProjectDocumentRelations, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        documents = args[2] if len(args) > 2 else kwargs["documents"]
        if any(d.item_id == item for d in documents):
            raise RuntimeError("synthetic head row fault")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SqlProjectDocumentRelations, "head_passages", head_passages)
    report = _pass(scene.engine).run(PRINCIPAL, force=True)
    assert report.outcomes == {scene.project_id: "derived"}
    assert f"{drive}/{item}" in report.unreadable[scene.project_id]
    with scene.engine.connect() as connection:
        statuses = {
            row.relation_id: row.status for row in connection.execute(select(r).where(touching))
        }
    assert statuses and set(statuses.values()) == {"verified"}
    with scene.engine.connect() as connection:
        members = {row.status for row in connection.execute(select(m).where(m.c.item_id == item))}
    assert members == {"verified"}

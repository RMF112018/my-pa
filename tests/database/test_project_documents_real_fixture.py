"""WP-PDI-1/2: admission of the operator's staged real publication (opt-in).

Runs only when `MY_PA_PDI_FIXTURE_ROOT` names a local staged copy of a
project's `DOCUMENT_INTELLIGENCE` folder (its `registry.json`, `INDEX/` and
`ENRICHMENT/`). The test copies that folder into a temporary workspace at the
registry's own project root, registers the registry's project for a test
Principal, enables both kinds and lets the real service admit the current
pointers on an empty database: the current INDEX becomes active, and the
ENRICHMENT's exact historical INDEX dependency is admitted `dependency_only`.

No fixture byte is committed: only the aggregate counts below, which the Step 4
fixture verification recorded. Every number asserted is a count.

WP-PDI-2 chains SYNTHETIC CONTENT onto the real admission: after the real
INDEX/ENRICHMENT admit (the pinned targets above, unchanged), the second test
writes synthetic content objects -- invented passages and source hashes -- for
real current files of the *temporary copy* (ids and eTags read from the catalog
at run time, never written to source or output), and admits a two-generation
CONTENT chain. The staged source folder is only ever read.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import Engine, insert

from my_pa.application.project_documents import AdmissionSettings, ProjectDocumentAdmission
from my_pa.bootstrap.project_documents import project_document_sessions
from my_pa.contracts.ports import FileWorkspaceStore
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.inventory import ItemVersion, diff_generations
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import projects
from tests.pdi_publication_samples import StagedProject

#: Read once, at import, and removed from the environment: the settings loader
#: refuses an unknown `MY_PA_` variable, and the database fixtures load settings
#: before this test runs (the `test_lineage_benchmark` precedent).
FIXTURE_ROOT: Final = os.environ.pop("MY_PA_PDI_FIXTURE_ROOT", "")

pytestmark = [
    pytest.mark.database,
    pytest.mark.skipif(not FIXTURE_ROOT, reason="MY_PA_PDI_FIXTURE_ROOT is not set"),
]

PRINCIPAL: Final = "prn_pdirealfixture001"
T0: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

#: Historical dependency join (the producer's declared counts) and the rejoin
#: against the current INDEX, in contract category order.
DEPENDENCY_JOIN: Final = {
    "current_content": 566,
    "current_path_fallback": 89,
    "unresolved": 75,
    "stale": 28,
    "orphaned_unmatched": 4,
    "invalid": 0,
}
CURRENT_JOIN: Final = {
    "current_content": 537,
    "current_path_fallback": 85,
    "unresolved": 75,
    "stale": 59,
    "orphaned_unmatched": 6,
    "invalid": 0,
}
LIBRARIES: Final = {
    "Precon": {"items": 11924, "files": 10619, "folders": 1305, "non_live": 0, "live_files": 10619},
    "Shared": {"items": 553, "files": 391, "folders": 162, "non_live": 0, "live_files": 391},
    "Team": {"items": 1975, "files": 1426, "folders": 549, "non_live": 0, "live_files": 1426},
}
FILE_DELTAS: Final = {
    "Precon": {"added": 4, "etag_changed": 21, "path_moved": 9},
    "Shared": {"added": 9, "not_observed": 5},
    "Team": {"added": 12, "etag_changed": 23, "path_moved": 22, "not_observed": 1},
}
FOLDER_DELTAS: Final = {"Shared": {"added": 4}, "Team": {"added": 13}}


def test_the_staged_publication_admits_with_the_verified_counts(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    source = Path(FIXTURE_ROOT)
    registry = json.loads((source / "registry.json").read_bytes())
    root: str = registry["project_root"]
    project_id: str = registry["my_pa_project_id"]
    workspace = tmp_path / "workspace"
    shutil.copytree(source, workspace / root)
    with migrated_engine.begin() as connection:
        connection.execute(
            insert(projects).values(
                project_id=project_id,
                principal_id=PRINCIPAL,
                name="Fixture Project",
                state="active",
                participants=[],
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
    store = FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0)
    times = iter(T0 + timedelta(minutes=15 * n) for n in range(100))

    def stores(workspace_id: str) -> FileWorkspaceStore:
        return store

    service = ProjectDocumentAdmission(
        stores=stores,
        sessions=project_document_sessions(migrated_engine),
        settings=AdmissionSettings(),
        clock=lambda: next(times),
    )
    service.register(PRINCIPAL, project_id, workspace_id="mcp", project_root=root)
    for kind in PublicationKind:
        service.set_enabled(PRINCIPAL, project_id, kind, enabled=True)
    service.run(PRINCIPAL)
    report = service.run(PRINCIPAL).counts
    assert report["index_admitted"] == 1
    assert report["enrichment_admitted"] == 1

    status = service.status(PRINCIPAL, project_id)
    index = status.kinds[PublicationKind.INDEX]
    enrichment = status.kinds[PublicationKind.ENRICHMENT]
    assert index.readiness == "ready"
    assert enrichment.readiness == "ready"
    assert enrichment.dependency_state == "dependency_only"
    assert enrichment.dependency_publication_id != index.active_publication_id
    assert index.counts["libraries"] == LIBRARIES

    assert status.dependency_join is not None and status.current_join is not None
    assert dict(status.dependency_join.categories) == DEPENDENCY_JOIN
    assert status.dependency_join.live_files == 12417
    assert status.dependency_join.files_without_row == 11659
    assert dict(status.current_join.categories) == CURRENT_JOIN
    assert status.current_join.live_files == 12436
    assert status.current_join.files_without_row == 11680
    assert status.current_files == 12436
    assert status.presence == {"current": 14452}

    with migrated_engine.connect() as connection:
        catalog = SqlProjectDocumentStore(connection)
        dependency = catalog.admission(
            PRINCIPAL,
            project_id,
            PublicationKind.INDEX,
            enrichment.dependency_publication_id or "",
        )
        assert dependency is not None and index.active_admission_id is not None

        def versions(admission_id: str) -> dict[tuple[str, str], ItemVersion]:
            return {
                (row.drive_id, row.item_id): ItemVersion(
                    row.library_side,
                    row.item_kind,
                    row.match_status == "LIVE",
                    row.source_etag,
                    row.size_bytes,
                    row.tree_path,
                )
                for row in catalog.observations_of(PRINCIPAL, project_id, admission_id)
            }

        diff = diff_generations(
            versions(dependency.admission_id), versions(index.active_admission_id)
        )
    assert diff.counts(item_kind="file") == FILE_DELTAS
    assert diff.counts(item_kind="folder") == FOLDER_DELTAS


def test_synthetic_content_chains_onto_the_staged_publication(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """Synthetic CONTENT over the real current and historical INDEX (counts only)."""
    source = Path(FIXTURE_ROOT)
    registry = json.loads((source / "registry.json").read_bytes())
    root: str = registry["project_root"]
    project_id: str = registry["my_pa_project_id"]
    workspace = tmp_path / "workspace"
    shutil.copytree(source, workspace / root)
    with migrated_engine.begin() as connection:
        connection.execute(
            insert(projects).values(
                project_id=project_id,
                principal_id=PRINCIPAL,
                name="Fixture Project",
                state="active",
                participants=[],
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
    store = FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0)
    times = iter(T0 + timedelta(minutes=15 * n) for n in range(100))
    service = ProjectDocumentAdmission(
        stores=lambda _: store,
        sessions=project_document_sessions(migrated_engine),
        settings=AdmissionSettings(),
        clock=lambda: next(times),
    )
    service.register(PRINCIPAL, project_id, workspace_id="mcp", project_root=root)
    for kind in PublicationKind:
        service.set_enabled(PRINCIPAL, project_id, kind, enabled=True)
    service.run(PRINCIPAL)
    service.run(PRINCIPAL)
    status = service.status(PRINCIPAL, project_id)
    index = status.kinds[PublicationKind.INDEX]
    enrichment = status.kinds[PublicationKind.ENRICHMENT]
    assert status.kinds[PublicationKind.CONTENT].pointer_state.value == "not_published"
    active, historical = index.active_admission_id, enrichment.dependency_publication_id
    assert active is not None and historical is not None

    with migrated_engine.connect() as connection:
        catalog = SqlProjectDocumentStore(connection)
        dependency = catalog.admission(PRINCIPAL, project_id, PublicationKind.INDEX, historical)
        assert dependency is not None
        sides = {lib["drive_id"]: side for side, lib in registry["libraries"].items()}

        def files(admission_id: str) -> dict[tuple[str, str], str]:
            return {
                (row.drive_id, row.item_id): row.source_etag
                for row in catalog.observations_of(PRINCIPAL, project_id, admission_id)
                if row.item_kind == "file" and row.match_status == "LIVE" and row.source_etag
            }

        now, then = files(active), files(dependency.admission_id)
    current = sorted(now)[:3]
    changed = sorted(key for key in then if key in now and then[key] != now[key])[:1]
    assert len(current) == 3 and len(changed) == 1

    staged = StagedProject(workspace / root)
    staged.read_index(index.active_publication_id or "")
    staged.read_index(historical)
    fresh = [
        staged.content_object(
            sides[drive], item, now[(drive, item)], (("page:1", "Synthetic passage."),)
        )
        for drive, item in current
    ]
    stale_drive, stale_item = changed[0]
    stale = staged.content_object(
        sides[stale_drive], stale_item, then[(stale_drive, stale_item)], (("p", "Old text."),)
    )
    c1 = staged.content([o.upsert() for o in fresh], fresh, index=index.active_publication_id or "")
    c2 = staged.content(
        [stale.upsert(), fresh[0].invalidate("synthetic")],
        [stale],
        index=historical,
        predecessor=c1,
    )
    staged.point(PublicationKind.CONTENT, c2, previous=c1)
    service.run(PRINCIPAL)
    report = service.run(PRINCIPAL).counts
    assert report["content_admitted"] == 1

    after = service.status(PRINCIPAL, project_id)
    content = after.content
    assert content is not None
    assert (
        content.chain_depth,
        content.objects,
        content.objects_valid,
        content.objects_invalidated,
        content.current_items,
        content.current_passages,
        content.stale_objects,
    ) == (2, 4, 3, 1, 2, 2, 1)
    # The CONTENT head moved nothing else: the pinned INDEX/ENRICHMENT state stands.
    assert after.kinds[PublicationKind.INDEX].active_publication_id == index.active_publication_id
    assert (
        after.kinds[PublicationKind.ENRICHMENT].active_publication_id
        == enrichment.active_publication_id
    )
    assert dict(after.current_join.categories) == CURRENT_JOIN  # type: ignore[union-attr]
    assert after.current_files == 12436


def test_the_reads_answer_over_the_staged_publication(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """WP-PDI-3: the eight reads over the real admission, asserting shapes and counts only.

    No fixture name, path or id is asserted or printed: the relevance check is
    structural (every hit of a subject query names its subject), the paging
    check is that pages partition the ranked list.
    """
    from my_pa.application.project_document_reads import (
        ContentSearchRequest,
        CoverageRequest,
        ProjectDocumentReads,
        SearchRequest,
        StatusRequest,
    )
    from my_pa.infrastructure.persistence.project_document_mirror import (
        UnregisteredProjectDocumentMirror,
    )
    from my_pa.infrastructure.persistence.project_document_reads import (
        SqlProjectDocumentReads,
    )

    source = Path(FIXTURE_ROOT)
    registry = json.loads((source / "registry.json").read_bytes())
    root: str = registry["project_root"]
    project_id: str = registry["my_pa_project_id"]
    workspace = tmp_path / "workspace"
    shutil.copytree(source, workspace / root)
    with migrated_engine.begin() as connection:
        connection.execute(
            insert(projects).values(
                project_id=project_id,
                principal_id=PRINCIPAL,
                name="Fixture Project",
                state="active",
                participants=[],
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
    store = FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0)
    times = iter(T0 + timedelta(minutes=15 * n) for n in range(100))
    service = ProjectDocumentAdmission(
        stores=lambda workspace_id: store,
        sessions=project_document_sessions(migrated_engine),
        settings=AdmissionSettings(),
        clock=lambda: next(times),
    )
    service.register(PRINCIPAL, project_id, workspace_id="mcp", project_root=root)
    for kind in PublicationKind:
        service.set_enabled(PRINCIPAL, project_id, kind, enabled=True)
    service.run(PRINCIPAL)
    assert service.run(PRINCIPAL).counts["index_admitted"] == 1

    def call(method: str, request: object) -> dict[str, object]:
        with migrated_engine.begin() as connection:
            reads = ProjectDocumentReads(
                SqlProjectDocumentReads(connection),
                principal_id=PRINCIPAL,
                grants=None,
                now=T0 + timedelta(days=1),
                mirror=UnregisteredProjectDocumentMirror(),
            )
            answer: dict[str, object] = getattr(reads, method)(request)
            return answer

    coverage = call("coverage", CoverageRequest.build(project_id=project_id))
    files = {
        row["library"]: row["inventory"]["current_files"]  # type: ignore[index]
        for row in coverage["libraries"]  # type: ignore[attr-defined]
    }
    assert files == {name: counts["live_files"] for name, counts in LIBRARIES.items()}

    subject = call(
        "search",
        SearchRequest.build(
            project_id=project_id, query="electrical bid leveling scope comparison"
        ),
    )
    assert subject["query"]["required"] == ["electrical"]  # type: ignore[index]
    hits = subject["hits"]
    assert isinstance(hits, list) and len(hits) <= 25
    # Counted, never printed: a failure must not echo a fixture name.
    off_subject = sum("elec" not in f"{hit['name']} {hit['path']}".lower() for hit in hits)
    assert off_subject == 0
    scores = [hit["score"] for hit in hits]
    assert scores == sorted(scores, reverse=True)

    full = call("search", SearchRequest.build(project_id=project_id, query="pdf", limit=50))
    first = [(h["drive_id"], h["item_id"]) for h in full["hits"]]  # type: ignore[attr-defined]
    seen: list[tuple[str, str]] = []
    cursor = None
    for _ in range(5):
        page = call(
            "search",
            SearchRequest.build(project_id=project_id, query="pdf", limit=10, cursor=cursor),
        )
        seen.extend((h["drive_id"], h["item_id"]) for h in page["hits"])  # type: ignore[attr-defined]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == first[: len(seen)]
    assert len(set(seen)) == len(seen)

    content = call(
        "content_search", ContentSearchRequest.build(project_id=project_id, query="scope")
    )
    assert content["hits"] == []
    assert content["explanation"] in {"publication_absent", "not_admitted"}
    status = call("status", StatusRequest.build(project_id=project_id))
    assert status["kinds"]["index"]["readiness"] == "ready"  # type: ignore[index]
    assert status["original_mirror_coverage"]["readiness"] == "mirror_not_registered"  # type: ignore[index]

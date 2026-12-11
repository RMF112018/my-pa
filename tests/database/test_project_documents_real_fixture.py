"""WP-PDI-1: admission of the operator's staged real publication (opt-in).

Runs only when `MY_PA_PDI_FIXTURE_ROOT` names a local staged copy of a
project's `DOCUMENT_INTELLIGENCE` folder (its `registry.json`, `INDEX/` and
`ENRICHMENT/`). The test copies that folder into a temporary workspace at the
registry's own project root, registers the registry's project for a test
Principal, enables both kinds and lets the real service admit the current
pointers on an empty database: the current INDEX becomes active, and the
ENRICHMENT's exact historical INDEX dependency is admitted `dependency_only`.

No fixture byte is committed: only the aggregate counts below, which the Step 4
fixture verification recorded. Every number asserted is a count.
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

"""WP-PDI-1: native admission of PDI publications against a live server.

The `database` tier, on a disposable head-migrated clone, through the real
service, the real catalog store and a real contained files workspace. It covers
the platform spec's section 13 groups that need a database: input and identity,
bootstrap and dependency, transaction and recovery, and version and current.

Every publication here is SYNTHETIC (`tests.pdi_publication_samples`).
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, insert, select, text

from my_pa.application.project_documents import (
    AdmissionSettings,
    ProjectDocumentAdmission,
    RegistrationRefusedError,
)
from my_pa.bootstrap.project_documents import project_document_sessions
from my_pa.contracts.ports import FileWorkspaceStore
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_documents.catalog import ActivationOutcome, PointerRef
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_documents import SqlProjectDocumentStore
from my_pa.infrastructure.persistence.tables import (
    project_document_admissions,
    project_document_current,
    project_document_enrichment_rows,
    project_document_heads,
    project_document_items,
    project_document_kind_states,
    project_document_observations,
    projects,
)
from tests.pdi_publication_samples import (
    DRIVES,
    SYNTHETIC_ROOT,
    Enrichment,
    Item,
    SyntheticProject,
    two_libraries,
)

pytestmark = pytest.mark.database

PRINCIPAL: Final = "prn_pdiadmissiontest01"
OTHER: Final = "prn_pdiadmissiontest02"
T0: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
INDEX: Final = PublicationKind.INDEX
ENRICHMENT: Final = PublicationKind.ENRICHMENT

BASE_TEAM: Final = (
    Item("T-folder", "Team", "etag-f1", kind="folder"),
    Item("T-1", "Team/Spec.pdf", "etag-1"),
    Item("T-2", "Team/Drawing.pdf", "etag-2"),
    Item("T-3", "Team/Old.pdf", "etag-3"),
    Item("SAME", "Team/Same.pdf", "etag-team-same"),
)
BASE_SHARED: Final = (
    Item("S-1", "Shared/Letter.docx", "etag-s1"),
    Item("SAME", "Shared/Same.pdf", "etag-shared-same"),
)
BASE_ENRICHMENT: Final = {
    "Team": (
        Enrichment("T-1", "etag-1"),
        Enrichment("T-2", "etag-2", method="path_fallback", confidence=""),
        Enrichment("T-3", "etag-3", status="unresolved", method="unresolved", doc_type=""),
        Enrichment("T-9", "etag-9"),
    ),
    "Shared": (Enrichment("SAME", "etag-shared-same", version="v2"),),
}


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def tick(self, seconds: int = 900) -> None:
        self.now += timedelta(seconds=seconds)


class _CountingStore:
    """Delegates to a real store and counts payload opens (the no-read proof)."""

    def __init__(self, inner: FileWorkspaceStore) -> None:
        self.inner = inner
        self.opens = 0
        self.opened: list[str] = []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self.inner, name)

    def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        self.opens += 1
        self.opened.append(path)
        return self.inner.open_download(path, **kwargs)


@dataclass
class Scene:
    engine: Engine
    workspace: Path
    project: SyntheticProject
    clock: _Clock
    store: _CountingStore
    service: ProjectDocumentAdmission
    reports: list[Counter[str]] = field(default_factory=list)

    @property
    def project_id(self) -> str:
        return self.project.project_id

    def register(self, *, enable: tuple[PublicationKind, ...] = (INDEX, ENRICHMENT)) -> None:
        self.service.register(
            PRINCIPAL, self.project_id, workspace_id="mcp", project_root=SYNTHETIC_ROOT
        )
        for kind in enable:
            self.service.set_enabled(PRINCIPAL, self.project_id, kind, enabled=True)

    def run(self) -> Counter[str]:
        self.clock.tick()
        report = self.service.run(PRINCIPAL).counts
        self.reports.append(report)
        return report

    def settle(self) -> Counter[str]:
        """Two polls: the stability observation, then the admission."""
        self.run()
        return self.run()

    def scalar(self, statement: Any) -> Any:  # noqa: ANN401
        with self.engine.connect() as connection:
            return connection.execute(statement).scalar_one()

    def rows(self, statement: Any) -> list[Any]:  # noqa: ANN401
        with self.engine.connect() as connection:
            return list(connection.execute(statement).all())

    def head(self, kind: PublicationKind) -> str | None:
        return self.scalar(
            select(project_document_heads.c.active_publication_id).where(
                project_document_heads.c.project_id == self.project_id,
                project_document_heads.c.kind == kind.value,
            )
        )

    def state(self, kind: PublicationKind) -> Any:  # noqa: ANN401
        status = self.service.status(PRINCIPAL, self.project_id)
        return status.kinds[kind]

    def count(self, table: Any) -> int:  # noqa: ANN401
        return int(
            self.scalar(
                select(func.count()).select_from(table).where(table.c.project_id == self.project_id)
            )
        )


def _project(engine: Engine, principal: str = PRINCIPAL) -> str:
    project_id = issue_identifier(IdKind.PROJECT)
    with engine.begin() as connection:
        connection.execute(
            insert(projects).values(
                project_id=project_id,
                principal_id=principal,
                name="Synthetic Project",
                state="active",
                participants=[],
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
    return project_id


def _service(
    engine: Engine,
    store: FileWorkspaceStore,
    clock: _Clock,
    settings: AdmissionSettings | None = None,
) -> ProjectDocumentAdmission:
    def stores(workspace_id: str) -> FileWorkspaceStore:
        if workspace_id != "mcp":
            raise LookupError(workspace_id)
        return store

    return ProjectDocumentAdmission(
        stores=stores,
        sessions=project_document_sessions(engine),
        settings=settings or AdmissionSettings(retry_base_seconds=900),
        clock=clock,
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


def _publish_base(scene: Scene) -> tuple[str, str]:
    idx = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    enr = scene.project.enrichment(BASE_ENRICHMENT, dependency=idx, observed="2026-12-01T00:00:00Z")
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    return idx, enr


# --- registration (PLAT-01) ---------------------------------------------------------


def test_registration_validates_the_registry_and_starts_every_kind_disabled(scene: Scene) -> None:
    scene.service.register(
        PRINCIPAL, scene.project_id, workspace_id="mcp", project_root=SYNTHETIC_ROOT
    )
    status = scene.service.status(PRINCIPAL, scene.project_id)
    assert status.registry_revision == "1.0.0"
    assert {kind: value.enabled for kind, value in status.kinds.items()} == {
        INDEX: False,
        ENRICHMENT: False,
        PublicationKind.CONTENT: False,
    }
    _publish_base(scene)
    assert scene.settle() == Counter()  # nothing enabled: no unit visited


@pytest.mark.parametrize(
    ("principal", "root", "code"),
    [
        (OTHER, SYNTHETIC_ROOT, "not_found"),
        (PRINCIPAL, "../escape", "invalid_root"),
        (PRINCIPAL, "Synthetic/Missing", "artifact_absent"),
    ],
)
def test_registration_refuses_a_foreign_project_an_unsafe_root_or_no_registry(
    scene: Scene, principal: str, root: str, code: str
) -> None:
    with pytest.raises(RegistrationRefusedError) as refused:
        scene.service.register(principal, scene.project_id, workspace_id="mcp", project_root=root)
    assert refused.value.code == code


def test_registration_refuses_a_registry_naming_another_project_or_root(scene: Scene) -> None:
    document = scene.project.registry_document("1.0.0")
    document["my_pa_project_id"] = "prj_0000000000000000"
    scene.project.write("registry.json", json.dumps(document).encode())
    with pytest.raises(RegistrationRefusedError) as refused:
        scene.service.register(
            PRINCIPAL, scene.project_id, workspace_id="mcp", project_root=SYNTHETIC_ROOT
        )
    assert refused.value.code == "registry_project_mismatch"
    document["my_pa_project_id"] = scene.project_id
    document["project_root"] = "Synthetic/Elsewhere"
    scene.project.write("registry.json", json.dumps(document).encode())
    with pytest.raises(RegistrationRefusedError) as refused:
        scene.service.register(
            PRINCIPAL, scene.project_id, workspace_id="mcp", project_root=SYNTHETIC_ROOT
        )
    assert refused.value.code == "registry_root_mismatch"


# --- the happy path (PLAT-03/05/06) -------------------------------------------------


def test_two_observations_then_one_admission_per_kind_and_the_current_projection(
    scene: Scene,
) -> None:
    idx, enr = _publish_base(scene)
    scene.register()
    first = scene.run()
    assert first == Counter(
        {"units": 2, "index_skipped_unstable": 1, "enrichment_skipped_unstable": 1}
    )
    assert scene.head(INDEX) is None
    second = scene.run()
    assert second == Counter({"units": 2, "index_admitted": 1, "enrichment_admitted": 1})
    assert scene.head(INDEX) == idx
    assert scene.head(ENRICHMENT) == enr

    # The same bare item id on two drives stays two items.
    same = scene.rows(
        select(project_document_items.c.drive_id).where(
            project_document_items.c.project_id == scene.project_id,
            project_document_items.c.item_id == "SAME",
        )
    )
    assert sorted(row.drive_id for row in same) == sorted(DRIVES.values())

    status = scene.service.status(PRINCIPAL, scene.project_id)
    assert status.kinds[INDEX].readiness == "ready"
    assert status.kinds[ENRICHMENT].dependency_publication_id == idx
    assert status.kinds[ENRICHMENT].dependency_state == "active"
    assert status.dependency_join is not None and status.current_join is not None
    expected = {
        "current_content": 2,
        "current_path_fallback": 1,
        "unresolved": 1,
        "stale": 0,
        "orphaned_unmatched": 1,
        "invalid": 0,
    }
    assert dict(status.dependency_join.categories) == expected
    assert dict(status.current_join.categories) == expected
    assert status.current_join.live_files == 6
    assert status.current_join.files_without_row == 2  # Team SAME, Shared S-1
    assert status.current_files == 6
    assert status.presence == {"current": 7}

    current = {
        (row.drive_id, row.item_id): row
        for row in scene.rows(
            select(project_document_current).where(
                project_document_current.c.project_id == scene.project_id
            )
        )
    }
    assert current[(DRIVES["Team"], "T-1")].enrichment_join == "current_content"
    assert current[(DRIVES["Team"], "T-2")].enrichment_join == "current_path_fallback"
    # Unresolved rows never feed the projection; raw v2/v3 versions are kept.
    assert current[(DRIVES["Team"], "T-3")].enrichment_join is None
    assert current[(DRIVES["Team"], "T-3")].doc_type is None
    assert current[(DRIVES["Shared"], "SAME")].enrichment_version == "v2"
    assert current[(DRIVES["Team"], "T-1")].enrichment_version == "v3"
    assert current[(DRIVES["Team"], "SAME")].enrichment_admission_id is None

    third = scene.run()
    assert third == Counter({"units": 2, "index_unchanged": 1, "enrichment_unchanged": 1})


def test_an_unchanged_pointer_reads_no_payload(scene: Scene) -> None:
    _publish_base(scene)
    scene.register()
    scene.settle()
    before = scene.store.opens
    assert scene.run() == Counter({"units": 2, "index_unchanged": 1, "enrichment_unchanged": 1})
    assert scene.store.opens == before


def test_an_absent_pointer_is_not_published_and_never_a_deletion(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    scene.register()
    scene.settle()
    scene.project.pointer_path(INDEX).unlink()
    report = scene.run()
    assert report["index_not_published"] == 1
    assert scene.head(INDEX) == idx
    assert scene.count(project_document_current) == 6
    assert scene.state(INDEX).pointer_state.value == "not_published"


# --- input and identity (PLAT-02) ---------------------------------------------------


def _failure(scene: Scene, kind: PublicationKind) -> str | None:
    return scene.state(kind).failure_code


def test_a_corrupt_referenced_artifact_fails_the_unit_and_moves_nothing(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    tsv = scene.project.generation_dir(INDEX, idx) / "TST_Team.tsv"
    tsv.write_bytes(tsv.read_bytes().replace(b"etag-1", b"etag-X"))
    scene.register(enable=(INDEX,))
    report = scene.settle()
    assert report["index_failed"] == 1
    assert _failure(scene, INDEX) == "artifact_corrupt"
    assert scene.head(INDEX) is None
    assert scene.count(project_document_admissions) == 0
    assert scene.count(project_document_observations) == 0


def test_a_referenced_but_absent_artifact_is_absent_not_optional(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    (scene.project.generation_dir(INDEX, idx) / "TST_Shared.tsv").unlink()
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "artifact_absent"


def test_a_symlinked_artifact_is_unsafe(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    target = scene.project.generation_dir(INDEX, idx) / "TST_Shared.tsv"
    moved = scene.workspace / "elsewhere.tsv"
    target.rename(moved)
    target.symlink_to(moved)
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "artifact_unsafe"


def test_a_generation_registry_copy_that_differs_is_refused(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    copy = scene.project.generation_dir(INDEX, idx) / "registry.json"
    copy.write_bytes(copy.read_bytes() + b"\n")
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "registry_mismatch"


def test_a_registry_changed_since_registration_stops_admission(scene: Scene) -> None:
    _publish_base(scene)
    scene.register(enable=(INDEX,))
    scene.project.write("registry.json", scene.project.registry_bytes + b" ")
    scene.settle()
    assert _failure(scene, INDEX) == "registry_changed"
    assert scene.head(INDEX) is None


def test_a_pointer_whose_digest_does_not_match_its_envelope_is_refused(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    pointer = json.loads(scene.project.pointer_path(INDEX).read_bytes())
    pointer["publication_sha256"] = "0" * 64
    scene.project.pointer_path(INDEX).write_text(json.dumps(pointer))
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "envelope_mismatch"
    assert scene.state(INDEX).observed_publication_id == idx


def test_an_invalid_pointer_is_recorded_invalid(scene: Scene) -> None:
    _publish_base(scene)
    scene.project.pointer_path(INDEX).write_text('{"contract": "something-else"}')
    scene.register(enable=(INDEX,))
    scene.settle()
    state = scene.state(INDEX)
    assert state.pointer_state.value == "invalid"
    assert state.failure_code == "pointer_invalid"


def test_an_enrichment_count_that_does_not_reconcile_blocks_promotion(scene: Scene) -> None:
    idx = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    wrong = {"Team": {"rows": 4, "current_content": 4}}
    enr = scene.project.enrichment(
        BASE_ENRICHMENT, dependency=idx, observed="2026-12-01T00:00:00Z", counts_override=wrong
    )
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    scene.register()
    scene.settle()
    assert scene.head(INDEX) == idx
    assert scene.head(ENRICHMENT) is None
    assert _failure(scene, ENRICHMENT) == "count_mismatch"
    assert scene.count(project_document_enrichment_rows) == 0


def test_a_duplicate_enrichment_identity_blocks_promotion(scene: Scene) -> None:
    idx = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    rows = {"Team": (Enrichment("T-1", "etag-1"), Enrichment("T-1", "etag-1")), "Shared": ()}
    enr = scene.project.enrichment(rows, dependency=idx, observed="2026-12-01T00:00:00Z")
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    scene.register()
    scene.settle()
    assert _failure(scene, ENRICHMENT) == "duplicate_identity"
    assert scene.head(ENRICHMENT) is None


# --- bootstrap and dependency (PLAT-03/06) ------------------------------------------


def test_an_empty_database_admits_the_exact_historical_index_dependency_only(
    scene: Scene,
) -> None:
    old = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    enr = scene.project.enrichment(BASE_ENRICHMENT, dependency=old, observed="2026-12-01T06:00:00Z")
    newer_team = (
        Item("T-folder", "Team", "etag-f1", kind="folder"),
        Item("T-1", "Team/Spec.pdf", "etag-1b", size=200),  # content changed
        Item("T-2", "Team/Moved/Drawing.pdf", "etag-2"),  # path moved
        Item("SAME", "Team/Same.pdf", "etag-team-same"),
        Item("T-4", "Team/New.pdf", "etag-4"),
    )  # T-3 not observed
    new = scene.project.index(
        two_libraries(newer_team, BASE_SHARED), observed="2026-12-02T00:00:00Z"
    )
    scene.project.point(INDEX, new)
    scene.project.point(ENRICHMENT, enr)
    scene.register()
    report = scene.settle()
    assert report == Counter({"units": 2, "index_admitted": 1, "enrichment_admitted": 1})

    states = {
        row.publication_id: row.state
        for row in scene.rows(
            select(
                project_document_admissions.c.publication_id, project_document_admissions.c.state
            ).where(project_document_admissions.c.project_id == scene.project_id)
        )
    }
    assert states == {new: "active", old: "dependency_only", enr: "active"}
    assert scene.head(INDEX) == new

    status = scene.service.status(PRINCIPAL, scene.project_id)
    assert status.kinds[ENRICHMENT].dependency_publication_id == old
    assert status.kinds[ENRICHMENT].dependency_state == "dependency_only"
    assert status.dependency_join is not None and status.current_join is not None
    assert status.dependency_join.categories["current_content"] == 2
    assert dict(status.current_join.categories) == {
        "current_content": 1,  # Shared SAME
        "current_path_fallback": 1,  # T-2 moved, same eTag
        "unresolved": 0,
        "stale": 1,  # T-1 content changed
        "orphaned_unmatched": 2,  # T-3 not observed, T-9 never present
        "invalid": 0,
    }
    # The dependency-only INDEX moved no presence: T-3 was never current.
    assert status.presence == {"current": 7}
    ids = {
        row.item_id
        for row in scene.rows(
            select(project_document_current.c.item_id).where(
                project_document_current.c.project_id == scene.project_id,
                project_document_current.c.enrichment_join.is_not(None),
            )
        )
    }
    assert ids == {"SAME", "T-2"}


def test_a_dependency_absent_from_the_workspace_admits_nothing(scene: Scene) -> None:
    old = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    enr = scene.project.enrichment(BASE_ENRICHMENT, dependency=old, observed="2026-12-01T06:00:00Z")
    new = scene.project.index(two_libraries(BASE_TEAM[:2]), observed="2026-12-02T00:00:00Z")
    (scene.project.generation_dir(INDEX, old) / "publication.json").unlink()
    scene.project.point(INDEX, new)
    scene.project.point(ENRICHMENT, enr)
    scene.register()
    scene.settle()
    assert scene.head(INDEX) == new
    assert scene.head(ENRICHMENT) is None
    assert _failure(scene, ENRICHMENT) == "dependency_artifact_absent"
    assert scene.count(project_document_admissions) == 1


def test_a_dependency_only_index_becomes_current_without_rereading(scene: Scene) -> None:
    old = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    enr = scene.project.enrichment(BASE_ENRICHMENT, dependency=old, observed="2026-12-01T06:00:00Z")
    scene.project.point(ENRICHMENT, enr)
    scene.register(enable=(ENRICHMENT,))
    scene.settle()
    assert scene.head(ENRICHMENT) == enr
    assert scene.head(INDEX) is None
    assert scene.count(project_document_current) == 0  # no active INDEX, no projection
    scene.project.point(INDEX, old)
    scene.service.set_enabled(PRINCIPAL, scene.project_id, INDEX, enabled=True)
    before = scene.store.opens
    scene.settle()
    assert scene.head(INDEX) == old
    # Registry and pointer only: the stored generation is not read again.
    assert scene.store.opens - before == 2
    assert scene.count(project_document_current) == 6


# --- transaction and recovery (PLAT-03) ---------------------------------------------


def test_a_pointer_that_moves_before_the_flip_rolls_everything_back(scene: Scene) -> None:
    _publish_base(scene)
    scene.register(enable=(INDEX,))
    scene.run()
    original = scene.project.pointer_path(INDEX).read_bytes()
    real_activate = SqlProjectDocumentStore.activate

    def moving(self: SqlProjectDocumentStore, *args: Any, **kwargs: Any) -> ActivationOutcome:  # noqa: ANN401
        scene.project.pointer_path(INDEX).write_bytes(original + b" ")
        return real_activate(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SqlProjectDocumentStore, "activate", moving)
        report = scene.run()
    assert report["index_pointer_moved"] == 1
    assert scene.head(INDEX) is None
    assert scene.count(project_document_admissions) == 0
    assert scene.state(INDEX).pending_reason == "pointer_advanced"
    # What was observed and validated is kept, not wiped.
    assert scene.state(INDEX).observed_publication_id is not None
    assert scene.scalar(
        select(project_document_kind_states.c.pointer_sha256).where(
            project_document_kind_states.c.project_id == scene.project_id,
            project_document_kind_states.c.kind == INDEX.value,
        )
    )
    scene.settle()
    assert scene.head(INDEX) is not None


def test_a_failure_inside_the_promotion_leaves_no_partial_catalog(scene: Scene) -> None:
    _publish_base(scene)
    scene.register(enable=(INDEX,))
    scene.run()

    def broken(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        raise RuntimeError("synthetic failure after the rows were written")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SqlProjectDocumentStore, "_rebuild_current", broken)
        report = scene.run()
    assert report["index_unit_failed"] == 1
    assert scene.head(INDEX) is None
    for table in (
        project_document_admissions,
        project_document_observations,
        project_document_items,
        project_document_current,
    ):
        assert scene.count(table) == 0
    assert _failure(scene, INDEX) == "internal_error"


def test_a_failed_unit_waits_its_backoff_until_retry_or_a_new_pointer(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    copy = scene.project.generation_dir(INDEX, idx) / "registry.json"
    good = copy.read_bytes()
    copy.write_bytes(good + b"\n")
    scene.register(enable=(INDEX,))
    scene.settle()
    first = scene.state(INDEX)
    assert first.failure_code == "registry_mismatch"
    assert first.attempts == 1
    assert first.next_attempt_at == scene.clock.now + timedelta(seconds=900)
    copy.write_bytes(good)
    assert scene.run()["index_retry_wait"] == 0  # 900 s later: due again
    assert scene.head(INDEX) == idx

    # A failure, then an operator retry, then a new pointer version each re-attempt.
    scene.project.pointer_path(INDEX).write_text("{}")
    scene.settle()
    assert scene.state(INDEX).failure_code == "pointer_invalid"
    scene.clock.tick(-850)
    assert scene.run()["index_retry_wait"] == 1
    scene.service.retry(PRINCIPAL, scene.project_id, INDEX)
    assert scene.run()["index_retry_wait"] == 0


def test_one_failing_project_never_stops_another(scene: Scene, tmp_path: Path) -> None:
    _publish_base(scene)
    scene.register()
    other = SyntheticProject(scene.workspace / "Other", _project(scene.engine))
    # The second project's root is elsewhere; give it a broken INDEX pointer.
    other_root = f"Other/{SYNTHETIC_ROOT}"
    document = other.registry_document("1.0.0")
    document["project_root"] = other_root
    other.registry_bytes = json.dumps(document).encode()
    other.write("registry.json", other.registry_bytes)
    other.write("INDEX/CURRENT/publication.json", b"not json")
    scene.service.register(PRINCIPAL, other.project_id, workspace_id="mcp", project_root=other_root)
    scene.service.set_enabled(PRINCIPAL, other.project_id, INDEX, enabled=True)
    report = scene.settle()
    assert report["index_failed"] == 1
    assert report["index_admitted"] == 1
    assert report["enrichment_admitted"] == 1


def test_an_older_generation_is_superseded_history_and_never_retried(scene: Scene) -> None:
    old = scene.project.index(two_libraries(BASE_TEAM), observed="2026-12-01T00:00:00Z")
    new = scene.project.index(two_libraries(BASE_TEAM[:3]), observed="2026-12-02T00:00:00Z")
    scene.project.point(INDEX, new)
    scene.register(enable=(INDEX,))
    scene.settle()
    scene.project.point(INDEX, old, committed="2026-12-03T00:00:00Z")
    report = scene.settle()
    assert report["index_superseded"] == 1
    assert scene.head(INDEX) == new
    state = scene.state(INDEX)
    assert state.readiness == "superseded"
    assert state.pending_reason == "superseded"
    assert state.observed_publication_id == old
    assert (state.failure_code, state.attempts, state.next_attempt_at) == (None, 0, None)
    stored = scene.rows(
        select(
            project_document_admissions.c.publication_id, project_document_admissions.c.state
        ).where(project_document_admissions.c.project_id == scene.project_id)
    )
    assert dict(stored) == {new: "active", old: "dependency_only"}  # kept, as history
    # The same pointer version is terminal: nothing is read, nothing is inserted.
    before = scene.store.opens
    for _ in range(3):
        assert scene.run()["index_superseded"] == 1
    assert scene.store.opens == before
    assert scene.count(project_document_observations) == 5 + 3
    # A new pointer version naming the same old generation takes the cheap path.
    scene.project.point(INDEX, old, committed="2026-12-04T00:00:00Z")
    before = scene.store.opens
    assert scene.settle()["index_superseded"] == 1
    assert scene.store.opens - before == 2  # registry and pointer only
    # Pointing back at the head converges to ready.
    scene.project.point(INDEX, new, committed="2026-12-05T00:00:00Z")
    scene.settle()
    assert scene.state(INDEX).readiness == "ready"


def test_the_head_compare_and_swap_refuses_a_stale_expectation(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    scene.register(enable=(INDEX,))
    scene.settle()
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentStore(connection)
        admission = store.admission(PRINCIPAL, scene.project_id, INDEX, idx)
        assert admission is not None
        outcome = store.activate(
            PRINCIPAL,
            scene.project_id,
            INDEX,
            admission.admission_id,
            expected_previous=None,  # stale: the head is `idx`
            pointer=PointerRef("p", "fv1_" + "0" * 64, "0" * 64, T0),
            recheck=lambda: True,
            now=T0,
        )
    assert outcome is ActivationOutcome.HEAD_CONFLICT


# --- version and current (PLAT-05/06) -----------------------------------------------


def test_versions_moves_absences_and_conflicts_across_index_generations(scene: Scene) -> None:
    first_index, _ = _publish_base(scene)
    scene.register()
    scene.settle()
    second_team = (
        Item("T-folder", "Team", "etag-f1", kind="folder", size=999),  # folder size: no conflict
        Item("T-1", "Team/Spec.pdf", "etag-1", size=101),  # same eTag, other size: conflict
        Item("T-2", "Team/Moved/Drawing.pdf", "etag-2"),  # moved
        Item("SAME", "Team/Same.pdf", "etag-team-same"),
    )  # T-3 not observed
    second = scene.project.index(
        two_libraries(second_team, BASE_SHARED), observed="2026-12-03T00:00:00Z"
    )
    scene.project.point(INDEX, second, committed="2026-12-03T00:00:00Z", previous=first_index)
    report = scene.settle()
    assert report["index_admitted"] == 1

    presence = {
        (row.drive_id, row.item_id): row.presence
        for row in scene.rows(
            select(project_document_items).where(
                project_document_items.c.project_id == scene.project_id
            )
        )
    }
    team = DRIVES["Team"]
    assert presence[(team, "T-1")] == "etag_conflict"
    assert presence[(team, "T-3")] == "not_observed"
    assert presence[(team, "T-folder")] == "current"
    assert presence[(team, "T-2")] == "current"

    current = {
        row.item_id: row
        for row in scene.rows(
            select(project_document_current).where(
                project_document_current.c.project_id == scene.project_id,
                project_document_current.c.drive_id == team,
            )
        )
    }
    assert set(current) == {"T-2", "SAME"}  # conflict and absence excluded
    assert current["T-2"].tree_path == "Team/Moved/Drawing.pdf"
    # The active enrichment was rejoined against the new head in the same transaction.
    assert current["T-2"].enrichment_join == "current_path_fallback"
    joins = dict(
        scene.rows(
            select(
                project_document_enrichment_rows.c.item_id,
                project_document_enrichment_rows.c.current_join,
            ).where(
                project_document_enrichment_rows.c.project_id == scene.project_id,
                project_document_enrichment_rows.c.drive_id == team,
            )
        )
    )
    assert joins["T-3"] == "orphaned_unmatched"
    # A conflicting file is not current evidence, so the current join cannot match it.
    assert joins["T-1"] == "orphaned_unmatched"
    status = scene.service.status(PRINCIPAL, scene.project_id)
    assert status.current_join is not None
    assert status.current_join.live_files == status.current_files
    # Both sides of the conflict are flagged, the earlier generation's row too.
    assert (
        scene.scalar(
            select(func.count()).where(
                project_document_observations.c.project_id == scene.project_id,
                project_document_observations.c.item_id == "T-1",
                project_document_observations.c.etag_conflict.is_(True),
            )
        )
        == 2
    )
    assert (
        scene.scalar(
            select(project_document_admissions.c.previous_publication_id).where(
                project_document_admissions.c.publication_id == second
            )
        )
        == first_index
    )

    # The item comes back: presence is current again, never a deletion in between.
    third = scene.project.index(
        two_libraries((*BASE_TEAM, Item("T-5", "Team/Later.pdf", "etag-5")), BASE_SHARED),
        observed="2026-12-04T00:00:00Z",
    )
    scene.project.point(INDEX, third, committed="2026-12-04T00:00:00Z")
    scene.settle()
    assert (
        scene.scalar(
            select(project_document_items.c.presence).where(
                project_document_items.c.project_id == scene.project_id,
                project_document_items.c.item_id == "T-3",
            )
        )
        == "current"
    )
    states = Counter(
        row.state
        for row in scene.rows(
            select(project_document_admissions.c.state).where(
                project_document_admissions.c.project_id == scene.project_id,
                project_document_admissions.c.kind == "index",
            )
        )
    )
    assert states == Counter({"historical": 2, "active": 1})


def test_a_new_enrichment_replaces_the_old_current_join(scene: Scene) -> None:
    idx, first = _publish_base(scene)
    scene.register()
    scene.settle()
    rows = {"Team": (Enrichment("T-3", "etag-3", doc_type="RFI"),), "Shared": ()}
    second = scene.project.enrichment(rows, dependency=idx, observed="2026-12-01T09:00:00Z")
    scene.project.point(ENRICHMENT, second, committed="2026-12-03T00:00:00Z")
    scene.settle()
    assert scene.head(ENRICHMENT) == second
    old_joins = scene.scalar(
        select(func.count()).where(
            project_document_enrichment_rows.c.project_id == scene.project_id,
            project_document_enrichment_rows.c.current_join.is_not(None),
            project_document_enrichment_rows.c.admission_id
            == select(project_document_admissions.c.admission_id)
            .where(project_document_admissions.c.publication_id == first)
            .scalar_subquery(),
        )
    )
    assert old_joins == 0
    enriched = scene.rows(
        select(project_document_current.c.item_id, project_document_current.c.doc_type).where(
            project_document_current.c.project_id == scene.project_id,
            project_document_current.c.enrichment_join.is_not(None),
        )
    )
    assert [(row.item_id, row.doc_type) for row in enriched] == [("T-3", "RFI")]


def test_the_current_projection_is_searchable(scene: Scene) -> None:
    _publish_base(scene)
    scene.register()
    scene.settle()
    with scene.engine.connect() as connection:
        found = connection.execute(
            text(
                "SELECT item_id FROM knowledge.project_document_current "
                "WHERE project_id = :p AND search_document @@ plainto_tsquery('simple', 'spec')"
            ),
            {"p": scene.project_id},
        ).scalars()
        assert list(found) == ["T-1"]


def test_every_catalog_row_is_partitioned_by_principal(scene: Scene) -> None:
    _publish_base(scene)
    scene.register()
    scene.settle()
    with pytest.raises(RegistrationRefusedError):
        scene.service.status(OTHER, scene.project_id)
    assert scene.service.run(OTHER).counts == Counter()


def _edit_envelope(
    scene: Scene, kind: PublicationKind, pid: str, side: str, **fields: object
) -> None:
    """Rewrite one envelope library field. The id hashes only the artifacts, so it holds."""
    path = scene.project.generation_dir(kind, pid) / "publication.json"
    document = json.loads(path.read_bytes())
    for key, value in fields.items():
        if key == "counts":
            document["libraries"][side]["counts"].update(value)
        else:
            document["libraries"][side][key] = value
    path.write_text(json.dumps(document))
    scene.project.point(kind, pid)


@pytest.mark.parametrize(
    ("kind", "fields", "code"),
    [
        (INDEX, {"item_index_sha256": "0" * 64}, "manifest_mismatch"),
        (INDEX, {"counts": {"files": 99}}, "count_mismatch"),
        (ENRICHMENT, {"item_index_sha256": "0" * 64}, "dependency_invalid"),
    ],
    ids=["index_digest", "index_counts", "enrichment_dependency_digest"],
)
def test_an_envelope_that_disagrees_with_its_payload_or_dependency_is_refused(
    scene: Scene, kind: PublicationKind, fields: dict[str, object], code: str
) -> None:
    idx, enr = _publish_base(scene)
    _edit_envelope(scene, kind, idx if kind is INDEX else enr, "Team", **fields)
    scene.register(enable=(kind,))
    scene.settle()
    assert _failure(scene, kind) == code
    assert scene.head(kind) is None


# --- corrective cycle (review of #444) ----------------------------------------------


@pytest.mark.parametrize("order", ["older_first", "newer_first"])
def test_an_etag_conflict_is_the_same_whichever_generation_is_stored_first(
    scene: Scene, order: str
) -> None:
    """PLAT-05: a conflicting file never stays current, whatever the insert order."""
    older = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    newer_team = (*BASE_TEAM[:1], Item("T-1", "Team/Spec.pdf", "etag-1", size=101), *BASE_TEAM[2:])
    newer = scene.project.index(
        two_libraries(newer_team, BASE_SHARED), observed="2026-12-02T00:00:00Z"
    )
    enr = scene.project.enrichment(
        BASE_ENRICHMENT, dependency=older, observed="2026-12-01T06:00:00Z"
    )
    scene.project.point(ENRICHMENT, enr)
    if order == "older_first":
        scene.project.point(INDEX, older)
        scene.register()
        scene.settle()
        scene.project.point(INDEX, newer, committed="2026-12-03T00:00:00Z")
        scene.settle()
    else:
        # The newer INDEX is active before the ENRICHMENT stores its older dependency.
        scene.project.point(INDEX, newer)
        scene.register(enable=(INDEX,))
        scene.settle()
        assert scene.state(INDEX).readiness == "ready"
        scene.service.set_enabled(PRINCIPAL, scene.project_id, ENRICHMENT, enabled=True)
        scene.settle()
    assert (scene.head(INDEX), scene.head(ENRICHMENT)) == (newer, enr)
    flagged = scene.rows(
        select(
            project_document_admissions.c.publication_id, project_document_observations.c.item_id
        )
        .join(
            project_document_admissions,
            project_document_admissions.c.admission_id
            == project_document_observations.c.admission_id,
        )
        .where(
            project_document_observations.c.project_id == scene.project_id,
            project_document_observations.c.etag_conflict.is_(True),
        )
    )
    assert sorted(flagged) == sorted([(older, "T-1"), (newer, "T-1")])
    team = DRIVES["Team"]
    assert (
        scene.scalar(
            select(project_document_items.c.presence).where(
                project_document_items.c.project_id == scene.project_id,
                project_document_items.c.drive_id == team,
                project_document_items.c.item_id == "T-1",
            )
        )
        == "etag_conflict"
    )
    current = {
        row.item_id
        for row in scene.rows(
            select(project_document_current.c.item_id).where(
                project_document_current.c.project_id == scene.project_id,
                project_document_current.c.drive_id == team,
            )
        )
    }
    assert current == {"T-2", "T-3", "SAME"}
    join = scene.scalar(
        select(project_document_enrichment_rows.c.current_join).where(
            project_document_enrichment_rows.c.project_id == scene.project_id,
            project_document_enrichment_rows.c.drive_id == team,
            project_document_enrichment_rows.c.item_id == "T-1",
        )
    )
    assert join == "orphaned_unmatched"


def test_an_internal_error_backs_off_on_its_pointer_version(scene: Scene) -> None:
    _publish_base(scene)
    scene.register(enable=(INDEX,))
    scene.run()

    def broken(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        raise RuntimeError("synthetic failure inside the promotion")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(SqlProjectDocumentStore, "_rebuild_current", broken)
        assert scene.run()["index_unit_failed"] == 1
    state = scene.state(INDEX)
    assert state.failure_code == "internal_error"
    assert state.next_attempt_at == scene.clock.now + timedelta(seconds=900)
    before = scene.store.opens
    scene.clock.tick(-450)  # the next poll falls inside the backoff
    assert scene.run()["index_retry_wait"] == 1
    assert scene.store.opens == before  # nothing re-read
    assert scene.run()["index_admitted"] == 1  # due again: the fault is gone


@pytest.mark.parametrize("link", ["pointer_file", "current_directory"])
def test_a_symlinked_pointer_is_unsafe_and_recorded(scene: Scene, link: str) -> None:
    _publish_base(scene)
    pointer = scene.project.pointer_path(INDEX)
    if link == "pointer_file":
        moved = scene.workspace / "elsewhere.json"
        pointer.rename(moved)
        pointer.symlink_to(moved)
    else:
        directory = pointer.parent
        moved = scene.workspace / "elsewhere"
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
    scene.register(enable=(INDEX,))
    report = scene.run()
    assert report["index_failed"] == 1
    state = scene.state(INDEX)
    assert state.failure_code == "pointer_unsafe"
    assert state.pointer_state.value != "unavailable"


def test_an_oversized_pointer_is_refused_before_it_is_recorded(scene: Scene) -> None:
    _publish_base(scene)
    pointer = scene.project.pointer_path(INDEX)
    pointer.write_bytes(pointer.read_bytes() + b" " * (1024 * 1024 + 1))
    scene.register(enable=(INDEX,))
    assert scene.run()["index_failed"] == 1
    assert _failure(scene, INDEX) == "pointer_too_large"


def test_an_artifact_of_the_wrong_length_is_corrupt_before_it_is_read(scene: Scene) -> None:
    idx, _ = _publish_base(scene)
    tsv = scene.project.generation_dir(INDEX, idx) / "TST_Team.tsv"
    tsv.write_bytes(tsv.read_bytes() + b"\n")
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "artifact_corrupt"
    assert not any(path.endswith("/TST_Team.tsv") for path in scene.store.opened)


def test_a_unit_stops_at_its_total_read_budget(scene: Scene) -> None:
    _publish_base(scene)
    scene.service = _service(
        scene.engine,
        scene.store,  # type: ignore[arg-type]
        scene.clock,
        AdmissionSettings(retry_base_seconds=900, max_unit_bytes=4096),
    )
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "publication_too_large"
    assert scene.head(INDEX) is None


def test_a_change_artifact_without_a_row_count_is_refused(scene: Scene) -> None:
    change = {"id": "T-1", "change_type": "modified"}
    idx = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z", changes=[change]
    )
    path = scene.project.generation_dir(INDEX, idx) / "publication.json"
    document = json.loads(path.read_bytes())
    for artifact in document["artifacts"]:
        if artifact["name"] == "changes-latest.json":
            artifact["rows"] = None
    path.write_text(json.dumps(document))
    scene.project.point(INDEX, idx)
    scene.register(enable=(INDEX,))
    scene.settle()
    assert _failure(scene, INDEX) == "count_mismatch"

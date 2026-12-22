"""WP-NIX-1: native corpus roots against a live server.

The `database` tier, on a disposable head-migrated clone: a project the
Principal owns with **no** WP-PDI-1 registration, a synthetic corpus directory
in a files workspace, the real `ProjectDocumentMirrors` registering and passing
over it, and WP-PDI-10's real input query reading its observations. Then the
revision itself (`7c1698fa0d84`) on an empty catalog: its CHECKs and its
refusing downgrade. Every name, id, path and byte is SYNTHETIC.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.project_document_mirror import (
    MirrorRefusedError,
    MirrorSettings,
    ProjectDocumentMirrors,
)
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY, mirror_sessions
from my_pa.contracts.ports import FileWorkspaceStore
from my_pa.domain.project_documents.mirror_sync import (
    NATIVE_SIDE,
    LocalState,
    RootKind,
    native_drive_id,
)
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.project_document_extraction import (
    SqlProjectDocumentExtractionStore,
)
from my_pa.infrastructure.persistence.tables import (
    project_document_mirror_bindings,
    project_document_mirror_observations,
    project_document_mirror_root_states,
)
from tests.database.test_project_documents import OTHER, PRINCIPAL, _CountingStore, _project

pytestmark = pytest.mark.database

CORPUS: Final = "Synth Knowledge"
NESTED: Final = "Synth Mail/communications/attachments"
FILES: Final[dict[str, bytes]] = {
    "Manuals/Concrete placement.pdf": b"%PDF synthetic concrete",
    "Manuals/Formwork.docx": b"synthetic docx bytes",
    "Training/Site safety.pptx": b"synthetic pptx bytes",
    "Photos/site.jpg": b"synthetic jpeg bytes",
    "_mypa_deleted/2026-12-01/old.pdf": b"held deletion",
    "Manuals/~$Formwork.docx": b"office lock",
}
#: The files a pass observes (the default exclusions drop the last two).
OBSERVED: Final = frozenset(
    {
        "Manuals/Concrete placement.pdf",
        "Manuals/Formwork.docx",
        "Training/Site safety.pptx",
        "Photos/site.jpg",
    }
)


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def tick(self, seconds: int = 900) -> None:
        self.now += timedelta(seconds=seconds)


@dataclass
class World:
    engine: Engine
    project_id: str
    root: Path
    store: _CountingStore
    clock: _Clock

    def stores(self, workspace_id: str) -> FileWorkspaceStore:
        if workspace_id == "mcp":
            return self.store  # type: ignore[return-value]
        raise LookupError(workspace_id)

    def mirrors(self) -> ProjectDocumentMirrors:
        return ProjectDocumentMirrors(
            stores=self.stores,
            sessions=mirror_sessions(self.engine),
            settings=MirrorSettings(settle_seconds=0),
            clock=self.clock,
            lock=lambda: single_flight(self.engine, key=PDI_MIRROR_LOCK_KEY),
        )

    def register(self, root_path: str = CORPUS, *, enable: bool = True) -> str:
        record = self.mirrors().register_native(
            PRINCIPAL, self.project_id, workspace_id="mcp", root_path=root_path, name="Corpus"
        )
        if enable:
            self.mirrors().set_enabled(PRINCIPAL, self.project_id, record.drive_id, enabled=True)
        return record.drive_id

    def run(self) -> dict[str, int]:
        self.clock.tick()
        return dict(self.mirrors().run(PRINCIPAL).counts)

    def observations(self, drive_id: str) -> dict[str, tuple[str, str | None]]:
        table = project_document_mirror_observations
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(table.c.path, table.c.state, table.c.sha256).where(
                    table.c.project_id == self.project_id, table.c.drive_id == drive_id
                )
            ).all()
        return {row.path: (row.state, row.sha256) for row in rows}


@pytest.fixture
def world(migrated_engine: Engine, tmp_path: Path) -> Iterator[World]:
    mcp = tmp_path / "mcp"
    for relative, data in FILES.items():
        target = mcp / CORPUS / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (mcp / NESTED / "msg-1").mkdir(parents=True)
    (mcp / NESTED / "msg-1" / "quote.pdf").write_bytes(b"%PDF synthetic quote")
    store = _CountingStore(FilesystemFileWorkspaceStore(mcp, disk_reserve_bytes=0))
    yield World(migrated_engine, _project(migrated_engine), mcp, store, _Clock())


def test_a_native_root_needs_no_pdi_registration_and_is_stored_disabled(world: World) -> None:
    record = world.mirrors().register_native(
        PRINCIPAL, world.project_id, workspace_id="mcp", root_path=CORPUS, name="Corpus"
    )
    assert record.kind is RootKind.NATIVE
    assert record.enabled is False
    assert record.drive_id == native_drive_id("mcp", CORPUS)
    assert record.drive_id.startswith("nas_") and len(record.drive_id) == 36
    assert (record.library_side, record.mirror_root, record.library_subroot) == (
        NATIVE_SIDE,
        "",
        CORPUS,
    )
    assert (record.receipt_dir, record.source_prefix, record.registry_sha256) == ("", "", "")
    [(listed, _state)] = world.mirrors().list_roots(PRINCIPAL, world.project_id)
    assert listed.kind is RootKind.NATIVE and listed.library_root == CORPUS
    # A nested directory splits into parent and leaf; its library root is the whole path.
    nested = world.mirrors().register_native(
        PRINCIPAL, world.project_id, workspace_id="mcp", root_path=NESTED, name="Attachments"
    )
    assert (nested.mirror_root, nested.library_subroot) == (
        "Synth Mail/communications",
        "attachments",
    )
    assert nested.library_root == NESTED


def test_a_pass_observes_and_hashes_a_native_root_and_never_binds(world: World) -> None:
    drive = world.register()
    counts = world.run()
    assert counts["roots"] == 1
    assert counts.get("root_failed", 0) == 0
    assert "receipts_accepted" not in counts and "receipt_absent" not in counts
    observed = world.observations(drive)
    assert set(observed) == {f"{CORPUS}/{path}" for path in OBSERVED}
    assert {state for state, _sha in observed.values()} == {LocalState.HASHED.value}
    assert all(sha is not None and len(sha) == 64 for _state, sha in observed.values())
    # Only the corpus files were read: no receipt, no registry, no INDEX.
    assert sorted(world.store.opened) == sorted(f"{CORPUS}/{path}" for path in OBSERVED)
    with world.engine.connect() as connection:
        bindings = connection.execute(
            select(func.count()).select_from(project_document_mirror_bindings)
        ).scalar_one()
        state = connection.execute(
            select(project_document_mirror_root_states).where(
                project_document_mirror_root_states.c.drive_id == drive
            )
        ).one()
    assert bindings == 0
    assert state.enumeration_complete is True
    assert state.local_files == len(OBSERVED)
    assert state.local_pending_hash == 0
    assert state.counts[LocalState.HASHED.value] == len(OBSERVED)
    assert state.receipt_state == "absent" and state.failure_code is None
    # Unchanged files are never hashed twice.
    world.store.opened.clear()
    world.run()
    assert world.store.opened == []


def test_native_observations_are_native_extraction_input(world: World) -> None:
    drive = world.register()
    world.run()
    with world.engine.begin() as connection:
        observed = SqlProjectDocumentExtractionStore(connection).stable_observations(PRINCIPAL)
    mine = [item for item in observed if item.drive_id == drive]
    assert {item.path for item in mine} == {f"{CORPUS}/{path}" for path in OBSERVED}
    assert all(item.workspace_id == "mcp" and not item.verified for item in mine)


def test_a_disabled_native_root_is_neither_passed_nor_extraction_input(world: World) -> None:
    drive = world.register()
    world.run()
    world.mirrors().set_enabled(PRINCIPAL, world.project_id, drive, enabled=False)
    world.store.opened.clear()
    assert world.run().get("roots", 0) == 0
    with world.engine.begin() as connection:
        observed = SqlProjectDocumentExtractionStore(connection).stable_observations(PRINCIPAL)
    assert [item for item in observed if item.drive_id == drive] == []


def test_a_nested_native_root_is_skipped_by_its_parent(world: World) -> None:
    outer = world.register("Synth Mail")
    inner = world.register(NESTED)
    world.run()
    assert world.observations(outer) == {}
    assert set(world.observations(inner)) == {f"{NESTED}/msg-1/quote.pdf"}


@pytest.mark.parametrize(
    ("principal", "root_path", "code"),
    [
        (OTHER, CORPUS, "not_found"),
        (PRINCIPAL, "Missing Dir", "library_root_missing"),
        (PRINCIPAL, f"{CORPUS}/Manuals/Formwork.docx", "library_root_missing"),
        (PRINCIPAL, "../escape", "invalid_path"),
        (PRINCIPAL, "", "invalid_path"),
    ],
    ids=["unowned", "missing", "a_file", "dotdot", "empty"],
)
def test_a_native_registration_refuses_with_a_closed_code(
    world: World, principal: str, root_path: str, code: str
) -> None:
    with pytest.raises(MirrorRefusedError) as refused:
        world.mirrors().register_native(
            principal, world.project_id, workspace_id="mcp", root_path=root_path, name="Corpus"
        )
    assert refused.value.code == code


def test_another_projects_root_directory_is_taken(world: World) -> None:
    world.register(enable=False)
    other = _project(world.engine)
    with pytest.raises(MirrorRefusedError) as refused:
        world.mirrors().register_native(
            PRINCIPAL, other, workspace_id="mcp", root_path=CORPUS, name="Corpus"
        )
    assert refused.value.code == "library_root_taken"


def test_reregistering_keeps_the_switch_and_a_renamed_label_is_decisive(world: World) -> None:
    drive = world.register()
    world.run()
    again = world.mirrors().register_native(
        PRINCIPAL, world.project_id, workspace_id="mcp", root_path=CORPUS, name="Corpus"
    )
    assert again.enabled is True and again.drive_id == drive
    assert len(world.observations(drive)) == len(OBSERVED)
    renamed = world.mirrors().register_native(
        PRINCIPAL, world.project_id, workspace_id="mcp", root_path=CORPUS, name="Renamed"
    )
    assert renamed.enabled is False
    assert world.observations(drive) == {}


# --- the revision ---------------------------------------------------------------------

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "7c1698fa0d84"
PARENT: Final = "b1d4d3c449c9"
M_PRINCIPAL: Final = "prn_pdinativemig0001"
M_PROJECT: Final = "prj_pdinativemig0001"
M_DRIVE: Final = "nas_" + "0123456789abcdef" * 2
_ROOT_INSERT: Final = (
    "INSERT INTO knowledge.project_document_mirror_roots (principal_id, project_id, drive_id, "
    "library_side, library_name, workspace_id, mirror_root, library_subroot, receipt_dir, "
    "source_prefix, exclusions, policy_version, enabled, registry_sha256, registered_at, "
    "updated_at{kind_column}) VALUES (:p, :j, :d, :side, 'Synthetic', 'mcp', :mirror, "
    "'Corpus', :receipt, :prefix, '[\"_MossAIc\"]', 'pdi-mirror-v1', false, :registry, now(), "
    "now(){kind_value})"
)


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _execute(engine: Engine, statement: str, **values: object) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), values)


def _owned_project(engine: Engine) -> None:
    _execute(
        engine,
        "INSERT INTO knowledge.projects (project_id, principal_id, name, state, participants, "
        "opened_at, created_at, updated_at) VALUES (:j, :p, 'Synthetic', 'active', '[]', now(), "
        "now(), now())",
        j=M_PROJECT,
        p=M_PRINCIPAL,
    )


def _insert_root(engine: Engine, *, native: bool, **overrides: object) -> None:
    values: dict[str, object] = {
        "p": M_PRINCIPAL,
        "j": M_PROJECT,
        "d": M_DRIVE if native else "b!synthetic-drive",
        "side": NATIVE_SIDE if native else "Team",
        "mirror": "" if native else "Synthetic/SharePoint",
        "receipt": "" if native else "_mypa_sync_receipts/Corpus",
        "prefix": "",
        "registry": "" if native else "0" * 64,
    }
    values.update(overrides)
    statement = _ROOT_INSERT.format(
        kind_column=", root_kind" if native else "",
        kind_value=", 'native'" if native else "",
    )
    _execute(engine, statement, **values)


@pytest.mark.migration_edge
def test_a_native_root_row_needs_no_registration_and_a_sharepoint_one_still_does(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    _owned_project(empty_engine)
    _insert_root(empty_engine, native=True)
    with empty_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT root_kind, registered_project_id FROM "
                "knowledge.project_document_mirror_roots"
            )
        ).one()
    assert tuple(row) == ("native", None)
    with pytest.raises(DBAPIError, match="a_pdi_mirror_belongs_to_a_registration"):
        _insert_root(empty_engine, native=False)


@pytest.mark.migration_edge
@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"side": "Team"}, "a_pdi_mirror_side_is_known"),
        ({"prefix": "Team"}, "a_pdi_mirror_native_root_is_bare"),
        ({"d": "b!not-a-native-drive"}, "a_pdi_mirror_native_root_is_bare"),
        ({"mirror": "a/../b"}, "a_pdi_mirror_root_is_relative"),
        ({"registry": "not-a-digest"}, "a_pdi_mirror_registry_digest_is_sha256"),
    ],
    ids=["sharepoint_side", "source_prefix", "drive_id", "dotdot_root", "bad_digest"],
)
def test_the_native_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, overrides: dict[str, object], constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _owned_project(empty_engine)
    with pytest.raises(DBAPIError, match=constraint):
        _insert_root(empty_engine, native=True, **overrides)


@pytest.mark.migration_edge
def test_a_sharepoint_root_may_not_claim_the_native_side(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _owned_project(empty_engine)
    _execute(
        empty_engine,
        "INSERT INTO knowledge.project_document_registrations (principal_id, project_id, "
        "project_number, folder_code, workspace_id, project_root, registry_path, "
        "registry_revision, registry_sha256, registry_version, registered_at, updated_at) VALUES "
        "(:p, :j, 'T000001', 'TST', 'mcp', 'Synthetic/Root', 'Synthetic/Root/registry.json', "
        "'1.0.0', :sha, :version, now(), now())",
        p=M_PRINCIPAL,
        j=M_PROJECT,
        sha="0" * 64,
        version="fv1_" + "0" * 64,
    )
    _insert_root(empty_engine, native=False)
    with pytest.raises(DBAPIError, match="a_pdi_mirror_side_is_known"):
        _insert_root(empty_engine, native=False, d="b!other-drive", side=NATIVE_SIDE)


@pytest.mark.migration_edge
def test_a_downgrade_refuses_while_a_native_root_exists_and_restores_otherwise(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    _owned_project(empty_engine)
    _insert_root(empty_engine, native=True)
    with pytest.raises(DBAPIError, match=f"refusing to downgrade {REVISION}"):
        command.downgrade(_config(), PARENT)
    _execute(empty_engine, "DELETE FROM knowledge.project_document_mirror_roots")
    command.downgrade(_config(), PARENT)
    with empty_engine.connect() as connection:
        columns = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                    "'knowledge' AND table_name = 'project_document_mirror_roots'"
                )
            )
        }
    assert {"root_kind", "registered_project_id"}.isdisjoint(columns)
    # The restored registration key refuses an unregistered root again.
    with pytest.raises(DBAPIError, match="a_pdi_mirror_belongs_to_a_registration"):
        _insert_root(empty_engine, native=False)
    command.upgrade(_config(), REVISION)

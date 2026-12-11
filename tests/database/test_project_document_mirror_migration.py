"""`2f7152aa90da` adds the WP-PDI-9 NAS mirror tables, additively (PDI-PLAT-19/20).

Drives the revision directly on an empty catalog: it adds exactly its five
tables; a downgrade refuses while a mirror root exists and otherwise removes
exactly those tables; the frozen CHECKs refuse what the store never writes (an
unknown binding status, a verified binding without its evidence, an absolute
library path, an unknown receipt binding).

Every value here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "2f7152aa90da"
PARENT: Final = "8775d17c3ec0"
PRINCIPAL: Final = "prn_pdimirrormig0001"
PROJECT: Final = "prj_pdimirrormig0001"
DRIVE: Final = "b!synthetic-mirror-drive"
TABLES: Final = frozenset(
    {
        "project_document_mirror_roots",
        "project_document_mirror_root_states",
        "project_document_mirror_receipt_rows",
        "project_document_mirror_observations",
        "project_document_mirror_bindings",
    }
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


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names(schema=SCHEMA))


def _execute(engine: Engine, statement: str, *, replica: bool = False, **values: object) -> None:
    with engine.begin() as connection:
        if replica:
            connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(text(statement), values)


def _root(engine: Engine) -> None:
    _execute(
        engine,
        "INSERT INTO knowledge.projects (project_id, principal_id, name, state, participants, "
        "opened_at, created_at, updated_at) VALUES (:j, :p, 'Synthetic', 'active', '[]', now(), "
        "now(), now())",
        j=PROJECT,
        p=PRINCIPAL,
    )
    _execute(
        engine,
        "INSERT INTO knowledge.project_document_registrations (principal_id, project_id, "
        "project_number, folder_code, workspace_id, project_root, registry_path, "
        "registry_revision, registry_sha256, registry_version, registered_at, updated_at) VALUES "
        "(:p, :j, 'T000001', 'TST', 'mcp', 'Synthetic/Root', 'Synthetic/Root/registry.json', "
        "'1.0.0', :sha, :version, now(), now())",
        p=PRINCIPAL,
        j=PROJECT,
        sha="0" * 64,
        version="fv1_" + "0" * 64,
    )
    # The item's admission foreign keys are WP-PDI-1's concern; this test only
    # needs an item row to hang a binding off, so its triggers are bypassed.
    _execute(
        engine,
        "INSERT INTO knowledge.project_document_items (principal_id, project_id, drive_id, "
        "item_id, library_side, item_kind, presence, first_seen_admission_id, "
        "last_seen_admission_id, presence_changed_at, updated_at) VALUES (:p, :j, :d, 'I-1', "
        "'Team', 'file', 'current', 'pdadm_synthetic01', 'pdadm_synthetic01', now(), now())",
        replica=True,
        p=PRINCIPAL,
        j=PROJECT,
        d=DRIVE,
    )
    _execute(
        engine,
        "INSERT INTO knowledge.project_document_mirror_roots (principal_id, project_id, "
        "drive_id, library_side, library_name, workspace_id, mirror_root, library_subroot, "
        "receipt_dir, source_prefix, exclusions, policy_version, enabled, registry_sha256, "
        "registered_at, updated_at) VALUES (:p, :j, :d, 'Team', 'Synthetic Team', 'work', "
        "'Synthetic/SharePoint', 'Team Library', '_mypa_sync_receipts/Team Library', '', "
        "'[\"_MossAIc\"]', 'pdi-mirror-v1', false, :sha, now(), now())",
        p=PRINCIPAL,
        j=PROJECT,
        d=DRIVE,
        sha="0" * 64,
    )


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_a_downgrade_refuses_while_a_mirror_root_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _root(empty_engine)
    with pytest.raises(DBAPIError, match="refusing to downgrade 2f7152aa90da"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


_BINDING: Final = (
    "INSERT INTO knowledge.project_document_mirror_bindings (principal_id, project_id, "
    "drive_id, item_id, status, reason, source_etag, source_path, index_admission_id, method, "
    "decided_at, status_since) VALUES (:p, :j, :d, 'I-1', {status}, 'some_reason', 'etag-1', "
    "'A/b.pdf', 'pdadm_synthetic01', 'receipt_etag_and_quickxorhash_v1', now(), now())"
)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_BINDING.format(status="'bound'"), "a_pdi_mirror_binding_status_is_known"),
        (
            _BINDING.format(status="'verified'"),
            "a_verified_pdi_mirror_binding_carries_its_evidence",
        ),
        (
            "UPDATE knowledge.project_document_mirror_roots SET library_subroot = '/abs'",
            "a_pdi_mirror_library_is_relative",
        ),
        (
            "UPDATE knowledge.project_document_mirror_roots SET mirror_root = 'a/../b'",
            "a_pdi_mirror_root_is_relative",
        ),
        (
            "INSERT INTO knowledge.project_document_mirror_receipt_rows (principal_id, "
            "project_id, drive_id, path, binding) VALUES (:p, :j, :d, 'a.pdf', 'guessed')",
            "a_pdi_receipt_row_binding_is_known",
        ),
        (
            "INSERT INTO knowledge.project_document_mirror_observations (principal_id, "
            "project_id, drive_id, path, version, size, mtime_ns, state, version_seen_at, "
            "updated_at) VALUES (:p, :j, :d, 'a.pdf', 'fv1_' || repeat('0', 64), 1, 1, "
            "'hashed', now(), now())",
            "a_hashed_pdi_mirror_observation_has_both_digests",
        ),
    ],
    ids=[
        "unknown_status",
        "verified_without_evidence",
        "absolute_library",
        "dotdot_root",
        "unknown_receipt_binding",
        "hashed_without_digests",
    ],
)
def test_the_frozen_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _root(empty_engine)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement, p=PRINCIPAL, j=PROJECT, d=DRIVE)

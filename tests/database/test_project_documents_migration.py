"""`02b6d8252972` adds the WP-PDI-1 admission catalog, additively (PDI-PLAT-04).

Drives the revision directly on an empty catalog: empty to head and back; the
revision adds exactly its eight tables; a downgrade refuses while a registration
exists and otherwise removes exactly those tables; the frozen CHECKs refuse what
the store never writes (a non-content join in the current projection, a torn
head, an activation that does not match its state, an unknown kind).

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
REVISION: Final = "02b6d8252972"
PARENT: Final = "b5d9f3a7c218"
PRINCIPAL: Final = "prn_pdimigration0001"
PROJECT: Final = "prj_pdimigration0001"
IDX: Final = "idx_" + "a" * 64
TABLES: Final = frozenset(
    {
        "project_document_registrations",
        "project_document_kind_states",
        "project_document_admissions",
        "project_document_heads",
        "project_document_observations",
        "project_document_items",
        "project_document_enrichment_rows",
        "project_document_current",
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


def _execute(engine: Engine, statement: str, **values: object) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), values)


def _registration(engine: Engine) -> None:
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
    _execute(
        engine,
        "INSERT INTO knowledge.project_document_kind_states (principal_id, project_id, kind, "
        "enabled, pointer_state, attempts, updated_at) VALUES (:p, :j, 'index', false, "
        "'unobserved', 0, now())",
        p=PRINCIPAL,
        j=PROJECT,
    )


def test_empty_to_head_to_empty(empty_engine: Engine) -> None:
    command.upgrade(_config(), "head")
    assert _tables(empty_engine) >= TABLES
    command.downgrade(_config(), "base")
    assert not TABLES & _tables(empty_engine)


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_a_downgrade_refuses_while_a_registration_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _registration(empty_engine)
    with pytest.raises(DBAPIError, match="refusing to downgrade 02b6d8252972"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO knowledge.project_document_kind_states (principal_id, project_id, kind, "
            "enabled, pointer_state, attempts, updated_at) VALUES (:p, :j, 'content', false, "
            "'unobserved', 0, now())",
            "a_pdi_kind_state_kind_is_known",
        ),
        (
            "INSERT INTO knowledge.project_document_heads (principal_id, project_id, kind, "
            "active_publication_id) VALUES (:p, :j, 'index', :idx)",
            "a_pdi_head_is_whole",
        ),
        (
            "UPDATE knowledge.project_document_kind_states SET failure_code = 'Bad Code', "
            "last_failure_at = now()",
            "a_pdi_failure_code_is_a_code",
        ),
        (
            "UPDATE knowledge.project_document_kind_states SET failure_code = 'artifact_corrupt'",
            "a_pdi_failure_names_its_time",
        ),
        (
            "UPDATE knowledge.project_document_kind_states SET pointer_state = 'deleted'",
            "a_pdi_pointer_state_is_known",
        ),
    ],
    ids=[
        "unknown_kind",
        "torn_head",
        "free_text_failure",
        "failure_without_time",
        "pointer_delete",
    ],
)
def test_the_frozen_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _registration(empty_engine)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement, p=PRINCIPAL, j=PROJECT, idx=IDX)


def test_the_current_projection_admits_only_content_joins(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    with empty_engine.connect() as connection:
        definition = connection.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'a_pdi_current_enrichment_is_eligible'"
            )
        ).scalar_one()
    assert "'current_content'" in definition
    assert "'current_path_fallback'" in definition
    for excluded in ("stale", "unresolved", "orphaned_unmatched", "invalid"):
        assert f"'{excluded}'" not in definition

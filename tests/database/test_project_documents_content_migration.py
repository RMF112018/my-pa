"""`b6f5f28938dd` adds the WP-PDI-2 CONTENT evidence catalog, additively (PDI-PLAT-07/08).

Drives the revision directly on an empty catalog: it adds exactly its nine
tables and widens the kind CHECKs to `content`; a downgrade refuses while a
CONTENT kind is enabled (or anything CONTENT is stored) and otherwise removes
exactly those tables, the disabled CONTENT kind rows, and restores the narrow
CHECKs. Every value here is synthetic.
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
REVISION: Final = "b6f5f28938dd"
PARENT: Final = "02b6d8252972"
PRINCIPAL: Final = "prn_pdicontentmig001"
PROJECT: Final = "prj_pdicontentmig001"
TABLES: Final = frozenset(
    {
        "project_document_content_objects",
        "project_document_content_passages",
        "project_document_content_observations",
        "project_document_content_deltas",
        "project_document_content_chain",
        "project_document_content_states",
        "project_document_content_checkpoints",
        "project_document_content_checkpoint_states",
        "project_document_content_withheld",
        "project_document_content_current",
    }
)
_CONTENT_KIND: Final = (
    "INSERT INTO knowledge.project_document_kind_states (principal_id, project_id, kind, "
    "enabled, pointer_state, attempts, updated_at) VALUES (:p, :j, 'content', :enabled, "
    "'unobserved', 0, now())"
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


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_the_kind_checks_widen_to_content_and_narrow_again(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _registration(empty_engine)
    _execute(empty_engine, _CONTENT_KIND, p=PRINCIPAL, j=PROJECT, enabled=False)
    _execute(
        empty_engine,
        "INSERT INTO knowledge.project_document_heads (principal_id, project_id, kind) "
        "VALUES (:p, :j, 'content')",
        p=PRINCIPAL,
        j=PROJECT,
    )
    command.downgrade(_config(), PARENT)  # a disabled, empty CONTENT kind is removed
    with pytest.raises(DBAPIError, match="a_pdi_kind_state_kind_is_known"):
        _execute(empty_engine, _CONTENT_KIND, p=PRINCIPAL, j=PROJECT, enabled=False)


def test_a_downgrade_refuses_while_content_is_enabled(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _registration(empty_engine)
    _execute(empty_engine, _CONTENT_KIND, p=PRINCIPAL, j=PROJECT, enabled=True)
    with pytest.raises(DBAPIError, match="refusing to downgrade b6f5f28938dd"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


def test_the_current_content_projection_selects_exactly_rank_one(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    with empty_engine.connect() as connection:
        definitions = [
            row[0]
            for row in connection.execute(
                text(
                    "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                    "JOIN pg_class t ON t.oid = c.conrelid "
                    "WHERE t.relname = 'project_document_content_current'"
                )
            )
        ]
        index = connection.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE indexname = 'one_pdi_selected_content_variant_per_item'"
            )
        ).scalar_one()
    assert any("variant_rank = 1" in d and "selected" in d for d in definitions)
    assert "UNIQUE" in index and "WHERE selected" in index

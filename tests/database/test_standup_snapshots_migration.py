"""`361d8c179150` adds the standup snapshot tables and the `standup_item` index kind.

Drives the revision directly: upgrade to it and see both tables and the widened
source-kind CHECK; downgrade one revision with nothing written and see them go
(and the index's `standup_item` rows deleted); and see the downgrade refuse,
deleting nothing, while a snapshot exists.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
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
REVISION: Final = "361d8c179150"
PARENT: Final = "52622d5f6336"
PRINCIPAL: Final = "prn_standupmigration1"
TABLES: Final = frozenset({"standup_list_snapshots", "standup_items"})


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names(schema=SCHEMA)) & TABLES


def _kinds_check(engine: Engine) -> str:
    checks = {
        check["name"]: str(check["sqltext"])
        for check in inspect(engine).get_check_constraints("embedding_chunks", schema=SCHEMA)
    }
    return checks["a_chunk_source_kind_is_known"]


def _chunk(engine: Engine, kind: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.embedding_chunks (principal_id, source_kind, source_id, "
                "source_version, chunk_no, model, dims, vector, text_digest, derived, "
                "chunking_version, created_at) VALUES (:p, :kind, 'l:K-1', 'v', 0, 'm', 1, "
                "'\\x0000803f'::bytea, :digest, false, 'chunks_v1', now())"
            ),
            {"p": PRINCIPAL, "kind": kind, "digest": "0" * 64},
        )


def _count(engine: Engine, kind: str) -> int:
    with engine.begin() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM knowledge.embedding_chunks WHERE source_kind = :k"),
                {"k": kind},
            ).scalar_one()
        )


def _snapshot(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.standup_list_snapshots (snapshot_id, principal_id, "
                "list_name, sha256, size_bytes, workspace_id, path, as_of_date, exported_at, "
                "ingested_at, parser_version, row_count, rows_rejected, parse_warnings, "
                "warning_codes) VALUES ('stls_migration0001', :p, 'standup-tracking', :sha, 10, "
                "'mcp', 'My PA/Meetings/x/standup-tracking.csv', :on, :at, :at, "
                "'standup_csv_v1', 1, 0, 0, ARRAY[]::text[])"
            ),
            {"p": PRINCIPAL, "sha": "a" * 64, "on": date(2026, 12, 4), "at": datetime.now(UTC)},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.standup_items (principal_id, snapshot_id, item_key, "
                "row_no, status) VALUES (:p, 'stls_migration0001', 'K-1', 1, 'open')"
            ),
            {"p": PRINCIPAL},
        )


def test_this_revision_adds_the_tables_and_the_index_kind(engine_at_revision: Engine) -> None:
    assert _tables(engine_at_revision) == TABLES
    assert "standup_item" in _kinds_check(engine_at_revision)
    _chunk(engine_at_revision, "standup_item")
    assert _count(engine_at_revision, "standup_item") == 1


def test_the_downgrade_drops_the_tables_and_the_derived_index_rows(
    engine_at_revision: Engine,
) -> None:
    _chunk(engine_at_revision, "standup_item")
    _chunk(engine_at_revision, "task")
    command.downgrade(_config(), PARENT)
    assert _tables(engine_at_revision) == set()
    assert "standup_item" not in _kinds_check(engine_at_revision)
    assert _count(engine_at_revision, "standup_item") == 0
    assert _count(engine_at_revision, "task") == 1
    with pytest.raises(DBAPIError, match="a_chunk_source_kind_is_known"):
        _chunk(engine_at_revision, "standup_item")
    command.upgrade(_config(), REVISION)
    assert _tables(engine_at_revision) == TABLES


def test_the_downgrade_refuses_while_a_snapshot_exists(engine_at_revision: Engine) -> None:
    _snapshot(engine_at_revision)
    _chunk(engine_at_revision, "standup_item")
    with pytest.raises(DBAPIError, match="refusing to downgrade 361d8c179150"):
        command.downgrade(_config(), PARENT)
    assert _tables(engine_at_revision) == TABLES
    assert _count(engine_at_revision, "standup_item") == 1

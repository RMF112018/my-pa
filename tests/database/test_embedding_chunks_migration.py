"""`d6e0505b3e2e` is what creates the shared vector index (WP-LMR-1).

Drives the revision directly: upgrade to it and see the table, its prefilter index
and its CHECKs; downgrade exactly one revision and see the table go and the parent
stand; upgrade again. The downgrade drops a derived, rebuildable index, so it does
not refuse while rows exist (the revision's docstring says why).
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "d6e0505b3e2e"
TABLE: Final = "embedding_chunks"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _parent() -> str:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    return revision.down_revision


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _has_table(engine: Engine) -> bool:
    return inspect(engine).has_table(TABLE, schema=SCHEMA)


def test_this_revision_creates_the_table_its_index_and_its_checks(
    engine_at_revision: Engine,
) -> None:
    assert _has_table(engine_at_revision)
    inspector = inspect(engine_at_revision)
    [index] = inspector.get_indexes(TABLE, schema=SCHEMA)
    assert index["name"] == "embedding_chunks_by_prefilter"
    assert index["column_names"] == ["principal_id", "source_kind", "project_id", "item_time"]
    checks = {check["name"] for check in inspector.get_check_constraints(TABLE, schema=SCHEMA)}
    assert {
        "a_chunk_source_kind_is_known",
        "a_chunk_vector_has_its_dimensions",
        "principal_id_is_an_opaque_identifier",
    } <= checks
    primary = inspector.get_pk_constraint(TABLE, schema=SCHEMA)["constrained_columns"]
    assert primary == [
        "principal_id",
        "source_kind",
        "source_id",
        "source_version",
        "chunk_no",
        "model",
    ]
    with engine_at_revision.connect() as connection:
        extensions = set(connection.execute(text("SELECT extname FROM pg_extension")).scalars())
    assert "vector" not in extensions
    columns = {column["name"]: column for column in inspector.get_columns(TABLE, schema=SCHEMA)}
    assert type(columns["vector"]["type"]).__name__ == "BYTEA"


def test_this_revision_is_what_creates_it(engine_at_revision: Engine) -> None:
    with engine_at_revision.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.embedding_chunks (principal_id, source_kind, source_id, "
                "source_version, chunk_no, model, dims, vector, text_digest, derived, "
                "chunking_version, created_at) VALUES ('prn_lmrmigration01', "
                "'meeting_transcript', 'mtr_x', '1', 0, 'm', 2, :vector, "
                ":digest, false, 'chunks_v1', :at)"
            ),
            {
                "vector": struct.pack("<2f", 0.6, 0.8),
                "digest": "a" * 64,
                "at": datetime(2026, 12, 5, tzinfo=UTC),
            },
        )
    command.downgrade(_config(), _parent())
    assert not _has_table(engine_at_revision)
    command.upgrade(_config(), REVISION)
    assert _has_table(engine_at_revision)

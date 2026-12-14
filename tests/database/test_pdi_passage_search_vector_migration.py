"""`3f8a6d2c9e17` stores the lexical passage vector and indexes the projection, additively.

Drives the revision directly on an empty catalog: it adds the generated, stored
`search_vector` to `project_document_content_passages` with exactly the
expression the WP-PDI-3 GIN expression index covers, a GIN index on it, and a
`(principal_id, project_id, version_key)` index on the CONTENT projection; a
downgrade restores the previous catalog. Synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "3f8a6d2c9e17"
PARENT: Final = "e2a7c4f9b1d6"
PASSAGES: Final = "project_document_content_passages"
CURRENT: Final = "project_document_content_current"
VECTOR_INDEX: Final = "project_document_content_passages_search_vector"
CURRENT_INDEX: Final = "project_document_content_current_by_version"
#: The WP-PDI-3 expression index the stored column restates.
EXPRESSION_INDEX: Final = "project_document_content_passages_search"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _columns(engine: Engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table, SCHEMA)}


def _indexes(engine: Engine, table: str) -> dict[str, str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = :s AND tablename = :t"
            ),
            {"s": SCHEMA, "t": table},
        ).all()
    return {row.indexname: row.indexdef for row in rows}


def _generated(engine: Engine) -> tuple[str, str]:
    """The column's generation kind and expression, as PostgreSQL stores them."""
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT a.attgenerated, pg_get_expr(d.adbin, d.adrelid) "
                "FROM pg_attribute a JOIN pg_attrdef d "
                "ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                "WHERE a.attrelid = 'knowledge.project_document_content_passages'::regclass "
                "AND a.attname = 'search_vector'"
            )
        ).one()
    return str(row[0]), str(row[1])


def test_the_revision_adds_the_stored_vector_and_both_indexes(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    before = _columns(empty_engine, PASSAGES)
    before_current = set(_indexes(empty_engine, CURRENT))
    command.upgrade(_config(), REVISION)
    assert _columns(empty_engine, PASSAGES) - before == {"search_vector"}
    kind, expression = _generated(empty_engine)
    assert kind == "s"  # stored
    # Exactly the WP-PDI-3 expression index's expression, as PostgreSQL renders it.
    indexes = _indexes(empty_engine, PASSAGES)
    assert expression in indexes[EXPRESSION_INDEX]
    assert indexes[VECTOR_INDEX].endswith("USING gin (search_vector)")
    added = set(_indexes(empty_engine, CURRENT)) - before_current
    assert added == {CURRENT_INDEX}
    assert _indexes(empty_engine, CURRENT)[CURRENT_INDEX].endswith(
        "USING btree (principal_id, project_id, version_key)"
    )


def test_a_downgrade_restores_the_previous_catalog(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    before = (
        _columns(empty_engine, PASSAGES),
        _indexes(empty_engine, PASSAGES),
        _indexes(empty_engine, CURRENT),
    )
    command.upgrade(_config(), REVISION)
    command.downgrade(_config(), PARENT)
    after = (
        _columns(empty_engine, PASSAGES),
        _indexes(empty_engine, PASSAGES),
        _indexes(empty_engine, CURRENT),
    )
    assert after == before

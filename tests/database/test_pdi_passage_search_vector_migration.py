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


_PRN: Final = "prn_pdivectormig01"
_PRJ: Final = "prj_pdivectormig01"
#: Synthetic passages exercising the separators the expression splits on and non-ASCII text.
_TEXTS: Final = (
    "Alpha.beta_gamma-delta/epsilon synthetic passage",
    "Zeta eta-theta: synthetic ÄÖÜ naïve façade 12.5 mm",
)


def _insert(engine: Engine, ordinal: int, body: str) -> None:
    """One passage row; the object FK is out of scope here (replica role skips it)."""
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(
            text(
                "INSERT INTO knowledge.project_document_content_passages (principal_id, "
                "project_id, version_key, ordinal, locator, text, extraction_method, coverage) "
                "VALUES (:p, :j, 'v_synthetic', :o, :l, :t, 'synthetic', 'complete_for_profile')"
            ),
            {"p": _PRN, "j": _PRJ, "o": ordinal, "l": f"p{ordinal}", "t": body},
        )


def _mismatches(engine: Engine) -> list[int]:
    """Passages whose stored vector is null or differs from the WP-PDI-3 expression."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT ordinal FROM knowledge.project_document_content_passages "
                "WHERE search_vector IS NULL OR search_vector IS DISTINCT FROM "
                "to_tsvector('simple'::regconfig, translate(text, './_-', '    ')) "
                "ORDER BY ordinal"
            )
        ).all()
    return [row[0] for row in rows]


def test_existing_passages_get_the_expression_s_vector_and_keep_their_rows_on_downgrade(
    empty_engine: Engine,
) -> None:
    """Corrective cycle 1: a non-empty catalog. The rewrite computes every existing
    row's vector, a row written afterwards gets one too, and the downgrade drops only
    the derived column."""
    command.upgrade(_config(), PARENT)
    for ordinal, body in enumerate(_TEXTS, start=1):
        _insert(empty_engine, ordinal, body)
    command.upgrade(_config(), REVISION)
    with empty_engine.connect() as connection:
        populated = connection.execute(
            text(
                "SELECT count(*) FROM knowledge.project_document_content_passages "
                "WHERE search_vector IS NOT NULL"
            )
        ).scalar_one()
        found = (
            connection.execute(
                text(
                    "SELECT ordinal FROM knowledge.project_document_content_passages "
                    "WHERE search_vector @@ to_tsquery('simple', 'gamma & epsilon')"
                )
            )
            .scalars()
            .all()
        )
    assert populated == len(_TEXTS)
    assert _mismatches(empty_engine) == []
    assert found == [1]  # the separators split `beta_gamma-delta/epsilon`
    _insert(empty_engine, len(_TEXTS) + 1, "Later synthetic.row_written-after the upgrade")
    assert _mismatches(empty_engine) == []
    command.downgrade(_config(), PARENT)
    assert "search_vector" not in _columns(empty_engine, PASSAGES)
    with empty_engine.connect() as connection:
        kept = (
            connection.execute(
                text(
                    "SELECT text FROM knowledge.project_document_content_passages ORDER BY ordinal"
                )
            )
            .scalars()
            .all()
        )
    assert kept[: len(_TEXTS)] == list(_TEXTS) and len(kept) == len(_TEXTS) + 1

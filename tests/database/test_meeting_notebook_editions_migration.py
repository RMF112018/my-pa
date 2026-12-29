"""`a3d07c5e91b4` adds the notebook edition ledger, additively (MPI-DDEP D3 R02B).

On a disposable database: the table comes and goes alone and leaves every other table as
it was, equals its declaration, refuses a malformed row, and is not dropped while it
holds one.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, MetaData, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence import tables
from tests.database.test_meeting_notebook_editions_store import put
from tests.unit.test_meeting_notebook_editions import mtg, occurrence

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "a3d07c5e91b4"
(MIGRATION,) = (ROOT / "migrations" / "versions").glob(f"*_{REVISION}_*.py")
_NAMESPACE: dict[str, object] = {}
exec(compile(MIGRATION.read_text(), str(MIGRATION), "exec"), _NAMESPACE)  # noqa: S102
PREVIOUS: Final = str(_NAMESPACE["down_revision"])
TABLE: Final = "meeting_notebook_editions"
PRINCIPAL: Final = "prn_editions0001"
EDITION: Final = "ned_" + "a" * 32

_CATALOG: Final = {
    "constraints": "SELECT con.conname, pg_get_constraintdef(con.oid) FROM pg_constraint con "
    "JOIN pg_class c ON c.oid = con.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :schema",
    "columns": "SELECT table_name, column_name, udt_name, is_nullable, "
    "coalesce(column_default, '') FROM information_schema.columns WHERE table_schema = :schema",
    "indexes": "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :schema",
}


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(empty_database_url)
    try:
        yield built
    finally:
        built.dispose()


def _catalog(engine: Engine, only: str = "", schema: str = "knowledge") -> dict[str, list[str]]:
    with engine.connect() as connection:
        return {
            part: sorted(
                str([str(v).replace(f"{schema}.", "") for v in row])
                for row in connection.execute(text(query), {"schema": schema})
                if only in str(row)
            )
            for part, query in _CATALOG.items()
        }


def _row(engine: Engine, **changes: object) -> None:
    row: dict[str, object] = {
        "principal": PRINCIPAL,
        "edition": EDITION,
        "meeting": mtg(1),
        "phase": "primary",
        "state": "planned",
        "path": "/a",
        "version": 1,
        "body": json.dumps({"edition_id": EDITION, "state": "planned"}),
        **changes,
    }
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO knowledge.{TABLE} VALUES (:principal, :edition, :meeting,"  # noqa: S608
                " :phase, :state, :path, now(), :version, CAST(:body AS jsonb))"
            ),
            row,
        )


def test_the_table_comes_and_goes_alone(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    before = _catalog(engine)
    command.upgrade(_config(), REVISION)
    assert TABLE in inspect(engine).get_table_names(schema="knowledge")
    after = _catalog(engine)
    for part, rows in before.items():
        assert set(rows) <= set(after[part])
        added = set(after[part]) - set(rows)
        assert added and all(
            "notebook_edition" in row or "opaque_identifier" in row for row in added
        )
    command.downgrade(_config(), PREVIOUS)
    assert _catalog(engine) == before


def test_the_table_equals_its_declaration(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    scratch = MetaData(schema="declared")
    for name in ("projects", "meeting_series", "meetings", TABLE):
        tables.METADATA.tables[f"knowledge.{name}"].to_metadata(
            scratch,
            schema="declared",
            referred_schema_fn=lambda _table, _to, _constraint, _referred: "declared",
        )
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA declared"))
        scratch.create_all(connection)

    def shape(schema: str) -> list[list[tuple[str, ...]]]:
        where = f"'{schema}.{TABLE}'::regclass"
        queries = (
            f"SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid={where}",  # noqa: S608
            "SELECT attname, atttypid::regtype::text, attnotnull::text FROM pg_attribute "  # noqa: S608
            f"WHERE attrelid = {where} AND attnum > 0",
            f"SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid = {where}",  # noqa: S608
        )
        with engine.connect() as connection:
            return [
                sorted(
                    tuple(str(v).replace(f"{schema}.", "") for v in row)
                    for row in connection.exec_driver_sql(query)
                )
                for query in queries
            ]

    assert all(shape("knowledge"))
    assert shape("knowledge") == shape("declared")


@pytest.mark.parametrize(
    "wrong",
    [
        {"principal": "someone"},
        {"meeting": mtg(2)},
        {"edition": "ned_x", "body": '{"edition_id": "ned_x", "state": "planned"}'},
        {"phase": "other"},
        {"state": "delivered", "body": json.dumps({"edition_id": EDITION, "state": "delivered"})},
        {"state": "held"},
        {"path": ""},
        {"version": 0},
        {"body": "{}"},
        {"body": json.dumps({"edition_id": "ned_" + "b" * 32, "state": "planned"})},
    ],
)
def test_a_malformed_row_is_refused(engine: Engine, wrong: dict[str, object]) -> None:
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    with pytest.raises(DBAPIError):
        _row(engine, **wrong)
    _row(engine)


def test_a_table_that_holds_an_edition_is_not_dropped(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    _row(engine)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    with engine.begin() as connection:
        assert connection.execute(text(f"SELECT count(*) FROM knowledge.{TABLE}")).scalar() == 1  # noqa: S608
        connection.execute(text(f"DELETE FROM knowledge.{TABLE}"))  # noqa: S608
    command.downgrade(_config(), PREVIOUS)
    assert TABLE not in inspect(engine).get_table_names(schema="knowledge")

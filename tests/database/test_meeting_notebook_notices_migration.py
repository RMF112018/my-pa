"""`d6f2b18e4a07` adds the holds of older notebooks and the outbox, additively (MPI-DDEP 07).

On a disposable database: up, down and up again over the rows of the revisions before it, the
two tables equal their declarations, refuse malformed rows, and are not dropped while they
hold one.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from sqlalchemy import Engine, MetaData, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence import tables
from tests.database.test_meeting_notebook_editions_migration import (
    _catalog,
    _config,
)
from tests.database.test_meeting_notebook_editions_migration import (
    _row as edition_row,
)
from tests.database.test_meeting_notebook_editions_store import put
from tests.unit.test_meeting_notebook_editions import mtg, occurrence

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "d6f2b18e4a07"
PREVIOUS: Final = "a3d07c5e91b4"
HOLDS: Final = "meeting_notebook_holds"
NOTICES: Final = "meeting_notebook_notices"
PRINCIPAL: Final = "prn_editions0001"
NOTICE: Final = "ntc_" + "a" * 32


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(empty_database_url)
    try:
        yield built
    finally:
        built.dispose()


def _hold(engine: Engine, **changes: object) -> None:
    row = {"principal": PRINCIPAL, "meeting": mtg(1), "version": 1,
           "body": json.dumps({"meeting_id": mtg(1), "held_refreshes": []}), **changes}  # fmt: skip
    with engine.begin() as connection:
        connection.execute(
            text(f"INSERT INTO knowledge.{HOLDS} VALUES (:principal, :meeting, :version,"  # noqa: S608
                 " CAST(:body AS jsonb))"),
            row,
        )  # fmt: skip


def _body(state: str, notice: str = NOTICE, sent: str | None = None) -> str:
    return json.dumps({"notice_id": notice, "state": state, "sent_at": sent})


def _notice(engine: Engine, **changes: object) -> None:
    row = {"principal": PRINCIPAL, "notice": NOTICE, "meeting": mtg(1), "ledger": "older",
           "state": "pending", "next": None, "version": 1, "body": _body("pending"),
           **changes}  # fmt: skip
    with engine.begin() as connection:
        connection.execute(
            text(f"INSERT INTO knowledge.{NOTICES} VALUES (:principal, :notice, :meeting,"  # noqa: S608
                 " :ledger, :state, now(), CAST(:next AS timestamptz), :version,"
                 " CAST(:body AS jsonb))"),
            row,
        )  # fmt: skip


def test_up_down_and_up_again_leaves_every_earlier_row(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    edition_row(engine)
    before = _catalog(engine)
    for _ in range(2):
        command.upgrade(_config(), REVISION)
        assert {HOLDS, NOTICES} <= set(inspect(engine).get_table_names(schema="knowledge"))
        after = _catalog(engine)
        for part, rows in before.items():
            assert set(rows) <= set(after[part])
            assert all(
                "notebook_hold" in row or "notebook_notice" in row or "opaque_identifier" in row
                for row in set(after[part]) - set(rows)
            )
        command.downgrade(_config(), PREVIOUS)
        assert _catalog(engine) == before
    with engine.connect() as connection:
        rows = connection.scalar(text("SELECT count(*) FROM knowledge.meeting_notebook_editions"))
    assert rows == 1


@pytest.mark.parametrize("table", [HOLDS, NOTICES])
def test_each_table_equals_its_declaration(engine: Engine, table: str) -> None:
    command.upgrade(_config(), REVISION)
    scratch = MetaData(schema="declared")
    for name in ("projects", "meeting_series", "meetings", table):
        tables.METADATA.tables[f"knowledge.{name}"].to_metadata(
            scratch,
            schema="declared",
            referred_schema_fn=lambda _table, _to, _constraint, _referred: "declared",
        )
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA declared"))
        scratch.create_all(connection)

    def shape(schema: str) -> list[list[tuple[str, ...]]]:
        where = f"'{schema}.{table}'::regclass"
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


def test_malformed_rows_are_refused(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    other = "ntc_" + "b" * 32
    for wrong in (
        {"principal": "someone"},
        {"meeting": mtg(2)},
        {"version": 0},
        {"body": "{}"},
        {"body": json.dumps({"meeting_id": mtg(1), "held_refreshes": {}})},
    ):
        with pytest.raises(DBAPIError):
            _hold(engine, **wrong)
    for wrong in (
        {"principal": "someone"},
        {"meeting": mtg(2)},
        {"notice": "ntc_x", "body": _body("pending", "ntc_x")},
        {"ledger": "report"},
        {"state": "told", "body": _body("told")},
        {"state": "sending", "body": _body("sending")},  # without its lease
        {"state": "sent", "body": _body("sent")},  # without its moment
        {"body": _body("pending", sent="2027-01-11T09:00:00Z")},
        {"body": _body("pending", other)},
        {"state": "uncertain"},
        {"version": 0},
    ):
        with pytest.raises(DBAPIError):
            _notice(engine, **wrong)
    _hold(engine)
    _notice(engine)


@pytest.mark.parametrize("which", [HOLDS, NOTICES])
def test_a_table_that_holds_a_row_is_not_dropped(engine: Engine, which: str) -> None:
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    (_hold if which == HOLDS else _notice)(engine)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    with engine.begin() as connection:
        assert connection.scalar(text(f"SELECT count(*) FROM knowledge.{which}")) == 1  # noqa: S608
        connection.execute(text(f"DELETE FROM knowledge.{which}"))  # noqa: S608
    command.downgrade(_config(), PREVIOUS)

"""`e5a1c93d7f20` adds the orders, receipts and lock of the protected prep write (MPI-DDEP 07).

On a disposable database: up, down and up again over the rows of the revisions before it, the
tables equal their declarations, refuse malformed rows, and are not dropped while they hold one.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final

import pytest
from alembic import command
from sqlalchemy import Engine, MetaData, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence import tables
from tests.database.test_meeting_notebook_editions_migration import _catalog, _config
from tests.database.test_meeting_notebook_editions_migration import _row as edition_row
from tests.database.test_meeting_notebook_editions_store import put
from tests.unit.test_meeting_notebook_editions import mtg, occurrence

pytestmark = pytest.mark.database

REVISION: Final = "e5a1c93d7f20"
PREVIOUS: Final = "d6f2b18e4a07"
ORDERS: Final = "prep_write_orders"
RECEIPTS: Final = "prep_write_receipts"
LOCKS: Final = "prep_commit_locks"
SHA: Final = "a" * 64
ROWS: Final[dict[str, dict[str, object]]] = {
    ORDERS: {
        "principal_id": "prn_editions0001", "job_id": "pdj_" + "a" * 32, "attempt": 1,
        "meeting_id": mtg(1), "body_sha256": SHA, "register_id": "open-items:prj_synthetic0001",
        "register_version": f"sha256:{SHA}", "body": "{}",
    },
    RECEIPTS: {
        "principal_id": "prn_editions0001", "job_id": "pdj_" + "a" * 32, "attempt": 1,
        "meeting_id": mtg(1), "expected_head": 0, "committed_version": 1,
        "prep_version_id": "one", "prep_run_id": "one", "body_sha256": SHA, "stored_sha256": SHA,
        "register_id": "open-items:prj_synthetic0001",
        "expected_register_version": f"sha256:{SHA}",
        "committed_register_version": f"sha256:{SHA}",
        "committed_at": "2027-01-19T12:00:00Z",
    },
    LOCKS: {"principal_id": "prn_editions0001", "holder": "worker-1"},
}  # fmt: skip


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(empty_database_url)
    try:
        yield built
    finally:
        built.dispose()


def store(engine: Engine, table: str, **changes: object) -> None:
    row = ROWS[table] | changes
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO knowledge.{table} ({', '.join(row)})"  # noqa: S608
                f" VALUES ({', '.join(f':{name}' for name in row)})"
            ),
            row,
        )


def test_up_down_and_up_again_leaves_every_earlier_row(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    edition_row(engine)
    before = _catalog(engine)
    for _ in range(2):
        command.upgrade(_config(), REVISION)
        assert ROWS.keys() <= set(inspect(engine).get_table_names(schema="knowledge"))
        after = _catalog(engine)
        assert all(set(rows) <= set(after[part]) for part, rows in before.items())
        command.downgrade(_config(), PREVIOUS)
        assert _catalog(engine) == before
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM knowledge.meetings")) == 1
        rows = connection.scalar(text("SELECT count(*) FROM knowledge.meeting_notebook_editions"))
    assert rows == 1


def test_each_table_equals_its_declaration(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    scratch = MetaData(schema="declared")
    for name in ("projects", "meeting_series", "meetings", *ROWS):
        tables.METADATA.tables[f"knowledge.{name}"].to_metadata(
            scratch,
            schema="declared",
            referred_schema_fn=lambda _table, _to, _constraint, _referred: "declared",
        )
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA declared"))
        scratch.create_all(connection)

    def shape(schema: str, table: str) -> list[list[tuple[str, ...]]]:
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

    for table in ROWS:
        assert all(shape("knowledge", table))
        assert shape("knowledge", table) == shape("declared", table)


def test_malformed_rows_are_refused(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    with pytest.raises(DBAPIError):
        store(engine, RECEIPTS)  # a receipt without its order
    wrong: dict[str, tuple[dict[str, object], ...]] = {
        ORDERS: (
            {"principal_id": "someone"}, {"job_id": "job"}, {"attempt": 0}, {"meeting_id": mtg(2)},
            {"body_sha256": "x"}, {"register_version": "1"},
        ),
        RECEIPTS: (
            {"meeting_id": mtg(2)}, {"committed_version": 2}, {"attempt": 2},
            {"expected_head": -1, "committed_version": 0},
            {"committed_register_version": "sha256:" + "b" * 64},
        ),
        LOCKS: ({"principal_id": "someone"}, {"holder": ""}),
    }  # fmt: skip
    for table, changes in wrong.items():
        for change in changes:
            with pytest.raises(DBAPIError):
                store(engine, table, **change)
        store(engine, table)
        with pytest.raises(DBAPIError):
            store(engine, table)  # one of each, not two


@pytest.mark.parametrize("which", [ORDERS, RECEIPTS, LOCKS])
def test_a_table_that_holds_a_row_is_not_dropped(engine: Engine, which: str) -> None:
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        put(connection, occurrence(1))
    if which == RECEIPTS:
        store(engine, ORDERS)
    store(engine, which)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    with engine.begin() as connection:
        for table in (RECEIPTS, ORDERS, LOCKS):
            connection.execute(text(f"DELETE FROM knowledge.{table}"))  # noqa: S608
    command.downgrade(_config(), PREVIOUS)

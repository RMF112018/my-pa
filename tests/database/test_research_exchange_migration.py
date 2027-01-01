"""`4d9b7e2c6a15` adds the requests to the researchers outside, and the wakes laid for them.

On a disposable database: up, down and up again over the revisions before it, the tables equal
their declarations, refuse malformed rows, and are not dropped while they hold one.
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
from tests.pins import ALEMBIC_HEAD

pytestmark = pytest.mark.database

REVISION: Final = ALEMBIC_HEAD
PREVIOUS: Final = "1a6e9f3b5c48"
ME: Final = "prn_exchange0001"
ROWS: Final[dict[str, dict[str, object]]] = {
    "research_exchanges": {
        "principal_id": ME, "request_id": "req_synthetic1", "pipeline": "MPI-DDEP",
        "roles": ["DOCUMENTS", "MEETINGS"], "job_id": "pdj_" + "a" * 32, "job_attempt": 1,
        "body": b"{}", "opened_at": "2027-01-19T15:00:00Z", "lanes_due": "2027-01-19T15:40:00Z",
        "synthesis_due": "2027-01-19T16:00:00Z", "closed_at": None, "outcome": None,
    },
    "research_exchange_wakes": {
        "principal_id": ME, "nonce": "synthetic-wake-0001", "request_id": "req_synthetic1",
        "role": "SYNTHESIS", "attempt": 1, "laid_at": "2027-01-19T15:00:00Z", "not_sent": None,
    },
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


def test_up_down_and_up_again_leaves_what_was_there(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    before = _catalog(engine)
    body = text(
        "SELECT prosrc FROM pg_proc WHERE oid = 'knowledge.a_research_record_stays()'::regprocedure"
    )
    with engine.connect() as link:
        old = link.execute(body).scalar_one()
    for _ in range(2):
        command.upgrade(_config(), REVISION)
        assert ROWS.keys() <= set(inspect(engine).get_table_names(schema="knowledge"))
        after = _catalog(engine)
        assert all(set(rows) <= set(after[part]) for part, rows in before.items())
        command.downgrade(_config(), PREVIOUS)
        assert _catalog(engine) == before
        with engine.connect() as link:
            assert link.execute(body).scalar_one() == old
            gone = "SELECT to_regprocedure('knowledge.forget_research_records(text, timestamptz)')"
            assert link.execute(text(gone)).scalar_one() is None


def test_no_login_can_put_a_function_of_its_own_under_these(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    fixed = text(
        "SELECT proconfig FROM pg_proc WHERE pronamespace = 'knowledge'::regnamespace"
        " AND proname IN ('a_research_record_stays', 'forget_research_records')"
    )
    with engine.connect() as link:
        found = link.scalars(fixed).all()
    assert found == [["search_path=pg_catalog, pg_temp"]] * 2


def test_each_table_equals_its_declaration(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    scratch = MetaData(schema="declared")
    for name in ROWS:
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


def test_malformed_rows_are_refused_and_a_stored_one_keeps_the_tables(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    wrong: dict[str, tuple[dict[str, object], ...]] = {
        "research_exchanges": (
            {"request_id": "../up"}, {"request_id": "short"}, {"pipeline": "OTHER"},
            {"roles": []}, {"roles": ["SYNTHESIS"]}, {"job_attempt": None}, {"job_id": None},
            {"lanes_due": "2027-01-19T15:00:00Z"}, {"synthesis_due": "2027-01-19T15:40:00Z"},
            {"outcome": "late"}, {"closed_at": "2027-01-19T16:00:00Z"},
            {"principal_id": "someone"},
        ),
        "research_exchange_wakes": (
            {"role": "OTHER"}, {"attempt": 0}, {"attempt": 3}, {"request_id": "req_synthetic2"},
            {"principal_id": "prn_exchange0002"},
        ),
    }  # fmt: skip
    for table, changes in wrong.items():
        for change in changes:
            with pytest.raises(DBAPIError):
                store(engine, table, **change)
        store(engine, table)
    with pytest.raises(DBAPIError):  # an attempt of a job is researched once
        store(engine, "research_exchanges", request_id="req_synthetic2")
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM knowledge.research_exchanges")) == 1

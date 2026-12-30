"""`f0b7d24c8e16` adds the prep worker's stages and the stores of the research roles.

On a disposable database: up, down and up again over the rows of the revisions before it, the
tables equal their declarations, refuse malformed rows, and are not dropped while they hold one.
Who may store what is tested in `test_prep_service`.
"""

from __future__ import annotations

import hashlib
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

REVISION: Final = "f0b7d24c8e16"
PREVIOUS: Final = "e5a1c93d7f20"
SHA: Final = "a" * 64
ME: Final = "prn_editions0001"
JOB: Final = "pdj_" + "a" * 32
ROWS: Final[dict[str, dict[str, object]]] = {
    "prep_worker_runs": {
        "principal_id": ME, "run_id": "pwr_" + "a" * 32, "worker": "w", "stage": "researching",
        "is_open": True, "job_id": JOB, "attempt": 1, "row_version": 1,
        "updated_at": "2027-01-19T12:00:00Z", "body": "{}",
    },
    "prep_research_attempts": {"principal_id": ME, "attempt_id": "w1"},
    "prep_research_returns": {
        "principal_id": ME, "job_id": JOB, "attempt": 1, "body": b"x",
        "sha256": hashlib.sha256(b"x").hexdigest(),
    },
    "prep_research_earlier": {"principal_id": ME, "meeting_id": mtg(1), "body": b"x"},
    "research_role_members": {"principal_id": ME, "member": "x", "part": "reader"},
    "research_records": {
        "principal_id": ME, "kind": "capture", "request_id": "r", "name": "x", "body": b"x",
        "sha256": "", "written_by": "", "written_at": "2027-01-19T12:00:00Z",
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


WRONG: Final[dict[str, tuple[dict[str, object], ...]]] = {
    "prep_worker_runs": (
        {"stage": "somewhere"}, {"is_open": False}, {"job_id": None}, {"attempt": None},
        {"job_id": None, "attempt": None}, {"run_id": "x"}, {"row_version": 0}, {"worker": ""},
    ),
    "prep_research_attempts": ({"attempt_id": ""}, {"principal_id": "someone"}),
    "prep_research_returns": ({"sha256": SHA}, {"attempt": 2}),
    "prep_research_earlier": ({"meeting_id": mtg(2)},),
    "research_role_members": ({"part": "friend"}, {"member": ""}),
    "research_records": (
        {"kind": "rumour"}, {"request_id": None}, {"kind": "approval"}, {"kind": "request"},
    ),
}  # fmt: skip


def ready(engine: Engine, table: str) -> None:
    """What a row of this table needs to be there first."""
    with engine.begin() as connection:
        put(connection, occurrence(1))
        if table == "research_records":
            connection.execute(
                text(
                    "INSERT INTO knowledge.research_role_members (principal_id, member, part)"
                    " VALUES (:me, session_user, 'reader')"
                ),
                {"me": ME},
            )
    if table == "prep_research_returns":
        store(engine, "prep_worker_runs")


@pytest.mark.parametrize("table", sorted(ROWS))
def test_a_table_refuses_what_is_malformed_and_is_not_dropped_with_a_row(
    engine: Engine, table: str
) -> None:
    command.upgrade(_config(), REVISION)
    ready(engine, table)
    for change in WRONG[table]:
        with pytest.raises(DBAPIError):
            store(engine, table, **change)
    store(engine, table)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    with engine.connect() as connection:
        assert connection.scalar(text(f"SELECT count(*) FROM knowledge.{table}")) == 1  # noqa: S608

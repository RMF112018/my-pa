"""File publications, provisional revision `b1d4d3c449c9` (BWFP WP2).

The identifier and parent await the integrator's allocation; only `REVISION`
names one here, and the parent is read from the revision.

* **the freeze** -- the revision imports nothing from the package, writes no
  row, grants nothing and names no table it did not make;
* on disposable databases: up from a database that already holds files-plane
  rows, which stay byte for byte; the seven tables equal their `tables.py`
  declarations; the downgrade refuses while a publication exists and is
  otherwise clean; a held lock aborts it with `55P03`; a failed upgrade leaves
  nothing.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, MetaData, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence import tables

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "b1d4d3c449c9"
(MIGRATION,) = (ROOT / "migrations" / "versions").glob(f"*_{REVISION}_*.py")
TABLES: Final = (
    "file_publications",
    "file_publication_parents",
    "file_publication_items",
    "file_publication_issuances",
    "file_publication_attempts",
    "file_publication_outbox",
    "file_publication_reservations",
)
FUNCTION: Final = "a_file_publication_row_moves_forward"
P: Final = "prn_filepublicationmig"
WHEN: Final = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
CLIENT: Final = "remote_client:gcrt_" + "c" * 40


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _namespace() -> dict[str, object]:
    namespace: dict[str, object] = {}
    exec(compile(MIGRATION.read_text(), str(MIGRATION), "exec"), namespace)  # noqa: S102
    return namespace


PREVIOUS: Final = str(_namespace()["down_revision"])


def test_the_revision_has_one_parent_in_this_tree() -> None:
    assert _namespace()["revision"] == REVISION
    assert len(list(MIGRATION.parent.glob(f"*_{PREVIOUS}_*.py"))) == 1


def test_the_revision_is_frozen_additive_and_grants_nothing() -> None:
    source = MIGRATION.read_text()
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else node.names[0].name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import | ast.ImportFrom)
    }
    assert imported == {"__future__", "typing", "alembic"}
    code = source.split('"""', 2)[2].upper()
    for statement in ("INSERT INTO", "DELETE FROM", "UPDATE KNOWLEDGE", "GRANT ", "REVOKE ",
                      "ALTER TABLE", "OWNER TO", "CREATE OR REPLACE"):  # fmt: skip
        assert statement not in code, statement
    assert "SET LOCAL LOCK_TIMEOUT = '10S'" in code
    named = {name.lower() for name in re.findall(r"KNOWLEDGE\.([A-Z_]+)", code)}
    assert named - {""} == {*TABLES, FUNCTION, "file_workspace_relations_refuse_truncate"}


def test_no_column_can_hold_a_token_a_body_or_a_host_path() -> None:
    for table in TABLES:
        names = {column.name for column in tables.METADATA.tables[f"knowledge.{table}"].columns}
        assert not {name for name in names if "token" in name or "secret" in name}, table
        assert not names & {"text", "body", "content", "data", "host_path"}, table


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(empty_database_url)
    try:
        yield built
    finally:
        built.dispose()


def _legacy(engine: Engine) -> None:
    """An open standalone upload, its replaced version, a trash row and a receipt."""
    statements = (
        "INSERT INTO knowledge.file_workspace_transfers (transfer_id, owner_principal_id, "
        "client_ref, kind, workspace_id, path, received_bytes, token_digest, state, created_at, "
        "expires_at) VALUES ('fwupl_legacy0001', :p, :c, 'upload', 'mcp', 'a.txt', 0, "
        "repeat('d', 64), 'open', :at, :at + interval '1 hour')",
        "INSERT INTO knowledge.file_workspace_versions (version_id, owner_principal_id, "
        "workspace_id, path, version, size, cause, captured_at) VALUES ('fwver_legacy0001', :p, "
        "'mcp', 'a.txt', 'fv1_' || repeat('a', 64), 0, 'files.write_text', :at)",
        "INSERT INTO knowledge.file_workspace_trash (trash_item_id, owner_principal_id, "
        "workspace_id, original_path, kind, original_version, trashed_version, trashed_at) "
        "VALUES ('fwtrs_legacy0001', :p, 'mcp', 'dir', 'directory', 'fv1_' || repeat('a', 64), "
        "'fv1_' || repeat('a', 64), :at)",
        "INSERT INTO knowledge.file_workspace_receipts (receipt_id, owner_principal_id, "
        "client_ref, capability, idempotency_key, intent_digest, result, created_at) VALUES "
        "('fwrcp_legacy0001', :p, :c, 'files.mkdir', 'key-1', repeat('d', 64), "
        "jsonb_build_object(), :at)",
    )
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement), {"p": P, "c": CLIENT, "at": WHEN})


def _snapshot(engine: Engine) -> dict[str, list[str]]:
    """Every row and definition of the files plane as it stood before the revision."""
    with engine.connect() as connection:
        found = {
            name: [
                str(row)
                for row in connection.execute(
                    text(f"SELECT t::text FROM knowledge.{name} t ORDER BY 1")  # noqa: S608
                ).scalars()
            ]
            for name in ("file_workspace_transfers", "file_workspace_versions",
                         "file_workspace_trash", "file_workspace_receipts")
        }  # fmt: skip
        found["schema"] = [
            str(tuple(row))
            for row in connection.execute(
                text(
                    "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'knowledge' "
                    "AND c.relkind = 'r' AND a.attnum > 0 "
                    "AND c.relname NOT LIKE 'file_publication%' ORDER BY 1, a.attnum"
                )
            )
        ]
        found["triggers"] = [
            str(row)
            for row in connection.execute(
                text(
                    "SELECT pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c "
                    "ON c.oid = t.tgrelid WHERE NOT t.tgisinternal "
                    "AND c.relname NOT LIKE 'file_publication%' ORDER BY 1"
                )
            ).scalars()
        ]
    return found


def _made(engine: Engine) -> tuple[set[str], int, int]:
    """The plane's tables, triggers and function as the catalog has them."""
    with engine.connect() as connection:
        names = connection.execute(
            text("SELECT relname FROM pg_class WHERE relkind = 'r' "
                 "AND relname LIKE 'file_publication%'")
        ).scalars()  # fmt: skip
        triggers = connection.execute(
            text("SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                 "WHERE NOT t.tgisinternal AND c.relname LIKE 'file_publication%'")
        ).scalar_one()  # fmt: skip
        functions = connection.execute(
            text("SELECT count(*) FROM pg_proc WHERE proname = :name"), {"name": FUNCTION}
        ).scalar_one()
        return set(names), int(triggers), int(functions)


MADE: Final = (set(TABLES), 2 * len(TABLES), 1)
ABSENT: Final = (set(), 0, 0)


def _version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one())


def _publication(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.file_publications (publication_id, owner_principal_id, "
                "client_ref, workspace_id, destination_root, request_key, schema_version, "
                "manifest_sha256, files, total_bytes, state, revision, lease_fence, created_at, "
                "touched_at) VALUES ('fwpub_' || repeat('a', 32), :p, :c, 'mcp', '', "
                "'fpk1_1798000000_' || repeat('0', 32), 1, repeat('d', 64), 1, 3, 'OPEN', 1, 0, "
                ":at, :at)"
            ),
            {"p": P, "c": CLIENT, "at": WHEN},
        )


@pytest.mark.database
def test_existing_data_survives_up_a_refused_down_and_a_clean_down(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    _legacy(engine)
    before = _snapshot(engine)
    held = [len(rows) for name, rows in before.items() if name.startswith("file_")]
    assert held == [1] * 4
    command.upgrade(_config(), REVISION)
    assert (_version(engine), _made(engine), _snapshot(engine)) == (REVISION, MADE, before)

    # A legacy transfer still moves on under its own trigger, unlinked to any publication.
    with engine.begin() as connection:
        connection.execute(text("UPDATE knowledge.file_workspace_transfers SET received_bytes = 3"))
    before = _snapshot(engine)

    command.downgrade(_config(), PREVIOUS)
    assert (_version(engine), _made(engine), _snapshot(engine)) == (PREVIOUS, ABSENT, before)

    command.upgrade(_config(), REVISION)
    _publication(engine)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    assert f"refusing to downgrade {REVISION}" in str(refused.value)
    assert (_version(engine), _made(engine), _snapshot(engine)) == (REVISION, MADE, before)
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT count(*) FROM knowledge.file_publications"))
        assert rows.scalar_one() == 1


@pytest.mark.database
def test_a_failed_upgrade_and_a_blocked_downgrade_change_nothing(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    with engine.begin() as connection:  # the last table's name is taken: the whole step rolls back
        connection.execute(text("CREATE TABLE knowledge.file_publication_reservations (x int)"))
    with pytest.raises(DBAPIError):
        command.upgrade(_config(), REVISION)
    assert (_version(engine), _made(engine)) == (
        PREVIOUS,
        ({"file_publication_reservations"}, 0, 0),
    )
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE knowledge.file_publication_reservations"))
    command.upgrade(_config(), REVISION)
    with engine.connect() as holder, holder.begin():
        holder.execute(text("LOCK TABLE knowledge.file_publications IN ROW EXCLUSIVE MODE"))
        with pytest.raises(DBAPIError) as blocked:
            command.downgrade(_config(), PREVIOUS)
    assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"
    assert (_version(engine), _made(engine)) == (REVISION, MADE)


_CATALOG: Final = {
    "constraints": (
        "SELECT con.conname, pg_get_constraintdef(con.oid) FROM pg_constraint con "
        "JOIN pg_class c ON c.oid = con.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :schema AND c.relname = :table AND con.contype IN ('c', 'f', 'p', 'u')"
    ),
    "columns": (
        "SELECT column_name, udt_name, is_nullable, coalesce(column_default, '') "
        "FROM information_schema.columns WHERE table_schema = :schema AND table_name = :table"
    ),
    "indexes": (
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :schema "
        "AND tablename = :table"
    ),
}


def _definitions(engine: Engine, schema: str) -> dict[tuple[str, str], list[tuple[str, ...]]]:
    with engine.connect() as connection:
        return {
            (table, part): sorted(
                tuple(str(value).replace(f"{schema}.", "") for value in row)
                for row in connection.execute(text(query), {"schema": schema, "table": table})
            )
            for table in TABLES
            for part, query in _CATALOG.items()
        }


@pytest.mark.database
def test_the_tables_equal_their_declarations(engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    scratch = MetaData(schema="declared")
    for table in TABLES:
        tables.METADATA.tables[f"knowledge.{table}"].to_metadata(
            scratch,
            schema="declared",
            referred_schema_fn=lambda _table, _to, _constraint, _referred: "declared",
        )
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA declared"))
        scratch.create_all(connection)
    migrated, declared = _definitions(engine, "knowledge"), _definitions(engine, "declared")
    for part, found in migrated.items():
        assert found and found == declared[part], part

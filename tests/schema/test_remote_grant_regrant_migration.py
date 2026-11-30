"""WP-GRANTFIX: `23f8c68fb349` lets a revoked remote grant be granted again.

`23f8c68fb349` replaces the full UNIQUE `one_remote_capability_grant` on
`identity.remote_capability_grants` with the partial UNIQUE index
`one_active_remote_capability_grant` (same six columns, `WHERE revoked_at IS
NULL`). This module proves:

* **the graph** -- directly on `e8c38d87a8c4` on the one chain;
* **the freeze** -- the revision imports nothing from the package it migrates,
  and the runtime table declares the same partial index;
* **offline SQL** for both directions;
* on disposable databases: the round trip (constraint present / index absent
  before, the reverse after); the defect at the previous revision and its
  absence at this one; the index still refusing a second unrevoked row; the
  downgrade refusing while two rows share a tuple and succeeding, rows intact,
  when none do.

Every value is synthetic.
"""

from __future__ import annotations

import ast
import io
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from my_pa.domain.identity.binding import LOCAL_OPERATOR_UUID
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.remote_identity import (
    ACTIVE_REMOTE_GRANT_INDEX,
    remote_capability_grants,
)

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "23f8c68fb349"
PREVIOUS: Final = "e8c38d87a8c4"
MIGRATION: Final = (
    ROOT / "migrations" / "versions" / "20261130_23f8c68fb349_remote_grant_regrant.py"
)
CONSTRAINT: Final = "one_remote_capability_grant"
WHEN: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)
REVOKED_AT: Final = datetime(2026, 11, 30, 13, tzinfo=UTC)
RESTRICT_VIOLATION, UNIQUE = "23001", "23505"
_WHITESPACE: Final = re.compile(r"\s+")


def _config(buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=buffer)


def _offline(target: str, *, down: bool = False) -> str:
    buffer = io.StringIO()
    action = command.downgrade if down else command.upgrade
    action(_config(buffer), target, sql=True)
    return _WHITESPACE.sub(" ", buffer.getvalue())


def test_the_revision_is_directly_on_the_override_revision_on_the_one_chain() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    heads = script.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in script.walk_revisions("base", heads[0])}


def test_revision_imports_no_domain_or_persistence_modules() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert imported <= {"alembic", "__future__", "typing"}
    assert "my_pa" not in source


def test_the_runtime_table_declares_the_same_partial_index() -> None:
    (index,) = [i for i in remote_capability_grants.indexes if i.name == ACTIVE_REMOTE_GRANT_INDEX]
    assert index.unique
    assert [column.name for column in index.columns] == [
        "remote_client_id",
        "external_scope",
        "capability",
        "capability_version",
        "purpose",
        "resource",
    ]
    assert str(index.dialect_options["postgresql"]["where"]) == "revoked_at IS NULL"
    assert not [
        c for c in remote_capability_grants.constraints if getattr(c, "name", None) == CONSTRAINT
    ]


def test_the_offline_upgrade_drops_the_full_unique_and_creates_the_partial_index() -> None:
    sql = _offline(f"{PREVIOUS}:{REVISION}")
    assert "SET LOCAL lock_timeout = '10s'" in sql
    assert "LOCK TABLE identity.remote_capability_grants IN ACCESS EXCLUSIVE MODE" in sql
    drop = sql.index("DROP CONSTRAINT one_remote_capability_grant RESTRICT")
    create = sql.index(
        "CREATE UNIQUE INDEX one_active_remote_capability_grant ON "
        "identity.remote_capability_grants (remote_client_id, external_scope, capability, "
        "capability_version, purpose, resource) WHERE revoked_at IS NULL"
    )
    assert drop < create


def test_the_offline_downgrade_refuses_first_then_restores_the_constraint() -> None:
    sql = _offline(f"{REVISION}:{PREVIOUS}", down=True)
    refuse = sql.index("refusing to downgrade 23f8c68fb349")
    drop = sql.index("DROP INDEX identity.one_active_remote_capability_grant RESTRICT")
    add = sql.index("ADD CONSTRAINT one_remote_capability_grant UNIQUE")
    assert refuse < drop < add


# ---- disposable databases ------------------------------------------------------------


@pytest.fixture
def engine(cloned_database_url: str) -> Iterator[Engine]:
    """A current-head clone, downgraded to this revision (later revisions unwound)."""
    built = create_database_engine(cloned_database_url)
    command.downgrade(_config(), REVISION)
    try:
        yield built
    finally:
        built.dispose()


def _constraint_present(engine: Engine) -> bool:
    with engine.connect() as connection:
        return bool(
            connection.execute(
                text(
                    "SELECT count(*) FROM pg_constraint WHERE conname = :name "
                    "AND conrelid = 'identity.remote_capability_grants'::regclass"
                ),
                {"name": CONSTRAINT},
            ).scalar_one()
        )


def _index_definition(engine: Engine) -> str | None:
    with engine.connect() as connection:
        value = connection.execute(
            text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'identity' "
                "AND indexname = :name"
            ),
            {"name": ACTIVE_REMOTE_GRANT_INDEX},
        ).scalar_one_or_none()
    return None if value is None else str(value)


def _assert_present(engine: Engine) -> None:
    definition = _index_definition(engine)
    assert definition is not None
    assert definition.startswith("CREATE UNIQUE INDEX one_active_remote_capability_grant")
    assert definition.endswith("WHERE (revoked_at IS NULL)")
    assert not _constraint_present(engine)


def _assert_absent(engine: Engine) -> None:
    assert _index_definition(engine) is None
    assert _constraint_present(engine)


def _client(connection: Connection) -> UUID:
    identifier = uuid4()
    connection.execute(
        text(
            "INSERT INTO identity.remote_clients (id, principal_id, oauth_client_id, "
            "client_name, redirect_uris, registered_scopes, enabled, writes_enabled, "
            "refresh_enabled, created_at) VALUES (:id, :principal, :oauth, 'synthetic', "
            "'[\"https://client.example/callback\"]', 'my-pa.read', true, false, false, :when)"
        ),
        {
            "id": identifier,
            "principal": LOCAL_OPERATOR_UUID,
            "oauth": f"grantfix-{identifier}",
            "when": WHEN,
        },
    )
    return identifier


def _grant(
    connection: Connection,
    client: UUID,
    *,
    capability: str = "tasks.list",
    purpose: str | None = "task_read",
    revoked_at: datetime | None = None,
) -> UUID:
    identifier = uuid4()
    connection.execute(
        text(
            "INSERT INTO identity.remote_capability_grants (id, remote_client_id, "
            "external_scope, capability, capability_version, purpose, resource, is_write, "
            "expires_at, revoked_at, created_at) VALUES (:id, :client, 'my-pa.read', "
            ":capability, 'v1', :purpose, 'https://mcp.example.invalid/mcp', false, NULL, "
            ":revoked_at, :when)"
        ),
        {
            "id": identifier,
            "client": client,
            "capability": capability,
            "purpose": purpose,
            "revoked_at": revoked_at,
            "when": WHEN,
        },
    )
    return identifier


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


def _row_count(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM identity.remote_capability_grants")
            ).scalar_one()
        )


@pytest.mark.database
def test_the_revision_round_trips(engine: Engine) -> None:
    _assert_present(engine)
    command.downgrade(_config(), PREVIOUS)
    _assert_absent(engine)
    command.upgrade(_config(), REVISION)
    _assert_present(engine)


@pytest.mark.database
def test_the_previous_revision_refuses_a_regrant_and_this_one_admits_it(engine: Engine) -> None:
    command.downgrade(_config(), PREVIOUS)
    with engine.begin() as connection:
        client = _client(connection)
        _grant(connection, client, revoked_at=REVOKED_AT)
    # The defect: the full UNIQUE covers the revoked row.
    with pytest.raises(DBAPIError) as refused, engine.begin() as connection:
        _grant(connection, client)
    assert _sqlstate(refused.value) == UNIQUE
    assert CONSTRAINT in str(refused.value)
    command.upgrade(_config(), REVISION)
    with engine.begin() as connection:
        _grant(connection, client)
    assert _row_count(engine) == 2


@pytest.mark.database
def test_the_partial_index_still_refuses_a_second_unrevoked_row(engine: Engine) -> None:
    with engine.begin() as connection:
        client = _client(connection)
        _grant(connection, client, revoked_at=REVOKED_AT)
        _grant(connection, client)
    with pytest.raises(DBAPIError) as refused, engine.begin() as connection:
        _grant(connection, client)
    assert _sqlstate(refused.value) == UNIQUE
    assert ACTIVE_REMOTE_GRANT_INDEX in str(refused.value)
    assert _row_count(engine) == 2


@pytest.mark.database
@pytest.mark.parametrize("shared", ["revoked-and-active", "two-revoked"])
def test_the_downgrade_refuses_while_two_rows_share_a_tuple(engine: Engine, shared: str) -> None:
    with engine.begin() as connection:
        client = _client(connection)
        _grant(connection, client, revoked_at=REVOKED_AT)
        _grant(connection, client, revoked_at=REVOKED_AT if shared == "two-revoked" else None)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert _sqlstate(refused.value) == RESTRICT_VIOLATION
    assert "refusing to downgrade 23f8c68fb349" in str(refused.value)
    # Nothing was deleted and the revision is still in force.
    assert _row_count(engine) == 2
    _assert_present(engine)


@pytest.mark.database
def test_the_downgrade_proceeds_when_no_tuple_is_shared_and_keeps_every_row(
    engine: Engine,
) -> None:
    with engine.begin() as connection:
        client = _client(connection)
        _grant(connection, client, revoked_at=REVOKED_AT)
        _grant(connection, client, capability="tasks.read")
        # NULL purposes are distinct under the restored constraint too.
        _grant(connection, client, capability="capabilities.get", purpose=None)
        _grant(connection, client, capability="capabilities.get", purpose=None)
    command.downgrade(_config(), PREVIOUS)
    _assert_absent(engine)
    assert _row_count(engine) == 4
    command.upgrade(_config(), REVISION)
    _assert_present(engine)

"""`21384d55cef8` is what admits `knowledge.semantic_search` and its purpose.

`authorize` commits an `audit_events` row before a handler runs, so a capability
or purpose in the enums and absent from the stored CHECKs answers
`internal_error` against a migrated database. This module drives the revision
directly: upgrade to it and see the name and the purpose admitted; downgrade
exactly one revision and see them refused while everything else stands; see the
downgrade refuse, rather than lose audit history, once an audit event names
either; and see the parent's CHECKs come back byte-identical.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "21384d55cef8"
NAME: Final = "knowledge.semantic_search"
PURPOSE: Final = "semantic_search_read"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _parent() -> str:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert isinstance(revision.down_revision, str)
    return revision.down_revision


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    return empty_database_url


@pytest.fixture
def engine_at_revision(disposable_database: str) -> Iterator[Engine]:
    """An empty database upgraded to exactly this revision, independent of the head."""
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def test_this_revision_admits_the_name_and_the_purpose(engine_at_revision: Engine) -> None:
    _audit(engine_at_revision, capability=NAME, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the name and the purpose go, the rest stands."""
    command.downgrade(_config(), _parent())

    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability="meetings.record.read", purpose="meeting_record_read")
    with pytest.raises(IntegrityError) as refusal:
        _audit(engine_at_revision, capability=NAME, purpose=SETTLED_PURPOSE)
    assert "capability_is_known" in str(refusal.value)
    with pytest.raises(IntegrityError) as refusal:
        _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    assert "purpose_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)


def test_the_downgrade_refuses_while_an_audit_event_names_the_capability(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAME, purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())


def test_the_downgrade_refuses_while_an_audit_event_names_the_purpose(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())


#: The two CHECKs this revision restates.
_RESTATED: Final = (
    ("audit_events", "capability_is_known"),
    ("audit_events", "purpose_is_known"),
)


def _check_definitions(engine: Engine) -> dict[tuple[str, str], str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT rel.relname, con.conname, pg_get_constraintdef(con.oid) "
                "FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = :schema AND con.contype = 'c'"
            ),
            {"schema": SCHEMA},
        ).all()
    found = {(table, name): definition for table, name, definition in rows}
    return {key: found[key] for key in _RESTATED}


def test_the_downgrade_restores_exactly_the_parent_checks(disposable_database: str) -> None:
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), _parent())
        parent = _check_definitions(engine)
        command.upgrade(_config(), REVISION)
        assert _check_definitions(engine) != parent
        command.downgrade(_config(), _parent())
        assert _check_definitions(engine) == parent
    finally:
        engine.dispose()

"""`e9c043e18778` is what admits `knowledge.entity_links.read` (WP-ELR-2a).

`authorize` commits an `audit_events` row before a handler runs, so a capability
in the enum and absent from the stored CHECK answers `internal_error` against a
migrated database. Driven directly, like `21384d55cef8`'s test: upgrade to
exactly this revision and see the name admitted; downgrade one revision and see
it refused while everything else stands; see the downgrade refuse, rather than
lose audit history, once an audit event names it; and see the parent's CHECK
come back byte-identical. Its parent is `e3b7a1c95d20` (WP-RMNT-1).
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
REVISION: Final = "e9c043e18778"
PARENT: Final = "e3b7a1c95d20"
NAME: Final = "knowledge.entity_links.read"
PURPOSE: Final = "entity_read"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def test_the_parent_is_the_notebook_reads_revision() -> None:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert revision.down_revision == PARENT


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    """An empty database upgraded to exactly this revision, independent of the head."""
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def test_this_revision_admits_the_name_under_its_reused_purpose(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAME, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)


def test_this_revision_is_what_admits_it(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the name goes, the rest stands."""
    command.downgrade(_config(), PARENT)

    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability="prep.trends.read", purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability="notebooks.transcription.pages", purpose=SETTLED_PURPOSE)
    with pytest.raises(IntegrityError) as refusal:
        _audit(engine_at_revision, capability=NAME, purpose=SETTLED_PURPOSE)
    assert "capability_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)


def test_the_downgrade_refuses_while_an_audit_event_names_the_capability(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAME, purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)


def _capability_check(engine: Engine) -> str:
    with engine.connect() as connection:
        definition = connection.execute(
            text(
                "SELECT pg_get_constraintdef(con.oid) "
                "FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = :schema AND rel.relname = 'audit_events' "
                "AND con.conname = 'capability_is_known'"
            ),
            {"schema": SCHEMA},
        ).scalar_one()
    return str(definition)


def test_the_downgrade_restores_exactly_the_parent_check(empty_database_url: str) -> None:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), PARENT)
        parent = _capability_check(engine)
        command.upgrade(_config(), REVISION)
        assert _capability_check(engine) != parent
        command.downgrade(_config(), PARENT)
        assert _capability_check(engine) == parent
    finally:
        engine.dispose()

"""`8775d17c3ec0` admits `records.cite` to the audit vocabulary (WP-CITE).

`authorize` commits an `audit_events` row before a handler runs, so a capability
in the enum and absent from the stored CHECK answers `internal_error` against a
migrated database. Driven directly, like `f7c3a9d1e2b4`'s test: upgrade to
exactly this revision and see the name admitted; downgrade one revision and see
it refused while everything else stands; see the downgrade refuse, rather than
lose audit history, once an audit event names it; and see the parent's CHECK
come back byte-identical. Its parent is `f7c3a9d1e2b4` (WP-PDI-3).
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

from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "8775d17c3ec0"
PARENT: Final = "f7c3a9d1e2b4"
NAME: Final = "records.cite"
PURPOSE: Final = "record_lineage_read"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def test_wp_cite_keeps_the_project_document_reads_predecessor() -> None:
    script = ScriptDirectory.from_config(_config())
    revision = script.get_revision(REVISION)
    assert revision is not None
    assert revision.down_revision == PARENT
    current_head = script.get_current_head()
    assert current_head is not None
    assert REVISION in {item.revision for item in script.iterate_revisions(current_head, PARENT)}
    assert Capability(NAME) is Capability.RECORDS_CITE
    assert permitted_purposes(Capability.RECORDS_CITE) == frozenset({Purpose(PURPOSE)})


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    """An empty database upgraded to exactly this revision, independent of the head."""
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def test_this_revision_admits_the_name_under_its_purpose(engine_at_revision: Engine) -> None:
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)


def test_this_revision_is_what_admits_it(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the name goes; the rest (PDI-3's reads too) stands."""
    command.downgrade(_config(), PARENT)

    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    _audit(
        engine_at_revision,
        capability="project_documents.status",
        purpose="project_documents_read",
    )
    with pytest.raises(IntegrityError) as refusal:
        _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)
    assert "capability_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)


def test_the_downgrade_refuses_while_an_audit_event_names_it(engine_at_revision: Engine) -> None:
    _audit(engine_at_revision, capability=NAME, purpose=PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)


def _check(engine: Engine, name: str) -> str:
    with engine.connect() as connection:
        definition = connection.execute(
            text(
                "SELECT pg_get_constraintdef(con.oid) "
                "FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = :schema AND rel.relname = 'audit_events' "
                "AND con.conname = :name"
            ),
            {"schema": SCHEMA, "name": name},
        ).scalar_one()
    return str(definition)


def test_the_downgrade_restores_exactly_the_parent_check(empty_database_url: str) -> None:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), PARENT)
        parent = _check(engine, "capability_is_known")
        purposes = _check(engine, "purpose_is_known")
        command.upgrade(_config(), REVISION)
        assert _check(engine, "capability_is_known") != parent
        assert _check(engine, "purpose_is_known") == purposes
        command.downgrade(_config(), PARENT)
        assert _check(engine, "capability_is_known") == parent
    finally:
        engine.dispose()

"""`7e4b1c9d2a60` is what creates the Meeting record tables and admits their names.

`authorize` commits an `audit_events` row before a handler runs, so a capability
or purpose in the enums and absent from the stored CHECKs answers
`internal_error` against a migrated database. This module drives the revision
directly: upgrade to it, see the two tables and the names (the attach and the read,
one purpose, one Record Event family); downgrade exactly one revision, see them
go and everything else stand; and see the downgrade refuse, rather than lose
data, once an audit event or a `meeting_record` Record Event exists.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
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
REVISION: Final = "7e4b1c9d2a60"
NAMES: Final = ("meetings.transcript.attach", "meetings.record.read")
PURPOSE: Final = "meeting_record_read"
FAMILY: Final = "meeting_record"
TABLES: Final = ("meeting_transcripts", "meeting_record_ready_pairs")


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


def _tables(engine: Engine) -> set[str]:
    inspector = inspect(engine)
    return {name for name in TABLES if inspector.has_table(name, schema=SCHEMA)}


def _record_event(engine: Engine, family: str) -> None:
    """One `record_events` row, as the stager writes one (family CHECK first)."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.record_event_sequences (principal_id, next_sequence) "
                "VALUES ('prn_aaaa0001aaaa0001', 2) ON CONFLICT DO NOTHING"
            )
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.record_events (event_id, principal_id, sequence_number, "
                "record_family, record_id, event_kind, record_version, changed_fields, "
                "source_capability, actor_class, classification, occurred_at, recorded_at) "
                "VALUES ('rcev_aaaa0001aaaa0001', 'prn_aaaa0001aaaa0001', 1, :family, "
                "'mtg_aaaa0001aaaa0001', 'created', 1, ARRAY['notes', 'transcript'], "
                "'meetings.transcript.attach', 'principal', 'private_local', :at, :at)"
            ),
            {"family": family, "at": datetime(2026, 12, 4, tzinfo=UTC)},
        )


def test_this_revision_creates_the_tables_and_admits_the_names(
    engine_at_revision: Engine,
) -> None:
    assert _tables(engine_at_revision) == set(TABLES)
    assert "one_current_meeting_transcript_per_meeting" in {
        index["name"]
        for index in inspect(engine_at_revision).get_indexes("meeting_transcripts", schema=SCHEMA)
    }
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the tables and the names go, the rest stands."""
    command.downgrade(_config(), _parent())

    assert _tables(engine_at_revision) == set()
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    for name in NAMES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
        assert "capability_is_known" in str(refusal.value)
    with pytest.raises(IntegrityError) as refusal:
        _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    assert "purpose_is_known" in str(refusal.value)
    with pytest.raises(IntegrityError) as refusal:
        _record_event(engine_at_revision, FAMILY)
    assert "a_record_event_family_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    assert _tables(engine_at_revision) == set(TABLES)
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)


def test_the_downgrade_refuses_while_an_audit_event_names_a_capability(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAMES[0], purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_refuses_while_an_audit_event_names_the_purpose(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_refuses_while_a_meeting_record_event_exists(
    engine_at_revision: Engine,
) -> None:
    _record_event(engine_at_revision, FAMILY)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_is_clean_when_nothing_was_written(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set()


#: The three CHECKs this revision restates.
_RESTATED: Final = (
    ("audit_events", "capability_is_known"),
    ("audit_events", "purpose_is_known"),
    ("record_events", "a_record_event_family_is_known"),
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
    """Rebased onto WP-CSIG: the parent's CHECKs (its `constraint_signals.*` names
    included) come back byte-identical, and the parent's own names stay admitted."""
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), _parent())
        parent = _check_definitions(engine)
        command.upgrade(_config(), REVISION)
        assert _check_definitions(engine) != parent
        command.downgrade(_config(), _parent())
        assert _check_definitions(engine) == parent
        for name in ("constraint_signals.list", "constraint_signals.review"):
            _audit(engine, capability=name, purpose=SETTLED_PURPOSE)
    finally:
        engine.dispose()

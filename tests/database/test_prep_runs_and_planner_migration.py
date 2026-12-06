"""`9f3c7d2e5a18` creates the prep plan, run, item and extraction tables and admits their names.

Driven directly, like `7e4b1c9d2a60`'s test: upgrade to exactly this revision
and see the four tables, the guards and the four `prep.` names and one purpose
admitted; downgrade one revision and see them go with everything else
standing and the parent's CHECKs restored byte-identical; and see the
downgrade refuse, deleting nothing, once an audit event names a new name or a
prep row exists.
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
from tests.contract.test_meeting_mcp import _insert_partition
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "9f3c7d2e5a18"
NAMES: Final = ("prep.plan.read", "prep.plan.refine", "prep.run.read", "prep.run.submit")
PURPOSE: Final = "meeting_prep_planning"
TABLES: Final = ("prep_plans", "prep_runs", "prep_items", "prep_extractions")
WHEN: Final = datetime(2026, 12, 6, 12, tzinfo=UTC)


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
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    inspector = inspect(engine)
    return {name for name in TABLES if inspector.has_table(name, schema=SCHEMA)}


def _extraction(engine: Engine) -> str:
    """One ledger row, under a Meeting of a fresh partition (no audit row needed); its principal."""
    with engine.begin() as connection:
        principal = _insert_partition(connection).principal.principal_id
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.meetings "  # noqa: S608
                "(meeting_id, principal_id, title, start_at, timezone_name, status, version, "
                " created_at, updated_at) VALUES ('mtg_prepmigration01', :principal, "
                " 'Synthetic', :at, 'UTC', 'scheduled', 1, :at, :at)"
            ),
            {"at": WHEN, "principal": principal},
        )
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.prep_extractions "  # noqa: S608
                "(extraction_id, principal_id, meeting_id, source, source_version_id, "
                " source_sha256, model, prompt_version, runtime_version, extractor_version, "
                " items, chunk_count, bad_output_chunks, unlocated_items, truncated, created_at, "
                " state, attempts, failure_reason, updated_at) "
                "VALUES ('pxtr_prepmigration01', :principal, 'mtg_prepmigration01', "
                " 'notes', 'mnote_prepmigration01', :sha, 'judge:test', 'prep-extract-v1', '', "
                " 'prep_extractor_v1', '[]'::jsonb, 1, 0, 0, false, :at, "
                " 'complete', 1, NULL, :at)"
            ),
            {"at": WHEN, "sha": "0" * 64, "principal": principal},
        )
    return principal


def test_this_revision_creates_the_tables_and_admits_the_names(
    engine_at_revision: Engine,
) -> None:
    assert _tables(engine_at_revision) == set(TABLES)
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    uniques = {
        constraint["name"]
        for constraint in inspect(engine_at_revision).get_unique_constraints(
            "prep_extractions", schema=SCHEMA
        )
    }
    assert "one_prep_extraction_per_record_version_and_extractor_key" in uniques
    key = next(
        constraint["column_names"]
        for constraint in inspect(engine_at_revision).get_unique_constraints(
            "prep_extractions", schema=SCHEMA
        )
        if constraint["name"] == "one_prep_extraction_per_record_version_and_extractor_key"
    )
    assert "extractor_version" in key


@pytest.mark.parametrize(
    ("state", "reason", "items", "constraint"),
    [
        ("complete", "deadline", "[]", "only_an_incomplete_prep_extraction_has_a_failure_reason"),
        ("failed", None, "[]", "only_an_incomplete_prep_extraction_has_a_failure_reason"),
        ("failed", "deadline", '[{"kind": "x"}]', "an_incomplete_prep_extraction_holds_no_items"),
        ("stalled", "deadline", "[]", "a_prep_extraction_state_is_known"),
        ("failed", "tired", "[]", "a_prep_extraction_failure_reason_is_known"),
    ],
)
def test_the_ledger_states_are_closed_and_consistent(
    engine_at_revision: Engine, state: str, reason: str | None, items: str, constraint: str
) -> None:
    """S-1: a ledger row's state, reason and items agree, or the row is refused."""
    principal = _extraction(engine_at_revision)
    with pytest.raises(IntegrityError) as refusal, engine_at_revision.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO {SCHEMA}.prep_extractions "  # noqa: S608
                "(extraction_id, principal_id, meeting_id, source, source_version_id, "
                " source_sha256, model, prompt_version, runtime_version, extractor_version, "
                " items, chunk_count, bad_output_chunks, unlocated_items, truncated, created_at, "
                " state, attempts, failure_reason, updated_at) "
                "VALUES ('pxtr_prepmigration02', :principal, 'mtg_prepmigration01', "
                " 'notes', 'mnote_prepmigration02', :sha, 'judge:test', 'prep-extract-v1', '', "
                " 'prep_extractor_v1', CAST(:items AS jsonb), 1, 0, 0, false, :at, "
                " :state, 1, :reason, :at)"
            ),
            {
                "at": WHEN,
                "sha": "0" * 64,
                "principal": principal,
                "items": items,
                "state": state,
                "reason": reason,
            },
        )
    assert constraint in str(refusal.value)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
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

    command.upgrade(_config(), REVISION)
    assert _tables(engine_at_revision) == set(TABLES)


@pytest.mark.parametrize("name", NAMES)
def test_the_downgrade_refuses_while_an_audit_event_names_a_capability(
    engine_at_revision: Engine, name: str
) -> None:
    _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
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


def test_the_downgrade_refuses_while_a_ledger_row_exists(engine_at_revision: Engine) -> None:
    _extraction(engine_at_revision)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_is_clean_when_nothing_was_written(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set()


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
        _audit(engine, capability="knowledge.semantic_search", purpose=SETTLED_PURPOSE)
    finally:
        engine.dispose()

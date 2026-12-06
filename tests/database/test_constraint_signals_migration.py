"""`b17c9e04a2f6` is what creates the signal tables and admits their names.

`authorize` commits an `audit_events` row before a handler runs, so a capability
in the `Capability` enum and absent from the stored `capability_is_known` CHECK
answers `internal_error` against a migrated database. This module drives the
revision directly: upgrade to it, see the tables, the evidence kinds and the
names; downgrade exactly one revision, see all three go and everything else
stand; and see the downgrade refuse, rather than lose data, once a signal, a
scan, a linked evidence kind or an audit event exists.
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
from sqlalchemy import Engine, inspect
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.communications_search_world import World
from tests.database.test_constraint_persistence_adapter import PRINCIPAL_A
from tests.database.test_constraint_signals import NOW, _seed, _sweeper
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "b17c9e04a2f6"
NAMES: Final = ("constraint_signals.list", "constraint_signals.review")
TABLES: Final = ("constraint_signals", "constraint_signal_scans")
INDEXES: Final = frozenset(
    {
        "one_constraint_signal_per_item_and_constraint",
        "one_constraint_candidate_per_item_and_project",
        "constraint_signals_by_project_state",
    }
)
EVIDENCE: Final = "project_constraint_evidence_links"
NEW_KINDS: Final = ("communication_message", "meeting_note_version")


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


def _has_table(engine: Engine, name: str) -> bool:
    return inspect(engine).has_table(name, schema=SCHEMA)


def _evidence_checks(engine: Engine) -> str:
    return " ".join(
        str(check["sqltext"])
        for check in inspect(engine).get_check_constraints(EVIDENCE, schema=SCHEMA)
        if check["name"]
        in {"a_constraint_evidence_kind_is_known", "a_constraint_evidence_ref_matches_its_kind"}
    )


def test_this_revision_creates_the_tables_the_indexes_the_kinds_and_the_names(
    engine_at_revision: Engine,
) -> None:
    for table in TABLES:
        assert _has_table(engine_at_revision, table)
    names = {
        index["name"]
        for index in inspect(engine_at_revision).get_indexes("constraint_signals", schema=SCHEMA)
    }
    assert names >= INDEXES
    for kind in NEW_KINDS:
        assert kind in _evidence_checks(engine_at_revision)
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the tables, the kinds and the names go, the rest stands."""
    command.downgrade(_config(), _parent())

    for table in TABLES:
        assert not _has_table(engine_at_revision, table)
    for kind in NEW_KINDS:
        assert kind not in _evidence_checks(engine_at_revision)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    for name in NAMES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
        assert "capability_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    for table in TABLES:
        assert _has_table(engine_at_revision, table)
    for kind in NEW_KINDS:
        assert kind in _evidence_checks(engine_at_revision)


def test_the_downgrade_refuses_while_an_audit_event_names_a_signal_capability(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAMES[0], purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _has_table(engine_at_revision, "constraint_signals")


def test_the_downgrade_refuses_while_a_scan_or_a_signal_exists(engine_at_revision: Engine) -> None:
    # The live sweep writes the head schema (WP-LMR-3 added signal columns), so the
    # rows are written at head and the chain is walked back to this revision first.
    command.upgrade(_config(), "head")
    with engine_at_revision.begin() as connection:
        _seed(connection)
    World(engine_at_revision, principal_id=PRINCIPAL_A, tag="mg").message(
        1,
        subject="Trailer",
        text="BPC-2026-01107 approved.",
        when=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
    )
    report = _sweeper(engine_at_revision, clock=NOW).sweep(PRINCIPAL_A)
    assert report.counts["signals_created"] == 1
    command.downgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _has_table(engine_at_revision, "constraint_signals")
    assert _has_table(engine_at_revision, "constraint_signal_scans")


def test_the_downgrade_is_clean_when_nothing_was_written(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    for table in TABLES:
        assert not _has_table(engine_at_revision, table)

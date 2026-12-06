"""`cbec1fa7014e` adds the standup signal tables and admits the `standup_signals.*` names.

Drives the revision directly: upgrade to it and see both tables and the names and
purposes admitted; downgrade one revision with nothing decided and see them go and
the names refused, with the parent's CHECKs back byte-identical; and see the
downgrade refuse, deleting nothing, while a signal is decided or an audit event
names a capability or purpose this revision admits. Every row here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)
from tests.database.test_semantic_search_migration import _check_definitions

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "cbec1fa7014e"
PARENT: Final = "361d8c179150"
PRINCIPAL: Final = "prn_standupsigmigrate1"
TABLES: Final = frozenset({"standup_signal_runs", "standup_signals"})
NAMES: Final = ("standup_signals.pack", "standup_signals.list", "standup_signals.review")
PURPOSES: Final = ("standup_signals_read", "standup_signals_authoring")


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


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
    return set(inspect(engine).get_table_names(schema=SCHEMA)) & TABLES


def _signal(engine: Engine, state: str) -> None:
    """One Meeting, snapshot, run and signal in `state` (raw SQL: the revision's own shape)."""
    now = datetime.now(UTC)
    reviewed = state != "new"
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meetings (meeting_id, principal_id, title, start_at, "
                "timezone_name, status, version, created_at, updated_at) VALUES "
                "('mtg_sigmigration01', :p, 'Standup', :at, 'UTC', 'scheduled', 1, :at, :at)"
            ),
            {"p": PRINCIPAL, "at": now},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.standup_list_snapshots (snapshot_id, principal_id, "
                "list_name, sha256, size_bytes, workspace_id, path, as_of_date, exported_at, "
                "ingested_at, parser_version, row_count, rows_rejected, parse_warnings, "
                "warning_codes, meeting_id, meeting_link) VALUES ('stls_sigmigration01', :p, "
                "'standup-tracking', :sha, 10, 'mcp', 'My PA/Meetings/x/standup-tracking.csv', "
                ":on, :at, :at, 'standup_csv_v1', 1, 0, 0, ARRAY[]::text[], "
                "'mtg_sigmigration01', 'transcript_folder')"
            ),
            {"p": PRINCIPAL, "sha": "a" * 64, "on": date(2026, 12, 4), "at": now},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.standup_signal_runs (run_id, principal_id, meeting_id, "
                "snapshot_id, idempotency_key, transcript_id, notebook_sha256, rule_version, "
                "item_prompt_version, mail_prompt_version, new_items_prompt_version, "
                "judge_model, state, done_units, bad_outputs, items_total, items_done, "
                "signals_written, judge_calls, judge_bad_outputs, created_at, updated_at) "
                "VALUES ('stsr_sigmigration01', :p, 'mtg_sigmigration01', "
                "'stls_sigmigration01', :key, NULL, :sha, 'standup_signals_v1', 'sus-judge-v1', "
                "'sus-mail-v1', 'sus-new-v1', 'judge:test', 'running', ARRAY[]::text[], "
                "'{}'::jsonb, 1, 0, 0, 0, 0, :at, :at)"
            ),
            {"p": PRINCIPAL, "key": "b" * 64, "sha": "c" * 64, "at": now},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.standup_signals (signal_id, principal_id, run_id, "
                "meeting_id, snapshot_id, subject_key, item_key, signal_kind, confidence, "
                "evidence, state, version, created_at, updated_at, reviewed_at, "
                "reviewed_origin) VALUES ('stsg_sigmigration01', :p, 'stsr_sigmigration01', "
                "'mtg_sigmigration01', 'stls_sigmigration01', 'K-1', 'K-1', 'unaddressed', "
                "'judge_low', '[]'::jsonb, :state, :version, :at, :at, :reviewed, :origin)"
            ),
            {
                "p": PRINCIPAL,
                "state": state,
                "version": 2 if reviewed else 1,
                "at": now,
                "reviewed": now if reviewed else None,
                "origin": "client" if reviewed else None,
            },
        )


def test_this_revision_adds_the_tables_and_admits_the_names(engine_at_revision: Engine) -> None:
    assert _tables(engine_at_revision) == TABLES
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
    for purpose in PURPOSES:
        _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=purpose)
    _signal(engine_at_revision, "new")


def test_the_downgrade_drops_undecided_signals_and_refuses_the_names(
    disposable_database: str,
) -> None:
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), PARENT)
        parent = _check_definitions(engine)
        command.upgrade(_config(), REVISION)
        _signal(engine, "new")
        command.downgrade(_config(), PARENT)
        assert _tables(engine) == set()
        assert _check_definitions(engine) == parent
        with pytest.raises(IntegrityError, match="capability_is_known"):
            _audit(engine, capability=NAMES[0], purpose=SETTLED_PURPOSE)
        with pytest.raises(IntegrityError, match="purpose_is_known"):
            _audit(engine, capability=SETTLED_CAPABILITY, purpose=PURPOSES[0])
        command.upgrade(_config(), REVISION)
        assert _tables(engine) == TABLES
    finally:
        engine.dispose()


@pytest.mark.parametrize("state", ["applied", "dismissed"])
def test_the_downgrade_refuses_while_a_signal_is_decided(
    engine_at_revision: Engine, state: str
) -> None:
    _signal(engine_at_revision, state)
    with pytest.raises(DBAPIError, match="refusing to downgrade cbec1fa7014e"):
        command.downgrade(_config(), PARENT)
    assert _tables(engine_at_revision) == TABLES


@pytest.mark.parametrize(
    ("capability", "purpose"),
    [(NAMES[2], SETTLED_PURPOSE), (SETTLED_CAPABILITY, PURPOSES[1])],
)
def test_the_downgrade_refuses_while_an_audit_event_names_them(
    engine_at_revision: Engine, capability: str, purpose: str
) -> None:
    _audit(engine_at_revision, capability=capability, purpose=purpose)
    with pytest.raises(DBAPIError, match="refusing to downgrade cbec1fa7014e"):
        command.downgrade(_config(), PARENT)
    assert _tables(engine_at_revision) == TABLES

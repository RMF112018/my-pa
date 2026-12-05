"""`c4a8e2f7d913` creates the meeting notebook ledger and admits its NAS-copy version cause.

Upgrade to exactly this revision: the table and the cause are there. Downgrade
one revision: both go and the rest stands. The downgrade refuses, rather than
lose data, while a ledger row or a `meeting_notebooks.nas_copy` file version
exists.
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

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "c4a8e2f7d913"
TABLE: Final = "meeting_notebook_deliveries"
CAUSE: Final = "meeting_notebooks.nas_copy"
AT: Final = datetime(2026, 12, 5, tzinfo=UTC)


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _parent() -> str:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert isinstance(revision.down_revision, str)
    return revision.down_revision


def test_the_revision_stacks_on_the_vector_index() -> None:
    """Rebased onto WP-LMR-1 (`d6e0505b3e2e`, PR #421), itself on `7e4b1c9d2a60`."""
    assert _parent() == "d6e0505b3e2e"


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


def _has_table(engine: Engine) -> bool:
    return inspect(engine).has_table(TABLE, schema=SCHEMA)


def _version(engine: Engine, cause: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.file_workspace_versions (version_id, owner_principal_id, "
                "workspace_id, path, version, size, sha256, cause, captured_at) VALUES "
                "('fwver_aaaa0001aaaa0001', 'prn_aaaa0001aaaa0001', 'mcp', "
                "'My PA/Notebooks/TBR Meetings/n.pdf', 'fv1_' || repeat('a', 64), 1, NULL, "
                ":cause, :at)"
            ),
            {"cause": cause, "at": AT},
        )


def _meeting_and_row(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meetings (meeting_id, principal_id, title, start_at, "
                "timezone_name, created_at, updated_at) VALUES ('mtg_aaaa0001aaaa0001', "
                "'prn_aaaa0001aaaa0001', 'Synthetic', :at, 'UTC', :at, :at)"
            ),
            {"at": AT},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_notebook_deliveries (principal_id, meeting_id, "
                "prep_version_number, kind, status, reason_code, attempts, created_at, "
                "updated_at) VALUES ('prn_aaaa0001aaaa0001', 'mtg_aaaa0001aaaa0001', 0, "
                "'regular', 'skipped', 'self_only', 0, :at, :at)"
            ),
            {"at": AT},
        )


def test_this_revision_creates_the_ledger_and_admits_the_cause(engine_at_revision: Engine) -> None:
    assert _has_table(engine_at_revision)
    _version(engine_at_revision, CAUSE)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert not _has_table(engine_at_revision)
    with pytest.raises(IntegrityError) as refusal:
        _version(engine_at_revision, CAUSE)
    assert "a_file_version_cause_is_known" in str(refusal.value)
    command.upgrade(_config(), REVISION)
    assert _has_table(engine_at_revision)


def test_the_downgrade_refuses_while_a_nas_copy_version_exists(engine_at_revision: Engine) -> None:
    _version(engine_at_revision, CAUSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _has_table(engine_at_revision)


def test_the_downgrade_refuses_while_a_ledger_row_exists(engine_at_revision: Engine) -> None:
    _meeting_and_row(engine_at_revision)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _has_table(engine_at_revision)

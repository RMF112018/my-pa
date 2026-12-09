"""`e3b7a1c95d20` creates the notebook read tables and admits the three notebook names.

Upgrade to exactly this revision: the three tables are there and an audit event
naming `notebooks.transcription.submit` is admitted. Downgrade one revision:
the tables go and the name is refused. The downgrade refuses, rather than lose
data, while a read or an audit event naming one of the names exists. The row
checks: a PNG whose length disagrees with its bytes, and an ink page list
outside 1..200, are refused.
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
REVISION: Final = "e3b7a1c95d20"
TABLES: Final = (
    "meeting_notebook_reads",
    "meeting_notebook_read_pages",
    "meeting_notebook_transcriptions",
)
NAMES: Final = (
    "notebooks.transcription.pending",
    "notebooks.transcription.pages",
    "notebooks.transcription.submit",
)
AT: Final = datetime(2026, 12, 9, tzinfo=UTC)
PRINCIPAL: Final = "prn_aaaa0001aaaa0001"
READ: Final = "nbrd_aaaa0001aaaa0001"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _parent() -> str:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert isinstance(revision.down_revision, str)
    return revision.down_revision


def test_the_revision_stacks_on_the_prep_gaps_and_lessons() -> None:
    assert _parent() == "5c1e7a9d3b42"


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
    names = set(inspect(engine).get_table_names(schema=SCHEMA))
    return names & set(TABLES)


def _read(engine: Engine, *, ink_pages: str = "{2,4}") -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meetings (meeting_id, principal_id, title, start_at, "
                "timezone_name, created_at, updated_at) VALUES ('mtg_aaaa0001aaaa0001', "
                ":principal, 'Synthetic', :at, 'UTC', :at, :at) ON CONFLICT DO NOTHING"
            ),
            {"principal": PRINCIPAL, "at": AT},
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_notebook_reads (read_id, principal_id, "
                "meeting_id, remote_path, notebook_name, version, status, ink_set_sha256, "
                "ink_pages, page_count, document_id, annotations_sha256, created_at, "
                "updated_at) VALUES (:read, :principal, 'mtg_aaaa0001aaaa0001', "
                "'/TBR/TBR Standup/n', 'n', 1, 'pending', repeat('a', 64), "
                "CAST(:ink AS INTEGER[]), 4, 'doc-1', repeat('b', 64), :at, :at)"
            ),
            {"read": READ, "principal": PRINCIPAL, "ink": ink_pages, "at": AT},
        )


def _page(engine: Engine, *, byte_length: int) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_notebook_read_pages (principal_id, read_id, "
                "page, png_bytes, png_sha256, byte_length, width, height, typed_text, "
                "created_at) VALUES (:principal, :read, 2, '\\x89504e47'::bytea, "
                "repeat('c', 64), :length, 8, 8, '', :at)"
            ),
            {"principal": PRINCIPAL, "read": READ, "length": byte_length, "at": AT},
        )


def test_this_revision_creates_the_three_tables(engine_at_revision: Engine) -> None:
    assert _tables(engine_at_revision) == set(TABLES)
    _read(engine_at_revision)
    _page(engine_at_revision, byte_length=4)
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)


def test_the_row_checks_refuse_a_wrong_length_and_bad_ink_pages(
    engine_at_revision: Engine,
) -> None:
    with pytest.raises(IntegrityError, match="a_notebook_read_has_bounded_ink_pages"):
        _read(engine_at_revision, ink_pages="{}")
    _read(engine_at_revision)
    with pytest.raises(IntegrityError, match="a_notebook_read_page_bytes_match_length"):
        _page(engine_at_revision, byte_length=5)


def test_this_revision_is_what_creates_and_admits_them(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set()
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    for name in NAMES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
        assert "capability_is_known" in str(refusal.value)
    command.upgrade(_config(), REVISION)
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_refuses_while_a_read_exists(engine_at_revision: Engine) -> None:
    _read(engine_at_revision)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_refuses_while_an_audit_event_names_a_notebook_capability(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAMES[2], purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)

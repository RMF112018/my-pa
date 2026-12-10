"""`b5d9f3a7c218` records what my-pa writes back into a notebook (WP-RMNT-2).

Upgrade to exactly this revision: `meeting_notebook_writes` exists and a read
can record an append. Downgrade one revision: the table and the four columns
go. The downgrade refuses, rather than lose that record, while a write row or
an appended read exists. The row checks: an append is all four columns or none,
an `appended` read names its pages, and a block carries its date.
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
REVISION: Final = "b5d9f3a7c218"
COLUMNS: Final = frozenset(
    {"appended_transcription_id", "appended_first_page", "appended_page_count", "appended_at"}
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


def test_the_revision_stacks_on_the_notebook_reads() -> None:
    assert _parent() == "e9c043e18778"


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _shape(engine: Engine) -> tuple[bool, set[str]]:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names(schema=SCHEMA))
    columns = {c["name"] for c in inspector.get_columns("meeting_notebook_reads", schema=SCHEMA)}
    return "meeting_notebook_writes" in tables, columns & COLUMNS


def _meeting(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meetings (meeting_id, principal_id, title, start_at, "
                "timezone_name, created_at, updated_at) VALUES ('mtg_aaaa0001aaaa0001', "
                ":principal, 'Synthetic', :at, 'UTC', :at, :at) ON CONFLICT DO NOTHING"
            ),
            {"principal": PRINCIPAL, "at": AT},
        )


def _read(engine: Engine, *, status: str = "transcribed", appended: bool = False) -> None:
    _meeting(engine)
    append = (
        {"tx": "nbtx_aaaa0001aaaa0001", "first": 5, "count": 2, "appended_at": AT}
        if appended
        else {"tx": None, "first": None, "count": None, "appended_at": None}
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_notebook_reads (read_id, principal_id, "
                "meeting_id, remote_path, notebook_name, version, status, ink_set_sha256, "
                "ink_pages, page_count, document_id, annotations_sha256, created_at, "
                "updated_at, appended_transcription_id, appended_first_page, "
                "appended_page_count, appended_at) VALUES (:read, :principal, "
                "'mtg_aaaa0001aaaa0001', '/TBR/TBR Standup/n', 'n', 1, :status, "
                "repeat('a', 64), '{2,4}', 4, 'doc-1', repeat('b', 64), :at, :at, "
                ":tx, :first, :count, :appended_at)"
            ),
            {"read": READ, "principal": PRINCIPAL, "status": status, "at": AT, **append},
        )


def _write(engine: Engine, *, blocked: str | None = None, dated: bool = True) -> None:
    _meeting(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.meeting_notebook_writes (principal_id, remote_path, "
                "meeting_id, summary_page_ids, pending_page_ids, blocked_reason, blocked_at, "
                "created_at, updated_at) VALUES (:principal, '/TBR/TBR Standup/n', "
                "'mtg_aaaa0001aaaa0001', '{p1}', '{}', :blocked, :blocked_at, :at, :at)"
            ),
            {
                "principal": PRINCIPAL,
                "blocked": blocked,
                "blocked_at": AT if blocked and dated else None,
                "at": AT,
            },
        )


def test_this_revision_adds_the_table_and_the_append_columns(engine_at_revision: Engine) -> None:
    assert _shape(engine_at_revision) == (True, set(COLUMNS))
    _read(engine_at_revision, status="appended", appended=True)
    _write(engine_at_revision, blocked="page_ids_changed")


def test_the_row_checks(engine_at_revision: Engine) -> None:
    with pytest.raises(IntegrityError, match="an_appended_notebook_read_names_its_pages"):
        _read(engine_at_revision, status="appended")
    with pytest.raises(IntegrityError, match="a_notebook_write_block_is_dated"):
        _write(engine_at_revision, blocked="page_ids_changed", dated=False)


def test_this_revision_is_what_adds_them(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert _shape(engine_at_revision) == (False, set())
    command.upgrade(_config(), REVISION)
    assert _shape(engine_at_revision) == (True, set(COLUMNS))


@pytest.mark.parametrize("holder", ["write", "append"])
def test_the_downgrade_refuses_while_a_write_is_recorded(
    engine_at_revision: Engine, holder: str
) -> None:
    if holder == "write":
        _write(engine_at_revision)
    else:
        _read(engine_at_revision, status="appended", appended=True)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _shape(engine_at_revision) == (True, set(COLUMNS))


def test_a_summary_block_carries_its_date(engine_at_revision: Engine) -> None:
    _meeting(engine_at_revision)
    insert = (
        "INSERT INTO knowledge.meeting_notebook_writes (principal_id, remote_path, "
        "meeting_id, summary_page_ids, pending_page_ids, summary_blocked_reason, "
        "summary_blocked_at, created_at, updated_at) VALUES (:principal, :path, "
        "'mtg_aaaa0001aaaa0001', '{}', '{}', 'member_unknown', :blocked_at, :at, :at)"
    )
    with (
        pytest.raises(IntegrityError, match="a_notebook_write_summary_block_is_dated"),
        engine_at_revision.begin() as connection,
    ):
        connection.execute(
            text(insert),
            {"principal": PRINCIPAL, "path": "/TBR/a", "blocked_at": None, "at": AT},
        )
    with engine_at_revision.begin() as connection:
        connection.execute(
            text(insert), {"principal": PRINCIPAL, "path": "/TBR/b", "blocked_at": AT, "at": AT}
        )

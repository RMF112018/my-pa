"""`c7e2a94d1f36` lets a notebook read be of the daily report, and keeps every older read.

A read made one revision earlier is a Meeting's afterwards, unchanged. The downgrade
refuses, deleting nothing, while a daily read exists.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

REVISION: Final = "c7e2a94d1f36"
PRINCIPAL: Final = "prn_aaaa0001aaaa0001"
COLUMNS: Final = {"source_kind", "operating_date", "daily_pages"}
AT: Final = "'2027-02-09T12:00:00+00:00'"
_READ: Final = f"""
    INSERT INTO knowledge.meeting_notebook_reads (read_id, principal_id, meeting_id,
      remote_path, notebook_name, version, status, ink_set_sha256, ink_pages, page_count,
      document_id, annotations_sha256, created_at, updated_at{{more}})
    VALUES ('nbrd_aaaa000{{n}}aaaa0001', '{PRINCIPAL}', {{meeting}}, '/TBR/{{n}}', 'n', 1,
      'pending', repeat('a', 64), ARRAY[1], 2, 'doc-{{n}}', repeat('b', 64), {AT}, {AT}{{values}})
    """  # noqa: S608 - fixed fictional values
_DAY: Final = f"""
    INSERT INTO knowledge.report_notebook_deliveries (principal_id, operating_date, status,
      reason_code, fence, attempts, check_after, created_at, updated_at)
    VALUES ('{PRINCIPAL}', '2027-02-09', 'held', 'no_ready', 0, 0, {AT}, {AT}, {AT})
    """  # noqa: S608 - fixed fictional values


@pytest.fixture
def config() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


@pytest.fixture
def engine(empty_database_url: str, config: Config) -> Iterator[Engine]:
    script = ScriptDirectory.from_config(config).get_revision(REVISION)
    assert script is not None and isinstance(script.down_revision, str)
    command.upgrade(config, script.down_revision)
    made = create_database_engine(empty_database_url)
    try:
        yield made
    finally:
        made.dispose()


def _columns(engine: Engine) -> set[str]:
    found = inspect(engine).get_columns("meeting_notebook_reads", schema="knowledge")
    return {column["name"] for column in found}


def _run(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        # The parents' own rules are not under test.
        connection.execute(text("SET LOCAL session_replication_role = 'replica'"))
        connection.execute(text(statement))


def test_older_reads_stay_and_a_daily_one_blocks_the_way_back(
    engine: Engine, config: Config
) -> None:
    _run(engine, _READ.format(n=1, meeting="'mtg_aaaa0001aaaa0001'", more="", values=""))
    command.upgrade(config, REVISION)
    assert _columns(engine) >= COLUMNS
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT source_kind, meeting_id, operating_date, daily_pages "
                "FROM knowledge.meeting_notebook_reads"
            )
        ).one()
    assert tuple(row) == ("meeting", "mtg_aaaa0001aaaa0001", None, None)
    command.downgrade(config, "-1")
    assert not _columns(engine) & COLUMNS

    command.upgrade(config, REVISION)
    _run(engine, _DAY)
    daily = {
        "more": ", source_kind, operating_date, daily_pages",
        "values": ", 'daily_report', '2027-02-09', '[]'",
    }
    with pytest.raises(DBAPIError, match="a_notebook_read_is_of_one_source"):
        _run(engine, _READ.format(n=2, meeting="'mtg_aaaa0001aaaa0001'", **daily))
    _run(engine, _READ.format(n=2, meeting="NULL", **daily))
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(config, "-1")
    with engine.connect() as connection:
        count = connection.execute(text("SELECT count(*) FROM knowledge.meeting_notebook_reads"))
        assert count.scalar_one() == 2

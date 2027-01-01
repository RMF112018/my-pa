"""MPI-DDEP 07 section 4, K1 to K4: the joined migration chain keeps every stored read.

Expected outcomes: `tests/ddep_joint/fixtures/joined_reader_outcomes.json`. The reader itself is
tested in `test_joined_notebook_reader.py`.
"""

from __future__ import annotations

from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_daily_notebook_reads_migration import _DAY, _READ, _run
from tests.database.test_meeting_notebook_editions_migration import _config

pytestmark = pytest.mark.database

ORDER = (
    "8b3d5f1e9c27", "5f0c8d2b7a61", "c7e2a94d1f36", "9ec464fbffaa", "a3d07c5e91b4",
    "d6f2b18e4a07", "e5a1c93d7f20", "f0b7d24c8e16", "1a6e9f3b5c48", "4d9b7e2c6a15",
)  # fmt: skip


@pytest.mark.migration_edge
def test_k1_to_k4_the_joined_chain_keeps_every_stored_read(empty_database_url: str) -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_heads() == [ORDER[-1]]
    walked = [one.revision for one in script.walk_revisions(ORDER[0], ORDER[-1])]
    assert tuple(reversed(walked)) == ORDER
    engine: Engine = create_database_engine(empty_database_url)

    def stored() -> list[tuple[Any, ...]]:
        with engine.connect() as connection:
            return [
                tuple(row)
                for table in ("meeting_notebook_reads", "report_notebook_deliveries")
                for row in connection.execute(
                    text(f"SELECT t::text FROM knowledge.{table} t ORDER BY 1")  # noqa: S608
                )
            ]

    def at() -> object:
        with engine.connect() as connection:
            return connection.scalar(text("SELECT version_num FROM alembic_version"))

    try:
        command.upgrade(_config(), "c7e2a94d1f36")
        meeting = "'mtg_aaaa0001aaaa0001'"
        _run(engine, _READ.format(n=1, meeting=meeting, more="", values=""))
        _run(engine, _DAY)
        _run(engine, _READ.format(
            n=2, meeting="NULL", more=", source_kind, operating_date, daily_pages",
            values=", 'daily_report', '2027-02-09', '[]'",
        ))  # fmt: skip
        before = stored()
        assert len(before) == 3
        for _ in range(2):
            command.upgrade(_config(), "head")
            command.upgrade(_config(), "head")  # as after a restart
            assert (at(), stored()) == (ORDER[-1], before)
            command.downgrade(_config(), "c7e2a94d1f36")
            assert (at(), stored()) == ("c7e2a94d1f36", before)
        with pytest.raises(DBAPIError, match="refusing to downgrade c7e2a94d1f36"):
            command.downgrade(_config(), "5f0c8d2b7a61")
        assert (at(), stored()) == ("c7e2a94d1f36", before)
    finally:
        engine.dispose()

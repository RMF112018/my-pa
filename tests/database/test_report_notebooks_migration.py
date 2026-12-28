"""`5f0c8d2b7a61` creates the daily report notebook ledger and nothing else.

Upgrade to exactly this revision: the table is there. Downgrade: it goes, unless it holds a
row: a delivery's record is never dropped with its table.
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

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "5f0c8d2b7a61"
PARENT: Final = "8b3d5f1e9c27"
TABLE: Final = "report_notebook_deliveries"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names(schema="knowledge"))


def test_the_revision_adds_one_table_and_takes_it_away(engine_at_revision: Engine) -> None:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None and revision.down_revision == PARENT
    after = _tables(engine_at_revision)
    command.downgrade(_config(), PARENT)
    assert after - _tables(engine_at_revision) == {TABLE}
    command.upgrade(_config(), REVISION)
    assert _tables(engine_at_revision) == after


def test_the_downgrade_refuses_while_a_row_exists(engine_at_revision: Engine) -> None:
    with engine_at_revision.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.report_notebook_deliveries (principal_id, operating_date, "
                "status, reason_code, fence, attempts, check_after, created_at, updated_at) "
                "VALUES ('prn_aaaa0001aaaa0001', '2027-02-09', 'held', 'no_ready', 0, 0, now(), "
                "now(), now())"
            )
        )
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)
    assert TABLE in _tables(engine_at_revision)

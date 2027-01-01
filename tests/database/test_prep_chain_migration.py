"""The revisions of MPI-DDEP 07 and 08 as one chain, from the head of main and back.

The tests of each revision look at its own step. These look at what a release does: all of them
over a database in use, all of them back while nothing is stored, and not back once one row is.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_meeting_notebook_editions_migration import _catalog, _config
from tests.database.test_meeting_notebook_editions_store import put
from tests.database.test_prep_service_migration import store as store_service
from tests.database.test_prep_watch_migration import store
from tests.database.test_research_exchange_migration import store as store_exchange
from tests.unit.test_meeting_notebook_editions import occurrence

pytestmark = pytest.mark.database

MAIN: Final = "c7e2a94d1f36"
CHAIN: Final = (
    "9ec464fbffaa", "a3d07c5e91b4", "d6f2b18e4a07", "e5a1c93d7f20", "f0b7d24c8e16", "1a6e9f3b5c48",
    "4d9b7e2c6a15",
)  # fmt: skip


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(empty_database_url)
    try:
        yield built
    finally:
        built.dispose()


def at(engine: Engine) -> object:
    with engine.connect() as connection:
        return connection.scalar(text("SELECT version_num FROM alembic_version"))


def test_the_chain_has_one_way_and_goes_there_and_back_over_a_database_in_use(
    engine: Engine,
) -> None:
    script = ScriptDirectory.from_config(_config())
    walked = [one.revision for one in script.walk_revisions(MAIN, CHAIN[-1])]
    assert tuple(reversed(walked)) == (MAIN, *CHAIN)
    command.upgrade(_config(), MAIN)
    with engine.begin() as connection:
        put(connection, occurrence(1))
        meeting = connection.execute(text("SELECT * FROM knowledge.meetings")).all()
    before = _catalog(engine)
    for _ in range(2):
        command.upgrade(_config(), CHAIN[-1])
        with engine.connect() as connection:
            assert connection.execute(text("SELECT * FROM knowledge.meetings")).all() == meeting
        command.downgrade(_config(), MAIN)
        assert _catalog(engine) == before
    with engine.connect() as connection:
        assert connection.execute(text("SELECT * FROM knowledge.meetings")).all() == meeting


@pytest.mark.parametrize(
    ("table", "kept_at"),
    [("research_exchanges", CHAIN[-1]), ("notebook_upload_attempts", "1a6e9f3b5c48")],
)
def test_one_stored_row_keeps_every_revision_below_it(
    engine: Engine, table: str, kept_at: str
) -> None:
    """The empty revisions above it go back; its own and those under it stay."""
    command.upgrade(_config(), kept_at)
    before = _catalog(engine)
    command.upgrade(_config(), CHAIN[-1])
    with engine.begin() as connection:
        put(connection, occurrence(1))
    (store_exchange if table == "research_exchanges" else store)(engine, table)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), MAIN)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    assert (at(engine), _catalog(engine)) == (kept_at, before)
    with engine.connect() as connection:
        kept = connection.scalar(text(f"SELECT count(*) FROM knowledge.{table}"))  # noqa: S608
    assert kept == 1


def test_a_way_back_that_meets_a_row_stops_there_and_the_way_up_goes_on(engine: Engine) -> None:
    """One transaction for each revision: the empty tables above the row are gone, no row is."""
    command.upgrade(_config(), CHAIN[-1])
    with engine.begin() as connection:
        put(connection, occurrence(1))
    store_service(engine, "prep_research_attempts")
    before = _catalog(engine)
    with pytest.raises(DBAPIError):
        command.downgrade(_config(), MAIN)
    assert at(engine) == "f0b7d24c8e16"
    command.upgrade(_config(), CHAIN[-1])
    assert (at(engine), _catalog(engine)) == (CHAIN[-1], before)
    with engine.connect() as connection:
        kept = connection.scalar(text("SELECT count(*) FROM knowledge.prep_research_attempts"))
    assert kept == 1

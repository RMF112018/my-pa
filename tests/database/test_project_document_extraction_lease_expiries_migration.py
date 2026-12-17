"""The WP-PDI-20d corrective-3 revision adds `lease_expiries` to the extraction jobs.

Drives the revision directly on an empty catalog: it adds exactly its one
column (with a 0 default for existing jobs) and its CHECK, and alters nothing
else; a downgrade refuses while any job counts a lease expiry and otherwise
removes exactly that column. The revision is resolved as the child edge of its
parent (WP-PDI-20's), so the head is never pinned as a literal here. Synthetic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from tests.database.test_project_document_extraction_checkpoints_migration import (
    _job,
    empty_engine,  # noqa: F401 - the fixture
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
PARENT: Final = "a4c7e2b9d150"
TABLE: Final = "project_document_extraction_jobs"
COLUMN: Final = "lease_expiries"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


#: The corrective-3 revision: the one child of WP-PDI-20's that counts lease expiries.
LEASES: Final = next(
    rev.revision
    for rev in ScriptDirectory.from_config(_config()).walk_revisions()
    if rev.down_revision == PARENT and "lease expiries" in (rev.doc or "")
)


def _columns(engine: Engine) -> dict[str, dict[str, object]]:
    return {c["name"]: c for c in inspect(engine).get_columns(TABLE, schema=SCHEMA)}


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def test_the_revision_is_the_child_of_wp_pdi_20() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision(LEASES).down_revision == PARENT


def test_the_revision_adds_exactly_its_column_and_a_downgrade_removes_it(
    empty_engine: Engine,  # noqa: F811
) -> None:
    command.upgrade(_config(), PARENT)
    _job(empty_engine)
    tables = set(inspect(empty_engine).get_table_names(schema=SCHEMA))
    before = _columns(empty_engine)
    command.upgrade(_config(), LEASES)
    after = _columns(empty_engine)
    assert set(after) - set(before) == {COLUMN}
    assert after[COLUMN]["nullable"] is False
    assert set(inspect(empty_engine).get_table_names(schema=SCHEMA)) == tables
    with empty_engine.connect() as connection:
        assert connection.execute(text(f"SELECT {COLUMN} FROM {SCHEMA}.{TABLE}")).scalar() == 0  # noqa: S608
    command.downgrade(_config(), PARENT)
    assert set(_columns(empty_engine)) == set(before)


def test_the_downgrade_refuses_while_a_job_counts_a_lease_expiry(
    empty_engine: Engine,  # noqa: F811
) -> None:
    command.upgrade(_config(), LEASES)
    _job(empty_engine)
    _execute(empty_engine, f"UPDATE {SCHEMA}.{TABLE} SET {COLUMN} = 2")  # noqa: S608
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)
    assert COLUMN in _columns(empty_engine)
    _execute(empty_engine, f"UPDATE {SCHEMA}.{TABLE} SET {COLUMN} = 0")  # noqa: S608
    command.downgrade(_config(), PARENT)
    assert COLUMN not in _columns(empty_engine)


def test_the_check_refuses_a_negative_count(empty_engine: Engine) -> None:  # noqa: F811
    command.upgrade(_config(), LEASES)
    _job(empty_engine)
    with pytest.raises(DBAPIError, match="lease_expiries_are_counted"):
        _execute(empty_engine, f"UPDATE {SCHEMA}.{TABLE} SET {COLUMN} = -1")  # noqa: S608

"""The WP-PDI-22 revision: encrypted documents wait for the owner's password.

Drives the revision directly on an empty catalog: it adds exactly its one
nullable column with its CHECK, reopens a job settled `unsupported`
`encrypted` as `eligible` (attempts kept) and leaves every other job alone; a
downgrade returns a resting `password_required` job to `unsupported`
`encrypted` and removes exactly that column. The revision is resolved as the
child edge of WP-PDI-20e's, so the head is never pinned as a literal here.
Synthetic.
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
PARENT: Final = "7e3c5a91d2f4"
TABLE: Final = f"{SCHEMA}.project_document_extraction_jobs"
COLUMN: Final = "password_set"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


#: The WP-PDI-22 revision: the one child of WP-PDI-20e's that adds the password set.
PASSWORDS: Final = next(
    rev.revision
    for rev in ScriptDirectory.from_config(_config()).walk_revisions()
    if rev.down_revision == PARENT and "wait for a password" in (rev.doc or "")
)


def _columns(engine: Engine) -> set[str]:
    return {
        c["name"]
        for c in inspect(engine).get_columns("project_document_extraction_jobs", schema=SCHEMA)
    }


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _state(engine: Engine) -> tuple[object, ...]:
    with engine.connect() as connection:
        row = connection.execute(
            text(f"SELECT status, reason, attempts, next_attempt_at FROM {TABLE}")  # noqa: S608
        ).one()
    return tuple(row)


def test_the_revision_is_the_child_of_wp_pdi_20e() -> None:
    assert ScriptDirectory.from_config(_config()).get_revision(PASSWORDS).down_revision == PARENT


def test_an_encrypted_job_is_reopened_and_the_column_added(
    empty_engine: Engine,  # noqa: F811
) -> None:
    command.upgrade(_config(), PARENT)
    _job(empty_engine)
    _execute(
        empty_engine,
        f"UPDATE {TABLE} SET status = 'unsupported', reason = 'encrypted', attempts = 1",  # noqa: S608
    )
    before = _columns(empty_engine)
    command.upgrade(_config(), PASSWORDS)
    assert _columns(empty_engine) - before == {COLUMN}
    assert _state(empty_engine) == ("eligible", None, 1, None)
    # The job then waits for a password; the downgrade restores the old verdict.
    _execute(
        empty_engine,
        f"UPDATE {TABLE} SET status = 'deferred', reason = 'password_required', "  # noqa: S608
        f"attempts = 2, {COLUMN} = '0123456789abcdef'",
    )
    command.downgrade(_config(), PARENT)
    assert _columns(empty_engine) == before
    assert _state(empty_engine) == ("unsupported", "encrypted", 2, None)


@pytest.mark.parametrize(
    ("status", "reason"),
    [("unsupported", "legacy_binary_format"), ("failed", "malformed"), ("eligible", None)],
)
def test_other_jobs_are_left_alone(
    empty_engine: Engine,  # noqa: F811
    status: str,
    reason: str | None,
) -> None:
    command.upgrade(_config(), PARENT)
    _job(empty_engine)
    value = "NULL" if reason is None else f"'{reason}'"
    _execute(empty_engine, f"UPDATE {TABLE} SET status = '{status}', reason = {value}")  # noqa: S608
    command.upgrade(_config(), PASSWORDS)
    assert _state(empty_engine)[:2] == (status, reason)


def test_the_check_admits_only_a_fingerprint(empty_engine: Engine) -> None:  # noqa: F811
    command.upgrade(_config(), PASSWORDS)
    _job(empty_engine)
    _execute(empty_engine, f"UPDATE {TABLE} SET {COLUMN} = '0123456789abcdef'")  # noqa: S608
    for bad in ("'Synthetic-Pass'", "'0123456789ABCDEF'", "''"):
        with pytest.raises(DBAPIError, match="password_set_is_a_fingerprint"):
            _execute(empty_engine, f"UPDATE {TABLE} SET {COLUMN} = {bad}")  # noqa: S608

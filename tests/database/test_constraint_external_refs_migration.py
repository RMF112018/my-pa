"""`5c2d8e91a4b7` is what creates the pairing table and admits its four names.

`authorize` commits an `audit_events` row before a handler runs, so a capability
in the `Capability` enum and absent from the stored `capability_is_known` CHECK
answers `internal_error` against a migrated database. This module drives the
revision directly: upgrade to it, see the table and its names; downgrade
exactly one revision, see both go and everything else stand; and see the
downgrade refuse, rather than lose data, once a pairing or an audit event exists.

Written as inserts, not as a parse of `pg_constraint`: the failure this revision
can have is an insert refused at request time.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_constraint_external_refs import _bind, _seed
from tests.database.test_constraint_persistence_adapter import CONSTRAINT_A
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "5c2d8e91a4b7"
NAMES: Final = (
    "constraint_external_refs.list",
    "constraint_external_refs.resolve",
    "constraint_external_refs.bind",
    "constraint_external_refs.unbind",
)
TABLE: Final = "constraint_external_refs"
INDEXES: Final = frozenset(
    {
        "one_live_constraint_external_ref_per_row",
        "one_live_constraint_external_ref_per_constraint",
        "constraint_external_refs_by_project_scope",
    }
)


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _parent() -> str:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert isinstance(revision.down_revision, str)
    return revision.down_revision


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    return empty_database_url


@pytest.fixture
def engine_at_revision(disposable_database: str) -> Iterator[Engine]:
    """An empty database upgraded to exactly this revision, independent of the head."""
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _table_exists(engine: Engine) -> bool:
    return inspect(engine).has_table(TABLE, schema=SCHEMA)


def _index_names(engine: Engine) -> set[str]:
    return {index["name"] for index in inspect(engine).get_indexes(TABLE, schema=SCHEMA)}


def test_this_revision_creates_the_table_its_indexes_and_admits_the_names(
    engine_at_revision: Engine,
) -> None:
    assert _table_exists(engine_at_revision)
    assert _index_names(engine_at_revision) >= INDEXES
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the table and the four names go, the rest stands."""
    # The admitted audit rows above would block the downgrade, so none is written here.
    command.downgrade(_config(), _parent())

    assert not _table_exists(engine_at_revision)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    for name in NAMES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
        assert "capability_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    assert _table_exists(engine_at_revision)
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)


def test_the_downgrade_refuses_while_an_audit_event_names_a_pairing_capability(
    engine_at_revision: Engine,
) -> None:
    _audit(engine_at_revision, capability=NAMES[0], purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _table_exists(engine_at_revision)


def test_the_downgrade_refuses_while_a_pairing_exists(engine_at_revision: Engine) -> None:
    with engine_at_revision.begin() as connection:
        repository = _seed(connection)
        answers = _bind(repository, ("xl:1.10", CONSTRAINT_A))
        assert answers[0]["outcome"] == "created"
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _table_exists(engine_at_revision)


def test_the_downgrade_is_clean_when_nothing_was_written(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert not _table_exists(engine_at_revision)

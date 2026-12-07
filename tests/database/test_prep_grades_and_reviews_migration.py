"""`4b8e1d6c2f90` creates the prep grade, lease, ruling and failure tables and admits their names.

Driven directly, like `9f3c7d2e5a18`'s test: upgrade to exactly this revision
and see the four tables, the guards and the seven `prep.review` names and two
purposes admitted; downgrade one revision and see them go with everything else
standing and the parent's CHECKs restored byte-identical; and see the
downgrade refuse, deleting nothing, once an audit event names a new name or a
prep row exists.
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
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.contract.test_meeting_mcp import _insert_partition
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)
from tests.database.test_prep_grading_and_review import CHATGPT_CLIENT, GradeModel, GradeWorld
from tests.database.test_prep_runs_and_planner import PREFIX

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "4b8e1d6c2f90"
NAMES: Final = (
    "prep.reviews.due",
    "prep.review.lease",
    "prep.review.packet.read",
    "prep.review.submit",
    "prep.review.disputes",
    "prep.review.rule",
    "prep.review.read",
)
PURPOSES: Final = ("meeting_prep_review", "meeting_prep_review_authoring")
TABLES: Final = (
    "prep_grades",
    "prep_review_leases",
    "prep_review_rulings",
    "prep_grading_failures",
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
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    inspector = inspect(engine)
    return {name for name in TABLES if inspector.has_table(name, schema=SCHEMA)}


def _leased(engine: Engine, tmp_path: Path) -> None:
    """A real lease (a run, its Meeting, transcript and prep) through the capabilities."""
    root = tmp_path / "workspace"
    (root / PREFIX).mkdir(parents=True)
    with engine.begin() as connection:
        mine = _insert_partition(connection).principal.principal_id
        theirs = _insert_partition(connection).principal.principal_id
    world = GradeWorld(engine, engine, root, mine, theirs, model=GradeModel())
    world.ready("2026-12-01T15:00:00Z")
    world.ok("prep.review.lease", {}, client=CHATGPT_CLIENT)


def test_this_revision_creates_the_tables_and_admits_the_names(
    engine_at_revision: Engine,
) -> None:
    assert _tables(engine_at_revision) == set(TABLES)
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
    for purpose in PURPOSES:
        _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=purpose)
    inspector = inspect(engine_at_revision)
    indexes = {
        index["name"]: index
        for table in ("prep_grades", "prep_review_leases")
        for index in inspector.get_indexes(table, schema=SCHEMA)
    }
    for name in (
        "one_local_prep_grade_per_ledger_key",
        "one_client_prep_grade_per_run",
        "one_active_prep_review_lease_per_run",
        "one_active_prep_review_lease_per_writer",
    ):
        assert indexes[name]["unique"], name
    # The local ledger key holds the prompt version and the model.
    assert {"model", "prompt_version", "transcript_id"} <= set(
        indexes["one_local_prep_grade_per_ledger_key"]["column_names"]
    )


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())

    assert _tables(engine_at_revision) == set()
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    for name in NAMES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
        assert "capability_is_known" in str(refusal.value)
    for purpose in PURPOSES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=purpose)
        assert "purpose_is_known" in str(refusal.value)

    command.upgrade(_config(), REVISION)
    assert _tables(engine_at_revision) == set(TABLES)


@pytest.mark.parametrize("name", NAMES)
def test_the_downgrade_refuses_while_an_audit_event_names_a_capability(
    engine_at_revision: Engine, name: str
) -> None:
    _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


@pytest.mark.parametrize("purpose", PURPOSES)
def test_the_downgrade_refuses_while_an_audit_event_names_a_purpose(
    engine_at_revision: Engine, purpose: str
) -> None:
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=purpose)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


def test_the_downgrade_refuses_while_a_lease_exists(
    engine_at_revision: Engine, tmp_path: Path
) -> None:
    _leased(engine_at_revision, tmp_path)
    with engine_at_revision.begin() as connection:
        # Its audit rows go too, so only the lease row holds the downgrade.
        connection.execute(
            text(
                f"DELETE FROM {SCHEMA}.audit_events WHERE capability LIKE 'prep.review%' "  # noqa: S608
                "OR purpose LIKE 'meeting_prep_review%'"
            )
        )
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set(TABLES)


@pytest.mark.parametrize("table", ["prep_grades", "prep_review_rulings"])
def test_the_append_only_tables_refuse_truncate(engine_at_revision: Engine, table: str) -> None:
    """The statement-level guard fires even on an empty table; UPDATE and DELETE of a
    stored grade are refused in `test_prep_grading_and_review.py`."""
    with pytest.raises(DBAPIError, match="refuses"), engine_at_revision.begin() as connection:
        connection.execute(text(f"TRUNCATE {SCHEMA}.{table}"))


def test_the_downgrade_is_clean_when_nothing_was_written(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), _parent())
    assert _tables(engine_at_revision) == set()


_RESTATED: Final = (
    ("audit_events", "capability_is_known"),
    ("audit_events", "purpose_is_known"),
)


def _check_definitions(engine: Engine) -> dict[tuple[str, str], str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT rel.relname, con.conname, pg_get_constraintdef(con.oid) "
                "FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = :schema AND con.contype = 'c'"
            ),
            {"schema": SCHEMA},
        ).all()
    found = {(table, name): definition for table, name, definition in rows}
    return {key: found[key] for key in _RESTATED}


def test_the_downgrade_restores_exactly_the_parent_checks(disposable_database: str) -> None:
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), _parent())
        parent = _check_definitions(engine)
        command.upgrade(_config(), REVISION)
        assert _check_definitions(engine) != parent
        command.downgrade(_config(), _parent())
        assert _check_definitions(engine) == parent
        _audit(engine, capability="knowledge.semantic_search", purpose=SETTLED_PURPOSE)
    finally:
        engine.dispose()

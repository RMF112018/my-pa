"""`52622d5f6336` adds the semantic signal columns and ledger, and downgrades safely.

Drives the revision directly: upgrade to it and see the columns, the reasons code and
the ledger; downgrade one revision and see them go with every title-rule signal kept;
and see the downgrade refuse, deleting nothing, once a person has decided a semantic
signal, while an undecided one (a derived pointer) is removed by it.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.communications_search_world import World
from tests.database.test_constraint_persistence_adapter import PRINCIPAL_A
from tests.database.test_constraint_signals import NOW, _seed, _sweeper

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "52622d5f6336"
PARENT: Final = "21384d55cef8"
COLUMNS: Final = frozenset({"signal_source", "judge_model", "prompt_version"})


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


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


def _columns(engine: Engine) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns("constraint_signals", schema=SCHEMA)}


def _has_ledger(engine: Engine) -> bool:
    return inspect(engine).has_table("constraint_semantic_scans", schema=SCHEMA)


def _flag(engine: Engine) -> None:
    """One title-rule signal, then the same row relabelled semantic (a second pair)."""
    with engine.begin() as connection:
        _seed(connection)
    world = World(engine, principal_id=PRINCIPAL_A, tag="mig")
    world.message(
        1,
        subject="Trailer",
        text="BPC-2026-01107 approved. The Temp Fence Permit is filed.",
        when=NOW.replace(day=20),
    )
    assert _sweeper(engine, clock=NOW).sweep(PRINCIPAL_A).counts["signals_created"] == 2
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.constraint_signals SET signal_source = 'semantic', "
                "judge_model = 'judge:test', prompt_version = 'csig-judge-v2', "
                "reasons = ARRAY['semantic_judge'] WHERE constraint_id = ("
                "SELECT min(constraint_id) FROM knowledge.constraint_signals)"
            )
        )


def _count(engine: Engine) -> int:
    with engine.begin() as connection:
        return int(
            connection.execute(
                select(func.count()).select_from(text("knowledge.constraint_signals"))
            ).scalar_one()
        )


def test_this_revision_adds_the_columns_the_code_and_the_ledger(
    engine_at_revision: Engine,
) -> None:
    assert _columns(engine_at_revision) >= COLUMNS
    assert _has_ledger(engine_at_revision)
    checks = {
        check["name"]: str(check["sqltext"])
        for check in inspect(engine_at_revision).get_check_constraints(
            "constraint_signals", schema=SCHEMA
        )
    }
    assert "semantic_judge" in checks["a_constraint_signal_reasons_are_closed_codes"]
    assert "a_semantic_constraint_signal_names_its_judge" in checks


def test_the_downgrade_is_clean_when_nothing_was_written(engine_at_revision: Engine) -> None:
    command.downgrade(_config(), PARENT)
    assert not (COLUMNS & _columns(engine_at_revision))
    assert not _has_ledger(engine_at_revision)
    command.upgrade(_config(), REVISION)
    assert _columns(engine_at_revision) >= COLUMNS


def test_the_downgrade_removes_undecided_semantic_signals_and_keeps_the_rules(
    engine_at_revision: Engine,
) -> None:
    _flag(engine_at_revision)
    assert _count(engine_at_revision) == 2
    command.downgrade(_config(), PARENT)
    assert _count(engine_at_revision) == 1
    assert not (COLUMNS & _columns(engine_at_revision))


def test_the_downgrade_refuses_while_a_semantic_signal_is_decided(
    engine_at_revision: Engine,
) -> None:
    _flag(engine_at_revision)
    with engine_at_revision.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.constraint_signals SET state = 'dismissed', "
                "reviewed_at = created_at, reviewed_origin = 'client' "
                "WHERE signal_source = 'semantic'"
            )
        )
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)
    assert _count(engine_at_revision) == 2
    assert _columns(engine_at_revision) >= COLUMNS
    assert _has_ledger(engine_at_revision)

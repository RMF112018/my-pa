"""`a7e2c4b19d36` adds the two source entity link tables, additively.

Drives the revision directly on an empty catalog: empty to head and back to
empty; at the revision both tables exist with their closed sets and the entity
foreign key; one step down removes exactly those two tables and leaves every
other table (and the rows in it) alone.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "a7e2c4b19d36"
PARENT: Final = "4b8e1d6c2f90"
PRINCIPAL: Final = "prn_entitylinkmigr01"
ENTITY: Final = "ent_entitylinkmigr01"
TABLES: Final = frozenset({"source_entity_links", "source_entity_link_states"})


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names(schema=SCHEMA))


def _entity(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.entities (entity_id, principal_id, entity_type, "
                "canonical_name, display_name) VALUES (:e, :p, 'person', 'Jo Sample', 'Jo Sample')"
            ),
            {"e": ENTITY, "p": PRINCIPAL},
        )


def _link(engine: Engine, *, role: str = "sender", method: str = "email_exact") -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.source_entity_links (principal_id, source_kind, source_id, "
                "entity_id, role, method, created_at) VALUES (:p, 'communication_message', "
                "'cmsg_migration0001', :e, :role, :method, now())"
            ),
            {"p": PRINCIPAL, "e": ENTITY, "role": role, "method": method},
        )


def test_empty_to_head_to_empty(empty_engine: Engine) -> None:
    command.upgrade(_config(), "head")
    assert _tables(empty_engine) >= TABLES
    command.downgrade(_config(), "base")
    assert not TABLES & _tables(empty_engine)


def test_the_revision_adds_exactly_two_tables_and_the_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    _entity(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    _link(empty_engine)
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before
    with empty_engine.begin() as connection:
        held = connection.execute(text("SELECT count(*) FROM knowledge.entities")).scalar_one()
    assert held == 1


@pytest.mark.parametrize(
    ("role", "method", "constraint"),
    [
        ("owner", "email_exact", "a_source_entity_link_role_is_known"),
        ("sender", "fuzzy", "a_source_entity_link_method_is_known"),
    ],
)
def test_the_closed_sets_are_enforced(
    empty_engine: Engine, role: str, method: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _entity(empty_engine)
    with pytest.raises(DBAPIError, match=constraint):
        _link(empty_engine, role=role, method=method)


def test_a_link_names_an_entity_of_its_principal_and_cascades_with_it(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match="a_source_entity_link_names_an_entity_of_its_principal"):
        _link(empty_engine)
    _entity(empty_engine)
    _link(empty_engine)
    with empty_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM knowledge.entities WHERE entity_id = :e"), {"e": ENTITY}
        )
        left = connection.execute(
            text("SELECT count(*) FROM knowledge.source_entity_links")
        ).scalar_one()
    assert left == 0


def test_the_table_admits_every_index_kind_and_the_elr1b_roles(empty_engine: Engine) -> None:
    """A resolver registered later for another indexed kind changes no CHECK."""
    command.upgrade(_config(), REVISION)
    _entity(empty_engine)
    with empty_engine.begin() as connection:
        for kind, role in (("constraint", "bic"), ("task", "author"), ("capture", "mention")):
            connection.execute(
                text(
                    "INSERT INTO knowledge.source_entity_links (principal_id, source_kind, "
                    "source_id, entity_id, role, method, created_at) VALUES (:p, :kind, 'x-1', "
                    ":e, :role, 'name_exact', now())"
                ),
                {"p": PRINCIPAL, "e": ENTITY, "kind": kind, "role": role},
            )
    with (
        pytest.raises(DBAPIError, match="a_source_entity_link_kind_is_known"),
        empty_engine.begin() as connection,
    ):
        connection.execute(
            text(
                "INSERT INTO knowledge.source_entity_links (principal_id, source_kind, "
                "source_id, entity_id, role, method, created_at) VALUES (:p, 'unknown', "
                "'x-1', :e, 'mention', 'name_exact', now())"
            ),
            {"p": PRINCIPAL, "e": ENTITY},
        )

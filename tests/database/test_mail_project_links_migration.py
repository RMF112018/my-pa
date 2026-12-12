"""`5d3a9c7e1b42` adds the mail project link and cursor tables, additively (WP-MPL).

Drives the revision directly on an empty catalog: empty to head and back to
empty; at the revision both tables exist with their shape checks and the link's
Project foreign key (which cascades); one step down removes exactly those two
tables and leaves every other table (and the rows in it) alone. A new method name
is admitted without a schema change; text in the evidence column is refused; the
cursor holds one row per Principal, a message id or `NULL`, never text.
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
SCHEMA: Final = "knowledge"
REVISION: Final = "5d3a9c7e1b42"
PARENT: Final = "2f7152aa90da"
PRINCIPAL: Final = "prn_mailprojmigr01"
PROJECT: Final = "prj_mailprojmigr01"
TABLE: Final = "communication_project_links"
CURSORS: Final = "communication_project_link_cursors"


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


def _project(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.projects (project_id, principal_id, name, opened_at, "
                "created_at, updated_at) VALUES (:j, :p, 'Sample', now(), now(), now())"
            ),
            {"j": PROJECT, "p": PRINCIPAL},
        )


def _link(
    engine: Engine,
    *,
    method: str = "number_subject",
    tier: int = 1,
    evidence: str = "tok:0123456789abcdef",
) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.communication_project_links (principal_id, message_id, "
                "project_id, method, tier, evidence, rules_version, created_at, updated_at) "
                "VALUES (:p, 'cmsg_migration0001', :j, :method, :tier, :evidence, 'mpl-v1', "
                "now(), now())"
            ),
            {"p": PRINCIPAL, "j": PROJECT, "method": method, "tier": tier, "evidence": evidence},
        )


def _cursor(engine: Engine, after: str | None, principal: str = PRINCIPAL) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.communication_project_link_cursors (principal_id, "
                "resume_after, rules_version, updated_at) VALUES (:p, :after, 'mpl-v1', now())"
            ),
            {"p": principal, "after": after},
        )


def test_the_parent_is_the_pdi9_revision() -> None:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert revision.down_revision == PARENT


def test_empty_to_head_to_empty(empty_engine: Engine) -> None:
    command.upgrade(_config(), "head")
    assert {TABLE, CURSORS} <= _tables(empty_engine)
    command.downgrade(_config(), "base")
    assert not {TABLE, CURSORS} & _tables(empty_engine)


def test_the_revision_adds_exactly_two_tables_and_the_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    _project(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == {TABLE, CURSORS}
    indexes = {index["name"] for index in inspect(empty_engine).get_indexes(TABLE, SCHEMA)}
    assert indexes == {"communication_project_links_by_project"}
    _link(empty_engine)
    _cursor(empty_engine, "cmsg_migration0001")
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before
    with empty_engine.begin() as connection:
        held = connection.execute(text("SELECT count(*) FROM knowledge.projects")).scalar_one()
    assert held == 1


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"method": "Number Subject"}, "a_communication_project_link_method_is_shaped"),
        ({"tier": 0}, "a_communication_project_link_tier_is_known"),
        ({"tier": 10}, "a_communication_project_link_tier_is_known"),
        (
            {"evidence": "tok:RE N302602 pay app"},
            "a_communication_project_link_evidence_is_a_descriptor",
        ),
    ],
)
def test_the_shape_checks_are_enforced(
    empty_engine: Engine, values: dict[str, object], constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _project(empty_engine)
    with pytest.raises(DBAPIError, match=constraint):
        _link(empty_engine, **values)  # type: ignore[arg-type]


def test_a_new_method_and_a_suggested_tier_need_no_schema_change(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _project(empty_engine)
    _link(empty_engine, method="neighbour_vote", tier=8, evidence="nn:x1")


def test_a_link_names_a_project_of_its_principal_and_cascades_with_it(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(
        DBAPIError, match="a_communication_project_link_names_a_project_of_its_principal"
    ):
        _link(empty_engine)
    _project(empty_engine)
    _link(empty_engine)
    with empty_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM knowledge.projects WHERE project_id = :j"), {"j": PROJECT}
        )
        left = connection.execute(
            text("SELECT count(*) FROM knowledge.communication_project_links")
        ).scalar_one()
    assert left == 0


def test_the_cursor_is_one_row_per_principal_holding_a_message_id_or_null(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    _cursor(empty_engine, None)
    with pytest.raises(DBAPIError, match="communication_project_link_cursors_pkey"):
        _cursor(empty_engine, "cmsg_migration0001")
    with pytest.raises(DBAPIError, match="resume_after_is_an_opaque_identifier"):
        _cursor(empty_engine, "RE N302602 pay app", principal="prn_mailprojmigr02")

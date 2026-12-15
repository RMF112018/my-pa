"""`9c4e2a7f1b3d` adds the WP-PDI-14 association records, additively.

Drives the revision directly on an empty catalog: it adds exactly its one
table (and indexes); a downgrade refuses while any record exists and otherwise
removes exactly that table; the CHECKs refuse what the domain never writes (a
reference class as controlling, unrelated with an authority, a proposal that
decides, a mis-shaped target, an unbounded record). Synthetic.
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
#: The revision under test (this WP's; spelled by `upgrade`/`downgrade` below).
REVISION: Final = "9c4e2a7f1b3d"
PARENT: Final = "3f8a6d2c9e17"
TABLE: Final = "project_document_associations"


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


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _row(
    *,
    scope: str = "'item'",
    item: str = "'i1'",
    etag: str = "NULL",
    prefix: str = "NULL",
    klass: str = "'related'",
    authority: str = "'supporting'",
    decided_by: str = "'owner'",
    others: str = "'[]'",
    record: str = "a",
) -> str:
    return (
        f"INSERT INTO {SCHEMA}.{TABLE} (principal_id, project_id, record_id, slot_key, scope, "  # noqa: S608
        "drive_id, item_id, source_etag, path_prefix, association_class, authority, "
        "authority_qualifier, other_projects, basis, decided_by, actor_id, decided_at, "
        "supersedes, recorded_at) VALUES ('prn_pdiassocmig0001', 'prj_pdiassocmig0001', "
        f"'asc_' || repeat('{record}', 32), repeat('{record}', 64), {scope}, 'd1', {item}, {etag}, "
        f"{prefix}, {klass}, {authority}, NULL, {others}::jsonb, '[]'::jsonb, {decided_by}, "
        "'synthetic-owner', now(), NULL, now())"
    )


def test_the_revision_adds_its_table_and_a_downgrade_removes_it(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == {TABLE}
    indexes = {index["name"] for index in inspect(empty_engine).get_indexes(TABLE, schema=SCHEMA)}
    assert indexes == {
        "project_document_associations_chain_key",
        "project_document_associations_one_genesis_per_slot",
        "project_document_associations_one_successor",
        "project_document_associations_by_item",
    }
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_a_downgrade_refuses_while_a_record_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _row())
    with pytest.raises(DBAPIError, match="refusing to downgrade 9c4e2a7f1b3d"):
        command.downgrade(_config(), PARENT)
    assert TABLE in _tables(empty_engine)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            _row(klass="'external_reference'", authority="'controlling'"),
            "a_pdi_reference_is_never_controlling",
        ),
        (
            _row(klass="'unresolved'", authority="'controlling'"),
            "a_pdi_reference_is_never_controlling",
        ),
        (
            _row(klass="'unrelated'", authority="'reference_only'"),
            "a_pdi_unrelated_has_no_authority",
        ),
        (_row(decided_by="'proposal'"), "a_pdi_proposal_is_unresolved"),
        (_row(klass="NULL", authority="NULL"), "a_pdi_association_decides_or_revokes"),
        (_row(klass="'approved'"), "a_pdi_association_class_is_known"),
        (_row(decided_by="'rule'"), "a_pdi_association_target_is_shaped"),
        (_row(scope="'version'"), "a_pdi_association_target_is_shaped"),
        (
            _row(scope="'path_rule'", item="NULL", prefix="'Team'"),
            "a_pdi_association_target_is_shaped",
        ),
        (_row(others="'" + "[" + ",".join(["{}"] * 9) + "]'"), "a_pdi_association_json_is_bounded"),
    ],
    ids=[
        "external-controlling",
        "unresolved-controlling",
        "unrelated-authority",
        "proposal-decides",
        "revocation-without-predecessor",
        "class",
        "rule-on-item",
        "version-without-etag",
        "path-rule-by-owner",
        "other-projects-bound",
    ],
)
def test_the_checks_refuse_what_the_domain_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)
    _execute(empty_engine, _row())
    _execute(
        empty_engine,
        _row(
            scope="'path_rule'",
            item="NULL",
            prefix="'Team'",
            decided_by="'rule'",
            klass="'external_reference'",
            authority="'reference_only'",
            record="b",
        ),
    )

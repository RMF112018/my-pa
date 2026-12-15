"""WP-PDI-18: the additive scoped-authority revision `b7d41e9c2a58`.

On an empty database: the revision adds exactly its five columns and its
constraints to `knowledge.project_document_associations`, keeps every
existing row valid without a rewrite, refuses what the domain never writes,
and its downgrade refuses while a row uses a new column. All rows SYNTHETIC.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.domain.project_documents.authority_scope import SCOPE_AREAS
from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_project_document_associations_migration import _row

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
TABLE: Final = "project_document_associations"
#: The revision under test and its parent (spelled by `upgrade`/`downgrade` below).
REVISION: Final = "b7d41e9c2a58"
PARENT: Final = "5e1b8c3a7d24"
COLUMNS: Final = {"authority_scope", "scope_note", "proposal_id", "evidence", "proposed"}
PROPOSAL: Final = "'asc_' || repeat('f', 32)"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _columns(engine: Engine) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(TABLE, schema=SCHEMA)}


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _scoped(
    *,
    scope: str = "NULL",
    note: str = "NULL",
    proposal: str = "NULL",
    evidence: str = "'[]'",
    proposed: str = "NULL",
    record: str = "a",
    item: str = "'i1'",
    klass: str = "'related'",
    authority: str = "'supporting'",
    decided_by: str = "'owner'",
) -> str:
    """One genesis row (`_row` of WP-PDI-14) with this revision's columns."""
    base = _row(record=record, item=item, klass=klass, authority=authority, decided_by=decided_by)
    head, values = base.split(" VALUES ", 1)
    return (
        head.replace(
            "supersedes, recorded_at)",
            "supersedes, recorded_at, authority_scope, scope_note, proposal_id, evidence,"
            " proposed)",
        )
        + " VALUES "
        + values[: -len(")")]
        + f", {scope}, {note}, {proposal}, {evidence}::jsonb, {proposed}::jsonb)"
    )


def _proposal(engine: Engine) -> None:
    _execute(
        engine,
        _scoped(
            record="f",
            item="'i9'",
            klass="'unresolved'",
            authority="'none'",
            decided_by="'proposal'",
            proposed='\'{"association_class": "primary"}\'',
        )
        .replace("'item', 'd1'", "'version', 'd1'")
        .replace("'i9', NULL", "'i9', 'e9'"),
    )


def test_the_frozen_vocabulary_is_the_domain_s() -> None:
    migration = (
        ROOT / "migrations/versions/20261215_b7d41e9c2a58_pdi_association_scoped_authority.py"
    )
    source = migration.read_text(encoding="utf-8")
    frozen = source.split("_AREAS: Final = (", 1)[1].split("::text[]", 1)[0]
    assert tuple(part.strip(" '\"\n[]ARY") for part in frozen.split(",")) == SCOPE_AREAS


def test_the_revision_adds_exactly_its_columns_and_keeps_existing_rows(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _columns(empty_engine)
    for n in range(20):  # about the production row count
        _execute(
            empty_engine,
            _row(record=f"{n % 10}", item=f"'i{n}'")
            .replace("repeat('" + f"{n % 10}" + "', 32)", f"'{n:032x}'")
            .replace("repeat('" + f"{n % 10}" + "', 64)", f"'{n:064x}'"),
        )
    started = time.perf_counter()
    command.upgrade(_config(), REVISION)
    elapsed = time.perf_counter() - started
    print(f"PDI18_MIGRATION_SECONDS {elapsed:.3f}")
    assert _columns(empty_engine) - before == COLUMNS
    with empty_engine.connect() as connection:
        rows = connection.execute(
            text(
                f"SELECT count(*), count(authority_scope), count(proposal_id), "  # noqa: S608
                f"count(*) FILTER (WHERE evidence = '[]'::jsonb) FROM {SCHEMA}.{TABLE}"
            )
        ).one()
    assert tuple(rows) == (20, 0, 0, 20)
    command.downgrade(_config(), PARENT)
    assert _columns(empty_engine) == before


def test_a_downgrade_refuses_while_a_row_uses_a_new_column(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _scoped(scope="ARRAY['dewatering']"))
    with pytest.raises(DBAPIError, match="refusing to downgrade b7d41e9c2a58"):
        command.downgrade(_config(), PARENT)
    assert _columns(empty_engine) >= COLUMNS


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_scoped(scope="ARRAY['permits']"), "a_pdi_association_authority_scope_is_known"),
        (_scoped(scope="ARRAY[]::text[]"), "a_pdi_association_authority_scope_is_known"),
        (_scoped(scope="ARRAY[NULL]::text[]"), "a_pdi_association_authority_scope_is_known"),
        (
            _scoped(scope="ARRAY['mep']", klass="'unrelated'", authority="'none'"),
            "a_pdi_association_authority_scope_is_a_decision",
        ),
        (_scoped(note="'a note'"), "a_pdi_association_scope_note_is_bounded"),
        (
            _scoped(scope="ARRAY['mep']", note="E'bad\\nnote'"),
            "a_pdi_association_scope_note_is_bounded",
        ),
        (_scoped(proposal="'not-a-record'"), "a_pdi_association_proposal_link_is_a_decision"),
        (
            _scoped(proposal="'asc_' || repeat('e', 32)"),
            "a_pdi_association_accepts_a_proposal_of_its_project",
        ),
        (_scoped(evidence="'{}'"), "a_pdi_association_evidence_is_bounded"),
        (
            _scoped(evidence="'[" + ",".join(["{}"] * 17) + "]'"),
            "a_pdi_association_evidence_is_bounded",
        ),
        (_scoped(proposed="'{}'"), "a_pdi_association_proposed_is_a_proposal"),
    ],
    ids=[
        "unknown-area",
        "empty-scope",
        "null-area",
        "scope-on-unrelated",
        "note-without-scope",
        "note-control-character",
        "proposal-link-shape",
        "proposal-of-nothing",
        "evidence-not-array",
        "evidence-bound",
        "proposed-on-decision",
    ],
)
def test_the_checks_refuse_what_the_domain_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)
    # What the domain writes is accepted: a proposal, then a scoped decision accepting it.
    _proposal(empty_engine)
    _execute(
        empty_engine,
        _scoped(
            scope="ARRAY['site_environmental', 'dewatering']",
            note="'synthetic ruling'",
            proposal=PROPOSAL,
            evidence='\'[{"kind": "passage"}]\'',
        ),
    )

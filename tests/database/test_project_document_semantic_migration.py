"""`5d8b1f3a6c92` adds the WP-PDI-4 semantic index state and chunk kind, additively.

Drives the revision directly on an empty catalog: it adds exactly its one table
and admits exactly one more `embedding_chunks` source kind; a downgrade refuses
while any semantic state row or `project_document_passage` chunk exists, and
otherwise removes exactly that table and kind; the CHECKs refuse what the store
never writes. Synthetic.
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
REVISION: Final = "5d8b1f3a6c92"
PARENT: Final = "9c2e7a4d1b58"
TABLE: Final = "project_document_semantic_states"
_P: Final = "'prn_pdisemanticmig01', 'prj_pdisemanticmig01'"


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


def _kinds_validated(engine: Engine) -> bool:
    """The restated source-kind CHECK exists once and is validated (not left NOT VALID)."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT convalidated FROM pg_constraint "
                "WHERE conname = 'a_chunk_source_kind_is_known' "
                "AND conrelid = 'knowledge.embedding_chunks'::regclass"
            )
        ).all()
    return [tuple(row) for row in rows] == [(True,)]


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _chunk(kind: str = "project_document_passage") -> str:
    return (
        "INSERT INTO knowledge.embedding_chunks (principal_id, source_kind, source_id, "  # noqa: S608
        "source_version, chunk_no, model, dims, vector, text_digest, derived, project_id, "
        "chunking_version, created_at) VALUES ('prn_pdisemanticmig01', "
        f"'{kind}', 'prj_pdisemanticmig01:v_1:0', 'pdi_passage_v1', 0, 'm:test', 1, "
        "'\\x0000803f'::bytea, repeat('a', 64), false, 'prj_pdisemanticmig01', 'chunks_v1', now())"
    )


def _state(
    *,
    passes: str = "1",
    failures: str = "0",
    outcome: str = "'indexed'",
    ran_at: str = "now()",
    eligible: str = "3",
    indexed: str = "2",
    model: str = "'m:test'",
) -> str:
    return (
        f"INSERT INTO knowledge.{TABLE} (principal_id, project_id, enabled, enabled_at, "  # noqa: S608
        "passes, failures, last_pass_at, last_outcome, model, eligible_passages, "
        f"indexed_passages, updated_at) VALUES ({_P}, true, now(), {passes}, {failures}, "
        f"{ran_at}, {outcome}, {model}, {eligible}, {indexed}, now())"
    )


def test_the_revision_adds_its_table_and_kind_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    with pytest.raises(DBAPIError, match="a_chunk_source_kind_is_known"):
        _execute(empty_engine, _chunk())
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == {TABLE}
    assert _kinds_validated(empty_engine)
    _execute(empty_engine, _chunk("standup_item"))  # an existing kind is still admitted
    _execute(empty_engine, "DELETE FROM knowledge.embedding_chunks")
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before
    assert _kinds_validated(empty_engine)
    with pytest.raises(DBAPIError, match="a_chunk_source_kind_is_known"):
        _execute(empty_engine, _chunk())


@pytest.mark.parametrize("statement", [_state(), _chunk()], ids=["state", "chunk"])
def test_a_downgrade_refuses_while_semantic_index_state_exists(
    empty_engine: Engine, statement: str
) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, statement)
    with pytest.raises(DBAPIError, match="refusing to downgrade 5d8b1f3a6c92"):
        command.downgrade(_config(), PARENT)
    assert TABLE in _tables(empty_engine)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_state(failures="2"), "a_pdi_semantic_state_is_counted"),
        (_state(indexed="4"), "a_pdi_semantic_state_is_counted"),
        (_state(outcome="'Bad Outcome'"), "a_pdi_semantic_outcome_is_a_code"),
        (_state(ran_at="NULL"), "a_pdi_semantic_pass_says_when"),
        (_state(model="'bad model name'"), "a_pdi_semantic_model_is_a_name"),
    ],
    ids=["failures", "indexed", "outcome", "when", "model"],
)
def test_the_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)
    _execute(empty_engine, _state())

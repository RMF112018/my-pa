"""`b7e3c1a9d4f2` adds the WP-PDI-5 relation tables, additively.

Drives the revision directly on an empty catalog: it adds exactly its three
tables; a downgrade refuses while any relation, membership or state row exists
and otherwise removes exactly those tables; the CHECKs refuse what the store
never writes (a verified model hint, an unshaped endpoint, unbounded evidence).
Synthetic.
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
REVISION: Final = "b7e3c1a9d4f2"
PARENT: Final = "7a4c2e9b5d13"
TABLES: Final = {
    "project_document_relations",
    "project_document_family_members",
    "project_document_relation_states",
}
_P: Final = "'prn_pdirelationsmig01', 'prj_pdirelationsmig01'"
_REL: Final = "'rel_" + "a" * 32 + "'"
_FAM: Final = "'fam_" + "b" * 32 + "'"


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


def _relation(
    *,
    method: str = "'explicit_web_url'",
    status: str = "'verified'",
    target: str = "'document', 'd2', 'i2', 'e2', NULL, NULL",
    evidence: str = "'[]'",
) -> str:
    return (
        "INSERT INTO knowledge.project_document_relations (principal_id, project_id, "  # noqa: S608
        "relation_id, relation_type, method, rules_version, status, status_reason, confidence, "
        "source_kind, source_drive_id, source_item_id, source_version, source_record_id, "
        "source_sha256, target_kind, target_drive_id, target_item_id, target_version, "
        "target_record_id, target_sha256, family_id, content_basis, evidence, derived_at, "
        f"last_derived_at, status_since) VALUES ({_P}, {_REL}, 'references_document', "
        f"{method}, 'pdi-relations-v1', {status}, 'web_url_in_content', 0.9, 'document', 'd1', "
        f"'i1', 'e1', NULL, NULL, {target}, NULL, true, {evidence}::jsonb, now(), now(), now())"
    )


def _member(*, basis: str = "'content_identifier'", revision: str = "NULL, NULL") -> str:
    return (
        "INSERT INTO knowledge.project_document_family_members (principal_id, project_id, "  # noqa: S608
        "family_id, drive_id, item_id, source_etag, key_kind, key_value, rules_version, status, "
        "status_reason, basis, conflict, content_basis, revision, revision_basis, evidence, "
        f"derived_at, status_since) VALUES ({_P}, {_FAM}, 'd1', 'i1', 'e1', 'drawing_number', "
        f"'E101', 'pdi-relations-v1', 'candidate', 'content_identifier', {basis}, false, true, "
        f"{revision}, '[]'::jsonb, now(), now())"
    )


def _state(*, passes: str = "1", failures: str = "0", outcome: str = "'derived'") -> str:
    return (
        "INSERT INTO knowledge.project_document_relation_states (principal_id, project_id, "  # noqa: S608
        "passes, failures, last_pass_at, last_outcome, last_success_at, rules_version, "
        "input_digest, documents, native_records, relations, memberships, truncated, "
        f"duration_ms, updated_at) VALUES ({_P}, {passes}, {failures}, now(), {outcome}, now(), "
        f"'pdi-relations-v1', repeat('c', 64), 3, 1, 2, 1, false, 5, now())"
    )


def test_the_revision_adds_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    indexes = {
        index["name"]
        for table in TABLES
        for index in inspect(empty_engine).get_indexes(table, schema=SCHEMA)
    }
    assert indexes == {
        "project_document_relations_by_source",
        "project_document_relations_by_target",
        "project_document_relations_by_family",
        "project_document_family_members_by_item",
    }
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


@pytest.mark.parametrize(
    "statement", [_relation(), _member(), _state()], ids=["relation", "member", "state"]
)
def test_a_downgrade_refuses_while_relation_state_exists(
    empty_engine: Engine, statement: str
) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, statement)
    with pytest.raises(DBAPIError, match="refusing to downgrade b7e3c1a9d4f2"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_relation(method="'model_hint'"), "a_pdi_model_hint_is_never_verified"),
        (_relation(status="'approved'"), "a_pdi_relation_status_is_known"),
        (
            _relation(target="'constraint', 'd2', 'i2', 'e2', 'cst_x', NULL"),
            "a_pdi_relation_target_is_shaped",
        ),
        (
            _relation(target="'document', 'd2', 'i2', 'e2', NULL, 'not-a-digest'"),
            "a_pdi_relation_target_is_bounded",
        ),
        (
            _relation(evidence="'[" + ",".join(["{}"] * 9) + "]'"),
            "a_pdi_relation_evidence_is_bounded",
        ),
        (_member(basis="'title_only'"), "a_pdi_member_basis_is_known"),
        (_member(revision="'3', NULL"), "a_pdi_member_revision_is_bounded"),
        (_state(failures="2"), "a_pdi_relation_pass_is_counted"),
        (_state(outcome="'Bad Outcome'"), "a_pdi_relation_outcome_is_a_code"),
    ],
    ids=[
        "model-hint-verified",
        "status",
        "native-with-item",
        "digest",
        "evidence",
        "basis",
        "revision",
        "failures",
        "outcome",
    ],
)
def test_the_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)
    _execute(empty_engine, _relation(method="'model_hint'", status="'candidate'"))
    _execute(empty_engine, _member(revision="'3', 'name'"))
    _execute(empty_engine, _state())

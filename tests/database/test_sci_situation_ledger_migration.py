"""`7a4c2e9b5d13` adds the SCI-WP03 derived situation ledger, additively.

Drives the revision directly on an empty catalog: it adds exactly its three
tables and leaves an existing row alone; a downgrade refuses while any ledger
row exists and otherwise removes exactly those tables; the three tables refuse
UPDATE, DELETE and TRUNCATE; the CHECKs and keys refuse what the repository
never writes (a digest that is not its document's, a gap in the revision chain,
a second revision N, a reading on a non-live revision, a disposition of a
revision outside its review case). Synthetic.
"""

# ruff: noqa: S608 - synthetic literals into a disposable catalog, no input

from __future__ import annotations

import hashlib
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
REVISION: Final = "7a4c2e9b5d13"
PARENT: Final = "5d8b1f3a6c92"
TABLES: Final = frozenset(
    {"sci_situation_roots", "sci_situation_revisions", "sci_situation_dispositions"}
)

P: Final = "prn_scimigration01"
R: Final = "scir_scimigration01"
CASE: Final = "rvw_scimigration01"
CANONICAL: Final = '{"question_family":"outcome_risk","schema_version":1}'
DIGEST: Final = hashlib.sha256(b"sci-situation-identity-v1\n" + CANONICAL.encode()).hexdigest()
SHA: Final = "a" * 64
FENCE: Final = (
    '\'{"schema_version": 1, "tokens": [{"family": "record_event", "key": "k", '
    '"version": 1}]}\'::jsonb'
)
CONTENT: Final = "'{\"schema_version\": 1}'::jsonb"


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


def _execute(engine: Engine, *statements: str) -> None:
    with engine.begin() as connection:
        for statement in statements:
            # Driver SQL: the canonical JSON's `":1"` is not a bind parameter.
            connection.exec_driver_sql(statement)


def _root(*, digest: str = DIGEST, canonical: str = CANONICAL, root: str = R) -> str:
    return (
        f"INSERT INTO {SCHEMA}.sci_situation_roots (situation_root_id, principal_id, "
        "question_family, identity_digest, identity_canonical, created_by_pass_version) "
        f"VALUES ('{root}', '{P}', 'outcome_risk', '{digest}', '{canonical}', 'sci-pass:1')"
    )


def _revision(
    no: int = 1,
    *,
    predecessor: str = "NULL",
    action: str = "detected",
    fence: str = FENCE,
    content: str = CONTENT,
    state: str = "'open'",
    case: str = f"'{CASE}'",
    key: str | None = None,
    rid: str | None = None,
) -> str:
    live = action in ("detected", "revised", "split_from")
    return (
        f"INSERT INTO {SCHEMA}.sci_situation_revisions (revision_id, principal_id, "
        "situation_root_id, revision_no, predecessor_revision_no, action, business_state, "
        "input_fence_digest, input_fence, content_schema_version, content, computed_at, "
        "idempotency_key, request_digest, review_case_id) VALUES ("
        f"'{rid or f'scrv_scimigration{no:02d}'}', "
        f"'{P}', '{R}', {no}, {predecessor}, '{action}', {state}, "
        f"{f"'{SHA}'" if live else 'NULL'}, {fence if live else 'NULL'}, "
        f"{'1' if live else 'NULL'}, {content if live else 'NULL'}, now(), "
        f"'{key or f'key-{no}'}', '{SHA}', {case})"
    )


def _disposition(*, revision_no: int = 1, case: str = CASE) -> str:
    return (
        f"INSERT INTO {SCHEMA}.sci_situation_dispositions (disposition_id, principal_id, "
        "review_case_id, sequence, situation_root_id, revision_no, kind, disposition, "
        "expected_revision_no, authority_class, decision_channel, idempotency_key, "
        f"request_digest) VALUES ('scdp_scimigration01', '{P}', '{case}', 1, '{R}', "
        f"{revision_no}, 'review', 'accept_as_advisory', {revision_no}, 'local_operator', "
        f"'local_web', 'dkey-1', '{SHA}')"
    )


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    _execute(
        empty_engine,
        f"INSERT INTO {SCHEMA}.projects (project_id, principal_id, name, opened_at, "
        f"created_at, updated_at) VALUES ('prj_scimigration01', '{P}', 'Synthetic', now(), "
        "now(), now())",
    )
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    with empty_engine.connect() as connection:
        assert connection.execute(text(f"SELECT count(*) FROM {SCHEMA}.projects")).scalar() == 1
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before
    with empty_engine.connect() as connection:
        functions = connection.execute(
            text(
                "SELECT count(*) FROM pg_proc WHERE proname = 'sci_situation_ledger_is_append_only'"
            )
        ).scalar()
    assert functions == 0


@pytest.mark.parametrize(
    "rows",
    [
        (_root(),),
        (_root(), _revision()),
        (_root(), _revision(), _disposition()),
    ],
    ids=["root", "revision", "disposition"],
)
def test_a_downgrade_refuses_while_ledger_rows_exist(
    empty_engine: Engine, rows: tuple[str, ...]
) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, *rows)
    with pytest.raises(DBAPIError, match="refusing to downgrade 7a4c2e9b5d13"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


@pytest.mark.parametrize(
    "statement",
    [
        f"UPDATE {SCHEMA}.sci_situation_roots SET created_by_pass_version = 'sci-pass:2'",
        f"DELETE FROM {SCHEMA}.sci_situation_roots",
        f"TRUNCATE {SCHEMA}.sci_situation_roots CASCADE",
        f"UPDATE {SCHEMA}.sci_situation_revisions SET business_state = 'closed'",
        f"DELETE FROM {SCHEMA}.sci_situation_revisions",
        f"TRUNCATE {SCHEMA}.sci_situation_revisions CASCADE",
        f"UPDATE {SCHEMA}.sci_situation_dispositions SET reason = 'changed'",
        f"DELETE FROM {SCHEMA}.sci_situation_dispositions",
        f"TRUNCATE {SCHEMA}.sci_situation_dispositions",
    ],
    ids=[
        "root-update",
        "root-delete",
        "root-truncate",
        "revision-update",
        "revision-delete",
        "revision-truncate",
        "disposition-update",
        "disposition-delete",
        "disposition-truncate",
    ],
)
def test_the_ledger_is_append_only(empty_engine: Engine, statement: str) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _root(), _revision(), _disposition())
    with pytest.raises(DBAPIError, match=r"refuses (UPDATE|DELETE|TRUNCATE)") as raised:
        _execute(empty_engine, statement)
    assert getattr(raised.value.orig, "sqlstate", None) == "23001"  # restrict_violation


@pytest.mark.parametrize(
    ("statements", "constraint"),
    [
        ((_root(digest="b" * 64),), "a_sci_identity_is_its_canonical_document"),
        (
            (_root(canonical=CANONICAL.replace("outcome_risk", "conflict")),),
            "a_sci_identity_is_its_canonical_document",
        ),
        (
            (_root(), _revision(2, predecessor="1", action="revised", case="NULL")),
            "a_sci_revision_succeeds_a_recorded_predecessor",
        ),
        (
            (_root(), _revision(2, predecessor="NULL", action="revised", case="NULL")),
            "a_sci_revision_follows_its_predecessor",
        ),
        (
            (_root(), _revision(), _revision(key="key-x", case="NULL", rid="scrv_scimigrationdup")),
            "one_sci_revision_per_number",
        ),
        (
            (
                _root(),
                _revision(),
                _revision(2, predecessor="1", action="revised", case="NULL", key="key-1"),
            ),
            "one_sci_revision_per_idempotency_key",
        ),
        ((_root(), _revision(action="revised")), "only_an_opening_action_opens_a_sci_root"),
        (
            (
                _root(),
                _revision(),
                _revision(2, predecessor="1", action="invalidated", case="NULL"),
            ),
            "a_live_sci_revision_carries_its_reading",
        ),
        (
            (_root(), _revision(content="'{\"schema_version\": 2}'::jsonb")),
            "a_sci_revision_content_is_bounded",
        ),
        (
            (_root(), _revision(fence='\'{"schema_version": 1, "tokens": []}\'::jsonb')),
            "a_sci_input_fence_is_bounded",
        ),
        (
            (_root(), _revision(), _disposition(case="rvw_othercase0001")),
            "a_sci_disposition_disposes_a_revision_under_its_case",
        ),
    ],
    ids=[
        "digest",
        "family",
        "gap",
        "no-predecessor",
        "cas-backstop",
        "key",
        "opening",
        "reading",
        "content",
        "fence",
        "case",
    ],
)
def test_the_constraints_refuse_what_the_repository_never_writes(
    empty_engine: Engine, statements: tuple[str, ...], constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, *statements)

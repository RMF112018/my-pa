"""Communications WP-MS2: the status revision, `4c1d7e0b9a52` (D0 section 3, "Migration B").

`4c1d7e0b9a52` is additive on `dfbe616e7ccd` and creates
`communication_status_messages`, `communication_status_conversations` and
`communication_status_state`: each changes only its projection columns (never
its keys), refuses DELETE and refuses TRUNCATE. This module proves:

* **the graph** -- this revision is directly on `dfbe616e7ccd` on the one
  chain; no test here names the chain head;
* **the freeze** -- the revision imports nothing from the package it migrates
  and names every column, constraint and index `tables.py` declares; on a live
  server the catalog it builds equals the catalog `tables.py` builds;
* **offline SQL** for both directions, without a server;
* on disposable databases: the round trip; every foreign key composite with the
  Principal and restricting; every CHECK refusing its case alone; every trigger
  refusing its case alone; each downgrade refusal.

**Every guard case is isolated** (the `52a829ef718a` method): each refused case
is refused by its own named constraint or trigger and then -- inside a rolled
back transaction -- accepted once exactly that one constraint is dropped or
that one trigger disabled.

The file name routes every test here to migration-edge; the tests with no
`database` marker also run in FAST. Every value is synthetic.
"""

from __future__ import annotations

import ast
import io
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, ColumnElement, Engine, Table, delete, insert, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from tests.schema.status_override_additions import (
    OVERRIDE_COLUMNS,
    OVERRIDE_CONSTRAINTS,
    status_tables_before_overrides,
)

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import (
    COMMUNICATIONS_STATUS_TABLES,
    communication_messages,
    communication_status_conversations,
    communication_status_messages,
    communication_status_state,
    ingest_snapshots,
    ingest_sources,
)

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "4c1d7e0b9a52"
PREVIOUS: Final = "dfbe616e7ccd"
MIGRATION: Final = (
    ROOT / "migrations" / "versions" / "20261129_4c1d7e0b9a52_communication_status.py"
)

TABLES: Final = tuple(table.name for table in COMMUNICATIONS_STATUS_TABLES)
TRIGGERS: Final = frozenset(
    {f"{t}_change_only_their_projection" for t in TABLES} | {f"{t}_refuse_truncate" for t in TABLES}
)
FUNCTIONS: Final = frozenset(
    {f"{t}_change_only_their_projection" for t in TABLES}
    | {"communication_status_refuses_truncate"}
)
INDEXES: Final = frozenset(
    {
        "communication_status_messages_by_conversation",
        "communication_status_conversations_by_status",
    }
)

P: Final = "prn_mstatmig0001aaaa"
OTHER: Final = "prn_mstatmig0002bbbb"
WHEN: Final = datetime(2026, 11, 29, 12, tzinfo=UTC)
HEX: Final = "a" * 64
_WHITESPACE: Final = re.compile(r"\s+")

RESTRICT_VIOLATION: Final = "23001"
CHECK, FOREIGN = "23514", "23503"


def _config(buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=buffer)


def _offline(target: str, *, down: bool = False) -> str:
    buffer = io.StringIO()
    action = command.downgrade if down else command.upgrade
    action(_config(buffer), target, sql=True)
    return _WHITESPACE.sub(" ", buffer.getvalue())


def _source() -> str:
    return MIGRATION.read_text(encoding="utf-8")


# ---- the graph and the freeze -----------------------------------------------------


def test_the_revision_is_directly_on_the_signals_revision_on_the_one_chain() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    heads = script.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in script.walk_revisions("base", heads[0])}


def test_revision_imports_no_domain_or_persistence_modules() -> None:
    source = _source()
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert imported <= {"alembic", "__future__", "typing"}
    assert "my_pa" not in source
    assert "create_all" not in source


def test_the_declared_tables_are_exactly_the_revisions_three() -> None:
    created = re.findall(r"CREATE TABLE knowledge\.(\w+) \(", _source())
    assert (
        tuple(created)
        == TABLES
        == (
            "communication_status_messages",
            "communication_status_conversations",
            "communication_status_state",
        )
    )


@pytest.mark.parametrize("table", COMMUNICATIONS_STATUS_TABLES, ids=lambda t: t.name)
def test_the_frozen_ddl_names_every_declared_column_constraint_and_index(table: Table) -> None:
    source = _source()
    assert f"CREATE TABLE knowledge.{table.name} (" in source
    # WP-MS3's override columns and constraints are `e8c38d87a8c4`'s, not this revision's.
    for column in table.c:
        if column.name in OVERRIDE_COLUMNS:
            continue
        assert re.search(rf"\b{column.name}\b", source), column.name
    for constraint in table.constraints:
        if constraint.name is not None and str(constraint.name) not in OVERRIDE_CONSTRAINTS.get(
            table.name, frozenset()
        ):
            assert str(constraint.name) in source, constraint.name
    for index in table.indexes:
        assert f"CREATE INDEX {index.name}" in source


def test_every_new_name_fits_a_postgresql_identifier() -> None:
    names = (
        {str(c.name) for t in COMMUNICATIONS_STATUS_TABLES for c in t.constraints if c.name}
        | TRIGGERS
        | FUNCTIONS
        | INDEXES
    )
    assert max(len(name) for name in names) <= 63, sorted(n for n in names if len(n) > 63)


def test_the_frozen_literals() -> None:
    source = _WHITESPACE.sub(" ", _source().split('"""', 2)[2])
    assert "SET LOCAL lock_timeout = '10s'" in source
    assert "('mail_status_v1')" in source
    assert "('inferred', 'outlook', 'override', 'threaded')" in source
    assert "('derived', 'derived_unverified', 'unknown')" in source
    assert "cardinality(reasons) <= 12" in source
    assert "cardinality(evidence_message_ids) BETWEEN 1 AND 10" in source
    for absent in (
        "GRANT",
        "REVOKE",
        "active_override_event_id",
        "newer_activity_since_override",
        "subject",
        "search_text",
        "sender_address",
    ):
        assert absent not in source, absent


def test_the_offline_upgrade_emits_the_whole_revision() -> None:
    rendered = _offline(f"{PREVIOUS}:{REVISION}")
    for table in TABLES:
        assert f"CREATE TABLE knowledge.{table} (" in rendered
    for trigger in TRIGGERS:
        assert f"CREATE TRIGGER {trigger}" in rendered
    for function in FUNCTIONS:
        assert f"CREATE FUNCTION knowledge.{function}()" in rendered
    for index in INDEXES:
        assert f"CREATE INDEX {index}" in rendered
    assert f"SET version_num='{REVISION}'" in rendered


def test_the_offline_downgrade_refuses_first_and_unwinds_everything() -> None:
    rendered = _offline(f"{REVISION}:{PREVIOUS}", down=True)
    lock = rendered.index("LOCK TABLE knowledge.communication_status_messages")
    refusal = rendered.index("refusing to downgrade 4c1d7e0b9a52")
    assert lock < refusal
    for table in TABLES:
        assert f"EXISTS (SELECT 1 FROM knowledge.{table})" in rendered  # noqa: S608
    for trigger in TRIGGERS:
        assert rendered.index(f"DROP TRIGGER {trigger}") > refusal
    for function in FUNCTIONS:
        assert rendered.index(f"DROP FUNCTION knowledge.{function}()") > refusal
    for index in INDEXES:
        assert rendered.index(f"DROP INDEX knowledge.{index}") > refusal
    drops = [rendered.index(f"DROP TABLE knowledge.{table} RESTRICT") for table in TABLES]
    assert min(drops) > refusal
    assert drops == sorted(drops, reverse=True)
    assert f"SET version_num='{PREVIOUS}'" in rendered


# ---- disposable databases ------------------------------------------------------------


@pytest.fixture
def engine(cloned_database_url: str) -> Iterator[Engine]:
    """A current-head clone, downgraded to this revision (later revisions unwound, empty)."""
    built = create_database_engine(cloned_database_url)
    command.downgrade(_config(), REVISION)
    try:
        yield built
    finally:
        built.dispose()


_CATALOG_QUERIES: Final = {
    "columns": (
        "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
        "pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a "
        "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "WHERE n.nspname = 'knowledge' AND c.relname = ANY(:tables) AND a.attnum > 0 "
        "AND NOT a.attisdropped"
    ),
    "constraints": (
        "SELECT r.relname, c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
        "JOIN pg_class r ON r.oid = c.conrelid JOIN pg_namespace n ON n.oid = r.relnamespace "
        "WHERE n.nspname = 'knowledge' AND r.relname = ANY(:tables)"
    ),
    "indexes": (
        "SELECT tablename, indexname, indexdef FROM pg_indexes "
        "WHERE schemaname = 'knowledge' AND tablename = ANY(:tables)"
    ),
}


def _shape(engine: Engine) -> dict[str, set[tuple[Any, ...]]]:
    with engine.connect() as connection:
        return {
            key: {tuple(row) for row in connection.execute(text(sql), {"tables": list(TABLES)})}
            for key, sql in _CATALOG_QUERIES.items()
        }


def _catalog(engine: Engine) -> dict[str, set[str]]:
    queries = {
        "tables": "SELECT tablename FROM pg_tables WHERE schemaname = :schema",
        "triggers": (
            "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE NOT t.tgisinternal AND n.nspname = :schema"
        ),
        "functions": (
            "SELECT p.proname FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = :schema"
        ),
        "indexes": "SELECT indexname FROM pg_indexes WHERE schemaname = :schema",
    }
    with engine.connect() as connection:
        catalog = {
            key: set(connection.execute(text(sql), {"schema": SCHEMA}).scalars())
            for key, sql in queries.items()
        }
        catalog["version"] = set(
            connection.execute(text("SELECT version_num FROM alembic_version")).scalars()
        )
    return catalog


def _assert_present(engine: Engine) -> None:
    catalog = _catalog(engine)
    assert catalog["version"] == {REVISION}
    assert catalog["tables"] >= set(TABLES)
    assert catalog["triggers"] >= TRIGGERS
    assert catalog["functions"] >= FUNCTIONS
    assert catalog["indexes"] >= INDEXES


def _assert_absent(engine: Engine) -> None:
    catalog = _catalog(engine)
    assert catalog["version"] == {PREVIOUS}
    assert not catalog["tables"] & set(TABLES)
    assert not catalog["triggers"] & TRIGGERS
    assert not catalog["functions"] & FUNCTIONS
    assert not catalog["indexes"] & INDEXES


@pytest.mark.database
def test_the_revision_builds_exactly_the_catalog_tables_py_declares(engine: Engine) -> None:
    migrated = _shape(engine)
    command.downgrade(_config(), PREVIOUS)
    # `tables.py` without WP-MS3's override additions (`e8c38d87a8c4`).
    before = status_tables_before_overrides()
    metadata = before[0].metadata
    metadata.create_all(engine, tables=list(before))
    try:
        declared = _shape(engine)
    finally:
        metadata.drop_all(engine, tables=list(before))
    for key in _CATALOG_QUERIES:
        assert migrated[key] == declared[key], (
            key,
            sorted(migrated[key] - declared[key]),
            sorted(declared[key] - migrated[key]),
        )
    assert len(migrated["columns"]) == sum(len(t.c) for t in before)


@pytest.mark.database
def test_the_revision_round_trips(engine: Engine) -> None:
    _assert_present(engine)
    command.downgrade(_config(), PREVIOUS)
    _assert_absent(engine)
    command.upgrade(_config(), REVISION)
    _assert_present(engine)


@pytest.mark.database
def test_every_foreign_key_is_composite_with_the_principal_and_restricts(engine: Engine) -> None:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT r.relname, c.conname, c.confdeltype, "
                "(SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_attribute a "
                " WHERE a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)) "
                "FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE c.contype = 'f' AND n.nspname = 'knowledge' AND r.relname = ANY(:t)"
            ),
            {"t": list(TABLES)},
        ).all()
    assert {(r[0], r[1]) for r in rows} == {
        ("communication_status_messages", "a_message_status_names_a_message_of_its_principal"),
        (
            "communication_status_conversations",
            "a_conversation_status_names_a_latest_message_of_its_principal",
        ),
    }
    for _table, _name, deltype, columns in rows:
        assert deltype == "r"
        assert "principal_id" in columns and len(columns) == 2


# ---- the seed --------------------------------------------------------------------

SOURCE: Final = "isrc_mstatsrc0001"
SNAPSHOT: Final = "isnp_mstatsnp0001"
OTHER_SOURCE: Final = "isrc_mstatsrc0009"
OTHER_SNAPSHOT: Final = "isnp_mstatsnp0009"
MESSAGE: Final = "cmsg_mstatmsg0001"
MESSAGE_2: Final = "cmsg_mstatmsg0002"
OTHER_MESSAGE: Final = "cmsg_mstatmsg0009"


def _plant(connection: Connection) -> None:
    def put(table: Table, **row: object) -> None:
        connection.execute(insert(table).values(**row))

    for principal, source, snapshot, digest in (
        (P, SOURCE, SNAPSHOT, "b" * 64),
        (OTHER, OTHER_SOURCE, OTHER_SNAPSHOT, "c" * 64),
    ):
        put(
            ingest_sources,
            ingest_source_id=source,
            principal_id=principal,
            consumer="communications_evidence_v2",
            workspace_id="mcp",
            path_prefix="My PA/Daily Intelligence/communications/",
            file_pattern="*-comms.json",
            enabled=True,
            admitted_at=WHEN,
            admitted_by="operator_cli",
        )
        put(
            ingest_snapshots,
            snapshot_id=snapshot,
            principal_id=principal,
            ingest_source_id=source,
            file_sha256=digest,
            byte_count=10,
            observed_version_token="v1",  # noqa: S106 - a file version token
            first_seen_at=WHEN,
            status="ingested",
            rejection_code=None,
            parser_version="communications_evidence_v2_parser_v2",
        )
    for principal, message_id, snapshot in (
        (P, MESSAGE, SNAPSHOT),
        (P, MESSAGE_2, SNAPSHOT),
        (OTHER, OTHER_MESSAGE, OTHER_SNAPSHOT),
    ):
        put(
            communication_messages,
            message_id=message_id,
            principal_id=principal,
            mailbox_ref="mbx-synthetic",
            identity_kind="provider_returned",
            identity_value=f"<{message_id}@example.invalid>",
            conversation_id="conv-1",
            subject="Synthetic",
            sender_address="a@example.invalid",
            message_time=WHEN,
            message_time_basis="sent",
            has_attachments=False,
            body_state="present",
            body_sha256="d" * 64,
            body_utf8_bytes=100,
            content_type="text",
            search_text="Synthetic text",
            search_text_sha256="e" * 64,
            search_text_version="comms_search_text_v2",
            search_text_basis="body_content",
            search_text_flags=[],
            text_snapshot_id=snapshot,
            text_record_ordinal=0,
            first_snapshot_id=snapshot,
            latest_snapshot_id=snapshot,
        )


def _message_row(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "message_id": MESSAGE_2,
        "principal_id": P,
        "conversation_id": "conv-1",
        "rule_version": "mail_status_v1",
        "status": "waiting_on_me",
        "basis": "inferred",
        "reasons": ["owner_on_to", "no_response"],
        "evidence_message_ids": [MESSAGE_2],
        "automation_sensitive": True,
        "outlook_last_verb": 102,
        "outlook_last_verb_utc": WHEN,
        "outlook_flag_status": "flagged",
        "outlook_flag_start_utc": None,
        "outlook_flag_due_utc": WHEN,
        "outlook_flag_completed_utc": None,
        "self_fingerprint": HEX,
        "inputs_sha256": HEX,
        "computed_at": WHEN,
    }
    return {**row, **o}


def _conversation_row(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "principal_id": P,
        "conversation_id": "conv-2",
        "rule_version": "mail_status_v1",
        "status": "replied",
        "basis": "threaded",
        "reasons": ["threaded_in_reply_to"],
        "evidence_message_ids": [MESSAGE],
        "latest_message_id": MESSAGE,
        "latest_message_time": WHEN,
        "self_fingerprint": HEX,
        "inputs_sha256": HEX,
        "computed_at": WHEN,
    }
    return {**row, **o}


def _state_row(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "principal_id": OTHER,
        "rule_version": "mail_status_v1",
        "self_fingerprint": HEX,
        "self_state": "derived",
        "full_pass_rule_version": None,
        "updated_at": WHEN,
    }
    return {**row, **o}


@pytest.fixture
def seeded(engine: Engine) -> Engine:
    """The chain, plus one row in each table (on `MESSAGE`, `conv-1` and `P`)."""
    with engine.begin() as connection:
        _plant(connection)
        connection.execute(
            insert(communication_status_messages).values(**_message_row(message_id=MESSAGE))
        )
        connection.execute(
            insert(communication_status_conversations).values(
                **_conversation_row(conversation_id="conv-1")
            )
        )
        connection.execute(insert(communication_status_state).values(**_state_row(principal_id=P)))
    return engine


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


def _constraint(error: DBAPIError) -> str | None:
    diag = getattr(error.orig, "diag", None)
    return None if diag is None else diag.constraint_name


def _attempt(
    engine: Engine, statement: Callable[[Connection], Any], *, prelude: str | tuple[str, ...] = ""
) -> DBAPIError | None:
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            for line in (prelude,) if isinstance(prelude, str) else prelude:
                if line:
                    connection.execute(text(line))
            statement(connection)
        except DBAPIError as error:
            return error
        finally:
            transaction.rollback()
    return None


def _isolated(
    engine: Engine,
    statement: Callable[[Connection], Any],
    *,
    sqlstate: str,
    constraint: str | None,
    lift: str | tuple[str, ...],
) -> str | None:
    refused = _attempt(engine, statement)
    if refused is None:
        return "accepted, expected a refusal"
    if _sqlstate(refused) != sqlstate:
        return f"refused with {_sqlstate(refused)} ({_constraint(refused)}), expected {sqlstate}"
    if constraint is not None and _constraint(refused) != constraint:
        return f"refused by {_constraint(refused)}, expected {constraint}"
    lifted = _attempt(engine, statement, prelude=lift)
    if lifted is not None:
        return f"still refused once lifted: {_sqlstate(lifted)} ({_constraint(lifted)})"
    return None


MSG, CONV, STATE = TABLES
_ROWS: Final = {MSG: _message_row, CONV: _conversation_row, STATE: _state_row}
_TABLE: Final = {table.name: table for table in COMMUNICATIONS_STATUS_TABLES}
_FOREIGN_KEY: Final = {
    MSG: "a_message_status_names_a_message_of_its_principal",
    CONV: "a_conversation_status_names_a_latest_message_of_its_principal",
}

#: `(table, constraint, the row override it alone refuses)`.
_CHECK_CASES: Final = (
    (MSG, "message_id_is_an_opaque_identifier", {"message_id": "x"}),
    (MSG, "principal_id_is_an_opaque_identifier", {"principal_id": "x"}),
    (MSG, "a_message_status_conversation_id_is_bounded", {"conversation_id": ""}),
    (MSG, "a_message_status_rule_is_known", {"rule_version": "mail_status_v0"}),
    (MSG, "a_message_status_is_known", {"status": "snoozed", "automation_sensitive": False}),
    (MSG, "a_message_status_basis_is_known", {"basis": "guess"}),
    (MSG, "a_message_status_reason_is_known", {"reasons": ["owner_on_to", "vibes"]}),
    (MSG, "a_message_status_has_at_most_twelve_reasons", {"reasons": ["owner_on_to"] * 13}),
    (MSG, "a_message_status_has_bounded_evidence", {"evidence_message_ids": []}),
    (
        MSG,
        "only_a_waiting_message_status_is_automation_sensitive",
        {"status": "replied", "automation_sensitive": True},
    ),
    (
        MSG,
        "a_message_status_verb_time_has_its_verb",
        {"outlook_last_verb": None},
    ),
    (MSG, "a_message_status_flag_is_known", {"outlook_flag_status": "maybe"}),
    (MSG, "a_message_status_flag_time_has_its_flag", {"outlook_flag_status": None}),
    (MSG, "a_message_status_self_fingerprint_is_sha256", {"self_fingerprint": "A" * 64}),
    (MSG, "a_message_status_inputs_digest_is_sha256", {"inputs_sha256": "x"}),
    (CONV, "principal_id_is_an_opaque_identifier", {"principal_id": "x"}),
    (CONV, "latest_message_id_is_an_opaque_identifier", {"latest_message_id": "x"}),
    (CONV, "a_conversation_status_conversation_id_is_bounded", {"conversation_id": ""}),
    (CONV, "a_conversation_status_rule_is_known", {"rule_version": "x"}),
    (CONV, "a_conversation_status_is_known", {"status": "x"}),
    (CONV, "a_conversation_status_basis_is_known", {"basis": "x"}),
    (CONV, "a_conversation_status_reason_is_known", {"reasons": ["x"]}),
    (
        CONV,
        "a_conversation_status_has_at_most_twelve_reasons",
        {"reasons": ["threaded_in_reply_to"] * 13},
    ),
    (CONV, "a_conversation_status_has_bounded_evidence", {"evidence_message_ids": [MESSAGE] * 11}),
    (CONV, "a_conversation_status_self_fingerprint_is_sha256", {"self_fingerprint": "x"}),
    (CONV, "a_conversation_status_inputs_digest_is_sha256", {"inputs_sha256": "x"}),
    (STATE, "principal_id_is_an_opaque_identifier", {"principal_id": "x"}),
    (STATE, "a_status_state_rule_is_known", {"rule_version": "x"}),
    (STATE, "a_status_state_full_pass_rule_is_known", {"full_pass_rule_version": "x"}),
    (STATE, "a_status_state_self_state_is_known", {"self_state": "x"}),
    (STATE, "a_status_state_self_fingerprint_is_sha256", {"self_fingerprint": "x"}),
)


@pytest.mark.database
def test_every_check_refuses_its_case_alone(engine: Engine) -> None:
    with engine.begin() as connection:
        _plant(connection)
    failures: dict[str, str] = {}
    for table, constraint, override in _CHECK_CASES:

        def statement(connection: Connection, t: str = table, o: dict = override) -> None:
            connection.execute(insert(_TABLE[t]).values(**_ROWS[t](**o)))

        lift = [f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {constraint}"]
        if "opaque_identifier" in constraint and table in _FOREIGN_KEY:
            # A malformed id names no message either: the shape CHECK refuses it
            # first, and the foreign key is lifted beside it.
            lift.append(f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {_FOREIGN_KEY[table]}")
        failure = _isolated(
            engine, statement, sqlstate=CHECK, constraint=constraint, lift=tuple(lift)
        )
        if failure is not None:
            failures[f"{table}.{constraint}"] = failure
    assert not failures, failures
    declared = {
        (table.name, str(constraint.name))
        for table in COMMUNICATIONS_STATUS_TABLES
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
        and str(constraint.name) not in OVERRIDE_CONSTRAINTS.get(table.name, frozenset())
    }
    assert {(table, constraint) for table, constraint, _ in _CHECK_CASES} == declared


@pytest.mark.database
def test_every_foreign_key_refuses_a_message_of_another_principal(engine: Engine) -> None:
    with engine.begin() as connection:
        _plant(connection)
    cases = (
        (MSG, "a_message_status_names_a_message_of_its_principal", {"message_id": OTHER_MESSAGE}),
        (
            CONV,
            "a_conversation_status_names_a_latest_message_of_its_principal",
            {"latest_message_id": OTHER_MESSAGE},
        ),
    )
    for table, constraint, override in cases:

        def statement(connection: Connection, t: str = table, o: dict = override) -> None:
            connection.execute(insert(_TABLE[t]).values(**_ROWS[t](**o)))

        assert (
            _isolated(
                engine,
                statement,
                sqlstate=FOREIGN,
                constraint=constraint,
                lift=f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {constraint}",
            )
            is None
        )


_KEYS: Final = (
    (MSG, communication_status_messages.c.message_id == MESSAGE, {"message_id": MESSAGE_2}),
    (MSG, communication_status_messages.c.message_id == MESSAGE, {"principal_id": OTHER}),
    (MSG, communication_status_messages.c.message_id == MESSAGE, {"conversation_id": "conv-9"}),
    (
        CONV,
        communication_status_conversations.c.conversation_id == "conv-1",
        {"conversation_id": "conv-9"},
    ),
    (
        CONV,
        communication_status_conversations.c.conversation_id == "conv-1",
        {"principal_id": OTHER},
    ),
    (STATE, communication_status_state.c.principal_id == P, {"principal_id": OTHER}),
)


@pytest.mark.database
def test_a_key_change_is_refused_by_the_trigger_alone(seeded: Engine) -> None:
    for table, where, values in _KEYS:
        trigger = f"{table}_change_only_their_projection"

        def statement(
            connection: Connection, t: str = table, w: ColumnElement[bool] = where, v: dict = values
        ) -> None:
            connection.execute(update(_TABLE[t]).where(w).values(**v))

        failure = _isolated(
            seeded,
            statement,
            sqlstate=RESTRICT_VIOLATION,
            constraint=None,
            lift=(
                f"ALTER TABLE knowledge.{table} DISABLE TRIGGER {trigger}",
                *(
                    (f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {_FOREIGN_KEY[table]}",)
                    if table in _FOREIGN_KEY
                    else ()
                ),
            ),
        )
        assert failure is None, (table, values, failure)


@pytest.mark.database
def test_the_projection_columns_move(seeded: Engine) -> None:
    with seeded.begin() as connection:
        connection.execute(
            update(communication_status_messages)
            .where(communication_status_messages.c.message_id == MESSAGE)
            .values(
                status="replied",
                basis="outlook",
                reasons=["verb_reply"],
                automation_sensitive=False,
                outlook_flag_status=None,
                outlook_flag_due_utc=None,
                inputs_sha256="b" * 64,
                computed_at=WHEN,
            )
        )
        connection.execute(
            update(communication_status_conversations)
            .where(communication_status_conversations.c.conversation_id == "conv-1")
            .values(status="waiting_on_me", latest_message_id=MESSAGE_2, self_fingerprint="c" * 64)
        )
        connection.execute(
            update(communication_status_state)
            .where(communication_status_state.c.principal_id == P)
            .values(full_pass_rule_version="mail_status_v1", self_state="derived_unverified")  # noqa: S106
        )


@pytest.mark.database
@pytest.mark.parametrize("table", TABLES)
def test_delete_and_truncate_are_refused_by_their_triggers_alone(
    seeded: Engine, table: str
) -> None:
    guard = f"{table}_change_only_their_projection"
    failure = _isolated(
        seeded,
        lambda connection: connection.execute(delete(_TABLE[table])),
        sqlstate=RESTRICT_VIOLATION,
        constraint=None,
        lift=f"ALTER TABLE knowledge.{table} DISABLE TRIGGER {guard}",
    )
    assert failure is None, failure
    failure = _isolated(
        seeded,
        lambda connection: connection.execute(text(f"TRUNCATE knowledge.{table}")),
        sqlstate=RESTRICT_VIOLATION,
        constraint=None,
        lift=f"ALTER TABLE knowledge.{table} DISABLE TRIGGER {table}_refuse_truncate",
    )
    assert failure is None, failure


@pytest.mark.database
@pytest.mark.parametrize("table", TABLES)
def test_the_downgrade_refuses_while_any_table_holds_a_row(engine: Engine, table: str) -> None:
    with engine.begin() as connection:
        _plant(connection)
        connection.execute(insert(_TABLE[table]).values(**_ROWS[table]()))
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert _sqlstate(refused.value) == RESTRICT_VIOLATION
    _assert_present(engine)

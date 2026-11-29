"""Communications WP-MS1: the signals revision, `dfbe616e7ccd` (D0 section 3, "Migration A").

`dfbe616e7ccd` is additive on `106f6d1e620b` and creates
`communication_observation_signals` and `communication_signal_passes`, both
append-only and TRUNCATE-refusing. This module proves:

* **the graph** -- this revision is directly on `106f6d1e620b` on the one
  chain; no test here names the chain head;
* **the freeze** -- the revision imports nothing from the package it migrates
  and names every column and constraint `tables.py` declares; on a live server
  the catalog it builds equals the catalog `tables.py` builds;
* **offline SQL** for both directions, without a server;
* on disposable databases: the round trip; both foreign keys composite with
  the Principal and restricting; every CHECK refusing its case alone; every
  trigger refusing its case alone; the primary keys; each downgrade refusal.

**Every guard case is isolated** (the `52a829ef718a` suite's method): each
refused case is refused by its own named constraint (or trigger), and then --
inside a transaction that is rolled back -- the same statement is accepted
once exactly that one constraint is dropped or that one trigger disabled.

The file name routes every test here to migration-edge (`tests/db/fixtures.py`);
the tests with no `database` marker also run in FAST. Every value is synthetic.
"""

from __future__ import annotations

import ast
import io
import itertools
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, Table, delete, insert, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import (
    COMMUNICATIONS_SIGNAL_TABLES,
    METADATA,
    communication_mailbox_items,
    communication_messages,
    communication_observation_signals,
    communication_observations,
    communication_signal_passes,
    ingest_snapshots,
    ingest_sources,
)

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "dfbe616e7ccd"
PREVIOUS: Final = "106f6d1e620b"
MIGRATION: Final = (
    ROOT / "migrations" / "versions" / "20261129_dfbe616e7ccd_communication_signals.py"
)

TABLES: Final = tuple(table.name for table in COMMUNICATIONS_SIGNAL_TABLES)
TRIGGERS: Final = frozenset(
    {f"{t}_are_append_only" for t in TABLES} | {f"{t}_refuse_truncate" for t in TABLES}
)
FUNCTIONS: Final = frozenset(
    {"communication_signals_rows_are_append_only", "communication_signals_refuse_truncate"}
)

P: Final = "prn_msigmig0001aaaa"
OTHER: Final = "prn_msigmig0002bbbb"
WHEN: Final = datetime(2026, 11, 29, 12, tzinfo=UTC)
_WHITESPACE: Final = re.compile(r"\s+")
_COUNTER = itertools.count(1)

RESTRICT_VIOLATION: Final = "23001"
CHECK, UNIQUE, FOREIGN = "23514", "23505", "23503"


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


def test_the_revision_is_directly_on_the_project_report_revision_on_the_one_chain() -> None:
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


def test_the_declared_tables_are_exactly_the_revisions_two() -> None:
    created = re.findall(r"CREATE TABLE knowledge\.(\w+) \(", _source())
    assert (
        tuple(created)
        == TABLES
        == (
            "communication_observation_signals",
            "communication_signal_passes",
        )
    )


@pytest.mark.parametrize("table", COMMUNICATIONS_SIGNAL_TABLES, ids=lambda t: t.name)
def test_the_frozen_ddl_names_every_declared_column_and_constraint(table: Table) -> None:
    source = _source()
    assert f"CREATE TABLE knowledge.{table.name} (" in source
    for column in table.c:
        assert re.search(rf"\b{column.name}\b", source), column.name
    for constraint in table.constraints:
        if constraint.name is not None:
            assert str(constraint.name) in source, constraint.name
    assert not table.indexes


def test_every_new_name_fits_a_postgresql_identifier() -> None:
    names = (
        {str(c.name) for t in COMMUNICATIONS_SIGNAL_TABLES for c in t.constraints if c.name}
        | TRIGGERS
        | FUNCTIONS
    )
    assert max(len(name) for name in names) <= 63, sorted(n for n in names if len(n) > 63)


def test_the_frozen_literals() -> None:
    source = _WHITESPACE.sub(" ", _source().split('"""', 2)[2])
    assert "SET LOCAL lock_timeout = '10s'" in source
    assert "('comms_signals_v1')" in source
    assert "('complete', 'flagged', 'not_flagged')" in source
    assert "('absent', 'invalid', 'present', 'unrecognized')" in source
    assert "cardinality(reference_ids) BETWEEN 1 AND 100" in source
    assert "char_length(in_reply_to) BETWEEN 1 AND 998" in source
    assert "char_length(conversation_index_hex) BETWEEN 44 AND 4096" in source
    assert " length(" not in source and "(length(" not in source
    for absent in ("GRANT", "REVOKE", "capability_is_known", "purpose_is_known", "verb_name"):
        assert absent not in source, absent


def test_the_offline_upgrade_emits_the_whole_revision() -> None:
    rendered = _offline(f"{PREVIOUS}:{REVISION}")
    for table in TABLES:
        assert f"CREATE TABLE knowledge.{table} (" in rendered
    for trigger in TRIGGERS:
        assert f"CREATE TRIGGER {trigger}" in rendered
    for function in FUNCTIONS:
        assert f"CREATE FUNCTION knowledge.{function}()" in rendered
    assert f"SET version_num='{REVISION}'" in rendered


def test_the_offline_downgrade_refuses_first_and_unwinds_everything() -> None:
    rendered = _offline(f"{REVISION}:{PREVIOUS}", down=True)
    lock = rendered.index("LOCK TABLE knowledge.communication_observation_signals")
    refusal = rendered.index("refusing to downgrade dfbe616e7ccd")
    assert lock < refusal
    for table in TABLES:
        assert f"EXISTS (SELECT 1 FROM knowledge.{table})" in rendered  # noqa: S608
    for trigger in TRIGGERS:
        assert rendered.index(f"DROP TRIGGER {trigger}") > refusal
    for function in FUNCTIONS:
        assert rendered.index(f"DROP FUNCTION knowledge.{function}()") > refusal
    drops = [rendered.index(f"DROP TABLE knowledge.{table} RESTRICT") for table in TABLES]
    assert min(drops) > refusal
    assert drops == sorted(drops, reverse=True)  # child before parent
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


def _assert_absent(engine: Engine) -> None:
    catalog = _catalog(engine)
    assert catalog["version"] == {PREVIOUS}
    assert not catalog["tables"] & set(TABLES)
    assert not catalog["triggers"] & TRIGGERS
    assert not catalog["functions"] & FUNCTIONS


@pytest.mark.database
def test_the_revision_builds_exactly_the_catalog_tables_py_declares(engine: Engine) -> None:
    migrated = _shape(engine)
    command.downgrade(_config(), PREVIOUS)
    METADATA.create_all(engine, tables=list(COMMUNICATIONS_SIGNAL_TABLES))
    try:
        declared = _shape(engine)
    finally:
        METADATA.drop_all(engine, tables=list(COMMUNICATIONS_SIGNAL_TABLES))
    for key in _CATALOG_QUERIES:
        assert migrated[key] == declared[key], (
            key,
            sorted(migrated[key] - declared[key]),
            sorted(declared[key] - migrated[key]),
        )
    assert len(migrated["columns"]) == sum(len(t.c) for t in COMMUNICATIONS_SIGNAL_TABLES)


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
        (
            "communication_observation_signals",
            "a_communication_signal_names_an_observation_of_its_principal",
        ),
        (
            "communication_signal_passes",
            "a_communication_signal_pass_names_a_snapshot_of_its_principal",
        ),
    }
    for _table, _name, deltype, columns in rows:
        assert deltype == "r"
        assert "principal_id" in columns and len(columns) == 2


# ---- the seed --------------------------------------------------------------------


def _n() -> str:
    return f"{next(_COUNTER):08d}"


SOURCE: Final = "isrc_msigsrc0001"
SNAPSHOT: Final = "isnp_msigsnp0001"
SNAPSHOT_2: Final = "isnp_msigsnp0002"
OTHER_SOURCE: Final = "isrc_msigsrc0009"
OTHER_SNAPSHOT: Final = "isnp_msigsnp0009"
MESSAGE: Final = "cmsg_msigmsg0001"
ITEM: Final = "cmitm_msigitm0001"
OBSERVATION: Final = "cobs_msigobs0001"
OBSERVATION_2: Final = "cobs_msigobs0002"
OTHER_OBSERVATION: Final = "cobs_msigobs0009"


def _plant(connection: Connection) -> None:
    def put(table: Table, **row: object) -> None:
        connection.execute(insert(table).values(**row))

    for principal, source in ((P, SOURCE), (OTHER, OTHER_SOURCE)):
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
    for principal, source, snapshot, digest in (
        (P, SOURCE, SNAPSHOT, "a" * 64),
        (P, SOURCE, SNAPSHOT_2, "b" * 64),
        (OTHER, OTHER_SOURCE, OTHER_SNAPSHOT, "c" * 64),
    ):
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
    for principal, suffix, snapshot in ((P, "0001", SNAPSHOT), (OTHER, "0009", OTHER_SNAPSHOT)):
        put(
            communication_messages,
            message_id=f"cmsg_msigmsg{suffix}",
            principal_id=principal,
            mailbox_ref="mbx-synthetic",
            identity_kind="provider_returned",
            identity_value=f"<m{suffix}@example.invalid>",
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
        put(
            communication_mailbox_items,
            item_id=f"cmitm_msigitm{suffix}",
            principal_id=principal,
            message_id=f"cmsg_msigmsg{suffix}",
            mailbox_ref="mbx-synthetic",
            provider_id=f"AAMk-{suffix}",
            provider_id_format="mutable",
            first_snapshot_id=snapshot,
        )
    for principal, observation, item, snapshot, ordinal in (
        (P, OBSERVATION, ITEM, SNAPSHOT, 0),
        (P, OBSERVATION_2, ITEM, SNAPSHOT, 1),
        (OTHER, OTHER_OBSERVATION, "cmitm_msigitm0009", OTHER_SNAPSHOT, 0),
    ):
        put(
            communication_observations,
            observation_id=observation,
            principal_id=principal,
            item_id=item,
            snapshot_id=snapshot,
            record_ordinal=ordinal,
            classification="accepted",
            reasons=[],
            folder_role="inbox",
            lane_verification="verified",
            selected_field="received",
            selected_utc=WHEN,
            received_utc=WHEN,
            received_state="present",
            sent_utc=None,
            sent_state="absent",
            body_sha256="d" * 64,
            unique_body_sha256=None,
            participants={"from": ["a@example.invalid"]},
        )


def _signal(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "observation_id": OBSERVATION_2,
        "principal_id": P,
        "signals_version": "comms_signals_v1",
        "last_verb": 102,
        "last_verb_state": "present",
        "last_verb_utc": WHEN,
        "last_verb_time_state": "present",
        "item_modified_utc": WHEN,
        "item_modified_state": "present",
        "flag_status": "flagged",
        "flag_state": "present",
        "flag_start_utc": None,
        "flag_due_utc": WHEN,
        "flag_completed_utc": None,
        "conversation_index_hex": "0" * 54,
        "in_reply_to": "<parent@example.invalid>",
        "reference_ids": ["<parent@example.invalid>"],
        "supplementary": False,
        "recorded_at": WHEN,
    }
    return {**row, **o}


def _pass(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "principal_id": P,
        "snapshot_id": SNAPSHOT_2,
        "signals_version": "comms_signals_v1",
        "observations_with_signals": 0,
        "recorded_at": WHEN,
    }
    return {**row, **o}


@pytest.fixture
def seeded(engine: Engine) -> Engine:
    """The chain, plus one signal row (on `OBSERVATION`) and one pass (on `SNAPSHOT`)."""
    with engine.begin() as connection:
        _plant(connection)
        connection.execute(
            insert(communication_observation_signals).values(**_signal(observation_id=OBSERVATION))
        )
        connection.execute(
            insert(communication_signal_passes).values(**_pass(snapshot_id=SNAPSHOT))
        )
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


_TABLE: Final = {table.name: table for table in COMMUNICATIONS_SIGNAL_TABLES}
SIG, PAS = "communication_observation_signals", "communication_signal_passes"
_FOREIGN_KEY: Final = {
    SIG: "a_communication_signal_names_an_observation_of_its_principal",
    PAS: "a_communication_signal_pass_names_a_snapshot_of_its_principal",
}


def _inserting(table: str, row: dict[str, object]) -> Callable[[Connection], Any]:
    return lambda connection: connection.execute(insert(_TABLE[table]).values(**row))


def _check_cases() -> list[tuple[str, str, dict[str, object]]]:
    """`(table, constraint, row)`: each row violates exactly that one CHECK."""
    return [
        (SIG, "observation_id_is_an_opaque_identifier", _signal(observation_id="cobs_bad!")),
        (SIG, "principal_id_is_an_opaque_identifier", _signal(principal_id="prn_x")),
        (
            SIG,
            "a_communication_signal_version_is_known",
            _signal(signals_version="comms_signals_v2"),
        ),
        (
            SIG,
            "a_communication_signal_verb_state_is_known",
            _signal(last_verb_state="maybe", last_verb=None),
        ),
        (
            SIG,
            "a_communication_signal_verb_time_state_is_known",
            _signal(last_verb_time_state="maybe", last_verb_utc=None),
        ),
        (
            SIG,
            "a_communication_signal_modified_state_is_known",
            _signal(item_modified_state="maybe", item_modified_utc=None),
        ),
        (SIG, "a_communication_signal_flag_status_is_known", _signal(flag_status="notFlagged")),
        (
            SIG,
            "a_communication_signal_flag_state_is_known",
            _signal(flag_state="maybe", flag_status=None),
        ),
        # A value with a non-present state, and a present state with no value.
        (
            SIG,
            "a_communication_signal_verb_matches_its_state",
            _signal(last_verb_state="absent"),
        ),
        (SIG, "a_communication_signal_verb_matches_its_state", _signal(last_verb=None)),
        (
            SIG,
            "a_communication_signal_verb_time_matches_its_state",
            _signal(last_verb_time_state="invalid"),
        ),
        (
            SIG,
            "a_communication_signal_modified_time_matches_its_state",
            _signal(item_modified_utc=None),
        ),
        (SIG, "a_communication_signal_flag_matches_its_state", _signal(flag_state="unrecognized")),
        (SIG, "a_communication_signal_flag_matches_its_state", _signal(flag_status=None)),
        (
            SIG,
            "a_communication_signal_conversation_index_is_hex_blocks",
            _signal(conversation_index_hex="A" * 44),
        ),
        (
            SIG,
            "a_communication_signal_conversation_index_is_hex_blocks",
            _signal(conversation_index_hex="0" * 46),
        ),
        (
            SIG,
            "a_communication_signal_conversation_index_is_hex_blocks",
            _signal(conversation_index_hex="0" * 42),
        ),
        (
            SIG,
            "a_communication_signal_conversation_index_is_hex_blocks",
            _signal(conversation_index_hex="0" * 4104),
        ),
        (SIG, "a_communication_signal_in_reply_to_is_bounded", _signal(in_reply_to="")),
        (SIG, "a_communication_signal_in_reply_to_is_bounded", _signal(in_reply_to="x" * 999)),
        (SIG, "a_communication_signal_references_are_bounded", _signal(reference_ids=[])),
        (
            SIG,
            "a_communication_signal_references_are_bounded",
            _signal(reference_ids=[f"<r{n}@example.invalid>" for n in range(101)]),
        ),
        (PAS, "principal_id_is_an_opaque_identifier", _pass(principal_id="prn_x")),
        (PAS, "snapshot_id_is_an_opaque_identifier", _pass(snapshot_id="isnp_bad!")),
        (PAS, "a_communication_signal_pass_version_is_known", _pass(signals_version="v2")),
        (
            PAS,
            "a_communication_signal_pass_count_is_non_negative",
            _pass(observations_with_signals=-1),
        ),
    ]


@pytest.mark.database
def test_a_valid_signal_row_and_pass_are_accepted(seeded: Engine) -> None:
    assert _attempt(seeded, _inserting(SIG, _signal())) is None
    minimal = _signal(
        last_verb=None,
        last_verb_state="absent",
        last_verb_utc=None,
        last_verb_time_state="absent",
        item_modified_utc=None,
        item_modified_state="invalid",
        flag_status=None,
        flag_state="unrecognized",
        flag_due_utc=None,
        conversation_index_hex=None,
        in_reply_to=None,
        reference_ids=None,
    )
    assert _attempt(seeded, _inserting(SIG, minimal)) is None
    assert _attempt(seeded, _inserting(SIG, _signal(conversation_index_hex="0" * 4094))) is None
    assert _attempt(seeded, _inserting(PAS, _pass())) is None


@pytest.mark.database
def test_supplementary_defaults_to_false(seeded: Engine) -> None:
    row = _signal()
    del row["supplementary"]
    with seeded.connect() as connection, connection.begin() as transaction:
        connection.execute(insert(communication_observation_signals).values(**row))
        stored = connection.execute(
            communication_observation_signals.select().where(
                communication_observation_signals.c.observation_id == OBSERVATION_2
            )
        ).one()
        transaction.rollback()
    assert stored.supplementary is False


@pytest.mark.database
def test_every_check_refuses_its_case_alone(seeded: Engine) -> None:
    failures = []
    for table, constraint, row in _check_cases():
        # A malformed key also names no parent row: lifting its CHECK alone
        # would meet the foreign key, so that one is dropped with it.
        lift: tuple[str, ...] = (f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {constraint}",)
        if constraint.endswith("_is_an_opaque_identifier"):
            lift += (f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {_FOREIGN_KEY[table]}",)
        failure = _isolated(
            seeded, _inserting(table, row), sqlstate=CHECK, constraint=constraint, lift=lift
        )
        if failure:
            failures.append((constraint, failure))
    assert failures == [], "\n".join(map(str, failures))
    declared = {
        str(c.name)
        for t in COMMUNICATIONS_SIGNAL_TABLES
        for c in t.constraints
        if c.name and type(c).__name__ == "CheckConstraint"
    }
    assert {constraint for _t, constraint, _r in _check_cases()} == declared


@pytest.mark.database
def test_the_primary_keys_refuse_a_duplicate_alone(seeded: Engine) -> None:
    for table, row, constraint in (
        (SIG, _signal(observation_id=OBSERVATION), "communication_observation_signals_pkey"),
        (PAS, _pass(snapshot_id=SNAPSHOT), "communication_signal_passes_pkey"),
    ):
        failure = _isolated(
            seeded,
            _inserting(table, row),
            sqlstate=UNIQUE,
            constraint=constraint,
            lift=f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {constraint} CASCADE",
        )
        assert failure is None, (constraint, failure)


@pytest.mark.database
def test_every_foreign_key_refuses_a_crossing_alone(seeded: Engine) -> None:
    for table, row, constraint in (
        (
            SIG,
            _signal(observation_id=OTHER_OBSERVATION),
            "a_communication_signal_names_an_observation_of_its_principal",
        ),
        (
            SIG,
            _signal(observation_id="cobs_msigobs0404"),
            "a_communication_signal_names_an_observation_of_its_principal",
        ),
        (
            PAS,
            _pass(snapshot_id=OTHER_SNAPSHOT),
            "a_communication_signal_pass_names_a_snapshot_of_its_principal",
        ),
    ):
        failure = _isolated(
            seeded,
            _inserting(table, row),
            sqlstate=FOREIGN,
            constraint=constraint,
            lift=f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {constraint}",
        )
        assert failure is None, (constraint, failure)


@pytest.mark.database
def test_the_observation_cannot_be_deleted_under_its_signal_row(seeded: Engine) -> None:
    # The observation's own append-only trigger refuses first; with it disabled
    # the restricting foreign key still holds.
    failure = _attempt(
        seeded,
        lambda c: c.execute(
            delete(communication_observations).where(
                communication_observations.c.observation_id == OBSERVATION
            )
        ),
        prelude=(
            "ALTER TABLE knowledge.communication_observations "
            "DISABLE TRIGGER communication_observations_are_append_only"
        ),
    )
    assert failure is not None and _sqlstate(failure) == FOREIGN


@pytest.mark.database
@pytest.mark.parametrize("table", [SIG, PAS])
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_both_tables_are_append_only(seeded: Engine, table: str, operation: str) -> None:
    target = _TABLE[table]
    where = target.c.principal_id == P

    def statement(connection: Connection) -> object:
        if operation == "update":
            column = "supplementary" if table == SIG else "observations_with_signals"
            value: object = True if table == SIG else 7
            return connection.execute(update(target).where(where).values({column: value}))
        return connection.execute(delete(target).where(where))

    failure = _isolated(
        seeded,
        statement,
        sqlstate=RESTRICT_VIOLATION,
        constraint=None,
        lift=f"ALTER TABLE knowledge.{table} DISABLE TRIGGER {table}_are_append_only",
    )
    assert failure is None, failure


@pytest.mark.database
@pytest.mark.parametrize("table", [SIG, PAS])
def test_truncate_is_refused_by_its_own_trigger(seeded: Engine, table: str) -> None:
    failure = _isolated(
        seeded,
        lambda c: c.execute(text(f"TRUNCATE knowledge.{table}")),
        sqlstate=RESTRICT_VIOLATION,
        constraint=None,
        lift=f"ALTER TABLE knowledge.{table} DISABLE TRIGGER {table}_refuse_truncate",
    )
    assert failure is None, failure


@pytest.mark.database
@pytest.mark.parametrize("table", [SIG, PAS])
def test_a_downgrade_refuses_while_one_row_exists(engine: Engine, table: str) -> None:
    with engine.begin() as connection:
        _plant(connection)
        if table == SIG:
            connection.execute(insert(communication_observation_signals).values(**_signal()))
        else:
            connection.execute(insert(communication_signal_passes).values(**_pass()))
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert _sqlstate(refused.value) == RESTRICT_VIOLATION
    _assert_present(engine)


@pytest.mark.database
def test_a_downgrade_with_the_chain_but_no_signal_row_succeeds(engine: Engine) -> None:
    with engine.begin() as connection:
        _plant(connection)
    command.downgrade(_config(), PREVIOUS)
    _assert_absent(engine)
    command.upgrade(_config(), REVISION)
    _assert_present(engine)

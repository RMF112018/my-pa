"""Communications WP-MS3: the override revision, `e8c38d87a8c4` (D0 section 3, "Migration C").

`e8c38d87a8c4` is additive on `4c1d7e0b9a52`: it creates the append-only
`communication_status_override_events`, adds the override projection columns
to the two status tables, and restates
the audit capability (330) and purpose (75) sets. This module proves:

* **the graph** -- directly on `4c1d7e0b9a52` on the one chain; no test here
  names the chain head;
* **the freeze** -- the revision imports nothing from the package it migrates,
  names every column, constraint and index `tables.py` declares for what it
  adds, and its audit sets are exactly the domain's (less the native-source
  names, which never reach the audit vocabulary); on a live server the
  catalog it builds equals the catalog `tables.py` builds;
* **offline SQL** for both directions;
* on disposable databases: the round trip; every CHECK refusing its case
  alone; the compare-and-swap uniques (one successor per event, one head per
  target) and the same-target foreign key; the append-only triggers; each
  downgrade refusal.

**Every guard case is isolated** (the `52a829ef718a` method): each refused
case is refused by its own named constraint or trigger and then -- inside a
rolled back transaction -- accepted once exactly that one is dropped or
disabled. Every value is synthetic.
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
from sqlalchemy import CheckConstraint, Engine, Table, delete, insert, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from tests.schema.status_override_additions import OVERRIDE_COLUMNS, OVERRIDE_CONSTRAINTS

from my_pa.domain.identity.operation import Capability, NativeSourceCapability
from my_pa.domain.identity.purpose import Purpose
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import (
    COMMUNICATIONS_STATUS_OVERRIDE_TABLES,
    METADATA,
    audit_events,
    communication_messages,
    communication_status_conversations,
    communication_status_messages,
    communication_status_override_events,
    ingest_snapshots,
    ingest_sources,
)

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "e8c38d87a8c4"
PREVIOUS: Final = "4c1d7e0b9a52"
MIGRATION: Final = (
    ROOT / "migrations" / "versions" / "20261129_e8c38d87a8c4_communication_status_overrides.py"
)
EVENTS: Final = "communication_status_override_events"
GUARD: Final = "communication_status_override_events_are_append_only"
TRIGGERS: Final = frozenset({GUARD, "communication_status_override_events_refuse_truncate"})
INDEXES: Final = frozenset({"communication_status_override_events_one_head_per_target"})
NEW_CAPABILITIES: Final = frozenset(
    {"communications.status.set_override", "communications.status.clear_override"}
)
NEW_PURPOSE: Final = "communications_status_authoring"

P: Final = "prn_msovmig0001aaaa"
OTHER: Final = "prn_msovmig0002bbbb"
WHEN: Final = datetime(2026, 11, 29, 12, tzinfo=UTC)
HEX: Final = "a" * 64
MESSAGE: Final = "cmsg_msovmsg0001"
MESSAGE_2: Final = "cmsg_msovmsg0002"
OTHER_MESSAGE: Final = "cmsg_msovmsg0009"
HEAD: Final = "csov_msovhead0001"
_WHITESPACE: Final = re.compile(r"\s+")
RESTRICT_VIOLATION, CHECK, FOREIGN, UNIQUE = "23001", "23514", "23503", "23505"


def _config(buffer: io.StringIO | None = None) -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=buffer)


def _offline(target: str, *, down: bool = False) -> str:
    buffer = io.StringIO()
    action = command.downgrade if down else command.upgrade
    action(_config(buffer), target, sql=True)
    return _WHITESPACE.sub(" ", buffer.getvalue())


def _source() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _literal_names(name: str) -> set[str]:
    """The quoted names of one frozen `... IN (...)` literal of the revision."""
    tree = ast.parse(_source())
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        ):
            value = ast.literal_eval(node.value)  # type: ignore[arg-type]
            return set(re.findall(r"'([^']+)'", value))
    raise AssertionError(name)


# ---- the graph and the freeze -----------------------------------------------------


def test_the_revision_is_directly_on_the_status_revision_on_the_one_chain() -> None:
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


def test_the_frozen_ddl_names_every_declared_column_constraint_and_index() -> None:
    source = _source()
    events = communication_status_override_events
    assert f"CREATE TABLE knowledge.{EVENTS} (" in source
    for column in events.c:
        assert re.search(rf"\b{column.name}\b", source), column.name
    for constraint in events.constraints:
        if constraint.name is not None:
            assert str(constraint.name) in source, constraint.name
    for index in events.indexes:
        assert f"CREATE UNIQUE INDEX {index.name}" in source
    for column in OVERRIDE_COLUMNS:
        assert f"ADD COLUMN {column}" in source
    for names in OVERRIDE_CONSTRAINTS.values():
        for name in names:
            assert (
                name.replace("a_message_", "a_{prefix}_").replace("a_conversation_", "a_{prefix}_")
                in source
                or name in source
            ), name


def test_every_new_name_fits_a_postgresql_identifier() -> None:
    names = (
        {
            str(c.name)
            for t in COMMUNICATIONS_STATUS_OVERRIDE_TABLES
            for c in t.constraints
            if c.name
        }
        | {name for names in OVERRIDE_CONSTRAINTS.values() for name in names}
        | TRIGGERS
        | INDEXES
    )
    assert max(len(name) for name in names) <= 63


def test_the_audit_sets_are_the_previous_sets_plus_exactly_the_new_names() -> None:
    before = _literal_names("_CAPABILITIES_BEFORE_THIS_REVISION")
    after = _literal_names("_CAPABILITIES_AT_THIS_REVISION")
    assert len(before) == 328 and len(after) == 330
    assert after - before == NEW_CAPABILITIES and before <= after
    # Names a later revision admits (WP-CEREF's `constraint_external_refs.*`, WP-CSIG's
    # `constraint_signals.*`, PREPLOOP WP1's two Meeting record names) are in the enum
    # but, rightly, not in this revision's frozen set.
    later = (
        {
            c.value
            for c in Capability
            if c.value.startswith(("constraint_external_refs.", "constraint_signals."))
        }
        | {
            "meetings.transcript.attach",
            "meetings.record.read",
            # WP-LMR-2's semantic search, admitted by `21384d55cef8`.
            "knowledge.semantic_search",
            # WP-SUS-2's standup signals, admitted by `cbec1fa7014e`.
            "standup_signals.pack",
            "standup_signals.list",
            "standup_signals.review",
            # WP-ELR-2a's entity link read, admitted by `e9c043e18778`.
            "knowledge.entity_links.read",
        }
        | {
            # PREPLOOP WP2/WP3's four prep names, admitted by `9f3c7d2e5a18`, and
            # WP4's `prep.review*` names, admitted by `4b8e1d6c2f90`, and WP5/WP6's
            # gap, lesson and trend names, admitted by `5c1e7a9d3b42`.
            c.value
            for c in Capability
            if c.value.startswith("prep.")
        }
        # WP-RMNT-1's notebook transcription names, admitted by `e3b7a1c95d20`.
        | {c.value for c in Capability if c.value.startswith("notebooks.")}
        # WP-PDI-3's eight project-document reads, admitted by `f7c3a9d1e2b4`.
        | {c.value for c in Capability if c.value.startswith("project_documents.")}
        # WP-CITE's `records.cite`, admitted by `8775d17c3ec0`.
        | {"records.cite"}
        # BWFP's bulk publication names, admitted by `4e8d21b7c06f` and later.
        | {c.value for c in Capability if c.value.startswith("files.publication.")}
    )
    assert after == ({c.value for c in Capability} - later) | {
        c.value for c in NativeSourceCapability
    }
    purposes_before = _literal_names("_PURPOSES_BEFORE_THIS_REVISION")
    purposes_after = _literal_names("_PURPOSES_AT_THIS_REVISION")
    assert len(purposes_before) == 74 and len(purposes_after) == 75
    assert purposes_after - purposes_before == {NEW_PURPOSE}
    # PREPLOOP WP1's `meeting_record_read` is admitted by a later revision.
    # WP-LMR-2's `semantic_search_read` likewise.
    assert purposes_after == {p.value for p in Purpose} - {
        "meeting_record_read",
        "semantic_search_read",
        # WP-SUS-2's two standup signal purposes likewise.
        "standup_signals_read",
        "standup_signals_authoring",
        # PREPLOOP WP2/WP3's `meeting_prep_planning` likewise.
        "meeting_prep_planning",
        # PREPLOOP WP4's two review purposes likewise.
        "meeting_prep_review",
        "meeting_prep_review_authoring",
        # WP-PDI-3's `project_documents_read` likewise.
        "project_documents_read",
        # BWFP WP6's likewise.
        "file_publication_read",
        "file_publication_authoring",
    }


def test_the_frozen_literals() -> None:
    source = _WHITESPACE.sub(" ", _source().split('"""', 2)[2])
    assert "SET LOCAL lock_timeout = '10s'" in source
    assert (
        "status IN ('forwarded', 'forwarded_for_action', 'forwarded_for_reference', "
        "'no_action_needed', 'replied', 'waiting_on_me', 'waiting_on_others')"
    ) in source
    assert "'unknown'" not in source.split("_CAPABILITIES_BEFORE_THIS_REVISION")[0]
    assert "char_length(reason) BETWEEN 1 AND 500" in source
    assert "WHERE supersedes_event_id IS NULL" in source
    for absent in ("GRANT", "REVOKE", "subject", "search_text", "sender_address"):
        assert absent not in source, absent


def test_the_offline_upgrade_emits_the_whole_revision() -> None:
    rendered = _offline(f"{PREVIOUS}:{REVISION}")
    assert "SET LOCAL lock_timeout = '10s'" in rendered
    assert f"CREATE TABLE knowledge.{EVENTS} (" in rendered
    for index in INDEXES:
        assert index in rendered
    for trigger in TRIGGERS:
        assert f"CREATE TRIGGER {trigger}" in rendered
    assert rendered.count("ADD COLUMN active_override_event_id") == 2
    assert f"SET version_num='{REVISION}'" in rendered


def test_the_offline_downgrade_refuses_first_and_unwinds_in_reverse() -> None:
    rendered = _offline(f"{REVISION}:{PREVIOUS}", down=True)
    refusal = rendered.index("refusing to downgrade e8c38d87a8c4")
    assert rendered.index("LOCK TABLE knowledge.audit_events") < refusal
    for trigger in TRIGGERS:
        assert rendered.index(f"DROP TRIGGER {trigger}") > refusal
    columns = rendered.index("DROP COLUMN active_override_event_id")
    table = rendered.index(f"DROP TABLE knowledge.{EVENTS} RESTRICT")
    assert refusal < columns < table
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
        "pg_get_expr(d.adbin, d.adrelid), a.attgenerated FROM pg_attribute a "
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
_STATUS: Final = ("communication_status_messages", "communication_status_conversations")


def _shape(engine: Engine, tables: list[str]) -> dict[str, set[tuple[Any, ...]]]:
    with engine.connect() as connection:
        return {
            key: {tuple(row) for row in connection.execute(text(sql), {"tables": tables})}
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
        "indexes": "SELECT indexname FROM pg_indexes WHERE schemaname = :schema",
        "columns": (
            "SELECT c.relname || '.' || a.attname FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :schema AND a.attnum > 0 AND NOT a.attisdropped"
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


_ADDED_COLUMNS: Final = frozenset(f"{t}.{c}" for t in _STATUS for c in OVERRIDE_COLUMNS)


def _assert_present(engine: Engine) -> None:
    catalog = _catalog(engine)
    assert catalog["version"] == {REVISION}
    assert EVENTS in catalog["tables"]
    assert catalog["triggers"] >= TRIGGERS
    assert catalog["indexes"] >= INDEXES
    assert catalog["columns"] >= _ADDED_COLUMNS


def _assert_absent(engine: Engine) -> None:
    catalog = _catalog(engine)
    assert catalog["version"] == {PREVIOUS}
    assert EVENTS not in catalog["tables"]
    assert not catalog["triggers"] & TRIGGERS
    assert not catalog["indexes"] & INDEXES
    assert not catalog["columns"] & _ADDED_COLUMNS


@pytest.mark.database
def test_the_revision_builds_exactly_the_catalog_tables_py_declares(engine: Engine) -> None:
    tables = [EVENTS, *_STATUS]
    migrated = _shape(engine, tables)
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '10s'"))
        for table in reversed(_STATUS):
            connection.execute(text(f"DROP TABLE knowledge.{table} CASCADE"))
        connection.execute(text(f"DROP TABLE knowledge.{EVENTS} CASCADE"))
    declared_tables = [
        communication_status_override_events,
        communication_status_messages,
        communication_status_conversations,
    ]
    METADATA.create_all(engine, tables=declared_tables)
    declared = _shape(engine, tables)
    for key in _CATALOG_QUERIES:
        assert migrated[key] == declared[key], (
            key,
            sorted(migrated[key] - declared[key]),
            sorted(declared[key] - migrated[key]),
        )


@pytest.mark.database
def test_the_revision_round_trips(engine: Engine) -> None:
    _assert_present(engine)
    command.downgrade(_config(), PREVIOUS)
    _assert_absent(engine)
    command.upgrade(_config(), REVISION)
    _assert_present(engine)


# ---- the seed --------------------------------------------------------------------


def _plant(connection: Connection) -> None:
    def put(table: Table, **row: object) -> None:
        connection.execute(insert(table).values(**row))

    for principal, source, snapshot, digest in (
        (P, "isrc_msovsrc0001", "isnp_msovsnp0001", "b" * 64),
        (OTHER, "isrc_msovsrc0009", "isnp_msovsnp0009", "c" * 64),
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
        (P, MESSAGE, "isnp_msovsnp0001"),
        (P, MESSAGE_2, "isnp_msovsnp0001"),
        (OTHER, OTHER_MESSAGE, "isnp_msovsnp0009"),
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
    put(
        communication_status_override_events,
        **_event(event_id=HEAD, message_id=MESSAGE, idempotency_key="k-head"),
    )


def _event(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "event_id": "csov_msovevent0002",
        "principal_id": P,
        "target_kind": "message",
        "message_id": MESSAGE_2,
        "conversation_id": None,
        "action": "set",
        "status": "no_action_needed",
        "reason": "Handled by phone.",
        "idempotency_key": "k-2",
        "request_sha256": HEX,
        "supersedes_event_id": None,
        "correlation_id": "corr_msovcorr0001",
        "recorded_at": WHEN,
    }
    return {**row, **o}


def _successor(**o: object) -> dict[str, object]:
    return _event(**{"supersedes_event_id": HEAD, "message_id": MESSAGE, **o})


def _status_row(table: str, **o: object) -> dict[str, object]:
    common: dict[str, object] = {
        "principal_id": P,
        "conversation_id": "conv-1",
        "rule_version": "mail_status_v1",
        "status": "no_action_needed",
        "basis": "override",
        "reasons": [],
        "evidence_message_ids": [MESSAGE],
        "self_fingerprint": HEX,
        "inputs_sha256": HEX,
        "computed_at": WHEN,
        "active_override_event_id": HEAD,
        "active_override_recorded_at": WHEN,
        "newer_activity_since_override": True,
    }
    if table == "communication_status_messages":
        common |= {"message_id": MESSAGE, "automation_sensitive": False}
    else:
        common |= {"latest_message_id": MESSAGE, "latest_message_time": WHEN}
    return {**common, **o}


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
    before: tuple[str, ...] = (),
) -> str | None:
    refused = _attempt(engine, statement, prelude=before)
    if refused is None:
        return "accepted, expected a refusal"
    if _sqlstate(refused) != sqlstate:
        return f"refused with {_sqlstate(refused)} ({_constraint(refused)}), expected {sqlstate}"
    if constraint is not None and _constraint(refused) != constraint:
        return f"refused by {_constraint(refused)}, expected {constraint}"
    lifted = _attempt(
        engine, statement, prelude=(*before, *((lift,) if isinstance(lift, str) else lift))
    )
    if lifted is not None:
        return f"still refused once lifted: {_sqlstate(lifted)} ({_constraint(lifted)})"
    return None


@pytest.fixture
def seeded(engine: Engine) -> Engine:
    with engine.begin() as connection:
        _plant(connection)
    return engine


_TABLES: Final = {
    EVENTS: communication_status_override_events,
    "communication_status_messages": communication_status_messages,
    "communication_status_conversations": communication_status_conversations,
}
_EVENT_FOREIGN_KEYS: Final = (
    "an_override_names_a_message_of_its_principal",
    "an_override_supersedes_an_event_of_its_target",
)

#: `(table, constraint, the row it alone refuses, extra lifts)`.
_CHECK_CASES: Final = (
    (EVENTS, "event_id_is_an_opaque_identifier", _event(event_id="x"), ()),
    (
        EVENTS,
        "principal_id_is_an_opaque_identifier",
        _event(principal_id="x"),
        ("an_override_names_a_message_of_its_principal",),
    ),
    (
        EVENTS,
        "message_id_is_an_opaque_identifier",
        _event(message_id="x"),
        ("an_override_names_a_message_of_its_principal",),
    ),
    (
        EVENTS,
        "supersedes_event_id_is_an_opaque_identifier",
        _event(supersedes_event_id="x"),
        ("an_override_supersedes_an_event_of_its_target",),
    ),
    (EVENTS, "correlation_id_is_an_opaque_identifier", _event(correlation_id="x"), ()),
    (
        EVENTS,
        "an_override_target_kind_is_known",
        _event(target_kind="thread"),
        ("an_override_names_exactly_its_one_target",),
    ),
    (
        EVENTS,
        "an_override_names_exactly_its_one_target",
        _event(conversation_id="conv-1"),
        (),
    ),
    (
        EVENTS,
        "an_override_conversation_id_is_bounded",
        _event(target_kind="conversation", message_id=None, conversation_id=""),
        (),
    ),
    (
        EVENTS,
        "an_override_action_is_known",
        _event(action="toggle"),
        ("an_override_status_is_present_exactly_when_set", "an_override_clear_supersedes_an_event"),
    ),
    (EVENTS, "an_override_status_is_settable", _event(status="unknown"), ()),
    (
        EVENTS,
        "an_override_status_is_present_exactly_when_set",
        _event(status=None),
        (),
    ),
    (
        EVENTS,
        "an_override_clear_supersedes_an_event",
        _event(action="clear", status=None),
        (),
    ),
    (EVENTS, "an_override_reason_is_bounded", _event(reason=""), ()),
    (EVENTS, "an_override_idempotency_key_is_bounded", _event(idempotency_key="k" * 129), ()),
    (EVENTS, "an_override_request_digest_is_sha256", _event(request_sha256="x"), ()),
    (
        EVENTS,
        "an_override_never_supersedes_itself",
        _event(event_id="csov_msovself0001", supersedes_event_id="csov_msovself0001"),
        (),
    ),
    *(
        case
        for table, prefix in (
            ("communication_status_messages", "message"),
            ("communication_status_conversations", "conversation"),
        )
        for case in (
            (
                table,
                "active_override_event_id_is_an_opaque_identifier",
                _status_row(table, active_override_event_id="x"),
                (f"a_{prefix}_status_override_names_an_event_of_its_principal",),
            ),
            (
                table,
                f"a_{prefix}_status_override_time_has_its_event",
                _status_row(table, active_override_recorded_at=None),
                (),
            ),
            (
                table,
                f"a_{prefix}_status_override_basis_has_its_event",
                _status_row(table, basis="inferred"),
                (),
            ),
            (
                table,
                f"a_{prefix}_status_newer_activity_has_its_override",
                _status_row(
                    table,
                    basis="inferred",
                    active_override_event_id=None,
                    active_override_recorded_at=None,
                ),
                (),
            ),
        )
    ),
)


@pytest.mark.database
def test_every_check_refuses_its_case_alone(seeded: Engine) -> None:
    failures: dict[str, str] = {}
    for table, constraint, row, extra in _CHECK_CASES:

        def statement(connection: Connection, t: str = table, r: dict = row) -> None:
            connection.execute(insert(_TABLES[t]).values(**r))

        # `extra`: what the same row also breaks (a foreign key on a malformed id,
        # or a CHECK on the same columns), dropped in both attempts.
        failure = _isolated(
            seeded,
            statement,
            sqlstate=CHECK,
            constraint=constraint,
            lift=f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {constraint}",
            before=tuple(f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {n}" for n in extra),
        )
        if failure is not None:
            failures[f"{table}.{constraint}"] = failure
    assert not failures, failures
    declared = {
        (table.name, str(constraint.name))
        for table in COMMUNICATIONS_STATUS_OVERRIDE_TABLES
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    } | {(table, name) for table, names in OVERRIDE_CONSTRAINTS.items() for name in names}
    declared -= {
        (table, name)
        for table, names in OVERRIDE_CONSTRAINTS.items()
        for name in names
        if name.endswith("_names_an_event_of_its_principal")
    }
    assert {(table, constraint) for table, constraint, _, _ in _CHECK_CASES} == declared


@pytest.mark.database
def test_the_compare_and_swap_uniques_refuse_alone(seeded: Engine) -> None:
    """One successor per event; one head per target; one key per Principal."""
    with seeded.begin() as connection:
        connection.execute(insert(communication_status_override_events).values(**_successor()))
    cases = (
        # A second successor of the head (a lost compare-and-swap).
        (
            _successor(event_id="csov_msovevent0003", idempotency_key="k-3"),
            "an_override_event_has_one_successor",
            "ALTER TABLE knowledge.communication_status_override_events DROP CONSTRAINT "
            "an_override_event_has_one_successor",
        ),
        # A second chain head for the same target.
        (
            _event(event_id="csov_msovevent0004", message_id=MESSAGE, idempotency_key="k-4"),
            "communication_status_override_events_one_head_per_target",
            "DROP INDEX knowledge.communication_status_override_events_one_head_per_target",
        ),
        # The same key again.
        (
            _event(
                event_id="csov_msovevent0005",
                message_id=MESSAGE_2,
                idempotency_key="k-head",
            ),
            "an_override_idempotency_key_is_scoped",
            "ALTER TABLE knowledge.communication_status_override_events DROP CONSTRAINT "
            "an_override_idempotency_key_is_scoped",
        ),
    )
    for row, constraint, lift in cases:

        def statement(connection: Connection, r: dict = row) -> None:
            connection.execute(insert(communication_status_override_events).values(**r))

        assert (
            _isolated(seeded, statement, sqlstate=UNIQUE, constraint=constraint, lift=lift) is None
        ), constraint
    # A head for another target, and another Principal's, are their own chains.
    with seeded.begin() as connection:
        connection.execute(
            insert(communication_status_override_events).values(
                **_event(event_id="csov_msovevent0006", message_id=MESSAGE_2, idempotency_key="k-6")
            )
        )
        connection.execute(
            insert(communication_status_override_events).values(
                **_event(
                    event_id="csov_msovevent0007",
                    target_kind="conversation",
                    message_id=None,
                    conversation_id=MESSAGE,
                    idempotency_key="k-7",
                )
            )
        )


@pytest.mark.database
def test_the_foreign_keys_refuse_a_foreign_message_and_another_targets_event(
    seeded: Engine,
) -> None:
    cases = (
        (
            _event(message_id=OTHER_MESSAGE),
            "an_override_names_a_message_of_its_principal",
        ),
        (
            _successor(message_id=MESSAGE_2),
            "an_override_supersedes_an_event_of_its_target",
        ),
        (
            _successor(target_kind="conversation", message_id=None, conversation_id=MESSAGE),
            "an_override_supersedes_an_event_of_its_target",
        ),
    )
    for row, constraint in cases:

        def statement(connection: Connection, r: dict = row) -> None:
            connection.execute(insert(communication_status_override_events).values(**r))

        lift = f"ALTER TABLE knowledge.{EVENTS} DROP CONSTRAINT {constraint}"
        assert (
            _isolated(seeded, statement, sqlstate=FOREIGN, constraint=constraint, lift=lift) is None
        ), row
    for table, prefix in (
        ("communication_status_messages", "message"),
        ("communication_status_conversations", "conversation"),
    ):
        name = f"a_{prefix}_status_override_names_an_event_of_its_principal"

        def status(connection: Connection, t: str = table) -> None:
            connection.execute(
                insert(_TABLES[t]).values(
                    **_status_row(t, active_override_event_id="csov_msovabsent0001")
                )
            )

        assert (
            _isolated(
                seeded,
                status,
                sqlstate=FOREIGN,
                constraint=name,
                lift=f"ALTER TABLE knowledge.{table} DROP CONSTRAINT {name}",
            )
            is None
        ), table


@pytest.mark.database
def test_update_delete_and_truncate_are_refused_by_the_triggers_alone(seeded: Engine) -> None:
    events = communication_status_override_events
    for statement in (
        lambda connection: connection.execute(update(events).values(reason="changed")),
        lambda connection: connection.execute(delete(events)),
    ):
        assert (
            _isolated(
                seeded,
                statement,
                sqlstate=RESTRICT_VIOLATION,
                constraint=None,
                lift=f"ALTER TABLE knowledge.{EVENTS} DISABLE TRIGGER {GUARD}",
            )
            is None
        )
    assert (
        _isolated(
            seeded,
            lambda connection: connection.execute(text(f"TRUNCATE knowledge.{EVENTS}")),
            sqlstate=RESTRICT_VIOLATION,
            constraint=None,
            # The status tables' foreign keys onto the events would refuse first
            # (0A000); they are dropped in both attempts.
            before=(
                "ALTER TABLE knowledge.communication_status_messages DROP CONSTRAINT "
                "a_message_status_override_names_an_event_of_its_principal",
                "ALTER TABLE knowledge.communication_status_conversations DROP CONSTRAINT "
                "a_conversation_status_override_names_an_event_of_its_principal",
            ),
            lift=(
                f"ALTER TABLE knowledge.{EVENTS} DISABLE TRIGGER "
                "communication_status_override_events_refuse_truncate"
            ),
        )
        is None
    )


@pytest.mark.database
def test_the_status_rows_keep_working_without_an_override(seeded: Engine) -> None:
    """A WP-MS2 row (no override) is written as before: the new columns default."""
    with seeded.begin() as connection:
        connection.execute(
            insert(communication_status_messages).values(
                **{
                    k: v
                    for k, v in _status_row(
                        "communication_status_messages", basis="inferred", status="replied"
                    ).items()
                    if k not in OVERRIDE_COLUMNS
                }
            )
        )
        row = connection.execute(
            text(
                "SELECT active_override_event_id, newer_activity_since_override "
                "FROM knowledge.communication_status_messages"
            )
        ).one()
    assert tuple(row) == (None, False)


def _audit_row(**o: object) -> dict[str, object]:
    row: dict[str, object] = {
        "audit_id": "audit_msovaudit0001",
        "correlation_id": "corr_msovcorr0001",
        "principal_id": P,
        "capability": "communications.status.set_override",
        "purpose": NEW_PURPOSE,
        "outcome": "allowed",
        "policy_version": "policy-v1",
        "recorded_at": WHEN,
    }
    return {**row, **o}


@pytest.mark.database
@pytest.mark.parametrize("held", ["event", "status_row", "audit_capability", "audit_purpose"])
def test_the_downgrade_refuses_while_anything_names_an_override(engine: Engine, held: str) -> None:
    with engine.begin() as connection:
        _plant(connection)
        if held == "event":
            pass
        else:
            connection.execute(text(f"ALTER TABLE knowledge.{EVENTS} DISABLE TRIGGER {GUARD}"))
            connection.execute(delete(communication_status_override_events))
            connection.execute(text(f"ALTER TABLE knowledge.{EVENTS} ENABLE TRIGGER {GUARD}"))
        if held == "status_row":
            connection.execute(
                insert(communication_status_override_events).values(
                    **_event(event_id=HEAD, idempotency_key="k-head")
                )
            )
            connection.execute(
                insert(communication_status_messages).values(
                    **_status_row("communication_status_messages")
                )
            )
            connection.execute(text(f"ALTER TABLE knowledge.{EVENTS} DISABLE TRIGGER {GUARD}"))
            connection.execute(
                text(
                    "ALTER TABLE knowledge.communication_status_messages DROP CONSTRAINT "
                    "a_message_status_override_names_an_event_of_its_principal"
                )
            )
            connection.execute(delete(communication_status_override_events))
            connection.execute(text(f"ALTER TABLE knowledge.{EVENTS} ENABLE TRIGGER {GUARD}"))
        if held == "audit_capability":
            connection.execute(
                insert(audit_events).values(**_audit_row(purpose="communications_read"))
            )
        if held == "audit_purpose":
            connection.execute(
                insert(audit_events).values(**_audit_row(capability="communications.search"))
            )
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert _sqlstate(refused.value) == RESTRICT_VIOLATION
    assert "e8c38d87a8c4" in str(refused.value)

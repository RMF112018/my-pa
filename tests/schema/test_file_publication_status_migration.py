"""File publication status, revision `4e8d21b7c06f` (BWFP WP6).

On a disposable database: the two audit vocabularies and the new
table come and go together, the table equals its declaration, the vocabularies
equal the ones the code writes, and the downgrade refuses while an audit event
names what it would no longer admit.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from typing import Final

import pytest
from alembic import command
from sqlalchemy import Engine, MetaData, text
from sqlalchemy.exc import DBAPIError
from tests.schema.test_file_publications_migration import _CATALOG, ROOT, _config, _version

from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence import tables

REVISION: Final = "4e8d21b7c06f"
TABLE: Final = "file_publication_snapshots"
(MIGRATION,) = (ROOT / "migrations" / "versions").glob(f"*_{REVISION}_*.py")
_NAMESPACE: dict[str, object] = {}
exec(compile(MIGRATION.read_text(), str(MIGRATION), "exec"), _NAMESPACE)  # noqa: S102
#: Names later revisions admit: WP7's, and EIX-2's two enrichment reads.
LATER: Final = frozenset(
    {"files.publication.monitor", "project_documents.facts", "project_documents.document"}
)
PREVIOUS: Final = str(_NAMESPACE["down_revision"])
NEW: Final = {
    *(name.value for name in Capability if name.value.startswith("files.publication.")),
    *(name.value for name in Purpose if name.value.startswith("file_publication_")),
} - LATER


def test_the_revision_is_frozen_and_grants_nothing() -> None:
    source = MIGRATION.read_text()
    imported = {
        node.module if isinstance(node, ast.ImportFrom) else node.names[0].name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import | ast.ImportFrom)
    }
    assert imported == {"__future__", "typing", "alembic"}
    code = source.split('"""', 2)[2].upper()
    for statement in ("INSERT INTO", "DELETE FROM", "UPDATE KNOWLEDGE", "GRANT ", "REVOKE ",
                      "OWNER TO", "CREATE OR REPLACE"):  # fmt: skip
        assert statement not in code, statement
    assert "SET LOCAL LOCK_TIMEOUT = '10S'" in code
    assert set(re.findall(r"DROP TABLE KNOWLEDGE\.([A-Z_]+)", code)) == {TABLE.upper()}


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    built = create_database_engine(empty_database_url)
    try:
        yield built
    finally:
        built.dispose()


def _admitted(engine: Engine) -> dict[str, set[str]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'knowledge.audit_events'::regclass "
                "AND conname IN ('capability_is_known', 'purpose_is_known')"
            )
        )
        return {name: set(re.findall(r"'([^']+)'", said)) for name, said in rows}


def _definitions(engine: Engine, schema: str) -> dict[str, list[tuple[str, ...]]]:
    with engine.connect() as connection:
        return {
            part: sorted(
                tuple(str(value).replace(f"{schema}.", "") for value in row)
                for row in connection.execute(text(query), {"schema": schema, "table": TABLE})
            )
            for part, query in _CATALOG.items()
        }


def _there(engine: Engine) -> bool:
    return bool(_definitions(engine, "knowledge")["columns"])


def _audited(engine: Engine, capability: str, purpose: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.audit_events (audit_id, capability, purpose, "
                "principal_id, outcome, correlation_id, policy_version, scope_source_id_count, "
                "recorded_at) VALUES ('audit_filepublication1', :capability, :purpose, "
                "'prn_filepublicationmig', 'allowed', 'corr_filepublication1', 'policy-v1', 0, "
                "now())"
            ),
            {"capability": capability, "purpose": purpose},
        )


@pytest.mark.database
def test_the_vocabulary_and_the_table_come_and_go_together(engine: Engine) -> None:
    command.upgrade(_config(), PREVIOUS)
    before = _admitted(engine)
    assert not _there(engine)
    with pytest.raises(DBAPIError):  # a name the older database does not know
        _audited(engine, "files.publication.begin", "file_publication_authoring")

    command.upgrade(_config(), REVISION)
    after = _admitted(engine)
    assert _there(engine)
    assert {name for each in after for name in after[each] - before[each]} == NEW
    assert all(before[each] <= after[each] for each in before)
    assert after["capability_is_known"] >= {name.value for name in Capability} - LATER
    assert after["purpose_is_known"] >= {name.value for name in Purpose}

    command.downgrade(_config(), PREVIOUS)
    assert (_version(engine), _admitted(engine), _there(engine)) == (PREVIOUS, before, False)


@pytest.mark.database
@pytest.mark.parametrize(
    ("capability", "purpose"),
    [
        ("files.publication.begin", "file_publication_authoring"),
        ("files.publication.status", "file_publication_read"),
    ],
)
def test_the_downgrade_refuses_while_an_audit_event_names_one(
    engine: Engine, capability: str, purpose: str
) -> None:
    command.upgrade(_config(), REVISION)
    _audited(engine, capability, purpose)
    before = _admitted(engine)
    with pytest.raises(DBAPIError) as refused:
        command.downgrade(_config(), PREVIOUS)
    assert getattr(refused.value.orig, "sqlstate", None) == "23001"
    assert (_version(engine), _admitted(engine), _there(engine)) == (REVISION, before, True)


@pytest.mark.database
def test_the_table_equals_its_declaration(engine: Engine) -> None:
    command.upgrade(_config(), "head")
    scratch = MetaData(schema="declared")
    for name in ("file_publications", TABLE):
        tables.METADATA.tables[f"knowledge.{name}"].to_metadata(
            scratch,
            schema="declared",
            referred_schema_fn=lambda _table, _to, _constraint, _referred: "declared",
        )
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA declared"))
        scratch.create_all(connection)
    assert _definitions(engine, "knowledge") == _definitions(engine, "declared")

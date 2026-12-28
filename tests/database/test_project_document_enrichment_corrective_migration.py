"""`8b3d5f1e9c27` (EIX-1b): `summary_unavailable` and the jobs' telemetry.

Drives the revision directly on an empty catalog: it adds the eighth job status
and its scope CHECK and the `telemetry` object column (every existing row `{}`),
creates no table; a downgrade refuses while any job is (or was claimed from)
`summary_unavailable` and otherwise restores the seven statuses and drops the
column. Synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Final

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_project_document_enrichment_migration import (
    SCHEMA,
    _config,
    _execute,
    _job,
    _seed,
    _tables,
)
from tests.pins import ALEMBIC_HEAD

pytestmark = pytest.mark.database

REVISION: Final = "8b3d5f1e9c27"
PREVIOUS: Final = "3f2f8e7a54d9"

#: A job at rest with every part read and the summary refused twice.
_UNAVAILABLE: Final = _job(
    status="'summary_unavailable'",
    model="'done'",
    tier="'whole'",
    chars_read="100",
    chunks_done="2",
    scope="'Based on 100% of 4 passages; summary unavailable'",
    prompt="'pdi-enrich-prompt-v2'",
    name="'synthetic-judge:1b'",
)


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _columns(engine: Engine) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns("pdi_enrichment_jobs", SCHEMA)}


def _scalar(engine: Engine, statement: str) -> object:
    with engine.connect() as connection:
        return connection.execute(text(statement)).scalar_one()


def test_the_revision_is_on_its_parent_and_the_chain_has_one_head() -> None:
    scripts = ScriptDirectory.from_config(_config())
    script = scripts.get_revision(REVISION)
    assert script is not None and script.down_revision == PREVIOUS
    assert scripts.get_heads() == [ALEMBIC_HEAD]


def test_the_revision_adds_the_column_to_existing_rows_and_no_table(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PREVIOUS)
    _seed(empty_engine)
    _execute(empty_engine, _job())
    tables = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) == tables
    assert "telemetry" in _columns(empty_engine)
    assert _scalar(empty_engine, "SELECT telemetry::text FROM knowledge.pdi_enrichment_jobs") == (
        "{}"
    )
    # No default: every write names the column.
    default = _scalar(
        empty_engine,
        "SELECT column_default IS NULL FROM information_schema.columns WHERE table_schema = "
        "'knowledge' AND table_name = 'pdi_enrichment_jobs' AND column_name = 'telemetry'",
    )
    assert default is True


def _insert(engine: Engine, statement: str, telemetry: str = "'{}'") -> None:
    """A job insert at this revision (the column has no default)."""
    named = statement.replace("enriched_at) VALUES", "enriched_at, telemetry) VALUES", 1)
    _execute(engine, named[: named.rindex(")")] + f", {telemetry})")


def test_a_summary_unavailable_job_is_accepted_and_may_be_claimed(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _insert(empty_engine, _UNAVAILABLE, """'{"summary.unavailable": 1}'""")
    _execute(
        empty_engine,
        "UPDATE knowledge.pdi_enrichment_jobs SET status = 'claimed', claimed_from = "
        "'summary_unavailable', lease_until = now() + interval '1 hour'",
    )
    assert _scalar(empty_engine, "SELECT claimed_from FROM knowledge.pdi_enrichment_jobs") == (
        "summary_unavailable"
    )


@pytest.mark.parametrize(
    ("statement", "telemetry", "constraint"),
    [
        (
            _UNAVAILABLE.replace("'Based on 100% of 4 passages; summary unavailable'", "NULL"),
            "'{}'",
            "an_unavailable_pdi_summary_states_its_scope",
        ),
        (
            _UNAVAILABLE.replace("NULL, 'Based on 100%", "'A summary.', 'Based on 100%"),
            "'{}'",
            "an_unavailable_pdi_summary_states_its_scope",
        ),
        (
            _UNAVAILABLE.replace("'whole'", "NULL"),
            "'{}'",
            "an_unavailable_pdi_summary_states_its_scope",
        ),
        (_UNAVAILABLE, "'[]'", "a_pdi_enrichment_telemetry_is_an_object"),
        (_job(status="'unavailable'"), "'{}'", "a_pdi_enrichment_status_is_known"),
    ],
    ids=["without_scope", "with_summary_text", "without_tier", "telemetry_array", "bad_status"],
)
def test_the_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, telemetry: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    with pytest.raises(DBAPIError, match=constraint):
        _insert(empty_engine, statement, telemetry)


def test_an_unavailable_job_is_never_complete(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _insert(empty_engine, _UNAVAILABLE)
    with pytest.raises(DBAPIError, match="complete"):
        _execute(empty_engine, "UPDATE knowledge.pdi_enrichment_jobs SET complete = true")


def test_a_downgrade_refuses_while_a_job_is_summary_unavailable(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _insert(empty_engine, _UNAVAILABLE)
    with pytest.raises(DBAPIError, match="refusing to downgrade 8b3d5f1e9c27"):
        command.downgrade(_config(), PREVIOUS)
    assert "telemetry" in _columns(empty_engine)
    # Claimed from it: refused too.
    _execute(
        empty_engine,
        "UPDATE knowledge.pdi_enrichment_jobs SET status = 'claimed', claimed_from = "
        "'summary_unavailable', lease_until = now() + interval '1 hour'",
    )
    with pytest.raises(DBAPIError, match="refusing to downgrade 8b3d5f1e9c27"):
        command.downgrade(_config(), PREVIOUS)


def test_a_downgrade_restores_the_seven_statuses_and_drops_the_column(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    _seed(empty_engine)
    _insert(empty_engine, _job(), """'{"facts.admitted": 3}'""")
    command.downgrade(_config(), PREVIOUS)
    assert "telemetry" not in _columns(empty_engine)
    with pytest.raises(DBAPIError, match="a_pdi_enrichment_status_is_known"):
        _execute(
            empty_engine,
            "UPDATE knowledge.pdi_enrichment_jobs SET status = 'summary_unavailable', "
            "model_state = 'done', tier = 'whole', summary_scope = 'Based on 100%'",
        )
    command.upgrade(_config(), REVISION)
    assert _scalar(empty_engine, "SELECT telemetry::text FROM knowledge.pdi_enrichment_jobs") == (
        "{}"
    )

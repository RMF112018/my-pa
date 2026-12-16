"""`9c2e7a4d1b58` adds the WP-PDI-12 writer tables and pointer cause, additively.

Drives the revision directly on an empty catalog: it adds exactly its three
tables and admits exactly one file-version cause; a downgrade refuses while any
writer state, item or generation, or a preserved pointer preimage, exists, and
otherwise removes exactly those tables and that cause; the frozen CHECKs refuse
what the store never writes. `e3a91c6f2b47` (WP-PDI-19) then exempts an
abandoned (`refused`) generation record from the two linearity indexes, and
its downgrade refuses while one exists. Synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "9c2e7a4d1b58"
PARENT: Final = "2b90b55ba8a4"
CAUSE: Final = "project_documents.content_pointer"
TABLES: Final = frozenset(
    {
        "project_document_content_writer_states",
        "project_document_content_writer_items",
        "project_document_content_writer_generations",
    }
)
_P: Final = "'prn_pdiwritermig001', 'prj_pdiwritermig001'"
_SHA: Final = "'" + "a" * 64 + "'"
_CNT: Final = "'cnt_" + "b" * 64 + "'"
_IDX: Final = "'idx_" + "c" * 64 + "'"
_VKEY: Final = "'v_" + "d" * 64 + "'"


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


def _version(cause: str) -> str:
    return (
        "INSERT INTO knowledge.file_workspace_versions (version_id, owner_principal_id, "  # noqa: S608
        "workspace_id, path, version, size, sha256, cause, captured_at) VALUES "
        "('fwver_aaaa0001aaaa0001', 'prn_aaaa0001aaaa0001', 'mcp', "
        "'Synthetic/CONTENT/manifest.json', 'fv1_' || repeat('a', 64), 1, NULL, "
        f"'{cause}', now())"
    )


def _state(*, failures: str = "0", outcome: str = "NULL") -> str:
    return (
        "INSERT INTO knowledge.project_document_content_writer_states (principal_id, "  # noqa: S608
        "project_id, enabled, claimed_at, attempts, failures, last_outcome, updated_at) "
        f"VALUES ({_P}, true, now(), 1, {failures}, {outcome}, now())"
    )


def _item(
    *,
    status: str = "'built'",
    reason: str = "NULL",
    version_key: str = _VKEY,
    coverage: str = "'complete_for_profile'",
    profile: str = "'pdi-pdf-v1'",
) -> str:
    return (
        "INSERT INTO knowledge.project_document_content_writer_items (principal_id, "  # noqa: S608
        "project_id, build_key, library_side, drive_id, item_id, source_etag, sha256, "
        "extractor_id, extractor_version, status, reason, attempts, failures, version_key, "
        "verified_utc, metadata_sha256, object_bytes, passages, has_classification, coverage, "
        f"created_at, updated_at) VALUES ({_P}, {_SHA}, 'Team', 'b!d', 'i1', 'e1', {_SHA}, "
        f"'pdf', {profile}, {status}, {reason}, 1, 0, {version_key}, now(), {_SHA}, 10, 1, "
        f"false, {coverage}, now(), now())"
    )


def _generation(
    *,
    publication: str = _CNT,
    predecessor: str = "NULL",
    state: str = "'staged'",
    pointer: str = "NULL",
    rows: str = "1",
) -> str:
    return (
        "INSERT INTO knowledge.project_document_content_writer_generations (principal_id, "  # noqa: S608
        "project_id, publication_id, predecessor_publication_id, index_publication_id, state, "
        "ops, rows, objects, bytes, envelope_sha256, pointer_version, committed_at, "
        f"created_at, updated_at) VALUES ({_P}, {publication}, {predecessor}, {_IDX}, "
        f"{state}, '[{{}}]', {rows}, 1, 10, {_SHA}, {pointer}, "
        f"{'now()' if pointer != 'NULL' else 'NULL'}, now(), now())"
    )


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    with pytest.raises(DBAPIError, match="a_file_version_cause_is_known"):
        _execute(empty_engine, _version(CAUSE))
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before
    with pytest.raises(DBAPIError, match="a_file_version_cause_is_known"):
        _execute(empty_engine, _version(CAUSE))


@pytest.mark.parametrize(
    "statement",
    [_state(), _item(), _generation(), _version(CAUSE)],
    ids=["state", "item", "generation", "pointer_preimage"],
)
def test_a_downgrade_refuses_while_writer_state_exists(
    empty_engine: Engine, statement: str
) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, statement)
    with pytest.raises(DBAPIError, match="refusing to downgrade 9c2e7a4d1b58"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


def test_valid_rows_are_accepted_and_the_chain_is_linear(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _state())
    _execute(empty_engine, _item())
    _execute(empty_engine, _generation())
    second = "'cnt_" + "e" * 64 + "'"
    _execute(empty_engine, _generation(publication=second, predecessor=_CNT))
    with pytest.raises(DBAPIError, match="project_document_content_writer_generations_successor"):
        _execute(empty_engine, _generation(publication="'cnt_" + "f" * 64 + "'", predecessor=_CNT))
    with pytest.raises(DBAPIError, match="project_document_content_writer_generations_first"):
        _execute(empty_engine, _generation(publication="'cnt_" + "1" * 64 + "'"))


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_state(failures="2"), "a_pdi_content_writer_state_is_counted"),
        (_state(outcome="'Not A Code'"), "a_pdi_content_writer_codes_are_codes"),
        (_item(status="'done'"), "a_pdi_content_writer_item_status_is_known"),
        (_item(status="'failed'"), "a_failed_pdi_content_build_says_why"),
        (_item(version_key="NULL"), "a_built_pdi_content_object_is_recorded"),
        (_item(coverage="'complete'"), "a_built_pdi_content_object_is_recorded"),
        (_item(profile="'pdf'"), "a_pdi_content_writer_profile_is_versioned"),
        (_generation(state="'done'"), "a_pdi_content_writer_generation_state_is_known"),
        (
            _generation(state="'committed'"),
            "a_committed_pdi_content_generation_names_its_pointer",
        ),
        (
            _generation(state="'admitted'", pointer="'fv1_x'"),
            "an_admitted_pdi_content_generation_says_when",
        ),
        (_generation(rows="2"), "a_pdi_content_writer_generation_ops_are_a_list"),
        (
            _generation(publication="'idx_" + "b" * 64 + "'"),
            "a_pdi_content_writer_generation_is_content",
        ),
    ],
    ids=[
        "failures_over_attempts",
        "outcome_not_a_code",
        "unknown_item_status",
        "failure_without_reason",
        "built_without_key",
        "unknown_coverage",
        "profile_unversioned",
        "unknown_generation_state",
        "committed_without_pointer",
        "admitted_without_time",
        "rows_mismatch",
        "not_content",
    ],
)
def test_the_frozen_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement)


# --- WP-PDI-19 `e3a91c6f2b47`: an abandoned (`refused`) record leaves the chain linear ----

ABANDON_PARENT: Final = "b7d41e9c2a58"
#: Resolved as the child edge of its parent, so the head is not pinned as a literal here.
ABANDON: Final = next(
    rev.revision
    for rev in ScriptDirectory.from_config(_config()).walk_revisions()
    if rev.down_revision == ABANDON_PARENT and rev.revision.startswith("e3a91c6f")
)
_SECOND: Final = "'cnt_" + "e" * 64 + "'"
_THIRD: Final = "'cnt_" + "f" * 64 + "'"
_REFUSED: Final = "'refused'"


def test_a_refused_record_does_not_count_toward_linearity(empty_engine: Engine) -> None:
    command.upgrade(_config(), ABANDON)
    # A refused first generation, then the first generation written over the same (no) head.
    _execute(empty_engine, _generation(publication=_THIRD, state=_REFUSED))
    _execute(empty_engine, _generation())
    # A refused successor and the next generation over the same predecessor.
    _execute(empty_engine, _generation(publication=_SECOND, predecessor=_CNT, state=_REFUSED))
    fourth = "'cnt_" + "1" * 64 + "'"
    _execute(empty_engine, _generation(publication=fourth, predecessor=_CNT))
    # Two live successors (or two live first generations) are still refused.
    with pytest.raises(DBAPIError, match="project_document_content_writer_generations_successor"):
        _execute(empty_engine, _generation(publication="'cnt_" + "2" * 64 + "'", predecessor=_CNT))
    with pytest.raises(DBAPIError, match="project_document_content_writer_generations_first"):
        _execute(empty_engine, _generation(publication="'cnt_" + "3" * 64 + "'"))


def test_the_abandon_revision_downgrade_refuses_while_a_refused_record_exists(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), ABANDON)
    _execute(empty_engine, _generation(state=_REFUSED))
    with pytest.raises(DBAPIError, match="refusing to downgrade e3a91c6f2b47"):
        command.downgrade(_config(), ABANDON_PARENT)
    _execute(
        empty_engine,
        "DELETE FROM knowledge.project_document_content_writer_generations",
    )
    command.downgrade(_config(), ABANDON_PARENT)
    # Restored: the stricter indexes of 9c2e7a4d1b58 count every record again.
    _execute(empty_engine, _generation(publication=_THIRD, state=_REFUSED))
    with pytest.raises(DBAPIError, match="project_document_content_writer_generations_first"):
        _execute(empty_engine, _generation())

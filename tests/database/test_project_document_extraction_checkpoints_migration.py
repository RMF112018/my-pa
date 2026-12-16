"""The WP-PDI-20 revision adds the extraction checkpoint table, additively.

Drives the revision directly on an empty catalog: it adds exactly its one table;
a downgrade refuses while a checkpoint exists and otherwise removes exactly that
table; the frozen CHECKs refuse what the store never writes, and a checkpoint
must belong to an extraction job. The revision is resolved as the child edge of
its parent (WP-PDI-19's), so the head is never pinned as a literal here.
Synthetic.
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
PARENT: Final = "e3a91c6f2b47"
TABLE: Final = "project_document_extraction_checkpoints"
PRINCIPAL: Final = "prn_pdicheckpoint001"
PROJECT: Final = "prj_pdicheckpoint001"
SHA: Final = "c" * 64
VERSION: Final = "fv1_" + "d" * 64


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


#: The WP-PDI-20 revision: the one child of WP-PDI-19's that creates the table.
CHECKPOINTS: Final = next(
    rev.revision
    for rev in ScriptDirectory.from_config(_config()).walk_revisions()
    if rev.down_revision == PARENT and "checkpoint" in (rev.doc or "")
)


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names(schema=SCHEMA))


def _execute(engine: Engine, statement: str, **values: object) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), values)


def _job(engine: Engine) -> None:
    _execute(
        engine,
        "INSERT INTO knowledge.projects (project_id, principal_id, name, state, participants, "
        "opened_at, created_at, updated_at) VALUES (:j, :p, 'Synthetic', 'active', '[]', now(), "
        "now(), now())",
        j=PROJECT,
        p=PRINCIPAL,
    )
    _execute(
        engine,
        "INSERT INTO knowledge.project_document_registrations (principal_id, project_id, "
        "project_number, folder_code, workspace_id, project_root, registry_path, "
        "registry_revision, registry_sha256, registry_version, registered_at, updated_at) VALUES "
        "(:p, :j, 'T000001', 'TST', 'mcp', 'Synthetic/Root', 'Synthetic/Root/registry.json', "
        "'1.0.0', :sha, :version, now(), now())",
        p=PRINCIPAL,
        j=PROJECT,
        sha="0" * 64,
        version="fv1_" + "0" * 64,
    )
    _execute(
        engine,
        "INSERT INTO knowledge.project_document_extraction_jobs (principal_id, project_id, "
        "sha256, extractor_id, extractor_version, size, status, attempts, failures, pages, "
        "ocr_pages, passages, chars, truncated, gaps, created_at, updated_at) VALUES (:p, :j, "
        ":s, 'pdf', 'pdi-pdf-v1', 10, 'eligible', 0, 0, 0, 0, 0, 0, false, '[]', now(), now())",
        p=PRINCIPAL,
        j=PROJECT,
        s=SHA,
    )


def _checkpoint(
    *,
    first: int = 1,
    last: int = 2,
    total: int = 5,
    inspected: int = 2,
    extractor: str = "pdf",
    profile: str = "cp1-0123456789abcdef",
    version: str = VERSION,
) -> str:
    return (
        f"INSERT INTO knowledge.{TABLE} (principal_id, project_id, sha256, extractor_id, "  # noqa: S608
        "extractor_version, first_page, last_page, total_pages, source_drive_id, source_path, "
        "source_version, profile, units, inspected, ocr_pages, gaps, truncated, created_at) "
        f"VALUES ('{PRINCIPAL}', '{PROJECT}', '{SHA}', '{extractor}', 'pdi-pdf-v1', {first}, "
        f"{last}, {total}, 'drv_synthetic', 'A/scan.pdf', '{version}', '{profile}', "
        f'\'[["page 1", "SYNTHETIC", "ocr_tesseract", 90.0]]\', {inspected}, 1, \'[]\', false, '
        "now())"
    )


def test_the_revision_is_the_child_of_wp_pdi_19() -> None:
    script = ScriptDirectory.from_config(_config())
    revision = script.get_revision(CHECKPOINTS)
    assert revision.down_revision == PARENT


def test_the_revision_adds_exactly_its_table_and_a_downgrade_removes_it(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), CHECKPOINTS)
    assert _tables(empty_engine) - before == {TABLE}
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_the_downgrade_refuses_while_a_checkpoint_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), CHECKPOINTS)
    _job(empty_engine)
    _execute(empty_engine, _checkpoint())
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)
    assert TABLE in _tables(empty_engine)
    _execute(empty_engine, f"DELETE FROM knowledge.{TABLE}")  # noqa: S608
    command.downgrade(_config(), PARENT)
    assert TABLE not in _tables(empty_engine)


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"first": 0}, "range_is_ordered"),
        ({"first": 3, "last": 2}, "range_is_ordered"),
        ({"last": 6}, "range_is_ordered"),
        ({"inspected": 3}, "range_is_ordered"),
        ({"extractor": "docx"}, "is_paged"),
        ({"profile": "not-a-digest"}, "profile_is_versioned"),
        ({"version": "v1"}, "source_is_bounded"),
    ],
)
def test_the_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, overrides: dict[str, object], constraint: str
) -> None:
    command.upgrade(_config(), CHECKPOINTS)
    _job(empty_engine)
    _execute(empty_engine, _checkpoint())
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, _checkpoint(**overrides))  # type: ignore[arg-type]


def test_a_checkpoint_belongs_to_an_extraction_job(empty_engine: Engine) -> None:
    command.upgrade(_config(), CHECKPOINTS)
    with pytest.raises(DBAPIError, match="belongs_to_a_job"):
        _execute(empty_engine, _checkpoint())

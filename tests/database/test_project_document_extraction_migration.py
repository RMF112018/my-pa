"""`6a1d0c3e9b47` adds the WP-PDI-10 extraction tables, additively (PDI-PLAT-21).

Drives the revision directly on an empty catalog: it adds exactly its three
tables; a downgrade refuses while a job exists and otherwise removes exactly
those tables; the frozen CHECKs refuse what the store never writes. Synthetic.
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
REVISION: Final = "6a1d0c3e9b47"
PARENT: Final = "2f7152aa90da"
PRINCIPAL: Final = "prn_pdiextractmig001"
PROJECT: Final = "prj_pdiextractmig001"
SHA: Final = "a" * 64
TABLES: Final = frozenset(
    {
        "project_document_extraction_jobs",
        "project_document_extraction_attempts",
        "project_document_extraction_passages",
    }
)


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


def _execute(engine: Engine, statement: str, **values: object) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement), values)


_JOB: Final = (
    "INSERT INTO knowledge.project_document_extraction_jobs (principal_id, project_id, sha256, "
    "extractor_id, extractor_version, size, status, attempts, failures, lease_until, coverage, "
    "pages, ocr_pages, passages, chars, truncated, gaps, created_at, updated_at, staged_at) "
    "VALUES (:p, :j, :s, {extractor}, {version}, 10, {status}, 0, 0, {lease}, {coverage}, 0, 0, "
    "0, 0, false, '[]', now(), now(), {staged})"
)


def _job(
    *,
    extractor: str = "'pdf'",
    version: str = "'pdi-pdf-v1'",
    status: str = "'eligible'",
    coverage: str = "NULL",
    lease: str = "NULL",
    staged: str = "NULL",
) -> str:
    return _JOB.format(
        extractor=extractor,
        version=version,
        status=status,
        coverage=coverage,
        lease=lease,
        staged=staged,
    )


def _registration(engine: Engine) -> None:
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


def test_the_revision_adds_exactly_its_tables_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _tables(empty_engine)
    command.upgrade(_config(), REVISION)
    assert _tables(empty_engine) - before == TABLES
    command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) == before


def test_a_downgrade_refuses_while_a_job_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _registration(empty_engine)
    _execute(empty_engine, _job(), p=PRINCIPAL, j=PROJECT, s=SHA)
    with pytest.raises(DBAPIError, match="refusing to downgrade 6a1d0c3e9b47"):
        command.downgrade(_config(), PARENT)
    assert _tables(empty_engine) >= TABLES


_PASSAGE: Final = (
    "INSERT INTO knowledge.project_document_extraction_passages (principal_id, project_id, "
    "sha256, extractor_id, extractor_version, ordinal, locator, text, char_count, char_start, "
    "extraction_method, coverage, truncated, ocr_confidence) VALUES (:p, :j, :s, 'pdf', "
    "'pdi-pdf-v1', 1, {locator}, {text}, {count}, 0, 'pdf_text_layer', 'complete_for_profile', "
    "false, {confidence})"
)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (_job(status="'done'"), "a_pdi_extraction_job_status_is_known"),
        (_job(extractor="'docm'"), "a_pdi_extraction_job_extractor_is_known"),
        (_job(version="'pdf-v1'"), "a_pdi_extraction_job_profile_is_versioned"),
        (_job(status="'queued'"), "a_leased_pdi_extraction_job_has_a_lease"),
        (_job(status="'staged'"), "a_staged_pdi_extraction_job_carries_its_coverage"),
        (_job(status="'staged'", coverage="'complete'"), "a_pdi_extraction_job_coverage_is_known"),
        (
            _PASSAGE.format(locator="''", text="'x'", count=1, confidence="NULL"),
            "a_pdi_extraction_passage_locator_is_bounded",
        ),
        (
            _PASSAGE.format(locator="'page 1'", text="'abc'", count=2, confidence="NULL"),
            "a_pdi_extraction_passage_text_is_bounded",
        ),
        (
            _PASSAGE.format(locator="'page 1'", text="'x'", count=1, confidence=101),
            "a_pdi_extraction_passage_confidence_is_a_percentage",
        ),
        (
            _PASSAGE.format(
                locator="'page 1'", text="repeat('x', 20001)", count=20001, confidence="NULL"
            ),
            "a_pdi_extraction_passage_text_is_bounded",
        ),
    ],
    ids=[
        "unknown_status",
        "unknown_extractor",
        "bad_profile",
        "queued_without_lease",
        "staged_without_coverage",
        "staged_unknown_coverage",
        "empty_locator",
        "char_count_mismatch",
        "confidence_over_100",
        "passage_too_long",
    ],
)
def test_the_frozen_checks_refuse_what_the_store_never_writes(
    empty_engine: Engine, statement: str, constraint: str
) -> None:
    command.upgrade(_config(), REVISION)
    _registration(empty_engine)
    if "extraction_passages" in statement:
        _execute(empty_engine, _job(), p=PRINCIPAL, j=PROJECT, s=SHA)
    with pytest.raises(DBAPIError, match=constraint):
        _execute(empty_engine, statement, p=PRINCIPAL, j=PROJECT, s=SHA)

"""WP-NIX-6 extractor ids on PostgreSQL: revision f2d04ef568b7 admits `heif` and `appdata`.

Before the revision every one of the seven extractor CHECKs refuses the two ids;
after it a job, an attempt and a checkpoint of each are written for real; the
downgrade refuses while any such row exists and otherwise restores the
`a5423d559790` lists exactly. The schema-equals-domain guard lives in
`test_project_document_extended_formats`. Synthetic.
"""

from __future__ import annotations

from typing import Final

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from tests.database.test_project_document_extended_formats import CHECKS, _config, _constraints
from tests.database.test_project_document_extraction_checkpoints_migration import (
    PRINCIPAL,
    PROJECT,
    _checkpoint,
    _job,
)
from tests.database.test_project_document_extraction_checkpoints_migration import (
    empty_engine as empty_engine,
)

pytestmark = pytest.mark.database

REVISION: Final = "f2d04ef568b7"
PARENT: Final = "be18c51d7e0f"
NEW: Final = ("heif", "appdata")
JOBS: Final = "knowledge.project_document_extraction_jobs"
ATTEMPTS: Final = "knowledge.project_document_extraction_attempts"
CHECKPOINTS: Final = "knowledge.project_document_extraction_checkpoints"


def _run(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _sha(extractor: str) -> str:
    return ("e" if extractor == "heif" else "f") * 64


def _new_job(extractor: str) -> str:
    return (
        f"INSERT INTO {JOBS} (principal_id, project_id, sha256, extractor_id, "  # noqa: S608
        "extractor_version, size, status, attempts, failures, pages, ocr_pages, passages, "
        f"chars, truncated, gaps, created_at, updated_at) VALUES ('{PRINCIPAL}', '{PROJECT}', "
        f"'{_sha(extractor)}', '{extractor}', 'pdi-{extractor}-v1', 10, 'eligible', 1, 0, 1, "
        "0, 1, 20, false, '[]', now(), now())"
    )


def _attempt(extractor: str) -> str:
    return (
        f"INSERT INTO {ATTEMPTS} (principal_id, project_id, sha256, extractor_id, "  # noqa: S608
        "extractor_version, attempt, status, bytes_read, pages, ocr_pages, started_at, "
        f"finished_at, duration_ms) VALUES ('{PRINCIPAL}', '{PROJECT}', '{_sha(extractor)}', "
        f"'{extractor}', 'pdi-{extractor}-v1', 1, 'staged', 10, 1, 0, now(), now(), 5)"
    )


def _count(engine: Engine, table: str) -> int:
    with engine.connect() as connection:
        sql = f"SELECT count(*) FROM {table} WHERE extractor_id IN ('heif', 'appdata')"  # noqa: S608
        return int(connection.execute(text(sql)).scalar_one())


def test_the_revision_is_the_child_of_the_outline_field() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision(REVISION).down_revision == PARENT


@pytest.mark.migration_edge
def test_heif_and_appdata_are_admitted_only_after_the_revision(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    _job(empty_engine)
    before = _constraints(empty_engine)
    for extractor in NEW:
        with pytest.raises(DBAPIError, match="a_pdi_extraction_job_extractor_is_known"):
            _run(empty_engine, _new_job(extractor))
        with pytest.raises(DBAPIError, match="a_pdi_extraction_checkpoint_is_paged"):
            _run(empty_engine, _checkpoint(extractor=extractor))
    command.upgrade(_config(), REVISION)
    after = _constraints(empty_engine)
    assert set(after) == set(before) >= set(CHECKS)
    for name in CHECKS:
        assert "'heif'" in after[name] and "'appdata'" in after[name]
        assert "'heif'" not in before[name] and "'appdata'" not in before[name]
        assert ("'none'" in after[name]) == CHECKS[name]
    # A real job, attempt and checkpoint of each new extractor.
    for extractor in NEW:
        _run(empty_engine, _new_job(extractor))
        _run(empty_engine, _attempt(extractor))
    # The seeded job takes the checkpoint, as in the WP-PDI-25 test.
    _run(empty_engine, f"UPDATE {JOBS} SET extractor_id = 'heif' WHERE sha256 = '{'c' * 64}'")  # noqa: S608
    _run(empty_engine, _checkpoint(extractor="heif"))
    assert (_count(empty_engine, JOBS), _count(empty_engine, ATTEMPTS)) == (3, 2)
    with pytest.raises(DBAPIError, match="a_pdi_extraction_job_extractor_is_known"):
        _run(empty_engine, _new_job("heic"))

    with pytest.raises(DBAPIError, match="refusing to downgrade f2d04ef568b7"):
        command.downgrade(_config(), PARENT)
    assert _count(empty_engine, ATTEMPTS) == 2
    _run(empty_engine, f"DELETE FROM {CHECKPOINTS}")  # noqa: S608
    _run(empty_engine, f"DELETE FROM {ATTEMPTS} WHERE extractor_id = 'heif'")  # noqa: S608
    with pytest.raises(DBAPIError, match="refusing to downgrade f2d04ef568b7"):
        command.downgrade(_config(), PARENT)  # the remaining rows still refuse
    _run(empty_engine, f"DELETE FROM {ATTEMPTS}")  # noqa: S608
    _run(empty_engine, f"DELETE FROM {JOBS} WHERE sha256 <> '{'c' * 64}'")  # noqa: S608
    with pytest.raises(DBAPIError, match="refusing to downgrade f2d04ef568b7"):
        command.downgrade(_config(), PARENT)  # the heif job alone refuses too
    _run(empty_engine, f"UPDATE {JOBS} SET extractor_id = 'pdf'")  # noqa: S608
    command.downgrade(_config(), PARENT)
    assert _constraints(empty_engine) == before

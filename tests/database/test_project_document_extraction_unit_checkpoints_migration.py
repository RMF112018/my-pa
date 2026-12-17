"""The WP-PDI-20e revision admits checkpoints of documents read in unit windows.

Drives the revision directly on an empty catalog: after it the checkpoints
table admits `docx`, `eml`, `pptx`, `text` and `xlsx` as well as `image` and
`pdf` (and still nothing else); a downgrade refuses while any checkpoint is of
a document of units (read progress is never discarded) and otherwise restores
the paged-only CHECK. The revision is resolved as the child edge of its parent
(WP-PDI-20d corrective 3's), so the head is never pinned as a literal here.
Synthetic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from tests.database.test_project_document_extraction_checkpoints_migration import (
    _checkpoint,
    _job,
    empty_engine,  # noqa: F401 - the fixture
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
PARENT: Final = "20899a0c4773"
JOBS: Final = "knowledge.project_document_extraction_jobs"
CHECKPOINTS: Final = "knowledge.project_document_extraction_checkpoints"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


#: The WP-PDI-20e revision: the one child of corrective 3's that admits unit windows.
UNITS: Final = next(
    rev.revision
    for rev in ScriptDirectory.from_config(_config()).walk_revisions()
    if rev.down_revision == PARENT and "unit windows" in (rev.doc or "")
)


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _as(engine: Engine, extractor: str) -> None:
    """The synthetic job is of `extractor` (its checkpoints follow its key)."""
    _execute(engine, f"UPDATE {JOBS} SET extractor_id = '{extractor}'")  # noqa: S608


def test_the_revision_is_the_child_of_corrective_3() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_revision(UNITS).down_revision == PARENT


@pytest.mark.parametrize("extractor", ["docx", "eml", "pptx", "text", "xlsx"])
def test_the_revision_admits_a_checkpoint_of_a_document_of_units(
    empty_engine: Engine,  # noqa: F811
    extractor: str,
) -> None:
    command.upgrade(_config(), PARENT)
    _job(empty_engine)
    _as(empty_engine, extractor)
    with pytest.raises(DBAPIError, match="a_pdi_extraction_checkpoint_is_paged"):
        _execute(empty_engine, _checkpoint(extractor=extractor))
    command.upgrade(_config(), UNITS)
    _execute(empty_engine, _checkpoint(extractor=extractor))


def test_the_revision_still_refuses_an_extractor_that_stages_nothing(
    empty_engine: Engine,  # noqa: F811
) -> None:
    command.upgrade(_config(), UNITS)
    _job(empty_engine)
    _as(empty_engine, "none")
    with pytest.raises(DBAPIError, match="a_pdi_extraction_checkpoint_is_paged"):
        _execute(empty_engine, _checkpoint(extractor="none"))


def test_the_downgrade_refuses_while_a_unit_checkpoint_exists(
    empty_engine: Engine,  # noqa: F811
) -> None:
    command.upgrade(_config(), UNITS)
    _job(empty_engine)
    _as(empty_engine, "docx")
    _execute(empty_engine, _checkpoint(extractor="docx"))
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)
    with empty_engine.connect() as connection:
        assert connection.execute(text(f"SELECT count(*) FROM {CHECKPOINTS}")).scalar() == 1  # noqa: S608
    # With only paged checkpoints the downgrade restores the paged-only CHECK.
    _execute(empty_engine, f"DELETE FROM {CHECKPOINTS}")  # noqa: S608
    _as(empty_engine, "pdf")
    _execute(empty_engine, _checkpoint())
    command.downgrade(_config(), PARENT)
    _execute(empty_engine, f"DELETE FROM {CHECKPOINTS}")  # noqa: S608
    _as(empty_engine, "docx")
    with pytest.raises(DBAPIError, match="a_pdi_extraction_checkpoint_is_paged"):
        _execute(empty_engine, _checkpoint(extractor="docx"))

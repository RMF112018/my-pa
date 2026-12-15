"""`5e1b8c3a7d24` indexes the current projection by folder and family lead, additively.

Drives the revision directly on an empty catalog: it adds the `IMMUTABLE`
function `knowledge.pdi_family_lead` and the expression index
`project_document_current_by_family`; a downgrade restores the previous
catalog. The function equals `revisions.name_lead` on the synthetic names of
`tests/unit/test_project_document_family_leads.py`, and the revision's frozen
expressions equal the live ones the read uses. Synthetic.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

from my_pa.domain.project_documents.revisions import name_lead
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import (
    PROJECT_DOCUMENT_FAMILY_LEAD,
    PROJECT_DOCUMENT_FOLDER,
)
from tests.unit.test_project_document_family_leads import lead_names

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "5e1b8c3a7d24"
PARENT: Final = "9c4e2a7f1b3d"
CURRENT: Final = "project_document_current"
INDEX: Final = "project_document_current_by_family"
FUNCTION: Final = "pdi_family_lead"
REVISION_FILE: Final = (
    ROOT / "migrations/versions/20261215_5e1b8c3a7d24_pdi_revision_family_index.py"
)


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def _revision() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pdi_family_revision", REVISION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _catalog(engine: Engine) -> tuple[dict[str, str], set[str]]:
    with engine.connect() as connection:
        indexes = {
            row.indexname: row.indexdef
            for row in connection.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = :s AND tablename = :t"
                ),
                {"s": SCHEMA, "t": CURRENT},
            )
        }
        routines = set(
            connection.execute(
                text(
                    "SELECT p.proname FROM pg_proc p JOIN pg_namespace n "
                    "ON n.oid = p.pronamespace WHERE n.nspname = :s"
                ),
                {"s": SCHEMA},
            ).scalars()
        )
    return indexes, routines


def test_the_frozen_expressions_are_the_live_ones() -> None:
    revision = _revision()
    assert revision._FOLDER == PROJECT_DOCUMENT_FOLDER
    assert revision._LEAD == PROJECT_DOCUMENT_FAMILY_LEAD


def test_the_revision_adds_the_function_and_the_index_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _catalog(empty_engine)
    command.upgrade(_config(), REVISION)
    indexes, routines = _catalog(empty_engine)
    assert set(indexes) - set(before[0]) == {INDEX}
    assert routines - before[1] == {FUNCTION}
    assert "pdi_family_lead(item_name)" in indexes[INDEX]
    assert "regexp_replace(tree_path" in indexes[INDEX]
    with empty_engine.connect() as connection:
        volatility = connection.execute(
            text("SELECT provolatile FROM pg_proc WHERE proname = :f"), {"f": FUNCTION}
        ).scalar_one()
        names = lead_names()
        stored = (
            connection.execute(
                text(
                    "SELECT knowledge.pdi_family_lead(name) FROM unnest(CAST(:names AS text[])) "
                    "WITH ORDINALITY AS given(name, position) ORDER BY position"
                ),
                {"names": names},
            )
            .scalars()
            .all()
        )
    assert volatility == "i"  # IMMUTABLE: an index may use it
    mismatched = [
        (name, found, name_lead(name))
        for name, found in zip(names, stored, strict=True)
        if found != name_lead(name)
    ]
    assert mismatched == []
    command.downgrade(_config(), PARENT)
    assert _catalog(empty_engine) == before

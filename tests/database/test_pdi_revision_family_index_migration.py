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
from sqlalchemy import Connection, Engine, text

from my_pa.domain.project_documents.revisions import name_lead
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import (
    PROJECT_DOCUMENT_FAMILY_LEAD_KEY,
    PROJECT_DOCUMENT_FOLDER_KEY,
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


#: Collations whose case mapping differs from ASCII's for `I` (the first that
#: exists is compared; ICU or libc).
COLLATIONS: Final = ("tr-TR-x-icu", "tr_TR.utf8", "tr_TR.UTF-8", "tr_TR")


def _leads(connection: Connection, names: list[str], collate: str) -> list[str]:
    return list(
        connection.execute(
            text(
                f"SELECT knowledge.pdi_family_lead(name{collate}) "  # noqa: S608 - a fixed collation name
                "FROM unnest(CAST(:names AS text[])) "
                "WITH ORDINALITY AS given(name, position) ORDER BY position"
            ),
            {"names": names},
        ).scalars()
    )


def test_the_frozen_expressions_are_the_live_ones() -> None:
    revision = _revision()
    assert revision._FOLDER_KEY == PROJECT_DOCUMENT_FOLDER_KEY
    assert revision._LEAD_KEY == PROJECT_DOCUMENT_FAMILY_LEAD_KEY


def test_the_revision_adds_the_function_and_the_index_and_a_downgrade_removes_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    before = _catalog(empty_engine)
    command.upgrade(_config(), REVISION)
    indexes, routines = _catalog(empty_engine)
    assert set(indexes) - set(before[0]) == {INDEX}
    assert routines - before[1] == {FUNCTION}
    # Bounded keys (cc3 C2-2): digests of the folder and the lead.
    assert "md5(knowledge.pdi_family_lead(item_name))" in indexes[INDEX]
    assert "md5(regexp_replace(tree_path" in indexes[INDEX]
    with empty_engine.connect() as connection:
        volatility = connection.execute(
            text("SELECT provolatile FROM pg_proc WHERE proname = :f"), {"f": FUNCTION}
        ).scalar_one()
        language = connection.execute(
            text(
                "SELECT l.lanname FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang "
                "WHERE p.proname = :f"
            ),
            {"f": FUNCTION},
        ).scalar_one()
        names = lead_names()
        stored = _leads(connection, names, "")
        # cc3 collation: the lead is the same under any collation (Turkish
        # lower-cases `I` to dotless i; the function lower-cases ASCII only).
        collated = {
            collation: _leads(connection, names, f' COLLATE "{collation}"')
            for collation in COLLATIONS
            if connection.execute(
                text("SELECT count(*) FROM pg_collation WHERE collname = :c"), {"c": collation}
            ).scalar_one()
        }
    assert volatility == "i"  # IMMUTABLE: an index may use it
    # PL/pgSQL caches its plan per session: a per-call nicety (both languages
    # cost about 20 us a row here). The 12,000-row rewrite's timeout was the
    # admission's item join, fixed in `_rebuild_current` and guarded by
    # `test_the_projection_rewrite_is_linear_without_statistics`.
    assert language == "plpgsql"
    mismatched = [
        (name, found, name_lead(name))
        for name, found in zip(names, stored, strict=True)
        if found != name_lead(name)
    ]
    assert mismatched == []
    assert collated, "no non-C collation to compare against"
    for collation, leads in collated.items():
        assert leads == stored, collation
    command.downgrade(_config(), PARENT)
    assert _catalog(empty_engine) == before

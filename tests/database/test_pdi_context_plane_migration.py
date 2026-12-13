"""`e2a7c4f9b1d6` adds the WP-PDI-6 `project_document` context plane, additively.

Drives the revision directly on an empty catalog: it widens the plane and
authority CHECKs of `context_run_items` and adds `project_document_ref` with its
bound and identity CHECKs; the CHECKs refuse an item that names its plane
without its ref (or the reverse) or that also names another plane's identity;
a downgrade refuses while any PDI context item exists and otherwise restores
the previous catalog. Synthetic.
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
REVISION: Final = "e2a7c4f9b1d6"
PARENT: Final = "b7e3c1a9d4f2"
_RUN: Final = "'ctxm_pdicontextmig01'"
_PRN: Final = "'prn_pdicontextmig01'"
_REF: Final = '\'{"drive_id":"d1","item_id":"i1","project_id":"prj_pdicontextmig01"}\''


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def empty_engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_database_engine(empty_database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _execute(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _columns(engine: Engine) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns("context_run_items", SCHEMA)}


def _checks(engine: Engine) -> dict[str, str]:
    return {
        str(check["name"]): str(check["sqltext"])
        for check in inspect(engine).get_check_constraints("context_run_items", SCHEMA)
    }


def _run() -> str:
    return (
        "INSERT INTO knowledge.context_runs (context_manifest_id, principal_id, request_id, "  # noqa: S608
        "correlation_id, transport, purpose, query_fingerprint, retrieval_mode, ranking_version, "
        "policy_version, generated_at, total_items, total_bytes, outcome, truncated) VALUES "
        f"({_RUN}, {_PRN}, 'req-1', 'corr_pdicontextmig01', 'local', 'context_preparation', "
        "repeat('a', 64), 'lexical_structured', 'r1', 'p1', now(), 1, 10, 'success', false)"
    )


def _item(
    *,
    plane: str = "'project_document'",
    authority: str = "'project_document_capture'",
    ref: str = _REF,
    knowledge_id: str = "NULL",
) -> str:
    return (
        "INSERT INTO knowledge.context_run_items (context_manifest_id, position, principal_id, "  # noqa: S608
        "reference_id, plane, authority_class, lifecycle, classification, excerpt_sha256, "
        "reason_codes, knowledge_id, project_document_ref) VALUES "
        f"({_RUN}, 0, {_PRN}, 'pdiref_{'b' * 40}', {plane}, {authority}, 'source_evidence', "
        f"'private_local', repeat('c', 64), 'lexical_strong', {knowledge_id}, {ref})"
    )


def test_the_revision_widens_the_plane_and_admits_a_shaped_item(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    before_columns, before_checks = _columns(empty_engine), _checks(empty_engine)
    assert "project_document" not in before_checks["context_run_item_plane_is_known"]
    command.upgrade(_config(), REVISION)
    assert _columns(empty_engine) - before_columns == {"project_document_ref"}
    after = _checks(empty_engine)
    assert set(after) - set(before_checks) == {
        "context_run_item_project_document_ref_is_bounded",
        "context_run_item_project_document_identity",
    }
    assert "project_document" in after["context_run_item_plane_is_known"]
    assert "project_document_capture" in after["context_run_item_authority_is_known"]
    _execute(empty_engine, _run())
    _execute(empty_engine, _item())


@pytest.mark.parametrize(
    "statement",
    [
        _item(ref="NULL"),
        _item(plane="'knowledge'"),
        _item(authority="'enrolled_source'"),
        _item(knowledge_id="'kn_pdicontextmig01'"),
        _item(ref="''"),
        _item(ref="repeat('x', 2049)"),
    ],
    ids=["no-ref", "other-plane", "other-authority", "other-identity", "empty-ref", "long-ref"],
)
def test_the_checks_refuse_an_unshaped_project_document_item(
    empty_engine: Engine, statement: str
) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _run())
    with pytest.raises(DBAPIError):
        _execute(empty_engine, statement)


def test_a_downgrade_refuses_while_a_project_document_item_exists(empty_engine: Engine) -> None:
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _run())
    _execute(empty_engine, _item())
    with pytest.raises(DBAPIError, match="refusing to downgrade e2a7c4f9b1d6"):
        command.downgrade(_config(), PARENT)
    assert "project_document_ref" in _columns(empty_engine)


def test_a_downgrade_without_pdi_items_restores_the_previous_catalog(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    before_columns, before_checks = _columns(empty_engine), _checks(empty_engine)
    command.upgrade(_config(), REVISION)
    _execute(empty_engine, _run())
    command.downgrade(_config(), PARENT)
    assert _columns(empty_engine) == before_columns
    assert _checks(empty_engine) == before_checks

"""`f7c3a9d1e2b4` admits the eight `project_documents.*` reads and their purpose (WP-PDI-3).

`authorize` commits an `audit_events` row before a handler runs, so a capability
(or purpose) in the enum and absent from the stored CHECK answers
`internal_error` against a migrated database. Driven directly, like
`e9c043e18778`'s test: upgrade to exactly this revision and see the names
admitted; downgrade one revision and see them refused while everything else
stands and the passage search index is gone; see the downgrade refuse, rather
than lose audit history, once an audit event names one; and see the parent's
CHECKs come back byte-identical. Its parent is `b6f5f28938dd` (WP-PDI-2).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.infrastructure.database.engine import create_database_engine
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
SCHEMA: Final = "knowledge"
REVISION: Final = "f7c3a9d1e2b4"
PARENT: Final = "b6f5f28938dd"
PURPOSE: Final = "project_documents_read"
#: Project-document names a later revision admits, not this one: WP-NIX's
#: register and corpus search arrive with `9d4e1b6a2c70`.
LATER: Final = frozenset(
    {
        "project_documents.register",
        "project_documents.corpus_search",
        # EIX-2 (revision 3f2f8e7a54d9).
        "project_documents.facts",
        "project_documents.document",
    }
)
NAMES: Final = tuple(
    sorted(
        c.value
        for c in Capability
        if c.value.startswith("project_documents.") and c.value not in LATER
    )
)
INDEX: Final = "project_document_content_passages_search"


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def test_the_parent_is_the_content_admission_revision_and_the_names_are_the_domains() -> None:
    revision = ScriptDirectory.from_config(_config()).get_revision(REVISION)
    assert revision is not None
    assert revision.down_revision == PARENT
    assert len(NAMES) == 8
    assert Purpose(PURPOSE) is Purpose.PROJECT_DOCUMENTS_READ


@pytest.fixture
def engine_at_revision(empty_database_url: str) -> Iterator[Engine]:
    """An empty database upgraded to exactly this revision, independent of the head."""
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), REVISION)
        yield engine
    finally:
        engine.dispose()


def _index_exists(engine: Engine) -> bool:
    with engine.connect() as connection:
        return (
            connection.execute(
                text("SELECT to_regclass(:name)"), {"name": f"{SCHEMA}.{INDEX}"}
            ).scalar_one()
            is not None
        )


def test_this_revision_admits_every_name_under_its_purpose(engine_at_revision: Engine) -> None:
    for name in NAMES:
        _audit(engine_at_revision, capability=name, purpose=PURPOSE)
    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    assert _index_exists(engine_at_revision)


def test_this_revision_is_what_admits_them(engine_at_revision: Engine) -> None:
    """Downgrade one revision: the names, the purpose and the index go; the rest stands."""
    command.downgrade(_config(), PARENT)

    _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    _audit(engine_at_revision, capability="knowledge.entity_links.read", purpose="entity_read")
    for name in NAMES:
        with pytest.raises(IntegrityError) as refusal:
            _audit(engine_at_revision, capability=name, purpose=SETTLED_PURPOSE)
        assert "capability_is_known" in str(refusal.value)
    with pytest.raises(IntegrityError) as refusal:
        _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    assert "purpose_is_known" in str(refusal.value)
    assert not _index_exists(engine_at_revision)

    command.upgrade(_config(), REVISION)
    _audit(engine_at_revision, capability=NAMES[0], purpose=PURPOSE)
    assert _index_exists(engine_at_revision)


@pytest.mark.parametrize("named", ["capability", "purpose"])
def test_the_downgrade_refuses_while_an_audit_event_names_one(
    engine_at_revision: Engine, named: str
) -> None:
    if named == "capability":
        _audit(engine_at_revision, capability=NAMES[-1], purpose=SETTLED_PURPOSE)
    else:
        _audit(engine_at_revision, capability=SETTLED_CAPABILITY, purpose=PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade"):
        command.downgrade(_config(), PARENT)
    assert _index_exists(engine_at_revision)


def _check(engine: Engine, name: str) -> str:
    with engine.connect() as connection:
        definition = connection.execute(
            text(
                "SELECT pg_get_constraintdef(con.oid) "
                "FROM pg_constraint con JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = :schema AND rel.relname = 'audit_events' "
                "AND con.conname = :name"
            ),
            {"schema": SCHEMA, "name": name},
        ).scalar_one()
    return str(definition)


def test_the_downgrade_restores_exactly_the_parent_checks(empty_database_url: str) -> None:
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(_config(), PARENT)
        parent = {
            name: _check(engine, name) for name in ("capability_is_known", "purpose_is_known")
        }
        command.upgrade(_config(), REVISION)
        for name, definition in parent.items():
            assert _check(engine, name) != definition
        command.downgrade(_config(), PARENT)
        assert {name: _check(engine, name) for name in parent} == parent
    finally:
        engine.dispose()

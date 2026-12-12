"""The owner-store successor creates only dormant storage and preserves rows."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.constraint_local_model_owner import _GRANTS, _SEALS

pytestmark = pytest.mark.database

PARENT = "8e4b2d7c1f35"
REVISION = "2b90b55ba8a4"


def test_owner_store_migration_registers_storage_without_erasing_history(
    empty_database_url: str,
) -> None:
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    revisions = ScriptDirectory.from_config(config)
    # A later revision may sit on top; the chain itself is what is pinned.
    chain = {r.revision for r in revisions.walk_revisions()}
    assert REVISION in chain
    successor = revisions.get_revision(REVISION)
    assert successor is not None and successor.down_revision == PARENT

    engine = create_database_engine(empty_database_url)
    tables = (_GRANTS, _SEALS)
    try:
        command.upgrade(config, PARENT)
        assert all(not inspect(engine).has_table(t.name, schema="knowledge") for t in tables)

        command.upgrade(config, REVISION)
        actual = inspect(engine)
        for table in tables:
            assert {c["name"] for c in actual.get_columns(table.name, "knowledge")} == set(
                table.c.keys()
            )
            assert actual.get_pk_constraint(table.name, "knowledge")["constrained_columns"] == list(
                table.primary_key.columns.keys()
            )
        assert any(
            c["name"] == "constraint_review_seals_attempt_unique"
            and c["column_names"] == ["principal_id", "attempt_key"]
            for c in actual.get_unique_constraints(_SEALS.name, "knowledge")
        )

        command.downgrade(config, PARENT)
        assert all(not inspect(engine).has_table(t.name, schema="knowledge") for t in tables)
        command.upgrade(config, REVISION)
        with engine.begin() as connection:
            connection.execute(
                _SEALS.insert().values(
                    principal_id="fixture-owner",
                    result_key="a" * 64,
                    attempt_key="b" * 64,
                    role="primary",
                    authorization_sha256="c" * 64,
                    seal_sha256="d" * 64,
                    seal=b"isolated rollback fixture",
                )
            )
        with pytest.raises(DBAPIError, match="owner review history exists; refusing to downgrade"):
            command.downgrade(config, PARENT)
        with engine.connect() as connection:
            assert connection.execute(_SEALS.select()).one().seal == b"isolated rollback fixture"
        assert all(inspect(engine).has_table(t.name, schema="knowledge") for t in tables)
    finally:
        engine.dispose()

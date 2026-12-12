"""The stock admission revision registers exactly the broker and receipt storage."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.local_model_admission import _REQUESTS
from my_pa.infrastructure.persistence.local_model_execution_receipts import _RECEIPTS

pytestmark = pytest.mark.database

PARENT = "8775d17c3ec0"
REVISION = "bc08c11179a0"


def _config() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def test_stock_admission_is_a_linear_successor_of_wp_cite() -> None:
    script = ScriptDirectory.from_config(_config())
    current_head = script.get_current_head()
    revision = script.get_revision(REVISION)
    assert revision is not None
    assert revision.down_revision == PARENT
    assert current_head is not None
    assert REVISION in {item.revision for item in script.iterate_revisions(current_head, PARENT)}


def test_stock_admission_migration_registers_storage_and_preserves_history(
    empty_database_url: str,
) -> None:
    config = _config()
    engine = create_database_engine(empty_database_url)
    try:
        command.upgrade(config, PARENT)
        assert not inspect(engine).has_table(_REQUESTS.name, schema="knowledge")
        assert not inspect(engine).has_table(_RECEIPTS.name, schema="knowledge")

        command.upgrade(config, REVISION)
        for table in (_REQUESTS, _RECEIPTS):
            inspector = inspect(engine)
            assert table.schema == "knowledge"
            assert {col["name"] for col in inspector.get_columns(table.name, "knowledge")} == set(
                table.c.keys()
            )

        command.downgrade(config, PARENT)
        assert not inspect(engine).has_table(_REQUESTS.name, schema="knowledge")
        assert not inspect(engine).has_table(_RECEIPTS.name, schema="knowledge")
        command.upgrade(config, REVISION)

        queued = _REQUESTS.insert().values(
            host_id="fixture-host",
            request_id="fixture-request",
            consumer_id="fixture-consumer",
            intent_sha256="a" * 64,
            policy_revision="fixture-v1",
            policy_sha256="b" * 64,
            window_ms=100,
            queued_at_ms=1,
            deadline_ms=101,
            attempt_ms=10,
            max_attempts=1,
            setup_ms=0,
            peak_memory_bytes=10,
            compute_ms=1,
            state="queued",
        )
        with (
            pytest.raises(IntegrityError, match="local_model_admission_stock_claim_shape"),
            engine.begin() as connection,
        ):
            connection.execute(queued.values(stock_dispatch_claimed=True))
        with engine.begin() as connection:
            row = connection.execute(
                queued.returning(_REQUESTS.c.stock_dispatch_claimed)
            ).scalar_one()
            assert row is False

        with pytest.raises(DBAPIError, match="history exists; refusing to downgrade"):
            command.downgrade(config, PARENT)
        with engine.begin() as connection:
            assert connection.execute(_REQUESTS.select()).first() is not None
            connection.execute(_REQUESTS.delete())
            connection.execute(
                _RECEIPTS.insert().values(
                    principal_id="fixture-principal",
                    result_key="c" * 64,
                    attempt_key="d" * 64,
                    domain_result_id="fixture-result",
                    domain_result_sha256="e" * 64,
                )
            )
        with pytest.raises(DBAPIError, match="history exists; refusing to downgrade"):
            command.downgrade(config, PARENT)
        with engine.connect() as connection:
            assert connection.execute(_RECEIPTS.select()).first() is not None
    finally:
        engine.dispose()

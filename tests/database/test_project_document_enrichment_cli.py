"""EIX-1: the `project_document_enrichment` operator CLI against a live server.

A real pass refuses `target_mismatch` unless `--expected-database` names the
configured database, and `model_disabled` without the local-model switch; it
holds the enrichment lock (`lock_held`); a dry run takes no lock and writes
nothing; every outcome is one JSON line of counts and budgets, never a
traceback. Nothing is registered, so the queue is empty and no model is called.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url

from my_pa.bootstrap import project_document_enrichment as cli
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.tables import pdi_enrichment_jobs

pytestmark = pytest.mark.database


def _run(
    argv: list[str], url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, object]]:
    monkeypatch.setenv("MY_PA_DATABASE_URL", url)
    code = cli.main(argv)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0])


def _database(url: str) -> str:
    database = make_url(url).database
    assert database is not None
    return database


@pytest.fixture
def local_model(monkeypatch: pytest.MonkeyPatch) -> None:
    # The switch only: with nothing queued, no call and no probe is ever made.
    monkeypatch.setenv("MY_PA_LOCAL_MODEL_ENABLED", "true")
    monkeypatch.setenv("MY_PA_LOCAL_MODEL_URL", "http://127.0.0.1:9/")


def test_a_pass_refuses_another_database_or_no_local_model(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(
        ["run-once", "--expected-database", "not_this_one"],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "target_mismatch"})
    monkeypatch.delenv("MY_PA_LOCAL_MODEL_ENABLED", raising=False)
    code, line = _run(
        ["run-once", "--expected-database", _database(cloned_database_url)],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "model_disabled"})


@pytest.mark.usefixtures("local_model")
def test_status_a_dry_run_and_a_pass_print_counts_and_budgets_only(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(["status"], cloned_database_url, monkeypatch, capsys)
    assert code == 0
    assert line["by_status"] == {} and line["libraries"] == []
    code, line = _run(["run-once", "--dry-run"], cloned_database_url, monkeypatch, capsys)
    assert code == 0
    assert line["dry_run"] is True and line["would_enrich"] == []
    budgets = line["budgets"]
    assert isinstance(budgets, dict)
    assert (budgets["max_documents"], budgets["chunk_chars"], budgets["enricher_version"]) == (
        20,
        16_000,
        "pdi-enrich-v1",
    )
    code, line = _run(
        ["run-once", "--expected-database", _database(cloned_database_url)],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert code == 0 and "dry_run" not in line
    engine = create_engine(make_url(cloned_database_url))
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(
                    select(func.count()).select_from(pdi_enrichment_jobs)
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


@pytest.mark.usefixtures("local_model")
def test_a_pass_refuses_while_the_step_holds_the_lock_but_a_dry_run_does_not(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = create_engine(make_url(cloned_database_url))
    try:
        with single_flight(engine, key=cli.PDI_ENRICHMENT_LOCK_KEY) as held:
            assert held
            locked = _run(
                ["run-once", "--expected-database", _database(cloned_database_url)],
                cloned_database_url,
                monkeypatch,
                capsys,
            )
            dry = _run(["run-once", "--dry-run"], cloned_database_url, monkeypatch, capsys)
    finally:
        engine.dispose()
    assert locked == (1, {"refused": "lock_held"})
    assert dry[0] == 0

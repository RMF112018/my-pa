"""WP-PDI-12: the `project_document_content_writer` operator CLI against a live server.

A real pass refuses `target_mismatch` unless `--expected-database` names the
configured database; it holds the writer lock (`lock_held`); a dry run takes no
lock and writes nothing; a claim needs a registered project; every outcome is
one JSON line, never a traceback. Nothing is registered, so nothing is claimed.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url

from my_pa.bootstrap import project_document_content_writer as cli
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.tables import project_document_content_writer_states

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


def test_a_pass_refuses_another_database(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(
        ["run-once", "--expected-database", "not_this_one"],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "target_mismatch"})


def test_status_a_dry_run_and_a_pass_print_counts_only(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(["status"], cloned_database_url, monkeypatch, capsys)
    assert code == 0
    assert line["projects"] == []
    assert line["budgets"] == {
        "max_bytes": 64 * 1024 * 1024,
        "max_documents": 100,
        "max_seconds": 120.0,
    }
    code, line = _run(["run-once", "--dry-run"], cloned_database_url, monkeypatch, capsys)
    assert code == 0
    assert line["dry_run"] is True and line["would_publish"] == []
    code, line = _run(
        ["run-once", "--expected-database", _database(cloned_database_url)],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line["counts"]) == (0, {})
    code, line = _run(
        ["run-once", "--project-id", "prj_notclaimed00001", "--dry-run"],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert line["counts"] == {"project_not_claimed": 1}


def test_a_claim_needs_a_registered_project(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(
        [
            "enable",
            "--project-id",
            "prj_notregistered001",
            "--expected-database",
            _database(cloned_database_url),
        ],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "not_found"})
    engine = create_engine(make_url(cloned_database_url))
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(
                    select(func.count()).select_from(project_document_content_writer_states)
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_a_pass_refuses_while_the_step_holds_the_lock_but_a_dry_run_does_not(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = create_engine(make_url(cloned_database_url))
    try:
        with single_flight(engine, key=cli.PDI_CONTENT_WRITER_LOCK_KEY) as held:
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

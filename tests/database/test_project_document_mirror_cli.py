"""WP-PDI-9: the `project_document_mirror` operator CLI against a live server.

Every write refuses `target_mismatch` unless `--expected-database` names the
configured database; a refusal is one closed JSON line, never a traceback;
`reconcile` holds the step's lock; `reconcile --dry-run` writes nothing.
Nothing here is registered, so no files workspace is composed. Synthetic only.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from my_pa.bootstrap import project_document_mirror as cli
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight

pytestmark = pytest.mark.database

PROJECT = "prj_0123456789abcdef"


def _run(
    argv: list[str], url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, object]]:
    monkeypatch.setenv("MY_PA_DATABASE_URL", url)
    code = cli.main(argv)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0])


@pytest.mark.parametrize(
    "argv",
    [
        [
            "register",
            "--project-id",
            PROJECT,
            "--drive-id",
            "b!d",
            "--side",
            "Team",
            "--mirror-root",
            "A",
            "--library-subroot",
            "B",
            "--receipt-dir",
            "C",
        ],
        ["register-native", "--project-id", PROJECT, "--root", "Corpus", "--name", "Corpus"],
        ["enable", "--project-id", PROJECT, "--drive-id", "b!d"],
        ["disable", "--project-id", PROJECT, "--drive-id", "b!d"],
        ["reconcile"],
    ],
    ids=["register", "register_native", "enable", "disable", "reconcile"],
)
def test_every_write_refuses_another_database(
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    code, line = _run(
        [*argv, "--expected-database", "not_this_one"], cloned_database_url, monkeypatch, capsys
    )
    assert (code, line) == (1, {"refused": "target_mismatch"})


def test_a_refusal_is_one_closed_code(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = make_url(cloned_database_url).database
    assert database is not None
    code, line = _run(
        ["enable", "--project-id", PROJECT, "--drive-id", "b!d", "--expected-database", database],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "not_found"})


def test_a_native_registration_of_an_unowned_project_is_one_closed_code(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = make_url(cloned_database_url).database
    assert database is not None
    code, line = _run(
        [
            "register-native",
            "--project-id",
            PROJECT,
            "--root",
            "Corpus",
            "--name",
            "Corpus",
            "--expected-database",
            database,
        ],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "not_found"})


def test_a_dry_run_and_a_pass_print_counts_only(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, line = _run(["reconcile", "--dry-run"], cloned_database_url, monkeypatch, capsys)
    assert (code, line) == (0, {"dry_run": True, "counts": {}, "roots": []})
    database = make_url(cloned_database_url).database
    assert database is not None
    code, line = _run(
        ["reconcile", "--expected-database", database], cloned_database_url, monkeypatch, capsys
    )
    assert (code, line) == (0, {"counts": {}, "roots": []})
    code, line = _run(["list"], cloned_database_url, monkeypatch, capsys)
    assert (code, line) == (0, {"roots": []})


def test_reconcile_refuses_while_the_step_holds_the_lock(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = make_url(cloned_database_url).database
    assert database is not None
    engine = create_engine(make_url(cloned_database_url))
    try:
        with single_flight(engine, key=cli.PDI_MIRROR_LOCK_KEY) as held:
            assert held
            code, line = _run(
                ["reconcile", "--expected-database", database],
                cloned_database_url,
                monkeypatch,
                capsys,
            )
    finally:
        engine.dispose()
    assert (code, line) == (1, {"refused": "lock_held"})


@pytest.mark.parametrize("command", ["enable", "disable"])
def test_the_switch_refuses_while_the_step_holds_the_lock(
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """Corrective cycle 1 (review L1): the switch never interleaves with a pass."""
    database = make_url(cloned_database_url).database
    assert database is not None
    engine = create_engine(make_url(cloned_database_url))
    try:
        with single_flight(engine, key=cli.PDI_MIRROR_LOCK_KEY) as held:
            assert held
            code, line = _run(
                [
                    command,
                    "--project-id",
                    PROJECT,
                    "--drive-id",
                    "b!d",
                    "--expected-database",
                    database,
                ],
                cloned_database_url,
                monkeypatch,
                capsys,
            )
    finally:
        engine.dispose()
    assert (code, line) == (1, {"refused": "lock_held"})

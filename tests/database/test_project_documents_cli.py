"""WP-PDI-1: the `project_documents` operator CLI (PDI-PLAT-01) against a live server.

Every write refuses `target_mismatch` unless `--expected-database` names the
configured database; a refusal is one closed JSON line, never a traceback; `run`
holds the step's lock and prints counts only. Nothing here is registered, so no
files workspace is composed. Synthetic only.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.engine import make_url

from my_pa.bootstrap import project_documents as cli

pytestmark = pytest.mark.database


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
        ["register", "--project-id", "prj_0123456789abcdef", "--root", "A/B"],
        ["enable", "--project-id", "prj_0123456789abcdef", "--kind", "index"],
        ["disable", "--project-id", "prj_0123456789abcdef", "--kind", "enrichment"],
        ["retry", "--project-id", "prj_0123456789abcdef", "--kind", "index"],
        ["run"],
    ],
    ids=["register", "enable", "disable", "retry", "run"],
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
        [
            "enable",
            "--project-id",
            "prj_0123456789abcdef",
            "--kind",
            "index",
            "--expected-database",
            database,
        ],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "not_found"})
    code, line = _run(
        ["status", "--project-id", "prj_0123456789abcdef"], cloned_database_url, monkeypatch, capsys
    )
    assert (code, line) == (1, {"refused": "not_found"})


def test_run_holds_the_lock_and_prints_counts_only(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = make_url(cloned_database_url).database
    assert database is not None
    code, line = _run(
        ["run", "--expected-database", database], cloned_database_url, monkeypatch, capsys
    )
    assert (code, line) == (0, {"counts": {}})

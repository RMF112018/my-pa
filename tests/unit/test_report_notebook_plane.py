"""The daily report notebook's settings, step and CLI (FAST, no database), and what it lacks.

Default off; everything it needs is named before it starts; it composes beside the
Meetings' step or without it; a raising run is one closed line; there is no way to send by
hand and no e-mail anywhere in it.
"""

from __future__ import annotations

import ast
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from my_pa.application.report_notebook_delivery import ReportNotebookRun, ReportNotebookSettings
from my_pa.bootstrap import report_notebooks as composition
from my_pa.bootstrap.meeting_notebooks import NotebookCompositionError
from my_pa.bootstrap.settings import SettingsError, load_settings
from my_pa.contracts.ports import FileWorkspaceRootError
from my_pa.infrastructure.report_content_stores._anchoring import ReportContentRootError
from tests.unit import test_meeting_notebook_plane as plane

_ON = {
    "MY_PA_DATABASE_URL": "postgresql+psycopg://someone@db.invalid:5432/x",
    "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "/run/secrets/rmapi.conf",
    "MY_PA_FILES_WORKSPACE_ROOT": "/srv/w/mcp",
    "MY_PA_REPORT_NOTEBOOKS_ENABLED": "true",
    "MY_PA_REPORT_NOTEBOOKS_FIRST_DAY": "2027-02-09",
    "MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER": "/TBR/TBR Daily Notes",
    "MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER_ID": "folder-1",
}


def test_it_is_off_until_everything_is_named() -> None:
    off = {key: value for key, value in _ON.items() if "REPORT_NOTEBOOKS" not in key}
    assert load_settings(off).report_notebooks_enabled is False
    assert load_settings(off).report_notebooks_first_day is None
    on = load_settings(_ON)
    assert on.report_notebooks_first_day == date(2027, 2, 9)
    assert on.meeting_notebooks_enabled is False


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REPORT_NOTEBOOKS_FIRST_DAY", None),
        ("REPORT_NOTEBOOKS_FIRST_DAY", "tomorrow"),
        ("REPORT_NOTEBOOKS_REMOTE_FOLDER", None),
        ("REPORT_NOTEBOOKS_REMOTE_FOLDER", "TBR Daily Notes"),
        ("REPORT_NOTEBOOKS_REMOTE_FOLDER", "/TBR/../TBR Daily Notes"),
        ("REPORT_NOTEBOOKS_REMOTE_FOLDER_ID", None),
        ("REPORT_NOTEBOOKS_DAYS_ROOT", "/srv/days"),
        ("MEETING_NOTEBOOKS_RMAPI_CONFIG", "rmapi.conf"),
        ("MEETING_NOTEBOOKS_WORKSPACE_ID", "elsewhere"),
    ],
)
def test_an_incomplete_configuration_refuses_at_startup(name: str, value: str | None) -> None:
    env = {k: v for k, v in _ON.items() if k != f"MY_PA_{name}"}
    if value is not None:
        env[f"MY_PA_{name}"] = value
    with pytest.raises(SettingsError):
        load_settings(env)


class _Daily:
    def __init__(self, run: ReportNotebookRun | Exception) -> None:
        self.run = run

    def run_due(self, principal_id: str) -> ReportNotebookRun:
        assert principal_id
        if isinstance(self.run, Exception):
            raise self.run
        return self.run


def _run(
    monkeypatch: pytest.MonkeyPatch, daily: _Daily | Exception, *, meetings: bool = False
) -> tuple[int, list[str]]:
    from apps import worker

    def compose(*_args: object, **_kwargs: object) -> _Daily:
        if isinstance(daily, Exception):
            raise daily
        return daily

    monkeypatch.setattr(worker, "report_notebook_delivery", compose)
    env = _ON | ({"MY_PA_MEETING_NOTEBOOKS_ENABLED": "true"} if meetings else {})
    return plane._run(monkeypatch, env, plane._Service())


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    out = capsys.readouterr().out
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_the_step_runs_alone_or_after_the_meetings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    done = _Daily(ReportNotebookRun("delivered", date(2027, 2, 9)))
    assert _run(monkeypatch, done) == (0, [*plane._ALWAYS, "report_notebooks"])
    line = {
        "event": "report_notebooks.run",
        "outcome": "delivered",
        "day": "2027-02-09",
        "reason": None,
    }
    assert line in _lines(capsys)
    code, steps = _run(monkeypatch, done, meetings=True)
    assert (code, steps) == (0, [*plane._ALWAYS, "meeting_notebooks", "report_notebooks"])


def test_a_raising_run_is_one_closed_line_and_an_idle_one_is_silent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, _Daily(RuntimeError("never printed")))[0] == 0
    out = capsys.readouterr().out
    assert '"run_failed"' in out and "never printed" not in out
    assert _run(monkeypatch, _Daily(ReportNotebookRun("idle")))[0] == 0
    assert "report_notebooks.run" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (NotebookCompositionError("fonts_missing"), "fonts_missing"),
        (FileWorkspaceRootError("synthetic"), "workspace_misconfigured"),
        (ReportContentRootError("synthetic"), "composition_failed"),
    ],
)
def test_a_composition_failure_disables_only_this_step(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    reason: str,
) -> None:
    code, steps = _run(monkeypatch, error, meetings=True)
    assert (code, steps) == (0, [*plane._ALWAYS, "meeting_notebooks"])
    assert {"event": "report_notebooks.disabled", "reason": reason} in _lines(capsys)


def test_the_cli_draws_and_reports_but_never_sends(tmp_path: Path) -> None:
    for argv in (["deliver", "2027-02-09"], ["send"], []):
        with pytest.raises(SystemExit) as usage:
            composition.main(argv)
        assert usage.value.code == 2
    taken = tmp_path / "taken.pdf"
    taken.write_bytes(b"mine")
    assert composition.main(["preview", "2027-02-09", "--out", str(taken)]) == 1
    assert taken.read_bytes() == b"mine"


def test_no_module_of_this_path_can_send_mail_or_reach_a_mail_module() -> None:
    root = Path(composition.__file__).resolve().parents[1]
    for name in (
        "application/report_notebook_delivery.py",
        "bootstrap/report_notebooks.py",
        "domain/reports/daily_brief.py",
        "domain/reports/daily_brief_markdown.py",
        "domain/reports/daily_brief_notebook.py",
        "infrastructure/persistence/report_notebooks.py",
        "infrastructure/meeting_notebooks/rmapi.py",
    ):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {str(node.module) for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        words = ("smtp", "email", "outlook", "gmail", "graph", "imap")
        assert not [m for m in imported if any(word in m.lower() for word in words)], name


def test_a_claim_outlasts_the_work_it_covers() -> None:
    for seconds, minutes in ((10, 5), (90, 5), (600, 21)):
        settings = ReportNotebookSettings(
            workspace_id="w",
            days_root="DAYS",
            remote_folder="/F",
            remote_folder_id="f",
            first_day=None,
            tick_budget=timedelta(seconds=seconds),
        )
        # One tick's cloud calls, the look back and the upload, are each cut at the budget.
        assert settings.lease == timedelta(minutes=minutes) > 2 * settings.tick_budget

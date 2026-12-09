"""WP-RMNT-1: the notebook reads settings, the cycle-plane step and the CLI refusals (no DB).

The step is default off; on, it needs the delivery step's rmapi credential and
workspace; it composes only behind `MY_PA_NOTEBOOK_READS_ENABLED`, under the
delivery step's lock; a raising run is one closed counts-only line.
"""

from __future__ import annotations

import json

import pytest

from my_pa.application.meeting_notebook_reads import PullReport
from my_pa.bootstrap import meeting_notebook_reads as composition
from my_pa.bootstrap.meeting_notebooks import MEETING_NOTEBOOKS_LOCK_KEY
from my_pa.bootstrap.settings import SettingsError, load_settings
from my_pa.contracts.ports import FileWorkspaceRootError
from tests.unit.test_meeting_notebook_plane import _ALWAYS, _DB, _env, _run, _Service

_ON = {
    **_DB,
    "MY_PA_NOTEBOOK_READS_ENABLED": "true",
    "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "/run/secrets/rmapi.conf",
    "MY_PA_FILES_WORKSPACE_ROOT": "/srv/w/mcp",
}


def test_defaults_are_off_hourly_and_a_minute_budget() -> None:
    settings = load_settings(_DB)
    assert settings.notebook_reads_enabled is False
    assert settings.notebook_reads_interval_seconds == 3600
    assert settings.notebook_reads_run_budget_s == 60
    assert composition.notebook_read_settings(load_settings(_ON)).run_budget.total_seconds() == 60


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": ""}, "RMAPI_CONFIG"),
        ({"MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "rmapi.conf"}, "RMAPI_CONFIG"),
        ({"MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID": "nope"}, "WORKSPACE_ID"),
        ({"MY_PA_NOTEBOOK_READS_INTERVAL_SECONDS": "60"}, "interval"),
        ({"MY_PA_NOTEBOOK_READS_RUN_BUDGET_S": "601"}, "budget"),
    ],
)
def test_bad_settings_refuse_at_startup(override: dict[str, str], message: str) -> None:
    with pytest.raises((SettingsError, ValueError)) as raised:
        load_settings({**_ON, **override})
    assert message.casefold() in str(raised.value).casefold()


class _Pull:
    def __init__(self, *, error: bool = False) -> None:
        self.error = error
        self.calls: list[str] = []

    def run_due(self, principal_id: str) -> PullReport:
        self.calls.append(principal_id)
        if self.error:
            raise RuntimeError("synthetic: never printed")
        return PullReport(due=1, counts={"pulled": 1})


def _run_reads(monkeypatch: pytest.MonkeyPatch, pull: _Pull | Exception) -> tuple[int, list[str]]:
    from apps import worker as worker_app

    def compose(*_args: object, **_kwargs: object) -> _Pull:
        if isinstance(pull, Exception):
            raise pull
        return pull

    monkeypatch.setattr(worker_app, "notebook_reads_pull", compose)
    return _run(monkeypatch, _ON, _Service())


def test_the_switch_composes_the_pull_step_under_the_notebook_lock(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from apps import worker as worker_app

    pull = _Pull()
    code, seen = _run_reads(monkeypatch, pull)
    assert (code, seen) == (0, [*_ALWAYS, "notebook_reads"])
    assert len(pull.calls) == 1
    step = worker_app.notebook_reads_step(pull, "prn_x", 3600)  # type: ignore[arg-type]
    assert step.lock_key == MEETING_NOTEBOOKS_LOCK_KEY
    lines = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert {"event": "notebook_reads.run", "due": 1, "counts": {"pulled": 1}} in lines


def test_a_raising_pull_is_one_closed_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _run_reads(monkeypatch, _Pull(error=True))
    assert code == 0
    out = capsys.readouterr().out
    assert '"run_failed": 1' in out and "synthetic" not in out


def test_a_misconfigured_workspace_disables_only_the_pull_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, seen = _run_reads(monkeypatch, FileWorkspaceRootError("synthetic"))
    assert (code, seen) == (0, [*_ALWAYS])
    assert '"notebook_reads.disabled"' in capsys.readouterr().out


def test_the_cli_refuses_a_database_it_was_not_told_about(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _env(monkeypatch, _ON)
    code = composition.main(
        ["pull", "mtg_Synthetic0001", "--remote-path", "/TBR/x", "--expected-database", "y"]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}


def test_the_cli_refuses_without_a_puller(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _env(monkeypatch, _DB)
    code = composition.main(
        ["pull", "mtg_Synthetic0001", "--remote-path", "/TBR/x", "--expected-database", "x"]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "puller_unconfigured"}

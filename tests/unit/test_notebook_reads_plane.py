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


def _run_reads(
    monkeypatch: pytest.MonkeyPatch,
    pull: _Pull | Exception,
    env: dict[str, str] = _ON,
) -> tuple[int, list[str]]:
    from apps import worker as worker_app

    def compose(*_args: object, **_kwargs: object) -> _Pull:
        if isinstance(pull, Exception):
            raise pull
        return pull

    monkeypatch.setattr(worker_app, "notebook_reads_pull", compose)
    return _run(monkeypatch, env, _Service())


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


_DAILY = "MY_PA_REPORT_NOTEBOOK_READS_ENABLED"
_MEETINGS = "MY_PA_NOTEBOOK_READS_ENABLED"


@pytest.mark.parametrize("meetings", [False, True])
@pytest.mark.parametrize("daily", [False, True])
@pytest.mark.parametrize("delivery", [False, True])
def test_the_daily_notebook_is_read_only_by_its_own_switch(
    monkeypatch: pytest.MonkeyPatch, meetings: bool, daily: bool, delivery: bool
) -> None:
    env = {**_ON, _MEETINGS: str(meetings).lower(), _DAILY: str(daily).lower()}
    if delivery:
        env |= {
            "MY_PA_REPORT_NOTEBOOKS_ENABLED": "true",
            "MY_PA_REPORT_NOTEBOOKS_FIRST_DAY": "2030-01-07",
            "MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER": "/Synthetic/Daily",
            "MY_PA_REPORT_NOTEBOOKS_REMOTE_FOLDER_ID": "synthetic-folder",
        }
    read = composition.notebook_read_settings(load_settings(env))
    assert (read.meetings, read.reports) == (meetings, daily)
    if not delivery:
        pull = _Pull()
        code, seen = _run_reads(monkeypatch, pull, {**env, "MY_PA_CYCLE_SCHEDULER_ENABLED": "true"})
        assert code == 0
        assert ("notebook_reads" in seen, len(pull.calls)) == (meetings or daily, meetings or daily)


def test_the_daily_switch_alone_starts_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    pull = _Pull()
    code, seen = _run_reads(monkeypatch, pull, {**_ON, _MEETINGS: "false", _DAILY: "true"})
    assert (code, "notebook_reads" in seen, len(pull.calls)) == (0, True, 1)


def test_the_daily_switch_is_off_by_default_and_checked_like_the_other() -> None:
    assert load_settings(_ON).report_notebook_reads_enabled is False
    with pytest.raises(SettingsError, match="RMAPI_CONFIG"):
        load_settings({**_DB, _DAILY: "true"})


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


def test_an_archive_past_the_total_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Corrective cycle 1, N6: the summed member sizes are bounded, not only each one."""
    from my_pa.application import meeting_notebook_reads as module
    from my_pa.domain.meeting.notebook_reads import NotebookFormatError
    from tests.notebook_reads_fixtures import rmdoc

    archive = rmdoc()
    sizes = sorted(len(data) for data in module._archive_members(archive).values())
    monkeypatch.setattr(module, "_MAX_ARCHIVE_BYTES", sum(sizes) - 1)
    monkeypatch.setattr(module, "_MAX_MEMBER_BYTES", sizes[-1])
    with pytest.raises(NotebookFormatError) as refused:
        module._archive_members(archive)
    assert refused.value.code == "archive_too_large"


def test_an_unexpected_error_logs_a_closed_code() -> None:
    """Corrective cycle 1, N7: a driver's own `.code` (e.g. `gkpj`) never reaches a log."""
    from my_pa.application.meeting_notebook_reads import _store_error_code

    class DriverError(Exception):
        code = "gkpj"

    assert _store_error_code(DriverError()) == "internal_error"

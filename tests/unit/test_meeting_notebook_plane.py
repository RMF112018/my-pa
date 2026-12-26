"""WP-RMNB N6: the notebook settings and the cycle-plane step (FAST, no database).

The step is default off; its settings are validated at startup; it composes
only behind `MY_PA_MEETING_NOTEBOOKS_ENABLED`; missing fonts refuse the plane;
a raising run is one closed counts-only line and never stops the plane.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from my_pa.application.meeting_notebook_delivery import NotebookRunReport
from my_pa.bootstrap import meeting_notebooks as composition
from my_pa.bootstrap.settings import SettingsError, load_settings
from my_pa.contracts.ports import FileWorkspaceRootError
from my_pa.infrastructure.jobs import cycle_scheduler
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    CYCLE_SCHEDULER_LOCK_KEY,
    CycleSchedulerRun,
)

_DB = {"MY_PA_DATABASE_URL": "postgresql+psycopg://someone@db.invalid:5432/x"}
_ON = {
    **_DB,
    "MY_PA_MEETING_NOTEBOOKS_ENABLED": "true",
    "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "/run/secrets/rmapi.conf",
    "MY_PA_FILES_WORKSPACE_ROOT": "/srv/w/mcp",
}


def test_defaults_are_off_and_the_spec_folders() -> None:
    settings = load_settings(_DB)
    assert settings.meeting_notebooks_enabled is False
    assert settings.meeting_notebooks_lead_minutes == 60
    assert settings.meeting_notebooks_remote_folder == "/TBR/TBR Meetings"
    assert settings.meeting_notebooks_standup_folder == "/TBR/TBR Standup"
    assert settings.meeting_notebooks_workspace_id == "mcp"
    assert settings.meeting_notebooks_standup_series_id == ""
    assert settings.meeting_notebooks_tick_budget_s == 90
    assert settings.meeting_notebooks_rmapi_timeout_s == 45
    assert settings.meeting_notebooks_replace_cutoff_minutes == 15


def test_enabled_settings_compose() -> None:
    series = {"MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID": "mser_Synthetic01"}
    settings = load_settings({**_ON, **series})
    notebook = composition.notebook_settings(settings)
    assert notebook.lead.total_seconds() == 3600
    # Still accepted (the standup signals fall back to it), but no notebook reads it.
    assert settings.meeting_notebooks_standup_series_id == "mser_Synthetic01"
    assert not hasattr(notebook, "standup_series_id") and not hasattr(notebook, "standup_folder")


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"MY_PA_MEETING_NOTEBOOKS_REMOTE_FOLDER": "TBR"}, "REMOTE_FOLDER"),
        ({"MY_PA_MEETING_NOTEBOOKS_REMOTE_FOLDER": "/TBR/../x"}, "REMOTE_FOLDER"),
        ({"MY_PA_MEETING_NOTEBOOKS_STANDUP_FOLDER": "/TBR//x"}, "STANDUP_FOLDER"),
        ({"MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": ""}, "RMAPI_CONFIG"),
        ({"MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "rmapi.conf"}, "RMAPI_CONFIG"),
        ({"MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID": "nope"}, "WORKSPACE_ID"),
        ({"MY_PA_MEETING_NOTEBOOKS_LEAD_MINUTES": "4"}, "lead"),
        ({"MY_PA_MEETING_NOTEBOOKS_LEAD_MINUTES": "241"}, "lead"),
        ({"MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID": "mtg_x"}, "standup"),
    ],
)
def test_bad_settings_refuse_at_startup(override: dict[str, str], message: str) -> None:
    with pytest.raises((SettingsError, ValueError)) as raised:
        load_settings({**_ON, **override})
    assert message.casefold() in str(raised.value).casefold()


def test_the_lock_key_is_distinct() -> None:
    assert composition.MEETING_NOTEBOOKS_LOCK_KEY not in (
        COMMS_INGEST_LOCK_KEY,
        CYCLE_SCHEDULER_LOCK_KEY,
    )


def test_missing_fonts_refuse_composition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(composition, "locate_fonts", lambda _dir: None)
    with pytest.raises(composition.NotebookCompositionError) as raised:
        composition.notebook_pdf(load_settings(_ON))
    assert raised.value.code == "fonts_missing"


# ---- the plane ---------------------------------------------------------------------------


class _Engine:
    def dispose(self) -> None:
        return None


class _Service:
    def __init__(self, *, error: bool = False, due: int = 2) -> None:
        self.error = error
        self.due = due
        self.calls: list[str] = []

    def run_due(self, principal_id: str) -> NotebookRunReport:
        self.calls.append(principal_id)
        if self.error:
            raise RuntimeError("synthetic: never printed")
        return NotebookRunReport(due=self.due, counts={"delivered": 1, "unchanged": 1})


def _env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in [key for key in os.environ if key.startswith("MY_PA_")]:
        monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


@contextmanager
def _held(*_args: object, **_kwargs: object) -> Iterator[bool]:
    yield True


def _run(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], service: _Service | Exception
) -> tuple[int, list[str]]:
    from apps import worker as worker_app

    _env(monkeypatch, env)
    seen: list[str] = []

    def compose(*_args: object, **_kwargs: object) -> _Service:
        if isinstance(service, Exception):
            raise service
        return service

    monkeypatch.setattr(worker_app, "create_database_engine", lambda *a, **k: _Engine())
    monkeypatch.setattr(worker_app, "meeting_notebook_delivery", compose)
    monkeypatch.setattr(worker_app, "_install_stop_handlers", lambda stop: None)
    monkeypatch.setattr(cycle_scheduler, "single_flight", _held)
    original = worker_app.run_scheduler_steps

    def capture(engine: object, *, steps: list[object], **kwargs: object) -> CycleSchedulerRun:
        seen.extend(step.name for step in steps)  # type: ignore[attr-defined]
        return original(engine, steps=steps, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_app, "run_scheduler_steps", capture)
    return worker_app.main(["run", "--plane", "cycles", "--once"]), seen


#: WP-LMR-1 (#421) composes its model-free purge step on every cycles plane run.
_ALWAYS: tuple[str, ...] = ("vector_index_purge",)


def test_the_switch_alone_composes_only_the_notebook_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _Service()
    code, seen = _run(monkeypatch, _ON, service)
    assert (code, seen) == (0, [*_ALWAYS, "meeting_notebooks"])
    assert len(service.calls) == 1
    lines = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert {
        "event": "meeting_notebooks.run",
        "due": 2,
        "counts": {"delivered": 1, "unchanged": 1},
    } in lines


def test_a_raising_run_is_one_closed_line_and_the_plane_carries_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _run(monkeypatch, _ON, _Service(error=True))
    assert code == 0
    out = capsys.readouterr().out
    assert '"run_failed": 1' in out and "synthetic" not in out


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (composition.NotebookCompositionError("fonts_missing"), "fonts_missing"),
        (FileWorkspaceRootError("synthetic"), "workspace_misconfigured"),
    ],
)
def test_a_composition_failure_disables_only_the_notebook_step(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    reason: str,
) -> None:
    """Review round 1, finding 10: one closed line, and the plane keeps running."""
    code, seen = _run(monkeypatch, _ON, error)
    assert (code, seen) == (0, [*_ALWAYS])  # the plane runs on without the notebook step
    lines = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert lines.count({"event": "meeting_notebooks.disabled", "reason": reason}) == 1


def test_off_by_default_refuses_the_plane(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, seen = _run(monkeypatch, _DB, _Service())
    assert (code, seen) == (2, [])
    assert capsys.readouterr().out == "plane cycles disabled\n"


def test_deliver_takes_recheck_and_defaults_to_off() -> None:
    """Round 3, N2: `notebooks deliver MEETING --recheck`."""
    parser = composition._parser()
    plain = parser.parse_args(["deliver", "mtg_Synthetic0001", "--expected-database", "x"])
    again = parser.parse_args(
        ["deliver", "mtg_Synthetic0001", "--expected-database", "x", "--recheck"]
    )
    assert (plain.recheck, again.recheck) == (False, True)

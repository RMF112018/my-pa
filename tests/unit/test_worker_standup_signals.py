"""WP-SUS-2: how the cycle worker runs the standup signal pass.

The pass rides the vector index step. What matters here is its isolation (a
failing pass never fails the step), its order (after the index and semantic
passes) and that its one line holds closed names and counts only.
"""

from __future__ import annotations

import json

import apps.worker as worker
import pytest

from my_pa.application.standup_signals import StandupSignalReport
from my_pa.bootstrap.settings import Settings

_URL = "postgresql+psycopg://my_pa@127.0.0.1:5432/my_pa"


class _Pass:
    def __init__(self, outcome: StandupSignalReport | Exception, order: list[str]) -> None:
        self._outcome = outcome
        self._order = order

    def sweep(self, principal_id: str) -> StandupSignalReport:
        self._order.append("standups")
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_the_pass_logs_versions_and_counts_only(capsys: pytest.CaptureFixture[str]) -> None:
    report = StandupSignalReport(
        rule_version="standup_signals_v1",
        prompt_version="sus-judge-v1",
        model="judge:test",
        counts={"items_read": 4, "runs_completed": 1},
    )
    worker._sweep_standups(_Pass(report, []), "prn_workerstandup001")  # type: ignore[arg-type]
    [line] = _lines(capsys)
    assert line == {
        "event": "standup_signals.run",
        "rule_version": "standup_signals_v1",
        "prompt_version": "sus-judge-v1",
        "model": "judge:test",
        "counts": {"items_read": 4, "runs_completed": 1},
    }


def test_a_failing_pass_logs_one_closed_line_and_raises_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    failing = _Pass(RuntimeError("transcript text and database details"), [])
    worker._sweep_standups(failing, "prn_workerstandup001")  # type: ignore[arg-type]
    [line] = _lines(capsys)
    assert line == {"event": "standup_signals.run", "counts": {"run_failed": 1}}


def test_the_pass_follows_the_index_pass_in_the_same_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    order: list[str] = []
    monkeypatch.setattr(worker, "_sweep_index", lambda sweep, principal: order.append("index"))
    report = StandupSignalReport("standup_signals_v1", "sus-judge-v1", "m", {})
    step = worker._vector_index_step(
        object(),  # type: ignore[arg-type]
        "prn_workerstandup001",
        900,
        None,
        _Pass(report, order),  # type: ignore[arg-type]
    )
    assert step.run_once()
    assert order == ["index", "standups"]
    capsys.readouterr()


def test_the_pass_requires_the_local_model() -> None:
    with pytest.raises(ValueError, match="MY_PA_STANDUP_SIGNALS_ENABLED requires"):
        Settings(database_url=_URL, standup_signals_enabled=True, local_model_enabled=False)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("standup_signals_project_map", "Residences", "PROJECT_MAP"),
        ("standup_signals_notebook_prefix", "../outside", "NOTEBOOK_PREFIX"),
    ],
)
def test_a_malformed_setting_is_refused(field: str, value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Settings(database_url=_URL, **{field: value})

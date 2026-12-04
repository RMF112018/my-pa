"""WP-CSIG: how the cycle worker runs the constraint signals sweep.

The sweep rides the communications poll step. What matters here is its isolation
and its bound: a failing sweep never fails the poll, a backlog is read in a
bounded number of full passes, and every line it logs holds closed names and
counts only.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

import apps.worker as worker
import pytest

from my_pa.application.constraint_signals import SWEEP_LIMIT, SignalSweepReport
from my_pa.domain.project_controls.signals import RULE_VERSION


class _Sweep:
    """A stand-in for `ConstraintSignalSweep` that answers from a script."""

    def __init__(self, *reports: Mapping[str, int] | Exception) -> None:
        self._reports = list(reports)
        self.calls = 0

    def sweep(self, principal_id: str) -> SignalSweepReport:
        self.calls += 1
        item = self._reports.pop(0) if self._reports else {}
        if isinstance(item, Exception):
            raise item
        return SignalSweepReport(rule_version=RULE_VERSION, counts=item)


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_a_pass_that_is_not_full_is_the_only_pass(capsys: pytest.CaptureFixture[str]) -> None:
    sweep = _Sweep({"messages_scanned": 12, "signals_created": 3})
    worker._sweep_signals(sweep, "prn_workersignal0001")  # type: ignore[arg-type]
    assert sweep.calls == 1
    [line] = _lines(capsys)
    assert line["event"] == "constraint_signals.sweep"
    assert line["counts"] == {"messages_scanned": 12, "signals_created": 3}


def test_a_full_pass_is_followed_by_another_until_one_is_not(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep(
        {"messages_scanned": SWEEP_LIMIT},
        {"notes_scanned": SWEEP_LIMIT},
        {"messages_scanned": 40},
    )
    worker._sweep_signals(sweep, "prn_workersignal0001")  # type: ignore[arg-type]
    assert sweep.calls == 3
    assert len(_lines(capsys)) == 3


def test_the_passes_are_capped(capsys: pytest.CaptureFixture[str]) -> None:
    sweep = _Sweep(*[{"messages_scanned": SWEEP_LIMIT}] * (worker.SIGNAL_SWEEP_PASSES + 5))
    worker._sweep_signals(sweep, "prn_workersignal0001")  # type: ignore[arg-type]
    assert sweep.calls == worker.SIGNAL_SWEEP_PASSES
    assert len(_lines(capsys)) == worker.SIGNAL_SWEEP_PASSES


def test_a_failing_sweep_logs_one_closed_line_and_raises_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep(RuntimeError("database says secret details"))
    worker._sweep_signals(sweep, "prn_workersignal0001")  # type: ignore[arg-type]
    [line] = _lines(capsys)
    assert line == {"event": "constraint_signals.sweep", "counts": {"run_failed": 1}}


def test_a_failure_after_a_full_pass_keeps_the_first_pass_logged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep({"messages_scanned": SWEEP_LIMIT}, RuntimeError("later"))
    worker._sweep_signals(sweep, "prn_workersignal0001")  # type: ignore[arg-type]
    lines = _lines(capsys)
    assert [line["counts"] for line in lines] == [
        {"messages_scanned": SWEEP_LIMIT},
        {"run_failed": 1},
    ]


def test_the_log_line_names_the_rule_version_and_never_an_identifier() -> None:
    fields = worker.constraint_signals_sweep_log_fields(
        SignalSweepReport(rule_version=RULE_VERSION, counts={"signals_created": 2})
    )
    assert set(fields) == {"event", "rule_version", "counts"}
    assert fields["rule_version"] == RULE_VERSION


def test_the_switch_defaults_off() -> None:
    from my_pa.bootstrap.settings import Settings

    assert Settings.model_fields["constraint_signals_enabled"].default is False

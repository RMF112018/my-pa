"""PREPLOOP WP3: how the cycle worker runs the prep extraction step.

Its own step, its own lock, its own interval; on only with both switches; a
failing pass is one closed line and never a failed step; the line holds the
judge model, the prompt version and closed counts only; the settings default
off with the documented budget and validate the window, zone and client map.
"""

from __future__ import annotations

import json

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.prep_extraction import DEFAULT_GAVE_UP_RETRY_HOURS, PrepExtractionReport
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.domain.meeting.prep_plan import DEFAULT_MAX_EXTRACTION_ATTEMPTS, MAX_JUDGE_CHUNKS
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    PREP_EXTRACTION_LOCK_KEY,
    PROJECT_REPORTS_POLL_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
)

PRINCIPAL = "prn_workerprep00001"
DATABASE = "postgresql+psycopg://user@db.invalid/my_pa"
URL = "http://100.64.0.1:11434"


class _Sweep:
    def __init__(self, outcome: PrepExtractionReport | Exception) -> None:
        self.outcome = outcome

    def sweep(self, principal_id: str) -> PrepExtractionReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_a_pass_logs_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    report = PrepExtractionReport("judge:1", "prep-extract-v1", {"records_extracted": 2})
    assert worker._sweep_prep_extraction(_Sweep(report), PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {
            "event": "prep_extraction.sweep",
            "model": "judge:1",
            "prompt_version": "prep-extract-v1",
            "systemic_failure": False,
            "counts": {"records_extracted": 2},
        }
    ]


def test_a_systemic_judge_fault_is_flagged_on_the_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D-1: `systemic_failure: true` with its closed reason."""
    report = PrepExtractionReport(
        "judge:1",
        "prep-extract-v1",
        {"systemic_failure": 1, "failures_uncounted": 2},
        systemic_failure=True,
        systemic_reason="model_call_failed",
    )
    assert worker._sweep_prep_extraction(_Sweep(report), PRINCIPAL) is True  # type: ignore[arg-type]
    (line,) = _lines(capsys)
    assert line["systemic_failure"] is True
    assert line["systemic_reason"] == "model_call_failed"


def test_a_failing_pass_is_one_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep(RuntimeError("private detail"))
    assert worker._sweep_prep_extraction(sweep, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [{"event": "prep_extraction.sweep", "counts": {"run_failed": 1}}]


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def test_the_step_runs_only_with_both_switches_under_its_own_lock() -> None:
    assert worker.prep_extraction_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]
    only_step = _settings(prep_extraction_enabled=True)
    assert worker.prep_extraction_steps(only_step, None, PRINCIPAL) == []  # type: ignore[arg-type]
    both = _settings(
        prep_extraction_enabled=True,
        local_model_enabled=True,
        local_model_url=URL,
        prep_extraction_interval_seconds=1200,
    )
    [step] = worker.prep_extraction_steps(both, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "prep_extraction"
    assert step.lock_key == PREP_EXTRACTION_LOCK_KEY
    assert PREP_EXTRACTION_LOCK_KEY not in {
        COMMS_INGEST_LOCK_KEY,
        PROJECT_REPORTS_POLL_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 1200


def test_the_settings_default_off_with_the_documented_budget() -> None:
    fields = Settings.model_fields
    assert fields["prep_extraction_enabled"].default is False
    assert fields["prep_extraction_interval_seconds"].default == 900
    assert fields["prep_extraction_max_calls"].default == 80
    assert fields["prep_extraction_daytime_max_calls"].default == 20
    assert fields["prep_extraction_max_seconds"].default == 600
    assert fields["prep_extraction_max_attempts"].default == DEFAULT_MAX_EXTRACTION_ATTEMPTS == 3
    assert (
        fields["prep_extraction_gave_up_retry_hours"].default == DEFAULT_GAVE_UP_RETRY_HOURS == 24
    )
    assert fields["prep_extraction_horizon_days"].default == 7
    assert fields["prep_extraction_window"].default == "20:00-06:00"
    assert fields["prep_extraction_timezone"].default == "America/New_York"
    assert fields["prep_client_platforms"].default == ""
    # The judge load at the defaults: 80 calls per 900 s pass is 320/h (PREPLOOP
    # WP4 lowered it from 120 so extraction plus grading stay within 500/h), and
    # the index step's ~240/h keeps the total under the ~800/h budget.
    per_hour = 3600 // 900 * fields["prep_extraction_max_calls"].default
    assert per_hour == 320
    assert per_hour + 240 < 800
    # S-2: a pass never exceeds its allowance, so the daytime load is at most
    # 20 calls per pass (80/h), and the off-hours allowance fits any one record.
    assert 3600 // 900 * fields["prep_extraction_daytime_max_calls"].default == 80
    assert fields["prep_extraction_max_calls"].default >= MAX_JUDGE_CHUNKS


@pytest.mark.parametrize(
    "values",
    [
        {"prep_extraction_window": "8pm-6am"},
        {"prep_extraction_timezone": "Mars/Olympus"},
        {"prep_client_platforms": "claude"},
        {"prep_client_platforms": "local=client"},
        {"prep_extraction_max_calls": 0},
        {"prep_extraction_max_attempts": 0},
        {"prep_extraction_max_attempts": 21},
        {"prep_extraction_gave_up_retry_hours": 0},
        {"prep_extraction_gave_up_retry_hours": 721},
    ],
)
def test_bad_settings_are_refused(values: dict[str, object]) -> None:
    with pytest.raises((SettingsError, ValidationError)):
        _settings(**values)

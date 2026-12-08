"""PREPLOOP WP4: how the cycle worker runs the prep grading step.

Its own step, its own lock, its own interval; on only with both switches; a
failing pass is one closed line and never a failed step; the line holds the
judge model, the prompt version and closed counts only; the settings default
off with the documented budget, and with grading on they refuse an
extraction-plus-grading worst case above 500 judge calls per hour.
"""

from __future__ import annotations

import json

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.prep_grading import DEFAULT_GRADING_MAX_ATTEMPTS, PrepGradingReport
from my_pa.bootstrap.settings import PREP_JUDGE_CALLS_PER_HOUR_CAP, Settings, SettingsError
from my_pa.domain.meeting.prep_review import (
    DEFAULT_LEASE_MINUTES,
    DEFAULT_REVIEW_DEADLINE_HOURS,
    GRADE_PROMPT_VERSION,
)
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    PREP_EXTRACTION_LOCK_KEY,
    PREP_GRADING_LOCK_KEY,
    PROJECT_REPORTS_POLL_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
)

PRINCIPAL = "prn_workerprepgrade01"
DATABASE = "postgresql+psycopg://user@db.invalid/my_pa"
URL = "http://100.64.0.1:11434"


class _Sweep:
    def __init__(self, outcome: PrepGradingReport | Exception) -> None:
        self.outcome = outcome

    def sweep(self, principal_id: str) -> PrepGradingReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def test_a_pass_logs_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    report = PrepGradingReport("judge:1", GRADE_PROMPT_VERSION, {"runs_graded": 2})
    assert worker._sweep_prep_grading(_Sweep(report), PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {
            "event": "prep_grading.sweep",
            "model": "judge:1",
            "prompt_version": "prep-grade-v1",
            "counts": {"runs_graded": 2},
        }
    ]


def test_a_failing_pass_is_one_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep(RuntimeError("private detail"))
    assert worker._sweep_prep_grading(sweep, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [{"event": "prep_grading.sweep", "counts": {"run_failed": 1}}]


def test_the_step_runs_only_with_both_switches_under_its_own_lock() -> None:
    assert worker.prep_grading_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]
    only_step = _settings(prep_grading_enabled=True)
    assert worker.prep_grading_steps(only_step, None, PRINCIPAL) == []  # type: ignore[arg-type]
    both = _settings(
        prep_grading_enabled=True,
        local_model_enabled=True,
        local_model_url=URL,
        prep_grading_interval_seconds=2400,
    )
    [step] = worker.prep_grading_steps(both, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "prep_grading"
    assert step.lock_key == PREP_GRADING_LOCK_KEY
    assert PREP_GRADING_LOCK_KEY not in {
        COMMS_INGEST_LOCK_KEY,
        PREP_EXTRACTION_LOCK_KEY,
        PROJECT_REPORTS_POLL_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 2400


def test_the_settings_default_off_with_the_documented_budget() -> None:
    fields = Settings.model_fields
    assert fields["prep_grading_enabled"].default is False
    assert fields["prep_grading_interval_seconds"].default == 1800
    assert fields["prep_grading_max_calls"].default == 90
    assert fields["prep_grading_daytime_max_calls"].default == 0
    assert fields["prep_grading_max_seconds"].default == 900
    assert fields["prep_grading_max_attempts"].default == DEFAULT_GRADING_MAX_ATTEMPTS == 3
    assert fields["prep_review_deadline_hours"].default == DEFAULT_REVIEW_DEADLINE_HOURS == 72
    assert fields["prep_review_lease_minutes"].default == DEFAULT_LEASE_MINUTES == 45
    # The judge load at the defaults, off-hours: extraction 80 per 900 s (320/h)
    # plus grading 90 per 1,800 s (180/h) is exactly the 500/h cap; with the
    # index step's ~240/h the total stays under the ~800/h budget.
    extraction = 3600 // 900 * fields["prep_extraction_max_calls"].default
    grading = 3600 // 1800 * fields["prep_grading_max_calls"].default
    assert (extraction, grading) == (320, 180)
    assert extraction + grading == PREP_JUDGE_CALLS_PER_HOUR_CAP == 500
    assert extraction + grading + 240 < 800
    # The defaults pass the combined check with grading on.
    _settings(prep_grading_enabled=True)


@pytest.mark.parametrize(
    "values",
    [
        # Off-hours: 81 extraction calls per 900 s is 324/h, + 180/h grading.
        {"prep_grading_enabled": True, "prep_extraction_max_calls": 81},
        {"prep_grading_enabled": True, "prep_grading_max_calls": 91},
        {"prep_grading_enabled": True, "prep_grading_interval_seconds": 1799},
        # Daytime: 20 per 900 s is 80/h; 211 grading calls per 1,800 s is 422/h.
        {"prep_grading_enabled": True, "prep_grading_daytime_max_calls": 211},
        {"prep_grading_max_calls": 0},
        {"prep_grading_max_attempts": 21},
        {"prep_review_deadline_hours": 0},
        {"prep_review_lease_minutes": 4},
    ],
)
def test_bad_settings_are_refused(values: dict[str, object]) -> None:
    with pytest.raises((SettingsError, ValidationError)):
        _settings(**values)


def test_the_combined_cap_applies_only_with_grading_on() -> None:
    """Off, extraction keeps its own bounds (PR-A's 120 still loads)."""
    _settings(prep_extraction_max_calls=120)
    with pytest.raises((SettingsError, ValidationError)):
        _settings(prep_extraction_max_calls=120, prep_grading_enabled=True)


def test_grading_refuses_an_allowance_below_the_longest_single_group_run() -> None:
    """B-4: with grading on, `MAX_CALLS` is at least `MAX_GRADE_CHUNKS` (60)."""
    from my_pa.domain.meeting.prep_review import MAX_GRADE_CHUNKS

    assert MAX_GRADE_CHUNKS == 60
    _settings(prep_grading_max_calls=59)  # off: not checked
    with pytest.raises((SettingsError, ValidationError), match="at least 60"):
        _settings(prep_grading_enabled=True, prep_grading_max_calls=59)
    _settings(prep_grading_enabled=True, prep_grading_max_calls=60)

"""PREPLOOP WP5/WP6: how the cycle worker runs the prep lessons step.

Its own step, its own lock, its own interval; on only with both switches; a
failing pass is one closed line and never a failed step; the line holds closed
counts only; the settings default off (the step and the apply switch) with the
documented budget, and with the step on they refuse a pass that cannot finish a
local model call, an embed allowance below one run's subjects, and an hourly
embed worst case above the step's own slice.
"""

from __future__ import annotations

import json

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.prep_lessons import PrepLessonsReport
from my_pa.bootstrap.settings import PREP_LESSON_EMBEDS_PER_HOUR_CAP, Settings
from my_pa.domain.meeting.prep_lessons import MAX_GAP_SUBJECTS
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    PREP_EXTRACTION_LOCK_KEY,
    PREP_GRADING_LOCK_KEY,
    PREP_LESSONS_LOCK_KEY,
    PROJECT_REPORTS_POLL_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
)

PRINCIPAL = "prn_workerpreplesson1"
DATABASE = "postgresql+psycopg://user@db.invalid/my_pa"
URL = "http://100.64.0.1:11434"


class _Sweep:
    def __init__(self, outcome: PrepLessonsReport | Exception) -> None:
        self.outcome = outcome

    def sweep(self, principal_id: str) -> PrepLessonsReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def test_a_pass_logs_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    report = PrepLessonsReport({"subjects_searched": 3, "lessons_created": 1})
    assert worker._sweep_prep_lessons(_Sweep(report), PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {"event": "prep_lessons.sweep", "counts": {"lessons_created": 1, "subjects_searched": 3}}
    ]


def test_a_failing_pass_is_one_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep(RuntimeError("private detail"))
    assert worker._sweep_prep_lessons(sweep, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [{"event": "prep_lessons.sweep", "counts": {"run_failed": 1}}]


def test_the_step_runs_only_with_both_switches_under_its_own_lock() -> None:
    assert worker.prep_lessons_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]
    only_step = _settings(prep_lessons_enabled=True)
    assert worker.prep_lessons_steps(only_step, None, PRINCIPAL) == []  # type: ignore[arg-type]
    both = _settings(
        prep_lessons_enabled=True,
        local_model_enabled=True,
        local_model_url=URL,
        prep_lessons_interval_seconds=2400,
    )
    [step] = worker.prep_lessons_steps(both, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "prep_lessons"
    assert step.lock_key == PREP_LESSONS_LOCK_KEY
    assert PREP_LESSONS_LOCK_KEY not in {
        COMMS_INGEST_LOCK_KEY,
        PREP_EXTRACTION_LOCK_KEY,
        PREP_GRADING_LOCK_KEY,
        PROJECT_REPORTS_POLL_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 2400


def test_the_settings_default_off_with_the_documented_budget() -> None:
    fields = Settings.model_fields
    assert fields["prep_lessons_enabled"].default is False
    assert fields["prep_lessons_apply"].default is False
    assert fields["prep_lessons_interval_seconds"].default == 1800
    assert fields["prep_lessons_max_embeds"].default == 20 == MAX_GAP_SUBJECTS
    assert fields["prep_lessons_daytime_max_embeds"].default == 0
    assert fields["prep_lessons_max_seconds"].default == 300
    assert fields["prep_lesson_ttl_days"].default == 90
    assert fields["prep_lesson_cap_per_scope"].default == 12
    assert fields["prep_lesson_revert_min_runs"].default == 3
    assert fields["prep_lesson_revert_metric_drop"].default == 0.15
    assert fields["prep_lesson_revert_useful_drop"].default == 1.0
    # No judge calls; its own embed slice: 20 per 1,800 s is 40/h under the 60/h cap.
    embeds = 3600 // 1800 * fields["prep_lessons_max_embeds"].default
    assert embeds == 40 < PREP_LESSON_EMBEDS_PER_HOUR_CAP == 60
    # The defaults pass with the step on.
    _settings(prep_lessons_enabled=True)


def test_with_the_step_on_a_pass_shorter_than_one_model_call_is_refused() -> None:
    """N-6: a pass must outlast the model timeout, or no call could finish."""
    with pytest.raises(ValidationError, match="MY_PA_PREP_LESSONS_MAX_SECONDS"):
        _settings(prep_lessons_enabled=True, prep_lessons_max_seconds=60)
    _settings(prep_lessons_max_seconds=60)  # off: not checked


def test_with_the_step_on_the_embed_allowance_covers_one_run_and_the_hourly_slice() -> None:
    with pytest.raises(ValidationError, match="at least 20"):
        _settings(prep_lessons_enabled=True, prep_lessons_max_embeds=MAX_GAP_SUBJECTS - 1)
    with pytest.raises(ValidationError, match="60 embed calls per hour"):
        _settings(prep_lessons_enabled=True, prep_lessons_max_embeds=40)
    with pytest.raises(ValidationError, match="60 embed calls per hour"):
        _settings(prep_lessons_enabled=True, prep_lessons_daytime_max_embeds=31)
    _settings(prep_lessons_enabled=True, prep_lessons_max_embeds=30)

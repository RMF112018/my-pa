"""WP-LMR-1: how the cycle worker runs the index sweep.

Its own step, its own lock, its own interval; a failing pass is one closed line
and never a failed step; the line holds the model, the chunking version and
closed counts only; the switch defaults off and needs a runtime URL.
"""

from __future__ import annotations

import json

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.embedding_sweep import IndexSweepReport
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    PROJECT_REPORTS_POLL_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
)

PRINCIPAL = "prn_workerindex0001"
DATABASE = "postgresql+psycopg://user@db.invalid/my_pa"


class _Sweep:
    def __init__(self, outcome: IndexSweepReport | Exception) -> None:
        self.outcome = outcome
        self.calls = 0

    def sweep(self, principal_id: str) -> IndexSweepReport:
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_a_pass_logs_one_closed_line_and_completes(capsys: pytest.CaptureFixture[str]) -> None:
    sweep = _Sweep(
        IndexSweepReport(model="m:1", chunking_version="chunks_v1", counts={"sources_indexed": 4})
    )
    assert worker._sweep_index(sweep, PRINCIPAL) is True  # type: ignore[arg-type]
    [line] = _lines(capsys)
    assert line == {
        "event": "vector_index.sweep",
        "model": "m:1",
        "chunking_version": "chunks_v1",
        "counts": {"sources_indexed": 4},
    }


def test_a_failing_pass_is_one_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep = _Sweep(RuntimeError("database says private things"))
    assert worker._sweep_index(sweep, PRINCIPAL) is True  # type: ignore[arg-type]
    [line] = _lines(capsys)
    assert line == {"event": "vector_index.sweep", "counts": {"run_failed": 1}}


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker._vector_index_step(_Sweep(RuntimeError()), PRINCIPAL, 600)  # type: ignore[arg-type]
    assert step.name == "vector_index"
    assert step.lock_key == VECTOR_INDEX_LOCK_KEY
    assert VECTOR_INDEX_LOCK_KEY not in {COMMS_INGEST_LOCK_KEY, PROJECT_REPORTS_POLL_LOCK_KEY}
    assert step.interval_seconds == 600


def test_the_switch_defaults_off_with_the_design_models() -> None:
    fields = Settings.model_fields
    assert fields["local_model_enabled"].default is False
    assert fields["local_model_embed_model"].default == "qwen3-embedding:0.6b"
    assert fields["local_model_judge_model"].default == "gpt-oss:20b"
    assert fields["local_model_judge_think"].default == "low"
    # P00-OD-006: captures and assertions stay out until the owner opts in.
    assert fields["local_model_index_captures"].default is False


def test_the_capture_gate_reaches_the_sweep() -> None:
    from sqlalchemy import create_engine

    from my_pa.bootstrap.local_model import index_sweep
    from my_pa.domain.search.semantic_sources import LOCAL_ONLY_GATED_KINDS

    engine = create_engine("sqlite://")
    for opted_in in (False, True):
        settings = Settings(
            database_url=DATABASE,
            local_model_enabled=True,
            local_model_url="http://100.64.0.9:11434",
            local_model_index_captures=opted_in,
        )
        sweep = index_sweep(settings, engine)
        assert (set(sweep._kinds) >= LOCAL_ONLY_GATED_KINDS) is opted_in
        assert (set(sweep._gated) == LOCAL_ONLY_GATED_KINDS) is not opted_in


def test_the_switch_needs_a_runtime_url() -> None:
    with pytest.raises((SettingsError, ValidationError), match="MY_PA_LOCAL_MODEL_URL"):
        Settings(database_url=DATABASE, local_model_enabled=True)
    settings = Settings(
        database_url=DATABASE, local_model_enabled=True, local_model_url="http://100.64.0.9:11434"
    )
    assert settings.local_model_enabled


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://user:pw@host:11434",
        "http://host:11434/api",
        "http://host:11434?x=1",
        "ftp://host",
        "http://",
    ],
)
def test_a_runtime_url_is_an_http_base_url(url: str) -> None:
    with pytest.raises((SettingsError, ValidationError), match="MY_PA_LOCAL_MODEL_URL"):
        Settings(database_url=DATABASE, local_model_url=url)

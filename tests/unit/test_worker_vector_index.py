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


def test_the_cycles_plane_purges_gated_rows_while_the_index_is_switched_off() -> None:
    from apps.worker import vector_index_steps
    from sqlalchemy import create_engine

    engine = create_engine("sqlite://")
    principal = "prn_workerpurge0001"

    def names(**overrides: object) -> list[str]:
        settings = Settings(database_url=DATABASE, **overrides)  # type: ignore[arg-type]
        return [step.name for step in vector_index_steps(settings, engine, principal)]

    url = "http://100.64.0.9:11434"
    assert names(local_model_enabled=True, local_model_url=url) == ["vector_index"]
    assert names() == ["vector_index_purge"]  # off, captures gate off: purge
    assert names(local_model_index_captures=True) == []  # off, gate on: nothing to purge
    [step] = vector_index_steps(Settings(database_url=DATABASE), engine, principal)
    assert step.lock_key == VECTOR_INDEX_LOCK_KEY


def test_a_failing_purge_never_fails_the_step(capsys: pytest.CaptureFixture[str]) -> None:
    from apps.worker import _purge_gated

    def broken(principal_id: str) -> object:
        raise RuntimeError("database gone")

    assert _purge_gated(broken, "prn_workerpurge0001") is True  # type: ignore[arg-type]
    assert '"run_failed": 1' in capsys.readouterr().out


def test_the_runtime_url_is_trimmed_once_for_validation_and_the_adapter() -> None:
    from my_pa.bootstrap.local_model import local_model

    settings = Settings(
        database_url=DATABASE,
        local_model_enabled=True,
        local_model_url="  http://100.64.0.9:11434 \n",
    )
    assert settings.local_model_url == "http://100.64.0.9:11434"
    assert local_model(settings)._base == "http://100.64.0.9:11434"


# --- WP-LMR-3: the semantic constraint signals pass rides the index step --------------


class _Semantic:
    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    def sweep(self, principal_id: str) -> object:
        self.calls.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_the_semantic_pass_follows_the_index_pass_under_the_same_lock(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from my_pa.application.constraint_semantic_signals import SemanticSignalReport

    index = _Sweep(IndexSweepReport(model="m:1", chunking_version="chunks_v1", counts={}))
    semantic = _Semantic(
        SemanticSignalReport(
            rule_version="semantic_v1",
            prompt_version="csig-judge-v2",
            model="judge:1",
            counts={"messages_judged": 3},
        )
    )
    step = worker._vector_index_step(index, PRINCIPAL, 900, semantic)  # type: ignore[arg-type]
    assert step.lock_key == VECTOR_INDEX_LOCK_KEY
    assert step.run_once() is True
    assert index.calls == 1 and semantic.calls == [PRINCIPAL]
    lines = _lines(capsys)
    assert [line["event"] for line in lines] == [
        "vector_index.sweep",
        "constraint_signals.semantic",
    ]
    assert lines[1] == {
        "event": "constraint_signals.semantic",
        "rule_version": "semantic_v1",
        "prompt_version": "csig-judge-v2",
        "model": "judge:1",
        "counts": {"messages_judged": 3},
    }


def test_a_failing_semantic_pass_is_one_line_and_never_fails_the_step(
    capsys: pytest.CaptureFixture[str],
) -> None:
    index = _Sweep(RuntimeError("index down"))
    semantic = _Semantic(RuntimeError("database says private things"))
    step = worker._vector_index_step(index, PRINCIPAL, 900, semantic)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert _lines(capsys)[-1] == {
        "event": "constraint_signals.semantic",
        "counts": {"run_failed": 1},
    }


def test_the_semantic_switch_defaults_off_and_needs_the_local_model() -> None:
    fields = Settings.model_fields
    assert fields["constraint_semantic_signals_enabled"].default is False
    assert fields["constraint_semantic_signals_max_messages"].default == 60
    assert fields["constraint_semantic_signals_max_seconds"].default == 240
    assert fields["constraint_semantic_signals_max_projects"].default == 8
    assert fields["constraint_semantic_signals_min_score"].default == 0.30
    with pytest.raises((SettingsError, ValidationError), match="MY_PA_LOCAL_MODEL_ENABLED"):
        Settings(database_url=DATABASE, constraint_semantic_signals_enabled=True)


def test_the_semantic_switch_composes_the_pass_into_the_index_step() -> None:
    from sqlalchemy import create_engine

    engine = create_engine("sqlite://")
    base = {
        "database_url": DATABASE,
        "local_model_enabled": True,
        "local_model_url": "http://100.64.0.9:11434",
    }
    for enabled in (False, True):
        settings = Settings(**base, constraint_semantic_signals_enabled=enabled)  # type: ignore[arg-type]
        [step] = worker.vector_index_steps(settings, engine, PRINCIPAL)
        assert step.name == "vector_index"
        cells = [cell.cell_contents for cell in step.run_once.__closure__ or ()]  # type: ignore[attr-defined]
        from my_pa.application.constraint_semantic_signals import SemanticSignalSweep

        found = [cell for cell in cells if isinstance(cell, SemanticSignalSweep)]
        assert bool(found) is enabled
        if found:
            assert found[0]._judge_model == "gpt-oss:20b"
            assert found[0]._budget.max_messages == 60
            assert found[0]._max_projects == 8
            assert found[0]._min_score == 0.30
    tuned = Settings(
        **base,  # type: ignore[arg-type]
        constraint_semantic_signals_enabled=True,
        constraint_semantic_signals_max_projects=3,
        constraint_semantic_signals_min_score=0.42,
    )
    [step] = worker.vector_index_steps(tuned, engine, PRINCIPAL)
    [sweep] = [
        cell.cell_contents
        for cell in step.run_once.__closure__ or ()  # type: ignore[attr-defined]
        if isinstance(cell.cell_contents, SemanticSignalSweep)
    ]
    assert (sweep._max_projects, sweep._min_score) == (3, 0.42)


def test_the_min_score_and_project_cap_read_their_environment_names() -> None:
    from my_pa.bootstrap.settings import load_settings

    environ = {
        "MY_PA_DATABASE_URL": DATABASE,
        "MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MIN_SCORE": "0.4",
        "MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_PROJECTS": "5",
    }
    settings = load_settings(environ)
    assert settings.constraint_semantic_signals_min_score == 0.4
    assert settings.constraint_semantic_signals_max_projects == 5
    for name, bad in (
        ("MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MIN_SCORE", "1.5"),
        ("MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_PROJECTS", "0"),
    ):
        with pytest.raises(SettingsError, match=name):
            load_settings({**environ, name: bad})

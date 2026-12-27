"""EIX-1: how the cycle worker runs the enrichment pass (PDI 7b).

The step runs under its own lock and interval, logs one counts-only line per
pass, and a failing pass is one closed line. The settings default off, bound
every budget, and the step needs the local-model runtime switch: there is no
other model to fall back to. The pass itself is covered with an in-memory queue
in `tests/unit/test_project_document_enrichment_service.py` and against a live
server in `tests/database/test_project_document_enrichment.py`.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.project_document_enrichment import EnrichmentReport
from my_pa.bootstrap.project_document_classification import PDI_CLASSIFICATION_LOCK_KEY
from my_pa.bootstrap.project_document_enrichment import (
    PDI_ENRICHMENT_LOCK_KEY,
    enrichment_settings,
    main,
)
from my_pa.bootstrap.project_document_extraction import PDI_EXTRACTION_LOCK_KEY
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workerpdienrich01"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
LOCAL: Final = {"local_model_enabled": True, "local_model_url": "http://127.0.0.1:9/"}


class _Enrichment:
    def __init__(self, outcome: EnrichmentReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> EnrichmentReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker.pdi_enrichment_step(  # type: ignore[arg-type]
        _Enrichment(EnrichmentReport()), PRINCIPAL, 1200
    )
    assert step.name == "pdi_enrichment"
    assert step.lock_key == PDI_ENRICHMENT_LOCK_KEY
    assert PDI_ENRICHMENT_LOCK_KEY not in {
        PDI_ADMISSION_LOCK_KEY,
        PDI_MIRROR_LOCK_KEY,
        PDI_EXTRACTION_LOCK_KEY,
        PDI_CLASSIFICATION_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 1200
    assert "pdi_enrichment" in worker.PDI_QUIET_STEPS


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    service = _Enrichment(EnrichmentReport(counts=Counter({"job_enriched": 3})))
    step = worker.pdi_enrichment_step(service, PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert service.principals == [PRINCIPAL]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert lines == [{"event": "pdi_enrichment.run", "counts": {"job_enriched": 3}}]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_enrichment_step(
        _Enrichment(RuntimeError("a private passage")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "pdi_enrichment.run", "counts": {"run_failed": 1}}
    ]


def test_the_settings_default_off_and_bounded() -> None:
    fields = Settings.model_fields
    defaults = {
        name: fields[f"pdi_enrichment_{name}"].default
        for name in (
            "enabled",
            "seconds",
            "max_documents",
            "max_calls",
            "max_seconds",
            "chunk_chars",
            "max_calls_per_document",
            "max_chunks_per_document",
            "num_ctx",
        )
    }
    assert defaults == {
        "enabled": False,
        "seconds": 300,
        "max_documents": 20,
        "max_calls": 60,
        "max_seconds": 900,
        "chunk_chars": 16_000,
        "max_calls_per_document": 12,
        "max_chunks_per_document": 400,
        "num_ctx": 16_384,
    }
    for name, value in (
        ("pdi_enrichment_seconds", 59),
        ("pdi_enrichment_chunk_chars", 3999),
        ("pdi_enrichment_max_calls", 0),
        ("pdi_enrichment_num_ctx", 1024),
    ):
        with pytest.raises(ValidationError):
            Settings(database_url=DATABASE, **{name: value})  # type: ignore[arg-type]


def test_the_step_needs_the_local_runtime_switch() -> None:
    with pytest.raises((SettingsError, ValidationError), match="LOCAL_MODEL_ENABLED"):
        Settings(database_url=DATABASE, pdi_enrichment_enabled=True)
    Settings(database_url=DATABASE, pdi_enrichment_enabled=True, **LOCAL)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"pdi_enrichment_max_calls": 5, "pdi_enrichment_max_calls_per_document": 6},
            "MAX_CALLS_PER_DOCUMENT",
        ),
        (
            {"pdi_enrichment_chunk_chars": 40_000, "pdi_enrichment_num_ctx": 16_384},
            "NUM_CTX",
        ),
        (
            {
                "pdi_enrichment_enabled": True,
                "pdi_enrichment_max_seconds": 120,
                "local_model_timeout_s": 60,
                **LOCAL,
            },
            "MAX_SECONDS",
        ),
    ],
    ids=["per_document_over_pass", "chunk_over_context", "pass_under_one_call"],
)
def test_the_budgets_must_be_consistent(overrides: dict[str, object], message: str) -> None:
    with pytest.raises((SettingsError, ValidationError), match=message):
        Settings(database_url=DATABASE, **overrides)  # type: ignore[arg-type]


def test_the_budgets_and_the_judge_model_reach_the_service() -> None:
    settings = Settings(
        database_url=DATABASE,
        local_model_timeout_s=45,
        pdi_enrichment_enabled=True,
        pdi_enrichment_max_documents=7,
        pdi_enrichment_chunk_chars=20_000,
        pdi_enrichment_num_ctx=24_576,
        **LOCAL,  # type: ignore[arg-type]
    )
    built = enrichment_settings(settings)
    assert built.max_documents == 7
    assert built.model_call_seconds == 45.0
    assert built.judge_model == settings.local_model_judge_model
    assert (built.chunk_chars, built.num_ctx) == (20_000, 24_576)


def test_a_write_refuses_a_mismatched_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", DATABASE)
    assert main(["run-once", "--expected-database", "not_my_pa"]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}


def test_a_pass_refuses_without_the_local_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", DATABASE)
    monkeypatch.delenv("MY_PA_LOCAL_MODEL_ENABLED", raising=False)
    assert main(["run-once", "--expected-database", "my_pa"]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "model_disabled"}

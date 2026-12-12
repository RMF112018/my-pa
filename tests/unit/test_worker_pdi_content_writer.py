"""WP-PDI-12: how the cycle worker runs the native CONTENT writer (PDI-PLAT-23).

The step runs under its own lock and interval, logs one counts-only line per
pass, and a failing pass is one closed line. The settings default off and bound
every budget. The pass itself is covered against a live server in
`tests/database/test_project_document_content_writer.py`.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.project_document_content_writer import WriterReport
from my_pa.bootstrap.project_document_classification import PDI_CLASSIFICATION_LOCK_KEY
from my_pa.bootstrap.project_document_content_writer import (
    PDI_CONTENT_WRITER_LOCK_KEY,
    content_writer_settings,
    main,
)
from my_pa.bootstrap.project_document_extraction import PDI_EXTRACTION_LOCK_KEY
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY
from my_pa.bootstrap.settings import Settings
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workerpdiwriter01"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"


class _Writer:
    def __init__(self, outcome: WriterReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> WriterReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker.pdi_content_writer_step(_Writer(WriterReport()), PRINCIPAL, 1200)  # type: ignore[arg-type]
    assert step.name == "pdi_content_writer"
    assert step.lock_key == PDI_CONTENT_WRITER_LOCK_KEY
    assert PDI_CONTENT_WRITER_LOCK_KEY not in {
        PDI_ADMISSION_LOCK_KEY,
        PDI_MIRROR_LOCK_KEY,
        PDI_EXTRACTION_LOCK_KEY,
        PDI_CLASSIFICATION_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 1200


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    service = _Writer(WriterReport(counts=Counter({"published": 1, "item_built": 3})))
    step = worker.pdi_content_writer_step(service, PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert service.principals == [PRINCIPAL]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert lines == [
        {"event": "pdi_content_writer.run", "counts": {"item_built": 3, "published": 1}}
    ]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_content_writer_step(
        _Writer(RuntimeError("a private passage")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "pdi_content_writer.run", "counts": {"run_failed": 1}}
    ]


def test_the_settings_default_off_and_bounded() -> None:
    fields = Settings.model_fields
    assert fields["pdi_content_writer_enabled"].default is False
    assert fields["pdi_content_writer_seconds"].default == 900
    assert fields["pdi_content_writer_max_documents"].default == 100
    assert fields["pdi_content_writer_max_bytes"].default == 64 * 1024 * 1024
    assert fields["pdi_content_writer_max_seconds"].default == 120
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_content_writer_seconds=59)
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_content_writer_max_documents=0)
    # A generation carries at most 5000 rows: an upsert and a supersede per document.
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_content_writer_max_documents=2_501)
    assert fields["pdi_content_writer_workspace_id"].default == "mcp"


def test_composition_refuses_a_byte_budget_admission_cannot_read_whole() -> None:
    settings = Settings(
        database_url=DATABASE,
        pdi_content_writer_max_bytes=64 * 1024 * 1024,
        pdi_admission_max_unit_bytes=100 * 1024 * 1024,
    )
    with pytest.raises(ValueError, match="half the admission unit budget"):
        content_writer_settings(settings)


def test_the_budgets_reach_the_service() -> None:
    settings = Settings(
        database_url=DATABASE,
        pdi_content_writer_max_documents=7,
        pdi_content_writer_max_bytes=2 * 1024 * 1024,
        pdi_content_writer_max_seconds=30,
    )
    built = content_writer_settings(settings)
    assert (built.max_documents, built.max_bytes, built.max_seconds) == (7, 2 * 1024 * 1024, 30.0)
    assert (built.workspace_id, built.max_unit_bytes, built.max_generations) == (
        "mcp",
        settings.pdi_admission_max_unit_bytes,
        settings.pdi_admission_content_generations_per_pass,
    )
    assert built.max_rows < built.max_delta_rows


def test_a_write_refuses_a_mismatched_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", DATABASE)
    assert main(["run-once", "--expected-database", "not_my_pa"]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}
    assert main(["enable", "--project-id", "prj_x0000001", "--expected-database", "nope"]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}

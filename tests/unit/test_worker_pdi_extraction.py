"""WP-PDI-10: how the cycle worker runs the extraction pass (PDI-PLAT-21).

The step runs under its own lock and interval, logs one counts-only line per
pass, and a failing pass is one closed line (never a traceback, never a crashed
plane). The settings default off and bound every budget. The pass itself is
covered against a live server in `tests/database/test_project_document_extraction.py`.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.project_document_extraction import ExtractionReport
from my_pa.bootstrap.project_document_extraction import (
    PDI_EXTRACTION_LOCK_KEY,
    extraction_settings,
)
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY
from my_pa.bootstrap.settings import Settings
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workerpdiextract01"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"


class _Extraction:
    def __init__(self, outcome: ExtractionReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> ExtractionReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker.pdi_extraction_step(_Extraction(ExtractionReport()), PRINCIPAL, 1200)  # type: ignore[arg-type]
    assert step.name == "pdi_extraction"
    assert step.lock_key == PDI_EXTRACTION_LOCK_KEY
    assert PDI_EXTRACTION_LOCK_KEY not in {
        PDI_ADMISSION_LOCK_KEY,
        PDI_MIRROR_LOCK_KEY,
        VECTOR_INDEX_LOCK_KEY,
    }
    assert step.interval_seconds == 1200


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    extraction = _Extraction(ExtractionReport(counts=Counter({"job_staged": 2, "pages": 9})))
    step = worker.pdi_extraction_step(extraction, PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert extraction.principals == [PRINCIPAL]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert lines == [{"event": "pdi_extraction.run", "counts": {"job_staged": 2, "pages": 9}}]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_extraction_step(
        _Extraction(RuntimeError("a private passage")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "pdi_extraction.run", "counts": {"run_failed": 1}}
    ]


def test_the_settings_default_off_and_bounded() -> None:
    fields = Settings.model_fields
    assert fields["pdi_extraction_enabled"].default is False
    assert fields["pdi_extraction_seconds"].default == 900
    assert fields["pdi_extraction_max_files"].default == 50
    assert fields["pdi_extraction_max_bytes"].default == 1024**3
    assert fields["pdi_extraction_max_pages"].default == 2000
    assert fields["pdi_extraction_max_ocr_pages"].default == 100
    assert fields["pdi_extraction_max_seconds"].default == 120
    assert fields["pdi_extraction_max_file_bytes"].default == 256 * 1024**2
    assert fields["pdi_extraction_paged_max_file_bytes"].default == 64 * 1024**3
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_extraction_paged_max_file_bytes=1024)
    assert fields["pdi_extraction_max_passage_chars"].default == 20_000
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_extraction_max_passage_chars=20_001)
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_extraction_max_seconds=0)


def test_the_budgets_reach_the_service_and_document_caps_never_exceed_the_pass() -> None:
    settings = Settings(
        database_url=DATABASE,
        pdi_extraction_max_files=3,
        pdi_extraction_max_pages=40,
        pdi_extraction_max_ocr_pages=5,
        pdi_extraction_max_document_pages=100,
        pdi_extraction_max_document_ocr_pages=50,
        pdi_extraction_max_passages=7,
        pdi_extraction_paged_max_file_bytes=8 * 1024**2,
    )
    built = extraction_settings(settings)
    assert (built.max_files, built.max_pages, built.max_ocr_pages) == (3, 40, 5)
    assert built.file_limit_for("pdf") == 8 * 1024**2
    limits = built.document_limits
    # OCR: never above a resumable document's share of a whole pass (ceil(0.5 * 5)).
    assert (limits.max_document_pages, limits.max_document_ocr_pages) == (40, 3)
    assert limits.max_passages == 7


def test_each_document_runs_in_a_bounded_child_process(tmp_path: Path) -> None:
    from my_pa.bootstrap.project_document_extraction import native_extractors
    from my_pa.infrastructure.document_extraction.isolated import IsolatedExtractors
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

    fields = Settings.model_fields
    assert fields["pdi_extraction_document_seconds"].default == 480
    assert fields["pdi_extraction_child_memory_mb"].default == 2048
    settings = Settings(
        database_url=DATABASE,
        pdi_extraction_document_seconds=30,
        pdi_extraction_ocr_timeout_seconds=20,
        pdi_extraction_child_memory_mb=512,
    )
    built = native_extractors(settings, ProtectedScratch(tmp_path / "s"))
    assert isinstance(built, IsolatedExtractors)
    assert built._child.seconds == 30.0
    assert built._child.memory_bytes == 512 * 1024 * 1024
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_extraction_document_seconds=0)
    # The last OCR page must fit: document seconds > OCR timeout + margin (60 + 2).
    with pytest.raises(ValidationError, match="DOCUMENT_SECONDS must exceed"):
        Settings(database_url=DATABASE, pdi_extraction_document_seconds=62)
    Settings(database_url=DATABASE, pdi_extraction_document_seconds=63)

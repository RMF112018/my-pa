"""WP-PDI-1: how the cycle worker runs the PDI admission pass (PDI-PLAT-03).

The step runs under its own lock and interval, logs one counts-only line per
pass, and a failing pass is one closed line (never a traceback, never a crashed
plane). The settings default off, at a 900-second poll, and refuse values out of
bounds. The pass itself is covered against a live server in
`tests/database/test_project_documents.py`.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.project_documents import AdmissionReport
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY, admission_settings
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.bootstrap.standup_snapshots import STANDUP_SNAPSHOTS_LOCK_KEY
from my_pa.infrastructure.jobs.cycle_scheduler import (
    PREP_EXTRACTION_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
)

PRINCIPAL: Final = "prn_workerpdiadmit01"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"


class _Admission:
    def __init__(self, outcome: AdmissionReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> AdmissionReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker.pdi_admission_step(_Admission(AdmissionReport(Counter())), PRINCIPAL, 1200)  # type: ignore[arg-type]
    assert step.name == "pdi_admission"
    assert step.lock_key == PDI_ADMISSION_LOCK_KEY
    assert PDI_ADMISSION_LOCK_KEY not in {
        VECTOR_INDEX_LOCK_KEY,
        PREP_EXTRACTION_LOCK_KEY,
        STANDUP_SNAPSHOTS_LOCK_KEY,
    }
    assert step.interval_seconds == 1200


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    admission = _Admission(AdmissionReport(Counter({"units": 2, "index_admitted": 1})))
    step = worker.pdi_admission_step(admission, PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert admission.principals == [PRINCIPAL]
    assert _lines(capsys) == [
        {"event": "pdi_admission.run", "counts": {"index_admitted": 1, "units": 2}}
    ]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_admission_step(
        _Admission(RuntimeError("a private path")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "pdi_admission.run", "counts": {"run_failed": 1}}
    ]


def test_the_settings_default_off_at_a_fifteen_minute_poll() -> None:
    fields = Settings.model_fields
    assert fields["pdi_admission_enabled"].default is False
    assert fields["pdi_admission_poll_seconds"].default == 900
    assert fields["pdi_admission_max_units"].default == 20
    assert fields["pdi_admission_max_artifact_bytes"].default == 128 * 1024 * 1024
    assert fields["pdi_admission_max_unit_bytes"].default == 512 * 1024 * 1024
    assert fields["pdi_admission_max_chain_depth"].default == 1024
    assert fields["pdi_admission_content_generations_per_pass"].default == 16
    # WP-PDI-20e corrective 2: the object bounds are settings, raised.
    assert fields["pdi_admission_max_passage_rows"].default == 1_000_000
    assert fields["pdi_admission_max_decompressed_bytes"].default == 512 * 1024 * 1024


def test_the_content_bounds_reach_the_admission_service() -> None:
    settings = Settings(
        database_url=DATABASE,
        pdi_admission_max_unit_bytes=2 * 1024 * 1024,
        pdi_admission_max_chain_depth=7,
        pdi_admission_content_generations_per_pass=3,
        pdi_admission_max_passage_rows=1234,
        pdi_admission_max_decompressed_bytes=3 * 1024 * 1024,
    )
    built = admission_settings(settings)
    assert built.max_unit_bytes == 2 * 1024 * 1024
    assert (built.content.max_chain_depth, built.content.generations_per_pass) == (7, 3)
    assert (built.content.max_passage_rows, built.content.max_decompressed_bytes) == (
        1234,
        3 * 1024 * 1024,
    )
    # The writer refuses by the same bounds before it builds (corrective 2).
    from my_pa.bootstrap.project_document_content_writer import content_writer_settings

    wide = settings.model_copy(update={"pdi_admission_max_unit_bytes": 512 * 1024 * 1024})
    assert content_writer_settings(wide).content_limits == admission_settings(wide).content
    assert content_writer_settings(wide).content_limits.max_passage_rows == 1234


@pytest.mark.parametrize(
    "values",
    [
        {"pdi_admission_poll_seconds": 10},
        {"pdi_admission_max_units": 0},
        {"pdi_admission_max_artifact_bytes": 10},
        {"pdi_admission_max_unit_bytes": 10},
        {"pdi_admission_max_chain_depth": 0},
        {"pdi_admission_content_generations_per_pass": 0},
        {"pdi_admission_max_passage_rows": 1_000_001},
        {"pdi_admission_max_decompressed_bytes": 2 * 1024**3},
    ],
)
def test_bad_settings_are_refused(values: dict[str, object]) -> None:
    with pytest.raises((SettingsError, ValidationError)):
        Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]

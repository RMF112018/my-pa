"""WP-PDI-9: how the cycle worker runs the mirror reconciliation pass (PDI-PLAT-20).

The step runs under its own lock and interval, logs one counts-only line per
pass, and a failing pass is one closed line (never a traceback, never a crashed
plane). The settings default off and bound every budget. The pass itself is
covered against a live server in `tests/database/test_project_document_mirror.py`.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

from my_pa.application.project_document_mirror import MirrorReport
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY, mirror_settings
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY
from my_pa.bootstrap.settings import Settings
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workerpdimirror01"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"


class _Mirrors:
    def __init__(self, outcome: MirrorReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> MirrorReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_the_step_has_its_own_lock_and_interval() -> None:
    step = worker.pdi_mirror_step(_Mirrors(MirrorReport()), PRINCIPAL, 1200)  # type: ignore[arg-type]
    assert step.name == "pdi_mirror"
    assert step.lock_key == PDI_MIRROR_LOCK_KEY
    assert PDI_MIRROR_LOCK_KEY not in {PDI_ADMISSION_LOCK_KEY, VECTOR_INDEX_LOCK_KEY}
    assert step.interval_seconds == 1200


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    mirrors = _Mirrors(MirrorReport(counts=Counter({"roots": 2, "hash_hashed": 5})))
    step = worker.pdi_mirror_step(mirrors, PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert mirrors.principals == [PRINCIPAL]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert lines == [{"event": "pdi_mirror.run", "counts": {"hash_hashed": 5, "roots": 2}}]


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_mirror_step(
        _Mirrors(RuntimeError("a private path")),  # type: ignore[arg-type]
        PRINCIPAL,
        900,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "pdi_mirror.run", "counts": {"run_failed": 1}}
    ]


def test_the_settings_default_off_and_bounded() -> None:
    fields = Settings.model_fields
    assert fields["pdi_mirror_reconcile_enabled"].default is False
    assert fields["pdi_mirror_reconcile_seconds"].default == 900
    assert fields["pdi_mirror_max_files_hashed"].default == 200
    assert fields["pdi_mirror_max_bytes_hashed"].default == 2 * 1024**3
    assert fields["pdi_mirror_max_seconds"].default == 120
    assert fields["pdi_mirror_max_file_bytes"].default == 4 * 1024**3
    assert fields["pdi_mirror_settle_seconds"].default == 300
    with pytest.raises(ValidationError):
        Settings(database_url=DATABASE, pdi_mirror_max_seconds=0)


def test_the_budgets_reach_the_service() -> None:
    settings = Settings(
        database_url=DATABASE,
        pdi_mirror_max_files_hashed=3,
        pdi_mirror_max_bytes_hashed=2 * 1024 * 1024,
        pdi_mirror_max_seconds=30,
        pdi_mirror_settle_seconds=0,
    )
    built = mirror_settings(settings)
    assert (built.max_files_hashed, built.max_bytes_hashed, built.max_seconds) == (
        3,
        2 * 1024 * 1024,
        30.0,
    )
    assert built.settle_seconds == 0

"""WP-PDI-7: how the cycle worker logs the relation pass (PDI-PLAT-18 telemetry).

The step runs under its own lock and interval, logs one counts-only line per
pass (ids, closed codes and counts; never a name, path or passage), and a
failing pass is one closed line, never a traceback or a crashed plane. The
pass itself is covered in `tests/database/test_project_document_relations.py`.
"""

from __future__ import annotations

import json
from typing import Final

import apps.worker as worker
import pytest

from my_pa.application.project_document_relations import PassReport
from my_pa.bootstrap.project_document_relations import PDI_RELATIONS_LOCK_KEY
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workerpdirelations01"
PROJECT: Final = "prj_workerpdirelations01"


class _Pass:
    def __init__(self, outcome: PassReport | Exception) -> None:
        self.outcome = outcome
        self.principals: list[str] = []

    def run(self, principal_id: str) -> PassReport:
        self.principals.append(principal_id)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_the_step_has_its_own_lock_and_interval() -> None:
    report = PassReport(outcome="unchanged", projects=0, counts={}, outcomes={}, dry_run=False)
    step = worker.pdi_relations_step(_Pass(report), PRINCIPAL, 3600)  # type: ignore[arg-type]
    assert step.name == "pdi_relations"
    assert step.lock_key == PDI_RELATIONS_LOCK_KEY
    assert PDI_RELATIONS_LOCK_KEY not in {PDI_ADMISSION_LOCK_KEY, VECTOR_INDEX_LOCK_KEY}
    assert step.interval_seconds == 3600


def test_a_pass_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    report = PassReport(
        outcome="derived",
        projects=1,
        counts={"relations": 4, "documents": 3},
        outcomes={PROJECT: "derived"},
        dry_run=False,
        project_counts={PROJECT: {"relations": 4}},
    )
    passes = _Pass(report)
    step = worker.pdi_relations_step(passes, PRINCIPAL, 3600)  # type: ignore[arg-type]
    assert step.run_once() is True
    assert passes.principals == [PRINCIPAL]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert len(lines) == 1
    line = lines[0]
    assert line["event"] == "pdi_relations.run"
    assert line["counts"] == {"documents": 3, "relations": 4}
    assert line["project_outcomes"] == {PROJECT: "derived"}
    assert set(line) == {
        "event",
        "outcome",
        "rules_version",
        "projects",
        "counts",
        "project_outcomes",
        "dry_run",
    }


def test_an_unreadable_unit_is_named_by_its_opaque_id(capsys: pytest.CaptureFixture[str]) -> None:
    """WP-PDI-24: a unit the rules could not read is named, never silent."""
    report = PassReport(
        outcome="done",
        projects=1,
        counts={"units_unreadable": 1},
        outcomes={PROJECT: "derived"},
        dry_run=False,
        unreadable={PROJECT: ("drive-x/item-y",)},
    )
    step = worker.pdi_relations_step(_Pass(report), PRINCIPAL, 3600)  # type: ignore[arg-type]
    assert step.run_once() is True
    (line,) = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x]
    assert line["unreadable"] == {PROJECT: ["drive-x/item-y"]}
    assert line["counts"] == {"units_unreadable": 1}


def test_a_failing_pass_is_one_closed_line(capsys: pytest.CaptureFixture[str]) -> None:
    step = worker.pdi_relations_step(
        _Pass(RuntimeError("Team/Bids/a private name.pdf")),  # type: ignore[arg-type]
        PRINCIPAL,
        3600,
    )
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "private" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {"event": "pdi_relations.run", "counts": {"run_failed": 1}}
    ]

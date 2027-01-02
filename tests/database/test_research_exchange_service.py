"""MPI-DDEP 08: a Meeting's prep whose research came through the exchange, by the plane's steps.

The researchers and the synthesizer are stand-ins that know only what is in the request's folder
and write only there. The controller, the owner and the reader keep their own logins
(`tests/ddep_joint/native.py`). People and projects are invented, and no email is sent.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from my_pa.application.joint_research import digest, stored
from my_pa.application.meeting_research_exchange import BRIEF_SCHEMA
from my_pa.application.prep_handover import Research
from my_pa.bootstrap.prep_notebooks import PrepPorts, compose_prep_notebooks
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    CLOSED,
    REQUEST,
    SUBJECTS,
    SYNTHESIS,
    Role,
    lane,
    taken,
)
from my_pa.infrastructure.persistence.prep_service import SqlResearchReturns
from my_pa.infrastructure.research_exchange_folder import WorkspaceExchange
from tests.database.test_prep_service import native, written
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.documents import plain
from tests.ddep_joint.invented import answer
from tests.ddep_joint.native import WORKER, NativeService
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.service import enroll
from tests.research_exchange_world import Mail

pytestmark = pytest.mark.database

FOLDER = "Synthetic/Exchange"
ON = {
    "research_exchange_enabled": True, "research_exchange_folder": FOLDER,
    "prep_wake_enabled": True, "prep_wake_host": "mail.invalid",
    "prep_wake_sender": "sender@mail.invalid", "prep_wake_recipient": "recipient@mail.invalid",
    "prep_wake_password_file": "/nonexistent/synthetic-password",
}  # fmt: skip


class Exchanged(NativeService):
    """Research is handed in by files in the request's folder, and in no other way."""

    mail: Mail
    held: str | None = None
    daily = True

    def ports(self) -> PrepPorts:
        self.mail = getattr(self, "mail", None) or Mail()
        return replace(super().ports(), role_sender=self.mail, daily_done=lambda: self.daily)

    def asked_in(self, run: WorkerRun) -> Path:
        (found,) = self._root().glob(f"*-{run.attempt}")
        return found

    def _root(self) -> Path:
        return Path(self.settings.files_workspace_root) / FOLDER

    def plane(self, *names: str) -> None:
        """The files on this disk have today's date, and the clock of the stage is invented:
        what stands in a folder that nobody has asked from yet is new to the cleaning step."""
        everything = WorkspaceExchange.everything

        def new(folder: WorkspaceExchange, request_id: str) -> dict[str, datetime]:
            return dict.fromkeys(everything(folder, request_id), self.comp.clock.now)

        with patch.object(WorkspaceExchange, "everything", new):
            super().plane(*names)

    def turn(self) -> dict[str, Any]:
        """One turn of the exchange, and what it came to."""
        assert self.parts.exchange is not None
        self.plane("prep_worker")
        tick = self.parts.run_exchange()
        assert tick is not None
        self.held = tick.held
        return dict(tick.did)

    def hand_in(self, run: WorkerRun, research: Research) -> None:
        folder = self.asked_in(run)
        for report in research.reports:
            role = Role(report["lane"])
            (folder / taken(role, 1)).write_text("{}")
            (folder / lane(role)).write_bytes(stored(report))
        document = None if research.document is None else json.loads(research.document)
        (folder / SYNTHESIS).write_bytes(stored(research.synthesis))
        brief = {"schema": BRIEF_SCHEMA, "document": document, "set_aside": research.set_aside}
        (folder / BRIEF).write_bytes(stored(brief))
        assert self.turn() == {"closed:handed_in": 1}


def exchanged(url: str, root: Path) -> Exchanged:
    of = native(url, root)
    stage = Exchanged.__new__(Exchanged)
    stage.__dict__.update(of.__dict__)
    stage.settings = of.settings.model_copy(update=ON)
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now)
    stage.new_process()
    return stage


def researching(stage: Exchanged) -> tuple[WorkerRun, dict[str, Any]]:
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.ask(stage.first, run)
    stage.plane("prep_worker")
    now = stage.run_at(WorkerStage.RESEARCHING)
    assert now is not None
    return now, request


def test_a_prep_is_written_from_research_that_came_through_the_folder(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    run, request = researching(stage)
    asked = {a["lane"] for topic in request["topics"] for a in topic["assignments"]}
    assert (stage.turn(), stage.held) == ({"wake": len(asked)}, None), stage.comp.clock.now
    assert set(stage.mail.sent) == {SUBJECTS[Role(name)] for name in asked}

    given = json.loads((stage.asked_in(run) / REQUEST).read_text())
    assert given["request"] == request
    assert set(given["roles"]) == asked
    # What a researcher copies into its record is what the checks ask for.
    assert given["link"]["request_pin"]["sha256"] == digest(request)
    assert given["link"]["parent_attempt_id"] == f"{run.job_id}#{run.attempt}"

    stage.research(stage.first, request, answer(stage.first, request), plain())
    stage.plane("prep_worker")
    done = stage.runs.of_job(run.job_id or "")[0]
    assert (done.outcome, done.reasons) == ("verified", ())
    assert written(stage)[:3] == (1, 1, 1)
    closed = json.loads((stage.asked_in(run) / CLOSED).read_text())
    assert closed["outcome"] == "handed_in"
    assert [stage.turn() for _ in range(2)] == [{"result_told": 1}, {}]


def test_nothing_is_handed_in_before_the_reader_has_opened_the_sources(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    monkeypatch.setattr(
        "my_pa.infrastructure.persistence.prep_service.SqlResearchRecords.kept_reads",
        lambda *_: (),
    )
    stage.new_process()
    run, request = researching(stage)
    stage.turn()
    with pytest.raises(AssertionError, match="waits"):
        stage.research(stage.first, request, answer(stage.first, request), plain())
    returns = SqlResearchReturns(stage.engines[WORKER], PRINCIPAL)
    assert returns.returned(run.job_id or "", run.attempt or 0) is None
    assert not (stage.asked_in(run) / CLOSED).exists()
    monkeypatch.undo()
    stage.new_process()
    assert stage.turn() == {"closed:handed_in": 1}
    assert returns.returned(run.job_id or "", run.attempt or 0) is not None


def test_a_request_waits_while_the_roles_belong_to_the_daily_briefing(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    researching(stage)
    stage.daily = False  # asked before its hours, and they begin
    assert (stage.turn(), stage.held, stage.mail.sent) == ({}, "daily_briefing", [])
    stage.daily = True
    assert "wake" in stage.turn()


def test_a_meeting_that_was_cancelled_wakes_nobody_any_more(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    researching(stage)
    assert stage.turn() and stage.mail.sent
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql(
            "UPDATE knowledge.meetings SET status = 'cancelled', cancelled_at = now(),"
            " version = version + 1"
        )
    seen: dict[str, int] = {}
    for _ in range(6):
        stage.comp.clock.now += 2 * MINUTE
        stage.plane("prep_dispatch")
        seen |= stage.turn()
        if "closed:not_wanted" in seen:
            break
    assert "closed:not_wanted" in seen
    laid = list(stage.mail.sent)
    stage.comp.clock.now += 10 * MINUTE
    assert stage.turn() == {}
    assert stage.mail.sent == laid


def test_a_lane_of_another_role_or_a_broken_file_is_not_handed_in(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    run, _ = researching(stage)
    stage.turn()
    folder = stage.asked_in(run)
    roles = json.loads((folder / REQUEST).read_text())["roles"]
    for name in roles:
        (folder / lane(Role(name))).write_text("not json")
    (folder / SYNTHESIS).write_text("{}")
    (folder / BRIEF).write_text("{}")
    assert stage.turn() == {"closed:malformed": 1}
    returns = SqlResearchReturns(stage.engines[WORKER], PRINCIPAL)
    assert returns.returned(run.job_id or "", run.attempt or 0) is None
    assert written(stage)[:3] == (0, 0, 0)


def test_a_role_that_does_not_come_is_told_once(cloned_database_url: str, tmp_path: Path) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    researching(stage)
    for _ in range(20):
        stage.turn()
        stage.comp.clock.now += MINUTE
    with stage.comp.engine.connect() as link:
        rows = link.exec_driver_sql("SELECT body FROM knowledge.prep_service_alerts").all()
    said = [row.body["content"] for row in rows]
    silent = [(one["role"], one["reason"]) for one in said if one["kind"] == "research_role_silent"]
    assert silent and len(silent) == len(set(silent))


@pytest.mark.parametrize("exchange", [False, True])
def test_the_wakes_share_the_list_of_refused_logins(
    cloned_database_url: str, tmp_path: Path, exchange: bool
) -> None:
    stage = exchanged(cloned_database_url, tmp_path)
    shared: list[Any] = []
    parts = compose_prep_notebooks(
        stage.settings.model_copy(update={"research_exchange_enabled": exchange}),
        stage.engines[WORKER], PRINCIPAL,
        ports=replace(stage.ports(), role_sender=None, refused=shared), log=stage.lines.append,
    )  # fmt: skip
    assert parts.desk is not None
    assert parts.desk._sender.refused is shared  # type: ignore[attr-defined]


def test_switched_off_there_is_no_exchange_and_no_folder(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    assert stage.parts.exchange is None
    assert "research_exchange" not in [step.name for step in stage.steps]
    assert not (Path(stage.settings.files_workspace_root) / FOLDER).exists()


def test_the_product_as_it_is_has_no_research_side_and_says_so(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    lines: list[dict[str, Any]] = []
    parts = compose_prep_notebooks(
        stage.settings.model_copy(update=ON), stage.comp.engine, PRINCIPAL,
        ports=PrepPorts(clock=stage.comp.clock), log=lines.append,  # type: ignore[arg-type]
    )  # fmt: skip
    assert parts.exchange is None and parts.desk is None
    assert lines == [{"event": "research_exchange.disabled", "reason": "no_prep_worker"}]

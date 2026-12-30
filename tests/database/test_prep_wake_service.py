"""The composed service wakes a worker by email: real parts, a mail server on this machine."""

from __future__ import annotations

import json
import time
from email import message_from_string
from pathlib import Path
from types import SimpleNamespace

import pytest
from apps.worker import prep_notebook_steps

from my_pa.application.prep_wake import WakeDesk
from my_pa.bootstrap import prep_notebooks
from my_pa.domain.meeting.prep_dispatch import JobState
from my_pa.infrastructure.prep_wake_mail import WAKE_SUBJECT
from tests.database.test_prep_notebook_service import service
from tests.database.test_prep_watch import before, dog, kinds
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.service import Service
from tests.unit.test_prep_wake import WAKE, finished
from tests.unit.test_prep_wake_mail import PASSWORD, FakeMailServer, certificate, server

__all__ = ["certificate", "server"]

pytestmark = pytest.mark.database


def switched_on(stage: Service, root: Path, fake: FakeMailServer) -> None:
    secret = root / "password"
    secret.write_text(PASSWORD)
    secret.chmod(0o600)
    mail = {**WAKE, "prep_wake_port": fake.port, "prep_wake_password_file": str(secret)}
    stage.settings = stage.settings.model_copy(update=mail)
    stage.new_process()


def turn(stage: Service, fake: FakeMailServer, mails: int) -> None:
    """One turn of the worker's own step. The mail leaves beside it, so it is waited for."""
    stage.plane("prep_dispatch")
    until = time.monotonic() + 15
    while len(fake.mailbox) < mails and time.monotonic() < until:
        time.sleep(0.02)
    assert len(fake.mailbox) == mails


def test_each_offer_sends_one_mail_and_a_silent_worker_is_told_once(
    cloned_database_url: str,
    tmp_path: Path,
    server: FakeMailServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(server.certificate))
    stage = service(cloned_database_url, tmp_path)
    assert stage.parts.desk is None  # off by default
    switched_on(stage, tmp_path, server)
    before(stage, 200)
    turn(stage, server, 1)
    mail = message_from_string(server.mailbox[0])
    assert mail["Subject"] == WAKE_SUBJECT
    (job,) = stage.comp.ledger.latest_revision(stage.first.meeting_id)[:1]
    assert (job.state, job.wakes) == (JobState.OFFERED, 1)
    assert mail.get_payload().strip() == f"wake={job.nonce}"
    assert stage.first.entry().title not in server.mailbox[0]
    turn(stage, server, 1)  # the offer stands, so nobody is woken again
    dog(stage).run()
    assert kinds(stage)["wake_unanswered"] == 0
    for mails in (2, 3):
        stage.comp.clock.now += 11 * MINUTE
        turn(stage, server, mails)
    for _ in range(2):
        dog(stage).run()
    assert kinds(stage)["wake_unanswered"] == 1
    lines = capsys.readouterr().out
    assert "prep_wake.sent" in lines and "example" not in lines and PASSWORD not in lines


def test_switched_on_later_it_wakes_as_often_and_calls_nobody_silent_before(
    cloned_database_url: str,
    tmp_path: Path,
    server: FakeMailServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(server.certificate))
    stage = service(cloned_database_url, tmp_path)
    # The account is all there and only the switch is off: nothing that could send is made.
    stage.settings = stage.settings.model_copy(update={**WAKE, "prep_wake_enabled": False})
    stage.new_process()
    assert stage.parts.desk is None
    before(stage, 200)
    for _ in range(4):
        stage.plane("prep_dispatch")
        stage.comp.clock.now += 11 * MINUTE
    (job,) = stage.comp.ledger.latest_revision(stage.first.meeting_id)[:1]
    assert (job.state, job.wakes) == (JobState.OFFERED, 0)
    switched_on(stage, tmp_path, server)
    dog(stage).run()
    assert kinds(stage)["wake_unanswered"] == 0
    for mails in range(1, 7):
        turn(stage, server, mails)
        stage.comp.clock.now += 11 * MINUTE
    capsys.readouterr()
    turn(stage, server, 6)
    assert '"not_woken": {"wake_limit": 1}' in capsys.readouterr().out


def test_after_a_wrong_password_every_wake_is_still_there(
    cloned_database_url: str,
    tmp_path: Path,
    server: FakeMailServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(server.certificate))
    server.fault = "login"
    stage = service(cloned_database_url, tmp_path)
    switched_on(stage, tmp_path, server)
    before(stage, 200)

    used: list[WakeDesk] = []
    emit = WakeDesk.emit

    def noted(desk: WakeDesk, nonce: str) -> None:
        used.append(desk)  # the plane's own desk; `stage.parts` has another one
        emit(desk, nonce)

    monkeypatch.setattr(WakeDesk, "emit", noted)

    def step() -> None:
        stage.plane("prep_dispatch")
        finished(used[-1])
        stage.comp.clock.now += 11 * MINUTE

    for _ in range(8):
        step()
    assert sum(line.startswith("AUTH") for _, line in server.said) == 1
    dog(stage).run()
    assert (kinds(stage)["wake_not_sent"], kinds(stage)["wake_unanswered"]) == (1, 0)
    server.fault = ""
    (tmp_path / "password").write_text("synthetic-second")
    for _ in range(6):
        step()
    assert len(server.mailbox) == 6
    # Nobody answered those. The operator repairs what should have, and wakes them again.
    monkeypatch.setattr(prep_notebooks, "load_settings", lambda: stage.settings)
    monkeypatch.setattr(
        prep_notebooks, "create_database_engine", lambda *_, **__: stage.comp.engine
    )
    monkeypatch.setattr(stage.comp.engine, "dispose", lambda: None)
    owner = SimpleNamespace(principal_id=PRINCIPAL)
    monkeypatch.setattr(prep_notebooks, "local_principal", lambda: owner)
    capsys.readouterr()
    assert prep_notebooks.main(["wake-again"]) == 0
    assert json.loads(capsys.readouterr().out) == {"woken_again": 1}
    step()
    assert len(server.mailbox) == 7


def test_a_wake_without_the_dispatcher_is_said_and_sends_nothing(
    cloned_database_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = service(cloned_database_url, tmp_path)
    settings = stage.settings.model_copy(update={**WAKE, "prep_dispatch_enabled": False})
    assert prep_notebook_steps(settings, stage.comp.engine, PRINCIPAL) == []
    assert json.loads(capsys.readouterr().out) == {
        "event": "prep_wake.idle", "reason": "dispatcher_off"
    }  # fmt: skip


def test_an_account_that_cannot_wake_anybody_stops_no_step(
    cloned_database_url: str, tmp_path: Path, server: FakeMailServer
) -> None:
    stage = service(cloned_database_url, tmp_path)
    stage.settings = stage.settings.model_copy(update={"prep_wake_recipient": "w@sender.example"})
    stage.settings = stage.settings.model_copy(update={"prep_wake_sender": "w+a@sender.example"})
    stage.settings = stage.settings.model_copy(
        update={"prep_wake_enabled": True, "prep_wake_host": "127.0.0.1"}
    )
    stage.new_process()
    assert stage.parts.desk is None and "prep_dispatch" in {step.name for step in stage.steps}
    assert {"event": "prep_wake.disabled", "reason": "account_refused"} in stage.lines
    before(stage, 200)
    stage.plane("prep_dispatch")
    (job,) = stage.comp.ledger.latest_revision(stage.first.meeting_id)[:1]
    assert job.state is JobState.OFFERED and server.mailbox == []

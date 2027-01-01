"""The wake desk: a wake is sent beside the plane, and the settings that switch it on."""

from __future__ import annotations

import base64
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from email import message_from_string
from pathlib import Path

import pytest
from pydantic import ValidationError

from my_pa.application.prep_wake import WakeDesk
from my_pa.application.prep_watchdog import WatchedMeeting, judge
from my_pa.bootstrap import prep_notebooks
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.domain.meeting.prep_alert import AlertKind
from my_pa.domain.meeting.prep_dispatch import JobEvent, JobState, WakeNotSentError
from my_pa.infrastructure.prep_wake_mail import WAKE_SUBJECT
from tests.unit.test_prep_dispatch import MINUTE, MONDAY_8, World, meeting
from tests.unit.test_prep_wake_mail import PASSWORD, FakeMailServer, certificate, server

__all__ = ["certificate", "server"]

URL = "postgresql+psycopg://nobody@localhost/my_pa_none"
TTL = timedelta(minutes=10)
WAKE = {
    "prep_wake_enabled": True, "prep_wake_host": "127.0.0.1",
    "prep_wake_sender": "wake@sender.example", "prep_wake_recipient": "worker@mailbox.example",
    "prep_wake_password_file": "/nonexistent/password",
}  # fmt: skip


class Slow:
    """A mail server that answers only when it is let."""

    def __init__(self) -> None:
        self.go, self.begun = threading.Event(), threading.Event()
        self.sent: list[str] = []
        self.subjects: list[str] = []
        self.error: Exception | None = None

    def emit(self, nonce: str, *subject: str) -> None:
        self.subjects += subject
        self.begun.set()
        assert self.go.wait(20)
        if self.error is not None:
            raise self.error
        self.sent.append(nonce)


def finished(desk: WakeDesk) -> None:
    """Every wake was dealt with. A desk whose thread died fails here and does not hang."""
    waiter = threading.Thread(target=desk.finish, daemon=True)
    waiter.start()
    waiter.join(20)
    assert not waiter.is_alive()


def test_a_slow_server_holds_up_nobody_and_each_wake_is_sent_once_in_order() -> None:
    slow = Slow()
    desk = WakeDesk(slow, TTL)
    for word in ("a", "b", "c"):
        desk.emit(word)  # returns although the server has not answered the first one
    assert slow.begun.wait(20) and slow.sent == [] and desk.outcomes() == {}
    slow.go.set()
    finished(desk)
    assert slow.sent == ["a", "b", "c"]
    assert (desk.outcomes(), desk.outcomes()) == ({"sent": 3}, {})


def test_a_desk_passes_on_whom_a_wake_is_for() -> None:
    slow = Slow()
    slow.go.set()
    desk = WakeDesk(slow, TTL)
    desk.emit("a", "MYPA-PREP-DOCUMENTS")
    desk.emit("b")
    finished(desk)
    assert (slow.sent, slow.subjects) == (["a", "b"], ["MYPA-PREP-DOCUMENTS"])


@pytest.mark.parametrize(
    ("error", "word"),
    [(WakeNotSentError("login_refused"), "login_refused"), (RuntimeError("detail"), "failed")],
)
def test_a_failure_is_a_closed_word_and_the_next_wake_goes_out(error: Exception, word: str) -> None:
    slow = Slow()
    slow.go.set()
    slow.error = error
    desk = WakeDesk(slow, TTL)
    desk.emit("a")
    finished(desk)
    slow.error = None
    desk.emit("b")
    finished(desk)
    assert (slow.sent, desk.outcomes()) == (["b"], {word: 1, "sent": 1})


def test_a_wake_whose_offer_has_lapsed_is_not_sent() -> None:
    slow, now = Slow(), [0.0]
    desk = WakeDesk(slow, TTL, monotonic=lambda: now[0])
    desk.emit("a")
    assert slow.begun.wait(20)
    desk.emit("b")
    now[0] = TTL.total_seconds()
    slow.go.set()
    finished(desk)
    assert (slow.sent, desk.outcomes()) == (["a"], {"sent": 1, "too_late": 1})


def test_only_what_certainly_did_not_go_out_is_given_back_once() -> None:
    slow = Slow()
    slow.go.set()
    desk = WakeDesk(slow, TTL)
    for word, error in (
        ("a", None),
        ("b", WakeNotSentError("login_refused")),
        ("c", WakeNotSentError("send_unconfirmed", maybe_sent=True)),
        ("d", RuntimeError("detail")),
    ):
        slow.error = error
        desk.emit(word)
        finished(desk)
    assert (desk.unsent(), desk.unsent()) == ({"b": "login_refused"}, {})


def test_a_thread_that_could_not_start_is_started_by_the_next_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = Slow()
    slow.go.set()
    desk = WakeDesk(slow, TTL)

    def none_left(_: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", none_left)
        with pytest.raises(WakeNotSentError, match="no_thread"):
            desk.emit("a")
    desk.emit("b")
    finished(desk)
    assert slow.sent == ["b"]  # and nothing of the first one is left behind


def _kinds(now: datetime = MONDAY_8 - 200 * MINUTE, **job: object) -> dict[AlertKind, str]:
    """What the watchdog says of the wakes of one job, and under which id."""
    world = World()
    world.source.put(meeting(1))
    world.at(MONDAY_8 - 240 * MINUTE)
    seen = WatchedMeeting(
        entry=meeting(1), enrolled=True, older_step=False, wakes=True,
        jobs=[replace(world.job(1), **job)],  # type: ignore[arg-type]
    )  # fmt: skip
    wakes = (AlertKind.WAKE_UNANSWERED, AlertKind.WAKE_NOT_SENT)
    return {a.kind: a.of for a in judge(seen, world.policy, now) if a.kind in wakes}


def _events(*reasons: str, state: JobState = JobState.OFFERED) -> tuple[JobEvent, ...]:
    return tuple(JobEvent(MONDAY_8, state, reason, 0) for reason in reasons)


def test_the_third_silent_wake_is_told_and_not_the_second() -> None:
    assert _kinds(wakes=2) == {}
    assert list(_kinds(wakes=3)) == [AlertKind.WAKE_UNANSWERED]


@pytest.mark.parametrize("state", [JobState.CLAIMED, JobState.VERIFIED, JobState.HELD])
def test_a_job_that_is_not_waiting_is_not_called_silent(state: JobState) -> None:
    lost = _events(*["wake_not_sent:login_paused"] * 3)
    assert _kinds(wakes=6, state=state, events=lost) == {}


def test_a_silence_keeps_its_id_until_a_release_begins_another() -> None:
    first = _kinds(wakes=3)
    assert first == _kinds(MONDAY_8 - 100 * MINUTE, wakes=6)
    again = _kinds(wakes=3, events=_events("released:operator:wake-again"))
    assert again.keys() == first.keys() and again != first


def test_wakes_that_did_not_go_out_are_told_until_an_answer_or_a_release() -> None:
    lost = _events(*["wake_not_sent:server_unreachable"] * 3)
    assert list(_kinds(wakes=0, events=lost)) == [AlertKind.WAKE_NOT_SENT]
    assert _kinds(wakes=0, events=lost[:2]) == {}
    assert _kinds(events=(*lost, *_events("released:operator:wake-again")), wakes=0) == {}
    assert _kinds(events=(*lost, *_events("claimed", state=JobState.CLAIMED)), wakes=0) == {}


def test_when_too_many_wait_the_dispatcher_is_told() -> None:
    slow = Slow()
    desk = WakeDesk(slow, TTL, most=1)
    desk.emit("a")
    assert slow.begun.wait(20)
    desk.emit("b")
    with pytest.raises(WakeNotSentError, match="too_many_waiting"):
        desk.emit("c")
    slow.go.set()
    finished(desk)
    assert slow.sent == ["a", "b"]


@pytest.mark.parametrize(
    "missing",
    [
        {"prep_wake_host": ""}, {"prep_wake_sender": " "}, {"prep_wake_recipient": ""},
        {"prep_wake_password_file": ""}, {"prep_wake_password_file": "password"},
        {"prep_wake_port": 0},
        {"prep_wake_host": "mail.example:587"}, {"prep_wake_sender": " wake@sender.example"},
        {"prep_wake_recipient": "wake+x@sender.example"},
    ],
)  # fmt: skip
def test_a_switch_that_lacks_something_refuses_the_settings(missing: dict[str, object]) -> None:
    Settings(database_url=URL, **WAKE)  # type: ignore[arg-type]
    with pytest.raises(ValidationError) as refused:
        Settings(database_url=URL, **{**WAKE, **missing})  # type: ignore[arg-type]
    said = str(refused.value).upper()
    name = next(iter(missing)).upper()
    assert name in said or f"_{name.removeprefix('PREP_WAKE_')}" in said.split(":")[0]


def test_it_is_off_by_default_and_no_address_is_shown() -> None:
    assert not Settings(database_url=URL).prep_wake_enabled
    shown = repr(Settings(database_url=URL, **WAKE))  # type: ignore[arg-type]
    assert "example" not in shown and "/nonexistent" not in shown


def _command(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *more: str,
    **changes: object,
) -> tuple[int, dict[str, object]]:
    settings = Settings(database_url=URL, **{**WAKE, **changes})  # type: ignore[arg-type]
    monkeypatch.setattr(prep_notebooks, "load_settings", lambda: settings)
    code = prep_notebooks.main(["wake-test", *more])
    said = capsys.readouterr()
    assert "example" not in said.out + said.err and PASSWORD not in said.out + said.err
    return code, json.loads(said.out)


def test_an_operator_can_send_one_wake_without_a_job(
    server: FakeMailServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = tmp_path / "password"
    secret.write_text(PASSWORD)
    secret.chmod(0o600)
    monkeypatch.setenv("SSL_CERT_FILE", str(server.certificate))
    of = {"prep_wake_port": server.port, "prep_wake_password_file": str(secret)}
    code, said = _command(monkeypatch, capsys, **of)
    (text,) = server.mailbox
    assert (code, said["sent"]) == (0, True) and f"wake={said['word']}" in text
    assert message_from_string(text)["Subject"] == WAKE_SUBJECT
    code, said = _command(monkeypatch, capsys, "--role", "KNOWLEDGE_CAPTURE", **of)
    role = message_from_string(server.mailbox[1])
    assert (code, said["sent"], role["Subject"]) == (0, True, "MYPA-RESEARCH-KNOWLEDGE")
    secret.chmod(0o644)
    refused = _command(monkeypatch, capsys, **of)
    assert refused == (1, {"sent": False, "reason": "password_file_not_private"})
    off = _command(monkeypatch, capsys, **of, prep_wake_enabled=False)
    assert off == (1, {"sent": False, "reason": "switched_off"})
    assert len(server.mailbox) == 2
    other = _command(monkeypatch, capsys, "--role", "BRIEFING", **of, prep_wake_enabled=False)
    assert other == off  # the notebook's producer is a task like the others
    # The login is the setting's own when there is one, and else the sender.
    server.said.clear()
    assert _command(monkeypatch, capsys, **of)[0] == 1
    secret.chmod(0o600)
    for name in ("other-login", ""):
        assert _command(monkeypatch, capsys, **of, prep_wake_username=name)[0] == 0
    said_names = [
        base64.b64decode(line.split(" ")[-1]).decode().split("\0")[1]
        for _, line in server.said
        if line.startswith("AUTH")
    ]
    assert said_names == ["other-login", "wake@sender.example"]
    server.fault = "silent"
    code, said = _command(monkeypatch, capsys, **of)
    assert (code, said["sent"], said["reason"]) == (1, None, "send_unconfirmed")
    assert said["word"]  # to look for in the mailbox


def test_the_settings_error_names_the_setting_and_not_its_value() -> None:
    with pytest.raises((ValidationError, SettingsError)) as refused:
        Settings(database_url=URL, **{**WAKE, "prep_wake_password_file": "secret-place"})  # type: ignore[arg-type]
    assert "MY_PA_PREP_WAKE_PASSWORD_FILE" in str(refused.value)

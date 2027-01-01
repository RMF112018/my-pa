"""The briefing's start on the plane: its switch, its step, its messages (FAST, no database).

The mail server is the preparation's stand-in on this machine. No real account exists here.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, date, datetime, time, timedelta
from email import message_from_string
from pathlib import Path
from time import sleep

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from my_pa.application import daily_start
from my_pa.application.daily_calendar import CalendarSyncs
from my_pa.application.daily_open_work import Folder
from my_pa.application.daily_start import DailyStart, DailyStartRun
from my_pa.application.prep_wake import WakeDesk
from my_pa.bootstrap import daily_start as composition
from my_pa.bootstrap import prep_notebooks
from my_pa.bootstrap.prep_notebooks import PrepPorts, wake_mail
from my_pa.bootstrap.settings import Settings, SettingsError, load_settings
from my_pa.contracts.ports import FileWorkspaceRootError
from my_pa.domain.meeting.prep_dispatch import WakeNotSentError
from my_pa.domain.meeting.research_exchange import SUBJECTS as ROLE_SUBJECTS
from my_pa.domain.meeting.research_exchange import Role
from my_pa.domain.reports.daily_start import SourceState, Stage, Window
from my_pa.infrastructure.prep_wake_mail import WAKE_SUBJECT, RefusedLogin, SmtpWakeEmitter
from tests.unit import test_meeting_notebook_plane as plane
from tests.unit.test_prep_wake import finished
from tests.unit.test_prep_wake_mail import PASSWORD, FakeMailServer, certificate, server

__all__ = ["certificate", "server"]

CODE = "a-code-of-24-characters-"
_ON = {
    "MY_PA_DATABASE_URL": "postgresql+psycopg://someone@db.invalid:5432/x",
    "MY_PA_FILES_WORKSPACE_ROOT": "/srv/w/mcp",
    "MY_PA_DAILY_START_ENABLED": "true",
    "MY_PA_DAILY_START_FIRST_DAY": "2027-02-09",
    "MY_PA_PREP_WAKE_HOST": "127.0.0.1",
    "MY_PA_PREP_WAKE_SENDER": "wake@sender.example",
    "MY_PA_PREP_WAKE_RECIPIENT": "worker@mailbox.example",
    "MY_PA_PREP_WAKE_PASSWORD_FILE": "/nonexistent/password",
}


def _settings(**changes: str) -> Settings:
    return load_settings(_ON | {f"MY_PA_{name}": value for name, value in changes.items()})


def test_it_is_off_by_default_and_does_not_need_the_preparation_s_switch() -> None:
    off = load_settings({"MY_PA_DATABASE_URL": _ON["MY_PA_DATABASE_URL"]})
    assert (off.daily_start_enabled, off.daily_start_first_day) == (False, None)
    on = _settings()
    assert on.daily_start_first_day == date(2027, 2, 9)
    assert on.daily_start_window() == Window(time(3, 0), time(4, 0))
    moved = _settings(DAILY_START_EARLIEST="03:15", DAILY_START_LATEST="04:30")
    assert moved.daily_start_window() == Window(time(3, 15), time(4, 30))
    # Nothing may be left out unless the owner says so, and never the mail.
    assert on.daily_start_families_without() == frozenset()
    without = _settings(DAILY_START_WITHOUT="calendar, measures")
    assert without.daily_start_families_without() == {"calendar", "measures"}
    assert not on.prep_wake_enabled
    assert "example" not in repr(on)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DAILY_START_FIRST_DAY", None),
        ("DAILY_START_EARLIEST", "3 a.m."),
        ("DAILY_START_EARLIEST", ""),
        ("DAILY_START_EARLIEST", "03:00,03:10"),
        ("DAILY_START_EARLIEST", "04:00"),
        ("DAILY_START_WITHOUT", "mail"),
        ("DAILY_START_WITHOUT", "calendar,"),
        ("DAILY_START_WITHOUT", "calendars"),
        ("DAILY_START_ATTACHMENTS_ROOT", "../elsewhere"),
        ("DAILY_START_RESEARCH_ROOT", "/srv/research"),
        ("DAILY_START_CALENDAR_ROOT", ""),
        ("DAILY_START_CALENDAR_ROOT", "../syncs"),
        ("REPORT_NOTEBOOKS_DAYS_ROOT", "a/../b"),
        ("MEETING_NOTEBOOKS_WORKSPACE_ID", "elsewhere"),
        ("PREP_WAKE_HOST", None),
        ("PREP_WAKE_SENDER", None),
        ("PREP_WAKE_RECIPIENT", None),
        ("PREP_WAKE_PASSWORD_FILE", "password"),
    ],
)
def test_an_incomplete_configuration_refuses_at_startup(name: str, value: str | None) -> None:
    env = {k: v for k, v in _ON.items() if k != f"MY_PA_{name}"}
    if value is not None:
        env[f"MY_PA_{name}"] = value
    with pytest.raises(SettingsError) as refused:
        load_settings(env)
    assert name in str(refused.value) and "example" not in str(refused.value)


# --- the messages ---------------------------------------------------------------------------


def test_each_task_has_a_subject_of_its_own() -> None:
    subjects = set(composition.SUBJECTS.values())
    assert len(subjects) == len(composition.SUBJECTS) == 8 and WAKE_SUBJECT not in subjects
    # The researchers and the synthesizer wait for one subject each, whoever asks them.
    assert {
        **{role.value: subject for role, subject in ROLE_SUBJECTS.items()}, "BRIEFING": None,
    } == {**composition.SUBJECTS, "BRIEFING": None}  # fmt: skip
    # A mail filter looks for a part of the subject: none may contain another.
    every = [*subjects, WAKE_SUBJECT]
    assert not [(a, b) for a in every for b in every if a != b and a in b]


def test_the_test_command_reaches_every_task_that_the_day_wakes() -> None:
    assert prep_notebooks._TEST_SUBJECTS == composition.SUBJECTS


def test_a_message_that_waits_is_given_up_before_the_next_try() -> None:
    assert composition._TTL <= daily_start._RETRY


def test_the_step_has_a_lock_of_its_own() -> None:
    from apps import worker

    keys = [value for name, value in vars(worker).items() if name.endswith("_LOCK_KEY")]
    assert keys.count(composition.DAILY_START_LOCK_KEY) == 1


def test_a_stage_s_message_says_only_its_subject_and_the_code(
    server: FakeMailServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "password"
    secret.write_text(PASSWORD)
    secret.chmod(0o600)
    monkeypatch.setenv("SSL_CERT_FILE", str(server.certificate))
    given = _settings(PREP_WAKE_PORT=str(server.port), PREP_WAKE_PASSWORD_FILE=str(secret))
    desk = WakeDesk(wake_mail(given, composition.SUBJECTS["DOCUMENTS"]), timedelta(minutes=5))
    desk.emit(CODE)
    finished(desk)
    assert desk.outcomes() == {"sent": 1}
    (text,) = server.mailbox
    message = message_from_string(text)
    assert message["Subject"] == "MYPA-RESEARCH-DOCUMENTS"
    assert message.get_payload().strip() == f"wake={CODE}"


def test_one_wrong_password_is_one_refused_login_for_all_tasks(
    server: FakeMailServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "password"
    secret.write_text(PASSWORD)
    secret.chmod(0o600)
    monkeypatch.setenv("SSL_CERT_FILE", str(server.certificate))
    given = _settings(PREP_WAKE_PORT=str(server.port), PREP_WAKE_PASSWORD_FILE=str(secret))
    made: list[SmtpWakeEmitter] = []

    real = composition._InTurn

    def in_turn(sender: SmtpWakeEmitter, turn: threading.Lock) -> composition._InTurn:
        made.append(sender)
        return real(sender, turn)

    monkeypatch.setattr(composition, "_InTurn", in_turn)
    monkeypatch.setattr(composition, "ingest_workspace_stores", lambda *_, **__: None)
    composition.daily_start(given, create_engine(given.parsed_database_url()))
    server.fault = "login"
    said = []
    for sender in made:
        with pytest.raises(WakeNotSentError) as refused:
            sender.emit(CODE)
        said.append(refused.value.reason)
    assert said == ["login_refused"] + ["login_paused"] * 7


def test_only_what_is_switched_on_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: dict[str, object] = {}
    monkeypatch.setattr(composition, "OpenWork", lambda **given: asked.update(given))
    monkeypatch.setattr(composition, "ingest_workspace_stores", lambda *_, **__: None)
    on = {
        "COMMUNICATIONS_INGEST_ENABLED": "true",
        "TRANSCRIPT_RETRY_ENABLED": "true",
        "MEETING_TRANSCRIPTS_WORKSPACE_ID": "mcp",
        "DAILY_START_ATTACHMENTS_ROOT": "Mail/Files",
    }
    for changes, wanted in (
        ({}, (None, None)),
        (on, (Folder("mcp", "Mail/Files"), Folder("mcp", "My PA/Meetings"))),
        (on | {"DAILY_START_ATTACHMENTS_ROOT": ""}, (None, Folder("mcp", "My PA/Meetings"))),
    ):
        given = _settings(**changes)
        composition.daily_start(given, create_engine(given.parsed_database_url()))
        assert (asked["attachments"], asked["meetings"]) == wanted
        assert asked["notebooks"] == []


@pytest.mark.parametrize("subject", ["", "MYPA", "MYPA-X\r\nBcc: a@b.example", "Harbor crane"])
def test_a_subject_is_one_fixed_word(subject: str) -> None:
    account = wake_mail(_settings()).account
    with pytest.raises(ValueError, match="fixed subject"):
        SmtpWakeEmitter(account, subject=subject)


# --- the step -------------------------------------------------------------------------------


class _Start:
    def __init__(self, run: DailyStartRun | Exception) -> None:
        self.run = run

    def run_due(self, principal_id: str) -> DailyStartRun:
        assert principal_id
        if isinstance(self.run, Exception):
            raise self.run
        return self.run


def _run(monkeypatch: pytest.MonkeyPatch, given: _Start | Exception) -> tuple[int, list[str]]:
    from apps import worker

    def compose(*_args: object, **_kwargs: object) -> _Start:
        if isinstance(given, Exception):
            raise given
        return given

    monkeypatch.setattr(worker, "daily_start", compose)
    return plane._run(monkeypatch, _ON, plane._Service())


def test_the_step_alone_starts_the_plane_and_logs_only_what_happened(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _Start(DailyStartRun("sent", date(2027, 2, 9), Stage.RESEARCH))
    assert _run(monkeypatch, sent) == (0, [*plane._ALWAYS, "daily_start"])
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    assert {
        "event": "daily_start.run",
        "outcome": "sent",
        "day": "2027-02-09",
        "stage": "RESEARCH",
        "reason": None,
    } in lines
    for quiet in ("idle", "waiting"):
        assert _run(monkeypatch, _Start(DailyStartRun(quiet)))[0] == 0
        assert "daily_start.run" not in capsys.readouterr().out
    assert _run(monkeypatch, _Start(RuntimeError("never printed")))[0] == 0
    out = capsys.readouterr().out
    assert '"run_failed"' in out and "never printed" not in out


def test_a_refused_login_is_shared_with_the_preparation(monkeypatch: pytest.MonkeyPatch) -> None:
    """One account, one password file: the two kinds of work must not each try it."""
    from apps import worker

    given: list[object] = []

    def daily(*_args: object, refused: object, **_kwargs: object) -> _Start:
        given.append(refused)
        return _Start(DailyStartRun("idle"))

    def preparation(*args: object) -> list[object]:
        assert isinstance(args[3], PrepPorts)
        given.append(args[3].refused)
        return []

    monkeypatch.setattr(worker, "daily_start", daily)
    monkeypatch.setattr(worker, "prep_notebook_steps", preparation)
    assert plane._run(monkeypatch, _ON, plane._Service())[0] == 0
    assert len(given) == 2 and given[0] is given[1]


class _Sender:
    def __init__(self) -> None:
        self.codes: list[str] = []

    def emit(self, nonce: str) -> None:
        self.codes.append(nonce)

    def outcomes(self) -> dict[str, int]:
        return {"sent": len(self.codes)}

    def unsent(self) -> dict[str, str]:
        return {"other": "server_unreachable"}


@pytest.mark.parametrize(
    "error",
    [OperationalError("synthetic", {}, Exception()), ValueError("synthetic"), KeyError("x")],
)
def test_each_message_is_one_run_and_no_count_holds_up_the_day(error: Exception) -> None:
    now, counted = datetime(2027, 2, 9, 8, tzinfo=UTC), []
    sender = _Sender()

    def count(*said: object) -> None:
        assert len(sender.codes) == len(counted)  # before the message: rather one too many
        counted.append(said)
        raise error

    for role in ("BRIEFING", "DOCUMENTS"):
        one = composition._ToRole(sender, role, lambda _now: None, lambda: now, count)
        one.emit(CODE)
    # A name of its own for each: the six researchers get one code in one second.
    assert counted == [
        (f"{CODE}:BRIEFING", (None,), now),
        (f"{CODE}:DOCUMENTS", (Role.DOCUMENTS,), now),
    ]
    assert sender.codes == [CODE, CODE]
    assert (one.outcomes(), one.unsent()) == ({"sent": 2}, {"other": "server_unreachable"})


def test_each_sender_of_the_day_gets_the_list_that_it_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(composition, "ingest_workspace_stores", lambda *_, **__: None)
    seen: list[object] = []
    wake_mail = composition.wake_mail

    def mail(settings: Settings, subject: str, refused: RefusedLogin) -> object:
        seen.append(refused)
        return wake_mail(settings, subject, refused)

    monkeypatch.setattr(composition, "wake_mail", mail)
    shared: RefusedLogin = []
    given = _settings()
    composition.daily_start(given, create_engine(given.parsed_database_url()), refused=shared)
    assert len(seen) == len(composition.SUBJECTS) and all(one is shared for one in seen)


@pytest.mark.parametrize("exchange", [False, True])
def test_the_daily_wakes_are_counted_only_with_the_exchange(
    monkeypatch: pytest.MonkeyPatch, exchange: bool
) -> None:
    given = _settings().model_copy(update={"research_exchange_enabled": exchange})
    monkeypatch.setattr(composition, "ingest_workspace_stores", lambda *_, **__: None)
    made = composition.daily_start(given, create_engine(given.parsed_database_url()))
    assert {(name, one.role, one.count is not None) for name, one in made._senders.items()} == {
        (role, role, exchange) for role in composition.SUBJECTS
    }


def test_a_refused_login_is_tried_once_more_on_each_day() -> None:
    """A refusal in passing, met the evening before, does not cost the morning."""
    refused = [(1, 2, 3)]
    anew = composition._OnceMore(refused)
    anew(datetime(2027, 2, 9, 8, 6, tzinfo=UTC))
    assert refused == []
    refused.append((1, 2, 3))
    anew(datetime(2027, 2, 9, 9, 50, tzinfo=UTC))
    assert refused == [(1, 2, 3)]
    anew(datetime(2027, 2, 10, 8, 6, tzinfo=UTC))
    assert refused == []


def test_the_eight_senders_log_in_one_after_the_other() -> None:
    inside, most = [], []

    class Slow:
        def emit(self, nonce: str, *subject: str) -> None:
            inside.append(nonce)
            most.append(len(inside))
            sleep(0.02)
            inside.pop()

    turn = threading.Lock()
    desks = [WakeDesk(composition._InTurn(Slow(), turn), timedelta(minutes=5)) for _ in range(6)]
    for desk in desks:
        desk.emit(CODE)
    for desk in desks:
        finished(desk)
    assert most == [1] * 6


def test_the_preparation_hears_when_the_researchers_are_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps import worker

    given: list[PrepPorts] = []
    free = [False]

    class Start(_Start):
        def research_done(self) -> bool:
            return free[0]

    def preparation(*args: object) -> list[object]:
        assert isinstance(args[3], PrepPorts)
        given.append(args[3])
        return []

    monkeypatch.setattr(worker, "prep_notebook_steps", preparation)
    started = Start(DailyStartRun("idle"))
    monkeypatch.setattr(worker, "daily_start", lambda *_, **__: started)
    assert plane._run(monkeypatch, _ON, plane._Service())[0] == 0
    assert not given[0].daily_done()
    free[0] = True
    assert given[0].daily_done()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ValueError("wake@sender.example"), "account_refused"),
        (FileWorkspaceRootError("synthetic"), "workspace_misconfigured"),
    ],
)
def test_a_composition_failure_disables_only_this_step(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    reason: str,
) -> None:
    from apps import worker

    told: list[tuple[str, str | None, str | None]] = []
    monkeypatch.setattr(
        worker, "tell_somebody", lambda _engine: lambda _day, *fact: told.append(fact)
    )
    assert _run(monkeypatch, error) == (0, list(plane._ALWAYS))
    out = capsys.readouterr().out
    assert reason in out and "example" not in out
    assert told == [("disabled", None, reason)]


# --- the command ----------------------------------------------------------------------------


def test_the_check_says_what_is_missing_and_there_is_no_command_that_sends(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (["start"], ["send"], []):
        with pytest.raises(SystemExit) as usage:
            composition.main(argv)
        assert usage.value.code == 2
    now = datetime(2027, 2, 9, 8, 6, tzinfo=UTC)
    seen = now - timedelta(minutes=2)
    monkeypatch.setattr(composition, "load_settings", _settings)
    monkeypatch.setattr(composition, "utc_now", lambda: now)
    for through, code in ((now - timedelta(minutes=65), 0), (now - timedelta(hours=9), 1)):
        mail = SourceState("mail", seen, through=through, noted=3)
        others = [SourceState(name, None, excluded=True) for name in ("calendar", "measures")]
        found = (mail, *others)
        monkeypatch.setattr(DailyStart, "sources", lambda *_, found=found: found)
        capsys.readouterr()
        assert composition.main(["check"]) == code
        said = json.loads(capsys.readouterr().out)
        assert (len(said["not_current"]), said["start"] is None) == (code, bool(code))
        assert said["noted"] == {"mail": 3}


def test_the_step_knows_what_the_owner_leaves_out() -> None:
    engine = create_engine("postgresql+psycopg://nobody@db.invalid/x")
    step = composition.daily_start(_settings(DAILY_START_WITHOUT="calendar"), engine)
    assert step._settings.without == {"calendar"}
    # The record is looked for where the text for ChatLLM puts it.
    asked = step._calendar
    assert isinstance(asked, CalendarSyncs)
    assert asked._folder == Folder("mcp", "My PA/Daily Intelligence/calendar-sync")


@pytest.mark.parametrize("without", ["", "calendar"])
def test_one_record_can_be_tried_at_any_hour_before_the_switch_on(
    without: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Sunday, 3 p.m.
    now = datetime(2027, 2, 7, 20, tzinfo=UTC)
    good = SourceState("calendar", now, through=now, covers=("2027-02-07", "2027-02-14"))
    bad = SourceState("calendar", now, through=now, problem="partial")
    monkeypatch.setattr(
        composition, "load_settings", lambda: _settings(DAILY_START_WITHOUT=without)
    )
    monkeypatch.setattr(composition, "utc_now", lambda: now)
    for found, code, said in (
        (good, 0, "good"),
        (bad, 1, "The calendar: the last sync was not complete."),
    ):
        monkeypatch.setattr(CalendarSyncs, "__call__", lambda *_, found=found: found)
        assert composition.main(["calendar"]) == code
        out = json.loads(capsys.readouterr().out)
        assert (out["day"], out["calendar"]) == ("2027-02-07", said)
        assert (out["ended"] is None) == bool(code)

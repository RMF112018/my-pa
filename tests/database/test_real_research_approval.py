"""MPI-DDEP 08: research about a real Meeting, from the owner's approval to its withdrawal.

Everything here is invented; the composition is the one that the product makes for real data.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from apps import worker
from sqlalchemy import make_url, text

from my_pa.application.prep_write import PrepWriter
from my_pa.application.real_research import APPROVAL, approval_bytes
from my_pa.bootstrap import prep_logins, prep_notebooks, prep_watch
from my_pa.bootstrap.prep_logins import LoginsError, open_logins, research_faults
from my_pa.bootstrap.prep_notebooks import PrepPorts, compose_prep_notebooks, with_research
from my_pa.bootstrap.prep_ownership import approval_fault, ownership
from my_pa.domain.meeting.prep_dispatch import JobState, Phase
from my_pa.domain.meeting.prep_roster import evening_before
from my_pa.domain.meeting.prep_run import WorkerStage
from my_pa.infrastructure.database.prep_roles import RIGHTS, role_statements
from my_pa.infrastructure.persistence.prep_service import (
    SqlResearchRecords,
    part_faults,
    role_faults,
)
from my_pa.infrastructure.persistence.prep_watch import SqlAlertStore
from tests.database.test_meeting_reading_list import SAY, Prepared, prepared
from tests.db.fictional_clock import fictional_engine
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import CONTROLLER, OWNER, READER
from tests.ddep_joint.native import LOGINS
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.researchers import Team
from tests.ddep_joint.service import enroll

pytestmark = pytest.mark.database
WORD = "synthetic-role-fixture-0000000000000000"
NOT = "real_research_not_approved"


def real(url: str, root: Path) -> Prepared:
    stage = prepared(url, root)
    stage.synthetic = False
    stage.new_process()
    return stage


def approve(stage: Prepared, at: datetime | None = None) -> bytes:
    body = approval_bytes(at or stage.comp.clock.now)
    stage.store(OWNER, "approval", APPROVAL, body)
    return body


def withdraw(stage: Prepared) -> None:
    kept = SqlResearchRecords(stage.comp.engine, PRINCIPAL).real_research()
    assert kept is not None
    stage.store(OWNER, "withdrawal", kept.sha256, b"{}")


def count(stage: Prepared, table: str) -> int:
    with stage.comp.engine.connect() as link:
        found: int = link.execute(text(f"SELECT count(*) FROM knowledge.{table}")).scalar_one()  # noqa: S608
    return found


def test_with_the_approval_a_real_meeting_gets_its_prep_and_its_update(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = real(cloned_database_url, tmp_path)
    approve(stage)
    run, team = stage.asked()
    assert team.request["synthetic"] is False
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    assert count(stage, "meeting_prep_versions") == 1
    with stage.comp.engine.connect() as link:
        bodies = link.execute(text(
            "SELECT convert_from(body, 'UTF8') FROM knowledge.research_records"
            " UNION ALL SELECT convert_from(body, 'UTF8') FROM knowledge.prep_research_returns"
        )).scalars().all()  # fmt: skip
    joined = " ".join(bodies).replace(" ", "")
    assert '"synthetic":false' in joined and '"synthetic":true' not in joined
    assert '"simulation":true' not in joined
    stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
    again, second = stage.asked()
    assert stage.job(Phase.REFRESH).job_id == again.job_id
    second.work(SAY, "verified_no_change")
    stage.turn()
    assert stage.result(again) == ("reviewed_unchanged", ())


@pytest.mark.parametrize("days", [1, 6])  # a Wednesday, and a Monday: on the Sunday
def test_an_early_meeting_is_prepared_from_ten_on_the_evening_before(
    cloned_database_url: str, tmp_path: Path, days: int
) -> None:
    stage = real(cloned_database_url, tmp_path)
    start = stage.first.entry().start_at + timedelta(days=days)
    stage.sql("UPDATE knowledge.meetings SET start_at = :s, end_at = :e WHERE meeting_id = :m",
              s=start, e=start + 60 * MINUTE, m=stage.first.entry().meeting_id)  # fmt: skip
    evening = evening_before(start, time(22), ZoneInfo("America/New_York"))
    stage.comp.clock.now = evening - 2 * MINUTE
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now)
    approve(stage)
    run = stage.until(WorkerStage.RESEARCHING, evening + 10 * MINUTE)
    assert evening <= stage.comp.clock.now <= evening + 2 * MINUTE
    stage.turn()
    team = Team(stage.asked_in(run), stage.comp.clock.now + MINUTE)
    assert len(stage.mail.sent) == len(team.given["roles"])
    assert start - evening < timedelta(hours=14)
    stage.comp.clock.now += 2 * MINUTE
    asked = {k: datetime.fromisoformat(v) for k, v in team.request["deadlines"].items()}
    assert evening <= asked["release_at"] < evening + 5 * MINUTE
    # As long as by day: nobody waits for a report until the morning.
    assert asked["lane_final_due_at"] - asked["release_at"] == 45 * MINUTE
    assert asked["producer_due_at"] - asked["release_at"] == 75 * MINUTE
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    assert stage.comp.clock.now < evening + 60 * MINUTE
    assert count(stage, "meeting_prep_versions") == 1


def test_a_meeting_first_seen_in_the_hours_of_the_briefing_loses_no_attempt(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """F4 of the review of 401565ddb: both requests were used up, and nobody was woken."""
    stage = real(cloned_database_url, tmp_path)
    stage.daily = False
    zone = ZoneInfo("America/New_York")
    local = stage.first.entry().start_at.astimezone(zone)
    start = datetime.combine(local.date(), time(10, 50), zone)
    stage.sql("UPDATE knowledge.meetings SET start_at = :s, end_at = :e WHERE meeting_id = :m",
              s=start, e=start + 60 * MINUTE, m=stage.first.entry().meeting_id)  # fmt: skip
    approve(stage)
    assert stage.comp.clock.now < datetime.combine(local.date(), time(6), zone)
    run = stage.until(WorkerStage.RESEARCHING, start)
    asked = stage.comp.clock.now.astimezone(zone).time()
    assert time(6, 30) <= asked < time(6, 45)
    assert stage.job(Phase.INITIAL).attempt == run.attempt == 1
    while not stage.mail.sent and stage.comp.clock.now < start:
        stage.turn()
        stage.comp.clock.now += MINUTE
    assert time(6, 45) <= stage.comp.clock.now.astimezone(zone).time() < time(6, 48)


def test_a_meeting_that_cannot_be_prepared_any_more_takes_no_slot_and_is_told_at_once(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """N2 of the review of d06c5f54d: its run was claimed and kept the slot until about 9:00."""
    stage = real(cloned_database_url, tmp_path)
    stage.daily = False
    zone = ZoneInfo("America/New_York")
    day = stage.first.entry().start_at.astimezone(zone).date()
    start = datetime.combine(day, time(10), zone)  # its prep is due at 7:00
    stage.sql("UPDATE knowledge.meetings SET start_at = :s, end_at = :e WHERE meeting_id = :m",
              s=start, e=start + 60 * MINUTE, m=stage.first.entry().meeting_id)  # fmt: skip
    approve(stage)

    def missed() -> int:
        prep_watch.compose_watchdog(
            stage.settings, stage.comp.engine, PRINCIPAL, clock=stage.comp.clock
        ).run()
        found = SqlAlertStore(stage.comp.engine, PRINCIPAL).all()
        return sum(one.content["kind"] == "initial_prep_missed" for one in found)

    told = []
    for moment in (time(5, 30), time(5, 58), time(6), time(6, 30), time(6, 50), time(7, 1)):
        stage.comp.clock.now = datetime.combine(day, moment, zone).astimezone(UTC)
        stage.turn()
        stage.plane()
        told.append(missed())
    assert told == [0, 0, 1, 1, 1, 1]
    job = stage.job(Phase.INITIAL)
    assert (job.state, job.attempt) == (JobState.PLANNED, 0)
    assert stage.runs.of_job(job.job_id) == () and not stage.mail.sent


def test_the_status_view_knows_the_standup(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    on = stage.settings.model_copy(update={"meeting_notebooks_standup_series_id": stage.series})
    monkeypatch.setattr(prep_notebooks, "load_settings", lambda: on)
    monkeypatch.setattr(
        prep_notebooks, "local_principal", lambda: type("P", (), {"principal_id": PRINCIPAL})()
    )
    monkeypatch.setattr(prep_notebooks, "utc_now", stage.comp.clock)
    asked: list[object] = []
    monkeypatch.setattr(prep_notebooks, "read_status", lambda *given: asked.append(given[-1]))
    assert prep_notebooks.main(["status"]) == 0
    assert asked and set(asked) == {stage.series}


def test_the_standup_is_told_to_the_notebook_step(cloned_database_url: str, tmp_path: Path) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    for keep, known in ((True, stage.series), (False, "")):
        on = stage.settings.model_copy(
            update={
                "meeting_notebooks_standup_series_id": stage.series,
                "meeting_notebooks_keep_standup": keep,
            }
        )
        parts = compose_prep_notebooks(on, stage.comp.engine, PRINCIPAL, ports=stage.ports())
        assert parts.editions is not None
        assert parts.editions._settings.one_notebook_series == known


def test_a_mark_that_says_invented_passes_nowhere_on_real_data(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = real(cloned_database_url, tmp_path)
    approve(stage)
    run, team = stage.asked()
    team.request["synthetic"] = True
    team.work(SAY)
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome != "verified" and count(stage, "meeting_prep_versions") == 0
    assert any("another_mark_than_the_request" in one for one in reasons), (outcome, reasons)


def test_a_controller_cannot_call_a_real_meeting_invented(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = real(cloned_database_url, tmp_path)
    approve(stage)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.ask(stage.first, run)
    stage.plane("prep_worker")
    (done,) = stage.runs.of_job(run.job_id or "")
    assert (done.outcome, done.reasons) == ("request_refused", ("invented_mark_on_real_data",))


@pytest.mark.parametrize("when", ["before", "asked", "answered", "finished", "writing"])
@pytest.mark.parametrize("how", ["withdrawn", "no_owner"])
def test_when_the_approval_ends_nothing_more_is_made(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, how: str
) -> None:
    stage = real(cloned_database_url, tmp_path)
    approve(stage, stage.comp.clock.now - timedelta(days=1))
    approve(stage)

    def end() -> None:
        if how == "withdrawn":
            withdraw(stage)
        else:
            stage.sql("UPDATE knowledge.research_role_members SET revoked_at = clock_timestamp()"
                      " WHERE part = 'owner'")  # fmt: skip

    if when == "before":
        end()
        if how == "no_owner":  # then the series is not owned, and no worker takes the job
            with pytest.raises(RuntimeError, match="no worker came"):
                stage.until(WorkerStage.WANTING_REQUEST)
            return
        stage.until(WorkerStage.WANTING_REQUEST)
        assert stage.turn() == {f"request:{NOT}": 1}
        assert not stage._root().exists()
        return
    run, team = stage.asked()
    sent = len(stage.mail.sent)
    if when == "asked":
        end()
        stage.comp.clock.now += 6 * MINUTE  # a wake would be sent again by now
        assert stage.turn() == {"closed:not_wanted": 1}
        (done,) = stage.runs.of_job(run.job_id or "")
        assert done.outcome == "research_not_approved" and len(stage.mail.sent) == sent
        return
    team.work(SAY)
    if when == "answered":
        end()
        stage.turn()
        assert count(stage, "prep_research_returns") == 0
        outcome, _ = stage.result(run)
        assert outcome == "research_not_approved"
    else:
        stage.turn()
        if when == "writing":
            lay = PrepWriter.lay

            def then_end(writer: PrepWriter, order: Any) -> None:  # noqa: ANN401
                lay(writer, order)
                end()

            monkeypatch.setattr(PrepWriter, "lay", then_end)
        else:
            end()
        outcome, _ = stage.result(run)
        assert outcome != "verified"
        assert (count(stage, "prep_write_orders") == 1) is (when == "writing")
    assert count(stage, "meeting_prep_versions") == count(stage, "prep_write_receipts") == 0


def test_the_exchange_itself_stops_when_it_sees_the_end_first(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = real(cloned_database_url, tmp_path)
    approve(stage)
    run, _ = stage.asked()
    sent = len(stage.mail.sent)
    withdraw(stage)
    stage.comp.clock.now += 6 * MINUTE
    tick = stage.parts.run_exchange()  # and the worker has had no turn since
    assert tick is not None and dict(tick.did) == {"closed:not_wanted": 1}
    (done,) = stage.runs.of_job(run.job_id or "")
    assert done.outcome == "research_not_approved" and len(stage.mail.sent) == sent


def test_only_the_owner_decides_and_a_later_yes_counts_again(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = real(cloned_database_url, tmp_path)
    records = SqlResearchRecords(stage.comp.engine, PRINCIPAL)
    for login in LOGINS:
        if login == OWNER:
            continue
        with pytest.raises(Exception, match=r"may not store|permission denied"):
            stage.store(login, "approval", APPROVAL, approval_bytes(stage.comp.clock.now))
    assert records.real_research() is None
    first = approve(stage)
    second = approve(stage, stage.comp.clock.now + MINUTE)
    found = records.real_research()
    assert found is not None and found.body == second != first
    withdraw(stage)
    assert records.real_research() is None
    third = approve(stage, stage.comp.clock.now + 2 * MINUTE)
    found = records.real_research()
    assert found is not None and found.body == third
    assert SqlResearchRecords(stage.comp.engine, "prn_synthetic0002").real_research() is None


def test_the_cleaning_never_takes_an_approval_or_its_withdrawal(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = real(cloned_database_url, tmp_path)
    approve(stage)
    run, team = stage.asked()
    team.work(SAY)
    stage.turn()
    assert stage.result(run)[0] == "verified"
    withdraw(stage)
    approve(stage, stage.comp.clock.now + MINUTE)
    stage.turn()
    stage.comp.clock.now += timedelta(days=60)
    stage.sql("UPDATE knowledge.research_exchanges SET opened_at = opened_at - interval '60 days',"
              " closed_at = closed_at - interval '60 days'")  # fmt: skip
    stage.plane("research_cleaning")
    with stage.comp.engine.connect() as link:
        left = (
            link.execute(text("SELECT kind FROM knowledge.research_records ORDER BY record_no"))
            .scalars()
            .all()
        )
    assert left == ["approval", "withdrawal", "approval"]


# ------------------------------------------------------------------ the logins


def folder(root: Path) -> Path:
    made = root / "logins"
    made.mkdir(mode=0o700)
    for n, part in enumerate(("worker", "controller", "reader")):
        file = made / part
        file.write_text(f"{WORD}{n}\n")
        file.chmod(0o600)
    return made


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> None:
    """The logins of the tests, all with one password, in place of the product's names."""
    names = {part: name for name, part in LOGINS.items()}
    monkeypatch.setattr(prep_logins, "LOGINS", names)

    def engine(settings: Any, part: str, password: str) -> Any:  # noqa: ANN401
        # A wrong password is found out on connecting, as in the product.
        login = names[part] if password.startswith(WORD) else "nobody-of-this-name"
        url = make_url(settings.database_url).set(username=login, password=WORD)
        return fictional_engine(url.render_as_string(hide_password=False))

    monkeypatch.setattr(prep_logins, "_engine", engine)


@pytest.mark.usefixtures("named")
def test_the_product_composes_the_research_side_from_the_folder(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    lines: list[dict[str, Any]] = []
    empty = PrepPorts(clock=stage.comp.clock)
    main = stage.comp.engine
    engine, ports = with_research(stage.settings, main, PRINCIPAL, empty, lines.append)
    assert engine is main and ports.research is None and lines == []  # not set up
    assert research_faults(stage.settings, PRINCIPAL) == ("not_set_up",)
    on = stage.settings.model_copy(update={"prep_research_logins_dir": str(folder(tmp_path))})
    engine, ports = with_research(on, main, PRINCIPAL, empty, lines.append)
    assert lines == [] and engine is not main
    assert ports.research is not None and ports.research.roles is not None
    assert ports.research.gate.mark is False and not ports.research.roles.synthetic
    assert research_faults(on, PRINCIPAL) == ()
    # The worker itself composes it so, and without the folder there is nobody who asks.
    mail = replace(empty, role_sender=stage.mail)
    names = {
        one: {step.name for step in worker.prep_notebook_steps(given, main, PRINCIPAL, mail)}
        for one, given in (("on", on), ("off", stage.settings))
    }
    assert names["on"] - names["off"] == {"prep_worker", "research_exchange"}
    assert "prep_dispatch" in names["off"]
    # It is set up, and it is not approved: the older step keeps every series.
    assert approval_fault(on, main, PRINCIPAL) == NOT
    now = stage.comp.clock.now
    assert ownership(on, main, PRINCIPAL, now).series == frozenset()
    assert ownership(stage.settings, main, PRINCIPAL, now).series == {stage.series}
    approve(stage)
    assert ownership(on, main, PRINCIPAL, now).series == {stage.series}
    withdraw(stage)
    assert ownership(on, main, PRINCIPAL, now).series == frozenset()


@pytest.mark.usefixtures("named")
@pytest.mark.parametrize(
    ("spoil", "why"),
    [
        (lambda at, sql: (at / "reader").unlink(), "password_file_unusable:reader"),
        (lambda at, sql: (at / "worker").chmod(0o640), "password_file_not_private:worker"),
        (lambda at, sql: (at / "worker").write_text("short"), "password_file_unusable:worker"),
        (lambda at, sql: (at / "reader").write_text((at / "worker").read_text()),
         "one_password_for_two_logins"),
        (lambda at, sql: (at / "owner").write_text(""), "owner_password_in_reach"),
        (lambda at, sql: (at / "owner").symlink_to("/nonexistent"), "owner_password_in_reach"),
        (lambda at, sql: ((at / "reader").rename(at.parent / "kept"),
                          (at / "reader").symlink_to(at.parent / "kept")),
         "password_file_unusable:reader"),
        (lambda at, sql: (at / "Owner.txt").write_text(""), "owner_password_in_reach"),
        (lambda at, sql: (at / "reader~").write_text(""), "another_file_in_the_folder"),
        (lambda at, sql: (at / "reader").write_text("x" * 31), "password_file_unusable:reader"),
        (lambda at, sql: at.chmod(0o777), "folder_not_private"),
        (lambda at, sql: at.chmod(0o000), "folder_unusable"),
        (lambda at, sql: at.rename(at.parent / "elsewhere"), "folder_unusable"),
        (lambda at, sql: sql("REVOKE SELECT ON knowledge.projects FROM"
                             ' "simulated-worker"'), "rights_missing:worker"),
        (lambda at, sql: sql(f'REVOKE SELECT ON knowledge.projects FROM "{READER}"'),  # noqa: S608
         "rights_missing:reader"),
        (lambda at, sql: sql("GRANT INSERT ON knowledge.research_role_members TO"
                             f' "{CONTROLLER}"'),
         "controller_may_change_the_parts_or_records"),
        (lambda at, sql: sql(f'GRANT UPDATE (body) ON knowledge.research_records TO "{READER}"'),
         "reader_may_change_the_parts_or_records"),
        (lambda at, sql: (at / "controller").write_text("x" * 40), "database_refused"),
        (lambda at, sql: sql("UPDATE knowledge.research_role_members SET part = 'reader'"
                             " WHERE part = 'controller'"), "no_controller"),
        (lambda at, sql: sql("UPDATE knowledge.research_role_members SET revoked_at = now()"
                             " WHERE part = 'owner'"), "no_owner"),
    ],
)  # fmt: skip
def test_one_fault_and_nobody_is_asked_for_research(
    cloned_database_url: str,
    tmp_path: Path,
    spoil: Callable[..., object],
    why: str,
    request: pytest.FixtureRequest,
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    at = folder(tmp_path)
    request.addfinalizer(lambda: at.exists() and at.chmod(0o700))  # so that it can be removed
    spoil(at, stage.sql)
    on = stage.settings.model_copy(update={"prep_research_logins_dir": str(at)})
    lines: list[dict[str, Any]] = []
    engine, ports = with_research(
        on, stage.comp.engine, PRINCIPAL, PrepPorts(clock=stage.comp.clock), lines.append
    )
    assert engine is stage.comp.engine and ports.research is None
    (line,) = lines
    assert line["event"] == "prep_research.disabled" and why in line["reasons"]
    assert why in research_faults(on, PRINCIPAL)
    assert WORD not in json.dumps(lines)


def test_a_file_or_folder_of_another_user_opens_nothing(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    on = stage.settings.model_copy(update={"prep_research_logins_dir": str(folder(tmp_path))})
    mine = os.geteuid()
    for answers, why in (
        ((mine + 1,), "folder_not_private"),
        ((mine, mine + 1), "password_file_not_private:worker"),
    ):
        said = iter(answers)
        monkeypatch.setattr("my_pa.bootstrap.prep_logins.os.geteuid", lambda said=said: next(said))
        with pytest.raises(LoginsError, match=f"^{why}$"):
            open_logins(on)
        monkeypatch.undo()


def test_a_controller_and_a_reader_are_asked_about_themselves(
    cloned_database_url: str, tmp_path: Path, named: None
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    at = folder(tmp_path)
    on = stage.settings.model_copy(update={"prep_research_logins_dir": str(at)})
    names = prep_logins.LOGINS
    names["reader"], names["controller"] = names["controller"], names["reader"]
    assert set(research_faults(on, PRINCIPAL)) == {
        "login_is_no_controller", "login_is_no_reader",
        "rights_missing:controller", "rights_missing:reader",
    }  # fmt: skip
    assert open_logins(on).worker is not None
    (at / "worker").unlink()
    with pytest.raises(LoginsError, match="password_file_unusable:worker"):
        open_logins(on)


def test_a_login_that_could_undo_the_parts_has_none(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    for name, part in LOGINS.items():
        assert part == "worker" or part_faults(stage.engines[name], PRINCIPAL, part) == ()
    # The login that installs: all of it is its own.
    assert set(part_faults(stage.comp.engine, PRINCIPAL, "owner")) >= {
        "owner_is_a_superuser", "owner_may_make_roles", "owner_owns_the_records",
        "owner_owns_the_schema", "login_is_no_owner",
    }  # fmt: skip
    # What was given by mistake is found, and goes when the statements are run again.
    wrong = {
        CONTROLLER: "INSERT ON knowledge.research_role_members",
        OWNER: "DELETE ON knowledge.research_records",
        READER: "UPDATE (member) ON knowledge.research_role_members",
    }
    for name, right in wrong.items():
        stage.sql(f'GRANT {right} TO "{name}"')
        stage.sql(f'GRANT SELECT ON knowledge.capture_clients TO "{name}"')
        part = LOGINS[name]
        fault = f"{part}_may_change_the_parts_or_records"
        assert part_faults(stage.engines[name], PRINCIPAL, part) == (fault,)
    for statement in role_statements(PRINCIPAL, {part: name for name, part in LOGINS.items()}):
        stage.sql(statement)
    for name, part in LOGINS.items():
        assert part == "worker" or part_faults(stage.engines[name], PRINCIPAL, part) == ()
    for right in ("TRUNCATE", "TRIGGER"):
        stage.sql(f'GRANT {right} ON knowledge.research_records TO "{READER}"')
        found = part_faults(stage.engines[READER], PRINCIPAL, "reader")
        assert found == ("reader_may_change_the_parts_or_records",), right
        stage.sql(f'REVOKE ALL ON knowledge.research_records FROM "{READER}"')
        stage.sql(f'GRANT SELECT, INSERT ON knowledge.research_records TO "{READER}"')
    with stage.comp.engine.connect() as link:
        rows = link.execute(text(
            "SELECT r.rolname, p.kind, c.relname FROM pg_class c JOIN pg_namespace n"
            " ON n.oid = c.relnamespace AND n.nspname = 'knowledge', pg_roles r,"
            " unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'TRIGGER'])"
            " AS p(kind) WHERE c.relkind IN ('r', 'p', 'v', 'm') AND r.rolname = ANY(:names)"
            " AND has_table_privilege(r.oid, c.oid, p.kind)"
        ), {"names": list(LOGINS)}).all()  # fmt: skip
    for name, part in LOGINS.items():
        has = {(right, table) for role, right, table in rows if role == name}
        assert has == {(right, table) for right, of in RIGHTS[part] for table in of}


def test_a_login_that_has_a_guard_of_the_records_or_could_make_another_is_found(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    worker_engine, reader = stage.engines["simulated-worker"], stage.engines[READER]
    stage.sql(f'GRANT CREATE ON SCHEMA knowledge TO "{READER}"')
    stage.sql('GRANT CREATE ON SCHEMA knowledge TO "simulated-worker"')
    assert part_faults(reader, PRINCIPAL, "reader") == ("reader_may_create_in_the_schema",)
    assert role_faults(worker_engine, PRINCIPAL) == ("login_may_create_in_the_schema",)
    for name in (READER, "simulated-worker"):
        stage.sql(f'REVOKE CREATE ON SCHEMA knowledge FROM "{name}"')
    for guard in (
        "a_research_record_names_its_writer()", "a_research_record_stays()",
        "research_store_clock()", "forget_research_records(text, timestamptz)",
    ):  # fmt: skip
        stage.sql(f'ALTER FUNCTION knowledge.{guard} OWNER TO "{READER}"')
        found = part_faults(reader, PRINCIPAL, "reader")
        assert found == ("reader_owns_a_guard_of_the_records",), guard
        stage.sql(f'ALTER FUNCTION knowledge.{guard} OWNER TO "simulated-worker"')
        assert role_faults(worker_engine, PRINCIPAL) == ("login_owns_a_guard_of_the_records",)
        stage.sql(f"ALTER FUNCTION knowledge.{guard} OWNER TO CURRENT_USER")
    assert part_faults(reader, PRINCIPAL, "reader") == role_faults(worker_engine, PRINCIPAL) == ()


def test_one_part_with_the_role_of_another_is_found(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """With two roles of its own: roles belong to the cluster, and other tests use the others."""
    stage = prepared(cloned_database_url, tmp_path)
    one, two = (f"synthetic-{part}-{uuid4().hex[:12]}" for part in ("reader", "controller"))
    try:
        for name, part in ((one, "reader"), (two, "controller")):
            stage.sql(f'CREATE ROLE "{name}" NOLOGIN')
            stage.sql("INSERT INTO knowledge.research_role_members (principal_id, member, part)"
                      " VALUES (:me, :n, :part)", n=name, part=part)  # fmt: skip
        engine = stage.engines["simulated-worker"]
        assert role_faults(engine, PRINCIPAL) == ()
        stage.sql(f'GRANT "{two}" TO "{one}"')
        assert role_faults(engine, PRINCIPAL) == ("one_part_has_the_role_of_another",)
        found = part_faults(stage.engines[READER], PRINCIPAL, "reader")
        assert found == ("one_part_has_the_role_of_another",)
    finally:
        for name in (one, two):
            stage.sql(f'DROP ROLE IF EXISTS "{name}"')


def said(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, *argv: str, word: str = ""
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr("sys.stdin", io.StringIO(word + "\n"))
    code = prep_logins.main(argv)
    printed = capsys.readouterr()
    assert WORD not in printed.out + printed.err
    answer: dict[str, Any] = json.loads(printed.out)
    return code, answer


def test_the_commands_ask_for_a_yes_and_change_one_thing_once(
    cloned_database_url: str, tmp_path: Path, named: None, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    stage = prepared(cloned_database_url, tmp_path)
    on = stage.settings.model_copy(update={"prep_research_logins_dir": str(folder(tmp_path))})
    monkeypatch.setattr(prep_logins, "load_settings", lambda: on)
    monkeypatch.setattr(
        prep_logins, "local_principal", lambda: type("P", (), {"principal_id": PRINCIPAL})()
    )

    def run(*argv: str, word: str = WORD) -> tuple[int, dict[str, Any]]:
        return said(capsys, monkeypatch, *argv, word=word)

    code, answer = run("ready")
    assert code == 2 and answer["missing"] == [NOT] and not answer["ready"]
    assert run("approve")[0] == 2 and count(stage, "research_records") == 0
    assert run("approve", "--yes", word="another-word-of-thirty-two-letters")[0] == 1
    assert count(stage, "research_records") == 0
    assert run("approve", "--yes") == (0, {"approved": True, "changed": True})
    assert run("approve", "--yes") == (0, {"approved": True, "changed": False})
    assert run("ready")[0] == 0 and count(stage, "research_records") == 1
    assert run("withdraw")[0] == 2
    assert run("withdraw", "--yes") == (0, {"approved": False, "changed": True})
    assert run("withdraw", "--yes") == (0, {"approved": False, "changed": False})
    assert run("ready")[1]["missing"] == [NOT] and count(stage, "research_records") == 2
    prep_logins.LOGINS["owner"] = prep_logins.LOGINS["worker"]
    code, answer = run("approve", "--yes")
    assert code == 2 and "login_is_no_owner" in answer["refused"]
    assert os.environ.get("PGPASSWORD") != WORD

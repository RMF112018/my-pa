"""MPI-DDEP 07, service capability C: the watchdog, its alerts, their receiver, and enrolment.

The watchdog is composed as its own command does it, from the settings and the database alone.
The outcomes are S7, S9 to S11 and F7 of `fixtures/capability_r01_outcomes.json`.
"""

from __future__ import annotations

import json
import shutil
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import text

from my_pa.application.notebook_notices import NoticeSink
from my_pa.application.prep_watchdog import Watchdog
from my_pa.bootstrap import prep_watch
from my_pa.bootstrap.prep_ownership import ownership
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.contracts.ports import NotebookDeliveryError
from my_pa.domain.common.time import utc_now
from my_pa.domain.meeting.notebook_edition import EditionState
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import Attempt
from my_pa.infrastructure.persistence.prep_watch import (
    SqlAlertStore,
    SqlEnrollments,
    SqlHeartbeats,
    SqlNoticeInbox,
    SqlUploadAttempts,
)
from tests.database.test_prep_notebook_service import BRIEF, first, rows, service
from tests.database.test_prep_service import native
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.service import Service, Told, enroll, owned
from tests.unit.test_meeting_notebook_editions import Document

pytestmark = pytest.mark.database


def dog(stage: Service, sink: NoticeSink | None = None, **changes: Any) -> Watchdog:  # noqa: ANN401
    """A new process each time: nothing is kept but what is stored."""
    return prep_watch.compose_watchdog(
        stage.settings.model_copy(update=changes), stage.comp.engine, PRINCIPAL, sink=sink,
        clock=stage.comp.clock,
    )  # fmt: skip


def before(stage: Service, minutes: int) -> None:
    stage.comp.clock.now = stage.first.entry().start_at - minutes * MINUTE


def kinds(stage: Service) -> Counter[str]:
    found = SqlAlertStore(stage.comp.engine, PRINCIPAL).all()
    return Counter(str(one.content["kind"]) for one in found)


def test_a_service_that_never_ran_is_found_and_told_once(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    before(stage, 50)
    new, waiting = dog(stage).run()
    assert new == {"service_not_started": 4, "no_job": 1, "missing_notebook": 1,
                   "initial_prep_missed": 1, "refresh_missed": 1}  # fmt: skip
    assert waiting == 0
    inbox = SqlNoticeInbox(stage.comp.engine, PRINCIPAL)
    seen = inbox.unseen()
    assert len(seen) == rows(stage, "prep_service_alerts") == 8
    for _ in range(3):
        stage.comp.clock.now += 5 * MINUTE
        assert dog(stage).run() == ({}, 0)
    assert len(inbox.unseen()) == 8
    # Received is not seen. A person says so, once.
    assert inbox.acknowledge(seen[0].notice_id, "operator")
    assert not inbox.acknowledge(seen[0].notice_id, "operator")
    assert len(inbox.unseen()) == 7
    # No title, name or line of a prep is in what is told.
    said = json.dumps([dict(one.content) for one in seen])
    assert stage.first.entry().title not in said


def test_it_is_told_before_the_notebook_has_to_be_there(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    due = stage.first.entry().start_at - dog(stage).policy.initial.device
    stage.comp.clock.now = due - 16 * MINUTE
    dog(stage).run()
    assert kinds(stage)["missing_notebook"] == 0
    stage.comp.clock.now = due - 15 * MINUTE
    dog(stage).run()
    assert kinds(stage)["missing_notebook"] == 1


def test_a_watchdog_that_was_down_itself_still_says_what_was_missing(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """The Meeting has begun, so nothing can be done; it is said once all the same."""
    stage = service(cloned_database_url, tmp_path)
    before(stage, -90)
    assert dog(stage).run()[0] == {
        "service_not_started": 4, "missing_notebook": 1, "initial_prep_missed": 1,
        "refresh_missed": 1,
    }  # fmt: skip
    assert dog(stage).run() == ({}, 0)
    inbox = SqlNoticeInbox(stage.comp.engine, PRINCIPAL)
    assert sum(one.content["kind"] == "missing_notebook" for one in inbox.unseen()) == 1


def test_a_meeting_that_gets_no_notebook_misses_none(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """Nobody but the owner is invited, so neither step makes one."""
    stage = service(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        link.execute(text("DELETE FROM knowledge.meeting_attendees"))
    before(stage, 60)
    assert "missing_notebook" not in dog(stage).run()[0]


def test_an_alert_whose_teller_died_is_told_by_the_next_one(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    before(stage, 50)

    class Gone(Told):
        def tell(self, notice_id: str, content: Any) -> None:  # noqa: ANN401
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        dog(stage, Gone()).run()
    many = rows(stage, "prep_service_alerts")
    assert many == 8
    told = Told()
    for _ in range(4):
        stage.comp.clock.now += 6 * MINUTE
        dog(stage, told).run()
    assert len(told.told) == len(told.calls) == rows(stage, "prep_service_alerts") == many


def test_a_service_that_runs_well_gives_no_alert(cloned_database_url: str, tmp_path: Path) -> None:
    stage = native(cloned_database_url, tmp_path)
    from tests.ddep_joint.documents import plain
    from tests.ddep_joint.invented import answer

    run = stage.through(stage.first, lambda request: answer(stage.first, request), plain())
    assert run.outcome == "verified"
    stage.plane()
    assert dog(stage).run() == ({}, 0)
    # It stops. After the longest pause, that is said.
    stage.comp.clock.now += 11 * MINUTE
    assert dog(stage).run()[0] == {"service_not_started": 4}
    # It runs again, and stops again: another fact.
    stage.plane()
    assert dog(stage).run() == ({}, 0)
    stage.comp.clock.now += 11 * MINUTE
    assert dog(stage).run()[0] == {"service_not_started": 4}


def test_a_change_of_the_register_after_the_write_is_a_duty_and_changes_no_prep(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage).outcome == "verified"
    dog(stage).run()
    assert kinds(stage)["refresh_due"] == 0
    with stage.comp.engine.begin() as link:
        body = link.scalar(text("SELECT content_markdown FROM knowledge.meeting_prep_versions"))
        link.execute(
            text("UPDATE knowledge.project_constraints SET due_date = '2027-01-28',"
                 " version = version + 1 WHERE constraint_code = 'ACC-001'")
        )  # fmt: skip
    for _ in range(2):
        dog(stage).run()
    assert kinds(stage)["refresh_due"] == 1
    with stage.comp.engine.connect() as link:
        now = link.scalars(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).all()
    assert now == [body]


def test_a_foreign_writer_a_lost_volume_and_an_uncertain_upload_are_told(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    stage.comp.cloud.create_error = NotebookDeliveryError("timeout")
    assert first(stage).outcome == "verified"
    (edition,) = stage.comp.store.editions([stage.first.meeting_id])
    assert edition.state is EditionState.UNCERTAIN
    assert dog(stage).run()[0]["delivery_uncertain"] == 1
    shutil.rmtree(tmp_path / "run" / "attempts")
    assert dog(stage).run()[0] == {
        "attempts_volume_missing": 1, "enrollment_held": 1,
    }  # fmt: skip
    with stage.comp.engine.begin() as link:
        stage.native.write(link, stage.first.meeting_id, BRIEF.decode())
    assert dog(stage).run()[0] == {"foreign_writer": 1}
    assert dog(stage).run()[0] == {}
    assert len(stage.comp.cloud.calls) == 1  # and nothing was sent a second time


def test_a_duplicate_is_told_once_for_each_time_that_there_are_more(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage).outcome == "verified"
    (edition,) = stage.comp.store.editions([stage.first.meeting_id])
    assert (edition.state, edition.remote_twins) == (EditionState.CONFIRMED, 0)
    assert "duplicate_notebook" not in dog(stage).run()[0]
    for others, news in ((1, 1), (2, 1), (1, 0), (0, 0), (1, 1)):
        stage.comp.cloud.others[edition.remote_path] = [Document("not-ours", b"")] * others
        stage.comp.clock.now += 16 * MINUTE
        stage.plane()
        (seen,) = stage.comp.store.editions([stage.first.meeting_id])
        assert (seen.state, seen.remote_twins) == (EditionState.CONFIRMED, others)
        assert dog(stage).run()[0].get("duplicate_notebook", 0) == news
        assert "duplicate_notebook" not in dog(stage).run()[0]
    assert len(stage.comp.cloud.calls) == 1


def test_an_alert_of_a_time_that_no_longer_holds_is_not_told_and_the_new_time_is_judged(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    before(stage, 60)
    down = Told(refuses=True)
    assert dog(stage, down).run()[1] == 7
    move = "UPDATE knowledge.meetings SET start_at = start_at + interval '{0} hours',"
    move += " end_at = end_at + interval '{0} hours', version = version + 1"
    with stage.comp.engine.begin() as link:
        link.execute(text(move.format(12)))
    stage.comp.clock.now += 20 * MINUTE
    told = Told()
    dog(stage, told).run()
    assert {str(one["kind"]) for one in told.told.values()} == {"service_not_started"}
    # Moved back: what was withdrawn is true again, and is told after all.
    with stage.comp.engine.begin() as link:
        link.execute(text(move.format(-12)))
    dog(stage, told).run()
    assert Counter(str(one["kind"]) for one in told.told.values())["missing_notebook"] == 1


# --------------------------------------------------------------------------------- K3


def every_part_runs(stage: Service) -> None:
    beats = SqlHeartbeats(stage.comp.engine, PRINCIPAL)
    for part in ("prep_dispatch", "prep_worker", "notebook_editions", "notebook_notices"):
        beats.beat(part)
    beats.beat("watchdog")


def check(stage: Service, **more: Any) -> tuple[str, ...]:  # noqa: ANN401
    found = prep_watch.check_enrollment(
        stage.settings, stage.comp.engine, PRINCIPAL, clock=stage.comp.clock, **more
    )
    return found[stage.series].reasons


def owner(stage: Service, settings: Settings | None = None) -> frozenset[str]:
    now = stage.comp.clock()
    return ownership(settings or stage.settings, stage.comp.engine, PRINCIPAL, now).series


def test_the_product_as_it_is_holds_every_enrolment_with_all_its_reasons(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        link.execute(text("DELETE FROM knowledge.research_role_members"))
    reasons = check(stage)
    assert reasons == (
        "provider:upload_rule_not_set",
        "not_running:notebook_editions", "not_running:notebook_notices",
        "not_running:prep_dispatch", "not_running:prep_worker", "not_running:watchdog",
        "nobody_is:owner", "nobody_is:controller", "nobody_is:reader",
    )  # fmt: skip
    stored = SqlEnrollments(stage.comp.engine, PRINCIPAL).last()[stage.series]
    assert stored.reasons == reasons and owner(stage) == frozenset()
    # So the older step stays the owner, and makes its notebook as it did.
    stage.new_process()
    with stage.comp.engine.begin() as link:
        stage.native.write(link, stage.first.meeting_id, BRIEF.decode())
    before(stage, 50)
    stage.plane()
    assert rows(stage, "prep_dispatch_jobs") == rows(stage, "meeting_notebook_editions") == 0
    stage.comp.older._settings = owned(stage)
    assert stage.comp.older_step() == {"delivered": 1} and len(stage.comp.uploader.puts) == 1
    new = dog(stage, meeting_notebooks_enabled=True).run()[0]
    assert new["enrollment_held"] == 1 and "no_owner" not in new
    # With the older step off nobody would make one, and that is another fact.
    assert dog(stage, meeting_notebooks_enabled=False).run()[0] == {"no_owner": 1}


def test_a_series_is_owned_once_every_reason_is_gone_and_only_under_the_same_settings(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    every_part_runs(stage)
    assert check(stage, provider_admitted=True) == ()
    assert owner(stage) == {stage.series}
    other = stage.settings.model_copy(update={"notebook_editions_folder_id": "another"})
    assert owner(stage, other) == frozenset()
    off = stage.settings.model_copy(update={"notebook_editions_enabled": False})
    assert owner(stage, off) == frozenset()
    assert check(stage) == ("provider:upload_rule_not_set",)
    assert owner(stage) == frozenset()
    # The rule in the settings is what admits the product's provider, and is part of the check.
    rule = {"notebook_editions_upload_rule": "never_replace_report_duplicates"}
    stage.settings, without = stage.settings.model_copy(update=rule), stage.settings
    assert check(stage) == () and owner(stage) == {stage.series}
    assert owner(stage, without) == frozenset()


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("UPDATE knowledge.meetings SET status = 'cancelled', cancelled_at = now()",
         "no_coming_meeting"),
        ("UPDATE knowledge.meetings SET title = 'Canceled: x'", "not_eligible_cancelled"),
        ("UPDATE knowledge.project_constraints SET origin = origin, constraint_code = 'ACC-001'"
         " WHERE false; DELETE FROM knowledge.project_constraint_parties;"
         " UPDATE knowledge.meetings SET project_id = NULL", ""),
        ("UPDATE knowledge.prep_service_heartbeats SET at = at - interval '1 hour'"
         " WHERE part = 'watchdog'", "not_running:watchdog"),
        ("UPDATE knowledge.research_role_members SET revoked_at = now() WHERE part = 'reader'",
         "nobody_is:reader"),
    ],
    ids=["cancelled", "marked_cancelled", "of_no_project", "watchdog_gone", "reader_gone"],
)  # fmt: skip
def test_each_thing_that_is_missing_holds_the_enrolment(
    cloned_database_url: str, tmp_path: Path, change: str, why: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    every_part_runs(stage)
    with stage.comp.engine.begin() as link:
        for one in change.split(";"):
            link.execute(text(one))
    reasons = check(stage, provider_admitted=True)
    assert [one.split(":mtg_")[0] for one in reasons] == ([why] if why else [])


def test_preps_and_notebooks_of_others_and_a_near_start_hold_the_enrolment(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        stage.native.write(link, stage.first.meeting_id, BRIEF.decode())
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now, "held")
    stage.comp.older._settings = owned(stage)
    before(stage, 50)
    assert stage.comp.older_step() == {"delivered": 1}
    every_part_runs(stage)
    key = stage.first.meeting_id
    assert check(stage, provider_admitted=True) == (
        f"too_late_to_plan:{key}",
        f"prep_of_another_writer:{key}",
        f"notebook_of_the_older_step:{key}",
    )
    shutil.rmtree(tmp_path / "run" / "attempts")
    assert "volume:attempts_volume_missing" in check(stage, provider_admitted=True)


def test_after_a_possible_upload_the_meeting_stays_with_the_new_step(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    stage.comp.cloud.create_error = NotebookDeliveryError("timeout")
    assert first(stage).outcome == "verified"
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now, "held_again")
    assert owner(stage) == frozenset()
    stage.new_process()
    stage.comp.older._settings = owned(stage)
    before(stage, 50)
    assert stage.comp.older_step() == {"edition_owned": 1} and stage.comp.uploader.puts == []
    for _ in range(3):
        stage.plane()
        stage.comp.clock.now += MINUTE
    assert len(stage.comp.cloud.calls) == 1


# ------------------------------------------------------------------ attempts, commands


def test_an_upload_attempt_is_stored_once_for_a_path(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    mirror = SqlUploadAttempts(stage.comp.engine, PRINCIPAL)
    one = Attempt("/Synthetic/Editions/a", "f", "e", "doc-1", "a" * 64)
    mirror.begin(one)
    mirror.acknowledge(one)
    with pytest.raises(FileExistsError):
        SqlUploadAttempts(stage.comp.engine, PRINCIPAL).begin(
            Attempt("/Synthetic/Editions/a", "f", "e", "doc-2", "a" * 64)
        )
    with stage.comp.engine.connect() as link:
        found = link.execute(
            text("SELECT document_id, acknowledged FROM knowledge.notebook_upload_attempts")
        ).all()
    assert [tuple(row) for row in found] == [("doc-1", True)]
    mirror.forget(one.path)
    mirror.begin(one)
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql("ALTER TABLE knowledge.notebook_upload_attempts RENAME TO away")
    for call in (mirror.begin, mirror.acknowledge, lambda a: mirror.forget(a.path)):
        with pytest.raises(OSError, match="the attempt was not"):
            call(one)


def test_the_commands_run_as_processes_of_their_own(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    stage = service(cloned_database_url, tmp_path)
    monkeypatch.setattr(prep_watch, "load_settings", lambda: stage.settings)

    class Me:
        principal_id = PRINCIPAL

    monkeypatch.setattr(prep_watch, "local_principal", Me)
    monkeypatch.setattr(prep_watch, "utc_now", stage.comp.clock)

    def run(*said: str) -> tuple[int, dict[str, Any]]:
        code = prep_watch.main(said)
        return code, json.loads(capsys.readouterr().out)

    code, said = run("watchdog")
    # The evening on which the work on this early Meeting could begin is over.
    assert code == 0 and said["new"] == {"service_not_started": 4, "no_job": 1}
    code, said = run("check")
    assert code == 2 and not said["series"][stage.series]["passed"]
    code, said = run("inbox")
    assert code == 0 and len(said["unseen"]) == 5
    assert run("acknowledge", said["unseen"][0]["notice_id"]) == (0, {"acknowledged": True})
    assert run("acknowledge", "ntc_" + "0" * 32) == (1, {"acknowledged": False})


def test_the_erasing_of_research_is_watched_also_without_the_dispatcher(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """P3 of the review of 5c4023ae4."""
    stage = service(cloned_database_url, tmp_path)
    off = {"prep_dispatch_enabled": False, "research_exchange_folder": "Synthetic/Exchange"}
    beats = SqlHeartbeats(stage.comp.engine, PRINCIPAL)
    stage.comp.clock.now = utc_now()  # the database's own clock writes a heartbeat
    beats.beat("research_cleaning")
    assert dog(stage, **off).run() == ({}, 0)
    stage.comp.clock.now += 50 * MINUTE
    assert dog(stage, **off).run() == ({}, 0)
    stage.comp.clock.now += 15 * MINUTE
    assert dog(stage, **off).run() == ({"service_not_started": 1}, 0)
    (told,) = SqlNoticeInbox(stage.comp.engine, PRINCIPAL).unseen()
    assert told.content["part"] == "research_cleaning"
    with pytest.raises(SettingsError):
        dog(stage, prep_dispatch_enabled=False)


@pytest.mark.parametrize("dispatcher", [False, True])
def test_a_cleaning_that_never_ran_is_told_after_an_hour_and_not_at_once(
    cloned_database_url: str, tmp_path: Path, dispatcher: bool
) -> None:
    """R8 of the review of 2b309e58a: the watchdog may well turn before the first cleaning."""
    stage = service(cloned_database_url, tmp_path)
    on = {"prep_dispatch_enabled": dispatcher, "research_exchange_folder": "Synthetic/Exchange"}

    def missed() -> list[str]:
        dog(stage, **on).run()
        told = SqlNoticeInbox(stage.comp.engine, PRINCIPAL).unseen()
        return [one.content["part"] for one in told
                if one.content.get("part") == "research_cleaning"]  # fmt: skip

    stage.comp.clock.now = utc_now()
    assert missed() == []
    stage.comp.clock.now += 50 * MINUTE
    assert missed() == []
    stage.comp.clock.now += 15 * MINUTE
    assert missed() == ["research_cleaning"]


def test_with_the_switch_off_the_commands_open_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    off = Settings(database_url="postgresql+psycopg://nobody@localhost/my_pa_none")
    monkeypatch.setattr(prep_watch, "load_settings", lambda: off)

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("nothing is opened while the switch is off")

    monkeypatch.setattr(prep_watch, "create_database_engine", refuse)
    for command in ("watchdog", "check"):
        assert prep_watch.main([command]) == 0
        assert json.loads(capsys.readouterr().out) == {"off": True}
    # With a folder alone something has to be cleaned, and the watchdog looks after that.
    folder = off.model_copy(update={"research_exchange_folder": "Synthetic/Exchange"})
    monkeypatch.setattr(prep_watch, "load_settings", lambda: folder)
    with pytest.raises(AssertionError, match="nothing is opened"):
        prep_watch.main(["watchdog"])
    assert prep_watch.main(["check"]) == 0


# ---------------------------------------------------------- every series, and the standup


def another_series(stage: Service, key: str, title: str, hours: int = 30) -> None:
    """A second series with one coming Meeting, copied from the first."""
    start = stage.comp.clock.now + timedelta(hours=hours)
    with stage.comp.engine.begin() as link:
        for table, values in (
            ("meeting_series", {"meeting_series_id": key, "title": title}),
            ("meetings", {"meeting_id": key.replace("mser_", "mtg_"), "meeting_series_id": key,
                          "title": title, "start_at": start.isoformat(),
                          "end_at": (start + timedelta(hours=1)).isoformat()}),
        ):  # fmt: skip
            link.execute(
                text(f"INSERT INTO knowledge.{table} SELECT r.* FROM knowledge.{table} t,"  # noqa: S608
                     f" jsonb_populate_record(t, CAST(:v AS jsonb)) r WHERE t.meeting_series_id"
                     " = :of LIMIT 1"),
                {"v": json.dumps(values), "of": stage.series},
            )  # fmt: skip


def test_a_new_series_is_owned_without_anybody_when_all_are_wished_for(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    rules = json.loads(stage.settings.prep_dispatch_exclusions)
    left, new = "mser_syntheticleft01", "mser_syntheticnew001"
    stage.settings = stage.settings.model_copy(update={
        "prep_enrolled_series_ids": "all", "meeting_notebooks_standup_series_id": stage.series,
        "notebook_editions_upload_rule": "never_replace_report_duplicates",
        "prep_dispatch_exclusions": json.dumps({**rules, "series_ids": [left]}),
    })  # fmt: skip
    assert owner(stage) == frozenset()
    every_part_runs(stage)

    def renewed() -> dict[str, bool]:
        found = prep_watch.renew_checks(
            stage.settings, stage.comp.engine, PRINCIPAL, clock=stage.comp.clock
        )
        return {key: one.passed for key, one in found.items()}

    # The standup is a series like every other one.
    assert renewed() == {stage.series: True} and owner(stage) == {stage.series}
    assert renewed() == {}
    another_series(stage, new, "Invented new series")
    another_series(stage, left, "Invented left out")
    assert renewed() == {new: True} and owner(stage) == {stage.series, new}
    told = dog(stage)
    told.run()
    assert set(check_all(stage)) == {stage.series, new}
    # Named alone, a new one still waits for a person.
    stage.settings = stage.settings.model_copy(
        update={"prep_enrolled_series_ids": new + "," + left}
    )
    with stage.comp.engine.begin() as link:
        link.execute(text("DELETE FROM knowledge.prep_enrollment_checks"))
    assert renewed() == {}


@pytest.mark.parametrize(("hours", "watched"), [(23, True), (25, False)])
def test_a_meeting_is_looked_at_from_a_day_ahead_on(
    cloned_database_url: str, tmp_path: Path, hours: int, watched: bool
) -> None:
    stage = native(cloned_database_url, tmp_path)
    start = stage.first.entry().start_at + timedelta(days=1, hours=6)  # in the afternoon
    with stage.comp.engine.begin() as link:
        link.execute(text("UPDATE knowledge.meetings SET start_at = :s, end_at = :e"),
                     {"s": start, "e": start + timedelta(hours=1)})  # fmt: skip
    stage.comp.clock.now = start - timedelta(hours=hours)
    with patch.object(prep_watch._Reading, "has_basis", return_value=True) as looked:
        dog(stage).run()
    assert looked.called is watched


def check_all(stage: Service) -> dict[str, bool]:
    found = prep_watch.check_enrollment(
        stage.settings, stage.comp.engine, PRINCIPAL, clock=stage.comp.clock
    )
    return {key: one.passed for key, one in found.items()}


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE knowledge.meetings SET title = 'Canceled: x' WHERE meeting_id = :id",
        "UPDATE knowledge.meetings SET start_at = '2027-01-16T15:00Z', end_at ="
        " '2027-01-16T16:00Z' WHERE meeting_id = :id",
    ],
    ids=["cancelled", "on_a_saturday"],
)
def test_one_meeting_that_is_left_out_does_not_hold_its_series(
    cloned_database_url: str, tmp_path: Path, change: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    every_part_runs(stage)
    another_series(stage, "mser_synthetictwo001", "Invented two", hours=6)
    with stage.comp.engine.begin() as link:
        link.execute(text("UPDATE knowledge.meetings SET meeting_series_id = :s WHERE"
                          " meeting_id = :id"),
                     {"s": stage.series, "id": "mtg_synthetictwo001"})  # fmt: skip
        link.execute(text(change), {"id": "mtg_synthetictwo001"})
    assert check(stage, provider_admitted=True) == ()
    with stage.comp.engine.begin() as link:
        link.execute(text("UPDATE knowledge.meetings SET title = 'Canceled: x'"))
    assert {one.split(":")[0] for one in check(stage, provider_admitted=True)} == {
        "not_eligible_cancelled"
    }

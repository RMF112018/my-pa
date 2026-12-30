"""MPI-DDEP 07 final, I2, I3, I4 and I6: what was missed is told, a refresh has its basis, a
check of an enrolment ends, and no right of the worker's login goes unseen. The outcomes are in
`fixtures/final_r01_outcomes.json`; the names of the cases are the reviewer's.
"""

from __future__ import annotations

import shutil
from collections import Counter
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from my_pa.application.prep_dispatch import SubmitUncertainError
from my_pa.application.prep_write import PrepWriter
from my_pa.bootstrap import prep_watch
from my_pa.bootstrap.prep_notebooks import ResearchNotSeparateError, stored_research
from my_pa.domain.meeting.prep_dispatch import JobState, Phase
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.infrastructure.persistence.prep_writes import SqlPrepWriteRepository
from tests.database.test_prep_notebook_service import BRIEF, first, rows, service
from tests.database.test_prep_service import native, newer, written
from tests.database.test_prep_watch import before, check, dog, every_part_runs, kinds, owner
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import CONTROLLER, READER
from tests.ddep_joint.documents import plain
from tests.ddep_joint.invented import answer
from tests.ddep_joint.native import WORKER, NativeService
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.service import enroll, owned

pytestmark = pytest.mark.database


def sql(stage: Any, *said: str) -> None:  # noqa: ANN401
    with stage.comp.engine.begin() as link:
        for one in said:
            link.exec_driver_sql(one)


def initial(stage: NativeService) -> WorkerRun:
    return stage.through(stage.first, lambda request: answer(stage.first, request), plain())


def refresh(stage: NativeService, root: Path) -> WorkerRun:
    of = newer(stage, root)

    def update(request: Mapping[str, Any]) -> dict[str, Any]:
        given = answer(of, request, "material_delta", attempt="w2")
        given["claims"][0]["assertion"] = "Gate B opens on January 25."
        return given

    return stage.through(of, update, plain())


def both_told(stage: Any) -> tuple[int, int]:  # noqa: ANN401
    found = kinds(stage)
    return found["initial_prep_missed"], found["refresh_missed"]


# ------------------------------------------------------------------------------ I2


def test_q1_a_missed_prep_is_told_and_a_blank_notebook_does_not_end_it(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    start, seen = stage.first.entry().start_at, {}
    while stage.comp.clock.now < start:
        stage.plane()
        left = int((start - stage.comp.clock.now) / MINUTE)
        if left in (185, 175, 60, 50, 5):
            dog(stage).run()
            seen[left] = both_told(stage)
        stage.comp.clock.now += MINUTE
    assert seen == {185: (0, 0), 175: (1, 0), 60: (1, 0), 50: (1, 1), 5: (1, 1)}
    (edition,) = stage.comp.store.editions([stage.first.meeting_id])
    assert edition.confirmed_at is not None and not edition.prep_version
    # The blank notebook came 45 minutes before the start, so it was missed too, on its own.
    assert written(stage)[1] == 0 and kinds(stage)["missing_notebook"] == 1
    stage.comp.clock.now = start + 5 * MINUTE
    stage.new_process()
    dog(stage).run()
    assert both_told(stage) == (1, 1)


def test_a_held_job_and_a_meeting_that_is_left_out(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    stage.comp.clock.now = stage.first.entry().start_at - 300 * MINUTE
    stage.plane("prep_dispatch")
    sql(stage, "UPDATE knowledge.prep_dispatch_jobs SET body = jsonb_set(jsonb_set(body,"
               " '{state}', '\"held\"'), '{reason}', '\"dependency_unavailable\"')")  # fmt: skip
    before(stage, 50)
    dog(stage).run()  # the service has been silent for hours, and its jobs are still open
    assert both_told(stage) == (1, 1) and kinds(stage)["enrollment_held"] == 1
    every_part_runs(stage)
    dog(stage).run()
    assert both_told(stage) == (1, 1) and kinds(stage)["job_held"] == 2


def test_a_meeting_that_the_rules_leave_out_misses_no_prep(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    title = stage.first.entry().title.replace('"', "")
    out = f'{{"titles": ["{title}"], "series_titles": []}}'
    stage.settings = stage.settings.model_copy(update={"prep_dispatch_exclusions": out})
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now)
    before(stage, 50)
    dog(stage).run()
    assert both_told(stage) == (0, 0) and kinds(stage)["no_job"] == 0


# ------------------------------------------------------------------------------ I3


@pytest.mark.parametrize("name", ["W5", "W6"])
def test_a_process_that_ends_with_the_commit_leaves_the_refresh_its_basis(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Between the commit and the return there is nothing left to do, so nothing can be lost."""
    stage, real = native(cloned_database_url, tmp_path), PrepWriter.submit_job

    def ends(self: Any, job: Any, head: int) -> None:  # noqa: ANN401
        real(self, job, head)
        raise KeyboardInterrupt if name == "W5" else SubmitUncertainError

    with monkeypatch.context() as patch:
        patch.setattr(PrepWriter, "submit_job", ends)
        turn, ended = stage.plane, []

        def turns(*names: str) -> None:
            try:
                turn(*names)
            except KeyboardInterrupt:  # the process is gone, and another one starts
                ended.append(1)
                stage.new_process()

        patch.setattr(stage, "plane", turns)
        initial(stage)
        assert len(ended) == (name == "W5")
    assert stage.job(Phase.INITIAL).state is JobState.VERIFIED
    counts = [rows(stage, name) for name in ("meeting_prep_versions", "prep_write_receipts",
                                             "prep_research_earlier")]  # fmt: skip
    assert counts == [1, 1, 1]
    assert refresh(stage, tmp_path).outcome == "verified"
    assert rows(stage, "meeting_prep_versions") == rows(stage, "prep_write_receipts") == 2
    assert kinds(stage)["no_basis_for_the_refresh"] == 0


def test_w5b_a_write_that_fails_after_the_basis_leaves_neither(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = service(cloned_database_url, tmp_path)
    real = SqlPrepWriteRepository.keep_basis

    def fails(self: Any, *said: Any) -> None:  # noqa: ANN401
        real(self, *said)
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(SqlPrepWriteRepository, "keep_basis", fails)
    assert first(stage).outcome != "verified"
    for name in ("meeting_prep_versions", "prep_write_receipts", "prep_research_earlier"):
        assert rows(stage, name) == 0


@pytest.mark.parametrize(
    "change",
    ["DELETE FROM knowledge.prep_research_earlier",
     "UPDATE knowledge.prep_research_earlier SET body = '\\x7b7d'"],
    ids=["gone", "unreadable"],
)  # fmt: skip
def test_a_basis_that_is_not_there_refuses_the_refresh_and_is_told(
    cloned_database_url: str, tmp_path: Path, change: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    assert initial(stage).outcome == "verified"
    sql(stage, change)
    dog(stage).run()
    assert kinds(stage)["no_basis_for_the_refresh"] == 1
    run = refresh(stage, tmp_path)
    assert run.outcome != "verified" and "nothing_to_compare_with" in run.reasons
    assert rows(stage, "meeting_prep_versions") == 1
    before(stage, 20)
    dog(stage).run()
    assert both_told(stage) == (0, 1) and kinds(stage)["no_basis_for_the_refresh"] == 1


# ------------------------------------------------------------------------------ I4

READER_GONE = (
    "UPDATE knowledge.research_role_members SET revoked_at = clock_timestamp()"
    " WHERE part = 'reader'"
)


def lapse(stage: Any, how: str) -> None:  # noqa: ANN401
    if how in ("reader", "all"):
        sql(stage, READER_GONE)
    if how in ("volume", "all"):
        shutil.rmtree(stage.settings.notebook_editions_attempts_dir)
    if how in ("old", "all"):
        stage.comp.clock.now += timedelta(days=30)
    if how == "silent":
        sql(stage, "UPDATE knowledge.prep_service_heartbeats SET at = at - interval '2 hours'")


@pytest.mark.parametrize("how", ["all", "reader", "volume", "old", "silent"])
def test_q2_a_check_holds_only_while_things_are_as_it_found_them(
    cloned_database_url: str, tmp_path: Path, how: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    every_part_runs(stage)
    assert owner(stage) == {stage.series}
    lapse(stage, how)
    assert owner(stage) == frozenset()


def test_a_check_that_ends_before_anybody_began_gives_the_meeting_back_without_a_restart(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    stage.comp.older._settings = owned(stage)
    stage.comp.clock.now = stage.first.entry().start_at - 300 * MINUTE
    stage.plane("prep_dispatch")
    assert {job.state for job in stage.comp.ledger.latest_revision(stage.first.meeting_id)} <= {
        JobState.PLANNED, JobState.OFFERED}  # fmt: skip
    sql(stage, READER_GONE)
    stage.plane()
    jobs = stage.comp.ledger.latest_revision(stage.first.meeting_id)
    assert {(job.state, job.reason) for job in jobs} == {(JobState.CANCELLED, "not_enrolled")}
    with stage.comp.engine.begin() as link:
        stage.native.write(link, stage.first.meeting_id, BRIEF.decode())
    before(stage, 50)
    stage.plane()
    assert stage.comp.cloud.calls == [] and stage.comp.older_step() == {"delivered": 1}
    # The check is made again and passes: the older step's notebook stays the only one.
    sql(stage, "UPDATE knowledge.research_role_members SET revoked_at = NULL")
    assert owner(stage) == {stage.series}
    stage.plane()
    assert stage.comp.cloud.calls == [] and len(stage.comp.uploader.puts) == 1


def test_a_meeting_that_was_begun_is_finished_by_the_step_that_began_it(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    stage.comp.older._settings = owned(stage)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now, "held")
    assert owner(stage) == frozenset() and run.job_id is not None
    stage.new_process()
    assert initial(stage).outcome == "verified"
    before(stage, 50)
    assert stage.comp.older_step() == {"edition_owned": 1} and stage.comp.uploader.puts == []
    assert len(stage.comp.cloud.calls) == 1
    dog(stage).run()
    assert kinds(stage)["enrollment_held"] == 1


def test_a_check_is_made_again_when_it_is_due_and_only_if_it_had_passed(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)

    def renew(admitted: bool = True) -> list[bool]:
        found = prep_watch.renew_checks(
            stage.settings, stage.comp.engine, PRINCIPAL, provider_admitted=admitted,
            clock=stage.comp.clock,
        )  # fmt: skip
        return [one.passed for one in found.values()]

    every_part_runs(stage)
    assert check(stage, provider_admitted=True) == ()
    assert renew() == []  # not due
    sql(stage, "UPDATE knowledge.prep_enrollment_checks SET checked_at = checked_at"
               " - interval '13 hours'")  # fmt: skip
    many = rows(stage, "prep_enrollment_checks")
    # One that does not pass now is no new answer; the old one ends by itself.
    assert renew(admitted=False) == [False] and rows(stage, "prep_enrollment_checks") == many
    assert owner(stage) == {stage.series}
    assert renew() == [True] and rows(stage, "prep_enrollment_checks") == many + 1
    assert check(stage) != () and owner(stage) == frozenset()
    stage.comp.clock.now += timedelta(hours=13)
    every_part_runs(stage)
    assert renew() == []  # it did not pass: a person asks again


# ------------------------------------------------------------------------------ I6

RECORDS, PARTS = "knowledge.research_records", "knowledge.research_role_members"
SHARED = "simulated-shared-rights"


def composed(stage: NativeService) -> tuple[str, ...]:
    try:
        stored_research(stage.engines[WORKER], PRINCIPAL)
    except ResearchNotSeparateError as error:
        return error.reasons
    return ()


@pytest.mark.parametrize(
    ("give", "why"),
    [
        (f'GRANT INSERT (kind, body) ON {RECORDS} TO "{WORKER}"', "login_may_write_the_records"),
        (f'GRANT UPDATE (part) ON {PARTS} TO "{WORKER}"', "login_may_write_the_records"),
        (f"GRANT INSERT (kind) ON {RECORDS} TO PUBLIC", "login_may_write_the_records"),
        (f'GRANT INSERT (kind) ON {RECORDS} TO "{SHARED}";GRANT "{SHARED}" TO "{WORKER}"',
         "login_may_write_the_records"),
        (f'GRANT DELETE ON {PARTS} TO "{SHARED}";'
         f'GRANT "{SHARED}" TO "{WORKER}" WITH INHERIT FALSE', "login_may_write_the_records"),
        (f'ALTER SCHEMA knowledge OWNER TO "{WORKER}"', "login_owns_the_schema"),
        (f'ALTER SCHEMA knowledge OWNER TO "{SHARED}";'
         f'GRANT "{SHARED}" TO "{WORKER}" WITH INHERIT FALSE', "login_owns_the_schema"),
        (f'GRANT "{READER}" TO "{WORKER}" WITH INHERIT FALSE',
         "one_part_has_the_role_of_another"),
        (f'GRANT "{READER}" TO "{CONTROLLER}" WITH INHERIT FALSE',
         "one_part_has_the_role_of_another"),
    ],
    ids=["R1-insert", "R1-update", "R1-public", "R2-inherited", "R2-can-take", "schema",
         "schema-can-take", "R3-worker-reader",
         "R3-controller-reader"],
)  # fmt: skip
def test_no_right_of_the_login_goes_unseen(
    cloned_database_url: str, tmp_path: Path, give: str, why: str
) -> None:
    """In one transaction that is rolled back, because roles are of the cluster."""
    from my_pa.infrastructure.persistence.prep_service import role_faults_in

    stage = native(cloned_database_url, tmp_path)
    assert composed(stage) == ()
    with stage.comp.engine.connect() as link, link.begin() as undo:
        link.execute(text("SELECT pg_advisory_xact_lock(7070707)"))
        if SHARED in give:
            link.exec_driver_sql(f'CREATE ROLE "{SHARED}" NOLOGIN')
        for one in give.split(";"):
            link.exec_driver_sql(one)
        link.exec_driver_sql(f'SET LOCAL SESSION AUTHORIZATION "{WORKER}"')
        reasons = role_faults_in(link, PRINCIPAL)
        undo.rollback()
    assert any(one.startswith(why) for one in reasons), reasons
    assert composed(stage) == ()


def test_r1_a_right_that_is_committed_keeps_the_research_side_out(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    sql(stage, f'GRANT UPDATE (part) ON {PARTS} TO "{WORKER}"')
    assert composed(stage) != ()
    assert Counter(composed(stage)).most_common(1)[0][1] == 1

"""MPI-DDEP 07, service capability B: the prep worker of the product, end to end.

`tests/ddep_joint/native.py` has the logins and the parts around it. The outcomes were written
down before the code (`fixtures/capability_r01_outcomes.json`, part `service`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.joint_research import moment
from my_pa.bootstrap.prep_notebooks import ResearchNotSeparateError, stored_research
from my_pa.domain.meeting.notebook_edition import EditionState
from my_pa.domain.meeting.prep_dispatch import JobState, Phase
from my_pa.domain.meeting.prep_run import WorkerStage
from tests.database.test_prep_notebook_service import (
    PROJECT,
    put_register,
    register_files,
    rows,
)
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import CONTROLLER, OWNER, READER
from tests.ddep_joint.documents import plain
from tests.ddep_joint.invented import LATE, LOG, OLD, SOURCES, answer, packet, source
from tests.ddep_joint.native import WORKER, NativeService
from tests.ddep_joint.packets import MINUTE, Packet
from tests.ddep_joint.service import enroll, in_series

pytestmark = pytest.mark.database


def native(url: str, root: Path) -> NativeService:
    engine = create_engine(url)
    put_register(engine, moment(OLD))
    engine.dispose()
    of = in_series(packet(root / "initial", sources=(*SOURCES, *register_files(url))), PROJECT)
    return NativeService(url, root / "run", of)


def newer(stage: NativeService, root: Path) -> Packet:
    log = source("fern-log", "DOCUMENTS", LOG.replace("22", "25"), version="2",
                 available_at=LATE, effective_at=LATE, authority="controlling")  # fmt: skip
    rest = (*SOURCES, log, *register_files(stage.url))
    return in_series(packet(root / "refresh", "refresh", rest), PROJECT)


def written(stage: NativeService) -> tuple[int, ...]:
    """Orders, receipts, preps and uploads."""
    tables = ("prep_write_orders", "prep_write_receipts", "meeting_prep_versions")
    return (*(rows(stage, one) for one in tables), len(stage.comp.cloud.calls))


def test_the_worker_makes_a_prep_and_its_update_by_the_products_own_steps(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.through(stage.first, lambda request: answer(stage.first, request), plain())
    assert (run.outcome, run.reasons) == ("verified", ())
    assert [name for name, _ in run.passed] == [
        "wanting_request", "researching", "handing_over", "ended",
    ]  # fmt: skip
    assert written(stage) == (1, 1, 1, 1)
    of = newer(stage, tmp_path)

    def update(request: Mapping[str, Any]) -> dict[str, Any]:
        given = answer(of, request, "material_delta", attempt="w2")
        given["claims"][0]["assertion"] = "Gate B opens on January 25."
        return given

    run = stage.through(of, update, plain())
    assert (run.outcome, run.reasons) == ("verified", ())
    editions = stage.comp.store.editions([stage.first.meeting_id])
    assert [one.state for one in editions] == [EditionState.CONFIRMED] * 2
    assert rows(stage, "prep_write_receipts") == 2
    assert stage.job(Phase.REFRESH).state is JobState.VERIFIED
    # A wake that comes again, or late, is one more turn of the step: nothing happens twice.
    before = written(stage)
    assert before == (2, 2, 2, 2)
    for _ in range(3):
        stage.plane()
    assert written(stage) == before


def test_a_new_process_goes_on_at_each_stage(cloned_database_url: str, tmp_path: Path) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.new_process()
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.ask(stage.first, run)
    stage.plane("prep_worker")
    stage.new_process()
    stage.research(stage.first, request, answer(stage.first, request), plain())
    stage.new_process()
    stage.plane("prep_worker")
    (done,) = stage.runs.of_job(run.job_id or "")
    assert (done.run_id, done.outcome) == (run.run_id, "verified")
    assert rows(stage, "prep_write_receipts") == 1


def test_a_hand_over_that_was_cut_off_is_not_made_a_second_time(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.ask(stage.first, run)
    stage.plane("prep_worker")

    def cut_off(*_: object, **__: object) -> None:
        raise ConnectionError("the process is gone")

    with monkeypatch.context() as patch:
        patch.setattr("my_pa.application.prep_handover.PrepHandover.hand_over", cut_off)
        stage.research(stage.first, request, answer(stage.first, request), plain())
        stage.plane("prep_worker")
    assert stage.run_at(WorkerStage.HANDING_OVER) is not None
    stage.new_process()
    stage.plane("prep_worker")
    done = stage.runs.of_job(run.job_id or "")[0]
    assert (done.outcome, done.reasons) == ("interrupted", ("nothing_was_sent",))
    assert rows(stage, "meeting_prep_versions") == 0
    # The job is free for a new attempt, which has a request and a research of its own.
    again = stage.until(WorkerStage.WANTING_REQUEST)
    assert again.job_id == run.job_id and again.attempt == 2


def test_two_workers_never_have_one_job(cloned_database_url: str, tmp_path: Path) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    assert len(stage.parts.workers) == 2
    for _ in range(3):
        stage.plane("prep_worker", "prep_dispatch")
    found = [stage.runs.open_run(one.name) for one in stage.parts.workers]
    assert sorted(one.stage.value for one in found if one) == ["claiming", "wanting_request"]
    assert len(stage.runs.of_job(run.job_id or "")) == 1


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("SET start_at = start_at + interval '30 minutes', end_at = end_at + interval '1 hour',"
         " version = version + 1", "moved"),
        ("SET status = 'cancelled', cancelled_at = now(), version = version + 1", "cancelled"),
    ],
    ids=["moved", "cancelled"],
)  # fmt: skip
def test_a_meeting_that_moved_or_was_cancelled_ends_the_work(
    cloned_database_url: str, tmp_path: Path, change: str, why: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    with stage.comp.engine.begin() as link:
        link.execute(text(f"UPDATE knowledge.meetings {change}"))
    for _ in range(6):
        stage.comp.clock.now += 5 * MINUTE
        stage.plane("prep_dispatch", "prep_worker")
    done = stage.runs.of_job(run.job_id or "")[0]
    assert done.stage is WorkerStage.ENDED and (done.outcome or "").startswith("stopped:"), why
    assert rows(stage, "meeting_prep_versions") == 0


@pytest.mark.parametrize(
    ("spoil", "why"),
    [
        (lambda r: r["binding"].update(job_id="pdj_" + "0" * 32), "request_of_another_job_id"),
        (lambda r: r["binding"]["roster_receipt"].update(sha256="0" * 64),
         "request_of_another_roster"),
        (lambda r: r.update(topics=[{}]), "malformed"),
    ],
    ids=["job", "roster", "malformed"],
)  # fmt: skip
def test_a_request_that_is_not_of_this_attempt_is_refused(
    cloned_database_url: str, tmp_path: Path, spoil: Any, why: str  # noqa: ANN401
) -> None:  # fmt: skip
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.request_of(stage.first, run)
    spoil(request)
    stage.ask(stage.first, run, request=request)
    stage.plane("prep_worker")
    done = stage.runs.of_job(run.job_id or "")[0]
    assert (done.outcome, done.reasons) == ("request_refused", (why,))
    assert rows(stage, "meeting_prep_versions") == 0


def test_a_claim_is_renewed_while_the_research_goes_on(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    begun = stage.job(Phase.INITIAL).lease_until
    assert begun is not None
    while stage.comp.clock.now < begun + 5 * MINUTE:
        stage.plane("prep_worker")
        stage.comp.clock.now += MINUTE
    job = stage.job(Phase.INITIAL)
    assert job.lease_until is not None and job.lease_until > begun
    assert (job.state, job.attempt) == (JobState.CLAIMED, run.attempt)


def test_a_worker_that_was_away_too_long_writes_nothing_with_its_old_claim(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.ask(stage.first, run)
    stage.plane("prep_worker")
    stage.research(stage.first, request, answer(stage.first, request), plain())
    lease = stage.job(Phase.INITIAL).lease_until
    assert lease is not None
    stage.comp.clock.now = lease + MINUTE
    # Everything is there to be handed over; only the claim is over.
    stage.plane("prep_dispatch")
    stage.plane("prep_worker")
    old = stage.runs.of_job(run.job_id or "")[0]
    assert old.stage is WorkerStage.ENDED and (old.outcome or "").startswith("stopped:")
    assert written(stage) == (0, 0, 0, 0)


def test_without_a_request_the_deadline_passes_and_nothing_is_written(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    start = stage.first.entry().start_at
    while stage.comp.clock.now < start + 10 * MINUTE:
        stage.plane("prep_dispatch", "prep_worker")
        stage.comp.clock.now += 5 * MINUTE
    assert stage.runs.of_job(run.job_id or "")[0].stage is WorkerStage.ENDED
    assert written(stage) == (0, 0, 0, 0)
    assert not stage.comp.ledger.open_page(None, 1)


def test_an_excluded_meeting_gets_no_job_and_no_claim(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    names = json.dumps({"titles": [stage.first.entry().title], "series_titles": []})
    changed = stage.settings.model_copy(update={"prep_dispatch_exclusions": names})
    stage.settings = changed
    enroll(stage.comp.engine, changed, stage.series, stage.comp.clock.now)
    stage.new_process()
    with pytest.raises(RuntimeError, match="no worker came to"):
        stage.until(WorkerStage.WANTING_REQUEST)
    # Its notebook has no prep in it, as the older step makes one for such a Meeting.
    assert rows(stage, "prep_dispatch_jobs") == 0 and written(stage)[:3] == (0, 0, 0)


def test_an_attempt_that_was_used_before_is_not_used_again(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.ask(stage.first, run)
    stage.plane("prep_worker")
    made, _ = stage.research(stage.first, request, answer(stage.first, request), plain())
    used = {str(one["attempt_id"]) for one in made.reports}
    with stage.comp.engine.begin() as link:
        for one in used:
            link.execute(
                text("INSERT INTO knowledge.prep_research_attempts VALUES (:me, :one)"),
                {"me": PRINCIPAL, "one": one},
            )
    stage.plane("prep_worker")
    done = stage.runs.of_job(run.job_id or "")[0]
    assert done.outcome != "verified" and any("used" in why for why in done.reasons), done.reasons
    assert written(stage) == (0, 0, 0, 0)


# ------------------------------------------------------------------------ who may store what

RECORDS = "INSERT INTO knowledge.research_records (principal_id, kind, name, body, request_id,"
VALUES = " sha256, written_by, written_at) VALUES (:me, :kind, 'x', 'x', 'r', '', :by, now())"
OWN = {
    OWNER: {"approval"},
    CONTROLLER: {"request", "policy", "authorization"},
    READER: {"evidence", "capture", "judgement", "finished"},
    WORKER: set(),
}


def stores(stage: NativeService, login: str, kind: str, by: str = READER) -> bool:
    try:
        with stage.engines[login].begin() as link:
            link.execute(text(RECORDS + VALUES), {"me": PRINCIPAL, "kind": kind, "by": by})
    except DBAPIError as error:
        assert getattr(error.orig, "sqlstate", None) == "42501"
        return False
    return True


def test_each_login_stores_only_its_own_kinds_and_under_its_own_name(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    for login in OWN:
        for kind in set().union(*OWN.values()):
            assert stores(stage, login, kind) is (kind in OWN[login]), (login, kind)
    with stage.comp.engine.connect() as link:
        found = link.execute(
            text("SELECT kind, written_by, sha256 FROM knowledge.research_records")
        ).all()
    # Each said that the reader wrote it. The database knows better, and it knows the digest.
    assert {(row.kind, row.written_by) for row in found} == {
        (kind, login) for login, kinds in OWN.items() for kind in kinds
    }
    assert {row.sha256 for row in found} == {hashlib.sha256(b"x").hexdigest()}


@pytest.mark.parametrize("login", [WORKER, READER, CONTROLLER, OWNER])
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE knowledge.research_records SET written_by = 'simulated-reader'",
        "DELETE FROM knowledge.research_records",
        "TRUNCATE knowledge.research_records",
        "UPDATE knowledge.research_role_members SET part = 'reader'",
        "INSERT INTO knowledge.research_role_members (principal_id, member, part)"
        " VALUES ('prn_other0001', 'x', 'owner')",
        "ALTER TABLE knowledge.research_records DISABLE TRIGGER ALL",
        "CREATE OR REPLACE FUNCTION knowledge.research_store_clock() RETURNS timestamptz"
        " LANGUAGE sql AS $$ SELECT now() $$",
        'SET ROLE "simulated-reader"; ALTER TABLE knowledge.research_records OWNER TO CURRENT_USER',
    ],
)
def test_no_login_can_change_what_is_stored_or_who_has_a_part(
    cloned_database_url: str, tmp_path: Path, login: str, statement: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    assert stores(stage, READER, "capture")
    with pytest.raises(DBAPIError) as refused, stage.engines[login].begin() as link:
        link.exec_driver_sql(statement)
    assert getattr(refused.value.orig, "sqlstate", None) == "42501"


def test_even_the_owner_of_the_table_changes_no_record(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = native(cloned_database_url, tmp_path)
    assert stores(stage, READER, "capture")
    for statement in (
        "UPDATE knowledge.research_records SET name = 'y'",
        "DELETE FROM knowledge.research_records",
        "TRUNCATE knowledge.research_records",
    ):
        with pytest.raises(DBAPIError) as refused, stage.comp.engine.begin() as link:
            link.execute(text(statement))
        assert getattr(refused.value.orig, "sqlstate", None) == "23001"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (f'GRANT INSERT ON knowledge.research_records TO "{WORKER}"',
         "login_may_write_the_records"),
        (f'GRANT UPDATE ON knowledge.research_role_members TO "{WORKER}"',
         "login_may_write_the_records"),
        ("UPDATE knowledge.research_role_members SET part = 'reader'"
         " WHERE member = 'simulated-worker'",
         "login_is_no_worker"),
        ("DELETE FROM knowledge.research_role_members WHERE member = 'simulated-reader'",
         "no_reader"),
        ("UPDATE knowledge.research_role_members SET revoked_at = clock_timestamp()"
         " WHERE member = 'simulated-owner'", "no_owner"),
    ],
)  # fmt: skip
def test_the_research_side_is_not_composed_for_a_login_that_could_vouch_for_itself(
    cloned_database_url: str, tmp_path: Path, change: str, why: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql(change)
    with pytest.raises(ResearchNotSeparateError) as refused:
        stored_research(stage.engines[WORKER], PRINCIPAL)
    assert why in refused.value.reasons
    # The login that made the tables, as an installation has it today, is refused as well.
    with pytest.raises(ResearchNotSeparateError) as refused:
        stored_research(stage.comp.engine, PRINCIPAL)
    assert "login_owns_the_records" in refused.value.reasons


def test_the_worker_that_is_installed_has_no_way_to_the_research_side(
    cloned_database_url: str, tmp_path: Path
) -> None:
    from apps import worker

    stage = native(cloned_database_url, tmp_path)
    settings = stage.settings.model_copy(update={"database_url": stage.logins[WORKER]})
    steps = worker.prep_notebook_steps(settings, stage.engines[WORKER], PRINCIPAL)
    assert "prep_worker" not in {step.name for step in steps}


def _no_judgements(stage: NativeService) -> None:
    """The reader's part is revoked after it stored everything."""
    with stage.comp.engine.begin() as link:
        link.execute(
            text("UPDATE knowledge.research_role_members SET revoked_at = clock_timestamp()"
                 " WHERE member = :n"), {"n": READER},
        )  # fmt: skip


def _takes_back(kind: str) -> Any:  # noqa: ANN401
    def change(stage: NativeService) -> None:
        with stage.comp.engine.connect() as link:
            shas = link.scalars(
                text("SELECT sha256 FROM knowledge.research_records WHERE kind = :k"), {"k": kind}
            ).all()
        assert shas
        for sha in shas:
            stage.store(READER, "withdrawal", sha, b"{}")

    return change


@pytest.mark.parametrize(
    ("change", "waits"),
    [
        (_no_judgements, True),
        (_takes_back("finished"), True),
        (_takes_back("capture"), False),
        (_takes_back("judgement"), False),
        (_takes_back("evidence"), False),
    ],
    ids=["reader_revoked", "finish_taken_back", "captures_taken_back", "judgements_taken_back",
         "evidence_taken_back"],
)  # fmt: skip
def test_what_was_taken_back_counts_no_more(
    cloned_database_url: str, tmp_path: Path, change: Any, waits: bool  # noqa: ANN401
) -> None:  # fmt: skip
    stage = native(cloned_database_url, tmp_path)
    run = stage.until(WorkerStage.WANTING_REQUEST)
    stage.comp.clock.now = max(stage.comp.clock.now, stage.first.cutoff)
    request = stage.ask(stage.first, run)
    stage.plane("prep_worker")
    stage.research(stage.first, request, answer(stage.first, request), plain())
    change(stage)
    for _ in range(2):
        stage.plane("prep_worker")
    done = stage.runs.of_job(run.job_id or "")[0]
    assert (done.stage is WorkerStage.RESEARCHING) is waits
    assert done.outcome != "verified" and rows(stage, "meeting_prep_versions") == 0

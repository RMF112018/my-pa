"""MPI-DDEP 07 SI-02 to SI-07: the product's own steps and hand-over on a real database.

Everything outside is fake (`tests.ddep_joint.service`), and all of it is invented.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import apps.worker as worker
import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.brief_document import READING
from my_pa.application.joint_research import moment
from my_pa.application.open_items import OpenItemsError
from my_pa.application.prep_dispatch import Draft
from my_pa.application.prep_dispatch_report import LedgerInUseError
from my_pa.application.prep_handoff import canonical
from my_pa.application.research_admission import Roster
from my_pa.application.research_basis import earlier_bytes
from my_pa.bootstrap.meeting_notebooks import MEETING_NOTEBOOKS_LOCK_KEY
from my_pa.bootstrap.prep_dispatch_report import prep_dispatch_report
from my_pa.bootstrap.prep_notebooks import PrepPorts
from my_pa.bootstrap.settings import Settings
from my_pa.domain.meeting.notebook_edition import EditionPhase, EditionState
from my_pa.domain.meeting.prep_dispatch import DependencyCheck, JobState, Phase
from my_pa.domain.meeting.prep_sources import RegisterReading
from my_pa.infrastructure.persistence.prep_sources import SqlOpenItemRegister
from my_pa.infrastructure.persistence.prep_watch import SqlNoticeInbox
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_integration.open_items import FOLDER as CONTROLS
from tests.ddep_joint.documents import FIRST_ITEM, SECOND_ITEM, Reader, coded, part, plain
from tests.ddep_joint.invented import BRIEF, LATE, LOG, OLD, SOURCES, answer, packet, source
from tests.ddep_joint.packets import MINUTE, Packet
from tests.ddep_joint.service import Service, in_series, owned, service_settings

pytestmark = pytest.mark.database


PROJECT = "prj_synthetic0001"
PLAIN, TABLES = plain(), coded()


def put_register(engine: Engine, at: datetime) -> None:
    """Two open Constraints, a closed one and a draft, and one of somebody else."""
    said = {"p": PROJECT, "me": PRINCIPAL, "at": at}
    with engine.begin() as link:
        link.execute(
            text(
                "INSERT INTO knowledge.projects (project_id, principal_id, name, state,"
                " participants, opened_at, created_at, updated_at)"
                " VALUES (:p, :me, 'Fern Hall', 'active', '[]', :at, :at, :at)"
            ),
            said,
        )
        link.execute(
            text(
                "INSERT INTO knowledge.constraint_categories (category_id, principal_id,"
                " project_id, prefix, title, created_at, updated_at)"
                " VALUES ('ccat_synthetic0001', :me, :p, 'ACC', 'Access', :at, :at)"
            ),
            said,
        )
        for n, (words, state, due) in enumerate(
            (
                ("Order the gate hinge", "in_progress", "2027-01-20"),
                ("Name the lift operator", "identified", "2027-01-25"),
                ("Paint the gate", "closed", "2027-01-10"),
            ),
            start=1,
        ):
            link.execute(
                text(
                    "INSERT INTO knowledge.project_constraints (constraint_id, principal_id,"
                    " project_id, category_id, constraint_code, description, date_identified,"
                    " lifecycle_state, due_date, completion_date, origin, published_at,"
                    " created_at, updated_at) VALUES (:id, :me, :p, 'ccat_synthetic0001', :code,"
                    " :words, '2027-01-04', :state, :due, :done, 'product', :at, :at, :at)"
                ),
                said
                | {
                    "id": f"cst_synthetic000{n}",
                    "code": f"ACC-00{n}",
                    "words": words,
                    "state": state,
                    "due": due,
                    "done": "2027-01-09" if state == "closed" else None,
                },
            )
        link.execute(
            text(
                "INSERT INTO knowledge.project_constraint_parties (party_assignment_id,"
                " principal_id, constraint_id, role, ordinal, party_kind, display_label,"
                " created_at, updated_at) VALUES ('cpty_synthetic0001', :me,"
                " 'cst_synthetic0001', 'responsible', 0, 'unresolved', 'Ada Moss', :at, :at)"
            ),
            said,
        )


def register_files(url: str) -> tuple[dict[str, Any], ...]:
    """The register and its rows as files, as the reader finds them."""
    engine = create_engine(url)
    found = SqlOpenItemRegister(engine, PRINCIPAL).read(PROJECT)
    engine.dispose()
    words = {key: text_ for (key, _), text_ in found.passages.texts.items()}
    return tuple(
        source(
            one.source_id, "DOCUMENTS", words.get(one.key, found.record.decode()),
            version=one.version,
        )
        for one in found.receipts
    )  # fmt: skip


def service(
    url: str,
    root: Path,
    project: str | None = PROJECT,
    **made: Any,  # noqa: ANN401
) -> Service:
    """Every Meeting here is of a project that has a register: without one nothing is written."""
    engine = create_engine(url)
    put_register(engine, moment(OLD))
    engine.dispose()
    of = in_series(packet(root / "initial", sources=(*SOURCES, *register_files(url))), PROJECT)
    if project is None:
        of = without_a_project(of)
    return Service(url, root / "run", of, register=True, **made)


def without_a_project(of: Packet) -> Packet:
    path = of.folder / "PACKET.json"
    document = json.loads(path.read_text())
    document["occurrence"]["project_id"] = None
    path.write_text(json.dumps(document))
    return Packet.load(of.folder)


def first(
    stage: Service, document: bytes | None = PLAIN, **said: Any  # noqa: ANN401
) -> Any:  # noqa: ANN401  # fmt: skip
    given = answer(stage.first, stage.request(stage.first))
    return stage.serve(stage.first, given, document, **said)


def later(
    stage: Service, root: Path, text_: str = LOG.replace("22", "25"),
    document: bytes | None = PLAIN, **said: Any,  # noqa: ANN401
) -> Any:  # noqa: ANN401  # fmt: skip
    newer = SOURCES[1] | {"version": "2", "available_at": LATE, "text": text_}
    of = in_series(
        packet(
            root / "refresh",
            "refresh",
            (*SOURCES[:2], newer, SOURCES[2], *register_files(stage.url)),
        ),
        PROJECT,
    )
    given = answer(of, stage.request(of), "material_delta", attempt="w2")
    # The worker's claim is what the newer log says.
    given["claims"][0]["assertion"] = "Gate B opens on January 25."
    return stage.serve(of, given, document, **said)


def rows(stage: Service, table: str) -> int:
    with stage.comp.engine.connect() as connection:
        return int(connection.scalar(text(f"SELECT count(*) FROM knowledge.{table}")) or 0)  # noqa: S608


def test_t02_a_prep_and_its_refresh_go_through_the_products_own_steps_once(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert [step.name for step in stage.steps] == [
        "prep_dispatch", "notebook_editions", "notebook_notices",
    ]  # fmt: skip
    one = first(stage)
    assert (one.outcome, one.reasons) == ("verified", ())
    (primary,) = stage.comp.store.editions([stage.first.meeting_id])
    assert (primary.phase, primary.state) == (EditionPhase.PRIMARY, EditionState.CONFIRMED)
    assert len(stage.native.sent) == len(stage.comp.cloud.calls) == 1
    jobs = stage.comp.ledger.latest_revision(stage.first.meeting_id)
    job = next(job for job in jobs if job.phase is Phase.INITIAL)
    assert job.state is JobState.VERIFIED and job.prep_version == primary.prep_version == 1
    assert {str(receipt.stage) for receipt in job.receipts} >= {"nas", "remote_ack"}

    stage.new_process()
    two = later(stage, tmp_path)
    assert (two.outcome, two.reasons) == ("verified", ())
    editions = stage.comp.store.editions([stage.first.meeting_id])
    assert [e.phase for e in editions] == [EditionPhase.PRIMARY, EditionPhase.UPDATE]
    assert editions[1].parent_id == primary.edition_id
    assert len(stage.native.sent) == len(stage.comp.cloud.calls) == 2
    # The update went to the tablet, so there is nothing to tell of what is not there.
    assert stage.sink.calls == []
    assert rows(stage, "meeting_notebook_deliveries") == 0


def _others(parts: dict[str, Any]) -> None:
    for body in parts["captures"]:
        body["attempt_id"] = "another"


def _no_roles(parts: dict[str, Any]) -> None:
    parts["people"] = Roster("", frozenset(), frozenset(), frozenset())


@pytest.mark.parametrize(
    ("spoil", "why"),
    [
        (_others, "receipt_differs_from_its_trace"),
        (lambda parts: parts.update(reader="simulated-worker"), "trace_of_another_reader"),
        (_no_roles, "roles_not_separate"),
    ],
    ids=["capture_of_another_attempt", "a_worker_as_reader", "nobody_named"],
)
def test_t02_a_run_that_the_stores_do_not_bear_out_leaves_nothing_behind(
    cloned_database_url: str, tmp_path: Path, spoil: Any, why: str  # noqa: ANN401
) -> None:  # fmt: skip
    stage = service(cloned_database_url, tmp_path)
    said = first(stage, spoil=spoil)
    assert said.outcome == "refused_by_bridge" and any(why in one for one in said.reasons), said
    assert stage.native.sent == [] and stage.comp.cloud.calls == []
    assert rows(stage, "meeting_prep_versions") == 0
    found = stage.comp.store.editions([stage.first.meeting_id])
    assert not any(edition.state.possibly_sent for edition in found)


def test_t02_with_the_ports_that_the_product_has_today_nothing_can_be_written(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = service(cloned_database_url, tmp_path, production=True)

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("no program is started")

    monkeypatch.setattr("subprocess.run", refuse)
    monkeypatch.setattr("subprocess.Popen", refuse)
    assert stage.parts.handover is None  # there is no way in for research
    keeper, job = stage.claim(stage.first)
    entry = stage.comp.roster.occurrence(job.meeting_id)
    assert entry is not None
    outcome = keeper.commit(
        Draft("0" * 64, entry.version, 0, stage.comp.clock.now, (DependencyCheck("log", "1"),))
    )
    # The write is My PA's own now, and nothing was laid for it.
    assert outcome is not None and outcome.value == "refused"
    job = next(j for j in stage.comp.ledger.latest_revision(job.meeting_id) if j.attempt)
    assert job.reason == "submit_refused:no_order_for_this_brief"
    assert stage.native.sent == [] and rows(stage, "meeting_prep_versions") == 0
    # A prep of the dispatcher that is there all the same: its notebook is held.
    monkeypatch.setattr("my_pa.bootstrap.prep_notebooks.prep_admission", lambda jobs, seen: None)
    monkeypatch.setattr("my_pa.bootstrap.prep_notebooks._unproven", lambda receipts, seen: None)
    stage.new_process()
    with stage.comp.engine.begin() as connection:
        stage.native.write(connection, stage.first.meeting_id, BRIEF.decode())
    stage.comp.clock.now = stage.first.entry().start_at - 130 * MINUTE
    stage.plane()
    (edition,) = stage.comp.store.editions([stage.first.meeting_id])
    assert (edition.state, edition.reason) == (EditionState.HELD, "create_only_not_proven")
    assert stage.parts.notices is not None
    assert isinstance(stage.parts.notices.sink, SqlNoticeInbox)  # inside My PA, and no further
    # The older step leaves the Meeting alone although this edition is held.
    stage.comp.older._settings = owned(stage)
    stage.comp.clock.now = stage.first.entry().start_at - 50 * MINUTE
    assert stage.comp.older_step() == {"edition_owned": 1} and stage.comp.uploader.puts == []


def test_t03_an_enrolled_meeting_has_one_writer_and_a_switch_off_gives_it_back(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    older = stage.comp.older
    assert owned(stage).edition_owner().series == {stage.series}
    older._settings = owned(stage)
    with stage.comp.engine.begin() as connection:
        stage.native.write(connection, stage.first.meeting_id, BRIEF.decode())
    stage.comp.clock.now = stage.first.entry().start_at - 50 * MINUTE
    stage.plane()  # no job wrote this prep, so there is no edition
    assert stage.comp.cloud.calls == []
    assert stage.comp.older_step() == {"edition_owned": 1} and stage.comp.uploader.puts == []
    off = service_settings(stage.url, stage.folder, stage.series, notebook_editions_enabled=False)
    older._settings = owned(stage, off)
    assert older._settings.edition_owner().series == frozenset()
    assert stage.comp.older_step() == {"delivered": 1} and len(stage.comp.uploader.puts) == 1
    # And now the older notebook is the primary, also when the switch comes on again.
    stage.plane()
    assert stage.comp.cloud.calls == []


@pytest.mark.parametrize("older_first", [True, False])
def test_t03_when_both_steps_reach_one_meeting_exactly_one_of_them_sends(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older_first: bool
) -> None:
    """Even with an older process that has not yet read the enrolment."""
    stage = service(cloned_database_url, tmp_path)
    monkeypatch.setattr("my_pa.bootstrap.prep_notebooks.prep_admission", lambda jobs, seen: None)
    monkeypatch.setattr("my_pa.bootstrap.prep_notebooks._unproven", lambda receipts, seen: None)
    stage.new_process()
    assert stage.comp.older._settings.edition_owner().series == frozenset()
    with stage.comp.engine.begin() as connection:
        stage.native.write(connection, stage.first.meeting_id, BRIEF.decode())
    stage.comp.clock.now = stage.first.entry().start_at - 50 * MINUTE
    if older_first:
        assert stage.comp.older_step() == {"delivered": 1}
        stage.plane()
        assert stage.comp.cloud.calls == []
    else:
        stage.plane()
        assert len(stage.comp.cloud.docs) == 1
        assert stage.comp.older_step() == {"edition_owned": 1}
    assert len(stage.comp.uploader.puts) + len(stage.comp.cloud.docs) == 1


def test_t10_after_a_switch_off_what_was_sent_stays_and_nobody_sends_a_second_one(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage).outcome == "verified"
    before = stage.comp.store.editions([stage.first.meeting_id])
    off = service_settings(
        stage.url, stage.folder, "", prep_dispatch_enabled=False, notebook_editions_enabled=False
    )
    assert worker.prep_notebook_steps(off, stage.comp.engine, PRINCIPAL, stage.ports()) == []
    stage.comp.older._settings = owned(stage, off)
    stage.comp.clock.now = stage.first.entry().start_at - 50 * MINUTE
    assert stage.comp.older_step() == {"edition_owned": 1} and stage.comp.uploader.puts == []
    assert stage.comp.store.editions([stage.first.meeting_id]) == before


def test_t03_the_notebook_steps_share_one_lock_and_the_report_only_step_stands_back(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    locks = {step.name: step.lock_key for step in stage.steps}
    assert locks["notebook_editions"] == MEETING_NOTEBOOKS_LOCK_KEY
    assert len(set(locks.values())) == 3
    report = prep_dispatch_report(
        stage.settings, stage.comp.engine, PRINCIPAL, clock=stage.comp.clock
    )
    report.run()
    stage.plane("prep_dispatch")
    with pytest.raises(LedgerInUseError):
        report.run()
    # Also when all of them are closed: the Meeting is over.
    stage.comp.clock.now = stage.first.entry().start_at + 3 * 24 * 60 * MINUTE
    stage.plane("prep_dispatch")
    assert not stage.comp.ledger.open_page(None, 1)
    with pytest.raises(LedgerInUseError):
        report.run()


def test_t05_t03_a_change_that_is_not_on_the_tablet_is_told_once_across_restarts(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage).outcome == "verified"
    # Somebody else changes the prep. No job wrote it, so it gets no notebook and is held.
    with stage.comp.engine.begin() as connection:
        stage.native.write(
            connection, stage.first.meeting_id, BRIEF.decode().replace("Agree when", "Settle when")
        )
    stage.sink.refuses = True
    stage.plane()  # a job could still be reading it back
    assert stage.sink.calls == []
    stage.comp.clock.now += 5 * MINUTE
    stage.plane()
    assert len(stage.sink.calls) == 1 and stage.sink.told == {}
    stage.new_process()
    stage.sink.refuses, stage.sink.loses_answer = False, True
    stage.comp.clock.now += 5 * MINUTE
    stage.plane()
    stage.sink.loses_answer = False
    stage.new_process()
    for _ in range(3):
        stage.plane()
        stage.comp.clock.now += MINUTE
    # One notice: refused once, then told with a lost answer, then found by its id.
    assert len(stage.sink.told) == 1 and len(stage.sink.calls) == 2
    assert len(stage.comp.cloud.calls) == 1
    with stage.comp.engine.connect() as connection:
        states = connection.execute(
            text("SELECT state, count(*) FROM knowledge.meeting_notebook_notices GROUP BY 1")
        ).all()
    assert ("sent", 1) in [tuple(row) for row in states]


def test_t01_with_the_switches_off_nothing_is_opened_read_or_composed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = Settings(database_url="postgresql+psycopg://nobody@localhost/my_pa_none")
    assert (off.prep_dispatch_enabled, off.notebook_editions_enabled) == (False, False)
    assert off.prep_enrolled_series() == frozenset()

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("nothing is used while the switches are off")

    monkeypatch.setattr(worker, "compose_prep_notebooks", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr("pathlib.Path.open", refuse)
    # The engine and the ports are not even looked at.
    nothing: Any = object()
    assert worker.prep_notebook_steps(off, nothing, PRINCIPAL, nothing) == []


def test_t01_a_composition_that_fails_leaves_out_these_steps_only(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[dict[str, object]] = []
    monkeypatch.setattr(worker, "_log_line", lambda line: lines.append(dict(line)))
    on = service_settings(cloned_database_url, tmp_path, "mser_synthetic0001")
    (tmp_path / "attempts" / "x").touch()
    shutil.rmtree(tmp_path / "attempts")
    engine = create_engine(cloned_database_url)
    try:
        assert worker.prep_notebook_steps(on, engine, PRINCIPAL, PrepPorts()) == []
    finally:
        engine.dispose()
    assert lines == [{"event": "prep_notebooks.disabled", "reason": "composition_failed"}]


# ------------------------------------------------------- the register and the layout codes


def test_t04_a_coded_brief_is_made_from_the_register_of_my_pa_itself(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage, TABLES).outcome == "verified"
    (order,) = stage.native.desk.values()
    made = order.body.decode()
    assert (
        "| ACC-001 | Order the gate hinge | Ada Moss | in progress | 01/20/27 |"
        " Constraint ACC-001, rev 1, register row |"
    ) in made
    assert "| ACC-002 | Name the lift operator | Not stated | identified | 01/25/27 |" in made
    assert "2 items are open." in made
    (primary,) = stage.comp.store.editions([stage.first.meeting_id])
    assert primary.state is EditionState.CONFIRMED


def test_t04_a_register_that_changed_after_the_reading_is_not_the_one_that_was_read(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        link.execute(
            text(
                "UPDATE knowledge.project_constraints SET due_date = '2027-01-21', version = 2,"
                " updated_at = :at WHERE constraint_code = 'ACC-001'"
            ),
            {"at": stage.first.cutoff + MINUTE},
        )
    given = answer(stage.first, stage.request(stage.first))
    said = stage.serve(stage.first, given, TABLES)
    assert (said.outcome, said.reasons) == ("open_items", ("record_not_admitted",))
    assert stage.native.sent == []


def test_t04_the_register_is_one_principals_and_nobody_can_write_through_it(
    cloned_database_url: str,
) -> None:
    engine = create_engine(cloned_database_url)
    put_register(engine, moment(OLD))
    with pytest.raises(OpenItemsError, match="project_not_found"):
        SqlOpenItemRegister(engine, "prn_someoneelse01").read(PROJECT)
    with pytest.raises(OpenItemsError, match="project_not_found"):
        SqlOpenItemRegister(engine, PRINCIPAL).read("prj_another00001")
    with (
        SqlOpenItemRegister(engine, PRINCIPAL)._engine.connect() as link,
        pytest.raises(DBAPIError),
    ):
        link.execute(text("DELETE FROM knowledge.project_constraint_parties"))
    engine.dispose()


# ---------------------------------- correction R02: every new brief is held to the register

PATH = json.loads((CONTROLS / "item-forms.json").read_text())["path"]
#: What the frozen path cases expected of a register without a row, and of a Meeting without a
#: project. A6 of the service capability directive replaced both: they are read and recorded now.
#: `test_prep_brief_and_write` has what holds instead.
SUPERSEDED = {"P-14", "P-16"}
#: What a valid case added, as parts. The others are words that no part can carry.
AS_PARTS = {
    "P-1": (), "P-2": (FIRST_ITEM, SECOND_ITEM), "P-3": (FIRST_ITEM, SECOND_ITEM),
    "P-11": (part("conflict", item_id="ACC-001", field="due", source_id="fern-mail", version="1",
                  locator="line:3", text="The hinge arrives on January 20."),),
    "P-17": (FIRST_ITEM, SECOND_ITEM), "P-19": (FIRST_ITEM, SECOND_ITEM),
}  # fmt: skip


def change_a_date(stage: Service) -> None:
    with stage.comp.engine.begin() as link:
        link.execute(
            text(
                "UPDATE knowledge.project_constraints SET due_date = '2027-01-21', version = 2,"
                " updated_at = :at WHERE constraint_code = 'ACC-001'"
            ),
            {"at": stage.first.cutoff + MINUTE},
        )


class AnotherProjects:
    """A register that answers for another project than the one it was asked for."""

    def __init__(self, own: SqlOpenItemRegister) -> None:
        self.own = own

    def for_meeting(self, meeting_id: str, project_id: str | None) -> RegisterReading:
        found = self.own.for_meeting(meeting_id, project_id)
        return replace(found, source_id="open-items:prj_another00001")


def spoil_register(stage: Service, how: str) -> None:
    if how == "changed_after_the_reading":
        change_a_date(stage)
    elif how == "changed_before_the_write":
        history = stage.native.history

        def and_then(meeting_id: str) -> Any:  # noqa: ANN401
            # After the reader has judged the finished brief, which is made in the same way.
            stores = stage.side.stores
            if stores is not None and any(READING.encode() in one.body for one in stores.judged):
                change_a_date(stage)
            return history(meeting_id)

        stage.native.history = and_then  # type: ignore[method-assign]
    elif how == "none":
        with stage.comp.engine.begin() as link:
            link.execute(text("DELETE FROM knowledge.project_constraint_parties"))
            link.execute(text("DELETE FROM knowledge.project_constraints"))
    elif how == "of_another_project":
        handover = stage.parts.handover
        assert handover is not None and isinstance(handover.register, SqlOpenItemRegister)
        stage.parts = replace(
            stage.parts, handover=replace(handover, register=AnotherProjects(handover.register))
        )


def effects(stage: Service) -> tuple[int, ...]:
    """What was laid, written, admitted and sent."""
    editions = stage.comp.store.editions([stage.first.meeting_id])
    return (
        len(stage.native.desk), len(stage.native.sent), rows(stage, "meeting_prep_versions"),
        sum(one.prep_version is not None for one in editions), len(stage.comp.cloud.calls),
    )  # fmt: skip


@pytest.mark.parametrize(
    "case",
    [case for case in PATH if case["id"] not in SUPERSEDED],
    ids=[case["id"] for case in PATH if case["id"] not in SUPERSEDED],
)
def test_r02_the_service_does_what_was_written_down(
    cloned_database_url: str, tmp_path: Path, case: dict[str, Any]
) -> None:
    how, coded_, refresh = case["register"], case["form"] == "coded", case["phase"] == "refresh"
    stage = service(cloned_database_url, tmp_path)
    of = coded if coded_ else plain
    if refresh:
        assert first(stage, of()).outcome == "verified"
    if how:
        spoil_register(stage, how)
    before = effects(stage)
    wrong = case["added"] if case["reasons"] else ""

    def by_mistake(reader: Reader) -> None:
        """Even a reader that passes the false words does not get them past the register."""
        for line in wrong.splitlines():
            reader.judge("proposal", line.removeprefix("- "))

    parts = AS_PARTS.get(case["id"]) or tuple(
        part("proposal", text=line.removeprefix("- ")) for line in wrong.splitlines()
    )
    document = of(*parts)
    said = (
        later(stage, tmp_path, document=document, judge=by_mistake)
        if refresh
        else first(stage, document, judge=by_mistake)
    )
    if case["reasons"]:
        assert said.outcome != "verified"
        if case["id"] == "P-8":  # a comment is no text of one line at all
            assert said.reasons == ("text_not_plain:section-3.2",)
        else:
            # The label of the part stands before the words, so some are refused for their form.
            if any("open_item_form" in one for one in said.reasons):
                case["reasons"].append("items:open_item_form:")
            else:
                assert all(any(o.startswith(w) for o in said.reasons) for w in case["reasons"])
            assert all(any(o.startswith(w) for w in case["reasons"]) for o in said.reasons), said
        assert effects(stage) == before
        return
    assert (said.outcome, said.reasons) == ("verified", ())
    # An update with layout codes has no notebook yet: the prep is written and that is held.
    more = (1, 1, 1, 0, 0) if coded_ and refresh else (1, 1, 1, 1, 1)
    assert effects(stage) == tuple(n + m for n, m in zip(before, more, strict=True))
    # The version that the brief was held to is the one that its job and its record name.
    held = said.bridged.sidecar["open_items"]
    assert held["record"] == said.open_items.record_key and held["reasons"] == []
    phase = Phase.REFRESH if refresh else Phase.INITIAL
    (job,) = [
        one
        for one in stage.comp.ledger.latest_revision(stage.first.meeting_id)
        if one.phase is phase
    ]
    name, _, version = held["record"].partition("@")
    (rests,) = [one.version for one in job.dependencies if one.key.endswith(f"/{name}")]
    assert rests is not None
    assert rests.partition(".")[0] == hashlib.sha256(canonical(version)).hexdigest()


def test_r02_nothing_has_changed_is_not_said_of_a_brief_that_differs_from_the_register(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage).outcome == "verified"
    kept = stage.side.earlier(stage.first.meeting_id)
    assert kept is not None
    of = in_series(
        packet(tmp_path / "same", "refresh", (*SOURCES, *register_files(stage.url))), PROJECT
    )
    given = answer(of, stage.request(of), "verified_no_change", attempt="w2")
    before = effects(stage)
    other = replace(kept, submitted=kept.submitted + b"- ACC-001 is with Evan Bode now.\n")
    of_first = "meeting_id = :id AND phase = 'initial'"
    with stage.comp.engine.begin() as link:
        link.execute(
            text("UPDATE knowledge.prep_research_earlier SET body = :b WHERE meeting_id = :id"),
            {"b": earlier_bytes(other), "id": stage.first.meeting_id},
        )
    with stage.comp.engine.begin() as link:
        link.execute(
            text("UPDATE knowledge.prep_dispatch_jobs SET body = jsonb_set(body,"  # noqa: S608
                 f" '{{submitted_digest}}', to_jsonb(CAST(:d AS text))) WHERE {of_first}"),
            {"d": hashlib.sha256(other.submitted).hexdigest(), "id": stage.first.meeting_id},
        )  # fmt: skip
    said = stage.serve(of, given, None)
    assert said.outcome == "open_items"
    assert said.reasons == ("the_brief_that_stands:open_item_form:ACC-001",)
    assert effects(stage) == before

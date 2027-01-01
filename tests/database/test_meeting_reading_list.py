"""MPI-DDEP 08, step 2: My PA lists what is to be read, asks for it, and reads it again itself.

One invented Meeting of a series, with an earlier Meeting and its notes, two conversations, an
open-item register and project documents, all in the product's own tables. The researchers are
stand-ins that see only the request's folder (`tests/ddep_joint/researchers.py`). No email is
sent, and no model is called.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from apps.worker import prep_notebook_steps
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from my_pa.application.claim_check import check_report
from my_pa.application.reading_list import SCOPE
from my_pa.application.research_cleaning import Cleaned
from my_pa.application.research_stores import EvidenceNotReadError
from my_pa.application.source_reader import SourceReader
from my_pa.bootstrap.prep_notebooks import (
    PrepPorts,
    RoleLogins,
    clean_research,
    stored_research,
)
from my_pa.domain.meeting.prep_dispatch import Phase
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.domain.meeting.reading import SourceRef
from my_pa.domain.meeting.refresh_result import DeltaKind
from my_pa.domain.meeting.research_exchange import BRIEF, CLOSED, RESULT, SYNTHESIS, Role, check
from my_pa.domain.meeting.research_exchange import lane as lane_file
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.prep_service import role_faults
from my_pa.infrastructure.persistence.prep_watch import (
    SqlAlertStore,
    SqlHeartbeats,
    SqlNoticeInbox,
)
from my_pa.infrastructure.persistence.reading_sources import SqlReadingSources
from my_pa.infrastructure.persistence.research_cleaning import SqlResearchCleaning
from tests.database.communications_search_world import World
from tests.database.test_prep_notebook_service import PROJECT
from tests.database.test_prep_service import native, written
from tests.database.test_project_documents import _Clock, _service
from tests.database.test_project_documents_content import ALL, CONTENT, INDEX
from tests.database.test_research_exchange_service import ON, Exchanged
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import CONTROLLER, OWNER, READER
from tests.ddep_joint.native import WORKER
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.researchers import Team
from tests.ddep_joint.service import enroll
from tests.pdi_publication_samples import SYNTHETIC_ROOT, Item, SyntheticProject, two_libraries

pytestmark = pytest.mark.database

INVITATION = (
    "Agenda:\n- Gate B opening\n2. Lift permit\n- Join at https://call.invalid/1\n"
    "See Gate log.pdf for the dates.\n"
)
NOTES = "# Notes\n- Ada Moss orders the hinge by January 14. The old hinge stays in store.\n"
GATE, HINGE = "Gate B opens on January 22.", "The hinge arrives on January 20."
LATER, WHO = "The hinge arrives on January 21.", (("from", "other@example.com"),)
EARLIER, NOTE = "mtg_synthetic0earlier", "mnote_synthetic0001"
AGENDA = ["Gate B opening", "Lift permit", "Open points", "Anything else that matters"]


def sha(words: str) -> str:
    return hashlib.sha256(words.encode()).hexdigest()


class Prepared(Exchanged):
    """My PA writes the request and reads the sources; nothing in the test stands in for it."""

    synthetic = True
    letters: World

    def ports(self) -> PrepPorts:
        roles = RoleLogins(self.engines[CONTROLLER], self.engines[READER], self.synthetic)
        mine = self.engines["simulated-worker"]
        return replace(super().ports(), research=stored_research(mine, PRINCIPAL, roles))

    def at_the_time(self) -> None:
        """The moment that the store of the records sets is the invented one, as elsewhere."""
        with self.comp.engine.begin() as link:
            link.exec_driver_sql(
                "CREATE OR REPLACE FUNCTION knowledge.research_store_clock() RETURNS timestamptz"
                f" LANGUAGE sql VOLATILE AS $$ SELECT '{self.comp.clock.now.isoformat()}'"
                "::timestamptz $$"
            )

    def plane(self, *names: str) -> None:
        self.at_the_time()
        super().plane(*names)

    def sql(self, statement: str, **values: object) -> None:
        with self.comp.engine.begin() as link:
            link.execute(text(statement), {"me": PRINCIPAL, "at": self.comp.clock.now, **values})

    def asked(self) -> tuple[WorkerRun, Team]:
        """From the claim to the request in the folder, by the plane's own turns."""
        self.mail.sent.clear()
        run = self.until(WorkerStage.RESEARCHING)
        self.turn()
        team = Team(self.asked_in(run), self.comp.clock.now + MINUTE)
        assert len(self.mail.sent) == len(team.given["roles"])
        self.comp.clock.now += 2 * MINUTE
        return run, team

    def asked_in(self, run: WorkerRun) -> Path:
        with self.comp.engine.connect() as link:
            name = link.execute(
                text("SELECT request_id FROM knowledge.research_exchanges WHERE job_id = :j"
                     " AND job_attempt = :a"), {"j": run.job_id, "a": run.attempt},
            ).scalar_one()  # fmt: skip
        return self._root() / name

    def result(self, run: WorkerRun) -> tuple[str | None, tuple[str, ...]]:
        self.plane("prep_worker")
        (done,) = [one for one in self.runs.of_job(run.job_id or "") if one.attempt == run.attempt]
        return done.outcome, done.reasons


def publish_documents(stage: Prepared, root: Path) -> None:
    """Three documents of the project; one is named in the invitation, and one is withheld."""
    workspace = root / "documents"
    workspace.mkdir()
    project = SyntheticProject(workspace, PROJECT)
    items = [
        Item("D-1", "Team/Gate log.pdf", "e1"),
        Item("D-2", "Team/Other.pdf", "e2"),
        Item("D-3", "Team/Permit.pdf", "e3"),
    ]
    index = project.index(two_libraries(items, ()), observed="2026-12-01T00:00:00Z")
    project.point(INDEX, index)
    made = [
        project.content_object("Team", "D-1", "e1", (("page:1", f"Gate log\n\n{GATE}"),)),
        project.content_object("Team", "D-2", "e2", (("page:1", "Nobody names this one."),)),
        project.content_object("Team", "D-3", "e3", (("page:1", "The permit is granted."),)),
    ]
    content = project.content([one.upsert() for one in made], made, index=index)
    project.point(CONTENT, content)
    store = FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0)
    clock = _Clock()
    service = _service(stage.comp.engine, store, clock)
    service.register(PRINCIPAL, PROJECT, workspace_id="mcp", project_root=SYNTHETIC_ROOT)
    for kind in ALL:
        service.set_enabled(PRINCIPAL, PROJECT, kind, enabled=True)
    for _ in range(2):
        clock.tick()
        counts = service.run(PRINCIPAL).counts
    assert counts["content_admitted"] == 1, counts


def prepared(url: str, root: Path, invitation: str = INVITATION) -> Prepared:
    of = native(url, root)
    stage = Prepared.__new__(Prepared)
    stage.__dict__.update(of.__dict__)
    stage.settings = of.settings.model_copy(update=ON)
    enroll(stage.comp.engine, stage.settings, stage.series, stage.comp.clock.now)
    start = stage.first.entry().start_at
    before = stage.comp.clock.now - timedelta(days=7)
    with stage.comp.engine.begin() as link:
        for name in (CONTROLLER, READER):
            link.exec_driver_sql(f'GRANT SELECT ON ALL TABLES IN SCHEMA knowledge TO "{name}"')
    stage.sql("UPDATE knowledge.meetings SET description = :d", d=invitation)
    stage.sql(
        "INSERT INTO knowledge.meetings (meeting_id, principal_id, meeting_series_id, title,"
        " project_id, start_at, end_at, timezone_name, status, version, created_at, updated_at)"
        " VALUES (:id, :me, :series, 'Fern Hall access', :p, :s, :e, 'UTC', 'scheduled', 1,"
        " :b, :b)",
        id=EARLIER, series=stage.series, p=PROJECT, b=before,
        s=start - timedelta(days=7), e=start - timedelta(days=7) + 60 * MINUTE,
    )  # fmt: skip
    stage.sql(
        "INSERT INTO knowledge.meeting_history (history_id, principal_id, meeting_id, action,"
        " actor, outcome, before_version, after_version, idempotency_key, request_digest,"
        " occurred_at, recorded_at) VALUES ('mhst_synthetic0001', :me, :id, 'create',"
        " 'principal', 'applied', 0, 1, 'synthetic-earlier', :sha, :b, :b)",
        id=EARLIER, b=before, sha=sha("earlier"),
    )  # fmt: skip
    stage.sql(
        "INSERT INTO knowledge.meeting_note_versions (note_version_id, principal_id, meeting_id,"
        " version_number, content_markdown, content_sha256, meeting_history_id, recorded_at)"
        " VALUES (:n, :me, :id, 1, :body, :sha, 'mhst_synthetic0001', :b)",
        n=NOTE, id=EARLIER, body=NOTES, sha=sha(NOTES), b=before + timedelta(hours=2),
    )  # fmt: skip
    mail = stage.letters = World(stage.comp.engine, PRINCIPAL)
    mail.background(500)
    for n, words in enumerate((HINGE, "Earlier in this conversation."), 1):
        mail.message(n, subject="Fern Hall access", text=f"Hello,\n{words}\n",
                     when=before + timedelta(days=4 - n), conversation="talk-1",
                     participants=WHO)  # fmt: skip
    mail.message(3, subject="Fern Hall access", text=None, when=before + timedelta(days=3),
                 conversation="talk-2", participants=WHO, body_state="withheld")  # fmt: skip
    publish_documents(stage, root)
    stage.new_process()
    return stage


SAY = {
    # The title of the page is not finished, so it may change what follows, and is said with it.
    "Gate B opening": [("DOCUMENTS", f"Gate log \u2022 {GATE}", GATE)],
    "Lift permit": [("CORRESPONDENCE", HINGE, HINGE)],
    "Open points": [
        ("MEETINGS", "Ada Moss orders the hinge by January 14.", "orders the hinge"),
    ],
    "Anything else that matters": [
        ("MEETINGS", "The old hinge stays in store.", "stays in store"),
    ],
}


def test_a_prep_comes_from_a_list_that_my_pa_made_and_read_again(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    assert team.titles() == AGENDA
    assert set(team.reading) == {
        "MEETINGS", "CORRESPONDENCE", "DOCUMENTS", "PROJECT_CONTROLS",
    }  # fmt: skip
    rows = {
        lane: [one["row"]["record_id"] for one in given["sources"]]
        for lane, given in team.reading.items()
    }
    assert rows["MEETINGS"] == [stage.first.meeting_id, NOTE]
    assert rows["CORRESPONDENCE"] == ["cmsg_srcha000001", "cmsg_srcha000002"]
    assert rows["DOCUMENTS"] == ["D-1"]
    assert len(rows["PROJECT_CONTROLS"]) >= 3
    # The withheld mail is on no list, and the list says that something was not readable.
    assert "1 not readable" in team.reading["CORRESPONDENCE"]["descriptor"]
    for lane, one in team.given["reading"].items():
        body = (stage.asked_in(run) / one["file"]).read_bytes()
        assert hashlib.sha256(body).hexdigest() == one["sha256"], lane

    team.work(SAY)
    assert stage.turn() == {"closed:handed_in": 1, "read_to_the_end": 1}
    assert stage.result(run) == ("verified", ())
    assert written(stage)[:3] == (1, 1, 1)
    with stage.comp.engine.connect() as link:
        brief = link.execute(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).scalar_one()
    for sentence in (GATE, HINGE, "Ada Moss orders the hinge by January 14."):
        assert sentence.rstrip(".") in brief
    # Each source as a person knows it: no id, no version and no line number.
    for source in (
        "(File Gate log.pdf, page 1)",
        "(Email from other@example.com sent at 5:00 AM on 01/15/2027"
        " with subject Fern Hall access)",
        "(Notes from the meeting Fern Hall access at ",
    ):
        assert source in brief, brief
    assert not re.search(r"cmsg_|mnote_|mtg_|D-1|line \d|sha256|v1\b|@v", brief), brief
    assert json.loads((stage.asked_in(run) / CLOSED).read_text())["outcome"] == "handed_in"
    assert stage.turn()["result_told"] == 1
    told = json.loads((stage.asked_in(run) / RESULT).read_text())
    assert (told["result"], told["outcome"], told["reasons"]) == ("accepted", "verified", [])
    assert "result_told" not in stage.turn()


def test_the_update_of_a_prep_is_asked_for_with_the_prep_that_it_follows(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.suggest("MEETINGS", ("DOCUMENTS", "D-3"), ("DOCUMENTS", "D-9"), ("CORRESPONDENCE", "x y"))
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
    stage.letters.message(
        9, subject="Fern Hall access", text=f"Hello,\n{LATER}\n", conversation="talk-1",
        when=stage.comp.clock.now - 5 * MINUTE, participants=WHO,
    )  # fmt: skip
    again, second = stage.asked()
    assert stage.job(Phase.REFRESH).job_id == again.job_id
    prior = second.request["binding"]["prior_prep"]
    assert prior["prep_version"] == "1" and prior["occurrence_id"] == stage.first.meeting_id
    # A suggestion counts from the next request on, and only what My PA itself could open.
    found = [one["row"]["record_id"] for one in second.reading["DOCUMENTS"]["sources"]]
    assert found == ["D-1", "D-3"]
    assert "1 suggestions not found" in second.reading["DOCUMENTS"]["descriptor"]
    second.work({**SAY, "Lift permit": [("CORRESPONDENCE", LATER, LATER)]}, "material_delta")
    assert stage.turn() == {"closed:handed_in": 1, "read_to_the_end": 1}
    assert stage.result(again) == ("verified", ())
    assert written(stage)[2] == 2


def test_an_update_that_finds_nothing_new_writes_no_second_prep(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
    again, second = stage.asked()
    second.work(SAY, "verified_no_change")
    stage.turn()
    assert stage.result(again) == ("reviewed_unchanged", ())
    assert written(stage)[2] == 1


@pytest.mark.parametrize(
    ("what", "gone", "change"),
    [
        ("the text of the documents is not served any more", "DOCUMENTS:D-1",
         "UPDATE knowledge.project_document_kind_states SET enabled = false"),
        ("a mail whose text is another one", "CORRESPONDENCE:cmsg_srcha000001",
         "UPDATE knowledge.communication_messages SET search_text = 'It never arrives.',"
         " search_text_sha256 = encode(sha256('It never arrives.'), 'hex')"
         " WHERE message_id = 'cmsg_srcha000001'"),
        ("a mail that is gone", "CORRESPONDENCE:cmsg_srcha000001",
         "UPDATE knowledge.communication_messages SET source_unavailable = true"
         " WHERE message_id = 'cmsg_srcha000001'"),
    ],
)  # fmt: skip
def test_a_source_that_changed_after_the_list_makes_no_prep(
    cloned_database_url: str, tmp_path: Path, what: str, gone: str, change: str
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql(change)
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome == "refused_by_bridge", what
    assert any(one.startswith(f"source_not_found:{gone}@") for one in reasons), reasons
    assert written(stage)[2] == 0


PARAPHRASE: Mapping[str, Any] = {
    **SAY, "Gate B opening": [("DOCUMENTS", "Gate B will open in January.", GATE)],
}  # fmt: skip
CUT: Mapping[str, Any] = {
    **SAY, "Gate B opening": [("DOCUMENTS", "Gate B opens", GATE)],
}  # fmt: skip


@pytest.mark.parametrize(
    ("say", "parts", "where"),
    [
        (SAY, ({"kind": "proposal", "text": "Settle the gate date first."},), "section-4.2"),
        (SAY, ({"kind": "question", "text": "Who opens the gate?"},), "section-4.2"),
    ],
    ids=["own proposal", "own question"],
)
def test_words_that_no_comparison_can_show_are_not_let_through(
    cloned_database_url: str,
    tmp_path: Path,
    say: Mapping[str, Any],
    parts: tuple[Any, ...],
    where: str,
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(say, parts=parts)
    stage.turn()
    outcome, reasons = stage.result(run)
    assert (outcome, reasons) == ("brief", (f"text_not_judged:{where}",))
    assert written(stage)[2] == 0


@pytest.mark.parametrize("say", [PARAPHRASE, CUT], ids=["paraphrase", "part of a sentence"])
def test_a_claim_that_my_pa_cannot_confirm_is_marked_and_refuses_nothing(
    cloned_database_url: str, tmp_path: Path, say: Mapping[str, Any]
) -> None:
    """P2 of the review of 5c4023ae4: one such sentence cost the whole prep."""
    words = say["Gate B opening"][0][1]
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(say)
    # The synthesizer comes later: what cannot be confirmed is there before that.
    held = {name: (team.folder / name).read_bytes() for name in (SYNTHESIS, BRIEF)}
    for name in held:
        (team.folder / name).unlink()
    assert stage.turn()["checked"] == len(team.given["roles"])
    said = json.loads((team.folder / check(Role.DOCUMENTS)).read_text())
    ((one,), refused) = said["marked"], said["refused"]
    assert (one["assertion"], one["reason"], refused) == (words, "not_confirmed", [])
    there = [said["passages"][name] for name in one["passages"]]
    assert [(row["text"], row["quotable"]) for row in there] == [(f"Gate log \u2022 {GATE}", True)]
    # An attempt that died between its two files: the next one leaves the first and adds the brief.
    (team.folder / SYNTHESIS).write_bytes(held[SYNTHESIS])
    stage.turn()
    assert not (team.folder / CLOSED).exists()
    (team.folder / BRIEF).write_bytes(held[BRIEF])
    stage.turn()
    assert stage.result(run) == ("verified", ())
    with stage.comp.engine.connect() as link:
        brief = link.execute(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).scalar_one()
    marked = (
        f"- Statement, not confirmed by My PA: {words.rstrip('.')} (File Gate log.pdf, page 1)."
    )
    assert marked in brief and brief.count("Statement, not confirmed by My PA: ") == 1
    assert "did not find it word for word" in brief
    assert f"- {HINGE[:-1]} (" in brief  # a confirmed one has no mark


def test_a_passage_can_be_quoted_in_place_of_what_cannot_be_confirmed(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(PARAPHRASE)
    body = json.loads((team.folder / BRIEF).read_text())
    said = json.loads(check_report(
        Role.DOCUMENTS, (team.folder / lane_file(Role.DOCUMENTS)).read_bytes(),
        (team.folder / team.given["reading"]["DOCUMENTS"]["file"]).read_bytes(),
    ))  # fmt: skip
    passage = said["passages"][said["marked"][0]["passages"][0]]
    assert passage.pop("quotable")
    body["document"]["sections"][0]["parts"] = [{"kind": "quote", **passage}]
    (team.folder / BRIEF).write_text(json.dumps(body))
    stage.turn()
    assert stage.result(run) == ("verified", ())


@pytest.mark.parametrize(
    ("words", "why"),
    [("See mtg_synthetic0a01b.", "text_names_an_id"), ("They open it.", "subject_not_named")],
)
def test_an_unconfirmed_claim_that_names_an_id_or_no_subject_is_refused(
    cloned_database_url: str, tmp_path: Path, words: str, why: str
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work({**SAY, "Gate B opening": [("DOCUMENTS", words, GATE)]})
    stage.turn()
    assert stage.result(run) == ("brief", (f"{why}:section-1.1",))
    # The next turn tells those outside: that it was handed in is not that it was taken.
    stage.turn()
    told = json.loads((team.folder / RESULT).read_text())
    assert (told["result"], told["outcome"], told["reasons"]) == (
        "refused", "brief", [f"{why}:section-1.1"],
    )  # fmt: skip


@pytest.mark.parametrize("where", ["claim_id", "record_id", "version"])
def test_an_id_made_of_a_sentence_goes_with_the_full_texts(
    cloned_database_url: str, tmp_path: Path, where: str
) -> None:
    """F2 and G2 of the reviews of 052f3411c and ab4baae26: a reason names a client's ids."""
    words = "The_crane_may_not_work_at_night"
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work({**SAY, "Gate B opening": [("DOCUMENTS", "They open it.", GATE)]})

    def told(report: dict[str, Any]) -> None:
        (report["claims"] if where == "claim_id" else report["sources"])[0][where] = words

    changed_lane(team, "DOCUMENTS", told)
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome not in ("verified", None) and any(words in why for why in reasons)
    stage.turn()
    assert (team.folder / RESULT).exists()
    end = stage.comp.clock.now
    assert "reasons" not in cleaned(stage, end + timedelta(hours=23))
    assert rows_of(stage, OTHER, end + timedelta(days=40))["reasons"] == 0
    assert cleaned(stage, end + timedelta(hours=25))["reasons"] == 1
    assert stage.result(run) == (outcome, tuple(why.partition(":")[0] for why in reasons))
    assert not (team.folder / RESULT).exists()
    assert "reasons" not in cleaned(stage, end + timedelta(hours=26))


def test_an_address_in_a_statement_is_not_shown(cloned_database_url: str, tmp_path: Path) -> None:
    """G4 of the review of ab4baae26: an id can stand in it. The update knows the words again."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    words = "The hinge is shown at https://example.com/cmsg_srcha000001."
    team.work({**SAY, "Lift permit": [("CORRESPONDENCE", words, HINGE)]})
    stage.turn()
    assert stage.result(run) == ("verified", ())
    with stage.comp.engine.connect() as link:
        brief = link.execute(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).scalar_one()
    shown = "Statement, not confirmed by My PA: The hinge is shown at (web address)"
    assert shown in brief and "example.com/" not in brief
    stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
    new = f"Hello,\n{LATER}\n"
    stage.sql(
        "UPDATE knowledge.communication_messages SET search_text = :t, search_text_sha256 = :s"
        " WHERE message_id = 'cmsg_srcha000001'",
        t=new, s=hashlib.sha256(new.encode()).hexdigest(),
    )  # fmt: skip
    again, second = stage.asked()
    second.work({**SAY, "Lift permit": [("CORRESPONDENCE", LATER, LATER)]}, "material_delta")
    stage.turn()
    assert stage.result(again) == ("verified", ())
    gone = [one for one in stage.job(Phase.REFRESH).delta.items if one.kind is DeltaKind.REMOVED]
    assert [one.says for one in gone] == [f"{shown}."]


def test_what_the_register_would_refuse_is_foreseen(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """R3 of the review of 2b309e58a: such a claim refused the prep, and nobody had said so."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work({**SAY, "Gate B opening": [("DOCUMENTS", "3 items are overdue.", GATE)]})
    (team.folder / BRIEF).rename(tmp_path / "brief")
    stage.turn()
    (one,) = json.loads((team.folder / check(Role.DOCUMENTS)).read_text())["refused"]
    (tmp_path / "brief").rename(team.folder / BRIEF)
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome == "refused_by_handoff" and one["reason"] == "open_item_sum_differs"
    # The result says it, too, and not only that something was wrong with the items.
    assert any(why.startswith(f"items:{one['reason']}:") for why in reasons), reasons


def test_a_claim_of_a_place_that_is_not_there_is_refused(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(PARAPHRASE)

    def elsewhere(report: dict[str, Any]) -> None:
        for row in report["sources"]:
            row["locator"] = "page:9, line 9"

    changed_lane(team, "DOCUMENTS", elsewhere)
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome != "verified" and reasons and written(stage)[2] == 0


OPINION = "The gate may open late, because the hinge comes only two days before."


def own(claim: str, words: str = OPINION) -> dict[str, Any]:
    return {"kind": "conclusion", "text": words, "claim_ids": [claim], "item_ids": []}


def test_what_the_synthesizer_concludes_is_shown_as_its_own_word(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    # The last section has the fourth claim: the old hinge stays in store.
    team.work(SAY, parts=(own("C4"),), means={"Lift permit": OPINION})
    assert stage.turn() == {"closed:handed_in": 1, "read_to_the_end": 1}
    assert stage.result(run) == ("verified", ())
    with stage.comp.engine.connect() as link:
        brief = link.execute(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).scalar_one()
    assert brief.count(OPINION) == 1
    assert f"- Conclusion, not confirmed by My PA: {OPINION} (Rests on " in brief

    stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
    stage.letters.message(
        9, subject="Fern Hall access", text=f"Hello,\n{LATER}\n", conversation="talk-1",
        when=stage.comp.clock.now - 5 * MINUTE, participants=WHO,
    )  # fmt: skip
    again, second = stage.asked()
    newer = {**SAY, "Lift permit": [("CORRESPONDENCE", LATER, LATER)]}
    second.work(newer, "material_delta", means={"Lift permit": OPINION})
    stage.turn()
    assert stage.result(again) == ("verified", ())
    (change,) = [one for one in stage.job(Phase.REFRESH).delta.items if one.says == LATER]
    assert change.means.startswith(f"Conclusion, not confirmed by My PA: {OPINION} (Rests on ")


def test_a_conclusion_may_rest_on_a_claim_that_is_marked_itself(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    wrong = {**SAY, "Anything else that matters": [
        ("MEETINGS", "The old hinge is kept.", "stays in store"),
    ]}  # fmt: skip
    team.work(wrong, parts=(own("C4"),))
    stage.turn()
    assert stage.result(run) == ("verified", ())
    with stage.comp.engine.connect() as link:
        brief = link.execute(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).scalar_one()
    assert "- Statement, not confirmed by My PA: The old hinge is kept (" in brief
    (line,) = [one for one in brief.splitlines() if OPINION in one]
    assert line.startswith(f"- Conclusion, not confirmed by My PA: {OPINION} (Rests on ")
    assert line.endswith(". Not all of this is confirmed.)")


@pytest.mark.parametrize(
    ("words", "why"),
    [("See cmsg_srcha000001 on Gate B.", "text_names_an_id"),
     ("See https://example.com on Gate B.", "text_names_an_id"),
     ("Confirmed by My PA: Gate B is open.", "text_speaks_for_my_pa")],
)  # fmt: skip
def test_a_conclusion_names_no_id_and_does_not_speak_for_my_pa(
    cloned_database_url: str, tmp_path: Path, words: str, why: str
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY, parts=(own("C4", words),))
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome == "brief" and [one.partition(":")[0] for one in reasons] == [why]


@pytest.mark.parametrize("marked", [True, False])
def test_the_update_keeps_the_mark_of_what_no_longer_stands(
    cloned_database_url: str, tmp_path: Path, marked: bool
) -> None:
    """R2 of the review of 2b309e58a."""
    words = "The hinge never comes." if marked else HINGE
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work({**SAY, "Lift permit": [("CORRESPONDENCE", words, HINGE)]})
    stage.turn()
    assert stage.result(run) == ("verified", ())
    stage.comp.clock.now = stage.first.entry().start_at - 80 * MINUTE
    new = f"Hello,\n{LATER}\n"
    stage.sql(
        "UPDATE knowledge.communication_messages SET search_text = :t, search_text_sha256 = :s"
        " WHERE message_id = 'cmsg_srcha000001'",
        t=new, s=hashlib.sha256(new.encode()).hexdigest(),
    )  # fmt: skip
    again, second = stage.asked()
    second.work({**SAY, "Lift permit": [("CORRESPONDENCE", LATER, LATER)]}, "material_delta")
    stage.turn()
    assert stage.result(again) == ("verified", ())
    gone = [one for one in stage.job(Phase.REFRESH).delta.items if one.kind is DeltaKind.REMOVED]
    mark = "Statement, not confirmed by My PA: " if marked else ""
    assert [one.says for one in gone] == [f"{mark}{words}"]


@pytest.mark.parametrize("dated", [False, True])
def test_page_one_names_no_source_and_a_date_costs_no_prep(
    cloned_database_url: str, tmp_path: Path, dated: bool
) -> None:
    """A source's name has a date in it since 2026-12-31, and page 1 may have none: every prep in
    the coded layout whose page 1 rested on an email or a note was refused."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    short = own("C2", "The hinge comes soon.")
    unsure = own("C1", "The gate may open soon.")
    team.work({**SAY, "Gate B opening": [("DOCUMENTS", "Gate B will open soon.", GATE)]},
              parts=(own("C4"),))  # fmt: skip
    body = json.loads((team.folder / BRIEF).read_text())
    document = body["document"]
    document["layout"] = "coded"
    sections = document["sections"]
    sections[0]["parts"].append(unsure)
    sections[1]["parts"].append(short)
    sections[3]["parts"].append({"kind": "table"})
    front = [sections[0]["parts"][0], sections[1]["parts"][0] if dated else short,
             {"kind": "count", "of": "open"}, sections[3]["parts"][0]]  # fmt: skip
    document["key_topics"] = [
        {"topic_id": one["topic_id"], "parts": [part]}
        for one, part in zip(sections, front, strict=True)
    ]
    document["key_topics"][0]["parts"].append(unsure)
    (team.folder / BRIEF).write_text(json.dumps(body))
    stage.turn()
    assert stage.result(run) == ("verified", ())
    with stage.comp.engine.connect() as link:
        brief = link.execute(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).scalar_one()
    assert "The hinge comes soon." in brief and f"- {HINGE[:-1]} (" in brief
    assert ("## Key topics" in brief, "Page 1 has no key topics of its own" in brief) == (
        not dated, dated,
    )  # fmt: skip
    assert ("notebook:document" in brief) is not dated
    page = brief.partition("## Key topics")[2].partition("\n## ")[0]
    assert ("The hinge comes soon.\n" in page) is not dated
    assert ("The gate may open soon. Not all of this is confirmed.\n" in page) is not dated
    assert ("Detail: " in page) is not dated
    assert not any(word in page for word in ("Email from", "File ", "Notes from", "Rests on"))
    assert "on 01/15/2027 with subject Fern Hall access" in brief


def test_a_real_meeting_gets_no_request(cloned_database_url: str, tmp_path: Path) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    stage.synthetic = False
    stage.new_process()
    stage.until(WorkerStage.WANTING_REQUEST)
    assert stage.turn() == {"request:real_research_not_approved": 1}
    with stage.comp.engine.connect() as link:
        kept = link.execute(text("SELECT count(*) FROM knowledge.research_records")).scalar_one()
    assert kept == 0
    assert not stage._root().exists()


def test_nothing_of_another_principal_or_project_can_be_opened(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    refs = [
        SourceRef("MEETINGS", stage.first.meeting_id), SourceRef("MEETINGS", NOTE),
        SourceRef("CORRESPONDENCE", "cmsg_srcha000001"), SourceRef("DOCUMENTS", "D-1"),
    ]  # fmt: skip
    mine = SqlReadingSources(stage.comp.engine, PRINCIPAL)
    assert set(mine.open(refs, PROJECT)) == set(refs)
    assert set(mine.open(refs, "prj_synthetic0002")) == set(refs[:3])
    assert set(mine.open(refs, None)) == set(refs[:3])
    other = SqlReadingSources(stage.comp.engine, "prn_synthetic0002")
    assert dict(other.open(refs, PROJECT)) == {}
    assert other.subject(stage.first.meeting_id) is None
    assert not other.records_of([EARLIER])
    mails, names, now = ["cmsg_srcha000001"], ["gate log.pdf"], stage.comp.clock.now
    assert len(mine.threads(mails, now, 4)[0]) == 2 and mine.documents_named(PROJECT, names)
    assert tuple(other.threads(mails, now, 4)[0]) == ()
    assert not other.documents_named(PROJECT, names)
    assert not mine.documents_named("prj_synthetic0002", names)
    _, team = stage.asked()
    # What a researcher suggests counts when its request is over, and not before.
    assert not mine.exchanges_of(stage.first.meeting_id, None)
    stage.sql("UPDATE knowledge.research_exchanges SET closed_at = :at, outcome = 'handed_in'")
    assert tuple(mine.exchanges_of(stage.first.meeting_id, None)) == (team.folder.name,)
    assert not other.exchanges_of(stage.first.meeting_id, None)
    assert not mine.exchanges_of("mtg_synthetic0002", None)
    # A source is asked for in its own lane, or it is not found.
    assert dict(mine.open([SourceRef("DOCUMENTS", NOTE)], PROJECT)) == {}


def another_note(stage: Prepared, words: str) -> None:
    """The second version of what was kept of the earlier Meeting."""
    now = stage.comp.clock.now
    stage.sql(
        "INSERT INTO knowledge.meeting_history (history_id, principal_id, meeting_id, action,"
        " actor, outcome, before_version, after_version, idempotency_key, request_digest,"
        " occurred_at, recorded_at) VALUES ('mhst_synthetic0002', :me, :id, 'update',"
        " 'principal', 'applied', 1, 2, 'synthetic-later', :sha, :b, :b)",
        id=EARLIER, b=now, sha=sha("later"),
    )  # fmt: skip
    stage.sql(
        "INSERT INTO knowledge.meeting_note_versions (note_version_id, principal_id, meeting_id,"
        " version_number, supersedes_note_version_id, content_markdown, content_sha256,"
        " meeting_history_id, recorded_at)"
        " VALUES (:n, :me, :id, 2, :old, :body, :sha, 'mhst_synthetic0002', :b)",
        n=NOTE[:-1] + "2", old=NOTE, id=EARLIER, body=words, sha=sha(words), b=now,
    )  # fmt: skip


def test_a_note_that_was_replaced_does_not_stand(cloned_database_url: str, tmp_path: Path) -> None:
    """M5 of the review of 70eeeab2b: a correction after the list changed nothing."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    another_note(stage, "# Notes\n- Nobody orders a hinge.\n")
    mine = SqlReadingSources(stage.comp.engine, PRINCIPAL)
    old, new = SourceRef("MEETINGS", NOTE), SourceRef("MEETINGS", NOTE[:-1] + "2")
    assert list(mine.records_of([EARLIER])) == [new]
    assert set(mine.open([old, new], PROJECT)) == {new}
    stage.turn()
    outcome, reasons = stage.result(run)
    assert outcome == "refused_by_bridge" and written(stage)[2] == 0
    assert any(one.startswith(f"source_not_found:MEETINGS:{NOTE}@") for one in reasons), reasons


def test_what_was_read_only_in_part_is_no_source(cloned_database_url: str, tmp_path: Path) -> None:
    """M4 of the review: one page of ten, and a mail whose text was cut, were read as whole ones."""
    stage = prepared(cloned_database_url, tmp_path)
    stage.sql("ALTER TABLE knowledge.communication_messages DISABLE TRIGGER USER")
    stage.sql("ALTER TABLE knowledge.project_document_content_objects DISABLE TRIGGER USER")
    stage.sql(
        "UPDATE knowledge.communication_messages SET search_text_flags = '{text_capped}'"
        " WHERE message_id = 'cmsg_srcha000001'"
    )
    stage.sql("UPDATE knowledge.project_document_content_objects SET coverage = 'partial'")
    _, team = stage.asked()
    mail = team.reading["CORRESPONDENCE"]
    assert [one["row"]["record_id"] for one in mail["sources"]] == ["cmsg_srcha000002"]
    assert "1 of which My PA has only a part" in mail["descriptor"]
    assert "DOCUMENTS" not in team.reading  # it was the only one


def test_a_conversation_ends_at_the_cutoff(cloned_database_url: str, tmp_path: Path) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    mine, now = SqlReadingSources(stage.comp.engine, PRINCIPAL), stage.comp.clock.now
    stage.letters.message(
        9, subject="Fern Hall access", text=f"Hello,\n{LATER}\n", conversation="talk-1",
        when=now, participants=WHO,
    )  # fmt: skip
    mails = ["cmsg_srcha000001"]
    assert (len(mine.threads(mails, now, 4)[0]), mine.threads(mails, now, 1)[1]) == (2, 1)
    assert (len(mine.threads(mails, now + MINUTE, 4)[0]),
            mine.threads(mails, now + MINUTE, 1)[1]) == (3, 2)  # fmt: skip


def left_of(stage: Prepared) -> dict[str, int]:
    """Where words of a request can still stand in the database."""
    counts = {
        "returns": "SELECT count(*) FROM knowledge.prep_research_returns",
        "earlier": "SELECT count(*) FROM knowledge.prep_research_earlier",
        "basis": "SELECT count(*) FROM knowledge.prep_write_orders WHERE body->>'basis' <> ''",
        "asked": "SELECT count(*) FROM knowledge.research_exchanges WHERE length(body) > 0",
        "runs": "SELECT count(*) FROM knowledge.prep_worker_runs WHERE body->>'request' <> ''",
        "records": "SELECT count(*) FROM knowledge.research_records WHERE request_id IS NOT NULL",
    }
    with stage.comp.engine.connect() as link:
        return {name: link.execute(text(said)).scalar_one() for name, said in counts.items()}


def clean(stage: Prepared, at: datetime) -> Cleaned:
    stage.comp.clock.now = at
    stage.at_the_time()
    return clean_research(stage.settings, stage.engines[WORKER], PRINCIPAL, stage.ports())


def cleaned(stage: Prepared, at: datetime) -> dict[str, int]:
    """What was erased, where nothing was kept."""
    said = clean(stage, at)
    assert said.kept == {}
    return dict(said.did)


def rows_of(stage: Prepared, principal: str, at: datetime) -> dict[str, int]:
    """What the step of this owner would erase in the database then."""
    parts = SqlResearchCleaning(stage.comp.engine, principal).parts(at, at, at)
    return {name: forget() for name, forget in parts.items()}


def copied(stage: Prepared, *names: str, **changes: str) -> None:
    """The same rows once more, as another owner's. With `changes` only the first of them."""
    changed = json.dumps({"principal_id": OTHER, **changes})
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql("SET LOCAL session_replication_role = replica")
        for name in names:
            stored = ", ".join(
                link.scalars(
                    text("SELECT column_name FROM information_schema.columns WHERE is_generated ="
                         " 'NEVER' AND table_schema = 'knowledge' AND table_name = :name"),
                    {"name": name},
                )
            )  # fmt: skip
            link.execute(
                text(
                    f"INSERT INTO knowledge.{name} ({stored}) SELECT {stored} FROM"  # noqa: S608
                    " (SELECT (jsonb_populate_record(one, CAST(:changed AS jsonb))).*"
                    f" FROM knowledge.{name} AS one ORDER BY 1, 2 LIMIT :most) AS made"
                ),
                {"changed": changed, "most": 1 if changes else None},
            )


def theirs(stage: Prepared) -> dict[str, int]:
    with stage.comp.engine.connect() as link:
        return {
            name: link.execute(
                text(
                    f"SELECT count(*) FROM knowledge.{name}"  # noqa: S608
                    f" WHERE {what} AND principal_id = :o"
                ),
                {"o": OTHER},
            ).scalar_one()
            for name, what in THEIRS.items()
        }


OTHER = "prn_synthetic0002"
#: Where words of a request stand.
THEIRS = {
    "prep_research_returns": "true", "prep_research_earlier": "true",
    "prep_write_orders": "body->>'basis' <> ''", "research_exchanges": "length(body) > 0",
    "prep_worker_runs": "body->>'request' <> ''",
}  # fmt: skip


def test_what_research_leaves_is_erased_in_time(cloned_database_url: str, tmp_path: Path) -> None:
    """The owner's rule of 2026-12-31: full texts after 24 hours, everything else after 14 days."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    stage.turn()
    end, folder = stage.comp.clock.now, stage.asked_in(run)
    assert (folder / RESULT).exists()
    # Its end counts, and not when it was asked.
    stage.sql("UPDATE knowledge.research_exchanges SET opened_at = opened_at - interval '5 days'")
    # The database's own clock wrote this one, and it does not know the invented day.
    stage.sql("UPDATE knowledge.prep_research_earlier SET kept_at = :at")
    start = stage.first.entry().start_at
    whole = left_of(stage)
    assert whole.pop("records") > 5
    assert whole == {"returns": 1, "earlier": 1, "basis": 1, "asked": 1, "runs": 1}
    assert cleaned(stage, end + timedelta(hours=23)) == {}
    # The update of a prep that is still to come is compared with the first one. This stays.
    stage.sql("UPDATE knowledge.meetings SET start_at = :s, end_at = :s + interval '1 hour'"
              " WHERE meeting_id = :id", s=end + timedelta(hours=30),
              id=stage.first.meeting_id)  # fmt: skip
    # Another owner's step finds nothing here, however late it is.
    late, before = end + timedelta(days=40), left_of(stage)
    assert set(rows_of(stage, OTHER, late).values()) == {0}
    assert not SqlResearchCleaning(stage.comp.engine, OTHER).ends([folder.name])
    assert left_of(stage) == before
    did = cleaned(stage, end + timedelta(hours=25))
    assert (did["returns"], did["copies"]) == (1, 1) and did["files"] >= 4
    assert {one.name[:6] for one in folder.iterdir()} <= {"REQUES", "CLOSED", "TAKEN_"}
    assert {name: n for name, n in left_of(stage).items() if name != "records"} == {
        "returns": 0, "earlier": 1, "basis": 0, "asked": 1, "runs": 1,
    }  # fmt: skip
    assert cleaned(stage, end + timedelta(hours=31)) == {"earlier": 1}
    before = left_of(stage)
    assert cleaned(stage, end + timedelta(days=13)) == {} and left_of(stage) == before
    # Until then nobody can delete a record, whatever a login may do.
    with pytest.raises(DBAPIError, match="never changed or deleted"):
        stage.sql("DELETE FROM knowledge.research_records")
    with pytest.raises(DBAPIError, match="never changed or deleted"):
        stage.sql("UPDATE knowledge.research_records SET name = 'x'")
    # The step's login may only ask for it, and no date that it gives brings the end nearer.
    forget = text("SELECT knowledge.forget_research_records(:me, 'infinity')")
    with stage.engines[WORKER].begin() as link:
        assert link.execute(forget, {"me": PRINCIPAL}).scalar_one() == 0
    assert role_faults(stage.engines[WORKER], PRINCIPAL) == ()
    for refused in (READER, OWNER):
        with (
            pytest.raises(DBAPIError, match="permission denied"),
            stage.engines[refused].begin() as link,
        ):
            link.execute(forget, {"me": PRINCIPAL})
    with (
        pytest.raises(DBAPIError, match="permission denied"),
        stage.engines[WORKER].begin() as link,
    ):
        link.exec_driver_sql("DELETE FROM knowledge.research_records")
    stage.comp.clock.now = end + timedelta(days=15)
    stage.at_the_time()
    with stage.engines[WORKER].begin() as link:  # each owner's own, and nobody else's
        assert link.execute(forget, {"me": "prn_synthetic0002"}).scalar_one() == 0
    did = cleaned(stage, end + timedelta(days=15))
    assert did == {"folders": 1, "records": before["records"], "requests": 1, "runs": 1}
    assert set(left_of(stage).values()) == {0}
    assert not folder.exists()
    # That it was asked, and the prep that came of it, stand.
    with stage.comp.engine.connect() as link:
        row = link.execute(text("SELECT outcome FROM knowledge.research_exchanges")).one()
    assert row.outcome == "handed_in" and written(stage)[:3] == (1, 1, 1)
    assert [one.outcome for one in stage.runs.of_job(run.job_id or "")] == ["verified"]
    assert start is not None
    with pytest.raises(DBAPIError, match="never changed or deleted"):
        stage.sql("TRUNCATE knowledge.research_records")


def test_a_request_that_ended_badly_is_erased_as_well(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, _ = stage.asked()
    end = stage.comp.clock.now
    stage.sql("UPDATE knowledge.research_exchanges SET closed_at = :e, outcome = 'late'", e=end)
    assert not [one for one in stage.asked_in(run).iterdir() if one.name.startswith("LANE")]
    assert cleaned(stage, end + timedelta(days=1))["files"] == 4
    stage.sql(
        "UPDATE knowledge.prep_worker_runs SET is_open = false, stage = 'ended',"
        " updated_at = :e, body = body || jsonb_build_object('stage', 'ended')", e=end,
    )  # fmt: skip
    cleaned(stage, end + timedelta(days=15))
    assert set(left_of(stage).values()) == {0}


@pytest.mark.parametrize("off", ["research_exchange_enabled", "prep_dispatch_enabled"])
def test_switched_off_with_its_folder_the_research_is_still_erased(
    cloned_database_url: str, tmp_path: Path, off: str
) -> None:
    """N2 of the review of 69b94fd01: only the exchange closes a request, so this one stays open."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    folder = stage.asked_in(run)
    with stage.comp.engine.connect() as link:
        due = link.execute(
            text("SELECT synthesis_due FROM knowledge.research_exchanges")
        ).scalar_one()
    stage.settings = stage.settings.model_copy(
        update={"research_exchange_enabled": False, off: False}
    )
    stage.steps = prep_notebook_steps(
        stage.settings, stage.engines[WORKER], PRINCIPAL, stage.ports()
    )
    names = {step.name for step in stage.steps}
    assert "research_cleaning" in names and "research_exchange" not in names
    assert (names == {"research_cleaning"}) is (off == "prep_dispatch_enabled")
    with stage.comp.engine.connect() as link:
        lanes = link.execute(
            text("SELECT lanes_due FROM knowledge.research_exchanges")
        ).scalar_one()
    mine = SqlResearchCleaning(stage.engines[WORKER], PRINCIPAL)
    assert lanes < due and mine.ends([folder.name]) == {folder.name: due}
    assert cleaned(stage, due + timedelta(hours=23)) == {}
    assert cleaned(stage, due + timedelta(hours=24)).keys() == {"files"}
    assert {one.name[:6] for one in folder.iterdir()} <= {"REQUES", "TAKEN_"}
    # What was written 14 days ago belongs to a request that ended later. Nobody can delete it.
    stage.comp.clock.now = due + timedelta(days=14) - timedelta(minutes=1)
    stage.at_the_time()
    assert SqlResearchCleaning(stage.engines[WORKER], PRINCIPAL).parts(
        stage.comp.clock.now, due, due)["records"]() == 0  # fmt: skip
    with pytest.raises(DBAPIError, match="never changed or deleted"):
        stage.sql("DELETE FROM knowledge.research_records WHERE request_id IS NOT NULL")
    did = cleaned(stage, due + timedelta(days=14))
    assert (did["folders"], did["requests"], did["runs"]) == (1, 1, 1) and did["records"] > 0
    assert set(left_of(stage).values()) == {0} and not folder.exists()
    # Switched on again, the run that was left open ends, and nothing stops at it.
    stage.settings = stage.settings.model_copy(update=ON | {"prep_dispatch_enabled": True})
    stage.new_process()
    stage.turn()
    assert all(one.outcome for one in stage.runs.of_job(run.job_id or ""))


def test_the_rows_of_another_owner_stay(cloned_database_url: str, tmp_path: Path) -> None:
    """With the very same ids, which only an accident would make."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    # A prep that was written has no reasons. The same table, with one that names an id.
    stage.sql("UPDATE knowledge.prep_worker_runs SET body = body || jsonb_build_object("
              "'reasons', jsonb_build_array('word:' || CAST(:what AS text), 'bare'))"
              " WHERE body->>'outcome' = 'verified'",
              what="C1")  # fmt: skip
    copied(stage, *THEIRS)
    stage.sql("UPDATE knowledge.prep_research_earlier SET kept_at = :at")
    there = theirs(stage)
    assert set(there.values()) == {1}
    did = rows_of(stage, PRINCIPAL, stage.comp.clock.now + timedelta(days=40))
    assert {name for name, n in did.items() if n == 1} == set(did) - {"records"}
    assert theirs(stage) == there
    with stage.comp.engine.connect() as link:
        said = link.execute(
            text(
                "SELECT body->'reasons' FROM knowledge.prep_worker_runs"
                " WHERE body->>'outcome' = 'verified' ORDER BY principal_id = :o"
            ),
            {"o": OTHER},
        ).scalars()
        assert list(said) == [["word", "bare"], ["word:C1", "bare"]]


def test_what_may_not_be_erased_is_told_and_keeps_nothing_else(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """N3 of the same review: without the right to the function no file was ever erased."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    stage.turn()
    assert stage.result(run) == ("verified", ())
    folder, end = stage.asked_in(run), stage.comp.clock.now
    (may,) = ("knowledge.forget_research_records(text, timestamptz)",)
    stage.sql(f'REVOKE EXECUTE ON FUNCTION {may} FROM "{WORKER}"')
    for hours in (1, 2):
        stage.comp.clock.now = end + timedelta(days=15, hours=hours)
        stage.plane("research_cleaning")
    left = left_of(stage)
    assert left.pop("records") > 5 and set(left.values()) <= {0} and not folder.exists()
    with stage.comp.engine.connect() as link:
        said = [
            row.body["content"]
            for row in link.execute(text("SELECT body FROM knowledge.prep_service_alerts"))
        ]
    (kept,) = [one for one in said if one["kind"] == "research_not_erased"]
    assert (kept["reason"], kept["requests"]) == ("records:failed", 0)


@pytest.mark.parametrize("on", [True, False])
def test_each_reason_is_told_once_a_day_also_without_the_dispatcher(
    cloned_database_url: str, tmp_path: Path, on: bool
) -> None:
    """P3 of the review of 5c4023ae4: with the dispatcher off nobody told the alert."""
    stage = prepared(cloned_database_url, tmp_path)
    stage.settings = stage.settings.model_copy(
        update={"meeting_notebooks_workspace_id": "gone", "prep_dispatch_enabled": on}
    )
    day = stage.comp.clock.now

    def unseen() -> list[str]:
        found = SqlNoticeInbox(stage.comp.engine, PRINCIPAL).unseen()
        return [str(one.content["reason"]) for one in found]

    def stored() -> list[str]:
        found = SqlAlertStore(stage.comp.engine, PRINCIPAL).all()
        return sorted(str(one.content["reason"]) for one in found)

    for after in (timedelta(0), timedelta(hours=1)):
        clean(stage, day + after)
    assert stored() == ["step:failed"]
    clean(stage, day + timedelta(days=1))
    assert stored() == ["step:failed"] * 2
    # Another reason of the same day is an alert of its own.
    stage.settings = stage.settings.model_copy(update={"meeting_notebooks_workspace_id": "mcp"})
    stage.sql("ALTER TABLE knowledge.prep_research_returns RENAME TO away")
    said = clean(stage, day + timedelta(days=1, hours=1))
    assert said.kept == {"returns:failed": ()}
    assert stored() == ["returns:failed", "step:failed", "step:failed"]
    assert sorted(unseen()) == ([] if on else stored())
    beats = SqlHeartbeats(stage.comp.engine, PRINCIPAL).last(["research_cleaning"])
    assert beats["research_cleaning"] is not None


def test_an_alert_that_cannot_be_stored_is_in_the_log(
    cloned_database_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    stage.settings = stage.settings.model_copy(update={"meeting_notebooks_workspace_id": "gone"})
    stage.steps = prep_notebook_steps(
        stage.settings.model_copy(update={"prep_dispatch_enabled": False}),
        stage.engines[WORKER], PRINCIPAL, stage.ports(),
    )  # fmt: skip
    stage.sql("ALTER TABLE knowledge.prep_service_alerts RENAME TO away")
    stage.plane("research_cleaning")
    (line,) = [one for one in capsys.readouterr().out.splitlines() if "research_cleaning" in one]
    assert json.loads(line)["kept"] == {"alert:failed": 1, "step:failed": 1}


def test_a_cleaning_that_cannot_be_composed_is_told(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    stage.settings = stage.settings.model_copy(update={"meeting_notebooks_workspace_id": "gone"})
    assert clean(stage, stage.comp.clock.now) == Cleaned({}, {"step:failed": ()})
    with stage.comp.engine.connect() as link:
        rows = link.execute(text("SELECT body FROM knowledge.prep_service_alerts")).all()
    assert [row.body["content"]["reason"] for row in rows] == ["step:failed"]


def changed_lane(team: Team, role: str, change: Callable[[dict[str, Any]], object]) -> None:
    path = team.folder / lane_file(Role(role))
    report = json.loads(path.read_text())
    change(report)
    path.write_text(json.dumps(report))


@pytest.mark.parametrize(
    ("change", "end"),
    [
        (lambda report: report["sources"][0].pop("locator"), "malformed"),
        (lambda report: report["sources"][0].pop("record_id"), "malformed"),
        (lambda report: report.update(lane="MEETINGS"), "lane_of_another_role"),
    ],
    ids=["no locator", "no id", "another role"],
)
def test_an_answer_of_which_nothing_can_be_made_ends_at_once(
    cloned_database_url: str, tmp_path: Path, change: Callable[[dict[str, Any]], object], end: str
) -> None:
    """N5 of the same review: it was tried each minute until the synthesis was due."""
    stage = prepared(cloned_database_url, tmp_path)
    _, team = stage.asked()
    team.work(SAY)
    changed_lane(team, "DOCUMENTS", change)
    assert stage.turn() == {f"closed:{end}": 1}


@pytest.mark.parametrize("error", [EvidenceNotReadError("synthetic"), KeyError("synthetic")])
def test_a_brief_that_cannot_be_read_to_the_end_ends_its_run(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)

    def refuse(*_: object) -> None:
        raise error

    monkeypatch.setattr(SourceReader, "finish", refuse)
    stage.turn()
    (done,) = stage.runs.of_job(run.job_id or "")
    assert done.outcome == "return_not_usable"


def test_only_the_current_transcript_is_listed(cloned_database_url: str, tmp_path: Path) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    for n, current in ((1, False), (2, True)):
        words = f"Ada Moss: version {n}"
        stage.sql(
            "INSERT INTO knowledge.meeting_transcripts (transcript_id, principal_id, meeting_id,"
            " version_number, is_current, workspace_id, path, sha256, size_bytes, format,"
            " utterance_count, last_offset_seconds, character_count, content_text, attached_by,"
            " attached_at) VALUES (:t, :me, :id, :n, :c, 'mcp', :path, :sha, 20,"
            " 'timestamped_md_v1', 1, 0, 19, :body, 'principal', :at)",
            t=f"mtr_synthetic000{n}", id=EARLIER, n=n, c=current, path=f"Synthetic/{n}.txt",
            sha=sha(words), body=words,
        )  # fmt: skip
    mine = SqlReadingSources(stage.comp.engine, PRINCIPAL)
    assert set(mine.records_of([EARLIER])) == {
        SourceRef("MEETINGS", NOTE), SourceRef("MEETINGS", "mtr_synthetic0002"),
    }  # fmt: skip


def test_rows_of_two_owners_are_never_read_together(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    mine, now = SqlReadingSources(stage.comp.engine, PRINCIPAL), stage.comp.clock.now
    copied(
        stage, "communication_messages", message_id="cmsg_srcha000099", conversation_id="talk-1",
        message_time=(now - MINUTE).isoformat(),
    )  # fmt: skip
    assert len(mine.threads(["cmsg_srcha000001"], now, 9)[0]) == 2
    stage.asked()
    stage.sql("UPDATE knowledge.research_exchanges SET closed_at = :at, outcome = 'late'")
    meeting = stage.first.meeting_id
    assert len(mine.exchanges_of(meeting, None)) == 1
    # Another owner's job of this id is for this Meeting, and the one of this owner is not.
    copied(stage, "prep_dispatch_jobs")
    moves = (
        "UPDATE knowledge.prep_dispatch_jobs SET meeting_id = :id WHERE principal_id = :me",
        "UPDATE knowledge.meetings SET principal_id = :other WHERE meeting_id = :id",
    )
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql("SET LOCAL session_replication_role = replica")
        link.execute(text(moves[0]), {"id": EARLIER, "me": PRINCIPAL})
    assert mine.exchanges_of(meeting, None) == ()
    # Notes of a Meeting that is another owner's.
    note = SourceRef("MEETINGS", NOTE)
    assert set(mine.open([note], PROJECT)) == {note}
    with stage.comp.engine.begin() as link:
        link.exec_driver_sql("SET LOCAL session_replication_role = replica")
        link.execute(text(moves[1]), {"id": EARLIER, "other": OTHER})
    assert dict(mine.open([note], PROJECT)) == {}


def test_an_email_is_cited_with_the_name_of_its_sender(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    ref = SourceRef("CORRESPONDENCE", "cmsg_srcha000001")
    mine = SqlReadingSources(stage.comp.engine, PRINCIPAL)

    def cited() -> str:
        return mine.open([ref], PROJECT)[ref].title

    def contact(n: int, name: str) -> None:
        stage.sql(
            "INSERT INTO knowledge.entities (entity_id, principal_id, entity_type, canonical_name,"
            " display_name) VALUES (:e, :me, 'person', lower(:n), :n)",
            e=f"ent_synthetic000{n}", n=name,
        )  # fmt: skip
        stage.sql(
            "INSERT INTO knowledge.entity_communication_methods (communication_method_id,"
            " entity_id, principal_id, method_type_code, usage_context_code, normalized_value,"
            " display_value) VALUES (:c, :e, :me, 'email', 'office', 'other@example.com',"
            " 'other@example.com')",
            c=f"ecmm_synthetic000{n}", e=f"ent_synthetic000{n}",
        )  # fmt: skip

    rest = " sent at 5:00 AM on 01/15/2027 with subject Fern Hall access"
    assert cited() == f"Email from other@example.com{rest}"
    stage.sql(
        "INSERT INTO knowledge.meeting_attendees (attendee_id, principal_id, meeting_id,"
        " display_name, email_normalized, added_at) VALUES ('matt_synthetic0001', :me, :id,"
        " 'A. Moss', 'other@example.com', :at)", id=EARLIER,
    )  # fmt: skip
    assert cited() == f"Email from A. Moss{rest}"
    contact(1, "Ada Moss")
    assert cited() == f"Email from Ada Moss{rest}"
    # Two people with one address: nobody can tell who wrote.
    contact(2, "Evan Bode")
    assert cited() == f"Email from other@example.com{rest}"
    # A stored message never changes; only this test makes two others of it.
    stage.sql("ALTER TABLE knowledge.communication_messages DISABLE TRIGGER USER")
    stage.sql("UPDATE knowledge.communication_messages SET subject = 'The \"old\" [gate]; now'")
    assert cited().endswith('with subject The "old" gate now')
    stage.sql("UPDATE knowledge.communication_messages SET subject = NULL, sender_address = NULL")
    assert cited().startswith("Email from an unnamed sender sent at ")
    assert cited().endswith("/2027 without a subject")


def test_the_request_stands_as_it_was_written(cloned_database_url: str, tmp_path: Path) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    stage.until(WorkerStage.WANTING_REQUEST)
    assert stage.parts.writer is not None
    stage.sql(
        "UPDATE knowledge.meetings SET description = 'Agenda: another thing',"
        " version = version + 1 WHERE meeting_id = :id", id=stage.first.meeting_id,
    )  # fmt: skip
    assert stage.parts.writer.write() == {"written_before": 1}
    with stage.comp.engine.connect() as link:
        rows = link.execute(
            text("SELECT body, written_by FROM knowledge.research_records WHERE kind = 'request'")
        ).all()
    assert [row.written_by for row in rows] == [CONTROLLER]
    kept = json.loads(bytes(rows[0].body))
    assert [row[1] for row in kept["descriptors"]] == [SCOPE] * len(kept["files"])
    assert kept["request"]["synthetic"] is True


def test_a_job_that_is_too_late_wakes_no_researcher(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    while stage.run_at(WorkerStage.WANTING_REQUEST) is None:
        stage.plane("prep_dispatch", "prep_worker")
        stage.comp.clock.now += MINUTE
    job = stage.job(Phase.INITIAL)
    stage.comp.clock.now = job.native_deadline - 30 * MINUTE
    assert stage.parts.writer is not None
    assert stage.parts.writer.write() == {"too_late": 1}
    assert stage.mail.sent == []


def first_word(did: Mapping[str, int]) -> str:
    return next(iter(did)).removeprefix("closed:")


def test_a_meeting_is_asked_for_twice_and_not_a_third_time(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = prepared(cloned_database_url, tmp_path)
    for attempt in (1, 2):
        run, team = stage.asked()
        assert run.attempt == attempt
        team.work(SAY)
        for path in stage.asked_in(run).glob("LANE_*"):
            path.unlink()
        assert stage.turn() == {"closed:no_lane": 1}
        assert stage.result(run) == ("research_no_lane", ())
    stage.mail.sent.clear()
    # It is claimed and given up in the same turn: nobody sees it want a request.
    job = run.job_id or ""
    while len(tries := stage.runs.of_job(job)) < 3 or any(one.outcome is None for one in tries):
        stage.plane()
        stage.comp.clock.now += MINUTE
        assert stage.comp.clock.now < (stage.first.entry().start_at or stage.comp.clock.now)
    (third,) = [one for one in tries if one.attempt == 3]
    assert third.outcome == "research_asked_twice" and stage.mail.sent == []


@pytest.mark.parametrize("broken", ["no phase", "no lane", "odd brief"])
def test_an_answer_that_nobody_can_use_ends_its_own_request_only(
    cloned_database_url: str, tmp_path: Path, broken: str
) -> None:
    """H2 of the review of 70eeeab2b: it held up every Meeting until the claim had run out."""
    stage = prepared(cloned_database_url, tmp_path)
    run, team = stage.asked()
    team.work(SAY)
    folder = stage.asked_in(run)
    for path in sorted(folder.glob("LANE_*")):
        if broken == "no lane":
            path.unlink()
        elif broken == "no phase":
            path.write_text(json.dumps({**json.loads(path.read_text()), "phase": None}))
    if broken == "odd brief":
        brief = json.loads((folder / BRIEF).read_text())
        brief["document"]["sections"][0]["parts"] = [{"kind": "claim"}]
        (folder / BRIEF).write_text(json.dumps(brief))
    first = stage.turn()
    assert (
        first
        == {
            "no phase": {"closed:malformed": 1},
            "no lane": {"closed:no_lane": 1},
            "odd brief": {"closed:handed_in": 1, "read_to_the_end": 1},
        }[broken]
    )
    assert (
        stage.result(run)
        == {
            "no phase": ("research_malformed", ()),
            "no lane": ("research_no_lane", ()),
            "odd brief": ("brief", ("part_not_complete:section-1.1",)),
        }[broken]
    )
    assert written(stage)[2] == 0
    if broken == "odd brief":
        return
    # Somebody is told, once.
    with stage.comp.engine.connect() as link:
        told = [row.body["content"] for row in link.execute(
            text("SELECT body FROM knowledge.prep_service_alerts"))]  # fmt: skip
    bad = [one for one in told if one["kind"] == "research_ended_without_a_result"]
    assert [one["reason"] for one in bad] == [first_word(first)]
    # There is time left, so the same Meeting is asked for once more, and that one is good.
    again, team = stage.asked()
    assert (again.job_id, again.attempt) == (run.job_id, 2)
    team.work(SAY)
    assert stage.turn() == {"closed:handed_in": 1, "read_to_the_end": 1}
    assert stage.result(again) == ("verified", ())

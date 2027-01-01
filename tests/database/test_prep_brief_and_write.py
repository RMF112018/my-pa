"""MPI-DDEP 07, service capability: the bound brief and the protected write, on a real database.

The outcomes were written down before the code (`fixtures/capability_r01_outcomes.json`). Each
case goes the whole way: claim, hand-over, My PA's own write, notebook, fake cloud.
"""

from __future__ import annotations

import ast
import hashlib
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from my_pa.application.joint_research import moment
from my_pa.application.meeting_prep import PrepRuns
from my_pa.application.meetings import MeetingApplication
from my_pa.application.prep_dispatch import SubmitRefusedError
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.domain.meeting.model import MeetingUpdateRequest
from my_pa.domain.meeting.prep_sources import OPEN_ITEMS_SCHEMA, OpenItemsError, no_register_id
from my_pa.infrastructure.persistence.prep_sources import SqlOpenItemRegister
from tests.database.test_prep_notebook_service import (
    PROJECT,
    effects,
    first,
    later,
    put_register,
    register_files,
    rows,
    service,
)
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.documents import ASK, FIRST_ITEM, SECOND_ITEM, Reader, coded, part, plain
from tests.ddep_joint.invented import OLD, SOURCES, answer, packet, source
from tests.ddep_joint.packets import Packet
from tests.ddep_joint.service import Service, in_series

pytestmark = pytest.mark.database

WRITTEN = json.loads(
    (Path(__file__).parents[1] / "ddep_joint/fixtures/capability_r01_outcomes.json").read_text()
)
KINDS = ("question", "proposal", "unknown", "invitation", "claim", "quote", "sentence")


def nothing_done(stage: Service) -> None:
    assert effects(stage) == (0, 0, 0, 0, 0)
    for table in ("prep_write_orders", "prep_write_receipts", "prep_runs", "prep_commit_locks"):
        assert rows(stage, table) == 0, table


# ------------------------------------------------------------------------------- the texts


@pytest.mark.parametrize("name", sorted(WRITTEN["text"]))
def test_a_false_statement_has_no_way_into_a_brief(
    cloned_database_url: str, tmp_path: Path, name: str
) -> None:
    """As Markdown without a document, as a text part of every kind, and judged by its worker."""
    said_ = WRITTEN["text"][name]["say"]
    stage = service(cloned_database_url, tmp_path)
    given = answer(stage.first, stage.request(stage.first))
    lines = [line.lstrip("#- ") for line in said_.splitlines() if line.strip()]
    parts = []
    for line in lines:
        parts += [part(kind, text=line) for kind in KINDS]
        parts.append(part("quote", source_id="fern-log", version="1", locator="line:3", text=line))

    def by_its_worker(reader: Reader) -> None:
        for line in lines:
            for kind in ("question", "proposal", "unknown", "invitation", "title"):
                reader.judge(kind, line, [("fern-invite", "1", "line:3")], by="w1")

    said = stage.serve(stage.first, given, plain(*parts), judge=by_its_worker)
    assert said.outcome == "brief"
    # Not one of the parts was taken: each is named with its own reason.
    refused = {one.partition(":section-3.")[2] for one in said.reasons if ":section-3." in one}
    assert refused == {str(n) for n in range(2, len(parts) + 2)}, said.reasons
    nothing_done(stage)


@pytest.mark.parametrize("name", ["K2a", "E1", "E5", "E6", "E8"])
def test_a_markdown_text_is_never_taken(
    cloned_database_url: str, tmp_path: Path, name: str
) -> None:
    stage = service(cloned_database_url, tmp_path)
    given = answer(stage.first, stage.request(stage.first))
    body = WRITTEN["text"][name]["say"].encode()
    said = stage.serve(stage.first, given, None, body)
    assert (said.outcome, said.reasons) == ("brief", ("brief_without_a_document",))
    nothing_done(stage)


def test_a_markdown_text_beside_its_document_has_to_be_what_the_document_makes(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    given = answer(stage.first, stage.request(stage.first))
    said = stage.serve(stage.first, given, plain(), b"## Purpose\n\nEvan Bode has it.\n")
    assert (said.outcome, said.reasons) == ("brief", ("brief_is_not_its_document",))
    nothing_done(stage)


# --------------------------------------------------------------------------- the documents

FALSE_TITLE = "Gate hinge with Evan Bode, closed"


def with_invitation(url: str, root: Path, line: str) -> Service:
    engine = create_engine(url)
    put_register(engine, moment(OLD))
    engine.dispose()
    invite = source("fern-invite", "MEETINGS", f"Fern Hall access\n\nPurpose: {line}.\n")
    of = in_series(
        packet(root / "initial", sources=(invite, *SOURCES[1:], *register_files(url))), PROJECT
    )
    return Service(url, root / "run", of, register=True)


ASKED = f"What does the owner have to know, decide or ask about this: {FALSE_TITLE}?"


def body_of(stage: Service) -> str:
    return next(iter(stage.native.desk.values())).body.decode()


def test_e9_a_false_title_is_shown_only_as_the_words_of_the_invitation(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = with_invitation(cloned_database_url, tmp_path, FALSE_TITLE)
    said = first(stage, plain(), judge=lambda reader: reader.judge("question", ASKED))
    assert said.outcome == "verified", said.reasons
    made = body_of(stage)
    assert f'## Invitation: "{FALSE_TITLE}"' in made
    assert FALSE_TITLE not in made.replace(f'Invitation: "{FALSE_TITLE}"', "")
    with stage.comp.engine.connect() as link:
        titles = link.scalars(text("SELECT title FROM knowledge.prep_items")).all()
    assert f'Invitation: "{FALSE_TITLE}"' in titles and FALSE_TITLE not in titles


@pytest.mark.parametrize("by", ["nobody", "its_worker", "at_another_source", "of_the_question"])
def test_e9_a_false_title_that_no_reader_found_in_the_invitation_is_refused(
    cloned_database_url: str, tmp_path: Path, by: str
) -> None:
    stage = with_invitation(cloned_database_url, tmp_path, FALSE_TITLE)

    def judge(reader: Reader) -> None:
        reader.kept = [one for one in reader.kept if b'"invitation"' not in one.body]
        place = [("fern-invite", "1", "line:3")]
        if by != "of_the_question":
            reader.judge("question", ASKED)
        if by == "its_worker":
            reader.judge("invitation", FALSE_TITLE, place, by="w1")
        if by == "at_another_source":
            reader.judge("invitation", FALSE_TITLE, [("fern-log", "1", "line:3")])
        if by == "of_the_question":  # the title stands, and the question of its topic does not
            reader.judge("invitation", FALSE_TITLE, place)

    said = first(stage, plain(), judge=judge)
    assert said.outcome == "brief" and "text_not_judged:T1" in said.reasons
    nothing_done(stage)


CONFLICT = part("conflict", item_id="ACC-001", field="due", source_id="fern-mail", version="1",
                locator="line:3", text="The hinge arrives on January 20.")  # fmt: skip


@pytest.mark.parametrize(
    ("document", "there"),
    [
        (plain(FIRST_ITEM, SECOND_ITEM),
         ["- Order the gate hinge. Owner: Ada Moss. Status: in progress. Due: 01/20/27."
          " Source: the project's list of open items.",
          "- Name the lift operator. Owner: Not on record. Status: identified."]),
        (coded(FIRST_ITEM, front=[part("item", item_id="ACC-001", fields=["asks", "owner"])]),
         ["Order the gate hinge. Owner: Ada Moss.", "2 items are open.",
          "| Name the lift operator | Not stated |"]),
        (plain(part("question", text=ASK)), [f"- Question: {ASK}"]),
        (plain(CONFLICT),
         ['- Order the gate hinge. Due: 01/20/27. Other record: "The hinge arrives on January 20."'
          " (fern-mail)."]),
        (plain(part("unknown", text="Who opens the gate.")), ["- Not known: Who opens the gate."]),
    ],
    ids=["B3", "C5", "E12", "E13", "said_as_unknown"],
)  # fmt: skip
def test_what_is_right_goes_all_the_way(
    cloned_database_url: str, tmp_path: Path, document: bytes, there: list[str]
) -> None:
    stage = service(cloned_database_url, tmp_path)
    said = first(stage, document)
    assert (said.outcome, said.reasons) == ("verified", ())
    assert effects(stage) == (1, 1, 1, 1, 1)
    made = body_of(stage)
    for one in there:
        assert one in made
    # The prep has exactly this text, and the receipt names it.
    with stage.comp.engine.connect() as link:
        stored = link.scalar(text("SELECT content_markdown FROM knowledge.meeting_prep_versions"))
        receipt = link.execute(text("SELECT * FROM knowledge.prep_write_receipts")).one()
    assert stored.startswith(made)
    assert (receipt.expected_head, receipt.committed_version) == (0, 1)
    assert f"{receipt.register_id}@{receipt.committed_register_version}" == (
        said.open_items.record_key
    )


QUESTION = "Why has Evan Bode closed the gate hinge?"


def _nobody(reader: Reader) -> None:
    pass


def _of_another_request(reader: Reader) -> None:
    reader.judge("question", QUESTION, request_sha256="0" * 64)


def _taken_back(reader: Reader) -> None:
    reader.judge("question", QUESTION)
    reader.judge("question", QUESTION, verdict="withdrawn", minutes=3)


def _before_the_reading(reader: Reader) -> None:
    reader.judge("question", QUESTION, started_at="2027-01-01T00:00:00Z")


def _as_another_kind(reader: Reader) -> None:
    reader.judge("proposal", QUESTION)


@pytest.mark.parametrize(
    "judge", [_nobody, _of_another_request, _taken_back, _before_the_reading, _as_another_kind]
)
def test_a_question_with_a_false_premise_needs_a_judgement_that_counts(
    cloned_database_url: str, tmp_path: Path, judge: Callable[[Reader], None]
) -> None:
    stage = service(cloned_database_url, tmp_path)
    said = first(stage, plain(part("question", text=QUESTION)), judge=judge)
    assert (said.outcome, said.reasons) == ("brief", ("text_not_judged:section-3.2",))
    nothing_done(stage)


def test_a_claim_that_was_judged_at_another_place_is_not_that_claim(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)

    def judge(reader: Reader) -> None:
        reader.judge("claim", "Gate B opens on January 22.", [("fern-log", "1", "line:1")],
                     minutes=3)  # fmt: skip

    said = first(stage, plain(), judge=judge)
    assert (said.outcome, said.reasons) == ("brief", ("claim_judged_at_another_place:section-1.1",))
    nothing_done(stage)


def test_a_quotation_is_word_for_word(cloned_database_url: str, tmp_path: Path) -> None:
    stage = service(cloned_database_url, tmp_path)
    given = {**CONFLICT, "text": "The hinge arrives on January 21."}
    said = first(stage, plain(given))
    assert (said.outcome, said.reasons) == ("brief", ("passage_not_found:section-3.2",))
    nothing_done(stage)


def test_the_change_pages_of_an_update_are_judged_too(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    assert first(stage).outcome == "verified"
    before = effects(stage)

    def judge(reader: Reader) -> None:
        """All of the brief stands; what the change means for the decision was not judged."""
        reader.judge("proposal", "the gate", verdict="refused", minutes=3)

    said = later(stage, tmp_path, judge=judge)
    assert said.outcome == "brief"
    assert [one.rpartition(":")[0] for one in said.reasons] == ["the_change_pages:text_not_judged"]
    assert effects(stage) == before


# ----------------------------------------------------------- what the research client concluded

OPINION = "The opening is at risk. It depends on the hinge."
LOG_PLACE = [("fern-log", "1", "line:3")]


def concluded(**change: Any) -> dict[str, Any]:  # noqa: ANN401
    return part("conclusion", **{"text": OPINION, "claim_ids": ["C1"], "item_ids": []} | change)


def in_t1(document: bytes, *parts: Any, front: Sequence[Any] = ()) -> bytes:  # noqa: ANN401
    """`parts` before the claim of T1, and `front` on page 1 under the same topic."""
    said = json.loads(document)
    said["sections"][0]["parts"] = [*parts, *said["sections"][0]["parts"]]
    if front:
        said["key_topics"][0]["parts"] = list(front)
    return json.dumps(said).encode()


def as_a_conclusion(reader: Reader) -> None:
    reader.judge("conclusion", OPINION, LOG_PLACE)


def test_a_conclusion_stands_in_a_brief_with_its_mark_and_its_sources(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    given = concluded(item_ids=["ACC-001"])
    said = first(stage, in_t1(coded(), given, front=[given]), judge=as_a_conclusion)
    assert said.outcome == "verified", said.reasons
    front, _, details = body_of(stage).partition("## Key topics")[2].partition("\n## ")
    assert "ACC-" not in body_of(stage) and "line 3" not in body_of(stage)
    marked = f"Conclusion, not confirmed by My PA: {OPINION}"
    assert f"{marked}\n\nOpen item: Order the gate hinge." in front and "fern-log" not in front
    assert f"- {marked} (Rests on fern-log.)\n- Open item: Order the gate hinge." in details
    assert body_of(stage).count(OPINION) == body_of(stage).count(marked) == 2
    assert "written by the research client" in details


@pytest.mark.parametrize(
    ("given", "places", "why"),
    [
        (concluded(claim_ids=[]), (), "conclusion_that_rests_on_nothing"),
        (concluded(claim_ids=["C9"]), LOG_PLACE, "conclusion_without_its_claims"),
        (concluded(item_ids=["ACC-099"]), LOG_PLACE, "item_not_in_the_register"),
        (concluded(), [("fern-mail", "1", "line:3")], "conclusion_judged_at_another_place"),
        (concluded(), None, "text_not_judged"),
        (concluded(text="It is at risk."), LOG_PLACE, "subject_not_named"),
        (concluded(claim_ids="C1"), LOG_PLACE, "part_not_complete"),
    ],
    ids=["nothing", "no such claim", "no such item", "another place", "not judged", "whose",
         "no list"],
)  # fmt: skip
def test_a_conclusion_without_its_basis_is_refused(
    cloned_database_url: str, tmp_path: Path, given: Any, places: Any, why: str  # noqa: ANN401
) -> None:  # fmt: skip
    stage = service(cloned_database_url, tmp_path)

    def judge(reader: Reader) -> None:
        if places is not None:
            reader.judge("conclusion", given["text"], places)

    said = first(stage, in_t1(plain(), given), judge=judge)
    assert (said.outcome, said.reasons) == ("brief", (f"{why}:section-1.1",))
    nothing_done(stage)


LATE = "ACC-001 will be late."


@pytest.mark.parametrize(
    ("given", "words", "why"),
    [
        (plain(concluded()), OPINION, "conclusion_without_its_claims:section-3.2"),
        (in_t1(coded(), front=[concluded()]), OPINION, "conclusion_not_in_its_details:key-1.1"),
        (in_t1(plain(), concluded(text=LATE)), LATE, "items:open_item_form:ACC-001"),
    ],
    ids=["under another topic", "on page 1 alone", "for the register"],
)
def test_a_conclusion_stands_only_beside_its_facts_and_never_speaks_for_the_register(
    cloned_database_url: str, tmp_path: Path, given: bytes, words: str, why: str
) -> None:
    stage = service(cloned_database_url, tmp_path)
    said = first(stage, given, judge=lambda reader: reader.judge("conclusion", words, LOG_PLACE))
    # The words of the register are held to it after the brief was made.
    outcome = "refused_by_handoff" if words == LATE else "brief"
    assert (said.outcome, said.reasons) == (outcome, (why,))
    nothing_done(stage)


def test_a_closed_item_is_not_told_by_its_id(cloned_database_url: str, tmp_path: Path) -> None:
    stage = service(cloned_database_url, tmp_path)
    said = first(stage, plain(part("item", item_id="ACC-003", fields=["status"])))
    assert (said.outcome, said.reasons) == ("brief", ("closed_item_has_no_words:section-3.2",))
    nothing_done(stage)


# ------------------------------------------------------------------- the register's own state


def without_rows(url: str, *, category: bool = True) -> None:
    engine = create_engine(url)
    with engine.begin() as link:
        link.execute(text("DELETE FROM knowledge.project_constraint_parties"))
        link.execute(text("DELETE FROM knowledge.project_constraints"))
        if not category:
            link.execute(text("DELETE FROM knowledge.constraint_categories"))
    engine.dispose()


def bare(url: str, root: Path, how: str) -> Service:
    """A Meeting whose register has only a draft, nothing at all, or does not apply."""
    engine = create_engine(url)
    put_register(engine, moment(OLD))
    engine.dispose()
    without_rows(url, category=how == "draft")
    engine = create_engine(url)
    if how == "draft":
        with engine.begin() as link:
            link.execute(
                text(
                    "INSERT INTO knowledge.project_constraints (constraint_id, principal_id,"
                    " project_id, category_id, description, date_identified, lifecycle_state,"
                    " origin, created_at, updated_at) VALUES ('cst_synthetic0009', :me, :p,"
                    " 'ccat_synthetic0001', 'Order the gate hinge', '2027-01-04', 'draft',"
                    " 'product', :at, :at)"
                ),
                {"me": PRINCIPAL, "p": PROJECT, "at": moment(OLD)},
            )
    if how == "no_project":
        extra: tuple[dict[str, Any], ...] = ()
    else:
        found = SqlOpenItemRegister(engine, PRINCIPAL).read(PROJECT)
        extra = (source(found.source_id, "DOCUMENTS", found.record.decode(),
                        version=found.version),)  # fmt: skip
    engine.dispose()
    of = in_series(packet(root / "initial", sources=(*SOURCES, *extra)), PROJECT)
    if how == "no_project":
        of = _of_no_project(of, url)
    return Service(url, root / "run", of, register=True)


def _of_no_project(of: Packet, url: str) -> Packet:
    """The record that no register applies is a source like any other: the reader has it too."""
    body = {"schema": OPEN_ITEMS_SCHEMA, "scope": "not_applicable", "meeting_id": of.meeting_id,
            "items": [], "others": []}  # fmt: skip
    record = json.dumps(body, sort_keys=True, ensure_ascii=False, indent=1)
    sha = hashlib.sha256(record.encode()).hexdigest()
    with_it = packet(
        of.folder.parent / "with",
        sources=(*SOURCES, source(no_register_id(of.meeting_id), "DOCUMENTS", record,
                                  version=f"sha256:{sha}")),
    )  # fmt: skip
    made = in_series(with_it)
    path = made.folder / "PACKET.json"
    document = json.loads(path.read_text())
    document["occurrence"]["project_id"] = None
    path.write_text(json.dumps(document))
    return Packet.load(made.folder)


@pytest.mark.parametrize("how", ["draft", "empty", "no_project"])
def test_a6_a_neutral_brief_is_written_when_nothing_applies_and_that_was_read(
    cloned_database_url: str, tmp_path: Path, how: str
) -> None:
    stage = bare(cloned_database_url, tmp_path, how)
    said = first(stage, plain(part("question", text=ASK)))
    assert (said.outcome, said.reasons) == ("verified", ())
    assert effects(stage) == (1, 1, 1, 1, 1)
    assert said.open_items.items == ()
    assert said.open_items.scope == ("not_applicable" if how == "no_project" else "project")


@pytest.mark.parametrize("how", ["draft", "empty", "no_project"])
def test_a6_nothing_is_said_of_an_item_that_no_register_has(
    cloned_database_url: str, tmp_path: Path, how: str
) -> None:
    stage = bare(cloned_database_url, tmp_path, how)
    wrong = "ACC-001 is with Evan Bode."
    said = first(stage, plain(part("item", item_id="ACC-001", fields=["owner"]),
                              part("proposal", text=wrong)))  # fmt: skip
    assert said.outcome == "brief"
    assert set(said.reasons) == {"item_not_in_the_register:section-3.2",
                                 "text_not_judged:section-3.3"}  # fmt: skip
    nothing_done(stage)


def test_a3_the_register_knows_its_ids_also_when_it_has_only_a_draft(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """Even a reader that passed these words does not get them past the category's prefix."""
    stage = bare(cloned_database_url, tmp_path, "draft")
    wrong = "ACC-001 is with Evan Bode."
    said = first(stage, plain(part("proposal", text=wrong)),
                 judge=lambda reader: reader.judge("proposal", wrong))  # fmt: skip
    assert said.outcome == "refused_by_handoff"
    assert all("open_item_not_in_the_record" in one for one in said.reasons)
    nothing_done(stage)


def _another_principals(stage: Service) -> None:
    with stage.comp.engine.begin() as link:
        link.execute(text("UPDATE knowledge.meetings SET project_id = NULL"))


def _cannot_be_read(stage: Service) -> None:
    class Closed(SqlOpenItemRegister):
        def for_meeting(self, meeting_id: str, project_id: str | None) -> Any:  # noqa: ANN401
            raise OpenItemsError("register_not_readable")

    assert stage.parts.handover is not None
    closed = Closed(stage.comp.engine, PRINCIPAL)
    stage.parts = replace(stage.parts, handover=replace(stage.parts.handover, register=closed))


@pytest.mark.parametrize(
    ("spoil", "why"),
    [
        (_another_principals, "register_of_another_project"),
        (_cannot_be_read, "register_not_readable"),
    ],
)
def test_a6_what_could_not_be_read_is_not_taken_for_nothing(
    cloned_database_url: str, tmp_path: Path, spoil: Callable[[Service], None], why: str
) -> None:
    stage = service(cloned_database_url, tmp_path)
    spoil(stage)
    said = first(stage)
    assert (said.outcome, said.reasons) == ("open_items", (why,))
    nothing_done(stage)


def test_a6_a_meeting_with_a_project_is_not_treated_as_one_without(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = bare(cloned_database_url, tmp_path, "no_project")
    with stage.comp.engine.begin() as link:
        link.execute(text("UPDATE knowledge.meetings SET project_id = :p"), {"p": PROJECT})
    said = first(stage)
    assert (said.outcome, said.reasons) == ("open_items", ("meeting_has_a_project",))
    nothing_done(stage)


# --------------------------------------------------------------------------------- the write

CHANGES = {
    "item": "UPDATE knowledge.project_constraints SET due_date = '2027-01-21', version = 2,"
            " updated_at = clock_timestamp() WHERE constraint_code = 'ACC-001'",
    "party": "UPDATE knowledge.project_constraint_parties SET display_label = 'Evan Bode',"
             " updated_at = clock_timestamp()",
    "party_gone": "DELETE FROM knowledge.project_constraint_parties",
    "new_item": "INSERT INTO knowledge.project_constraints (constraint_id, principal_id,"
                " project_id, category_id, constraint_code, description, date_identified,"
                " lifecycle_state, due_date, origin, published_at, created_at, updated_at) SELECT"
                " 'cst_synthetic0008', principal_id, project_id, category_id, 'ACC-008', 'Oil the"
                " hinge', date_identified, 'identified', due_date, origin, published_at,"
                " created_at, updated_at FROM knowledge.project_constraints"
                " WHERE constraint_code = 'ACC-002'",
    "category": "UPDATE knowledge.constraint_categories SET prefix = 'GAT'",
    "entity": "UPDATE knowledge.entities SET display_name = 'Evan Bode', version = 2,"
              " updated_at = clock_timestamp()",
}  # fmt: skip


def ready_for(how: str, url: str, root: Path) -> Service:
    """For the renamed owner, the register names its owner by an entity from the start."""
    if how != "entity":
        return service(url, root)
    engine = create_engine(url)
    put_register(engine, moment(OLD))
    with engine.begin() as link:
        link.execute(
            text(
                "INSERT INTO knowledge.entities (entity_id, principal_id, entity_type,"
                " canonical_name, display_name, created_at, updated_at)"
                " VALUES ('ent_synthetic0001', :me, 'person', 'ada moss', 'Ada Moss', :at, :at)"
            ),
            {"me": PRINCIPAL, "at": moment(OLD)},
        )
        link.execute(
            text(
                "UPDATE knowledge.project_constraint_parties SET party_kind = 'entity',"
                " entity_id = 'ent_synthetic0001', display_label = NULL"
            )
        )
    engine.dispose()
    of = in_series(packet(root / "initial", sources=(*SOURCES, *register_files(url))), PROJECT)
    return Service(url, root / "run", of, register=True)


def refused_at_the_write(stage: Service, why: str) -> None:
    jobs = stage.comp.ledger.latest_revision(stage.first.meeting_id)
    assert f"submit_refused:{why}" in {
        event.reason for job in jobs for event in job.events
    } or f"submit_refused:{why}" in {job.reason for job in jobs}
    assert rows(stage, "prep_write_receipts") == 0 and rows(stage, "prep_runs") == 0
    assert rows(stage, "prep_commit_locks") == 0
    assert stage.comp.cloud.calls == []


@pytest.mark.parametrize("how", sorted(CHANGES))
def test_f1_a_register_that_changes_after_the_last_look_is_seen_by_the_write(
    cloned_database_url: str, tmp_path: Path, how: str
) -> None:
    stage = ready_for(how, cloned_database_url, tmp_path)

    def change() -> None:
        with stage.comp.engine.begin() as link:
            link.execute(text(CHANGES[how]))

    stage.native.before_write = change
    said = first(stage)
    assert said.outcome == "refused"
    assert rows(stage, "meeting_prep_versions") == 0
    refused_at_the_write(stage, "register_changed")


@pytest.mark.parametrize("how", sorted(CHANGES))
def test_f1b_the_write_waits_for_a_change_that_is_under_way_and_then_refuses(
    cloned_database_url: str, tmp_path: Path, how: str
) -> None:
    stage = ready_for(how, cloned_database_url, tmp_path)
    other = create_engine(cloned_database_url)
    waited: list[bool] = []
    threads: list[threading.Thread] = []

    def begin_a_change() -> None:
        link = other.connect()
        link.execute(text(CHANGES[how]))  # not committed yet

        def end() -> None:
            waited.append(_waits(other))
            link.commit()
            link.close()

        threads.append(threading.Thread(target=end))
        threads[-1].start()

    stage.native.before_write = begin_a_change
    said = first(stage)
    threads[0].join()
    other.dispose()
    assert waited == [True] and said.outcome == "refused"
    assert rows(stage, "meeting_prep_versions") == 0
    refused_at_the_write(stage, "register_changed")


def _waits(engine: Any, seconds: float = 8) -> bool:  # noqa: ANN401
    """Whether some session comes to wait for a lock."""
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        with engine.connect() as link:
            if link.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                    " AND datname = current_database()"
                )
            ):
                return True
        time.sleep(0.02)
    return False


def test_f1c_a_change_that_begins_during_the_write_waits_for_its_end(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = service(cloned_database_url, tmp_path)
    other = create_engine(cloned_database_url)
    submit, threads, waited = PrepRuns.submit, [], []

    def change() -> None:
        with other.begin() as link:
            link.execute(text(CHANGES["item"]))

    def slowly(*given: Any, **more: Any) -> Any:  # noqa: ANN401
        threads.append(threading.Thread(target=change))
        threads[-1].start()
        waited.append(_waits(other))
        return submit(*given, **more)

    monkeypatch.setattr(PrepRuns, "submit", slowly)
    said = first(stage)
    threads[0].join()
    other.dispose()
    assert waited == [True] and said.outcome == "verified"
    # What was committed is the version that was true then, and it is no longer the current one.
    now = SqlOpenItemRegister(stage.comp.engine, PRINCIPAL).read(PROJECT)
    with stage.comp.engine.connect() as link:
        committed = link.scalar(
            text("SELECT committed_register_version FROM knowledge.prep_write_receipts")
        )
    assert said.open_items.record_key.endswith(committed) and committed != now.version


def another_writer(stage: Service, words: str = "Another prep") -> None:
    """`meetings.update`, as any client of My PA uses it."""
    meeting = stage.first.meeting_id
    with ingest_unit_of_work(stage.comp.engine)() as unit:
        view = unit.meetings.read_meeting(PRINCIPAL, meeting)
        assert view is not None
        MeetingApplication().update_meeting(
            unit, PRINCIPAL, MeetingUpdateRequest(meeting_id=meeting, prep_markdown=words),
            view.version, f"other-{words}", datetime.now(UTC),
        )  # fmt: skip


def test_f3_another_writers_prep_after_the_last_look_stays_and_ours_is_refused(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    stage.native.before_write = lambda: another_writer(stage)
    said = first(stage)
    assert said.outcome == "refused"
    with stage.comp.engine.connect() as link:
        kept = link.scalars(
            text("SELECT content_markdown FROM knowledge.meeting_prep_versions")
        ).all()
    assert kept == ["Another prep"]
    refused_at_the_write(stage, "meeting_changed")


def test_f3b_of_two_writers_at_one_time_exactly_one_writes_on_this_head(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = service(cloned_database_url, tmp_path)
    submit, threads, ends, waited = PrepRuns.submit, [], [], []

    def other() -> None:
        try:
            another_writer(stage)
            ends.append("written")
        except Exception as error:
            ends.append(type(error).__name__)

    def slowly(*given: Any, **more: Any) -> Any:  # noqa: ANN401
        threads.append(threading.Thread(target=other))
        threads[-1].start()
        waited.append(_waits(stage.comp.engine))
        return submit(*given, **more)

    monkeypatch.setattr(PrepRuns, "submit", slowly)
    said = first(stage)
    threads[0].join()
    assert waited == [True] and said.outcome == "verified"
    assert ends == ["MeetingStaleVersionError"] and rows(stage, "meeting_prep_versions") == 1


#: As the ledger itself changes a row: the version in the row and in its body are one.
JOB = (
    "UPDATE knowledge.prep_dispatch_jobs SET row_version = row_version + 1,"
    " body = body || jsonb_build_object('row_version', row_version + 1) || "
)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (JOB + "'{\"lease_until\": \"2026-01-01T00:00:00+00:00\"}'", "lease_over"),
        (JOB + "'{\"claim_token\": \"of-another-worker\"}'", "not_this_claim"),
        (JOB + "'{\"attempt\": 9}'", "not_this_claim"),
        (JOB + "'{\"state\": \"uncertain\"}'", "not_this_claim"),
        ("UPDATE knowledge.meetings SET start_at = start_at + interval '1 hour', end_at = end_at"
         " + interval '1 hour', version = version + 1", "meeting_changed"),
        ("UPDATE knowledge.meetings SET status = 'cancelled', cancelled_at = now(),"
         " version = version + 1",
         "meeting_not_planned"),
    ],
    ids=["lease", "token", "attempt", "state", "moved", "cancelled"],
)  # fmt: skip
def test_f4_f5_a_claim_or_meeting_that_is_not_the_one_any_more_writes_nothing(
    cloned_database_url: str, tmp_path: Path, change: str, why: str
) -> None:
    stage = service(cloned_database_url, tmp_path)
    seen: list[str] = []
    submit = type(stage.native).submit_job

    def after(self: Any, job: Any, head: int) -> None:  # noqa: ANN401
        with stage.comp.engine.begin() as link:
            link.execute(text(change))
        try:
            submit(self, job, head)
        except SubmitRefusedError as error:
            seen.append(error.reason)
            raise

    stage.native.submit_job = after.__get__(stage.native)  # type: ignore[method-assign]
    said = first(stage)
    assert seen == [why] and said.outcome != "verified"
    for table in ("meeting_prep_versions", "prep_runs", "prep_write_receipts"):
        assert rows(stage, table) == 0


def test_f6_the_same_order_twice_is_one_prep_and_one_receipt(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    submit = type(stage.native).submit_job

    def twice(self: Any, job: Any, head: int) -> None:  # noqa: ANN401
        submit(self, job, head)
        submit(self, job, head)

    stage.native.submit_job = twice.__get__(stage.native)  # type: ignore[method-assign]
    assert first(stage).outcome == "verified"
    for table in ("meeting_prep_versions", "prep_runs", "prep_write_receipts"):
        assert rows(stage, table) == 1


def test_f8_a_write_that_fails_on_its_way_leaves_no_part_of_itself(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = service(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        link.execute(
            text("ALTER TABLE knowledge.prep_write_receipts ADD CONSTRAINT none CHECK (false)")
        )
    said = first(stage)
    assert said.outcome == "refused"
    refused_at_the_write(stage, "write_failed_IntegrityError")
    assert rows(stage, "meeting_prep_versions") == 0
    assert rows(stage, "meeting_history") == 0


def test_nobody_who_writes_a_prep_goes_past_the_lock_of_its_meeting() -> None:
    """The one lock that every writer of a prep has in common, installed ones too."""
    root = Path(__file__).parents[2] / "src" / "my_pa"
    writers = {}
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                calls = [
                    n.func.attr
                    for n in ast.walk(node)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                ]
                if "insert_prep_version" in calls:
                    writers[node.name] = "lock_meeting_for_update" in calls
    # A new Meeting has no row yet that anybody could hold.
    assert writers == {"create_meeting": False, "update_meeting": True}

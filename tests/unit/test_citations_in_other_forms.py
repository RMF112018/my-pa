"""The citation table where a text does not hold a clean `[id | words]` (2026-12-31).

Tags in a table, of several records or without words, ids alone, citations written as plain
sentences on page 1, emails named in other words, and the prep that My PA writes itself. The
records are invented.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.citations import (
    CitationEnforcement,
    cite_payload,
    own_record_ids,
)
from my_pa.contracts.v1.errors import BareRecordId
from my_pa.domain.common.citation import (
    cite,
    find_bare_ids,
    find_old_tags,
    human_readable,
    invitation_citation,
    misworded_email,
    shown_text,
    tag_ids,
    unescape_field,
    with_current_words,
    with_place,
    without_plain_citations,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.notebook import parse_prep, readable_source_tags
from my_pa.domain.meeting.notebook_enriched import parse_brief
from my_pa.domain.meeting.prep import (
    EvidenceKind,
    EvidenceRef,
    PrepItemInput,
    PrepItemKind,
    PrepRunRequest,
    document_citation_key,
    render_prep_markdown,
)
from my_pa.domain.project_documents.citation import document_citation_tag
from tests.conftest import Scene
from tests.meeting_notebook_fixtures import notebook_pdf
from tests.unit.test_meeting_notebook_codes import _reasons
from tests.unit.test_meeting_notebook_delivery import FakeUnit, World, _meeting
from tests.unit.test_notebook_admission import SUMMARY, topics
from tests.unit.test_notebooks_from_before_citations import FACTS, _said
from tests.unit.test_record_citations_enforcement import CLIENT_A, _ok, _publish, _with

MAIL: Final = f"cmsg_{'a1' * 16}"
OTHER: Final = f"cmsg_{'b2' * 16}"
TASK: Final = f"tsk_{'c3' * 16}"
WHEN: Final = datetime(2026, 12, 30, 14, 14, tzinfo=UTC)
SAID: Final = "Email from Alice Smith at 9:14 AM on 12/30/2026 with subject Crane"
NOTES = "Notes from the meeting OAC at 9:30 AM on 02/08/2027"
OLD: Final = "email_Crane_Alice Smith_12/30/26_09:14"


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (f"| x | [{MAIL} \\| {OLD}] |", f"| x | [{SAID}] |"),
        (f"| x | [{MAIL} \\| {SAID}] |", f"| x | [{SAID}] |"),
        (f"[{MAIL}, {OTHER} | {OLD}]", f"[{SAID}]"),
        (f"[{MAIL}; {OTHER} | {SAID}]", f"[{SAID}]"),
        (f"[{MAIL}, {OLD}]", f"[{SAID}]"),
        (f"[ {MAIL} | {OLD}]", f"[{SAID}]"),
        (f"[{MAIL} | {SAID}, see {TASK}]", f"[{SAID}, see]"),
        # Its words can be read in two ways: they stay, without the signs of a code.
        (f"[{MAIL} | email_RFI_log_Alice_12/30/26_09:14]", "[Email RFI log Alice 12/30/26 09:14]"),
        (f"[{MAIL} | email_{OTHER}]", "[Email (record not available)]"),
        (f"[{TASK} | task_Send_log]", "[Task Send_log]"),
        (f"[ent_{'d4' * 16} | entity_Alice Smith_person]", "[Person Alice Smith]"),
        (f"[{MAIL}]", "[Email (record not available)]"),
        (f"See {TASK}.", "See Task (record not available)."),
        (f"[the mail](https://h.test/m/{MAIL})", "the mail"),
        (f"[[{MAIL} | {SAID}]](https://h.test/m/{MAIL})", f"[[{SAID}]]"),
        (f"at https://h.test/m/{MAIL} now", "at (a page of My PA) now"),
        ("[drive/a.pdf \\| File a.pdf]", "[File a.pdf]"),
        ("[file: https://h.test/a.pdf | external_reference | page:4]",
         "[File a.pdf, external reference, page 4]"),
        ("[plain](https://h.test/a) per_week [x]", "[plain](https://h.test/a) per_week [x]"),
    ],
)  # fmt: skip
def test_no_form_of_a_tag_leaves_an_id_to_read(stored: str, shown: str) -> None:
    assert shown_text(stored) == shown
    assert find_bare_ids(shown) == ()


def test_the_record_gives_its_words_to_every_form() -> None:
    known: dict[str, str | None] = {MAIL: "Email A", OTHER: "Email B", TASK: "Task T"}
    text = f"| [{MAIL} \\| {OLD}] | [{MAIL}, {OTHER} | {OLD}] |\n[{TASK}] and {TASK}"
    assert find_old_tags(text) == (MAIL, OTHER)
    renewed = with_current_words(text, known)
    assert (
        tag_ids(renewed.split("|")[2]) == () and f"[{MAIL}, {OTHER} | Email A; Email B]" in renewed
    )
    assert shown_text(renewed, known) == "| [Email A] | [Email A; Email B] |\n[Task T] and Task T"
    # Of one of them nothing is known: the tag keeps the words it has.
    assert with_current_words(f"[{MAIL}, {OTHER} | {OLD}]", {MAIL: "Email A"}).endswith(f"{OLD}]")


def test_a_general_report_has_a_text_to_read_beside_its_sealed_content() -> None:
    body = f"Late: [{MAIL} | {OLD}], {TASK}."
    payload: dict[str, Any] = {"report_id": f"grpt_{'e5' * 16}", "content": {"body": body}}
    assert set(own_record_ids(payload)) == {payload["report_id"], MAIL, TASK}
    said = cite_payload(payload, {MAIL: SAID, TASK: "Task T"})
    assert said["content"] == {"body": body}
    assert said["body_for_reading"] == f"Late: [{SAID}], Task T."


def test_a_name_never_shows_an_id_or_an_invisible_sign() -> None:
    def said(subject: str) -> str:
        values = {"sender": "Al", "subject": subject, "received_at": WHEN}
        whole = human_readable(IdKind.COMMUNICATION_MESSAGE, values)
        assert find_bare_ids(cite(MAIL, whole)) == ()
        return whole.removeprefix("Email from Al at 9:14 AM on 12/30/2026 ")

    assert said(f"FW: {OTHER} late") == "with subject FW: late"
    assert said(f"FW [{OTHER} | Crane]") == "with subject FW Crane"
    assert said(OTHER) == said("\u200b") == "without a subject"
    assert said("\u202egnp.exe") == "with subject gnp.exe"


def test_a_tag_full_of_escapes_fits_the_refusal_that_lists_it() -> None:
    human = human_readable(IdKind.TASK, {"title": "[" * 300})
    tag = cite(TASK, human)
    assert len(tag) <= 512 and tag.startswith(f"[{TASK} | Task ") and tag.endswith("…]")
    assert BareRecordId(record_id=TASK, citation_tag=tag).citation_tag == tag
    assert unescape_field(cite(TASK, "Task [a]")) == f"[{TASK} | Task [a]]"


def test_a_heading_in_the_words_of_the_table_stays() -> None:
    """A section that is named like a citation lost its name, and a day its report."""
    text = f"## {NOTES}\n\n- Pour\n\n### {SAID}\nDetail: {NOTES}"
    assert without_plain_citations(text) == text
    (section,) = parse_prep(f"## {NOTES}\n\n- Pour\n")
    assert (section.title, [item.text for item in section.items]) == (NOTES, ["Pour"])


@pytest.mark.parametrize(
    ("line", "left"),
    [
        (f"Pour on 12/07. {SAID}", "Pour on 12/07."),
        (f"Pour (on 12/07) {SAID}", "Pour (on 12/07)"),
        (f"Pour - {SAID}", "Pour"),
        (f"Pour. {SAID}. {NOTES}", "Pour."),
        (f"Pour (Sources: {SAID}; {NOTES})", "Pour"),
        # No sign of the citation stays behind, and none of the text goes with it.
        (f"Pour. **Source:** {SAID}", "Pour."),
        (f"Pour. **Source**: {SAID}", "Pour."),
        (f"Pour. *Source: {SAID}*", "Pour."),
        (f"Pour. *{NOTES}*", "Pour."),
        (f"Pour. __{SAID}__", "Pour."),
        (f"Pour *({SAID})* today", "Pour today"),
        (f"**Pour. {SAID}**", "**Pour.**"),
        (f"Pour on 12/07. Source: {SAID}", "Pour on 12/07."),
        (f"Pour on 12/07 ({SAID})", "Pour on 12/07"),
        (f"Pour on 12/07 [{SAID}] and more", "Pour on 12/07 and more"),
        (f"Pour; {SAID}; {NOTES}.", "Pour"),
        (f"Pour. Source: {SAID}. Crew is late", "Pour. Crew is late"),
        (f"Pour (Source: {SAID}; {NOTES})", "Pour"),
        (f"Pour. {SAID.replace('Crane', 'RE: Crane')}", "Pour."),
        # A subject has no end sign: what comes behind may be the text, and it stays.
        *(
            (one, one)
            for one in (
                f"Pour; {SAID}. Crew is late",
                # What the item is about, not where it is from.
                f"Answer {SAID}",
                f"Answer: {SAID}",
                f"Alice sent {SAID} today",
                "Review Prep for the meeting OAC at 9:30 AM on 12/30/2026",
                # Each of these signs may begin the text, also in the first of two subjects.
                f"Gate. {SAID}: moved",
                f"Gate. {SAID}; moved",
                f"Gate. {SAID}, moved; {NOTES}",
                f"Gate ({SAID}] moved",
                f"{SAID}: Alice wants the crane moved to Friday",
                f"Gate. {SAID}, Alice wants the crane moved",
                f"Gate. Source: {SAID} - moved to Friday",
                f"{NOTES} say the pour moves",
                f"Gate. Source: {NOTES} say the pour moves",
                f"{NOTES}",
                f"{SAID}",
            )
        ),
        ("Pour. Email from Al sent at 9:14 AM on 12/30/2026 without a subject", "Pour."),
        ("Pour. Email from Al dated 12/30/2026 with subject X", "Pour."),
        ("Pour. Notes from the meeting OAC at 9:30 AM on 12/30/2026", "Pour."),
        ("Pour. Handwritten notes in the notebook OAC of 12/30/2026", "Pour."),
        # Part of the sentence, or not of the table's form: nothing is taken away.
        (f"Ask about the {SAID}", f"Ask about the {SAID}"),
        ("Email from Alice is late", "Email from Alice is late"),
        ("Task Send the RFI log", "Task Send the RFI log"),
        ("Notes from the meeting are late", "Notes from the meeting are late"),
    ],
)
def test_page_one_drops_a_citation_that_was_written_as_a_sentence(line: str, left: str) -> None:
    assert without_plain_citations(line) == left
    (section,) = parse_prep(f"## Decisions\n\n- {line}\n")
    assert [item.text for item in section.items] == [left]
    # The detail pages keep it.
    (section,) = parse_prep(f"## Decisions\n\n- {line}\n", citations=True)
    assert [item.text for item in section.items] == [line]


@pytest.mark.parametrize(
    ("source", "wrong"),
    [
        (OLD, True),
        ("Mail from Alice on Dec 30", True),
        ("Outlook message from Alice", True),
        ("Alice Smith, email, 12/30/2026", True),
        ("Emails with Bob", True),
        ("Email: from Bob", True),
        ("Email Alice Smith 12/30/2026", True),
        ("Email", True),
        ("Email from Alice about log.pdf", True),
        ("Email log.pdf, page 3", False),
        ("File Email log.pdf, page 4", False),
        ("Email log 12/30/26.pdf, page 4", False),
        ("Email-tracking policy, section 2", False),
        ("Email (record not available)", False),
        ("Mail room plan, sheet A1", False),
        (SAID, False),
    ],
)
def test_an_email_is_refused_in_other_words_and_a_file_is_not(source: str, wrong: bool) -> None:
    assert misworded_email(source) is wrong


def test_the_address_in_a_file_tag_cannot_end_the_tag() -> None:
    tag = document_citation_tag(
        web_url="https://h.test/a/R]|x.pdf", drive_id="d1", item_id="i1", name="R.pdf"
    )
    assert tag == r"[file: https://h.test/a/R\]\|x.pdf | File R.pdf]"


def test_the_prep_that_my_pa_writes_has_no_code_address_or_query() -> None:
    document = EvidenceRef(
        kind=EvidenceKind.PROJECT_DOCUMENT, project_id=f"prj_{'a' * 32}", drive_id="d1",
        drive_item_id="i1", source_etag="e", locator="page:4",
    )  # fmt: skip
    evidence = (
        EvidenceRef(kind=EvidenceKind.COMMUNICATION_MESSAGE, record_id=MAIL),
        EvidenceRef(kind=EvidenceKind.COMMUNICATION_MESSAGE, record_id=OTHER),
        document,
        EvidenceRef(
            kind=EvidenceKind.SHAREPOINT, url="https://h.test/s/Plan [2]|b.docx", title="Plan_a",
            last_modified=WHEN, query_id="pq_1",
        ),
    )  # fmt: skip
    item = PrepItemInput(
        title="Crane", kind=next(kind for kind in PrepItemKind if "_" in kind.value),
        expected_discussion=True, rationale="Why", evidence=evidence,
    )  # fmt: skip
    version = document.document_version()
    assert version is not None
    file = document_citation_tag(
        web_url="https://h.test/a/R.pdf", drive_id="d1", item_id="i1", name="R.pdf",
        label="external_reference",
    )  # fmt: skip
    stored = render_prep_markdown(
        PrepRunRequest(
            meeting_id=f"mtg_{'a' * 32}", plan_id=None, plan_version=None, items=(item,)
        ),
        citations={MAIL: cite(MAIL, SAID), document_citation_key(version): file},
    )
    assert f"  - [{MAIL} | {SAID}]\n  - An email\n" in stored
    shown = readable_source_tags(stored)
    assert "  - [File R.pdf (external reference), page 4]\n" in shown
    assert "  - [File Plan_a, last changed at 9:14 AM on 12/30/2026]\n" in shown
    for code in (MAIL, "https:", "communication_message", "pq_1", "prep_render", "2026-12-30T"):
        assert code not in shown
    assert item.kind.value not in shown and item.kind.value.replace("_", " ") in shown
    assert with_place("[a/b | File R.pdf]", "sheet:A[1]") == "[a/b | File R.pdf, sheet A\\[1\\]]"


# ---- the lookup when a notebook is drawn ---------------------------------------------


class _Records:
    """The owner's records as they are now; it notes who asks for what."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, IdKind, tuple[str, ...]]] = []

    def values(
        self, principal_id: str, kind: IdKind, record_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, object]]:
        self.asked.append((principal_id, kind, tuple(record_ids)))
        return {
            one: {"sender": "Alice Today", "subject": "Crane plan", "received_at": WHEN}
            for one in record_ids
        }


@pytest.mark.parametrize("name", sorted(FACTS))
def test_a_notebook_asks_the_records_how_an_old_tag_is_said_now(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = _Records()
    monkeypatch.setattr(FakeUnit, "citations", records, raising=False)
    world = World(tmp_path)
    world.pdf = notebook_pdf()  # type: ignore[assignment]
    meeting = replace(
        _meeting(prep=FACTS[name]["prep"]), prep_brief_sha256=FACTS[name]["brief_sha256"]
    )
    world.add(meeting)
    assert world.run() == {"delivered": 1}
    ((_, _, pdf),) = world.uploader.puts
    assert "Email from Alice Today at 9:14 AM on 12/30/2026 with subject Crane plan" in _said(pdf)
    assert records.asked and {kind for _, kind, _ in records.asked} == {
        IdKind.COMMUNICATION_MESSAGE
    }
    assert len({principal for principal, _, _ in records.asked}) == 1


def test_a_brief_with_old_tags_that_is_not_the_one_sent_is_held(tmp_path: Path) -> None:
    """The digest is proved on the words that were sent, before any of them is said anew."""
    world = World(tmp_path)
    world.pdf = notebook_pdf()  # type: ignore[assignment]
    facts = FACTS["coded"]
    meeting = replace(_meeting(prep=facts["prep"]), prep_brief_sha256="0" * 64)
    world.add(meeting)
    world.run()
    assert world.uploader.puts == []
    assert _reasons(world, "layout_held") == ["brief_is_not_the_one_sent"]


def test_an_old_tag_alone_is_a_warning_and_never_a_refusal(scene: Scene, tmp_path: Path) -> None:
    rig = _with(scene, tmp_path, CitationEnforcement.REFUSE)
    body = {"format": "text", "body": f"See [{MAIL} | {OLD}]."}
    warning = _ok(_publish(rig, body, "old-1", CLIENT_A))["citation_warning"]
    assert warning["code"] == "old_citation_words" and warning["bare_record_ids"] == []


def test_a_plain_citation_on_page_one_does_not_hold_the_layout_codes_back() -> None:
    plain = topics(5).replace(SUMMARY, f"{SUMMARY} {SAID}", 1)
    assert SAID in plain
    assert parse_brief(plain).topics == parse_brief(topics(5)).topics


@pytest.mark.parametrize(
    "text",
    [
        " " * 40_000,
        f"[{MAIL}, " * 60,
        "[" + f"{MAIL}, " * 60,
        "[a](b" * 2_000,
        "Email from " * 2_000,
        f"{SAID}; " * 600,
        f"Source: {SAID}, " * 600,
        f"({NOTES}" * 600,
    ],
    ids=["blanks", "openings", "ids", "links", "words", "mails", "sources", "brackets"],
)
def test_a_long_text_costs_little(text: str) -> None:
    """Processor time, so that a busy computer does not count."""
    began = time.process_time()
    for one in (shown_text, without_plain_citations, find_old_tags, readable_source_tags):
        one(text + MAIL)
    assert time.process_time() - began < 5


def test_the_web_pages_know_every_kind_of_record() -> None:
    """Their list of the kinds is a copy: any other word with a long number is no id."""
    page = Path(__file__).resolve().parents[2] / "web/src/lib/content/source-tags.ts"
    listed = re.search(r"const KINDS =\n(.*?);", page.read_text(encoding="utf-8"), re.DOTALL)
    assert listed is not None
    kinds = "".join(re.findall(r'"([^"]*)"', listed[1])).split("|")
    assert kinds == sorted(kind.value for kind in IdKind)


def test_an_invitation_is_named_like_every_other_source() -> None:
    values = {"title": "OAC [x]", "start_at": WHEN}
    said = invitation_citation(values)
    assert said == human_readable(IdKind.MEETING, values).replace("Notes from", "Invitation to", 1)
    assert said == "Invitation to the meeting OAC [x] at 9:14 AM on 12/30/2026"
    assert without_plain_citations(f"Bring the log. ({said.replace(' [x]', '')})") == (
        "Bring the log."
    )
    assert invitation_citation({}) == "Invitation to the meeting without a title at an unknown time"


_MAIL: Final = "Email from Ada Moss at 5:04 AM on 12/26/2026 with subject Gate"


@pytest.mark.parametrize(
    ("line", "left"),
    [
        ("- It opens (File Gate (old) log.pdf, page 1).", "- It opens."),
        (f"- It opens (File a.pdf, page 1; {_MAIL} (x)).", "- It opens."),
        (f"- It opens (File a.pdf, page 1; {_MAIL.replace('Gate', 'Re: gate (x)')}).",
         "- It opens."),
        ("- It opens. (Rests on File a.pdf.)", "- It opens."),
        ("- It opens. (Rests on the project's list of open items. Not all of this is confirmed.)",
         "- It opens. Not all of this is confirmed."),
        ("- It opens [File a.pdf]", "- It opens"),
        ("- It opens (source: File a.pdf)", "- It opens"),
        ("- It opens. (Rests on File Letter to Ada.pdf.)", "- It opens."),
        ("- It opens. Source: File a.pdf, page 2.", "- It opens."),
        ("- It opens (File a.pdf, pages 1 to 3).", "- It opens."),
        ("- It opens (File a.pdf, page 1). It is old.", "- It opens. It is old."),
        ("| Order (File a.pdf) | Ada |", "| Order | Ada |"),
        ("- It opens (File Gate log, page 4).", "- It opens."),
        ("- It opens (File plan.dwg, sheet A-101).", "- It opens."),
        ("- It opens (File mail.zip, file 2, page 4).", "- It opens."),
    ],
)  # fmt: skip
def test_page_one_drops_what_holds_only_sources(line: str, left: str) -> None:
    """The owner, 2027-01-01: no sources on page 1, only where their details are."""
    assert without_plain_citations(line) == left


@pytest.mark.parametrize(
    "line",
    [
        "- Ask for the permit (File it online at city.gov).",
        "- Answer (File the answer by 5 p.m).",
        "- Keep it (File the log v2.1).",
        "- Hurry (File no later than 12.30).",
        "- It opens (File a.pdf, unconfirmed yet).",
        "- It opens (File a.pdf, superseded 12/30/2026).",
        "- It opens (File a.pdf. It was withdrawn).",
        f"- It opens ({_MAIL}. Not confirmed by Evan).",
        f"- It opens ({_MAIL}, not confirmed).",
        f"- It opens ({_MAIL} but Ada withdrew it later).",
        f"- It opens ({_MAIL}. Evan says no).",
        f"- It opens ({_MAIL}; only if the permit comes).",
        f"- It opens ({_MAIL}, only if the permit comes).",
        f"- It opens ({_MAIL}, if Ada agrees).",
        f"- It opens ({_MAIL}; the permit is late).",
        f"- It opens ({_MAIL} unless it rains).",
        f"- It opens ({_MAIL} only if it rains).",
        f"- It opens [{_MAIL}, until Friday].",
        f"- It opens ({_MAIL}, to be confirmed).",
        f"- It opens ({_MAIL}, this cannot be confirmed).",
        "- Then (File RFI 12 in log.xlsx).",
        "- Then (File RFI 12 with the city, part 2).",
        "- See the plan (File it under gates).",
        "- See the plan (File it under gates.pdf).",
        "- See the plan (File the log, page 4).",
        "(File a.pdf)",
        "- (File a.pdf).",
        "- They go (Ada; Evan).",
        "- They go (Ada; File a.pdf).",
        "## It opens (File a.pdf)",
        "Detail: It opens (File a.pdf)",
    ],
)
def test_what_is_not_surely_a_source_stays(line: str) -> None:
    """A source too much on page 1 is better than a statement or a mark lost."""
    assert without_plain_citations(line) == line

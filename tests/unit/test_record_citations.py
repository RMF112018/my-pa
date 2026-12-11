"""WP-CITE: the citation core's goldens, the length rule, and the bare-id detector.

Golden strings for every format, escaping, America/New_York conversion across
both daylight-saving boundaries, truncation at a field boundary, every `IdKind`
classified as citable or internal-only, and `find_bare_ids`. Pure: no database.
Every identifier and value is synthetic.
"""

from __future__ import annotations

import base64
import collections.abc
import dataclasses
import gzip
import json
import types
import typing
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, Final

import pytest

from my_pa.application.citations import (
    ASSEMBLED_SUBMISSIONS,
    CITED_READS,
    CONTENT_SUBMISSIONS,
    KIND_READS,
    OWN_ID_KEYS,
    SEALED_KEYS,
    SERVER_BUILT_FIELD_NAMES,
    admitted_kinds,
    bare_ids_in,
    cite_payload,
    cite_records_payload,
    enforcement_payload,
    is_machine_format,
    own_record_ids,
    resolve_citations,
    submitted_texts,
)
from my_pa.application.commands import (
    CiteRecords,
    Command,
    CreateManagedDocument,
    PublishGeneralReport,
    UpdateMeeting,
    WriteFileText,
)
from my_pa.application.errors import BareRecordIdError, InvalidRequestError, problem_detail
from my_pa.contracts.ports import CitationLookupRepository
from my_pa.contracts.v1.errors import (
    BARE_RECORD_ID_DETAIL,
    MAX_BARE_RECORD_IDS,
    BareRecordId,
    ErrorCode,
    ProblemDetail,
    retry_guidance_for,
)
from my_pa.domain.common.citation import (
    BARE_ID,
    CITATION_FORMATS,
    ELLIPSIS,
    INTERNAL_ONLY,
    MAX_HUMAN_CHARS,
    citation,
    eastern_date,
    eastern_time,
    escape_field,
    file_citation,
    find_bare_ids,
    human_readable,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.intelligence.source_manifest import structured_content_sha256
from my_pa.domain.meeting.notebook_writes import (
    clean_summary,
    summary_items,
    transcription_items,
)
from my_pa.infrastructure.persistence.citations import LOADERS

HEX: Final = "0123456789abcdef" * 2


def _id(kind: IdKind, digit: str = "a") -> str:
    return f"{kind.value}_{digit * 32}"


SENT: Final = datetime(2026, 7, 14, 13, 5, tzinfo=UTC)  # 09:05 EDT

#: One golden per format: the values the resolver supplies and the exact output.
GOLDENS: Final[dict[IdKind, tuple[dict[str, Any], str]]] = {
    IdKind.COMMUNICATION_MESSAGE: (
        {"subject": "Weekly look-ahead", "sender": "Example Builders", "sent_at": SENT},
        "email_Weekly look-ahead_Example Builders_07/14/26_09:05",
    ),
    IdKind.MEETING: (
        {"title": "OAC meeting", "start_at": SENT},
        "notes_OAC meeting_07/14/26_09:05",
    ),
    IdKind.MEETING_TRANSCRIPT: (
        {"title": "OAC meeting", "start_at": SENT},
        "transcript_OAC meeting_07/14/26_09:05",
    ),
    IdKind.TASK: ({"title": "Send the RFI log"}, "task_Send the RFI log"),
    IdKind.INGEST_SNAPSHOT: (
        {"project_number": "SYN-001", "report_name": "rfi-log", "published_on": date(2026, 7, 1)},
        "pul_SYN-001_rfi-log_07/01/26",
    ),
    IdKind.ENTITY: (
        {"display_name": "Ana Example", "entity_type": "person"},
        "entity_Ana Example_person",
    ),
    IdKind.PROJECT: (
        {"project_number": "SYN-001", "name": "Riverside Phase 2"},
        "project_SYN-001_Riverside Phase 2",
    ),
    IdKind.PROJECT_CONSTRAINT: (
        {"project_number": "SYN-001", "title": "Steel shop drawings"},
        "constraint_SYN-001_Steel shop drawings",
    ),
    IdKind.COMMITMENT: ({"title": "Return the submittal"}, "commitment_Return the submittal"),
    IdKind.KNOWLEDGE_ASSERTION: (
        {"statement": "x" * 100},
        "knowledge_" + "x" * 80,
    ),
    IdKind.REPORT: (
        {"title": "Weekly report", "report_date": date(2026, 7, 10)},
        "report_Weekly report_07/10/26",
    ),
    IdKind.INTELLIGENCE_ARTIFACT: (
        {"title": "Daily brief", "cycle_date": date(2026, 7, 10)},
        "report_Daily brief_07/10/26",
    ),
    IdKind.MEETING_SERIES: ({"title": "Weekly OAC"}, "mtg_series_Weekly OAC"),
    IdKind.MEETING_PREP_VERSION: (
        {"title": "OAC meeting", "start_at": SENT},
        "prep_OAC meeting_07/14/26_09:05",
    ),
    IdKind.SCHEDULE_ACTIVITY: (
        {"project_number": "SYN-001", "activity_code": "A1010", "activity_name": "Pour slab"},
        "sch_act_SYN-001_A1010_Pour slab",
    ),
    IdKind.SCHEDULE_PUBLICATION: (
        {"project_number": "SYN-001", "data_date": date(2026, 7, 1)},
        "sch_pub_SYN-001_07/01/26",
    ),
    IdKind.CONSTRAINT_SIGNAL: (
        {"title": "Steel shop drawings", "signal_date": SENT},
        "sig_constraint_Steel shop drawings_07/14/26",
    ),
    IdKind.STANDUP_SIGNAL: (
        {"standup_date": date(2026, 7, 14), "item_label": "Crane permit"},
        "sig_standup_07/14/26_Crane permit",
    ),
    IdKind.CAPTURE: (
        {"title": "y" * 70, "captured_on": SENT},
        "capture_" + "y" * 60 + "_07/14/26",
    ),
    IdKind.CONVERSATION: (
        {"title": "Site walk", "date": SENT},
        "conversation_Site walk_07/14/26",
    ),
    IdKind.TIMELINE_ITEM: ({"title": "Met on site", "date": SENT}, "timeline_Met on site_07/14/26"),
    IdKind.NOTEBOOK_READ: (
        {"notebook_name": "20260714-0905-OAC", "meeting_date": SENT},
        "notebook_20260714-0905-OAC_07/14/26",
    ),
    IdKind.PERSON: (
        {"display_name": "Ana Example", "entity_type": "person"},
        "entity_Ana Example_person",
    ),
    IdKind.ORGANIZATION: (
        {"display_name": "Example Builders", "entity_type": "organization"},
        "entity_Example Builders_organization",
    ),
    IdKind.MANAGED_DOCUMENT: ({"title": "Scope letter"}, "document_Scope letter"),
    IdKind.SITUATION: ({"title": "Crane delay"}, "situation_Crane delay"),
    IdKind.RELATIONSHIP_MEMORY: ({"title": "Prefers mail"}, "memory_Prefers mail"),
    IdKind.STANDUP_LIST_SNAPSHOT: (
        {"title": "TBR list", "as_of": date(2026, 7, 14)},
        "standup_list_TBR list_07/14/26",
    ),
}


def test_every_format_has_a_golden() -> None:
    assert set(GOLDENS) == set(CITATION_FORMATS)


@pytest.mark.parametrize("kind", sorted(GOLDENS, key=lambda k: k.value))
def test_each_format_renders_its_golden(kind: IdKind) -> None:
    values, expected = GOLDENS[kind]
    assert human_readable(kind, values) == expected
    record_id = _id(kind)
    assert citation(kind, record_id, values) == f"[{record_id} | {expected}]"
    # A citation is never itself a bare id.
    assert find_bare_ids(citation(kind, record_id, values)) == ()


def test_every_id_kind_is_citable_or_internal_only() -> None:
    citable = set(CITATION_FORMATS)
    assert citable | INTERNAL_ONLY == set(IdKind)
    assert not citable & INTERNAL_ONLY
    # Machinery is internal-only: receipts, versions, runs, audit, principals.
    for kind in (IdKind.AUDIT, IdKind.PRINCIPAL, IdKind.RECEIPT, IdKind.PREP_RUN, IdKind.VERSION):
        assert kind in INTERNAL_ONLY


def test_every_citable_kind_has_a_governing_read_and_tables_agree() -> None:
    # Corrective cycle 1 (L2): no capability serves `per_`/`org_` names yet, so
    # neither has a governing read nor a lookup -- both are always unavailable.
    unserved = {IdKind.PERSON, IdKind.ORGANIZATION}
    assert set(KIND_READS) == set(CITATION_FORMATS) - unserved
    assert not set(LOADERS) & unserved
    assert set(LOADERS) <= set(CITATION_FORMATS)
    # The kinds with no lookup are named, not silently missing: two have no
    # stored title, and a relationship memory stays behind its own plane's
    # visibility rules (RM-API-AC-002), so it is never cited from here.
    assert set(CITATION_FORMATS) - set(LOADERS) == {
        IdKind.CONVERSATION,
        IdKind.TIMELINE_ITEM,
        IdKind.RELATIONSHIP_MEMORY,
        *unserved,
    }
    assert {kind for _, kind in OWN_ID_KEYS} <= set(CITATION_FORMATS)


def test_escaping_is_reversible_and_one_line() -> None:
    assert escape_field("a|b") == "a\\|b"
    assert escape_field("[x]") == "\\[x\\]"
    assert escape_field("c:\\d") == "c:\\\\d"
    assert escape_field("one\ntwo\tthree\r") == "one two three "
    assert (
        human_readable(IdKind.TASK, {"title": "Fix [A|B] \\ now\nplease"})
        == "task_Fix \\[A\\|B\\] \\\\ now please"
    )
    # `_` is a separator, never escaped inside a value; `-` is never a separator.
    assert human_readable(IdKind.TASK, {"title": "a_b-c"}) == "task_a_b-c"


def test_a_missing_value_is_named_unknown() -> None:
    assert human_readable(IdKind.PROJECT, {"name": "Riverside"}) == "project_unknown_Riverside"
    assert human_readable(IdKind.MEETING, {"title": "OAC"}) == "notes_OAC_unknown_unknown"


@pytest.mark.parametrize(
    ("instant", "day", "clock"),
    [
        # Spring forward, 2026-03-08: 06:59Z is 01:59 EST, 07:00Z is 03:00 EDT.
        (datetime(2026, 3, 8, 6, 59, tzinfo=UTC), "03/08/26", "01:59"),
        (datetime(2026, 3, 8, 7, 0, tzinfo=UTC), "03/08/26", "03:00"),
        # Fall back, 2026-11-01: 05:30Z is 01:30 EDT, 06:30Z is 01:30 EST.
        (datetime(2026, 11, 1, 5, 30, tzinfo=UTC), "11/01/26", "01:30"),
        (datetime(2026, 11, 1, 6, 30, tzinfo=UTC), "11/01/26", "01:30"),
        # A UTC instant after midnight UTC is still the previous Eastern day.
        (datetime(2026, 7, 15, 2, 15, tzinfo=UTC), "07/14/26", "22:15"),
    ],
)
def test_times_are_eastern_across_daylight_saving(instant: datetime, day: str, clock: str) -> None:
    assert eastern_date(instant) == day
    assert eastern_time(instant) == clock


def test_a_naive_time_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        eastern_time(datetime(2026, 7, 14, 9, 5))


def test_the_length_rule_cuts_text_at_a_field_boundary_and_keeps_dates_whole() -> None:
    values = {"subject": "s" * 300, "sender": "n" * 30, "sent_at": SENT}
    human = human_readable(IdKind.COMMUNICATION_MESSAGE, values)
    assert len(human) == MAX_HUMAN_CHARS
    assert human.endswith(f"{ELLIPSIS}_{'n' * 30}_07/14/26_09:05")
    assert human.startswith("email_sss")
    # Two long fields: the longest is cut first, then the other, both ending `…`.
    both = human_readable(
        IdKind.COMMUNICATION_MESSAGE, {"subject": "s" * 200, "sender": "n" * 200, "sent_at": SENT}
    )
    assert len(both) <= MAX_HUMAN_CHARS
    assert both.endswith("_07/14/26_09:05")
    assert both.count(ELLIPSIS) == 2
    # Exactly at the limit is not cut.
    title = "t" * (MAX_HUMAN_CHARS - len("task_"))
    assert human_readable(IdKind.TASK, {"title": title}) == f"task_{title}"


def test_a_cut_never_splits_an_escape() -> None:
    human = human_readable(IdKind.TASK, {"title": "|" * 300})
    assert len(human) <= MAX_HUMAN_CHARS
    body = human.removeprefix("task_").removesuffix(ELLIPSIS)
    assert body == "\\|" * (len(body) // 2)


def test_a_file_cites_its_url() -> None:
    assert file_citation("https://example.test/a b|c") == "[file: https://example.test/a b\\|c]"


def test_find_bare_ids() -> None:
    message = _id(IdKind.COMMUNICATION_MESSAGE)
    task = _id(IdKind.TASK, "b")
    cited = citation(IdKind.TASK, task, {"title": "A [x|y] task"})
    text = f"See {message}, then {cited}, and {message} again; per_week op_codes."
    assert find_bare_ids(text) == (message,)
    # Short or non-hex suffixes and longer words are not ids.
    assert find_bare_ids("tsk_abc123 xtsk_" + HEX + " tsk_" + "g" * 32) == ()
    assert find_bare_ids(f"{task}x") == ()
    assert find_bare_ids(f"({task})") == (task,)
    # `capver_` is not `cap_`, and an internal-only kind is never flagged.
    capver = f"capver_{HEX}"
    assert BARE_ID.fullmatch(capver) is None
    assert find_bare_ids(capver) == ()


# ---- application helpers -----------------------------------------------------------


class _Lookup(CitationLookupRepository):
    def __init__(self, rows: dict[str, dict[str, object]]) -> None:
        self.rows = rows
        self.asked: list[tuple[IdKind, tuple[str, ...]]] = []

    def values(self, principal_id: str, kind: IdKind, record_ids: Sequence[str]) -> dict[str, Any]:
        self.asked.append((kind, tuple(record_ids)))
        return {
            record_id: self.rows[record_id] for record_id in record_ids if record_id in self.rows
        }


SERVED: Final = frozenset(KIND_READS.values())


def test_kinds_are_admitted_only_under_their_own_read_grant() -> None:
    grants = frozenset({(Capability.TASKS_READ, Purpose.TASK_READ)})
    assert admitted_kinds(
        [IdKind.TASK, IdKind.MEETING], served=SERVED, grants=grants, remote=True
    ) == {IdKind.TASK}
    # Local with no grant set: every served read; remote with none: nothing.
    assert admitted_kinds([IdKind.MEETING], served=SERVED, grants=None, remote=False) == {
        IdKind.MEETING
    }
    assert admitted_kinds([IdKind.MEETING], served=SERVED, grants=None, remote=True) == frozenset()
    assert (
        admitted_kinds([IdKind.TASK], served=frozenset(), grants=None, remote=False) == frozenset()
    )
    assert admitted_kinds([IdKind.AUDIT], served=SERVED, grants=None, remote=False) == frozenset()


def test_resolution_is_neutral_for_anything_it_cannot_cite() -> None:
    mine, foreign = _id(IdKind.TASK, "a"), _id(IdKind.TASK, "b")
    meeting, audit = _id(IdKind.MEETING, "c"), _id(IdKind.AUDIT, "d")
    lookup = _Lookup({mine: {"title": "Mine"}, meeting: {"title": "M", "start_at": SENT}})
    grants = frozenset({(Capability.TASKS_READ, Purpose.TASK_READ)})
    resolved = resolve_citations(
        lookup,
        "prn_x",
        [mine, foreign, meeting, audit, "nonsense"],
        served=SERVED,
        grants=grants,
        remote=True,
    )
    assert resolved == {
        mine: f"[{mine} | task_Mine]",
        foreign: None,
        meeting: None,  # no meetings.read grant: never looked up
        audit: None,
        "nonsense": None,
    }
    assert lookup.asked == [(IdKind.TASK, (mine, foreign))]
    payload = cite_records_payload([foreign, mine], resolved)
    assert payload == {
        "citations": [
            {"record_id": foreign, "citation": None, "status": "unavailable"},
            {"record_id": mine, "citation": f"[{mine} | task_Mine]", "status": "cited"},
        ]
    }


def test_payload_objects_gain_a_citation_beside_their_own_id() -> None:
    task, project, meeting, transcript = (
        _id(IdKind.TASK),
        _id(IdKind.PROJECT, "b"),
        _id(IdKind.MEETING, "c"),
        _id(IdKind.MEETING_TRANSCRIPT, "d"),
    )
    payload: dict[str, Any] = {
        "task": {"task_id": task, "project_id": project, "title": "T"},
        "records": [
            {"transcript_id": transcript, "meeting_id": meeting},
            {"meeting_id": meeting},
            {"id": project},
            {"citation": "[kept]", "meeting_id": meeting},
            {"meeting_id": "mtg_notanid"},
        ],
    }
    assert own_record_ids(payload) == (task, transcript, meeting, project)
    resolved = {task: "[T]", transcript: "[TR]", meeting: None, project: "[P]"}
    cited = cite_payload(payload, resolved)
    assert cited["task"] == {
        "task_id": task,
        "project_id": project,
        "title": "T",
        "citation": "[T]",
    }
    assert cited["records"][0]["citation"] == "[TR]"
    assert "citation" not in cited["records"][1]
    assert cited["records"][2]["citation"] == "[P]"
    assert cited["records"][3]["citation"] == "[kept]"


def test_cited_reads_exclude_the_development_exception_and_writes() -> None:
    assert Capability.CAPABILITIES_GET not in CITED_READS
    assert Capability.RECORDS_LINEAGE not in CITED_READS
    assert Capability.RECORDS_CITE not in CITED_READS
    assert not CITED_READS & set(CONTENT_SUBMISSIONS)


def test_submitted_texts_are_only_the_free_text_fields() -> None:
    message = _id(IdKind.COMMUNICATION_MESSAGE)
    task = _id(IdKind.TASK, "b")
    report = PublishGeneralReport(
        title=f"About {message}",
        content={
            "format": "mixed",
            "body": f"Body {task}",
            "data": {"ref": _id(IdKind.MEETING, "c")},
        },
        idempotency_key="k" * 16,
    )
    texts = submitted_texts(report)
    assert bare_ids_in(texts) == (message, task)  # the JSON `data` is a machine payload
    assert submitted_texts(CiteRecords(record_ids=(task,))) == ()
    found = enforcement_payload((message, task), {message: f"[{message} | email_x]"})
    assert found == {
        "code": "bare_record_id",
        "bare_record_ids": [
            {"record_id": message, "citation": f"[{message} | email_x]"},
            {"record_id": task, "citation": None},
        ],
        "truncated": False,
    }


def test_meeting_notes_and_prep_are_scanned() -> None:
    assert CONTENT_SUBMISSIONS[Capability.MEETINGS_UPDATE] == ("notes_markdown", "prep_markdown")
    assert UpdateMeeting.capability is Capability.MEETINGS_UPDATE


@pytest.mark.parametrize(
    "record_ids",
    [
        (),
        tuple(_id(IdKind.TASK, f"{i % 10}") + str(i) for i in range(51)),
        ("x",),
        ("tsk_a", "tsk_a"),
    ],
)
def test_records_cite_bounds_its_request(record_ids: tuple[str, ...]) -> None:
    with pytest.raises(InvalidRequestError):
        CiteRecords(record_ids=record_ids)


def test_records_cite_accepts_fifty_ids_of_any_kind() -> None:
    ids = (*(f"tsk_{i:032x}" for i in range(49)), _id(IdKind.AUDIT))
    assert CiteRecords(record_ids=ids).record_ids == ids


def test_a_sealed_document_is_never_cited_inside() -> None:
    """A digest is computed over a manifest, content or `<key>_sha256` sibling."""
    task = _id(IdKind.TASK)
    resolved = {task: f"[{task} | task_Pour slab]"}
    payload = {
        "manifest": {"items": [{"task_id": task}]},
        "content": [{"task_id": task}],
        "body": {"task_id": task},
        "body_sha256": "0" * 64,
        "task": {"task_id": task},
    }
    cite_payload(payload, resolved)
    assert "citation" not in payload["manifest"]["items"][0]
    assert "citation" not in payload["content"][0]
    assert "citation" not in payload["body"]
    assert payload["task"]["citation"] == resolved[task]


# ---- corrective cycle 1 -------------------------------------------------------------


def test_the_detector_flags_ids_in_a_citations_human_part_and_after_a_backslash() -> None:
    """L3: only the id that opens a citation is exempt; `\\` hides nothing."""
    message, task = _id(IdKind.COMMUNICATION_MESSAGE), _id(IdKind.TASK, "b")
    assert find_bare_ids(f"[{message} | see {task}]") == (task,)
    assert find_bare_ids(f"[{message} | email_x]") == ()
    assert find_bare_ids(f"\\{message}") == (message,)


def test_the_detector_skips_urls_and_internal_only_kinds() -> None:
    """L3: an id in a URL addresses a page; an internal-only kind has no citation."""
    meeting = _id(IdKind.MEETING)
    assert find_bare_ids(f"https://pa.example.test/meetings/{meeting}") == ()
    assert find_bare_ids(f"<https://pa.example.test/m/{meeting}?x=1>") == ()
    assert find_bare_ids(f"[{meeting}](https://pa.example.test/m/{meeting})") == (meeting,)
    for kind in (IdKind.AUDIT, IdKind.CORRELATION, IdKind.PRINCIPAL):
        assert kind in INTERNAL_ONLY
        assert find_bare_ids(f"see {_id(kind)}") == ()


def test_machine_formats_are_not_scanned() -> None:
    """L3: JSON, CSV, YAML and XML content is data; a document's title is still prose."""
    task = _id(IdKind.TASK)
    title = _id(IdKind.MEETING, "c")
    machine = CreateManagedDocument(
        title=f"About {title}",
        media_type="application/json",
        content=f'{{"ref": "{task}"}}'.encode(),
        idempotency_key="k" * 16,
    )
    assert bare_ids_in(submitted_texts(machine)) == (title,)
    prose = replace(machine, media_type="text/markdown")
    assert bare_ids_in(submitted_texts(prose)) == (title, task)
    for path in ("data.csv", "x.json", "a/b.YAML", "c.yml", "d.xml"):
        written = WriteFileText(
            workspace_id="ws", path=path, text=f"id,{task}", idempotency_key="k" * 16
        )
        assert submitted_texts(written) == (), path
    note = WriteFileText(workspace_id="ws", path="n.md", text=task, idempotency_key="k" * 16)
    assert bare_ids_in(submitted_texts(note)) == (task,)
    assert is_machine_format(media_type="application/vnd.api+json")
    assert not is_machine_format(media_type="text/plain", path="notes.txt")


def test_gzip_report_content_is_decoded_before_the_scan() -> None:
    """M1: `gzip+base64` report content is scanned as its decoded body."""
    message = _id(IdKind.COMMUNICATION_MESSAGE)
    body = f"Follow up on {message}"
    encoded = base64.b64encode(gzip.compress(body.encode())).decode()
    content = {"format": "markdown", "encoding": "gzip+base64", "encoded": encoded}
    published = PublishGeneralReport(title="t", content=content, idempotency_key="k" * 16)
    assert bare_ids_in(submitted_texts(published)) == (message,)
    # An update's patch carries the same content object.
    updated = SimpleNamespace(capability=Capability.REPORTS_UPDATE, patch={"content": content})
    assert bare_ids_in(submitted_texts(updated)) == (message,)
    # Undecodable content yields nothing here; the handler refuses it.
    broken = SimpleNamespace(
        capability=Capability.REPORTS_UPDATE,
        patch={"content": {**content, "encoded": "!!"}},
    )
    assert submitted_texts(broken) == ()
    assert {
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.FILES_UPLOAD_FINALIZE,
    } <= ASSEMBLED_SUBMISSIONS


def test_every_printed_transcription_field_is_scanned() -> None:
    """The typed transcription page prints these fields, so the submission scans each."""
    ids = [_id(IdKind.TASK, digit) for digit in "abcdef"]
    transcription = {
        "pages": [
            {
                "page": 1,
                "person": f"P {ids[0]}",
                "entries": [
                    {
                        "section": "notes",
                        "row": ids[1],
                        "item_id": ids[2],
                        "text": ids[3],
                        "project": ids[4],
                    }
                ],
            }
        ],
        "unreadable": [{"page": 2, "note": ids[5]}],
    }
    command = SimpleNamespace(
        capability=Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT, transcription=transcription
    )
    printed = transcription_items(transcription, tablet_pages={}, typed_texts={})
    shown = bare_ids_in(item.text for item in printed)
    assert set(shown) == set(ids)
    assert set(shown) <= set(bare_ids_in(submitted_texts(command)))


def test_a_plaud_summary_page_prints_only_the_submitted_note() -> None:
    """The summary page is the note's own text, which `meetings.*` scanned on submission."""
    task = _id(IdKind.TASK)
    note = f"## Plaud Summary\n\n- Action: {task}\n- See [the deck](https://x.test/{task})\n"
    shown = bare_ids_in(item.text for item in summary_items(clean_summary(note)))
    assert set(shown) <= set(find_bare_ids(note))


def test_structured_content_comes_back_byte_identical() -> None:
    """H1: an artifact's caller-supplied `structured_content` is never walked."""
    task, report = _id(IdKind.TASK), _id(IdKind.REPORT, "b")
    structured = {"actions": [{"task_id": task, "note": "x"}], "meeting_id": _id(IdKind.MEETING)}
    before = json.dumps(structured, sort_keys=True)
    digest = structured_content_sha256(structured)
    payload: dict[str, Any] = {
        "report_id": report,
        "structured_content": structured,
        "structured_content_sha256": digest,
        "metadata": {"task_id": task},
        "associated_with": {"task_id": task},
    }
    assert own_record_ids(payload) == (report,)
    cite_payload(payload, {report: "[R]", task: "[T]"})
    assert payload["citation"] == "[R]"
    assert json.dumps(payload["structured_content"], sort_keys=True) == before
    assert structured_content_sha256(payload["structured_content"]) == digest
    assert payload["metadata"] == {"task_id": task}
    assert payload["associated_with"] == {"task_id": task}
    # A legacy `rpt_` artifact under `report_id` is golden-pinned: never cited.
    legacy = {"report_id": _id(IdKind.INTELLIGENCE_ARTIFACT), "structured_content": structured}
    assert own_record_ids(legacy) == ()
    # Sealed even without the digest sibling beside it.
    bare = {"structured_content": {"task_id": task}}
    cite_payload(bare, {task: "[T]"})
    assert bare == {"structured_content": {"task_id": task}}


def _free_json(annotation: object) -> bool:
    """Whether a command field accepts one caller-supplied free JSON object."""
    if annotation is object or annotation is Any:
        return True
    origin = typing.get_origin(annotation)
    if origin in (types.UnionType, typing.Union):
        return any(_free_json(arg) for arg in typing.get_args(annotation) if arg is not type(None))
    if origin is dict or origin is collections.abc.Mapping:
        args = typing.get_args(annotation)
        return len(args) == 2 and args[1] in (object, Any)
    return False


def test_every_free_json_command_field_is_sealed_or_named_server_built() -> None:
    """H1 sweep: a new free-JSON field is sealed by default unless argued otherwise."""
    found: set[str] = set()
    for member in typing.get_args(Command.__value__):
        hints = typing.get_type_hints(member)
        found |= {f.name for f in dataclasses.fields(member) if _free_json(hints[f.name])}
    assert found, "the sweep found nothing: the derivation is broken"
    assert found <= SEALED_KEYS | SERVER_BUILT_FIELD_NAMES, sorted(
        found - SEALED_KEYS - SERVER_BUILT_FIELD_NAMES
    )
    assert not SEALED_KEYS & SERVER_BUILT_FIELD_NAMES
    assert {"structured_content", "metadata", "payload", "attributes", "extra"} <= SEALED_KEYS


def test_a_refusal_problem_lists_at_most_ten_ids_with_citations() -> None:
    """M3: the `bare_record_id` extension on an `invalid_request` problem."""
    ids = [f"tsk_{index:032x}" for index in range(12)]
    error = BareRecordIdError([(record_id, None) for record_id in ids])
    problem = problem_detail(error, correlation_id=_id(IdKind.CORRELATION))
    assert problem.code is ErrorCode.INVALID_REQUEST
    assert problem.safe_details == (BARE_RECORD_ID_DETAIL,)
    assert problem.bare_record_ids is not None
    assert [entry.record_id for entry in problem.bare_record_ids] == ids[:MAX_BARE_RECORD_IDS]
    dumped = problem.model_dump(mode="json")
    assert dumped["bare_record_ids"][0] == {"record_id": ids[0], "citation": None}
    # Absent from every other problem, and refused on any other code.
    other = problem_detail(InvalidRequestError(), correlation_id=_id(IdKind.CORRELATION))
    assert "bare_record_ids" not in other.model_dump(mode="json")
    with pytest.raises(ValueError, match="bare record ids"):
        ProblemDetail(
            code=ErrorCode.CONFLICT,
            message="m",
            correlation_id=_id(IdKind.CORRELATION),
            retry=retry_guidance_for(ErrorCode.CONFLICT),
            bare_record_ids=(BareRecordId(record_id=ids[0]),),
        )

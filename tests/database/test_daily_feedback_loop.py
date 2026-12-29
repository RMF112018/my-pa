"""The daily report's closed loop over two days and a late edit, against PostgreSQL.

Real: the planner, composer, renderer, report repository with its version check, delivery
step, files workspace, reads step, page images, client payloads and register. Simulated, and
only simulated: the cloud (the fake `rmapi`), the tablet and its ink (`tests.daily_ink`), the
client's reading of the ink, and the research. Every name and number is fictional.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError

from my_pa.application.meeting_notebook_reads import (
    NotebookReadSettings,
    NotebookReadsPull,
    pages_payload,
    pending_payload,
    submit_payload,
)
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.gateway import notebook_read_sessions
from my_pa.contracts.ports import ReportStaleVersionError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.content import content_of
from my_pa.domain.reports.daily_accountability import register_document
from my_pa.domain.reports.daily_brief import (
    REPORT_TYPE,
    Preflight,
    RegisterRef,
    ReportRef,
    canonical,
    client_intent_id,
    day_times,
    next_day,
    notebook_of,
    report_data,
    report_title,
)
from my_pa.domain.reports.daily_brief_markdown import compose
from my_pa.domain.reports.daily_brief_notebook import PROFILE, layout_sha256
from my_pa.domain.reports.daily_feedback import Anchors, Note, read_anchors, read_feedback
from my_pa.domain.reports.revision import ReportPatch, UpdateRequest
from my_pa.domain.reports.vocabulary import ContentFormat
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.meeting_notebooks.pages import PdfiumNotebookPages
from my_pa.infrastructure.persistence.meeting_notebook_reads import SqlNotebookReadStore
from my_pa.infrastructure.persistence.tables import meeting_notebook_reads
from tests.daily_accountability_fixtures import DAY, empty_register, full_day, said
from tests.daily_brief_fixtures import RUN, day_files
from tests.daily_ink import Tablet
from tests.database.test_meeting_application import ZONE
from tests.database.test_report_notebooks import DAYS, FOLDER, World, world
from tests.meeting_notebook_fixtures import notebook_pdf

__all__ = ["world"]

pytestmark = pytest.mark.database

SECOND: Final = DAY + timedelta(days=1)
THIRD: Final = DAY + timedelta(days=2)
ANNOTATED: Final = "My PA/Notebooks/Annotated"


def _name(day: date) -> str:
    return f"{day.isoformat()} - TBR Daily Executive Briefing"


def _path(day: date) -> str:
    return f"{FOLDER}/{_name(day)}"


@dataclass
class Loop:
    world: World
    #: The action register: its report, version and data.
    head: tuple[str, int] | None = None
    data: Any = field(default_factory=empty_register)
    tablets: dict[date, Tablet] = field(default_factory=dict)
    log: list[Any] = field(default_factory=list)
    pull: NotebookReadsPull | None = None

    # ---- the research and the producer

    def register(self, data: Any, at: datetime) -> RegisterRef:  # noqa: ANN401
        """The one logical register: made once, then revised from the version last read."""
        content = content_of(ContentFormat.MIXED, body="The action register.", data=data)
        if self.head is None:
            made = self.world.publish(
                "Fictional actions",
                "fictional_actions",
                "The action register.",
                data,
                key="actions",
            )
        else:
            made = self.revise(self.head[1], content, at)
        done: Any = getattr(made, "receipt", made)
        self.head = (done.report_id, done.version_number)
        self.data = data
        return RegisterRef(
            done.report_id, done.version_id, done.version_number, made.decoded_sha256
        )

    def revise(self, expected: int, content: Any, at: datetime) -> Any:  # noqa: ANN401
        assert self.head is not None
        with ingest_unit_of_work(self.world.engine)() as unit:
            return unit.general_reports.update(
                UpdateRequest(
                    self.head[0], expected, ReportPatch(content=content), change_reason="Next day."
                ),
                principal_id=self.world.mine,
                creator=self.world.creator,
                idempotency_key=f"actions-{at.date()}",
                recorded_at=at,
                correlation_id=issue_identifier(IdKind.CORRELATION),
                audit_id=issue_identifier(IdKind.AUDIT),
            )

    def feedback(self) -> list[bytes]:
        found = (self.world.root / ANNOTATED).glob("*/*/v*/feedback-*.json")
        return [path.read_bytes() for path in sorted(found)]

    def day(self, day: date, found: dict[str, Any]) -> tuple[Any, Any, str]:
        """One morning: plan, register, report, READY, delivery. The register, plan and body."""
        world, measure = self.world, notebook_pdf().measure
        arguments: dict[str, Any] = {
            "prior": self.data,
            "feedback": self.feedback(),
            "measure": measure,
            "limited": False,
        }
        register, plan = next_day(day, found, **arguments)
        assert next_day(day, found, **arguments) == (register, plan)
        raw, root = canonical(plan.projection), f"{DAYS}/{day.isoformat()}"
        composed = compose(plan.projection, day=day)
        made_at = day_times(day).cutoff + timedelta(minutes=60)
        actions = self.register(register_document(register), made_at)
        made = {}
        for kind, title, body, data, key in (
            ("fictional_pulse", "Fictional pulse", "Rows.", {"n": 1}, f"pulse-{day}"),
            (
                REPORT_TYPE,
                report_title(day),
                composed.body,
                report_data(
                    day,
                    run_id=RUN,
                    projection_sha256=hashlib.sha256(raw).hexdigest(),
                    composed=composed,
                ),
                client_intent_id(day),
            ),
        ):
            done = world.publish(title, kind, body, data, key=key, day=day)
            made[kind] = RegisterRef(
                done.receipt.report_id,
                done.receipt.version_id,
                done.receipt.version_number,
                done.decoded_sha256,
            )
        layout = notebook_of(day, composed.body, measure, limited=False).layout
        body = composed.body.encode()
        ready, manifest, _ = day_files(
            root,
            report=ReportRef(
                **asdict(made[REPORT_TYPE]),
                body_sha256=hashlib.sha256(body).hexdigest(),
                body_bytes=len(body),
            ),
            action_register=actions,
            pulse_register=made["fictional_pulse"],
            preflight=Preflight(PROFILE, layout_sha256(layout), len(layout.pages)),
            projection_bytes=raw,
            placed=len(composed.placements),
            day=day,
            limitations=(),
        )
        for name, data in (
            (f"RUNS/{RUN}/PROJECTION.json", raw),
            (f"RUNS/{RUN}/MANIFEST.json", manifest),
            ("READY.json", ready),
        ):
            path = world.root / root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        world.now = day_times(day).cutoff + timedelta(minutes=80)
        run = world.service().run_due(world.mine)
        assert (run.outcome, run.reason) == ("delivered", None)
        self.tablets[day] = Tablet(self.sent(day))
        return register, plan, composed.body

    def sent(self, day: date) -> bytes:
        return (
            self.world.root / DAYS / day.isoformat() / f"NOTEBOOK/{_name(day)}.pdf"
        ).read_bytes()

    def anchors(self, day: date) -> Anchors:
        path = self.world.root / DAYS / day.isoformat() / "NOTEBOOK/ANCHORS.json"
        return read_anchors(path.read_bytes())

    # ---- the tablet and the client

    def mark(self, day: date, *numbers: int, page: int, left: float = 300) -> None:
        """Ink on the rows with these printed numbers of printed `page`."""
        tablet = self.tablets[day]
        position = [index for _, index in tablet.pages].index(page - 1) + 1
        for number in numbers:
            (row,) = [r for r in self.anchors(day).on(page) if r.label == str(number)]
            tablet.write(position, row.top, row.bottom, left=left)

    def sync(self, day: date, at: datetime) -> None:
        cloud, tablet = self.world.cloud, self.tablets[day]
        cloud.archive(_path(day), tablet.archive())
        cloud.annotated(_path(day), tablet.annotated())
        cloud.load()["entries"][_path(day)]["modified"] = at.isoformat()
        cloud.save()

    def service(self, **switches: bool) -> NotebookReadsPull:
        store = FilesystemFileWorkspaceStore(self.world.root, disk_reserve_bytes=0)
        return NotebookReadsPull(
            sessions=self.sessions,
            unit_of_work=ingest_unit_of_work(self.world.engine),
            stores=lambda _workspace: store,
            pull=self.world.cloud.delivery(),
            renderer=PdfiumNotebookPages(),
            settings=NotebookReadSettings(
                workspace_id="mcp", timezone=ZONE, days_root=DAYS, **switches
            ),
            clock=lambda: self.world.now,
            log=self.log.append,
        )

    @property
    def sessions(self) -> Any:  # noqa: ANN401
        return notebook_read_sessions(self.world.engine)

    def look(self, at: datetime) -> dict[str, int]:
        """The worker's step, in a new process each time."""
        self.world.now = at
        return dict(self.service().run_due(self.world.mine).counts)

    def pending(self) -> list[Any]:
        found: Any = pending_payload(self.sessions, self.world.mine, limit=20, cursor=None)
        return list(found["reads"])

    def send(
        self,
        read: Any,  # noqa: ANN401
        pages: dict[int, list[dict[str, Any]]],
        unreadable: tuple[int, ...] = (),
    ) -> Any:  # noqa: ANN401
        document = {
            "schema": "notebook_transcription_v1",
            "transcriber": "simulated client",
            "pages": [{"page": n, "person": None, "entries": e} for n, e in pages.items()],
            "unreadable": [{"page": n, "note": "smudged"} for n in unreadable],
        }
        return submit_payload(
            self.sessions,
            self.world.mine,
            client_id="simulated",
            read_id=read["read_id"],
            version=read["version"],
            ink_set_sha256=read["ink_set_sha256"],
            transcription=document,
            at=self.world.now,
        )

    def read(
        self,
        pages: dict[int, list[dict[str, Any]]],
        *,
        unreadable: tuple[int, ...] = (),
        left_out: tuple[int, ...] = (),
    ) -> list[Note]:
        """The client's reading of the one pending read, and the notes the worker keeps of it."""
        (read,) = self.pending()
        assert read["ink_pages"] == sorted({*pages, *unreadable, *left_out})
        served: Any = pages_payload(
            self.sessions,
            self.world.mine,
            read_id=read["read_id"],
            version=read["version"],
            pages=read["ink_pages"][:4],
        )
        assert all(page["image"]["byte_length"] > 1000 for page in served["pages"])
        done = self.send(read, pages, unreadable)
        before = set(self.feedback())
        assert self.service().export(self.world.mine) == {"exported": 1}
        (new,) = set(self.feedback()) - before
        binding, notes = read_feedback(new)
        assert binding["transcription_id"] == done["transcription_id"]
        assert binding["read_version"] == read["version"]
        return list(notes)


def _entry(text: str | None, row: int | None = None, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "section": "notes" if row is None else "open_action_items",
        "row": None if row is None else str(row),
        "item_id": None,
        "text": text,
        "project": None,
        "blocked": False,
        "done": False,
        "cancel": False,
        "confidence": "high",
    } | more


def _words(pdf: bytes, *pages: int) -> str:
    document = pdfium.PdfDocument(pdf)
    said = [document[n - 1].get_textpage().get_text_range() for n in pages or ()]
    return " ".join(" ".join(said).split())


@pytest.fixture
def loop(world: World) -> Loop:
    return Loop(world)


#: The printed numbers of the first day, by reading it (`EXPECTED` gives their sections).
NUMBERS: Final = {
    "HB-TANK": 1,
    "HB-PRICE": 2,
    "HB-SIGN": 3,
    "HB-BUYOUT": 4,
    "HB-REPLY2": 5,
    "HB-REPLY1": 6,
    "HB-TEAM3": 7,
    "HB-TEAM2": 8,
    "HB-TEAM1": 9,
    "HB-RFI": 10,
    "HB-OWNERLESS": 11,
    "HB-WAIT": 12,
}


def _first_day(loop: Loop) -> list[Note]:
    """The first report, the owner's afternoon with it, and the evening's reading."""
    _, plan, _ = loop.day(DAY, full_day())
    assert {name: plan.numbers[name] for name in NUMBERS} == NUMBERS
    loop.mark(DAY, 2, 3, 6, page=1)
    loop.mark(DAY, 7, 8, 9, 10, 11, page=2)
    area = next(area for area in loop.anchors(DAY).notes if area.page == 2)
    loop.tablets[DAY].write(2, area.top - 20, area.top - 40)
    three = day_times(DAY).cutoff + timedelta(hours=12)
    loop.sync(DAY, three)
    assert loop.look(three + timedelta(minutes=2)) == {"pulled": 1}
    return loop.read(
        {
            1: [
                _entry("Move to Friday", 2),
                _entry(None, 3, done=True),
                _entry("Sent", 6),
                # The client reads a printed row as if it were marked: no ink is there.
                _entry("Done", 4),
            ],
            2: [
                _entry("Done", 7),
                _entry("Alex to chase the drain vendor by Thursday", 8),
                _entry("Hold until the sealed calculation is in", 9),
                _entry("RFI 114 closed", 10),
                _entry("★", 11),
                _entry("Call Lee about the mockup crew"),
                _entry("maybe skip the gate hardware?"),
                _entry("Confirm the ----- with Kim", confidence="low"),
            ],
        }
    )


def _second_found() -> dict[str, Any]:
    """The next morning's research: one reply proved sent, one claim proved wrong."""
    proposals = [one for one in full_day()["proposals"] if one["id"] != "HB-TANK"]
    for one in proposals:
        if one["id"] == "HB-REPLY1":
            one |= {
                "state": "closed",
                "closure": {
                    "proof": "sent_item",
                    "evidence": "Your mail to Lee Arden, sent Feb. 9, 11:20 a.m.",
                },
            }
    return said(proposals, day=SECOND)


def _answers(notes: list[Note]) -> dict[str, dict[str, Any]]:
    told = {
        "HB-REPLY1": ("confirms", "Your mail to Lee Arden, sent Feb. 9, 11:20 a.m."),
        "HB-TEAM3": ("contradicts", "The survey folder had no new file at 2 a.m. on Feb. 10."),
    }
    out: dict[str, dict[str, Any]] = {}
    for note in notes:
        finding, evidence = told.get(note.item or "", ("no_evidence", None))
        out[note.key] = {"finding": finding} | ({"evidence": evidence} if evidence else {})
    return out


def test_two_days_and_a_late_edit(loop: Loop) -> None:
    notes = _first_day(loop)
    read = {(note.page, note.label): note for note in notes if note.label}
    assert {
        label: (note.directive, note.status, note.reason) for (_, label), note in read.items()
    } == {
        "2": ("redate", "clear", ""),
        "3": ("done", "clear", ""),
        "4": ("unknown", "held", "no_ink_on_this_row"),
        "6": ("done", "clear", ""),
        "7": ("done", "clear", ""),
        "8": ("delegate", "clear", ""),
        "9": ("block", "clear", ""),
        "10": ("claim_closed", "clear", ""),
        "11": ("attention", "clear", ""),
    }
    assert read[(1, "2")].value == {"when": "friday", "day": "2027-02-12"}
    assert [(note.directive, note.reason) for note in notes if not note.label] == [
        ("new", ""),
        ("unknown", "in_doubt"),
        ("unknown", "low_confidence"),
    ]
    # Read once: nothing more to pull, serve or keep, also after a restart.
    kept = loop.feedback()
    assert loop.look(loop.world.now + timedelta(minutes=2)) == {"unchanged": 1}
    assert loop.pending() == [] and loop.feedback() == kept

    # --- the second morning
    first_pdf = loop.sent(DAY)
    found = _second_found() | {"answers": _answers(notes)}
    register, plan, body = loop.day(SECOND, found)
    items = {item.id: item for item in register.items}
    state = {name: items[name].state for name in NUMBERS}
    assert state == dict.fromkeys(NUMBERS, "open") | {
        "HB-SIGN": "owner_reported_done",  # said by the owner, proved by nothing yet
        "HB-REPLY1": "closed",  # by the sent mail, not by the note
        "HB-TEAM1": "blocked",
    }
    price = items["HB-PRICE"]
    assert price.due is not None and price.due.day == "2027-02-12"
    assert [due.day for due in price.earlier_dues] == ["2027-02-05"]
    assert "RFI 114 does not show that yet" in items["HB-RFI"].change_said
    assert "survey folder" in items["HB-TEAM3"].change_said
    new = [item for item in register.items if item.id.startswith("NB-")]
    assert {(item.kind, item.accountable, item.due and item.due.day) for item in new} == {
        ("team_action", "Alex Moor", "2027-02-11"),
        ("personal_action", "Robin Vale", None),
    }
    assert loop.head is not None and loop.head[1] == 2
    results = [outcome.result for outcome in register.outcomes]
    assert sorted(results) == sorted(
        ["applied"] * 5 + ["confirmed", "conflict", "clarify", "clarify", "clarify"] + ["noted"] * 2
    )
    # What the owner reads: the changes, the questions, and no closed or done row up front.
    assert "Notes that need your answer" in body and "What your notes changed" in body
    opening = _words(loop.sent(SECOND), 1, 2)
    for gone in ("Sign the permit", "whether the mockup may move"):
        assert gone not in opening
    assert "Hold until" not in opening and "sealed calculation is in" in opening
    assert plan.tiers["HB-PRICE"] == 2  # moved past the days shown first

    # --- a late mark in the older notebook, while the newer one is in use
    loop.mark(DAY, 2, page=1, left=200)
    late = day_times(SECOND).cutoff + timedelta(hours=10)
    loop.sync(DAY, late)
    loop.sync(SECOND, late)
    assert loop.look(late + timedelta(minutes=2)) == {"no_ink": 1, "pulled": 1}
    (read_again,) = loop.pending()
    assert read_again["daily_report"] == {"operating_date": DAY.isoformat()}
    assert read_again["ink_pages"] == [1]  # page 2 was read, and has not changed
    again = loop.read(
        {
            1: [
                _entry("Done", 2),
                _entry("✓", 3),
                # Read otherwise than the first time; its ink is the same.
                _entry("Sent it", 6),
            ]
        }
    )
    fresh = [note for note in again if note.read_version == 2]
    assert [(note.label, note.directive, note.reason) for note in fresh] == [("2", "done", "")] or [
        (note.label, note.directive) for note in fresh if note.reason != "erased"
    ] == [("2", "done")]

    # --- the third morning
    found = said(
        [one for one in _second_found()["proposals"] if one["id"] != "HB-TANK"], day=THIRD
    ) | {"answers": _answers(again)}
    register, _, _ = loop.day(THIRD, found)
    items = {item.id: item for item in register.items}
    assert items["HB-PRICE"].state == "owner_reported_done"
    # The research still lists it as open; the older word of the owner stands.
    assert items["HB-SIGN"].state == "owner_reported_done"
    assert items["HB-REPLY1"].state == "closed"
    assert loop.head[1] == 3 and len(register.items) == len(plan.numbers)
    assert loop.sent(DAY) == first_pdf
    assert loop.world.puts() == 3 and loop.world.cloud.violations() == []


def test_the_register_is_revised_only_from_the_version_last_read(loop: Loop) -> None:
    loop.day(DAY, full_day())
    at = day_times(SECOND).cutoff + timedelta(minutes=60)
    content = content_of(ContentFormat.MIXED, body="The action register.", data={"n": 2})
    loop.revise(1, content, at)
    with pytest.raises(ReportStaleVersionError):
        loop.revise(1, content, at + timedelta(days=1))


def test_another_document_or_pdf_under_the_name_is_never_read(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    entry = loop.world.cloud.load()["entries"][_path(DAY)]
    own, entry["id"] = entry["id"], "doc-another"
    loop.world.cloud.save()
    assert loop.look(at) == {"foreign_document": 1}
    entry["id"] = own
    loop.world.cloud.save()
    other = Tablet(loop.sent(DAY) + b"\n")
    other.write(1, 300, 280)
    loop.world.cloud.archive(_path(DAY), other.archive())
    assert loop.look(at) == {"foreign_document": 1}
    assert loop.pending() == [] and loop.feedback() == []


def test_a_page_put_in_between_keeps_every_row(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.tablets[DAY].insert(1)
    loop.mark(DAY, 9, page=2)
    loop.tablets[DAY].write(2, 400, 380)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    assert loop.look(at) == {"pulled": 1}
    notes = loop.read({2: [_entry("Call Noor Hale")], 3: [_entry("Done", 9)]})
    assert [(max(n.page, 0), n.item, n.directive, n.status) for n in notes] == [
        (0, None, "new", "clear"),
        (2, "HB-TEAM1", "done", "clear"),
    ]
    # Another page put in by hand is another page: the first one's note is not gone.
    loop.tablets[DAY].insert(2)
    loop.tablets[DAY].write(3, 400, 380)
    loop.sync(DAY, at + timedelta(hours=1))
    assert loop.look(at + timedelta(hours=1)) == {"pulled": 1}
    (other,) = loop.read({3: [_entry("Order the gate hardware")]})
    assert (other.directive, other.status) == ("new", "clear")
    assert other.page < 0 and other.page != notes[0].page


def test_a_wiped_note_is_a_question_not_a_change_of_mind(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    (first,) = loop.read({1: [_entry("Done", 3)]})
    loop.tablets[DAY].wipe(1)
    loop.sync(DAY, at + timedelta(hours=1))
    assert loop.look(at + timedelta(hours=1)) == {"pulled": 1}
    (gone,) = loop.read({1: []})
    assert (gone.reason, gone.item, gone.value["key"]) == ("erased", "HB-SIGN", first.key)
    register, _, body = loop.day(SECOND, _second_found())
    items = {item.id: item for item in register.items}
    assert items["HB-SIGN"].state == "open"
    assert [outcome.result for outcome in register.outcomes] == ["clarify"]
    assert "You wrote this and then removed it" in body


def test_ink_wiped_before_it_was_read_is_never_used(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    assert loop.look(at) == {"pulled": 1}
    clean = Tablet(loop.sent(DAY))
    marked, loop.tablets[DAY] = loop.tablets[DAY], clean
    loop.sync(DAY, at + timedelta(hours=1))
    assert loop.look(at + timedelta(hours=1)) == {"no_ink": 1}
    assert loop.pending() == []
    # The same after a first note was read and used: only that one counts.
    loop.tablets[DAY] = marked
    loop.sync(DAY, at + timedelta(hours=2))
    assert loop.look(at + timedelta(hours=2)) == {"pulled": 1}
    loop.read({1: [_entry("Done", 3)]})
    before = copy.deepcopy(marked)
    loop.mark(DAY, 7, page=2)
    loop.sync(DAY, at + timedelta(hours=3))
    assert loop.look(at + timedelta(hours=3)) == {"pulled": 1}
    loop.tablets[DAY] = before
    loop.sync(DAY, at + timedelta(hours=4))
    assert loop.look(at + timedelta(hours=4)) == {"no_new_ink": 1}
    assert loop.pending() == [] and len(loop.feedback()) == 1


@pytest.mark.parametrize("how", ["unreadable", "left_out"])
def test_a_page_nobody_read_is_asked_about(loop: Loop, how: str) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    loop.mark(DAY, 7, page=2)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    more: dict[str, Any] = {how: (2,)}
    notes = loop.read({1: [_entry("Done", 3)]}, **more)
    assert [(n.page, n.label, n.status, n.reason) for n in notes] == [
        (1, "3", "clear", ""),
        (2, None, "held", "page_not_read"),
    ]
    if how == "left_out":
        _, _, body = loop.day(SECOND, _second_found() | {"answers": _answers(notes)})
        assert "could not be read" in body
        return
    # Marked again and read before the report: the question is answered, and not asked.
    loop.mark(DAY, 7, page=2, left=200)
    loop.sync(DAY, at + timedelta(hours=1))
    assert loop.look(at + timedelta(hours=1)) == {"pulled": 1}
    (read,) = loop.read({2: [_entry("Done", 7)]})
    assert (read.directive, read.value["settles"]) == ("done", [notes[1].key])
    register, _, body = loop.day(SECOND, _second_found() | {"answers": _answers([*notes, read])})
    assert register.asked == () and "could not be read" not in body


def test_words_and_unread_ink_are_asked_about_whatever_follows(loop: Loop) -> None:
    """Both come before one morning's report, with a later clear note on the same row."""
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    words = _entry("Pat has the old drawings", 3)
    (held,) = loop.read({1: [words]})
    assert (held.status, held.reason) == ("held", "not_understood")
    loop.mark(DAY, 3, page=1, left=200)
    loop.mark(DAY, 7, page=2)
    loop.sync(DAY, at + timedelta(hours=1))
    loop.look(at + timedelta(hours=1))
    notes = loop.read({1: [words, _entry("Move to 2/20", 3)]}, unreadable=(2,))
    assert [n.reason for n in notes] == ["not_understood", "", "page_not_read"]
    register, _, body = loop.day(SECOND, _second_found() | {"answers": _answers(notes)})
    assert {one.note.key for one in register.asked} == {held.key, notes[2].key}
    assert "Pat has the old drawings" in body and "could not be read" in body


def test_a_wiped_page_the_client_leaves_out_is_asked_about(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    loop.mark(DAY, 7, page=2)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    _, second = loop.read({1: [_entry("Done", 3)], 2: [_entry("Done", 7)]})
    loop.tablets[DAY].wipe(2)
    loop.mark(DAY, 2, page=1)
    loop.sync(DAY, at + timedelta(hours=1))
    loop.look(at + timedelta(hours=1))
    notes = loop.read({1: [_entry("Move to Friday", 2), _entry("Done", 3)]}, left_out=(2,))
    assert [(n.label, n.reason) for n in notes] == [("2", ""), ("3", ""), ("7", "erased")]
    assert notes[2].value["key"] == second.key


def test_an_earlier_file_that_cannot_be_read_now_is_tried_again(
    loop: Loop, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    loop.read({1: [_entry("Done", 3)]})
    loop.mark(DAY, 2, page=1)
    loop.sync(DAY, at + timedelta(hours=1))
    loop.look(at + timedelta(hours=1))
    (read,) = loop.pending()
    loop.send(read, {1: [_entry("Move to Friday", 2)]})
    stat = FilesystemFileWorkspaceStore.stat

    def busy(self: Any, path: str, **more: Any) -> Any:  # noqa: ANN401
        if "/v1/feedback-" in path:
            raise FilesRefusal("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
        return stat(self, path, **more)

    with monkeypatch.context() as patch:
        patch.setattr(FilesystemFileWorkspaceStore, "stat", busy)
        assert loop.service().export(loop.world.mine) == {"feedback_files_unavailable": 1}
        assert len(loop.feedback()) == 1
    assert loop.service().export(loop.world.mine) == {"exported": 1}
    notes = read_feedback(loop.feedback()[1])[1]
    assert [(n.label, n.directive) for n in notes] == [("2", "redate"), ("3", "done")]


def test_a_correction_does_not_see_the_reading_after_it(
    loop: Loop, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    (read,) = loop.pending()
    loop.read({1: [_entry("Done", 3)]})
    loop.world.now += timedelta(minutes=5)
    loop.send(read, {1: [_entry("Move to 2/20", 3)]})
    unexported = SqlNotebookReadStore.unexported

    def newer(self: Any, principal_id: str, *, limit: int) -> Any:  # noqa: ANN401
        return tuple(r for r in unexported(self, principal_id, limit=limit) if r.version == 2)

    with monkeypatch.context() as patch:  # the newer reading is kept first
        patch.setattr(SqlNotebookReadStore, "unexported", newer)
        loop.mark(DAY, 3, page=1, left=200)
        loop.sync(DAY, at + timedelta(hours=1))
        loop.look(at + timedelta(hours=1))
        loop.read({1: [_entry("Move to 2/25", 3)]})
    before = set(loop.feedback())
    assert loop.service().export(loop.world.mine) == {"exported": 1}
    (late,) = set(loop.feedback()) - before
    # Of the first reading it says what is gone; of the second, which came after, nothing.
    assert [(n.text, n.reason) for n in read_feedback(late)[1]] == [
        ("Move to 2/20", ""),
        ("Done", "erased"),
    ]


def test_a_page_left_out_later_keeps_its_notes(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    (first,) = loop.read({1: [_entry("Done", 3)]})
    loop.mark(DAY, 2, page=1)
    loop.sync(DAY, at + timedelta(hours=1))
    loop.look(at + timedelta(hours=1))
    # The new ink is read, and the row read before is left out.
    notes = loop.read({1: [_entry("Move to Friday", 2)]})
    assert [(n.label, n.directive) for n in notes] == [("2", "redate"), ("3", "done")]
    assert notes[1] == first
    loop.mark(DAY, 4, page=1)
    loop.sync(DAY, at + timedelta(hours=2))
    loop.look(at + timedelta(hours=2))
    unread = loop.read({}, unreadable=(1,))
    assert {n.reason for n in unread if n not in notes} == {"page_not_read"}
    assert {n.key for n in notes} < {n.key for n in unread}


def test_a_correction_is_kept_when_new_ink_came_meanwhile(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    (read,) = loop.pending()
    (first,) = loop.read({1: [_entry("Done", 3)]})
    loop.world.now += timedelta(minutes=5)
    loop.send(read, {1: [_entry("Hold until Pat calls", 3)]})
    loop.mark(DAY, 7, page=2)
    loop.sync(DAY, at + timedelta(hours=1))
    assert loop.look(at + timedelta(hours=1))["pulled"] == 1
    loop.service().export(loop.world.mine)
    assert len(loop.feedback()) == 2
    notes = [note for data in loop.feedback() for note in read_feedback(data)[1]]
    assert {(n.directive, n.reason) for n in notes} == {
        ("done", ""),
        ("block", ""),
        ("unknown", "erased"),  # the first reading is taken back only by the owner's word
    }
    assert loop.service().export(loop.world.mine) == {}
    register, _, _ = loop.day(SECOND, _second_found() | {"answers": _answers(notes)})
    sign = next(item for item in register.items if item.id == "HB-SIGN")
    assert sign.state == "blocked"
    assert first.key in register.notes


def test_words_read_again_end_the_question_about_their_ink(loop: Loop) -> None:
    """The row is read, marked again and left out, and then read as before."""
    loop.day(DAY, full_day())
    at = loop.world.now
    for hour, entries in ((1, [_entry("Done", 3)]), (2, []), (3, [_entry("Done", 3)])):
        # The second mark stands beside the first; the third time, only another row is marked.
        loop.mark(DAY, 3 if hour < 3 else 6, page=1, left=250 + 50 * hour)
        loop.sync(DAY, at + timedelta(hours=hour))
        loop.look(at + timedelta(hours=hour))
        more = [_entry("Sent", 6)] if hour == 3 else []
        loop.read({1: entries + more})
    notes = [note for data in loop.feedback() for note in read_feedback(data)[1]]
    assert {"ink_not_read", "erased"} <= {note.reason for note in notes}
    found = _second_found() | {"answers": _answers([n for n in notes if n.status == "clear"])}
    register, _, body = loop.day(SECOND, found)
    assert register.asked == () and "Notes that need your answer" not in body
    assert {i.id: i.state for i in register.items}["HB-SIGN"] == "owner_reported_done"


def test_a_reading_after_the_cutoff_waits_a_day(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = day_times(SECOND).cutoff + timedelta(minutes=5)
    loop.sync(DAY, at)
    loop.look(at)
    (note,) = loop.read({1: [_entry("Done", 3)]})
    register, _, _ = loop.day(SECOND, _second_found())
    assert [outcome.result for outcome in register.outcomes] == ["next_day"]
    assert note.key not in register.notes
    found = said(_second_found()["proposals"], day=THIRD) | {"answers": _answers([note])}
    register, _, _ = loop.day(THIRD, found)
    assert {i.id: i.state for i in register.items}["HB-SIGN"] == "owner_reported_done"


def test_the_daily_notebook_has_a_reading_switch_of_its_own(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.world.now = at
    mine = loop.world.mine
    # The Meetings' switch alone leaves the daily notebook unread, and nothing pending.
    off = loop.service(meetings=True, reports=False).run_due(mine)
    assert (off.due, dict(off.counts), loop.pending()) == (0, {}, [])
    # Its own switch alone reads it, with the ink written while it was off.
    assert loop.service(meetings=False, reports=True).run_due(mine).counts == {"pulled": 1}
    assert len(loop.pending()) == 1
    # Switched off again: the read already made is finished, and new ink is not read.
    (note,) = loop.read({1: [_entry("Done", 3)]})
    assert (note.text, note.status) == ("Done", "clear")
    loop.mark(DAY, 6, page=1)
    loop.sync(DAY, at + timedelta(hours=1))
    loop.world.now = at + timedelta(hours=2)
    assert loop.service(meetings=True, reports=False).run_due(mine).due == 0
    assert loop.pending() == []


def test_ink_without_its_anchors_is_kept_and_tried_again(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    anchors = loop.world.root / DAYS / DAY.isoformat() / "NOTEBOOK/ANCHORS.json"
    kept = anchors.read_bytes()
    anchors.write_bytes(json.dumps({"schema": "another"}).encode())
    with pytest.raises(AssertionError, match="feedback_anchors_mismatch"):
        loop.read({1: [_entry("Done", 3)]})
    anchors.unlink()
    assert loop.service().export(loop.world.mine) == {"feedback_without_anchors": 1}
    anchors.write_bytes(kept)
    assert loop.service().export(loop.world.mine) == {"exported": 1}
    assert len(loop.feedback()) == 1


def test_the_anchors_of_another_pdf_are_refused(loop: Loop) -> None:
    loop.day(DAY, full_day())
    loop.mark(DAY, 3, page=1)
    at = loop.world.now + timedelta(hours=1)
    loop.sync(DAY, at)
    loop.look(at)
    anchors = loop.world.root / DAYS / DAY.isoformat() / "NOTEBOOK/ANCHORS.json"
    value = json.loads(anchors.read_bytes())
    value["binding"]["pdf_sha256"] = "0" * 64
    anchors.write_bytes(json.dumps(value).encode())
    with pytest.raises(AssertionError, match="feedback_anchors_mismatch"):
        loop.read({1: [_entry("Done", 3)]})
    assert loop.feedback() == []


def test_a_daily_read_never_reaches_the_step_that_writes(loop: Loop, db_engine: Engine) -> None:
    _first_day(loop)
    with db_engine.begin() as connection:
        assert SqlNotebookReadStore(connection).transcribed_reads(loop.world.mine, limit=9) == ()
        count = select(func.count()).select_from(meeting_notebook_reads)
        assert connection.execute(count).scalar_one() == 1
    # Not even by hand may one be read as a Meeting's own.
    by_hand = loop.service().pull_now(loop.world.mine, "mtg_Fictional01", _path(DAY))
    assert by_hand.code == "not_a_meeting"
    for change in (
        "status = 'appended'",
        "source_kind = 'meeting'",
        "operating_date = NULL",
        "operating_date = '2027-03-01'",
        "daily_pages = NULL",
    ):
        with pytest.raises(DBAPIError), db_engine.begin() as connection:
            connection.execute(text(f"UPDATE knowledge.meeting_notebook_reads SET {change}"))  # noqa: S608


def test_the_running_steps_stay_within_reason(loop: Loop, tmp_path: Path) -> None:
    """Many delivered days: this week's notebooks every run, the older ones in turn."""
    del tmp_path
    loop.day(DAY, full_day())
    with loop.world.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.report_notebook_deliveries "
                "SELECT (jsonb_populate_record(d, jsonb_build_object("
                "'operating_date', d.operating_date - n, "
                "'remote_path', d.remote_path || n, 'remote_id', 'old-' || n))).* "
                "FROM knowledge.report_notebook_deliveries d, generate_series(1, 40) n"
            )
        )
    service, seen = loop.service(), set()
    for _ in range(6):
        before = len(loop.world.cloud.calls())
        service.run_due(loop.world.mine)
        paths = [c["args"][1] for c in loop.world.cloud.calls()[before:] if c["args"][0] == "stat"]
        assert len(paths) == 14 and _path(DAY) in paths
        seen |= set(paths)
    assert len(seen) == 41
    assert len([line for line in loop.log if line["outcome"] == "missing"]) == 40

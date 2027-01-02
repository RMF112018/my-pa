"""MPI-DDEP 08: My PA's own reader, over an invented request and without a database."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from my_pa.application.brief_document import text_sha256
from my_pa.application.brief_reading import ToRead
from my_pa.application.joint_research import Plan
from my_pa.application.meeting_research_exchange import MeetingResearch, _reads
from my_pa.application.reading_list import CONTROLS, content_sha256, passages, receipt_of
from my_pa.application.real_research import INVENTED
from my_pa.application.research_exchange import Returned
from my_pa.application.research_request import RequestWriter, question_of
from my_pa.application.source_reader import Record, SourceReader
from my_pa.domain.meeting.prep_dispatch import Phase, PrepDispatchPolicy
from my_pa.domain.meeting.prep_sources import Passages, RegisterReading, SourceReceipt
from my_pa.domain.meeting.reading import SourceRef, SourceText
from my_pa.domain.meeting.research_exchange import Role
from my_pa.domain.meeting.research_record import Kept
from my_pa.infrastructure.persistence.reading_sources import _Documents
from tests.research_exchange_world import asked

CUTOFF = datetime(2027, 1, 19, 12, tzinfo=UTC)
MEETING, SHA = "mtg_synthetic0001", "0" * 64
HINGE = "The hinge arrives on January 20."


def source(name: str, said: str, lane: str = "CORRESPONDENCE") -> SourceText:
    at = CUTOFF - timedelta(days=1)
    return SourceText(SourceRef(lane, name), "v1", name, at, None, (("", said),))


INVITE = source(MEETING, "Fern Hall\n\n- Gate B opening", "MEETINGS")
AGENDA = next(place for place, said in passages(INVITE).items() if "Gate B" in said)
FIRST, SECOND = source("m1", HINGE), source("m2", f"It is cold. {HINGE} Bring gloves.")
ITEM = replace(receipt_of(source("con_1", "An item.", CONTROLS), CUTOFF), lane=CONTROLS)


class Stage:
    """`now`: what is there when the reader looks. The list was made of `listed`."""

    def __init__(self, *listed: SourceText, items: Sequence[SourceReceipt] = (ITEM,)) -> None:
        self.listed, self.now = listed, list(listed)
        self.frozen_items, self.items = items, items
        self.rows: list[Record] = []
        cells = [SimpleNamespace(topic_id="t1", lane=lane, scope_id="project",
                                 _asdict=lambda lane=lane: {"topic_id": "t1", "lane": lane,
                                                            "scope_id": "project"})
                 for lane in ("CORRESPONDENCE", CONTROLS)]  # fmt: skip
        self.topics = [{"title": "Gate B opening", "origin": {"refs": [{"locator": AGENDA}]},
                        "decision_question": question_of("Gate B opening")}]  # fmt: skip
        self.plan = cast(Plan, SimpleNamespace(
            chain=[SHA], cutoff=CUTOFF, topics=self.topics, cells=lambda: _Cells(cells),
            request={"request_id": "req_1", "binding": {
                "occurrence_id": MEETING, "project_id": "prj_1", "zone": "UTC"}},
        ))  # fmt: skip

    def open(
        self, refs: Collection[SourceRef], project_id: str | None
    ) -> Mapping[SourceRef, SourceText]:
        return {one.ref: one for one in self.now if one.ref in refs}

    def for_meeting(self, meeting_id: str, project_id: str | None) -> RegisterReading:
        return cast(
            RegisterReading,
            SimpleNamespace(receipts=tuple(self.items), record=b"{}", passages=Passages({}, {})),
        )

    def reader(self) -> SourceReader:
        return SourceReader("reader", cast(Any, self), self,
                            lambda name, rows: self.rows.extend(rows), lambda: CUTOFF)  # fmt: skip

    def look(self, *claims: tuple[str, Sequence[SourceText]]) -> dict[str, list[dict[str, Any]]]:
        listed = [
            [one.ref.lane, one.ref.source_id, one.version, content_sha256(one)]
            for one in self.listed
        ] + [[CONTROLS, one.source_id, one.version, one.content_sha256]
             for one in self.frozen_items]  # fmt: skip
        sources, made = [], []
        for n, (words, places) in enumerate(claims):
            refs = []
            for m, one in enumerate(places):
                place = next(p for p, t in passages(one).items() if t)
                refs.append(f"s{n}.{m}")
                sources.append({"source_ref_id": refs[-1], "record_id": one.ref.source_id,
                                "version": one.version, "locator": place})  # fmt: skip
            made.append({"claim_id": f"c{n}", "assertion": words, "source_ref_ids": refs,
                         "implication": None})  # fmt: skip
        reports = [{"lane": "CORRESPONDENCE", "attempt_id": "a1", "sources": sources,
                    "claims": made},
                   {"lane": CONTROLS, "attempt_id": "a2", "sources": [], "claims": []}]  # fmt: skip
        said = {"CORRESPONDENCE": "every mail", CONTROLS: "every item"}
        self.reader().look(self.plan, listed, said, reports, None, {"topic_results": []})
        found: dict[str, list[dict[str, Any]]] = {}
        for kind, _, body in self.rows:
            found.setdefault(kind, []).append(json.loads(body))
        return found

    def stands(self, kind: str, words: str, *claims: tuple[str, Sequence[SourceText]]) -> bool:
        said = self.look(*claims)["judgement"]
        return (kind, text_sha256(words)) in {(one["kind"], one["text_sha256"]) for one in said}


class _Cells(list[Any]):
    """Cells sort by their topic and lane."""

    def __iter__(self) -> Any:  # noqa: ANN401
        return iter([_Cell(one.topic_id, one.lane, one.scope_id) for one in super().__iter__()])


class _Cell(tuple[str, str, str]):
    def __new__(cls, *of: str) -> _Cell:
        return super().__new__(cls, of)

    topic_id = property(lambda self: self[0])
    lane = property(lambda self: self[1])
    scope_id = property(lambda self: self[2])

    def _asdict(self) -> dict[str, str]:
        return {"topic_id": self[0], "lane": self[1], "scope_id": self[2]}


def test_a_claim_stands_at_every_place_it_names_or_not_at_all() -> None:
    assert Stage(INVITE, FIRST, SECOND).stands("claim", HINGE, (HINGE, [FIRST, SECOND]))
    other = source("m3", "The hinge arrives later.")
    assert not Stage(INVITE, FIRST, other).stands("claim", HINGE, (HINGE, [FIRST, other]))


def test_a_claim_that_is_not_word_for_word_is_unconfirmed_and_never_a_claim() -> None:
    """The decision on P2 of the review of 5c4023ae4."""
    words, claim = "The hinge comes soon.", ("The hinge comes soon.", [FIRST])
    assert Stage(INVITE, FIRST).stands("unconfirmed", words, claim)
    assert not Stage(INVITE, FIRST).stands("claim", words, claim)
    assert not Stage(INVITE, FIRST).stands("unconfirmed", HINGE, (HINGE, [FIRST]))
    # A source that is not there, or is not on the list, is no basis of anything.
    stage = Stage(INVITE, FIRST)
    stage.now = [INVITE]
    assert not stage.stands("unconfirmed", words, claim)
    assert not Stage(INVITE, FIRST).stands("unconfirmed", words, (words, [SECOND]))
    assert not Stage(INVITE, FIRST).stands("unconfirmed", words, (words, []))


def test_the_same_words_of_two_places_are_one_record_that_names_both() -> None:
    for words, kind in ((HINGE, "claim"), ("It is soon.", "unconfirmed")):
        said = Stage(INVITE, FIRST, SECOND).look((words, [FIRST]), (words, [SECOND]))["judgement"]
        (one,) = [row for row in said if row["text_sha256"] == text_sha256(words)]
        assert one["kind"] == kind
        assert [place["source_id"] for place in one["sources"]] == ["m1", "m2"]


@pytest.mark.parametrize("what", ["gone", "other words", "other version", "only a part"])
def test_a_source_that_is_not_as_the_list_has_it_is_named_and_its_lane_not_read(what: str) -> None:
    stage = Stage(INVITE, FIRST, SECOND)
    now = {
        "gone": [],
        "other words": [replace(FIRST, parts=(("", "The hinge never arrives."),))],
        "other version": [replace(FIRST, version="v2")],
        "only a part": [replace(FIRST, whole=False)],
    }[what]
    stage.now = [INVITE, *now, SECOND]
    found = stage.look()
    (mail,) = [one for one in found["capture"] if one["lane"] == "CORRESPONDENCE"]
    assert (mail["unavailable"], mail["terminal"]) == (["m1"], False)
    assert [one["source_id"] for one in mail["sources"]] == ["m2"]
    assert mail["partitions"][0]["terminal"] is False
    (items,) = [one for one in found["capture"] if one["lane"] == CONTROLS]
    assert (items["unavailable"], items["terminal"]) == ([], True)


@pytest.mark.parametrize("now", [(), (replace(ITEM, content_sha256=SHA),)])
def test_an_item_that_changed_since_the_list_is_named(now: tuple[SourceReceipt, ...]) -> None:
    stage = Stage(INVITE, FIRST)
    stage.items = now
    (items,) = [one for one in stage.look()["capture"] if one["lane"] == CONTROLS]
    assert (items["unavailable"], items["terminal"]) == (["con_1"], False)


def test_only_the_question_that_the_rule_makes_stands() -> None:
    right = question_of("Gate B opening")
    assert Stage(INVITE, FIRST).stands("question", right)
    stage = Stage(INVITE, FIRST)
    stage.topics[0]["decision_question"] = "Who pays for the gate?"
    assert not stage.stands("question", "Who pays for the gate?")


@pytest.mark.parametrize(
    ("kind", "said"),
    [("claim", "read"), ("unconfirmed", "read"), ("proposal", "nothing_to_read")],
)
def test_a_finished_brief_is_judged_by_the_kinds_of_its_parts(kind: str, said: str) -> None:
    stage, body = Stage(INVITE), b"brief"
    subject = {"brief_sha256": hashlib.sha256(body).hexdigest()}
    read = cast(ToRead, SimpleNamespace(subject=subject, body=body, bound=[{"kind": kind}]))
    worker = SimpleNamespace(name="w", to_read=lambda: read, give_up=lambda outcome: None)
    assert stage.reader().finish(stage.plan, SHA, worker) == said


def test_what_the_reader_stored_for_another_attempt_is_no_receipt() -> None:
    stage = Stage(INVITE, FIRST)
    stage.look()
    bodies = [body for kind, _, body in stage.rows if kind == "capture"]
    kept = [Kept(body, "reader", CUTOFF) for body in bodies]
    stage.plan.request["synthetic"] = True  # type: ignore[index]
    there = _reads(stage.plan, {"CORRESPONDENCE": "a1", CONTROLS: "a2"}, kept)
    assert there is not None and len(there) == 2
    assert _reads(stage.plan, {"CORRESPONDENCE": "a1", CONTROLS: "a1"}, kept) is None


def test_the_report_of_one_role_is_not_taken_from_another() -> None:
    report = {"kind": "lane_report", "phase": "final", "lane": "MEETINGS", "attempt_id": "a"}
    lanes = {Role.DOCUMENTS: json.dumps(report).encode()}
    one = asked(body=b'{"request": {}}')
    back = Returned(one, lanes, b'{"kind": "synthesis"}', b'{"schema": "x"}')
    of = MeetingResearch([], cast(Any, None), cast(Any, None), lambda name: ())
    assert of.deliver(back) == "lane_of_another_role"


def test_one_id_for_two_files_is_no_document() -> None:
    row = SimpleNamespace(drive_id="d1", version_key="v", ordinal=0, locator="page:1", text="x")
    documents = _Documents.__new__(_Documents)
    documents.__dict__.update(
        _current_passage_select=lambda *a, **k: object(),
        _connection=SimpleNamespace(execute=lambda of: SimpleNamespace(
            all=lambda: [row, SimpleNamespace(**{**vars(row), "drive_id": "d2"})])),
    )  # fmt: skip
    assert documents.whole("prn_synthetic0001", "prj_synthetic0001", ["D-1"]) == []


def test_an_attempt_that_is_over_gets_no_request() -> None:
    job = SimpleNamespace(attempt=2)
    writer = RequestWriter.__new__(RequestWriter)
    writer.__dict__.update(
        gate=INVENTED, stored=lambda job_id, attempt: None, clock=lambda: CUTOFF,
        jobs=SimpleNamespace(get=lambda job_id: job),
    )  # fmt: skip
    run = SimpleNamespace(job_id="pdj_1", attempt=1)
    assert writer._write(cast(Any, run)) == "job_gone"


def test_another_source_is_never_taken_for_the_invitation() -> None:
    """The Meeting was changed in this very moment, so its own words are not on the list yet."""
    job = SimpleNamespace(
        attempt=1, meeting_id="mtg_1", phase=Phase.INITIAL,
        native_deadline=CUTOFF + timedelta(hours=8),
    )  # fmt: skip
    note = SimpleNamespace(ref=SourceRef("MEETINGS", "mnote_1"))
    writer = RequestWriter.__new__(RequestWriter)
    writer.__dict__.update(
        gate=INVENTED, stored=lambda job_id, attempt: None, clock=lambda: CUTOFF,
        jobs=SimpleNamespace(get=lambda job_id: job), policy=PrepDispatchPolicy(),
        prior=lambda of: None,
        reading=SimpleNamespace(make=lambda *of: SimpleNamespace(of=lambda lane: [note])),
    )  # fmt: skip
    run = SimpleNamespace(job_id="pdj_1", attempt=1)
    assert writer._write(cast(Any, run)) == "meeting_not_read"

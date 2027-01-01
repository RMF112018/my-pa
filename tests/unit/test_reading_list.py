"""MPI-DDEP 08: the rules of the reading list, the request and the reader, without a database."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from my_pa.application.reading_list import (
    ONLY_DATA,
    SUGGESTION_SCHEMA,
    Correspondence,
    Listed,
    ReadingList,
    lane_file,
    passages,
    receipt_of,
    suggested,
)
from my_pa.application.research_request import OPEN_POINTS, agenda, question_of
from my_pa.domain.meeting.paragraphs import stands_in
from my_pa.domain.meeting.prep_sources import Passages, RegisterReading
from my_pa.domain.meeting.reading import (
    ReadingLimits,
    SourceRef,
    SourceText,
    Subject,
    file_names,
)

CUTOFF = datetime(2027, 1, 19, 12, tzinfo=UTC)
MEETING, MAIL = "mtg_synthetic0001", "CORRESPONDENCE"


def source(
    lane: str, name: str, said: str, at: datetime = CUTOFF - timedelta(days=1)
) -> SourceText:
    return SourceText(SourceRef(lane, name), "v1", name, at, None, (("", said),))


class Sources:
    """An invented store: what it has, it opens."""

    def __init__(self, *there: SourceText, project: str | None = "prj_synthetic0001") -> None:
        self.there = {one.ref: one for one in there}
        self.project, self.left = project, 0
        self.exchanges: tuple[str, ...] = ()

    def subject(self, meeting_id: str) -> Subject | None:
        return Subject(meeting_id, 1, self.project, None, "") if meeting_id == MEETING else None

    def records_of(self, meeting_ids: Sequence[str]) -> Sequence[SourceRef]:
        return [SourceRef("MEETINGS", f"note-{one}") for one in meeting_ids]

    def threads(
        self, message_ids: Sequence[str], before: datetime, each: int
    ) -> tuple[Sequence[SourceRef], int]:
        return [SourceRef(MAIL, one) for one in message_ids], self.left

    def documents_named(self, project_id: str, names: Collection[str]) -> Sequence[SourceRef]:
        return sorted(
            ref
            for ref, one in self.there.items()
            if ref.lane == "DOCUMENTS" and one.title.casefold() in names
        )

    def exchanges_of(self, meeting_id: str, series_id: str | None) -> Sequence[str]:
        return self.exchanges

    def open(
        self, refs: Iterable[SourceRef], project_id: str | None
    ) -> Mapping[SourceRef, SourceText]:
        return {ref: self.there[ref] for ref in refs if ref in self.there}


class Empty:
    def for_meeting(self, meeting_id: str, project_id: str | None) -> RegisterReading:
        return RegisterReading(b"[]", "open-items:x", "1", Passages({}, {}), ())


def made(sources: Sources, mail: Correspondence, **more: object) -> Listed:
    of = ReadingList(sources, Empty(), lambda meeting, most: mail, **more)  # type: ignore[arg-type]
    found = of.make(MEETING, CUTOFF)
    assert found is not None
    return found


INVITE = source("MEETINGS", MEETING, "Fern Hall\n\nSee the Gate log.pdf.")


def test_what_a_limit_leaves_out_is_counted_and_said() -> None:
    names = [f"file {n}.pdf" for n in range(4)]
    sources = Sources(
        source("MEETINGS", MEETING, "Fern Hall\n" + "\n".join(names)),
        *(source("DOCUMENTS", one, "text") for one in names),
        source(MAIL, "m1", "x" * 900), source(MAIL, "m2", "y" * 900), source(MAIL, "m3", "z"),
        source(MAIL, "m4", "after the cutoff", CUTOFF),
    )  # fmt: skip
    sources.left = 5
    limits = ReadingLimits(documents=3, lane_bytes=2100)
    listed = made(
        sources, Correspondence(("m1", "m2", "m3", "m4", "m5"), 7, ("a", "b"), 2), limits=limits
    )
    assert [one.ref.source_id for one in listed.of(MAIL)] == ["m1", "m3"]
    said = listed.descriptor(MAIL)
    for part in ("1 later than the cutoff", "1 not readable", "1 too long", "5 older messages",
                 "7 conversations"):  # fmt: skip
        assert part in said, said
    assert "1 named documents" in listed.descriptor("DOCUMENTS")
    assert "2 earlier meetings" in listed.descriptor("MEETINGS")
    assert "2 not readable" in listed.descriptor("MEETINGS")  # neither note is there


def test_what_my_pa_has_only_in_part_is_not_on_the_list_and_the_list_says_so() -> None:
    part = replace(source(MAIL, "m1", "Half of it"), whole=False)
    listed = made(Sources(INVITE, part, source(MAIL, "m2", "All of it")),
                  Correspondence(("m1", "m2"), 0, (), 0))  # fmt: skip
    assert [one.ref.source_id for one in listed.of(MAIL)] == ["m2"]
    assert listed.descriptor(MAIL).endswith("1; not on it: 1 of which My PA has only a part")
    assert json.loads(lane_file(listed, MAIL, "x"))["note"] == ONLY_DATA


def test_a_lane_without_a_source_is_not_asked() -> None:
    listed = made(Sources(INVITE), Correspondence((), 0, (), 0))
    assert listed.lanes == ("MEETINGS",)


def test_there_is_no_list_for_a_meeting_that_is_not_there() -> None:
    of = ReadingList(Sources(INVITE), Empty(), lambda meeting, most: None)
    assert of.make(MEETING, CUTOFF) is None
    said = Correspondence((), 0, (), 0)
    of = ReadingList(Sources(INVITE), Empty(), lambda meeting, most: said)
    assert of.make("mtg_synthetic0002", CUTOFF) is None


def test_suggestions_have_a_limit_and_need_to_be_found() -> None:
    sources = Sources(INVITE, *(source("MEETINGS", f"cap-{n}", "said") for n in range(5)))
    sources.exchanges = ("one",)
    body = json.dumps(
        {
            "schema": SUGGESTION_SCHEMA,
            "sources": [{"family": "MEETINGS", "source_id": f"cap-{n}"}
                        for n in (9, 0, 1, 2)],
        }
    ).encode()  # fmt: skip
    listed = made(
        sources, Correspondence((), 0, (), 0),
        suggestions=lambda name: [body], limits=ReadingLimits(suggestions=3),
    )  # fmt: skip
    assert [one.ref.source_id for one in listed.of("MEETINGS")][1:] == ["cap-0", "cap-1"]
    assert "1 suggestions not found" in listed.descriptor("MEETINGS")


@pytest.mark.parametrize(
    "body",
    [b"", b"[]", b"{}", b"\xff", b'{"schema": "other", "sources":'
     b' [{"family": "DOCUMENTS", "source_id": "x"}]}', b"[" * 100_000,
     b'{"schema": "research-suggestion-v1", "sources": 3}',
     b'{"schema": "research-suggestion-v1", "sources": [{"family": "PROJECT_CONTROLS",'
     b' "source_id": "x"}, {"family": "KNOWLEDGE_CAPTURE", "source_id": "x"},'
     b' {"family": "DOCUMENTS", "source_id": 3}]}'],
)  # fmt: skip
def test_a_suggestion_that_is_none_suggests_nothing(body: bytes) -> None:
    assert suggested(body) == ()


def test_what_a_researcher_copies_is_what_the_reader_finds() -> None:
    log = SourceText(
        SourceRef("DOCUMENTS", "D-1"), "abc", "Gate log.pdf", CUTOFF - timedelta(days=2), None,
        (("page:1", "Gate log\n\n  Gate B   opens.\n"), ("page:1", "Again.")),
    )  # fmt: skip
    assert passages(log) == {
        "page:1, line 1": "Gate log \u2026", "page:1, line 3": "Gate log \u2022 Gate B opens.",
        "page:1 (2), line 1": "\u2026 Gate log: \u2026 \u2022 Again.",
    }  # fmt: skip
    listed = made(Sources(INVITE, log), Correspondence((), 0, (), 0))
    (one,) = json.loads(lane_file(listed, "DOCUMENTS", "x"))["sources"]
    receipt = receipt_of(log, CUTOFF, {"page:1, line 3"})
    assert one["row"]["content_sha256"] == receipt.content_sha256
    assert [place for place, _ in receipt.places] == ["page:1, line 1", "page:1, line 3"]
    # Other words, or the same words at another place, are another source.
    for parts in ((("page:1", "Gate log"),), (("page:2", "Gate log\n\n  Gate B   opens.\n"),)):
        other = SourceText(log.ref, "abc", log.title, log.available_at, None, parts)
        assert receipt_of(other, CUTOFF).content_sha256 != receipt.content_sha256


def test_file_names_are_found_in_running_text() -> None:
    found = file_names({SourceRef("MEETINGS", "m"): 'See "Gate log.pdf", (Permit.PDF) and notes.'})
    assert {"gate log.pdf", "permit.pdf"} <= found
    assert not any("notes" in one for one in found)


@pytest.mark.parametrize(
    ("line", "titles"),
    [
        ("- Gate B opening.", ["Gate B opening"]),
        ("2) Lift permit", ["Lift permit"]),
        ("Agenda: gate; lift", ["gate", "lift"]),
        ("Purpose: agree the date", ["agree the date"]),
        ("We meet at the gate.", []),
        ("- Join: https://call.invalid/1", []),
        ("- Passcode 1234", []),
        ("- ada@example.com", []),
        ('- The "new" gate', []),
        (f"- {OPEN_POINTS}", []),
        ("- ab", []),
    ],
)
def test_what_is_an_item_of_an_agenda(line: str, titles: list[str]) -> None:
    assert [text for _, text in agenda([line], 6)] == titles


def test_an_agenda_has_an_end_and_no_item_twice() -> None:
    lines = ["- One item", "- one item", "- Two item", "- Three item"]
    assert agenda(lines, 2) == [(0, "One item"), (2, "Two item")]


def test_a_question_is_made_by_the_rule() -> None:
    assert question_of("Gate?") == (
        "What does the owner have to know, decide or ask about this: Gate?"
    )
    assert question_of(OPEN_POINTS).startswith("Which commitments")


LINE = "- Gate B does not open in January. It opens on February 2. Ada Moss has the key."


@pytest.mark.parametrize(
    ("words", "stands"),
    [
        ("It opens on February 2.", True),
        ("It opens on February 2. Ada Moss has the key.", True),
        ("Gate B does not open in January.", True),
        ("open in January.", False),
        ("Gate B does not open in January. Ada Moss has the key.", False),
        ("It opens on February 2", False),
        ("It opens on February 3.", False),
        ("", False),
    ],
)
def test_only_whole_sentences_that_follow_each_other_stand(words: str, stands: bool) -> None:
    assert stands_in(words, LINE) is stands


def test_no_words_stand_in_no_words() -> None:
    assert not stands_in("", "One line.\n\nAnother.")

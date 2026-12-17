"""JUDGEFIX: a synthetic accuracy eval of the local-judge grading path.

The production `PrepGradingSweep` grades one fabricated three-hour transcript
with a known item coverage, through a minimal in-memory unit of work and a
scripted fake judge (never a model). Every title and line here is invented.

**The fixture.** 540 utterances, one every 20 seconds, each padded to one
length so the chunk boundaries are fixed. Twelve prep items:

* four discussed substantively (five or six lines in one chunk; item 1 is
  recapped once, much later);
* three discussed briefly (two lines, under a minute);
* two discussed across a chunk boundary (two lines on each side);
* three never discussed, two of them with word-collision distractors (lines
  sharing one word of the item, about something else).

Two subjects nobody anticipated are discussed (four and three lines).

**The fake judge** reproduces the failure shapes seen in production
(2026-12-15, abstracted): it names an item `covered` only when at least three
lines of a long excerpt hold two of the item's words, so a brief mention (one
or two lines) is answered `not_covered` (false negative); with no such line
but two lines sharing a single word it answers `covered` at low confidence
citing a collision line (false positive); and it reports a subject it saw but
did not credit to an item as a topic with no item match (topic mislabel). In a
short excerpt (at most `FOCUSED_LINES` lines) it reads closely: any line with
two of the item's words counts. That last rule is an assumption about the real
model (attention diluted by a long excerpt and many items), not a measurement
of it; the eval measures the grading path's mechanics, not gpt-oss.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any, Final
from zoneinfo import ZoneInfo

from my_pa.application.prep_grading import PrepGradingBudget, PrepGradingSweep, grading_chunks
from my_pa.contracts.local_model import JudgeRequest, JudgeResult
from my_pa.contracts.ports import PrepGradeRecord
from my_pa.domain.meeting.prep_review import GRADE_PROMPT_VERSION, stamp_of

NOW: Final = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)  # 21:00 New York: off-hours
LINE_LENGTH: Final = 120
STEP_SECONDS: Final = 20
UTTERANCES: Final = 540
FOCUSED_LINES: Final = 24
JUDGE: Final = "judge:eval"

#: (ordinal, kind, title, truth): truth is `discussed` or `absent`.
ITEMS: Final = (
    (1, "decision", "Curtain wall mockup approval", "discussed"),
    (2, "action", "Level three slab pour sequence", "discussed"),
    (3, "decision", "RFI 212 duct clash resolution", "discussed"),
    (4, "topic", "Elevator pit waterproofing detail", "discussed"),
    (5, "action", "Fire pump acceptance test date", "discussed"),
    (6, "topic", "Roof drain relocation", "discussed"),
    (7, "action", "Temporary power cutover", "discussed"),
    (8, "decision", "Stair pressurization fan submittal", "discussed"),
    (9, "topic", "Loading dock canopy steel", "discussed"),
    (10, "action", "Parking garage striping layout", "absent"),
    (11, "action", "Generator fuel tank permit", "absent"),
    (12, "topic", "Landscape irrigation controller", "absent"),
)
#: The unanticipated subjects (topic marker -> its lines).
UNPLANNED: Final = {
    "crane inspection": [
        "the crane inspection found a worn sheave",
        "crane inspection retest is booked",
        "the crane inspection report goes to the owner",
        "crane inspection sign-off before any lift",
    ],
    "security incident": [
        "there was a security incident at the gate overnight",
        "the security incident report is with the police",
        "security incident follow-up: new badge readers",
    ],
}
FILLER: Final = (
    "agreed, moving on to the next point",
    "can everyone hear me okay",
    "let me share my screen for a second",
    "thanks, that helps a lot",
    "I will follow up offline on that",
    "sounds good to me",
    "give me one minute to find it",
    "right, noted",
)

_ITEM_LINE: Final = re.compile(r"^(\d+)\. \[[^\]]*\] (.*)$")
_STAMP: Final = re.compile(r"^\[(\d\d:\d\d:\d\d)\] Speaker [A-D]: (.*)$")
_WORD: Final = re.compile(r"[a-z0-9]+")
_SMALL: Final = frozenset({"the", "and", "for", "date", "detail", "level"})


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.casefold()) if len(w) >= 3 and w not in _SMALL}


# ------------------------------------------------------------------ the fixture


def _line(index: int, content: str) -> str:
    head = f"[{stamp_of(index * STEP_SECONDS)}] Speaker {'ABCD'[index % 4]}: {content}"
    assert len(head) <= LINE_LENGTH
    return head.ljust(LINE_LENGTH)


@dataclass(frozen=True)
class Fixture:
    text: str
    #: Chunk index -> (first, last) utterance index.
    chunk_lines: tuple[tuple[int, int], ...]
    #: Ordinal -> the seconds of the lines that discuss it.
    truth_seconds: Mapping[int, frozenset[int]]
    #: The unanticipated subjects' seconds.
    unplanned_seconds: Mapping[str, frozenset[int]]


def build_fixture() -> Fixture:
    """The transcript, its chunk map and the ground truth (module doc)."""
    contents = [FILLER[index % len(FILLER)] for index in range(UTTERANCES)]
    header = "---\nformat: timestamped_md_v1\n---\n"

    def render() -> str:
        return header + "".join(_line(i, c) + "\n" for i, c in enumerate(contents))

    # The chunk map of the filler transcript; every line is one length, so
    # replacing content never moves a boundary.
    cut = grading_chunks(render())
    chunks = cut.chunks
    assert not cut.truncated and cut.utterances_split == cut.chars_cut == 0
    bounds: list[tuple[int, int]] = []
    first = 0
    for chunk in chunks:
        bounds.append((first, first + len(chunk.utterances) - 1))
        first += len(chunk.utterances)
    assert first == UTTERANCES
    truth: dict[int, set[int]] = {}

    def place(ordinal: int, start: int, lines: Sequence[str]) -> None:
        for offset, content in enumerate(lines):
            contents[start + offset] = content
            truth.setdefault(ordinal, set()).add((start + offset) * STEP_SECONDS)

    def mid(chunk: int) -> int:
        return (bounds[chunk][0] + bounds[chunk][1]) // 2

    def boundary(chunk: int) -> int:
        """The first line of `chunk + 1`, minus two: two lines each side."""
        return bounds[chunk + 1][0] - 2

    # Substantive.
    place(1, mid(1), [
        "the curtain wall mockup passed the water test",
        "architect wants the curtain wall mockup sealant changed",
        "approval of the curtain wall mockup is conditional",
        "curtain wall mockup approval letter by Friday",
        "so the mockup approval holds the curtain wall release",
        "we accept the curtain wall mockup with that change",
    ])  # fmt: skip
    place(2, mid(3), [
        "slab pour sequence for level three starts at the east bay",
        "the pour sequence skips bay four until the sleeves are in",
        "level three slab pour needs the pump truck twice",
        "slab pour sequence approved by the engineer",
        "we hold the level three slab sequence as drawn",
    ])  # fmt: skip
    place(3, mid(5), [
        "RFI 212 came back on the duct clash",
        "the duct clash at grid C is resolved by dropping the main",
        "RFI 212 answer moves the sprinkler branch too",
        "the clash resolution needs a revised duct drawing",
        "close RFI 212 once the duct clash drawing is issued",
    ])  # fmt: skip
    place(4, mid(7), [
        "elevator pit waterproofing failed the flood test",
        "the pit waterproofing detail needs a crystalline admixture",
        "elevator pit detail revised by the waterproofing consultant",
        "waterproofing at the elevator pit sump is the weak point",
        "we will reissue the elevator pit waterproofing detail",
    ])  # fmt: skip
    # Brief.
    place(5, mid(9) - 10, [
        "the fire pump acceptance test is next Tuesday",
        "fire marshal confirmed the fire pump test slot",
    ])  # fmt: skip
    place(6, mid(11) + 5, [
        "the roof drain relocation clears the new curb",
        "roof drain moves two feet north",
    ])  # fmt: skip
    place(7, mid(12) - 6, [
        "temporary power cutover is Saturday morning",
        "the cutover of temporary power needs the utility on site",
    ])  # fmt: skip
    # Split across a chunk boundary.
    place(8, boundary(4), [
        "stair pressurization fan submittal came back revise and resubmit",
        "the pressurization fan needs a bigger motor per the submittal",
        "stair fan submittal resubmits Monday",
        "the pressurization submittal also covers the stair damper",
    ])  # fmt: skip
    place(9, boundary(9), [
        "loading dock canopy steel is on the truck",
        "the canopy steel at the loading dock needs a revised connection",
        "dock canopy steel erection Thursday",
        "the loading canopy steel paint is the wrong grey",
    ])  # fmt: skip
    # Item 1 recapped once, much later.
    place(1, mid(13) + 8, ["recap: curtain wall mockup approved with the sealant change"])
    # Word-collision distractors (one shared word, another subject).
    for offset, content in enumerate([
        "the layout of the seating for the holiday lunch is done",
        "seating layout gets printed tomorrow",
        "I like that layout better",
    ]):  # fmt: skip
        contents[mid(6) + 4 + offset] = content
    for offset, content in enumerate([
        "the permit for the food truck at the trailer is approved",
        "the food truck permit runs until Friday",
    ]):  # fmt: skip
        contents[mid(10) + 6 + offset] = content
    unplanned: dict[str, set[int]] = {}
    for marker, start in (("crane inspection", mid(2) + 3), ("security incident", mid(11) - 8)):
        for offset, content in enumerate(UNPLANNED[marker]):
            contents[start + offset] = content
            unplanned.setdefault(marker, set()).add((start + offset) * STEP_SECONDS)
    text = render()
    assert grading_chunks(text).chunks == grading_chunks(render()).chunks
    return Fixture(
        text=text,
        chunk_lines=tuple(bounds),
        truth_seconds={k: frozenset(v) for k, v in truth.items()},
        unplanned_seconds={k: frozenset(v) for k, v in unplanned.items()},
    )


# --------------------------------------------------------------- the fake judge


@dataclass
class ScriptedJudge:
    """The fake judge (module doc): deterministic, reads only the prompt it is given."""

    calls: list[JudgeRequest] = field(default_factory=list)

    def available(self, *, fresh: bool = False) -> bool:
        return True

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.calls.append(request)
        user = request.user
        block = user.split("<prep_items>\n", 1)[1].split("\n</prep_items>", 1)[0]
        excerpt = user.split("<excerpt>\n", 1)[1].rsplit("\n</excerpt>", 1)[0]
        lines = [
            (m.group(1), m.group(2).strip()) for line in excerpt.splitlines()
            if (m := _STAMP.match(line))
        ]  # fmt: skip
        focused = len(lines) <= FOCUSED_LINES
        answers: list[dict[str, object]] = []
        topics: list[dict[str, object]] = []
        for entry in block.splitlines():
            found = _ITEM_LINE.match(entry)
            assert found is not None
            ordinal, terms = int(found.group(1)), _words(found.group(2))
            hits = [s for s, t in lines if len(_words(t) & terms) >= 2]
            weak = [s for s, t in lines if len(_words(t) & terms) == 1]
            if len(hits) >= 3 or (hits and focused):
                verdict, stamps, confidence = "covered", hits[:5], 0.85
            elif hits:
                verdict, stamps, confidence = "not_covered", [], 0.6  # shape 1
            elif len(weak) >= 2 and not focused:
                verdict, stamps, confidence = "covered", weak[:1], 0.35  # shape 2
            else:
                verdict, stamps, confidence = "not_covered", [], 0.8
            answers.append(
                {"ordinal": ordinal, "verdict": verdict, "stamps": stamps, "confidence": confidence}
            )
            if hits:
                words = sorted(_words(found.group(2)))
                topics.append(
                    {
                        "topic": f"Discussion of {' '.join(words[:2])}",
                        "stamp": hits[0],
                        "importance": "medium",
                        # Shape 3: a subject it did not credit is not matched.
                        "matches_ordinal": ordinal if verdict == "covered" else None,
                    }
                )
        for marker in UNPLANNED:
            stamps = [s for s, t in lines if marker in t]
            if stamps:
                topics.append({"topic": marker.title(), "stamp": stamps[0], "importance": "high"})
        return JudgeResult(
            output={"items": answers, "topics": topics[:8]},
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="fake",
            latency_ms=1,
            input_truncated=False,
        )


# ------------------------------------------------------- the in-memory unit of work


@dataclass
class _Store:
    text: str
    graded: list[PrepGradeRecord] = field(default_factory=list)


class _Reviews:
    def __init__(self, store: _Store) -> None:
        self.store = store

    def reopen_over_budget(self, *_a: Any, **_k: Any) -> int:  # noqa: ANN401
        return 0

    def review_candidates(self, *_a: Any, **_k: Any) -> list[Any]:  # noqa: ANN401
        return [
            SimpleNamespace(
                run_id="prun_syntheticeval0001",
                meeting_id="mtg_syntheticeval0001",
                transcript_id="mtr_syntheticeval0001",
                meeting_title="Synthetic weekly coordination",
            )
        ]

    def grades(self, *_a: Any, **_k: Any) -> tuple[()]:  # noqa: ANN401
        return ()

    def grading_failures(self, *_a: Any, **_k: Any) -> dict[Any, Any]:  # noqa: ANN401
        return {}

    def insert_grade(self, _principal: str, record: PrepGradeRecord) -> bool:
        self.store.graded.append(record)
        return True

    def record_grading_failure(self, *_a: Any, **_k: Any) -> bool:  # noqa: ANN401
        raise AssertionError("the eval run must not fail")


class _Uow:
    def __init__(self, store: _Store) -> None:
        self.prep_reviews = _Reviews(store)
        self.meeting_prep = SimpleNamespace(
            list_items=lambda *_a, **_k: tuple(
                SimpleNamespace(
                    item_id=f"pitm_syntheticeval{ordinal:04d}",
                    ordinal=ordinal,
                    kind=kind,
                    title=title,
                    expected_discussion=True,
                )
                for ordinal, kind, title, _truth in ITEMS
            )
        )
        self.meetings = SimpleNamespace(
            read_record_heads=lambda *_a, **_k: (
                SimpleNamespace(
                    transcript=SimpleNamespace(
                        transcript_id="mtr_syntheticeval0001", character_count=len(store.text)
                    ),
                    transcript_text=store.text,
                ),
            )
        )


@dataclass(frozen=True)
class EvalResult:
    record: PrepGradeRecord
    counts: Mapping[str, int]
    calls: int
    verdicts: Mapping[int, str]
    confidences: Mapping[int, float]
    recall: float
    false_positive_rate: float
    topic_mislabels: int
    genuine_topics_found: int


def run_eval(fixture: Fixture, *, max_calls: int = 90) -> EvalResult:
    store = _Store(fixture.text)

    @contextmanager
    def unit_of_work() -> Iterator[_Uow]:
        yield _Uow(store)

    judge = ScriptedJudge()
    sweep = PrepGradingSweep(
        unit_of_work=unit_of_work,  # type: ignore[arg-type]
        model=judge,
        judge_model=JUDGE,
        budget=PrepGradingBudget(
            max_calls=max_calls,
            daytime_max_calls=0,
            max_seconds=900,
            window=(time(20), time(6)),
            zone=ZoneInfo("America/New_York"),
            deadline=timedelta(hours=72),
        ),
        clock=lambda: NOW,
    )
    report = sweep.sweep("prn_syntheticeval")
    assert store.graded, report.counts
    record = store.graded[0]
    by_id = {f"pitm_syntheticeval{o:04d}": o for o, *_rest in ITEMS}
    verdicts = {by_id[str(v["item_id"])]: str(v["verdict"]) for v in record.verdicts}
    confidences = {by_id[str(v["item_id"])]: float(v["confidence"]) for v in record.verdicts}
    discussed = [o for o, *_r, truth in ITEMS if truth == "discussed"]
    absent = [o for o, *_r, truth in ITEMS if truth == "absent"]
    hit = sum(1 for o in discussed if verdicts[o] != "not_covered")
    false = sum(1 for o in absent if verdicts[o] != "not_covered")
    item_seconds = set().union(*fixture.truth_seconds.values())
    mislabels = genuine = 0
    for topic in record.unanticipated:
        seconds = {int(span["start_seconds"]) for span in topic["spans"]}
        if seconds & item_seconds:
            mislabels += 1
        if any(seconds & found for found in fixture.unplanned_seconds.values()):
            genuine += 1
    return EvalResult(
        record=record,
        counts=dict(record.counts),
        calls=len(judge.calls),
        verdicts=verdicts,
        confidences=confidences,
        recall=round(hit / len(discussed), 4),
        false_positive_rate=round(false / len(absent), 4),
        topic_mislabels=mislabels,
        genuine_topics_found=genuine,
    )


# ------------------------------------------------------------------------ tests


def test_the_fixture_places_each_case_where_it_says() -> None:
    fixture = build_fixture()
    assert len(fixture.chunk_lines) == 15
    chunk_of = {
        index: number
        for number, (first, last) in enumerate(fixture.chunk_lines)
        for index in range(first, last + 1)
    }

    def chunks(ordinal: int) -> set[int]:
        return {chunk_of[s // STEP_SECONDS] for s in fixture.truth_seconds[ordinal]}

    # The split items straddle a boundary, two lines each side.
    assert chunks(8) == {4, 5}
    assert chunks(9) == {9, 10}
    # The brief items sit in one chunk, two lines each.
    for ordinal in (5, 6, 7):
        assert len(chunks(ordinal)) == 1
        assert len(fixture.truth_seconds[ordinal]) == 2
    assert chunks(1) == {1, 13}  # discussed in chunk 1, recapped in chunk 13


#: Gate A, measured at 0b81eb2e0 (`prep-grade-v1`, this fixture and judge): 15
#: calls; recall 4/9 (every brief and split item missed); false positives 2/3
#: (items 10 and 11, each credited `covered` at confidence 0.35 from one
#: collision line, over chunks that answered `not_covered` at 0.8); 6 topic
#: mislabels (the five missed items and item 1's late recap); both genuine
#: topics found. Kept as figures: v1 is no longer the code's version.
V1_BASELINE: Final = {"calls": 15, "recall": 0.4444, "fpr": 0.6667, "mislabels": 6}


def test_v2_recovers_brief_and_split_items_and_drops_collisions() -> None:
    """Gates B-D together: the figures the report quotes. JUDGEFIX2: unchanged
    under `prep-grade-v3` (no utterance here is longer than a chunk)."""
    result = run_eval(build_fixture())
    assert result.record.prompt_version == GRADE_PROMPT_VERSION == "prep-grade-v3"
    assert result.counts["utterances_split"] == result.counts["chars_cut"] == 0
    # B: five second looks (the five items the map left not_covered with a
    # supporting line), within the eight reserved: 20 calls, not 15 x n.
    assert result.calls == 20
    assert result.counts["second_look_calls"] == 5
    assert result.recall == 1.0
    assert result.recall > V1_BASELINE["recall"]
    # C: the two collision verdicts fail the support check.
    assert result.counts["support_failed"] == 2
    assert result.false_positive_rate == 0.0
    assert result.verdicts[10] == result.verdicts[11] == result.verdicts[12] == "not_covered"
    # D: no item comes back as an unanticipated topic; the genuine ones stay.
    assert result.topic_mislabels == 0
    assert result.genuine_topics_found == 2
    assert len(result.record.unanticipated) == 2
    # The split items' spans are on both sides of their chunk boundary.
    by_ordinal = {
        int(str(v["item_id"])[-4:]): {int(s["start_seconds"]) for s in v["spans"]}
        for v in result.record.verdicts
    }
    fixture = build_fixture()
    assert by_ordinal[8] == fixture.truth_seconds[8]
    assert by_ordinal[9] == fixture.truth_seconds[9]


def test_without_second_looks_the_support_check_and_topic_match_still_hold() -> None:
    """An allowance with no room past the map reserves no second look (15 calls,
    as v1): recall stays v1's, but C and D alone remove every false positive and
    every mislabel -- here the topic match by item text does all of D's work
    (six distinct topics), since no second look cites the missed items' stamps."""
    result = run_eval(build_fixture(), max_calls=15)
    assert result.calls == 15
    assert result.counts["second_look_calls"] == 0
    assert result.recall == V1_BASELINE["recall"]
    assert result.false_positive_rate == 0.0
    assert result.counts["support_failed"] == 2
    assert result.topic_mislabels == 0
    assert result.counts["topics_matched_to_items"] == 6
    assert result.genuine_topics_found == 2


def test_second_looks_never_push_a_run_over_the_largest_allowance() -> None:
    from my_pa.application.prep_grading import second_look_allowance

    assert second_look_allowance(15, 12, 90) == 8  # the cap
    assert second_look_allowance(15, 3, 90) == 3  # one per item
    assert second_look_allowance(86, 12, 90) == 4  # what the allowance leaves
    assert second_look_allowance(90, 12, 90) == 0
    assert second_look_allowance(120, 12, 90) == 0  # over budget on the map alone

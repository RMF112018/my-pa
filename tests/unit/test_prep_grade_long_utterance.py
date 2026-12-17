"""JUDGEFIX2: a transcript whose content sits mostly in ONE long, single-stamp utterance.

Synthetic only: every title and sentence here is invented. A few short
utterances open the meeting; then one utterance of 30,000+ code points under a
single stamp carries most of the discussion (a transcript block the source
stamped once). `chunk_transcript` makes such an utterance a chunk of its own,
and `prep-grade-v2` cut that chunk at `MAX_GRADE_CHUNK_CHARACTERS`, so every
item discussed past its first 4,500 code points was never shown to the judge,
and the second look (built from the same lines) could not find it either.

`prep-grade-v3` splits an oversized utterance into overlapping sub-chunks on
line, then sentence, then word boundaries, each within the bound and each
headed by the utterance's own stamp, so a cited stamp stays valid; the loss
that remains possible (the 60-chunk cap, the read limit) is counted
(`utterances_split`, `chars_cut`).

**The fake judge** reads closely and never guesses: a line of its excerpt with
two of an item's words is evidence, cited by the last stamp seen above it in
the excerpt (a line with no stamp above it in view cannot be cited). It is
the mechanics under test, not a model.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from itertools import pairwise
from types import SimpleNamespace
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest

from my_pa.application import prep_grading as prep_grading_module
from my_pa.application.prep_grading import PrepGradingBudget, PrepGradingSweep, grading_chunks
from my_pa.contracts.local_model import JudgeRequest, JudgeResult
from my_pa.contracts.ports import PrepGradeRecord
from my_pa.domain.meeting.prep_review import (
    GRADE_PROMPT_VERSION,
    MAX_GRADE_CHUNK_CHARACTERS,
    MAX_GRADE_CHUNKS,
    SPLIT_OVERLAP_SEGMENTS,
    split_utterance,
    stamp_of,
    transcript_stamps,
)

NOW: Final = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)  # 21:00 New York: off-hours
JUDGE: Final = "judge:long"
LONG_STAMP: Final = 12 * 60 + 31  # the one stamp of the long block

#: (ordinal, kind, title, where): where is `short`, a code-point offset into the
#: long block's body, or `absent`.
ITEMS: Final[tuple[tuple[int, str, str, str | int], ...]] = (
    (1, "action", "Tower crane jump schedule", "short"),
    (2, "decision", "Elevator cab finish selection", 1_200),
    (3, "topic", "Loading dock canopy steel", 7_000),
    (4, "action", "Fire pump acceptance test", 13_500),
    (5, "decision", "Stair pressurization fan submittal", 19_000),
    (6, "topic", "Roof drain relocation", 25_000),
    (7, "action", "Temporary power cutover", 31_000),
    (8, "action", "Generator fuel tank permit", "absent"),
)
#: Each discussed item's sentences in the long block (two of its words each).
SENTENCES: Final = {
    1: "The tower crane jump is set for Thursday and the jump schedule holds.",
    2: "We picked the elevator cab finish and the cab selection is the walnut panel.",
    3: "The loading dock canopy steel arrives Monday and the canopy steel is primed.",
    4: "The fire pump acceptance test is booked and the pump test needs the marshal.",
    5: "The stair pressurization fan submittal came back and the fan submittal resubmits.",
    6: "The roof drain relocation clears the curb and the drain moves two feet north.",
    7: "Temporary power cutover is Saturday and the power cutover needs the utility.",
}
FILLER: Final = (
    "Agreed, we can move on to the next point on the list.",
    "Can everyone still hear me clearly on the call?",
    "Let me share my screen for a second to show it.",
    "Thanks, that really helps a lot with the sequencing.",
    "I will follow up offline with the team on that one.",
    "Sounds good to me, nothing more to add on my side.",
    "Give me one minute to find the right page here.",
    "Right, noted, we will keep that in the minutes.",
)
SENTENCES_PER_LINE: Final = 6

_ITEM_LINE: Final = re.compile(r"^(\d+)\. \[[^\]]*\] (.*)$")
_HEAD: Final = re.compile(r"^\[(\d\d:\d\d:\d\d)\]")
_WORD: Final = re.compile(r"[a-z0-9]+")
_SMALL: Final = frozenset({"the", "and", "for", "test"})


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.casefold()) if len(w) >= 3 and w not in _SMALL}


# ------------------------------------------------------------------ the fixture


@dataclass(frozen=True)
class Fixture:
    text: str
    items: tuple[tuple[int, str, str, str | int], ...]
    #: The long block's body, as placed (without its head).
    body: str
    #: Ordinal -> code-point offset of its sentence in `body`.
    placed: Mapping[int, int]


def build_fixture(
    *, one_line: bool = False, body_chars: int = 34_000, items: Sequence[Any] = ITEMS
) -> Fixture:
    """Short opening utterances, then one long single-stamp block.

    The block's body is filler sentences (six to a continuation line, or all on
    the stamp's own line with `one_line`), with each discussed item's sentence
    placed at its offset.
    """
    sentences: list[str] = []
    size = 0
    placed: dict[int, int] = {}
    wanted = sorted((where, ordinal) for ordinal, _k, _t, where in items if isinstance(where, int))
    index = 0
    while size < body_chars:
        if wanted and size >= wanted[0][0]:
            ordinal = wanted.pop(0)[1]
            sentence = SENTENCES[ordinal]
            placed[ordinal] = size
        else:
            sentence = FILLER[index % len(FILLER)]
            index += 1
        sentences.append(sentence)
        size += len(sentence) + 1
    for _where, ordinal in wanted:  # past the end: placed last
        placed[ordinal] = size
        sentences.append(SENTENCES[ordinal])
    if one_line:
        body = " ".join(sentences)
    else:
        body = "\n".join(
            " ".join(sentences[start : start + SENTENCES_PER_LINE])
            for start in range(0, len(sentences), SENTENCES_PER_LINE)
        )
    opening = [
        (0, "Speaker A: good morning, let us start"),
        (20, f"Speaker B: {SENTENCES[1]}"),
        (40, "Speaker A: thanks, anything else before the long update"),
        (60, "Speaker C: nothing from me"),
    ]
    header = "---\nformat: timestamped_md_v1\n---\n"
    text = (
        header
        + "".join(f"[{stamp_of(s)}] {line}\n" for s, line in opening)
        + f"[{stamp_of(LONG_STAMP)}] Speaker D: {body}\n"
        + f"[{stamp_of(LONG_STAMP + 900)}] Speaker A: okay, that is time, thanks all\n"
    )
    return Fixture(text=text, items=tuple(items), body=body, placed=placed)


# --------------------------------------------------------------- the fake judge


@dataclass
class ReadingJudge:
    """The fake judge (module doc).

    `blind` items are answered `not_covered` in a map judgement (several items
    asked); a second look (one item asked) reads them. `claimed` items are
    answered `covered`, citing the first stamp in view, whatever the excerpt
    says. `also_cites` is appended to every covered item's stamps.
    """

    calls: list[JudgeRequest] = field(default_factory=list)
    blind: frozenset[int] = frozenset()
    claimed: frozenset[int] = frozenset()
    also_cites: str | None = None

    def available(self, *, fresh: bool = False) -> bool:
        return True

    def judge(self, request: JudgeRequest) -> JudgeResult:
        assert len(request.user) + len(request.system) <= request.max_input_chars
        self.calls.append(request)
        user = request.user
        block = user.split("<prep_items>\n", 1)[1].split("\n</prep_items>", 1)[0]
        excerpt = user.split("<excerpt>\n", 1)[1].rsplit("\n</excerpt>", 1)[0]
        stamped: list[tuple[str, str]] = []
        stamp: str | None = None
        for line in excerpt.splitlines():
            head = _HEAD.match(line.strip())
            if head is not None:
                stamp = head.group(1)
            if stamp is not None:
                stamped.append((stamp, line))
        answers: list[dict[str, object]] = []
        entries = block.splitlines()
        for entry in entries:
            found = _ITEM_LINE.match(entry)
            assert found is not None
            ordinal, terms = int(found.group(1)), _words(found.group(2))
            hits = sorted({s for s, line in stamped if len(_words(line) & terms) >= 2})
            if ordinal in self.blind and len(entries) > 1:
                hits = []
            if ordinal in self.claimed and stamped:
                hits = [stamped[0][0]]
            if hits and self.also_cites is not None:
                hits = [*hits, self.also_cites]
            answers.append(
                {
                    "ordinal": ordinal,
                    "verdict": "covered" if hits else "not_covered",
                    "stamps": hits[:5],
                    "confidence": 0.9 if hits else 0.8,
                }
            )
        return JudgeResult(
            output={"items": answers, "topics": []},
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
    items: tuple[tuple[int, str, str, str | int], ...]
    character_count: int
    graded: list[PrepGradeRecord] = field(default_factory=list)
    failures: list[Any] = field(default_factory=list)


class _Reviews:
    def __init__(self, store: _Store) -> None:
        self.store = store

    def reopen_over_budget(self, *_a: Any, **_k: Any) -> int:  # noqa: ANN401
        return 0

    def review_candidates(self, *_a: Any, **_k: Any) -> list[Any]:  # noqa: ANN401
        return [
            SimpleNamespace(
                run_id="prun_syntheticlong0001",
                meeting_id="mtg_syntheticlong0001",
                transcript_id="mtr_syntheticlong0001",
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

    def record_grading_failure(self, _principal: str, record: Any, **_k: Any) -> bool:  # noqa: ANN401
        self.store.failures.append(record)
        return True


class _Uow:
    def __init__(self, store: _Store) -> None:
        self.prep_reviews = _Reviews(store)
        self.meeting_prep = SimpleNamespace(
            list_items=lambda *_a, **_k: tuple(
                SimpleNamespace(
                    item_id=f"pitm_syntheticlong{ordinal:04d}",
                    ordinal=ordinal,
                    kind=kind,
                    title=title,
                    expected_discussion=True,
                )
                for ordinal, kind, title, _where in store.items
            )
        )
        self.meetings = SimpleNamespace(
            read_record_heads=lambda *_a, **_k: (
                SimpleNamespace(
                    transcript=SimpleNamespace(
                        transcript_id="mtr_syntheticlong0001",
                        character_count=store.character_count,
                    ),
                    transcript_text=store.text,
                ),
            )
        )


@dataclass(frozen=True)
class Result:
    record: PrepGradeRecord | None
    report: Mapping[str, int]
    calls: list[JudgeRequest]
    verdicts: Mapping[int, str]
    spans: Mapping[int, frozenset[int]]
    recall: float
    failures: list[Any]


def run(
    fixture: Fixture,
    *,
    max_calls: int = 90,
    character_count: int | None = None,
    judge: ReadingJudge | None = None,
) -> Result:
    store = _Store(
        fixture.text,
        fixture.items,
        len(fixture.text) if character_count is None else character_count,
    )

    @contextmanager
    def unit_of_work() -> Iterator[_Uow]:
        yield _Uow(store)

    judge = judge or ReadingJudge()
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
    report = sweep.sweep("prn_syntheticlong")
    if not store.graded:
        return Result(None, dict(report.counts), judge.calls, {}, {}, 0.0, store.failures)
    record = store.graded[0]
    verdicts = {int(str(v["item_id"])[-4:]): str(v["verdict"]) for v in record.verdicts}
    spans = {
        int(str(v["item_id"])[-4:]): frozenset(int(s["start_seconds"]) for s in v["spans"])
        for v in record.verdicts
    }
    discussed = [o for o, _k, _t, where in fixture.items if where != "absent"]
    hit = sum(1 for o in discussed if verdicts[o] != "not_covered")
    return Result(
        record,
        dict(report.counts),
        judge.calls,
        verdicts,
        spans,
        round(hit / len(discussed), 4),
        store.failures,
    )


# ------------------------------------------------------------------------ tests

#: Gate A, measured at de94b0fc3 (`prep-grade-v2`, this fixture and judge, both
#: shapes): 3 chunks (the opening, the long block cut at 4,500 code points, the
#: closing line), 3 calls, no second look; recall 2/7 (items 3-7, placed past
#: the cut, never shown); 29,595 of the transcript's 34,392 code points never
#: shown, and `truncated` 0: nothing counted the loss. Kept as figures: v2 is
#: no longer the code's version.
V2_BASELINE: Final = {"chunks": 3, "calls": 3, "recall": 0.2857, "unseen": 29_595}


def _body_parts(fixture: Fixture) -> list[Any]:
    return [c for c in grading_chunks(fixture.text).chunks if c.utterances == {LONG_STAMP}]


@pytest.mark.parametrize("one_line", [False, True], ids=["lines", "one-line"])
def test_v3_shows_the_whole_long_utterance_to_the_judge(one_line: bool) -> None:
    fixture = build_fixture(one_line=one_line)
    assert len(fixture.text) == 34_392  # the Gate A transcript
    result = run(fixture)
    assert result.record is not None
    assert result.record.prompt_version == GRADE_PROMPT_VERSION == "prep-grade-v3"
    assert result.recall == 1.0 > V2_BASELINE["recall"]
    assert result.verdicts[8] == "not_covered"  # absent stays absent
    assert result.spans[1] == {20}
    for ordinal in range(2, 8):
        assert result.spans[ordinal] == {LONG_STAMP}  # the block's one stamp
    counts = result.record.counts
    assert (counts["utterances_split"], counts["chars_cut"], counts["truncated"]) == (1, 0, 0)
    assert counts["spans_dropped"] == counts["support_failed"] == 0
    # Eight parts plus the opening and the closing chunk: 10 calls, one group.
    assert (counts["chunks"], len(result.calls)) == (10, 10)
    assert (result.report["utterances_split"], result.report["chars_cut"]) == (1, 0)


@pytest.mark.parametrize("one_line", [False, True], ids=["lines", "one-line"])
def test_every_part_fits_is_stamped_and_the_parts_cover_the_utterance(one_line: bool) -> None:
    fixture = build_fixture(one_line=one_line)
    parts = _body_parts(fixture)
    assert len(parts) == 8
    head = f"[{stamp_of(LONG_STAMP)}]"
    for index, part in enumerate(parts):
        assert len(part.text) <= MAX_GRADE_CHUNK_CHARACTERS
        # Its one stamp is the utterance's: a stamp cited from it is valid.
        assert transcript_stamps(part.text) == {LONG_STAMP}
        assert part.text.startswith(head if index == 0 else f"{head} (continued) ")
    # Every sentence of the body is shown whole in some part.
    sentences = re.findall(r"[^.?!]+[.?!]", fixture.body)
    shown = "\n".join(part.text for part in parts)
    assert all(sentence.strip() in shown for sentence in sentences)


def test_split_cuts_on_sentence_ends_and_overlaps_two_sentences() -> None:
    sentences = [f"Sentence {n} says something about part {n % 7} here." for n in range(400)]
    text = "[00:12:31] Speaker D: " + " ".join(sentences)
    parts = split_utterance(text, 1_000)
    assert parts[0][0] == 0 and parts[-1][1] == len(text)
    for (start, end), (next_start, next_end) in pairwise(parts):
        assert end - start <= 1_000
        assert text[end - 1] == " " and text[end - 2] == "."  # after a sentence end
        assert text[next_start - 1] == " "  # a part starts at a sentence
        assert next_start < end < next_end  # overlapping, moving forward
        # The overlap is the last two sentences of the part before.
        assert text[next_start:end].count(".") == SPLIT_OVERLAP_SEGMENTS
    # So any two neighbouring sentences are read together in some part.
    for first, second in pairwise(sentences):
        pair = f"{first} {second}"
        assert any(pair in text[start:end] for start, end in parts)


def test_split_falls_back_to_words_never_inside_one() -> None:
    text = "[00:00:05] Speaker A: " + " ".join(f"word{n}" for n in range(3_000))  # no sentence
    parts = split_utterance(text, 700)
    for start, end in parts:
        assert end - start <= 700
        assert end == len(text) or text[end - 1] == " "
        assert start == 0 or text[start - 1] == " "
    assert parts[-1][1] == len(text)
    # One word longer than a part is the only thing ever cut inside a word.
    assert split_utterance("x" * 50, 20) == ((0, 20), (20, 40), (40, 50))
    assert split_utterance("short. text", 100) == ((0, 11),)
    with pytest.raises(ValueError, match="positive"):
        split_utterance("x", 0)


def test_a_stamp_from_any_part_is_valid_and_any_other_is_dropped() -> None:
    """Span validation: each part's one utterance is the long block's stamp; a
    stamp of the transcript the part does not hold is invented for that part."""
    judge = ReadingJudge(also_cites=stamp_of(20))
    result = run(build_fixture(), judge=judge)
    assert result.record is not None
    for ordinal in range(2, 8):
        assert result.spans[ordinal] == {LONG_STAMP}
    assert result.spans[1] == {20}  # where 00:00:20 is an utterance of the chunk
    # Dropped once per covered answer from a chunk without 00:00:20.
    assert result.record.counts["spans_dropped"] > 0


def test_the_support_check_reads_the_part_the_judge_was_shown() -> None:
    """A part's stamp is the whole block's: checked against every part (the
    stamp's union), a claim from any part would pass. v3 checks the part shown."""
    fixture = build_fixture()
    shown = sum(1 for c in grading_chunks(fixture.text).chunks if SENTENCES[3] in c.text)
    assert shown in (1, 2)  # in one part, or in an overlap too
    result = run(fixture, judge=ReadingJudge(claimed=frozenset({3})))
    assert result.record is not None
    assert result.verdicts[3] == "covered" and result.spans[3] == {LONG_STAMP}
    # Every claim from a chunk not showing the item's sentence fails support.
    assert result.record.counts["support_failed"] == 10 - shown


def test_the_second_look_reads_a_tail_part_of_the_long_utterance() -> None:
    """Items the map misses (the judge is blind to them among many) are found by
    the second look, whose excerpt is the part that holds them, far past v2's cut."""
    judge = ReadingJudge(blind=frozenset({6, 7}))
    result = run(build_fixture(), judge=judge)
    assert result.record is not None
    assert result.record.counts["second_look_calls"] == 2
    assert result.recall == 1.0
    assert result.spans[6] == result.spans[7] == {LONG_STAMP}
    looks = [c for c in judge.calls if len(re.findall(r"^\d+\. \[", c.user, re.M)) == 1]
    assert len(looks) == 2
    for call, ordinal in zip(looks, (6, 7), strict=True):
        excerpt = call.user.split("<excerpt>\n", 1)[1]
        assert SENTENCES[ordinal] in excerpt
        assert len(excerpt) <= MAX_GRADE_CHUNK_CHARACTERS + len("\n</excerpt>")


def test_the_chunk_cap_cut_is_counted() -> None:
    """Past `MAX_GRADE_CHUNKS` the rest is cut, and counted: `truncated`, `chars_cut`."""
    fixture = build_fixture(body_chars=300_000, items=ITEMS[:1] + ITEMS[-1:])
    cut = grading_chunks(fixture.text)
    assert len(cut.chunks) == MAX_GRADE_CHUNKS and cut.truncated
    assert cut.utterances_split == 1
    # The opening chunk, then 59 of the block's parts; the rest of the block
    # and the closing utterance are cut.
    start = fixture.text.index(f"[{stamp_of(LONG_STAMP)}]")
    closing = f"[{stamp_of(LONG_STAMP + 900)}]"
    end = fixture.text.index(closing)
    block = fixture.text[start:end].rstrip()
    room = MAX_GRADE_CHUNK_CHARACTERS - len(f"[{stamp_of(LONG_STAMP)}] (continued) ")
    parts = split_utterance(block, room)
    closing_line = fixture.text[end:].rstrip()
    assert cut.chars_cut == len(block) - parts[MAX_GRADE_CHUNKS - 2][1] + len(closing_line)
    assert cut.chars_cut > 40_000


def test_a_transcript_past_the_read_is_counted() -> None:
    fixture = build_fixture()
    result = run(fixture, character_count=len(fixture.text) + 1_234)
    assert result.record is not None
    counts = result.record.counts
    assert (counts["truncated"], counts["chars_cut"]) == (1, 1_234)


def test_more_parts_than_the_allowance_is_over_budget_as_before() -> None:
    """The split costs calls; the existing all-or-nothing accounting applies."""
    result = run(build_fixture(), max_calls=8)
    assert result.record is None and result.calls == []
    (failure,) = result.failures
    assert (failure.failure_reason, failure.calls_needed) == ("over_budget", 10)
    assert result.report["runs_over_budget"] == 1


def test_the_v2_cut_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove-red support: the old cut (`excerpt[:MAX_GRADE_CHUNK_CHARACTERS]`)
    reproduces Gate A's figures through the same sweep."""
    from my_pa.domain.search.semantic_sources import chunk_transcript

    def v2_cut(text: str) -> prep_grading_module.GradingCut:
        chunks = []
        for excerpt, _locator in chunk_transcript(text, limit=MAX_GRADE_CHUNK_CHARACTERS):
            piece = excerpt[:MAX_GRADE_CHUNK_CHARACTERS]
            chunks.append(prep_grading_module._Chunk(piece, transcript_stamps(piece)))
        return prep_grading_module.GradingCut(tuple(chunks), False, 0, 0)

    monkeypatch.setattr(prep_grading_module, "grading_chunks", v2_cut)
    fixture = build_fixture()
    result = run(fixture)
    assert result.record is not None
    shown = sum(len(c.text) for c in v2_cut(fixture.text).chunks)
    assert len(fixture.text) - shown == V2_BASELINE["unseen"]
    assert (len(result.calls), result.recall) == (V2_BASELINE["calls"], V2_BASELINE["recall"])
    assert result.record.counts["second_look_calls"] == 0

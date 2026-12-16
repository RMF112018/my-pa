"""PREPLOOP WP4: the grading domain -- spans, grades, sealing, reconciliation, metrics.

Pure functions, no database: AC4.1 (a span naming no utterance of the
transcript is refused), the local judge's invented stamps dropped and counted
and never stored, the sealing rule (AC4.2), the reconciliation (settled,
disputed, single grader, ruled) and the metric arithmetic. Every id, title and
line here is synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest

from my_pa.domain.meeting.prep_review import (
    MAX_GRADE_CHUNK_CHARACTERS,
    MAX_GRADE_INPUT_CHARACTERS,
    GradeField,
    GradeInvalidError,
    GraderKind,
    GradeSubmission,
    ItemRef,
    ItemVerdict,
    LocalGradeDraft,
    Span,
    StoredGrade,
    Unanticipated,
    Verdict,
    dispute_evidence,
    grade_items_prompt,
    grade_system_prompt,
    grade_user_prompt,
    group_items,
    is_unsealed,
    item_groups_fit,
    local_useful,
    metrics,
    parse_grade_output,
    reconcile,
    reduce_local_grade,
    second_looks,
    supports,
    terms_of,
    transcript_stamps,
)

TRANSCRIPT: Final = (
    "---\nformat: timestamped_md_v1\n---\n"
    "[00:00:05] Speaker A: opening\n"
    "[00:01:10] Speaker B: submittal 03 30 00 is pending\n"
    "[00:02:20] Speaker A: the crane pad decision is pending\n"
)
STAMPS: Final = transcript_stamps(TRANSCRIPT)
A, B, C = "pitm_syntheticitem0001", "pitm_syntheticitem0002", "pitm_syntheticitem0003"
ITEMS: Final = (ItemRef(A, 1, True), ItemRef(B, 2, True), ItemRef(C, 3, False))
DEADLINE: Final = timedelta(hours=72)
T0: Final = datetime(2026, 12, 7, 12, tzinfo=UTC)


def _grade(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
    grade: dict[str, Any] = {
        "verdicts": [
            {"item_id": A, "verdict": "covered", "spans": [{"start": "00:01:10"}]},
            {
                "item_id": B,
                "verdict": "partial",
                "spans": [{"start": "00:00:05", "end": "00:02:20"}],
                "confidence": 0.4,
            },
            {"item_id": C, "verdict": "not_covered"},
        ],
        "unanticipated": [{"topic": "Crane pad", "spans": [{"start": "[00:02:20]"}]}],
        "useful": 4,
        "useful_reasons": ["synthetic reason"],
    }
    grade.update(changes)
    return grade


def _build(grade: dict[str, Any]) -> GradeSubmission:
    return GradeSubmission.build(**grade, items=ITEMS, stamps=STAMPS)


def test_the_transcript_stamps_are_its_utterance_lines() -> None:
    assert frozenset({5, 70, 140}) == STAMPS


def test_a_valid_grade_is_built_in_item_order_with_its_spans() -> None:
    built = _build(_grade())
    assert [v.item_id for v in built.verdicts] == [A, B, C]
    assert built.verdicts[1].spans == (Span(5, 140),)
    assert built.verdicts[0].confidence == 1.0
    assert built.unanticipated[0].importance.value == "medium"
    assert built.content_sha256 == _build(_grade()).content_sha256


@pytest.mark.parametrize(
    ("change", "field"),
    [
        # AC4.1: a span naming no utterance line of the transcript.
        ({"start": "00:00:06"}, GradeField.SPAN),
        ({"start": "00:01:10", "end": "00:09:59"}, GradeField.SPAN),
        ({"start": "00:02:20", "end": "00:00:05"}, GradeField.SPAN),
        ({"start": "soon"}, GradeField.SPAN),
        ({"start": "00:01:10", "speaker": "B"}, GradeField.SPAN),
    ],
)
def test_a_span_outside_the_transcript_is_refused(
    change: dict[str, str], field: GradeField
) -> None:
    grade = _grade()
    grade["verdicts"][0]["spans"] = [change]
    with pytest.raises(GradeInvalidError) as refusal:
        _build(grade)
    assert refusal.value.field is field


def test_an_unanticipated_span_outside_the_transcript_is_refused() -> None:
    grade = _grade(unanticipated=[{"topic": "x", "spans": [{"start": "01:00:00"}]}])
    with pytest.raises(GradeInvalidError) as refusal:
        _build(grade)
    assert refusal.value.field is GradeField.SPAN


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda g: g["verdicts"].pop(), GradeField.VERDICTS),
        (lambda g: g["verdicts"].append(dict(g["verdicts"][0])), GradeField.VERDICTS),
        (lambda g: g["verdicts"][0].update(item_id="pitm_notofthisrun001"), GradeField.ITEM_ID),
        (lambda g: g["verdicts"][0].update(verdict="maybe"), GradeField.VERDICT),
        (lambda g: g["verdicts"][0].update(spans=[]), GradeField.SPAN),
        (lambda g: g["verdicts"][2].update(spans=[{"start": "00:00:05"}]), GradeField.SPAN),
        (lambda g: g["verdicts"][0].update(confidence=1.5), GradeField.CONFIDENCE),
        (lambda g: g.update(useful=6), GradeField.USEFUL),
        (lambda g: g.update(useful=True), GradeField.USEFUL),
        (lambda g: g.update(useful_reasons=[]), GradeField.USEFUL_REASONS),
        (lambda g: g.update(unanticipated=[{"topic": " ", "spans": []}]), GradeField.TOPIC),
    ],
)
def test_a_malformed_grade_names_its_field(mutate: Any, field: GradeField) -> None:  # noqa: ANN401
    grade = _grade()
    mutate(grade)
    with pytest.raises(GradeInvalidError) as refusal:
        _build(grade)
    assert refusal.value.field is field


# ------------------------------------------------------------------ the local judge


def test_an_invented_stamp_is_dropped_counted_and_never_stored() -> None:
    draft = LocalGradeDraft(ordinals={1: A, 2: B, 3: C})
    parse_grade_output(
        {
            "items": [
                {"ordinal": 1, "verdict": "covered", "stamps": ["00:01:10", "00:00:59"]},
                {"ordinal": 2, "verdict": "partial", "stamps": ["09:09:09"]},
                {"ordinal": 9, "verdict": "covered", "stamps": ["00:00:05"]},
            ],
            "topics": [
                {"topic": "Crane pad", "stamp": "00:02:20", "importance": "high"},
                {"topic": "Invented", "stamp": "00:03:33"},
                {"topic": "Submittal", "stamp": "00:01:10", "matches_ordinal": 1},
            ],
        },
        draft,
        group=[1, 2, 3],
        utterances=STAMPS,
        with_topics=True,
    )
    assert draft.spans_dropped == 3
    assert draft.unsupported_verdicts == 1  # item 2 lost its only span
    verdicts, unanticipated = reduce_local_grade(draft)
    assert [(v.verdict, v.spans) for v in verdicts] == [
        (Verdict.COVERED, (Span(70, 70),)),
        (Verdict.NOT_COVERED, ()),
        (Verdict.NOT_COVERED, ()),
    ]
    stored = [s for v in verdicts for s in v.spans] + [s for u in unanticipated for s in u.spans]
    assert all(span.start_seconds in STAMPS for span in stored)
    # Unanticipated = the chunk topics minus those matched to an item.
    assert [u.topic for u in unanticipated] == ["Crane pad"]


def test_the_reduce_keeps_each_items_best_verdict_over_the_chunks() -> None:
    draft = LocalGradeDraft(ordinals={1: A})
    for verdict, stamp in (
        ("partial", "00:00:05"),
        ("covered", "00:02:20"),
        ("partial", "00:01:10"),
    ):
        parse_grade_output(
            {"items": [{"ordinal": 1, "verdict": verdict, "stamps": [stamp]}], "topics": []},
            draft,
            group=[1],
            utterances=STAMPS,
            with_topics=False,
        )
    (verdict,), _ = reduce_local_grade(draft)
    assert (verdict.verdict, verdict.spans) == (Verdict.COVERED, (Span(140, 140),))


def test_the_prompt_bound_holds_for_any_group_and_chunk() -> None:
    assert item_groups_fit()
    items = [(n, "rfi", "x" * 300) for n in range(1, 41)]
    for group in group_items(items):
        block = grade_items_prompt(group)
        prompt = grade_system_prompt() + grade_user_prompt("t" * 500, block, "e" * 4500)
        assert len(prompt) <= MAX_GRADE_INPUT_CHARACTERS
    assert sum(len(g) for g in group_items(items)) == 40


def test_the_local_usefulness_follows_its_rule() -> None:
    verdicts = (
        ItemVerdict(A, Verdict.COVERED, (Span(5, 5),), 1.0),
        ItemVerdict(B, Verdict.PARTIAL, (Span(70, 70),), 1.0),
        ItemVerdict(C, Verdict.NOT_COVERED, (), 1.0),
    )
    # precision (1 + 0.5) / 2 = 0.75, recall 2 / (2 + 2) = 0.5: 1 + round(4 x 0.625) = 4.
    useful, reasons = local_useful(ITEMS, verdicts, 2)
    assert useful == 4
    assert reasons[0].startswith("prep_grade_useful_v1: precision 0.75")


# ------------------------------------------------------------------- metrics


def test_the_metric_arithmetic() -> None:
    """precision = (covered + 1/2 partial) / expected; recall = anticipated / discussed."""
    found = metrics(
        ITEMS,
        {A: Verdict.COVERED, B: Verdict.PARTIAL, C: Verdict.COVERED},
        unanticipated=1,
        useful=3.5,
    )
    assert found["precision"] == 0.75  # (1 + 0.5) / 2 expected
    assert found["recall"] == 0.75  # 3 anticipated / (3 + 1)
    assert found["usefulness"] == 3.5
    nothing = metrics(
        [ItemRef(C, 1, False)], {C: Verdict.NOT_COVERED}, unanticipated=0, useful=None
    )
    assert (nothing["precision"], nothing["recall"]) == (None, None)


# --------------------------------------------------------- sealing and reconciliation


def _stored(
    kind: GraderKind,
    verdicts: dict[str, Verdict],
    *,
    useful: int,
    at: datetime = T0,
    topics: int = 0,
    transcript: str = "mtr_synthetic0001",
    grade_id: str | None = None,
) -> StoredGrade:
    return StoredGrade(
        grade_id=grade_id or f"pgrd_synthetic{kind.value.replace('_', '')}",
        grader_kind=kind,
        grader_platform=None if kind is GraderKind.LOCAL_JUDGE else "chatgpt",
        verdicts=tuple(ItemVerdict(i, v, (), 1.0) for i, v in verdicts.items()),
        unanticipated=tuple(
            Unanticipated(f"topic {n}", (Span(5, 5),), _importance()) for n in range(topics)
        ),
        useful=useful,
        created_at=at,
        transcript_id=transcript,
    )


def _importance() -> Any:  # noqa: ANN401
    from my_pa.domain.meeting.prep_review import Importance

    return Importance.HIGH


AGREED: Final = {A: Verdict.COVERED, B: Verdict.PARTIAL, C: Verdict.NOT_COVERED}


def test_one_grade_stays_sealed_until_the_deadline() -> None:
    local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4)
    assert not is_unsealed([], now=T0, deadline=DEADLINE)
    assert not is_unsealed([local], now=T0 + DEADLINE - timedelta(seconds=1), deadline=DEADLINE)
    sealed = reconcile(ITEMS, [local], ruling=None, ruling_useful=None, now=T0, deadline=DEADLINE)
    # N-1: sealed says neither whether a grade exists nor when it was written.
    assert sealed == {"rule": "prep_reconcile_v1", "state": "sealed"}
    nothing = reconcile(ITEMS, [], ruling=None, ruling_useful=None, now=T0, deadline=DEADLINE)
    assert nothing == sealed
    assert is_unsealed([local], now=T0 + DEADLINE, deadline=DEADLINE)


def test_the_deadline_with_one_grade_settles_as_single_grader() -> None:
    client = _stored(GraderKind.CLIENT, AGREED, useful=2, topics=1)
    found = reconcile(
        ITEMS, [client], ruling=None, ruling_useful=None, now=T0 + DEADLINE, deadline=DEADLINE
    )
    assert (found["state"], found["settled_by"]) == ("settled", "single_grader")
    assert found["metrics"]["precision"] == 0.75  # type: ignore[index]
    assert found["metrics"]["recall"] == 0.6667  # type: ignore[index]  # 2 / (2 + 1)


def test_two_agreeing_grades_settle() -> None:
    local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4, topics=2)
    client = _stored(GraderKind.CLIENT, AGREED, useful=3, at=T0 + timedelta(hours=1))
    found = reconcile(
        ITEMS, [local, client], ruling=None, ruling_useful=None, now=T0, deadline=DEADLINE
    )
    assert (found["state"], found["settled_by"]) == ("settled", "agreement")
    assert found["agreement"]["items_agreeing"] == 3  # type: ignore[index]
    assert found["metrics"]["usefulness"] == 3.5  # type: ignore[index]
    # The local judge's topics are the settled unanticipated list: 2 / (2 + 2).
    assert found["metrics"]["recall"] == 0.5  # type: ignore[index]


@pytest.mark.parametrize(
    ("client_verdicts", "client_useful"),
    [
        ({**AGREED, B: Verdict.COVERED}, 4),  # one item disagrees
        (AGREED, 2),  # usefulness differs by 2
    ],
)
def test_a_disagreement_is_disputed_until_the_operator_rules(
    client_verdicts: dict[str, Verdict], client_useful: int
) -> None:
    local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4)
    client = _stored(GraderKind.CLIENT, client_verdicts, useful=client_useful)
    found = reconcile(
        ITEMS, [local, client], ruling=None, ruling_useful=None, now=T0, deadline=DEADLINE
    )
    assert found["state"] == "disputed"
    assert "metrics" not in found
    ruled = reconcile(
        ITEMS,
        [local, client],
        ruling={A: Verdict.COVERED, B: Verdict.COVERED, C: Verdict.NOT_COVERED},
        ruling_useful=5,
        now=T0,
        deadline=DEADLINE,
    )
    assert (ruled["state"], ruled["settled_by"]) == ("settled", "operator_ruling")
    assert ruled["metrics"]["precision"] == 1.0  # type: ignore[index]
    assert ruled["metrics"]["usefulness"] == 5.0  # type: ignore[index]


def test_a_ruling_stands_even_when_the_grades_now_agree() -> None:
    """N-5: a grade landing after the ruling never turns it into `agreement`."""
    local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4)
    client = _stored(GraderKind.CLIENT, AGREED, useful=4)
    ruling = {A: Verdict.PARTIAL, B: Verdict.PARTIAL, C: Verdict.NOT_COVERED}
    found = reconcile(
        ITEMS, [local, client], ruling=ruling, ruling_useful=None, now=T0, deadline=DEADLINE
    )
    assert (found["state"], found["settled_by"]) == ("settled", "operator_ruling")
    assert "agreement" in found


def test_only_one_transcript_versions_grades_are_reconciled() -> None:
    """N-5 and D-1: grades pair within one version; a lone newer grade never displaces a pair."""
    disagreeing = {A: Verdict.NOT_COVERED, B: Verdict.NOT_COVERED, C: Verdict.NOT_COVERED}
    old_local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4, transcript="mtr_old00001")
    new_local = _stored(
        GraderKind.LOCAL_JUDGE,
        disagreeing,
        useful=1,
        at=T0 + timedelta(hours=1),
        transcript="mtr_new00001",
        grade_id="pgrd_syntheticnewlocal",
    )
    client = _stored(GraderKind.CLIENT, AGREED, useful=4, transcript="mtr_old00001")
    grades = [old_local, new_local, client]
    on_old = reconcile(
        ITEMS,
        grades,
        ruling=None,
        ruling_useful=None,
        now=T0 + timedelta(hours=2),
        deadline=DEADLINE,
        transcript_id="mtr_old00001",
    )
    assert (on_old["state"], on_old["settled_by"]) == ("settled", "agreement")
    on_new = reconcile(
        ITEMS,
        grades,
        ruling=None,
        ruling_useful=None,
        now=T0 + timedelta(hours=2),
        deadline=DEADLINE,
        transcript_id="mtr_new00001",
    )
    # The new version has a local grade only: the old pair still reconciles (D-1),
    # never the new local grade alone nor paired with the old client grade.
    assert (on_new["state"], on_new["settled_by"]) == ("settled", "agreement")
    assert on_new["agreement"]["useful"]["local"] == 4  # type: ignore[index]


def test_a_disputed_pair_stays_disputed_after_a_reversion() -> None:
    """D-1, the reviewer's case: disputed on T1, a T2 local grade at hour 4: still disputed."""
    disagreeing = {A: Verdict.COVERED, B: Verdict.NOT_COVERED, C: Verdict.NOT_COVERED}
    local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4, transcript="mtr_t1")
    client = _stored(GraderKind.CLIENT, disagreeing, useful=2, transcript="mtr_t1")
    newer = _stored(
        GraderKind.LOCAL_JUDGE,
        AGREED,
        useful=4,
        at=T0 + timedelta(hours=4),
        transcript="mtr_t2",
        grade_id="pgrd_syntheticnewer",
    )
    found = reconcile(
        ITEMS,
        [local, client, newer],
        ruling=None,
        ruling_useful=None,
        now=T0 + timedelta(hours=5),
        deadline=DEADLINE,
        transcript_id="mtr_t2",
    )
    assert found["state"] == "disputed"


def test_kinds_split_across_versions_stay_sealed_until_the_deadline() -> None:
    """D-1: a local grade on T1 and a client grade on T2 are never paired; sealed until due."""
    local = _stored(GraderKind.LOCAL_JUDGE, AGREED, useful=4, transcript="mtr_t1")
    client = _stored(
        GraderKind.CLIENT, AGREED, useful=4, at=T0 + timedelta(hours=1), transcript="mtr_t2"
    )
    grades = [local, client]
    assert not is_unsealed(
        grades, now=T0 + timedelta(hours=2), deadline=DEADLINE, transcript_id="mtr_t2"
    )
    sealed = reconcile(
        ITEMS,
        grades,
        ruling=None,
        ruling_useful=None,
        now=T0 + timedelta(hours=2),
        deadline=DEADLINE,
        transcript_id="mtr_t2",
    )
    assert sealed == {"rule": "prep_reconcile_v1", "state": "sealed"}


def test_a_topic_one_group_misses_and_another_group_covers_is_anticipated() -> None:
    """B-2, the reviewer's case: recall 1.0, not 0.6667."""
    draft = LocalGradeDraft(ordinals={1: A, 2: B})
    utterances = frozenset({5, 70, 140})
    parse_grade_output(
        {
            "items": [{"ordinal": 1, "verdict": "covered", "stamps": ["00:00:05"]}],
            "topics": [{"topic": "Crane pad", "stamp": "00:02:20", "matches_ordinal": None}],
        },
        draft,
        group=[1],
        utterances=utterances,
        with_topics=True,
        chunk=0,
    )
    parse_grade_output(
        {
            "items": [{"ordinal": 2, "verdict": "covered", "stamps": ["00:02:20"]}],
            "topics": [],
        },
        draft,
        group=[2],
        utterances=utterances,
        with_topics=True,
        chunk=0,
    )
    verdicts, topics = reduce_local_grade(draft)
    assert [v.verdict for v in verdicts] == [Verdict.COVERED, Verdict.COVERED]
    assert topics == ()
    found = metrics(
        ITEMS[:2],
        {v.item_id: v.verdict for v in verdicts},
        unanticipated=len(topics),
        useful=None,
    )
    assert found["recall"] == 1.0


def test_a_topic_another_group_matched_in_the_same_chunk_is_anticipated() -> None:
    """B-2: group 1 lists the topic unmatched, group 2 matches it to its item."""
    draft = LocalGradeDraft(ordinals={1: A, 2: B})
    utterances = frozenset({5, 70, 140})
    topic = {"topic": "Crane pad", "stamp": "00:01:10"}
    parse_grade_output(
        {"items": [], "topics": [{**topic, "matches_ordinal": None}]},
        draft,
        group=[1],
        utterances=utterances,
        with_topics=True,
        chunk=3,
    )
    parse_grade_output(
        {"items": [], "topics": [{**topic, "matches_ordinal": 2}]},
        draft,
        group=[2],
        utterances=utterances,
        with_topics=True,
        chunk=3,
    )
    assert reduce_local_grade(draft)[1] == ()


def test_two_phrasings_of_one_topic_at_one_stamp_count_once() -> None:
    """D-2 (cycle 2), the reviewer's case: "pour date" and "pour timing" at one stamp."""
    draft = LocalGradeDraft(ordinals={1: A, 2: B})
    utterances = frozenset({5, 70, 140})
    for group, phrasing in (([1], "Crane pad pour date"), ([2], "Crane pad pour timing")):
        parse_grade_output(
            {
                "items": [],
                "topics": [{"topic": phrasing, "stamp": "00:02:20", "matches_ordinal": None}],
            },
            draft,
            group=group,
            utterances=utterances,
            with_topics=True,
            chunk=0,
        )
    topics = reduce_local_grade(draft)[1]
    assert [topic.topic for topic in topics] == ["Crane pad pour date"]


def test_a_phrasing_at_a_stamp_another_group_matched_is_anticipated() -> None:
    """D-2: group 2 matched its phrasing to an item, so group 1's other phrasing is no miss."""
    draft = LocalGradeDraft(ordinals={1: A, 2: B})
    utterances = frozenset({5, 70, 140})
    for group, phrasing, matched in (
        ([1], "Crane pad pour date", None),
        ([2], "Crane pad pour timing", 2),
    ):
        parse_grade_output(
            {
                "items": [],
                "topics": [{"topic": phrasing, "stamp": "00:02:20", "matches_ordinal": matched}],
            },
            draft,
            group=group,
            utterances=utterances,
            with_topics=True,
            chunk=0,
        )
    assert reduce_local_grade(draft)[1] == ()


# --------------------------------------------- JUDGEFIX (prep-grade-v2): support


def test_support_needs_an_anchor_or_two_of_the_items_words() -> None:
    item = terms_of("Crane pad decision")
    assert supports(item, terms_of("the crane pad is poured"))
    assert not supports(item, terms_of("the crane is late"))  # one word: a collision
    assert supports(terms_of("RFI 174 answer"), terms_of("about RFI-174 then"))  # anchor
    assert supports(terms_of("Commissioning"), terms_of("commissioning starts"))  # 1 of 1
    assert not supports(terms_of("Commissioning"), terms_of("the crane"))
    assert supports(terms_of("The update"), terms_of("anything"))  # nothing to check
    assert not supports(terms_of("RFI 174"), terms_of("RFI 175 then"))


def _supported_draft() -> LocalGradeDraft:
    lines = {
        5: "[00:00:05] Speaker A: opening",
        70: "[00:01:10] Speaker B: submittal 03 30 00 is pending",
        140: "[00:02:20] Speaker A: the crane pad decision is pending",
    }
    return LocalGradeDraft(
        ordinals={1: A, 2: B},
        item_terms={1: terms_of("Crane pad decision"), 2: terms_of("Pending submittal log")},
        line_terms={seconds: terms_of(line) for seconds, line in lines.items()},
    )


def test_a_verdict_citing_no_supporting_line_is_not_covered_and_counted() -> None:
    draft = _supported_draft()
    parse_grade_output(
        {
            "items": [
                # Item 1 cites a line sharing no word of it, and one that is about it.
                {"ordinal": 1, "verdict": "covered", "stamps": ["00:00:05", "00:02:20"]},
                # Item 2 cites only the crane line, which shares one word ("pending").
                {"ordinal": 2, "verdict": "covered", "stamps": ["00:02:20"], "confidence": 0.3},
            ],
            "topics": [],
        },
        draft,
        group=[1, 2],
        utterances=STAMPS,
        with_topics=False,
    )
    assert (draft.support_failed, draft.spans_unsupported, draft.unsupported_verdicts) == (1, 1, 0)
    verdicts, _ = reduce_local_grade(draft)
    assert [(v.verdict, v.spans) for v in verdicts] == [
        (Verdict.COVERED, (Span(140, 140),)),
        (Verdict.NOT_COVERED, ()),
    ]


def test_a_topic_naming_an_item_is_anticipated_and_counted() -> None:
    draft = _supported_draft()
    parse_grade_output(
        {
            "items": [{"ordinal": 1, "verdict": "not_covered"}],
            "topics": [
                {"topic": "Crane pad decision timing", "stamp": "00:02:20"},
                {"topic": "crane pad decision timing", "stamp": "00:02:20"},
                {"topic": "Weather delay", "stamp": "00:00:05"},
                {"topic": "Submittal log backlog", "stamp": "00:01:10"},
            ],
        },
        draft,
        group=[1],
        utterances=STAMPS,
        with_topics=True,
    )
    _, unanticipated = reduce_local_grade(draft)
    assert [u.topic for u in unanticipated] == ["Weather delay"]
    assert draft.topics_matched_to_items == 2  # distinct texts, case folded


def test_second_looks_gather_an_items_lines_across_the_transcript() -> None:
    lines = [
        (0, "[00:00:00] Speaker A: hello"),
        (10, "[00:00:10] Speaker B: the crane pad decision is next"),
        (20, "[00:00:20] Speaker A: filler one"),
        (30, "[00:00:30] Speaker B: filler two"),
        (40, "[00:00:40] Speaker A: filler three"),
        (50, "[00:00:50] Speaker B: crane pad is decided, pour Monday"),
        (60, "[00:01:00] Speaker A: the crane is late"),
        (70, "[00:01:10] Speaker B: submittal log reviewed"),
    ]
    draft = LocalGradeDraft(
        ordinals={1: A, 2: B, 3: C},
        item_terms={
            1: terms_of("Crane pad decision"),
            2: terms_of("Submittal log"),
            3: terms_of("Roof drain"),
        },
        line_terms={seconds: terms_of(line) for seconds, line in lines},
    )
    # Item 2 is already covered by the map: no second look for it.
    parse_grade_output(
        {"items": [{"ordinal": 2, "verdict": "covered", "stamps": ["00:01:10"]}]},
        draft,
        group=[2],
        utterances=frozenset(seconds for seconds, _ in lines),
        with_topics=False,
    )
    looks = second_looks(draft, lines, limit=8)
    assert [look.ordinal for look in looks] == [1]  # item 3 has no supporting line
    (look,) = looks
    # Both supporting lines, each with a neighbour on either side; not 00:00:30.
    assert sorted(look.utterances) == [0, 10, 20, 40, 50, 60]
    assert look.excerpt.splitlines()[1].startswith("[00:00:10]")
    assert second_looks(draft, lines, limit=0) == ()


def test_second_looks_rank_by_supporting_lines_and_stay_within_a_chunk() -> None:
    long = "x" * 200
    lines = [(i * 10, f"[{i // 6:02d}:{i % 6 * 10:02d}] crane pad {long}") for i in range(60)]
    lines.append((600, "[00:10:00] roof drain moves"))
    draft = LocalGradeDraft(
        ordinals={1: A, 2: B},
        item_terms={1: terms_of("Roof drain"), 2: terms_of("Crane pad")},
        line_terms={seconds: terms_of(line) for seconds, line in lines},
    )
    looks = second_looks(draft, lines, limit=1)
    assert [look.ordinal for look in looks] == [2]  # 60 supporting lines beat 1
    assert len(looks[0].excerpt) <= MAX_GRADE_CHUNK_CHARACTERS
    assert [look.ordinal for look in second_looks(draft, lines, limit=2)] == [2, 1]


# ------------------------------------------------ JUDGEFIX E: dispute evidence


def _graded(kind: GraderKind, *, verdicts: tuple[ItemVerdict, ...]) -> StoredGrade:
    return StoredGrade(
        grade_id=f"pgrd_synthetic{kind.value.replace('_', '')}",
        grader_kind=kind,
        grader_platform=None if kind is GraderKind.LOCAL_JUDGE else "chatgpt",
        verdicts=verdicts,
        unanticipated=(),
        useful=3,
        created_at=T0,
    )


def test_dispute_evidence_sets_both_graders_spans_side_by_side() -> None:
    local = _graded(
        GraderKind.LOCAL_JUDGE,
        verdicts=(
            ItemVerdict(A, Verdict.COVERED, (Span(70, 70),), 0.9),
            ItemVerdict(B, Verdict.NOT_COVERED, (), 0.8),
            ItemVerdict(C, Verdict.COVERED, (Span(140, 140),), 0.35),
        ),
    )
    client = _graded(
        GraderKind.CLIENT,
        verdicts=(
            ItemVerdict(A, Verdict.COVERED, (Span(70, 70),), 1.0),
            ItemVerdict(B, Verdict.COVERED, (Span(5, 70),), 1.0),
            ItemVerdict(C, Verdict.NOT_COVERED, (), 1.0),
        ),
    )
    evidence = dispute_evidence(ITEMS, [local, client])
    assert [entry["item_id"] for entry in evidence] == [B, C]  # A agrees
    first, second = evidence
    assert first["local"] == {"verdict": "not_covered", "confidence": 0.8, "spans": []}
    assert first["client"]["spans"][0]["start"] == "00:00:05"  # type: ignore[index]
    assert (first["overlap"], first["gap_seconds"]) == (False, None)  # one side cites none
    assert (second["overlap"], second["gap_seconds"]) == (False, None)
    assert dispute_evidence(ITEMS, [local]) == []


def test_dispute_evidence_measures_the_gap_between_the_nearest_spans() -> None:
    local = _graded(
        GraderKind.LOCAL_JUDGE,
        verdicts=(ItemVerdict(A, Verdict.PARTIAL, (Span(140, 140), Span(400, 400)), 0.5),),
    )
    client = _graded(
        GraderKind.CLIENT, verdicts=(ItemVerdict(A, Verdict.COVERED, (Span(5, 70),), 1.0),)
    )
    (entry,) = dispute_evidence(ITEMS[:1], [local, client])
    assert (entry["overlap"], entry["gap_seconds"]) == (False, 70)
    client = _graded(
        GraderKind.CLIENT, verdicts=(ItemVerdict(A, Verdict.COVERED, (Span(5, 140),), 1.0),)
    )
    (entry,) = dispute_evidence(ITEMS[:1], [local, client])
    assert (entry["overlap"], entry["gap_seconds"]) == (True, 0)

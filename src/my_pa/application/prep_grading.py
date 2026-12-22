"""PREPLOOP WP4: the `prep_grading` cycle step -- my-pa's own grade from the local judge.

One bounded pass. It finds the record-ready, gradable runs that are not closed
(`PrepReviews`' rule: no grade older than `MY_PA_PREP_REVIEW_DEADLINE_HOURS`)
and have no local grade under the ledger key (run, current transcript version,
judge model, `prep-grade-v3`), oldest Meeting first, and grades each against its
transcript (Amendment LM: the local judge is my-pa's grader).

**Map-reduce.** The transcript is cut on utterance boundaries into chunks of at
most `MAX_GRADE_CHUNK_CHARACTERS` (at most `MAX_GRADE_CHUNKS`; past that the
grade is `truncated`), and the items into groups whose block fits
`MAX_ITEMS_BLOCK_CHARACTERS`, so every prompt stays within the port's
`MAX_GRADE_INPUT_CHARACTERS`. Each (chunk, group) is one judgement (task
`prep_grade_judge`): a verdict per item with the stamps that show it, and the
chunk's topics. The reduce keeps each item's best verdict over the chunks
(covered > partial > not_covered) with its spans and confidence; the
unanticipated topics are the chunk topics minus those matched to any item of
the run, in any group, or citing a stamp a covered or partial verdict cites
(`reduce_local_grade`, B-2). `useful` follows
`prep_grade_useful_v1` (`local_useful`). A stamp that is not an utterance of the
chunk is dropped and counted (`spans_dropped`), never stored; a covered or
partial verdict left with no span becomes not_covered (`unsupported_verdicts`).

**prep-grade-v2 (JUDGEFIX).** A cited line must support its item
(`prep_grade_support_v1`: one of the item's identifiers, or two of its title's
words), else it is dropped (`spans_unsupported`) and a verdict left with none is
not_covered (`support_failed`). A topic whose text names an item is anticipated
(`topics_matched_to_items`). After the map, each item still not_covered that a
graded line supports gets one **second look**: one call with that item alone
and an excerpt of its supporting lines (and their neighbours) from the whole
transcript, so evidence split across a chunk boundary is read together
(`second_looks`, at most `SECOND_LOOK_MAX_CALLS` a run, `second_look_calls`).

**When and how much.** Inside the off-hours window shared with
`prep_extraction` (`MY_PA_PREP_EXTRACTION_WINDOW`, default 20:00-06:00
America/New_York) a pass may make `MY_PA_PREP_GRADING_MAX_CALLS` judge calls
(default 90 per `MY_PA_PREP_GRADING_INTERVAL_SECONDS` = 1,800 s: 180/h);
outside it `MY_PA_PREP_GRADING_DAYTIME_MAX_CALLS` (default 0: none). Settings
refuse an extraction-plus-grading worst case above 500 calls per hour, and a
`MY_PA_PREP_GRADING_MAX_CALLS` below `MAX_GRADE_CHUNKS` (60, the most any
single-group run needs). A run is all its calls or nothing (chunks x item
groups, plus the second looks it reserves, `second_look_allowance`):

* more than the largest allowance any pass can have (the off-hours or the
  daytime allowance, whichever is larger; D-3): recorded given up at once,
  reason `over_budget` with the calls it needs (`runs_over_budget`, B-4), and
  left out of later passes; each pass first reopens the `over_budget` rows the
  largest allowance now covers, keeping the key's earlier counted attempts (D-5);
* more than this pass's allowance (the smaller of the two): skipped
  (`run_exceeds_allowance`) for a pass with the larger one;
* more than what is left of the allowance: skipped (`budget_exhausted`) and
  the pass goes on, so a smaller run behind it can still be graded (B-1).

Every pass stops at `MY_PA_PREP_GRADING_MAX_SECONDS`.

**prep-grade-v3 (JUDGEFIX2).** An utterance longer than the chunk bound (one
stamp over a long block of text) is split into overlapping parts on sentence
boundaries, each a chunk of its own headed by the utterance's stamp
(`grading_chunks`), so the judge and the second look see all of it and a stamp
cited from any part stays valid; v2 cut it at the bound and showed nothing past
it. The support check reads the lines the judgement was shown. Whatever the
judge is still not shown -- chunks past `MAX_GRADE_CHUNKS`, or the transcript
past the read of `MAX_GRADE_CHUNKS` x `MAX_GRADE_CHUNK_CHARACTERS` code points
-- is counted: `truncated` 1 and `chars_cut` its code points, beside
`utterances_split`. Split parts are chunks, so they cost calls like any other
and the budget rules below apply unchanged.

**Order.** The candidate read leaves out, before its limit, every run already
graded or given up under the ledger key (B-3); untried runs come before runs
with counted failures (fewest first), oldest Meeting first.

**Failure** (claude-f9's judge guidance; PR-A S-1/D-1's pattern, B-1).
`LocalModelUnavailable` while a fresh availability check says the model is
down ends the pass (`model_unavailable`) with the run in hand unstored and
uncounted. While the model answers, the call alone failed
(`model_call_failed`, a per-call timeout): it is a counted failure at once when
a judge call of this pass has already answered (usable or not), so a run that
fails late in its calls reaches `gave_up`; before any answer it is held. The
first answer of the pass counts every held failure; a pass that ends having
started exactly one run counts that run's held failure; otherwise held failures
end uncounted (`failures_uncounted`). When `SYSTEMIC_FAILURE_RUNS` (2) runs have
failed per call with no answer yet, the step asks the judge one synthetic probe
(`probe_calls`): an answered probe counts the held failures and the pass goes
on; a failing one ends the pass, `systemic_failure`, nothing counted (a judge
model not pulled or unable to load).

`LocalModelBadOutput` is counted (`bad_output_calls`) and the pass moves on to
the next judgement. A run whose every judgement was unusable (`all_chunks_bad`),
more than half of whose judgements were (`mostly_bad`, N-3: such a grade is not
stored), or that alone ran the pass out of seconds after its first judge call
(`deadline`) is a counted failure (`prep_grading_failures`); after
`MY_PA_PREP_GRADING_MAX_ATTEMPTS` (default 3) the key gives up. Reads run in
short transactions of their own; no transaction is open while the model answers.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as day_time
from zoneinfo import ZoneInfo

from my_pa.contracts.local_model import (
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.contracts.ports import (
    PrepGradeRecord,
    PrepGradingFailureRecord,
    PrepReviewCandidate,
    UnitOfWork,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.prep_plan import in_daily_window
from my_pa.domain.meeting.prep_review import (
    GRADE_JUDGE_SCHEMA,
    GRADE_PROMPT_VERSION,
    GRADE_TASK,
    LOCAL_JUDGE_WRITER,
    MAX_GRADE_CHUNK_CHARACTERS,
    MAX_GRADE_CHUNKS,
    MAX_GRADE_INPUT_CHARACTERS,
    SECOND_LOOK_MAX_CALLS,
    GraderKind,
    ItemRef,
    LocalGradeDraft,
    Terms,
    grade_items_prompt,
    grade_system_prompt,
    grade_user_prompt,
    group_items,
    local_useful,
    parse_grade_output,
    reduce_local_grade,
    second_looks,
    split_utterance,
    terms_by_stamp,
    terms_of,
)
from my_pa.domain.search.semantic_sources import chunk_transcript
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "DEFAULT_GRADING_MAX_ATTEMPTS",
    "MAX_RUNS_PER_PASS",
    "SYSTEMIC_FAILURE_RUNS",
    "GradingCut",
    "PrepGradingBudget",
    "PrepGradingReport",
    "PrepGradingSweep",
    "grading_chunks",
]

#: The most runs one pass examines.
MAX_RUNS_PER_PASS = 40
#: The most candidate runs one pass reads.
_MAX_CANDIDATES = 200
#: `MY_PA_PREP_GRADING_MAX_ATTEMPTS`'s default.
DEFAULT_GRADING_MAX_ATTEMPTS = 3
#: B-1 (PR-A D-1's rule): runs failing per call, with no answer yet, before a probe.
SYSTEMIC_FAILURE_RUNS = 2
#: The probe's synthetic prompt: no record text.
_PROBE_TITLE = "Synthetic probe"
_PROBE_ITEMS = "1. [topic] Synthetic probe item"
_PROBE_TEXT = "[00:00:00] Speaker: Synthetic probe line with nothing to grade."


@dataclass(frozen=True, slots=True)
class PrepGradingBudget:
    """One pass's budget (module doc)."""

    max_calls: int
    daytime_max_calls: int
    max_seconds: float
    window: tuple[day_time, day_time]
    zone: ZoneInfo
    deadline: timedelta
    max_attempts: int = DEFAULT_GRADING_MAX_ATTEMPTS

    @property
    def largest_allowance(self) -> int:
        """D-3: the most calls any pass (off-hours or daytime) may make."""
        return max(self.max_calls, self.daytime_max_calls)


@dataclass(slots=True)
class PrepGradingReport:
    """Closed counts of one pass."""

    model: str
    prompt_version: str
    counts: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, amount: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + amount


@dataclass(frozen=True, slots=True)
class _Chunk:
    text: str
    utterances: frozenset[int]


@dataclass(frozen=True, slots=True)
class GradingCut:
    """The transcript as the judge is shown it, and what it is not shown.

    `truncated`: chunks past `MAX_GRADE_CHUNKS` were left out (or, set by the
    sweep, the transcript read stopped short of its end); `utterances_split`:
    utterances longer than the chunk bound, each shown in parts;
    `chars_cut`: the transcript's code points no chunk shows (0 unless
    truncated).
    """

    chunks: tuple[_Chunk, ...]
    truncated: bool
    utterances_split: int
    chars_cut: int


#: A split utterance's stamp, as written at its start (`chunk_transcript` slices
#: an utterance from its stamp).
_HEAD_STAMP = re.compile(r"\[[0-9:]+\]")
#: What heads every part of a split utterance after the first.
_CONTINUED = " (continued) "


@dataclass(frozen=True, slots=True)
class _Judgement:
    """One judge call of a run: a (chunk, item group) of the map, or a second look."""

    items_block: str
    excerpt: str
    ordinals: tuple[int, ...]
    utterances: frozenset[int]
    chunk: int
    second_look: bool
    #: The terms of the lines shown, by stamp (the support check reads these).
    line_terms: Mapping[int, Terms]


def second_look_allowance(map_calls: int, items: int, largest_allowance: int) -> int:
    """The second looks a run reserves: at most `SECOND_LOOK_MAX_CALLS`, one per
    item, and never more than the largest allowance leaves after the map (so a
    run the map alone fits is never made over budget by them)."""
    return max(0, min(SECOND_LOOK_MAX_CALLS, items, largest_allowance - map_calls))


def grading_chunks(text: str) -> GradingCut:
    """The transcript cut for grading (module doc), and what the cut leaves out.

    `prep-grade-v3` (JUDGEFIX2): an utterance longer than the chunk bound (a
    chunk of its own) is split by `split_utterance` into overlapping parts,
    each within the bound, the first as written and every later one headed by
    the utterance's own stamp and `(continued)`, so each part is a chunk whose
    one utterance is that stamp: a stamp the judge cites from any part is a
    valid span. (`prep-grade-v2` cut it at the bound and never showed the rest.)
    The chunks past `MAX_GRADE_CHUNKS` are left out and their code points
    counted (`chars_cut`).
    """
    chunks: list[_Chunk] = []
    fresh: list[int] = []  # each chunk's code points no earlier chunk showed
    split = 0
    for excerpt, locator in chunk_transcript(text, limit=MAX_GRADE_CHUNK_CHARACTERS):
        if len(excerpt) <= MAX_GRADE_CHUNK_CHARACTERS:
            stamps = frozenset(
                int(str(inner["start_seconds"])) for _t, inner in chunk_transcript(excerpt, limit=1)
            )
            chunks.append(_Chunk(excerpt, stamps))
            fresh.append(len(excerpt))
            continue
        split += 1
        head = _HEAD_STAMP.match(excerpt)
        prefix = (head.group(0) if head is not None else "") + _CONTINUED
        utterance = frozenset({int(str(locator["start_seconds"]))})
        shown = 0
        for index, (start, end) in enumerate(
            split_utterance(excerpt, MAX_GRADE_CHUNK_CHARACTERS - len(prefix))
        ):
            part = excerpt[start:end]
            chunks.append(_Chunk(part if index == 0 else prefix + part.lstrip(), utterance))
            fresh.append(end - max(start, shown))
            shown = end
    return GradingCut(
        tuple(chunks[:MAX_GRADE_CHUNKS]),
        len(chunks) > MAX_GRADE_CHUNKS,
        split,
        sum(fresh[MAX_GRADE_CHUNKS:]),
    )


@dataclass(frozen=True, slots=True)
class _Work:
    candidate: PrepReviewCandidate
    attempts: int


class _PassEnded(Exception):  # noqa: N818 - control flow, never raised out of the pass
    pass


@dataclass(slots=True)
class _Pass:
    started: float
    allowed: int
    #: Runs that made at least one judge call this pass (D2-1's rule).
    runs_started: int = 0
    #: Whether any judge call of this pass answered (usable or not).
    answered: bool = False
    #: Per-call failures not yet counted (B-1, the D-1 rule).
    deferred: list[PrepReviewCandidate] = field(default_factory=list)
    #: The pass ended on a systemic judge fault.
    systemic: bool = False


class PrepGradingSweep:
    """The `prep_grading` step's one pass (module doc)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        model: LocalModelPort,
        judge_model: str,
        budget: PrepGradingBudget,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._model = model
        self._judge_model = judge_model
        self._budget = budget
        self._clock = clock
        self._monotonic = monotonic

    def sweep(self, principal_id: str) -> PrepGradingReport:
        report = PrepGradingReport(self._judge_model, GRADE_PROMPT_VERSION)
        state = _Pass(started=self._monotonic(), allowed=0)
        now = self._clock()
        budget = self._budget
        off_hours = in_daily_window(now.astimezone(budget.zone).time(), budget.window)
        report.add("off_hours" if off_hours else "daytime")
        state.allowed = budget.max_calls if off_hours else budget.daytime_max_calls
        report.add("judge_calls", 0)
        if state.allowed < 1:
            report.add("skipped_no_budget")
            return report
        self._reopen_over_budget(principal_id, report)
        work = self._pending(principal_id, now, report)
        if not work:
            # Nothing to grade: never touch the model (not even its probe).
            return report
        if not self._model.available(fresh=True):
            report.add("skipped_unavailable")
            return report
        try:
            for item in work[:MAX_RUNS_PER_PASS]:
                if report.counts["judge_calls"] >= state.allowed:
                    report.add("budget_exhausted")
                    break
                inputs = self._inputs(principal_id, item.candidate)
                if inputs is None:
                    report.add("runs_gone")
                    continue
                items, titles, text, unread = inputs
                cut = grading_chunks(text)
                if unread:
                    # The read stops at `MAX_GRADE_CHUNKS` chunks' worth: the rest
                    # is never shown either, and counted.
                    cut = GradingCut(cut.chunks, True, cut.utterances_split, cut.chars_cut + unread)
                groups = group_items(titles)
                map_calls = len(cut.chunks) * len(groups)
                looks = second_look_allowance(map_calls, len(items), budget.largest_allowance)
                calls = map_calls + looks
                if calls > budget.largest_allowance:
                    # B-4: no pass can grade it; record it, visibly, as given up.
                    self._fail(
                        principal_id, item.candidate, "over_budget", report, calls_needed=calls
                    )
                    report.add("runs_over_budget")
                    continue
                if calls > state.allowed:
                    report.add("run_exceeds_allowance")
                    continue
                if report.counts["judge_calls"] + calls > state.allowed:
                    # B-1: skip it, not the pass: a smaller run behind may still fit.
                    report.add("budget_exhausted")
                    continue
                self._grade(principal_id, item, items, groups, cut, looks, report, state)
        except _PassEnded:
            pass
        if state.deferred and not state.systemic:
            if state.runs_started == 1:
                self._count_deferred(principal_id, state, report)
            else:
                report.add("failures_uncounted", len(state.deferred))
                state.deferred.clear()
        return report

    def _reopen_over_budget(self, principal_id: str, report: PrepGradingReport) -> None:
        with self._unit_of_work() as uow:
            reopened = uow.prep_reviews.reopen_over_budget(
                principal_id,
                model=self._judge_model,
                prompt_version=GRADE_PROMPT_VERSION,
                max_calls=self._budget.largest_allowance,
            )
        if reopened:
            report.add("over_budget_reopened", reopened)

    # ------------------------------------------------------------------ reads

    def _pending(self, principal_id: str, now: datetime, report: PrepGradingReport) -> list[_Work]:
        with self._unit_of_work() as uow:
            reviews = uow.prep_reviews
            candidates = reviews.review_candidates(
                principal_id,
                limit=_MAX_CANDIDATES,
                open_since=now - self._budget.deadline,
                ungraded_locally=(self._judge_model, GRADE_PROMPT_VERSION),
            )
            grades = reviews.grades(principal_id, [c.run_id for c in candidates])
            failures = reviews.grading_failures(
                principal_id, model=self._judge_model, prompt_version=GRADE_PROMPT_VERSION
            )
        graded = {
            (grade.run_id, grade.transcript_id)
            for grade in grades
            if grade.grader_kind == GraderKind.LOCAL_JUDGE.value
            and grade.model == self._judge_model
            and grade.prompt_version == GRADE_PROMPT_VERSION
        }
        work: list[_Work] = []
        for candidate in candidates:
            key = (candidate.run_id, candidate.transcript_id)
            if key in graded:
                continue
            failure = failures.get(key)
            if failure is not None and failure.gave_up:
                report.add("runs_given_up")
                continue
            work.append(_Work(candidate, 0 if failure is None else failure.attempts))
        report.add("runs_pending", len(work))
        # Untried runs first, then the fewest-failed; stable, so oldest Meeting first.
        return sorted(work, key=lambda entry: entry.attempts)

    def _inputs(
        self, principal_id: str, candidate: PrepReviewCandidate
    ) -> tuple[list[ItemRef], list[tuple[int, str, str]], str, int] | None:
        """The run's items, their titles, the transcript text read, and the code
        points of the transcript past the read (never shown to the judge)."""
        with self._unit_of_work() as uow:
            records = uow.meeting_prep.list_items(principal_id, [candidate.run_id])
            heads = uow.meetings.read_record_heads(
                principal_id,
                [candidate.meeting_id],
                transcript_offset=0,
                transcript_limit=MAX_GRADE_CHUNKS * MAX_GRADE_CHUNK_CHARACTERS,
            )
        transcript = heads[0].transcript if heads else None
        if not records or transcript is None or transcript.transcript_id != candidate.transcript_id:
            return None
        items = [ItemRef(r.item_id, r.ordinal, r.expected_discussion) for r in records]
        titles = [(r.ordinal, r.kind, r.title) for r in records]
        text = heads[0].transcript_text
        return items, titles, text, max(0, transcript.character_count - len(text))

    # ---------------------------------------------------------------- grading

    def _grade(
        self,
        principal_id: str,
        item: _Work,
        items: list[ItemRef],
        groups: tuple[tuple[tuple[int, str, str], ...], ...],
        cut: GradingCut,
        looks: int,
        report: PrepGradingReport,
        state: _Pass,
    ) -> None:
        candidate = item.candidate
        chunks = cut.chunks
        lines = [
            (int(str(locator["start_seconds"])), line.rstrip("\n"))
            for chunk in chunks
            for line, locator in chunk_transcript(chunk.text, limit=1)
        ]
        titles = {
            ordinal: (ordinal, kind, title) for group in groups for ordinal, kind, title in group
        }
        line_terms: dict[int, Terms] = {}
        for seconds, line in lines:
            found, held = terms_of(line), line_terms.get(seconds)
            line_terms[seconds] = (
                found  # two utterances on one stamp: the union of their terms
                if held is None
                else Terms(held.words | found.words, held.anchors | found.anchors)
            )
        draft = LocalGradeDraft(
            ordinals={ref.ordinal: ref.item_id for ref in items},
            item_terms={ordinal: terms_of(title) for ordinal, (_o, _k, title) in titles.items()},
            line_terms=line_terms,
        )

        def judgements() -> Iterator[_Judgement]:
            for chunk_index, chunk in enumerate(chunks):
                seen = terms_by_stamp(chunk.text)
                for group in groups:
                    yield _Judgement(
                        grade_items_prompt(group),
                        chunk.text,
                        tuple(ordinal for ordinal, _kind, _title in group),
                        chunk.utterances,
                        chunk_index,
                        second_look=False,
                        line_terms=seen,
                    )
            # Computed once the map is folded: the items it left not_covered.
            for look in second_looks(draft, lines, limit=looks):
                yield _Judgement(
                    grade_items_prompt([titles[look.ordinal]]),
                    look.excerpt,
                    (look.ordinal,),
                    look.utterances,
                    -1,
                    second_look=True,
                    line_terms=terms_by_stamp(look.excerpt),
                )

        started = False
        answered = bad = second = 0
        runtime_version = ""
        for judgement in judgements():
            if self._monotonic() - state.started > self._budget.max_seconds:
                report.add("deadline_reached")
                # D2-1: a run counts as started only once it made a judge call,
                # and only the pass's sole started run is charged the deadline.
                if started and state.runs_started == 1:
                    self._fail(principal_id, candidate, "deadline", report)
                raise _PassEnded
            if not started:
                started = True
                state.runs_started += 1
            report.add("judge_calls")
            if judgement.second_look:
                second += 1
                report.add("second_look_calls")
            try:
                result = self._model.judge(
                    JudgeRequest(
                        task=GRADE_TASK,
                        prompt_version=GRADE_PROMPT_VERSION,
                        system=grade_system_prompt(),
                        user=grade_user_prompt(
                            candidate.meeting_title, judgement.items_block, judgement.excerpt
                        ),
                        json_schema=GRADE_JUDGE_SCHEMA,
                        max_input_chars=MAX_GRADE_INPUT_CHARACTERS,
                    )
                )
            except LocalModelUnavailable:
                if not self._model.available(fresh=True):
                    # The model itself is down: end the pass, count nothing.
                    report.add("model_unavailable")
                    raise _PassEnded from None
                # B-1: the model answers, so this call failed (a per-call
                # timeout). Counted once the pass proved the judge answers
                # (this run's earlier calls included); held otherwise.
                report.add("model_call_failed")
                if state.answered:
                    self._fail(principal_id, candidate, "model_call_failed", report)
                    return
                state.deferred.append(candidate)
                if len(state.deferred) >= SYSTEMIC_FAILURE_RUNS:
                    self._check_systemic(principal_id, state, report)
                return
            except LocalModelBadOutput:
                bad += 1
                report.add("bad_output_calls")
                self._answered(principal_id, state, report)
                continue
            self._answered(principal_id, state, report)
            answered += 1
            runtime_version = result.runtime_version or runtime_version
            parse_grade_output(
                result.output,
                draft,
                group=judgement.ordinals,
                utterances=judgement.utterances,
                with_topics=not judgement.second_look,
                chunk=judgement.chunk,
                line_terms=judgement.line_terms,
            )
        if answered == 0:
            self._fail(principal_id, candidate, "all_chunks_bad", report)
            return
        if bad * 2 > answered + bad:
            # N-3: a grade most of whose judgements were unusable is not stored.
            self._fail(principal_id, candidate, "mostly_bad", report)
            return
        verdicts, unanticipated = reduce_local_grade(draft)
        useful, reasons = local_useful(items, verdicts, len(unanticipated))
        document = {
            "verdicts": [verdict.document() for verdict in verdicts],
            "unanticipated": [topic.document() for topic in unanticipated],
            "useful": useful,
            "useful_reasons": list(reasons),
        }
        digest = hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        record = PrepGradeRecord(
            grade_id=issue_identifier(IdKind.PREP_GRADE),
            run_id=candidate.run_id,
            meeting_id=candidate.meeting_id,
            grader_kind=GraderKind.LOCAL_JUDGE.value,
            grader_platform=None,
            writer_ref=LOCAL_JUDGE_WRITER,
            model=self._judge_model,
            runtime_version=runtime_version[:64],
            prompt_version=GRADE_PROMPT_VERSION,
            transcript_id=candidate.transcript_id,
            content_sha256=digest,
            verdicts=tuple(document["verdicts"]),  # type: ignore[arg-type]
            unanticipated=tuple(document["unanticipated"]),  # type: ignore[arg-type]
            useful=useful,
            useful_reasons=reasons,
            counts={
                "chunks": len(chunks),
                "item_groups": len(groups),
                "bad_output_calls": bad,
                "spans_dropped": draft.spans_dropped,
                "unsupported_verdicts": draft.unsupported_verdicts,
                "truncated": int(cut.truncated),
                "utterances_split": cut.utterances_split,
                "chars_cut": cut.chars_cut,
                "second_look_calls": second,
                "support_failed": draft.support_failed,
                "spans_unsupported": draft.spans_unsupported,
                "topics_matched_to_items": draft.topics_matched_to_items,
            },
            created_at=self._clock(),
        )
        with self._unit_of_work() as uow:
            stored = uow.prep_reviews.insert_grade(principal_id, record)
        report.add("runs_graded" if stored else "runs_already_graded")
        report.add("spans_dropped", draft.spans_dropped)
        report.add("support_failed", draft.support_failed)
        report.add("topics_matched_to_items", draft.topics_matched_to_items)
        report.add("utterances_split", cut.utterances_split)
        report.add("chars_cut", cut.chars_cut)

    def _answered(self, principal_id: str, state: _Pass, report: PrepGradingReport) -> None:
        """A judge call answered (usable or not): the judge works; count held failures."""
        if not state.answered:
            state.answered = True
            self._count_deferred(principal_id, state, report)

    def _count_deferred(self, principal_id: str, state: _Pass, report: PrepGradingReport) -> None:
        for candidate in state.deferred:
            self._fail(principal_id, candidate, "model_call_failed", report)
        state.deferred.clear()

    def _check_systemic(self, principal_id: str, state: _Pass, report: PrepGradingReport) -> None:
        """B-1 (PR-A D-1): every run so far failed per call and nothing answered; probe."""
        if report.counts["judge_calls"] + 1 > state.allowed:
            report.add("probe_skipped_no_budget")
            report.add("failures_uncounted", len(state.deferred))
            state.deferred.clear()
            raise _PassEnded
        report.add("judge_calls")
        report.add("probe_calls")
        try:
            self._model.judge(
                JudgeRequest(
                    task=GRADE_TASK,
                    prompt_version=GRADE_PROMPT_VERSION,
                    system=grade_system_prompt(),
                    user=grade_user_prompt(_PROBE_TITLE, _PROBE_ITEMS, _PROBE_TEXT),
                    json_schema=GRADE_JUDGE_SCHEMA,
                    max_input_chars=MAX_GRADE_INPUT_CHARACTERS,
                )
            )
        except LocalModelBadOutput:
            pass  # the judge answered; the answer is irrelevant
        except LocalModelUnavailable:
            state.systemic = True
            report.add("systemic_failure")
            report.add("failures_uncounted", len(state.deferred))
            state.deferred.clear()
            raise _PassEnded from None
        self._answered(principal_id, state, report)

    def _fail(
        self,
        principal_id: str,
        candidate: PrepReviewCandidate,
        reason: str,
        report: PrepGradingReport,
        *,
        calls_needed: int | None = None,
    ) -> None:
        record = PrepGradingFailureRecord(
            failure_id=issue_identifier(IdKind.PREP_GRADING_FAILURE),
            run_id=candidate.run_id,
            transcript_id=candidate.transcript_id,
            model=self._judge_model,
            prompt_version=GRADE_PROMPT_VERSION,
            failure_reason=reason,
            created_at=self._clock(),
            calls_needed=calls_needed,
        )
        # B-4: an over-budget run gives up at once (no pass can grade it).
        max_attempts = 1 if reason == "over_budget" else self._budget.max_attempts
        with self._unit_of_work() as uow:
            gave_up = uow.prep_reviews.record_grading_failure(
                principal_id, record, max_attempts=max_attempts
            )
        report.add("runs_failed")
        report.add(f"failed_{reason}")
        if gave_up:
            report.add("runs_gave_up")

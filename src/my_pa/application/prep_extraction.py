"""PREPLOOP WP3: the `prep_extraction` cycle step -- the local judge fills the ledger.

One bounded pass. It finds the Meetings starting soon, the prior occurrences
`prep.plan.read` would show for each, and every note or transcript version of
those occurrences without a `complete` row in `prep_extractions` under the
configured judge model, `prep-extract-v1` and `prep_extractor_v1` (the ledger
key: record version, model, prompt version, extractor version -- a new model,
prompt or chunking rule extracts everything again). Each such record is cut into
chunks (`judge_chunks`), each chunk is one judgement (task
`prep_series_extract`), and the items are reduced and stored as the key's one
`complete` row.

**When.** Inside the off-hours window (`MY_PA_PREP_EXTRACTION_WINDOW`, default
20:00-06:00 America/New_York) a pass may make `MY_PA_PREP_EXTRACTION_MAX_CALLS`
judge calls for Meetings in the next `MY_PA_PREP_EXTRACTION_HORIZON_DAYS` days;
outside it, at most `MY_PA_PREP_EXTRACTION_DAYTIME_MAX_CALLS`, and only for
Meetings starting within 24 hours. Every pass stops at
`MY_PA_PREP_EXTRACTION_MAX_SECONDS`.

**Order.** Records no attempt has failed on come first; a record with counted
failures comes after them (fewest first), so one record that keeps failing never
stands in front of the healthy ones.

**Budget (S-2).** A record is all its chunks or nothing, and the allowance is
never exceeded, the first record of a pass included: a record with more chunks
than the pass's whole allowance is skipped (`record_exceeds_allowance`; a
daytime pass leaves it to an off-hours one, whose default allowance, 80, is
the `MAX_JUDGE_CHUNKS` = 80 any record can need); a record that fits the
allowance but not what is left of it ends the pass (`budget_exhausted`).

**Failure (S-1).** `LocalModelUnavailable` while `available(fresh=True)` also
says the model is down (the Mac asleep, unreachable) ends the pass, the record
in hand unstored and **uncounted**. Every other failure is a counted attempt,
stored as the key's `failed` row, and the pass moves on to the next record:

* a judge call failing while the model is available (`model_call_failed`: a
  per-call timeout or refusal);
* the seconds deadline reached in the first record the pass started
  (`deadline`: the record alone outlasted the pass; a later record the
  deadline cuts is left uncounted, the time having gone to the records before
  it). A record has started only once it made a judge call (D2-1), so a record
  the deadline cuts before its first call never makes an earlier record's held
  failure look like one of two;
* every chunk answering unusable output (`all_chunks_bad`; a record with only
  some bad chunks is stored `complete` with `bad_output_chunks`).

**Budget, shared (PREPLOOP WP4).** The default off-hours allowance is 80 calls
per 900 s pass (320/h); with `prep_grading` on, Settings refuse an
extraction-plus-grading worst case above 500 calls per hour.

After `MY_PA_PREP_EXTRACTION_MAX_ATTEMPTS` (default 3) counted failures the
row is `gave_up`: not tried again under that key, and the plan shows it in
`extraction_pending` with its state and last reason. Only counts are reported.

**Systemic faults (D-1).** A per-call failure (`model_call_failed`) is counted
at once only when a judge call of the same pass has already answered (usable
or not). Before that it is held: the first answer of the pass counts every
held failure; a pass that ends having started exactly one record counts that
record's held failure (it failed alone, so a lone poisoned record still reaches
`gave_up`); otherwise held failures end uncounted (`failures_uncounted`). When
`SYSTEMIC_FAILURE_RECORDS` (2) records have failed per call with no answer yet,
the step asks the judge one synthetic probe (a counted `judge_calls`,
`probe_calls`): an answered probe proves the judge works, the held failures are
counted and the pass goes on; a failing probe ends the pass with nothing
counted, `systemic_failure` set (reason `model_call_failed`) — a judge model not
pulled, misspelled or unable to load, while `/api/version` still answers.
`deadline` and `all_chunks_bad` failures are counted as before.

**Cool-down (D-1).** Each pass first deletes this partition's `gave_up` rows
last changed more than `MY_PA_PREP_EXTRACTION_GAVE_UP_RETRY_HOURS` (default 24)
ago (`gave_up_cleared`), so the records are tried afresh with attempts reset.

**Bounds.** At most `MAX_MEETINGS_PER_PASS` upcoming Meetings and
`MAX_RECORDS_PER_PASS` records per pass; a record is read up to
`MAX_JUDGE_CHUNKS` x `MAX_JUDGE_CHUNK_CHARACTERS` characters. Reads run in short
transactions of their own; no transaction is open while the model answers.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as day_time
from zoneinfo import ZoneInfo

from my_pa.application.meeting_prep import PrepPlanner
from my_pa.contracts.local_model import (
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.contracts.ports import PrepExtractionRecord, UnitOfWork
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.prep_plan import (
    DEFAULT_MAX_EXTRACTION_ATTEMPTS,
    EXTRACTION_PROMPT_VERSION,
    EXTRACTION_SCHEMA,
    EXTRACTION_TASK,
    EXTRACTOR_VERSION,
    MAX_JUDGE_CHUNK_CHARACTERS,
    MAX_JUDGE_CHUNKS,
    MAX_JUDGE_INPUT_CHARACTERS,
    ExtractedItem,
    ExtractionFailure,
    ExtractionState,
    JudgeChunk,
    RecordSource,
    in_daily_window,
    judge_chunks,
    judge_system_prompt,
    judge_user_prompt,
    parse_judge_output,
    reduce_items,
)
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "DEFAULT_GAVE_UP_RETRY_HOURS",
    "MAX_MEETINGS_PER_PASS",
    "MAX_RECORDS_PER_PASS",
    "SYSTEMIC_FAILURE_RECORDS",
    "PrepExtractionBudget",
    "PrepExtractionReport",
    "PrepExtractionSweep",
]

#: The most upcoming Meetings one pass considers, and records it extracts.
MAX_MEETINGS_PER_PASS = 50
MAX_RECORDS_PER_PASS = 40
#: How much of one transcript a record extraction reads.
_RECORD_CHARACTERS = MAX_JUDGE_CHUNKS * MAX_JUDGE_CHUNK_CHARACTERS
#: The daytime horizon: only Meetings this soon.
_DAYTIME_HORIZON = timedelta(hours=24)
#: D-1: when this many records fail per call at the start of a pass, before any
#: judge call of the pass has answered, the step asks the judge one synthetic
#: probe. A failing probe is a systemic fault (the judge model not pulled or
#: misspelled, the server unable to load it): the pass ends uncounted. An
#: answered probe proves the judge works, so the failures are the records' own.
SYSTEMIC_FAILURE_RECORDS = 2
#: The probe's synthetic excerpt: no record text, nothing to extract.
_PROBE_TITLE = "Synthetic probe"
_PROBE_TEXT = "Synthetic probe line with nothing to extract."
#: How long a `gave_up` row stands before the step tries the record afresh.
DEFAULT_GAVE_UP_RETRY_HOURS = 24


@dataclass(frozen=True, slots=True)
class PrepExtractionBudget:
    """One pass's budget (module doc)."""

    max_calls: int
    daytime_max_calls: int
    max_seconds: float
    horizon_days: int
    window: tuple[day_time, day_time]
    zone: ZoneInfo
    #: Counted failures before a record is `gave_up` under its key.
    max_attempts: int = DEFAULT_MAX_EXTRACTION_ATTEMPTS
    #: Hours after which a `gave_up` row is cleared and the record tried afresh.
    gave_up_retry_hours: int = DEFAULT_GAVE_UP_RETRY_HOURS


@dataclass(slots=True)
class PrepExtractionReport:
    """Closed counts of one pass."""

    model: str
    prompt_version: str
    counts: dict[str, int] = field(default_factory=dict)
    #: D-1: the pass ended on a systemic judge fault, nothing counted against records.
    systemic_failure: bool = False
    systemic_reason: str | None = None

    def add(self, name: str, amount: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + amount


@dataclass(frozen=True, slots=True)
class _Work:
    meeting_id: str
    title: str
    source: RecordSource
    version_id: str
    attempts: int


@dataclass(slots=True)
class _Pass:
    """One pass's running state (D-1)."""

    started: float
    #: The pass's judge-call allowance (the probe is held to it too).
    allowed: int
    #: Records the pass began judging: those that made at least one judge call (D2-1).
    records_started: int = 0
    #: Whether any judge call of this pass returned a usable answer.
    answered: bool = False
    #: Per-call failures not yet counted: counted once the pass proves the judge
    #: answers, or when the record was the only one the pass started.
    deferred: list[PrepExtractionRecord] = field(default_factory=list)


class _PassEnded(Exception):  # noqa: N818 - control flow, never raised out of the pass
    pass


class PrepExtractionSweep:
    """The `prep_extraction` step's one pass (module doc)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        model: LocalModelPort,
        judge_model: str,
        budget: PrepExtractionBudget,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._model = model
        self._judge_model = judge_model
        self._budget = budget
        self._clock = clock
        self._monotonic = monotonic
        self._planner = PrepPlanner(judge_model=judge_model, extraction_enabled=True)

    def sweep(self, principal_id: str) -> PrepExtractionReport:
        report = PrepExtractionReport(self._judge_model, EXTRACTION_PROMPT_VERSION)
        started = self._monotonic()
        now = self._clock()
        budget = self._budget
        off_hours = in_daily_window(now.astimezone(budget.zone).time(), budget.window)
        report.add("off_hours" if off_hours else "daytime")
        allowed = budget.max_calls if off_hours else budget.daytime_max_calls
        if allowed < 1:
            report.add("skipped_no_budget")
            return report
        horizon = timedelta(days=budget.horizon_days) if off_hours else _DAYTIME_HORIZON
        self._expire_gave_up(principal_id, now, report)
        work = self._pending(principal_id, now, now + horizon, report)
        if not work:
            # Nothing to judge: never touch the model (not even its probe).
            return report
        if not self._model.available(fresh=True):
            report.add("skipped_unavailable")
            return report
        state = _Pass(started=started, allowed=allowed)
        try:
            for item in work[:MAX_RECORDS_PER_PASS]:
                text = self._text(principal_id, item)
                if text is None:
                    report.add("records_gone")
                    continue
                chunks, truncated = judge_chunks(text, item.source)
                if len(chunks) > allowed:
                    # Never exceed the allowance, not even for the first record.
                    report.add("record_exceeds_allowance")
                    continue
                if report.counts.get("judge_calls", 0) + len(chunks) > allowed:
                    report.add("budget_exhausted")
                    break
                self._extract(principal_id, item, text, chunks, truncated, report, state)
        except _PassEnded:
            pass
        if state.deferred and not report.systemic_failure:
            # No judge call of the pass answered: a per-call failure counts only
            # when its record was the only one the pass started (it failed alone).
            if state.records_started == 1:
                self._count_deferred(principal_id, state, report)
            else:
                report.add("failures_uncounted", len(state.deferred))
        report.add("judge_calls", 0)  # every pass reports it, a pass with no call too
        return report

    def _extract(
        self,
        principal_id: str,
        item: _Work,
        text: str,
        chunks: tuple[JudgeChunk, ...],
        truncated: bool,
        report: PrepExtractionReport,
        state: _Pass,
    ) -> None:
        """Judge one record's chunks and store the outcome; each call counts on `report`.

        Raises `_PassEnded` when the model is down or the deadline is reached.
        """
        kept: list[ExtractedItem] = []
        bad = unlocated = 0
        runtime_version = ""
        started = False
        for chunk in chunks:
            if self._monotonic() - state.started > self._budget.max_seconds:
                report.add("deadline_reached")
                # D2-1: only a record that made a judge call has started, and only
                # the pass's sole started record is charged the deadline. A record
                # cut before its first call is neither started nor counted, so it
                # cannot leave an earlier record's held failure uncounted.
                if started and state.records_started == 1:
                    self._fail(
                        principal_id,
                        item,
                        text,
                        chunks,
                        truncated,
                        ExtractionFailure.DEADLINE,
                        report,
                    )
                raise _PassEnded
            if not started:
                started = True
                state.records_started += 1
            report.add("judge_calls")
            try:
                result = self._model.judge(
                    JudgeRequest(
                        task=EXTRACTION_TASK,
                        prompt_version=EXTRACTION_PROMPT_VERSION,
                        system=judge_system_prompt(),
                        user=judge_user_prompt(item.title, item.source, chunk.text),
                        json_schema=EXTRACTION_SCHEMA,
                        max_input_chars=MAX_JUDGE_INPUT_CHARACTERS,
                    )
                )
            except LocalModelUnavailable:
                if not self._model.available(fresh=True):
                    # The model itself is down: end the pass, count nothing.
                    report.add("model_unavailable")
                    raise _PassEnded from None
                report.add("model_call_failed")
                failure = self._record(
                    item,
                    text,
                    chunk_count=len(chunks),
                    bad=0,
                    unlocated=0,
                    truncated=truncated,
                    runtime_version="",
                    failure=ExtractionFailure.MODEL_CALL_FAILED,
                )
                if state.answered:
                    self._count(principal_id, failure, report)
                    return
                state.deferred.append(failure)
                if len(state.deferred) >= SYSTEMIC_FAILURE_RECORDS:
                    self._check_systemic(principal_id, state, report)
                return
            except LocalModelBadOutput:
                bad += 1
                report.add("bad_output_chunks")
                if not state.answered:  # unusable output still proves the judge answers
                    state.answered = True
                    self._count_deferred(principal_id, state, report)
                continue
            if not state.answered:
                state.answered = True
                self._count_deferred(principal_id, state, report)
            runtime_version = result.runtime_version or runtime_version
            items, dropped = parse_judge_output(result.output, chunk, item.source)
            kept.extend(items)
            unlocated += dropped
        if chunks and bad == len(chunks):
            self._fail(
                principal_id,
                item,
                text,
                chunks,
                truncated,
                ExtractionFailure.ALL_CHUNKS_BAD,
                report,
            )
            return
        reduced = reduce_items(kept)
        self._store(
            principal_id,
            self._record(
                item,
                text,
                chunk_count=len(chunks),
                bad=bad,
                unlocated=unlocated,
                truncated=truncated,
                runtime_version=runtime_version,
                items=reduced,
            ),
        )
        report.add("records_extracted")
        report.add("items_extracted", len(reduced))
        report.add("unlocated_items", unlocated)

    def _expire_gave_up(
        self, principal_id: str, now: datetime, report: PrepExtractionReport
    ) -> None:
        """D-1 cool-down: clear `gave_up` rows older than the retry window (attempts reset)."""
        before = now - timedelta(hours=self._budget.gave_up_retry_hours)
        with self._unit_of_work() as uow:
            cleared = uow.meeting_prep.clear_gave_up_extractions(principal_id, before=before)
        if cleared:
            report.add("gave_up_cleared", cleared)

    def _pending(
        self, principal_id: str, now: datetime, until: datetime, report: PrepExtractionReport
    ) -> list[_Work]:
        found: dict[tuple[RecordSource, str], _Work] = {}
        with self._unit_of_work() as uow:
            upcoming = uow.meeting_prep.meetings_starting(
                principal_id, start=now, until=until, limit=MAX_MEETINGS_PER_PASS
            )
            report.add("meetings_considered", len(upcoming))
            for meeting_id in upcoming:
                for (
                    occurrence,
                    title,
                    source,
                    version_id,
                    attempts,
                ) in self._planner.pending_extractions(uow, principal_id, meeting_id, now):
                    found.setdefault(
                        (source, version_id),
                        _Work(occurrence, title, source, version_id, attempts),
                    )
        report.add("records_pending", len(found))
        # Untried records first, then the fewest-failed: a stable sort keeps the
        # Meeting and occurrence order within each attempt count.
        return sorted(found.values(), key=lambda work: work.attempts)

    def _text(self, principal_id: str, item: _Work) -> str | None:
        with self._unit_of_work() as uow:
            heads = uow.meetings.read_record_heads(
                principal_id,
                [item.meeting_id],
                transcript_offset=0,
                transcript_limit=_RECORD_CHARACTERS,
            )
        for head in heads:
            notes, transcript = head.notes, head.transcript
            if item.source is RecordSource.NOTES and notes is not None:
                return notes.content_markdown if notes.note_version_id == item.version_id else None
            if item.source is RecordSource.TRANSCRIPT and transcript is not None:
                matches = transcript.transcript_id == item.version_id
                return head.transcript_text if matches else None
        return None

    def _record(
        self,
        item: _Work,
        text: str,
        *,
        chunk_count: int,
        bad: int,
        unlocated: int,
        truncated: bool,
        runtime_version: str,
        items: tuple[ExtractedItem, ...] = (),
        failure: ExtractionFailure | None = None,
    ) -> PrepExtractionRecord:
        at = self._clock()
        return PrepExtractionRecord(
            extraction_id=issue_identifier(IdKind.PREP_EXTRACTION),
            meeting_id=item.meeting_id,
            source=item.source.value,
            source_version_id=item.version_id,
            source_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            model=self._judge_model,
            prompt_version=EXTRACTION_PROMPT_VERSION,
            runtime_version=runtime_version[:64],
            extractor_version=EXTRACTOR_VERSION,
            items=tuple(entry.document() for entry in items),
            chunk_count=chunk_count,
            bad_output_chunks=bad,
            unlocated_items=unlocated,
            truncated=truncated,
            created_at=at,
            state=ExtractionState.COMPLETE if failure is None else ExtractionState.FAILED,
            attempts=1,
            failure_reason=None if failure is None else failure.value,
            updated_at=at,
        )

    def _store(self, principal_id: str, record: PrepExtractionRecord) -> None:
        with self._unit_of_work() as uow:
            uow.meeting_prep.insert_extraction(principal_id, record)

    def _fail(
        self,
        principal_id: str,
        item: _Work,
        text: str,
        chunks: tuple[JudgeChunk, ...],
        truncated: bool,
        failure: ExtractionFailure,
        report: PrepExtractionReport,
    ) -> None:
        """Count one failed attempt at the record's key (it may become `gave_up`)."""
        record = self._record(
            item,
            text,
            chunk_count=len(chunks),
            bad=0,
            unlocated=0,
            truncated=truncated,
            runtime_version="",
            failure=failure,
        )
        self._count(principal_id, record, report)

    def _check_systemic(
        self, principal_id: str, state: _Pass, report: PrepExtractionReport
    ) -> None:
        """D-1: every record so far failed per call and nothing answered; probe the judge.

        An answered probe (even unusable output) proves the judge works: the
        deferred failures are the records' own and are counted, and the pass goes
        on. A failing probe, or no allowance left for one, ends the pass with
        nothing counted; a failing probe flags it `systemic_failure`.
        """
        if report.counts.get("judge_calls", 0) + 1 > state.allowed:
            report.add("probe_skipped_no_budget")
            report.add("failures_uncounted", len(state.deferred))
            state.deferred.clear()
            raise _PassEnded
        report.add("judge_calls")
        report.add("probe_calls")
        try:
            self._model.judge(
                JudgeRequest(
                    task=EXTRACTION_TASK,
                    prompt_version=EXTRACTION_PROMPT_VERSION,
                    system=judge_system_prompt(),
                    user=judge_user_prompt(_PROBE_TITLE, RecordSource.NOTES, _PROBE_TEXT),
                    json_schema=EXTRACTION_SCHEMA,
                    max_input_chars=MAX_JUDGE_INPUT_CHARACTERS,
                )
            )
        except LocalModelBadOutput:
            pass  # the judge answered; the answer is irrelevant
        except LocalModelUnavailable:
            report.systemic_failure = True
            report.systemic_reason = ExtractionFailure.MODEL_CALL_FAILED.value
            report.add("systemic_failure")
            report.add("failures_uncounted", len(state.deferred))
            state.deferred.clear()
            raise _PassEnded from None
        state.answered = True
        self._count_deferred(principal_id, state, report)

    def _count_deferred(
        self, principal_id: str, state: _Pass, report: PrepExtractionReport
    ) -> None:
        for record in state.deferred:
            self._count(principal_id, record, report)
        state.deferred.clear()

    def _count(
        self, principal_id: str, record: PrepExtractionRecord, report: PrepExtractionReport
    ) -> None:
        failure = record.failure_reason or ""
        with self._unit_of_work() as uow:
            state = uow.meeting_prep.record_extraction_failure(
                principal_id, record, max_attempts=self._budget.max_attempts
            )
        report.add("records_failed")
        report.add(f"failed_{failure}")
        if state == ExtractionState.GAVE_UP:
            report.add("records_gave_up")

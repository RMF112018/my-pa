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
daytime pass leaves it to an off-hours one, whose default allowance, 120, is
above the `MAX_JUDGE_CHUNKS` = 80 any record can need); a record that fits the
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
  it);
* every chunk answering unusable output (`all_chunks_bad`; a record with only
  some bad chunks is stored `complete` with `bad_output_chunks`).

After `MY_PA_PREP_EXTRACTION_MAX_ATTEMPTS` (default 3) counted failures the
row is `gave_up`: not tried again under that key, and the plan shows it in
`extraction_pending` with its state and last reason. Only counts are reported.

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
    "MAX_MEETINGS_PER_PASS",
    "MAX_RECORDS_PER_PASS",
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


@dataclass(slots=True)
class PrepExtractionReport:
    """Closed counts of one pass."""

    model: str
    prompt_version: str
    counts: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, amount: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + amount


@dataclass(frozen=True, slots=True)
class _Work:
    meeting_id: str
    title: str
    source: RecordSource
    version_id: str
    attempts: int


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
        if not self._model.available(fresh=True):
            report.add("skipped_unavailable")
            return report
        horizon = timedelta(days=budget.horizon_days) if off_hours else _DAYTIME_HORIZON
        work = self._pending(principal_id, now, now + horizon, report)
        started_records = 0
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
                started_records += 1
                first = started_records == 1
                self._extract(principal_id, item, text, chunks, truncated, report, started, first)
        except _PassEnded:
            pass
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
        started: float,
        first: bool,
    ) -> None:
        """Judge one record's chunks and store the outcome; each call counts on `report`.

        Raises `_PassEnded` when the model is down or the deadline is reached.
        """
        kept: list[ExtractedItem] = []
        bad = unlocated = 0
        runtime_version = ""
        for chunk in chunks:
            if self._monotonic() - started > self._budget.max_seconds:
                report.add("deadline_reached")
                if first:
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
                self._fail(
                    principal_id,
                    item,
                    text,
                    chunks,
                    truncated,
                    ExtractionFailure.MODEL_CALL_FAILED,
                    report,
                )
                return
            except LocalModelBadOutput:
                bad += 1
                report.add("bad_output_chunks")
                continue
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
        with self._unit_of_work() as uow:
            state = uow.meeting_prep.record_extraction_failure(
                principal_id, record, max_attempts=self._budget.max_attempts
            )
        report.add("records_failed")
        report.add(f"failed_{failure.value}")
        if state == ExtractionState.GAVE_UP:
            report.add("records_gave_up")

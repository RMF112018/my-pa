"""PREPLOOP WP3: the `prep_extraction` cycle step -- the local judge fills the ledger.

One bounded pass. It finds the Meetings starting soon, the prior occurrences
`prep.plan.read` would show for each, and every note or transcript version of
those occurrences not yet in `prep_extractions` under the configured judge
model and `prep-extract-v1` (the ledger key: record version, model, prompt
version -- a new model or prompt extracts everything again). Each such record
is cut into chunks (`judge_chunks`), each chunk is one judgement (task
`prep_series_extract`), and the items are reduced and stored as one ledger row.

**When.** Inside the off-hours window (`MY_PA_PREP_EXTRACTION_WINDOW`, default
20:00-06:00 America/New_York) a pass may make `MY_PA_PREP_EXTRACTION_MAX_CALLS`
judge calls for Meetings in the next `MY_PA_PREP_EXTRACTION_HORIZON_DAYS` days;
outside it, at most `MY_PA_PREP_EXTRACTION_DAYTIME_MAX_CALLS`, and only for
Meetings starting within 24 hours. Every pass stops at
`MY_PA_PREP_EXTRACTION_MAX_SECONDS`.

**Failure.** `LocalModelUnavailable` (asleep, unreachable, timed out) ends the
pass and the record in hand is *not* stored, so it is tried again later; a
`LocalModelBadOutput` chunk is counted and skipped and the record is still
stored with `bad_output_chunks` (a chunk the model cannot answer is not retried
forever). A record whose chunks would overrun the call budget is left for the
next pass, unless it is the pass's first (one record is atomic). The seconds
deadline abandons the record in hand unstored. Only counts are reported.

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
    EXTRACTION_PROMPT_VERSION,
    EXTRACTION_SCHEMA,
    EXTRACTION_TASK,
    EXTRACTOR_VERSION,
    MAX_JUDGE_CHUNK_CHARACTERS,
    MAX_JUDGE_CHUNKS,
    MAX_JUDGE_INPUT_CHARACTERS,
    ExtractedItem,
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
        calls = 0
        try:
            for item in work[:MAX_RECORDS_PER_PASS]:
                text = self._text(principal_id, item)
                if text is None:
                    report.add("records_gone")
                    continue
                chunks, truncated = judge_chunks(text, item.source)
                if calls and calls + len(chunks) > allowed:
                    report.add("budget_exhausted")
                    break
                kept: list[ExtractedItem] = []
                bad = unlocated = 0
                runtime_version = ""
                for chunk in chunks:
                    if self._monotonic() - started > budget.max_seconds:
                        report.add("deadline_reached")
                        raise _PassEnded
                    calls += 1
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
                        report.add("model_unavailable")
                        raise _PassEnded from None
                    except LocalModelBadOutput:
                        bad += 1
                        report.add("bad_output_chunks")
                        continue
                    runtime_version = result.runtime_version or runtime_version
                    items, dropped = parse_judge_output(result.output, chunk, item.source)
                    kept.extend(items)
                    unlocated += dropped
                reduced = reduce_items(kept)
                self._store(
                    principal_id,
                    item,
                    text,
                    reduced,
                    chunk_count=len(chunks),
                    bad=bad,
                    unlocated=unlocated,
                    truncated=truncated,
                    runtime_version=runtime_version,
                    at=self._clock(),
                )
                report.add("records_extracted")
                report.add("items_extracted", len(reduced))
                report.add("unlocated_items", unlocated)
        except _PassEnded:
            pass
        report.add("judge_calls", calls)
        return report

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
                for occurrence, title, source, version_id in self._planner.pending_extractions(
                    uow, principal_id, meeting_id, now
                ):
                    found.setdefault(
                        (source, version_id), _Work(occurrence, title, source, version_id)
                    )
        report.add("records_pending", len(found))
        return list(found.values())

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

    def _store(
        self,
        principal_id: str,
        item: _Work,
        text: str,
        items: tuple[ExtractedItem, ...],
        *,
        chunk_count: int,
        bad: int,
        unlocated: int,
        truncated: bool,
        runtime_version: str,
        at: datetime,
    ) -> None:
        with self._unit_of_work() as uow:
            uow.meeting_prep.insert_extraction(
                principal_id,
                PrepExtractionRecord(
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
                ),
            )

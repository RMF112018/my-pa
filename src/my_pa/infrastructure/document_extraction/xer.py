"""Primavera P6 `.xer` exports, read-only (WP-PDI-25).

The schedule plane's own reader (`domain.schedule.p6.reader.read_xer`: strict
decoding, `ERMHDR`, `%T`/`%F`/`%R`/`%E`, bounded) turns the bytes into raw
tables; nothing is imported into the schedule plane and nothing is written.
Every table is staged in file order as rows of `field=value` (empty values
omitted), packed into units
located `TABLE rows A-B`. A relationship row (`TASKPRED`) also names both
activities by code (`task_code=`, `pred_task_code=`), so the project, its WBS,
its activities (code, name, dates, status) and their relationships read as
text. A calendar's `clndr_data` is written out as its working week and its
exceptions (`week=Mon 08:00-12:00 13:00-17:00; ...`, `exceptions=2026-01-01 off;
...`); one the schedule plane's own parser cannot read is a gap
(`CALENDAR rows N: calendar_data_not_extracted`).

A file that stops after some tables -- on a structural error, or past one of the
reader's bounds -- is `partial` with everything before that line and the gap
`line N: <code>`: what follows is not read, and the gap says so. A file past the
byte bound is `deferred` (`archive_limits_exceeded`); one with no table read is
`content_type_mismatch` (no `ERMHDR`) or `malformed`.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    EXTRACTORS,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
    page_ranges,
    partial_reason,
)
from my_pa.domain.schedule.p6.calendar import Intervals, parse_calendar_data
from my_pa.domain.schedule.p6.model import P6IssueCode, P6Limits
from my_pa.domain.schedule.p6.reader import RawTable, read_xer
from my_pa.infrastructure.document_extraction import heartbeat

__all__ = ["extract_xer", "xer_limits"]

_METHOD: Final = EXTRACTORS["xer"].method
_CALENDAR_DATA: Final = ("CALENDAR", "clndr_data")
_DAYS: Final = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
#: The record caps a read-only staging admits: the import contract's, four times over.
_RECORD_SCALE: Final = 4


def xer_limits(limits: ExtractionLimits) -> P6Limits:
    """The reader's bounds for staging: the file up to a part's size, more records."""
    base = P6Limits()
    scaled = {
        name: getattr(base, name) * _RECORD_SCALE
        for name in (
            "total_records",
            "task_records",
            "taskpred_records",
            "projwbs_records",
            "calendar_records",
            "udftype_records",
            "actvtype_records",
            "actvcode_records",
            "udfvalue_records",
            "taskactv_records",
            "taskrsrc_records",
        )
    }
    return replace(base, file_bytes=max(base.file_bytes, limits.max_part_bytes), **scaled)


def _codes(tables: tuple[RawTable, ...]) -> dict[str, str]:
    for table in tables:
        if table.name == "TASK":
            ids, codes = table.index("task_id"), table.index("task_code")
            if ids is None or codes is None:
                return {}
            return {
                row[ids]: row[codes]
                for _line, row in table.rows
                if len(row) > max(ids, codes) and row[codes]
            }
    return {}


def _hours(intervals: Intervals) -> str:
    return " ".join(
        f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"
        for start, end in intervals
    )


def _calendar(blob: str, bounds: P6Limits) -> list[str]:
    """A calendar's blob as text; `ValueError` when it is not one that can be read."""
    data = parse_calendar_data(
        blob,
        max_depth=bounds.calendar_tree_depth,
        max_nodes=bounds.calendar_tree_nodes,
        max_exceptions=bounds.calendar_exceptions,
    )
    parts = []
    if data.week is not None:
        days = zip(_DAYS, data.week, strict=True)
        parts.append("week=" + "; ".join(f"{day} {_hours(hours) or 'off'}" for day, hours in days))
    if data.exceptions:
        listed = (f"{day.isoformat()} {_hours(hours) or 'off'}" for day, hours in data.exceptions)
        parts.append("exceptions=" + "; ".join(listed))
    return parts


def _line(table: RawTable, row: tuple[str, ...], codes: dict[str, str]) -> str:
    parts = [
        f"{field}={value}"
        for field, value in zip(table.fields, row, strict=False)
        if value and (table.name, field) != _CALENDAR_DATA
    ]
    if table.name == "TASKPRED":
        successor, predecessor = table.index("task_id"), table.index("pred_task_id")
        for label, index in (("task_code", successor), ("pred_task_code", predecessor)):
            if index is not None and index < len(row) and row[index] in codes:
                parts.append(f"{label}={codes[row[index]]}")
    return " | ".join(parts)


def _table(
    table: RawTable,
    codes: dict[str, str],
    collector: UnitCollector,
    bounds: P6Limits,
    unread: list[int],
) -> bool:
    """`False` once the collector is full; `unread` gets the calendars that cannot be read."""
    limits = collector.limits
    blob = table.index(_CALENDAR_DATA[1]) if table.name == _CALENDAR_DATA[0] else None
    lines: list[str] = []
    first = 1
    chars = 0
    for number, (_line_number, row) in enumerate(table.rows, start=1):
        if not number % 1024:
            heartbeat.beat()
        if not lines:
            first = number
        text = _line(table, row, codes)
        if blob is not None and blob < len(row) and row[blob]:
            try:
                text = " | ".join([text, *_calendar(row[blob], bounds)])
            except (ValueError, OverflowError):
                unread.append(number)
        lines.append(text)
        chars += len(text) + 1
        if chars >= limits.target_passage_chars or len(lines) >= limits.max_block_units:
            span = f"row {first}" if first == number else f"rows {first}-{number}"
            if not collector.add(f"{table.name} {span}", "\n".join(lines), _METHOD):
                return False
            lines, chars = [], 0
    if lines:
        last = len(table.rows)
        span = f"row {first}" if first == last else f"rows {first}-{last}"
        return collector.add(f"{table.name} {span}", "\n".join(lines), _METHOD)
    return True


def extract_xer(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    """One `.xer` file (module docstring)."""
    data = path.read_bytes()
    bounds = xer_limits(limits)
    read = read_xer(data, bounds)
    stopped = read.fatal
    if stopped is not None and stopped.code is P6IssueCode.BOUND_EXCEEDED and stopped.line:
        # The reader gives no rows of the table it stopped in: read again, ended
        # before the line that passed the bound.
        before = data.split(b"\n", stopped.line - 1)[: stopped.line - 1]
        read = replace(read_xer(b"\n".join([*before, b"%E\n"]), bounds), fatal=stopped)
    del data
    if read.fatal is not None and not read.tables:
        code = read.fatal.code
        if code is P6IssueCode.BOUND_EXCEEDED:
            return ExtractionResult(JobStatus.DEFERRED, ARCHIVE_LIMITS_EXCEEDED)
        if code is P6IssueCode.HEADER_INVALID:
            return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
        return ExtractionResult(JobStatus.FAILED, "malformed")
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    codes = _codes(read.tables)
    unread: list[int] = []
    for table in read.tables:
        if not _table(table, codes, collector, bounds, unread):
            break
    gaps: tuple[str, ...] = ()
    if read.fatal is not None:
        where = f"line {read.fatal.line}" if read.fatal.line is not None else "file"
        gaps = (f"{where}: {read.fatal.code.value}",)
    if unread:
        gaps = (*gaps, f"CALENDAR rows {page_ranges(unread)}: calendar_data_not_extracted")
    more = collector.more
    return ExtractionResult(
        status=JobStatus.PARTIAL if more or gaps else JobStatus.STAGED,
        reason=partial_reason(gaps, more=more),
        units=tuple(collector.units),
        total_units=None if more else len(collector.units),
        inspected_units=None,
        gaps=gaps,
        retry=more,
        done_through=collector.done_through,
    )

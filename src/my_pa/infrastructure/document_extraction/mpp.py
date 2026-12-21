"""Microsoft Project `.mpp` files through MPXJ on a pinned headless JRE (WP-PDI-25).

The extraction child sends the file to the conversion service (`convert`), where
MPXJ on a pinned JRE writes MPXJ's JSON (`engines`), and stages what comes back.

Units: `project` (the file's properties), `tasks rows A-B` (every task's
fields -- id, WBS, name, dates, duration, percent complete, ... -- with its
predecessors and assigned resources by name), `resources rows A-B`, `assignments
rows A-B` (task and resource by name, then every field: units, work, cost, ...)
and `calendars rows A-B` (names, working days and hours, exceptions). A field
that is itself a list or an object is written as JSON.

Outcomes (`conversion_problem`): no service, or one that refused or went away,
is `deferred` `converter_unavailable`; a conversion stopped at the deadline,
`extraction_timeout`; a file over a bound, `resource_limit`; a file MPXJ refuses
(corrupt, password-protected, not a project), `conversion_failed` -- retried with
backoff, never dropped. Output that is not MPXJ's JSON is `malformed`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
    partial_reason,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.convert import Conversion, Converter
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

__all__ = [
    "CONVERSION_FAILED",
    "CONVERTER_UNAVAILABLE",
    "conversion_problem",
    "extract_mpp",
]

CONVERTER_UNAVAILABLE: Final = "converter_unavailable"
CONVERSION_FAILED: Final = "conversion_failed"
_METHOD: Final = EXTRACTORS["mpp"].method
_PROJECT_FIELDS: Final = (
    "project_title",
    "name",
    "subject",
    "author",
    "company",
    "manager",
    "start_date",
    "finish_date",
    "status_date",
    "current_date",
    "file_type",
)
#: Written out as links by name (`project_units`).
_LINKS: Final = frozenset({"predecessors"})
_SAFE_VALUE: Final = re.compile(r"[\r\n]+")


def _scalar(value: object) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float | str):
        text = _SAFE_VALUE.sub(" ", str(value)).strip()
        return text or None
    return None


def _field(value: object) -> str | None:
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")) if value else None
    return _scalar(value)


def _fields(item: Mapping[str, object], skip: frozenset[str] = frozenset()) -> list[str]:
    return [
        f"{key}={text}"
        for key, value in item.items()
        if key not in skip and (text := _field(value)) is not None
    ]


def _rows(collector: UnitCollector, noun: str, lines: Sequence[str]) -> bool:
    """Lines packed into `noun rows A-B` units; `False` once the collector is full."""
    limits = collector.limits
    block: list[str] = []
    first, chars = 1, 0
    for number, line in enumerate(lines, start=1):
        if not number % 1024:
            heartbeat.beat()
        if not block:
            first = number
        block.append(line)
        chars += len(line) + 1
        if chars >= limits.target_passage_chars or len(block) >= limits.max_block_units:
            span = f"row {first}" if first == number else f"rows {first}-{number}"
            if not collector.add(f"{noun} {span}", "\n".join(block), _METHOD):
                return False
            block, chars = [], 0
    if block:
        last = len(lines)
        span = f"row {first}" if first == last else f"rows {first}-{last}"
        return collector.add(f"{noun} {span}", "\n".join(block), _METHOD)
    return True


def _dicts(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def project_units(document: Mapping[str, object], collector: UnitCollector) -> None:
    """MPXJ's JSON as units (module docstring)."""
    properties = document.get("property_values")
    if isinstance(properties, dict):
        lines = [
            f"{key}={text}"
            for key in _PROJECT_FIELDS
            if (text := _scalar(properties.get(key))) is not None
        ]
        if lines and not collector.add("project", "\n".join(lines), _METHOD):
            return
    tasks = _dicts(document.get("tasks"))
    resources = _dicts(document.get("resources"))
    names = {item.get("unique_id"): item.get("name") for item in tasks}
    people = {item.get("unique_id"): item.get("name") for item in resources}
    assigned: dict[object, list[str]] = {}
    assignments = _dicts(document.get("assignments"))
    for assignment in assignments:
        person = people.get(assignment.get("resource_unique_id"))
        if isinstance(person, str):
            assigned.setdefault(assignment.get("task_unique_id"), []).append(person)
    task_lines: list[str] = []
    for task in tasks:
        parts = _fields(task, _LINKS)
        for link in _dicts(task.get("predecessors")):
            other = link.get("predecessor_task_unique_id")
            label = names.get(other) or other
            lag = link.get("lag")
            parts.append(
                f"predecessor={label} {link.get('type') or ''}"
                + (f" lag {lag}" if lag not in (None, 0, 0.0) else "")
            )
        for person in assigned.get(task.get("unique_id"), []):
            parts.append(f"resource={person}")
        task_lines.append(" | ".join(parts))
    if not _rows(collector, "tasks", task_lines):
        return
    if not _rows(collector, "resources", [" | ".join(_fields(item)) for item in resources]):
        return
    assignment_lines = [
        " | ".join(
            [
                *(
                    f"{label}={name}"
                    for label, name in (
                        ("task", names.get(item.get("task_unique_id"))),
                        ("resource", people.get(item.get("resource_unique_id"))),
                    )
                    if isinstance(name, str)
                ),
                *_fields(item),
            ]
        )
        for item in assignments
    ]
    if not _rows(collector, "assignments", assignment_lines):
        return
    calendars = _dicts(document.get("calendars"))
    _rows(collector, "calendars", [" | ".join(_fields(item)) for item in calendars])


def conversion_problem(outcome: Conversion) -> ExtractionResult | None:
    """What a conversion that gave no copy makes of the document; `None` when it gave one."""
    match outcome:
        case Conversion.CONVERTED:
            return None
        case Conversion.UNAVAILABLE:
            return ExtractionResult(JobStatus.DEFERRED, CONVERTER_UNAVAILABLE, retry=True)
        case Conversion.TIMEOUT:
            return ExtractionResult(JobStatus.DEFERRED, "extraction_timeout")
        case Conversion.TOO_LARGE:
            return ExtractionResult(JobStatus.DEFERRED, "resource_limit")
        case Conversion.FAILED:
            return ExtractionResult(JobStatus.DEFERRED, CONVERSION_FAILED)


def extract_mpp(
    path: Path,
    limits: ExtractionLimits,
    converter: Converter,
    scratch: ProtectedScratch,
    seconds: float,
    window: tuple[int, int] | None = None,
) -> ExtractionResult:
    """One `.mpp` file (module docstring)."""
    with scratch.workfile(".json") as target:
        problem = conversion_problem(converter.convert("mpp-json", path, target, seconds=seconds))
        if problem is not None:
            return problem
        try:
            document = json.loads(target.read_bytes())
        except (ValueError, UnicodeDecodeError):
            return ExtractionResult(JobStatus.FAILED, "malformed")
    if not isinstance(document, dict):
        return ExtractionResult(JobStatus.FAILED, "malformed")
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    project_units(document, collector)
    more = collector.more
    return ExtractionResult(
        status=JobStatus.PARTIAL if more else JobStatus.STAGED,
        reason=partial_reason((), more=more),
        units=tuple(collector.units),
        total_units=None if more else len(collector.units),
        inspected_units=None,
        retry=more,
        done_through=collector.done_through,
    )

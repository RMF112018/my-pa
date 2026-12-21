"""Microsoft Project `.mpp` files through MPXJ on a pinned headless JRE (WP-PDI-25).

The image carries a pinned Temurin JRE and the pinned MPXJ jars (LGPL-2.1-or-
later), both admitted by SHA-256 (`ops/docker/app.Dockerfile`). From the
extraction child, `org.mpxj.sample.MpxjConvert` (MPXJ's own converter, so no
Java is compiled here) reads the file and writes MPXJ's JSON to a private work
file; the child then stages it. The JVM runs through `tools.ToolRunner`: its own
process group, no stdin, output discarded, a minimal environment with its
temporary directory in the scratch, killed at the child's deadline, inheriting
the child's `RLIMIT_AS`; its heap and other reservations are capped well below
it (`JVM_OPTIONS`) so it starts under the child's memory limit. MPXJ opens
no socket for a local file.

Units: `project` (the file's properties), `tasks rows A-B` (every task's
scalar fields -- id, WBS, name, dates, duration, percent complete, ... -- with
its predecessors and assigned resources by name) and `resources rows A-B`.

Outcomes: no JRE or MPXJ installed is `deferred` `converter_unavailable`
(retried once the image has them); the converter killed at its deadline is
`deferred` `extraction_timeout`; a file MPXJ refuses (corrupt, password-
protected, not a project) is `deferred` `conversion_failed` -- retried with
backoff, never dropped; output that is not MPXJ's JSON is `malformed`.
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
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tools import ConverterRefusedError, ToolRunner

__all__ = [
    "CONVERSION_FAILED",
    "CONVERTER_UNAVAILABLE",
    "JVM_OPTIONS",
    "MpxjTool",
    "extract_mpp",
]

CONVERTER_UNAVAILABLE: Final = "converter_unavailable"
CONVERSION_FAILED: Final = "conversion_failed"
_METHOD: Final = EXTRACTORS["mpp"].method
_CONVERTER: Final = "org.mpxj.sample.MpxjConvert"
#: Heap and reservations well under the child's `RLIMIT_AS` (2 GiB by default).
JVM_OPTIONS: Final = (
    "-Xms32m",
    "-Xmx512m",
    "-Xss1m",
    "-XX:MaxMetaspaceSize=192m",
    "-XX:CompressedClassSpaceSize=64m",
    "-XX:ReservedCodeCacheSize=64m",
    "-XX:MaxDirectMemorySize=64m",
    "-XX:+UseSerialGC",
    "-XX:ActiveProcessorCount=1",
    "-XX:TieredStopAtLevel=1",
    "-XX:-UsePerfData",
    "-Djava.awt.headless=true",
    "-Djava.net.useSystemProxies=false",
)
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
_SAFE_VALUE: Final = re.compile(r"[\r\n]+")


class MpxjTool:
    """Where the JRE and the MPXJ jars are, and the version they report."""

    def __init__(self, java: str | None, lib: str | None, runner: ToolRunner) -> None:
        self._java = Path(java) if java else None
        self._lib = Path(lib) if lib else None
        self.runner = runner

    @property
    def available(self) -> bool:
        return (
            self._java is not None
            and self._java.is_file()
            and self._lib is not None
            and (self._lib / "mpxj.jar").is_file()
        )

    def classpath(self) -> str:
        if self._lib is None:
            raise ValueError("mpxj_unavailable")
        return ":".join(str(jar) for jar in sorted(self._lib.glob("*.jar")))

    def argv(self, source: Path, target: Path) -> list[str]:
        if self._java is None:
            raise ValueError("java_unavailable")
        return [
            str(self._java),
            *JVM_OPTIONS,
            f"-Djava.io.tmpdir={target.parent}",
            "-cp",
            self.classpath(),
            _CONVERTER,
            str(source),
            str(target),
        ]

    @property
    def version(self) -> str | None:
        """`mpxj X; java Y` from the image's version records, read without running anything."""
        if not self.available or self._java is None or self._lib is None:
            return None
        mpxj = _first_line(self._lib / "VERSION") or "unknown"
        java = "unknown"
        release = self._java.parent.parent / "release"
        if release.is_file():
            match = re.search(r'^JAVA_RUNTIME_VERSION="([^"]{1,64})"', release.read_text(), re.M)
            java = match.group(1) if match else java
        return f"mpxj {mpxj}; java {java}"


def _first_line(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0][:64] or None


def _scalar(value: object) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float | str):
        text = _SAFE_VALUE.sub(" ", str(value)).strip()
        return text or None
    return None


def _fields(item: Mapping[str, object], skip: frozenset[str] = frozenset()) -> list[str]:
    return [
        f"{key}={text}"
        for key, value in item.items()
        if key not in skip and (text := _scalar(value)) is not None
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
    for assignment in _dicts(document.get("assignments")):
        person = people.get(assignment.get("resource_unique_id"))
        if isinstance(person, str):
            assigned.setdefault(assignment.get("task_unique_id"), []).append(person)
    task_lines: list[str] = []
    for task in tasks:
        parts = _fields(task)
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
    _rows(collector, "resources", [" | ".join(_fields(item)) for item in resources])


def extract_mpp(
    path: Path,
    limits: ExtractionLimits,
    tool: MpxjTool,
    scratch: ProtectedScratch,
    seconds: float,
    window: tuple[int, int] | None = None,
) -> ExtractionResult:
    """One `.mpp` file (module docstring)."""
    if not tool.available:
        return ExtractionResult(JobStatus.DEFERRED, CONVERTER_UNAVAILABLE, retry=True)
    with scratch.workfile(".json") as target:
        try:
            status = tool.runner(tool.argv(path, target), seconds=seconds, home=target.parent)
        except ConverterRefusedError:
            return ExtractionResult(JobStatus.DEFERRED, CONVERTER_UNAVAILABLE, retry=True)
        if status is None:
            return ExtractionResult(JobStatus.DEFERRED, "extraction_timeout")
        if status != 0 or target.stat().st_size == 0:
            return ExtractionResult(JobStatus.DEFERRED, CONVERSION_FAILED)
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

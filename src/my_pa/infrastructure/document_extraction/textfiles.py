"""Plain text (`.txt`, `.md`, `.csv`) and simple e-mail (`.eml`) extraction (WP-PDI-10).

Text is decoded by `extraction.decode_text` (byte-order mark, strict UTF-8,
Windows-1252, Latin-1; a NUL without a mark is `failed`, `binary_content`)
and packed by whole lines into passages located `lines A-B`. An `.eml` file
yields its subject (`subject`) and its first `text/plain` body (`body lines
A-B`) only: no HTML is rendered, no attachment is opened, nothing is fetched;
a message without a plain body is `unsupported` (`no_plain_text_body`).

WP-PDI-20e: read in unit windows (`window`, `UnitCollector`): a pass keeps its
share of the units and a later pass resumes after them; nothing is cut.
"""

from __future__ import annotations

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UndecodableError,
    UnitCollector,
    decode_text,
    partial_reason,
)
from my_pa.infrastructure.document_extraction import heartbeat

__all__ = ["extract_eml", "extract_text", "pack_lines"]

#: Lines between heartbeats while packing (each beat is throttled again there).
_BEAT_LINES = 4096


def pack_lines(
    collector: UnitCollector, text: str, method: str, *, prefix: str = ""
) -> tuple[int, int]:
    """Whole lines packed into passages; `(lines, lines inspected)`.

    Beats the heartbeat every `_BEAT_LINES` lines (WP-PDI-20e corrective 1),
    the lines a window skips too.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    target = collector.limits.target_passage_chars
    block: list[str] = []
    first = 1
    size = 0
    inspected = 0
    for number, line in enumerate(lines, start=1):
        if not number % _BEAT_LINES:
            heartbeat.beat()
        if not block:
            first = number
        block.append(line)
        size += len(line) + 1
        if size >= target:
            span = f"line {first}" if first == number else f"lines {first}-{number}"
            if not collector.add(f"{prefix}{span}", "\n".join(block), method):
                return len(lines), inspected
            inspected = number
            block, size = [], 0
    if block:
        last = len(lines)
        span = f"line {first}" if first == last else f"lines {first}-{last}"
        if collector.add(f"{prefix}{span}", "\n".join(block), method):
            inspected = last
    return len(lines), inspected


def _finish(collector: UnitCollector, total: int, inspected: int) -> ExtractionResult:
    more = collector.more
    return ExtractionResult(
        status=JobStatus.PARTIAL if more else JobStatus.STAGED,
        reason=partial_reason((), more=more),
        units=tuple(collector.units),
        total_units=total,
        inspected_units=inspected,
        retry=more,
        done_through=collector.done_through,
    )


def extract_text(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    try:
        text, _encoding = decode_text(path.read_bytes())
    except UndecodableError as error:
        return ExtractionResult(JobStatus.FAILED, str(error))
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    total, inspected = pack_lines(collector, text, EXTRACTORS["text"].method)
    return _finish(collector, total, inspected)


def extract_eml(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    method = EXTRACTORS["eml"].method
    try:
        message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
    except (ValueError, TypeError, LookupError):
        return ExtractionResult(JobStatus.FAILED, "malformed")
    if not message.keys():
        return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    body = message.get_body(preferencelist=("plain",))
    if body is None or not isinstance(body, EmailMessage):
        return ExtractionResult(JobStatus.UNSUPPORTED, "no_plain_text_body")
    try:
        content = body.get_content()
    except (LookupError, ValueError, UnicodeError):
        return ExtractionResult(JobStatus.FAILED, "undecodable")
    if not isinstance(content, str):
        return ExtractionResult(JobStatus.UNSUPPORTED, "no_plain_text_body")
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    subject = str(message.get("subject") or "")
    if subject.strip():
        collector.add("subject", subject, method)
    total, inspected = pack_lines(collector, content, method, prefix="body ")
    return _finish(collector, total, inspected)

"""Inline members of a container document (WP-PDI-25): `.msg` attachments, `.zip` members.

A container reads each member through the member's own reader, chosen by its
name exactly as a top-level file is (`select_extractor(name, extended=True)`),
in the same extraction child, and adds the member's units to its own
`UnitCollector` under a prefixed locator: `attachment:<n>:<name>#<unit>` or
`zip:<member path>#<unit>`. So a member's units are units of the container's
job: windowed, paced and resumed with it (WP-PDI-20e), never dropped.

A member is read whole each time it is reached (its own reader unpaced, so its
unit ordinals never depend on a pass's share), with its own fixed page and OCR
allowance (`member_allowance`; what it used is then charged to the pass without
ever waiting) and no pass deadline, so the same bytes give the same units in
every pass. A member that is not staged or partial -- unsupported, encrypted,
malformed, deferred -- is a gap `<prefix>: <reason>`, never a failure of the
container; its own gaps are kept, prefixed. Nesting is bounded by
`MAX_NESTING_DEPTH`: a member deeper than that is a gap
(`nesting_depth_exceeded`).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from typing import BinaryIO, Final

from my_pa.domain.project_documents.extraction import (
    MAX_NESTING_DEPTH,
    NESTING_DEPTH_EXCEEDED,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PassAllowance,
    UnitCollector,
)

__all__ = [
    "Inline",
    "MemberFullError",
    "add_member",
    "depth_gap",
    "member_allowance",
    "member_limits",
    "member_name",
    "nested_too_deep",
]

#: Reads one member: `(name, write its bytes to the open file, its depth)`.
Inline = Callable[[str, Callable[[BinaryIO], None], int], ExtractionResult]
#: The most characters of a member name kept in a locator.
_NAME_CHARS: Final = 120
_UNSAFE: Final = re.compile(r"[\x00-\x1f\x7f#]")
#: A member's own reader is unpaced (module docstring): these stand in for "all".
_UNPACED_PASSAGES: Final = 1 << 40
_UNPACED_CHARS: Final = 1 << 50


class MemberFullError(Exception):
    """The container's collector is full: stop reading members (a later pass resumes)."""


def member_name(name: str) -> str:
    """`name` safe for a locator: no control characters or `#`, at most 120 characters."""
    cleaned = _UNSAFE.sub("_", name).strip() or "unnamed"
    return cleaned[-_NAME_CHARS:]


def member_limits(limits: ExtractionLimits) -> ExtractionLimits:
    """A member's own reader's limits: the container's, unpaced."""
    return replace(limits, max_passages=_UNPACED_PASSAGES, max_document_chars=_UNPACED_CHARS)


def member_allowance(limits: ExtractionLimits) -> PassAllowance:
    """A member's own page and OCR allowance: one document's caps, independent of the pass."""
    return PassAllowance(pages=limits.max_document_pages, ocr_pages=limits.max_document_ocr_pages)


def nested_too_deep(depth: int) -> bool:
    """Whether a member at `depth` (the top-level document is 0) is past the bound."""
    return depth > MAX_NESTING_DEPTH


def add_member(
    collector: UnitCollector, gaps: list[str], prefix: str, result: ExtractionResult
) -> None:
    """The member's units and gaps under `prefix`; `MemberFullError` once the collector is full."""
    if result.status not in (JobStatus.STAGED, JobStatus.PARTIAL):
        gaps.append(f"{prefix}: {result.reason or 'unreadable'}")
        return
    for gap in result.gaps:
        gaps.append(f"{prefix}#{gap}")
    for unit in result.units:
        if not collector.add(f"{prefix}#{unit.locator}", unit.text, unit.method, unit.confidence):
            raise MemberFullError


def depth_gap(prefix: str) -> str:
    return f"{prefix}: {NESTING_DEPTH_EXCEEDED}"

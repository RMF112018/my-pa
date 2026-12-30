"""MPI-DDEP 07: the stored research records as the hand-over reads them.

The rows and their writers come from `Records` and `BookRows` (PostgreSQL in the product). Here
their bytes are read, and refused when they are of another request.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from my_pa.application.joint_research import Evidence, digest
from my_pa.application.joint_research_bridge import Earlier
from my_pa.application.research_codec import read_earlier, read_evidence
from my_pa.domain.meeting.research_record import Kept

__all__ = ["EvidenceNotReadError", "StoredBook", "StoredReader"]


class EvidenceNotReadError(Exception):
    """The reader stored nothing for this request, or something that is not of it."""


class Records(Protocol):
    def evidence(self, request_id: str) -> Kept | None: ...


class BookRows(Protocol):
    def used_attempts(self) -> Collection[str]: ...

    def use(self, attempt_ids: Collection[str]) -> bool: ...

    def earlier(self, meeting_id: str) -> bytes | None: ...


@dataclass(frozen=True, slots=True)
class StoredReader:
    """`IndependentReader`: what the reader's own login stored that it found."""

    records: Records

    def read_sources(self, request: Mapping[str, Any], cutoff: datetime) -> Evidence:
        kept = self.records.evidence(request["request_id"])
        if kept is None:
            raise EvidenceNotReadError
        found = read_evidence(kept.body)
        seen = [one.observed_at for one in found.receipts]
        seen += [one.observed_at for one in found.enumerations]
        if found.request_sha256 != digest(request) or any(at > kept.written_at for at in seen):
            raise EvidenceNotReadError
        return found


@dataclass(frozen=True, slots=True)
class StoredBook:
    """`ResearchBook`."""

    rows: BookRows

    def used_attempts(self) -> Collection[str]:
        return self.rows.used_attempts()

    def use(self, attempt_ids: Collection[str]) -> bool:
        return self.rows.use(attempt_ids)

    def earlier(self, meeting_id: str) -> Earlier | None:
        body = self.rows.earlier(meeting_id)
        try:
            return None if body is None else read_earlier(body)
        except (KeyError, TypeError, ValueError):
            return None  # one that cannot be read is no basis: the refresh is refused and told

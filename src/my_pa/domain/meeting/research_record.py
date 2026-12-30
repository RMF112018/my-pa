"""MPI-DDEP 07: one record of the research side's stores, and who has which part there."""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

__all__ = ["Kept", "Roster"]


@dataclass(frozen=True, slots=True)
class Kept:
    """One record of an append-only store: its bytes, and who wrote it and when.

    `written_by` and `written_at` are the store's own, never taken from the bytes.
    """

    body: bytes
    written_by: str
    written_at: datetime

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()


@dataclass(frozen=True, slots=True)
class Roster:
    """Who is who for one request, by authenticated name."""

    owner: str
    controllers: frozenset[str]
    readers: frozenset[str]
    workers: frozenset[str]

    def separate(self, workers: Collection[str]) -> bool:
        parts = [{self.owner}, self.controllers, self.readers, self.workers | set(workers)]
        names = [name for part in parts for name in part]
        return bool(self.owner and self.readers) and len(names) == len(set(names))

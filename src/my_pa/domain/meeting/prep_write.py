"""MPI-DDEP 07: what one native prep write is allowed to store, and the proof that it did.

`PrepWriteOrder` is laid before the write. It names everything that the write itself checks
again, in its own transaction. `PrepWriteReceipt` is stored in that same transaction.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from my_pa.domain.meeting.prep import PrepItemInput

__all__ = ["PrepWriteOrder", "PrepWriteReceipt", "items_sha256"]


def items_sha256(items: Sequence[PrepItemInput]) -> str:
    said = json.dumps([item.document() for item in items], sort_keys=True)
    return hashlib.sha256(said.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class PrepWriteOrder:
    job_id: str
    attempt: int
    meeting_id: str
    #: `None`: the Meeting is of no project, and the register is recorded as not applicable.
    project_id: str | None
    #: The version of the Meeting that the research was made for.
    meeting_version: int
    register_id: str
    register_version: str
    body: bytes = field(repr=False)
    items: tuple[PrepItemInput, ...] = field(repr=False)
    #: The document that the body was made from, and what the attempt was asked and admitted for.
    document_sha256: str = ""
    assignment_sha256: str = ""
    request_sha256: str = ""
    evidence_sha256: str = ""
    proof_sha256: str = ""
    request_id: str = ""
    #: The reader's judgement of this finished brief as a whole. Without one nothing is written.
    reading_sha256: str = ""
    #: The reader's judgement of each text in it, sorted. Each has to count still at the write.
    judgements: tuple[str, ...] = ()
    #: Of a first prep: what its refresh is compared with. Stored with the prep or not at all.
    basis: bytes | None = field(default=None, repr=False)

    @property
    def body_sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    @property
    def items_sha256(self) -> str:
        return items_sha256(self.items)

    @property
    def expected_known(self) -> bool:
        return any(item.expected_discussion for item in self.items)


@dataclass(frozen=True, slots=True)
class PrepWriteReceipt:
    job_id: str
    attempt: int
    meeting_id: str
    expected_head: int
    committed_version: int
    prep_version_id: str
    prep_run_id: str
    body_sha256: str
    #: Of the text as My PA stored it, with its last line.
    stored_sha256: str
    register_id: str
    expected_register_version: str
    committed_register_version: str
    committed_at: datetime

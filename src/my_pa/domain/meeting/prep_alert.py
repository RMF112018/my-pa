"""MPI-DDEP 07: a fact about the prep service that somebody has to know, stored once.

Its id is made from the fact and not from the moment it was found, so whoever finds it, before a
crash or after one, stores the same row.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from my_pa.domain.meeting.notebook_notice import Notice, NoticeState

__all__ = ["AlertKind", "ServiceAlert"]


class AlertKind(StrEnum):
    NO_JOB = "no_job"
    JOB_HELD = "job_held"
    FOREIGN_WRITER = "foreign_writer"
    NOT_STARTED = "service_not_started"
    VOLUME_MISSING = "attempts_volume_missing"
    DELIVERY_UNCERTAIN = "delivery_uncertain"
    #: Another document has the notebook's name. Nothing was replaced; a person looks which of
    #: them was written in.
    DUPLICATE_NOTEBOOK = "duplicate_notebook"
    MISSING_NOTEBOOK = "missing_notebook"
    #: Its deadline is over and no prep of that phase was verified. A notebook without a prep
    #: is no prep.
    INITIAL_MISSED = "initial_prep_missed"
    REFRESH_MISSED = "refresh_missed"
    #: What the refresh has to be compared with is not there, so it can only be refused.
    NO_BASIS = "no_basis_for_the_refresh"
    #: The register changed after the prep was committed. The prep stays; a refresh is owed.
    REFRESH_DUE = "refresh_due"
    ENROLLMENT_HELD = "enrollment_held"
    #: Wakes were sent and nobody asked for the job: the mail does not arrive, or what should
    #: start on it does not.
    WAKE_UNANSWERED = "wake_unanswered"
    #: Wakes did not go out at all: the mail server, the login or the password file.
    WAKE_NOT_SENT = "wake_not_sent"
    #: Research for a Meeting came to an end without a result (`meeting.research_exchange`).
    RESEARCH_ENDED = "research_ended_without_a_result"
    #: A role outside did not take its work, did not finish it, or no wake to it goes out.
    RESEARCH_SILENT = "research_role_silent"
    #: Something of a request is still there that should be gone by the owner's rule.
    RESEARCH_KEPT = "research_not_erased"
    #: The new step may not have the Meeting, and the older step is switched off.
    NO_OWNER = "no_owner"


@dataclass(frozen=True, slots=True)
class ServiceAlert:
    kind: AlertKind
    meeting_id: str | None = None
    #: When the Meeting starts; a moved one is another fact.
    start_at: datetime | None = None
    #: What makes this fact another one than the last of its kind.
    of: str = ""
    #: For the reader: closed words, ids and times. No title, name or line of a prep.
    said: Mapping[str, object] = field(default_factory=dict)

    @property
    def notice_id(self) -> str:
        start = None if self.start_at is None else self.start_at.timestamp()
        parts = ["service", self.kind.value, self.meeting_id, start, self.of]
        return "ntc_" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]

    def notice(self, now: datetime) -> Notice:
        content: dict[str, object] = {
            "kind": self.kind.value,
            "meeting_id": self.meeting_id,
            "meeting_start_at": None if self.start_at is None else self.start_at.isoformat(),
            "found_at": now.isoformat(),
            **self.said,
        }
        return Notice(
            notice_id=self.notice_id,
            ledger=None,
            meeting_id=self.meeting_id or "",
            state=NoticeState.PENDING,
            created_at=now,
            updated_at=now,
            content=content,
        )

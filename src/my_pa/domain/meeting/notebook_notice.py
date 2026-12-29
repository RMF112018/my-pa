"""One notice about a held refresh: what is told, once, and what is known of its telling.

MPI-DDEP 07 service, SI-06. The intent to tell is stored in the same transaction as the hold
itself, in either ledger, so a crash between the two loses nothing. Its id is made from what it
says, so the same notice is the same row whoever stores it, and a Meeting that moves has a new
deadline and with it a new notice.

`SENT` is written only after the receiver acknowledged. A telling whose end nobody knows is
`UNCERTAIN`: it is asked about, by its id, and never simply told again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from my_pa.domain.meeting.held_refresh import HeldRefresh, Milestone, notice_of

__all__ = [
    "Ledger",
    "Notice",
    "NoticeCounts",
    "NoticeState",
    "live_notices",
    "notice_id",
    "notice_of_hold",
]


class Ledger(StrEnum):
    """Which ledger has the notebook that the notice is about."""

    EDITIONS = "editions"
    OLDER = "older"


class NoticeState(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    UNCERTAIN = "uncertain"
    SENT = "sent"
    #: What it says no longer holds, and it was not told before that.
    WITHDRAWN = "withdrawn"


@dataclass(frozen=True, slots=True)
class Notice:
    notice_id: str
    #: `None`: no notebook's, but an alert of the service itself (`prep_alert`).
    ledger: Ledger | None
    meeting_id: str
    state: NoticeState
    created_at: datetime
    updated_at: datetime
    #: What is told. Ids, times and closed words: no title, name or line of a prep.
    content: Mapping[str, object] = field(default_factory=dict)
    attempts: int = 0
    #: Not before then: the next try, or the end of the lease of the one who is telling it.
    next_attempt_at: datetime | None = None
    sent_at: datetime | None = None
    reason: str | None = None
    row_version: int = 1


@dataclass(frozen=True, slots=True)
class NoticeCounts:
    pending: int = 0
    sending: int = 0
    uncertain: int = 0
    oldest_at: datetime | None = None

    @property
    def waiting(self) -> int:
        return self.pending + self.sending + self.uncertain


def _moment(held: HeldRefresh, milestone: Milestone) -> datetime | None:
    if milestone is Milestone.DEADLINE:
        return held.deadline_at
    return held.start_at if milestone is Milestone.START else None


def notice_id(ledger: Ledger, held: HeldRefresh, milestone: Milestone) -> str:
    """The same for the same fact. When it was found does not depend on when the Meeting is;
    a deadline and a start do."""
    moment = _moment(held, milestone)
    parts = [
        ledger.value, held.meeting_id, held.edition_id, held.prior_prep_version,
        held.prep_version, held.prep_sha256, held.outcome.value, milestone.value,
        None if moment is None else moment.timestamp(),
    ]  # fmt: skip
    return "ntc_" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def notice_of_hold(
    ledger: Ledger, held: HeldRefresh, milestone: Milestone, now: datetime
) -> Notice:
    content = {
        name: value.isoformat() if isinstance(value, datetime) else value
        for name, value in notice_of(held, milestone).items()
    }
    return Notice(
        notice_id=notice_id(ledger, held, milestone),
        ledger=ledger,
        meeting_id=held.meeting_id,
        state=NoticeState.PENDING,
        created_at=now,
        updated_at=now,
        content=content,
    )


def live_notices(ledger: Ledger, holds: Iterable[HeldRefresh], now: datetime) -> tuple[Notice, ...]:
    """Every notice that still says something true, as it would be written now."""
    return tuple(
        notice_of_hold(ledger, held, milestone, now)
        for held in holds
        if held.is_open
        for milestone in held.told
    )

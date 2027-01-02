"""MPI-DDEP 08: whether research about real Meetings may go on. One gate, asked by every part.

The owner approves it once, for the preparation of Meetings as a whole: every series there is and
every one to come (owner, 2027-01-02). The approval is a record of the research store, of the kind
`approval`. The database lets only the login of the owner store it, and only that login withdraw
it. No process of the plane has that login, and no setting stands for an approval. A series or a
Meeting is left out by the standing exclusions of the dispatcher, not here.

**It ends** when it is withdrawn, or when that login is no longer the owner; then everything that
asks here stops at once. The newest counts alone: after its withdrawal an older one does not come
back. It has no end date. It never covers another pipeline than the preparation of Meetings.

**Every record carries one mark**, `synthetic`. A gate with a store behind it lets only `false`
pass: where the data is real, nothing may call itself invented and so pass without an approval.
`INVENTED` lets only `true` pass. It is what each part takes when nobody gives it a gate, and no
setting of the product can choose it for real data.

Nothing is remembered: each question reads the store again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from my_pa.domain.meeting.research_record import Kept

__all__ = [
    "APPROVAL",
    "INVENTED",
    "MEETING_PIPELINE",
    "NOT_APPROVED",
    "Gate",
    "approval_bytes",
]

#: The name of the record.
APPROVAL: Final = "real-research:meeting-preparation"
SCHEMA: Final = "real-research-approval-v1"
NOT_APPROVED: Final = "real_research_not_approved"
#: The one pipeline that can be approved.
MEETING_PIPELINE: Final = "MPI-DDEP"
#: What is approved, in words that stand in the record itself.
STATEMENT: Final = (
    "The researchers and the synthesizer outside My PA may read what My PA lists for the coming"
    " Meetings of every series, also of later ones, and My PA may make preps from what they"
    " return. This stands until it is withdrawn."
)


def approval_bytes(now: datetime) -> bytes:
    # `approved_at` makes two approvals two records, so that a withdrawal means one of them.
    said = {"schema": SCHEMA, "approved_at": now.isoformat(), "statement": STATEMENT}
    return json.dumps(said, sort_keys=True).encode()


def _stands(kept: Kept) -> bool:
    try:
        said = json.loads(kept.body)
        return (said["schema"], said["statement"]) == (SCHEMA, STATEMENT)
    except (KeyError, TypeError, ValueError):
        return False


@dataclass(frozen=True, slots=True)
class Gate:
    #: The newest approval, or `None`: there is none, it was withdrawn, or who wrote it is not
    #: the owner any more.
    newest: Callable[[], Kept | None] | None = None

    @property
    def mark(self) -> bool:
        """What a new request says of itself."""
        return self.newest is None

    def fault(self, mark: object, pipeline: object) -> str | None:
        """Why a record with this mark may not pass, in a closed word."""
        if mark is not self.mark:
            return "not_synthetic" if self.newest is None else "invented_mark_on_real_data"
        if self.newest is None:
            return None
        kept = self.newest() if pipeline == MEETING_PIPELINE else None
        return None if kept is not None and _stands(kept) else NOT_APPROVED


#: The whole database is invented. The default of every part.
INVENTED: Final = Gate()

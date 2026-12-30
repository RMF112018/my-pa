"""MPI-DDEP 07: the finished brief as a whole, as the independent reader judges it.

Each text of a brief was judged by itself before. That says nothing of where it stands, what is
beside it, or what a page as a whole makes a reader believe. So the reader also reads the finished
brief: the very bytes, the titles and questions of the prep's items, and the change pages of an
update. `ToRead` has these, and `subject` names all that the judgement is bound to: the job, the
attempt and its assignment, the request, its scopes and cutoff, the version of the Meeting and of
the register, the evidence, and the digest of every part with its topic, claims and places.

`PrepHandover.to_read` makes it without a write. The hand-over makes it again and asks for a
judgement of exactly this subject, and the write asks once more, in its own transaction
(`fault_of`). A reading of other bytes is a reading of another brief.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from my_pa.application.brief_document import READING
from my_pa.application.joint_research import digest
from my_pa.domain.meeting.prep import PrepItemInput
from my_pa.domain.meeting.prep_write import PrepWriteOrder
from my_pa.domain.meeting.refresh_result import Delta

__all__ = ["SUBJECT", "ToRead", "fault_of"]

SUBJECT: Final = "prep-brief-to-read-v1"


@dataclass(frozen=True, slots=True)
class ToRead:
    """What the reader reads, and the record that its judgement has to name (`brief`)."""

    subject: Mapping[str, object]
    body: bytes = field(repr=False)
    items: tuple[PrepItemInput, ...] = field(repr=False)
    #: Of an update: what its change pages say.
    delta: Delta | None = field(default=None, repr=False)
    #: Each part with its topic, claims, places and digests.
    bound: tuple[Mapping[str, object], ...] = ()


def fault_of(order: PrepWriteOrder, reading: bytes | None) -> str | None:
    """Why this stored reading does not let the write store this order; `None`: it does."""
    if not order.reading_sha256 or reading is None:
        return "brief_not_read"
    try:
        said: dict[str, Any] = json.loads(reading)
        of = said["brief"]
        same = (
            of["schema"] == SUBJECT
            and (of["job_id"], of["attempt"]) == (order.job_id, order.attempt)
            and of["meeting_id"] == order.meeting_id
            and of["meeting_version"] == order.meeting_version
            and of["brief_sha256"] == order.body_sha256
            and of["items_sha256"] == order.items_sha256
            and of["register"] == f"{order.register_id}@{order.register_version}"
            and of["request_sha256"] == order.request_sha256
            and of["assignment_sha256"] == order.assignment_sha256
            and of["judgements_sha256"] == digest(list(order.judgements))
        )
        stands = said["schema"] == READING and said["verdict"] == "stands"
    except (KeyError, TypeError, ValueError):
        return "brief_not_read"
    return None if same and stands else "reading_of_another_brief"

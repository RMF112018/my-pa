"""Tell the notices of held refreshes, each once, and know which were told (MPI-DDEP 07, SI-06).

The rows come from `meeting_notebook_editions`, which stores each notice with its hold. This
step moves them: `pending` -> `sending` -> `sent`. It holds no transaction while it tells.

* `NotToldError` says that certainly nobody was told: the notice waits and is tried again.
* Any other failure, and a process that died while it was telling, leaves the notice
  `uncertain`. Then the receiver is asked whether it has this id. Yes: `sent`. No: `pending`.
  No answer: it stays uncertain, and the status shows it. It is never told again on a guess.
* A hold that ended meanwhile withdraws what was not told yet, in its own transaction. Telling
  begins with a compare-and-set, so of the two only one happens.

Without a sink nothing is told and nothing is lost: everything stays `pending` and is counted.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.application.meeting_notebook_delivery import backoff
from my_pa.domain.meeting.notebook_notice import Notice, NoticeCounts, NoticeState

__all__ = [
    "NotToldError",
    "NotebookNotices",
    "NoticeSink",
    "NoticeStore",
    "NoticeTick",
]

#: Longer than any one telling may take. After it, the one who was telling is taken for dead.
_LEASE: Final = timedelta(minutes=5)
_MOST: Final = 50


class NotToldError(Exception):
    """Certainly nobody was told."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class NoticeSink(Protocol):
    """Where notices go. `notice_id` is the receiver's key: the same id is the same notice."""

    def tell(self, notice_id: str, content: Mapping[str, object]) -> None:
        """Return only after the receiver has it. `NotToldError`: it certainly has not."""
        ...

    def find(self, notice_id: str) -> bool | None:
        """Whether the receiver has it; `None`: it cannot be said."""
        ...


class NoticeStore(Protocol):
    def to_tell(self, now: datetime, limit: int) -> Sequence[Notice]:
        """Not told, and due: also one whose teller's lease is over. The oldest first.

        A waiting notice of a Meeting that has moved or was cancelled since is left out: it
        would say a time that no longer holds. The edition step brings it up to date."""
        ...

    def move(self, notice: Notice, expected_row_version: int) -> bool: ...

    def counts(self) -> NoticeCounts: ...


@dataclass(frozen=True, slots=True)
class NoticeTick:
    at: datetime
    outcomes: Mapping[str, int]
    left: NoticeCounts
    has_sink: bool

    def as_log(self) -> dict[str, object]:
        """The heartbeat: said in every tick, also when there is nothing to tell."""
        oldest = self.left.oldest_at
        return {
            "event": "notebook_notices.tick",
            "sink": self.has_sink,
            "pending": self.left.pending,
            "sending": self.left.sending,
            "uncertain": self.left.uncertain,
            "oldest_seconds": None if oldest is None else int((self.at - oldest).total_seconds()),
            **{f"now_{name}": count for name, count in sorted(self.outcomes.items())},
        }


@dataclass
class NotebookNotices:
    store: NoticeStore
    sink: NoticeSink | None
    clock: Callable[[], datetime]
    log: Callable[[Mapping[str, object]], None] = field(default=lambda fields: None)

    def run(self) -> NoticeTick:
        outcomes: dict[str, int] = {}
        if self.sink is not None:
            for notice in self.store.to_tell(self.clock(), _MOST):
                said = self._one(self.sink, notice)
                outcomes[said] = outcomes.get(said, 0) + 1
        tick = NoticeTick(self.clock(), outcomes, self.store.counts(), self.sink is not None)
        self.log(tick.as_log())
        return tick

    def _one(self, sink: NoticeSink, notice: Notice) -> str:
        if notice.state is NoticeState.SENDING:
            # Its lease is over: whoever was telling it did not come back to say how it ended.
            moved = self._moved(notice, NoticeState.UNCERTAIN, reason="teller_did_not_return")
            if moved is None:
                return "changed_meanwhile"
            notice = moved
        if notice.state is NoticeState.UNCERTAIN:
            return self._ask(sink, notice)
        now = self.clock()
        telling = self._moved(
            notice, NoticeState.SENDING, attempts=notice.attempts + 1, next_attempt_at=now + _LEASE
        )
        if telling is None:
            return "changed_meanwhile"
        try:
            sink.tell(telling.notice_id, telling.content)
        except NotToldError as error:
            return self._wait(telling, NoticeState.PENDING, error.code)
        except Exception:
            return self._wait(telling, NoticeState.UNCERTAIN, "end_not_known", at_once=True)
        return self._sent(telling, "acknowledged")

    def _ask(self, sink: NoticeSink, notice: Notice) -> str:
        try:
            found = sink.find(notice.notice_id)
        except Exception:
            found = None
        if found:
            return self._sent(notice, "found_by_its_id")
        if found is None:
            again = replace(notice, attempts=notice.attempts + 1)
            return self._wait(again, NoticeState.UNCERTAIN, "end_not_known")
        return self._wait(notice, NoticeState.PENDING, "the_receiver_has_it_not", at_once=True)

    def _sent(self, notice: Notice, reason: str) -> str:
        now = self.clock()
        moved = self._moved(
            notice, NoticeState.SENT, sent_at=now, next_attempt_at=None, reason=reason
        )
        return "changed_meanwhile" if moved is None else "sent"

    def _wait(
        self, notice: Notice, state: NoticeState, reason: str, *, at_once: bool = False
    ) -> str:
        wait = timedelta(0) if at_once else backoff(max(1, notice.attempts))
        moved = self._moved(notice, state, reason=reason, next_attempt_at=self.clock() + wait)
        return "changed_meanwhile" if moved is None else state.value

    def _moved(self, notice: Notice, state: NoticeState, **changes: object) -> Notice | None:
        fields: dict[str, object] = {"reason": None, **changes}
        moved = replace(
            notice,
            state=state,
            updated_at=self.clock(),
            row_version=notice.row_version + 1,
            **fields,  # type: ignore[arg-type]
        )
        return moved if self.store.move(moved, notice.row_version) else None

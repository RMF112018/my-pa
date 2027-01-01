"""MPI-DDEP 08: the exchange between My PA and the researchers and the synthesizer outside.

`ResearchExchange.run` is one turn. What was asked and which wakes were laid stands in the
database, what came back in the request's folder, and `domain.meeting.research_exchange.plan`
says what follows. A process that dies at any point is carried on by the next turn:

* The row of a request is stored before its folder, and the folder before any wake.
* A wake is stored before it is laid, so the count of the hour can only be too high.
* `CLOSED.json` is written before the row is closed. What comes after it is not taken.

**What comes back is data and nothing more.** The files are read once, with a limit, and given as
bytes to `Deliver`, whose checks decide. Nothing in them is followed.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.application.research_cleaning import TEXTS_KEPT
from my_pa.domain.meeting.prep_dispatch import WakeNotSentError
from my_pa.domain.meeting.research_exchange import (
    BRIEF,
    CLOSED,
    REQUEST,
    RESULT,
    SUBJECTS,
    SYNTHESIS,
    Act,
    ActKind,
    Asked,
    ExchangePolicy,
    FolderError,
    Role,
    Wake,
    again,
    check,
    lane,
    may_wake,
    plan,
)

__all__ = [
    "ExchangeFolder",
    "ExchangeStore",
    "ExchangeTick",
    "ResearchExchange",
    "Returned",
    "RoleSender",
]

#: Before the folder's texts are erased, and this with them, or it would be written again.
_RESULT_IS_TOLD: Final = TEXTS_KEPT - timedelta(hours=1)
_HOUR: Final = timedelta(hours=1)
#: An end that nobody has to be told of.
_WELL: Final = frozenset({"handed_in", "not_wanted"})
#: Files are not replaced, so these stay as they are.
_FOR_GOOD: Final = frozenset({"too_large", "no_file"})
_CLOSED_SCHEMA: Final = "research-exchange-closed-v1"
_AGAIN_SCHEMA: Final = "research-exchange-again-v1"


@dataclass(frozen=True, slots=True)
class Returned:
    """What came back for one request. A role whose lane is missing is not in `lanes`."""

    asked: Asked
    lanes: Mapping[Role, bytes] = field(repr=False)
    synthesis: bytes = field(repr=False)
    brief: bytes = field(repr=False)


class ExchangeFolder(Protocol):
    def files(self, request_id: str) -> Mapping[str, datetime]:
        """The names in the request's folder and when each was written. Empty: no folder."""
        ...

    def read(self, request_id: str, name: str) -> bytes:
        """`FolderError`: not there, too large, or not readable now."""
        ...

    def write_new(self, request_id: str, name: str, body: bytes) -> bool:
        """`False`: there is one of this name already, and it was not touched."""
        ...


class ExchangeStore(Protocol):
    def add(self, asked: Asked) -> bool:
        """`False`: this request, or this attempt of its job, was asked before."""
        ...

    def open(self) -> Sequence[Asked]:
        """Those of Meetings. The daily briefing has a start of its own."""
        ...

    def close(self, request_id: str, outcome: str, at: datetime) -> None: ...

    def handed_in(self, since: datetime) -> Sequence[Asked]:
        """Those that were closed since then because their answer was taken."""
        ...

    def ended(self, request_id: str) -> str | None:
        """How it ended. `None`: it has not, or nobody asked."""
        ...

    def wakes(self, since: datetime) -> Sequence[Wake]:
        """Those of open requests, and all since then."""
        ...

    def lay(self, nonce: str, wake: Wake) -> None: ...

    def not_sent(self, nonce: str, reason: str) -> None: ...


class RoleSender(Protocol):
    """Never waits (`WakeDesk`)."""

    def emit(self, nonce: str, *subject: str) -> None: ...

    def unsent(self) -> Mapping[str, str]: ...


#: Takes what came back, and says what became of it in a closed word. `None`: it cannot say yet.
type Deliver = Callable[[Returned], str | None]


@dataclass(frozen=True, slots=True)
class ExchangeTick:
    open: int
    did: Mapping[str, int]
    #: What somebody has to be told: request, role, attempt and a closed word.
    alerts: tuple[Act, ...] = ()
    #: Requests that ended in this turn without a result, and how.
    ended: tuple[tuple[str, str], ...] = ()
    #: Why nobody was woken in this turn, if a rule of the day or the hour forbade it.
    held: str | None = None


@dataclass
class ResearchExchange:
    store: ExchangeStore
    folder: ExchangeFolder
    sender: RoleSender
    deliver: Deliver
    clock: Callable[[], datetime]
    token: Callable[[], str]
    policy: ExchangePolicy = field(default_factory=ExchangePolicy)
    #: Whether today's daily briefing has its research, and the roles are free again.
    daily_done: Callable[[], bool] = lambda: False
    #: Whether anybody still waits for this. A Meeting can be cancelled in the meantime.
    wanted: Callable[[Asked], bool] = lambda asked: True
    #: What `CHECK_<ROLE>.json` says of a report, from that and the role's reading file.
    checked: Callable[[Asked, Role, bytes, bytes], bytes] | None = None
    #: What became of an answer that was handed in, for `RESULT.json`. `None`: nobody knows yet.
    judged: Callable[[Asked], bytes | None] = lambda asked: None

    def ask(self, asked: Asked) -> bool:
        """`False`: it was asked before, and nothing is asked twice."""
        asked.with_files({})  # its times and roles are in order, or it is refused here
        if not self.store.add(asked):
            return False
        with suppress(FolderError):  # the next turn writes it, and wakes nobody before that
            self._request(asked)
        return True

    def run(self) -> ExchangeTick:
        now = self.clock()
        for nonce, reason in self.sender.unsent().items():
            self.store.not_sent(nonce, reason)
        did: Counter[str] = Counter()
        stored = {asked.request_id: asked for asked in self.store.open()}
        there = []
        for asked in stored.values():
            try:
                if not self.wanted(asked):
                    did[self._close(asked, "not_wanted", now)] += 1
                    continue
                files = self._files(asked, now)
                there.append(asked.with_files(files))
                did["checked"] += self._check(asked, files)
            except FolderError as error:
                did[f"folder:{error.reason}"] += 1
                if now >= asked.synthesis_due:  # nobody can hand in any more
                    self.store.close(asked.request_id, "late", now)
        done = self.daily_done()
        alerts = []
        for act in plan(there, self.store.wakes(now - _HOUR), self.policy, now, daily_done=done):
            if act.kind is ActKind.TELL:
                alerts.append(act)
                continue
            asked = stored[act.request_id]
            try:
                did[self._do(act, asked, now)] += 1
            except FolderError as error:
                did[f"folder:{error.reason}"] += 1
                if act.kind is ActKind.COLLECT and (
                    error.reason in _FOR_GOOD or now >= asked.synthesis_due
                ):
                    self.store.close(asked.request_id, "not_readable", now)
        held = may_wake(now, self.policy, done) if stored else None
        ends = [(one, self.store.ended(one)) for one in stored]
        badly = tuple((one, end) for one, end in ends if end is not None and end not in _WELL)
        done_now = {what: many for what, many in sorted(did.items()) if many}
        return ExchangeTick(len(stored), done_now, tuple(alerts), badly, held)

    def _files(self, asked: Asked, now: datetime) -> Mapping[str, datetime]:
        self._request(asked)  # what the researchers read is what was asked, at every turn
        files = self.folder.files(asked.request_id)
        # A clock of the NAS that is ahead must not make work look younger than it is.
        return {name: min(at, now) for name, at in files.items()}

    def _check(self, asked: Asked, files: Mapping[str, datetime]) -> int:
        """Before the synthesizer is woken. It holds up nobody, whatever goes wrong with it."""
        made = 0
        if self.checked is None or BRIEF in files:
            return made
        for role in asked.roles:
            if lane(role) not in files or check(role) in files:
                continue
            with suppress(Exception):
                name = json.loads(asked.body)["reading"][role.value]["file"]
                report = self.folder.read(asked.request_id, lane(role))
                said = self.checked(asked, role, report, self.folder.read(asked.request_id, name))
                made += self.folder.write_new(asked.request_id, check(role), said)
        return made

    def tell_results(self) -> int:
        """`CLOSED.json` says that an answer was taken, which is before anybody judged it."""
        made = 0
        for asked in self.store.handed_in(self.clock() - _RESULT_IS_TOLD):
            with suppress(FolderError):
                if RESULT in self.folder.files(asked.request_id):
                    continue
                if (said := self.judged(asked)) is not None:
                    made += self.folder.write_new(asked.request_id, RESULT, said)
        return made

    def _request(self, asked: Asked) -> None:
        if self.folder.write_new(asked.request_id, REQUEST, asked.body):
            return
        if self.folder.read(asked.request_id, REQUEST) != asked.body:
            raise FolderError("request_of_another")

    def _do(self, act: Act, asked: Asked, now: datetime) -> str:
        if act.kind is ActKind.WAKE:
            return self._wake(act, now)
        if act.kind is ActKind.AGAIN:
            assert act.role is not None  # noqa: S101 - `plan` gives one
            body = {"schema": _AGAIN_SCHEMA, "request_id": act.request_id,
                    "role": act.role.value, "attempt": act.attempt}  # fmt: skip
            self.folder.write_new(act.request_id, again(act.role, act.attempt), _json(body))
            return "again"
        if act.kind is ActKind.CLOSE:
            return self._close(asked, act.reason, now)
        # The answer is stored by `deliver` before anything here says that it is over. A second
        # turn after a crash delivers the same bytes, which `deliver` has to bear.
        returned = self._returned(asked)
        try:
            outcome = self.deliver(returned)
            if outcome is None:
                return "waits"  # whoever asked says when it is over (`wanted`)
        except Exception:
            # One return that nobody can take must not hold up the other requests.
            if now < asked.synthesis_due:
                return "deliver_failed"
            outcome = "not_delivered"
        return self._close(asked, outcome, now)

    def _wake(self, act: Act, now: datetime) -> str:
        assert act.role is not None  # noqa: S101 - `plan` gives one
        nonce = self.token()
        self.store.lay(nonce, Wake(act.request_id, act.role, act.attempt, now))
        try:
            self.sender.emit(nonce, SUBJECTS[act.role])
        except WakeNotSentError as error:
            if not error.maybe_sent:
                self.store.not_sent(nonce, error.reason)
            return f"wake:{error.reason}"
        return "wake"

    def _returned(self, asked: Asked) -> Returned:
        files = self.folder.files(asked.request_id)
        lanes = {
            role: self.folder.read(asked.request_id, lane(role))
            for role in asked.roles
            if lane(role) in files
        }
        synthesis = self.folder.read(asked.request_id, SYNTHESIS)
        return Returned(asked, lanes, synthesis, self.folder.read(asked.request_id, BRIEF))

    def _close(self, asked: Asked, outcome: str, now: datetime) -> str:
        body = {"schema": _CLOSED_SCHEMA, "request_id": asked.request_id, "outcome": outcome,
                "request_sha256": hashlib.sha256(asked.body).hexdigest()}  # fmt: skip
        self.folder.write_new(asked.request_id, CLOSED, _json(body))
        self.store.close(asked.request_id, outcome, now)
        return f"closed:{outcome}"


def _json(record: Mapping[str, object]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"

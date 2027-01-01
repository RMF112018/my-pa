"""Stand-ins for the researchers outside, over a real files workspace. Everything is invented."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path

from my_pa.application.meeting_notebook_editions import WorkspaceCopies
from my_pa.application.research_exchange import (
    ExchangeStore,
    ExchangeTick,
    ResearchExchange,
    Returned,
)
from my_pa.domain.meeting.prep_dispatch import WakeNotSentError
from my_pa.domain.meeting.research_exchange import SUBJECTS, Asked, Role, Wake, lane, taken
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.research_exchange_folder import WorkspaceExchange

MINUTE = timedelta(minutes=1)
#: Tuesday 19 January 2027, 10:00 in New York.
NOW = datetime(2027, 1, 19, 15, 0, tzinfo=UTC)
ROOT = "Synthetic/Exchange"
TWO = (Role.DOCUMENTS, Role.MEETINGS)


def asked(name: str = "req_synthetic1", roles: tuple[Role, ...] = TWO, **changes: object) -> Asked:
    one = Asked(name, "MPI-DDEP", roles, b'{"synthetic":true}\n', NOW, NOW + 40 * MINUTE,
                NOW + 60 * MINUTE)  # fmt: skip
    return replace(one, **changes)  # type: ignore[arg-type]


@dataclass
class Rows:
    """`ExchangeStore` in memory."""

    rows: dict[str, Asked] = field(default_factory=dict)
    over: dict[str, str] = field(default_factory=dict)
    laid: dict[str, Wake] = field(default_factory=dict)

    def add(self, one: Asked) -> bool:
        if one.request_id in self.rows:
            return False
        self.rows[one.request_id] = one
        return True

    def open(self) -> Sequence[Asked]:
        return [one for name, one in self.rows.items() if name not in self.over]

    def close(self, request_id: str, outcome: str, at: datetime) -> None:
        self.over.setdefault(request_id, outcome)

    def handed_in(self, since: datetime) -> Sequence[Asked]:
        return [self.rows[name] for name, how in self.over.items() if how == "handed_in"]

    def ended(self, request_id: str) -> str | None:
        return self.over.get(request_id)

    def wakes(self, since: datetime) -> Sequence[Wake]:
        still = self.rows.keys() - self.over.keys()
        return [w for w in self.laid.values() if w.at > since or w.request_id in still]

    def lay(self, nonce: str, wake: Wake) -> None:
        self.laid[nonce] = wake

    def not_sent(self, nonce: str, reason: str) -> None:
        self.laid[nonce] = replace(self.laid[nonce], counts=False)


@dataclass
class Mail:
    """Keeps each wake. `down`: every one certainly fails, and is told a turn later."""

    sent: list[str] = field(default_factory=list)
    down: bool = False
    full: bool = False
    failed: dict[str, str] = field(default_factory=dict)

    def emit(self, nonce: str, *subject: str) -> None:
        if self.full:
            raise WakeNotSentError("too_many_waiting")
        if self.down:
            self.failed[nonce] = "server_unreachable"
        else:
            self.sent += subject

    def unsent(self) -> Mapping[str, str]:
        found, self.failed = self.failed, {}
        return found


class World:
    def __init__(self, root: Path, store: ExchangeStore | None = None) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.now, self.root = NOW, root
        self.files = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
        self.folder = WorkspaceExchange(
            self.files, WorkspaceCopies(self.files, lambda write: write()).create, ROOT
        )
        self.rows = Rows()
        self.mail = Mail()
        self.delivered: list[Returned] = []
        self.answer: Callable[[Returned], str] = lambda returned: "accepted"
        self.daily = False
        numbers = count(1)
        self.exchange = ResearchExchange(
            store=store or self.rows, folder=self.folder, sender=self.mail,
            deliver=self._deliver, clock=lambda: self.now,
            token=lambda: f"synthetic-wake-{next(numbers):06d}",
            daily_done=lambda: self.daily,
        )  # fmt: skip

    def _deliver(self, returned: Returned) -> str:
        self.delivered.append(returned)
        return self.answer(returned)

    def turn(self, minutes: float = 0) -> ExchangeTick:
        self.now = NOW + minutes * MINUTE
        return self.exchange.run()

    def put(self, one: Asked, name: str, body: bytes = b"{}\n") -> bool:
        """What a task outside writes, at the moment of this world."""
        made = self.folder.write_new(one.request_id, name, body)
        if made:
            at = self.now.timestamp()
            os.utime(self.path(one, name), (at, at))
        return made

    def path(self, one: Asked, name: str = "") -> Path:
        return self.root / ROOT / one.request_id / name

    def woken(self) -> list[Role]:
        """Whose subject went out since the last call."""
        names = {subject: role for role, subject in SUBJECTS.items()}
        found, self.mail.sent = [names[one] for one in self.mail.sent], []
        return found

    def research(self, one: Asked, *roles: Role) -> None:
        for role in roles or one.roles:
            assert self.put(one, taken(role, 1))
            assert self.put(one, lane(role), f"lane of {role.value}\n".encode())

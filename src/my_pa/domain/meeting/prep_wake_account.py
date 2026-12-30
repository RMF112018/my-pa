"""MPI-DDEP D2: which mail account can wake a worker. The settings ask it before anything runs.

No message here carries a value: an address is a person's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = ["WakeMailAccount"]

_ADDRESS: Final = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
_HOST: Final = re.compile(r"[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})*")
#: One mailbox answers to each of these.
_APPLE: Final = frozenset({"icloud.com", "me.com", "mac.com"})


def _mailbox(address: str) -> str:
    """The mailbox an address delivers to, so that an alias does not pass as another."""
    local, _, domain = address.lower().partition("@")
    local = local.partition("+")[0]
    if domain in ("gmail.com", "googlemail.com"):
        return f"{local.replace('.', '')}@gmail.com"
    return f"{local}@{'icloud.com' if domain in _APPLE else domain}"


@dataclass(frozen=True, slots=True)
class WakeMailAccount:
    """Where to send from and to. The password is a file, read for each message."""

    host: str
    sender: str
    recipient: str
    username: str
    password_file: Path
    port: int = 587
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not all(_ADDRESS.fullmatch(a) for a in (self.sender, self.recipient)):
            raise ValueError("the wake mail needs one plain address on each side")
        if _mailbox(self.sender) == _mailbox(self.recipient):
            raise ValueError("a mailbox that writes to itself does not wake the worker")
        if not _HOST.fullmatch(self.host) or not self.username.strip():
            raise ValueError("the wake mail needs a host name without a port, and a user name")
        if not 0 < self.port <= 65_535:
            raise ValueError("the wake mail needs a port")
        if not 0 < self.timeout_seconds <= 30:
            raise ValueError("the wake mail waits at most 30 seconds per step")

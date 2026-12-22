"""Ends everything a conversion started (WP-PDI-25 cycle 3), in the service's own process.

A converter's process group is killed when it ends (`tools`), but a program can
leave its group or session, and its parent. `adopt` makes the service a child
subreaper (`PR_SET_CHILD_SUBREAPER`), so whatever loses its parent becomes the
service's own child and stays below it, with or without an init in the container.
`end` then kills and reaps all that `/proc` shows below the service, round after
round, until nothing is: a killed process starts no more, and what it had just
started is found in the next round.

If something is still there after `SECONDS` (a process that starts others faster
than they can be found, or one the kernel cannot end), `SurvivorsError`: the
service stops, and with it the container and every process in it.

Only the `serve` command uses it. It would end every other child of its process.
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
import time
from pathlib import Path
from typing import Final

__all__ = ["Descendants", "SurvivorsError"]

_PR_SET_CHILD_SUBREAPER: Final = 36
#: The most one job's descendants may take to end.
SECONDS: Final = 10.0
_PAUSE: Final = 0.01


class SurvivorsError(Exception):
    """Something a conversion started could not be ended."""


def below(parents: dict[int, int], root: int) -> list[int]:
    """Every process under `root`, from each one's parent."""
    children: dict[int, list[int]] = {}
    for pid, parent in parents.items():
        children.setdefault(parent, []).append(pid)
    found: list[int] = []
    level = children.get(root, [])
    while level:
        found.extend(level)
        level = [pid for parent in level for pid in children.get(parent, []) if pid != root]
    return found


def parents(proc: Path = Path("/proc")) -> dict[int, int]:
    """Each process' parent, as `proc` shows it; one that ends meanwhile is left out."""
    found: dict[int, int] = {}
    for entry in proc.iterdir():
        if entry.name.isdigit():
            try:
                line = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            except (FileNotFoundError, ProcessLookupError):
                continue
            # `pid (name) state ppid ...`; the name may hold anything, `)` included.
            found[int(entry.name)] = int(line.rpartition(")")[2].split()[1])
    return found


class Descendants:
    """The descendants of this process (module docstring)."""

    def adopt(self) -> None:
        """Become the parent of every descendant that loses its own; `OSError` if refused."""
        linux = sys.platform == "linux"
        if not linux:
            raise OSError("no child subreaper")
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl")

    def end(self, seconds: float = SECONDS) -> None:
        """Kill and reap them all; `SurvivorsError` when some are left after `seconds`."""
        until = time.monotonic() + seconds
        while left := below(parents(), os.getpid()):
            if time.monotonic() >= until:
                raise SurvivorsError
            for pid in left:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
            self._reap()
            time.sleep(_PAUSE)

    @staticmethod
    def _reap() -> None:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return

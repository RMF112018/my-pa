"""Runs one converter program for the conversion service (WP-PDI-25): MPXJ or LibreOffice.

`SubprocessRunner` starts it through `launch` (its memory, file-size and CPU
limits, and the kernel kills it with the service), in a process group of its
own, with no stdin, its output discarded (a converter message can quote document
content) and a minimal environment (`HOME` and the temporary directory inside
the job's private directory). While it runs, `watch` is called at least every
quarter second: the service looks there whether the client is still connected,
and whatever `watch` raises ends the converter. However the call ends, the whole
group is killed and gone before it returns, then `sweep` ends what left the group
(the service gives it `descendants.Descendants.end`), so nothing writes in the
job's directory after it.

The runner is a port (`ToolRunner`) so the engines are tested through a fake
process boundary where the real tools are not installed.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, Protocol

__all__ = ["SubprocessRunner", "ToolRunner"]

_POLL: Final = 0.25
_KILL_ROUNDS: Final = 500
_LAUNCHER: Final = str(Path(__file__).with_name("launch.py"))
#: The converter's address space, and the largest file it may write.
MEMORY_BYTES: Final = 2 * 1024**3
FILE_BYTES: Final = 512 * 1024**2


class ToolRunner(Protocol):
    """Runs one converter: its exit status, or `None` when it was killed at its deadline."""

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None: ...


def _environment(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


class SubprocessRunner:
    """The real `ToolRunner` (module docstring)."""

    def __init__(
        self,
        watch: Callable[[], None] = lambda: None,
        sweep: Callable[[], None] = lambda: None,
    ) -> None:
        self._watch, self._sweep = watch, sweep

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None:
        limits = (os.getpid(), MEMORY_BYTES, FILE_BYTES, int(seconds) + 5)
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-I", _LAUNCHER, *map(str, limits), *argv],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=home,
            env=_environment(home),
            start_new_session=True,
            close_fds=True,
        )
        deadline = time.monotonic() + seconds
        status: int | None = None
        try:
            while status is None and time.monotonic() < deadline:
                self._watch()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    left = max(0.0, deadline - time.monotonic())
                    status = process.wait(timeout=min(_POLL, left))
        finally:
            _kill_group(process)
            self._sweep()
        return status


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    """Kill everything the converter started, and wait until none of it is left."""
    for _round in range(_KILL_ROUNDS):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # macOS: only zombies are left
            break
        process.wait()
        # A service that is a subreaper is now the parent of the others: until it has
        # reaped them they are zombies, and the group still answers a signal.
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-process.pid, os.WNOHANG)[0]:
                pass
        time.sleep(0.01)
    process.wait()

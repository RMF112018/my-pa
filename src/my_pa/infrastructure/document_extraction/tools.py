"""External converters run from the extraction child (WP-PDI-25): MPXJ and LibreOffice.

`run_tool` starts one converter in its own process group with no stdin, its
output discarded (a converter message can quote document content), a minimal
environment (no proxy or other network configuration; `HOME` and the temporary
directory inside the document's private scratch), and kills the whole group at
its deadline. It inherits the child's limits (`RLIMIT_AS`, `RLIMIT_CPU`,
`RLIMIT_FSIZE`), so a converter is memory-capped as the child is. While it
runs, the child's heartbeat is beaten so the watchdog never takes a working
converter for a stalled child; the deadline is the child's own.

The runner is a port (`ToolRunner`) so the converters' adapters are tested
through a fake process boundary where the real tools are not installed.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Protocol

from my_pa.infrastructure.document_extraction import heartbeat

__all__ = ["DEFAULT_TOOL_SECONDS", "SubprocessRunner", "ToolRunner", "tool_seconds"]

#: A converter's deadline when the child has none (in process: tests, the CLI).
DEFAULT_TOOL_SECONDS: Final = 300.0
_POLL: Final = 1.0


class ToolRunner(Protocol):
    """Runs one converter: its exit status, or `None` when it was killed at its deadline."""

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None: ...


def tool_seconds(hard_deadline: float | None) -> float:
    """Seconds a converter may run: to the child's hard deadline, else the default."""
    if hard_deadline is None:
        return DEFAULT_TOOL_SECONDS
    return max(1.0, hard_deadline - time.monotonic())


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

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=home,
            env=_environment(home),
            start_new_session=True,
            close_fds=True,
        )
        deadline = time.monotonic() + seconds
        try:
            while True:
                heartbeat.beat()
                try:
                    return process.wait(timeout=min(_POLL, max(0.0, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    if time.monotonic() < deadline:
                        continue
                return None
        finally:
            # Whatever the outcome, nothing the converter started outlives it.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()

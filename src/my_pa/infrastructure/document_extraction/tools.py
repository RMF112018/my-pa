"""External converters run from the extraction child (WP-PDI-25): MPXJ and LibreOffice.

`SubprocessRunner` starts one converter through the `confine` launcher, with no
stdin, its output discarded (a converter message can quote document content)
and a minimal environment (`HOME` and the temporary directory inside the
document's private scratch), and kills everything it started at its deadline. It
inherits the child's limits (`RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_FSIZE`), so a
converter is memory-capped as the child is. While it runs, the child's
heartbeat is beaten so the watchdog never takes a working converter for a
stalled child; the deadline is the child's own.

**No converter outlives its child** (B6). It stays in the child's process group,
which the worker kills whole however the child ended (`isolated`), and the
kernel kills it when the child dies (`confine`).

**No converter reaches a network** (B7). The kernel refuses it every socket but
a UNIX one (`confine`). Where that cannot be put in place on Linux the converter
does not run: `ConverterRefusedError`, `converter_unavailable`.

The runner is a port (`ToolRunner`) so the converters' adapters are tested
through a fake process boundary where the real tools are not installed.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Protocol

from my_pa.infrastructure.document_extraction import heartbeat

__all__ = [
    "DEFAULT_TOOL_SECONDS",
    "ConverterRefusedError",
    "SubprocessRunner",
    "ToolRunner",
    "tool_seconds",
]

#: A converter's deadline when the child has none (in process: tests, the CLI).
DEFAULT_TOOL_SECONDS: Final = 300.0
_POLL: Final = 1.0
_KILL_ROUNDS: Final = 500
_LAUNCHER: Final = str(Path(__file__).with_name("confine.py"))


class ConverterRefusedError(Exception):
    """The launcher could not confine the converter, so it was not run (`confine`)."""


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
    """The real `ToolRunner` (module docstring).

    `contained` is the extraction child's: it leads a session of its own, so the
    converter stays in its process group. In process (tests, a CLI) the caller's
    group is not ours to kill, and the converter gets one of its own.
    """

    def __init__(self, *, contained: bool = False) -> None:
        self._contained = contained

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None:
        reader, writer = os.pipe()
        try:
            process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                [sys.executable, "-I", _LAUNCHER, str(writer), str(os.getpid()), *argv],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=home,
                env=_environment(home),
                start_new_session=not self._contained,
                close_fds=True,
                pass_fds=(writer,),
            )
        except BaseException:
            os.close(reader)
            raise
        finally:
            os.close(writer)
        deadline = time.monotonic() + seconds
        status: int | None = None
        try:
            while status is None and time.monotonic() < deadline:
                heartbeat.beat()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    left = max(0.0, deadline - time.monotonic())
                    status = process.wait(timeout=min(_POLL, left))
        finally:
            # Whatever the outcome, nothing the converter started outlives it.
            if self._contained:
                _kill_rest_of_group()
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            refused = _refused(reader)
        if refused:
            raise ConverterRefusedError
        return status


def _refused(reader: int) -> bool:
    """Whether the launcher wrote its refusal: read without waiting for any holder."""
    os.set_blocking(reader, False)
    try:
        return bool(os.read(reader, 1))
    except BlockingIOError:
        return False
    finally:
        os.close(reader)


def _kill_rest_of_group() -> None:
    """Kill every process of this process's group but itself, until none is left."""
    for _attempt in range(_KILL_ROUNDS):
        found = _group_members()
        if not found:
            return
        for pid in found:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.01)


def _group_members() -> list[int]:
    """The live processes of this process's group, itself and zombies left out."""
    me, group = os.getpid(), os.getpgrp()
    if sys.platform == "linux":
        rows = _proc_rows()
    else:
        listing = subprocess.run(
            ["/bin/ps", "-axo", "pid=,pgid=,stat="],
            capture_output=True,
            text=True,
            check=False,
            start_new_session=True,  # never a member of the group it lists
        )
        fields = (line.split() for line in listing.stdout.splitlines())
        rows = [(int(row[0]), int(row[1]), row[2]) for row in fields if len(row) == 3]
    return [
        pid for pid, pgid, state in rows if pgid == group and pid != me and state[:1] not in "ZX"
    ]


def _proc_rows() -> list[tuple[int, int, str]]:
    rows: list[tuple[int, int, str]] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError, ValueError, IndexError):
            # `pid (name) state ppid pgrp ...`; the name may hold anything.
            fields = (entry / "stat").read_text(errors="replace").rpartition(")")[2].split()
            rows.append((int(entry.name), int(fields[2]), fields[0]))
    return rows

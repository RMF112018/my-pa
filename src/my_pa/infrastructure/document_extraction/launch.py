"""Starts one converter with its limits, tied to the service's life (WP-PDI-25).

Run as `python -I launch.py <parent pid> <memory> <file size> <seconds> <command...>`
by `tools.SubprocessRunner`; it sets, for itself and so for the converter:

* the most address space, file size and CPU time, and no core file;
* on Linux, that the kernel kills it when the service dies (`PR_SET_PDEATHSIG`)
  and takes it first when the container is out of memory, never the service;

then becomes the converter. Whatever it cannot set, it does not run without:
it exits `NOT_STARTED`. Only the standard library, so it starts quickly.
"""

from __future__ import annotations

import os
import resource
import signal
import sys
from collections.abc import Sequence
from typing import Final

__all__ = ["NOT_STARTED", "main"]

NOT_STARTED: Final = 97
_PR_SET_PDEATHSIG: Final = 1


def _tie_to_parent(parent: int) -> None:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")
    if os.getppid() != parent:  # it was gone before the call
        raise ProcessLookupError
    descriptor = os.open("/proc/self/oom_score_adj", os.O_WRONLY)
    try:
        os.write(descriptor, b"1000")
    finally:
        os.close(descriptor)


def main(argv: Sequence[str]) -> int:
    parent, memory, file_bytes, seconds = (int(value) for value in argv[:4])
    command = list(argv[4:])
    linux = sys.platform == "linux"
    try:
        for name, most in (
            ("RLIMIT_CORE", 0),
            ("RLIMIT_CPU", seconds),
            ("RLIMIT_FSIZE", file_bytes),
            ("RLIMIT_AS", memory),
        ):
            if name != "RLIMIT_AS" or linux:  # macOS does not enforce it, and may refuse it
                resource.setrlimit(getattr(resource, name), (most, most))
        if linux:
            _tie_to_parent(parent)
        os.execvpe(command[0], command, os.environ)  # noqa: S606 - no shell is wanted
    except Exception:
        return NOT_STARTED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

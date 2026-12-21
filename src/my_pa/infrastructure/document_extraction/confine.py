"""The converter launcher: ties a converter to its parent and takes the network away (WP-PDI-25).

`tools.SubprocessRunner` starts every converter (the JRE, LibreOffice) as
`python -I confine.py <refusal fd> <parent pid> <argv...>`. Before it executes
the converter this process, on Linux:

1. asks the kernel to kill it when its parent dies (`PR_SET_PDEATHSIG`; kept
   across `execve`), and stops if the parent is already gone;
2. gives up gaining privileges (`PR_SET_NO_NEW_PRIVS`), which also lets an
   unprivileged process install a filter;
3. installs a seccomp filter inherited by everything the converter starts:
   `socket` and `socketpair` are refused (`EACCES`) for every family but
   `AF_UNIX`, so no IPv4, IPv6 or other network socket can be made; io_uring,
   which can make sockets past a filter, is refused; a system call of another
   architecture or of the x32 table is refused as well;
4. proves the filter in itself: an IPv4 and an IPv6 socket must be refused and
   a UNIX one must open.

**It fails closed.** If any step fails, or the machine is not one it knows, the
converter is not executed: one byte is written to the refusal descriptor and it
exits. The document then waits as `converter_unavailable`. Elsewhere (macOS, a
development machine only) there is no such filter and the converter is executed
without it.

Standard library only, run by its path: it imports nothing of this package.
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import signal
import socket
import struct
import sys
from typing import Final

REFUSED_STATUS: Final = 97

_PR_SET_PDEATHSIG: Final = 1
_PR_SET_SECCOMP: Final = 22
_PR_SET_NO_NEW_PRIVS: Final = 38
_SECCOMP_MODE_FILTER: Final = 2
_ALLOW: Final = 0x7FFF0000
_ERRNO: Final = 0x00050000
_AF_UNIX: Final = 1
_IO_URING: Final = (425, 426, 427)
#: x32 system calls carry this bit in their number (x86_64 only).
_X32_BIT: Final = 0x40000000
#: machine -> (AUDIT_ARCH, socket, socketpair).
_MACHINES: Final = {
    "x86_64": (0xC000003E, 41, 53),
    "aarch64": (0xC00000B7, 198, 199),
}
# struct seccomp_data: nr, arch, instruction_pointer, args[6] (little endian).
_NR: Final = 0
_ARCH: Final = 4
_ARG0: Final = 16
_LOAD: Final = 0x20  # BPF_LD | BPF_W | BPF_ABS
_JEQ: Final = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_JGE: Final = 0x35  # BPF_JMP | BPF_JGE | BPF_K
_RET: Final = 0x06  # BPF_RET | BPF_K


def network_filter(machine: str) -> list[tuple[int, int, int, int]]:
    """The BPF steps `(code, jump if true, if false, k)` for `machine`; `KeyError` if unknown."""
    arch, make_socket, make_pair = _MACHINES[machine]
    refuse = _ERRNO | errno.EACCES
    body: list[tuple[int, int, int, int]] = [
        (_LOAD, 0, 0, _ARCH),
        (_JEQ, 1, 0, arch),
        (_RET, 0, 0, refuse),
        (_LOAD, 0, 0, _NR),
        (_JGE, 0, 1, _X32_BIT),
        (_RET, 0, 0, refuse),
    ]
    for number in _IO_URING:
        body += [(_JEQ, 0, 1, number), (_RET, 0, 0, refuse)]
    return [
        *body,
        (_JEQ, 2, 0, make_socket),
        (_JEQ, 1, 0, make_pair),
        (_RET, 0, 0, _ALLOW),
        (_LOAD, 0, 0, _ARG0),
        (_JEQ, 0, 1, _AF_UNIX),
        (_RET, 0, 0, _ALLOW),
        (_RET, 0, 0, refuse),
    ]


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _prctl(*arguments: int) -> None:
    call = ctypes.CDLL(None, use_errno=True).prctl
    values = [ctypes.c_ulong(value) for value in (*arguments, 0, 0, 0, 0)[:5]]
    if call(*values) != 0:
        raise OSError(ctypes.get_errno(), "prctl")


def _proved() -> bool:
    """The filter holds in this very process: no IP socket, and a UNIX one still opens."""
    for family in (socket.AF_INET, socket.AF_INET6):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            try:
                socket.socket(family, kind).close()
            except OSError as error:
                if error.errno != errno.EACCES:
                    return False
            else:
                return False
    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).close()
    return True


def confine(parent: int) -> None:
    """Steps 1 to 4 (module docstring); raises when any of them did not take."""
    _prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    if os.getppid() != parent:
        raise OSError(errno.ESRCH, "parent")
    _prctl(_PR_SET_NO_NEW_PRIVS, 1)
    program = b"".join(struct.pack("<HBBI", *step) for step in network_filter(platform.machine()))
    code = ctypes.create_string_buffer(program, len(program))
    wrapped = _Program(len(program) // 8, ctypes.cast(code, ctypes.c_void_p).value)
    _prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.addressof(wrapped))
    if not _proved():
        raise OSError(errno.EPERM, "filter")


def main(argv: list[str]) -> int:
    refusal, parent, command = int(argv[0]), int(argv[1]), argv[2:]
    try:
        os.set_inheritable(refusal, False)
        if sys.platform == "linux":
            confine(parent)
        os.execvpe(command[0], command, os.environ)  # noqa: S606 - fixed argv
    except Exception:
        os.write(refusal, b"x")
    return REFUSED_STATUS


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

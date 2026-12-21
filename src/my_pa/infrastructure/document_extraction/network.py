"""Whether this container has any way to a network (WP-PDI-25 cycle 2).

The converter container is started with `network_mode: none`; the service
refuses to work unless its own network namespace shows it (`refusal`), at
start-up and before every job. This needs no seccomp and no user namespace.

Everything here must hold, and anything that cannot be read or understood is a
refusal:

* `/proc/self/net/dev` lists `lo`, and besides it only fallback tunnel devices:
  the kernel puts one in every namespace for each tunnel module it has loaded.
  They are named in a closed list, must be down and must have no address.
* `/proc/self/net/route` has no route but loopback's, and every leaf of
  `/proc/self/net/fib_trie` (every IPv4 route and local address, in every table)
  is in 127.0.0.0/8.
* `/proc/self/net/if_inet6` has no address but `::1`. `/proc/self/net/ipv6_route`
  has no route but, on `lo`, the one to `::1` and the kernel's own entry that
  rejects everything.
* A UDP `connect` to a documentation address fails for want of a route or of the
  address family; for IPv6 also for want of a source address, which is what a
  kernel answers when IPv6 is there but off (`disable_ipv6`, as older Docker
  versions leave it: `lo` has no `::1`). It sends no packet: it only asks the kernel for a
  route.
"""

from __future__ import annotations

import errno
import socket
import struct
import sys
from collections.abc import Callable
from ipaddress import IPv4Address, IPv4Network, IPv6Address
from pathlib import Path
from typing import Final

__all__ = ["FALLBACK_TUNNELS", "interfaces", "refusal"]

#: The devices the tunnel modules create in every network namespace, by exact name.
FALLBACK_TUNNELS: Final = frozenset(
    {
        "erspan0",
        "gre0",
        "gretap0",
        "ip6_vti0",
        "ip6gre0",
        "ip6tnl0",
        "ip_vti0",
        "sit0",
        "tunl0",
    }
)
_LOOPBACK: Final = "lo"
_LOOPBACK_NET: Final = IPv4Network("127.0.0.0/8")
_IFF_UP: Final = 0x1
_RTF_REJECT: Final = 0x0200
_SIOCGIFADDR: Final = 0x8915
_NO_ROUTE: Final = frozenset({errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EAFNOSUPPORT})
#: TEST-NET-1 (RFC 5737) and the IPv6 documentation prefix (RFC 3849).
#: `EADDRNOTAVAIL` proves nothing for IPv4, where an address may come and go
#: beside a route that stands.
_PROBES: Final = (
    (socket.AF_INET, "192.0.2.1", _NO_ROUTE),
    (socket.AF_INET6, "2001:db8::1", _NO_ROUTE | {errno.EADDRNOTAVAIL}),
)


def interfaces(proc: Path = Path("/proc/self/net")) -> list[str]:
    """Every interface `/proc/self/net/dev` lists; `ValueError` if it is not that file."""
    lines = (proc / "dev").read_text(encoding="ascii").splitlines()
    if len(lines) < 3 or not lines[0].startswith("Inter-|") or "bytes" not in lines[1]:
        raise ValueError("dev")
    names = []
    for line in lines[2:]:
        name, colon, _counters = line.partition(":")
        if not colon or not name.strip():
            raise ValueError("dev")
        names.append(name.strip())
    return names


def _ipv4_address(name: str) -> str | None:
    """The interface's IPv4 address, up or down; `None` when it has none."""
    import fcntl

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as handle:
        try:
            answer = fcntl.ioctl(
                handle.fileno(), _SIOCGIFADDR, struct.pack("256s", name.encode("ascii"))
            )
        except OSError as error:
            if error.errno == errno.EADDRNOTAVAIL:
                return None
            raise
    return socket.inet_ntoa(answer[20:24])


def _connect(family: int, address: str) -> None:
    with socket.socket(family, socket.SOCK_DGRAM) as handle:
        handle.connect((address, 9))


def refusal(
    proc: Path = Path("/proc/self/net"),
    devices: Path = Path("/sys/class/net"),
    *,
    ipv4_address: Callable[[str], str | None] = _ipv4_address,
    connect: Callable[[int, str], None] = _connect,
) -> str | None:
    """Why the converter must not run here, or `None` when it may (module docstring)."""
    if not sys.platform.startswith("linux") and proc == Path("/proc/self/net"):
        return "network_unreadable"
    try:
        return (
            _interface(proc, devices, ipv4_address)
            or _ipv4(proc)
            or _ipv6(proc)
            or _reachable(connect)
        )
    except (OSError, ValueError, IndexError):
        return "network_unreadable"


def _interface(proc: Path, devices: Path, ipv4_address: Callable[[str], str | None]) -> str | None:
    names = interfaces(proc)
    if _LOOPBACK not in names:
        return "network_unreadable"
    for name in names:
        if name == _LOOPBACK:
            continue
        if name not in FALLBACK_TUNNELS:
            return "network_interface"
        if int((devices / name / "flags").read_text(encoding="ascii"), 16) & _IFF_UP:
            return "network_interface_up"
        if ipv4_address(name) is not None:
            return "network_address"
    return None


def _ipv4(proc: Path) -> str | None:
    lines = (proc / "route").read_text(encoding="ascii").splitlines()
    if not lines or not lines[0].startswith("Iface"):
        raise ValueError("route")
    if any(line.split()[0] != _LOOPBACK for line in lines[1:]):
        return "network_route"
    leaves = [
        IPv4Address(line.strip().removeprefix("|-- "))
        for line in (proc / "fib_trie").read_text(encoding="ascii").splitlines()
        if line.strip().startswith("|-- ")
    ]
    if not leaves:
        raise ValueError("fib_trie")
    return None if all(leaf in _LOOPBACK_NET for leaf in leaves) else "network_route"


def _ipv6(proc: Path) -> str | None:
    for line in (proc / "if_inet6").read_text(encoding="ascii").splitlines():
        address, _index, _prefix, _scope, _flags, name = line.split()
        if name != _LOOPBACK or not IPv6Address(bytes.fromhex(address)).is_loopback:
            return "network_address"
    for line in (proc / "ipv6_route").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if len(fields) != 10:
            raise ValueError("ipv6_route")
        target, prefix = IPv6Address(bytes.fromhex(fields[0])), int(fields[1], 16)
        flags, name = int(fields[8], 16), fields[9]
        own = target.is_loopback and prefix == 128
        rejects = target.is_unspecified and prefix == 0 and flags & _RTF_REJECT
        if name != _LOOPBACK or not (own or rejects):
            return "network_route"
    return None


def _reachable(connect: Callable[[int, str], None]) -> str | None:
    for family, address, no_way in _PROBES:
        try:
            connect(family, address)
        except OSError as error:
            if error.errno in no_way:
                continue
            raise
        return "network_reachable"
    return None

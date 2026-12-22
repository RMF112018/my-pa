#!/usr/bin/env python3
"""Answer whether the owner's Mac has room to run a local model right now.

The cycles scheduler on the NAS calls the Mac's Ollama directly, so it cannot see
the Mac's memory. With `MY_PA_LOCAL_MODEL_CAPACITY_URL` pointing here, every sweep
asks this endpoint before it calls the model, and skips the pass (keeping its
work pending) unless the answer is `{"ok": true}` (owner, 2026-12-21).

The rule is the Mac's standing `mac-load-gate` capacity rule, plus the gate's
`model` slot:

* macOS memory pressure is normal (`kern.memorystatus_vm_pressure_level` == 1);
* free + inactive memory is at least `--min-available-mb` (default 3072);
* free swap is at least 256 MiB;
* the 1-minute load average is below the core count;
* no other session holds a `model` slot in `~/.mac-load-slots`.

`GET /capacity` answers 200 with the decision and its inputs; any other path is 404.
Standard library only; run it with `python3 -I`. It reads system counters and
the slot directory, and writes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SLOT_DIR = Path.home() / ".mac-load-slots"
MIN_SWAP_FREE_MB = 256


def _sysctl(name: str) -> str:
    # Fixed absolute binary; `name` is one of this file's literal counter names.
    return subprocess.run(  # noqa: S603
        ["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, check=True, timeout=5
    ).stdout.strip()


def pressure_level() -> int:
    """1 normal, 2 warn, 4 critical; unreadable counts as critical."""
    try:
        return int(_sysctl("kern.memorystatus_vm_pressure_level"))
    except (subprocess.SubprocessError, ValueError, OSError):
        return 4


def available_mb() -> int:
    """Free + inactive pages, in MiB (the gate's measure)."""
    out = subprocess.run(
        ["/usr/bin/vm_stat"], capture_output=True, text=True, check=True, timeout=5
    ).stdout
    page = int(re.search(r"page size of (\d+) bytes", out).group(1))  # type: ignore[union-attr]
    pages = 0
    for label in ("Pages free", "Pages inactive"):
        match = re.search(rf"^{label}:\s+(\d+)\.", out, re.M)
        pages += int(match.group(1)) if match else 0
    return pages * page // (1024 * 1024)


#: Reported when macOS has no swap file yet (total 0, as after a reboot): no swap
#: has been needed, so swap is not a constraint.
NO_SWAP_FILE_MB = 1 << 20


def parse_swap_free_mb(usage: str) -> int:
    """Free swap in MiB from `vm.swapusage`; `NO_SWAP_FILE_MB` when no swap file exists.

    macOS grows swap files on demand, so `total = 0.00M` means nothing has been
    swapped out, not that swap is exhausted. Unparseable text counts as 0 (busy).
    """
    total = re.search(r"total = ([0-9.]+)M", usage)
    free = re.search(r"free = ([0-9.]+)M", usage)
    if total is not None and float(total.group(1)) == 0.0:
        return NO_SWAP_FILE_MB
    return int(float(free.group(1))) if free else 0


def swap_free_mb() -> int:
    return parse_swap_free_mb(_sysctl("vm.swapusage"))


def load1() -> float:
    return float(_sysctl("vm.loadavg").strip("{} ").split()[0])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def model_slots_held() -> int:
    """Live `model` slots in the gate's directory (dead holders are ignored)."""
    held = 0
    for slot in SLOT_DIR.glob("model.*.slot"):
        try:
            found = re.search(r"^pid=(\d+)$", slot.read_text(), re.M)
        except OSError:
            continue
        if found and _alive(int(found.group(1))):
            held += 1
    return held


def decide(min_available_mb: int) -> dict[str, object]:
    try:
        facts: dict[str, object] = {
            "pressure": pressure_level(),
            "available_mb": available_mb(),
            "swap_free_mb": swap_free_mb(),
            "load1": load1(),
            "cores": os.cpu_count() or 1,
            "model_slots_held": model_slots_held(),
        }
    except Exception as error:  # any unreadable counter fails closed
        return {"ok": False, "reasons": [f"unreadable:{type(error).__name__}"]}
    reasons = []
    if facts["pressure"] != 1:
        reasons.append("memory_pressure")
    if int(facts["available_mb"]) < min_available_mb:  # type: ignore[call-overload]
        reasons.append("low_available_memory")
    if int(facts["swap_free_mb"]) < MIN_SWAP_FREE_MB:  # type: ignore[call-overload]
        reasons.append("low_swap")
    if float(facts["load1"]) >= int(facts["cores"]):  # type: ignore[arg-type,call-overload]
        reasons.append("cpu_load")
    if int(facts["model_slots_held"]) > 0:  # type: ignore[call-overload]
        reasons.append("model_slot_held")
    return {"ok": not reasons, "reasons": reasons, **facts}


def handler(
    min_available_mb: int, allowed: frozenset[str] = frozenset()
) -> type[BaseHTTPRequestHandler]:
    """The `/capacity` handler; with `allowed` set, any other client address gets 403."""

    class Capacity(BaseHTTPRequestHandler):
        # A client that stalls mid-request is dropped rather than holding the
        # single-threaded server.
        timeout = 5

        def do_GET(self) -> None:
            if allowed and self.client_address[0] not in allowed:
                self.send_error(403)
                return
            if self.path.split("?", 1)[0] != "/capacity":
                self.send_error(404)
                return
            body = json.dumps(decide(min_available_mb)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            pass  # the decision itself is logged by the caller's counts

    return Capacity


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", required=True, help="bind address, e.g. the Mac's tailnet IP")
    parser.add_argument("--port", type=int, default=11435)
    parser.add_argument("--min-available-mb", type=int, default=3072)
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        help="client address allowed to ask (repeatable), e.g. the NAS's tailnet IP; "
        "none given = any client that can reach the bind address",
    )
    parser.add_argument("--once", action="store_true", help="print one decision and exit")
    args = parser.parse_args()
    if args.once:
        print(json.dumps(decide(args.min_available_mb)))
        return
    # One request at a time: the scheduler asks once per sweep, and a burst of
    # requests must not become a burst of threads and `sysctl` children on the Mac.
    HTTPServer(
        (args.host, args.port), handler(args.min_available_mb, frozenset(args.allow))
    ).serve_forever()


if __name__ == "__main__":
    main()

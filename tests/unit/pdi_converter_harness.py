"""WP-PDI-25 cycle 2 test doubles around the conversion service.

`LocalConverter` is the `Converter` port over the service's own engines without a
socket: production code has no such class, on purpose. `Service` is the real
server in a thread, on a real socket.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from my_pa.infrastructure.document_extraction.convert import OPERATIONS, Conversion
from my_pa.infrastructure.document_extraction.convert_client import SocketConverter, greeting
from my_pa.infrastructure.document_extraction.convert_server import ConverterServer
from my_pa.infrastructure.document_extraction.engines import Engines, LibreOffice, MpxjTool
from my_pa.infrastructure.document_extraction.tools import ToolRunner


class FakeRunner:
    """Records each command; `act` plays the converter (writes its output) and returns."""

    def __init__(self, act: Any = None, status: int | None = 0) -> None:  # noqa: ANN401
        self.calls: list[tuple[list[str], float, Path]] = []
        self.act = act
        self.status = status

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None:
        self.calls.append((list(argv), seconds, home))
        if self.act is not None:
            self.act(list(argv), home)
        return self.status


class LocalConverter:
    def __init__(self, engines: Engines, runner: ToolRunner) -> None:
        self._engines, self._runner = engines, runner

    def versions(self) -> Mapping[str, str]:
        return self._engines.versions()

    def convert(
        self, operation: str, source: Path | bytes, target: Path, *, seconds: float
    ) -> Conversion:
        with tempfile.TemporaryDirectory() as made:
            directory = Path(made)
            data = source if isinstance(source, bytes) else source.read_bytes()
            (directory / f"document{OPERATIONS[operation].suffix}").write_bytes(data)
            outcome, converted = self._engines.run(operation, directory, self._runner, seconds)
            if outcome is Conversion.CONVERTED:
                shutil.copyfile(converted, target)
            return outcome


def office(soffice: str | Path | None, runner: ToolRunner) -> LocalConverter:
    """LibreOffice alone at `soffice`, run by `runner`."""
    engines = Engines(MpxjTool(None, None), LibreOffice(None if soffice is None else str(soffice)))
    return LocalConverter(engines, runner)


def mpxj(java: str, lib: str, runner: ToolRunner) -> LocalConverter:
    return LocalConverter(Engines(MpxjTool(java, lib), LibreOffice(None)), runner)


class Service:
    """`ConverterServer` on a socket of its own (a short path: macOS allows 103 bytes)."""

    def __init__(self, engines: Engines | None = None, **options: Any) -> None:  # noqa: ANN401
        self.directory = Path(tempfile.mkdtemp(prefix="pdic-", dir="/tmp"))
        self.path = self.directory / "c.sock"
        self.work = self.directory / "work"
        self.lines: list[dict[str, object]] = []
        self.server = ConverterServer(
            self.path,
            self.work,
            engines or Engines(MpxjTool(None, None), LibreOffice(None)),
            **{"refusal": lambda: None, "log": self.lines.append, **options},
        )
        self._running = True
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        self.server.serve(lambda: self._running)

    def __enter__(self) -> Service:
        self._thread.start()
        for _ in range(500):
            if self.path.exists() and greeting(str(self.path)) is not None:
                return self
            time.sleep(0.01)
        raise AssertionError("the service did not start")

    def __exit__(self, *_exc: object) -> None:
        self._running = False
        self._thread.join(20)
        shutil.rmtree(self.directory, ignore_errors=True)
        assert not self._thread.is_alive()

    @property
    def client(self) -> SocketConverter:
        return SocketConverter(str(self.path))

    def outcomes(self) -> list[object]:
        return [line["outcome"] for line in self.lines if line["event"] == "pdi_converter.job"]


def service(soffice: str | Path, **options: Any) -> Service:  # noqa: ANN401
    """The real service with a LibreOffice stand-in at `soffice`."""
    return Service(Engines(MpxjTool(None, None), LibreOffice(str(soffice))), **options)


def alive(pid: int) -> bool:
    listing = subprocess.run(  # noqa: S603 - fixed argv
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return bool(listing.stdout.strip()) and not listing.stdout.strip().startswith("Z")


def kill_extraction_child() -> None:
    """`SIGKILL` the extraction child this process started (`isolated`)."""
    listing = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, check=True
    )
    rows = [line.split(None, 2) for line in listing.stdout.splitlines()]
    (child,) = [int(pid) for pid, up, what in rows if int(up) == os.getpid() and " -I -c " in what]
    os.kill(child, signal.SIGKILL)


class KillsItsClient(Engines):
    """Its converter starts a helper, then the extraction child is killed hard; it stays."""

    def __init__(self, pids: Path) -> None:
        super().__init__(MpxjTool(None, None), LibreOffice(None))
        self._pids = pids

    def run(
        self, operation: str, directory: Path, runner: ToolRunner, seconds: float
    ) -> tuple[Conversion, Path]:
        def killer() -> None:
            for _ in range(500):
                if self._pids.exists() and len(self._pids.read_text().split()) == 2:
                    break
                time.sleep(0.02)
            kill_extraction_child()

        self._pids.unlink(missing_ok=True)
        threading.Thread(target=killer, daemon=True).start()
        script = f"sleep 60 & echo $! $$ > {self._pids}; wait"
        runner(["/bin/sh", "-c", script], seconds=seconds, home=directory)
        raise AssertionError("the converter outlived its client")

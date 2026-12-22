"""The conversion service of the `pdi-converter` container (WP-PDI-25 cycle 2).

It listens on a UNIX socket (`convert` has the protocol) and runs one job at a
time in one thread; while a job runs, another connection is told `busy`. One that
only asks for the greeting is no job: the next waits for it, never long.

* **No network, or no work.** `network.refusal` is asked at start-up (`serve`
  raises and the container exits) and on every connection before a job: anything
  but `None` and the client is told `refused`.
* **A job ends with its client.** While the converter runs the service watches
  the connection; when it closes, sends anything, or the job's own time is over,
  the converter's whole process group is killed (`tools`). So the client's
  deadline and the client's death both end it, across the two containers.
* **Nothing outlives a job.** The service is a child subreaper: a process that
  left the converter's group, session or parent is still below it, and is killed
  and reaped before the job's answer (`descendants`). If one cannot be, the
  service stops, and the container with it.
* **Nothing stays.** Each job works in a new private directory, removed when the
  job ends however it ends; what a crash left is removed at start-up.
* **Nothing is told.** The log has one line per job: the operation, the outcome
  and the seconds. No size, name, content or exception text.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import select
import shutil
import socket
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from my_pa.infrastructure.document_extraction import convert, network
from my_pa.infrastructure.document_extraction.convert import Conversion, ProtocolError
from my_pa.infrastructure.document_extraction.descendants import Descendants, SurvivorsError
from my_pa.infrastructure.document_extraction.engines import Engines
from my_pa.infrastructure.document_extraction.tools import SubprocessRunner

__all__ = ["ConverterServer", "NetworkPresentError"]

#: The most one conversion may take, whatever its client waits for.
JOB_SECONDS: Final = 3600.0
#: The most the bytes of one job may take to arrive, or to be taken back.
TRANSFER_SECONDS: Final = 300.0
#: The most a greeted client may take to ask for something.
REQUEST_SECONDS: Final = 5.0
_POLL: Final = 1.0
_JOB: Final = "job-"
_NO_ROOM: Final = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EFBIG})
_CREATE: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


class NetworkPresentError(Exception):
    """The container is not, or not provably, without a network: nothing is converted here."""


class _AbandonedError(Exception):
    """The client is gone."""


class ConverterServer:
    """Serves conversions on `path`, working under `work` (module docstring)."""

    def __init__(
        self,
        path: Path,
        work: Path,
        engines: Engines,
        *,
        refusal: Callable[[], str | None] = network.refusal,
        #: Ended after each job; only for a process that does nothing else.
        descendants: Descendants | None = None,
        log: Callable[[dict[str, object]], None] = lambda _line: None,
        max_input: int = convert.MAX_INPUT_BYTES,
        max_output: int = convert.MAX_OUTPUT_BYTES,
        job_seconds: float = JOB_SECONDS,
        transfer_seconds: float = TRANSFER_SECONDS,
    ) -> None:
        self._path, self._work, self._engines = path, work, engines
        self._refusal, self._log, self._descendants = refusal, log, descendants
        self._max_input, self._max_output = max_input, max_output
        self._job_seconds, self._transfer_seconds = job_seconds, transfer_seconds
        #: Where other clients are told `busy`: the listener, while a job runs.
        self._others: list[socket.socket] = []

    def serve(self, running: Callable[[], bool] = lambda: True) -> None:
        """Serve until `running` is false; `NetworkPresentError` when it must not start.

        `SurvivorsError` when what a job started could not be ended.
        """
        reason = self._refusal()
        if reason is not None:
            self._log({"event": "pdi_converter.refused", "reason": reason})
            raise NetworkPresentError(reason)
        if self._descendants is not None:
            self._descendants.adopt()
        self._clear_work()
        with self._listen() as listener:
            self._log({"event": "pdi_converter.ready"})
            try:
                while running():
                    if select.select([listener], [], [], _POLL)[0]:
                        self._accept(listener)
            finally:
                self._path.unlink(missing_ok=True)

    def _clear_work(self) -> None:
        self._work.mkdir(mode=0o700, parents=True, exist_ok=True)
        for left in self._work.glob(f"{_JOB}*"):
            shutil.rmtree(left)

    def _listen(self) -> socket.socket:
        with contextlib.suppress(FileNotFoundError):
            if not stat.S_ISSOCK(self._path.lstat().st_mode):
                raise ValueError("socket_path_taken")
            self._path.unlink()  # a service that was killed leaves its socket
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        before = os.umask(0o177)
        try:
            listener.bind(str(self._path))
        except BaseException:
            listener.close()
            raise
        finally:
            os.umask(before)
        listener.listen(8)
        listener.setblocking(False)
        return listener

    def _accept(self, listener: socket.socket) -> None:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        with client:
            client.setblocking(False)
            started, outcome, operation = time.monotonic(), "", ""
            try:
                reason = self._refusal()
                state = convert.READY if reason is None else convert.REFUSED
                self._send(client, convert.encode_hello(state, self._engines.versions()))
                if reason is not None:
                    outcome = convert.REFUSED
                    self._log({"event": "pdi_converter.refused", "reason": reason})
                    return
                operation = self._requested(client)
                self._others = [listener]
                outcome = self._job(client, operation)
            except _AbandonedError:
                outcome = "abandoned"
            except ProtocolError:
                outcome = "protocol"
            except SurvivorsError:
                outcome = "survivors"
                raise
            except Exception:
                outcome = "error"
            finally:
                self._others = []
                # A connection that asked nothing (a health check) is not a job.
                if operation or outcome not in ("abandoned", convert.REFUSED):
                    self._log(
                        {
                            "event": "pdi_converter.job",
                            "operation": operation or None,
                            "outcome": outcome or "stopped",
                            "seconds": round(time.monotonic() - started, 1),
                        }
                    )

    # --- one job ------------------------------------------------------------------

    def _requested(self, client: socket.socket) -> str:
        """The operation asked for, a known name; anything else is refused."""
        name = convert.decode_name(self._frame(client, convert.REQUEST, convert.MAX_NAME_BYTES))
        if name not in convert.OPERATIONS:
            self._send(client, convert.encode(convert.RESULT, convert.UNKNOWN_OPERATION))
            raise ProtocolError("operation")
        return name

    def _job(self, client: socket.socket, operation: str) -> str:
        until = time.monotonic() + self._transfer_seconds
        head = self._receive(client, convert.HEADER, until)
        size = convert.parse_header(head, convert.INPUT, 2**63)
        if size > self._max_input:
            self._send(client, convert.encode(convert.RESULT, Conversion.TOO_LARGE))
            return Conversion.TOO_LARGE
        directory = self._work / f"{_JOB}{secrets.token_hex(12)}"
        directory.mkdir(mode=0o700)
        try:
            self._send(client, convert.encode(convert.RESULT, convert.ACCEPTED))
            source = directory / f"document{convert.OPERATIONS[operation].suffix}"
            outcome, converted = Conversion.TOO_LARGE, source
            try:
                self._store(client, source, size)
                outcome, converted = self._engines.run(
                    operation,
                    directory,
                    SubprocessRunner(lambda: self._watch(client), self._sweep),
                    self._job_seconds,
                )
            except OSError as error:
                if error.errno not in _NO_ROOM:
                    raise
            if outcome is Conversion.CONVERTED:
                outcome = self._give(client, converted)
            else:
                self._send(client, convert.encode(convert.RESULT, outcome))
            return outcome
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def _sweep(self) -> None:
        if self._descendants is not None:
            self._descendants.end()

    def _store(self, client: socket.socket, source: Path, size: int) -> None:
        until = time.monotonic() + self._transfer_seconds
        with os.fdopen(os.open(source, _CREATE, 0o600), "wb") as handle:
            while size:
                data = self._some(client, size, until)
                handle.write(data)
                size -= len(data)

    def _give(self, client: socket.socket, converted: Path) -> Conversion:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(converted, flags), "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size > self._max_output:
                self._send(client, convert.encode(convert.RESULT, Conversion.TOO_LARGE))
                return Conversion.TOO_LARGE
            self._send(
                client,
                convert.encode(convert.RESULT, Conversion.CONVERTED)
                + convert.header(convert.OUTPUT, size),
            )
            until = time.monotonic() + self._transfer_seconds
            while size:
                data = handle.read(min(size, convert.CHUNK))
                if not data:
                    raise ProtocolError("output")
                self._send(client, data, until)
                size -= len(data)
        return Conversion.CONVERTED

    # --- the connection, never waiting on it past a bound --------------------------

    def _turn_away(self) -> None:
        """Tell whoever else connects while a job runs that the service is busy."""
        with contextlib.suppress(OSError):
            other, _ = self._others[0].accept()
            with other:
                other.setblocking(False)
                other.send(convert.encode_hello(convert.BUSY, self._engines.versions()))

    def _ready(self, client: socket.socket, until: float, *, write: bool = False) -> bool:
        """Whether `client` can be read (or written) now; answers other connections."""
        if time.monotonic() >= until:
            raise _AbandonedError
        reads = self._others if write else [client, *self._others]
        writes = [client] if write else []
        readable, writable, _ = select.select(reads, writes, [], _POLL)
        if self._others and self._others[0] in readable:
            self._turn_away()
        return client in writable or client in readable

    def _some(self, client: socket.socket, most: int, until: float) -> bytes:
        while not self._ready(client, until):
            pass
        try:
            data = client.recv(min(most, convert.CHUNK))
        except BlockingIOError:
            return b""
        except OSError:
            raise _AbandonedError from None
        if not data:
            raise _AbandonedError
        return data

    def _receive(self, client: socket.socket, size: int, until: float) -> bytes:
        data = b""
        while len(data) < size:
            data += self._some(client, size - len(data), until)
        return data

    def _frame(self, client: socket.socket, kind: int, most: int) -> bytes:
        until = time.monotonic() + min(REQUEST_SECONDS, self._transfer_seconds)
        head = self._receive(client, convert.HEADER, until)
        return self._receive(client, convert.parse_header(head, kind, most), until)

    def _send(self, client: socket.socket, data: bytes, until: float | None = None) -> None:
        end = time.monotonic() + self._transfer_seconds if until is None else until
        view = memoryview(data)
        while view:
            if not self._ready(client, end, write=True):
                continue
            try:
                view = view[client.send(view) :]
            except BlockingIOError:
                continue
            except OSError:
                raise _AbandonedError from None

    def _watch(self, client: socket.socket) -> None:
        """Called while the converter runs: raises, and so kills it, when the client is gone."""
        readable, _, _ = select.select([client, *self._others], [], [], 0)
        if self._others and self._others[0] in readable:
            self._turn_away()
        if client not in readable:
            return
        try:
            data = client.recv(1)
        except OSError:
            raise _AbandonedError from None
        raise ProtocolError("unasked") if data else _AbandonedError

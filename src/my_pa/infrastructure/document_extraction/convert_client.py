"""The extraction child's side of a conversion (WP-PDI-25 cycle 2; `convert`).

`SocketConverter` sends one document to the `pdi-converter` container and writes
what comes back to a private file the caller made. While it waits it beats the
child's heartbeat, so the watchdog never takes a working conversion for a
stalled child; the deadline is the child's own. Closing the connection ends the
job: at the deadline, or when this process dies however it dies, the service
sees it and kills the converter.

No socket, a refused or lost connection, a refusing service, one still busy after
a few seconds (it is ending the job of a client that died), or an answer outside
the protocol is `unavailable`: the document waits and is retried.
Nothing is ever converted here instead.
"""

from __future__ import annotations

import os
import socket
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Final

from my_pa.infrastructure.document_extraction import convert, heartbeat
from my_pa.infrastructure.document_extraction.convert import Conversion, ProtocolError

__all__ = ["HELLO_SECONDS", "SocketConverter", "greeting"]

#: The service answers at once, or it is not there to answer.
HELLO_SECONDS: Final = 10.0
_POLL: Final = 1.0
_AGAIN: Final = 0.25


class _LostError(Exception):
    """The connection ended or failed before the job did."""


class _DeadlineError(Exception):
    pass


class _Link:
    """One connection, every wait on it bounded by `until` and beaten."""

    def __init__(self, path: str, until: float) -> None:
        self.until = until
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.settimeout(_POLL)
        try:
            self._socket.connect(path)
        except OSError:
            self._socket.close()
            raise _LostError from None

    def close(self) -> None:
        self._socket.close()

    def _wait(self) -> None:
        heartbeat.beat()
        if time.monotonic() >= self.until:
            raise _DeadlineError

    def send(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            self._wait()
            try:
                view = view[self._socket.send(view) :]
            except TimeoutError:
                continue
            except OSError:
                raise _LostError from None

    def chunks(self, size: int) -> Iterator[bytes]:
        while size:
            self._wait()
            try:
                data = self._socket.recv(min(size, convert.CHUNK))
            except TimeoutError:
                continue
            except OSError:
                raise _LostError from None
            if not data:
                raise _LostError
            size -= len(data)
            yield data

    def read(self, kind: int, most: int) -> bytes:
        return b"".join(self.chunks(self.size(kind, most)))

    def size(self, kind: int, most: int) -> int:
        return convert.parse_header(b"".join(self.chunks(convert.HEADER)), kind, most)

    def name(self) -> str:
        return convert.decode_name(self.read(convert.RESULT, convert.MAX_NAME_BYTES))


def greeting(path: str, seconds: float = HELLO_SECONDS) -> tuple[str, dict[str, str]] | None:
    """The service's state and versions, or `None` when it does not answer."""
    try:
        link = _Link(path, time.monotonic() + seconds)
        try:
            return convert.decode_hello(link.read(convert.HELLO, convert.MAX_HELLO_BYTES))
        finally:
            link.close()
    except (_LostError, _DeadlineError, ProtocolError):
        return None


class SocketConverter:
    """The `Converter` over the service's socket at `path` (module docstring)."""

    def __init__(self, path: str) -> None:
        self._path = path

    def versions(self) -> Mapping[str, str]:
        found = greeting(self._path)
        return {} if found is None else found[1]

    def convert(
        self, operation: str, source: Path | bytes, target: Path, *, seconds: float
    ) -> Conversion:
        until = time.monotonic() + seconds
        try:
            link = self._admitted(min(until, time.monotonic() + HELLO_SECONDS))
        except (_LostError, _DeadlineError, ProtocolError):
            return Conversion.UNAVAILABLE
        try:
            link.until = until
            return self._job(link, operation, source, target)
        except _DeadlineError:
            return Conversion.TIMEOUT
        except (_LostError, ProtocolError):
            return Conversion.UNAVAILABLE
        finally:
            link.close()

    def _admitted(self, until: float) -> _Link:
        """A connection the service said `ready` on, asked for again while it is `busy`."""
        while True:
            link = _Link(self._path, until)
            state = ""
            try:
                state, _ = convert.decode_hello(link.read(convert.HELLO, convert.MAX_HELLO_BYTES))
                if state == convert.READY:
                    return link
            finally:
                if state != convert.READY:
                    link.close()
            if state != convert.BUSY:
                raise _LostError
            time.sleep(_AGAIN)

    def _job(self, link: _Link, operation: str, source: Path | bytes, target: Path) -> Conversion:
        size = len(source) if isinstance(source, bytes) else source.stat().st_size
        link.send(convert.encode(convert.REQUEST, operation) + convert.header(convert.INPUT, size))
        answer = link.name()
        if answer != convert.ACCEPTED:
            return _outcome(answer, refusal=True)
        try:
            if isinstance(source, bytes):
                link.send(source)
            else:
                self._send_file(link, source, size)
        except _LostError:
            # It ended the job before it had the whole document; it may have said why.
            return _outcome(link.name(), refusal=True)
        outcome = _outcome(link.name())
        if outcome is not Conversion.CONVERTED:
            return outcome
        size = link.size(convert.OUTPUT, convert.MAX_OUTPUT_BYTES)
        flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(target, flags), "wb") as handle:
            for data in link.chunks(size):
                handle.write(data)
        return Conversion.CONVERTED

    @staticmethod
    def _send_file(link: _Link, source: Path, size: int) -> None:
        with source.open("rb") as handle:
            while size:
                data = handle.read(min(size, convert.CHUNK))
                if not data:  # shorter than it was: the service sees the connection end
                    raise ProtocolError("input")
                link.send(data)
                size -= len(data)


def _outcome(name: str, *, refusal: bool = False) -> Conversion:
    try:
        outcome = Conversion(name)
    except ValueError:
        return Conversion.UNAVAILABLE
    if refusal and outcome is Conversion.CONVERTED:
        return Conversion.UNAVAILABLE
    return outcome

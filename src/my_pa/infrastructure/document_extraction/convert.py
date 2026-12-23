"""The port and the wire of a file conversion outside this process (WP-PDI-25 cycle 2).

`.mpp` and the legacy binary Office formats are converted by programs that parse
untrusted files and could open a network connection. They run only in the
`pdi-converter` container, which has no network (`convert_server`); the
extraction child reaches it over a UNIX socket (`convert_client`) and never
starts a converter itself: there is no in-process fallback.

One connection is one job, and one side speaks at a time:

1. the server's `HELLO`: its state (`ready`, `busy`, `refused`) and versions;
2. the client's `REQUEST`, one of `OPERATIONS`' names, then its `INPUT` header,
   which declares the size;
3. the server's `RESULT` `accepted` (or a refusal, and it closes);
4. the declared bytes;
5. the server's `RESULT`, one `Conversion`; after `converted`, its `OUTPUT`.

A frame is a magic, a type and a length. Every length is checked against the
reader's own bound before a byte of it is read, so neither side trusts the
other's sizes. The client names an operation and nothing else: no command, path,
option or file name crosses, and no password ever does.
"""

from __future__ import annotations

import json
import re
import struct
import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

__all__ = [
    "ACCEPTED",
    "BUSY",
    "CHUNK",
    "DEFAULT_CONVERSION_SECONDS",
    "ENGINES",
    "HEADER",
    "HELLO",
    "INPUT",
    "MAX_HELLO_BYTES",
    "MAX_INPUT_BYTES",
    "MAX_NAME_BYTES",
    "MAX_OUTPUT_BYTES",
    "OPERATIONS",
    "OUTPUT",
    "READY",
    "REFUSED",
    "REQUEST",
    "RESULT",
    "UNKNOWN_OPERATION",
    "Conversion",
    "Converter",
    "NoConverter",
    "Operation",
    "ProtocolError",
    "conversion_seconds",
    "decode_hello",
    "decode_name",
    "encode",
    "encode_hello",
    "header",
    "parse_header",
]

#: The largest document sent (`MY_PA_PDI_EXTRACTION_MAX_FILE_BYTES`' default) and
#: the largest converted copy taken back.
MAX_INPUT_BYTES: Final = 256 * 1024 * 1024
MAX_OUTPUT_BYTES: Final = 256 * 1024 * 1024
MAX_HELLO_BYTES: Final = 1024
MAX_NAME_BYTES: Final = 32
CHUNK: Final = 256 * 1024
#: A conversion's deadline when the child has none (in process: tests, the CLI).
DEFAULT_CONVERSION_SECONDS: Final = 300.0

_FRAME: Final = struct.Struct("!4sBQ")
_MAGIC: Final = b"PDC1"
HEADER: Final = _FRAME.size
HELLO, REQUEST, INPUT, RESULT, OUTPUT = 1, 2, 3, 4, 5

READY, BUSY, REFUSED = "ready", "busy", "refused"
_STATES: Final = frozenset({READY, BUSY, REFUSED})
ACCEPTED: Final = "accepted"
UNKNOWN_OPERATION: Final = "unknown_operation"
ENGINES: Final = ("mpxj", "libreoffice", "libheif")
_VERSION: Final = re.compile(r"[ -~]{1,160}")


class ProtocolError(Exception):
    """The other side did not speak this protocol, or passed one of its bounds."""


class Conversion(StrEnum):
    CONVERTED = "converted"
    #: The converter could not convert this file.
    FAILED = "failed"
    #: Stopped at a deadline.
    TIMEOUT = "timeout"
    #: No service, no engine, or the service refused, was busy or went away.
    UNAVAILABLE = "unavailable"
    #: The file, its converted copy or the work area is over a bound.
    TOO_LARGE = "too_large"


@dataclass(frozen=True, slots=True)
class Operation:
    """What the server converts, from what, to what, with which engine."""

    suffix: str
    target: str
    engine: str
    #: LibreOffice's export filter.
    export: str = ""


OPERATIONS: Final[Mapping[str, Operation]] = {
    "doc-docx": Operation(".doc", "docx", "libreoffice", "docx:MS Word 2007 XML"),
    "xls-xlsx": Operation(".xls", "xlsx", "libreoffice", "xlsx:Calc MS Excel 2007 XML"),
    "ppt-pptx": Operation(".ppt", "pptx", "libreoffice", "pptx:Impress MS PowerPoint 2007 XML"),
    "mpp-json": Operation(".mpp", "json", "mpxj"),
    # WP-NIX-6: an HEIC/HEIF photo's primary image as PNG (libheif `heif-convert`).
    "heif-png": Operation(".heic", "png", "libheif"),
}


class Converter(Protocol):
    """Converts one document into `target`, an existing private file of the caller's."""

    def versions(self) -> Mapping[str, str]: ...

    def convert(
        self, operation: str, source: Path | bytes, target: Path, *, seconds: float
    ) -> Conversion: ...


class NoConverter:
    """No service configured: every conversion waits."""

    def versions(self) -> Mapping[str, str]:
        return {}

    def convert(
        self, operation: str, source: Path | bytes, target: Path, *, seconds: float
    ) -> Conversion:
        return Conversion.UNAVAILABLE


def conversion_seconds(hard_deadline: float | None) -> float:
    """Seconds a conversion may take: to the child's hard deadline, else the default."""
    if hard_deadline is None:
        return DEFAULT_CONVERSION_SECONDS
    return max(1.0, hard_deadline - time.monotonic())


def header(kind: int, size: int) -> bytes:
    return _FRAME.pack(_MAGIC, kind, size)


def parse_header(data: bytes, kind: int, most: int) -> int:
    """The size a frame of `kind` declares; anything else, or over `most`, is refused."""
    if len(data) != HEADER:
        raise ProtocolError("header")
    magic, found, size = _FRAME.unpack(data)
    if magic != _MAGIC or found != kind:
        raise ProtocolError("frame")
    if size > most:
        raise ProtocolError("size")
    return int(size)


def encode(kind: int, name: str) -> bytes:
    data = name.encode("ascii")
    return header(kind, len(data)) + data


def decode_name(data: bytes) -> str:
    try:
        return data.decode("ascii")
    except UnicodeDecodeError:
        raise ProtocolError("name") from None


def encode_hello(state: str, versions: Mapping[str, str]) -> bytes:
    data = json.dumps({"state": state, "versions": dict(versions)}).encode("ascii")
    return header(HELLO, len(data)) + data


def decode_hello(data: bytes) -> tuple[str, dict[str, str]]:
    """The server's state and its engines' versions (known names, short printable text)."""
    try:
        document = json.loads(data)
        state, versions = document["state"], document["versions"]
        if state not in _STATES:
            raise ProtocolError("hello")
        found = {name: versions[name] for name in ENGINES if name in versions}
    except (ValueError, TypeError, KeyError):
        raise ProtocolError("hello") from None
    if not all(isinstance(v, str) and _VERSION.fullmatch(v) for v in found.values()):
        raise ProtocolError("hello")
    return state, found

"""Outlook `.msg` (OLE compound file, MS-OXMSG) extraction (WP-PDI-25).

Read with `olefile` (pure Python, BSD): nothing is executed, fetched or
rendered. Units, in order:

* `header` -- `From`, `To`, `Cc`, `Date` (submit time, else delivery time, UTC)
  and `Subject`, those present;
* `body lines A-B` -- the plain-text body; without one, the HTML body as text
  (`richtext.html_text`); without either, the compressed RTF body decompressed
  and reduced to text (`richtext.rtf_text`);
* each attachment inline (`members`): `attachment:<n>:<name>#<unit>`, read by
  the member's own reader; an attached message (`PR_ATTACH_METHOD` 5) is read
  as a message in place, recursively, to `MAX_NESTING_DEPTH`. An attachment
  by reference, an OLE object or one with no data is a gap, never a failure.

An S/MIME-encrypted or rights-protected message (its class) is the gap
`message: unsupported_encryption`; its envelope and attachments (the
encrypted payload) are still recorded. A file that is not an OLE compound file
is `content_type_mismatch`; one `olefile` cannot read, or with no message
properties, is `malformed`.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Final

import olefile  # type: ignore[import-untyped]

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    UNSUPPORTED_ENCRYPTION,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
    partial_reason,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.members import (
    Inline,
    MemberFullError,
    add_member,
    depth_gap,
    member_name,
    nested_too_deep,
)
from my_pa.infrastructure.document_extraction.richtext import (
    RtfError,
    decompress_rtf,
    html_text,
    rtf_text,
)
from my_pa.infrastructure.document_extraction.textfiles import pack_lines

__all__ = ["ENGINE_VERSION", "extract_msg"]

ENGINE_VERSION: Final = f"olefile {olefile.__version__}"
_OLE: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_METHOD: Final = EXTRACTORS["msg"].method
_PROPERTIES: Final = "__properties_version1.0"
_ATTACH: Final = "__attach_version1.0_#"
_EMBEDDED: Final = "__substg1.0_3701000D"
_FILETIME_EPOCH: Final = datetime(1601, 1, 1, tzinfo=UTC)
#: Property ids (MS-OXPROPS).
_SUBJECT: Final = 0x0037
_SUBMIT_TIME: Final = 0x0039
_DELIVERY_TIME: Final = 0x0E06
_MESSAGE_CLASS: Final = 0x001A
_SENDER_NAME: Final = 0x0C1A
_SENDER_EMAIL: Final = 0x0C1F
_SENDER_SMTP: Final = 0x5D01
_DISPLAY_TO: Final = 0x0E04
_DISPLAY_CC: Final = 0x0E03
_BODY: Final = 0x1000
_HTML: Final = 0x1013
_RTF: Final = 0x1009
_CODEPAGE: Final = 0x3FFD
_INTERNET_CPID: Final = 0x3FDE
_ATTACH_DATA: Final = 0x3701
_ATTACH_LONG_NAME: Final = 0x3707
_ATTACH_NAME: Final = 0x3704
_ATTACH_DISPLAY: Final = 0x3001
_ATTACH_METHOD: Final = 0x3705
_BY_VALUE: Final = 1
_EMBEDDED_MESSAGE: Final = 5
#: Message classes whose content is encrypted or rights-protected.
_PROTECTED: Final = ("ipm.note.smime", "ipm.note.rpmsg", "ipm.note.secure")


class _Message:
    """One message storage (top level, or an attached message) of an open file."""

    def __init__(self, ole: olefile.OleFileIO, storage: list[str], header: int) -> None:
        self._ole = ole
        self.storage = storage
        self._fixed = _fixed_properties(ole, [*storage, _PROPERTIES], header)
        codepage = self._fixed.get(_INTERNET_CPID) or self._fixed.get(_CODEPAGE)
        self._codepage = f"cp{codepage & 0xFFFF}" if isinstance(codepage, int) else "cp1252"

    def _stream(self, name: str) -> bytes | None:
        path = [*self.storage, name]
        if not self._ole.exists(path) or self._ole.get_type(path) != olefile.STGTY_STREAM:
            return None
        with self._ole.openstream(path) as stream:
            data: bytes = stream.read()
        return data

    def string(self, prop: int) -> str | None:
        unicode = self._stream(f"__substg1.0_{prop:04X}001F")
        if unicode is not None:
            return unicode.decode("utf-16-le", errors="replace").rstrip("\x00")
        narrow = self._stream(f"__substg1.0_{prop:04X}001E")
        if narrow is not None:
            try:
                return narrow.decode(self._codepage, errors="replace").rstrip("\x00")
            except LookupError:
                return narrow.decode("cp1252", errors="replace").rstrip("\x00")
        return None

    def binary(self, prop: int) -> bytes | None:
        return self._stream(f"__substg1.0_{prop:04X}0102")

    def number(self, prop: int) -> int | None:
        value = self._fixed.get(prop)
        return value if isinstance(value, int) else None

    def time(self, prop: int) -> datetime | None:
        value = self._fixed.get(prop)
        return value if isinstance(value, datetime) else None

    def attachments(self) -> list[list[str]]:
        found = {
            entry[len(self.storage)]
            for entry in self._ole.listdir(streams=True, storages=True)
            if len(entry) > len(self.storage)
            and entry[: len(self.storage)] == self.storage
            and entry[len(self.storage)].startswith(_ATTACH)
        }
        return [[*self.storage, name] for name in sorted(found)]

    def has_storage(self, path: list[str]) -> bool:
        return bool(self._ole.exists(path)) and self._ole.get_type(path) == olefile.STGTY_STORAGE


def _fixed_properties(
    ole: olefile.OleFileIO, path: list[str], header: int
) -> dict[int, int | datetime]:
    """Fixed-length properties (`PT_LONG`, `PT_SYSTIME`) of one properties stream."""
    if not ole.exists(path):
        return {}
    with ole.openstream(path) as stream:
        data: bytes = stream.read()
    found: dict[int, int | datetime] = {}
    for offset in range(header, len(data) - 15, 16):
        kind, prop, _flags = struct.unpack_from("<HHI", data, offset)
        if kind == 0x0003:
            found[prop] = struct.unpack_from("<i", data, offset + 8)[0]
        elif kind == 0x0040:
            ticks = struct.unpack_from("<Q", data, offset + 8)[0]
            try:
                found[prop] = _FILETIME_EPOCH + timedelta(microseconds=ticks // 10)
            except OverflowError:
                continue
    return found


def _sender(message: _Message) -> str | None:
    name = message.string(_SENDER_NAME)
    address = message.string(_SENDER_SMTP) or message.string(_SENDER_EMAIL)
    if name and address and address != name:
        return f"{name} <{address}>"
    return name or address


def _header(message: _Message) -> str:
    when = message.time(_SUBMIT_TIME) or message.time(_DELIVERY_TIME)
    fields = (
        ("From", _sender(message)),
        ("To", message.string(_DISPLAY_TO)),
        ("Cc", message.string(_DISPLAY_CC)),
        ("Date", None if when is None else when.strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Subject", message.string(_SUBJECT)),
    )
    return "\n".join(f"{label}: {value}" for label, value in fields if value)


def _body(message: _Message, limits: ExtractionLimits, gaps: list[str], where: str) -> str:
    plain = message.string(_BODY)
    if plain and plain.strip():
        return plain
    html = message.binary(_HTML)
    markup = None if html is None else html.decode("utf-8", errors="replace")
    if markup is None:
        markup = message.string(_HTML)
    if markup and markup.strip():
        return html_text(markup)
    compressed = message.binary(_RTF)
    if compressed:
        try:
            return rtf_text(decompress_rtf(compressed, limits.max_part_bytes))
        except RtfError as error:
            gaps.append(f"{where}body: rtf_{error}")
    return ""


def _attachment_name(attachment: _Message, number: int) -> str:
    name = (
        attachment.string(_ATTACH_LONG_NAME)
        or attachment.string(_ATTACH_NAME)
        or attachment.string(_ATTACH_DISPLAY)
        or f"attachment-{number}"
    )
    return member_name(name)


def _read(
    ole: olefile.OleFileIO,
    message: _Message,
    collector: UnitCollector,
    gaps: list[str],
    limits: ExtractionLimits,
    inline: Inline,
    depth: int,
    prefix: str,
) -> None:
    """One message's units (`prefix` names an attached message's place)."""
    heartbeat.beat()
    where = f"{prefix}#" if prefix else ""
    kind = (message.string(_MESSAGE_CLASS) or "").lower()
    if kind.startswith(_PROTECTED) and "multipartsigned" not in kind:
        gaps.append(f"{where}message: {UNSUPPORTED_ENCRYPTION}")
    header = _header(message)
    if header and not collector.add(f"{where}header", header, _METHOD):
        raise MemberFullError
    body = _body(message, limits, gaps, where)
    if body.strip():
        before = collector.more
        pack_lines(collector, body, _METHOD, prefix=f"{where}body ")
        if collector.more and not before:
            raise MemberFullError
    for number, storage in enumerate(message.attachments(), start=1):
        heartbeat.beat()
        attachment = _Message(ole, storage, 8)
        name = _attachment_name(attachment, number)
        place = f"{where}attachment:{number}:{name}"
        method = attachment.number(_ATTACH_METHOD)
        embedded = [*storage, _EMBEDDED]
        if method == _EMBEDDED_MESSAGE or attachment.has_storage(embedded):
            if nested_too_deep(depth + 1):
                gaps.append(depth_gap(place))
                continue
            _read(
                ole, _Message(ole, embedded, 24), collector, gaps, limits, inline, depth + 1, place
            )
            continue
        data = attachment.binary(_ATTACH_DATA)
        if method not in (None, _BY_VALUE) or data is None:
            gaps.append(f"{place}: attachment_not_embedded")
            continue
        if nested_too_deep(depth + 1):
            gaps.append(depth_gap(place))
            continue
        result = inline(name, _writer(data), depth + 1)
        add_member(collector, gaps, place, result)


def _writer(data: bytes) -> Callable[[BinaryIO], None]:
    def write(handle: BinaryIO) -> None:
        handle.write(data)

    return write


def extract_msg(
    path: Path,
    limits: ExtractionLimits,
    inline: Inline,
    window: tuple[int, int] | None = None,
    depth: int = 0,
) -> ExtractionResult:
    """One `.msg` file (module docstring)."""
    with path.open("rb") as handle:
        if handle.read(8) != _OLE:
            return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    try:
        ole = olefile.OleFileIO(str(path))
    except (OSError, ValueError, struct.error, IndexError, TypeError):
        return ExtractionResult(JobStatus.FAILED, "malformed")
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    gaps: list[str] = []
    try:
        if not ole.exists(_PROPERTIES):
            return ExtractionResult(JobStatus.FAILED, "malformed")
        try:
            _read(ole, _Message(ole, [], 32), collector, gaps, limits, inline, depth, "")
        except MemberFullError:
            pass
        except (OSError, ValueError, struct.error, IndexError, TypeError):
            return ExtractionResult(JobStatus.FAILED, "malformed")
    finally:
        ole.close()
    more = collector.more
    unique = tuple(dict.fromkeys(gaps))
    return ExtractionResult(
        status=JobStatus.PARTIAL if more or unique else JobStatus.STAGED,
        reason=partial_reason(unique, more=more),
        units=tuple(collector.units),
        total_units=None if more else len(collector.units),
        inspected_units=None,
        gaps=unique,
        retry=more,
        done_through=collector.done_through,
    )

"""Outlook `.msg` (OLE compound file, MS-OXMSG) extraction (WP-PDI-25).

Read with `olefile` (pure Python, BSD): nothing is executed, fetched or
rendered. Units, in order:

* `header` -- `From`, `To`, `Cc`, `Date` (submit time, else delivery time, UTC)
  and `Subject`, those present;
* `body lines A-B` -- the plain-text body; without one, the HTML body as text
  (`richtext.html_text`); without either, the compressed RTF body decompressed
  and reduced to text (`richtext.rtf_text`);
* each attachment (`members`, read by `walk.Walk`): `attachment:<n>:<name>#<unit>`,
  by the member's own reader; an attached message (`PR_ATTACH_METHOD` 5) is a
  container in place, recursively, to `MAX_NESTING_DEPTH`. An attachment by
  reference, an OLE object or one with no data is a gap, never a failure.

An S/MIME-encrypted or rights-protected message (its class) is the gap
`message: unsupported_encryption`; text whose character set is not known here or
does not decode it, `message: charset_unknown` or `charset_undecodable`
(`charsets`). Narrow (8-bit) strings are in the message's code page
(`PR_MESSAGE_CODEPAGE`): an attachment's are in its message's, and an attached
message without one of its own uses its parent's. `PR_INTERNET_CPID` is only
what an HTML body is decoded with when it declares no set of its own. A
protected message's envelope and attachments (the encrypted payload) are still
recorded. A file that is not an OLE compound file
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
)
from my_pa.infrastructure.document_extraction import charsets, heartbeat
from my_pa.infrastructure.document_extraction.members import Member, member_name
from my_pa.infrastructure.document_extraction.richtext import (
    RtfError,
    decompress_rtf,
    html_text,
    rtf_text,
)
from my_pa.infrastructure.document_extraction.textfiles import pack_lines

__all__ = ["ENGINE_VERSION", "MessageContainer", "open_msg"]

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


#: What `olefile` and the property readers raise for a file's own bad records.
_MALFORMED: Final = (OSError, ValueError, struct.error, IndexError, TypeError)


def _machines(error: Exception) -> bool:
    """Whether an error is the machine's (no space, a file-size limit), never the file's.

    `olefile` raises its own `OSError`s without an `errno`; the system's carry one.
    """
    return isinstance(error, OSError) and error.errno is not None


class _Message:
    """One message storage (top level, or an attached message) of an open file."""

    codec: str
    _unknown: bool

    def __init__(
        self,
        ole: olefile.OleFileIO,
        storage: list[str],
        header: int,
        parent: _Message | None = None,
    ) -> None:
        self._ole = ole
        self.storage = storage
        self._fixed = _fixed_properties(ole, [*storage, _PROPERTIES], header)
        codepage = self._fixed.get(_CODEPAGE)
        if codepage is None and parent is not None:
            codec, unknown = parent.codec, parent._unknown
        else:
            known = charsets.codepage(codepage)
            codec = known or "cp1252"
            unknown = codepage is not None and known is None
        self.codec, self._unknown = codec, unknown
        #: An HTML body's set when it declares none (never its parent's).
        internet = self._fixed.get(_INTERNET_CPID)
        self._internet = charsets.codepage(internet)
        self._internet_unknown = internet is not None and self._internet is None
        #: What its narrow strings could not be decoded for (`charsets`).
        self.problems: list[str] = []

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
            return self._narrow(narrow).rstrip("\x00")
        return None

    def _narrow(self, data: bytes) -> str:
        if self._unknown and not data.isascii():
            self.problems.append(charsets.UNKNOWN)
        try:
            return data.decode(self.codec)
        except UnicodeDecodeError:
            self.problems.append(charsets.UNDECODABLE)
            return data.decode(self.codec, errors="replace")

    def html(self, data: bytes) -> str:
        """An HTML body's text: its own set, else the internet set, else the message's.

        An internet set that is not known here leaves an undeclared body unknown too.
        """
        if self._internet_unknown:
            found = charsets.decoded_html(data, None, self.problems)
            if found is None and not data.isascii():
                self.problems.append(charsets.UNKNOWN)
        else:
            fallback = self._internet or (None if self._unknown else self.codec)
            found = charsets.decoded_html(data, fallback, self.problems)
        return self._narrow(data) if found is None else found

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


def _body(message: _Message, limits: ExtractionLimits, gaps: list[str]) -> str:
    plain = message.string(_BODY)
    if plain and plain.strip():
        return plain
    html = message.binary(_HTML)
    markup = None if html is None else message.html(html)
    if markup is None:
        markup = message.string(_HTML)
    if markup and markup.strip():
        return html_text(markup)
    compressed = message.binary(_RTF)
    if compressed:
        try:
            return rtf_text(decompress_rtf(compressed, limits.max_part_bytes), message.problems)
        except RtfError as error:
            gaps.append(f"body: rtf_{error}")
    return ""


def _attachment_name(attachment: _Message, number: int) -> tuple[str, list[str]]:
    """Its name, and why it is `attachment-<n>` instead when its own could not be decoded."""
    name = (
        attachment.string(_ATTACH_LONG_NAME)
        or attachment.string(_ATTACH_NAME)
        or attachment.string(_ATTACH_DISPLAY)
    )
    if name is None or attachment.problems:
        return member_name(f"attachment-{number}"), list(dict.fromkeys(attachment.problems))
    return member_name(name), []


class MessageContainer:
    """One message: its headers and body (member 0), then its attachments in order."""

    has_own = True

    def __init__(
        self,
        ole: olefile.OleFileIO,
        message: _Message,
        limits: ExtractionLimits,
        *,
        nested: bool = False,
    ) -> None:
        self._ole = ole
        self._message = message
        self._limits = limits
        self._nested = nested
        self._attachments = message.attachments()

    @property
    def count(self) -> int:
        return len(self._attachments)

    def own(self, collector: UnitCollector, gaps: list[str]) -> None:
        heartbeat.beat()
        message = self._message
        kind = (message.string(_MESSAGE_CLASS) or "").lower()
        if kind.startswith(_PROTECTED) and "multipartsigned" not in kind:
            gaps.append(f"message: {UNSUPPORTED_ENCRYPTION}")
        gaps.extend(self._names())
        header = _header(message)
        if header and not collector.add("header", header, _METHOD):
            return
        body = _body(message, self._limits, gaps)
        gaps.extend(f"message: {problem}" for problem in dict.fromkeys(message.problems))
        if body.strip():
            pack_lines(collector, body, _METHOD, prefix="body ")

    def _names(self) -> list[str]:
        """The gaps of attachments whose names could not be decoded (`member` names them)."""
        found: list[str] = []
        for number, storage in enumerate(self._attachments, start=1):
            if not number % 256:
                heartbeat.beat()
            try:
                attachment = _Message(self._ole, storage, 8, self._message)
                name, problems = _attachment_name(attachment, number)
            except Exception as error:
                if _machines(error):
                    raise
                continue  # `member` says so
            found.extend(f"attachment:{number}:{name}: {problem}" for problem in problems)
        return found

    def member(self, number: int) -> Member:
        heartbeat.beat()
        storage = self._attachments[number - 1]
        try:
            attachment = _Message(self._ole, storage, 8, self._message)
            name, _problems = _attachment_name(attachment, number)
            place = f"attachment:{number}:{name}"
            method = attachment.number(_ATTACH_METHOD)
            embedded = [*storage, _EMBEDDED]
            if method == _EMBEDDED_MESSAGE or attachment.has_storage(embedded):
                message = _Message(self._ole, embedded, 24, attachment)
                inner = MessageContainer(self._ole, message, self._limits, nested=True)
                return Member(place, container=inner)
            data = attachment.binary(_ATTACH_DATA)
        except _MALFORMED as error:
            if _machines(error):
                raise
            # One attachment's records are unreadable: the others are not.
            return Member(f"attachment:{number}", gap="malformed")
        if method not in (None, _BY_VALUE) or data is None:
            return Member(place, gap="attachment_not_embedded")
        return Member(place, name=name, size=len(data), write=_writer(data))

    def close(self) -> None:
        if not self._nested:
            self._ole.close()


def _writer(data: bytes) -> Callable[[BinaryIO], None]:
    def write(handle: BinaryIO) -> None:
        handle.write(data)

    return write


def open_msg(path: Path, limits: ExtractionLimits) -> MessageContainer | ExtractionResult:
    """The open message, or why it is not one."""
    with path.open("rb") as handle:
        if handle.read(8) != _OLE:
            return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    try:
        ole = olefile.OleFileIO(str(path))
    except _MALFORMED as error:
        if _machines(error):
            raise
        return ExtractionResult(JobStatus.FAILED, "malformed")
    try:
        if ole.exists(_PROPERTIES):
            return MessageContainer(ole, _Message(ole, [], 32), limits)
    except BaseException as error:
        ole.close()
        if not isinstance(error, _MALFORMED) or _machines(error):
            raise
        return ExtractionResult(JobStatus.FAILED, "malformed")
    ole.close()
    return ExtractionResult(JobStatus.FAILED, "malformed")

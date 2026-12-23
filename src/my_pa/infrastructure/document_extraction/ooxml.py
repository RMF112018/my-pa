"""Office Open XML extraction (`.docx`, `.xlsx`, `.pptx`) with the standard library only.

WP-PDI-10, PLAT-21. Each package is opened with `zipfile` and every part is
parsed by a streaming `expat` parser that refuses any document type
declaration, entity declaration or external entity (`xml_dtd_refused`):
nothing is expanded, fetched or resolved. The archive is bounded before any
part is read (entries, declared total and per-part sizes, compression ratio),
so a zip bomb is refused (`archive_limits_exceeded`) rather than inflated. A
member whose real size exceeds its declared size is refused by `zipfile`
itself (it never yields more than the declared size, then fails the CRC:
`malformed`), so no per-part streaming counter is kept; one archive-wide
counter of bytes actually read remains, because a package can make one part be
read many times (a presentation listing the same slide again and again).
Nothing is executed: no macro, formula, field, link or embedded object.

Encryption (WP-PDI-22). A password-protected package (an OLE compound file,
which is how Office stores a password-protected OOXML file) is decrypted in
memory with the owner's candidate passwords (`encrypted.decrypt_ooxml`) and the
plain package read exactly as an unencrypted one; a zip whose members are
encrypted with the zip format's own (ZipCrypto) scheme is read with the
candidate that opens them. Every unit then carries `..._decrypted` as its
method (`decrypted_method`). With no candidate that opens it the document is
`deferred` (`password_required`), never final; an encryption no password opens
here (an "extensible" Office encryption, an AES zip member) is `unsupported`
(`unsupported_encryption`); an OLE file that is not encrypted OOXML is a legacy
binary file under an OOXML name (`unsupported`, `legacy_binary_format`).
A ZipCrypto candidate is proved on the smallest encrypted member that holds
bytes (an empty one's CRC proves nothing). Members may be under different
passwords: before a member is read, its own password is proved by reading it
whole with its CRC checked (the proved one first, then every other candidate),
and remembered; a member no candidate opens leaves the document
`password_required`. Encrypted members are thus decrypted twice (proof, then
the bounded read): a cost paid only by ZipCrypto packages.

Markup compatibility: of each `mc:AlternateContent`, only the first branch
(`mc:Choice`) is read and every other branch (`mc:Fallback`, further
choices) is skipped, so a text box Office writes twice is extracted once.

Every handler is linear in the part's size: blocks are bounded by running
character and unit counters (`target_passage_chars`, `max_block_units`), never
by re-measuring what is buffered.

Locators:

* `.docx` -- `paragraphs A-B` (body paragraphs outside tables, packed in
  order; a text box's paragraphs keep their place in the body), `table T rows
  A-B` (top-level tables; cells joined by ` | `), `header N`, `footer N`,
  `footnote ID`, `endnote ID` and `comment ID`. Charts, SmartArt and embedded
  objects are not extracted: each present kind is a gap and the document is
  `partial`.
* `.xlsx` -- `'Sheet'!A1:F40`, the bounding range of a block of rows, and
  `'Sheet' comments` (the sheet's notes). Each non-empty cell is one line `REF:
  cached value`; a formula is recorded as text beside its cached value
  (`[formula: =...]`), a formula without a cached value says so (`[no cached
  value]`). Formulas are never evaluated; only the values Excel cached are
  read. Shared strings resolve; styles (number formats) do not, so dates
  appear as their serial numbers. A cell or row reference is used only when it
  is a valid, increasing A1 reference within Excel's limits (column at most
  `XFD`, row at most 1,048,576); otherwise the position is counted. Threaded
  comments, charts, SmartArt and drawing text are gaps.
* `.pptx` -- `slide N` and `slide N notes`, in presentation order. Charts,
  SmartArt and embedded objects on a slide are gaps.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import io
import itertools
import posixpath
import re
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO, Final
from xml.parsers import expat

from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    EXTRACTORS,
    MACROS_NOT_EXECUTED,
    PASSWORD_REQUIRED,
    UNSUPPORTED_ENCRYPTION,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
    decrypted_method,
    page_ranges,
    partial_reason,
)
from my_pa.infrastructure.document_extraction import encrypted, heartbeat

__all__ = [
    "extract_converted",
    "extract_docx",
    "extract_macro_enabled",
    "extract_pptx",
    "extract_xlsx",
]

_OLE: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP: Final = b"PK\x03\x04"
_CHUNK: Final = 64 * 1024
_RATIO_FLOOR: Final = 1024 * 1024
#: At most this many gap descriptions per document (the rest are summarised;
#: WP-PDI-20e corrective 1: 1000, the staged list's own bound).
_MAX_GAPS: Final = 1000

W: Final = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S: Final = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
A: Final = "http://schemas.openxmlformats.org/drawingml/2006/main"
P: Final = "http://schemas.openxmlformats.org/presentationml/2006/main"
R: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR: Final = "http://schemas.openxmlformats.org/package/2006/relationships"
MC: Final = "http://schemas.openxmlformats.org/markup-compatibility/2006"
#: WP-NIX-6: charts, SmartArt data and Excel's threaded comments.
C: Final = "http://schemas.openxmlformats.org/drawingml/2006/chart"
TC: Final = "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments"
_OFFICE_DOCUMENT: Final = "/officeDocument"

#: Related parts present but not extracted: relationship type suffix -> gap code.
#: WP-NIX-6: charts and SmartArt are read now (`_extras`); only embedded objects
#: remain a gap. A chart or SmartArt part that does not parse is `*_unreadable`.
_NOT_EXTRACTED: Final = {
    "/oleObject": "embedded_object_not_extracted",
    "/package": "embedded_object_not_extracted",
}
#: WP-NIX-6: related parts read as text: relationship type suffix -> unit noun.
_READ_RELATED: Final = {"/chart": "chart", "/diagramData": "smartart"}

#: Excel's sheet limits: column `XFD`, row 1,048,576.
MAX_COLUMN: Final = 16_384
MAX_ROW: Final = 1_048_576
_CELL_REFERENCE: Final = re.compile(r"([A-Z]{1,3})([0-9]{1,7})")


#: An archive past its safety bounds (entries, bytes, part size, compression
#: ratio, shared strings). WP-PDI-20e: a bound, not the content, so `deferred`
#: (retried with backoff, never counted, `LIMIT_DEFERRALS`), never settled
#: `failed`: the document waits, visibly, for the bounds to change.
ARCHIVE_LIMITS: Final = ARCHIVE_LIMITS_EXCEEDED
#: The owner's candidate passwords, read only when a package is encrypted.
Passwords = Callable[[], Sequence[str]]
#: A zip member compressed with WinZip AES (the standard library cannot decrypt it).
_AES_COMPRESSION: Final = 99
#: An encrypted zip member's flag bit.
_ENCRYPTED_MEMBER: Final = 0x1


class _RefusedError(Exception):
    """A closed reason the package cannot be extracted (`code`, `status`)."""

    def __init__(self, code: str, status: JobStatus = JobStatus.FAILED) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class _EnoughError(Exception):
    """The collector is full: stop parsing."""


# --- the archive ------------------------------------------------------------------


def _no_passwords() -> Sequence[str]:
    return ()


def _decrypted(path: Path, passwords: Passwords) -> io.BytesIO:
    """The plain package of an OLE-wrapped (password-protected) one, in memory."""
    plain = encrypted.decrypt_ooxml(path, passwords())
    if isinstance(plain, bytes):
        if not plain.startswith(_ZIP):
            raise _RefusedError("malformed")
        return io.BytesIO(plain)
    if plain is encrypted.Refusal.NO_PASSWORD:
        raise _RefusedError(PASSWORD_REQUIRED, JobStatus.DEFERRED)
    if plain is encrypted.Refusal.UNSUPPORTED:
        raise _RefusedError(UNSUPPORTED_ENCRYPTION, JobStatus.UNSUPPORTED)
    if plain is encrypted.Refusal.NOT_ENCRYPTED_OOXML:
        raise _RefusedError("legacy_binary_format", JobStatus.UNSUPPORTED)
    raise _RefusedError("malformed")


class _Package:
    """A bounded zip package (module docstring)."""

    def __init__(
        self, path: Path, limits: ExtractionLimits, passwords: Passwords = _no_passwords
    ) -> None:
        with path.open("rb") as handle:
            head = handle.read(8)
        source: Path | io.BytesIO = path
        #: Read through a password (WP-PDI-22): every unit's method says so.
        self.decrypted = False
        #: The ZipCrypto candidates, the proved one first (`_member_password`),
        #: and each encrypted member's own proved password (`_password_of`).
        self._candidates: tuple[bytes, ...] = ()
        self._passwords: dict[str, bytes] = {}
        if head.startswith(_OLE):
            source = _decrypted(path, passwords)
            self.decrypted = True
        elif not head.startswith(_ZIP):
            raise _RefusedError("content_type_mismatch")
        try:
            self._zip = zipfile.ZipFile(source)
        except (zipfile.BadZipFile, OSError, ValueError):
            raise _RefusedError("malformed") from None
        self._limits = limits
        infos = self._zip.infolist()
        if len(infos) > limits.max_archive_entries:
            self.close()
            raise _RefusedError(ARCHIVE_LIMITS, JobStatus.DEFERRED)
        declared = 0
        self._infos: dict[str, zipfile.ZipInfo] = {}
        locked: list[zipfile.ZipInfo] = []
        for info in infos:
            if info.flag_bits & _ENCRYPTED_MEMBER:
                locked.append(info)
            declared += info.file_size
            ratio_bad = (
                info.file_size > _RATIO_FLOOR
                and info.file_size > limits.max_compression_ratio * max(1, info.compress_size)
            )
            if info.file_size > limits.max_part_bytes or ratio_bad:
                self.close()
                raise _RefusedError(ARCHIVE_LIMITS, JobStatus.DEFERRED)
            self._infos[info.filename] = info
        if declared > limits.max_archive_bytes:
            self.close()
            raise _RefusedError(ARCHIVE_LIMITS, JobStatus.DEFERRED)
        if locked:
            try:
                self._candidates = _member_password(self._zip, locked, passwords)
            except _RefusedError:
                self.close()
                raise
            # Only a password actually used marks the units `_decrypted`: empty
            # encrypted members alone are read without one (no candidates).
            self.decrypted = bool(self._candidates)
        #: Bytes actually read across every part and every re-read of a part.
        self.read_bytes = 0

    def close(self) -> None:
        self._zip.close()

    def has(self, name: str) -> bool:
        return name in self._infos

    def names(self) -> list[str]:
        """Every member name, in the archive's order."""
        return list(self._infos)

    def chunks(self, name: str) -> Iterator[bytes]:
        """A part's bytes, counted against the archive-wide bound (module docstring)."""
        info = self._infos.get(name)
        if info is None:
            raise _RefusedError("malformed")
        if info.flag_bits & _ENCRYPTED_MEMBER and info.file_size == 0:
            return  # nothing to decrypt: an empty member needs no password
        password = self._password_of(info) if info.flag_bits & _ENCRYPTED_MEMBER else None
        try:
            with self._zip.open(info, pwd=password) as member:
                stream: IO[bytes] = member
                while chunk := stream.read(_CHUNK):
                    self.read_bytes += len(chunk)
                    if self.read_bytes > self._limits.max_archive_bytes:
                        raise _RefusedError(ARCHIVE_LIMITS, JobStatus.DEFERRED)
                    yield chunk
        except RuntimeError:
            if info.flag_bits & _ENCRYPTED_MEMBER:
                # "Bad password for file ..." / "... password required": a member
                # under a password no candidate proved -- it waits, never final.
                raise _RefusedError(PASSWORD_REQUIRED, JobStatus.DEFERRED) from None
            raise _RefusedError("malformed") from None
        except (zipfile.BadZipFile, OSError, EOFError, zlib.error):
            raise _RefusedError("malformed") from None

    def _password_of(self, info: zipfile.ZipInfo) -> bytes:
        """The candidate that reads `info` whole, CRC checked (module docstring)."""
        known = self._passwords.get(info.filename)
        if known is not None:
            return known
        for candidate in self._candidates:
            heartbeat.beat()
            if _opens(self._zip, info, candidate):
                self._passwords[info.filename] = candidate
                return candidate
        raise _RefusedError(PASSWORD_REQUIRED, JobStatus.DEFERRED)


def _opens(archive: zipfile.ZipFile, info: zipfile.ZipInfo, password: bytes) -> bool:
    """Whether `password` reads the encrypted member whole, its CRC checked."""
    try:
        with archive.open(info, pwd=password) as member:
            while member.read(_CHUNK):
                pass
    except (RuntimeError, zipfile.BadZipFile, zlib.error, EOFError, ValueError, OSError):
        return False  # a wrong password; nothing of it is kept
    except NotImplementedError:
        raise _RefusedError(UNSUPPORTED_ENCRYPTION, JobStatus.UNSUPPORTED) from None
    return True


def _member_password(
    archive: zipfile.ZipFile, locked: list[zipfile.ZipInfo], passwords: Passwords
) -> tuple[bytes, ...]:
    """The candidates, the one proved on the encrypted (ZipCrypto) members first.

    A candidate is accepted only when the smallest encrypted member holding
    bytes reads whole with it, its CRC checked (the scheme's own one-byte check
    passes a wrong password 1 time in 256, and an empty member's CRC proves
    nothing). With only empty encrypted members there is nothing to decrypt and
    no password is needed (no candidates). AES members cannot be read by the standard
    library: `unsupported_encryption`.
    """
    if any(info.compress_type == _AES_COMPRESSION for info in locked):
        raise _RefusedError(UNSUPPORTED_ENCRYPTION, JobStatus.UNSUPPORTED)
    holding = [info for info in locked if info.file_size > 0]
    if not holding:
        return ()
    probe = min(holding, key=lambda info: info.file_size)
    candidates = tuple(dict.fromkeys(candidate.encode("utf-8") for candidate in passwords()))
    for password in candidates:
        heartbeat.beat()
        if _opens(archive, probe, password):
            return (password, *(other for other in candidates if other != password))
    raise _RefusedError(PASSWORD_REQUIRED, JobStatus.DEFERRED)


# --- XML ----------------------------------------------------------------------------


def _refuse(*_args: object) -> None:
    raise _RefusedError("xml_dtd_refused")


def _external(*_args: object) -> int:
    raise _RefusedError("xml_dtd_refused")


_ALTERNATE: Final = f"{MC} AlternateContent"
_BRANCHES: Final = frozenset({f"{MC} Choice", f"{MC} Fallback"})


class _OneBranch:
    """Forwards parser events, reading only the first branch of each `AlternateContent`."""

    def __init__(
        self,
        start: Callable[[str, dict[str, str]], None],
        end: Callable[[str], None],
        text: Callable[[str], None],
    ) -> None:
        self._start = start
        self._end = end
        self._text = text
        self._depth = 0
        #: Depth at which a skipped branch began, or `None`.
        self._skip: int | None = None
        #: Open `AlternateContent` elements: `[depth, a branch was taken]`.
        self._open: list[list[int]] = []

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        self._depth += 1
        if self._skip is not None:
            return
        if tag == _ALTERNATE:
            self._open.append([self._depth, 0])
            return
        if tag in _BRANCHES and self._open and self._open[-1][0] == self._depth - 1:
            if self._open[-1][1]:
                self._skip = self._depth
            else:
                self._open[-1][1] = 1
            return
        self._start(tag, attrs)

    def end(self, tag: str) -> None:
        depth = self._depth
        self._depth -= 1
        if self._skip is not None:
            if depth == self._skip:
                self._skip = None
            return
        if tag == _ALTERNATE and self._open and self._open[-1][0] == depth:
            self._open.pop()
            return
        if tag in _BRANCHES and self._open and self._open[-1][0] == depth - 1:
            return
        self._end(tag)

    def text(self, data: str) -> None:
        if self._skip is None:
            self._text(data)


def parse(
    chunks: Iterator[bytes],
    start: Callable[[str, dict[str, str]], None],
    end: Callable[[str], None],
    text: Callable[[str], None],
) -> None:
    """Stream one part through expat; a DTD or any entity declaration is refused."""
    events = _OneBranch(start, end, text)
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.UnparsedEntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _external
    parser.StartElementHandler = events.start
    parser.EndElementHandler = events.end
    parser.CharacterDataHandler = events.text
    parser.buffer_text = True
    try:
        for chunk in chunks:
            # Every chunk beats (throttled, `heartbeat`; corrective 1): a long part --
            # a huge sheet, or units an earlier window read and this one skips --
            # is never taken for a stalled child.
            heartbeat.beat()
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except expat.ExpatError:
        raise _RefusedError("malformed") from None


def _qname(namespace: str, local: str) -> str:
    return f"{namespace} {local}"


def _ignore_end(_tag: str) -> None:
    return None


def _ignore_text(_text: str) -> None:
    return None


def _relationships(package: _Package, part: str) -> dict[str, tuple[str, str]]:
    """`id -> (type, target part)` of `part`'s relationships (internal targets only)."""
    directory, name = posixpath.split(part)
    rels = posixpath.join(directory, "_rels", f"{name}.rels")
    found: dict[str, tuple[str, str]] = {}
    if not package.has(rels):
        return found

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag != _qname(PR, "Relationship") or attrs.get("TargetMode") == "External":
            return
        target = attrs.get("Target", "")
        resolved = (
            posixpath.normpath(target.lstrip("/"))
            if target.startswith("/")
            else posixpath.normpath(posixpath.join(directory, target))
        )
        if resolved.startswith("../") or resolved == "..":
            return
        found[attrs.get("Id", "")] = (attrs.get("Type", ""), resolved)

    parse(package.chunks(rels), start, _ignore_end, _ignore_text)
    return found


def _main_part(package: _Package) -> str:
    for kind, target in _relationships(package, "").values():
        if kind.endswith(_OFFICE_DOCUMENT):
            return target
    raise _RefusedError("malformed")


def _not_extracted(rels: dict[str, tuple[str, str]]) -> set[str]:
    """The gap codes of related parts this profile does not extract."""
    return {
        code
        for kind, _target in rels.values()
        for suffix, code in _NOT_EXTRACTED.items()
        if kind.endswith(suffix)
    }


class _Gaps:
    """A document's gaps: `where: code`, grouped by code, bounded in number."""

    def __init__(self) -> None:
        self._by_code: dict[str, list[str]] = {}
        self._numbers: dict[tuple[str, str], list[int]] = {}

    def add(self, where: str, code: str) -> None:
        places = self._by_code.setdefault(code, [])
        if where not in places:
            places.append(where)

    def add_number(self, noun: str, number: int, code: str) -> None:
        self._numbers.setdefault((noun, code), []).append(number)

    def render(self) -> list[str]:
        rendered = [
            f"{noun}s {page_ranges(numbers)}: {code}"
            for (noun, code), numbers in self._numbers.items()
        ]
        for code, places in self._by_code.items():
            rendered.extend(f"{place}: {code}" for place in places)
        if len(rendered) > _MAX_GAPS:
            rendered = [*rendered[: _MAX_GAPS - 1], "more gaps: gaps_truncated"]
        return rendered


def _raise_fault(refused: _RefusedError) -> None:
    """Raise the system error behind a refusal, if there is one.

    `EINVAL` is the document's own: `zipfile` seeks where a corrupt one points.
    """
    cause = refused.__context__
    if isinstance(cause, OSError) and cause.errno not in (None, errno.EINVAL):
        raise cause


def _run(
    path: Path,
    limits: ExtractionLimits,
    body: Callable[[_Package, UnitCollector, _Gaps], int],
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
    *,
    faults: bool = False,
) -> ExtractionResult:
    """One package read by `body`.

    `faults` (the readers WP-PDI-25 added) raises a system error met while reading
    instead of calling the package `malformed`; the readers before it do not.
    """
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    gaps = _Gaps()
    try:
        package = _Package(path, limits, passwords)
    except _RefusedError as refused:
        if faults:
            _raise_fault(refused)
        return ExtractionResult(refused.status, refused.code)
    try:
        total = body(package, collector, gaps)
    except _EnoughError:
        total = None
    except _RefusedError as refused:
        if faults:
            _raise_fault(refused)
        return ExtractionResult(refused.status, refused.code)
    finally:
        package.close()
    more = collector.more
    rendered = tuple(gaps.render())
    partial = more or bool(rendered)
    units = tuple(collector.units)
    if package.decrypted:
        units = tuple(replace(unit, method=decrypted_method(unit.method)) for unit in units)
    return ExtractionResult(
        status=JobStatus.PARTIAL if partial else JobStatus.STAGED,
        reason=partial_reason(rendered, more=more),
        units=units,
        total_units=total,
        inspected_units=None if more else total,
        gaps=rendered,
        retry=more,
        done_through=collector.done_through,
    )


def _add(collector: UnitCollector, locator: str, text: str, method: str) -> None:
    if not collector.add(locator, text, method):
        raise _EnoughError


# --- docx ---------------------------------------------------------------------------

_DOCX_ITEMS: Final = (
    ("/header", "header", "hdr"),
    ("/footer", "footer", "ftr"),
    ("/footnotes", "footnote", "footnote"),
    ("/endnotes", "endnote", "endnote"),
    ("/comments", "comment", "comment"),
)
_NOTE_SEPARATORS: Final = frozenset({"separator", "continuationSeparator", "continuationNotice"})


class _Paragraphs:
    """Paragraph text in document order, nested paragraphs (text boxes) included.

    A slot is reserved when a `w:p` starts and filled when it ends, so a text
    box's paragraphs, which end before the paragraph that holds them, keep the
    order in which they appear.
    """

    def __init__(self) -> None:
        self._runs: list[list[str]] = []
        self._open: list[tuple[list[str | None], int]] = []
        self.in_text = False

    @property
    def open(self) -> int:
        return len(self._open)

    def start(self, slots: list[str | None]) -> None:
        slots.append(None)
        self._open.append((slots, len(slots) - 1))
        self._runs.append([])

    def end(self) -> str:
        slots, index = self._open.pop()
        paragraph = "".join(self._runs.pop())
        slots[index] = paragraph
        return paragraph

    def append(self, data: str) -> None:
        if self._runs:
            self._runs[-1].append(data)


def _run_markup(tag: str, paragraphs: _Paragraphs) -> None:
    if tag == _qname(W, "t"):
        paragraphs.in_text = True
    elif tag == _qname(W, "tab"):
        paragraphs.append("\t")
    elif tag in (_qname(W, "br"), _qname(W, "cr")):
        paragraphs.append("\n")


def extract_docx(
    path: Path,
    limits: ExtractionLimits,
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
) -> ExtractionResult:
    return _run(path, limits, _docx, window, passwords)


def _docx(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    main = _main_part(package)
    total = _docx_body(package, main, collector)
    rels = _relationships(package, main)
    for code in sorted(_not_extracted(rels)):
        gaps.add("document", code)
    extras: list[tuple[str, str]] = []
    _collect_related(package, rels, "document", extras, lambda code: gaps.add("document", code))
    for suffix, noun, item in _DOCX_ITEMS:
        targets = sorted({target for kind, target in rels.values() if kind.endswith(suffix)})
        for number, target in enumerate(targets, start=1):
            if not package.has(target):
                continue
            for identity, text in _docx_items(package, target, item):
                locator = f"{noun} {number if identity is None else identity}"
                if identity is not None and len(targets) > 1:
                    locator = f"{noun} {number}.{identity}"
                _add(collector, locator, text, EXTRACTORS["docx"].method)
                total += 1
    return total + _add_extras(collector, extras, EXTRACTORS["docx"].method)


def _docx_items(package: _Package, part: str, item: str) -> list[tuple[str | None, str]]:
    """Each `item` of `part` (a header, a footnote, a comment) as `(id, text)`."""
    found: list[tuple[str | None, str]] = []
    paragraphs = _Paragraphs()
    slots: list[str | None] = []
    current: dict[str, str | None] = {}
    whole = item in ("hdr", "ftr")

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(W, item):
            slots.clear()
            kind = attrs.get(_qname(W, "type"), "")
            current.clear()
            current.update(
                identity=None if whole else _bounded_id(attrs.get(_qname(W, "id"), "")),
                skip="1" if kind in _NOTE_SEPARATORS else None,
            )
        elif tag == _qname(W, "p"):
            paragraphs.start(slots)
        else:
            _run_markup(tag, paragraphs)

    def end(tag: str) -> None:
        if tag == _qname(W, "t"):
            paragraphs.in_text = False
        elif tag == _qname(W, "p"):
            paragraphs.end()
        elif tag == _qname(W, item):
            if not current.get("skip"):
                text = "\n".join(slot for slot in slots if slot)
                if text.strip():
                    found.append((current.get("identity"), text))
            slots.clear()

    def text(data: str) -> None:
        if paragraphs.in_text:
            paragraphs.append(data)

    parse(package.chunks(part), start, end, text)
    return found


def _bounded_id(value: str) -> str:
    return value if re.fullmatch(r"-?[0-9]{1,10}", value) else "?"


def _docx_body(package: _Package, part: str, collector: UnitCollector) -> int:
    method = EXTRACTORS["docx"].method
    limits = collector.limits
    target, most = limits.target_passage_chars, limits.max_block_units
    paragraphs = _Paragraphs()
    state = {"tables": 0, "depth": 0, "paragraphs": 0, "first": 0, "chars": 0}
    block: list[str | None] = []
    rows: list[str] = []
    rows_state = {"first": 0, "number": 0, "chars": 0}
    row_cells: list[str] = []
    cell: list[str | None] = []

    def flush_paragraphs() -> None:
        if block and paragraphs.open == 0:
            first, last = state["first"], state["paragraphs"]
            locator = f"paragraph {first}" if first == last else f"paragraphs {first}-{last}"
            _add(collector, locator, "\n".join(slot or "" for slot in block), method)
            block.clear()
            state["chars"] = 0

    def flush_rows() -> None:
        if rows:
            first, last = rows_state["first"], rows_state["number"]
            span = f"row {first}" if first == last else f"rows {first}-{last}"
            _add(collector, f"table {state['tables']} {span}", "\n".join(rows), method)
            rows.clear()
            rows_state["chars"] = 0

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(W, "tbl"):
            if state["depth"] == 0:
                flush_paragraphs()
                state["tables"] += 1
                rows_state["number"] = 0
            state["depth"] += 1
        elif tag == _qname(W, "tr") and state["depth"] == 1:
            rows_state["number"] += 1
            row_cells.clear()
        elif tag == _qname(W, "p"):
            if state["depth"] == 0:
                if paragraphs.open == 0:
                    # A text box's paragraphs join the body paragraph that holds them.
                    state["paragraphs"] += 1
                    if not block:
                        state["first"] = state["paragraphs"]
                paragraphs.start(block)
            else:
                paragraphs.start(cell)
        else:
            _run_markup(tag, paragraphs)

    def end(tag: str) -> None:
        if tag == _qname(W, "t"):
            paragraphs.in_text = False
        elif tag == _qname(W, "p"):
            if paragraphs.open == 0:
                return
            in_body = state["depth"] == 0
            text = paragraphs.end()
            if in_body:
                state["chars"] += len(text) + 1
                if state["chars"] >= target or len(block) >= most:
                    flush_paragraphs()
        elif tag == _qname(W, "tc") and state["depth"] == 1:
            row_cells.append(" ".join(part for part in cell if part))
            cell.clear()
        elif tag == _qname(W, "tr") and state["depth"] == 1:
            if not rows:
                rows_state["first"] = rows_state["number"]
            line = " | ".join(row_cells)
            rows.append(line)
            rows_state["chars"] += len(line) + 1
            if rows_state["chars"] >= target or len(rows) >= most:
                flush_rows()
        elif tag == _qname(W, "tbl") and state["depth"] > 0:
            state["depth"] -= 1
            if state["depth"] == 0:
                flush_rows()

    def text(data: str) -> None:
        if paragraphs.in_text:
            paragraphs.append(data)

    parse(package.chunks(part), start, end, text)
    flush_paragraphs()
    flush_rows()
    return state["paragraphs"] + state["tables"]


# --- xlsx ---------------------------------------------------------------------------


def cell_reference(value: str) -> tuple[int, int] | None:
    """`(column, row)` of a valid A1 reference within Excel's limits, else `None`."""
    match = _CELL_REFERENCE.fullmatch(value)
    if match is None:
        return None
    column = _column_number(match.group(1))
    row = int(match.group(2))
    if 1 <= column <= MAX_COLUMN and 1 <= row <= MAX_ROW:
        return column, row
    return None


def _column_number(letters: str) -> int:
    """At most three letters (callers validate): `A` is 1, `XFD` is 16,384."""
    number = 0
    for char in letters[:3]:
        number = number * 26 + (ord(char) - 64)
    return number


def _column_letters(number: int) -> str:
    letters = ""
    number = max(1, min(number, MAX_COLUMN))
    while number > 0:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _quoted(sheet: str) -> str:
    return "'" + sheet.replace("'", "''") + "'"


def extract_xlsx(
    path: Path,
    limits: ExtractionLimits,
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
) -> ExtractionResult:
    return _run(path, limits, _xlsx, window, passwords)


def _shared_strings(package: _Package, part: str, collector: UnitCollector) -> list[str]:
    strings: list[str] = []
    current: list[str] = []
    depth = {"phonetic": 0, "text": 0}
    # Bounded by the part's own size (WP-PDI-20e: never by a pass's share of
    # the document, which only paces; a table larger than a share is read whole).
    budget = [collector.limits.max_part_bytes]

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(S, "si"):
            current.clear()
        elif tag == _qname(S, "rPh"):
            depth["phonetic"] += 1
        elif tag == _qname(S, "t"):
            depth["text"] += 1

    def end(tag: str) -> None:
        if tag == _qname(S, "si"):
            strings.append("".join(current))
            budget[0] -= len(strings[-1])
            if budget[0] < 0 or len(strings) > 5_000_000:
                raise _RefusedError(ARCHIVE_LIMITS, JobStatus.DEFERRED)
        elif tag == _qname(S, "rPh"):
            depth["phonetic"] -= 1
        elif tag == _qname(S, "t"):
            depth["text"] -= 1

    def text(data: str) -> None:
        if depth["text"] and not depth["phonetic"]:
            current.append(data)

    parse(package.chunks(part), start, end, text)
    return strings


def _xlsx(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    workbook = _main_part(package)
    rels = _relationships(package, workbook)
    sheets: list[tuple[str, str]] = []
    names: set[str] = set()

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(S, "sheet"):
            target = rels.get(attrs.get(_qname(R, "id"), ""))
            if target is None:
                return
            base = attrs.get("name", "Sheet")[:100] or "Sheet"
            name, copy = base, 1
            while name in names:
                copy += 1
                name = f"{base} ({copy})"
            names.add(name)
            sheets.append((name, target[1]))

    parse(package.chunks(workbook), start, _ignore_end, _ignore_text)
    strings: list[str] = []
    for kind, target in rels.values():
        if kind.endswith("/sharedStrings") and package.has(target):
            strings = _shared_strings(package, target, collector)
    extras: list[tuple[str, str]] = []
    for name, part in sheets:
        if not package.has(part):
            continue
        _sheet(package, part, name, strings, collector, gaps)
        _sheet_related(package, part, name, collector, gaps, extras)
    return len(sheets) + _add_extras(collector, extras, EXTRACTORS["xlsx"].method)


def _sheet_related(
    package: _Package,
    part: str,
    name: str,
    collector: UnitCollector,
    gaps: _Gaps,
    extras: list[tuple[str, str]],
) -> None:
    """A sheet's notes (extracted); its threaded comments, text boxes, charts and
    SmartArt (WP-NIX-6: queued in `extras`, added after every sheet)."""
    for kind, target in _relationships(package, part).values():
        if not package.has(target):
            continue
        if kind.endswith("/comments"):
            notes = _sheet_notes(package, target)
            if notes:
                _add(
                    collector,
                    f"{_quoted(name)} comments",
                    "\n".join(notes),
                    EXTRACTORS["xlsx"].method,
                )
        else:
            _sheet_extras(package, kind, target, _quoted(name), gaps, extras)


def _sheet_notes(package: _Package, part: str) -> list[str]:
    """`REF: text` per note (legacy comment) of one sheet."""
    notes: list[str] = []
    current: list[str] = []
    state: dict[str, str] = {}
    depth = {"text": 0, "phonetic": 0}

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(S, "comment"):
            current.clear()
            found = cell_reference(attrs.get("ref", "").split(":")[0])
            state["ref"] = f"{_column_letters(found[0])}{found[1]}" if found is not None else "?"
        elif tag == _qname(S, "t"):
            depth["text"] += 1
        elif tag == _qname(S, "rPh"):
            depth["phonetic"] += 1

    def end(tag: str) -> None:
        if tag == _qname(S, "comment"):
            body = "".join(current).strip()
            if body:
                notes.append(f"{state.get('ref', '?')}: {body}")
        elif tag == _qname(S, "t"):
            depth["text"] -= 1
        elif tag == _qname(S, "rPh"):
            depth["phonetic"] -= 1

    def text(data: str) -> None:
        if depth["text"] and not depth["phonetic"]:
            current.append(data)

    parse(package.chunks(part), start, end, text)
    return notes


# --- WP-NIX-6: charts, SmartArt, threaded comments, drawing text -------------------


def _related_parts(package: _Package, rels: dict[str, tuple[str, str]]) -> list[tuple[str, str]]:
    """`(noun, part)` of each chart and SmartArt data part `rels` name, in part order
    (one named and absent is there too: `_read_extra` makes it an `_unreadable` gap)."""
    found = sorted(
        {
            (noun, target)
            for kind, target in rels.values()
            for suffix, noun in _READ_RELATED.items()
            if kind.endswith(suffix)
        },
        key=lambda item: item[1],
    )
    return found


def _read_extra(package: _Package, noun: str, part: str) -> str | None:
    """A chart's or SmartArt's text; `None` when the part is absent or does not parse."""
    if not package.has(part):
        return None
    try:
        # `drawing` (text boxes) and `smartart` are both DrawingML text runs.
        return _chart_text(package, part) if noun == "chart" else _drawing_text(package, part)
    except _RefusedError as refused:
        if str(refused) != "malformed":
            raise
        return None


def _add_extras(
    collector: UnitCollector,
    extras: list[tuple[str, str]],
    method: str,
) -> int:
    """Add the extras after every other unit (so earlier unit ordinals never move)."""
    for locator, text in extras:
        _add(collector, locator, text, method)
    return len(extras)


def _collect_related(
    package: _Package,
    rels: dict[str, tuple[str, str]],
    where: str,
    extras: list[tuple[str, str]],
    unreadable: Callable[[str], None],
) -> None:
    """Queue `rels`' charts and SmartArt as `where chart N` / `where smartart N`."""
    counts: Counter[str] = Counter()
    for noun, part in _related_parts(package, rels):
        counts[noun] += 1
        text = _read_extra(package, noun, part)
        if text is None:
            unreadable(f"{noun}_unreadable")
        elif text.strip():
            extras.append((f"{where} {noun} {counts[noun]}", text))


def _drawing_text(package: _Package, part: str) -> str:
    """Every DrawingML text run (`a:t`) of `part`, one line per paragraph (`a:p`)."""
    paragraphs: list[str] = []
    runs: list[str] = []
    depth = [0]

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(A, "p"):
            runs.clear()
        elif tag == _qname(A, "t"):
            depth[0] += 1

    def end(tag: str) -> None:
        if tag == _qname(A, "t"):
            depth[0] -= 1
        elif tag == _qname(A, "p"):
            line = "".join(runs).strip()
            if line:
                paragraphs.append(line)
            runs.clear()

    def text(data: str) -> None:
        if depth[0]:
            runs.append(data)

    parse(package.chunks(part), start, end, text)
    stray = "".join(runs).strip()  # runs outside any paragraph: still text
    if stray:
        paragraphs.append(stray)
    return "\n".join(paragraphs)


def _chart_text(package: _Package, part: str) -> str:
    """A chart's title, then each series as `name: category = value; ...`."""
    lines: list[str] = []
    title: list[str] = []
    series: dict[str, list[str]] = {"name": [], "cat": [], "val": []}
    where = {"title": 0, "a_t": 0, "ser": 0, "tx": 0, "cat": 0, "val": 0, "v": 0}

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(C, "title"):
            where["title"] += 1
        elif tag == _qname(A, "t"):
            where["a_t"] += 1
        elif tag == _qname(C, "ser"):
            where["ser"] += 1
            for values in series.values():
                values.clear()
        elif where["ser"] and tag == _qname(C, "tx"):
            where["tx"] += 1
        elif where["ser"] and tag in (_qname(C, "cat"), _qname(C, "xVal")):
            where["cat"] += 1
        elif where["ser"] and tag in (_qname(C, "val"), _qname(C, "yVal")):
            where["val"] += 1
        elif tag == _qname(C, "v"):
            where["v"] += 1
            series.setdefault("_v", []).clear()

    def end(tag: str) -> None:
        if tag == _qname(C, "title"):
            where["title"] -= 1
            line = "".join(title).strip()
            if line and not where["ser"]:
                lines.append(f"title: {line}")
            title.clear()
        elif tag == _qname(A, "t"):
            where["a_t"] -= 1
        elif tag == _qname(C, "v"):
            where["v"] -= 1
            value = "".join(series.get("_v", [])).strip()
            if where["tx"]:
                series["name"].append(value)
            elif where["cat"]:
                series["cat"].append(value)
            elif where["val"]:
                series["val"].append(value)
        elif tag == _qname(C, "tx") and where["tx"]:
            where["tx"] -= 1
        elif tag in (_qname(C, "cat"), _qname(C, "xVal")) and where["cat"]:
            where["cat"] -= 1
        elif tag in (_qname(C, "val"), _qname(C, "yVal")) and where["val"]:
            where["val"] -= 1
        elif tag == _qname(C, "ser"):
            where["ser"] -= 1
            name = " ".join(series["name"]).strip() or "series"
            pairs = [
                f"{category} = {value}" if category else value
                for category, value in itertools.zip_longest(
                    series["cat"], series["val"], fillvalue=""
                )
            ]
            lines.append(f"{name}: " + "; ".join(pairs))

    def text(data: str) -> None:
        if where["v"]:
            series.setdefault("_v", []).append(data)
        elif where["title"] and where["a_t"]:
            title.append(data)

    parse(package.chunks(part), start, end, text)
    return "\n".join(line for line in lines if line.strip())


def _sheet_extras(
    package: _Package,
    kind: str,
    target: str,
    where: str,
    gaps: _Gaps,
    extras: list[tuple[str, str]],
) -> bool:
    """A sheet's threaded comments, text boxes, charts and SmartArt (WP-NIX-6), queued
    in `extras` as `where ...` units; `False` when `kind` is neither. Shared by the
    `.xlsx` and `.xlsb` readers (a binary workbook's drawings and threads are XML)."""
    if kind.endswith("/threadedComment"):
        if not package.has(target):
            gaps.add(where, "threaded_comments_unreadable")
            return True
        try:
            threads = _threaded_comments(package, target)
        except _RefusedError as refused:
            if str(refused) != "malformed":
                raise
            gaps.add(where, "threaded_comments_unreadable")
            return True
        if threads:
            extras.append((f"{where} threaded comments", "\n".join(threads)))
        return True
    if not kind.endswith("/drawing"):
        return False
    if not package.has(target):
        gaps.add(where, "drawing_text_unreadable")
        return True
    drawing_rels = _relationships(package, target)
    for code in sorted(_not_extracted(drawing_rels)):
        gaps.add(where, code)
    text = _read_extra(package, "drawing", target)
    if text is None:
        gaps.add(where, "drawing_text_unreadable")
    elif text.strip():
        extras.append((f"{where} drawing text", text))
    _collect_related(package, drawing_rels, where, extras, functools.partial(gaps.add, where))
    return True


def _threaded_comments(package: _Package, part: str) -> list[str]:
    """`REF: text` per threaded comment (replies included, in document order)."""
    found: list[str] = []
    current: list[str] = []
    state: dict[str, str] = {}
    depth = [0]

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(TC, "threadedComment"):
            current.clear()
            reference = cell_reference(attrs.get("ref", "").split(":")[0])
            state["ref"] = (
                f"{_column_letters(reference[0])}{reference[1]}" if reference is not None else "?"
            )
        elif tag == _qname(TC, "text"):
            depth[0] += 1

    def end(tag: str) -> None:
        if tag == _qname(TC, "text"):
            depth[0] -= 1
        elif tag == _qname(TC, "threadedComment"):
            body = "".join(current).strip()
            if body:
                found.append(f"{state.get('ref', '?')}: {body}")

    def text(data: str) -> None:
        if depth[0]:
            current.append(data)

    parse(package.chunks(part), start, end, text)
    return found


class _Position:
    """A sheet's current row and next column: valid increasing references, else counted."""

    def __init__(self) -> None:
        self.row = 0
        self.next_column = 1

    def start_row(self, attribute: str | None) -> int:
        valid = attribute is not None and attribute.isascii() and attribute.isdigit()
        stated = int(attribute) if valid and attribute is not None and len(attribute) <= 7 else 0
        self.row = stated if self.row < stated <= MAX_ROW else self.row + 1
        self.next_column = 1
        return self.row

    def start_cell(self, attribute: str | None) -> tuple[int, int]:
        if self.row == 0:
            self.start_row(None)
        found = cell_reference(attribute or "")
        if found is not None and found[1] == self.row and found[0] >= self.next_column:
            column = found[0]
        else:
            column = self.next_column
        self.next_column = column + 1
        return column, self.row


def _sheet(
    package: _Package,
    part: str,
    name: str,
    strings: list[str],
    collector: UnitCollector,
    gaps: _Gaps,
) -> None:
    method = EXTRACTORS["xlsx"].method
    limits = collector.limits
    target, most = limits.target_passage_chars, limits.max_block_units
    position = _Position()
    cell: dict[str, str | None] = {}
    field: list[str] = []
    active = {"field": ""}
    lines: list[str] = []
    bounds: list[int] = []  # min column, max column, first row, last row
    chars = [0]

    def flush() -> None:
        if lines:
            first = f"{_column_letters(bounds[0])}{bounds[2]}"
            last = f"{_column_letters(bounds[1])}{bounds[3]}"
            _add(collector, f"{_quoted(name)}!{first}:{last}", "\n".join(lines), method)
            lines.clear()
            bounds.clear()
            chars[0] = 0

    class _SheetEndError(Exception):
        pass

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(S, "row"):
            if position.start_row(attrs.get("r")) > MAX_ROW:
                gaps.add(_quoted(name), "sheet_limit")
                raise _SheetEndError
        elif tag == _qname(S, "c"):
            column, row = position.start_cell(attrs.get("r"))
            if row > MAX_ROW:
                gaps.add(_quoted(name), "sheet_limit")
                raise _SheetEndError
            cell.clear()
            cell.update(
                column=str(column),
                row=str(row),
                type=attrs.get("t", "n"),
                value=None,
                formula=None,
                inline=None,
                shared=None,
            )
        elif tag == _qname(S, "f"):
            active["field"] = "formula"
            field.clear()
            if attrs.get("t") == "shared":
                cell["shared"] = _bounded_id(attrs.get("si", ""))
        elif tag == _qname(S, "v"):
            active["field"] = "value"
            field.clear()
        elif tag == _qname(S, "t") and cell:
            active["field"] = "inline"
            field.clear()

    def end(tag: str) -> None:
        if tag in (_qname(S, "f"), _qname(S, "v"), _qname(S, "t")) and active["field"]:
            key = active["field"]
            previous = cell.get(key) or ""
            cell[key] = previous + "".join(field)
            active["field"] = ""
        elif tag == _qname(S, "c") and cell:
            column = int(cell.get("column") or 1)
            if column > MAX_COLUMN:
                gaps.add(_quoted(name), "sheet_limit")
                cell.clear()
                return
            row = int(cell.get("row") or 1)
            line = _cell_line(cell, f"{_column_letters(column)}{row}", strings)
            if line is not None:
                if bounds and row != bounds[3] and (chars[0] >= target or len(lines) >= most):
                    flush()
                if not bounds:
                    bounds.extend([column, column, row, row])
                else:
                    bounds[0] = min(bounds[0], column)
                    bounds[1] = max(bounds[1], column)
                    bounds[3] = max(bounds[3], row)
                lines.append(line)
                chars[0] += len(line) + 1
            cell.clear()

    def text(data: str) -> None:
        if active["field"]:
            field.append(data)

    with contextlib.suppress(_SheetEndError):
        parse(package.chunks(part), start, end, text)
    flush()


def _cell_line(cell: dict[str, str | None], reference: str, strings: list[str]) -> str | None:
    kind = cell.get("type")
    raw = cell.get("value")
    formula = cell.get("formula")
    value: str | None
    if kind == "s" and raw is not None:
        index = raw.strip()
        valid = index.isascii() and index.isdigit() and len(index) <= 9
        value = strings[int(index)] if valid and int(index) < len(strings) else None
    elif kind == "inlineStr":
        value = cell.get("inline")
    elif kind == "b" and raw is not None:
        value = "TRUE" if raw.strip() == "1" else "FALSE"
    else:
        value = raw
    if formula is None and cell.get("shared") is not None:
        formula = f"(shared formula {cell.get('shared')})"
    if value is None and formula is None:
        return None
    line = f"{reference}: {value}" if value is not None else f"{reference}:"
    if formula is not None:
        shown = formula if formula.startswith("(shared") else f"={formula}"
        line += f" [formula: {shown}]"
        if value is None:
            line += " [no cached value]"
    return line


# --- pptx ---------------------------------------------------------------------------


def extract_pptx(
    path: Path,
    limits: ExtractionLimits,
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
) -> ExtractionResult:
    return _run(path, limits, _pptx, window, passwords)


def _slide_text(package: _Package, part: str) -> str:
    paragraphs: list[str] = []
    runs: list[list[str]] = []
    in_text = [False]

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(A, "p"):
            runs.append([])
        elif tag == _qname(A, "t"):
            in_text[0] = True
        elif tag == _qname(A, "br") and runs:
            runs[-1].append("\n")

    def end(tag: str) -> None:
        if tag == _qname(A, "t"):
            in_text[0] = False
        elif tag == _qname(A, "p") and runs:
            paragraphs.append("".join(runs.pop()))

    def text(data: str) -> None:
        if in_text[0] and runs:
            runs[-1].append(data)

    parse(package.chunks(part), start, end, text)
    return "\n".join(paragraph for paragraph in paragraphs if paragraph.strip())


def _pptx(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    method = EXTRACTORS["pptx"].method
    presentation = _main_part(package)
    rels = _relationships(package, presentation)
    order: list[str] = []

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(P, "sldId"):
            target = rels.get(attrs.get(_qname(R, "id"), ""))
            if target is not None:
                order.append(target[1])

    parse(package.chunks(presentation), start, _ignore_end, _ignore_text)
    extras: list[tuple[str, str]] = []
    for number, slide in enumerate(order, start=1):
        if not package.has(slide):
            continue
        _add(collector, f"slide {number}", _slide_text(package, slide), method)
        slide_rels = _relationships(package, slide)
        for code in sorted(_not_extracted(slide_rels)):
            gaps.add_number("slide", number, code)
        _collect_related(
            package,
            slide_rels,
            f"slide {number}",
            extras,
            functools.partial(gaps.add_number, "slide", number),
        )
        notes = sorted(
            target
            for kind, target in slide_rels.values()
            if kind.endswith("/notesSlide") and package.has(target)
        )
        if notes:
            _add(collector, f"slide {number} notes", _slide_text(package, notes[0]), method)
    return len(order) + _add_extras(collector, extras, method)


# --- macro-enabled packages (WP-PDI-25) -----------------------------------------------

_BODIES: Final = {"docx": _docx, "xlsx": _xlsx, "pptx": _pptx}
_MACRO_BODIES: Final = {"docm": _docx, "xlsm": _xlsx, "pptm": _pptx}


def extract_converted(
    path: Path, kind: str, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    """The OOXML copy (`docx`, `xlsx`, `pptx`) a converter made of a legacy document."""
    return _run(path, limits, _BODIES[kind], window, faults=True)


def extract_macro_enabled(
    path: Path,
    kind: str,
    limits: ExtractionLimits,
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
) -> ExtractionResult:
    """A macro-enabled package (`docm`, `xlsm`, `pptm`) read by its OOXML reader.

    The macros are never run, parsed or decompressed: a VBA project part
    (`vbaProject.bin`) is only named, as the gap `macros: macros_not_executed`.
    """
    body = _MACRO_BODIES[kind]

    def macro_body(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
        if any(name.lower().endswith("vbaproject.bin") for name in package.names()):
            gaps.add("macros", MACROS_NOT_EXECUTED)
        return body(package, collector, gaps)

    return _run(path, limits, macro_body, window, passwords, faults=True)

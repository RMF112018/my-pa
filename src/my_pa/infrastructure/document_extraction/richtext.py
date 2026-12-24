"""Bounded HTML and RTF to plain text, standard library only (WP-PDI-25).

Used by the `.html`/`.htm` reader and by the `.msg` reader for a message body
that has no plain-text form. Nothing is fetched, rendered or executed: tags are
dropped (`script`, `style` and `template` with their content), entities resolved;
RTF control words are dropped, destinations (`{\\*...}`, font and colour
tables, pictures, objects) skipped, `\\par`/`\\line` become new lines and
`\\'hh` and `\\uN` characters and the named quotes and dashes are decoded. A byte
is read in the code page of its font (`\\fcharset`, `\\cpg`), else of the document
(`\\ansicpg`, `\\mac`, `\\pc`, `\\pca`), else `cp1252`. One that is unknown or does
not decode it is one of the caller's `problems` (`charsets`); so is anything but
a bullet in a symbol font, whose signs have no code page.
Compressed RTF (MS-OXRTFCP, the `PR_RTF_COMPRESSED` property of an Outlook
message) is decompressed with an output bound.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from typing import Final

from my_pa.infrastructure.document_extraction.charsets import UNDECODABLE, UNKNOWN, codepage

__all__ = ["RtfError", "decompress_rtf", "html_text", "html_text_streamed", "rtf_text"]


class RtfError(ValueError):
    """Compressed RTF that cannot be decompressed (malformed, or past its bound)."""


# --- HTML -----------------------------------------------------------------------------

#: Never text. `head` itself is not skipped: its end tag is optional, and all it
#: holds besides these is the title, which is kept as the first line.
_SKIPPED: Final = frozenset({"script", "style", "template"})
_BLOCKS: Final = frozenset(
    {
        "p",
        "br",
        "div",
        "tr",
        "li",
        "ul",
        "ol",
        "table",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "hr",
        "section",
        "article",
        "header",
        "footer",
        "title",
        "body",
    }
)
_CELLS: Final = frozenset({"td", "th"})


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._cells = 0  # cells opened in the current row

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED:
            self._skip += 1
        elif tag in _BLOCKS:
            self._cells = 0
            self.parts.append("\n")
        elif tag in _CELLS:
            # Cells of a row are separated, never led or trailed, by a bar.
            if self._cells:
                self.parts.append(" | ")
            self._cells += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


_SPACES: Final = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES: Final = re.compile(r"\n{2,}")


def _tidy(text: str) -> str:
    lines = (_SPACES.sub(" ", line).strip() for line in text.split("\n"))
    return _BLANK_LINES.sub("\n", "\n".join(lines)).strip()


def html_text(markup: str) -> str:
    """The visible text of `markup`, block elements on their own lines."""
    parser = _Text()
    parser.feed(markup)
    parser.close()
    return _tidy("".join(parser.parts))


#: WP-NIX-6: the opening of an element whose body is raw text (never visible).
_RAW_OPEN: Final = re.compile(r"<(script|style|template)(?=[\s/>])", re.IGNORECASE)
#: How much of a chunk's end is kept back so a tag cut by the chunk is still found.
_RAW_TAIL: Final = 16


def _without_raw_bodies(chunks: Iterable[str]) -> Iterator[str]:
    """`chunks` with every `script`, `style` and `template` body left out, streamed.

    The tags themselves are kept, so the parser sees a well-formed (empty)
    element; the body is skipped as it streams, never held, so a page that is
    almost all embedded script costs no more memory than its visible text.
    """
    pending = ""
    closing: re.Pattern[str] | None = None  # inside a body: its closing tag
    in_tag = False  # inside the opening tag, before its `>`
    for chunk in chunks:
        pending += chunk
        while pending:
            if in_tag:
                end = pending.find(">")
                if end < 0:
                    yield pending
                    pending = ""
                    break
                yield pending[: end + 1]
                pending = pending[end + 1 :]
                in_tag = False
            elif closing is not None:
                found = closing.search(pending)
                if found is None:
                    pending = pending[-_RAW_TAIL:]  # the body is dropped as it streams
                    break
                pending = pending[found.start() :]
                closing = None
            else:
                found = _RAW_OPEN.search(pending)
                if found is None:
                    keep = max(0, len(pending) - _RAW_TAIL)
                    yield pending[:keep]
                    pending = pending[keep:]
                    break
                yield pending[: found.end()]
                closing = re.compile(rf"</{found.group(1)}\s*>", re.IGNORECASE)
                pending = pending[found.end() :]
                in_tag = True
    if closing is None and pending:
        yield pending


def html_text_streamed(chunks: Iterable[str]) -> str:
    """`html_text` of a document given in pieces, raw-text bodies skipped as they stream."""
    parser = _Text()
    for piece in _without_raw_bodies(chunks):
        if piece:
            parser.feed(piece)
    parser.close()
    return _tidy("".join(parser.parts))


# --- RTF ------------------------------------------------------------------------------

_PREBUF: Final = (
    b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss "
    b"\\fmodern \\fscript \\fdecor MS Sans SerifSymbolArialTimes New RomanCourier"
    b"{\\colortbl\\red0\\green0\\blue0\r\n\\par \\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx"
)
_COMPRESSED: Final = 0x75465A4C  # "LZFu"
_UNCOMPRESSED: Final = 0x414C454D  # "MELA"


def decompress_rtf(data: bytes, max_bytes: int) -> bytes:
    """MS-OXRTFCP decompression of `data`, at most `max_bytes` of output."""
    if len(data) < 16:
        raise RtfError("malformed")
    _size, raw_size, kind, _crc = struct.unpack("<IIII", data[:16])
    if raw_size > max_bytes:
        raise RtfError("too_large")
    body = data[16:]
    if kind == _UNCOMPRESSED:
        return body[:raw_size]
    if kind != _COMPRESSED:
        raise RtfError("malformed")
    window = bytearray(4096)
    window[: len(_PREBUF)] = _PREBUF
    write = len(_PREBUF)
    out = bytearray()
    position = 0
    while position < len(body):
        control = body[position]
        position += 1
        for bit in range(8):
            if position >= len(body):
                break
            if control & (1 << bit):
                if position + 1 >= len(body):
                    raise RtfError("malformed")
                word = (body[position] << 8) | body[position + 1]
                position += 2
                offset, length = word >> 4, (word & 0xF) + 2
                if offset == write:
                    return bytes(out)
                for step in range(length):
                    byte = window[(offset + step) % 4096]
                    out.append(byte)
                    window[write] = byte
                    write = (write + 1) % 4096
            else:
                byte = body[position]
                position += 1
                out.append(byte)
                window[write] = byte
                write = (write + 1) % 4096
            if len(out) > max_bytes:
                raise RtfError("too_large")
    return bytes(out)


_RTF_TOKEN: Final = re.compile(
    rb"\\([a-zA-Z]{1,32})(-?[0-9]{1,10})? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|([^\\{}\r\n]+)|[\r\n]",
    re.DOTALL,
)
_DESTINATIONS: Final = frozenset(
    {
        b"fonttbl",
        b"colortbl",
        b"stylesheet",
        b"info",
        b"pict",
        b"object",
        b"themedata",
        b"colorschememapping",
        b"latentstyles",
        b"datastore",
        b"listtable",
        b"listoverridetable",
        b"rsidtbl",
        b"generator",
        b"xmlnstbl",
        b"filetbl",
        b"revtbl",
        b"header",
        b"footer",
        b"fldinst",
    }
)


#: Control words that are a character.
_CHARACTERS: Final = {
    b"lquote": "\u2018",
    b"rquote": "\u2019",
    b"ldblquote": "\u201c",
    b"rdblquote": "\u201d",
    b"endash": "\u2013",
    b"emdash": "\u2014",
    b"bullet": "\u2022",
    b"enspace": " ",
    b"emspace": " ",
    b"tab": "\t",
    b"cell": "\t",
    b"par": "\n",
    b"line": "\n",
    b"row": "\n",
    b"sect": "\n",
    b"page": "\n",
}
#: The most replacement characters one `\\uN` may be followed by.
_MAX_UC: Final = 255


def _utf16_unit(value: int) -> str:
    """`\\uN`: one UTF-16 code unit, written signed or not; anything else is no character."""
    return chr(value & 0xFFFF) if -0x8000 <= value <= 0xFFFF else "\ufffd"


#: `\\fcharsetN`: the code page of a font's bytes; 0 and 1 are the document's own.
_FONT_CHARSETS: Final = {
    77: 10000,
    128: 932,
    129: 949,
    130: 1361,
    134: 936,
    136: 950,
    161: 1253,
    162: 1254,
    163: 1258,
    177: 1255,
    178: 1256,
    186: 1257,
    204: 1251,
    222: 874,
    238: 1250,
    254: 437,
    255: 850,
}
_SYMBOL_CHARSET: Final = 2
#: The document's set by a word of its own, unless `\\ansicpg` names one.
_DOCUMENT_SETS: Final = {b"mac": 10000, b"pc": 437, b"pca": 850}
#: The bullet of the Symbol font, the one sign read from a symbol font.
_SYMBOL_BULLET: Final = b"\xb7"


@dataclass(frozen=True, slots=True)
class _Group:
    """What a group's end puts back."""

    skip: bool = False
    skip_unicode: int = 1
    htmlrtf: bool = False
    #: Inside the font table, whose words describe a font instead of using it.
    table: bool = False
    font: int | None = None


class _Bytes:
    """The document's narrow text: bytes gathered while their font stays, then decoded."""

    def __init__(self, out: list[str], problems: list[str]) -> None:
        self._out, self._problems = out, problems
        self._data = bytearray()
        #: The document's code page, and its fonts' (`None`: a symbol font).
        self.page = 1252
        self.fonts: dict[int, int | None] = {}
        self._font: int | None = None

    def add(self, data: bytes, font: int | None) -> None:
        if font != self._font:
            self.flush()
            self._font = font
        self._data += data

    def flush(self) -> None:
        if not self._data:
            return
        data, self._data = bytes(self._data), bytearray()
        page = self.page if self._font is None else self.fonts.get(self._font, self.page)
        if page is None:
            if data.strip(b" \t" + _SYMBOL_BULLET):
                self._problems.append(UNDECODABLE)
            page = 1252
        codec = codepage(page)
        if codec is None:
            if not data.isascii():
                self._problems.append(UNKNOWN)
            codec = "cp1252"
        try:
            self._out.append(data.decode(codec))
        except UnicodeDecodeError:
            self._problems.append(UNDECODABLE)
            self._out.append(data.decode(codec, errors="replace"))


def rtf_text(rtf: bytes, problems: list[str] | None = None) -> str:
    """The text of an RTF document (module docstring); `\\htmlrtf` runs are skipped."""
    out: list[str] = []
    narrow = _Bytes(out, [] if problems is None else problems)
    stack: list[_Group] = []
    now = _Group()
    default_font: int | None = None
    pending_skip = 0
    star = False
    for match in _RTF_TOKEN.finditer(rtf):
        word, argument, hexa, symbol, brace, text = match.groups()
        if brace == b"{":
            stack.append(now)
            star = False
            continue
        if brace == b"}":
            if stack:
                now = stack.pop()
            pending_skip = 0  # a `\\u`'s fallback never reaches past its group
            continue
        hidden = now.skip or now.htmlrtf
        if word is not None:
            number = None if argument is None else int(argument)
            if word == b"f" and number is not None:
                now = replace(now, font=number)  # in a hidden run too: it holds after it
            elif now.table and number is not None and now.font is not None:
                if word == b"cpg":
                    narrow.fonts[now.font] = number
                elif word == b"fcharset" and now.font not in narrow.fonts:
                    if number == _SYMBOL_CHARSET:
                        narrow.fonts[now.font] = None
                    elif number not in (0, 1):
                        # An unknown set is no code page: the font's text says so.
                        narrow.fonts[now.font] = _FONT_CHARSETS.get(number, 0)
            if word in _DESTINATIONS or star:
                now = replace(now, skip=True, table=now.table or word == b"fonttbl")
                star = False
                continue
            if word == b"htmlrtf":
                now = replace(now, htmlrtf=argument != b"0")
            elif word == b"uc" and number is not None:
                now = replace(now, skip_unicode=min(max(number, 0), _MAX_UC))
            elif word == b"ansicpg" and number is not None:
                narrow.page = number
            elif word in _DOCUMENT_SETS and narrow.page == 1252:
                narrow.page = _DOCUMENT_SETS[word]
            elif word == b"deff":
                default_font = number
                now = replace(now, font=number)
            elif word == b"plain":
                now = replace(now, font=default_font)
            elif word == b"u" and number is not None and not hidden:
                narrow.flush()
                out.append(_utf16_unit(number))
                pending_skip = now.skip_unicode
            elif not hidden and word in _CHARACTERS:
                narrow.flush()
                out.append(_CHARACTERS[word])
            continue
        if hexa is not None:
            if pending_skip:
                pending_skip -= 1
            elif not hidden:
                narrow.add(bytes([int(hexa, 16)]), now.font)
            continue
        if symbol is not None:
            if symbol == b"*":
                star = True
            elif not hidden and symbol in (b"\\", b"{", b"}"):
                narrow.add(symbol, now.font)
            elif not hidden and symbol in (b"~", b"_"):
                narrow.flush()
                out.append(" " if symbol == b"~" else "-")
            continue
        if text is not None:
            chunk = text
            if pending_skip:
                dropped = min(pending_skip, len(chunk))
                chunk = chunk[dropped:]
                pending_skip -= dropped
            if not hidden and chunk:
                narrow.add(chunk, now.font)
    narrow.flush()
    # An emoji is two `\\uN` code units: joined here; one alone becomes U+FFFD.
    joined = "".join(out).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return _tidy(joined)

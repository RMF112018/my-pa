"""Bounded HTML and RTF to plain text, standard library only (WP-PDI-25).

Used by the `.html`/`.htm` reader and by the `.msg` reader for a message body
that has no plain-text form. Nothing is fetched, rendered or executed: tags are
dropped (`script`, `style` and `template` with their content), entities resolved;
RTF control words are dropped, destinations (`{\\*...}`, font and colour
tables, pictures, objects) skipped, `\\par`/`\\line` become new lines and
`\\'hh` and `\\uN` characters and the named quotes and dashes are decoded.
Compressed RTF (MS-OXRTFCP, the `PR_RTF_COMPRESSED` property of an Outlook
message) is decompressed with an output bound.
"""

from __future__ import annotations

import re
import struct
from html.parser import HTMLParser
from typing import Final

__all__ = ["RtfError", "decompress_rtf", "html_text", "rtf_text"]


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


def rtf_text(rtf: bytes) -> str:
    """The text of an RTF document (module docstring); `\\htmlrtf` runs are skipped."""
    out: list[str] = []
    stack: list[tuple[bool, int, bool]] = []
    skip = False
    skip_unicode = 1
    htmlrtf = False
    pending_skip = 0
    star = False
    for match in _RTF_TOKEN.finditer(rtf):
        word, argument, hexa, symbol, brace, text = match.groups()
        if brace == b"{":
            stack.append((skip, skip_unicode, htmlrtf))
            star = False
            continue
        if brace == b"}":
            if stack:
                skip, skip_unicode, htmlrtf = stack.pop()
            continue
        hidden = skip or htmlrtf
        if word is not None:
            if word in _DESTINATIONS or star:
                skip = True
                star = False
                continue
            if word == b"htmlrtf":
                htmlrtf = argument != b"0"
            elif word == b"uc" and argument is not None:
                skip_unicode = min(max(int(argument), 0), _MAX_UC)
            elif word == b"u" and argument is not None and not hidden:
                out.append(_utf16_unit(int(argument)))
                pending_skip = skip_unicode
            elif not hidden and word in _CHARACTERS:
                out.append(_CHARACTERS[word])
            continue
        if hexa is not None:
            if pending_skip:
                pending_skip -= 1
            elif not hidden:
                out.append(bytes([int(hexa, 16)]).decode("cp1252", errors="replace"))
            continue
        if symbol is not None:
            if symbol == b"*":
                star = True
            elif not hidden and symbol in (b"\\", b"{", b"}"):
                out.append(symbol.decode("latin-1"))
            elif not hidden and symbol == b"~":
                out.append(" ")
            elif not hidden and symbol == b"_":
                out.append("-")
            continue
        if text is not None:
            chunk = text
            if pending_skip:
                dropped = min(pending_skip, len(chunk))
                chunk = chunk[dropped:]
                pending_skip -= dropped
            if not hidden and chunk:
                out.append(chunk.decode("cp1252", errors="replace"))
    # An emoji is two `\\uN` code units: joined here; one alone becomes U+FFFD.
    joined = "".join(out).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return _tidy(joined)

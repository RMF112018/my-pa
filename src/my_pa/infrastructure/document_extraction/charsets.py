"""The character sets that HTML, RTF and Outlook messages declare (WP-PDI-25).

A declared set is used by its Windows meaning, as every browser and Outlook use
it (`iso-8859-1` is `cp1252`, `gb2312` is `gb18030`). One this Python does not
know (`charset_unknown`), or that does not decode the bytes
(`charset_undecodable`), is added to the caller's `problems` and becomes a gap:
the text is still read, by the next best set, but some of its characters may be
wrong. 7-bit text is the same in all but a few sets, so an unknown one is a
problem only where there is something else.
"""

from __future__ import annotations

import codecs
import re
from typing import Final

__all__ = ["UNDECODABLE", "UNKNOWN", "codepage", "decoded_html", "known", "streamed_html_codec"]

UNKNOWN: Final = "charset_unknown"
UNDECODABLE: Final = "charset_undecodable"

#: Windows code page numbers Python knows by another name.
_CODEPAGES: Final = {
    20127: "ascii",
    20866: "koi8-r",
    21866: "koi8-u",
    20932: "euc_jp",
    51932: "euc_jp",
    51936: "gb2312",
    51949: "euc_kr",
    52936: "hz",
    54936: "gb18030",
    65001: "utf-8",
    10000: "mac-roman",
    10006: "mac-greek",
    10007: "mac-cyrillic",
    10029: "mac-latin2",
    10081: "mac-turkish",
    1361: "johab",
    **{28590 + part: f"iso8859-{part}" for part in (*range(1, 10), 13, 15)},
    **dict.fromkeys((50220, 50221, 50222), "iso2022_jp"),
    50225: "iso2022_kr",
}
#: Declared names Python has under another name.
_NAMES: Final = {
    "x-sjis": "cp932",
    "windows-31j": "cp932",
    "macintosh": "mac-roman",
    "x-mac-cyrillic": "mac-cyrillic",
    "windows-874": "cp874",
    "x-gbk": "gb18030",
    "x-user-defined": "",
}
#: Sets read as the larger Windows ones they are declared for.
_LARGER: Final = {
    "ascii": "cp1252",
    "iso8859-1": "cp1252",
    "iso8859-9": "cp1254",
    "iso8859-11": "cp874",
    "tis-620": "cp874",
    "shift_jis": "cp932",
    "euc_kr": "cp949",
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "big5": "cp950",
}
#: Text codecs of Python that are no character set of a document.
_NO_CHARSET: Final = frozenset(
    {"idna", "punycode", "unicode-escape", "raw-unicode-escape", "undefined", "mbcs", "oem"}
)
_DECLARED: Final = re.compile(
    rb"<meta[^>]{0,512}?charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]{1,40})"
    rb"|^\s*<\?xml[^>]{0,200}?encoding\s*=\s*[\"']\s*([A-Za-z0-9_.:-]{1,40})",
    re.I,
)
#: What a 7-bit set of more than ASCII (ISO-2022) switches with.
_ESCAPE: Final = b"\x1b"
#: How far into an HTML document its `charset` is looked for.
_HEAD_BYTES: Final = 4096


def known(name: str) -> str | None:
    """The Python codec for a declared set, if this Python has one."""
    try:
        name = _NAMES.get(name.lower(), name)
        "".encode(name)
        found = codecs.lookup(name).name
    except (LookupError, ValueError, TypeError):
        return None
    return None if found in _NO_CHARSET else _LARGER.get(found, found)


def codepage(number: object) -> str | None:
    """The Python codec of a Windows code page number, if there is one."""
    if not isinstance(number, int):
        return None
    number &= 0xFFFF
    return known(_CODEPAGES.get(number, f"cp{number}"))


def streamed_html_codec(head: bytes, problems: list[str]) -> str:
    """WP-NIX-6: the codec a streamed (very large) HTML file is read with, from its head.

    Its mark (UTF-16, or UTF-8's), else its own declared `charset` when Python
    knows it (an unknown one is a `charset_unknown` problem), else UTF-8. The
    stream is decoded with replacement, so a wrong guess costs characters, never
    the document (the caller records `charset_undecodable` if any are replaced).
    """
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if head.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    match = _DECLARED.search(head[:_HEAD_BYTES])
    if match is None:
        return "utf-8"
    name = (match.group(1) or match.group(2)).decode("ascii")
    declared = known(name)
    if declared is None:
        problems.append(UNKNOWN)
        return "utf-8"
    return "utf-8" if declared.startswith(("utf-16", "utf-32")) else declared


def decoded_html(data: bytes, codec: str | None, problems: list[str]) -> str | None:
    """HTML's text: its mark, valid UTF-8, its own `charset`, then the caller's `codec`.

    UTF-8 that holds a non-ASCII character is taken at its word: text of another
    code page is almost never valid UTF-8, and declarations often disagree with
    the bytes. A 7-bit document goes to the declared set (ISO-2022-JP is plain
    ASCII to any other). `None` when nothing that was declared decodes it: the
    caller then reads it by its own rule.
    """
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            problems.append(UNDECODABLE)
            return data.decode("utf-16", errors="replace")
    ascii_only = data.isascii()
    if not ascii_only:
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    match = _DECLARED.search(data[:_HEAD_BYTES])
    name = None if match is None else (match.group(1) or match.group(2)).decode("ascii")
    declared = None if name is None else known(name)
    if name is not None and declared is None and not (ascii_only and _ESCAPE not in data):
        problems.append(UNKNOWN)
    for candidate in (declared, codec):
        if candidate is None:
            continue
        try:
            # A declaration read here is ASCII, so it cannot be true of UTF-16 or -32.
            if not candidate.startswith(("utf-16", "utf-32")):
                return data.decode(candidate)
        except UnicodeDecodeError:
            pass
        if not ascii_only:
            problems.append(UNDECODABLE)
    return None

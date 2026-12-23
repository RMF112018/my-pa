"""WP-PDI-25 cycle 3: what the added readers read, and what they say they did not.

Nothing in a document is left out in silence: it is read, or it is a gap. And an
error of the machine is never taken for a fault of the document. Every document
is synthetic.
"""

from __future__ import annotations

import errno
import io
import struct
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from my_pa.domain.project_documents.extraction import (
    MACROS_NOT_EXECUTED,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
)
from my_pa.domain.schedule.p6.calendar import CalendarData, render_calendar_data
from my_pa.infrastructure.document_extraction import charsets, encrypted, msg, ooxml, xer
from my_pa.infrastructure.document_extraction.members import member_name
from my_pa.infrastructure.document_extraction.richtext import rtf_text
from tests.unit.pdi_extended_samples import (
    _record,
    _wide,
    compressed_rtf_uncompressed,
    embedded,
    message_streams,
    msg_bytes,
    ole_file,
    xer_text,
    xlsb_bytes,
)
from tests.unit.test_project_document_extended_formats import _with_vba, locators, run, text
from tests.unit.test_project_document_extraction import docx, para, xlsx

LIMITS = ExtractionLimits()
RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SHEET = "xl/worksheets/sheet1.bin"
END = _record(0x0192, b"")


def edited(
    data: bytes, parts: Mapping[str, bytes | str | Callable[[bytes], bytes] | None]
) -> bytes:
    """`data`'s package with parts added, replaced, changed or (`None`) taken out."""
    source = zipfile.ZipFile(io.BytesIO(data))
    held = {info.filename: source.read(info) for info in source.infolist()}
    for name, part in parts.items():
        if part is None:
            del held[name]
        elif callable(part):
            held[name] = part(held[name])
        else:
            held[name] = part.encode() if isinstance(part, str) else part
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, body in held.items():
            archive.writestr(name, body)
    return out.getvalue()


def relationships(*rows: tuple[str, str]) -> str:
    return (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="r{n}" Type="{kind if ":" in kind else RELS + kind}" '
            f'Target="{target}"/>'
            for n, (kind, target) in enumerate(rows)
        )
        + "</Relationships>"
    )


def with_records(*records: bytes, rows: Any = (("first",),)) -> bytes:  # noqa: ANN401
    """A workbook of one sheet with `records` put before the end of its cells."""
    return edited(
        xlsb_bytes({"S": rows}), {SHEET: lambda part: part.replace(END, b"".join(records) + END)}
    )


def cell(kind: int, column: int, value: bytes) -> bytes:
    return _record(kind, struct.pack("<II", column, 0) + value)


def short(kind: int, value: bytes = b"") -> bytes:
    return _record(kind, b"\0" * 4 + value)


def rk(raw: int) -> bytes:
    return struct.pack("<I", raw & 0xFFFFFFFF)


# --- .xlsb: every cell --------------------------------------------------------------------


def test_every_kind_of_cell_is_read(tmp_path: Path) -> None:
    double = struct.unpack("<I", struct.pack("<d", 0.5)[4:])[0]
    data = with_records(
        cell(6, 1, _wide("inline")),
        cell(62, 2, b"\0" + _wide("rich")),
        cell(2, 3, rk(-7 << 2 | 2)),
        cell(2, 4, rk(1250 << 2 | 3)),
        cell(2, 5, rk(double)),
        cell(3, 6, b"\x17"),
        cell(3, 7, b"\x99"),
        cell(1, 8, b""),
        # `short` cells name no column: each stands right of the one before.
        short(12),
        short(13, rk(3 << 2 | 2)),
        short(14, b"\x2a"),
        short(15, b"\1"),
        short(16, struct.pack("<d", 2.5)),
        short(17, _wide("short inline")),
        short(18, struct.pack("<I", 0)),
        short(61, b"\0" + _wide("short rich")),
        _record(49, b"\0" * 4),  # a cell's metadata is no cell
        cell(4, 20, b"\0"),
    )
    result = run(tmp_path, "a.xlsb", data)
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    assert text(result).splitlines() == [
        "A1: first",
        "B1: inline",
        "C1: rich",
        "D1: -7",
        "E1: 12.5",
        "F1: 0.5",
        "G1: #REF!",
        "H1: #ERROR(0x99)",
        "K1: 3",
        "L1: #N/A",
        "M1: TRUE",
        "N1: 2.5",
        "O1: short inline",
        "P1: first",
        "Q1: short rich",
        "U1: FALSE",
    ]


@pytest.mark.parametrize(
    ("record", "code"),
    [
        (cell(63, 1, _wide("of a later kind")), "cells_not_extracted"),
        (cell(7, 1, struct.pack("<I", 9)), "cells_not_extracted"),  # no such string
        (cell(6, 1, struct.pack("<I", 9) + b"x\0"), "cells_not_extracted"),  # shorter than said
        (cell(5, 1, b"\0\0"), "cells_not_extracted"),
        (cell(6, 16_384, _wide("past XFD")), "sheet_limit"),
        (_record(0, struct.pack("<I", 1_048_576)), "sheet_limit"),
    ],
)
def test_a_cell_that_is_not_read_is_a_gap_and_the_rest_is_read(
    tmp_path: Path, record: bytes, code: str
) -> None:
    result = run(tmp_path, "a.xlsb", with_records(record))
    assert result.gaps == (f"'S': {code}",)
    assert (result.status, text(result)) == (JobStatus.PARTIAL, "A1: first")


def test_a_cell_before_any_row_is_a_gap_and_never_row_zero(tmp_path: Path) -> None:
    result = run(tmp_path, "a.xlsb", with_records(cell(6, 1, _wide("nowhere")), rows=()))
    assert result.gaps == ("'S': sheet_limit",)
    assert "nowhere" not in text(result)


def test_a_formula_gives_its_cached_value_and_is_a_gap(tmp_path: Path) -> None:
    data = with_records(
        cell(8, 1, _wide("made") + b"\0" * 8),
        cell(9, 2, struct.pack("<d", 3.0) + b"\0" * 8),
        cell(10, 3, b"\1" + b"\0" * 8),
        cell(11, 4, b"\x07" + b"\0" * 8),
    )
    result = run(tmp_path, "a.xlsb", data)
    assert text(result).splitlines()[1:] == ["B1: made", "C1: 3", "D1: TRUE", "E1: #DIV/0!"]
    assert result.gaps == ("'S': formulas_not_extracted",)


@pytest.mark.parametrize(
    "cut",
    [
        lambda part: part.replace(END, b""),  # it ends between two records
        lambda part: part[: part.index(END)],
        lambda part: part[: part.index(END) - 2],  # and inside one
        lambda part: part[:-5] + b"\x07",
        lambda _part: b"",
        lambda part: part.replace(END, _record(0, b"") + END),  # a row with no number
    ],
)
def test_a_sheet_that_ends_inside_its_cells_is_a_gap(
    tmp_path: Path, cut: Callable[[bytes], bytes]
) -> None:
    data = edited(xlsb_bytes({"S": [["kept", "last"]], "T": [["other"]]}), {SHEET: cut})
    result = run(tmp_path, "a.xlsb", data)
    assert result.gaps == ("'S': sheet_truncated",)
    assert "A1: other" in text(result)


@pytest.mark.parametrize(
    "parts",
    [
        {SHEET: None},
        # Listed, with no relationship that says where it is.
        {"xl/_rels/workbook.bin.rels": lambda part: part.replace(b'Id="rId1"', b'Id="rId9"')},
    ],
)
def test_a_listed_sheet_without_its_part_is_a_gap(tmp_path: Path, parts: Any) -> None:  # noqa: ANN401
    data = edited(xlsb_bytes({"S": [["lost"]], "T": [["other"]]}), parts)
    result = run(tmp_path, "a.xlsb", data)
    assert (result.status, result.gaps) == (JobStatus.PARTIAL, ("'S': sheet_missing",))
    assert locators(result) == ["'T'!A1:A1"]


def test_a_list_of_sheets_that_is_cut_short_is_no_workbook(tmp_path: Path) -> None:
    end = _record(0x0190, b"")
    data = edited(
        xlsb_bytes({"S": [["a"]]}), {"xl/workbook.bin": lambda part: part[: part.index(end)]}
    )
    result = run(tmp_path, "a.xlsb", data)
    assert (result.status, result.reason) == (JobStatus.FAILED, "malformed")


def test_a_binary_workbooks_macros_are_a_gap(tmp_path: Path) -> None:
    result = run(tmp_path, "a.xlsb", xlsb_bytes({"S": [["a"]]}, vba=True))
    assert result.gaps == (f"macros: {MACROS_NOT_EXECUTED}",)


# --- .xlsb: what belongs to a sheet -------------------------------------------------------


def note(row: int, column: int, words: str) -> bytes:
    place = struct.pack("<IIIII", 0, row, row, column, column) + b"\0" * 16
    return _record(0x04FB, place) + _record(0x04FD, b"\0" + _wide(words)) + _record(0x04FC, b"")


def notes(*rows: bytes) -> bytes:
    author = _record(0x04F6, b"") + _record(0x04F8, _wide("Sample")) + _record(0x04F7, b"")
    listed = _record(0x04F9, b"") + b"".join(rows) + _record(0x04FA, b"")
    return _record(0x04F4, b"") + author + listed + _record(0x04F5, b"")


DRAWING = (
    '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:t>{}</a:t></xdr:wsDr>'
)
THREADED = "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment"


def related(kind: str) -> dict[str, bytes | str]:
    """The same notes, threaded comment, drawing and chart, for either kind of workbook."""
    listed = (
        '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<commentList><comment ref="B3" authorId="0"><text><t>check rebar</t></text></comment>'
        '<comment ref="A5" authorId="0"><text><t>and this</t></text></comment></commentList>'
        "</comments>"
    )
    mine = notes(note(2, 1, "check rebar"), note(4, 0, "and this"))
    return {
        f"xl/worksheets/_rels/sheet1.{kind}.rels": relationships(
            ("/comments", f"../comments1.{kind}"),
            (THREADED, "../threadedComments/t1.xml"),
            ("/drawing", "../drawings/drawing1.xml"),
        ),
        f"xl/comments1.{kind}": mine if kind == "bin" else listed,
        "xl/threadedComments/t1.xml": "<x/>",
        "xl/drawings/drawing1.xml": DRAWING.format("in a box"),
        "xl/drawings/_rels/drawing1.xml.rels": relationships(("/chart", "../charts/c.xml")),
    }


def test_a_binary_sheets_notes_and_gaps_are_those_of_the_same_xlsx(tmp_path: Path) -> None:
    row = '<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>'
    plain = run(tmp_path, "a.xlsx", edited(xlsx(row, sheet="S"), related("xml")))
    binary = run(tmp_path, "a.xlsb", edited(xlsb_bytes({"S": [["a"]]}), related("bin")))
    assert [(u.locator, u.text) for u in binary.units] == [(u.locator, u.text) for u in plain.units]
    found = {u.locator: u.text for u in binary.units}
    assert found["'S' comments"] == "B3: check rebar\nA5: and this"
    # WP-NIX-6: the text box is read (after every other unit); the thread is empty;
    # the chart the drawing names is absent, so a settled gap.
    assert binary.units[-1].locator == "'S' drawing text"
    assert binary.units[-1].text == "in a box"
    assert binary.gaps == plain.gaps == ("'S': chart_unreadable",)


@pytest.mark.parametrize(
    "part",
    [
        None,
        b"",
        b"<comments/>",
        notes(note(0, 0, "x"))[:-3],  # no end
        notes(_record(0x04FB, b"\0" * 8)),  # a note with no place
        notes(note(0, 0, "x")).replace(_wide("x"), struct.pack("<I", 99) + b"x\0"),
    ],
)
def test_notes_that_cannot_be_read_are_a_gap(tmp_path: Path, part: bytes | None) -> None:
    parts: dict[str, Any] = {
        "xl/worksheets/_rels/sheet1.bin.rels": relationships(("/comments", "../comments1.bin"))
    }
    if part is not None:
        parts["xl/comments1.bin"] = part
    result = run(tmp_path, "a.xlsb", edited(xlsb_bytes({"S": [["a"]]}), parts))
    assert result.gaps == ("'S': comments_not_extracted",)
    assert locators(result) == ["'S'!A1:A1"]


def test_what_a_binary_sheet_embeds_or_misses_is_a_gap_and_nothing_else_is(tmp_path: Path) -> None:
    def gaps(*rows: tuple[str, str], **parts: str) -> tuple[str, ...]:
        placed = {f"xl/drawings/{name}.xml": body for name, body in parts.items()}
        listed = {"xl/worksheets/_rels/sheet1.bin.rels": relationships(*rows), **placed}
        return run(tmp_path, "a.xlsb", edited(xlsb_bytes({"S": [["a"]]}), listed)).gaps

    assert gaps(("/oleObject", "../embeddings/o.bin")) == ("'S': embedded_object_not_extracted",)
    assert gaps(("/drawing", "../drawings/d.xml")) == ("'S': drawing_text_unreadable",)
    assert gaps(("/drawing", "../drawings/d.xml"), d=DRAWING.format(" ")) == ()
    assert gaps(("/printerSettings", "../p.bin")) == ()


def test_a_chart_sheet_has_no_cells_to_miss(tmp_path: Path) -> None:
    data = edited(
        xlsb_bytes({"S": [["a"]], "T": [["b"]]}),
        {
            SHEET: b"",
            "xl/_rels/workbook.bin.rels": lambda part: part.replace(
                b"/worksheet", b"/chartsheet", 1
            ),
            "xl/worksheets/_rels/sheet1.bin.rels": relationships(("/drawing", "../d.xml")),
            "xl/d.xml": DRAWING.format(""),
            "xl/_rels/d.xml.rels": relationships(("/chart", "charts/c.xml")),
        },
    )
    assert run(tmp_path, "a.xlsb", data).gaps == ("'S': chart_unreadable",)


# --- declared character sets --------------------------------------------------------------

WORDS = "\u041f\u0440\u0438\u0432\u0435\u0442"


@pytest.mark.parametrize(
    ("head", "encoding", "words"),
    [
        ("<meta charset=windows-1251>", "cp1251", WORDS),
        ('<meta content="text/html; charset=koi8-r">', "koi8-r", WORDS),
        ('<?xml version="1.0" encoding="windows-1251"?>', "cp1251", WORDS),
        ("<meta charset='Shift_JIS'>", "cp932", "\u6f22\u5b57\u2460"),  # a Windows-only sign
        ("<meta charset=gb2312>", "gb18030", "\u6c49\u5b57\u9555"),
        # Declared Latin-1 is read as every browser reads it.
        ("<meta charset=iso-8859-1>", "cp1252", "\u201cq\u201d caf\u00e9"),
        ("<meta charset=iso-2022-jp>", "iso2022_jp", "\u6f22\u5b57"),
        ("<meta charset=windows-1251>", "utf-8", WORDS),  # the bytes are right
        ("<meta charset=utf-16>", "utf-8", WORDS),
        ("", "cp1252", "caf\u00e9"),
        ("", "utf-16", WORDS),
        ("<meta charset=no-such-set>", "ascii", "plain"),  # there is nothing to mistake
    ],
)
def test_a_page_is_decoded_by_the_charset_it_declares(
    tmp_path: Path, head: str, encoding: str, words: str
) -> None:
    result = run(tmp_path, "p.html", f"{head}<p>{words}</p>".encode(encoding))
    assert (result.status, result.gaps, text(result)) == (JobStatus.STAGED, (), words)


@pytest.mark.parametrize(
    ("charset", "body", "code"),
    [
        (b"no-such-set", b"caf\xe9", "charset_unknown"),
        (b"punycode", b"caf\xe9", "charset_unknown"),  # a codec, no character set
        (b"unicode_escape", b"caf\xe9", "charset_unknown"),
        (b"x-iso-2022-unknown", b"\x1b$)A plain", "charset_unknown"),
        (b"utf-8", b"caf\xe9", "charset_undecodable"),
        (b"euc-kr", b"caf\xff\xe9 ", "charset_undecodable"),
        (b"utf-16", b"caf\xe9", "charset_undecodable"),
    ],
)
def test_a_charset_that_cannot_be_used_is_a_gap_and_the_page_is_read(
    tmp_path: Path, charset: bytes, body: bytes, code: str
) -> None:
    result = run(tmp_path, "p.html", b"<meta charset=" + charset + b"><p>" + body + b"</p>")
    assert (result.status, result.gaps) == (JobStatus.PARTIAL, (f"document: {code}",))
    assert "caf" in text(result) or "plain" in text(result)


def test_a_page_that_is_no_text_still_fails(tmp_path: Path) -> None:
    result = run(tmp_path, "p.html", b"<meta charset=koi8-r>\0\1\2")
    assert (result.status, result.reason) == (JobStatus.FAILED, "binary_content")


def _hex(words: str, encoding: str) -> bytes:
    return b"".join(b"\\'%02x" % byte for byte in words.encode(encoding))


def test_rtf_is_decoded_by_its_code_page_and_its_fonts() -> None:
    problems: list[str] = []

    def read(body: bytes) -> str:
        return rtf_text(b"{\\rtf1" + body + b"}", problems)

    russian = _hex(WORDS, "cp1251")
    assert read(b"\\ansi\\ansicpg1251 " + russian) == WORDS
    assert read(b"\\ansi " + b"caf\\'e9 \\'93q\\'94") == "caf\u00e9 \u201cq\u201d"
    assert read(b"\\mac caf\\'8e") == "caf\u00e9"
    assert read(b"\\pc caf\\'82") == "caf\u00e9"
    assert read(b"\\pca caf\\'82") == "caf\u00e9"
    assert read(b"\\mac\\ansicpg1252 caf\\'e9") == "caf\u00e9"
    fonts = (
        b"\\ansi\\ansicpg1252\\deff0{\\fonttbl{\\f0\\fcharset0 Arial;}{\\f1\\fnil\\fcharset204 A;}"
        b"{\\f2\\fcharset128 MS Mincho{\\*\\falt x};}{\\f3\\fcharset2 Symbol;}{\\f4\\cpg1250 B;}"
        b"{\\f5\\fcharset1 C;}}"
    )
    # A font's words hold to the end of its group, or to \plain; and after a hidden run.
    assert read(fonts + b"\\'e9{\\f1 " + russian + b"}\\'e9") == f"\u00e9{WORDS}\u00e9"
    assert read(fonts + b"\\f1 " + russian + b"\\plain \\'e9") == f"{WORDS}\u00e9"
    assert read(fonts + b"\\htmlrtf\\f1 no\\htmlrtf0 " + russian) == WORDS
    assert read(fonts + b"\\f4 \\'b9\\f5\\'e9") == "\u0105\u00e9"
    # Two bytes make one character, the second written as itself or not; a new line splits none.
    assert read(fonts + b"\\f2 \\'83A\\'8a\r\n\\'bf\\'8e\\'9a") == "\u30a2\u6f22\u5b57"
    # \uN replaces the bytes after it, whatever their font.
    assert read(fonts + b"\\f2\\uc2\\u28450\\'8a\\'bf ok") == "\u6f22 ok"
    assert read(fonts + b"{\\f3 \\'b7}\\tab item") == "\u00b7 item"
    assert problems == []


def test_rtf_fonts_and_document_sets_choose_the_right_page() -> None:
    def read(body: bytes) -> str:
        return rtf_text(b"{\\rtf1" + body + b"}")

    # A font's own code page holds over its character set, in either order.
    for font in (b"\\cpg1251\\fcharset238", b"\\fcharset238\\cpg1251"):
        assert read(b"{\\fonttbl{\\f1" + font + b" A;}}\\f1 \\'c0") == "\u0410"
    assert read(b"\\pc \\'9b") == "\u00a2"  # 437; 850 would give \u00f8
    assert read(b"\\pca \\'9b") == "\u00f8"
    # The default font is in use from the start.
    fonts = b"\\deff1{\\fonttbl{\\f0\\fcharset0 A;}{\\f1\\fcharset204 B;}}"
    assert read(fonts + b"\\'c0") == "\u0410"


def test_a_unicode_characters_fallback_ends_with_its_group() -> None:
    assert rtf_text(b"{\\rtf1 {\\u8212}next}") == "\u2014next"
    assert rtf_text(b"{\\rtf1 {\\uc2\\u8212?}next}") == "\u2014next"
    assert rtf_text(b"{\\rtf1 \\u8212?next}") == "\u2014next"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"\\ansicpg31337 caf\\'e9", "charset_unknown"),
        (b"{\\fonttbl{\\f1\\fcharset99 A;}}\\f1 caf\\'e9", "charset_unknown"),
        (b"\\ansicpg932 caf\\'81", "charset_undecodable"),  # half a character
        (b"caf\\'81", "charset_undecodable"),  # no character of cp1252
        (b"{\\fonttbl{\\f1\\fcharset2 Symbol;}}caf{\\f1 m}", "charset_undecodable"),
    ],
)
def test_rtf_whose_bytes_cannot_be_decoded_is_a_gap(tmp_path: Path, body: bytes, code: str) -> None:
    rtf = compressed_rtf_uncompressed(b"{\\rtf1" + body + b"}")
    result = run(tmp_path, "m.msg", msg_bytes(body=None, rtf=rtf))
    assert result.gaps == (f"message: {code}",)
    assert "caf" in text(result)


def _narrow(codepage: int | None, body: bytes, prop: str = "1000001E") -> bytes:
    streams = message_streams(body=None, codepage=codepage)
    streams[f"__substg1.0_{prop}"] = body
    return ole_file(streams)


@pytest.mark.parametrize("prop", ["1000001E", "10130102"])
def test_a_message_in_a_set_that_cannot_be_used_is_a_gap(tmp_path: Path, prop: str) -> None:
    def gaps(codepage: int | None, body: bytes) -> tuple[str, ...]:
        result = run(tmp_path, "m.msg", _narrow(codepage, body, prop))
        assert "caf" in text(result)
        return result.gaps

    assert gaps(1251, b"caf " + WORDS.encode("cp1251")) == ()
    assert gaps(None, b"caf\xe9") == ()
    assert gaps(31337, b"cafe") == ()
    assert gaps(31337, b"caf\xe9") == ("message: charset_unknown",)
    assert gaps(949, b"caf\xff ") == ("message: charset_undecodable",)
    if prop == "10130102":  # an HTML body: the internet code page is its fallback
        found = run(tmp_path, "m.msg", ole_file(_coded(html=b"caf\xe9", internet_cpid=31337)))
        assert found.gaps == ("message: charset_unknown",)
        found = run(tmp_path, "m.msg", ole_file(_coded(html=b"caf\xff ", internet_cpid=949)))
        assert found.gaps == ("message: charset_undecodable",)


def _coded(
    subject: bytes | None = None,
    body: bytes | None = None,
    html: bytes | None = None,
    **fields: Any,  # noqa: ANN401
) -> dict[str, bytes]:
    streams = message_streams(body=None, **fields)
    if subject is not None:
        del streams["__substg1.0_0037001F"]
        streams["__substg1.0_0037001E"] = subject
    if body is not None:
        streams["__substg1.0_1000001E"] = body
    if html is not None:
        streams["__substg1.0_10130102"] = html
    return streams


SIGNS = "Caf\u00e9 45\u00b0 \u201cok\u201d"


def test_a_messages_narrow_strings_are_in_its_own_code_page(tmp_path: Path) -> None:
    def read(**fields: Any) -> ExtractionResult:  # noqa: ANN401
        return run(tmp_path, "m.msg", ole_file(_coded(**fields)))

    western = SIGNS.encode("cp1252")
    # The internet set is not what the properties are written in.
    found = read(subject=western, body=western, codepage=1252, internet_cpid=65001)
    assert found.gaps == ()
    assert found.units[0].text.endswith(f"Subject: {SIGNS}")
    assert found.units[-1].text == SIGNS
    russian = WORDS.encode("cp1251")
    found = read(subject=russian, body=russian, codepage=1251, internet_cpid=1252)
    assert (found.gaps, found.units[-1].text) == ((), WORDS)
    assert found.units[0].text.endswith(f"Subject: {WORDS}")
    # No code page: cp1252, and what it cannot decode is a gap.
    found = read(body=western)
    assert (found.gaps, found.units[-1].text) == ((), SIGNS)
    found = read(body=b"caf\x81 ok")
    assert found.gaps == ("message: charset_undecodable",)
    assert found.units[-1].text == "caf\ufffd ok"


@pytest.mark.parametrize(
    ("html", "internet", "words"),
    [
        (b"<p>" + WORDS.encode("cp1251"), 1251, WORDS),  # the internet set, not the message's
        (b"<meta charset=koi8-r><p>" + WORDS.encode("koi8-r"), 1251, WORDS),  # its own first
        (b"<p>" + SIGNS.encode("cp1252"), None, SIGNS),  # neither: the message's
        (SIGNS.encode("utf-16"), 1251, SIGNS),  # a byte order mark says it all
    ],
)
def test_an_html_body_falls_back_to_the_internet_code_page(
    tmp_path: Path, html: bytes, internet: int | None, words: str
) -> None:
    streams = _coded(html=html, codepage=1252, internet_cpid=internet)
    found = run(tmp_path, "m.msg", ole_file(streams))
    assert (found.gaps, found.units[-1].text) == ((), words)


def _named(streams: dict[str, bytes], name: bytes, prefix: str = "") -> dict[str, bytes]:
    place = f"{prefix}__attach_version1.0_#00000000/__substg1.0_3707"
    del streams[place + "001F"]
    return {**streams, place + "001E": name}


def test_an_attachments_narrow_name_is_in_its_messages_code_page(tmp_path: Path) -> None:
    name = WORDS + ".txt"
    streams = _named(
        message_streams(codepage=1251, attachments=[("x.txt", b"words")]), name.encode("cp1251")
    )
    found = run(tmp_path, "m.msg", ole_file(streams))
    assert f"attachment:1:{name}#line 1" in locators(found)
    assert found.gaps == ()


@pytest.mark.parametrize(("own", "expected"), [(None, WORDS), (1253, "\u0391\u0392")])
def test_an_attached_message_uses_its_own_code_page_else_its_parents(
    tmp_path: Path, own: int | None, expected: str
) -> None:
    inner = embedded(codepage=own, body=None)
    del inner["__substg1.0_0037001F"]
    inner["__substg1.0_0037001E"] = expected.encode("cp1253" if own else "cp1251")
    inner["__substg1.0_1000001E"] = expected.encode("cp1253" if own else "cp1251")
    attached = embedded(attachments=[("x.txt", b"inner words")])
    for key, value in list(attached.items()):
        if key.startswith("__attach_version1.0_#"):
            inner[key] = value  # the attached message's own attachment
    streams = message_streams(codepage=1251, attachments=[("inner", inner)])
    nested = "__attach_version1.0_#00000000/__substg1.0_3701000D/"
    streams = _named(streams, "\u0418\u043c\u044f".encode("cp1251"))
    streams = _named(streams, WORDS.encode("cp1253" if own else "cp1251", "replace"), nested)
    found = run(tmp_path, "m.msg", ole_file(streams))
    texts = {unit.locator: unit.text for unit in found.units}
    place = "attachment:1:\u0418\u043c\u044f"
    assert texts[f"{place}#header"].endswith(f"Subject: {expected}")
    assert texts[f"{place}#body line 1"] == expected
    inner_name = WORDS if own is None else WORDS.encode("cp1253", "replace").decode("cp1253")
    assert f"{place}#attachment:1:{member_name(inner_name)}#line 1" in texts


def test_an_attached_message_in_its_parents_unknown_code_page_is_a_gap(tmp_path: Path) -> None:
    inner = embedded(body=None)
    inner["__substg1.0_1000001E"] = b"caf\xe9"
    streams = message_streams(codepage=31337, attachments=[("inner", inner)])
    found = run(tmp_path, "m.msg", ole_file(streams))
    assert found.gaps == ("attachment:1:inner#message: charset_unknown",)


@pytest.mark.parametrize("codepage", [1251, None])
def test_an_unknown_internet_code_page_leaves_an_undeclared_html_body_unknown(
    tmp_path: Path, codepage: int | None
) -> None:
    def read(html: bytes) -> ExtractionResult:
        streams = _coded(html=html, codepage=codepage, internet_cpid=31337)
        return run(tmp_path, "m.msg", ole_file(streams))

    found = read(b"<p>" + WORDS.encode("cp1251"))
    assert found.gaps == ("message: charset_unknown",)
    # What declares its own set, is UTF-8 or is plain ASCII needs no other.
    for html, words in (
        (b"<meta charset=koi8-r><p>" + WORDS.encode("koi8-r"), WORDS),
        (b"<p>" + WORDS.encode("utf-8"), WORDS),
        (b"<p>plain", "plain"),
    ):
        found = read(html)
        assert (found.gaps, found.units[-1].text) == ((), words)


def _attached(prefix: str, name: bytes, **fields: Any) -> dict[str, bytes]:  # noqa: ANN401
    """A message of code page 31337 with one attachment whose name is `name`, 8-bit."""
    streams = message_streams(codepage=31337, **fields)
    return _named(streams, name, prefix)


def test_an_attachment_whose_name_cannot_be_decoded_is_named_by_its_number(
    tmp_path: Path,
) -> None:
    russian = WORDS.encode("cp1251")
    streams = _attached("", russian + b".txt", attachments=[("x.txt", b"words")])
    found = run(tmp_path, "m.msg", ole_file(streams))
    assert locators(found)[-1] == "attachment:1:attachment-1#line 1"
    assert found.gaps == ("attachment:1:attachment-1: charset_unknown",)
    # An attached message: its own gaps are under the same name.
    inner = embedded(body=None)
    inner["__substg1.0_1000001E"] = b"caf\xe9"
    streams = _attached("", russian, attachments=[("inner", inner)])
    found = run(tmp_path, "m.msg", ole_file(streams))
    assert "attachment:1:attachment-1#header" in locators(found)
    assert found.gaps == (
        "attachment:1:attachment-1: charset_unknown",
        "attachment:1:attachment-1#message: charset_unknown",
    )


def _broken_first(**fields: Any) -> dict[str, bytes]:  # noqa: ANN401
    """A message whose first attachment's properties are a storage, not a stream."""
    streams = message_streams(attachments=[("a.txt", b"one"), ("b.txt", b"two")], **fields)
    place = "__attach_version1.0_#00000000/__properties_version1.0"
    streams[place + "/inside"] = streams.pop(place)
    return streams


def test_an_attachment_with_unreadable_records_costs_only_itself(tmp_path: Path) -> None:
    found = run(tmp_path, "m.msg", ole_file(_broken_first()))
    assert found.gaps == ("attachment:1: malformed",)
    assert locators(found)[:2] == ["header", "body lines 1-2"]
    assert locators(found)[-1] == "attachment:2:b.txt#line 1"


def test_no_fault_of_the_name_scan_costs_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = msg._Message

    def failing(ole: Any, storage: list[str], *args: Any) -> Any:  # noqa: ANN401
        if storage and storage[-1].endswith("#00000000"):
            raise RuntimeError("synthetic")
        return real(ole, storage, *args)

    monkeypatch.setattr(msg, "_Message", failing)
    found = run(tmp_path, "m.msg", msg_bytes(attachments=[("a.txt", b"one"), ("b.txt", b"two")]))
    # Only `member` speaks of attachment 1: a reader failure, tried again later.
    assert locators(found) == ["header", "body lines 1-2", "attachment:2:b.txt#line 1"]
    assert (found.status, found.reason, found.gaps) == (
        JobStatus.PARTIAL,
        "extractor_error",
        ("document: extractor_error",),  # the walk's name for a member that raised
    )

    # A machine's error is never hidden by it.
    def full(ole: Any, storage: list[str], *args: Any) -> Any:  # noqa: ANN401
        if storage and storage[-1].endswith("#00000000"):
            raise OSError(errno.ENOSPC, "write")
        return real(ole, storage, *args)

    monkeypatch.setattr(msg, "_Message", full)
    found = run(tmp_path, "m.msg", msg_bytes(attachments=[("a.txt", b"one")]))
    assert (found.status, found.reason) != (JobStatus.STAGED, None)
    assert "header" not in locators(found)


def test_the_name_scan_beats_for_a_long_list(monkeypatch: pytest.MonkeyPatch) -> None:
    beats: list[int] = []
    monkeypatch.setattr(msg.heartbeat, "beat", lambda: beats.append(1))
    monkeypatch.setattr(msg, "_Message", lambda *_a: (_ for _ in ()).throw(ValueError("x")))
    box = object.__new__(msg.MessageContainer)
    box._ole, box._message, box._attachments = None, None, [["a"]] * 600
    assert box._names() == []
    assert len(beats) == 2


def test_an_attached_message_never_takes_its_parents_internet_code_page(tmp_path: Path) -> None:
    russian = WORDS.encode("cp1251")
    inner = embedded(body=None)
    inner["__substg1.0_10130102"] = b"<p>" + russian
    streams = message_streams(codepage=1252, internet_cpid=1251, attachments=[("inner", inner)])
    found = run(tmp_path, "m.msg", ole_file(streams))
    texts = {unit.locator: unit.text for unit in found.units}
    assert texts["attachment:1:inner#body line 1"] == russian.decode("cp1252")


def test_a_code_page_is_known_by_its_windows_meaning() -> None:
    assert charsets.codepage(28591) == charsets.codepage(20127) == "cp1252"
    assert (charsets.codepage(936), charsets.codepage(10000)) == ("gb18030", "mac-roman")
    assert charsets.codepage(0) is charsets.codepage(None) is charsets.codepage("1252") is None


# --- the machine's errors are not the document's ------------------------------------------


def _outcome(result: ExtractionResult) -> tuple[JobStatus, str | None]:
    return result.status, result.reason


FULL = (JobStatus.DEFERRED, "resource_limit")
BROKEN = (JobStatus.DEFERRED, "extractor_error")


def test_a_gif_is_not_called_undecodable_for_a_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = io.BytesIO()
    Image.new("L", (20, 10), 255).save(buffer, "GIF")

    def failing(error: OSError) -> ExtractionResult:
        def save(*_args: object, **_options: object) -> None:
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(Image.Image, "save", save)
            return run(tmp_path, "a.gif", buffer.getvalue())

    assert _outcome(failing(OSError(errno.ENOSPC, "full"))) == FULL
    assert _outcome(failing(OSError(errno.EIO, "disk"))) == BROKEN
    # Pillow's own word for a bad image has no errno.
    assert _outcome(failing(OSError("broken data"))) == (JobStatus.FAILED, "image_undecodable")


@pytest.mark.parametrize("name", ["a.xlsb", "a.docm"])
@pytest.mark.parametrize("where", ["open", "read"])
def test_a_package_is_not_called_malformed_for_a_failing_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, where: str
) -> None:
    data = {
        "a.xlsb": xlsb_bytes({"S": [["a"]]}),
        "a.docm": _with_vba(docx(para("words")), "word/vbaProject.bin"),
        "a.docx": docx(para("words")),
    }

    def failing(name: str, error: OSError) -> ExtractionResult:
        def fail(*_args: object, **_options: object) -> Any:  # noqa: ANN401
            raise error

        with monkeypatch.context() as patch:
            owner, attribute = (
                (ooxml.zipfile, "ZipFile") if where == "open" else (zipfile.ZipFile, "open")
            )
            patch.setattr(owner, attribute, fail)
            return run(tmp_path, name, data[name])

    assert _outcome(failing(name, OSError(errno.EIO, "disk"))) == BROKEN
    assert _outcome(failing(name, OSError(errno.ENOMEM, "memory"))) == FULL
    malformed = (JobStatus.FAILED, "malformed")
    assert _outcome(failing(name, OSError("bad archive"))) == malformed
    assert _outcome(failing(name, OSError(errno.EINVAL, "a place before the file"))) == malformed
    # The readers there were before are as they were.
    assert _outcome(failing("a.docx", OSError(errno.EIO, "disk"))) == malformed


def test_a_converted_copy_is_not_called_malformed_for_a_failing_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_options: object) -> Any:  # noqa: ANN401
        raise OSError(errno.EIO, "disk")

    path = tmp_path / "copy.docx"
    path.write_bytes(docx(para("words")))
    assert ooxml.extract_converted(path, "docx", LIMITS).status is JobStatus.STAGED
    monkeypatch.setattr(zipfile.ZipFile, "open", fail)
    with pytest.raises(OSError, match="disk"):
        ooxml.extract_converted(path, "docx", LIMITS)


@pytest.mark.parametrize("at", ["parse", "load_key", "decrypt"])
def test_a_locked_document_is_not_judged_by_a_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    raised: list[OSError] = []

    class Office:
        def __init__(self, _handle: object) -> None:
            self._fail("parse")

        def _fail(self, step: str) -> None:
            if step == at:
                raise raised[-1]

        def is_encrypted(self) -> bool:
            return True

        def load_key(self, password: str) -> None:
            self._fail("load_key")

        def decrypt(self, out: io.BytesIO) -> None:
            self._fail("decrypt")

    monkeypatch.setattr(encrypted, "_legacy_class", lambda _kind: Office)
    path = tmp_path / "a.doc"
    path.write_bytes(b"x")
    raised.append(OSError(errno.ENOSPC, "full"))
    with pytest.raises(OSError, match="full"):
        encrypted.decrypt_legacy(path, "doc", ("pw",))
    raised.append(OSError("bad stream"))
    verdict = None if at == "parse" else encrypted.Refusal.MALFORMED
    assert encrypted.decrypt_legacy(path, "doc", ("pw",)) is verdict


def test_an_invalid_offset_is_the_documents_fault_and_a_full_disk_is_not() -> None:
    encrypted._raise_fault(OSError(errno.EINVAL, "seek"))  # zipfile's word for a bad offset
    encrypted._raise_fault(OSError("no errno"))
    encrypted._raise_fault(ValueError("bad"))
    with pytest.raises(OSError, match="write"):
        encrypted._raise_fault(OSError(errno.ENOSPC, "write"))


# --- schedules ----------------------------------------------------------------------------


def _xer(*blobs: str) -> bytes:
    rows = "".join(f"%R\t{n}\tWeek {n}\t{blob}\r\n" for n, blob in enumerate(blobs, 1))
    table = f"%T\tCALENDAR\r\n%F\tclndr_id\tclndr_name\tclndr_data\r\n{rows}".encode()
    return xer_text().replace(b"%T\tPROJWBS", table + b"%T\tPROJWBS")


def test_a_p6_calendar_is_read_as_its_week_and_exceptions(tmp_path: Path) -> None:
    day = ((480, 720), (780, 1440))
    data = CalendarData(
        week=(day, day, (), (), (), (), ()),
        exceptions=((date(2026, 1, 1), ()), (date(2026, 1, 3), ((420, 660),))),
    )
    result = run(tmp_path, "p.xer", _xer(render_calendar_data(data), ""))
    assert (result.status, result.gaps) == (JobStatus.STAGED, ())
    (calendars,) = [unit for unit in result.units if unit.locator == "CALENDAR rows 1-2"]
    assert calendars.text.splitlines() == [
        "clndr_id=1 | clndr_name=Week 1 | week=Mon 08:00-12:00 13:00-24:00; "
        "Tue 08:00-12:00 13:00-24:00; Wed off; Thu off; Fri off; Sat off; Sun off | "
        "exceptions=2026-01-01 off; 2026-01-03 07:00-11:00",
        "clndr_id=2 | clndr_name=Week 2",
    ]


def test_a_p6_calendar_past_the_readers_bounds_is_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = ((480, 720),)
    data = CalendarData(
        week=(day, day, (), (), (), (), ()),
        exceptions=tuple((date(2026, 1, n), ()) for n in (1, 2, 3)),
    )
    blob = render_calendar_data(data)
    assert run(tmp_path, "p.xer", _xer(blob)).gaps == ()
    real = xer.xer_limits
    for bound in (
        {"calendar_exceptions": 2},
        {"calendar_tree_depth": 2},
        {"calendar_tree_nodes": 5},
    ):
        monkeypatch.setattr(xer, "xer_limits", lambda limits, b=bound: replace(real(limits), **b))
        result = run(tmp_path, "p.xer", _xer(blob))
        assert result.gaps == ("CALENDAR rows 1: calendar_data_not_extracted",)


def test_a_calendar_nested_past_any_stack_is_a_gap_not_a_crash(tmp_path: Path) -> None:
    deep = "(0||x()(" * 5000 + ")" * 10000
    result = run(tmp_path, "p.xer", _xer(deep))
    assert result.gaps == ("CALENDAR rows 1: calendar_data_not_extracted",)


def test_a_p6_calendar_that_cannot_be_read_is_a_gap(tmp_path: Path) -> None:
    good = render_calendar_data(CalendarData(week=None, exceptions=()))
    result = run(tmp_path, "p.xer", _xer("(0||broken", good, "text"))
    assert result.gaps == ("CALENDAR rows 1, 3: calendar_data_not_extracted",)
    assert "clndr_name=Week 1" in text(result) and "broken" not in text(result)

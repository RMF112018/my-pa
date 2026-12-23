"""Binary workbooks (`.xlsb`, BIFF12 parts in an OOXML package) (WP-PDI-25).

The package is opened, bounded and (when password-protected) decrypted exactly
as an `.xlsx` is (`ooxml._Package`: entries, declared and actual inflated
bytes, part size, compression ratio); `pyxlsb` (LGPL-3.0-or-later, pure Python)
splits its parts into BIFF12 records from memory -- never through its
`Workbook`, which copies parts to the system temporary directory. The records
are read here, by MS-XLSB. Only the values Excel cached are read (a formula's
cached result); nothing is evaluated or executed. Units and locators are those
of `.xlsx`: `'Sheet'!A1:F40`, one line `REF: value` per non-empty cell, and
`'Sheet' comments`, one line `REF: text` per note.

WP-NIX-6: threaded comments, text boxes, charts and SmartArt (XML parts even in
a binary workbook) are read as `.xlsx` reads them (`ooxml._sheet_extras`).
What is there and not read is a gap, by the `.xlsx` reader's name where it has
one: embedded objects, `macros: macros_not_executed`, `sheet_limit`, and
`related_part_missing` (a thread or drawing listed without its part).
Besides those: `formulas_not_extracted` (a formula is stored compiled, and
`.xlsx` has its text), `comments_not_extracted` (a notes part that is missing or
not one), `cells_not_extracted` (a cell record of a kind this reader does not
know, or naming a string that is not there), `sheet_missing` (a listed sheet
without its part) and `sheet_truncated` (a sheet that ends inside its cells).
"""

from __future__ import annotations

import io
import struct
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

from pyxlsb import BIFF12Reader, biff12  # type: ignore[import-untyped]

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    MACROS_NOT_EXECUTED,
    ExtractionLimits,
    ExtractionResult,
    UnitCollector,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.ooxml import (
    MAX_COLUMN,
    MAX_ROW,
    Passwords,
    _add,
    _add_extras,
    _column_letters,
    _Gaps,
    _main_part,
    _no_passwords,
    _not_extracted,
    _Package,
    _quoted,
    _RefusedError,
    _relationships,
    _run,
    _sheet_extras,
)

__all__ = ["ENGINE_VERSION", "extract_xlsb"]

ENGINE_VERSION: Final = f"pyxlsb {version('pyxlsb')}"
_METHOD: Final = EXTRACTORS["xlsb"].method
#: Record numbers `pyxlsb` has no name for (MS-XLSB 2.3), as it numbers them.
#: A cell is named by its value; a `SHORT` one stands in the next column.
_INLINE, _RICH = 6, 62
_SHORT_BLANK, _SHORT_NUM, _SHORT_ERROR, _SHORT_BOOL = 12, 13, 14, 15
_SHORT_FLOAT, _SHORT_INLINE, _SHORT_STRING, _SHORT_RICH = 16, 17, 18, 61
_SHORT: Final = {
    _SHORT_BLANK: biff12.BLANK,
    _SHORT_NUM: biff12.NUM,
    _SHORT_ERROR: biff12.BOOLERR,
    _SHORT_BOOL: biff12.BOOL,
    _SHORT_FLOAT: biff12.FLOAT,
    _SHORT_INLINE: _INLINE,
    _SHORT_STRING: biff12.STRING,
    _SHORT_RICH: _RICH,
}
_FORMULAS: Final = frozenset(range(biff12.FORMULA_STRING, biff12.FORMULA_BOOLERR + 1))
_CELLS: Final = frozenset({*range(biff12.BLANK, biff12.FORMULA_BOOLERR + 1), _RICH})
#: One-byte records between cells that hold no value of their own: future-record
#: and alternate-content marks (35-38), cell and value metadata (49, 50).
_NO_VALUE: Final = frozenset({35, 36, 37, 38, 49, 50})
_ERRORS: Final = {
    0x00: "#NULL!",
    0x07: "#DIV/0!",
    0x0F: "#VALUE!",
    0x17: "#REF!",
    0x1D: "#NAME?",
    0x24: "#NUM!",
    0x2A: "#N/A",
    0x2B: "#GETTING_DATA",
}
#: Sheets that have no cell table.
_CELLLESS: Final = ("/chartsheet", "/dialogsheet")


class _TruncatedError(Exception):
    """A part ends inside a record."""


class _Raw:
    """A `pyxlsb` handler that gives a record's own bytes."""

    def read(self, reader: Any, _record: int, size: int) -> bytes:  # noqa: ANN401
        data: bytes = reader.read(size)
        if len(data) < size:
            raise _TruncatedError
        return data


class _Handlers(dict[int, _Raw]):
    _raw = _Raw()

    def get(self, _key: int, _default: object = None) -> _Raw:
        return self._raw


class _Records(BIFF12Reader):  # type: ignore[misc]
    """Every record of a part, known to `pyxlsb` or not, as `(number, bytes)`."""

    handlers = _Handlers()


def _records(package: _Package, part: str) -> Iterator[tuple[int, bytes]]:
    records: Iterator[tuple[int, bytes]] = _Records(fp=io.BytesIO(b"".join(package.chunks(part))))
    return records


def _wide(data: bytes, at: int) -> tuple[str, int]:
    """The counted UTF-16 string at `at`, and where it ends."""
    (length,) = struct.unpack_from("<I", data, at)
    end = at + 4 + 2 * length
    if end > len(data):
        raise ValueError("string")
    return data[at + 4 : end].decode("utf-16-le", errors="replace"), end


def _number(data: bytes, at: int) -> float:
    """An `RkNumber`: 30 bits of an integer or of a double, perhaps in hundredths."""
    (raw,) = struct.unpack_from("<i", data, at)
    if raw & 2:
        value = float(raw >> 2)
    else:
        (value,) = struct.unpack("<d", b"\0\0\0\0" + struct.pack("<I", raw & 0xFFFFFFFC))
    return value / 100 if raw & 1 else value


def _shown(value: float) -> str:
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)


def _value(kind: int, data: bytes, at: int, strings: list[str]) -> str | None:
    """The cell's text; `None` for a blank one. `IndexError`: it names no string there is."""
    if kind == biff12.BLANK:
        return None
    if kind == biff12.STRING:
        return strings[int(struct.unpack_from("<I", data, at)[0])]
    if kind in (_INLINE, biff12.FORMULA_STRING):
        return _wide(data, at)[0]
    if kind == _RICH:
        return _wide(data, at + 1)[0]
    if kind == biff12.NUM:
        return _shown(_number(data, at))
    if kind in (biff12.FLOAT, biff12.FORMULA_FLOAT):
        return _shown(struct.unpack_from("<d", data, at)[0])
    if kind in (biff12.BOOL, biff12.FORMULA_BOOL):
        return "TRUE" if data[at] else "FALSE"
    return _ERRORS.get(data[at], f"#ERROR({data[at]:#04x})")


def _sheet(
    package: _Package,
    part: str,
    name: str,
    strings: list[str],
    collector: UnitCollector,
    gaps: _Gaps,
) -> None:
    limits = collector.limits
    target, most = limits.target_passage_chars, limits.max_block_units
    lines: list[str] = []
    bounds: list[int] = []
    chars = 0
    row = 0
    column = 0
    in_data = whole = False

    def flush() -> None:
        nonlocal chars
        if lines:
            first = f"{_column_letters(bounds[0])}{bounds[2]}"
            last = f"{_column_letters(bounds[1])}{bounds[3]}"
            _add(collector, f"{_quoted(name)}!{first}:{last}", "\n".join(lines), _METHOD)
            lines.clear()
            bounds.clear()
            chars = 0

    try:
        for record, data in _records(package, part):
            heartbeat.beat()
            if record == biff12.SHEETDATA:
                in_data = True
            elif record == biff12.SHEETDATA_END:
                whole = True
                break
            elif not in_data:
                continue
            elif record == biff12.ROW:
                (row,) = struct.unpack_from("<I", data)
                row, column = row + 1, 0
                if row > MAX_ROW:
                    gaps.add(_quoted(name), "sheet_limit")
                    whole = True
                    break
            elif record in _CELLS or record in _SHORT:
                kind = _SHORT.get(record, record)
                if record in _SHORT:
                    column, at = column + 1, 4
                else:
                    column, at = struct.unpack_from("<I", data)[0] + 1, 8
                if column > MAX_COLUMN or row < 1:
                    gaps.add(_quoted(name), "sheet_limit")
                    continue
                if kind in _FORMULAS:
                    gaps.add(_quoted(name), "formulas_not_extracted")
                try:
                    text = _value(kind, data, at, strings)
                except (struct.error, ValueError, IndexError):
                    gaps.add(_quoted(name), "cells_not_extracted")
                    continue
                if text is None or not text.strip():
                    continue
                line = f"{_column_letters(column)}{row}: {text}"
                if bounds and row != bounds[3] and (chars >= target or len(lines) >= most):
                    flush()
                if not bounds:
                    bounds.extend([column, column, row, row])
                else:
                    bounds[0] = min(bounds[0], column)
                    bounds[1] = max(bounds[1], column)
                    bounds[3] = max(bounds[3], row)
                lines.append(line)
                chars += len(line) + 1
            elif record < 0x80 and record not in _NO_VALUE:
                gaps.add(_quoted(name), "cells_not_extracted")
    except (_TruncatedError, struct.error):
        whole = False
    if not whole:
        gaps.add(_quoted(name), "sheet_truncated")
    flush()


def _notes(package: _Package, part: str) -> list[str] | None:
    """`REF: text` per note of a sheet; `None` when the part is not a whole list of notes."""
    notes: list[str] = []
    where = "?"
    try:
        for record, data in _records(package, part):
            if record == biff12.COMMENT:
                row, _last_row, column = struct.unpack_from("<III", data, 4)
                inside = row < MAX_ROW and column < MAX_COLUMN
                where = f"{_column_letters(column + 1)}{row + 1}" if inside else "?"
            elif record == biff12.TEXT:
                text = _wide(data, 1)[0].strip()
                if text:
                    notes.append(f"{where}: {text}")
            elif record == biff12.COMMENTS_END:
                return notes
    except (_TruncatedError, struct.error, ValueError):
        pass
    return None


def _sheet_related(
    package: _Package,
    part: str,
    name: str,
    collector: UnitCollector,
    gaps: _Gaps,
    extras: list[tuple[str, str]],
) -> None:
    """A sheet's notes (extracted), its embedded objects (gaps); WP-NIX-6: its threaded
    comments, text boxes, charts and SmartArt queued in `extras` (`ooxml._sheet_extras`)."""
    related = _relationships(package, part)
    where = _quoted(name)
    for kind, target in related.values():
        if kind.endswith("/comments"):
            notes = _notes(package, target) if package.has(target) else None
            if notes is None:
                gaps.add(where, "comments_not_extracted")
            elif notes:
                _add(collector, f"{where} comments", "\n".join(notes), _METHOD)
        elif kind.endswith(("/threadedComment", "/drawing")):
            if not package.has(target):
                gaps.add(where, "related_part_missing")
            else:
                _sheet_extras(package, kind, target, where, gaps, extras)
    for code in sorted(_not_extracted(related)):
        gaps.add(where, code)


def _xlsb(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    if any(name.lower().endswith("vbaproject.bin") for name in package.names()):
        gaps.add("macros", MACROS_NOT_EXECUTED)
    try:
        return _workbook(package, collector, gaps)
    except (_TruncatedError, struct.error, ValueError):
        # A list of sheets or strings that cannot be read: not a well-formed workbook.
        raise _RefusedError("malformed") from None


def _workbook(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    workbook = _main_part(package)
    rels = _relationships(package, workbook)
    sheets: list[tuple[str, str, str]] = []
    names: set[str] = set()
    for record, data in _records(package, workbook):
        if record == biff12.SHEET:
            related, end = _wide(data, 8)
            base = _wide(data, end)[0][:100] or "Sheet"
            name, copy = base, 1
            while name in names:
                copy += 1
                name = f"{base} ({copy})"
            names.add(name)
            sheets.append((name, *rels.get(related, ("", ""))))
        elif record == biff12.SHEETS_END:
            break
    else:
        raise ValueError("sheets")
    strings: list[str] = []
    for kind, part in rels.values():
        if kind.endswith("/sharedStrings") and package.has(part):
            strings = [
                _wide(data, 1)[0] for record, data in _records(package, part) if record == biff12.SI
            ]
    extras: list[tuple[str, str]] = []
    for name, kind, sheet in sheets:
        if not package.has(sheet):
            gaps.add(_quoted(name), "sheet_missing")
            continue
        if not kind.endswith(_CELLLESS):
            _sheet(package, sheet, name, strings, collector, gaps)
        _sheet_related(package, sheet, name, collector, gaps, extras)
    return len(sheets) + _add_extras(collector, extras, _METHOD)


def extract_xlsb(
    path: Path,
    limits: ExtractionLimits,
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
) -> ExtractionResult:
    return _run(path, limits, _xlsb, window, passwords, faults=True)

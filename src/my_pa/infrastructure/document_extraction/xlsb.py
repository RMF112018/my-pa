"""Binary workbooks (`.xlsb`, BIFF12 parts in an OOXML package) (WP-PDI-25).

The package is opened, bounded and (when password-protected) decrypted exactly
as an `.xlsx` is (`ooxml._Package`: entries, declared and actual inflated
bytes, part size, compression ratio); its BIFF12 records are then read with
`pyxlsb`'s record reader (LGPL-3.0-or-later, pure Python) from memory -- never
its `Workbook`, which copies parts to the system temporary directory. Only the
values Excel cached are read (a formula's cached result, never the formula);
nothing is evaluated or executed. Units and locators are those of `.xlsx`:
`'Sheet'!A1:F40`, one line `REF: value` per non-empty cell. A sheet whose
declared dimension exceeds Excel's limits is the gap `'Sheet': sheet_limit`.
"""

from __future__ import annotations

import io
import struct
from importlib.metadata import version
from pathlib import Path
from typing import Final

from pyxlsb import BIFF12Reader, biff12  # type: ignore[import-untyped]

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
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
    _column_letters,
    _Gaps,
    _main_part,
    _no_passwords,
    _Package,
    _quoted,
    _RefusedError,
    _relationships,
    _run,
)

__all__ = ["ENGINE_VERSION", "extract_xlsb"]

ENGINE_VERSION: Final = f"pyxlsb {version('pyxlsb')}"
_METHOD: Final = EXTRACTORS["xlsb"].method
_CELLS: Final = frozenset(range(biff12.BLANK, biff12.FORMULA_BOOLERR + 1))


def _records(package: _Package, part: str) -> BIFF12Reader:
    return BIFF12Reader(fp=io.BytesIO(b"".join(package.chunks(part))))


def _value(record: int, value: object, strings: list[str]) -> str | None:
    if value is None:
        return None
    if record == biff12.STRING:
        if isinstance(value, int) and 0 <= value < len(strings):
            return strings[value]
        return None
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    if record in (biff12.BOOLERR, biff12.FORMULA_BOOLERR):
        return f"#ERROR({value})"
    return str(value)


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

    def flush() -> None:
        nonlocal chars
        if lines:
            first = f"{_column_letters(bounds[0])}{bounds[2]}"
            last = f"{_column_letters(bounds[1])}{bounds[3]}"
            _add(collector, f"{_quoted(name)}!{first}:{last}", "\n".join(lines), _METHOD)
            lines.clear()
            bounds.clear()
            chars = 0

    in_data = False
    for record, item in _records(package, part):
        heartbeat.beat()
        if record == biff12.SHEETDATA:
            in_data = True
        elif record == biff12.SHEETDATA_END:
            break
        elif not in_data:
            continue
        elif record == biff12.ROW:
            if item.r is None or item.r + 1 > MAX_ROW:
                gaps.add(_quoted(name), "sheet_limit")
                break
            row = item.r + 1
        elif record in _CELLS:
            if item.c is None or item.c + 1 > MAX_COLUMN or row < 1:
                gaps.add(_quoted(name), "sheet_limit")
                continue
            text = _value(record, item.v, strings)
            if text is None or not text.strip():
                continue
            column = item.c + 1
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
    flush()


def _xlsb(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    try:
        return _workbook(package, collector, gaps)
    except (struct.error, TypeError, ValueError, AttributeError, IndexError):
        # A record pyxlsb cannot decode: the package is not a well-formed workbook.
        raise _RefusedError("malformed") from None


def _workbook(package: _Package, collector: UnitCollector, gaps: _Gaps) -> int:
    workbook = _main_part(package)
    rels = _relationships(package, workbook)
    sheets: list[tuple[str, str]] = []
    names: set[str] = set()
    for record, item in _records(package, workbook):
        if record == biff12.SHEET:
            related = rels.get(item.rId or "")
            if related is None:
                continue
            base = (item.name or "Sheet")[:100] or "Sheet"
            name, copy = base, 1
            while name in names:
                copy += 1
                name = f"{base} ({copy})"
            names.add(name)
            sheets.append((name, related[1]))
        elif record == biff12.SHEETS_END:
            break
    strings: list[str] = []
    for kind, part in rels.values():
        if kind.endswith("/sharedStrings") and package.has(part):
            strings = [
                item.t or "" for record, item in _records(package, part) if record == biff12.SI
            ]
    for name, sheet in sheets:
        if package.has(sheet):
            _sheet(package, sheet, name, strings, collector, gaps)
    return len(sheets)


def extract_xlsb(
    path: Path,
    limits: ExtractionLimits,
    window: tuple[int, int] | None = None,
    passwords: Passwords = _no_passwords,
) -> ExtractionResult:
    return _run(path, limits, _xlsb, window, passwords)

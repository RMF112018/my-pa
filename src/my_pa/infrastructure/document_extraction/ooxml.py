"""Office Open XML extraction (`.docx`, `.xlsx`, `.pptx`) with the standard library only.

WP-PDI-10, PLAT-21. Each package is opened with `zipfile` and every part is
parsed by a streaming `expat` parser that refuses any document type
declaration, entity declaration or external entity (`xml_dtd_refused`):
nothing is expanded, fetched or resolved. The archive is bounded before any
part is read (entries, declared total and per-part sizes, compression ratio)
and again while reading (actual decompressed bytes), so a zip bomb is refused
(`archive_limits_exceeded`) rather than inflated. An encrypted package (an
OLE compound file, which is how Office stores a password-protected OOXML
file, or an encrypted zip member) is `unsupported` (`encrypted`). Nothing is
executed: no macro, formula, field, link or embedded object.

Locators:

* `.docx` -- `paragraphs A-B` (body paragraphs outside tables, packed in
  order) and `table T rows A-B` (top-level tables; cells joined by ` | `).
* `.xlsx` -- `'Sheet'!A1:F40`, the bounding range of a block of rows. Each
  non-empty cell is one line `REF: cached value`; a formula is recorded as text
  beside its cached value (`[formula: =...]`), a formula without a cached value
  says so (`[no cached value]`). Formulas are never evaluated; only the values
  Excel cached are read. Shared strings resolve; styles (number formats) do
  not, so dates appear as their serial numbers.
* `.pptx` -- `slide N` and `slide N notes`, in presentation order.
"""

from __future__ import annotations

import posixpath
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Final
from xml.parsers import expat

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
    partial_reason,
)

__all__ = ["extract_docx", "extract_pptx", "extract_xlsx"]

_OLE: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP: Final = b"PK\x03\x04"
_CHUNK: Final = 64 * 1024
_RATIO_FLOOR: Final = 1024 * 1024

W: Final = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S: Final = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
A: Final = "http://schemas.openxmlformats.org/drawingml/2006/main"
P: Final = "http://schemas.openxmlformats.org/presentationml/2006/main"
R: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR: Final = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_DOCUMENT: Final = "/officeDocument"


class _RefusedError(Exception):
    """A closed reason the package cannot be extracted (`code`, `status`)."""

    def __init__(self, code: str, status: JobStatus = JobStatus.FAILED) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class _EnoughError(Exception):
    """The collector is full: stop parsing."""


# --- the archive ------------------------------------------------------------------


class _Package:
    """A bounded zip package (module docstring)."""

    def __init__(self, path: Path, limits: ExtractionLimits) -> None:
        with path.open("rb") as handle:
            head = handle.read(8)
        if head.startswith(_OLE):
            raise _RefusedError("encrypted", JobStatus.UNSUPPORTED)
        if not head.startswith(_ZIP):
            raise _RefusedError("content_type_mismatch")
        try:
            self._zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError, ValueError):
            raise _RefusedError("malformed") from None
        self._limits = limits
        infos = self._zip.infolist()
        if len(infos) > limits.max_archive_entries:
            self.close()
            raise _RefusedError("archive_limits_exceeded")
        declared = 0
        self._infos: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            if info.flag_bits & 0x1:
                self.close()
                raise _RefusedError("encrypted", JobStatus.UNSUPPORTED)
            declared += info.file_size
            ratio_bad = (
                info.file_size > _RATIO_FLOOR
                and info.file_size > limits.max_compression_ratio * max(1, info.compress_size)
            )
            if info.file_size > limits.max_part_bytes or ratio_bad:
                self.close()
                raise _RefusedError("archive_limits_exceeded")
            self._infos[info.filename] = info
        if declared > limits.max_archive_bytes:
            self.close()
            raise _RefusedError("archive_limits_exceeded")
        self.read_bytes = 0

    def close(self) -> None:
        self._zip.close()

    def has(self, name: str) -> bool:
        return name in self._infos

    def chunks(self, name: str) -> Iterator[bytes]:
        """A part's bytes, counted against the declared size and the archive bound."""
        info = self._infos.get(name)
        if info is None:
            raise _RefusedError("malformed")
        read = 0
        try:
            with self._zip.open(info) as member:
                stream: IO[bytes] = member
                while chunk := stream.read(_CHUNK):
                    read += len(chunk)
                    self.read_bytes += len(chunk)
                    if (
                        read > info.file_size
                        or read > self._limits.max_part_bytes
                        or self.read_bytes > self._limits.max_archive_bytes
                    ):
                        raise _RefusedError("archive_limits_exceeded")
                    yield chunk
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError):
            raise _RefusedError("malformed") from None


# --- XML ----------------------------------------------------------------------------


def _refuse(*_args: object) -> None:
    raise _RefusedError("xml_dtd_refused")


def _external(*_args: object) -> int:
    raise _RefusedError("xml_dtd_refused")


def parse(
    chunks: Iterator[bytes],
    start: Callable[[str, dict[str, str]], None],
    end: Callable[[str], None],
    text: Callable[[str], None],
) -> None:
    """Stream one part through expat; a DTD or any entity declaration is refused."""
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.UnparsedEntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _external
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.buffer_text = True
    try:
        for chunk in chunks:
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except expat.ExpatError:
        raise _RefusedError("malformed") from None


def _qname(namespace: str, local: str) -> str:
    return f"{namespace} {local}"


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

    parse(package.chunks(rels), start, lambda _tag: None, lambda _text: None)
    return found


def _main_part(package: _Package) -> str:
    for kind, target in _relationships(package, "").values():
        if kind.endswith(_OFFICE_DOCUMENT):
            return target
    raise _RefusedError("malformed")


def _run(
    path: Path, limits: ExtractionLimits, body: Callable[[_Package, UnitCollector], int]
) -> ExtractionResult:
    collector = UnitCollector(limits)
    try:
        package = _Package(path, limits)
    except _RefusedError as refused:
        return ExtractionResult(refused.status, refused.code)
    try:
        total = body(package, collector)
    except _EnoughError:
        total = None
    except _RefusedError as refused:
        return ExtractionResult(refused.status, refused.code)
    finally:
        package.close()
    truncated = collector.truncated
    return ExtractionResult(
        status=JobStatus.PARTIAL if truncated else JobStatus.STAGED,
        reason=partial_reason((), truncated=truncated),
        units=tuple(collector.units),
        total_units=total,
        inspected_units=None if truncated else total,
    )


def _add(collector: UnitCollector, locator: str, text: str, method: str) -> None:
    if not collector.add(locator, text, method):
        raise _EnoughError


# --- docx ---------------------------------------------------------------------------


def extract_docx(path: Path, limits: ExtractionLimits) -> ExtractionResult:
    return _run(path, limits, _docx)


def _docx(package: _Package, collector: UnitCollector) -> int:
    method = EXTRACTORS["docx"].method
    target = limits_target(collector)
    state = {"tables": 0, "depth": 0, "paragraphs": 0}
    run: list[str] = []
    block: list[str] = []
    block_start = [0]
    rows: list[str] = []
    row_start = [0]
    row_cells: list[str] = []
    row_number = [0]
    cell: list[str] = []
    in_text = [False]

    def flush_paragraphs() -> None:
        if block:
            first, last = block_start[0], state["paragraphs"]
            locator = f"paragraph {first}" if first == last else f"paragraphs {first}-{last}"
            _add(collector, locator, "\n".join(block), method)
            block.clear()

    def flush_rows() -> None:
        if rows:
            first, last = row_start[0], row_number[0]
            span = f"row {first}" if first == last else f"rows {first}-{last}"
            _add(collector, f"table {state['tables']} {span}", "\n".join(rows), method)
            rows.clear()

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(W, "tbl"):
            if state["depth"] == 0:
                flush_paragraphs()
                state["tables"] += 1
                row_number[0] = 0
            state["depth"] += 1
        elif tag == _qname(W, "tr") and state["depth"] == 1:
            row_number[0] += 1
            row_cells.clear()
        elif tag == _qname(W, "t"):
            in_text[0] = True
        elif tag == _qname(W, "tab"):
            run.append("\t")
        elif tag in (_qname(W, "br"), _qname(W, "cr")):
            run.append("\n")

    def end(tag: str) -> None:
        if tag == _qname(W, "t"):
            in_text[0] = False
        elif tag == _qname(W, "p"):
            paragraph = "".join(run)
            run.clear()
            if state["depth"] == 0:
                state["paragraphs"] += 1
                if not block:
                    block_start[0] = state["paragraphs"]
                block.append(paragraph)
                if sum(len(line) for line in block) >= target:
                    flush_paragraphs()
            else:
                cell.append(paragraph)
        elif tag == _qname(W, "tc") and state["depth"] == 1:
            row_cells.append(" ".join(part for part in cell if part))
            cell.clear()
        elif tag == _qname(W, "tr") and state["depth"] == 1:
            if not rows:
                row_start[0] = row_number[0]
            rows.append(" | ".join(row_cells))
            if sum(len(line) for line in rows) >= target:
                flush_rows()
        elif tag == _qname(W, "tbl"):
            state["depth"] -= 1
            if state["depth"] == 0:
                flush_rows()

    def text(data: str) -> None:
        if in_text[0]:
            run.append(data)

    parse(package.chunks(_main_part(package)), start, end, text)
    flush_paragraphs()
    flush_rows()
    return state["paragraphs"] + state["tables"]


def limits_target(collector: UnitCollector) -> int:
    return collector.limits.target_passage_chars


# --- xlsx ---------------------------------------------------------------------------


def _column(reference: str) -> tuple[str, int]:
    letters = "".join(char for char in reference if char.isalpha())
    digits = "".join(char for char in reference if char.isdigit())
    return letters, int(digits) if digits else 0


def _column_number(letters: str) -> int:
    number = 0
    for char in letters.upper():
        number = number * 26 + (ord(char) - 64)
    return number


def _column_letters(number: int) -> str:
    letters = ""
    while number > 0:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _quoted(sheet: str) -> str:
    return "'" + sheet.replace("'", "''") + "'"


def extract_xlsx(path: Path, limits: ExtractionLimits) -> ExtractionResult:
    return _run(path, limits, _xlsx)


def _shared_strings(package: _Package, part: str, collector: UnitCollector) -> list[str]:
    strings: list[str] = []
    current: list[str] = []
    depth = {"phonetic": 0, "text": 0}
    budget = [collector.limits.max_document_chars * 4]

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
                raise _RefusedError("archive_limits_exceeded")
        elif tag == _qname(S, "rPh"):
            depth["phonetic"] -= 1
        elif tag == _qname(S, "t"):
            depth["text"] -= 1

    def text(data: str) -> None:
        if depth["text"] and not depth["phonetic"]:
            current.append(data)

    parse(package.chunks(part), start, end, text)
    return strings


def _xlsx(package: _Package, collector: UnitCollector) -> int:
    workbook = _main_part(package)
    rels = _relationships(package, workbook)
    sheets: list[tuple[str, str]] = []

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(S, "sheet"):
            target = rels.get(attrs.get(_qname(R, "id"), ""))
            if target is not None:
                sheets.append((attrs.get("name", "Sheet"), target[1]))

    parse(package.chunks(workbook), start, lambda _tag: None, lambda _text: None)
    strings: list[str] = []
    for kind, target in rels.values():
        if kind.endswith("/sharedStrings") and package.has(target):
            strings = _shared_strings(package, target, collector)
    for name, part in sheets:
        if package.has(part):
            _sheet(package, part, name, strings, collector)
    return len(sheets)


def _sheet(
    package: _Package, part: str, name: str, strings: list[str], collector: UnitCollector
) -> None:
    method = EXTRACTORS["xlsx"].method
    target = limits_target(collector)
    cell: dict[str, str | None] = {}
    field: list[str] = []
    active = {"field": ""}
    lines: list[str] = []
    bounds: list[int] = []  # min column, max column, first row, last row

    def flush() -> None:
        if lines:
            first = f"{_column_letters(bounds[0])}{bounds[2]}"
            last = f"{_column_letters(bounds[1])}{bounds[3]}"
            _add(collector, f"{_quoted(name)}!{first}:{last}", "\n".join(lines), method)
            lines.clear()
            bounds.clear()

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(S, "c"):
            cell.clear()
            cell.update(
                ref=attrs.get("r", ""),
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
                cell["shared"] = attrs.get("si", "")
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
        elif tag == _qname(S, "c"):
            line = _cell_line(cell, strings)
            if line is not None:
                letters, row = _column(str(cell.get("ref") or ""))
                column = _column_number(letters) if letters else 0
                if bounds and row != bounds[3] and sum(len(x) for x in lines) >= target:
                    flush()
                if not bounds:
                    bounds.extend([column, column, row, row])
                else:
                    bounds[0] = min(bounds[0], column)
                    bounds[1] = max(bounds[1], column)
                    bounds[3] = max(bounds[3], row)
                lines.append(line)
            cell.clear()

    def text(data: str) -> None:
        if active["field"]:
            field.append(data)

    parse(package.chunks(part), start, end, text)
    flush()


def _cell_line(cell: dict[str, str | None], strings: list[str]) -> str | None:
    reference = cell.get("ref") or "?"
    kind = cell.get("type")
    raw = cell.get("value")
    formula = cell.get("formula")
    value: str | None
    if kind == "s" and raw is not None:
        try:
            value = strings[int(raw)]
        except (ValueError, IndexError):
            value = None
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


def extract_pptx(path: Path, limits: ExtractionLimits) -> ExtractionResult:
    return _run(path, limits, _pptx)


def _slide_text(package: _Package, part: str) -> str:
    paragraphs: list[str] = []
    run: list[str] = []
    in_text = [False]

    def start(tag: str, _attrs: dict[str, str]) -> None:
        if tag == _qname(A, "t"):
            in_text[0] = True
        elif tag == _qname(A, "br"):
            run.append("\n")

    def end(tag: str) -> None:
        if tag == _qname(A, "t"):
            in_text[0] = False
        elif tag == _qname(A, "p"):
            paragraphs.append("".join(run))
            run.clear()

    def text(data: str) -> None:
        if in_text[0]:
            run.append(data)

    parse(package.chunks(part), start, end, text)
    return "\n".join(paragraph for paragraph in paragraphs if paragraph.strip())


def _pptx(package: _Package, collector: UnitCollector) -> int:
    method = EXTRACTORS["pptx"].method
    presentation = _main_part(package)
    rels = _relationships(package, presentation)
    order: list[str] = []

    def start(tag: str, attrs: dict[str, str]) -> None:
        if tag == _qname(P, "sldId"):
            target = rels.get(attrs.get(_qname(R, "id"), ""))
            if target is not None:
                order.append(target[1])

    parse(package.chunks(presentation), start, lambda _tag: None, lambda _text: None)
    for number, slide in enumerate(order, start=1):
        if not package.has(slide):
            continue
        _add(collector, f"slide {number}", _slide_text(package, slide), method)
        for kind, target in _relationships(package, slide).values():
            if kind.endswith("/notesSlide") and package.has(target):
                _add(collector, f"slide {number} notes", _slide_text(package, target), method)
    return len(order)

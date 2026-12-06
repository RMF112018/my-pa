"""WP-SUS-1: the standup tracking list export, parsed into item rows.

Pure and standard-library only: no file is read, no clock is read and nothing
persists here. The input is the bytes of one CSV export of the standup tracking
list (the client exports it into the standup's meeting folder); the output is
the items it holds and a list of warnings that carry codes, row numbers and
column names only, never cell text.

**Tolerant by rule.** The parser never raises on content. A UTF-8 byte-order
mark is dropped; CRLF, LF and lone CR line ends are all read, and a quoted cell
may hold line breaks (kept, normalised to LF). Undecodable bytes are replaced
and warned once (`encoding_replaced`), and a NUL is dropped (`nul_removed`), so
a stored text never holds one. A column the parser does not know is warned
(`unknown_column`) and ignored; a known column that is absent is warned
(`missing_column`) and every item lacks that field. Without an `ItemKey` column
no row can be keyed, so every row is rejected. A row that cannot be kept (no
key, or a key `is_valid_item_key` refuses) is counted in `rows_rejected` with
its warning, and the parser goes on. An Excel delimiter hint line (`sep=,`)
before the header is read as the delimiter and skipped. Reading stops at the
row after `MAX_ROWS` (`too_many_rows`), so every count stays within the
storage bounds.

**Unusable exports.** A strict pre-pass flags an export that ends inside an
open quoted cell (a cut-off file) as `malformed_csv`; a cell past the `csv`
module's field limit stops the read with the same warning. An export that is
empty, malformed, has no `ItemKey` column or yields no item is not `usable`:
the ingest records no snapshot of it.

**Values.** The status vocabulary is the list's own: `Open`, `Blocked`,
`Closed`, `Pending completion review` (case and spacing ignored); any other
value is `other`, warned, and its label kept. Dates are `YYYY-MM-DD` (an ISO
timestamp's date is taken), `M/D/YYYY` or `M/D/YY`; anything else is no date
and a `bad_date` warning. `Modified` is an ISO timestamp (`Z` or an offset; a
naive one is read as UTC); anything else is `bad_timestamp`. Every text field
is stripped and bounded by `FIELD_LIMITS`; a longer value is cut and warned
(`field_truncated`). An empty cell is `None`.

**Duplicates.** Two rows with one `ItemKey` keep the last (the list's later
row) and warn `duplicate_item_key` at the earlier row.

`PARSER_VERSION` names these rules; a change to them is a new version.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final

__all__ = [
    "FIELD_LIMITS",
    "MAX_EXPORT_BYTES",
    "MAX_ITEM_KEY_CHARS",
    "MAX_ROWS",
    "PARSER_VERSION",
    "UNUSABLE_WARNINGS",
    "NewSnapshot",
    "ParseWarning",
    "ParsedStandupList",
    "SnapshotSummary",
    "StandupField",
    "StandupItem",
    "StandupStatus",
    "WarningCode",
    "is_standup_export_name",
    "is_valid_item_key",
    "list_name_of",
    "parse_standup_csv",
]

#: The rules' version, stored on every snapshot.
PARSER_VERSION: Final = "standup_csv_v1"
#: The largest export read, in bytes (the 150-item list measured 48 KB).
MAX_EXPORT_BYTES: Final = 4 * 1024 * 1024
#: The most data rows read from one export; the rest are rejected.
MAX_ROWS: Final = 5000
#: The longest item key.
MAX_ITEM_KEY_CHARS: Final = 64


class StandupStatus(StrEnum):
    """An item's status, normalised; `other` keeps its label in `status_label`."""

    OPEN = "open"
    BLOCKED = "blocked"
    CLOSED = "closed"
    PENDING_COMPLETION_REVIEW = "pending_completion_review"
    OTHER = "other"


class StandupField(StrEnum):
    """The fields of one item, in the export's column order."""

    ITEM_KEY = "item_key"
    TITLE = "title"
    TEAM_MEMBER = "team_member"
    PROJECT_LABEL = "project_label"
    STATUS = "status"
    DUE_DATE = "due_date"
    LATEST_UPDATE = "latest_update"
    BLOCKER = "blocker"
    RAISED_DATE = "raised_date"
    CLOSED_DATE = "closed_date"
    COMPLETION_REQUESTED_BY = "completion_requested_by"
    COMPLETION_REQUESTED_ON = "completion_requested_on"
    COMPLETION_APPROVED_BY = "completion_approved_by"
    SOURCE = "source"
    MODIFIED = "modified"


class WarningCode(StrEnum):
    """Why a warning was raised (closed; stored on the snapshot as distinct codes)."""

    EMPTY_FILE = "empty_file"
    ENCODING_REPLACED = "encoding_replaced"
    NUL_REMOVED = "nul_removed"
    MALFORMED_CSV = "malformed_csv"
    MISSING_COLUMN = "missing_column"
    UNKNOWN_COLUMN = "unknown_column"
    DUPLICATE_COLUMN = "duplicate_column"
    RAGGED_ROW = "ragged_row"
    MISSING_ITEM_KEY = "missing_item_key"
    BAD_ITEM_KEY = "bad_item_key"
    DUPLICATE_ITEM_KEY = "duplicate_item_key"
    UNKNOWN_STATUS = "unknown_status"
    BAD_DATE = "bad_date"
    BAD_TIMESTAMP = "bad_timestamp"
    FIELD_TRUNCATED = "field_truncated"
    TOO_MANY_ROWS = "too_many_rows"


#: The longest value of each text field, in characters.
FIELD_LIMITS: Final[Mapping[StandupField, int]] = MappingProxyType(
    {
        StandupField.TITLE: 500,
        StandupField.TEAM_MEMBER: 200,
        StandupField.PROJECT_LABEL: 200,
        StandupField.STATUS: 100,
        StandupField.LATEST_UPDATE: 8000,
        StandupField.BLOCKER: 4000,
        StandupField.COMPLETION_REQUESTED_BY: 200,
        StandupField.COMPLETION_APPROVED_BY: 200,
        StandupField.SOURCE: 2000,
    }
)

_DATE_FIELDS: Final = frozenset(
    {
        StandupField.DUE_DATE,
        StandupField.RAISED_DATE,
        StandupField.CLOSED_DATE,
        StandupField.COMPLETION_REQUESTED_ON,
    }
)

#: Header spellings, compared with every character but letters and digits removed
#: and case folded (`Blocker / Help Needed` -> `blockerhelpneeded`).
_HEADERS: Final[Mapping[str, StandupField]] = MappingProxyType(
    {
        "itemkey": StandupField.ITEM_KEY,
        "key": StandupField.ITEM_KEY,
        "title": StandupField.TITLE,
        "teammember": StandupField.TEAM_MEMBER,
        "owner": StandupField.TEAM_MEMBER,
        "project": StandupField.PROJECT_LABEL,
        "status": StandupField.STATUS,
        "duedate": StandupField.DUE_DATE,
        "due": StandupField.DUE_DATE,
        "latestupdate": StandupField.LATEST_UPDATE,
        "blockerhelpneeded": StandupField.BLOCKER,
        "blocker": StandupField.BLOCKER,
        "raiseddate": StandupField.RAISED_DATE,
        "raised": StandupField.RAISED_DATE,
        "closeddate": StandupField.CLOSED_DATE,
        "closed": StandupField.CLOSED_DATE,
        "completionrequestedby": StandupField.COMPLETION_REQUESTED_BY,
        "completionrequestedon": StandupField.COMPLETION_REQUESTED_ON,
        "completionapprovedby": StandupField.COMPLETION_APPROVED_BY,
        "source": StandupField.SOURCE,
        "modified": StandupField.MODIFIED,
    }
)

_STATUSES: Final[Mapping[str, StandupStatus]] = MappingProxyType(
    {
        "open": StandupStatus.OPEN,
        "blocked": StandupStatus.BLOCKED,
        "closed": StandupStatus.CLOSED,
        "pending completion review": StandupStatus.PENDING_COMPLETION_REVIEW,
    }
)

_NOT_ALNUM: Final = re.compile(r"[^0-9a-z]+")
_SPACES: Final = re.compile(r"\s+")
_ISO_DATE: Final = re.compile(r"\A(\d{4})-(\d{2})-(\d{2})(?:[T ].*)?\Z")
_US_DATE: Final = re.compile(r"\A(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\Z")
#: An export file name (the naming contract, ops/runbooks/standup-signals.md):
#: `<list>[-<YYYYMMDD>|-<YYYY-MM-DD>][ (n)].csv` whose name holds `standup` (or
#: `stand-up`, `stand_up`, `stand up`) before `tracking`, case ignored.
_EXPORT_NAME: Final = re.compile(r"\A[^/]*stand[-_ ]?up[^/]*tracking[^/]*\.csv\Z", re.IGNORECASE)
#: A trailing copy marker a download or a second export adds: ` (1)`, `(2)`.
_COPY_SUFFIX: Final = re.compile(r"\s*\(\d{1,3}\)\Z")
_DATED_STEM: Final = re.compile(r"\A(?P<list>.+?)[-_ ]?(?P<date>\d{8}|\d{4}-\d{2}-\d{2})\Z")
#: An Excel-style delimiter hint line (`sep=,`) before the header.
_SEP_HINT: Final = re.compile(r"\A[ \t]*sep=(?P<sep>[^\r\n])[ \t]*(?:\r\n|\r|\n|\Z)", re.IGNORECASE)
#: The warnings that make an export unusable as a snapshot (`ParsedStandupList.usable`).
UNUSABLE_WARNINGS: Final = frozenset({"empty_file", "malformed_csv"})
_LIST_NAME_CHARS: Final = re.compile(r"[^a-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class ParseWarning:
    """One warning: a code, the data row (1-based; `None` for the file) and a column."""

    code: WarningCode
    row_no: int | None = None
    column: str | None = None


@dataclass(frozen=True, slots=True)
class StandupItem:
    """One item row, as the list holds it at export time."""

    item_key: str
    row_no: int
    status: StandupStatus
    title: str | None = field(default=None, repr=False)
    team_member: str | None = field(default=None, repr=False)
    project_label: str | None = field(default=None, repr=False)
    status_label: str | None = field(default=None, repr=False)
    due_date: date | None = None
    latest_update: str | None = field(default=None, repr=False)
    blocker: str | None = field(default=None, repr=False)
    raised_date: date | None = None
    closed_date: date | None = None
    completion_requested_by: str | None = field(default=None, repr=False)
    completion_requested_on: date | None = None
    completion_approved_by: str | None = field(default=None, repr=False)
    source: str | None = field(default=None, repr=False)
    modified_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ParsedStandupList:
    """What one export holds: its items (by first appearance), warnings and counts."""

    items: tuple[StandupItem, ...]
    warnings: tuple[ParseWarning, ...]
    rows_read: int
    rows_rejected: int
    columns: tuple[StandupField, ...]

    @property
    def usable(self) -> bool:
        """Whether the export can be a snapshot: at least one item (so an `ItemKey`
        column, without which no row is kept), and neither an empty nor a malformed
        file (an export cut off inside a quoted cell is malformed)."""
        return bool(self.items) and not UNUSABLE_WARNINGS.intersection(self.warning_codes)

    @property
    def warning_codes(self) -> tuple[str, ...]:
        """The distinct warning codes, sorted."""
        return tuple(sorted({warning.code.value for warning in self.warnings}))


@dataclass(frozen=True, slots=True)
class NewSnapshot:
    """One export about to be written (WP-SUS-1 ingest): its identity, locator, dates and parse."""

    list_name: str
    sha256: str
    size_bytes: int
    workspace_id: str
    path: str
    meeting_id: str | None
    meeting_link: str | None
    as_of_date: date
    exported_at: datetime
    ingested_at: datetime
    parsed: ParsedStandupList = field(repr=False)


@dataclass(frozen=True, slots=True)
class SnapshotSummary:
    """One stored snapshot, without its items."""

    snapshot_id: str
    list_name: str
    sha256: str
    meeting_id: str | None
    as_of_date: date
    exported_at: datetime
    ingested_at: datetime
    row_count: int
    rows_rejected: int
    parse_warnings: int


def is_standup_export_name(name: str) -> bool:
    """True for a file name that is a standup tracking list export (`*standup*tracking*.csv`)."""
    return _EXPORT_NAME.match(name) is not None


def list_name_of(name: str) -> tuple[str, date | None]:
    """The list an export belongs to and the date in its name, if any.

    `tbr-standup-tracking-20261204.csv` and `tbr-standup-tracking-2026-12-04 (1).csv`
    -> (`tbr-standup-tracking`, 2026-12-04): a copy marker is dropped, so a copy is
    the same list (and the same bytes the same snapshot). The list name is lower
    case, at most 64 characters of `[a-z0-9._-]`.
    """
    stem = name[:-4] if name.lower().endswith(".csv") else name
    stem = _COPY_SUFFIX.sub("", stem)
    on: date | None = None
    match = _DATED_STEM.match(stem)
    if match is not None:
        try:
            on = datetime.strptime(match.group("date").replace("-", ""), "%Y%m%d").date()
        except ValueError:
            on = None
        else:
            stem = match.group("list")
    listed = _LIST_NAME_CHARS.sub("-", stem.lower()).strip("-._")[:64].rstrip("-._")
    return (listed or "standup-tracking"), on


def _decode(data: bytes, warnings: list[ParseWarning]) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-8-sig", errors="replace")
        warnings.append(ParseWarning(WarningCode.ENCODING_REPLACED))
    if "\x00" in text:
        text = text.replace("\x00", "")
        warnings.append(ParseWarning(WarningCode.NUL_REMOVED))
    return text


def _header_field(cell: str) -> StandupField | None:
    return _HEADERS.get(_NOT_ALNUM.sub("", cell.casefold()))


def _text(
    value: str,
    name: StandupField,
    row_no: int,
    warnings: list[ParseWarning],
) -> str | None:
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return None
    limit = FIELD_LIMITS[name]
    if len(cleaned) > limit:
        warnings.append(ParseWarning(WarningCode.FIELD_TRUNCATED, row_no, name.value))
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def _date(value: str, name: StandupField, row_no: int, warnings: list[ParseWarning]) -> date | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    parsed: date | None = None
    iso = _ISO_DATE.match(cleaned)
    us = _US_DATE.match(cleaned)
    try:
        if iso is not None:
            parsed = date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        elif us is not None:
            year = int(us.group(3))
            parsed = date(year + 2000 if year < 100 else year, int(us.group(1)), int(us.group(2)))
    except ValueError:
        parsed = None
    if parsed is None:
        warnings.append(ParseWarning(WarningCode.BAD_DATE, row_no, name.value))
    return parsed


def _timestamp(value: str, row_no: int, warnings: list[ParseWarning]) -> datetime | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        warnings.append(ParseWarning(WarningCode.BAD_TIMESTAMP, row_no, "modified"))
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _status(
    value: str, row_no: int, warnings: list[ParseWarning]
) -> tuple[StandupStatus, str | None]:
    label = _text(value, StandupField.STATUS, row_no, warnings)
    if label is None:
        warnings.append(ParseWarning(WarningCode.UNKNOWN_STATUS, row_no, "status"))
        return StandupStatus.OTHER, None
    known = _STATUSES.get(_SPACES.sub(" ", label).casefold())
    if known is None:
        warnings.append(ParseWarning(WarningCode.UNKNOWN_STATUS, row_no, "status"))
        return StandupStatus.OTHER, label
    return known, label


def is_valid_item_key(key: str) -> bool:
    """The storage rule for a key (`a_standup_item_key_is_a_bounded_line`), and stricter:
    1-64 characters, no surrounding whitespace, and no character of Unicode category
    C* (control, format, surrogate, private use, unassigned) or Zl/Zp (line and
    paragraph separators), a superset of the server's `[[:cntrl:]]` under UTF-8."""
    return (
        1 <= len(key) <= MAX_ITEM_KEY_CHARS
        and key == key.strip()
        and not any(
            unicodedata.category(char)[0] == "C" or unicodedata.category(char) in ("Zl", "Zp")
            for char in key
        )
    )


def _item_key(value: str, row_no: int, warnings: list[ParseWarning]) -> str | None:
    key = value.strip()
    if not key:
        warnings.append(ParseWarning(WarningCode.MISSING_ITEM_KEY, row_no, "item_key"))
        return None
    if not is_valid_item_key(key):
        warnings.append(ParseWarning(WarningCode.BAD_ITEM_KEY, row_no, "item_key"))
        return None
    return key


def _columns(
    header: list[str], warnings: list[ParseWarning]
) -> tuple[dict[StandupField, int], tuple[StandupField, ...]]:
    positions: dict[StandupField, int] = {}
    for index, cell in enumerate(header):
        name = _header_field(cell)
        if name is None:
            if cell.strip():
                warnings.append(ParseWarning(WarningCode.UNKNOWN_COLUMN, None, f"#{index + 1}"))
            continue
        if name in positions:
            warnings.append(ParseWarning(WarningCode.DUPLICATE_COLUMN, None, name.value))
            continue
        positions[name] = index
    for name in StandupField:
        if name not in positions:
            warnings.append(ParseWarning(WarningCode.MISSING_COLUMN, None, name.value))
    return positions, tuple(name for name in StandupField if name in positions)


def _row_item(
    cells: list[str],
    row_no: int,
    positions: Mapping[StandupField, int],
    warnings: list[ParseWarning],
) -> StandupItem | None:
    def cell(name: StandupField) -> str:
        index = positions.get(name)
        return cells[index] if index is not None and index < len(cells) else ""

    key = _item_key(cell(StandupField.ITEM_KEY), row_no, warnings)
    if key is None:
        return None
    status, label = (
        _status(cell(StandupField.STATUS), row_no, warnings)
        if StandupField.STATUS in positions
        else (StandupStatus.OTHER, None)
    )
    texts = {
        name: _text(cell(name), name, row_no, warnings)
        for name in FIELD_LIMITS
        if name is not StandupField.STATUS
    }
    dates = {name: _date(cell(name), name, row_no, warnings) for name in _DATE_FIELDS}
    return StandupItem(
        item_key=key,
        row_no=row_no,
        status=status,
        status_label=label,
        title=texts[StandupField.TITLE],
        team_member=texts[StandupField.TEAM_MEMBER],
        project_label=texts[StandupField.PROJECT_LABEL],
        due_date=dates[StandupField.DUE_DATE],
        latest_update=texts[StandupField.LATEST_UPDATE],
        blocker=texts[StandupField.BLOCKER],
        raised_date=dates[StandupField.RAISED_DATE],
        closed_date=dates[StandupField.CLOSED_DATE],
        completion_requested_by=texts[StandupField.COMPLETION_REQUESTED_BY],
        completion_requested_on=dates[StandupField.COMPLETION_REQUESTED_ON],
        completion_approved_by=texts[StandupField.COMPLETION_APPROVED_BY],
        source=texts[StandupField.SOURCE],
        modified_at=_timestamp(cell(StandupField.MODIFIED), row_no, warnings),
    )


def _ends_inside_a_quote(text: str, delimiter: str) -> bool:
    """A strict pre-pass: whether the text ends inside an open quoted cell (a cut-off
    export). Any other strict-mode complaint is left to the tolerant read."""
    try:
        for _cells in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True):
            pass
    except csv.Error as error:
        return "unexpected end of data" in str(error)
    return False


def parse_standup_csv(data: bytes) -> ParsedStandupList:
    """The items of one export; never raises on content (module docstring)."""
    warnings: list[ParseWarning] = []
    text = _decode(data, warnings)
    delimiter = ","
    hint = _SEP_HINT.match(text)
    if hint is not None:
        delimiter, text = hint.group("sep"), text[hint.end() :]
    if _ends_inside_a_quote(text, delimiter):
        warnings.append(ParseWarning(WarningCode.MALFORMED_CSV))
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header: list[str] | None = None
    positions: dict[StandupField, int] = {}
    columns: tuple[StandupField, ...] = ()
    kept: dict[str, StandupItem] = {}
    rows_read = 0
    rejected = 0
    try:
        for cells in reader:
            if header is None:
                if not any(cell.strip() for cell in cells):
                    continue
                header = cells
                positions, columns = _columns(header, warnings)
                continue
            if not any(cell.strip() for cell in cells):
                continue
            rows_read += 1
            row_no = rows_read
            if rows_read > MAX_ROWS:
                # Reading stops here: the rows after it are not counted.
                warnings.append(ParseWarning(WarningCode.TOO_MANY_ROWS, row_no))
                rejected += 1
                break
            if len(cells) != len(header):
                warnings.append(ParseWarning(WarningCode.RAGGED_ROW, row_no))
            item = (
                _row_item(cells, row_no, positions, warnings)
                if StandupField.ITEM_KEY in positions
                else None
            )
            if item is None:
                rejected += 1
                continue
            earlier = kept.pop(item.item_key, None)
            if earlier is not None:
                warnings.append(
                    ParseWarning(WarningCode.DUPLICATE_ITEM_KEY, earlier.row_no, "item_key")
                )
                rejected += 1
            kept[item.item_key] = item
    except csv.Error:
        warnings.append(ParseWarning(WarningCode.MALFORMED_CSV, rows_read + 1))
    if header is None:
        warnings.append(ParseWarning(WarningCode.EMPTY_FILE))
    items = tuple(sorted(kept.values(), key=lambda item: item.row_no))
    return ParsedStandupList(
        items=items,
        warnings=tuple(warnings),
        rows_read=rows_read,
        rows_rejected=rejected,
        columns=columns,
    )

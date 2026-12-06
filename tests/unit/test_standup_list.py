"""WP-SUS-1: the standup tracking list parser, its diff and the eval harness.

Every row here is synthetic. `REAL_SHAPE` reproduces the client's export as measured
on 2026-12-04 -- a UTF-8 byte-order mark, CRLF line ends, the fifteen columns in
their order, ISO dates, `Z` timestamps and quoted cells holding line breaks and
commas -- with invented content.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

from my_pa.domain.meeting.standup_diff import ChangeKind, diff_items
from my_pa.domain.meeting.standup_list import (
    FIELD_LIMITS,
    MAX_EXPORT_BYTES,
    MAX_ROWS,
    PARSER_VERSION,
    StandupField,
    StandupItem,
    StandupStatus,
    WarningCode,
    is_standup_export_name,
    is_valid_item_key,
    list_name_of,
    parse_standup_csv,
)
from my_pa.domain.search.semantic_sources import (
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)

ROOT: Final = Path(__file__).resolve().parents[2]

HEADER: Final = (
    "ItemKey,Title,Team Member,Project,Status,Due Date,Latest Update,"
    "Blocker / Help Needed,Raised Date,Closed Date,Completion Requested By,"
    "Completion Requested On,Completion Approved By,Source,Modified"
)


def _row(
    key: str,
    *,
    title: str = "Order the trailer",
    member: str = "Alex Example",
    project: str = "Synthetic Tower",
    status: str = "Open",
    due: str = "",
    update: str = "",
    blocker: str = "",
    raised: str = "2026-11-16",
    closed: str = "",
    modified: str = "2026-12-04T14:05:09Z",
) -> str:
    cells = [
        key,
        title,
        member,
        project,
        status,
        due,
        update,
        blocker,
        raised,
        closed,
        "",
        "",
        "",
        "Synthetic standup | mtg_synthetic | 01:00-02:00",
        modified,
    ]
    return ",".join(f'"{cell}"' if any(c in cell for c in ',"\n') else cell for cell in cells)


def _csv(*rows: str, header: str = HEADER, bom: bool = True, eol: str = "\r\n") -> bytes:
    text = eol.join((header, *rows)) + eol
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")


REAL_SHAPE: Final = _csv(
    _row("TBR-ST-0001", update="12/04: poured,\ncured; next pour Friday", status="Open"),
    _row("TBR-ST-0002", status="Blocked", blocker="Waiting on the permit, city review"),
    _row("TBR-ST-0003", status="Closed", closed="2026-12-01"),
    _row("OBS-1116-AE-01", status="Pending completion review", due="2026-12-11"),
)


def _codes(data: bytes) -> list[str]:
    return [warning.code.value for warning in parse_standup_csv(data).warnings]


# --- the parser ------------------------------------------------------------------------


def test_the_real_shape_reads_every_row_without_a_warning() -> None:
    parsed = parse_standup_csv(REAL_SHAPE)
    assert parsed.warnings == ()
    assert (parsed.rows_read, parsed.rows_rejected) == (4, 0)
    assert parsed.columns == tuple(StandupField)
    assert [item.item_key for item in parsed.items] == [
        "TBR-ST-0001",
        "TBR-ST-0002",
        "TBR-ST-0003",
        "OBS-1116-AE-01",
    ]
    first, blocked, closed, pending = parsed.items
    # A quoted cell keeps its comma and its line break (CRLF read as LF).
    assert first.latest_update == "12/04: poured,\ncured; next pour Friday"
    assert first.status is StandupStatus.OPEN and first.status_label == "Open"
    assert first.raised_date == date(2026, 11, 16) and first.due_date is None
    assert first.modified_at == datetime(2026, 12, 4, 14, 5, 9, tzinfo=UTC)
    assert blocked.status is StandupStatus.BLOCKED
    assert blocked.blocker == "Waiting on the permit, city review"
    assert closed.status is StandupStatus.CLOSED and closed.closed_date == date(2026, 12, 1)
    assert pending.status is StandupStatus.PENDING_COMPLETION_REVIEW
    assert pending.due_date == date(2026, 12, 11)
    assert first.completion_approved_by is None  # an empty cell is no value
    assert PARSER_VERSION == "standup_csv_v1"


@pytest.mark.parametrize("bom", [True, False])
@pytest.mark.parametrize("eol", ["\r\n", "\n", "\r"])
def test_line_ends_and_the_byte_order_mark_do_not_matter(bom: bool, eol: str) -> None:
    data = _csv(_row("K-1", update="line one\nline two"), _row("K-2"), bom=bom, eol=eol)
    parsed = parse_standup_csv(data)
    assert parsed.warnings == ()
    assert [item.item_key for item in parsed.items] == ["K-1", "K-2"]
    assert parsed.items[0].latest_update == "line one\nline two"


def test_an_unknown_column_is_ignored_and_a_missing_one_is_warned() -> None:
    header = "ItemKey,Title,Status,Colour"
    parsed = parse_standup_csv(_csv("K-1,Synthetic item,Open,red", header=header))
    assert [item.item_key for item in parsed.items] == ["K-1"]
    codes = [(w.code, w.column) for w in parsed.warnings]
    assert (WarningCode.UNKNOWN_COLUMN, "#4") in codes
    missing = {column for code, column in codes if code is WarningCode.MISSING_COLUMN}
    assert missing == {f.value for f in StandupField} - {"item_key", "title", "status"}
    assert parsed.items[0].latest_update is None


def test_headers_match_by_letters_and_digits_and_a_duplicate_column_is_warned() -> None:
    header = "item key,TITLE,status,Status"
    parsed = parse_standup_csv(_csv("K-1,Synthetic,closed,Open", header=header))
    assert parsed.items[0].status is StandupStatus.CLOSED
    assert (WarningCode.DUPLICATE_COLUMN, "status") in [(w.code, w.column) for w in parsed.warnings]


def test_without_an_item_key_column_every_row_is_rejected() -> None:
    parsed = parse_standup_csv(_csv("Synthetic,Open", header="Title,Status"))
    assert parsed.items == ()
    assert (parsed.rows_read, parsed.rows_rejected) == (1, 1)
    assert (WarningCode.MISSING_COLUMN, "item_key") in [(w.code, w.column) for w in parsed.warnings]


@pytest.mark.parametrize(
    ("label", "status"),
    [
        ("Open", StandupStatus.OPEN),
        ("  BLOCKED ", StandupStatus.BLOCKED),
        ("closed", StandupStatus.CLOSED),
        ("Pending  Completion   Review", StandupStatus.PENDING_COMPLETION_REVIEW),
    ],
)
def test_the_status_vocabulary_is_read_without_case_or_spacing(
    label: str, status: StandupStatus
) -> None:
    parsed = parse_standup_csv(_csv(_row("K-1", status=label)))
    assert parsed.items[0].status is status
    assert parsed.warnings == ()


@pytest.mark.parametrize("label", ["Deferred", ""])
def test_any_other_status_is_other_with_a_warning_and_its_label(label: str) -> None:
    parsed = parse_standup_csv(_csv(_row("K-1", status=label)))
    item = parsed.items[0]
    assert item.status is StandupStatus.OTHER
    assert item.status_label == (label or None)
    assert [(w.code, w.row_no) for w in parsed.warnings] == [(WarningCode.UNKNOWN_STATUS, 1)]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-04", date(2026, 12, 4)),
        ("2026-12-04T00:00:00Z", date(2026, 12, 4)),
        ("12/4/2026", date(2026, 12, 4)),
        ("12/04/26", date(2026, 12, 4)),
    ],
)
def test_dates_are_normalised(raw: str, expected: date) -> None:
    parsed = parse_standup_csv(_csv(_row("K-1", due=raw)))
    assert parsed.items[0].due_date == expected
    assert parsed.warnings == ()


@pytest.mark.parametrize("raw", ["2026-13-01", "tomorrow", "4 Dec", "2/30/2026"])
def test_a_bad_date_is_no_date_and_a_warning(raw: str) -> None:
    parsed = parse_standup_csv(_csv(_row("K-1", due=raw)))
    assert parsed.items[0].due_date is None
    assert [(w.code, w.column) for w in parsed.warnings] == [(WarningCode.BAD_DATE, "due_date")]


def test_timestamps_offset_naive_and_bad() -> None:
    parsed = parse_standup_csv(
        _csv(
            _row("K-1", modified="2026-12-04T09:00:00-05:00"),
            _row("K-2", modified="2026-12-04 14:00:00"),
            _row("K-3", modified="yesterday"),
        )
    )
    one, two, three = parsed.items
    assert one.modified_at == datetime(2026, 12, 4, 14, 0, tzinfo=UTC)
    assert two.modified_at == datetime(2026, 12, 4, 14, 0, tzinfo=UTC)
    assert three.modified_at is None
    assert [(w.code, w.row_no) for w in parsed.warnings] == [(WarningCode.BAD_TIMESTAMP, 3)]


def test_a_duplicate_item_key_keeps_the_last_row_and_warns_at_the_first() -> None:
    parsed = parse_standup_csv(
        _csv(_row("K-1", update="first"), _row("K-2"), _row("K-1", update="second"))
    )
    assert [(item.item_key, item.row_no) for item in parsed.items] == [("K-2", 2), ("K-1", 3)]
    assert parsed.items[1].latest_update == "second"
    assert parsed.rows_rejected == 1
    assert [(w.code, w.row_no) for w in parsed.warnings] == [(WarningCode.DUPLICATE_ITEM_KEY, 1)]


@pytest.mark.parametrize(
    ("key", "code"),
    [("", WarningCode.MISSING_ITEM_KEY), ("K" * 65, WarningCode.BAD_ITEM_KEY)],
)
def test_a_row_without_a_usable_key_is_rejected_and_counted(key: str, code: WarningCode) -> None:
    parsed = parse_standup_csv(_csv(_row(key), _row("K-2")))
    assert [item.item_key for item in parsed.items] == ["K-2"]
    assert (parsed.rows_read, parsed.rows_rejected) == (2, 1)
    assert [(w.code, w.row_no) for w in parsed.warnings] == [(code, 1)]


@pytest.mark.parametrize(
    "key",
    ["K\x851", "K\u200b1", "K\u20281", "K\u20291", "K\ue0001", "K\x7f1", "K\t1"],
)
def test_a_key_with_any_control_format_or_separator_character_is_rejected(key: str) -> None:
    """Review M1: C1 controls (U+0085), format, private use, Zl/Zp: never stored."""
    assert not is_valid_item_key(key)
    parsed = parse_standup_csv(_csv(_row(key), _row("K-2")))
    assert [item.item_key for item in parsed.items] == ["K-2"]
    assert parsed.warnings[0].code is WarningCode.BAD_ITEM_KEY


def test_a_key_with_a_line_break_is_rejected() -> None:
    parsed = parse_standup_csv(_csv(_row("K\n1"), _row("K-2")))
    assert [item.item_key for item in parsed.items] == ["K-2"]
    assert parsed.warnings[0].code is WarningCode.BAD_ITEM_KEY


def test_an_over_long_field_is_cut_to_its_bound_and_warned() -> None:
    limit = FIELD_LIMITS[StandupField.LATEST_UPDATE]
    parsed = parse_standup_csv(_csv(_row("K-1", update="x" * (limit + 10))))
    assert parsed.items[0].latest_update == "x" * limit
    assert [(w.code, w.column) for w in parsed.warnings] == [
        (WarningCode.FIELD_TRUNCATED, "latest_update")
    ]


def test_a_ragged_row_is_kept_and_warned() -> None:
    parsed = parse_standup_csv(_csv("K-1,Short row", _row("K-2") + ",extra"))
    assert [item.title for item in parsed.items] == ["Short row", "Order the trailer"]
    assert parsed.items[0].status is StandupStatus.OTHER  # its status cell is absent
    assert [(w.code, w.row_no) for w in parsed.warnings] == [
        (WarningCode.RAGGED_ROW, 1),
        (WarningCode.UNKNOWN_STATUS, 1),
        (WarningCode.RAGGED_ROW, 2),
    ]


def test_blank_rows_are_skipped_silently() -> None:
    parsed = parse_standup_csv(_csv("", _row("K-1"), ",,,", _row("K-2")))
    assert [item.row_no for item in parsed.items] == [1, 2]
    assert parsed.warnings == ()


def test_undecodable_bytes_and_a_nul_are_replaced_and_warned() -> None:
    data = _csv(_row("K-1", title="Café")).replace("Café".encode(), b"Caf\xe9\x00")
    parsed = parse_standup_csv(data)
    assert parsed.items[0].title == "Caf�"
    assert set(_codes(data)) == {"encoding_replaced", "nul_removed"}


def test_an_empty_file_is_one_warning_and_no_item() -> None:
    for data in (b"", b"\xef\xbb\xbf", b"\r\n\r\n"):
        parsed = parse_standup_csv(data)
        assert parsed.items == ()
        assert [w.code for w in parsed.warnings] == [WarningCode.EMPTY_FILE]


def test_rows_past_the_bound_are_rejected_with_one_warning() -> None:
    rows = [f"K-{n},Item,Open" for n in range(MAX_ROWS + 3)]
    parsed = parse_standup_csv(_csv(*rows, header="ItemKey,Title,Status"))
    assert len(parsed.items) == MAX_ROWS
    # Reading stops at the first row past the bound; the rest are not counted.
    assert (parsed.rows_read, parsed.rows_rejected) == (MAX_ROWS + 1, 1)
    assert [w.code for w in parsed.warnings].count(WarningCode.TOO_MANY_ROWS) == 1
    assert parsed.usable


def test_four_mebibytes_of_short_rows_stay_within_the_storage_bounds() -> None:
    """Review M1: every count fits the snapshot CHECKs whatever the file holds."""
    data = _csv("K-1,Item,Open", header="ItemKey,Title,Status") + b",x\r\n" * (
        MAX_EXPORT_BYTES // 4
    )
    parsed = parse_standup_csv(data)
    assert parsed.rows_read <= MAX_ROWS + 1
    assert parsed.rows_rejected <= MAX_ROWS + 1 <= 100_000
    assert len(parsed.warnings) <= 1_000_000


def test_a_cell_past_the_csv_field_limit_stops_the_read_without_raising() -> None:
    huge = '"' + "x" * 200_000 + '"'
    parsed = parse_standup_csv(_csv(_row("K-1"), f"K-2,{huge},Open"))
    assert [item.item_key for item in parsed.items] == ["K-1"]
    assert WarningCode.MALFORMED_CSV in [w.code for w in parsed.warnings]


def test_a_delimiter_hint_line_is_read_and_skipped() -> None:
    parsed = parse_standup_csv(b"\xef\xbb\xbfsep=,\r\n" + _csv(_row("K-1"), bom=False))
    assert [item.item_key for item in parsed.items] == ["K-1"]
    assert parsed.warnings == () and parsed.usable
    semi = parse_standup_csv(b"sep=;\nItemKey;Title;Status\nK-1;A, with comma;Open\n")
    assert semi.items[0].title == "A, with comma"


def test_an_export_cut_off_inside_a_quoted_cell_is_malformed_and_unusable() -> None:
    data = _csv(_row("K-1"))[:-2] + b',"an update that never ends'
    parsed = parse_standup_csv(data)
    assert WarningCode.MALFORMED_CSV in [w.code for w in parsed.warnings]
    assert not parsed.usable


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"Title,Status\r\nSynthetic,Open\r\n",
        b"ItemKey,Title,Status\r\n,No key,Open\r\n",
        b"ItemKey,Title\r\nK-1," + b'"' + b"x" * 140_000 + b'"\r\n',
    ],
    ids=["empty", "no_item_key_column", "no_item", "cell_past_the_csv_limit"],
)
def test_an_unusable_export_says_so(data: bytes) -> None:
    assert not parse_standup_csv(data).usable


def test_the_real_shape_is_usable() -> None:
    assert parse_standup_csv(REAL_SHAPE).usable


def test_warnings_carry_no_cell_text() -> None:
    parsed = parse_standup_csv(_csv(_row("K-1", status="Secret status", due="secret date")))
    for warning in parsed.warnings:
        assert "ecret" not in repr(warning)
    assert parsed.warning_codes == ("bad_date", "unknown_status")


# --- file names ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("tbr-standup-tracking-20261204.csv", True),
        ("Standup_Tracking.CSV", True),
        ("my standup item tracking export.csv", True),
        ("tbr-standup-tracking-20261204.xlsx", False),
        ("tracking-standup.csv", False),
        ("standup.csv", False),
        ("TBR Stand-Up Tracking 2026-12-04 (1).csv", True),
        ("stand_up tracking.csv", True),
        ("transcript.md", False),
    ],
)
def test_an_export_is_a_standup_tracking_csv(name: str, ok: bool) -> None:
    assert is_standup_export_name(name) is ok


def test_the_list_name_and_date_come_from_the_file_name() -> None:
    assert list_name_of("tbr-standup-tracking-20261204.csv") == (
        "tbr-standup-tracking",
        date(2026, 12, 4),
    )
    assert list_name_of("TBR Standup Tracking.csv") == ("tbr-standup-tracking", None)
    assert list_name_of("standup-tracking-20261399.csv") == ("standup-tracking-20261399", None)
    # A copy marker is dropped and an ISO date is read: copies are the same list.
    assert list_name_of("tbr-standup-tracking-20261204 (1).csv") == (
        "tbr-standup-tracking",
        date(2026, 12, 4),
    )
    assert list_name_of("tbr-standup-tracking-2026-12-04(2).csv") == (
        "tbr-standup-tracking",
        date(2026, 12, 4),
    )


# --- the diff -------------------------------------------------------------------------------

EARLIER: Final = _csv(
    _row("K-1", update="11/16: started"),
    _row("K-2", status="Open"),
    _row("K-3", status="Blocked", blocker="Waiting on the engineer"),
    _row("K-4", project="TBD"),
    _row("K-5"),
    _row("K-6", status="Closed"),
    _row("K-7", update="same   text"),
)
LATER: Final = _csv(
    _row("K-1", update="12/04: half done"),
    _row("K-2", status="Closed", closed="2026-12-03"),
    _row("K-3", status="Open", blocker=""),
    _row("K-4", project="Synthetic Tower"),
    _row("K-6", status="Open"),
    _row("K-7", update="same text"),
    _row("K-8"),
)


def test_the_diff_of_two_snapshots_is_item_keyed() -> None:
    diff = diff_items(parse_standup_csv(EARLIER).items, parse_standup_csv(LATER).items)
    by_key = {change.item_key: change.kinds for change in diff.changes}
    assert by_key == {
        "K-1": {ChangeKind.UPDATE_CHANGED},
        "K-2": {ChangeKind.CLOSED},
        "K-3": {ChangeKind.STATUS_CHANGED, ChangeKind.BLOCKER_CHANGED},
        "K-4": {ChangeKind.PROJECT_CHANGED},
        "K-5": {ChangeKind.REMOVED},
        "K-6": {ChangeKind.REOPENED},
        "K-8": {ChangeKind.ADDED},
    }
    # Whitespace alone is no change.
    assert diff.unchanged == 1
    assert diff.counts["closed"] == 1 and diff.counts["unchanged"] == 1
    assert diff.keys_of(ChangeKind.ADDED) == ("K-8",)
    statuses = {c.item_key: (c.status_before, c.status_after) for c in diff.changes}
    assert statuses["K-2"] == (StandupStatus.OPEN, StandupStatus.CLOSED)
    assert statuses["K-8"] == (None, StandupStatus.OPEN)
    assert statuses["K-5"] == (StandupStatus.OPEN, None)


def test_other_fields_and_other_status_labels_are_diffed() -> None:
    base = StandupItem(item_key="K", row_no=1, status=StandupStatus.OTHER, status_label="Hold")
    moved = StandupItem(
        item_key="K",
        row_no=4,
        status=StandupStatus.OTHER,
        status_label="Parked",
        title="New title",
        team_member="Someone",
        due_date=date(2026, 12, 9),
    )
    (change,) = diff_items([base], [moved]).changes
    assert change.kinds == {
        ChangeKind.STATUS_CHANGED,
        ChangeKind.TITLE_CHANGED,
        ChangeKind.MEMBER_CHANGED,
        ChangeKind.DUE_CHANGED,
    }
    assert diff_items([base], [base]).changes == ()


# --- the index text -------------------------------------------------------------------------


def test_a_standup_item_is_indexed_as_title_update_and_blocker() -> None:
    document = SourceDocument(
        kind=SemanticSourceKind.STANDUP_ITEM,
        source_id="tbr-standup-tracking:K-1",
        source_version="v",
        title="Order the trailer",
        body="12/04: ordered\n\nBlocker / help needed: none",
        derived=False,
    )
    (chunk,) = document_chunks(document)
    assert chunk.text == "Order the trailer\n\n12/04: ordered\n\nBlocker / help needed: none"


# --- the eval harness -------------------------------------------------------------------------


def _harness() -> ModuleType:
    path = ROOT / "scripts" / "standup_snapshot_diff.py"
    spec = importlib.util.spec_from_file_location("standup_snapshot_diff", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("standup_snapshot_diff", module)
    spec.loader.exec_module(module)
    return module


def test_the_harness_prints_counts_and_keys_only_on_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = _harness()
    earlier, later = tmp_path / "a.csv", tmp_path / "b.csv"
    earlier.write_bytes(EARLIER)
    later.write_bytes(LATER)
    assert harness.main([str(earlier), str(later)]) == 0
    out = capsys.readouterr().out
    assert '"closed": 1' in out and "K-2" not in out and "12/04" not in out
    assert harness.main([str(earlier), str(later), "--keys"]) == 0
    out = capsys.readouterr().out
    assert '"added": [\n      "K-8"\n    ]' in out and "half done" not in out
    document = harness.report(EARLIER, LATER)
    assert document["later"]["statuses"] == {"closed": 1, "open": 6}
    assert harness.main([str(tmp_path / "missing.csv"), str(later)]) == 2


def test_a_change_of_case_alone_is_a_change_of_text() -> None:
    """Review N3: case is kept (only whitespace runs collapse)."""
    before = StandupItem(item_key="K", row_no=1, status=StandupStatus.OPEN, latest_update="asked")
    after = StandupItem(item_key="K", row_no=1, status=StandupStatus.OPEN, latest_update="ASKED")
    (change,) = diff_items([before], [after]).changes
    assert change.kinds == {ChangeKind.UPDATE_CHANGED}


def test_closed_back_to_pending_completion_review_is_reopened() -> None:
    """Review N4: a closure sent back for review leaves `closed`."""
    before = StandupItem(item_key="K", row_no=1, status=StandupStatus.CLOSED)
    after = StandupItem(item_key="K", row_no=1, status=StandupStatus.PENDING_COMPLETION_REVIEW)
    (change,) = diff_items([before], [after]).changes
    assert change.kinds == {ChangeKind.REOPENED}

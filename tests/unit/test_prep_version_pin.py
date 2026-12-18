"""Exact prep pin checks at the MeetingRepository boundary."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock, call

import pytest

from my_pa.application.prep_version_pin import PrepVersionMetadata, verify_prep_version_pin
from my_pa.contracts.ports import MeetingPrepVersionRecord, MeetingRepository
from my_pa.domain.meeting.model import note_content_sha256

OWNER = "prn_aaaaaaaa"
MEETING = "mtg_aaaaaaaa"
FIRST_BODY = "Synthetic agenda: café.\n"
SECOND_BODY = "Synthetic revised agenda.\n"


def _record(
    version_id: str, number: int, body: str, predecessor: str | None, *, current: bool
) -> MeetingPrepVersionRecord:
    return MeetingPrepVersionRecord(
        prep_version_id=version_id,
        meeting_id=MEETING,
        version_number=number,
        supersedes_prep_version_id=predecessor,
        content_sha256=note_content_sha256(body),
        body=body,
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        is_current=current,
    )


FIRST = _record("mprep_aaaaaaaa", 1, FIRST_BODY, None, current=False)
SECOND = _record("mprep_bbbbbbbb", 2, SECOND_BODY, FIRST.prep_version_id, current=True)


@pytest.fixture
def meetings() -> Mock:
    result = Mock(spec_set=MeetingRepository)
    result.read_prep_version.side_effect = lambda _owner, _meeting, n: {1: FIRST, 2: SECOND}.get(n)
    return result


def _pin(
    meetings: MeetingRepository, row: MeetingPrepVersionRecord = SECOND
) -> PrepVersionMetadata | None:
    return verify_prep_version_pin(
        meetings,
        principal_id=OWNER,
        meeting_id=row.meeting_id,
        prep_version_id=row.prep_version_id,
        version_number=row.version_number,
        expected_sha256=row.content_sha256,
    )


@pytest.mark.parametrize("row", [FIRST, SECOND])
def test_current_and_superseded_pins_return_metadata(
    meetings: Mock, row: MeetingPrepVersionRecord
) -> None:
    assert _pin(meetings, row) == PrepVersionMetadata(
        meeting_id=MEETING,
        prep_version_id=row.prep_version_id,
        version_number=row.version_number,
        content_sha256=row.content_sha256,
        supersedes_prep_version_id=row.supersedes_prep_version_id,
        is_current=row.is_current,
    )
    expected = [call(OWNER, MEETING, row.version_number)]
    if row.version_number == 2:
        expected.append(call(OWNER, MEETING, 1))
    assert meetings.read_prep_version.call_args_list == expected
    meetings.read_prep_head.assert_not_called()


@pytest.mark.parametrize("number", [False, True, 0, -1])
def test_invalid_ordinal_stops_before_read(meetings: Mock, number: int) -> None:
    assert _pin(meetings, replace(SECOND, version_number=number)) is None
    meetings.read_prep_version.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"meeting_id": "mtg_bbbbbbbb"},
        {"prep_version_id": "mprep_cccccccc"},
        {"version_number": 1},
        {"content_sha256": FIRST.content_sha256},
        {"body": FIRST_BODY},
        {"supersedes_prep_version_id": None},
        {"supersedes_prep_version_id": SECOND.prep_version_id},
    ],
)
def test_invalid_stored_revision_stops_before_predecessor(
    meetings: Mock, change: dict[str, object]
) -> None:
    meetings.read_prep_version.side_effect = None
    meetings.read_prep_version.return_value = replace(SECOND, **change)
    assert _pin(meetings) is None
    meetings.read_prep_version.assert_called_once_with(OWNER, MEETING, 2)


@pytest.mark.parametrize(
    "predecessor",
    [
        None,
        replace(FIRST, meeting_id="mtg_bbbbbbbb"),
        replace(FIRST, prep_version_id="mprep_cccccccc"),
        replace(FIRST, version_number=2),
        replace(FIRST, is_current=True),
    ],
)
def test_unsubstantiated_predecessor_withholds_the_pin(
    meetings: Mock, predecessor: MeetingPrepVersionRecord | None
) -> None:
    meetings.read_prep_version.side_effect = [SECOND, predecessor]
    assert _pin(meetings) is None
    assert meetings.read_prep_version.call_args_list == [
        call(OWNER, MEETING, 2),
        call(OWNER, MEETING, 1),
    ]


def test_first_revision_cannot_claim_a_predecessor(meetings: Mock) -> None:
    meetings.read_prep_version.side_effect = [replace(FIRST, supersedes_prep_version_id="other")]
    assert _pin(meetings, FIRST) is None
    meetings.read_prep_version.assert_called_once_with(OWNER, MEETING, 1)


def test_store_failure_propagates(meetings: Mock) -> None:
    meetings.read_prep_version.side_effect = RuntimeError("repository unavailable")
    with pytest.raises(RuntimeError, match="repository unavailable"):
        _pin(meetings)

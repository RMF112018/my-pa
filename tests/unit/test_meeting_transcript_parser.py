"""PREPLOOP WP1: the transcript parser, the request values, `record_state` and paging.

Synthetic fixtures only: every transcript here is invented text.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from my_pa.domain.meeting.transcript import (
    DEFAULT_TRANSCRIPT_LIMIT,
    MAX_RECORD_MEETINGS,
    MAX_TRANSCRIPT_BYTES,
    MAX_TRANSCRIPT_CHARACTERS,
    MAX_TRANSCRIPT_LIMIT,
    MeetingRecordError,
    MeetingRecordField,
    MeetingRecordState,
    RecordReadRequest,
    TranscriptAttachRequest,
    TranscriptFormat,
    TranscriptFormatError,
    TranscriptRecording,
    TranscriptTooLargeError,
    Utterance,
    check_declared_format,
    parse_transcript,
    record_state,
    transcript_slice,
)

MEETING = "mtg_" + "A" * 16
OTHER = "mtg_" + "B" * 16
DIGEST = "0" * 64

V1 = """---
format: timestamped_md_v1
title: Synthetic sync
---
[00:00:05] Alex: Opening item.
[00:01:10] Sam: Second item.
[01:02:03] Alex: Closing.
"""

HEADED = """# Synthetic weekly

### Transcript

[00:05] Alex: Opening.

[75:30] Sam: Long meeting.
"""

BARE = "[00:00:01] Speaker 1: one\n[00:00:09] Speaker 2: two\n"


# ------------------------------------------------------------------ formats


def test_timestamped_md_v1_is_detected_and_read() -> None:
    parsed = parse_transcript(V1)
    assert parsed.format is TranscriptFormat.TIMESTAMPED_MD_V1
    assert parsed.utterances == (
        Utterance(5, "Alex", "Opening item."),
        Utterance(70, "Sam", "Second item."),
        Utterance(3723, "Alex", "Closing."),
    )
    assert parsed.utterance_count == 3
    assert parsed.last_offset_seconds == 3723


def test_legacy_headed_is_detected_and_minutes_may_exceed_59() -> None:
    parsed = parse_transcript(HEADED)
    assert parsed.format is TranscriptFormat.LEGACY_HEADED
    assert parsed.utterances == (
        Utterance(5, "Alex", "Opening."),
        Utterance(75 * 60 + 30, "Sam", "Long meeting."),
    )


def test_legacy_headed_accepts_hour_stamps_and_ignores_preamble() -> None:
    text = "# Title\nRecorded somewhere.\n### Transcript\n[01:00:00] A: x\n"
    parsed = parse_transcript(text)
    assert parsed.format is TranscriptFormat.LEGACY_HEADED
    assert parsed.utterances == (Utterance(3600, "A", "x"),)


def test_legacy_bare_is_detected() -> None:
    parsed = parse_transcript(BARE)
    assert parsed.format is TranscriptFormat.LEGACY_BARE
    assert parsed.utterances == (
        Utterance(1, "Speaker 1", "one"),
        Utterance(9, "Speaker 2", "two"),
    )


# --------------------------------------------------------------- edge cases


def test_crlf_and_lone_cr_are_line_feeds() -> None:
    assert parse_transcript(BARE.replace("\n", "\r\n")) == parse_transcript(BARE)
    assert parse_transcript(BARE.replace("\n", "\r")) == parse_transcript(BARE)


def test_a_leading_bom_is_dropped() -> None:
    assert parse_transcript("﻿" + V1) == parse_transcript(V1)


def test_trailing_blank_lines_are_ignored() -> None:
    assert parse_transcript(BARE + "\n\n   \n") == parse_transcript(BARE)


def test_a_missing_speaker_is_an_utterance_without_one() -> None:
    parsed = parse_transcript("[00:00:03] no speaker here\n")
    assert parsed.utterances == (Utterance(3, None, "no speaker here"),)


def test_a_continuation_line_joins_the_previous_utterance() -> None:
    parsed = parse_transcript("[00:00:01] A: first\nstill first\n[00:00:02] B: second\n")
    assert parsed.utterances == (
        Utterance(1, "A", "first\nstill first"),
        Utterance(2, "B", "second"),
    )


def test_last_offset_is_the_largest_offset() -> None:
    parsed = parse_transcript("[00:00:50] A: late\n[00:00:10] B: early\n")
    assert parsed.last_offset_seconds == 50


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n\n",
        "﻿",
        "plain prose, no stamps\n",
        "---\nformat: timestamped_md_v1\n[00:00:01] A: unterminated front matter\n",
        "---\nformat: something_else\n---\n[00:00:01] A: x\n",
        "---\ntitle: no format\n---\n[00:00:01] A: x\n",
        "---\nformat: timestamped_md_v1\n---\n[00:01] A: v1 needs hours\n",
        "---\nformat: timestamped_md_v1\n---\npreamble\n[00:00:01] A: x\n",
        "# heading only\n\nno stamps at all\n",
        "[00:60] A: seconds out of range\n",
        "[00:61:00] A: minutes out of range\n",
    ],
)
def test_garbage_is_a_transcript_format_error(text: str) -> None:
    with pytest.raises(TranscriptFormatError) as caught:
        parse_transcript(text)
    assert caught.value.field is MeetingRecordField.TRANSCRIPT_FORMAT


def test_a_declared_format_must_be_the_detected_one() -> None:
    parsed = parse_transcript(BARE)
    check_declared_format(TranscriptFormat.LEGACY_BARE, parsed)
    with pytest.raises(TranscriptFormatError):
        check_declared_format(TranscriptFormat.TIMESTAMPED_MD_V1, parsed)


# --------------------------------------------------------------------- caps


def test_the_caps_are_consistent() -> None:
    assert MAX_TRANSCRIPT_CHARACTERS >= 2_000_000
    assert MAX_TRANSCRIPT_BYTES == 4 * MAX_TRANSCRIPT_CHARACTERS
    assert DEFAULT_TRANSCRIPT_LIMIT <= MAX_TRANSCRIPT_LIMIT <= MAX_TRANSCRIPT_CHARACTERS
    assert MAX_RECORD_MEETINGS == 10


def _attach(**overrides: object) -> TranscriptAttachRequest:
    arguments: dict[str, object] = {
        "meeting_id": MEETING,
        "workspace_path": "20261203-Synthetic/transcript.md",
        "sha256": DIGEST,
        "size_bytes": 10,
        "format": "timestamped_md_v1",
    }
    arguments.update(overrides)
    return TranscriptAttachRequest.build(**arguments)  # type: ignore[arg-type]


def test_an_attach_over_the_byte_cap_is_too_large() -> None:
    _attach(size_bytes=MAX_TRANSCRIPT_BYTES)
    with pytest.raises(TranscriptTooLargeError) as caught:
        _attach(size_bytes=MAX_TRANSCRIPT_BYTES + 1)
    assert caught.value.field is MeetingRecordField.TOO_LARGE


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"meeting_id": "prj_" + "A" * 16}, MeetingRecordField.MEETING_ID),
        ({"workspace_path": ""}, MeetingRecordField.WORKSPACE_PATH),
        ({"workspace_path": "x" * 1025}, MeetingRecordField.WORKSPACE_PATH),
        ({"sha256": "A" * 64}, MeetingRecordField.SHA256),
        ({"size_bytes": 0}, MeetingRecordField.SIZE_BYTES),
        ({"size_bytes": True}, MeetingRecordField.SIZE_BYTES),
        ({"format": "docx"}, MeetingRecordField.TRANSCRIPT_FORMAT),
        ({"recording": {"source": "Plaud"}}, MeetingRecordField.RECORDING),
        ({"recording": {"source": "plaud", "extra": 1}}, MeetingRecordField.RECORDING),
        (
            {"recording": {"source": "plaud", "started_at": "2026-12-03T10:00:00"}},
            MeetingRecordField.RECORDING,
        ),
        ({"recording": {"source": "plaud", "duration_ms": -1}}, MeetingRecordField.RECORDING),
        ({"recording": {"source": "plaud", "language": "english!"}}, MeetingRecordField.RECORDING),
    ],
)
def test_attach_arguments_are_refused_by_field(
    overrides: dict[str, object], field: MeetingRecordField
) -> None:
    with pytest.raises(MeetingRecordError) as caught:
        _attach(**overrides)
    assert caught.value.field is field


def test_a_full_recording_is_normalized() -> None:
    request = _attach(
        recording={
            "source": "plaud",
            "source_recording_id": "rec-123",
            "source_version": 2,
            "started_at": "2026-12-03T10:00:00-05:00",
            "duration_ms": 3_600_000,
            "language": "en-US",
        }
    )
    assert request.recording == TranscriptRecording(
        source="plaud",
        source_recording_id="rec-123",
        source_version=2,
        started_at=datetime(2026, 12, 3, 15, 0, tzinfo=UTC),
        duration_ms=3_600_000,
        language="en-US",
    )
    assert request.format is TranscriptFormat.TIMESTAMPED_MD_V1


# --------------------------------------------------------------- record read


def test_record_state_covers_the_four_cases() -> None:
    assert record_state(has_notes=True, has_transcript=True) is MeetingRecordState.READY
    assert record_state(has_notes=True, has_transcript=False) is MeetingRecordState.NOTES_ONLY
    assert record_state(has_notes=False, has_transcript=True) is MeetingRecordState.TRANSCRIPT_ONLY
    assert record_state(has_notes=False, has_transcript=False) is MeetingRecordState.EMPTY


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({"meeting_ids": []}, MeetingRecordField.MEETING_IDS_COUNT),
        ({"meeting_ids": [MEETING] * 11}, MeetingRecordField.MEETING_IDS_COUNT),
        ({"meeting_ids": [MEETING, MEETING]}, MeetingRecordField.MEETING_IDS_DUPLICATE),
        ({"meeting_ids": ["bad"]}, MeetingRecordField.MEETING_IDS_FORMAT),
        ({"meeting_ids": MEETING}, MeetingRecordField.MEETING_IDS),
        ({"meeting_ids": [MEETING], "transcript_offset": -1}, MeetingRecordField.TRANSCRIPT_OFFSET),
        ({"meeting_ids": [MEETING], "transcript_limit": 0}, MeetingRecordField.TRANSCRIPT_LIMIT),
        (
            {"meeting_ids": [MEETING], "transcript_limit": MAX_TRANSCRIPT_LIMIT + 1},
            MeetingRecordField.TRANSCRIPT_LIMIT,
        ),
    ],
)
def test_record_read_arguments_are_refused_by_field(
    arguments: dict[str, object], field: MeetingRecordField
) -> None:
    with pytest.raises(MeetingRecordError) as caught:
        RecordReadRequest.build(**arguments)  # type: ignore[arg-type]
    assert caught.value.field is field


def test_record_read_defaults() -> None:
    request = RecordReadRequest.build(meeting_ids=[MEETING, OTHER])
    assert request.meeting_ids == (MEETING, OTHER)
    assert request.transcript_offset == 0
    assert request.transcript_limit == DEFAULT_TRANSCRIPT_LIMIT


@pytest.mark.parametrize(
    ("length", "offset", "limit", "expected"),
    [
        (100, 0, 40, (0, 40, 40)),
        (100, 40, 40, (40, 80, 80)),
        (100, 80, 40, (80, 100, None)),
        (100, 0, 100, (0, 100, None)),
        (100, 100, 10, (100, 100, None)),
        (100, 500, 10, (100, 100, None)),
        (0, 0, 10, (0, 0, None)),
    ],
)
def test_paging(
    length: int, offset: int, limit: int, expected: tuple[int, int, int | None]
) -> None:
    assert transcript_slice(length, offset, limit) == expected

"""WP-LMR-1: what the vector index reads from each source, and how text becomes chunks.

Pure: the cleaning of mail, the derived-subject rule, paragraph and heading
chunking, and the closed vocabulary against the registry the persistence module
holds. Every text here is synthetic.
"""

from __future__ import annotations

import math
import struct
from datetime import UTC, datetime
from itertools import pairwise

import pytest

from my_pa.domain.search.semantic_sources import (
    CHUNKING_VERSION,
    INDEXED_KINDS,
    MAX_CHUNK_CHARS,
    OWN_STEP_KINDS,
    SemanticSourceKind,
    SourceDocument,
    chunk_markdown,
    chunk_paragraphs,
    chunk_transcript,
    clean_mail_text,
    document_chunks,
    is_calendar_mail,
    is_derived_mail,
    strip_url_defense_banners,
)
from my_pa.infrastructure.persistence.embedding_chunks import (
    INDEXED_BY_REGISTRY,
    pack_vector,
    unpack_vector,
)

BANNER = (
    "ZjQcmQRYFpfptBannerStart\nThis Message Is From an External Sender\n"
    "Report Suspicious\nZjQcmQRYFpfptBannerEnd\n"
)


def _doc(kind: SemanticSourceKind, body: str, title: str | None = None) -> SourceDocument:
    return SourceDocument(
        kind=kind,
        source_id="src_synthetic0001",
        source_version="v1",
        title=title,
        body=body,
        derived=False,
        item_time=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_the_vocabulary_is_the_design_set_and_the_registry_reads_what_the_domain_indexes() -> None:
    # The design's fourteen, WP-SUS-1's `standup_item` and WP-PDI-4's
    # `project_document_passage` (indexed by its own step).
    assert len(SemanticSourceKind) == 16
    assert {SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE} == OWN_STEP_KINDS
    assert set(INDEXED_KINDS) == INDEXED_BY_REGISTRY
    # Waiting for a content reader (their bytes live outside the database).
    assert set(SemanticSourceKind) - set(INDEXED_KINDS) == {
        SemanticSourceKind.MANAGED_DOCUMENT,
        SemanticSourceKind.FILE,
    }
    assert CHUNKING_VERSION == "chunks_v1"


def test_a_url_defense_banner_is_removed_closed_or_cut_off() -> None:
    assert strip_url_defense_banners(f"Hello\n{BANNER}Body text") == "Hello\nBody text"
    cut = strip_url_defense_banners("Lead\n\nZjQcmQRYFpfptBannerStart\nExternal\n\nThe real body")
    assert "ZjQcmQRYFpfpt" not in cut and "External" not in cut and "The real body" in cut


def test_mail_cleaning_removes_banners_and_a_quoted_tail() -> None:
    body = (
        f"{BANNER}Please confirm the crane date.\n\n"
        "-----Original Message-----\nFrom: someone\nThe old thread"
    )
    cleaned = clean_mail_text(body)
    assert cleaned == "Please confirm the crane date."


def test_cleaning_keeps_a_bare_forward_rather_than_emptying_it() -> None:
    assert clean_mail_text("-----Original Message-----\nOnly quoted") != ""


@pytest.mark.parametrize(
    ("subject", "derived"),
    [
        ("Constraints Log Update - 2026-12-01", True),
        ("RE: Daily Brief", True),
        ("FW: Fwd: SharePoint Index Update", True),
        ("Update Proposals for Project X", True),
        ("Daily Executive Briefing", True),
        ("Daily Comms Briefing — Thursday 12/10", True),
        ("PCC Daily Briefing | Mon Sep 28", True),
        ("RE: Today's Briefing - Wednesday, December 9", True),
        ("Abacus AI Agent: PCC Daily Briefing — Tuesday", True),
        ("End User Digest: 1 New Message", False),
        ("Reaction Daily Digest - Friday, November 6", False),
        ("Briefing the owner on crane delivery", False),
        ("Re: crane schedule", False),
        ("A daily brief mention inside", False),
        (None, False),
        ("", False),
    ],
)
def test_self_generated_subjects_are_derived(subject: str | None, derived: bool) -> None:
    assert is_derived_mail(subject) is derived


@pytest.mark.parametrize(
    ("subject", "calendar"),
    [
        ("Accepted: TBRR Exterior Mockup Review", True),
        ("Tentative: Weekly OAC", True),
        ("declined: Weekly OAC", True),
        ("Canceled: Mock-up Pre-Stone Venner Walk", True),
        ("Cancelled: Site walk", True),
        ("Invitation: Mock-up Pre-Stucco Walk TBR", True),
        ("Updated invitation: Design Coordination", True),
        ("Meeting Forward Notification: Weekly OAC", True),
        ("  Accepted : spaced", True),
        ("RE: Accepted: a reply about it", False),
        ("TBR Residences - Mock-up Mark up", False),
        ("Accepted proposal for the stone veneer", False),
        (None, False),
        ("", False),
    ],
)
def test_calendar_protocol_mail_is_recognised_by_its_subject(
    subject: str | None, calendar: bool
) -> None:
    assert is_calendar_mail(subject) is calendar


def test_the_index_skips_the_same_calendar_mail_the_signal_rule_skips() -> None:
    from my_pa.domain.project_controls.signals import _CALENDAR_SUBJECT
    from my_pa.domain.search.semantic_sources import CALENDAR_MAIL_SUBJECT_PATTERN

    assert _CALENDAR_SUBJECT.pattern == CALENDAR_MAIL_SUBJECT_PATTERN


def test_paragraphs_pack_up_to_the_bound_and_never_exceed_it() -> None:
    paragraphs = [f"Paragraph {n} " + "word " * 80 for n in range(30)]
    chunks = chunk_paragraphs("\n\n".join(paragraphs))
    assert len(chunks) > 1
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk in chunks)
    # Packing is on paragraph boundaries: no paragraph is split across two chunks.
    assert sum(chunk.count("Paragraph ") for chunk in chunks) == 30


def test_an_over_long_paragraph_is_cut_at_sentences_then_hard() -> None:
    sentence = "This sentence is short. "
    chunks = chunk_paragraphs(sentence * 200)
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk in chunks)
    hard = chunk_paragraphs("x" * (MAX_CHUNK_CHARS * 2 + 5))
    assert [len(chunk) for chunk in hard] == [MAX_CHUNK_CHARS, MAX_CHUNK_CHARS, 5]


def test_empty_text_has_no_chunks() -> None:
    assert chunk_paragraphs("  \n\n  ") == []
    assert document_chunks(_doc(SemanticSourceKind.TASK, "", title=None)) == ()


def test_markdown_starts_a_chunk_at_every_heading() -> None:
    text = "# Agenda\nItem one\n\n## Risks\nCrane access\n\n## Actions\nCall the city"
    assert chunk_markdown(text) == [
        "# Agenda\nItem one",
        "## Risks\nCrane access",
        "## Actions\nCall the city",
    ]


def test_a_mail_document_is_subject_then_cleaned_body() -> None:
    document = _doc(
        SemanticSourceKind.COMMUNICATION_MESSAGE, f"{BANNER}Body line", title="Crane date"
    )
    [chunk] = document_chunks(document)
    assert chunk.chunk_no == 0
    assert chunk.text == "Crane date\n\nBody line"


def test_chunks_are_numbered_from_zero_and_carry_the_document_locator() -> None:
    document = SourceDocument(
        kind=SemanticSourceKind.MEETING_NOTE,
        source_id="mtg_synthetic0001",
        source_version="mnote_synthetic0001",
        title="Weekly",
        body="# A\none\n\n# B\ntwo",
        derived=False,
        locator={"start_char": 0},
    )
    found = document_chunks(document)
    assert [chunk.chunk_no for chunk in found] == [0, 1, 2]
    assert all(chunk.locator == {"start_char": 0} for chunk in found)


def test_a_kind_that_is_not_indexed_is_refused() -> None:
    with pytest.raises(ValueError, match="not indexed"):
        document_chunks(_doc(SemanticSourceKind.FILE, "text"))


def test_document_text_is_kept_out_of_its_repr() -> None:
    document = _doc(SemanticSourceKind.TASK, "secret body", title="secret title")
    assert "secret" not in repr(document)
    assert all("secret" not in repr(chunk) for chunk in document_chunks(document))


TIMESTAMPED = (
    "---\nformat: timestamped_md_v1\n---\n"
    "[00:00:01] Speaker A: opening line\n"
    "[00:00:09] Speaker B: reply\nwith a continuation line\n"
    "[01:02:03] Speaker A: late remark\n"
)
LEGACY_HEADED = (
    "# Site meeting\n\n### Transcript\n\n"
    "[00:05] Alex: first point\n\n"
    "[75:30] Blair: past the hour in minutes\n"
)
LEGACY_BARE = "﻿[00:00:00] Speaker 1: hello\r\n[00:00:04] Speaker 2: hi\r\n"


@pytest.mark.parametrize("text", [TIMESTAMPED, LEGACY_HEADED, LEGACY_BARE])
def test_each_transcript_format_is_cut_only_between_utterances(text: str) -> None:
    from my_pa.domain.meeting.transcript import parse_transcript

    parsed = parse_transcript(text)
    pieces = chunk_transcript(text, limit=1)  # every utterance is its own chunk
    assert len(pieces) == parsed.utterance_count
    for (chunk, locator), utterance in zip(pieces, parsed.utterances, strict=True):
        start, end = locator["start_char"], locator["end_char"]
        assert isinstance(start, int) and isinstance(end, int)
        assert chunk == text[start:end]
        assert chunk.lstrip("﻿").startswith("[")
        assert locator["start_seconds"] == locator["end_seconds"] == utterance.offset_seconds
        assert utterance.text.splitlines()[-1] in chunk if utterance.text else True


def test_transcript_chunks_pack_whole_utterances_up_to_the_bound() -> None:
    lines = [
        f"[00:{n // 60:02d}:{n % 60:02d}] Speaker {n % 3}: " + "word " * 40 for n in range(200)
    ]
    text = "\n".join(lines) + "\n"
    pieces = chunk_transcript(text)
    assert len(pieces) > 1
    assert all(len(chunk) <= MAX_CHUNK_CHARS for chunk, _ in pieces)
    # Contiguous and never mid-utterance: each chunk starts on a stamp and the next
    # chunk starts exactly at the following utterance.
    for (_, before), (chunk, after) in pairwise(pieces):
        assert chunk.startswith("[")
        assert text[before["end_char"] : after["start_char"]].strip() == ""
    assert pieces[0][1]["start_seconds"] == 0
    assert pieces[-1][1]["end_seconds"] == 199
    assert sum(chunk.count("] Speaker") for chunk, _ in pieces) == 200


def test_an_utterance_longer_than_the_bound_is_one_chunk_not_cut() -> None:
    long = "[00:00:01] A: " + "x" * (MAX_CHUNK_CHARS * 2)
    text = f"{long}\n[00:00:02] B: short\n"
    pieces = chunk_transcript(text)
    assert [chunk for chunk, _ in pieces] == [long, "[00:00:02] B: short"]


def test_preamble_before_the_first_utterance_is_not_indexed() -> None:
    pieces = chunk_transcript(LEGACY_HEADED)
    assert len(pieces) == 1
    assert "Site meeting" not in pieces[0][0]
    assert pieces[0][1]["start_char"] == LEGACY_HEADED.index("[00:05]")


def test_a_transcript_document_carries_one_locator_per_chunk() -> None:
    document = SourceDocument(
        kind=SemanticSourceKind.MEETING_TRANSCRIPT,
        source_id="mtr_synthetic0001",
        source_version="1",
        title=None,
        body=TIMESTAMPED,
        derived=False,
    )
    [chunk] = document_chunks(document)
    assert chunk.locator == {
        "start_char": TIMESTAMPED.index("[00:00:01]"),
        "end_char": len(TIMESTAMPED.rstrip()),
        "start_seconds": 1,
        "end_seconds": 3723,
    }


def test_a_vector_is_stored_as_normalised_little_endian_float32() -> None:
    packed = pack_vector([3.0, 4.0])
    assert packed == struct.pack("<2f", 0.6, 0.8)
    assert len(packed) == 4 * 2
    decoded = unpack_vector(memoryview(packed), 2)
    assert [round(value, 6) for value in decoded] == [0.6, 0.8]
    big = unpack_vector(pack_vector([0.3, -2.0, 7.5] * 400), 1200)
    assert math.isclose(math.fsum(value * value for value in big), 1.0, rel_tol=1e-5)


@pytest.mark.parametrize("vector", [[], [0.0, 0.0], [float("nan"), 1.0], [float("inf")]])
def test_a_vector_that_cannot_be_normalised_is_refused(vector: list[float]) -> None:
    with pytest.raises(ValueError, match="non-empty, finite and non-zero"):
        pack_vector(vector)


def test_stored_bytes_must_be_four_per_dimension() -> None:
    with pytest.raises(ValueError, match="4 \\* dims"):
        unpack_vector(b"\x00" * 7, 2)


@pytest.mark.parametrize(
    "text",
    [
        # Unicode whitespace `str.strip` removes (em space, no-break space) before a stamp.
        "[00:00:01] A: one\n\u2003[00:00:02] B: two\n\u00a0[00:00:03] C: three\n",
        # A BOM is dropped only at the very start; mid-text it keeps the line a
        # continuation, exactly as the parser reads it.
        "﻿[00:00:01] A: one\n﻿[00:00:02] B: still one\n[00:00:03] C: two\n",
    ],
)
def test_stamp_lines_are_found_exactly_as_the_parser_finds_them(text: str) -> None:
    from my_pa.domain.meeting.transcript import parse_transcript

    parsed = parse_transcript(text)
    pieces = chunk_transcript(text, limit=1)
    assert [locator["start_seconds"] for _, locator in pieces] == [
        utterance.offset_seconds for utterance in parsed.utterances
    ]


def test_a_schedule_activity_source_id_is_unique_within_a_publication() -> None:
    """`source_id` is the stable activity id, else `series:activity_id`: one per row.

    Both hold because `activity_id` is unique within a parser run and one run is
    accepted per publication; this pins the constraint the reader relies on.
    """
    from sqlalchemy import UniqueConstraint

    from my_pa.infrastructure.persistence.tables import schedule_p6_activities

    unique = {
        tuple(column.name for column in constraint.columns)
        for constraint in schedule_p6_activities.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert ("parser_run_id", "activity_id") in unique

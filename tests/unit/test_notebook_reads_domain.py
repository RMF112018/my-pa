"""WP-RMNT-1: ink sets of synthetic `.rmdoc` archives and transcription validation."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from my_pa.domain.meeting.notebook_reads import (
    MAX_TRANSCRIPTION_BYTES,
    NotebookFormatError,
    TranscriptionError,
    heading_of,
    ink_set,
    ink_set_digest,
    transcription_markdown,
    validate_transcription,
)
from tests.notebook_reads_fixtures import (
    DOCUMENT_ID,
    PAGE_IDS,
    rmdoc,
    transcription,
    unopened_rmdoc,
)


def _members(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return {name: opened.read(name) for name in opened.namelist()}


def test_format_2_ink_pages_are_positions_in_idx_order() -> None:
    ink = ink_set(_members(rmdoc(pages=4, inked={1: b"a", 3: b"b"})))
    assert ink.ink_pages == (2, 4)
    assert ink.document_id == DOCUMENT_ID
    assert [page.pdf_index for page in ink.pages] == [0, 1, 2, 3]
    assert ink.pdf_member == f"{DOCUMENT_ID}.pdf"


def test_format_1_reads_the_page_list_and_redirection_map() -> None:
    ink = ink_set(_members(rmdoc(pages=3, inked={0: b"a"}, format_version=1)))
    assert ink.ink_pages == (1,)
    assert [page.page_id for page in ink.pages] == list(PAGE_IDS[:3])


def test_a_deleted_page_is_not_a_position() -> None:
    ink = ink_set(_members(rmdoc(pages=4, inked={3: b"b"}, deleted=(1,))))
    assert len(ink.pages) == 3
    assert ink.ink_pages == (3,)


def test_an_inserted_blank_page_has_no_pdf_page() -> None:
    ink = ink_set(_members(rmdoc(pages=2, inked={-1: b"blank-ink"}, extra_blank_after=0)))
    assert [page.pdf_index for page in ink.pages] == [0, None, 1]
    assert ink.ink_pages == (2,)


def test_the_digest_moves_with_any_stroke_and_not_with_order() -> None:
    first = ink_set(_members(rmdoc(inked={1: b"a", 3: b"b"})))
    again = ink_set(_members(rmdoc(inked={3: b"b", 1: b"a"})))
    changed = ink_set(_members(rmdoc(inked={1: b"a", 3: b"b2"})))
    positions = {page.page_id: page.position for page in first.pages}
    assert first.sha256 == again.sha256
    assert first.sha256 == ink_set_digest(first.ink, positions=positions)
    assert changed.sha256 != first.sha256


def test_the_digest_moves_when_inked_pages_trade_places() -> None:
    """Corrective cycle 1, D3: same strokes, same ink positions, different pages."""
    first = ink_set(_members(rmdoc(inked={1: b"a", 3: b"b"})))
    swapped = ink_set(_members(rmdoc(inked={1: b"a", 3: b"b"}, swap=(1, 3))))
    assert first.ink == swapped.ink and first.ink_pages == swapped.ink_pages == (2, 4)
    assert swapped.sha256 != first.sha256


def test_the_digest_moves_when_a_blank_page_is_inserted_before_ink() -> None:
    """Corrective cycle 1, D3: a blank page before an inked page shifts its position."""
    first = ink_set(_members(rmdoc(inked={1: b"a"})))
    inserted = ink_set(_members(rmdoc(inked={1: b"a"}, extra_blank_after=0)))
    assert first.ink == inserted.ink
    assert inserted.sha256 != first.sha256


def test_a_page_added_after_the_last_inked_page_keeps_the_digest() -> None:
    """Corrective cycle 2, D4: a trailing page (WP-RMNT-2's append) moves no ink."""
    first = ink_set(_members(rmdoc(inked={1: b"a"})))
    trailing = ink_set(_members(rmdoc(inked={1: b"a"}, extra_blank_after=3)))
    assert len(trailing.pages) == len(first.pages) + 1
    assert trailing.ink_pages == first.ink_pages
    assert trailing.sha256 == first.sha256


def test_no_ink_is_an_empty_set() -> None:
    assert ink_set(_members(rmdoc(inked={}))).ink_pages == ()


@pytest.mark.parametrize(
    ("members", "code"),
    [
        ({}, "content_missing"),
        ({"a.content": b"not json"}, "content_unreadable"),
        ({"a.content": json.dumps({"formatVersion": 9}).encode()}, "content_format_unknown"),
        (
            {"a.content": json.dumps({"formatVersion": 2, "cPages": {}}).encode()},
            "content_unreadable",
        ),
    ],
)
def test_an_unreadable_archive_is_refused(members: dict[str, bytes], code: str) -> None:
    with pytest.raises(NotebookFormatError) as raised:
        ink_set(members)
    assert raised.value.code == code


def test_a_valid_transcription_is_canonical_and_idempotent() -> None:
    first = validate_transcription(transcription((2,)), ink_pages=(2, 4))
    reordered = dict(reversed(list(transcription((2,)).items())))
    second = validate_transcription(reordered, ink_pages=(2, 4))
    assert first.sha256 == second.sha256
    assert first.entry_count == 1
    assert first.pages == (2,)


def test_a_restamped_transcription_has_the_same_replay_key() -> None:
    """Corrective cycle 1, N5: `transcribed_at` is kept but is not in the digest."""
    stamped = {**transcription((2,)), "transcribed_at": "2026-12-09T10:00:00Z"}
    restamped = {**transcription((2,)), "transcribed_at": "2026-12-09T10:05:00Z"}
    first = validate_transcription(stamped, ink_pages=(2, 4))
    second = validate_transcription(restamped, ink_pages=(2, 4))
    assert first.canonical != second.canonical
    assert first.sha256 == second.sha256
    edited = validate_transcription(transcription((2,), text="Other"), ink_pages=(2, 4))
    assert edited.sha256 != first.sha256


def test_a_page_that_is_not_an_ink_page_is_refused() -> None:
    with pytest.raises(TranscriptionError) as raised:
        validate_transcription(transcription((3,)), ink_pages=(2, 4))
    assert raised.value.code == "not_ink_page"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda doc: doc.update(schema="notebook_transcription_v2"),
        lambda doc: doc.update(extra=1),
        lambda doc: doc["pages"][0]["entries"][0].update(section="minutes"),
        lambda doc: doc["pages"][0]["entries"][0].update(confidence="sure"),
        lambda doc: doc["pages"][0]["entries"][0].update(text=""),
        lambda doc: doc["pages"][0]["entries"][0].update(done="yes"),
        lambda doc: doc["pages"][0]["entries"][0].update(text="x\x00y"),
        lambda doc: doc.update(source_sha256="nothex"),
        lambda doc: doc.update(pages=[], unreadable=[]),
        lambda doc: doc["pages"].append(dict(doc["pages"][0])),
    ],
)
def test_a_malformed_transcription_is_refused(mutate: object) -> None:
    document = transcription((2,))
    mutate(document)  # type: ignore[operator]
    with pytest.raises(TranscriptionError):
        validate_transcription(document, ink_pages=(2, 4))


def _tick(**fields: object) -> dict[str, object]:
    """A one-entry transcription whose entry is `fields` over a textless tick on row 3."""
    document = transcription((2,))
    entry = document["pages"][0]["entries"][0]  # type: ignore[index]
    del entry["text"]
    entry.update(row="3", done=True)
    entry.update(fields)
    return document


def test_a_tick_with_no_writing_is_a_whole_entry() -> None:
    """A ticked box on a printed row needs no text; blank text is the same entry."""
    valid = validate_transcription(_tick(), ink_pages=(2,))
    entry = valid.document["pages"][0]["entries"][0]  # type: ignore[index]
    assert entry["text"] is None
    assert entry["done"] is True
    for blank in ("", "  "):
        same = validate_transcription(_tick(text=blank), ink_pages=(2,))
        assert same.sha256 == valid.sha256
    on_item = validate_transcription(
        _tick(row=None, item_id="TBR-12", done=False, cancel=True), ink_pages=(2,)
    )
    assert on_item.entry_count == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"done": False},  # anchored, but nothing marked
        {"row": None},  # marked, but on nothing
        {"done": False, "row": None},
    ],
)
def test_a_textless_entry_needs_a_mark_and_an_anchor(fields: dict[str, object]) -> None:
    with pytest.raises(TranscriptionError) as raised:
        validate_transcription(_tick(**fields), ink_pages=(2,))
    assert raised.value.field == "text"


def test_the_markdown_of_a_tick_has_no_text_placeholder() -> None:
    valid = validate_transcription(_tick(), ink_pages=(2,))
    rendered = transcription_markdown(valid.document, title="t", version=1, client="c")
    assert "- [notes] 3 DONE" in rendered
    assert "None" not in rendered


def test_an_oversize_transcription_is_refused() -> None:
    document = transcription((2,))
    entry = document["pages"][0]["entries"][0]  # type: ignore[index]
    document["pages"][0]["entries"] = [dict(entry, text="w" * 1_900) for _ in range(200)]  # type: ignore[index]
    assert MAX_TRANSCRIPTION_BYTES < 200 * 1_900
    with pytest.raises(TranscriptionError) as raised:
        validate_transcription(document, ink_pages=(2,))
    assert raised.value.code == "too_large"


def test_heading_is_the_first_typed_line() -> None:
    assert heading_of("\n  Field   Notes - Alex \nmore") == "Field Notes - Alex"
    assert heading_of("") is None


# ---- WP-RMNT-2b: a delivered notebook never opened on the tablet ---------------------


@pytest.mark.parametrize(
    "content",
    [
        {"fileType": "pdf", "pages": None, "pageCount": 0},
        {"fileType": "pdf", "pageCount": 0},
        {"formatVersion": 1, "fileType": "pdf", "pages": None, "pageCount": 0},
        {"formatVersion": 2, "fileType": "pdf", "pageCount": 0},
        {"formatVersion": 2, "fileType": "pdf", "cPages": {"pages": None}, "pageCount": 0},
    ],
)
def test_a_never_opened_notebook_is_unopened_not_unreadable(content: dict[str, object]) -> None:
    with pytest.raises(NotebookFormatError) as raised:
        ink_set(_members(unopened_rmdoc(content=content)))
    assert raised.value.code == "notebook_unopened"


@pytest.mark.parametrize(
    ("archive", "why"),
    [
        (unopened_rmdoc(page_count=4), "a page count without a page list"),
        (unopened_rmdoc(inked=True), "ink without a page list"),
        (
            unopened_rmdoc(content={"fileType": "pdf", "pages": None, "pageCount": False}),
            "a boolean page count",
        ),
        (
            unopened_rmdoc(content={"fileType": "pdf", "pages": None}),
            "no page count at all",
        ),
        (
            unopened_rmdoc(content={"fileType": "notebook", "pages": None, "pageCount": 0}),
            "not a PDF document",
        ),
        (unopened_rmdoc(content={"pages": None, "pageCount": 0}), "no file type"),
        (
            unopened_rmdoc(content={"fileType": "pdf", "pages": "x", "pageCount": 0}),
            "a page list that is not one",
        ),
        (
            unopened_rmdoc(content={"formatVersion": 2, "cPages": {"pages": "x"}, "pageCount": 0}),
            "cPages pages that are not a list",
        ),
    ],
)
def test_malformed_content_stays_content_unreadable(archive: bytes, why: str) -> None:
    with pytest.raises(NotebookFormatError) as raised:
        ink_set(_members(archive))
    assert raised.value.code == "content_unreadable", why

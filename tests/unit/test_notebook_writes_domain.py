"""WP-RMNT-2: the pure half of writing back into a notebook. Synthetic data only."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from my_pa.domain.meeting.notebook_reads import SECTIONS, ink_set, validate_transcription
from my_pa.domain.meeting.notebook_writes import (
    SECTION_LABELS,
    SUMMARY_MARKER,
    TRANSCRIPTION_MARKER,
    LayoutItem,
    NotebookWriteError,
    clean_summary,
    ink_sequence,
    is_plaud_summary,
    is_transcription_page,
    printed_titles,
    rebuild_front,
    summary_digest,
    summary_items,
    trailing_marked,
    transcription_footer,
    transcription_items,
)
from tests.notebook_reads_fixtures import DOCUMENT_ID, PAGE_IDS, rmdoc, transcription

NEW_DOC = "11111111-2222-4333-8444-555555555555"
FRONT = tuple(f"f0000000-0000-4000-8000-00000000000{index}" for index in range(4))


def _members(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return {name: opened.read(name) for name in opened.namelist()}


def _content(members: dict[str, bytes], document: str) -> dict[str, object]:
    return json.loads(members[f"{document}.content"])  # type: ignore[no-any-return]


def _rebuild(
    members: dict[str, bytes], count: int, *, old: tuple[str, ...] = ()
) -> dict[str, bytes]:
    return rebuild_front(
        members,
        pdf=b"%PDF-synthetic",
        pdf_pages=count + 4,
        old_front=old,
        old_pdf_front=len(old),
        document_id=NEW_DOC,
        page_ids=FRONT[:count],
    )


@pytest.mark.parametrize("format_version", [1, 2])
def test_a_front_insert_keeps_the_ink_digest_when_its_pages_are_not_numbered(
    format_version: int,
) -> None:
    members = _members(rmdoc(format_version=format_version))
    before = ink_set(members)
    rebuilt = _rebuild(members, 2)
    after = ink_set(rebuilt, own_pages=frozenset(FRONT[:2]))
    assert after.document_id == NEW_DOC
    assert after.sha256 == before.sha256
    assert after.ink_pages == before.ink_pages == (2, 4)
    # The tablet shows the summary first: the inked pages moved by 2 there.
    assert [after.tablet_position(page) for page in after.ink_pages] == [4, 6]
    # Every `.rm` was copied byte for byte under the new document.
    old_rm = {k.split("/")[1]: v for k, v in members.items() if k.endswith(".rm")}
    new_rm = {k.split("/")[1]: v for k, v in rebuilt.items() if k.endswith(".rm")}
    assert old_rm == new_rm and all(k.startswith(f"{NEW_DOC}/") for k in rebuilt if "/" in k)
    # Numbered as plain pages, the same document is a new ink set (positions moved).
    assert ink_set(rebuilt).sha256 != before.sha256


def test_format_2_redirs_shift_and_front_pages_sort_first() -> None:
    rebuilt = _rebuild(_members(rmdoc()), 3)
    content = _content(rebuilt, NEW_DOC)
    pages = content["cPages"]["pages"]  # type: ignore[index]
    front = [page for page in pages if page["id"] in FRONT]
    rest = [page for page in pages if page["id"] not in FRONT]
    assert [page["redir"]["value"] for page in front] == [0, 1, 2]
    assert [page["redir"]["value"] for page in rest] == [3, 4, 5, 6]
    assert max(page["idx"]["value"] for page in front) < min(page["idx"]["value"] for page in rest)
    assert content["cPages"]["original"]["value"] == 7  # type: ignore[index]
    assert content["pageCount"] == 7


def test_format_1_keeps_a_tablet_inserted_page_without_a_pdf_page() -> None:
    members = _members(rmdoc(format_version=1))
    content = _content(members, DOCUMENT_ID)
    content["pages"] = [*content["pages"], PAGE_IDS[7]]  # type: ignore[misc]
    content["redirectionPageMap"] = [0, 1, 2, 3, -1]
    members[f"{DOCUMENT_ID}.content"] = json.dumps(content).encode()
    rebuilt = _content(_rebuild(members, 2), NEW_DOC)
    assert rebuilt["redirectionPageMap"] == [0, 1, 2, 3, 4, 5, -1]
    assert rebuilt["pages"][:2] == list(FRONT[:2])  # type: ignore[index]
    assert rebuilt["originalPageCount"] == 6


def test_a_revised_summary_replaces_the_old_front_pages_instead_of_stacking() -> None:
    members = _members(rmdoc())
    first = _rebuild(members, 2)
    second = rebuild_front(
        first,
        pdf=b"%PDF-synthetic",
        pdf_pages=3 + 4,
        old_front=FRONT[:2],
        old_pdf_front=2,
        document_id="22222222-2222-4333-8444-555555555555",
        page_ids=("e1", "e2", "e3"),
    )
    content = _content(second, "22222222-2222-4333-8444-555555555555")
    ids = [page["id"] for page in content["cPages"]["pages"]]  # type: ignore[index]
    assert not set(FRONT[:2]) & set(ids)
    assert ids[:3] == ["e1", "e2", "e3"]
    own = frozenset({"e1", "e2", "e3"})
    assert ink_set(second, own_pages=own).sha256 == ink_set(members).sha256


def test_the_rebuild_refuses_what_it_cannot_place_safely() -> None:
    members = _members(rmdoc())
    content = _content(members, DOCUMENT_ID)
    content["cPages"]["pages"][0]["idx"]["value"] = "a5"  # type: ignore[index]
    members_early = {**members, f"{DOCUMENT_ID}.content": json.dumps(content).encode()}
    with pytest.raises(NotebookWriteError) as early:
        _rebuild(members_early, 1)
    assert early.value.code == "front_order_unknown"
    with pytest.raises(NotebookWriteError) as missing:
        _rebuild(members, 1, old=("not-there",))
    assert missing.value.code == "summary_pages_missing"
    with pytest.raises(NotebookWriteError) as too_long:
        rebuild_front(
            members,
            pdf=b"x",
            pdf_pages=30,
            old_front=(),
            old_pdf_front=0,
            document_id=NEW_DOC,
            page_ids=tuple(f"p{index}" for index in range(21)),
        )
    assert too_long.value.code == "summary_too_long"


def test_ink_on_a_page_my_pa_inserted_is_never_left_out() -> None:
    members = _rebuild(_members(rmdoc()), 2)
    # The user wrote on the first summary page.
    members[f"{NEW_DOC}/{FRONT[0]}.rm"] = b"ink-on-summary"
    ink = ink_set(members, own_pages=frozenset(FRONT[:2]))
    assert FRONT[0] in {page_id for page_id, _ in ink.ink}
    assert ink.ink_pages == (1, 4, 6)


def test_the_ink_sequence_ignores_renamed_page_ids() -> None:
    members = _members(rmdoc())
    renamed = {
        name.replace(PAGE_IDS[1], "renamed-1").replace(PAGE_IDS[3], "renamed-3"): data
        for name, data in members.items()
    }
    content = members[f"{DOCUMENT_ID}.content"].decode()
    renamed[f"{DOCUMENT_ID}.content"] = (
        content.replace(PAGE_IDS[1], "renamed-1").replace(PAGE_IDS[3], "renamed-3").encode()
    )
    assert ink_set(renamed).sha256 != ink_set(members).sha256
    assert ink_sequence(ink_set(renamed)) == ink_sequence(ink_set(members))


def test_a_plaud_summary_is_recognised_and_cleaned() -> None:
    markdown = "\n".join(
        [
            "## Plaud Summary",
            "[Open in Plaud](plaud://recording/abc)",
            "## Key points",
            "- **Synthetic** point one [link](https://example.invalid)",
            "| a | b |",
            "|---|---|",
            "| c | d |",
            "## Recording Details",
            "- Duration: 5 min",
            "## Next steps",
            "Synthetic paragraph.",
            "## Synthetic · 12/04/26",
            "- bot-appended handwriting",
        ]
    )
    assert is_plaud_summary(markdown)
    assert not is_plaud_summary("## Meeting notes\n- typed by hand")
    items = summary_items(clean_summary(markdown))
    assert items == (
        LayoutItem("bar", "Key points"),
        LayoutItem("bullet", "**Synthetic** point one link"),
        LayoutItem("bullet", "a · b"),
        LayoutItem("bullet", "c · d"),
        LayoutItem("bar", "Next steps"),
        LayoutItem("para", "Synthetic paragraph."),
    )
    assert summary_digest(items) == summary_digest(summary_items(clean_summary(markdown)))
    assert summary_digest(items) != summary_digest(items[:-1])


def test_transcription_items_carry_titles_marks_and_uncertainty() -> None:
    assert set(SECTION_LABELS) == set(SECTIONS)
    typed = "Synthetic Person\nOPEN ACTION ITEMS\n03  Synthetic printed title  owner\n"
    assert printed_titles(typed) == {("open_action_items", "03"): "Synthetic printed title"}
    document = transcription((2,), text="handwritten [?] [illegible]")
    entry = document["pages"][0]["entries"][0]  # type: ignore[index]
    entry.update({"section": "open_action_items", "row": "03", "done": True, "confidence": "low"})
    document["pages"][0]["person"] = "Synthetic Person"  # type: ignore[index]
    document["unreadable"] = [{"page": 2, "note": "margin"}]
    items = transcription_items(document, tablet_pages={2: 4}, typed_texts={2: typed})
    assert items[0] == LayoutItem("bar", "Page 4  ·  Synthetic Person")
    assert items[1] == LayoutItem("sub", "Open Action Items")
    assert items[2].text == (
        "03 — Synthetic printed title — handwritten: handwritten [?] [illegible]"
        "  [DONE]  (low confidence)"
    )
    assert items[-1] == LayoutItem("entry", "Page 4: margin")


def test_a_tick_with_no_writing_prints_the_row_title_and_mark_only() -> None:
    """A validated textless tick prints as its row, printed title and mark, no text."""
    typed = "Synthetic Person\nOPEN ACTION ITEMS\n03  Synthetic printed title  owner\n"
    document = transcription((2,))
    entry = document["pages"][0]["entries"][0]  # type: ignore[index]
    del entry["text"]
    entry.update({"section": "open_action_items", "row": "03", "done": True, "confidence": "high"})
    valid = validate_transcription(document, ink_pages=(2,))
    items = transcription_items(valid.document, tablet_pages={2: 4}, typed_texts={2: typed})
    assert items[-1].text == "03 — Synthetic printed title  [DONE]"


def test_trailing_typed_pages_are_found_by_their_marker() -> None:
    footer = transcription_footer("synthetic-client", 3)
    assert TRANSCRIPTION_MARKER in footer and "v3" in footer
    texts = ("user", f"x {SUMMARY_MARKER}", "user", footer, footer)
    assert trailing_marked(texts, TRANSCRIPTION_MARKER) == 2
    assert trailing_marked(texts[:3], TRANSCRIPTION_MARKER) == 0


# ---- WP-RMNT-2 corrective cycle 1 ------------------------------------------------------


def test_the_rebuild_refuses_ink_on_a_summary_page_it_would_replace() -> None:
    first = _rebuild(_members(rmdoc()), 2)
    first[f"{NEW_DOC}/{FRONT[1]}.rm"] = b"user ink on the summary"
    with pytest.raises(NotebookWriteError) as inked:
        rebuild_front(
            first,
            pdf=b"%PDF-synthetic",
            pdf_pages=1 + 4,
            old_front=FRONT[:2],
            old_pdf_front=2,
            document_id="22222222-2222-4333-8444-555555555555",
            page_ids=("e1",),
        )
    assert inked.value.code == "summary_pages_inked"


def test_the_rebuild_carries_every_member_folder_and_refuses_unknown_members() -> None:
    members = _members(rmdoc())
    members[f"{DOCUMENT_ID}.highlights/{PAGE_IDS[1]}.json"] = b'{"highlights": []}'
    members[f"{DOCUMENT_ID}.thumbnails/{PAGE_IDS[1]}.png"] = b"png"
    rebuilt = _rebuild(members, 1)
    assert rebuilt[f"{NEW_DOC}.highlights/{PAGE_IDS[1]}.json"] == b'{"highlights": []}'
    assert rebuilt[f"{NEW_DOC}.thumbnails/{PAGE_IDS[1]}.png"] == b"png"
    for stray in (f"{DOCUMENT_ID}.epub", "elsewhere/file.json", "loose.txt"):
        with pytest.raises(NotebookWriteError) as unknown:
            _rebuild({**members, stray: b"?"}, 1)
        assert unknown.value.code == "member_unknown"


@pytest.mark.parametrize("format_version", [1, 2])
def test_the_rebuild_refuses_a_content_that_leaves_out_a_pdf_page(format_version: int) -> None:
    members = _members(rmdoc(format_version=format_version))
    content = _content(members, DOCUMENT_ID)
    if format_version == 2:
        content["cPages"]["pages"] = content["cPages"]["pages"][:3]  # type: ignore[index]
    else:
        content["pages"] = content["pages"][:3]  # type: ignore[index]
        content["redirectionPageMap"] = [0, 1, 2]
    members[f"{DOCUMENT_ID}.content"] = json.dumps(content).encode()
    with pytest.raises(NotebookWriteError) as incomplete:
        _rebuild(members, 1)
    assert incomplete.value.code == "content_incomplete"


def test_the_typed_marker_leads_the_footer_and_needs_the_whole_phrase() -> None:
    client = "Client-" + "AbCdEfGhJkMnPqRsTuVwXyZ0123456789" * 6
    footer = transcription_footer(client[:200], 2)
    assert footer.startswith(f"{TRANSCRIPTION_MARKER} — TYPED BY MY PA")
    assert is_transcription_page(footer[:40] + "…")  # a truncated tail keeps the marker
    # The 2026-12-05 pilot's footer (marker last) is still recognised ...
    assert is_transcription_page(
        "TRANSCRIPTION  /  client  /  v1  /  NOT HANDWRITING — TYPED BY MY PA"
    )
    # ... but the bare words on a user's printed page are not.
    assert not is_transcription_page("Template: write here, NOT HANDWRITING practice")
    assert trailing_marked(("user", "NOT HANDWRITING alone"), TRANSCRIPTION_MARKER) == 0


def test_a_plaud_link_alone_is_not_a_summary() -> None:
    assert not is_plaud_summary("Folded into RES, see [rec](plaud://recording/x)")
    assert is_plaud_summary("## Plaud Summary\n- point")

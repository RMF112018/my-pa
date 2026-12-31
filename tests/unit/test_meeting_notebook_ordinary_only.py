"""MPI-DDEP D3 R02A: every new notebook is the ordinary one (N01, N02, N09).

The assertions were frozen before the candidate was written (`FROZEN_ASSERTIONS.md`
of the R02A return). In-memory ledger, a files store under `tmp_path`, a recording
fake uploader and the real renderer: no rmapi, no cloud, no real meeting content.

* **N01** a standup-series Meeting builds the ordinary notebook: same pages, order,
  size, naming and folder; Field Notes absent, present or invalid are never read.
* **N02** an occurrence whose standup notebook was delivered, or may have been, keeps
  it as its primary: no ordinary duplicate, no rewrite, for any prep version.
* **N09** the Prep Detail pages keep every fact, name, table row and readable source
  citation, and show no machine identifier.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium
import pytest

from my_pa.application.meeting_notebook_delivery import MeetingNotebookDelivery
from my_pa.contracts.ports import (
    NotebookDeliveryKind,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    NotebookMeetingInput,
)
from my_pa.domain.meeting.notebook import (
    PAGE_HEIGHT,
    PAGE_WIDTH,
    Font,
    Text,
    build_regular_notebook,
    parse_prep,
    rail_sections,
)
from my_pa.domain.meeting.standup_notebook import read_notebook
from my_pa.infrastructure.meeting_notebooks.render import page_texts
from tests.meeting_notebook_fixtures import MEETING, SHORT_PREP, field_notes_pdf, notebook_pdf
from tests.unit.test_meeting_notebook_delivery import NOW, PRINCIPAL, SERIES, World, _meeting

STANDUP: Final = "mtg_Standup0001"
FIELD_NOTES: Final = "My PA/Standup/Field Notes/20261204-tbr-standup-field-notes.pdf"
KINDS: Final = (NotebookDeliveryKind.STANDUP_COMBINED, NotebookDeliveryKind.STANDUP_PREP_ONLY)


class RecordingStore:
    """The files store, recording every path asked for."""

    def __init__(self, inner: Any, paths: list[str]) -> None:  # noqa: ANN401
        self._inner, self._paths = inner, paths

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        member = getattr(self._inner, name)
        if not callable(member):
            return member

        def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            # Paths are strings; a file body is not a path.
            values = (*args, *kwargs.values())
            self._paths.extend(str(v) for v in values if isinstance(v, str))
            return member(*args, **kwargs)

        return call


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = tmp_path / "workspace"
    root.mkdir()
    world = World(root)
    world.pdf = notebook_pdf()  # type: ignore[assignment]
    return world


def _recording(world: World) -> tuple[MeetingNotebookDelivery, list[str]]:
    service, paths = world.service(), []
    inner = service._stores
    service._stores = lambda workspace: RecordingStore(  # type: ignore[assignment,return-value]
        inner(workspace), paths
    )
    return service, paths


def _standup(world: World, **kwargs: Any) -> NotebookMeetingInput:  # noqa: ANN401
    return world.add(_meeting(STANDUP, series=SERIES, **kwargs))


def _pages(pdf: bytes) -> tuple[list[tuple[float, float]], list[list[tuple[Any, ...]]]]:
    document = pdfium.PdfDocument(pdf)
    try:
        sizes = [tuple(round(v, 3) for v in document[i].get_size()) for i in range(len(document))]
        texts = [
            [(t.text, t.x, t.y, t.font_name.split("+")[-1], t.size) for t in page_texts(page)]
            for page in (document[i] for i in range(len(document)))
        ]
    finally:
        document.close()
    return sizes, texts  # type: ignore[return-value]


# ---- N01: ordinary format, no Field Notes access --------------------------------------------


@pytest.mark.parametrize("notes", ["absent", "present", "invalid", "already_prepended"])
def test_n01_standup_equals_ordinary_and_never_touches_field_notes(
    world: World, notes: str
) -> None:
    body = {
        "absent": None,
        "present": field_notes_pdf(3),
        "invalid": b"%PDF-1.4 not really",
        "already_prepended": field_notes_pdf(3, first_page_text="Meeting Notes"),
    }[notes]
    if body is not None:
        target = world.root / FIELD_NOTES
        target.parent.mkdir(parents=True)
        target.write_bytes(body)
    ordinary = world.add(_meeting("mtg_Ordinary0001", prep=SHORT_PREP))
    standup = _standup(world, prep=SHORT_PREP)
    world.meetings[standup.meeting_id] = replace(standup, title="Synthetic standup")
    service, paths = _recording(world)
    # 45 minutes ahead: the standup no longer waits for anything.
    assert dict(service.run_due(PRINCIPAL).counts) == {"delivered": 2}
    # The recorder does see the store: the NAS copy is there.
    assert "My PA/Notebooks/TBR Meetings/20261204-0945-Synthetic standup.pdf" in paths
    assert not [path for path in paths if "Standup" in path or "Field Notes" in path]
    puts = {name: (folder, pdf) for folder, name, pdf in world.uploader.puts}
    first, second = puts["20261204-0945-Synthetic meeting"], puts["20261204-0945-Synthetic standup"]
    assert first[0] == second[0] == "/TBR/TBR Meetings"
    sizes, texts = _pages(first[1])
    standup_sizes, standup_texts = _pages(second[1])
    assert sizes == standup_sizes == [(PAGE_WIDTH, PAGE_HEIGHT)] * len(sizes)
    assert len(sizes) >= 5  # 4 + detail

    def neutral(pages: list[list[tuple[Any, ...]]]) -> list[list[tuple[Any, ...]]]:
        return [
            [
                (text.replace("standup", "meeting").replace("STANDUP", "MEETING"), *rest)
                for text, *rest in page
            ]
            for page in pages
        ]

    assert neutral(standup_texts) == neutral(texts)
    assert world.row(standup).kind is NotebookDeliveryKind.REGULAR
    assert world.row(standup).page_count == world.row(ordinary).page_count
    assert (
        world.root / "My PA/Notebooks/TBR Meetings/20261204-0945-Synthetic standup.pdf"
    ).exists()
    assert not (world.root / "My PA/Notebooks/TBR Standup").exists()
    if body is not None:
        assert (world.root / FIELD_NOTES).read_bytes() == body


@pytest.mark.parametrize("route", ["preview", "deliver", "recheck"])
def test_n01_the_manual_routes_build_the_ordinary_notebook(world: World, route: str) -> None:
    target = world.root / FIELD_NOTES
    target.parent.mkdir(parents=True)
    target.write_bytes(field_notes_pdf(2))
    standup = _standup(world, prep=SHORT_PREP)
    service, paths = _recording(world)
    if route == "preview":
        built = service.preview(PRINCIPAL, STANDUP)
        assert built is not None and built.kind is NotebookDeliveryKind.REGULAR
        assert built.folder == "/TBR/TBR Meetings" and world.rows == {}
    else:
        outcome = service.deliver_now(PRINCIPAL, STANDUP, recheck=route == "recheck")
        assert (outcome.code, outcome.kind) == ("delivered", NotebookDeliveryKind.REGULAR)
        assert set(world.rows) == {(STANDUP, standup.prep_version_number, outcome.kind)}
    assert not [path for path in paths if "Standup" in path or "Field Notes" in path]


def test_n01_the_self_only_skip_is_unchanged(world: World) -> None:
    _standup(world, emails=("rmf@example.com",))
    assert world.run() == {"skipped_self_only": 1}
    assert world.uploader.puts == []


# ---- N02: a legacy primary, delivered or possible, is kept -----------------------------------


def _legacy(
    meeting: NotebookMeetingInput,
    kind: NotebookDeliveryKind,
    status: NotebookDeliveryStatus,
    reason: str | None,
    **changes: Any,  # noqa: ANN401
) -> NotebookDeliveryRecord:
    delivered = status is NotebookDeliveryStatus.DELIVERED
    at = NOW - timedelta(minutes=20)
    record = NotebookDeliveryRecord(
        meeting_id=meeting.meeting_id,
        prep_version_number=meeting.prep_version_number,
        kind=kind,
        status=status,
        reason_code=reason,
        pdf_sha256="a" * 64,
        page_count=5,
        remote_path="/TBR/TBR Standup/20261204-tbr-standup" if delivered else None,
        attempts=1,
        next_attempt_at=None,
        delivered_at=at if delivered else None,
        created_at=at,
        updated_at=at,
        input_sha256="b" * 64,
        remote_id="doc-legacy" if delivered else None,
        remote_version=0 if delivered else None,
        remote_modified_client="2026-12-04T13:40:00Z" if delivered else None,
    )
    return replace(record, **changes)


def _hold(world: World, record: NotebookDeliveryRecord, code: str) -> None:
    key = (record.meeting_id, record.prep_version_number, record.kind)
    world.rows[key] = record
    assert world.run() == {code: 1}
    service = world.service()
    assert service.deliver_now(PRINCIPAL, record.meeting_id).code == code
    assert service.deliver_now(PRINCIPAL, record.meeting_id, recheck=True).code == code
    assert world.rows == {key: record}  # the legacy row is untouched and nothing is added
    assert world.uploader.puts == [] and world.uploader.stats == []
    assert not (world.root / "My PA").exists()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("newer_prep", [False, True])
def test_n02_a_delivered_standup_notebook_stays_the_primary(
    world: World, kind: NotebookDeliveryKind, newer_prep: bool
) -> None:
    meeting = _standup(world)
    record = _legacy(meeting, kind, NotebookDeliveryStatus.DELIVERED, None)
    if newer_prep:
        world.add(replace(meeting, prep_version_number=2, prep_markdown="## Gaps\n- new\n"))
    _hold(world, record, "legacy_primary")


def test_n02_the_primary_is_kept_when_the_standup_series_was_changed(world: World) -> None:
    """The ledger decides, not the title, the series or a setting."""
    meeting = world.add(_meeting(STANDUP, series=None))
    record = _legacy(
        meeting, NotebookDeliveryKind.STANDUP_COMBINED, NotebookDeliveryStatus.DELIVERED, None
    )
    _hold(world, record, "legacy_primary")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("status", "reason", "changes"),
    [
        (NotebookDeliveryStatus.UPLOADING, "uploading", {}),
        (NotebookDeliveryStatus.FAILED, "timeout", {}),
        (NotebookDeliveryStatus.FAILED, "internal_error", {}),
        (NotebookDeliveryStatus.FAILED, "rmapi_error", {}),
        (NotebookDeliveryStatus.SKIPPED, "has_ink", {"remote_path": "/TBR/TBR Standup/x"}),
        (NotebookDeliveryStatus.SKIPPED, "modified_remote", {"remote_path": "/TBR/TBR Standup/x"}),
        (NotebookDeliveryStatus.SKIPPED, "already_prepended", {}),
        # A harmless-looking row that replaced an earlier one says nothing about it.
        (NotebookDeliveryStatus.FAILED, "check", {"updated_at": NOW - timedelta(minutes=5)}),
        (NotebookDeliveryStatus.SKIPPED, "self_only", {"updated_at": NOW - timedelta(minutes=5)}),
        (NotebookDeliveryStatus.FAILED, "check", {"remote_id": "doc-legacy"}),
    ],
)
def test_n02_a_possible_standup_delivery_is_held_not_duplicated(
    world: World,
    kind: NotebookDeliveryKind,
    status: NotebookDeliveryStatus,
    reason: str,
    changes: dict[str, Any],
) -> None:
    _hold(world, _legacy(_standup(world), kind, status, reason, **changes), "legacy_unresolved")


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (NotebookDeliveryStatus.SKIPPED, "self_only"),
        (NotebookDeliveryStatus.FAILED, "check"),
        (NotebookDeliveryStatus.FAILED, "uploader_unconfigured"),
    ],
)
def test_n02_a_standup_row_that_never_reached_the_cloud_does_not_block(
    world: World, status: NotebookDeliveryStatus, reason: str
) -> None:
    meeting = _standup(world)
    record = _legacy(meeting, NotebookDeliveryKind.STANDUP_COMBINED, status, reason)
    world.rows[(STANDUP, 1, record.kind)] = record
    assert world.run() == {"delivered": 1}
    assert world.rows[(STANDUP, 1, record.kind)] == record
    assert world.row(meeting).kind is NotebookDeliveryKind.REGULAR


def test_n02_an_unreadable_ledger_uploads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_meeting_notebook_delivery import FakeLedger

    def broken(*_args: object) -> tuple[NotebookDeliveryRecord, ...]:
        raise RuntimeError("synthetic")

    _standup(world)
    monkeypatch.setattr(FakeLedger, "standup_deliveries", broken)
    assert world.run() == {"internal_error": 1}
    assert world.uploader.puts == []


def test_n02_one_ordinary_notebook_per_occurrence(world: World) -> None:
    _standup(world)
    assert world.run() == {"delivered": 1}
    assert world.run() == {"unchanged": 1}
    assert len(world.uploader.puts) == 1


# ---- N09: the detail pages keep the brief's meaning ------------------------------------------

_ID: Final = "0123456789abcdef0123456789abcdef"
BRIEF: Final = f"""# Synthetic brief
## Executive summary
- **Alice Example** owns the crane release decision [cmsg_{_ID} | email_Crane release_Alice Example_12/22/26_09:15].
- Bob Sample proposed the sequence [mtg_{_ID}, Coordination meeting, 12/21/26, 14:05].
- Unlabelled source [cmsg_{_ID}] and bare tsk_{_ID} are dropped.
- The [In Person] walk stays [notes: Dana Placeholder, 12/20/26] and [PULSE: schedule 12/19/26].
- Follow [the leveling workbook](https://example.invalid/files/{_ID}).
## Bid comparison
| Bidder | Stated | Owner | Note |
|---|---:|:---:|---|
| Contractor A | $870,000 | Cara Demo | lines total $860,000 [rpt_{_ID} | report_Leveling \\| rev 2_12/18/26] |
| Contractor B | $905,500 | | excludes hoist |
## A deliberately long section heading that names Evi Fictional and the unresolved level seven waterproofing scope confirmation
### A deliberately long sub-heading that names Frank Invented and the outstanding structural steel shop drawing resubmission date
- Heading detail.
# Second part
- Topic history begins.
## Sources
- Constraints Log, worksheet Open, row A12, 12/23/26 [cst_{_ID} | constraint_P000_Crane_pad]
- [cmsg_{_ID}]
"""  # noqa: E501


def _detail(prep: str) -> Iterator[str]:
    pdf = notebook_pdf()
    layout = build_regular_notebook(MEETING, prep, pdf.measure)
    data = pdf.render(layout)
    size = (PAGE_WIDTH, PAGE_HEIGHT)
    expected = 4 + layout.detail_pages
    assert (
        pdf.check(layout, data, data, expected_pages=expected, page_size=size, regular=True) == ()
    )
    for page in _pages(data)[1][2:-2]:
        yield from (text for text, *_ in page)


def _joined(prep: str) -> str:
    return " ".join(" ".join(_detail(prep)).split())


@pytest.mark.parametrize(
    "fact",
    [
        "Alice Example owns the crane release decision [Email from Alice Example at 9:15 AM on 12/22/2026 with subject Crane release].",  # noqa: E501
        "Bob Sample proposed the sequence [Coordination meeting, 12/21/26, 14:05].",
        "The [In Person] walk stays [notes: Dana Placeholder, 12/20/26] and [PULSE: schedule 12/19/26].",  # noqa: E501
        "Follow the leveling workbook.",
        "Bidder: Contractor A; Stated: $870,000; Owner: Cara Demo; "
        "Note: lines total $860,000 [Report Leveling | rev 2 of 12/18/2026]",
        "Bidder: Contractor B; Stated: $905,500; Owner: —; Note: excludes hoist",
        "names Evi Fictional and the unresolved level seven waterproofing scope confirmation",
        "names Frank Invented and the outstanding structural steel shop drawing resubmission date",
        "Second part",
        "Constraints Log, worksheet Open, row A12, 12/23/26 [Constraint P000 Crane pad]",
    ],
)
def test_n09_every_fact_name_table_row_and_citation_is_on_the_detail_pages(fact: str) -> None:
    assert fact in _joined(BRIEF)


def test_n09_no_machine_identifier_or_raw_url_is_visible() -> None:
    pdf = notebook_pdf()
    data = pdf.render(build_regular_notebook(MEETING, BRIEF, pdf.measure))
    shown = " ".join(text for page in _pages(data)[1] for text, *_ in page)
    assert "0123456789" not in shown and "https://" not in shown and "|---" not in shown


def test_n09_a_file_citation_shows_its_name_not_its_address() -> None:
    shown = _joined(
        "## A\n- One [file: https://h.invalid/s/Crane%20Plan.pdf?d=w1]\n"
        "- Two [file: https://h.invalid/s/q | Leveling, p. 3]\n"
    )
    assert "One [File Crane Plan.pdf]" in shown and "Two [File Leveling, p. 3]" in shown
    assert "h.invalid" not in shown


def test_n09_thirty_two_topics_all_survive() -> None:
    topics = "".join(
        f"## Topic {n}\n- Person{n} Fictional decides item {n} by 12/{n % 28 + 1:02d}/26 "
        f"[cmsg_{_ID} | email_Topic {n}_Person{n} Fictional_12/01/26_08:00]\n"
        f"- History {n}: " + "synthetic chronology words " * 12 + f"end{n}.\n"
        for n in range(1, 33)
    )
    shown = _joined(topics)
    for n in range(1, 33):
        assert f"Person{n} Fictional decides item {n} by" in shown
        assert (
            f"[Email from Person{n} Fictional at 8:00 AM on 12/01/2026 with subject Topic {n}]"
            in shown
        )
        assert f"end{n}." in shown


def test_n09_the_rail_stays_a_summary_without_citations() -> None:
    sections = parse_prep(BRIEF)
    rail = rail_sections(sections, notebook_pdf().measure)
    shown = " ".join(line for section in rail for item in section.items for line in item)
    assert "Alice Example owns the crane release decision" in shown
    assert "Email from" not in shown and "0123456789" not in shown


# ---- independent review R01: F1, F4 and F5 ---------------------------------------------------


@pytest.mark.parametrize("mark", ["##", "###"])
def test_review_f1_a_very_tall_heading_continues_on_the_next_page(mark: str) -> None:
    words = [f"word{n}" for n in range(1200)]
    prep = f"## First\n- before\n{mark} {' '.join(words)}\n- after\n"
    pdf = notebook_pdf()
    layout = build_regular_notebook(MEETING, prep, pdf.measure)
    for page in layout.pages[2:-2]:
        body = [op for op in page.operations if isinstance(op, Text) and op.y != 11.127]
        assert min(op.y for op in body) >= 38
    shown = _joined(prep).split()  # also runs the pre-upload checks
    assert [word for word in shown if word.startswith("word")] == words


def test_review_f1_the_pre_upload_check_refuses_text_below_the_page() -> None:
    pdf = notebook_pdf()
    layout = build_regular_notebook(MEETING, SHORT_PREP, pdf.measure)
    detail = layout.pages[2]
    for y in (30.0, -562.0):
        low = replace(detail, operations=(*detail.operations, Text(30, y, "x", Font.BOLD, 8, 0.1)))
        bad = replace(layout, pages=(*layout.pages[:2], low, *layout.pages[3:]))
        data = pdf.render(bad)
        failures = pdf.check(
            bad,
            data,
            data,
            expected_pages=len(bad.pages),
            page_size=(PAGE_WIDTH, PAGE_HEIGHT),
            regular=True,
        )
        assert failures == ("text_below_page",)


def test_review_f4_a_held_meeting_is_logged_once_with_its_id(world: World) -> None:
    meeting = _standup(world)
    record = _legacy(
        meeting, NotebookDeliveryKind.STANDUP_COMBINED, NotebookDeliveryStatus.FAILED, "timeout"
    )
    world.rows[(STANDUP, 1, record.kind)] = record
    service = world.service()
    for _ in range(3):
        assert dict(service.run_due(PRINCIPAL).counts) == {"legacy_unresolved": 1}
    held = [line for line in world.logs if line["event"] == "meeting_notebooks.legacy_unresolved"]
    assert held == [
        {
            "event": "meeting_notebooks.legacy_unresolved",
            "meeting_id": STANDUP,
            "kind": "standup_combined",
        }
    ]


@pytest.mark.parametrize("table", ["| A | B |\n|---|---|\n| 1 | 2 |\n", "| A | B |\n|---|---|\n"])
def test_review_f5_a_bullet_or_heading_under_a_table_ends_it(table: str) -> None:
    sections = parse_prep(f"## T\n{table}- one | two\n### Sub | head\n- end\n")
    items = [(item.kind, item.text) for item in sections[0].items]
    first = ("bullet", "A: 1; B: 2") if "1" in table else ("paragraph", "A; B")
    assert items == [
        first,
        ("bullet", "one | two"),
        ("subheading", "Sub | head"),
        ("bullet", "end"),
    ]


def test_review_f5_a_link_with_a_title_shows_only_its_text() -> None:
    shown = _joined('## A\n- See [Plan](https://h.invalid/x "Crane plan") now\n')
    assert "See Plan now" in shown and "h.invalid" not in shown


def test_review_r02_a_dash_cell_does_not_end_a_table_without_leading_pipes() -> None:
    sections = parse_prep("## T\nA | B\n---|---\n- | none\n1 | 2\n- a bullet | after\n")
    assert [item.text for item in sections[0].items] == [
        "A: -; B: none",
        "A: 1; B: 2",
        "a bullet | after",
    ]


def test_review_r02_quoted_words_in_parentheses_are_not_a_link() -> None:
    shown = _joined('## A\n- [Bob](said: "stop the crane") today\n')
    assert '[Bob](said: "stop the crane") today' in shown


def test_item_keys_in_a_standup_brief_reach_the_signals_reader() -> None:
    """Owner decision 2026-12-26: the brief lists `NN · KEY · title`, so ink can be matched."""
    shown = _joined(
        "## Alice Example: open items\n"
        "- 01 · `TBR-ST-0001` · Pump room ATP review\n"
        "- 02 · `TBR-ST-0002` · Fence permit\n"
    )
    assert "01 · TBR-ST-0001 · Pump room ATP review" in shown
    assert "02 · TBR-ST-0002 · Fence permit" in shown
    rows = read_notebook(
        "## Alice Example \u2014 page 3\n\n"
        "- 01 · `TBR-ST-0001` · Pump room ATP review · **DONE \u2713**\n"
        "- 02 · `TBR-ST-0002` · Fence permit: call Bob again\n"
    ).rows
    assert [(row.item_key, row.member, row.done) for row in rows] == [
        ("TBR-ST-0001", "Alice Example", True),
        ("TBR-ST-0002", "Alice Example", False),
    ]

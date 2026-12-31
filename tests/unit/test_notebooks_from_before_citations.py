"""Notebooks made before 2026-12-31 under the code that words citations anew.

The two PDFs and what the ledger said of them were made by main 73668b25e from invented preps:
one in the ordinary layout, one with layout codes, both with a tag in the replaced words. An
install changes what would be drawn; what was delivered stays as it is.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pypdfium2 as pdfium
import pytest

from my_pa.contracts.ports import (
    NotebookDeliveryStatus,
    NotebookMeetingInput,
    RemoteDocument,
)
from my_pa.domain.meeting.notebook_edition import EditionState
from my_pa.infrastructure.meeting_notebooks import render
from tests.meeting_notebook_fixtures import notebook_pdf, required_notebook_fonts
from tests.unit.test_meeting_notebook_delivery import SERIES, World, _meeting
from tests.unit.test_meeting_notebook_editions import MINUTE, occurrence
from tests.unit.test_meeting_notebook_editions import World as Editions
from tests.unit.test_notebook_admission import PIN, Coded

BEFORE: Final = Path(__file__).parents[1] / "fixtures" / "notebooks_before_citations"
FACTS: Final[dict[str, dict[str, Any]]] = json.loads((BEFORE / "facts.json").read_text())
NEW_WORDS: Final = "Email from Alice Example at 9:15 AM on 12/03/2026 with subject Crane plan"
THEIRS: Final = RemoteDocument("doc-before", 0, "2026-12-04T13:00:00Z")


@pytest.fixture(params=sorted(FACTS))
def name(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _world(root: Path, name: str, **given: str) -> tuple[World, NotebookMeetingInput]:
    root.mkdir()
    world = World(root, **given)  # type: ignore[arg-type]
    world.pdf = notebook_pdf()  # type: ignore[assignment]
    meeting = replace(
        _meeting(prep=FACTS[name]["prep"], series=SERIES),
        prep_brief_sha256=FACTS[name]["brief_sha256"],
    )
    return world, world.add(meeting)


def _delivered_before(tmp_path: Path, name: str, **given: str) -> tuple[World, Any]:
    """The world after main delivered it: its row, and its document in the cloud."""
    made, meeting = _world(tmp_path / "row", name)
    assert made.run() == {"delivered": 1}
    facts, ours = FACTS[name], made.row(meeting)
    world, meeting = _world(tmp_path / "world", name, **given)
    row = replace(
        ours,
        input_sha256=facts["input_sha256"],
        pdf_sha256=facts["pdf_sha256"],
        remote_path=facts["remote_path"],
        remote_id=THEIRS.document_id,
        remote_version=THEIRS.version,
        remote_modified_client=THEIRS.modified_client,
    )
    world.rows[(row.meeting_id, row.prep_version_number, row.kind)] = row
    world.uploader.docs[facts["remote_path"]] = THEIRS
    return world, meeting


def _said(pdf: bytes) -> str:
    document = pdfium.PdfDocument(pdf)
    try:
        pages = [page.get_textpage().get_text_range() for page in document]
    finally:
        document.close()
    return " ".join(" ".join(pages).split())


def test_the_samples_are_what_the_ledger_says_and_would_be_drawn_otherwise_now(
    tmp_path: Path, name: str
) -> None:
    sample = base64.b64decode((BEFORE / f"{name}.pdf.b64").read_bytes())
    assert hashlib.sha256(sample).hexdigest() == FACTS[name]["pdf_sha256"]
    world, meeting = _world(tmp_path / "w", name)
    built = world.service().build(meeting)
    assert built.failures == () and built.fallback is None
    # Without this the other tests here would prove nothing.
    assert built.sha256 != FACTS[name]["pdf_sha256"]
    said = _said(built.pdf)
    assert NEW_WORDS in said and "email_" not in said


@pytest.mark.parametrize("series", ["", SERIES], ids=["any", "standup"])
def test_a_delivered_notebook_is_not_drawn_sent_or_marked_again(
    tmp_path: Path, name: str, series: str
) -> None:
    world, meeting = _delivered_before(tmp_path, name, keep_series_id=series)
    rows = dict(world.rows)
    for _ in range(3):
        world.now += timedelta(minutes=1)
        assert world.run() == {"unchanged": 1}
    # The same prep handed in once more is still the same notebook.
    world.add(replace(meeting, prep_version_number=meeting.prep_version_number + 1))
    assert world.run() == {"unchanged": 1}
    assert world.rows.items() >= rows.items() and world.uploader.puts == []
    assert world.uploader.docs == {FACTS[name]["remote_path"]: THEIRS}
    assert not list((tmp_path / "world").rglob("*.pdf"))


def test_an_upload_that_the_install_cut_short_is_never_written_over(
    tmp_path: Path, name: str
) -> None:
    """It landed, and nobody recorded that: the document stays, and the row says it is held."""
    world, meeting = _delivered_before(tmp_path, name)
    ((key, row),) = world.rows.items()
    world.rows[key] = replace(
        row,
        status=NotebookDeliveryStatus.UPLOADING,
        remote_id=None,
        remote_version=None,
        remote_modified_client=None,
        delivered_at=None,
        updated_at=world.now - timedelta(hours=1),
    )
    world.run()
    assert world.uploader.puts == [] and world.uploader.docs[row.remote_path or ""] == THEIRS
    held = world.row(meeting)
    assert (held.status, held.reason_code) == (NotebookDeliveryStatus.SKIPPED, "modified_remote")


def test_one_that_waited_for_its_upload_goes_out_once_in_the_new_words(
    tmp_path: Path, name: str
) -> None:
    world, meeting = _delivered_before(tmp_path, name)
    ((key, row),) = world.rows.items()
    world.uploader.docs.clear()
    world.rows[key] = replace(
        row,
        status=NotebookDeliveryStatus.FAILED,
        reason_code="rmapi_error",
        attempts=1,
        next_attempt_at=world.now - timedelta(minutes=1),
        remote_path=None,
        remote_id=None,
        remote_version=None,
        remote_modified_client=None,
        delivered_at=None,
    )
    assert world.run() == {"delivered": 1}
    assert world.run() == {"unchanged": 1}
    ((_, _, pdf),) = world.uploader.puts
    assert hashlib.sha256(pdf).hexdigest() == world.row(meeting).pdf_sha256
    assert world.row(meeting).pdf_sha256 != FACTS[name]["pdf_sha256"]


# ---- the immutable editions of the prep service ------------------------------------------


def _redrawn(world: Editions) -> None:
    """From here on every notebook would have other bytes, as after an install."""
    drawn = world.pdf.render
    world.pdf.render = (  # type: ignore[method-assign]
        lambda layout, *, page_size=None: drawn(layout, page_size=page_size) + b" anew"
    )
    world.restart()


@pytest.mark.parametrize("coded", [False, True], ids=["plain", "coded"])
def test_a_sent_edition_stays_as_it_is_whatever_draws_now(coded: bool) -> None:
    world: Editions = Coded() if coded else Editions()
    if isinstance(world, Coded):
        world.store.put(world.seen())
        assert world.tick() == {"confirmed": 1}
    else:
        world.delivered(occurrence())
    sent, cloud = world.edition(), len(world.cloud.calls)
    if isinstance(world, Coded):
        world.installed = replace(PIN, renderer_sha256="c" * 64)
    _redrawn(world)
    for _ in range(4):
        world.tick(20 * MINUTE)
    now = world.edition()
    assert (now.state, now.pdf_sha256, now.name) == (
        EditionState.CONFIRMED,
        sent.pdf_sha256,
        sent.name,
    )
    assert len(world.store.rows) == 1 and len(world.cloud.calls) == cloud


def test_a_coded_edition_that_waits_is_held_until_the_new_layout_is_accepted() -> None:
    world = Coded()
    world.installed = replace(PIN, renderer_sha256="c" * 64)
    world.store.put(world.seen())
    world.tick()
    assert (world.edition().state, world.cloud.calls) == (EditionState.HELD, [])
    assert str(world.edition().reason).endswith("another_renderer_sha256")
    world.settings = replace(world.settings, layout=world.installed)
    world.job.update(renderer_sha256="c" * 64)  # `binding_of` takes it from the setting
    world.restart()
    world.tick(MINUTE)
    assert world.edition().state is EditionState.CONFIRMED and len(world.cloud.calls) == 1


def test_the_accepted_layout_covers_the_words_of_the_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    before = render.layout_identity(required_notebook_fonts())
    other = tmp_path / "citation.py"
    other.write_text("# other words\n")
    monkeypatch.setattr(render.citation, "__file__", str(other))
    after = render.layout_identity(required_notebook_fonts())
    assert after.renderer_sha256 != before.renderer_sha256
    assert after.template_sha256 == before.template_sha256

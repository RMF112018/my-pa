"""MPI-DDEP D3 R02B, N09: what can be read in the rendered editions.

Real pages with the real renderer and its fonts, read back with pdfium and compared with
the prep that they were built from. Every test skips, saying so, without DejaVu Sans.
Everything in the preps is invented.
"""

from __future__ import annotations

import re

import pypdfium2 as pdfium
import pytest

from my_pa.domain.meeting.notebook import (
    PAGE_HEIGHT,
    PAGE_WIDTH,
    NotebookLayout,
    parse_prep,
    plain_text,
)
from my_pa.domain.meeting.notebook_edition import (
    EditionPhase,
    Occurrence,
    build_edition,
    candidate_names,
    compare_preps,
)
from my_pa.infrastructure.meeting_notebooks.render import NotebookPdf, page_texts
from tests.meeting_notebook_fixtures import notebook_pdf
from tests.unit.test_meeting_notebook_editions import World, occurrence

TITLE = (
    "Synthetic owner, architect and contractor coordination of the north tower envelope, "
    "vertical transport, long lead equipment and closeout documents"
)
_KEY = re.compile(r"\b(?:cmsg|doc|item|pul|task|entity|transcript|mtg)_[A-Za-z0-9]{6,}")


def big_prep(*, changed: bool = False) -> str:
    """32 topics with an owner, a date and a citation each, a table and a history."""
    amount = 870 if changed else 750
    lines = ["## Questions to raise"]
    for n in range(1, 33):
        day = 12 + n % 15 + (3 if changed and n % 8 == 0 else 0)
        lines.append(
            f"- **Topic {n}:** Owner{n:02d} confirms package P{n:02d} at ${amount + n}k"
            f" by 01/{day:02d}/27 [cmsg_{n:08x} | email_Owner{n:02d}_Pat_01/{1 + n % 9:02d}/27]"
            if n % 8 == 0
            else f"- **Topic {n}:** Owner{n:02d} confirms package P{n:02d} at ${900 + n}k"
            f" by 01/{12 + n % 15:02d}/27"
            f" [cmsg_{n:08x} | email_Owner{n:02d}_Pat_01/{1 + n % 9:02d}/27]"
        )
    lines += [
        "",
        "## Commitments",
        "| Item | Owner | Due |",
        "|---|---|---|",
        f"| Hoist certificate | Alice Crane | 01/{'22' if changed else '15'}/27 |",
        "| Curtain wall mockup report | Evan Bode | 01/19/27 |",
        "",
        "## History",
        "- 12/14/26: the group agreed to split package B [mtg_0000aaaa | notes_Weekly_12/14/26]",
        "- 12/21/26: package B was awarded to Bode [mtg_0000bbbb | notes_Weekly_12/21/26]",
    ]
    if changed:
        study = "[file: https://example.com/h.pdf | Hoist study.pdf]"
        lines.append(f"- 01/08/27: Crane asked for a second hoist {study}")
    return "\n".join(lines) + "\n"


def pages(pdf: bytes) -> list[str]:
    document = pdfium.PdfDocument(pdf)
    try:
        return [
            " ".join(t.text for t in page_texts(document[index])) for index in range(len(document))
        ]
    finally:
        document.close()


def squeezed(text: str) -> str:
    """Without spaces: a wrapped line and a table cell join their words differently."""
    return "".join(text.split())


def check(renderer: NotebookPdf, layout: NotebookLayout, pdf: bytes) -> tuple[str, ...]:
    return renderer.check(
        layout,
        pdf,
        pdf,
        expected_pages=4 + layout.detail_pages,
        page_size=(PAGE_WIDTH, PAGE_HEIGHT),
        regular=True,
    )


def built(
    seen: Occurrence, old: Occurrence | None = None
) -> tuple[NotebookPdf, NotebookLayout, bytes]:
    renderer = notebook_pdf()
    phase = EditionPhase.PRIMARY if old is None else EditionPhase.UPDATE
    name = candidate_names(seen.meeting, phase, seen.prep_recorded_at, "ned_0")[0]
    parent = None
    if old is not None:
        parent = World().delivered(old)
    layout = build_edition(
        seen,
        phase,
        name,
        renderer.measure,
        changes=None if old is None else compare_preps(old.prep_markdown, seen.prep_markdown),
        parent=parent,
    )
    return renderer, layout, renderer.render(layout)


def test_n09_every_item_and_citation_of_a_long_prep_can_be_read() -> None:
    prep = big_prep()
    renderer, layout, pdf = built(occurrence(title=TITLE, prep=prep))
    assert check(renderer, layout, pdf) == ()
    text = squeezed(" ".join(pages(pdf)[2:]))
    for n in range(1, 33):
        assert f"Owner{n:02d}confirmspackageP{n:02d}" in text
        said = f"[Email from Pat on 01/{1 + n % 9:02d}/2027 with subject Owner{n:02d}]"
        assert squeezed(said) in text
    for section in parse_prep(prep, citations=True):
        for item in section.items:
            for part in plain_text(item.text).split(" | "):
                assert squeezed(part) in text, part
    assert squeezed("[Notes from the meeting Weekly on 12/14/2026]") in text
    assert not _KEY.search(" ".join(pages(pdf)))


def test_n09_every_changed_item_can_be_read_with_both_values() -> None:
    old = occurrence(title=TITLE, prep=big_prep())
    new = occurrence(title=TITLE, prep=big_prep(changed=True), prep_version=2)
    renderer, layout, pdf = built(new, old)
    assert check(renderer, layout, pdf) == ()
    whole = pages(pdf)
    text = squeezed(" ".join(whole[2:]))
    changes = compare_preps(old.prep_markdown, new.prep_markdown).items
    assert [bool(c.old) + 2 * bool(c.new) for c in changes].count(3) == 5
    for n in (8, 16, 24, 32):
        for word, amount, day in (("Now:", 870, 15), ("Was:", 750, 12)):
            assert (
                squeezed(
                    f"{word} Topic {n}: Owner{n:02d} confirms package P{n:02d} at ${amount + n}k by"
                    f" 01/{day + n % 15:02d}/27"
                    f" [Email from Pat on 01/{1 + n % 9:02d}/2027 with subject Owner{n:02d}]"
                )
                in text
            )
    assert squeezed("Crane asked for a second hoist [File Hoist study.pdf]") in text
    for word, day in (("Now:", 22), ("Was:", 15)):
        row = f"{word} Item: Hoist certificate; Owner: Alice Crane; Due: 01/{day}/27"
        assert squeezed(row) in text
    assert "Topic7:" not in text  # unchanged
    assert squeezed(TITLE) in text
    assert squeezed("That notebook and your notes in it are unchanged.") in text
    assert not _KEY.search(" ".join(whole))
    assert squeezed("Prep Update \u2013 4:14 AM: Synthetic owner") in squeezed(whole[0])


@pytest.mark.parametrize("prep", [None, "## A\n- one\n", big_prep()])
def test_the_primary_is_the_ordinary_notebook_to_the_byte(prep: str | None) -> None:
    from dataclasses import replace

    from my_pa.domain.meeting.notebook import build_regular_notebook

    seen = occurrence(prep=prep)
    renderer, layout, pdf = built(seen)
    today = build_regular_notebook(seen.meeting, prep, renderer.measure)
    assert pdf == renderer.render(replace(today, name=layout.name))


def test_the_name_tells_the_two_apart() -> None:
    seen = occurrence(title=TITLE)
    primary = candidate_names(seen.meeting, EditionPhase.PRIMARY, seen.prep_recorded_at, "x")[0]
    update = candidate_names(seen.meeting, EditionPhase.UPDATE, seen.prep_recorded_at, "x")[0]
    assert update.endswith("Prep Update 01-11 0407")
    assert not primary.endswith("0407")

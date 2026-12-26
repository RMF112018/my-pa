"""Synthetic inputs for the WP-RMNB meeting notebook tests. No real meeting content.

Three prep bodies (AC-N1): none (the spec's fallback page), a short one, and a
long one that runs to several Prep Detail pages. A synthetic Field Notes PDF
builder for the standup tests, at the size the real ones measured (514 x 685).
And `notebook_fonts()`, which finds DejaVu Sans or skips the calling test with
the reason stated.
"""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime
from typing import Final

import pytest

from my_pa.domain.meeting.notebook import NotebookMeeting
from my_pa.infrastructure.meeting_notebooks.render import FontFiles, NotebookPdf, locate_fonts

__all__ = [
    "LONG_PREP",
    "MEETING",
    "SHORT_PREP",
    "field_notes_pdf",
    "notebook_fonts",
    "notebook_pdf",
    "required_notebook_fonts",
]

MEETING: Final = NotebookMeeting(
    meeting_id="mtg_Synthetic0001",
    title="[In Person] Synthetic Coordination - Example Builders & Partners - Riverside Phase 2",
    start_at=datetime(2026, 12, 4, 20, 30, tzinfo=UTC),
    end_at=datetime(2026, 12, 4, 21, 30, tzinfo=UTC),
    timezone_name="America/New_York",
)

SHORT_PREP: Final = """# Synthetic Coordination prep
## Purpose
- Align the synthetic team on next week's work.
## Meeting goal
- Agree the **sequence** for the east wing pour.
## Questions to raise
- Can the example crane be released by Friday? [cmsg_0123456789abcdef]
- Who owns the punch list for level 3?
## Waiting on me
- Send the revised synthetic budget.
## Sources
- [notes: synthetic source line that reads as a source]
"""


def _long_prep() -> str:
    lines = [
        "# Long synthetic prep",
        "Opening paragraph with **bold** words, `code` and *emphasis*. [PULSE: tag]",
        "## Purpose",
        "- Purpose bullet that the rail never shows.",
        "## Recent developments",
    ]
    lines += [
        f"- Development {n}: synthetic progress note number {n} with enough words to wrap "
        "across the rail column and the detail page width as well."
        for n in range(1, 31)
    ]
    lines += ["### Sub-heading inside developments", "  - Nested synthetic bullet, level one"]
    lines += ["    - Deeper nested synthetic bullet, level two"]
    lines += ["## Questions to raise"]
    lines += [
        "- A very long synthetic question that keeps going well beyond one hundred and five "
        "characters so that the rail has to cut it (with a parenthetical that is never closed "
        "before the cut point) and add an ellipsis."
    ]
    lines += [f"- Question {n} about synthetic item {n}?" for n in range(2, 12)]
    lines += ["## Decisions to bring back"]
    lines += [f"- Decision {n} for the synthetic owner." for n in range(1, 9)]
    lines += ["## Gaps", "- A gap the rail skips.", "## Project status (PULSE)", "- PULSE line."]
    lines += ["## Unlisted section", "Paragraph in an unlisted section, after the listed ones."]
    lines += [f"Paragraph {n}: " + "synthetic words " * 40 for n in range(1, 6)]
    lines += ["## Sources", "- mtg_ABCDEFGH12345678 a source with its id dropped"]
    return "\n".join(lines) + "\n"


LONG_PREP: Final = _long_prep()


def notebook_fonts() -> FontFiles:
    """DejaVu Sans and Bold, or skip: `MY_PA_MEETING_NOTEBOOKS_FONT_DIR`, then the usual places."""
    fonts = locate_fonts(os.environ.get("MY_PA_MEETING_NOTEBOOKS_FONT_DIR") or None)
    if fonts is None:
        pytest.skip(
            "DejaVuSans.ttf and DejaVuSans-Bold.ttf are absent (install fonts-dejavu-core "
            "or set MY_PA_MEETING_NOTEBOOKS_FONT_DIR); the renderer cannot be exercised"
        )
    return fonts


def required_notebook_fonts() -> FontFiles:
    """DejaVu Sans and Bold, or FAIL (never skip): WP-RMNT-2's write tests.

    Those tests carry the `--force` and ink guards; a run without the fonts
    must not pass silently with all of them skipped. Set
    `MY_PA_MEETING_NOTEBOOKS_FONT_DIR` or install fonts-dejavu-core.
    """
    fonts = locate_fonts(os.environ.get("MY_PA_MEETING_NOTEBOOKS_FONT_DIR") or None)
    if fonts is None:
        pytest.fail(
            "DejaVuSans.ttf and DejaVuSans-Bold.ttf are absent: the notebook write tests "
            "need them (install fonts-dejavu-core or set MY_PA_MEETING_NOTEBOOKS_FONT_DIR)"
        )
    return fonts


def notebook_pdf() -> NotebookPdf:
    return NotebookPdf(notebook_fonts())


def field_notes_pdf(
    pages: int = 3,
    *,
    size: tuple[float, float] = (514.0, 685.0),
    first_page_text: str | None = None,
    odd_sizes: dict[int, tuple[float, float]] | None = None,
) -> bytes:
    """A synthetic "TBR Standup Field Notes" PDF (Helvetica; it is not ours to render)."""
    from reportlab.pdfgen import canvas  # the test builds a foreign PDF with the same library

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=size, invariant=1)
    pdf.setTitle("TBR Standup Field Notes")
    pdf.setAuthor("Synthetic Field Notes Bot")
    pdf.setSubject("Synthetic standup field notes")
    for index in range(pages):
        page_size = (odd_sizes or {}).get(index, size)
        pdf.setPageSize(page_size)
        pdf.setFont("Helvetica-Bold", 16)
        if index == 0 and first_page_text is not None:
            pdf.drawString(24, size[1] - 30, first_page_text)
            pdf.setFont("Helvetica", 11)
            pdf.drawString(290, size[1] - 70, "Meeting Prep")
        else:
            pdf.drawString(24, size[1] - 30, "TBR Standup Field Notes")
        pdf.setFont("Helvetica", 11)
        pdf.drawString(24, size[1] - 60, f"Synthetic member {index + 1}")
        pdf.rect(24, 100, 200, 40)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()

"""MPI-DDEP: a brief with layout codes, checked before its prep may be written.

`check_layout` does for the composer what the notebook step does later: every rule of the
contract (`check_brief`), then the real pages with the installed renderer. A brief that would
be held there is refused here, while it can still be written again from the same evidence. It
says nothing of the facts: sources, coverage and closures are checked elsewhere, as for every
brief, and nothing here relaxes them.

It also joins the research to the pages. The composer names the section of every topic that
was answered (`sections`); one without its section is refused. What a brief says of open items
is no matter of its layout: `brief_items` checks that, of every brief.

`check_handoff` takes the result for exactly these bytes, or refuses a brief with codes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from my_pa.application.meeting_notebook_delivery import NotebookPdfPort
from my_pa.domain.meeting.notebook import PAGE_HEIGHT, PAGE_WIDTH, NotebookMeeting
from my_pa.domain.meeting.notebook_binding import NO_LAYOUT_IDENTITY, LayoutIdentity
from my_pa.domain.meeting.notebook_enriched import (
    CONTRACT,
    ContentHoldError,
    build_coded_notebook,
    check_brief,
)

__all__ = ["LayoutCheck", "check_layout"]


@dataclass(frozen=True, slots=True)
class LayoutCheck:
    """`reasons` is empty when the brief can be laid out as it asks. Never an approval."""

    brief_sha256: str
    reasons: tuple[str, ...]
    #: Which topic, with which claims, is on which page: ids, digests and numbers.
    record: Mapping[str, object] = field(default_factory=dict)


def check_layout(
    body: bytes,
    meeting: NotebookMeeting,
    pdf: NotebookPdfPort,
    *,
    pinned: LayoutIdentity | None,
    installed: LayoutIdentity | None,
    topics: Collection[str],
    sections: Mapping[str, str],
    claims: Sequence[Mapping[str, Any]] = (),
) -> LayoutCheck:
    """`topics`: those the synthesis answered. `sections`: the heading of each in the brief."""
    digest = hashlib.sha256(body).hexdigest()
    if pinned is None or installed is None or pinned != installed:
        return LayoutCheck(digest, (NO_LAYOUT_IDENTITY,))
    try:
        text = body.decode()
        check_brief(text, meeting.title)
        layout = build_coded_notebook(meeting, text, pdf.measure, brief_sha256=digest)
    except UnicodeDecodeError:
        return LayoutCheck(digest, ("brief_not_utf8",))
    except ContentHoldError as held:
        return LayoutCheck(digest, (held.code,))
    data = pdf.render(layout)
    failures = pdf.check(
        layout,
        data,
        data,
        expected_pages=4 + layout.detail_pages,
        page_size=(PAGE_WIDTH, PAGE_HEIGHT),
        regular=True,
    )
    reasons = [f"check_{code}" for code in failures]
    reasons += ["degraded"] if layout.warnings else []
    pages = dict(layout.section_pages)
    for topic in sorted(topics):
        if topic not in sections:
            reasons.append(f"topic_without_a_section:{topic}")
        elif sections[topic] not in pages:
            reasons.append(f"section_not_in_the_brief:{topic}")
    reasons += [f"section_of_no_answered_topic:{t}" for t in sorted(sections.keys() - set(topics))]
    if reasons:
        return LayoutCheck(digest, tuple(reasons))
    record = {
        "contract": CONTRACT,
        "brief_sha256": digest,
        "template_sha256": installed.template_sha256,
        "renderer_sha256": installed.renderer_sha256,
        "topics": [
            {
                "topic_id": topic,
                "section_sha256": hashlib.sha256(sections[topic].encode()).hexdigest(),
                "page": pages[sections[topic]],
                "claim_ids": sorted(c["claim_id"] for c in claims if c["topic_id"] == topic),
            }
            for topic in sorted(topics)
        ],
        "pages": len(layout.pages),
        "status": "laid_out_not_approved",
    }
    return LayoutCheck(digest, (), record)

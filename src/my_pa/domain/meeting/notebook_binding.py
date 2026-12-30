"""Which prep a coded notebook may be built from, and what its layout leaves behind.

MPI-DDEP, for the immutable editions only. Pure: no I/O.

* `PrepBinding` names one stored prep version by everything that can differ: the Meeting, the
  version, the run, the brief that the run sent, the text as stored, and the template and the
  renderer. What was **expected** comes from the job that wrote the prep and from the pinned
  layout; what is **observed** is read again from the store and from the installed files.
  Neither is ever filled in from the other.
* `admitted_brief` compares the two and gives the brief without the server's last line. Any
  difference is a `ContentHoldError`: there is no notebook in another layout instead.
* `layout_receipt` says what was built from what. It never says that a notebook is ready.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Final

from my_pa.domain.meeting.notebook import NotebookLayout
from my_pa.domain.meeting.notebook_enriched import (
    CONTRACT,
    NOT_THE_BRIEF_SENT,
    Brief,
    ContentHoldError,
    own_text,
)

__all__ = [
    "LAYOUT_PREFIX",
    "NO_LAYOUT_IDENTITY",
    "LayoutIdentity",
    "PrepBinding",
    "admitted_brief",
    "layout_receipt",
]

#: How the reason of an edition begins that is held for its layout.
LAYOUT_PREFIX: Final = "layout_"
#: This process cannot say which template and renderer it has, or none was pinned.
NO_LAYOUT_IDENTITY: Final = "no_layout_identity"
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class LayoutIdentity:
    """Digests of the installed page template, and of the renderer with its fonts."""

    template_sha256: str
    renderer_sha256: str


@dataclass(frozen=True, slots=True)
class PrepBinding:
    meeting_id: str
    version_number: int
    prep_version_id: str | None
    prep_run_id: str | None
    #: The brief as its run sent it, and the whole text as stored: two different digests.
    brief_sha256: str | None
    stored_body_sha256: str | None
    template_sha256: str
    renderer_sha256: str


def admitted_brief(expected: PrepBinding, observed: PrepBinding, body: str) -> str:
    """The brief of exactly the prep that is expected, or a `ContentHoldError`."""
    for each in fields(PrepBinding):
        wanted, found = getattr(expected, each.name), getattr(observed, each.name)
        good = found >= 1 if isinstance(found, int) else bool(found)
        if each.name.endswith("sha256"):
            good = found is not None and _DIGEST.fullmatch(found) is not None
        if not good or wanted != found:
            raise ContentHoldError(f"another_{each.name}")
    if hashlib.sha256(body.encode()).hexdigest() != observed.stored_body_sha256:
        raise ContentHoldError(NOT_THE_BRIEF_SENT)
    return own_text(body, observed.brief_sha256)


def layout_receipt(
    binding: PrepBinding, brief: Brief, layout: NotebookLayout, pdf: bytes, seconds: float
) -> Mapping[str, object]:
    """What was built from what: ids, digests, counts and page numbers, and no text.

    A section is named by the digest of its heading, in the order of the brief.
    """
    pages = dict(layout.section_pages)
    return {
        "contract": CONTRACT,
        **{each.name: getattr(binding, each.name) for each in fields(PrepBinding)},
        "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
        "pdf_bytes": len(pdf),
        "page_count": len(layout.pages),
        "sections": [
            [hashlib.sha256(name.encode()).hexdigest(), page] for name, page in layout.section_pages
        ],
        "topic_pages": [pages[topic.target] for topic in brief.topics],
        "blocks": dict(sorted(Counter(block.kind for block in brief.blocks).items())),
        "table_rows": sum(len(block.rows) - 1 for block in brief.blocks if block.rows),
        "warnings": sorted(set(layout.warnings)),
        "seconds": round(seconds, 3),
        "status": "degraded_hold" if layout.warnings else "isolated_render_only",
    }

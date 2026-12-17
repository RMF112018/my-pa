"""The extraction child's heartbeat and recognition journal (WP-PDI-20d B).

The parent (`isolated`) kills a child only when its heartbeats stop for a
stall window (or at a generous absolute ceiling), never on a blanket clock. The
child beats on a pipe the parent passed it: at every page stage (its text,
plan, render or decode: `stage`), before and after every recognition and, from
the progress-monitored engine (`libtesseract`), whenever a recognition
advances (at most once per `EVERY_SECONDS`). Each beat's byte says whether a
recognition is running (`RECOGNITION`) or other work (`WORK`): the parent
applies the OCR stall window to the first, the longer work stall window to the
second. Every journal also carries the window allowance used so far, so a
stopped child's OCR is still charged to the pass.

At each page stage the journal names the page (`kind: page`): a child stopped
outside a recognition resumes from that page, read fresh.

Before each recognition the child also writes its page's `PageProgress` to a
journal file (atomically, in its private scratch directory) with that region
named as `stalled` and counted as read, and removes it when the recognition
returns. A journal the parent finds after it stopped the child (or the child
crashed in native code) is the page's progress up to the region that never
returned: resumed by a later child, which splits that region instead of reading
it again whole, so a hang always moves the page forward and drops nothing.

Process-wide by design: one child extracts one document window, single
threaded. Outside a child (tests, in-process extraction) nothing is installed
and every call is a no-op.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import PageProgress, PassAllowance

__all__ = [
    "EVERY_SECONDS",
    "JOURNAL_NAME",
    "RECOGNITION",
    "WORK",
    "Heartbeat",
    "after",
    "beat",
    "before",
    "install",
    "stage",
    "total",
]

#: At most one beat a second: a monitored recognition reports every text line.
EVERY_SECONDS: Final = 1.0
#: The beat's byte names what the child is doing, so the parent applies the
#: right stall window: a recognition (`RECOGNITION`) or any other work.
RECOGNITION: Final = b"o"
WORK: Final = b"w"
JOURNAL_NAME: Final = "journal.json"


class Heartbeat:
    """Beats on `descriptor`; journals in `directory` (module docstring)."""

    def __init__(
        self,
        descriptor: int,
        directory: Path,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._descriptor = descriptor
        self._directory = directory
        self._clock = clock
        self._last: float | None = None
        self._mode = WORK
        self._page: int | None = None
        self.total: int | None = None
        self.allowance: PassAllowance | None = None

    def beat(self, *, force: bool = False) -> None:
        now = self._clock()
        if not force and self._last is not None and now - self._last < EVERY_SECONDS:
            return
        self._last = now
        with contextlib.suppress(OSError):
            os.write(self._descriptor, self._mode)

    def _journal(self, document: dict[str, object]) -> None:
        if self.allowance is not None:
            document["used"] = [self.allowance.used_pages, self.allowance.used_ocr_pages]
        data = json.dumps(document, separators=(",", ":")).encode("utf-8")
        staging = self._directory / f"{JOURNAL_NAME}.part"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(staging, flags, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        staging.replace(self._directory / JOURNAL_NAME)

    def stage(self, page: int) -> None:
        """Work outside any recognition on `page` (its text, plan, render, decode)."""
        self._page = page
        self._mode = WORK
        self._journal({"kind": "page", "total": self.total, "page": page})
        self.beat(force=True)

    def before(self, progress: PageProgress) -> None:
        self._page = progress.page
        self._mode = RECOGNITION
        self._journal({"kind": "region", "total": self.total, "progress": progress.to_json()})
        self.beat(force=True)

    def after(self) -> None:
        if self._page is not None:
            self.stage(self._page)
        else:
            self._mode = WORK
            (self._directory / JOURNAL_NAME).unlink(missing_ok=True)
            self.beat(force=True)


_current: Heartbeat | None = None


def install(heartbeat: Heartbeat | None) -> None:
    global _current
    _current = heartbeat


def beat() -> None:
    if _current is not None:
        _current.beat()


def total(pages: int | None, allowance: PassAllowance | None = None) -> None:
    """The window's page count and allowance, carried by every journal."""
    if _current is not None:
        _current.total = pages
        _current.allowance = allowance


def stage(page: int) -> None:
    if _current is not None:
        _current.stage(page)


def before(progress: PageProgress) -> None:
    if _current is not None:
        _current.before(progress)


def after() -> None:
    if _current is not None:
        _current.after()

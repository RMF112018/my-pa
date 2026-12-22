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

Every page journal carries the child's peak address space (`vm_peak`, Linux
`VmPeak`), rewritten after each render or decode (`measure`) and after each
recognition (`after`), so the last journal before a crash is near the peak
(WP-PDI-20d corrective 4: the parent reads it to tell a failed allocation from
the page's own fault).

When the window's pages are done the journal says so (`kind: done`, WP-PDI-20d
corrective 3), before the result is written and before any native teardown
(`release`: a pdfium document is closed only after the result is written), so a
crash in teardown never strikes the last page read.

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
    "clear",
    "done",
    "install",
    "measure",
    "release",
    "stage",
    "teardown",
    "total",
    "vm_peak_bytes",
]

#: At most one beat a second: a monitored recognition reports every text line.
EVERY_SECONDS: Final = 1.0
#: The beat's byte names what the child is doing, so the parent applies the
#: right stall window: a recognition (`RECOGNITION`) or any other work.
RECOGNITION: Final = b"o"
WORK: Final = b"w"
JOURNAL_NAME: Final = "journal.json"
#: Linux: the process's peak virtual size (`VmPeak`), journalled with each page stage.
_STATUS: Final = Path("/proc/self/status")


def vm_peak_bytes() -> int | None:
    """This process's peak address space in bytes (Linux `VmPeak`), else `None`."""
    try:
        with _STATUS.open("rb") as handle:
            for line in handle:
                if line.startswith(b"VmPeak:"):
                    fields = line.split()
                    return int(fields[1]) * 1024 if len(fields) >= 2 else None
    except (OSError, ValueError):
        return None
    return None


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
        #: Native teardown run only after the result is written (`release`).
        self.teardowns: list[Callable[[], object]] = []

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
        document: dict[str, object] = {"kind": "page", "total": self.total, "page": page}
        peak = vm_peak_bytes()
        if peak is not None:
            document["vm_peak"] = peak
        self._journal(document)
        self.beat(force=True)

    def measure(self) -> None:
        """After a render or decode: the page's journal again, with the peak it reached."""
        if self._page is not None and self._mode == WORK:
            self.stage(self._page)

    def done(self) -> None:
        """The window's pages are done: a death from here on is no page's (`kind: done`)."""
        self._page = None
        self._mode = WORK
        self._journal({"kind": "done", "total": self.total})
        self.beat(force=True)

    def clear(self) -> None:
        """Between two members of a container (WP-PDI-25): no page is being read."""
        self._page = None
        self._mode = WORK
        (self._directory / JOURNAL_NAME).unlink(missing_ok=True)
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


def done() -> None:
    if _current is not None:
        _current.done()


def clear() -> None:
    if _current is not None:
        _current.clear()


def release(close: Callable[[], object]) -> None:
    """Run `close` now, or in a child only after its result is written (`teardown`)."""
    if _current is None:
        close()
    else:
        _current.teardowns.append(close)


def teardown() -> None:
    """The child's deferred native teardown, after its result is written."""
    if _current is None:
        return
    pending, _current.teardowns = _current.teardowns, []
    for close in pending:
        close()


def stage(page: int) -> None:
    if _current is not None:
        _current.stage(page)


def measure() -> None:
    if _current is not None:
        _current.measure()


def before(progress: PageProgress) -> None:
    if _current is not None:
        _current.before(progress)


def after() -> None:
    if _current is not None:
        _current.after()

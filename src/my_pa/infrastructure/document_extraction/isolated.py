"""Each document extracted in its own short-lived child process (WP-PDI-10, PLAT-21).

`IsolatedExtractors` implements the same port as `NativeExtractors`, but runs
every document's parse, render and OCR in a fresh child Python process
(`child.main`), so a document that hangs a parser, loops in a native library
or balloons in memory cannot stall the cycles plane or the pass:

* each document's child works in its own private scratch directory
  (`ProtectedScratch.document_directory`), removed by the parent whatever the
  outcome, so a killed child leaves no page image or OCR output behind;
* a watchdog per document (WP-PDI-20d B): the child beats on a pipe before and
  after every recognition and while a monitored recognition advances
  (`heartbeat`); when its beats stop for `stall_seconds`, or at its absolute
  ceiling (`seconds` plus one recognition's `ocr_ceiling_seconds`), the child's
  whole process group (the child and any `tesseract` it started) is killed
  with `SIGKILL`. If it was stopped (or crashed) inside a recognition, its
  journal resumes the page with that region split (`ocr_stalled`: the window
  is `partial` with the page's progress, not a failure); otherwise the job is
  `deferred` (`extraction_timeout`). Without `stall_seconds` the child is
  killed at `seconds`, as before;
* `RLIMIT_AS` (memory) and `RLIMIT_CPU` set by the child on itself before it
  imports any parser, inherited by the OCR engine it starts; a child killed by
  `SIGXCPU`/`SIGKILL`, or reporting `MemoryError`, is `deferred`
  (`resource_limit`); `RLIMIT_CORE` is 0; `RLIMIT_FSIZE` (`file_size_limit`)
  bounds every file the child or its OCR engine writes (an engine stopped by
  `SIGXFSZ`, or a child whose write fails with `EFBIG`, is `resource_limit`);
* a paged document is run one page window (checkpoint batch, WP-PDI-20) per
  child, so a kill loses at most that batch;
* the child stops starting OCR pages `ocr timeout + CHILD_MARGIN_SECONDS`
  before its wall clock (or at the pass deadline, if earlier): a slow scan ends
  `partial` with a retryable `pass_deadline` gap and keeps the pages it
  recognised, instead of being killed on every attempt. A tiled page (WP-PDI-20)
  of `n` recognitions starts only with `(n - 1)` more OCR timeouts to spare,
  every tile is gated on the child's clock, and a page longer than one child
  is read on across children (WP-PDI-20d: never an `ocr_time_limit` gap);
* a child that cannot be started, or whose result cannot be read (`OSError`),
  is `extractor_error`, a counted failure (`COUNTED_FAILURES`): retried with
  backoff, then `failed` (`retries_exhausted`) at `MAX_FAILURES`;
* a limit (`extraction_timeout`, `extraction_stalled`, `resource_limit`:
  `LIMIT_DEFERRALS`) only defers, with backoff, never counted (WP-PDI-20d
  corrective), and with a journal (`_journal`) resumes the page it was on.

The request (a few hundred bytes of JSON: the scratch copy's path, the extractor
id and profile limits, the pass allowance already used, the seconds left in the
pass, the OCR engine's path and version, and the owner's password file's path,
never a password: WP-PDI-22) goes to the child's stdin; the result
comes back in a new private file in the same scratch directory (created
exclusively, 0600), whose size is checked against a bound derived from the
document limits before it is read. The child's stdout and stderr are discarded
(a traceback can quote document content). The child imports exactly this
checkout's package (its root is passed explicitly and Python runs isolated,
`-I`), never another installed copy.

Cost: one process start per document (the interpreter plus pypdfium2 and the
extractor modules), measured at roughly 0.1-0.2 s on the development machine;
negligible beside OCR (about 1 s a page) and small beside the 120 s pass.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Final

import my_pa
from my_pa.domain.project_documents.containers import WalkItem
from my_pa.domain.project_documents.extraction import (
    CHILD_MARGIN_SECONDS,
    CONTAINER_EXTRACTORS,
    HELD_MEMORY,
    IMAGE_EXTRACTORS,
    MAX_UNIT_CHARS,
    PAGE_CRASHED,
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PageProgress,
    PassAllowance,
    Unit,
)
from my_pa.infrastructure.document_extraction import heartbeat, pdf
from my_pa.infrastructure.document_extraction.extractors import extended_engine_version
from my_pa.infrastructure.document_extraction.legacy import LibreOffice
from my_pa.infrastructure.document_extraction.mpp import MpxjTool
from my_pa.infrastructure.document_extraction.scratch import (
    ProtectedScratch,
    create_private_file,
)
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from my_pa.infrastructure.document_extraction.tools import SubprocessRunner
from my_pa.infrastructure.document_extraction.walk import STEPS_NAME, flat, read_steps, stopped

__all__ = [
    "CHILD_STALL_MARGIN_SECONDS",
    "ChildLimits",
    "IsolatedExtractors",
    "cgroup_memory_limit",
    "child_failure",
]

#: The child watchdog's stall window beyond the engine's own (`ocr_stall_seconds`):
#: a monitored recognition is cancelled cleanly first; only one stuck where it
#: cannot be (layout analysis, a native crash loop) makes the parent stop it.
CHILD_STALL_MARGIN_SECONDS: Final = 30.0
#: The child's exit status when it ran out of memory outside an extractor.
EXIT_RESOURCE: Final = 3
#: argv: the package root, then the heartbeat pipe's descriptor (`heartbeat`).
_BOOT: Final = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from my_pa.infrastructure.document_extraction.child import main; "
    "raise SystemExit(main())"
)
_ENVIRONMENT: Final = ("PATH", "TESSDATA_PREFIX", "LANG", "LC_ALL")
_RESOURCE_SIGNALS: Final = frozenset(
    {signal.SIGKILL, signal.SIGXCPU, getattr(signal, "SIGXFSZ", signal.SIGKILL)}
)
#: The faults a page itself can cause (corrective 4): an elevated child's crash is
#: settled only on one of these, never on a kill or a limit's signal. Corrective
#: 5: never `SIGABRT`, `SIGILL` or `SIGTRAP` either (a C++ `bad_alloc`, pdfium's
#: out-of-memory terminate): those are `held_memory` whatever the peak.
_FAULT_SIGNALS: Final = frozenset({signal.SIGSEGV, signal.SIGBUS, signal.SIGFPE})
#: The container's memory limit (cgroup v2, then v1), read by the pass process,
#: which shares the extraction child's cgroup.
_CGROUP_LIMITS: Final = (
    Path("/sys/fs/cgroup/memory.max"),
    Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
)
#: A cgroup v1 limit at or above this is "unlimited" (the kernel's page-rounded max).
_UNLIMITED: Final = 1 << 60
_CODE: Final = 64
#: OCR recovery counts a child may report (`ExtractionResult.ocr_events`).
_MAX_EVENTS: Final = 64
_EVENT: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True, slots=True)
class ChildLimits:
    """The per-document child's wall clock, memory and CPU bounds."""

    seconds: float = 120.0
    memory_bytes: int = 2048 * 1024 * 1024
    #: WP-PDI-20d B: stop a child whose heartbeats stopped this long (`None`: at
    #: `seconds`, the blanket clock before B).
    stall_seconds: float | None = None
    #: The stall window outside any recognition (a render, a decode, text): `None`
    #: uses `stall_seconds`.
    work_stall_seconds: float | None = None
    #: The in-process monitor's stall window (`libtesseract.ProgressWatch`).
    ocr_stall_seconds: float = 120.0
    #: The most one monitored recognition may take however it advances; `0`
    #: keeps the command line (and the blanket clock's ceiling, `seconds`).
    ocr_ceiling_seconds: float = 0.0
    #: WP-PDI-20d corrective 3: `RLIMIT_AS` of a page's elevated retry after it
    #: crashed twice. Corrective 4: `0` (the default) leaves it unset; the
    #: container's cgroup bounds it, and an OOM kill there takes the child
    #: (`oom_score_adj`), never the pass.
    elevated_memory_bytes: int = 0
    #: Corrective 5: an elevated child's image decode budget (`0`: none, the
    #: cgroup bounds it), for a page held for the normal budget
    #: (`image_raster.MAX_RENDER_BYTES`).
    elevated_render_bytes: int = 0

    def memory_for(self, *, elevated: bool) -> int:
        """The child's `RLIMIT_AS` (`0`: none set)."""
        return self.elevated_memory_bytes if elevated else self.memory_bytes

    def ocr_window(self, ocr_timeout_seconds: float) -> float:
        """Seconds after the child starts in which it may still begin an OCR page.

        One page can take the whole OCR timeout, so the last one must start that
        long (plus `CHILD_MARGIN_SECONDS`) before the wall clock; a page begun
        later would get the child killed and lose every page it had recognised.
        """
        window = self.seconds - ocr_timeout_seconds - CHILD_MARGIN_SECONDS
        if window <= 0:
            raise ValueError("document seconds must exceed the OCR timeout plus the margin")
        return window

    def stall_for(self, mode: bytes) -> float | None:
        """The heartbeat stall window while the child does `mode` (`heartbeat`)."""
        if self.stall_seconds is None or mode == heartbeat.RECOGNITION:
            return self.stall_seconds
        if self.work_stall_seconds is None:
            return self.stall_seconds
        return max(self.stall_seconds, self.work_stall_seconds)  # never the shorter window

    @property
    def ceiling(self) -> float:
        """The child's absolute wall clock: its OCR window, then one recognition at most."""
        return self.seconds + self.ocr_ceiling_seconds

    @property
    def library(self) -> bool:
        return self.ocr_ceiling_seconds > 0

    @property
    def cpu_seconds(self) -> int:
        return int(self.ceiling) + 1


def cgroup_memory_limit() -> int | None:
    """The container's memory limit in bytes (cgroup v2 `memory.max`, else v1), or `None`.

    `None` when neither file can be read or parsed, or the limit is unlimited
    (`max`): an elevated crash is then held, never settled (corrective 4).
    """
    for path in _CGROUP_LIMITS:
        try:
            text = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            continue
        try:  # `max` (unlimited) does not parse: `None`
            value = int(text)
        except ValueError:
            return None
        return value if 0 < value < _UNLIMITED else None
    return None


def child_failure(returncode: int) -> str:
    """The counted failure a child's abnormal exit maps to."""
    if returncode == EXIT_RESOURCE:
        return "resource_limit"
    if returncode < 0 and -returncode in _RESOURCE_SIGNALS:
        return "resource_limit"
    return "extractor_error"


def _package_root() -> str:
    return str(Path(my_pa.__file__).resolve().parent.parent)


def _environment() -> dict[str, str]:
    kept = {key: os.environ[key] for key in _ENVIRONMENT if key in os.environ}
    kept["OMP_THREAD_LIMIT"] = "1"
    return kept


def _result_bound(limits: ExtractionLimits) -> int:
    """The largest result file a well-behaved child can write for these limits.

    A pass keeps its share (`max_passages` units, `max_document_chars`
    characters) and at most one unit more, of at most `MAX_UNIT_CHARS`
    (WP-PDI-20e: the share is checked before a unit, never cutting one).
    """
    chars = limits.max_document_chars + MAX_UNIT_CHARS
    return chars * 4 + (limits.max_passages + 1) * 2048 + 1024 * 1024


def _walk_bound(limits: ExtractionLimits) -> int:
    """The largest steps journal: the share's units, and a few records a member."""
    return _result_bound(limits) + (limits.max_archive_entries + 1) * 4096


#: Extractors whose child writes whole files besides its result (WP-PDI-25): a
#: container's members, and the converters' copies and output.
_WRITES_FILES: Final = CONTAINER_EXTRACTORS | {"doc", "xls", "ppt", "mpp"}


def file_size_limit(limits: ExtractionLimits, extractor_id: str = "", size: int = 0) -> int:
    """The child's `RLIMIT_FSIZE`: its result, one page image, and a margin.

    The OCR engine inherits it; an engine that writes past it is stopped by
    `SIGXFSZ` (`resource_limit`), as is a child whose own write would.
    WP-PDI-25: a child that writes a container's members or a converted copy may
    write one as large as a member is admitted (`max_part_bytes`) or as the
    document itself (`size`).
    """
    most = _result_bound(limits) + limits.max_ocr_pixels
    if extractor_id in _WRITES_FILES:
        most = max(most, _walk_bound(limits), limits.max_part_bytes, size)
    return most + 1024 * 1024


class IsolatedExtractors:
    """`NativeExtractors` behind a per-document child process (module docstring)."""

    def __init__(
        self,
        *,
        ocr: TesseractOcr,
        tesseract: str,
        ocr_timeout_seconds: float,
        scratch: ProtectedScratch,
        child: ChildLimits,
        python: str | None = None,
        password_file: Path | None = None,
        java: str | None = None,
        mpxj_lib: str | None = None,
        soffice: str | None = None,
    ) -> None:
        self._ocr = ocr
        #: WP-PDI-25: the converters the child runs (paths only; versions read here).
        self._java, self._mpxj_lib, self._soffice = java, mpxj_lib, soffice
        self._mpxj = MpxjTool(java, mpxj_lib, SubprocessRunner())
        self._office = LibreOffice(soffice, SubprocessRunner())
        #: WP-PDI-22: the child reads the owner's passwords from here itself.
        self._password_file = password_file
        self._tesseract = tesseract
        self._ocr_timeout = ocr_timeout_seconds
        self._scratch = scratch
        self._child = child
        self._python = python or sys.executable
        self._window = child.ocr_window(ocr_timeout_seconds)
        #: The last child's exit status (`_spawn`); `None` when it was stopped.
        self._exit: int | None = None
        if child.stall_seconds is not None and (
            child.stall_seconds <= ocr_timeout_seconds + CHILD_MARGIN_SECONDS
        ):
            # A command-line recognition does not beat: it must fit the stall window.
            raise ValueError("the stall window must exceed the OCR timeout plus the margin")

    @property
    def ocr_available(self) -> bool:
        return self._ocr.available

    def engine_versions(self) -> Mapping[str, str | None]:
        return {"pdf": pdf.ENGINE_VERSION, "ocr": self._ocr.version}

    def engine_version(self, extractor_id: str) -> str | None:
        if extractor_id == "pdf":
            ocr = self._ocr.version
            return pdf.ENGINE_VERSION + (f"; {ocr}" if ocr else "")
        if extractor_id in IMAGE_EXTRACTORS:
            return self._ocr.version
        return extended_engine_version(extractor_id, self._mpxj, self._office)

    def extract(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None = None,
        window: tuple[int, int] | None = None,
        *,
        progress: PageProgress | None = None,
        elevated: bool = False,
        walk: Sequence[WalkItem] | None = None,
    ) -> ExtractionResult:
        """One document (or page `window`) in a child, in its own scratch directory, removed.

        `elevated`: the child's `RLIMIT_AS` is `ChildLimits.memory_for(elevated=True)`
        (a page's retry after it crashed twice, corrective 3).

        The child's deadline is the earlier of the pass's and the last moment it may
        start an OCR page (`ChildLimits.ocr_window`). A failure to start the child or
        read its result (an `OSError`) is a counted `extractor_error`, never a
        source problem.
        """
        left = self._window
        if deadline is not None:
            left = min(left, max(0.0, deadline - time.monotonic()))
        # Whole seconds, rounded to the safe side: a recognition is bounded by at
        # most `ocr_seconds`, and may start at most `ocr_window_seconds` in.
        limits = replace(
            limits,
            ocr_seconds=math.ceil(self._ocr_timeout),
            ocr_window_seconds=max(1, math.floor(self._window)),
        )
        if extractor_id in CONTAINER_EXTRACTORS and walk is None:
            walk = (WalkItem(),)  # the whole of it (`walk.Walk`)
        with self._scratch.document_directory() as directory:
            try:
                return self._run(
                    path,
                    extractor_id,
                    limits,
                    allowance,
                    left,
                    directory,
                    window,
                    progress,
                    self._child.memory_for(elevated=elevated),
                    elevated=elevated,
                    walk=walk,
                )
            except OSError:
                return ExtractionResult(JobStatus.DEFERRED, "extractor_error")

    def _run(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        seconds_left: float,
        directory: Path,
        window: tuple[int, int] | None = None,
        progress: PageProgress | None = None,
        memory_bytes: int | None = None,
        *,
        elevated: bool = False,
        walk: Sequence[WalkItem] | None = None,
    ) -> ExtractionResult:
        memory = self._child.memory_bytes if memory_bytes is None else memory_bytes
        result = directory / "result.json"
        os.close(create_private_file(result))
        request = {
            "path": str(path),
            "extractor_id": extractor_id,
            "limits": asdict(limits),
            "allowance": {
                "pages": allowance.pages,
                "ocr_pages": allowance.ocr_pages,
                "used_pages": allowance.used_pages,
                "used_ocr_pages": allowance.used_ocr_pages,
            },
            "seconds_left": seconds_left,
            # The child measures its deadlines from here, before its own start-up
            # (the kill timer starts with the process, just after this).
            "spawned_at": time.monotonic(),
            "window": None if window is None else [window[0], window[1]],
            "progress": None if progress is None else progress.to_json(),
            "walk": None if walk is None else [item.to_json() for item in walk],
            "scratch": str(directory),
            "result": str(result),
            "tesseract": self._tesseract,
            "ocr_version": self._ocr.version,
            "ocr_timeout": self._ocr_timeout,
            "ocr_library": self._child.library,
            "ocr_stall_seconds": self._child.ocr_stall_seconds,
            "ocr_ceiling_seconds": self._child.ocr_ceiling_seconds,
            "memory_bytes": memory,
            "elevated": elevated,
            "elevated_render_bytes": self._child.elevated_render_bytes,
            "cpu_seconds": self._child.cpu_seconds,
            "file_bytes": file_size_limit(limits, extractor_id, path.stat().st_size),
            "password_file": None if self._password_file is None else str(self._password_file),
            "java": self._java,
            "mpxj_lib": self._mpxj_lib,
            "soffice": self._soffice,
        }
        self._exit = None
        outcome = self._spawn(json.dumps(request).encode("utf-8"))
        if walk is not None:
            return self._walked(
                directory, result, limits, allowance, walk, outcome, memory, elevated=elevated
            )
        if outcome is not None:
            if _journal_kind(directory, limits) == "done":
                # The window's pages were done (WP-PDI-20d corrective 3): a death in
                # teardown (a pdfium close) or the result write is no page's. A
                # complete result is kept; otherwise the window is re-run, uncounted.
                kept = _complete_result(result, limits, allowance)
                event = ("child_teardown_crashed", 1)
                if kept is not None:
                    return replace(kept, ocr_events=(*kept.ocr_events, event))
                return ExtractionResult(
                    JobStatus.DEFERRED, TEARDOWN_CRASHED, retry=True, ocr_events=(event,)
                )
            stopped = _journal(
                directory,
                limits,
                window,
                allowance,
                outcome,
                memory,
                elevated=elevated,
                returncode=self._exit,
            )
            if stopped is not None:
                return stopped
            return ExtractionResult(
                JobStatus.DEFERRED, outcome, ocr_events=((f"child_{outcome}", 1),)
            )
        return _read_result(result, limits, allowance)

    def _walked(
        self,
        directory: Path,
        written: Path,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        walk: Sequence[WalkItem],
        outcome: str | None,
        memory: int,
        *,
        elevated: bool,
    ) -> ExtractionResult:
        """A container's child, however it ended (WP-PDI-25): its journalled steps.

        A clean end is whole; after any other, every settled step is kept and the
        place it stopped in is held or read first next (`walk.stopped`). Without
        a journal the child's own result or failure stands (a root that is not a
        container, a crash before anything was read).
        """
        result = None
        if outcome is None:
            result = _read_result(written, limits, allowance)
            if result.status in (JobStatus.FAILED, JobStatus.UNSUPPORTED):
                return result
        steps = read_steps(directory / STEPS_NAME, _walk_bound(limits))
        if steps is None:
            return result or ExtractionResult(
                JobStatus.DEFERRED, outcome, ocr_events=((f"child_{outcome}", 1),)
            )
        events: tuple[tuple[str, int], ...] = () if result is None else result.ocr_events
        cause = outcome or (None if result is None else result.reason) or "extractor_error"
        page = None
        if steps.index is not None:
            allowance.used_pages = min(allowance.pages, max(allowance.used_pages, steps.used[0]))
            allowance.used_ocr_pages = min(
                allowance.ocr_pages, max(allowance.used_ocr_pages, steps.used[1])
            )
            if outcome is not None and _journal_kind(directory, limits) != "done":
                page = _journal(
                    directory,
                    limits,
                    steps.window,
                    allowance,
                    outcome,
                    memory,
                    elevated=elevated,
                    returncode=self._exit,
                )
            if not 0 <= steps.index < len(walk):
                return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
            ended = (("child_stopped", 1), (f"child_{cause}", 1))
            events = (*events, *(ended if page is None else page.ocr_events))
        parts = stopped(steps, walk[steps.index or 0], cause, page)
        return replace(
            flat(parts),
            pages=0 if result is None else result.pages,
            ocr_pages=0 if result is None else result.ocr_pages,
            ocr_events=events,
        )

    def _spawn(self, request: bytes) -> str | None:
        """Run the child under the watchdog; `None` when it exited cleanly, else the failure."""
        reader, writer = os.pipe()
        try:
            process = subprocess.Popen(  # noqa: S603 - fixed argument vector, no shell
                [self._python, "-I", "-c", _BOOT, _package_root(), str(writer)],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=_environment(),
                start_new_session=True,
                close_fds=True,
                pass_fds=(writer,),
            )
        except BaseException:
            os.close(reader)
            raise
        finally:
            os.close(writer)
        try:
            stopped = _watch(process, request, reader, self._child)
            if stopped is not None:
                _kill_group(process)
                return "extraction_stalled" if stopped == "stalled" else "extraction_timeout"
        finally:
            os.close(reader)
            # However it ended: a converter in its group never outlives it (WP-PDI-25).
            _kill_group(process)
        self._exit = process.returncode
        if process.returncode != 0:
            return child_failure(process.returncode)
        return None


def _watch(
    process: subprocess.Popen[bytes], request: bytes, beats: int, child: ChildLimits
) -> str | None:
    """Feed the child its request and wait for it; why it must be stopped, else `None`.

    Every byte on `beats` is a heartbeat naming what the child is doing
    (`heartbeat.RECOGNITION` or `heartbeat.WORK`). The child is stopped
    (`"stalled"`) when none came for the stall window of what it was last doing
    (`stall_seconds` in a recognition, `work_stall_seconds` otherwise), or at
    its `ceiling` (`"ceiling"`); without `stall_seconds`, at `seconds` (the
    blanket clock before WP-PDI-20d B).
    """
    started = last = time.monotonic()
    ceiling = child.ceiling if child.stall_seconds is not None else child.seconds
    mode = heartbeat.WORK
    if process.stdin is not None:
        with contextlib.suppress(BrokenPipeError):
            process.stdin.write(request)
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()
    listening = True
    while True:
        now = time.monotonic()
        left = ceiling - (now - started)
        cause = "ceiling"
        stall = child.stall_for(mode)
        if stall is not None and stall - (now - last) < left:
            left, cause = stall - (now - last), "stalled"
        if left <= 0:
            return cause
        if listening:
            ready, _, _ = select.select([beats], [], [], left)
            if not ready:
                continue
            data = os.read(beats, 4096)
            if data:
                last = time.monotonic()
                mode = data[-1:]
                continue
            listening = False  # the child closed its end: it is exiting
            continue
        try:
            process.wait(timeout=min(left, 1.0))
        except subprocess.TimeoutExpired:
            continue
        return None


#: Child outcomes after which the page it was on resumes, uncounted (a limit or a
#: stall). Any other death outside a recognition (`extractor_error`: a crash, a
#: signal, an abort under `RLIMIT_AS`) is a strike on that page alone
#: (`PAGE_CRASHED`, WP-PDI-20d corrective 2), never a failure of the document.
_PAGE_RESUMES: Final = frozenset({"extraction_stalled", "extraction_timeout", "resource_limit"})


#: A child that died after its window's pages were done (`heartbeat.done`).
TEARDOWN_CRASHED: Final = "child_teardown"
#: A crash with the child's peak address space within this share of its limit
#: is taken for a memory limit (corrective 3): the page is held, never struck.
RESOURCE_SUSPECTED_SHARE: Final = 0.9
_SUSPECTED: Final = RESOURCE_SUSPECTED_SHARE
#: An elevated child's fault is settled only with its last journalled peak under
#: this share of the container's memory (corrective 4): with no address-space
#: limit, a failed allocation under cgroup pressure can abort pdfium as well.
ELEVATED_SETTLE_SHARE: Final = 0.5


def _journal_kind(directory: Path, limits: ExtractionLimits) -> str | None:
    journal = directory / heartbeat.JOURNAL_NAME
    try:
        size = journal.stat().st_size
        if size == 0 or size > _result_bound(limits):
            return None
        kind = json.loads(journal.read_bytes()).get("kind")
    except (OSError, ValueError, AttributeError):
        return None
    return kind if isinstance(kind, str) else None


def _read_result(
    written: Path, limits: ExtractionLimits, allowance: PassAllowance
) -> ExtractionResult:
    """The result a child that ended cleanly wrote."""
    size = written.stat().st_size
    if size == 0 or size > _result_bound(limits):
        return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
    with written.open("rb") as handle:
        payload = handle.read(size)
    return _decode(payload, allowance)


def _complete_result(
    result: Path, limits: ExtractionLimits, allowance: PassAllowance
) -> ExtractionResult | None:
    """The child's result if it was written whole before it died, else `None`."""
    try:
        size = result.stat().st_size
        if size == 0 or size > _result_bound(limits):
            return None
        with result.open("rb") as handle:
            payload = handle.read(size)
        decoded = _decode(payload, allowance)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if decoded.status is JobStatus.DEFERRED and decoded.reason == "extractor_error":
        return None  # an undecodable result (`_decode`)
    return decoded


def _journal(
    directory: Path,
    limits: ExtractionLimits,
    window: tuple[int, int] | None,
    allowance: PassAllowance | None = None,
    outcome: str = "extraction_stalled",
    memory_bytes: int | None = None,
    *,
    elevated: bool = False,
    returncode: int | None = None,
) -> ExtractionResult | None:
    """A stopped child's journal as a resumable result, or `None` (its failure stands).

    The OCR it spent is charged to the allowance first, whatever follows. Inside a
    recognition (`kind: region`) the page's progress resumes with that region
    split: `ocr_stalled` only when the parent stopped it for silent heartbeats
    (`extraction_stalled`), `ocr_interrupted` for any other end (a resource
    limit, a crash, the ceiling), which is never settled as lost. Outside one
    (`kind: page`), after a stall or a limit, the page resumes read fresh
    (`work_stalled`, uncounted); after any other death it is a strike on that
    page (`page_crashed`: the application holds the page, and settles it alone
    as `page_render_failed` on a repeat).

    Corrective 4: a page's memory is never a verdict on it. A child killed
    (`SIGKILL`: the cgroup's OOM killer) or out of memory (`MemoryError`) there,
    or a crash at its address-space limit, holds the page as `held_memory`; a
    CPU or file-size signal is `work_stalled`. In an `elevated` child a crash is
    `page_crashed` (settled by the application) only when it is a fault signal
    (`_FAULT_SIGNALS`) and the last journalled peak is under
    `ELEVATED_SETTLE_SHARE` of a readable cgroup limit
    (`cgroup_memory_limit`); anything else is `held_memory`
    (`page_crash_elevated_held_memory`). Pages the child settled before it are not in
    the journal; the next window reads them again (`application`: a window ends
    before a page read in part). `None` without a window or a valid journal.
    """
    journal = directory / heartbeat.JOURNAL_NAME
    if window is None or not journal.is_file():
        return None
    try:
        size = journal.stat().st_size
        if size == 0 or size > _result_bound(limits):
            return None
        document = json.loads(journal.read_bytes())
        total = int(document["total"])
        used = document.get("used")
        if allowance is not None and isinstance(used, list) and len(used) == 2:
            # Only the OCR it spent: its pages were granted up front, and those it
            # did not settle are read (and charged) again by the next window.
            ocr_pages = int(used[1])
            allowance.used_ocr_pages = min(
                allowance.ocr_pages, max(allowance.used_ocr_pages, ocr_pages)
            )
        suspected = starved = False
        if document.get("kind") == "page":
            progress = PageProgress(page=int(document["page"]))
            peak = document.get("vm_peak")
            peak = peak if isinstance(peak, int) and not isinstance(peak, bool) else None
            if outcome == "resource_limit":
                reason = HELD_MEMORY if _memory_death(returncode) else "work_stalled"
                starved = elevated and reason == HELD_MEMORY
            elif outcome in _PAGE_RESUMES:
                reason = "work_stalled"
            elif memory_bytes and peak is not None and peak >= _SUSPECTED * memory_bytes:
                # Its address space was at its limit: an allocation failure, held,
                # never a strike (corrective 3; `held_memory`, corrective 4).
                reason, suspected = HELD_MEMORY, True
                starved = elevated
            elif elevated and not _settles(returncode, peak):
                reason, starved = HELD_MEMORY, True
            else:
                reason = PAGE_CRASHED
        else:
            progress = PageProgress.from_json(document["progress"])
            reason = "ocr_stalled" if outcome == "extraction_stalled" else "ocr_interrupted"
            if progress.stalled is None:
                return None
            progress = replace(progress, cause=reason)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not 1 <= window[0] <= progress.page <= min(window[1], total):
        return None
    return ExtractionResult(
        JobStatus.PARTIAL,
        reason,
        total_units=total,
        retry=True,
        done_through=window[0] - 1,
        ocr_events=(
            ("child_stopped", 1),
            (f"child_{outcome}", 1),
            *((("page_crash_resource_suspected", 1),) if suspected else ()),
            *((("page_crash_elevated_held_memory", 1),) if starved else ()),
        ),
        progress=progress,
    )


def _memory_death(returncode: int | None) -> bool:
    """A `resource_limit` exit that is memory's: an OOM kill or a `MemoryError` (or unknown)."""
    if returncode is None or returncode == EXIT_RESOURCE:
        return True
    return returncode < 0 and -returncode == signal.SIGKILL


def _settles(returncode: int | None, peak: int | None) -> bool:
    """Whether an elevated child's crash is the page's own fault (corrective 4)."""
    if returncode is None or returncode >= 0 or -returncode not in _FAULT_SIGNALS:
        return False
    limit = cgroup_memory_limit()
    return limit is not None and peak is not None and peak < ELEVATED_SETTLE_SHARE * limit


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _decode(payload: bytes, allowance: PassAllowance) -> ExtractionResult:
    """The child's result, validated field by field; a bad one is `extractor_error`."""
    try:
        document = json.loads(payload)
        if document.get("wait"):
            raise BudgetWaitError
        status = JobStatus(document["status"])
        reason = document.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > _CODE):
            raise ValueError
        units = tuple(
            Unit(str(locator), str(text), str(method), None if score is None else float(score))
            for locator, text, method, score in document["units"]
        )
        gaps = tuple(str(gap) for gap in document["gaps"])
        used_pages = int(document["used_pages"])
        used_ocr = int(document["used_ocr_pages"])
        result = ExtractionResult(
            status=status,
            reason=reason,
            units=units,
            total_units=_optional_int(document.get("total_units")),
            inspected_units=_optional_int(document.get("inspected_units")),
            gaps=gaps,
            pages=int(document["pages"]),
            ocr_pages=int(document["ocr_pages"]),
            retry=bool(document["retry"]),
            done_through=_optional_int(document.get("done_through")),
            ocr_events=_events(document.get("ocr_events", ())),
            progress=_progress(document.get("progress")),
        )
    except BudgetWaitError:
        raise
    except (ValueError, KeyError, TypeError):
        return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
    # The child granted from a copy of this pass's allowance; apply what it used.
    allowance.used_pages = min(allowance.pages, max(allowance.used_pages, used_pages))
    allowance.used_ocr_pages = min(allowance.ocr_pages, max(allowance.used_ocr_pages, used_ocr))
    return result


def _events(value: object) -> tuple[tuple[str, int], ...]:
    """The child's OCR recovery counts (WP-PDI-20d): short codes, non-negative counts."""
    if not isinstance(value, list | tuple) or len(value) > _MAX_EVENTS:
        raise ValueError
    events: list[tuple[str, int]] = []
    for name, count in value:
        if not isinstance(name, str) or not _EVENT.fullmatch(name) or type(count) is not int:
            raise ValueError
        if count < 0:
            raise ValueError
        events.append((name, count))
    return tuple(events)


def _progress(value: object) -> PageProgress | None:
    """A page the child left unfinished (WP-PDI-20d), validated (`PageProgress.from_json`)."""
    return None if value is None else PageProgress.from_json(value)


def _optional_int(value: object) -> int | None:
    return None if value is None else int(str(value))

"""The per-document extraction child process (`isolated.IsolatedExtractors`).

Started as `python -I -c <boot> <package root>`, it reads one JSON request from
stdin, limits itself (`RLIMIT_AS`, `RLIMIT_CPU`, no core file) before importing
any parser, runs `NativeExtractors.extract` on the scratch copy, writes the
result to the private result file the parent created, and exits 0. It never
writes stdout or stderr (the parent discards both) and never purges the
shared scratch directory.

WP-PDI-20d B: it beats on the pipe the parent passed (`heartbeat_fd`) and
journals each recognition in its scratch directory (`heartbeat`); it reads
with libtesseract in process, progress-monitored (`libtesseract`), when the
library loads, else with the command line.
"""

from __future__ import annotations

import errno
import json
import os
import sys
import time
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from my_pa.domain.project_documents.extraction import OcrEngine

__all__ = ["deadlines", "engine", "main"]

#: A request carries a page's progress (its words read so far): a few MB at most.
_MAX_REQUEST: Final = 64 * 1024 * 1024
_RESOURCE_EXIT: Final = 3
#: The most a parent's `spawned_at` may precede this child's own clock reading
#: (interpreter, import and pdfium start-up) to be trusted as the same clock.
_MAX_START_SECONDS: Final = 60.0


def deadlines(
    request: dict[str, object], window_seconds: int, now: float
) -> tuple[float | None, float | None]:
    """`(deadline, hard_deadline)` in this process's `time.monotonic`.

    Both are measured from the parent's `spawned_at` (read just before it
    started this child and its kill timer), so the child's own start-up counts
    against them; from `now` only when `spawned_at` is missing or not a plausible
    reading of the same clock. `deadline` is the pass's (or the last moment one
    recognition may start); `hard_deadline` the last moment any may start before
    the kill timer, `None` without a bound.
    """
    origin = now
    spawned = request.get("spawned_at")
    if isinstance(spawned, int | float) and 0.0 <= now - float(spawned) <= _MAX_START_SECONDS:
        origin = float(spawned)
    seconds = request.get("seconds_left")
    deadline = None if seconds is None else origin + float(str(seconds))
    hard_deadline = origin + window_seconds if window_seconds > 0 else None
    return deadline, hard_deadline


def engine(request: dict[str, object]) -> OcrEngine:
    """The OCR engine the parent's request names: libtesseract when it loads, else the CLI.

    No version means the parent found no engine: none is probed or run here.
    `ocr_library` false keeps the command line (its blanket timeout).
    """
    from my_pa.infrastructure.document_extraction.libtesseract import LibTesseractOcr, load_api
    from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr

    version = request.get("ocr_version")
    if version is None:
        return TesseractOcr("", timeout_seconds=1.0)
    if request.get("ocr_library", True):
        api = load_api()
        if api is not None:
            return LibTesseractOcr(
                api,
                version=str(version),
                stall_seconds=float(str(request.get("ocr_stall_seconds", 120.0))),
                ceiling_seconds=float(str(request.get("ocr_ceiling_seconds", 1800.0))),
            )
    return TesseractOcr(
        str(request["tesseract"]),
        timeout_seconds=float(str(request["ocr_timeout"])),
        known_version=str(version),
    )


def _limit(memory_bytes: int, cpu_seconds: int, file_bytes: int) -> None:
    """Bound this process (and the OCR engine it starts). Not every OS enforces `RLIMIT_AS`.

    `RLIMIT_FSIZE` bounds every file written: Python ignores `SIGXFSZ`, so a write
    past it here fails with `EFBIG` (exit `_RESOURCE_EXIT`); the engine, started
    with default signal handling, is stopped by `SIGXFSZ`.
    """
    import resource

    for name, soft, hard in (
        ("RLIMIT_CORE", 0, 0),
        ("RLIMIT_CPU", cpu_seconds, cpu_seconds + 5),
        ("RLIMIT_FSIZE", file_bytes, file_bytes),
        ("RLIMIT_AS", memory_bytes, memory_bytes),
    ):
        limit = getattr(resource, name, None)
        if limit is None or (name == "RLIMIT_AS" and memory_bytes <= 0):
            continue  # `0`: an elevated retry with no address-space limit (the cgroup's)
        try:
            resource.setrlimit(limit, (soft, hard))
        except (ValueError, OSError):
            # macOS refuses an `RLIMIT_AS` below its current reservation; Linux enforces it.
            continue


def _die_with_parent() -> None:
    """Linux: SIGKILL this child if the pass process dies (`PR_SET_PDEATHSIG`).

    A child is otherwise bounded only by its parent's watchdog and its own CPU
    limit (the ceiling); an orphan would run on that long.
    """
    if not str(sys.platform).startswith("linux"):  # not narrowed per platform by mypy
        return
    import ctypes
    import signal

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, int(signal.SIGKILL), 0, 0, 0)  # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        return
    if os.getppid() == 1:  # the parent was already gone before the call
        raise SystemExit(_RESOURCE_EXIT)


#: Linux: this process's OOM-killer preference (`1000`: killed first).
_OOM_SCORE_ADJ: Final = "/proc/self/oom_score_adj"


def _oom_first() -> None:
    """Linux: make this child the cgroup OOM killer's first choice (corrective 4).

    The child shares the pass process's cgroup; a page too large for it must
    take the child down (`SIGKILL`: the page is held, `held_memory`), never the
    pass. Best effort: a refusal (no `/proc`, a hardened container) is ignored.
    """
    if not str(sys.platform).startswith("linux"):  # not narrowed per platform by mypy
        return
    try:
        descriptor = os.open(_OOM_SCORE_ADJ, os.O_WRONLY)
    except OSError:
        return
    try:
        os.write(descriptor, b"1000")
    except OSError:
        pass
    finally:
        os.close(descriptor)


def main() -> int:
    _die_with_parent()
    _oom_first()
    started = time.monotonic()
    request = json.loads(sys.stdin.buffer.read(_MAX_REQUEST + 1)[:_MAX_REQUEST])
    request["child_started"] = started
    # The parent's heartbeat pipe (argv after the package root; `isolated`).
    request["heartbeat_fd"] = int(sys.argv[2]) if len(sys.argv) > 2 else -1
    _limit(int(request["memory_bytes"]), int(request["cpu_seconds"]), int(request["file_bytes"]))
    try:
        return _extract(request)
    except MemoryError:
        return _RESOURCE_EXIT
    except OSError as error:
        if error.errno == errno.EFBIG:
            return _RESOURCE_EXIT
        raise


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _extract(request: dict[str, object]) -> int:
    from pathlib import Path

    from my_pa.domain.project_documents.containers import WalkItem
    from my_pa.domain.project_documents.extraction import (
        BudgetWaitError,
        ExtractionLimits,
        PageProgress,
        PassAllowance,
    )
    from my_pa.infrastructure.document_extraction import heartbeat
    from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
    from my_pa.infrastructure.document_extraction.legacy import LibreOffice
    from my_pa.infrastructure.document_extraction.mpp import MpxjTool
    from my_pa.infrastructure.document_extraction.passwords import PasswordFile
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
    from my_pa.infrastructure.document_extraction.tools import SubprocessRunner
    from my_pa.infrastructure.document_extraction.walk import STEPS_NAME, Journal

    limits_fields = request["limits"]
    allowance_fields = request["allowance"]
    if not isinstance(limits_fields, dict) or not isinstance(allowance_fields, dict):
        raise TypeError("request_invalid")
    limits = ExtractionLimits(**{key: int(value) for key, value in limits_fields.items()})
    allowance = PassAllowance(**{key: int(value) for key, value in allowance_fields.items()})
    # The last moment any recognition may start in this child (its wall clock
    # less one OCR timeout and the margin): every tile of a page is gated on it.
    started = request.get("child_started")
    deadline, hard_deadline = deadlines(
        request,
        limits.ocr_window_seconds,
        float(started) if isinstance(started, int | float) else time.monotonic(),
    )
    ocr = engine(request)
    ocr_library = type(ocr).__name__ == "LibTesseractOcr"
    beats = request.get("heartbeat_fd")
    if isinstance(beats, int) and beats >= 0:
        heartbeat.install(heartbeat.Heartbeat(beats, Path(str(request["scratch"]))))
        heartbeat.beat()
    pages = request.get("window")
    window = None
    if isinstance(pages, list) and len(pages) == 2:
        window = (int(pages[0]), int(pages[1]))
    stored = request.get("progress")
    progress = None if stored is None else PageProgress.from_json(stored)
    # WP-PDI-25: a container's open items; its settled steps go to their journal.
    walked = request.get("walk")
    walk = [WalkItem.from_json(item) for item in walked] if isinstance(walked, list) else None
    # WP-PDI-22: the password file's path only; the child reads (and checks) it
    # itself, so no password ever crosses the request pipe.
    password_file = request.get("password_file")
    # WP-PDI-25: the converters' paths (MPXJ on the image's JRE, LibreOffice).
    runner = SubprocessRunner(contained=True)
    native = NativeExtractors(
        ocr=ocr,
        scratch=ProtectedScratch(Path(str(request["scratch"])), purge=False),
        elevated_render_bytes=int(str(request.get("elevated_render_bytes", 0))),
        passwords=PasswordFile(Path(password_file)) if isinstance(password_file, str) else None,
        mpxj=MpxjTool(_text(request.get("java")), _text(request.get("mpxj_lib")), runner),
        office=LibreOffice(_text(request.get("soffice")), runner),
    )
    try:
        result = native.extract(
            Path(str(request["path"])),
            str(request["extractor_id"]),
            limits,
            allowance,
            deadline,
            window,
            hard_deadline,
            progress=progress,
            elevated=request.get("elevated") is True,
            walk=walk,
            journal=(None if walk is None else Journal(Path(str(request["scratch"])) / STEPS_NAME)),
        )
        if result.walk is not None:
            # The journal holds every unit already: the result only says it is whole.
            result = replace(result, units=(), gaps=(), walk=None)
    except BudgetWaitError:
        document: dict[str, object] = {"wait": True}
    else:
        document = {
            **{key: value for key, value in asdict(result).items() if key not in ("units", "walk")},
            "status": result.status.value,
            "units": [
                [unit.locator, unit.text, unit.method, unit.confidence] for unit in result.units
            ],
            "progress": None if result.progress is None else result.progress.to_json(),
            # Which engine read (run counts `ocr_engine_library` / `ocr_engine_cli`).
            "ocr_events": [
                *([name, count] for name, count in result.ocr_events),
                *(
                    [[f"engine_{'library' if ocr_library else 'cli'}", 1]]
                    if result.ocr_pages or result.ocr_events
                    else []
                ),
            ],
            "used_pages": allowance.used_pages,
            "used_ocr_pages": allowance.used_ocr_pages,
        }
    heartbeat.done()  # WP-PDI-20d corrective 3: no page is blamed from here on
    flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(request["result"]), flags)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(json.dumps(document, ensure_ascii=False).encode("utf-8"))
    # Native teardown (a pdfium document's close) only now: a crash here leaves a
    # complete result the parent keeps (`isolated`, `kind: done`).
    heartbeat.teardown()
    return 0

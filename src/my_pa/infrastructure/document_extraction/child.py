"""The per-document extraction child process (`isolated.IsolatedExtractors`).

Started as `python -I -c <boot> <package root>`, it reads one JSON request from
stdin, limits itself (`RLIMIT_AS`, `RLIMIT_CPU`, no core file) before importing
any parser, runs `NativeExtractors.extract` on the scratch copy, writes the
result to the private result file the parent created, and exits 0. It never
writes stdout or stderr (the parent discards both) and never purges the
shared scratch directory.
"""

from __future__ import annotations

import errno
import json
import os
import sys
import time
from dataclasses import asdict
from typing import Final

__all__ = ["deadlines", "main"]

_MAX_REQUEST: Final = 1024 * 1024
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
        if limit is None:
            continue
        try:
            resource.setrlimit(limit, (soft, hard))
        except (ValueError, OSError):
            # macOS refuses an `RLIMIT_AS` below its current reservation; Linux enforces it.
            continue


def main() -> int:
    started = time.monotonic()
    request = json.loads(sys.stdin.buffer.read(_MAX_REQUEST))
    request["child_started"] = started
    _limit(int(request["memory_bytes"]), int(request["cpu_seconds"]), int(request["file_bytes"]))
    try:
        return _extract(request)
    except MemoryError:
        return _RESOURCE_EXIT
    except OSError as error:
        if error.errno == errno.EFBIG:
            return _RESOURCE_EXIT
        raise


def _extract(request: dict[str, object]) -> int:
    from pathlib import Path

    from my_pa.domain.project_documents.extraction import (
        BudgetWaitError,
        ExtractionLimits,
        PageProgress,
        PassAllowance,
    )
    from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
    from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
    from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr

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
    version = request.get("ocr_version")
    ocr = TesseractOcr(
        str(request["tesseract"]),
        timeout_seconds=float(str(request["ocr_timeout"])),
        known_version=None if version is None else str(version),
    )
    if version is None:
        # The parent found no engine: never probe or run one here.
        ocr = TesseractOcr("", timeout_seconds=1.0)
    pages = request.get("window")
    window = None
    if isinstance(pages, list) and len(pages) == 2:
        window = (int(pages[0]), int(pages[1]))
    stored = request.get("progress")
    progress = None if stored is None else PageProgress.from_json(stored)
    native = NativeExtractors(
        ocr=ocr, scratch=ProtectedScratch(Path(str(request["scratch"])), purge=False)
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
        )
    except BudgetWaitError:
        document: dict[str, object] = {"wait": True}
    else:
        document = {
            **{key: value for key, value in asdict(result).items() if key != "units"},
            "status": result.status.value,
            "units": [
                [unit.locator, unit.text, unit.method, unit.confidence] for unit in result.units
            ],
            "progress": None if result.progress is None else result.progress.to_json(),
            "used_pages": allowance.used_pages,
            "used_ocr_pages": allowance.used_ocr_pages,
        }
    flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(request["result"]), flags)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(json.dumps(document, ensure_ascii=False).encode("utf-8"))
    return 0

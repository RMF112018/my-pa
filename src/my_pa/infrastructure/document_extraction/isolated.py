"""Each document extracted in its own short-lived child process (WP-PDI-10, PLAT-21).

`IsolatedExtractors` implements the same port as `NativeExtractors`, but runs
every document's parse, render and OCR in a fresh child Python process
(`child.main`), so a document that hangs a parser, loops in a native library
or balloons in memory cannot stall the cycles plane or the pass:

* a hard wall clock per document (`seconds`): on expiry the child's whole
  process group (the child and any `tesseract` it started) is killed with
  `SIGKILL` and the job is `deferred` (`extraction_timeout`);
* `RLIMIT_AS` (memory) and `RLIMIT_CPU` set by the child on itself before it
  imports any parser, inherited by the OCR engine it starts; a child killed by
  `SIGXCPU`/`SIGKILL`, or reporting `MemoryError`, is `deferred`
  (`resource_limit`); `RLIMIT_CORE` is 0;
* both are counted failures (`COUNTED_FAILURES`): retried with backoff, then
  `failed` (`retries_exhausted`) at `MAX_FAILURES`.

The request (a few hundred bytes of JSON: the scratch copy's path, the extractor
id and profile limits, the pass allowance already used, the seconds left in the
pass, the OCR engine's path and version) goes to the child's stdin; the result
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
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

import my_pa
from my_pa.domain.project_documents.extraction import (
    BudgetWaitError,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PassAllowance,
    Unit,
)
from my_pa.infrastructure.document_extraction import pdf
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr

__all__ = ["ChildLimits", "IsolatedExtractors", "child_failure"]

#: The child's exit status when it ran out of memory outside an extractor.
EXIT_RESOURCE: Final = 3
_BOOT: Final = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from my_pa.infrastructure.document_extraction.child import main; "
    "raise SystemExit(main())"
)
_ENVIRONMENT: Final = ("PATH", "TESSDATA_PREFIX", "LANG", "LC_ALL")
_RESOURCE_SIGNALS: Final = frozenset(
    {signal.SIGKILL, signal.SIGXCPU, getattr(signal, "SIGXFSZ", signal.SIGKILL)}
)
_CODE: Final = 64


@dataclass(frozen=True, slots=True)
class ChildLimits:
    """The per-document child's wall clock, memory and CPU bounds."""

    seconds: float = 120.0
    memory_bytes: int = 2048 * 1024 * 1024

    @property
    def cpu_seconds(self) -> int:
        return int(self.seconds) + 1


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
    """The largest result file a well-behaved child can write for these limits."""
    return limits.max_document_chars * 4 + limits.max_passages * 2048 + 1024 * 1024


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
    ) -> None:
        self._ocr = ocr
        self._tesseract = tesseract
        self._ocr_timeout = ocr_timeout_seconds
        self._scratch = scratch
        self._child = child
        self._python = python or sys.executable

    @property
    def ocr_available(self) -> bool:
        return self._ocr.available

    def engine_versions(self) -> Mapping[str, str | None]:
        return {"pdf": pdf.ENGINE_VERSION, "ocr": self._ocr.version}

    def engine_version(self, extractor_id: str) -> str | None:
        if extractor_id == "pdf":
            ocr = self._ocr.version
            return pdf.ENGINE_VERSION + (f"; {ocr}" if ocr else "")
        if extractor_id == "image":
            return self._ocr.version
        return None

    def extract(
        self,
        path: Path,
        extractor_id: str,
        limits: ExtractionLimits,
        allowance: PassAllowance,
        deadline: float | None = None,
    ) -> ExtractionResult:
        with self._scratch.workfile(".json") as result:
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
                "seconds_left": None if deadline is None else max(0.0, deadline - time.monotonic()),
                "scratch": str(self._scratch.directory),
                "result": str(result),
                "tesseract": self._tesseract,
                "ocr_version": self._ocr.version,
                "ocr_timeout": self._ocr_timeout,
                "memory_bytes": self._child.memory_bytes,
                "cpu_seconds": self._child.cpu_seconds,
            }
            outcome = self._spawn(json.dumps(request).encode("utf-8"))
            if outcome is not None:
                return ExtractionResult(JobStatus.DEFERRED, outcome)
            size = result.stat().st_size
            if size == 0 or size > _result_bound(limits):
                return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
            with result.open("rb") as handle:
                payload = handle.read(size)
        return _decode(payload, allowance)

    def _spawn(self, request: bytes) -> str | None:
        """Run the child; `None` when it exited cleanly, else the counted failure."""
        process = subprocess.Popen(  # noqa: S603 - fixed argument vector, no shell
            [self._python, "-I", "-c", _BOOT, _package_root()],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_environment(),
            start_new_session=True,
            close_fds=True,
        )
        try:
            process.communicate(request, timeout=self._child.seconds)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            return "extraction_timeout"
        finally:
            if process.returncode is None:
                _kill_group(process)
        if process.returncode != 0:
            return child_failure(process.returncode)
        return None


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
        )
    except BudgetWaitError:
        raise
    except (ValueError, KeyError, TypeError):
        return ExtractionResult(JobStatus.DEFERRED, "extractor_error")
    # The child granted from a copy of this pass's allowance; apply what it used.
    allowance.used_pages = min(allowance.pages, max(allowance.used_pages, used_pages))
    allowance.used_ocr_pages = min(allowance.ocr_pages, max(allowance.used_ocr_pages, used_ocr))
    return result


def _optional_int(value: object) -> int | None:
    return None if value is None else int(str(value))

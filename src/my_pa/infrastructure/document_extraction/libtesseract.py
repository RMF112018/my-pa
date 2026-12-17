"""The OCR port over libtesseract's C API, cancelled only when it stops advancing (WP-PDI-20d B).

`LibTesseractOcr` implements the same `OcrEngine` port as the `tesseract`
command line (`TesseractOcr`), in the extraction child's own process, through
`ctypes` (no compiled binding: production's image ships `libtesseract5` 5.3.0
and `liblept5`, not `tesserocr`). Each recognition runs exactly what the
command line runs for `tesseract <image> stdout -l eng --psm 3 tsv`: leptonica
reads the image (`pixRead`; one page of a TIFF with `pixReadTiff`), a fresh
`TessBaseAPI` is initialised for English (default engine mode, the same
`tessdata`), page segmentation 3, `Recognize`, then the page's TSV
(`GetTsvText(0)`, the renderer's header prepended), parsed by `parse_tsv`: the
same words, boxes and confidences (`tests`: equal on synthetic images).

Instead of a blanket timeout, recognition gets an `ETEXT_DESC` monitor whose
cancel function libtesseract calls as it recognises each text line. The
recognition is cancelled only when its progress (the monitor's percentage, or
the line count) has not advanced for `stall_seconds` (`ocr_stalled`), or at
`ceiling_seconds` however it advances (`ocr_timeout`, a generous backstop);
both are `RECOVERABLE`: the region is split and read again (`raster`), never
dropped. A slow region that keeps advancing is read to the end. Layout
analysis, before the first line, cannot be cancelled from here: a child stuck
there stops beating and its parent stops it (`heartbeat`, `isolated`), and its
journal resumes the page with that region split.

Memory stays bounded by the child's `RLIMIT_AS`, which now covers the engine
too. When either library cannot be loaded, or lacks a symbol, `load_api`
returns `None` and the child uses the command line (`TesseractOcr`), whose
per-recognition timeout remains.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from my_pa.domain.project_documents.extraction import OcrPage
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.tesseract import (
    LANGUAGE,
    MAX_OUTPUT_BYTES,
    PAGE_SEGMENTATION,
    OcrFailedError,
    parse_tsv,
)

__all__ = [
    "CEILING_SECONDS",
    "STALL_SECONDS",
    "TSV_HEADER",
    "LibTesseractOcr",
    "ProgressWatch",
    "TesseractApi",
    "load_api",
    "smoke",
]

#: The defaults of `MY_PA_PDI_EXTRACTION_OCR_STALL_SECONDS` / `..._CEILING_SECONDS`.
STALL_SECONDS: Final = 120.0
CEILING_SECONDS: Final = 1800.0
#: `TessTsvRenderer`'s header line, which `GetTsvText` does not write.
TSV_HEADER: Final = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)
#: Where production's Debian packages and Homebrew put the libraries, after
#: whatever `ctypes.util.find_library` finds.
_TESSERACT: Final = (
    "libtesseract.so.5",
    "/usr/lib/x86_64-linux-gnu/libtesseract.so.5",
    "/usr/lib/aarch64-linux-gnu/libtesseract.so.5",
    "/opt/homebrew/lib/libtesseract.5.dylib",
    "/usr/local/lib/libtesseract.5.dylib",
)
_LEPTONICA: Final = (
    "liblept.so.5",
    "libleptonica.so.6",
    "/usr/lib/x86_64-linux-gnu/liblept.so.5",
    "/usr/lib/aarch64-linux-gnu/liblept.so.5",
    "/opt/homebrew/lib/libleptonica.dylib",
    "/usr/local/lib/libleptonica.dylib",
)
_CANCEL = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_int)


@dataclass(slots=True)
class ProgressWatch:
    """Decides, at each monitor callback, whether a recognition goes on.

    `check(progress, words)` is called by the engine with the monitor's
    percentage and the word count it passes the cancel function (in practice
    once per text line); any change of either is progress. It returns
    `None` to go on, `"ocr_stalled"` when nothing advanced for `stall_seconds`,
    `"ocr_timeout"` past `ceiling_seconds` from `start()`.
    """

    stall_seconds: float = STALL_SECONDS
    ceiling_seconds: float = CEILING_SECONDS
    clock: Callable[[], float] = time.monotonic
    started: float = 0.0
    advanced: float = 0.0
    seen: tuple[int, int] | None = None
    observed: int = field(default=0)

    def start(self) -> None:
        self.started = self.advanced = self.clock()
        self.seen = None
        self.observed = 0

    def check(self, progress: int, words: int) -> str | None:
        now = self.clock()
        self.observed += 1
        if (progress, words) != self.seen:
            self.seen = (progress, words)
            self.advanced = now
            heartbeat.beat()
        if now - self.started >= self.ceiling_seconds:
            return "ocr_timeout"
        if now - self.advanced >= self.stall_seconds:
            return "ocr_stalled"
        return None


class TesseractApi(Protocol):
    """What `LibTesseractOcr` needs of the libraries (`_CApi`; a fake in tests)."""

    @property
    def version(self) -> str: ...

    def recognize(
        self, image: Path, page: int | None, cancel: Callable[[int, int], bool]
    ) -> str | None:
        """The page's TSV rows, or `None` when `cancel` stopped it.

        `OcrFailedError("ocr_engine_unavailable")` when the engine cannot be
        initialised for English, `"ocr_engine_error"` for an image leptonica
        cannot read or a recognition that failed.
        """
        ...

    def opens_language(self) -> bool:
        """Whether a fresh engine initialises for English (`smoke`)."""
        ...


class _CApi:
    """libtesseract and leptonica through `ctypes`, typed once at load."""

    def __init__(self, tesseract: ctypes.CDLL, leptonica: ctypes.CDLL) -> None:
        pointer = ctypes.c_void_p
        text = ctypes.c_char_p
        signatures: dict[str, tuple[list[object], object]] = {
            "TessVersion": ([], text),
            "TessBaseAPICreate": ([], pointer),
            "TessBaseAPIDelete": ([pointer], None),
            "TessBaseAPIEnd": ([pointer], None),
            "TessBaseAPIInit3": ([pointer, text, text], ctypes.c_int),
            "TessBaseAPISetPageSegMode": ([pointer, ctypes.c_int], None),
            "TessBaseAPISetImage2": ([pointer, pointer], None),
            "TessBaseAPIRecognize": ([pointer, pointer], ctypes.c_int),
            "TessBaseAPIGetTsvText": ([pointer, ctypes.c_int], pointer),
            "TessDeleteText": ([pointer], None),
            "TessMonitorCreate": ([], pointer),
            "TessMonitorDelete": ([pointer], None),
            "TessMonitorSetCancelFunc": ([pointer, _CANCEL], None),
            "TessMonitorGetProgress": ([pointer], ctypes.c_int),
        }
        leptonica_signatures: dict[str, tuple[list[object], object]] = {
            "pixRead": ([text], pointer),
            "pixReadTiff": ([text, ctypes.c_int], pointer),
            "pixDestroy": ([ctypes.POINTER(pointer)], None),
        }
        for library, table in ((tesseract, signatures), (leptonica, leptonica_signatures)):
            for name, (arguments, result) in table.items():
                function = getattr(library, name)  # AttributeError: not this library
                function.argtypes = arguments
                function.restype = result
        self._tess = tesseract
        self._lept = leptonica
        raw = tesseract.TessVersion()
        self._version = raw.decode("utf-8", "replace") if raw else ""

    @property
    def version(self) -> str:
        return self._version

    def opens_language(self) -> bool:
        tess = self._tess
        handle = tess.TessBaseAPICreate()
        if not handle:
            return False
        try:
            return bool(tess.TessBaseAPIInit3(handle, None, LANGUAGE.encode()) == 0)
        finally:
            tess.TessBaseAPIEnd(handle)
            tess.TessBaseAPIDelete(handle)

    def recognize(
        self, image: Path, page: int | None, cancel: Callable[[int, int], bool]
    ) -> str | None:
        tess, lept = self._tess, self._lept
        name = str(image).encode()
        pix = ctypes.c_void_p(lept.pixRead(name) if page is None else lept.pixReadTiff(name, page))
        if not pix.value:
            raise OcrFailedError("ocr_engine_error")
        handle = tess.TessBaseAPICreate()
        monitor = tess.TessMonitorCreate()
        try:
            if tess.TessBaseAPIInit3(handle, None, LANGUAGE.encode()) != 0:
                raise OcrFailedError("ocr_engine_unavailable")
            tess.TessBaseAPISetPageSegMode(handle, int(PAGE_SEGMENTATION))
            tess.TessBaseAPISetImage2(handle, pix)
            stopped = [False]

            def on_line(_this: object, words: int) -> bool:
                try:
                    stop = cancel(tess.TessMonitorGetProgress(monitor), words)
                except Exception:
                    stop = True
                stopped[0] = stopped[0] or stop
                return stop

            callback = _CANCEL(on_line)  # kept alive for the call
            tess.TessMonitorSetCancelFunc(monitor, callback)
            status = tess.TessBaseAPIRecognize(handle, monitor)
            if stopped[0]:
                return None
            if status != 0:
                raise OcrFailedError("ocr_engine_error")
            raw = tess.TessBaseAPIGetTsvText(handle, 0)
            if not raw:
                raise OcrFailedError("ocr_engine_error")
            try:
                data = ctypes.string_at(raw)
            finally:
                tess.TessDeleteText(raw)
            if len(data) > MAX_OUTPUT_BYTES:
                raise OcrFailedError("ocr_output_too_large")
            return data.decode("utf-8", "replace")
        finally:
            tess.TessMonitorDelete(monitor)
            tess.TessBaseAPIEnd(handle)
            tess.TessBaseAPIDelete(handle)
            lept.pixDestroy(ctypes.byref(pix))


def _open(names: Sequence[str], found: str | None) -> ctypes.CDLL | None:
    for name in (*((found,) if found else ()), *names):
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    return None


def smoke() -> str | None:
    """Why the library engine cannot run here, or `None` when it can (the image build).

    Loads libtesseract and leptonica, then creates an engine, initialises it for
    English (`TessBaseAPIInit3`: the language data opens) and ends and deletes it.
    """
    api = load_api()
    if api is None:
        return "libtesseract or leptonica did not load"
    if not api.opens_language():
        return f"libtesseract did not initialise for {LANGUAGE!r} (its language data)"
    return None


def load_api() -> TesseractApi | None:
    """libtesseract and leptonica, or `None` when either (or a symbol) is missing."""
    tesseract = _open(_TESSERACT, ctypes.util.find_library("tesseract"))
    leptonica = _open(
        _LEPTONICA, ctypes.util.find_library("lept") or ctypes.util.find_library("leptonica")
    )
    if tesseract is None or leptonica is None:
        return None
    try:
        return _CApi(tesseract, leptonica)
    except AttributeError:
        return None


class LibTesseractOcr:
    """The OCR port over libtesseract, progress-monitored (module docstring)."""

    def __init__(
        self,
        api: TesseractApi,
        *,
        version: str | None,
        stall_seconds: float = STALL_SECONDS,
        ceiling_seconds: float = CEILING_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = api
        # The parent's probe of the command line (same package, same version string).
        self._version = version
        self._watch = ProgressWatch(stall_seconds, ceiling_seconds, clock)

    @property
    def available(self) -> bool:
        return self._version is not None

    @property
    def version(self) -> str | None:
        return self._version

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        """The text of `image` (one TIFF page when `page` is given, 0-based).

        `timeout` (a sub-tile's blanket limit for the command line) is not
        applied: this engine stops a recognition only when it stops advancing.
        """
        del timeout
        if self._version is None:
            raise OcrFailedError("ocr_engine_unavailable")
        watch = self._watch
        watch.start()
        verdict: list[str] = []

        def cancel(progress: int, words: int) -> bool:
            code = watch.check(progress, words)
            if code is not None:
                verdict.append(code)
            return code is not None

        rows = self._api.recognize(image, page, cancel)
        if rows is None:
            raise OcrFailedError(verdict[0] if verdict else "ocr_stalled")
        return parse_tsv(f"{TSV_HEADER}\n{rows}")

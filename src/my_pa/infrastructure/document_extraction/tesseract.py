"""The OCR adapter: the `tesseract` command line, English only (WP-PDI-10, PLAT-21).

`TesseractOcr` implements the domain's `OcrEngine` port. It runs the binary as
an argument vector (never a shell) with a fixed language (`eng`), a fixed page
segmentation mode, one OCR thread, a minimal environment, no stdin and a
timeout, and reads the engine's TSV: the words of each line in reading order
and the mean confidence of the recognised words. The engine writes its TSV to a
new private file beside the image (in the extraction scratch, created
exclusively, mode 0600), never to a pipe held in memory; the file's size is
checked before it is read and it is deleted afterwards.

When the binary or its English data is absent (local development, tests),
`available` is false and callers defer OCR work (`ocr_engine_unavailable`); a
result is never invented.
"""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import OcrPage, OcrWord, words_text

__all__ = ["OcrFailedError", "OcrResourceLimitError", "TesseractOcr", "parse_tsv"]

LANGUAGE: Final = "eng"
#: Automatic page segmentation without orientation detection.
PAGE_SEGMENTATION: Final = "3"
MAX_OUTPUT_BYTES: Final = 16 * 1024 * 1024
_PROBE_SECONDS: Final = 20.0
_ENVIRONMENT: Final = ("PATH", "TESSDATA_PREFIX", "LANG", "LC_ALL")
#: An engine killed by one of these hit a limit the extraction child set.
_LIMIT_SIGNALS: Final = frozenset(
    -number
    for number in (getattr(signal, "SIGXFSZ", None), getattr(signal, "SIGXCPU", None))
    if number is not None
)


class OcrResourceLimitError(Exception):
    """The engine was stopped by a resource limit it inherited (`SIGXFSZ`, `SIGXCPU`).

    Not a page gap: the document is `resource_limit`, a counted failure.
    """


class OcrFailedError(Exception):
    """One recognition failed (`timeout`, `engine_error`, `output_too_large`)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _environment() -> dict[str, str]:
    kept = {key: os.environ[key] for key in _ENVIRONMENT if key in os.environ}
    kept["OMP_THREAD_LIMIT"] = "1"
    return kept


class TesseractOcr:
    """The `tesseract` CLI as the OCR port (module docstring)."""

    def __init__(
        self,
        binary: str = "tesseract",
        *,
        timeout_seconds: float = 60.0,
        known_version: str | None = None,
    ) -> None:
        self._binary = shutil.which(binary)
        self._timeout = timeout_seconds
        self._version: str | None = None
        self._probed = False
        if known_version is not None and self._binary is not None:
            # The extraction child is told what the parent probed: no second probe.
            self._version = known_version
            self._probed = True

    def _probe(self) -> None:
        if self._probed:
            return
        self._probed = True
        if self._binary is None:
            return
        try:
            version = subprocess.run(  # noqa: S603 - fixed argument vector, no shell
                [self._binary, "--version"],
                capture_output=True,
                timeout=_PROBE_SECONDS,
                check=False,
                stdin=subprocess.DEVNULL,
                env=_environment(),
            )
            languages = subprocess.run(  # noqa: S603 - fixed argument vector, no shell
                [self._binary, "--list-langs"],
                capture_output=True,
                timeout=_PROBE_SECONDS,
                check=False,
                stdin=subprocess.DEVNULL,
                env=_environment(),
            )
        except (OSError, subprocess.SubprocessError):
            return
        listed = {line.strip() for line in languages.stdout.decode("utf-8", "replace").splitlines()}
        first = (version.stdout or version.stderr).decode("utf-8", "replace").splitlines()
        if version.returncode == 0 and LANGUAGE in listed and first:
            self._version = first[0].strip()[:64]

    @property
    def available(self) -> bool:
        self._probe()
        return self._version is not None

    @property
    def version(self) -> str | None:
        self._probe()
        return self._version

    def recognize(
        self, image: Path, *, page: int | None = None, timeout: float | None = None
    ) -> OcrPage:
        """The text of `image` (one page of a multi-page TIFF when `page` is given, 0-based).

        `timeout` (WP-PDI-20d) shortens this one recognition's limit below the
        engine's (a sub-tile's, `raster.sub_timeout`); it never lengthens it.
        """
        if not self.available or self._binary is None:
            raise OcrFailedError("ocr_engine_unavailable")
        command = [self._binary, str(image), "stdout", "-l", LANGUAGE, "--psm", PAGE_SEGMENTATION]
        if page is not None:
            command += ["-c", f"tessedit_page_number={int(page)}"]
        command.append("tsv")
        output = image.parent / f"capture-{secrets.token_hex(16)}.tsv"
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(output, flags, 0o600)
        except OSError:
            raise OcrFailedError("ocr_engine_error") from None
        try:
            with os.fdopen(descriptor, "r+b") as handle:
                try:
                    completed = subprocess.run(  # noqa: S603 - fixed argument vector, no shell
                        command,
                        stdout=handle,
                        stderr=subprocess.DEVNULL,
                        timeout=self._timeout if timeout is None else min(self._timeout, timeout),
                        check=False,
                        stdin=subprocess.DEVNULL,
                        env=_environment(),
                    )
                except subprocess.TimeoutExpired:
                    raise OcrFailedError("ocr_timeout") from None
                except OSError:
                    raise OcrFailedError("ocr_engine_error") from None
                if completed.returncode in _LIMIT_SIGNALS:
                    raise OcrResourceLimitError
                if completed.returncode < 0:
                    # Killed by a signal (the kernel's OOM killer, an abort on a failed
                    # allocation under the child's `RLIMIT_AS`): a limit, not the
                    # content, so held and read again, never settled (WP-PDI-20d
                    # corrective 2; `raster.INTERRUPTED`).
                    raise OcrFailedError("ocr_interrupted")
                if completed.returncode != 0:
                    raise OcrFailedError("ocr_engine_error")
                if os.fstat(handle.fileno()).st_size > MAX_OUTPUT_BYTES:
                    raise OcrFailedError("ocr_output_too_large")
                handle.seek(0)
                data = handle.read(MAX_OUTPUT_BYTES + 1)
        finally:
            output.unlink(missing_ok=True)
        return parse_tsv(data.decode("utf-8", "replace"))


def parse_tsv(output: str) -> OcrPage:
    """Tesseract's TSV as text (a line per recognised line), mean word confidence, words.

    Each word keeps its box (pixels of the recognised image) and its line key, so
    tiled OCR can keep a word from the overlap band once (`merge_tiles`).
    """
    words: list[OcrWord] = []
    confidences: list[float] = []
    for number, row in enumerate(output.splitlines()):
        fields = row.split("\t")
        if number == 0 or len(fields) < 12 or fields[0] != "5":
            continue
        text = "\t".join(fields[11:]).strip()
        if not text:
            continue
        try:
            line = (int(fields[2]), int(fields[3]), int(fields[4]))
            left, top, width, height = (int(fields[index]) for index in (6, 7, 8, 9))
            confidence = float(fields[10])
        except ValueError:
            continue
        words.append(OcrWord(text, left, top, width, height, line, confidence))
        if confidence >= 0:
            confidences.append(confidence)
    mean = round(sum(confidences) / len(confidences), 2) if confidences else None
    return OcrPage(text=words_text(words), confidence=mean, words=tuple(words))

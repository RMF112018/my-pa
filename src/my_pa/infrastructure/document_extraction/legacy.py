"""Legacy binary Office (`.doc .dot .xls .xlt .ppt .pot`) via headless LibreOffice (WP-PDI-25 B).

The extraction child sends the file to the conversion service (`convert`), where
LibreOffice turns it into OOXML with macros off and no network (`engines`). What
comes back is read by the unchanged OOXML reader, and every unit's method says it
was converted (`..._converted`).

A password-protected file is first decrypted in memory with the owner's
candidate passwords, an `.xls` first with the password Excel itself writes into a
workbook that only carries sheet protection (`encrypted.decrypt_legacy`): none opens it, `deferred`
`password_required` (never final); an encryption no password opens here,
`unsupported_encryption`. The service is sent the decrypted bytes, never a
password or an encrypted file.

A conversion that gives no copy waits, never dropped (`mpp.conversion_problem`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import (
    EXTRACTORS,
    PASSWORD_REQUIRED,
    UNSUPPORTED_ENCRYPTION,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
)
from my_pa.infrastructure.document_extraction import encrypted, ooxml
from my_pa.infrastructure.document_extraction.convert import Converter
from my_pa.infrastructure.document_extraction.mpp import CONVERSION_FAILED, conversion_problem
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch

__all__ = ["extract_legacy"]

#: Per kind: the service's operation, and the OOXML kind that comes back.
_KINDS: Final[dict[str, tuple[str, str]]] = {
    "doc": ("doc-docx", "docx"),
    "xls": ("xls-xlsx", "xlsx"),
    "ppt": ("ppt-pptx", "pptx"),
}
_READERS: Final[dict[str, Callable[..., ExtractionResult]]] = {
    "docx": ooxml.extract_docx,
    "xlsx": ooxml.extract_xlsx,
    "pptx": ooxml.extract_pptx,
}


def extract_legacy(
    path: Path,
    kind: str,
    limits: ExtractionLimits,
    converter: Converter,
    scratch: ProtectedScratch,
    seconds: float,
    window: tuple[int, int] | None = None,
    passwords: Callable[[], Sequence[str]] = lambda: (),
) -> ExtractionResult:
    """One legacy binary Office file (module docstring)."""
    operation, made = _KINDS[kind]
    plain = encrypted.decrypt_legacy(path, kind, passwords())
    decrypted = isinstance(plain, bytes)
    if plain is encrypted.Refusal.NO_PASSWORD:
        return ExtractionResult(JobStatus.DEFERRED, PASSWORD_REQUIRED)
    if plain is encrypted.Refusal.UNSUPPORTED:
        return ExtractionResult(JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION)
    if plain is encrypted.Refusal.MALFORMED:
        return ExtractionResult(JobStatus.FAILED, "malformed")
    source = plain if isinstance(plain, bytes) else path
    with scratch.workfile(f".{made}") as target:
        problem = conversion_problem(converter.convert(operation, source, target, seconds=seconds))
        if problem is not None:
            return problem
        result = _READERS[made](target, limits, window)
    if result.status is JobStatus.FAILED and result.reason == "content_type_mismatch":
        return ExtractionResult(JobStatus.DEFERRED, CONVERSION_FAILED)
    method = EXTRACTORS[kind].method + ("_decrypted" if decrypted else "")
    return replace(result, units=tuple(replace(unit, method=method) for unit in result.units))

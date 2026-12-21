"""Legacy binary Office (`.doc .dot .xls .xlt .ppt .pot`) via headless LibreOffice (WP-PDI-25 B).

The image carries LibreOffice's Writer, Calc and Impress cores without a GUI
(Debian `*-nogui` packages, pinned, MPL-2.0; no Java). From the extraction
child, `soffice --headless --convert-to` turns the file into OOXML in the
document's private scratch, with a fresh per-job profile there
(`-env:UserInstallation`) whose configuration sets the macro security level to
"very high" and disables macro execution, no restore, no first-start wizard,
no lock files. It runs through `tools.ToolRunner` (no stdin, output discarded,
minimal environment, killed at the child's deadline and with the child, the
child's memory limit inherited). A document that links to a remote image or
template cannot make it connect: the kernel refuses it every network socket
(`confine`); besides, the profile blocks links from documents outside a trusted
location and names a proxy where nothing listens. The converted
package is then read by the unchanged OOXML reader, and every unit's method
says it was converted (`..._converted`).

A password-protected file is first decrypted in memory with the owner's
candidate passwords, an `.xls` first with the password Excel itself writes into a
workbook that only carries sheet protection (`encrypted.decrypt_legacy`): none opens it, `deferred`
`password_required` (never final); an encryption no password opens here,
`unsupported_encryption`.

Outcomes: no LibreOffice installed is `deferred` `converter_unavailable`; a
conversion killed at its deadline is `deferred` `extraction_timeout`; a file
LibreOffice cannot convert is `deferred` `conversion_failed` -- retried with
backoff, never dropped.
"""

from __future__ import annotations

import secrets
import shutil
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
from my_pa.infrastructure.document_extraction.mpp import CONVERSION_FAILED, CONVERTER_UNAVAILABLE
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tools import ConverterRefusedError, ToolRunner

__all__ = ["PROFILE_SETTINGS", "VERSION_RECORD", "LibreOffice", "extract_legacy"]

#: Per kind: the source suffix, the target and its export filter, the OOXML reader.
_KINDS: Final[dict[str, tuple[str, str, str]]] = {
    "doc": (".doc", "docx", "docx:MS Word 2007 XML"),
    "xls": (".xls", "xlsx", "xlsx:Calc MS Excel 2007 XML"),
    "ppt": (".ppt", "pptx", "pptx:Impress MS PowerPoint 2007 XML"),
}
_READERS: Final[dict[str, Callable[..., ExtractionResult]]] = {
    "docx": ooxml.extract_docx,
    "xlsx": ooxml.extract_xlsx,
    "pptx": ooxml.extract_pptx,
}
#: The pinned package version the image records at build (`app.Dockerfile`).
VERSION_RECORD: Final = Path("/opt/my-pa/tools/libreoffice.version")
#: The profile's configuration (`registrymodifications.xcu`): macros never run.
PROFILE_SETTINGS: Final = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" \
xmlns:xs="http://www.w3.org/2001/XMLSchema" \
xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">\
<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">\
<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">\
<prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings">\
<prop oor:name="ooInetProxyType" oor:op="fuse"><value>1</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings">\
<prop oor:name="ooInetHTTPProxyName" oor:op="fuse"><value>127.0.0.1</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings">\
<prop oor:name="ooInetHTTPProxyPort" oor:op="fuse"><value>9</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings">\
<prop oor:name="ooInetHTTPSProxyName" oor:op="fuse"><value>127.0.0.1</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings">\
<prop oor:name="ooInetHTTPSProxyPort" oor:op="fuse"><value>9</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Misc">\
<prop oor:name="UseLocking" oor:op="fuse"><value>false</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Misc">\
<prop oor:name="FirstRun" oor:op="fuse"><value>false</value></prop></item>
</oor:items>
"""


class LibreOffice:
    """Where `soffice` is, and the version the image records for it."""

    def __init__(self, soffice: str | None, runner: ToolRunner) -> None:
        self._soffice = shutil.which(soffice) if soffice else None
        self.runner = runner

    @property
    def available(self) -> bool:
        return self._soffice is not None

    def argv(self, source: Path, outdir: Path, profile: Path, export: str) -> list[str]:
        if self._soffice is None:
            raise ValueError("soffice_unavailable")
        return [
            self._soffice,
            "--headless",
            "--invisible",
            "--nologo",
            "--norestore",
            "--nodefault",
            "--nolockcheck",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to",
            export,
            "--outdir",
            str(outdir),
            str(source),
        ]

    @property
    def version(self) -> str | None:
        if self._soffice is None:
            return None
        if VERSION_RECORD.is_file():
            return "libreoffice " + VERSION_RECORD.read_text(encoding="utf-8").strip()[:64]
        return "libreoffice"


def _profile(directory: Path) -> Path:
    settings = directory / "user"
    settings.mkdir(mode=0o700, parents=True)
    (settings / "registrymodifications.xcu").write_text(PROFILE_SETTINGS, encoding="utf-8")
    return directory


def extract_legacy(
    path: Path,
    kind: str,
    limits: ExtractionLimits,
    office: LibreOffice,
    scratch: ProtectedScratch,
    seconds: float,
    window: tuple[int, int] | None = None,
    passwords: Callable[[], Sequence[str]] = lambda: (),
) -> ExtractionResult:
    """One legacy binary Office file (module docstring)."""
    suffix, target_suffix, export = _KINDS[kind]
    if not office.available:
        return ExtractionResult(JobStatus.DEFERRED, CONVERTER_UNAVAILABLE, retry=True)
    plain = encrypted.decrypt_legacy(path, kind, passwords())
    decrypted = isinstance(plain, bytes)
    if plain is encrypted.Refusal.NO_PASSWORD:
        return ExtractionResult(JobStatus.DEFERRED, PASSWORD_REQUIRED)
    if plain is encrypted.Refusal.UNSUPPORTED:
        return ExtractionResult(JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION)
    if plain is encrypted.Refusal.MALFORMED:
        return ExtractionResult(JobStatus.FAILED, "malformed")
    work = scratch.directory / f"lo-{secrets.token_hex(12)}"
    work.mkdir(mode=0o700)
    try:
        source = work / f"document{suffix}"
        if isinstance(plain, bytes):
            source.write_bytes(plain)
        else:
            shutil.copyfile(path, source)
        source.chmod(0o600)
        outdir = work / "out"
        outdir.mkdir(mode=0o700)
        profile = _profile(work / "profile")
        try:
            status = office.runner(
                office.argv(source, outdir, profile, export), seconds=seconds, home=work
            )
        except ConverterRefusedError:
            return ExtractionResult(JobStatus.DEFERRED, CONVERTER_UNAVAILABLE, retry=True)
        if status is None:
            return ExtractionResult(JobStatus.DEFERRED, "extraction_timeout")
        converted = outdir / f"document.{target_suffix}"
        if status != 0 or not converted.is_file() or converted.stat().st_size == 0:
            return ExtractionResult(JobStatus.DEFERRED, CONVERSION_FAILED)
        result = _READERS[target_suffix](converted, limits, window)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if result.status is JobStatus.FAILED and result.reason == "content_type_mismatch":
        return ExtractionResult(JobStatus.DEFERRED, CONVERSION_FAILED)
    method = EXTRACTORS[kind].method + ("_decrypted" if decrypted else "")
    return replace(result, units=tuple(replace(unit, method=method) for unit in result.units))

"""The converters the conversion service runs (WP-PDI-25): MPXJ, headless LibreOffice, libheif.

Used only by `convert_server`, in the `pdi-converter` container; the extraction
child never imports this module.

MPXJ: the image carries a pinned Temurin JRE and the pinned MPXJ jars (LGPL-2.1-
or-later), both admitted by SHA-256 (`ops/docker/app.Dockerfile`).
`org.mpxj.sample.MpxjConvert` (MPXJ's own converter, so no Java is compiled
here) writes MPXJ's JSON. Its heap and other reservations are capped well below
the converter's address-space limit (`JVM_OPTIONS`), so it starts under it.

LibreOffice: Writer, Calc and Impress cores without a GUI (Debian `*-nogui`
packages, pinned, MPL-2.0; no Java). `soffice --headless --convert-to` writes
OOXML, with a fresh profile per job (`-env:UserInstallation`) whose
configuration sets the macro security level to "very high" and disables macro
execution, blocks links from documents outside a trusted location and names a
proxy where nothing listens; no restore, no first-start wizard, no lock files.
A link to a remote image or template goes nowhere besides: the container has no
network (`network`).

libheif (WP-NIX-6): Debian's pinned `libheif-examples` (LGPL-3.0, HEVC decoded
by libde265, LGPL-3.0) `heif-convert` writes an HEIC/HEIF photo as PNG; a file
holding several top-level images is written one per image (`document-1.png`,
...), of which the first is kept. No network: it reads one local file.

`Engines.run` works in the job's private directory: the document is already
there under a fixed name, and everything the converter writes stays there.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from my_pa.infrastructure.document_extraction.convert import OPERATIONS, Conversion
from my_pa.infrastructure.document_extraction.launch import NOT_STARTED
from my_pa.infrastructure.document_extraction.tools import ToolRunner

__all__ = [
    "HEIF_VERSION_RECORD",
    "JVM_OPTIONS",
    "PROFILE_SETTINGS",
    "VERSION_RECORD",
    "Engines",
    "HeifTool",
    "LibreOffice",
    "MpxjTool",
]

_CONVERTER: Final = "org.mpxj.sample.MpxjConvert"
#: Heap and reservations well under the converter's `RLIMIT_AS` (`tools.MEMORY_BYTES`).
JVM_OPTIONS: Final = (
    "-Xms32m",
    "-Xmx512m",
    "-Xss1m",
    "-XX:MaxMetaspaceSize=192m",
    "-XX:CompressedClassSpaceSize=64m",
    "-XX:ReservedCodeCacheSize=64m",
    "-XX:MaxDirectMemorySize=64m",
    "-XX:+UseSerialGC",
    "-XX:ActiveProcessorCount=1",
    "-XX:TieredStopAtLevel=1",
    "-XX:-UsePerfData",
    "-Djava.awt.headless=true",
    "-Djava.net.useSystemProxies=false",
)
#: The pinned package version the image records at build (`app.Dockerfile`).
VERSION_RECORD: Final = Path("/opt/my-pa/tools/libreoffice.version")
#: WP-NIX-6: the libheif package version the image records.
HEIF_VERSION_RECORD: Final = Path("/opt/my-pa/tools/libheif.version")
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


class MpxjTool:
    """Where the JRE and the MPXJ jars are, and the version they report."""

    def __init__(self, java: str | None, lib: str | None) -> None:
        self._java = Path(java) if java else None
        self._lib = Path(lib) if lib else None

    @property
    def available(self) -> bool:
        return (
            self._java is not None
            and self._java.is_file()
            and self._lib is not None
            and (self._lib / "mpxj.jar").is_file()
        )

    def classpath(self) -> str:
        if self._lib is None:
            raise ValueError("mpxj_unavailable")
        return ":".join(str(jar) for jar in sorted(self._lib.glob("*.jar")))

    def argv(self, source: Path, target: Path) -> list[str]:
        if self._java is None:
            raise ValueError("java_unavailable")
        return [
            str(self._java),
            *JVM_OPTIONS,
            f"-Djava.io.tmpdir={target.parent}",
            "-cp",
            self.classpath(),
            _CONVERTER,
            str(source),
            str(target),
        ]

    @property
    def version(self) -> str | None:
        """`mpxj X; java Y` from the image's version records, read without running anything."""
        if not self.available or self._java is None or self._lib is None:
            return None
        mpxj = _first_line(self._lib / "VERSION") or "unknown"
        java = "unknown"
        release = self._java.parent.parent / "release"
        if release.is_file():
            match = re.search(r'^JAVA_RUNTIME_VERSION="([^"]{1,64})"', release.read_text(), re.M)
            java = match.group(1) if match else java
        return f"mpxj {mpxj}; java {java}"


def _first_line(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0][:64] or None


class LibreOffice:
    """Where `soffice` is, and the version the image records for it."""

    def __init__(self, soffice: str | None) -> None:
        self._soffice = shutil.which(soffice) if soffice else None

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


class HeifTool:
    """Where `heif-convert` is, and the version the image records for it (WP-NIX-6)."""

    def __init__(self, program: str | None) -> None:
        self._program = shutil.which(program) if program else None

    @property
    def available(self) -> bool:
        return self._program is not None

    def argv(self, source: Path, target: Path) -> list[str]:
        if self._program is None:
            raise ValueError("heif_convert_unavailable")
        return [self._program, str(source), str(target)]

    @property
    def version(self) -> str | None:
        if self._program is None:
            return None
        if HEIF_VERSION_RECORD.is_file():
            return "libheif " + HEIF_VERSION_RECORD.read_text(encoding="utf-8").strip()[:64]
        return "libheif"


def _profile(directory: Path) -> Path:
    settings = directory / "user"
    settings.mkdir(mode=0o700, parents=True)
    (settings / "registrymodifications.xcu").write_text(PROFILE_SETTINGS, encoding="utf-8")
    return directory


class Engines:
    """What this container can convert (module docstring)."""

    def __init__(self, mpxj: MpxjTool, office: LibreOffice, heif: HeifTool | None = None) -> None:
        self._mpxj, self._office = mpxj, office
        self._heif = heif if heif is not None else HeifTool(None)

    def _available(self, engine: str) -> bool:
        if engine == "mpxj":
            return self._mpxj.available
        if engine == "libheif":
            return self._heif.available
        return self._office.available

    def versions(self) -> Mapping[str, str]:
        found = {
            "mpxj": self._mpxj.version,
            "libreoffice": self._office.version,
            "libheif": self._heif.version,
        }
        return {name: version for name, version in found.items() if version is not None}

    def run(
        self, operation: str, directory: Path, runner: ToolRunner, seconds: float
    ) -> tuple[Conversion, Path]:
        """Convert `directory/document<suffix>`; the outcome and where its copy is."""
        plan = OPERATIONS[operation]
        source = directory / f"document{plan.suffix}"
        outdir = directory / "out"
        outdir.mkdir(mode=0o700)
        converted = outdir / f"document.{plan.target}"
        if not self._available(plan.engine):
            return Conversion.UNAVAILABLE, converted
        if plan.engine == "mpxj":
            argv = self._mpxj.argv(source, converted)
        elif plan.engine == "libheif":
            argv = self._heif.argv(source, converted)
        else:
            profile = _profile(directory / "profile")
            argv = self._office.argv(source, outdir, profile, plan.export)
        status = runner(argv, seconds=seconds, home=directory)
        if status is None:
            return Conversion.TIMEOUT, converted
        if status == NOT_STARTED:
            return Conversion.UNAVAILABLE, converted
        first = outdir / f"document-1.{plan.target}"
        if plan.engine == "libheif" and not converted.exists() and first.is_file():
            # Several top-level images, one file each: the first is the photo.
            first.rename(converted)
        whole = converted.is_file() and not converted.is_symlink() and converted.stat().st_size
        return (Conversion.CONVERTED if status == 0 and whole else Conversion.FAILED), converted

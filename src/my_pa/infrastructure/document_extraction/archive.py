"""`.zip` archives as containers (WP-PDI-25): members in central-directory order.

Each file member is read by its own reader, its units located
`zip:<member path>#<unit>`. Nothing is extracted to a path the archive names: a
member's bytes go to a private scratch work file, and only its name's suffix
chooses its reader. Members whose paths are the same once made safe and cut to
their last characters get their member number appended (`zip:a.txt~7`), so every
place is unique; the numbers come from the archive, so a place never changes.

The zip-bomb guard (`ExtractionLimits` archive bounds):

* a member declared larger than `max_part_bytes`, or inflating more than
  `max_compression_ratio` times its compressed size (past 1 MiB), is not
  inflated: it is held (`archive_limits_exceeded`) and tried once more in an
  elevated child, as an OOXML package is, then held visibly;
* the inflated bytes of a member never exceed its declared size (`zipfile`
  stops there and fails the CRC: `malformed`);
* how many members and inflated bytes one pass reads is paced by `walk.Walk`.

An encrypted member is the gap `zip:<path>: encrypted_member`. `.7z` and `.rar`
are not read (`archive_format`).
"""

from __future__ import annotations

import zipfile
import zlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Final

from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.members import (
    Member,
    UnreadableMemberError,
    member_name,
)

__all__ = ["ZipContainer", "open_zip"]

_MAGIC: Final = (b"PK\x03\x04", b"PK\x05\x06")
_CHUNK: Final = 64 * 1024
_RATIO_FLOOR: Final = 1024 * 1024
_ENCRYPTED: Final = 0x1
_PATH_CHARS: Final = 200


def _places(names: list[str]) -> list[str]:
    """One unique place per member: a shared one takes its member's number."""
    safe = [member_name(name, _PATH_CHARS) for name in names]
    shared = {name for name, count in Counter(safe).items() if count > 1}
    taken = set(safe)
    places: list[str] = []
    for number, name in enumerate(safe, start=1):
        place = name
        if name in shared:
            place = f"{name}~{number}"
            while place in taken:  # a member really named so
                place += "~"
            taken.add(place)
        places.append("zip:" + place)
    return places


def _writer(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> Callable[[BinaryIO], None]:
    def write(handle: BinaryIO) -> None:
        member = None
        try:
            member = archive.open(info)
            while True:
                chunk = member.read(_CHUNK)
                if not chunk:
                    return
                heartbeat.beat()
                handle.write(chunk)
        except (zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError, RuntimeError):
            raise UnreadableMemberError from None
        finally:
            if member is not None:
                member.close()

    return write


class ZipContainer:
    """One open archive (module docstring)."""

    has_own = False

    def __init__(self, archive: zipfile.ZipFile, limits: ExtractionLimits) -> None:
        self._archive = archive
        self._limits = limits
        self._members = [info for info in archive.infolist() if not info.is_dir()]
        self._places = _places([info.filename for info in self._members])

    @property
    def count(self) -> int:
        return len(self._members)

    def own(self, collector: UnitCollector, gaps: list[str]) -> None:
        return

    def member(self, number: int) -> Member:
        info, place = self._members[number - 1], self._places[number - 1]
        if info.flag_bits & _ENCRYPTED:
            return Member(place, gap="encrypted_member")
        limits = self._limits
        ratio_bad = info.file_size > _RATIO_FLOOR and info.file_size > (
            limits.max_compression_ratio * max(1, info.compress_size)
        )
        if info.file_size > limits.max_part_bytes or ratio_bad:
            return Member(place, hold=ARCHIVE_LIMITS_EXCEEDED)
        return Member(
            place,
            name=member_name(info.filename.rsplit("/", 1)[-1]),
            size=info.file_size,
            write=_writer(self._archive, info),
        )

    def close(self) -> None:
        self._archive.close()


def open_zip(path: Path, limits: ExtractionLimits) -> ZipContainer | ExtractionResult:
    """The open archive, or why it is not one."""
    with path.open("rb") as handle:
        if not handle.read(4).startswith(_MAGIC):
            return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    try:
        return ZipContainer(zipfile.ZipFile(path), limits)
    except (zipfile.BadZipFile, ValueError, NotImplementedError):
        return ExtractionResult(JobStatus.FAILED, "malformed")

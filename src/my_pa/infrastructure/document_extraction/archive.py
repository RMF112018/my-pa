"""`.zip` archives read member by member, inline (WP-PDI-25).

Each file member is read by its own reader (`members`), its units located
`zip:<member path>#<unit>`, in central-directory order. Nothing is extracted to
a path the archive names: a member's bytes go to a private scratch work file,
and only its name's suffix chooses its reader.

Bounds (the zip-bomb guard, `ExtractionLimits` archive bounds):

* per pass, at most `max_archive_entries` members and `max_archive_bytes`
  inflated bytes are read among the members whose units the pass keeps; past
  either, the pass stops and the next pass resumes at the next member (the
  remainder is deferred by the unit window, WP-PDI-20e pacing -- never
  dropped). At least one member is always read, so every pass makes way;
* a member declared larger than `max_part_bytes`, or inflating more than
  `max_compression_ratio` times its compressed size (past 1 MiB), is never
  inflated: it is the gap `zip:<path>: archive_limits_exceeded`;
* the inflated bytes of a member never exceed its declared size (`zipfile`
  stops there and fails the CRC: `zip:<path>: malformed`);
* nesting at most `MAX_NESTING_DEPTH` (`nesting_depth_exceeded`).

An encrypted member is the gap `zip:<path>: encrypted_member`. `.7z` and `.rar`
are not read (`archive_format`).
"""

from __future__ import annotations

import re
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Final

from my_pa.domain.project_documents.extraction import (
    ARCHIVE_LIMITS_EXCEEDED,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UnitCollector,
    partial_reason,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.members import (
    Inline,
    MemberFullError,
    add_member,
    depth_gap,
    member_name,
    nested_too_deep,
)

__all__ = ["extract_zip"]

_MAGIC: Final = (b"PK\x03\x04", b"PK\x05\x06")
_CHUNK: Final = 64 * 1024
_RATIO_FLOOR: Final = 1024 * 1024
_ENCRYPTED: Final = 0x1
_PATH_CHARS: Final = 200
_UNSAFE: Final = re.compile(r"[\x00-\x1f\x7f#]")


def _place(name: str) -> str:
    cleaned = _UNSAFE.sub("_", name).strip() or "unnamed"
    return "zip:" + cleaned[-_PATH_CHARS:]


class _InflateError(Exception):
    """A member failed to inflate (bad CRC, truncated, unsupported method)."""


def _writer(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> Callable[[BinaryIO], None]:
    def write(handle: BinaryIO) -> None:
        try:
            with archive.open(info) as member:
                while chunk := member.read(_CHUNK):
                    heartbeat.beat()
                    handle.write(chunk)
        except (zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError, RuntimeError):
            raise _InflateError from None

    return write


def extract_zip(
    path: Path,
    limits: ExtractionLimits,
    inline: Inline,
    window: tuple[int, int] | None = None,
    depth: int = 0,
) -> ExtractionResult:
    """One `.zip` archive (module docstring)."""
    with path.open("rb") as handle:
        if not handle.read(4).startswith(_MAGIC):
            return ExtractionResult(JobStatus.FAILED, "content_type_mismatch")
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError):
        return ExtractionResult(JobStatus.FAILED, "malformed")
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    gaps: list[str] = []
    entries = 0
    inflated = 0
    members = [info for info in archive.infolist() if not info.is_dir()]
    try:
        for info in members:
            heartbeat.beat()
            place = _place(info.filename)
            if collector.units and (
                entries >= limits.max_archive_entries or inflated >= limits.max_archive_bytes
            ):
                # This pass's share of the archive is read: the rest is deferred.
                collector.more = True
                break
            if info.flag_bits & _ENCRYPTED:
                gaps.append(f"{place}: encrypted_member")
                continue
            ratio_bad = info.file_size > _RATIO_FLOOR and info.file_size > (
                limits.max_compression_ratio * max(1, info.compress_size)
            )
            if info.file_size > limits.max_part_bytes or ratio_bad:
                gaps.append(f"{place}: {ARCHIVE_LIMITS_EXCEEDED}")
                continue
            if nested_too_deep(depth + 1):
                gaps.append(depth_gap(place))
                continue
            kept = len(collector.units)
            name = member_name(info.filename.rsplit("/", 1)[-1])
            try:
                result = inline(name, _writer(archive, info), depth + 1)
            except _InflateError:
                gaps.append(f"{place}: malformed")
                continue
            add_member(collector, gaps, place, result)
            if len(collector.units) > kept:
                entries += 1
                inflated += info.file_size
    except MemberFullError:
        pass
    finally:
        archive.close()
    more = collector.more
    unique = tuple(dict.fromkeys(gaps))
    return ExtractionResult(
        status=JobStatus.PARTIAL if more or unique else JobStatus.STAGED,
        reason=partial_reason(unique, more=more),
        units=tuple(collector.units),
        total_units=None if more else len(members),
        inspected_units=None if more else len(members),
        gaps=unique,
        retry=more,
        done_through=collector.done_through,
    )

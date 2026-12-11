"""Mirrored-original availability for project-document reads (PDI-PLAT-24, WP-PDI-3).

A project's SharePoint libraries may be mirrored onto a files workspace (the NAS
mirror, WP-PDI-9). A read never serves the original's bytes itself: it says
whether an exact mirrored original is available and, only when it is and the
requester may read files, hands back a bounded reference to the existing file
access path (`files.download.begin` with `expected_version`), which re-checks
access, scope and the pinned version itself when the client resolves it.

This module is the pure half: the observed binding and coverage records the
mirror port answers (`contracts.ports.ProjectDocumentMirrorRepository`), the
closed statuses, and `mirror_block` / `mirror_coverage_block`, which decide
what may be disclosed. Until WP-PDI-9 registers a mirror the port answers
nothing and every block says `mirror_not_registered`.

Never disclosed: a host or absolute path, a download ticket, bytes, or a claim
that a mirrored copy is a live SharePoint read (`is_live_source_read` is always
false). The workspace-relative path, local version, digest and bound source
version appear only on `available`, and only to a requester holding a files read.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

__all__ = [
    "FILE_RESOLUTION_CAPABILITY",
    "BindingStatus",
    "MirrorBinding",
    "MirrorCoverage",
    "MirrorStatus",
    "mirror_block",
    "mirror_coverage_block",
]

#: The existing, separately granted file access path a client resolves through.
FILE_RESOLUTION_CAPABILITY: Final = "files.download.begin"


class BindingStatus(StrEnum):
    """How the mirror scanner bound one source item to one workspace file."""

    VERIFIED = "verified"
    UNBOUND = "unbound"
    CONFLICTING = "conflicting"
    MISSING = "missing"


class MirrorStatus(StrEnum):
    """The closed answer to "is the exact original available to this requester?"."""

    AVAILABLE = "available"
    #: The mirrored file is no longer the bound source version.
    CHANGED = "changed"
    #: The binding names a file the last scan did not find.
    MISSING = "missing"
    #: No (or no unambiguous) binding to a workspace file.
    UNBOUND = "unbound"
    #: The item is withheld or revoked; nothing about its mirror is disclosed.
    REVOKED = "revoked"
    #: A historical version was asked for; the mirror holds only another version.
    HISTORICAL_ORIGINAL_UNAVAILABLE = "historical_original_unavailable"
    #: The requester holds no file read: nothing about the mirrored file is disclosed.
    RESTRICTED = "restricted"
    #: No mirror is registered for this project (until WP-PDI-9).
    MIRROR_NOT_REGISTERED = "mirror_not_registered"


@dataclass(frozen=True, slots=True)
class MirrorBinding:
    """One source item's binding to a mirrored workspace file, as last observed."""

    status: BindingStatus
    workspace_id: str
    #: Workspace-relative path (validated by the files plane at resolution).
    path: str
    #: The files plane's opaque version token of the mirrored file.
    local_version: str
    sha256: str | None
    #: The SharePoint eTag the mirrored bytes were verified against.
    source_etag: str
    observed_utc: datetime
    #: Whether the mirrored file still carries `local_version` at the last scan.
    unchanged_since_binding: bool = True


@dataclass(frozen=True, slots=True)
class MirrorCoverage:
    """Mirror coverage of one project: counts by binding status and sync freshness."""

    verified: int
    unbound: int
    conflicting: int
    missing: int
    last_sync_observed_utc: datetime | None


def mirror_block(
    *,
    registered: bool,
    binding: MirrorBinding | None,
    withheld: bool,
    current_etag: str | None,
    requested_etag: str | None,
    file_read_granted: bool,
) -> dict[str, object]:
    """The `mirror` block of one item or evidence ref.

    `requested_etag` is the version the caller asked about (`None`: the current
    one); `current_etag` is the item's current admitted eTag (`None` when not
    current). Order matters: a withheld item discloses nothing, then a missing
    registration, then the requester's own file permission (`restricted`
    discloses nothing about the binding), then binding, file and version.
    """
    status = _status(
        registered=registered,
        binding=binding,
        withheld=withheld,
        current_etag=current_etag,
        requested_etag=requested_etag,
        file_read_granted=file_read_granted,
    )
    block: dict[str, object] = {
        "status": status.value,
        "binding_status": (
            None if binding is None or status in _UNDISCLOSED else binding.status.value
        ),
        "is_live_source_read": False,
    }
    if status is MirrorStatus.AVAILABLE and binding is not None:
        block.update(
            {
                "workspace_id": binding.workspace_id,
                "path": binding.path,
                "local_version": binding.local_version,
                "sha256": binding.sha256,
                "source_etag": binding.source_etag,
                "observed_utc": binding.observed_utc.isoformat(),
                "resolve_with": {
                    "capability": FILE_RESOLUTION_CAPABILITY,
                    "arguments": {
                        "workspace_id": binding.workspace_id,
                        "path": binding.path,
                        "expected_version": binding.local_version,
                    },
                },
            }
        )
    return block


_UNDISCLOSED: Final = frozenset(
    {MirrorStatus.REVOKED, MirrorStatus.MIRROR_NOT_REGISTERED, MirrorStatus.RESTRICTED}
)


def _status(
    *,
    registered: bool,
    binding: MirrorBinding | None,
    withheld: bool,
    current_etag: str | None,
    requested_etag: str | None,
    file_read_granted: bool,
) -> MirrorStatus:
    if withheld:
        return MirrorStatus.REVOKED
    if not registered:
        return MirrorStatus.MIRROR_NOT_REGISTERED
    # Before anything about the binding: a requester without the file read
    # learns nothing about the mirrored file, not even that it is unbound.
    if not file_read_granted:
        return MirrorStatus.RESTRICTED
    if binding is None or binding.status in (BindingStatus.UNBOUND, BindingStatus.CONFLICTING):
        return MirrorStatus.UNBOUND
    if binding.status is BindingStatus.MISSING:
        return MirrorStatus.MISSING
    wanted = requested_etag if requested_etag is not None else current_etag
    if wanted is not None and wanted != binding.source_etag:
        historical = requested_etag is not None and requested_etag != current_etag
        return MirrorStatus.HISTORICAL_ORIGINAL_UNAVAILABLE if historical else MirrorStatus.CHANGED
    if not binding.unchanged_since_binding:
        return MirrorStatus.CHANGED
    return MirrorStatus.AVAILABLE


def mirror_coverage_block(
    *, registered: bool, coverage: MirrorCoverage | None, now: datetime
) -> dict[str, object]:
    """The `mirror` section of coverage and status: counts, sync observation, freshness.

    Never inferred from a directory listing: without a registered mirror and its
    scanner's coverage every count is `None`.
    """
    if not registered or coverage is None:
        return {
            "readiness": MirrorStatus.MIRROR_NOT_REGISTERED.value,
            "verified": None,
            "unbound": None,
            "conflicting": None,
            "missing": None,
            "last_sync_observed_utc": None,
            "sync_age_seconds": None,
            "is_live_source_read": False,
        }
    observed = coverage.last_sync_observed_utc
    return {
        "readiness": "registered",
        "verified": coverage.verified,
        "unbound": coverage.unbound,
        "conflicting": coverage.conflicting,
        "missing": coverage.missing,
        "last_sync_observed_utc": None if observed is None else observed.isoformat(),
        "sync_age_seconds": (
            None if observed is None else max(0, int((now - observed).total_seconds()))
        ),
        "is_live_source_read": False,
    }

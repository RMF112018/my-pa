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
what may be disclosed. A project without an enabled mirror root (WP-PDI-9,
`domain.project_documents.mirror_sync`) answers nothing and every block says
`mirror_not_registered`.

Never disclosed: a host or absolute path, a download ticket, bytes, or a claim
that a mirrored copy is a live SharePoint read (`is_live_source_read` is always
false). The workspace-relative path, local version, digest and bound source
version appear only on `available`, and only to a requester holding a files read.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final

__all__ = [
    "EVIDENCE_BASIS",
    "FILE_RESOLUTION_CAPABILITY",
    "BindingStatus",
    "MirrorBinding",
    "MirrorCoverage",
    "MirrorStatus",
    "mirror_block",
    "mirror_coverage_block",
]

#: How a `verified` binding is proved (PLAT-20): the sync receipt binds the
#: SharePoint eTag to the OneDrive client's QuickXorHash of the bytes it saw, and
#: the reconciliation recomputes QuickXorHash over the stable mirrored bytes.
EVIDENCE_BASIS: Final = "sync_receipt_etag_and_quickxorhash"

#: The existing, separately granted file access path a client resolves through.
FILE_RESOLUTION_CAPABILITY: Final = "files.download.begin"


class BindingStatus(StrEnum):
    """How the mirror reconciliation bound one source item to one workspace file (PLAT-20).

    Only `verified` makes a mirrored original available. The decision rules are
    `mirror_sync.decide`.
    """

    #: INDEX eTag == receipt eTag and QuickXorHash(stable local bytes) == receipt hash.
    VERIFIED = "verified"
    #: A local file maps to the item, but no version evidence binds its bytes.
    CANDIDATE = "candidate"
    #: The mirror has not (stably) caught up yet: absent and not yet synced, or not yet hashed.
    PENDING_SYNC = "pending_sync"
    #: The mirror holds an older version of the same item than the active INDEX.
    SOURCE_AHEAD = "source_ahead"
    #: The mirror holds a newer version of the same item than the active INDEX.
    MIRROR_AHEAD = "mirror_ahead"
    #: The sync says the file was synced, but the mirror has no file at its path.
    MISSING_LOCAL = "missing_local"
    #: More than one local file or source item maps to the same normalized path.
    AMBIGUOUS = "ambiguous"
    #: Same eTag with other bytes, or another item's eTag at the mapped path.
    CONFLICT = "conflict"
    #: The mirror root was disabled, or the item left current evidence.
    REVOKED = "revoked"
    #: Not a regular file, outside the registered scope, too large, or an unknown hash.
    UNSUPPORTED = "unsupported"
    #: The receipt describes other bytes than the mirror now holds (evidence out of date).
    STALE = "stale"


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
    #: No mirror root is registered and enabled for this project.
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
    """Mirror coverage of one project: counts by binding status and sync freshness.

    `verified`, `unbound`, `conflicting` and `missing` are the WP-PDI-3 summary
    (`conflict`, `missing_local`, and every other non-verified, non-revoked
    status). `by_status` counts all eleven statuses; `libraries` is one entry per
    registered mirror root (counts, receipt and observation evidence) and
    `missing_coverage` one per active-INDEX library with no enabled mirror root.
    """

    verified: int
    unbound: int
    conflicting: int
    missing: int
    last_sync_observed_utc: datetime | None
    by_status: Mapping[str, int] = field(default_factory=dict)
    libraries: tuple[Mapping[str, object], ...] = ()
    missing_coverage: tuple[Mapping[str, object], ...] = ()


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
    if binding is None:
        return MirrorStatus.UNBOUND
    if binding.status is BindingStatus.MISSING_LOCAL:
        return MirrorStatus.MISSING
    if binding.status is BindingStatus.SOURCE_AHEAD:
        return MirrorStatus.CHANGED
    if binding.status is BindingStatus.REVOKED:
        return MirrorStatus.REVOKED
    # Only a verified binding may ever be available.
    if binding.status is not BindingStatus.VERIFIED:
        return MirrorStatus.UNBOUND
    # An item that is not live in the active INDEX has no current original: a
    # binding decided before it left is never served (WP-PDI-9 review M1).
    if current_etag is None:
        if requested_etag is None:
            return MirrorStatus.CHANGED
        return MirrorStatus.HISTORICAL_ORIGINAL_UNAVAILABLE
    wanted = requested_etag if requested_etag is not None else current_etag
    if wanted != binding.source_etag:
        historical = requested_etag is not None and requested_etag != current_etag
        return MirrorStatus.HISTORICAL_ORIGINAL_UNAVAILABLE if historical else MirrorStatus.CHANGED
    if not binding.unchanged_since_binding:
        return MirrorStatus.CHANGED
    return MirrorStatus.AVAILABLE


def mirror_coverage_block(
    *,
    registered: bool,
    coverage: MirrorCoverage | None,
    now: datetime,
    file_read_granted: bool = False,
) -> dict[str, object]:
    """The `mirror` section of coverage and status: counts, sync observation, freshness.

    Never inferred from a directory listing: without a registered mirror and its
    scanner's coverage every count is `None`. The aggregate counts are ungated, as
    in PDI-3; the per-library detail (drive ids, library names, receipt counts and
    codes, prefix evidence, failure codes, admission ids) and which library is
    missing need the files read (`library_detail: restricted` without it, and
    `missing_coverage` is then only counted by reason).
    """
    if not registered or coverage is None:
        return {
            "readiness": MirrorStatus.MIRROR_NOT_REGISTERED.value,
            "verified": None,
            "unbound": None,
            "conflicting": None,
            "missing": None,
            "by_status": None,
            "libraries": [],
            "library_detail": None,
            "missing_coverage": [],
            "evidence_basis": None,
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
        "by_status": dict(sorted(coverage.by_status.items())),
        "libraries": (
            [dict(library) for library in coverage.libraries] if file_read_granted else []
        ),
        "library_detail": "available" if file_read_granted else "restricted",
        "missing_coverage": (
            [dict(entry) for entry in coverage.missing_coverage]
            if file_read_granted
            else _reason_counts(coverage.missing_coverage)
        ),
        "evidence_basis": EVIDENCE_BASIS,
        "last_sync_observed_utc": None if observed is None else observed.isoformat(),
        "sync_age_seconds": (
            None if observed is None else max(0, int((now - observed).total_seconds()))
        ),
        "is_live_source_read": False,
    }


def _reason_counts(entries: tuple[Mapping[str, object], ...]) -> list[dict[str, object]]:
    """`missing_coverage` without the library detail: how many, per reason."""
    counted: dict[str, int] = {}
    for entry in entries:
        reason = str(entry.get("reason"))
        counted[reason] = counted.get(reason, 0) + 1
    return [{"reason": reason, "count": count} for reason, count in sorted(counted.items())]

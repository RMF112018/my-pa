"""Resolve an exact Capture pin to its complete, bounded predecessor chain."""

from __future__ import annotations

from typing import TYPE_CHECKING

from my_pa.domain.common.classification import Classification
from my_pa.domain.lineage.backfill import CaptureVersionPin

if TYPE_CHECKING:
    from my_pa.contracts.ports import CaptureRepository, RecordLineageRepository


def capture_version_lineage(
    captures: CaptureRepository,
    lineage: RecordLineageRepository,
    pin: CaptureVersionPin,
    *,
    principal_id: str,
    project_id: str | None,
    limit: int,
) -> tuple[CaptureVersionPin, ...] | None:
    """Return newest-first metadata or None, never a partial chain or Capture text.

    Use the caller's authorized principal and project in one consistent read
    transaction. None as project means unassigned, never a wildcard. The caller
    supplies its read budget. A missing chain does not prove historical absence.
    """
    if (
        type(limit) is not int
        or type(pin.version_number) is not int
        or not 1 <= pin.version_number <= limit
        or not pin.version_id
    ):
        return None
    roots = (pin.capture_id,)
    if lineage.archived_capture_roots(principal_id, roots) or lineage.restricted_capture_roots(
        principal_id, roots
    ):
        return None

    chain: list[CaptureVersionPin] = []
    seen: set[str] = set()
    version_id: str | None = pin.version_id
    for number in range(pin.version_number, 0, -1):
        if not version_id or version_id in seen:
            return None
        seen.add(version_id)
        row = captures.version(pin.capture_id, version_id=version_id, principal_id=principal_id)
        if (
            row is None
            or row.version_id != version_id
            or row.capture_id != pin.capture_id
            or row.version_number != number
            or row.owner_principal_id != principal_id
            or row.project_id != project_id
            or row.classification == Classification.RESTRICTED_LOCAL
        ):
            return None
        current = CaptureVersionPin(version_id, pin.capture_id, number, row.content.digest)
        if not chain and current != pin:
            return None
        chain.append(current)
        version_id = row.supersedes_version_id

    return tuple(chain) if version_id is None else None

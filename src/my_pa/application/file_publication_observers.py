"""BWFP WP7 (F10): what an assigned observer may see, and nothing it could change.

A publication is visible to an observer only while all of these hold, checked again
on every page: it was made an observer when the publication began (a row of its
own), the operator's configuration still assigns it that creator, workspace and a
folder over the whole destination, the workspace still admits it, and it still has
the monitoring grant and the ordinary read grant. The authorization itself, and with
it a withdrawn grant or a revoked client, is the caller's own and read per request.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Final

from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.contracts.file_publications import ObservedScope
from my_pa.contracts.ports import RemoteClientStandingReader
from my_pa.domain.files.publication_observers import ObserverAssignment
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of

__all__ = ["OBSERVER_GRANTS", "PublicationObservers"]

#: Watching gives no more than reading the folder does, so it needs that as well.
OBSERVER_GRANTS: Final = (Capability.FILES_PUBLICATION_MONITOR, Capability.FILES_STAT)


def _ref(client_id: str) -> str:
    return client_ref_of(derive_creator(CreatorKind.REMOTE_CLIENT, client_id))


class PublicationObservers:
    """The configured assignments, by the client references the ledger keeps."""

    def __init__(
        self,
        assignments: Sequence[ObserverAssignment] = (),
        *,
        workspaces: Sequence[ComposedFileWorkspace] = (),
        standing: RemoteClientStandingReader | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        spaces = {space.workspace_id: space for space in workspaces}
        self._assigned: Final = tuple(
            (
                _ref(each.observer_client_id),
                ObservedScope(each.workspace_id, _ref(each.creator_client_id), each.root),
            )
            for each in assignments
            if (space := spaces.get(each.workspace_id)) is not None
            and (space.allowed_clients is None or each.observer_client_id in space.allowed_clients)
        )
        self._standing: Final = standing
        self._clock = clock

    def scopes(self, observer_ref: str) -> tuple[ObservedScope, ...]:
        """What this client is assigned now."""
        return tuple(scope for ref, scope in self._assigned if ref == observer_ref)

    def eligible(
        self, principal_id: str, creator_ref: str, workspace_id: str, destination_root: str
    ) -> tuple[str, ...]:
        """The assigned clients that could read a publication there at this moment."""
        assigned = {
            ref
            for ref, scope in self._assigned
            if scope.covers(workspace_id, creator_ref, destination_root)
        }
        return tuple(ref for ref in sorted(assigned) if self._stands(ref, principal_id))

    def _stands(self, observer_ref: str, principal_id: str) -> bool:
        if self._standing is None:
            return False
        found = self._standing.standing(observer_ref, now=self._clock())
        return (
            found is not None
            and found.principal_id == principal_id
            and all(granted_purposes(each, found.capability_purposes) for each in OBSERVER_GRANTS)
        )

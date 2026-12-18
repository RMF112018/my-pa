"""Verify one native Constraint revision and its owning mutation receipt."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from my_pa.application.constraints import MAX_HISTORY_PAGE_SIZE
from my_pa.domain.project_controls.history import ConstraintMutationOutcome

if TYPE_CHECKING:
    from my_pa.contracts.ports import ConstraintManagementRepository
    from my_pa.domain.project_controls.party import PartyRef
    from my_pa.domain.project_controls.read_models import ConstraintHistoryPosition


@dataclass(frozen=True, slots=True)
class ConstraintRevisionMetadata:
    """Exact revision and receipt identifiers, without constraint or party data."""

    project_id: str
    constraint_id: str
    version: int
    revision_id: str
    history_id: str


def verify_constraint_revision_pin(
    constraints: ConstraintManagementRepository,
    *,
    principal_id: str,
    project_id: str,
    constraint_id: str,
    version: int,
    revision_id: str,
    history_id: str,
    expected_bic: tuple[PartyRef, ...],
    expected_responsible: tuple[PartyRef, ...],
    history_after: ConstraintHistoryPosition | None = None,
) -> ConstraintRevisionMetadata | None:
    """Check the pin in one caller-authorized snapshot of the Project.

    Check the current root and both ordered party collections, then verify the
    applied receipt from one native history page. Use a native keyset position
    to check an older page. An absent or inconsistent pin or receipt yields
    None. No aggregate is reconstructed or substituted for the stored snapshot.
    """
    if (
        type(version) is not int
        or version < 1
        or not all((principal_id, project_id, constraint_id, revision_id, history_id))
    ):
        return None

    current = constraints.read_constraint(principal_id, constraint_id)
    if (
        current is None
        or current.principal_id != principal_id
        or current.project_id != project_id
        or current.constraint_id != constraint_id
        or current.version < version
    ):
        return None

    revision = constraints.get_revision(principal_id, constraint_id, version)
    if (
        revision is None
        or revision.principal_id != principal_id
        or revision.project_id != project_id
        or revision.constraint_id != constraint_id
        or revision.version != version
        or revision.revision_id != revision_id
        or revision.history_id != history_id
        or revision.bic != expected_bic
        or revision.responsible != expected_responsible
    ):
        return None

    receipts = constraints.list_history(
        principal_id, constraint_id, limit=MAX_HISTORY_PAGE_SIZE, after=history_after
    )
    for receipt in receipts:
        if receipt.history_id == history_id:
            if (
                receipt.constraint_id == constraint_id
                and receipt.revision_id == revision_id
                and receipt.outcome is ConstraintMutationOutcome.APPLIED
                and receipt.before_version < receipt.after_version == version
            ):
                return ConstraintRevisionMetadata(
                    project_id, constraint_id, version, revision_id, history_id
                )
            return None
    return None

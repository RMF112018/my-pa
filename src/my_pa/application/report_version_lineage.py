"""Check a specific, integrity-verified report association without returning report data."""

from __future__ import annotations

from typing import TYPE_CHECKING

from my_pa.domain.reports.values import ReportAssociation
from my_pa.domain.reports.vocabulary import AssociationVerification, LifecycleState

if TYPE_CHECKING:
    from my_pa.contracts.ports import GeneralReportRepository


def matches_report_association(
    reports: GeneralReportRepository,
    *,
    principal_id: str,
    report_id: str,
    version_id: str,
    manifest_sha256: str,
    decoded_sha256: str,
    ordinal: int,
    association: ReportAssociation,
) -> bool:
    """Check an exact stored link and current target membership in one authorized transaction.

    Require materialized content verified by the read port. Its errors propagate.
    A target version reference is compared as recorded, not independently verified.
    False means insufficient evidence, never historical absence. This is not a grant.
    """
    if (
        not principal_id
        or not report_id
        or not version_id
        or not manifest_sha256
        or not decoded_sha256
        or type(ordinal) is not int
        or ordinal < 0
        or association.verification is not AssociationVerification.VERIFIED
    ):
        return False
    stored = reports.read_version(report_id, principal_id=principal_id, version_id=version_id)
    if (
        stored is None
        or stored.root.report_id != report_id
        or stored.root.lifecycle_state is not LifecycleState.ACTIVE
        or stored.version.report_id != report_id
        or stored.version.version_id != version_id
        or stored.version.content_id != stored.content_id
        or stored.version.manifest_sha256 != manifest_sha256
        or not stored.content.materialized
        or stored.content.decoded_sha256 != decoded_sha256
        or ordinal >= len(stored.associations)
        or stored.associations[ordinal] != association
    ):
        return False
    target = (association.target_kind, association.target_ref)
    return target in reports.resolve_association_targets((target,), principal_id=principal_id)

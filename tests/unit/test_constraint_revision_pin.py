"""Check Constraint pin scope, party order, and receipt binding."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from my_pa.application.constraint_revision_pin import (
    ConstraintRevisionMetadata,
    verify_constraint_revision_pin,
)
from my_pa.application.constraints import MAX_HISTORY_PAGE_SIZE
from my_pa.contracts.ports import ConstraintManagementRepository
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ConstraintRecordQuality,
)
from my_pa.domain.project_controls.history import (
    ConstraintMutationActor,
    ConstraintMutationOperation,
    ConstraintMutationOutcome,
)
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.project_controls.read_models import (
    ConstraintHistoryPosition,
    ConstraintHistoryRow,
    PersistedConstraintRecord,
)
from my_pa.domain.project_controls.revision import ConstraintRevision

OWNER = "prn_aaaaaaaa"
OTHER_OWNER = "prn_bbbbbbbb"
PROJECT = "prj_aaaaaaaa"
OTHER_PROJECT = "prj_bbbbbbbb"
CONSTRAINT = "cst_aaaaaaaa"
REVISION = "crev_aaaaaaaa"
HISTORY = "chst_aaaaaaaa"
WHEN = datetime(2026, 1, 2, tzinfo=UTC)
BIC = (PartyRef(kind=PartyKind.PRINCIPAL), PartyRef(kind=PartyKind.UNRESOLVED, label="Supplier"))

ROOT = PersistedConstraintRecord(
    constraint_id=CONSTRAINT,
    principal_id=OWNER,
    project_id=PROJECT,
    lifecycle_state=ConstraintLifecycleState.CLOSED,
    record_quality=ConstraintRecordQuality.LEGACY_INCOMPLETE,
    origin=ConstraintOrigin.LEGACY_WORKBOOK_IMPORT,
    version=3,
    created_at=WHEN,
    updated_at=WHEN,
)
SNAPSHOT = ConstraintRevision(
    revision_id=REVISION,
    principal_id=OWNER,
    constraint_id=CONSTRAINT,
    project_id=PROJECT,
    history_id=HISTORY,
    version=2,
    lifecycle_state=ROOT.lifecycle_state,
    origin=ROOT.origin,
    record_quality=ROOT.record_quality,
    recorded_at=WHEN,
    bic=BIC,
)
RECEIPT = ConstraintHistoryRow(
    history_id=HISTORY,
    constraint_id=CONSTRAINT,
    operation=ConstraintMutationOperation.UPDATE,
    actor=ConstraintMutationActor.PRINCIPAL,
    outcome=ConstraintMutationOutcome.APPLIED,
    before_version=1,
    after_version=2,
    occurred_at=WHEN,
    revision_id=REVISION,
    safe_failure_reason=None,
)


@pytest.fixture
def repository() -> Mock:
    result = Mock(spec_set=ConstraintManagementRepository)
    result.read_constraint.return_value = ROOT
    result.get_revision.return_value = SNAPSHOT
    result.list_history.return_value = (RECEIPT,)
    return result


def _verify(
    repository: ConstraintManagementRepository,
    *,
    version: int = 2,
    history_after: ConstraintHistoryPosition | None = None,
) -> ConstraintRevisionMetadata | None:
    return verify_constraint_revision_pin(
        repository,
        principal_id=OWNER,
        project_id=PROJECT,
        constraint_id=CONSTRAINT,
        version=version,
        revision_id=REVISION,
        history_id=HISTORY,
        expected_bic=BIC,
        expected_responsible=(),
        history_after=history_after,
    )


def test_exact_legacy_snapshot_consumes_one_bounded_history_page(repository: Mock) -> None:
    position = ConstraintHistoryPosition(WHEN, "chst_bbbbbbbb")
    assert _verify(repository, history_after=position) == ConstraintRevisionMetadata(
        PROJECT, CONSTRAINT, 2, REVISION, HISTORY
    )
    repository.read_constraint.assert_called_once_with(OWNER, CONSTRAINT)
    repository.get_revision.assert_called_once_with(OWNER, CONSTRAINT, 2)
    repository.list_history.assert_called_once_with(
        OWNER, CONSTRAINT, limit=MAX_HISTORY_PAGE_SIZE, after=position
    )
    repository.get.assert_not_called()


@pytest.mark.parametrize("version", [0, -1, True])
def test_invalid_version_stops_before_read(repository: Mock, version: int) -> None:
    assert _verify(repository, version=version) is None
    repository.read_constraint.assert_not_called()


@pytest.mark.parametrize(
    "root",
    [
        None,
        replace(ROOT, project_id=None),
        replace(ROOT, project_id=OTHER_PROJECT),
        replace(ROOT, principal_id=OTHER_OWNER),
        replace(ROOT, version=1),
    ],
)
def test_wrong_current_boundary_blocks_revision_lookup(
    repository: Mock, root: PersistedConstraintRecord | None
) -> None:
    repository.read_constraint.return_value = root
    assert _verify(repository) is None
    repository.get_revision.assert_not_called()


@pytest.mark.parametrize(
    "revision",
    [
        None,
        replace(SNAPSHOT, project_id=OTHER_PROJECT),
        replace(SNAPSHOT, principal_id=OTHER_OWNER),
        replace(SNAPSHOT, constraint_id="cst_bbbbbbbb"),
        replace(SNAPSHOT, version=1),
        replace(SNAPSHOT, revision_id="crev_bbbbbbbb"),
        replace(SNAPSHOT, history_id="chst_bbbbbbbb"),
        replace(SNAPSHOT, bic=BIC[::-1]),
        replace(SNAPSHOT, responsible=BIC),
    ],
)
def test_wrong_snapshot_or_party_order_blocks_receipt_lookup(
    repository: Mock, revision: ConstraintRevision | None
) -> None:
    repository.get_revision.return_value = revision
    assert _verify(repository) is None
    repository.list_history.assert_not_called()


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        replace(RECEIPT, history_id="chst_bbbbbbbb"),
        replace(RECEIPT, constraint_id="cst_bbbbbbbb"),
        replace(RECEIPT, revision_id="crev_bbbbbbbb"),
        replace(RECEIPT, after_version=3),
        replace(RECEIPT, before_version=2),
        replace(RECEIPT, outcome=ConstraintMutationOutcome.NO_OP),
    ],
)
def test_absent_or_inconsistent_owning_receipt_is_unavailable(
    repository: Mock, receipt: ConstraintHistoryRow | None
) -> None:
    repository.list_history.return_value = () if receipt is None else (receipt,)
    assert _verify(repository) is None


def test_store_error_propagates(repository: Mock) -> None:
    repository.list_history.side_effect = RuntimeError("repository unavailable")
    with pytest.raises(RuntimeError, match="repository unavailable"):
        _verify(repository)

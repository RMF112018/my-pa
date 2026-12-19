"""Verify native Constraint snapshots and receipts in disposable PostgreSQL."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace

import pytest
from sqlalchemy import Engine

from my_pa.application.constraint_revision_pin import (
    ConstraintRevisionMetadata,
    verify_constraint_revision_pin,
)
from my_pa.contracts.ports import ConstraintManagementRepository
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ConstraintRecordQuality,
)
from my_pa.domain.project_controls.history import (
    ConstraintHistoryEntry,
    ConstraintMutationActor,
    ConstraintMutationOperation,
    ConstraintMutationOutcome,
)
from my_pa.domain.project_controls.revision import ConstraintRevision
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.constraints import (
    SqlAlchemyConstraintManagementUnitOfWork,
    SqlConstraintManagementRepository,
)
from tests.database.test_constraint_management_service import (
    ENTITY_PARTY,
    PRINCIPAL_A,
    PRINCIPAL_B,
    PRINCIPAL_PARTY,
    PROJECT_A,
    T0,
    _category,
    _draft,
    _service,
    seed,
)
from tests.database.test_constraint_persistence_adapter import _seed_project
from tests.database.test_constraint_read_legacy import _insert_legacy

pytestmark = pytest.mark.database
ACTOR = ConstraintMutationActor.PRINCIPAL


@contextmanager
def _snapshot(engine: Engine) -> Iterator[ConstraintManagementRepository]:
    reader = engine.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
    with SqlAlchemyConstraintManagementUnitOfWork(reader) as uow:
        yield uow.constraints


def _published_and_corrected(engine: Engine) -> tuple[ConstraintRevision, ConstraintRevision]:
    seed(engine)
    service = _service(engine)
    draft = _draft(
        engine,
        _category(engine),
        bic=(PRINCIPAL_PARTY, ENTITY_PARTY),
        responsible=(ENTITY_PARTY, PRINCIPAL_PARTY),
    )
    initial = service.publish(
        principal_id=PRINCIPAL_A,
        constraint_id=draft.constraint_id,
        expected_version=draft.version,
        actor=ACTOR,
    )
    revised = service.update(
        principal_id=PRINCIPAL_A,
        constraint_id=draft.constraint_id,
        expected_version=initial.record.version,
        actor=ACTOR,
        values={"bic": initial.record.bic[::-1], "responsible": initial.record.responsible[::-1]},
    )
    assert initial.receipt.revision_id is not None
    assert revised.receipt.revision_id is not None
    return (
        ConstraintRevision.from_constraint(
            initial.record,
            revision_id=initial.receipt.revision_id,
            history_id=initial.receipt.history_id,
            recorded_at=initial.receipt.recorded_at,
        ),
        ConstraintRevision.from_constraint(
            revised.record,
            revision_id=revised.receipt.revision_id,
            history_id=revised.receipt.history_id,
            recorded_at=revised.receipt.recorded_at,
        ),
    )


def _verify(
    repository: ConstraintManagementRepository,
    pin: ConstraintRevision,
    *,
    principal_id: str = PRINCIPAL_A,
    project_id: str = PROJECT_A,
) -> ConstraintRevisionMetadata | None:
    return verify_constraint_revision_pin(
        repository,
        principal_id=principal_id,
        project_id=project_id,
        constraint_id=pin.constraint_id,
        version=pin.version,
        revision_id=pin.revision_id,
        history_id=pin.history_id,
        expected_bic=pin.bic,
        expected_responsible=pin.responsible,
    )


def test_party_only_correction_keeps_two_distinct_verified_revisions(db_engine: Engine) -> None:
    prior, corrected = _published_and_corrected(db_engine)
    assert prior.lifecycle_state is corrected.lifecycle_state
    assert corrected.version == prior.version + 1
    assert prior.bic == corrected.bic[::-1] and prior.bic != corrected.bic
    assert prior.responsible == corrected.responsible[::-1]
    assert prior.responsible != corrected.responsible

    with _snapshot(db_engine) as repository:
        for pin in (prior, corrected):
            result = _verify(repository, pin)
            assert result is not None
            assert asdict(result) == {
                "project_id": PROJECT_A,
                "constraint_id": pin.constraint_id,
                "version": pin.version,
                "revision_id": pin.revision_id,
                "history_id": pin.history_id,
            }
        assert _verify(repository, replace(corrected, bic=prior.bic)) is None
        assert _verify(repository, replace(corrected, responsible=prior.responsible)) is None


def test_wrong_scope_history_or_missing_revision_withholds_the_pin(db_engine: Engine) -> None:
    prior, corrected = _published_and_corrected(db_engine)
    sibling = issue_identifier(IdKind.PROJECT)
    with db_engine.begin() as connection:
        _seed_project(connection, PRINCIPAL_A, sibling)

    with _snapshot(db_engine) as repository:
        assert _verify(repository, corrected) is not None
        assert _verify(repository, corrected, principal_id=PRINCIPAL_B) is None
        assert _verify(repository, corrected, project_id=sibling) is None
        assert _verify(repository, replace(corrected, history_id=prior.history_id)) is None
        assert _verify(repository, replace(corrected, revision_id=prior.revision_id)) is None
        missing = repository.get_revision(PRINCIPAL_A, corrected.constraint_id, 99)
        assert missing is None
        assert _verify(repository, replace(corrected, version=99)) is None


def _legacy_snapshot(
    engine: Engine, *, applied: bool, receipt_project: str | None = PROJECT_A
) -> ConstraintRevision:
    seed(engine)
    revision = ConstraintRevision(
        revision_id=issue_identifier(IdKind.PROJECT_CONSTRAINT_REVISION),
        principal_id=PRINCIPAL_A,
        constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT),
        history_id=issue_identifier(IdKind.PROJECT_CONSTRAINT_HISTORY),
        version=1,
        lifecycle_state=ConstraintLifecycleState.CLOSED,
        origin=ConstraintOrigin.LEGACY_WORKBOOK_IMPORT,
        record_quality=ConstraintRecordQuality.LEGACY_INCOMPLETE,
        recorded_at=T0,
        project_id=PROJECT_A,
        constraint_code="7.03",
    )
    with engine.begin() as connection:
        _insert_legacy(
            connection,
            principal_id=PRINCIPAL_A,
            project_id=PROJECT_A,
            constraint_id=revision.constraint_id,
            lifecycle_state=revision.lifecycle_state.value,
            constraint_code=revision.constraint_code,
        )
        repository = SqlConstraintManagementRepository(connection)
        repository.insert_history(
            PRINCIPAL_A,
            ConstraintHistoryEntry(
                history_id=revision.history_id,
                principal_id=PRINCIPAL_A,
                project_id=receipt_project,
                constraint_id=revision.constraint_id,
                operation=ConstraintMutationOperation.CREATE,
                actor=ConstraintMutationActor.SYSTEM,
                outcome=ConstraintMutationOutcome.APPLIED
                if applied
                else ConstraintMutationOutcome.NO_OP,
                before_version=0 if applied else 1,
                after_version=1,
                occurred_at=T0,
                recorded_at=T0,
                revision_id=revision.revision_id if applied else None,
            ),
        )
        repository.insert_revision(PRINCIPAL_A, revision)
    return revision


def test_incomplete_legacy_snapshot_verifies_without_rebuilding_an_aggregate(
    db_engine: Engine,
) -> None:
    legacy = _legacy_snapshot(db_engine, applied=True)
    with _snapshot(db_engine) as repository:
        stored = repository.get_revision(PRINCIPAL_A, legacy.constraint_id, legacy.version)
        assert stored == legacy
        assert stored.description is None and stored.completion_date is None
        assert _verify(repository, legacy) == ConstraintRevisionMetadata(
            PROJECT_A, legacy.constraint_id, legacy.version, legacy.revision_id, legacy.history_id
        )


def test_persisted_but_unapplied_receipt_cannot_corroborate_the_pin(db_engine: Engine) -> None:
    revision = _legacy_snapshot(db_engine, applied=False)
    with _snapshot(db_engine) as repository:
        assert repository.get_revision(PRINCIPAL_A, revision.constraint_id, 1) == revision
        assert _verify(repository, revision) is None


@pytest.mark.parametrize("receipt_project", [None, "prj_bbbbbbbb"])
def test_mismatched_receipt_project_withholds_an_otherwise_valid_pin(
    db_engine: Engine, receipt_project: str | None
) -> None:
    assert receipt_project != PROJECT_A
    revision = _legacy_snapshot(db_engine, applied=True, receipt_project=receipt_project)
    with _snapshot(db_engine) as repository:
        assert repository.get_revision(PRINCIPAL_A, revision.constraint_id, 1) == revision
        assert _verify(repository, revision) is None


def test_receipt_lookup_binds_the_exact_version_and_both_ids(db_engine: Engine) -> None:
    prior, corrected = _published_and_corrected(db_engine)
    with _snapshot(db_engine) as repository:
        assert repository.confirms_revision_receipt(PRINCIPAL_A, corrected)
        assert not repository.confirms_revision_receipt(PRINCIPAL_B, corrected)
        for other in (
            replace(corrected, history_id=prior.history_id),
            replace(corrected, revision_id=prior.revision_id),
            replace(corrected, version=prior.version),
            replace(corrected, constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT)),
        ):
            assert not repository.confirms_revision_receipt(PRINCIPAL_A, other)

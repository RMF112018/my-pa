"""Verify pinned report associations on the native PostgreSQL read path."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import Engine, delete

from my_pa.application.report_version_lineage import matches_report_association
from my_pa.contracts.ports import GeneralReportRepository, ReportIntegrityError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.publication import PublicationResult, RequestedAssociation
from my_pa.domain.reports.revision import ReportPatch, UpdateResult
from my_pa.domain.reports.values import ReportAssociation
from my_pa.domain.reports.vocabulary import (
    AssociationTargetKind,
    AssociationVerification,
    LifecycleOperation,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.reports import SqlGeneralReportRepository
from my_pa.infrastructure.persistence.tables import projects
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from my_pa.infrastructure.report_content_stores.filesystem import FilesystemReportContentStore
from tests.conftest import operator
from tests.database.test_reports_general_application import _send, _service
from tests.database.test_reports_general_mutation import _transition, _update
from tests.database.test_reports_general_persistence import (
    PRINCIPAL_A,
    PRINCIPAL_B,
    _project,
    _publish_committed,
    _request,
    _tamper,
)
from tests.transports import mcp_transport

pytestmark = pytest.mark.database


def _project_link(engine: Engine) -> RequestedAssociation:
    return RequestedAssociation(
        AssociationTargetKind.PROJECT, _project(engine, PRINCIPAL_A), "about"
    )


@contextmanager
def _snapshot(engine: Engine) -> Iterator[GeneralReportRepository]:
    reader = engine.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
    with SqlAlchemyUnitOfWork(reader, audit=SqlAlchemyAuditSink(engine)) as uow:
        yield uow.general_reports


def _matches(
    reports: GeneralReportRepository,
    receipt: PublicationResult | UpdateResult,
    link: ReportAssociation,
    *,
    ordinal: int = 0,
    principal: str = PRINCIPAL_A,
) -> bool:
    pin = receipt.receipt if isinstance(receipt, PublicationResult) else receipt
    return matches_report_association(
        reports,
        principal_id=principal,
        report_id=pin.report_id,
        version_id=pin.version_id,
        manifest_sha256=receipt.manifest_sha256,
        decoded_sha256=receipt.decoded_sha256,
        ordinal=ordinal,
        association=link,
    )


def test_exact_inline_versions_and_association_ordinal(migrated_engine: Engine) -> None:
    first_target = _project_link(migrated_engine)
    next_target = _project_link(migrated_engine)
    published = _publish_committed(
        migrated_engine, _request(associations=(first_target, next_target)), "inline-first"
    )
    report_id = published.receipt.report_id
    later = _update(
        migrated_engine,
        report_id,
        1,
        ReportPatch(title="Synthetic later report", associations=(next_target,)),
        "inline-later",
    )
    first_link = first_target.as_stored(AssociationVerification.VERIFIED)
    next_link = next_target.as_stored(AssociationVerification.VERIFIED)

    stranger = operator(PRINCIPAL_B)
    with mcp_transport(_service(migrated_engine), stranger) as public:
        before = _send(public, stranger, Capability.REPORTS_READ, {"report_id": report_id})
        with _snapshot(migrated_engine) as reports:
            assert _matches(reports, published, first_link) is True
            assert _matches(reports, published, next_link, ordinal=1) is True
            assert _matches(reports, later, next_link) is True
            assert _matches(reports, published, first_link, ordinal=1) is False
            assert _matches(reports, later, first_link) is False
            assert _matches(reports, published, first_link, principal=PRINCIPAL_B) is False
            assert (
                _matches(
                    reports, replace(published, manifest_sha256=later.manifest_sha256), first_link
                )
                is False
            )
        after = _send(public, stranger, Capability.REPORTS_READ, {"report_id": report_id})
    for public_read in (before, after):
        assert public_read["error"]["code"] == "not_found"
        assert public_read["error"]["safe_details"] == ["artifact_id"]
        assert public_read.get("result") is None


@pytest.mark.parametrize("operation", [LifecycleOperation.ARCHIVE, LifecycleOperation.DELETE])
def test_inactive_roots_refuse_even_an_exact_pin(
    migrated_engine: Engine, operation: LifecycleOperation
) -> None:
    target = _project_link(migrated_engine)
    published = _publish_committed(
        migrated_engine, _request(associations=(target,)), "inactive-pin"
    )
    link = target.as_stored(AssociationVerification.VERIFIED)
    with _snapshot(migrated_engine) as reports:
        assert _matches(reports, published, link) is True

    _transition(
        migrated_engine,
        operation,
        published.receipt.report_id,
        0,
        "withdraw",
        reason="Synthetic withdrawal.",
    )
    with (
        _snapshot(migrated_engine) as reports,
        patch.object(
            reports, "resolve_association_targets", wraps=reports.resolve_association_targets
        ) as resolve,
    ):
        assert _matches(reports, published, link) is False
        resolve.assert_not_called()


def test_stored_association_refuses_after_its_project_disappears(migrated_engine: Engine) -> None:
    target = _project_link(migrated_engine)
    published = _publish_committed(
        migrated_engine, _request(associations=(target,)), "missing-project"
    )
    link = target.as_stored(AssociationVerification.VERIFIED)
    with _snapshot(migrated_engine) as reports:
        assert _matches(reports, published, link) is True

    with migrated_engine.begin() as connection:
        removed = connection.execute(
            delete(projects)
            .where(
                projects.c.project_id == target.target_ref, projects.c.principal_id == PRINCIPAL_A
            )
            .returning(projects.c.project_id)
        ).scalar_one()
        assert removed == target.target_ref

    with _snapshot(migrated_engine) as reports:
        stored = reports.read_version(
            published.receipt.report_id,
            principal_id=PRINCIPAL_A,
            version_id=published.receipt.version_id,
        )
        assert stored is not None and stored.associations == (link,)
        assert _matches(reports, published, link) is False


def test_managed_metadata_refuses_without_materializing_bytes(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    target = _project_link(migrated_engine)
    store = FilesystemReportContentStore(tmp_path)
    with migrated_engine.begin() as connection:
        published = SqlGeneralReportRepository(connection).publish(
            _request(associations=(target,)),
            principal_id=PRINCIPAL_A,
            creator=derive_creator(CreatorKind.LOCAL_PRINCIPAL, PRINCIPAL_A),
            idempotency_key="managed-pin",
            recorded_at=datetime(2026, 11, 4, 12, tzinfo=UTC),
            correlation_id=issue_identifier(IdKind.CORRELATION),
            audit_id=issue_identifier(IdKind.AUDIT),
            content_store=store,
            inline_max_bytes=1,
        )
    assert store.has(published.content_id)
    link = target.as_stored(AssociationVerification.VERIFIED)
    with _snapshot(migrated_engine) as reports:
        stored = reports.read_version(
            published.receipt.report_id,
            principal_id=PRINCIPAL_A,
            version_id=published.receipt.version_id,
        )
        assert stored is not None
        assert stored.content.materialized is False
        assert stored.content.body is None
        assert stored.content.decoded_sha256 == published.decoded_sha256
        assert stored.associations == (link,)
        with patch.object(
            reports, "resolve_association_targets", wraps=reports.resolve_association_targets
        ) as resolve:
            assert _matches(reports, published, link) is False
            resolve.assert_not_called()


def test_corrupt_manifest_propagates_native_integrity_error(migrated_engine: Engine) -> None:
    target = _project_link(migrated_engine)
    published = _publish_committed(
        migrated_engine, _request(associations=(target,)), "integrity-pin"
    )
    link = target.as_stored(AssociationVerification.VERIFIED)
    with _snapshot(migrated_engine) as reports:
        assert _matches(reports, published, link) is True

    _tamper(
        migrated_engine,
        "report_version_manifests",
        "UPDATE knowledge.report_version_manifests SET manifest = manifest || "
        '\'{"title": "Corrupted synthetic title"}\'::jsonb WHERE version_id = :v',
        {"v": published.receipt.version_id},
    )
    with _snapshot(migrated_engine) as reports, pytest.raises(ReportIntegrityError):
        _matches(reports, published, link)

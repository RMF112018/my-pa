"""Verify exact Capture ancestry using both native ports in one read snapshot."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from unittest.mock import patch

import pytest

from my_pa.application.capture_version_lineage import capture_version_lineage
from my_pa.application.commands import ArchiveCapture, CreateCapture, ReviseCapture
from my_pa.contracts.ports import UnitOfWork
from my_pa.domain.capture.version import digest_of
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.lineage.backfill import CaptureVersionPin
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.database.lineage_issue_harness import OTHER_PRINCIPAL, PRINCIPAL, LineageRuntime
from tests.database.lineage_record_harness import capture, restricted_capture_version

pytestmark = pytest.mark.database


@pytest.fixture
def runtime(disposable_database: str) -> Iterator[LineageRuntime]:
    composed = LineageRuntime(disposable_database)
    try:
        yield composed
    finally:
        composed.close()


def _create_and_revise(
    runtime: LineageRuntime, project_id: str | None
) -> tuple[CaptureVersionPin, CaptureVersionPin]:
    original = "Synthetic original capture."
    revised = "Synthetic corrected capture with café."
    first = runtime.ok(
        CreateCapture(text=original, project_id=project_id, idempotency_key="chain-create")
    )
    root = str(first["capture_id"])
    second = runtime.ok(
        ReviseCapture(capture_id=root, text=revised, idempotency_key="chain-revise")
    )
    return (
        CaptureVersionPin(str(first["version_id"]), root, 1, digest_of(original)),
        CaptureVersionPin(str(second["version_id"]), root, 2, digest_of(revised)),
    )


@contextmanager
def _read_snapshot(runtime: LineageRuntime) -> Iterator[UnitOfWork]:
    engine = runtime.engine.execution_options(isolation_level="REPEATABLE READ")
    with SqlAlchemyUnitOfWork(engine, audit=SqlAlchemyAuditSink(runtime.audit_engine)) as uow:
        yield uow


def test_exact_prior_and_current_pins_return_metadata(runtime: LineageRuntime) -> None:
    project = runtime.project("exact-pin")
    first, second = _create_and_revise(runtime, project)

    with _read_snapshot(runtime) as uow:
        for pin, expected in ((first, (first,)), (second, (second, first))):
            result = capture_version_lineage(
                uow.captures,
                uow.record_lineage,
                pin,
                principal_id=PRINCIPAL,
                project_id=project,
                limit=pin.version_number,
            )
            assert result == expected
            for revision in result:
                assert set(asdict(revision)) == {
                    "capture_id",
                    "version_id",
                    "version_number",
                    "content_sha256",
                }


def test_wrong_scope_missing_pin_or_changed_digest_withholds_all(runtime: LineageRuntime) -> None:
    project = runtime.project("pin-owner")
    other_project = runtime.project("wrong-project")
    first, second = _create_and_revise(runtime, project)
    other_root, _, _ = capture(runtime, "different-root")
    unknown_root = issue_identifier(IdKind.CAPTURE)
    unknown_version = issue_identifier(IdKind.CAPTURE_VERSION)

    with _read_snapshot(runtime) as uow:
        for principal, scope, pin, budget in (
            (PRINCIPAL, project, replace(second, content_sha256=first.content_sha256), 2),
            (PRINCIPAL, project, replace(second, capture_id=other_root), 2),
            (PRINCIPAL, project, replace(second, capture_id=unknown_root), 2),
            (PRINCIPAL, project, replace(second, version_id=unknown_version), 2),
            (OTHER_PRINCIPAL, project, second, 2),
            (PRINCIPAL, other_project, second, 2),
            (PRINCIPAL, None, second, 2),
            (PRINCIPAL, project, second, 1),
        ):
            result = capture_version_lineage(
                uow.captures,
                uow.record_lineage,
                pin,
                principal_id=principal,
                project_id=scope,
                limit=budget,
            )
            assert result is None


def test_unassigned_project_only_matches_unassigned_scope(runtime: LineageRuntime) -> None:
    first, second = _create_and_revise(runtime, None)
    project = runtime.project("assigned")

    with _read_snapshot(runtime) as uow:
        for scope, expected in ((None, (second, first)), (project, None)):
            result = capture_version_lineage(
                uow.captures,
                uow.record_lineage,
                second,
                principal_id=PRINCIPAL,
                project_id=scope,
                limit=2,
            )
            assert result == expected


@pytest.mark.parametrize("blocked", ["archived", "restricted"])
def test_blocked_root_denies_historical_pin_without_loading_content(
    runtime: LineageRuntime, blocked: str
) -> None:
    project = runtime.project("blocked-root")
    first, second = _create_and_revise(runtime, project)
    with _read_snapshot(runtime) as uow:
        assert capture_version_lineage(
            uow.captures,
            uow.record_lineage,
            first,
            principal_id=PRINCIPAL,
            project_id=project,
            limit=2,
        ) == (first,)

    if blocked == "archived":
        runtime.ok(
            ArchiveCapture(
                capture_id=first.capture_id,
                expected_lifecycle_revision=0,
                idempotency_key="chain-archive",
                reason="Synthetic archive.",
            )
        )
        blocked_pin = second
    else:
        version = restricted_capture_version(runtime.engine, second.version_id)
        blocked_pin = CaptureVersionPin(version, first.capture_id, 3, second.content_sha256)

    with _read_snapshot(runtime) as uow:
        capture_repository = uow.captures
        lineage_repository = uow.record_lineage
        roots = (first.capture_id,)
        if blocked == "archived":
            assert lineage_repository.archived_capture_roots(PRINCIPAL, roots) == frozenset(roots)
        else:
            assert lineage_repository.restricted_capture_roots(PRINCIPAL, roots) == frozenset(roots)
        with patch.object(capture_repository, "version", wraps=capture_repository.version) as read:
            for pin in (first, blocked_pin):
                result = capture_version_lineage(
                    capture_repository,
                    lineage_repository,
                    pin,
                    principal_id=PRINCIPAL,
                    project_id=project,
                    limit=3,
                )
                assert result is None
            read.assert_not_called()

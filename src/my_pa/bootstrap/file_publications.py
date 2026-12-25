"""BWFP WP6: composes bulk file publication for the gateway and for its worker plane.

Off unless `MY_PA_FILES_PUBLICATION_ENABLED` is on, and then still beginning nothing
new until `MY_PA_FILES_PUBLICATION_ADMITTING` is on too.

The publications have an engine of their own. A request already holds a connection
of the gateway's pool when the ledger opens its transaction; taking the second one
from the same small pool would let enough requests at once wait for each other.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from sqlalchemy import Engine

from my_pa.application.file_publication import FilePublicationLedger
from my_pa.application.file_publication_approval import (
    FilePublicationRequester,
    PublicationApprovals,
)
from my_pa.application.file_publication_observers import PublicationObservers
from my_pa.application.file_publication_operations import FilePublicationOperations
from my_pa.application.file_publication_staging import FilePublicationStaging, PublicationTickets
from my_pa.application.file_publication_status import FilePublicationStatus
from my_pa.application.file_publication_worker import FilePublicationWorker
from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.ports import UnitOfWork
from my_pa.domain.files.publication_ledger import LIBERAL_BUDGET, PublicationLimits
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from my_pa.infrastructure.security.remote_oauth import DurableRemoteClientStanding

__all__ = [
    "FILE_PUBLICATIONS_LOCK_KEY",
    "ComposedFilePublications",
    "compose_file_publications",
    "file_publication_approvals",
    "file_publication_pass",
]

FILE_PUBLICATIONS_LOCK_KEY: Final = advisory_lock_key(b"my-pa-file-publications")


@dataclass(frozen=True, slots=True)
class ComposedFilePublications:
    """What a serving process needs, over one engine that its owner disposes."""

    engine: Engine
    ledger: FilePublicationLedger
    staging: FilePublicationStaging
    operations: FilePublicationOperations
    unit_of_work: Callable[[], UnitOfWork]


def compose_file_publications(
    settings: Settings, workspaces: Sequence[ComposedFileWorkspace], *, audit_engine: Engine
) -> ComposedFilePublications | None:
    """The publications over `workspaces`, or `None` while the switch is off."""
    if not settings.files_publication_enabled or not workspaces:
        return None
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    audit = SqlAlchemyAuditSink(audit_engine)

    def unit_of_work() -> UnitOfWork:
        return SqlAlchemyUnitOfWork(engine, audit=audit)

    limits = PublicationLimits(admitting=settings.files_publication_admitting)
    ledger = _ledger(settings, workspaces, unit_of_work, limits)
    staging = FilePublicationStaging(ledger, limits=limits)
    return ComposedFilePublications(
        engine=engine,
        ledger=ledger,
        staging=staging,
        operations=FilePublicationOperations(
            ledger=ledger,
            staging=staging,
            status=FilePublicationStatus(unit_of_work=unit_of_work, limits=limits),
            workspaces=workspaces,
            limits=limits,
            observers=PublicationObservers(
                settings.files_publication_observer_assignments(),
                workspaces=workspaces,
                standing=_standing(settings, engine),
            ),
        ),
        unit_of_work=unit_of_work,
    )


def _standing(settings: Settings, engine: Engine) -> DurableRemoteClientStanding | None:
    """What a remote client may do now, read from its registration."""
    if not settings.oauth_audience.strip():
        return None
    return DurableRemoteClientStanding(
        connections=engine.begin,
        resource=settings.oauth_audience,
        scopes=frozenset(settings.oauth_scopes.split()),
    )


def _ledger(
    settings: Settings,
    workspaces: Sequence[ComposedFileWorkspace],
    unit_of_work: Callable[[], UnitOfWork],
    limits: PublicationLimits,
) -> FilePublicationLedger:
    host = settings.remote_mcp_public_host.strip()
    return FilePublicationLedger(
        workspaces=workspaces,
        unit_of_work=unit_of_work,
        budgets=(LIBERAL_BUDGET,),
        limits=limits,
        tickets=PublicationTickets(f"https://{host}" if host else None),
    )


def file_publication_approvals(
    settings: Settings,
    workspaces: Sequence[ComposedFileWorkspace],
    unit_of_work: Callable[[], UnitOfWork],
    *,
    principal_id: str,
) -> PublicationApprovals | None:
    """The ledger's part in the operator's decisions, or `None` while the switch is off.

    Without it the operator refuses every publication's change and decides the
    others as before.
    """
    if not settings.files_publication_enabled or not workspaces:
        return None
    limits = PublicationLimits(admitting=settings.files_publication_admitting)
    return PublicationApprovals(
        ledger=_ledger(settings, workspaces, unit_of_work, limits), principal_id=principal_id
    )


def file_publication_pass(
    settings: Settings,
    publications: ComposedFilePublications,
    workspaces: Sequence[ComposedFileWorkspace],
    *,
    name: str,
    stopping: Callable[[], bool] = lambda: False,
) -> Callable[[str], int]:
    """One pass of the `publications` plane: how many publications or requests it moved.

    It installs into the `direct` workspaces, and asks the operator for what the
    `approval` ones need; it can write to none of those. Between two files or two
    batches it ends early once `stopping` says so.
    """
    worker = FilePublicationWorker(
        name=name,
        ledger=publications.ledger,
        workspaces=workspaces,
        standing=_standing(settings, publications.engine),
        remote_writes_enabled=settings.remote_writes_enabled,
        stopping=stopping,
    )
    requester = FilePublicationRequester(
        ledger=publications.ledger,
        workspaces=workspaces,
        unit_of_work=publications.unit_of_work,
        ttl=timedelta(seconds=settings.files_approval_ttl_seconds),
        name=f"{name}-requester",
        stopping=stopping,
    )

    def run_once(principal_id: str) -> int:
        moved = 0 if worker.run_once(principal_id) is None else 1
        return moved + requester.run_once(principal_id)

    return run_once

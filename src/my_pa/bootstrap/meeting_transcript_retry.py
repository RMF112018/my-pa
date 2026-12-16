"""FFX: the transcript publication retry step's composition.

The cycles plane (`apps/worker.py`) composes `transcript_retry_sweep` once when
`MY_PA_TRANSCRIPT_RETRY_ENABLED` is on and runs one pass per
`MY_PA_TRANSCRIPT_RETRY_INTERVAL_SECONDS` under its own session advisory lock
(`TRANSCRIPT_RETRY_LOCK_KEY`). Not a capability: no MCP client can reach it.

* **The files.** The configured transcripts workspace's store
  (`MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID`, composed by
  `composed_file_workspaces` with every containment check) under
  `MY_PA_MEETING_TRANSCRIPTS_PREFIX` -- the folder the attach itself reads, so
  the plan and the attach cannot disagree on which file they mean.
* **The reads** -- the Principal's Meetings (`read_match_candidates`, as the
  backfill), whether a digest is already attached to a Meeting, and whether the
  files plane kept a preimage of a path -- each on its own `READ ONLY`
  connection.
* **The attach** is the backfill's `cli_attacher`: each folder is a
  `meetings.transcript.attach` request through the operator CLI transport and
  `ApplicationService.invoke` (audit row, path and digest checks, versioning,
  record-ready event), on a service composed with the files workspaces and the
  transcript source exactly as the gateway composes them.

The Principal is the fixed local operator (`local_principal`), as for every
cycles-plane step.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Final

from sqlalchemy import Engine

from my_pa.application.file_workspace import FileWorkspaceApplication
from my_pa.application.meeting_transcript_retry import (
    TranscriptRetrySettings,
    TranscriptRetrySweep,
)
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.gateway import composed_file_workspaces, local_principal
from my_pa.bootstrap.meeting_transcript_backfill import cli_attacher, read_match_candidates
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.ports import FileWorkspaceRootError
from my_pa.domain.common.time import utc_now
from my_pa.domain.files.paths import parse_path
from my_pa.infrastructure.jobs.cycle_scheduler import advisory_lock_key
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.file_workspace import SqlFileWorkspaceRepository
from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

__all__ = ["TRANSCRIPT_RETRY_LOCK_KEY", "transcript_retry_sweep"]

#: The session advisory-lock key the retry step contends for.
TRANSCRIPT_RETRY_LOCK_KEY: Final = advisory_lock_key(b"my-pa-transcript-retry")


def transcript_retry_sweep(
    settings: Settings,
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> TranscriptRetrySweep:
    """The retry pass over the transcripts workspace (module docstring).

    Raises `FileWorkspaceRootError` when the transcripts workspace is not
    composed (a misconfigured root, or an id naming no workspace), which the
    worker reports as this step disabled.
    """
    workspace_id = settings.meeting_transcripts_workspace_id
    spaces = composed_file_workspaces(settings, engine)
    space = spaces.get(workspace_id) if workspace_id else None
    if not workspace_id or space is None:
        raise FileWorkspaceRootError("the transcripts workspace is not composed")
    prefix = parse_path(settings.meeting_transcripts_prefix).text
    principal = local_principal()
    principal_id = principal.principal_id
    audit = SqlAlchemyAuditSink(engine)
    service = ApplicationService(
        unit_of_work=lambda: SqlAlchemyUnitOfWork(engine, audit=audit),
        limits=settings.effective_limits(),
        file_workspace=FileWorkspaceApplication(workspaces=tuple(spaces.values())),
        meeting_transcripts_workspace_id=workspace_id,
        meeting_transcripts_prefix=settings.meeting_transcripts_prefix,
    )
    read_only = engine.execution_options(postgresql_readonly=True)

    def attached(meeting_id: str, sha256: str) -> bool:
        with read_only.connect() as connection:
            found = SqlMeetingRepository(connection).read_transcript_by_digest(
                principal_id, meeting_id, sha256
            )
            connection.rollback()
        return found is not None

    def product_history(path: str) -> bool:
        with read_only.connect() as connection:
            page = SqlFileWorkspaceRepository(connection).list_versions(
                principal_id=principal_id, workspace_id=workspace_id, path=path, limit=1
            )
            connection.rollback()
        return bool(page.versions)

    return TranscriptRetrySweep(
        store=space.store,
        settings=TranscriptRetrySettings(
            prefix=prefix,
            lookback_days=settings.transcript_retry_lookback_days,
            max_folders=settings.transcript_retry_max_folders,
            quiet_seconds=settings.transcript_retry_quiet_seconds,
            markerless=settings.transcript_retry_markerless_enabled,
            plaud_state_path=settings.transcript_retry_plaud_state or None,
        ),
        meetings=lambda: read_match_candidates(engine, principal_id),
        attached=attached,
        product_history=product_history,
        attach=cli_attacher(service, principal, clock=clock),
        clock=clock,
    )

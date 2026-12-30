"""MPI-DDEP 07: one piece of work of a prep worker, and the stage it has reached.

`CLAIMING` -> `WANTING_REQUEST` -> `RESEARCHING` -> `HANDING_OVER` -> `ENDED`. A stage is stored
before what it names is begun, so that another process knows after a crash what may have
happened. Only `HANDING_OVER` can have written anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum

__all__ = ["WorkerRun", "WorkerStage"]


class WorkerStage(StrEnum):
    #: The token is stored, and a job may already be claimed with it.
    CLAIMING = "claiming"
    #: A job is claimed. The controller has not said yet what is to be researched.
    WANTING_REQUEST = "wanting_request"
    #: The assignment is made. Its research, or the reader's part, is not there yet.
    RESEARCHING = "researching"
    #: The hand-over has begun, and may have written.
    HANDING_OVER = "handing_over"
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class WorkerRun:
    run_id: str
    worker: str
    claim_token: str = field(repr=False)
    started_at: datetime
    updated_at: datetime
    stage: WorkerStage = WorkerStage.CLAIMING
    job_id: str | None = None
    attempt: int | None = None
    meeting_id: str | None = None
    #: What the roster said of the Meeting at the claim, and its digest. A request names it.
    roster: str | None = None
    roster_sha256: str | None = None
    #: The bytes of the request as it was accepted; a later one changes nothing.
    request: str | None = field(default=None, repr=False)
    assignment_sha256: str | None = None
    return_sha256: str | None = None
    outcome: str | None = None
    reasons: tuple[str, ...] = ()
    #: Every stage with its moment.
    passed: tuple[tuple[str, datetime], ...] = ()
    row_version: int = 1

    @property
    def is_open(self) -> bool:
        return self.stage is not WorkerStage.ENDED

    def moved(self, stage: WorkerStage, at: datetime, **changes: object) -> WorkerRun:
        return replace(
            self,
            stage=stage,
            updated_at=at,
            passed=self.passed if stage is self.stage else (*self.passed, (stage.value, at)),
            row_version=self.row_version + 1,
            **changes,  # type: ignore[arg-type]
        )

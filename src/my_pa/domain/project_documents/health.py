"""WP-PDI-7: native consumer health and the retention plan (PDI-PLAT-18).

Standard library only. Nothing here touches a database, a clock or a model.

**Consumer health.** `project_documents.status` reports every native consumer
apart, so a ready admission never reads as a ready extraction or semantic
index (no false overall PASS):

* `admission` (per kind, WP-PDI-1/2), `semantic` (WP-PDI-4) and `relations`
  (WP-PDI-5) keep their own readiness rules;
* `extraction` (WP-PDI-10) and `classification` (WP-PDI-11) are durable job
  queues. Their readiness is `job_readiness` over the project's job counts:
  `not_started` (no job), `pending` (a job is waiting, leased or deferred
  with a retry that will come), `blocked` (nothing else waits, but a deferred
  job waits on an operator action no retry fixes: no OCR engine, a file over
  the byte limit, or no retry time at all), `degraded` (nothing is waiting
  but some job failed for good) or `ready`. Classification also reports its
  model stage apart (`model_readiness`: `not_requested`, `pending`,
  `degraded` or `ready`) and folds it in: a queue that is otherwise ready is
  `pending` while model work waits or retries, and `degraded` once a model
  stage is exhausted or gave bad output;
* `content_writer` (WP-PDI-12) is one claim row: `not_claimed`,
  `not_started` (claimed, no pass yet), `retrying` (the last pass failed and
  a retry time is set) or `ready`;
* `context` (WP-PDI-6) is a gateway switch: `enabled`, `disabled` or
  `unknown` (the composition did not say).

Each block names its last attempted and last successful instant, its retry
time and its closed failure or pending reasons with counts. Only ids, closed
codes, counts and instants: never a path, a name or a passage.

**Retention.** `plan_retention` is the dry run of PDI-PLAT-18's bounded
retention: the only approved policy is `preserve`, which retains every row
and deletes nothing. Any other policy is refused (`policy_not_approved`), so
no deletion can be inferred from storage optimization; compaction is the
native replay checkpoint (it adds a checkpoint and rewrites nothing).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final

#: The only retention policy approved for PDI (PDI-PLAT-18: default preserve).
PRESERVE: Final = "preserve"
#: The refusal of every other retention policy.
POLICY_NOT_APPROVED: Final = "policy_not_approved"
#: A chain this many generations past its last checkpoint recommends one.
CHECKPOINT_RECOMMENDED_DEPTH: Final = 50


class JobReadiness(StrEnum):
    """A job queue consumer's readiness (module docstring)."""

    NOT_STARTED = "not_started"
    PENDING = "pending"
    BLOCKED = "blocked"
    DEGRADED = "degraded"
    READY = "ready"


class ModelReadiness(StrEnum):
    """The classification model stage's readiness for one project (module docstring)."""

    NOT_REQUESTED = "not_requested"
    PENDING = "pending"
    DEGRADED = "degraded"
    READY = "ready"


class WriterReadiness(StrEnum):
    """The CONTENT writer's readiness for one project (module docstring)."""

    NOT_CLAIMED = "not_claimed"
    NOT_STARTED = "not_started"
    RETRYING = "retrying"
    READY = "ready"


#: Extraction job statuses still waiting for work (`domain.project_documents.extraction`).
EXTRACTION_WAITING: Final = frozenset({"eligible", "queued", "extracting", "deferred"})
#: Classification job statuses still waiting for work.
CLASSIFICATION_WAITING: Final = frozenset({"eligible", "queued", "classifying"})
#: A job status that failed for good.
FAILED: Final = "failed"
#: Extraction deferral reasons that no retry fixes: an operator installs the OCR
#: engine or raises the byte limit (`application.project_document_extraction`), or
#: (WP-PDI-22) the owner supplies the password of an encrypted document.
EXTRACTION_BLOCKING_REASONS: Final = frozenset(
    {"ocr_engine_unavailable", "exceeds_file_byte_limit", "password_required"}
)
#: Model stage states still waiting for work, and those that gave up.
MODEL_WAITING: Final = frozenset({"pending", "retry"})
MODEL_FAILED: Final = frozenset({"exhausted", "bad_output"})
MODEL_DONE: Final = "done"


@dataclass(frozen=True, slots=True)
class JobQueueHealth:
    """One job queue consumer's figures for one project (extraction or classification)."""

    by_status: Mapping[str, int]
    #: Closed reason codes of jobs not settled well (failed, deferred, unsupported), counted.
    reasons: Mapping[str, int]
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    next_retry_at: datetime | None
    #: Extra closed-code counts (classification: the model stage by state).
    detail: Mapping[str, Mapping[str, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WriterHealth:
    """The CONTENT writer claim row of one project, or its absence."""

    claimed: bool
    attempts: int
    failures: int
    failure_code: str | None
    last_pass_at: datetime | None
    last_outcome: str | None
    next_attempt_at: datetime | None
    last_publication_id: str | None
    last_admitted_publication_id: str | None


@dataclass(frozen=True, slots=True)
class ConsumerHealth:
    """The persisted state of the native consumers of one project (the reads port)."""

    extraction: JobQueueHealth
    classification: JobQueueHealth
    writer: WriterHealth | None


def job_readiness(
    by_status: Mapping[str, int],
    waiting: frozenset[str],
    *,
    blocked: int = 0,
    model: ModelReadiness | None = None,
) -> JobReadiness:
    """`not_started`, `pending`, `blocked`, `degraded` or `ready` (module docstring).

    `blocked` counts the waiting jobs no retry will move (they are also counted
    in `by_status`); `model` folds the classification model stage in.
    """
    total = sum(count for count in by_status.values() if count > 0)
    if total == 0:
        return JobReadiness.NOT_STARTED
    if sum(max(by_status.get(status, 0), 0) for status in waiting) > blocked:
        return JobReadiness.PENDING
    if blocked > 0:
        return JobReadiness.BLOCKED
    if by_status.get(FAILED, 0) > 0:
        return JobReadiness.DEGRADED
    if model is ModelReadiness.PENDING:
        return JobReadiness.PENDING
    if model is ModelReadiness.DEGRADED:
        return JobReadiness.DEGRADED
    return JobReadiness.READY


def model_readiness(by_model_state: Mapping[str, int]) -> ModelReadiness:
    """The classification model stage: waiting work first, then given-up work."""
    if any(by_model_state.get(state, 0) > 0 for state in MODEL_WAITING):
        return ModelReadiness.PENDING
    if any(by_model_state.get(state, 0) > 0 for state in MODEL_FAILED):
        return ModelReadiness.DEGRADED
    if by_model_state.get(MODEL_DONE, 0) > 0:
        return ModelReadiness.READY
    return ModelReadiness.NOT_REQUESTED


def writer_readiness(writer: WriterHealth | None) -> WriterReadiness:
    """`not_claimed`, `not_started`, `retrying` or `ready` (module docstring)."""
    if writer is None or not writer.claimed:
        return WriterReadiness.NOT_CLAIMED
    if writer.failure_code is not None:
        return WriterReadiness.RETRYING
    if writer.last_pass_at is None:
        return WriterReadiness.NOT_STARTED
    return WriterReadiness.READY


def context_readiness(enabled: bool | None) -> str:
    """The gateway's context switch as a readiness word (`unknown` when not composed)."""
    if enabled is None:
        return "unknown"
    return "enabled" if enabled else "disabled"


class RetentionRefusedError(Exception):
    """A retention policy that is not approved (`policy_not_approved`)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class RetentionPlan:
    """The dry run of one project's retention under one policy: counts only."""

    policy: str
    #: Rows per native table kept for this project (every one, under `preserve`).
    retained: Mapping[str, int]
    #: Rows per table the policy would delete (always empty under `preserve`).
    deletable: Mapping[str, int]
    #: Admissions per state (`active`, `dependency_only`, `superseded`, `failed`, ...).
    admissions: Mapping[str, int]
    #: CONTENT chain generations past the last native checkpoint (`None`: no CONTENT head).
    generations_since_checkpoint: int | None
    checkpoint_recommended: bool
    #: Valid objects kept as history that are no longer current (never deleted).
    stale_objects: int
    invalidated_objects: int
    mode: str = "dry_run"


def plan_retention(
    *,
    policy: str,
    retained: Mapping[str, int],
    admissions: Mapping[str, int],
    chain_depth: int | None,
    checkpoint_depth: int | None,
    stale_objects: int,
    invalidated_objects: int,
) -> RetentionPlan:
    """The retention dry run (module docstring): `preserve` deletes nothing.

    `RetentionRefusedError(policy_not_approved)` for any other policy: no other
    policy is approved, and a deletion is never inferred from storage use.
    """
    if policy != PRESERVE:
        raise RetentionRefusedError(POLICY_NOT_APPROVED)
    since = None
    if chain_depth is not None:
        since = chain_depth - (checkpoint_depth or 0)
    return RetentionPlan(
        policy=PRESERVE,
        retained=dict(sorted((name, count) for name, count in retained.items() if count)),
        deletable={},
        admissions=dict(sorted(admissions.items())),
        generations_since_checkpoint=since,
        checkpoint_recommended=since is not None and since >= CHECKPOINT_RECOMMENDED_DEPTH,
        stale_objects=stale_objects,
        invalidated_objects=invalidated_objects,
    )

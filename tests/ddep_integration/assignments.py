"""Invented assignments: what the dispatcher's side asks of one attempt, before it starts.

Nothing here reads an envelope or anything from `envelopes`. What the two agree on is written
down twice on purpose, so that a hand-over is held to something it did not make.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

from my_pa.application.prep_handoff import AssignedLane, Assignment, PriorPrep
from my_pa.domain.meeting.prep_dispatch import Phase, PrepJob

ASKED = {
    "project_log": "fictional-project_log",
    "mail": "fictional-mail",
    "calendar": "fictional-calendar",
}
DESCRIPTOR = "everything since the last Meeting"
ROSTER = ("synthetic-roster-1", hashlib.sha256(b"synthetic roster receipt").hexdigest())


def run_id(job: PrepJob) -> str:
    """The run that the dispatcher's side names for one attempt of one job."""
    return f"synthetic-run-{job.job_id[-6:]}-{job.attempt}"


def assignment_for(
    job: PrepJob,
    *,
    project: str | None = None,
    prior: PrepJob | None = None,
    primary: str | None = None,
) -> Assignment:
    """`prior`: the job that wrote the prep before. `primary`: the notebook that the edition
    ledger knows, not the job's own `edition_id`."""
    before = None
    if prior is not None and prior.prep_version is not None and prior.body_sha256 is not None:
        before = PriorPrep(
            occurrence_id=prior.meeting_id,
            prep_run_id=run_id(prior),
            prep_version=prior.prep_version,
            body_sha256=prior.body_sha256,
            source_cutoff_at=prior.evidence_cutoff,
            receipt_sha256=prior.coverage_receipt,
            primary_edition_id=primary,
        )
    since = job.start_at - timedelta(days=14)
    return Assignment(
        job_id=job.job_id,
        attempt=job.attempt,
        phase=job.phase,
        occurrence_id=job.meeting_id,
        schedule_revision=job.schedule_revision,
        schedule_digest=job.schedule_digest,
        run_id=run_id(job),
        lanes=tuple(AssignedLane(name, scope, DESCRIPTOR, since) for name, scope in ASKED.items()),
        project_id=project,
        roster_receipt_id=ROSTER[0],
        roster_receipt_sha256=ROSTER[1],
        synthesis_revision=1 if job.phase is Phase.INITIAL else 2,
        prior=before,
    )

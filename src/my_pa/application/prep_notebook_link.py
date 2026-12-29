"""MPI-DDEP: the prep dispatcher's jobs (D2) and the notebook editions (D3), joined.

The two ledgers have identities of their own, and they stay apart. A job is one phase of one
*schedule* of a Meeting, so a moved Meeting gets new jobs. A primary notebook belongs to the
Meeting whatever its time, so a moved Meeting never gets a second one. What joins them is
what both read from the same record: the Meeting, the prep's version and the digest of its text.

* `prep_admission` answers before a notebook is made: may this prep be put on the tablet?
* `binding_of` names the exact stored prep that the job wrote, for a brief with layout codes.
* `delta_of` gives what the refresh that wrote this prep found to have changed.
* `refresh_check` turns a finished refresh into the notebook's proof that nothing changed.
* `record_edition` tells the job what is known of the notebook. The tablet is never known.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from my_pa.application.prep_dispatch import PrepDispatch
from my_pa.domain.meeting.notebook_binding import LayoutIdentity, PrepBinding
from my_pa.domain.meeting.notebook_edition import (
    Edition,
    EditionState,
    Occurrence,
    RefreshCheck,
)
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob, Stage, StageState
from my_pa.domain.meeting.refresh_result import Delta, RefreshKind

__all__ = [
    "Link",
    "binding_of",
    "delta_of",
    "job_link",
    "prep_admission",
    "record_edition",
    "refresh_check",
]


class Jobs(Protocol):
    def latest_revision(self, meeting_id: str) -> Sequence[PrepJob]: ...


@dataclass(frozen=True, slots=True)
class Link:
    """One notebook edition and the job whose prep it shows, by the ids of both."""

    meeting_id: str
    job_id: str
    phase: Phase
    schedule_revision: int
    attempt: int
    job_edition_id: str
    notebook_edition_id: str
    parent_notebook_id: str | None
    prep_version: int
    body_sha256: str
    source_cutoff_at: datetime
    coverage_receipt: str


def _wrote(job: PrepJob, version: int, body_sha256: str | None) -> bool:
    return (
        job.state is JobState.VERIFIED
        and job.obsolete is None
        and body_sha256 is not None
        and (job.prep_version, job.body_sha256) == (version, body_sha256)
    )


def prep_admission(jobs: Jobs, seen: Occurrence) -> str | None:
    """Why this prep may not go onto a notebook; `None` when it may.

    It may when a job of the Meeting's current schedule was read back as having written
    exactly this version and text. A Meeting without prep is not asked about.
    """
    mine = jobs.latest_revision(seen.meeting_id)
    if not mine:
        return "no_prep_job"
    if any((job.start_at != seen.start_at) for job in mine):
        return "prep_job_of_another_time"
    text = None if seen.prep_markdown is None else seen.prep_markdown.encode()
    digest = None if text is None else hashlib.sha256(text).hexdigest()
    wrote = [job for job in mine if _wrote(job, seen.prep_version, digest)]
    if not wrote:
        return "prep_not_verified"
    if any(job.reason == "external_writer_is_head" for job in wrote):
        return "prep_of_another_writer"
    if any(
        job.phase is Phase.REFRESH and job.result_kind != RefreshKind.MATERIAL_CHANGE
        for job in wrote
    ):
        return "refresh_without_a_material_change"
    return None


def binding_of(jobs: Jobs, seen: Occurrence, pinned: LayoutIdentity) -> PrepBinding | None:
    """What the job that wrote this version kept of it when it read it back: ids, the digest
    of the brief it sent and that of the text as stored. `None`: no job wrote this version.

    Nothing here is taken from the prep as `seen` has it; only its number is looked up.
    """
    for job in jobs.latest_revision(seen.meeting_id):
        if (
            job.state is JobState.VERIFIED
            and job.obsolete is None
            and job.prep_version is not None
            and job.prep_version == seen.prep_version
        ):
            return PrepBinding(
                meeting_id=job.meeting_id,
                version_number=job.prep_version,
                prep_version_id=job.prep_version_id,
                prep_run_id=job.prep_run_id,
                brief_sha256=job.submitted_digest,
                stored_body_sha256=job.body_sha256,
                template_sha256=pinned.template_sha256,
                renderer_sha256=pinned.renderer_sha256,
            )
    return None


def delta_of(jobs: Jobs, seen: Occurrence, parent: Edition) -> Delta | None:
    """What the refresh that wrote exactly this prep found against the prep of `parent`.

    `None`: nobody compared, or it was compared with another prep than the notebook shows.
    """
    if seen.prep_markdown is None:
        return None
    digest = hashlib.sha256(seen.prep_markdown.encode()).hexdigest()
    for job in jobs.latest_revision(seen.meeting_id):
        if (
            job.phase is Phase.REFRESH
            and _wrote(job, seen.prep_version, digest)
            and job.expected_head == parent.prep_version
        ):
            return job.delta
    return None


def refresh_check(jobs: Jobs, meeting_id: str) -> RefreshCheck | None:
    """What the finished refresh of the current schedule found, for the notebook's status."""
    for job in jobs.latest_revision(meeting_id):
        if (
            job.phase is Phase.REFRESH
            and job.state in (JobState.NO_CHANGE, JobState.REVIEWED_UNCHANGED)
            and job.obsolete is None
            and job.prep_version is not None
            and job.completed_at is not None
        ):
            return RefreshCheck(
                meeting_id=job.meeting_id,
                prep_version=job.prep_version,
                checked_at=job.completed_at,
                every_source_checked=True,
                prep_sha256=job.body_sha256,
                source_cutoff_at=job.evidence_cutoff,
                receipt_sha256=job.coverage_receipt,
                # A difference that the comparison found to be no change is none.
                sources_changed=job.state is JobState.REVIEWED_UNCHANGED
                and job.result_kind != RefreshKind.VERIFIED_NO_CHANGE,
            )
    return None


def job_link(jobs: Jobs, edition: Edition) -> Link | None:
    """The job that wrote what this notebook shows. `None`: none did, for the time it was
    made for; then nothing may be said of a job because of this notebook."""
    for job in jobs.latest_revision(edition.meeting_id):
        if (
            _wrote(job, edition.prep_version, edition.prep_sha256)
            and job.start_at == edition.start_at
            and job.edition_id is not None
            and job.body_sha256 is not None
            and job.evidence_cutoff is not None
            and job.coverage_receipt is not None
        ):
            return Link(
                job.meeting_id,
                job.job_id,
                job.phase,
                job.schedule_revision,
                job.attempt,
                job.edition_id,
                edition.edition_id,
                edition.parent_id,
                edition.prep_version,
                job.body_sha256,
                job.evidence_cutoff,
                job.coverage_receipt,
            )
    return None


def record_edition(dispatch: PrepDispatch, edition: Edition) -> Link | None:
    """Give the job the stages that were observed of its notebook, each once."""
    found = job_link(dispatch.ledger, edition)
    if found is None:
        return None
    observed = {
        Stage.NAS: edition.nas_verified_at,
        Stage.REMOTE_ACK: edition.acknowledged_at,
        Stage.REMOTE_IDENTITY: edition.confirmed_at
        if edition.state is EditionState.CONFIRMED
        else None,
    }
    job = dispatch.ledger.get(found.job_id)
    known = {r.stage for r in job.receipts if r.edition_id == found.job_edition_id} if job else {}
    for stage, at in observed.items():
        if at is not None and stage not in known:
            dispatch.record_stage(
                found.job_id, stage, StageState.VERIFIED, found.job_edition_id, at
            )
    return found

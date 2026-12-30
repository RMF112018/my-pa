"""Invented hand-overs: what a prep worker would return, in the shared envelope.

`envelope_for` builds one that fits its job, Meeting and earlier prep exactly. A test then
spoils one thing. The receipts and digests are computed here as INTEROP_CONTRACT_V1 says, by
the declared encoding, so an envelope made elsewhere fits too.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from my_pa.application.prep_handoff import SCHEMA, coverage_receipt, manifest_digest
from my_pa.domain.meeting.prep_dispatch import Phase, PrepJob
from my_pa.domain.meeting.prep_roster import RosterEntry
from tests.ddep_integration.assignments import run_id

REQUIRED = ("project_log", "mail", "calendar")
ROSTER_RECEIPT = hashlib.sha256(b"synthetic roster receipt").hexdigest()
MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class Ref:
    """One invented source as one lane gives it."""

    source: str
    version: str
    available_at: datetime
    content: str = "content-1"
    locator: str = "item-1"
    authority: str = "controlling"
    event_at: datetime | None = None


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _iso(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat()


def reseal(envelope: dict[str, Any]) -> dict[str, Any]:
    """Compute the two receipts again, so that only what was spoiled is wrong."""
    coverage = envelope["source_coverage"]
    coverage["manifest_sha256"] = manifest_digest(coverage)
    coverage["coverage_receipt_sha256"] = coverage_receipt(envelope)
    return envelope


def envelope_for(
    job: PrepJob,
    entry: RosterEntry,
    *,
    now: datetime,
    lanes: dict[str, Sequence[Ref]],
    body: str | None = None,
    kind: str | None = None,
    prior: PrepJob | None = None,
    cutoff: datetime | None = None,
    project: str | None = None,
    primary: str | None = None,
) -> dict[str, Any]:
    """`body`: the brief. Without one a refresh says that nothing changed.
    `project` and `primary` (the notebook before) are what the worker was told."""
    cutoff = cutoff or now - 5 * MINUTE
    kind = kind or (
        "initial"
        if job.phase is Phase.INITIAL
        else "verified_no_change"
        if body is None
        else "material_delta"
    )
    before = None
    if prior is not None:
        before = {
            "occurrence_id": prior.meeting_id,
            "prep_run_id": run_id(prior),
            "prep_version": prior.prep_version,
            "body_sha256": prior.body_sha256,
            "source_cutoff_at": _iso(prior.evidence_cutoff),
            "receipt_sha256": prior.coverage_receipt,
            "primary_edition_id": primary,
        }
    digest = sha(body) if body is not None else None if before is None else before["body_sha256"]
    refs = {
        name: [
            {
                "fictional_source_id": ref.source,
                "version": ref.version,
                "content_sha256": sha(ref.content),
                "available_at": _iso(ref.available_at),
                "event_at": _iso(ref.event_at or ref.available_at),
                "locator": ref.locator,
                "authority": ref.authority,
            }
            for ref in lanes.get(name, ())
        ]
        for name in REQUIRED
    }
    envelope: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": run_id(job),
        "synthetic": True,
        "fixture_id": f"fixture-{entry.meeting_id[-4:]}-{job.phase.value}",
        "occurrence_id": entry.meeting_id,
        "series_id": entry.meeting_series_id,
        "project_id": project,
        "occurrence_version": entry.version,
        "schedule_revision": job.schedule_revision,
        "start_at": _iso(entry.start_at),
        "end_at": _iso(entry.end_at),
        "zone": entry.timezone_name,
        "observed_at": _iso(cutoff - MINUTE),
        "roster_receipt_id": "synthetic-roster-1",
        "roster_receipt_sha256": ROSTER_RECEIPT,
        "eligibility": True,
        "disposition": "eligible",
        "reason": None,
        "phase": job.phase.value,
        "job_id": job.job_id,
        "attempt": {"number": job.attempt, "claim_token": job.claim_token},
        "deadline_native_at": _iso(job.native_deadline),
        "deadline_device_at": _iso(job.device_deadline),
        "cutoff_at": _iso(cutoff),
        "prior_prep": before,
        "synthesis_revision": 1 if job.phase is Phase.INITIAL else 2,
        "result_kind": kind,
        "source_coverage": {
            "required_lanes": list(REQUIRED),
            "lanes": [
                {
                    "lane_id": name,
                    "required": True,
                    "source_scope_id": f"fictional-{name}",
                    "query_or_read_descriptor": "everything since the last Meeting",
                    "terminal_complete": True,
                    "checked_at": _iso(now),
                    "coverage_start_at": _iso(cutoff - timedelta(days=14)),
                    "coverage_end_at": _iso(cutoff),
                    "source_refs": refs[name],
                    "gaps": [],
                }
                for name in REQUIRED
            ],
            "controlling_source_currentness": "current",
        },
        "brief": None if digest is None else {"body_sha256": digest},
    }
    return reseal(envelope)


def newer(ref: Ref, **changes: str) -> Ref:
    return replace(ref, **changes)  # type: ignore[arg-type]


def spoiled(envelope: dict[str, Any], *path: str | int, to: object) -> dict[str, Any]:
    """A copy in which one value is another."""
    changed = copy.deepcopy(envelope)
    place: Any = changed
    for step in path[:-1]:
        place = place[step]
    place[path[-1]] = to
    return changed

"""MPI-DDEP 07, K3: which notebook step owns an enrolled series. Both steps ask here.

`MY_PA_PREP_ENROLLED_SERIES_IDS` names what is wished for, or says `all`. The new step owns a
series only while the last stored check of it passed (`prep_watch check`), under these very
settings, not too long ago, and while what can end at any moment still holds: somebody is owner,
controller and reader, research about real Meetings is approved if it is set up, the attempts'
volume is there, and the parts that ran at the check have not fallen silent. Everything else is
the older step's, so no Meeting is without an owner and none has two.

**Asked in every turn, by both steps**, and so also when a process starts. A Meeting whose job a
worker took, or that has an edition, was begun: it stays with the new step whatever happens here,
because its prep or its notebook may exist. The watchdog tells that its check has ended.

How long a check holds is no setting. A day is shorter than the time from one working day to the
next: what nobody has looked at since yesterday is not taken for granted for today's Meetings.
The `watchdog` command makes the check again from half that time on. When it does not pass, the
old one ends by itself. A longer time would let a change that no check in between saw stand.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from sqlalchemy import Engine

from my_pa.application.real_research import MEETING_PIPELINE, Gate
from my_pa.bootstrap.settings import Settings
from my_pa.domain.meeting.prep_roster import Ownership
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import attempt_store_fault
from my_pa.infrastructure.persistence.prep_service import SqlResearchRecords
from my_pa.infrastructure.persistence.prep_watch import SqlEnrollments, SqlHeartbeats

__all__ = [
    "CHECK_HOLDS",
    "CHECK_IS_DUE",
    "approval_fault",
    "missing_roles",
    "ownership",
    "settings_sha256",
    "volume_fault",
]

CHECK_HOLDS: Final = timedelta(hours=24)
CHECK_IS_DUE: Final = timedelta(hours=12)
#: Of a part that ran before. Longer than any turn, and far shorter than the time that a first
#: prep needs, so that the older step still has the Meeting in time.
_SILENT: Final = timedelta(hours=1)
#: As far back as a Meeting that has started is still looked at by anybody.
_LOOK_BACK: Final = timedelta(days=3)
_PARTS: Final = ("prep_dispatch", "prep_worker", "notebook_editions")


def settings_sha256(settings: Settings) -> str:
    """Of what a check was made against. Another upload rule, folder,
    volume, layout or exclusion is another."""
    said = [
        settings.notebook_editions_upload_rule,
        settings.meeting_notebooks_rmapi_config,
        settings.prep_dispatch_exclusions,
        settings.notebook_editions_folder,
        settings.notebook_editions_folder_id,
        settings.notebook_editions_attempts_dir,
        settings.notebook_editions_attempts_store_id,
        settings.notebook_editions_template_sha256,
        settings.notebook_editions_renderer_sha256,
    ]
    return hashlib.sha256(json.dumps(said).encode()).hexdigest()


def volume_fault(settings: Settings) -> str | None:
    if not settings.notebook_editions_enabled:
        return None
    folder = Path(settings.notebook_editions_attempts_dir)
    return attempt_store_fault(folder, settings.notebook_editions_attempts_store_id)


def missing_roles(engine: Engine, principal_id: str) -> tuple[str, ...]:
    roster = SqlResearchRecords(engine, principal_id).roster("")
    there = {
        "owner": roster is not None,
        "controller": roster is not None and bool(roster.controllers),
        "reader": roster is not None and bool(roster.readers),
    }
    return tuple(part for part, found in there.items() if not found)


def approval_fault(settings: Settings, engine: Engine, principal_id: str) -> str | None:
    """Why no real Meeting may be researched now. `None` also where no research is set up: then
    there are no prep workers, and nobody asks."""
    if not settings.prep_research_logins_dir:
        return None
    gate = Gate(SqlResearchRecords(engine, principal_id).real_research)
    return gate.fault(gate.mark, MEETING_PIPELINE)


def ownership(settings: Settings, engine: Engine, principal_id: str, now: datetime) -> Ownership:
    if not (settings.prep_dispatch_enabled and settings.notebook_editions_enabled):
        return Ownership()
    checks = SqlEnrollments(engine, principal_id)
    begun = checks.begun(now - _LOOK_BACK)
    series = checks.owned(
        None if settings.prep_enrolls_all else settings.prep_enrolled_series(),
        settings_sha256(settings),
        now - CHECK_HOLDS,
        now,
    )
    if not series:
        return Ownership(begun=begun)
    beats = SqlHeartbeats(engine, principal_id).last(_PARTS).values()
    holds = (
        not missing_roles(engine, principal_id)
        and approval_fault(settings, engine, principal_id) is None
        and volume_fault(settings) is None
        and all(at is None or now - at <= _SILENT for at in beats)
    )
    return Ownership(series if holds else frozenset(), begun)

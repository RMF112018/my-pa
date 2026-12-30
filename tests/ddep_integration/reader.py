"""The invented independent reader of a refresh: which sources differ, and what it makes of it.

It stands for the comparison of the sources (`joint_research_bridge` makes the real one). Here
it always finds that a difference is one of form, and that a new record does not matter.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from my_pa.application.prep_handoff import _dependencies
from my_pa.domain.meeting.prep_dispatch import PrepJob
from my_pa.domain.meeting.refresh_result import RefreshKind, RefreshResult


def nothing_but_form(envelope: Mapping[str, Any], prior: PrepJob) -> RefreshResult:
    assert prior.body_sha256 is not None
    known = {d.key: d.version for d in prior.dependencies}
    changes = {
        d.key: "new" if d.key not in known else "same" if known[d.key] == d.version else "form"
        for d in _dependencies(envelope["source_coverage"])
    }
    return RefreshResult(
        kind=RefreshKind.VERIFIED_NO_CHANGE,
        occurrence_id=prior.meeting_id,
        prior_body_sha256=prior.body_sha256,
        changes=changes,
        set_aside={key: "read, and of no weight here" for key, c in changes.items() if c == "new"},
    )

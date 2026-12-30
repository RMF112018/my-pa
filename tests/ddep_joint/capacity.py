"""MPI-DDEP 07: the lead's causal capacity replay, applied to D2's own forecast.

`fixtures/causal_capacity.py.txt` is the lead's file, byte for byte. It is loaded, not copied
into other code: the finding D4-QA-02 (work that starts before its release) is settled there.

A forecast stays a forecast. Durations are the policy's assumptions until `measured` is given,
and the answer says which. Workers of a parent are reported as `unmeasured` until
`ChildSlots` has counted real ones. Nothing here says that a tablet is ready.
"""

from __future__ import annotations

import hashlib
import statistics
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from my_pa.application.prep_dispatch_report import Report
from my_pa.domain.meeting.prep_dispatch import Phase, PrepDispatchPolicy

FILE = Path(__file__).parent / "fixtures" / "causal_capacity.py.txt"
SHA256 = "56c900b68e7223703997edf430a2460a9e7e0fd7299cfb063829ca4a4001e417"


def lead_replay() -> ModuleType:
    data = FILE.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError("not the lead's file")
    module = ModuleType("causal_capacity")
    exec(compile(data, str(FILE), "exec"), module.__dict__)  # noqa: S102
    return module


def scenario(
    report: Report,
    policy: PrepDispatchPolicy,
    measured: Mapping[Phase, Sequence[float]] | None = None,
) -> dict[str, Any]:
    """D2's jobs in the replay's terms, in minutes from the report. Held jobs are not in it:
    the report has already left them out, and says so by itself."""
    minutes = {
        phase: statistics.median(measured[phase]) if measured and measured.get(phase)
        else policy.budget(phase).work.total_seconds() / 60
        for phase in Phase
    }  # fmt: skip

    def since(at: datetime) -> float:
        return (at - report.at).total_seconds() / 60

    return {
        "scenario": "d2-forecast", "slots": policy.research_slots, "stall_minutes": 0,
        "jobs": [
            {
                "id": f"{f.meeting_id}-{'I' if f.phase is Phase.INITIAL else 'R'}",
                "release": since(f.offer_from), "duration": minutes[f.phase],
                # D2 goes by the native target first, so the replay does too.
                "deadline": since(f.native_deadline), "meeting_start": since(f.start_at),
                "start": since(f.begins),
            }
            for f in report.forecasts
            if f.offer_from is not None and f.begins is not None
        ],
    }  # fmt: skip


def compared(
    report: Report,
    policy: PrepDispatchPolicy,
    measured: Mapping[Phase, Sequence[float]] | None = None,
) -> dict[str, Any]:
    """What the replay says of D2's forecast. `prior_pre_release_rows` counts D2's own starts
    before their release: it has to be 0."""
    answer: dict[str, Any] = lead_replay().replay(scenario(report, policy, measured))
    held = len(report.held)
    return {
        **answer,
        "d2_jobs_forecast": len(report.forecasts), "d2_jobs_held_and_not_admitted": held,
        "durations": {
            phase.value: {"basis": "measured", "n": len(measured[phase]),
                          "median_minutes": statistics.median(measured[phase]),
                          "max_minutes": max(measured[phase])}
            if measured and measured.get(phase)
            else {"basis": "assumed by the policy", "n": 0}
            for phase in Phase
        },
        "child_capacity": "unmeasured",
    }  # fmt: skip

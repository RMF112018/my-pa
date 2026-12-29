"""MPI-DDEP 07: research as bytes, for the stores that outlast a process.

`read_return` gives a `Research` over the *request that the worker itself stored*: a return can
add topics to it by an extension, which `Plan.extend` checks, and cannot change it.
"""

from __future__ import annotations

from typing import Final

from my_pa.application.joint_research import Plan
from my_pa.application.prep_handover import Research
from my_pa.application.research_basis import (
    earlier_bytes,
    evidence_bytes,
    read_earlier,
    read_evidence,
    record_bytes,
    record_of,
)

__all__ = ["earlier_bytes", "evidence_bytes", "read_earlier", "read_evidence", "read_return",
           "return_bytes"]  # fmt: skip

RETURN: Final = "prep-research-return-v1"


def return_bytes(research: Research) -> bytes:
    def text(data: bytes | None) -> str | None:
        return None if data is None else data.decode()

    return record_bytes(
        {
            "schema": RETURN,
            "extensions": list(research.plan.extensions),
            "reports": list(research.reports),
            "synthesis": research.synthesis,
            "reads": list(research.reads),
            "document": text(research.document),
            "body": text(research.body),
            "set_aside": dict(research.set_aside),
        }
    )


def read_return(data: bytes, plan: Plan) -> Research:
    """`ValueError` (also `PlanError`), `KeyError` or `TypeError`: it is no return."""
    said = record_of(data, RETURN)
    for extension in said["extensions"]:
        plan = plan.extend(extension)

    def given(name: str) -> bytes | None:
        return None if said[name] is None else said[name].encode()

    return Research(
        plan,
        tuple(said["reports"]),
        said["synthesis"],
        tuple(said["reads"]),
        given("document"),
        given("body"),
        dict(said["set_aside"]),
    )

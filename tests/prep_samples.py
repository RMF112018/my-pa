"""Synthetic sample payloads for the PREPLOOP WP2/WP3 prep capabilities.

The transport suites keep one valid payload (and one built command) per
handler-backed capability. Every id here is synthetic; each payload passes its
command's own validation, so a transport reaches authorization and the handler.
A suite that wants a plan to refine stages one with `stage_prep_plan`; without
one, `prep.plan.refine` answers `not_found` `plan_id`. The synthetic worlds
compose no local model, so a plan's semantic searches are `not_composed`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from my_pa.application.commands import ReadPrepPlan, ReadPrepRuns, RefinePrepPlan, SubmitPrepRun
from my_pa.contracts.ports import PrepPlanRecord
from my_pa.domain.identity.operation import Capability
from my_pa.domain.meeting.prep_plan import PREP_PLAN_RULE

if TYPE_CHECKING:
    from tests.conftest import World

__all__ = [
    "PREP_CAPABILITIES",
    "prep_commands",
    "prep_meeting_id",
    "prep_payloads",
    "prep_plan_id",
    "stage_prep_plan",
]

#: The four, always composed (chatllm-data-v28: no switch).
PREP_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        Capability.PREP_RUN_READ,
    }
)

_ITEMS: Final = (
    {
        "kind": "rfi",
        "title": "Synthetic RFI 12 answer",
        "rationale": "Open at the last synthetic occurrence.",
        "expected_discussion": True,
        "evidence": [
            {
                "kind": "sharepoint",
                "url": "https://example.invalid/sites/p/rfi-12.pdf",
                "title": "Synthetic RFI 12",
                "last_modified": "2026-11-30T12:00:00Z",
                "query_id": "spq_0123456789ab",
            }
        ],
    },
)


def prep_meeting_id(tag: str) -> str:
    """A synthetic Meeting id marked by `tag` (alphanumeric)."""
    return f"mtg_{tag}prep00000001"


def prep_plan_id(tag: str) -> str:
    """A synthetic plan id marked by `tag` (alphanumeric)."""
    return f"pplan_{tag}prep000001"


def stage_prep_plan(world: World, principal_id: str, meeting_id: str, plan_id: str) -> str:
    """Store version 1 of a plan for `meeting_id` in a FAST world; returns `plan_id`."""
    world.prep_plans.append(
        (
            principal_id,
            PrepPlanRecord(
                plan_id=plan_id,
                meeting_id=meeting_id,
                version_number=1,
                plan_rule=PREP_PLAN_RULE,
                content_sha256="0" * 64,
                plan_document={},
                refine_terms=(),
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            ),
        )
    )
    return plan_id


def prep_payloads(meeting_id: str, plan_id: str) -> dict[Capability, dict[str, Any]]:
    """One valid payload per capability."""
    return {
        Capability.PREP_PLAN_READ: {"meeting_id": meeting_id},
        Capability.PREP_PLAN_REFINE: {"plan_id": plan_id, "terms": ["synthetic crane pad"]},
        Capability.PREP_RUN_SUBMIT: {"meeting_id": meeting_id, "items": [dict(i) for i in _ITEMS]},
        Capability.PREP_RUN_READ: {"meeting_id": meeting_id},
    }


def prep_commands(meeting_id: str, plan_id: str) -> dict[Capability, Any]:
    """The same samples as built commands."""
    return {
        Capability.PREP_PLAN_READ: ReadPrepPlan(meeting_id=meeting_id),
        Capability.PREP_PLAN_REFINE: RefinePrepPlan(
            plan_id=plan_id, terms=("synthetic crane pad",)
        ),
        Capability.PREP_RUN_SUBMIT: SubmitPrepRun(
            meeting_id=meeting_id, items=tuple(dict(i) for i in _ITEMS)
        ),
        Capability.PREP_RUN_READ: ReadPrepRuns(meeting_id=meeting_id),
    }

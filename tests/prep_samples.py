"""Synthetic sample payloads for the PREPLOOP prep, review (WP4) and lesson (WP5/WP6) names.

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

from my_pa.application.commands import (
    LeasePrepReview,
    ListPrepGapsDue,
    ListPrepLessons,
    ListPrepReviewDisputes,
    ListPrepReviewsDue,
    ReadPrepPlan,
    ReadPrepReview,
    ReadPrepReviewPacket,
    ReadPrepRuns,
    ReadPrepTrends,
    RefinePrepPlan,
    ReportPrepGaps,
    RulePrepReview,
    SearchPrepGaps,
    SubmitPrepReview,
    SubmitPrepRun,
    VetoPrepLesson,
)
from my_pa.contracts.ports import PrepPlanRecord
from my_pa.domain.identity.operation import Capability
from my_pa.domain.meeting.prep_plan import PREP_PLAN_RULE

if TYPE_CHECKING:
    from tests.conftest import World

__all__ = [
    "PREP_CAPABILITIES",
    "PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD",
    "PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD",
    "PREP_REVIEW_UNMAPPED_ON_EMPTY_WORLD",
    "prep_commands",
    "prep_meeting_id",
    "prep_payloads",
    "prep_plan_id",
    "stage_prep_plan",
]

#: The seventeen, always composed (chatllm-data-v28, v29 and v30: no switch).
#: PREPLOOP WP4 adds the `prep.review*` names and WP5/WP6 the gap, lesson and
#: trend names; in a FAST world no run is record-ready, so each answers its
#: refusal (`not_found` or `denied`) or an empty list.
PREP_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        Capability.PREP_RUN_READ,
        Capability.PREP_REVIEWS_DUE,
        Capability.PREP_REVIEW_LEASE,
        Capability.PREP_REVIEW_PACKET_READ,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_DISPUTES,
        Capability.PREP_REVIEW_RULE,
        Capability.PREP_REVIEW_READ,
        Capability.PREP_GAPS_DUE,
        Capability.PREP_GAPS_SEARCH,
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSONS_LIST,
        Capability.PREP_LESSON_VETO,
        Capability.PREP_TRENDS_READ,
    }
)
#: The WP5/WP6 names that name a run or a lesson: in a FAST world no run is
#: settled and no lesson is held, so each answers `not_found`.
PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PREP_GAPS_SEARCH,
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSON_VETO,
    }
)
#: The WP4 names that name a run or a lease: in a FAST world no run is
#: record-ready and no lease is held, so each answers `not_found`.
PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PREP_REVIEW_PACKET_READ,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_RULE,
        Capability.PREP_REVIEW_READ,
    }
)
#: PREPLOOP WP4 corrective cycle 1 (B-6): the FAST harness callers are no
#: reviewer platform, so a lease is refused `conflict` `platform_unmapped`
#: before any run is looked up.
PREP_REVIEW_UNMAPPED_ON_EMPTY_WORLD: Final[frozenset[Capability]] = frozenset(
    {Capability.PREP_REVIEW_LEASE}
)
#: Synthetic WP4 ids: a run and a lease nobody holds.
_RUN_ID: Final = "prun_syntheticprep0001"
_LEASE_ID: Final = "plse_syntheticprep0001"
_ITEM_ID: Final = "pitm_syntheticprep0001"
_VERDICTS: Final = ({"item_id": _ITEM_ID, "verdict": "not_covered"},)
#: Synthetic WP5 ids: a lesson nobody holds, and a gap find citing no query.
_LESSON_ID: Final = "plsn_syntheticprep0001"
_FINDS: Final = (
    {"query_id": "gq_0123456789abcdef", "url": "https://example.invalid/sites/p/a.pdf"},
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
        Capability.PREP_REVIEWS_DUE: {},
        Capability.PREP_REVIEW_LEASE: {"run_id": _RUN_ID},
        Capability.PREP_REVIEW_PACKET_READ: {"lease_id": _LEASE_ID},
        Capability.PREP_REVIEW_SUBMIT: {
            "lease_id": _LEASE_ID,
            "verdicts": [dict(v) for v in _VERDICTS],
            "useful": 3,
            "useful_reasons": ["synthetic reason"],
        },
        Capability.PREP_REVIEW_DISPUTES: {},
        Capability.PREP_REVIEW_RULE: {"run_id": _RUN_ID, "verdicts": [dict(v) for v in _VERDICTS]},
        Capability.PREP_REVIEW_READ: {"run_id": _RUN_ID},
        Capability.PREP_GAPS_DUE: {},
        Capability.PREP_GAPS_SEARCH: {"run_id": _RUN_ID},
        Capability.PREP_GAPS_REPORT: {"run_id": _RUN_ID, "finds": [dict(f) for f in _FINDS]},
        Capability.PREP_LESSONS_LIST: {},
        Capability.PREP_LESSON_VETO: {"lesson_id": _LESSON_ID, "reason": "synthetic reason"},
        Capability.PREP_TRENDS_READ: {},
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
        Capability.PREP_REVIEWS_DUE: ListPrepReviewsDue(),
        Capability.PREP_REVIEW_LEASE: LeasePrepReview(run_id=_RUN_ID),
        Capability.PREP_REVIEW_PACKET_READ: ReadPrepReviewPacket(lease_id=_LEASE_ID),
        Capability.PREP_REVIEW_SUBMIT: SubmitPrepReview(
            lease_id=_LEASE_ID,
            verdicts=tuple(dict(v) for v in _VERDICTS),
            useful=3,
            useful_reasons=("synthetic reason",),
        ),
        Capability.PREP_REVIEW_DISPUTES: ListPrepReviewDisputes(),
        Capability.PREP_REVIEW_RULE: RulePrepReview(
            run_id=_RUN_ID, verdicts=tuple(dict(v) for v in _VERDICTS)
        ),
        Capability.PREP_REVIEW_READ: ReadPrepReview(run_id=_RUN_ID),
        Capability.PREP_GAPS_DUE: ListPrepGapsDue(),
        Capability.PREP_GAPS_SEARCH: SearchPrepGaps(run_id=_RUN_ID),
        Capability.PREP_GAPS_REPORT: ReportPrepGaps(
            run_id=_RUN_ID, finds=tuple(dict(f) for f in _FINDS)
        ),
        Capability.PREP_LESSONS_LIST: ListPrepLessons(),
        Capability.PREP_LESSON_VETO: VetoPrepLesson(
            lesson_id=_LESSON_ID, reason="synthetic reason"
        ),
        Capability.PREP_TRENDS_READ: ReadPrepTrends(),
    }

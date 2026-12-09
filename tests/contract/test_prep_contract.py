"""PREPLOOP WP2/WP3: the published schemas and the closed refusal tokens of the four `prep.*`.

No database: what a client is told (the MCP payload schemas), what the
normalizer drops (a payload's `prep_platform` and `writer_ref`), what a refused
command names (one `safe_details` token, each a `SafeDetail` member), and how
the four are classified (purposes, writes, scopeless, v28 `DATA_REQUIRED`).
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.contract.test_transport_parity import document

from my_pa.adapters.mcp.tools import payload_schema_for
from my_pa.adapters.normalization import normalize
from my_pa.application.commands import ReadPrepPlan, ReadPrepRuns, RefinePrepPlan, SubmitPrepRun
from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.contracts.mcp_database_profiles import (
    MCP_PROFILE_OPT_IN_CAPABILITY_NAMES,
    McpDatabaseProfile,
    profile_capabilities,
)
from my_pa.domain.identity.chatllm_capability_policy import CHATLLM_DATA_PROFILE_VERSION
from my_pa.domain.identity.operation import (
    Capability,
    is_destructive_capability,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.meeting.prep import EvidenceKind, PrepField, PrepItemKind

PRINCIPAL = "prn_prepcontract0001"
MEETING = "mtg_prepcontract0001"
PREP = (
    Capability.PREP_PLAN_READ,
    Capability.PREP_PLAN_REFINE,
    Capability.PREP_RUN_SUBMIT,
    Capability.PREP_RUN_READ,
)


def test_the_four_are_classified_as_designed() -> None:
    assert permitted_purposes(Capability.PREP_PLAN_READ) == {Purpose.MEETING_PREP_PLANNING}
    assert permitted_purposes(Capability.PREP_PLAN_REFINE) == {Purpose.MEETING_PREP_PLANNING}
    assert permitted_purposes(Capability.PREP_RUN_SUBMIT) == {Purpose.MEETING_AUTHORING}
    assert permitted_purposes(Capability.PREP_RUN_READ) == {Purpose.MEETING_READ}
    # The plan reads persist plan versions: additive writes (the merge-preview rule).
    for additive in (Capability.PREP_PLAN_READ, Capability.PREP_PLAN_REFINE):
        assert is_write_capability(additive) and not is_destructive_capability(additive)
    assert is_destructive_capability(Capability.PREP_RUN_SUBMIT)
    assert not is_write_capability(Capability.PREP_RUN_READ)
    # PREPLOOP WP4 moved the current profile on to v29 (v28 plus its six), and
    # WP5/WP6 to v30 (v29 plus its five).
    assert CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v30"


def test_every_domain_refusal_token_is_a_public_safe_detail() -> None:
    public = {detail.value for detail in SafeDetail}
    assert {field.value for field in PrepField} <= public


def test_the_published_schemas_name_the_fields_and_their_closed_sets() -> None:
    submit = payload_schema_for(SubmitPrepRun)
    assert set(submit["required"]) == {"meeting_id", "items"}
    assert "prep_platform" not in submit["properties"]
    assert "writer_ref" not in submit["properties"]
    items = submit["properties"]["items"]
    assert items["maxItems"] == 40
    item = items["items"]
    assert item["properties"]["kind"]["enum"] == [kind.value for kind in PrepItemKind]
    evidence = item["properties"]["evidence"]["items"]
    assert evidence["properties"]["kind"]["enum"] == [kind.value for kind in EvidenceKind]
    refine = payload_schema_for(RefinePrepPlan)
    assert set(refine["required"]) == {"plan_id", "terms"}
    assert refine["properties"]["terms"]["maxItems"] == 12
    assert payload_schema_for(ReadPrepPlan)["required"] == ["meeting_id"]
    assert payload_schema_for(ReadPrepRuns)["required"] == ["meeting_id"]


def _normalize(capability: Capability, payload: dict[str, Any]) -> Any:  # noqa: ANN401
    return normalize(capability.value, document(capability, PRINCIPAL, payload))[1]


def test_a_payload_platform_and_writer_never_reach_the_command() -> None:
    command = _normalize(
        Capability.PREP_RUN_SUBMIT,
        {
            "meeting_id": MEETING,
            "items": [{"kind": "topic", "title": "x"}],
            "prep_platform": "chatgpt",
            "writer_ref": "forged",
        },
    )
    assert isinstance(command, SubmitPrepRun)
    assert not hasattr(command, "prep_platform")
    assert command.run_request().items[0].title == "x"


@pytest.mark.parametrize(
    ("capability", "payload", "token"),
    [
        (Capability.PREP_PLAN_READ, {"meeting_id": "mtg_x"}, "meeting_id"),
        (Capability.PREP_RUN_READ, {"meeting_id": 7}, "meeting_id"),
        (Capability.PREP_PLAN_REFINE, {"plan_id": "pplan_x", "terms": ["a"]}, "plan_id"),
        (
            Capability.PREP_PLAN_REFINE,
            {"plan_id": "pplan_prepcontract01", "terms": ["a" * 201]},
            "terms",
        ),
        (Capability.PREP_RUN_SUBMIT, {"meeting_id": MEETING, "items": []}, "items"),
        (
            Capability.PREP_RUN_SUBMIT,
            {"meeting_id": MEETING, "items": [{"kind": "rfi", "title": "x"}], "plan_version": 1},
            "plan_id",
        ),
        (
            Capability.PREP_RUN_SUBMIT,
            {
                "meeting_id": MEETING,
                "items": [
                    {
                        "kind": "rfi",
                        "title": "x",
                        "evidence": [
                            {"kind": "sharepoint", "url": "https://h/a", "last_modified": "x"}
                        ],
                    }
                ],
            },
            "sharepoint_last_modified",
        ),
    ],
)
def test_a_refused_command_names_one_token(
    capability: Capability, payload: dict[str, Any], token: str
) -> None:
    with pytest.raises(InvalidRequestError) as refusal:
        _normalize(capability, payload)
    assert [detail.value for detail in refusal.value.safe_details] == [token]


def test_the_four_are_dispatched() -> None:
    from my_pa.application.service import _HANDLERS

    assert set(PREP) <= set(_HANDLERS)


@pytest.mark.parametrize("profile", list(McpDatabaseProfile))
def test_no_restricted_mcp_database_profile_can_serve_a_prep_capability(
    profile: McpDatabaseProfile,
) -> None:
    """Why the prep tables need no grant to a restricted (`data_engine`) role.

    A restricted MCP database composition serves only its profile ceiling, and
    no `prep.` name is in it, even with every admissible opt-in; so no prep
    statement ever runs as the restricted role. The gateway and remote MCP
    serve prep through the main work engine, and the `prep_extraction` step runs
    on the worker's main engine (as the index sweep does), both the role that
    owns the `knowledge` tables, so the migration grants nothing, as no
    `knowledge` revision before it does.
    """
    ceiling = profile_capabilities(profile, MCP_PROFILE_OPT_IN_CAPABILITY_NAMES)
    assert ceiling, "the ceiling is a real, non-empty set"
    assert {name for name in ceiling if name.startswith("prep.")} == set()
    assert not {name for name in MCP_PROFILE_OPT_IN_CAPABILITY_NAMES if name.startswith("prep.")}


# ---- PREPLOOP WP4: the seven `prep.review*` names ----------------------------------


def test_the_seven_review_names_are_classified_as_designed() -> None:
    from my_pa.domain.identity.operation import is_operator_only

    reads = {
        Capability.PREP_REVIEWS_DUE: Purpose.MEETING_PREP_REVIEW,
        Capability.PREP_REVIEW_PACKET_READ: Purpose.MEETING_RECORD_READ,
        Capability.PREP_REVIEW_DISPUTES: Purpose.MEETING_PREP_REVIEW,
        Capability.PREP_REVIEW_READ: Purpose.MEETING_PREP_REVIEW,
    }
    writes = {
        Capability.PREP_REVIEW_LEASE: Purpose.MEETING_PREP_REVIEW_AUTHORING,
        Capability.PREP_REVIEW_SUBMIT: Purpose.MEETING_PREP_REVIEW_AUTHORING,
        Capability.PREP_REVIEW_RULE: Purpose.MEETING_PREP_REVIEW_AUTHORING,
    }
    for capability, purpose in {**reads, **writes}.items():
        assert permitted_purposes(capability) == {purpose}, capability
        assert is_write_capability(capability) is (capability in writes), capability
    assert is_destructive_capability(Capability.PREP_REVIEW_LEASE)
    assert is_destructive_capability(Capability.PREP_REVIEW_SUBMIT)
    assert not is_destructive_capability(Capability.PREP_REVIEW_RULE)  # additive
    assert {c for c in Capability if is_operator_only(c) and c.value.startswith("prep.")} == {
        Capability.PREP_REVIEW_RULE,
        # PREPLOOP WP5: the lesson veto follows the ruling's convention.
        Capability.PREP_LESSON_VETO,
    }


def test_the_six_lesson_names_are_classified_as_designed() -> None:
    """PREPLOOP WP5/WP6: reads under review, the report additive, the veto operator-only."""
    from my_pa.domain.identity.operation import is_operator_only

    reads = {
        Capability.PREP_GAPS_DUE: Purpose.MEETING_PREP_REVIEW,
        Capability.PREP_GAPS_SEARCH: Purpose.MEETING_PREP_REVIEW,
        Capability.PREP_LESSONS_LIST: Purpose.MEETING_PREP_REVIEW,
        Capability.PREP_TRENDS_READ: Purpose.MEETING_PREP_REVIEW,
    }
    writes = {
        Capability.PREP_GAPS_REPORT: Purpose.MEETING_PREP_REVIEW_AUTHORING,
        Capability.PREP_LESSON_VETO: Purpose.MEETING_PREP_REVIEW_AUTHORING,
    }
    for capability, purpose in {**reads, **writes}.items():
        assert permitted_purposes(capability) == {purpose}, capability
        assert is_write_capability(capability) is (capability in writes), capability
        assert is_operator_only(capability) is (capability is Capability.PREP_LESSON_VETO)
    assert not is_destructive_capability(Capability.PREP_GAPS_REPORT)  # additive
    assert is_destructive_capability(Capability.PREP_LESSON_VETO)


def test_every_grade_refusal_token_is_a_public_safe_detail() -> None:
    from my_pa.application.prep_review import grade_refusal
    from my_pa.domain.meeting.prep_review import GradeField, GradeInvalidError

    public = {detail.value for detail in SafeDetail}
    for field in GradeField:
        refusal = grade_refusal(GradeInvalidError(field))
        assert [detail.value for detail in refusal.safe_details] == [field.value]
        assert field.value in public


@pytest.mark.parametrize("forged", ["writer_ref", "grader_platform", "platform", "prep_platform"])
def test_the_normalizer_drops_a_payload_writer_or_platform_from_a_grade(forged: str) -> None:
    payload = {
        "lease_id": "plse_prepcontract0001",
        "verdicts": [{"item_id": "pitm_prepcontract0001", "verdict": "not_covered"}],
        "useful": 3,
        "useful_reasons": ["synthetic"],
        forged: "forged",
    }
    _, command = normalize(
        "prep.review.submit", document(Capability.PREP_REVIEW_SUBMIT, PRINCIPAL, payload)
    )
    assert forged not in repr(command)
    assert "forged" not in repr(command.grade())  # type: ignore[union-attr]

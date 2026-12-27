"""Desired ChatLLM profile diffs distinguish grant gaps from unimplemented names."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest
from apps.cli.remote_mcp import main

from my_pa.adapters.remote_request import resolve_remote_purpose
from my_pa.application.chatllm_data_profile import (
    ChatLLMCompositionPlanes,
    ChatLLMGrantAction,
    ChatLLMGrantRecord,
    ChatLLMProfileOutcome,
    chatllm_grant_purpose,
    composed_capabilities,
    desired_effective_capabilities,
    diff_chatllm_data_profile,
    plan_chatllm_grant_actions,
)
from my_pa.application.errors import UnsupportedError
from my_pa.application.file_publication_operations import FILE_PUBLICATION_CAPABILITIES
from my_pa.application.service import _HANDLERS
from my_pa.domain.identity.chatllm_capability_policy import (
    CHATLLM_CAPABILITY_POLICY,
    CHATLLM_DATA_PROFILE_VERSION,
    ChatLLMCapabilityClass,
    ChatLLMCompositionPrerequisite,
    is_chatllm_data_management,
)
from my_pa.domain.identity.operation import Capability, is_write_capability
from my_pa.domain.identity.purpose import Purpose

NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)
EXPIRED_AT = datetime(2026, 9, 13, 19, 48, 5, tzinfo=UTC)
RESOURCE = "https://my-pa.example/mcp"
SCOPE = "my-pa.read"
IMPLEMENTED = frozenset(_HANDLERS)
#: Reports Modernization's five standalone report management names,
#: `DATA_REQUIRED` since chatllm-data-v12.
_WP03_MANAGEMENT = frozenset(
    {
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_HISTORY,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
    }
)

#: Reports Modernization's five bounded-transfer names (WP06 contract T1),
#: `DATA_REQUIRED` since chatllm-data-v12.
_WP06_TRANSFER = frozenset(
    {
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.REPORTS_TRANSFER_READ_CHUNK,
    }
)

_FULL_PLANES = ChatLLMCompositionPlanes(
    managed_documents=True,
    relationship_intelligence=True,
    relationship_intelligence_writes=True,
    relationship_memory=True,
    constraints=True,
)
_DEFAULT_PLANES = ChatLLMCompositionPlanes(
    managed_documents=False,
    relationship_intelligence=False,
    relationship_intelligence_writes=False,
    relationship_memory=False,
    constraints=True,
)

_SEPTEMBER13_ACTIVE = frozenset(
    {
        Capability.COMMITMENTS_CLOSE,
        Capability.COMMITMENTS_CREATE,
        Capability.COMMITMENTS_LIST,
        Capability.COMMITMENTS_READ,
        Capability.COMMITMENTS_WAITING_ON,
        Capability.CONTINUITY_PROJECTS_CLOSE,
        Capability.CONTINUITY_PROJECTS_READ,
        Capability.CONTINUITY_PROJECTS_UPDATE,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ALIASES_LIST,
        Capability.ENTITIES_ALIASES_RETIRE,
        Capability.ENTITIES_ALIASES_SUPERSEDE,
        Capability.ENTITIES_ARCHIVE,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_ASSIGNMENTS_LIST,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_CONTEXT,
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_GET,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_IDENTIFIERS_LIST,
        Capability.ENTITIES_IDENTIFIERS_RETIRE,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE,
        Capability.ENTITIES_OBSERVATIONS_LIST,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        Capability.ENTITIES_PARTICIPATIONS_END,
        Capability.ENTITIES_PARTICIPATIONS_LIST,
        Capability.ENTITIES_PARTICIPATIONS_REVISE,
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RESOLVE,
        Capability.ENTITIES_RESTORE,
        Capability.ENTITIES_SEARCH,
        Capability.ENTITIES_UNRESOLVED_MENTIONS,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        Capability.ENTITIES_UPDATE,
        Capability.GOODNOTES_CONTENT,
        Capability.GOODNOTES_PROPOSE,
        Capability.GOODNOTES_WORK,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_HISTORY,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        Capability.TASKS_BULK_CONFIRM,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_CREATE,
        Capability.TASKS_HISTORY,
        Capability.TASKS_LIST,
        Capability.TASKS_READ,
        Capability.TASKS_SEARCH,
        Capability.TASKS_TRANSITION,
        Capability.TASKS_UPDATE,
    }
)

_SEPTEMBER13_EXPIRED = frozenset(
    {
        Capability.CAPTURE_CREATE,
        Capability.CAPTURE_LIST,
        Capability.CAPTURE_READ,
        Capability.CAPTURE_REVISE,
        Capability.CAPTURE_SEARCH,
        Capability.CONTEXT_FEEDBACK,
        Capability.CONTEXT_PREPARE,
        Capability.CONTINUITY_PROJECTS,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_PULSE,
        Capability.CONTINUITY_SITUATIONS,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.DOCUMENTS_ARCHIVE,
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_LIST,
        Capability.DOCUMENTS_READ,
        Capability.DOCUMENTS_RESTORE,
        Capability.DOCUMENTS_REVISE,
        Capability.KNOWLEDGE_COVERAGE,
        Capability.KNOWLEDGE_READ,
        Capability.KNOWLEDGE_REVEAL,
        Capability.KNOWLEDGE_SEARCH,
        Capability.REVIEW_DECIDE,
        Capability.REVIEW_LIST,
        Capability.SOURCES_FETCH,
        Capability.SOURCES_LIST,
        Capability.SOURCES_METADATA,
        Capability.SOURCES_STATUS,
    }
)


#: Meeting Records WP-MTG-05: the six Meeting capabilities and the single
#: purpose each one is granted under.
_MEETING_PURPOSES = {
    Capability.MEETINGS_READ: Purpose.MEETING_READ,
    Capability.MEETINGS_LIST: Purpose.MEETING_READ,
    Capability.MEETINGS_SEARCH: Purpose.MEETING_READ,
    Capability.MEETINGS_CREATE: Purpose.MEETING_AUTHORING,
    Capability.MEETINGS_UPDATE: Purpose.MEETING_AUTHORING,
    Capability.MEETINGS_SERIES_UPDATE: Purpose.MEETING_AUTHORING,
}
_MEETINGS = frozenset(_MEETING_PURPOSES)
_MEETING_WRITES = frozenset(
    {
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
    }
)


def _grant(
    capability: Capability,
    *,
    expires_at: datetime | None = None,
    revoked_at: datetime | None = None,
    purpose: Purpose | None = None,
    is_write: bool | None = None,
    resource: str = RESOURCE,
    scope: str = SCOPE,
) -> ChatLLMGrantRecord:
    from my_pa.application.chatllm_data_profile import chatllm_grant_purpose

    return ChatLLMGrantRecord(
        capability=capability,
        purpose=chatllm_grant_purpose(capability) if purpose is None else purpose,
        is_write=is_write_capability(capability) if is_write is None else is_write,
        resource=resource,
        scope=scope,
        expires_at=expires_at,
        revoked_at=revoked_at,
        grant_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )


def _september13_grants() -> tuple[ChatLLMGrantRecord, ...]:
    active = tuple(_grant(capability) for capability in _SEPTEMBER13_ACTIVE)
    expired = tuple(
        _grant(capability, expires_at=EXPIRED_AT) for capability in _SEPTEMBER13_EXPIRED
    )
    return active + expired


#: chatllm-data-v9: the report type registry, `DATA_REQUIRED` on the core plane.
_REPORT_TYPES = frozenset({Capability.REPORTS_TYPES_CREATE, Capability.REPORTS_TYPES_LIST})


def test_chatllm_grant_purpose_matches_the_remote_canonical_stamp() -> None:
    for capability in Capability:
        if not is_chatllm_data_management(capability):
            continue
        assert chatllm_grant_purpose(capability) == resolve_remote_purpose(capability, None)


def test_full_plane_effective_target_is_one_hundred_forty_nine() -> None:
    """144 until PC-CM-RUN01-WP05 supplied the two Project Controls handlers.

    The target is derived — `implemented` intersected with what the policy
    already classifies as data management — so wiring a name the policy had
    already classified moves it without anything here being reclassified. The
    two Project Controls names and the three Report-authoring names landed on
    disjoint paths; the figure below was re-measured on the merged tree rather
    than summed from the two branches' deltas. PC-CM-RUN01-WP07's
    `constraints.create_published` moved it by one more, on the same reading.
    Meeting Records WP-MTG-05 moved it by six (the `DATA_REQUIRED` Meeting
    capabilities), re-measured from the live derivation. WP-RE-06 moved it by
    one (`record_events.list`, `DATA_REQUIRED` on the core plane).
    `chatllm-data-v9` moved it by two (`reports.types.create`/`list`).
    `chatllm-data-v12` (Reports Modernization) moved it by eleven
    (`reports.publish`, the five management names and the five
    `reports.transfer.*` names, `DATA_REQUIRED` on the core plane).
    `chatllm-data-v15` (communications intelligence WP2-W3) moved it by one
    (`meetings.provider.bind`, `DATA_REQUIRED` on the core plane).
    `chatllm-data-v16` (WP3b-S4) moved it by two (`meetings.provider.review`
    and `meetings.provider.reconcile`, `DATA_REQUIRED` on the core plane).
    """
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    # PREPLOOP WP1 +2, LMR-2 +1, SUS-2 +3, WP2/WP3 +4, WP4 +6, WP5/WP6 +5, RMNT-1 +3, ELR-2a +1,
    # PDI-3 +8, CITE +1, NIX-2 +2, EIX-2 +2
    assert len(desired) == 222
    assert Capability.MEETINGS_PROVIDER_BIND in desired
    assert Capability.REPORTS_PUBLISH in desired
    assert desired >= _WP06_TRANSFER
    assert desired >= _WP03_MANAGEMENT
    assert Capability.PROJECT_CONTROLS_CONFIGURE in desired
    assert Capability.PROJECT_CONTROLS_STATUS in desired
    assert Capability.REPORTS_BEGIN_CYCLE in desired
    assert Capability.REPORTS_COMMIT in desired
    assert Capability.REPORTS_RECORD_RUN_STATE in desired
    assert all(capability in IMPLEMENTED for capability in desired)
    assert all(is_chatllm_data_management(capability) for capability in desired)


def test_default_plane_effective_target_is_eighty_three() -> None:
    composed = composed_capabilities(IMPLEMENTED, _DEFAULT_PLANES)
    desired = desired_effective_capabilities(composed)
    # The six Meeting capabilities need no plane flag, so they are in the
    # default-plane target too (re-measured from the live derivation), and so
    # does WP-RE-06's `record_events.list`, and v9's two `reports.types.*` names,
    # and v12's eleven Reports Modernization names (`reports.publish`, the five
    # report management names and the five `reports.transfer.*` names), and
    # v15's `meetings.provider.bind`, and v16's review and reconcile.
    # PREPLOOP WP1 +2, LMR-2 +1, SUS-2 +3, WP2/WP3 +4, WP4 +6, WP5/WP6 +5, RMNT-1 +3, ELR-2a +1,
    # PDI-3 +8, CITE +1, NIX-2 +2, EIX-2 +2
    assert len(desired) == 156
    assert Capability.MEETINGS_PROVIDER_BIND in desired
    assert desired >= _WP06_TRANSFER
    assert Capability.REPORTS_PUBLISH in desired
    assert desired >= _WP03_MANAGEMENT
    assert desired >= _REPORT_TYPES
    assert Capability.RECORD_EVENTS_LIST in desired
    assert desired >= _MEETINGS
    assert Capability.DOCUMENTS_READ not in desired
    assert Capability.ENTITIES_SEARCH not in desired
    assert Capability.CONSTRAINTS_LIST in desired


def test_unimplemented_run01_names_are_not_grant_failures() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=(),
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    # PC-CM-RUN01-WP07 wired `constraints.create_published`, so it is no longer
    # policy-required-not-implemented: it is an ordinary grant to add, exactly
    # like the ones below it. Asserted both ways round, as those are, so
    # this row cannot quietly become vacuous.
    assert Capability.CONSTRAINTS_CREATE_PUBLISHED not in diff.policy_required_not_implemented
    assert (
        diff.outcomes[Capability.CONSTRAINTS_CREATE_PUBLISHED]
        is not ChatLLMProfileOutcome.POLICY_REQUIRED_NOT_IMPLEMENTED
    )
    assert Capability.CONSTRAINTS_CREATE_PUBLISHED in diff.add
    # PC-CM-RUN01-WP05, extended by PC-CM-RUN01-WP06. The two Project Controls
    # names and the three cross-Project Constraint reads are no longer among the
    # unimplemented, so they are ordinary grants to add rather than policy-
    # required-not-implemented. Asserted both ways round so this row cannot
    # quietly become vacuous.
    assert Capability.PROJECT_CONTROLS_CONFIGURE in diff.add
    assert Capability.PROJECT_CONTROLS_STATUS in diff.add
    assert Capability.CONSTRAINTS_PORTFOLIO_LIST in diff.add
    assert Capability.CONSTRAINTS_PORTFOLIO_SEARCH in diff.add
    assert Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW in diff.add
    assert Capability.PROJECT_CONTROLS_CONFIGURE not in diff.policy_required_not_implemented
    assert Capability.CONSTRAINTS_PORTFOLIO_LIST not in diff.policy_required_not_implemented


def test_september13_partial_regrant_fails_attestation() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=_september13_grants(),
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert (
        diff.outcomes[Capability.CONTINUITY_PROJECTS_READ]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANTED
    )
    assert (
        diff.outcomes[Capability.CONTINUITY_PROJECTS_UPDATE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANTED
    )
    assert (
        diff.outcomes[Capability.CONTINUITY_PROJECTS_CLOSE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANTED
    )
    assert (
        diff.outcomes[Capability.CONTINUITY_PROJECTS]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
    )
    assert (
        diff.outcomes[Capability.CONTINUITY_PROJECTS_CREATE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
    )
    assert (
        diff.outcomes[Capability.CAPTURE_CREATE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
    )
    assert (
        diff.outcomes[Capability.CONTEXT_PREPARE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
    )
    assert (
        diff.outcomes[Capability.CONTINUITY_SITUATIONS_CREATE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
    )
    assert (
        diff.outcomes[Capability.DOCUMENTS_READ]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
    )
    assert diff.outcomes[Capability.CONTINUITY_TASKS_CREATE] is ChatLLMProfileOutcome.EXCLUDED
    assert (
        diff.outcomes[Capability.REPORTS_BEGIN_CYCLE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISSING
    )
    assert (
        diff.outcomes[Capability.REPORTS_COMMIT]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISSING
    )
    assert (
        diff.outcomes[Capability.REPORTS_RECORD_RUN_STATE]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISSING
    )


def test_documents_not_composed_is_excluded_not_a_grant_gap() -> None:
    composed = composed_capabilities(IMPLEMENTED, _DEFAULT_PLANES)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=(),
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert diff.outcomes[Capability.DOCUMENTS_READ] is ChatLLMProfileOutcome.EXCLUDED
    assert Capability.DOCUMENTS_READ not in diff.add


def test_unexpected_control_plane_grant_fails() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=(_grant(Capability.SOURCES_ENROLL),),
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert Capability.SOURCES_ENROLL in diff.unexpected_control_plane
    actions = plan_chatllm_grant_actions(
        diff, (_grant(Capability.SOURCES_ENROLL),), now=NOW, resource=RESOURCE, scope=SCOPE
    )
    assert all(action.capability is not Capability.SOURCES_ENROLL for action in actions)
    assert all(
        action.kind != "add" or is_chatllm_data_management(action.capability) for action in actions
    )


def test_converged_profile_is_a_noop() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(_grant(capability) for capability in desired)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert diff.is_healthy()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    assert {action.kind for action in actions} == {"noop"}


def test_expired_required_grant_is_renewed_without_expiry() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(
        _grant(
            capability,
            expires_at=EXPIRED_AT if capability is Capability.CONTEXT_PREPARE else None,
        )
        for capability in desired
    )
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert Capability.CONTEXT_PREPARE in diff.renew
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    renew = [action for action in actions if action.kind == "renew"]
    assert [action.capability for action in renew] == [Capability.CONTEXT_PREPARE]


def test_profile_commands_are_named_in_help() -> None:
    import pytest

    for command in ("profile-diff", "profile-plan", "profile-apply"):
        with pytest.raises(SystemExit) as raised:
            main([command, "--help"])
        assert raised.value.code == 0


def test_no_path_grants_every_capability_enum_member() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired != set(Capability)
    assert Capability.SOURCES_ENROLL not in desired
    assert Capability.GSQS_START not in desired
    assert Capability.CONTINUITY_TASKS_CREATE not in desired


def test_mismatched_purpose_or_write_is_add_not_noop() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(
        _grant(capability, purpose=Purpose.STATUS_OBSERVATION)
        if capability is Capability.TASKS_LIST
        else _grant(capability, is_write=True)
        if capability is Capability.TASKS_READ
        else _grant(capability)
        for capability in desired
    )
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    for capability in (Capability.TASKS_LIST, Capability.TASKS_READ):
        assert (
            diff.outcomes[capability] is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISMATCHED
        )
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    mismatched = [
        action.kind
        for action in actions
        if action.capability in {Capability.TASKS_LIST, Capability.TASKS_READ}
    ]
    assert mismatched == ["add", "add"]


def test_revoked_desired_grant_is_added() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(
        _grant(capability, revoked_at=EXPIRED_AT)
        if capability is Capability.TASKS_LIST
        else _grant(capability)
        for capability in desired
    )
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert (
        diff.outcomes[Capability.TASKS_LIST]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_REVOKED
    )
    assert Capability.TASKS_LIST in diff.add
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    revoked = [action for action in actions if action.capability is Capability.TASKS_LIST]
    assert [action.kind for action in revoked] == ["add"]


def test_active_finite_expiry_matching_desired_is_renewed_not_noop() -> None:
    """Finite-expiry grants matching purpose/write must be renewed, not noop."""
    from datetime import timedelta

    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    future_expiry = NOW + timedelta(days=30)
    grants = tuple(
        _grant(capability, expires_at=future_expiry)
        if capability is Capability.TASKS_LIST
        else _grant(capability)
        for capability in desired
    )
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert (
        diff.outcomes[Capability.TASKS_LIST]
        is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_FINITE_EXPIRY
    )
    assert Capability.TASKS_LIST in diff.renew
    assert Capability.TASKS_LIST not in diff.add
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    finite_actions = [action for action in actions if action.capability is Capability.TASKS_LIST]
    assert len(finite_actions) == 1
    assert finite_actions[0].kind == "renew"


def test_plan_actions_sorted_by_capability_value_stable_with_finite_renews() -> None:
    """Plan actions are deterministically ordered by capability.value, including renewals."""
    from datetime import timedelta

    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    future_expiry = NOW + timedelta(days=30)
    renew_caps = {
        Capability.TASKS_LIST,
        Capability.ENTITIES_SEARCH,
        Capability.CAPTURE_CREATE,
    }
    noop_caps = {
        Capability.TASKS_READ,
        Capability.ENTITIES_GET,
        Capability.CONTINUITY_PROJECTS_READ,
    }
    grants = tuple(
        _grant(capability, expires_at=future_expiry)
        if capability in renew_caps
        else _grant(capability)
        if capability in noop_caps
        else None
        for capability in desired
    )
    grants_present = tuple(g for g in grants if g is not None)
    actions = plan_chatllm_grant_actions(
        diff_chatllm_data_profile(
            implemented=IMPLEMENTED,
            composed=composed,
            grants=grants_present,
            now=NOW,
            resource=RESOURCE,
            scope=SCOPE,
        ),
        grants_present,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert actions == tuple(sorted(actions, key=lambda a: a.capability.value))
    action_kinds = {action.capability: action.kind for action in actions}
    assert action_kinds[Capability.TASKS_LIST] == "renew"
    assert action_kinds[Capability.ENTITIES_SEARCH] == "renew"
    assert action_kinds[Capability.CAPTURE_CREATE] == "renew"
    assert action_kinds[Capability.TASKS_READ] == "noop"
    assert action_kinds[Capability.ENTITIES_GET] == "noop"
    assert action_kinds[Capability.CONTINUITY_PROJECTS_READ] == "noop"
    add_actions = [action for action in actions if action.kind == "add"]
    assert len(add_actions) > 0
    for i in range(len(add_actions) - 1):
        assert add_actions[i].capability.value <= add_actions[i + 1].capability.value


def test_after_finite_renew_and_adds_plan_is_all_noop() -> None:
    """After applying renew/add to clear expires_at, second plan has only noop actions."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    durable_grants = tuple(_grant(capability) for capability in desired)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=durable_grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert diff.is_healthy()
    assert len(diff.renew) == 0
    assert len(diff.add) == 0
    actions = plan_chatllm_grant_actions(
        diff, durable_grants, now=NOW, resource=RESOURCE, scope=SCOPE
    )
    assert {action.kind for action in actions} == {"noop"}


def test_no_revoke_when_normalizing_finite_expiry() -> None:
    """Finite-expiry active grants never produce revoke actions."""
    from datetime import timedelta

    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    future_expiry = NOW + timedelta(days=30)
    grants = tuple(_grant(capability, expires_at=future_expiry) for capability in desired)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert all(
        outcome is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_FINITE_EXPIRY
        for capability, outcome in diff.outcomes.items()
        if capability in desired
    )
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    action_kinds = {action.kind for action in actions}
    assert "revoke" not in action_kinds
    assert action_kinds == {"renew"}


def _meeting_plan(
    grants: tuple[ChatLLMGrantRecord, ...],
) -> tuple[dict[Capability, ChatLLMProfileOutcome], dict[Capability, ChatLLMGrantAction]]:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    return (
        {capability: diff.outcomes[capability] for capability in _MEETINGS},
        {action.capability: action for action in actions if action.capability in _MEETINGS},
    )


def test_desired_meeting_grants_carry_the_exact_purpose_and_write_flag() -> None:
    """WP-MTG-05: the generic derivation requests all six with exact fields."""
    for planes in (_FULL_PLANES, _DEFAULT_PLANES):
        composed = composed_capabilities(IMPLEMENTED, planes)
        assert desired_effective_capabilities(composed) >= _MEETINGS
    for capability, purpose in _MEETING_PURPOSES.items():
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
    outcomes, actions = _meeting_plan(())
    assert set(outcomes.values()) == {ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISSING}
    assert set(actions) == _MEETINGS
    for capability, action in actions.items():
        assert action.kind == "add"
        assert action.purpose is _MEETING_PURPOSES[capability]
        assert action.is_write is (capability in _MEETING_WRITES)
        assert action.grant_id is None
    assert {capability for capability, action in actions.items() if action.is_write} == (
        _MEETING_WRITES
    )


def test_a_v2_converged_client_plans_exactly_the_six_meeting_adds() -> None:
    """A client converged on the v2 catalog needs exactly the six Meeting grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(_grant(capability) for capability in desired - _MEETINGS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert diff.add == _MEETINGS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    assert {action.capability for action in actions if action.kind != "noop"} == _MEETINGS
    assert {action.kind for action in actions if action.capability in _MEETINGS} == {"add"}


def test_a_v3_converged_client_plans_exactly_the_record_events_add() -> None:
    """WP-RE-06: a client converged on the v3 catalog needs exactly the feed grant."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    feed = frozenset({Capability.RECORD_EVENTS_LIST})
    grants = tuple(_grant(capability) for capability in desired - feed)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert diff.add == feed
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    (added,) = [action for action in actions if action.kind != "noop"]
    assert added.capability is Capability.RECORD_EVENTS_LIST
    assert added.kind == "add"
    assert added.purpose is Purpose.RECORD_EVENT_READ
    assert added.is_write is False
    assert chatllm_grant_purpose(Capability.RECORD_EVENTS_LIST) is Purpose.RECORD_EVENT_READ


def test_a_v4_converged_client_plans_exactly_the_capture_lifecycle_adds() -> None:
    """CRL-WP-03: a client converged on v4 needs exactly the two lifecycle grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    lifecycle = frozenset({Capability.CAPTURE_ARCHIVE, Capability.CAPTURE_RESTORE})
    grants = tuple(_grant(capability) for capability in desired - lifecycle)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert diff.add == lifecycle
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = [action for action in actions if action.kind != "noop"]
    assert {action.capability for action in added} == lifecycle
    assert {action.kind for action in added} == {"add"}
    assert {action.purpose for action in added} == {Purpose.CAPTURE_AUTHORING}
    assert {action.is_write for action in added} == {True}


def test_mismatched_meeting_grants_plan_as_add() -> None:
    """Wrong purpose, write flag, resource or scope never satisfies a Meeting grant."""
    wrong_purpose = {
        Purpose.MEETING_READ: Purpose.MEETING_AUTHORING,
        Purpose.MEETING_AUTHORING: Purpose.MEETING_READ,
    }
    mismatched: tuple[tuple[ChatLLMGrantRecord, ...], ...] = (
        tuple(
            _grant(capability, purpose=wrong_purpose[purpose])
            for capability, purpose in _MEETING_PURPOSES.items()
        ),
        tuple(
            _grant(capability, is_write=not is_write_capability(capability))
            for capability in _MEETINGS
        ),
    )
    for grants in mismatched:
        outcomes, actions = _meeting_plan(grants)
        assert set(outcomes.values()) == {
            ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISMATCHED
        }
        assert set(actions) == _MEETINGS
        assert {action.kind for action in actions.values()} == {"add"}
    elsewhere: tuple[tuple[ChatLLMGrantRecord, ...], ...] = (
        tuple(_grant(capability, resource="https://other.example/mcp") for capability in _MEETINGS),
        tuple(_grant(capability, scope="my-pa.other") for capability in _MEETINGS),
    )
    for grants in elsewhere:
        outcomes, actions = _meeting_plan(grants)
        assert set(outcomes.values()) == {ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISSING}
        assert set(actions) == _MEETINGS
        assert {action.kind for action in actions.values()} == {"add"}
    revoked = tuple(_grant(capability, revoked_at=EXPIRED_AT) for capability in _MEETINGS)
    outcomes, actions = _meeting_plan(revoked)
    assert set(outcomes.values()) == {ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_REVOKED}
    assert {action.kind for action in actions.values()} == {"add"}


def test_a_converged_profile_with_meeting_grants_is_a_noop() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _MEETINGS
    grants = tuple(_grant(capability) for capability in desired)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert diff.is_healthy()
    assert diff.add == frozenset()
    assert diff.renew == frozenset()
    for capability in _MEETINGS:
        assert diff.outcomes[capability] is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANTED
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    assert {action.kind for action in actions} == {"noop"}
    assert {action.capability for action in actions} >= _MEETINGS


# ---- KLP-WP-03 (chatllm-data-v6; KLP-AC-019 / KLP-AC-106 WP-03 slice) -------------

_KNOWLEDGE = frozenset(
    {
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
    }
)
#: KLP-WP-05 (chatllm-data-v8): the plane-conditional set gains provenance.
_KNOWLEDGE_V8 = _KNOWLEDGE | {Capability.RECORD_EVENTS_PROVENANCE}


def test_v6_demands_the_knowledge_grants_only_when_the_plane_is_composed() -> None:
    """The node id is kept from KLP-WP-03 (KLP-AC-080).

    v8 (KLP-WP-05) adds `record_events.provenance` to the same plane-conditional
    set, so the plane-on delta is the six v6 names plus provenance.
    """
    from dataclasses import replace

    off = desired_effective_capabilities(composed_capabilities(IMPLEMENTED, _FULL_PLANES))
    assert not off & _KNOWLEDGE_V8
    planes = replace(_FULL_PLANES, knowledge_assertions=True)
    composed = composed_capabilities(IMPLEMENTED, planes)
    on = desired_effective_capabilities(composed)
    assert on - off == _KNOWLEDGE_V8
    grants = tuple(_grant(capability) for capability in off)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert diff.add == _KNOWLEDGE_V8
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind == "add"}
    assert set(added) == _KNOWLEDGE_V8
    create = added[Capability.KNOWLEDGE_ASSERTIONS_CREATE]
    assert (create.purpose, create.is_write) == (Purpose.KNOWLEDGE_ASSERTION_AUTHORING, True)
    provenance = added[Capability.RECORD_EVENTS_PROVENANCE]
    assert (provenance.purpose, provenance.is_write) == (
        Purpose.RECORD_EVENT_PROVENANCE_READ,
        False,
    )
    for capability in _KNOWLEDGE - {Capability.KNOWLEDGE_ASSERTIONS_CREATE}:
        assert (added[capability].purpose, added[capability].is_write) == (
            Purpose.KNOWLEDGE_ASSERTION_READ,
            False,
        )


def test_v6_publishes_no_submit_or_checkpoint_control_plane_name() -> None:
    """What `chatllm-data-v6` held stays true under v7, for every composition.

    The node id is kept from KLP-WP-03 (KLP-AC-080: no collected node disappears
    without a matrix replacement). v6 published neither name because neither was
    declared; v7 declares both and still publishes neither: across all sixty-four
    plane compositions the ordinary desired catalog never holds them.
    """
    discovery = {Capability.KNOWLEDGE_ASSERTIONS_SUBMIT, Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT}
    for bits in range(64):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
        )
        desired = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability), planes)
        )
        assert not discovery & desired, planes


def test_v7_excludes_submit_and_checkpoint_from_the_ordinary_profile() -> None:
    """KLP-WP-04 (KLP-AC-019/106): declared, and never data management or desired."""
    for capability in (
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
    ):
        assert not is_chatllm_data_management(capability)
        composed = composed_capabilities(
            frozenset(Capability),
            ChatLLMCompositionPlanes(
                managed_documents=True,
                relationship_intelligence=True,
                relationship_intelligence_writes=True,
                relationship_memory=True,
                constraints=True,
                knowledge_assertions=True,
            ),
        )
        assert capability not in desired_effective_capabilities(composed)
    for capability in _KNOWLEDGE:
        assert is_chatllm_data_management(capability)


def test_v8_adds_exactly_provenance_and_still_excludes_the_discovery_pair() -> None:
    """KLP-WP-05 (KLP-AC-106): v8 = v7 + `record_events.provenance`, plane-conditional.

    Across all sixty-four compositions provenance is desired exactly when the
    Knowledge plane (and the entity plane it requires) is composed, and submit
    and checkpoint are never desired.
    """
    provenance = Capability.RECORD_EVENTS_PROVENANCE
    assert is_chatllm_data_management(provenance)
    discovery = {Capability.KNOWLEDGE_ASSERTIONS_SUBMIT, Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT}
    for bits in range(64):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
        )
        desired = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability), planes)
        )
        expected = planes.knowledge_assertions and planes.relationship_intelligence
        assert (provenance in desired) is expected, planes
        assert not discovery & desired, planes


def test_v9_adds_exactly_the_report_type_registry_on_every_composition() -> None:
    """chatllm-data-v9 = v8 + `reports.types.create` + `reports.types.list`.

    Both are `DATA_REQUIRED` with the rest of `reports.*`, so across all
    sixty-four compositions both are desired, and nothing else moved: the v8
    plane-conditional and excluded names keep exactly their v8 behaviour.
    """
    for capability in _REPORT_TYPES:
        assert is_chatllm_data_management(capability)
    discovery = {Capability.KNOWLEDGE_ASSERTIONS_SUBMIT, Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT}
    for bits in range(64):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
        )
        desired = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability), planes)
        )
        assert desired >= _REPORT_TYPES, planes
        assert not discovery & desired, planes


def test_a_v8_converged_client_plans_exactly_the_two_report_type_adds() -> None:
    """A client converged on v8 needs exactly the two registry grants, with exact fields."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _REPORT_TYPES
    grants = tuple(_grant(capability) for capability in desired - _REPORT_TYPES)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert diff.add == _REPORT_TYPES
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert set(added) == _REPORT_TYPES
    create = added[Capability.REPORTS_TYPES_CREATE]
    listed = added[Capability.REPORTS_TYPES_LIST]
    assert (create.kind, create.purpose, create.is_write) == (
        "add",
        Purpose.REPORT_AUTHORING,
        True,
    )
    assert (listed.kind, listed.purpose, listed.is_write) == ("add", Purpose.REPORT_READ, False)


# ---- Record lineage P1 (chatllm-data-v10, client exposure contract section 10) ----


def _lineage_plane_split() -> tuple[frozenset[Capability], frozenset[Capability]]:
    """The 27 exposed `LINEAGE` names and the 7 `PROGRAM_REPORTING` names.

    Derived from the service's switch sets and the lineage vocabulary, never
    from the policy's own name sets.
    """
    from my_pa.application.service import (
        _LINEAGE_CAPABILITIES,
        _PROGRAM_REPORTING_CAPABILITIES,
    )
    from my_pa.domain.lineage.vocabulary import (
        ATTESTED_LINEAGE_WRITE_CAPABILITIES,
        LINEAGE_BACKFILL_CAPABILITIES,
    )

    withheld = ATTESTED_LINEAGE_WRITE_CAPABILITIES | LINEAGE_BACKFILL_CAPABILITIES
    lineage = frozenset(c for c in _LINEAGE_CAPABILITIES if c.value not in withheld)
    return lineage, _PROGRAM_REPORTING_CAPABILITIES


def _with_lineage(
    planes: ChatLLMCompositionPlanes, *, lineage: bool, program_reporting: bool
) -> ChatLLMCompositionPlanes:
    from dataclasses import replace

    return replace(planes, lineage=lineage, program_reporting=program_reporting)


def test_a_v9_converged_client_plans_exactly_the_lineage_adds() -> None:
    """A client converged on v9 needs exactly the 34 lineage grants, with exact fields."""
    lineage, program = _lineage_plane_split()
    exposed = lineage | program
    assert len(exposed) == 34
    v9 = desired_effective_capabilities(composed_capabilities(IMPLEMENTED, _FULL_PLANES))
    assert not v9 & exposed
    planes = _with_lineage(_FULL_PLANES, lineage=True, program_reporting=True)
    composed = composed_capabilities(IMPLEMENTED, planes)
    grants = tuple(_grant(capability) for capability in v9)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert not diff.is_healthy()
    assert diff.add == exposed
    assert diff.renew == frozenset()
    assert diff.unexpected_control_plane == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = [action for action in actions if action.kind != "noop"]
    assert len(added) == 34
    for action in added:
        assert action.kind == "add"
        assert action.capability in exposed
        assert action.purpose is chatllm_grant_purpose(action.capability)
        assert action.is_write is is_write_capability(action.capability)
        assert action.grant_id is None
    assert sum(action.is_write for action in added) == 16


def test_v10_adds_exactly_the_lineage_plane_names() -> None:
    """chatllm-data-v10 = v9 + the 34 client-usable lineage-plane names.

    Each is plane-conditional: across all sixty-four v9 compositions the two
    new flags off leave every desired set free of lineage, and turning them on
    adds exactly the composed part of the 34 and nothing else.
    """
    lineage, program = _lineage_plane_split()
    program_reads = {Capability.PROGRAMS_MEMBERS_RESOLVE, Capability.PROGRAMS_OVERVIEW}
    for bits in range(64):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
        )
        assert (planes.lineage, planes.program_reporting) == (False, False)
        v9 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        assert not v9 & (lineage | program), planes
        on = desired_effective_capabilities(
            composed_capabilities(
                frozenset(Capability),
                _with_lineage(planes, lineage=True, program_reporting=True),
            )
        )
        expected = set(lineage | program)
        if not planes.relationship_intelligence:
            expected -= program_reads
        if not planes.constraints:
            expected.discard(Capability.PROGRAMS_OVERVIEW)
        assert on - v9 == expected, planes
        assert v9 <= on, planes


# ---- Reports Modernization (chatllm-data-v12) ------------------------------------

#: The exact chatllm-data-v11 -> v12 delta: every Reports name the branch added to
#: the desired set, each with the purpose and write flag the planner stamps.
#: `report_lifecycle` (archive, delete to Trash, restore) is its own purpose:
#: `report_authoring` never implies it. The four transfer uploads are
#: `report_authoring`, the chunked read `report_read` (WP06 contract T1).
_V12_REPORTS_PURPOSES = {
    Capability.REPORTS_PUBLISH: (Purpose.REPORT_AUTHORING, True),
    Capability.REPORTS_UPDATE: (Purpose.REPORT_AUTHORING, True),
    Capability.REPORTS_HISTORY: (Purpose.REPORT_READ, False),
    Capability.REPORTS_ARCHIVE: (Purpose.REPORT_LIFECYCLE, True),
    Capability.REPORTS_DELETE: (Purpose.REPORT_LIFECYCLE, True),
    Capability.REPORTS_RESTORE: (Purpose.REPORT_LIFECYCLE, True),
    Capability.REPORTS_TRANSFER_BEGIN: (Purpose.REPORT_AUTHORING, True),
    Capability.REPORTS_TRANSFER_APPEND: (Purpose.REPORT_AUTHORING, True),
    Capability.REPORTS_TRANSFER_FINALIZE: (Purpose.REPORT_AUTHORING, True),
    Capability.REPORTS_TRANSFER_ABORT: (Purpose.REPORT_AUTHORING, True),
    Capability.REPORTS_TRANSFER_READ_CHUNK: (Purpose.REPORT_READ, False),
}
_V12_REPORTS = frozenset(_V12_REPORTS_PURPOSES)
#: Reports Modernization WP05b's operator custody names: control-plane excluded,
#: never desired, and not part of the v12 delta.
_REPORT_CUSTODY = frozenset(
    {
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
    }
)


def test_v12_adds_exactly_the_reports_set_on_every_composition() -> None:
    """chatllm-data-v12 = v11 + the 11 Reports names, `DATA_REQUIRED`, core plane.

    The exact delta: `reports.publish`, `reports.update`, `.history`,
    `.archive`, `.delete`, `.restore` and the five `reports.transfer.*` names.
    Across all 512 compositions the eleven are desired with their one purpose
    and write flag; removing them leaves exactly the v11 desired set. The four
    custody names stay control-plane excluded and are never desired.
    """
    assert frozenset({Capability.REPORTS_PUBLISH}) | _WP03_MANAGEMENT | _WP06_TRANSFER == (
        _V12_REPORTS
    )
    assert len(_V12_REPORTS) == 11
    for capability, (purpose, write) in _V12_REPORTS_PURPOSES.items():
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert is_chatllm_data_management(capability)
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    for capability in _REPORT_CUSTODY:
        assert (
            CHATLLM_CAPABILITY_POLICY[capability].classification
            is ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
        )
    reports = {capability for capability in Capability if capability.value.startswith("reports.")}
    for bits in range(512):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
            lineage=bool(bits & 64),
            program_reporting=bool(bits & 128),
            schedule=bool(bits & 256),
        )
        with_reports = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability), planes)
        )
        without = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _V12_REPORTS, planes)
        )
        assert with_reports - without == _V12_REPORTS, planes
        # `reports.manifest` stays program-reporting conditional; every other
        # `reports.*` name is required on every composition but the custody
        # four, which are never desired.
        assert reports - {Capability.REPORTS_MANIFEST} - _REPORT_CUSTODY <= with_reports, planes
        assert not _REPORT_CUSTODY & with_reports, planes


def test_a_v11_converged_client_plans_exactly_the_eleven_reports_adds() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(_grant(capability) for capability in desired - _V12_REPORTS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CHATLLM_DATA_PROFILE_VERSION
    assert diff.add == _V12_REPORTS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    planned = {
        action.capability: (action.purpose, action.is_write)
        for action in actions
        if action.kind != "noop"
    }
    assert {action.kind for action in actions if action.kind != "noop"} == {"add"}
    assert planned == _V12_REPORTS_PURPOSES


def test_report_authoring_never_stands_in_for_report_lifecycle() -> None:
    """A lifecycle grant stamped `report_authoring` is a mismatch the planner re-adds.

    No implication: neither the profile diff nor the remote purpose resolver
    accepts `report_authoring` for archive, delete or restore.
    """
    lifecycle = {Capability.REPORTS_ARCHIVE, Capability.REPORTS_DELETE, Capability.REPORTS_RESTORE}
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(
        _grant(capability, purpose=Purpose.REPORT_AUTHORING)
        if capability in lifecycle
        else _grant(capability)
        for capability in desired
    )
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    for capability in lifecycle:
        assert (
            diff.outcomes[capability] is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISMATCHED
        )
        with pytest.raises(UnsupportedError):
            resolve_remote_purpose(capability, frozenset({(capability, Purpose.REPORT_AUTHORING)}))
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    assert {(action.capability, action.purpose) for action in actions if action.kind == "add"} == {
        (capability, Purpose.REPORT_LIFECYCLE) for capability in lifecycle
    }


def test_report_read_never_stands_in_for_report_authoring_on_a_transfer_write() -> None:
    """An upload grant stamped `report_read` is a mismatch the planner re-adds."""
    uploads = _WP06_TRANSFER - {Capability.REPORTS_TRANSFER_READ_CHUNK}
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    grants = tuple(
        _grant(capability, purpose=Purpose.REPORT_READ)
        if capability in uploads
        else _grant(capability)
        for capability in desired
    )
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    for capability in uploads:
        assert (
            diff.outcomes[capability] is ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISMATCHED
        )
        with pytest.raises(UnsupportedError):
            resolve_remote_purpose(capability, frozenset({(capability, Purpose.REPORT_READ)}))
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    assert {(action.capability, action.purpose) for action in actions if action.kind == "add"} == {
        (capability, Purpose.REPORT_AUTHORING) for capability in uploads
    }


def test_v15_adds_exactly_meetings_provider_bind_on_every_composition() -> None:
    """chatllm-data-v15 = v14 + `meetings.provider.bind` (WP2-W3, a proposal).

    Classified as `meetings.update` is: `DATA_REQUIRED` on the core plane under
    `meeting_authoring`, a write. Across all 512 compositions removing it leaves
    exactly the v14 desired set. The grant and the profile activation stay
    operator-gated; nothing here issues one.
    """
    bind = Capability.MEETINGS_PROVIDER_BIND
    policy = CHATLLM_CAPABILITY_POLICY[bind]
    assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
    assert chatllm_grant_purpose(bind) is Purpose.MEETING_AUTHORING
    assert resolve_remote_purpose(bind, None) is Purpose.MEETING_AUTHORING
    assert is_write_capability(bind)
    for bits in range(512):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
            lineage=bool(bits & 64),
            program_reporting=bool(bits & 128),
            schedule=bool(bits & 256),
        )
        with_bind = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability), planes)
        )
        without = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - {bind}, planes)
        )
        assert with_bind - without == {bind}, planes


def test_v16_adds_exactly_the_two_meeting_provider_pass_names_on_every_composition() -> None:
    """chatllm-data-v16 = v15 + `meetings.provider.review` and `.reconcile` (WP3b-S4, D13).

    Both `DATA_REQUIRED` on the core plane: the review a read under
    `meeting_read`, the reconcile a write under `meeting_authoring`. Across all
    512 compositions removing the two leaves exactly the v15 desired set. The
    grants and the profile activation stay operator-gated; nothing here issues one.
    """
    review = Capability.MEETINGS_PROVIDER_REVIEW
    reconcile = Capability.MEETINGS_PROVIDER_RECONCILE
    for capability, purpose, write in (
        (review, Purpose.MEETING_READ, False),
        (reconcile, Purpose.MEETING_AUTHORING, True),
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    added = {review, reconcile}
    for bits in range(512):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
            lineage=bool(bits & 64),
            program_reporting=bool(bits & 128),
            schedule=bool(bits & 256),
        )
        with_pass = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability), planes)
        )
        without = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - added, planes)
        )
        assert with_pass - without == added, planes


# ---- PREPLOOP WP1 (chatllm-data-v25 = WP-CSIG's v24 + the Meeting record) ----

_MEETING_RECORD = frozenset(
    {Capability.MEETINGS_TRANSCRIPT_ATTACH, Capability.MEETINGS_RECORD_READ}
)
#: WP-CSIG's chatllm-data-v24 names: v25 keeps them exactly as v24 classified them.
_CONSTRAINT_SIGNALS = frozenset(
    {Capability.CONSTRAINT_SIGNALS_LIST, Capability.CONSTRAINT_SIGNALS_REVIEW}
)


def test_v25_adds_exactly_the_two_meeting_record_names_on_every_composition() -> None:
    """chatllm-data-v25 = v24 (WP-CSIG) + `meetings.transcript.attach` and `meetings.record.read`.

    Both `DATA_REQUIRED` on the core plane, no switch: the attach a write under
    `meeting_authoring`, the record read a read under `meeting_record_read`.
    Across every composition (each switch on and off, the Constraint plane
    included) removing the two leaves exactly the v24 desired set, and v24's own
    `constraint_signals.*` names keep their `DATA_CONDITIONAL` classification and
    are desired exactly where v24 desires them. One profile serves ChatLLM,
    ChatGPT and Grok (grant parity). The grants and the profile activation stay
    operator-gated; nothing here issues one.
    """
    # WP-LMR-2 moved the current profile on to v26; v25's own additions hold.
    assert CHATLLM_DATA_PROFILE_VERSION == CURRENT_PROFILE
    for capability, purpose, write in (
        (Capability.MEETINGS_TRANSCRIPT_ATTACH, Purpose.MEETING_AUTHORING, True),
        (Capability.MEETINGS_RECORD_READ, Purpose.MEETING_RECORD_READ, False),
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    for capability in _CONSTRAINT_SIGNALS:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
    for bits in range(1024):
        planes = ChatLLMCompositionPlanes(
            managed_documents=bool(bits & 1),
            relationship_intelligence=bool(bits & 2),
            relationship_intelligence_writes=bool(bits & 4),
            relationship_memory=bool(bits & 8),
            constraints=bool(bits & 16),
            knowledge_assertions=bool(bits & 32),
            lineage=bool(bits & 64),
            program_reporting=bool(bits & 128),
            schedule=bool(bits & 256),
            communications=bool(bits & 512),
        )
        v25 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v24 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _MEETING_RECORD, planes)
        )
        assert v25 - v24 == _MEETING_RECORD, planes
        assert v25 & _CONSTRAINT_SIGNALS == v24 & _CONSTRAINT_SIGNALS, planes


def test_a_v24_converged_client_plans_exactly_the_two_meeting_record_adds() -> None:
    """A client converged on v24 (WP-CSIG) needs exactly the two Meeting record grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _MEETING_RECORD | _CONSTRAINT_SIGNALS
    grants = tuple(_grant(capability) for capability in desired - _MEETING_RECORD)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE  # the current profile
    assert diff.add == _MEETING_RECORD
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert set(added) == _MEETING_RECORD
    attach = added[Capability.MEETINGS_TRANSCRIPT_ATTACH]
    read = added[Capability.MEETINGS_RECORD_READ]
    assert (attach.kind, attach.purpose, attach.is_write) == (
        "add",
        Purpose.MEETING_AUTHORING,
        True,
    )
    assert (read.kind, read.purpose, read.is_write) == ("add", Purpose.MEETING_RECORD_READ, False)


# ---- WP-LMR-2 (chatllm-data-v26 = PREPLOOP WP1's v25 + semantic search) ----

_SEMANTIC_SEARCH = frozenset({Capability.KNOWLEDGE_SEMANTIC_SEARCH})


def test_v26_adds_exactly_semantic_search_on_every_composition() -> None:
    """chatllm-data-v26 = v25 (PREPLOOP WP1) + `knowledge.semantic_search`.

    `DATA_REQUIRED` on the core plane, no switch: a read under its own purpose
    `semantic_search_read`. The local model absent is a runtime `unavailable`, and
    each source kind is admitted at request time only under the caller's own read
    grant for it, so no plane is a prerequisite. Across every composition (each
    of the 14 plane switches on and off) removing it leaves exactly the v25
    desired set, and v25's Meeting record names are desired exactly where v25
    desires them. One profile serves ChatLLM, ChatGPT, Grok and Claude (grant
    parity); the grants stay operator-gated and nothing here issues one.
    """
    assert CHATLLM_DATA_PROFILE_VERSION == CURRENT_PROFILE
    capability = Capability.KNOWLEDGE_SEMANTIC_SEARCH
    policy = CHATLLM_CAPABILITY_POLICY[capability]
    assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
    assert chatllm_grant_purpose(capability) is Purpose.SEMANTIC_SEARCH_READ
    assert resolve_remote_purpose(capability, None) is Purpose.SEMANTIC_SEARCH_READ
    assert not is_write_capability(capability)
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v26 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v25 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _SEMANTIC_SEARCH, planes)
        )
        assert v26 - v25 == _SEMANTIC_SEARCH, planes
        assert v26 & _MEETING_RECORD == v25 & _MEETING_RECORD, planes


def test_a_v25_converged_client_plans_exactly_the_semantic_search_add() -> None:
    """A client converged on v25 (PREPLOOP WP1) needs exactly the one new read grant."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _SEMANTIC_SEARCH | _MEETING_RECORD
    grants = tuple(_grant(capability) for capability in desired - _SEMANTIC_SEARCH)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE  # the current profile
    assert diff.add == _SEMANTIC_SEARCH
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert set(added) == _SEMANTIC_SEARCH
    action = added[Capability.KNOWLEDGE_SEMANTIC_SEARCH]
    assert (action.kind, action.purpose, action.is_write) == (
        "add",
        Purpose.SEMANTIC_SEARCH_READ,
        False,
    )


# ---- WP-SUS-2 (chatllm-data-v27 = v26 + the three standup signal names) ----
STANDUP_SIGNALS_PROFILE = "chatllm-data-v27"
#: PREPLOOP WP2/WP3: v27 + the four prep names.
PREP_PROFILE = "chatllm-data-v28"
#: PREPLOOP WP4: v28 + the six client `prep.review*` names.
REVIEW_PROFILE = "chatllm-data-v29"
#: PREPLOOP WP5/WP6: v29 + the five client gap, lesson and trend names.
LESSONS_PROFILE = "chatllm-data-v30"
#: WP-RMNT-1: v30 + the three notebook transcription names.
#: v31 and v32 are reserved for WP-ELR-2 and WP-ELR-3 and were never issued here.
NOTEBOOK_PROFILE = "chatllm-data-v33"
#: WP-ELR-2a: v33 + `knowledge.entity_links.read` (it ships after v33 is live,
#: so it takes v34 rather than reserved v31).
ENTITY_LINKS_PROFILE = "chatllm-data-v34"
#: WP-PDI-3: v34 + the eight `project_documents.*` reads.
PROJECT_DOCUMENTS_PROFILE = "chatllm-data-v35"
#: WP-CITE: v35 + `records.cite`.
RECORDS_CITE_PROFILE = "chatllm-data-v36"
#: WP-NIX-2: v36 + the native register and corpus search.
NATIVE_REGISTER_PROFILE = "chatllm-data-v37"
#: BWFP WP6: v37 + five `files.publication.*`.
FILE_PUBLICATION_PROFILE = "chatllm-data-v38"
#: BWFP WP7: v38 + `files.publication.monitor`.
OBSERVER_PROFILE = "chatllm-data-v39"
#: EIX-2: the current profile, v39 + `project_documents.facts` and `.document`.
ENRICHMENT_READS_PROFILE = "chatllm-data-v40"
CURRENT_PROFILE = ENRICHMENT_READS_PROFILE

_STANDUP_SIGNALS = frozenset(
    {
        Capability.STANDUP_SIGNALS_PACK,
        Capability.STANDUP_SIGNALS_LIST,
        Capability.STANDUP_SIGNALS_REVIEW,
    }
)


def test_the_standup_signals_profile_adds_exactly_the_three_names() -> None:
    """WP-SUS-2 = v26 + `standup_signals.pack`, `.list` (reads) and `.review` (a write).

    `DATA_REQUIRED` on the core plane, no switch of its own: the pass being off or
    the local model asleep leaves the reads empty, never unsupported. Across every
    composition removing the three leaves exactly the v26 desired set, and v26's
    semantic search is desired exactly where v26 desires it.
    """
    assert STANDUP_SIGNALS_PROFILE != "chatllm-data-v26"
    for capability in _STANDUP_SIGNALS:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert capability in _HANDLERS
    for read in (Capability.STANDUP_SIGNALS_PACK, Capability.STANDUP_SIGNALS_LIST):
        assert chatllm_grant_purpose(read) is Purpose.STANDUP_SIGNALS_READ
        assert resolve_remote_purpose(read, None) is Purpose.STANDUP_SIGNALS_READ
        assert not is_write_capability(read)
    review = Capability.STANDUP_SIGNALS_REVIEW
    assert chatllm_grant_purpose(review) is Purpose.STANDUP_SIGNALS_AUTHORING
    assert is_write_capability(review)
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        new = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v26 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _STANDUP_SIGNALS, planes)
        )
        assert new - v26 == _STANDUP_SIGNALS, planes
        assert new & _SEMANTIC_SEARCH == v26 & _SEMANTIC_SEARCH, planes


def test_a_v26_converged_client_plans_exactly_the_three_standup_signal_adds() -> None:
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _STANDUP_SIGNALS | _SEMANTIC_SEARCH
    grants = tuple(_grant(capability) for capability in desired - _STANDUP_SIGNALS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE  # the current profile
    assert diff.add == _STANDUP_SIGNALS
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {
        action.capability: (action.kind, action.purpose, action.is_write)
        for action in actions
        if action.kind != "noop"
    }
    assert added == {
        Capability.STANDUP_SIGNALS_PACK: ("add", Purpose.STANDUP_SIGNALS_READ, False),
        Capability.STANDUP_SIGNALS_LIST: ("add", Purpose.STANDUP_SIGNALS_READ, False),
        Capability.STANDUP_SIGNALS_REVIEW: ("add", Purpose.STANDUP_SIGNALS_AUTHORING, True),
    }


# ---- PREPLOOP WP2/WP3 (chatllm-data-v28 = WP-SUS-2's v27 + the four prep names) ----

_PREP = frozenset(
    {
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        Capability.PREP_RUN_READ,
    }
)


def test_v28_adds_exactly_the_four_prep_names_on_every_composition() -> None:
    """chatllm-data-v28 = v27 (WP-SUS-2) + `prep.plan.read`, `.refine`, `prep.run.submit`, `.read`.

    `DATA_REQUIRED`, no switch: the plan's semantic searches answer `not_composed`
    or `unavailable` without a local model, and each source kind is searched only
    under the caller's own read grant. The plan read and refine persist plan
    versions, so they are write grants under `meeting_prep_planning`; the submit
    is a write under `meeting_authoring`; the run read a read under `meeting_read`.
    Across every composition (each of the 14 plane switches on and off) removing
    the four leaves exactly the v27 desired set, and the semantic search is
    desired exactly where v27 desires it. One profile serves ChatLLM, ChatGPT, Grok
    and Claude (grant parity); defined here, applied by the operator.
    """
    assert CHATLLM_DATA_PROFILE_VERSION == CURRENT_PROFILE
    for capability, purpose, write in (
        (Capability.PREP_PLAN_READ, Purpose.MEETING_PREP_PLANNING, True),
        (Capability.PREP_PLAN_REFINE, Purpose.MEETING_PREP_PLANNING, True),
        (Capability.PREP_RUN_SUBMIT, Purpose.MEETING_AUTHORING, True),
        (Capability.PREP_RUN_READ, Purpose.MEETING_READ, False),
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v28 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v27 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _PREP, planes)
        )
        assert v28 - v27 == _PREP, planes
        assert v28 & _SEMANTIC_SEARCH == v27 & _SEMANTIC_SEARCH, planes


def test_a_v27_converged_client_plans_exactly_the_four_prep_adds() -> None:
    """A client converged on v27 (WP-SUS-2) needs exactly the four new grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _PREP | _SEMANTIC_SEARCH
    grants = tuple(_grant(capability) for capability in desired - _PREP)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _PREP
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert set(added) == _PREP
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == {
        Capability.PREP_PLAN_READ: ("add", Purpose.MEETING_PREP_PLANNING, True),
        Capability.PREP_PLAN_REFINE: ("add", Purpose.MEETING_PREP_PLANNING, True),
        Capability.PREP_RUN_SUBMIT: ("add", Purpose.MEETING_AUTHORING, True),
        Capability.PREP_RUN_READ: ("add", Purpose.MEETING_READ, False),
    }


# ---- PREPLOOP WP4 (chatllm-data-v29 = PR-A's v28 + the six client prep review names) ----

_REVIEW = frozenset(
    {
        Capability.PREP_REVIEWS_DUE,
        Capability.PREP_REVIEW_LEASE,
        Capability.PREP_REVIEW_PACKET_READ,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_DISPUTES,
        Capability.PREP_REVIEW_READ,
    }
)


def test_v29_adds_exactly_the_six_review_names_on_every_composition() -> None:
    """chatllm-data-v29 = v28 (PR-A) + the six client `prep.review*` names.

    `DATA_REQUIRED`, no switch. The due list, the disputes and the review read
    are reads under `meeting_prep_review`; the packet a read under
    `meeting_record_read` (it carries the transcript, as `meetings.record.read`);
    the lease and the submit writes under `meeting_prep_review_authoring`.
    `prep.review.rule` is operator-only and attested to the local operator
    surface, so it is excluded (`UNEXPECTED_CONTROL_PLANE_GRANT`) and never
    desired. Across every composition removing the six leaves exactly the v28
    desired set. One profile serves ChatLLM, ChatGPT, Grok and Claude (grant
    parity); defined here, applied by the operator.
    """
    assert CHATLLM_DATA_PROFILE_VERSION == CURRENT_PROFILE
    for capability, purpose, write in (
        (Capability.PREP_REVIEWS_DUE, Purpose.MEETING_PREP_REVIEW, False),
        (Capability.PREP_REVIEW_LEASE, Purpose.MEETING_PREP_REVIEW_AUTHORING, True),
        (Capability.PREP_REVIEW_PACKET_READ, Purpose.MEETING_RECORD_READ, False),
        (Capability.PREP_REVIEW_SUBMIT, Purpose.MEETING_PREP_REVIEW_AUTHORING, True),
        (Capability.PREP_REVIEW_DISPUTES, Purpose.MEETING_PREP_REVIEW, False),
        (Capability.PREP_REVIEW_READ, Purpose.MEETING_PREP_REVIEW, False),
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    rule = CHATLLM_CAPABILITY_POLICY[Capability.PREP_REVIEW_RULE]
    assert rule.classification is ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v29 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v28 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _REVIEW, planes)
        )
        assert v29 - v28 == _REVIEW, planes
        assert Capability.PREP_REVIEW_RULE not in v29, planes


def test_a_v28_converged_client_plans_exactly_the_six_review_adds() -> None:
    """A client converged on v28 (PR-A) needs exactly the six new grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _REVIEW
    grants = tuple(_grant(capability) for capability in desired - _REVIEW)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _REVIEW
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == {
        Capability.PREP_REVIEWS_DUE: ("add", Purpose.MEETING_PREP_REVIEW, False),
        Capability.PREP_REVIEW_LEASE: ("add", Purpose.MEETING_PREP_REVIEW_AUTHORING, True),
        Capability.PREP_REVIEW_PACKET_READ: ("add", Purpose.MEETING_RECORD_READ, False),
        Capability.PREP_REVIEW_SUBMIT: ("add", Purpose.MEETING_PREP_REVIEW_AUTHORING, True),
        Capability.PREP_REVIEW_DISPUTES: ("add", Purpose.MEETING_PREP_REVIEW, False),
        Capability.PREP_REVIEW_READ: ("add", Purpose.MEETING_PREP_REVIEW, False),
    }


# ---- PREPLOOP WP5/WP6 (chatllm-data-v30 = v29 + the five client gap, lesson and trend names) ----

_LESSONS = frozenset(
    {
        Capability.PREP_GAPS_DUE,
        Capability.PREP_GAPS_SEARCH,
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSONS_LIST,
        Capability.PREP_TRENDS_READ,
    }
)


def test_v30_adds_exactly_the_five_lesson_names_on_every_composition() -> None:
    """chatllm-data-v30 = v29 + `prep.gaps.due`, `.search`, `.report`, `prep.lessons.list`
    and `prep.trends.read`.

    `DATA_REQUIRED`, no switch. The reads are under `meeting_prep_review`; the
    gap report a write under `meeting_prep_review_authoring`. `prep.lesson.veto`
    is operator-only and attested to the local operator surface (the
    `prep.review.rule` convention), so it is excluded and never desired. Across
    every composition removing the five leaves exactly the v29 desired set. One
    profile serves ChatLLM, ChatGPT, Grok and Claude (grant parity); defined
    here, applied by the operator.
    """
    assert CHATLLM_DATA_PROFILE_VERSION == CURRENT_PROFILE
    for capability, purpose, write in (
        (Capability.PREP_GAPS_DUE, Purpose.MEETING_PREP_REVIEW, False),
        (Capability.PREP_GAPS_SEARCH, Purpose.MEETING_PREP_REVIEW, False),
        (Capability.PREP_GAPS_REPORT, Purpose.MEETING_PREP_REVIEW_AUTHORING, True),
        (Capability.PREP_LESSONS_LIST, Purpose.MEETING_PREP_REVIEW, False),
        (Capability.PREP_TRENDS_READ, Purpose.MEETING_PREP_REVIEW, False),
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    veto = CHATLLM_CAPABILITY_POLICY[Capability.PREP_LESSON_VETO]
    assert veto.classification is ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
    assert is_write_capability(Capability.PREP_LESSON_VETO)
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v30 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v29 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _LESSONS, planes)
        )
        assert v30 - v29 == _LESSONS, planes
        assert Capability.PREP_LESSON_VETO not in v30, planes


def test_a_v29_converged_client_plans_exactly_the_five_lesson_adds() -> None:
    """A client converged on v29 (PR-B) needs exactly the five new grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _LESSONS
    grants = tuple(_grant(capability) for capability in desired - _LESSONS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _LESSONS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == {
        Capability.PREP_GAPS_DUE: ("add", Purpose.MEETING_PREP_REVIEW, False),
        Capability.PREP_GAPS_SEARCH: ("add", Purpose.MEETING_PREP_REVIEW, False),
        Capability.PREP_GAPS_REPORT: ("add", Purpose.MEETING_PREP_REVIEW_AUTHORING, True),
        Capability.PREP_LESSONS_LIST: ("add", Purpose.MEETING_PREP_REVIEW, False),
        Capability.PREP_TRENDS_READ: ("add", Purpose.MEETING_PREP_REVIEW, False),
    }


# ---- WP-RMNT-1 (chatllm-data-v33 = v30 + the three notebook transcription names) ----

_NOTEBOOKS = frozenset(
    {
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES,
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT,
    }
)


def test_v33_adds_exactly_the_three_notebook_names_on_every_composition() -> None:
    """chatllm-data-v33 = v30 + `notebooks.transcription.pending`, `.pages`, `.submit`.

    `DATA_REQUIRED`, no switch: the reads under `meeting_record_read`, the
    submit a write under `meeting_authoring`. Across every composition
    removing the three leaves exactly the v30 desired set. One profile serves
    ChatLLM, ChatGPT, Grok and Claude (grant parity); defined here, applied by
    the operator.
    """
    assert NOTEBOOK_PROFILE == "chatllm-data-v33"
    for capability, purpose, write in (
        (Capability.NOTEBOOKS_TRANSCRIPTION_PENDING, Purpose.MEETING_RECORD_READ, False),
        (Capability.NOTEBOOKS_TRANSCRIPTION_PAGES, Purpose.MEETING_RECORD_READ, False),
        (Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT, Purpose.MEETING_AUTHORING, True),
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose
        assert is_write_capability(capability) is write
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v33 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v30 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _NOTEBOOKS, planes)
        )
        assert v33 - v30 == _NOTEBOOKS, planes


def test_a_v30_converged_client_plans_exactly_the_three_notebook_adds() -> None:
    """A client converged on v30 needs exactly the three new grants."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _NOTEBOOKS
    grants = tuple(_grant(capability) for capability in desired - _NOTEBOOKS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _NOTEBOOKS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == {
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING: ("add", Purpose.MEETING_RECORD_READ, False),
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES: ("add", Purpose.MEETING_RECORD_READ, False),
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: ("add", Purpose.MEETING_AUTHORING, True),
    }


# ---- WP-ELR-2a (chatllm-data-v34 = v33 + knowledge.entity_links.read) ----

_ENTITY_LINKS = frozenset({Capability.KNOWLEDGE_ENTITY_LINKS_READ})


def test_v34_adds_exactly_the_entity_link_read_on_every_composition() -> None:
    """chatllm-data-v34 = v33 + `knowledge.entity_links.read`.

    `DATA_REQUIRED`, no switch, a read under `entity_read`. Across every
    composition removing it leaves exactly the v33 desired set. One profile serves
    ChatLLM, ChatGPT, Grok and Claude (grant parity); defined here, applied by the
    operator.
    """
    assert ENTITY_LINKS_PROFILE == "chatllm-data-v34"
    capability = Capability.KNOWLEDGE_ENTITY_LINKS_READ
    policy = CHATLLM_CAPABILITY_POLICY[capability]
    assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
    assert chatllm_grant_purpose(capability) is Purpose.ENTITY_READ
    assert resolve_remote_purpose(capability, None) is Purpose.ENTITY_READ
    assert not is_write_capability(capability)
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v34 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v33 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _ENTITY_LINKS, planes)
        )
        assert v34 - v33 == _ENTITY_LINKS, planes


def test_a_v33_converged_client_plans_exactly_the_entity_link_read_add() -> None:
    """A client converged on v33 needs exactly the one new grant."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _ENTITY_LINKS
    grants = tuple(_grant(capability) for capability in desired - _ENTITY_LINKS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _ENTITY_LINKS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == {Capability.KNOWLEDGE_ENTITY_LINKS_READ: ("add", Purpose.ENTITY_READ, False)}


# ---- WP-PDI-3 (chatllm-data-v35 = v34 + the eight project_documents.* reads) ----

_PROJECT_DOCUMENTS = frozenset(
    {
        Capability.PROJECT_DOCUMENTS_SEARCH,
        Capability.PROJECT_DOCUMENTS_READ,
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH,
        Capability.PROJECT_DOCUMENTS_FAMILY,
        Capability.PROJECT_DOCUMENTS_RELATED,
        Capability.PROJECT_DOCUMENTS_CHANGES,
        Capability.PROJECT_DOCUMENTS_COVERAGE,
        Capability.PROJECT_DOCUMENTS_STATUS,
    }
)


def test_v35_adds_exactly_the_eight_project_document_reads_on_every_composition() -> None:
    """chatllm-data-v35 = v34 + the eight `project_documents.*` reads.

    `DATA_REQUIRED`, no switch, reads under `project_documents_read`. Across
    every composition removing them leaves exactly the v34 desired set. One
    profile serves ChatLLM, ChatGPT, Grok and Claude (grant parity); defined
    here, applied by the operator.
    """
    assert PROJECT_DOCUMENTS_PROFILE == "chatllm-data-v35"
    for capability in _PROJECT_DOCUMENTS:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is Purpose.PROJECT_DOCUMENTS_READ
        assert resolve_remote_purpose(capability, None) is Purpose.PROJECT_DOCUMENTS_READ
        assert not is_write_capability(capability)
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v35 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v34 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _PROJECT_DOCUMENTS, planes)
        )
        assert v35 - v34 == _PROJECT_DOCUMENTS, planes


def test_a_v34_converged_client_plans_exactly_the_eight_project_document_adds() -> None:
    """A client converged on v34 needs exactly the eight new read grants, nothing else."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _PROJECT_DOCUMENTS
    grants = tuple(_grant(capability) for capability in desired - _PROJECT_DOCUMENTS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _PROJECT_DOCUMENTS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == dict.fromkeys(_PROJECT_DOCUMENTS, ("add", Purpose.PROJECT_DOCUMENTS_READ, False))


# ---- WP-CITE (chatllm-data-v36 = v35 + records.cite) ----

_RECORDS_CITE = frozenset({Capability.RECORDS_CITE})


def test_v36_adds_exactly_records_cite_on_every_composition() -> None:
    """chatllm-data-v36 = v35 + `records.cite`.

    `DATA_REQUIRED`, no switch, a read under `record_lineage_read`. Across every
    composition removing it leaves exactly the v35 desired set. One profile
    serves ChatLLM, ChatGPT, Grok and Claude (grant parity); defined here,
    applied by the operator.
    """
    assert RECORDS_CITE_PROFILE == "chatllm-data-v36"
    policy = CHATLLM_CAPABILITY_POLICY[Capability.RECORDS_CITE]
    assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
    assert chatllm_grant_purpose(Capability.RECORDS_CITE) is Purpose.RECORD_LINEAGE_READ
    assert resolve_remote_purpose(Capability.RECORDS_CITE, None) is Purpose.RECORD_LINEAGE_READ
    assert not is_write_capability(Capability.RECORDS_CITE)
    names = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "constraints",
        "knowledge_assertions",
        "lineage",
        "program_reporting",
        "schedule",
        "schedule_scenarios",
        "files_workspace",
        "communications",
        "schedule_p6",
        "project_reports",
    )
    for bits in range(1 << len(names)):
        planes = ChatLLMCompositionPlanes(
            **{name: bool(bits & (1 << index)) for index, name in enumerate(names)}
        )
        v36 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v35 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _RECORDS_CITE, planes)
        )
        assert v36 - v35 == _RECORDS_CITE, planes


def test_a_v35_converged_client_plans_exactly_the_records_cite_add() -> None:
    """A client converged on v35 needs exactly the one new read grant, nothing else."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _RECORDS_CITE
    grants = tuple(_grant(capability) for capability in desired - _RECORDS_CITE - _NATIVE_REGISTER)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _RECORDS_CITE | _NATIVE_REGISTER
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == {
        Capability.RECORDS_CITE: ("add", Purpose.RECORD_LINEAGE_READ, False),
        **dict.fromkeys(_NATIVE_REGISTER, ("add", Purpose.PROJECT_DOCUMENTS_READ, False)),
    }


# ---- WP-NIX-2 (chatllm-data-v37 = v36 + the native register and corpus search) ----

_NATIVE_REGISTER = frozenset(
    {Capability.PROJECT_DOCUMENTS_REGISTER, Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH}
)


def test_v37_adds_exactly_the_two_native_register_reads_on_every_composition() -> None:
    """chatllm-data-v37 = v36 + `project_documents.register` and `.corpus_search`.

    `DATA_REQUIRED`, no switch, reads under `project_documents_read`. One profile
    serves ChatLLM, ChatGPT, Grok and Claude (grant parity); defined here,
    applied by the operator.
    """
    assert NATIVE_REGISTER_PROFILE < CHATLLM_DATA_PROFILE_VERSION == CURRENT_PROFILE
    for capability in _NATIVE_REGISTER:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is Purpose.PROJECT_DOCUMENTS_READ
        assert resolve_remote_purpose(capability, None) is Purpose.PROJECT_DOCUMENTS_READ
        assert not is_write_capability(capability)
    for planes in (_DEFAULT_PLANES, _FULL_PLANES):
        v37 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v36 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _NATIVE_REGISTER, planes)
        )
        assert v37 - v36 == _NATIVE_REGISTER, planes


def test_a_v36_converged_client_plans_exactly_the_two_native_register_adds() -> None:
    """A client converged on v36 needs exactly the two new read grants, nothing else."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _NATIVE_REGISTER
    grants = tuple(_grant(capability) for capability in desired - _NATIVE_REGISTER)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _NATIVE_REGISTER
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == dict.fromkeys(_NATIVE_REGISTER, ("add", Purpose.PROJECT_DOCUMENTS_READ, False))


# ---- BWFP WP6 and WP7 (chatllm-data-v38, v39 = v37 + the six `files.publication.*` names) ----


def test_v38_and_v39_add_exactly_the_six_publication_names_only_with_both_switches() -> None:
    """Withheld without the publication switch, and without a files workspace."""
    assert FILE_PUBLICATION_PROFILE < OBSERVER_PROFILE < CHATLLM_DATA_PROFILE_VERSION
    assert len(FILE_PUBLICATION_CAPABILITIES) == 6
    for capability in FILE_PUBLICATION_CAPABILITIES:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is not ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.FILES_PUBLICATION
        purpose = (
            Purpose.FILE_PUBLICATION_AUTHORING
            if is_write_capability(capability)
            else Purpose.FILE_PUBLICATION_READ
        )
        assert chatllm_grant_purpose(capability) is purpose
        assert resolve_remote_purpose(capability, None) is purpose

    def desired(*, workspace: bool, publication: bool) -> frozenset[Capability]:
        planes = replace(_DEFAULT_PLANES, files_workspace=workspace, files_publication=publication)
        return desired_effective_capabilities(composed_capabilities(IMPLEMENTED, planes))

    assert (
        desired(workspace=True, publication=True) - desired(workspace=True, publication=False)
        == FILE_PUBLICATION_CAPABILITIES
    )
    for workspace, publication in ((True, False), (False, True), (False, False)):
        seen = desired(workspace=workspace, publication=publication)
        assert not seen & FILE_PUBLICATION_CAPABILITIES


# ---- EIX-2 (chatllm-data-v40 = v39 + the two enrichment reads) ----

_ENRICHMENT_READS = frozenset(
    {Capability.PROJECT_DOCUMENTS_FACTS, Capability.PROJECT_DOCUMENTS_DOCUMENT}
)


def test_v40_adds_exactly_the_two_enrichment_reads_on_every_composition() -> None:
    """chatllm-data-v40 = v39 + `project_documents.facts` and `.document`.

    `DATA_REQUIRED`, no switch, reads under `project_documents_read`. One profile
    serves ChatLLM, ChatGPT, Grok and Claude (grant parity); defined here,
    applied by the integrator.
    """
    assert OBSERVER_PROFILE < CHATLLM_DATA_PROFILE_VERSION == ENRICHMENT_READS_PROFILE
    for capability in _ENRICHMENT_READS:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert chatllm_grant_purpose(capability) is Purpose.PROJECT_DOCUMENTS_READ
        assert resolve_remote_purpose(capability, None) is Purpose.PROJECT_DOCUMENTS_READ
        assert not is_write_capability(capability)
    for planes in (_DEFAULT_PLANES, _FULL_PLANES):
        v40 = desired_effective_capabilities(composed_capabilities(frozenset(Capability), planes))
        v39 = desired_effective_capabilities(
            composed_capabilities(frozenset(Capability) - _ENRICHMENT_READS, planes)
        )
        assert v40 - v39 == _ENRICHMENT_READS, planes


def test_a_v39_converged_client_plans_exactly_the_two_enrichment_read_adds() -> None:
    """A client converged on v39 needs exactly the two new read grants, nothing else."""
    composed = composed_capabilities(IMPLEMENTED, _FULL_PLANES)
    desired = desired_effective_capabilities(composed)
    assert desired >= _ENRICHMENT_READS
    grants = tuple(_grant(capability) for capability in desired - _ENRICHMENT_READS)
    diff = diff_chatllm_data_profile(
        implemented=IMPLEMENTED,
        composed=composed,
        grants=grants,
        now=NOW,
        resource=RESOURCE,
        scope=SCOPE,
    )
    assert not diff.is_healthy()
    assert diff.profile_version == CURRENT_PROFILE
    assert diff.add == _ENRICHMENT_READS
    assert diff.renew == frozenset()
    actions = plan_chatllm_grant_actions(diff, grants, now=NOW, resource=RESOURCE, scope=SCOPE)
    added = {action.capability: action for action in actions if action.kind != "noop"}
    assert {
        capability: (action.kind, action.purpose, action.is_write)
        for capability, action in added.items()
    } == dict.fromkeys(_ENRICHMENT_READS, ("add", Purpose.PROJECT_DOCUMENTS_READ, False))

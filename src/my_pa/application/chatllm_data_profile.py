"""Derive the ChatLLM full-data profile and compare it to durable grants.

This module does not mutate grants, OAuth clients, or runtime composition.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID

from my_pa.domain.identity.chatllm_capability_policy import (
    CHATLLM_CAPABILITY_POLICY,
    CHATLLM_DATA_PROFILE_VERSION,
    ChatLLMCapabilityClass,
    ChatLLMCompositionPrerequisite,
    is_chatllm_data_management,
)
from my_pa.domain.identity.operation import (
    Capability,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.program.vocabulary import PROGRAM_READ_CAPABILITIES

#: Must stay aligned with `CANONICAL_REMOTE_PURPOSES` in the remote adapter.
#: Duplicated here so application code does not import an outer layer.
_CHATLLM_MULTI_PURPOSE_STAMP: Final[Mapping[Capability, Purpose]] = MappingProxyType(
    {
        Capability.CAPABILITIES_GET: Purpose.STATUS_OBSERVATION,
        Capability.SOURCES_FETCH: Purpose.SOURCE_INSPECTION,
    }
)

#: KLP Step 8: the exact-client exception set. Both names stay
#: `CONTROL_PLANE_EXCLUDED` in `CHATLLM_CAPABILITY_POLICY` -- every ordinary
#: client is unchanged -- but a client bound as Knowledge Manager (the
#: `MY_PA_KNOWLEDGE_MANAGER_OAUTH_CLIENT_IDS` allowlist, `knowledge-manager-v1`)
#: is planned and diffed as holding them, under their one permitted purpose
#: (`knowledge_assertion_observation`, write). Must equal
#: `KNOWLEDGE_DISCOVERY_ONLY_CAPABILITIES` in the bootstrap overlay; restated
#: here so application code does not import an outer layer (a contract test pins
#: the equality). No other control-plane name is ever a manager exception.
KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS: Final[frozenset[Capability]] = frozenset(
    {Capability.KNOWLEDGE_ASSERTIONS_SUBMIT, Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT}
)

#: Record lineage S4: the 2 Program reads (`PROGRAM_READ_CAPABILITIES` in the
#: Program vocabulary), which need the entity plane besides both switches.
_PROGRAM_READ_NAMES: Final[frozenset[Capability]] = frozenset(
    capability for capability in Capability if capability.value in PROGRAM_READ_CAPABILITIES
)

FAILING_OUTCOMES: Final = frozenset(
    {
        "IMPLEMENTED_COMPOSED_GRANT_MISSING",
        "IMPLEMENTED_COMPOSED_GRANT_EXPIRED",
        "IMPLEMENTED_COMPOSED_GRANT_REVOKED",
        "IMPLEMENTED_COMPOSED_GRANT_MISMATCHED",
        "IMPLEMENTED_COMPOSED_GRANT_FINITE_EXPIRY",
        "UNEXPECTED_CONTROL_PLANE_GRANT",
    }
)


class ChatLLMProfileOutcome(StrEnum):
    POLICY_REQUIRED_NOT_IMPLEMENTED = "POLICY_REQUIRED_NOT_IMPLEMENTED"
    IMPLEMENTED_COMPOSED_GRANTED = "IMPLEMENTED_COMPOSED_GRANTED"
    IMPLEMENTED_COMPOSED_GRANT_MISSING = "IMPLEMENTED_COMPOSED_GRANT_MISSING"
    IMPLEMENTED_COMPOSED_GRANT_EXPIRED = "IMPLEMENTED_COMPOSED_GRANT_EXPIRED"
    IMPLEMENTED_COMPOSED_GRANT_REVOKED = "IMPLEMENTED_COMPOSED_GRANT_REVOKED"
    IMPLEMENTED_COMPOSED_GRANT_MISMATCHED = "IMPLEMENTED_COMPOSED_GRANT_MISMATCHED"
    IMPLEMENTED_COMPOSED_GRANT_FINITE_EXPIRY = "IMPLEMENTED_COMPOSED_GRANT_FINITE_EXPIRY"
    UNEXPECTED_CONTROL_PLANE_GRANT = "UNEXPECTED_CONTROL_PLANE_GRANT"
    EXCLUDED = "EXCLUDED"


@dataclass(frozen=True, slots=True)
class ChatLLMCompositionPlanes:
    managed_documents: bool
    relationship_intelligence: bool
    relationship_intelligence_writes: bool
    relationship_memory: bool
    constraints: bool
    #: KLP-WP-03: `MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED` (which requires the
    #: Relationship Intelligence plane). Default off, as the switch is.
    knowledge_assertions: bool = False
    #: Record lineage P1 (chatllm-data-v10): `MY_PA_LINEAGE_ENABLED`. Default
    #: off, as the switch is.
    lineage: bool = False
    #: Record lineage P1 (chatllm-data-v10): `MY_PA_PROGRAM_REPORTING_ENABLED`
    #: (which requires the lineage switch). Default off, as the switch is.
    program_reporting: bool = False
    #: CPM Workbench S5b-2 (chatllm-data-v11): `MY_PA_SCHEDULE_ENABLED`. Default
    #: off, as the switch is; needs no other plane.
    schedule: bool = False
    #: Schedule Scenarios S6-3 (chatllm-data-v13): `MY_PA_SCHEDULE_SCENARIOS_ENABLED`,
    #: which stacks on the Schedule switch. Default off, as the switch is.
    schedule_scenarios: bool = False
    #: Files workspace (chatllm-data-v14): `MY_PA_FILES_WORKSPACE_ROOT` is set, so
    #: the store is composed. Default off, as an unset root is; needs no other plane.
    files_workspace: bool = False
    #: BWFP WP6 (chatllm-data-v38): `MY_PA_FILES_PUBLICATION_ENABLED`, which stacks
    #: on the files workspace. Default off, as the switch is.
    files_publication: bool = False
    #: Communications intelligence WP4-S5 (chatllm-data-v17):
    #: `MY_PA_COMMUNICATIONS_ENABLED`. Default off, as the switch is; needs no
    #: other plane. Meeting context WP5-S5 (chatllm-data-v21) composes
    #: `meetings.context.read` on it too.
    communications: bool = False
    #: P6 XER import S7-4a (chatllm-data-v19): `MY_PA_SCHEDULE_P6_ENABLED`, which
    #: stacks on the Schedule switch. Default off, as the switch is.
    schedule_p6: bool = False
    #: Project-report reads WP4P-S4 (chatllm-data-v20):
    #: `MY_PA_PROJECT_REPORTS_ENABLED`. Default off, as the switch is; needs no
    #: other plane.
    project_reports: bool = False


@dataclass(frozen=True, slots=True)
class ChatLLMGrantRecord:
    capability: Capability
    purpose: Purpose | None
    is_write: bool
    resource: str
    scope: str
    expires_at: datetime | None
    revoked_at: datetime | None
    grant_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class ChatLLMGrantAction:
    kind: Literal["add", "renew", "noop"]
    capability: Capability
    purpose: Purpose
    is_write: bool
    grant_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class ChatLLMProfileDiff:
    profile_version: str
    desired_effective: frozenset[Capability]
    policy_required_not_implemented: frozenset[Capability]
    outcomes: Mapping[Capability, ChatLLMProfileOutcome]
    unexpected_control_plane: frozenset[Capability]
    add: frozenset[Capability]
    renew: frozenset[Capability]
    #: KLP Step 8: whether this diff was computed for a bound Knowledge Manager.
    knowledge_manager: bool = False

    def knowledge_role(self) -> str:
        """`manager` or `ordinary`: the profile semantics this diff applied."""
        return "manager" if self.knowledge_manager else "ordinary"

    def is_healthy(self) -> bool:
        return not any(outcome.value in FAILING_OUTCOMES for outcome in self.outcomes.values())


def chatllm_grant_purpose(capability: Capability) -> Purpose:
    """Purpose stamped on a dedicated ChatLLM data-management grant."""
    permitted = permitted_purposes(capability)
    if len(permitted) == 1:
        return next(iter(permitted))
    canonical = _CHATLLM_MULTI_PURPOSE_STAMP.get(capability)
    if canonical is not None and canonical in permitted:
        return canonical
    raise RuntimeError(f"no canonical ChatLLM purpose for {capability.value}")


def composed_capabilities(
    implemented: frozenset[Capability],
    planes: ChatLLMCompositionPlanes,
) -> frozenset[Capability]:
    """Approximate ApplicationService.available_capabilities from plane flags.

    KLP Step 8: the manager exception names carry the policy prerequisite `NONE`
    (they are control-plane excluded), but the service composes them only with
    the Knowledge plane on, so they are composed here only when the
    `KNOWLEDGE_ASSERTIONS` prerequisite holds. Neither is data management, so an
    ordinary client's desired set is unchanged by this.
    """
    composed = set(implemented)
    for capability, policy in CHATLLM_CAPABILITY_POLICY.items():
        if capability not in composed:
            continue
        prerequisite = (
            ChatLLMCompositionPrerequisite.KNOWLEDGE_ASSERTIONS
            if capability in KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS
            else policy.composition_prerequisite
        )
        if not _prerequisite_holds(prerequisite, capability, planes):
            composed.discard(capability)
    return frozenset(composed)


def _prerequisite_holds(
    prerequisite: ChatLLMCompositionPrerequisite,
    capability: Capability,
    planes: ChatLLMCompositionPlanes,
) -> bool:
    """Whether `planes` compose a capability with `prerequisite`.

    Exhaustive: a prerequisite this function does not know raises rather than
    defaulting to composed (KLP-AC-105), so a new plane cannot silently publish.
    """
    if prerequisite in (ChatLLMCompositionPrerequisite.ALWAYS, ChatLLMCompositionPrerequisite.NONE):
        return True
    if prerequisite is ChatLLMCompositionPrerequisite.MANAGED_DOCUMENTS:
        return planes.managed_documents
    if prerequisite is ChatLLMCompositionPrerequisite.RELATIONSHIP_INTELLIGENCE:
        return planes.relationship_intelligence and (
            not is_write_capability(capability) or planes.relationship_intelligence_writes
        )
    if prerequisite is ChatLLMCompositionPrerequisite.RELATIONSHIP_MEMORY:
        return planes.relationship_intelligence and planes.relationship_memory
    if prerequisite is ChatLLMCompositionPrerequisite.CONSTRAINTS:
        return planes.constraints
    if prerequisite is ChatLLMCompositionPrerequisite.KNOWLEDGE_ASSERTIONS:
        # The plane requires Relationship Intelligence (`Settings._check`); the
        # conjunction is restated so a hand-built plane set cannot compose it alone.
        return planes.knowledge_assertions and planes.relationship_intelligence
    if prerequisite is ChatLLMCompositionPrerequisite.LINEAGE:
        return planes.lineage
    if prerequisite is ChatLLMCompositionPrerequisite.PROGRAM_REPORTING:
        # The service's own conditions (`ApplicationService.available_capabilities`):
        # both switches; the 2 Program reads also need the entity plane (their
        # subjects are Entities) and `programs.overview` the Constraint plane.
        # The Program read factory exists in every composition the planner
        # models (it is absent only in a restricted-profile composition).
        if not (planes.lineage and planes.program_reporting):
            return False
        if capability in _PROGRAM_READ_NAMES and not planes.relationship_intelligence:
            return False
        return not (capability is Capability.PROGRAMS_OVERVIEW and not planes.constraints)
    if prerequisite is ChatLLMCompositionPrerequisite.SCHEDULE:
        # The service's own condition: the switch (and the Schedule factory,
        # which exists in every composition the planner models -- it is absent
        # only in a restricted-profile composition).
        return planes.schedule
    if prerequisite is ChatLLMCompositionPrerequisite.SCHEDULE_SCENARIOS:
        # The service's own condition: the plane is effective only with both
        # switches (`ApplicationService._scenario_plane`).
        return planes.schedule and planes.schedule_scenarios
    if prerequisite is ChatLLMCompositionPrerequisite.FILES_WORKSPACE:
        # The service's own condition: a composed store (files contract section 9).
        return planes.files_workspace
    if prerequisite is ChatLLMCompositionPrerequisite.FILES_PUBLICATION:
        # The service's own condition: the switch, on top of a composed store.
        return planes.files_workspace and planes.files_publication
    if prerequisite is ChatLLMCompositionPrerequisite.COMMUNICATIONS:
        # The service's own condition: the read switch (communications contract
        # section 16; `ApplicationService.available_capabilities`).
        return planes.communications
    if prerequisite is ChatLLMCompositionPrerequisite.SCHEDULE_P6:
        # The service's own condition: the P6 switch on top of the Schedule
        # plane (`ApplicationService._schedule_p6_is_composed`).
        return planes.schedule and planes.schedule_p6
    if prerequisite is ChatLLMCompositionPrerequisite.PROJECT_REPORTS:
        # The service's own condition: the read switch (WP4P-W1 design section
        # 2.9; `ApplicationService.available_capabilities`).
        return planes.project_reports
    raise RuntimeError(f"unknown ChatLLM composition prerequisite: {prerequisite!r}")


def desired_effective_capabilities(
    composed: frozenset[Capability], *, knowledge_manager: bool = False
) -> frozenset[Capability]:
    """The data-management names `composed` holds, plus manager exceptions.

    The composed `KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS` join only for a bound
    Knowledge Manager (KLP Step 8). Omitting `knowledge_manager` fails closed to
    the ordinary profile.
    """
    desired = frozenset(
        capability for capability in composed if is_chatllm_data_management(capability)
    )
    if knowledge_manager:
        desired |= KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS & composed
    return desired


def _is_desired_name(capability: Capability, *, knowledge_manager: bool) -> bool:
    """Whether the profile may plan `capability` at all (before composition)."""
    if is_chatllm_data_management(capability):
        return True
    return knowledge_manager and capability in KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS


def _is_active(record: ChatLLMGrantRecord, now: datetime) -> bool:
    if record.revoked_at is not None:
        return False
    return record.expires_at is None or record.expires_at > now


def _matching_records(
    records: Iterable[ChatLLMGrantRecord],
    capability: Capability,
    *,
    resource: str,
    scope: str,
) -> tuple[ChatLLMGrantRecord, ...]:
    return tuple(
        record
        for record in records
        if record.capability is capability and record.resource == resource and record.scope == scope
    )


def diff_chatllm_data_profile(
    *,
    implemented: frozenset[Capability],
    composed: frozenset[Capability],
    grants: Iterable[ChatLLMGrantRecord],
    now: datetime,
    resource: str,
    scope: str,
    knowledge_manager: bool = False,
) -> ChatLLMProfileDiff:
    """Compare durable grants with the desired profile.

    `knowledge_manager=True` (KLP Step 8) only for a client bound as Knowledge
    Manager: the composed exception names are then desired, so their grants are
    `IMPLEMENTED_COMPOSED_GRANTED` (or missing -> `add`). Every other
    control-plane name stays `UNEXPECTED_CONTROL_PLANE_GRANT` for a manager too.
    """
    grant_records = tuple(grants)
    desired = desired_effective_capabilities(composed, knowledge_manager=knowledge_manager)
    outcomes: dict[Capability, ChatLLMProfileOutcome] = {}
    unexpected: set[Capability] = set()
    not_implemented: set[Capability] = set()
    add: set[Capability] = set()
    renew: set[Capability] = set()

    for capability, policy in CHATLLM_CAPABILITY_POLICY.items():
        records = _matching_records(grant_records, capability, resource=resource, scope=scope)
        active = tuple(record for record in records if _is_active(record, now))
        data = is_chatllm_data_management(capability)
        manager_exception = knowledge_manager and capability in KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS
        if (
            policy.classification is ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
            and active
            and not (manager_exception and capability in desired)
        ):
            outcomes[capability] = ChatLLMProfileOutcome.UNEXPECTED_CONTROL_PLANE_GRANT
            unexpected.add(capability)
            continue
        if data and capability not in implemented:
            outcomes[capability] = ChatLLMProfileOutcome.POLICY_REQUIRED_NOT_IMPLEMENTED
            not_implemented.add(capability)
            continue
        if capability not in desired:
            outcomes[capability] = ChatLLMProfileOutcome.EXCLUDED
            continue
        expected_purpose = chatllm_grant_purpose(capability)
        expected_write = is_write_capability(capability)
        if active:
            matching_active = [
                record
                for record in active
                if record.purpose is expected_purpose and record.is_write is expected_write
            ]
            if matching_active:
                durable = [record for record in matching_active if record.expires_at is None]
                if durable:
                    outcomes[capability] = ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANTED
                else:
                    outcomes[capability] = (
                        ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_FINITE_EXPIRY
                    )
                    renew.add(capability)
            else:
                outcomes[capability] = ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISMATCHED
            continue
        expired = tuple(
            record
            for record in records
            if record.revoked_at is None
            and record.expires_at is not None
            and record.expires_at <= now
        )
        if expired:
            outcomes[capability] = ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_EXPIRED
            renew.add(capability)
            continue
        revoked = tuple(record for record in records if record.revoked_at is not None)
        if revoked:
            outcomes[capability] = ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_REVOKED
            add.add(capability)
            continue
        outcomes[capability] = ChatLLMProfileOutcome.IMPLEMENTED_COMPOSED_GRANT_MISSING
        add.add(capability)

    return ChatLLMProfileDiff(
        profile_version=CHATLLM_DATA_PROFILE_VERSION,
        desired_effective=desired,
        policy_required_not_implemented=frozenset(not_implemented),
        outcomes=outcomes,
        unexpected_control_plane=frozenset(unexpected),
        add=frozenset(add),
        renew=frozenset(renew),
        knowledge_manager=knowledge_manager,
    )


def plan_chatllm_grant_actions(
    diff: ChatLLMProfileDiff,
    grants: Iterable[ChatLLMGrantRecord],
    *,
    now: datetime,
    resource: str,
    scope: str,
    knowledge_manager: bool = False,
) -> tuple[ChatLLMGrantAction, ...]:
    """Deterministic add/renew set.

    Never includes a control-plane name, except -- with `knowledge_manager=True`
    for a bound Knowledge Manager -- the two `KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS`
    when the diff desires them. Omitting the flag fails closed to ordinary.
    """
    grant_records = tuple(grants)
    actions: list[ChatLLMGrantAction] = []
    for capability in sorted(diff.desired_effective, key=lambda item: item.value):
        if not _is_desired_name(capability, knowledge_manager=knowledge_manager):
            continue
        purpose = chatllm_grant_purpose(capability)
        is_write = is_write_capability(capability)
        records = _matching_records(grant_records, capability, resource=resource, scope=scope)
        active = tuple(record for record in records if _is_active(record, now))
        matching_active = [
            record for record in active if record.purpose is purpose and record.is_write is is_write
        ]
        if matching_active:
            durable = [record for record in matching_active if record.expires_at is None]
            if durable:
                actions.append(
                    ChatLLMGrantAction("noop", capability, purpose, is_write, durable[0].grant_id)
                )
            else:
                finite = matching_active
                actions.append(
                    ChatLLMGrantAction("renew", capability, purpose, is_write, finite[0].grant_id)
                )
            continue
        expired = tuple(
            record
            for record in records
            if record.revoked_at is None
            and record.expires_at is not None
            and record.expires_at <= now
            and record.purpose is purpose
        )
        if expired:
            actions.append(
                ChatLLMGrantAction("renew", capability, purpose, is_write, expired[0].grant_id)
            )
            continue
        actions.append(ChatLLMGrantAction("add", capability, purpose, is_write, None))
    return tuple(actions)


def profile_diff_as_json(diff: ChatLLMProfileDiff) -> dict[str, object]:
    failing = sorted(
        capability.value
        for capability, outcome in diff.outcomes.items()
        if outcome.value in FAILING_OUTCOMES
    )
    return {
        "profile_version": diff.profile_version,
        "knowledge_role": diff.knowledge_role(),
        "healthy": diff.is_healthy(),
        "desired_effective_count": len(diff.desired_effective),
        "desired_effective": sorted(item.value for item in diff.desired_effective),
        "policy_required_not_implemented": sorted(
            item.value for item in diff.policy_required_not_implemented
        ),
        "unexpected_control_plane": sorted(item.value for item in diff.unexpected_control_plane),
        "add": sorted(item.value for item in diff.add),
        "renew": sorted(item.value for item in diff.renew),
        "failing": failing,
        "outcomes": {
            capability.value: outcome.value
            for capability, outcome in sorted(diff.outcomes.items(), key=lambda item: item[0].value)
        },
    }

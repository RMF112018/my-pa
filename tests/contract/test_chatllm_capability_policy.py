"""ChatLLM capability policy is exhaustive and fail-closed."""

from tests import pins

from my_pa.application.service import _HANDLERS
from my_pa.domain.identity.chatllm_capability_policy import (
    CHATLLM_CAPABILITY_POLICY,
    ChatLLMCapabilityClass,
    ChatLLMCompositionPrerequisite,
    is_chatllm_data_management,
)
from my_pa.domain.identity.operation import (
    Capability,
    is_destructive_capability,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.purpose import Purpose

_RUN01 = frozenset(
    {
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
        Capability.PROJECT_CONTROLS_CONFIGURE,
        Capability.PROJECT_CONTROLS_STATUS,
    }
)
#: PC-CM-RUN01-WP05, extended by PC-CM-RUN01-WP06 and completed by
#: PC-CM-RUN01-WP07. All six now have handlers. Kept as its own set rather than
#: collapsed into `_RUN01`, because the set's other claim — that all six are
#: `DATA_CONDITIONAL` — is unchanged and is what `_RUN01` is for, and because a
#: future package declaring a name ahead of wiring it needs the distinction back.
_RUN01_WIRED = frozenset(
    {
        Capability.PROJECT_CONTROLS_CONFIGURE,
        Capability.PROJECT_CONTROLS_STATUS,
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
    }
)
_ODR = frozenset(
    {
        Capability.GSQS_START,
        Capability.GSQS_STATUS,
    }
)
_REPORT_WRITES = frozenset(
    {
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_RECORD_RUN_STATE,
    }
)
#: Meeting Records WP-MTG-05. All six are `DATA_REQUIRED` on the core plane
#: (no feature flag), which is why the profile identity moved to
#: `chatllm-data-v3`: the new catalog must not be applied under v2.
_MEETING_READS = frozenset(
    {
        Capability.MEETINGS_READ,
        Capability.MEETINGS_LIST,
        Capability.MEETINGS_SEARCH,
        # WP3b-S4 (chatllm-data-v16): classified as the Meeting reads are.
        Capability.MEETINGS_PROVIDER_REVIEW,
    }
)
#: PREPLOOP WP1 (chatllm-data-v25): the Meeting record, classified as the Meeting
#: reads and writes are, with their own purposes.
_MEETING_RECORD = frozenset(
    {Capability.MEETINGS_TRANSCRIPT_ATTACH, Capability.MEETINGS_RECORD_READ}
)
_MEETING_WRITES = frozenset(
    {
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
        # WP2-W3 (chatllm-data-v15, a proposal): classified as `meetings.update`.
        Capability.MEETINGS_PROVIDER_BIND,
        # WP3b-S4 (chatllm-data-v16): classified as `meetings.provider.bind`.
        Capability.MEETINGS_PROVIDER_RECONCILE,
    }
)
_MEETINGS = _MEETING_READS | _MEETING_WRITES | _MEETING_RECORD


def test_policy_covers_every_public_capability_exactly_once() -> None:
    assert set(CHATLLM_CAPABILITY_POLICY) == set(Capability)
    # Schedule Scenarios S6-3 package I10-A: the 26 plane names, held at v12.
    # Files workspace WP5 (chatllm-data-v14): the 17 `files.*` names.
    # Communications intelligence WP2-W3 (chatllm-data-v15): `meetings.provider.bind`.
    # The size is `tests/pins.json`'s (`test_pins_are_current`).


def test_classification_counts_match_the_approved_plan() -> None:
    """Each class count is the reviewed snapshot's (`tests/pins.json` `chatllm.classes`).

    The history below is how each figure moved; a new move is reviewed in the
    `pins.json` diff that `python -m tests.pins regen` writes.
    """
    counts = dict.fromkeys(ChatLLMCapabilityClass, 0)
    for policy in CHATLLM_CAPABILITY_POLICY.values():
        counts[policy.classification] += 1
    # chatllm-data-v9: `reports.types.create` and `reports.types.list`, 72 -> 74.
    # Reports Modernization (chatllm-data-v12): `reports.publish`, the 5
    # management names (`reports.update`, `.history`, `.archive`, `.delete`,
    # `.restore`) and the 5 `reports.transfer.*` names, 74 -> 85.
    # Communications intelligence WP2-W3 (chatllm-data-v15): `meetings.provider.bind`,
    # 85 -> 86. PREPLOOP WP1 (chatllm-data-v25): `meetings.transcript.attach` and
    # `meetings.record.read`, 88 -> 90. WP-LMR-2 (chatllm-data-v26):
    # `knowledge.semantic_search`, 90 -> 91.
    assert (
        counts[ChatLLMCapabilityClass.DATA_REQUIRED]
        == pins.CHATLLM_CLASS_COUNTS[ChatLLMCapabilityClass.DATA_REQUIRED.value]
    )
    # KLP-WP-03 (chatllm-data-v6): the six Knowledge Assertion names, 90 -> 96.
    # KLP-WP-05 (chatllm-data-v8): `record_events.provenance`, 96 -> 97.
    # Record lineage P1 (chatllm-data-v10, operator directive 2026-10-26): the
    # 34 client-usable lineage-plane names, 97 -> 131. CPM Workbench S5b-2
    # (chatllm-data-v11): the 6 Schedule reads, 131 -> 137. Schedule Scenarios
    # S6-3 (chatllm-data-v13): the 22 client-usable plane names, 137 -> 159.
    # Files workspace WP5 (chatllm-data-v14): the 17 `files.*` names, 159 -> 176.
    # Communications intelligence WP4-S5 (chatllm-data-v17): the 3
    # `communications.*` reads, 176 -> 179. P6 XER import S7-4a
    # (chatllm-data-v19): the 7 P6 names, 179 -> 186. Project-report reads
    # WP4P-S4 (chatllm-data-v20): the 5 `project_reports.*` reads, 186 -> 191.
    # Meeting context WP5 (chatllm-data-v21): `meetings.context.read`, 191 -> 192.
    # WP-MS3 (chatllm-data-v22): the 2 mail status override writes, 192 -> 194.
    assert (
        counts[ChatLLMCapabilityClass.DATA_CONDITIONAL]
        == pins.CHATLLM_CLASS_COUNTS[ChatLLMCapabilityClass.DATA_CONDITIONAL.value]
    )
    assert (
        counts[ChatLLMCapabilityClass.COMPATIBILITY_ONLY]
        == pins.CHATLLM_CLASS_COUNTS[ChatLLMCapabilityClass.COMPATIBILITY_ONLY.value]
    )
    # KLP-WP-04 (chatllm-data-v7): submit and checkpoint are excluded, 15 -> 17.
    # Record lineage S3: the operator-only backfill pair is excluded, 17 -> 19.
    # Record lineage P1: Issue close and reopen and the 3 confirms are withheld
    # from every client, 19 -> 24. CPM Workbench S5b-2 (chatllm-data-v11): the
    # operator-only schedule import, 24 -> 25. Reports Modernization WP05b: the 4
    # operator-only report custody names, 25 -> 29 (no profile version change).
    # Schedule Scenarios S6-3 package I10-A (S6-3-D17, R10-F08) held the 26 plane
    # names excluded, "pending exposure (I10-C)", 29 -> 55 (no version bump);
    # package I10-C (chatllm-data-v13) keeps only the 4 operator baseline
    # decisions excluded, 55 -> 33.
    assert (
        counts[ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED]
        == pins.CHATLLM_CLASS_COUNTS[ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED.value]
    )
    # Record lineage S1: the six Issue-plane names are an operator decision
    # (ADR-015, OD-07), 2 -> 8, and the eight remaining S1 names 8 -> 16; no
    # data-class member moves, so no profile bump. Record lineage S2's
    # names are the same operator decision, 16 -> 24; still no profile bump.
    # Record lineage S3's six reads and writes too, 24 -> 30; no profile bump.
    # Record lineage S4's seven Program-reporting reads too, 30 -> 37; no
    # profile bump. Record lineage S3.1's 3 confirms and the related read too,
    # 37 -> 41; no profile bump. Record lineage P1 (operator directive
    # 2026-10-26) makes the decision: 34 to data, 5 to excluded, 41 -> 2, and
    # the profile bumps to v10. Reports Modernization held `reports.publish` and
    # the five management names (`reports.update`, `.history`, `.archive`,
    # `.delete`, `.restore`) here only until their remote registration; in the
    # end state (chatllm-data-v12) all six are `DATA_REQUIRED`, back to 2.
    assert (
        counts[ChatLLMCapabilityClass.OPERATOR_DECISION_REQUIRED]
        == pins.CHATLLM_CLASS_COUNTS[ChatLLMCapabilityClass.OPERATOR_DECISION_REQUIRED.value]
    )
    assert (
        counts[ChatLLMCapabilityClass.RETIRED]
        == pins.CHATLLM_CLASS_COUNTS[ChatLLMCapabilityClass.RETIRED.value]
    )


def test_control_plane_and_odr_are_never_data_management() -> None:
    for capability, policy in CHATLLM_CAPABILITY_POLICY.items():
        if policy.classification in {
            ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED,
            ChatLLMCapabilityClass.OPERATOR_DECISION_REQUIRED,
            ChatLLMCapabilityClass.COMPATIBILITY_ONLY,
            ChatLLMCapabilityClass.RETIRED,
        }:
            assert not is_chatllm_data_management(capability)
            assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.NONE
            assert policy.exclusion_rationale


def test_run01_names_are_conditional_and_every_wired_one_is_implemented() -> None:
    """All six stay `DATA_CONDITIONAL`; all six now have handlers.

    PC-CM-RUN01-WP05 supplied `project_controls.configure` and
    `project_controls.status`, WP06 the three cross-Project reads, and WP07
    `constraints.create_published`. No classification changed and none was
    changed here — each was already `DATA_CONDITIONAL` when the name landed, and
    what a classification says is what a name *is*, not whether this build has
    got round to serving it. Both halves are still asserted, so a future package
    that declares a name ahead of wiring it is measured the same way.
    """
    assert set(Capability) - set(_HANDLERS) == _RUN01 - _RUN01_WIRED
    for capability in _RUN01:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
    assert all(capability not in _HANDLERS for capability in _RUN01 - _RUN01_WIRED)
    assert all(capability in _HANDLERS for capability in _RUN01_WIRED)


def test_odr_holdout_is_explicit() -> None:
    for capability in _ODR:
        assert (
            CHATLLM_CAPABILITY_POLICY[capability].classification
            is ChatLLMCapabilityClass.OPERATOR_DECISION_REQUIRED
        )


def test_report_authoring_writes_are_data_required() -> None:
    for capability in _REPORT_WRITES:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert is_chatllm_data_management(capability)
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert policy.exclusion_rationale is None


def test_the_nine_meeting_capabilities_are_data_required_on_the_core_plane() -> None:
    # PREPLOOP WP1: eleven, with the two Meeting record names.
    assert len(_MEETINGS) == 11
    # Record lineage S1's `meetings.notes.*` reads share the family but are an
    # operator decision (ADR-015, OD-07), not core-plane data. Meeting context
    # WP5-S5's `meetings.context.read` shares it too, but is DATA_CONDITIONAL on
    # the communications switch (chatllm-data-v21, ruling D2).
    named = {
        capability
        for capability in Capability
        if capability.value.startswith("meetings.")
        and not capability.value.startswith("meetings.notes.")
        and capability is not Capability.MEETINGS_CONTEXT_READ
    }
    assert named == _MEETINGS
    for capability in _MEETINGS:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
        assert is_chatllm_data_management(capability)
        assert policy.family == "meetings"
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
        assert policy.compatibility_replacement is None
        assert policy.exclusion_rationale is None
        assert capability in _HANDLERS
    for capability in _MEETING_READS:
        assert permitted_purposes(capability) == frozenset({Purpose.MEETING_READ})
        assert not is_write_capability(capability)
    for capability in _MEETING_WRITES:
        assert permitted_purposes(capability) == frozenset({Purpose.MEETING_AUTHORING})
        assert is_write_capability(capability)
    assert permitted_purposes(Capability.MEETINGS_TRANSCRIPT_ATTACH) == frozenset(
        {Purpose.MEETING_AUTHORING}
    )
    assert is_write_capability(Capability.MEETINGS_TRANSCRIPT_ATTACH)
    assert permitted_purposes(Capability.MEETINGS_RECORD_READ) == frozenset(
        {Purpose.MEETING_RECORD_READ}
    )
    assert not is_write_capability(Capability.MEETINGS_RECORD_READ)


def test_record_events_list_is_data_required_on_the_core_plane() -> None:
    """WP-RE-06, OD-11 (i): the change feed is always composed and metadata only.

    Its introduction is why the profile identity moved to `chatllm-data-v4`: a
    client must not converge on the new catalog under v3.
    """
    named = {
        capability for capability in Capability if capability.value.startswith("record_events.")
    }
    # KLP-WP-05 adds the provenance read beside the feed (its own test below).
    assert named == {Capability.RECORD_EVENTS_LIST, Capability.RECORD_EVENTS_PROVENANCE}
    policy = CHATLLM_CAPABILITY_POLICY[Capability.RECORD_EVENTS_LIST]
    assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
    assert is_chatllm_data_management(Capability.RECORD_EVENTS_LIST)
    assert policy.family == "record_events"
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
    assert policy.compatibility_replacement is None
    assert policy.exclusion_rationale is None
    assert Capability.RECORD_EVENTS_LIST in _HANDLERS
    assert permitted_purposes(Capability.RECORD_EVENTS_LIST) == frozenset(
        {Purpose.RECORD_EVENT_READ}
    )
    assert not is_write_capability(Capability.RECORD_EVENTS_LIST)


def test_continuity_tasks_create_names_the_work_plane_replacement() -> None:
    policy = CHATLLM_CAPABILITY_POLICY[Capability.CONTINUITY_TASKS_CREATE]
    assert policy.classification is ChatLLMCapabilityClass.COMPATIBILITY_ONLY
    assert policy.compatibility_replacement is Capability.TASKS_CREATE


def test_policy_agrees_with_canonical_purpose_and_write_maps() -> None:
    for capability in Capability:
        CHATLLM_CAPABILITY_POLICY[capability]
        assert permitted_purposes(capability)
        if is_write_capability(capability):
            assert capability in _HANDLERS or capability in _RUN01
        is_destructive_capability(capability)


def test_project_controls_configure_is_application_data_not_system_admin() -> None:
    configure = CHATLLM_CAPABILITY_POLICY[Capability.PROJECT_CONTROLS_CONFIGURE]
    status = CHATLLM_CAPABILITY_POLICY[Capability.PROJECT_CONTROLS_STATUS]
    assert configure.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
    assert status.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
    assert configure.family == "project_controls"
    assert is_write_capability(Capability.PROJECT_CONTROLS_CONFIGURE)
    assert not is_write_capability(Capability.PROJECT_CONTROLS_STATUS)


# ---- KLP-WP-03 (KLP-AC-105) ---------------------------------------------------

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


def test_the_knowledge_names_are_conditional_on_their_own_plane_by_explicit_name() -> None:
    """An explicit name set, never a `knowledge.` prefix (KLP-AC-001, KLP-AC-105)."""
    for capability in _KNOWLEDGE:
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
        assert policy.composition_prerequisite is (
            ChatLLMCompositionPrerequisite.KNOWLEDGE_ASSERTIONS
        )
    for capability in (
        Capability.KNOWLEDGE_SEARCH,
        Capability.KNOWLEDGE_READ,
        Capability.KNOWLEDGE_REVEAL,
        Capability.KNOWLEDGE_COVERAGE,
    ):
        assert CHATLLM_CAPABILITY_POLICY[capability].composition_prerequisite is (
            ChatLLMCompositionPrerequisite.ALWAYS
        )
    # KLP-WP-04 (chatllm-data-v7): the discovery pair is declared and excluded
    # from the ordinary profile, so its ChatLLM prerequisite is `NONE`.
    for capability in (
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
    ):
        policy = CHATLLM_CAPABILITY_POLICY[capability]
        assert policy.classification is ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
        assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.NONE
        assert policy.exclusion_rationale


def test_record_events_provenance_is_conditional_on_the_knowledge_plane() -> None:
    """KLP-WP-05 (chatllm-data-v8): DATA_CONDITIONAL, by explicit name (KLP-AC-105).

    Only Knowledge Assertion events carry provenance, so the ordinary profile
    demands its grant only when the Knowledge plane is composed.
    """
    capability = Capability.RECORD_EVENTS_PROVENANCE
    policy = CHATLLM_CAPABILITY_POLICY[capability]
    assert policy.classification is ChatLLMCapabilityClass.DATA_CONDITIONAL
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.KNOWLEDGE_ASSERTIONS
    assert policy.family == "record_events"
    assert policy.exclusion_rationale is None
    assert is_chatllm_data_management(capability)
    assert capability in _HANDLERS
    assert permitted_purposes(capability) == frozenset({Purpose.RECORD_EVENT_PROVENANCE_READ})
    assert not is_write_capability(capability)


def test_semantic_search_is_a_data_required_read_on_the_core_plane() -> None:
    """WP-LMR-2 (chatllm-data-v26): always composed, a read under its own purpose.

    Its per-kind filtering happens at request time against the caller's own read
    grants, so it needs no composition prerequisite of its own.
    """
    capability = Capability.KNOWLEDGE_SEMANTIC_SEARCH
    policy = CHATLLM_CAPABILITY_POLICY[capability]
    assert policy.classification is ChatLLMCapabilityClass.DATA_REQUIRED
    assert policy.composition_prerequisite is ChatLLMCompositionPrerequisite.ALWAYS
    assert permitted_purposes(capability) == frozenset({Purpose.SEMANTIC_SEARCH_READ})
    assert not is_write_capability(capability)

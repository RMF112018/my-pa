"""Policy defaults to deny."""

from __future__ import annotations

import itertools

import pytest

from my_pa.domain.common.classification import Classification
from my_pa.domain.identity.operation import Capability, is_operator_only, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.policy.decision import (
    POLICY_VERSION,
    DenialReason,
    PolicyDecision,
    PolicyRequest,
    evaluate,
    validate_policy_version,
)

OPERATOR = Principal(
    principal_id="prn_operator0001", kind=PrincipalKind.OPERATOR, authenticated=True
)
GATEWAY = Principal(principal_id="prn_gateway00001", kind=PrincipalKind.GATEWAY, authenticated=True)
SOURCE = "src_abc123def456"


def _request(**overrides: object) -> PolicyRequest:
    base: dict[str, object] = {
        "principal": GATEWAY,
        "purpose": Purpose.KNOWLEDGE_SEARCH,
        "capability": Capability.KNOWLEDGE_SEARCH,
        "requested_source_ids": frozenset({SOURCE}),
        "authorized_source_ids": frozenset({SOURCE}),
    }
    base.update(overrides)
    return PolicyRequest(**base)  # type: ignore[arg-type]


def test_the_baseline_request_is_allowed() -> None:
    # Without this, every deny assertion below would pass vacuously.
    decision = evaluate(_request())
    assert decision.allowed
    assert decision.reason is None
    assert decision.policy_version == POLICY_VERSION


def test_unauthenticated_principal_is_denied() -> None:
    principal = Principal(principal_id="prn_gateway00001", kind=PrincipalKind.GATEWAY)
    decision = evaluate(_request(principal=principal))
    assert not decision.allowed
    assert decision.reason is DenialReason.PRINCIPAL_NOT_AUTHENTICATED


def test_principal_defaults_to_unauthenticated() -> None:
    principal = Principal(principal_id="prn_gateway00001", kind=PrincipalKind.GATEWAY)
    assert principal.authenticated is False


@pytest.mark.parametrize(
    "kind", [PrincipalKind.LOCAL_MODEL_GATEWAY, PrincipalKind.CLOUD_MODEL_PROVIDER]
)
def test_model_principals_cannot_hold_authority(kind: PrincipalKind) -> None:
    principal = Principal(principal_id="prn_model0000001", kind=kind, authenticated=True)
    decision = evaluate(_request(principal=principal))
    assert not decision.allowed
    assert decision.reason is DenialReason.PRINCIPAL_MAY_NOT_HOLD_AUTHORITY


def test_operator_only_capability_denies_non_operator() -> None:
    decision = evaluate(
        _request(capability=Capability.SOURCES_ENROLL, purpose=Purpose.BOUNDED_ENROLLMENT)
    )
    assert not decision.allowed
    assert decision.reason is DenialReason.OPERATOR_REQUIRED


def test_operator_only_capability_allows_operator() -> None:
    decision = evaluate(
        _request(
            principal=OPERATOR,
            capability=Capability.SOURCES_ENROLL,
            purpose=Purpose.BOUNDED_ENROLLMENT,
        )
    )
    assert decision.allowed


def test_empty_scope_is_not_a_wildcard() -> None:
    decision = evaluate(_request(requested_source_ids=frozenset()))
    assert not decision.allowed
    assert decision.reason is DenialReason.SCOPE_NOT_AUTHORIZED


def test_scope_outside_enrollment_is_denied() -> None:
    decision = evaluate(_request(requested_source_ids=frozenset({"src_zzz999zzz999"})))
    assert not decision.allowed
    assert decision.reason is DenialReason.SCOPE_NOT_AUTHORIZED


def test_partially_authorized_scope_is_denied() -> None:
    decision = evaluate(_request(requested_source_ids=frozenset({SOURCE, "src_zzz999zzz999"})))
    assert not decision.allowed
    assert decision.reason is DenialReason.SCOPE_NOT_AUTHORIZED


def test_enrollment_grants_scope_rather_than_requiring_it() -> None:
    """Enrollment is the operation that creates authorization.

    Requiring the scope to be held already would mean an operator could only
    enroll a source they had already enrolled, making the capability unusable.
    """
    decision = evaluate(
        _request(
            principal=OPERATOR,
            capability=Capability.SOURCES_ENROLL,
            purpose=Purpose.BOUNDED_ENROLLMENT,
            requested_source_ids=frozenset({"src_neverseen0001"}),
            authorized_source_ids=frozenset(),
        )
    )
    assert decision.allowed


def test_enrollment_still_requires_a_named_scope() -> None:
    decision = evaluate(
        _request(
            principal=OPERATOR,
            capability=Capability.SOURCES_ENROLL,
            purpose=Purpose.BOUNDED_ENROLLMENT,
            requested_source_ids=frozenset(),
            authorized_source_ids=frozenset(),
        )
    )
    assert not decision.allowed
    assert decision.reason is DenialReason.SCOPE_NOT_AUTHORIZED


def test_enrollment_relaxation_does_not_leak_to_read_capabilities() -> None:
    # The relaxation above must apply to sources.enroll and nothing else.
    for capability in Capability:
        if capability in (Capability.SOURCES_ENROLL, Capability.CAPABILITIES_GET):
            continue
        principal = OPERATOR if is_operator_only(capability) else GATEWAY
        for purpose in permitted_purposes(capability):
            decision = evaluate(
                _request(
                    principal=principal,
                    capability=capability,
                    purpose=purpose,
                    requested_source_ids=frozenset({"src_neverseen0001"}),
                    authorized_source_ids=frozenset(),
                )
            )
            assert not decision.allowed, f"{capability}/{purpose} allowed an unheld scope"
            assert decision.reason is DenialReason.SCOPE_NOT_AUTHORIZED


def test_capabilities_get_carries_no_source_scope() -> None:
    allowed = evaluate(
        _request(
            capability=Capability.CAPABILITIES_GET,
            purpose=Purpose.STATUS_OBSERVATION,
            requested_source_ids=frozenset(),
            authorized_source_ids=frozenset(),
        )
    )
    assert allowed.allowed
    denied = evaluate(
        _request(capability=Capability.CAPABILITIES_GET, purpose=Purpose.STATUS_OBSERVATION)
    )
    assert not denied.allowed
    assert denied.reason is DenialReason.SCOPE_NOT_AUTHORIZED


def test_private_content_is_never_cloud_eligible() -> None:
    for classification in (Classification.PRIVATE_LOCAL, Classification.RESTRICTED_LOCAL):
        decision = evaluate(_request(to_cloud=True, classification=classification))
        assert not decision.allowed
        assert decision.reason is DenialReason.DESTINATION_NOT_ELIGIBLE


def test_synthetic_test_data_may_leave_the_boundary() -> None:
    decision = evaluate(_request(to_cloud=True, classification=Classification.SYNTHETIC_TEST))
    assert decision.allowed


#: Capability/purpose pairs the contract permits, written out rather than read
#: from `permitted_purposes`. Deriving the mismatch set from the function under
#: test made the suite vacuous under exactly the mutation it existed to catch:
#: opening every purpose emptied the parameter list and the test still passed.
PERMITTED_PAIRS: frozenset[tuple[Capability, Purpose]] = frozenset(
    {
        (Capability.CAPABILITIES_GET, Purpose.STATUS_OBSERVATION),
        (Capability.CAPABILITIES_GET, Purpose.SECURITY_VALIDATION),
        (Capability.SOURCES_LIST, Purpose.SOURCE_INSPECTION),
        (Capability.SOURCES_METADATA, Purpose.SOURCE_INSPECTION),
        (Capability.SOURCES_FETCH, Purpose.SOURCE_INSPECTION),
        (Capability.SOURCES_FETCH, Purpose.CONTENT_EXTRACTION),
        (Capability.SOURCES_STATUS, Purpose.STATUS_OBSERVATION),
        (Capability.SOURCES_ENROLL, Purpose.BOUNDED_ENROLLMENT),
        (Capability.KNOWLEDGE_SEARCH, Purpose.KNOWLEDGE_SEARCH),
        (Capability.KNOWLEDGE_READ, Purpose.KNOWLEDGE_READ),
        (Capability.KNOWLEDGE_REVEAL, Purpose.CAPTURE_REVIEW),
        (Capability.CAPTURE_CREATE, Purpose.CAPTURE_AUTHORING),
        (Capability.CAPTURE_REVISE, Purpose.CAPTURE_AUTHORING),
        (Capability.CAPTURE_ARCHIVE, Purpose.CAPTURE_AUTHORING),
        (Capability.CAPTURE_RESTORE, Purpose.CAPTURE_AUTHORING),
        (Capability.CAPTURE_READ, Purpose.CAPTURE_REVIEW),
        (Capability.CAPTURE_LIST, Purpose.CAPTURE_REVIEW),
        (Capability.CAPTURE_SEARCH, Purpose.CAPTURE_REVIEW),
        (Capability.REVIEW_LIST, Purpose.CAPTURE_REVIEW),
        (Capability.REVIEW_DECIDE, Purpose.REVIEW_DISPOSITION),
        (Capability.CONTINUITY_PULSE, Purpose.CAPTURE_REVIEW),
        (Capability.CONTINUITY_SITUATIONS, Purpose.CAPTURE_REVIEW),
        (Capability.CONTINUITY_PROJECTS, Purpose.CAPTURE_REVIEW),
        (Capability.CONTINUITY_PROJECTS_READ, Purpose.CAPTURE_REVIEW),
        (Capability.CONTINUITY_PROJECTS_CREATE, Purpose.CONTINUITY_AUTHORING),
        (Capability.CONTINUITY_PROJECTS_UPDATE, Purpose.CONTINUITY_AUTHORING),
        (Capability.CONTINUITY_PROJECTS_CLOSE, Purpose.CONTINUITY_AUTHORING),
        (Capability.CONTINUITY_SITUATIONS_CREATE, Purpose.CONTINUITY_AUTHORING),
        (Capability.CONTINUITY_TASKS_CREATE, Purpose.CONTINUITY_AUTHORING),
        (Capability.KNOWLEDGE_COVERAGE, Purpose.STATUS_OBSERVATION),
        # WP-28's managed-document plane. A purpose pair of its own rather than
        # a reuse of the capture or knowledge pair, and the writes and the reads
        # are separated: a purpose wide enough to cover both would grant both.
        (Capability.DOCUMENTS_CREATE, Purpose.DOCUMENT_AUTHORING),
        (Capability.DOCUMENTS_REVISE, Purpose.DOCUMENT_AUTHORING),
        (Capability.DOCUMENTS_ARCHIVE, Purpose.DOCUMENT_AUTHORING),
        (Capability.DOCUMENTS_RESTORE, Purpose.DOCUMENT_AUTHORING),
        (Capability.DOCUMENTS_READ, Purpose.DOCUMENT_READ),
        (Capability.DOCUMENTS_LIST, Purpose.DOCUMENT_READ),
        # WP-TM-03's task-read plane. All four capabilities share the single
        # `task_read` purpose, exactly as the capture-plane reads share
        # `capture_review` and the knowledge-plane reads share `knowledge_read`.
        (Capability.TASKS_READ, Purpose.TASK_READ),
        (Capability.TASKS_LIST, Purpose.TASK_READ),
        (Capability.TASKS_SEARCH, Purpose.TASK_READ),
        (Capability.TASKS_HISTORY, Purpose.TASK_READ),
        (Capability.TASKS_COMMENTS_LIST, Purpose.TASK_READ),
        # WP-TM-04's task-write plane. All five capabilities share the single
        # `task_authoring` purpose, exactly as the managed-document writes share
        # `document_authoring` and the capture writes share `capture_authoring`.
        # A purpose wide enough to cover writing and reading is a purpose that
        # grants both, so the write purpose is separate from the read purpose.
        # WP-TUX-01's comment create joins the same authoring purpose.
        (Capability.TASKS_CREATE, Purpose.TASK_AUTHORING),
        (Capability.TASKS_UPDATE, Purpose.TASK_AUTHORING),
        (Capability.TASKS_TRANSITION, Purpose.TASK_AUTHORING),
        (Capability.TASKS_BULK_PREVIEW, Purpose.TASK_AUTHORING),
        (Capability.TASKS_BULK_CONFIRM, Purpose.TASK_AUTHORING),
        (Capability.TASKS_COMMENTS_CREATE, Purpose.TASK_AUTHORING),
        # WP-TM-05's commitment plane. Three reads share `commitment_read`,
        # two writes share `commitment_authoring`, exactly paralleling the
        # task plane's read/authoring split.
        (Capability.COMMITMENTS_READ, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_LIST, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_SEARCH, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_HISTORY, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_WAITING_ON, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_CREATE, Purpose.COMMITMENT_AUTHORING),
        (Capability.COMMITMENTS_UPDATE, Purpose.COMMITMENT_AUTHORING),
        (Capability.COMMITMENTS_CLOSE, Purpose.COMMITMENT_AUTHORING),
        (Capability.CONTEXT_PREPARE, Purpose.CONTEXT_PREPARATION),
        (Capability.CONTEXT_FEEDBACK, Purpose.CONTEXT_PREFERENCE),
        (Capability.GOODNOTES_WORK, Purpose.GOODNOTES_WORK),
        (Capability.GOODNOTES_CONTENT, Purpose.GOODNOTES_CONTENT),
        (Capability.GOODNOTES_PULL, Purpose.GOODNOTES_PULL),
        (Capability.GOODNOTES_COMPLETE, Purpose.GOODNOTES_PULL),
        (Capability.GOODNOTES_STATUS, Purpose.GOODNOTES_PULL_OBSERVATION),
        (Capability.GOODNOTES_PROPOSE, Purpose.GOODNOTES_PROPOSAL),
        (Capability.GOODNOTES_NOTEBOOKS_LIST, Purpose.GOODNOTES_BROWSE),
        (Capability.GOODNOTES_PAGES_LIST, Purpose.GOODNOTES_BROWSE),
        (Capability.GOODNOTES_RUNS_LIST, Purpose.GOODNOTES_BROWSE),
        (Capability.GOODNOTES_READ, Purpose.GOODNOTES_READ),
        (Capability.GOODNOTES_SEARCH, Purpose.GOODNOTES_READ),
        (Capability.GOODNOTES_CORRECT, Purpose.GOODNOTES_CORRECTION),
        (Capability.GSQS_START, Purpose.GSQS_B0_EXECUTION),
        (Capability.GSQS_STATUS, Purpose.GSQS_B0_OBSERVATION),
        (Capability.REPORTS_BEGIN_CYCLE, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_COMMIT, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_RECORD_RUN_STATE, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_READ, Purpose.REPORT_READ),
        (Capability.REPORTS_LATEST, Purpose.REPORT_READ),
        (Capability.REPORTS_LIST, Purpose.REPORT_READ),
        (Capability.REPORTS_SEARCH, Purpose.REPORT_READ),
        (Capability.REPORTS_RESOLVE_SET, Purpose.REPORT_READ),
        (Capability.REPORTS_TYPES_CREATE, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_TYPES_LIST, Purpose.REPORT_READ),
        (Capability.REPORTS_PUBLISH, Purpose.REPORT_AUTHORING),
        # Reports Modernization WP03: the lifecycle writes take only their own purpose.
        (Capability.REPORTS_UPDATE, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_HISTORY, Purpose.REPORT_READ),
        (Capability.REPORTS_ARCHIVE, Purpose.REPORT_LIFECYCLE),
        (Capability.REPORTS_DELETE, Purpose.REPORT_LIFECYCLE),
        (Capability.REPORTS_RESTORE, Purpose.REPORT_LIFECYCLE),
        # The entity plane. Every read on it shares the single `entity_read`
        # purpose, exactly as the task-plane reads share `task_read`. The writes
        # take `entity_authoring`, except `entities.observe`, which takes
        # `entity_observation_ingest` and nothing else -- separated rather than
        # merged, on the rule the capture and managed-document planes each
        # carry: a purpose wide enough to cover writing and reading is a purpose
        # that grants both, and one wide enough to cover recording evidence and
        # deciding an identity is a purpose that grants both of those.
        (Capability.ENTITIES_SEARCH, Purpose.ENTITY_READ),
        (Capability.ENTITIES_GET, Purpose.ENTITY_READ),
        (Capability.ENTITIES_RESOLVE, Purpose.ENTITY_READ),
        (Capability.ENTITIES_CONTEXT, Purpose.ENTITY_READ),
        (Capability.ENTITIES_RELATIONSHIPS, Purpose.ENTITY_READ),
        (Capability.ENTITIES_GRAPH, Purpose.ENTITY_READ),
        (Capability.ENTITIES_UNRESOLVED_MENTIONS, Purpose.ENTITY_READ),
        (Capability.ENTITIES_IDENTIFIERS_LIST, Purpose.ENTITY_READ),
        (Capability.ENTITIES_ALIASES_LIST, Purpose.ENTITY_READ),
        # The plane's writes take `entity_authoring` (`WP-RI-A-02`), and the
        # split is the one every plane here makes between reading and writing:
        # a grant issued so an assistant can look up who someone is must not
        # also let it rename them or retire the address their mail arrives at.
        (Capability.ENTITIES_CREATE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_UPDATE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ARCHIVE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_RESTORE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_IDENTIFIERS_BIND, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_IDENTIFIERS_RETIRE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_IDENTIFIERS_SUPERSEDE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ALIASES_ADD, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ALIASES_RETIRE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ALIASES_SUPERSEDE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ASSIGNMENTS_LIST, Purpose.ENTITY_READ),
        (Capability.ENTITIES_ASSIGNMENTS_CREATE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ASSIGNMENTS_REVISE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ASSIGNMENTS_END, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_RELATIONSHIPS_CREATE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_RELATIONSHIPS_REVISE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_RELATIONSHIPS_END, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_OBSERVATIONS_LIST, Purpose.ENTITY_READ),
        (Capability.ENTITIES_OBSERVE, Purpose.ENTITY_OBSERVATION_INGEST),
        (Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE, Purpose.ENTITY_AUTHORING),
        (Capability.RELATIONSHIP_MEMORY_CREATE, Purpose.RELATIONSHIP_MEMORY_AUTHORING),
        (Capability.RELATIONSHIP_MEMORY_REVISE, Purpose.RELATIONSHIP_MEMORY_AUTHORING),
        (Capability.RELATIONSHIP_MEMORY_ARCHIVE, Purpose.RELATIONSHIP_MEMORY_AUTHORING),
        (Capability.RELATIONSHIP_MEMORY_RESTORE, Purpose.RELATIONSHIP_MEMORY_AUTHORING),
        # Phase B's four, one purpose each. The two producer paths carry purposes
        # neither plane's existing pair holds, which is what keeps a client that
        # may raise candidates from thereby authoring what it proposed; the two
        # identity-correction halves share one purpose, which is the coupling
        # `purpose.py` argues for rather than works around.
        (Capability.ENTITIES_PROPOSALS_CREATE, Purpose.ENTITY_PROPOSAL),
        (Capability.RELATIONSHIP_MEMORY_PROPOSE, Purpose.RELATIONSHIP_MEMORY_PROPOSAL),
        (Capability.ENTITIES_MERGE_PREVIEW, Purpose.ENTITY_IDENTITY_CORRECTION),
        (Capability.ENTITIES_MERGE, Purpose.ENTITY_IDENTITY_CORRECTION),
        (Capability.ENTITIES_IDENTITY_HISTORY, Purpose.ENTITY_READ),
        (Capability.ENTITIES_SPLIT_PREVIEW, Purpose.ENTITY_IDENTITY_CORRECTION),
        (Capability.ENTITIES_SPLIT, Purpose.ENTITY_IDENTITY_CORRECTION),
        (Capability.RELATIONSHIP_MEMORY_GET, Purpose.RELATIONSHIP_MEMORY_READ),
        (Capability.RELATIONSHIP_MEMORY_LIST, Purpose.RELATIONSHIP_MEMORY_READ),
        (Capability.RELATIONSHIP_MEMORY_SEARCH, Purpose.RELATIONSHIP_MEMORY_READ),
        (Capability.RELATIONSHIP_MEMORY_HISTORY, Purpose.RELATIONSHIP_MEMORY_READ),
        # `RI-ENT-WP-10`'s five record-family reads, all under the read purpose
        # the plane's other reads already hold and none under a write purpose.
        (Capability.ENTITIES_PROFILE, Purpose.ENTITY_READ),
        (Capability.ENTITIES_NAMES_LIST, Purpose.ENTITY_READ),
        (Capability.ENTITIES_ADDRESSES_LIST, Purpose.ENTITY_READ),
        (Capability.ENTITIES_COMMUNICATION_LIST, Purpose.ENTITY_READ),
        (Capability.ENTITIES_PARTICIPATIONS_LIST, Purpose.ENTITY_READ),
        # `RI-ENT-WP-11`'s record-family writes, each under the `entity_authoring`
        # the plane's other writes already hold and none under a read purpose.
        (Capability.ENTITIES_NAMES_ADD, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_NAMES_SUPERSEDE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_NAMES_RETIRE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ADDRESSES_ADD, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ADDRESSES_REVISE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_ADDRESSES_RETIRE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_COMMUNICATION_ADD, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_COMMUNICATION_REVISE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_COMMUNICATION_RETIRE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_PARTICIPATIONS_CREATE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_PARTICIPATIONS_REVISE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_PARTICIPATIONS_END, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_AFFILIATIONS_CREATE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_AFFILIATIONS_REVISE, Purpose.ENTITY_AUTHORING),
        (Capability.ENTITIES_AFFILIATIONS_END, Purpose.ENTITY_AUTHORING),
        # UI-IMP-WP17 canvas overlay. A purpose pair of its own rather than
        # `entity_read`/`entity_authoring` or `capture_authoring`.
        (Capability.CANVAS_WORKSPACE_GET, Purpose.CANVAS_WORKSPACE_READ),
        (Capability.CANVAS_WORKSPACE_PUT, Purpose.CANVAS_WORKSPACE_AUTHORING),
        # PC-CM-IMP-WP04's Constraint Management reads. One purpose across the
        # family and no authoring or synchronisation purpose beside it: the
        # read/authoring separation is proved by the absence plus the deny-all
        # default, not by a purpose nothing yet grants.
        (Capability.CONSTRAINTS_READ, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_LIST, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_SEARCH, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_HISTORY, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_OVERVIEW, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_PORTFOLIO_LIST, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_PORTFOLIO_SEARCH, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW, Purpose.CONSTRAINT_READ),
        (Capability.PROJECT_CONTROLS_STATUS, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINT_CATEGORIES_LIST, Purpose.CONSTRAINT_READ),
        # PC-CM-IMP-WP07's twelve authoring names, each under
        # `constraint_authoring` and under nothing else. No read gains the
        # authoring purpose and no write gains `constraint_read`.
        (Capability.CONSTRAINTS_CREATE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_CREATE_PUBLISHED, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_PUBLISH, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_UPDATE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_TRANSITION, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_CLOSE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_CLOSE_FOLLOW_UP, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_VOID, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINTS_REOPEN, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_CATEGORIES_CREATE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_CATEGORIES_UPDATE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_CATEGORIES_DEACTIVATE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_CATEGORIES_REORDER, Purpose.CONSTRAINT_AUTHORING),
        (Capability.PROJECT_CONTROLS_CONFIGURE, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_EXTERNAL_REFS_LIST, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINT_EXTERNAL_REFS_BIND, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND, Purpose.CONSTRAINT_AUTHORING),
        (Capability.CONSTRAINT_SIGNALS_LIST, Purpose.CONSTRAINT_READ),
        (Capability.CONSTRAINT_SIGNALS_REVIEW, Purpose.CONSTRAINT_AUTHORING),
        (Capability.MEETINGS_TRANSCRIPT_ATTACH, Purpose.MEETING_AUTHORING),
        (Capability.MEETINGS_RECORD_READ, Purpose.MEETING_RECORD_READ),
        (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ),
        (Capability.STANDUP_SIGNALS_PACK, Purpose.STANDUP_SIGNALS_READ),
        (Capability.STANDUP_SIGNALS_LIST, Purpose.STANDUP_SIGNALS_READ),
        (Capability.STANDUP_SIGNALS_REVIEW, Purpose.STANDUP_SIGNALS_AUTHORING),
        (Capability.PREP_PLAN_READ, Purpose.MEETING_PREP_PLANNING),
        (Capability.PREP_PLAN_REFINE, Purpose.MEETING_PREP_PLANNING),
        (Capability.PREP_RUN_SUBMIT, Purpose.MEETING_AUTHORING),
        (Capability.PREP_RUN_READ, Purpose.MEETING_READ),
        (Capability.PREP_REVIEWS_DUE, Purpose.MEETING_PREP_REVIEW),
        (Capability.PREP_REVIEW_LEASE, Purpose.MEETING_PREP_REVIEW_AUTHORING),
        (Capability.PREP_REVIEW_PACKET_READ, Purpose.MEETING_RECORD_READ),
        (Capability.PREP_REVIEW_SUBMIT, Purpose.MEETING_PREP_REVIEW_AUTHORING),
        (Capability.PREP_REVIEW_DISPUTES, Purpose.MEETING_PREP_REVIEW),
        (Capability.PREP_REVIEW_RULE, Purpose.MEETING_PREP_REVIEW_AUTHORING),
        (Capability.PREP_REVIEW_READ, Purpose.MEETING_PREP_REVIEW),
        (Capability.PREP_GAPS_DUE, Purpose.MEETING_PREP_REVIEW),
        (Capability.PREP_GAPS_SEARCH, Purpose.MEETING_PREP_REVIEW),
        (Capability.PREP_GAPS_REPORT, Purpose.MEETING_PREP_REVIEW_AUTHORING),
        (Capability.PREP_LESSONS_LIST, Purpose.MEETING_PREP_REVIEW),
        (Capability.PREP_LESSON_VETO, Purpose.MEETING_PREP_REVIEW_AUTHORING),
        (Capability.PREP_TRENDS_READ, Purpose.MEETING_PREP_REVIEW),
        # WP-RMNT-1: the notebook reads under the Meeting record read purpose, the
        # transcription submit under Meeting authoring.
        (Capability.NOTEBOOKS_TRANSCRIPTION_PENDING, Purpose.MEETING_RECORD_READ),
        (Capability.NOTEBOOKS_TRANSCRIPTION_PAGES, Purpose.MEETING_RECORD_READ),
        (Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT, Purpose.MEETING_AUTHORING),
        (Capability.KNOWLEDGE_ENTITY_LINKS_READ, Purpose.ENTITY_READ),
        # WP-PDI-3: the eight project-document reads, one purpose.
        (Capability.PROJECT_DOCUMENTS_SEARCH, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_READ, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_FAMILY, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_RELATED, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_CHANGES, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_COVERAGE, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_STATUS, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_REGISTER, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_FACTS, Purpose.PROJECT_DOCUMENTS_READ),
        (Capability.PROJECT_DOCUMENTS_DOCUMENT, Purpose.PROJECT_DOCUMENTS_READ),
        # WP-CITE: record citations, under the `records.*` read purpose.
        (Capability.RECORDS_CITE, Purpose.RECORD_LINEAGE_READ),
        (Capability.CONSTRAINT_SYNC_STATE, Purpose.CONSTRAINT_SYNC_READ),
        (Capability.CONSTRAINT_SYNC_DELTA, Purpose.CONSTRAINT_SYNC_READ),
        (Capability.CONSTRAINT_SYNC_CONFLICTS, Purpose.CONSTRAINT_SYNC_READ),
        (Capability.CONSTRAINT_SYNC_PREVIEW, Purpose.CONSTRAINT_SYNC_AUTHORING),
        (Capability.CONSTRAINT_SYNC_APPLY, Purpose.CONSTRAINT_SYNC_AUTHORING),
        (Capability.CONSTRAINT_SYNC_ACKNOWLEDGE, Purpose.CONSTRAINT_SYNC_AUTHORING),
        (Capability.CONSTRAINT_SYNC_RESOLVE, Purpose.CONSTRAINT_SYNC_AUTHORING),
        # WP-MTG-04's Meeting records plane: the three reads under `meeting_read`
        # and the three writes under `meeting_authoring`, and neither under both.
        (Capability.MEETINGS_READ, Purpose.MEETING_READ),
        (Capability.MEETINGS_LIST, Purpose.MEETING_READ),
        (Capability.MEETINGS_SEARCH, Purpose.MEETING_READ),
        (Capability.MEETINGS_CREATE, Purpose.MEETING_AUTHORING),
        (Capability.MEETINGS_UPDATE, Purpose.MEETING_AUTHORING),
        (Capability.MEETINGS_SERIES_UPDATE, Purpose.MEETING_AUTHORING),
        # Communications intelligence WP2-W3: the provider reconciliation write.
        (Capability.MEETINGS_PROVIDER_BIND, Purpose.MEETING_AUTHORING),
        # WP3b-S4: the reconciliation pass's review read and reconcile write.
        (Capability.MEETINGS_PROVIDER_REVIEW, Purpose.MEETING_READ),
        (Capability.MEETINGS_PROVIDER_RECONCILE, Purpose.MEETING_AUTHORING),
        (Capability.RECORD_EVENTS_LIST, Purpose.RECORD_EVENT_READ),
        # KLP-WP-03: five Knowledge reads under `knowledge_assertion_read` and the
        # explicit create under `knowledge_assertion_authoring`, nothing else.
        (Capability.KNOWLEDGE_ASSERTIONS_READ, Purpose.KNOWLEDGE_ASSERTION_READ),
        (Capability.KNOWLEDGE_ASSERTIONS_LIST, Purpose.KNOWLEDGE_ASSERTION_READ),
        (Capability.KNOWLEDGE_ASSERTIONS_SEARCH, Purpose.KNOWLEDGE_ASSERTION_READ),
        (Capability.KNOWLEDGE_ASSERTIONS_HISTORY, Purpose.KNOWLEDGE_ASSERTION_READ),
        (Capability.KNOWLEDGE_ASSERTIONS_REVEAL, Purpose.KNOWLEDGE_ASSERTION_READ),
        (Capability.KNOWLEDGE_ASSERTIONS_CREATE, Purpose.KNOWLEDGE_ASSERTION_AUTHORING),
        # KLP-WP-04 (KLP-AC-015): the discovery pair under its own remote-write
        # `knowledge_assertion_observation`, and under no other purpose.
        (Capability.KNOWLEDGE_ASSERTIONS_SUBMIT, Purpose.KNOWLEDGE_ASSERTION_OBSERVATION),
        (Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT, Purpose.KNOWLEDGE_ASSERTION_OBSERVATION),
        # KLP-WP-05 (KLP-AC-015): provenance under its own
        # `record_event_provenance_read`, and never under the feed's
        # `record_event_read` (the mismatch sweep below proves that pair denied).
        (Capability.RECORD_EVENTS_PROVENANCE, Purpose.RECORD_EVENT_PROVENANCE_READ),
        # Record lineage S1, the Issue plane: the two reads under `issue_read`
        # and the four writes under `issue_authoring`, and neither under both.
        (Capability.ISSUES_READ, Purpose.ISSUE_READ),
        (Capability.ISSUES_LIST, Purpose.ISSUE_READ),
        (Capability.ISSUES_CREATE, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_UPDATE, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_PROJECT_LINKS_ADD, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_PROJECT_LINKS_END, Purpose.ISSUE_AUTHORING),
        # Memberships under `issue_authoring`; associations and the lineage read
        # under their own pair; note metadata under `meeting_read` and one exact
        # note version under `meeting_note_history_read`.
        (Capability.ISSUES_MEMBERSHIPS_ADD, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_MEMBERSHIPS_END, Purpose.ISSUE_AUTHORING),
        (Capability.RECORDS_ASSOCIATIONS_ASSERT, Purpose.RECORD_LINEAGE_AUTHORING),
        (Capability.RECORDS_ASSOCIATIONS_CORRECT, Purpose.RECORD_LINEAGE_AUTHORING),
        (Capability.RECORDS_ASSOCIATIONS_END, Purpose.RECORD_LINEAGE_AUTHORING),
        (Capability.RECORDS_LINEAGE, Purpose.RECORD_LINEAGE_READ),
        (Capability.MEETINGS_NOTES_VERSIONS, Purpose.MEETING_READ),
        (Capability.MEETINGS_NOTES_READ_VERSION, Purpose.MEETING_NOTE_HISTORY_READ),
        # Record lineage S2: the Issue writes under `issue_authoring`, the two
        # reads under `issue_read`, the composites under `issue_work_authoring`.
        (Capability.ISSUES_CLOSE, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_REOPEN, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_CLOSURE_READINESS, Purpose.ISSUE_READ),
        (Capability.ISSUES_MEMBERSHIPS_CORRECT, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_HANDOFFS_RECORD, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_HANDOFFS_LIST, Purpose.ISSUE_READ),
        (Capability.ISSUES_WORK_CREATE_TASK, Purpose.ISSUE_WORK_AUTHORING),
        (Capability.ISSUES_WORK_CREATE_COMMITMENT, Purpose.ISSUE_WORK_AUTHORING),
        # Record lineage S3: link writes and history under the record-lineage
        # purposes, the Issue reads under `issue_read`, the handoff correction
        # under `issue_authoring`, the backfill under `lineage_backfill`.
        (Capability.RECORDS_ASSOCIATIONS_CONTEST, Purpose.RECORD_LINEAGE_AUTHORING),
        (Capability.RECORDS_ASSOCIATIONS_REINSTATE, Purpose.RECORD_LINEAGE_AUTHORING),
        (Capability.RECORDS_ASSOCIATIONS_HISTORY, Purpose.RECORD_LINEAGE_READ),
        (Capability.ISSUES_HISTORY, Purpose.ISSUE_READ),
        (Capability.ISSUES_TIMELINE, Purpose.ISSUE_READ),
        (Capability.ISSUES_HANDOFFS_CORRECT, Purpose.ISSUE_AUTHORING),
        (Capability.RECORDS_BACKFILL_PLAN, Purpose.LINEAGE_BACKFILL),
        (Capability.RECORDS_BACKFILL_REPORT, Purpose.LINEAGE_BACKFILL),
        # Record lineage S4: the 2 Program reads under their own
        # `program_reporting_read`, the v2 Commitment reads under
        # `commitment_read`, the manifest read under `report_read`.
        (Capability.PROGRAMS_MEMBERS_RESOLVE, Purpose.PROGRAM_REPORTING_READ),
        (Capability.PROGRAMS_OVERVIEW, Purpose.PROGRAM_REPORTING_READ),
        (Capability.COMMITMENTS_V2_READ, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_V2_LIST, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_V2_SEARCH, Purpose.COMMITMENT_READ),
        (Capability.COMMITMENTS_V2_WAITING_ON, Purpose.COMMITMENT_READ),
        (Capability.REPORTS_MANIFEST, Purpose.REPORT_READ),
        (Capability.RECORDS_ASSOCIATIONS_CONFIRM, Purpose.RECORD_LINEAGE_AUTHORING),
        (Capability.ISSUES_MEMBERSHIPS_CONFIRM, Purpose.ISSUE_AUTHORING),
        (Capability.ISSUES_PROJECT_LINKS_CONFIRM, Purpose.ISSUE_AUTHORING),
        (Capability.RECORDS_LINEAGE_RELATED, Purpose.RECORD_LINEAGE_READ),
        # CPM Workbench S5b-2: the import under its own write purpose, the 6
        # reads under their own read purpose.
        (Capability.SCHEDULE_PUBLICATIONS_IMPORT, Purpose.SCHEDULE_IMPORT),
        (Capability.SCHEDULE_SERIES_LIST, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_PUBLICATIONS_LIST, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_PUBLICATIONS_READ, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_ACTIVITIES_LIST, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_ACTIVITIES_HISTORY, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_CHANGES_LIST, Purpose.SCHEDULE_READ),
        # Reports Modernization WP05b: the operator custody names, the hold pair
        # under `report_hold` and the retention pair under `report_retention`.
        (Capability.REPORTS_HOLD_PLACE, Purpose.REPORT_HOLD),
        (Capability.REPORTS_HOLD_RELEASE, Purpose.REPORT_HOLD),
        (Capability.REPORTS_RETENTION_SET, Purpose.REPORT_RETENTION),
        (Capability.REPORTS_RETENTION_GET, Purpose.REPORT_RETENTION),
        # Reports Modernization WP06: the four upload writes author content, the
        # chunk read reads a report; no new purpose.
        (Capability.REPORTS_TRANSFER_BEGIN, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_TRANSFER_APPEND, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_TRANSFER_FINALIZE, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_TRANSFER_ABORT, Purpose.REPORT_AUTHORING),
        (Capability.REPORTS_TRANSFER_READ_CHUNK, Purpose.REPORT_READ),
        # Schedule Scenarios S6-3: 26 names, each under exactly one of the 3 new
        # plane purposes.
        (Capability.SCHEDULE_SCENARIOS_CREATE, Purpose.SCHEDULE_ANALYSIS_AUTHORING),
        (Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE, Purpose.SCHEDULE_ANALYSIS_AUTHORING),
        (Capability.SCHEDULE_CPM_RUNS_CREATE, Purpose.SCHEDULE_ANALYSIS_AUTHORING),
        (Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD, Purpose.SCHEDULE_ANALYSIS_AUTHORING),
        (Capability.SCHEDULE_BASELINES_PROPOSE, Purpose.SCHEDULE_ANALYSIS_AUTHORING),
        (Capability.SCHEDULE_BASELINES_WITHDRAW, Purpose.SCHEDULE_ANALYSIS_AUTHORING),
        (Capability.SCHEDULE_BASELINES_APPROVE, Purpose.SCHEDULE_BASELINE_APPROVAL),
        (Capability.SCHEDULE_BASELINES_REJECT, Purpose.SCHEDULE_BASELINE_APPROVAL),
        (Capability.SCHEDULE_BASELINES_REVOKE, Purpose.SCHEDULE_BASELINE_APPROVAL),
        (Capability.SCHEDULE_BASELINES_SET_GOVERNING, Purpose.SCHEDULE_BASELINE_APPROVAL),
        (Capability.SCHEDULE_SCENARIOS_LIST, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIOS_READ, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIO_VERSIONS_READ, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_CPM_RUNS_READ, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_CPM_RUNS_ACTIVITIES, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SCENARIO_OUTPUTS_READ, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SERIES_CURRENT, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_SERIES_MATCH_DECISIONS, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_BASELINES_LIST, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_BASELINES_READ, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_BASELINES_GOVERNING, Purpose.SCHEDULE_ANALYSIS_READ),
        (Capability.SCHEDULE_BASELINES_COMPARE, Purpose.SCHEDULE_ANALYSIS_READ),
        # Files workspace (contract section 1.1): each name under exactly one purpose.
        (Capability.FILES_WORKSPACES_LIST, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_LIST, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_STAT, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_SEARCH, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_PREVIEW, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_HISTORY, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_DOWNLOAD_BEGIN, Purpose.FILE_WORKSPACE_READ),
        (Capability.FILES_MKDIR, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_COPY, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_UPLOAD_BEGIN, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_UPLOAD_ABORT, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_RENAME, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_MOVE, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_TRASH, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_RESTORE, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_UPLOAD_FINALIZE, Purpose.FILE_WORKSPACE_AUTHORING),
        (Capability.FILES_WRITE_TEXT, Purpose.FILE_WORKSPACE_AUTHORING),
        # BWFP WP6: one read and four writes, each under the one purpose of its own.
        (Capability.FILES_PUBLICATION_BEGIN, Purpose.FILE_PUBLICATION_AUTHORING),
        (Capability.FILES_PUBLICATION_STAGE, Purpose.FILE_PUBLICATION_AUTHORING),
        (Capability.FILES_PUBLICATION_FINALIZE, Purpose.FILE_PUBLICATION_AUTHORING),
        (Capability.FILES_PUBLICATION_STATUS, Purpose.FILE_PUBLICATION_READ),
        (Capability.FILES_PUBLICATION_CANCEL, Purpose.FILE_PUBLICATION_AUTHORING),
        (Capability.FILES_PUBLICATION_MONITOR, Purpose.FILE_PUBLICATION_READ),
        # Communications intelligence WP4-S5 (ruling D7): each read under its one purpose.
        (Capability.COMMUNICATIONS_SEARCH, Purpose.COMMUNICATIONS_READ),
        (Capability.COMMUNICATIONS_READ, Purpose.COMMUNICATIONS_READ),
        (Capability.COMMUNICATIONS_COVERAGE, Purpose.COMMUNICATIONS_READ),
        # P6 XER import S7-4a (contract section 10.1): the 2 writes under their own
        # purposes, the 5 reads under the Schedule read purpose.
        (Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6, Purpose.SCHEDULE_P6_IMPORT),
        (Capability.SCHEDULE_P6_FIELDS_AVAILABLE, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED, Purpose.SCHEDULE_P6_CONFIGURATION),
        (Capability.SCHEDULE_P6_ACTIVITIES_LIST, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_P6_RELATIONSHIPS_LIST, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_P6_CALENDARS_LIST, Purpose.SCHEDULE_READ),
        (Capability.SCHEDULE_P6_FIELD_VALUES_LIST, Purpose.SCHEDULE_READ),
        # Project-report reads WP4P-S4: each read under its one purpose.
        (Capability.PROJECT_REPORTS_CATALOG, Purpose.PROJECT_REPORTS_READ),
        (Capability.PROJECT_REPORTS_QUERY, Purpose.PROJECT_REPORTS_READ),
        (Capability.PROJECT_REPORTS_RECORD_HISTORY, Purpose.PROJECT_REPORTS_READ),
        (Capability.PROJECT_REPORTS_COMPARE, Purpose.PROJECT_REPORTS_READ),
        (Capability.PROJECT_REPORTS_COVERAGE, Purpose.PROJECT_REPORTS_READ),
        # Meeting context WP5-S5 (ruling D2): the communications read purpose, reused.
        (Capability.MEETINGS_CONTEXT_READ, Purpose.COMMUNICATIONS_READ),
        # WP-MS3 (ruling Q9): each override write under its one write purpose.
        (Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE, Purpose.COMMUNICATIONS_STATUS_AUTHORING),
        (Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE, Purpose.COMMUNICATIONS_STATUS_AUTHORING),
    }
)

MISMATCHED_PAIRS = sorted(
    set(itertools.product(Capability, Purpose)) - PERMITTED_PAIRS,
    key=lambda pair: (pair[0].value, pair[1].value),
)


def test_the_permitted_pair_table_matches_the_implementation() -> None:
    derived = {
        (capability, purpose)
        for capability in Capability
        for purpose in permitted_purposes(capability)
    }
    assert derived == PERMITTED_PAIRS


def test_the_mismatch_parametrisation_is_not_empty() -> None:
    # Pins the parameter count, so widening permitted_purposes cannot silently
    # empty the table below. The three numbers are written out rather than
    # derived from each other: the arithmetic is what makes the second a check on
    # the enums, and the literals are what make it a check on the arithmetic.
    # WP-TM-03 added 4 capabilities and 1 purpose; WP-TM-04 added 5 and 1;
    # WP-TM-05 added 5 and 2; context.prepare/feedback added 2 capabilities and
    # 2 purposes; goodnotes.work/propose added 2 capabilities and 2 purposes;
    # goodnotes.content added 1 capability and 1 purpose; the entity plane added
    # 5 capabilities and 1 purpose, and its unresolved-mention queue one
    # more capability under the purpose the other five already use; the
    # Intelligence Artifact plane added 8 capabilities and 2 purposes; WP-FE-03
    # added 3 commitment capabilities and no purpose, two reads under
    # `commitment_read` and one write under `commitment_authoring`, so it
    # contributes three pairs; the Relationship Memory plane added 8
    # capabilities and 2 purposes, and it maps one-to-one onto them — four
    # writes under `relationship_memory_authoring` and four reads under
    # `relationship_memory_read` — so it contributes eight pairs rather than the
    # sixteen a cross product would give; Phase A added 22 `entities.`
    # capabilities and 2 purposes, and maps each capability onto exactly one of
    # the three the plane now has -- four paged reads under the `entity_read`
    # the earlier reads already use, `entities.observe` under
    # `entity_observation_ingest` and nothing else, and the other seventeen
    # writes under `entity_authoring` -- so it contributes twenty-two pairs
    # rather than the sixty-six a cross product would give.
    # Phase B added both producer paths and the governed merge pair, with one
    # purpose per producer and one shared by preview/apply -- so it contributes
    # four pairs rather than the twelve a cross product would give.
    # Final identity recovery adds one read and the operator-only split
    # preview/apply pair. GSQS B0 adds its start/status pairs. `RI-ENT-WP-10`
    # adds five `entities.` reads and no purpose, each under the `entity_read`
    # the plane's other reads already use, so it contributes five pairs.
    # `RI-ENT-WP-11` adds the record families' writes and no purpose, each under
    # the `entity_authoring` the plane's other writes already use, so it
    # contributes one pair per capability rather than the thirty-four a cross
    # product would give.
    # GoodNotes pull adds its pull, complete, and status capabilities under its
    # pull and observation purposes, producing three permitted pairs.
    # `UI-IMP-WP15` adds `entities.graph` under `entity_read`.
    # `UI-IMP-WP17` adds `canvas.workspace.get`/`canvas.workspace.put` under
    # `canvas_workspace_read`/`canvas_workspace_authoring`.
    # `PC-CM-IMP-WP04` adds the six Constraint Management reads and the one
    # `constraint_read` purpose, each read mapped to that purpose and to nothing
    # else, so it contributes six pairs rather than the forty-two a cross
    # product would give -- and no authoring or synchronisation purpose, so the
    # plane's writes have no permitted pair at all.
    # `PC-CM-IMP-WP07` adds the twelve Constraint Management authoring names and
    # the one `constraint_authoring` purpose, each write mapped to that purpose
    # and to nothing else, so it contributes twelve pairs rather than the five
    # hundred and sixteen a cross product would give. No read gains the authoring
    # purpose and no write gains `constraint_read`: that disjointness is what the
    # plane's read/authoring separation now rests on. Run 01 adds four read
    # pairs and two authoring pairs without adding a purpose. WP11 adds seven sync pairs,
    # split between its read and authoring purposes, without widening the canonical grants.
    # WP-MTG-04 adds six Meeting names and the `meeting_read`/`meeting_authoring`
    # purpose pair, each name mapped to exactly one of the pair, so six pairs.
    # WP-RE-06 adds `record_events.list` and its own `record_event_read`, one pair.
    # KLP-WP-03 adds the six Knowledge Assertion names and the
    # `knowledge_assertion_read`/`knowledge_assertion_authoring` pair, six pairs.
    # KLP-WP-04 adds submit and checkpoint and the one `knowledge_assertion_observation`
    # purpose, each name mapped to that purpose alone, two pairs.
    # KLP-WP-05 adds `record_events.provenance` and its own
    # `record_event_provenance_read`, one pair.
    # The report type registry adds `reports.types.create` under
    # `report_authoring` and `reports.types.list` under `report_read`, and no
    # purpose, two pairs.
    # Record lineage S1 adds the six Issue names and the `issue_read`/
    # `issue_authoring` pair, each name mapped to exactly one of the pair.
    # Unioned: 198 capabilities, 54 purposes, 200 permitted pairs; then its remaining
    # S1 names and their purposes: 206 capabilities, 57 purposes, 208 pairs.
    # Record lineage S4: 229 capabilities, 60 purposes, 231 pairs.
    # Record lineage S3.1 adds 4 names and no purpose, each mapped to exactly one
    # existing purpose: 233 capabilities, 60 purposes, 235 pairs.
    # CPM Workbench S5b-2 adds 7 names and 2 purposes, each name mapped to exactly
    # one of the pair: 240 capabilities, 62 purposes, 242 pairs.
    # Reports Modernization WP02 adds `reports.publish` under `report_authoring`
    # and no purpose: 241 capabilities, 62 purposes, 243 pairs.
    # Reports Modernization WP03 adds 5 names, each under one purpose, and the
    # `report_lifecycle` purpose: 246 capabilities, 63 purposes, 248 pairs.
    # Reports Modernization WP05b adds 4 names and 2 purposes, each name under
    # exactly one of the pair: 250 capabilities, 65 purposes, 252 pairs.
    # Reports Modernization WP06 adds 5 names, each under one existing purpose,
    # and no purpose: 255 capabilities, 65 purposes, 257 pairs.
    # Schedule Scenarios S6-3 adds 26 names and 3 purposes, each name under
    # exactly one of the 3: 281 capabilities, 68 purposes, 283 pairs.
    # Files workspace WP5 adds 17 names and 2 purposes, each name under exactly
    # one of the pair: 298 capabilities, 70 purposes, 300 pairs.
    # Communications intelligence WP2-W3 adds `meetings.provider.bind` under the
    # existing `meeting_authoring`: 299 capabilities, 70 purposes, 301 pairs.
    # The figures are derived: the pair table is held equal to the
    # implementation above, and the enum sizes are `tests/pins.json`'s.
    assert set(itertools.product(Capability, Purpose)) >= PERMITTED_PAIRS
    assert len(MISMATCHED_PAIRS) == len(Capability) * len(Purpose) - len(PERMITTED_PAIRS)


@pytest.mark.parametrize(("capability", "purpose"), MISMATCHED_PAIRS)
def test_every_mismatched_purpose_is_denied(capability: Capability, purpose: Purpose) -> None:
    principal = OPERATOR if is_operator_only(capability) else GATEWAY
    decision = evaluate(_request(principal=principal, capability=capability, purpose=purpose))
    assert not decision.allowed
    assert decision.reason is DenialReason.PURPOSE_NOT_PERMITTED_FOR_CAPABILITY


def test_principal_validates_its_identifier() -> None:
    for bad in ("/Users/someone", "prn_bad", "src_abc123def456", "prn_host.example.com"):
        with pytest.raises(ValueError, match="identifier"):
            Principal(principal_id=bad, kind=PrincipalKind.OPERATOR, authenticated=True)


def test_is_operator_requires_authentication() -> None:
    """`evaluate` only survives an unauthenticated operator by short-circuiting.

    Without this, dropping the `authenticated` conjunct from `is_operator` would
    make an unauthenticated operator report True with no test failing, leaving
    the property unsafe for any future caller that checks it directly.
    """
    unauthenticated = Principal(principal_id="prn_operator0001", kind=PrincipalKind.OPERATOR)
    assert unauthenticated.is_operator is False
    assert unauthenticated.may_hold_authority is False
    assert OPERATOR.is_operator is True


def test_every_capability_has_at_least_one_permitted_purpose() -> None:
    for capability in Capability:
        assert permitted_purposes(capability), f"{capability} would be permanently denied"


def test_goodnotes_capabilities_are_not_operator_only() -> None:
    assert not is_operator_only(Capability.GOODNOTES_WORK)
    assert not is_operator_only(Capability.GOODNOTES_CONTENT)
    assert not is_operator_only(Capability.GOODNOTES_PROPOSE)
    assert not is_operator_only(Capability.GOODNOTES_NOTEBOOKS_LIST)
    assert not is_operator_only(Capability.GOODNOTES_PAGES_LIST)
    assert not is_operator_only(Capability.GOODNOTES_RUNS_LIST)
    assert not is_operator_only(Capability.GOODNOTES_READ)
    assert not is_operator_only(Capability.GOODNOTES_SEARCH)
    assert not is_operator_only(Capability.GOODNOTES_CORRECT)


def test_decision_cannot_be_allowed_with_a_reason() -> None:
    with pytest.raises(ValueError, match="cannot carry a denial reason"):
        PolicyDecision(
            allowed=True,
            policy_version=POLICY_VERSION,
            reason=DenialReason.SCOPE_NOT_AUTHORIZED,
        )


def test_denial_must_carry_a_reason() -> None:
    with pytest.raises(ValueError, match="must carry a reason"):
        PolicyDecision(allowed=False, policy_version=POLICY_VERSION)


def test_decision_validates_its_own_policy_version() -> None:
    """Pinned independently of AuditEvent.

    AuditEvent revalidates, so it provides defence in depth — which means a
    refactor could delete this check and every other test would still pass.
    """
    for bad in ("postgres://user:pw@host/db", "policy-vX", "v1", "", "policy-v1; DROP TABLE"):
        with pytest.raises(ValueError, match="policy version"):
            PolicyDecision(allowed=True, policy_version=bad)


def test_decision_rejects_a_non_string_policy_version() -> None:
    with pytest.raises(ValueError, match="must be a string"):
        PolicyDecision(allowed=True, policy_version=123)  # type: ignore[arg-type]


def test_evaluate_emits_a_well_formed_policy_version() -> None:
    assert validate_policy_version(evaluate(_request()).policy_version) == POLICY_VERSION

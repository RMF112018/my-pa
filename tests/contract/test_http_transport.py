"""Every capability over a socket, and nothing decided on the way.

Three claims, and they are different in kind.

**Reachability.** All one hundred and sixty-six handler-backed capabilities are
addressable over HTTP and answer. The six declared Run 01 names that have no
handler are separately required to return the canonical `501` problem rather
than a fabricated result. Fourteen of the handler-backed capabilities answer a
well-formed `501 unsupported` rather than a result — `_UNCOMPOSED_CAPABILITIES`,
the plane this harness does not switch on — and one, `tasks.bulk_confirm`,
answers a well-formed `404 not_found`, because a confirm names a preview this
harness never took.

**Verbatim.** The bytes a caller receives are the bytes the envelope serialised
itself to — asserted as byte equality against the envelope the application
actually returned for that request, captured as it was returned. Running the
request a second time and comparing would have been weaker *and* wrong: a
correlation identifier is issued per invocation, and `sources.enroll` answers a
repeat of the same idempotency key with `created: false`, correctly. Recording
the one answer removes both problems and strengthens the claim from "equal after
the fields that differ are removed" to "the same bytes".

**Normalisation is the one validation path.** `normalize` is asserted to build
exactly the pair a hand-written command produces, per capability. This is the
half of `SPEC-AC-001` that HTTP can carry alone; the other half arrives with the
MCP adapter, which calls the same function.

The malformed-input section is separate and states its own rule: a request the
transport could not read is refused as `invalid_request`, with a status HTTP
already has a meaning for, and with nothing of the failure in the body.
"""

from __future__ import annotations

import json
from base64 import b64encode
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from tests.communications_reads_samples import (
    COMMUNICATIONS_READ_CAPABILITIES,
    communications_commands,
    communications_payloads,
)
from tests.communications_status_override_samples import (
    STATUS_OVERRIDE_CAPABILITIES,
    status_override_commands,
    status_override_payloads,
)
from tests.conftest import (
    DEFAULT_LIMITS,
    WHEN,
    FakeCommitmentManagementUnitOfWork,
    FakeConstraintManagementUnitOfWork,
    FakeProviders,
    FakeTaskManagementUnitOfWork,
    FakeUnitOfWork,
    InMemoryReportContentStore,
    Scene,
    World,
    _ConstraintReads,
    build_service,
    metadata_for,
    operator,
    seed_gsqs_b0_workflow,
    staged_capture,
    staged_commitment,
    staged_continuity_project,
    staged_general_report,
    staged_goodnotes_raster,
    staged_goodnotes_work,
    staged_managed_document,
    staged_review_case,
    staged_search,
    staged_task,
)
from tests.contract.test_transport_parity import (
    ENTITY_EMAIL,
    staged_affiliation,
    staged_archived_entity,
    staged_assignment,
    staged_child_records,
    staged_communication_method,
    staged_edge,
    staged_entities,
    staged_entity_address,
    staged_entity_name,
    staged_mention,
    staged_participation,
    staged_project_entity,
)
from tests.file_publication_samples import (
    FILE_PUBLICATION_CAPABILITIES,
    publication_commands,
    publication_payloads,
)
from tests.files_workspace_samples import (
    FILES_WORKSPACE_CAPABILITIES,
    files_commands,
    files_payloads,
)
from tests.meeting_context_samples import (
    MEETING_CONTEXT_CAPABILITIES,
    meeting_context_commands,
    meeting_context_payloads,
)
from tests.meeting_record_samples import (
    MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD,
    meeting_record_commands,
    meeting_record_payloads,
)
from tests.notebook_reads_samples import (
    NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD,
    notebook_reads_commands,
    notebook_reads_payloads,
)
from tests.prep_samples import (
    PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD,
    PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD,
    PREP_REVIEW_UNMAPPED_ON_EMPTY_WORLD,
    prep_commands,
    prep_payloads,
    prep_plan_id,
    stage_prep_plan,
)
from tests.project_reports_reads_samples import (
    PROJECT_REPORTS_READ_CAPABILITIES,
    project_reports_commands,
    project_reports_payloads,
)
from tests.schedule_p6_samples import (
    SCHEDULE_P6_CAPABILITIES,
    schedule_p6_commands,
    schedule_p6_payloads,
)
from tests.schedule_scenario_samples import (
    SCHEDULE_SCENARIO_CAPABILITIES,
    scenario_commands,
    scenario_payloads,
)
from tests.semantic_search_samples import (
    ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD,
    PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD,
    SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD,
    semantic_search_commands,
    semantic_search_payloads,
)
from tests.standup_signals_samples import (
    STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD,
    standup_signals_commands,
    standup_signals_payloads,
)
from tests.wire import Wire, serve

from my_pa.adapters.http import create_http_app
from my_pa.adapters.http.app import _STATUS
from my_pa.adapters.normalization import MAX_REQUEST_BYTES, normalize
from my_pa.application.commands import (
    AbortReportTransfer,
    AcknowledgeConstraintSync,
    AddEntityAddress,
    AddEntityAlias,
    AddEntityCommunicationMethod,
    AddEntityName,
    AddIssueMembership,
    AddIssueProjectLink,
    AppendReportTransfer,
    ApplyConstraintSync,
    ArchiveCapture,
    ArchiveEntity,
    ArchiveGeneralReport,
    ArchiveManagedDocument,
    ArchiveRelationshipMemory,
    AssertRecordAssociation,
    BeginIntelligenceCycle,
    BeginReportTransfer,
    BindConstraintExternalRefs,
    BindEntityIdentifier,
    BindMeetingProvider,
    BulkConfirmTasks,
    BulkPreviewTasks,
    CheckpointKnowledgeDiscovery,
    CloseCommitment,
    CloseConstraint,
    CloseConstraintWithFollowUp,
    CloseIssue,
    CloseProject,
    Command,
    CommitIntelligenceArtifact,
    CompleteGoodNotesPull,
    ConfigureProjectControls,
    ConfirmIssueMembership,
    ConfirmIssueProjectLink,
    ConfirmRecordAssociation,
    ContestRecordAssociation,
    CorrectGoodNotes,
    CorrectIssueHandoff,
    CorrectIssueMembership,
    CorrectRecordAssociation,
    CreateCapture,
    CreateCommitment,
    CreateConstraintCategory,
    CreateConstraintDraft,
    CreateEntity,
    CreateEntityAffiliation,
    CreateEntityAssignment,
    CreateEntityParticipation,
    CreateEntityProposal,
    CreateEntityRelationship,
    CreateIssue,
    CreateIssueWorkCommitment,
    CreateIssueWorkTask,
    CreateKnowledgeAssertion,
    CreateManagedDocument,
    CreateMeeting,
    CreateProject,
    CreatePublishedConstraint,
    CreateRelationshipMemory,
    CreateReportType,
    CreateSituation,
    CreateTask,
    CreateTaskComment,
    DeactivateConstraintCategory,
    DecideReviewCase,
    DeleteGeneralReport,
    EndEntityAffiliation,
    EndEntityAssignment,
    EndEntityParticipation,
    EndEntityRelationship,
    EndIssueMembership,
    EndIssueProjectLink,
    EndRecordAssociation,
    EnrollSource,
    FetchSource,
    FinalizeReportTransfer,
    GetCanvasWorkspace,
    GetCapabilities,
    GetCommitmentHistory,
    GetCorpusCoverage,
    GetEntity,
    GetEntityContext,
    GetEntityGraph,
    GetEntityIdentityHistory,
    GetEntityProfile,
    GetEntityRelationships,
    GetGeneralReportHistory,
    GetGoodNotesContent,
    GetGoodNotesPullStatus,
    GetGoodNotesWork,
    GetGsqsB0Status,
    GetKnowledgeAssertionHistory,
    GetLatestIntelligenceArtifact,
    GetPulse,
    GetRecordEventProvenance,
    GetRelationshipMemory,
    GetRelationshipMemoryHistory,
    GetReportRetention,
    GetSourceMetadata,
    GetSourceStatus,
    GetTaskHistory,
    ImportSchedulePublication,
    ListCaptures,
    ListCommitments,
    ListCommitmentsV2,
    ListConstraintCategories,
    ListConstraintExternalRefs,
    ListConstraints,
    ListConstraintSignals,
    ListConstraintSyncConflicts,
    ListEntityAddresses,
    ListEntityAliases,
    ListEntityAssignments,
    ListEntityCommunicationMethods,
    ListEntityIdentifiers,
    ListEntityNames,
    ListEntityObservations,
    ListEntityParticipations,
    ListGoodNotesNotebooks,
    ListGoodNotesPages,
    ListGoodNotesRuns,
    ListIntelligenceArtifacts,
    ListIssueHandoffs,
    ListIssues,
    ListKnowledgeAssertions,
    ListManagedDocuments,
    ListMeetingNoteVersions,
    ListMeetings,
    ListPortfolioConstraints,
    ListProjects,
    ListRecordEvents,
    ListRelationshipMemories,
    ListReportTypes,
    ListReviewCases,
    ListScheduleActivities,
    ListScheduleChanges,
    ListSchedulePublications,
    ListScheduleSeries,
    ListSituations,
    ListSources,
    ListTaskComments,
    ListTasks,
    ListUnresolvedMentions,
    MergeEntities,
    ObserveEntityMention,
    PlaceReportHold,
    PlanLineageBackfill,
    PrepareContext,
    PreviewConstraintSync,
    PreviewEntityMerge,
    PreviewEntitySplit,
    ProposeRelationshipMemory,
    PublishConstraint,
    PublishGeneralReport,
    PullGoodNotesWork,
    PutCanvasWorkspace,
    ReadCapture,
    ReadCommitment,
    ReadCommitmentV2,
    ReadConstraint,
    ReadConstraintHistory,
    ReadConstraintOverview,
    ReadConstraintSyncDelta,
    ReadConstraintSyncState,
    ReadGoodNotes,
    ReadIntelligenceArtifact,
    ReadIssue,
    ReadIssueClosureReadiness,
    ReadIssueHistory,
    ReadIssueTimeline,
    ReadKnowledge,
    ReadKnowledgeAssertion,
    ReadManagedDocument,
    ReadMeeting,
    ReadMeetingNoteVersion,
    ReadPortfolioConstraintOverview,
    ReadProgramOverview,
    ReadProject,
    ReadProjectControlsStatus,
    ReadRecordAssociationHistory,
    ReadRecordLineage,
    ReadRelatedRecords,
    ReadReportManifest,
    ReadReportTransferChunk,
    ReadScheduleActivityHistory,
    ReadSchedulePublication,
    ReadTask,
    ReconcileMeetingProviders,
    RecordContextFeedback,
    RecordIntelligenceRunState,
    RecordIssueHandoff,
    RecordTask,
    ReinstateRecordAssociation,
    ReleaseReportHold,
    ReopenConstraint,
    ReopenIssue,
    ReorderConstraintCategories,
    ReportLineageBackfill,
    Representation,
    ResolveConstraintExternalRefs,
    ResolveConstraintSyncConflict,
    ResolveEntity,
    ResolveIntelligenceSet,
    ResolveProgramMembers,
    ResolveUnresolvedMention,
    RestoreCapture,
    RestoreEntity,
    RestoreGeneralReport,
    RestoreManagedDocument,
    RestoreRelationshipMemory,
    RetireEntityAddress,
    RetireEntityAlias,
    RetireEntityCommunicationMethod,
    RetireEntityIdentifier,
    RetireEntityName,
    RevealKnowledgeAssertion,
    RevealSubject,
    ReviewConstraintSignals,
    ReviewMeetingProviders,
    ReviseCapture,
    ReviseEntityAddress,
    ReviseEntityAffiliation,
    ReviseEntityAssignment,
    ReviseEntityCommunicationMethod,
    ReviseEntityParticipation,
    ReviseEntityRelationship,
    ReviseManagedDocument,
    ReviseRelationshipMemory,
    SearchCaptures,
    SearchCommitments,
    SearchCommitmentsV2,
    SearchConstraints,
    SearchEntities,
    SearchGoodNotes,
    SearchIntelligenceArtifacts,
    SearchKnowledge,
    SearchKnowledgeAssertions,
    SearchMeetings,
    SearchPortfolioConstraints,
    SearchRelationshipMemories,
    SearchTasks,
    SetReportRetention,
    SplitEntity,
    StartGsqsB0,
    SubmitGoodNotesProposal,
    SubmitKnowledgeAssertion,
    SupersedeEntityAlias,
    SupersedeEntityIdentifier,
    SupersedeEntityName,
    TransitionConstraint,
    TransitionTask,
    UnbindConstraintExternalRef,
    UpdateCommitment,
    UpdateConstraint,
    UpdateConstraintCategory,
    UpdateEntity,
    UpdateGeneralReport,
    UpdateIssue,
    UpdateMeeting,
    UpdateMeetingSeries,
    UpdateProject,
    UpdateTask,
    VoidConstraint,
    WaitingOn,
    WaitingOnV2,
)
from my_pa.application.intelligence import begin_cycle, commit_artifact
from my_pa.application.producer_origin import ProducerOriginRegistry
from my_pa.application.service import _HANDLERS, ApplicationService
from my_pa.contracts.ports import KnowledgeRecord, ReportContentNamespace, WorkCursorError
from my_pa.contracts.v1.envelope import RequestMetadata, ResponseEnvelope
from my_pa.contracts.v1.errors import ErrorCode, ProblemDetail
from my_pa.domain.capture.review import Disposition
from my_pa.domain.common.identifiers import IdKind, make_identifier
from my_pa.domain.common.provenance import Provenance
from my_pa.domain.context.preference import ContextPreferenceAction
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.operator_surface import OperatorSurface
from my_pa.domain.identity.principal import Principal
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.intelligence.catalog import (
    CYCLE_MORNING_INTELLIGENCE,
    ArtifactKind,
    ArtifactState,
    FocusAreaId,
    IntelligenceStage,
    ProducerRunState,
    ResolverSetId,
    SourceLaneId,
)
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeCheckpointKind,
    KnowledgeSubjectKind,
)
from my_pa.domain.project_controls.constraint import ConstraintLifecycleState
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.project_controls.sync import (
    ConstraintSyncResolution,
    NormalizedExternalConstraintRow,
)
from my_pa.domain.relationship.authoring import CallerNamespace
from my_pa.domain.relationship.entity import (
    AddressTypeCode,
    AffiliationTypeCode,
    AliasState,
    AliasType,
    AssignmentType,
    CommunicationMethodTypeCode,
    CommunicationUsageContextCode,
    EntityRelationshipType,
    EntityStatus,
    EntityType,
    IdentifierState,
    NameTypeCode,
    ParticipationStatusCode,
    RoleBasisCode,
    StakeholderClassCode,
    StakeholderSideCode,
)
from my_pa.domain.relationship.governance import (
    ObservationAuthority,
    ObservationKind,
    ResolutionDisposition,
)
from my_pa.domain.relationship.memory import MemoryKind, MemoryLifecycle
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.situation.continuity import (
    CommitmentDirection,
    CommitmentState,
    CommitmentWorkView,
    ContinuityEvidenceState,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.domain.task.lifecycle import (
    TaskArchiveMode,
    TaskLifecycleState,
    TaskPriority,
    TaskWorkView,
)

HANDLER_CAPABILITIES = tuple(capability for capability in Capability if capability in _HANDLERS)

_UNIMPLEMENTED_CAPABILITIES: frozenset[Capability] = frozenset(
    # `PC-CM-RUN01-WP07` wired `constraints.create_published`, which was the
    # last declared name without a handler, so this set is empty. It stays a
    # set, and the rules below stay written against it, because that is the
    # shape a future package needs to declare a name ahead of wiring it.
)

#: The nine `relationship_memory.` names, which are implemented and are refused
#: here for a different reason: `RecordingService` below leaves
#: `relationship_memory_enabled` off, so
#: `ApplicationService._relationship_memory_plane` refuses each of them at the
#: composition floor. A build that turns it on answers them — `FakeUnitOfWork`
#: does carry the repository, and `tests/contract/test_transport_parity.py`
#: reads a staged memory through it over all three transports. Recorded apart
#: from `_UNIMPLEMENTED_CAPABILITIES` rather than folded into it, because
#: "nobody wrote it" and "this process did not turn it on" are different facts
#: and only one of them is about the plane's code.
#: `tests/contract/test_relationship_memory_capabilities.py` is where the
#: plane's answers are proved, against a real database.
#:
#: Reachability for these eight means what it means for every other name here:
#: the name is addressable, the request reaches the handler, and the refusal
#: comes back as this contract's own envelope rather than as a stack trace.
_UNCOMPOSED_CAPABILITIES = frozenset(
    {
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        Capability.RELATIONSHIP_MEMORY_HISTORY,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        # The producer path on that plane (`WP-RI-B-05`), withheld by the same
        # switch and for the same reason.
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        # `WP-RI-B-06`'s two, withheld by a *third* switch:
        # `RecordingService` leaves `relationship_identity_correction_enabled`
        # unset, so `_identity_correction_plane` refuses both at the composition
        # floor. Recorded here rather than in `_UNIMPLEMENTED_CAPABILITIES` for
        # the reason the eight above are: they are implemented, and this process
        # did not turn them on. A build that does cannot answer them against this
        # `World` either -- `_Entities` implements none of the sixteen
        # identity-correction port methods, and a fake that approximated a
        # governed merge would let this suite prove something the server does not
        # do. `tests/database/test_identity_correction_merge.py` is where the
        # merge is proved, against a real server.
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        # The pull plane is independently disabled by default. This in-memory
        # transport fixture has neither its repository nor an authenticated
        # remote client, so these pull-plane names are reachable but unavailable at
        # the composition floor.
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
        # KLP-WP-03: the Knowledge Assertion plane, withheld by its own default-off
        # switch; this `World` has no Knowledge repository. The plane is proved
        # against a real server in `tests/database/test_knowledge_*`.
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04: the discovery pair, on the same switch.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # KLP-WP-05: provenance, on the same switch.
        Capability.RECORD_EVENTS_PROVENANCE,
        # Record lineage S1: the Issue plane, behind `MY_PA_LINEAGE_ENABLED` (off here).
        Capability.ISSUES_CREATE,
        Capability.ISSUES_READ,
        Capability.ISSUES_LIST,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        # Record lineage S1: memberships, associations, the reverse read and note
        # history, behind the same switch.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        Capability.RECORDS_LINEAGE,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.MEETINGS_NOTES_READ_VERSION,
        # Record lineage S2, behind the same switch.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.ISSUES_CLOSURE_READINESS,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_HANDOFFS_LIST,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3, behind the same switch.
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.RECORDS_ASSOCIATIONS_HISTORY,
        Capability.ISSUES_HISTORY,
        Capability.ISSUES_TIMELINE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage S4, behind the same switch and its own sub-switch.
        Capability.PROGRAMS_MEMBERS_RESOLVE,
        Capability.PROGRAMS_OVERVIEW,
        Capability.COMMITMENTS_V2_READ,
        Capability.COMMITMENTS_V2_LIST,
        Capability.COMMITMENTS_V2_SEARCH,
        Capability.COMMITMENTS_V2_WAITING_ON,
        Capability.REPORTS_MANIFEST,
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        Capability.RECORDS_LINEAGE_RELATED,
        # CPM Workbench S5b-2: the Schedule plane, behind `MY_PA_SCHEDULE_ENABLED`.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
        # Schedule Scenarios S6-3: the 26 plane names (scopeless, plane switch off).
        *SCHEDULE_SCENARIO_CAPABILITIES,
        # Files workspace WP5: the 17 `files.*` names (no workspace root here).
        *FILES_WORKSPACE_CAPABILITIES,
        # BWFP WP6: the 6 publication names (scopeless, switch off).
        *FILE_PUBLICATION_CAPABILITIES,
        # Communications intelligence WP4-S5: the 3 reads (scopeless, read switch off).
        *COMMUNICATIONS_READ_CAPABILITIES,
        # P6 XER import S7-4a: the 7 P6 names (scopeless, P6 switch off).
        *SCHEDULE_P6_CAPABILITIES,
        # Project-report reads WP4P-S4: the 5 reads (scopeless, read switch off).
        *PROJECT_REPORTS_READ_CAPABILITIES,
        # Meeting context WP5-S5: the one read (scopeless, communications switch off).
        *MEETING_CONTEXT_CAPABILITIES,
        *STATUS_OVERRIDE_CAPABILITIES,
        # Reports Modernization WP06 T14: the 4 transfer uploads need a report
        # content store and the transfer staging; this harness composes neither.
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
    }
)

#: Handler-backed capabilities this harness expects the application to refuse
#: at its composition floor. Handler-unwired names are refused by HTTP before
#: application invocation and are proved separately below.
_UNSUPPORTED_CAPABILITIES = _UNCOMPOSED_CAPABILITIES
_NOT_FOUND_ON_EMPTY_WORLD = frozenset(
    {
        Capability.TASKS_BULK_CONFIRM,
        # PREPLOOP WP4: no record-ready run and no lease in an empty world.
        *PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD,
        # PREPLOOP WP5: no settled run and no lesson in an empty world.
        *PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD,
        # WP-ELR-2a: no entity in an empty world.
        *ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD,
        # WP-PDI-3: no project-document registration in an empty world.
        *PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD,
    }
)
#: PREPLOOP WP4 corrective cycle 1 (B-6): this harness's caller is no reviewer
#: platform, so a lease is `409` `platform_unmapped`.
_UNMAPPED_REVIEWER = PREP_REVIEW_UNMAPPED_ON_EMPTY_WORLD
_SYNTHETIC_NOTEBOOK_ID = "gnnb_" + "a" * 24
_SYNTHETIC_OCCURRENCE_ID = "gnocc_" + "b" * 24

#: The memory the payload table and the command table below both name. Derived
#: from a fixed suffix rather than minted, because the two tables are compared
#: to each other and one that minted a fresh identifier on every call would be
#: comparing two different requests. Nothing is stored under it and nothing here
#: needs anything to be: the build refuses the eight at the composition floor
#: (see `_UNCOMPOSED_CAPABILITIES`), and what these payloads have to do is build
#: the command so `normalize` has a real pair to be compared against a
#: hand-written one.
MEMORY_ID = make_identifier(IdKind.RELATIONSHIP_MEMORY, "httpwire01httpwire01")


def a_permitted_purpose(capability: Capability) -> Purpose:
    """One purpose the domain permits for `capability`, derived from the rule."""
    return sorted(permitted_purposes(capability))[0]


def staged_record(scene: Scene) -> KnowledgeRecord:
    """One stored record, so `knowledge.read` has something to answer with."""
    record = KnowledgeRecord(
        knowledge_id=issue_identifier(IdKind.KNOWLEDGE),
        enrollment_id=scene.enrollment.enrollment_id,
        media_type="text/markdown",
        text="quarterly revenue review",
        is_truncated=False,
        provenance=Provenance(
            source_id=scene.source.source_id,
            source_object_id=scene.markdown.source_object_id,
            version_id=scene.markdown.version_id,
            extractor="my_pa.text",
            extractor_version="1",
            observed_at=datetime(2026, 8, 1, tzinfo=UTC),
            processed_at=datetime(2026, 8, 1, 1, tzinfo=UTC),
        ),
    )
    scene.world.records[(scene.enrollment.enrollment_id, record.knowledge_id)] = record
    return record


def payloads_for(scene: Scene, record: KnowledgeRecord) -> dict[Capability, dict[str, Any]]:
    """One well-formed JSON payload per capability, all inside `scene`'s scope.

    The capture payloads name no source and no enrollment, because a capture
    belongs to neither. One is staged first so that `capture.revise` and
    `capture.read` have a chain to append to and to read back.
    """
    capture = staged_capture(scene)
    review_case = staged_review_case(scene, capture)
    document = staged_managed_document(scene)
    task = staged_task(scene)
    project = staged_continuity_project(scene)
    update_project = staged_continuity_project(scene, name="a synthetic update project")
    close_project = staged_continuity_project(scene, name="a synthetic close project")
    commitment = staged_commitment(scene)
    work = staged_goodnotes_work(scene)
    raster = staged_goodnotes_raster(scene)
    gsqs_run_id = str(seed_gsqs_b0_workflow(idempotency_key="http-gsqs-start")["run_id"])
    at = datetime(2026, 8, 2, 11, tzinfo=UTC)
    cycle_admission = begin_cycle(
        scene.world.intelligence,
        principal_id=scene.principal.principal_id,
        cycle_id=CYCLE_MORNING_INTELLIGENCE,
        business_date=date(2026, 8, 20),
        idempotency_key="http-cycle-setup",
        at=at,
        automation_platform=None,
        external_orchestration_id=None,
    )
    assert cycle_admission.cycle is not None
    cycle_run_id = cycle_admission.cycle.cycle_run_id
    collector_admission = commit_artifact(
        scene.world.intelligence,
        principal_id=scene.principal.principal_id,
        cycle_run_id=cycle_run_id,
        stage=IntelligenceStage.COLLECTOR,
        artifact_kind=ArtifactKind.COLLECTOR_CANDIDATES,
        focus_area_id=FocusAreaId.COMMUNICATIONS,
        source_lane=None,
        producer_task_id="http-setup-collector",
        producer_task_name="HTTP setup collector",
        automation_platform="abacus_chatllm",
        automation_run_id=None,
        report_date=date(2026, 8, 20),
        title="HTTP setup collector",
        body_markdown="synthetic collector",
        artifact_state=ArtifactState.FINAL,
        schema_version="1",
        idempotency_key="http-setup-collector",
        at=at,
    )
    assert collector_admission.artifact is not None
    report_id = collector_admission.artifact.artifact_id
    person, organization = staged_entities(scene)
    project_entity = staged_project_entity(scene)
    identifier_id, alias_id = staged_child_records(scene)
    archived = staged_archived_entity(scene)
    # One staged record per directed write: this table is driven in one pass
    # over one scene, and a revise takes a record to version two, so a revise
    # and an end naming one row would leave the second meeting a stale
    # expectation.
    revise_assignment = staged_assignment(scene, "HTTP Revise Role")
    end_assignment = staged_assignment(scene, "HTTP End Role")
    # One staged name per record-family write that needs an existing row, of a
    # type of its own -- `staged_entity_name` states why the type is what makes
    # two staged names two rows.
    supersede_name = staged_entity_name(scene, NameTypeCode.LEGAL)
    retire_name = staged_entity_name(scene, NameTypeCode.OPERATING)
    revise_address = staged_entity_address(scene, AddressTypeCode.BUSINESS)
    retire_address = staged_entity_address(scene, AddressTypeCode.MAILING)
    revise_channel = staged_communication_method(scene, CommunicationUsageContextCode.CORPORATE)
    retire_channel = staged_communication_method(scene, CommunicationUsageContextCode.OFFICE)
    revise_participation = staged_participation(scene, "consultant")
    end_participation = staged_participation(scene, "supplier")
    revise_affiliation = staged_affiliation(scene, "HTTP Principal")
    end_affiliation = staged_affiliation(scene, "HTTP Associate")
    revise_edge = staged_edge(scene, EntityRelationshipType.CONSULTANT_TO)
    end_edge = staged_edge(scene, EntityRelationshipType.REPRESENTS)
    return {
        Capability.CAPABILITIES_GET: {},
        Capability.SOURCES_LIST: {"source_id": scene.source.source_id},
        Capability.SOURCES_METADATA: {
            "source_id": scene.source.source_id,
            "source_object_id": scene.markdown.source_object_id,
        },
        Capability.SOURCES_FETCH: {
            "source_id": scene.source.source_id,
            "source_object_id": scene.markdown.source_object_id,
            "representation": "normalized_text",
        },
        Capability.SOURCES_STATUS: {"source_id": scene.source.source_id},
        Capability.SOURCES_ENROLL: {
            "source_id": scene.source.source_id,
            "media_types": ["text/markdown"],
            "idempotency_key": "http-probe-0001",
            "object_ids": [scene.markdown.source_object_id],
        },
        Capability.KNOWLEDGE_SEARCH: {
            "enrollment_id": scene.enrollment.enrollment_id,
            "query": "revenue",
        },
        Capability.KNOWLEDGE_READ: {
            "knowledge_id": record.knowledge_id,
            "enrollment_id": scene.enrollment.enrollment_id,
        },
        Capability.CAPTURE_CREATE: {
            "text": "a synthetic note",
            "idempotency_key": "http-capture-0001",
        },
        Capability.CAPTURE_REVISE: {
            "capture_id": capture.capture_id,
            "text": "a synthetic note, revised",
            "idempotency_key": "http-capture-revise-0001",
        },
        Capability.CAPTURE_READ: {"capture_id": capture.capture_id},
        Capability.CAPTURE_LIST: {},
        Capability.CAPTURE_SEARCH: {"query": "synthetic"},
        # Restore precedes archive so a full-matrix walk shares one active root:
        # restore at revision 0 is a receipted no-op, and archive still expects 0.
        Capability.CAPTURE_RESTORE: {
            "capture_id": capture.capture_id,
            "expected_lifecycle_revision": 0,
            "idempotency_key": "http-capture-restore-0001",
            "reason": "Synthetic lifecycle withdrawal",
        },
        Capability.CAPTURE_ARCHIVE: {
            "capture_id": capture.capture_id,
            "expected_lifecycle_revision": 0,
            "idempotency_key": "http-capture-archive-0001",
            "reason": "Synthetic lifecycle withdrawal",
        },
        Capability.KNOWLEDGE_REVEAL: {"subject_id": capture.capture_id},
        Capability.REVIEW_LIST: {},
        Capability.CONTINUITY_PULSE: {},
        Capability.CONTINUITY_SITUATIONS: {},
        Capability.CONTINUITY_PROJECTS: {},
        Capability.CONTINUITY_PROJECTS_READ: {"project_id": project.project_id},
        Capability.CONTINUITY_PROJECTS_CREATE: {
            "name": "HTTP authoring project",
            "idempotency_key": "http-project-0001",
        },
        Capability.CONTINUITY_PROJECTS_UPDATE: {
            "project_id": update_project.project_id,
            "expected_version": update_project.version,
            "idempotency_key": "http-project-update-0001",
            "name": "HTTP updated project",
        },
        Capability.CONTINUITY_PROJECTS_CLOSE: {
            "project_id": close_project.project_id,
            "expected_version": close_project.version,
            "idempotency_key": "http-project-close-0001",
        },
        Capability.CONTINUITY_SITUATIONS_CREATE: {
            "title": "HTTP authoring situation",
            "idempotency_key": "http-situation-0001",
        },
        Capability.CONTINUITY_TASKS_CREATE: {
            "title": "HTTP authoring task",
            "idempotency_key": "http-task-0001",
        },
        # The corpus answer takes no payload: its subject is the acting
        # Principal, which no request may state.
        Capability.KNOWLEDGE_COVERAGE: {},
        Capability.REVIEW_DECIDE: {
            "review_case_id": review_case.review_case_id,
            "expected_review_version": 0,
            "disposition": "reject",
        },
        # The managed-document plane (WP-28). `document` is staged before the
        # world is copied per transport, so all three see the same stored chain
        # and a revise is the same revise everywhere. `content` is base64 on the
        # wire — JSON has no byte string — and no payload here carries a
        # `principal_id`, because the commands have no such field: the partition
        # comes from the authorization and cannot be stated.
        Capability.DOCUMENTS_CREATE: {
            "title": "Synthetic parity document",
            "media_type": "text/markdown",
            "content": b64encode(b"# Synthetic parity document").decode("ascii"),
            "idempotency_key": "parity-document-0001",
        },
        Capability.DOCUMENTS_REVISE: {
            "document_id": document.document_id,
            "expected_version_number": document.version_number,
            "title": "Synthetic parity document, revised",
            "media_type": "text/markdown",
            "content": b64encode(b"# Synthetic parity document, revised").decode("ascii"),
            "idempotency_key": "parity-document-revise-0001",
        },
        Capability.DOCUMENTS_READ: {
            "document_id": document.document_id,
            "version_id": document.version_id,
            "include_bytes": True,
        },
        Capability.DOCUMENTS_LIST: {"limit": 10, "include_archived": True},
        Capability.DOCUMENTS_ARCHIVE: {"document_id": document.document_id},
        Capability.DOCUMENTS_RESTORE: {"document_id": document.document_id},
        # The task-management plane (WP-TM-01..05). `task`/`commitment` are
        # staged before the world is copied per transport, so all three see the
        # same stored rows and a read is the same read everywhere.
        Capability.TASKS_READ: {"task_id": task.task_id},
        Capability.TASKS_LIST: {},
        Capability.TASKS_SEARCH: {"query": "synthetic"},
        Capability.TASKS_HISTORY: {"task_id": task.task_id},
        Capability.TASKS_CREATE: {
            "title": "HTTP task-plane task",
            "origin_evidence_ref": "cap_origin0001origin0001",
            "idempotency_key": "http-task-create-0001",
        },
        Capability.TASKS_UPDATE: {
            "task_id": task.task_id,
            "expected_version": task.version,
            "idempotency_key": "http-task-update-0001",
            "title": "HTTP task-plane task, revised",
        },
        Capability.TASKS_TRANSITION: {
            "task_id": task.task_id,
            "to_state": "in_progress",
            "expected_version": task.version,
            "idempotency_key": "http-task-transition-0001",
        },
        Capability.TASKS_BULK_PREVIEW: {
            "mutations": [
                {
                    "kind": "update",
                    "task_id": task.task_id,
                    "expected_version": task.version,
                    "values": {"title": "HTTP task-plane task, bulk-previewed"},
                    "clear_fields": [],
                }
            ],
            "idempotency_key": "http-task-bulk-preview-op-0001",
        },
        Capability.TASKS_BULK_CONFIRM: {
            "bulk_operation_id": issue_identifier(IdKind.BULK_OPERATION),
            "idempotency_key": "http-task-bulk-confirm-0001",
            "mutations": [
                {
                    "kind": "update",
                    "task_id": task.task_id,
                    "expected_version": task.version,
                    "values": {"title": "HTTP task-plane task, bulk-previewed"},
                    "clear_fields": [],
                }
            ],
        },
        Capability.TASKS_COMMENTS_LIST: {"task_id": task.task_id},
        Capability.TASKS_COMMENTS_CREATE: {
            "task_id": task.task_id,
            "body": "HTTP task-plane comment",
            "idempotency_key": "http-task-comment-create-0001",
        },
        Capability.COMMITMENTS_READ: {"commitment_id": commitment.commitment_id},
        Capability.COMMITMENTS_LIST: {},
        Capability.COMMITMENTS_SEARCH: {"query": "synthetic"},
        Capability.COMMITMENTS_HISTORY: {"commitment_id": commitment.commitment_id},
        Capability.COMMITMENTS_WAITING_ON: {},
        Capability.COMMITMENTS_CREATE: {
            "counterparty_entity_id": commitment.counterparty_entity_id,
            "direction": "owed_by_principal",
            "summary": "HTTP commitment-plane commitment",
            "origin_evidence_ref": "cap_origin0001origin0001",
            "idempotency_key": "http-commitment-create-0001",
        },
        Capability.COMMITMENTS_CLOSE: {
            "commitment_id": commitment.commitment_id,
            "expected_version": commitment.version,
            "closure_evidence_ref": "cap_origin0001origin0001",
            "idempotency_key": "http-commitment-close-0001",
        },
        Capability.COMMITMENTS_UPDATE: {
            "commitment_id": commitment.commitment_id,
            "expected_version": commitment.version,
            "idempotency_key": "http-commitment-update-0001",
            "summary": "HTTP commitment-plane commitment, revised",
        },
        Capability.CONTEXT_PREPARE: {"query": "revenue"},
        Capability.CONTEXT_FEEDBACK: {
            "action": "pin",
            "target_id": issue_identifier(IdKind.PROJECT),
            "idempotency_key": "http-feedback-0001",
        },
        Capability.GOODNOTES_WORK: {
            "run_id": work.run_id,
            "page_version_id": work.page_version_id,
        },
        Capability.GOODNOTES_CONTENT: {
            "run_id": raster.run_id,
            "page_version_id": raster.page_version_id,
            "content_sha256": work.content_sha256,
        },
        Capability.GOODNOTES_PROPOSE: {
            "run_id": work.run_id,
            "page_version_id": work.page_version_id,
            "content_sha256": work.content_sha256,
            "schema_version": "note-unit.v1",
            "analyzer_name": "synthetic",
            "analyzer_version": "1",
            "idempotency_key": "http-goodnotes-propose-0001",
            "segments": [
                {
                    "kind": "NOTE_UNIT",
                    "geometry": {
                        "x_min": 0.1,
                        "y_min": 0.1,
                        "width": 0.2,
                        "height": 0.2,
                    },
                    "transcription": "synthetic note",
                    "primary_class": "MEETING",
                }
            ],
        },
        Capability.GOODNOTES_PULL: {"batch_size": 1},
        Capability.GOODNOTES_COMPLETE: {"assignment_ids": ["a" * 64]},
        Capability.GOODNOTES_STATUS: {},
        Capability.GOODNOTES_NOTEBOOKS_LIST: {},
        Capability.GOODNOTES_PAGES_LIST: {"notebook_id": _SYNTHETIC_NOTEBOOK_ID},
        Capability.GOODNOTES_RUNS_LIST: {},
        Capability.GOODNOTES_READ: {
            "run_id": work.run_id,
            "page_version_id": work.page_version_id,
        },
        Capability.GOODNOTES_SEARCH: {"query": "synthetic"},
        Capability.GOODNOTES_CORRECT: {
            "occurrence_id": _SYNTHETIC_OCCURRENCE_ID,
            "transcription": "synthetic correction",
        },
        Capability.GSQS_START: {
            "authorization_id": "synthetic-b0-commissioning",
            "campaign_class": "SYNTHETIC",
            "repetition": 1,
            "idempotency_key": "http-gsqs-start",
        },
        Capability.GSQS_STATUS: {"run_id": gsqs_run_id},
        Capability.REPORTS_BEGIN_CYCLE: {
            "cycle_id": CYCLE_MORNING_INTELLIGENCE,
            "business_date": "2026-08-20",
            "idempotency_key": "http-cycle-0001",
        },
        Capability.REPORTS_COMMIT: {
            "cycle_run_id": cycle_run_id,
            "stage": "collector",
            "artifact_kind": "collector_candidates",
            "focus_area_id": "communications",
            "producer_task_id": "http-collector",
            "producer_task_name": "HTTP Collector",
            "automation_platform": "abacus_chatllm",
            "report_date": "2026-08-20",
            "title": "HTTP collector",
            "body_markdown": "synthetic collector",
            "artifact_state": "final",
            "schema_version": "1",
            "idempotency_key": "http-report-commit-0001",
        },
        Capability.REPORTS_RECORD_RUN_STATE: {
            "cycle_run_id": cycle_run_id,
            "stage": "researcher",
            "artifact_kind": "research_context",
            "focus_area_id": "communications",
            "source_lane": "teams",
            "producer_task_id": "http-researcher",
            "producer_task_name": "HTTP Researcher",
            "automation_platform": "abacus_chatllm",
            "report_date": "2026-08-20",
            "state": "failed",
            "idempotency_key": "http-run-state-0001",
            "failure_code": "source_unavailable",
        },
        Capability.REPORTS_READ: {"report_id": report_id, "include_body": True},
        Capability.REPORTS_LATEST: {
            "cycle_run_id": cycle_run_id,
            "stage": "collector",
            "focus_area_id": "communications",
        },
        Capability.REPORTS_LIST: {"cycle_run_id": cycle_run_id, "page_size": 10},
        Capability.REPORTS_SEARCH: {
            "query": "synthetic",
            "cycle_run_id": cycle_run_id,
            "page_size": 10,
        },
        Capability.REPORTS_RESOLVE_SET: {
            "cycle_run_id": cycle_run_id,
            "set_id": "collectors",
        },
        Capability.REPORTS_TYPES_CREATE: {
            "artifact_kind": "http_weekly_digest",
            "stage": "reporter",
            "description": "A synthetic weekly digest report type.",
            "display_name": "HTTP weekly digest",
        },
        Capability.REPORTS_TYPES_LIST: {"stage": "reporter"},
        Capability.REPORTS_PUBLISH: {
            "title": "HTTP standalone report",
            "content": {"format": "markdown", "body": "# HTTP\n\nSynthetic body."},
            "idempotency_key": "http-publish",
        },
        # Reports Modernization WP03: a staged active report, and a staged
        # archived one for `reports.restore` (`staged_general_report`).
        Capability.REPORTS_UPDATE: {
            "report_id": staged_general_report(scene),
            "expected_version": 1,
            "patch": {"title": "Revised"},
            "change_reason": "Synthetic revision.",
            "idempotency_key": "http-update",
        },
        Capability.REPORTS_HISTORY: {"report_id": staged_general_report(scene)},
        Capability.REPORTS_ARCHIVE: {
            "report_id": staged_general_report(scene, label="archive"),
            "expected_lifecycle_revision": 0,
            "idempotency_key": "http-archive",
        },
        Capability.REPORTS_DELETE: {
            "report_id": staged_general_report(scene, label="trash"),
            "expected_lifecycle_revision": 0,
            "idempotency_key": "http-delete",
        },
        Capability.REPORTS_RESTORE: {
            "report_id": staged_general_report(scene, archived=True),
            "expected_lifecycle_revision": 1,
            "idempotency_key": "http-restore",
        },
        # Reports Modernization WP05b: the operator custody names on a staged report.
        Capability.REPORTS_HOLD_PLACE: {
            "report_id": staged_general_report(scene, label="hold"),
            "expected_hold_revision": 0,
            "reason": "Synthetic hold.",
            "idempotency_key": "http-hold-place",
        },
        Capability.REPORTS_HOLD_RELEASE: {
            "report_id": staged_general_report(scene, held=True, label="release"),
            "expected_hold_revision": 1,
            "reason": "Synthetic release.",
            "idempotency_key": "http-hold-release",
        },
        Capability.REPORTS_RETENTION_SET: {
            "expected_policy_revision": 0,
            "reason": "Synthetic retention.",
            "idempotency_key": "http-retention-set",
            "period": {"count": 5, "unit": "years"},
        },
        Capability.REPORTS_RETENTION_GET: {},
        # Reports Modernization WP06: the bounded chunked transfer (the uploads
        # are uncomposed without a content store and staging; read_chunk answers).
        Capability.REPORTS_TRANSFER_BEGIN: {
            "format": "markdown",
            "encoding": "identity",
            "byte_count": 16,
            "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
            "idempotency_key": "http-transfer-begin",
        },
        Capability.REPORTS_TRANSFER_APPEND: {
            "session_id": "grxfr_httpsession01",
            "sequence": 0,
            "chunk": "c3ludGhldGlj",
            "chunk_sha256": "b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2",
        },
        Capability.REPORTS_TRANSFER_FINALIZE: {"session_id": "grxfr_httpsession01"},
        Capability.REPORTS_TRANSFER_ABORT: {"session_id": "grxfr_httpsession01"},
        Capability.REPORTS_TRANSFER_READ_CHUNK: {
            "report_id": staged_general_report(scene),
            "version_number": 1,
        },
        # The relationship-intelligence entity plane (WP-RI-05). `person` and
        # `organization` are staged once per scene, so the payload table and the
        # command table below name the same two entities rather than each
        # staging a pair of its own.
        Capability.ENTITIES_SEARCH: {"query": "parity"},
        Capability.ENTITIES_GET: {"entity_id": person.entity_id},
        # The reference is the address bound to `person`, stated in its own
        # namespace rather than sniffed, so this answers a resolution rather
        # than the `not_found` outcome an unknown reference answers with — a
        # `200` either way, and the weaker of the two to be reachable by.
        Capability.ENTITIES_RESOLVE: {"reference": ENTITY_EMAIL, "namespace": "email"},
        Capability.ENTITIES_CONTEXT: {"entity_id": person.entity_id},
        Capability.ENTITIES_RELATIONSHIPS: {
            "entity_id": person.entity_id,
            "direction": "any",
        },
        Capability.ENTITIES_GRAPH: {"focus_entity_id": person.entity_id},
        Capability.CANVAS_WORKSPACE_GET: {"focus_entity_id": person.entity_id},
        Capability.CANVAS_WORKSPACE_PUT: {
            "focus_entity_id": person.entity_id,
            "expected_version": 0,
            "positions": {person.entity_id: {"x": 10.0, "y": 20.0}},
        },
        # No arguments: the queue is every unplaced mention in the Principal's
        # own partition, so there is nothing to name.
        Capability.ENTITIES_UNRESOLVED_MENTIONS: {},
        # PC-CM-IMP-WP04's six Constraint Management reads, naming the scene's own
        # seeded Project and Constraint so each answers rather than refuses.
        Capability.CONSTRAINTS_READ: {"constraint_id": scene.constraint_id},
        Capability.CONSTRAINTS_LIST: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINTS_SEARCH: {
            "project_id": scene.constraint_project_id,
            "query": "synthetic",
        },
        Capability.CONSTRAINTS_HISTORY: {"constraint_id": scene.constraint_id},
        Capability.CONSTRAINTS_OVERVIEW: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINT_CATEGORIES_LIST: {"project_id": scene.constraint_project_id},
        # PC-CM-RUN01-WP06. The three cross-Project reads name no Project:
        # their scope is the set this Principal owns, resolved server-side.
        Capability.CONSTRAINTS_PORTFOLIO_LIST: {},
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: {"query": "synthetic"},
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: {},
        # PC-CM-RUN01-WP05. The status read names the configured Project; the
        # configure names the one Project of the scene that nobody has
        # configured, so it creates version 1 rather than colliding with a
        # calendar another row of this matrix is reading.
        Capability.PROJECT_CONTROLS_STATUS: {"project_id": scene.constraint_project_id},
        Capability.PROJECT_CONTROLS_CONFIGURE: {
            "project_id": scene.constraint_unconfigured_project_id,
            "timezone_name": "America/Chicago",
            "idempotency_key": "parity-project-controls-0001",
        },
        Capability.CONSTRAINT_SYNC_STATE: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        },
        Capability.CONSTRAINT_SYNC_DELTA: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        },
        Capability.CONSTRAINT_SYNC_CONFLICTS: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        },
        Capability.CONSTRAINT_SYNC_PREVIEW: {
            "project_id": scene.constraint_project_id,
            "external_identity": "synthetic.xlsx#Constraints",
            "normalization_version": "1",
            "rows": [{"external_row_key": "row-1"}],
            "idempotency_key": "http-sync-preview-0001",
        },
        Capability.CONSTRAINT_SYNC_APPLY: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
            "run_id": make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "syncrun000000000001"),
            "lease_token": "a" * 64,
            "preview_digest": "b" * 64,
            "idempotency_key": "http-sync-apply-0001",
        },
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
            "run_id": make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "syncrun000000000001"),
            "lease_token": "a" * 64,
            "canonical_digest": "c" * 64,
            "item_count": 0,
            "action_counts": {
                "no_op": 0,
                "import_external": 0,
                "export_canonical": 0,
                "merge": 0,
                "conflict": 0,
            },
            "provider_version": "v1",
            "idempotency_key": "http-sync-ack-0001",
        },
        Capability.CONSTRAINT_SYNC_RESOLVE: {
            "project_id": scene.constraint_project_id,
            "conflict_id": make_identifier(IdKind.CONSTRAINT_SYNC_CONFLICT, "syncconflict00000001"),
            "resolution": "keep_canonical",
            "expected_version": 1,
            "idempotency_key": "http-sync-resolve-0001",
        },
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: {
            "project_id": scene.constraint_project_id,
            "external_scope": "sharepoint:site/drive/file",
            "row_keys": ["xl:1.1"],
        },
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: {
            "project_id": scene.constraint_project_id,
            "external_scope": "sharepoint:site/drive/file",
            "bindings": [
                {
                    "external_row_key": "xl:1.1",
                    "constraint_id": make_identifier(
                        IdKind.PROJECT_CONSTRAINT, "constraint0000000001"
                    ),
                }
            ],
        },
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: {
            "external_ref_id": make_identifier(
                IdKind.CONSTRAINT_EXTERNAL_REF, "extref00000000000001"
            ),
            "expected_version": 1,
        },
        Capability.CONSTRAINT_SIGNALS_LIST: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINT_SIGNALS_REVIEW: {
            "project_id": scene.constraint_project_id,
            "reviews": [
                {
                    "signal_id": make_identifier(IdKind.CONSTRAINT_SIGNAL, "signal0000000000001"),
                    "decision": "dismiss",
                    "expected_version": 1,
                }
            ],
        },
        # PC-CM-IMP-WP07's twelve Constraint Management mutations. Each names a
        # seeded record in the state its operation requires -- Publish a Draft,
        # Reopen a closed record, a reorder every Category of the Project exactly
        # once -- so each one *answers* here rather than refusing, which is what
        # makes this a comparison of answers. Every minted identifier and every
        # issued public code in the reply is masked before comparison, so three
        # transports each mutating their own copy of the world still agree.
        Capability.CONSTRAINTS_CREATE: {
            "project_id": scene.constraint_project_id,
            "category_id": scene.constraint_category_id,
            "description": "A drafted Project control.",
            "date_identified": "2026-08-02",
            "due_date": "2026-09-02",
        },
        # PC-CM-RUN01-WP07's atomic create-and-publish names no seeded record --
        # it mints the one it publishes -- so it carries the complete authoring
        # payload Publish's preconditions require.
        Capability.CONSTRAINTS_CREATE_PUBLISHED: {
            "project_id": scene.constraint_project_id,
            "category_id": scene.constraint_category_id,
            "description": "A Project control, published as it is raised.",
            "date_identified": "2026-08-02",
            "due_date": "2026-09-02",
            "bic": [{"kind": "principal"}],
            "to_state": "identified",
        },
        Capability.CONSTRAINTS_PUBLISH: {
            "constraint_id": scene.constraint_draft_id,
            "expected_version": 1,
            "to_state": "identified",
        },
        Capability.CONSTRAINTS_UPDATE: {
            "constraint_id": scene.constraint_update_id,
            "expected_version": 1,
            "current_update": "Awaiting the site survey.",
        },
        Capability.CONSTRAINTS_TRANSITION: {
            "constraint_id": scene.constraint_transition_id,
            "to_state": "pending",
            "expected_version": 1,
        },
        Capability.CONSTRAINTS_CLOSE: {
            "constraint_id": scene.constraint_close_id,
            "expected_version": 1,
            "completion_date": "2026-08-03",
            "closure_commentary": "Resolved on site.",
        },
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: {
            "constraint_id": scene.constraint_follow_up_id,
            "expected_version": 1,
            "successor_description": "The follow-up control.",
            "completion_date": "2026-08-03",
            "successor_due_date": "2026-09-30",
            "successor_bic": [{"kind": "principal"}],
            "successor_responsible": [{"kind": "principal"}],
        },
        Capability.CONSTRAINTS_VOID: {
            "constraint_id": scene.constraint_void_id,
            "expected_version": 1,
            "void_reason": "Raised in error.",
            "voided_date": "2026-08-03",
        },
        Capability.CONSTRAINTS_REOPEN: {
            "constraint_id": scene.constraint_closed_id,
            "to_state": "identified",
            "expected_version": 1,
            "reason": "The work was not complete.",
        },
        Capability.CONSTRAINT_CATEGORIES_CREATE: {
            "project_id": scene.constraint_project_id,
            "code_segment": "MEP",
            "title": "Mechanical",
            "display_order": 3,
        },
        Capability.CONSTRAINT_CATEGORIES_UPDATE: {
            "category_id": scene.constraint_update_category_id,
            "expected_version": 1,
            "title": "Site Logistics",
        },
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: {
            "category_id": scene.constraint_deactivate_category_id,
            "expected_version": 1,
        },
        Capability.CONSTRAINT_CATEGORIES_REORDER: {
            "project_id": scene.constraint_reorder_project_id,
            "ordered_category_ids": [
                scene.constraint_second_ordered_category_id,
                scene.constraint_first_ordered_category_id,
            ],
            "expected_versions": [1, 1],
        },
        # The entity plane's authoring half (`WP-RI-A-02`), staged so each of the
        # twelve answers rather than refuses: the subject is the same `person`
        # the reads above name, the child records are its staged binding and
        # alias, and the restore names the entity `staged_archived_entity` put
        # into the world already withdrawn. `expected_version` is 1 throughout,
        # which is what a staged row holds.
        Capability.ENTITIES_IDENTIFIERS_LIST: {
            "entity_id": person.entity_id,
            "states": ["active"],
            "page_size": 10,
        },
        Capability.ENTITIES_ALIASES_LIST: {
            "entity_id": person.entity_id,
            "states": ["active"],
            "alias_types": ["nickname"],
            "page_size": 10,
        },
        # `RI-ENT-WP-10`'s five record-family reads, over the same staged
        # person. `perspective` is spelled because the command has no default.
        Capability.ENTITIES_PROFILE: {"entity_id": person.entity_id},
        Capability.ENTITIES_NAMES_LIST: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_ADDRESSES_LIST: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_COMMUNICATION_LIST: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_PARTICIPATIONS_LIST: {
            "entity_id": person.entity_id,
            "perspective": "participant",
            "page_size": 10,
        },
        # `RI-ENT-WP-11`'s record-family writes, each meeting a record of its
        # own for the reason the directed writes below do.
        Capability.ENTITIES_NAMES_ADD: {
            "entity_id": person.entity_id,
            "name_type_code": "brand",
            "display_value": "HTTP Brand Name",
            "idempotency_key": "http-entity-names-add-0001",
        },
        Capability.ENTITIES_NAMES_SUPERSEDE: {
            "entity_name_id": supersede_name,
            "expected_version": 1,
            "entity_id": person.entity_id,
            "name_type_code": "legal",
            "display_value": "HTTP Legal Name Corrected",
            "idempotency_key": "http-entity-names-supersede-0001",
        },
        Capability.ENTITIES_NAMES_RETIRE: {
            "entity_name_id": retire_name,
            "expected_version": 1,
            "idempotency_key": "http-entity-names-retire-0001",
        },
        Capability.ENTITIES_ADDRESSES_ADD: {
            "entity_id": person.entity_id,
            "address_type_code": "headquarters",
            "raw_value": "1 HTTP Headquarters Way",
            "idempotency_key": "http-entity-addresses-add-0001",
        },
        Capability.ENTITIES_ADDRESSES_REVISE: {
            "entity_address_id": revise_address,
            "expected_version": 1,
            "entity_id": person.entity_id,
            "address_type_code": "business",
            "raw_value": "2 HTTP Business Way",
            "idempotency_key": "http-entity-addresses-revise-0001",
        },
        Capability.ENTITIES_ADDRESSES_RETIRE: {
            "entity_address_id": retire_address,
            "expected_version": 1,
            "idempotency_key": "http-entity-addresses-retire-0001",
        },
        Capability.ENTITIES_COMMUNICATION_ADD: {
            "entity_id": person.entity_id,
            "method_type_code": "email",
            "usage_context_code": "personal",
            "display_value": "http.personal@example.test",
            "idempotency_key": "http-entity-communication-add-0001",
        },
        Capability.ENTITIES_COMMUNICATION_REVISE: {
            "communication_method_id": revise_channel,
            "expected_version": 1,
            "entity_id": person.entity_id,
            "method_type_code": "email",
            "usage_context_code": "corporate",
            "display_value": "http.corrected@example.test",
            "idempotency_key": "http-entity-communication-revise-0001",
        },
        Capability.ENTITIES_COMMUNICATION_RETIRE: {
            "communication_method_id": retire_channel,
            "expected_version": 1,
            "idempotency_key": "http-entity-communication-retire-0001",
        },
        Capability.ENTITIES_PARTICIPATIONS_CREATE: {
            "project_entity_id": project_entity.entity_id,
            "participant_entity_id": person.entity_id,
            "project_display_name": "HTTP Person on HTTP Works",
            "role_basis_code": "source_verified",
            "stakeholder_side_code": "design",
            "stakeholder_class_code": "core",
            "relationship_status_code": "active",
            "idempotency_key": "http-entity-participations-create-0001",
        },
        Capability.ENTITIES_PARTICIPATIONS_REVISE: {
            "participation_id": revise_participation,
            "expected_version": 1,
            "project_entity_id": organization.entity_id,
            "participant_entity_id": person.entity_id,
            "project_display_name": "HTTP Person, corrected",
            "role_basis_code": "contractual",
            "stakeholder_side_code": "consultant",
            "stakeholder_class_code": "core",
            "relationship_status_code": "active",
            "idempotency_key": "http-entity-participations-revise-0001",
        },
        Capability.ENTITIES_PARTICIPATIONS_END: {
            "participation_id": end_participation,
            "expected_version": 1,
            "idempotency_key": "http-entity-participations-end-0001",
        },
        Capability.ENTITIES_AFFILIATIONS_CREATE: {
            "person_entity_id": person.entity_id,
            "affiliation_type_code": "employment",
            "idempotency_key": "http-entity-affiliations-create-0001",
            "organization_entity_id": organization.entity_id,
            "job_title": "HTTP Engineer",
        },
        Capability.ENTITIES_AFFILIATIONS_REVISE: {
            "affiliation_id": revise_affiliation,
            "expected_version": 1,
            "person_entity_id": person.entity_id,
            "affiliation_type_code": "employment",
            "organization_entity_id": organization.entity_id,
            "idempotency_key": "http-entity-affiliations-revise-0001",
            "job_title": "HTTP Principal, corrected",
        },
        Capability.ENTITIES_AFFILIATIONS_END: {
            "affiliation_id": end_affiliation,
            "expected_version": 1,
            "idempotency_key": "http-entity-affiliations-end-0001",
        },
        Capability.ENTITIES_CREATE: {
            "entity_type": "person",
            "display_name": "HTTP Newcomer",
            "aliases": [{"alias_type": "nickname", "display_value": "Newk"}],
            "identifiers": [
                {"namespace": "email", "display_value": "http.newcomer@example.invalid"}
            ],
            "reason": "A synthetic creation.",
            "idempotency_key": "http-entity-create-0001",
        },
        Capability.ENTITIES_UPDATE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "display_name": "Parity Person",
            "status": "inactive",
            "reason": "A synthetic correction.",
            "idempotency_key": "http-entity-update-0001",
        },
        Capability.ENTITIES_ARCHIVE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "reason": "A synthetic withdrawal.",
            "idempotency_key": "http-entity-archive-0001",
        },
        Capability.ENTITIES_RESTORE: {
            "entity_id": archived.entity_id,
            "expected_version": archived.version,
            "reason": "A synthetic restoration.",
            "idempotency_key": "http-entity-restore-0001",
        },
        Capability.ENTITIES_IDENTIFIERS_BIND: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "namespace": "teams_user_id",
            "display_value": "http-teams-user",
            "effective_from": "2026-08-02T12:00:00Z",
            "reason": "A synthetic binding.",
            "idempotency_key": "http-entity-bind-0001",
        },
        Capability.ENTITIES_IDENTIFIERS_RETIRE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "identifier_id": identifier_id,
            "expected_identifier_version": 1,
            "reason": "A synthetic retirement.",
            "idempotency_key": "http-entity-retire-identifier-0001",
        },
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "identifier_id": identifier_id,
            "expected_identifier_version": 1,
            "namespace": "email",
            "display_value": "http.person.new@example.invalid",
            "reason": "A synthetic replacement.",
            "idempotency_key": "http-entity-supersede-identifier-0001",
        },
        Capability.ENTITIES_ALIASES_ADD: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "alias_type": "initials",
            "display_value": "PP",
            "reason": "A synthetic addition.",
            "idempotency_key": "http-entity-add-alias-0001",
        },
        Capability.ENTITIES_ALIASES_RETIRE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "alias_id": alias_id,
            "expected_alias_version": 1,
            "reason": "A synthetic retirement.",
            "idempotency_key": "http-entity-retire-alias-0001",
        },
        Capability.ENTITIES_ALIASES_SUPERSEDE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "alias_id": alias_id,
            "expected_alias_version": 1,
            "alias_type": "nickname",
            "display_value": "HTTP Buddy",
            "reason": "A synthetic correction.",
            "idempotency_key": "http-entity-supersede-alias-0001",
        },
        # The directed-relationship family (WP-RI-A-03). The payloads carry no
        # marker for the reason the six reads above carry none: every field on
        # them is an opaque identifier, a closed vocabulary member or a version,
        # and the freest text a caller may send here -- a `role`, or the `reason`
        # an `end` carries -- is a descriptor of the *record*, not a statement
        # about the person.
        #
        # **Each of the six writes meets a record of its own.** They are driven
        # in one pass over one scene, and a revise takes the version to two, so
        # a revise and an end sharing a staged row would leave the second
        # meeting a stale expectation and answering `conflict` -- a refusal the
        # sweeps here would read as the plane declining to act.
        Capability.ENTITIES_ASSIGNMENTS_LIST: {"entity_id": person.entity_id},
        Capability.ENTITIES_ASSIGNMENTS_CREATE: {
            "entity_id": person.entity_id,
            "expected_entity_version": 1,
            "assignment_type": "team_membership",
            "idempotency_key": "http-assignment-create-0001",
        },
        Capability.ENTITIES_ASSIGNMENTS_REVISE: {
            "assignment_id": revise_assignment,
            "expected_version": 1,
            "role": "Synthetic Revised Role",
            "idempotency_key": "http-assignment-revise-0001",
        },
        Capability.ENTITIES_ASSIGNMENTS_END: {
            "assignment_id": end_assignment,
            "expected_version": 1,
            "reason": "A synthetic withdrawal.",
            "end_now": True,
            "idempotency_key": "http-assignment-end-0001",
        },
        Capability.ENTITIES_RELATIONSHIPS_CREATE: {
            "from_entity_id": person.entity_id,
            "expected_from_version": 1,
            "relationship_type": "member_of",
            "to_entity_id": organization.entity_id,
            "expected_to_version": 1,
            "idempotency_key": "http-relationship-create-0001",
        },
        Capability.ENTITIES_RELATIONSHIPS_REVISE: {
            "relationship_id": revise_edge,
            "expected_version": 1,
            "idempotency_key": "http-relationship-revise-0001",
        },
        Capability.ENTITIES_RELATIONSHIPS_END: {
            "relationship_id": end_edge,
            "expected_version": 1,
            "reason": "A synthetic withdrawal.",
            "end_now": True,
            "idempotency_key": "http-relationship-end-0001",
        },
        # The observation log. No arguments for the same reason: it answers
        # about the Principal's own partition and there is nothing to name.
        Capability.ENTITIES_OBSERVATIONS_LIST: {},
        # `entities.observe` names a **product-owned capture** rather than a
        # source object version. The source-backed authority requires a source
        # object this product has actually read, which would be staging a
        # refusal this payload is not about; `user_authored_statement` is the
        # authority a capture origin admits and `user_statement` is the kind it
        # requires.
        Capability.ENTITIES_OBSERVE: {
            "kind": "user_statement",
            "authority": "user_authored_statement",
            "observed_value": "Parity Person",
            "mention_display_name": "Parity Person",
            "capture_id": "cap_httpobserve0001",
            "capture_version_id": "capver_httpobserve0001",
            "observed_at": "2026-08-02T10:00:00Z",
            "idempotency_key": "http-entities-observe-0001",
        },
        # `defer`, because a disposition that binds an identity would make this
        # row's answer depend on what the resolver found rather than on the
        # transport. The mention is the shared staged one.
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: {
            "observation_id": staged_mention(scene),
            "expected_resolution_version": 0,
            "disposition": "defer",
            "reason": "there is not enough identity evidence yet",
            "idempotency_key": "http-entities-resolve-0001",
        },
        # The Relationship Memory plane (WP-RM-01). A memory names an Entity, so
        # the subject is the same staged `person` the entity payloads name; the
        # memory itself is `MEMORY_ID`, a derived rather than minted identifier
        # shared with the command table below, because two tables each minting
        # one would compare two different requests. Nothing is stored under it —
        # this build leaves the memory plane off, see
        # `_UNCOMPOSED_CAPABILITIES` — and nothing here needs anything to be:
        # what these payloads have to do is build the command, so that
        # `normalize` has a real pair to be compared against a hand-written one.
        #
        # `kind`, `kinds` and `lifecycle` are sent as their vocabulary strings
        # and `observed_at` as an RFC 3339 string, because that is what a caller
        # sends and the coercion from each to the domain value is
        # `adapters/normalization.py`'s work — which is exactly what the
        # normalisation comparison below is for.
        Capability.RELATIONSHIP_MEMORY_CREATE: {
            "entity_id": person.entity_id,
            "statement": "A synthetic memory-plane note",
            "idempotency_key": "http-memory-create-0001",
            "kind": "personal_detail",
            "observed_at": "2026-08-02T10:00:00Z",
        },
        # The producer path (`WP-RI-B-05`). Refused at the composition floor here
        # like the eight beside it; what this payload has to do is build the
        # command so `normalize` has a real pair to compare.
        Capability.RELATIONSHIP_MEMORY_PROPOSE: {
            "entity_id": person.entity_id,
            "expected_entity_version": person.version,
            "statement": "A synthetic produced candidate",
            "evidence": [{"role": "direct", "entity_observation_id": staged_mention(scene)}],
            "kind": "personal_detail",
        },
        # `WP-RI-B-05`'s entity producer, which this build *does* serve: it needs
        # the plane and its write half and nothing further.
        Capability.ENTITIES_PROPOSALS_CREATE: {
            "kind": "record_alias",
            "payload": {
                "entity_id": person.entity_id,
                "alias_type": "initials",
                "display_value": "PP",
            },
            "evidence": [
                {
                    "role": "direct",
                    "entity_observation_id": staged_mention(scene),
                }
            ],
        },
        # `WP-RI-B-06`'s two, refused at the composition floor. Well formed for
        # the reason the memory payloads are.
        Capability.ENTITIES_MERGE_PREVIEW: {
            "survivor_entity_id": person.entity_id,
            "expected_survivor_version": person.version,
            "merged_away": [
                {"entity_id": organization.entity_id, "expected_version": organization.version}
            ],
            "reason": "A synthetic identity correction.",
        },
        Capability.ENTITIES_MERGE: {
            "preview_id": "eipv_httpwire01httpwire01",
            "preview_digest": "0" * 64,
            "reason": "A synthetic identity correction.",
        },
        Capability.ENTITIES_IDENTITY_HISTORY: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_SPLIT_PREVIEW: {
            "source_identity_operation_id": make_identifier(
                IdKind.ENTITY_IDENTITY_OPERATION, "httpwiresplitsource"
            ),
            "reason": "A synthetic identity correction reversal.",
        },
        Capability.ENTITIES_SPLIT: {
            "preview_id": "eipv_httpwire02httpwire02",
            "preview_digest": "1" * 64,
            "reason": "A synthetic identity correction reversal.",
        },
        Capability.RELATIONSHIP_MEMORY_GET: {
            "memory_id": MEMORY_ID,
            "include_statement": True,
        },
        Capability.RELATIONSHIP_MEMORY_LIST: {
            "entity_id": person.entity_id,
            "kinds": ["personal_detail"],
            "lifecycle": "active",
            "page_size": 10,
        },
        Capability.RELATIONSHIP_MEMORY_SEARCH: {"query": "synthetic", "page_size": 10},
        Capability.RELATIONSHIP_MEMORY_HISTORY: {"memory_id": MEMORY_ID, "page_size": 10},
        Capability.RELATIONSHIP_MEMORY_REVISE: {
            "memory_id": MEMORY_ID,
            "expected_version": 1,
            "statement": "A synthetic memory-plane note, revised",
            "idempotency_key": "http-memory-revise-0001",
            "correction_reason": "the contract table revised it",
        },
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: {
            "memory_id": MEMORY_ID,
            "expected_version": 1,
            "idempotency_key": "http-memory-archive-0001",
        },
        Capability.RELATIONSHIP_MEMORY_RESTORE: {
            "memory_id": MEMORY_ID,
            "expected_version": 1,
            "idempotency_key": "http-memory-restore-0001",
        },
        # WP-MTG-04: the six Meeting names, over the scene's staged series-bound
        # Meeting (plan D-31).
        Capability.MEETINGS_CREATE: {
            "title": "A synthetic HTTP meeting",
            "start_at": "2026-08-03T09:00:00Z",
            "timezone_name": "UTC",
            "idempotency_key": "http-meetings-create-0001",
        },
        Capability.MEETINGS_READ: {"meeting_id": scene.meeting_id},
        Capability.MEETINGS_LIST: {"page_size": 10},
        Capability.MEETINGS_SEARCH: {"query": "synthetic", "page_size": 10},
        Capability.MEETINGS_UPDATE: {
            "meeting_id": scene.meeting_id,
            "expected_version": 1,
            "idempotency_key": "http-meetings-update-0001",
            "title": "A synthetic meeting, retitled",
        },
        Capability.MEETINGS_SERIES_UPDATE: {
            "meeting_series_id": scene.meeting_series_id,
            "expected_version": 1,
            "idempotency_key": "http-meetings-series-update-0001",
            "title": "A synthetic meeting series, retitled",
        },
        # WP2-W3: a single-meeting provider bind of the staged Meeting.
        Capability.MEETINGS_PROVIDER_BIND: {
            "action": "bind",
            "meeting_id": scene.meeting_id,
            "expected_version": 1,
            "idempotency_key": "http-meetings-provider-bind-0001",
            "calendar_ref": "cal-synthetic",
            "ical_uid": "uid-http@example.invalid",
        },
        # WP3b-S4: the review page, and one mark of the staged Meeting.
        Capability.MEETINGS_PROVIDER_REVIEW: {"page_size": 10},
        Capability.MEETINGS_PROVIDER_RECONCILE: {
            "items": [{"action": "no_provider_event", "meeting_id": scene.meeting_id}],
            "idempotency_key": "http-meetings-provider-reconcile-0001",
        },
        Capability.RECORD_EVENTS_LIST: {"page_size": 10},
        Capability.KNOWLEDGE_ASSERTIONS_READ: {"assertion_id": "kasr_httpknowledge000001"},
        Capability.KNOWLEDGE_ASSERTIONS_LIST: {"page_size": 10},
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: {"query": "synthetic", "page_size": 10},
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: {"assertion_id": "kasr_httpknowledge000001"},
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: {"assertion_id": "kasr_httpknowledge000001"},
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: {
            "subject_kind": "principal",
            "subject_id": scene.principal.principal_id,
            "predicate_code": "policy.requirement",
            "value": "A synthetic knowledge value",
            "idempotency_key": "http-knowledge-create-0001",
        },
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: {
            "source_profile_id": "kdsp_httpknowledge0001",
            "external_run_id": "http-run",
            "external_candidate_id": "http-candidate",
            "subject_kind": "principal",
            "subject_id": scene.principal.principal_id,
            "predicate_code": "policy.requirement",
            "value": "A http observed value",
            "effective_from": "2026-10-01T00:00:00+00:00",
            "evidence": [
                {
                    "identity_kind": "external_object",
                    "external_object_id": "http-object",
                    "content_hash": "c" * 64,
                    "role": "direct",
                }
            ],
            "trigger_event_ids": ["rcev_httpknowledge0001"],
        },
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: {
            "source_profile_id": "kdsp_httpknowledge0001",
            "expected_version": 0,
            "external_run_id": "http-run",
            "submitted_candidate_count": 1,
            "checkpoint_kind": "synthetic",
            "private_envelope": "http-opaque-state",
            "idempotency_key": "http-knowledge-checkpoint",
        },
        Capability.RECORD_EVENTS_PROVENANCE: {"event_id": "rcev_httpknowledge0001"},
        # Record lineage S1, the Issue plane.
        Capability.ISSUES_CREATE: {
            "title": "A http issue",
            "idempotency_key": "http-issues-create-0001",
        },
        Capability.ISSUES_READ: {"issue_id": "sit_httpissue0001"},
        Capability.ISSUES_LIST: {},
        Capability.ISSUES_UPDATE: {
            "issue_id": "sit_httpissue0001",
            "expected_version": 1,
            "idempotency_key": "http-issues-update-0001",
            "title": "A http issue, retitled",
        },
        Capability.ISSUES_PROJECT_LINKS_ADD: {
            "issue_id": "sit_httpissue0001",
            "project_id": "prj_httpproject0001",
            "expected_membership_revision": 0,
            "idempotency_key": "http-issues-project-links-add-0001",
        },
        Capability.ISSUES_PROJECT_LINKS_END: {
            "issue_id": "sit_httpissue0001",
            "project_id": "prj_httpproject0001",
            "expected_membership_revision": 1,
            "idempotency_key": "http-issues-project-links-end-0001",
            "reason": "the http issue left the project",
        },
        # Record lineage S1, memberships, associations, the reverse read and note history.
        Capability.ISSUES_MEMBERSHIPS_ADD: {
            "issue_id": "sit_httpissue0001",
            "member": {"family": "task", "record_id": "tsk_httptask00001"},
            "role": "work",
            "idempotency_key": "http-issues-memberships-add-0001",
        },
        Capability.ISSUES_MEMBERSHIPS_END: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-issues-memberships-end-0001",
            "reason": "the http task left the issue",
        },
        Capability.RECORDS_ASSOCIATIONS_ASSERT: {
            "from_record": {"family": "commitment", "record_id": "cmt_httpcommitment01"},
            "to_record": {"family": "meeting_note_version", "record_id": "mnote_httpnote00001"},
            "relation_type": "originated_from",
            "idempotency_key": "http-records-associations-assert-0001",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_CORRECT: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-records-associations-correct-0001",
            "reason": "the http origin passage was narrowed",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_END: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-records-associations-end-0001",
            "reason": "the http association was wrong",
        },
        Capability.RECORDS_LINEAGE: {
            "origin": {"family": "task", "record_id": "tsk_httptask00001"}
        },
        Capability.MEETINGS_NOTES_VERSIONS: {"meeting_id": "mtg_httpmeeting0001"},
        Capability.MEETINGS_NOTES_READ_VERSION: {
            "meeting_id": "mtg_httpmeeting0001",
            "note_version_id": "mnote_httpnote00001",
        },
        # Record lineage S2: close, reopen, readiness and membership correction.
        Capability.ISSUES_CLOSE: {
            "issue_id": "sit_httpissue0001",
            "expected_version": 1,
            "idempotency_key": "http-issues-close-0001",
            "outcome": "the http issue was resolved",
            "closure_evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "resolution",
                }
            ],
        },
        Capability.ISSUES_REOPEN: {
            "issue_id": "sit_httpissue0001",
            "expected_version": 2,
            "idempotency_key": "http-issues-reopen-0001",
            "reason": "the http issue recurred",
        },
        Capability.ISSUES_CLOSURE_READINESS: {"issue_id": "sit_httpissue0001"},
        Capability.ISSUES_MEMBERSHIPS_CORRECT: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-issues-memberships-correct-0001",
            "reason": "the http task was resolved",
        },
        Capability.ISSUES_HANDOFFS_RECORD: {
            "issue_id": "sit_httpissue0001",
            "commitment_id": "cmt_httpcommitment01",
            "from_side": "counterparty",
            "effective_at": "2026-08-09T12:00:00+00:00",
            "reason": "the http counterparty handed back",
            "evidence_anchor": {
                "family": "meeting_note_version",
                "root_id": "mtg_httpmeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_httpnote00001",
                "source_sha256": "a" * 64,
                "role": "handoff",
            },
            "idempotency_key": "http-issues-handoffs-record-0001",
        },
        Capability.ISSUES_HANDOFFS_LIST: {"issue_id": "sit_httpissue0001"},
        Capability.ISSUES_WORK_CREATE_TASK: {
            "issue_id": "sit_httpissue0001",
            "idempotency_key": "http-issues-work-create-task-0001",
            "task": {"title": "the http task", "origin_kind": "direct_principal"},
        },
        Capability.ISSUES_WORK_CREATE_COMMITMENT: {
            "issue_id": "sit_httpissue0001",
            "idempotency_key": "http-issues-work-create-commitment-0001",
            "commitment": {
                "counterparty_entity_id": "ent_httpcounterparty01",
                "direction": "owed_to_principal",
                "summary": "the http commitment",
                "origin_evidence_ref": "cap_httporigin00001",
            },
        },
        # Record lineage S3 (S3 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONTEST: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-records-associations-contest-0001",
            "reason": "the http association is disputed",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "role": "contradicts",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: {
            "link_id": "irl_httplink00001",
            "expected_revision": 2,
            "idempotency_key": "http-records-associations-reinstate-0001",
            "reason": "the http dispute was resolved",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "role": "corroborates",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_HISTORY: {"link_id": "irl_httplink00001"},
        Capability.ISSUES_HISTORY: {"issue_id": "sit_httpissue0001"},
        Capability.ISSUES_TIMELINE: {"issue_id": "sit_httpissue0001"},
        Capability.ISSUES_HANDOFFS_CORRECT: {
            "handoff_id": "ihnd_httphandoff0001",
            "action": "void",
            "reason": "the http handoff did not happen",
            "evidence_anchor": {
                "family": "meeting_note_version",
                "root_id": "mtg_httpmeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_httpnote00001",
                "source_sha256": "a" * 64,
                "role": "contradicts",
            },
            "idempotency_key": "http-issues-handoffs-correct-0001",
        },
        Capability.RECORDS_BACKFILL_PLAN: {"idempotency_key": "http-records-backfill-plan-0001"},
        Capability.RECORDS_BACKFILL_REPORT: {"run_id": "lbfr_httprun000001"},
        # Record lineage S4 (S4 contract section 7).
        Capability.PROGRAMS_MEMBERS_RESOLVE: {"program_entity_ids": ["ent_httpprogram00001"]},
        Capability.PROGRAMS_OVERVIEW: {"program_entity_ids": ["ent_httpprogram00001"]},
        Capability.COMMITMENTS_V2_READ: {"commitment_id": "cmt_httpcommit000001"},
        Capability.COMMITMENTS_V2_LIST: {"project_ids": ["prj_httpproject00001"]},
        Capability.COMMITMENTS_V2_SEARCH: {"query": "http"},
        Capability.COMMITMENTS_V2_WAITING_ON: {},
        Capability.REPORTS_MANIFEST: {"report_id": "rpt_httpreport000001"},
        # Record lineage S3.1 (S3.1 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-records-associations-confirm-0001",
            "reason": "the http association was confirmed",
        },
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: {
            "link_id": "irl_httplink00001",
            "expected_revision": 1,
            "idempotency_key": "http-issues-memberships-confirm-0001",
            "reason": "the http membership was confirmed",
        },
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: {
            "issue_id": "sit_httpissue0001",
            "project_id": "prj_httpproject0001",
            "expected_membership_revision": 1,
            "idempotency_key": "http-issues-project-links-confirm-0001",
            "reason": "the http project link was confirmed",
        },
        Capability.RECORDS_LINEAGE_RELATED: {
            "seeds": [{"family": "task", "record_id": "tsk_httptask00001"}]
        },
        # CPM Workbench S5b-2 (contract section 3.5.1): synthetic identifiers.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: {
            "project_id": "prj_httpproject0001",
            "series_name": "Http master schedule",
            "enrollment_id": scene.enrollment.enrollment_id,
            "source_object_id": "obj_httpobject0001",
            "source_version_id": "ver_httpversion0001",
            # Schedule Scenarios S6-2 (S6-2-D04): a baseline import is refused
            # until S6-3, so the sample imports an update.
            "publication_role": "update",
            "idempotency_key": "http-schedule-import-0001",
        },
        Capability.SCHEDULE_SERIES_LIST: {"project_id": "prj_httpproject0001"},
        Capability.SCHEDULE_PUBLICATIONS_LIST: {"series_id": "sser_httpseries0001"},
        Capability.SCHEDULE_PUBLICATIONS_READ: {"publication_id": "spub_httppublic001"},
        Capability.SCHEDULE_ACTIVITIES_LIST: {"publication_id": "spub_httppublic001"},
        Capability.SCHEDULE_ACTIVITIES_HISTORY: {"schedule_activity_id": "sact_httpactivity01"},
        Capability.SCHEDULE_CHANGES_LIST: {
            "from_publication_id": "spub_httppublic001",
            "to_publication_id": "spub_httppublic002",
        },
        # Schedule Scenarios S6-3: synthetic plane samples.
        **scenario_payloads("http"),
        # Files workspace WP5: synthetic plane samples.
        **files_payloads("http"),
        **publication_payloads("http"),
        **communications_payloads("http"),
        **schedule_p6_payloads("http"),
        **project_reports_payloads("http"),
        **meeting_context_payloads("http"),
        **status_override_payloads("http"),
        **meeting_record_payloads("http"),
        **semantic_search_payloads("http"),
        **standup_signals_payloads("http"),
        **notebook_reads_payloads("http"),
        # PREPLOOP WP2/WP3: the staged Meeting, and a staged plan to refine.
        **prep_payloads(
            scene.meeting_id,
            stage_prep_plan(
                scene.world, scene.principal.principal_id, scene.meeting_id, prep_plan_id("http")
            ),
        ),
    }


def commands_for(
    scene: Scene,
    record: KnowledgeRecord,
    capture_id: str,
    bulk_operation_id: str,
    counterparty_entity_id: str,
    feedback_target_id: str,
) -> dict[Capability, Command]:
    """The same requests, written as commands rather than as JSON.

    `capture_id`, `bulk_operation_id`, and `counterparty_entity_id` are
    parameters rather than staged or minted here: the payload table and this
    table have to name the *same* capture, bulk operation, and counterparty or
    the comparison below would be between two different requests, and each
    minting its own would guarantee they were.

    Written by hand rather than produced by `normalize`, which is the point: the
    normalisation test below compares the two, and a comparison against the
    function under test would prove only that it agrees with itself.
    """
    document = staged_managed_document(scene)
    task = staged_task(scene)
    project = staged_continuity_project(scene)
    update_project = staged_continuity_project(scene, name="a synthetic update project")
    close_project = staged_continuity_project(scene, name="a synthetic close project")
    commitment = staged_commitment(scene)
    work = staged_goodnotes_work(scene)
    raster = staged_goodnotes_raster(scene)
    gsqs_run_id = str(seed_gsqs_b0_workflow(idempotency_key="http-gsqs-start")["run_id"])
    at = datetime(2026, 8, 2, 11, tzinfo=UTC)
    cycle_admission = begin_cycle(
        scene.world.intelligence,
        principal_id=scene.principal.principal_id,
        cycle_id=CYCLE_MORNING_INTELLIGENCE,
        business_date=date(2026, 8, 20),
        idempotency_key="http-cycle-setup",
        at=at,
        automation_platform=None,
        external_orchestration_id=None,
    )
    assert cycle_admission.cycle is not None
    cycle_run_id = cycle_admission.cycle.cycle_run_id
    collector_admission = commit_artifact(
        scene.world.intelligence,
        principal_id=scene.principal.principal_id,
        cycle_run_id=cycle_run_id,
        stage=IntelligenceStage.COLLECTOR,
        artifact_kind=ArtifactKind.COLLECTOR_CANDIDATES,
        focus_area_id=FocusAreaId.COMMUNICATIONS,
        source_lane=None,
        producer_task_id="http-setup-collector",
        producer_task_name="HTTP setup collector",
        automation_platform="abacus_chatllm",
        automation_run_id=None,
        report_date=date(2026, 8, 20),
        title="HTTP setup collector",
        body_markdown="synthetic collector",
        artifact_state=ArtifactState.FINAL,
        schema_version="1",
        idempotency_key="http-setup-collector",
        at=at,
    )
    assert collector_admission.artifact is not None
    report_id = collector_admission.artifact.artifact_id
    person, organization = staged_entities(scene)
    project_entity = staged_project_entity(scene)
    identifier_id, alias_id = staged_child_records(scene)
    archived = staged_archived_entity(scene)
    # The same staged rows the payload table names, for the reason `person` is
    # the same one: two tables each staging their own would be comparing two
    # different requests. `staged_assignment` and `staged_edge` are memoized per
    # scene per key, so both tables reach the same rows.
    revise_assignment = staged_assignment(scene, "HTTP Revise Role")
    end_assignment = staged_assignment(scene, "HTTP End Role")
    # One staged name per record-family write that needs an existing row, of a
    # type of its own -- `staged_entity_name` states why the type is what makes
    # two staged names two rows.
    supersede_name = staged_entity_name(scene, NameTypeCode.LEGAL)
    retire_name = staged_entity_name(scene, NameTypeCode.OPERATING)
    revise_address = staged_entity_address(scene, AddressTypeCode.BUSINESS)
    retire_address = staged_entity_address(scene, AddressTypeCode.MAILING)
    revise_channel = staged_communication_method(scene, CommunicationUsageContextCode.CORPORATE)
    retire_channel = staged_communication_method(scene, CommunicationUsageContextCode.OFFICE)
    revise_participation = staged_participation(scene, "consultant")
    end_participation = staged_participation(scene, "supplier")
    revise_affiliation = staged_affiliation(scene, "HTTP Principal")
    end_affiliation = staged_affiliation(scene, "HTTP Associate")
    revise_edge = staged_edge(scene, EntityRelationshipType.CONSULTANT_TO)
    end_edge = staged_edge(scene, EntityRelationshipType.REPRESENTS)
    return {
        Capability.CAPABILITIES_GET: GetCapabilities(),
        Capability.SOURCES_LIST: ListSources(source_id=scene.source.source_id),
        Capability.SOURCES_METADATA: GetSourceMetadata(
            source_id=scene.source.source_id,
            source_object_id=scene.markdown.source_object_id,
        ),
        Capability.SOURCES_FETCH: FetchSource(
            source_id=scene.source.source_id,
            source_object_id=scene.markdown.source_object_id,
            representation=Representation.NORMALIZED_TEXT,
        ),
        Capability.SOURCES_STATUS: GetSourceStatus(source_id=scene.source.source_id),
        Capability.SOURCES_ENROLL: EnrollSource(
            source_id=scene.source.source_id,
            media_types=("text/markdown",),
            idempotency_key="http-probe-0001",
            object_ids=(scene.markdown.source_object_id,),
        ),
        Capability.KNOWLEDGE_SEARCH: SearchKnowledge(
            enrollment_id=scene.enrollment.enrollment_id, query="revenue"
        ),
        Capability.KNOWLEDGE_READ: ReadKnowledge(
            knowledge_id=record.knowledge_id,
            enrollment_id=scene.enrollment.enrollment_id,
        ),
        Capability.CAPTURE_CREATE: CreateCapture(
            text="a synthetic note",
            idempotency_key="http-capture-0001",
        ),
        Capability.CAPTURE_REVISE: ReviseCapture(
            capture_id=capture_id,
            text="a synthetic note, revised",
            idempotency_key="http-capture-revise-0001",
        ),
        Capability.CAPTURE_READ: ReadCapture(capture_id=capture_id),
        Capability.CAPTURE_LIST: ListCaptures(),
        Capability.CAPTURE_SEARCH: SearchCaptures(query="synthetic"),
        Capability.CAPTURE_RESTORE: RestoreCapture(
            capture_id=capture_id,
            expected_lifecycle_revision=0,
            idempotency_key="http-capture-restore-0001",
            reason="Synthetic lifecycle withdrawal",
        ),
        Capability.CAPTURE_ARCHIVE: ArchiveCapture(
            capture_id=capture_id,
            expected_lifecycle_revision=0,
            idempotency_key="http-capture-archive-0001",
            reason="Synthetic lifecycle withdrawal",
        ),
        Capability.KNOWLEDGE_REVEAL: RevealSubject(subject_id=capture_id),
        Capability.REVIEW_LIST: ListReviewCases(),
        Capability.CONTINUITY_PULSE: GetPulse(),
        Capability.CONTINUITY_SITUATIONS: ListSituations(),
        Capability.CONTINUITY_PROJECTS: ListProjects(),
        Capability.CONTINUITY_PROJECTS_READ: ReadProject(project_id=project.project_id),
        Capability.CONTINUITY_PROJECTS_CREATE: CreateProject(
            name="HTTP authoring project", idempotency_key="http-project-0001"
        ),
        Capability.CONTINUITY_PROJECTS_UPDATE: UpdateProject(
            project_id=update_project.project_id,
            expected_version=update_project.version,
            idempotency_key="http-project-update-0001",
            name="HTTP updated project",
        ),
        Capability.CONTINUITY_PROJECTS_CLOSE: CloseProject(
            project_id=close_project.project_id,
            expected_version=close_project.version,
            idempotency_key="http-project-close-0001",
        ),
        Capability.CONTINUITY_SITUATIONS_CREATE: CreateSituation(
            title="HTTP authoring situation", idempotency_key="http-situation-0001"
        ),
        Capability.CONTINUITY_TASKS_CREATE: RecordTask(
            title="HTTP authoring task", idempotency_key="http-task-0001"
        ),
        Capability.KNOWLEDGE_COVERAGE: GetCorpusCoverage(),
        Capability.REVIEW_DECIDE: DecideReviewCase(
            review_case_id=staged_review_case(scene).review_case_id,
            expected_review_version=0,
            disposition=Disposition.REJECT,
        ),
        Capability.DOCUMENTS_CREATE: CreateManagedDocument(
            title="Synthetic parity document",
            media_type="text/markdown",
            content=b"# Synthetic parity document",
            idempotency_key="parity-document-0001",
        ),
        Capability.DOCUMENTS_REVISE: ReviseManagedDocument(
            document_id=document.document_id,
            expected_version_number=document.version_number,
            title="Synthetic parity document, revised",
            media_type="text/markdown",
            content=b"# Synthetic parity document, revised",
            idempotency_key="parity-document-revise-0001",
        ),
        Capability.DOCUMENTS_READ: ReadManagedDocument(
            document_id=document.document_id,
            version_id=document.version_id,
            include_bytes=True,
        ),
        Capability.DOCUMENTS_LIST: ListManagedDocuments(limit=10, include_archived=True),
        Capability.DOCUMENTS_ARCHIVE: ArchiveManagedDocument(document_id=document.document_id),
        Capability.DOCUMENTS_RESTORE: RestoreManagedDocument(document_id=document.document_id),
        Capability.TASKS_READ: ReadTask(task_id=task.task_id),
        Capability.TASKS_LIST: ListTasks(),
        Capability.TASKS_SEARCH: SearchTasks(query="synthetic"),
        Capability.TASKS_HISTORY: GetTaskHistory(task_id=task.task_id),
        Capability.TASKS_CREATE: CreateTask(
            title="HTTP task-plane task",
            origin_evidence_ref="cap_origin0001origin0001",
            idempotency_key="http-task-create-0001",
        ),
        Capability.TASKS_UPDATE: UpdateTask(
            task_id=task.task_id,
            expected_version=task.version,
            idempotency_key="http-task-update-0001",
            title="HTTP task-plane task, revised",
        ),
        Capability.TASKS_TRANSITION: TransitionTask(
            task_id=task.task_id,
            to_state=TaskLifecycleState.IN_PROGRESS,
            expected_version=task.version,
            idempotency_key="http-task-transition-0001",
        ),
        Capability.TASKS_BULK_PREVIEW: BulkPreviewTasks(
            mutations=(
                {
                    "kind": "update",
                    "task_id": task.task_id,
                    "expected_version": task.version,
                    "values": {"title": "HTTP task-plane task, bulk-previewed"},
                    "clear_fields": [],
                },
            ),
            idempotency_key="http-task-bulk-preview-op-0001",
        ),
        Capability.TASKS_BULK_CONFIRM: BulkConfirmTasks(
            bulk_operation_id=bulk_operation_id,
            idempotency_key="http-task-bulk-confirm-0001",
            mutations=(
                {
                    "kind": "update",
                    "task_id": task.task_id,
                    "expected_version": task.version,
                    "values": {"title": "HTTP task-plane task, bulk-previewed"},
                    "clear_fields": [],
                },
            ),
        ),
        Capability.TASKS_COMMENTS_LIST: ListTaskComments(task_id=task.task_id),
        Capability.TASKS_COMMENTS_CREATE: CreateTaskComment(
            task_id=task.task_id,
            body="HTTP task-plane comment",
            idempotency_key="http-task-comment-create-0001",
        ),
        Capability.COMMITMENTS_READ: ReadCommitment(commitment_id=commitment.commitment_id),
        Capability.COMMITMENTS_LIST: ListCommitments(),
        Capability.COMMITMENTS_SEARCH: SearchCommitments(query="synthetic"),
        Capability.COMMITMENTS_HISTORY: GetCommitmentHistory(
            commitment_id=commitment.commitment_id
        ),
        Capability.COMMITMENTS_WAITING_ON: WaitingOn(),
        Capability.COMMITMENTS_CREATE: CreateCommitment(
            counterparty_entity_id=counterparty_entity_id,
            direction=CommitmentDirection.OWED_BY_PRINCIPAL,
            summary="HTTP commitment-plane commitment",
            origin_evidence_ref="cap_origin0001origin0001",
            idempotency_key="http-commitment-create-0001",
        ),
        Capability.COMMITMENTS_CLOSE: CloseCommitment(
            commitment_id=commitment.commitment_id,
            expected_version=commitment.version,
            closure_evidence_ref="cap_origin0001origin0001",
            idempotency_key="http-commitment-close-0001",
        ),
        Capability.COMMITMENTS_UPDATE: UpdateCommitment(
            commitment_id=commitment.commitment_id,
            expected_version=commitment.version,
            idempotency_key="http-commitment-update-0001",
            summary="HTTP commitment-plane commitment, revised",
        ),
        Capability.CONTEXT_PREPARE: PrepareContext(query="revenue"),
        Capability.CONTEXT_FEEDBACK: RecordContextFeedback(
            action=ContextPreferenceAction.PIN,
            target_id=feedback_target_id,
            idempotency_key="http-feedback-0001",
        ),
        Capability.GOODNOTES_WORK: GetGoodNotesWork(
            run_id=work.run_id,
            page_version_id=work.page_version_id,
        ),
        Capability.GOODNOTES_CONTENT: GetGoodNotesContent(
            run_id=raster.run_id,
            page_version_id=raster.page_version_id,
            content_sha256=work.content_sha256,
        ),
        Capability.GOODNOTES_PROPOSE: SubmitGoodNotesProposal(
            run_id=work.run_id,
            page_version_id=work.page_version_id,
            content_sha256=work.content_sha256,
            schema_version="note-unit.v1",
            analyzer_name="synthetic",
            analyzer_version="1",
            idempotency_key="http-goodnotes-propose-0001",
            segments=(
                {
                    "kind": "NOTE_UNIT",
                    "geometry": {
                        "x_min": 0.1,
                        "y_min": 0.1,
                        "width": 0.2,
                        "height": 0.2,
                    },
                    "transcription": "synthetic note",
                    "primary_class": "MEETING",
                },
            ),
        ),
        Capability.GOODNOTES_PULL: PullGoodNotesWork(batch_size=1),
        Capability.GOODNOTES_COMPLETE: CompleteGoodNotesPull(assignment_ids=("a" * 64,)),
        Capability.GOODNOTES_STATUS: GetGoodNotesPullStatus(),
        Capability.GOODNOTES_NOTEBOOKS_LIST: ListGoodNotesNotebooks(),
        Capability.GOODNOTES_PAGES_LIST: ListGoodNotesPages(notebook_id=_SYNTHETIC_NOTEBOOK_ID),
        Capability.GOODNOTES_RUNS_LIST: ListGoodNotesRuns(),
        Capability.GOODNOTES_READ: ReadGoodNotes(
            run_id=work.run_id,
            page_version_id=work.page_version_id,
        ),
        Capability.GOODNOTES_SEARCH: SearchGoodNotes(query="synthetic"),
        Capability.GOODNOTES_CORRECT: CorrectGoodNotes(
            occurrence_id=_SYNTHETIC_OCCURRENCE_ID,
            transcription="synthetic correction",
        ),
        Capability.GSQS_START: StartGsqsB0(
            authorization_id="synthetic-b0-commissioning",
            campaign_class="SYNTHETIC",
            repetition=1,
            idempotency_key="http-gsqs-start",
        ),
        Capability.GSQS_STATUS: GetGsqsB0Status(run_id=gsqs_run_id),
        Capability.REPORTS_BEGIN_CYCLE: BeginIntelligenceCycle(
            cycle_id=CYCLE_MORNING_INTELLIGENCE,
            business_date="2026-08-20",
            idempotency_key="http-cycle-0001",
        ),
        Capability.REPORTS_COMMIT: CommitIntelligenceArtifact(
            cycle_run_id=cycle_run_id,
            stage=IntelligenceStage.COLLECTOR,
            artifact_kind=ArtifactKind.COLLECTOR_CANDIDATES,
            producer_task_id="http-collector",
            producer_task_name="HTTP Collector",
            automation_platform="abacus_chatllm",
            report_date="2026-08-20",
            title="HTTP collector",
            body_markdown="synthetic collector",
            artifact_state=ArtifactState.FINAL,
            schema_version="1",
            idempotency_key="http-report-commit-0001",
            focus_area_id=FocusAreaId.COMMUNICATIONS,
        ),
        Capability.REPORTS_RECORD_RUN_STATE: RecordIntelligenceRunState(
            cycle_run_id=cycle_run_id,
            stage=IntelligenceStage.RESEARCHER,
            artifact_kind=ArtifactKind.RESEARCH_CONTEXT,
            producer_task_id="http-researcher",
            producer_task_name="HTTP Researcher",
            automation_platform="abacus_chatllm",
            report_date="2026-08-20",
            state=ProducerRunState.FAILED,
            idempotency_key="http-run-state-0001",
            focus_area_id=FocusAreaId.COMMUNICATIONS,
            source_lane=SourceLaneId.TEAMS,
            failure_code="source_unavailable",
        ),
        Capability.REPORTS_READ: ReadIntelligenceArtifact(report_id=report_id, include_body=True),
        Capability.REPORTS_LATEST: GetLatestIntelligenceArtifact(
            cycle_run_id=cycle_run_id,
            stage=IntelligenceStage.COLLECTOR,
            focus_area_id=FocusAreaId.COMMUNICATIONS,
        ),
        Capability.REPORTS_LIST: ListIntelligenceArtifacts(cycle_run_id=cycle_run_id, page_size=10),
        Capability.REPORTS_SEARCH: SearchIntelligenceArtifacts(
            query="synthetic",
            cycle_run_id=cycle_run_id,
            page_size=10,
        ),
        Capability.REPORTS_RESOLVE_SET: ResolveIntelligenceSet(
            cycle_run_id=cycle_run_id,
            set_id=ResolverSetId.COLLECTORS,
        ),
        Capability.REPORTS_TYPES_CREATE: CreateReportType(
            artifact_kind="http_weekly_digest",
            stage=IntelligenceStage.REPORTER,
            description="A synthetic weekly digest report type.",
            display_name="HTTP weekly digest",
        ),
        Capability.REPORTS_TYPES_LIST: ListReportTypes(stage=IntelligenceStage.REPORTER),
        Capability.REPORTS_PUBLISH: PublishGeneralReport(
            title="HTTP standalone report",
            content={"format": "markdown", "body": "# HTTP\n\nSynthetic body."},
            idempotency_key="http-publish",
        ),
        # Reports Modernization WP03: the same staged reports as the payload table.
        Capability.REPORTS_UPDATE: UpdateGeneralReport(
            report_id=staged_general_report(scene),
            expected_version=1,
            patch={"title": "Revised"},
            change_reason="Synthetic revision.",
            idempotency_key="http-update",
        ),
        Capability.REPORTS_HISTORY: GetGeneralReportHistory(report_id=staged_general_report(scene)),
        Capability.REPORTS_ARCHIVE: ArchiveGeneralReport(
            report_id=staged_general_report(scene, label="archive"),
            expected_lifecycle_revision=0,
            idempotency_key="http-archive",
        ),
        Capability.REPORTS_DELETE: DeleteGeneralReport(
            report_id=staged_general_report(scene, label="trash"),
            expected_lifecycle_revision=0,
            idempotency_key="http-delete",
        ),
        Capability.REPORTS_RESTORE: RestoreGeneralReport(
            report_id=staged_general_report(scene, archived=True),
            expected_lifecycle_revision=1,
            idempotency_key="http-restore",
        ),
        # Reports Modernization WP05b: the operator custody names.
        Capability.REPORTS_HOLD_PLACE: PlaceReportHold(
            report_id=staged_general_report(scene, label="hold"),
            expected_hold_revision=0,
            reason="Synthetic hold.",
            idempotency_key="http-hold-place",
        ),
        Capability.REPORTS_HOLD_RELEASE: ReleaseReportHold(
            report_id=staged_general_report(scene, held=True, label="release"),
            expected_hold_revision=1,
            reason="Synthetic release.",
            idempotency_key="http-hold-release",
        ),
        Capability.REPORTS_RETENTION_SET: SetReportRetention(
            expected_policy_revision=0,
            reason="Synthetic retention.",
            idempotency_key="http-retention-set",
            period={"count": 5, "unit": "years"},
        ),
        Capability.REPORTS_RETENTION_GET: GetReportRetention(),
        # Reports Modernization WP06: the bounded chunked transfer.
        Capability.REPORTS_TRANSFER_BEGIN: BeginReportTransfer(
            format="markdown",
            encoding="identity",
            byte_count=16,
            sha256="0000000000000000000000000000000000000000000000000000000000000000",
            idempotency_key="http-transfer-begin",
        ),
        Capability.REPORTS_TRANSFER_APPEND: AppendReportTransfer(
            session_id="grxfr_httpsession01",
            sequence=0,
            chunk="c3ludGhldGlj",
            chunk_sha256="b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2",
        ),
        Capability.REPORTS_TRANSFER_FINALIZE: FinalizeReportTransfer(
            session_id="grxfr_httpsession01"
        ),
        Capability.REPORTS_TRANSFER_ABORT: AbortReportTransfer(session_id="grxfr_httpsession01"),
        Capability.REPORTS_TRANSFER_READ_CHUNK: ReadReportTransferChunk(
            report_id=staged_general_report(scene), version_number=1
        ),
        # The entity plane. `person` is the same staged entity the payload table
        # names, because `staged_entities` answers with the pair already in the
        # world: two tables each staging their own would be comparing two
        # different requests.
        Capability.ENTITIES_SEARCH: SearchEntities(query="parity"),
        Capability.ENTITIES_GET: GetEntity(entity_id=person.entity_id),
        Capability.ENTITIES_RESOLVE: ResolveEntity(reference=ENTITY_EMAIL, namespace="email"),
        Capability.ENTITIES_CONTEXT: GetEntityContext(entity_id=person.entity_id),
        Capability.ENTITIES_RELATIONSHIPS: GetEntityRelationships(
            entity_id=person.entity_id, direction="any"
        ),
        Capability.ENTITIES_GRAPH: GetEntityGraph(focus_entity_id=person.entity_id),
        Capability.CANVAS_WORKSPACE_GET: GetCanvasWorkspace(focus_entity_id=person.entity_id),
        Capability.CANVAS_WORKSPACE_PUT: PutCanvasWorkspace(
            expected_version=0,
            positions={person.entity_id: {"x": 10.0, "y": 20.0}},
            focus_entity_id=person.entity_id,
        ),
        Capability.ENTITIES_UNRESOLVED_MENTIONS: ListUnresolvedMentions(),
        # PC-CM-IMP-WP04's six Constraint Management reads, as commands.
        Capability.CONSTRAINTS_READ: ReadConstraint(constraint_id=scene.constraint_id),
        Capability.CONSTRAINTS_LIST: ListConstraints(project_id=scene.constraint_project_id),
        Capability.CONSTRAINTS_SEARCH: SearchConstraints(
            project_id=scene.constraint_project_id, query="synthetic"
        ),
        Capability.CONSTRAINTS_HISTORY: ReadConstraintHistory(constraint_id=scene.constraint_id),
        Capability.CONSTRAINTS_OVERVIEW: ReadConstraintOverview(
            project_id=scene.constraint_project_id
        ),
        Capability.CONSTRAINT_CATEGORIES_LIST: ListConstraintCategories(
            project_id=scene.constraint_project_id
        ),
        # PC-CM-RUN01-WP06, the three the payload table above states as `{}`,
        # `{"query": ...}` and `{}`: no Project reaches these commands, so the
        # wire shape and the command shape are the same shortness.
        Capability.CONSTRAINTS_PORTFOLIO_LIST: ListPortfolioConstraints(),
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: SearchPortfolioConstraints(query="synthetic"),
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: ReadPortfolioConstraintOverview(),
        # PC-CM-RUN01-WP05, the pair the payload table above states in wire shape.
        Capability.PROJECT_CONTROLS_STATUS: ReadProjectControlsStatus(
            project_id=scene.constraint_project_id
        ),
        Capability.PROJECT_CONTROLS_CONFIGURE: ConfigureProjectControls(
            project_id=scene.constraint_unconfigured_project_id,
            timezone_name="America/Chicago",
            idempotency_key="parity-project-controls-0001",
        ),
        Capability.CONSTRAINT_SYNC_STATE: ReadConstraintSyncState(
            project_id=scene.constraint_project_id,
            target_id=make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        ),
        Capability.CONSTRAINT_SYNC_DELTA: ReadConstraintSyncDelta(
            project_id=scene.constraint_project_id,
            target_id=make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        ),
        Capability.CONSTRAINT_SYNC_CONFLICTS: ListConstraintSyncConflicts(
            project_id=scene.constraint_project_id,
            target_id=make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        ),
        Capability.CONSTRAINT_SYNC_PREVIEW: PreviewConstraintSync(
            project_id=scene.constraint_project_id,
            external_identity="synthetic.xlsx#Constraints",
            normalization_version="1",
            rows=(NormalizedExternalConstraintRow(external_row_key="row-1"),),
            idempotency_key="http-sync-preview-0001",
        ),
        Capability.CONSTRAINT_SYNC_APPLY: ApplyConstraintSync(
            project_id=scene.constraint_project_id,
            target_id=make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
            run_id=make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "syncrun000000000001"),
            lease_token="a" * 64,
            preview_digest="b" * 64,
            idempotency_key="http-sync-apply-0001",
        ),
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: AcknowledgeConstraintSync(
            project_id=scene.constraint_project_id,
            target_id=make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
            run_id=make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "syncrun000000000001"),
            lease_token="a" * 64,
            canonical_digest="c" * 64,
            item_count=0,
            action_counts={
                "no_op": 0,
                "import_external": 0,
                "export_canonical": 0,
                "merge": 0,
                "conflict": 0,
            },
            provider_version="v1",
            idempotency_key="http-sync-ack-0001",
        ),
        Capability.CONSTRAINT_SYNC_RESOLVE: ResolveConstraintSyncConflict(
            project_id=scene.constraint_project_id,
            conflict_id=make_identifier(IdKind.CONSTRAINT_SYNC_CONFLICT, "syncconflict00000001"),
            resolution=ConstraintSyncResolution.KEEP_CANONICAL,
            expected_version=1,
            idempotency_key="http-sync-resolve-0001",
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: ListConstraintExternalRefs(
            project_id=scene.constraint_project_id
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: ResolveConstraintExternalRefs(
            project_id=scene.constraint_project_id,
            external_scope="sharepoint:site/drive/file",
            row_keys=("xl:1.1",),
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: BindConstraintExternalRefs(
            project_id=scene.constraint_project_id,
            external_scope="sharepoint:site/drive/file",
            bindings=(
                {
                    "external_row_key": "xl:1.1",
                    "constraint_id": make_identifier(
                        IdKind.PROJECT_CONSTRAINT, "constraint0000000001"
                    ),
                },
            ),
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: UnbindConstraintExternalRef(
            external_ref_id=make_identifier(IdKind.CONSTRAINT_EXTERNAL_REF, "extref00000000000001"),
            expected_version=1,
        ),
        Capability.CONSTRAINT_SIGNALS_LIST: ListConstraintSignals(
            project_id=scene.constraint_project_id
        ),
        Capability.CONSTRAINT_SIGNALS_REVIEW: ReviewConstraintSignals(
            project_id=scene.constraint_project_id,
            reviews=(
                {
                    "signal_id": make_identifier(IdKind.CONSTRAINT_SIGNAL, "signal0000000000001"),
                    "decision": "dismiss",
                    "expected_version": 1,
                },
            ),
        ),
        # PC-CM-IMP-WP07's twelve authoring commands and PC-CM-RUN01-WP07's
        # thirteenth, written as what the payload
        # table above must normalise to: the closed vocabularies as their enum
        # members, the ISO dates as `date`, and the party arrays as `PartyRef`.
        Capability.CONSTRAINTS_CREATE: CreateConstraintDraft(
            project_id=scene.constraint_project_id,
            category_id=scene.constraint_category_id,
            description="A drafted Project control.",
            date_identified=date(2026, 8, 2),
            due_date=date(2026, 9, 2),
        ),
        Capability.CONSTRAINTS_CREATE_PUBLISHED: CreatePublishedConstraint(
            project_id=scene.constraint_project_id,
            category_id=scene.constraint_category_id,
            description="A Project control, published as it is raised.",
            date_identified=date(2026, 8, 2),
            due_date=date(2026, 9, 2),
            bic=(PartyRef(kind=PartyKind.PRINCIPAL),),
            to_state=ConstraintLifecycleState.IDENTIFIED,
        ),
        Capability.CONSTRAINTS_PUBLISH: PublishConstraint(
            constraint_id=scene.constraint_draft_id,
            expected_version=1,
            to_state=ConstraintLifecycleState.IDENTIFIED,
        ),
        Capability.CONSTRAINTS_UPDATE: UpdateConstraint(
            constraint_id=scene.constraint_update_id,
            expected_version=1,
            current_update="Awaiting the site survey.",
        ),
        Capability.CONSTRAINTS_TRANSITION: TransitionConstraint(
            constraint_id=scene.constraint_transition_id,
            to_state=ConstraintLifecycleState.PENDING,
            expected_version=1,
        ),
        Capability.CONSTRAINTS_CLOSE: CloseConstraint(
            constraint_id=scene.constraint_close_id,
            expected_version=1,
            completion_date=date(2026, 8, 3),
            closure_commentary="Resolved on site.",
        ),
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: CloseConstraintWithFollowUp(
            constraint_id=scene.constraint_follow_up_id,
            expected_version=1,
            successor_description="The follow-up control.",
            completion_date=date(2026, 8, 3),
            successor_due_date=date(2026, 9, 30),
            successor_bic=(PartyRef(kind=PartyKind.PRINCIPAL),),
            successor_responsible=(PartyRef(kind=PartyKind.PRINCIPAL),),
        ),
        Capability.CONSTRAINTS_VOID: VoidConstraint(
            constraint_id=scene.constraint_void_id,
            expected_version=1,
            void_reason="Raised in error.",
            voided_date=date(2026, 8, 3),
        ),
        Capability.CONSTRAINTS_REOPEN: ReopenConstraint(
            constraint_id=scene.constraint_closed_id,
            to_state=ConstraintLifecycleState.IDENTIFIED,
            expected_version=1,
            reason="The work was not complete.",
        ),
        Capability.CONSTRAINT_CATEGORIES_CREATE: CreateConstraintCategory(
            project_id=scene.constraint_project_id,
            code_segment="MEP",
            title="Mechanical",
            display_order=3,
        ),
        Capability.CONSTRAINT_CATEGORIES_UPDATE: UpdateConstraintCategory(
            category_id=scene.constraint_update_category_id,
            expected_version=1,
            title="Site Logistics",
        ),
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: DeactivateConstraintCategory(
            category_id=scene.constraint_deactivate_category_id, expected_version=1
        ),
        Capability.CONSTRAINT_CATEGORIES_REORDER: ReorderConstraintCategories(
            project_id=scene.constraint_reorder_project_id,
            ordered_category_ids=(
                scene.constraint_second_ordered_category_id,
                scene.constraint_first_ordered_category_id,
            ),
            expected_versions=(1, 1),
        ),
        # The entity plane's authoring half, written as the commands the payload
        # table above must normalise to. The vocabulary members and the datetime
        # are spelled here as domain values because that is what the caller's
        # strings have to *become*.
        Capability.ENTITIES_IDENTIFIERS_LIST: ListEntityIdentifiers(
            entity_id=person.entity_id,
            states=(IdentifierState.ACTIVE,),
            page_size=10,
        ),
        Capability.ENTITIES_ALIASES_LIST: ListEntityAliases(
            entity_id=person.entity_id,
            states=(AliasState.ACTIVE,),
            alias_types=(AliasType.NICKNAME,),
            page_size=10,
        ),
        Capability.ENTITIES_PROFILE: GetEntityProfile(entity_id=person.entity_id),
        Capability.ENTITIES_NAMES_LIST: ListEntityNames(
            entity_id=person.entity_id,
            page_size=10,
        ),
        Capability.ENTITIES_ADDRESSES_LIST: ListEntityAddresses(
            entity_id=person.entity_id,
            page_size=10,
        ),
        Capability.ENTITIES_COMMUNICATION_LIST: ListEntityCommunicationMethods(
            entity_id=person.entity_id,
            page_size=10,
        ),
        Capability.ENTITIES_PARTICIPATIONS_LIST: ListEntityParticipations(
            entity_id=person.entity_id,
            perspective="participant",
            page_size=10,
        ),
        Capability.ENTITIES_NAMES_ADD: AddEntityName(
            entity_id=person.entity_id,
            name_type_code=NameTypeCode.BRAND,
            display_value="HTTP Brand Name",
            idempotency_key="http-entity-names-add-0001",
        ),
        Capability.ENTITIES_NAMES_SUPERSEDE: SupersedeEntityName(
            entity_name_id=supersede_name,
            expected_version=1,
            entity_id=person.entity_id,
            name_type_code=NameTypeCode.LEGAL,
            display_value="HTTP Legal Name Corrected",
            idempotency_key="http-entity-names-supersede-0001",
        ),
        Capability.ENTITIES_NAMES_RETIRE: RetireEntityName(
            entity_name_id=retire_name,
            expected_version=1,
            idempotency_key="http-entity-names-retire-0001",
        ),
        Capability.ENTITIES_ADDRESSES_ADD: AddEntityAddress(
            entity_id=person.entity_id,
            address_type_code=AddressTypeCode.HEADQUARTERS,
            raw_value="1 HTTP Headquarters Way",
            idempotency_key="http-entity-addresses-add-0001",
        ),
        Capability.ENTITIES_ADDRESSES_REVISE: ReviseEntityAddress(
            entity_address_id=revise_address,
            expected_version=1,
            entity_id=person.entity_id,
            address_type_code=AddressTypeCode.BUSINESS,
            raw_value="2 HTTP Business Way",
            idempotency_key="http-entity-addresses-revise-0001",
        ),
        Capability.ENTITIES_ADDRESSES_RETIRE: RetireEntityAddress(
            entity_address_id=retire_address,
            expected_version=1,
            idempotency_key="http-entity-addresses-retire-0001",
        ),
        Capability.ENTITIES_COMMUNICATION_ADD: AddEntityCommunicationMethod(
            entity_id=person.entity_id,
            method_type_code=CommunicationMethodTypeCode.EMAIL,
            usage_context_code=CommunicationUsageContextCode.PERSONAL,
            display_value="http.personal@example.test",
            idempotency_key="http-entity-communication-add-0001",
        ),
        Capability.ENTITIES_COMMUNICATION_REVISE: ReviseEntityCommunicationMethod(
            communication_method_id=revise_channel,
            expected_version=1,
            entity_id=person.entity_id,
            method_type_code=CommunicationMethodTypeCode.EMAIL,
            usage_context_code=CommunicationUsageContextCode.CORPORATE,
            display_value="http.corrected@example.test",
            idempotency_key="http-entity-communication-revise-0001",
        ),
        Capability.ENTITIES_COMMUNICATION_RETIRE: RetireEntityCommunicationMethod(
            communication_method_id=retire_channel,
            expected_version=1,
            idempotency_key="http-entity-communication-retire-0001",
        ),
        Capability.ENTITIES_PARTICIPATIONS_CREATE: CreateEntityParticipation(
            project_entity_id=project_entity.entity_id,
            participant_entity_id=person.entity_id,
            project_display_name="HTTP Person on HTTP Works",
            role_basis_code=RoleBasisCode.SOURCE_VERIFIED,
            stakeholder_side_code=StakeholderSideCode.DESIGN,
            stakeholder_class_code=StakeholderClassCode.CORE,
            relationship_status_code=ParticipationStatusCode.ACTIVE,
            idempotency_key="http-entity-participations-create-0001",
        ),
        Capability.ENTITIES_PARTICIPATIONS_REVISE: ReviseEntityParticipation(
            participation_id=revise_participation,
            expected_version=1,
            project_entity_id=organization.entity_id,
            participant_entity_id=person.entity_id,
            project_display_name="HTTP Person, corrected",
            role_basis_code=RoleBasisCode.CONTRACTUAL,
            stakeholder_side_code=StakeholderSideCode.CONSULTANT,
            stakeholder_class_code=StakeholderClassCode.CORE,
            relationship_status_code=ParticipationStatusCode.ACTIVE,
            idempotency_key="http-entity-participations-revise-0001",
        ),
        Capability.ENTITIES_PARTICIPATIONS_END: EndEntityParticipation(
            participation_id=end_participation,
            expected_version=1,
            idempotency_key="http-entity-participations-end-0001",
        ),
        Capability.ENTITIES_AFFILIATIONS_CREATE: CreateEntityAffiliation(
            person_entity_id=person.entity_id,
            affiliation_type_code=AffiliationTypeCode.EMPLOYMENT,
            idempotency_key="http-entity-affiliations-create-0001",
            organization_entity_id=organization.entity_id,
            job_title="HTTP Engineer",
        ),
        Capability.ENTITIES_AFFILIATIONS_REVISE: ReviseEntityAffiliation(
            affiliation_id=revise_affiliation,
            expected_version=1,
            person_entity_id=person.entity_id,
            affiliation_type_code=AffiliationTypeCode.EMPLOYMENT,
            organization_entity_id=organization.entity_id,
            idempotency_key="http-entity-affiliations-revise-0001",
            job_title="HTTP Principal, corrected",
        ),
        Capability.ENTITIES_AFFILIATIONS_END: EndEntityAffiliation(
            affiliation_id=end_affiliation,
            expected_version=1,
            idempotency_key="http-entity-affiliations-end-0001",
        ),
        Capability.ENTITIES_CREATE: CreateEntity(
            entity_type=EntityType.PERSON,
            display_name="HTTP Newcomer",
            aliases=({"alias_type": "nickname", "display_value": "Newk"},),
            identifiers=({"namespace": "email", "display_value": "http.newcomer@example.invalid"},),
            reason="A synthetic creation.",
            idempotency_key="http-entity-create-0001",
        ),
        Capability.ENTITIES_UPDATE: UpdateEntity(
            entity_id=person.entity_id,
            expected_version=1,
            display_name="Parity Person",
            status=EntityStatus.INACTIVE,
            reason="A synthetic correction.",
            idempotency_key="http-entity-update-0001",
        ),
        Capability.ENTITIES_ARCHIVE: ArchiveEntity(
            entity_id=person.entity_id,
            expected_version=1,
            reason="A synthetic withdrawal.",
            idempotency_key="http-entity-archive-0001",
        ),
        Capability.ENTITIES_RESTORE: RestoreEntity(
            entity_id=archived.entity_id,
            expected_version=archived.version,
            reason="A synthetic restoration.",
            idempotency_key="http-entity-restore-0001",
        ),
        Capability.ENTITIES_IDENTIFIERS_BIND: BindEntityIdentifier(
            entity_id=person.entity_id,
            expected_version=1,
            namespace=CallerNamespace.TEAMS_USER_ID,
            display_value="http-teams-user",
            effective_from=datetime(2026, 8, 2, 12, tzinfo=UTC),
            reason="A synthetic binding.",
            idempotency_key="http-entity-bind-0001",
        ),
        Capability.ENTITIES_IDENTIFIERS_RETIRE: RetireEntityIdentifier(
            entity_id=person.entity_id,
            expected_version=1,
            identifier_id=identifier_id,
            expected_identifier_version=1,
            reason="A synthetic retirement.",
            idempotency_key="http-entity-retire-identifier-0001",
        ),
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: SupersedeEntityIdentifier(
            entity_id=person.entity_id,
            expected_version=1,
            identifier_id=identifier_id,
            expected_identifier_version=1,
            namespace=CallerNamespace.EMAIL,
            display_value="http.person.new@example.invalid",
            reason="A synthetic replacement.",
            idempotency_key="http-entity-supersede-identifier-0001",
        ),
        Capability.ENTITIES_ALIASES_ADD: AddEntityAlias(
            entity_id=person.entity_id,
            expected_version=1,
            alias_type=AliasType.INITIALS,
            display_value="PP",
            reason="A synthetic addition.",
            idempotency_key="http-entity-add-alias-0001",
        ),
        Capability.ENTITIES_ALIASES_RETIRE: RetireEntityAlias(
            entity_id=person.entity_id,
            expected_version=1,
            alias_id=alias_id,
            expected_alias_version=1,
            reason="A synthetic retirement.",
            idempotency_key="http-entity-retire-alias-0001",
        ),
        Capability.ENTITIES_ALIASES_SUPERSEDE: SupersedeEntityAlias(
            entity_id=person.entity_id,
            expected_version=1,
            alias_id=alias_id,
            expected_alias_version=1,
            alias_type=AliasType.NICKNAME,
            display_value="HTTP Buddy",
            reason="A synthetic correction.",
            idempotency_key="http-entity-supersede-alias-0001",
        ),
        # The directed-relationship family, written as the commands the payload
        # table above must normalise to. `assignment_type` and
        # `relationship_type` are spelled here as domain members because that is
        # what the caller's strings have to *become*: a normalisation that
        # passed `"team_membership"` through unconverted would satisfy a
        # comparison written in strings and fail this one.
        Capability.ENTITIES_ASSIGNMENTS_LIST: ListEntityAssignments(entity_id=person.entity_id),
        Capability.ENTITIES_ASSIGNMENTS_CREATE: CreateEntityAssignment(
            entity_id=person.entity_id,
            expected_entity_version=1,
            assignment_type=AssignmentType.TEAM_MEMBERSHIP,
            idempotency_key="http-assignment-create-0001",
        ),
        Capability.ENTITIES_ASSIGNMENTS_REVISE: ReviseEntityAssignment(
            assignment_id=revise_assignment,
            expected_version=1,
            role="Synthetic Revised Role",
            idempotency_key="http-assignment-revise-0001",
        ),
        Capability.ENTITIES_ASSIGNMENTS_END: EndEntityAssignment(
            assignment_id=end_assignment,
            expected_version=1,
            reason="A synthetic withdrawal.",
            end_now=True,
            idempotency_key="http-assignment-end-0001",
        ),
        Capability.ENTITIES_RELATIONSHIPS_CREATE: CreateEntityRelationship(
            from_entity_id=person.entity_id,
            expected_from_version=1,
            relationship_type=EntityRelationshipType.MEMBER_OF,
            to_entity_id=organization.entity_id,
            expected_to_version=1,
            idempotency_key="http-relationship-create-0001",
        ),
        Capability.ENTITIES_RELATIONSHIPS_REVISE: ReviseEntityRelationship(
            relationship_id=revise_edge,
            expected_version=1,
            idempotency_key="http-relationship-revise-0001",
        ),
        Capability.ENTITIES_RELATIONSHIPS_END: EndEntityRelationship(
            relationship_id=end_edge,
            expected_version=1,
            reason="A synthetic withdrawal.",
            end_now=True,
            idempotency_key="http-relationship-end-0001",
        ),
        Capability.ENTITIES_OBSERVATIONS_LIST: ListEntityObservations(),
        Capability.ENTITIES_OBSERVE: ObserveEntityMention(
            kind=ObservationKind.USER_STATEMENT,
            authority=ObservationAuthority.USER_AUTHORED_STATEMENT,
            observed_value="Parity Person",
            mention_display_name="Parity Person",
            capture_id="cap_httpobserve0001",
            capture_version_id="capver_httpobserve0001",
            observed_at=datetime(2026, 8, 2, 10, tzinfo=UTC),
            idempotency_key="http-entities-observe-0001",
        ),
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: ResolveUnresolvedMention(
            observation_id=staged_mention(scene),
            expected_resolution_version=0,
            disposition=ResolutionDisposition.DEFER,
            reason="there is not enough identity evidence yet",
            idempotency_key="http-entities-resolve-0001",
        ),
        # The Relationship Memory plane, written as the commands the payload
        # table above must normalise to. The vocabulary members and the datetime
        # are spelled here as domain values because that is what the caller's
        # strings have to *become*: a normalisation that passed `"personal_detail"`
        # or `"2026-08-02T10:00:00Z"` through unconverted would satisfy a
        # comparison written in strings and fail this one.
        Capability.RELATIONSHIP_MEMORY_CREATE: CreateRelationshipMemory(
            entity_id=person.entity_id,
            statement="A synthetic memory-plane note",
            idempotency_key="http-memory-create-0001",
            kind=MemoryKind.PERSONAL_DETAIL,
            observed_at=datetime(2026, 8, 2, 10, tzinfo=UTC),
        ),
        Capability.RELATIONSHIP_MEMORY_PROPOSE: ProposeRelationshipMemory(
            entity_id=person.entity_id,
            expected_entity_version=person.version,
            statement="A synthetic produced candidate",
            evidence=({"role": "direct", "entity_observation_id": staged_mention(scene)},),
            kind=MemoryKind.PERSONAL_DETAIL,
        ),
        Capability.ENTITIES_PROPOSALS_CREATE: CreateEntityProposal(
            kind=EntityProposalKind.RECORD_ALIAS,
            payload={
                "entity_id": person.entity_id,
                "alias_type": "initials",
                "display_value": "PP",
            },
            evidence=({"role": "direct", "entity_observation_id": staged_mention(scene)},),
        ),
        Capability.ENTITIES_MERGE_PREVIEW: PreviewEntityMerge(
            survivor_entity_id=person.entity_id,
            expected_survivor_version=person.version,
            merged_away=(
                {"entity_id": organization.entity_id, "expected_version": organization.version},
            ),
            reason="A synthetic identity correction.",
        ),
        Capability.ENTITIES_MERGE: MergeEntities(
            preview_id="eipv_httpwire01httpwire01",
            preview_digest="0" * 64,
            reason="A synthetic identity correction.",
        ),
        Capability.ENTITIES_IDENTITY_HISTORY: GetEntityIdentityHistory(
            entity_id=person.entity_id,
            page_size=10,
        ),
        Capability.ENTITIES_SPLIT_PREVIEW: PreviewEntitySplit(
            source_identity_operation_id=make_identifier(
                IdKind.ENTITY_IDENTITY_OPERATION, "httpwiresplitsource"
            ),
            reason="A synthetic identity correction reversal.",
        ),
        Capability.ENTITIES_SPLIT: SplitEntity(
            preview_id="eipv_httpwire02httpwire02",
            preview_digest="1" * 64,
            reason="A synthetic identity correction reversal.",
        ),
        Capability.RELATIONSHIP_MEMORY_GET: GetRelationshipMemory(
            memory_id=MEMORY_ID, include_statement=True
        ),
        Capability.RELATIONSHIP_MEMORY_LIST: ListRelationshipMemories(
            entity_id=person.entity_id,
            kinds=(MemoryKind.PERSONAL_DETAIL,),
            lifecycle=MemoryLifecycle.ACTIVE,
            page_size=10,
        ),
        Capability.RELATIONSHIP_MEMORY_SEARCH: SearchRelationshipMemories(
            query="synthetic", page_size=10
        ),
        Capability.RELATIONSHIP_MEMORY_HISTORY: GetRelationshipMemoryHistory(
            memory_id=MEMORY_ID, page_size=10
        ),
        Capability.RELATIONSHIP_MEMORY_REVISE: ReviseRelationshipMemory(
            memory_id=MEMORY_ID,
            expected_version=1,
            statement="A synthetic memory-plane note, revised",
            idempotency_key="http-memory-revise-0001",
            correction_reason="the contract table revised it",
        ),
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: ArchiveRelationshipMemory(
            memory_id=MEMORY_ID,
            expected_version=1,
            idempotency_key="http-memory-archive-0001",
        ),
        Capability.RELATIONSHIP_MEMORY_RESTORE: RestoreRelationshipMemory(
            memory_id=MEMORY_ID,
            expected_version=1,
            idempotency_key="http-memory-restore-0001",
        ),
        Capability.MEETINGS_CREATE: CreateMeeting(
            title="A synthetic HTTP meeting",
            start_at=datetime(2026, 8, 3, 9, tzinfo=UTC),
            timezone_name="UTC",
            idempotency_key="http-meetings-create-0001",
        ),
        Capability.MEETINGS_READ: ReadMeeting(meeting_id=scene.meeting_id),
        Capability.MEETINGS_LIST: ListMeetings(page_size=10),
        Capability.MEETINGS_SEARCH: SearchMeetings(query="synthetic", page_size=10),
        Capability.MEETINGS_UPDATE: UpdateMeeting(
            meeting_id=scene.meeting_id,
            expected_version=1,
            idempotency_key="http-meetings-update-0001",
            title="A synthetic meeting, retitled",
        ),
        Capability.MEETINGS_SERIES_UPDATE: UpdateMeetingSeries(
            meeting_series_id=scene.meeting_series_id,
            expected_version=1,
            idempotency_key="http-meetings-series-update-0001",
            title="A synthetic meeting series, retitled",
        ),
        Capability.MEETINGS_PROVIDER_BIND: BindMeetingProvider(
            action="bind",
            meeting_id=scene.meeting_id,
            expected_version=1,
            idempotency_key="http-meetings-provider-bind-0001",
            calendar_ref="cal-synthetic",
            ical_uid="uid-http@example.invalid",
        ),
        Capability.MEETINGS_PROVIDER_REVIEW: ReviewMeetingProviders(page_size=10),
        Capability.MEETINGS_PROVIDER_RECONCILE: ReconcileMeetingProviders(
            items=({"action": "no_provider_event", "meeting_id": scene.meeting_id},),
            idempotency_key="http-meetings-provider-reconcile-0001",
        ),
        Capability.RECORD_EVENTS_LIST: ListRecordEvents(page_size=10),
        Capability.KNOWLEDGE_ASSERTIONS_READ: ReadKnowledgeAssertion(
            assertion_id="kasr_httpknowledge000001"
        ),
        Capability.KNOWLEDGE_ASSERTIONS_LIST: ListKnowledgeAssertions(page_size=10),
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: SearchKnowledgeAssertions(
            query="synthetic", page_size=10
        ),
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: GetKnowledgeAssertionHistory(
            assertion_id="kasr_httpknowledge000001"
        ),
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: RevealKnowledgeAssertion(
            assertion_id="kasr_httpknowledge000001"
        ),
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: CreateKnowledgeAssertion(
            subject_kind=KnowledgeSubjectKind.PRINCIPAL,
            subject_id=scene.principal.principal_id,
            predicate_code="policy.requirement",
            value="A synthetic knowledge value",
            idempotency_key="http-knowledge-create-0001",
        ),
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: SubmitKnowledgeAssertion(
            source_profile_id="kdsp_httpknowledge0001",
            external_run_id="http-run",
            external_candidate_id="http-candidate",
            subject_kind=KnowledgeSubjectKind.PRINCIPAL,
            subject_id=scene.principal.principal_id,
            predicate_code="policy.requirement",
            value="A http observed value",
            effective_from=datetime(2026, 10, 1, tzinfo=UTC),
            evidence=(
                {
                    "identity_kind": "external_object",
                    "external_object_id": "http-object",
                    "content_hash": "c" * 64,
                    "role": "direct",
                },
            ),
            trigger_event_ids=("rcev_httpknowledge0001",),
        ),
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: CheckpointKnowledgeDiscovery(
            source_profile_id="kdsp_httpknowledge0001",
            expected_version=0,
            external_run_id="http-run",
            submitted_candidate_count=1,
            checkpoint_kind=KnowledgeCheckpointKind.SYNTHETIC,
            private_envelope="http-opaque-state",
            idempotency_key="http-knowledge-checkpoint",
        ),
        Capability.RECORD_EVENTS_PROVENANCE: GetRecordEventProvenance(
            event_id="rcev_httpknowledge0001"
        ),
        # Record lineage S1, the Issue plane.
        Capability.ISSUES_CREATE: CreateIssue(
            title="A http issue", idempotency_key="http-issues-create-0001"
        ),
        Capability.ISSUES_READ: ReadIssue(issue_id="sit_httpissue0001"),
        Capability.ISSUES_LIST: ListIssues(),
        Capability.ISSUES_UPDATE: UpdateIssue(
            issue_id="sit_httpissue0001",
            expected_version=1,
            idempotency_key="http-issues-update-0001",
            title="A http issue, retitled",
        ),
        Capability.ISSUES_PROJECT_LINKS_ADD: AddIssueProjectLink(
            issue_id="sit_httpissue0001",
            project_id="prj_httpproject0001",
            expected_membership_revision=0,
            idempotency_key="http-issues-project-links-add-0001",
        ),
        Capability.ISSUES_PROJECT_LINKS_END: EndIssueProjectLink(
            issue_id="sit_httpissue0001",
            project_id="prj_httpproject0001",
            expected_membership_revision=1,
            idempotency_key="http-issues-project-links-end-0001",
            reason="the http issue left the project",
        ),
        # Record lineage S1, memberships, associations, the reverse read and note history.
        Capability.ISSUES_MEMBERSHIPS_ADD: AddIssueMembership(
            issue_id="sit_httpissue0001",
            member={"family": "task", "record_id": "tsk_httptask00001"},
            role="work",
            idempotency_key="http-issues-memberships-add-0001",
        ),
        Capability.ISSUES_MEMBERSHIPS_END: EndIssueMembership(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-issues-memberships-end-0001",
            reason="the http task left the issue",
        ),
        Capability.RECORDS_ASSOCIATIONS_ASSERT: AssertRecordAssociation(
            from_record={"family": "commitment", "record_id": "cmt_httpcommitment01"},
            to_record={"family": "meeting_note_version", "record_id": "mnote_httpnote00001"},
            relation_type="originated_from",
            idempotency_key="http-records-associations-assert-0001",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_CORRECT: CorrectRecordAssociation(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-records-associations-correct-0001",
            reason="the http origin passage was narrowed",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_END: EndRecordAssociation(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-records-associations-end-0001",
            reason="the http association was wrong",
        ),
        Capability.RECORDS_LINEAGE: ReadRecordLineage(
            origin={"family": "task", "record_id": "tsk_httptask00001"}
        ),
        Capability.MEETINGS_NOTES_VERSIONS: ListMeetingNoteVersions(
            meeting_id="mtg_httpmeeting0001"
        ),
        Capability.MEETINGS_NOTES_READ_VERSION: ReadMeetingNoteVersion(
            meeting_id="mtg_httpmeeting0001", note_version_id="mnote_httpnote00001"
        ),
        # Record lineage S2.
        Capability.ISSUES_CLOSE: CloseIssue(
            issue_id="sit_httpissue0001",
            expected_version=1,
            idempotency_key="http-issues-close-0001",
            outcome="the http issue was resolved",
            closure_evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "resolution",
                },
            ),
        ),
        Capability.ISSUES_REOPEN: ReopenIssue(
            issue_id="sit_httpissue0001",
            expected_version=2,
            idempotency_key="http-issues-reopen-0001",
            reason="the http issue recurred",
        ),
        Capability.ISSUES_CLOSURE_READINESS: ReadIssueClosureReadiness(
            issue_id="sit_httpissue0001"
        ),
        Capability.ISSUES_MEMBERSHIPS_CORRECT: CorrectIssueMembership(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-issues-memberships-correct-0001",
            reason="the http task was resolved",
        ),
        Capability.ISSUES_HANDOFFS_RECORD: RecordIssueHandoff(
            issue_id="sit_httpissue0001",
            commitment_id="cmt_httpcommitment01",
            from_side="counterparty",
            effective_at="2026-08-09T12:00:00+00:00",
            reason="the http counterparty handed back",
            evidence_anchor={
                "family": "meeting_note_version",
                "root_id": "mtg_httpmeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_httpnote00001",
                "source_sha256": "a" * 64,
                "role": "handoff",
            },
            idempotency_key="http-issues-handoffs-record-0001",
        ),
        Capability.ISSUES_HANDOFFS_LIST: ListIssueHandoffs(issue_id="sit_httpissue0001"),
        Capability.ISSUES_WORK_CREATE_TASK: CreateIssueWorkTask(
            issue_id="sit_httpissue0001",
            idempotency_key="http-issues-work-create-task-0001",
            task={"title": "the http task", "origin_kind": "direct_principal"},
        ),
        Capability.ISSUES_WORK_CREATE_COMMITMENT: CreateIssueWorkCommitment(
            issue_id="sit_httpissue0001",
            idempotency_key="http-issues-work-create-commitment-0001",
            commitment={
                "counterparty_entity_id": "ent_httpcounterparty01",
                "direction": "owed_to_principal",
                "summary": "the http commitment",
                "origin_evidence_ref": "cap_httporigin00001",
            },
        ),
        # Record lineage S3 (S3 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONTEST: ContestRecordAssociation(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-records-associations-contest-0001",
            reason="the http association is disputed",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "role": "contradicts",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: ReinstateRecordAssociation(
            link_id="irl_httplink00001",
            expected_revision=2,
            idempotency_key="http-records-associations-reinstate-0001",
            reason="the http dispute was resolved",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_httpmeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_httpnote00001",
                    "source_sha256": "a" * 64,
                    "role": "corroborates",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_HISTORY: ReadRecordAssociationHistory(
            link_id="irl_httplink00001"
        ),
        Capability.ISSUES_HISTORY: ReadIssueHistory(issue_id="sit_httpissue0001"),
        Capability.ISSUES_TIMELINE: ReadIssueTimeline(issue_id="sit_httpissue0001"),
        Capability.ISSUES_HANDOFFS_CORRECT: CorrectIssueHandoff(
            handoff_id="ihnd_httphandoff0001",
            action="void",
            reason="the http handoff did not happen",
            evidence_anchor={
                "family": "meeting_note_version",
                "root_id": "mtg_httpmeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_httpnote00001",
                "source_sha256": "a" * 64,
                "role": "contradicts",
            },
            idempotency_key="http-issues-handoffs-correct-0001",
        ),
        Capability.RECORDS_BACKFILL_PLAN: PlanLineageBackfill(
            idempotency_key="http-records-backfill-plan-0001"
        ),
        Capability.RECORDS_BACKFILL_REPORT: ReportLineageBackfill(run_id="lbfr_httprun000001"),
        # Record lineage S4 (S4 contract section 7).
        Capability.PROGRAMS_MEMBERS_RESOLVE: ResolveProgramMembers(
            program_entity_ids=("ent_httpprogram00001",)
        ),
        Capability.PROGRAMS_OVERVIEW: ReadProgramOverview(
            program_entity_ids=("ent_httpprogram00001",)
        ),
        Capability.COMMITMENTS_V2_READ: ReadCommitmentV2(commitment_id="cmt_httpcommit000001"),
        Capability.COMMITMENTS_V2_LIST: ListCommitmentsV2(project_ids=("prj_httpproject00001",)),
        Capability.COMMITMENTS_V2_SEARCH: SearchCommitmentsV2(query="http"),
        Capability.COMMITMENTS_V2_WAITING_ON: WaitingOnV2(),
        Capability.REPORTS_MANIFEST: ReadReportManifest(report_id="rpt_httpreport000001"),
        # Record lineage S3.1 (S3.1 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: ConfirmRecordAssociation(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-records-associations-confirm-0001",
            reason="the http association was confirmed",
        ),
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: ConfirmIssueMembership(
            link_id="irl_httplink00001",
            expected_revision=1,
            idempotency_key="http-issues-memberships-confirm-0001",
            reason="the http membership was confirmed",
        ),
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: ConfirmIssueProjectLink(
            issue_id="sit_httpissue0001",
            project_id="prj_httpproject0001",
            expected_membership_revision=1,
            idempotency_key="http-issues-project-links-confirm-0001",
            reason="the http project link was confirmed",
        ),
        Capability.RECORDS_LINEAGE_RELATED: ReadRelatedRecords(
            seeds=({"family": "task", "record_id": "tsk_httptask00001"},)
        ),
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: ImportSchedulePublication(
            project_id="prj_httpproject0001",
            series_name="Http master schedule",
            enrollment_id=scene.enrollment.enrollment_id,
            source_object_id="obj_httpobject0001",
            source_version_id="ver_httpversion0001",
            publication_role="update",
            idempotency_key="http-schedule-import-0001",
        ),
        Capability.SCHEDULE_SERIES_LIST: ListScheduleSeries(project_id="prj_httpproject0001"),
        Capability.SCHEDULE_PUBLICATIONS_LIST: ListSchedulePublications(
            series_id="sser_httpseries0001"
        ),
        Capability.SCHEDULE_PUBLICATIONS_READ: ReadSchedulePublication(
            publication_id="spub_httppublic001"
        ),
        Capability.SCHEDULE_ACTIVITIES_LIST: ListScheduleActivities(
            publication_id="spub_httppublic001"
        ),
        Capability.SCHEDULE_ACTIVITIES_HISTORY: ReadScheduleActivityHistory(
            schedule_activity_id="sact_httpactivity01"
        ),
        Capability.SCHEDULE_CHANGES_LIST: ListScheduleChanges(
            from_publication_id="spub_httppublic001", to_publication_id="spub_httppublic002"
        ),
        # Schedule Scenarios S6-3: synthetic plane samples.
        **scenario_commands("http"),
        # Files workspace WP5: synthetic plane samples.
        **files_commands("http"),
        **publication_commands("http"),
        **communications_commands("http"),
        **schedule_p6_commands("http"),
        **project_reports_commands("http"),
        **meeting_context_commands("http"),
        **status_override_commands("http"),
        **meeting_record_commands("http"),
        **semantic_search_commands("http"),
        **standup_signals_commands("http"),
        **notebook_reads_commands("http"),
        **prep_commands(scene.meeting_id, prep_plan_id("http")),
    }


def document_for(capability: Capability, scene: Scene, payload: dict[str, Any]) -> dict[str, Any]:
    """The request document: the common envelope, and the payload beside it."""
    return {
        "request_id": f"req-{capability.value}",
        "purpose": a_permitted_purpose(capability).value,
        "principal_id": scene.principal.principal_id,
        "requested_at": "2026-08-02T12:00:00Z",
        "payload": payload,
    }


class RecordingService(ApplicationService):
    """The real service, keeping every envelope it returned.

    A subclass rather than a wrapper because the transport is typed against
    `ApplicationService` and a duck would need a cast; overriding the one public
    method and delegating to it changes no behaviour, which is what makes the
    recorded envelope the same object the caller received.
    """

    def __init__(self, world: World, providers: FakeProviders) -> None:
        # `ApplicationService` takes no `SourceProviders`: the lookup comes from
        # the unit of work, so the adapters go into the `World` the fake reads.
        world.providers = providers
        super().__init__(
            unit_of_work=lambda: FakeUnitOfWork(world),
            limits=DEFAULT_LIMITS,
            clock=lambda: WHEN,
            # The same store the `World` holds, so a document staged into the
            # world and one written through this service are the same bytes.
            managed_store=world.managed_store,
            task_management_unit_of_work=lambda: FakeTaskManagementUnitOfWork(world),
            commitment_management_unit_of_work=lambda: FakeCommitmentManagementUnitOfWork(world),
            # Composed on the same argument again (PC-CM-IMP-WP04): this suite
            # quantifies over every `Capability` and asserts each is reachable, so a
            # service composed without the Constraint unit of work would have it
            # asserting reachability for the `constraints.` names it withholds.
            constraint_management_unit_of_work=lambda: FakeConstraintManagementUnitOfWork(world),
            # Composed, for the same reason the managed store above is: this
            # suite quantifies over every `Capability` and asserts each is
            # reachable, so a service composed *without* the relationship plane
            # would have it asserting reachability for the `entities.` family
            # its own build withholds. It did exactly that until `_entity_plane`
            # gave that family the floor `documents.` already had -- each member
            # answered `200` here while `capabilities.get` on the same process
            # reported it `not_implemented`, and this suite asserted the `200`.
            relationship_intelligence_enabled=True,
            # And its write half, on exactly the same argument one line up: the
            # thirty-eight `entities.` writes are withheld by a second switch, so a
            # service composed with the plane and without this one would have
            # this suite asserting reachability for names its own build refuses.
            relationship_intelligence_writes_enabled=True,
            producer_origins=ProducerOriginRegistry(world.producer_origins),
            # WP05b: composed for the same reason, so `reports.hold.place` is
            # reachable (an uncomposed build refuses it `unavailable`).
            report_preservation_store=InMemoryReportContentStore(
                ReportContentNamespace.PRESERVATION
            ),
        )
        self.envelopes: list[ResponseEnvelope] = []

    def invoke(
        self,
        metadata: RequestMetadata,
        command: Command,
        *,
        principal: Principal,
        operator_surface: OperatorSurface | None = None,
    ) -> ResponseEnvelope:
        # KLP-WP-04: the HTTP `invoke` route stamps `operator_surface`.
        envelope = super().invoke(
            metadata, command, principal=principal, operator_surface=operator_surface
        )
        self.envelopes.append(envelope)
        return envelope


@pytest.fixture
def staged(scene: Scene) -> tuple[Scene, KnowledgeRecord]:
    """A scene with a search page and a stored record, so every capability succeeds."""
    scene.world.searches[scene.enrollment.enrollment_id] = staged_search(scene)
    return scene, staged_record(scene)


@pytest.fixture
def service(staged: tuple[Scene, KnowledgeRecord]) -> RecordingService:
    scene, _ = staged
    return RecordingService(scene.world, scene.providers)


@pytest.fixture
def wire(staged: tuple[Scene, KnowledgeRecord], service: RecordingService) -> Iterator[Wire]:
    scene, _ = staged
    with serve(create_http_app(service, principal=scene.principal)) as client:
        yield client


# ---- reachability and verbatim answers --------------------------------------


@pytest.mark.parametrize("capability", HANDLER_CAPABILITIES, ids=lambda c: c.value)
def test_every_capability_is_reachable_over_http(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    """Every one of them, addressed by name, answering successfully."""
    scene, record = staged
    payload = payloads_for(scene, record)[capability]
    reply = wire.send(capability.value, document_for(capability, scene, payload))
    envelope = reply.document()
    if capability in _UNMAPPED_REVIEWER:
        assert reply.status == 409, reply.body
        assert envelope["error"]["code"] == "conflict"
        assert envelope["error"]["safe_details"] == ["platform_unmapped"]
        return
    if capability in _NOT_FOUND_ON_EMPTY_WORLD:
        assert reply.status == 404, reply.body
        assert envelope["error"]["code"] == "not_found"
        return
    if capability in MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD | (
        SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD
        | STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD
        | NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD
    ):
        # PREPLOOP WP1: no transcript folder is composed here; WP-LMR-2: no local
        # model either.
        assert reply.status == 503, reply.body
        assert envelope["error"]["code"] == "unavailable"
        return
    if capability in _UNSUPPORTED_CAPABILITIES:
        assert reply.status == 501, reply.body
        assert envelope["error"]["code"] == "unsupported"
        assert envelope["request_id"] == f"req-{capability.value}"
        assert envelope["contract_version"] == "v1"
        return
    assert reply.status == 200, reply.body
    assert envelope["error"] is None
    assert envelope["disclosure"] is not None
    assert envelope["request_id"] == f"req-{capability.value}"
    assert envelope["contract_version"] == "v1"


@pytest.mark.parametrize(
    "capability", _UNIMPLEMENTED_CAPABILITIES, ids=lambda capability: capability.value
)
def test_handler_unwired_capabilities_return_the_canonical_http_problem(
    capability: Capability, scene: Scene, wire: Wire
) -> None:
    assert set(Capability) - set(_HANDLERS) == _UNIMPLEMENTED_CAPABILITIES
    assert len(HANDLER_CAPABILITIES) == 200  # PREPLOOP WP1: +2
    reply = wire.send(capability.value, document_for(capability, scene, {}))
    problem = ProblemDetail.model_validate(reply.document())
    assert reply.status == 501
    assert problem.code is ErrorCode.UNSUPPORTED
    assert problem.safe_details == ()
    assert reply.body == problem.to_canonical_json()


def test_constraint_sync_delta_hidden_targets_are_identical_not_found_over_http(
    scene: Scene, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_ConstraintReads, "read_sync_delta", lambda *_args, **_kwargs: None)
    refusals = []
    for project_id, target_id in (
        (scene.constraint_project_id, "csyt_absent00000001"),
        ("prj_foreign00000001", "csyt_foreign0000001"),
        (scene.constraint_project_id, "csyt_otherproject001"),
    ):
        reply = wire.send(
            Capability.CONSTRAINT_SYNC_DELTA.value,
            document_for(
                Capability.CONSTRAINT_SYNC_DELTA,
                scene,
                {"project_id": project_id, "target_id": target_id, "limit": 7},
            ),
        )
        document = reply.document()
        refusals.append(
            (reply.status, document["error"]["code"], document["error"]["safe_details"])
        )
    assert refusals == [(404, ErrorCode.NOT_FOUND.value, [])] * 3


@pytest.mark.parametrize("reference", ["cap_unknown001unknown001", "asrt_unknown01unknown01"])
def test_work_writes_refuse_unknown_or_unaccepted_evidence(
    reference: str, staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    reply = wire.send(
        Capability.TASKS_CREATE.value,
        document_for(
            Capability.TASKS_CREATE,
            scene,
            {
                "title": "Synthetic refused task",
                "origin_evidence_ref": reference,
                "idempotency_key": "evidence-refusal-0001",
            },
        ),
    )
    assert reply.status == 400
    assert reply.document()["error"]["safe_details"] == ["invalid_evidence_reference"]


def test_work_writes_collapse_foreign_evidence_to_the_same_refusal(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    reference = "cap_foreign001foreign001"
    scene.world.work_evidence_refs.add(("prn_foreign001foreign001", reference))
    reply = wire.send(
        Capability.TASKS_CREATE.value,
        document_for(
            Capability.TASKS_CREATE,
            scene,
            {
                "title": "Synthetic refused task",
                "origin_evidence_ref": reference,
                "idempotency_key": "foreign-refusal-0001",
            },
        ),
    )
    assert reply.status == 400
    assert reply.document()["error"]["safe_details"] == ["invalid_evidence_reference"]


def test_commitment_create_refuses_a_superseded_counterparty_without_disclosure(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    commitment = staged_commitment(scene)
    scene.world.current_counterparties.remove(
        (scene.principal.principal_id, commitment.counterparty_entity_id)
    )
    reply = wire.send(
        Capability.COMMITMENTS_CREATE.value,
        document_for(
            Capability.COMMITMENTS_CREATE,
            scene,
            {
                "counterparty_entity_id": commitment.counterparty_entity_id,
                "direction": "owed_to_principal",
                "summary": "Synthetic refused commitment",
                "origin_evidence_ref": "cap_origin0001origin0001",
                "idempotency_key": "superseded-counterparty-refusal-0001",
            },
        ),
    )
    assert reply.status == 404
    assert reply.document()["error"]["code"] == "not_found"
    assert reply.document()["error"]["safe_details"] == ["counterparty_entity_id"]


@pytest.mark.parametrize(
    ("capability", "payload_factory"),
    [
        (
            Capability.TASKS_CREATE,
            lambda scene, reference: {
                "title": "Replay survives superseded evidence",
                "origin_evidence_ref": reference,
                "idempotency_key": "task-create-superseded-0001",
            },
        ),
        (
            Capability.TASKS_TRANSITION,
            lambda scene, reference: {
                "task_id": staged_task(scene).task_id,
                "to_state": "completed",
                "expected_version": staged_task(scene).version,
                "closure_evidence_ref": reference,
                "idempotency_key": "task-close-superseded-0001",
            },
        ),
        (
            Capability.COMMITMENTS_CREATE,
            lambda scene, reference: {
                "counterparty_entity_id": staged_commitment(scene).counterparty_entity_id,
                "direction": "owed_by_principal",
                "summary": "Replay survives superseded evidence",
                "origin_evidence_ref": reference,
                "idempotency_key": "commitment-create-superseded-0001",
            },
        ),
        (
            Capability.COMMITMENTS_CLOSE,
            lambda scene, reference: {
                "commitment_id": staged_commitment(scene).commitment_id,
                "expected_version": staged_commitment(scene).version,
                "closure_evidence_ref": reference,
                "idempotency_key": "commitment-close-superseded-0001",
            },
        ),
    ],
    ids=lambda value: value.value if isinstance(value, Capability) else None,
)
def test_exact_work_replay_precedes_mutable_evidence_eligibility(
    capability: Capability,
    payload_factory: Callable[[Scene, str], dict[str, object]],
    staged: tuple[Scene, KnowledgeRecord],
    wire: Wire,
) -> None:
    scene, _ = staged
    reference = issue_identifier(IdKind.ASSERTION)
    scene.world.work_evidence_refs.add((scene.principal.principal_id, reference))
    payload = payload_factory(scene, reference)

    first = wire.send(capability.value, document_for(capability, scene, payload))
    assert first.status == 200, first.body
    scene.world.work_evidence_refs.remove((scene.principal.principal_id, reference))

    replay = wire.send(capability.value, document_for(capability, scene, payload))
    assert replay.status == 200, replay.body
    assert replay.document()["result"]["replayed"] is True


def test_work_digest_mismatch_conflicts_before_superseded_evidence_lookup(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    reference = issue_identifier(IdKind.ASSERTION)
    scene.world.work_evidence_refs.add((scene.principal.principal_id, reference))
    payload = {
        "title": "Original request",
        "origin_evidence_ref": reference,
        "idempotency_key": "task-create-mismatch-before-evidence-0001",
    }
    assert (
        wire.send(
            Capability.TASKS_CREATE.value,
            document_for(Capability.TASKS_CREATE, scene, payload),
        ).status
        == 200
    )
    scene.world.work_evidence_refs.remove((scene.principal.principal_id, reference))
    payload["title"] = "Different normalized request"

    mismatch = wire.send(
        Capability.TASKS_CREATE.value,
        document_for(Capability.TASKS_CREATE, scene, payload),
    )
    assert mismatch.status == 409
    assert mismatch.document()["error"]["safe_details"] == ["idempotency_key"]


@pytest.mark.parametrize(
    "capability",
    [
        Capability.TASKS_LIST,
        Capability.TASKS_SEARCH,
        Capability.TASKS_HISTORY,
        Capability.COMMITMENTS_LIST,
        Capability.COMMITMENTS_SEARCH,
        Capability.COMMITMENTS_HISTORY,
        Capability.COMMITMENTS_WAITING_ON,
    ],
)
def test_absent_work_cursor_is_one_safe_typed_conflict(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    task = staged_task(scene)
    commitment = staged_commitment(scene)
    cursor = (
        issue_identifier(IdKind.TASK_HISTORY)
        if capability is Capability.TASKS_HISTORY
        else issue_identifier(IdKind.COMMITMENT_HISTORY)
        if capability is Capability.COMMITMENTS_HISTORY
        else issue_identifier(IdKind.TASK)
        if capability in {Capability.TASKS_LIST, Capability.TASKS_SEARCH}
        else issue_identifier(IdKind.COMMITMENT)
    )
    payload: dict[str, object] = {"after": cursor}
    if capability is Capability.TASKS_SEARCH:
        payload["query"] = "synthetic"
    elif capability is Capability.TASKS_HISTORY:
        payload["task_id"] = task.task_id
    elif capability is Capability.COMMITMENTS_SEARCH:
        payload["query"] = "synthetic"
    elif capability is Capability.COMMITMENTS_HISTORY:
        payload["commitment_id"] = commitment.commitment_id

    reply = wire.send(capability.value, document_for(capability, scene, payload))
    assert reply.status == 409
    assert reply.document()["error"]["safe_details"] == ["cursor"]


def test_waiting_on_returns_only_accepted_commitments(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    proposed = replace(
        staged_commitment(scene),
        direction=CommitmentDirection.OWED_TO_PRINCIPAL,
    )
    accepted = replace(
        proposed,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        evidence_state=ContinuityEvidenceState.ACCEPTED,
        accepted_by_review_decision_id=issue_identifier(IdKind.REVIEW_DECISION),
    )
    scene.world.commitments_v2[:] = [proposed, accepted]

    reply = wire.send(
        Capability.COMMITMENTS_WAITING_ON.value,
        document_for(Capability.COMMITMENTS_WAITING_ON, scene, {}),
    )

    assert reply.status == 200
    rows = reply.document()["result"]["waiting_on"]
    assert [row["commitment_id"] for row in rows] == [accepted.commitment_id]


def test_fake_work_repositories_refuse_foreign_cursor_anchors(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    scene, _ = staged
    task = staged_task(scene)
    commitment = staged_commitment(scene)
    foreign_principal = "prn_foreign001foreign001"
    foreign_task = replace(
        task, task_id=issue_identifier(IdKind.TASK), principal_id=foreign_principal
    )
    foreign_task_history = replace(
        scene.world.task_history_v2[0],
        history_id=issue_identifier(IdKind.TASK_HISTORY),
        task_id=foreign_task.task_id,
        principal_id=foreign_principal,
    )
    foreign_commitment = replace(
        commitment,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        principal_id=foreign_principal,
    )
    foreign_commitment_history = replace(
        scene.world.commitment_history_v2[0],
        history_id=issue_identifier(IdKind.COMMITMENT_HISTORY),
        commitment_id=foreign_commitment.commitment_id,
        principal_id=foreign_principal,
    )
    scene.world.tasks_v2.append(foreign_task)
    scene.world.task_history_v2.append(foreign_task_history)
    scene.world.commitments_v2.append(foreign_commitment)
    scene.world.commitment_history_v2.append(foreign_commitment_history)
    unit_of_work = FakeUnitOfWork(scene.world)

    with pytest.raises(WorkCursorError):
        unit_of_work.tasks.list_tasks(
            scene.principal.principal_id, after=foreign_task.task_id, limit=10
        )
    with pytest.raises(WorkCursorError):
        unit_of_work.tasks.search(
            scene.principal.principal_id, "synthetic", 10, after=foreign_task.task_id
        )
    with pytest.raises(WorkCursorError):
        unit_of_work.tasks.list_history(
            scene.principal.principal_id,
            task.task_id,
            10,
            after=foreign_task_history.history_id,
        )
    with pytest.raises(WorkCursorError):
        unit_of_work.commitments.list_commitments(
            scene.principal.principal_id,
            after=foreign_commitment.commitment_id,
            limit=10,
        )
    with pytest.raises(WorkCursorError):
        unit_of_work.commitments.search(
            scene.principal.principal_id,
            "synthetic",
            10,
            after=foreign_commitment.commitment_id,
        )
    with pytest.raises(WorkCursorError):
        unit_of_work.commitments.list_history(
            scene.principal.principal_id,
            commitment.commitment_id,
            10,
            after=foreign_commitment_history.history_id,
        )


def test_fake_work_cursors_are_bound_to_the_complete_result_predicate(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    scene, _ = staged
    principal_id = scene.principal.principal_id
    task = staged_task(scene)
    task_anchor = replace(
        task,
        task_id=issue_identifier(IdKind.TASK),
        title="needle anchor",
        lifecycle_state=TaskLifecycleState.WAITING,
        priority=TaskPriority.P1,
        created_at=WHEN + timedelta(minutes=2),
        updated_at=WHEN + timedelta(minutes=2),
    )
    task_next = replace(
        task_anchor,
        task_id=issue_identifier(IdKind.TASK),
        title="needle continuation",
        created_at=WHEN + timedelta(minutes=1),
        updated_at=WHEN + timedelta(minutes=1),
    )
    task_wrong_view = replace(
        task_anchor,
        task_id=issue_identifier(IdKind.TASK),
        lifecycle_state=TaskLifecycleState.BLOCKED,
    )
    task_wrong_priority = replace(
        task_anchor,
        task_id=issue_identifier(IdKind.TASK),
        title="priority-only mismatch",
        priority=TaskPriority.P2,
    )
    task_archived = replace(
        task_anchor,
        task_id=issue_identifier(IdKind.TASK),
        archived_at=WHEN,
    )
    task_wrong_query = replace(
        task_anchor,
        task_id=issue_identifier(IdKind.TASK),
        title="different result set",
        created_at=WHEN,
        updated_at=WHEN,
    )
    scene.world.tasks_v2[:] = [
        task_anchor,
        task_next,
        task_wrong_view,
        task_wrong_priority,
        task_archived,
        task_wrong_query,
    ]
    tasks = FakeUnitOfWork(scene.world).tasks

    list_arguments = {
        "work_view": TaskWorkView.WAITING,
        "priority": TaskPriority.P1,
        "archive_mode": TaskArchiveMode.EXCLUDE,
        "limit": 10,
    }
    for cursor in (
        task_wrong_view.task_id,
        task_wrong_priority.task_id,
        task_archived.task_id,
    ):
        with pytest.raises(WorkCursorError):
            tasks.list_tasks(principal_id, after=cursor, **list_arguments)
    with pytest.raises(WorkCursorError):
        tasks.search(
            principal_id,
            "needle",
            after=task_wrong_query.task_id,
            work_view=TaskWorkView.WAITING,
            archive_mode=TaskArchiveMode.EXCLUDE,
            limit=10,
        )
    assert tasks.list_tasks(principal_id, after=task_anchor.task_id, **list_arguments) == (
        task_next,
        task_wrong_query,
    )
    assert tasks.search(
        principal_id,
        "needle",
        after=task_anchor.task_id,
        work_view=TaskWorkView.WAITING,
        archive_mode=TaskArchiveMode.EXCLUDE,
        limit=10,
    ) == (task_next,)

    commitment = staged_commitment(scene)
    commitment_anchor = replace(
        commitment,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        summary="needle anchor",
        due_at=WHEN + timedelta(days=1),
        created_at=WHEN + timedelta(minutes=2),
        updated_at=WHEN + timedelta(minutes=2),
    )
    commitment_next = replace(
        commitment_anchor,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        summary="needle continuation",
        due_at=WHEN + timedelta(days=2),
        created_at=WHEN + timedelta(minutes=1),
        updated_at=WHEN + timedelta(minutes=1),
    )
    commitment_wrong_direction = replace(
        commitment_anchor,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        direction=CommitmentDirection.OWED_TO_PRINCIPAL,
    )
    commitment_wrong_state = replace(
        commitment_anchor,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        state=CommitmentState.CLOSED,
        closed_at=WHEN,
        closure_evidence_ref="cap_closure0001closure0001",
    )
    commitment_wrong_query = replace(
        commitment_anchor,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        summary="different result set",
    )
    scene.world.commitments_v2[:] = [
        commitment_anchor,
        commitment_next,
        commitment_wrong_direction,
        commitment_wrong_state,
        commitment_wrong_query,
    ]
    commitments = FakeUnitOfWork(scene.world).commitments
    search_arguments = {
        "direction": commitment_anchor.direction,
        "state": CommitmentState.OPEN,
    }
    for cursor in (
        commitment_wrong_direction.commitment_id,
        commitment_wrong_state.commitment_id,
        commitment_wrong_query.commitment_id,
    ):
        with pytest.raises(WorkCursorError):
            commitments.search(
                principal_id,
                "needle",
                10,
                after=cursor,
                **search_arguments,
            )
    assert commitments.search(
        principal_id,
        "needle",
        10,
        after=commitment_anchor.commitment_id,
        **search_arguments,
    ) == (commitment_next,)


def test_work_views_use_trusted_now_civil_bounds_and_stable_cursor_order(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    scene, _ = staged
    principal_id = scene.principal.principal_id
    seed = staged_task(scene)
    day_start = WHEN.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    overdue = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="overdue",
        due_at=day_start - timedelta(minutes=1),
        scheduled_at=None,
        updated_at=day_start - timedelta(days=7),
    )
    # Same civil day, earlier than trusted work_now: Today membership, not Overdue.
    earlier_today = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="earlier today",
        due_at=WHEN - timedelta(minutes=1),
        scheduled_at=None,
        updated_at=day_start - timedelta(days=7),
    )
    today = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="today",
        due_at=WHEN + timedelta(hours=1),
        scheduled_at=None,
        updated_at=day_start - timedelta(days=7),
    )
    due_only = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="due only",
        due_at=WHEN + timedelta(hours=2),
        scheduled_at=None,
        updated_at=day_start - timedelta(days=7),
    )
    scheduled = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="scheduled",
        due_at=None,
        scheduled_at=WHEN + timedelta(hours=2),
        updated_at=day_start - timedelta(days=7),
    )
    future_with_overdue_due = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="future schedule with overdue due",
        due_at=WHEN - timedelta(days=1),
        scheduled_at=day_end + timedelta(hours=1),
        updated_at=day_start - timedelta(days=7),
    )
    recent_first = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="recent first",
        updated_at=WHEN,
    )
    recent_second = replace(
        seed,
        task_id=issue_identifier(IdKind.TASK),
        title="recent second",
        updated_at=WHEN - timedelta(days=1),
    )
    scene.world.tasks_v2[:] = [
        overdue,
        earlier_today,
        today,
        due_only,
        scheduled,
        future_with_overdue_due,
        recent_first,
        recent_second,
    ]
    tasks = FakeUnitOfWork(scene.world).tasks
    bounds = {"work_start": day_start, "work_end": day_end, "work_now": WHEN, "limit": 20}
    overdue_view = tasks.list_tasks(principal_id, work_view=TaskWorkView.OVERDUE, **bounds)
    today_view = tasks.list_tasks(principal_id, work_view=TaskWorkView.TODAY, **bounds)
    upcoming_view = tasks.list_tasks(principal_id, work_view=TaskWorkView.UPCOMING, **bounds)
    assert overdue in overdue_view
    assert overdue not in today_view
    assert earlier_today not in overdue_view
    assert earlier_today in today_view
    assert today in today_view
    # Civil-day UPCOMING admits future schedule even when due is already overdue.
    assert future_with_overdue_due in overdue_view
    assert future_with_overdue_due in upcoming_view
    unscheduled = tasks.list_tasks(principal_id, work_view=TaskWorkView.UNSCHEDULED, limit=20)
    assert due_only in unscheduled
    assert scheduled not in unscheduled
    recent_bounds = {
        "work_start": day_start - timedelta(days=6),
        "work_end": day_end,
        "work_now": WHEN,
        "limit": 20,
    }
    recent = tasks.list_tasks(
        principal_id, work_view=TaskWorkView.RECENTLY_UPDATED, **recent_bounds
    )
    assert recent.index(recent_first) < recent.index(recent_second)
    continuation = tasks.list_tasks(
        principal_id,
        work_view=TaskWorkView.RECENTLY_UPDATED,
        after=recent_first.task_id,
        **recent_bounds,
    )
    assert continuation[0] is recent_second

    commitment = staged_commitment(scene)
    due_open = replace(
        commitment,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        due_at=WHEN + timedelta(hours=1),
    )
    due_closed = replace(
        due_open,
        commitment_id=issue_identifier(IdKind.COMMITMENT),
        state=CommitmentState.CLOSED,
        closed_at=WHEN,
        closure_evidence_ref="cap_closure0001closure0001",
    )
    scene.world.commitments_v2[:] = [due_open, due_closed]
    due = FakeUnitOfWork(scene.world).commitments.list_commitments(
        principal_id,
        work_view=CommitmentWorkView.DUE,
        work_start=day_start,
        work_end=day_end,
        limit=20,
    )
    assert due == (due_open,)


def test_bulk_preview_and_confirm_replay_the_original_receipts(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, record = staged
    task = staged_task(scene)
    mutations = [
        {
            "kind": "update",
            "task_id": task.task_id,
            "expected_version": task.version,
            "values": {"priority": "p1"},
            "clear_fields": [],
        }
    ]
    preview_payload = {"mutations": mutations, "idempotency_key": "bulk-replay-preview-0001"}
    first = wire.send(
        Capability.TASKS_BULK_PREVIEW.value,
        document_for(Capability.TASKS_BULK_PREVIEW, scene, preview_payload),
    ).document()["result"]
    replay = wire.send(
        Capability.TASKS_BULK_PREVIEW.value,
        document_for(Capability.TASKS_BULK_PREVIEW, scene, preview_payload),
    ).document()["result"]
    assert replay == {**first, "replayed": True}
    confirm_payload = {
        "bulk_operation_id": first["bulk_operation_id"],
        "idempotency_key": "bulk-replay-confirm-0001",
        "mutations": mutations,
    }
    confirmed = wire.send(
        Capability.TASKS_BULK_CONFIRM.value,
        document_for(Capability.TASKS_BULK_CONFIRM, scene, confirm_payload),
    ).document()["result"]
    confirmed_replay = wire.send(
        Capability.TASKS_BULK_CONFIRM.value,
        document_for(Capability.TASKS_BULK_CONFIRM, scene, confirm_payload),
    ).document()["result"]
    assert confirmed_replay == {**confirmed, "replayed": True}
    assert confirmed["affected"] == 1
    assert len(confirmed["history_ids"]) == 1
    del record


def test_bulk_confirm_key_is_unique_per_principal_across_operations(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    first_task = staged_task(scene)
    second_task = replace(
        first_task,
        task_id=issue_identifier(IdKind.TASK),
        title="a second synthetic task",
    )
    scene.world.tasks_v2.append(second_task)

    previews: list[tuple[dict[str, object], dict[str, object]]] = []
    for index, (task, priority) in enumerate(((first_task, "p1"), (second_task, "p2")), 1):
        mutation = {
            "kind": "update",
            "task_id": task.task_id,
            "expected_version": task.version,
            "values": {"priority": priority},
            "clear_fields": [],
        }
        preview = wire.send(
            Capability.TASKS_BULK_PREVIEW.value,
            document_for(
                Capability.TASKS_BULK_PREVIEW,
                scene,
                {
                    "mutations": [mutation],
                    "idempotency_key": f"bulk-global-preview-{index:04d}",
                },
            ),
        ).document()["result"]
        previews.append((preview, mutation))

    shared_key = "bulk-global-confirm-0001"
    first_preview, first_mutation = previews[0]
    assert (
        wire.send(
            Capability.TASKS_BULK_CONFIRM.value,
            document_for(
                Capability.TASKS_BULK_CONFIRM,
                scene,
                {
                    "bulk_operation_id": first_preview["bulk_operation_id"],
                    "idempotency_key": shared_key,
                    "mutations": [first_mutation],
                },
            ),
        ).status
        == 200
    )
    second_preview, second_mutation = previews[1]
    before = tuple(scene.world.tasks_v2)
    refused = wire.send(
        Capability.TASKS_BULK_CONFIRM.value,
        document_for(
            Capability.TASKS_BULK_CONFIRM,
            scene,
            {
                "bulk_operation_id": second_preview["bulk_operation_id"],
                "idempotency_key": shared_key,
                "mutations": [second_mutation],
            },
        ),
    )
    assert refused.status == 409
    assert refused.document()["error"]["safe_details"] == ["idempotency_key"]
    assert tuple(scene.world.tasks_v2) == before


def test_follow_up_role_without_a_commitment_is_typed_validation(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    scene.world.work_evidence_refs.add((scene.principal.principal_id, "cap_origin0001origin0001"))
    reply = wire.send(
        Capability.TASKS_CREATE.value,
        document_for(
            Capability.TASKS_CREATE,
            scene,
            {
                "title": "synthetic unlinked follow-up",
                "origin_evidence_ref": "cap_origin0001origin0001",
                "role": "follow_up",
                "idempotency_key": "unlinked-follow-up-0001",
            },
        ),
    )
    assert reply.status == 400
    assert reply.document()["error"]["safe_details"] == ["selector"]


def test_task_read_keeps_terminal_history_link_after_a_later_update(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    task = staged_task(scene)
    transitioned = wire.send(
        Capability.TASKS_TRANSITION.value,
        document_for(
            Capability.TASKS_TRANSITION,
            scene,
            {
                "task_id": task.task_id,
                "to_state": "completed",
                "expected_version": task.version,
                "closure_evidence_ref": "cap_origin0001origin0001",
                "idempotency_key": "terminal-history-transition-0001",
            },
        ),
    ).document()["result"]
    closure_history_id = transitioned["history"]["history_id"]
    terminal = transitioned["task"]
    updated = wire.send(
        Capability.TASKS_UPDATE.value,
        document_for(
            Capability.TASKS_UPDATE,
            scene,
            {
                "task_id": task.task_id,
                "expected_version": terminal["version"],
                "priority": "p1",
                "idempotency_key": "terminal-history-update-0001",
            },
        ),
    )
    assert updated.status == 200
    read = wire.send(
        Capability.TASKS_READ.value,
        document_for(Capability.TASKS_READ, scene, {"task_id": task.task_id}),
    ).document()["result"]["task"]
    assert read["closure_history_id"] == closure_history_id


def test_expired_or_drifted_bulk_confirm_writes_no_task_or_history(
    staged: tuple[Scene, KnowledgeRecord], wire: Wire
) -> None:
    scene, _ = staged
    task = staged_task(scene)
    mutations = [
        {
            "kind": "update",
            "task_id": task.task_id,
            "expected_version": task.version,
            "values": {"priority": "p2"},
            "clear_fields": [],
        }
    ]
    preview = wire.send(
        Capability.TASKS_BULK_PREVIEW.value,
        document_for(
            Capability.TASKS_BULK_PREVIEW,
            scene,
            {"mutations": mutations, "idempotency_key": "bulk-expired-preview-0001"},
        ),
    ).document()["result"]
    key = (scene.principal.principal_id, preview["bulk_operation_id"])
    scene.world.task_bulk_operations[key] = replace(
        scene.world.task_bulk_operations[key], expires_at=WHEN - timedelta(seconds=1)
    )
    before_tasks = tuple(scene.world.tasks_v2)
    before_history = tuple(scene.world.task_history_v2)
    reply = wire.send(
        Capability.TASKS_BULK_CONFIRM.value,
        document_for(
            Capability.TASKS_BULK_CONFIRM,
            scene,
            {
                "bulk_operation_id": preview["bulk_operation_id"],
                "idempotency_key": "bulk-expired-confirm-0001",
                "mutations": mutations,
            },
        ),
    )
    assert reply.status == 409
    assert tuple(scene.world.tasks_v2) == before_tasks
    assert tuple(scene.world.task_history_v2) == before_history

    drift_preview = wire.send(
        Capability.TASKS_BULK_PREVIEW.value,
        document_for(
            Capability.TASKS_BULK_PREVIEW,
            scene,
            {"mutations": mutations, "idempotency_key": "bulk-drift-preview-0001"},
        ),
    ).document()["result"]
    drifted = replace(task, version=task.version + 1, updated_at=WHEN + timedelta(seconds=1))
    scene.world.tasks_v2[:] = [
        drifted if item.task_id == task.task_id else item for item in scene.world.tasks_v2
    ]
    before_drift_confirm = tuple(scene.world.tasks_v2)
    before_drift_history = tuple(scene.world.task_history_v2)
    drift_reply = wire.send(
        Capability.TASKS_BULK_CONFIRM.value,
        document_for(
            Capability.TASKS_BULK_CONFIRM,
            scene,
            {
                "bulk_operation_id": drift_preview["bulk_operation_id"],
                "idempotency_key": "bulk-drift-confirm-0001",
                "mutations": mutations,
            },
        ),
    )
    assert drift_reply.status == 409
    assert tuple(scene.world.tasks_v2) == before_drift_confirm
    assert tuple(scene.world.task_history_v2) == before_drift_history


@pytest.mark.parametrize("capability", HANDLER_CAPABILITIES, ids=lambda c: c.value)
def test_the_body_is_the_envelope_the_application_produced(
    capability: Capability,
    staged: tuple[Scene, KnowledgeRecord],
    service: RecordingService,
    wire: Wire,
) -> None:
    """No reinterpretation: the body is the envelope's own bytes.

    A transport that reshaped a result, added a field, dropped a disclosure, or
    rewrote an error would fail this without anyone having to predict which of
    those it would do.
    """
    scene, record = staged
    payload = payloads_for(scene, record)[capability]
    reply = wire.send(capability.value, document_for(capability, scene, payload))

    assert len(service.envelopes) == 1, "one request reached the application once"
    produced = service.envelopes[0]
    assert reply.body == produced.to_canonical_json()
    if capability in _UNMAPPED_REVIEWER:
        expected_status = 409
    elif capability in _NOT_FOUND_ON_EMPTY_WORLD:
        expected_status = 404
    elif capability in _UNSUPPORTED_CAPABILITIES:
        expected_status = 501
    elif capability in MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD | (
        SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD
        | STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD
        | NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD
    ):
        expected_status = 503
    else:
        expected_status = 200
    assert reply.status == expected_status
    assert produced.correlation_id in reply.body


@pytest.mark.parametrize("capability", HANDLER_CAPABILITIES, ids=lambda c: c.value)
def test_normalisation_builds_the_pair_a_hand_written_request_builds(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """The one validation path, per capability (`SPEC-AC-001`, HTTP's half)."""
    scene, record = staged
    payloads = payloads_for(scene, record)
    document = document_for(capability, scene, payloads[capability])
    capture_id = str(payloads[Capability.CAPTURE_READ]["capture_id"])
    bulk_operation_id = str(payloads[Capability.TASKS_BULK_CONFIRM]["bulk_operation_id"])
    counterparty_entity_id = str(payloads[Capability.COMMITMENTS_CREATE]["counterparty_entity_id"])
    feedback_target_id = str(payloads[Capability.CONTEXT_FEEDBACK]["target_id"])
    metadata, command = normalize(capability.value, document)
    assert (
        command
        == commands_for(
            scene,
            record,
            capture_id,
            bulk_operation_id,
            counterparty_entity_id,
            feedback_target_id,
        )[capability]
    )
    assert metadata == metadata_for(capability, a_permitted_purpose(capability), scene.principal)
    assert metadata.requested_at == WHEN


def test_a_denied_request_still_returns_the_application_envelope(scene: Scene, wire: Wire) -> None:
    """An error is an answer, and it arrives in the same shape as a result."""
    stranger = operator()
    document = document_for(Capability.SOURCES_LIST, scene, {"source_id": scene.source.source_id})
    document["principal_id"] = stranger.principal_id
    reply = wire.send(Capability.SOURCES_LIST.value, document)
    # The acting principal is the process's, not the document's, so the request
    # is allowed on the scene's own scope: the claimed identity changed nothing.
    assert reply.status == 200, reply.body
    assert reply.document()["error"] is None


def test_a_caller_supplied_identity_is_correlation_and_not_authority(
    scene: Scene, wire: Wire
) -> None:
    """`docs/specs` section 8.2, over the wire.

    A caller naming a principal it is not gets the authority of the process it
    is talking to and no more — here, less: the audit records the acting
    principal, not the claimed one.
    """
    claimed = operator()
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    document["principal_id"] = claimed.principal_id
    assert wire.send(Capability.CAPABILITIES_GET.value, document).status == 200
    recorded = {event.principal_id for event in scene.world.audit}
    assert recorded == {scene.principal.principal_id}
    assert claimed.principal_id not in recorded


# ---- status is a function of the error code ----------------------------------


def test_the_status_table_covers_every_public_error_code() -> None:
    """A code with no status would be a `KeyError` in front of a caller."""
    assert set(_STATUS) == set(ErrorCode)


def test_a_denial_is_403_and_an_unknown_record_is_404(scene: Scene, wire: Wire) -> None:
    """Two application answers, two statuses, each read from the code."""
    stranger_scope = document_for(
        Capability.SOURCES_LIST, scene, {"source_id": issue_identifier(IdKind.SOURCE)}
    )
    denied = wire.send(Capability.SOURCES_LIST.value, stranger_scope)
    assert denied.status == 403
    assert denied.document()["error"]["code"] == ErrorCode.DENIED.value

    absent = document_for(
        Capability.KNOWLEDGE_READ,
        scene,
        {
            "knowledge_id": issue_identifier(IdKind.KNOWLEDGE),
            "enrollment_id": scene.enrollment.enrollment_id,
        },
    )
    missing = wire.send(Capability.KNOWLEDGE_READ.value, absent)
    assert missing.status == 404
    assert missing.document()["error"]["code"] == ErrorCode.NOT_FOUND.value


def test_a_store_failure_is_503_and_carries_the_applications_code(scene: Scene, wire: Wire) -> None:
    from my_pa.contracts.ports import EvidenceUnavailableError

    scene.world.failures["coverage"] = EvidenceUnavailableError("the store is unreachable")
    reply = wire.send(
        Capability.SOURCES_LIST.value,
        document_for(Capability.SOURCES_LIST, scene, {"source_id": scene.source.source_id}),
    )
    assert reply.status == 503
    assert reply.document()["error"]["code"] == ErrorCode.UNAVAILABLE.value


# ---- malformed input ---------------------------------------------------------


#: Things a failure report leaks when it is assembled from an exception rather
#: than looked up. None of them may appear in a refusal.
INTERNAL_TEXT = (
    "Traceback",
    "TypeError",
    "ValueError",
    "ValidationError",
    "JSONDecodeError",
    "pydantic",
    "starlette",
    "uvicorn",
    "my_pa",
    "line ",
    'File "',
)


def assert_refused(reply: Any, *, status: int = 400) -> None:  # noqa: ANN401 - a `Reply`
    """A refusal: the right code, the right status, and nothing internal."""
    assert reply.status == status, reply.body
    document = reply.document()
    assert document["code"] == ErrorCode.INVALID_REQUEST.value
    assert document["retry"] == "after_correction"
    assert document["safe_details"] == []
    for fragment in INTERNAL_TEXT:
        assert fragment not in reply.rendered(), f"a refusal disclosed {fragment!r}"


def test_a_body_that_is_not_json_is_refused(wire: Wire) -> None:
    assert_refused(wire.send("capabilities.get", raw="{not json at all"))


def test_a_body_that_is_json_but_not_an_object_is_refused(wire: Wire) -> None:
    assert_refused(wire.send("capabilities.get", raw="[1, 2, 3]"))


def test_the_wrong_content_type_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    assert_refused(wire.send("capabilities.get", document, content_type="text/plain"))


def test_a_missing_content_type_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    assert_refused(wire.send("capabilities.get", document, content_type=None))


def test_a_json_content_type_with_a_charset_is_accepted(scene: Scene, wire: Wire) -> None:
    """The parameter is not the media type. A control for the two tests above."""
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    reply = wire.send("capabilities.get", document, content_type="application/json; charset=utf-8")
    assert reply.status == 200, reply.body


def test_an_unknown_capability_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    assert_refused(wire.send("sources.destroy", document))


def test_an_unbounded_body_is_refused_without_being_read(scene: Scene, wire: Wire) -> None:
    """No declared length, no read. See `_declared_length`."""
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    assert_refused(wire.send("capabilities.get", document, omit_content_length=True))


def test_an_oversized_body_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    document["payload"] = {}
    padding = "x" * MAX_REQUEST_BYTES
    assert_refused(wire.send("capabilities.get", raw=json.dumps({**document, "pad": padding})))


def test_an_unknown_field_in_the_envelope_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    document["principal"] = "prn_0000000000000000"
    assert_refused(wire.send("capabilities.get", document))


def test_an_unknown_field_in_the_payload_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(
        Capability.SOURCES_LIST, scene, {"source_id": scene.source.source_id, "recurse": True}
    )
    assert_refused(wire.send("sources.list", document))


@pytest.mark.parametrize(
    ("field", "malformed"),
    [
        ("bic", [{"kind": "bogus"}]),
        ("responsible", [{"kind": "unresolved"}]),
        ("bic", "principal"),
        ("responsible", {"kind": "principal"}),
        ("bic", [[{"kind": "principal"}]]),
    ],
)
def test_http_refuses_malformed_external_sync_parties(
    scene: Scene, wire: Wire, field: str, malformed: object
) -> None:
    document = document_for(
        Capability.CONSTRAINT_SYNC_PREVIEW,
        scene,
        {
            "project_id": scene.constraint_project_id,
            "external_identity": "synthetic-workbook-identity-0001",
            "normalization_version": "1",
            "rows": [{"external_row_key": "row-1", field: malformed}],
            "idempotency_key": "http-sync-party-invalid-0001",
        },
    )
    reply = wire.send(Capability.CONSTRAINT_SYNC_PREVIEW.value, document)
    assert reply.status == 400
    refusal = reply.document()
    assert refusal["code"] == ErrorCode.INVALID_REQUEST.value
    assert refusal["retry"] == "after_correction"
    assert refusal["safe_details"] == ["selector"]
    for fragment in INTERNAL_TEXT:
        assert fragment not in reply.rendered()


@pytest.mark.parametrize(
    "manual_patch",
    [
        {"description": "x" * 4097},
        {"current_update": "x" * 4097},
        {"reference": "x" * 1025},
        {"bic": [{"kind": "principal"}] * 33},
        {"responsible": [{"kind": "unresolved", "label": "x" * 513}]},
        {"responsible": [{"kind": "unresolved", "label": 42}]},
        {"bic": [{"kind": "unknown"}]},
    ],
)
def test_http_refuses_out_of_contract_manual_sync_patches(
    scene: Scene, wire: Wire, manual_patch: dict[str, object]
) -> None:
    document = document_for(
        Capability.CONSTRAINT_SYNC_RESOLVE,
        scene,
        {
            "project_id": scene.constraint_project_id,
            "conflict_id": "csyc_12345678",
            "resolution": "manual_patch",
            "expected_version": 1,
            "idempotency_key": "http-sync-resolve-bounds-0001",
            "manual_patch": manual_patch,
        },
    )
    reply = wire.send(Capability.CONSTRAINT_SYNC_RESOLVE.value, document)
    assert reply.status == 400
    refusal = reply.document()
    assert refusal["code"] == ErrorCode.INVALID_REQUEST.value
    assert refusal["retry"] == "after_correction"
    assert refusal["safe_details"] in (["text"], ["selector"])
    for fragment in INTERNAL_TEXT:
        assert fragment not in reply.rendered()


@pytest.mark.parametrize(
    "manual_patch",
    [
        {"description": "x" * 4096},
        {"current_update": "x" * 4096},
        {"reference": "x" * 1024},
        {"bic": [{"kind": "principal"}] * 32},
        {"responsible": [{"kind": "unresolved", "label": "x" * 512}]},
    ],
)
def test_http_admits_exact_manual_sync_patch_boundaries(
    scene: Scene, wire: Wire, manual_patch: dict[str, object]
) -> None:
    document = document_for(
        Capability.CONSTRAINT_SYNC_RESOLVE,
        scene,
        {
            "project_id": scene.constraint_project_id,
            "conflict_id": "csyc_12345678",
            "resolution": "manual_patch",
            "expected_version": 1,
            "idempotency_key": "http-sync-resolve-boundary-0001",
            "manual_patch": manual_patch,
        },
    )
    reply = wire.send(Capability.CONSTRAINT_SYNC_RESOLVE.value, document)
    assert reply.status == 200
    assert reply.document()["result"]["state"] == "resolved"


def test_http_admits_the_named_reopen_sync_resolution(scene: Scene, wire: Wire) -> None:
    document = document_for(
        Capability.CONSTRAINT_SYNC_RESOLVE,
        scene,
        {
            "project_id": scene.constraint_project_id,
            "conflict_id": "csyc_12345678",
            "resolution": "reopen",
            "expected_version": 1,
            "idempotency_key": "http-sync-reopen-0001",
        },
    )
    reply = wire.send(Capability.CONSTRAINT_SYNC_RESOLVE.value, document)
    assert reply.status == 200
    assert reply.document()["result"]["state"] == "resolved"


def test_a_capability_named_in_the_document_as_well_is_refused(scene: Scene, wire: Wire) -> None:
    """Two places to name one capability is one place too many."""
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    document["capability"] = "capabilities.get"
    assert_refused(wire.send("capabilities.get", document))


def test_a_payload_that_is_not_an_object_is_refused(scene: Scene, wire: Wire) -> None:
    document = document_for(Capability.SOURCES_LIST, scene, {})
    document["payload"] = ["src_0000000000000000"]
    assert_refused(wire.send("sources.list", document))


def test_a_malformed_identifier_is_refused_with_the_field_it_names(
    scene: Scene, wire: Wire
) -> None:
    """The command's own refusal, carried through unchanged.

    This one *does* carry a `safe_details` token, which is the difference
    between a refusal the transport made and one the application made. The
    transport reports nothing because it has no token it is allowed to report.
    """
    document = document_for(Capability.SOURCES_LIST, scene, {"source_id": "/etc/passwd"})
    reply = wire.send("sources.list", document)
    assert reply.status == 400
    assert reply.document()["code"] == ErrorCode.INVALID_REQUEST.value
    assert reply.document()["safe_details"] == ["source_id"]
    assert "/etc/passwd" not in reply.rendered()


@pytest.mark.parametrize(
    ("capability", "field", "detail"),
    [
        (Capability.ENTITIES_SEARCH, "query", "query"),
        (Capability.ENTITIES_RESOLVE, "reference", "subject"),
        (Capability.TASKS_CREATE, "title", "title"),
    ],
    ids=lambda value: value.value if isinstance(value, Capability) else str(value),
)
def test_a_field_of_the_wrong_type_is_refused_rather_than_crashing(
    staged: tuple[Scene, KnowledgeRecord],
    wire: Wire,
    capability: Capability,
    field: str,
    detail: str,
) -> None:
    """The ninth review's blocking finding, pinned at the wire.

    `{"query": 123}` used to raise `AttributeError` inside the command, which
    `normalization._command` did not convert (it catches `TypeError`) and this
    transport did not render (it caught `ApplicationError`). The caller received
    a bare `500 Internal Server Error` with no envelope, no typed code and no
    correlation identifier — on a build with the entity plane switched off, too,
    because the command is built before the handler's floor is reached.

    Asserted at 400 rather than merely "not 500": the terminal catch added to
    `invoke` would satisfy the weaker claim with an `internal_error` envelope,
    and `internal_error` tells a caller their correction cannot help. The rule
    across the whole command set is
    `tests/architecture/test_commands_check_the_type_before_the_content.py`;
    this is the transport half, and `tasks.create` is here because it carried
    the same defect at the merge base.
    """
    scene, record = staged
    payload = dict(payloads_for(scene, record)[capability])
    payload[field] = 123
    document = document_for(capability, scene, payload)
    reply = wire.send(capability.value, document)
    assert reply.status == 400, reply.body
    assert reply.document()["code"] == ErrorCode.INVALID_REQUEST.value
    assert reply.document()["safe_details"] == [detail]


def test_a_fault_below_normalization_is_still_answered_in_the_envelope(
    scene: Scene, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor under the rule above, measured rather than asserted.

    A command that reads a field before checking its type is one way to raise
    something that is not an `ApplicationError`; it is not the only way. The CLI
    and MCP transports have always carried a terminal `except Exception` and
    this one did not, which is why HTTP was the transport that answered a bare
    `500`. Here `normalize` is replaced with one that raises the same
    `AttributeError` the missing type check used to raise, and the answer is
    required to be this repository's own vocabulary.
    """

    def explode(capability: str, arguments: Any) -> Any:  # noqa: ANN401 - stand-in
        raise AttributeError("'int' object has no attribute 'strip'")

    monkeypatch.setattr("my_pa.adapters.http.app.normalize", explode)
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    reply = wire.send("capabilities.get", document)
    assert reply.status == 500, reply.body
    assert reply.document()["code"] == ErrorCode.INTERNAL_ERROR.value
    assert reply.document()["correlation_id"]
    assert "strip" not in reply.rendered()


def test_a_fault_reading_the_body_is_still_answered_in_the_envelope(
    scene: Scene, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body-read block's terminal catch, which shipped unarmed.

    `read_document` classifies `ClientDisconnect`, `TimeoutError` and every
    `ApplicationError`. Anything else escaped, and this route answered a bare
    `500` while the remote-capture route -- whose equivalent block had gained a
    terminal catch one commit earlier -- answered an envelope. The asymmetry a
    commit claimed to have closed had been inverted rather than closed, and
    nothing caught that because neither block's catch had a test.

    `_document` is the seam: its own docstring describes it raising for a
    composition-invariant violation, which is exactly the class that is not an
    `ApplicationError`.
    """

    def erupt(received: bytes) -> Any:  # noqa: ANN401 - stand-in
        raise RuntimeError("a fault reading the body")

    monkeypatch.setattr("my_pa.adapters.http.app._document", erupt)
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    reply = wire.send("capabilities.get", document)
    assert reply.status == 500, reply.body
    assert reply.document()["code"] == ErrorCode.INTERNAL_ERROR.value
    assert reply.document()["correlation_id"]
    assert "fault reading" not in reply.rendered()


def test_an_unknown_path_is_404_and_a_wrong_method_is_405(scene: Scene, wire: Wire) -> None:
    """HTTP's own answers about a URL, in this repository's error vocabulary."""
    document = document_for(Capability.CAPABILITIES_GET, scene, {})
    assert_refused(wire.send("", document, path="/not/a/capability"), status=404)
    assert_refused(wire.send("capabilities.get", document, method="GET"), status=405)


# ---- the request ceiling -----------------------------------------------------
#
# The derivation of `MAX_REQUEST_BYTES` moved with the constant, to
# `tests/contract/test_transport_parity.py`: WP-4B2b relocated it out of this
# module into `adapters/normalization.py`, because it is derived from the
# largest request the *contract* can express and is enforced by all three
# transports. What stays here is HTTP's own half — that an oversized body is
# refused on the declared length, above.


def test_the_recording_service_records_what_it_returns(
    staged: tuple[Scene, KnowledgeRecord], service: RecordingService
) -> None:
    """Guard the verbatim test: a recorder that recorded nothing would pass it.

    `len(service.envelopes) == 1` is the assertion doing the work there, so a
    recorder that appended a *different* envelope would still satisfy it. This
    requires the recorded object to be the one returned.
    """
    scene, _ = staged
    returned = service.invoke(
        metadata_for(Capability.CAPABILITIES_GET, Purpose.STATUS_OBSERVATION, scene.principal),
        GetCapabilities(),
        principal=scene.principal,
    )
    assert service.envelopes == [returned]
    assert service.envelopes[0] is returned


def test_the_wire_helper_reaches_a_server_that_is_not_there() -> None:
    """Guard the client: one that swallowed a failure would pass every test."""
    unreachable = Wire(port=1)
    with pytest.raises(OSError):
        unreachable.send("capabilities.get", {})


def test_an_empty_world_still_answers(world: World) -> None:
    """A control for the fixtures above: the app is real without a scene."""
    principal = operator()
    from tests.conftest import FakeProviders

    with serve(
        create_http_app(build_service(world, FakeProviders({})), principal=principal)
    ) as client:
        reply = client.send(
            "capabilities.get",
            {
                "request_id": "req-bare",
                "purpose": Purpose.STATUS_OBSERVATION.value,
                "principal_id": principal.principal_id,
                "requested_at": "2026-08-02T12:00:00Z",
                "payload": {},
            },
        )
    assert reply.status == 200, reply.body

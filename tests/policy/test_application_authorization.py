"""One authorization path, and the negative evidence `P05-SPEC-AC-002` asks for.

Two claims are made here, and they are different in kind.

**Structural.** `ApplicationService` exposes one public method. A use case is a
private method reached only through the dispatch table `invoke` consults *after*
`authorize` has returned an allowed decision, so there is no call a caller can
make that performs a capability without a decision. The first test asserts the
surface, because that is what makes the second set of tests exhaustive rather
than a sample.

**Behavioural.** Every capability is then invoked with an unauthorized request
and required to be denied — not one capability, every one of them, and for each of the
four ways authority can be missing. A capability that grew a bypass would fail
its own row here.

The negative evidence follows the same rule. `P05-SPEC-AC-002` names traversal,
source mutation, unknown scope, and purpose escalation; each is proved once at
the layer that decides it, against the real fixture provider where a provider is
involved. WP-4B re-proves them through each transport, which is a different
claim — that no transport can route around this layer — and not a repeat of this
one.

The source-mutation case is worth being exact about, because "prove a mutation
is refused" has no request to send: there is no mutating capability to invoke and
no mutating method on the port to call. So it is proved twice from the other
direction — the port's own surface holds no such method, and every capability run
against a recording provider is shown to have called nothing but the three
read-only ones. A handler that grew a write would have to grow the method first,
and both halves would fail.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest
from tests.communications_reads_samples import (
    COMMUNICATIONS_READ_CAPABILITIES,
    communications_commands,
)
from tests.communications_status_override_samples import (
    STATUS_OVERRIDE_CAPABILITIES,
    status_override_commands,
)
from tests.conftest import (
    DEFAULT_LIMITS,
    WHEN,
    FakeProviders,
    FakeUnitOfWork,
    Scene,
    World,
    build_provider,
    build_service,
    metadata_for,
    operator,
    staged_capture,
    staged_general_report,
    staged_search,
)
from tests.file_publication_samples import FILE_PUBLICATION_CAPABILITIES, publication_commands
from tests.files_workspace_samples import FILES_WORKSPACE_CAPABILITIES, files_commands
from tests.meeting_context_samples import (
    MEETING_CONTEXT_CAPABILITIES,
    meeting_context_commands,
)
from tests.project_reports_reads_samples import (
    PROJECT_REPORTS_READ_CAPABILITIES,
    project_reports_commands,
)
from tests.schedule_p6_samples import (
    SCHEDULE_P6_CAPABILITIES,
    schedule_p6_commands,
)
from tests.schedule_scenario_samples import SCHEDULE_SCENARIO_CAPABILITIES, scenario_commands
from tests.semantic_search_samples import (
    PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD,
    semantic_search_commands,
)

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
    AttachMeetingTranscript,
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
    LeasePrepReview,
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
    ListPendingNotebookTranscriptions,
    ListPortfolioConstraints,
    ListPrepGapsDue,
    ListPrepLessons,
    ListPrepReviewDisputes,
    ListPrepReviewsDue,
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
    ListStandupSignals,
    ListTaskComments,
    ListTasks,
    ListUnresolvedMentions,
    MergeEntities,
    ObserveEntityMention,
    PackStandupSignals,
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
    ReadEntityLinks,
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
    ReadMeetingRecords,
    ReadNotebookTranscriptionPages,
    ReadPortfolioConstraintOverview,
    ReadPrepPlan,
    ReadPrepReview,
    ReadPrepReviewPacket,
    ReadPrepRuns,
    ReadPrepTrends,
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
    RefinePrepPlan,
    ReinstateRecordAssociation,
    ReleaseReportHold,
    ReopenConstraint,
    ReopenIssue,
    ReorderConstraintCategories,
    ReportLineageBackfill,
    ReportPrepGaps,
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
    ReviewStandupSignals,
    ReviseCapture,
    ReviseEntityAddress,
    ReviseEntityAffiliation,
    ReviseEntityAssignment,
    ReviseEntityCommunicationMethod,
    ReviseEntityParticipation,
    ReviseEntityRelationship,
    ReviseManagedDocument,
    ReviseRelationshipMemory,
    RulePrepReview,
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
    SearchPrepGaps,
    SearchRelationshipMemories,
    SearchTasks,
    SemanticSearch,
    SetReportRetention,
    SplitEntity,
    StartGsqsB0,
    SubmitGoodNotesProposal,
    SubmitKnowledgeAssertion,
    SubmitNotebookTranscription,
    SubmitPrepReview,
    SubmitPrepRun,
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
    VetoPrepLesson,
    VoidConstraint,
    WaitingOn,
    WaitingOnV2,
)
from my_pa.application.service import _HANDLERS, ApplicationService
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.audit.events import AuditOutcome
from my_pa.domain.capture.review import Disposition
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.context.preference import ContextPreferenceAction
from my_pa.domain.goodnotes.models import issue_stable_id
from my_pa.domain.identity.operation import (
    Capability,
    is_destructive_capability,
    is_operator_only,
    is_write_capability,
    permitted_purposes,
)
from my_pa.domain.identity.principal import Principal, PrincipalKind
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
from my_pa.domain.policy.decision import DenialReason
from my_pa.domain.project_controls.constraint import ConstraintLifecycleState
from my_pa.domain.project_controls.sync import (
    ConstraintSyncResolution,
    NormalizedExternalConstraintRow,
)
from my_pa.domain.relationship.authoring import CallerNamespace
from my_pa.domain.relationship.entity import (
    AddressTypeCode,
    AffiliationTypeCode,
    AliasType,
    AssignmentType,
    CommunicationMethodTypeCode,
    CommunicationUsageContextCode,
    EntityRelationshipType,
    EntityType,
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
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.situation.continuity import CommitmentDirection
from my_pa.domain.source.provider import SourceProvider
from my_pa.domain.source.registry import issue_identifier
from my_pa.domain.task.lifecycle import TaskLifecycleState


def commands_for(scene: Scene) -> dict[Capability, Command]:
    """One well-formed command per capability, all naming `scene`'s own scope.

    Built from the scene so that the *only* thing wrong in a denial test is the
    authority: a command that named a malformed identifier would be refused as
    an invalid request and would prove nothing about the policy path.
    """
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
        ),
        Capability.SOURCES_STATUS: GetSourceStatus(source_id=scene.source.source_id),
        Capability.SOURCES_ENROLL: EnrollSource(
            source_id=scene.source.source_id,
            media_types=("text/markdown",),
            idempotency_key="denial-probe-0001",
            object_ids=(scene.markdown.source_object_id,),
        ),
        Capability.KNOWLEDGE_SEARCH: SearchKnowledge(
            enrollment_id=scene.enrollment.enrollment_id, query="revenue"
        ),
        Capability.KNOWLEDGE_READ: ReadKnowledge(
            knowledge_id=issue_identifier(IdKind.KNOWLEDGE),
            enrollment_id=scene.enrollment.enrollment_id,
        ),
        # The capture commands name no source and no enrollment, because a
        # capture belongs to neither. Their identifiers are minted rather than
        # taken from the scene for the same reason the knowledge identifier
        # above is: every test here refuses before a handler runs, so what the
        # identifier names is irrelevant and its *shape* is not.
        Capability.CAPTURE_CREATE: CreateCapture(
            text="a synthetic note", idempotency_key="denial-probe-capture-0001"
        ),
        Capability.CAPTURE_REVISE: ReviseCapture(
            capture_id=issue_identifier(IdKind.CAPTURE),
            text="a synthetic note, revised",
            idempotency_key="denial-probe-capture-0002",
        ),
        Capability.CAPTURE_READ: ReadCapture(capture_id=issue_identifier(IdKind.CAPTURE)),
        Capability.CAPTURE_LIST: ListCaptures(),
        Capability.CAPTURE_SEARCH: SearchCaptures(query="synthetic"),
        # Restore precedes archive. A full-matrix success walk shares one
        # capture: restore of an active root is a receipted no-op at revision
        # 0, and the archive that follows still expects that revision.
        Capability.CAPTURE_RESTORE: RestoreCapture(
            capture_id=issue_identifier(IdKind.CAPTURE),
            expected_lifecycle_revision=0,
            idempotency_key="denial-probe-capture-restore",
            reason="Synthetic lifecycle withdrawal",
        ),
        Capability.CAPTURE_ARCHIVE: ArchiveCapture(
            capture_id=issue_identifier(IdKind.CAPTURE),
            expected_lifecycle_revision=0,
            idempotency_key="denial-probe-capture-archive",
            reason="Synthetic lifecycle withdrawal",
        ),
        # A minted `cap_` for the same reason: the refusal happens before any
        # handler, so what the subject names is irrelevant and its shape is not.
        Capability.KNOWLEDGE_REVEAL: RevealSubject(subject_id=issue_identifier(IdKind.CAPTURE)),
        Capability.REVIEW_LIST: ListReviewCases(),
        Capability.CONTINUITY_PULSE: GetPulse(),
        Capability.CONTINUITY_SITUATIONS: ListSituations(),
        Capability.CONTINUITY_PROJECTS: ListProjects(),
        Capability.CONTINUITY_PROJECTS_READ: ReadProject(
            project_id=issue_identifier(IdKind.PROJECT)
        ),
        Capability.CONTINUITY_PROJECTS_CREATE: CreateProject(
            name="Denial-path project", idempotency_key="denial-project-0001"
        ),
        Capability.CONTINUITY_PROJECTS_UPDATE: UpdateProject(
            project_id=issue_identifier(IdKind.PROJECT),
            expected_version=1,
            idempotency_key="denial-project-update-0001",
            name="Denial-path project update",
        ),
        Capability.CONTINUITY_PROJECTS_CLOSE: CloseProject(
            project_id=issue_identifier(IdKind.PROJECT),
            expected_version=1,
            idempotency_key="denial-project-close-0001",
        ),
        Capability.CONTINUITY_SITUATIONS_CREATE: CreateSituation(
            title="Denial-path situation", idempotency_key="denial-situation-0001"
        ),
        Capability.CONTINUITY_TASKS_CREATE: RecordTask(
            title="Denial-path task", idempotency_key="denial-task-0001"
        ),
        Capability.KNOWLEDGE_COVERAGE: GetCorpusCoverage(),
        Capability.REVIEW_DECIDE: DecideReviewCase(
            review_case_id=issue_identifier(IdKind.REVIEW_CASE),
            expected_review_version=0,
            disposition=Disposition.REJECT,
        ),
        # The managed-document plane (WP-28). Every identifier is minted rather
        # than staged, for the reason this table exists: a denial test must fail
        # on the authority and on nothing else, and a document that existed would
        # let a `not_found` stand in for a `denied`.
        Capability.DOCUMENTS_CREATE: CreateManagedDocument(
            title="Synthetic denial-path document",
            media_type="text/markdown",
            content=b"# Synthetic denial-path document",
            idempotency_key="denial-document-0001",
        ),
        Capability.DOCUMENTS_REVISE: ReviseManagedDocument(
            document_id=issue_identifier(IdKind.MANAGED_DOCUMENT),
            expected_version_number=1,
            title="Synthetic denial-path document",
            media_type="text/markdown",
            content=b"# Synthetic denial-path document",
            idempotency_key="denial-document-revise-0001",
        ),
        Capability.DOCUMENTS_READ: ReadManagedDocument(
            document_id=issue_identifier(IdKind.MANAGED_DOCUMENT)
        ),
        Capability.DOCUMENTS_LIST: ListManagedDocuments(),
        Capability.DOCUMENTS_ARCHIVE: ArchiveManagedDocument(
            document_id=issue_identifier(IdKind.MANAGED_DOCUMENT)
        ),
        Capability.DOCUMENTS_RESTORE: RestoreManagedDocument(
            document_id=issue_identifier(IdKind.MANAGED_DOCUMENT)
        ),
        # The task-read plane (WP-TM-03). Every identifier is minted rather than
        # staged, for the reason this table exists: a denial test must fail on
        # the authority and on nothing else, and a task that existed would let a
        # `not_found` stand in for a `denied`.
        Capability.TASKS_READ: ReadTask(task_id=issue_identifier(IdKind.TASK)),
        Capability.TASKS_LIST: ListTasks(),
        Capability.TASKS_SEARCH: SearchTasks(query="synthetic"),
        Capability.TASKS_HISTORY: GetTaskHistory(task_id=issue_identifier(IdKind.TASK)),
        # The task-write plane (WP-TM-04) and the commitment plane (WP-TM-05).
        # Every identifier is minted rather than staged, for the identical
        # reason the task-read plane above is: a denial test must fail on the
        # authority and on nothing else.
        Capability.TASKS_CREATE: CreateTask(
            title="Denial-path task",
            origin_evidence_ref=issue_identifier(IdKind.CAPTURE),
            idempotency_key="denial-tasks-create-0001",
        ),
        Capability.TASKS_UPDATE: UpdateTask(
            task_id=issue_identifier(IdKind.TASK),
            expected_version=1,
            idempotency_key="denial-tasks-update-0001",
            title="Denial-path task, revised",
        ),
        Capability.TASKS_TRANSITION: TransitionTask(
            task_id=issue_identifier(IdKind.TASK),
            to_state=TaskLifecycleState.IN_PROGRESS,
            expected_version=1,
            idempotency_key="denial-tasks-transition-0001",
        ),
        Capability.TASKS_BULK_PREVIEW: BulkPreviewTasks(
            mutations=({"task_id": issue_identifier(IdKind.TASK), "title": "Revised"},),
            idempotency_key="denial-tasks-bulk-preview-0001",
        ),
        Capability.TASKS_BULK_CONFIRM: BulkConfirmTasks(
            bulk_operation_id=issue_identifier(IdKind.BULK_OPERATION),
            idempotency_key="denial-tasks-bulk-confirm-0001",
            mutations=({"task_id": issue_identifier(IdKind.TASK)},),
        ),
        Capability.TASKS_COMMENTS_LIST: ListTaskComments(task_id=issue_identifier(IdKind.TASK)),
        Capability.TASKS_COMMENTS_CREATE: CreateTaskComment(
            task_id=issue_identifier(IdKind.TASK),
            body="Denial-path comment",
            idempotency_key="denial-tasks-comments-create-0001",
        ),
        Capability.COMMITMENTS_READ: ReadCommitment(
            commitment_id=issue_identifier(IdKind.COMMITMENT)
        ),
        Capability.COMMITMENTS_LIST: ListCommitments(),
        Capability.COMMITMENTS_SEARCH: SearchCommitments(query="denial"),
        Capability.COMMITMENTS_HISTORY: GetCommitmentHistory(
            commitment_id=issue_identifier(IdKind.COMMITMENT)
        ),
        Capability.COMMITMENTS_WAITING_ON: WaitingOn(),
        Capability.COMMITMENTS_CREATE: CreateCommitment(
            counterparty_entity_id=issue_identifier(IdKind.ENTITY),
            direction=CommitmentDirection.OWED_TO_PRINCIPAL,
            summary="Denial-path commitment",
            origin_evidence_ref=issue_identifier(IdKind.CAPTURE),
            idempotency_key="denial-commitments-create-0001",
        ),
        Capability.COMMITMENTS_CLOSE: CloseCommitment(
            commitment_id=issue_identifier(IdKind.COMMITMENT),
            expected_version=1,
            closure_evidence_ref=issue_identifier(IdKind.CAPTURE),
            idempotency_key="denial-commitments-close-0001",
        ),
        Capability.COMMITMENTS_UPDATE: UpdateCommitment(
            commitment_id=issue_identifier(IdKind.COMMITMENT),
            expected_version=1,
            idempotency_key="denial-commitments-update-0001",
            summary="Denial-path commitment revised",
        ),
        Capability.CONTEXT_PREPARE: PrepareContext(query="revenue"),
        Capability.CONTEXT_FEEDBACK: RecordContextFeedback(
            action=ContextPreferenceAction.PIN,
            target_id=issue_identifier(IdKind.PROJECT),
            idempotency_key="denial-feedback-0001",
        ),
        Capability.GOODNOTES_WORK: GetGoodNotesWork(
            run_id=issue_stable_id("gnrun", "denial"),
            page_version_id=issue_stable_id("gnver", "denial"),
        ),
        Capability.GOODNOTES_CONTENT: GetGoodNotesContent(
            run_id=issue_stable_id("gnrun", "denial"),
            page_version_id=issue_stable_id("gnver", "denial"),
            content_sha256="a" * 64,
        ),
        Capability.GOODNOTES_PROPOSE: SubmitGoodNotesProposal(
            run_id=issue_stable_id("gnrun", "denial"),
            page_version_id=issue_stable_id("gnver", "denial"),
            content_sha256="a" * 64,
            schema_version="note-unit.v1",
            analyzer_name="synthetic",
            analyzer_version="1",
            idempotency_key="denial-goodnotes-propose-0001",
            segments=(
                {
                    "kind": "NOTE_UNIT",
                    "geometry": {
                        "x_min": 0.1,
                        "y_min": 0.1,
                        "width": 0.2,
                        "height": 0.2,
                    },
                },
            ),
        ),
        Capability.GOODNOTES_PULL: PullGoodNotesWork(batch_size=1),
        Capability.GOODNOTES_COMPLETE: CompleteGoodNotesPull(assignment_ids=("a" * 64,)),
        Capability.GOODNOTES_STATUS: GetGoodNotesPullStatus(),
        Capability.GOODNOTES_NOTEBOOKS_LIST: ListGoodNotesNotebooks(),
        Capability.GOODNOTES_PAGES_LIST: ListGoodNotesPages(
            notebook_id=issue_stable_id("gnnb", "denial"),
        ),
        Capability.GOODNOTES_RUNS_LIST: ListGoodNotesRuns(),
        Capability.GOODNOTES_READ: ReadGoodNotes(
            run_id=issue_stable_id("gnrun", "denial"),
            page_version_id=issue_stable_id("gnver", "denial"),
        ),
        Capability.GOODNOTES_SEARCH: SearchGoodNotes(query="synthetic"),
        Capability.GOODNOTES_CORRECT: CorrectGoodNotes(
            occurrence_id=issue_stable_id("gnocc", "denial"),
            transcription="synthetic correction",
        ),
        Capability.GSQS_START: StartGsqsB0(
            authorization_id="synthetic-b0-commissioning",
            campaign_class="SYNTHETIC",
            repetition=1,
            idempotency_key="denial-gsqs-start-0001",
        ),
        Capability.GSQS_STATUS: GetGsqsB0Status(run_id="b0run_" + "a" * 24),
        Capability.REPORTS_BEGIN_CYCLE: BeginIntelligenceCycle(
            cycle_id=CYCLE_MORNING_INTELLIGENCE,
            business_date="2026-08-20",
            idempotency_key="denial-cycle-0001",
        ),
        Capability.REPORTS_COMMIT: CommitIntelligenceArtifact(
            cycle_run_id=issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN),
            stage=IntelligenceStage.COLLECTOR,
            artifact_kind=ArtifactKind.COLLECTOR_CANDIDATES,
            producer_task_id="denial-collector",
            producer_task_name="Denial Collector",
            automation_platform="abacus_chatllm",
            report_date="2026-08-20",
            title="Denial collector",
            body_markdown="synthetic collector",
            artifact_state=ArtifactState.FINAL,
            schema_version="1",
            idempotency_key="denial-report-commit-0001",
            focus_area_id=FocusAreaId.COMMUNICATIONS,
        ),
        Capability.REPORTS_RECORD_RUN_STATE: RecordIntelligenceRunState(
            cycle_run_id=issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN),
            stage=IntelligenceStage.RESEARCHER,
            artifact_kind=ArtifactKind.RESEARCH_CONTEXT,
            producer_task_id="denial-researcher",
            producer_task_name="Denial Researcher",
            automation_platform="abacus_chatllm",
            report_date="2026-08-20",
            state=ProducerRunState.FAILED,
            idempotency_key="denial-run-state-0001",
            focus_area_id=FocusAreaId.COMMUNICATIONS,
            source_lane=SourceLaneId.TEAMS,
            failure_code="source_unavailable",
        ),
        Capability.REPORTS_READ: ReadIntelligenceArtifact(
            report_id=issue_identifier(IdKind.INTELLIGENCE_ARTIFACT)
        ),
        Capability.REPORTS_LATEST: GetLatestIntelligenceArtifact(
            cycle_run_id=issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN),
            stage=IntelligenceStage.COLLECTOR,
            focus_area_id=FocusAreaId.COMMUNICATIONS,
        ),
        Capability.REPORTS_LIST: ListIntelligenceArtifacts(
            cycle_run_id=issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN),
            page_size=10,
        ),
        Capability.REPORTS_SEARCH: SearchIntelligenceArtifacts(
            query="synthetic",
            cycle_run_id=issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN),
            page_size=10,
        ),
        Capability.REPORTS_RESOLVE_SET: ResolveIntelligenceSet(
            cycle_run_id=issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN),
            set_id=ResolverSetId.COLLECTORS,
        ),
        Capability.REPORTS_TYPES_CREATE: CreateReportType(
            artifact_kind="synthetic_digest",
            stage=IntelligenceStage.REPORTER,
            description="A synthetic report type.",
        ),
        Capability.REPORTS_TYPES_LIST: ListReportTypes(),
        Capability.REPORTS_PUBLISH: PublishGeneralReport(
            title="Synthetic standalone report",
            content={"format": "markdown", "body": "Synthetic body."},
            idempotency_key="synthetic-publish",
        ),
        # Reports Modernization WP03: the same staged reports as the payload table.
        Capability.REPORTS_UPDATE: UpdateGeneralReport(
            report_id=staged_general_report(scene),
            expected_version=1,
            patch={"title": "Revised"},
            change_reason="Synthetic revision.",
            idempotency_key="policy-update",
        ),
        Capability.REPORTS_HISTORY: GetGeneralReportHistory(report_id=staged_general_report(scene)),
        Capability.REPORTS_ARCHIVE: ArchiveGeneralReport(
            report_id=staged_general_report(scene, label="archive"),
            expected_lifecycle_revision=0,
            idempotency_key="policy-archive",
        ),
        Capability.REPORTS_DELETE: DeleteGeneralReport(
            report_id=staged_general_report(scene, label="trash"),
            expected_lifecycle_revision=0,
            idempotency_key="policy-delete",
        ),
        Capability.REPORTS_RESTORE: RestoreGeneralReport(
            report_id=staged_general_report(scene, archived=True),
            expected_lifecycle_revision=1,
            idempotency_key="policy-restore",
        ),
        # Reports Modernization WP05b: the operator custody names.
        Capability.REPORTS_HOLD_PLACE: PlaceReportHold(
            report_id=staged_general_report(scene, label="hold"),
            expected_hold_revision=0,
            reason="Synthetic hold.",
            idempotency_key="policy-hold-place",
        ),
        Capability.REPORTS_HOLD_RELEASE: ReleaseReportHold(
            report_id=staged_general_report(scene, held=True, label="release"),
            expected_hold_revision=1,
            reason="Synthetic release.",
            idempotency_key="policy-hold-release",
        ),
        Capability.REPORTS_RETENTION_SET: SetReportRetention(
            expected_policy_revision=0,
            reason="Synthetic retention.",
            idempotency_key="policy-retention-set",
            period={"count": 5, "unit": "years"},
        ),
        Capability.REPORTS_RETENTION_GET: GetReportRetention(),
        # Reports Modernization WP06: the bounded chunked transfer.
        Capability.REPORTS_TRANSFER_BEGIN: BeginReportTransfer(
            format="markdown",
            encoding="identity",
            byte_count=16,
            sha256="0000000000000000000000000000000000000000000000000000000000000000",
            idempotency_key="policy-transfer-begin",
        ),
        Capability.REPORTS_TRANSFER_APPEND: AppendReportTransfer(
            session_id="grxfr_policysession01",
            sequence=0,
            chunk="c3ludGhldGlj",
            chunk_sha256="b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2",
        ),
        Capability.REPORTS_TRANSFER_FINALIZE: FinalizeReportTransfer(
            session_id="grxfr_policysession01"
        ),
        Capability.REPORTS_TRANSFER_ABORT: AbortReportTransfer(session_id="grxfr_policysession01"),
        Capability.REPORTS_TRANSFER_READ_CHUNK: ReadReportTransferChunk(
            report_id=staged_general_report(scene), version_number=1
        ),
        # The entity plane. Every identifier is minted rather than staged, for
        # the reason this table exists: a denial test must fail on the authority
        # and on nothing else, and an entity that existed would let a
        # `not_found` stand in for a `denied`.
        Capability.ENTITIES_SEARCH: SearchEntities(query="synthetic"),
        Capability.ENTITIES_GET: GetEntity(entity_id=issue_identifier(IdKind.ENTITY)),
        Capability.ENTITIES_RESOLVE: ResolveEntity(reference="synthetic"),
        Capability.ENTITIES_CONTEXT: GetEntityContext(entity_id=issue_identifier(IdKind.ENTITY)),
        # The Relationship Memory plane. Every one names a well-formed identifier
        # of the right kind, so the only thing wrong in a denial test is the
        # authority -- a malformed subject would be refused as an invalid request
        # and would prove nothing about the policy path. `expected_version` is 1
        # and the keys are distinct per capability for the same reason.
        Capability.RELATIONSHIP_MEMORY_CREATE: CreateRelationshipMemory(
            entity_id=issue_identifier(IdKind.ENTITY),
            statement="A synthetic note.",
            idempotency_key="policy-memory-create",
        ),
        # Phase B's four. Each is well formed and reaches nothing: this file is
        # about the decision `evaluate` makes before a handler exists, so what
        # every command here has to be is constructible rather than resolvable.
        Capability.ENTITIES_PROPOSALS_CREATE: CreateEntityProposal(
            kind=EntityProposalKind.RECORD_ALIAS,
            payload={
                "entity_id": issue_identifier(IdKind.ENTITY),
                "alias_type": "nickname",
                "display_value": "Ali",
            },
            evidence=(
                {
                    "role": "direct",
                    "entity_observation_id": issue_identifier(IdKind.ENTITY_OBSERVATION),
                },
            ),
        ),
        Capability.RELATIONSHIP_MEMORY_PROPOSE: ProposeRelationshipMemory(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_entity_version=1,
            statement="A synthetic produced candidate.",
            evidence=(
                {
                    "role": "direct",
                    "entity_observation_id": issue_identifier(IdKind.ENTITY_OBSERVATION),
                },
            ),
        ),
        Capability.ENTITIES_MERGE_PREVIEW: PreviewEntityMerge(
            survivor_entity_id=issue_identifier(IdKind.ENTITY),
            expected_survivor_version=1,
            merged_away=({"entity_id": issue_identifier(IdKind.ENTITY), "expected_version": 1},),
            reason="A synthetic identity correction.",
        ),
        Capability.ENTITIES_MERGE: MergeEntities(
            preview_id=issue_identifier(IdKind.ENTITY_IDENTITY_PREVIEW),
            preview_digest="0" * 64,
            reason="A synthetic identity correction.",
        ),
        Capability.ENTITIES_IDENTITY_HISTORY: GetEntityIdentityHistory(
            entity_id=issue_identifier(IdKind.ENTITY),
            page_size=10,
        ),
        Capability.ENTITIES_SPLIT_PREVIEW: PreviewEntitySplit(
            source_identity_operation_id=issue_identifier(IdKind.ENTITY_IDENTITY_OPERATION),
            reason="A synthetic identity correction reversal.",
        ),
        Capability.ENTITIES_SPLIT: SplitEntity(
            preview_id=issue_identifier(IdKind.ENTITY_IDENTITY_PREVIEW),
            preview_digest="1" * 64,
            reason="A synthetic identity correction reversal.",
        ),
        Capability.RELATIONSHIP_MEMORY_GET: GetRelationshipMemory(
            memory_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY)
        ),
        Capability.RELATIONSHIP_MEMORY_LIST: ListRelationshipMemories(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.RELATIONSHIP_MEMORY_SEARCH: SearchRelationshipMemories(query="synthetic"),
        Capability.RELATIONSHIP_MEMORY_HISTORY: GetRelationshipMemoryHistory(
            memory_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY)
        ),
        Capability.RELATIONSHIP_MEMORY_REVISE: ReviseRelationshipMemory(
            memory_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY),
            expected_version=1,
            statement="A synthetic correction.",
            idempotency_key="policy-memory-revise",
        ),
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: ArchiveRelationshipMemory(
            memory_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY),
            expected_version=1,
            idempotency_key="policy-memory-archive",
        ),
        Capability.RELATIONSHIP_MEMORY_RESTORE: RestoreRelationshipMemory(
            memory_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY),
            expected_version=1,
            idempotency_key="policy-memory-restore",
        ),
        Capability.ENTITIES_RELATIONSHIPS: GetEntityRelationships(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.ENTITIES_GRAPH: GetEntityGraph(focus_entity_id=issue_identifier(IdKind.ENTITY)),
        Capability.CANVAS_WORKSPACE_GET: GetCanvasWorkspace(
            focus_entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.CANVAS_WORKSPACE_PUT: PutCanvasWorkspace(
            expected_version=0,
            positions={},
            focus_entity_id=issue_identifier(IdKind.ENTITY),
        ),
        Capability.ENTITIES_UNRESOLVED_MENTIONS: ListUnresolvedMentions(),
        # PC-CM-IMP-WP04's handler-backed Constraint Management reads. Identifiers are minted
        # for the reason the entity reads above mint theirs: a denial test must
        # fail on the authority and nothing else, so the request has to be well
        # formed enough that an `invalid_request` cannot stand in for a `denied`.
        Capability.CONSTRAINTS_READ: ReadConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT)
        ),
        Capability.CONSTRAINTS_LIST: ListConstraints(project_id=issue_identifier(IdKind.PROJECT)),
        Capability.CONSTRAINTS_SEARCH: SearchConstraints(
            project_id=issue_identifier(IdKind.PROJECT), query="scaffold"
        ),
        Capability.CONSTRAINTS_HISTORY: ReadConstraintHistory(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT)
        ),
        Capability.CONSTRAINTS_OVERVIEW: ReadConstraintOverview(
            project_id=issue_identifier(IdKind.PROJECT)
        ),
        Capability.CONSTRAINT_CATEGORIES_LIST: ListConstraintCategories(
            project_id=issue_identifier(IdKind.PROJECT)
        ),
        # PC-CM-RUN01-WP06. Three commands with no Project to name: the
        # portfolio is the set the authenticated Principal owns, which is
        # exactly why these rows are the shortest in this table.
        Capability.CONSTRAINTS_PORTFOLIO_LIST: ListPortfolioConstraints(),
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: SearchPortfolioConstraints(query="synthetic"),
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: ReadPortfolioConstraintOverview(),
        # PC-CM-RUN01-WP05. Well-formed and naming nothing the scene owns, on
        # the same terms as every row here: the only thing wrong in a denial
        # test must be the authority.
        Capability.PROJECT_CONTROLS_STATUS: ReadProjectControlsStatus(
            project_id=issue_identifier(IdKind.PROJECT)
        ),
        Capability.PROJECT_CONTROLS_CONFIGURE: ConfigureProjectControls(
            project_id=issue_identifier(IdKind.PROJECT),
            timezone_name="America/Chicago",
            idempotency_key="policy-project-controls-01",
        ),
        Capability.CONSTRAINT_SYNC_STATE: ReadConstraintSyncState(
            project_id=issue_identifier(IdKind.PROJECT),
            target_id=issue_identifier(IdKind.CONSTRAINT_SYNC_TARGET),
        ),
        Capability.CONSTRAINT_SYNC_DELTA: ReadConstraintSyncDelta(
            project_id=issue_identifier(IdKind.PROJECT),
            target_id=issue_identifier(IdKind.CONSTRAINT_SYNC_TARGET),
        ),
        Capability.CONSTRAINT_SYNC_CONFLICTS: ListConstraintSyncConflicts(
            project_id=issue_identifier(IdKind.PROJECT),
            target_id=issue_identifier(IdKind.CONSTRAINT_SYNC_TARGET),
        ),
        Capability.CONSTRAINT_SYNC_PREVIEW: PreviewConstraintSync(
            project_id=issue_identifier(IdKind.PROJECT),
            external_identity="synthetic.xlsx#Constraints",
            normalization_version="1",
            rows=(NormalizedExternalConstraintRow(external_row_key="row-1"),),
            idempotency_key="denial-sync-preview-0001",
        ),
        Capability.CONSTRAINT_SYNC_APPLY: ApplyConstraintSync(
            project_id=issue_identifier(IdKind.PROJECT),
            target_id=issue_identifier(IdKind.CONSTRAINT_SYNC_TARGET),
            run_id=issue_identifier(IdKind.CONSTRAINT_SYNC_RUN),
            lease_token="a" * 64,
            preview_digest="b" * 64,
            idempotency_key="denial-sync-apply-0001",
        ),
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: AcknowledgeConstraintSync(
            project_id=issue_identifier(IdKind.PROJECT),
            target_id=issue_identifier(IdKind.CONSTRAINT_SYNC_TARGET),
            run_id=issue_identifier(IdKind.CONSTRAINT_SYNC_RUN),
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
            idempotency_key="denial-sync-ack-0001",
        ),
        Capability.CONSTRAINT_SYNC_RESOLVE: ResolveConstraintSyncConflict(
            project_id=issue_identifier(IdKind.PROJECT),
            conflict_id=issue_identifier(IdKind.CONSTRAINT_SYNC_CONFLICT),
            resolution=ConstraintSyncResolution.KEEP_CANONICAL,
            expected_version=1,
            idempotency_key="denial-sync-resolve-0001",
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: ListConstraintExternalRefs(
            project_id=issue_identifier(IdKind.PROJECT)
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: ResolveConstraintExternalRefs(
            project_id=issue_identifier(IdKind.PROJECT),
            external_scope="sharepoint:site/drive/file",
            row_keys=("xl:1.1",),
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: BindConstraintExternalRefs(
            project_id=issue_identifier(IdKind.PROJECT),
            external_scope="sharepoint:site/drive/file",
            bindings=(
                {
                    "external_row_key": "xl:1.1",
                    "constraint_id": issue_identifier(IdKind.PROJECT_CONSTRAINT),
                },
            ),
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: UnbindConstraintExternalRef(
            external_ref_id=issue_identifier(IdKind.CONSTRAINT_EXTERNAL_REF),
            expected_version=1,
        ),
        Capability.CONSTRAINT_SIGNALS_LIST: ListConstraintSignals(
            project_id=issue_identifier(IdKind.PROJECT)
        ),
        Capability.CONSTRAINT_SIGNALS_REVIEW: ReviewConstraintSignals(
            project_id=issue_identifier(IdKind.PROJECT),
            reviews=(
                {
                    "signal_id": issue_identifier(IdKind.CONSTRAINT_SIGNAL),
                    "decision": "dismiss",
                    "expected_version": 1,
                },
            ),
        ),
        # PREPLOOP WP1: the Meeting record, with a minted Meeting id.
        Capability.MEETINGS_TRANSCRIPT_ATTACH: AttachMeetingTranscript(
            meeting_id=issue_identifier(IdKind.MEETING),
            workspace_path="20261203-Synthetic/transcript.md",
            sha256="0" * 64,
            size_bytes=10,
            format="timestamped_md_v1",
        ),
        Capability.MEETINGS_RECORD_READ: ReadMeetingRecords(
            meeting_ids=(issue_identifier(IdKind.MEETING),)
        ),
        # WP-LMR-2: semantic search (no identifier to mint).
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: SemanticSearch(query="synthetic rain delay"),
        # WP-SUS-2: standup signals (no identifier to mint; a minted signal id).
        Capability.STANDUP_SIGNALS_PACK: PackStandupSignals(),
        Capability.STANDUP_SIGNALS_LIST: ListStandupSignals(),
        Capability.STANDUP_SIGNALS_REVIEW: ReviewStandupSignals(
            reviews=(
                {
                    "signal_id": issue_identifier(IdKind.STANDUP_SIGNAL),
                    "decision": "dismiss",
                    "expected_version": 1,
                },
            )
        ),
        # PREPLOOP WP2/WP3: prep runs and the planner, on minted identifiers.
        Capability.PREP_PLAN_READ: ReadPrepPlan(meeting_id=issue_identifier(IdKind.MEETING)),
        Capability.PREP_PLAN_REFINE: RefinePrepPlan(
            plan_id=issue_identifier(IdKind.PREP_PLAN), terms=("synthetic crane",)
        ),
        Capability.PREP_RUN_SUBMIT: SubmitPrepRun(
            meeting_id=issue_identifier(IdKind.MEETING),
            items=({"kind": "topic", "title": "Synthetic topic"},),
        ),
        Capability.PREP_RUN_READ: ReadPrepRuns(meeting_id=issue_identifier(IdKind.MEETING)),
        # PREPLOOP WP4: prep reviews, on minted identifiers.
        Capability.PREP_REVIEWS_DUE: ListPrepReviewsDue(),
        Capability.PREP_REVIEW_LEASE: LeasePrepReview(run_id=issue_identifier(IdKind.PREP_RUN)),
        Capability.PREP_REVIEW_PACKET_READ: ReadPrepReviewPacket(
            lease_id=issue_identifier(IdKind.PREP_REVIEW_LEASE)
        ),
        Capability.PREP_REVIEW_SUBMIT: SubmitPrepReview(
            lease_id=issue_identifier(IdKind.PREP_REVIEW_LEASE),
            verdicts=({"item_id": issue_identifier(IdKind.PREP_ITEM), "verdict": "not_covered"},),
            useful=3,
            useful_reasons=("synthetic",),
        ),
        Capability.PREP_REVIEW_DISPUTES: ListPrepReviewDisputes(),
        Capability.PREP_REVIEW_RULE: RulePrepReview(
            run_id=issue_identifier(IdKind.PREP_RUN),
            verdicts=({"item_id": issue_identifier(IdKind.PREP_ITEM), "verdict": "covered"},),
        ),
        Capability.PREP_REVIEW_READ: ReadPrepReview(run_id=issue_identifier(IdKind.PREP_RUN)),
        # PREPLOOP WP5/WP6: gaps, lessons and trends, on minted identifiers.
        Capability.PREP_GAPS_DUE: ListPrepGapsDue(),
        Capability.PREP_GAPS_SEARCH: SearchPrepGaps(run_id=issue_identifier(IdKind.PREP_RUN)),
        Capability.PREP_GAPS_REPORT: ReportPrepGaps(
            run_id=issue_identifier(IdKind.PREP_RUN),
            finds=({"query_id": "gq_0123456789abcdef", "url": "https://example.invalid/a.pdf"},),
        ),
        Capability.PREP_LESSONS_LIST: ListPrepLessons(),
        Capability.PREP_LESSON_VETO: VetoPrepLesson(
            lesson_id=issue_identifier(IdKind.PREP_LESSON), reason="synthetic"
        ),
        Capability.PREP_TRENDS_READ: ReadPrepTrends(),
        # WP-RMNT-1: notebook transcription, on a minted read id and version 1.
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING: ListPendingNotebookTranscriptions(),
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES: ReadNotebookTranscriptionPages(
            read_id=issue_identifier(IdKind.NOTEBOOK_READ), version=1
        ),
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: SubmitNotebookTranscription(
            read_id=issue_identifier(IdKind.NOTEBOOK_READ),
            version=1,
            ink_set_sha256="0" * 64,
            transcription={"schema": "notebook_transcription_v1", "pages": []},
        ),
        # WP-ELR-2a: one entity's links, on a minted identifier.
        Capability.KNOWLEDGE_ENTITY_LINKS_READ: ReadEntityLinks(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        # WP-PDI-3: the eight project-document reads, on the empty-world samples.
        **{
            capability: command
            for capability, command in semantic_search_commands("authorization").items()
            if capability in PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD
            # WP-CITE: `records.cite`, on its one synthetic id.
            or capability is Capability.RECORDS_CITE
        },
        # PC-CM-IMP-WP07's handler-backed Constraint Management mutations, on the same
        # terms: minted identifiers and a version of 1, so a denial test fails on
        # the authority and never on the shape.
        Capability.CONSTRAINTS_CREATE: CreateConstraintDraft(
            project_id=issue_identifier(IdKind.PROJECT), description="A drafted control."
        ),
        Capability.CONSTRAINTS_CREATE_PUBLISHED: CreatePublishedConstraint(
            project_id=issue_identifier(IdKind.PROJECT),
            category_id=issue_identifier(IdKind.CONSTRAINT_CATEGORY),
            description="A control, published as it is raised.",
        ),
        Capability.CONSTRAINTS_PUBLISH: PublishConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT), expected_version=1
        ),
        Capability.CONSTRAINTS_UPDATE: UpdateConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT),
            expected_version=1,
            current_update="Awaiting the survey.",
        ),
        Capability.CONSTRAINTS_TRANSITION: TransitionConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT),
            to_state=ConstraintLifecycleState.PENDING,
            expected_version=1,
        ),
        Capability.CONSTRAINTS_CLOSE: CloseConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT), expected_version=1
        ),
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: CloseConstraintWithFollowUp(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT),
            expected_version=1,
            successor_description="The follow-up control.",
        ),
        Capability.CONSTRAINTS_VOID: VoidConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT),
            expected_version=1,
            void_reason="Raised in error.",
        ),
        Capability.CONSTRAINTS_REOPEN: ReopenConstraint(
            constraint_id=issue_identifier(IdKind.PROJECT_CONSTRAINT),
            to_state=ConstraintLifecycleState.IDENTIFIED,
            expected_version=1,
        ),
        Capability.CONSTRAINT_CATEGORIES_CREATE: CreateConstraintCategory(
            project_id=issue_identifier(IdKind.PROJECT), code_segment="MEP", title="Mechanical"
        ),
        Capability.CONSTRAINT_CATEGORIES_UPDATE: UpdateConstraintCategory(
            category_id=issue_identifier(IdKind.CONSTRAINT_CATEGORY),
            expected_version=1,
            title="Site Logistics",
        ),
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: DeactivateConstraintCategory(
            category_id=issue_identifier(IdKind.CONSTRAINT_CATEGORY), expected_version=1
        ),
        Capability.CONSTRAINT_CATEGORIES_REORDER: ReorderConstraintCategories(
            project_id=issue_identifier(IdKind.PROJECT),
            ordered_category_ids=(issue_identifier(IdKind.CONSTRAINT_CATEGORY),),
            expected_versions=(1,),
        ),
        # The entity plane's authoring half (`WP-RI-A-02`). Every identifier is
        # minted for the reason the reads above mint theirs, and every
        # `expected_version` is 1: a denial test must fail on the authority and
        # nothing else, so the request has to be well formed enough that a
        # `conflict` or an `invalid_request` cannot stand in for a `denied`.
        Capability.ENTITIES_IDENTIFIERS_LIST: ListEntityIdentifiers(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.ENTITIES_ALIASES_LIST: ListEntityAliases(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        # `RI-ENT-WP-10`'s five record-family reads. Minted identifiers for the
        # reason every read above mints one, and `perspective` is spelled out
        # because the command has no default: an omitted one is an
        # `invalid_request`, which would stand in for the `denied` these tests
        # exist to prove.
        Capability.ENTITIES_PROFILE: GetEntityProfile(entity_id=issue_identifier(IdKind.ENTITY)),
        Capability.ENTITIES_NAMES_LIST: ListEntityNames(entity_id=issue_identifier(IdKind.ENTITY)),
        Capability.ENTITIES_ADDRESSES_LIST: ListEntityAddresses(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.ENTITIES_COMMUNICATION_LIST: ListEntityCommunicationMethods(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.ENTITIES_PARTICIPATIONS_LIST: ListEntityParticipations(
            entity_id=issue_identifier(IdKind.ENTITY), perspective="participant"
        ),
        # `RI-ENT-WP-11`'s record-family writes. Every field the command
        # requires is stated, for the reason the reads above mint identifiers:
        # a command that could not be constructed would answer
        # `invalid_request`, which would stand in for the `denied` these tests
        # exist to prove.
        Capability.ENTITIES_NAMES_ADD: AddEntityName(
            entity_id=issue_identifier(IdKind.ENTITY),
            name_type_code=NameTypeCode.LEGAL,
            display_value="Synthetic Person",
            idempotency_key="policy-entity-names-add",
        ),
        Capability.ENTITIES_NAMES_SUPERSEDE: SupersedeEntityName(
            entity_name_id=issue_identifier(IdKind.ENTITY_NAME),
            expected_version=1,
            entity_id=issue_identifier(IdKind.ENTITY),
            name_type_code=NameTypeCode.LEGAL,
            display_value="Synthetic Person",
            idempotency_key="policy-entity-names-supersede",
        ),
        Capability.ENTITIES_NAMES_RETIRE: RetireEntityName(
            entity_name_id=issue_identifier(IdKind.ENTITY_NAME),
            expected_version=1,
            idempotency_key="policy-entity-names-retire",
        ),
        Capability.ENTITIES_ADDRESSES_ADD: AddEntityAddress(
            entity_id=issue_identifier(IdKind.ENTITY),
            address_type_code=AddressTypeCode.BUSINESS,
            raw_value="1 Synthetic Way",
            idempotency_key="policy-entity-addresses-add",
        ),
        Capability.ENTITIES_ADDRESSES_REVISE: ReviseEntityAddress(
            entity_address_id=issue_identifier(IdKind.ENTITY_ADDRESS),
            expected_version=1,
            entity_id=issue_identifier(IdKind.ENTITY),
            address_type_code=AddressTypeCode.BUSINESS,
            raw_value="2 Synthetic Way",
            idempotency_key="policy-entity-addresses-revise",
        ),
        Capability.ENTITIES_ADDRESSES_RETIRE: RetireEntityAddress(
            entity_address_id=issue_identifier(IdKind.ENTITY_ADDRESS),
            expected_version=1,
            idempotency_key="policy-entity-addresses-retire",
        ),
        Capability.ENTITIES_COMMUNICATION_ADD: AddEntityCommunicationMethod(
            entity_id=issue_identifier(IdKind.ENTITY),
            method_type_code=CommunicationMethodTypeCode.EMAIL,
            usage_context_code=CommunicationUsageContextCode.CORPORATE,
            display_value="policy.synthetic@example.test",
            idempotency_key="policy-entity-communication-add",
        ),
        Capability.ENTITIES_COMMUNICATION_REVISE: ReviseEntityCommunicationMethod(
            communication_method_id=issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD),
            expected_version=1,
            entity_id=issue_identifier(IdKind.ENTITY),
            method_type_code=CommunicationMethodTypeCode.EMAIL,
            usage_context_code=CommunicationUsageContextCode.CORPORATE,
            display_value="policy.corrected@example.test",
            idempotency_key="policy-entity-communication-revise",
        ),
        Capability.ENTITIES_COMMUNICATION_RETIRE: RetireEntityCommunicationMethod(
            communication_method_id=issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD),
            expected_version=1,
            idempotency_key="policy-entity-communication-retire",
        ),
        Capability.ENTITIES_PARTICIPATIONS_CREATE: CreateEntityParticipation(
            project_entity_id=issue_identifier(IdKind.ENTITY),
            participant_entity_id=issue_identifier(IdKind.ENTITY),
            project_display_name="Synthetic Person on Synthetic Project",
            role_basis_code=RoleBasisCode.CONTRACTUAL,
            stakeholder_side_code=StakeholderSideCode.DESIGN,
            stakeholder_class_code=StakeholderClassCode.CORE,
            relationship_status_code=ParticipationStatusCode.ACTIVE,
            idempotency_key="policy-entity-participations-create",
        ),
        Capability.ENTITIES_PARTICIPATIONS_REVISE: ReviseEntityParticipation(
            participation_id=issue_identifier(IdKind.ENTITY_PROJECT_PARTICIPATION),
            expected_version=1,
            project_entity_id=issue_identifier(IdKind.ENTITY),
            participant_entity_id=issue_identifier(IdKind.ENTITY),
            project_display_name="Synthetic Person, corrected",
            role_basis_code=RoleBasisCode.CONTRACTUAL,
            stakeholder_side_code=StakeholderSideCode.DESIGN,
            stakeholder_class_code=StakeholderClassCode.CORE,
            relationship_status_code=ParticipationStatusCode.ACTIVE,
            idempotency_key="policy-entity-participations-revise",
        ),
        Capability.ENTITIES_PARTICIPATIONS_END: EndEntityParticipation(
            participation_id=issue_identifier(IdKind.ENTITY_PROJECT_PARTICIPATION),
            expected_version=1,
            idempotency_key="policy-entity-participations-end",
        ),
        Capability.ENTITIES_AFFILIATIONS_CREATE: CreateEntityAffiliation(
            person_entity_id=issue_identifier(IdKind.ENTITY),
            affiliation_type_code=AffiliationTypeCode.EMPLOYMENT,
            idempotency_key="policy-entity-affiliations-create",
            organization_entity_id=issue_identifier(IdKind.ENTITY),
        ),
        Capability.ENTITIES_AFFILIATIONS_REVISE: ReviseEntityAffiliation(
            affiliation_id=issue_identifier(IdKind.PERSON_ORGANIZATION_AFFILIATION),
            expected_version=1,
            person_entity_id=issue_identifier(IdKind.ENTITY),
            affiliation_type_code=AffiliationTypeCode.EMPLOYMENT,
            organization_entity_id=issue_identifier(IdKind.ENTITY),
            idempotency_key="policy-entity-affiliations-revise",
        ),
        Capability.ENTITIES_AFFILIATIONS_END: EndEntityAffiliation(
            affiliation_id=issue_identifier(IdKind.PERSON_ORGANIZATION_AFFILIATION),
            expected_version=1,
            idempotency_key="policy-entity-affiliations-end",
        ),
        Capability.ENTITIES_CREATE: CreateEntity(
            entity_type=EntityType.PERSON,
            display_name="Synthetic Person",
            idempotency_key="policy-entity-create",
        ),
        Capability.ENTITIES_UPDATE: UpdateEntity(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            reason="A synthetic correction.",
            idempotency_key="policy-entity-update",
            display_name="Synthetic Person",
        ),
        Capability.ENTITIES_ARCHIVE: ArchiveEntity(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            reason="A synthetic withdrawal.",
            idempotency_key="policy-entity-archive",
        ),
        Capability.ENTITIES_RESTORE: RestoreEntity(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            reason="A synthetic restoration.",
            idempotency_key="policy-entity-restore",
        ),
        Capability.ENTITIES_IDENTIFIERS_BIND: BindEntityIdentifier(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            namespace=CallerNamespace.EMAIL,
            display_value="synthetic@example.test",
            idempotency_key="policy-entity-bind",
        ),
        Capability.ENTITIES_IDENTIFIERS_RETIRE: RetireEntityIdentifier(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            identifier_id=issue_identifier(IdKind.EXTERNAL_IDENTIFIER),
            expected_identifier_version=1,
            reason="A synthetic retirement.",
            idempotency_key="policy-entity-retire-identifier",
        ),
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: SupersedeEntityIdentifier(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            identifier_id=issue_identifier(IdKind.EXTERNAL_IDENTIFIER),
            expected_identifier_version=1,
            namespace=CallerNamespace.EMAIL,
            display_value="synthetic.new@example.test",
            reason="A synthetic replacement.",
            idempotency_key="policy-entity-supersede-identifier",
        ),
        Capability.ENTITIES_ALIASES_ADD: AddEntityAlias(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            alias_type=AliasType.NICKNAME,
            display_value="Synth",
            idempotency_key="policy-entity-add-alias",
        ),
        Capability.ENTITIES_ALIASES_RETIRE: RetireEntityAlias(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            alias_id=issue_identifier(IdKind.ENTITY_ALIAS),
            expected_alias_version=1,
            reason="A synthetic retirement.",
            idempotency_key="policy-entity-retire-alias",
        ),
        Capability.ENTITIES_ALIASES_SUPERSEDE: SupersedeEntityAlias(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_version=1,
            alias_id=issue_identifier(IdKind.ENTITY_ALIAS),
            expected_alias_version=1,
            alias_type=AliasType.NICKNAME,
            display_value="Synthetic",
            reason="A synthetic correction.",
            idempotency_key="policy-entity-supersede-alias",
        ),
        Capability.ENTITIES_ASSIGNMENTS_LIST: ListEntityAssignments(
            entity_id=issue_identifier(IdKind.ENTITY)
        ),
        Capability.ENTITIES_ASSIGNMENTS_CREATE: CreateEntityAssignment(
            entity_id=issue_identifier(IdKind.ENTITY),
            expected_entity_version=1,
            assignment_type=AssignmentType.PROJECT_ASSIGNMENT,
            idempotency_key="policy-assignment-create",
        ),
        Capability.ENTITIES_ASSIGNMENTS_REVISE: ReviseEntityAssignment(
            assignment_id=issue_identifier(IdKind.ASSIGNMENT),
            expected_version=1,
            idempotency_key="policy-assignment-revise",
            role="Synthetic Role",
        ),
        Capability.ENTITIES_ASSIGNMENTS_END: EndEntityAssignment(
            assignment_id=issue_identifier(IdKind.ASSIGNMENT),
            expected_version=1,
            reason="A synthetic withdrawal.",
            idempotency_key="policy-assignment-end",
            end_now=True,
        ),
        Capability.ENTITIES_RELATIONSHIPS_CREATE: CreateEntityRelationship(
            from_entity_id=issue_identifier(IdKind.ENTITY),
            expected_from_version=1,
            relationship_type=EntityRelationshipType.WORKS_FOR,
            to_entity_id=issue_identifier(IdKind.ENTITY),
            expected_to_version=1,
            idempotency_key="policy-relationship-create",
        ),
        Capability.ENTITIES_RELATIONSHIPS_REVISE: ReviseEntityRelationship(
            relationship_id=issue_identifier(IdKind.ENTITY_RELATIONSHIP),
            expected_version=1,
            idempotency_key="policy-relationship-revise",
        ),
        Capability.ENTITIES_RELATIONSHIPS_END: EndEntityRelationship(
            relationship_id=issue_identifier(IdKind.ENTITY_RELATIONSHIP),
            expected_version=1,
            reason="A synthetic withdrawal.",
            idempotency_key="policy-relationship-end",
            end_now=True,
        ),
        Capability.ENTITIES_OBSERVATIONS_LIST: ListEntityObservations(),
        Capability.ENTITIES_OBSERVE: ObserveEntityMention(
            kind=ObservationKind.CONTACT_RECORD,
            authority=ObservationAuthority.SOURCE_OBSERVATION,
            observed_value="Alice Chen",
            observed_at=WHEN,
            idempotency_key="policy-entities-observe",
            source_id=issue_identifier(IdKind.SOURCE),
            source_object_id=issue_identifier(IdKind.SOURCE_OBJECT),
            source_version_id=issue_identifier(IdKind.VERSION),
        ),
        # `defer` rather than `link_existing`, because this matrix is about
        # authorization and a disposition that binds an identity would need a
        # staged entity to bind to -- which would make a denial indistinguishable
        # from a missing fixture.
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: ResolveUnresolvedMention(
            observation_id=issue_identifier(IdKind.ENTITY_OBSERVATION),
            expected_resolution_version=0,
            disposition=ResolutionDisposition.DEFER,
            idempotency_key="policy-entities-resolve",
            reason="there is not enough identity evidence yet",
        ),
        # WP-MTG-04 (plan D-32c). Well-formed and naming the scene's staged
        # series-bound Meeting, on the same terms as every row here: the only
        # thing wrong in a denial test must be the authority.
        Capability.MEETINGS_CREATE: CreateMeeting(
            title="A policy meeting",
            start_at=WHEN,
            timezone_name="UTC",
            idempotency_key="policy-meetings-create",
        ),
        Capability.MEETINGS_READ: ReadMeeting(meeting_id=scene.meeting_id),
        Capability.MEETINGS_LIST: ListMeetings(),
        Capability.MEETINGS_SEARCH: SearchMeetings(query="synthetic"),
        Capability.MEETINGS_UPDATE: UpdateMeeting(
            meeting_id=scene.meeting_id,
            expected_version=1,
            idempotency_key="policy-meetings-update",
            title="A policy meeting, retitled",
        ),
        Capability.MEETINGS_SERIES_UPDATE: UpdateMeetingSeries(
            meeting_series_id=scene.meeting_series_id,
            expected_version=1,
            idempotency_key="policy-meetings-series-update",
            title="A policy meeting series, retitled",
        ),
        Capability.MEETINGS_PROVIDER_BIND: BindMeetingProvider(
            action="bind",
            meeting_id=scene.meeting_id,
            expected_version=1,
            idempotency_key="policy-meetings-provider-bind",
            calendar_ref="cal-synthetic",
            ical_uid="uid-policy@example.invalid",
        ),
        Capability.MEETINGS_PROVIDER_REVIEW: ReviewMeetingProviders(),
        Capability.MEETINGS_PROVIDER_RECONCILE: ReconcileMeetingProviders(
            items=({"action": "no_provider_event", "meeting_id": scene.meeting_id},),
            idempotency_key="policy-meetings-provider-reconcile",
        ),
        Capability.RECORD_EVENTS_LIST: ListRecordEvents(),
        # KLP-WP-03: the six Knowledge Assertion names.
        Capability.KNOWLEDGE_ASSERTIONS_READ: ReadKnowledgeAssertion(
            assertion_id="kasr_policyknowledge0001"
        ),
        Capability.KNOWLEDGE_ASSERTIONS_LIST: ListKnowledgeAssertions(),
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: SearchKnowledgeAssertions(query="synthetic"),
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: GetKnowledgeAssertionHistory(
            assertion_id="kasr_policyknowledge0001"
        ),
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: RevealKnowledgeAssertion(
            assertion_id="kasr_policyknowledge0001"
        ),
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: CreateKnowledgeAssertion(
            subject_kind=KnowledgeSubjectKind.PRINCIPAL,
            subject_id=scene.principal.principal_id,
            predicate_code="policy.requirement",
            value="A policy knowledge value",
            idempotency_key="policy-knowledge-create",
        ),
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: SubmitKnowledgeAssertion(
            source_profile_id="kdsp_policyknowledge0001",
            external_run_id="policy-run",
            external_candidate_id="policy-candidate",
            subject_kind=KnowledgeSubjectKind.PRINCIPAL,
            subject_id=scene.principal.principal_id,
            predicate_code="policy.requirement",
            value="A policy observed value",
            evidence=(
                {
                    "identity_kind": "external_object",
                    "external_object_id": "policy-object",
                    "content_hash": "e" * 64,
                    "role": "direct",
                },
            ),
        ),
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: CheckpointKnowledgeDiscovery(
            source_profile_id="kdsp_policyknowledge0001",
            expected_version=0,
            external_run_id="policy-run",
            submitted_candidate_count=1,
            checkpoint_kind=KnowledgeCheckpointKind.SYNTHETIC,
            private_envelope="policy-opaque-state",
            idempotency_key="policy-knowledge-checkpoint",
        ),
        Capability.RECORD_EVENTS_PROVENANCE: GetRecordEventProvenance(
            event_id="rcev_policyknowledge0001"
        ),
        # Record lineage S1, the Issue plane: well-formed, so the only thing
        # wrong in a denial test is the authority.
        Capability.ISSUES_CREATE: CreateIssue(
            title="A policy issue", idempotency_key="policy-issues-create"
        ),
        Capability.ISSUES_READ: ReadIssue(issue_id="sit_policyissue0001"),
        Capability.ISSUES_LIST: ListIssues(),
        Capability.ISSUES_UPDATE: UpdateIssue(
            issue_id="sit_policyissue0001",
            expected_version=1,
            idempotency_key="policy-issues-update",
            title="A policy issue, retitled",
        ),
        Capability.ISSUES_PROJECT_LINKS_ADD: AddIssueProjectLink(
            issue_id="sit_policyissue0001",
            project_id="prj_policyproject0001",
            expected_membership_revision=0,
            idempotency_key="policy-issues-project-links-add",
        ),
        Capability.ISSUES_PROJECT_LINKS_END: EndIssueProjectLink(
            issue_id="sit_policyissue0001",
            project_id="prj_policyproject0001",
            expected_membership_revision=1,
            idempotency_key="policy-issues-project-links-end",
            reason="the policy issue left the project",
        ),
        # Record lineage S1, memberships, associations, the reverse read and note history.
        Capability.ISSUES_MEMBERSHIPS_ADD: AddIssueMembership(
            issue_id="sit_policyissue0001",
            member={"family": "task", "record_id": "tsk_policytask00001"},
            role="work",
            idempotency_key="policy-issues-memberships-add-0001",
        ),
        Capability.ISSUES_MEMBERSHIPS_END: EndIssueMembership(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-issues-memberships-end-0001",
            reason="the policy task left the issue",
        ),
        Capability.RECORDS_ASSOCIATIONS_ASSERT: AssertRecordAssociation(
            from_record={"family": "commitment", "record_id": "cmt_policycommitment01"},
            to_record={"family": "meeting_note_version", "record_id": "mnote_policynote00001"},
            relation_type="originated_from",
            idempotency_key="policy-records-associations-assert-0001",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_policymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_policynote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_CORRECT: CorrectRecordAssociation(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-records-associations-correct-0001",
            reason="the policy origin passage was narrowed",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_policymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_policynote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_END: EndRecordAssociation(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-records-associations-end-0001",
            reason="the policy association was wrong",
        ),
        Capability.RECORDS_LINEAGE: ReadRecordLineage(
            origin={"family": "task", "record_id": "tsk_policytask00001"}
        ),
        Capability.MEETINGS_NOTES_VERSIONS: ListMeetingNoteVersions(
            meeting_id="mtg_policymeeting0001"
        ),
        Capability.MEETINGS_NOTES_READ_VERSION: ReadMeetingNoteVersion(
            meeting_id="mtg_policymeeting0001", note_version_id="mnote_policynote00001"
        ),
        # Record lineage S2: the four wired names.
        Capability.ISSUES_CLOSE: CloseIssue(
            issue_id="sit_policyissue0001",
            expected_version=1,
            idempotency_key="policy-issues-close-0001",
            outcome="the policy issue was resolved",
            closure_evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_policymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_policynote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "resolution",
                },
            ),
        ),
        Capability.ISSUES_REOPEN: ReopenIssue(
            issue_id="sit_policyissue0001",
            expected_version=2,
            idempotency_key="policy-issues-reopen-0001",
            reason="the policy issue recurred",
        ),
        Capability.ISSUES_CLOSURE_READINESS: ReadIssueClosureReadiness(
            issue_id="sit_policyissue0001"
        ),
        Capability.ISSUES_MEMBERSHIPS_CORRECT: CorrectIssueMembership(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-issues-memberships-correct-0001",
            reason="the policy task was resolved",
        ),
        Capability.ISSUES_HANDOFFS_RECORD: RecordIssueHandoff(
            issue_id="sit_policyissue0001",
            commitment_id="cmt_policycommitment01",
            from_side="counterparty",
            effective_at="2026-08-09T12:00:00+00:00",
            reason="the policy counterparty handed back",
            evidence_anchor={
                "family": "meeting_note_version",
                "root_id": "mtg_policymeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_policynote00001",
                "source_sha256": "a" * 64,
                "role": "handoff",
            },
            idempotency_key="policy-issues-handoffs-record-0001",
        ),
        Capability.ISSUES_HANDOFFS_LIST: ListIssueHandoffs(issue_id="sit_policyissue0001"),
        Capability.ISSUES_WORK_CREATE_TASK: CreateIssueWorkTask(
            issue_id="sit_policyissue0001",
            idempotency_key="policy-issues-work-create-task-0001",
            task={"title": "the policy task", "origin_kind": "direct_principal"},
        ),
        Capability.ISSUES_WORK_CREATE_COMMITMENT: CreateIssueWorkCommitment(
            issue_id="sit_policyissue0001",
            idempotency_key="policy-issues-work-create-commitment-0001",
            commitment={
                "counterparty_entity_id": "ent_policycounterparty01",
                "direction": "owed_to_principal",
                "summary": "the policy commitment",
                "origin_evidence_ref": "cap_policyorigin00001",
            },
        ),
        # Record lineage S3 (S3 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONTEST: ContestRecordAssociation(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-records-associations-contest-0001",
            reason="the policy association is disputed",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_policymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_policynote00001",
                    "source_sha256": "a" * 64,
                    "role": "contradicts",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: ReinstateRecordAssociation(
            link_id="irl_policylink00001",
            expected_revision=2,
            idempotency_key="policy-records-associations-reinstate-0001",
            reason="the policy dispute was resolved",
            evidence_anchors=(
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_policymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_policynote00001",
                    "source_sha256": "a" * 64,
                    "role": "corroborates",
                },
            ),
        ),
        Capability.RECORDS_ASSOCIATIONS_HISTORY: ReadRecordAssociationHistory(
            link_id="irl_policylink00001"
        ),
        Capability.ISSUES_HISTORY: ReadIssueHistory(issue_id="sit_policyissue0001"),
        Capability.ISSUES_TIMELINE: ReadIssueTimeline(issue_id="sit_policyissue0001"),
        Capability.ISSUES_HANDOFFS_CORRECT: CorrectIssueHandoff(
            handoff_id="ihnd_policyhandoff0001",
            action="void",
            reason="the policy handoff did not happen",
            evidence_anchor={
                "family": "meeting_note_version",
                "root_id": "mtg_policymeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_policynote00001",
                "source_sha256": "a" * 64,
                "role": "contradicts",
            },
            idempotency_key="policy-issues-handoffs-correct-0001",
        ),
        Capability.RECORDS_BACKFILL_PLAN: PlanLineageBackfill(
            idempotency_key="policy-records-backfill-plan-0001"
        ),
        Capability.RECORDS_BACKFILL_REPORT: ReportLineageBackfill(run_id="lbfr_policyrun000001"),
        # Record lineage S4 (S4 contract section 7).
        Capability.PROGRAMS_MEMBERS_RESOLVE: ResolveProgramMembers(
            program_entity_ids=("ent_policyprogram0001",)
        ),
        Capability.PROGRAMS_OVERVIEW: ReadProgramOverview(
            program_entity_ids=("ent_policyprogram0001",)
        ),
        Capability.COMMITMENTS_V2_READ: ReadCommitmentV2(commitment_id="cmt_policycommit00001"),
        Capability.COMMITMENTS_V2_LIST: ListCommitmentsV2(),
        Capability.COMMITMENTS_V2_SEARCH: SearchCommitmentsV2(query="policy"),
        Capability.COMMITMENTS_V2_WAITING_ON: WaitingOnV2(),
        Capability.REPORTS_MANIFEST: ReadReportManifest(report_id="rpt_policyreport00001"),
        # Record lineage S3.1 (S3.1 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: ConfirmRecordAssociation(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-records-associations-confirm-0001",
            reason="the policy association was confirmed",
        ),
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: ConfirmIssueMembership(
            link_id="irl_policylink00001",
            expected_revision=1,
            idempotency_key="policy-issues-memberships-confirm-0001",
            reason="the policy membership was confirmed",
        ),
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: ConfirmIssueProjectLink(
            issue_id="sit_policyissue0001",
            project_id="prj_policyproject0001",
            expected_membership_revision=1,
            idempotency_key="policy-issues-project-links-confirm-0001",
            reason="the policy project link was confirmed",
        ),
        Capability.RECORDS_LINEAGE_RELATED: ReadRelatedRecords(
            seeds=({"family": "task", "record_id": "tsk_policytask00001"},)
        ),
        # CPM Workbench S5b-2 (contract section 3.5.1): synthetic identifiers.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: ImportSchedulePublication(
            project_id="prj_policyproject0001",
            series_name="Policy master schedule",
            enrollment_id=scene.enrollment.enrollment_id,
            source_object_id="obj_policyobject0001",
            source_version_id="ver_policyversion001",
            publication_role="update",
            idempotency_key="policy-schedule-import-0001",
        ),
        Capability.SCHEDULE_SERIES_LIST: ListScheduleSeries(project_id="prj_policyproject0001"),
        Capability.SCHEDULE_PUBLICATIONS_LIST: ListSchedulePublications(
            series_id="sser_policyseries0001"
        ),
        Capability.SCHEDULE_PUBLICATIONS_READ: ReadSchedulePublication(
            publication_id="spub_policypublic001"
        ),
        Capability.SCHEDULE_ACTIVITIES_LIST: ListScheduleActivities(
            publication_id="spub_policypublic001"
        ),
        Capability.SCHEDULE_ACTIVITIES_HISTORY: ReadScheduleActivityHistory(
            schedule_activity_id="sact_policyactivity01"
        ),
        Capability.SCHEDULE_CHANGES_LIST: ListScheduleChanges(
            from_publication_id="spub_policypublic001", to_publication_id="spub_policypublic002"
        ),
        # Schedule Scenarios S6-3: synthetic plane commands.
        **scenario_commands("policy"),
        # Files workspace WP5: synthetic plane commands.
        **files_commands("policy"),
        **publication_commands("policy"),
        **communications_commands("policy"),
        **schedule_p6_commands("policy"),
        **project_reports_commands("policy"),
        **meeting_context_commands("policy"),
        **status_override_commands("policy"),
    }


def a_permitted_purpose(capability: Capability) -> Purpose:
    """One purpose the domain permits for `capability`."""
    return sorted(permitted_purposes(capability))[0]


def a_forbidden_purpose(capability: Capability) -> Purpose:
    """One purpose the domain does *not* permit for `capability`.

    Derived from the domain rule rather than listed, so a change to the
    capability-to-purpose binding cannot leave this test asserting an escalation
    that is no longer one.
    """
    permitted = permitted_purposes(capability)
    return next(purpose for purpose in sorted(Purpose) if purpose not in permitted)


def invoke(
    service: ApplicationService,
    principal: Principal,
    capability: Capability,
    purpose: Purpose,
    command: Command,
) -> ResponseEnvelope:
    return service.invoke(
        metadata_for(capability, purpose, principal), command, principal=principal
    )


# Phase A defines these authenticated contracts before phase B supplies the
# service handlers. They are intentionally absent from an invocation matrix
# whose premise is that dispatch reaches an implemented handler; the domain
# policy pair matrix still exercises every one directly.
HANDLER_UNWIRED_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    # `PC-CM-RUN01-WP07` wired `constraints.create_published`, which was the
    # last declared name without a handler, so this set is empty. It stays a
    # set, and the rules below stay written against it, because that is the
    # shape a future package needs to declare a name ahead of wiring it.
)
CONTRACT_ONLY_CAPABILITIES: Final = frozenset(
    {
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
    }
)
ALL_CAPABILITIES = [
    capability
    for capability in Capability
    if capability not in CONTRACT_ONLY_CAPABILITIES | HANDLER_UNWIRED_CAPABILITIES
]


def test_the_handler_invocation_matrix_excludes_only_known_non_handlers() -> None:
    assert set(Capability) - set(_HANDLERS) == HANDLER_UNWIRED_CAPABILITIES
    assert set(_HANDLERS) >= CONTRACT_ONLY_CAPABILITIES


#: The family whose claim is a zero — a capture reaches no source provider at
#: all — and which therefore has no non-vacuity control of its own.
CAPTURE_CAPABILITIES = frozenset(c for c in Capability if c.value.startswith("capture."))


def test_the_service_offers_exactly_one_public_entry_point() -> None:
    """The structural claim every behavioural test below rests on.

    If a second public method appeared — a per-capability convenience, an
    "internal" variant, a handler exposed for a transport's benefit — this fails,
    and the exhaustiveness of the denial matrix stops being exhaustive.
    """
    public = sorted(name for name in dir(ApplicationService) if not name.startswith("_"))
    assert public == ["available_capabilities", "invoke"], (
        f"ApplicationService gained a second door: {public}"
    )

    # **The claim is unchanged and the guard is sharper.** WP-28 added
    # `available_capabilities`, which is a read-only `property`: it executes no
    # request, opens no transaction, reaches no repository and takes no
    # `Principal`, so it is not a door — it answers "which capabilities can this
    # composed process serve", which `capabilities.get` and the MCP tool list
    # both need and neither may guess at.
    #
    # So the exhaustiveness of the denial matrix below now rests on two
    # statements rather than one: exactly one public name is *callable*, and the
    # set of public properties is exactly this one. A per-capability convenience,
    # an "internal" variant, or a handler exposed for a transport's benefit fails
    # the first; a second property — which is where a read that skipped
    # `authorize` could hide — fails the second.
    properties = sorted(
        name for name in public if isinstance(getattr(ApplicationService, name), property)
    )
    assert properties == ["available_capabilities"], (
        f"ApplicationService gained a second public property: {properties}"
    )
    callables = sorted(name for name in public if name not in properties)
    assert callables == ["invoke"], f"ApplicationService gained a second door: {callables}"


@pytest.mark.parametrize("capability", ALL_CAPABILITIES, ids=lambda c: c.value)
def test_every_capability_is_denied_to_an_unauthenticated_principal(
    scene: Scene, capability: Capability
) -> None:
    unauthenticated = Principal(
        principal_id=scene.principal.principal_id,
        kind=PrincipalKind.OPERATOR,
        authenticated=False,
    )
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        unauthenticated,
        capability,
        a_permitted_purpose(capability),
        commands_for(scene)[capability],
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED
    assert scene.world.audit[-1].denial_reason is DenialReason.PRINCIPAL_NOT_AUTHENTICATED


@pytest.mark.parametrize("capability", ALL_CAPABILITIES, ids=lambda c: c.value)
def test_every_capability_is_denied_to_a_principal_that_cannot_hold_authority(
    scene: Scene, capability: Capability
) -> None:
    """A model gateway is authenticated and still cannot act (`ACT-PKL-007`)."""
    model = Principal(
        principal_id=scene.principal.principal_id,
        kind=PrincipalKind.LOCAL_MODEL_GATEWAY,
        authenticated=True,
    )
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        model,
        capability,
        a_permitted_purpose(capability),
        commands_for(scene)[capability],
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED
    assert scene.world.audit[-1].denial_reason is DenialReason.PRINCIPAL_MAY_NOT_HOLD_AUTHORITY


@pytest.mark.parametrize("capability", ALL_CAPABILITIES, ids=lambda c: c.value)
def test_every_capability_refuses_a_purpose_it_does_not_permit(
    scene: Scene, capability: Capability
) -> None:
    """Purpose escalation, one row per capability (`P05-SPEC-AC-002`)."""
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        scene.principal,
        capability,
        a_forbidden_purpose(capability),
        commands_for(scene)[capability],
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED
    assert scene.world.audit[-1].denial_reason is DenialReason.PURPOSE_NOT_PERMITTED_FOR_CAPABILITY


#: Capabilities whose authority is a held scope.
#:
#: `sources.enroll` is the operation that *grants* scope, so requiring the scope
#: to be held already would make it permanently unusable —
#: `domain.policy.decision._scope_is_authorized` says so, and its authority is
#: the operator-only check instead, which has its own row below.
#:
#: The rest carry no source scope at all: `capabilities.get` describes the
#: interface, and the capture capabilities read and write a product-owned
#: record that `ADR-003` makes a third authority class — it belongs to no
#: configured source and to no enrollment. **This set widens as capture is
#: added; it does not weaken**, because every excluded capability is excluded by
#: a property the domain states, and the guard below re-derives every partition
#: from `evaluate` rather than from this list.
SCOPED_CAPABILITIES = [
    c
    for c in Capability
    if c
    not in {
        Capability.CAPABILITIES_GET,
        Capability.SOURCES_ENROLL,
        Capability.CAPTURE_CREATE,
        Capability.CAPTURE_REVISE,
        Capability.CAPTURE_READ,
        Capability.CAPTURE_LIST,
        Capability.CAPTURE_SEARCH,
        Capability.CAPTURE_ARCHIVE,
        Capability.CAPTURE_RESTORE,
        Capability.KNOWLEDGE_REVEAL,
        Capability.REVIEW_LIST,
        Capability.REVIEW_DECIDE,
        # The three continuity reads name a Principal, not a source. A Situation
        # references objects across planes and owns none of them, so there is no
        # scope for a request to name (WP-11).
        Capability.CONTINUITY_PULSE,
        Capability.CONTINUITY_SITUATIONS,
        Capability.CONTINUITY_PROJECTS,
        Capability.CONTINUITY_PROJECTS_READ,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_PROJECTS_UPDATE,
        Capability.CONTINUITY_PROJECTS_CLOSE,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.CONTINUITY_TASKS_CREATE,
        # The corpus coverage read names a Principal, not a source. The scope it
        # reports is derived from `enrollments.principal_id` in the repository,
        # so a request that named one would be asking a corpus-wide question
        # about a single source (WP-23).
        Capability.KNOWLEDGE_COVERAGE,
        # The managed-document plane names a document, not a source. A managed
        # document is the product's own custody: its rows carry no `source_id`
        # and no `enrollment_id`, exactly as a capture's do not, so there is no
        # scope for a request to name (WP-28).
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_REVISE,
        Capability.DOCUMENTS_READ,
        Capability.DOCUMENTS_LIST,
        Capability.DOCUMENTS_ARCHIVE,
        Capability.DOCUMENTS_RESTORE,
        # The task-read plane names a task, not a source. A task is the
        # product's own work item: its rows carry no `source_id` and no
        # `enrollment_id`, exactly as a capture's do not, so there is no scope
        # for a request to name (WP-TM-03).
        Capability.TASKS_READ,
        Capability.TASKS_LIST,
        Capability.TASKS_SEARCH,
        Capability.TASKS_HISTORY,
        # The task-write plane (WP-TM-04) and the commitment plane (WP-TM-05)
        # name a task or a commitment, not a source, for the identical reason
        # the task-read plane above does not.
        Capability.TASKS_CREATE,
        Capability.TASKS_UPDATE,
        Capability.TASKS_TRANSITION,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_BULK_CONFIRM,
        Capability.TASKS_COMMENTS_LIST,
        Capability.TASKS_COMMENTS_CREATE,
        Capability.COMMITMENTS_READ,
        Capability.COMMITMENTS_LIST,
        Capability.COMMITMENTS_SEARCH,
        Capability.COMMITMENTS_HISTORY,
        Capability.COMMITMENTS_WAITING_ON,
        Capability.COMMITMENTS_CREATE,
        Capability.COMMITMENTS_UPDATE,
        Capability.COMMITMENTS_CLOSE,
        Capability.CONTEXT_PREPARE,
        Capability.CONTEXT_FEEDBACK,
        Capability.GOODNOTES_WORK,
        Capability.GOODNOTES_CONTENT,
        Capability.GOODNOTES_PROPOSE,
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
        Capability.GOODNOTES_NOTEBOOKS_LIST,
        Capability.GOODNOTES_PAGES_LIST,
        Capability.GOODNOTES_RUNS_LIST,
        Capability.GOODNOTES_READ,
        Capability.GOODNOTES_SEARCH,
        Capability.GOODNOTES_CORRECT,
        Capability.GSQS_START,
        Capability.GSQS_STATUS,
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_RECORD_RUN_STATE,
        Capability.REPORTS_READ,
        Capability.REPORTS_LATEST,
        Capability.REPORTS_LIST,
        Capability.REPORTS_SEARCH,
        Capability.REPORTS_RESOLVE_SET,
        Capability.REPORTS_TYPES_CREATE,
        Capability.REPORTS_TYPES_LIST,
        Capability.REPORTS_PUBLISH,
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_HISTORY,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
        # Reports Modernization WP05b: the owner's root and retention policy.
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
        # Reports Modernization WP06: the owner's (and its client's) transfer sessions.
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.REPORTS_TRANSFER_READ_CHUNK,
        # The entity plane is a read plane over the acting Principal's own
        # entities. An entity carries no enrollment a requested scope could be
        # compared against — it is the Principal's own record of a person, not
        # an extraction from a configured source — so there is no scope for a
        # request to name (WP-RI-05).
        Capability.ENTITIES_SEARCH,
        Capability.ENTITIES_GET,
        Capability.ENTITIES_RESOLVE,
        Capability.ENTITIES_CONTEXT,
        Capability.ENTITIES_RELATIONSHIPS,
        Capability.ENTITIES_GRAPH,
        # Product-owned canvas overlay (ADR-003): names a Principal partition,
        # not a source.
        Capability.CANVAS_WORKSPACE_GET,
        Capability.CANVAS_WORKSPACE_PUT,
        Capability.ENTITIES_UNRESOLVED_MENTIONS,
        # The authoring half (`WP-RI-A-02`) makes the same measurement more
        # plainly than a read does: it writes the Principal's own record of a
        # person, and the row it writes carries no `source_id` at all.
        Capability.ENTITIES_IDENTIFIERS_LIST,
        Capability.ENTITIES_ALIASES_LIST,
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_UPDATE,
        Capability.ENTITIES_ARCHIVE,
        Capability.ENTITIES_RESTORE,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_IDENTIFIERS_RETIRE,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ALIASES_RETIRE,
        Capability.ENTITIES_ALIASES_SUPERSEDE,
        # The directed-relationship family names entities, not a source, and
        # writing does not change that (WP-RI-A-03): an assignment and an edge
        # carry no `source_id` and no `enrollment_id`, and the scope one of them
        # *does* name is another Entity in the same partition rather than a
        # grant. All seven sit in `domain.policy.decision._SCOPELESS`.
        Capability.ENTITIES_ASSIGNMENTS_LIST,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_OBSERVATIONS_LIST,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        # `RI-ENT-WP-10`'s five record-family reads. A typed name, an address, a
        # communication method, a participation and an affiliation are the
        # Principal's own record of their own contact: those rows carry no
        # `source_id` and no `enrollment_id` for a scope to be compared
        # against. All five sit in `domain.policy.decision._SCOPELESS`.
        Capability.ENTITIES_PROFILE,
        Capability.ENTITIES_NAMES_LIST,
        Capability.ENTITIES_ADDRESSES_LIST,
        Capability.ENTITIES_COMMUNICATION_LIST,
        Capability.ENTITIES_PARTICIPATIONS_LIST,
        # `RI-ENT-WP-11`'s record-family writes, on the identical argument and
        # unchanged by the fact that they write: recording, superseding or
        # retiring a typed name writes a row that carries no `source_id` and no
        # `enrollment_id` for a scope to be compared against. They sit in
        # `domain.policy.decision._SCOPELESS` beside the reads.
        Capability.ENTITIES_NAMES_ADD,
        Capability.ENTITIES_NAMES_SUPERSEDE,
        Capability.ENTITIES_NAMES_RETIRE,
        Capability.ENTITIES_ADDRESSES_ADD,
        Capability.ENTITIES_ADDRESSES_REVISE,
        Capability.ENTITIES_ADDRESSES_RETIRE,
        Capability.ENTITIES_COMMUNICATION_ADD,
        Capability.ENTITIES_COMMUNICATION_REVISE,
        Capability.ENTITIES_COMMUNICATION_RETIRE,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        Capability.ENTITIES_PARTICIPATIONS_REVISE,
        Capability.ENTITIES_PARTICIPATIONS_END,
        Capability.ENTITIES_AFFILIATIONS_CREATE,
        Capability.ENTITIES_AFFILIATIONS_REVISE,
        Capability.ENTITIES_AFFILIATIONS_END,
        # The Relationship Memory plane names an Entity, not a source. A memory
        # is the product's own knowledge under ADR-003 -- written by the
        # Principal about a person, never read out of a source root -- so its
        # rows carry no `source_id` and no `enrollment_id` for a scope to be
        # compared against, exactly as a capture's and a managed document's do
        # not. All eight sit in `domain.policy.decision._SCOPELESS`.
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        Capability.RELATIONSHIP_MEMORY_HISTORY,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        # Phase B's four (`WP-RI-B-05`, `WP-RI-B-06`). A proposal names the
        # mutation it asks for, a candidate memory names its subject, and a merge
        # names two identities and a preview -- none of them names a source, and
        # none of the rows any of them writes carries a `source_id` or an
        # `enrollment_id` for a scope to be compared against.
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_IDENTITY_HISTORY,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        # PC-CM-IMP-WP04's Constraint Management reads. A Constraint is a Project
        # control in the acting Principal's own partition; its rows carry no
        # `source_id` and no `enrollment_id` for a scope to be compared against.
        # These original handler-backed reads sit in `domain.policy.decision._SCOPELESS`.
        Capability.CONSTRAINTS_READ,
        Capability.CONSTRAINTS_LIST,
        Capability.CONSTRAINTS_SEARCH,
        Capability.CONSTRAINTS_HISTORY,
        Capability.CONSTRAINTS_OVERVIEW,
        Capability.CONSTRAINT_CATEGORIES_LIST,
        # PC-CM-IMP-WP07's original handler-backed mutations join them, and writing changes
        # nothing about the reason: they name a Project or a record in the
        # acting Principal's own partition and never a `src_...` or an
        # `enr_...`. They sit in `domain.policy.decision._SCOPELESS`.
        Capability.CONSTRAINTS_CREATE,
        Capability.CONSTRAINTS_PUBLISH,
        Capability.CONSTRAINTS_UPDATE,
        Capability.CONSTRAINTS_TRANSITION,
        Capability.CONSTRAINTS_CLOSE,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP,
        Capability.CONSTRAINTS_VOID,
        Capability.CONSTRAINTS_REOPEN,
        Capability.CONSTRAINT_CATEGORIES_CREATE,
        Capability.CONSTRAINT_CATEGORIES_UPDATE,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE,
        Capability.CONSTRAINT_CATEGORIES_REORDER,
        Capability.CONSTRAINT_SYNC_STATE,
        Capability.CONSTRAINT_SYNC_DELTA,
        Capability.CONSTRAINT_SYNC_CONFLICTS,
        Capability.CONSTRAINT_SYNC_PREVIEW,
        Capability.CONSTRAINT_SYNC_APPLY,
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE,
        Capability.CONSTRAINT_SYNC_RESOLVE,
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE,
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND,
        Capability.CONSTRAINT_SIGNALS_LIST,
        Capability.CONSTRAINT_SIGNALS_REVIEW,
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
        Capability.PROJECT_CONTROLS_CONFIGURE,
        Capability.PROJECT_CONTROLS_STATUS,
        # WP-MTG-04's six Meeting names: ADR-003 product-owned rows of the acting
        # Principal's own partition, in `domain.policy.decision._SCOPELESS`.
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_READ,
        Capability.MEETINGS_LIST,
        Capability.MEETINGS_SEARCH,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
        # WP2-W3: `meetings.provider.bind`, in `_SCOPELESS` too.
        Capability.MEETINGS_PROVIDER_BIND,
        # WP3b-S4: the review and the reconcile, in `_SCOPELESS` too.
        Capability.MEETINGS_PROVIDER_REVIEW,
        Capability.MEETINGS_PROVIDER_RECONCILE,
        # WP-RE-06: the change feed, also in `_SCOPELESS`.
        Capability.RECORD_EVENTS_LIST,
        # KLP-WP-03: the six Knowledge Assertion names, in `_SCOPELESS`.
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04: the discovery pair, also in `_SCOPELESS`.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # KLP-WP-05: provenance, also in `_SCOPELESS`.
        Capability.RECORD_EVENTS_PROVENANCE,
        # Record lineage S1: the six Issue names, also in `_SCOPELESS`.
        Capability.ISSUES_CREATE,
        Capability.ISSUES_READ,
        Capability.ISSUES_LIST,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        # Record lineage S1: the eight remaining S1 names, also in `_SCOPELESS`.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        Capability.RECORDS_LINEAGE,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.MEETINGS_NOTES_READ_VERSION,
        # Record lineage S2: the eight S2 names, also in `_SCOPELESS`.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.ISSUES_CLOSURE_READINESS,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_HANDOFFS_LIST,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3: the eight S3 names, also in `_SCOPELESS`.
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.RECORDS_ASSOCIATIONS_HISTORY,
        Capability.ISSUES_HISTORY,
        Capability.ISSUES_TIMELINE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage S4: the seven S4 names, also in `_SCOPELESS`.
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
        # CPM Workbench S5b-2: the 6 Schedule reads, also in `_SCOPELESS`.
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
        # Schedule Scenarios S6-3: the 26 plane names, also in `_SCOPELESS`.
        *SCHEDULE_SCENARIO_CAPABILITIES,
        # Files workspace WP5: the 17 `files.*` names, also in `_SCOPELESS`.
        *FILES_WORKSPACE_CAPABILITIES,
        # BWFP WP6: the 6 publication names (scopeless, switch off).
        *FILE_PUBLICATION_CAPABILITIES,
        # Communications intelligence WP4-S5: the 3 reads (scopeless, read switch off).
        *COMMUNICATIONS_READ_CAPABILITIES,
        # P6 XER import S7-4a: the 7 P6 names.
        *SCHEDULE_P6_CAPABILITIES,
        # Project-report reads WP4P-S4: the 5 reads (scopeless, read switch off).
        *PROJECT_REPORTS_READ_CAPABILITIES,
        # Meeting context WP5-S5: the one read (scopeless, communications switch off).
        *MEETING_CONTEXT_CAPABILITIES,
        *STATUS_OVERRIDE_CAPABILITIES,
        # PREPLOOP WP1: the Meeting record (scopeless; the caller's own Meetings).
        Capability.MEETINGS_TRANSCRIPT_ATTACH,
        Capability.MEETINGS_RECORD_READ,
        # WP-LMR-2: semantic search (scopeless; the caller's own index).
        Capability.KNOWLEDGE_SEMANTIC_SEARCH,
        # WP-SUS-2: standup signals (scopeless; the caller's own standups).
        Capability.STANDUP_SIGNALS_PACK,
        Capability.STANDUP_SIGNALS_LIST,
        Capability.STANDUP_SIGNALS_REVIEW,
        # PREPLOOP WP2/WP3: prep runs and the planner (scopeless; the caller's own Meetings).
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        Capability.PREP_RUN_READ,
        # PREPLOOP WP4: prep reviews (scopeless; the caller's own runs and leases).
        Capability.PREP_REVIEWS_DUE,
        Capability.PREP_REVIEW_LEASE,
        Capability.PREP_REVIEW_PACKET_READ,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_DISPUTES,
        Capability.PREP_REVIEW_RULE,
        Capability.PREP_REVIEW_READ,
        # PREPLOOP WP5/WP6: gaps, lessons and trends (scopeless; the caller's own runs).
        Capability.PREP_GAPS_DUE,
        Capability.PREP_GAPS_SEARCH,
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSONS_LIST,
        Capability.PREP_LESSON_VETO,
        Capability.PREP_TRENDS_READ,
        # WP-RMNT-1: notebook transcription (scopeless; the caller's own notebooks).
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES,
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT,
        # WP-ELR-2a: an entity's links (scopeless; the caller's own entity).
        Capability.KNOWLEDGE_ENTITY_LINKS_READ,
        # WP-PDI-3: the eight project-document reads (scopeless; the caller's own
        # project, resolved natively inside the read).
        *PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD,
        # WP-CITE: record citations (scopeless; the caller's own records).
        Capability.RECORDS_CITE,
    }
]


@pytest.mark.parametrize("capability", SCOPED_CAPABILITIES, ids=lambda c: c.value)
def test_every_scoped_capability_refuses_a_scope_the_principal_does_not_hold(
    scene: Scene, capability: Capability
) -> None:
    """Unknown scope, one row per capability (`P05-SPEC-AC-002`).

    The principal here holds no enrollment at all, so every scoped request names
    a scope it does not have — and an unknown source is denied with the same
    answer as one that exists and is not granted, which is what section 10
    requires of a denial.
    """
    stranger = operator()
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        stranger,
        capability,
        a_permitted_purpose(capability),
        commands_for(scene)[capability],
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED
    assert scene.world.audit[-1].denial_reason is DenialReason.SCOPE_NOT_AUTHORIZED


def _decision(capability: Capability, requested: frozenset[str], held: frozenset[str]) -> bool:
    """Ask `evaluate` rather than read its source, so this reflects the rule."""
    from my_pa.domain.policy.decision import PolicyRequest, evaluate

    return evaluate(
        PolicyRequest(
            principal=operator(),
            purpose=a_permitted_purpose(capability),
            capability=capability,
            requested_source_ids=requested,
            authorized_source_ids=held,
        )
    ).allowed


def test_the_capabilities_outside_the_scope_matrix_are_the_domains_own() -> None:
    """Guard the exclusions above, which would otherwise narrow the matrix silently.

    A capability dropped from `SCOPED_CAPABILITIES` for convenience would lose
    its unknown-scope row and nothing would say so. Every excluded capability is
    excluded because the domain treats it specially, and each partition below is
    re-derived from `evaluate` rather than read off the list it is guarding —
    which is what makes this a check on the domain rather than a restatement of
    the exclusion.
    """
    scopeless_capabilities = {
        Capability.CAPABILITIES_GET,
        Capability.CAPTURE_CREATE,
        Capability.CAPTURE_REVISE,
        Capability.CAPTURE_READ,
        Capability.CAPTURE_LIST,
        Capability.CAPTURE_SEARCH,
        Capability.CAPTURE_ARCHIVE,
        Capability.CAPTURE_RESTORE,
        Capability.KNOWLEDGE_REVEAL,
        Capability.REVIEW_LIST,
        Capability.REVIEW_DECIDE,
        Capability.CONTINUITY_PULSE,
        Capability.CONTINUITY_SITUATIONS,
        Capability.CONTINUITY_PROJECTS,
        Capability.CONTINUITY_PROJECTS_READ,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_PROJECTS_UPDATE,
        Capability.CONTINUITY_PROJECTS_CLOSE,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.CONTINUITY_TASKS_CREATE,
        Capability.KNOWLEDGE_COVERAGE,
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_REVISE,
        Capability.DOCUMENTS_READ,
        Capability.DOCUMENTS_LIST,
        Capability.DOCUMENTS_ARCHIVE,
        Capability.DOCUMENTS_RESTORE,
        Capability.TASKS_READ,
        Capability.TASKS_LIST,
        Capability.TASKS_SEARCH,
        Capability.TASKS_HISTORY,
        Capability.TASKS_CREATE,
        Capability.TASKS_UPDATE,
        Capability.TASKS_TRANSITION,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_BULK_CONFIRM,
        Capability.TASKS_COMMENTS_LIST,
        Capability.TASKS_COMMENTS_CREATE,
        Capability.COMMITMENTS_READ,
        Capability.COMMITMENTS_LIST,
        Capability.COMMITMENTS_SEARCH,
        Capability.COMMITMENTS_HISTORY,
        Capability.COMMITMENTS_WAITING_ON,
        Capability.COMMITMENTS_CREATE,
        Capability.COMMITMENTS_UPDATE,
        Capability.COMMITMENTS_CLOSE,
        Capability.CONTEXT_PREPARE,
        Capability.CONTEXT_FEEDBACK,
        Capability.GOODNOTES_WORK,
        Capability.GOODNOTES_CONTENT,
        Capability.GOODNOTES_PROPOSE,
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
        Capability.GOODNOTES_NOTEBOOKS_LIST,
        Capability.GOODNOTES_PAGES_LIST,
        Capability.GOODNOTES_RUNS_LIST,
        Capability.GOODNOTES_READ,
        Capability.GOODNOTES_SEARCH,
        Capability.GOODNOTES_CORRECT,
        Capability.GSQS_START,
        Capability.GSQS_STATUS,
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_RECORD_RUN_STATE,
        Capability.REPORTS_READ,
        Capability.REPORTS_LATEST,
        Capability.REPORTS_LIST,
        Capability.REPORTS_SEARCH,
        Capability.REPORTS_RESOLVE_SET,
        Capability.REPORTS_TYPES_CREATE,
        Capability.REPORTS_TYPES_LIST,
        Capability.REPORTS_PUBLISH,
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_HISTORY,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
        # Reports Modernization WP05b: the owner's root and retention policy.
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
        # Reports Modernization WP06: the owner's (and its client's) transfer sessions.
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.REPORTS_TRANSFER_READ_CHUNK,
        Capability.ENTITIES_SEARCH,
        Capability.ENTITIES_GET,
        Capability.ENTITIES_RESOLVE,
        Capability.ENTITIES_CONTEXT,
        Capability.ENTITIES_RELATIONSHIPS,
        Capability.ENTITIES_GRAPH,
        # Product-owned canvas overlay (ADR-003): names a Principal partition,
        # not a source.
        Capability.CANVAS_WORKSPACE_GET,
        Capability.CANVAS_WORKSPACE_PUT,
        Capability.ENTITIES_UNRESOLVED_MENTIONS,
        # The authoring half (`WP-RI-A-02`) makes the same measurement more
        # plainly than a read does: it writes the Principal's own record of a
        # person, and the row it writes carries no `source_id` at all.
        Capability.ENTITIES_IDENTIFIERS_LIST,
        Capability.ENTITIES_ALIASES_LIST,
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_UPDATE,
        Capability.ENTITIES_ARCHIVE,
        Capability.ENTITIES_RESTORE,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_IDENTIFIERS_RETIRE,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ALIASES_RETIRE,
        Capability.ENTITIES_ALIASES_SUPERSEDE,
        # The directed-relationship family names entities, not a source, and
        # writing does not change that (WP-RI-A-03): an assignment and an edge
        # carry no `source_id` and no `enrollment_id`, and the scope one of them
        # *does* name is another Entity in the same partition rather than a
        # grant. All seven sit in `domain.policy.decision._SCOPELESS`.
        Capability.ENTITIES_ASSIGNMENTS_LIST,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_OBSERVATIONS_LIST,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        # `RI-ENT-WP-10`'s five record-family reads. A typed name, an address, a
        # communication method, a participation and an affiliation are the
        # Principal's own record of their own contact: those rows carry no
        # `source_id` and no `enrollment_id` for a scope to be compared
        # against. All five sit in `domain.policy.decision._SCOPELESS`.
        Capability.ENTITIES_PROFILE,
        Capability.ENTITIES_NAMES_LIST,
        Capability.ENTITIES_ADDRESSES_LIST,
        Capability.ENTITIES_COMMUNICATION_LIST,
        Capability.ENTITIES_PARTICIPATIONS_LIST,
        # `RI-ENT-WP-11`'s record-family writes, on the identical argument and
        # unchanged by the fact that they write: recording, superseding or
        # retiring a typed name writes a row that carries no `source_id` and no
        # `enrollment_id` for a scope to be compared against. They sit in
        # `domain.policy.decision._SCOPELESS` beside the reads.
        Capability.ENTITIES_NAMES_ADD,
        Capability.ENTITIES_NAMES_SUPERSEDE,
        Capability.ENTITIES_NAMES_RETIRE,
        Capability.ENTITIES_ADDRESSES_ADD,
        Capability.ENTITIES_ADDRESSES_REVISE,
        Capability.ENTITIES_ADDRESSES_RETIRE,
        Capability.ENTITIES_COMMUNICATION_ADD,
        Capability.ENTITIES_COMMUNICATION_REVISE,
        Capability.ENTITIES_COMMUNICATION_RETIRE,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        Capability.ENTITIES_PARTICIPATIONS_REVISE,
        Capability.ENTITIES_PARTICIPATIONS_END,
        Capability.ENTITIES_AFFILIATIONS_CREATE,
        Capability.ENTITIES_AFFILIATIONS_REVISE,
        Capability.ENTITIES_AFFILIATIONS_END,
        # The Relationship Memory plane names an Entity, not a source. A memory
        # is the product's own knowledge under ADR-003 -- written by the
        # Principal about a person, never read out of a source root -- so its
        # rows carry no `source_id` and no `enrollment_id` for a scope to be
        # compared against, exactly as a capture's and a managed document's do
        # not. All eight sit in `domain.policy.decision._SCOPELESS`.
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        Capability.RELATIONSHIP_MEMORY_HISTORY,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        # Phase B's four (`WP-RI-B-05`, `WP-RI-B-06`). A proposal names the
        # mutation it asks for, a candidate memory names its subject, and a merge
        # names two identities and a preview -- none of them names a source, and
        # none of the rows any of them writes carries a `source_id` or an
        # `enrollment_id` for a scope to be compared against.
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_IDENTITY_HISTORY,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        # PC-CM-IMP-WP04's Constraint Management reads. A Constraint is a Project
        # control in the acting Principal's own partition; its rows carry no
        # `source_id` and no `enrollment_id` for a scope to be compared against.
        # These original handler-backed reads sit in `domain.policy.decision._SCOPELESS`.
        Capability.CONSTRAINTS_READ,
        Capability.CONSTRAINTS_LIST,
        Capability.CONSTRAINTS_SEARCH,
        Capability.CONSTRAINTS_HISTORY,
        Capability.CONSTRAINTS_OVERVIEW,
        Capability.CONSTRAINT_CATEGORIES_LIST,
        # PC-CM-IMP-WP07's original handler-backed mutations join them, and writing changes
        # nothing about the reason: they name a Project or a record in the
        # acting Principal's own partition and never a `src_...` or an
        # `enr_...`. They sit in `domain.policy.decision._SCOPELESS`.
        Capability.CONSTRAINTS_CREATE,
        Capability.CONSTRAINTS_PUBLISH,
        Capability.CONSTRAINTS_UPDATE,
        Capability.CONSTRAINTS_TRANSITION,
        Capability.CONSTRAINTS_CLOSE,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP,
        Capability.CONSTRAINTS_VOID,
        Capability.CONSTRAINTS_REOPEN,
        Capability.CONSTRAINT_CATEGORIES_CREATE,
        Capability.CONSTRAINT_CATEGORIES_UPDATE,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE,
        Capability.CONSTRAINT_CATEGORIES_REORDER,
        Capability.CONSTRAINT_SYNC_STATE,
        Capability.CONSTRAINT_SYNC_DELTA,
        Capability.CONSTRAINT_SYNC_CONFLICTS,
        Capability.CONSTRAINT_SYNC_PREVIEW,
        Capability.CONSTRAINT_SYNC_APPLY,
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE,
        Capability.CONSTRAINT_SYNC_RESOLVE,
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE,
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND,
        Capability.CONSTRAINT_SIGNALS_LIST,
        Capability.CONSTRAINT_SIGNALS_REVIEW,
        # Run 01's six-entry future set names Project controls in the Principal's own
        # partition. Application handlers supplied later enforce Project
        # ownership; source scope is neither required nor accepted here.
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
        Capability.PROJECT_CONTROLS_CONFIGURE,
        Capability.PROJECT_CONTROLS_STATUS,
        # WP-MTG-04: the six Meeting names carry no source scope either.
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_READ,
        Capability.MEETINGS_LIST,
        Capability.MEETINGS_SEARCH,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
        # WP2-W3: `meetings.provider.bind`, in `_SCOPELESS` too.
        Capability.MEETINGS_PROVIDER_BIND,
        # WP3b-S4: the review and the reconcile, in `_SCOPELESS` too.
        Capability.MEETINGS_PROVIDER_REVIEW,
        Capability.MEETINGS_PROVIDER_RECONCILE,
        # WP-RE-06: the change feed carries no source scope either.
        Capability.RECORD_EVENTS_LIST,
        # KLP-WP-03: the six Knowledge Assertion names, in `_SCOPELESS`.
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04: the discovery pair, also in `_SCOPELESS`.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # KLP-WP-05: provenance, also in `_SCOPELESS`.
        Capability.RECORD_EVENTS_PROVENANCE,
        # Record lineage S1: the six Issue names, also in `_SCOPELESS`.
        Capability.ISSUES_CREATE,
        Capability.ISSUES_READ,
        Capability.ISSUES_LIST,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        # Record lineage S1: the eight remaining S1 names, also in `_SCOPELESS`.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        Capability.RECORDS_LINEAGE,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.MEETINGS_NOTES_READ_VERSION,
        # Record lineage S2: the eight S2 names, also in `_SCOPELESS`.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.ISSUES_CLOSURE_READINESS,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_HANDOFFS_LIST,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3: the eight S3 names, also in `_SCOPELESS`.
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.RECORDS_ASSOCIATIONS_HISTORY,
        Capability.ISSUES_HISTORY,
        Capability.ISSUES_TIMELINE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage S4: the seven S4 names, also in `_SCOPELESS`.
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
        # CPM Workbench S5b-2: the 6 Schedule reads, also in `_SCOPELESS`.
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
        # Schedule Scenarios S6-3: the 26 plane names, also in `_SCOPELESS`.
        *SCHEDULE_SCENARIO_CAPABILITIES,
        # Files workspace WP5: the 17 `files.*` names, also in `_SCOPELESS`.
        *FILES_WORKSPACE_CAPABILITIES,
        # BWFP WP6: the 6 publication names (scopeless, switch off).
        *FILE_PUBLICATION_CAPABILITIES,
        # Communications intelligence WP4-S5: the 3 reads (scopeless, read switch off).
        *COMMUNICATIONS_READ_CAPABILITIES,
        # P6 XER import S7-4a: the 7 P6 names.
        *SCHEDULE_P6_CAPABILITIES,
        # Project-report reads WP4P-S4: the 5 reads (scopeless, read switch off).
        *PROJECT_REPORTS_READ_CAPABILITIES,
        # Meeting context WP5-S5: the one read (scopeless, communications switch off).
        *MEETING_CONTEXT_CAPABILITIES,
        *STATUS_OVERRIDE_CAPABILITIES,
        # PREPLOOP WP1: the Meeting record (scopeless; the caller's own Meetings).
        Capability.MEETINGS_TRANSCRIPT_ATTACH,
        Capability.MEETINGS_RECORD_READ,
        # WP-LMR-2: semantic search (scopeless; the caller's own index).
        Capability.KNOWLEDGE_SEMANTIC_SEARCH,
        # WP-SUS-2: standup signals (scopeless; the caller's own standups).
        Capability.STANDUP_SIGNALS_PACK,
        Capability.STANDUP_SIGNALS_LIST,
        Capability.STANDUP_SIGNALS_REVIEW,
        # PREPLOOP WP2/WP3: prep runs and the planner (scopeless; the caller's own Meetings).
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        Capability.PREP_RUN_READ,
        # PREPLOOP WP4: prep reviews (scopeless; the caller's own runs and leases).
        Capability.PREP_REVIEWS_DUE,
        Capability.PREP_REVIEW_LEASE,
        Capability.PREP_REVIEW_PACKET_READ,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_DISPUTES,
        Capability.PREP_REVIEW_RULE,
        Capability.PREP_REVIEW_READ,
        # PREPLOOP WP5/WP6: gaps, lessons and trends (scopeless; the caller's own runs).
        Capability.PREP_GAPS_DUE,
        Capability.PREP_GAPS_SEARCH,
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSONS_LIST,
        Capability.PREP_LESSON_VETO,
        Capability.PREP_TRENDS_READ,
        # WP-RMNT-1: notebook transcription (scopeless; the caller's own notebooks).
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES,
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT,
        # WP-ELR-2a: an entity's links (scopeless; the caller's own entity).
        Capability.KNOWLEDGE_ENTITY_LINKS_READ,
        # WP-PDI-3: the eight project-document reads (scopeless; the caller's own
        # project, resolved natively inside the read).
        *PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD,
        # WP-CITE: record citations (scopeless; the caller's own records).
        Capability.RECORDS_CITE,
    }
    excluded = set(Capability) - set(SCOPED_CAPABILITIES)
    assert excluded == {Capability.SOURCES_ENROLL, *scopeless_capabilities}

    unheld = frozenset({issue_identifier(IdKind.SOURCE)})
    granting = {c for c in Capability if _decision(c, unheld, frozenset())}
    assert granting == {Capability.SOURCES_ENROLL}, (
        "exactly one capability may name a scope it does not hold: the one that grants scope"
    )

    scopeless = {c for c in Capability if _decision(c, frozenset(), frozenset())}
    assert scopeless == scopeless_capabilities, (
        "the capabilities carrying no source scope are the interface description, "
        "the capture plane, the evidence traversal over it, and the continuity "
        "plane, none of which belongs to a source"
    )


@pytest.mark.parametrize(
    "capability", HANDLER_UNWIRED_CAPABILITIES, ids=lambda capability: capability.value
)
def test_run01_project_controls_names_carry_no_source_scope(capability: Capability) -> None:
    held_source = issue_identifier(IdKind.SOURCE)
    assert _decision(capability, frozenset(), frozenset())
    assert not _decision(capability, frozenset({held_source}), frozenset({held_source}))


def test_the_operator_only_capability_is_refused_to_a_gateway_principal(
    scene: Scene,
) -> None:
    gateway = Principal(
        principal_id=scene.principal.principal_id,
        kind=PrincipalKind.GATEWAY,
        authenticated=True,
    )
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        gateway,
        Capability.SOURCES_ENROLL,
        Purpose.BOUNDED_ENROLLMENT,
        commands_for(scene)[Capability.SOURCES_ENROLL],
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED
    assert scene.world.audit[-1].denial_reason is DenialReason.OPERATOR_REQUIRED


def test_a_denial_is_audited_and_its_transaction_commits(scene: Scene) -> None:
    """The record of a refusal must survive the refusal.

    A denial that raised out of the transaction would roll its own audit event
    back, which is exactly the case `AGENTS.md` section 5 asks to be recorded.
    """
    service = build_service(scene.world, scene.providers)
    invoke(
        service,
        scene.principal,
        Capability.KNOWLEDGE_SEARCH,
        Purpose.SOURCE_INSPECTION,
        commands_for(scene)[Capability.KNOWLEDGE_SEARCH],
    )
    assert scene.world.commits == 1
    assert scene.world.rollbacks == 0
    assert len(scene.world.audit) == 1
    assert scene.world.audit[0].outcome is AuditOutcome.DENIED


def test_an_allowed_request_is_audited_as_allowed(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    invoke(
        service,
        scene.principal,
        Capability.SOURCES_LIST,
        Purpose.SOURCE_INSPECTION,
        commands_for(scene)[Capability.SOURCES_LIST],
    )
    assert scene.world.audit[0].outcome is AuditOutcome.ALLOWED
    assert scene.world.audit[0].denial_reason is None
    assert scene.world.audit[0].capability is Capability.SOURCES_LIST


def test_a_failing_handler_rolls_its_transaction_back(scene: Scene) -> None:
    """A partial enrollment must not commit because its queueing failed."""
    from my_pa.contracts.ports import RepositoryFailureError

    scene.world.failures["enqueue"] = RepositoryFailureError("the queue is broken")
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        scene.principal,
        Capability.SOURCES_ENROLL,
        Purpose.BOUNDED_ENROLLMENT,
        commands_for(scene)[Capability.SOURCES_ENROLL],
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INTERNAL_ERROR
    assert scene.world.rollbacks == 1
    assert scene.world.commits == 0


def test_a_denial_carries_no_reason_into_the_public_error(scene: Scene) -> None:
    """The reason belongs in the audit trail, not in the answer.

    A caller told `scope_not_authorized` rather than `operator_required` could
    subtract one from the other to learn whether a source exists.
    """
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        operator(),
        Capability.SOURCES_LIST,
        Purpose.SOURCE_INSPECTION,
        commands_for(scene)[Capability.SOURCES_LIST],
    )
    assert envelope.error is not None
    rendered = envelope.error.model_dump_json()
    for reason in DenialReason:
        assert reason.value not in rendered


# ---- traversal denial ------------------------------------------------------


def test_a_traversal_attempt_is_denied_with_the_typed_error(world: World, tmp_path: Path) -> None:
    """A contained object replaced by a symlink out of the root is refused.

    The identifier was issued while the object was inside the root, which is the
    only way an escaping object can have one at all — the provider omits an
    unresolvable entry from a listing rather than naming it. Containment is then
    re-proved immediately before the read, and this is what that catches.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(b"# Secret\n\nOUTSIDE-THE-ROOT\n")
    root = tmp_path / "root"
    root.mkdir()
    decoy = root / "doc.md"
    decoy.write_bytes(b"# Doc\n\ninside\n")

    principal = operator()
    source = world.add_source()
    provider = build_provider(root, source.source_id)
    entry = next(iter(provider.list_children()))
    enrollment = world.add_enrollment(
        source_id=source.source_id,
        principal_id=principal.principal_id,
        object_ids=(entry.source_object_id,),
    )
    assert enrollment.enrollment_id

    decoy.unlink()
    decoy.symlink_to(outside / "secret.md")

    world.providers = FakeProviders({source.source_id: provider})
    service = ApplicationService(
        unit_of_work=lambda: FakeUnitOfWork(world),
        limits=DEFAULT_LIMITS,
        clock=lambda: WHEN,
    )
    envelope = service.invoke(
        metadata_for(Capability.SOURCES_FETCH, Purpose.CONTENT_EXTRACTION, principal),
        FetchSource(source_id=source.source_id, source_object_id=entry.source_object_id),
        principal=principal,
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED
    assert "OUTSIDE-THE-ROOT" not in envelope.to_canonical_json()


def test_an_identifier_the_provider_never_issued_is_denied(scene: Scene) -> None:
    """Denied, not `not_found`: the two must not be separable by a caller."""
    service = build_service(scene.world, scene.providers)
    envelope = invoke(
        service,
        scene.principal,
        Capability.SOURCES_METADATA,
        Purpose.SOURCE_INSPECTION,
        GetSourceMetadata(
            source_id=scene.source.source_id,
            source_object_id=issue_identifier(IdKind.SOURCE_OBJECT),
        ),
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.DENIED


# ---- source mutation -------------------------------------------------------


#: Names a mutating source operation could plausibly take. The list is what makes
#: the surface test a check rather than a description.
MUTATING_NAMES = (
    "write",
    "create",
    "update",
    "delete",
    "remove",
    "rename",
    "move",
    "copy",
    "upload",
    "put",
    "save",
    "truncate",
    "chmod",
    "set_",
)


def test_the_source_provider_port_exposes_no_mutating_method() -> None:
    """`INV-PKL-001` holds by omission, and this is the omission."""
    surface = [name for name in dir(SourceProvider) if not name.startswith("_")]
    assert sorted(surface) == ["fetch", "list_children", "metadata", "source_id"]
    for name in surface:
        assert not any(name.startswith(prefix) for prefix in MUTATING_NAMES)


def test_no_capability_calls_anything_but_the_read_only_provider_methods(
    scene: Scene,
) -> None:
    """Every capability, run once, against a provider that records what it did.

    **The capture commands are re-pointed at a staged capture, and the answers
    are asserted, and neither is decoration.** `commands_for` mints capture
    identifiers that name nothing, which is correct for the denial matrix above —
    every test there refuses before a handler runs, so what the identifier names
    is irrelevant. It is not correct here, where the purpose is permitted and the
    handler is meant to run: `capture.revise` and `capture.read` answered
    `not_found` and this test still passed. Measured: with all four `capture.*`
    handlers raising on every call, this test passed unchanged.

    That is the same defect the independent reviewer measured in
    `tests/security/test_mcp_and_cli_negative_evidence.py`, at a second site
    nobody had named — "only read-only methods were called" is satisfied for free
    by a capability that never reached a method at all. The zero needs the
    non-zero beside it, and for `capture.*` the non-zero is a successful answer.

    Success is asserted for the capture family only. `knowledge.read` here names
    a *minted* knowledge identifier and answers `not_found` by construction, and
    the source capabilities have `assert scene.provider.calls` as their control —
    reads demonstrably happened. Only `capture.*` claims a zero with no such
    control, which is why only `capture.*` needs the answer checked.
    """
    service = build_service(scene.world, scene.providers)
    scene.world.searches[scene.enrollment.enrollment_id] = staged_search(scene)
    staged = staged_capture(scene)
    commands = commands_for(scene) | {
        Capability.CAPTURE_REVISE: ReviseCapture(
            capture_id=staged.capture_id,
            text="a synthetic note, revised",
            idempotency_key="read-only-probe-capture-0001",
        ),
        Capability.CAPTURE_READ: ReadCapture(capture_id=staged.capture_id),
        Capability.CAPTURE_RESTORE: RestoreCapture(
            capture_id=staged.capture_id,
            expected_lifecycle_revision=0,
            idempotency_key="read-only-probe-capture-restore",
            reason="Synthetic lifecycle withdrawal",
        ),
        Capability.CAPTURE_ARCHIVE: ArchiveCapture(
            capture_id=staged.capture_id,
            expected_lifecycle_revision=0,
            idempotency_key="read-only-probe-capture-archive",
            reason="Synthetic lifecycle withdrawal",
        ),
    }
    for capability, command in commands.items():
        answer = invoke(
            service,
            scene.principal,
            capability,
            a_permitted_purpose(capability),
            command,
        )
        if capability in CAPTURE_CAPABILITIES:
            assert answer.error is None, f"{capability.value} failed: {answer.error}"
            assert answer.result is not None, f"{capability.value} answered nothing"
    assert set(scene.provider.calls) <= {"list_children", "metadata", "fetch"}
    assert scene.provider.calls, "no capability touched the provider at all"


def test_a_capability_payload_mismatch_is_refused_and_audited(scene: Scene) -> None:
    """The third refusal, and the one that used to leave no trace at all.

    A request whose metadata declares one capability while its payload performs
    another would be authorized against the declaration, so refusing it is a
    security-relevant act and `AGENTS.md` section 5 requires a proportionate
    audit event. It was refused before the transaction opened, and a reviewer
    measured the result: zero events, zero commits.

    Recorded as `failed` rather than `denied` because no policy decision was
    reached — there is nothing to name a `DenialReason` from — and against the
    *declared* capability, because that is what authority would have been
    evaluated against.
    """
    service = build_service(scene.world, scene.providers)
    envelope = service.invoke(
        metadata_for(Capability.KNOWLEDGE_READ, Purpose.KNOWLEDGE_READ, scene.principal),
        commands_for(scene)[Capability.SOURCES_LIST],
        principal=scene.principal,
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INVALID_REQUEST

    assert len(scene.world.audit) == 1, "the refusal left no audit event"
    event = scene.world.audit[0]
    assert event.outcome is AuditOutcome.FAILED
    assert event.capability is Capability.KNOWLEDGE_READ
    assert event.denial_reason is None
    assert event.correlation_id == envelope.correlation_id
    assert scene.world.commits == 1, "the audit event was not committed"
    assert scene.world.rollbacks == 0


def test_a_mismatched_request_reaches_no_handler(scene: Scene) -> None:
    """Auditing the refusal must not have turned it into an execution.

    The refusal itself is asserted beside the zero. Without it the request could
    have been refused for any reason at all, or answered, and the empty call log
    would read the same — the shape the class sweep of this correction cycle
    found at four other sites.
    """
    service = build_service(scene.world, scene.providers)
    envelope = service.invoke(
        metadata_for(Capability.SOURCES_METADATA, Purpose.SOURCE_INSPECTION, scene.principal),
        commands_for(scene)[Capability.SOURCES_LIST],
        principal=scene.principal,
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INVALID_REQUEST
    assert scene.provider.calls == [], "a mismatched request touched the provider"


# ---- the Constraint read plane's grants (PC-CM-IMP-WP04) --------------------


CONSTRAINT_READS: Final[tuple[Capability, ...]] = (
    Capability.CONSTRAINTS_READ,
    Capability.CONSTRAINTS_LIST,
    Capability.CONSTRAINTS_SEARCH,
    Capability.CONSTRAINTS_HISTORY,
    Capability.CONSTRAINTS_OVERVIEW,
    Capability.CONSTRAINT_CATEGORIES_LIST,
    Capability.CONSTRAINTS_PORTFOLIO_LIST,
    Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
    Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
    Capability.PROJECT_CONTROLS_STATUS,
    Capability.CONSTRAINT_EXTERNAL_REFS_LIST,
    Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE,
    Capability.CONSTRAINT_SIGNALS_LIST,
)

CONSTRAINT_AUTHORING: Final[tuple[Capability, ...]] = (
    Capability.CONSTRAINTS_CREATE,
    Capability.CONSTRAINTS_PUBLISH,
    Capability.CONSTRAINTS_UPDATE,
    Capability.CONSTRAINTS_TRANSITION,
    Capability.CONSTRAINTS_CLOSE,
    Capability.CONSTRAINTS_CLOSE_FOLLOW_UP,
    Capability.CONSTRAINTS_VOID,
    Capability.CONSTRAINTS_REOPEN,
    Capability.CONSTRAINT_CATEGORIES_CREATE,
    Capability.CONSTRAINT_CATEGORIES_UPDATE,
    Capability.CONSTRAINT_CATEGORIES_DEACTIVATE,
    Capability.CONSTRAINT_CATEGORIES_REORDER,
    Capability.CONSTRAINTS_CREATE_PUBLISHED,
    Capability.PROJECT_CONTROLS_CONFIGURE,
    Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
    Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND,
    Capability.CONSTRAINT_SIGNALS_REVIEW,
)


@pytest.mark.parametrize("capability", CONSTRAINT_READS, ids=lambda c: c.value)
def test_every_constraint_read_is_granted_under_the_constraint_read_purpose(
    capability: Capability,
) -> None:
    """The positive half, and it is not covered by the sweep above.

    `test_every_capability_refuses_a_purpose_it_does_not_permit` passes
    *trivially* for a capability nobody mapped: `permitted_purposes` answers with
    the empty set, so every purpose is refused and the parametrisation is green
    while the grant does not exist. Stating the grant is the only thing that
    tells a missing mapping from a deliberate deny-all.
    """
    assert permitted_purposes(capability) == frozenset({Purpose.CONSTRAINT_READ})


def test_the_constraint_read_purpose_grants_the_reads_and_nothing_else() -> None:
    """One purpose, the Constraint reads, and nothing further.

    Read from the other end, because the per-capability assertions above cannot
    see a purpose that quietly acquired a *further* capability. A grant issued to
    read a Project's controls must reach exactly these ten.
    """
    reached = {
        capability
        for capability in Capability
        if Purpose.CONSTRAINT_READ in permitted_purposes(capability)
    }
    assert reached == set(CONSTRAINT_READS)


def test_the_constraint_authoring_purpose_grants_the_writes_and_nothing_else() -> None:
    reached = {
        capability
        for capability in Capability
        if Purpose.CONSTRAINT_AUTHORING in permitted_purposes(capability)
    }
    assert reached == set(CONSTRAINT_AUTHORING)


def test_no_constraint_read_is_granted_an_authoring_or_synchronisation_purpose() -> None:
    """The separation the plane requires, proved by absence rather than by a name.

    `constraint_authoring` exists with fourteen authoring names, and the seven
    synchronisation capabilities use the bounded `constraint_sync_read` and
    `constraint_sync_authoring` pair. What is asserted here is unchanged in
    substance: the Constraint purposes are exactly those four, and none of the
    ten reads is reachable through any purpose whose name says authoring or
    synchronisation. The second half is what stops a read being quietly folded
    under an authoring grant -- including, now, under the plane's own.
    """
    assert {purpose for purpose in Purpose if purpose.value.startswith("constraint_")} == {
        Purpose.CONSTRAINT_READ,
        Purpose.CONSTRAINT_AUTHORING,
        Purpose.CONSTRAINT_SYNC_READ,
        Purpose.CONSTRAINT_SYNC_AUTHORING,
    }
    for capability in CONSTRAINT_READS:
        granted = permitted_purposes(capability)
        assert not [
            purpose
            for purpose in granted
            if "authoring" in purpose.value or "sync" in purpose.value
        ]


def test_no_constraint_read_is_a_write_a_destructive_act_or_operator_only() -> None:
    """The three deliberate non-edits, asserted rather than assumed.

    A capability's absence from `_WRITE_CAPABILITIES` is what gives the generated
    MCP tool `read_only_hint`, and an absence is exactly the kind of decision that
    is indistinguishable from an omission unless something says so.
    """
    for capability in CONSTRAINT_READS:
        assert not is_write_capability(capability)
        assert not is_destructive_capability(capability)
        assert not is_operator_only(capability)

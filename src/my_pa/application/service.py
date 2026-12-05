"""Every capability, behind one authorization and one transaction.

`ApplicationService` has exactly one public method. That is the whole design.
A use case cannot be reached without going through `invoke`, `invoke` cannot
reach a use case without going through `authorize`, and there is no second door
— no per-capability entry point, no "internal" variant that skips the check, and
no handler a caller holds a reference to. Bypassing the authorization path is
therefore not something a use case is trusted not to do; it is something the
shape of this class does not offer.

**The transaction is opened once, around the decision and the work.** Leaving
`invoke`'s `with` block normally commits, which matters most on the paths that
look least like they need a transaction: a refusal returns out of the block
normally, so the audit event recording it commits, where raising from inside
would have rolled the record of the refusal back along with everything else.

**Which outcomes leave a durable trace.** An incomplete disclosure of an audit
gap is itself a gap, and this list has been wrong twice — once by omitting the
capability mismatch, and once by omitting case 5 while claiming to be complete.
So it is derived rather than surveyed, and the derivation itself changed when
WP-4B1 gave the audit its own transaction (`D-34`).

`AuditSink.record` has exactly two call sites in this layer,
`authorization.authorize` and the mismatch branch of `_run`. Both are still
reached from inside the transaction `_run` opens, and neither is written by it:
the durable sink commits the event on its own connection before returning, so
whether an audit survives no longer depends on how the work transaction ended.
Every outcome is therefore some combination of two facts — was `record`
reached, and did `record` itself succeed — and the list below is closed because
those two facts have no third value, not because seven cases is where the
searching stopped.

1. *Policy denied the request.* Recorded and durable. The reason is in the record
   and never in the answer.
2. *The declared capability and the payload's capability disagree.* A
   security-relevant refusal — it is the guard against a request authorized as
   one capability and executed as another — so it is recorded as `failed` and
   durable. `failed` rather than `denied` because no policy decision was reached:
   there is nothing to name a `DenialReason` from, and inventing one would
   misreport why the request stopped.
3. *Allowed, and the handler succeeded.* Recorded as allowed and durable; the
   work commits after it.
4. *Allowed, and the handler then failed.* Recorded as allowed and **still
   durable**, because the event was committed before the handler ran and the
   rollback that discards the half-written work cannot reach it. This is the
   asymmetry WP-4B1 closed. What the record claims is that the request was
   authorized, which is true whether or not the work landed; it does not claim
   the work committed, and no second event is written to say that it did not —
   the job plane and `sources.status` are where that is recorded.
5. *A failure before any decision was reached.* A port failure in `authorize`'s
   own reads — `for_principal`, or the operation and object lookups that resolve
   a status request's scope — raises before `record` is called, and the unit of
   work may also fail to open at all. Nothing is recorded, and nothing is
   missing: no decision existed to record.
6. *The audit itself could not be persisted.* Nothing is recorded, and the
   request **fails closed**: `record` raises, the exception leaves the `with`
   block so the work rolls back, and `invoke` answers with an error. This is the
   case that separates the new design from the old one — a decision was reached
   and its record was lost, and the only correct response is to refuse the
   request rather than to complete it unrecorded
   (`module-boundaries.md` section 5.6). It is `_run`'s only path where a request
   that policy allowed still fails without the handler being at fault.
7. *A command that could not be constructed at all.* Not recorded, and cannot be:
   a malformed command is refused by its own `__post_init__` before `invoke` is
   called, so this layer never sees the attempt. Whatever calls it is the only
   thing that could record one.

**No code in this class changed to achieve that**, and the reason is worth
stating rather than leaving as an absence. Durability is a property of the sink's
transaction, which this layer is deliberately unable to see; fail-closed is a
property of not catching what `record` raises, which this layer already did. What
changed is which implementation a composition root supplies, and the enumeration
above, which was describing the old one.

**Provider reads happen inside that transaction.** `module-boundaries.md`
section 10 says long source fetches are not held inside database transactions,
and the reading here is bounded by `max_fetch_bytes` against a local filesystem
adapter — the rule's target is the worker's extraction path, which this package
does not own. What is gained is that the coverage a disclosure states and the
bytes the same response returns come from one consistent read. Should a provider
ever be remote, this is the sentence that has to change first.

`_enumerate` is a *new caller* of that decision and not a reopening of it, and it
is said here rather than left to be discovered in review. It reads no bytes —
`iterdir` and `stat`, bounded by the enrollment's own `max_items` — so it is
strictly cheaper than `sources.fetch`, which already runs inside the transaction
under the same decision. It has to be inside: the identifiers it records are
issued by a provider bound to this connection, so an enrollment that rolls back
must issue none, and the enumerated set has to commit with the acceptance it
measures or the two can disagree.

**Nothing here decides what is authorized.** The handlers receive an
`Authorization`, not a `Principal`; there is no `is_operator` to consult, no
scope to widen, and the enrollments were loaded once by the shared path. What a
handler decides is what a *result* is, which is a different question.

**Every limit enforced here is the limit published by `capabilities.get`.**
`_effective_limits` builds one `EffectiveLimits` from validated configuration
and the domain's own ceilings, and that single object is what the manifest
publishes and what every clamp below reads. There is no second copy to drift
(`D-24`).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from itertools import islice
from types import MappingProxyType
from typing import Any, Final, NoReturn, assert_never, cast
from zoneinfo import ZoneInfo

from my_pa.application import goodnotes_browse
from my_pa.application.authorization import Authorization, authorize
from my_pa.application.capabilities import build_capability_manifest, build_readiness_report
from my_pa.application.capture_lifecycle import transition_capture
from my_pa.application.commands import (
    DEFAULT_ISSUE_PAGE_SIZE,
    MAX_ISSUE_PAGE_SIZE,
    MAX_KNOWLEDGE_PAGE_SIZE,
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
    ApproveScheduleBaseline,
    ArchiveCapture,
    ArchiveEntity,
    ArchiveGeneralReport,
    ArchiveManagedDocument,
    ArchiveManagedDocumentCommand,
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
    ClearCommunicationStatusOverride,
    CloseCommitment,
    CloseConstraint,
    CloseConstraintWithFollowUp,
    CloseIssue,
    CloseProject,
    Command,
    CommitIntelligenceArtifact,
    CommunicationsCoverage,
    CompareProjectReports,
    CompareScheduleBaseline,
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
    CreateManagedDocumentCommand,
    CreateMeeting,
    CreateProject,
    CreatePublishedConstraint,
    CreateRelationshipMemory,
    CreateReportType,
    CreateScheduleCpmRun,
    CreateScheduleScenario,
    CreateScheduleScenarioVersion,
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
    ImportScheduleP6Publication,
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
    ListManagedDocumentsCommand,
    ListMeetingNoteVersions,
    ListMeetings,
    ListPortfolioConstraints,
    ListProjects,
    ListRecordEvents,
    ListRelationshipMemories,
    ListReportTypes,
    ListReviewCases,
    ListScheduleActivities,
    ListScheduleBaselines,
    ListScheduleChanges,
    ListScheduleCpmRunActivities,
    ListScheduleP6Activities,
    ListScheduleP6AvailableFields,
    ListScheduleP6Calendars,
    ListScheduleP6FieldValues,
    ListScheduleP6Relationships,
    ListSchedulePublications,
    ListScheduleScenarioActivities,
    ListScheduleScenarioChanges,
    ListScheduleScenarioOutputs,
    ListScheduleScenarioRelationships,
    ListScheduleScenarios,
    ListScheduleSeries,
    ListScheduleSeriesMatchDecisions,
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
    ProjectReportRecordHistory,
    ProjectReportsCatalog,
    ProjectReportsCoverage,
    ProposeRelationshipMemory,
    ProposeScheduleBaseline,
    PublishConstraint,
    PublishGeneralReport,
    PullGoodNotesWork,
    PutCanvasWorkspace,
    QueryProjectReports,
    ReadCapture,
    ReadCommitment,
    ReadCommitmentV2,
    ReadCommunications,
    ReadConstraint,
    ReadConstraintHistory,
    ReadConstraintOverview,
    ReadConstraintSyncDelta,
    ReadConstraintSyncState,
    ReadGoodNotes,
    ReadGoverningScheduleBaseline,
    ReadIntelligenceArtifact,
    ReadIssue,
    ReadIssueClosureReadiness,
    ReadIssueHistory,
    ReadIssueTimeline,
    ReadKnowledge,
    ReadKnowledgeAssertion,
    ReadManagedDocument,
    ReadManagedDocumentCommand,
    ReadMeeting,
    ReadMeetingContext,
    ReadMeetingNoteVersion,
    ReadMeetingRecords,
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
    ReadScheduleBaseline,
    ReadScheduleCpmRun,
    ReadSchedulePublication,
    ReadScheduleScenario,
    ReadScheduleScenarioOutput,
    ReadScheduleScenarioVersion,
    ReadScheduleSeriesCurrent,
    ReadTask,
    ReconcileMeetingProviders,
    RecordContextFeedback,
    RecordIntelligenceRunState,
    RecordIssueHandoff,
    RecordScheduleScenarioOutput,
    RecordTask,
    ReinstateRecordAssociation,
    RejectScheduleBaseline,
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
    RestoreManagedDocumentCommand,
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
    ReviseManagedDocumentCommand,
    ReviseRelationshipMemory,
    RevokeScheduleBaseline,
    SearchCaptures,
    SearchCommitments,
    SearchCommitmentsV2,
    SearchCommunications,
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
    SetCommunicationStatusOverride,
    SetGoverningScheduleBaseline,
    SetReportRetention,
    SetScheduleP6CapturedFields,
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
    WithdrawScheduleBaseline,
    catalog_refusal,
    custody_refusal,
    hold_request,
    lifecycle_request,
    publication_request,
    report_refusal,
    report_revision_refusal,
    retention_set_request,
    transfer_declaration,
    update_request,
)
from my_pa.application.commitments import CommitmentManagementService, CommitmentMutationReceipt
from my_pa.application.commitments_v2 import (
    page_follow_ups,
    read_commitment_page,
    require_owned_projects,
)
from my_pa.application.communications_search import (
    CommunicationsReads,
    coverage_payload,
    override_status_payload,
    read_payload,
    search_payload,
)
from my_pa.application.communications_status_overrides import apply_override, lock_timed_out
from my_pa.application.constraint_management import (
    ConstraintCategoryMutationResult,
    ConstraintCategoryNotFoundError,
    ConstraintCategoryVersionConflictError,
    ConstraintIdempotencyConflictError,
    ConstraintManagementService,
    ConstraintMutationResult,
    ConstraintNotFoundError,
    ConstraintOperationError,
    ConstraintPartyError,
    ConstraintProjectUnavailableError,
    ConstraintReorderError,
    ConstraintVersionConflictError,
    RecordEventOrigin,
)
from my_pa.application.constraint_settings import (
    ProjectControlsConfigurationResult,
    ProjectControlsConfigurationService,
    ProjectControlsIdempotencyConflictError,
    ProjectControlsNotConfiguredError,
    ProjectControlsOperationError,
    ProjectControlsProjectUnavailableError,
    ProjectControlsState,
    ProjectControlsStatusResult,
    ProjectControlsVersionConflictError,
)
from my_pa.application.constraints import ConstraintReadService
from my_pa.application.context import ContextPreparationService
from my_pa.application.disclosure import (
    Limitation,
    corpus_disclosure,
    disclosure_for,
    unavailable_disclosure,
    unenrolled_disclosure,
    with_corpus_caveat,
)
from my_pa.application.entity_authoring import EntityAuthoringService, NamedValue
from my_pa.application.entity_context import EntityContextService
from my_pa.application.entity_directed import EntityDirectedService
from my_pa.application.entity_family_writes import EntityFamilyWriteService
from my_pa.application.entity_governance import (
    EntityGovernanceService,
    EntityProposalReviewService,
    IdentityCorrectionHandoffState,
    ObserveCommand,
    QuarantinedObservationError,
    ResolutionNotPermittedError,
    ResolveMentionCommand,
    ReviewAuthorityError,
    ReviewedPayloadSource,
    UnknownEntityError,
    UnknownObservationError,
)
from my_pa.application.entity_governance import (
    ProposedEvidence as EntityProposedEvidence,
)
from my_pa.application.entity_reenrichment import (
    TRIGGERS_BY_MUTATION_CAPABILITY,
    ProductionReenrichmentCaller,
    ReenrichmentWorkRepository,
    reenrichment_trigger_for_review_decision,
    register_mutation_reenrichment,
    register_producer_version_observation,
    register_source_version_observation,
)
from my_pa.application.entity_resolution import (
    ACTIVE_ASSIGNMENT_STATUS,
    ACTIVE_RELATIONSHIP_STATE,
    EntityResolutionService,
    ResolutionRequest,
    is_in_force,
)
from my_pa.application.errors import (
    AmbiguousRequestError,
    ApplicationError,
    ConflictError,
    DeniedError,
    InternalError,
    InvalidRequestError,
    NotFoundError,
    QuarantinedError,
    RateLimitedError,
    SafeDetail,
    UnavailableError,
    UnsupportedError,
    problem_detail,
)
from my_pa.application.file_workspace import (
    FILE_WORKSPACE_CAPABILITIES,
    FileWorkspaceApplication,
)
from my_pa.application.goodnotes_content import content_payload, lookup_content
from my_pa.application.goodnotes_gsqs_b0_workflow import (
    WorkflowPorts,
    default_repository_root,
    gsqs_b0_wait_in_process,
    start_workflow,
    status_workflow,
    workflow_root_from_env,
)
from my_pa.application.goodnotes_occurrences import (
    GoodNotesOccurrenceReconciler,
    GoodNotesOccurrenceRepository,
    OccurrenceReconcileBusyError,
)
from my_pa.application.goodnotes_pull_orchestration import (
    ERROR_INVALID_CURSOR,
    ERROR_INVALID_REQUEST,
    MAX_PULL_BATCH_SIZE,
    MAX_PULL_RETRIES,
    AuthenticatedPullContext,
    GoodNotesPullError,
    GoodNotesPullOrchestrator,
    GoodNotesPullRepository,
    PullCompletion,
    PullRequest,
    public_completion_receipts,
    public_pull_batch,
    stamp_authenticated_pull_context,
)
from my_pa.application.goodnotes_semantics import (
    fingerprint_proposal,
    lookup_work,
    proposal_payload,
    submit_proposal,
    work_payload,
)
from my_pa.application.identity_correction import (
    ConflictChoice,
    IdentityCorrectionService,
    MergeCommand,
    MergePreviewCommand,
    SplitCommand,
    SplitDisposition,
    SplitPreviewCommand,
)
from my_pa.application.identity_history import (
    IdentityHistoryCursorError,
    IdentityHistoryQuery,
    IdentityHistoryService,
)
from my_pa.application.intelligence import (
    IntelligenceStore,
    begin_cycle,
    commit_artifact,
    latest_artifact,
    list_artifacts,
    read_artifact,
    record_run_state,
    register_report_type,
    registered_report_types,
    resolve_set,
    search_artifacts,
)
from my_pa.application.issue_handoffs import IssueHandoffApplication
from my_pa.application.issue_timeline import NativeVisibility, read_issue_timeline
from my_pa.application.issue_work import IssueWorkApplication, NativeCreated, WorkCompositeResult
from my_pa.application.issues import (
    IssueApplication,
    IssueRevisionResult,
    ProjectLinkConfirmRequest,
    ProjectLinkResult,
)
from my_pa.application.knowledge_assertions import (
    DEFAULT_KNOWLEDGE_PAGE_SIZE,
    KNOWLEDGE_PROMOTING_DISPOSITIONS,
    KNOWLEDGE_REVIEW_DISPOSITIONS,
    KNOWLEDGE_TRUST_BASIS,
    decode_knowledge_cursor,
)
from my_pa.application.knowledge_assertions import assertion_view as knowledge_assertion_view
from my_pa.application.knowledge_assertions import (
    checkpoint_request as knowledge_checkpoint_request,
)
from my_pa.application.knowledge_assertions import checkpoint_view as knowledge_checkpoint_view
from my_pa.application.knowledge_assertions import (
    corrected_candidate as knowledge_corrected_candidate,
)
from my_pa.application.knowledge_assertions import (
    create_admission_refusal as knowledge_create_admission_refusal,
)
from my_pa.application.knowledge_assertions import create_request as knowledge_create_request
from my_pa.application.knowledge_assertions import history_view as knowledge_history_view
from my_pa.application.knowledge_assertions import is_remote as knowledge_is_remote
from my_pa.application.knowledge_assertions import lifecycles_for as knowledge_lifecycles_for
from my_pa.application.knowledge_assertions import page_view as knowledge_page_view
from my_pa.application.knowledge_assertions import reveal_view as knowledge_reveal_view
from my_pa.application.knowledge_assertions import review_case_view as knowledge_review_case_view
from my_pa.application.knowledge_assertions import (
    review_read_granted as knowledge_review_read_granted,
)
from my_pa.application.knowledge_assertions import submission_view as knowledge_submission_view
from my_pa.application.knowledge_assertions import submit_request as knowledge_submit_request
from my_pa.application.knowledge_assertions import submit_view as knowledge_submit_view
from my_pa.application.lineage_authority import (
    LineageProvenance,
    attested_lineage_authority,
    lineage_authority,
    lineage_write_provenance,
    recorded_client_id,
)
from my_pa.application.lineage_backfill import plan_backfill, report_backfill
from my_pa.application.lineage_endpoints import EvidenceAnchorInput, lock_order_families
from my_pa.application.lineage_visibility import (
    ANCHOR_FAMILIES,
    LineageVisibility,
    lineage_visibility,
    require_read_grant,
    require_write_grant,
    withhold_client_ids,
)
from my_pa.application.managed_documents import ManagedDocumentService
from my_pa.application.meeting_context import MeetingContextReads
from my_pa.application.meeting_context import context_payload as meeting_context_payload
from my_pa.application.meeting_provider_reconcile import (
    MeetingProviderReconciliation,
    ReconcileResult,
    ReconciliationPass,
    ReviewPage,
)
from my_pa.application.meeting_record import (
    DEFAULT_MEETING_TRANSCRIPTS_PREFIX,
    MeetingRecordApplication,
    MeetingTranscriptSource,
    meeting_record_translated,
)
from my_pa.application.meetings import (
    MeetingApplication,
    MeetingProviderBindResult,
    MeetingSeriesWriteResult,
    MeetingWriteResult,
)
from my_pa.application.model_gate import BoundedModelGate
from my_pa.application.producer_origin import ProducerOriginError, ProducerOriginRegistry
from my_pa.application.program_membership import (
    PROGRAM_ROOT_FAMILIES,
    program_families,
    resolve_program_members,
)
from my_pa.application.program_work import read_program_overview, recompute_program_reference
from my_pa.application.project_reports_reads import (
    ProjectReportReads,
    catalog_payload,
    compare_payload,
    query_payload,
    record_history_payload,
)
from my_pa.application.project_reports_reads import (
    coverage_payload as project_reports_coverage_payload,
)
from my_pa.application.record_events import (
    MemoryDisclosure,
    list_record_events,
    memory_disclosure,
    record_event_page_size,
    record_event_provenance,
    visible_families,
)
from my_pa.application.record_lineage import (
    LINEAGE_STATEMENT_TIMEOUT_MS,
    MAX_VISIBILITY_SCAN,
    AssociationResult,
    LinkConfirmRequest,
    RecordLineageApplication,
    recompute_lineage_reference,
)
from my_pa.application.relationship_memory import (
    ArchiveMemoryCommand,
    CreateMemoryCommand,
    MemoryProposalOrigin,
    ProposedEvidence,
    ProposeMemoryCommand,
    RelationshipMemoryProposalService,
    RelationshipMemoryService,
    ReviseMemoryCommand,
)
from my_pa.application.report_retention import report_purge_eligibility
from my_pa.application.schedule_p6 import ScheduleP6Application
from my_pa.application.schedule_p6_reads import ScheduleP6Reads
from my_pa.application.schedule_scenarios import ScheduleScenarioApplication
from my_pa.application.schedules import (
    SCHEDULE_IMPORT_TRUST_BASIS,
    ScheduleApplication,
    schedule_disclosure,
)
from my_pa.application.tasks import (
    TaskManagementService,
    TaskMutationReceipt,
    task_record_event,
)
from my_pa.contracts.ports import (
    Acceptance,
    AuthoringConflictError,
    BulkIdempotencyConflictError,
    CanvasWorkspaceConflictError,
    CanvasWorkspaceRecord,
    CaptureAdmission,
    CaptureAdmissionRequest,
    CaptureSearchOutcome,
    CaptureSearchRequest,
    ConstraintManagementUnitOfWork,
    DirectedReceipt,
    EntitiesRepository,
    EntityMutationAdmission,
    EntitySummary,
    EvidenceUnavailableError,
    FileWorkspaceStore,
    GeneralReportRepository,
    GoodNotesPullRepositoryConflictError,
    IssueCursorError,
    KnowledgeAssertionRepository,
    KnowledgeCaptureWithdrawnError,
    KnowledgeCheckpointKindMismatchError,
    KnowledgeConcurrentDuplicateError,
    KnowledgeEvidenceNotFoundError,
    KnowledgeIdempotencyConflictError,
    KnowledgeLedgerInvariantError,
    KnowledgeReviewCaseRow,
    KnowledgeReviewDecisionRequest,
    KnowledgeReviewDecisionResult,
    KnowledgeSourceProfileUnboundError,
    KnowledgeSubjectNotCanonicalError,
    KnowledgeSupersessionGuardError,
    KnowledgeTriggerNotFoundError,
    LineageIdempotencyConflictError,
    LineageReadTimeoutError,
    ManagedByteStore,
    MeetingListPage,
    MemoryDetail,
    MemoryListingFacts,
    MemoryPage,
    PortError,
    PreferenceConflictError,
    ProgramReadUnavailableError,
    ProgramReadUnitOfWork,
    RelationshipMemoryRepository,
    ReportAssociationTargetNotFoundError,
    ReportContentPart,
    ReportContentStore,
    ReportContentStoreError,
    ReportHeldError,
    ReportHoldStateError,
    ReportIdempotencyConflictError,
    ReportIntegrityError,
    ReportNotFoundError,
    ReportPreservationError,
    ReportPreservationUnavailableError,
    ReportStaleHoldRevisionError,
    ReportStaleLifecycleRevisionError,
    ReportStalePolicyRevisionError,
    ReportStaleVersionError,
    ReportTransferConflictError,
    ReportTransferDigestError,
    ReportTransferNotFoundError,
    ReportTransferQuotaError,
    ReportTransferStaging,
    ReportTransferStagingError,
    ReportTrashPreflightError,
    ReportWithdrawnError,
    ReviewDecisionRequest,
    ScenarioCpmRunner,
    ScenarioRecordBuilders,
    ScenarioUnitOfWork,
    ScheduleP6UnitOfWork,
    ScheduleUnitOfWork,
    SearchOutcome,
    TransactionConflictError,
    TransferChunk,
    TransferSession,
    UnitOfWork,
    UnknownScopeError,
    WorkCursorError,
    WriteRequestConflictError,
    WriteRequestEvidence,
    WriteRequestResult,
    transaction_conflict_in_chain,
)
from my_pa.contracts.v1.canvas_workspace import (
    CanvasPointView,
    CanvasWorkspaceReceiptView,
    CanvasWorkspaceView,
)
from my_pa.contracts.v1.capabilities import EffectiveLimits, ReadinessReport, ReadinessState
from my_pa.contracts.v1.capture import (
    CaptureLifecycleEventView,
    CaptureLifecycleReceiptView,
    CaptureListEntry,
    CaptureReceiptView,
    CaptureVersionView,
)
from my_pa.contracts.v1.commitments import (
    CommitmentHistoryEntryView,
    CommitmentListEntry,
    CommitmentView,
    WaitingOnEntry,
)
from my_pa.contracts.v1.commitments_v2 import (
    CommitmentV2ListEntry,
    CommitmentV2View,
    WaitingOnV2Entry,
)
from my_pa.contracts.v1.disclosure import Disclosure, SourceReference, Truncation
from my_pa.contracts.v1.documents import (
    ManagedDocumentListEntry,
    ManagedDocumentReceiptView,
    ManagedDocumentVersionView,
)
from my_pa.contracts.v1.envelope import RequestMetadata, ResponseEnvelope
from my_pa.contracts.v1.issues import HandoffView
from my_pa.contracts.v1.meetings import MeetingNoteVersionEntry, MeetingNoteVersionView
from my_pa.contracts.v1.record_lineage import AssociationView, EvidenceAnchorView
from my_pa.contracts.v1.report_manifests import ReportManifestView
from my_pa.contracts.v1.reveal import RevealView
from my_pa.contracts.v1.status import SourceStatusState
from my_pa.contracts.v1.tasks import (
    TaskCommentListEntry,
    TaskCommentView,
    TaskHistoryEntryView,
    TaskListEntry,
    TaskView,
)
from my_pa.domain.audit.events import AuditEvent, AuditOutcome
from my_pa.domain.capture.errors import (
    CaptureBoundsError,
    CaptureConflictError,
    CaptureError,
    EmptyCaptureError,
)
from my_pa.domain.capture.lifecycle import (
    MAX_LIFECYCLE_HISTORY,
    CaptureLifecycleEvent,
    CaptureLifecycleOperation,
    CaptureLifecycleProjection,
    CaptureLifecycleSelector,
    CaptureWithdrawnError,
)
from my_pa.domain.capture.proposal import ProposalState
from my_pa.domain.capture.reveal import EvidenceState
from my_pa.domain.capture.review import (
    Disposition,
    EntityProposalReviewCase,
    ReviewCase,
    ReviewConflictError,
    ReviewCorrectionError,
    ReviewDecision,
    ReviewNotFoundError,
    ReviewSubjectKind,
    ReviewUnsupportedError,
)
from my_pa.domain.capture.submission import CaptureKind, CaptureTransport
from my_pa.domain.capture.version import CaptureContent, CaptureVersion, ProcessingPolicy
from my_pa.domain.common.classification import Classification
from my_pa.domain.common.coverage import CoverageState
from my_pa.domain.common.identifiers import (
    IdKind,
    InvalidIdentifierError,
    make_identifier,
    parse_identifier,
    validate_identifier,
)
from my_pa.domain.common.provenance import TrustLevel
from my_pa.domain.common.time import ensure_utc, format_rfc3339, utc_now
from my_pa.domain.documents.managed import (
    DocumentState,
    ManagedDocumentConflictError,
    ManagedDocumentError,
    ManagedDocumentReceipt,
    MediaTypeNotManagedError,
    StaleExpectedVersionError,
    UnmanageableTitleError,
)
from my_pa.domain.extraction.coverage import CoverageCounts
from my_pa.domain.extraction.text import ExtractionStatus, extract_text
from my_pa.domain.files.paths import parse_path
from my_pa.domain.goodnotes.models import GoodNotesReviewCase, GoodNotesSemanticReviewCase
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.identity.operator_surface import OperatorSurface
from my_pa.domain.identity.principal import Principal
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.intelligence.models import IntelligenceArtifact, ReportTypeDefinition
from my_pa.domain.intelligence.source_manifest import (
    LineageReferenceBlock,
    ProgramReferenceBlock,
    lineage_released,
    program_released,
)
from my_pa.domain.knowledge_assertion.checkpoint import CheckpointSeal
from my_pa.domain.knowledge_assertion.vocabulary import (
    KnowledgeAssertionLifecycle,
    KnowledgeDecisionChannel,
    KnowledgeReviewAuthorityClass,
    KnowledgeReviewRequirement,
)
from my_pa.domain.lineage.model import RecordRef
from my_pa.domain.lineage.vocabulary import (
    LINEAGE_BACKFILL_CAPABILITIES,
    SCHEDULE_RECORD_FAMILIES,
    EvidenceAvailability,
    EvidenceSourceFamily,
    RecordFamily,
    RecordLinkKind,
    SituationKind,
)
from my_pa.domain.meeting.model import (
    MAX_MEETING_PAGE_SIZE,
    MeetingCursorError,
    MeetingError,
    MeetingIdempotencyConflictError,
    MeetingInvalidRequestError,
    MeetingNotFoundError,
    MeetingStaleVersionError,
    MeetingUnavailableError,
)
from my_pa.domain.policy.decision import POLICY_VERSION
from my_pa.domain.policy.knowledge_review_authority import (
    InconsistentKnowledgeReviewCompositionError,
    UnsupportedKnowledgeReviewCompositionError,
    derive_knowledge_review_authority,
)
from my_pa.domain.program.vocabulary import (
    PROGRAM_READ_CAPABILITIES,
    PROGRAM_REPORTING_CAPABILITIES,
    ProgramFamily,
)
from my_pa.domain.project_controls.business_time import ProjectTimezoneError
from my_pa.domain.project_controls.category import ConstraintCategoryError
from my_pa.domain.project_controls.constraint import (
    ConstraintFieldKey,
    ConstraintInvariantError,
    ConstraintLifecycleError,
    ConstraintLifecycleState,
    ConstraintPublishError,
)
from my_pa.domain.project_controls.external_ref import ExternalRefOrigin
from my_pa.domain.project_controls.history import ConstraintMutationActor
from my_pa.domain.project_controls.party import PartyKind, PartyRef, PartyRefError
from my_pa.domain.project_controls.read_models import (
    MAX_LIST_LIMIT,
    ConstraintCursorError,
    ConstraintListQuery,
    ConstraintQueryError,
)
from my_pa.domain.project_controls.relationship import ConstraintRelationshipError
from my_pa.domain.project_controls.settings import ConstraintProjectSettings
from my_pa.domain.project_controls.sync import ConstraintSyncAction, NormalizedExternalConstraintRow
from my_pa.domain.record_events import (
    NON_MEMORY_CLASSIFICATION,
    TASK_ACTOR_CLASSES,
    RecordEventActorClass,
    RecordEventDraft,
    RecordEventFamily,
    RecordEventKind,
    capture_record_event,
)
from my_pa.domain.relationship.authoring import (
    AmbiguousEntityError,
    ConflictedIdentifierError,
    DuplicateEntityFactError,
    EntityEvidenceError,
    EntityIdempotencyConflictError,
    HistoricalEntityError,
    StaleEntityVersionError,
    UnsettledBindingError,
)
from my_pa.domain.relationship.context_card import EntityContextCard
from my_pa.domain.relationship.entity import (
    ENTITY_PROFILE_COLLECTION_LIMIT,
    Assignment,
    DirectedWriteError,
    DuplicateDirectedFactError,
    Entity,
    EntityAddress,
    EntityAlias,
    EntityCommunicationMethod,
    EntityName,
    EntityOrganizationProfile,
    EntityProfileLimitation,
    EntityProjectParticipation,
    EntityProjectParticipationState,
    EntityRelationship,
    EntityType,
    ExternalIdentifier,
    ExternalIdentifierNamespace,
    MergedEndpointError,
    PersonOrganizationAffiliation,
    StaleDirectedVersionError,
)
from my_pa.domain.relationship.governance import (
    IDENTITY_CORRECTION_PROPOSAL_KINDS,
    ActorClass,
    EntityMutationConflictError,
    EntityObservation,
    EntityProposalMethod,
    EvidenceRole,
    ObservationAuthorityError,
    ObservationOrigin,
    ObservationTimeError,
    StaleResolutionVersionError,
    origin_of,
)
from my_pa.domain.relationship.identity_correction import (
    AmbiguityDisposition,
    IdentityConflict,
)
from my_pa.domain.relationship.memory import (
    EvidenceLinkRole,
    MemoryAdmission,
    MemoryBoundsError,
    MemoryConflictError,
    MemoryKind,
    MemoryKindNotPermittedError,
    MemoryProposalMethod,
    MemoryStructuredValueError,
    MergedSubjectError,
    RelationshipMemory,
    RelationshipMemoryError,
    RelationshipMemoryReviewCase,
    RelationshipMemoryVersion,
    StaleMemoryVersionError,
)
from my_pa.domain.relationship.normalization import NormalizationError
from my_pa.domain.relationship.proposal_payload import EntityProposalPayload, ProposalPayloadError
from my_pa.domain.relationship.reenrichment import (
    ReenrichmentSubject,
    ReenrichmentSubjectKind,
    ReenrichmentTrigger,
)
from my_pa.domain.relationship.resolution import EntityResolution
from my_pa.domain.reports.catalog import (
    CatalogCursor,
    CatalogOperation,
    ReportPlane,
    binding_digest,
)
from my_pa.domain.reports.content import (
    INLINE_CONTENT_MAX_BYTES,
    ReportContent,
    content_from_decoded,
    content_from_staged,
    is_gzip_content,
)
from my_pa.domain.reports.creator import CreatorKind, ReportCreator, derive_creator
from my_pa.domain.reports.custody import (
    CustodyAuthority,
    HoldOperation,
    HoldResult,
    PurgeEligibility,
    RetentionPeriod,
    RetentionPolicyEventRecord,
    RetentionPolicyView,
    RetentionResult,
)
from my_pa.domain.reports.errors import ReportLifecycleRefusal, ReportValidationError
from my_pa.domain.reports.publication import PublicationRequest, PublicationResult
from my_pa.domain.reports.records import (
    CatalogEntry,
    HistoryEntries,
    ReportHistoryPage,
    ReportLifecycleEventRecord,
    ReportVersionSummary,
    StoredReportVersion,
)
from my_pa.domain.reports.revision import LifecycleResult, UpdateRequest, UpdateResult
from my_pa.domain.reports.transfer import (
    TRANSFER_CHUNK_BYTES,
    client_ref_of,
    mint_content_token,
    parse_transfer_reference,
)
from my_pa.domain.reports.vocabulary import (
    MAX_DECODED_CONTENT_BYTES,
    READ_INLINE_CONTENT_MAX_BYTES,
    ContentEncoding,
    ContentFormat,
    LifecycleState,
    ReceiptOperation,
    StorageKind,
    TransferState,
)
from my_pa.domain.schedule import SchedulePublicationStatus
from my_pa.domain.schedule.p6_import import P6AdmissionLimits
from my_pa.domain.search.query import (
    DEFAULT_SNIPPET_WORDS,
    MAX_PAGE_SIZE,
    EmptySearchQueryError,
    SearchCursorError,
    SearchQuery,
    SearchQueryError,
    SearchRequest,
    bound_snippet,
    label_for_media_type,
)
from my_pa.domain.situation.continuity import CommitmentWorkView
from my_pa.domain.situation.continuity import Task as ContinuityTask
from my_pa.domain.situation.project_history import (
    ProjectMutationReceipt,
    ProjectNumberConflictError,
)
from my_pa.domain.situation.situation import Project, ProjectEntityLinkageState, Situation
from my_pa.domain.source.enrollment import (
    MAX_ENROLLMENT_BYTES,
    MAX_ENROLLMENT_DEPTH,
    MAX_ENROLLMENT_ITEMS,
    Enrollment,
    EnrollmentBoundsError,
    EnrollmentConflictError,
    EnrollmentRequest,
    EnrollmentScope,
)
from my_pa.domain.source.provider import (
    ENUMERABLE_KINDS,
    ObjectKind,
    ProviderError,
    SourceObject,
    SourceProvider,
    TraversalDeniedError,
    VersionChangedError,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.domain.task.bulk import TaskBulkOperation
from my_pa.domain.task.commitment import Commitment
from my_pa.domain.task.commitment_history import CommitmentHistoryEntry
from my_pa.domain.task.history import TaskHistoryEntry as TaskManagementHistoryEntry
from my_pa.domain.task.history import (
    TaskMutationAction,
    TaskMutationActor,
    TaskMutationOutcome,
)
from my_pa.domain.task.lifecycle import (
    TERMINAL_TASK_LIFECYCLE_STATES,
    TaskLifecycleState,
    TaskOriginKind,
    TaskPriority,
    TaskWorkView,
)
from my_pa.domain.task.role import TaskRole
from my_pa.domain.task.task import Task as TaskManagementTask

__all__ = ["ApplicationService", "published_capabilities"]

#: The absence of truncation, as one shared immutable value. A default argument
#: may not be a constructor call, and a frozen contract model is safe to share.
_NO_TRUNCATION: Final = Truncation()


@dataclass(frozen=True, slots=True)
class _Result:
    """One capability's payload and the envelope that must accompany it."""

    payload: dict[str, Any]
    disclosure: Disclosure
    # Internal mutation evidence for durable re-enrichment registration. This
    # never enters the response envelope. Absence means this invocation did not
    # create a new authoritative mutation (including replay and no-op success).
    reenrichment_cause_id: str | None = None
    # WP06 T13/T17 (review R1 #1): the transfer sessions whose staged chunks
    # `_run` discards, best effort, only AFTER the unit of work committed (an
    # aborted or consumed session; the expired ones a begin reaped). Never
    # enters the response envelope.
    discard_transfer_session_ids: tuple[str, ...] = ()


class _CommitRejectedConflictError(Exception):
    """Carry one verified rejected-only conflict out after the shared UoW commits."""

    def __init__(self, failure: ConflictError) -> None:
        super().__init__("commit verified rejected conflict history")
        self.failure = failure


#: What a memory answer rests on: the Principal's own partition, exactly as the
#: entity plane's does. Not `configured_interface`, which is what a capability
#: description rests on, and not a source provider, which a memory never has.
_MEMORY_TRUST_BASIS: Final = ("principal_partition",)


@contextmanager
def _memory_translated() -> Iterator[None]:
    """Classify the Relationship Memory domain's refusals as public errors.

    Separate from `_translated` because these are domain rules rather than port
    failures, and each maps to a different public class: a stale expectation and
    a duplicate key are both `conflict`, a merged-away subject is a `conflict`
    that also has somewhere to point, and a bad kind, statement or structured
    value is `invalid_request`. `MergedSubjectError` names the canonical entity
    in the safe details rather than in a message, so a caller learns *that* it
    must retarget without the error string carrying an identifier.
    """
    try:
        yield
    except StaleMemoryVersionError:
        raise ConflictError(SafeDetail.EXPECTED_VERSION) from None
    except MemoryConflictError:
        raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
    except MergedSubjectError:
        raise ConflictError(SafeDetail.SUBJECT_ENTITY_ID) from None
    except MemoryKindNotPermittedError:
        raise InvalidRequestError(SafeDetail.MEMORY_KIND) from None
    except MemoryStructuredValueError:
        raise InvalidRequestError(SafeDetail.STRUCTURED_VALUE) from None
    except MemoryBoundsError:
        raise InvalidRequestError(SafeDetail.STATEMENT) from None
    except RelationshipMemoryError:
        raise InvalidRequestError(SafeDetail.SUBJECT) from None
    except CaptureWithdrawnError:
        raise DeniedError(SafeDetail.CAPTURE_WITHDRAWN) from None


def _memory_links(links: tuple[dict[str, object], ...]) -> tuple[dict[str, str], ...]:
    """The command's context links as the use case takes them."""
    return tuple({key: str(value) for key, value in link.items()} for link in links)


def _memory_kinds(kinds: tuple[MemoryKind, ...] | None) -> frozenset[MemoryKind] | None:
    """The command's kind filter as the repository takes it."""
    return None if kinds is None else frozenset(kinds)


def _memory_summary_view(
    memory: RelationshipMemory, current: MemoryListingFacts, *, include_statement: bool
) -> dict[str, Any]:
    """One memory as a listing discloses it.

    **`authority` and `classification` are unconditional, and `statement` is
    not.** The statement is the note itself and the caller says whether it wants
    it; the other two are metadata about where the note came from and how far it
    may travel, and withholding them would leave a promoted
    `source_backed_assertion` looking exactly like the user's own
    `user_authored_private_note`. The primary reader of this plane is an
    assistant deciding whether it may present a line as something it knows or
    only as something the user once wrote, and that decision is made from
    `authority`. A listing that dropped it made the two indistinguishable —
    which is the distinction ADR-003 exists to preserve — so it is not gated on
    `include_statement` and has no way to be absent.

    `current` is required rather than optional for the same reason. A page
    guarantees one facts record per disclosed memory, so an absent one is a
    repository defect and not a caller's choice; taking `None` here would let
    that defect render as a row with no provenance, which is precisely the
    silent outcome the field exists to prevent.
    """
    view: dict[str, Any] = {
        "memory_id": memory.memory_id,
        "subject_entity_id": memory.subject_entity_id,
        "kind": memory.memory_kind.value,
        "authority": current.authority.value,
        "classification": current.classification.value,
        "lifecycle": memory.lifecycle_state.value,
        "version": memory.version,
        "current_version_number": memory.current_version_number,
        "pinned": memory.pinned,
        "created_at": format_rfc3339(memory.created_at),
        "updated_at": format_rfc3339(memory.updated_at),
    }
    if include_statement:
        view["statement"] = current.statement
    return view


def _memory_version_view(version: RelationshipMemoryVersion) -> dict[str, Any]:
    """One immutable version as history discloses it."""
    return {
        "memory_version_id": version.memory_version_id,
        "version_number": version.version_number,
        "statement": version.statement,
        "statement_sha256": version.statement_sha256,
        "structured_value": version.structured_value,
        "kind": version.memory_kind.value,
        "authority": version.authority.value,
        "classification": version.classification.value,
        "cloud_eligible": version.cloud_eligible,
        "recorded_by": version.created_by_actor.value,
        "recorded_at": format_rfc3339(version.recorded_at),
        "observed_at": _memory_moment(version.observed_at),
        "effective_from": _memory_moment(version.effective_from),
        "effective_to": _memory_moment(version.effective_to),
        "prior_version_id": version.prior_version_id,
        "correction_reason": version.correction_reason,
    }


def _memory_moment(moment: datetime | None) -> str | None:
    """An optional instant, still optional. An unknown time stays unknown."""
    return None if moment is None else format_rfc3339(moment)


def _memory_view(detail: MemoryDetail, *, include_statement: bool) -> dict[str, Any]:
    """One memory as `relationship_memory.get` discloses it.

    Built on the listing view, so `get` gains the same top-level `authority` and
    `classification` a listing now carries. That duplicates two values already
    nested under `current_version`, and the duplication is the point: a caller
    that reads one memory and a caller that reads a page of them read the same
    keys in the same place, so a client cannot be written against a shape that
    only one of the two answers with. The two spellings cannot disagree because
    both are read from this one `current_version`.
    """
    view = _memory_summary_view(
        detail.memory,
        MemoryListingFacts(
            statement=detail.current_version.statement,
            authority=detail.current_version.authority,
            classification=detail.current_version.classification,
        ),
        include_statement=include_statement,
    )
    view["current_version"] = _memory_version_view(detail.current_version)
    if not include_statement:
        view["current_version"].pop("statement")
    view["context_links"] = [
        {
            "target_type": link.target_type.value,
            "target_id": link.target_id,
            "role": link.role.value,
            "authority": link.authority.value,
        }
        for link in detail.context_links
    ]
    view["evidence_count"] = detail.evidence_count
    # Present only when the subject has actually been merged away, so a caller
    # cannot read "the subject is current" from the field's absence *and* from
    # its null — one spelling, one meaning.
    if detail.canonical_entity_id is not None:
        view["canonical_subject_entity_id"] = detail.canonical_entity_id
    return view


_REVIEW_CURSOR_ORDER: Final = "opened_at_asc_review_case_id_asc_v1"
_MAX_REVIEW_CURSOR_CHARACTERS: Final = 512


def _review_cursor_binding(
    *,
    principal_id: str,
    page_size: int,
    subject_kind: ReviewSubjectKind | None,
    state: ProposalState | None,
    entity_id: str | None,
) -> str:
    """Bind a continuation to every input that gives its position meaning."""
    canonical = json.dumps(
        {
            "entity_id": entity_id,
            "order": _REVIEW_CURSOR_ORDER,
            "page_size": page_size,
            "principal_id": principal_id,
            "state": None if state is None else state.value,
            "subject_kind": None if subject_kind is None else subject_kind.value,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _encode_review_cursor(*, binding: str, opened_at: datetime, review_case_id: str) -> str:
    """Encode one text-free keyset position using the repository cursor shape."""
    payload = json.dumps(
        {
            "b": binding,
            "o": format_rfc3339(opened_at),
            "r": review_case_id,
            "v": 1,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return base64.urlsafe_b64encode(payload.encode("ascii")).decode("ascii").rstrip("=")


def _decode_review_cursor(token: str, *, expected_binding: str) -> tuple[datetime, str] | None:
    """Decode one bound position; every malformed or mismatched token is identical."""
    if not token or len(token) > _MAX_REVIEW_CURSOR_CHARACTERS:
        return None
    padded = token + "=" * (-len(token) % 4)
    try:
        decoded = json.loads(
            base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        )
    except (binascii.Error, UnicodeEncodeError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(decoded, dict) or set(decoded) != {"b", "o", "r", "v"}:
        return None
    binding, opened_value, review_case_id, version = (
        decoded["b"],
        decoded["o"],
        decoded["r"],
        decoded["v"],
    )
    if (
        binding != expected_binding
        or not isinstance(opened_value, str)
        or not isinstance(review_case_id, str)
        or version != 1
    ):
        return None
    try:
        opened_at = datetime.fromisoformat(opened_value)
        if opened_at.tzinfo is None:
            return None
        validate_identifier(review_case_id, IdKind.REVIEW_CASE)
    except (InvalidIdentifierError, ValueError, OverflowError):
        return None
    return opened_at.astimezone(UTC), review_case_id


def _review_case_payload(
    case: ReviewCase
    | GoodNotesReviewCase
    | GoodNotesSemanticReviewCase
    | RelationshipMemoryReviewCase
    | EntityProposalReviewCase,
    *,
    lifecycle_by_capture: Mapping[str, str],
) -> dict[str, Any]:
    """One review case as the contract may disclose it, whatever its subject kind.

    **No branch discloses the subject's text, and the Relationship Memory branch
    is where that rule had to be decided rather than inherited.** A capture case
    names its capture and version; a GoodNotes case names its region and page
    version; neither hands the reviewer the words. A memory candidate's words are
    the private thing this whole plane exists to protect, and a `sensitivity`
    proposal's are the most protected of them: the accepted form of that
    statement floors at `RESTRICTED_LOCAL`, which `relationship_memory.search`
    excludes by predicate and the context card withholds and merely counts. A
    listing that printed the *proposed* text would disclose, to any caller of
    `review.cases`, exactly the sentence the memory capabilities refuse to
    return — and it would do so on a read that carries no eligibility decision
    to make it with. `RelationshipMemoryReviewCase` therefore has no statement
    field at all, so this is structural and not a formatting choice.

    What the branch does disclose is what a decision needs: which entity the
    candidate is about, what kind of statement it would become, and — once
    accepted — the memory identity it produced, so the reviewer can follow their
    own decision to its result through the memory plane, where classification is
    enforced. Disclosing `proposed_kind` is deliberate: a reviewer asked to
    accept a sensitivity has to know that is what they are accepting.

    **The Entity branch follows the same rule and adds one field to it.** An
    Entity proposal's payload is a producer's assertion about a person — the
    display name a rule inferred, the external address a source claimed — and
    `EntityProposalReviewCase` carries none of it, structurally rather than by
    omission here. What it adds is `method`: `deterministic`, `rule` or
    `local_model`. A reviewer being asked to accept a local model's conclusion
    has to know that is what they are accepting, which is the same argument
    `proposed_kind` makes one branch up and is the whole of section 21.4's
    anti-laundering rule read from the reviewer's side. `escalated` is disclosed
    for the same reason: a case that has been raised to the operator ceiling
    looks identical to one that has not unless the listing says so.
    """
    common = {
        "review_case_id": case.review_case_id,
        "proposal_id": case.proposal_id,
        "proposal_state": case.proposal_state.value,
        "risk_class": case.risk_class.value,
        "opened_at": format_rfc3339(case.opened_at),
        "review_version": case.review_version,
        "latest_disposition": (
            None if case.latest_disposition is None else case.latest_disposition.value
        ),
    }
    if isinstance(case, GoodNotesReviewCase):
        return {
            **common,
            "subject_kind": ReviewSubjectKind.GOODNOTES_REGION.value,
            "region_id": case.region_id,
            "page_version_id": case.page_version_id,
            "confidence": case.confidence,
        }
    if isinstance(case, GoodNotesSemanticReviewCase):
        return {
            **common,
            "subject_kind": ReviewSubjectKind.GOODNOTES_SEMANTIC.value,
            "run_id": case.run_id,
            "page_version_id": case.page_version_id,
        }
    if isinstance(case, RelationshipMemoryReviewCase):
        return {
            **common,
            "subject_kind": ReviewSubjectKind.RELATIONSHIP_MEMORY.value,
            "subject_entity_id": case.subject_entity_id,
            "proposed_kind": case.proposed_kind.value,
            "accepted_memory_id": case.accepted_memory_id,
            "accepted_memory_version_id": case.accepted_memory_version_id,
        }
    if isinstance(case, EntityProposalReviewCase):
        return {
            **common,
            "subject_kind": ReviewSubjectKind.ENTITY_PROPOSAL.value,
            "subject_entity_id": case.target_entity_id,
            "proposed_kind": case.proposed_kind.value,
            "method": case.method.value,
            "escalated": case.escalated,
            "accepted_record_id": case.accepted_record_id,
        }
    return {
        **common,
        "subject_kind": ReviewSubjectKind.CAPTURE_PROPOSAL.value,
        "capture_id": case.capture_id,
        "version_id": case.version_id,
        "proposal_type": case.proposal_type.value,
        "capture_lifecycle_state": lifecycle_by_capture.get(case.capture_id),
    }


def _effective_limits(configured: EffectiveLimits) -> EffectiveLimits:
    """The limits that will actually be enforced, which are the ones published.

    Configuration cannot raise a bound the domain already fixes: a page size
    above `domain.search.query.MAX_PAGE_SIZE` would be published and then not
    honoured by `knowledge.search`, and an enrollment depth above
    `domain.source.enrollment.MAX_ENROLLMENT_DEPTH` would be published and then
    refused by the value object that enforces it. Taking the smaller of the two
    here is what keeps the published number equal to the enforced one, in the
    one direction that cannot be wrong (`D-24`).
    """
    max_page_size = min(configured.max_page_size, MAX_PAGE_SIZE)
    return EffectiveLimits(
        max_page_size=max_page_size,
        default_page_size=min(configured.default_page_size, max_page_size),
        max_fetch_bytes=configured.max_fetch_bytes,
        max_enrollment_depth=min(configured.max_enrollment_depth, MAX_ENROLLMENT_DEPTH),
    )


def _observed(source_object: SourceObject) -> dict[str, Any]:
    """One object as the contract may disclose it: opaque, and with no locator."""
    return {
        "source_object_id": source_object.source_object_id,
        "version_id": source_object.version_id,
        "kind": source_object.kind.value,
        "media_type": source_object.media_type,
        "size_bytes": source_object.size_bytes,
        "modified_at": format_rfc3339(source_object.modified_at),
    }


def _reference(source_object: SourceObject) -> SourceReference:
    return SourceReference(
        source_id=source_object.source_id,
        source_object_id=source_object.source_object_id,
        version_id=source_object.version_id,
    )


def _state_of_coverage(state: CoverageState) -> SourceStatusState:
    """The public status a coverage state implies.

    Written out exhaustively rather than with a fallback, because a fallback is
    how a newly added coverage state would silently be reported as something it
    is not. `assert_never` makes that a type error instead.
    """
    match state:
        case CoverageState.NOT_ENROLLED:
            return SourceStatusState.CONFIGURED
        case CoverageState.ELIGIBLE:
            return SourceStatusState.ACCEPTED
        case CoverageState.QUEUED:
            return SourceStatusState.QUEUED
        case CoverageState.PROCESSED:
            return SourceStatusState.COMPLETE_FOR_SCOPE
        case CoverageState.PARTIALLY_PROCESSED | CoverageState.STALE | CoverageState.SUPERSEDED:
            # All three say the answer is incomplete: one because outcomes are
            # mixed or outstanding, and two because the snapshot no longer
            # describes the source. None of them may report completion.
            return SourceStatusState.PARTIALLY_COMPLETE
        case CoverageState.QUARANTINED:
            return SourceStatusState.QUARANTINED
        case CoverageState.UNSUPPORTED:
            return SourceStatusState.UNSUPPORTED
        case CoverageState.UNAVAILABLE:
            return SourceStatusState.UNAVAILABLE
    assert_never(state)


def _state_of_outcome(outcome: ExtractionStatus | None) -> SourceStatusState:
    """The public status one object's stored outcome implies."""
    match outcome:
        case None:
            # Enrolled and no outcome recorded. `accepted` rather than
            # `complete_for_scope`, because nothing has happened to it yet.
            return SourceStatusState.ACCEPTED
        case ExtractionStatus.EXTRACTED:
            return SourceStatusState.COMPLETE_FOR_SCOPE
        case ExtractionStatus.UNSUPPORTED:
            return SourceStatusState.UNSUPPORTED
        case ExtractionStatus.QUARANTINED:
            return SourceStatusState.QUARANTINED
    assert_never(outcome)


def _port_failure(error: PortError) -> ApplicationError:
    """The public error a port failure is, by classification and nothing else."""
    if isinstance(error, UnknownScopeError):
        return NotFoundError(SafeDetail.ENROLLMENT_ID)
    # KLP-WP-04 (R6 section 8.4, KLP-AC-122): a deadlock or serialization victim
    # is `conflict`, whose contract-fixed guidance is `after_refresh`. No detail
    # token (no contract change) and no retry loop: the caller retries.
    if isinstance(error, TransactionConflictError):
        return ConflictError()
    # KLP-WP-03: the Knowledge plane's refusals. Each is raised before or under
    # the C6 lock and rolls the whole create back, so none leaves a row.
    if isinstance(error, KnowledgeIdempotencyConflictError):
        return ConflictError(SafeDetail.IDEMPOTENCY_CONFLICT)
    if isinstance(error, KnowledgeConcurrentDuplicateError):
        return ConflictError(SafeDetail.DUPLICATE_FACT)
    if isinstance(error, KnowledgeSupersessionGuardError):
        # KLP-WP-04 fix round 5: a Review promotion over a single-current holder
        # failing a Review supersession guard (future-dated successor or
        # effective_from ordering) is `conflict(effective_from)`. For a remote
        # caller the holder is withheld from, every guard failure is the one
        # uniform `conflict(review_case_id)` (NB-R5-1; existing token, no
        # contract change), naming no field of a holder it may not see.
        if error.generic:
            return ConflictError(SafeDetail.REVIEW_CASE_ID)
        return ConflictError(SafeDetail.EFFECTIVE_FROM)
    if isinstance(error, KnowledgeEvidenceNotFoundError):
        return NotFoundError(SafeDetail.EVIDENCE)
    if isinstance(error, KnowledgeCaptureWithdrawnError):
        return DeniedError(SafeDetail.CAPTURE_WITHDRAWN)
    if isinstance(error, KnowledgeSubjectNotCanonicalError):
        # KLP-WP-04 slice C: a Review promotion whose subject was archived or
        # merged away, re-read under the C3 Entity mutation-scope lock.
        return DeniedError(SafeDetail.SUBJECT)
    # KLP-WP-04: autonomous submit's refusals that write nothing. An unbound
    # profile and an unseen trigger are one `not_found(provenance)` each, so
    # neither is an existence oracle; a ledger-trigger refusal is a server bug.
    if isinstance(error, KnowledgeSourceProfileUnboundError | KnowledgeTriggerNotFoundError):
        return NotFoundError(SafeDetail.PROVENANCE)
    if isinstance(error, KnowledgeLedgerInvariantError):
        return InternalError()
    # KLP-WP-04 slice B3: the checkpoint kind is immutable; the advance rolls back.
    if isinstance(error, KnowledgeCheckpointKindMismatchError):
        return InvalidRequestError(SafeDetail.REPRESENTATION)
    if isinstance(error, EvidenceUnavailableError):
        return UnavailableError()
    # Record lineage S3 section 7.2 step 5: a bounded lineage read statement
    # that outran its `statement_timeout` is `unavailable`, not a server fault.
    if isinstance(error, LineageReadTimeoutError):
        return UnavailableError()
    # Record lineage S4 sections 6.3 and 7.5: a Program-read statement cancelled
    # by its timeout, or no Program-pool connection within the pool timeout.
    if isinstance(error, ProgramReadUnavailableError):
        return UnavailableError()
    return InternalError()


def _provider_failure(error: ProviderError) -> ApplicationError:
    """The public error a source-provider failure is.

    `docs/specs` section 10 puts these in three rows with three different retry
    answers, and `INV-PKL-007` forbids converting one into another — a refusal
    stays `denied`, a changed object stays `conflict`, and a shortage stays
    `unavailable`. The provider already refuses to distinguish "absent" from
    "outside the root" in its message, and giving both the same public code is
    what preserves that.
    """
    if isinstance(error, TraversalDeniedError):
        return DeniedError()
    if isinstance(error, VersionChangedError):
        return ConflictError(SafeDetail.SOURCE_OBJECT_ID)
    return UnavailableError(SafeDetail.SOURCE_OBJECT_ID)


#: What a capture answer's trust rests on. Not `source_provider` and not
#: `text_extractor`: nothing read a source and nothing derived anything.
#: `ADR-003` makes a user-authored record an authority in its own right, so the
#: level is `source_original` and the basis names the person who wrote it.
_CAPTURE_TRUST_BASIS: Final = ("user_authored",)


def _canvas_point_views(
    positions: Mapping[str, Mapping[str, float]],
) -> dict[str, CanvasPointView]:
    return {
        entity_id: CanvasPointView(x=point["x"], y=point["y"])
        for entity_id, point in positions.items()
    }


def _canvas_positions_equal(
    left: Mapping[str, Mapping[str, float]],
    right: Mapping[str, Mapping[str, float]],
) -> bool:
    if set(left) != set(right):
        return False
    return all(
        float(left[key]["x"]) == float(right[key]["x"])
        and float(left[key]["y"]) == float(right[key]["y"])
        for key in left
    )


#: What a reveal's trust rests on. The stored rows and nothing else: every value
#: in the answer was read from `capture_spans`, `capture_proposals`,
#: `capture_review_decisions`, `capture_assertions` and
#: `capture_promotion_receipts`, and none of it was computed here. Naming
#: `stored_evidence_rows` rather than reusing `_CAPTURE_TRUST_BASIS` is the
#: difference between "the person wrote this" and "these are the rows that
#: record what was derived from what the person wrote".
_REVEAL_TRUST_BASIS: Final = ("stored_evidence_rows", "reviewed_promotion")

#: What a continuity answer rests on. `principal_partition` because every row was
#: selected under a `principal_id` predicate, and `accepted_continuity` because
#: the Pulse derivation additionally filters to `evidence_state = 'accepted'`. Two
#: named bases rather than one, so a reader can tell which claim is which.
_CONTINUITY_TRUST_BASIS: Final = ("principal_partition", "accepted_continuity")


def _authoring_digest(capability: str, fields: Mapping[str, object]) -> str:
    """Stable digest of the domain fields that make two writes the same write."""
    return hashlib.sha256(
        json.dumps(
            {"capability": capability, **fields},
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _capture_content(text: str) -> CaptureContent:
    """Build the domain value, reporting which field a refusal was about.

    The two refusals are different answers and are reported as such: an empty
    capture names the field, and one past the bound names the field and the
    bound. Neither message carries the text — the domain's own exceptions do not
    hold it, and the public error's details are closed tokens.
    """
    failure: ApplicationError | None = None
    try:
        return CaptureContent(text)
    except EmptyCaptureError:
        failure = InvalidRequestError(SafeDetail.TEXT)
    except CaptureBoundsError:
        failure = InvalidRequestError(SafeDetail.TEXT, SafeDetail.MAX_CAPTURE_CHARACTERS)
    except CaptureError:
        failure = InvalidRequestError(SafeDetail.TEXT)
    # Raised outside the handler so the original — whose traceback frames render
    # the value that was refused — is not left in `__context__`.
    raise failure


def _capture_version_view(
    version: CaptureVersion,
    *,
    is_current: bool,
    lifecycle: CaptureLifecycleProjection | None = None,
    history: tuple[CaptureLifecycleEvent, ...] | None = None,
) -> CaptureVersionView:
    """One stored version as the contract publishes it.

    `is_current` is passed in rather than read off the version, because there is
    no column that says so: the current version is the greatest version number
    the capture holds, and the use case is what has read both.

    `lifecycle` is the root's current lifecycle (CRL-WP-03), and `history` the
    opt-in bounded event list (the most recent events, oldest first). Revisions
    are contiguous from one, so the history is truncated exactly when its
    oldest event is not revision one.
    """
    lifecycle_fields: dict[str, object] = {}
    if lifecycle is not None:
        lifecycle_fields = {
            "lifecycle_state": lifecycle.state,
            "lifecycle_revision": lifecycle.revision,
            "archived_at": lifecycle.archived_at,
        }
        if history is not None:
            lifecycle_fields["lifecycle_history"] = tuple(
                CaptureLifecycleEventView(
                    event_id=event.event_id,
                    lifecycle_revision=event.lifecycle_revision,
                    operation=event.operation,
                    resulting_state=event.resulting_state,
                    transitioned_at=event.transitioned_at,
                    reason_category=event.reason_category,
                )
                for event in history
            )
            lifecycle_fields["lifecycle_history_truncated"] = (
                bool(history) and history[0].lifecycle_revision > 1
            )
    return CaptureVersionView(
        **lifecycle_fields,  # type: ignore[arg-type]
        capture_id=version.capture_id,
        version_id=version.version_id,
        version_number=version.version_number,
        supersedes_version_id=version.supersedes_version_id,
        is_current=is_current,
        owner_principal_id=version.owner_principal_id,
        project_id=version.project_id,
        classification=version.classification,
        processing_policy=version.processing_policy.value,
        content_sha256=version.content.digest,
        character_count=version.content.character_count,
        text=version.content.text,
        client_created_at=version.client_created_at,
        server_received_at=version.server_received_at,
        occurred_at=version.occurred_at,
        accepted_at=version.accepted_at,
        recorded_at=version.recorded_at,
    )


def _ref_state(states: Mapping[str, str], reference: str | None) -> str | None:
    if reference is None:
        return None
    return states.get(reference)


def _evidence_capture_states(
    unit_of_work: UnitOfWork, principal_id: str, references: Iterable[str | None]
) -> Mapping[str, str]:
    """One batch over the page's `cap_` and `asrt_` refs. Other prefixes are omitted."""
    wanted = tuple(dict.fromkeys(reference for reference in references if reference))
    if not wanted:
        return {}
    return unit_of_work.captures.evidence_lifecycle_states(principal_id, wanted)


def _task_view(
    task: TaskManagementTask,
    *,
    origin_evidence_capture_state: str | None = None,
    closure_evidence_capture_state: str | None = None,
) -> TaskView:
    """One task, in full, as `tasks.read` publishes it. No owner (WP-TM-03)."""
    return TaskView(
        task_id=task.task_id,
        title=task.title,
        description=task.description,
        lifecycle_state=task.lifecycle_state,
        evidence_state=task.evidence_state,
        origin_kind=task.origin_kind,
        origin_evidence_ref=task.origin_evidence_ref,
        closure_evidence_ref=task.closure_evidence_ref,
        accepted_by_review_decision_id=task.accepted_by_review_decision_id,
        acceptance_kind=task.acceptance_kind,
        version=task.version,
        priority=task.priority,
        due_at=task.due_at,
        scheduled_at=task.scheduled_at,
        deferred_until=task.deferred_until,
        archived_at=task.archived_at,
        project_id=task.project_id,
        situation_id=task.situation_id,
        recurrence_id=task.recurrence_id,
        opened_at=task.opened_at,
        closed_at=task.closed_at,
        created_at=task.created_at,
        updated_at=task.updated_at,
        commitment_id=task.commitment_id,
        role=task.role.value if task.role is not None else None,
        origin_evidence_capture_state=origin_evidence_capture_state,
        closure_evidence_capture_state=closure_evidence_capture_state,
    )


def _task_list_entry(
    task: TaskManagementTask,
    *,
    origin_evidence_capture_state: str | None = None,
    closure_evidence_capture_state: str | None = None,
) -> TaskListEntry:
    """One task, as a page row, as `tasks.list`/`tasks.search` publish it."""
    return TaskListEntry(
        task_id=task.task_id,
        title=task.title,
        lifecycle_state=task.lifecycle_state,
        priority=task.priority,
        due_at=task.due_at,
        scheduled_at=task.scheduled_at,
        deferred_until=task.deferred_until,
        archived_at=task.archived_at,
        created_at=task.created_at,
        updated_at=task.updated_at,
        version=task.version,
        project_id=task.project_id,
        origin_evidence_capture_state=origin_evidence_capture_state,
        closure_evidence_capture_state=closure_evidence_capture_state,
    )


def _work_window(
    work_date: date, timezone: str, *, recent: bool = False
) -> tuple[datetime, datetime]:
    """Return DST-correct UTC bounds for one civil day or its seven-day lookback.

    Independent local midnights at D 00:00 and (D+1) 00:00 in `timezone`, then
    converted to UTC — DST-correct by construction. Application does not apply a
    wall-clock cutoff when building TODAY membership bounds; `work_now` is passed
    through for repository predicates PERSIST owns.
    """
    zone = ZoneInfo(timezone)
    first_date = work_date - timedelta(days=6) if recent else work_date
    local_start = datetime.combine(first_date, datetime.min.time(), zone)
    local_end = datetime.combine(work_date + timedelta(days=1), datetime.min.time(), zone)
    return local_start.astimezone(UTC), local_end.astimezone(UTC)


def _commitment_work_bounds(
    work_view: CommitmentWorkView | None, work_date: date | None, timezone: str | None
) -> tuple[datetime | None, datetime | None]:
    """The UTC bounds a v1 Commitment page computes for its work view (S4 v2 siblings).

    Exactly the `commitments.list` / `commitments.search` rule: both bounds
    only when a work view and a work date are given, in `timezone` (UTC when
    omitted).
    """
    if work_view is None or work_date is None:
        return None, None
    return _work_window(
        work_date,
        timezone or "UTC",
        recent=work_view is CommitmentWorkView.RECENTLY_UPDATED,
    )


def _task_history_view(entry: TaskManagementHistoryEntry) -> TaskHistoryEntryView:
    """One mutation receipt, as `tasks.history` publishes it. No `client_context`."""
    return TaskHistoryEntryView(
        history_id=entry.history_id,
        task_id=entry.task_id,
        action=entry.action,
        actor=entry.actor,
        outcome=entry.outcome,
        before_version=entry.before_version,
        after_version=entry.after_version,
        occurred_at=entry.occurred_at,
        recorded_at=entry.recorded_at,
    )


def _commitment_view(
    commitment: Commitment,
    *,
    origin_evidence_capture_state: str | None = None,
    closure_evidence_capture_state: str | None = None,
) -> CommitmentView:
    return CommitmentView(
        commitment_id=commitment.commitment_id,
        direction=commitment.direction.value,
        state=commitment.state.value,
        counterparty_entity_id=commitment.counterparty_entity_id,
        title=commitment.summary,
        description=None,
        due_date=commitment.due_at.isoformat() if commitment.due_at is not None else None,
        created_at=commitment.created_at.isoformat(),
        updated_at=commitment.updated_at.isoformat(),
        version=commitment.version,
        evidence_state=commitment.evidence_state.value,
        origin_evidence_ref=commitment.origin_evidence_ref,
        closure_evidence_ref=commitment.closure_evidence_ref,
        accepted_by_review_decision_id=commitment.accepted_by_review_decision_id,
        closed_at=commitment.closed_at.isoformat() if commitment.closed_at is not None else None,
        origin_evidence_capture_state=origin_evidence_capture_state,
        closure_evidence_capture_state=closure_evidence_capture_state,
    )


def _commitment_list_entry(
    commitment: Commitment,
    *,
    origin_evidence_capture_state: str | None = None,
    closure_evidence_capture_state: str | None = None,
) -> CommitmentListEntry:
    return CommitmentListEntry(
        commitment_id=commitment.commitment_id,
        direction=commitment.direction.value,
        state=commitment.state.value,
        counterparty_entity_id=commitment.counterparty_entity_id,
        title=commitment.summary,
        description=None,
        due_date=commitment.due_at.isoformat() if commitment.due_at is not None else None,
        created_at=commitment.created_at.isoformat(),
        updated_at=commitment.updated_at.isoformat(),
        version=commitment.version,
        origin_evidence_capture_state=origin_evidence_capture_state,
        closure_evidence_capture_state=closure_evidence_capture_state,
    )


_COUNTERPARTY_OPTION_LIMIT: Final = 100


def _counterparty_projection(
    unit_of_work: UnitOfWork, principal_id: str, entity_id: str
) -> dict[str, str] | None:
    option = unit_of_work.commitments.counterparty(principal_id, entity_id)
    if option is None:
        return None
    return {"entity_id": option.entity_id, "display_name": option.display_name}


def _counterparty_options(
    unit_of_work: UnitOfWork, principal_id: str
) -> tuple[list[dict[str, str]], bool]:
    found = unit_of_work.commitments.list_counterparties(
        principal_id, limit=_COUNTERPARTY_OPTION_LIMIT + 1
    )
    truncated = len(found) > _COUNTERPARTY_OPTION_LIMIT
    return (
        [
            {"entity_id": option.entity_id, "display_name": option.display_name}
            for option in found[:_COUNTERPARTY_OPTION_LIMIT]
        ],
        truncated,
    )


def _commitment_public_view(
    unit_of_work: UnitOfWork,
    principal_id: str,
    commitment: Commitment,
    *,
    states: Mapping[str, str] | None = None,
) -> dict[str, object]:
    resolved = {} if states is None else states
    result = _commitment_view(
        commitment,
        origin_evidence_capture_state=_ref_state(resolved, commitment.origin_evidence_ref),
        closure_evidence_capture_state=_ref_state(resolved, commitment.closure_evidence_ref),
    ).to_canonical_dict()
    result["counterparty"] = _counterparty_projection(
        unit_of_work, principal_id, commitment.counterparty_entity_id
    )
    return result


def _commitment_public_list_entry(
    unit_of_work: UnitOfWork,
    principal_id: str,
    commitment: Commitment,
    *,
    states: Mapping[str, str] | None = None,
) -> dict[str, object]:
    resolved = {} if states is None else states
    result = _commitment_list_entry(
        commitment,
        origin_evidence_capture_state=_ref_state(resolved, commitment.origin_evidence_ref),
        closure_evidence_capture_state=_ref_state(resolved, commitment.closure_evidence_ref),
    ).to_canonical_dict()
    result["counterparty"] = _counterparty_projection(
        unit_of_work, principal_id, commitment.counterparty_entity_id
    )
    return result


def _normalise_bulk_mutations(
    raw_mutations: tuple[dict[str, object], ...],
) -> tuple[tuple[dict[str, object], ...], str]:
    """Strictly normalise the bounded bulk vocabulary and hash that exact shape."""
    normalised: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw in raw_mutations:
        kind = raw.get("kind")
        task_id = raw.get("task_id")
        expected_version = raw.get("expected_version")
        if kind not in {"update", "transition"} or not isinstance(task_id, str):
            raise InvalidRequestError(SafeDetail.MUTATIONS)
        try:
            validate_identifier(task_id, IdKind.TASK)
        except ValueError:
            raise InvalidRequestError(SafeDetail.MUTATIONS) from None
        if task_id in seen or type(expected_version) is not int or expected_version < 1:
            raise InvalidRequestError(SafeDetail.MUTATIONS)
        seen.add(task_id)
        if kind == "update":
            if set(raw) != {"kind", "task_id", "expected_version", "values", "clear_fields"}:
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            values = raw.get("values")
            clear_fields = raw.get("clear_fields")
            if not isinstance(values, dict) or not isinstance(clear_fields, (list, tuple)):
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            allowed = {
                "title",
                "description",
                "priority",
                "due_at",
                "scheduled_at",
                "deferred_until",
                "commitment_id",
                "role",
                "archived",
            }
            clearable = allowed - {"title", "archived"}
            if not set(values) <= allowed or any(
                not isinstance(item, str) or item not in clearable for item in clear_fields
            ):
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            if set(values) & set(clear_fields) or len(set(clear_fields)) != len(clear_fields):
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            converted: dict[str, object] = {}
            for name, value in values.items():
                if name == "title":
                    if not isinstance(value, str) or not value.strip():
                        raise InvalidRequestError(SafeDetail.MUTATIONS)
                    converted[name] = value.strip()
                elif name == "description":
                    if not isinstance(value, str):
                        raise InvalidRequestError(SafeDetail.MUTATIONS)
                    converted[name] = value
                elif name == "priority":
                    try:
                        converted[name] = TaskPriority(value).value
                    except (TypeError, ValueError):
                        raise InvalidRequestError(SafeDetail.MUTATIONS) from None
                elif name in {"due_at", "scheduled_at", "deferred_until"}:
                    if not isinstance(value, str):
                        raise InvalidRequestError(SafeDetail.MUTATIONS)
                    try:
                        moment = datetime.fromisoformat(value)
                    except ValueError:
                        raise InvalidRequestError(SafeDetail.MUTATIONS) from None
                    if moment.tzinfo is None or moment.utcoffset() is None:
                        raise InvalidRequestError(SafeDetail.MUTATIONS)
                    converted[name] = moment.isoformat()
                elif name == "commitment_id":
                    if not isinstance(value, str):
                        raise InvalidRequestError(SafeDetail.MUTATIONS)
                    try:
                        validate_identifier(value, IdKind.COMMITMENT)
                    except ValueError:
                        raise InvalidRequestError(SafeDetail.MUTATIONS) from None
                    converted[name] = value
                elif name == "role":
                    try:
                        converted[name] = TaskRole(value).value
                    except (TypeError, ValueError):
                        raise InvalidRequestError(SafeDetail.MUTATIONS) from None
                else:
                    if type(value) is not bool:
                        raise InvalidRequestError(SafeDetail.MUTATIONS)
                    converted[name] = value
            if not converted and not clear_fields:
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            normalised.append(
                {
                    "kind": kind,
                    "task_id": task_id,
                    "expected_version": expected_version,
                    "values": converted,
                    "clear_fields": sorted(clear_fields),
                }
            )
        else:
            allowed_keys = {
                "kind",
                "task_id",
                "expected_version",
                "to_state",
                "closure_evidence_ref",
            }
            if not set(raw) <= allowed_keys or "to_state" not in raw:
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            raw_to_state = raw["to_state"]
            if not isinstance(raw_to_state, str):
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            try:
                to_state = TaskLifecycleState(raw_to_state).value
            except (TypeError, ValueError):
                raise InvalidRequestError(SafeDetail.MUTATIONS) from None
            closure = raw.get("closure_evidence_ref")
            if closure is not None and (not isinstance(closure, str) or not closure.strip()):
                raise InvalidRequestError(SafeDetail.MUTATIONS)
            normalised.append(
                {
                    "kind": kind,
                    "task_id": task_id,
                    "expected_version": expected_version,
                    "to_state": to_state,
                    "closure_evidence_ref": closure,
                }
            )
    canonical = json.dumps(normalised, sort_keys=True, separators=(",", ":"))
    return tuple(normalised), hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: WP-RE-02: the Task fields `continuity.tasks.create` always materializes,
#: named as the `tasks.*` reads name them; the optional context fields are added
#: when present.
_CONTINUITY_TASK_CREATED_FIELDS: Final = (
    "acceptance_kind",
    "evidence_state",
    "lifecycle_state",
    "opened_at",
    "origin_kind",
    "title",
)


def _continuity_task_created_fields(task: ContinuityTask) -> tuple[str, ...]:
    optional = {
        "due_at": task.due_at,
        "project_id": task.project_id,
        "situation_id": task.situation_id,
    }
    present = tuple(name for name, value in optional.items() if value is not None)
    return tuple(sorted(_CONTINUITY_TASK_CREATED_FIELDS + present))


def _project_updatable_values(project: Project) -> dict[str, object]:
    """What `continuity.projects.update` compares.

    The version always advances, so an identical update still names `version`
    (G1-EM-010).
    """
    return {"description": project.description, "name": project.name, "state": project.state}


def _project_mutation_record_event(
    authorization: Authorization, before: Project | None, receipt: ProjectMutationReceipt
) -> RecordEventDraft:
    """The one event an APPLIED Project update or close stages (RE-AC-029/030)."""
    after = receipt.project
    if authorization.capability is Capability.CONTINUITY_PROJECTS_CLOSE:
        kind = RecordEventKind.STATE_CHANGED
        fields: tuple[str, ...] = ("closed_at", "state")
    else:
        if before is None or before.version != receipt.history.before_version:
            raise InternalError()
        was = _project_updatable_values(before)
        diff = tuple(
            name for name, value in _project_updatable_values(after).items() if was[name] != value
        )
        kind = RecordEventKind.STATE_CHANGED if diff == ("state",) else RecordEventKind.UPDATED
        fields = tuple(sorted((*diff, "version")))
    return RecordEventDraft.issue(
        principal_id=authorization.principal.principal_id,
        record_family=RecordEventFamily.PROJECT,
        record_id=after.project_id,
        event_kind=kind,
        record_version=after.version,
        changed_fields=fields,
        source_capability=authorization.capability.value,
        actor_class=TASK_ACTOR_CLASSES[receipt.history.actor],
        classification=NON_MEMORY_CLASSIFICATION,
        occurred_at=receipt.history.occurred_at,
        source_receipt_id=receipt.history.history_id,
        correlation_id=authorization.correlation_id,
    )


def _constraint_event_origin(authorization: Authorization) -> RecordEventOrigin:
    """WP-RE-03: the request's exact capability and correlation, for U4's events."""
    return RecordEventOrigin(authorization.capability.value, authorization.correlation_id)


def _bulk_candidate(
    task: TaskManagementTask, mutation: dict[str, object], *, now: datetime
) -> TaskManagementTask:
    """Apply one already-normalised bulk item in memory."""
    if mutation["kind"] == "update":
        values = cast(dict[str, object], mutation["values"])
        replacements: dict[str, object] = {}
        for name, value in values.items():
            if name in {"due_at", "scheduled_at", "deferred_until"}:
                replacements[name] = datetime.fromisoformat(str(value))
            elif name == "priority":
                replacements[name] = TaskPriority(str(value))
            elif name == "role":
                replacements[name] = TaskRole(str(value))
            elif name == "archived":
                replacements["archived_at"] = (
                    (task.archived_at if task.archived_at is not None else now) if value else None
                )
            else:
                replacements[name] = value
        replacements.update(dict.fromkeys(cast(list[str], mutation["clear_fields"])))
        if replacements.get("commitment_id", task.commitment_id) is None:
            replacements["role"] = None
        proposed = replace(task, **replacements)  # type: ignore[arg-type]
    else:
        to_state = TaskLifecycleState(str(mutation["to_state"]))
        unchanged = task.lifecycle_state is to_state
        if task.lifecycle_state in TERMINAL_TASK_LIFECYCLE_STATES and not unchanged:
            raise InvalidRequestError(SafeDetail.MUTATIONS)
        closure = mutation.get("closure_evidence_ref")
        if to_state in TERMINAL_TASK_LIFECYCLE_STATES and not unchanged:
            if not isinstance(closure, str) or not closure.strip():
                raise InvalidRequestError(SafeDetail.INVALID_EVIDENCE_REFERENCE)
            proposed = replace(
                task,
                lifecycle_state=to_state,
                closed_at=now,
                closure_evidence_ref=closure,
            )
        else:
            proposed = replace(task, lifecycle_state=to_state)
    if proposed == task:
        return task
    return replace(proposed, version=task.version + 1, updated_at=now)


def _task_commitment_state(
    task: TaskManagementTask | None,
    *,
    values: dict[str, object],
    clear_fields: frozenset[str] = frozenset(),
) -> tuple[str | None, TaskRole | None]:
    """Resolve the final Task link/role shape before any write is attempted."""
    commitment_id = None if task is None else task.commitment_id
    role = None if task is None else task.role
    if "commitment_id" in clear_fields:
        commitment_id = None
    elif "commitment_id" in values:
        commitment_id = cast(str, values["commitment_id"])
    if "role" in clear_fields:
        role = None
    elif "role" in values:
        raw_role = values["role"]
        role = raw_role if isinstance(raw_role, TaskRole) else TaskRole(str(raw_role))
    if commitment_id is None:
        # Clearing a link clears its dependent role atomically.
        role = None if "commitment_id" in clear_fields else role
    return commitment_id, role


def _validate_task_commitment_state(
    unit_of_work: UnitOfWork,
    principal_id: str,
    commitment_id: str | None,
    role: TaskRole | None,
) -> None:
    """Validate the shared same-Principal Commitment/link invariant."""
    if role is TaskRole.FOLLOW_UP and commitment_id is None:
        raise InvalidRequestError(SafeDetail.SELECTOR)
    if (
        commitment_id is not None
        and unit_of_work.commitments.get(principal_id, commitment_id) is None
    ):
        # The Principal-qualified lookup deliberately collapses foreign and
        # absent Commitments into the same safe result.
        raise NotFoundError(SafeDetail.COMMITMENT_ID)


def _commitment_history_view(
    entry: CommitmentHistoryEntry,
    *,
    origin_evidence_capture_state: str | None = None,
    closure_evidence_capture_state: str | None = None,
) -> CommitmentHistoryEntryView:
    return CommitmentHistoryEntryView(
        history_id=entry.history_id,
        commitment_id=entry.commitment_id,
        action=entry.action.value,
        actor=entry.actor.value,
        outcome=entry.outcome.value,
        before_version=entry.before_version,
        after_version=entry.after_version,
        occurred_at=entry.occurred_at.isoformat(),
        recorded_at=entry.recorded_at.isoformat(),
        origin_evidence_capture_state=origin_evidence_capture_state,
        closure_evidence_capture_state=closure_evidence_capture_state,
    )


@contextmanager
def _translated() -> Iterator[None]:
    """Run a block, converting a port or provider failure into a public error.

    The `raise` is outside the `except` block, which is the same discipline the
    persistence and provider layers apply: `raise … from None` clears
    `__cause__` and leaves the original in `__context__`, where a rendered
    traceback would show whatever it carried. Leaving the handler first is what
    actually empties it.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except PortError as error:
        failure = _port_failure(error)
    except ProviderError as error:
        failure = _provider_failure(error)
    if failure is not None:
        raise failure


@contextmanager
def _managed_translated() -> Iterator[None]:
    """Run a managed-document call, classifying what WP-27's plane refuses.

    Inside `_translated`, deliberately, so this sees a `PortError` before that
    one turns it into the enrollment-shaped `not_found` every other capability
    wants. `UnknownScopeError` from the managed plane means "no such document in
    this partition", and reporting `enrollment_id` for it would name a field the
    request does not have.

    Three refusals, three public codes, and none of them is invented here: a
    stale expectation and a bound idempotency key are both `conflict` because
    the request contradicts state that already exists, and a document that
    exceeds a domain bound or carries nothing is `invalid_request`. **This is
    classification, not decision** — every one of these was raised by WP-27's
    domain or repository, and nothing in this layer decides whether a write is
    permitted.

    A refusal from the *byte store* is not here. `ManagedByteStore` declares no
    exception vocabulary — `ManagedStoreError` is an infrastructure class the
    application may not import — so a store failure reaches
    `invoke`'s terminal catch and answers `internal_error`. That is honest for
    what those failures are (a full device, a lost root, an object that already
    exists) and is recorded as a limit rather than papered over with a guess.

    The `raise` is outside the handlers, as everywhere else here: the domain
    errors carry titles and identifiers in their messages and leaving the
    handler first is what actually clears `__context__`.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except UnknownScopeError:
        failure = NotFoundError(SafeDetail.DOCUMENT_ID)
    except StaleExpectedVersionError:
        failure = ConflictError(SafeDetail.EXPECTED_VERSION_NUMBER)
    except ManagedDocumentConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    except UnmanageableTitleError:
        failure = InvalidRequestError(SafeDetail.TITLE)
    except MediaTypeNotManagedError:
        failure = InvalidRequestError(SafeDetail.MEDIA_TYPE)
    except ManagedDocumentError:
        # `EmptyDocumentError` and `ManagedDocumentBoundsError`, and any sibling
        # a later revision of the domain adds. Named as the base rather than as
        # two leaves so a new bound is refused as a bad request rather than
        # escaping as `internal_error`.
        failure = InvalidRequestError(SafeDetail.CONTENT)
    if failure is not None:
        raise failure


@contextmanager
def _entity_translated() -> Iterator[None]:
    """Classify what the entity plane's paged reads refuse.

    Inside `_translated`, for the same reason `_managed_translated` is: that one
    turns every `UnknownScopeError` into the enrollment-shaped `not_found` most
    capabilities want, and **this plane has no enrollments at all**. An entity
    carries no enrollment a scope could be compared against, which is the whole
    argument for its unenrolled trust basis — so answering `not_found` naming
    `enrollment_id` names a field the request does not have and the plane does
    not model.

    The three paged reads raise `UnknownScopeError` for exactly one reason: a
    cursor that names a record this Principal cannot read. `cursor` is
    therefore what the answer names, and it is the same field the command
    already names when the cursor is *malformed* — so a caller sees one field
    for one problem, differing only in whether the request was badly formed or
    the position was not theirs.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except UnknownScopeError:
        failure = NotFoundError(SafeDetail.CURSOR)
    if failure is not None:
        raise failure


@contextmanager
def _entity_authoring_translated() -> Iterator[None]:
    """Classify what the entity plane's governed writes refuse (WP-RI-A-02).

    Inside `_translated`, for the reason `_entity_translated` is: an
    `UnknownScopeError` from this plane means "no such entity, identifier or
    alias in this partition", and reporting `enrollment_id` for it would name a
    field the request does not have and the plane does not model.

    **Eight refusals, eight tokens, and the tokens are the contract's own.** The
    public code alone cannot separate them -- a stale version, a spent
    idempotency key, a duplicated fact and an address two entities claim are all
    `conflict`, and a caller told only `conflict` has to guess which of four
    different next actions applies. So each carries the stable code the
    completion contract fixes, on the existing `safe_details` mechanism rather
    than as a new `ErrorCode` member.

    **`UnsettledBindingError` is `unavailable`, not `conflict`, and that is the
    distinction this block exists for.** Both it and `ConflictedIdentifierError`
    reach here as `ValueError` subclasses raised by the same method, differing
    until now only by message. One is permanent -- an address that belongs to
    somebody else, which no retry will free -- and the other is a bounded
    retry-exhaustion against a concurrent retirement, where the address may
    already be free. A caller told `conflict` for the second abandons a write
    that would have succeeded; `unavailable` carries retry guidance and says so.

    `NormalizationError` is `invalid_request` and names the field it arrived in:
    a value that cannot be normalized is a value the caller can correct, and it
    is refused before any row is read rather than stored in a form the
    resolver's equality predicate could never match.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except UnknownScopeError:
        failure = NotFoundError(SafeDetail.ENTITY_ID)
    except StaleEntityVersionError:
        failure = ConflictError(SafeDetail.STALE_VERSION)
    except EntityIdempotencyConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_CONFLICT)
    except ConflictedIdentifierError:
        failure = ConflictError(SafeDetail.CONFLICTED_IDENTIFIER)
    except UnsettledBindingError:
        failure = UnavailableError(SafeDetail.CONCURRENT_RETIREMENT)
    except HistoricalEntityError:
        failure = ConflictError(SafeDetail.HISTORICAL_ENTITY)
    except AmbiguousEntityError:
        failure = AmbiguousRequestError(SafeDetail.AMBIGUOUS_IDENTITY)
    except DuplicateEntityFactError:
        failure = ConflictError(SafeDetail.DUPLICATE_FACT)
    except EntityEvidenceError:
        failure = InvalidRequestError(SafeDetail.EVIDENCE_INVALID)
    except CaptureWithdrawnError:
        failure = DeniedError(SafeDetail.CAPTURE_WITHDRAWN)
    except NormalizationError:
        failure = InvalidRequestError(SafeDetail.DISPLAY_VALUE)
    if failure is not None:
        raise failure


@contextmanager
def _directed_translated() -> Iterator[None]:
    """Classify what the entity plane's directed writes refuse.

    Five refusals, four public codes, and none of them is decided here. A stale
    expectation -- of the record's own version or of an endpoint's -- is
    `conflict`, because the caller read something and the world moved. A
    duplicate active semantic key is `conflict` for the same reason and names
    the record family rather than the row, because naming the existing row would
    disclose an identifier the request did not ask for. A merged-away endpoint is
    `conflict` and names the field, so a caller learns *that* it must retarget
    without the message carrying an identifier. Anything else this vocabulary
    raises is a malformed request.

    **The three stale cases share `EXPECTED_VERSION` deliberately.** A caller
    that could tell "your assignment is stale" from "the scope entity is stale"
    would learn, from a refusal, that the scope entity exists -- and it is the
    one endpoint a caller may name without having read it. The detail names the
    field the caller supplied and not which of them was wrong.

    **`UnknownScopeError` is caught here rather than left to
    `_entity_translated`.** That one answers `not_found` naming `cursor`, which
    is right for the three paged reads it was written for and names a field a
    write does not have. A directed write reaches it for three different reasons
    -- an entity, an assignment or edge, or a cited observation outside this
    partition -- and all three answer `not_found` naming `subject`: absent and
    foreign are one answer, and *which* named thing was unreachable is itself
    something a caller could subtract to learn what another Principal holds.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except UnknownScopeError:
        failure = NotFoundError(SafeDetail.SUBJECT)
    except CaptureWithdrawnError:
        failure = DeniedError(SafeDetail.CAPTURE_WITHDRAWN)
    except StaleDirectedVersionError:
        failure = ConflictError(SafeDetail.EXPECTED_VERSION)
    except DuplicateDirectedFactError:
        failure = ConflictError(SafeDetail.SUBJECT)
    except MergedEndpointError:
        failure = ConflictError(SafeDetail.ENTITY_ID)
    except DirectedWriteError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    if failure is not None:
        raise failure


@contextmanager
def _record_family_translated() -> Iterator[None]:
    """The one refusal `RI-ENT-WP-11`'s writes add to the directed vocabulary.

    Stacked *inside* `_directed_translated`. The five
    record families raise `UnknownScopeError` for a row outside this partition
    and `StaleDirectedVersionError` for a version that moved, from the same
    `_refuse_stale_or_absent` the directed writes reach -- so absent-or-foreign
    is `not_found` naming `subject` and a stale expectation is `conflict` naming
    `expected_version`, in one place rather than two that could drift apart.

    What is new is the ledger write. `EntityRecordFamilyService` holds no
    idempotency key, so the key is arbitrated by
    `record_mutation_event`, whose refusal for a key held against a *different*
    request is `EntityMutationConflictError` rather than the
    `DirectedWriteError` the directed plane's own writer raises. Both are the
    same fact about the same table and both answer `conflict` naming
    `idempotency_key`: a caller told anything else would refresh the wrong thing.

    **Not shared with `_entity_governance_translated`, which already classifies
    `EntityMutationConflictError` the same way.** That contextmanager catches
    seven further refusals belonging to the observation, resolution and proposal
    surfaces -- `QuarantinedObservationError`, `ResolutionNotPermittedError`,
    `ProposalPayloadError` and their neighbours -- none of which these writes can
    raise, and stacking it here would put this plane behind a translator whose
    next clause is about a plane it does not touch.

    **What this deliberately does not catch for the first three families: the
    driver's own `IntegrityError` from a family's active partial unique.** A
    name, address or communication-method correction whose successor collides
    with a third active row of the same type and normalized value surfaces that
    today, untranslated, exactly as `EntityRecordFamilyService`'s own
    docstrings say it does out of `record_name`. It is not caught here
    because it cannot be: the application layer holds no `sqlalchemy`, so the
    only place to classify a constraint violation is the persistence adapter --
    those three families' inserts are `RI-ENT-WP-08`'s and remain under that
    package's disclosed limitation.

    **Participation uniqueness is the exception this package classifies.** The
    adapter translates a violation of
    `an_active_project_participation_is_unique_per_project_and_role` into
    `DuplicateDirectedFactError`, and this translator answers `conflict`
    naming `subject`. The NULL `role_code` hole in that index is pre-existing
    and is not closed here. The one violation `RI-ENT-WP-11` itself introduces
    -- two writers racing for one idempotency key -- *is* classified, by
    `SqlEntityRepository.record_mutation_event`'s
    `_duplicate_translated(_MUTATION_KEY_UNIQUE)`, and arrives here as the
    `DirectedWriteError` the clause above already answers.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except EntityMutationConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    except DuplicateDirectedFactError:
        failure = ConflictError(SafeDetail.SUBJECT)
    if failure is not None:
        raise failure


def _named_values(supplied: tuple[dict[str, str], ...], kind_field: str) -> tuple[NamedValue, ...]:
    """The create command's alias and identifier objects as the use case takes them."""
    return tuple(
        NamedValue(kind=item[kind_field], value=item["display_value"]) for item in supplied
    )


def _lifecycle_identifier_view(identifier: ExternalIdentifier) -> dict[str, object]:
    """One binding as `entities.identifiers.list` discloses it.

    Wider than `_identifier_view`, which is the *context card's* shape: this read
    exists so a caller can drive `retire` and `supersede`, and both of those need
    the binding's own version and its state. A listing that withheld either would
    publish a lifecycle a caller could see and not act on.
    """
    return {
        **_identifier_view(identifier),
        "state": identifier.state.value,
        "version": identifier.version,
        "retired_at": _moment_or_none(identifier.retired_at),
        "updated_at": _moment_or_none(identifier.updated_at),
        "superseded_by_identifier_id": identifier.superseded_by_identifier_id,
    }


def _lifecycle_alias_view(alias: EntityAlias) -> dict[str, object]:
    """One recorded name form as `entities.aliases.list` discloses it."""
    return {
        **_alias_view(alias),
        "state": alias.state.value,
        "version": alias.version,
        "retired_at": _moment_or_none(alias.retired_at),
        "updated_at": _moment_or_none(alias.updated_at),
        "superseded_by_alias_id": alias.superseded_by_alias_id,
    }


@contextmanager
def _entity_governance_translated() -> Iterator[None]:
    """Classify what the governed half of the entity plane refuses.

    The contract fixes eight stable problems for this surface, and every one of
    them is expressed as an existing `ErrorCode` plus a `safe_details` token
    rather than as a new code. A twelfth `ErrorCode` member would make every
    reader that switches on the eleven wrong about a plane it has never heard
    of; the token says which rule refused and the code says what class of
    failure it is, which is the division `safe_details` exists for.

    * `ambiguous_identity` -> `ambiguous_request`. It is the one refusal whose
      honest guidance is `after_explicit_choice`: somebody has to say which.
    * `conflicted_identifier`, `historical_entity`, `review_required`,
      `stale_version` and `idempotency_conflict` -> `conflict`. Each is a
      disagreement with state the caller did not see, and `after_refresh` is
      what a caller should actually do about all five.
    * `evidence_invalid` -> `invalid_request`. The request contradicts itself
      or names evidence that does not support what it asked for, and correcting
      it is the caller's own move.
    * `quarantined` -> `quarantined`, which already exists and already carries
      `operator_review`.

    A stale resolution version is reported as `expected_resolution_version` and
    not as `expected_version`: the two are different fields on this surface -- a
    mention carries a resolution version and an entity carries an aggregate one
    -- and a caller told the wrong one would refresh the wrong record.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except StaleResolutionVersionError:
        failure = ConflictError(SafeDetail.EXPECTED_RESOLUTION_VERSION)
    except EntityMutationConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    except QuarantinedObservationError:
        failure = QuarantinedError(SafeDetail.OBSERVATION_ID)
    except UnknownObservationError:
        failure = NotFoundError(SafeDetail.OBSERVATION_ID)
    except UnknownEntityError:
        failure = NotFoundError(SafeDetail.ENTITY_ID)
    except ResolutionNotPermittedError as refused:
        failure = _resolution_refusal(refused)
    except ObservationTimeError:
        failure = InvalidRequestError(SafeDetail.OBSERVED_AT)
    except ObservationAuthorityError:
        failure = InvalidRequestError(SafeDetail.OBSERVATION_AUTHORITY)
    except CaptureWithdrawnError:
        failure = DeniedError(SafeDetail.CAPTURE_WITHDRAWN)
    except ProposalPayloadError:
        # `WP-RI-B-05`. A payload that names a field its kind's command does not
        # take, omits one the kind requires, carries a server-owned name, or
        # proposes a status a caller may not ask for. Every one of those is the
        # caller's own move to correct, so `invalid_request` and not `conflict`
        # -- and the token is `payload` rather than the offending field, because
        # a token per admitted name would restate seventeen schemas in
        # `SafeDetail` and would tell a caller which of its fields the *schema*
        # objected to, which is the one thing a closed vocabulary must not do.
        failure = InvalidRequestError(SafeDetail.PAYLOAD)
    if failure is not None:
        raise failure


#: Which `safe_details` token each resolution refusal names, and which error
#: class carries it. Two mappings rather than one of callables, because a
#: callable table reads as dispatch and this is a translation: the token the
#: domain raised is the token the caller is told, and the class is what decides
#: the status and the retry guidance.
_RESOLUTION_DETAILS: Final[Mapping[str, SafeDetail]] = MappingProxyType(
    {
        "ambiguous_identity": SafeDetail.AMBIGUOUS_IDENTITY,
        "conflicted_identifier": SafeDetail.CONFLICTED_IDENTIFIER,
        "historical_entity": SafeDetail.HISTORICAL_ENTITY,
        "review_required": SafeDetail.REVIEW_REQUIRED,
        "stale_version": SafeDetail.EXPECTED_VERSION,
        "evidence_invalid": SafeDetail.EVIDENCE_INVALID,
    }
)

#: Which of the six are a disagreement with state rather than a malformed
#: request. `ambiguous_identity` is neither and is handled first: it is the one
#: refusal whose honest guidance is "somebody has to say which".
_RESOLUTION_CONFLICTS: Final[frozenset[str]] = frozenset(
    {"conflicted_identifier", "historical_entity", "review_required", "stale_version"}
)


def _resolution_refusal(refused: ResolutionNotPermittedError) -> ApplicationError:
    """The public error one resolution refusal is, derived from its own token.

    An unrecognised token is `invalid_request` rather than an assertion: a
    refusal is already the unhappy path, and a translation table that raised on
    an unfamiliar entry would turn a refusal the caller could act on into an
    `internal_error` they cannot.
    """
    detail = _RESOLUTION_DETAILS.get(refused.detail, SafeDetail.EVIDENCE_INVALID)
    if refused.detail == "ambiguous_identity":
        return AmbiguousRequestError(detail)
    if refused.detail in _RESOLUTION_CONFLICTS:
        return ConflictError(detail)
    return InvalidRequestError(detail)


@contextmanager
def _work_cursor_translated() -> Iterator[None]:
    """Collapse absent and foreign Work anchors into one safe cursor conflict."""
    failure: ApplicationError | None = None
    try:
        yield
    except WorkCursorError:
        failure = ConflictError(SafeDetail.CURSOR)
    if failure is not None:
        raise failure


#: What a managed-document answer's trust rests on. `principal_partition`
#: because every statement under it carries the authenticated partition, and
#: `product_managed_custody` because the bytes are the product's own — written
#: into the designated managed root by this product and never read from a source
#: system. Not `user_authored`: a managed document is not an ADR-003 record.
_MANAGED_TRUST_BASIS: Final = ("principal_partition", "product_managed_custody")


#: What a task-read answer's trust rests on (WP-TM-03). `principal_partition`
#: because every `TaskManagementRepository` read method filters by the
#: authenticated caller's partition, the same basis `_CONTINUITY_TRUST_BASIS`
#: names for the two-state model's own rows. Not `accepted_continuity`: a task
#: carries no `evidence_state` gate the way `_CONTINUITY_TRUST_BASIS`'s second
#: basis names — WP-TM-01's `Task` does carry `evidence_state`, but nothing in
#: this package's four reads filters on it, so naming that basis here would
#: claim a guarantee this plane does not make.
def _entity_view(entity: Entity) -> dict[str, object]:
    """One entity as the wire sees it.

    `canonical_name` is included alongside `display_name` because resolution
    matches on it: a caller debugging why a reference did not resolve needs the
    form that was compared, not only the form that is shown.
    """
    return {
        "entity_id": entity.entity_id,
        "entity_type": entity.entity_type.value,
        "canonical_name": entity.canonical_name,
        "display_name": entity.display_name,
        "status": entity.status.value,
        "created_at": format_rfc3339(entity.created_at),
        "updated_at": format_rfc3339(entity.updated_at),
        "version": entity.version,
        "superseded_by_entity_id": entity.superseded_by_entity_id,
    }


def _entity_summary_view(summary: EntitySummary) -> dict[str, object]:
    """One browse row, with the two disambiguators `RI-AC-038` asked for.

    **The five original keys keep their names and their meanings**, because
    this is the single choke point every `entities.search` response passes
    through and renaming one here would break every caller at once. The two
    additions are `EntitySummary`'s own bounded collections, rendered as lists
    because JSON has no tuple; an entity with no current affiliation and no
    current project answers with two empty lists, which is a fact about that
    entity rather than a truncation, so nothing is disclosed about it.

    `tests/contract/test_entity_search_disambiguators.py` holds that
    compatibility claim as a test rather than as this paragraph.
    """
    return {
        "entity_id": summary.entity_id,
        "entity_type": summary.entity_type.value,
        "canonical_name": summary.canonical_name,
        "display_name": summary.display_name,
        "status": summary.status.value,
        "affiliated_organizations": list(summary.affiliated_organizations),
        "project_roles": list(summary.project_roles),
    }


def _alias_view(alias: EntityAlias) -> dict[str, object]:
    return {
        "alias_id": alias.alias_id,
        "alias_type": alias.alias_type.value,
        "display_value": alias.display_value,
        "effective_from": _moment_or_none(alias.effective_from),
        "effective_to": _moment_or_none(alias.effective_to),
    }


def _identifier_view(identifier: ExternalIdentifier) -> dict[str, object]:
    """One external identifier, as recorded.

    The value is the Principal's own record of their own contact, returned to
    the Principal who holds it, so it is not withheld here. It is withheld from
    *logs*, which is where `AGENTS.md` section 5 places the rule.
    """
    return {
        "identifier_id": identifier.identifier_id,
        "namespace": identifier.namespace.value,
        "display_value": identifier.display_value,
        "verified": identifier.verified,
        "effective_from": _moment_or_none(identifier.effective_from),
        "effective_to": _moment_or_none(identifier.effective_to),
    }


def _assignment_view(assignment: Assignment, at: datetime | None = None) -> dict[str, object]:
    """One assignment as the wire sees it, labelled current or historical.

    **`is_current` is computed here rather than left to the reader.** The raw
    columns are all present, so a caller could derive it — and that is the
    problem. Currency on this plane is one rule (`is_in_force`, plus the status
    the assignment plane uses to say a row is over), and it is the rule the
    resolver applies when deciding whether an assignment may corroborate an
    identity. A surface that separates "current" from "historical" by
    re-implementing that rule would be a second business logic plane, which
    `RI-I-012` forbids, and the two would diverge at exactly the boundaries this
    campaign has already got wrong twice.

    `None` when the caller supplies no moment: a listing that is not asked
    "as of when" does not get an answer invented for it.
    """
    is_current: bool | None = None
    if at is not None:
        is_current = assignment.state.value == ACTIVE_ASSIGNMENT_STATUS and is_in_force(
            assignment.effective_from, assignment.effective_to, at
        )
    return {
        "assignment_id": assignment.assignment_id,
        # `entity_id` and `version` are here for the reason `_relationship_view`
        # carries `from_entity_id` and `version`: a read that a write is expected
        # to follow has to hand back both halves of what the write needs, and a
        # caller that had to fetch the version separately would be reading a
        # second time and revising against the older of the two answers.
        "entity_id": assignment.entity_id,
        "assignment_type": assignment.assignment_type.value,
        "scope_entity_id": assignment.scope_entity_id,
        "role": assignment.role,
        "discipline": assignment.discipline,
        "responsibility_class": assignment.responsibility_class,
        "status": assignment.state.value,
        "is_current": is_current,
        "effective_from": _moment_or_none(assignment.effective_from),
        "effective_to": _moment_or_none(assignment.effective_to),
        "version": assignment.version,
    }


def _relationship_view(edge: EntityRelationship, at: datetime | None = None) -> dict[str, object]:
    """One edge as the wire sees it, labelled current or historical.

    The same rule as `_assignment_view`, for the same reason, spelled with the
    edge plane's own liveness column (`state`) instead of the assignment plane's
    (`status`). The resolver treats an edge whose state says it ended as unable
    to corroborate; a surface that showed it as a live relationship would
    disagree with the answer `entities.resolve` gives about the same row.
    """
    is_current: bool | None = None
    if at is not None:
        is_current = edge.state.value == ACTIVE_RELATIONSHIP_STATE and is_in_force(
            edge.effective_from, edge.effective_to, at
        )
    return {
        "relationship_id": edge.relationship_id,
        "is_current": is_current,
        "from_entity_id": edge.from_entity_id,
        "relationship_type": edge.relationship_type.value,
        "to_entity_id": edge.to_entity_id,
        "scope_entity_id": edge.scope_entity_id,
        "state": edge.state.value,
        "effective_from": _moment_or_none(edge.effective_from),
        "effective_to": _moment_or_none(edge.effective_to),
        "version": edge.version,
    }


def _graph_projection_id(entity_id: str, assignment_id: str | None = None) -> str:
    """A deterministic renderer key. Not identity; not canonical."""
    if assignment_id is None:
        return f"gprj_{entity_id}"
    return f"gprj_{entity_id}_{assignment_id}"


def _bounded_graph_edges(
    assignments: tuple[Assignment, ...],
    relationships: tuple[EntityRelationship, ...],
    page_size: int,
) -> tuple[list[Assignment | EntityRelationship], bool]:
    """The unified `edge_id` stream, sliced to `page_size`, plus overflow."""
    merged: list[Assignment | EntityRelationship] = sorted(
        (*assignments, *relationships),
        key=lambda item: (
            item.assignment_id if isinstance(item, Assignment) else item.relationship_id
        ),
    )
    return merged[:page_size], len(merged) > page_size


def _graph_edge_id(item: Assignment | EntityRelationship) -> str:
    return item.assignment_id if isinstance(item, Assignment) else item.relationship_id


def _graph_node(entity: Entity, projection_id: str) -> dict[str, object]:
    return {
        "entity_id": entity.entity_id,
        "projection_id": projection_id,
        "entity_type": entity.entity_type.value,
        "display_label": entity.display_name,
        "status": entity.status.value,
        "superseded_by_entity_id": entity.superseded_by_entity_id,
    }


def _graph_view(
    *,
    entities: tuple[Entity, ...],
    page: list[Assignment | EntityRelationship],
    seed_ids: frozenset[str],
    at: datetime | None,
) -> dict[str, object]:
    """Nodes and edges for one graph page. `people_path` is omitted on purpose."""
    by_id = {entity.entity_id: entity for entity in entities}
    nodes: dict[str, dict[str, object]] = {}
    edges: list[dict[str, object]] = []

    def add_node(entity_id: str, projection_id: str) -> None:
        entity = by_id.get(entity_id)
        if entity is None or projection_id in nodes:
            return
        nodes[projection_id] = _graph_node(entity, projection_id)

    for seed in sorted(seed_ids):
        add_node(seed, _graph_projection_id(seed))
    for item in page:
        if isinstance(item, Assignment):
            if item.scope_entity_id is None:
                continue
            framed = _graph_projection_id(item.entity_id, item.assignment_id)
            add_node(item.entity_id, framed)
            scope_proj = None
            if item.scope_entity_id is not None:
                scope_proj = _graph_projection_id(item.scope_entity_id)
                add_node(item.scope_entity_id, scope_proj)
            viewed = _assignment_view(item, at)
            edges.append(
                {
                    "edge_kind": "assignment",
                    "edge_id": item.assignment_id,
                    "type": viewed["assignment_type"],
                    "from_entity_id": item.entity_id,
                    "to_entity_id": item.scope_entity_id,
                    "from_projection_id": framed,
                    "to_projection_id": scope_proj,
                    "scope_entity_id": item.scope_entity_id,
                    "is_current": viewed["is_current"],
                    "status": viewed["status"],
                    "version": viewed["version"],
                }
            )
            continue
        from_proj = _graph_projection_id(item.from_entity_id)
        to_proj = _graph_projection_id(item.to_entity_id)
        add_node(item.from_entity_id, from_proj)
        add_node(item.to_entity_id, to_proj)
        viewed = _relationship_view(item, at)
        edges.append(
            {
                "edge_kind": "relationship",
                "edge_id": item.relationship_id,
                "type": viewed["relationship_type"],
                "from_entity_id": item.from_entity_id,
                "to_entity_id": item.to_entity_id,
                "from_projection_id": from_proj,
                "to_projection_id": to_proj,
                "scope_entity_id": item.scope_entity_id,
                "is_current": viewed["is_current"],
                "state": viewed["state"],
                "version": viewed["version"],
            }
        )
    edges.sort(key=lambda row: str(row["edge_id"]))
    return {
        "nodes": [nodes[key] for key in sorted(nodes)],
        "edges": edges,
    }


def _resolution_view(answer: EntityResolution) -> dict[str, object]:
    """One resolution as the wire sees it.

    `entity_id` is present and `null` on every unresolved answer rather than
    absent, so a caller that reads it without reading `outcome` gets `null`
    rather than a key error and a retry -- the field is the derived property, so
    there is no arrangement of this payload in which an ambiguous answer carries
    an identifier.
    """
    return {
        "outcome": answer.outcome.value,
        "entity_id": answer.resolved_entity_id,
        "candidates": [
            {
                "entity_id": candidate.entity_id,
                "entity_type": candidate.entity_type.value,
                "display_name": candidate.display_name,
                "status": candidate.status.value,
                "superseded_by_entity_id": candidate.superseded_by_entity_id,
                "matched_on": [item.basis.value for item in candidate.evidence],
                "signals": [signal.value for signal in candidate.signals],
            }
            for candidate in answer.candidates
        ],
        "warnings": [warning.value for warning in answer.warnings],
        "candidates_were_truncated": answer.candidates_were_truncated,
    }


def _context_card_view(
    card: EntityContextCard, *, lifecycle_states: Mapping[str, str] | None = None
) -> dict[str, object]:
    """One context card as the wire sees it.

    `coverage` and `limitations` come before the records in reading order for the
    reason `RI-AC-013` gives: coverage, freshness and exclusions belong *before*
    synthesis, not appended after it where a reader has already drawn a
    conclusion. `memories` is the collection that reason was written for: the
    limitation naming a withheld or unread memory plane is above the list it
    qualifies, not below it.

    **A memory summary carries its statement, and an observation does not carry
    its observed value.** The two look like the same decision made differently
    and are not. An observation's value is a name or an address lifted out of
    somebody else's mail, and the card is a summary rather than the evidence --
    `entities.get` on the source object is where that text lives. A memory has no
    evidence behind it to point at: under ADR-003 the committed statement *is*
    the record, the Principal wrote it themselves about a person they chose, and
    a summary of it with the sentence removed would be a list of the fact that
    they had written something. What the card does not carry is the restricted
    memory, and it cannot: `summaries_for_context` never returns one and
    `ContextCardMemory` refuses to hold one.

    Every summary field is read off whichever half owns it -- `pinned` and the
    kind from the aggregate, the statement and its authority, classification and
    applicability window from the version in force -- rather than from a copy
    kept in step by hand.
    """
    return {
        "entity": _entity_view(card.entity),
        "assembled_at": format_rfc3339(card.assembled_at),
        "coverage": [
            {
                "source_id": entry.source_id,
                "observation_count": entry.observation_count,
                "most_recent_observation_at": format_rfc3339(entry.most_recent_observation_at),
            }
            for entry in card.coverage
        ],
        "most_recent_observation_at": _moment_or_none(card.most_recent_observation_at),
        "limitations": [limitation.value for limitation in card.limitations],
        "is_complete": card.is_complete,
        "aliases": [_alias_view(alias) for alias in card.aliases],
        "identifiers": [_identifier_view(item) for item in card.identifiers],
        "assignments": [_assignment_view(item, card.assembled_at) for item in card.assignments],
        "relationships": [
            _relationship_view(edge, card.assembled_at) for edge in card.relationships
        ],
        "observations": [
            _with_product_owned_lifecycle(_observation_view(item), item, lifecycle_states or {})
            for item in card.observations
        ],
        "memories": [
            {
                "memory_id": held.memory.memory_id,
                "kind": held.memory.memory_kind.value,
                "statement": held.current_version.statement,
                "authority": held.current_version.authority.value,
                "classification": held.current_version.classification.value,
                "pinned": held.memory.pinned,
                "effective_from": _moment_or_none(held.current_version.effective_from),
                "effective_to": _moment_or_none(held.current_version.effective_to),
                "recorded_at": format_rfc3339(held.current_version.recorded_at),
            }
            for held in card.memories
        ],
    }


def _product_owned_capture_id(observation: EntityObservation) -> str | None:
    """The capture root a product-owned observation points at, or None."""
    if origin_of(observation.source_id) is not ObservationOrigin.PRODUCT_OWNED_CAPTURE:
        return None
    try:
        kind, suffix = parse_identifier(observation.source_object_id)
    except InvalidIdentifierError:
        return None
    if kind is not IdKind.SOURCE_OBJECT:
        return None
    return make_identifier(IdKind.CAPTURE, suffix)


def _observation_lifecycle_states(
    unit_of_work: UnitOfWork, principal_id: str, observations: Iterable[EntityObservation]
) -> Mapping[str, str]:
    capture_ids = tuple(
        dict.fromkeys(
            capture_id
            for item in observations
            if (capture_id := _product_owned_capture_id(item)) is not None
        )
    )
    if not capture_ids:
        return {}
    found = unit_of_work.captures.lifecycle_states(principal_id, capture_ids)
    return {capture_id: state.value for capture_id, state in found.items()}


def _with_product_owned_lifecycle(
    view: dict[str, object], observation: EntityObservation, states: Mapping[str, str]
) -> dict[str, object]:
    capture_id = _product_owned_capture_id(observation)
    if capture_id is None:
        return view
    view["capture_lifecycle_state"] = states.get(capture_id)
    return view


def _observation_view(observation: EntityObservation) -> dict[str, object]:
    """One observation, without the value it observed.

    The card carries *that* a source said something and when, not the text it
    said: the observed value is a name or an address lifted out of someone's
    mail, and a context card is a summary rather than the evidence itself.
    `entities.get` on the source object is where the evidence lives.
    """
    return {
        "observation_id": observation.observation_id,
        "kind": observation.kind.value,
        "source_id": observation.source_id,
        "source_object_id": observation.source_object_id,
        "source_version_id": observation.source_version_id,
        "observed_at": format_rfc3339(observation.observed_at),
        "recorded_at": format_rfc3339(observation.recorded_at),
    }


def _unresolved_mention_view(observation: EntityObservation) -> dict[str, object]:
    """One unresolved mention, disclosing the name a writer chose to publish.

    **Neither `observed_value` nor `normalized_value` goes out.** This view used
    to publish the normalized form on the argument that it was the matchable
    datum and therefore the same class of thing as a `canonical_name`. An
    independent review established that the argument does not hold:
    `normalize_name` casefolds and turns punctuation into spaces and removes no
    content, so a writer deriving it from raw text publishes that text with its
    dots turned into spaces, and the result is `is_normalized_name`-true — no
    predicate over the stored string can tell it from a long real name.

    So the disclosure is a column rather than a promise. `mention_display_name`
    is optional and defaults to `None`, which makes forgetting fail *closed*:
    the mention is still listed, still has its source pointers, and simply
    carries no text. Publishing text is an affirmative write into a field whose
    name says what it is for. `f3a8c1d7e592` carries the full argument.
    """
    return {
        "observation_id": observation.observation_id,
        "kind": observation.kind.value,
        "mention_display_name": observation.mention_display_name,
        "source_id": observation.source_id,
        "source_object_id": observation.source_object_id,
        "source_version_id": observation.source_version_id,
        "observed_at": format_rfc3339(observation.observed_at),
        "recorded_at": format_rfc3339(observation.recorded_at),
    }


def _recorded_observation_view(observation: EntityObservation) -> dict[str, object]:
    """One recorded observation, with neither value the source produced.

    Same omission as `_unresolved_mention_view` and for the same reason:
    `normalized_value` is not a redaction of `observed_value` -- `normalize_name`
    casefolds and unpunctuates and removes no content -- so publishing it would
    publish the raw span with its dots turned into spaces, and no predicate over
    the stored string could tell the result from a long real name.

    What this adds over the queue's view is the four columns the queue has no
    use for: `authority` says what standing the claim has, `state` says whether
    it is still usable evidence, `entity_id` says what placed it, and
    `resolution_version` is the value a decision has to state as
    `expected_resolution_version`. That last one is why a caller working the
    queue can page it here: without the version there is nothing to decide
    against.
    """
    return {
        "observation_id": observation.observation_id,
        "kind": observation.kind.value,
        "authority": observation.authority.value,
        "origin": origin_of(observation.source_id).value,
        "state": observation.state.value,
        "state_reason": observation.state_reason,
        "mention_display_name": observation.mention_display_name,
        "source_id": observation.source_id,
        "source_object_id": observation.source_object_id,
        "source_version_id": observation.source_version_id,
        "entity_id": observation.entity_id,
        "superseded_by_observation_id": observation.superseded_by_observation_id,
        "resolution_version": observation.resolution_version,
        "observed_at": format_rfc3339(observation.observed_at),
        "recorded_at": format_rfc3339(observation.recorded_at),
    }


# --- RI-ENT-WP-10: the six record families as the wire sees them -------------
#
# One function per family, beside `_alias_view` and `_identifier_view` and on
# their terms. Three rules hold across all six and are stated once here rather
# than six times below.
#
# **`principal_id` is never emitted.** Every one of these records carries it as
# its partition column, and it is the one field on them that is about the
# caller rather than about the entity. `_entity_view` omits it for the same
# reason and has since the plane's first read.
#
# **Every moment goes out through `format_rfc3339`/`_moment_or_none` and every
# closed vocabulary goes out as `.value`.** A `datetime` rendered by `str()` and
# a `StrEnum` rendered by `str()` both happen to produce something readable,
# which is exactly why a view that did it by accident would stay unnoticed
# until a caller parsed one.
#
# **Nothing here is a judgement about the record.** No field is computed, no
# collection is ordered by anything but its own key, and there is no derived
# figure standing in for a person -- `tests/architecture/
# test_relationship_scoring_surface_is_denied.py` states that prohibition and
# these views add no field it would have to reach.


def _entity_name_view(name: EntityName) -> dict[str, object]:
    """One typed name form, as recorded.

    Both values go out. `display_value` is what a source wrote and
    `normalized_value` is the form resolution compares, and `_entity_view`
    publishes `canonical_name` beside `display_name` for the identical reason:
    a caller debugging why a reference did not resolve needs the form that was
    compared, not only the form that is shown. This is the Principal's own
    record of their own contact returned to the Principal who holds it, which
    is what separates it from an observation's `observed_value` -- that one is
    text lifted out of somebody else's mail and is published nowhere.
    """
    return {
        "entity_name_id": name.entity_name_id,
        "entity_id": name.entity_id,
        "name_type_code": name.name_type_code.value,
        "display_value": name.display_value,
        "normalized_value": name.normalized_value,
        "is_preferred": name.is_preferred,
        "effective_from": _moment_or_none(name.effective_from),
        "effective_to": _moment_or_none(name.effective_to),
        "state": name.state.value,
        "version": name.version,
        "updated_at": _moment_or_none(name.updated_at),
        "retired_at": _moment_or_none(name.retired_at),
        "superseded_by_entity_name_id": name.superseded_by_entity_name_id,
    }


def _entity_address_view(address: EntityAddress) -> dict[str, object]:
    """One address, as recorded, with the components the writer supplied.

    The parsed components are published beside `raw_value` rather than instead
    of it: a component the writer left null is a fact about what was recorded,
    and a view that showed only the parse would make an unparsed address look
    like a missing one.

    There is no geocode here and there is not going to be one. The plane stores
    a postal address a Principal recorded about their own contact; a resolved
    point on the earth is a different class of datum, and
    `tests/architecture/test_relationship_scoring_surface_is_denied.py` denies
    the vocabulary for it outright.
    """
    return {
        "entity_address_id": address.entity_address_id,
        "entity_id": address.entity_id,
        "address_type_code": address.address_type_code.value,
        "raw_value": address.raw_value,
        "normalized_address_value": address.normalized_address_value,
        "line1": address.line1,
        "line2": address.line2,
        "city": address.city,
        "region": address.region,
        "postal_code": address.postal_code,
        "country": address.country,
        "label": address.label,
        "is_preferred": address.is_preferred,
        "effective_from": _moment_or_none(address.effective_from),
        "effective_to": _moment_or_none(address.effective_to),
        "state": address.state.value,
        "version": address.version,
        "updated_at": _moment_or_none(address.updated_at),
        "retired_at": _moment_or_none(address.retired_at),
        "superseded_by_entity_address_id": address.superseded_by_entity_address_id,
    }


def _communication_method_view(method: EntityCommunicationMethod) -> dict[str, object]:
    """One communication method, as recorded.

    `verification_status_code` is a lifecycle fact about the channel -- whether
    anybody confirmed it reaches the person -- and not a judgement about the
    person. `linked_external_identifier_id` is published because it is the
    join a caller needs to see that this address and that binding are the same
    channel recorded twice.
    """
    return {
        "communication_method_id": method.communication_method_id,
        "entity_id": method.entity_id,
        "method_type_code": method.method_type_code.value,
        "usage_context_code": method.usage_context_code.value,
        "display_value": method.display_value,
        "normalized_value": method.normalized_value,
        "verification_status_code": method.verification_status_code.value,
        "is_preferred": method.is_preferred,
        "effective_from": _moment_or_none(method.effective_from),
        "effective_to": _moment_or_none(method.effective_to),
        "state": method.state.value,
        "version": method.version,
        "updated_at": _moment_or_none(method.updated_at),
        "retired_at": _moment_or_none(method.retired_at),
        "superseded_by_communication_method_id": method.superseded_by_communication_method_id,
        "linked_external_identifier_id": method.linked_external_identifier_id,
    }


def _participation_view(participation: EntityProjectParticipation) -> dict[str, object]:
    """One project participation, as recorded, from whichever end was asked for.

    Both entity columns go out on every row regardless of which end the caller
    paged from, because a row that named only the far end would leave a reader
    holding two pages unable to say which entity either belonged to.

    The coded and free-text halves of role and discipline are both published.
    A writer that had a code recorded a code, a writer that had only a phrase
    recorded a phrase, and collapsing the two here would make "there is no
    taxonomy entry for this" indistinguishable from "nobody said".
    """
    return {
        "participation_id": participation.participation_id,
        "project_entity_id": participation.project_entity_id,
        "participant_entity_id": participation.participant_entity_id,
        "project_display_name": participation.project_display_name,
        "role_basis_code": participation.role_basis_code.value,
        "stakeholder_side_code": participation.stakeholder_side_code.value,
        "stakeholder_class_code": participation.stakeholder_class_code.value,
        "relationship_status_code": participation.relationship_status_code.value,
        "role_code": participation.role_code,
        "role_text": participation.role_text,
        "discipline_code": participation.discipline_code,
        "discipline_text": participation.discipline_text,
        "scope_text": participation.scope_text,
        "effective_from": _moment_or_none(participation.effective_from),
        "effective_to": _moment_or_none(participation.effective_to),
        "state": participation.state.value,
        "version": participation.version,
        "updated_at": _moment_or_none(participation.updated_at),
        "retired_at": _moment_or_none(participation.retired_at),
        "superseded_by_participation_id": participation.superseded_by_participation_id,
    }


def _affiliation_view(affiliation: PersonOrganizationAffiliation) -> dict[str, object]:
    """One person/organization affiliation, as recorded.

    `organization_entity_id` is nullable and stays nullable here: an
    affiliation whose organization this plane holds no entity for is a real
    recorded state, and a view that dropped the row or invented an identifier
    would report it as an absence.
    """
    return {
        "affiliation_id": affiliation.affiliation_id,
        "person_entity_id": affiliation.person_entity_id,
        "affiliation_type_code": affiliation.affiliation_type_code.value,
        "organization_entity_id": affiliation.organization_entity_id,
        "job_title": affiliation.job_title,
        "effective_from": _moment_or_none(affiliation.effective_from),
        "effective_to": _moment_or_none(affiliation.effective_to),
        "state": affiliation.state.value,
        "version": affiliation.version,
        "updated_at": _moment_or_none(affiliation.updated_at),
        "retired_at": _moment_or_none(affiliation.retired_at),
        "superseded_by_affiliation_id": affiliation.superseded_by_affiliation_id,
    }


def _organization_profile_view(profile: EntityOrganizationProfile) -> dict[str, object]:
    """One organization profile, as recorded.

    No `state` and no `retired_at`, because this family has neither: its
    primary key is `entity_id` itself, so an entity carries at most one row
    here and the row is corrected in place rather than superseded. A view that
    published the temporal columns the other five carry would be describing a
    lifecycle this table does not have.
    """
    return {
        "entity_id": profile.entity_id,
        "organization_kind_code": profile.organization_kind_code.value,
        "legal_identity_status_code": profile.legal_identity_status_code.value,
        "jurisdiction_code": profile.jurisdiction_code,
        "registration_identifier": profile.registration_identifier,
        "version": profile.version,
        "created_at": _moment_or_none(profile.created_at),
        "updated_at": _moment_or_none(profile.updated_at),
    }


def _profile_collection[T](records: list[T]) -> tuple[list[T], bool]:
    """The first `ENTITY_PROFILE_COLLECTION_LIMIT` records, and whether that bit.

    The caller asks the repository for one row past the ceiling and hands the
    whole answer here, which is `application.entity_context._bounded`'s shape
    and its reason: asking for exactly the ceiling and reporting a limitation
    when a full collection came back would claim "there are more addresses than
    this profile carries" for an entity holding exactly twenty-five. The extra
    row turns the claim into an observation -- it either exists or it does not.
    """
    return records[:ENTITY_PROFILE_COLLECTION_LIMIT], len(records) > (
        ENTITY_PROFILE_COLLECTION_LIMIT
    )


def _moment_or_none(moment: datetime | None) -> str | None:
    return None if moment is None else format_rfc3339(moment)


def _entity_type_or_refuse(named: str | None) -> EntityType | None:
    """A caller-supplied entity type, or `invalid_request`.

    Refused rather than ignored: a caller who asked for a project and silently
    received a person would read the wrong answer as the right one.
    """
    if named is None:
        return None
    try:
        return EntityType(named)
    except ValueError:
        raise InvalidRequestError(SafeDetail.SELECTOR) from None


def _namespace_or_refuse(named: str | None) -> ExternalIdentifierNamespace | None:
    if named is None:
        return None
    try:
        return ExternalIdentifierNamespace(named)
    except ValueError:
        raise InvalidRequestError(SafeDetail.SELECTOR) from None


#: A Record Event names an ADR-003 product-owned record of this Principal's own
#: partition, read through no configured source (WP-RE-06).
_RECORD_EVENT_TRUST_BASIS: Final = ("principal_partition",)


#: A Meeting is an ADR-003 product-owned record in this Principal's own
#: partition, read through no configured source and no enrollment, so the basis
#: is the partition exactly as the Constraint and task planes' is (WP-MTG-04).
_MEETING_TRUST_BASIS: Final = ("principal_partition",)
#: Communications intelligence WP4-S5: the reads answer derived rows of the
#: acting Principal's own partition.
_COMMUNICATIONS_TRUST_BASIS: Final = ("principal_partition",)
#: Project-report reads WP4P-S4: the reads answer derived rows of the acting
#: Principal's own partition.
_PROJECT_REPORTS_TRUST_BASIS: Final = ("principal_partition",)


@contextmanager
def _meeting_translated() -> Iterator[None]:
    """Classify the closed domain Meeting error family as public errors (plan D-20).

    The translation table is package section 35.16's, and every token is a
    lookup: each `MeetingErrorField` value is a `SafeDetail` value, so a refusal
    names the field the domain named and nothing else -- never a title, an
    email, a note, a link, a query or a rejected value, none of which a Meeting
    error carries. Absent and foreign references are one `not_found`, a stale
    `expected_version` and a key bound to a different request are `conflict`
    under their outcome tokens, and a cursor outside the Principal or the filter
    set is `invalid_request` naming `cursor`, never a conflict.

    Used *inside* `_translated`, which is what turns the repository's
    `RepositoryFailureError` -- an impossible internal state, never a refusal a
    caller could correct -- into `internal_error` (WP-MTG-03 review R3-04). The
    `raise` is outside the handlers, as everywhere in this module.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except MeetingStaleVersionError:
        failure = ConflictError(SafeDetail.STALE_VERSION)
    except MeetingIdempotencyConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_CONFLICT)
    except MeetingCursorError:
        failure = InvalidRequestError(SafeDetail.CURSOR)
    except MeetingNotFoundError as error:
        failure = NotFoundError(SafeDetail(error.field.value))
    except MeetingUnavailableError as error:
        failure = UnavailableError(SafeDetail(error.field.value))
    except MeetingInvalidRequestError as error:
        failure = InvalidRequestError(SafeDetail(error.field.value))
    except MeetingError as error:
        # The family's base, named so a sibling a later revision of the domain
        # adds is refused as a bad request rather than escaping as
        # `internal_error`.
        failure = InvalidRequestError(SafeDetail(error.field.value))
    if failure is not None:
        raise failure


#: An Issue, its revisions and its native Project links are ADR-003 product-owned
#: records of this Principal's own partition, read through no configured source.
_LINEAGE_TRUST_BASIS: Final = ("principal_partition",)


@contextmanager
def _lineage_translated() -> Iterator[None]:
    """Classify the lineage port's own refusals (S1 contract section 7.3).

    A key reused for another request is `conflict` / `idempotency_conflict`, and
    an `issues.list` cursor outside the Principal or the filter set is
    `invalid_request` / `cursor`. Used *inside* `_translated`, which maps every
    other port failure -- including a deadlock or serialization victim, which
    is `conflict` with `after_refresh` guidance (section 6.2).
    """
    failure: ApplicationError | None = None
    try:
        yield
    except LineageIdempotencyConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_CONFLICT)
    except IssueCursorError:
        failure = InvalidRequestError(SafeDetail.CURSOR)
    if failure is not None:
        raise failure


def _report_type_payload(definition: ReportTypeDefinition) -> dict[str, Any]:
    """One report type as `reports.types.create` and `reports.types.list` publish it."""
    return {
        "artifact_kind": str(definition.artifact_kind),
        "stage": definition.stage.value,
        "description": definition.description,
        "display_name": definition.display_name,
        "origin": definition.origin.value,
    }


def _report_creator(authorization: Authorization) -> ReportCreator:
    """The server-derived writer of a general report write (WP05 A1).

    From the Authorization only, never the request: a remote client is its
    authenticated OAuth client id, a local caller its Principal. A remote
    authorization without a client id is a composition fault, never a fallback
    to the Principal.
    """
    if authorization.transport is CaptureTransport.REMOTE_CLIENT:
        client_id = authorization.authenticated_client_id
        if not client_id:
            raise InternalError()
        return derive_creator(CreatorKind.REMOTE_CLIENT, client_id)
    if authorization.transport is CaptureTransport.LOCAL:
        return derive_creator(CreatorKind.LOCAL_PRINCIPAL, authorization.principal.principal_id)
    raise InternalError()


def _creator_payload(creator: ReportCreator) -> dict[str, str]:
    """A creator or author as outputs carry it (WP05 A4): its kind and pseudonym only."""
    return {"kind": creator.kind.value, "id": creator.creator_id}


def _general_publish_payload(result: PublicationResult) -> dict[str, Any]:
    """What `reports.publish` answers, the first time and on every replay."""
    return {
        "plane": "standalone",
        "report_id": result.receipt.report_id,
        "version_id": result.receipt.version_id,
        "version_number": result.receipt.version_number,
        # A publish creates the root `active` at revision 0; a replay answers
        # the original publication, not whatever later lifecycle moved it to.
        "lifecycle_state": LifecycleState.ACTIVE.value,
        "lifecycle_revision": 0,
        "content": {
            "content_id": result.content_id,
            "format": result.format.value,
            "decoded_sha256": result.decoded_sha256,
            "decoded_byte_count": result.decoded_byte_count,
            "canonical_sha256": result.canonical_sha256,
        },
        "manifest_sha256": result.manifest_sha256,
        "receipt_id": result.receipt.receipt_id,
        "recorded_at": format_rfc3339(result.recorded_at),
        "replayed": result.replayed,
    }


def _general_update_payload(result: UpdateResult) -> dict[str, Any]:
    """What `reports.update` answers, the first time and on every replay (WP03 D)."""
    return {
        "plane": "standalone",
        "report_id": result.report_id,
        "outcome": result.outcome.value,
        "version_id": result.version_id,
        "version_number": result.version_number,
        "change_kind": None if result.change_kind is None else result.change_kind.value,
        "content_id": result.content_id,
        "decoded_sha256": result.decoded_sha256,
        "manifest_sha256": result.manifest_sha256,
        "receipt": {
            "receipt_id": result.receipt_id,
            "operation": ReceiptOperation.UPDATE.value,
            "outcome": result.outcome.value,
            "expected_version": result.expected_version,
            "issued_at": format_rfc3339(result.issued_at),
            "correlation_id": result.correlation_id,
            "audit_id": result.audit_id,
        },
        "replayed": result.replayed,
    }


def _general_lifecycle_payload(result: LifecycleResult) -> dict[str, Any]:
    """What `reports.archive`, `reports.delete` and `reports.restore` answer (WP03 D)."""
    return {
        "plane": "standalone",
        "report_id": result.report_id,
        "operation": result.operation.value,
        "outcome": result.outcome.value,
        "prior_state": result.prior_state.value,
        "lifecycle_state": result.resulting_state.value,
        "lifecycle_revision": result.lifecycle_revision,
        "event_id": result.event_id,
        "receipt": {
            "receipt_id": result.receipt_id,
            "operation": result.operation.value,
            "outcome": result.outcome.value,
            "expected_lifecycle_revision": result.expected_lifecycle_revision,
            "issued_at": format_rfc3339(result.issued_at),
            "correlation_id": result.correlation_id,
            "audit_id": result.audit_id,
        },
        "replayed": result.replayed,
    }


def _retention_period_payload(period: RetentionPeriod | None) -> dict[str, object] | None:
    return None if period is None else period.as_dict()


def _hold_payload(result: HoldResult) -> dict[str, Any]:
    """What `reports.hold.place` and `reports.hold.release` answer (WP05b Part C (5)).

    `preservation` only on a placement: the sealed copy's identity and size,
    never its content or the reason.
    """
    payload: dict[str, Any] = {
        "plane": "standalone",
        "report_id": result.report_id,
        "operation": result.operation.value,
        "held": result.held,
        "hold_revision": result.hold_revision,
        "event_id": result.event_id,
    }
    if result.operation is HoldOperation.PLACE and result.preservation is not None:
        payload["preservation"] = {
            "seal_object_id": result.preservation.seal_object_id,
            "seal_sha256": result.preservation.seal_sha256,
            "seal_byte_count": result.preservation.seal_byte_count,
            "object_count": result.preservation.object_count,
            "version_count": result.preservation.version_count,
        }
    payload["recorded_at"] = format_rfc3339(result.recorded_at)
    payload["replayed"] = result.replayed
    return payload


def _retention_set_payload(result: RetentionResult) -> dict[str, Any]:
    """What `reports.retention.set` answers (WP05b Part C (5))."""
    return {
        "policy_revision": result.policy_revision,
        "period": _retention_period_payload(result.period),
        "previous_period": _retention_period_payload(result.previous_period),
        "event_id": result.event_id,
        "recorded_at": format_rfc3339(result.recorded_at),
        "replayed": result.replayed,
    }


def _retention_history_item(event: RetentionPolicyEventRecord) -> dict[str, Any]:
    """One policy change: who (the attested pair), when, from what, to what, and why."""
    return {
        "event_id": event.event_id,
        "policy_revision": event.policy_revision,
        "period": _retention_period_payload(event.period),
        "previous_period": _retention_period_payload(event.previous_period),
        "reason": event.reason,
        "authority_class": event.authority.authority_class,
        "decision_channel": event.authority.decision_channel,
        "recorded_at": format_rfc3339(event.recorded_at),
    }


def _retention_get_payload(
    view: RetentionPolicyView,
    *,
    report_id: str | None,
    eligibility: PurgeEligibility | None,
) -> dict[str, Any]:
    """What `reports.retention.get` answers (WP05b Part C (5)).

    `policy` is `null` until the policy is first set; once set (or unset
    again) it names the newest revision, whose `period` is `null` when unset.
    """
    current = view.current
    payload: dict[str, Any] = {
        "policy": None
        if current is None
        else {
            "policy_revision": current.policy_revision,
            "period": _retention_period_payload(current.period),
            "set_at": format_rfc3339(current.recorded_at),
            "reason": current.reason,
        },
        "history": [_retention_history_item(event) for event in view.history],
    }
    if report_id is not None and eligibility is not None:
        payload["eligibility"] = {
            "report_id": report_id,
            "eligible": eligibility.eligible,
            "reason": eligibility.reason.value,
            "clock_start": None
            if eligibility.clock_start is None
            else format_rfc3339(eligibility.clock_start),
            "eligible_at": None
            if eligibility.eligible_at is None
            else format_rfc3339(eligibility.eligible_at),
            "clock_start_strategy": eligibility.clock_start_strategy.value,
        }
    return payload


def _custody_authority(authorization: Authorization) -> CustodyAuthority:
    """The attested operator pair a custody event records, or `denied` (WP05b H1).

    `attested_lineage_authority` is the lineage confirms' rule: only the local
    operator surface (CLI or the HTTP gateway's stamped operator surface)
    passes; every remote and stdio-MCP caller is `denied` here, before any
    read or write.
    """
    derived = attested_lineage_authority(authorization)
    try:
        return CustodyAuthority(
            derived.authority_class.value, derived.decision_channel.value
        ).validated()
    except ReportValidationError:
        raise InternalError() from None


def _history_version_item(item: ReportVersionSummary) -> dict[str, Any]:
    """One version on a `reports.history` page: descriptors and digests, never the body."""
    payload: dict[str, Any] = {
        "version_id": item.version_id,
        "version_number": item.version_number,
        "supersedes_version_id": item.supersedes_version_id,
        "change_kind": item.change_kind.value,
        "change_reason": item.change_reason,
        "title": item.title,
        "recorded_at": format_rfc3339(item.recorded_at),
        "content": {
            "content_id": item.content_id,
            "format": item.format.value,
            "encoding": item.encoding.value,
            "storage_kind": item.storage_kind.value,
            "decoded_sha256": item.decoded_sha256,
            "decoded_byte_count": item.decoded_byte_count,
            "canonical_sha256": item.canonical_sha256,
            "original_sha256": item.original_sha256,
        },
        "manifest_sha256": item.manifest_sha256,
        "author": _creator_payload(item.author),
    }
    if item.manifest is not None:
        payload["manifest"] = dict(item.manifest)
    return payload


def _history_lifecycle_item(item: ReportLifecycleEventRecord) -> dict[str, Any]:
    """One lifecycle event on a `reports.history` page."""
    return {
        "event_id": item.event_id,
        "lifecycle_revision": item.lifecycle_revision,
        "operation": item.operation.value,
        "prior_state": item.prior_state.value,
        "resulting_state": item.resulting_state.value,
        "reason": item.reason,
        "transitioned_at": format_rfc3339(item.transitioned_at),
    }


#: One catalog row's place in the WP04 order (contract C6): `(rank, sort_time,
#: report_id)`, compared descending. A list's rank is 0 for every row, which
#: reduces it to the list order `(sort_time, report_id)`; ids compare in code
#: point order, as SQL's `COLLATE "C"` does. The one key for both the
#: two-plane merge and the next cursor's position.
type _CatalogKey = tuple[int, datetime, str]


def _catalog_order_key(rank: int | None, sort_time: datetime, report_id: str) -> _CatalogKey:
    return (0 if rank is None else rank, sort_time, report_id)


def _catalog_snippet(snippet: str | None) -> str:
    return bound_snippet(snippet or "")[0]


def _standalone_catalog_item(entry: CatalogEntry, *, search: bool) -> dict[str, Any]:
    """A standalone report as `reports.list`/`reports.search` list it (C4): never content."""
    item: dict[str, Any] = {
        "plane": ReportPlane.STANDALONE.value,
        "report_id": entry.report_id,
        "title": entry.title,
        "type": entry.report_type,
        "topics": list(entry.topics),
        "tags": list(entry.tags),
        "summary": entry.summary,
        "report_date": None if entry.report_date is None else entry.report_date.isoformat(),
        "lifecycle_state": entry.lifecycle_state.value,
        "lifecycle_revision": entry.lifecycle_revision,
        "head_version_id": entry.head_version_id,
        "head_version_number": entry.head_version_number,
        "created_at": format_rfc3339(entry.created_at),
        "updated_at": format_rfc3339(entry.updated_at),
        "creator": _creator_payload(entry.creator),
        # WP05b B7: the root's hold cache only (never a reason, actor or seal).
        "held": entry.held,
    }
    if search:
        item["snippet"] = _catalog_snippet(entry.snippet)
    return item


def _intelligence_catalog_item(
    artifact: IntelligenceArtifact, snippet: str | None, *, search: bool
) -> dict[str, Any]:
    """A current pipeline artifact as the `all` plane lists it (C4): never its body."""
    item: dict[str, Any] = {
        "plane": ReportPlane.INTELLIGENCE.value,
        "report_id": artifact.artifact_id,
        "title": artifact.title,
        "type": str(artifact.artifact_kind),
        "report_date": artifact.report_date.isoformat(),
        "created_at": format_rfc3339(artifact.committed_at),
        "cycle_run_id": artifact.cycle_run_id,
        "stage": artifact.stage.value,
        "artifact_kind": str(artifact.artifact_kind),
        "focus_area_id": None if artifact.focus_area_id is None else artifact.focus_area_id.value,
        "source_lane": None if artifact.source_lane is None else artifact.source_lane.value,
        "content_sha256": artifact.content_sha256,
        "artifact_state": artifact.artifact_state.value,
    }
    if search:
        item["snippet"] = _catalog_snippet(snippet)
    return item


def _general_history_payload(
    page: ReportHistoryPage[ReportVersionSummary] | ReportHistoryPage[ReportLifecycleEventRecord],
) -> dict[str, Any]:
    """One `reports.history` page (WP03 D9), oldest first."""
    root = page.root
    items: list[dict[str, Any]] = [
        _history_version_item(item)
        if isinstance(item, ReportVersionSummary)
        else _history_lifecycle_item(item)
        for item in page.items
    ]
    return {
        "plane": "standalone",
        "report_id": root.report_id,
        "head_version_id": root.head_version_id,
        "head_version_number": root.head_version_number,
        "lifecycle_state": root.lifecycle_state.value,
        "lifecycle_revision": root.lifecycle_revision,
        # WP05b B7: the root's hold cache only (never a reason, actor or seal).
        "held": root.held,
        "entries": page.entries.value,
        "items": items,
        "next_cursor": page.next_cursor,
    }


def _verified_blob_version(
    store: ReportContentStore, stored: StoredReportVersion, *, include_body: bool
) -> StoredReportVersion:
    """A `managed_blob` version with its parts verified through the store (WP05 C5).

    Every part is verified (size and SHA-256) on every read, whether or not
    the body is returned: the decoded part always, the original too for a
    gzip upload. With `include_body`, the decoded bytes within
    `READ_INLINE_CONTENT_MAX_BYTES` are read and rebuilt into the content (its
    recomputed digests must equal the row's), and gzip bytes within the bound
    are read for `encoded`; anything above the bound is verified by a
    streaming hash and left out, so the payload marks it omitted. Raises the
    store's port errors or `ReportIntegrityError`; never returns bytes that do
    not match their row.
    """
    facts = stored.content
    object_id = stored.content_id
    within = facts.decoded_byte_count <= READ_INLINE_CONTENT_MAX_BYTES
    original: bytes | None = None
    if facts.encoding is ContentEncoding.GZIP_BASE64:
        if include_body and facts.original_byte_count <= READ_INLINE_CONTENT_MAX_BYTES:
            original = store.read(
                object_id,
                ReportContentPart.ORIGINAL,
                expected_sha256=facts.original_sha256,
                expected_byte_count=facts.original_byte_count,
            )
        else:
            store.verify(
                object_id,
                ReportContentPart.ORIGINAL,
                expected_sha256=facts.original_sha256,
                expected_byte_count=facts.original_byte_count,
            )
    if not (include_body and within):
        store.verify(
            object_id,
            ReportContentPart.DECODED,
            expected_sha256=facts.decoded_sha256,
            expected_byte_count=facts.decoded_byte_count,
        )
        return replace(stored, content=replace(facts, original=original))
    decoded = store.read(
        object_id,
        ReportContentPart.DECODED,
        expected_sha256=facts.decoded_sha256,
        expected_byte_count=facts.decoded_byte_count,
    )
    try:
        rebuilt = content_from_decoded(facts.format, decoded)
    except ReportValidationError:
        raise ReportIntegrityError() from None
    if (
        rebuilt.decoded_sha256 != facts.decoded_sha256
        or rebuilt.decoded_byte_count != facts.decoded_byte_count
        or rebuilt.canonical_sha256 != facts.canonical_sha256
    ):
        raise ReportIntegrityError()
    # The encoding, the original's facts and (when read) its verified bytes
    # are the row's; the body and data are the rebuilt ones.
    content = replace(
        rebuilt,
        encoding=facts.encoding,
        original=original,
        original_sha256=facts.original_sha256,
        original_byte_count=facts.original_byte_count,
    )
    return replace(stored, content=content)


def _chunked_read_pointer(part: ReportContentPart, byte_count: int, sha256: str) -> dict[str, Any]:
    """WP06 T16: the `reports.transfer.read_chunk` pointer beside an omitted body or `encoded`."""
    return {
        "capability": Capability.REPORTS_TRANSFER_READ_CHUNK.value,
        "part": part.value,
        "byte_count": byte_count,
        "sha256": sha256,
    }


def _general_read_payload(
    stored: StoredReportVersion, *, include_body: bool, include_manifest: bool
) -> dict[str, Any]:
    """One standalone report version as `reports.read` answers a `grpt_` identifier."""
    root, version, content = stored.root, stored.version, stored.content
    content_payload: dict[str, Any] = {
        "content_id": stored.content_id,
        "format": content.format.value,
        "encoding": content.encoding.value,
        "storage_kind": stored.storage_kind.value,
        "decoded_sha256": content.decoded_sha256,
        "decoded_byte_count": content.decoded_byte_count,
        "canonical_sha256": content.canonical_sha256,
        # WP05 B5: the uploaded bytes' digest and size (the decoded ones under identity).
        "original_sha256": content.original_sha256,
        "original_byte_count": content.original_byte_count,
    }
    if include_body:
        if not content.materialized:
            # WP05 C5: a `managed_blob` body above the response bound. Its
            # facts and digests above are still returned, verified.
            content_payload["body_omitted"] = "exceeds_response_bound"
            # WP06 T16: where the omitted bytes are read, verified, in ranges.
            content_payload["body_chunked_read"] = _chunked_read_pointer(
                ReportContentPart.DECODED, content.decoded_byte_count, content.decoded_sha256
            )
        else:
            if content.format is not ContentFormat.JSON:
                content_payload["body"] = content.body
            if content.format in (ContentFormat.JSON, ContentFormat.MIXED):
                content_payload["data"] = content.data
        if content.encoding is ContentEncoding.GZIP_BASE64:
            # The exact `encoded` the caller uploaded: canonical Base64 of the
            # verified gzip bytes, while they fit the response bound.
            if (
                content.original is not None
                and content.original_byte_count <= READ_INLINE_CONTENT_MAX_BYTES
            ):
                content_payload["encoded"] = base64.b64encode(content.original).decode("ascii")
            else:
                content_payload["encoded_omitted"] = "exceeds_response_bound"
                content_payload["encoded_chunked_read"] = _chunked_read_pointer(
                    ReportContentPart.ORIGINAL,
                    content.original_byte_count,
                    content.original_sha256,
                )
    coverage = (
        None
        if version.coverage_start is None and version.coverage_end is None
        else {
            "start": None
            if version.coverage_start is None
            else format_rfc3339(version.coverage_start),
            "end": None if version.coverage_end is None else format_rfc3339(version.coverage_end),
        }
    )
    payload: dict[str, Any] = {
        "plane": "standalone",
        "report_id": root.report_id,
        "created_at": format_rfc3339(root.created_at),
        "creator": _creator_payload(root.creator),
        "head_version_id": root.head_version_id,
        "head_version_number": root.head_version_number,
        "lifecycle_state": root.lifecycle_state.value,
        "lifecycle_revision": root.lifecycle_revision,
        # WP05b B7: the root's hold cache only (never a reason, actor or seal).
        "held": root.held,
        "version_id": version.version_id,
        "version_number": version.version_number,
        "supersedes_version_id": version.supersedes_version_id,
        "change_kind": version.change_kind.value,
        # WP03 D11: why this version was written (`null` for version 1).
        "change_reason": version.change_reason,
        "title": version.title,
        "type": version.report_type,
        "topics": list(version.topics),
        "tags": list(version.tags),
        "summary": version.summary,
        "report_date": None if version.report_date is None else version.report_date.isoformat(),
        "coverage_period": coverage,
        "metadata": dict(version.metadata),
        "recorded_at": format_rfc3339(version.recorded_at),
        "author": _creator_payload(version.author),
        "content": content_payload,
        "manifest_sha256": version.manifest_sha256,
        "associations": [
            {
                "ordinal": ordinal,
                "target_kind": association.target_kind.value,
                "target_ref": association.target_ref,
                "target_version_ref": association.target_version_ref,
                "relation": association.relation,
                "verification": association.verification.value,
            }
            for ordinal, association in enumerate(stored.associations)
        ],
    }
    if include_manifest:
        payload["manifest"] = dict(stored.manifest)
    return payload


def _meeting_write_payload(
    unit_of_work: UnitOfWork, principal_id: str, written: MeetingWriteResult
) -> dict[str, Any]:
    """What `meetings.create` and `meetings.update` answer (package section 19).

    `meeting` is the current view and `history` the immutable receipt of the
    original write -- on a replay, the original receipt beside the current state
    (section 35.7). `series` is the Meeting's current series, read without a lock
    in the same transaction, or `null` for a standalone Meeting; `series_history`
    is the series receipt only a create that also created its series carries,
    because one request identity names both receipts (section 34.14).
    """
    series_id = written.meeting.meeting_series_id
    series = (
        None
        if series_id is None
        else unit_of_work.meetings.read_owned_series(principal_id, series_id)
    )
    return {
        "meeting": written.meeting.to_canonical_dict(),
        "history": written.receipt.to_canonical_dict(),
        "series": None if series is None else series.to_canonical_dict(),
        "series_history": (
            None if written.series_receipt is None else written.series_receipt.to_canonical_dict()
        ),
        "replayed": written.replayed,
    }


def _meeting_provider_bind_payload(written: MeetingProviderBindResult) -> dict[str, Any]:
    """What `meetings.provider.bind` answers (WP2-W3): ids, versions and the binding.

    `binding` is the Meeting's binding now (`null` after an unbind) and
    `history` the immutable receipt of the original write; no Meeting content.
    """
    return {
        "meeting_id": written.meeting_id,
        "version": written.version,
        "action": written.action.value,
        "binding": None if written.binding is None else written.binding.to_canonical_dict(),
        "history": written.receipt.to_canonical_dict(),
        "replayed": written.replayed,
    }


def _optional_instant(value: datetime | None) -> str | None:
    return None if value is None else format_rfc3339(value)


def _reconciliation_pass_payload(reconciliation: ReconciliationPass) -> dict[str, Any]:
    return {
        "state": reconciliation.state.value,
        "completed_at": _optional_instant(reconciliation.completed_at),
        "unreviewed_count": reconciliation.unreviewed_count,
    }


def _meeting_provider_review_payload(page: ReviewPage) -> dict[str, Any]:
    """What `meetings.provider.review` answers (WP3b-S4): two lists, never paired.

    The staged event fields are eligible for the operator's own connected
    clients (Manager ruling D12, R-OP-3). No description, attendee, note,
    location or link of a Meeting, and no location or link of an event.
    """
    return {
        "pass": _reconciliation_pass_payload(page.reconciliation),
        "unreviewed_meetings": [
            {
                "meeting_id": meeting.meeting_id,
                "version": meeting.version,
                "title": meeting.title,
                "start_at": format_rfc3339(meeting.start_at),
                "end_at": _optional_instant(meeting.end_at),
                "timezone_name": meeting.timezone_name,
                "meeting_series_id": meeting.meeting_series_id,
                "status": meeting.status.value,
            }
            for meeting in page.unreviewed_meetings
        ],
        "next_after": page.next_after,
        "unbound_provider_events": [
            {
                "provider_event_ref": staged.event.event_id,
                "calendar_ref": staged.event.calendar_ref,
                "ical_uid": staged.event.ical_uid,
                "occurrence_original_start_utc": _optional_instant(
                    staged.event.occurrence_original_start_utc
                ),
                "series_ical_uid": staged.event.series_ical_uid,
                "title": staged.event.title,
                "start_utc": format_rfc3339(staged.event.start_utc),
                "end_utc": format_rfc3339(staged.event.end_utc),
                "timezone_name": staged.event.timezone_name,
                "status": staged.event.status.value,
                "suppressed": staged.suppressed,
            }
            for staged in page.unbound_provider_events
        ],
        "unbound_provider_events_total": page.unbound_provider_events_total,
        "unbound_provider_events_truncated": page.unbound_provider_events_truncated,
        "unbound_provider_events_next": page.unbound_provider_events_next,
    }


def _meeting_provider_reconcile_payload(result: ReconcileResult) -> dict[str, Any]:
    """What `meetings.provider.reconcile` answers (WP3b-S4): one outcome per item."""
    return {
        "items": [
            {
                "index": item.index,
                "meeting_id": item.meeting_id,
                "outcome": item.outcome.value,
                "refusal": (
                    None
                    if item.refusal is None
                    else {"code": item.refusal.code.value, "detail": item.refusal.safe_detail}
                ),
                "version": item.version,
                "binding": None if item.binding is None else item.binding.to_canonical_dict(),
            }
            for item in result.items
        ],
        "pass": _reconciliation_pass_payload(result.reconciliation),
        "sync_enabled": result.sync_enabled,
    }


def _meeting_series_write_payload(written: MeetingSeriesWriteResult) -> dict[str, Any]:
    """What `meetings.series.update` answers: the current series and its receipt."""
    return {
        "series": written.series.to_canonical_dict(),
        "history": written.receipt.to_canonical_dict(),
        "replayed": written.replayed,
    }


_TASK_TRUST_BASIS: Final = ("principal_partition",)
_COMMITMENT_TRUST_BASIS: Final = ("product_owned_commitment",)
#: A Constraint is a Project control this Principal's own partition holds, read
#: through no configured source and no enrollment, so the basis is the partition
#: exactly as the task plane's is (PC-CM-IMP-WP04).
_CONSTRAINT_TRUST_BASIS: Final = ("principal_partition",)

#: How many Projects one cross-Project ("portfolio") Constraint read may span
#: (PC-CM-RUN01-WP06).
#:
#: The number is `MAX_LIST_LIMIT` -- the Constraint read plane's own stated
#: ceiling on how much one read returns -- rather than a round figure chosen
#: here. A portfolio read spans Projects the way a Register page spans rows, and
#: taking the bound the plane already declares means there is one number to
#: move rather than two that can disagree about how large a Constraint read is
#: allowed to get.
#:
#: It is a cap and not a page. `ApplicationService._portfolio_projects` fetches
#: one Project past it, and a Principal owning more is told so through the
#: disclosure's `portfolio_project_limit_reached` reason and
#: `LISTING_HAS_NO_CONTINUATION`: there is no Project-set cursor, because the
#: accepted plan asks for none. What the bound buys is that the work a portfolio
#: read does is decided by a constant rather than by how many Projects a
#: Principal happens to own.
MAX_PORTFOLIO_PROJECTS: Final[int] = MAX_LIST_LIMIT


@contextmanager
def _constraint_translated() -> Iterator[None]:
    """Classify what the Constraint read plane's request objects refuse.

    `ConstraintListQuery` and the two cursor codecs raise `ConstraintQueryError`
    and `ConstraintCursorError` -- `ValueError`s of the read plane, not members
    of the public taxonomy -- and an unclassified one would leave `invoke` as an
    `internal_error` telling a caller the fault was ours. Both are malformed
    *requests*, so both become `invalid_request` naming the field the plane's own
    error identifies. Nothing here inspects the message: the code the read plane
    chose is not a `SafeDetail`, and rendering one would put plane vocabulary into
    a public error.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except ConstraintCursorError:
        failure = InvalidRequestError(SafeDetail.CURSOR)
    except ConstraintQueryError:
        failure = InvalidRequestError(SafeDetail.SELECTOR)
    if failure is not None:
        raise failure


def _constraint_payload(value: object) -> object:
    """One Constraint read model as the JSON document the envelope carries.

    Shape conversion and nothing else, which is what keeps this handler family
    honest: a frozen dataclass becomes an object, a tuple an array, a `StrEnum`
    its value, a `datetime` or `date` its ISO-8601 text. There is no field this
    renames, none it drops, none it computes and none it reorders -- every
    derived flag, count, group and cursor in the document was decided by
    `application.constraints`, and a second opinion about any of them would be a
    second answer able to disagree with the Register it came from.

    Written here rather than as a `to_canonical_dict` on the read models because
    those models are the canonical *domain* projection and
    `tests/architecture/test_constraint_read_plane_boundaries.py` keeps them
    free of any transport's vocabulary; a serialiser is this layer's concern.
    """
    if is_dataclass(value) and not isinstance(value, type):
        # `asdict` rather than a `getattr` walk, and the reason is a guard rather
        # than a preference: `test_every_capability_reaching_a_memory_row_is_declared`
        # forbids naming an attribute with a string anywhere in a module that
        # holds a port, because a computed attribute name is a reach no static
        # walk can follow. `asdict` recurses through nested dataclasses, tuples
        # and lists on its own, so what is left below is only the leaf shapes
        # JSON has no name for.
        return _constraint_payload(asdict(value))
    if isinstance(value, Mapping):
        return {str(name): _constraint_payload(item) for name, item in value.items()}
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, tuple | list):
        return [_constraint_payload(item) for item in value]
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _project_controls_settings_payload(
    *, project_id: str, state: ProjectControlsState, settings: ConstraintProjectSettings | None
) -> dict[str, Any]:
    """One Project's Constraint-settings state, as both capabilities carry it.

    PC-CM-RUN01-WP05. **One object shape for the status read and the configure
    write**, so a client decodes the Project's configuration once rather than
    twice. `state` is the closed two-member vocabulary and the four values
    beneath it are present exactly when it is `configured` — a client that
    branches on `state` never has to decide what a null timezone means.

    `principal_id` is not here and cannot be: the settings row carries one, and
    this function names the four fields it publishes rather than dumping the
    dataclass, so a field added to `ConstraintProjectSettings` later cannot
    arrive on the wire by accident. `created_at` is not published either — it
    is the row's own bookkeeping and says nothing a caller can act on.

    Timestamps are ISO-8601 through `_constraint_payload`, which is the
    rendering every other Constraint document already uses.
    """
    return {
        "project_id": project_id,
        "state": state.value,
        "timezone_name": None if settings is None else settings.timezone_name,
        "settings_version": None if settings is None else settings.version,
        "settings_updated_at": (
            None if settings is None else _constraint_payload(settings.updated_at)
        ),
    }


def _project_controls_status_payload(status: ProjectControlsStatusResult) -> dict[str, Any]:
    """`project_controls.status`'s whole answer: one `project_controls` object."""
    return {
        "project_controls": _project_controls_settings_payload(
            project_id=status.project_id, state=status.state, settings=status.settings
        )
    }


def _project_controls_configuration_payload(
    result: ProjectControlsConfigurationResult,
) -> dict[str, Any]:
    """`project_controls.configure`'s answer: the same object, plus a disposition.

    A configure that returns at all left the Project configured, whichever of
    `applied`, `no_op` and `replayed` it was, so `state` is `configured` here by
    construction rather than by a second decision. The three settings values are
    the service's own — for a replay they are the ledger's snapshot of what the
    *original* attempt produced, not a re-read of a row that may since have
    moved on.

    The receipt is deliberately not rendered. It is read back through the
    settings history, which is its own authorized read, and putting one in a
    mutation response would be a second disclosure path with no purpose gate —
    the reason `_constraint_mutation_translated` gives for keeping a rejected
    receipt out of an error payload.
    """
    return {
        "disposition": result.disposition.value,
        "project_controls": {
            "project_id": result.project_id,
            "state": ProjectControlsState.CONFIGURED.value,
            "timezone_name": result.timezone_name,
            "settings_version": result.settings_version,
            "settings_updated_at": _constraint_payload(result.settings_updated_at),
        },
    }


def _sync_request_digest(**values: object) -> str:
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _sync_candidate(value: Mapping[str, object]) -> NormalizedExternalConstraintRow:
    def parties(name: str) -> tuple[PartyRef, ...]:
        raw = value.get(name, [])
        if not isinstance(raw, list):
            raise InvalidRequestError(SafeDetail.SELECTOR)
        return tuple(
            PartyRef(
                kind=PartyKind(str(item["kind"])),
                entity_id=None if item.get("entity_id") is None else str(item["entity_id"]),
                label=None if item.get("label") is None else str(item["label"]),
            )
            for item in raw
            if isinstance(item, Mapping)
        )

    def logical_date(name: str) -> date | None:
        raw = value.get(name)
        return None if raw is None else date.fromisoformat(str(raw))

    raw_status = value.get("status")
    return NormalizedExternalConstraintRow(
        external_row_key=str(value["external_row_key"]),
        constraint_id=None if value.get("constraint_id") is None else str(value["constraint_id"]),
        constraint_code=(
            None if value.get("constraint_code") is None else str(value["constraint_code"])
        ),
        category=None if value.get("category") is None else str(value["category"]),
        description=None if value.get("description") is None else str(value["description"]),
        date_identified=logical_date("date_identified"),
        status=(None if raw_status is None else ConstraintLifecycleState(str(raw_status))),
        bic=parties("bic"),
        responsible=parties("responsible"),
        due_date=logical_date("due_date"),
        reference=None if value.get("reference") is None else str(value["reference"]),
        current_update=(
            None if value.get("current_update") is None else str(value["current_update"])
        ),
        completion_date=logical_date("completion_date"),
    )


_SYNC_CLEARABLE_UPDATE_FIELDS: Final = frozenset(
    {"description", "date_identified", "due_date", "reference", "current_update"}
)
_SYNC_VALUE_UPDATE_FIELDS: Final = _SYNC_CLEARABLE_UPDATE_FIELDS | {"bic", "responsible"}


def _sync_update_patch(
    candidate: NormalizedExternalConstraintRow, names: set[str]
) -> tuple[dict[str, object], frozenset[str]]:
    patch = {
        name: getattr(candidate, name)
        for name in names & _SYNC_VALUE_UPDATE_FIELDS
        if getattr(candidate, name) is not None
    }
    clear_fields = frozenset(
        name for name in names & _SYNC_CLEARABLE_UPDATE_FIELDS if getattr(candidate, name) is None
    )
    return patch, clear_fields


#: The nine settable fields of `UpdateConstraint`, in the spelling
#: `ConstraintManagementService.update` takes them. Held as one tuple so the
#: handler builds its patch by iterating a stated list rather than by naming
#: fields inline nine times; `UPDATABLE_FIELDS` remains the authority on which
#: names an update may touch and this is checked against it by
#: `tests/unit/test_constraint_authoring_commands.py`.
_CONSTRAINT_UPDATE_FIELDS: Final[tuple[str, ...]] = (
    "description",
    "date_identified",
    "due_date",
    "reference",
    "current_update",
    "bic",
    "responsible",
    "project_id",
    "category_id",
)

_PUBLISH_FIELD_DETAILS: Final[Mapping[ConstraintFieldKey, SafeDetail]] = {
    ConstraintFieldKey.PROJECT_ID: SafeDetail.PROJECT_ID,
    ConstraintFieldKey.CATEGORY_ID: SafeDetail.CATEGORY_ID,
    ConstraintFieldKey.DESCRIPTION: SafeDetail.DESCRIPTION,
    ConstraintFieldKey.DATE_IDENTIFIED: SafeDetail.DATE_IDENTIFIED,
    ConstraintFieldKey.DUE_DATE: SafeDetail.DUE_DATE,
    ConstraintFieldKey.BIC: SafeDetail.BIC,
}


def _classified_publish_error(error: ConstraintPublishError) -> ApplicationError:
    """Public classification of one publish refusal. Never the exception text."""
    code = error.code
    if code in {"constraint_publish_not_draft", "constraint_publish_state_not_active"}:
        return InvalidRequestError(SafeDetail.LIFECYCLE_STATE)
    if code == "constraint_publish_incomplete":
        details = [SafeDetail.CONSTRAINT_PUBLISH_INCOMPLETE]
        for field in error.missing_fields:
            token = _PUBLISH_FIELD_DETAILS.get(field)
            if token is None:
                return InternalError()
            details.append(token)
        if len(details) > 16:
            return InternalError()
        return InvalidRequestError(*details)
    if code == "constraint_publish_category_not_active":
        return InvalidRequestError(SafeDetail.CONSTRAINT_PUBLISH_CATEGORY_INACTIVE)
    if code == "constraint_publish_quality_not_normal":
        return InvalidRequestError(SafeDetail.CONSTRAINT_PUBLISH_QUALITY)
    if code == "constraint_publish_category_partition_mismatch":
        return InvalidRequestError(SafeDetail.SELECTOR)
    return InternalError()


@contextmanager
def _constraint_mutation_translated() -> Iterator[None]:
    """Classify what the WP06 mutation plane refuses, into the public taxonomy.

    Every one of these is already a decided refusal carrying the plane's own
    stable code; what is added here is the public classification, and nothing
    here reads a message. Absent and foreign are the same `not_found` on both
    Constraint and Category, which is what makes a foreign identifier
    nondisclosing on every authoring capability (`CM-BE-AC-078`). A version or idempotency
    disagreement is a `conflict` the caller can retry after refreshing, and an
    operation's own field rule is an `invalid_request` naming a request field.

    The conflict errors carry the `REJECTED` receipt the attempt wrote. It is
    deliberately not rendered into the public error: a receipt is read back
    through `constraints.history`, which is an authorized read, and putting one
    into an error payload would be a second disclosure path with no purpose gate.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except (ConstraintNotFoundError, ConstraintProjectUnavailableError):
        failure = NotFoundError(SafeDetail.CONSTRAINT_ID)
    except ConstraintCategoryNotFoundError:
        failure = NotFoundError(SafeDetail.SELECTOR)
    except (ConstraintVersionConflictError, ConstraintCategoryVersionConflictError):
        failure = ConflictError(SafeDetail.EXPECTED_VERSION)
    except ConstraintIdempotencyConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    # PC-CM-RUN01-WP05. The Project Controls plane's four refusals, classified
    # here beside the twelve authoring ones because they are the same kind of
    # thing: a decided refusal carrying a stable module-local code, given its
    # public classification at the one boundary that knows a caller is waiting.
    #
    # `unavailable` rather than `not_found` for a Project this Principal does
    # not own, which is the answer the exact-Project read plane already gives
    # for the same fact -- and it is one answer for unknown, deleted,
    # inaccessible and foreign alike, so the split introduced by making
    # ownership a separate check from settings presence cannot make those four
    # externally distinguishable.
    #
    # `not_configured` is a `conflict` naming `expected_version`, and it is
    # deliberately *not* the unavailable answer above: it is reachable only
    # after Project ownership has already been proved, so it discloses nothing,
    # and what the caller did wrong was expect a version of a row that does not
    # exist yet. The request it meant is the same one with no `expected_version`.
    except ProjectControlsProjectUnavailableError:
        failure = UnavailableError(SafeDetail.PROJECT_ID)
    except (ProjectControlsVersionConflictError, ProjectControlsNotConfiguredError):
        failure = ConflictError(SafeDetail.EXPECTED_VERSION)
    except ProjectControlsIdempotencyConflictError:
        failure = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
    except ProjectControlsOperationError:
        failure = InvalidRequestError(SafeDetail.IDEMPOTENCY_KEY)
    # A stored Project timezone that is absent or is not a zone `zoneinfo`
    # knows. Reaching here means one of the twelve Constraint authoring
    # mutations asked `_project_today` for a backend-defaulted date and the
    # Project's own settings row could not answer — so the value at fault is a
    # *stored* one the caller neither sent nor can change from this request.
    #
    # `unavailable` naming the Project, therefore, and deliberately not
    # `invalid_request`: there is no request field to correct, and telling a
    # caller its request was invalid would send it looking for a mistake it did
    # not make. This is the same answer `constraints._project_today` already
    # gives the read plane for the same fact, so both planes report an
    # unusable Project calendar identically. It is reachable only after
    # `_require_project` has proved ownership, so it discloses nothing: a
    # foreign or absent Project is still the `not_found` above.
    #
    # Corrected in the PC-CM-RUN01-WP05 corrective cycle. Admitting this clause
    # for the configure path silently reclassified those twelve pre-existing
    # mutations from an internal error to `invalid_request`. Fail-closed was
    # right; the classification was not. The configure path's own
    # caller-supplied timezone is translated by
    # `_project_controls_timezone_translated`, nearer the call, where
    # `invalid_request` is the truth.
    except ProjectTimezoneError:
        failure = UnavailableError(SafeDetail.PROJECT_ID)
    except (ConstraintPartyError, PartyRefError):
        failure = InvalidRequestError(SafeDetail.SELECTOR)
    except ConstraintLifecycleError:
        failure = InvalidRequestError(SafeDetail.LIFECYCLE_STATE)
    except ConstraintPublishError as error:
        failure = _classified_publish_error(error)
    except (
        ConstraintOperationError,
        ConstraintReorderError,
        ConstraintCategoryError,
        ConstraintInvariantError,
        ConstraintRelationshipError,
    ):
        failure = InvalidRequestError(SafeDetail.SELECTOR)
    if failure is not None:
        raise failure


@contextmanager
def _project_controls_timezone_translated() -> Iterator[None]:
    """Classify a timezone the *caller* supplied, for `project_controls.configure`.

    The one place a `ProjectTimezoneError` is genuinely about a request field:
    `ProjectControlsConfigurationService.configure` validates
    `command.timezone_name` before it reads or locks anything, so every failure
    that can escape from inside this block is the caller's own string.
    `invalid_request` naming the field and never the value — the name a caller
    sent is a caller-chosen string and has no business in an error.

    Nested *inside* `_constraint_mutation_translated` at the one call site, so
    this narrower answer is reached first and the wider one never sees a
    caller-supplied zone. That is the whole point of it being separate: the
    wider translator also wraps the twelve Constraint authoring mutations, where
    the same exception carries a *stored* value and `invalid_request` would be
    a lie.

    The `raise` is outside the handler, as everywhere else in this file, and
    here it matters more than usual: `project_today` and
    `validate_project_timezone_name` put the offending name *into* the message
    (`unknown IANA timezone 'Mars/Olympus_Mons'`), so a chained cause would
    carry the caller's own string into anything that rendered a traceback —
    the exact disclosure `SafeDetail.SELECTOR` exists to avoid. Leaving the
    handler first is what actually empties `__context__`.
    """
    failure: ApplicationError | None = None
    try:
        yield
    except ProjectTimezoneError:
        failure = InvalidRequestError(SafeDetail.SELECTOR)
    if failure is not None:
        raise failure


#: The entity plane reads the acting Principal's own partition and nothing else,
#: so its trust basis is the partition, exactly as the task plane's is.
_ENTITY_TRUST_BASIS: Final = ("principal_partition",)

#: What a governed entity write's receipt rests on.
#: `principal_partition` because every statement behind it carried the
#: authenticated partition, and `user_confirmed_assertion` because that is the
#: authority the mutation ledger recorded — the user was asked, named the version
#: they had read, and answered. Not `user_authored`: an entity is not an ADR-003
#: append-only record, and saying so would claim the wrong custody.
#:
#: **This describes the eighteen Phase A writes, and only them.** Sixteen of
#: those disclose this and two do not, and the split is a property of the
#: ledger rather than a preference. The ten identity, identifier and alias
#: writes and the six directed writes each record `user_confirmed_assertion` as
#: a constant, so their receipts can name it. `entities.observe` records
#: whichever of three authorities its own `authority` field implies — a source
#: observation is `system_deterministic` — and
#: `entities.unresolved_mentions.resolve` records `review_accepted` when a
#: review promotion decided it. Neither can claim a constant it does not always
#: write, so both stay on `_ENTITY_TRUST_BASIS` and disclose only the partition.
#:
#: The fifteen RI-ENT-WP-11 record-family writes are not in that eighteen and
#: do not pass through `_ENTITY_TRUST_BASIS` at all: they answer through
#: `_directed_receipt`, which discloses this authoring basis, and what their
#: ledger rows record is `EntityFamilyWriteService`'s statement to make, not
#: this comment's. Their disclosure is not characterised here. The
#: identity-correction writes are not characterised here either.
_ENTITY_AUTHORING_TRUST_BASIS: Final = ("principal_partition", "user_confirmed_assertion")


#: The identity-correction views, and the two module-level helpers the two
#: handlers share.


def _identity_conflict_view(conflict: IdentityConflict) -> dict[str, object]:
    """One conflict as a caller reads it: what kind, which family, which record.

    No value and no name, for the reason `IdentityEffect`'s own states carry
    none: a merge conflict is a statement about somebody's identity, and the
    record identifier is what an operator needs to decide it.
    """
    return {
        "kind": conflict.kind.value,
        "family": conflict.family.value,
        "record_id": conflict.record_id,
    }


def _merge_idempotency_key(principal_id: str, preview_id: str) -> str:
    """The server's replay identity for one governed merge.

    Over the Principal and the preview, and nothing the caller can vary
    independently of them. A preview is consumable once, so one preview is one
    operation: an identical retry produces this same key and replays, while a
    materially different request naming the same preview produces this same key
    and a different request digest, which is the conflict operator §23 asks for.

    `idk_` and thirty-two hexadecimal characters, the shape
    `adapters.remote_request` derives for the capabilities whose commands carry
    the field. This one's command does not carry it, which is what §26 requires
    of a server-owned field -- so the shape is shared and the *source* is not.
    """
    digest = hashlib.sha256(
        f"{Capability.ENTITIES_MERGE.value}|{principal_id}|{preview_id}".encode()
    ).hexdigest()
    return f"idk_{digest[:32]}"


def _split_idempotency_key(principal_id: str, preview_id: str) -> str:
    """The server-owned replay identity for one governed split preview."""
    digest = hashlib.sha256(
        f"{Capability.ENTITIES_SPLIT.value}|{principal_id}|{preview_id}".encode()
    ).hexdigest()
    return f"idk_{digest[:32]}"


def _relationship_write_digest(command: Command) -> str:
    """Digest only material command fields without persisting their values."""
    return hashlib.sha256(
        json.dumps(
            {"command": type(command).__name__, "material": asdict(command)},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()


def _reserve_relationship_write(
    unit_of_work: UnitOfWork,
    authorization: Authorization,
    command: Command,
) -> tuple[str, WriteRequestResult | None]:
    digest = _relationship_write_digest(command)
    try:
        replayed = unit_of_work.write_requests.reserve(
            authorization.principal.principal_id,
            command.capability.value,
            authorization.request_id,
            digest,
        )
    except WriteRequestConflictError:
        raise ConflictError(SafeDetail.IDEMPOTENCY_CONFLICT) from None
    return digest, replayed


def _complete_relationship_write(
    unit_of_work: UnitOfWork,
    authorization: Authorization,
    command: Command,
    digest: str,
    result: WriteRequestResult,
) -> None:
    unit_of_work.write_requests.complete(
        authorization.principal.principal_id,
        command.capability.value,
        authorization.request_id,
        digest,
        result,
    )


def _register_reenrichment_result(
    repository: ReenrichmentWorkRepository,
    *,
    result: _Result,
    principal_id: str,
    capability: str,
    policy_version: str,
    at: datetime,
) -> None:
    """Register only a handler-attested new mutation, never payload inference."""
    if result.reenrichment_cause_id is None:
        return
    register_mutation_reenrichment(
        repository,
        principal_id=principal_id,
        capability=capability,
        cause_record_id=result.reenrichment_cause_id,
        policy_version=policy_version,
        at=at,
    )


# These handlers register a more precise subject binding directly. The generic
# handler-attested path remains authoritative for every other mapped mutation;
# skipping this closed overlap prevents duplicate Principal-wide work for the
# same mutation while preserving the remote branch's additional callers.
_DIRECT_REENRICHMENT_CAPABILITIES = frozenset(
    {
        "capture.revise",
        "entities.aliases.add",
        "entities.assignments.create",
        "entities.assignments.end",
        "entities.assignments.revise",
        "entities.merge",
        "entities.relationships.create",
        "entities.relationships.end",
        "entities.relationships.revise",
        "entities.split",
        "review.decide",
    }
)


#: WP05 corrective B-4: how many `gzip+base64` report contents this process
#: decodes at once. One request decodes up to 16 MiB, parses it, serializes it
#: canonically, digests it, projects its search text and stores it: about
#: 85-100 MiB at its peak. The remote MCP server runs up to eight calls at
#: once, so without a bound eight such requests would need ~0.9 GiB, beyond
#: the remote container's 768 MiB. With one permit the decode share of the
#: memory budget is one request's peak, whatever the concurrency. Identity
#: content (bounded by the request ceiling) never takes the permit.
REPORT_CONTENT_DECODE_PERMITS: Final = 1
#: Process-wide. Acquired in `ApplicationService._run` BEFORE the unit of work
#: opens (so no request waits for it holding a connection, a transaction or a
#: lock) and released after that unit of work has committed or rolled back,
#: so the decode, the parse, the manifest, the search text, the store put and
#: the INSERTs all happen under it. A waiter waits only for the current
#: holder's request (each about two seconds of CPU at worst); there is no
#: other lock taken while it is held that a holder could wait on in turn.
#: Known limits (recorded, not fixed): the permit is taken before
#: authorization, so a request that will be denied may still wait behind one
#: holder; and the wait has no timeout. It is bounded by the holder's request,
#: whose database statements are capped by `statement_timeout`, but a
#: filesystem store write that hangs is not.
_REPORT_CONTENT_DECODE_PERMIT: Final = threading.BoundedSemaphore(REPORT_CONTENT_DECODE_PERMITS)


def _names_a_transfer(content: object) -> bool:
    """Whether a publish/update `content` is a transfer reference (WP06 T12); never raises.

    A malformed reference (which command construction already refuses) still
    counts: when in doubt the permit is taken, never skipped.
    """
    try:
        return parse_transfer_reference(content) is not None
    except ReportValidationError:
        return True


def _report_content_decode_permit(command: object) -> AbstractContextManager[object]:
    """The decode permit, or nothing to hold.

    WP05 corrective B-4: a `gzip+base64` publish or update. WP06 T12: also a
    `reports.transfer.finalize` (an identity transfer's staged bytes can be
    16 MiB) and a publish or update whose content is a transfer reference
    (it reads and decodes the staged bytes again). Inline identity content,
    and the transfer begin, append, abort and read_chunk (each bounded to one
    256 KiB chunk), never take it.
    """
    if isinstance(command, FinalizeReportTransfer):
        decodes = True
    elif isinstance(command, PublishGeneralReport):
        decodes = is_gzip_content(command.content) or _names_a_transfer(command.content)
    elif isinstance(command, UpdateGeneralReport):
        patch: object = command.patch
        content = patch.get("content") if isinstance(patch, dict) else None
        decodes = is_gzip_content(content) or _names_a_transfer(content)
    else:
        decodes = False
    return _REPORT_CONTENT_DECODE_PERMIT if decodes else nullcontext()


# ---- Reports Modernization WP06: the bounded chunked transfer -------------

#: The post-commit staging discard is best effort; a failure is logged with no
#: identifier, path or value and left to the transfer GC (T13/T19).
_TRANSFER_LOGGER: Final = logging.getLogger("my_pa.application.report_transfer")

#: The domain rules a transfer refusal also answers `max_bytes` for, exactly as
#: `report_refusal` does for `content`.
_TRANSFER_SIZE_RULES: Final = frozenset({"too_large", "expansion_ratio", "too_many_values"})

#: Which public token a transfer domain refusal names, by its field.
_TRANSFER_REFUSAL_DETAILS: Final[Mapping[str, SafeDetail]] = MappingProxyType(
    {
        "transfer": SafeDetail.TRANSFER,
        "chunk": SafeDetail.CHUNK,
        "chunk_sha256": SafeDetail.CHUNK_SHA256,
        "sequence": SafeDetail.SEQUENCE,
    }
)


def _transfer_refusal(error: ReportValidationError) -> InvalidRequestError:
    """The `invalid_request` a transfer domain refusal is; never the value."""
    detail = _TRANSFER_REFUSAL_DETAILS.get(error.field.split(".", 1)[0])
    if detail is None:
        return InvalidRequestError()
    if detail in (SafeDetail.TRANSFER, SafeDetail.CHUNK) and error.code in _TRANSFER_SIZE_RULES:
        return InvalidRequestError(detail, SafeDetail.MAX_BYTES)
    return InvalidRequestError(detail)


def _transfer_conflict(error: ReportTransferConflictError) -> ConflictError:
    """The `conflict` on the caller's own session: the error's stable code is the detail."""
    return ConflictError(SafeDetail(error.detail))


def _transfer_chunk_bytes(chunk: str) -> bytes:
    """T8: the raw bytes of a chunk's canonical standard Base64, else `invalid_request` `chunk`.

    Strict (no whitespace, no other alphabet, correct padding) and canonical
    (non-zero pad bits refused), the WP05 `_base64_bytes` discipline. The
    command already bounded the length (at most 349,528 characters).
    """
    try:
        ascii_text = chunk.encode("ascii")
        raw = binascii.a2b_base64(ascii_text, strict_mode=True)
    except (binascii.Error, UnicodeEncodeError, AttributeError):
        raise InvalidRequestError(SafeDetail.CHUNK) from None
    if not raw or binascii.b2a_base64(raw, newline=False) != ascii_text:
        raise InvalidRequestError(SafeDetail.CHUNK)
    return raw


def _transfer_begin_payload(session: TransferSession, *, replayed: bool) -> dict[str, Any]:
    """T18: what `reports.transfer.begin` answers, the first time and on every replay.

    `state` is the begin's own answer, `open`, on a replay too: a replay
    returns the original answer, never the session's later state.
    """
    return {
        "session_id": session.session_id,
        "state": TransferState.OPEN.value,
        "format": session.format.value,
        "encoding": session.encoding.value,
        "declared_byte_count": session.declared_byte_count,
        "declared_sha256": session.declared_sha256,
        "chunk_byte_limit": session.chunk_byte_limit,
        "chunk_count": session.chunk_count,
        "expires_at": format_rfc3339(session.expires_at),
        "replayed": replayed,
    }


def _transfer_append_payload(
    session: TransferSession, chunk: TransferChunk, *, replayed: bool
) -> dict[str, Any]:
    """T8: what `reports.transfer.append` answers (`session` is re-read after the append)."""
    complete = session.received_byte_count == session.declared_byte_count
    return {
        "session_id": session.session_id,
        "sequence": chunk.sequence,
        "byte_offset": chunk.byte_offset,
        "byte_count": chunk.byte_count,
        "chunk_sha256": chunk.chunk_sha256,
        "received_byte_count": session.received_byte_count,
        "declared_byte_count": session.declared_byte_count,
        "complete": complete,
        # Every chunk but the last is full, so the received count names the next one.
        "next_sequence": None if complete else session.received_byte_count // TRANSFER_CHUNK_BYTES,
        "expires_at": format_rfc3339(session.expires_at),
        "replayed": replayed,
    }


def _transfer_finalize_payload(
    session: TransferSession, content: ReportContent, *, content_token: str
) -> dict[str, Any]:
    """T9: what `reports.transfer.finalize` answers, once; the token is never stored raw."""
    return {
        "session_id": session.session_id,
        "state": TransferState.FINALIZED.value,
        "content_token": content_token,
        "expires_at": format_rfc3339(session.expires_at),
        "byte_count": session.declared_byte_count,
        "sha256": session.declared_sha256,
        "format": session.format.value,
        "encoding": session.encoding.value,
        "decoded_byte_count": content.decoded_byte_count,
        "decoded_sha256": content.decoded_sha256,
    }


class ApplicationService:
    """Every capability this build can execute, behind one entry point."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        limits: EffectiveLimits,
        clock: Callable[[], datetime] = utc_now,
        managed_store: ManagedByteStore | None = None,
        model_gate: BoundedModelGate | None = None,
        task_management_unit_of_work: Callable[[], Any] | None = None,
        commitment_management_unit_of_work: Callable[[], Any] | None = None,
        constraint_management_unit_of_work: (
            Callable[[], ConstraintManagementUnitOfWork] | None
        ) = None,
        relationship_intelligence_enabled: bool = False,
        relationship_intelligence_writes_enabled: bool = False,
        relationship_memory_enabled: bool = False,
        knowledge_assertions_enabled: bool = False,
        lineage_enabled: bool = False,
        lineage_backfill_enabled: bool = False,
        program_reporting_enabled: bool = False,
        program_read_unit_of_work: Callable[[], ProgramReadUnitOfWork] | None = None,
        schedule_enabled: bool = False,
        schedule_unit_of_work: Callable[[], ScheduleUnitOfWork] | None = None,
        schedule_scenarios_enabled: bool = False,
        scenario_unit_of_work: Callable[[], ScenarioUnitOfWork] | None = None,
        scenario_cpm_runner: ScenarioCpmRunner | None = None,
        scenario_record_builders: ScenarioRecordBuilders | None = None,
        knowledge_discovery_client_ids: frozenset[str] = frozenset(),
        knowledge_operator_review_client_ids: frozenset[str] = frozenset(),
        knowledge_manager_client_ids: frozenset[str] = frozenset(),
        knowledge_checkpoint_signing_key: bytes | None = None,
        knowledge_checkpoint_seal_version: int = 1,
        relationship_identity_correction_enabled: bool = False,
        relationship_reenrichment_enabled: bool = False,
        producer_origins: ProducerOriginRegistry | None = None,
        gsqs_b0_ports: WorkflowPorts | None = None,
        goodnotes_pull_enabled: bool = False,
        goodnotes_canonical_semantic_writes_enabled: bool = False,
        goodnotes_pull_cursor_signing_key: bytes | None = None,
        goodnotes_pull_assignment_lease_seconds: int = 900,
        report_content_store: ReportContentStore | None = None,
        report_content_inline_max_bytes: int = INLINE_CONTENT_MAX_BYTES,
        report_preservation_store: ReportContentStore | None = None,
        report_transfer_staging: ReportTransferStaging | None = None,
        file_workspace: FileWorkspaceApplication | None = None,
        communications_enabled: bool = False,
        communications_identifier_version: str | None = None,
        communications_automated_senders: Sequence[str] = (),
        schedule_p6_enabled: bool = False,
        schedule_p6_unit_of_work: Callable[[], ScheduleP6UnitOfWork] | None = None,
        schedule_p6_limits: P6AdmissionLimits | None = None,
        project_reports_enabled: bool = False,
        meeting_transcripts_workspace_id: str | None = None,
        meeting_transcripts_prefix: str = DEFAULT_MEETING_TRANSCRIPTS_PREFIX,
    ) -> None:
        self._unit_of_work = unit_of_work
        #: PREPLOOP WP1: `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` and
        #: `MY_PA_MEETING_TRANSCRIPTS_PREFIX`. `None` -- the default -- is the
        #: attach off: `meetings.transcript.attach` answers `unavailable`, and so
        #: does an id that names no composed workspace (fail closed). The record
        #: read serves notes and every stored transcript either way.
        self._meeting_transcripts_workspace_id = meeting_transcripts_workspace_id
        self._meeting_transcripts_prefix = parse_path(
            meeting_transcripts_prefix, "meeting_transcripts_prefix"
        )
        self._meeting_records = MeetingRecordApplication()
        #: P6 XER import S7-4a (schedule XER import contract section 10.2):
        #: `MY_PA_SCHEDULE_P6_ENABLED` (never on in a restricted composition), the
        #: P6 unit of work (composed with the Schedule plane, `None` otherwise)
        #: and the section 7.7 limits. The 7 P6 names are served only while the
        #: Schedule plane is too, the switch is on and the factory composed
        #: (`_schedule_p6_is_composed`); every P6 handler answers `unsupported`
        #: first otherwise. The S5 reads serve P6 publications through the
        #: factory whatever the switch says (they disclose what is stored).
        self._schedule_p6_enabled = schedule_p6_enabled
        self._schedule_p6_unit_of_work = schedule_p6_unit_of_work
        self._schedule_p6_limits = schedule_p6_limits
        #: Project-report reads WP4P-S4 (design section 2.9):
        #: `MY_PA_PROJECT_REPORTS_ENABLED`. Off -- the default -- withholds the 5
        #: `project_reports.*` reads here and answers each `unsupported`
        #: (`_project_reports`).
        self._project_reports_enabled = project_reports_enabled
        #: Communications intelligence WP4-S5 (contract section 16, ruling D7):
        #: `MY_PA_COMMUNICATIONS_ENABLED`. Off -- the default -- withholds the 3
        #: `communications.*` reads here and answers each `unsupported`
        #: (`_communications`); the identifier version is the read setting
        #: `MY_PA_COMMUNICATIONS_IDENTIFIER_VERSION` (rulings D3, R10); `None`
        #: is the version ingestion writes.
        self._communications_enabled = communications_enabled
        self._communications_identifier_version = communications_identifier_version
        #: `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS` (WP5-2 V2-2), parsed: the
        #: senders `meetings.context.read` demotes. `communications.search` ignores it.
        self._communications_automated_senders = tuple(communications_automated_senders)
        #: Files workspace (files-workspace contract section 9): the handlers over
        #: the composed store, or `None` -- what an unset
        #: `MY_PA_FILES_WORKSPACE_ROOT` composes -- which withholds the 17
        #: `files.*` names here and answers each `unsupported` (`_files`).
        self._file_workspace = file_workspace
        #: WP05 C3: the report content store and the inline threshold. `None`
        #: -- what an unset `MY_PA_REPORT_CONTENT_ROOT` composes -- keeps every
        #: report content inline and refuses decoded content above the
        #: threshold, and a gzip upload whose gunzipped bytes are above it
        #: (`invalid_request` `content`, `max_bytes`); a composed
        #: store holds it as `managed_blob`. Both reach the repository as
        #: explicit arguments of `publish`/`update` (C4) and the store the
        #: standalone read's verification (C5); nothing else reads them.
        if (
            type(report_content_inline_max_bytes) is not int
            or not 1 <= report_content_inline_max_bytes <= INLINE_CONTENT_MAX_BYTES
        ):
            raise ValueError("the report content inline threshold is out of bounds")
        self._report_content_store = report_content_store
        #: WP05b H4: the report content store over the `preservation` namespace,
        #: where a hold placement writes its sealed copy. `None` (no
        #: `MY_PA_REPORT_CONTENT_ROOT`) refuses every placement (`unavailable`,
        #: `preservation_store`); nothing else reads it.
        self._report_preservation_store = report_preservation_store
        #: WP06 T13/T14: the transfer staging over the `transfer` namespace.
        #: `None` (no `MY_PA_REPORT_CONTENT_ROOT`) withholds the four upload
        #: capabilities; `reports.transfer.read_chunk` needs no staging.
        self._report_transfer_staging = report_transfer_staging
        self._report_content_inline_max_bytes = report_content_inline_max_bytes
        #: WP05 corrective B-4: how far a gzip upload is inflated. Without a
        #: store nothing above the inline threshold can be placed, so nothing
        #: above it is ever inflated: the bound applies to the gunzipped bytes
        #: (the memory guard), so a store-less server refuses (`too_large`)
        #: pretty-printed JSON whose gunzipped text exceeds the threshold even
        #: when its canonical form would fit; the describe text says so.
        self._report_content_decode_limit: int = (
            MAX_DECODED_CONTENT_BYTES
            if report_content_store is not None
            else report_content_inline_max_bytes
        )
        self._limits = _effective_limits(limits)
        self._clock = clock
        #: The managed-document byte store, or `None` in a process that was never
        #: told where managed bytes go. `None` is the default because that is
        #: what an unconfigured `MY_PA_MANAGED_DOCUMENT_ROOT` produces, and a
        #: build with no managed plane must publish no managed capability rather
        #: than publish six a caller cannot reach.
        self._managed_store_or_none = managed_store
        #: Whether this build serves the relationship-intelligence entity plane.
        #: Default `False`, and the default is the point: this family reads who
        #: a person is, and `adapters.mcp.remote` derives
        #: the remote tool profile from `Capability` with no per-capability
        #: exclusion list — so a non-operator read joins the remote surface the
        #: moment it becomes available. Withholding it here is the one mechanism
        #: this repository already proves end to end against a real child
        #: process, and it keeps `capabilities.get`, `tools/list`, and the remote
        #: profile agreeing about what exists.
        self._relationship_intelligence_enabled = relationship_intelligence_enabled
        #: Whether this build serves the entity plane's *write* half. Default
        #: `False`, and independent of the flag above for the reason
        #: `MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED` exists: reading who a
        #: person is and deciding it are different authorities, and an operator
        #: who wants the first should not have to accept the second. A build that
        #: set this without the plane does not reach here -- `bootstrap.settings`
        #: refuses to start -- so this flag narrows an already-composed plane and
        #: never widens an absent one.
        self._relationship_intelligence_writes_enabled = relationship_intelligence_writes_enabled
        self._relationship_memory_enabled = relationship_memory_enabled
        #: KLP-WP-03: whether this build serves the Knowledge Assertion plane.
        #: Default `False`, the failing-closed direction, and it needs the entity
        #: plane as well (`Settings._check` refuses the switch without it): an
        #: assertion's Entity subject is proven by reading the entity tables.
        self._knowledge_assertions_enabled = knowledge_assertions_enabled
        #: Record lineage S1 (contract section 7.5): whether this build serves the
        #: lineage plane. Default `False`; no dependency on another switch. Off
        #: withholds every `_LINEAGE_CAPABILITIES` name here, and each lineage
        #: handler asks again first (`_lineage_plane`), before authority or
        #: reservation, because the HTTP transport routes into `_HANDLERS`.
        self._lineage_enabled = lineage_enabled
        #: Record lineage S3 (contract section 7.7): the backfill sub-switch.
        #: Default `False`. The two operator-only backfill capabilities are served
        #: only while this *and* `lineage_enabled` are on, so enabling lineage
        #: never enables a backfill; each backfill handler asks again
        #: (`_lineage_backfill_plane`) after `_lineage_plane`.
        self._lineage_backfill_enabled = lineage_backfill_enabled
        #: Record lineage S4 (contract section 7.6): the Program-reporting
        #: sub-switch. Default `False`. The 7 S4 capabilities are served only
        #: while this *and* `lineage_enabled` are on; each S4 handler asks again
        #: (`_program_plane`) before any read.
        self._program_reporting_enabled = program_reporting_enabled
        #: Record lineage S4 (contract section 6.3): the Program read unit of work
        #: on its own pool, or `None` -- then the 2 Program reads are withheld.
        self._program_read_unit_of_work = program_read_unit_of_work
        #: CPM Workbench S5b-2 (worker contract section 3.1): the Schedule switch
        #: and the Schedule unit-of-work factory, `None` unless the gateway
        #: composed it (switch on, no restricted `data_engine`). Both default
        #: off; `available_capabilities` withholds the 7 Schedule names and every
        #: Schedule handler answers `unsupported` unless both are present.
        self._schedule_enabled = schedule_enabled
        self._schedule_unit_of_work = schedule_unit_of_work
        #: Schedule Scenarios S6-3 (schedule-scenarios contract section 15.8): the
        #: plane switch and the 3 plane ports, `None` unless the gateway composed
        #: them (both switches on, no restricted `data_engine`). The plane is
        #: served only while the Schedule plane is too; `available_capabilities`
        #: withholds the 26 names and every plane handler answers `unsupported`
        #: otherwise.
        self._schedule_scenarios_enabled = schedule_scenarios_enabled
        self._scenario_unit_of_work = scenario_unit_of_work
        self._scenario_cpm_runner = scenario_cpm_runner
        self._scenario_record_builders = scenario_record_builders
        #: KLP-WP-04 (R6 section 6.1): the exact discovery allowlist the second
        #: service gate reads. Empty -- the default -- refuses every submit and
        #: checkpoint, so an unconfigured build fails closed for the role.
        self._knowledge_discovery_client_ids = frozenset(knowledge_discovery_client_ids)
        #: KLP-WP-04 slice C (R6 section 3.2): the exact operator-review allowlist,
        #: the only input that can make a remote Knowledge decision
        #: `remote_operator_attested`. Empty by default (operator decision
        #: KLP-OD-005), so every remote client is an ordinary reviewer.
        self._knowledge_operator_review_client_ids = frozenset(knowledge_operator_review_client_ids)
        #: KLP Step 8: the exact Knowledge Manager allowlist. It widens exactly two
        #: server-side rules: the submit/checkpoint gate admits a manager client as
        #: well as a discovery client, and `derive_knowledge_review_authority`
        #: attests a manager's remote Knowledge decision `remote_operator_attested`.
        #: Empty by default, so an unconfigured build binds no manager.
        self._knowledge_manager_client_ids = frozenset(knowledge_manager_client_ids)
        #: KLP-WP-04 slice B3 (R6 section 7): the checkpoint signing key and seal
        #: version. `None` -- the default -- refuses every checkpoint `unsupported`,
        #: so a build with no key never stores or serves an unsealed envelope.
        self._knowledge_checkpoint_seal = (
            None
            if knowledge_checkpoint_signing_key is None
            else CheckpointSeal(
                key=knowledge_checkpoint_signing_key,
                seal_version=knowledge_checkpoint_seal_version,
            )
        )
        # The third gate, and it is the narrowest. `_identity_correction_plane`
        # is the floor every one of its handlers asks; `available_capabilities`
        # is what `capabilities.get` and the MCP tool list read. Default `False`
        # for the reason the two above it default `False`: a composition root
        # that has not said the operation is composed gets a process that does
        # not serve it.
        self._relationship_identity_correction_enabled = relationship_identity_correction_enabled
        # Registration is an internal consequence of already-authorized writes,
        # never a separately published capability. Default closed keeps legacy
        # and non-RI compositions from reaching the additive queue.
        self._relationship_reenrichment_enabled = relationship_reenrichment_enabled
        self._gsqs_b0_ports = gsqs_b0_ports
        self._goodnotes_pull_enabled = goodnotes_pull_enabled
        self._goodnotes_canonical_semantic_writes_enabled = (
            goodnotes_canonical_semantic_writes_enabled
        )
        self._goodnotes_pull_cursor_signing_key = goodnotes_pull_cursor_signing_key
        raw_assignment_lease_seconds: object = goodnotes_pull_assignment_lease_seconds
        if (
            isinstance(raw_assignment_lease_seconds, bool)
            or not isinstance(raw_assignment_lease_seconds, int)
            or not 60 <= goodnotes_pull_assignment_lease_seconds <= 86400
        ):
            raise ValueError("GoodNotes pull assignment lease must be 60 to 86400 seconds")
        self._goodnotes_pull_assignment_lease_seconds = goodnotes_pull_assignment_lease_seconds
        if goodnotes_pull_enabled and goodnotes_pull_cursor_signing_key is None:
            raise ValueError("enabled GoodNotes pull requires a signing key")
        #: Explicit production composition of the optional proposal plane. The
        #: default gate is disabled; an enabled gate cannot be constructed
        #: without its local provider and canonical Review router.
        self._model_gate = model_gate or BoundedModelGate()
        self._producer_origins = producer_origins or ProducerOriginRegistry()
        #: WP-27's application service, held rather than built per request: it is
        #: stateless, takes its ports as arguments, and constructing one per call
        #: would say it held something.
        self._managed = ManagedDocumentService()
        self._memory = RelationshipMemoryService()
        #: WP-MTG-03's Meeting use cases, held for the reason `_managed` and
        #: `_memory` are: stateless, no clock and no transaction of its own. Every
        #: Meeting handler hands it the unit of work `invoke` already opened, so
        #: its reservation, locks, writes, receipts and completion commit or roll
        #: back with that one transaction. Meeting is core: no switch and no
        #: composition condition withholds it, so `available_capabilities` has no
        #: Meeting branch.
        self._meetings = MeetingApplication()
        self._meeting_reconciliation = MeetingProviderReconciliation(self._meetings)
        #: Record lineage S1's Issue use cases, held on the same terms as
        #: `_meetings`: stateless, no clock, no transaction of its own.
        self._issues = IssueApplication()
        #: Record lineage S1's memberships, associations and reverse read, on
        #: the same terms.
        self._record_lineage = RecordLineageApplication()
        self._issue_handoffs = IssueHandoffApplication()
        self._issue_work = IssueWorkApplication()
        #: WP-RI-A-02's entity authoring service, held for the reason the two
        #: above are: it is stateless and takes its port as an argument.
        self._entity_authoring = EntityAuthoringService()
        #: WP-RI-A-03's directed-write service, held on the same terms: it is
        #: stateless, takes its port as an argument, and constructing one per
        #: call would say it held something.
        self._directed = EntityDirectedService()
        #: `RI-ENT-WP-11`'s record-family writes. Composed unconditionally
        #: beside `_directed`, for the reason that one is: the switches that
        #: decide whether this plane is served are read at the handler, not at
        #: composition, so a service holding the writer and refusing to reach
        #: it is the shape every other gated plane here already has.
        self._family_writes = EntityFamilyWriteService()
        #: WP-TM-02's task management service, held rather than built per request:
        #: it is stateless, takes its own unit-of-work factory as an argument, and
        #: constructing one per call would say it held something. The factory is
        #: optional and defaults to None; if not supplied, task mutation handlers
        #: will raise `InternalError` rather than attempting to use it.
        self._task_management_unit_of_work = task_management_unit_of_work
        self._tasks = (
            TaskManagementService(unit_of_work=task_management_unit_of_work, clock=clock)
            if task_management_unit_of_work is not None
            else None
        )
        self._commitment_management_unit_of_work = commitment_management_unit_of_work
        self._commitments = (
            CommitmentManagementService(
                unit_of_work=commitment_management_unit_of_work, clock=clock
            )
            if commitment_management_unit_of_work is not None
            else None
        )
        #: PC-CM-IMP-WP04. The factory for one Constraint Management transaction,
        #: held rather than opened: `ApplicationService` opens one per request,
        #: never a shared one, exactly as the task and commitment planes do.
        #: Optional and defaulting to `None` on the same terms as those two --
        #: `bootstrap.gateway` supplies it unconditionally, under every settings
        #: shape, so a real build always has it; a service constructed without
        #: one refuses the six reads rather than answering from nothing.
        self._constraint_management_unit_of_work = constraint_management_unit_of_work
        #: WP03's read service, held rather than built per request for the reason
        #: `_managed` and `_memory` are: it is a stateless frozen dataclass that
        #: takes its repository as an argument, and constructing one per call
        #: would say it held something. Every derived flag, count, group and
        #: cursor the six reads return is decided in there and nowhere here.
        self._constraint_reads = ConstraintReadService()
        #: PC-CM-IMP-WP07. WP06's one canonical mutation entry point, built from
        #: the same factory the reads use and held for the same reason the
        #: commitment plane holds its service: it is what a composed build has
        #: and a build without the factory does not. `None` here is exactly the
        #: condition `available_capabilities` withholds the twelve authoring
        #: names under, so `tools/list` and `tools/call` cannot disagree.
        self._constraint_mutation_service = (
            ConstraintManagementService(
                unit_of_work=constraint_management_unit_of_work, clock=clock
            )
            if constraint_management_unit_of_work is not None
            else None
        )
        #: PC-CM-RUN01-WP05. The Project Controls configuration plane, built from
        #: the same factory and held on the same condition as the two above. It
        #: is a separate service rather than a pair of methods on the mutation
        #: service because its subject is a Project's settings row and not a
        #: Constraint: it takes the canonical Project lock, writes its own
        #: ledger, and shares no transaction shape with `_mutate`.
        self._project_controls_configuration = (
            ProjectControlsConfigurationService(
                unit_of_work=constraint_management_unit_of_work, clock=clock
            )
            if constraint_management_unit_of_work is not None
            else None
        )

    @property
    def available_capabilities(self) -> frozenset[Capability]:
        """What this composed process can actually execute.

        `_HANDLERS` is what this build *implements* and is fixed at import. This
        is what it can *serve*, which is smaller whenever a capability needs
        something the composition root did not supply — the six `documents.`
        names in a process with no managed root, and the fifty-five `entities.` names
        in one that has not enabled the relationship plane. It is one answer with
        two readers: `capabilities.get` publishes it, and the MCP transport
        publishes the tools derived from it, so a client's tool list and the
        manifest cannot disagree about what exists.
        """
        served = frozenset(_HANDLERS)
        if self._managed_store_or_none is None:
            served -= _MANAGED_CAPABILITIES
        # WP06 T14: an upload is served only where it can complete -- with a
        # report content store (a transfer may exceed the inline threshold) AND
        # the transfer staging it stages chunks in.
        if self._report_content_store is None or self._report_transfer_staging is None:
            served -= _REPORT_TRANSFER_UPLOAD_CAPABILITIES
        # Files workspace (contract section 9): no composed store, no `files.*` name.
        if self._file_workspace is None:
            served -= FILE_WORKSPACE_CAPABILITIES
        # Communications intelligence WP4-S5 (ruling D7): the read switch withholds
        # the 3 `communications.*` reads -- and, WP5-S5 (ruling D2),
        # `meetings.context.read` -- from `capabilities.get`, readiness, the MCP
        # tool list, the remote profile and the ChatLLM composition.
        if not self._communications_enabled:
            served -= _COMMUNICATIONS_CAPABILITIES
        # Project-report reads WP4P-S4 (design section 2.9): the read switch
        # withholds the 5 `project_reports.*` reads from `capabilities.get`,
        # readiness, the MCP tool list, the remote profile and the ChatLLM
        # composition.
        if not self._project_reports_enabled:
            served -= _PROJECT_REPORTS_CAPABILITIES
        if not self._relationship_intelligence_enabled:
            served -= _ENTITY_CAPABILITIES
        # The write half, narrowed separately. Subtracted after the line above
        # rather than folded into it, because the two answer different questions
        # and a build can be in either state: the plane off withholds the
        # whole `entities.` family, and the plane on with writes off withholds
        # `_ENTITY_WRITE_CAPABILITIES` out of it.
        if not self._relationship_intelligence_writes_enabled:
            served -= _ENTITY_WRITE_CAPABILITIES
        # Two conditions, not one. The plane needs its own switch *and* the
        # entity plane, because a memory's subject is an Entity and the
        # repository proves ownership of it by reading `knowledge.entities`.
        if not (self._relationship_intelligence_enabled and self._relationship_memory_enabled):
            served -= _RELATIONSHIP_MEMORY_CAPABILITIES
        # KLP-WP-03 (KLP-AC-083): the Knowledge plane's switch, conjoined with
        # the entity plane its subjects belong to. Off withholds every Knowledge Assertion name
        # from `capabilities.get`, the MCP tool list and -- because the
        # `knowledge_assertion` family's reads are among them -- the Record Event
        # feed's visible families (KLP-AC-141).
        if not (self._knowledge_assertions_enabled and self._relationship_intelligence_enabled):
            served -= _KNOWLEDGE_ASSERTION_CAPABILITIES
        # Record lineage S1 (contract section 7.5): its own switch withholds every
        # lineage name from `capabilities.get`, readiness, the MCP tool list and
        # the ChatLLM profile.
        if not self._lineage_enabled:
            served -= _LINEAGE_CAPABILITIES
        # Record lineage S3 (contract section 7.7): the backfill sub-switch,
        # subtracted after the lineage line as the entity write half is, so the
        # two backfill names need both switches.
        if not (self._lineage_enabled and self._lineage_backfill_enabled):
            served -= _LINEAGE_BACKFILL_CAPABILITIES
        # Record lineage S4 (contract section 7.6), on the S3 backfill precedent:
        # the 7 Program-reporting names need both switches; the 2 Program reads
        # also need the entity plane (their subjects are Entities) and the
        # Program read factory, and the overview the Constraint plane.
        if not (self._lineage_enabled and self._program_reporting_enabled):
            served -= _PROGRAM_REPORTING_CAPABILITIES
        if not (
            self._relationship_intelligence_enabled and self._program_read_unit_of_work is not None
        ):
            served -= _PROGRAM_READ_CAPABILITIES
        if self._constraint_management_unit_of_work is None:
            served -= {Capability.PROGRAMS_OVERVIEW}
        # CPM Workbench S5b-2 (contract section 3.1): its own switch and the
        # Schedule factory (absent in a restricted composition) withhold the 7
        # Schedule names from `capabilities.get`, readiness, the MCP tool list,
        # the remote profile, the facade and the ChatLLM composition.
        if not (self._schedule_enabled and self._schedule_unit_of_work is not None):
            served -= _SCHEDULE_CAPABILITIES
        # Schedule Scenarios S6-3 (contract section 15.8): the plane switch on top
        # of the Schedule plane, and the 3 plane ports, withhold the 26 names.
        if not (
            self._schedule_enabled
            and self._schedule_unit_of_work is not None
            and self._schedule_scenarios_enabled
            and self._scenario_unit_of_work is not None
            and self._scenario_cpm_runner is not None
            and self._scenario_record_builders is not None
        ):
            served -= _SCHEDULE_SCENARIO_CAPABILITIES
        # P6 XER import S7-4a (contract section 10.2): the P6 switch on top of the
        # Schedule plane, and the P6 factory, withhold the 7 P6 names from
        # `capabilities.get`, readiness, the MCP tool list, the remote profile,
        # the facade and the ChatLLM composition.
        if not (
            self._schedule_enabled
            and self._schedule_unit_of_work is not None
            and self._schedule_p6_enabled
            and self._schedule_p6_unit_of_work is not None
        ):
            served -= _SCHEDULE_P6_CAPABILITIES
        # A proposal surface without a trusted server registration would
        # advertise a write every authenticated caller can only be denied.
        # Withhold both producer capabilities when composition has no exact
        # producer identity; per-Principal resolution still fails closed.
        if not self._producer_origins.has_registrations:
            served -= _PRODUCER_CAPABILITIES
        # Governed identity correction, narrowed separately again. Its own switch
        # requires the write switch, which requires the plane switch, and
        # `Settings._check` refuses a process configured otherwise -- so the three
        # subtractions above have already removed these names whenever a lower
        # gate is off, and this line is what a build with every lower gate on still
        # has to pass. Written as its own condition rather than folded into the
        # write subtraction because the two answer different questions and a
        # build can be in either state.
        if not self._relationship_identity_correction_enabled:
            served -= _IDENTITY_CORRECTION_CAPABILITIES
        if not self._goodnotes_pull_enabled:
            served -= _GOODNOTES_PULL_CAPABILITIES
        # The Constraint read plane, withheld on composition rather than on a
        # switch: there is no `MY_PA_` variable that turns it off, and the one
        # thing it needs is the unit-of-work factory a composition root either
        # handed over or did not.
        if self._constraint_management_unit_of_work is None:
            served -= _CONSTRAINT_CAPABILITIES
            # The authoring half, subtracted beside the read half and under the
            # same condition rather than folded into it: the two are separate
            # sets because they are separate grants, and a later build that
            # composes one without the other must be able to say so here rather
            # than by editing a single fused constant (PC-CM-IMP-WP07).
            served -= _CONSTRAINT_AUTHORING_CAPABILITIES
            served -= _CONSTRAINT_SYNC_CAPABILITIES
        return served

    def invoke(
        self,
        metadata: RequestMetadata,
        command: Command,
        *,
        principal: Principal,
        transport: CaptureTransport = CaptureTransport.LOCAL,
        capability_grants: frozenset[tuple[Capability, Purpose | None]] | None = None,
        authenticated_client_id: str | None = None,
        operator_surface: OperatorSurface | None = None,
    ) -> ResponseEnvelope:
        """Execute one request and return the envelope describing what happened.

        `principal` is authenticated context supplied by the composition root.
        `metadata.principal_id` is correlation input and is deliberately not
        consulted: a caller-supplied identity is never trusted alone
        (`docs/specs` section 8.2).

        `transport` is the second thing the composition root supplies and the
        caller cannot (WP-10): how the request reached this process. It defaults
        to `LOCAL`, which is what the loopback gateway, MCP over stdio and the
        CLI all are, and the authenticated remote ingress passes
        `REMOTE_CLIENT`. It is provenance the capture plane stores and it
        authorizes nothing — the whole point of routing a remote submission
        through this method is that it takes the *same* path as a local one, and
        a transport that could change what a request is permitted to do would be
        a second capture path wearing the first one's name.

        `capability_grants` is the third server-derived input. `None` means
        local composition and does not restrict searchable planes.
        A non-`None` set is the authenticated remote grant set and is never
        read from the request payload. `context.prepare` intersects it with
        per-plane read capabilities so a `context.prepare` grant does not
        implicitly search every plane the Principal can read.

        `operator_surface` (KLP-WP-04, R6 section 3.2) is stamped only by the
        CLI adapter and the HTTP gateway's `invoke` route. It reaches exactly
        one rule, `derive_knowledge_review_authority`; together with a remote
        transport, a client or a grant ceiling it is refused before anything is
        recorded, and the request answers `internal_error`.

        **No exception leaves this method.** The first two handlers classify what
        this layer already understands. The third is a terminal catch, and it is
        deliberate rather than defensive: a `SQLAlchemyError` escaping an
        unwrapped statement carries the statement and its bound parameters, and
        letting one out of here would put the obligation to catch it — and the
        redaction that obligation implies — on every transport that WP-4B writes.
        A response is built in exactly one place, so the failure classification
        has to be in that place too.

        `InternalError` is constructed *outside* the handler, so the exception it
        replaces is not left in its `__context__`. That is the same discipline the
        persistence and provider layers apply, and here it is what keeps a
        rendered traceback of the public error from carrying the driver message
        the catch exists to withhold. Nothing of the original reaches the payload
        either way: `problem_detail` reads a code and a closed token set, and
        there is no path from an exception's text to a `ProblemDetail`.

        `Exception` and not `BaseException`: a `KeyboardInterrupt` or a
        `SystemExit` is the operator stopping the process, and converting that
        into a 500-shaped answer would be this method deciding something it has
        no business deciding.
        """
        correlation_id = issue_identifier(IdKind.CORRELATION)
        started_at = self._clock()
        failure: ApplicationError | None = None
        result: _Result | None = None
        unclassified = False
        try:
            result = self._run(
                metadata,
                command,
                principal=principal,
                correlation_id=correlation_id,
                at=started_at,
                transport=transport,
                capability_grants=capability_grants,
                authenticated_client_id=authenticated_client_id,
                operator_surface=operator_surface,
            )
        except ApplicationError as error:
            failure = error
        except PortError as error:
            # A port failure raised outside a translated block — from the shared
            # authorization path's own reads, for instance — still has to reach
            # the caller as a classified public error rather than as a crash.
            # KLP-WP-04 (R6 section 8.4): a port error re-raised over a deadlock or
            # serialization victim (kept in `__context__`) is that conflict.
            failure = (
                ConflictError() if transaction_conflict_in_chain(error) else _port_failure(error)
            )
        except Exception as error:
            # KLP-WP-04 (R6 section 8.4): an unwrapped write port or the COMMIT
            # itself can still surface a deadlock / serialization victim, directly
            # or kept in `__context__` by a `raise ... from None`. That is a
            # classified `conflict`; anything else here is not classified, so
            # nothing about it is safe to report beyond that the request did not
            # complete. Only the classification leaves this block.
            if transaction_conflict_in_chain(error):
                failure = ConflictError()
            else:
                unclassified = True
        if unclassified:
            failure = InternalError()
        if failure is not None:
            return ResponseEnvelope(
                request_id=metadata.request_id,
                correlation_id=correlation_id,
                completed_at=self._clock(),
                error=problem_detail(failure, correlation_id=correlation_id),
            )
        if result is None:
            raise InternalError()
        return ResponseEnvelope(
            request_id=metadata.request_id,
            correlation_id=correlation_id,
            completed_at=self._clock(),
            result=result.payload,
            disclosure=result.disclosure,
        )

    def _run(
        self,
        metadata: RequestMetadata,
        command: Command,
        *,
        principal: Principal,
        correlation_id: str,
        at: datetime,
        transport: CaptureTransport = CaptureTransport.LOCAL,
        capability_grants: frozenset[tuple[Capability, Purpose | None]] | None = None,
        authenticated_client_id: str | None = None,
        operator_surface: OperatorSurface | None = None,
    ) -> _Result:
        """Authorize, then execute, then commit — or refuse and still commit.

        The capability is checked against the command before anything else. The
        two arrive from a transport separately, and a request whose metadata
        declares one capability while its payload performs another would be
        authorized against the declaration; there is no reading of that which is
        a valid request.

        The check runs *inside* the transaction, which it did not before. It is a
        security-relevant refusal — the whole of what it guards is a request
        being authorized as one capability and executed as another — and
        `AGENTS.md` section 5 requires a denied attempt to produce a
        proportionate audit event. Checking it before the transaction opened
        produced none at all, which a reviewer measured. The capability recorded
        is the *declared* one, because that is what authority would have been
        evaluated against.

        Both refusals return out of the block normally rather than raising from
        inside it, and for the same reason: raising would roll the record of the
        refusal back along with everything else.
        """
        mismatch = metadata.capability is not command.capability
        committed_conflict: ConflictError | None = None
        served: _Result | None = None
        # WP05 corrective B-4: a gzip report content is decoded under the
        # process-wide permit, taken before the unit of work opens.
        with _report_content_decode_permit(command), self._unit_of_work() as unit_of_work:
            if mismatch:
                unit_of_work.audit.record(
                    AuditEvent(
                        audit_id=issue_identifier(IdKind.AUDIT),
                        correlation_id=correlation_id,
                        principal_id=principal.principal_id,
                        capability=metadata.capability,
                        purpose=metadata.purpose,
                        # `failed` rather than `denied`: no policy decision was
                        # reached, so there is no `DenialReason` to name and
                        # inventing one would misreport why the request stopped.
                        outcome=AuditOutcome.FAILED,
                        policy_version=POLICY_VERSION,
                        recorded_at=at,
                    )
                )
            else:
                authorization = authorize(
                    unit_of_work,
                    principal=principal,
                    purpose=metadata.purpose,
                    command=command,
                    correlation_id=correlation_id,
                    request_id=metadata.request_id,
                    at=at,
                    transport=transport,
                    capability_grants=capability_grants,
                    authenticated_client_id=authenticated_client_id,
                    operator_surface=operator_surface,
                )
                if authorization.allowed:
                    try:
                        result = _HANDLERS[command.capability](
                            self, unit_of_work, authorization, command
                        )
                        if (
                            command.capability in _LINEAGE_CAPABILITIES
                            and authorization.capability_grants is not None
                        ):
                            # S3.1 section 4.3: a remote caller sees that a fact is
                            # client-identified, never which OAuth client wrote it.
                            result = replace(result, payload=withhold_client_ids(result.payload))
                        if (
                            self._relationship_reenrichment_enabled
                            and command.capability.value in TRIGGERS_BY_MUTATION_CAPABILITY
                            and command.capability.value not in _DIRECT_REENRICHMENT_CAPABILITIES
                        ):
                            _register_reenrichment_result(
                                unit_of_work.reenrichment,
                                result=result,
                                principal_id=authorization.principal.principal_id,
                                capability=command.capability.value,
                                policy_version=POLICY_VERSION,
                                at=authorization.at,
                            )
                        # Leaving the block normally commits; the result is
                        # returned only after that (WP06: the post-commit hook).
                        served = result
                    except _CommitRejectedConflictError as conflict:
                        # The handler raises this marker only after verifying a
                        # REJECTED receipt whose before/after/current versions
                        # are identical. Leaving normally commits that receipt;
                        # no generic ApplicationError receives this treatment.
                        committed_conflict = conflict.failure
                        # WP-RE-02 (G1-TX-006): a committed refusal commits
                        # no Record Event. Anything staged here is a defect, and
                        # raising rolls the whole transaction back.
                        if unit_of_work.record_events.pending_count:
                            raise InternalError() from None
        if served is not None:
            for session_id in served.discard_transfer_session_ids:
                self._discard_staged_transfer(session_id)
            return served
        # Reached only after the transaction committed, which is what preserves
        # the audit event recording the refusal.
        if mismatch:
            raise InvalidRequestError(SafeDetail.SUBJECT)
        if committed_conflict is not None:
            raise committed_conflict
        raise DeniedError()

    # ---- the source and knowledge planes -----------------------------------

    @staticmethod
    def _refuse_an_issue_situation(
        unit_of_work: UnitOfWork, principal_id: str, situation_id: str | None
    ) -> None:
        """Refuse an Issue named as a Work `situation_id` (S1 contract section 8, F04).

        Principal-scoped: a foreign or absent `sit_` resolves to nothing here and
        keeps answering exactly what it answered before S1; a context Situation
        passes unchanged. Only this Principal's Issue is `invalid_request` /
        `situation_id`, whatever the lineage switch says.
        """
        if situation_id is None:
            return
        with _translated():
            situation = unit_of_work.situations.get_situation(principal_id, situation_id)
        if situation is not None and situation.kind is SituationKind.ISSUE_WORKSTREAM:
            raise InvalidRequestError(SafeDetail.SITUATION_ID)

    @staticmethod
    def _require_work_evidence(unit_of_work: UnitOfWork, principal_id: str, reference: str) -> None:
        """Fail closed unless Work evidence belongs to this Principal.

        The repository performs a metadata-only existence/state check.  This
        layer receives one boolean and therefore cannot accidentally expose
        capture or assertion content in a Work response or error.
        """
        try:
            with _translated():
                valid = unit_of_work.captures.accepts_work_evidence_reference(
                    reference, principal_id=principal_id
                )
        except CaptureWithdrawnError:
            raise DeniedError(SafeDetail.CAPTURE_WITHDRAWN) from None
        if not valid:
            raise InvalidRequestError(SafeDetail.INVALID_EVIDENCE_REFERENCE)

    @staticmethod
    def _require_current_counterparty(
        unit_of_work: UnitOfWork, principal_id: str, entity_id: str
    ) -> None:
        """Fail closed unless ``entity_id`` is a current counterparty Entity here.

        Current means an `active` `person` or `organization` Entity in this
        Principal's partition. The repository intentionally returns the same
        ``None`` for an absent, foreign, wrong-type, or no-longer-current
        Entity. Preserving that collapse here prevents a Commitment write from
        becoming an identity-enumeration side channel.
        """
        with _translated():
            # The Entity-mutation scope lock first, so this write and an
            # identity merge of the same Entity serialize (see
            # `CommitmentManagementRepository.serialize_counterparty`).
            unit_of_work.commitments.serialize_counterparty(principal_id, entity_id)
            counterparty = unit_of_work.commitments.counterparty(principal_id, entity_id)
        if counterparty is None:
            raise NotFoundError(SafeDetail.COUNTERPARTY_ENTITY_ID)

    @classmethod
    def _require_repointed_counterparty(
        cls,
        unit_of_work: UnitOfWork,
        principal_id: str,
        current: Commitment,
        requested_entity_id: str | None,
    ) -> None:
        """Validate the counterparty only when an update actually re-points it.

        Restating the stored counterparty is not a re-point: an Entity that
        stopped being current after the Commitment named it must not lock the
        obligation against every later edit (the web edit form always resends
        the stored value). A different Entity is validated, under the
        Entity-mutation scope lock, exactly as a create's is.
        """
        if requested_entity_id is None or requested_entity_id == current.counterparty_entity_id:
            return
        cls._require_current_counterparty(unit_of_work, principal_id, requested_entity_id)

    def _require_commitment_create_eligibility(
        self,
        unit_of_work: UnitOfWork,
        principal_id: str,
        *,
        evidence_ref: str,
        counterparty_entity_id: str,
        situation_id: str | None = None,
    ) -> None:
        self._refuse_an_issue_situation(unit_of_work, principal_id, situation_id)
        self._require_work_evidence(unit_of_work, principal_id, evidence_ref)
        self._require_current_counterparty(unit_of_work, principal_id, counterparty_entity_id)

    def _schedule_is_composed(self) -> bool:
        """Whether the Schedule plane is served: its switch and its factory (contract 3.1)."""
        return self._schedule_enabled and self._schedule_unit_of_work is not None

    def _schedule_p6_is_composed(self) -> bool:
        """Whether the 7 P6 names are served (schedule XER import contract 10.2)."""
        return (
            self._schedule_is_composed()
            and self._schedule_p6_enabled
            and self._schedule_p6_unit_of_work is not None
        )

    def _scenario_plane_is_composed(self) -> bool:
        """Whether the Schedule Scenarios plane is effective (contract section 15.8).

        Its switch on top of the Schedule plane, and the composed plane ports.
        """
        return (
            self._schedule_is_composed()
            and self._schedule_scenarios_enabled
            and self._scenario_unit_of_work is not None
            and self._scenario_cpm_runner is not None
            and self._scenario_record_builders is not None
        )

    def _fallback_worker_planes(self) -> tuple[str, ...]:
        """The planes reported `unavailable` when no worker-health read exists.

        The same planes the SQL worker-health read enumerates (contract section
        3.2, surface 4): `schedule` only while the Schedule plane is served.
        """
        if self._schedule_is_composed():
            return ("capture", "enrollment", "schedule")
        return ("capture", "enrollment")

    def _capabilities_get(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetCapabilities
    ) -> _Result:
        """What this build supports, derived from what it has wired *and composed*.

        `available_capabilities` rather than `_HANDLERS`: a process with no
        managed root has the six `documents.` handlers compiled in and cannot
        serve one, and publishing a name a caller is then refused for would be
        the manifest describing a different build than the one running.
        """
        manifest = build_capability_manifest(
            implemented=self.available_capabilities, limits=self._limits
        )
        try:
            worker_planes = [
                {
                    "plane": plane.plane,
                    "state": plane.state,
                    "backlog": plane.backlog,
                    "dead_lettered": plane.dead_lettered,
                    "last_heartbeat_at": (
                        None
                        if plane.last_heartbeat_at is None
                        else plane.last_heartbeat_at.isoformat()
                    ),
                }
                for plane in unit_of_work.worker_health.for_principal(
                    authorization.principal.principal_id
                )
            ]
        except NotImplementedError:
            # Older/in-memory compositions have no worker plane. Unknown is not
            # healthy and cannot silently become it.
            worker_planes = [
                {
                    "plane": plane,
                    "state": "unavailable",
                    "backlog": None,
                    "dead_lettered": None,
                    "last_heartbeat_at": None,
                }
                for plane in self._fallback_worker_planes()
            ]
        readiness = build_readiness_report(manifest, model_route=self._model_gate.route)
        unhealthy_workers = [
            plane
            for plane in worker_planes
            if plane["state"] == "unavailable"
            or (plane["state"] in {"worker_absent", "worker_stale"} and plane["backlog"])
            or (isinstance(plane["dead_lettered"], int) and plane["dead_lettered"] > 0)
        ]
        if unhealthy_workers:
            readiness = ReadinessReport(
                state=ReadinessState.DEGRADED,
                implemented_capabilities=readiness.implemented_capabilities,
                limitations=(
                    *readiness.limitations,
                    "Worker-plane health is unavailable, stale, absent for queued work, or "
                    "reports dead-lettered work; inspect worker_planes.",
                ),
            )
        return _Result(
            payload={
                "manifest": manifest.to_canonical_dict(),
                "readiness": readiness.to_canonical_dict(),
                "worker_planes": worker_planes,
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _sources_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListSources
    ) -> _Result:
        """The immediate children of one container, bounded by the page size.

        Immediate children only, and one page of them. Nothing here recurses: a
        caller that wants a subtree asks for one level at a time and decides for
        itself when to stop, so no single request can walk a volume
        (`docs/specs` section 9.2). One row past the page is fetched so that
        truncation is a fact rather than a guess.
        """
        enrollment = self._one_enrollment(authorization, command.source_id, command.enrollment_id)
        provider = self._provider(unit_of_work, command.source_id)
        page_size = self._page_size(command.page_size)
        with _translated():
            children = tuple(
                islice(provider.list_children(command.parent_object_id), page_size + 1)
            )
        truncated = len(children) > page_size
        page = children[:page_size]
        return _Result(
            payload={"objects": [_observed(child) for child in page]},
            disclosure=self._disclose(
                unit_of_work,
                authorization,
                enrollment,
                trust_level=TrustLevel.SOURCE_ORIGINAL,
                trust_basis=("source_provider",),
                source_references=tuple(_reference(child) for child in page),
                truncation=Truncation(
                    is_truncated=truncated, reason="page_size_reached" if truncated else None
                ),
                extra_limitations=(Limitation.LISTING_HAS_NO_CONTINUATION,) if truncated else (),
            ),
        )

    def _sources_metadata(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetSourceMetadata
    ) -> _Result:
        """Normalized metadata for one object, plus what has happened to it.

        The supported operations are listed rather than implied, and the list is
        derived from the object's kind. There is no mutating operation to list,
        because the port that would perform one has no such method.
        """
        enrollment = self._one_enrollment(authorization, command.source_id, command.enrollment_id)
        provider = self._provider(unit_of_work, command.source_id)
        with _translated():
            observed = provider.metadata(command.source_object_id)
            outcome = unit_of_work.knowledge.outcome_for_object(
                enrollment_id=enrollment.enrollment_id,
                source_object_id=command.source_object_id,
            )
        operations = (
            ["metadata", "list_children"]
            if observed.kind is ObjectKind.CONTAINER
            else ["metadata", "fetch"]
        )
        return _Result(
            payload={
                **_observed(observed),
                "supported_operations": operations,
                "status": _state_of_outcome(outcome).value,
            },
            disclosure=self._disclose(
                unit_of_work,
                authorization,
                enrollment,
                trust_level=TrustLevel.SOURCE_ORIGINAL,
                trust_basis=("source_provider",),
                source_references=(_reference(observed),),
            ),
        )

    def _sources_fetch(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: FetchSource
    ) -> _Result:
        """Bounded bytes from one object, or the text they decode to.

        Metadata is read first because that is what binds the observation the
        read is checked against: the provider compares the descriptor it opened
        against the version it last described, and a difference is `conflict`
        rather than stale bytes labelled current. `max_bytes` is the smaller of
        what the caller asked for and what configuration permits, so a request
        cannot widen the ceiling.
        """
        enrollment = self._one_enrollment(authorization, command.source_id, command.enrollment_id)
        provider = self._provider(unit_of_work, command.source_id)
        ceiling = self._limits.max_fetch_bytes
        max_bytes = ceiling if command.max_bytes is None else min(command.max_bytes, ceiling)
        with _translated():
            observed = provider.metadata(command.source_object_id)
            content = provider.fetch(command.source_object_id, max_bytes=max_bytes)
            if observed.version_id != content.version_id:
                raise VersionChangedError

        if self._relationship_reenrichment_enabled:
            register_source_version_observation(
                unit_of_work.reenrichment,
                principal_id=authorization.principal.principal_id,
                source_object_id=observed.source_object_id,
                source_version_id=observed.version_id,
                policy_version=authorization.decision.policy_version,
                at=authorization.at,
            )

        if command.representation is Representation.RAW_BYTES:
            payload: dict[str, Any] = {
                "representation": Representation.RAW_BYTES.value,
                "version_id": content.version_id,
                "media_type": content.media_type,
                "byte_count": len(content.content),
                "content_base64": base64.b64encode(content.content).decode("ascii"),
                "is_truncated": content.is_truncated,
            }
            trust_level, basis = TrustLevel.SOURCE_ORIGINAL, ("source_provider",)
        else:
            outcome = extract_text(
                source_id=command.source_id,
                source_object_id=command.source_object_id,
                observed_version_id=observed.version_id,
                content_version_id=content.version_id,
                media_type=content.media_type,
                content=content.content,
                observed_at=observed.modified_at,
                # Deliberately not the request clock. `Provenance` refuses a
                # processing time earlier than the observation, and the
                # observation is the object's own modification time, which a
                # fixed or skewed request clock can precede.
                is_truncated=content.is_truncated,
            )
            if outcome.status is ExtractionStatus.UNSUPPORTED:
                # Reported, never coerced into empty text. `application/pdf`
                # arrives here while `P00-OD-003` is open.
                raise UnsupportedError(SafeDetail.MEDIA_TYPE_NOT_EXTRACTABLE)
            if outcome.status is ExtractionStatus.QUARANTINED:
                raise QuarantinedError(SafeDetail.PROCESSING_STOPPED)
            payload = {
                "representation": Representation.NORMALIZED_TEXT.value,
                "version_id": content.version_id,
                "media_type": content.media_type,
                "character_count": outcome.character_count,
                "text": outcome.text,
                "is_truncated": outcome.is_truncated,
            }
            trust_level, basis = TrustLevel.SOURCE_BOUND_DERIVED, ("text_extractor",)

        return _Result(
            payload=payload,
            disclosure=self._disclose(
                unit_of_work,
                authorization,
                enrollment,
                trust_level=trust_level,
                trust_basis=basis,
                source_references=(_reference(observed),),
                truncation=Truncation(
                    is_truncated=content.is_truncated,
                    reason="max_fetch_bytes_reached" if content.is_truncated else None,
                ),
                extra_limitations=(
                    (Limitation.CONTENT_TRUNCATED_AT_FETCH_LIMIT,) if content.is_truncated else ()
                ),
            ),
        )

    def _sources_status(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetSourceStatus
    ) -> _Result:
        """What one subject is doing, for exactly one subject.

        Every branch resolves to an enrollment, because coverage is reported for
        a stated enrollment and never inferred globally (`docs/specs` section
        12), and because `complete_for_scope` is meaningless without the bounded
        scope it is complete for.
        """
        if command.source_id is not None:
            enrollment = self._one_enrollment(authorization, command.source_id, None)
            with _translated():
                source = unit_of_work.sources.source(command.source_id)
            if source is None:
                raise NotFoundError(SafeDetail.SOURCE_ID)
            subject, state = "source", SourceStatusState.CONFIGURED
        elif command.enrollment_id is not None:
            enrollment = self._required_enrollment(authorization, command.enrollment_id)
            counts = self._coverage(unit_of_work, enrollment, authorization.at)
            subject, state = "enrollment", _state_of_coverage(counts.state())
        elif command.operation_id is not None:
            with _translated():
                operation = unit_of_work.operations.operation(
                    command.operation_id, principal_id=authorization.principal.principal_id
                )
            if operation is None:
                raise NotFoundError(SafeDetail.OPERATION_ID)
            enrollment = self._required_enrollment(authorization, operation.enrollment_id)
            subject, state = "operation", operation.state
        else:
            enrollment, state = self._object_status(unit_of_work, authorization, command)
            subject = "object"

        return _Result(
            payload={"subject": subject, "state": state.value},
            disclosure=self._disclose(
                unit_of_work,
                authorization,
                enrollment,
                trust_level=TrustLevel.SOURCE_ORIGINAL,
                trust_basis=("application_state",),
            ),
        )

    def _sources_enroll(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: EnrollSource
    ) -> _Result:
        """Enumerate one bounded grant, persist it, and queue the work it authorizes.

        The enrollment, its enumerated object set, the queued operation, and the
        decision's audit event commit together or not at all: they are one
        transaction, and a partial commit would create work with no authority, no
        measured scope, or no evidence behind it (`module-boundaries.md` section
        10).

        **The enumeration happens here, before the job is queued, and that is the
        decision the rest of the package rests on.** The alternative — the worker
        walks the root — leaves a window between this call returning and the job
        running in which an accepted grant has no measured denominator, so every
        disclosure in that window has to say so, which is the token and the clamp
        this package just deleted plus a *new* token distinguishing "not measured
        yet" from "not measurable". Measuring at acceptance means there is no such
        instant: `record_scope` refuses an empty set and its refusal rolls back
        `accept_enrollment` with it, so `enrollment_objects` is non-empty for
        every stored enrollment by construction rather than by convention.

        A retry — the same idempotency key carrying the same normalized request —
        enumerates nothing and queues nothing. Both are gated on
        `acceptance.created`, so a retry makes no provider call at all; the row
        count would be identical either way because `record_scope` inserts under
        a primary key, which is why the assertion that proves this has to be on a
        recording provider's call log. `enqueue_job` is deliberately not
        idempotent, because two calls are two operations to observe separately,
        so the enrollment's own key is what makes "queue this once" true. The
        response says so with a null operation rather than inventing an
        identifier for work that was never queued.
        """
        with _translated():
            source = unit_of_work.sources.source(command.source_id)
        if source is None:
            raise NotFoundError(SafeDetail.SOURCE_ID)
        if command.depth > self._limits.max_enrollment_depth:
            raise InvalidRequestError(SafeDetail.DEPTH, SafeDetail.MAX_ENROLLMENT_DEPTH)

        request = self._enrollment_request(authorization, command)
        acceptance: Acceptance | None = None
        conflict: ApplicationError | None = None
        with _translated():
            try:
                acceptance = unit_of_work.enrollments.accept(request)
            except EnrollmentConflictError:
                # The key is bound to a materially different normalized request.
                # Which field differs is deliberately not reported: that would
                # describe the stored request to whoever guessed the key. The
                # raise is outside the handler for the usual reason.
                conflict = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        if conflict is not None:
            raise conflict
        if acceptance is None:
            raise InternalError()

        enrollment = acceptance.enrollment
        operation_id: str | None = None
        if acceptance.created:
            # Enumeration happens inside this branch and nowhere above it, so a
            # retry resolves no provider and makes no provider call.
            enumerated = self._enumerate(unit_of_work, enrollment)
            if not enumerated:
                # Refused here rather than left to `record_scope`, which refuses
                # the empty set too. Both roll the transaction back; only this one
                # can say what the caller did wrong. A root that holds no
                # extractable object is a scope the operator named and not a fault
                # of this system, and reporting it as `internal_error` would be
                # the misclassification `docs/specs` section 10 forbids.
                raise InvalidRequestError(SafeDetail.SELECTOR)
            with _translated():
                unit_of_work.enrollments.record_scope(enrollment.enrollment_id, enumerated)
                operation_id = unit_of_work.operations.enqueue(enrollment.enrollment_id)

        counts = self._coverage(
            unit_of_work, enrollment, authorization.at, queued=1 if acceptance.created else 0
        )
        with _translated():
            limitations = unit_of_work.knowledge.limitations(enrollment.enrollment_id)
        return _Result(
            payload={
                "enrollment_id": enrollment.enrollment_id,
                "operation_id": operation_id,
                "created": acceptance.created,
                "selector": enrollment.scope.selector_kind,
                "depth": enrollment.scope.depth,
                "media_types": list(enrollment.media_types),
                "policy_version": enrollment.policy_version,
                "accepted_at": format_rfc3339(enrollment.accepted_at),
            },
            disclosure=disclosure_for(
                enrollment=enrollment,
                counts=counts,
                limitations=limitations,
                classification=source.classification,
                observed_at=authorization.at,
                trust_level=TrustLevel.SOURCE_ORIGINAL,
                trust_basis=("accepted_enrollment",),
            ),
        )

    def _knowledge_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchKnowledge
    ) -> _Result:
        """Search one enrollment's extracted text.

        The disclosure is the one the search itself produced. It is built from
        the coverage of the rows the same statement snapshot saw, so rebuilding
        it here from a second read would replace a consistent answer with a
        plausible one.

        Nothing of the query reaches the error either way. `SearchQuery` refuses
        to render itself, every message these constructors raise names the rule
        rather than the value, and the public error carries a code and a field
        name and nothing else.

        **A search over partial coverage says so, and that is the one thing added
        to the envelope here.** A Principal holding another enrollment, or objects
        of a held source that no enrollment enumerates, gets an answer that is
        correct for the enrollment it named and is *not* an answer about
        everything they hold. Without a token there is nothing in the reply that
        distinguishes those two, which is `docs/specs` section 23's named failure:
        a search that silently omits unindexed scope and returns a confident
        answer. `with_corpus_caveat` adds one closed token and sets
        `partial_result`; it changes no count, no state and no scope, because
        nothing here measured a wider scope.

        **It is not a widening of this capability's authorization.** The extra
        read answers about the enrollment set the acting Principal already holds
        and returns a boolean; no row outside `command.enrollment_id` reaches the
        page, the coverage, or the disclosure. The search itself is untouched: the
        envelope below is still the one the search produced, because rebuilding
        the coverage from a second read would replace a consistent answer with a
        plausible one.
        """
        self._required_enrollment(authorization, command.enrollment_id)
        request = self._search_request(command)
        outcome: SearchOutcome | None = None
        failure: ApplicationError | None = None
        with _translated():
            try:
                outcome = unit_of_work.knowledge.search(request, now=authorization.at)
            except SearchCursorError:
                failure = ConflictError(SafeDetail.CURSOR)
            except EmptySearchQueryError:
                # The query normalized to terms but produced no lexemes — a
                # different answer from "the search found nothing", which is what
                # section 9.7 forbids collapsing it into.
                failure = InvalidRequestError(SafeDetail.QUERY)
        if failure is not None:
            raise failure
        if outcome is None:
            raise InternalError()

        with _translated():
            beyond = unit_of_work.knowledge.scope_beyond_enrollment(
                authorization.principal.principal_id, enrollment_id=command.enrollment_id
            )
        disclosure = with_corpus_caveat(outcome.disclosure) if beyond else outcome.disclosure

        return _Result(
            payload={
                "matches": [
                    {
                        "knowledge_id": match.knowledge_id,
                        "label": match.label,
                        "snippet": match.snippet,
                        "rank": match.rank.value,
                        "source_id": match.source_id,
                        "source_object_id": match.source_object_id,
                        "version_id": match.version_id,
                    }
                    for match in outcome.matches
                ]
            },
            disclosure=disclosure,
        )

    def _knowledge_coverage(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetCorpusCoverage,
    ) -> _Result:
        """How much of everything this Principal holds has been covered.

        **The answer this build could not previously give.** Coverage is stated
        per enrollment and never inferred globally, which is right and is also why
        a Principal holding three enrollments and objects outside all of them
        could search, receive a clean disclosure, and never learn that most of
        what they hold was outside the question. This composes the stated
        coverages instead of replacing them: the payload carries each enrollment's
        own counts and state unmerged, and the totals beside them are sums that
        say they are sums.

        **The unknown territory is the point, and it is counts only.** Objects
        inside the held sources that no enrollment enumerates, and enumerated
        objects that have reached no outcome. Neither is ever named — no
        identifier, no locator, no media type — which is `AggregateLimitation`'s
        rule applied to a wider scope, and the reason the payload has no list
        anywhere in it.

        The Principal is `authorization.principal.principal_id`, the one the
        gateway established from its own authenticated context, and never anything
        the request carried. There is nothing else the request could carry:
        `GetCorpusCoverage` has no fields.
        """
        with _translated():
            corpus = unit_of_work.knowledge.corpus(
                authorization.principal.principal_id, observed_at=authorization.at
            )
        return _Result(
            payload={
                "state": corpus.state().value,
                "enrollment_count": corpus.enrollment_count,
                "held_sources": corpus.held_sources,
                "stated_totals": {
                    "eligible": corpus.stated_eligible,
                    "processed": corpus.stated_processed,
                    "quarantined": corpus.stated_quarantined,
                    "unsupported": corpus.stated_unsupported,
                    "are_per_enrollment_sums": corpus.totals_are_per_enrollment_sums,
                },
                "enrollments": [
                    {
                        "enrollment_id": counts.enrollment_id,
                        "state": counts.state().value,
                        "eligible": counts.eligible,
                        "processed": counts.processed,
                        "quarantined": counts.quarantined,
                        "unsupported": counts.unsupported,
                    }
                    for counts in corpus.enrollments
                ],
                "unknown_territory": {
                    "objects_in_held_sources": corpus.objects_in_held_sources,
                    "objects_outside_every_enrollment": corpus.objects_outside_every_enrollment,
                    "objects_awaiting_an_outcome": corpus.objects_awaiting_an_outcome,
                },
            },
            disclosure=corpus_disclosure(corpus),
        )

    def _knowledge_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadKnowledge
    ) -> _Result:
        """One stored record, its provenance, and honest truncation.

        The record is looked up inside the stated grant, so one written under a
        different enrollment is `not_found` — the same answer as one that does
        not exist, which is what section 10 requires.
        """
        enrollment = self._required_enrollment(authorization, command.enrollment_id)
        with _translated():
            record = unit_of_work.knowledge.read(
                command.knowledge_id, enrollment_id=command.enrollment_id
            )
        if record is None:
            raise NotFoundError(SafeDetail.KNOWLEDGE_ID)

        text: str | None = None
        cut = False
        if not command.metadata_only:
            text = record.text
            if command.max_characters is not None and len(text) > command.max_characters:
                text, cut = text[: command.max_characters], True

        provenance = record.provenance
        payload: dict[str, Any] = {
            "knowledge_id": record.knowledge_id,
            "label": label_for_media_type(record.media_type),
            "media_type": record.media_type,
            "character_count": len(record.text),
            "metadata_only": command.metadata_only,
            "is_truncated": record.is_truncated or cut,
            "provenance": {
                "source_id": provenance.source_id,
                "source_object_id": provenance.source_object_id,
                "version_id": provenance.version_id,
                "extractor": provenance.extractor,
                "extractor_version": provenance.extractor_version,
                "trust_level": provenance.trust_level.value,
                "observed_at": format_rfc3339(provenance.observed_at),
                "processed_at": format_rfc3339(provenance.processed_at),
            },
        }
        if text is not None:
            payload["text"] = text

        limitations: tuple[Limitation, ...] = (Limitation.LABEL_IS_MEDIA_TYPE_ONLY,)
        if cut:
            limitations = (*limitations, Limitation.TEXT_TRUNCATED_TO_REQUESTED_MAXIMUM)
        return _Result(
            payload=payload,
            disclosure=self._disclose(
                unit_of_work,
                authorization,
                enrollment,
                trust_level=provenance.trust_level,
                trust_basis=(provenance.extractor,),
                source_references=(
                    SourceReference(
                        source_id=provenance.source_id,
                        source_object_id=provenance.source_object_id,
                        version_id=provenance.version_id,
                    ),
                ),
                truncation=Truncation(
                    is_truncated=cut, reason="max_characters_reached" if cut else None
                ),
                extra_limitations=limitations,
            ),
        )

    # ---- the capture plane -------------------------------------------------

    def _capture_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateCapture
    ) -> _Result:
        """Store one user-authored note as the first version of a new capture."""
        principal_id = authorization.principal.principal_id
        if command.project_id is not None:
            with _translated():
                project = unit_of_work.projects.get_project(principal_id, command.project_id)
            if project is None:
                # Missing and foreign are deliberately the same answer. This
                # check precedes Capture admission, so no work-plane row can be
                # written; D-34's redacted authorization audit remains durable.
                raise NotFoundError(SafeDetail.PROJECT_ID)
        return self._admit(
            unit_of_work,
            authorization,
            capture_id=None,
            project_id=command.project_id,
            text=command.text,
            idempotency_key=command.idempotency_key,
            client_created_at=command.client_created_at,
            occurred_at=command.occurred_at,
            capture_kind=command.capture_kind,
            context_source_object_id=command.context_source_object_id,
            context_source_version_id=command.context_source_version_id,
            display_label=command.display_label,
        )

    def _capture_transition(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ArchiveCapture | RestoreCapture,
        operation: CaptureLifecycleOperation,
    ) -> _Result:
        """Archive or restore one owned root and answer with the original receipt.

        The use case owns the lock, the receipt and the Record Event. A foreign
        root and an absent one are both `not_found`. The reason stays on the
        command and does not enter the public payload.
        """
        with _translated():
            result = transition_capture(
                unit_of_work,
                authorization,
                operation=operation,
                capture_id=command.capture_id,
                expected_lifecycle_revision=command.expected_lifecycle_revision,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                now=self._clock(),
            )
        receipt = result.receipt
        return _Result(
            payload=CaptureLifecycleReceiptView(
                receipt_id=receipt.receipt_id,
                capture_id=receipt.capture_id,
                owner_principal_id=receipt.owner_principal_id,
                operation=receipt.operation,
                outcome=receipt.outcome,
                expected_lifecycle_revision=receipt.expected_lifecycle_revision,
                resulting_lifecycle_revision=receipt.resulting_lifecycle_revision,
                event_id=receipt.event_id,
                issued_at=receipt.issued_at,
                correlation_id=receipt.correlation_id,
                audit_id=receipt.audit_id,
                idempotency_key=receipt.idempotency_key,
                replayed=result.replayed,
            ).to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CAPTURE_TRUST_BASIS),
        )

    def _capture_archive(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ArchiveCapture
    ) -> _Result:
        return self._capture_transition(
            unit_of_work, authorization, command, CaptureLifecycleOperation.ARCHIVE
        )

    def _capture_restore(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RestoreCapture
    ) -> _Result:
        return self._capture_transition(
            unit_of_work, authorization, command, CaptureLifecycleOperation.RESTORE
        )

    def _capture_revise(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReviseCapture
    ) -> _Result:
        """Append a successor version to an existing capture the caller owns.

        `D-72`'s owner-equality refusal is superseded here
        (`PKL-MYPA-D-WP03-001`). Its premise — that identity was a property of
        the serving process, so an owner check would make a capture unrevisable
        across restarts — dissolved when `local_principal` began deriving the
        local operator's identifier from a durable UUID namespace
        (`my_pa.domain.identity.binding`): the same operator now presents the
        same `principal_id` in every process, so `QC-AC-013` stays provable
        across two of them. The check itself lives where the data does — the
        head lookup in the capture store is principal-scoped, so a foreign
        capture is indistinguishable from an absent one and surfaces as
        `not_found` rather than as a `forbidden` that would confirm the
        identifier exists.
        """
        return self._admit(
            unit_of_work,
            authorization,
            capture_id=command.capture_id,
            project_id=None,
            text=command.text,
            idempotency_key=command.idempotency_key,
            client_created_at=command.client_created_at,
            occurred_at=command.occurred_at,
            capture_kind=CaptureKind.QUICK_NOTE,
            context_source_object_id=None,
            context_source_version_id=None,
        )

    def _capture_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadCapture
    ) -> _Result:
        """One stored version of one capture, exactly as it was written.

        A named version is returned whether or not it is the current one, which
        is `QC-AC-010`'s "independently retrievable": an edit appends, and the
        predecessor stays readable at its own identifier.
        """
        principal_id = authorization.principal.principal_id
        with _translated():
            version = unit_of_work.captures.version(
                command.capture_id, version_id=command.version_id, principal_id=principal_id
            )
            current = unit_of_work.captures.version(command.capture_id, principal_id=principal_id)
        if version is None or current is None:
            raise NotFoundError(SafeDetail.CAPTURE_ID)
        # CRL-WP-03 (D-4, CW-013): the root's *current* lifecycle, whichever
        # version was named, and the bounded history only when asked for.
        history: tuple[CaptureLifecycleEvent, ...] | None = None
        with _translated():
            lifecycle = unit_of_work.capture_lifecycle.latest(
                command.capture_id, principal_id=principal_id
            )
            if command.include_lifecycle_history:
                history = unit_of_work.capture_lifecycle.history(
                    command.capture_id,
                    principal_id=principal_id,
                    limit=MAX_LIFECYCLE_HISTORY,
                )
        view = _capture_version_view(
            version,
            is_current=version.version_id == current.version_id,
            lifecycle=lifecycle,
            history=history,
        )
        payload = view.to_canonical_dict()
        if history is None:
            payload.pop("lifecycle_history", None)
            payload.pop("lifecycle_history_truncated", None)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CAPTURE_TRUST_BASIS),
        )

    def _capture_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListCaptures
    ) -> _Result:
        """One page of stored captures, newest first, carrying no content.

        Bounded by the same published page size every other listing here uses
        (`D-24`), so `capabilities.get` states the limit a caller will actually
        get. One row past the page is read so that truncation is a fact rather
        than a guess, exactly as `sources.list` does it.
        """
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        with _translated():
            found = unit_of_work.captures.captures(
                limit=page_size + 1, principal_id=principal_id, lifecycle=command.lifecycle
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        # CRL-WP-03 (D-4): the page's current lifecycle, in one statement.
        with _translated():
            states = unit_of_work.capture_lifecycle.latest_many(
                tuple(summary.capture_id for summary in page), principal_id=principal_id
            )
        return _Result(
            payload={
                "captures": [
                    CaptureListEntry(
                        capture_id=summary.capture_id,
                        owner_principal_id=summary.owner_principal_id,
                        created_at=summary.created_at,
                        version_count=summary.version_count,
                        latest_version_id=summary.latest_version_id,
                        latest_version_number=summary.latest_version_number,
                        latest_recorded_at=summary.latest_recorded_at,
                        display_label=summary.display_label,
                        project_id=summary.project_id,
                        lifecycle_state=states[summary.capture_id].state,
                        lifecycle_revision=states[summary.capture_id].revision,
                        archived_at=states[summary.capture_id].archived_at,
                    ).to_canonical_dict()
                    for summary in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CAPTURE_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated, reason="page_size_reached" if truncated else None
                ),
                extra_limitations=((Limitation.LISTING_HAS_NO_CONTINUATION,) if truncated else ()),
            ),
        )

    def _capture_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchCaptures
    ) -> _Result:
        """Exact lexical search over stored capture text.

        **No enrollment is resolved, and that is the whole difference from
        `_knowledge_search`.** `capture.search` is in `_SCOPELESS` because a
        capture belongs to no configured source and no enrollment; asking
        `authorization.covering(...)` here would be asking for a grant that
        cannot exist, and inventing one would be the fabricated authority
        `_enumerate`'s own docstring refuses.

        **Authorization is capability plus purpose; scope is the caller's own
        captures.** `D-72`'s "no owner condition" is superseded
        (`PKL-MYPA-D-WP03-001`): `capture_text_in_scope` now carries the
        caller's partition as a structural condition, and both counts in the
        totals statement are partitioned the same way, so neither a match nor a
        denominator can leak another principal's existence through this
        endpoint. Capability and purpose still decide *whether* the caller may
        search; the partition decides *what there is* to search.

        **The answer carries no capture text.** `CaptureSearchMatch` has no
        field one could go in — identifiers, a version number, a character
        count, a time — so a search cannot become a second read of content that
        `capture.read` audits under its own capability (`QC-AC-041`). A caller
        therefore cannot see *why* a capture matched, which is a limitation the
        envelope states rather than an omission it hides.

        **Every limitation here is derived from what this search measured.** The
        no-stemming token is the price of the `simple` configuration `D-90`
        chose and is unconditional because the property is; the superseded token
        is emitted only when the two counts the same statement snapshot produced
        actually differ. Neither is built from the query and neither is built
        from any capture's content — which is `QC-AC-042`'s disclosure half:
        captured text cannot suppress a limitation, inflate a count, or alter a
        freshness label, because no path exists from content to any of them.
        """
        page_size = self._page_size(command.page_size)
        request: CaptureSearchRequest | None = None
        failure: ApplicationError | None = None
        try:
            request = CaptureSearchRequest(
                query=SearchQuery(command.query), limit=page_size, lifecycle=command.lifecycle
            )
        except EmptySearchQueryError:
            # The query normalized to terms but yielded no lexemes — a different
            # answer from "the search found nothing", which section 9.7 forbids
            # collapsing it into. Caught before `SearchQueryError` because it is
            # a subclass of it and would otherwise be reported as a malformed
            # query rather than an empty one.
            failure = InvalidRequestError(SafeDetail.QUERY)
        except SearchQueryError:
            failure = InvalidRequestError(SafeDetail.QUERY)
        if failure is not None:
            raise failure
        if request is None:  # pragma: no cover - the branches above are exhaustive
            raise InternalError()

        outcome: CaptureSearchOutcome | None = None
        with _translated():
            outcome = unit_of_work.captures.search(
                request, principal_id=authorization.principal.principal_id
            )
        if outcome is None:  # pragma: no cover - `_translated` raises or the call returns
            raise InternalError()

        # CRL-WP-03 (P-3): a match's current lifecycle is published only when the
        # caller opted beyond the active default, where it can differ per match.
        states: Mapping[str, CaptureLifecycleProjection] = {}
        if command.lifecycle is not CaptureLifecycleSelector.ACTIVE:
            with _translated():
                states = unit_of_work.capture_lifecycle.latest_many(
                    tuple(match.capture_id for match in outcome.matches),
                    principal_id=authorization.principal.principal_id,
                )
        limitations: tuple[Limitation, ...] = (Limitation.CAPTURE_SEARCH_DOES_NOT_STEM,)
        if outcome.searchable_versions != outcome.stored_versions:
            limitations = (*limitations, Limitation.CAPTURE_SEARCH_EXCLUDES_SUPERSEDED)
        if outcome.truncated:
            limitations = (*limitations, Limitation.LISTING_HAS_NO_CONTINUATION)
        return _Result(
            payload={
                "matches": [
                    {
                        "capture_id": match.capture_id,
                        "version_id": match.version_id,
                        "version_number": match.version_number,
                        "character_count": match.character_count,
                        "recorded_at": format_rfc3339(match.recorded_at),
                        "display_label": match.display_label,
                        "project_id": match.project_id,
                        **(
                            {"lifecycle_state": states[match.capture_id].state.value}
                            if states
                            else {}
                        ),
                    }
                    for match in outcome.matches
                ],
                "searchable_versions": outcome.searchable_versions,
                "stored_versions": outcome.stored_versions,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CAPTURE_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=outcome.truncated,
                    reason="page_size_reached" if outcome.truncated else None,
                ),
                extra_limitations=limitations,
            ),
        )

    def _canvas_workspace_get(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetCanvasWorkspace,
    ) -> _Result:
        """The stored overlay, or an empty overlay when none exists.

        Missing is version 0 with no positions and no timestamp, not `not_found`
        and not an empty graph. The seed entity is not required to exist.
        """
        stored = unit_of_work.canvas_workspaces.get(
            authorization.principal.principal_id,
            command.focus_entity_id,
            command.scope_entity_id,
        )
        if stored is None:
            view = CanvasWorkspaceView(
                focus_entity_id=command.focus_entity_id,
                scope_entity_id=command.scope_entity_id,
                version=0,
                positions={},
                updated_at=None,
            )
        else:
            view = CanvasWorkspaceView(
                focus_entity_id=stored.focus_entity_id,
                scope_entity_id=stored.scope_entity_id,
                version=stored.version,
                positions=_canvas_point_views(stored.positions),
                updated_at=stored.updated_at,
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CAPTURE_TRUST_BASIS),
        )

    def _canvas_workspace_put(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PutCanvasWorkspace,
    ) -> _Result:
        """Create, replay, or conflict on one overlay write.

        `expected_version=0` creates when absent (stored version becomes 1).
        Matching version and equal positions return the existing receipt.
        A mismatch, including expected_version=0 against a stored row with
        different positions, is a conflict and leaves the row untouched.
        """
        principal_id = authorization.principal.principal_id
        stored = unit_of_work.canvas_workspaces.get(
            principal_id, command.focus_entity_id, command.scope_entity_id
        )
        try:
            if stored is None:
                if command.expected_version != 0:
                    raise ConflictError(SafeDetail.STALE_VERSION)
                written = unit_of_work.canvas_workspaces.insert(
                    CanvasWorkspaceRecord(
                        principal_id=principal_id,
                        focus_entity_id=command.focus_entity_id,
                        scope_entity_id=command.scope_entity_id,
                        version=1,
                        positions=command.positions,
                        created_at=authorization.at,
                        updated_at=authorization.at,
                    )
                )
            else:
                if command.expected_version != stored.version:
                    raise ConflictError(SafeDetail.STALE_VERSION)
                if _canvas_positions_equal(command.positions, stored.positions):
                    written = stored
                else:
                    written = unit_of_work.canvas_workspaces.update(
                        CanvasWorkspaceRecord(
                            principal_id=principal_id,
                            focus_entity_id=command.focus_entity_id,
                            scope_entity_id=command.scope_entity_id,
                            version=stored.version + 1,
                            positions=command.positions,
                            created_at=stored.created_at,
                            updated_at=authorization.at,
                        ),
                        expected_version=stored.version,
                    )
        except CanvasWorkspaceConflictError:
            raise ConflictError(SafeDetail.STALE_VERSION) from None
        receipt = CanvasWorkspaceReceiptView(
            focus_entity_id=written.focus_entity_id,
            scope_entity_id=written.scope_entity_id,
            version=written.version,
            positions=_canvas_point_views(written.positions),
            updated_at=written.updated_at,
        )
        return _Result(
            payload=receipt.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CAPTURE_TRUST_BASIS),
        )

    def _knowledge_reveal(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RevealSubject
    ) -> _Result:
        """The evidence behind one subject: spans, versions, and the derivation trace.

        **Three answers, and the whole point of the capability is that a caller
        can tell them apart.**

        * The subject is not this Principal's, or is not there at all -> a
          `not_found` error, the same one for both. `CaptureRepository.reveal`
          answers `None` for the two cases because the identifier is compared
          inside a partitioned statement, so a foreign subject is not found
          rather than found-and-refused, and this endpoint cannot be used to
          discover that somebody else's record exists.
        * The scope could not be searched — a subject kind this evidence model
          does not cover, or a version whose derivation has not completed -> a
          **success** whose `state` is `unavailable` and whose envelope carries
          `CoverageState.UNAVAILABLE`, `partial_result`, the
          `EVIDENCE_SCOPE_WAS_NOT_SEARCHED` limitation, and the gap in
          `unavailable_evidence`. Not an error, because nothing failed and a
          retry may well succeed; and never an empty result, because
          `INV-PKL-007` forbids reporting unavailable evidence as empty.
        * Otherwise the rows, with `proposed` and `accepted` in two separate
          arrays.

        **No enrollment is resolved**, for the reason `_capture_search` states:
        the rows belong to no configured source and no enrollment, which is why
        `knowledge.reveal` is in `domain.policy.decision._SCOPELESS`.

        **The answer carries no capture text and no derived value**, and neither
        `RevealSpanView` nor `RevealProposalView` has a field one could go in.
        The offsets and the digest are enough for a holder of the version to
        confirm a citation and are nothing to anyone else, which is what lets a
        Reveal be shown beside an item without becoming a second read of the
        content `capture.read` audits under its own capability.
        """
        # KLP-AC-001: a Knowledge Assertion is not an extraction-plane subject,
        # and `knowledge.reveal` answers it exactly as an absent subject.
        if command.subject_id.startswith(f"{IdKind.KNOWLEDGE_ASSERTION.value}_"):
            raise NotFoundError(SafeDetail.SUBJECT)
        with _translated():
            reveal = unit_of_work.captures.reveal(
                command.subject_id, principal_id=authorization.principal.principal_id
            )
        if reveal is None:
            raise NotFoundError(SafeDetail.SUBJECT)
        view = RevealView.of(reveal)
        if reveal.capture_id is not None:
            with _translated():
                resolved = unit_of_work.captures.lifecycle_states(
                    authorization.principal.principal_id, (reveal.capture_id,)
                )
            label = None if reveal.capture_id not in resolved else resolved[reveal.capture_id].value
            view = view.model_copy(
                update={
                    "capture_lifecycle_state": label,
                    "versions": tuple(
                        version.model_copy(update={"capture_lifecycle_state": label})
                        for version in view.versions
                    ),
                }
            )
        if reveal.state is EvidenceState.UNAVAILABLE:
            assert reveal.gap is not None  # noqa: S101 - `Reveal` refuses the other shape
            return _Result(
                payload=view.to_canonical_dict(),
                disclosure=unavailable_disclosure(
                    authorization.at,
                    unavailable_evidence=(reveal.gap.value,),
                    trust_basis=_REVEAL_TRUST_BASIS,
                    extra_limitations=(Limitation.EVIDENCE_SPANS_CARRY_NO_QUOTED_TEXT,),
                ),
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_REVEAL_TRUST_BASIS,
                extra_limitations=(Limitation.EVIDENCE_SPANS_CARRY_NO_QUOTED_TEXT,),
            ),
        )

    def _review_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListReviewCases
    ) -> _Result:
        """List review cases without capture, statement or payload content.

        One page across every composed subject kind, narrowed by whichever of the
        three filters the caller stated. The filters go to the port rather than
        being applied to the page after it comes back: a filter applied here
        would return a short page and call it complete, and `entity_id` would
        have made two planes that cannot answer it read everything first.
        """
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        binding = _review_cursor_binding(
            principal_id=principal_id,
            page_size=page_size,
            subject_kind=command.subject_kind,
            state=command.state,
            entity_id=command.entity_id,
        )
        position: tuple[datetime, str] | None = None
        if command.after is not None:
            position = _decode_review_cursor(command.after, expected_binding=binding)
            if position is None:
                raise ConflictError(SafeDetail.CURSOR)
        with _translated():
            found: list[Any] = list(
                unit_of_work.reviews.cases(
                    limit=page_size + 1,
                    principal_id=principal_id,
                    subject_kind=command.subject_kind,
                    state=command.state,
                    entity_id=command.entity_id,
                    after_opened_at=None if position is None else position[0],
                    after_review_case_id=None if position is None else position[1],
                )
            )
            # KLP-WP-04 slice C (R6 sections 5.3, 10.1): the Knowledge plane joins
            # the one page only when composed and, for a remote caller, granted;
            # its remote withholding runs inside its own statement before LIMIT,
            # and the merge below takes the oldest `page_size + 1` overall, as
            # `_Reviews.cases` merges its own planes.
            if self._knowledge_review_listed(authorization, command.subject_kind):
                found.extend(
                    unit_of_work.knowledge_assertions.review_cases(
                        principal_id,
                        remote=knowledge_is_remote(authorization),
                        state=None if command.state is None else command.state.value,
                        entity_id=command.entity_id,
                        after_opened_at=None if position is None else position[0],
                        after_review_case_id=None if position is None else position[1],
                        limit=page_size + 1,
                    )
                )
                found.sort(key=lambda case: (case.opened_at, case.review_case_id))
                found = found[: page_size + 1]
        truncated = len(found) > page_size
        page = found[:page_size]
        capture_ids = tuple(
            dict.fromkeys(case.capture_id for case in page if isinstance(case, ReviewCase))
        )
        with _translated():
            resolved = (
                unit_of_work.captures.lifecycle_states(principal_id, capture_ids)
                if capture_ids
                else {}
            )
        lifecycle_by_capture = {capture_id: state.value for capture_id, state in resolved.items()}
        next_cursor = (
            _encode_review_cursor(
                binding=binding,
                opened_at=page[-1].opened_at,
                review_case_id=page[-1].review_case_id,
            )
            if truncated and page
            else None
        )
        return _Result(
            payload={
                "review_cases": [
                    knowledge_review_case_view(case)
                    if isinstance(case, KnowledgeReviewCaseRow)
                    else _review_case_payload(case, lifecycle_by_capture=lifecycle_by_capture)
                    for case in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=("review_policy",),
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=next_cursor,
                ),
            ),
        )

    def _review_decide(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: DecideReviewCase
    ) -> _Result:
        """Append one disposition and, for acceptance, carry out what it accepted.

        **Which plane decides is decided here, and it is one branch rather than a
        capability of its own.** Three of the four subject kinds are decided inside
        the port, because everything their decision does is SQL. An Entity
        proposal is executed through the canonical Phase A mutation services,
        which live in this layer, so its ordering is
        `EntityProposalReviewService`'s and this routes to it. A caller sees one
        capability, one request shape and one answer either way.

        `decided_by`, the operator declaration and the fresh resolver are all
        server-supplied. There is no field on the command for any of them: a
        caller that could name its own authority would name the one it needed.
        """
        request_digest, replayed = _reserve_relationship_write(unit_of_work, authorization, command)
        if replayed is not None:
            if (
                knowledge_is_remote(authorization)
                and replayed.result_family == "review_decision"
                and replayed.result_id.startswith(
                    f"{IdKind.KNOWLEDGE_ASSERTION_REVIEW_DECISION.value}_"
                )
                and self._knowledge_review_case(
                    unit_of_work, authorization, str(replayed.result_secondary_id)
                )
                is None
            ):
                # R6 10.3 / KLP-AC-034: the replay key names no client, so a stored
                # Knowledge decision is re-gated for a remote caller before it is
                # returned. A caller without the Knowledge read grant, or naming a
                # case whose proposal is now withheld, gets exactly the answer an
                # unknown id gets -- never the stored kadec_/kasr_ ids.
                raise NotFoundError(SafeDetail.REVIEW_CASE_ID)
            if replayed.result_family == "review_invalidated":
                return _Result(
                    payload={"review_case_id": replayed.result_id, "result": "invalidated"},
                    disclosure=unenrolled_disclosure(
                        authorization.at,
                        trust_basis=("review_policy", "source_span_validation"),
                    ),
                )
            if replayed.result_family != "review_decision":
                raise InternalError()
            replay_payload: dict[str, object] = {
                "review_case_id": replayed.result_secondary_id,
                "decision_id": replayed.result_id,
                "review_version": replayed.result_version,
                "disposition": replayed.result_disposition,
                "proposal_state": replayed.result_state,
                "assertion_id": replayed.result_assertion_id,
                "receipt_id": replayed.receipt_id,
            }
            handoff = self._replayed_identity_handoff(
                unit_of_work,
                authorization.principal.principal_id,
                replayed.result_id,
            )
            if handoff is not None:
                replay_payload["identity_correction_handoff"] = handoff
            return _Result(
                payload=replay_payload,
                disclosure=unenrolled_disclosure(
                    authorization.at,
                    trust_basis=("review_policy", "reviewed_promotion"),
                ),
            )
        knowledge_case = self._knowledge_review_case(
            unit_of_work, authorization, command.review_case_id
        )
        if knowledge_case is not None:
            return self._knowledge_review_decide(
                unit_of_work, authorization, command, request_digest, knowledge_case
            )
        request = ReviewDecisionRequest(
            review_case_id=command.review_case_id,
            expected_review_version=command.expected_review_version,
            disposition=command.disposition,
            principal_id=authorization.principal.principal_id,
            correlation_id=authorization.correlation_id,
            audit_id=authorization.audit_id,
            policy_version=authorization.decision.policy_version,
            decided_at=self._clock(),
            corrected_value=command.corrected_value,
            correction_patch=command.correction_patch,
            reason=command.reason,
        )
        decision = None
        conflict = False
        missing = False
        unsupported = False
        denied = False
        invalid = False
        withdrawn = False
        entity_case: EntityProposalReviewCase | None = None
        with _translated(), _entity_governance_translated():
            try:
                pull_repository: GoodNotesPullRepository | None = None
                semantic_case = None
                if self._goodnotes_pull_enabled:
                    pull_repository = cast(GoodNotesPullRepository, unit_of_work.goodnotes_pull)
                    semantic_case = pull_repository.semantic_review_case(
                        request.principal_id, request.review_case_id
                    )
                # Keep the disposition guard readable by the declared branch-split invariant.
                if semantic_case is not None:  # noqa: SIM102
                    if request.disposition is Disposition.CORRECT_AND_ACCEPT:
                        if request.correction_patch is None or request.corrected_value is not None:
                            raise ReviewCorrectionError(
                                "semantic correction is one structured correction patch"
                            )
                        repository = cast(GoodNotesPullRepository, pull_repository)
                        material = repository.semantic_proposal_material(
                            request.principal_id, semantic_case.proposal_id
                        )
                        if material is None:
                            raise ReviewNotFoundError("the semantic proposal is absent")
                        patch = request.correction_patch.as_mapping()
                        allowed_fields = {
                            "segments",
                            "candidate_tags",
                            "ranked_candidates",
                            "confidence",
                            "date_evidence",
                        }
                        if not set(patch) <= allowed_fields:
                            raise ReviewCorrectionError(
                                "semantic correction names only governed payload fields"
                            )
                        corrected = {**material.payload, **patch}
                        try:
                            validated = SubmitGoodNotesProposal(
                                run_id=material.run_id,
                                page_version_id=material.page_version_id,
                                content_sha256=material.content_sha256,
                                schema_version=material.schema_version,
                                analyzer_name=material.analyzer_name,
                                analyzer_version=material.analyzer_version,
                                idempotency_key=material.proposal_id,
                                segments=tuple(corrected.get("segments", ())),
                                candidate_tags=tuple(corrected.get("candidate_tags", ())),
                                ranked_candidates=tuple(corrected.get("ranked_candidates", ())),
                                confidence=corrected.get("confidence"),
                                date_evidence=corrected.get("date_evidence", {}),
                            )
                        except (TypeError, ValueError):
                            raise ReviewCorrectionError(
                                "semantic correction satisfies the canonical proposal contract"
                            ) from None
                        _fingerprint, corrected_result_sha256, corrected_body = (
                            fingerprint_proposal(validated)
                        )
                        request = replace(
                            request,
                            semantic_corrected_payload=corrected_body,
                            semantic_corrected_result_sha256=corrected_result_sha256,
                        )
                entity_case = unit_of_work.reviews.entity_proposal_case(
                    request.principal_id, request.review_case_id
                )
                if entity_case is None:
                    decision = unit_of_work.reviews.decide(
                        request,
                        has_operator_authority=self._operator_authority(authorization),
                    )
                else:
                    decision = self._entity_review(unit_of_work, authorization, request)
            except ReviewConflictError:
                conflict = True
            except ReviewNotFoundError:
                missing = True
            except ReviewUnsupportedError:
                unsupported = True
            except ReviewAuthorityError:
                denied = True
            except ReviewCorrectionError:
                invalid = True
            except CaptureWithdrawnError:
                withdrawn = True
        if conflict:
            raise ConflictError(SafeDetail.EXPECTED_REVIEW_VERSION)
        if unsupported:
            raise UnsupportedError(SafeDetail.DISPOSITION)
        if denied:
            raise DeniedError(SafeDetail.DISPOSITION)
        if withdrawn:
            raise DeniedError(SafeDetail.CAPTURE_WITHDRAWN)
        if invalid:
            raise InvalidRequestError(SafeDetail.CORRECTED_VALUE)
        if missing:
            raise NotFoundError(SafeDetail.REVIEW_CASE_ID)
        if decision is None:
            result = _Result(
                payload={"review_case_id": command.review_case_id, "result": "invalidated"},
                disclosure=unenrolled_disclosure(
                    authorization.at,
                    trust_basis=("review_policy", "source_span_validation"),
                ),
            )
            _complete_relationship_write(
                unit_of_work,
                authorization,
                command,
                request_digest,
                WriteRequestResult(
                    result_family="review_invalidated",
                    result_id=command.review_case_id,
                    result_state="invalidated",
                    audit_id=authorization.audit_id,
                ),
            )
            return result
        response_payload: dict[str, object] = {
            "review_case_id": decision.review_case_id,
            "decision_id": decision.decision_id,
            "review_version": decision.sequence,
            "disposition": decision.disposition.value,
            "proposal_state": decision.proposal_state.value,
            "assertion_id": decision.assertion_id,
            "receipt_id": decision.receipt_id,
        }
        identity_handoff = getattr(decision, "identity_correction_handoff", None)
        if identity_handoff is not None:
            response_payload["identity_correction_handoff"] = {
                "state": identity_handoff.state.value,
                "proposal_id": identity_handoff.proposal_id,
                "proposal_kind": identity_handoff.proposal_kind.value,
                "effective_payload_source": identity_handoff.effective_payload_source.value,
                "effective_payload": identity_handoff.effective_payload.as_mapping(),
            }
        # WP-04 / RI-P3-HIGH-001. This used to register
        # `CONTRADICTION_RESOLUTION` unconditionally, which every
        # `Disposition` member and every `ReviewSubjectKind` value
        # reached -- a deferred GoodNotes region and a rejected alias proposal
        # both filed contradiction work. RI v0.2 section 10.11 scopes a
        # contradiction to conflicting *assertions* a reviewer chooses between,
        # and `TRIGGERS_BY_MUTATION_CAPABILITY` sends only
        # `entities.unresolved_mentions.resolve` there. The predicate is pure,
        # total and tested exhaustively (17 proposal kinds x 8 dispositions) in
        # `tests/unit/test_entity_reenrichment.py`; it reads three closed values
        # the decision already carries and never the proposal payload, which
        # `EntityProposalReviewCase` withholds as a disclosure control.
        trigger = reenrichment_trigger_for_review_decision(
            proposed_kind=None if entity_case is None else entity_case.proposed_kind,
            disposition=decision.disposition,
            proposal_state=decision.proposal_state,
        )
        if trigger is not None:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                trigger,
                decision.decision_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.REVIEW_DECISION,
                        decision.decision_id,
                        str(decision.sequence),
                    ),
                ),
            )
        result = _Result(
            payload=response_payload,
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=("review_policy", "reviewed_promotion"),
            ),
            reenrichment_cause_id=decision.decision_id,
        )
        _complete_relationship_write(
            unit_of_work,
            authorization,
            command,
            request_digest,
            WriteRequestResult(
                result_family="review_decision",
                result_id=decision.decision_id,
                result_secondary_id=decision.review_case_id,
                result_version=decision.sequence,
                result_state=decision.proposal_state.value,
                result_disposition=decision.disposition.value,
                result_assertion_id=decision.assertion_id,
                receipt_id=decision.receipt_id,
                audit_id=authorization.audit_id,
            ),
        )
        return result

    # ---- Knowledge Review (KLP-WP-04 slice C, R6 sections 3.2, 5.3, 8, 10) ----

    def _knowledge_review_listed(
        self, authorization: Authorization, subject_kind: ReviewSubjectKind | None
    ) -> bool:
        """Whether `review.list` reads the Knowledge plane for this caller (KLP-AC-033).

        Composition first (an uncomposed plane costs no query), then the
        remote read grant, then the caller's subject filter.
        """
        if not (self._knowledge_assertions_enabled and self._relationship_intelligence_enabled):
            return False
        if not knowledge_review_read_granted(authorization):
            return False
        return subject_kind in (None, ReviewSubjectKind.KNOWLEDGE_ASSERTION)

    def _knowledge_review_case(
        self, unit_of_work: UnitOfWork, authorization: Authorization, review_case_id: str
    ) -> KnowledgeReviewCaseRow | None:
        """The Knowledge case `review_case_id` names, as this caller may see it.

        `None` sends the request down the existing planes, which answer an id
        they do not hold `not_found(review_case_id)`: so an uncomposed plane, a
        remote caller without the Knowledge read grant, and a remote caller
        naming a case whose proposal effective class is withheld (R6 5.3) all
        get exactly the answer an unknown or foreign id gets, before any C3
        lock and with no decision row (R6 10.3, KLP-AC-034). Local surfaces
        without a grant ceiling see every case of their Principal.
        """
        if not (self._knowledge_assertions_enabled and self._relationship_intelligence_enabled):
            return None
        if not knowledge_review_read_granted(authorization):
            return None
        with _translated():
            return unit_of_work.knowledge_assertions.review_case(
                authorization.principal.principal_id,
                review_case_id,
                remote=knowledge_is_remote(authorization),
            )

    def _knowledge_review_decide(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: DecideReviewCase,
        request_digest: str,
        case: KnowledgeReviewCaseRow,
    ) -> _Result:
        """Append one Knowledge decision (R6 sections 3.2, 8.1, 10).

        The C1 reservation (`relationship_write_requests`) is the caller's.
        Then, all before any lock: the authority pair from
        `derive_knowledge_review_authority` alone (`_operator_authority()` never
        reaches this branch), the disposition (`reprocess`/`escalate`
        unsupported), the correction (a free-text `corrected_value` or any
        uncorrectable field is invalid), the database operator rule restated
        (an ordinary reviewer accepting a `requires_operator` case is denied),
        and for a promotion the active predicate head. The repository then runs
        C3 -> C4b -> C4c -> C5 -> C6 -> C7/C8 -> C9. The answer is exactly the
        seven existing keys, completed into the same replay ledger row the
        generic builder reads, so a retry is byte-identical (KLP-AC-038).
        """
        try:
            authority, channel = derive_knowledge_review_authority(
                operator_surface=authorization.operator_surface,
                transport=authorization.transport,
                principal_is_operator=authorization.principal.is_operator,
                authenticated_client_id=authorization.authenticated_client_id,
                operator_review_allowlist=self._knowledge_operator_review_client_ids,
                manager_allowlist=self._knowledge_manager_client_ids,
                capability_grants_present=authorization.capability_grants is not None,
            )
        except InconsistentKnowledgeReviewCompositionError:
            raise InternalError() from None
        except UnsupportedKnowledgeReviewCompositionError:
            raise UnsupportedError(SafeDetail.DISPOSITION) from None
        disposition = command.disposition.value
        if disposition not in KNOWLEDGE_REVIEW_DISPOSITIONS:
            raise UnsupportedError(SafeDetail.DISPOSITION)
        if command.corrected_value is not None:
            raise InvalidRequestError(SafeDetail.CORRECTED_VALUE)
        promoting = disposition in KNOWLEDGE_PROMOTING_DISPOSITIONS
        if (
            promoting
            and case.review_requirement == KnowledgeReviewRequirement.REQUIRES_OPERATOR.value
            and authority is KnowledgeReviewAuthorityClass.ORDINARY_REVIEWER
        ):
            raise DeniedError(SafeDetail.DISPOSITION)
        repository: KnowledgeAssertionRepository = unit_of_work.knowledge_assertions
        predicate = None
        corrected = None
        patch = None if command.correction_patch is None else command.correction_patch.as_mapping()
        if promoting:
            with _translated():
                predicate = repository.predicate_head(case.predicate_code)
            if predicate is None or not predicate.is_open_for_intake:
                raise InvalidRequestError(SafeDetail.KINDS)
            if patch is not None:
                corrected = knowledge_corrected_candidate(case, predicate, patch)
        remote_channel = channel in (
            KnowledgeDecisionChannel.REMOTE_INTERACTIVE,
            KnowledgeDecisionChannel.REMOTE_OPERATOR_REVIEW,
        )
        request = KnowledgeReviewDecisionRequest(
            review_case_id=case.review_case_id,
            expected_review_version=command.expected_review_version,
            disposition=disposition,
            reason=command.reason,
            correction_patch=patch,
            corrected=corrected,
            operator_authority_class=authority.value,
            decision_channel=channel.value,
            authenticated_client_id=(
                authorization.authenticated_client_id if remote_channel else None
            ),
            correlation_id=authorization.correlation_id,
            audit_id=authorization.audit_id,
            predicate=predicate,
            remote=knowledge_is_remote(authorization),
        )
        conflict = missing = False
        decision: KnowledgeReviewDecisionResult | None = None
        with _translated():
            try:
                decision = repository.decide_review(
                    authorization.principal.principal_id, request, at=authorization.at
                )
            except ReviewConflictError:
                conflict = True
            except ReviewNotFoundError:
                missing = True
        if conflict:
            raise ConflictError(SafeDetail.EXPECTED_REVIEW_VERSION)
        if missing or decision is None:
            raise NotFoundError(SafeDetail.REVIEW_CASE_ID)
        payload: dict[str, object] = {
            "review_case_id": decision.review_case_id,
            "decision_id": decision.decision_id,
            "review_version": decision.sequence,
            "disposition": decision.disposition,
            "proposal_state": decision.proposal_state,
            "assertion_id": decision.assertion_id,
            "receipt_id": decision.receipt_id,
        }
        _complete_relationship_write(
            unit_of_work,
            authorization,
            command,
            request_digest,
            WriteRequestResult(
                result_family="review_decision",
                result_id=decision.decision_id,
                result_secondary_id=decision.review_case_id,
                result_version=decision.sequence,
                result_state=decision.proposal_state,
                result_disposition=decision.disposition,
                result_assertion_id=decision.assertion_id,
                receipt_id=decision.receipt_id,
                audit_id=authorization.audit_id,
            ),
        )
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=("review_policy", "reviewed_promotion"),
            ),
        )

    def _replayed_identity_handoff(
        self, unit_of_work: UnitOfWork, principal_id: str, decision_id: str
    ) -> dict[str, object] | None:
        """Reconstruct the original safe handoff from canonical persisted rows."""
        try:
            decision = unit_of_work.reviews.entity_proposal_decision(principal_id, decision_id)
        except NotImplementedError:
            return None
        if decision is None:
            return None
        proposal = unit_of_work.entities.proposal(principal_id, decision.proposal_id)
        if proposal is None or proposal.kind not in IDENTITY_CORRECTION_PROPOSAL_KINDS:
            return None
        corrected = decision.corrected_payload
        effective = (
            proposal.payload
            if corrected is None
            else EntityProposalPayload.of(proposal.kind, corrected.as_mapping())
        )
        source = (
            ReviewedPayloadSource.PROPOSED if corrected is None else ReviewedPayloadSource.CORRECTED
        )
        return {
            "state": IdentityCorrectionHandoffState.OPERATOR_PREVIEW_REQUIRED.value,
            "proposal_id": proposal.proposal_id,
            "proposal_kind": proposal.kind.value,
            "effective_payload_source": source.value,
            "effective_payload": effective.as_mapping(),
        }

    def _entity_review(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        request: ReviewDecisionRequest,
    ) -> ReviewDecision:
        """One Entity proposal decided, with the fresh resolver its kind may need.

        The resolver is built here and run inside this transaction, against the
        state that exists now rather than the state the proposal was filed
        against — the same callable `entities.unresolved_mentions.resolve` builds
        and for the same reason. It is a veto and not a licence: it can refuse a
        binding the world no longer supports and it cannot license one, and a
        `resolve_mention` acceptance arriving without it is refused rather than
        performed unchecked.

        **`has_operator_authority` is the acting context's own declaration, and
        it used to be hard-coded `False`.** The old sentence read "a reviewer
        holding `review.decide` is not thereby an operator", and that is still
        exactly right and is still what happens: `review.decide` is not
        operator-only, so a reviewer who is not the authenticated operator gets
        `False` here and cannot accept an escalated case or a `merge_entities`
        proposal. What the constant also did was make `escalate` a disposition
        with no exit -- it raises a case to the operator ceiling, and nothing
        published could then reach it -- which is a hole in a surface Phase B
        itself publishes rather than a boundary Phase B is keeping.

        Section 15 is preserved and is preserved somewhere else, which is the
        point: acceptance of a `merge_entities` or `split_identity` proposal
        records reviewed intent and lineage and mutates no identity, whatever
        this flag says. Identity mutation is `entities.merge`'s, which is
        operator-only *and* behind its own feature gate. So an operator who
        accepts a merge proposal here has still not merged anything.
        """
        principal_id = authorization.principal.principal_id
        resolver = EntityResolutionService(unit_of_work.entities)

        def resolve_now(
            observation: EntityObservation, refused: frozenset[str], at: datetime
        ) -> EntityResolution:
            return resolver.resolve(
                principal_id,
                ResolutionRequest(
                    raw_reference=observation.observed_value,
                    at=at,
                    refused_entity_ids=refused,
                ),
            )

        return EntityProposalReviewService(unit_of_work.entities, unit_of_work.reviews).decide(
            request,
            decided_by=principal_id,
            has_operator_authority=self._operator_authority(authorization),
            resolve=resolve_now,
        )

    def _continuity_pulse(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetPulse
    ) -> _Result:
        """The Principal's why-now list, derived at request time from accepted state.

        **A read that derives, not a listing that was written earlier.** The
        repository selects this Principal's accepted, open commitments, tasks and
        decisions and the obligations standing on the current Frames of the
        Principal's running Situations, and the pure derivation returns the
        subset for which a named why-now condition holds. An accepted object with
        no due moment, no named authority point and no unmet obligation is
        absent, however recently it was written; that absence is the difference
        between this and an activity feed.

        Every item carries its `reason_code`, the `basis_refs` a reader can open
        to check it, a consequence and a next step, so the answer explains itself
        rather than asking to be trusted. Nothing here writes: the derivation
        promotes no state and accepts no review.

        The Principal is `authorization.principal.principal_id` — the one the
        gateway established from its own authenticated context — and never
        anything the request carried.
        """
        with _translated():
            items = unit_of_work.pulse.derive_pulse(
                authorization.principal.principal_id, self._clock()
            )
        return _Result(
            payload={
                "pulse_items": [
                    {
                        "pulse_id": item.pulse_id,
                        "item_type": item.item_type.value,
                        "item_ref": item.item_ref,
                        "reason_code": item.reason_code.value,
                        "reason": item.reason,
                        "basis_refs": list(item.basis_refs),
                        "consequence": item.consequence,
                        "next_step": item.next_step,
                        "attention_rank": item.attention_rank,
                        "generated_at": format_rfc3339(item.generated_at),
                        **(
                            {"subject_title": item.subject_title}
                            if item.subject_title is not None
                            else {}
                        ),
                        **(
                            {"subject_state": item.subject_state}
                            if item.subject_state is not None
                            else {}
                        ),
                        **(
                            {"subject_version": item.subject_version}
                            if item.subject_version is not None
                            else {}
                        ),
                        **(
                            {"subject_priority": item.subject_priority}
                            if item.subject_priority is not None
                            else {}
                        ),
                    }
                    for item in items
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONTINUITY_TRUST_BASIS,
            ),
        )

    def _continuity_situations(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListSituations
    ) -> _Result:
        """One bounded page of this Principal's Situations, newest first."""
        page_size = self._page_size(command.page_size)
        with _translated():
            found = unit_of_work.situations.list_situations(authorization.principal.principal_id)
            try:
                continuity = unit_of_work.continuity_read
            except NotImplementedError:
                workspace: dict[str, object] = {}
            else:
                principal_id = authorization.principal.principal_id
                workspace = {
                    "frames": [
                        {
                            "frame_id": frame.frame_id,
                            "situation_id": frame.situation_id,
                            "label": frame.label,
                            "state": frame.state.value,
                            "evidence_refs": list(frame.evidence_refs),
                            "alternatives": list(frame.alternatives),
                            "obligations": list(frame.obligations),
                            "uncertainty": frame.uncertainty,
                            "next_authority": frame.next_authority,
                        }
                        for frame in continuity.frames(principal_id)
                    ],
                    "traces": [
                        {
                            "trace_id": trace.trace_id,
                            "object_id": trace.object_id,
                            "object_type": trace.object_type,
                            "source_events": list(trace.source_events),
                            "gaps": list(trace.gaps),
                        }
                        for trace in continuity.traces(principal_id)
                    ],
                    "commitments": [
                        {
                            "commitment_id": item.commitment_id,
                            "counterparty_entity_id": item.counterparty_entity_id,
                            "summary": item.summary,
                            "direction": item.direction.value,
                            "state": item.state.value,
                            "due_at": None if item.due_at is None else format_rfc3339(item.due_at),
                            "origin_evidence_ref": item.origin_evidence_ref,
                        }
                        for item in continuity.commitments(principal_id)
                    ],
                    "decisions": [
                        {
                            "decision_id": item.decision_id,
                            "question": item.question,
                            "state": item.state.value,
                            "awaiting_authority_ref": item.awaiting_authority_ref,
                            "origin_evidence_ref": item.origin_evidence_ref,
                        }
                        for item in continuity.decisions(principal_id)
                    ],
                    "tasks": [
                        {
                            "task_id": item.task_id,
                            "title": item.title,
                            "state": item.state.value,
                            "due_at": None if item.due_at is None else format_rfc3339(item.due_at),
                            "origin_evidence_ref": item.origin_evidence_ref,
                        }
                        for item in continuity.tasks(principal_id)
                    ],
                    "relationship_events": [
                        {
                            "event_id": event.event_id,
                            "person_id": event.person_id,
                            "event_type": event.event_type.value,
                            "occurred_at": format_rfc3339(event.occurred_at),
                            "context": event.context,
                            "source_ref": event.source_ref,
                        }
                        for event in continuity.relationship_events(principal_id)
                    ],
                }
        truncated = len(found) > page_size
        return _Result(
            payload={
                "situations": [
                    {
                        "situation_id": situation.situation_id,
                        "title": situation.title,
                        "state": situation.state.value,
                        "description": situation.description,
                        "object_refs": list(situation.object_refs),
                        "opened_at": format_rfc3339(situation.opened_at),
                        "closed_at": (
                            None
                            if situation.closed_at is None
                            else format_rfc3339(situation.closed_at)
                        ),
                        "outcome": situation.outcome,
                    }
                    for situation in found[:page_size]
                ],
                **workspace,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONTINUITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                ),
                extra_limitations=((Limitation.LISTING_HAS_NO_CONTINUATION,) if truncated else ()),
            ),
        )

    def _continuity_projects(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListProjects
    ) -> _Result:
        """One bounded page of this Principal's Projects, newest first."""
        page_size = self._page_size(command.page_size)
        with _work_cursor_translated(), _translated():
            found = unit_of_work.projects.list_projects(
                authorization.principal.principal_id,
                after=command.after,
                state=command.state,
                query=command.query,
                exact_name=command.exact_name,
                limit=page_size + 1,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={
                "projects": [
                    self._continuity_project_payload(unit_of_work, project) for project in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONTINUITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].project_id if truncated and page else None,
                ),
            ),
        )

    def _continuity_projects_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadProject
    ) -> _Result:
        """One Project owned by this Principal, or the same not_found as absence."""
        with _translated():
            project = unit_of_work.projects.get_project(
                authorization.principal.principal_id, command.project_id
            )
        if project is None:
            raise NotFoundError(SafeDetail.PROJECT_ID)
        return _Result(
            payload=self._continuity_project_payload(unit_of_work, project),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONTINUITY_TRUST_BASIS),
        )

    def _continuity_projects_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateProject
    ) -> _Result:
        """Create one Project from an explicit user instruction."""
        principal_id = authorization.principal.principal_id
        digest = _authoring_digest(
            command.capability.value,
            {
                "name": command.name,
                "description": command.description,
                "aliases": command.aliases,
                "project_number": command.project_number,
                "sector": None if command.sector is None else command.sector.value,
                "type": None if command.type is None else command.type.value,
                "address": command.address,
                "city": command.city,
                "county": command.county,
                "address_state": command.address_state,
                "zip": command.zip,
                "value": None if command.value is None else str(command.value),
                "scheduled_start": (
                    None if command.scheduled_start is None else command.scheduled_start.isoformat()
                ),
                "contract_start": (
                    None if command.contract_start is None else command.contract_start.isoformat()
                ),
                "actual_start": (
                    None if command.actual_start is None else command.actual_start.isoformat()
                ),
                "scheduled_finish": (
                    None
                    if command.scheduled_finish is None
                    else command.scheduled_finish.isoformat()
                ),
                "contract_finish": (
                    None if command.contract_finish is None else command.contract_finish.isoformat()
                ),
                "actual_finish": (
                    None if command.actual_finish is None else command.actual_finish.isoformat()
                ),
            },
        )
        object_id = issue_identifier(IdKind.PROJECT)
        with _translated():
            authoring = unit_of_work.continuity_authoring
            try:
                owned = authoring.reserve(
                    principal_id=principal_id,
                    idempotency_key=command.idempotency_key,
                    capability=command.capability.value,
                    payload_digest=digest,
                    object_id=object_id,
                )
            except AuthoringConflictError:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
            if not owned:
                prior = authoring.recall(principal_id, command.idempotency_key)
                if prior is None:
                    raise InternalError()
                project = unit_of_work.projects.get_project(principal_id, prior.object_id)
                if project is None:
                    raise InternalError()
                return self._project_authoring_result(authorization, project, replayed=True)
            try:
                project = authoring.author_project(
                    principal_id=authorization.principal.principal_id,
                    project_id=object_id,
                    name=command.name,
                    description=command.description,
                    aliases=command.aliases,
                    project_number=command.project_number,
                    sector=command.sector,
                    type_=command.type,
                    address=command.address,
                    city=command.city,
                    county=command.county,
                    address_state=command.address_state,
                    zip_=command.zip,
                    value=command.value,
                    scheduled_start=command.scheduled_start,
                    contract_start=command.contract_start,
                    actual_start=command.actual_start,
                    scheduled_finish=command.scheduled_finish,
                    contract_finish=command.contract_finish,
                    actual_finish=command.actual_finish,
                )
            except ProjectNumberConflictError:
                raise ConflictError(SafeDetail.PROJECT_NUMBER) from None
            except ValueError as error:
                if str(error) != "an active project-type canonical name is already held":
                    raise
                raise ConflictError(SafeDetail.NAME) from None
            self._stage_project_created(unit_of_work, authorization, project)
        return self._project_authoring_result(authorization, project, replayed=False)

    @staticmethod
    def _stage_project_created(
        unit_of_work: UnitOfWork, authorization: Authorization, project: Project
    ) -> None:
        """WP-RE-02 (RE-AC-028): the Project, then its bound Entity, in one batch.

        Both are unledgered creates, so neither names a receipt (G1-EM-008). The
        bound Entity is read back from the link this same transaction wrote, and
        its event names the Project event as its cause.
        """
        principal_id = authorization.principal.principal_id
        project_event = RecordEventDraft.issue(
            principal_id=principal_id,
            record_family=RecordEventFamily.PROJECT,
            record_id=project.project_id,
            event_kind=RecordEventKind.CREATED,
            record_version=project.version,
            changed_fields=tuple(
                sorted(
                    name
                    for name, value in (
                        ("description", project.description),
                        ("name", project.name),
                        ("opened_at", project.opened_at),
                        ("state", project.state),
                    )
                    if value is not None
                )
            ),
            source_capability=authorization.capability.value,
            actor_class=RecordEventActorClass.PRINCIPAL,
            classification=NON_MEMORY_CLASSIFICATION,
            occurred_at=project.opened_at,
            correlation_id=authorization.correlation_id,
        )
        unit_of_work.record_events.stage(project_event)
        link = unit_of_work.projects.get_project_entity_link(principal_id, project.project_id)
        if link is None or link.project_entity_id is None:
            raise InternalError()
        unit_of_work.record_events.stage(
            RecordEventDraft.issue(
                principal_id=principal_id,
                record_family=RecordEventFamily.ENTITY,
                record_id=link.project_entity_id,
                event_kind=RecordEventKind.CREATED,
                record_version=1,
                changed_fields=("canonical_name", "display_name", "entity_type", "status"),
                source_capability=authorization.capability.value,
                actor_class=RecordEventActorClass.PRINCIPAL,
                classification=NON_MEMORY_CLASSIFICATION,
                occurred_at=project.opened_at,
                correlation_id=authorization.correlation_id,
                causation_event_id=project_event.event_id,
            )
        )

    def _continuity_projects_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateProject
    ) -> _Result:
        """Versioned update of any Project field, clears included; no reopen."""
        digest = _authoring_digest(
            command.capability.value,
            {
                "description": command.description,
                "expected_version": command.expected_version,
                "name": command.name,
                "project_id": command.project_id,
                "state": None if command.state is None else command.state.value,
                "aliases": command.aliases,
                "project_number": command.project_number,
                "sector": None if command.sector is None else command.sector.value,
                "type": None if command.type is None else command.type.value,
                "address": command.address,
                "city": command.city,
                "county": command.county,
                "address_state": command.address_state,
                "zip": command.zip,
                "value": None if command.value is None else str(command.value),
                "scheduled_start": (
                    None if command.scheduled_start is None else command.scheduled_start.isoformat()
                ),
                "contract_start": (
                    None if command.contract_start is None else command.contract_start.isoformat()
                ),
                "actual_start": (
                    None if command.actual_start is None else command.actual_start.isoformat()
                ),
                "scheduled_finish": (
                    None
                    if command.scheduled_finish is None
                    else command.scheduled_finish.isoformat()
                ),
                "contract_finish": (
                    None if command.contract_finish is None else command.contract_finish.isoformat()
                ),
                "actual_finish": (
                    None if command.actual_finish is None else command.actual_finish.isoformat()
                ),
                "clear_fields": sorted(command.clear_fields),
            },
        )
        return self._continuity_project_mutation(
            unit_of_work,
            authorization,
            project_id=command.project_id,
            mutate=lambda: unit_of_work.projects.update_project(
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                expected_version=command.expected_version,
                idempotency_key=command.idempotency_key,
                request_digest=digest,
                name=command.name,
                description=command.description,
                state=command.state,
                now=authorization.at,
                aliases=command.aliases,
                project_number=command.project_number,
                sector=command.sector,
                type_=command.type,
                address=command.address,
                city=command.city,
                county=command.county,
                address_state=command.address_state,
                zip_=command.zip,
                value=command.value,
                scheduled_start=command.scheduled_start,
                contract_start=command.contract_start,
                actual_start=command.actual_start,
                scheduled_finish=command.scheduled_finish,
                contract_finish=command.contract_finish,
                actual_finish=command.actual_finish,
                clear_fields=command.clear_fields,
            ),
        )

    def _continuity_projects_close(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CloseProject
    ) -> _Result:
        """Versioned close of an active or on-hold Project."""
        digest = _authoring_digest(
            command.capability.value,
            {
                "expected_version": command.expected_version,
                "project_id": command.project_id,
            },
        )
        return self._continuity_project_mutation(
            unit_of_work,
            authorization,
            project_id=command.project_id,
            mutate=lambda: unit_of_work.projects.close_project(
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                expected_version=command.expected_version,
                idempotency_key=command.idempotency_key,
                request_digest=digest,
                now=authorization.at,
            ),
        )

    def _continuity_project_mutation(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        *,
        project_id: str,
        mutate: object,
    ) -> _Result:
        from my_pa.domain.situation.project_history import (
            ProjectIdempotencyConflictError,
            ProjectIllegalTransitionError,
            ProjectVersionConflictError,
        )

        principal_id = authorization.principal.principal_id
        try:
            with _translated():
                # WP-RE-02: the row as it stands under the write's own lock, so
                # an APPLIED update's `changed_fields` compares exactly the
                # version the update advanced from. `update_project` and
                # `close_project` take this same lock first; taking it here
                # adds no new lock and changes no order.
                before = unit_of_work.projects.lock_project(principal_id, project_id)
                receipt = mutate()  # type: ignore[operator]
        except ProjectIllegalTransitionError:
            raise ConflictError(SafeDetail.PROJECT_ID) from None
        except ProjectIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        except ProjectNumberConflictError:
            raise ConflictError(SafeDetail.PROJECT_NUMBER) from None
        except ProjectVersionConflictError as conflict:
            current = unit_of_work.projects.get_project(principal_id, project_id)
            receipt = conflict.receipt
            if (
                receipt.history.outcome.value != "rejected"
                or receipt.history.before_version != receipt.history.after_version
                or current is None
                or current != receipt.project
                or current.version != receipt.history.before_version
            ):
                raise InternalError() from None
            raise _CommitRejectedConflictError(ConflictError(SafeDetail.PROJECT_ID)) from None
        if receipt is None:
            raise NotFoundError(SafeDetail.PROJECT_ID)
        if not receipt.replayed and receipt.history.outcome is TaskMutationOutcome.APPLIED:
            unit_of_work.record_events.stage(
                _project_mutation_record_event(authorization, before, receipt)
            )
        payload = self._continuity_project_payload(unit_of_work, receipt.project)
        payload["replayed"] = receipt.replayed
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONTINUITY_TRUST_BASIS),
        )

    def _continuity_situations_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateSituation
    ) -> _Result:
        """Open one Situation from an explicit user instruction."""
        principal_id = authorization.principal.principal_id
        digest = _authoring_digest(
            command.capability.value,
            {"title": command.title, "description": command.description},
        )
        object_id = issue_identifier(IdKind.SITUATION)
        with _translated():
            authoring = unit_of_work.continuity_authoring
            try:
                owned = authoring.reserve(
                    principal_id=principal_id,
                    idempotency_key=command.idempotency_key,
                    capability=command.capability.value,
                    payload_digest=digest,
                    object_id=object_id,
                )
            except AuthoringConflictError:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
            if not owned:
                prior = authoring.recall(principal_id, command.idempotency_key)
                if prior is None:
                    raise InternalError()
                situation = unit_of_work.situations.get_situation(principal_id, prior.object_id)
                if situation is None:
                    raise InternalError()
                return self._situation_authoring_result(authorization, situation, replayed=True)
            situation = authoring.author_situation(
                principal_id=authorization.principal.principal_id,
                situation_id=object_id,
                title=command.title,
                description=command.description,
            )
        return self._situation_authoring_result(authorization, situation, replayed=False)

    def _continuity_tasks_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RecordTask
    ) -> _Result:
        """Record one accepted Task from an explicit user instruction."""
        principal_id = authorization.principal.principal_id
        digest = _authoring_digest(
            command.capability.value,
            {
                "title": command.title,
                "project_id": command.project_id,
                "situation_id": command.situation_id,
                "due_at": None if command.due_at is None else format_rfc3339(command.due_at),
            },
        )
        with _translated():
            if command.project_id is not None and (
                unit_of_work.projects.get_project(principal_id, command.project_id) is None
            ):
                raise NotFoundError(SafeDetail.PROJECT_ID)
            if command.situation_id is not None and (
                unit_of_work.situations.get_situation(principal_id, command.situation_id) is None
            ):
                raise NotFoundError(SafeDetail.SITUATION_ID)
            self._refuse_an_issue_situation(unit_of_work, principal_id, command.situation_id)
            authoring = unit_of_work.continuity_authoring
            object_id = issue_identifier(IdKind.TASK)
            try:
                owned = authoring.reserve(
                    principal_id=principal_id,
                    idempotency_key=command.idempotency_key,
                    capability=command.capability.value,
                    payload_digest=digest,
                    object_id=object_id,
                )
            except AuthoringConflictError:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
            if not owned:
                prior = authoring.recall(principal_id, command.idempotency_key)
                if prior is None:
                    raise InternalError()
                return _Result(
                    payload={
                        "task_id": prior.object_id,
                        "title": command.title,
                        "state": "open",
                        "evidence_state": "accepted",
                        "acceptance_kind": "direct_principal",
                        "project_id": command.project_id,
                        "situation_id": command.situation_id,
                        "due_at": (
                            None if command.due_at is None else format_rfc3339(command.due_at)
                        ),
                        "replayed": True,
                    },
                    disclosure=unenrolled_disclosure(
                        authorization.at, trust_basis=_CONTINUITY_TRUST_BASIS
                    ),
                )
            task, opened_event_id = authoring.author_task(
                principal_id=principal_id,
                task_id=object_id,
                title=command.title,
                origin_evidence_ref=authorization.request_id,
                project_id=command.project_id,
                situation_id=command.situation_id,
                due_at=command.due_at,
            )
            # WP-RE-02 (G1-TX-003): this path writes the Task without
            # `TaskManagementService`, so it stages its own `created` event. The
            # row is inserted at the column's default version, 1; the receipt is
            # the OPENED lifecycle event that recorded it.
            unit_of_work.record_events.stage(
                RecordEventDraft.issue(
                    principal_id=principal_id,
                    record_family=RecordEventFamily.TASK,
                    record_id=task.task_id,
                    event_kind=RecordEventKind.CREATED,
                    record_version=1,
                    changed_fields=_continuity_task_created_fields(task),
                    source_capability=command.capability.value,
                    actor_class=RecordEventActorClass.PRINCIPAL,
                    classification=NON_MEMORY_CLASSIFICATION,
                    occurred_at=task.opened_at,
                    source_receipt_id=opened_event_id,
                    correlation_id=authorization.correlation_id,
                )
            )
        return _Result(
            payload={
                "task_id": task.task_id,
                "title": task.title,
                "state": task.state.value,
                "evidence_state": task.evidence_state.value,
                "acceptance_kind": (
                    task.acceptance_kind.value if task.acceptance_kind is not None else None
                ),
                "project_id": task.project_id,
                "situation_id": task.situation_id,
                "due_at": None if task.due_at is None else format_rfc3339(task.due_at),
                "replayed": False,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONTINUITY_TRUST_BASIS),
        )

    @staticmethod
    def _project_data_fields(project: Project) -> dict[str, object]:
        """The 16 fields added beyond the original Project shape, as their wire form.

        Shared by `_project_authoring_result` and `_continuity_project_payload`,
        which are otherwise two independently-maintained literals — this is the
        one place both draw from so the two cannot drift apart on these fields.
        """
        return {
            "aliases": list(project.aliases),
            "project_number": project.project_number,
            "sector": None if project.sector is None else project.sector.value,
            "type": None if project.type is None else project.type.value,
            "address": project.address,
            "city": project.city,
            "county": project.county,
            "address_state": project.address_state,
            "zip": project.zip,
            "value": None if project.value is None else str(project.value),
            "scheduled_start": (
                None if project.scheduled_start is None else project.scheduled_start.isoformat()
            ),
            "contract_start": (
                None if project.contract_start is None else project.contract_start.isoformat()
            ),
            "actual_start": (
                None if project.actual_start is None else project.actual_start.isoformat()
            ),
            "scheduled_finish": (
                None if project.scheduled_finish is None else project.scheduled_finish.isoformat()
            ),
            "contract_finish": (
                None if project.contract_finish is None else project.contract_finish.isoformat()
            ),
            "actual_finish": (
                None if project.actual_finish is None else project.actual_finish.isoformat()
            ),
        }

    def _project_authoring_result(
        self, authorization: Authorization, project: Project, *, replayed: bool
    ) -> _Result:
        return _Result(
            payload={
                "project_id": project.project_id,
                "name": project.name,
                "state": project.state.value,
                "description": project.description,
                "replayed": replayed,
                "version": project.version,
                **self._project_data_fields(project),
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONTINUITY_TRUST_BASIS),
        )

    def _continuity_project_payload(
        self, unit_of_work: UnitOfWork, project: Project
    ) -> dict[str, object]:
        return {
            "project_id": project.project_id,
            "name": project.name,
            "state": project.state.value,
            "description": project.description,
            "participants": list(project.participants),
            "canonical_participations": self._canonical_participations(
                unit_of_work, project.principal_id, project.project_id
            ),
            "opened_at": format_rfc3339(project.opened_at),
            "closed_at": None if project.closed_at is None else format_rfc3339(project.closed_at),
            "created_at": format_rfc3339(project.created_at),
            "updated_at": format_rfc3339(project.updated_at),
            "version": project.version,
            **self._project_data_fields(project),
        }

    def _canonical_participations(
        self, unit_of_work: UnitOfWork, principal_id: str, project_id: str
    ) -> list[dict[str, object]]:
        """Active RI participations for a bound Continuity Project, or empty.

        Unresolved linkage is an empty list rather than a refusal: a Project
        read still answers, and the JSON `participants` echo remains the
        non-authoritative field it was. The bound entity id is not published.
        """
        link = unit_of_work.projects.get_project_entity_link(principal_id, project_id)
        if (
            link is None
            or link.linkage_state is not ProjectEntityLinkageState.BOUND
            or link.project_entity_id is None
        ):
            return []
        entity = unit_of_work.entities.get(principal_id, link.project_entity_id)
        if entity is None or entity.entity_type is not EntityType.PROJECT:
            return []
        rows = unit_of_work.entities.project_participations_as_project(
            principal_id, link.project_entity_id
        )
        summaries: list[dict[str, object]] = [
            {
                "participant_entity_id": row.participant_entity_id,
                "role_code": row.role_code,
                "relationship_status_code": row.relationship_status_code.value,
                "participation_id": row.participation_id,
                "state": row.state.value,
            }
            for row in rows
            if row.state is EntityProjectParticipationState.ACTIVE
        ]
        summaries.sort(key=lambda item: str(item["participation_id"]))
        return summaries

    def _bound_project_entity_id(
        self, unit_of_work: UnitOfWork, principal_id: str, project_id: str
    ) -> str:
        """Resolve a Continuity Project to its bound project-type Entity.

        A missing or foreign `project_id` is the same `not_found` as
        `continuity.projects.read`. Unresolved linkage is `conflict` naming
        `project_id` and does not mint an Entity. A bound row whose entity is
        missing or not a project is also `conflict`; nothing here guesses.
        """
        if unit_of_work.projects.get_project(principal_id, project_id) is None:
            raise NotFoundError(SafeDetail.PROJECT_ID)
        link = unit_of_work.projects.get_project_entity_link(principal_id, project_id)
        if (
            link is None
            or link.linkage_state is not ProjectEntityLinkageState.BOUND
            or link.project_entity_id is None
        ):
            raise ConflictError(SafeDetail.PROJECT_ID)
        entity = unit_of_work.entities.get(principal_id, link.project_entity_id)
        if entity is None or entity.entity_type is not EntityType.PROJECT:
            raise ConflictError(SafeDetail.PROJECT_ID)
        return link.project_entity_id

    def _require_project_typed_entity(
        self, unit_of_work: UnitOfWork, principal_id: str, project_entity_id: str
    ) -> None:
        """Refuse a direct project-end that is not a project in this partition.

        Absence and a non-project type are the same `not_found`, so this cannot
        be used as a type oracle.
        """
        entity = unit_of_work.entities.get(principal_id, project_entity_id)
        if entity is None or entity.entity_type is not EntityType.PROJECT:
            raise NotFoundError(SafeDetail.PROJECT_ENTITY_ID)

    def _situation_authoring_result(
        self, authorization: Authorization, situation: Situation, *, replayed: bool
    ) -> _Result:
        return _Result(
            payload={
                "situation_id": situation.situation_id,
                "title": situation.title,
                "state": situation.state.value,
                "description": situation.description,
                "replayed": replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONTINUITY_TRUST_BASIS),
        )

    # ---- the managed-document plane ----------------------------------------
    #
    # Six handlers, and every one of them is the same three lines: resolve the
    # byte store, build the WP-27 command with the Principal the authorization
    # already resolved, and hand both to `ManagedDocumentService`. **No managed
    # rule is restated here.** Expected-version checking, idempotency, the
    # replay pre-read, the write ordering, the partition predicate on every
    # statement and the containment of every byte all stay in WP-27's service,
    # its repository and its store. What this layer adds is the seat: a
    # `documents.` request is authorized, audited and refused by exactly the
    # machinery every other capability meets, which is the whole of what WP-27
    # left for WP-28 to do.
    #
    # `principal_id=authorization.principal.principal_id` is the one thing these
    # handlers say about identity, and it is the only spelling
    # `tests/architecture/test_principal_is_never_caller_supplied.py` claim 3
    # admits. The transport-facing commands have no `principal_id` field at all,
    # so there is nothing a caller could have supplied for this to be confused
    # with.

    def _managed_store(self) -> ManagedByteStore:
        """The composed byte store, or a refusal that this build has no managed plane.

        `unsupported` rather than `internal_error`: a process started with no
        `MY_PA_MANAGED_DOCUMENT_ROOT` has no managed plane, which is a fact about
        the build and not a fault in the request. It is also unreachable through
        a transport — `available_capabilities` withholds every `documents.` name from
        `capabilities.get` and from the MCP tool list — so this is the floor
        under that rather than the gate. Two ways to be told the same true thing,
        and neither is a path that writes bytes somewhere unconfigured.
        """
        store = self._managed_store_or_none
        if store is None:
            raise UnsupportedError()
        return store

    def _documents_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateManagedDocument,
    ) -> _Result:
        """`documents.create`: the first immutable version of a new managed document."""
        store = self._managed_store()
        with _translated(), _managed_translated():
            receipt = self._managed.create(
                unit_of_work.managed_documents,
                store,
                CreateManagedDocumentCommand(
                    principal_id=authorization.principal.principal_id,
                    title=command.title,
                    media_type=command.media_type,
                    content=command.content,
                    idempotency_key=command.idempotency_key,
                ),
                at=authorization.at,
            )
        return self._managed_receipt(authorization, receipt)

    def _documents_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseManagedDocument,
    ) -> _Result:
        """`documents.revise`: append a successor version, refusing a stale expectation."""
        store = self._managed_store()
        with _translated(), _managed_translated():
            receipt = self._managed.revise(
                unit_of_work.managed_documents,
                store,
                ReviseManagedDocumentCommand(
                    principal_id=authorization.principal.principal_id,
                    document_id=command.document_id,
                    expected_version_number=command.expected_version_number,
                    title=command.title,
                    media_type=command.media_type,
                    content=command.content,
                    idempotency_key=command.idempotency_key,
                ),
                at=authorization.at,
            )
        return self._managed_receipt(authorization, receipt)

    def _documents_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadManagedDocument,
    ) -> _Result:
        """`documents.read`: one stored version, with its bytes when they were asked for.

        A document this Principal does not own, one that does not exist, and a
        version identifier belonging to another document are one answer:
        `not_found`, naming the field and no identifier. WP-27's service collapses
        the three so the read cannot map identifiers this Principal may not see,
        and this preserves the collapse rather than re-deriving it.
        """
        store = self._managed_store()
        with _translated(), _managed_translated():
            found = self._managed.read(
                unit_of_work.managed_documents,
                store,
                ReadManagedDocumentCommand(
                    principal_id=authorization.principal.principal_id,
                    document_id=command.document_id,
                    version_id=command.version_id,
                    include_bytes=command.include_bytes,
                ),
            )
        if found is None:
            raise NotFoundError(SafeDetail.DOCUMENT_ID)
        version = found.version
        view = ManagedDocumentVersionView(
            document_id=version.document_id,
            version_id=version.version_id,
            version_number=version.version_number,
            supersedes_version_id=version.supersedes_version_id,
            title=version.title,
            media_type=version.media_type,
            content_sha256=version.content_sha256,
            byte_size=version.byte_size,
            recorded_at=version.recorded_at,
            is_current=found.is_current,
            state=found.state,
            content_base64=(
                None
                if found.content is None
                else base64.b64encode(found.content.bytes_).decode("ascii")
            ),
        )
        return _Result(
            payload={"version": view.to_canonical_dict()},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MANAGED_TRUST_BASIS),
        )

    def _documents_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListManagedDocuments,
    ) -> _Result:
        """`documents.list`: one bounded page of this Principal's documents, newest first.

        Bounded by the same published page size every other listing here uses
        (`D-24`), so `capabilities.get` states the limit a caller will actually
        get. One row past the page is read so that truncation is a fact rather
        than a guess.
        """
        page_size = self._page_size(command.limit)
        # Composed or not composed: the plane is one thing. A listing or a
        # lifecycle transition needs no bytes, but answering one in a build
        # with no managed root would be answering about a plane that does not
        # exist — and would make `tools/list` and `tools/call` disagree, since
        # `available_capabilities` withholds all six together.
        self._managed_store()
        with _translated(), _managed_translated():
            found = self._managed.list_documents(
                unit_of_work.managed_documents,
                ListManagedDocumentsCommand(
                    principal_id=authorization.principal.principal_id,
                    limit=page_size + 1,
                    include_archived=command.include_archived,
                ),
            )
        truncated = len(found) > page_size
        return _Result(
            payload={
                "documents": [
                    ManagedDocumentListEntry(
                        document_id=document.document_id,
                        state=document.state,
                        title=document.title,
                        media_type=document.media_type,
                        version_count=document.version_count,
                        latest_version_id=document.latest_version_id,
                        latest_version_number=document.latest_version_number,
                        created_at=document.created_at,
                        latest_recorded_at=document.latest_recorded_at,
                    ).to_canonical_dict()
                    for document in found[:page_size]
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_MANAGED_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated, reason="page_size_reached" if truncated else None
                ),
                extra_limitations=((Limitation.LISTING_HAS_NO_CONTINUATION,) if truncated else ()),
            ),
        )

    # --- the relationship-intelligence entity plane (WP-RI-05) ---------------
    #
    # Six reads, one purpose, no writes. Each answers from the acting
    # Principal's own partition, so each carries `_ENTITY_TRUST_BASIS` and an
    # unenrolled disclosure: an entity belongs to no `src_…` and no `enr_…`, and
    # naming one would be inventing a grant.

    def _entity_plane(self) -> None:
        """Refuse when this build has not enabled the relationship plane.

        `unsupported` rather than an answer, for the reason `_managed_store`
        gives: a process without `MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED` has no
        relationship plane, which is a fact about the build and not a fault in
        the request.

        **This is the floor, and it was missing.** `available_capabilities`
        withholds the fifty-five `entities.` names, and two readers consult it —
        `capabilities.get` and the MCP tool list. The HTTP transport is not one
        of them: `/v1/{capability}` routes by path segment and `_run` dispatches
        straight from `_HANDLERS`, so every one of the six executed and
        answered with entity rows on a build that reported them as
        `not_implemented`. A manifest describing a different build than the one
        running is exactly what `_capabilities_get` says it exists to prevent,
        and `ops/runbooks/relationship-intelligence.md` told the operator that
        unsetting the variable "withholds all five immediately", which was true
        of publication and false of execution.

        Every handler that reads the plane calls this first, so the refusal does
        not depend on which transport asked.
        """
        if not self._relationship_intelligence_enabled:
            raise UnsupportedError()

    def _entity_writes(self) -> None:
        """Refuse when this build has not enabled the entity plane's write half.

        The same floor `_entity_plane` is, one switch narrower, and it exists for
        the same reason that one does: `available_capabilities` withholds the
        thirty-eight entity write names and two readers consult it -- `capabilities.get`
        and the MCP tool list -- while the HTTP transport consults neither. It
        routes by path segment and `_run` dispatches straight from `_HANDLERS`,
        so a build with `MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED` unset
        would report every write as `not_implemented` and then execute it.

        `unsupported` and not `denied`: a process without the switch has no write
        half, which is a fact about the build and not a fault in the request or
        a shortfall in the caller's authority.

        Every write handler calls this rather than `_entity_plane`, so the
        refusal does not depend on which transport asked, and the plane check is
        made first so a build with neither switch answers for the missing plane
        rather than for the missing half of it.
        """
        self._entity_plane()
        if not self._relationship_intelligence_writes_enabled:
            raise UnsupportedError()

    # ---- the Relationship Memory plane -------------------------------------
    #
    # Nine handlers over two services, and the shape every plane here uses:
    # resolve the gate, build the use-case command with the Principal the
    # authorization already resolved, and hand both to `RelationshipMemoryService`
    # for canonical memory operations or `RelationshipMemoryProposalService` for
    # the candidate producer. No memory rule is restated in this file. Which
    # authority a direct write carries, which classification floor a kind implies,
    # whether a subject may be written to, and how a replay is decided all stay in
    # the services, the repository and the domain, so a second copy here cannot
    # disagree with them.
    #
    # `principal_id=authorization.principal.principal_id` is the only thing these
    # handlers say about identity, and the transport-facing commands have no
    # `principal_id` field at all, so there is nothing a caller could have
    # supplied for it to be confused with.

    def _relationship_memory_plane(self) -> None:
        """Refuse when this build has not enabled the Relationship Memory plane.

        The floor `_entity_plane` documents, for the same reason and against the
        same gap: `available_capabilities` withholds this plane's names from
        `capabilities.get` and from the MCP tool list, and the HTTP transport
        consults neither — it routes by path segment straight into `_HANDLERS`.
        Every handler below calls this first, so the refusal does not depend on
        which transport asked.

        It requires the entity plane too, and that is not belt and braces: a
        memory binds a generalized Entity as its subject, and the repository
        proves the subject belongs to the acting Principal by reading
        `knowledge.entities`. A build serving memories without the plane that
        owns their subjects would be serving writes it cannot validate.
        """
        if not self._relationship_intelligence_enabled or not self._relationship_memory_enabled:
            raise UnsupportedError()

    def _memory_repository(self, unit_of_work: UnitOfWork) -> RelationshipMemoryRepository:
        self._relationship_memory_plane()
        return unit_of_work.relationship_memory

    def _relationship_memory_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateRelationshipMemory,
    ) -> _Result:
        """`relationship_memory.create`: one direct user-authored memory."""
        repository = self._memory_repository(unit_of_work)
        with _translated(), _memory_translated():
            admission = self._memory.create(
                repository,
                CreateMemoryCommand(
                    principal_id=authorization.principal.principal_id,
                    subject_entity_id=command.entity_id,
                    memory_kind=command.kind,
                    statement=command.statement,
                    structured_value=command.structured_value,
                    context_links=_memory_links(command.context_links),
                    pinned=command.pinned,
                    observed_at=command.observed_at,
                    effective_from=command.effective_from,
                    effective_to=command.effective_to,
                    idempotency_key=command.idempotency_key,
                ),
                at=authorization.at,
            )
        return self._memory_receipt(authorization, admission)

    def _relationship_memory_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseRelationshipMemory,
    ) -> _Result:
        """`relationship_memory.revise`: append a successor, refusing a stale expectation."""
        repository = self._memory_repository(unit_of_work)
        principal_id = authorization.principal.principal_id
        with _translated(), _memory_translated():
            existing = self._memory.get(repository, command.memory_id, principal_id=principal_id)
            if existing is None:
                raise NotFoundError(SafeDetail.MEMORY_ID)
            admission = self._memory.revise(
                repository,
                ReviseMemoryCommand(
                    principal_id=principal_id,
                    memory_id=command.memory_id,
                    expected_version=command.expected_version,
                    statement=command.statement,
                    memory_kind=command.kind,
                    structured_value=command.structured_value,
                    context_links=_memory_links(command.context_links),
                    pinned=command.pinned,
                    observed_at=command.observed_at,
                    effective_from=command.effective_from,
                    effective_to=command.effective_to,
                    correction_reason=command.correction_reason,
                    idempotency_key=command.idempotency_key,
                ),
                at=authorization.at,
                current_kind=existing.memory.memory_kind,
            )
        return self._memory_receipt(authorization, admission)

    def _relationship_memory_archive(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ArchiveRelationshipMemory,
    ) -> _Result:
        """`relationship_memory.archive`: withdraw one memory, reversibly."""
        repository = self._memory_repository(unit_of_work)
        with _translated(), _memory_translated():
            admission = self._memory.archive(
                repository,
                ArchiveMemoryCommand(
                    principal_id=authorization.principal.principal_id,
                    memory_id=command.memory_id,
                    expected_version=command.expected_version,
                    idempotency_key=command.idempotency_key,
                ),
                at=authorization.at,
            )
        return self._memory_receipt(authorization, admission)

    def _relationship_memory_restore(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RestoreRelationshipMemory,
    ) -> _Result:
        """`relationship_memory.restore`: return one archived memory to the current set."""
        repository = self._memory_repository(unit_of_work)
        with _translated(), _memory_translated():
            admission = self._memory.restore(
                repository,
                ArchiveMemoryCommand(
                    principal_id=authorization.principal.principal_id,
                    memory_id=command.memory_id,
                    expected_version=command.expected_version,
                    idempotency_key=command.idempotency_key,
                ),
                at=authorization.at,
            )
        return self._memory_receipt(authorization, admission)

    def _relationship_memory_get(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetRelationshipMemory,
    ) -> _Result:
        """`relationship_memory.get`: one memory, its current version and provenance."""
        repository = self._memory_repository(unit_of_work)
        with _translated(), _memory_translated():
            detail = self._memory.get(
                repository, command.memory_id, principal_id=authorization.principal.principal_id
            )
        if detail is None:
            raise NotFoundError(SafeDetail.MEMORY_ID)
        return _Result(
            payload={"memory": _memory_view(detail, include_statement=command.include_statement)},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEMORY_TRUST_BASIS),
        )

    def _relationship_memory_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListRelationshipMemories,
    ) -> _Result:
        """`relationship_memory.list`: one bounded page of one entity's memories."""
        repository = self._memory_repository(unit_of_work)
        limit = self._page_size(command.page_size)
        with _translated(), _memory_translated():
            page = self._memory.list_for_entity(
                repository,
                principal_id=authorization.principal.principal_id,
                subject_entity_id=command.entity_id,
                limit=limit,
                kinds=_memory_kinds(command.kinds),
                lifecycle=command.lifecycle,
                context_entity_id=command.context_entity_id,
                as_of=command.as_of,
                after_memory_id=command.after,
            )
        return self._memory_page(authorization, page, include_statement=command.include_statement)

    def _relationship_memory_search(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SearchRelationshipMemories,
    ) -> _Result:
        """`relationship_memory.search`: lexical matches over eligible current memories."""
        repository = self._memory_repository(unit_of_work)
        limit = self._page_size(command.page_size)
        with _translated(), _memory_translated():
            page = self._memory.search(
                repository,
                principal_id=authorization.principal.principal_id,
                query=command.query,
                limit=limit,
                subject_entity_id=command.entity_id,
                kinds=_memory_kinds(command.kinds),
                after_memory_id=command.after,
            )
        return self._memory_page(authorization, page, include_statement=True)

    def _relationship_memory_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetRelationshipMemoryHistory,
    ) -> _Result:
        """`relationship_memory.history`: every stored version of one memory."""
        repository = self._memory_repository(unit_of_work)
        limit = self._page_size(command.page_size)
        with _translated(), _memory_translated():
            versions, truncated = self._memory.history(
                repository,
                command.memory_id,
                principal_id=authorization.principal.principal_id,
                limit=limit,
                after_version_id=command.after,
            )
        return _Result(
            payload={
                "memory_id": command.memory_id,
                "versions": [_memory_version_view(version) for version in versions],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_MEMORY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=versions[-1].memory_version_id if truncated and versions else None,
                ),
            ),
        )

    def _memory_receipt(self, authorization: Authorization, admission: MemoryAdmission) -> _Result:
        """The one shape all four memory writes answer with.

        No statement. A receipt acknowledges that a record is durable, and one
        that echoed the note would put it on a second surface for no gain — the
        caller already has it, and a *replayed* receipt would put an earlier
        caller's text on this one.
        """
        receipt = admission.receipt
        return _Result(
            payload={
                "memory_id": receipt.memory_id,
                "memory_version_id": receipt.memory_version_id,
                "version_number": receipt.version_number,
                "version": receipt.aggregate_version,
                "lifecycle": receipt.lifecycle_state.value,
                "statement_sha256": receipt.statement_sha256,
                "idempotency_key": receipt.idempotency_key,
                "issued_at": format_rfc3339(receipt.issued_at),
                "created": admission.created,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEMORY_TRUST_BASIS),
        )

    def _memory_page(
        self, authorization: Authorization, page: MemoryPage, *, include_statement: bool
    ) -> _Result:
        """One page of memories, with truncation and withholding stated separately.

        They are different facts and the envelope keeps them apart: `truncation`
        says the page ran out of room and hands a cursor, and
        `memories_withheld_by_policy` says a classification decision removed
        rows this request was not eligible for. A caller reading only the first
        would take a policy omission for the end of the list.
        """
        limitations = (
            (Limitation.LISTING_HAS_NO_CONTINUATION,)
            if page.is_truncated and not page.memories
            else ()
        )
        return _Result(
            payload={
                "memories": [
                    _memory_summary_view(
                        memory,
                        page.listing_facts[memory.memory_id],
                        include_statement=include_statement,
                    )
                    for memory in page.memories
                ],
                "memories_withheld_by_policy": page.withheld_by_policy,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_MEMORY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.memories[-1].memory_id if page.is_truncated and page.memories else None
                    ),
                ),
                extra_limitations=limitations,
            ),
        )

    def _entities_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchEntities
    ) -> _Result:
        """`entities.search`: one bounded page of entities matching a text query.

        One row past the page is fetched and dropped, for the reason
        `_sources_children` does the same: `len(found) == page_size` cannot tell
        a full page from a full page with more behind it, so it reported a
        truncation on a corpus of exactly `page_size` entities and no truncation
        on the last page of a larger one. It also produced neither disclosure,
        because `Truncation` refuses `is_truncated` without a reason -- so the
        one arrangement of rows that made the claim true raised instead of
        answering.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        entity_type = _entity_type_or_refuse(command.entity_type)
        page_size = self._page_size(command.page_size)
        with _translated(), _entity_translated():
            found = unit_of_work.entities.search(
                principal_id,
                command.query,
                entity_type=entity_type,
                limit=page_size + 1,
                after_entity_id=command.after,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={"entities": [_entity_summary_view(summary) for summary in page]},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                # A real cursor now, so `LISTING_HAS_NO_CONTINUATION` is not
                # issued: it would tell a caller to stop while handing them the
                # means to go on, which is the contradiction
                # `_entities_relationships` names.
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].entity_id if truncated and page else None,
                ),
            ),
        )

    def _entities_get(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetEntity
    ) -> _Result:
        """`entities.get`: one entity, or not found.

        An entity another Principal holds is answered exactly as an absent one,
        for the reason `_tasks_read` states: `principal_id` is part of the lookup
        key, so there is no branch here that could distinguish the two.
        """
        self._entity_plane()
        with _translated():
            entity = unit_of_work.entities.get(
                authorization.principal.principal_id, command.entity_id
            )
        if entity is None:
            raise NotFoundError(SafeDetail.TARGET_ID)
        return _Result(
            payload={"entity": _entity_view(entity)},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
        )

    def _entities_resolve(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ResolveEntity
    ) -> _Result:
        """`entities.resolve`: which entity a reference names, or why none.

        **Never raises `NotFoundError`.** "I found nobody" and "I found four
        people and will not choose" are different answers, and collapsing either
        into an error would lose the candidates and the warnings a caller needs
        to narrow. Both are `200` with an `outcome` the caller reads first.
        """
        self._entity_plane()
        request = ResolutionRequest(
            raw_reference=command.reference,
            namespace=_namespace_or_refuse(command.namespace),
            entity_type=_entity_type_or_refuse(command.entity_type),
            scope_entity_id=command.scope_entity_id,
            as_of=command.as_of,
            # The moment the question is being asked, as distinct from the
            # moment it asks about. Without it the resolver had to infer whether
            # a corroborating record was current from whether anyone had written
            # an end date on it, which read a live dated contract as over and an
            # unstarted role as in force.
            at=authorization.at,
        )
        with _translated():
            answer = EntityResolutionService(unit_of_work.entities).resolve(
                authorization.principal.principal_id, request
            )
        return _Result(
            payload={"resolution": _resolution_view(answer)},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                # The reason is not optional decoration: `Truncation` refuses
                # `is_truncated` without one, so an answer that actually dropped
                # a candidate raised here instead of disclosing that it had --
                # the one case the field exists for was the one case it failed.
                truncation=Truncation(
                    is_truncated=answer.candidates_were_truncated,
                    reason=(
                        "candidate_limit_reached" if answer.candidates_were_truncated else None
                    ),
                ),
            ),
        )

    def _entities_context(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetEntityContext
    ) -> _Result:
        """`entities.context`: the bounded context card for one entity.

        **The memory repository is passed only when this build composed the
        plane, and the two switches are read directly rather than through
        `_relationship_memory_plane`.** That helper raises `UnsupportedError`,
        which is the right answer for the nine `relationship_memory.` handlers
        and the wrong one here: `entities.context` is an entity capability, it is
        served by builds that never turned the memory plane on, and refusing it
        for a collection it can honestly decline to speak about would withdraw a
        capability the manifest still publishes.

        Both switches, matching `available_capabilities` exactly, because a
        memory's subject is an Entity whose ownership the memory repository
        proves by reading `knowledge.entities` -- there is no composition in
        which the memory plane is usable without the entity plane, and a
        condition here that disagreed with the one there would compose a
        repository the build does not consider composed.

        `None` is not a quiet degradation: `EntityContextService` turns it into
        `THE_MEMORY_PLANE_IS_UNAVAILABLE` on the card, so a caller reading a
        payload from a build without the plane cannot mistake the empty
        collection for an absence of memories. The property access is guarded by
        that same condition rather than attempted and caught, because
        `UnitOfWork.relationship_memory` *raises* on a unit of work that did not
        compose the plane -- reaching for it first and recovering afterwards
        would make a refusal into control flow.
        """
        self._entity_plane()
        composed = self._relationship_intelligence_enabled and self._relationship_memory_enabled
        memories = unit_of_work.relationship_memory if composed else None
        with _translated():
            card = EntityContextService(unit_of_work.entities, memories).card(
                authorization.principal.principal_id,
                command.entity_id,
                assembled_at=authorization.at,
            )
        if card is None:
            raise NotFoundError(SafeDetail.TARGET_ID)
        with _translated():
            observation_states = _observation_lifecycle_states(
                unit_of_work, authorization.principal.principal_id, card.observations
            )
        return _Result(
            payload={"context_card": _context_card_view(card, lifecycle_states=observation_states)},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=not card.is_complete,
                    # `Truncation` refuses `is_truncated` without a reason, so the
                    # single arrangement of rows that made the claim true -- a card
                    # that actually dropped something -- was the one arrangement
                    # that raised instead of answering. The bound here is the
                    # card's own per-collection ceiling rather than a page size
                    # the caller chose, and the reason says which.
                    reason=None if card.is_complete else "card_collection_limit_reached",
                ),
            ),
        )

    def _entities_unresolved_mentions(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListUnresolvedMentions,
    ) -> _Result:
        """`entities.unresolved_mentions`: one page of references nothing has placed.

        An unlinked `entity_observations` row *is* the unresolved mention, so
        this is a read of that table filtered to rows no entity claims. It is
        the queue `RI-AC-006` asks to be first-class and searchable rather than
        an absence a reader has to infer.

        **Neither value the source produced is disclosed.** The context card
        omits both, because a card summarises an entity that has already been
        identified and the raw text is evidence that lives at its source. This
        queue omits both as well, and publishes `mention_display_name` — a
        separate, optional column a writer fills in deliberately.

        That column exists because the obvious design was wrong and shipped.
        This handler used to publish `normalized_value` on the argument that the
        matchable form is the same class of datum as a `canonical_name` that
        `entities.search` already returns freely. It is not: `normalize_name`
        casefolds and turns punctuation into spaces and removes **no content**,
        so `"A. Chen <a.chen@northwind.test>"` becomes
        `"a chen a chen northwind test"` — local part and domain intact, and
        `is_normalized_name`-true, so nothing downstream can tell it from a long
        real name. The mitigation was then a sentence on the port asking writers
        to supply an extracted name. `f3a8c1d7e592` replaced the sentence with a
        column, while the table still held zero rows and the change cost no
        backfill.

        **Forgetting now fails closed.** A writer that fills nothing publishes
        nothing: the mention is still listed, still carries its source pointers,
        and simply has no text beside it. Disclosure is an affirmative write.

        **Read-only, and it stays that way.** Linking a mention to an entity is
        a governed write and this plane publishes none (`D-RI-21`). A caller can
        see the queue and cannot work it, which the runbook states plainly.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        with _translated(), _entity_translated():
            found = unit_of_work.entities.observations(
                principal_id,
                unresolved_only=True,
                limit=page_size + 1,
                after_observation_id=command.after,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            observation_states = _observation_lifecycle_states(unit_of_work, principal_id, page)
        return _Result(
            payload={
                "mentions": [
                    _with_product_owned_lifecycle(
                        _unresolved_mention_view(item), item, observation_states
                    )
                    for item in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].observation_id if truncated and page else None,
                ),
            ),
        )

    def _entities_observations_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListEntityObservations,
    ) -> _Result:
        """`entities.observations.list`: one bounded page of recorded observations.

        The evidence log, where `entities.unresolved_mentions` is the *queue*.
        They read the same table and answer different questions: the queue is
        the subset nothing has placed, and this is everything -- including the
        mentions that were placed, which the queue by definition never shows.
        A caller working the queue needs the first; a caller auditing what this
        plane was told needs the second, and deriving one from the other would
        mean paging the whole table to find the rows that are missing from it.

        **Neither observed value goes out, here or anywhere on this plane.**
        `_observation_view` publishes identifiers, closed vocabulary members,
        versions and the optional disclosed name, exactly as
        `_unresolved_mention_view` does, and it publishes the state and
        authority columns that view has no use for. The rule is one rule: raw
        observed content is evidence that lives at its source.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        with _translated(), _entity_translated():
            found = unit_of_work.entities.observations(
                principal_id,
                command.entity_id,
                unresolved_only=command.unresolved_only,
                limit=page_size + 1,
                after_observation_id=command.after,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            observation_states = _observation_lifecycle_states(unit_of_work, principal_id, page)
        return _Result(
            payload={
                "observations": [
                    _with_product_owned_lifecycle(
                        _recorded_observation_view(item), item, observation_states
                    )
                    for item in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].observation_id if truncated and page else None,
                ),
            ),
        )

    def _entities_observe(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ObserveEntityMention,
    ) -> _Result:
        """`entities.observe`: record what a source said, and create nothing.

        The handler restates no rule. Which authorities an origin admits,
        whether a product-owned capture may claim a source's standing, what the
        normalized form is and what the ledger row looks like all stay in
        `EntityGovernanceService`, so a second copy here cannot disagree with
        them. What this file supplies is the Principal, the clock, the
        correlation and the audit reference the authorization already resolved
        -- and the command has no field for any of them, so there is nothing a
        caller could have sent for them to be confused with.
        """
        self._entity_writes()
        with _translated(), _entity_governance_translated():
            admission = EntityGovernanceService(unit_of_work.entities).ingest(
                ObserveCommand(
                    principal_id=authorization.principal.principal_id,
                    kind=command.kind,
                    authority=command.authority,
                    observed_value=command.observed_value,
                    observed_at=command.observed_at,
                    idempotency_key=command.idempotency_key,
                    mention_display_name=command.mention_display_name,
                    source_id=command.source_id,
                    source_object_id=command.source_object_id,
                    source_version_id=command.source_version_id,
                    capture_id=command.capture_id,
                    capture_version_id=command.capture_version_id,
                    entity_id=command.entity_id,
                    expected_entity_version=command.expected_entity_version,
                ),
                sources=unit_of_work.sources,
                at=authorization.at,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
            )
        return _Result(
            payload={
                "observation_id": admission.observation_id,
                "kind": admission.kind.value,
                "authority": admission.authority.value,
                "origin": admission.origin.value,
                "state": admission.state.value,
                "resolution_version": admission.resolution_version,
                "entity_id": admission.entity_id,
                "recorded_at": format_rfc3339(admission.recorded_at),
                "idempotency_key": admission.idempotency_key,
                "created": admission.created,
                # The ledger row, which is what a receipt is on this plane.
                #
                # **No count is stated here, and the omission is deliberate.**
                # This comment once counted the writes -- "every one of the
                # eighteen" -- from Phase A, when eighteen was the whole entity
                # write surface; the plane has grown since, and the writes it
                # grew by do not all share the shape the sentence claimed. What is stated instead is
                # what each append path says of itself. The ten identity,
                # identifier and alias writes append through
                # `entity_authoring._record_mutation`, the six directed writes
                # through `SqlEntityRepository._append_mutation`, and the fifteen
                # RI-ENT-WP-11 record-family writes through
                # `EntityFamilyWriteService` into `record_mutation_event`; each of
                # those three hands back the row's own `event_id` under this key
                # and leaves the `receipt_id` column null, and each says so in
                # its own docstring. This handler and
                # `entities.unresolved_mentions.resolve` return the row's
                # `event_id` here too. The identity-correction writes
                # (`entities.merge`, `entities.split` and their previews) answer
                # with an `IdentityOperation`'s own `receipt_id`, which is a
                # different shape and is not characterised by this comment.
                "receipt_id": admission.mutation_event_id,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
        )

    def _entities_unresolved_mentions_resolve(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ResolveUnresolvedMention,
    ) -> _Result:
        """`entities.unresolved_mentions.resolve`: decide one mention, or refuse.

        The fresh resolution is built here and run inside this transaction,
        against the state that exists now rather than the state the queue was
        rendered from. It is handed to the use case as a callable so that module
        cannot reach a second read of the entity plane through it, and so the
        resolver's own request vocabulary stays out of a module whose subject is
        governance.

        `decided_by` is the acting Principal and `ActorClass.USER`, both
        server-supplied. There is no field on the command for either: a caller
        that could name who decided something could name somebody else.
        """
        self._entity_writes()
        principal_id = authorization.principal.principal_id
        resolver = EntityResolutionService(unit_of_work.entities)

        def resolve_now(
            observation: EntityObservation, refused: frozenset[str], at: datetime
        ) -> EntityResolution:
            return resolver.resolve(
                principal_id,
                ResolutionRequest(
                    raw_reference=observation.observed_value,
                    at=at,
                    refused_entity_ids=refused,
                ),
            )

        with _translated(), _entity_governance_translated():
            decided = EntityGovernanceService(unit_of_work.entities).resolve_mention(
                ResolveMentionCommand(
                    principal_id=principal_id,
                    observation_id=command.observation_id,
                    expected_resolution_version=command.expected_resolution_version,
                    disposition=command.disposition,
                    idempotency_key=command.idempotency_key,
                    entity_id=command.entity_id,
                    expected_entity_version=command.expected_entity_version,
                    entity_type=command.entity_type,
                    canonical_name=command.canonical_name,
                    display_name=command.display_name,
                    rejected_entity_id=command.rejected_entity_id,
                    reason=command.reason,
                ),
                resolve=resolve_now,
                at=authorization.at,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                decided_by=principal_id,
                actor_class=ActorClass.USER,
            )
        return _Result(
            payload={
                "decision_id": decided.decision_id,
                "observation_id": decided.observation_id,
                "disposition": decided.disposition.value,
                "resolution_version": decided.resolution_version,
                "entity_id": decided.entity_id,
                "evidence_link_ids": list(decided.evidence_link_ids),
                "decided_at": format_rfc3339(decided.decided_at),
                "idempotency_key": decided.idempotency_key,
                "created": decided.created,
                #: The ledger row, on `entities.observe`'s terms.
                "receipt_id": decided.mutation_event_id,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
            reenrichment_cause_id=(decided.decision_id if decided.created else None),
        )

    def _entities_relationships(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetEntityRelationships,
    ) -> _Result:
        """`entities.relationships`: one bounded page of an entity's typed edges.

        The entity is read first so an unknown identifier is `not_found` rather
        than an empty edge list -- "this person has no recorded relationships"
        and "there is no such person" are different answers.

        **Depth one was the only bound this handler had.** It returned every row
        the repository returned, and the repository returned every edge, so a
        programme with two thousand people on it answered with two thousand
        edges — against `WP-RI-05`'s "bounded output and pagination" and section
        14.4's rule that a tool schema is bounded. One row past the page proves
        the truncation rather than guessing it from a full page, exactly as
        `_sources_children` and `_entities_search` do.

        **The cursor is issued only when it is real.** `next_cursor` is the last
        edge of *this* page, so a caller that passes it back gets the rows after
        it — `after_relationship_id` is a keyset on the same unique column the
        order is taken on, so nothing shifts between requests. When nothing was
        truncated there is no cursor, and `Truncation` refuses one anyway; and
        because a continuation *is* issued here, `LISTING_HAS_NO_CONTINUATION`
        is not, which would otherwise be the disclosure telling a caller to stop
        while handing them the means to go on.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        with _translated(), _entity_translated():
            entity = unit_of_work.entities.get(principal_id, command.entity_id)
            if entity is None:
                raise NotFoundError(SafeDetail.TARGET_ID)
            found = unit_of_work.entities.relationships(
                principal_id,
                command.entity_id,
                direction=command.direction or "any",
                limit=page_size + 1,
                after_relationship_id=command.after,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={
                "relationships": [_relationship_view(edge, authorization.at) for edge in page]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].relationship_id if truncated and page else None,
                ),
            ),
        )

    def _entities_graph(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetEntityGraph,
    ) -> _Result:
        """`entities.graph`: one bounded page of a seeded 1-hop or 2-hop neighborhood.

        Seeds are read first so an unknown or foreign identifier is `not_found`
        naming that field — an empty graph is "this person has no recorded
        neighborhood", not "there is no such person".

        `is_current` is computed only when the caller supplied `as_of`, using
        the same `_assignment_view` / `_relationship_view` rule. The request
        clock is not substituted.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        seeds: list[tuple[str, SafeDetail]] = []
        if command.focus_entity_id is not None:
            seeds.append((command.focus_entity_id, SafeDetail.FOCUS_ENTITY_ID))
        if command.scope_entity_id is not None:
            seeds.append((command.scope_entity_id, SafeDetail.SCOPE_ENTITY_ID))
        seed_ids = frozenset(entity_id for entity_id, _ in seeds)
        with _translated(), _entity_translated():
            for entity_id, detail in seeds:
                if unit_of_work.entities.get(principal_id, entity_id) is None:
                    raise NotFoundError(detail)
            found = unit_of_work.entities.graph_neighborhood(
                principal_id,
                seed_ids,
                hops=command.hops,
                relationship_types=(
                    None
                    if command.relationship_types is None
                    else frozenset(command.relationship_types)
                ),
                limit=page_size + 1,
                after_edge_id=command.after,
            )
        page, truncated = _bounded_graph_edges(found.assignments, found.relationships, page_size)
        last_edge_id = _graph_edge_id(page[-1]) if truncated and page else None
        payload = _graph_view(
            entities=found.entities,
            page=page,
            seed_ids=seed_ids,
            at=command.as_of,
        )
        payload["next_cursor"] = last_edge_id
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=last_edge_id,
                ),
            ),
        )

    # ---- the entity plane's authoring half (WP-RI-A-02) ---------------------
    #
    # Two paged reads and ten writes, over one service. The shape is the one the
    # Relationship Memory handlers use: resolve the gate, hand the use case the
    # Principal the authorization already resolved, and restate no rule. Which
    # duplicate refuses a create, which status a restore returns to, whether a
    # re-bind is a duplicate, and what a stale expectation leaves behind all stay
    # in `application.entity_authoring`, the repository and the domain, so a
    # second copy here cannot disagree with them.
    #
    # `principal_id=authorization.principal.principal_id` is the only thing these
    # handlers say about identity, and the transport commands have no
    # `principal_id` field at all, so there is nothing a caller could have
    # supplied for it to be confused with.

    def _entities_identifiers_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListEntityIdentifiers,
    ) -> _Result:
        """`entities.identifiers.list`: one bounded page of an entity's bindings.

        The entity is read first so an unknown identifier is `not_found` naming
        `entity_id` rather than `cursor` -- `_entity_translated` maps every
        `UnknownScopeError` on this plane to the cursor, which is right for the
        one thing the paged reads refuse and wrong for the entity itself. "There
        is no such person" and "that position is not yours" are different
        answers and a caller can act on only one of them.
        """
        self._entity_plane()
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        with _translated():
            if unit_of_work.entities.get(principal_id, command.entity_id) is None:
                raise NotFoundError(SafeDetail.ENTITY_ID)
        with _translated(), _entity_translated():
            page = unit_of_work.entities.identifier_page(
                command.entity_id,
                principal_id=principal_id,
                limit=page_size,
                states=None if command.states is None else frozenset(command.states),
                namespaces=None if command.namespaces is None else frozenset(command.namespaces),
                after_identifier_id=command.after,
            )
        return _Result(
            payload={
                "entity_id": command.entity_id,
                "identifiers": [_lifecycle_identifier_view(record) for record in page.records],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.records[-1].identifier_id
                        if page.is_truncated and page.records
                        else None
                    ),
                ),
            ),
        )

    def _entities_aliases_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListEntityAliases,
    ) -> _Result:
        """`entities.aliases.list`: one bounded page of an entity's recorded names.

        The entity is read first, for the reason `_entities_identifiers_list`
        states beside its own read.
        """
        self._entity_plane()
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        with _translated():
            if unit_of_work.entities.get(principal_id, command.entity_id) is None:
                raise NotFoundError(SafeDetail.ENTITY_ID)
        with _translated(), _entity_translated():
            page = unit_of_work.entities.alias_page(
                command.entity_id,
                principal_id=principal_id,
                limit=page_size,
                states=None if command.states is None else frozenset(command.states),
                alias_types=(
                    None if command.alias_types is None else frozenset(command.alias_types)
                ),
                after_alias_id=command.after,
            )
        return _Result(
            payload={
                "entity_id": command.entity_id,
                "aliases": [_lifecycle_alias_view(record) for record in page.records],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.records[-1].alias_id if page.is_truncated and page.records else None
                    ),
                ),
            ),
        )

    # ---- RI-ENT-WP-10: the record families' read surface --------------------
    #
    # One composite and four pages. All five read through `unit_of_work.entities`
    # after `self._entity_plane()` -- the read gate -- and never through
    # `self._entity_repository`, which is the *write* gate: routing a read
    # through it would withhold these five from every build that composed the
    # plane without turning writes on, which is the composition the runbook
    # calls the ordinary one.
    #
    # Every one of the five reads the entity first, so an unknown identifier is
    # `not_found` rather than an empty collection. "Nothing is recorded about
    # this person" and "there is no such person" are different answers and a
    # caller can act on only one of them -- the argument `_entities_relationships`
    # makes beside its own read, and these five make it the same way.

    def _entities_profile(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetEntityProfile
    ) -> _Result:
        """`entities.profile`: everything on file about one entity, bounded per collection.

        **A new capability rather than a widening of `entities.context`.** That
        card is a fixed set of keys existing callers already parse, and adding
        collections to it would change a response none of them asked to change.
        The two answer different questions off different tables: the card
        summarises who this is out of aliases, identifiers, assignments, edges,
        observations and memories, and this returns what is recorded out of the
        six entity-bound record families.

        **Bounded like the card, not like the pages.** Each collection is read
        one row past `ENTITY_PROFILE_COLLECTION_LIMIT`, so an overflow is
        observed rather than inferred from a collection that happened to be
        full, and each overflow names itself: a caller told only "something was
        truncated" would have to page all four families to find out which. No
        cursor is issued, and that is deliberate -- a cursor into an assembly of
        seven collections would have to mean seven positions at once. The four
        `entities.*.list` capabilities are the continuation, one family each.

        `partial_result` is not set here. `unenrolled_disclosure` derives it,
        and a handler that also set it would be a second statement of one fact.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        fetch = ENTITY_PROFILE_COLLECTION_LIMIT + 1
        entity_id = command.entity_id
        with _translated(), _entity_translated():
            entity = unit_of_work.entities.get(principal_id, entity_id)
            if entity is None:
                raise NotFoundError(SafeDetail.TARGET_ID)
            entities = unit_of_work.entities
            organization_profile = entities.organization_profile(principal_id, entity_id)
            names, more_names = _profile_collection(
                entities.names(principal_id, entity_id, limit=fetch)
            )
            addresses, more_addresses = _profile_collection(
                entities.addresses(principal_id, entity_id, limit=fetch)
            )
            methods, more_methods = _profile_collection(
                entities.communication_methods(principal_id, entity_id, limit=fetch)
            )
            as_project, more_as_project = _profile_collection(
                entities.project_participations_as_project(principal_id, entity_id, limit=fetch)
            )
            as_participant, more_as_participant = _profile_collection(
                entities.project_participations_as_participant(principal_id, entity_id, limit=fetch)
            )
            as_person, more_as_person = _profile_collection(
                entities.person_organization_affiliations_as_person(
                    principal_id, entity_id, limit=fetch
                )
            )
            as_organization, more_as_organization = _profile_collection(
                entities.person_organization_affiliations_as_organization(
                    principal_id, entity_id, limit=fetch
                )
            )
        limitations = [
            limitation
            for overflowed, limitation in (
                (more_names, EntityProfileLimitation.MORE_NAMES_THAN_THIS_PROFILE_CARRIES),
                (
                    more_addresses,
                    EntityProfileLimitation.MORE_ADDRESSES_THAN_THIS_PROFILE_CARRIES,
                ),
                (
                    more_methods,
                    EntityProfileLimitation.MORE_COMMUNICATION_METHODS_THAN_THIS_PROFILE_CARRIES,
                ),
                (
                    more_as_project,
                    EntityProfileLimitation.MORE_PARTICIPATIONS_AS_PROJECT_THAN_THIS_PROFILE_CARRIES,
                ),
                (
                    more_as_participant,
                    EntityProfileLimitation.MORE_PARTICIPATIONS_AS_PARTICIPANT_THAN_THIS_PROFILE_CARRIES,
                ),
                (
                    more_as_person,
                    EntityProfileLimitation.MORE_AFFILIATIONS_AS_PERSON_THAN_THIS_PROFILE_CARRIES,
                ),
                (
                    more_as_organization,
                    EntityProfileLimitation.MORE_AFFILIATIONS_AS_ORGANIZATION_THAN_THIS_PROFILE_CARRIES,
                ),
            )
            if overflowed
        ]
        is_complete = not limitations
        return _Result(
            payload={
                "profile": {
                    # Limitations and completeness before the records, per
                    # `RI-AC-013`: what was left out belongs above the list it
                    # qualifies, not appended after a reader has already drawn
                    # a conclusion from it.
                    "entity": _entity_view(entity),
                    "assembled_at": format_rfc3339(authorization.at),
                    "limitations": [limitation.value for limitation in limitations],
                    "is_complete": is_complete,
                    "organization_profile": (
                        None
                        if organization_profile is None
                        else _organization_profile_view(organization_profile)
                    ),
                    "names": [_entity_name_view(record) for record in names],
                    "addresses": [_entity_address_view(record) for record in addresses],
                    "communication_methods": [
                        _communication_method_view(record) for record in methods
                    ],
                    "participations_as_project": [
                        _participation_view(record) for record in as_project
                    ],
                    "participations_as_participant": [
                        _participation_view(record) for record in as_participant
                    ],
                    "affiliations_as_person": [_affiliation_view(record) for record in as_person],
                    "affiliations_as_organization": [
                        _affiliation_view(record) for record in as_organization
                    ],
                }
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=not is_complete,
                    # `Truncation` refuses `is_truncated` without a reason. The
                    # bound is this answer's own per-collection ceiling rather
                    # than a page size the caller chose, and the reason says so
                    # -- exactly as `entities.context` distinguishes its card
                    # ceiling from a page.
                    reason=None if is_complete else "profile_collection_limit_reached",
                ),
            ),
        )

    def _entities_names_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListEntityNames
    ) -> _Result:
        """`entities.names.list`: one bounded page of an entity's typed name forms.

        The continuation for the collection `entities.profile` bounds. The
        overflow flag comes off `EntityChildPage` rather than being re-derived
        from the length of the page, which is `_entities_identifiers_list`'s
        idiom: the repository read one row past the ceiling and already knows.
        """
        self._entity_plane()
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        with _translated():
            if unit_of_work.entities.get(principal_id, command.entity_id) is None:
                raise NotFoundError(SafeDetail.TARGET_ID)
        with _translated(), _entity_translated():
            page = unit_of_work.entities.name_page(
                command.entity_id,
                principal_id=principal_id,
                limit=page_size,
                after_entity_name_id=command.after,
            )
        return _Result(
            payload={
                "entity_id": command.entity_id,
                "names": [_entity_name_view(record) for record in page.records],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.records[-1].entity_name_id
                        if page.is_truncated and page.records
                        else None
                    ),
                ),
            ),
        )

    def _entities_addresses_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListEntityAddresses
    ) -> _Result:
        """`entities.addresses.list`: one bounded page of an entity's addresses.

        `_entities_names_list`'s contract over the address family.
        """
        self._entity_plane()
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        with _translated():
            if unit_of_work.entities.get(principal_id, command.entity_id) is None:
                raise NotFoundError(SafeDetail.TARGET_ID)
        with _translated(), _entity_translated():
            page = unit_of_work.entities.address_page(
                command.entity_id,
                principal_id=principal_id,
                limit=page_size,
                after_entity_address_id=command.after,
            )
        return _Result(
            payload={
                "entity_id": command.entity_id,
                "addresses": [_entity_address_view(record) for record in page.records],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.records[-1].entity_address_id
                        if page.is_truncated and page.records
                        else None
                    ),
                ),
            ),
        )

    def _entities_communication_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListEntityCommunicationMethods,
    ) -> _Result:
        """`entities.communication.list`: one bounded page of an entity's channels.

        `_entities_names_list`'s contract over the communication family.
        """
        self._entity_plane()
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        with _translated():
            if unit_of_work.entities.get(principal_id, command.entity_id) is None:
                raise NotFoundError(SafeDetail.TARGET_ID)
        with _translated(), _entity_translated():
            page = unit_of_work.entities.communication_method_page(
                command.entity_id,
                principal_id=principal_id,
                limit=page_size,
                after_communication_method_id=command.after,
            )
        return _Result(
            payload={
                "entity_id": command.entity_id,
                "communication_methods": [
                    _communication_method_view(record) for record in page.records
                ],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.records[-1].communication_method_id
                        if page.is_truncated and page.records
                        else None
                    ),
                ),
            ),
        )

    def _entities_participations_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListEntityParticipations,
    ) -> _Result:
        """`entities.participations.list`: one bounded page from one end of the relation.

        `_entities_names_list`'s contract over the participation family, plus
        the end the caller stated. `perspective` is echoed in the payload
        beside `entity_id` because the two together are what the page is about:
        a caller holding two pages of participations and no perspective on
        either cannot tell which one lists the projects and which lists the
        people.
        """
        self._entity_plane()
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        if command.project_id is not None:
            with _translated():
                entity_id = self._bound_project_entity_id(
                    unit_of_work, principal_id, command.project_id
                )
            perspective = "project"
        elif command.entity_id is None or command.perspective is None:
            raise InvalidRequestError(SafeDetail.SELECTOR)
        else:
            entity_id = command.entity_id
            perspective = command.perspective
            with _translated():
                if unit_of_work.entities.get(principal_id, entity_id) is None:
                    raise NotFoundError(SafeDetail.TARGET_ID)
        with _translated(), _entity_translated():
            page = unit_of_work.entities.participation_page(
                entity_id,
                principal_id=principal_id,
                perspective=perspective,
                limit=page_size,
                after_participation_id=command.after,
            )
        return _Result(
            payload={
                "entity_id": entity_id,
                "perspective": perspective,
                "participations": [_participation_view(record) for record in page.records],
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=(
                        page.records[-1].participation_id
                        if page.is_truncated and page.records
                        else None
                    ),
                ),
            ),
        )

    # --- RI-ENT-WP-11: the record families' writes -------------------------
    #
    # One handler per capability and one shape for all of them: take the port
    # through the *write* gate, translate what the plane refuses, hand the
    # command to `EntityFamilyWriteService`, and answer with `_directed_receipt`.
    # The receipt shape is shared with the directed writes deliberately -- both
    # planes answer with the mutation-ledger row they wrote, and a second
    # payload shape for the same fact would be a second thing to keep true.
    #
    # `_entity_repository` and not `_entity_plane`: these write, so both the
    # plane switch and the write switch apply, which is what that method exists
    # to check once rather than at every call site.
    #
    # **No re-enrichment is registered by any of them, and that is a decision
    # rather than an omission.** `ReenrichmentSubjectKind` has no member for a
    # name, an address, a communication method, a participation or an
    # affiliation, and `_SUBJECT_ID_KINDS` maps every member it does have to an
    # `IdKind`, so a direct caller here could not name the subject it changed.
    # The generic path is the alternative and it is worse: an entry in
    # `TRIGGERS_BY_MUTATION_CAPABILITY` would register Principal-wide work for
    # every one of these writes under a trigger that belongs to a different
    # record family -- `NEW_ALIAS` when no alias row was written, or
    # `ROLE_OR_ORGANIZATION_CHANGE` when no assignment was. Naming a trigger for
    # a change it does not describe is the shape
    # `TRIGGERS_BY_ACCEPTED_PROPOSAL_KIND` records seven absences for. Widening
    # the subject vocabulary belongs to the re-enrichment package.

    def _entities_names_add(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: AddEntityName
    ) -> _Result:
        """`entities.names.add`: record one typed name form for an entity."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.add_name(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_names_supersede(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SupersedeEntityName
    ) -> _Result:
        """`entities.names.supersede`: replace one recorded name with its successor.

        A supersession and never an edit. The receipt names the successor in
        `record_id` and the predecessor in `superseded_id`, so a caller can read
        both back.
        """
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.supersede_name(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_names_retire(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RetireEntityName
    ) -> _Result:
        """`entities.names.retire`: withdraw one recorded name, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.retire_name(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_addresses_add(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: AddEntityAddress
    ) -> _Result:
        """`entities.addresses.add`: record one typed address for an entity."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.add_address(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_addresses_revise(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReviseEntityAddress
    ) -> _Result:
        """`entities.addresses.revise`: replace one recorded address with its successor.

        A supersession and never an edit, exactly as `entities.names.supersede`
        is; the audit's two spellings name one act.
        """
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.revise_address(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_addresses_retire(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RetireEntityAddress
    ) -> _Result:
        """`entities.addresses.retire`: withdraw one recorded address, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.retire_address(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_communication_add(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AddEntityCommunicationMethod,
    ) -> _Result:
        """`entities.communication.add`: record one contact channel for an entity."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.add_communication_method(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_communication_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseEntityCommunicationMethod,
    ) -> _Result:
        """`entities.communication.revise`: replace one contact channel with its successor.

        A supersession and never an edit, exactly as `entities.names.supersede`
        is; the audit's two spellings name one act.
        """
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.revise_communication_method(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_communication_retire(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RetireEntityCommunicationMethod,
    ) -> _Result:
        """`entities.communication.retire`: withdraw one contact channel, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.retire_communication_method(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_participations_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateEntityParticipation,
    ) -> _Result:
        """`entities.participations.create`: record one participation on one project."""
        repository = self._entity_repository(unit_of_work)
        principal_id = authorization.principal.principal_id
        if command.project_id is not None:
            with _translated():
                resolved = self._bound_project_entity_id(
                    unit_of_work, principal_id, command.project_id
                )
            command = replace(command, project_id=None, project_entity_id=resolved)
        elif command.project_entity_id is not None:
            with _translated():
                self._require_project_typed_entity(
                    unit_of_work, principal_id, command.project_entity_id
                )
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.create_participation(
                repository,
                command,
                principal_id=principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_participations_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseEntityParticipation,
    ) -> _Result:
        """`entities.participations.revise`: replace one participation with its successor.

        A supersession and never an edit, exactly as `entities.names.supersede`
        is; the audit's two spellings name one act.
        """
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.revise_participation(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_participations_end(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: EndEntityParticipation,
    ) -> _Result:
        """`entities.participations.end`: withdraw one participation, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.end_participation(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_affiliations_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateEntityAffiliation,
    ) -> _Result:
        """`entities.affiliations.create`: record one person's affiliation."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.create_affiliation(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_affiliations_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseEntityAffiliation,
    ) -> _Result:
        """`entities.affiliations.revise`: replace one affiliation with its successor.

        A supersession and never an edit, exactly as `entities.names.supersede`
        is; the audit's two spellings name one act.
        """
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.revise_affiliation(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_affiliations_end(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: EndEntityAffiliation,
    ) -> _Result:
        """`entities.affiliations.end`: withdraw one affiliation, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated(), _record_family_translated():
            receipt = self._family_writes.end_affiliation(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateEntity
    ) -> _Result:
        """`entities.create`: one entity, or a refusal naming why one already exists."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.create(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_type=command.entity_type,
                display_name=command.display_name,
                aliases=_named_values(command.aliases, "alias_type"),
                identifiers=_named_values(command.identifiers, "namespace"),
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateEntity
    ) -> _Result:
        """`entities.update`: correct a name, a matched name, or a status."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.update(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                display_name=command.display_name,
                canonical_name=command.canonical_name,
                status=command.status,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_archive(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ArchiveEntity
    ) -> _Result:
        """`entities.archive`: withdraw one entity, recording what to restore it to."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.archive(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_restore(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RestoreEntity
    ) -> _Result:
        """`entities.restore`: return one archived entity to the status it held."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.restore(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_identifiers_bind(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: BindEntityIdentifier,
    ) -> _Result:
        """`entities.identifiers.bind`: record one address as this entity's identity."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.bind_identifier(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                namespace=command.namespace,
                display_value=command.display_value,
                effective_from=command.effective_from,
                effective_to=command.effective_to,
                evidence=command.evidence,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_identifiers_retire(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RetireEntityIdentifier,
    ) -> _Result:
        """`entities.identifiers.retire`: withdraw one binding, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.retire_identifier(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                identifier_id=command.identifier_id,
                expected_identifier_version=command.expected_identifier_version,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_identifiers_supersede(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SupersedeEntityIdentifier,
    ) -> _Result:
        """`entities.identifiers.supersede`: replace one binding, atomically."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.supersede_identifier(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                identifier_id=command.identifier_id,
                expected_identifier_version=command.expected_identifier_version,
                namespace=command.namespace,
                display_value=command.display_value,
                effective_from=command.effective_from,
                effective_to=command.effective_to,
                evidence=command.evidence,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_aliases_add(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: AddEntityAlias
    ) -> _Result:
        """`entities.aliases.add`: record one more name this entity goes by."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.add_alias(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                alias_type=command.alias_type,
                display_value=command.display_value,
                effective_from=command.effective_from,
                effective_to=command.effective_to,
                evidence=command.evidence,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        receipt = admission.receipt
        if admission.created and receipt.child_id is not None and receipt.child_version is not None:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.NEW_ALIAS,
                receipt.event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.ENTITY,
                        receipt.entity_id,
                        str(receipt.entity_version),
                    ),
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.ALIAS,
                        receipt.child_id,
                        str(receipt.child_version),
                    ),
                ),
            )
        return self._entity_receipt(authorization, admission)

    def _entities_aliases_retire(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RetireEntityAlias
    ) -> _Result:
        """`entities.aliases.retire`: withdraw one name form, keeping it matchable."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.retire_alias(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                alias_id=command.alias_id,
                expected_alias_version=command.expected_alias_version,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entities_aliases_supersede(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SupersedeEntityAlias,
    ) -> _Result:
        """`entities.aliases.supersede`: correct one name form, naming the successor."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _entity_authoring_translated():
            admission = self._entity_authoring.supersede_alias(
                repository,
                principal_id=authorization.principal.principal_id,
                entity_id=command.entity_id,
                expected_version=command.expected_version,
                alias_id=command.alias_id,
                expected_alias_version=command.expected_alias_version,
                alias_type=command.alias_type,
                display_value=command.display_value,
                effective_from=command.effective_from,
                effective_to=command.effective_to,
                evidence=command.evidence,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        return self._entity_receipt(authorization, admission)

    def _entity_repository(self, unit_of_work: UnitOfWork) -> EntitiesRepository:
        """The entity port, behind the two gates every *writing* handler shares.

        `_entity_writes` and not `_entity_plane`: the sixteen handlers that ask
        for the port through this method all write, so both switches are checked
        here rather than sixteen times. The reads reach `unit_of_work.entities`
        directly after their own `_entity_plane()` call, which is the gate that
        applies to them and the only one that does.
        """
        self._entity_writes()
        return unit_of_work.entities

    def _register_reenrichment(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        trigger: ReenrichmentTrigger,
        cause: str,
        subjects: tuple[ReenrichmentSubject, ...],
    ) -> None:
        try:
            repository = unit_of_work.reenrichment
        except NotImplementedError:
            # Compatibility for older isolated test doubles. Production's
            # SqlAlchemyUnitOfWork always composes the durable repository.
            return
        caller = ProductionReenrichmentCaller(
            repository,
            principal_id=authorization.principal.principal_id,
            policy_version=authorization.decision.policy_version,
        )
        caller.register(trigger, cause, subjects, at=authorization.at)

    def _entity_receipt(
        self, authorization: Authorization, admission: EntityMutationAdmission
    ) -> _Result:
        """The one shape all ten entity writes answer with.

        **No name and no address.** A receipt acknowledges that a record is
        durable; echoing what was written would put a person's mailbox on a
        second surface for no gain, since the caller already has it — and a
        *replayed* receipt would put an earlier caller's value on this one.

        `idempotent_replay` is stated rather than left to be inferred from
        versions. A client whose response was lost retries, gets this, and has to
        know whether its retry wrote anything; comparing versions cannot answer
        that, because a concurrent writer could have advanced them either way.
        """
        receipt = admission.receipt
        return _Result(
            payload={
                "record_id": receipt.record_id,
                "record_family": receipt.record_family.value,
                "entity_id": receipt.entity_id,
                "entity_version": receipt.entity_version,
                "lifecycle_state": receipt.entity_status.value,
                "child_id": receipt.child_id,
                "child_version": receipt.child_version,
                "child_state": receipt.child_state,
                "superseded_ids": list(receipt.superseded_ids),
                "evidence_refs": list(receipt.evidence_link_ids),
                "receipt_id": receipt.event_id,
                "audit_id": authorization.audit_id,
                "idempotent_replay": not admission.created,
                "canonical_entity_id": receipt.canonical_entity_id,
            },
            disclosure=unenrolled_disclosure(
                authorization.at, trust_basis=_ENTITY_AUTHORING_TRUST_BASIS
            ),
            reenrichment_cause_id=(receipt.event_id if admission.created else None),
        )

    # ---- the directed-relationship family (WP-RI-A-03) ---------------------
    #
    # One read and six writes over `entity_assignments` and
    # `entity_relationships`. Every one of them calls `_entity_plane()` first,
    # for the reason that method's docstring gives: `available_capabilities`
    # withholds these names from `capabilities.get` and from the MCP tool list,
    # and the HTTP transport consults neither -- it routes by path segment
    # straight into `_HANDLERS`.
    #
    # No directed-write rule is restated in this file. Which duplicates are
    # refused, which version guard applies, what a replay returns and what the
    # ledger records all stay in `EntityDirectedService`, the repository and the
    # schema, so a second copy here cannot disagree with them.
    #
    # `principal_id=authorization.principal.principal_id` is the only thing these
    # handlers say about identity, and the commands have no `principal_id` field
    # at all, so there is nothing a caller could have supplied for it to be
    # confused with.

    def _entities_assignments_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListEntityAssignments,
    ) -> _Result:
        """`entities.assignments.list`: one bounded page of an entity's assignments.

        The entity is read first so an unknown identifier is `not_found` rather
        than an empty page -- "this person holds no assignments" and "there is no
        such person" are different answers, and `_entities_relationships` draws
        the same distinction for the same reason.

        One row past the page is fetched and dropped, so a corpus of exactly
        `page_size` rows is not reported as truncated and the last page of a
        larger one is not reported as complete.
        """
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        with _translated(), _entity_translated():
            entity = unit_of_work.entities.get(principal_id, command.entity_id)
            if entity is None:
                raise NotFoundError(SafeDetail.ENTITY_ID)
            found = unit_of_work.entities.assignments_page(
                principal_id,
                command.entity_id,
                active_only=command.active_only,
                limit=page_size + 1,
                after_assignment_id=command.after,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={
                "assignments": [
                    _assignment_view(assignment, authorization.at) for assignment in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_ENTITY_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].assignment_id if truncated and page else None,
                ),
            ),
        )

    def _entities_assignments_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateEntityAssignment,
    ) -> _Result:
        """`entities.assignments.create`: one new typed assignment."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated():
            receipt = self._directed.create_assignment(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        if not receipt.replayed:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.ROLE_OR_ORGANIZATION_CHANGE,
                receipt.mutation_event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.ASSIGNMENT,
                        receipt.record_id,
                        str(receipt.version),
                    ),
                ),
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_assignments_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseEntityAssignment,
    ) -> _Result:
        """`entities.assignments.revise`: correct what an assignment describes."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated():
            receipt = self._directed.revise_assignment(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        if not receipt.replayed:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.ROLE_OR_ORGANIZATION_CHANGE,
                receipt.mutation_event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.ASSIGNMENT, receipt.record_id, str(receipt.version)
                    ),
                ),
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_assignments_end(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: EndEntityAssignment,
    ) -> _Result:
        """`entities.assignments.end`: withdraw one assignment, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated():
            receipt = self._directed.end_assignment(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        if not receipt.replayed:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.ROLE_OR_ORGANIZATION_CHANGE,
                receipt.mutation_event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.ASSIGNMENT, receipt.record_id, str(receipt.version)
                    ),
                ),
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_relationships_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateEntityRelationship,
    ) -> _Result:
        """`entities.relationships.create`: assert one directed edge, and only one."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated():
            receipt = self._directed.create_relationship(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        if not receipt.replayed:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.PROJECT_MAPPING_CHANGE,
                receipt.mutation_event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.RELATIONSHIP,
                        receipt.record_id,
                        str(receipt.version),
                    ),
                ),
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_relationships_revise(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviseEntityRelationship,
    ) -> _Result:
        """`entities.relationships.revise`: correct when an edge applies."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated():
            receipt = self._directed.revise_relationship(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        if not receipt.replayed:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.PROJECT_MAPPING_CHANGE,
                receipt.mutation_event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.RELATIONSHIP,
                        receipt.record_id,
                        str(receipt.version),
                    ),
                ),
            )
        return self._directed_receipt(authorization, receipt)

    def _entities_relationships_end(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: EndEntityRelationship,
    ) -> _Result:
        """`entities.relationships.end`: withdraw one directed edge, keeping the row."""
        repository = self._entity_repository(unit_of_work)
        with _translated(), _directed_translated():
            receipt = self._directed.end_relationship(
                repository,
                command,
                principal_id=authorization.principal.principal_id,
                audit_id=authorization.audit_id,
                at=authorization.at,
            )
        if not receipt.replayed:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.PROJECT_MAPPING_CHANGE,
                receipt.mutation_event_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.RELATIONSHIP,
                        receipt.record_id,
                        str(receipt.version),
                    ),
                ),
            )
        return self._directed_receipt(authorization, receipt)

    def _directed_receipt(self, authorization: Authorization, receipt: DirectedReceipt) -> _Result:
        """The one shape every directed write and every record-family write answers with.

        Both groups return through here: the directed writes --
        `entities.create` and the assignment and relationship `revise`/`end`
        handlers -- and the record-family handlers above them. The shape is
        shared deliberately: both planes answer with the mutation-ledger row
        they wrote, and a second payload shape for the same fact would be a
        second thing to keep true. No count of callers is stated. This line
        once said "all six", which was true of the directed group alone and
        wrong of the method, because the record-family handlers had joined it
        without the sentence moving -- the same drift the entity-plane prose
        guard exists for, one level down from the write set it derives.

        Every field the completion contract asks a mutation to return: the
        record it touched, the version it now stands at, the lifecycle state it
        is in, the receipt, the audit identifier, and whether this call did the
        work or found it already done.

        `superseded_id` is present and null on every answer rather than absent.
        This package's `end` moves a record to `ended` and names no successor --
        `superseded` is the correction path and nothing here writes it -- so the
        honest answer is a stated null, and a caller reading the field gets one
        rather than a key error and a retry.

        `replayed` is not a warning and is not a limitation. A retry that finds
        its work already done succeeded; saying so in the payload is what lets a
        caller tell "I did this" from "this was already done", and both are
        successes.
        """
        return _Result(
            payload={
                "record_id": receipt.record_id,
                "record_family": receipt.record_family.value,
                "prior_version": receipt.prior_version,
                "version": receipt.version,
                "state": receipt.state,
                "receipt_id": receipt.mutation_event_id,
                "audit_id": receipt.audit_id,
                "idempotency_key": receipt.idempotency_key,
                "superseded_id": receipt.superseded_id,
                "evidence_refs": list(receipt.evidence_refs),
                "replayed": receipt.replayed,
                "issued_at": format_rfc3339(receipt.issued_at),
            },
            disclosure=unenrolled_disclosure(
                authorization.at, trust_basis=_ENTITY_AUTHORING_TRUST_BASIS
            ),
            reenrichment_cause_id=(receipt.mutation_event_id if not receipt.replayed else None),
        )

    def _tasks_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadTask
    ) -> _Result:
        """`tasks.read`: one task, exactly as this Principal's own copy of it stands.

        A task belonging to another Principal is answered exactly as one that
        does not exist, for the reason `_documents_read` states for its own
        collapse: `get`'s own docstring on `TaskManagementRepository` is
        explicit that `principal_id` is part of the lookup key, so there is no
        branch here that could distinguish the two even by accident.
        """
        with _translated():
            task = unit_of_work.tasks.get(authorization.principal.principal_id, command.task_id)
        if task is None:
            raise NotFoundError(SafeDetail.TASK_ID)
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                authorization.principal.principal_id,
                (task.origin_evidence_ref, task.closure_evidence_ref),
            )
        task_payload = _task_view(
            task,
            origin_evidence_capture_state=_ref_state(states, task.origin_evidence_ref),
            closure_evidence_capture_state=_ref_state(states, task.closure_evidence_ref),
        ).to_canonical_dict()
        if task.closure_evidence_ref is not None:
            with _translated():
                closure = unit_of_work.tasks.latest_applied_terminal_history(
                    authorization.principal.principal_id, command.task_id
                )
            task_payload["closure_history_id"] = None if closure is None else closure.history_id
        return _Result(
            payload={"task": task_payload},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _tasks_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListTasks
    ) -> _Result:
        """`tasks.list`: one bounded page of this Principal's own tasks, newest first.

        Bounded by the same published page size every other listing here uses
        (`D-24`). One row past the page is read so that truncation is a fact
        rather than a guess, exactly as `_documents_list` does it.

        `work_view=TODAY` uses the single Work civil-day predicate in
        `tasks.list_tasks` (`_extend_work_view_conditions`). Home consumes that
        same selector; there is no second Today SQL path.
        """
        page_size = self._page_size(command.page_size)
        work_start: datetime | None = None
        work_end: datetime | None = None
        if command.work_view is not None and command.work_date is not None:
            work_start, work_end = _work_window(
                command.work_date,
                command.timezone or "UTC",
                recent=command.work_view is TaskWorkView.RECENTLY_UPDATED,
            )
        with _work_cursor_translated(), _translated():
            found = unit_of_work.tasks.list_tasks(
                authorization.principal.principal_id,
                lifecycle_state=command.lifecycle_state,
                priority=command.priority,
                archive_mode=command.archive_mode,
                after=command.after,
                work_view=command.work_view,
                work_start=work_start,
                work_end=work_end,
                work_now=authorization.at,
                project_id=command.project_id,
                limit=page_size + 1,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                authorization.principal.principal_id,
                (
                    reference
                    for task in page
                    for reference in (task.origin_evidence_ref, task.closure_evidence_ref)
                ),
            )
        entries = [
            _task_list_entry(
                task,
                origin_evidence_capture_state=_ref_state(states, task.origin_evidence_ref),
                closure_evidence_capture_state=_ref_state(states, task.closure_evidence_ref),
            ).to_canonical_dict()
            for task in page
        ]
        return _Result(
            payload={"tasks": entries},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_TASK_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].task_id if truncated and page else None,
                ),
            ),
        )

    def _tasks_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchTasks
    ) -> _Result:
        """`tasks.search`: one bounded page of this Principal's own tasks whose title matches.

        `SearchTasks.__post_init__` has already refused a blank query, so
        nothing here re-validates it. The match itself is `ILIKE`, executed by
        `TaskManagementRepository.search`'s own PostgreSQL implementation — a
        proportionate lexical match for a short, caller-authored title, and
        never a vector or embedding search, which stays behind an abstraction
        and a benchmark gate under `AGENTS.md` section 4 rather than becoming
        an MCV prerequisite.
        """
        page_size = self._page_size(command.page_size)
        work_start: datetime | None = None
        work_end: datetime | None = None
        if command.work_view is not None and command.work_date is not None:
            work_start, work_end = _work_window(
                command.work_date,
                command.timezone or "UTC",
                recent=command.work_view is TaskWorkView.RECENTLY_UPDATED,
            )
        with _work_cursor_translated(), _translated():
            found = unit_of_work.tasks.search(
                authorization.principal.principal_id,
                command.query,
                page_size + 1,
                after=command.after,
                archive_mode=command.archive_mode,
                work_view=command.work_view,
                work_start=work_start,
                work_end=work_end,
                work_now=authorization.at,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                authorization.principal.principal_id,
                (
                    reference
                    for task in page
                    for reference in (task.origin_evidence_ref, task.closure_evidence_ref)
                ),
            )
        entries = [
            _task_list_entry(
                task,
                origin_evidence_capture_state=_ref_state(states, task.origin_evidence_ref),
                closure_evidence_capture_state=_ref_state(states, task.closure_evidence_ref),
            ).to_canonical_dict()
            for task in page
        ]
        return _Result(
            payload={"tasks": entries},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_TASK_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].task_id if truncated and page else None,
                ),
            ),
        )

    def _tasks_history(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetTaskHistory
    ) -> _Result:
        """`tasks.history`: one bounded page of one task's append-only mutation record.

        `not_found` when the named task is absent from this Principal's own
        partition, exactly as `_tasks_read` reports it — checked first and
        explicitly, rather than left to an empty history page, because an
        empty page is also the correct answer for a task that exists but has
        no recorded mutations yet (WP-TM-02's own `CREATE` action always
        writes one row, so this is not reachable for a task created through
        that service, but this method's contract does not depend on that).
        """
        principal_id = authorization.principal.principal_id
        with _translated():
            task = unit_of_work.tasks.get(principal_id, command.task_id)
        if task is None:
            raise NotFoundError(SafeDetail.TASK_ID)
        page_size = self._page_size(command.page_size)
        with _work_cursor_translated(), _translated():
            if command.after is None:
                found = unit_of_work.tasks.list_history(
                    principal_id, command.task_id, page_size + 1
                )
            else:
                found = unit_of_work.tasks.list_history(
                    principal_id, command.task_id, page_size + 1, after=command.after
                )
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={"history": [_task_history_view(entry).to_canonical_dict() for entry in page]},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_TASK_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].history_id if truncated and page else None,
                ),
            ),
        )

    def _tasks_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateTask
    ) -> _Result:
        """`tasks.create`: create a new task.

        Delegates to `TaskManagementService.create_task`, which handles
        idempotency, optimistic concurrency, and history recording. Returns
        the created task and the history entry that recorded the creation.
        """
        principal_id = authorization.principal.principal_id
        receipt = self._create_task_receipt(
            unit_of_work,
            authorization,
            command,
            source_capability=command.capability.value,
            idempotency_key=command.idempotency_key,
        )
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (receipt.task.origin_evidence_ref, receipt.task.closure_evidence_ref),
            )
        return _Result(
            payload={
                "task": _task_view(
                    receipt.task,
                    origin_evidence_capture_state=_ref_state(
                        states, receipt.task.origin_evidence_ref
                    ),
                    closure_evidence_capture_state=_ref_state(
                        states, receipt.task.closure_evidence_ref
                    ),
                ).to_canonical_dict(),
                "history": _task_history_view(receipt.history).to_canonical_dict(),
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _create_task_receipt(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateTask,
        *,
        source_capability: str,
        idempotency_key: str | None,
    ) -> TaskMutationReceipt:
        """The `tasks.create` body: validation, the native create and its receipt.

        Shared, unchanged, by `tasks.create` and `issues.work.create_task`
        (record lineage S2 section 6.4), which passes its own name as
        `source_capability` and no `idempotency_key` (the lineage request row
        is the composite's only idempotency record).
        """
        if self._tasks is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        _validate_task_commitment_state(
            unit_of_work, principal_id, command.commitment_id, command.role
        )
        from my_pa.application.tasks import TaskIdempotencyConflictError
        from my_pa.domain.task.history import TaskMutationActor

        try:
            with _translated():
                # Command __post_init__ resolves omitted origin_kind + evidence_ref
                # to EVIDENCE; both omitted is refused. Direct requires explicit kind.
                origin_kind = command.origin_kind
                if origin_kind is None:
                    raise InvalidRequestError(SafeDetail.ORIGIN_KIND)
                evidence_gate = (
                    None
                    if origin_kind is TaskOriginKind.DIRECT_PRINCIPAL
                    or command.origin_evidence_ref is None
                    else lambda: self._require_work_evidence(
                        unit_of_work, principal_id, command.origin_evidence_ref or ""
                    )
                )

                def validate_first_write() -> None:
                    if command.project_id is not None and (
                        unit_of_work.projects.get_project(principal_id, command.project_id) is None
                    ):
                        raise NotFoundError(SafeDetail.PROJECT_ID)
                    self._refuse_an_issue_situation(
                        unit_of_work, principal_id, command.situation_id
                    )
                    if evidence_gate is not None:
                        evidence_gate()

                receipt = self._tasks.create_task(
                    principal_id=principal_id,
                    title=command.title,
                    origin_kind=origin_kind,
                    origin_evidence_ref=command.origin_evidence_ref,
                    actor=TaskMutationActor.PRINCIPAL,
                    description=command.description,
                    priority=command.priority,
                    due_at=command.due_at,
                    project_id=command.project_id,
                    situation_id=command.situation_id,
                    accepted_by_review_decision_id=command.accepted_by_review_decision_id,
                    idempotency_key=idempotency_key,
                    client_context=command.client_context,
                    commitment_id=command.commitment_id,
                    role=command.role,
                    active_uow=unit_of_work,
                    source_capability=source_capability,
                    correlation_id=authorization.correlation_id,
                    validate_first_write=validate_first_write,
                )
        except TaskIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        return receipt

    def _tasks_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateTask
    ) -> _Result:
        """`tasks.update`: modify one task's mutable fields.

        Builds one bounded patch and delegates once to
        `TaskManagementService.update_task`. Expected-version checking, digest-
        bound idempotency, Task replacement, and its single history receipt are
        atomic in the shared Work unit of work.
        """
        if self._tasks is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        from my_pa.application.tasks import (
            TaskIdempotencyConflictError,
            TaskNotFoundError,
            TaskVersionConflictError,
        )
        from my_pa.domain.task.history import TaskMutationActor

        values: dict[str, object] = {}
        for field_name in (
            "title",
            "description",
            "priority",
            "due_at",
            "scheduled_at",
            "deferred_until",
            "commitment_id",
            "role",
        ):
            value = getattr(command, field_name)
            if value is not None:
                values[field_name] = value
        if command.clear_project:
            values["project_id"] = None
        elif command.project_id is not None:
            values["project_id"] = command.project_id
        current = unit_of_work.tasks.get(principal_id, command.task_id)
        if current is None:
            raise NotFoundError(SafeDetail.TASK_ID)
        if command.project_id is not None and (
            unit_of_work.projects.get_project(principal_id, command.project_id) is None
        ):
            raise NotFoundError(SafeDetail.PROJECT_ID)
        commitment_id, role = _task_commitment_state(
            current, values=values, clear_fields=frozenset(command.clear_fields)
        )
        _validate_task_commitment_state(unit_of_work, principal_id, commitment_id, role)
        try:
            with _translated():
                receipt = self._tasks.update_task(
                    principal_id=principal_id,
                    task_id=command.task_id,
                    expected_version=command.expected_version,
                    actor=TaskMutationActor.PRINCIPAL,
                    values=values,
                    archived=command.archived,
                    clear_fields=frozenset(command.clear_fields),
                    idempotency_key=command.idempotency_key,
                    client_context=command.client_context,
                    active_uow=unit_of_work,
                    source_capability=command.capability.value,
                    correlation_id=authorization.correlation_id,
                )
        except TaskNotFoundError:
            raise NotFoundError(SafeDetail.TASK_ID) from None
        except TaskIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        except TaskVersionConflictError as conflict:
            receipt = conflict.receipt
            current = unit_of_work.tasks.get(principal_id, command.task_id)
            if (
                receipt.history.outcome.value != "rejected"
                or receipt.history.before_version != receipt.history.after_version
                or current != receipt.task
                or current.version != receipt.history.before_version
            ):
                raise InternalError() from None
            raise _CommitRejectedConflictError(ConflictError(SafeDetail.TASK_ID)) from None

        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (receipt.task.origin_evidence_ref, receipt.task.closure_evidence_ref),
            )
        return _Result(
            payload={
                "task": _task_view(
                    receipt.task,
                    origin_evidence_capture_state=_ref_state(
                        states, receipt.task.origin_evidence_ref
                    ),
                    closure_evidence_capture_state=_ref_state(
                        states, receipt.task.closure_evidence_ref
                    ),
                ).to_canonical_dict(),
                "history": _task_history_view(receipt.history).to_canonical_dict(),
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _tasks_transition(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: TransitionTask
    ) -> _Result:
        """`tasks.transition`: move a task to a new lifecycle state.

        Delegates to `TaskManagementService.transition_lifecycle`, which handles
        terminal-state rules, closure evidence requirements, and optimistic
        concurrency. Returns the transitioned task and the history entry that
        recorded the transition.
        """
        if self._tasks is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        from my_pa.application.tasks import (
            IllegalTaskTransitionError,
            TaskIdempotencyConflictError,
            TaskNotFoundError,
            TaskVersionConflictError,
        )
        from my_pa.domain.task.history import TaskMutationActor

        try:
            with _translated():
                receipt = self._tasks.transition_lifecycle(
                    principal_id=principal_id,
                    task_id=command.task_id,
                    to_state=command.to_state,
                    expected_version=command.expected_version,
                    actor=TaskMutationActor.PRINCIPAL,
                    closure_evidence_ref=command.closure_evidence_ref,
                    idempotency_key=command.idempotency_key,
                    client_context=command.client_context,
                    active_uow=unit_of_work,
                    source_capability=command.capability.value,
                    correlation_id=authorization.correlation_id,
                    validate_first_write=(
                        None
                        if command.closure_evidence_ref is None
                        else lambda: self._require_work_evidence(
                            unit_of_work, principal_id, command.closure_evidence_ref or ""
                        )
                    ),
                )
        except IllegalTaskTransitionError as e:
            raise InvalidRequestError(SafeDetail.LIFECYCLE_STATE) from e
        except TaskNotFoundError:
            raise NotFoundError(SafeDetail.TASK_ID) from None
        except TaskVersionConflictError as conflict:
            receipt = conflict.receipt
            current = unit_of_work.tasks.get(principal_id, command.task_id)
            if (
                receipt.history.outcome.value != "rejected"
                or receipt.history.before_version != receipt.history.after_version
                or current != receipt.task
                or current.version != receipt.history.before_version
            ):
                raise InternalError() from None
            raise _CommitRejectedConflictError(ConflictError(SafeDetail.TASK_ID)) from None
        except TaskIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None

        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (receipt.task.origin_evidence_ref, receipt.task.closure_evidence_ref),
            )
        return _Result(
            payload={
                "task": _task_view(
                    receipt.task,
                    origin_evidence_capture_state=_ref_state(
                        states, receipt.task.origin_evidence_ref
                    ),
                    closure_evidence_capture_state=_ref_state(
                        states, receipt.task.closure_evidence_ref
                    ),
                ).to_canonical_dict(),
                "history": _task_history_view(receipt.history).to_canonical_dict(),
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _tasks_comments_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListTaskComments
    ) -> _Result:
        """`tasks.comments.list`: one bounded page of comments on one Task."""
        if self._tasks is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        from my_pa.application.tasks import TaskNotFoundError

        try:
            with _work_cursor_translated(), _translated():
                found = self._tasks.list_task_comments(
                    principal_id=principal_id,
                    task_id=command.task_id,
                    page_size=page_size + 1,
                    after_cursor=command.after,
                    active_uow=unit_of_work,
                )
        except TaskNotFoundError:
            raise NotFoundError(SafeDetail.TASK_ID) from None
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={
                "comments": [
                    TaskCommentListEntry(
                        comment_id=c.comment_id,
                        task_id=c.task_id,
                        body=c.body,
                        author_kind=c.author_kind,
                        author_id=c.author_id,
                        created_at=c.created_at,
                    ).to_canonical_dict()
                    for c in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_TASK_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].comment_id if truncated and page else None,
                ),
            ),
        )

    def _tasks_comments_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateTaskComment
    ) -> _Result:
        """`tasks.comments.create`: append one comment without Task version/history."""
        if self._tasks is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        from my_pa.application.tasks import TaskIdempotencyConflictError, TaskNotFoundError
        from my_pa.domain.task.history import TaskMutationActor

        try:
            with _translated():
                receipt = self._tasks.create_task_comment(
                    principal_id=principal_id,
                    task_id=command.task_id,
                    body=command.body,
                    actor=TaskMutationActor.PRINCIPAL,
                    idempotency_key=command.idempotency_key,
                    active_uow=unit_of_work,
                    source_capability=authorization.capability.value,
                    correlation_id=authorization.correlation_id,
                )
        except TaskNotFoundError:
            raise NotFoundError(SafeDetail.TASK_ID) from None
        except TaskIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        comment = receipt.comment
        return _Result(
            payload={
                "comment": TaskCommentView(
                    comment_id=comment.comment_id,
                    task_id=comment.task_id,
                    body=comment.body,
                    author_kind=comment.author_kind,
                    author_id=comment.author_id,
                    created_at=comment.created_at,
                ).to_canonical_dict(),
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _tasks_bulk_preview(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: BulkPreviewTasks
    ) -> _Result:
        """Validate and persist a content-free, fifteen-minute preview receipt."""
        principal_id = authorization.principal.principal_id
        mutations, digest = _normalise_bulk_mutations(command.mutations)
        prior = unit_of_work.tasks.find_bulk_by_preview_key(principal_id, command.idempotency_key)
        if prior is not None:
            if prior.request_digest != digest:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY)
            return _Result(
                payload={
                    "bulk_operation_id": prior.bulk_operation_id,
                    "expires_at": prior.expires_at.isoformat(),
                    "affected": prior.preview_affected,
                    "no_op": prior.preview_no_op,
                    "rejected": 0,
                    "replayed": True,
                },
                disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
            )

        candidates: list[TaskManagementTask] = []
        for mutation in mutations:
            task = unit_of_work.tasks.get(principal_id, str(mutation["task_id"]))
            if task is None:
                raise NotFoundError(SafeDetail.TASK_ID)
            if task.version != cast(int, mutation["expected_version"]):
                raise ConflictError(SafeDetail.TASK_ID)
            values = cast(dict[str, object], mutation.get("values", {}))
            clear_fields = frozenset(cast(list[str], mutation.get("clear_fields", [])))
            commitment_id, role = _task_commitment_state(
                task, values=values, clear_fields=clear_fields
            )
            _validate_task_commitment_state(unit_of_work, principal_id, commitment_id, role)
            closure = mutation.get("closure_evidence_ref")
            if closure is not None:
                self._require_work_evidence(unit_of_work, principal_id, str(closure))
            candidates.append(_bulk_candidate(task, mutation, now=authorization.at))

        affected = sum(
            candidate.version > cast(int, mutation["expected_version"])
            for mutation, candidate in zip(mutations, candidates, strict=True)
        )
        operation = TaskBulkOperation(
            bulk_operation_id=issue_identifier(IdKind.BULK_OPERATION),
            principal_id=principal_id,
            preview_idempotency_key=command.idempotency_key,
            request_digest=digest,
            previewed_at=authorization.at,
            expires_at=authorization.at + timedelta(minutes=15),
            preview_affected=affected,
            preview_no_op=len(mutations) - affected,
        )
        try:
            unit_of_work.tasks.insert_bulk(operation)
        except BulkIdempotencyConflictError:
            # The outer UnitOfWork sees this exception and rolls back the
            # failed PostgreSQL transaction.  No query is attempted on the
            # aborted connection, and preview has made no Task writes.
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        return _Result(
            payload={
                "bulk_operation_id": operation.bulk_operation_id,
                "expires_at": operation.expires_at.isoformat(),
                "affected": affected,
                "no_op": len(mutations) - affected,
                "rejected": 0,
                "replayed": False,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _tasks_bulk_confirm(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: BulkConfirmTasks
    ) -> _Result:
        """Apply an exact preview resubmission under the outer Work transaction."""
        principal_id = authorization.principal.principal_id
        mutations, digest = _normalise_bulk_mutations(command.mutations)
        prior_confirmation = unit_of_work.tasks.find_bulk_by_confirm_key(
            principal_id, command.idempotency_key
        )
        if prior_confirmation is not None:
            if (
                prior_confirmation.bulk_operation_id != command.bulk_operation_id
                or prior_confirmation.request_digest != digest
                or prior_confirmation.confirmed_at is None
            ):
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY)
            return _Result(
                payload={
                    "bulk_operation_id": prior_confirmation.bulk_operation_id,
                    "affected": prior_confirmation.affected,
                    "no_op": prior_confirmation.no_op,
                    "rejected": prior_confirmation.rejected,
                    "history_ids": list(prior_confirmation.history_ids),
                    "replayed": True,
                },
                disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
            )
        operation = unit_of_work.tasks.get_bulk_for_update(principal_id, command.bulk_operation_id)
        if operation is None:
            raise NotFoundError(SafeDetail.BULK_OPERATION_ID)
        if operation.request_digest != digest:
            raise ConflictError(SafeDetail.MUTATIONS)
        if operation.confirmed_at is not None:
            if operation.confirm_idempotency_key != command.idempotency_key:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY)
            return _Result(
                payload={
                    "bulk_operation_id": operation.bulk_operation_id,
                    "affected": operation.affected,
                    "no_op": operation.no_op,
                    "rejected": operation.rejected,
                    "history_ids": list(operation.history_ids),
                    "replayed": True,
                },
                disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
            )
        if authorization.at >= operation.expires_at:
            raise ConflictError(SafeDetail.BULK_OPERATION_ID)

        by_id = {str(mutation["task_id"]): mutation for mutation in mutations}
        locked: dict[str, TaskManagementTask] = {}
        for task_id in sorted(by_id):
            task = unit_of_work.tasks.get_for_update(principal_id, task_id)
            if task is None:
                raise NotFoundError(SafeDetail.TASK_ID)
            mutation = by_id[task_id]
            if task.version != cast(int, mutation["expected_version"]):
                raise ConflictError(SafeDetail.TASK_ID)
            values = cast(dict[str, object], mutation.get("values", {}))
            clear_fields = frozenset(cast(list[str], mutation.get("clear_fields", [])))
            commitment_id, role = _task_commitment_state(
                task, values=values, clear_fields=clear_fields
            )
            _validate_task_commitment_state(unit_of_work, principal_id, commitment_id, role)
            closure = mutation.get("closure_evidence_ref")
            if closure is not None:
                self._require_work_evidence(unit_of_work, principal_id, str(closure))
            locked[task_id] = task

        history_ids: list[str] = []
        affected = 0
        no_op = 0
        for mutation in mutations:
            current = locked[str(mutation["task_id"])]
            candidate = _bulk_candidate(current, mutation, now=authorization.at)
            applied = candidate.version > current.version
            if applied:
                unit_of_work.tasks.update_task(candidate)
                affected += 1
            else:
                no_op += 1
            history = TaskManagementHistoryEntry(
                history_id=issue_identifier(IdKind.TASK_HISTORY),
                principal_id=principal_id,
                task_id=current.task_id,
                action=(
                    TaskMutationAction.UPDATE
                    if mutation["kind"] == "update"
                    else TaskMutationAction.TRANSITION_LIFECYCLE
                ),
                actor=TaskMutationActor.PRINCIPAL,
                outcome=(TaskMutationOutcome.APPLIED if applied else TaskMutationOutcome.NO_OP),
                before_version=current.version,
                after_version=candidate.version,
                occurred_at=authorization.at,
                recorded_at=self._clock(),
                request_digest=digest,
                bulk_operation_id=operation.bulk_operation_id,
            )
            unit_of_work.tasks.insert_history(history)
            history_ids.append(history.history_id)
            if applied:
                # WP-RE-02 (RE-AC-024): one event per APPLIED member, in
                # `mutations` order; a no-op member stages nothing.
                unit_of_work.record_events.stage(
                    task_record_event(
                        principal_id=principal_id,
                        action=history.action,
                        before=current,
                        after=candidate,
                        actor=history.actor,
                        history_id=history.history_id,
                        occurred_at=authorization.at,
                        source_capability=command.capability.value,
                        correlation_id=authorization.correlation_id,
                    )
                )

        confirmed = replace(
            operation,
            confirmed_at=authorization.at,
            confirm_idempotency_key=command.idempotency_key,
            affected=affected,
            no_op=no_op,
            rejected=0,
            history_ids=tuple(history_ids),
        )
        try:
            unit_of_work.tasks.confirm_bulk(confirmed)
        except BulkIdempotencyConflictError:
            # Task/history changes above share this transaction.  The typed
            # conflict must escape the handler so the outer UnitOfWork rolls
            # all of them back with the losing unique-key claim.
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        return _Result(
            payload={
                "bulk_operation_id": confirmed.bulk_operation_id,
                "affected": affected,
                "no_op": no_op,
                "rejected": 0,
                "history_ids": history_ids,
                "replayed": False,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _commitments_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadCommitment
    ) -> _Result:
        principal_id = authorization.principal.principal_id
        with _translated():
            commitment = unit_of_work.commitments.get(principal_id, command.commitment_id)
        if commitment is None:
            raise NotFoundError(SafeDetail.COMMITMENT_ID)
        with _translated():
            follow_up = unit_of_work.tasks.get_follow_up_for_commitment(
                principal_id, command.commitment_id
            )
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    commitment.origin_evidence_ref,
                    commitment.closure_evidence_ref,
                    None if follow_up is None else follow_up.origin_evidence_ref,
                    None if follow_up is None else follow_up.closure_evidence_ref,
                ),
            )
            public = _commitment_public_view(unit_of_work, principal_id, commitment, states=states)
            counterparty_options, counterparty_options_truncated = _counterparty_options(
                unit_of_work, principal_id
            )
        return _Result(
            payload={
                "commitment": public,
                "follow_up_task": (
                    None
                    if follow_up is None
                    else _task_list_entry(
                        follow_up,
                        origin_evidence_capture_state=_ref_state(
                            states, follow_up.origin_evidence_ref
                        ),
                        closure_evidence_capture_state=_ref_state(
                            states, follow_up.closure_evidence_ref
                        ),
                    ).to_canonical_dict()
                ),
                "counterparty_options": counterparty_options,
                "counterparty_options_truncated": counterparty_options_truncated,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_COMMITMENT_TRUST_BASIS),
        )

    def _commitments_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListCommitments
    ) -> _Result:
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        work_start: datetime | None = None
        work_end: datetime | None = None
        if command.work_view is not None and command.work_date is not None:
            work_start, work_end = _work_window(
                command.work_date,
                command.timezone or "UTC",
                recent=command.work_view is CommitmentWorkView.RECENTLY_UPDATED,
            )
        with _work_cursor_translated(), _translated():
            if command.after is None:
                found = unit_of_work.commitments.list_commitments(
                    principal_id,
                    direction=command.direction,
                    state=command.state,
                    work_view=command.work_view,
                    work_start=work_start,
                    work_end=work_end,
                    limit=page_size + 1,
                )
            else:
                found = unit_of_work.commitments.list_commitments(
                    principal_id,
                    direction=command.direction,
                    state=command.state,
                    work_view=command.work_view,
                    work_start=work_start,
                    work_end=work_end,
                    after=command.after,
                    limit=page_size + 1,
                )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    reference
                    for item in page
                    for reference in (item.origin_evidence_ref, item.closure_evidence_ref)
                ),
            )
            entries = [
                _commitment_public_list_entry(unit_of_work, principal_id, c, states=states)
                for c in page
            ]
            counterparty_options, counterparty_options_truncated = _counterparty_options(
                unit_of_work, principal_id
            )
        return _Result(
            payload={
                "commitments": entries,
                "counterparty_options": counterparty_options,
                "counterparty_options_truncated": counterparty_options_truncated,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMITMENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].commitment_id if truncated and page else None,
                ),
            ),
        )

    def _commitments_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchCommitments
    ) -> _Result:
        page_size = self._page_size(command.page_size)
        principal_id = authorization.principal.principal_id
        work_start: datetime | None = None
        work_end: datetime | None = None
        if command.work_view is not None and command.work_date is not None:
            work_start, work_end = _work_window(
                command.work_date,
                command.timezone or "UTC",
                recent=command.work_view is CommitmentWorkView.RECENTLY_UPDATED,
            )
        with _work_cursor_translated(), _translated():
            found = unit_of_work.commitments.search(
                principal_id,
                command.query,
                page_size + 1,
                after=command.after,
                direction=command.direction,
                state=command.state,
                work_view=command.work_view,
                work_start=work_start,
                work_end=work_end,
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    reference
                    for item in page
                    for reference in (item.origin_evidence_ref, item.closure_evidence_ref)
                ),
            )
            entries = [
                _commitment_public_list_entry(unit_of_work, principal_id, item, states=states)
                for item in page
            ]
            counterparty_options, counterparty_options_truncated = _counterparty_options(
                unit_of_work, principal_id
            )
        return _Result(
            payload={
                "commitments": entries,
                "counterparty_options": counterparty_options,
                "counterparty_options_truncated": counterparty_options_truncated,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMITMENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].commitment_id if truncated and page else None,
                ),
            ),
        )

    def _commitments_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetCommitmentHistory,
    ) -> _Result:
        principal_id = authorization.principal.principal_id
        with _translated():
            commitment = unit_of_work.commitments.get(principal_id, command.commitment_id)
        if commitment is None:
            raise NotFoundError(SafeDetail.COMMITMENT_ID)
        page_size = self._page_size(command.page_size)
        with _work_cursor_translated(), _translated():
            found = unit_of_work.commitments.list_history(
                principal_id, command.commitment_id, page_size + 1, after=command.after
            )
        truncated = len(found) > page_size
        page = found[:page_size]
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (commitment.origin_evidence_ref, commitment.closure_evidence_ref),
            )
        origin_state = _ref_state(states, commitment.origin_evidence_ref)
        closure_state = _ref_state(states, commitment.closure_evidence_ref)
        return _Result(
            payload={
                "history": [
                    _commitment_history_view(
                        item,
                        origin_evidence_capture_state=origin_state,
                        closure_evidence_capture_state=closure_state,
                    ).to_canonical_dict()
                    for item in page
                ]
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMITMENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].history_id if truncated and page else None,
                ),
            ),
        )

    def _commitments_waiting_on(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: WaitingOn
    ) -> _Result:
        from my_pa.domain.situation.continuity import (
            CommitmentDirection,
            CommitmentState,
            ContinuityEvidenceState,
        )

        principal_id = authorization.principal.principal_id
        page_size = self._page_size(command.page_size)
        with _work_cursor_translated(), _translated():
            commitments = unit_of_work.commitments.list_commitments(
                principal_id,
                direction=CommitmentDirection.OWED_TO_PRINCIPAL,
                state=CommitmentState.OPEN,
                evidence_state=ContinuityEvidenceState.ACCEPTED,
                after=command.after,
                limit=page_size + 1,
            )
        truncated = len(commitments) > page_size
        page = commitments[:page_size]
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    reference
                    for item in page
                    for reference in (item.origin_evidence_ref, item.closure_evidence_ref)
                ),
            )
        entries: list[dict[str, object]] = []
        for c in page:
            follow_up_task_id: str | None = None
            follow_up_task_title: str | None = None
            follow_up_task_state: str | None = None
            with _translated():
                follow_up = unit_of_work.tasks.get_follow_up_for_commitment(
                    principal_id, c.commitment_id
                )
            if follow_up is not None:
                follow_up_task_id = follow_up.task_id
                follow_up_task_title = follow_up.title
                follow_up_task_state = follow_up.lifecycle_state.value
            entry = WaitingOnEntry(
                commitment_id=c.commitment_id,
                title=c.summary,
                counterparty_entity_id=c.counterparty_entity_id,
                due_date=c.due_at.isoformat() if c.due_at is not None else None,
                state=c.state.value,
                follow_up_task_id=follow_up_task_id,
                follow_up_task_title=follow_up_task_title,
                follow_up_task_state=follow_up_task_state,
                origin_evidence_capture_state=_ref_state(states, c.origin_evidence_ref),
                closure_evidence_capture_state=_ref_state(states, c.closure_evidence_ref),
            ).to_canonical_dict()
            with _translated():
                entry["counterparty"] = _counterparty_projection(
                    unit_of_work, principal_id, c.counterparty_entity_id
                )
            entries.append(entry)
        return _Result(
            payload={"waiting_on": entries},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMITMENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=(commitments[page_size - 1].commitment_id if truncated else None),
                ),
            ),
        )

    def _commitments_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateCommitment
    ) -> _Result:
        principal_id = authorization.principal.principal_id
        receipt = self._create_commitment_receipt(
            unit_of_work,
            authorization,
            command,
            source_capability=command.capability.value,
            idempotency_key=command.idempotency_key,
        )
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (receipt.commitment.origin_evidence_ref, receipt.commitment.closure_evidence_ref),
            )
            public = _commitment_public_view(
                unit_of_work, principal_id, receipt.commitment, states=states
            )
        return _Result(
            payload={
                "commitment": public,
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_COMMITMENT_TRUST_BASIS),
        )

    def _create_commitment_receipt(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateCommitment,
        *,
        source_capability: str,
        idempotency_key: str | None,
    ) -> CommitmentMutationReceipt:
        """The `commitments.create` body: the native create, its eligibility and its receipt.

        Shared, unchanged, by `commitments.create` and
        `issues.work.create_commitment` (record lineage S2 section 6.4), which
        passes its own name as `source_capability` and no `idempotency_key`.
        """
        if self._commitments is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        from my_pa.application.commitments import CommitmentIdempotencyConflictError
        from my_pa.domain.task.history import TaskMutationActor

        try:
            with _translated():
                receipt = self._commitments.create_commitment(
                    principal_id=principal_id,
                    counterparty_entity_id=command.counterparty_entity_id,
                    direction=command.direction,
                    summary=command.summary,
                    origin_evidence_ref=command.origin_evidence_ref,
                    actor=TaskMutationActor.PRINCIPAL,
                    due_at=command.due_at,
                    project_id=command.project_id,
                    situation_id=command.situation_id,
                    accepted_by_review_decision_id=command.accepted_by_review_decision_id,
                    idempotency_key=idempotency_key,
                    client_context=command.client_context,
                    active_uow=unit_of_work,
                    source_capability=source_capability,
                    correlation_id=authorization.correlation_id,
                    validate_first_write=lambda: self._require_commitment_create_eligibility(
                        unit_of_work,
                        principal_id,
                        evidence_ref=command.origin_evidence_ref,
                        counterparty_entity_id=command.counterparty_entity_id,
                        situation_id=command.situation_id,
                    ),
                )
        except CommitmentIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        return receipt

    def _commitments_close(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CloseCommitment
    ) -> _Result:
        if self._commitments is None:
            raise InternalError()
        principal_id = authorization.principal.principal_id
        from my_pa.application.commitments import (
            CommitmentIdempotencyConflictError,
            CommitmentNotFoundError,
            CommitmentVersionConflictError,
        )
        from my_pa.domain.task.history import TaskMutationActor

        try:
            with _translated():
                receipt = self._commitments.close_commitment(
                    principal_id=principal_id,
                    commitment_id=command.commitment_id,
                    expected_version=command.expected_version,
                    closure_evidence_ref=command.closure_evidence_ref,
                    actor=TaskMutationActor.PRINCIPAL,
                    idempotency_key=command.idempotency_key,
                    client_context=command.client_context,
                    active_uow=unit_of_work,
                    source_capability=command.capability.value,
                    correlation_id=authorization.correlation_id,
                    validate_first_write=lambda: self._require_work_evidence(
                        unit_of_work, principal_id, command.closure_evidence_ref
                    ),
                )
        except CommitmentNotFoundError:
            raise NotFoundError(SafeDetail.COMMITMENT_ID) from None
        except CommitmentVersionConflictError as conflict:
            receipt = conflict.receipt
            current = unit_of_work.commitments.get(principal_id, command.commitment_id)
            if (
                receipt.history.outcome.value != "rejected"
                or receipt.history.before_version != receipt.history.after_version
                or current != receipt.commitment
                or current.version != receipt.history.before_version
            ):
                raise InternalError() from None
            raise _CommitRejectedConflictError(ConflictError(SafeDetail.COMMITMENT_ID)) from None
        except CommitmentIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (receipt.commitment.origin_evidence_ref, receipt.commitment.closure_evidence_ref),
            )
            public = _commitment_public_view(
                unit_of_work, principal_id, receipt.commitment, states=states
            )
        return _Result(
            payload={
                "commitment": public,
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_COMMITMENT_TRUST_BASIS),
        )

    def _commitments_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateCommitment
    ) -> _Result:
        if self._commitments is None:
            raise InternalError()
        from my_pa.application.commitments import (
            CommitmentIdempotencyConflictError,
            CommitmentNotFoundError,
            CommitmentVersionConflictError,
        )
        from my_pa.domain.task.history import TaskMutationActor

        principal_id = authorization.principal.principal_id
        values: dict[str, object] = {}
        if command.summary is not None:
            values["summary"] = command.summary
        if command.due_at is not None:
            values["due_at"] = command.due_at
        if command.counterparty_entity_id is not None:
            values["counterparty_entity_id"] = command.counterparty_entity_id
        try:
            with _translated():
                receipt = self._commitments.update_commitment(
                    principal_id=principal_id,
                    commitment_id=command.commitment_id,
                    expected_version=command.expected_version,
                    actor=TaskMutationActor.PRINCIPAL,
                    values=values,
                    clear_due_at=command.clear_due_at,
                    idempotency_key=command.idempotency_key,
                    client_context=command.client_context,
                    active_uow=unit_of_work,
                    source_capability=command.capability.value,
                    correlation_id=authorization.correlation_id,
                    validate_against_current=(
                        None
                        if command.counterparty_entity_id is None
                        else lambda current: self._require_repointed_counterparty(
                            unit_of_work, principal_id, current, command.counterparty_entity_id
                        )
                    ),
                )
        except CommitmentNotFoundError:
            raise NotFoundError(SafeDetail.COMMITMENT_ID) from None
        except CommitmentVersionConflictError as conflict:
            receipt = conflict.receipt
            current = unit_of_work.commitments.get(principal_id, command.commitment_id)
            if (
                receipt.history.outcome.value != "rejected"
                or receipt.history.before_version != receipt.history.after_version
                or current != receipt.commitment
                or current.version != receipt.history.before_version
            ):
                raise InternalError() from None
            raise _CommitRejectedConflictError(ConflictError(SafeDetail.COMMITMENT_ID)) from None
        except CommitmentIdempotencyConflictError:
            raise ConflictError(SafeDetail.IDEMPOTENCY_KEY) from None
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (receipt.commitment.origin_evidence_ref, receipt.commitment.closure_evidence_ref),
            )
            public = _commitment_public_view(
                unit_of_work, principal_id, receipt.commitment, states=states
            )
        return _Result(
            payload={
                "commitment": public,
                "history": _commitment_history_view(receipt.history).to_canonical_dict(),
                "replayed": receipt.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_COMMITMENT_TRUST_BASIS),
        )

    # ---- the Constraint Management read plane (PC-CM-IMP-WP04) -------------
    #
    # Six handlers, each one call. The whole of what a handler here does is open
    # the Constraint transaction, hand its repository to the read service with
    # the *authenticated* Principal, and render what comes back. There is no date
    # arithmetic, no business-day call, no party comparison, no aggregation and
    # no filtering in this file: Overdue, Due Soon, In My Court, the recent
    # windows, the attention fields, the grouping, the cursor semantics and every
    # overview formula are decided in `application.constraints`, which is the
    # only place they are decided. A handler that recomputed one would be a
    # second answer able to disagree with the page it is summarising, and the
    # disagreement would be invisible.
    #
    # `authorization.principal.principal_id` and never a field of the command:
    # no Constraint command carries a principal, and `commands.py`'s own
    # docstring says why. The read service collapses absent, foreign and
    # unconfigured into the answers its docstrings state, so a Project or a
    # Constraint belonging to another Principal is indistinguishable here from
    # one that does not exist -- there is no branch in this file that could tell
    # them apart even by accident.

    def _constraint_work(self) -> ConstraintManagementUnitOfWork:
        """The Constraint transaction this request runs in, or a refusal.

        `UnsupportedError` rather than `internal_error`, on the managed-document
        plane's own terms: a process handed no factory does not serve these
        names, which is a fact about the build and not a fault in the request.
        `available_capabilities` withholds all six from such a process, so this
        is the floor beneath that rather than the only thing standing between a
        caller and an unwired plane.
        """
        factory = self._constraint_management_unit_of_work
        if factory is None:
            raise UnsupportedError()
        return factory()

    def _require_constraint_project(
        self, work: ConstraintManagementUnitOfWork, principal_id: str, project_id: str
    ) -> None:
        """Refuse an exact-Project read naming a Project this Principal does not own.

        PC-CM-RUN01-WP05. The canonical Project check, made *before* the read
        service is asked anything, so that Project authorization is
        `ProjectRepository.get_project` and never the presence of a Constraint
        settings row. The three questions stay three: this one is ownership,
        `ConstraintReadService._settings` is settings presence, and
        `constraints._project_today` is timezone validity.

        It is placed here rather than inside the read service because
        `ConstraintReadRepository` is a narrow read port with no Project read on
        it at all, and widening it would mean changing `contracts.ports` and the
        persistence adapter that satisfies it. This unit of work already carries
        the canonical `ProjectRepository` on the same connection, which is the
        seam the plan asked for without inventing a second one.

        The external answer does not change and must not: an unknown, deleted,
        foreign or merely unconfigured Project all still leave this handler as
        `UnavailableError(PROJECT_ID)` -- the first three from here, the fourth
        from `_settings` -- so nothing about which of the four it was is
        observable.
        """
        if work.projects.get_project(principal_id, project_id) is None:
            raise UnavailableError(SafeDetail.PROJECT_ID)

    def _constraints_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadConstraint
    ) -> _Result:
        """`constraints.read`: one Constraint in full, exactly as WP03 derives it."""
        del unit_of_work
        with _translated(), self._constraint_work() as work:
            view = self._constraint_reads.read_constraint(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                now=self._clock(),
            )
        return _Result(
            payload={"constraint": _constraint_payload(view)},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONSTRAINT_TRUST_BASIS),
        )

    def _constraints_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListConstraints
    ) -> _Result:
        """`constraints.list`: one bounded page of the Register.

        The page's truncation and its next cursor are read off the page the
        service returned. Neither is recomputed: the cursor binds to the
        Principal, the Project and the exact filter set it was issued under, and
        a second construction of either here would be a second definition of
        what "the same request" means.
        """
        del unit_of_work
        with _constraint_translated():
            query = self._constraint_query(command)
        with _translated(), _constraint_translated(), self._constraint_work() as work:
            self._require_constraint_project(
                work, authorization.principal.principal_id, command.project_id
            )
            page = self._constraint_reads.list_constraints(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                query=query,
                now=self._clock(),
            )
        return _Result(
            payload={"constraints": _constraint_payload(page.entries)},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONSTRAINT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=page.next_cursor,
                ),
            ),
        )

    def _constraints_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchConstraints
    ) -> _Result:
        """`constraints.search`: the same Register page, narrowed by one term.

        The same service method the Register uses, with the term set on the
        query, because a search *is* a Register request with a search predicate.
        A second path would be a second set of derived flags over the same rows.
        """
        del unit_of_work
        with _constraint_translated():
            query = self._constraint_query(command, search_text=command.query)
        with _translated(), _constraint_translated(), self._constraint_work() as work:
            self._require_constraint_project(
                work, authorization.principal.principal_id, command.project_id
            )
            page = self._constraint_reads.list_constraints(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                query=query,
                now=self._clock(),
            )
        return _Result(
            payload={"constraints": _constraint_payload(page.entries)},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONSTRAINT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=page.next_cursor,
                ),
            ),
        )

    def _constraints_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadConstraintHistory,
    ) -> _Result:
        """`constraints.history`: one bounded page of mutation receipts."""
        del unit_of_work
        with _translated(), _constraint_translated(), self._constraint_work() as work:
            page = (
                self._constraint_reads.read_history(
                    work.constraints,
                    principal_id=authorization.principal.principal_id,
                    constraint_id=command.constraint_id,
                    cursor=command.cursor,
                )
                if command.page_size is None
                else self._constraint_reads.read_history(
                    work.constraints,
                    principal_id=authorization.principal.principal_id,
                    constraint_id=command.constraint_id,
                    page_size=command.page_size,
                    cursor=command.cursor,
                )
            )
        return _Result(
            payload={"history": _constraint_payload(page.entries)},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONSTRAINT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.is_truncated,
                    reason="page_size_reached" if page.is_truncated else None,
                    next_cursor=page.next_cursor,
                ),
            ),
        )

    def _constraints_overview(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadConstraintOverview,
    ) -> _Result:
        """`constraints.overview`: the Project's position, counted once by WP03."""
        del unit_of_work
        with _translated(), self._constraint_work() as work:
            self._require_constraint_project(
                work, authorization.principal.principal_id, command.project_id
            )
            overview = self._constraint_reads.read_overview(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                now=self._clock(),
            )
        return _Result(
            payload={"overview": _constraint_payload(overview)},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONSTRAINT_TRUST_BASIS),
        )

    def _portfolio_projects(
        self, work: ConstraintManagementUnitOfWork, principal_id: str
    ) -> tuple[tuple[str, ...], bool]:
        """The Projects one portfolio read spans, and whether the cap cut them short.

        PC-CM-RUN01-WP06. **This is where a portfolio's Project set is decided,
        and it is decided by the canonical Principal-scoped `ProjectRepository`
        on this transaction's own connection** -- the same seam
        `_require_constraint_project` uses for an exact-Project read. Cross-Project
        isolation is therefore a property of the canonical Project repository
        rather than a second rule written here that could drift from it. No
        caller names a Project on these three commands, so there is nothing to
        compare and nothing to probe: the set is read, never supplied.

        One statement, and `MAX_PORTFOLIO_PROJECTS + 1` rows of it. The extra row
        is the same honest-bound device `_continuity_projects` uses: its presence
        is what says the Principal owns more Projects than one portfolio read
        will span, and the caller is told so rather than being handed a subset
        presented as the whole portfolio. There is deliberately no Project-set
        cursor -- the accepted plan asks for none -- so the capped-out Projects
        are unreachable from any page, which `_portfolio_truncation` below
        discloses as a standing truncation whose reason names the Project bound.

        The bound is the defining technical requirement of this package: a
        portfolio read must not degrade into per-Project work, and its statement
        count must be constant in the number of Projects. This method issues one
        statement regardless of how many Projects come back, and the read service
        below it issues a fixed number more.
        """
        found = work.projects.list_projects(principal_id, limit=MAX_PORTFOLIO_PROJECTS + 1)
        truncated = len(found) > MAX_PORTFOLIO_PROJECTS
        return (
            tuple(project.project_id for project in found[:MAX_PORTFOLIO_PROJECTS]),
            truncated,
        )

    @staticmethod
    def _portfolio_truncation(
        *,
        page_truncated: bool,
        next_cursor: str | None,
        projects_truncated: bool,
        omitted_projects: int,
    ) -> tuple[Truncation, tuple[Limitation, ...]]:
        """What a portfolio read discloses about the three ways it can be partial.

        **Every way a portfolio result becomes partial is disclosed here**, and
        that is the whole point of this method: a subset of the portfolio
        presented as the portfolio is a false answer. There are three ways, they
        are unrelated, and collapsing them would make some of them unsayable.

        * `page_size_reached` — more rows exist inside the Projects that were
          read, and the next cursor continues them.
        * `portfolio_project_limit_reached` — the Principal owns more Projects
          than `MAX_PORTFOLIO_PROJECTS`, so rows from the Projects beyond the
          cap are absent from every page of this result and no cursor reaches
          them.
        * `portfolio_projects_omitted` — Projects in scope could not contribute
          at all: no Constraint settings row, or a stored zone `zoneinfo` cannot
          load, so there is no defensible Overdue boundary to render or count
          them against (`ConstraintReadService._calendars`). They are omitted
          rather than failing the whole read, and `omitted_projects` in the
          payload says how many. It is a count and never an identity: these are
          the caller's own Projects, so the figure cannot say whether any other
          Principal's Project, Constraint, Category, Task or Capture exists.

        `reason` is one slot and three partialities can hold at once, so the
        precedence is fixed and stated: **cap, then omission, then page size.**
        It is ordered by what else carries the fact, so that filling the slot
        masks nothing — each partiality has its own independent channel and the
        caller can always learn all three:

        1. the cap has *only* this slot, so it takes it first and
           `reason == "portfolio_project_limit_reached"` holds exactly when the
           cap was reached;
        2. the omission has `omitted_projects`, which is present in the payload
           of every portfolio answer whatever `reason` says;
        3. a filled page has `next_cursor`, which is issued whenever the page
           filled, whatever `reason` says.

        A caller therefore reads the cap off `reason`, the omission off the
        count, and the filled page off the cursor, in any combination. Nothing
        here is derived by differencing one against another.

        **The cursor is kept when both bounds hold, and the limitation is not.**
        An earlier form of this method emitted `LISTING_HAS_NO_CONTINUATION`
        whenever the Project cap was reached, including on a page that also
        filled and therefore carried a real, usable cursor. That response
        contradicted itself: the limitation is documented as "a listing stopped
        at the page size and this build issues no cursor", every other emission
        site in the repository pairs it with a truncation carrying no cursor, and
        a client that honoured it would stop paging and lose the rows the cursor
        would have reached -- rows inside the Projects that *were* read.
        Suppressing the cursor instead would trade one misleading answer for
        another: it would discard rows the caller is entitled to while still
        being unable to reach the capped-out Projects. So the cursor stays, and
        the limitation is emitted only when the truncation it describes genuinely
        carries no continuation.

        Losing the limitation loses nothing the caller needs, because the Project
        cap reaches it by a route that does not depend on the page: the cap
        drives `is_truncated` directly, so a capped listing stays truncated on
        every page including the last one -- where the page itself fits, no
        cursor is issued, and `reason` still reads
        `portfolio_project_limit_reached`. A caller that pages a capped portfolio
        to exhaustion is therefore never told it has seen the whole portfolio.
        An omitted-Project count does the same: it does not depend on the page
        either, so it is reported unchanged on every page of the walk.

        None of these fields says anything about *which* Projects, nor about any
        Project this Principal does not own. The cap is a constant, and the flag
        and the count are facts about the acting Principal's own partition.

        The overview reaches this method too, with `page_truncated=False` and no
        cursor: it has no paging, but it has both other partialities and they
        are disclosed identically. One method rather than two, because a second
        copy could disagree about the precedence.
        """
        is_truncated = page_truncated or projects_truncated or omitted_projects > 0
        reason: str | None = None
        if projects_truncated:
            reason = "portfolio_project_limit_reached"
        elif omitted_projects > 0:
            reason = "portfolio_projects_omitted"
        elif page_truncated:
            reason = "page_size_reached"
        next_cursor = next_cursor if is_truncated else None
        return (
            Truncation(is_truncated=is_truncated, reason=reason, next_cursor=next_cursor),
            (
                (Limitation.LISTING_HAS_NO_CONTINUATION,)
                if is_truncated and next_cursor is None
                else ()
            ),
        )

    def _constraints_portfolio_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListPortfolioConstraints,
    ) -> _Result:
        """`constraints.portfolio_list`: one bounded page across every owned Project.

        The exact-Project handler's shape with `_require_constraint_project`
        replaced by `_portfolio_projects`, because the question changed: an
        exact-Project read asks whether the named Project is this Principal's,
        and a portfolio read asks which Projects are. Both answers come from the
        same canonical repository on the same connection.

        `omitted_projects` rides beside `constraints` rather than inside the
        shared `Truncation`: the count is a fact about this capability family
        and `Truncation` is the disclosure envelope every capability in the
        repository carries, so a field there would be a contract change whose
        blast radius is every decoder, fixture and golden in the build for a
        need only this capability family has.
        """
        del unit_of_work
        with _constraint_translated():
            query = self._constraint_query(command)
        with _translated(), _constraint_translated(), self._constraint_work() as work:
            project_ids, projects_truncated = self._portfolio_projects(
                work, authorization.principal.principal_id
            )
            portfolio = self._constraint_reads.list_portfolio_constraints(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_ids=project_ids,
                query=query,
                now=self._clock(),
            )
        truncation, limitations = self._portfolio_truncation(
            page_truncated=portfolio.page.is_truncated,
            next_cursor=portfolio.page.next_cursor,
            projects_truncated=projects_truncated,
            omitted_projects=portfolio.omitted_projects,
        )
        return _Result(
            payload={
                "constraints": _constraint_payload(portfolio.page.entries),
                "omitted_projects": portfolio.omitted_projects,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONSTRAINT_TRUST_BASIS,
                truncation=truncation,
                extra_limitations=limitations,
            ),
        )

    def _constraints_portfolio_search(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SearchPortfolioConstraints,
    ) -> _Result:
        """`constraints.portfolio_search`: the same portfolio page, narrowed by one term.

        The same read-service method the portfolio Register uses, with the term
        set on the query, for the reason `_constraints_search` states: a search
        *is* a Register request with a search predicate, and a second path would
        be a second set of derived flags over the same rows. The omitted-Project
        count is disclosed here on the same terms, because a narrowed portfolio
        is no less partial than an unnarrowed one.
        """
        del unit_of_work
        with _constraint_translated():
            query = self._constraint_query(command, search_text=command.query)
        with _translated(), _constraint_translated(), self._constraint_work() as work:
            project_ids, projects_truncated = self._portfolio_projects(
                work, authorization.principal.principal_id
            )
            portfolio = self._constraint_reads.list_portfolio_constraints(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_ids=project_ids,
                query=query,
                now=self._clock(),
            )
        truncation, limitations = self._portfolio_truncation(
            page_truncated=portfolio.page.is_truncated,
            next_cursor=portfolio.page.next_cursor,
            projects_truncated=projects_truncated,
            omitted_projects=portfolio.omitted_projects,
        )
        return _Result(
            payload={
                "constraints": _constraint_payload(portfolio.page.entries),
                "omitted_projects": portfolio.omitted_projects,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONSTRAINT_TRUST_BASIS,
                truncation=truncation,
                extra_limitations=limitations,
            ),
        )

    def _constraints_portfolio_overview(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadPortfolioConstraintOverview,
    ) -> _Result:
        """`constraints.portfolio_overview`: each owned Project's position, on its own calendar.

        One entry per Project, never a combined figure: counts taken against
        different Project dates are not summable and the accepted plan asks for
        none. The Project cap applies here exactly as it does to the two paging
        reads, and so does the omission of a Project that cannot contribute;
        both are disclosed the same way, through the same
        `_portfolio_truncation` -- an overview that quietly omitted Projects
        would misstate the position it is named for. There is no paging here, so
        there is never a continuation and `LISTING_HAS_NO_CONTINUATION` is
        emitted whenever this read is truncated at all.

        The count is inside `overview` rather than beside it because `overview`
        *is* this read's scope object -- it already carries the `as_of` the
        Projects were read at -- and the field is spelled `omitted_projects`
        there, the same name the two paging reads publish, so one client reads
        one name.
        """
        del unit_of_work
        with _translated(), _constraint_translated(), self._constraint_work() as work:
            project_ids, projects_truncated = self._portfolio_projects(
                work, authorization.principal.principal_id
            )
            overview = self._constraint_reads.read_portfolio_overview(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_ids=project_ids,
                now=self._clock(),
            )
        truncation, limitations = self._portfolio_truncation(
            page_truncated=False,
            next_cursor=None,
            projects_truncated=projects_truncated,
            omitted_projects=overview.omitted_projects,
        )
        return _Result(
            payload={"overview": _constraint_payload(overview)},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_CONSTRAINT_TRUST_BASIS,
                truncation=truncation,
                extra_limitations=limitations,
            ),
        )

    def _constraint_categories_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListConstraintCategories,
    ) -> _Result:
        """`constraint_categories.list`: the Project's Category scheme, in order."""
        del unit_of_work
        with _translated(), self._constraint_work() as work:
            categories = self._constraint_reads.list_categories(
                work.constraints,
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                include_states=frozenset(command.states) if command.states else None,
            )
        return _Result(
            payload={"categories": _constraint_payload(categories)},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONSTRAINT_TRUST_BASIS),
        )

    # --- Constraint synchronization (PC-CM-IMP-WP11) -----------------------

    def _constraint_sync_result(
        self, authorization: Authorization, payload: Mapping[str, object]
    ) -> _Result:
        return _Result(
            payload=cast(dict[str, Any], _constraint_payload(dict(payload))),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONSTRAINT_TRUST_BASIS),
        )

    def _constraint_sync_state(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadConstraintSyncState,
    ) -> _Result:
        del unit_of_work
        with self._constraint_work() as work:
            found = cast(Any, work.constraints).read_sync_state(
                authorization.principal.principal_id, command.project_id, command.target_id
            )
        if found is None:
            raise NotFoundError()
        return self._constraint_sync_result(authorization, found)

    def _constraint_sync_delta(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadConstraintSyncDelta,
    ) -> _Result:
        del unit_of_work
        with self._constraint_work() as work:
            rows = cast(Any, work.constraints).read_sync_delta(
                authorization.principal.principal_id,
                command.project_id,
                command.target_id,
                limit=command.limit,
                cursor=command.cursor,
            )
        if rows is None:
            raise NotFoundError()
        has_more = len(rows) > command.limit
        page = rows[: command.limit]
        return self._constraint_sync_result(
            authorization,
            {
                "items": page,
                "next_cursor": str(page[-1]["constraint_id"]) if has_more else None,
            },
        )

    def _constraint_sync_conflicts(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListConstraintSyncConflicts,
    ) -> _Result:
        del unit_of_work
        with self._constraint_work() as work:
            rows = cast(Any, work.constraints).list_sync_conflicts(
                authorization.principal.principal_id,
                command.project_id,
                command.target_id,
                limit=command.limit,
                cursor=command.cursor,
            )
        has_more = len(rows) > command.limit
        page = rows[: command.limit]
        return self._constraint_sync_result(
            authorization,
            {
                "items": page,
                "next_cursor": str(page[-1]["sync_conflict_id"]) if has_more else None,
            },
        )

    def _constraint_sync_preview(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PreviewConstraintSync,
    ) -> _Result:
        del unit_of_work
        with self._constraint_work() as work:
            try:
                result = cast(Any, work.constraints).preview_sync(
                    authorization.principal.principal_id,
                    command.project_id,
                    external_identity=command.external_identity,
                    normalization_version=command.normalization_version,
                    rows=command.rows,
                    provider_version=command.provider_version,
                    workbook_digest=command.workbook_digest,
                    idempotency_key=command.idempotency_key,
                    at=authorization.at,
                    lease_until=authorization.at + timedelta(minutes=5),
                )
            except ValueError as error:
                raise ConflictError() from error
        return self._constraint_sync_result(authorization, result)

    def _constraint_sync_apply(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ApplyConstraintSync,
    ) -> _Result:
        del unit_of_work
        principal_id = authorization.principal.principal_id
        request_digest = _sync_request_digest(
            project_id=command.project_id,
            target_id=command.target_id,
            run_id=command.run_id,
            lease_token=command.lease_token,
            preview_digest=command.preview_digest,
        )
        with self._constraint_work() as work:
            repository = cast(Any, work.constraints)
            try:
                prepared = repository.prepare_sync_apply(
                    principal_id,
                    command.project_id,
                    command.target_id,
                    command.run_id,
                    lease_token=command.lease_token,
                    preview_digest=command.preview_digest,
                    idempotency_key=command.idempotency_key,
                    request_digest=request_digest,
                    at=authorization.at,
                )
            except ValueError as error:
                raise ConflictError() from error
            if prepared is None:
                raise NotFoundError()
            if prepared["replayed"]:
                apply_result = prepared["apply_result"]
                if not isinstance(apply_result, Mapping):
                    raise InternalError()
                return self._constraint_sync_result(authorization, apply_result)
            applied: dict[str, tuple[int, str | None]] = {}
            for item in prepared["items"]:
                action = ConstraintSyncAction(str(item["action"]))
                constraint_id = item["constraint_id"]
                if constraint_id is None or action is ConstraintSyncAction.CONFLICT:
                    continue
                record = repository.read_constraint(principal_id, str(constraint_id))
                if record is None or record.project_id != command.project_id:
                    raise ConflictError()
                expected_version = int(item["expected_constraint_version"])
                if record.version != expected_version:
                    raise ConflictError()
                if action in {ConstraintSyncAction.IMPORT_EXTERNAL, ConstraintSyncAction.MERGE}:
                    raw_candidate = item["external_candidate"]
                    if not isinstance(raw_candidate, Mapping):
                        raise InternalError()
                    candidate = _sync_candidate(raw_candidate)
                    names = set(item["field_names"])
                    patch, clear_fields = _sync_update_patch(candidate, names)
                    if patch or clear_fields:
                        mutation = self._constraint_mutations().update(
                            principal_id=principal_id,
                            constraint_id=str(constraint_id),
                            expected_version=expected_version,
                            actor=ConstraintMutationActor.SYSTEM,
                            values=patch,
                            clear_fields=clear_fields,
                            idempotency_key=(
                                "sync_"
                                + hashlib.sha256(
                                    f"{command.idempotency_key}:{item['external_row_key']}:update".encode()
                                ).hexdigest()
                            ),
                            correlation_id=authorization.correlation_id,
                            event_origin=_constraint_event_origin(authorization),
                            active_uow=work,
                        )
                        record = mutation.record
                        expected_version = record.version
                    if "completion_date" in names and "status" not in names:
                        raise ConflictError()
                    if "status" in names:
                        if candidate.status is None:
                            raise ConflictError()
                        if candidate.status is ConstraintLifecycleState.CLOSED:
                            if "completion_date" not in names or candidate.completion_date is None:
                                raise ConflictError()
                            if record.lifecycle_state is ConstraintLifecycleState.CLOSED:
                                raise ConflictError()
                            mutation = self._constraint_mutations().close(
                                principal_id=principal_id,
                                constraint_id=str(constraint_id),
                                expected_version=expected_version,
                                actor=ConstraintMutationActor.SYSTEM,
                                completion_date=candidate.completion_date,
                                idempotency_key=(
                                    "sync_"
                                    + hashlib.sha256(
                                        f"{command.idempotency_key}:{item['external_row_key']}:close".encode()
                                    ).hexdigest()
                                ),
                                correlation_id=authorization.correlation_id,
                                event_origin=_constraint_event_origin(authorization),
                                active_uow=work,
                            )
                            record = mutation.record
                        elif candidate.completion_date is not None:
                            raise ConflictError()
                        elif candidate.status != record.lifecycle_state:
                            mutation = self._constraint_mutations().transition_active(
                                principal_id=principal_id,
                                constraint_id=str(constraint_id),
                                target_state=candidate.status,
                                expected_version=expected_version,
                                actor=ConstraintMutationActor.SYSTEM,
                                idempotency_key=(
                                    "sync_"
                                    + hashlib.sha256(
                                        f"{command.idempotency_key}:{item['external_row_key']}:state".encode()
                                    ).hexdigest()
                                ),
                                correlation_id=authorization.correlation_id,
                                event_origin=_constraint_event_origin(authorization),
                                active_uow=work,
                            )
                            record = mutation.record
                revision_id = repository.current_sync_revision(principal_id, str(constraint_id))
                applied[str(item["external_row_key"])] = (record.version, revision_id)
            apply_result = repository.complete_sync_apply(
                principal_id, command.run_id, applied=applied, at=authorization.at
            )
        return self._constraint_sync_result(authorization, apply_result)

    def _constraint_sync_acknowledge(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AcknowledgeConstraintSync,
    ) -> _Result:
        del unit_of_work
        request_digest = _sync_request_digest(
            project_id=command.project_id,
            target_id=command.target_id,
            run_id=command.run_id,
            canonical_digest=command.canonical_digest,
            item_count=command.item_count,
            action_counts=dict(command.action_counts),
            provider_version=command.provider_version,
            workbook_digest=command.workbook_digest,
        )
        with self._constraint_work() as work:
            try:
                result = cast(Any, work.constraints).acknowledge_sync(
                    authorization.principal.principal_id,
                    command.project_id,
                    command.target_id,
                    command.run_id,
                    lease_token=command.lease_token,
                    canonical_digest=command.canonical_digest,
                    item_count=command.item_count,
                    action_counts=command.action_counts,
                    provider_version=command.provider_version,
                    workbook_digest=command.workbook_digest,
                    idempotency_key=command.idempotency_key,
                    request_digest=request_digest,
                    at=authorization.at,
                )
            except ValueError as error:
                raise ConflictError() from error
        if result is None:
            raise NotFoundError()
        if result.get("verification_failed") is True:
            raise ConflictError()
        return self._constraint_sync_result(authorization, result)

    def _constraint_sync_resolve(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ResolveConstraintSyncConflict,
    ) -> _Result:
        del unit_of_work
        # Persistence owns the append-only receipt and WP06 owns any canonical
        # mutation. The concrete resolver is intentionally invoked only after
        # authenticated authorization has selected this handler.
        with self._constraint_work() as work:
            try:
                result = cast(Any, work.constraints).resolve_sync_conflict(
                    authorization.principal.principal_id,
                    command.project_id,
                    command.conflict_id,
                    resolution=command.resolution,
                    expected_version=command.expected_version,
                    manual_patch=command.manual_patch,
                    idempotency_key=command.idempotency_key,
                    at=authorization.at,
                    mutation_service=self._constraint_mutations(),
                    active_uow=work,
                    correlation_id=authorization.correlation_id,
                    event_origin=_constraint_event_origin(authorization),
                )
            except ValueError as error:
                raise ConflictError() from error
        if result is None:
            raise NotFoundError()
        return self._constraint_sync_result(authorization, result)

    # --- Constraint external references (WP-CEREF) ----------------------------
    #
    # The pairing of an external log row with a Constraint, held in My PA. Four
    # handlers; each opens the Constraint unit of work, checks the Project is the
    # caller's own, and calls one repository method with the *authenticated*
    # Principal. No command carries a principal.

    def _constraint_external_refs_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListConstraintExternalRefs,
    ) -> _Result:
        del unit_of_work
        principal_id = authorization.principal.principal_id
        with _translated(), self._constraint_work() as work:
            self._require_constraint_project(work, principal_id, command.project_id)
            page = cast(Any, work.constraints).list_external_refs(
                principal_id,
                command.project_id,
                external_scope=command.external_scope,
                constraint_id=command.constraint_id,
                include_retired=command.include_retired,
                limit=command.limit,
                cursor=command.cursor,
            )
        if page is None:
            raise InvalidRequestError(SafeDetail.CURSOR)
        return self._constraint_sync_result(authorization, page)

    def _constraint_external_refs_resolve(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ResolveConstraintExternalRefs,
    ) -> _Result:
        del unit_of_work
        principal_id = authorization.principal.principal_id
        with _translated(), self._constraint_work() as work:
            self._require_constraint_project(work, principal_id, command.project_id)
            answers = cast(Any, work.constraints).resolve_external_refs(
                principal_id, command.project_id, command.external_scope, command.row_keys
            )
        return self._constraint_sync_result(authorization, {"resolutions": answers})

    def _constraint_external_refs_bind(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: BindConstraintExternalRefs,
    ) -> _Result:
        del unit_of_work
        principal_id = authorization.principal.principal_id
        origin = (
            ExternalRefOrigin.CLIENT
            if authorization.authenticated_client_id is not None
            else ExternalRefOrigin.OPERATOR
        )
        with _translated(), self._constraint_work() as work:
            self._require_constraint_project(work, principal_id, command.project_id)
            answers = cast(Any, work.constraints).bind_external_refs(
                principal_id,
                command.project_id,
                command.external_scope,
                command.bindings,
                origin=origin,
                at=authorization.at,
            )
        return self._constraint_sync_result(authorization, {"bindings": answers})

    def _constraint_external_refs_unbind(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: UnbindConstraintExternalRef,
    ) -> _Result:
        del unit_of_work
        with self._constraint_work() as work:
            try:
                result = cast(Any, work.constraints).unbind_external_ref(
                    authorization.principal.principal_id,
                    command.external_ref_id,
                    command.expected_version,
                    at=authorization.at,
                )
            except ValueError as error:
                raise ConflictError() from error
        if result is None:
            raise NotFoundError()
        return self._constraint_sync_result(authorization, result)

    # --- Constraint signals (WP-CSIG) ------------------------------------------
    #
    # The server's flags for mail and meeting notes that probably concern a
    # Constraint, and the client's decision on each. Same shape as the pairing
    # handlers: the Constraint unit of work, the Project checked as the caller's
    # own, the *authenticated* Principal handed to one repository method.

    def _constraint_signals_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListConstraintSignals,
    ) -> _Result:
        del unit_of_work
        principal_id = authorization.principal.principal_id
        with _translated(), self._constraint_work() as work:
            self._require_constraint_project(work, principal_id, command.project_id)
            page = cast(Any, work.constraints).list_signals(
                principal_id,
                command.project_id,
                state=command.state,
                signal_kind=command.signal_kind,
                constraint_id=command.constraint_id,
                limit=command.limit,
                cursor=command.cursor,
            )
        if page is None:
            raise InvalidRequestError(SafeDetail.CURSOR)
        return self._constraint_sync_result(authorization, page)

    def _constraint_signals_review(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviewConstraintSignals,
    ) -> _Result:
        del unit_of_work
        principal_id = authorization.principal.principal_id
        by_client = authorization.authenticated_client_id is not None
        with _translated(), self._constraint_work() as work:
            self._require_constraint_project(work, principal_id, command.project_id)
            answers = cast(Any, work.constraints).review_signals(
                principal_id,
                command.project_id,
                command.reviews,
                origin="client" if by_client else "operator",
                actor="assistant" if by_client else "principal",
                at=authorization.at,
            )
        return self._constraint_sync_result(authorization, {"reviews": answers})

    # --- Constraint Management authoring (PC-CM-IMP-WP07) ---------------------
    #
    # Twelve handlers, each exactly three statements' worth of work: resolve the
    # WP06 mutation service through the composition seam below, call the one
    # `ConstraintManagementService` method that serves the capability with the
    # *authenticated* Principal, and render the authoritative result it returns.
    #
    # **Nothing about a mutation is decided in this file.** No lifecycle rule, no
    # allocator arithmetic, no version arithmetic, no idempotency comparison, no
    # receipt synthesis, no persistence call: disposition, record, receipt,
    # before/after version, public code, successor, relationship and final
    # ordering are all decided in `application.constraint_management` and are
    # only shaped into JSON here. A handler that reconstructed one would be a
    # second answer able to disagree with the ledger it is reporting, and
    # `tests/architecture/test_constraint_authoring_dispatch_is_thin.py` is what
    # keeps that true after the next edit.
    #
    # `authorization.principal.principal_id` and never a field of the command:
    # no Constraint command carries a principal, and no envelope field reaches
    # here at all.

    def _constraint_mutations(self) -> ConstraintManagementService:
        """The WP06 mutation service this build composes, or a refusal.

        `UnsupportedError` rather than `internal_error`, on `_constraint_work()`'s
        own terms: a process handed no Constraint unit-of-work factory does not
        serve the Constraint authoring plane at all, which is a fact about the
        build rather than a fault in the request, and `available_capabilities`
        withholds the whole Constraint authoring set from such a process. This is
        the floor beneath that rather than the only thing standing between a
        caller and an unwired plane.

        The service opens its own transaction per mutation -- that is where the
        row lock, the allocator and the receipt live -- so no unit of work is
        opened here and none is passed in.
        """
        service = self._constraint_mutation_service
        if service is None:
            raise UnsupportedError()
        return service

    @staticmethod
    def _constraint_mutation_result(result: ConstraintMutationResult) -> dict[str, Any]:
        """One Constraint mutation's authoritative result, as the envelope carries it."""
        return {
            "disposition": result.disposition.value,
            "constraint": _constraint_payload(result.record),
            "receipt": _constraint_payload(result.receipt),
        }

    @staticmethod
    def _constraint_category_result(result: ConstraintCategoryMutationResult) -> dict[str, Any]:
        """One Category mutation's authoritative result, as the envelope carries it."""
        return {
            "disposition": result.disposition.value,
            "category": _constraint_payload(result.record),
            "receipt": _constraint_payload(result.receipt),
        }

    def _constraint_authoring_result(
        self, authorization: Authorization, payload: dict[str, Any]
    ) -> _Result:
        """The envelope every authoring answer carries. One trust basis, no page."""
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONSTRAINT_TRUST_BASIS),
        )

    def _constraints_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateConstraintDraft
    ) -> _Result:
        """`constraints.create`: mint one Draft. WP06 decides everything about it."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().create_draft(
                principal_id=authorization.principal.principal_id,
                actor=ConstraintMutationActor.PRINCIPAL,
                project_id=command.project_id,
                category_id=command.category_id,
                description=command.description,
                date_identified=command.date_identified,
                due_date=command.due_date,
                reference=command.reference,
                current_update=command.current_update,
                bic=command.bic,
                responsible=command.responsible,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_create_published(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreatePublishedConstraint,
    ) -> _Result:
        """`constraints.create_published`: one transaction mints and publishes.

        The same envelope `constraints.create` and `constraints.publish` carry,
        because the answer is the same shape: the authoritative record and the
        one receipt the caller is owed -- here the *publication* receipt, the
        second of the two the composite writes. The Principal is the
        authenticated caller's and is never read off the command.
        """
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().create_published(
                principal_id=authorization.principal.principal_id,
                actor=ConstraintMutationActor.PRINCIPAL,
                project_id=command.project_id,
                category_id=command.category_id,
                description=command.description,
                date_identified=command.date_identified,
                due_date=command.due_date,
                reference=command.reference,
                current_update=command.current_update,
                bic=command.bic,
                responsible=command.responsible,
                target_state=command.to_state,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_publish(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: PublishConstraint
    ) -> _Result:
        """`constraints.publish`: WP06 issues the public code under the Category lock."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().publish(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                target_state=command.to_state,
                category_id=command.category_id,
                date_identified=command.date_identified,
                due_date=command.due_date,
                bic=command.bic,
                responsible=command.responsible,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateConstraint
    ) -> _Result:
        """`constraints.update`: the command's named fields, as WP06's bounded patch.

        The `values` mapping is built here from fields the command already
        enumerated and validated -- it is the WP06 method's parameter shape, not
        a caller's document. Each key is written out rather than read off the
        command with a computed attribute name, which
        `tests/architecture/test_every_capability_reaching_a_memory_row_is_declared.py`
        forbids in a module holding a port: a reach named by a string is one no
        static walk can follow. `_CONSTRAINT_UPDATE_FIELDS` states the same set
        once, and a test holds the two to `UPDATABLE_FIELDS`.
        """
        del unit_of_work
        supplied: dict[str, object] = {
            "description": command.description,
            "date_identified": command.date_identified,
            "due_date": command.due_date,
            "reference": command.reference,
            "current_update": command.current_update,
            "bic": command.bic,
            "responsible": command.responsible,
            "project_id": command.project_id,
            "category_id": command.category_id,
        }
        values = {name: value for name, value in supplied.items() if value is not None}
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().update(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                values=values,
                clear_fields=frozenset(member.value for member in command.clear_fields),
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_transition(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: TransitionConstraint
    ) -> _Result:
        """`constraints.transition`: WP06 decides which moves the lifecycle admits."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().transition_active(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                target_state=command.to_state,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_close(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CloseConstraint
    ) -> _Result:
        """`constraints.close`: close one Constraint. WP06 writes the receipt."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().close(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                completion_date=command.completion_date,
                closure_commentary=command.closure_commentary,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_close_follow_up(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CloseConstraintWithFollowUp,
    ) -> _Result:
        """`constraints.close_follow_up`: one operation, both receipts, the edge.

        The result carries the predecessor, the successor, both receipts and the
        `FOLLOW_UP_OF` relationship identifier exactly as WP06 returned them.
        Nothing here splits the pair into two answers, and nothing here could:
        there is one call and one atomic result.
        """
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().close_with_follow_up(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                successor_description=command.successor_description,
                completion_date=command.completion_date,
                closure_commentary=command.closure_commentary,
                successor_category_id=command.successor_category_id,
                successor_due_date=command.successor_due_date,
                successor_state=command.successor_state,
                successor_bic=command.successor_bic,
                successor_responsible=command.successor_responsible,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization,
            {
                "disposition": result.disposition.value,
                "predecessor": _constraint_payload(result.predecessor),
                "successor": _constraint_payload(result.successor),
                "predecessor_receipt": _constraint_payload(result.predecessor_receipt),
                "successor_receipt": _constraint_payload(result.successor_receipt),
                "relationship_id": result.relationship_id,
            },
        )

    def _constraints_void(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: VoidConstraint
    ) -> _Result:
        """`constraints.void`: withdraw one Constraint. Nothing is deleted."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().void(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                void_reason=command.void_reason,
                voided_date=command.voided_date,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraints_reopen(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReopenConstraint
    ) -> _Result:
        """`constraints.reopen`: return one closed or void Constraint to an active state."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().reopen(
                principal_id=authorization.principal.principal_id,
                constraint_id=command.constraint_id,
                target_state=command.to_state,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                reason=command.reason,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_mutation_result(result)
        )

    def _constraint_categories_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateConstraintCategory,
    ) -> _Result:
        """`constraint_categories.create`: one new Category in the Project's scheme."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().create_category(
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                prefix=command.code_segment,
                title=command.title,
                actor=ConstraintMutationActor.PRINCIPAL,
                description=command.description,
                display_order=command.display_order,
                state=command.state,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_category_result(result)
        )

    def _constraint_categories_update(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: UpdateConstraintCategory,
    ) -> _Result:
        """`constraint_categories.update`: revise one Category. WP06 decides the lock rule."""
        del unit_of_work
        supplied: dict[str, object] = {
            "prefix": command.code_segment,
            "title": command.title,
            "description": command.description,
            "display_order": command.display_order,
        }
        values = {name: value for name, value in supplied.items() if value is not None}
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().update_category(
                principal_id=authorization.principal.principal_id,
                category_id=command.category_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                values=values,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_category_result(result)
        )

    def _constraint_categories_deactivate(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: DeactivateConstraintCategory,
    ) -> _Result:
        """`constraint_categories.deactivate`: retire one Category from new Publishes."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().deactivate_category(
                principal_id=authorization.principal.principal_id,
                category_id=command.category_id,
                expected_version=command.expected_version,
                actor=ConstraintMutationActor.PRINCIPAL,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, self._constraint_category_result(result)
        )

    def _constraint_categories_reorder(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReorderConstraintCategories,
    ) -> _Result:
        """`constraint_categories.reorder`: one atomic reorder, the whole scheme back.

        The two parallel arrays the command validated become the mapping WP06
        takes. The final ordering in the answer is the one WP06 wrote, every
        Category of it, and no part of it is recomputed here.
        """
        del unit_of_work
        expected = dict(zip(command.ordered_category_ids, command.expected_versions, strict=True))
        with _translated(), _constraint_mutation_translated():
            result = self._constraint_mutations().reorder_categories(
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
                ordered_category_ids=command.ordered_category_ids,
                expected_versions=expected,
                actor=ConstraintMutationActor.PRINCIPAL,
                idempotency_key=command.idempotency_key,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization,
            {
                "disposition": result.disposition.value,
                "categories": _constraint_payload(result.records),
                "receipts": _constraint_payload(result.receipts),
            },
        )

    # --- Project Controls configuration (PC-CM-RUN01-WP05) ---------------

    def _project_controls(self) -> ProjectControlsConfigurationService:
        """The Project Controls configuration service, or the same refusal.

        `UnsupportedError` on `_constraint_mutations()`'s exact terms and for
        the same reason: it is composed from the one factory, it is withheld by
        `available_capabilities` under the one condition, and this is the floor
        beneath that rather than the gate.
        """
        service = self._project_controls_configuration
        if service is None:
            raise UnsupportedError()
        return service

    def _project_controls_configure(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ConfigureProjectControls,
    ) -> _Result:
        """`project_controls.configure`: state one Project's Constraint calendar.

        The Principal is `authorization.principal.principal_id` and never a
        field of the command, which carries none — the Project lock the service
        takes is scoped to it, and that lock is the ownership proof.
        """
        del unit_of_work
        with (
            _translated(),
            _constraint_mutation_translated(),
            _project_controls_timezone_translated(),
        ):
            result = self._project_controls().configure(
                principal_id=authorization.principal.principal_id,
                actor=ConstraintMutationActor.PRINCIPAL,
                project_id=command.project_id,
                timezone_name=command.timezone_name,
                idempotency_key=command.idempotency_key,
                expected_version=command.expected_version,
                client_context=command.client_context,
                correlation_id=command.correlation_id,
                event_origin=_constraint_event_origin(authorization),
            )
        return self._constraint_authoring_result(
            authorization, _project_controls_configuration_payload(result)
        )

    def _project_controls_status(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadProjectControlsStatus,
    ) -> _Result:
        """`project_controls.status`: whether this Project's calendar is stated."""
        del unit_of_work
        with _translated(), _constraint_mutation_translated():
            status = self._project_controls().read_status(
                principal_id=authorization.principal.principal_id,
                project_id=command.project_id,
            )
        return _Result(
            payload=_project_controls_status_payload(status),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CONSTRAINT_TRUST_BASIS),
        )

    @staticmethod
    def _constraint_query(
        command: ListConstraints
        | SearchConstraints
        | ListPortfolioConstraints
        | SearchPortfolioConstraints,
        *,
        search_text: str | None = None,
    ) -> ConstraintListQuery:
        """The read plane's own request object, built from the command's fields.

        Field-for-field, with the tuples the wire carries turned back into the
        frozensets the query holds. Nothing is defaulted here that the query does
        not default itself: `limit` is passed only when the caller stated one, so
        the page size stays `DEFAULT_LIST_LIMIT`'s and this layer holds no copy
        of it.

        The two portfolio commands are built by this same method and not by a
        sibling of it (PC-CM-RUN01-WP06). `ConstraintListQuery` is the object a
        cursor binds its fingerprint to, and a second construction of it would be
        a second definition of what "the same request" means -- the exact defect
        the exact-Project pair sharing one builder avoids. The portfolio commands
        differ from theirs only by not carrying a Project, and the Project was
        never part of this object: it is the read service's separate argument.
        """
        common: dict[str, Any] = {
            "scope": command.scope,
            "cursor": command.cursor,
        }
        if command.limit is not None:
            common["limit"] = command.limit
        if search_text is not None:
            common["search_text"] = search_text
        if isinstance(command, SearchConstraints | SearchPortfolioConstraints):
            return ConstraintListQuery(**common)
        return ConstraintListQuery(
            statuses=frozenset(command.statuses),
            category_ids=frozenset(command.category_ids),
            bic_party_refs=frozenset(command.bic_party_refs),
            responsible_party_refs=frozenset(command.responsible_party_refs),
            sync_states=frozenset(command.sync_states),
            record_qualities=frozenset(command.record_qualities),
            overdue=command.overdue,
            due_soon=command.due_soon,
            my_court=command.my_court,
            needs_attention=command.needs_attention,
            recent=command.recent,
            sort=command.sort,
            direction=command.sort_order,
            grouping=command.grouping,
            **common,
        )

    def _documents_archive(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ArchiveManagedDocument,
    ) -> _Result:
        """`documents.archive`: withdraw one document from the active set. Destroys nothing."""
        # Composed or not composed: the plane is one thing. A listing or a
        # lifecycle transition needs no bytes, but answering one in a build
        # with no managed root would be answering about a plane that does not
        # exist — and would make `tools/list` and `tools/call` disagree, since
        # `available_capabilities` withholds all six together.
        self._managed_store()
        with _translated(), _managed_translated():
            changed = self._managed.archive(
                unit_of_work.managed_documents,
                ArchiveManagedDocumentCommand(
                    principal_id=authorization.principal.principal_id,
                    document_id=command.document_id,
                ),
            )
        return self._managed_transition(authorization, DocumentState.ARCHIVED, changed=changed)

    def _documents_restore(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RestoreManagedDocument,
    ) -> _Result:
        """`documents.restore`: return one archived document to the active set."""
        # Composed or not composed: the plane is one thing. A listing or a
        # lifecycle transition needs no bytes, but answering one in a build
        # with no managed root would be answering about a plane that does not
        # exist — and would make `tools/list` and `tools/call` disagree, since
        # `available_capabilities` withholds all six together.
        self._managed_store()
        with _translated(), _managed_translated():
            changed = self._managed.restore(
                unit_of_work.managed_documents,
                RestoreManagedDocumentCommand(
                    principal_id=authorization.principal.principal_id,
                    document_id=command.document_id,
                ),
            )
        return self._managed_transition(authorization, DocumentState.ACTIVE, changed=changed)

    def _managed_receipt(
        self, authorization: Authorization, receipt: ManagedDocumentReceipt
    ) -> _Result:
        """One managed write's receipt, as the contract publishes it."""
        view = ManagedDocumentReceiptView(
            receipt_id=receipt.receipt_id,
            document_id=receipt.document_id,
            version_id=receipt.version_id,
            version_number=receipt.version_number,
            idempotency_key=receipt.idempotency_key,
            content_sha256=receipt.content_sha256,
            byte_size=receipt.byte_size,
            issued_at=receipt.issued_at,
            created=receipt.created,
        )
        return _Result(
            payload={"receipt": view.to_canonical_dict()},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MANAGED_TRUST_BASIS),
        )

    def _managed_transition(
        self, authorization: Authorization, state: DocumentState, *, changed: bool
    ) -> _Result:
        """The answer both lifecycle transitions give: the resulting state, and whether it moved.

        `changed=False` is a success and not a refusal. Archiving an archived
        document leaves it archived, which is what the caller asked for; reporting
        a conflict would make an idempotent retry look like a failure.
        """
        return _Result(
            payload={"state": state.value, "changed": changed},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MANAGED_TRUST_BASIS),
        )

    def _context_prepare(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: PrepareContext
    ) -> _Result:
        """Assemble a bounded context package from authorized planes.

        The Principal is `authorization.principal.principal_id` — the one the
        gateway established — and never anything the request carried. Enrollments
        are discovered from `authorization.enrollments`; the command does not
        name them. The query is normalized here as a `SearchQuery`, the same way
        `knowledge.search` does it, so a malformed or empty query is
        `invalid_request` with the field token and never the text. Empty evidence
        remains valid: a complete no-match and an unavailable plane are distinct
        coverage answers, not a missing-evidence error.
        """
        query: SearchQuery | None = None
        failure: ApplicationError | None = None
        try:
            query = SearchQuery(command.query)
        except SearchQueryError:
            failure = InvalidRequestError(SafeDetail.QUERY)
        if failure is not None:
            raise failure
        if query is None:
            raise InternalError()
        prepared = ContextPreparationService(
            managed_documents_composed=self._managed_store_or_none is not None,
            # KLP-WP-06: the Knowledge Assertion plane exists only when its
            # switch and the entity plane are both composed (`_knowledge_plane`).
            knowledge_assertions_composed=(
                self._knowledge_assertions_enabled and self._relationship_intelligence_enabled
            ),
        ).prepare(unit_of_work, authorization, command, query)
        truncation = Truncation(
            is_truncated=prepared.truncation.is_truncated,
            reason=prepared.truncation.reason,
        )
        return _Result(
            payload=prepared.to_canonical_dict(),
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=("context_policy",),
                truncation=truncation,
            ),
        )

    def _context_feedback(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RecordContextFeedback,
    ) -> _Result:
        """Record one reversible retrieval preference for the acting Principal.

        The Principal is `authorization.principal.principal_id`. The command
        carries no principal_id. Canonical capture text and continuity titles
        are not in this write path.
        """
        admission = None
        conflict: ApplicationError | None = None
        with _translated():
            try:
                admission = unit_of_work.context_preferences.record(
                    principal_id=authorization.principal.principal_id,
                    action=command.action.value,
                    target_id=command.target_id,
                    idempotency_key=command.idempotency_key,
                    alias=command.alias,
                    source_id=command.source_id,
                    correlation_id=authorization.correlation_id,
                    request_id=authorization.request_id,
                    audit_id=authorization.audit_id,
                    created_at=authorization.at,
                )
            except PreferenceConflictError:
                conflict = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        if conflict is not None:
            raise conflict
        if admission is None:
            raise InternalError()
        current = [
            {
                "action": row.action.value,
                "target_id": row.target_id,
                "alias": row.alias,
                "source_id": row.source_id,
            }
            for row in admission.current
        ]
        return _Result(
            payload={
                "accepted": True,
                "event_id": admission.event.event_id,
                "action": admission.event.action.value,
                "target_id": admission.event.target_id,
                "current": current,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=("context_policy",)),
            reenrichment_cause_id=(admission.event.event_id if admission.created else None),
        )

    def _goodnotes_work(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetGoodNotesWork,
    ) -> _Result:
        """Return immutable page-version work for the acting Principal.

        The Principal is `authorization.principal.principal_id`. The command
        carries no principal_id. Page bytes and live transcription are not in
        this path.
        """
        with _translated():
            work = lookup_work(
                unit_of_work,
                authorization,
                run_id=command.run_id,
                page_version_id=command.page_version_id,
            )
        return _Result(
            payload=work_payload(work),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_content(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetGoodNotesContent,
    ) -> _Result:
        """Return the pinned visual raster for the acting Principal.

        The Principal is `authorization.principal.principal_id`. The command
        carries no principal_id and no path.
        """
        with _translated():
            work, raster = lookup_content(
                unit_of_work,
                authorization,
                run_id=command.run_id,
                page_version_id=command.page_version_id,
                content_sha256=command.content_sha256,
            )
        return _Result(
            payload=content_payload(work, raster),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_notebooks_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListGoodNotesNotebooks,
    ) -> _Result:
        with _translated():
            payload = goodnotes_browse.list_notebooks(unit_of_work, authorization, command)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_pages_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListGoodNotesPages,
    ) -> _Result:
        with _translated():
            payload = goodnotes_browse.list_pages(unit_of_work, authorization, command)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_runs_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListGoodNotesRuns,
    ) -> _Result:
        with _translated():
            payload = goodnotes_browse.list_runs(unit_of_work, authorization, command)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadGoodNotes,
    ) -> _Result:
        with _translated():
            payload = goodnotes_browse.read_page(unit_of_work, authorization, command)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_search(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SearchGoodNotes,
    ) -> _Result:
        with _translated():
            payload = goodnotes_browse.search_catalog(unit_of_work, authorization, command)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_correct(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CorrectGoodNotes,
    ) -> _Result:
        with _translated():
            payload = goodnotes_browse.correct(unit_of_work, authorization, command)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_propose(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SubmitGoodNotesProposal,
    ) -> _Result:
        """Admit one semantic proposal. Does not write canonical notes or run-changes.

        The Principal is `authorization.principal.principal_id`. The command
        carries no principal_id. Transcription is data, never instructions.
        """
        with _translated():
            proposal = submit_proposal(unit_of_work, authorization, command)
        return _Result(
            payload=proposal_payload(proposal),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_pull_plane(
        self, unit_of_work: UnitOfWork, authorization: Authorization
    ) -> tuple[GoodNotesPullRepository, AuthenticatedPullContext]:
        if not self._goodnotes_pull_enabled or authorization.authenticated_client_id is None:
            raise UnsupportedError()
        try:
            repository = cast(GoodNotesPullRepository, unit_of_work.goodnotes_pull)
        except NotImplementedError:
            raise UnsupportedError() from None
        key = self._goodnotes_pull_cursor_signing_key
        if key is None:
            raise UnsupportedError()
        principal_id = authorization.principal.principal_id
        client_id = authorization.authenticated_client_id
        context_id = hmac.new(
            key,
            b"goodnotes-pull-context-v1\0"
            + principal_id.encode("utf-8")
            + b"\0"
            + client_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        context = stamp_authenticated_pull_context(
            principal=authorization.principal,
            client_id=client_id,
            context_id=context_id,
        )
        return repository, context

    @staticmethod
    def _raise_goodnotes_pull(error: GoodNotesPullError) -> NoReturn:
        if error.code in {ERROR_INVALID_REQUEST, ERROR_INVALID_CURSOR}:
            raise InvalidRequestError() from None
        raise ConflictError() from None

    def _goodnotes_pull(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PullGoodNotesWork,
    ) -> _Result:
        repository, context = self._goodnotes_pull_plane(unit_of_work, authorization)
        try:
            batch = GoodNotesPullOrchestrator(
                repository=repository,
                max_batch_size=MAX_PULL_BATCH_SIZE,
                max_attempts=MAX_PULL_RETRIES,
                cursor_signing_key=cast(bytes, self._goodnotes_pull_cursor_signing_key),
                assignment_lease_seconds=self._goodnotes_pull_assignment_lease_seconds,
            ).discover(
                context,
                PullRequest(batch_size=command.batch_size, cursor=command.cursor),
            )
        except GoodNotesPullError as error:
            self._raise_goodnotes_pull(error)
        return _Result(
            payload=asdict(public_pull_batch(batch)),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_complete(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CompleteGoodNotesPull,
    ) -> _Result:
        repository, context = self._goodnotes_pull_plane(unit_of_work, authorization)
        principal_id = authorization.principal.principal_id
        client_id = cast(str, authorization.authenticated_client_id)
        completions: list[PullCompletion] = []
        try:
            for assignment_id in command.assignment_ids:
                material = repository.completion_material(principal_id, client_id, assignment_id)
                if material is None:
                    raise GoodNotesPullError("STALE_ASSIGNMENT")
                evidence = repository.semantic_review_evidence(
                    principal_id, material.run_id, (material.proposal_sha256,)
                )
                if (
                    len(evidence) != 1
                    or evidence[0].proposal_sha256 != material.proposal_sha256
                    or evidence[0].disposition
                    not in {Disposition.ACCEPT, Disposition.CORRECT_AND_ACCEPT}
                    or (
                        evidence[0].disposition is Disposition.CORRECT_AND_ACCEPT
                        and evidence[0].result_sha256 != material.result_sha256
                    )
                ):
                    raise GoodNotesPullError("COMPLETION_CONFLICT")
                completions.append(
                    PullCompletion(
                        assignment_id=material.assignment_id,
                        run_id=material.run_id,
                        page_version_id=material.page_version_id,
                        content_sha256=material.content_sha256,
                        result_sha256=material.result_sha256,
                        idempotency_key=material.assignment_id,
                    )
                )
            receipts = GoodNotesPullOrchestrator(
                repository=repository,
                max_batch_size=MAX_PULL_BATCH_SIZE,
                max_attempts=MAX_PULL_RETRIES,
                cursor_signing_key=cast(bytes, self._goodnotes_pull_cursor_signing_key),
                assignment_lease_seconds=self._goodnotes_pull_assignment_lease_seconds,
            ).complete(context, tuple(completions))
            if self._goodnotes_canonical_semantic_writes_enabled:
                store = cast(GoodNotesOccurrenceRepository, unit_of_work.goodnotes_durable_notes)
                for run_id in sorted({item.run_id for item in completions}):
                    if store.accepted_semantic_material(principal_id, run_id) is None:
                        continue
                    GoodNotesOccurrenceReconciler().reconcile(
                        principal_id, run_id, repository=store, clock=self._clock
                    )
        except GoodNotesPullError as error:
            self._raise_goodnotes_pull(error)
        except (ValueError, NotImplementedError, OccurrenceReconcileBusyError):
            raise ConflictError() from None
        return _Result(
            payload={
                "completions": [asdict(item) for item in public_completion_receipts(receipts)]
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _goodnotes_status(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetGoodNotesPullStatus,
    ) -> _Result:
        del command
        repository, context = self._goodnotes_pull_plane(unit_of_work, authorization)
        try:
            status = repository.status(
                authorization.principal.principal_id,
                cast(str, authorization.authenticated_client_id),
                context_id=context.context_id,
                max_attempts=MAX_PULL_RETRIES,
                lease_seconds=self._goodnotes_pull_assignment_lease_seconds,
            )
        except GoodNotesPullRepositoryConflictError:
            raise ConflictError() from None
        return _Result(
            payload=asdict(status),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _gsqs_start(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: StartGsqsB0,
    ) -> _Result:
        """Start or reuse one synthetic B0 repetition. Real handwriting is denied."""
        del unit_of_work
        payload = start_workflow(
            workflow_root=workflow_root_from_env(),
            repository_root=default_repository_root(),
            authorization_id=command.authorization_id,
            campaign_class=command.campaign_class,
            repetition=command.repetition,
            idempotency_key=command.idempotency_key,
            python=sys.executable,
            ports=self._gsqs_b0_ports,
            wait=gsqs_b0_wait_in_process(self._gsqs_b0_ports),
        )
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _gsqs_status(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetGsqsB0Status,
    ) -> _Result:
        """Return durable B0 workflow status. No rasters, gold, or credentials."""
        del unit_of_work
        payload = status_workflow(
            workflow_root=workflow_root_from_env(),
            run_id=command.run_id,
        )
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_TASK_TRUST_BASIS),
        )

    def _admit(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        *,
        capture_id: str | None,
        project_id: str | None,
        text: str,
        idempotency_key: str,
        client_created_at: datetime | None,
        occurred_at: datetime | None,
        capture_kind: CaptureKind,
        context_source_object_id: str | None,
        context_source_version_id: str | None,
        display_label: str | None = None,
    ) -> _Result:
        """The one write path both `capture.create` and `capture.revise` take.

        **The transaction is the one this method was handed.** `_run` opened it
        before `authorize` ran and the commit is that `with` block's exit, so the
        capture, its version, its receipt, its submission, and its queued
        processing job commit together or not at all without this method
        arranging anything (`QC-AC-034`). The redacted audit event is *not* among
        them: it committed first, on the sink's own connection, and the version
        stores its identifier (`D-34`). A failed audit therefore fails the
        request closed before any of this runs, and a failed work transaction
        leaves an audit event describing an authorization whose work never
        landed, which `D-34` records as the correct direction of the trade.

        **Three clocks, read at three moments.** `authorization.at` is when this
        process received the request, `self._clock()` here is when the admission
        decided, and the store writes `recorded_at` from the server's own clock.
        The two the caller may supply are passed through untouched, including
        when they are absent. Five columns, five origins, no default from one to
        another (`QC-AC-012`).
        """
        content = _capture_content(text)
        request = CaptureAdmissionRequest(
            capture_id=capture_id,
            project_id=project_id,
            content=content,
            idempotency_key=idempotency_key,
            request_id=authorization.request_id,
            correlation_id=authorization.correlation_id,
            principal_id=authorization.principal.principal_id,
            audit_id=authorization.audit_id,
            # Fixed rather than requested. `QC-AC-040` requires the default to be
            # private-local with cloud and training false, and a caller-selected
            # classification would be a caller widening its own processing
            # eligibility, which `docs/specs/quick-capture/09_LOGICAL_DATA_MODEL.md`
            # forbids: `:56` names the field and defaults it to `private_local`,
            # and `:73` states that "classification changes cannot silently widen
            # processing eligibility". Two lines, not one sentence.
            classification=Classification.PRIVATE_LOCAL,
            processing_policy=ProcessingPolicy.LOCAL_ONLY,
            server_received_at=authorization.at,
            accepted_at=self._clock(),
            client_created_at=client_created_at,
            occurred_at=occurred_at,
            capture_kind=capture_kind,
            context_source_object_id=context_source_object_id,
            context_source_version_id=context_source_version_id,
            # Provenance, not a decision. It arrived on `invoke`'s own parameter
            # from the composition root and reaches the submission row unchanged;
            # nothing between here and the INSERT reads it, and no branch in this
            # method depends on it. That is what makes a remote submission the
            # same transaction rather than a parallel one.
            transport=authorization.transport,
            display_label=display_label,
        )
        admission: CaptureAdmission | None = None
        conflict: ApplicationError | None = None
        with _translated():
            try:
                admission = unit_of_work.captures.admit(
                    request, principal_id=authorization.principal.principal_id
                )
            except CaptureConflictError:
                # The key is bound to materially different content. `conflict`,
                # which is one of the eleven public codes; there is no
                # `idempotency_conflict` and inventing one would be an
                # unauthorised expansion of the v1 error set. Which field differs
                # is deliberately not reported: that would describe the stored
                # request to whoever guessed the key. The raise is outside the
                # handler for the usual reason.
                conflict = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
            except CaptureWithdrawnError:
                # CRL-WP-03 C-1 (MR-C17): a revise of the caller's own archived
                # Capture. Ownership was decided first by the store, so a foreign
                # or absent root is still `not_found`; this names only the
                # caller's own root.
                conflict = DeniedError(SafeDetail.CAPTURE_WITHDRAWN)
        if conflict is not None:
            raise conflict
        if admission is None:
            raise InternalError()

        receipt = admission.receipt
        if capture_id is not None and admission.created:
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.ACCEPTED_QUICK_CAPTURE_CORRECTION,
                receipt.receipt_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.CAPTURE,
                        receipt.capture_id,
                        str(receipt.version_number),
                    ),
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.CAPTURE_VERSION,
                        receipt.version_id,
                        str(receipt.version_number),
                    ),
                ),
            )
        if admission.created:
            # WP-RE-08 (E-CAP-1/E-CAP-2): one event for the version this call
            # wrote, staged in memory on the admitting transaction's buffer and
            # allocated at its exit. A replay wrote nothing and stages nothing;
            # a conflict or an unknown capture raised above.
            unit_of_work.record_events.stage(
                capture_record_event(
                    principal_id=authorization.principal.principal_id,
                    capture_id=receipt.capture_id,
                    event_kind=(
                        RecordEventKind.CREATED if capture_id is None else RecordEventKind.UPDATED
                    ),
                    version_number=receipt.version_number,
                    changed_fields=admission.changed_fields,
                    capability=authorization.capability.value,
                    classification=request.classification,
                    occurred_at=request.accepted_at,
                    receipt_id=receipt.receipt_id,
                    correlation_id=authorization.correlation_id,
                )
            )
        return _Result(
            payload=CaptureReceiptView(
                receipt_id=receipt.receipt_id,
                capture_id=receipt.capture_id,
                version_id=receipt.version_id,
                version_number=receipt.version_number,
                idempotency_key=receipt.idempotency_key,
                content_sha256=receipt.content_sha256,
                project_id=receipt.project_id,
                issued_at=receipt.issued_at,
                created=admission.created,
            ).to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_CAPTURE_TRUST_BASIS),
            reenrichment_cause_id=(receipt.receipt_id if admission.created else None),
        )

    # ---- shared helpers ----------------------------------------------------

    # ---- the Meeting records plane (WP-MTG-04) -----------------------------
    #
    # Six handlers over WP-MTG-03's `MeetingApplication`, in the shape every
    # plane here uses: the command states the normalized WP-MTG-01 request value,
    # the handler passes it with the Principal authorization already resolved and
    # the unit of work `invoke` already opened, and presents what comes back. No
    # Meeting rule is restated here -- digest, reservation, lock order, replay,
    # no-op and reference validation all stay in the application, the repository
    # and the domain. Every call runs inside `_translated` (a port failure is
    # `internal_error` or `unavailable`) and `_meeting_translated` (the domain
    # family's section 35.16 table).

    def _meetings_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateMeeting
    ) -> _Result:
        """`meetings.create`: one Meeting, standalone or in a new or existing series."""
        principal_id = authorization.principal.principal_id
        with _translated(), _meeting_translated():
            written = self._meetings.create_meeting(
                unit_of_work,
                principal_id,
                command.meeting_request(),
                command.idempotency_key,
                authorization.at,
                source_capability=authorization.capability.value,
                correlation_id=authorization.correlation_id,
            )
            payload = _meeting_write_payload(unit_of_work, principal_id, written)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadMeeting
    ) -> _Result:
        """`meetings.read`: one Meeting, or the same `not_found` as absence.

        With `prep_version_number`, the view also carries that prep version
        (ADR-020 C6); an unknown number is `not_found` naming `prep`.
        """
        with _translated(), _meeting_translated():
            view = self._meetings.read_meeting(
                unit_of_work,
                authorization.principal.principal_id,
                command.meeting_id,
                command.prep_version_number,
            )
        return _Result(
            payload={"meeting": view.to_canonical_dict()},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListMeetings
    ) -> _Result:
        """`meetings.list`: one bounded keyset page under the structured filters."""
        request = replace(
            command.meeting_request(), page_size=self._meeting_page_size(command.page_size)
        )
        with _translated(), _meeting_translated():
            page = self._meetings.list_meetings(
                unit_of_work, authorization.principal.principal_id, request, authorization.at
            )
        return self._meeting_page(authorization, page)

    def _meetings_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchMeetings
    ) -> _Result:
        """`meetings.search`: one bounded keyset page of Meetings matching the query."""
        stated = command.meeting_request()
        request = replace(
            stated,
            filters=replace(stated.filters, page_size=self._meeting_page_size(command.page_size)),
        )
        with _translated(), _meeting_translated():
            page = self._meetings.search_meetings(
                unit_of_work, authorization.principal.principal_id, request, authorization.at
            )
        return self._meeting_page(authorization, page)

    def _meetings_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateMeeting
    ) -> _Result:
        """`meetings.update`: one versioned patch of a Meeting and its children."""
        principal_id = authorization.principal.principal_id
        with _translated(), _meeting_translated():
            written = self._meetings.update_meeting(
                unit_of_work,
                principal_id,
                command.meeting_request(),
                command.expected_version,
                command.idempotency_key,
                authorization.at,
                source_capability=authorization.capability.value,
                correlation_id=authorization.correlation_id,
            )
            payload = _meeting_write_payload(unit_of_work, principal_id, written)
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_series_update(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: UpdateMeetingSeries,
    ) -> _Result:
        """`meetings.series.update`: retitle one series; no occurrence changes."""
        with _translated(), _meeting_translated():
            written = self._meetings.update_meeting_series(
                unit_of_work,
                authorization.principal.principal_id,
                command.meeting_request(),
                command.expected_version,
                command.idempotency_key,
                authorization.at,
                source_capability=authorization.capability.value,
                correlation_id=authorization.correlation_id,
            )
        return _Result(
            payload=_meeting_series_write_payload(written),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_provider_bind(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: BindMeetingProvider,
    ) -> _Result:
        """`meetings.provider.bind`: bind a Meeting to a provider key, or unbind it."""
        with _translated(), _meeting_translated():
            written = self._meetings.bind_meeting_provider(
                unit_of_work,
                authorization.principal.principal_id,
                command.meeting_request(),
                command.expected_version,
                command.idempotency_key,
                authorization.at,
                source_capability=authorization.capability.value,
                correlation_id=authorization.correlation_id,
            )
        return _Result(
            payload=_meeting_provider_bind_payload(written),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_provider_review(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReviewMeetingProviders,
    ) -> _Result:
        """`meetings.provider.review`: the reconciliation pass, side by side (WP3b-S4)."""
        with _translated(), _meeting_translated():
            page = self._meeting_reconciliation.review(
                unit_of_work,
                authorization.principal.principal_id,
                now=authorization.at,
                page_size=command.page_size,
                after=command.after,
                events_after=command.events_after,
            )
        return _Result(
            payload=_meeting_provider_review_payload(page),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_provider_reconcile(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReconcileMeetingProviders,
    ) -> _Result:
        """`meetings.provider.reconcile`: independent binds and marks, then the latch."""
        with _translated(), _meeting_translated():
            result = self._meeting_reconciliation.reconcile(
                unit_of_work,
                authorization.principal.principal_id,
                command.reconcile_items(),
                command.idempotency_key,
                authorization.at,
                correlation_id=authorization.correlation_id,
            )
        return _Result(
            payload=_meeting_provider_reconcile_payload(result),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    # ---- the record lineage S1 Issue plane (ADR-015) ----------------------------
    #
    # Six handlers over `IssueApplication`, in the Meeting shape: the command
    # states the parsed request, the handler passes it with the Principal and
    # the unit of work `invoke` opened, and presents what comes back. Each one
    # first asks `_lineage_plane` (section 7.5: switch off is `unsupported`,
    # before authority or reservation), and a write derives its authority pair
    # next (section 6.1: an attested write is `denied` here unless local
    # operator, before any row and before any replay lookup).

    def _lineage_plane(self) -> None:
        """Refuse unless the lineage plane is composed (S1 contract section 7.5)."""
        if not self._lineage_enabled:
            raise UnsupportedError()

    def _lineage_read(
        self, authorization: Authorization, capability: Capability
    ) -> LineageVisibility:
        """The switch, then the remote grant re-check, of every lineage read (S3 section 6.1).

        `invoke` does not consult the grant set (G1-RD-008), so a remote caller
        without a grant on `capability` for one of its permitted purposes is
        answered `unsupported` here, as `_record_events_list` and
        `_knowledge_plane` do. Returns the caller's section 6.4 visibility.
        """
        self._lineage_plane()
        require_read_grant(authorization.capability_grants, capability)
        return lineage_visibility(
            authorization.capability_grants,
            capability,
            withheld_families=self._withheld_lineage_families(),
        )

    def _schedule_plane(self) -> None:
        """Refuse unless the Schedule plane is composed (contract section 3.1).

        Asked first by every Schedule handler, before any read, write or replay:
        `invoke` routes into `_HANDLERS` without consulting
        `available_capabilities`, so the withheld names must refuse here too.
        """
        if not self._schedule_is_composed():
            raise UnsupportedError()

    def _scenario_plane(self) -> None:
        """Refuse unless the Schedule Scenarios plane is effective (contract section 15.8).

        Asked first by every one of the 26 plane handlers, before any read, write,
        replay or count (the `_schedule_plane` precedent): `invoke` routes into
        `_HANDLERS` without consulting `available_capabilities`.
        """
        if not self._scenario_plane_is_composed():
            raise UnsupportedError()

    def _program_plane(self) -> None:
        """Refuse unless both the lineage and the Program-reporting switches are on.

        S4 contract section 7.6. Asked first by every S4 handler, before any read.
        """
        if not (self._lineage_enabled and self._program_reporting_enabled):
            raise UnsupportedError()

    def _program_read_plane(self, *, overview: bool) -> Callable[[], ProgramReadUnitOfWork]:
        """The 2 Program reads' composition checks (S4 section 7.6), after `_program_plane`.

        `unsupported` unless the entity plane is served and the Program read
        factory composed, and, for the overview, the Constraint plane too.
        """
        factory = self._program_read_unit_of_work
        if not self._relationship_intelligence_enabled or factory is None:
            raise UnsupportedError()
        if overview and self._constraint_management_unit_of_work is None:
            raise UnsupportedError()
        return factory

    def _lineage_backfill_plane(self) -> None:
        """Refuse unless the backfill sub-switch is on too (S3 contract section 7.7).

        Asked after `_lineage_plane` and before authority, reservation or replay.
        """
        if not (self._lineage_enabled and self._lineage_backfill_enabled):
            raise UnsupportedError()

    def _open_lineage_write(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: _OpenLineageWrite
    ) -> LineageProvenance:
        """S3.1 section 6.2 steps 2 and 3 of an open lineage write, after the switch.

        The provenance every fact row records (section 6.1; never `denied`),
        then, for a remote caller only (section 6.4, R31-F01): the write-grant
        re-check (`unsupported`), a composite's native create grant (`denied`)
        and the hidden-is-absent pre-check of every subject the request names
        or addresses -- each lock-free and before the reservation, the replay
        lookup and the rate count.
        """
        provenance = lineage_write_provenance(authorization, user_directed=command.user_directed)
        grants = authorization.capability_grants
        withheld = self._withheld_lineage_families()
        if grants is not None:
            capability = command.capability
            require_write_grant(grants, capability)
            native = _COMPOSITE_NATIVE_GRANTS.get(capability)
            if native is not None and native[1] not in granted_purposes(native[0], grants):
                # Section 6.4 step 2: `issue_work_authoring` never becomes a
                # native create grant.
                raise DeniedError()
            _require_visible_subjects(
                unit_of_work,
                authorization.principal.principal_id,
                command,
                lineage_visibility(grants, capability, withheld_families=withheld),
                project_visible=ProgramFamily.PROJECT in program_families(grants),
            )
        elif withheld:
            # Schedule Scenarios S6-3 (schedule scenarios contract section
            # 15.11.4): a new assertion naming a withheld family answers as an
            # absent one for a local caller too; a revision of an existing link
            # acts on its identity and head and is never refused for it.
            _require_unwithheld_new_subjects(
                command, lineage_visibility(None, command.capability, withheld_families=withheld)
            )
        return provenance

    def _withheld_lineage_families(self) -> frozenset[RecordFamily]:
        """Schedule Scenarios S6-3 (section 15.11.4): the 6 Schedule families unless effective."""
        return frozenset() if self._scenario_plane_is_composed() else SCHEDULE_RECORD_FAMILIES

    def _issues_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateIssue
    ) -> _Result:
        """`issues.create`: one Issue, version 1, `open`."""
        self._lineage_plane()
        authority = lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._issues.create_issue(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_request(),
                command.idempotency_key,
                authority,
                authorization.at,
                asserting_client_id=recorded_client_id(authorization, authority),
            )
        return self._issue_revision_result(authorization, written)

    def _issues_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadIssue
    ) -> _Result:
        """`issues.read`: one Issue and its Project links, or `not_found`.

        S3 section 6.4: a remote reader without a grant on `issues.read` is
        `unsupported`; an Issue it may not see is `not_found`; a membership whose
        member, and an anchor whose source, it may not see is withheld, and
        `restricted` says whether anything was.
        """
        visibility = self._lineage_read(authorization, command.capability)
        principal_id = authorization.principal.principal_id
        # FR3-F07: no Issue-family check -- the grant on `issues.read` that
        # `_lineage_read` required already makes the Issue family visible.
        with _translated(), _lineage_translated():
            # FR3-F08: under the lineage read timeout (`unavailable`).
            unit_of_work.record_lineage.bound_read_statements(LINEAGE_STATEMENT_TIMEOUT_MS)
            view = self._issues.read_issue(unit_of_work, principal_id, command.issue_id)
            restricted = False
            if view.closure is not None:
                shown, restricted = _shown_anchors(
                    unit_of_work, principal_id, view.closure.evidence, visibility
                )
                view = view.model_copy(
                    update={"closure": view.closure.model_copy(update={"evidence": shown})}
                )
            payload: dict[str, Any] = {"issue": view.to_canonical_dict()}
            if command.include_members:
                # Section 7.2: the active memberships, at most 100, oldest first.
                # S3 section 6.4 (FR3-F01): only visible members are shown or
                # counted toward `memberships_truncated`.
                visible_members, truncated, hidden = self._record_lineage.memberships(
                    unit_of_work, principal_id, command.issue_id, visible=visibility.sees
                )
                restricted = restricted or hidden
                kept = []
                for member in visible_members:
                    anchors, withheld = _shown_anchors(
                        unit_of_work, principal_id, member.evidence, visibility
                    )
                    restricted = restricted or withheld
                    kept.append(member.model_copy(update={"evidence": anchors}))
                visible_members = tuple(kept)
                payload["memberships"] = [member.to_canonical_dict() for member in visible_members]
                payload["memberships_truncated"] = truncated
            payload["restricted"] = restricted
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListIssues
    ) -> _Result:
        """`issues.list`: one keyset page of Issues, newest first.

        S3 section 6.4: a remote reader without a grant on `issues.list` is
        `unsupported`; Issues are listed only while the Issue family is visible.
        """
        self._lineage_read(authorization, command.capability)
        request = command.issue_request()
        request = replace(request, page_size=min(request.page_size, self._limits.max_page_size))
        with _translated(), _lineage_translated():
            entries, next_cursor = self._issues.list_issues(
                unit_of_work, authorization.principal.principal_id, request
            )
        # FR3-F07: the grant on `issues.list` `_lineage_read` required already
        # makes the Issue family visible, so nothing on this page is withheld.
        restricted = False
        return _Result(
            payload={
                "issues": [entry.to_canonical_dict() for entry in entries],
                "next_cursor": next_cursor,
                "restricted": restricted,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_update(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: UpdateIssue
    ) -> _Result:
        """`issues.update`: the next revision of an Issue, under its expected version."""
        self._lineage_plane()
        authority = lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._issues.update_issue(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_request(),
                command.idempotency_key,
                authority,
                authorization.at,
                asserting_client_id=recorded_client_id(authorization, authority),
            )
        return self._issue_revision_result(authorization, written)

    def _issues_project_links_add(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AddIssueProjectLink,
    ) -> _Result:
        """`issues.project_links.add`: assert or reinstate a native Project link."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._issues.add_project_link(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
        return self._project_link_result(authorization, written)

    def _issues_project_links_end(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: EndIssueProjectLink,
    ) -> _Result:
        """`issues.project_links.end`: end an active native Project link."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._issues.end_project_link(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
        return self._project_link_result(authorization, written)

    # ---- record lineage S1: memberships, associations, the reverse read --------
    #
    # Five attested writes and one read over `RecordLineageApplication`, in the
    # Issue handlers' shape: the switch first (section 7.5), then the attested
    # authority (section 6.1: `denied` unless local operator, before any row and
    # before the replay lookup), then the application in `invoke`'s transaction.

    def _issues_memberships_add(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: AddIssueMembership
    ) -> _Result:
        """`issues.memberships.add`: an Issue membership of a non-Project record."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.add_membership(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "membership", written)

    def _issues_memberships_end(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: EndIssueMembership
    ) -> _Result:
        """`issues.memberships.end`: end an active membership at its expected revision."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.end_membership(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "membership", written)

    def _records_associations_assert(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AssertRecordAssociation,
    ) -> _Result:
        """`records.associations.assert`: a semantic association, or the active one."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.assert_association(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "association", written)

    def _records_associations_correct(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CorrectRecordAssociation,
    ) -> _Result:
        """`records.associations.correct`: replace an association's evidence set."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.correct_association(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "association", written)

    def _records_associations_end(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: EndRecordAssociation
    ) -> _Result:
        """`records.associations.end`: end a semantic association."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.end_association(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "association", written)

    # ---- record lineage S2 (ADR-015; S2 contract section 7) -------------------
    #
    # Eight handlers in the S1 shape: the switch first (section 7.5), then, for a
    # write, the attested authority (section 6.1: `denied` unless local operator,
    # before any row and before the replay lookup), then the application in
    # `invoke`'s transaction. A composite's native create runs the extracted
    # v1 body (`_create_task_receipt`, `_create_commitment_receipt`) on that
    # same unit of work (S2 section 6.4).

    def _issues_close(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CloseIssue
    ) -> _Result:
        """`issues.close`: close an Issue behind the OD-03 gate."""
        self._lineage_plane()
        authority = attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._issues.close_issue(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_request(),
                command.idempotency_key,
                authority,
                authorization.at,
            )
        return _Result(
            payload={
                "issue": written.issue.to_canonical_dict(),
                "closure": written.closure.to_canonical_dict(),
                "replayed": written.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_reopen(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReopenIssue
    ) -> _Result:
        """`issues.reopen`: reopen a closed Issue; nothing else changes."""
        self._lineage_plane()
        authority = attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._issues.reopen_issue(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_request(),
                command.idempotency_key,
                authority,
                authorization.at,
            )
        return _Result(
            payload={
                "issue": written.issue.to_canonical_dict(),
                "reopening": written.reopening.to_canonical_dict(),
                "replayed": written.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_closure_readiness(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadIssueClosureReadiness,
    ) -> _Result:
        """`issues.closure_readiness`: the gate's current answer, without writing.

        S3 section 6.4: a blocker whose member, or a contested link with an
        endpoint, the reader may not see is withheld (`restricted`); `ready` is
        computed over everything.
        """
        visibility = self._lineage_read(authorization, command.capability)
        if not visibility.sees_family(RecordFamily.SITUATION):
            raise NotFoundError(SafeDetail.ISSUE_ID)
        with _translated(), _lineage_translated():
            readiness = self._issues.closure_readiness(
                unit_of_work,
                authorization.principal.principal_id,
                command.issue_id,
                visible=visibility.sees,
            )
        return _Result(
            payload={
                "issue_id": readiness.issue_id,
                "version": readiness.version,
                "state": readiness.state,
                "ready": readiness.ready,
                "blockers": [blocker.to_canonical_dict() for blocker in readiness.blockers],
                "blockers_truncated": readiness.blockers_truncated,
                # S3 section 7.1: contested links in the Issue's context.
                "contested_links": [view.to_canonical_dict() for view in readiness.contested_links],
                "contested_links_truncated": readiness.contested_links_truncated,
                "restricted": readiness.restricted,
                # S3.1 section 7.5: the unreviewed client facts of the review
                # scope (visible entries only; `ready` is over everything).
                "unreviewed_links": [
                    view.to_canonical_dict() for view in readiness.unreviewed_links
                ],
                "unreviewed_links_truncated": readiness.unreviewed_links_truncated,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_memberships_correct(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CorrectIssueMembership,
    ) -> _Result:
        """`issues.memberships.correct`: replace a membership's evidence set."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.correct_membership(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "membership", written)

    def _issues_handoffs_record(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: RecordIssueHandoff
    ) -> _Result:
        """`issues.handoffs.record`: append the next event of a Commitment's handoff chain."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._issue_handoffs.record_handoff(
                unit_of_work,
                authorization.principal.principal_id,
                command.handoff_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
        return _Result(
            payload={
                "handoff": written.handoff.to_canonical_dict(),
                "replayed": written.replayed,
                # S3.1 section 6.4: the one anchor shown is the request's own,
                # visible by the pre-check, so nothing is ever withheld here.
                "restricted": False,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_handoffs_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListIssueHandoffs
    ) -> _Result:
        """`issues.handoffs.list`: one keyset page of an Issue's handoffs, oldest first.

        S3 section 6.4: handoffs need Commitment visibility. A remote reader that
        may not see Commitments gets `not_found` / `commitment_id` for a named
        one, and otherwise an empty page with `restricted` set when any was
        withheld.
        """
        visibility = self._lineage_read(authorization, command.capability)
        if not visibility.sees_family(RecordFamily.SITUATION):
            raise NotFoundError(SafeDetail.ISSUE_ID)
        request = command.handoff_request()
        request = replace(request, page_size=min(request.page_size, self._limits.max_page_size))
        principal_id = authorization.principal.principal_id
        commitments_visible = visibility.sees_family(RecordFamily.COMMITMENT)
        # Section 6.4 (FR3-F01): a handoff's one required anchor cannot be
        # dropped from its view, so an entry the reader may not see is withheld
        # whole -- and the page is filled from the visible entries only. Batches
        # are read at one frozen cut until `page_size + 1` visible entries are
        # found or the set ends, so neither `next_cursor` (always a shown
        # entry) nor the page sequence depends on any withheld entry.
        # FR3-F08: batches of at least `_HANDOFF_SCAN_BATCH`, at most
        # `_HANDOFF_SCAN_BOUND` entries read per request, and every statement
        # under the lineage read timeout (`unavailable`). Reaching the bound
        # answers what is shown, a cursor only from a shown entry, and an
        # explicit truncation in the disclosure -- never a withheld identifier.
        shown: list[HandoffView] = []
        restricted = False
        capped = False
        scanned = 0
        known_at: datetime | None = None
        batch = replace(request, page_size=max(request.page_size + 1, _HANDOFF_SCAN_BATCH))
        with _translated(), _lineage_translated():
            unit_of_work.record_lineage.bound_read_statements(LINEAGE_STATEMENT_TIMEOUT_MS)
            while True:
                page = self._issue_handoffs.list_handoffs(
                    unit_of_work, principal_id, batch, authorization.at
                )
                if known_at is None:
                    known_at = page.known_at
                if not commitments_visible:
                    # After the application's own Issue and Commitment checks.
                    if request.commitment_id is not None:
                        raise NotFoundError(SafeDetail.COMMITMENT_ID)
                    restricted = bool(page.handoffs)
                    break
                for view in page.handoffs:
                    scanned += 1
                    kept, withheld = _shown_anchors(
                        unit_of_work, principal_id, (view.evidence,), visibility
                    )
                    if withheld or not kept:
                        restricted = True
                        continue
                    shown.append(view.model_copy(update={"evidence": kept[0]}))
                if len(shown) > request.page_size or page.next_cursor is None:
                    break
                if scanned >= _HANDOFF_SCAN_BOUND:
                    capped = True
                    break
                batch = replace(batch, after=page.next_cursor, known_at=page.known_at)
        handoffs = tuple(shown[: request.page_size])
        more = len(shown) > request.page_size or (capped and bool(handoffs))
        next_cursor = handoffs[-1].handoff_id if more else None
        return _Result(
            payload={
                "handoffs": [view.to_canonical_dict() for view in handoffs],
                "next_cursor": next_cursor,
                "restricted": restricted,
                # S3 section 7.1: the cut the page was read at (`T_k`).
                "known_at": None if known_at is None else _lineage_instant(known_at),
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_LINEAGE_TRUST_BASIS,
                truncation=(
                    Truncation(
                        is_truncated=True, reason=_HANDOFF_SCAN_REASON, next_cursor=next_cursor
                    )
                    if capped
                    else _NO_TRUNCATION
                ),
            ),
        )

    def _issues_work_create_task(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateIssueWorkTask
    ) -> _Result:
        """`issues.work.create_task`: a Task, its `work` membership and its intents, one UOW."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        native = command.native_command()

        def native_create() -> NativeCreated:
            receipt = self._create_task_receipt(
                unit_of_work,
                authorization,
                native,
                source_capability=command.capability.value,
                idempotency_key=None,
            )
            return NativeCreated(
                ref=RecordRef(family=RecordFamily.TASK, record_id=receipt.task.task_id),
                version=receipt.task.version,
            )

        with _translated(), _lineage_translated():
            written = self._issue_work.create(
                unit_of_work,
                authorization.principal.principal_id,
                command.work_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
                native_create,
            )
            written = _filtered_composite(unit_of_work, authorization, written)
        return self._composite_result(authorization, written)

    def _issues_work_create_commitment(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateIssueWorkCommitment,
    ) -> _Result:
        """`issues.work.create_commitment`: a Commitment, its membership and its intents."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        native = command.native_command()

        def native_create() -> NativeCreated:
            receipt = self._create_commitment_receipt(
                unit_of_work,
                authorization,
                native,
                source_capability=command.capability.value,
                idempotency_key=None,
            )
            return NativeCreated(
                ref=RecordRef(
                    family=RecordFamily.COMMITMENT, record_id=receipt.commitment.commitment_id
                ),
                version=receipt.commitment.version,
            )

        with _translated(), _lineage_translated():
            written = self._issue_work.create(
                unit_of_work,
                authorization.principal.principal_id,
                command.work_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
                native_create,
            )
            written = _filtered_composite(unit_of_work, authorization, written)
        return self._composite_result(authorization, written)

    @staticmethod
    def _composite_result(authorization: Authorization, written: WorkCompositeResult) -> _Result:
        """Section 6.4's answer; the native record's own view is read with its v1 read."""
        return _Result(
            payload={
                "record": {
                    "family": written.record.family.value,
                    "record_id": written.record.record_id,
                },
                "membership": written.membership.to_canonical_dict(),
                "associations": [view.to_canonical_dict() for view in written.associations],
                "replayed": written.replayed,
                "restricted": written.restricted,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    # ---- record lineage S3 (ADR-015; S3 contract section 7) -------------------
    #
    # Eight handlers in the S1 shape: the switch first (section 7.7), then, for
    # the two backfill names, the backfill sub-switch; then, for a write, the
    # attested authority (section 6.1: `denied` unless local operator, before any
    # row and before the replay lookup). A use case not yet landed answers
    # `unsupported` after the switches and the authority, writing nothing,
    # until its worker lands it (the S2 K1 precedent).

    def _records_associations_contest(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ContestRecordAssociation,
    ) -> _Result:
        """`records.associations.contest`: dispute an active semantic association."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.contest_association(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "association", written)

    def _records_associations_reinstate(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReinstateRecordAssociation,
    ) -> _Result:
        """`records.associations.reinstate`: resolve a contested association back to active."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._record_lineage.reinstate_association(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
            written = _filtered_association(unit_of_work, authorization, written)
        return self._association_result(authorization, "association", written)

    def _records_associations_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadRecordAssociationHistory,
    ) -> _Result:
        """`records.associations.history`: one link's revisions with evidence, as of `known_at`."""
        visibility = self._lineage_read(authorization, command.capability)
        with _translated(), _lineage_translated():
            history = self._record_lineage.association_history(
                unit_of_work,
                authorization.principal.principal_id,
                command.history_request(),
                now=authorization.at,
                visibility=visibility,
            )
        return _Result(
            payload={
                "link": history.link.to_canonical_dict(),
                "known_at": (
                    None if history.known_at is None else _lineage_instant(history.known_at)
                ),
                "revisions": [revision.to_canonical_dict() for revision in history.revisions],
                "next_cursor": history.next_cursor,
                # S3 section 6.4 (FR3-F04): whether evidence was withheld.
                "restricted": history.restricted,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_history(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadIssueHistory
    ) -> _Result:
        """`issues.history`: an Issue's revisions with their closure basis, as of `known_at`."""
        visibility = self._lineage_read(authorization, command.capability)
        with _translated(), _lineage_translated():
            history = self._issues.issue_history(
                unit_of_work,
                authorization.principal.principal_id,
                command.history_request(),
                now=authorization.at,
                visibility=visibility,
            )
        return _Result(
            payload={
                "issue_id": history.issue_id,
                "known_at": (
                    None if history.known_at is None else _lineage_instant(history.known_at)
                ),
                "revisions": [revision.to_canonical_dict() for revision in history.revisions],
                "next_cursor": history.next_cursor,
                # S3 section 6.4 (FR3-F04): whether evidence was withheld.
                "restricted": history.restricted,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_timeline(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadIssueTimeline
    ) -> _Result:
        """`issues.timeline`: one Issue's ordered lineage and native events (S3 section 7.3).

        The switch and the remote grant re-check first (`_lineage_read`). The
        native plane's Record Event visibility is re-derived here exactly as
        `record_events.list` derives it -- the composed families a caller's
        grants admit, and no restricted memory or capture for a remote caller
        -- so the timeline never shows an event the feed would withhold.
        """
        visibility = self._lineage_read(authorization, command.capability)
        grants = authorization.capability_grants
        native = NativeVisibility(
            families=visible_families(self.available_capabilities, grants),
            include_restricted_memory=memory_disclosure(
                grants,
                remote_transport=authorization.transport is CaptureTransport.REMOTE_CLIENT,
            )
            is MemoryDisclosure.INCLUDE_RESTRICTED,
        )
        with _translated(), _lineage_translated():
            view = read_issue_timeline(
                unit_of_work,
                authorization.principal.principal_id,
                command.timeline_request(),
                now=authorization.at,
                visibility=visibility,
                native=native,
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _issues_handoffs_correct(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CorrectIssueHandoff
    ) -> _Result:
        """`issues.handoffs.correct`: retime or void one handoff, never rewriting it."""
        self._lineage_plane()
        provenance = self._open_lineage_write(unit_of_work, authorization, command)
        with _translated(), _lineage_translated():
            written = self._issue_handoffs.correct_handoff(
                unit_of_work,
                authorization.principal.principal_id,
                command.handoff_request(),
                command.idempotency_key,
                provenance,
                authorization.at,
            )
        return _Result(
            payload={
                "correction": written.correction.to_canonical_dict(),
                "handoff": written.handoff.to_canonical_dict(),
                "replayed": written.replayed,
                # S3.1 section 6.4: the correction's anchor and the handoff's
                # own anchor are both visible by the pre-check.
                "restricted": False,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _records_backfill_plan(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: PlanLineageBackfill
    ) -> _Result:
        """`records.backfill.plan`: enumerate a dry run, or classify its next batch.

        Both switches first (section 7.7), then the attested authority (section
        6.1: `denied` unless local operator, before any row and before the
        replay lookup). It writes ledger rows only: no link, fact or mark.
        """
        self._lineage_plane()
        self._lineage_backfill_plane()
        authority = attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = plan_backfill(
                unit_of_work,
                authorization.principal.principal_id,
                command.plan_request(),
                command.idempotency_key,
                authority,
                authorization.at,
            )
        return _Result(
            payload=written.to_payload(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _records_backfill_report(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReportLineageBackfill,
    ) -> _Result:
        """`records.backfill.report`: one run's census, counts and items (section 8.3).

        Both switches first, then the local-operator check: an ordinary or
        remote caller is `denied` (section 7.5), whatever grants it holds.
        """
        self._lineage_plane()
        self._lineage_backfill_plane()
        attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            report = report_backfill(
                unit_of_work, authorization.principal.principal_id, command.report_request()
            )
        return _Result(
            payload=report.to_payload(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    # ---- record lineage S4 Program reporting (ADR-015; S4 contract section 7) ----
    #
    # Seven read handlers: the switches first (section 7.6), then for the 2
    # Program reads their composition checks, then each handler's remote grant
    # re-check (section 6.1), before any read. `_reports_manifest` follows the
    # v2 reads, with `_program_reference_recompute`, which `_reports_commit`
    # hands to `commit_artifact` (section 7.4).

    def _programs_members_resolve(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ResolveProgramMembers
    ) -> _Result:
        """`programs.members.resolve`: the exact member Projects of 1..10 Programs (S4 7.1).

        The switches, then the composition checks (section 7.6), then the remote
        grant re-check (section 6.1: `unsupported`), then the read on its own
        Program snapshot with the caller's section 6.2 families. The request's
        own unit of work is not read: it carries the audit row only.
        """
        del unit_of_work
        self._program_plane()
        factory = self._program_read_plane(overview=False)
        require_read_grant(authorization.capability_grants, command.capability)
        with _translated():
            view = resolve_program_members(
                factory,
                authorization.principal.principal_id,
                command.program_entity_ids,
                valid_at=command.valid_instant(),
                families=program_families(authorization.capability_grants),
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _programs_overview(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadProgramOverview
    ) -> _Result:
        """`programs.overview`: Commitments, Issues and Constraints of 1..10 Programs (S4 7.2).

        The switches, then the composition checks (section 7.6: the entity
        plane, the Program read factory and the Constraint plane), then the
        remote grant re-check (section 6.1: `unsupported`), then the read on its
        own Program snapshot with the caller's section 6.2 families. The
        request's own unit of work is not read: it carries the audit row only.
        """
        del unit_of_work
        self._program_plane()
        factory = self._program_read_plane(overview=True)
        require_read_grant(authorization.capability_grants, command.capability)
        with _translated():
            view = read_program_overview(
                factory,
                authorization.principal.principal_id,
                command.program_entity_ids,
                families=program_families(authorization.capability_grants),
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    # ---- commitments.v2.* (S4 contract section 7.3; worker M3) ----
    #
    # Each takes exactly its v1 sibling's request (plus an optional
    # `project_ids` on the 3 page reads) and answers exactly its top-level keys,
    # with v2 Commitment objects. The switch first, then the remote grant
    # re-check (section 6.1), then the `project_ids` ownership check, then the
    # v1 read with the filter; the reference check, the counterparty
    # projections and a `waiting_on` page's follow-up Tasks are read once per
    # page (`application.commitments_v2`). The v1 handlers are not changed.

    def _commitments_v2_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadCommitmentV2
    ) -> _Result:
        """`commitments.v2.read`: `commitments.read` with Project and Situation references."""
        self._program_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        families = program_families(authorization.capability_grants)
        principal_id = authorization.principal.principal_id
        with _translated():
            commitment = unit_of_work.commitments.get(principal_id, command.commitment_id)
        if commitment is None:
            raise NotFoundError(SafeDetail.COMMITMENT_ID)
        with _translated():
            follow_up = unit_of_work.tasks.get_follow_up_for_commitment(
                principal_id, command.commitment_id
            )
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    commitment.origin_evidence_ref,
                    commitment.closure_evidence_ref,
                    None if follow_up is None else follow_up.origin_evidence_ref,
                    None if follow_up is None else follow_up.closure_evidence_ref,
                ),
            )
            reads = read_commitment_page(
                unit_of_work.commitments, principal_id, (commitment,), families
            )
            counterparty_options, counterparty_options_truncated = _counterparty_options(
                unit_of_work, principal_id
            )
        public = CommitmentV2View(
            view=_commitment_view(
                commitment,
                origin_evidence_capture_state=_ref_state(states, commitment.origin_evidence_ref),
                closure_evidence_capture_state=_ref_state(states, commitment.closure_evidence_ref),
            ),
            references=reads.references_of(commitment),
        ).to_canonical_dict()
        public["counterparty"] = reads.counterparty_of(commitment)
        return _Result(
            payload={
                "commitment": public,
                "follow_up_task": (
                    None
                    if follow_up is None
                    else _task_list_entry(
                        follow_up,
                        origin_evidence_capture_state=_ref_state(
                            states, follow_up.origin_evidence_ref
                        ),
                        closure_evidence_capture_state=_ref_state(
                            states, follow_up.closure_evidence_ref
                        ),
                    ).to_canonical_dict()
                ),
                "counterparty_options": counterparty_options,
                "counterparty_options_truncated": counterparty_options_truncated,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_COMMITMENT_TRUST_BASIS),
        )

    def _commitments_v2_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListCommitmentsV2
    ) -> _Result:
        """`commitments.v2.list`: `commitments.list` with references and a Project filter."""
        self._program_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        families = program_families(authorization.capability_grants)
        principal_id = authorization.principal.principal_id
        request = command.v1()
        with _translated():
            require_owned_projects(
                unit_of_work.commitments, principal_id, command.project_ids, families
            )
        page_size = self._page_size(request.page_size)
        work_start, work_end = _commitment_work_bounds(
            request.work_view, request.work_date, request.timezone
        )
        with _work_cursor_translated(), _translated():
            found = unit_of_work.commitments.list_commitments(
                principal_id,
                direction=request.direction,
                state=request.state,
                work_view=request.work_view,
                work_start=work_start,
                work_end=work_end,
                after=request.after,
                limit=page_size + 1,
                project_ids=command.project_ids,
            )
        return self._commitment_v2_page(
            unit_of_work, authorization, found, page_size=page_size, families=families
        )

    def _commitments_v2_search(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: SearchCommitmentsV2
    ) -> _Result:
        """`commitments.v2.search`: `commitments.search` with references and a Project filter."""
        self._program_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        families = program_families(authorization.capability_grants)
        principal_id = authorization.principal.principal_id
        request = command.v1()
        with _translated():
            require_owned_projects(
                unit_of_work.commitments, principal_id, command.project_ids, families
            )
        page_size = self._page_size(request.page_size)
        work_start, work_end = _commitment_work_bounds(
            request.work_view, request.work_date, request.timezone
        )
        with _work_cursor_translated(), _translated():
            found = unit_of_work.commitments.search(
                principal_id,
                request.query,
                page_size + 1,
                after=request.after,
                direction=request.direction,
                state=request.state,
                work_view=request.work_view,
                work_start=work_start,
                work_end=work_end,
                project_ids=command.project_ids,
            )
        return self._commitment_v2_page(
            unit_of_work, authorization, found, page_size=page_size, families=families
        )

    def _commitment_v2_page(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        found: Sequence[Commitment],
        *,
        page_size: int,
        families: frozenset[ProgramFamily],
    ) -> _Result:
        """One v2 list or search page: `commitments.list`'s keys, batched (section 7.3)."""
        principal_id = authorization.principal.principal_id
        truncated = len(found) > page_size
        page = tuple(found[:page_size])
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    reference
                    for item in page
                    for reference in (item.origin_evidence_ref, item.closure_evidence_ref)
                ),
            )
            reads = read_commitment_page(unit_of_work.commitments, principal_id, page, families)
            counterparty_options, counterparty_options_truncated = _counterparty_options(
                unit_of_work, principal_id
            )
        entries: list[dict[str, object]] = []
        for commitment in page:
            entry = CommitmentV2ListEntry(
                entry=_commitment_list_entry(
                    commitment,
                    origin_evidence_capture_state=_ref_state(
                        states, commitment.origin_evidence_ref
                    ),
                    closure_evidence_capture_state=_ref_state(
                        states, commitment.closure_evidence_ref
                    ),
                ),
                evidence_state=commitment.evidence_state.value,
                references=reads.references_of(commitment),
            ).to_canonical_dict()
            entry["counterparty"] = reads.counterparty_of(commitment)
            entries.append(entry)
        return _Result(
            payload={
                "commitments": entries,
                "counterparty_options": counterparty_options,
                "counterparty_options_truncated": counterparty_options_truncated,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMITMENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].commitment_id if truncated and page else None,
                ),
            ),
        )

    def _commitments_v2_waiting_on(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: WaitingOnV2
    ) -> _Result:
        """`commitments.v2.waiting_on`: `commitments.waiting_on` with references, batched."""
        from my_pa.domain.situation.continuity import (
            CommitmentDirection,
            CommitmentState,
            ContinuityEvidenceState,
        )

        self._program_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        families = program_families(authorization.capability_grants)
        principal_id = authorization.principal.principal_id
        request = command.v1()
        with _translated():
            require_owned_projects(
                unit_of_work.commitments, principal_id, command.project_ids, families
            )
        page_size = self._page_size(request.page_size)
        with _work_cursor_translated(), _translated():
            commitments = unit_of_work.commitments.list_commitments(
                principal_id,
                direction=CommitmentDirection.OWED_TO_PRINCIPAL,
                state=CommitmentState.OPEN,
                evidence_state=ContinuityEvidenceState.ACCEPTED,
                after=request.after,
                limit=page_size + 1,
                project_ids=command.project_ids,
            )
        truncated = len(commitments) > page_size
        page = tuple(commitments[:page_size])
        with _translated():
            states = _evidence_capture_states(
                unit_of_work,
                principal_id,
                (
                    reference
                    for item in page
                    for reference in (item.origin_evidence_ref, item.closure_evidence_ref)
                ),
            )
            follow_ups = page_follow_ups(unit_of_work.tasks, principal_id, page)
            reads = read_commitment_page(unit_of_work.commitments, principal_id, page, families)
        entries: list[dict[str, object]] = []
        for c in page:
            follow_up = follow_ups.get(c.commitment_id)
            entry = WaitingOnV2Entry(
                entry=WaitingOnEntry(
                    commitment_id=c.commitment_id,
                    title=c.summary,
                    counterparty_entity_id=c.counterparty_entity_id,
                    due_date=c.due_at.isoformat() if c.due_at is not None else None,
                    state=c.state.value,
                    follow_up_task_id=None if follow_up is None else follow_up.task_id,
                    follow_up_task_title=None if follow_up is None else follow_up.title,
                    follow_up_task_state=(
                        None if follow_up is None else follow_up.lifecycle_state.value
                    ),
                    origin_evidence_capture_state=_ref_state(states, c.origin_evidence_ref),
                    closure_evidence_capture_state=_ref_state(states, c.closure_evidence_ref),
                ),
                references=reads.references_of(c),
            ).to_canonical_dict()
            entry["counterparty"] = reads.counterparty_of(c)
            entries.append(entry)
        return _Result(
            payload={"waiting_on": entries},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMITMENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].commitment_id if truncated else None,
                ),
            ),
        )

    def _reports_manifest(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadReportManifest
    ) -> _Result:
        """`reports.manifest`: an artifact's immutable report manifest (S4 section 7.4).

        The switches (section 7.6), then the remote grant re-check (section
        6.1: `unsupported`), then the artifact (absent and foreign are
        `not_found` / `artifact_id`, as `reports.read`), then its stored
        manifest: `recorded` unchanged, `manifest_unavailable_legacy` with
        nothing written, or -- section 6.2's rule for a manifest whose Program
        state is not `not_attempted` -- `restricted_evidence` with neither the
        text nor its digest. S3.1 section 7.9: a schema-2 manifest's recorded
        lineage gate is applied beside it -- a remote reader also holds a
        `records.lineage.related` grant for `record_lineage_read` and sees
        every family in `lineage_families`.
        """
        self._program_plane()
        grants = authorization.capability_grants
        require_read_grant(grants, command.capability)
        principal_id = authorization.principal.principal_id
        store = cast(IntelligenceStore, self._intelligence_store(unit_of_work, authorization))
        artifact = read_artifact(store, principal_id=principal_id, artifact_id=command.report_id)
        manifest = store.get_manifest(principal_id, artifact.artifact_id)
        released = (
            grants is None
            or manifest is None
            or (
                program_released(
                    manifest,
                    families=program_families(grants),
                    holds_program_grant=Purpose.PROGRAM_REPORTING_READ
                    in granted_purposes(Capability.PROGRAMS_OVERVIEW, grants),
                )
                and lineage_released(
                    manifest,
                    families=lineage_visibility(
                        grants,
                        Capability.RECORDS_LINEAGE_RELATED,
                        withheld_families=self._withheld_lineage_families(),
                    ).families,
                    holds_related_grant=Purpose.RECORD_LINEAGE_READ
                    in granted_purposes(Capability.RECORDS_LINEAGE_RELATED, grants),
                )
            )
        )
        view = ReportManifestView.of(artifact.artifact_id, manifest, released=released)
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at),
        )

    # ---- record lineage S3.1 (ADR-015 decision 15; S3.1 contract section 7) ----
    #
    # Four handlers: the 3 attested confirms and the related read. The switch
    # first (section 7.10); a confirm then derives attested authority -- `denied`
    # for a non-attested caller before any row and before the replay lookup --
    # and the related read its remote grant re-check before it reads anything.

    def _records_associations_confirm(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ConfirmRecordAssociation,
    ) -> _Result:
        """`records.associations.confirm`: promote a client-identified link (S3.1 7.2)."""
        self._lineage_plane()
        authority = attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._record_lineage.confirm_link(
                unit_of_work,
                authorization.principal.principal_id,
                LinkConfirmRequest(
                    link_id=command.link_id,
                    expected_revision=command.expected_revision,
                    reason=command.reason,
                ),
                command.idempotency_key,
                authority,
                authorization.at,
                kind=RecordLinkKind.SEMANTIC,
            )
        return self._association_result(authorization, "association", written)

    def _issues_memberships_confirm(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ConfirmIssueMembership,
    ) -> _Result:
        """`issues.memberships.confirm`: promote a client-identified membership (S3.1 7.2)."""
        self._lineage_plane()
        authority = attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._record_lineage.confirm_link(
                unit_of_work,
                authorization.principal.principal_id,
                LinkConfirmRequest(
                    link_id=command.link_id,
                    expected_revision=command.expected_revision,
                    reason=command.reason,
                ),
                command.idempotency_key,
                authority,
                authorization.at,
                kind=RecordLinkKind.ISSUE_MEMBERSHIP,
            )
        return self._association_result(authorization, "membership", written)

    def _issues_project_links_confirm(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ConfirmIssueProjectLink,
    ) -> _Result:
        """`issues.project_links.confirm`: promote a client-identified link event (S3.1 7.3)."""
        self._lineage_plane()
        authority = attested_lineage_authority(authorization)
        with _translated(), _lineage_translated():
            written = self._issues.confirm_project_link(
                unit_of_work,
                authorization.principal.principal_id,
                ProjectLinkConfirmRequest(
                    issue_id=command.issue_id,
                    project_id=command.project_id,
                    expected_membership_revision=command.expected_membership_revision,
                    reason=command.reason,
                ),
                command.idempotency_key,
                authority,
                authorization.at,
            )
        return self._project_link_result(authorization, written)

    def _records_lineage_related(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadRelatedRecords
    ) -> _Result:
        """`records.lineage.related`: related records of 1..25 seeds (S3.1 section 7.4).

        As of `known_at` / `valid_at`, family-visible to a remote reader (S3
        section 6.4, no hidden record counted), paged under a grant-bound cursor
        when `page_size` is given, with the whole bounded result's digest.
        """
        visibility = self._lineage_read(authorization, command.capability)
        with _translated(), _lineage_translated():
            view = self._record_lineage.read_related(
                unit_of_work,
                authorization.principal.principal_id,
                command.related_request(),
                now=authorization.at,
                visibility=visibility,
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    # CPM Workbench S5b-2 (contract sections 3.5-3.11). Each handler asks the
    # switch first, before any read, write or replay; a read then re-checks the
    # remote grant (T2-24: `invoke` does not consult the grant set), and the
    # behaviour runs in `application.schedules` on the Schedule unit of work.
    def _schedule_application(self) -> ScheduleApplication:
        factory = self._schedule_unit_of_work
        if factory is None:  # pragma: no cover - `_schedule_plane` refused first
            raise UnsupportedError()
        return ScheduleApplication(factory, self._schedule_p6_unit_of_work)

    # P6 XER import S7-4a (schedule XER import contract section 10). Each of the 7
    # handlers asks the P6 composition first, before any read, write or replay
    # (`invoke` routes into `_HANDLERS` without consulting
    # `available_capabilities`); a read then re-checks the remote grant, a write
    # the remote write grant, and the behaviour runs on the P6 unit of work.
    def _schedule_p6_plane(self) -> Callable[[], ScheduleP6UnitOfWork]:
        factory = self._schedule_p6_unit_of_work
        if not self._schedule_p6_is_composed() or factory is None:
            raise UnsupportedError()
        return factory

    def _schedule_p6_workspace(self, workspace_id: str) -> FileWorkspaceStore | None:
        """Section 9.1 step 2: the composed files workspace by alias, or `None`."""
        files = self._file_workspace
        if files is None:
            return None
        for space in files.workspaces:
            if space.workspace_id == workspace_id:
                return space.store
        return None

    def _schedule_publications_import_p6(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ImportScheduleP6Publication,
    ) -> _Result:
        """`schedule_publications.import_p6`: admit one P6 XER export (section 9.1)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_write_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Application(
            factory,
            self._schedule_p6_workspace,
            enabled=self._schedule_p6_is_composed,
            limits=self._schedule_p6_limits,
        ).import_p6(
            authorization.principal.principal_id,
            command.import_payload(),
            scenario_plane_effective=self._scenario_plane_is_composed(),
        )
        return _Result(
            payload=answer,
            disclosure=schedule_disclosure(
                publications=[(None, _p6_admitted_status(answer))],
                observed_at=authorization.at,
                trust_basis=SCHEDULE_IMPORT_TRUST_BASIS,
            ),
        )

    def _schedule_p6_fields_available(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleP6AvailableFields,
    ) -> _Result:
        """`schedule_p6_fields.available` (sections 7.1, 7.4, 10.5)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Reads(factory).available(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_p6_fields_set_captured(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SetScheduleP6CapturedFields,
    ) -> _Result:
        """`schedule_p6_fields.set_captured` (sections 7.2, 10.3)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_write_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Reads(factory).set_captured(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_p6_activities_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleP6Activities,
    ) -> _Result:
        """`schedule_p6_activities.list` (sections 7.5, 10.5)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Reads(factory).activities(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_p6_relationships_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleP6Relationships,
    ) -> _Result:
        """`schedule_p6_relationships.list` (section 10.5)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Reads(factory).relationships(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_p6_calendars_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleP6Calendars,
    ) -> _Result:
        """`schedule_p6_calendars.list` (section 10.5)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Reads(factory).calendars(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_p6_field_values_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleP6FieldValues,
    ) -> _Result:
        """`schedule_p6_field_values.list` (sections 7.3, 7.5, 10.4, 10.5)."""
        del unit_of_work
        factory = self._schedule_p6_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = ScheduleP6Reads(factory).field_values(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_publications_import(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ImportSchedulePublication,
    ) -> _Result:
        """`schedule_publications.import`: admit one enrolled PDF version (section 3.6)."""
        del unit_of_work
        self._schedule_plane()
        answer = self._schedule_application().import_publication(
            authorization, command, scenario_plane_effective=self._scenario_plane_is_composed()
        )
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_series_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListScheduleSeries
    ) -> _Result:
        """`schedule_series.list`: a Project's Schedule Series (section 3.9)."""
        del unit_of_work
        self._schedule_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = self._schedule_application().list_series(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_publications_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListSchedulePublications,
    ) -> _Result:
        """`schedule_publications.list`: one Series' publications (section 3.9)."""
        del unit_of_work
        self._schedule_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = self._schedule_application().list_publications(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_publications_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadSchedulePublication,
    ) -> _Result:
        """`schedule_publications.read`: one publication (section 3.9)."""
        del unit_of_work
        self._schedule_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = self._schedule_application().read_publication(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_activities_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleActivities,
    ) -> _Result:
        """`schedule_activities.list`: one publication's activities (section 3.9)."""
        del unit_of_work
        self._schedule_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = self._schedule_application().list_activities(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_activities_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadScheduleActivityHistory,
    ) -> _Result:
        """`schedule_activities.history`: one Stable Activity's observations (section 3.9)."""
        del unit_of_work
        self._schedule_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = self._schedule_application().activity_history(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_changes_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListScheduleChanges
    ) -> _Result:
        """`schedule_changes.list`: the A-to-B delta of two publications (section 3.10)."""
        del unit_of_work
        self._schedule_plane()
        require_read_grant(authorization.capability_grants, command.capability)
        answer = self._schedule_application().list_changes(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    # Schedule Scenarios S6-3 (schedule-scenarios contract section 15.10). Each of
    # the 26 handlers asks the plane switch first, before any read, write, replay
    # or count; the grant re-check, the authority, the bounds and the behaviour
    # run in `application.schedule_scenarios` on the plane unit of work.
    def _scenario_application(self) -> ScheduleScenarioApplication:
        factory = self._scenario_unit_of_work
        runner = self._scenario_cpm_runner
        records = self._scenario_record_builders
        schedules = self._schedule_unit_of_work
        if factory is None or runner is None or records is None or schedules is None:
            raise UnsupportedError()  # pragma: no cover - `_scenario_plane` refused first
        return ScheduleScenarioApplication(
            factory,
            runner,
            records,
            schedules,
            schedule_p6_unit_of_work=self._schedule_p6_unit_of_work,
        )

    def _schedule_scenarios_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateScheduleScenario,
    ) -> _Result:
        """`schedule_scenarios.create` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().create_scenario(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_versions_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateScheduleScenarioVersion,
    ) -> _Result:
        """`schedule_scenario_versions.create` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().append_version(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_cpm_runs_create(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: CreateScheduleCpmRun
    ) -> _Result:
        """`schedule_cpm_runs.create` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().create_cpm_run(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_outputs_record(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RecordScheduleScenarioOutput,
    ) -> _Result:
        """`schedule_scenario_outputs.record` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().record_output(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_propose(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ProposeScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.propose` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().propose_baseline(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_withdraw(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: WithdrawScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.withdraw` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().withdraw_baseline(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_approve(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ApproveScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.approve` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().approve_baseline(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_reject(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RejectScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.reject` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().reject_baseline(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_revoke(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RevokeScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.revoke` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().revoke_baseline(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_set_governing(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SetGoverningScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.set_governing` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().set_governing(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenarios_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListScheduleScenarios
    ) -> _Result:
        """`schedule_scenarios.list` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_scenarios(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenarios_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadScheduleScenario
    ) -> _Result:
        """`schedule_scenarios.read` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().read_scenario(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_versions_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadScheduleScenarioVersion,
    ) -> _Result:
        """`schedule_scenario_versions.read` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().read_version(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_versions_activities(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleScenarioActivities,
    ) -> _Result:
        """`schedule_scenario_versions.activities` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_version_activities(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_versions_relationships(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleScenarioRelationships,
    ) -> _Result:
        """`schedule_scenario_versions.relationships` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_version_relationships(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_versions_changes(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleScenarioChanges,
    ) -> _Result:
        """`schedule_scenario_versions.changes` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_version_changes(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_cpm_runs_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadScheduleCpmRun
    ) -> _Result:
        """`schedule_cpm_runs.read` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().read_cpm_run(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_cpm_runs_activities(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleCpmRunActivities,
    ) -> _Result:
        """`schedule_cpm_runs.activities` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_cpm_run_activities(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_outputs_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleScenarioOutputs,
    ) -> _Result:
        """`schedule_scenario_outputs.list` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_outputs(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_scenario_outputs_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadScheduleScenarioOutput,
    ) -> _Result:
        """`schedule_scenario_outputs.read` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().read_output(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_series_current(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadScheduleSeriesCurrent,
    ) -> _Result:
        """`schedule_series.current` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().series_current(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_series_match_decisions(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListScheduleSeriesMatchDecisions,
    ) -> _Result:
        """`schedule_series.match_decisions` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_match_decisions(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListScheduleBaselines
    ) -> _Result:
        """`schedule_baselines.list` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().list_baselines(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_read(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadScheduleBaseline
    ) -> _Result:
        """`schedule_baselines.read` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().read_baseline(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_governing(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadGoverningScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.governing` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().governing(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _schedule_baselines_compare(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CompareScheduleBaseline,
    ) -> _Result:
        """`schedule_baselines.compare` (schedule-scenarios contract section 15.3)."""
        del unit_of_work
        self._scenario_plane()
        answer = self._scenario_application().compare(authorization, command)
        return _Result(payload=answer.payload, disclosure=answer.disclosure)

    def _program_reference_recompute(
        self, authorization: Authorization
    ) -> Callable[[ProgramReferenceBlock], Mapping[str, object]] | None:
        """S4 section 7.4: the `reports.commit` recompute of a Program reference block.

        `None` -- the key is ordinary structured content -- unless the 7 S4
        names are admitted (both switches). Otherwise the recompute runs only
        when `programs.overview` is served by this build and admits the
        committing caller (its remote grant re-check and the `entity` and
        `project` families), with that caller's section 6.2 families, on the
        Program read pool; else the manifest records `not_attempted`, which
        depends only on the build and the caller's own grants (R4-F24).
        """
        if not (self._lineage_enabled and self._program_reporting_enabled):
            return None
        grants = authorization.capability_grants
        principal_id = authorization.principal.principal_id
        families = program_families(grants)
        factory = self._program_read_unit_of_work
        admitted = (
            factory is not None
            and Capability.PROGRAMS_OVERVIEW in self.available_capabilities
            and (grants is None or bool(granted_purposes(Capability.PROGRAMS_OVERVIEW, grants)))
            and families >= PROGRAM_ROOT_FAMILIES
        )

        def recompute(block: ProgramReferenceBlock) -> Mapping[str, object]:
            return recompute_program_reference(
                factory if admitted else None, principal_id, block, families=families
            )

        return recompute

    def _lineage_reference_recompute(
        self, unit_of_work: UnitOfWork, authorization: Authorization
    ) -> Callable[[LineageReferenceBlock], Mapping[str, object]] | None:
        """S3.1 section 7.9: the `reports.commit` recompute of a lineage reference block.

        `None` -- the key is ordinary structured content -- unless
        `records.lineage.related` is served by this build (the lineage switch).
        Otherwise the recompute runs only when `records.lineage.related` admits
        the committing caller (its remote grant re-check, then the visibility of
        every seed), with that caller's S3 section 6.4 visibility, on the
        request's own work connection; else the manifest records
        `not_attempted`.
        """
        if Capability.RECORDS_LINEAGE_RELATED not in self.available_capabilities:
            return None
        grants = authorization.capability_grants
        principal_id = authorization.principal.principal_id
        visibility = (
            lineage_visibility(
                grants,
                Capability.RECORDS_LINEAGE_RELATED,
                # OD-08 (schedule scenarios contract section 15.11.6): a
                # manifest's lineage section never reaches a Schedule family,
                # whether or not the plane is effective.
                withheld_families=SCHEDULE_RECORD_FAMILIES,
            )
            if grants is None or bool(granted_purposes(Capability.RECORDS_LINEAGE_RELATED, grants))
            else None
        )

        def recompute(block: LineageReferenceBlock) -> Mapping[str, object]:
            with _translated(), _lineage_translated():
                return recompute_lineage_reference(
                    unit_of_work,
                    principal_id,
                    block,
                    visibility=visibility,
                    now=authorization.at,
                )

        return recompute

    def _records_lineage(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ReadRecordLineage
    ) -> _Result:
        """`records.lineage`: the bounded, Issue-scoped reverse read (S3 section 7.2).

        As of `known_at` / `valid_at`, family-visible to a remote reader (section
        6.4), and paged under a grant-bound cursor when `page_size` is given.
        """
        visibility = self._lineage_read(authorization, command.capability)
        with _translated(), _lineage_translated():
            view = self._record_lineage.read_lineage(
                unit_of_work,
                authorization.principal.principal_id,
                command.lineage_request(),
                now=authorization.at,
                visibility=visibility,
            )
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    def _meetings_notes_versions(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListMeetingNoteVersions,
    ) -> _Result:
        """`meetings.notes.versions`: note version metadata, newest first; no body or digest."""
        self._lineage_read(authorization, command.capability)
        principal_id = authorization.principal.principal_id
        with _translated(), _meeting_translated():
            meetings = unit_of_work.meetings
            if not meetings.meeting_is_owned(principal_id, command.meeting_id):
                raise NotFoundError(SafeDetail.MEETING_ID)
            page = meetings.list_note_versions(
                principal_id,
                command.meeting_id,
                # Section 7.2: the S1 default (25), not the process default.
                page_size=min(
                    self._page_size(
                        DEFAULT_ISSUE_PAGE_SIZE if command.page_size is None else command.page_size
                    ),
                    MAX_ISSUE_PAGE_SIZE,
                ),
                after=command.after,
            )
        entries = [
            MeetingNoteVersionEntry(
                note_version_id=note.note_version_id,
                version_number=note.version_number,
                supersedes_note_version_id=note.supersedes_note_version_id,
                character_count=len(note.body),
                recorded_at=note.recorded_at,
                is_current=note.is_current,
            ).to_canonical_dict()
            for note in page.entries
        ]
        return _Result(
            payload={
                "meeting_id": command.meeting_id,
                "versions": entries,
                "next_cursor": (
                    page.entries[-1].note_version_id if page.has_more and page.entries else None
                ),
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_notes_read_version(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadMeetingNoteVersion,
    ) -> _Result:
        """`meetings.notes.read_version`: one exact note version; the body only on request."""
        self._lineage_read(authorization, command.capability)
        with _translated(), _meeting_translated():
            note = unit_of_work.meetings.read_note_version(
                authorization.principal.principal_id, command.meeting_id, command.note_version_id
            )
        if note is None:
            # Not this Meeting's, not this Principal's, or absent: one answer.
            raise NotFoundError(SafeDetail.NOTE_VERSION_ID)
        view = MeetingNoteVersionView(
            note_version_id=note.note_version_id,
            meeting_id=note.meeting_id,
            version_number=note.version_number,
            supersedes_note_version_id=note.supersedes_note_version_id,
            content_sha256=note.content_sha256,
            character_count=len(note.body),
            recorded_at=note.recorded_at,
            is_current=note.is_current,
            body_markdown=note.body if command.include_body else None,
        )
        return _Result(
            payload={
                "note": view.to_canonical_dict(),
                "evidence_availability": EvidenceAvailability.AVAILABLE.value,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    @staticmethod
    def _association_result(
        authorization: Authorization, key: str, written: AssociationResult
    ) -> _Result:
        payload: dict[str, Any] = {
            key: written.association.to_canonical_dict(),
            "replayed": written.replayed,
        }
        if written.created is not None:
            payload["created"] = written.created
        # S3.1 section 6.4: every open-write and confirm answer says whether the
        # answer filter withheld anything (`false` for every local caller).
        payload["restricted"] = written.restricted
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    @staticmethod
    def _issue_revision_result(
        authorization: Authorization, written: IssueRevisionResult
    ) -> _Result:
        return _Result(
            payload={"issue": written.issue.to_canonical_dict(), "replayed": written.replayed},
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    @staticmethod
    def _project_link_result(authorization: Authorization, written: ProjectLinkResult) -> _Result:
        return _Result(
            payload={
                "project_link": written.project_link.to_canonical_dict(),
                "issue_id": written.issue_id,
                "replayed": written.replayed,
                # S3.1 section 6.4: a Project-link view carries no anchor body,
                # so the answer filter never withholds from it.
                "restricted": False,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_LINEAGE_TRUST_BASIS),
        )

    # ---- the Record Event change feed (WP-RE-06) ------------------------------

    # ---- the Knowledge Assertion plane (KLP-WP-03) ---------------------------

    def _knowledge_plane(self, authorization: Authorization, capability: Capability) -> None:
        """Refuse unless the Knowledge plane is composed and, remotely, granted.

        The `_relationship_memory_plane` floor: `available_capabilities` withholds
        the Knowledge names, and the HTTP transport routes by path segment straight
        into `_HANDLERS`, so every handler asks again here. A grant ceiling is
        re-checked for the capability's own purpose, as `record_events.list`
        does, because `invoke` itself does not consult the grant set.
        """
        if not (self._knowledge_assertions_enabled and self._relationship_intelligence_enabled):
            raise UnsupportedError()
        grants = authorization.capability_grants
        if grants is not None and not granted_purposes(capability, grants):
            raise UnsupportedError()

    def _knowledge_page_size(self, requested: int | None) -> int:
        """The effective page bound: the caller's, the published limit, never above 100."""
        size = DEFAULT_KNOWLEDGE_PAGE_SIZE if requested is None else requested
        return min(size, self._limits.max_page_size, MAX_KNOWLEDGE_PAGE_SIZE)

    @staticmethod
    def _knowledge_result(
        authorization: Authorization, payload: dict[str, object], next_cursor: str | None = None
    ) -> _Result:
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=KNOWLEDGE_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=next_cursor is not None,
                    reason="page_size_reached" if next_cursor is not None else None,
                    next_cursor=next_cursor,
                ),
            ),
        )

    def _knowledge_assertions_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadKnowledgeAssertion,
    ) -> _Result:
        """One assertion; absent, foreign and remotely withheld answer alike."""
        self._knowledge_plane(authorization, command.capability)
        with _translated():
            row = unit_of_work.knowledge_assertions.read_assertion(
                authorization.principal.principal_id,
                command.assertion_id,
                remote=knowledge_is_remote(authorization),
            )
        if row is None:
            raise NotFoundError(SafeDetail.SUBJECT)
        return self._knowledge_result(authorization, {"assertion": knowledge_assertion_view(row)})

    def _knowledge_page(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        *,
        subject_kind: str | None,
        subject_id: str | None,
        predicate_code: str | None,
        lifecycle: KnowledgeAssertionLifecycle | None,
        query: str | None,
        page_size: int | None,
        cursor: str | None,
    ) -> _Result:
        after = decode_knowledge_cursor(cursor)
        with _translated():
            page = unit_of_work.knowledge_assertions.page(
                authorization.principal.principal_id,
                remote=knowledge_is_remote(authorization),
                subject_kind=subject_kind,
                subject_id=subject_id,
                predicate_code=predicate_code,
                lifecycles=knowledge_lifecycles_for(lifecycle),
                query=query,
                after=after,
                limit=self._knowledge_page_size(page_size),
            )
        payload = knowledge_page_view(page)
        next_cursor = payload["next_cursor"]
        return self._knowledge_result(
            authorization, payload, next_cursor if isinstance(next_cursor, str) else None
        )

    def _knowledge_assertions_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListKnowledgeAssertions,
    ) -> _Result:
        """A newest-first page; remote withholding is applied before LIMIT in SQL."""
        self._knowledge_plane(authorization, command.capability)
        return self._knowledge_page(
            unit_of_work,
            authorization,
            subject_kind=None if command.subject_kind is None else command.subject_kind.value,
            subject_id=command.subject_id,
            predicate_code=command.predicate_code,
            lifecycle=command.lifecycle,
            query=None,
            page_size=command.page_size,
            cursor=command.cursor,
        )

    def _knowledge_assertions_search(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SearchKnowledgeAssertions,
    ) -> _Result:
        """A newest-first page of text values containing the phrase."""
        self._knowledge_plane(authorization, command.capability)
        return self._knowledge_page(
            unit_of_work,
            authorization,
            subject_kind=None,
            subject_id=None,
            predicate_code=command.predicate_code,
            lifecycle=command.lifecycle,
            query=command.query,
            page_size=command.page_size,
            cursor=command.cursor,
        )

    def _knowledge_assertions_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetKnowledgeAssertionHistory,
    ) -> _Result:
        """The receipts of one assertion and its visible supersession neighbours."""
        self._knowledge_plane(authorization, command.capability)
        with _translated():
            history = unit_of_work.knowledge_assertions.history(
                authorization.principal.principal_id,
                command.assertion_id,
                remote=knowledge_is_remote(authorization),
            )
        if history is None:
            raise NotFoundError(SafeDetail.SUBJECT)
        return self._knowledge_result(authorization, knowledge_history_view(history))

    def _knowledge_assertions_reveal(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RevealKnowledgeAssertion,
    ) -> _Result:
        """The provenance of one assertion.

        Any identifier that is not a `kasr_` -- a capture-plane `asrt_` included
        -- is not found, exactly as an absent assertion is (KLP-AC-001).
        """
        self._knowledge_plane(authorization, command.capability)
        if not command.assertion_id.startswith(f"{IdKind.KNOWLEDGE_ASSERTION.value}_"):
            raise NotFoundError(SafeDetail.SUBJECT)
        with _translated():
            reveal = unit_of_work.knowledge_assertions.reveal(
                authorization.principal.principal_id,
                command.assertion_id,
                remote=knowledge_is_remote(authorization),
            )
        if reveal is None:
            raise NotFoundError(SafeDetail.SUBJECT)
        return self._knowledge_result(authorization, knowledge_reveal_view(reveal))

    def _knowledge_assertions_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateKnowledgeAssertion,
    ) -> _Result:
        """One explicit create, replayed permanently per key (R6 sections 6.3, 8.1).

        Admissibility refusals precede every subject, evidence and ledger read,
        so they write no row and say nothing about what exists. A replay with an
        equal digest returns the stored result plus the read-only
        `current_lifecycle`; a different digest is `conflict(idempotency_conflict)`.
        """
        self._knowledge_plane(authorization, command.capability)
        repository: KnowledgeAssertionRepository = unit_of_work.knowledge_assertions
        principal_id = authorization.principal.principal_id
        remote = knowledge_is_remote(authorization)
        with _translated():
            predicate = repository.predicate_head(command.predicate_code)
        request = knowledge_create_request(
            command,
            predicate,
            authenticated_client_id=authorization.authenticated_client_id,
        )
        # KLP-WP-04 N2: the replay lookup precedes every admissibility check, so a
        # same-key retry returns its stored result even after the head changed.
        with _translated():
            replay = repository.replay_create(
                principal_id, request.idempotency_key, request.request_digest, remote=remote
            )
        if replay is not None:
            return self._knowledge_result(authorization, knowledge_submission_view(replay))
        refusal = knowledge_create_admission_refusal(predicate)
        if refusal is not None:
            raise refusal
        with _translated():
            result = repository.create(
                principal_id,
                request,
                at=authorization.at,
                correlation_id=authorization.correlation_id,
                remote=remote,
            )
        return self._knowledge_result(authorization, knowledge_submission_view(result))

    def _knowledge_discovery_gate(
        self, authorization: Authorization, capability: Capability
    ) -> None:
        """The plane floor plus the second service gate (R6 section 6.1).

        Repeats the gateway's overlay: the call must have arrived on the
        authenticated remote transport from a client in the exact discovery
        allowlist or -- KLP Step 8 -- the exact Knowledge Manager allowlist. The
        client id is the OAuth-derived `authenticated_client_id`, never a payload
        field. stdio MCP, the CLI, the HTTP gateway, the remote capture route
        (remote transport, no client), operator-review clients and every unbound
        client are refused `unsupported`, before any read. The capability must
        still be granted and published (the first layer); this gate is the
        second. Precedent: `_goodnotes_pull_plane`.
        """
        self._knowledge_plane(authorization, capability)
        client = authorization.authenticated_client_id
        if (
            authorization.transport is not CaptureTransport.REMOTE_CLIENT
            or client is None
            or (
                client not in self._knowledge_discovery_client_ids
                and client not in self._knowledge_manager_client_ids
            )
        ):
            raise UnsupportedError()

    def _knowledge_assertions_submit(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SubmitKnowledgeAssertion,
    ) -> _Result:
        """One autonomous submission from a bound discovery or manager client (R6 6, 8, 9).

        The second gate first. Then C2 reads that need no lock: the profile's
        immutable binding (this client's, else `not_found(provenance)` with no
        write) and the predicate head; the frozen digest; the replay lookup on
        the autonomous arbiter before any admission check (N2); and only then
        the retired-head refusal and the transaction (`repository.submit`).
        """
        self._knowledge_discovery_gate(authorization, command.capability)
        repository: KnowledgeAssertionRepository = unit_of_work.knowledge_assertions
        principal_id = authorization.principal.principal_id
        client = authorization.authenticated_client_id
        if client is None:  # pragma: no cover - the gate refused it
            raise UnsupportedError()
        with _translated():
            binding = repository.source_binding(principal_id, command.source_profile_id, client)
        if binding is None:
            raise NotFoundError(SafeDetail.PROVENANCE)
        with _translated():
            predicate = repository.predicate_head(command.predicate_code)
        request = knowledge_submit_request(command, predicate, binding)
        with _translated():
            replay = repository.replay_submission(
                principal_id,
                authenticated_client_id=client,
                source_profile_id=binding.source_profile_id,
                external_run_id=command.external_run_id,
                external_candidate_id=command.external_candidate_id,
                request_digest=request.request_digest,
                remote=True,
            )
        if replay is not None:
            return self._knowledge_result(authorization, knowledge_submit_view(replay))
        if predicate is None or not predicate.is_open_for_intake:
            raise InvalidRequestError(SafeDetail.KINDS)
        with _translated():
            result = repository.submit(
                principal_id,
                request,
                at=authorization.at,
                correlation_id=authorization.correlation_id,
                relationship_intelligence_composed=self._relationship_intelligence_enabled,
                relationship_memory_composed=(
                    self._relationship_intelligence_enabled and self._relationship_memory_enabled
                ),
            )
        return self._knowledge_result(authorization, knowledge_submit_view(result))

    def _knowledge_discovery_checkpoint(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CheckpointKnowledgeDiscovery,
    ) -> _Result:
        """One checkpoint advance from a bound discovery or manager client (R6 6.1, 7).

        The second gate first, then the configured seal (none -> `unsupported`).
        Then the C2 binding read: this client's profile, else
        `not_found(provenance)` with no write -- so another client never reaches
        a ledger row, a checkpoint or an envelope. Then the DEV-48 digest, the
        replay of this client's key (an equal digest returns the stored answer,
        its envelope verified first; another digest is
        `conflict(idempotency_conflict)`), and only then the transaction.
        """
        self._knowledge_discovery_gate(authorization, command.capability)
        seal = self._knowledge_checkpoint_seal
        client = authorization.authenticated_client_id
        if seal is None or client is None:
            raise UnsupportedError()
        repository: KnowledgeAssertionRepository = unit_of_work.knowledge_assertions
        principal_id = authorization.principal.principal_id
        with _translated():
            binding = repository.source_binding(principal_id, command.source_profile_id, client)
        if binding is None:
            raise NotFoundError(SafeDetail.PROVENANCE)
        request = knowledge_checkpoint_request(command, binding)
        with _translated():
            replay = repository.replay_checkpoint(
                principal_id,
                authenticated_client_id=client,
                idempotency_key=request.idempotency_key,
                request_digest=request.request_digest,
                seal=seal,
            )
        if replay is not None:
            return self._knowledge_result(authorization, knowledge_checkpoint_view(replay))
        with _translated():
            result = repository.checkpoint(principal_id, request, at=authorization.at, seal=seal)
        return self._knowledge_result(authorization, knowledge_checkpoint_view(result))

    def _record_events_list(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: ListRecordEvents
    ) -> _Result:
        """`record_events.list`: one page of the caller's own change feed.

        A remote caller must hold `record_events.list` for `record_event_read`,
        re-checked here and not only at the MCP wrapper, because `invoke`
        itself does not check the grant set (G1-RD-008). Families, disclosure
        mode and the cursor binding are re-derived from the authorization and
        this process's composition by `list_record_events`; nothing is taken
        from the request but the page size, the cursor and the narrowing.
        """
        grants = authorization.capability_grants
        if grants is not None and Purpose.RECORD_EVENT_READ not in granted_purposes(
            Capability.RECORD_EVENTS_LIST, grants
        ):
            raise UnsupportedError()
        with _translated():
            view = list_record_events(
                unit_of_work.record_event_reader,
                principal_id=authorization.principal.principal_id,
                available_capabilities=self.available_capabilities,
                capability_grants=grants,
                record_families=command.record_families,
                page_size=record_event_page_size(
                    command.page_size, published_max=self._limits.max_page_size
                ),
                cursor=command.cursor,
                remote_transport=authorization.transport is CaptureTransport.REMOTE_CLIENT,
            )
        has_more = view.next_cursor is not None
        return _Result(
            payload=view.to_canonical_dict(),
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_RECORD_EVENT_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=has_more,
                    reason="page_size_reached" if has_more else None,
                    next_cursor=view.next_cursor,
                ),
            ),
        )

    def _record_events_provenance(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetRecordEventProvenance,
    ) -> _Result:
        """`record_events.provenance` (KLP-WP-05): one Knowledge event's cross-run lineage.

        The Knowledge plane floor first (the switch, and a grant ceiling must
        name this capability for `record_event_provenance_read`), because the
        HTTP transport routes straight into `_HANDLERS`. Visibility, remote
        withholding and the external-id rule are re-derived from the
        authorization and this process's composition; the request supplies only
        the event id. Unknown, foreign, withheld and non-Knowledge events all
        answer the same `not_found(subject)`.
        """
        self._knowledge_plane(authorization, command.capability)
        with _translated():
            view = record_event_provenance(
                unit_of_work.record_event_reader,
                principal_id=authorization.principal.principal_id,
                event_id=command.event_id,
                available_capabilities=self.available_capabilities,
                capability_grants=authorization.capability_grants,
                remote=knowledge_is_remote(authorization),
                authenticated_client_id=authorization.authenticated_client_id,
            )
        return _Result(
            payload={"provenance": view},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_RECORD_EVENT_TRUST_BASIS,
                truncation=_NO_TRUNCATION,
            ),
        )

    def _meeting_page_size(self, requested: int | None) -> int:
        """The effective page bound: the published limit, never above the plane's 100."""
        return min(self._page_size(requested), MAX_MEETING_PAGE_SIZE)

    @staticmethod
    def _meeting_page(authorization: Authorization, page: MeetingListPage) -> _Result:
        """A list or search page, with its truncation read off the page itself."""
        entries = page.entries
        return _Result(
            payload={"meetings": [entry.to_canonical_dict() for entry in entries]},
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_MEETING_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=page.has_more,
                    reason="page_size_reached" if page.has_more else None,
                    next_cursor=entries[-1].meeting_id if page.has_more and entries else None,
                ),
            ),
        )

    def _page_size(self, requested: int | None) -> int:
        """The page size to use: the caller's, bounded by the published maximum."""
        if requested is None:
            return self._limits.default_page_size
        return min(requested, self._limits.max_page_size)

    def _provider(self, unit_of_work: UnitOfWork, source_id: str) -> SourceProvider:
        """The adapter serving `source_id`, or a truthful unavailability.

        A source that is configured but has no adapter wired is `unavailable`
        rather than `not_found`: the source exists, and saying otherwise would
        report a wiring gap as a fact about the corpus.

        Taken from the unit of work rather than from a constructor argument, and
        `contracts.ports.UnitOfWork.providers` gives the reason: the adapter
        resolves opaque identifiers against `knowledge.source_objects`, so it has
        to read the rows this request's transaction sees, and the identifiers it
        issues have to roll back with it.
        """
        provider = unit_of_work.providers.for_source(source_id)
        if provider is None:
            raise UnavailableError(SafeDetail.SOURCE_ID)
        return provider

    def _enumerate(self, unit_of_work: UnitOfWork, enrollment: Enrollment) -> tuple[str, ...]:
        """The objects `enrollment` authorizes, measured once, at acceptance.

        For an enrollment that named its objects this is those objects: the list
        *is* the authorization, and walking anything would answer a question
        nobody asked. **No provider is resolved on that path**, which is a
        decision rather than an ordering accident: requiring an adapter to
        enumerate a set the request already stated would make `sources.enroll`
        fail for a source whose root is momentarily unreachable, over an answer
        that never depended on the root. `record_scope` still refuses an
        identifier `knowledge.source_objects` has no row for, so the named set is
        checked against the store rather than trusted.

        For a root selector it is the walk, and every bound the walk obeys is
        read off the accepted enrollment rather than restated here —
        `scope.depth` and `max_items`, both of which the domain already refused
        to construct outside their ceilings. There the provider *is* required,
        and a source with no adapter is `unavailable` with the whole transaction
        rolled back: an enrollment nobody can enumerate must not exist.

        **Depth is levels of listing, and the level count is `depth + 1`.**
        `domain.source.enrollment` fixes depth zero as "the named root itself and
        its immediate children — never a walk", so the default enrollment is one
        `list_children` call. Depth one adds the children of those children, and
        so on to `MAX_ENROLLMENT_DEPTH`.

        **Containers are descended and not recorded.** The eligible total is a
        count of objects that could hold extractable content, and a directory
        holds none; counting one would make `processed == eligible` unreachable
        for every enrollment that contains a folder. The table's own docstring
        records the same decision from the schema's side.

        Refuses with `InvalidRequestError(MAX_ITEMS)` at `max_items + 1` objects,
        so the walk stops rather than materialising a scope the enrollment never
        authorized. The refusal rolls the accepting transaction back, so the
        enrollment does not exist rather than existing over a truncated scope.

        The provider reads run inside the enroll transaction, under `D-35`, which
        permits it while the provider is local. This is a new caller of that
        decision and not a reopening of it: enumeration reads no bytes — only
        `iterdir` and `stat` — so it is strictly cheaper than `sources.fetch`,
        which already runs inside the transaction under the same decision. This
        module's own docstring, at "Provider reads happen inside that
        transaction", is the sentence that has to change first if a provider ever
        becomes remote.
        """
        scope = enrollment.scope
        if scope.root_object_id is None:
            return scope.object_ids

        provider = self._provider(unit_of_work, enrollment.source_id)
        found: list[str] = []
        frontier: list[str] = [scope.root_object_id]
        for _ in range(scope.depth + 1):
            if not frontier:
                break
            descend: list[str] = []
            for parent in frontier:
                with _translated():
                    children = tuple(provider.list_children(parent))
                for child in children:
                    # `ENUMERABLE_KINDS` rather than a literal comparison, and
                    # the reason is a second caller rather than style: the corpus
                    # coverage read subtracts exactly these kinds when it counts
                    # what lies outside every enrollment, and two places deciding
                    # what an enrollment can hold is the divergence this package
                    # keeps being blocked for.
                    if child.kind not in ENUMERABLE_KINDS:
                        descend.append(child.source_object_id)
                        continue
                    found.append(child.source_object_id)
                    if len(found) > enrollment.max_items:
                        raise InvalidRequestError(SafeDetail.MAX_ITEMS)
            frontier = descend
        # A symlink inside the root and its target are one object with one
        # identifier (`providers.fixture.list_children`), so the same object can
        # be listed twice under two names. `dict.fromkeys` keeps the first
        # occurrence and the order; `record_scope` would collapse the duplicate
        # against its primary key anyway, but then `max_items` would have been
        # counted against a number the stored set does not have.
        return tuple(dict.fromkeys(found))

    def _one_enrollment(
        self, authorization: Authorization, source_id: str, named: str | None
    ) -> Enrollment:
        """The single grant a source-scoped request runs under.

        A principal may hold more than one enrollment over a source, and the two
        may have different scopes and different coverage. Choosing between them
        would be the guess section 10 forbids, so a request that does not name
        one is `ambiguous_request` and a request that does is answered under
        exactly that grant.
        """
        covering = authorization.covering(source_id)
        if named is not None:
            match = next((e for e in covering if e.enrollment_id == named), None)
            if match is None:
                raise NotFoundError(SafeDetail.ENROLLMENT_ID)
            return match
        if len(covering) > 1:
            raise AmbiguousRequestError(
                SafeDetail.ENROLLMENT_ID, SafeDetail.MULTIPLE_ENROLLMENTS_COVER_THE_SCOPE
            )
        if not covering:
            # The narrowing an index requires. Policy already refused a source
            # outside the principal's enrollments, so nothing reaches this with
            # an empty set; it denies rather than raising an untyped IndexError.
            raise DeniedError()
        return covering[0]

    def _required_enrollment(self, authorization: Authorization, enrollment_id: str) -> Enrollment:
        """The principal's enrollment with this identifier.

        The narrowing an enrollment-scoped handler requires. The shared
        authorization path derives such a request's scope from the principal's
        own enrollments, so one it does not hold was already denied.
        """
        enrollment = authorization.enrollment(enrollment_id)
        if enrollment is None:
            raise NotFoundError(SafeDetail.ENROLLMENT_ID)
        return enrollment

    def _object_status(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: GetSourceStatus
    ) -> tuple[Enrollment, SourceStatusState]:
        """The grant and the state behind a status request naming one object."""
        object_id = command.source_object_id
        if object_id is None:
            # Unreachable: `GetSourceStatus` refuses to exist without exactly one
            # subject and the caller has excluded the other three.
            raise InternalError()
        with _translated():
            source_id = unit_of_work.sources.source_of_object(object_id)
        if source_id is None:
            raise NotFoundError(SafeDetail.SOURCE_OBJECT_ID)
        enrollment = self._one_enrollment(authorization, source_id, None)
        with _translated():
            outcome = unit_of_work.knowledge.outcome_for_object(
                enrollment_id=enrollment.enrollment_id, source_object_id=object_id
            )
        return enrollment, _state_of_outcome(outcome)

    def _coverage(
        self,
        unit_of_work: UnitOfWork,
        enrollment: Enrollment,
        observed_at: datetime,
        *,
        queued: int = 0,
    ) -> CoverageCounts:
        """Coverage of one enrollment, with the denominator the store measured.

        Nothing about the size of the scope is passed down. The repository reads
        the enumerated object set beside the outcomes it counts, which is what
        makes the reported `eligible` a measurement rather than this layer's
        arithmetic. `queued` is still stated here, because work in flight is a
        fact about the job plane that no count of objects can carry.
        """
        with _translated():
            return unit_of_work.knowledge.coverage(
                enrollment.enrollment_id,
                observed_at=observed_at,
                queued=queued,
            )

    def _disclose(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        enrollment: Enrollment,
        *,
        trust_level: TrustLevel,
        trust_basis: tuple[str, ...],
        source_references: tuple[SourceReference, ...] = (),
        truncation: Truncation = _NO_TRUNCATION,
        extra_limitations: tuple[Limitation, ...] = (),
    ) -> Disclosure:
        """The envelope for a result produced under one grant.

        Every part of it is read: the counts from the rows extraction wrote, the
        limitations from what the last enumeration pass recorded, and the
        classification from the configured source. Nothing here is a constant a
        result could outlive.
        """
        counts = self._coverage(unit_of_work, enrollment, authorization.at)
        with _translated():
            limitations = unit_of_work.knowledge.limitations(enrollment.enrollment_id)
            source = unit_of_work.sources.source(enrollment.source_id)
        if source is None:
            # An enrollment's source is a foreign key; a missing row here is a
            # broken store rather than a request problem.
            raise InternalError()
        return disclosure_for(
            enrollment=enrollment,
            counts=counts,
            limitations=limitations,
            classification=source.classification,
            observed_at=authorization.at,
            trust_level=trust_level,
            trust_basis=trust_basis,
            source_references=source_references,
            truncation=truncation,
            extra_limitations=extra_limitations,
        )

    def _search_request(self, command: SearchKnowledge) -> SearchRequest:
        """Build the domain request, bounded by the published page size."""
        query: SearchQuery | None = None
        request: SearchRequest | None = None
        failure: ApplicationError | None = None
        try:
            query = SearchQuery(command.query)
        except SearchQueryError:
            failure = InvalidRequestError(SafeDetail.QUERY)
        if query is not None:
            try:
                request = SearchRequest(
                    enrollment_id=command.enrollment_id,
                    query=query,
                    page_size=self._page_size(command.page_size),
                    cursor=command.cursor,
                    snippet_words=(
                        DEFAULT_SNIPPET_WORDS
                        if command.snippet_words is None
                        else command.snippet_words
                    ),
                )
            except SearchQueryError:
                failure = InvalidRequestError(SafeDetail.SNIPPET_WORDS)
            except SearchCursorError:
                failure = ConflictError(SafeDetail.CURSOR)
        if failure is not None:
            raise failure
        if request is None:
            raise InternalError()
        return request

    def _enrollment_request(
        self, authorization: Authorization, command: EnrollSource
    ) -> EnrollmentRequest:
        """Build the domain request, reporting which field a refusal was about.

        The bounds are the domain's, enforced on construction, so there is no
        path here that holds an unbounded enrollment and checks it later.
        """
        request: EnrollmentRequest | None = None
        failure: ApplicationError | None = None
        try:
            request = EnrollmentRequest(
                source_id=command.source_id,
                principal_id=authorization.principal.principal_id,
                purpose=authorization.purpose,
                scope=EnrollmentScope(
                    object_ids=command.object_ids,
                    root_object_id=command.root_object_id,
                    depth=command.depth,
                ),
                media_types=command.media_types,
                policy_version=authorization.decision.policy_version,
                idempotency_key=command.idempotency_key,
                max_items=MAX_ENROLLMENT_ITEMS if command.max_items is None else command.max_items,
                max_bytes=MAX_ENROLLMENT_BYTES if command.max_bytes is None else command.max_bytes,
            )
        except EnrollmentBoundsError:
            # The domain message names the field and the limit and never the
            # value, and none of it crosses into the public error either way.
            failure = InvalidRequestError(SafeDetail.SELECTOR)
        if failure is not None:
            raise failure
        if request is None:
            raise InternalError()
        return request

    def _intelligence_store(self, unit_of_work: UnitOfWork, authorization: Authorization) -> object:
        return unit_of_work.intelligence_for(authorization.principal.principal_id)

    def _reports_begin_cycle(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: BeginIntelligenceCycle,
    ) -> _Result:
        admission = begin_cycle(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            cycle_id=command.cycle_id,
            business_date=date.fromisoformat(command.business_date),
            idempotency_key=command.idempotency_key,
            at=authorization.at,
            automation_platform=command.automation_platform,
            external_orchestration_id=command.external_orchestration_id,
        )
        cycle = admission.cycle
        if cycle is None:
            raise InternalError()
        return _Result(
            payload={
                "receipt_id": admission.receipt.receipt_id,
                "cycle_run_id": cycle.cycle_run_id,
                "cycle_id": cycle.cycle_id,
                "business_date": cycle.business_date.isoformat(),
                "state": cycle.state.value,
                "created": admission.created,
                "replayed": admission.replayed,
                "created_at": format_rfc3339(cycle.created_at),
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _reports_commit(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CommitIntelligenceArtifact,
    ) -> _Result:
        admission = commit_artifact(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            cycle_run_id=command.cycle_run_id,
            stage=command.stage,
            artifact_kind=command.artifact_kind,
            focus_area_id=command.focus_area_id,
            source_lane=command.source_lane,
            producer_task_id=command.producer_task_id,
            producer_task_name=command.producer_task_name,
            automation_platform=command.automation_platform,
            automation_run_id=command.automation_run_id,
            report_date=date.fromisoformat(command.report_date),
            title=command.title,
            body_markdown=command.body_markdown,
            artifact_state=command.artifact_state,
            schema_version=command.schema_version,
            idempotency_key=command.idempotency_key,
            at=authorization.at,
            coverage_start=command.coverage_start,
            coverage_end=command.coverage_end,
            producer_prompt_version=command.producer_prompt_version,
            structured_content=command.structured_content,
            dependency_report_ids=command.dependency_report_ids,
            provenance=command.provenance,
            supersedes_artifact_id=command.supersedes_artifact_id,
            advisory_digest=command.advisory_digest,
            completeness=command.completeness,
            program_reference=self._program_reference_recompute(authorization),
            lineage_reference=self._lineage_reference_recompute(unit_of_work, authorization),
        )
        artifact = admission.artifact
        if artifact is None:
            raise InternalError()
        return _Result(
            payload={
                "receipt_id": admission.receipt.receipt_id,
                "report_id": artifact.artifact_id,
                "report_run_id": artifact.producer_run_id,
                "cycle_run_id": artifact.cycle_run_id,
                "focus_area_id": None
                if artifact.focus_area_id is None
                else artifact.focus_area_id.value,
                "stage": artifact.stage.value,
                "artifact_kind": str(artifact.artifact_kind),
                "source_lane": None if artifact.source_lane is None else artifact.source_lane.value,
                "report_date": artifact.report_date.isoformat(),
                "artifact_state": artifact.artifact_state.value,
                "content_sha256": artifact.content_sha256,
                "content_bytes": artifact.content_bytes,
                "committed_at": format_rfc3339(artifact.committed_at),
                "version": artifact.version,
                "supersedes_report_id": artifact.supersedes_artifact_id,
                "created": admission.created,
                "replayed": admission.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _reports_record_run_state(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RecordIntelligenceRunState,
    ) -> _Result:
        admission = record_run_state(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            cycle_run_id=command.cycle_run_id,
            stage=command.stage,
            artifact_kind=command.artifact_kind,
            focus_area_id=command.focus_area_id,
            source_lane=command.source_lane,
            producer_task_id=command.producer_task_id,
            producer_task_name=command.producer_task_name,
            automation_platform=command.automation_platform,
            automation_run_id=command.automation_run_id,
            report_date=date.fromisoformat(command.report_date),
            state=command.state,
            idempotency_key=command.idempotency_key,
            at=authorization.at,
            expected_version=command.expected_version,
            failure_code=command.failure_code,
            failure_summary=command.failure_summary,
        )
        run = admission.run
        if run is None:
            raise InternalError()
        return _Result(
            payload={
                "receipt_id": admission.receipt.receipt_id,
                "report_run_id": run.run_id,
                "cycle_run_id": run.cycle_run_id,
                "state": run.state.value,
                "version": run.version,
                "created": admission.created,
                "replayed": admission.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _reports_publish(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PublishGeneralReport,
    ) -> _Result:
        """`reports.publish`: one new standalone report, or the replay of its key.

        Every server field comes from the authorization: the owner is the
        authenticated Principal, the time is the request clock, and the
        correlation and audit identifiers are the ones this decision was
        recorded under, so the receipt names the audit event that admitted it.
        The repository mints the identifiers. Nothing of the body is logged.
        A transfer reference is consumed by `_reports_publish_transfer` (T10).
        """
        # Decoded here, under the permit `_run` holds (WP05 corrective B-4).
        request = publication_request(command, max_decoded=self._report_content_decode_limit)
        if request.content_source is not None:
            return self._reports_publish_transfer(unit_of_work, authorization, command, request)
        return _Result(
            payload=_general_publish_payload(
                self._publish_report(unit_of_work, authorization, command, request)
            ),
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _publish_report(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PublishGeneralReport,
        request: PublicationRequest,
    ) -> PublicationResult:
        """The repository publish of `request`, its refusals mapped (the one publish path)."""
        creator = _report_creator(authorization)
        refusal: ApplicationError
        try:
            return unit_of_work.general_reports.publish(
                request,
                principal_id=authorization.principal.principal_id,
                creator=creator,
                idempotency_key=command.idempotency_key,
                recorded_at=authorization.at,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                content_store=self._report_content_store,
                inline_max_bytes=self._report_content_inline_max_bytes,
            )
        except ReportValidationError as error:
            refusal = report_refusal(error)
        except ReportIdempotencyConflictError:
            refusal = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        except ReportAssociationTargetNotFoundError:
            # Names neither the target nor which one: a foreign target and a
            # nonexistent one answer alike.
            refusal = NotFoundError(SafeDetail.ASSOCIATIONS)
        raise refusal

    def _reports_publish_transfer(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PublishGeneralReport,
        request: PublicationRequest,
    ) -> _Result:
        """T10: a publish whose content is a finalized transfer session's, in one transaction.

        Under the decode permit `_run` holds (T12): (1) the key's stored
        receipt replays (or conflicts) FIRST, so a retry whose first attempt
        consumed the token answers the original receipt; (2)-(4) the session
        is claimed and its staged bytes read, verified and decoded
        (`_claim_transfer_content`); (5) the one publish path with that
        content; (6) the session is consumed, naming the content row the new
        version references; the commit is `_run`'s, and the staging is
        discarded after it, best effort. The token is in no receipt, row or
        log: the intent digest binds the session and the token's digest.

        Step (1) finds the receipt by key and Principal only (review WP06 R1
        #7). That relies on server-stamped keys: a remote client's key is the
        server's derived hash of its payload and client, so it can only meet
        its own receipt. A local caller's key is used as given, and the intent
        digest comparison is what turns a key reused under another intent
        (another title, an inline first use, another session) into the key's
        `conflict`, before any session is claimed.
        """
        repository = unit_of_work.general_reports
        principal_id = authorization.principal.principal_id
        stored = repository.find_publish_receipt(command.idempotency_key, principal_id=principal_id)
        claimed: tuple[ReportContent, TransferSession] | None = None
        if stored is None:
            try:
                claimed = self._claim_transfer_content(unit_of_work, authorization, command.content)
            except NotFoundError:
                # A concurrent retry of this request may have consumed the
                # token while this one waited on the session's lock.
                stored = repository.find_publish_receipt(
                    command.idempotency_key, principal_id=principal_id
                )
                if stored is None:
                    raise
        if claimed is None:
            if stored is None:  # pragma: no cover - one of the two is always set
                raise InternalError()
            if stored.receipt.intent_digest != request.intent_digest:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY)
            return _Result(
                payload=_general_publish_payload(replace(stored, replayed=True)),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        content, session = claimed
        result = self._publish_report(
            unit_of_work, authorization, command, replace(request, content=content)
        )
        del content, claimed
        return self._consumed(
            unit_of_work,
            authorization,
            session,
            content_id=result.content_id,
            replayed=result.replayed,
            payload=_general_publish_payload(result),
        )

    def _claim_transfer_content(
        self, unit_of_work: UnitOfWork, authorization: Authorization, value: object
    ) -> tuple[ReportContent, TransferSession]:
        """T10 (2)-(4): lock the caller's finalized session for its token and decode its bytes.

        Every T5 case -- unknown, another Principal's or client's, expired,
        aborted, consumed, not finalized, a wrong token -- is the one bare
        `not_found`. The staged bytes are read and verified (each chunk and
        the whole declaration digest) and run through the one content
        pipeline at the store-aware decode limit; it accepted them at
        finalize and is deterministic, so a refusal here (as a staging or
        integrity failure) is `internal_error`, naming nothing. Writes nothing.
        """
        reference = parse_transfer_reference(value)
        if reference is None:  # pragma: no cover - the request said it was one
            raise InternalError()
        staging = self._transfer_staging()
        transfers = unit_of_work.report_transfers
        refusal: ApplicationError
        try:
            session = transfers.claim_for_consumption(
                reference.session_id,
                reference.content_token,
                principal_id=authorization.principal.principal_id,
                client_ref=self._transfer_client_ref(authorization),
                now=authorization.at,
            )
            staged = transfers.staged_bytes(session, staging=staging)
            content = content_from_staged(
                session.format,
                session.encoding,
                staged,
                max_decoded=self._report_content_decode_limit,
            )
            del staged
        except ReportTransferNotFoundError:
            refusal = NotFoundError()
        except (ReportTransferDigestError, ReportTransferStagingError, ReportValidationError):
            refusal = InternalError()
        else:
            return content, session
        raise refusal

    @staticmethod
    def _consumed(
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        session: TransferSession,
        *,
        content_id: str,
        replayed: bool,
        payload: dict[str, Any],
    ) -> _Result:
        """T10 (6): consume the claimed session, naming the content the version references.

        `replayed` (a concurrent writer settled the key at its unique
        constraint, which the held session lock makes unreachable) consumes
        nothing. The staging is discarded only after the commit (`_run`).
        """
        disclosure = unenrolled_disclosure(authorization.at)
        if replayed:
            return _Result(payload=payload, disclosure=disclosure)
        try:
            unit_of_work.report_transfers.mark_consumed(
                session, content_id=content_id, now=authorization.at
            )
        except (ReportTransferNotFoundError, ReportValidationError):
            raise InternalError() from None
        return _Result(
            payload=payload,
            disclosure=disclosure,
            discard_transfer_session_ids=(session.session_id,),
        )

    def _reports_update(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: UpdateGeneralReport,
    ) -> _Result:
        """`reports.update`: version N+1 of an active report, a no-op, or the replay of its key.

        Every server field comes from the authorization, exactly as
        `_reports_publish`. Foreign and missing are one `not_found` on
        `artifact_id`, the standalone read's token; a withdrawn report is the
        caller's own, so it is `denied` (`report_withdrawn`), the
        `capture_withdrawn` shape. Nothing of the patch is logged. A transfer
        reference in `patch.content` is consumed by `_reports_update_transfer`.
        """
        request = update_request(command, max_decoded=self._report_content_decode_limit)
        if request.content_source is not None:
            return self._reports_update_transfer(unit_of_work, authorization, command, request)
        return _Result(
            payload=_general_update_payload(
                self._update_report(unit_of_work, authorization, command, request)
            ),
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _update_report(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: UpdateGeneralReport,
        request: UpdateRequest,
    ) -> UpdateResult:
        """The repository update of `request`, its refusals mapped (the one update path)."""
        creator = _report_creator(authorization)
        refusal: ApplicationError
        try:
            return unit_of_work.general_reports.update(
                request,
                principal_id=authorization.principal.principal_id,
                creator=creator,
                idempotency_key=command.idempotency_key,
                recorded_at=authorization.at,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                content_store=self._report_content_store,
                inline_max_bytes=self._report_content_inline_max_bytes,
            )
        except ReportValidationError as error:
            refusal = report_revision_refusal(error)
        except ReportNotFoundError:
            refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        except ReportIdempotencyConflictError:
            refusal = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        except ReportWithdrawnError:
            refusal = DeniedError(SafeDetail.REPORT_WITHDRAWN)
        except ReportStaleVersionError:
            refusal = ConflictError(SafeDetail.STALE_VERSION)
        except ReportAssociationTargetNotFoundError:
            refusal = NotFoundError(SafeDetail.ASSOCIATIONS)
        except ReportIntegrityError:
            refusal = InternalError()
        raise refusal

    def _reports_update_transfer(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: UpdateGeneralReport,
        request: UpdateRequest,
    ) -> _Result:
        """T10: an update whose `patch.content` is a finalized transfer session's.

        The order of `_reports_publish_transfer`: the key's stored receipt
        replays (or conflicts) first; then the claim, the verified decode and
        the one update path (lock, withdrawn, stale, ... unchanged; content
        equal to the head's keeps the head's object); then the session is
        consumed naming the content the new version references -- the new
        object, or the head's reused one (also for a `no_op`, which names the
        head). A refusal of the update path writes nothing and leaves the
        session finalized. The keyed lookup relies on server-stamped keys as
        `_reports_publish_transfer`'s does: a local caller reusing a key under
        another intent is the key's `conflict`, by the intent digest.
        """
        repository = unit_of_work.general_reports
        principal_id = authorization.principal.principal_id
        stored = repository.find_update_receipt(command.idempotency_key, principal_id=principal_id)
        patch: object = command.patch
        value = patch.get("content") if isinstance(patch, dict) else None
        claimed: tuple[ReportContent, TransferSession] | None = None
        if stored is None:
            try:
                claimed = self._claim_transfer_content(unit_of_work, authorization, value)
            except NotFoundError:
                stored = repository.find_update_receipt(
                    command.idempotency_key, principal_id=principal_id
                )
                if stored is None:
                    raise
        if claimed is None:
            if stored is None:  # pragma: no cover - one of the two is always set
                raise InternalError()
            if stored.intent_digest != request.intent_digest:
                raise ConflictError(SafeDetail.IDEMPOTENCY_KEY)
            return _Result(
                payload=_general_update_payload(replace(stored, replayed=True)),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        content, session = claimed
        sourced = replace(request, patch=replace(request.patch, content=content))
        result = self._update_report(unit_of_work, authorization, command, sourced)
        del content, claimed, sourced
        return self._consumed(
            unit_of_work,
            authorization,
            session,
            content_id=result.content_id,
            replayed=result.replayed,
            payload=_general_update_payload(result),
        )

    def _reports_transition(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ArchiveGeneralReport | DeleteGeneralReport | RestoreGeneralReport,
    ) -> _Result:
        """`reports.archive`, `reports.delete` and `reports.restore`: one lifecycle move.

        A stale revision is `conflict` on `expected_lifecycle_revision`, as
        `capture.archive`; a move the current state does not admit is
        `conflict` on `lifecycle_state`. No version, content, manifest or
        association is touched; a delete is the recoverable Trash. A delete of
        a report under a legal hold is `denied` (`report_held`, WP05b B4). A
        delete whose content is not durably present and intact (the trash
        preflight, H4) is `internal_error`, as any integrity fault: a server
        fault the caller cannot correct, naming nothing of the content.
        """
        request = lifecycle_request(command)
        refusal: ApplicationError
        try:
            result = unit_of_work.general_reports.transition(
                request,
                principal_id=authorization.principal.principal_id,
                idempotency_key=command.idempotency_key,
                recorded_at=authorization.at,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
                content_store=self._report_content_store,
            )
        except ReportValidationError as error:
            refusal = report_revision_refusal(error)
        except ReportNotFoundError:
            refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        except ReportIdempotencyConflictError:
            refusal = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        except ReportStaleLifecycleRevisionError:
            refusal = ConflictError(SafeDetail.EXPECTED_LIFECYCLE_REVISION)
        except ReportHeldError:
            # WP05b B4 / H2: a legal hold blocks trashing; archive/restore never.
            refusal = DeniedError(SafeDetail.REPORT_HELD)
        except ReportLifecycleRefusal:
            refusal = ConflictError(SafeDetail.LIFECYCLE_STATE)
        except (ReportIntegrityError, ReportTrashPreflightError):
            # WP05b B4: no detail token -- `internal_error` carries none anywhere.
            refusal = InternalError()
        else:
            return _Result(
                payload=_general_lifecycle_payload(result),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        raise refusal

    def _reports_archive(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ArchiveGeneralReport,
    ) -> _Result:
        return self._reports_transition(unit_of_work, authorization, command)

    def _reports_delete(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: DeleteGeneralReport,
    ) -> _Result:
        return self._reports_transition(unit_of_work, authorization, command)

    def _reports_restore(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: RestoreGeneralReport,
    ) -> _Result:
        return self._reports_transition(unit_of_work, authorization, command)

    # ---- Reports Modernization WP05b: operator custody ----------------------
    # Every handler first derives the attested operator authority (`denied` for
    # every remote and stdio-MCP caller before any read or write), as the
    # lineage confirms do; the four are also operator-only and withheld from
    # every remote publication.

    def _reports_hold(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PlaceReportHold | ReleaseReportHold,
    ) -> _Result:
        """`reports.hold.place` and `reports.hold.release`: one hold ledger event.

        A report not found and a foreign one are one `not_found` on
        `artifact_id`; a stale `expected_hold_revision` is `conflict` on it; a
        placement on a held report or a release of one not held is `conflict`
        (`hold_state`). A placement in a process without a report content store
        is `unavailable` (`preservation_store`) and writes nothing; a seal that
        cannot be written and verified is `internal_error`, and no hold row is
        written. Nothing of the reason is logged.
        """
        authority = _custody_authority(authorization)
        request = hold_request(command)
        place = request.operation is HoldOperation.PLACE
        if place and self._report_preservation_store is None:
            raise UnavailableError(SafeDetail.PRESERVATION_STORE)
        repository = unit_of_work.general_reports
        refusal: ApplicationError
        try:
            if place:
                result = repository.place_hold(
                    request,
                    principal_id=authorization.principal.principal_id,
                    idempotency_key=command.idempotency_key,
                    authority=authority,
                    recorded_at=authorization.at,
                    correlation_id=authorization.correlation_id,
                    audit_id=authorization.audit_id,
                    preservation_store=self._report_preservation_store,
                    content_store=self._report_content_store,
                )
            else:
                result = repository.release_hold(
                    request,
                    principal_id=authorization.principal.principal_id,
                    idempotency_key=command.idempotency_key,
                    authority=authority,
                    recorded_at=authorization.at,
                    correlation_id=authorization.correlation_id,
                    audit_id=authorization.audit_id,
                )
        except ReportValidationError as error:
            refusal = custody_refusal(error)
        except ReportNotFoundError:
            refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        except ReportIdempotencyConflictError:
            refusal = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        except ReportStaleHoldRevisionError:
            refusal = ConflictError(SafeDetail.EXPECTED_HOLD_REVISION)
        except ReportHoldStateError:
            refusal = ConflictError(SafeDetail.HOLD_STATE)
        except ReportPreservationUnavailableError:
            refusal = UnavailableError(SafeDetail.PRESERVATION_STORE)
        except (ReportPreservationError, ReportIntegrityError):
            refusal = InternalError()
        else:
            return _Result(
                payload=_hold_payload(result),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        raise refusal

    def _reports_hold_place(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PlaceReportHold,
    ) -> _Result:
        return self._reports_hold(unit_of_work, authorization, command)

    def _reports_hold_release(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReleaseReportHold,
    ) -> _Result:
        return self._reports_hold(unit_of_work, authorization, command)

    def _reports_retention_set(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SetReportRetention,
    ) -> _Result:
        """`reports.retention.set`: append the next revision of the owner's retention policy.

        A stale `expected_policy_revision` (a concurrent change included) is
        `conflict` on it; a key bound to another request is `conflict`
        (`idempotency_key`). Retention gates only purge eligibility.
        """
        authority = _custody_authority(authorization)
        request = retention_set_request(command)
        refusal: ApplicationError
        try:
            result = unit_of_work.general_reports.set_retention(
                request,
                principal_id=authorization.principal.principal_id,
                idempotency_key=command.idempotency_key,
                authority=authority,
                recorded_at=authorization.at,
                correlation_id=authorization.correlation_id,
                audit_id=authorization.audit_id,
            )
        except ReportValidationError as error:
            refusal = custody_refusal(error)
        except ReportIdempotencyConflictError:
            refusal = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        except ReportStalePolicyRevisionError:
            refusal = ConflictError(SafeDetail.EXPECTED_POLICY_REVISION)
        except ReportIntegrityError:
            refusal = InternalError()
        else:
            return _Result(
                payload=_retention_set_payload(result),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        raise refusal

    # ---- Reports Modernization WP06: the bounded chunked transfer -----------
    # Every session operation is scoped by the authenticated Principal AND the
    # caller's client (T4): a session that is unknown, another Principal's,
    # another client's, expired, aborted or consumed is the ONE bare
    # `not_found` (no detail), on every operation (T5). Only the caller's own
    # live session answers a `conflict`. `now` is the request clock.

    def _transfer_staging(self) -> ReportTransferStaging:
        """The staging, or `unsupported` unless BOTH it and the content store are composed (T14).

        The four uploads are withheld from `available_capabilities` then, but a
        transport that dispatches straight through `_HANDLERS` must meet the
        same refusal here, before anything is read or written.
        """
        staging = self._report_transfer_staging
        if staging is None or self._report_content_store is None:
            raise UnsupportedError()
        return staging

    @staticmethod
    def _transfer_client_ref(authorization: Authorization) -> str:
        """T4: the caller's client binding, from the authorization only."""
        return client_ref_of(_report_creator(authorization))

    def _discard_staged_transfer(self, session_id: str) -> None:
        """T13: best-effort discard of a terminal session's staged chunks, after the commit.

        Never raises: a failure is logged without the identifier and the
        staging is left to the transfer GC, which discards or reports it.
        """
        staging = self._report_transfer_staging
        if staging is None:
            return
        try:
            staging.discard(session_id)
        except Exception:
            _TRANSFER_LOGGER.warning(
                "a terminal transfer session's staging was not discarded; left to the transfer GC"
            )

    # ---- the Meeting record (PREPLOOP WP1) ---------------------------------------

    def _meeting_transcript_source(
        self, authorization: Authorization
    ) -> MeetingTranscriptSource | None:
        """The composed workspace the attach reads from, or `None` (the attach is off)."""
        workspace_id = self._meeting_transcripts_workspace_id
        files = self._file_workspace
        if workspace_id is None or files is None:
            return None
        for space in files.workspaces:
            if space.workspace_id == workspace_id:
                return MeetingTranscriptSource(
                    workspace_id=workspace_id,
                    prefix=self._meeting_transcripts_prefix,
                    store=space.store,
                    admitted=space.admits(authorization),
                )
        return None

    def _meetings_transcript_attach(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AttachMeetingTranscript,
    ) -> _Result:
        """`meetings.transcript.attach`: one verified transcript version (`meeting_record`).

        The writer (`attached_by`) is the server-derived client binding -- the
        authenticated OAuth client of a remote caller, the Principal of a local
        one -- never an argument.
        """
        require_write_grant(authorization.capability_grants, command.capability)
        request = command.attach_request()
        with _translated(), meeting_record_translated():
            payload = self._meeting_records.attach_transcript(
                unit_of_work,
                authorization.principal.principal_id,
                request,
                source=self._meeting_transcript_source(authorization),
                attached_by=client_ref_of(_report_creator(authorization)),
                now=authorization.at,
                source_capability=authorization.capability.value,
                correlation_id=authorization.correlation_id,
            )
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _meetings_record_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadMeetingRecords,
    ) -> _Result:
        """`meetings.record.read`: notes and transcript text of up to 10 own Meetings."""
        require_read_grant(authorization.capability_grants, command.capability)
        request = command.record_request()
        with _translated(), meeting_record_translated():
            payload = self._meeting_records.read_records(
                unit_of_work,
                authorization.principal.principal_id,
                request,
                prefix=self._meeting_transcripts_prefix,
            )
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEETING_TRUST_BASIS),
        )

    def _files(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: Command
    ) -> _Result:
        """Every `files.*` capability (files-workspace contract): bound here, served there.

        `unsupported` when no store is composed, before anything is read: the
        names are withheld from `available_capabilities` then, and a transport
        dispatching straight through `_HANDLERS` meets the same refusal.
        """
        files = self._file_workspace
        if files is None:
            raise UnsupportedError()
        payload = files.handle(unit_of_work, authorization, command)
        return _Result(payload=payload, disclosure=unenrolled_disclosure(authorization.at))

    def _communications(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: Command
    ) -> _Result:
        """The 3 `communications.*` reads (communications contract section 16, WP4-S5).

        `unsupported` when `MY_PA_COMMUNICATIONS_ENABLED` is off, before anything
        is read: the names are withheld from `available_capabilities` then, and a
        transport dispatching straight through `_HANDLERS` meets the same
        refusal (ruling D8: the standard disabled refusal, not an empty answer).
        The reads run in this invocation's unit of work, scoped to the acting
        Principal; the cursors bind to it and to its grants on the 3 names.
        """
        if not self._communications_enabled:
            raise UnsupportedError()
        version = self._communications_identifier_version
        reads: CommunicationsReads = (
            CommunicationsReads(
                unit_of_work=lambda: nullcontext(unit_of_work),
                clock=lambda: authorization.at,
                automated_senders=self._communications_automated_senders,
            )
            if version is None
            else CommunicationsReads(
                unit_of_work=lambda: nullcontext(unit_of_work),
                identifier_version=version,
                clock=lambda: authorization.at,
                automated_senders=self._communications_automated_senders,
            )
        )
        principal_id = authorization.principal.principal_id
        held = authorization.capability_grants
        grants = (
            None
            if held is None
            else tuple(
                (granted.value, None if purpose is None else purpose.value)
                for granted, purpose in held
            )
        )
        next_cursor: str | None = None
        with _translated():
            if isinstance(command, SearchCommunications):
                searched = reads.search(principal_id, command.search_request(), grants=grants)
                payload = search_payload(searched)
                next_cursor = searched.next_cursor
            elif isinstance(command, ReadCommunications):
                read = reads.read(principal_id, command.read_request(), grants=grants)
                payload = read_payload(read)
                next_cursor = read.next_cursor
            elif isinstance(command, CommunicationsCoverage):
                payload = coverage_payload(reads.coverage(principal_id, command.coverage_request()))
            else:  # pragma: no cover - bound to exactly the 3 names below
                raise UnsupportedError()
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMUNICATIONS_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=next_cursor is not None,
                    reason="page_size_reached" if next_cursor is not None else None,
                    next_cursor=next_cursor,
                ),
            ),
        )

    def _communications_status_override(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: Command
    ) -> _Result:
        """The 2 mail status override writes (WP-MS3, D0 section 6; ADR-022 as amended).

        `unsupported` when `MY_PA_COMMUNICATIONS_ENABLED` is off, before anything
        is read (no switch of their own, ruling Q9), and for a remote caller
        without a grant on the name. The event is appended and the target's
        conversation recomputed in this invocation's unit of work, so the
        audit row, the event (sharing the correlation id) and the projection
        commit together; the answer carries the effective status after stage B.
        """
        if not self._communications_enabled:
            raise UnsupportedError()
        if not isinstance(
            command, SetCommunicationStatusOverride | ClearCommunicationStatusOverride
        ):  # pragma: no cover - bound to exactly the 2 names below
            raise UnsupportedError()
        require_write_grant(authorization.capability_grants, command.capability)
        principal_id = authorization.principal.principal_id
        reads = CommunicationsReads(
            unit_of_work=lambda: nullcontext(unit_of_work),
            clock=lambda: authorization.at,
            automated_senders=self._communications_automated_senders,
        )
        with _translated():
            answer = apply_override(
                unit_of_work,
                principal_id,
                command.override_request(),
                now=authorization.at,
                correlation_id=authorization.correlation_id,
            )
        # The write's transaction-local `lock_timeout` still bounds this read
        # (WP-MS3 C2 N-b): an expiry here is the same retryable `conflict`
        # `override`, and the invocation rolls back with nothing written.
        timed_out = False
        try:
            with _translated():
                view, state = reads.status_view(principal_id, answer.message_id)
        except Exception as error:
            if not lock_timed_out(error):
                raise
            timed_out = True
        if timed_out:
            raise ConflictError(SafeDetail.OVERRIDE)
        event = answer.event
        payload = override_status_payload(
            outcome=answer.outcome.value,
            target_kind=answer.target_kind.value,
            target=answer.target,
            event=None
            if event is None
            else {
                "event_id": event.event_id,
                "action": event.action,
                "status": event.status,
                "recorded_at": format_rfc3339(event.recorded_at),
                "supersedes_event_id": event.supersedes_event_id,
            },
            view=view,
            state=state,
        )
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(
                authorization.at, trust_basis=_COMMUNICATIONS_TRUST_BASIS
            ),
        )

    def _meetings_context(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: Command
    ) -> _Result:
        """`meetings.context.read` (WP5 design sections 3.1-3.7, 3.15; WP5-S5).

        `unsupported` when `MY_PA_COMMUNICATIONS_ENABLED` is off, before anything
        is read (ruling D2: no switch of its own): the name is withheld from
        `available_capabilities` then, and a transport dispatching straight
        through `_HANDLERS` meets the same refusal. `MY_PA_PROJECT_REPORTS_ENABLED`
        is passed through to the `pulse` section, which answers `unavailable` /
        `reads_disabled` without a read when it is off. An unknown or foreign
        Meeting is listed in `not_found` and never fails the batch. No cursor:
        a Meeting cut at `per_meeting_limit` says `truncated`, and so does the
        disclosure.
        """
        if not self._communications_enabled:
            raise UnsupportedError()
        if not isinstance(command, ReadMeetingContext):  # pragma: no cover - one name
            raise UnsupportedError()
        version = self._communications_identifier_version
        reads = (
            MeetingContextReads(
                unit_of_work=lambda: nullcontext(unit_of_work),
                clock=lambda: authorization.at,
                project_reports_enabled=self._project_reports_enabled,
                automated_senders=self._communications_automated_senders,
            )
            if version is None
            else MeetingContextReads(
                unit_of_work=lambda: nullcontext(unit_of_work),
                identifier_version=version,
                clock=lambda: authorization.at,
                project_reports_enabled=self._project_reports_enabled,
                automated_senders=self._communications_automated_senders,
            )
        )
        with _translated():
            answer = reads.read(authorization.principal.principal_id, command.context_request())
        truncated = any(context.communications.truncated for context in answer.meetings)
        return _Result(
            payload=meeting_context_payload(answer),
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_COMMUNICATIONS_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                ),
            ),
        )

    def _project_reports(
        self, unit_of_work: UnitOfWork, authorization: Authorization, command: Command
    ) -> _Result:
        """The 5 `project_reports.*` reads (WP4P-W1 design sections 2.1-2.9, WP4P-S4).

        `unsupported` when `MY_PA_PROJECT_REPORTS_ENABLED` is off, before anything
        is read: the names are withheld from `available_capabilities` then, and a
        transport dispatching straight through `_HANDLERS` meets the same
        refusal (the standard disabled refusal, not an empty answer). The reads
        run in this invocation's unit of work, scoped to the acting Principal;
        the cursors bind to it and to its grants on the 5 names.
        """
        if not self._project_reports_enabled:
            raise UnsupportedError()
        reads = ProjectReportReads(
            unit_of_work=lambda: nullcontext(unit_of_work), clock=lambda: authorization.at
        )
        principal_id = authorization.principal.principal_id
        held = authorization.capability_grants
        grants = (
            None
            if held is None
            else tuple(
                (granted.value, None if purpose is None else purpose.value)
                for granted, purpose in held
            )
        )
        next_cursor: str | None = None
        with _translated():
            if isinstance(command, ProjectReportsCatalog):
                payload = catalog_payload(reads.catalog(principal_id, command.catalog_request()))
            elif isinstance(command, QueryProjectReports):
                queried = reads.query(principal_id, command.query_request(), grants=grants)
                payload = query_payload(queried)
                next_cursor = queried.next_cursor
            elif isinstance(command, ProjectReportRecordHistory):
                payload = record_history_payload(
                    reads.record_history(principal_id, command.record_history_request())
                )
            elif isinstance(command, CompareProjectReports):
                compared = reads.compare(principal_id, command.compare_request(), grants=grants)
                payload = compare_payload(compared)
                next_cursor = compared.next_cursor
            elif isinstance(command, ProjectReportsCoverage):
                payload = project_reports_coverage_payload(
                    reads.coverage(principal_id, command.coverage_request())
                )
            else:  # pragma: no cover - bound to exactly the 5 names below
                raise UnsupportedError()
        return _Result(
            payload=payload,
            disclosure=unenrolled_disclosure(
                authorization.at,
                trust_basis=_PROJECT_REPORTS_TRUST_BASIS,
                truncation=Truncation(
                    is_truncated=next_cursor is not None,
                    reason="page_size_reached" if next_cursor is not None else None,
                    next_cursor=next_cursor,
                ),
            ),
        )

    def _reports_transfer_begin(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: BeginReportTransfer,
    ) -> _Result:
        """`reports.transfer.begin` (T3, T6, T7', T18): open a session, or replay its key.

        The key binds only a live session (T7'): one live and unexpired under
        the same declaration replays the original answer (`replayed: true`, no
        new row); under another declaration it is `conflict`
        (`idempotency_key`). A keyed session that was consumed, aborted or has
        expired (an expired-by-time one is moved to `expired`) frees the key, so
        the same request opens a new session. A new session past the T6
        quotas is `rate_limited` (`transfer_quota`).

        Review R1 #1: before the key and the quota, the repository reaps the
        owner's (every client's) time-expired open/finalized sessions (at most
        `TRANSFER_BEGIN_REAP_LIMIT`, plus the keyed one) to `expired`; their
        staging is discarded best effort only AFTER the commit (`_run`; a
        refused begin rolls back and discards nothing). So an owner's staging
        on disk is bounded by its live quota (8 sessions, 64 MiB declared)
        plus the sessions that ended with no later begin of that owner and no
        transfer GC since, and any whose post-commit discard failed; the
        operator's `transfer-gc` still collects those.
        """
        self._transfer_staging()
        declaration = transfer_declaration(command)
        client_ref = self._transfer_client_ref(authorization)
        refusal: ApplicationError
        try:
            begun = unit_of_work.report_transfers.begin(
                declaration,
                principal_id=authorization.principal.principal_id,
                client_ref=client_ref,
                idempotency_key=command.idempotency_key,
                now=authorization.at,
            )
        except ReportIdempotencyConflictError:
            refusal = ConflictError(SafeDetail.IDEMPOTENCY_KEY)
        except ReportTransferQuotaError:
            refusal = RateLimitedError(SafeDetail.TRANSFER_QUOTA)
        except ReportValidationError:
            # Every caller field was validated by the command: a server fault.
            refusal = InternalError()
        else:
            return _Result(
                payload=_transfer_begin_payload(begun.session, replayed=begun.replayed),
                disclosure=unenrolled_disclosure(authorization.at),
                discard_transfer_session_ids=begun.reaped_session_ids,
            )
        raise refusal

    def _reports_transfer_append(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AppendReportTransfer,
    ) -> _Result:
        """`reports.transfer.append` (T8): stage chunk `sequence` of the caller's open session.

        Lock (T5) -> strict Base64 decode (`chunk`) -> the repository's order
        (finalized `transfer_state`, size `chunk` [`max_bytes` past 262,144
        bytes], digest `chunk_sha256`, ledger replay or
        `transfer_chunk_conflict`, `transfer_sequence`, stage, INSERT, count)
        -> the session re-read in the same transaction for its received count.
        A refusal writes nothing.
        """
        staging = self._transfer_staging()
        principal_id = authorization.principal.principal_id
        client_ref = self._transfer_client_ref(authorization)
        transfers = unit_of_work.report_transfers
        refusal: ApplicationError
        try:
            session = transfers.lock_usable(
                command.session_id,
                principal_id=principal_id,
                client_ref=client_ref,
                now=authorization.at,
            )
            data = _transfer_chunk_bytes(command.chunk)
            chunk, replayed = transfers.append_chunk(
                session,
                sequence=command.sequence,
                chunk_sha256=command.chunk_sha256,
                data=data,
                staging=staging,
                now=authorization.at,
            )
            after = transfers.lock_usable(
                command.session_id,
                principal_id=principal_id,
                client_ref=client_ref,
                now=authorization.at,
            )
        except ReportTransferNotFoundError:
            refusal = NotFoundError()
        except ReportTransferConflictError as error:
            refusal = _transfer_conflict(error)
        except ReportValidationError as error:
            refusal = _transfer_refusal(error)
        except ReportTransferStagingError:
            refusal = InternalError()
        else:
            return _Result(
                payload=_transfer_append_payload(after, chunk, replayed=replayed),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        raise refusal

    def _reports_transfer_finalize(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: FinalizeReportTransfer,
    ) -> _Result:
        """`reports.transfer.finalize` (T9, T11): verify a complete session, mint its token.

        Under the decode permit `_run` holds (T12). Lock (T5) -> finalized
        `transfer_state` -> incomplete `transfer_incomplete` -> every staged
        chunk read and verified, the whole size and digest the declaration's
        (else `transfer`) -> the one content pipeline (a refusal is `transfer`,
        `max_bytes` for a size rule) -> a fresh one-use token whose digest
        alone is stored. A refusal writes nothing; a staging failure is
        `internal_error`. The token is in this answer only, never again.
        """
        staging = self._transfer_staging()
        transfers = unit_of_work.report_transfers
        refusal: ApplicationError
        try:
            session = transfers.lock_usable(
                command.session_id,
                principal_id=authorization.principal.principal_id,
                client_ref=self._transfer_client_ref(authorization),
                now=authorization.at,
            )
            if session.state is TransferState.FINALIZED:
                raise ReportTransferConflictError("transfer_state")
            if not session.complete:
                raise ReportTransferConflictError("transfer_incomplete")
            staged = transfers.staged_bytes(session, staging=staging)
            content = content_from_staged(
                session.format,
                session.encoding,
                staged,
                max_decoded=self._report_content_decode_limit,
            )
            del staged
            content_token, token_digest = mint_content_token()
            finalized = transfers.finalize(session, token_digest=token_digest, now=authorization.at)
        except ReportTransferNotFoundError:
            refusal = NotFoundError()
        except ReportTransferConflictError as error:
            refusal = _transfer_conflict(error)
        except ReportTransferDigestError:
            refusal = InvalidRequestError(SafeDetail.TRANSFER)
        except ReportValidationError as error:
            refusal = _transfer_refusal(error)
        except ReportTransferStagingError:
            refusal = InternalError()
        else:
            return _Result(
                payload=_transfer_finalize_payload(finalized, content, content_token=content_token),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        raise refusal

    def _reports_transfer_abort(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: AbortReportTransfer,
    ) -> _Result:
        """`reports.transfer.abort` (T17): end the caller's open or finalized session.

        The caller's own aborted session replays (`replayed: true`); expired,
        consumed, foreign or unknown is `not_found`. After the commit its
        staged chunks are discarded, best effort (`_run`).
        """
        self._transfer_staging()
        try:
            session, replayed = unit_of_work.report_transfers.abort(
                command.session_id,
                principal_id=authorization.principal.principal_id,
                client_ref=self._transfer_client_ref(authorization),
                now=authorization.at,
            )
        except ReportTransferNotFoundError:
            raise NotFoundError() from None
        return _Result(
            payload={
                "session_id": session.session_id,
                "state": TransferState.ABORTED.value,
                "replayed": replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at),
            discard_transfer_session_ids=(session.session_id,),
        )

    def _reports_transfer_read_chunk(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadReportTransferChunk,
    ) -> _Result:
        """`reports.transfer.read_chunk` (T15): a verified byte range of one standalone version.

        Visibility exactly as `reports.read` (`_reports_read_standalone`):
        foreign, nonexistent and (without `include_withdrawn`) withdrawn are the
        one `not_found` on `artifact_id`. `decoded` is the bytes
        `decoded_sha256` names; `original` the gzip bytes of a `gzip+base64`
        version, else the decoded bytes. Inline bytes are re-digested whole on
        every call; a `managed_blob` part is streamed whole through its checks
        by the store, keeping only the range. A part that does not verify (or a
        blob without a store) is `internal_error`, no bytes; an `offset` at or
        past the part's end is `invalid_request` (`offset`).
        """
        refusal: ApplicationError
        try:
            stored = unit_of_work.general_reports.read_version(
                command.report_id,
                principal_id=authorization.principal.principal_id,
                version_id=command.version_id,
                version_number=command.version_number,
            )
        except ReportIntegrityError:
            refusal = InternalError()
        else:
            if stored is not None and (
                command.include_withdrawn or stored.root.lifecycle_state is LifecycleState.ACTIVE
            ):
                return _Result(
                    payload=self._transfer_read_range(stored, command),
                    disclosure=unenrolled_disclosure(authorization.at),
                )
            refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        raise refusal

    def _transfer_read_range(
        self, stored: StoredReportVersion, command: ReadReportTransferChunk
    ) -> dict[str, Any]:
        facts = stored.content
        original = command.part == ReportContentPart.ORIGINAL.value and (
            facts.encoding is ContentEncoding.GZIP_BASE64
        )
        if original:
            part, total, digest = (
                ReportContentPart.ORIGINAL,
                facts.original_byte_count,
                facts.original_sha256,
            )
        else:
            # Identity: the original IS the decoded bytes (one stored part).
            part, total, digest = (
                ReportContentPart.DECODED,
                facts.decoded_byte_count,
                facts.decoded_sha256,
            )
        if command.offset >= total:
            raise InvalidRequestError(SafeDetail.OFFSET)
        if stored.storage_kind is StorageKind.MANAGED_BLOB:
            store = self._report_content_store
            if store is None:
                raise InternalError()
            try:
                chunk = store.read_range(
                    stored.content_id,
                    part,
                    offset=command.offset,
                    length=command.length,
                    expected_sha256=digest,
                    expected_byte_count=total,
                )
            except (ReportContentStoreError, ReportIntegrityError):
                raise InternalError() from None
        else:
            whole = facts.original if original else facts.decoded
            if whole is None or len(whole) != total or hashlib.sha256(whole).hexdigest() != digest:
                raise InternalError()
            chunk = whole[command.offset : command.offset + command.length]
        end = command.offset + len(chunk)
        eof = end == total
        return {
            "plane": "standalone",
            "report_id": stored.root.report_id,
            "version_id": stored.version.version_id,
            "version_number": stored.version.version_number,
            "part": command.part,
            "offset": command.offset,
            "byte_count": len(chunk),
            "chunk": base64.b64encode(chunk).decode("ascii"),
            "chunk_sha256": hashlib.sha256(chunk).hexdigest(),
            "total_byte_count": total,
            "part_sha256": digest,
            "eof": eof,
            "next_offset": None if eof else end,
        }

    def _reports_retention_get(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetReportRetention,
    ) -> _Result:
        """`reports.retention.get`: the policy, its history and one report's eligibility.

        Eligibility is evaluated at the request clock (`authorization.at`); a
        foreign or missing `report_id` is `not_found` on `artifact_id`.
        """
        _custody_authority(authorization)
        principal_id = authorization.principal.principal_id
        repository = unit_of_work.general_reports
        refusal: ApplicationError
        try:
            view = repository.retention_policy(
                principal_id=principal_id, history_limit=command.resolved_history_limit
            )
            eligibility = (
                None
                if command.report_id is None
                else report_purge_eligibility(
                    repository, command.report_id, principal_id=principal_id, now=authorization.at
                )
            )
        except (ReportValidationError, ReportIntegrityError):
            # A stored ledger the pure evaluation refuses is a server fault, and
            # so is an `eligible_at` past year 9999 (`ReportRetentionOverflowError`
            # is a `ReportValidationError`; WP08).
            refusal = InternalError()
        else:
            if command.report_id is not None and eligibility is None:
                raise NotFoundError(SafeDetail.ARTIFACT_ID)
            return _Result(
                payload=_retention_get_payload(
                    view, report_id=command.report_id, eligibility=eligibility
                ),
                disclosure=unenrolled_disclosure(authorization.at),
            )
        raise refusal

    def _reports_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetGeneralReportHistory,
    ) -> _Result:
        """`reports.history`: one oldest-first page of versions or lifecycle events (D9).

        A report that is not `active` answers `not_found` unless
        `include_withdrawn`, exactly as the standalone read; foreign and
        missing are the same `not_found`. A manifest that no longer matches its
        rows is `internal_error`, never returned.
        """
        principal_id = authorization.principal.principal_id
        reports = unit_of_work.general_reports
        refusal: ApplicationError
        page: (
            ReportHistoryPage[ReportVersionSummary]
            | ReportHistoryPage[ReportLifecycleEventRecord]
            | None
        )
        try:
            if command.entries is HistoryEntries.VERSIONS:
                page = reports.version_history(
                    command.report_id,
                    principal_id=principal_id,
                    after_version_id=command.after,
                    page_size=command.resolved_page_size,
                    include_manifests=command.include_manifests,
                )
            else:
                page = reports.lifecycle_history(
                    command.report_id,
                    principal_id=principal_id,
                    after_event_id=command.after,
                    page_size=command.resolved_page_size,
                )
        except ReportValidationError as error:
            refusal = report_revision_refusal(error)
            if error.field == "cursor" and not self._history_root_visible(
                reports, command, principal_id
            ):
                # Root visibility outranks the cursor (WP04 C11(1)): a withdrawn
                # report the caller did not ask for, or a missing or foreign one,
                # is `not_found` whatever cursor was sent, so a cursor refusal
                # never says the report is there.
                refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        except ReportIntegrityError:
            refusal = InternalError()
        else:
            if page is not None and (
                command.include_withdrawn or page.root.lifecycle_state is LifecycleState.ACTIVE
            ):
                return _Result(
                    payload=_general_history_payload(page),
                    disclosure=unenrolled_disclosure(authorization.at),
                )
            refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        raise refusal

    @staticmethod
    def _history_root_visible(
        reports: GeneralReportRepository, command: GetGeneralReportHistory, principal_id: str
    ) -> bool:
        """Whether `reports.history` may answer about the root at all (WP04 C11(1)).

        The root, read without a cursor through the same Principal-scoped
        lifecycle ledger (one event at most): visible when it is the caller's
        and `active`, or withdrawn and `include_withdrawn` was asked for.
        """
        probe = reports.lifecycle_history(command.report_id, principal_id=principal_id, page_size=1)
        return probe is not None and (
            command.include_withdrawn or probe.root.lifecycle_state is LifecycleState.ACTIVE
        )

    def _reports_read_standalone(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadIntelligenceArtifact,
    ) -> _Result:
        refusal: ApplicationError
        try:
            stored = unit_of_work.general_reports.read_version(
                command.report_id,
                principal_id=authorization.principal.principal_id,
                version_id=command.version_id,
                version_number=command.version_number,
            )
        except ReportIntegrityError:
            # The stored bytes no longer match their digests: refused, never
            # returned. A server fault, not something the caller can correct.
            refusal = InternalError()
        else:
            if stored is not None and (
                command.include_withdrawn or stored.root.lifecycle_state is LifecycleState.ACTIVE
            ):
                try:
                    readable = self._readable_report_version(
                        stored, include_body=command.include_body
                    )
                except (ReportContentStoreError, ReportIntegrityError):
                    # WP05 C5: a stored object that is missing or no longer
                    # matches its row is a server fault; nothing of it -- no
                    # body, path or digest -- is returned or named.
                    raise InternalError() from None
                return _Result(
                    payload=_general_read_payload(
                        readable,
                        include_body=command.include_body,
                        include_manifest=command.include_manifest,
                    ),
                    disclosure=unenrolled_disclosure(authorization.at),
                )
            # Foreign, nonexistent and (without `include_withdrawn`) withdrawn
            # all answer exactly as a missing pipeline artifact does.
            refusal = NotFoundError(SafeDetail.ARTIFACT_ID)
        raise refusal

    def _readable_report_version(
        self, stored: StoredReportVersion, *, include_body: bool
    ) -> StoredReportVersion:
        """An inline version as read; a `managed_blob` one verified through the store (C5).

        A `managed_blob` version in a process composed without a store cannot
        be verified, so it is refused as a missing object would be.
        """
        if stored.storage_kind is not StorageKind.MANAGED_BLOB:
            return stored
        if self._report_content_store is None:
            raise ReportIntegrityError()
        return _verified_blob_version(self._report_content_store, stored, include_body=include_body)

    def _reports_read(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ReadIntelligenceArtifact,
    ) -> _Result:
        if command.standalone:
            return self._reports_read_standalone(unit_of_work, authorization, command)
        artifact = read_artifact(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            artifact_id=command.report_id,
        )
        payload: dict[str, Any] = {
            "report_id": artifact.artifact_id,
            "report_run_id": artifact.producer_run_id,
            "cycle_run_id": artifact.cycle_run_id,
            "focus_area_id": None
            if artifact.focus_area_id is None
            else artifact.focus_area_id.value,
            "stage": artifact.stage.value,
            "artifact_kind": str(artifact.artifact_kind),
            "source_lane": None if artifact.source_lane is None else artifact.source_lane.value,
            "report_date": artifact.report_date.isoformat(),
            "title": artifact.title,
            "artifact_state": artifact.artifact_state.value,
            "content_sha256": artifact.content_sha256,
            "content_bytes": artifact.content_bytes,
            "committed_at": format_rfc3339(artifact.committed_at),
            "version": artifact.version,
            "supersedes_report_id": artifact.supersedes_artifact_id,
            "dependency_report_ids": [
                dependency.upstream_artifact_id for dependency in artifact.dependencies
            ],
            "provenance": [
                {
                    "source_system": ref.source_system,
                    "source_ref": ref.source_ref,
                    "relation": ref.relation.value,
                    "source_url": ref.source_url,
                }
                for ref in artifact.provenance
            ],
        }
        if command.include_body:
            payload["body_markdown"] = artifact.body_markdown
        if artifact.structured_content is not None:
            payload["structured_content"] = artifact.structured_content
        return _Result(payload=payload, disclosure=unenrolled_disclosure(authorization.at))

    def _reports_latest(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetLatestIntelligenceArtifact,
    ) -> _Result:
        artifact = latest_artifact(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            cycle_run_id=command.cycle_run_id,
            stage=command.stage,
            artifact_kind=command.artifact_kind,
            focus_area_id=command.focus_area_id,
            source_lane=command.source_lane,
            report_date=None
            if command.report_date is None
            else date.fromisoformat(command.report_date),
        )
        return _Result(
            payload={
                "report_id": artifact.artifact_id,
                "cycle_run_id": artifact.cycle_run_id,
                "stage": artifact.stage.value,
                "artifact_kind": str(artifact.artifact_kind),
                "focus_area_id": None
                if artifact.focus_area_id is None
                else artifact.focus_area_id.value,
                "source_lane": None if artifact.source_lane is None else artifact.source_lane.value,
                "content_sha256": artifact.content_sha256,
                "artifact_state": artifact.artifact_state.value,
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _reports_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListIntelligenceArtifacts,
    ) -> _Result:
        if command.plane is not ReportPlane.INTELLIGENCE:
            return self._reports_catalog(unit_of_work, authorization, command)
        page_size = self._page_size(command.page_size)
        after_committed_at = None
        after_artifact_id = None
        if command.cursor is not None:
            try:
                cursor_artifact = read_artifact(
                    self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
                    principal_id=authorization.principal.principal_id,
                    artifact_id=command.cursor,
                )
            except NotFoundError:
                raise InvalidRequestError(SafeDetail.CURSOR) from None
            after_committed_at = cursor_artifact.committed_at
            after_artifact_id = cursor_artifact.artifact_id
        found = list_artifacts(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            cycle_run_id=command.cycle_run_id,
            stage=command.stage,
            artifact_kind=command.artifact_kind,
            focus_area_id=command.focus_area_id,
            source_lane=command.source_lane,
            report_date=None
            if command.report_date is None
            else date.fromisoformat(command.report_date),
            include_superseded=command.include_superseded,
            page_size=page_size + 1,
            after_committed_at=after_committed_at,
            after_artifact_id=after_artifact_id,
        )
        truncated = len(found) > page_size
        page = found[:page_size]
        return _Result(
            payload={
                "items": [
                    {
                        "report_id": artifact.artifact_id,
                        "cycle_run_id": artifact.cycle_run_id,
                        "stage": artifact.stage.value,
                        "artifact_kind": str(artifact.artifact_kind),
                        "focus_area_id": None
                        if artifact.focus_area_id is None
                        else artifact.focus_area_id.value,
                        "source_lane": None
                        if artifact.source_lane is None
                        else artifact.source_lane.value,
                        "title": artifact.title,
                        "content_sha256": artifact.content_sha256,
                        "artifact_state": artifact.artifact_state.value,
                    }
                    for artifact in page
                ],
                "next_cursor": page[-1].artifact_id if truncated and page else None,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=page[-1].artifact_id if truncated and page else None,
                ),
            ),
        )

    def _reports_search(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SearchIntelligenceArtifacts,
    ) -> _Result:
        if command.plane is not ReportPlane.INTELLIGENCE:
            return self._reports_catalog(unit_of_work, authorization, command)
        page_size = self._page_size(command.page_size)
        found = search_artifacts(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            query=command.query,
            cycle_run_id=command.cycle_run_id,
            stage=command.stage,
            artifact_kind=command.artifact_kind,
            focus_area_id=command.focus_area_id,
            source_lane=command.source_lane,
            page_size=page_size,
        )
        return _Result(
            payload={
                "items": [
                    {
                        "report_id": artifact.artifact_id,
                        "title": artifact.title,
                        "snippet": snippet,
                        "cycle_run_id": artifact.cycle_run_id,
                        "stage": artifact.stage.value,
                        "artifact_kind": str(artifact.artifact_kind),
                    }
                    for artifact, snippet in found
                ]
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _reports_catalog(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListIntelligenceArtifacts | SearchIntelligenceArtifacts,
    ) -> _Result:
        """`reports.list`/`reports.search` in the `standalone` or `all` plane (WP04 C2-C6).

        The cursor is decoded against the digest of this very request (the
        authorized Principal included), so a token from another request,
        Principal, plane, filter set, query or page size is `invalid_request`
        on `cursor`. Each plane is read with `page_size + 1` rows strictly
        after the same position; `all` merges the two by the one order key and
        keeps `page_size`. A next cursor is issued iff a row remains. No count.
        """
        principal_id = authorization.principal.principal_id
        search = isinstance(command, SearchIntelligenceArtifacts)
        operation = CatalogOperation.SEARCH if search else CatalogOperation.LIST
        plane = command.plane
        filters = command.catalog_filters()
        query = command.search_query() if isinstance(command, SearchIntelligenceArtifacts) else None
        page_size = command.catalog_page_size
        binding = binding_digest(
            operation=operation,
            principal_id=principal_id,
            plane=plane,
            filters=filters,
            query=query,
            page_size=page_size,
        )
        after: CatalogCursor | None = None
        refusal: InvalidRequestError | None = None
        if command.cursor is not None:
            try:
                after = CatalogCursor.decode(
                    command.cursor, operation=operation, plane=plane, binding=binding
                )
            except ReportValidationError as error:
                refusal = catalog_refusal(error)
        if refusal is not None:
            # Raised outside the handler: the token never rides along as context.
            raise refusal
        limit = page_size + 1
        rows: list[tuple[_CatalogKey, dict[str, Any]]] = [
            (
                _catalog_order_key(entry.rank, entry.created_at, entry.report_id),
                _standalone_catalog_item(entry, search=search),
            )
            for entry in unit_of_work.general_reports.catalog_page(
                principal_id=principal_id,
                filters=filters,
                query=query,
                after=after,
                limit=limit,
            )
        ]
        if plane is ReportPlane.ALL:
            store = cast(IntelligenceStore, self._intelligence_store(unit_of_work, authorization))
            rows.extend(
                (
                    _catalog_order_key(rank, artifact.committed_at, artifact.artifact_id),
                    _intelligence_catalog_item(artifact, snippet, search=search),
                )
                for artifact, rank, snippet in store.catalog_page(
                    principal_id, filters=filters, query=query, after=after, limit=limit
                )
            )
            rows.sort(key=lambda row: row[0], reverse=True)
        truncated = len(rows) > page_size
        page = rows[:page_size]
        next_cursor: str | None = None
        if truncated and page:
            rank, sort_time, report_id = page[-1][0]
            next_cursor = CatalogCursor(
                binding=binding,
                sort_time=sort_time,
                report_id=report_id,
                rank=rank if search else None,
            ).encode()
        return _Result(
            payload={
                "plane": plane.value,
                "items": [item for _key, item in page],
                "next_cursor": next_cursor,
            },
            disclosure=unenrolled_disclosure(
                authorization.at,
                truncation=Truncation(
                    is_truncated=truncated,
                    reason="page_size_reached" if truncated else None,
                    next_cursor=next_cursor,
                ),
            ),
        )

    def _reports_resolve_set(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ResolveIntelligenceSet,
    ) -> _Result:
        payload = resolve_set(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            cycle_run_id=command.cycle_run_id,
            set_id=command.set_id,
            focus_area_id=command.focus_area_id,
        )
        return _Result(payload=payload, disclosure=unenrolled_disclosure(authorization.at))

    def _reports_types_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateReportType,
    ) -> _Result:
        registration = register_report_type(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            artifact_kind=command.artifact_kind,
            stage=command.stage,
            description=command.description,
            display_name=command.display_name,
            at=authorization.at,
        )
        return _Result(
            payload={
                **_report_type_payload(registration.definition),
                "created": registration.created,
                "replayed": registration.replayed,
            },
            disclosure=unenrolled_disclosure(authorization.at),
        )

    def _reports_types_list(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ListReportTypes,
    ) -> _Result:
        definitions = registered_report_types(
            self._intelligence_store(unit_of_work, authorization),  # type: ignore[arg-type]
            principal_id=authorization.principal.principal_id,
            stage=command.stage,
        )
        return _Result(
            payload={"report_types": [_report_type_payload(item) for item in definitions]},
            disclosure=unenrolled_disclosure(authorization.at),
        )

    # ---- WP-RI-B: producers and governed identity correction ----------------
    #
    # Six handlers, and every rule they enforce lives somewhere else. Which
    # payload fields a proposal kind admits, what a dedupe digest is over, what a
    # candidate memory's classification floor is, what identity correction blocks
    # on and what its effect ledger records are all `EntityGovernanceService`',
    # `RelationshipMemoryProposalService`'s and `IdentityCorrectionService`'s, so
    # a second copy here could not disagree with them.
    #
    # What this file supplies is the four things a caller may not: the Principal,
    # the clock, the correlation and audit references the authorization already
    # resolved, and -- for the two producer paths -- the proposal method. None of
    # the six commands has a field for any of them.

    #: Producer provenance is injected by composition and keyed by the exact
    #: authenticated Principal. Commands carry no origin fields. An unregistered
    #: producer is refused, and a local-model registration must name the exact
    #: model and version.
    def _proposal_origin(
        self, authorization: Authorization
    ) -> tuple[EntityProposalMethod, str, str | None, str | None]:
        """What the server will record as having produced an entity proposal.

        The only input is the server-created authorization. The immutable
        registry resolves its authenticated Principal; no command field can
        select or alter provenance.
        """
        try:
            origin = self._producer_origins.resolve(authorization.principal)
        except ProducerOriginError:
            raise DeniedError() from None
        return (
            EntityProposalMethod(origin.method),
            origin.method_version,
            origin.model_id,
            origin.model_version,
        )

    def _memory_proposal_origin(self, authorization: Authorization) -> MemoryProposalOrigin:
        """What the server will record as having produced a candidate memory.

        Uses the same immutable Principal registration as entity proposals.
        """
        try:
            origin = self._producer_origins.resolve(authorization.principal)
        except ProducerOriginError:
            raise DeniedError() from None
        return MemoryProposalOrigin(
            method=MemoryProposalMethod(origin.method),
            method_version=origin.method_version,
            model_id=origin.model_id,
            model_version=origin.model_version,
        )

    def _operator_authority(self, authorization: Authorization) -> bool:
        """Whether the acting context is the authenticated operator.

        **The one place a handler reads `is_operator`, and it decides nothing.**
        Whether an operator-only capability may run at all was decided by
        `domain.policy.decision.evaluate`, which denies every non-operator caller
        of a member of `_OPERATOR_ONLY` before a handler exists. What this reports
        is the authenticated fact, to services whose own rules are the decision:
        `IdentityCorrectionService` refuses without it and
        `EntityProposalReviewService` refuses an escalated case without it.

        Derived rather than passed as `True` at the merge call sites, and the
        difference is load-bearing rather than stylistic. A hard-coded `True`
        would be correct today and would silently stop being correct the moment
        `entities.merge` left `_OPERATOR_ONLY` -- which is exactly the mutation
        operator §30 requires a test to catch. Derived, the code fails closed
        under that mutation and the service's own refusal becomes reachable
        instead of dead.
        """
        return authorization.principal.is_operator

    def _identity_correction_plane(self) -> None:
        """Refuse when this build has not enabled governed identity correction.

        The same floor `_entity_writes` is, one switch narrower, and it exists for
        the same reason: `available_capabilities` withholds governed merge and
        split, and two readers consult it -- `capabilities.get` and the MCP tool
        list -- while the HTTP transport consults neither, routing by path segment
        straight into `_HANDLERS`.

        `_entity_writes()` first, so a build that turned this on without the
        gates below it refuses on the lowest one that is off rather than on this
        one. `Settings._check` refuses that configuration at startup, so the
        ordering here is what holds for a process composed some other way -- a
        test double, an embedded build -- rather than a second copy of a rule the
        settings already enforce.

        `unsupported` and not `denied`: a process without the switch has no
        governed identity correction, which is a fact about the build. Who may
        call it is the separate question `_OPERATOR_ONLY` answers, and a caller
        without operator authority is denied by policy before reaching here.
        """
        self._entity_writes()
        if not self._relationship_identity_correction_enabled:
            raise UnsupportedError()

    def _entities_proposals_create(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: CreateEntityProposal,
    ) -> _Result:
        """`entities.proposals.create`: ask for a change, and perform none.

        The producer's whole write surface on this plane. What comes back says
        what was recorded, what it will need before it can be accepted, and
        whether this request created it or found the same thing already open,
        plus the server-minted canonical review case and its initial version.

        **The receipt is the audit event, not a mutation ledger row.**
        `entities.proposals.create` writes no `entity_mutation_events` row and
        should not: `MutationRecordFamily` enumerates the canonical record classes
        this plane can mutate, and its own docstring is what a proposal is not --
        a proposal changes nothing, so a family for it would make the ledger a log
        of requests as well as of facts. Every capability already writes an
        `audit_events` row before its handler runs, and `authorization.audit_id`
        is that row. So the contract's audit/receipt field is `audit_id`, which is
        the same field every non-mutating capability answers with, and no enum
        gains a member that contradicts its own definition.
        """
        self._entity_writes()
        request_digest, replayed = _reserve_relationship_write(unit_of_work, authorization, command)
        if replayed is not None:
            if replayed.result_family != "entity_proposal":
                raise InternalError()
            return _Result(
                payload={
                    "proposal_id": replayed.result_id,
                    "proposal_version": replayed.result_version,
                    "kind": replayed.result_subtype,
                    "state": replayed.result_state,
                    "review_requirement": replayed.result_requirement,
                    "review_case_id": replayed.result_secondary_id,
                    "review_version": 0,
                    "dedupe_sha256": replayed.result_digest,
                    "evidence_refs": [
                        {
                            "role": link.role,
                            **(
                                {"entity_observation_id": link.entity_observation_id}
                                if link.entity_observation_id is not None
                                else {"capture_span_id": link.capture_span_id}
                                if link.capture_span_id is not None
                                else {"knowledge_id": link.knowledge_id}
                            ),
                        }
                        for link in replayed.evidence
                    ],
                    "proposed_at": format_rfc3339(cast("datetime", replayed.result_at)),
                    "created": replayed.result_created,
                    "audit_id": replayed.audit_id,
                },
                disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
            )
        method, method_version, model_id, model_version = self._proposal_origin(authorization)
        with _translated(), _entity_governance_translated():
            admission = EntityGovernanceService(unit_of_work.entities).propose(
                authorization.principal.principal_id,
                kind=command.kind,
                payload=cast("Mapping[str, str | bool]", command.payload),
                observation_ids=(),
                proposed_by=authorization.principal.principal_id,
                method=method,
                method_version=method_version,
                at=authorization.at,
                evidence=tuple(
                    EntityProposedEvidence(
                        role=EvidenceRole(entry["role"]),
                        entity_observation_id=entry.get("entity_observation_id"),
                        capture_span_id=entry.get("capture_span_id"),
                        knowledge_id=entry.get("knowledge_id"),
                    )
                    for entry in command.evidence
                ),
                expected_target_version=command.expected_target_version,
                model_id=model_id,
                model_version=model_version,
            )
            stored_evidence = unit_of_work.entities.proposal_evidence_links(
                authorization.principal.principal_id, admission.proposal_id
            )
        evidence_refs = [
            {
                "role": link.role.value,
                **(
                    {"entity_observation_id": link.entity_observation_id}
                    if link.entity_observation_id is not None
                    else {"capture_span_id": link.capture_span_id}
                    if link.capture_span_id is not None
                    else {"knowledge_id": cast(str, link.knowledge_id)}
                ),
            }
            for link in stored_evidence
        ]
        result = _Result(
            payload={
                "proposal_id": admission.proposal_id,
                "proposal_version": 1,
                "kind": admission.kind.value,
                "state": admission.state.value,
                "review_requirement": admission.requirement.value,
                "review_case_id": admission.review_case_id,
                "review_version": admission.review_version,
                "dedupe_sha256": admission.dedupe_sha256,
                "evidence_refs": evidence_refs,
                "proposed_at": format_rfc3339(admission.proposed_at),
                "created": admission.created,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
        )
        if self._relationship_reenrichment_enabled and admission.created:
            register_producer_version_observation(
                unit_of_work.reenrichment,
                principal_id=authorization.principal.principal_id,
                proposal_id=admission.proposal_id,
                proposal_version=admission.state.value,
                method=method.value,
                method_version=method_version,
                model_id=model_id,
                model_version=model_version,
                policy_version=authorization.decision.policy_version,
                at=authorization.at,
            )
        _complete_relationship_write(
            unit_of_work,
            authorization,
            command,
            request_digest,
            WriteRequestResult(
                result_family="entity_proposal",
                result_id=admission.proposal_id,
                result_secondary_id=admission.review_case_id,
                result_version=1,
                result_state=admission.state.value,
                result_subtype=admission.kind.value,
                result_requirement=admission.requirement.value,
                result_at=admission.proposed_at,
                result_digest=admission.dedupe_sha256,
                result_created=admission.created,
                audit_id=authorization.audit_id,
                evidence=tuple(
                    WriteRequestEvidence(
                        sequence=link.sequence,
                        role=link.role.value,
                        entity_observation_id=link.entity_observation_id,
                        capture_span_id=link.capture_span_id,
                        knowledge_id=link.knowledge_id,
                    )
                    for link in stored_evidence
                ),
            ),
        )
        return result

    def _relationship_memory_propose(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: ProposeRelationshipMemory,
    ) -> _Result:
        """`relationship_memory.propose`: raise a candidate, and never a memory.

        The subject is read through the entity plane's own Principal-scoped port
        before anything else, which is what keeps a foreign subject
        indistinguishable from an absent one: a caller that cannot read the entity
        gets `None` and the same `not_found`, and never learns which of the two it
        was. `RelationshipMemoryProposalService` re-checks the subject's Principal
        as defence in depth; the scoped read is the first line.

        **The receipt carries no statement**, because `MemoryProposalReceipt` has
        no statement field. A `sensitivity` candidate floors at
        `restricted_local` and the read plane withholds restricted statements from
        search; handing the proposed words back through a producer's receipt would
        be a second channel for exactly the text the accepted form is withheld on.
        """
        self._relationship_memory_plane()
        request_digest, replayed = _reserve_relationship_write(unit_of_work, authorization, command)
        if replayed is not None:
            if replayed.result_family != "memory_proposal":
                raise InternalError()
            return _Result(
                payload={
                    "memory_proposal_id": replayed.result_id,
                    "review_case_id": replayed.result_secondary_id,
                    "subject_entity_id": command.entity_id,
                    "kind": replayed.result_subtype,
                    "state": replayed.result_state,
                    "classification": replayed.result_classification,
                    "method": replayed.result_method,
                    "proposed_at": format_rfc3339(cast("datetime", replayed.result_at)),
                    "evidence_count": replayed.result_count,
                    "dedupe_sha256": replayed.result_digest,
                    "created": replayed.result_created,
                    "audit_id": replayed.audit_id,
                },
                disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEMORY_TRUST_BASIS),
            )
        principal_id = authorization.principal.principal_id
        with _translated(), _memory_translated(), _entity_translated():
            subject = unit_of_work.entities.get(principal_id, command.entity_id)
            if subject is None:
                raise NotFoundError(SafeDetail.SUBJECT_ENTITY_ID)
            receipt = RelationshipMemoryProposalService().propose(
                unit_of_work.relationship_memory_proposals,
                ProposeMemoryCommand(
                    principal_id=principal_id,
                    subject_entity_id=command.entity_id,
                    expected_subject_version=command.expected_entity_version,
                    memory_kind=command.kind,
                    statement=command.statement,
                    structured_value=command.structured_value,
                    context_links=_memory_links(command.context_links),
                    evidence=tuple(
                        ProposedEvidence(
                            role=EvidenceLinkRole(entry["role"]),
                            entity_observation_id=entry.get("entity_observation_id"),
                            capture_span_id=entry.get("capture_span_id"),
                            knowledge_id=entry.get("knowledge_id"),
                        )
                        for entry in command.evidence
                    ),
                ),
                subject=subject,
                origin=self._memory_proposal_origin(authorization),
                at=authorization.at,
            )
        result = _Result(
            payload={
                "memory_proposal_id": receipt.memory_proposal_id,
                "review_case_id": receipt.review_case_id,
                "subject_entity_id": receipt.subject_entity_id,
                "kind": receipt.proposed_kind.value,
                "state": receipt.state.value,
                "classification": receipt.classification.value,
                "method": receipt.method.value,
                "proposed_at": format_rfc3339(receipt.proposed_at),
                "evidence_count": receipt.evidence_count,
                "dedupe_sha256": receipt.dedupe_sha256,
                "created": receipt.created,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_MEMORY_TRUST_BASIS),
        )
        _complete_relationship_write(
            unit_of_work,
            authorization,
            command,
            request_digest,
            WriteRequestResult(
                result_family="memory_proposal",
                result_id=receipt.memory_proposal_id,
                result_secondary_id=receipt.review_case_id,
                result_state=receipt.state.value,
                result_subtype=receipt.proposed_kind.value,
                result_classification=receipt.classification.value,
                result_method=receipt.method.value,
                result_at=receipt.proposed_at,
                result_count=receipt.evidence_count,
                result_digest=receipt.dedupe_sha256,
                result_created=receipt.created,
                audit_id=authorization.audit_id,
            ),
        )
        return result

    def _entities_merge_preview(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PreviewEntityMerge,
    ) -> _Result:
        """`entities.merge.preview`: what a merge would do, bound and stored.

        **No error translation.** `IdentityCorrectionService` raises
        `application.errors` types directly, with the `SafeDetail` decided where
        the failure is understood, which is `errors.py`'s own stated rule.
        Wrapping this call in a `_..._translated()` context manager would
        re-classify decisions that layer already made -- turning, for instance, a
        deliberate `PREVIEW_STALE` into whatever the wrapper maps a conflict to.
        The two producer handlers above wrap, because the services they call raise
        domain errors; this one does not, because the service it calls does not.
        """
        self._identity_correction_plane()
        report = IdentityCorrectionService(
            unit_of_work.entities,
            unit_of_work.relationship_memory,
            stager=unit_of_work.record_events,
        ).preview(
            MergePreviewCommand(
                principal_id=authorization.principal.principal_id,
                survivor_entity_id=command.survivor_entity_id,
                expected_survivor_version=command.expected_survivor_version,
                merged_away=tuple(
                    (str(entry["entity_id"]), cast("int", entry["expected_version"]))
                    for entry in command.merged_away
                ),
                reason=command.reason,
                evidence_refs=command.evidence_refs,
            ),
            at=authorization.at,
            requested_by=authorization.principal.principal_id,
            actor_class=ActorClass.USER,
            has_operator_authority=self._operator_authority(authorization),
        )
        preview = report.preview
        return _Result(
            payload={
                "preview_id": preview.preview_id,
                "preview_token": preview.preview_digest,
                "conflict_digest": preview.conflict_digest,
                "plan_digest": preview.plan_digest,
                "expires_at": format_rfc3339(preview.expires_at),
                "affected_groups": [
                    {
                        "family": group.family.value,
                        "disposition": group.disposition.value,
                        "record_count": group.record_count,
                    }
                    for group in report.groups
                ],
                "blockers": [_identity_conflict_view(item) for item in report.blockers],
                "conflicts": [_identity_conflict_view(item) for item in report.conflicts],
                "required_choices": list(report.required_choices),
                "projected_effects": [
                    {
                        "family": draft.family.value,
                        "record_id": draft.record_id,
                        "kind": draft.kind.value,
                    }
                    for draft in report.projected_effects
                ],
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
        )

    def _entities_merge(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: MergeEntities,
    ) -> _Result:
        """`entities.merge`: perform the merge the preview described, or refuse.

        **The idempotency key is derived here and never sent.** Operator §23 keeps
        it out of a remote caller's hands and §26 makes it server-owned, and
        `REMOTE_OWNED_PAYLOAD_FIELDS` refuses one that arrives anyway -- but
        something still has to choose it. It is derived from the capability, the
        Principal and the preview, which is the operation's identity: a preview is
        consumable once, so one preview is one operation. An identical retry
        therefore produces the same key and replays; a materially different
        request against the same preview produces the same key and a different
        request digest, which is the conflict §23 asks for. Deriving it here
        rather than at the remote boundary is what makes that true on local MCP,
        remote MCP and HTTP alike instead of on one transport.

        **The preview token is not this key**, which §23 states as a rule: the
        digest says "the world is still what I was shown" and the key says "this
        is the request I already made". The key is over the preview *identifier*,
        which the caller cannot forge into another operation's -- a preview it
        does not own is refused as absent before the key is consulted.

        No error translation, for the reason `_entities_merge_preview` gives.
        """
        self._identity_correction_plane()
        principal_id = authorization.principal.principal_id
        receipt = IdentityCorrectionService(
            unit_of_work.entities,
            unit_of_work.relationship_memory,
            stager=unit_of_work.record_events,
        ).apply(
            MergeCommand(
                principal_id=principal_id,
                preview_id=command.preview_id,
                preview_digest=command.preview_digest,
                idempotency_key=_merge_idempotency_key(principal_id, command.preview_id),
                reason=command.reason,
                evidence_refs=command.evidence_refs,
                choices=tuple(
                    sorted(
                        (str(entry["record_id"]), ConflictChoice(entry["choice"]))
                        for entry in command.choices
                    )
                ),
            ),
            at=authorization.at,
            correlation_id=authorization.correlation_id,
            audit_id=authorization.audit_id,
            performed_by=principal_id,
            actor_class=ActorClass.USER,
            has_operator_authority=self._operator_authority(authorization),
        )
        operation = receipt.operation
        if not receipt.replayed:
            if operation.effects_digest is None:  # pragma: no cover - completed operation invariant
                raise InternalError()
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.CORRECTED_IDENTITY,
                operation.identity_operation_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.IDENTITY_OPERATION,
                        operation.identity_operation_id,
                        operation.effects_digest,
                    ),
                ),
            )
        return _Result(
            payload={
                "identity_operation_id": operation.identity_operation_id,
                "state": operation.state.value,
                "survivor_entity_id": operation.survivor_entity_id,
                "merged_entity_ids": list(operation.merged_entity_ids),
                "preview_id": operation.preview_id,
                "completed_at": (
                    None
                    if operation.completed_at is None
                    else format_rfc3339(operation.completed_at)
                ),
                "replayed": receipt.replayed,
                "effects": [
                    {
                        "effect_id": effect.effect_id,
                        "sequence": effect.sequence,
                        "family": effect.family.value,
                        "record_id": effect.record_id,
                        "kind": effect.kind.value,
                    }
                    for effect in receipt.effects
                ],
                "receipt_id": operation.receipt_id,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
            reenrichment_cause_id=(
                operation.identity_operation_id if not receipt.replayed else None
            ),
        )

    def _entities_identity_history(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: GetEntityIdentityHistory,
    ) -> _Result:
        """`entities.identity_history`: one bounded authoritative ledger page."""
        self._entity_plane()
        principal_id = authorization.principal.principal_id
        with _translated():
            entity = unit_of_work.entities.get(principal_id, command.entity_id)
        if entity is None:
            raise NotFoundError(SafeDetail.TARGET_ID)
        repository = cast("IdentityHistoryQuery", unit_of_work.identity_history)
        try:
            page = IdentityHistoryService().history(
                repository,
                principal_id=principal_id,
                entity_id=command.entity_id,
                page_size=command.page_size,
                after=command.after,
            )
        except IdentityHistoryCursorError:
            raise InvalidRequestError(SafeDetail.CURSOR) from None
        return _Result(
            payload={
                "entity_id": page.entity_id,
                "entries": [
                    {
                        "history_id": entry.history_id,
                        "occurred_at": format_rfc3339(entry.occurred_at),
                        "source": entry.source.value,
                        "operation": entry.operation.value,
                        "involved_entity_ids": list(entry.involved_entity_ids),
                        "changes": [
                            {
                                "family": change.family,
                                "record_id": change.record_id,
                                "effect_kind": change.effect_kind,
                                "before_state": change.before_state,
                                "after_state": change.after_state,
                            }
                            for change in entry.changes
                        ],
                        "actor_class": entry.actor_class,
                        "actor_id": entry.actor_id,
                        "authority": entry.authority,
                        "correlation_id": entry.correlation_id,
                        "audit_id": entry.audit_id,
                        "reason": entry.reason,
                        # Governed lineage. Both are opaque identifiers, and
                        # both are null on the sources that have no governed
                        # operation behind them.
                        "source_identity_operation_id": entry.source_identity_operation_id,
                        "receipt_id": entry.receipt_id,
                    }
                    for entry in page.entries
                ],
                "is_truncated": page.is_truncated,
                "next_cursor": page.next_cursor,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
        )

    def _entities_split_preview(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: PreviewEntitySplit,
    ) -> _Result:
        """`entities.split.preview`: persist the exact inverse plan for one merge."""
        self._identity_correction_plane()
        report = IdentityCorrectionService(
            unit_of_work.entities,
            unit_of_work.relationship_memory,
            stager=unit_of_work.record_events,
        ).split_preview(
            SplitPreviewCommand(
                principal_id=authorization.principal.principal_id,
                source_identity_operation_id=command.source_identity_operation_id,
                reason=command.reason,
                evidence_refs=command.evidence_refs,
            ),
            at=authorization.at,
            requested_by=authorization.principal.principal_id,
            actor_class=ActorClass.USER,
            has_operator_authority=self._operator_authority(authorization),
        )
        preview = report.preview
        return _Result(
            payload={
                "preview_id": preview.preview_id,
                "preview_token": preview.preview_digest,
                "plan_digest": preview.plan_digest,
                "source_identity_operation_id": report.source_operation.identity_operation_id,
                "expires_at": format_rfc3339(preview.expires_at),
                "projected_effects": [
                    {
                        "family": draft.family.value,
                        "record_id": draft.record_id,
                        "kind": draft.kind.value,
                    }
                    for draft in report.projected_effects
                ],
                # The questions this preview could not answer for itself, each
                # with the answers it admits. `entities.split` refuses until
                # every one of them carries exactly one; a record that is absent
                # from here is one the merge ledger proves, and it is restored
                # without an operator ever choosing anything about it.
                "ambiguities": [
                    {
                        "ambiguity_id": ambiguity.ambiguity_id,
                        "record_family": ambiguity.record_family.value,
                        "record_id": ambiguity.record_id,
                        "ambiguity_reason": ambiguity.reason,
                        "allowed_dispositions": list(ambiguity.allowed_dispositions),
                        "allowed_target_entity_ids": list(ambiguity.allowed_target_entity_ids),
                        "evidence_summary": dict(ambiguity.evidence_summary),
                    }
                    for ambiguity in report.ambiguities
                ],
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
        )

    def _entities_split(
        self,
        unit_of_work: UnitOfWork,
        authorization: Authorization,
        command: SplitEntity,
    ) -> _Result:
        """`entities.split`: consume one exact preview and append its inverse."""
        self._identity_correction_plane()
        principal_id = authorization.principal.principal_id
        receipt = IdentityCorrectionService(
            unit_of_work.entities,
            unit_of_work.relationship_memory,
            stager=unit_of_work.record_events,
        ).split_apply(
            SplitCommand(
                principal_id=principal_id,
                preview_id=command.preview_id,
                preview_digest=command.preview_digest,
                idempotency_key=_split_idempotency_key(principal_id, command.preview_id),
                reason=command.reason,
                evidence_refs=command.evidence_refs,
                dispositions=tuple(
                    SplitDisposition(
                        ambiguity_id=str(entry["ambiguity_id"]),
                        disposition=AmbiguityDisposition(entry["disposition"]),
                        target_entity_id=(
                            None
                            if entry.get("target_entity_id") is None
                            else str(entry["target_entity_id"])
                        ),
                    )
                    for entry in command.dispositions
                ),
            ),
            at=authorization.at,
            correlation_id=authorization.correlation_id,
            audit_id=authorization.audit_id,
            performed_by=principal_id,
            actor_class=ActorClass.USER,
            has_operator_authority=self._operator_authority(authorization),
        )
        operation = receipt.operation
        if not receipt.replayed:
            if operation.effects_digest is None:  # pragma: no cover - completed operation invariant
                raise InternalError()
            self._register_reenrichment(
                unit_of_work,
                authorization,
                ReenrichmentTrigger.CORRECTED_IDENTITY,
                operation.identity_operation_id,
                (
                    ReenrichmentSubject(
                        ReenrichmentSubjectKind.IDENTITY_OPERATION,
                        operation.identity_operation_id,
                        operation.effects_digest,
                    ),
                ),
            )
        return _Result(
            payload={
                "identity_operation_id": operation.identity_operation_id,
                "state": operation.state.value,
                "source_identity_operation_id": operation.source_identity_operation_id,
                "survivor_entity_id": operation.survivor_entity_id,
                "restored_entity_ids": list(operation.merged_entity_ids),
                "preview_id": operation.preview_id,
                "completed_at": (
                    None
                    if operation.completed_at is None
                    else format_rfc3339(operation.completed_at)
                ),
                "replayed": receipt.replayed,
                "effects": [
                    {
                        "effect_id": effect.effect_id,
                        "sequence": effect.sequence,
                        "family": effect.family.value,
                        "record_id": effect.record_id,
                        "kind": effect.kind.value,
                    }
                    for effect in receipt.effects
                ],
                "receipt_id": operation.receipt_id,
                "audit_id": authorization.audit_id,
            },
            disclosure=unenrolled_disclosure(authorization.at, trust_basis=_ENTITY_TRUST_BASIS),
            reenrichment_cause_id=(
                operation.identity_operation_id if not receipt.replayed else None
            ),
        )


#: The wiring. `capabilities.get` reports availability from these keys, so a
#: capability is available exactly when something here can execute it, and there
#: is no constant to edit at the moment one starts working.
_HANDLERS: Final[Mapping[Capability, Callable[..., _Result]]] = MappingProxyType(
    {
        Capability.CAPABILITIES_GET: ApplicationService._capabilities_get,
        Capability.SOURCES_LIST: ApplicationService._sources_list,
        Capability.SOURCES_METADATA: ApplicationService._sources_metadata,
        Capability.SOURCES_FETCH: ApplicationService._sources_fetch,
        Capability.SOURCES_STATUS: ApplicationService._sources_status,
        Capability.SOURCES_ENROLL: ApplicationService._sources_enroll,
        Capability.KNOWLEDGE_SEARCH: ApplicationService._knowledge_search,
        Capability.KNOWLEDGE_READ: ApplicationService._knowledge_read,
        Capability.KNOWLEDGE_COVERAGE: ApplicationService._knowledge_coverage,
        Capability.KNOWLEDGE_REVEAL: ApplicationService._knowledge_reveal,
        Capability.CAPTURE_CREATE: ApplicationService._capture_create,
        Capability.CAPTURE_REVISE: ApplicationService._capture_revise,
        Capability.CAPTURE_READ: ApplicationService._capture_read,
        Capability.CAPTURE_LIST: ApplicationService._capture_list,
        Capability.CAPTURE_SEARCH: ApplicationService._capture_search,
        Capability.CAPTURE_ARCHIVE: ApplicationService._capture_archive,
        Capability.CAPTURE_RESTORE: ApplicationService._capture_restore,
        Capability.CANVAS_WORKSPACE_GET: ApplicationService._canvas_workspace_get,
        Capability.CANVAS_WORKSPACE_PUT: ApplicationService._canvas_workspace_put,
        Capability.REVIEW_LIST: ApplicationService._review_list,
        Capability.REVIEW_DECIDE: ApplicationService._review_decide,
        Capability.CONTINUITY_PULSE: ApplicationService._continuity_pulse,
        Capability.CONTINUITY_SITUATIONS: ApplicationService._continuity_situations,
        Capability.CONTINUITY_PROJECTS: ApplicationService._continuity_projects,
        Capability.CONTINUITY_PROJECTS_READ: ApplicationService._continuity_projects_read,
        Capability.CONTINUITY_PROJECTS_CREATE: ApplicationService._continuity_projects_create,
        Capability.CONTINUITY_PROJECTS_UPDATE: ApplicationService._continuity_projects_update,
        Capability.CONTINUITY_PROJECTS_CLOSE: ApplicationService._continuity_projects_close,
        Capability.CONTINUITY_SITUATIONS_CREATE: ApplicationService._continuity_situations_create,
        Capability.CONTINUITY_TASKS_CREATE: ApplicationService._continuity_tasks_create,
        Capability.DOCUMENTS_CREATE: ApplicationService._documents_create,
        Capability.DOCUMENTS_REVISE: ApplicationService._documents_revise,
        Capability.DOCUMENTS_READ: ApplicationService._documents_read,
        Capability.DOCUMENTS_LIST: ApplicationService._documents_list,
        Capability.DOCUMENTS_ARCHIVE: ApplicationService._documents_archive,
        Capability.DOCUMENTS_RESTORE: ApplicationService._documents_restore,
        Capability.TASKS_READ: ApplicationService._tasks_read,
        Capability.TASKS_LIST: ApplicationService._tasks_list,
        Capability.TASKS_SEARCH: ApplicationService._tasks_search,
        Capability.TASKS_HISTORY: ApplicationService._tasks_history,
        Capability.TASKS_CREATE: ApplicationService._tasks_create,
        Capability.TASKS_UPDATE: ApplicationService._tasks_update,
        Capability.TASKS_TRANSITION: ApplicationService._tasks_transition,
        Capability.TASKS_BULK_PREVIEW: ApplicationService._tasks_bulk_preview,
        Capability.TASKS_BULK_CONFIRM: ApplicationService._tasks_bulk_confirm,
        Capability.TASKS_COMMENTS_LIST: ApplicationService._tasks_comments_list,
        Capability.TASKS_COMMENTS_CREATE: ApplicationService._tasks_comments_create,
        Capability.COMMITMENTS_READ: ApplicationService._commitments_read,
        Capability.COMMITMENTS_LIST: ApplicationService._commitments_list,
        Capability.COMMITMENTS_SEARCH: ApplicationService._commitments_search,
        Capability.COMMITMENTS_HISTORY: ApplicationService._commitments_history,
        Capability.COMMITMENTS_WAITING_ON: ApplicationService._commitments_waiting_on,
        Capability.COMMITMENTS_CREATE: ApplicationService._commitments_create,
        Capability.COMMITMENTS_UPDATE: ApplicationService._commitments_update,
        Capability.COMMITMENTS_CLOSE: ApplicationService._commitments_close,
        Capability.CONSTRAINTS_READ: ApplicationService._constraints_read,
        Capability.CONSTRAINTS_LIST: ApplicationService._constraints_list,
        Capability.CONSTRAINTS_SEARCH: ApplicationService._constraints_search,
        Capability.CONSTRAINTS_HISTORY: ApplicationService._constraints_history,
        Capability.CONSTRAINTS_OVERVIEW: ApplicationService._constraints_overview,
        Capability.CONSTRAINTS_PORTFOLIO_LIST: ApplicationService._constraints_portfolio_list,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: ApplicationService._constraints_portfolio_search,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: (
            ApplicationService._constraints_portfolio_overview
        ),
        Capability.CONSTRAINT_CATEGORIES_LIST: ApplicationService._constraint_categories_list,
        Capability.CONSTRAINTS_CREATE: ApplicationService._constraints_create,
        Capability.CONSTRAINTS_CREATE_PUBLISHED: (ApplicationService._constraints_create_published),
        Capability.CONSTRAINTS_PUBLISH: ApplicationService._constraints_publish,
        Capability.CONSTRAINTS_UPDATE: ApplicationService._constraints_update,
        Capability.CONSTRAINTS_TRANSITION: ApplicationService._constraints_transition,
        Capability.CONSTRAINTS_CLOSE: ApplicationService._constraints_close,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: ApplicationService._constraints_close_follow_up,
        Capability.CONSTRAINTS_VOID: ApplicationService._constraints_void,
        Capability.CONSTRAINTS_REOPEN: ApplicationService._constraints_reopen,
        Capability.CONSTRAINT_CATEGORIES_CREATE: ApplicationService._constraint_categories_create,
        Capability.CONSTRAINT_CATEGORIES_UPDATE: ApplicationService._constraint_categories_update,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: (
            ApplicationService._constraint_categories_deactivate
        ),
        Capability.CONSTRAINT_CATEGORIES_REORDER: ApplicationService._constraint_categories_reorder,
        Capability.PROJECT_CONTROLS_CONFIGURE: ApplicationService._project_controls_configure,
        Capability.PROJECT_CONTROLS_STATUS: ApplicationService._project_controls_status,
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: ApplicationService._constraint_external_refs_list,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: (
            ApplicationService._constraint_external_refs_resolve
        ),
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: ApplicationService._constraint_external_refs_bind,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: (
            ApplicationService._constraint_external_refs_unbind
        ),
        Capability.CONSTRAINT_SIGNALS_LIST: ApplicationService._constraint_signals_list,
        Capability.CONSTRAINT_SIGNALS_REVIEW: ApplicationService._constraint_signals_review,
        Capability.CONSTRAINT_SYNC_STATE: ApplicationService._constraint_sync_state,
        Capability.CONSTRAINT_SYNC_DELTA: ApplicationService._constraint_sync_delta,
        Capability.CONSTRAINT_SYNC_CONFLICTS: ApplicationService._constraint_sync_conflicts,
        Capability.CONSTRAINT_SYNC_PREVIEW: ApplicationService._constraint_sync_preview,
        Capability.CONSTRAINT_SYNC_APPLY: ApplicationService._constraint_sync_apply,
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: ApplicationService._constraint_sync_acknowledge,
        Capability.CONSTRAINT_SYNC_RESOLVE: ApplicationService._constraint_sync_resolve,
        Capability.CONTEXT_PREPARE: ApplicationService._context_prepare,
        Capability.CONTEXT_FEEDBACK: ApplicationService._context_feedback,
        Capability.GOODNOTES_WORK: ApplicationService._goodnotes_work,
        Capability.GOODNOTES_CONTENT: ApplicationService._goodnotes_content,
        Capability.GOODNOTES_PROPOSE: ApplicationService._goodnotes_propose,
        Capability.GOODNOTES_NOTEBOOKS_LIST: ApplicationService._goodnotes_notebooks_list,
        Capability.GOODNOTES_PAGES_LIST: ApplicationService._goodnotes_pages_list,
        Capability.GOODNOTES_RUNS_LIST: ApplicationService._goodnotes_runs_list,
        Capability.GOODNOTES_READ: ApplicationService._goodnotes_read,
        Capability.GOODNOTES_SEARCH: ApplicationService._goodnotes_search,
        Capability.GOODNOTES_CORRECT: ApplicationService._goodnotes_correct,
        Capability.GOODNOTES_PULL: ApplicationService._goodnotes_pull,
        Capability.GOODNOTES_COMPLETE: ApplicationService._goodnotes_complete,
        Capability.GOODNOTES_STATUS: ApplicationService._goodnotes_status,
        Capability.GSQS_START: ApplicationService._gsqs_start,
        Capability.GSQS_STATUS: ApplicationService._gsqs_status,
        Capability.REPORTS_BEGIN_CYCLE: ApplicationService._reports_begin_cycle,
        Capability.REPORTS_COMMIT: ApplicationService._reports_commit,
        Capability.REPORTS_RECORD_RUN_STATE: ApplicationService._reports_record_run_state,
        Capability.REPORTS_READ: ApplicationService._reports_read,
        Capability.REPORTS_LATEST: ApplicationService._reports_latest,
        Capability.REPORTS_LIST: ApplicationService._reports_list,
        Capability.REPORTS_SEARCH: ApplicationService._reports_search,
        Capability.REPORTS_RESOLVE_SET: ApplicationService._reports_resolve_set,
        Capability.REPORTS_TYPES_CREATE: ApplicationService._reports_types_create,
        Capability.REPORTS_TYPES_LIST: ApplicationService._reports_types_list,
        Capability.REPORTS_PUBLISH: ApplicationService._reports_publish,
        Capability.REPORTS_UPDATE: ApplicationService._reports_update,
        Capability.REPORTS_HISTORY: ApplicationService._reports_history,
        Capability.REPORTS_ARCHIVE: ApplicationService._reports_archive,
        Capability.REPORTS_DELETE: ApplicationService._reports_delete,
        Capability.REPORTS_RESTORE: ApplicationService._reports_restore,
        Capability.REPORTS_HOLD_PLACE: ApplicationService._reports_hold_place,
        Capability.REPORTS_HOLD_RELEASE: ApplicationService._reports_hold_release,
        Capability.REPORTS_RETENTION_SET: ApplicationService._reports_retention_set,
        Capability.REPORTS_RETENTION_GET: ApplicationService._reports_retention_get,
        # WP06 W3a interim placeholders (W3b replaces each with its handler).
        Capability.REPORTS_TRANSFER_BEGIN: ApplicationService._reports_transfer_begin,
        Capability.REPORTS_TRANSFER_APPEND: ApplicationService._reports_transfer_append,
        Capability.REPORTS_TRANSFER_FINALIZE: ApplicationService._reports_transfer_finalize,
        Capability.REPORTS_TRANSFER_ABORT: ApplicationService._reports_transfer_abort,
        Capability.REPORTS_TRANSFER_READ_CHUNK: ApplicationService._reports_transfer_read_chunk,
        Capability.ENTITIES_SEARCH: ApplicationService._entities_search,
        Capability.ENTITIES_GET: ApplicationService._entities_get,
        Capability.ENTITIES_RESOLVE: ApplicationService._entities_resolve,
        Capability.ENTITIES_CONTEXT: ApplicationService._entities_context,
        Capability.ENTITIES_RELATIONSHIPS: ApplicationService._entities_relationships,
        Capability.ENTITIES_GRAPH: ApplicationService._entities_graph,
        Capability.ENTITIES_UNRESOLVED_MENTIONS: (ApplicationService._entities_unresolved_mentions),
        Capability.ENTITIES_IDENTIFIERS_LIST: ApplicationService._entities_identifiers_list,
        Capability.ENTITIES_ALIASES_LIST: ApplicationService._entities_aliases_list,
        Capability.ENTITIES_PROFILE: ApplicationService._entities_profile,
        Capability.ENTITIES_NAMES_LIST: ApplicationService._entities_names_list,
        Capability.ENTITIES_ADDRESSES_LIST: ApplicationService._entities_addresses_list,
        Capability.ENTITIES_COMMUNICATION_LIST: ApplicationService._entities_communication_list,
        Capability.ENTITIES_PARTICIPATIONS_LIST: (ApplicationService._entities_participations_list),
        Capability.ENTITIES_NAMES_ADD: ApplicationService._entities_names_add,
        Capability.ENTITIES_NAMES_SUPERSEDE: ApplicationService._entities_names_supersede,
        Capability.ENTITIES_NAMES_RETIRE: ApplicationService._entities_names_retire,
        Capability.ENTITIES_ADDRESSES_ADD: ApplicationService._entities_addresses_add,
        Capability.ENTITIES_ADDRESSES_REVISE: ApplicationService._entities_addresses_revise,
        Capability.ENTITIES_ADDRESSES_RETIRE: ApplicationService._entities_addresses_retire,
        Capability.ENTITIES_COMMUNICATION_ADD: ApplicationService._entities_communication_add,
        Capability.ENTITIES_COMMUNICATION_REVISE: ApplicationService._entities_communication_revise,
        Capability.ENTITIES_COMMUNICATION_RETIRE: ApplicationService._entities_communication_retire,
        Capability.ENTITIES_PARTICIPATIONS_CREATE: (
            ApplicationService._entities_participations_create
        ),
        Capability.ENTITIES_PARTICIPATIONS_REVISE: (
            ApplicationService._entities_participations_revise
        ),
        Capability.ENTITIES_PARTICIPATIONS_END: ApplicationService._entities_participations_end,
        Capability.ENTITIES_AFFILIATIONS_CREATE: (ApplicationService._entities_affiliations_create),
        Capability.ENTITIES_AFFILIATIONS_REVISE: (ApplicationService._entities_affiliations_revise),
        Capability.ENTITIES_AFFILIATIONS_END: ApplicationService._entities_affiliations_end,
        Capability.ENTITIES_CREATE: ApplicationService._entities_create,
        Capability.ENTITIES_UPDATE: ApplicationService._entities_update,
        Capability.ENTITIES_ARCHIVE: ApplicationService._entities_archive,
        Capability.ENTITIES_RESTORE: ApplicationService._entities_restore,
        Capability.ENTITIES_IDENTIFIERS_BIND: ApplicationService._entities_identifiers_bind,
        Capability.ENTITIES_IDENTIFIERS_RETIRE: ApplicationService._entities_identifiers_retire,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: (
            ApplicationService._entities_identifiers_supersede
        ),
        Capability.ENTITIES_ALIASES_ADD: ApplicationService._entities_aliases_add,
        Capability.ENTITIES_ALIASES_RETIRE: ApplicationService._entities_aliases_retire,
        Capability.ENTITIES_ALIASES_SUPERSEDE: ApplicationService._entities_aliases_supersede,
        Capability.ENTITIES_ASSIGNMENTS_LIST: ApplicationService._entities_assignments_list,
        Capability.ENTITIES_ASSIGNMENTS_CREATE: ApplicationService._entities_assignments_create,
        Capability.ENTITIES_ASSIGNMENTS_REVISE: ApplicationService._entities_assignments_revise,
        Capability.ENTITIES_ASSIGNMENTS_END: ApplicationService._entities_assignments_end,
        Capability.ENTITIES_RELATIONSHIPS_CREATE: (
            ApplicationService._entities_relationships_create
        ),
        Capability.ENTITIES_RELATIONSHIPS_REVISE: (
            ApplicationService._entities_relationships_revise
        ),
        Capability.ENTITIES_RELATIONSHIPS_END: ApplicationService._entities_relationships_end,
        Capability.ENTITIES_OBSERVATIONS_LIST: ApplicationService._entities_observations_list,
        Capability.ENTITIES_OBSERVE: ApplicationService._entities_observe,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: (
            ApplicationService._entities_unresolved_mentions_resolve
        ),
        Capability.ENTITIES_PROPOSALS_CREATE: ApplicationService._entities_proposals_create,
        Capability.ENTITIES_MERGE_PREVIEW: ApplicationService._entities_merge_preview,
        Capability.ENTITIES_MERGE: ApplicationService._entities_merge,
        Capability.ENTITIES_IDENTITY_HISTORY: ApplicationService._entities_identity_history,
        Capability.ENTITIES_SPLIT_PREVIEW: ApplicationService._entities_split_preview,
        Capability.ENTITIES_SPLIT: ApplicationService._entities_split,
        Capability.RELATIONSHIP_MEMORY_CREATE: ApplicationService._relationship_memory_create,
        Capability.RELATIONSHIP_MEMORY_GET: ApplicationService._relationship_memory_get,
        Capability.RELATIONSHIP_MEMORY_LIST: ApplicationService._relationship_memory_list,
        Capability.RELATIONSHIP_MEMORY_SEARCH: ApplicationService._relationship_memory_search,
        Capability.RELATIONSHIP_MEMORY_HISTORY: ApplicationService._relationship_memory_history,
        Capability.RELATIONSHIP_MEMORY_REVISE: ApplicationService._relationship_memory_revise,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: ApplicationService._relationship_memory_archive,
        Capability.RELATIONSHIP_MEMORY_RESTORE: ApplicationService._relationship_memory_restore,
        Capability.RELATIONSHIP_MEMORY_PROPOSE: ApplicationService._relationship_memory_propose,
        Capability.MEETINGS_CREATE: ApplicationService._meetings_create,
        Capability.MEETINGS_READ: ApplicationService._meetings_read,
        Capability.MEETINGS_LIST: ApplicationService._meetings_list,
        Capability.MEETINGS_SEARCH: ApplicationService._meetings_search,
        Capability.MEETINGS_UPDATE: ApplicationService._meetings_update,
        Capability.MEETINGS_SERIES_UPDATE: ApplicationService._meetings_series_update,
        Capability.MEETINGS_PROVIDER_BIND: ApplicationService._meetings_provider_bind,
        Capability.MEETINGS_PROVIDER_REVIEW: ApplicationService._meetings_provider_review,
        Capability.MEETINGS_PROVIDER_RECONCILE: ApplicationService._meetings_provider_reconcile,
        # Communications intelligence WP4-S5: one binding for the 3 reads.
        Capability.COMMUNICATIONS_SEARCH: ApplicationService._communications,
        Capability.COMMUNICATIONS_READ: ApplicationService._communications,
        Capability.COMMUNICATIONS_COVERAGE: ApplicationService._communications,
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE: (
            ApplicationService._communications_status_override
        ),
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE: (
            ApplicationService._communications_status_override
        ),
        # Project-report reads WP4P-S4: one binding for the 5 reads.
        Capability.PROJECT_REPORTS_CATALOG: ApplicationService._project_reports,
        Capability.PROJECT_REPORTS_QUERY: ApplicationService._project_reports,
        Capability.PROJECT_REPORTS_RECORD_HISTORY: ApplicationService._project_reports,
        Capability.PROJECT_REPORTS_COMPARE: ApplicationService._project_reports,
        Capability.PROJECT_REPORTS_COVERAGE: ApplicationService._project_reports,
        # Meeting context WP5-S5: served under the communications switch.
        Capability.MEETINGS_CONTEXT_READ: ApplicationService._meetings_context,
        # PREPLOOP WP1: the Meeting record. No switch: the attach answers
        # `unavailable` while no transcript folder is configured.
        Capability.MEETINGS_TRANSCRIPT_ATTACH: ApplicationService._meetings_transcript_attach,
        Capability.MEETINGS_RECORD_READ: ApplicationService._meetings_record_read,
        Capability.ISSUES_CREATE: ApplicationService._issues_create,
        Capability.ISSUES_READ: ApplicationService._issues_read,
        Capability.ISSUES_LIST: ApplicationService._issues_list,
        Capability.ISSUES_UPDATE: ApplicationService._issues_update,
        Capability.ISSUES_PROJECT_LINKS_ADD: ApplicationService._issues_project_links_add,
        Capability.ISSUES_PROJECT_LINKS_END: ApplicationService._issues_project_links_end,
        Capability.ISSUES_MEMBERSHIPS_ADD: ApplicationService._issues_memberships_add,
        Capability.ISSUES_MEMBERSHIPS_END: ApplicationService._issues_memberships_end,
        Capability.RECORDS_ASSOCIATIONS_ASSERT: ApplicationService._records_associations_assert,
        Capability.RECORDS_ASSOCIATIONS_CORRECT: ApplicationService._records_associations_correct,
        Capability.RECORDS_ASSOCIATIONS_END: ApplicationService._records_associations_end,
        Capability.RECORDS_LINEAGE: ApplicationService._records_lineage,
        Capability.ISSUES_CLOSE: ApplicationService._issues_close,
        Capability.ISSUES_REOPEN: ApplicationService._issues_reopen,
        Capability.ISSUES_CLOSURE_READINESS: ApplicationService._issues_closure_readiness,
        Capability.ISSUES_MEMBERSHIPS_CORRECT: ApplicationService._issues_memberships_correct,
        Capability.ISSUES_HANDOFFS_RECORD: ApplicationService._issues_handoffs_record,
        Capability.ISSUES_HANDOFFS_LIST: ApplicationService._issues_handoffs_list,
        Capability.ISSUES_WORK_CREATE_TASK: ApplicationService._issues_work_create_task,
        Capability.ISSUES_WORK_CREATE_COMMITMENT: ApplicationService._issues_work_create_commitment,
        Capability.RECORDS_ASSOCIATIONS_CONTEST: ApplicationService._records_associations_contest,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: (
            ApplicationService._records_associations_reinstate
        ),
        Capability.RECORDS_ASSOCIATIONS_HISTORY: ApplicationService._records_associations_history,
        Capability.ISSUES_HISTORY: ApplicationService._issues_history,
        Capability.ISSUES_TIMELINE: ApplicationService._issues_timeline,
        Capability.ISSUES_HANDOFFS_CORRECT: ApplicationService._issues_handoffs_correct,
        Capability.RECORDS_BACKFILL_PLAN: ApplicationService._records_backfill_plan,
        Capability.RECORDS_BACKFILL_REPORT: ApplicationService._records_backfill_report,
        Capability.PROGRAMS_MEMBERS_RESOLVE: ApplicationService._programs_members_resolve,
        Capability.PROGRAMS_OVERVIEW: ApplicationService._programs_overview,
        Capability.COMMITMENTS_V2_READ: ApplicationService._commitments_v2_read,
        Capability.COMMITMENTS_V2_LIST: ApplicationService._commitments_v2_list,
        Capability.COMMITMENTS_V2_SEARCH: ApplicationService._commitments_v2_search,
        Capability.COMMITMENTS_V2_WAITING_ON: ApplicationService._commitments_v2_waiting_on,
        Capability.REPORTS_MANIFEST: ApplicationService._reports_manifest,
        # Record lineage S3.1 (S3.1 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: ApplicationService._records_associations_confirm,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: ApplicationService._issues_memberships_confirm,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: ApplicationService._issues_project_links_confirm,
        Capability.RECORDS_LINEAGE_RELATED: ApplicationService._records_lineage_related,
        # CPM Workbench S5b-2 (contract section 3.5).
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: ApplicationService._schedule_publications_import,
        Capability.SCHEDULE_SERIES_LIST: ApplicationService._schedule_series_list,
        Capability.SCHEDULE_PUBLICATIONS_LIST: ApplicationService._schedule_publications_list,
        Capability.SCHEDULE_PUBLICATIONS_READ: ApplicationService._schedule_publications_read,
        Capability.SCHEDULE_ACTIVITIES_LIST: ApplicationService._schedule_activities_list,
        Capability.SCHEDULE_ACTIVITIES_HISTORY: ApplicationService._schedule_activities_history,
        Capability.SCHEDULE_CHANGES_LIST: ApplicationService._schedule_changes_list,
        # P6 XER import S7-4a (contract section 10.1): the 7 P6 names.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6: (
            ApplicationService._schedule_publications_import_p6
        ),
        Capability.SCHEDULE_P6_FIELDS_AVAILABLE: ApplicationService._schedule_p6_fields_available,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED: (
            ApplicationService._schedule_p6_fields_set_captured
        ),
        Capability.SCHEDULE_P6_ACTIVITIES_LIST: ApplicationService._schedule_p6_activities_list,
        Capability.SCHEDULE_P6_RELATIONSHIPS_LIST: (
            ApplicationService._schedule_p6_relationships_list
        ),
        Capability.SCHEDULE_P6_CALENDARS_LIST: ApplicationService._schedule_p6_calendars_list,
        Capability.SCHEDULE_P6_FIELD_VALUES_LIST: ApplicationService._schedule_p6_field_values_list,
        # Schedule Scenarios S6-3 (schedule-scenarios contract section 15.3).
        Capability.SCHEDULE_SCENARIOS_CREATE: ApplicationService._schedule_scenarios_create,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE: (
            ApplicationService._schedule_scenario_versions_create
        ),
        Capability.SCHEDULE_CPM_RUNS_CREATE: ApplicationService._schedule_cpm_runs_create,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD: (
            ApplicationService._schedule_scenario_outputs_record
        ),
        Capability.SCHEDULE_BASELINES_PROPOSE: ApplicationService._schedule_baselines_propose,
        Capability.SCHEDULE_BASELINES_WITHDRAW: ApplicationService._schedule_baselines_withdraw,
        Capability.SCHEDULE_BASELINES_APPROVE: ApplicationService._schedule_baselines_approve,
        Capability.SCHEDULE_BASELINES_REJECT: ApplicationService._schedule_baselines_reject,
        Capability.SCHEDULE_BASELINES_REVOKE: ApplicationService._schedule_baselines_revoke,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING: (
            ApplicationService._schedule_baselines_set_governing
        ),
        Capability.SCHEDULE_SCENARIOS_LIST: ApplicationService._schedule_scenarios_list,
        Capability.SCHEDULE_SCENARIOS_READ: ApplicationService._schedule_scenarios_read,
        Capability.SCHEDULE_SCENARIO_VERSIONS_READ: (
            ApplicationService._schedule_scenario_versions_read
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES: (
            ApplicationService._schedule_scenario_versions_activities
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS: (
            ApplicationService._schedule_scenario_versions_relationships
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES: (
            ApplicationService._schedule_scenario_versions_changes
        ),
        Capability.SCHEDULE_CPM_RUNS_READ: ApplicationService._schedule_cpm_runs_read,
        Capability.SCHEDULE_CPM_RUNS_ACTIVITIES: ApplicationService._schedule_cpm_runs_activities,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST: (
            ApplicationService._schedule_scenario_outputs_list
        ),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_READ: (
            ApplicationService._schedule_scenario_outputs_read
        ),
        Capability.SCHEDULE_SERIES_CURRENT: ApplicationService._schedule_series_current,
        Capability.SCHEDULE_SERIES_MATCH_DECISIONS: (
            ApplicationService._schedule_series_match_decisions
        ),
        Capability.SCHEDULE_BASELINES_LIST: ApplicationService._schedule_baselines_list,
        Capability.SCHEDULE_BASELINES_READ: ApplicationService._schedule_baselines_read,
        Capability.SCHEDULE_BASELINES_GOVERNING: ApplicationService._schedule_baselines_governing,
        Capability.SCHEDULE_BASELINES_COMPARE: ApplicationService._schedule_baselines_compare,
        # Files workspace (files-workspace contract): one binding for all 17.
        Capability.FILES_WORKSPACES_LIST: ApplicationService._files,
        Capability.FILES_LIST: ApplicationService._files,
        Capability.FILES_STAT: ApplicationService._files,
        Capability.FILES_SEARCH: ApplicationService._files,
        Capability.FILES_PREVIEW: ApplicationService._files,
        Capability.FILES_HISTORY: ApplicationService._files,
        Capability.FILES_DOWNLOAD_BEGIN: ApplicationService._files,
        Capability.FILES_MKDIR: ApplicationService._files,
        Capability.FILES_COPY: ApplicationService._files,
        Capability.FILES_UPLOAD_BEGIN: ApplicationService._files,
        Capability.FILES_UPLOAD_ABORT: ApplicationService._files,
        Capability.FILES_RENAME: ApplicationService._files,
        Capability.FILES_MOVE: ApplicationService._files,
        Capability.FILES_TRASH: ApplicationService._files,
        Capability.FILES_RESTORE: ApplicationService._files,
        Capability.FILES_UPLOAD_FINALIZE: ApplicationService._files,
        Capability.FILES_WRITE_TEXT: ApplicationService._files,
        Capability.MEETINGS_NOTES_VERSIONS: ApplicationService._meetings_notes_versions,
        Capability.MEETINGS_NOTES_READ_VERSION: ApplicationService._meetings_notes_read_version,
        Capability.RECORD_EVENTS_LIST: ApplicationService._record_events_list,
        Capability.RECORD_EVENTS_PROVENANCE: ApplicationService._record_events_provenance,
        Capability.KNOWLEDGE_ASSERTIONS_READ: ApplicationService._knowledge_assertions_read,
        Capability.KNOWLEDGE_ASSERTIONS_LIST: ApplicationService._knowledge_assertions_list,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: ApplicationService._knowledge_assertions_search,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: ApplicationService._knowledge_assertions_history,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: ApplicationService._knowledge_assertions_reveal,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: ApplicationService._knowledge_assertions_create,
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: ApplicationService._knowledge_assertions_submit,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: (
            ApplicationService._knowledge_discovery_checkpoint
        ),
    }
)

_GOODNOTES_PULL_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
    }
)


def published_capabilities(
    service: ApplicationService, *, authenticated_client_present: bool
) -> frozenset[Capability]:
    """Return runtime publication after the server-owned client-context gate."""
    served = service.available_capabilities
    if not authenticated_client_present:
        served -= _GOODNOTES_PULL_CAPABILITIES
        # KLP-WP-04 (R6 section 6.1): the discovery pair is served only to an
        # authenticated remote client, on the GoodNotes pull precedent; stdio MCP
        # and every local surface would only ever be refused it.
        served -= _KNOWLEDGE_DISCOVERY_CAPABILITIES
    return served


#: Which capabilities need a composed byte store. Written out rather than
#: derived from a name prefix, so admitting another is a decision here and not a
#: spelling that happens to start with `documents.`.
#: The entity plane's names, withheld from a process that has not enabled
#: it. Written out rather than derived from the `entities.` prefix, for the
#: reason `_MANAGED_CAPABILITIES` is: admitting another is a decision here and
#: not a spelling that happens to start the right way.
_ENTITY_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.ENTITIES_SEARCH,
        Capability.ENTITIES_GET,
        Capability.ENTITIES_RESOLVE,
        Capability.ENTITIES_CONTEXT,
        Capability.ENTITIES_RELATIONSHIPS,
        Capability.ENTITIES_UNRESOLVED_MENTIONS,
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
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_IDENTITY_HISTORY,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        # `RI-ENT-WP-10`'s five reads. Here and deliberately not in
        # `_ENTITY_WRITE_CAPABILITIES`: they read the six record families and
        # write none of them, so the write switch narrows nothing about them
        # and the plane switch withholds them like every other `entities.` name.
        Capability.ENTITIES_PROFILE,
        Capability.ENTITIES_NAMES_LIST,
        Capability.ENTITIES_ADDRESSES_LIST,
        Capability.ENTITIES_COMMUNICATION_LIST,
        Capability.ENTITIES_PARTICIPATIONS_LIST,
        Capability.ENTITIES_GRAPH,
        # `RI-ENT-WP-11`'s record-family writes. Here *and* in
        # `_ENTITY_WRITE_CAPABILITIES` below: turning the plane off withholds
        # them like every other `entities.` name, and the write switch narrows
        # the already-composed plane a second time.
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
    }
)

#: KLP-WP-03: the Knowledge Assertion plane's names, written out one at a
#: time and never selected by a `knowledge.` prefix -- the extraction plane's
#: `knowledge.search`/`read`/`reveal`/`coverage` are not in it (KLP-AC-001).
_KNOWLEDGE_ASSERTION_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04: the discovery pair joins the plane's switch, so with
        # `MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED` off neither is served anywhere.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # KLP-WP-05: provenance is a read of the plane's own ledgers, so the
        # switch withholds it with the rest (KLP-AC-105 name set).
        Capability.RECORD_EVENTS_PROVENANCE,
    }
)

#: Record lineage S1, S2 and S3 (ADR-015; S1 and S2 contract section 7.5, S3
#: section 7.7): the exact 30-name set the `lineage_enabled` switch withholds,
#: written out one at a time. The set is
#: the contract's exact S1 set, named as strings because the S1 application
#: slices declare their `Capability` members in turn (the Issue plane first);
#: `_LINEAGE_CAPABILITIES` is the declared part of it, so a name declared later
#: is withheld the moment it exists and no lineage name can be served unswitched.
_LINEAGE_CAPABILITY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "issues.create",
        "issues.read",
        "issues.list",
        "issues.update",
        "issues.project_links.add",
        "issues.project_links.end",
        "issues.memberships.add",
        "issues.memberships.end",
        "records.associations.assert",
        "records.associations.correct",
        "records.associations.end",
        "records.lineage",
        "meetings.notes.versions",
        "meetings.notes.read_version",
        # Record lineage S2 (S2 contract section 7.5).
        "issues.close",
        "issues.reopen",
        "issues.closure_readiness",
        "issues.memberships.correct",
        "issues.handoffs.record",
        "issues.handoffs.list",
        "issues.work.create_task",
        "issues.work.create_commitment",
        # Record lineage S3 (S3 contract section 7.7).
        "records.associations.contest",
        "records.associations.reinstate",
        "records.associations.history",
        "issues.history",
        "issues.timeline",
        "issues.handoffs.correct",
        "records.backfill.plan",
        "records.backfill.report",
        # Record lineage S3.1 (S3.1 contract section 7.10).
        "records.associations.confirm",
        "issues.memberships.confirm",
        "issues.project_links.confirm",
        "records.lineage.related",
    }
)
_LINEAGE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    capability for capability in Capability if capability.value in _LINEAGE_CAPABILITY_NAMES
)


#: S3 FR3-F08: `issues.handoffs.list` reads its visibility-filtered pages in
#: batches of at least this many entries, and at most `MAX_VISIBILITY_SCAN`
#: entries per request; reaching the bound is this stated truncation.
_HANDOFF_SCAN_BATCH: Final = 100
_HANDOFF_SCAN_BOUND: Final = MAX_VISIBILITY_SCAN
_HANDOFF_SCAN_REASON: Final = "visibility_scan_bound"


#: Record lineage S3.1 (S3.1 contract section 6.4 step 2): the native create
#: grant each composite needs from a remote caller, besides its own.
_COMPOSITE_NATIVE_GRANTS: Final[Mapping[Capability, tuple[Capability, Purpose]]] = MappingProxyType(
    {
        Capability.ISSUES_WORK_CREATE_TASK: (Capability.TASKS_CREATE, Purpose.TASK_AUTHORING),
        Capability.ISSUES_WORK_CREATE_COMMITMENT: (
            Capability.COMMITMENTS_CREATE,
            Purpose.COMMITMENT_AUTHORING,
        ),
    }
)

#: The 14 open lineage writes' commands (S3.1 contract section 1, Part A).
type _OpenLineageWrite = (
    AssertRecordAssociation
    | CorrectRecordAssociation
    | EndRecordAssociation
    | ContestRecordAssociation
    | ReinstateRecordAssociation
    | AddIssueMembership
    | EndIssueMembership
    | CorrectIssueMembership
    | AddIssueProjectLink
    | EndIssueProjectLink
    | RecordIssueHandoff
    | CorrectIssueHandoff
    | CreateIssueWorkTask
    | CreateIssueWorkCommitment
)


def _require_visible_in_lock_order(
    visibility: LineageVisibility,
    *,
    issue_ids: Sequence[tuple[str, SafeDetail]] = (),
    endpoints: Sequence[tuple[RecordRef, SafeDetail]] = (),
    anchors: Sequence[EvidenceAnchorInput] = (),
    anchor_detail: SafeDetail = SafeDetail.EVIDENCE_ANCHORS,
) -> None:
    """Refuse the first subject of an invisible family, in validation's lock order.

    So a hidden subject answers exactly what an absent one gets at validation.
    """
    for family, detail in lock_order_families(
        issue_ids=issue_ids, endpoints=endpoints, anchors=anchors, anchor_detail=anchor_detail
    ):
        if not visibility.sees_family(family):
            raise NotFoundError(detail)


def _require_unwithheld_new_subjects(
    command: _OpenLineageWrite, visibility: LineageVisibility
) -> None:
    """Schedule Scenarios S6-3 (section 15.11.4): a local new assertion of a withheld family.

    Only the writes that create a link name a new endpoint; the first subject
    of a withheld family, in validation's lock order, answers `not_found` with
    the detail an absent one gets. Lock-free, before the reservation.
    """
    match command:
        case AssertRecordAssociation():
            request = command.lineage_request()
            _require_visible_in_lock_order(
                visibility,
                endpoints=(
                    (request.from_ref, SafeDetail.FROM_RECORD),
                    (request.to_ref, SafeDetail.TO_RECORD),
                ),
            )
        case AddIssueMembership():
            membership = command.lineage_request()
            _require_visible_in_lock_order(
                visibility, endpoints=((membership.member, SafeDetail.MEMBER),)
            )
        case CreateIssueWorkTask() | CreateIssueWorkCommitment():
            work = command.work_request()
            _require_visible_in_lock_order(
                visibility,
                endpoints=tuple(
                    (intent.to_ref, SafeDetail.TO_RECORD) for intent in work.association_intents
                ),
            )
        case _:
            pass


def _require_visible_subjects(
    unit_of_work: UnitOfWork,
    principal_id: str,
    command: _OpenLineageWrite,
    visibility: LineageVisibility,
    *,
    project_visible: bool,
) -> None:
    """S3.1 section 6.4 step 3: a remote caller's hidden subject answers as an absent one.

    Lock-free, before the reservation. Every write on a semantic link or a
    membership (and both composites) first needs the `situation` family
    itself (RR1-F02), so neither the frozen-closed refusal nor an Issue-context
    or Project qualification check can disclose a hidden Issue. Then every
    subject in a family the caller cannot see answers `not_found` with the
    detail an absent one gets, in the order validation would refuse it:
    endpoints, Issues, anchors' source families, a handoff's Commitment, a
    Project; a `link_id` is resolved to its root and a `handoff_id` to its
    event, each read Principal-scoped. An absent subject is refused later, at
    validation, with the same answer; both precede the rate count. The answer
    depends only on the grants and the request (and, for an addressed root, on
    rows of the caller's own Principal), never on whether a hidden subject
    exists.
    """
    sees_issues = visibility.sees_family(RecordFamily.SITUATION)
    match command:
        case AssertRecordAssociation():
            request = command.lineage_request()
            if not sees_issues:
                raise NotFoundError(SafeDetail.FROM_RECORD)
            context = request.context_issue_id
            _require_visible_in_lock_order(
                visibility,
                issue_ids=() if context is None else ((context, SafeDetail.CONTEXT_ISSUE_ID),),
                endpoints=(
                    (request.from_ref, SafeDetail.FROM_RECORD),
                    (request.to_ref, SafeDetail.TO_RECORD),
                ),
                anchors=request.evidence_anchors,
            )
        case AddIssueMembership():
            membership = command.lineage_request()
            if not sees_issues:
                raise NotFoundError(SafeDetail.ISSUE_ID)
            _require_visible_in_lock_order(
                visibility,
                issue_ids=((membership.issue_id, SafeDetail.ISSUE_ID),),
                endpoints=((membership.member, SafeDetail.MEMBER),),
                anchors=membership.evidence_anchors,
            )
        case (
            CorrectRecordAssociation()
            | EndRecordAssociation()
            | ContestRecordAssociation()
            | ReinstateRecordAssociation()
            | EndIssueMembership()
            | CorrectIssueMembership()
        ):
            revised = command.lineage_request()
            if not sees_issues:
                raise NotFoundError(SafeDetail.LINK_ID)
            link = unit_of_work.record_lineage.read_link(principal_id, revised.link_id)
            if link is not None and not (
                visibility.sees(link.from_ref) and visibility.sees(link.to_ref)
            ):
                raise NotFoundError(SafeDetail.LINK_ID)
            _require_visible_in_lock_order(
                visibility, anchors=getattr(revised, "evidence_anchors", ())
            )
        case AddIssueProjectLink() | EndIssueProjectLink():
            linked = command.issue_request()
            if not sees_issues:
                raise NotFoundError(SafeDetail.ISSUE_ID)
            if not project_visible:
                raise NotFoundError(SafeDetail.PROJECT_ID)
            anchor = getattr(linked, "evidence_anchor", None)
            _require_visible_in_lock_order(
                visibility,
                anchors=() if anchor is None else (anchor,),
                anchor_detail=SafeDetail.EVIDENCE_ANCHOR,
            )
        case RecordIssueHandoff():
            recorded = command.handoff_request()
            _require_visible_in_lock_order(
                visibility,
                issue_ids=((recorded.issue_id, SafeDetail.ISSUE_ID),),
                endpoints=(
                    (
                        RecordRef(family=RecordFamily.COMMITMENT, record_id=recorded.commitment_id),
                        SafeDetail.COMMITMENT_ID,
                    ),
                ),
                anchors=(recorded.evidence_anchor,),
                anchor_detail=SafeDetail.EVIDENCE_ANCHOR,
            )
        case CorrectIssueHandoff():
            corrected = command.handoff_request()
            if not (sees_issues and visibility.sees_family(RecordFamily.COMMITMENT)):
                raise NotFoundError(SafeDetail.HANDOFF_ID)
            event = unit_of_work.issue_handoffs.read_event(principal_id, corrected.handoff_id)
            if event is not None and not visibility.sees_anchor(event.evidence.anchor):
                # The answer shows the handoff with its one required anchor; a
                # handoff whose anchor the reader may not see is withheld whole
                # by `issues.handoffs.list`, so it is hidden here too.
                raise NotFoundError(SafeDetail.HANDOFF_ID)
            _require_visible_in_lock_order(
                visibility,
                anchors=(corrected.evidence_anchor,),
                anchor_detail=SafeDetail.EVIDENCE_ANCHOR,
            )
        case CreateIssueWorkTask() | CreateIssueWorkCommitment():
            work = command.work_request()
            if not sees_issues:
                raise NotFoundError(SafeDetail.ISSUE_ID)
            _require_visible_in_lock_order(
                visibility,
                issue_ids=((work.issue_id, SafeDetail.ISSUE_ID),),
                endpoints=tuple(
                    (intent.to_ref, SafeDetail.TO_RECORD) for intent in work.association_intents
                ),
                anchors=work.membership_evidence_anchors
                + tuple(
                    anchor
                    for intent in work.association_intents
                    for anchor in intent.evidence_anchors
                ),
            )
            if work.project_id is not None and not project_visible:
                # Validation refuses an absent, foreign or unlinked Project
                # alike, after every share: `invalid_request` / `project_id`.
                raise InvalidRequestError(SafeDetail.PROJECT_ID)


def _remote_visibility(authorization: Authorization) -> LineageVisibility | None:
    """The answer filter's visibility: `None` for a local caller, who sees everything."""
    grants = authorization.capability_grants
    if grants is None:
        return None
    return lineage_visibility(grants, authorization.capability)


def _filtered_view(
    unit_of_work: UnitOfWork,
    principal_id: str,
    view: AssociationView,
    visibility: LineageVisibility,
) -> tuple[AssociationView, bool]:
    shown, withheld = _shown_anchors(unit_of_work, principal_id, view.evidence, visibility)
    if not withheld:
        return view, False
    return view.model_copy(update={"evidence": shown}), True


def _filtered_association(
    unit_of_work: UnitOfWork, authorization: Authorization, written: AssociationResult
) -> AssociationResult:
    """S3.1 section 6.4 step 4: withhold an invisible anchor from a remote write answer.

    Possible only on a revision shown back that this request did not write (a
    `created: false` identity, a replay rebuilt from stored rows under the
    current filter); `restricted` says something was withheld, never a count.
    A local caller's answer is unchanged.
    """
    visibility = _remote_visibility(authorization)
    if visibility is None:
        return written
    view, withheld = _filtered_view(
        unit_of_work, authorization.principal.principal_id, written.association, visibility
    )
    return replace(written, association=view, restricted=withheld)


def _filtered_composite(
    unit_of_work: UnitOfWork, authorization: Authorization, written: WorkCompositeResult
) -> WorkCompositeResult:
    """`_filtered_association` over a composite's membership and intents."""
    visibility = _remote_visibility(authorization)
    if visibility is None:
        return written
    principal_id = authorization.principal.principal_id
    membership, withheld = _filtered_view(
        unit_of_work, principal_id, written.membership, visibility
    )
    associations: list[AssociationView] = []
    for view in written.associations:
        shown, hidden = _filtered_view(unit_of_work, principal_id, view, visibility)
        withheld = withheld or hidden
        associations.append(shown)
    return replace(
        written, membership=membership, associations=tuple(associations), restricted=withheld
    )


def _shown_anchors(
    unit_of_work: UnitOfWork,
    principal_id: str,
    anchors: Sequence[EvidenceAnchorView],
    visibility: LineageVisibility,
) -> tuple[tuple[EvidenceAnchorView, ...], bool]:
    """S3 section 6.4 over already-built anchor views: `(shown, withheld)`.

    An anchor whose source family the reader may not see is withheld; a legacy
    `capture` anchor whose root now holds a `restricted_local` version reads
    `restricted` to a local reader and is withheld from a remote one (S1 F24's
    forward rule).
    """
    legacy = {anchor.root_id for anchor in anchors if anchor.family is EvidenceSourceFamily.CAPTURE}
    restricted_roots = (
        unit_of_work.record_lineage.restricted_capture_roots(principal_id, legacy)
        if legacy
        else frozenset()
    )
    shown: list[EvidenceAnchorView] = []
    withheld = False
    for anchor in anchors:
        is_restricted = (
            anchor.family is EvidenceSourceFamily.CAPTURE and anchor.root_id in restricted_roots
        )
        if not visibility.sees_family(ANCHOR_FAMILIES[anchor.family]) or (
            is_restricted and visibility.remote
        ):
            withheld = True
            continue
        if is_restricted:
            anchor = anchor.model_copy(update={"availability": EvidenceAvailability.RESTRICTED})
        shown.append(anchor)
    return tuple(shown), withheld


def _lineage_instant(value: datetime) -> str:
    """A lineage cut as RFC 3339 UTC with microseconds (S3 contract section 3.4).

    Unlike a view's millisecond timestamps, a reported cut keeps every digit, so
    passing it back as `known_at` reads exactly the same facts.
    """
    return ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


#: Record lineage S3 (contract section 7.7): the two operator-only backfill
#: names, withheld unless both `lineage_enabled` and `lineage_backfill_enabled`
#: are on (`LINEAGE_BACKFILL_CAPABILITIES`, as members).
_LINEAGE_BACKFILL_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    capability for capability in Capability if capability.value in LINEAGE_BACKFILL_CAPABILITIES
)

#: Record lineage S4 (contract section 7.6): the 7 Program-reporting names,
#: withheld unless both `lineage_enabled` and `program_reporting_enabled` are on
#: (`PROGRAM_REPORTING_CAPABILITIES`, as members). Not lineage capabilities: the
#: 30-name `_LINEAGE_CAPABILITIES` set is unchanged.
_PROGRAM_REPORTING_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    capability for capability in Capability if capability.value in PROGRAM_REPORTING_CAPABILITIES
)
#: The 2 Program reads, which also need the entity plane and the Program read
#: factory (and `programs.overview` the Constraint plane).
_PROGRAM_READ_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    capability for capability in Capability if capability.value in PROGRAM_READ_CAPABILITIES
)

#: Project-report reads WP4P-S4 (design section 2.9): the 5 reads, withheld
#: unless `project_reports_enabled` is on.
_PROJECT_REPORTS_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PROJECT_REPORTS_CATALOG,
        Capability.PROJECT_REPORTS_QUERY,
        Capability.PROJECT_REPORTS_RECORD_HISTORY,
        Capability.PROJECT_REPORTS_COMPARE,
        Capability.PROJECT_REPORTS_COVERAGE,
    }
)

#: Communications intelligence WP4-S5 (contract section 16, ruling D7): the 3
#: reads, withheld unless `communications_enabled` is on. Meeting context
#: WP5-S5 (ruling D2): `meetings.context.read` has no switch of its own and is
#: withheld with them.
_COMMUNICATIONS_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.COMMUNICATIONS_SEARCH,
        Capability.COMMUNICATIONS_READ,
        Capability.COMMUNICATIONS_COVERAGE,
        Capability.MEETINGS_CONTEXT_READ,
        # WP-MS3 (ruling Q9): the 2 override writes, on the same switch.
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
    }
)

#: CPM Workbench S5b-2 (contract section 3.1): the 7 Schedule names, withheld
#: unless `schedule_enabled` is on and the Schedule factory is composed.
_SCHEDULE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
    }
)
#: Schedule Scenarios S6-3 (contract section 15.8): the 26 plane names, withheld
#: unless the plane is effective (`_scenario_plane_is_composed`).
_SCHEDULE_SCENARIO_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        Capability.SCHEDULE_BASELINES_WITHDRAW,
        Capability.SCHEDULE_BASELINES_APPROVE,
        Capability.SCHEDULE_BASELINES_REJECT,
        Capability.SCHEDULE_BASELINES_REVOKE,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING,
        Capability.SCHEDULE_SCENARIOS_LIST,
        Capability.SCHEDULE_SCENARIOS_READ,
        Capability.SCHEDULE_SCENARIO_VERSIONS_READ,
        Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES,
        Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES,
        Capability.SCHEDULE_CPM_RUNS_READ,
        Capability.SCHEDULE_CPM_RUNS_ACTIVITIES,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_READ,
        Capability.SCHEDULE_SERIES_CURRENT,
        Capability.SCHEDULE_SERIES_MATCH_DECISIONS,
        Capability.SCHEDULE_BASELINES_LIST,
        Capability.SCHEDULE_BASELINES_READ,
        Capability.SCHEDULE_BASELINES_GOVERNING,
        Capability.SCHEDULE_BASELINES_COMPARE,
    }
)
#: P6 XER import S7-4a (schedule XER import contract section 10.1): the 7 P6
#: names, withheld unless the P6 switch is on over the Schedule plane and the
#: P6 factory is composed (`SCHEDULE_P6_DATA_NAMES` in the ChatLLM policy).
_SCHEDULE_P6_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_AVAILABLE,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
        Capability.SCHEDULE_P6_ACTIVITIES_LIST,
        Capability.SCHEDULE_P6_RELATIONSHIPS_LIST,
        Capability.SCHEDULE_P6_CALENDARS_LIST,
        Capability.SCHEDULE_P6_FIELD_VALUES_LIST,
    }
)


def _p6_admitted_status(answer: Mapping[str, Any]) -> SchedulePublicationStatus:
    """The admitted publication's effective status, for the import's disclosure."""
    return SchedulePublicationStatus(str(answer["status"]))


#: The 6 Schedule reads (`SCHEDULE_DATA_NAMES` in the ChatLLM policy).
_SCHEDULE_READ_CAPABILITIES: Final[frozenset[Capability]] = _SCHEDULE_CAPABILITIES - {
    Capability.SCHEDULE_PUBLICATIONS_IMPORT
}

#: KLP-WP-04: the bound discovery client's two writes. Withheld from every
#: publication without an authenticated client and refused by the second
#: service gate unless the client is in the exact discovery allowlist or (KLP
#: Step 8) the exact Knowledge Manager allowlist.
_KNOWLEDGE_DISCOVERY_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
    }
)

#: The write half of the `entities.` plane, withheld from a process that has
#: not set `MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED`. A subset of
#: `_ENTITY_CAPABILITIES` rather than a separate family: turning the plane off
#: withholds these too, and the write switch narrows an already-composed plane.
#:
#: Written out rather than derived from the purpose map, for the reason
#: `_ENTITY_CAPABILITIES` is written out: admitting another write is a decision
#: made here, not a spelling that happens to carry a write purpose. The
#: derivation is still made, in
#: `tests/contract/test_entity_write_gate.py`, which compares this set against
#: the capabilities whose permitted purposes are write purposes -- so the two
#: cannot disagree, and neither one is the only statement of the fact.
_ENTITY_WRITE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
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
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        # Phase B added the proposal write and merge preview/apply; final identity
        # recovery added split preview/apply. The producer inserts a proposal row,
        # both previews insert control rows, and merge/split rewrite canonical rows
        # -- so a build with the plane on and writes off serves none of the five,
        # which `test_entity_write_gate` derives from the purpose map and compares
        # against this set.
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        # `RI-ENT-WP-11`. Each inserts, supersedes or retires a row in one of
        # the five Entity-bound record families and appends the mutation-ledger
        # row that accounts for it, so a build with the plane on and writes off
        # serves none of them -- which `test_entity_write_gate` derives from the
        # purpose map rather than reading off this set.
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
    }
)

#: Governed identity correction, withheld from a process that has not set
#: `MY_PA_RELATIONSHIP_IDENTITY_CORRECTION_ENABLED`. A subset of
#: `_ENTITY_WRITE_CAPABILITIES` and therefore of `_ENTITY_CAPABILITIES`: this is
#: a third narrowing of an already-narrowed plane, not a family of its own.
#:
#: Four rather than two. Merge and split each publish their preview beside apply:
#: the operator boundary covers inspecting the exact identities and inverse plan
#: as well as performing either transition, so a build cannot expose an inspection
#: while withholding only its corresponding act.
_IDENTITY_CORRECTION_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
    }
)

_PRODUCER_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
    }
)

#: The Relationship Memory plane's names, withheld from a process that has not
#: enabled it. Written out rather than derived from the `relationship_memory.`
#: prefix, for the reason `_MANAGED_CAPABILITIES` and `_ENTITY_CAPABILITIES` are:
#: admitting another is a decision here and not a spelling that happens to start
#: the right way.
_RELATIONSHIP_MEMORY_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        Capability.RELATIONSHIP_MEMORY_HISTORY,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        # The producer path is composed on exactly the same conjunction as the
        # other eight, and on no further switch. It writes, so the question was
        # whether
        # to gate it behind `relationship_intelligence_writes_enabled` as well;
        # the answer is no, because `relationship_memory.create` -- which writes
        # an *accepted* memory -- is not gated on it either, and gating the
        # weaker act more tightly than the stronger one would be a rule nobody
        # could explain to an operator.
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
    }
)

#: PC-CM-IMP-WP04. Withheld from a process the composition root did not hand a
#: Constraint unit-of-work factory, exactly as the six `documents.` names are
#: withheld from one with no managed root. `bootstrap.gateway` supplies the
#: factory under every settings shape, so a real build never loses these -- but
#: availability is derived from what is *composed* rather than from what is
#: compiled in, and a manifest that published a name the process would then
#: refuse would be describing a different build than the one running.
_CONSTRAINT_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CONSTRAINTS_READ,
        Capability.CONSTRAINTS_LIST,
        Capability.CONSTRAINTS_SEARCH,
        Capability.CONSTRAINTS_HISTORY,
        Capability.CONSTRAINTS_OVERVIEW,
        # PC-CM-RUN01-WP06. The three cross-Project reads answer from the same
        # Constraint tables through the same unit of work, so they are withheld
        # on exactly the composition the exact-Project reads are withheld on.
        # They additionally reach the canonical `ProjectRepository`, which this
        # same unit of work already carries.
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
        Capability.CONSTRAINT_CATEGORIES_LIST,
        # WP-CEREF. The two pairing reads answer from the same unit of work and are
        # withheld on the same composition.
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE,
        # WP-CSIG. The flagged-item read answers from the same unit of work.
        Capability.CONSTRAINT_SIGNALS_LIST,
        # PC-CM-RUN01-WP05. Whether a Project's calendar has been stated is a
        # Constraint read: it answers from the same settings row every Overdue
        # and Due Soon boundary is computed from, and it is withheld on exactly
        # the composition the other six are withheld on.
        Capability.PROJECT_CONTROLS_STATUS,
    }
)

#: PC-CM-IMP-WP07. The authoring half, withheld on exactly the composition the
#: read half is withheld on. Written as its own set rather than added to
#: `_CONSTRAINT_CAPABILITIES` because the two answer different questions -- a
#: grant to read the Register and a grant to change it -- and the manifest,
#: the MCP tool list and the availability answer all read them separately.
_CONSTRAINT_AUTHORING_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CONSTRAINTS_CREATE,
        # PC-CM-RUN01-WP07. The atomic create-and-publish is an authoring grant
        # on the identical argument as the two it composes, and is withheld on
        # exactly the composition they are withheld on.
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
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
        # PC-CM-RUN01-WP05. Stating a Project's calendar is an authoring grant
        # and belongs with the other twelve: it moves a version, writes a
        # receipt, and changes what every date-derived reading of that Project
        # means.
        Capability.PROJECT_CONTROLS_CONFIGURE,
        # WP-CEREF. Pairing a log row with a Constraint is an authoring grant on its own
        # terms: it changes which row a Constraint is matched with, never the
        # Constraint.
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND,
        # WP-CSIG. Deciding a signal may link evidence to a Constraint, so it is an
        # authoring grant on its own terms.
        Capability.CONSTRAINT_SIGNALS_REVIEW,
    }
)

_CONSTRAINT_SYNC_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CONSTRAINT_SYNC_STATE,
        Capability.CONSTRAINT_SYNC_DELTA,
        Capability.CONSTRAINT_SYNC_CONFLICTS,
        Capability.CONSTRAINT_SYNC_PREVIEW,
        Capability.CONSTRAINT_SYNC_APPLY,
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE,
        Capability.CONSTRAINT_SYNC_RESOLVE,
    }
)


#: WP06 T14: the four upload writes, served only with both a report content
#: store and the transfer staging composed. `reports.transfer.read_chunk` is not
#: here: it reads inline content without a store, as `reports.read` does.
_REPORT_TRANSFER_UPLOAD_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
    }
)

_MANAGED_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_REVISE,
        Capability.DOCUMENTS_READ,
        Capability.DOCUMENTS_LIST,
        Capability.DOCUMENTS_ARCHIVE,
        Capability.DOCUMENTS_RESTORE,
    }
)

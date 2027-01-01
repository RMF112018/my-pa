"""The ports the 125 capability use cases call, and nothing else.

`docs/architecture/module-boundaries.md` section 5.2 puts application ports here
and section 5.3 gives the application the transaction boundary. `AGENTS.md`
section 2 forbids speculative abstraction. Both are satisfied the same way:
every method below is called by a use case that exists today, and no method
exists because a use case might want one later. There is no registry, no
factory, no generic repository, and no extension point. A port with one
implementation and one caller is the point; a port with a method nobody calls
would be the defect.

**What is deliberately not repeated here.** `domain.source.provider.SourceProvider`
already is the read-only source port and is used as it stands. `SourceProviders`
below is not a second one and not a plugin framework: it is the lookup from an
opaque `src_…` to the adapter already constructed for it, which a use case needs
because a capability names a source by identifier and the composition root is
the only thing that may choose an implementation.

**Why the repositories are separate objects rather than one.** They are the four
nouns the capabilities act on — a configured source, an enrollment, a unit of
work in the job plane, and a knowledge record — and each is reached through the
unit of work that owns the transaction they run in. Splitting them is what keeps
each interface small enough to read; merging them would produce the generic
repository this package is required not to have.

**The unit of work is how a use case gets a transaction.** The persistence layer
this wraps is free functions over a `Connection` with the caller owning the
transaction, so something has to own it, and section 5.3 says that something is
the application. `UnitOfWork` is a context manager: leaving the block normally
commits, leaving it by exception rolls back. A use case therefore cannot half
commit an enrollment and its queued work, because it never sees the connection
that would let it.

**Nothing here carries a physical locator.** Every value crossing these
interfaces is an opaque identifier, a closed enum, a bounded count, or a domain
value that has already refused to hold a path. `KnowledgeRecord` carries
extracted text because `knowledge.read` returns it; it is the one value here
that holds source content, and it is bounded by the caller before it is built.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from types import TracebackType
from typing import Any, ClassVar, Final, Protocol

from my_pa.contracts.file_publications import FilePublicationRepository
from my_pa.contracts.v1.disclosure import Disclosure
from my_pa.contracts.v1.meetings import (
    MeetingAttendeeView,
    MeetingHistoryView,
    MeetingListEntry,
    MeetingNoteVersionEntry,
    MeetingNoteView,
    MeetingProviderBindingView,
    MeetingSeriesHistoryView,
    MeetingSeriesView,
    MeetingView,
)
from my_pa.contracts.v1.status import SourceStatusState
from my_pa.domain.audit.events import AuditEvent
from my_pa.domain.capture.lifecycle import (
    CaptureLifecycleEvent,
    CaptureLifecycleProjection,
    CaptureLifecycleReceipt,
    CaptureLifecycleSelector,
    CaptureLifecycleState,
    CaptureProcessingEligibility,
    CaptureProcessingSubject,
)
from my_pa.domain.capture.proposal import MAX_NORMALIZED_VALUE_CHARACTERS, ProposalState
from my_pa.domain.capture.reveal import Reveal
from my_pa.domain.capture.review import (
    REVIEW_REASON_LIMIT,
    CorrectionPatch,
    Disposition,
    EntityProposalReviewCase,
    EntityProposalReviewDecision,
    ReviewCase,
    ReviewDecision,
    ReviewSubjectKind,
)
from my_pa.domain.capture.submission import CaptureKind, CaptureReceipt, CaptureTransport
from my_pa.domain.capture.version import CaptureContent, CaptureVersion, ProcessingPolicy
from my_pa.domain.common.classification import Classification
from my_pa.domain.common.identifiers import IdKind, validate_identifier
from my_pa.domain.common.provenance import Provenance
from my_pa.domain.common.time import ensure_utc
from my_pa.domain.communications.availability import SnapshotClocks
from my_pa.domain.context.preference import (
    ContextPreferenceAdmission,
    ContextPreferenceCurrent,
)
from my_pa.domain.context.run import ContextRunRecord
from my_pa.domain.documents.managed import (
    DocumentState,
    LifecycleTransition,
    ManagedDocument,
    ManagedDocumentReceipt,
    ManagedDocumentVersion,
    validate_managed_media_type,
    validate_managed_title,
)
from my_pa.domain.extraction.corpus import CorpusCoverage
from my_pa.domain.extraction.coverage import AggregateLimitation, CoverageCounts
from my_pa.domain.extraction.text import ExtractionStatus
from my_pa.domain.files.publication import PublicationBinding, PublicationSupport
from my_pa.domain.files.publication_ledger import StorageObservation
from my_pa.domain.files.versions import EntryKind as FileEntryKind
from my_pa.domain.goodnotes.models import (
    GoodNotesPageRaster,
    GoodNotesPageWork,
    GoodNotesReviewCase,
    GoodNotesSemanticProposal,
    GoodNotesSemanticReviewCase,
)
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.lineage.backfill import CaptureVersionPin
from my_pa.domain.lineage.model import EvidenceAnchor, RecordRef
from my_pa.domain.lineage.vocabulary import (
    AcceptanceBasis,
    IssueProjectMembershipAction,
    IssueProjectMembershipState,
    IssueRevisionAction,
    LinkLifecycleState,
    LinkRevisionAction,
    MemberRole,
    RecordFamily,
    RecordLinkKind,
    RelationType,
    SituationKind,
)
from my_pa.domain.meeting.availability import MeetingFacts
from my_pa.domain.meeting.context import ContextText, HistoryTarget, PastOccurrence
from my_pa.domain.meeting.model import (
    MeetingListRequest,
    MeetingSearchRequest,
    MeetingStatus,
    NormalizedAttendee,
)
from my_pa.domain.meeting.prep_dispatch import PrepJob
from my_pa.domain.meeting.prep_sources import RegisterReading
from my_pa.domain.meeting.prep_write import PrepWriteOrder, PrepWriteReceipt
from my_pa.domain.meeting_sync.model import (
    EventStatus,
    ProviderBindingState,
    ProviderEventIdFormat,
)
from my_pa.domain.policy.decision import validate_policy_version
from my_pa.domain.program.membership import BridgeLink, EntityNode, MemberEdge
from my_pa.domain.program.reportability import MetricId, SyncTarget
from my_pa.domain.project_controls.category import ConstraintCategory, ConstraintCategoryState
from my_pa.domain.project_controls.constraint import ProjectConstraint
from my_pa.domain.project_controls.history import (
    ConstraintCategoryHistoryEntry,
    ConstraintHistoryEntry,
    ConstraintProjectSettingsHistoryEntry,
)
from my_pa.domain.project_controls.read_models import (
    ConstraintCategoryRow,
    ConstraintEvidenceLinkRow,
    ConstraintHistoryPosition,
    ConstraintHistoryRow,
    ConstraintListSpec,
    ConstraintOverviewFacts,
    ConstraintPartyRow,
    ConstraintPortfolioListSpec,
    ConstraintRelationshipRow,
    ConstraintSyncFacts,
    PersistedConstraintRecord,
    ProjectCalendar,
)
from my_pa.domain.project_controls.relationship import ConstraintRelationship
from my_pa.domain.project_controls.revision import ConstraintRevision
from my_pa.domain.project_controls.settings import ConstraintProjectSettings
from my_pa.domain.project_documents.association import (
    AssociationRecord as ProjectDocumentAssociation,
)
from my_pa.domain.project_documents.association import ProjectMarkers as ProjectDocumentMarkers
from my_pa.domain.project_documents.association import ProposalInput as ProjectDocumentProposalInput
from my_pa.domain.project_documents.catalog import (
    AdmissionRecord as ProjectDocumentAdmissionRecord,
)
from my_pa.domain.project_documents.catalog import ContentStatus as ProjectDocumentContentStatus
from my_pa.domain.project_documents.catalog import CoverageCounts as ProjectDocumentCoverage
from my_pa.domain.project_documents.catalog import Head as ProjectDocumentHead
from my_pa.domain.project_documents.catalog import KindState as ProjectDocumentKindState
from my_pa.domain.project_documents.catalog import PassageEvidence as ProjectDocumentPassage
from my_pa.domain.project_documents.catalog import Registration as ProjectDocumentRegistration
from my_pa.domain.project_documents.classification import (
    ClassificationCoverage as ProjectDocumentClassificationCoverage,
)
from my_pa.domain.project_documents.classification import (
    NativeRecord as ProjectDocumentNativeClassification,
)
from my_pa.domain.project_documents.contract import PublicationKind as ProjectDocumentKind
from my_pa.domain.project_documents.enrichment_reads import (
    FactCandidate,
    NotesRecord,
    ServedFact,
)
from my_pa.domain.project_documents.health import (
    ConsumerHealth as ProjectDocumentConsumerHealth,
)
from my_pa.domain.project_documents.mirror import MirrorBinding as ProjectDocumentMirrorBinding
from my_pa.domain.project_documents.mirror import MirrorCoverage as ProjectDocumentMirrorCoverage
from my_pa.domain.project_documents.reads import (
    HistoryRow as ProjectDocumentHistoryRow,
)
from my_pa.domain.project_documents.reads import ItemFilters as ProjectDocumentItemFilters
from my_pa.domain.project_documents.reads import ItemHit as ProjectDocumentItemHit
from my_pa.domain.project_documents.reads import ItemRecord as ProjectDocumentItemRecord
from my_pa.domain.project_documents.reads import (
    LibraryCoverage as ProjectDocumentLibraryCoverage,
)
from my_pa.domain.project_documents.reads import ObservedItem as ProjectDocumentObservedItem
from my_pa.domain.project_documents.reads import ParsedQuery as ProjectDocumentQuery
from my_pa.domain.project_documents.reads import PassageHit as ProjectDocumentPassageHit
from my_pa.domain.project_documents.reads import VariantRow as ProjectDocumentVariantRow
from my_pa.domain.project_documents.register import NativeHit, RegisterRow
from my_pa.domain.project_documents.relations import (
    CurrentDocument as ProjectDocumentCurrentVersion,
)
from my_pa.domain.project_documents.relations import EndpointKind as ProjectDocumentEndpointKind
from my_pa.domain.project_documents.relations import RelationState as ProjectDocumentRelationState
from my_pa.domain.project_documents.relations import StoredMember as ProjectDocumentFamilyMember
from my_pa.domain.project_documents.relations import StoredRelation as ProjectDocumentRelation
from my_pa.domain.project_documents.semantic import (
    SemanticCoverage as ProjectDocumentSemanticCoverage,
)
from my_pa.domain.project_documents.semantic import (
    SemanticPassage as ProjectDocumentSemanticPassage,
)
from my_pa.domain.project_documents.semantic import SemanticState as ProjectDocumentSemanticState
from my_pa.domain.project_reports import model as report_model
from my_pa.domain.record_events import (
    EntityEventShape,
    RecordEventActorClass,
    RecordEventAuthority,
    RecordEventDraft,
    RecordEventFamily,
    RecordEventKind,
)
from my_pa.domain.relationship.authoring import (
    MAX_EVIDENCE_REFERENCES,
    MAX_INITIAL_ALIASES,
    MAX_INITIAL_IDENTIFIERS,
    EntityWriteOperation,
)
from my_pa.domain.relationship.entity import (
    AliasState,
    AliasType,
    Assignment,
    AssignmentType,
    DirectedWriteOperation,
    Entity,
    EntityAddress,
    EntityAlias,
    EntityCommunicationMethod,
    EntityName,
    EntityOrganizationProfile,
    EntityProjectParticipation,
    EntityRelationship,
    EntityRelationshipType,
    EntityStatus,
    EntityType,
    ExternalIdentifier,
    ExternalIdentifierNamespace,
    IdentifierState,
    LegalIdentityStatusCode,
    OrganizationKindCode,
    PersonOrganizationAffiliation,
)
from my_pa.domain.relationship.event import RelationshipEvent, RelationshipEventType
from my_pa.domain.relationship.governance import (
    DEFAULT_MUTATION_ACTOR_CLASS,
    DEFAULT_MUTATION_AUTHORITY,
    ENTITY_CHANGE_REASON_LIMIT,
    ActorClass,
    EntityAssertion,
    EntityAssertionEvidence,
    EntityFactEvidenceLink,
    EntityMergeRecord,
    EntityMutationEvent,
    EntityObservation,
    EntityProposal,
    EntityProposalEvidenceLink,
    EntityProposalState,
    EntityResolutionDecision,
    EvidenceRole,
    MutationAuthority,
    MutationRecordFamily,
    ObservationState,
)
from my_pa.domain.relationship.identity import (
    IdentityCandidateSet,
    IdentityObservation,
    IdentityResolution,
    ResolutionAction,
    UnresolvedMention,
)
from my_pa.domain.relationship.identity_correction import (
    IdentityEffect,
    IdentityEffectDraft,
    IdentityEffectFamily,
    IdentityOperation,
    IdentityPreview,
)
from my_pa.domain.relationship.memory import (
    MemoryActorClass,
    MemoryAdmission,
    MemoryAuthority,
    MemoryContextLink,
    MemoryKind,
    MemoryLifecycle,
    MemoryOperation,
    MemoryProposalEvidence,
    MemoryReceipt,
    RelationshipMemory,
    RelationshipMemoryProposal,
    RelationshipMemoryReviewCase,
    RelationshipMemoryVersion,
)
from my_pa.domain.relationship.profile import OrganizationProfile, PersonProfile
from my_pa.domain.relationship.reenrichment import (
    BindingCurrency,
    CurrentReenrichmentBindings,
    ReenrichmentBinding,
    ReenrichmentWork,
)
from my_pa.domain.reports.catalog import CatalogCursor, CatalogFilters
from my_pa.domain.reports.content import INLINE_CONTENT_MAX_BYTES
from my_pa.domain.reports.creator import ReportCreator
from my_pa.domain.reports.custody import (
    DEFAULT_RETENTION_HISTORY,
    CustodyAuthority,
    HoldRequest,
    HoldResult,
    ReportEligibilityInputs,
    ReportHoldEventRecord,
    RetentionPolicyView,
    RetentionResult,
    RetentionSetRequest,
)
from my_pa.domain.reports.publication import PublicationRequest, PublicationResult
from my_pa.domain.reports.records import (
    CatalogEntry,
    ManagedContentRecord,
    ReportHistoryPage,
    ReportLifecycleEventRecord,
    ReportVersionSummary,
    StoredReportVersion,
)
from my_pa.domain.reports.revision import (
    LifecycleRequest,
    LifecycleResult,
    UpdateRequest,
    UpdateResult,
)
from my_pa.domain.reports.transfer import TransferDeclaration
from my_pa.domain.reports.transfer import chunk_count as transfer_chunk_count
from my_pa.domain.reports.vocabulary import (
    AssociationTargetKind,
    ContentEncoding,
    ContentFormat,
    TransferState,
)
from my_pa.domain.schedule import (
    ParsedScheduleRow,
    ScheduleActivityObservation,
    ScheduleActivityRowView,
    ScheduleAdmission,
    ScheduleAdmissionRefusal,
    ScheduleCanonicalizationProgress,
    ScheduleFinalization,
    ScheduleImportApproval,
    ScheduleImportRequest,
    ScheduleIssueCode,
    ScheduleLease,
    ScheduleParseCounts,
    ScheduleParseIssue,
    ScheduleParserIdentity,
    ScheduleParserRun,
    ScheduleParserRunStart,
    SchedulePlan,
    SchedulePublication,
    SchedulePublicationDetail,
    SchedulePublicationRole,
    SchedulePublicationStatus,
    SchedulePublicationSummary,
    ScheduleRowType,
    ScheduleSeries,
    ScheduleSeriesSummary,
    StableScheduleActivity,
)
from my_pa.domain.schedule.baselines import (
    BaselineAction,
    BaselineEvent,
    BaselineRefusal,
    BaselineRequest,
    BaselineType,
    GoverningEvent,
)
from my_pa.domain.schedule.compare import ScheduleComparisonRow
from my_pa.domain.schedule.currency import CurrencyPublication
from my_pa.domain.schedule.p6_import import (
    P6Admission,
    P6AdmissionLimits,
    P6ImportRequest,
    P6Snapshot,
)
from my_pa.domain.schedule.p6_reads import (
    P6CaptureEvent,
    P6FieldObservation,
    P6FieldPredicate,
    P6PublicationRef,
    P6SeriesState,
    P6Sort,
)
from my_pa.domain.schedule.plane import PlaneProvenance, PlaneResultKind
from my_pa.domain.schedule.scenario.cpm import CpmResult, CpmStatus
from my_pa.domain.schedule.scenario.model import ScenarioContent, VersionLabel
from my_pa.domain.schedule.scenario.outputs import OutputKind
from my_pa.domain.schedule.scenario.snapshot import SnapshotReport
from my_pa.domain.schedule.series_match import MatchCandidate, MatchOutcome, MatchReason
from my_pa.domain.search.entity_links import EntityLinkRow, EntityLinkSubject, LinkPosition
from my_pa.domain.search.query import SearchMatch, SearchQuery, SearchRequest
from my_pa.domain.situation.continuity import (
    ClosureEvidenceKind,
    Commitment,
    CommitmentDirection,
    CommitmentState,
    CommitmentWorkView,
    ContinuityEvidenceState,
    ContinuityLifecycleEvent,
    ContinuityObjectKind,
    Decision,
    Task,
)
from my_pa.domain.situation.project_history import ProjectMutationReceipt
from my_pa.domain.situation.situation import (
    Frame,
    Project,
    ProjectEntityLink,
    ProjectSector,
    ProjectState,
    ProjectType,
    PulseItem,
    Situation,
    SituationState,
    Trace,
)
from my_pa.domain.source.enrollment import Enrollment, EnrollmentRequest
from my_pa.domain.source.provider import SourceProvider
from my_pa.domain.source.registry import ConfiguredSource
from my_pa.domain.task.bulk import TaskBulkOperation
from my_pa.domain.task.comment import TaskComment
from my_pa.domain.task.commitment import Commitment as CommitmentAggregate
from my_pa.domain.task.commitment_history import CommitmentHistoryEntry
from my_pa.domain.task.history import TaskHistoryEntry
from my_pa.domain.task.lifecycle import (
    TaskArchiveMode,
    TaskLifecycleState,
    TaskPriority,
    TaskWorkView,
)
from my_pa.domain.task.task import Task as TaskAggregate


class WorkCursorError(Exception):
    """A Work cursor anchor is absent from the authenticated Principal's partition."""


class ReenrichmentWorkRepository(Protocol):
    """Durable registration and atomic currency-bound application."""

    def register(self, binding: ReenrichmentBinding, *, at: datetime) -> ReenrichmentWork: ...

    def apply_claimed(
        self,
        principal_id: str,
        work_id: str,
        *,
        owner: str,
        current: CurrentReenrichmentBindings,
        apply: Callable[[ReenrichmentBinding, str], None],
        at: datetime,
    ) -> BindingCurrency: ...

    def observe_version(
        self,
        principal_id: str,
        *,
        namespace: str,
        key: str,
        version: str,
        at: datetime,
    ) -> ReenrichmentVersionObservation: ...


class ReenrichmentVersionObservation(Protocol):
    """Whether a server-owned current version advanced."""

    @property
    def changed(self) -> bool: ...


class BulkIdempotencyConflictError(Exception):
    """A concurrent bulk request claimed this Principal/idempotency key first."""


__all__ = [
    "INGEST_ADMITTED_BY_OPERATOR_CLI",
    "TRANSACTION_CONFLICT_SQLSTATES",
    "Acceptance",
    "AssignmentWriteRequest",
    "AuditSink",
    "AuthoringConflictError",
    "AuthoringReceipt",
    "BackfillCountRow",
    "BackfillExistingLink",
    "BackfillItemRecord",
    "BackfillLinkEndpoints",
    "BackfillPendingSource",
    "BackfillRunRecord",
    "BackfillSettlement",
    "CanvasWorkspaceConflictError",
    "CanvasWorkspaceRecord",
    "CanvasWorkspaceRepository",
    "CaptureAdmission",
    "CaptureAdmissionRequest",
    "CaptureLifecycleJobResumption",
    "CaptureLifecycleRepository",
    "CaptureRepository",
    "CaptureSearchMatch",
    "CaptureSearchOutcome",
    "CaptureSearchRequest",
    "CaptureSummary",
    "CitationLookupRepository",
    "CommitmentManagementRepository",
    "CommitmentManagementUnitOfWork",
    "CommitmentReferenceOwners",
    "CommunicationConversationStatusRecord",
    "CommunicationIdentifierRecord",
    "CommunicationMailboxItemRecord",
    "CommunicationMessageRecord",
    "CommunicationMessageStatusRecord",
    "CommunicationObservationRecord",
    "CommunicationObservationSignalsRecord",
    "CommunicationParticipantRecord",
    "CommunicationProjection",
    "CommunicationQuarantineRecord",
    "CommunicationRederiveDueRecord",
    "CommunicationSearchQuery",
    "CommunicationSearchQueryShape",
    "CommunicationSearchRow",
    "CommunicationSelfAddresses",
    "CommunicationSignalPassRecord",
    "CommunicationSnapshotTally",
    "CommunicationStatusFactsRecord",
    "CommunicationStatusOverrideEventRecord",
    "CommunicationStatusSignalRecord",
    "CommunicationStatusStateRecord",
    "CommunicationStatusSummary",
    "CommunicationStatusViewRecord",
    "CommunicationsRepository",
    "ConstraintManagementRepository",
    "ConstraintManagementUnitOfWork",
    "ConstraintRevisionSnapshot",
    "ContextPreferenceRepository",
    "ContextRunRepository",
    "ContinuityAuthoringRepository",
    "ContinuityReadRepository",
    "ContinuityRepository",
    "CounterpartyOption",
    "CoveredProviderBinding",
    "DirectedReceipt",
    "EnrollmentRepository",
    "EntitiesRepository",
    "EntityChildPage",
    "EntityGraphPage",
    "EntityLinkReadRepository",
    "EntityMutationAdmission",
    "EntityMutationReceipt",
    "EntitySummary",
    "EntityWriteRequest",
    "EvidenceUnavailableError",
    "FrameRepository",
    "GeneralReportRepository",
    "IngestApplied",
    "IngestConsumer",
    "IngestConsumerHandler",
    "IngestCoverageDeclaration",
    "IngestCoverageWindowRecord",
    "IngestPrepared",
    "IngestRunOutcome",
    "IngestRunRecord",
    "IngestRunSnapshotOutcome",
    "IngestRunSnapshotRecord",
    "IngestRunTrigger",
    "IngestSnapshotPathRecord",
    "IngestSnapshotRecord",
    "IngestSnapshotStatus",
    "IngestSourceRecord",
    "IngestionRepository",
    "InitialAlias",
    "InitialIdentifier",
    "IssueCursorError",
    "IssueListPage",
    "IssueRecord",
    "IssueRepository",
    "IssueRevisionRecord",
    "IssueTimelineRepository",
    "KnowledgeAssertionHistory",
    "KnowledgeAssertionPage",
    "KnowledgeAssertionRepository",
    "KnowledgeAssertionReveal",
    "KnowledgeAssertionRow",
    "KnowledgeCaptureWithdrawnError",
    "KnowledgeCheckpointKindMismatchError",
    "KnowledgeCheckpointRequest",
    "KnowledgeCheckpointResult",
    "KnowledgeConcurrentDuplicateError",
    "KnowledgeContextAnnotation",
    "KnowledgeCorrectedCandidate",
    "KnowledgeCreateEvidence",
    "KnowledgeCreateRequest",
    "KnowledgeEvidenceNotFoundError",
    "KnowledgeEvidenceRow",
    "KnowledgeIdempotencyConflictError",
    "KnowledgeLedgerInvariantError",
    "KnowledgeMutationRow",
    "KnowledgeRecord",
    "KnowledgeRepository",
    "KnowledgeReviewCaseRow",
    "KnowledgeReviewDecisionRequest",
    "KnowledgeReviewDecisionResult",
    "KnowledgeSourceBinding",
    "KnowledgeSourceProfileUnboundError",
    "KnowledgeSubjectNotCanonicalError",
    "KnowledgeSubmissionResult",
    "KnowledgeSubmitEvidence",
    "KnowledgeSubmitRequest",
    "KnowledgeSupersessionGuardError",
    "KnowledgeTriggerNotFoundError",
    "LineageBackfillRepository",
    "LineageEndpoint",
    "LineageFactCut",
    "LineageIdempotencyConflictError",
    "LineageIssueAsOf",
    "LineageLinkEvidence",
    "LineageNoteVersionRef",
    "LineageReadTimeoutError",
    "LineageResolvedRecord",
    "LineageScheduleFacts",
    "LineageSourceVersion",
    "LineageWriteRequestRecord",
    "LineageWriterBudget",
    "LinkHeadRecord",
    "LinkRevisionRecord",
    "ManagedAdmission",
    "ManagedByteStore",
    "ManagedDocumentRepository",
    "ManagedWriteRequest",
    "MeetingAttachmentRecord",
    "MeetingAttendeeRecord",
    "MeetingContextCandidateInput",
    "MeetingContextCandidateQuery",
    "MeetingContextCandidateRow",
    "MeetingContextInput",
    "MeetingCursorAnchor",
    "MeetingEntityState",
    "MeetingHistoryCandidate",
    "MeetingHistoryHead",
    "MeetingHistoryPrep",
    "MeetingListPage",
    "MeetingMatchCandidate",
    "MeetingNoteRecord",
    "MeetingNoteVersionPage",
    "MeetingNoteVersionRecord",
    "MeetingNotebookRepository",
    "MeetingPrepRecord",
    "MeetingPrepRepository",
    "MeetingPrepVersionRecord",
    "MeetingProviderBindingRecord",
    "MeetingProviderKeyTombstoneRecord",
    "MeetingProviderReconciliationPassRecord",
    "MeetingProviderReviewMarkRecord",
    "MeetingRecord",
    "MeetingRecordHead",
    "MeetingRecordNoteHead",
    "MeetingRepository",
    "MeetingReviewScopeCounts",
    "MeetingSeriesProviderBindingRecord",
    "MeetingSyncApplyOutcome",
    "MeetingSyncEventRecord",
    "MeetingSyncPublicationRecord",
    "MeetingSyncRepository",
    "MeetingTranscriptRecord",
    "MeetingWriteRequestRecord",
    "MemoryFeedFacts",
    "NotCreatedError",
    "NotebookDeliveryEntry",
    "NotebookDeliveryError",
    "NotebookDeliveryKind",
    "NotebookDeliveryPort",
    "NotebookDeliveryRecord",
    "NotebookDeliveryStatus",
    "NotebookMeetingInput",
    "NotebookPullPort",
    "NotebookWritePort",
    "Operation",
    "OperationQueue",
    "PortError",
    "PrepExtractionRecord",
    "PrepGapReportRecord",
    "PrepGapSearchRecord",
    "PrepGradeRecord",
    "PrepGradingFailureRecord",
    "PrepItemRecord",
    "PrepLessonApplication",
    "PrepLessonEventRecord",
    "PrepLessonRecord",
    "PrepLessonRepository",
    "PrepLessonRowRefused",
    "PrepLessonRunRecord",
    "PrepPlanRecord",
    "PrepReviewCandidate",
    "PrepReviewLeaseRecord",
    "PrepReviewRepository",
    "PrepReviewRulingRecord",
    "PrepRunRecord",
    "ProgramMemberEdges",
    "ProgramMembershipRepository",
    "ProgramMetricsRepository",
    "ProgramReadUnavailableError",
    "ProgramSyncFacts",
    "ProjectDocumentAssociationRepository",
    "ProjectDocumentClassificationRepository",
    "ProjectDocumentMirrorRepository",
    "ProjectDocumentReadRepository",
    "ProjectDocumentRegisterRepository",
    "ProjectDocumentRelationRepository",
    "ProjectLinkEventRecord",
    "ProjectRepository",
    "ProposalAdmissionConflictError",
    "PulseRepository",
    "RecordEventFeedItem",
    "RecordEventPage",
    "RecordEventProvenance",
    "RecordEventProvenanceReview",
    "RecordEventProvenanceSubmission",
    "RecordEventReader",
    "RecordEventStager",
    "RecordEventWriter",
    "RecordLineageRepository",
    "RecordLinkRecord",
    "RelationshipEventRepository",
    "RelationshipRepository",
    "RelationshipWriteRequest",
    "RemoteDocument",
    "ReportAssociationTargetNotFoundError",
    "ReportIdempotencyConflictError",
    "ReportIntegrityError",
    "ReportNotFoundError",
    "ReportStaleLifecycleRevisionError",
    "ReportStaleVersionError",
    "ReportTransferConflictError",
    "ReportTransferDigestError",
    "ReportTransferNotFoundError",
    "ReportTransferQuotaError",
    "ReportTransferRepository",
    "ReportWithdrawnError",
    "RepositoryFailureError",
    "ReviewDecisionRequest",
    "ReviewRepository",
    "ReviewScopeLink",
    "ScheduleAdmissionRejectedError",
    "ScheduleIntegrityError",
    "ScheduleLeaseLostError",
    "ScheduleP6AdmissionRepository",
    "ScheduleP6ReadRepository",
    "ScheduleP6Repository",
    "ScheduleP6UnitOfWork",
    "ScheduleRepository",
    "ScheduleUnitOfWork",
    "SearchOutcome",
    "SituationRepository",
    "SourceProviders",
    "SourceRepository",
    "StagedProviderEvent",
    "TaskManagementRepository",
    "TaskManagementUnitOfWork",
    "TimelineLinkRevision",
    "TimelineNativeEvent",
    "TitleTermFrequencies",
    "TraceRepository",
    "TransactionConflictError",
    "TransferBegin",
    "TransferChunk",
    "TransferSession",
    "UnitOfWork",
    "UnknownScopeError",
    "UnreviewedMeetingRecord",
    "WorkerHealthRepository",
    "WorkerPlaneStatus",
    "WriteRequestConflictError",
    "WriteRequestEvidence",
    "WriteRequestRepository",
    "WriteRequestResult",
    "is_transaction_conflict",
    "transaction_conflict_in_chain",
]


class RelationshipRepository(ABC):
    """The governed identity writer and deterministic profile reader.

    There is intentionally no `create_person`, `link_observation`, or `merge`
    method. Canonical state enters only through `apply_resolution`, with the
    exact accepted identity-review decision carried in the resolution value.
    """

    @abstractmethod
    def record_observations(
        self, domain: str, observations: tuple[IdentityObservation, ...]
    ) -> int:
        """Idempotently retain source rows as observations, never people."""

    @abstractmethod
    def open_identity_review(
        self,
        candidates: IdentityCandidateSet,
        action: ResolutionAction,
        *,
        retained_person_id: str | None = None,
        prior_person_id: str | None = None,
    ) -> str:
        """Open one review over an explicit candidate set."""

    @abstractmethod
    def decide_identity_review(
        self,
        review_case_id: str,
        *,
        disposition: str,
        principal_id: str,
        decided_at: datetime,
    ) -> str:
        """Append an accept, reject, or defer decision."""

    @abstractmethod
    def apply_resolution(self, resolution: IdentityResolution, *, display_name: str) -> None:
        """Apply only the exact accepted review, preserving reversible lineage."""

    @abstractmethod
    def direct_merge(self, retained_person_id: str, prior_person_id: str) -> None:
        """Always deny before persistence; present to make the denial test non-vacuous."""

    @abstractmethod
    def profile(self, person_id: str, *, expected_domains: tuple[str, ...]) -> PersonProfile | None:
        """Build a cited profile and timeline over its exact observation set."""

    @abstractmethod
    def organization_profile(self, organization_id: str) -> OrganizationProfile | None:
        """Read time-aware affiliations and their exact observations."""

    @abstractmethod
    def record_source_affiliation(
        self,
        *,
        organization_id: str,
        organization_name: str,
        affiliation_id: str,
        person_id: str,
        observation_id: str,
        role: str | None,
        effective_from: datetime | None,
        effective_to: datetime | None,
    ) -> None:
        """Create organization context only from a governed, linked observation."""

    @abstractmethod
    def record_unresolved_mention(self, mention: UnresolvedMention) -> None:
        """Retain one source-bound unresolved identity without raw mention text."""

    @abstractmethod
    def attach_conversation_participant(
        self,
        conversation_id: str,
        *,
        person_id: str | None = None,
        unresolved_mention_id: str | None = None,
        observation_ids: tuple[str, ...] = (),
    ) -> str:
        """Attach exactly one resolved or unresolved target and exact support."""


# --- WP-RI-02: Entity repository port ----------------------------------------
#
# `EntitiesRepository` is the port for the generalized entity model introduced
# in WP-RI-01.  It is *additive*: it does not modify or replace
# `RelationshipRepository`, which remains the governed identity writer and
# deterministic profile reader for the person-and-organization plane.
#
# Every method takes `principal_id` from the caller and it is the authenticated
# caller's partition, exactly as `RelationshipRepository` and
# `TaskManagementRepository` state: an entity belonging to another Principal is
# answered as an absent one, and a write stamped with another Principal is
# refused before it is written.
#
# `EntitySummary` is a lightweight search result — the fields a list or search
# response needs without the full domain model's validation overhead.


@dataclass(frozen=True, slots=True)
class EntitySummary:
    """A lightweight entity summary for search and list results.

    Carries only the fields a caller needs to identify and display an entity
    without loading the full domain model.  `entity_id` and `entity_type`
    are the minimum required; all other fields are optional display hints.

    **Two disambiguators (`RI-AC-038`), added with defaults so every existing
    construction site keeps working.** The acceptance ledger recorded the gap as
    "`entities.search` returns ID/type/canonical/display/status only -- no
    disambiguators": two people genuinely called the same thing came back as two
    identical rows, and a caller looking at them had nothing to choose between
    them with. `affiliated_organizations` and `project_roles` are the two facts
    that separate them in practice -- who they work for, and what they are doing
    on which project.

    **A browse row, not a profile, and the ceiling is what makes that true.**
    Each collection is capped at `DISAMBIGUATOR_CEILING` deterministically
    ordered entries, so a person with forty affiliations does not turn a search
    page into a dossier and does not make one row cost forty times another. Both
    default to empty, which is what a caller sees for an entity with no current
    affiliation and no current project -- an ordinary fact, not a truncation, so
    nothing is disclosed about it.

    Only rows in the family's `active` state are carried: a superseded or
    retired affiliation records who somebody *used* to work for, and a browse
    row that offered it as a way of telling two people apart would be offering
    an answer that is no longer true.
    """

    #: How many of each disambiguator one row carries. Small on purpose: this is
    #: the number that keeps a list row a list row, and the collections are cut
    #: on a deterministic order so the same page always cuts the same way.
    DISAMBIGUATOR_CEILING: ClassVar[int] = 3

    entity_id: str
    entity_type: EntityType
    canonical_name: str
    display_name: str
    status: EntityStatus
    affiliated_organizations: tuple[str, ...] = ()
    project_roles: tuple[str, ...] = ()

    @staticmethod
    def project_role(project_display_name: str, role_text: str | None) -> str:
        """One project engagement, as the single string a browse row carries.

        Composed here rather than at each of the three construction sites, so
        the server, the in-memory fake and the evaluation corpus cannot spell
        the same fact differently -- which is how a unit test comes to assert a
        string the server never produces. `role_text` is nullable in the schema
        and a participation with no recorded role is an ordinary row, so the
        project's own name is the whole answer then.
        """
        return f"{role_text} on {project_display_name}" if role_text else project_display_name


# --- WP-RI-A-02: the entity plane's governed writes ---------------------------
#
# One request shape for every governed change, the way `MemoryWriteRequest` is one
# shape for four. The alternative -- ten request records -- would be ten copies
# of the same seven server-owned fields and ten places the digest that decides a
# replay could be spelled differently.
#
# **Every identifier a write mints travels in the request and is excluded from
# the digest.** That is `MemoryWriteRequest`'s ordering and it is here for the
# same reason: an entity and its first alias are inserted in one statement pair,
# so both identifiers have to exist before either row does, and a digest that
# included them would make every retry a fresh key -- which is to say, no
# idempotency at all.


@dataclass(frozen=True, slots=True)
class InitialAlias:
    """One name form recorded with the entity it belongs to, at creation.

    `alias_id` is minted by the caller of the port and is excluded from the
    request digest; the three remaining fields are what a repeat of the same
    request would carry again, so those are what the digest reads.
    """

    alias_id: str
    alias_type: AliasType
    normalized_value: str
    display_value: str

    def __post_init__(self) -> None:
        validate_identifier(self.alias_id, IdKind.ENTITY_ALIAS)
        if not isinstance(self.alias_type, AliasType):
            raise ValueError("an initial alias has a closed alias type")
        if not self.normalized_value.strip() or not self.display_value.strip():
            raise ValueError("an initial alias carries both of its forms")


@dataclass(frozen=True, slots=True)
class InitialIdentifier:
    """One external identity recorded with the entity it belongs to, at creation."""

    identifier_id: str
    namespace: ExternalIdentifierNamespace
    normalized_value: str
    display_value: str

    def __post_init__(self) -> None:
        validate_identifier(self.identifier_id, IdKind.EXTERNAL_IDENTIFIER)
        if not isinstance(self.namespace, ExternalIdentifierNamespace):
            raise ValueError("an initial external identifier has a closed namespace")
        if not self.normalized_value.strip() or not self.display_value.strip():
            raise ValueError("an initial external identifier carries both of its forms")


def _check_write_authority(authority: MutationAuthority, actor_class: ActorClass) -> None:
    """The one rule the three write requests share about the pair they carry.

    **The two halves are checked against each other rather than each against a
    list**, because either alone is satisfiable by a value that makes the other
    a lie. `review_accepted` says a review case was dispositioned and
    `review_promotion` says the act was that disposition being carried out; a
    row claiming the first under `user` would attribute a source's conclusion to
    the person who merely accepted it, and a row claiming `review_promotion`
    under `user_confirmed_assertion` would say the user asserted what a promotion
    executed. `MutationAuthority.SYSTEM_DETERMINISTIC` is refused outright on
    these three requests: it "may never, by itself, create or merge an identity"
    by its own definition, and every operation these requests carry is either an
    identity assertion or a fact about one.

    Stated once and called from three `__post_init__`s rather than written three
    times, on `_directed_digest`'s argument: two copies of a rule are two things
    that can start disagreeing.
    """
    if not isinstance(authority, MutationAuthority):
        raise ValueError("an entity write names a known mutation authority")
    if not isinstance(actor_class, ActorClass):
        raise ValueError("an entity write names a known actor class")
    if authority is MutationAuthority.SYSTEM_DETERMINISTIC:
        raise ValueError("a governed entity write is not system-deterministic")
    if (authority is MutationAuthority.REVIEW_ACCEPTED) is not (
        actor_class is ActorClass.REVIEW_PROMOTION
    ):
        raise ValueError("review-accepted authority is carried by a review promotion, and only it")


@dataclass(frozen=True, slots=True)
class EntityWriteRequest:
    """One governed change to the entity plane, already normalized and stamped.

    **Nothing a caller may not choose has a field it could arrive in.** There is
    no `principal_id` a transport controls, no `version` and no
    `superseded_by_entity_id`: the first is the authenticated partition the
    application supplies, and the rest are the server's. A payload naming one is
    refused by the command constructor before this record is built, because the
    command has no such field either.

    **`authority` and `actor_class` are fields, and `WP-RI-B-05` is why.** This
    record carried neither until review promotion had to execute: the writers
    stamped `user_confirmed_assertion` from a module constant, so a fact a
    reviewer accepted from a source or a local model would have been recorded as
    one the user asserted, which section 14 forbids in as many words. They are
    still not caller-supplied and cannot become so -- the transport commands
    have no such field, `FORBIDDEN_PAYLOAD_FIELDS` refuses both names inside a
    proposal payload, and the only two constructors of this record are
    `application.entity_authoring` and the promotion path in
    `application.entity_governance`. What changed is that the *server* now has
    two honest values to choose between instead of one, and `__post_init__`
    keeps the pair consistent: `review_accepted` appears exactly with
    `review_promotion`, so neither half can be stamped without the other.

    `entity_id` is `None` exactly on a create, where `minted_entity_id` carries
    the identifier the server issued instead. `expected_version` is required for
    every operation *except* create, because a state-dependent write without one
    is a blind write, and a create has no state to have read.

    **`expected_version` is the entity's, on every operation including the child
    ones.** A binding, a retirement and an alias correction all change what the
    entity says about itself, so the entity is the aggregate and its version is
    the one concurrency control the plane has. `target_child_version` is the
    *second* expectation the two transition operations carry, so a caller that
    read one identifier and a stale entity, or a current entity and a stale
    identifier, is refused either way rather than in one direction only.
    """

    operation: EntityWriteOperation
    #: The public capability name this write was authorized as. Part of the
    #: ledger's idempotency unique, because one key replayed against a different
    #: capability is a different request and answering it from that row would be
    #: wrong.
    capability: str
    principal_id: str
    correlation_id: str
    audit_id: str
    idempotency_key: str
    server_received_at: datetime
    #: The ledger row this write will be recorded as. Minted here for the reason
    #: every other identifier is: it has to exist before the row does.
    event_id: str
    entity_id: str | None
    expected_version: int | None
    minted_entity_id: str | None = None
    minted_child_id: str | None = None
    entity_type: EntityType | None = None
    display_name: str | None = None
    canonical_name: str | None = None
    status: EntityStatus | None = None
    target_child_id: str | None = None
    target_child_version: int | None = None
    namespace: ExternalIdentifierNamespace | None = None
    alias_type: AliasType | None = None
    normalized_value: str | None = None
    display_value: str | None = None
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    reason: str | None = field(default=None, repr=False)
    #: Capture spans the caller cites for this change. Verified against this
    #: Principal by the implementation before any link row is written.
    evidence: tuple[str, ...] = ()
    initial_aliases: tuple[InitialAlias, ...] = ()
    initial_identifiers: tuple[InitialIdentifier, ...] = ()
    #: Minted link identifiers, one per evidence reference and in the same
    #: order. Excluded from the digest with every other minted identifier.
    minted_evidence_link_ids: tuple[str, ...] = ()
    #: What admitted this change, and under whose class it is recorded. The
    #: defaults are the direct authoring path's, so every existing construction
    #: means what it meant before this pair existed.
    authority: MutationAuthority = DEFAULT_MUTATION_AUTHORITY
    actor_class: ActorClass = DEFAULT_MUTATION_ACTOR_CLASS

    def __post_init__(self) -> None:
        validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        validate_identifier(self.correlation_id, IdKind.CORRELATION)
        validate_identifier(self.audit_id, IdKind.AUDIT)
        validate_identifier(self.event_id, IdKind.ENTITY_MUTATION_EVENT)
        _check_write_authority(self.authority, self.actor_class)
        creating = self.operation is EntityWriteOperation.CREATE
        if creating is (self.entity_id is not None):
            raise ValueError("an entity creation names no entity; every other operation does")
        if creating is (self.minted_entity_id is None):
            raise ValueError("an entity creation carries the identifier the server issued")
        if creating is (self.expected_version is not None):
            raise ValueError("a state-dependent entity write names the version it expects")
        if self.entity_id is not None:
            validate_identifier(self.entity_id, IdKind.ENTITY)
        if self.minted_entity_id is not None:
            validate_identifier(self.minted_entity_id, IdKind.ENTITY)
        if self.expected_version is not None and self.expected_version < 1:
            raise ValueError("an expected entity version starts at one")
        if self.target_child_version is not None and self.target_child_version < 1:
            raise ValueError("an expected child version starts at one")
        if self.operation.names_an_existing_child != (self.target_child_id is not None):
            raise ValueError("a child transition names the record it transitions, and only then")
        if self.operation.names_an_existing_child != (self.target_child_version is not None):
            raise ValueError("a child transition names the child version it expects")
        if self.target_child_id is not None:
            validate_identifier(
                self.target_child_id,
                IdKind.EXTERNAL_IDENTIFIER
                if self.operation.writes_an_identifier
                else IdKind.ENTITY_ALIAS,
            )
        if self.minted_child_id is not None:
            validate_identifier(
                self.minted_child_id,
                IdKind.EXTERNAL_IDENTIFIER
                if self.operation.writes_an_identifier
                else IdKind.ENTITY_ALIAS,
            )
        if creating and (self.entity_type is None or self.display_name is None):
            raise ValueError("an entity creation carries a type and a display name")
        if not self.idempotency_key:
            raise ValueError("an entity write carries an idempotency key")
        if self.reason is not None and (
            not self.reason.strip() or len(self.reason) > ENTITY_CHANGE_REASON_LIMIT
        ):
            raise ValueError("an entity change reason is a bounded non-blank sentence")
        if len(self.evidence) > MAX_EVIDENCE_REFERENCES:
            raise ValueError("an entity write cites a bounded number of evidence records")
        if len(self.minted_evidence_link_ids) != len(self.evidence):
            raise ValueError("an entity write mints one link identifier per evidence record")
        if len(self.initial_aliases) > MAX_INITIAL_ALIASES:
            raise ValueError("an entity creation carries a bounded number of aliases")
        if len(self.initial_identifiers) > MAX_INITIAL_IDENTIFIERS:
            raise ValueError("an entity creation carries a bounded number of external identities")
        ensure_utc(self.server_received_at)

    @property
    def record_family(self) -> MutationRecordFamily:
        """Which canonical record family this write's primary record belongs to."""
        if self.operation.writes_an_identifier:
            return MutationRecordFamily.IDENTIFIER
        if self.operation.writes_an_alias:
            return MutationRecordFamily.ALIAS
        return MutationRecordFamily.ENTITY

    @property
    def payload_digest(self) -> str:
        """What makes a replay decidable, and a conflicting reuse detectable.

        Every field a caller supplied that could differ between two requests
        carrying one key, and none this layer added: the minted identifiers, the
        correlation identifier, the audit identifier and the receipt time are
        excluded because they differ on every attempt by construction, and
        including any one of them would make every retry a conflict rather than
        a replay.

        The evidence references *are* read, because two requests citing
        different evidence for the same change are different requests -- and
        answering the second from the first's receipt would report evidence as
        recorded that never was.
        """
        payload = {
            "operation": self.operation.value,
            "capability": self.capability,
            "entity_id": self.entity_id,
            "expected_version": self.expected_version,
            "entity_type": None if self.entity_type is None else self.entity_type.value,
            "display_name": self.display_name,
            "canonical_name": self.canonical_name,
            "status": None if self.status is None else self.status.value,
            "target_child_id": self.target_child_id,
            "target_child_version": self.target_child_version,
            "namespace": None if self.namespace is None else self.namespace.value,
            "alias_type": None if self.alias_type is None else self.alias_type.value,
            "normalized_value": self.normalized_value,
            "display_value": self.display_value,
            "effective_from": (
                None if self.effective_from is None else self.effective_from.isoformat()
            ),
            "effective_to": None if self.effective_to is None else self.effective_to.isoformat(),
            "reason": self.reason,
            "evidence": sorted(self.evidence),
            "initial_aliases": sorted(
                [alias.alias_type.value, alias.normalized_value, alias.display_value]
                for alias in self.initial_aliases
            ),
            "initial_identifiers": sorted(
                [
                    identifier.namespace.value,
                    identifier.normalized_value,
                    identifier.display_value,
                ]
                for identifier in self.initial_identifiers
            ),
        }
        return sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class EntityMutationReceipt:
    """What a caller is handed once one governed entity write commits.

    **The entity's version is on every receipt, whatever was written.** A child
    write advances the aggregate, so a caller that bound an identifier and then
    tried to retire one using the version it read before the bind would be
    refused -- and the receipt is where it learns the version it now holds
    without having to read the entity again.

    **`canonical_entity_id` is always absent today, and saying so is the point.**
    The completion contract's response shape names a canonical successor "if a
    redirect was met", so the field is here; what is *not* here is a path that
    fills it. A write that meets a merged-away entity refuses with
    `HistoricalEntityError` rather than following the redirect, because
    following it would apply a correction to an identity the caller never named,
    and a refusal produces no receipt. The successor is reached through
    `entities.get`, which returns `superseded_by_entity_id`; it is deliberately
    not carried in the refusal, because `application.errors.SafeDetail` is a
    closed token vocabulary that names fields and never values, and an
    identifier in a public error is a disclosure. The field is kept rather than
    dropped so the shape a later governed-merge capability answers with is
    already the one callers read.

    `created` distinguishes a write that happened from a replay that did not, so
    a retrying client can tell them apart without comparing versions.
    """

    event_id: str
    capability: str
    record_family: MutationRecordFamily
    record_id: str
    entity_id: str
    entity_version: int
    entity_status: EntityStatus
    idempotency_key: str
    issued_at: datetime
    created: bool
    child_id: str | None = None
    child_version: int | None = None
    child_state: str | None = None
    superseded_ids: tuple[str, ...] = ()
    evidence_link_ids: tuple[str, ...] = ()
    canonical_entity_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.event_id, IdKind.ENTITY_MUTATION_EVENT)
        validate_identifier(self.entity_id, IdKind.ENTITY)
        if self.entity_version < 1:
            raise ValueError("an entity receipt names a positive version")
        if self.child_version is not None and self.child_version < 1:
            raise ValueError("an entity receipt names a positive child version")
        if not isinstance(self.entity_status, EntityStatus):
            raise ValueError("an entity receipt names a known status")
        ensure_utc(self.issued_at)


@dataclass(frozen=True, slots=True)
class EntityMutationAdmission:
    """The outcome of one governed entity write: the receipt, and whether it is new."""

    receipt: EntityMutationReceipt
    created: bool


@dataclass(frozen=True, slots=True)
class EntityChildPage[
    T: (
        ExternalIdentifier,
        EntityAlias,
        EntityName,
        EntityAddress,
        EntityCommunicationMethod,
        EntityProjectParticipation,
    )
]:
    """One bounded page of an entity's identifiers, aliases or record-family rows.

    `is_truncated` is proved by reading one row past the ceiling rather than
    inferred from a full page, which is the rule every other listing on this
    plane follows: a page that happened to hold exactly `limit` rows and a page
    that was cut are different facts, and only one of them has a continuation.

    **`RI-ENT-WP-10` widened the constraint rather than declaring a second page
    class.** The four record families it pages carry the same fact this class
    already carries -- some rows and whether more were left behind -- and a
    parallel type would be a second place the overflow rule could drift from
    `identifier_page`'s.
    """

    records: tuple[T, ...]
    is_truncated: bool = False


@dataclass(frozen=True, slots=True)
class EntityGraphPage:
    """One bounded page of a seeded assignment+relationship neighborhood.

    `entities` includes every endpoint of the page's edges plus the seeds, so
    a known seed with no recorded edges is an empty graph of that seed rather
    than `not_found`. Truncation is the caller's to disclose from `limit+1`.
    """

    entities: tuple[Entity, ...]
    assignments: tuple[Assignment, ...]
    relationships: tuple[EntityRelationship, ...]


def _directed_digest(payload: dict[str, Any]) -> str:
    """The canonical-JSON sha256 the two directed write requests both compute.

    One function rather than two identical properties, for the reason
    `MemoryWriteRequest.payload_digest` states about its own exclusions: what
    makes a replay decidable is that the *same* material fields hash the same
    way, and two copies of a canonicalisation are two things that can start
    disagreeing about key order or separators.
    """
    return sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _moment(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


@dataclass(frozen=True, slots=True)
class AssignmentWriteRequest:
    """One request to create, revise or end an assignment, already normalized.

    **What is immutable is what is absent from a revise, not what is validated
    out of one.** `entity_id`, `assignment_type` and `scope_entity_id` are the
    assignment's semantic identity, and a `REVISE` carries `None` for all three
    because the application never puts a value there -- the command has no field
    to carry one. Correcting an identity is `END` followed by `CREATE`, which is
    the only shape in which the plane can say *both* what was believed and what
    replaced it.

    `expected_entity_version` and `expected_scope_version` are the endpoint
    versions a `CREATE` says it read. They are separate from `expected_version`,
    which is the *assignment's* own, and all three are checked: a create binds a
    new row to two existing entities, so an entity archived or merged between
    the caller's read and this write is exactly the interleaving optimistic
    concurrency exists to refuse.

    **`cleared` is how a revise removes a value, and its absence is how a revise
    keeps one.** `role=None` on a revise means "leave it alone", not "make it
    null" -- the Relationship Memory plane wrote `pinned=False` for an omitted
    field and silently unpinned memories on ordinary wording fixes, and this
    request refuses to repeat it. Removal is still reachable and is reachable
    only by naming the field. Stating a value and naming it in `cleared` is a
    contradiction the command refuses before this request is built.

    `evidence_refs` **replaces** the cited set on a revise rather than adding to
    it, exactly as `context_links` replaces on a memory revision: an additive
    field gives a caller no way to withdraw a citation it now knows to be wrong.
    An empty tuple on a revise therefore clears the citations, which is why it
    is a stated tuple and not an optional one.
    """

    operation: DirectedWriteOperation
    assignment_id: str | None
    principal_id: str
    entity_id: str | None
    expected_entity_version: int | None
    assignment_type: AssignmentType | None
    scope_entity_id: str | None
    expected_scope_version: int | None
    expected_version: int | None
    role: str | None
    discipline: str | None
    responsibility_class: str | None
    effective_from: datetime | None
    effective_to: datetime | None
    cleared: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    reason: str | None
    idempotency_key: str
    correlation_id: str
    audit_id: str
    server_received_at: datetime
    #: What admitted this change, and under whose class it is recorded. See
    #: `EntityWriteRequest` for why the pair is a field rather than a constant
    #: at the writer, and `_check_write_authority` for the rule between them.
    #: Deliberately outside `payload_digest`: the digest is over what a *caller*
    #: supplied, and this pair is chosen by the server from which path is
    #: executing, so including it would make an idempotency key mean something
    #: different depending on who replayed it.
    authority: MutationAuthority = DEFAULT_MUTATION_AUTHORITY
    actor_class: ActorClass = DEFAULT_MUTATION_ACTOR_CLASS

    def __post_init__(self) -> None:
        validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        validate_identifier(self.correlation_id, IdKind.CORRELATION)
        validate_identifier(self.audit_id, IdKind.AUDIT)
        _check_write_authority(self.authority, self.actor_class)
        creating = self.operation is DirectedWriteOperation.CREATE
        if creating is (self.assignment_id is not None):
            raise ValueError("an assignment creation names no assignment; the others do")
        if creating is (self.expected_version is not None):
            raise ValueError("a state-dependent assignment write names the version it expects")
        if self.assignment_id is not None:
            validate_identifier(self.assignment_id, IdKind.ASSIGNMENT)
        if creating:
            if self.entity_id is None or self.assignment_type is None:
                raise ValueError("an assignment creation names its subject and its type")
            validate_identifier(self.entity_id, IdKind.ENTITY)
            if self.scope_entity_id is not None:
                validate_identifier(self.scope_entity_id, IdKind.ENTITY)
        elif (
            self.entity_id is not None
            or self.assignment_type is not None
            or self.scope_entity_id is not None
        ):
            raise ValueError("only an assignment creation states its semantic identity")
        if (self.operation is DirectedWriteOperation.END) is (self.reason is None):
            raise ValueError("an assignment end carries a reason and no other operation does")
        if self.expected_version is not None and self.expected_version < 1:
            raise ValueError("an expected assignment version starts at one")
        for expected in (self.expected_entity_version, self.expected_scope_version):
            if expected is not None and expected < 1:
                raise ValueError("an expected entity version starts at one")
        if not self.idempotency_key:
            raise ValueError("an assignment write carries an idempotency key")
        ensure_utc(self.server_received_at)

    @property
    def payload_digest(self) -> str:
        """What decides replay against conflict for one idempotency key.

        Every field a caller supplied that could differ between two requests
        carrying one key, and none this layer added: the correlation identifier,
        the audit identifier and the receipt time are excluded because they
        differ on every attempt by construction, and including any of them would
        make every retry a conflict. The minted assignment identifier is not in
        the request at all on a create, for the same reason.
        """
        return _directed_digest(
            {
                "operation": self.operation.value,
                "assignment_id": self.assignment_id,
                "expected_version": self.expected_version,
                "entity_id": self.entity_id,
                "expected_entity_version": self.expected_entity_version,
                "assignment_type": (
                    None if self.assignment_type is None else self.assignment_type.value
                ),
                "scope_entity_id": self.scope_entity_id,
                "expected_scope_version": self.expected_scope_version,
                "role": self.role,
                "discipline": self.discipline,
                "responsibility_class": self.responsibility_class,
                "effective_from": _moment(self.effective_from),
                "effective_to": _moment(self.effective_to),
                "cleared": sorted(self.cleared),
                "evidence_refs": sorted(self.evidence_refs),
                "reason": self.reason,
            }
        )


@dataclass(frozen=True, slots=True)
class RelationshipWriteRequest:
    """One request to create, revise or end a directed edge, already normalized.

    **A revise carries effective dates and evidence and nothing else.** An
    edge's semantic identity is `(from, type, to, scope)` -- all four -- so there
    is no descriptive field left over for a revise to touch, and there is
    deliberately no field here through which a caller could redirect an edge.
    Retargeting is `END` plus `CREATE`, which is also the only way a reader can
    later tell that the first edge was ever asserted.

    **Nothing here generates a reciprocal edge.** `works_for` does not imply
    `manages`, and a plane that minted the inverse would be asserting a fact the
    user did not state and could not later withdraw independently.
    """

    operation: DirectedWriteOperation
    relationship_id: str | None
    principal_id: str
    from_entity_id: str | None
    expected_from_version: int | None
    relationship_type: EntityRelationshipType | None
    to_entity_id: str | None
    expected_to_version: int | None
    scope_entity_id: str | None
    expected_scope_version: int | None
    expected_version: int | None
    effective_from: datetime | None
    effective_to: datetime | None
    cleared: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    reason: str | None
    idempotency_key: str
    correlation_id: str
    audit_id: str
    server_received_at: datetime
    #: `AssignmentWriteRequest`'s pair, on its terms and outside the digest for
    #: the same reason.
    authority: MutationAuthority = DEFAULT_MUTATION_AUTHORITY
    actor_class: ActorClass = DEFAULT_MUTATION_ACTOR_CLASS

    def __post_init__(self) -> None:
        validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        validate_identifier(self.correlation_id, IdKind.CORRELATION)
        validate_identifier(self.audit_id, IdKind.AUDIT)
        _check_write_authority(self.authority, self.actor_class)
        creating = self.operation is DirectedWriteOperation.CREATE
        if creating is (self.relationship_id is not None):
            raise ValueError("an edge creation names no edge; the others do")
        if creating is (self.expected_version is not None):
            raise ValueError("a state-dependent edge write names the version it expects")
        if self.relationship_id is not None:
            validate_identifier(self.relationship_id, IdKind.ENTITY_RELATIONSHIP)
        if creating:
            if (
                self.from_entity_id is None
                or self.to_entity_id is None
                or self.relationship_type is None
            ):
                raise ValueError("an edge creation names both endpoints and its type")
            validate_identifier(self.from_entity_id, IdKind.ENTITY)
            validate_identifier(self.to_entity_id, IdKind.ENTITY)
            if self.scope_entity_id is not None:
                validate_identifier(self.scope_entity_id, IdKind.ENTITY)
        elif (
            self.from_entity_id is not None
            or self.to_entity_id is not None
            or self.relationship_type is not None
            or self.scope_entity_id is not None
        ):
            raise ValueError("only an edge creation states its semantic identity")
        if (self.operation is DirectedWriteOperation.END) is (self.reason is None):
            raise ValueError("an edge end carries a reason and no other operation does")
        if self.expected_version is not None and self.expected_version < 1:
            raise ValueError("an expected edge version starts at one")
        for expected in (
            self.expected_from_version,
            self.expected_to_version,
            self.expected_scope_version,
        ):
            if expected is not None and expected < 1:
                raise ValueError("an expected entity version starts at one")
        if not self.idempotency_key:
            raise ValueError("an edge write carries an idempotency key")
        ensure_utc(self.server_received_at)

    @property
    def payload_digest(self) -> str:
        """What decides replay against conflict, on `AssignmentWriteRequest`'s terms."""
        return _directed_digest(
            {
                "operation": self.operation.value,
                "relationship_id": self.relationship_id,
                "expected_version": self.expected_version,
                "from_entity_id": self.from_entity_id,
                "expected_from_version": self.expected_from_version,
                "relationship_type": (
                    None if self.relationship_type is None else self.relationship_type.value
                ),
                "to_entity_id": self.to_entity_id,
                "expected_to_version": self.expected_to_version,
                "scope_entity_id": self.scope_entity_id,
                "expected_scope_version": self.expected_scope_version,
                "effective_from": _moment(self.effective_from),
                "effective_to": _moment(self.effective_to),
                "cleared": sorted(self.cleared),
                "evidence_refs": sorted(self.evidence_refs),
                "reason": self.reason,
            }
        )


@dataclass(frozen=True, slots=True)
class DirectedReceipt:
    """What one admitted directed write leaves behind.

    **The mutation-ledger row is the receipt on this plane**, which is why
    `mutation_event_id` is the identifier a caller is handed rather than a
    reference into a receipt store this Phase does not build. The row is
    append-only, carries the request digest, the idempotency key, the before and
    after state and the audit identifier, so re-reading it answers every
    question a separate receipt record would have.

    `replayed` says the write did not happen this time because it had already
    happened under this key. It is a separate field from anything in the payload
    because a caller retrying after a timeout has to be able to tell "I did this"
    from "this was already done", and both are successes.
    """

    mutation_event_id: str
    record_id: str
    record_family: MutationRecordFamily
    prior_version: int | None
    version: int
    state: str
    audit_id: str
    idempotency_key: str
    superseded_id: str | None
    evidence_refs: tuple[str, ...]
    issued_at: datetime
    replayed: bool


@dataclass(frozen=True, slots=True)
class PreviewAmbiguity:
    """One record a merge preview could not attribute to a single identity.

    `reason` and `allowed_dispositions` are strings rather than closed domain
    vocabularies because the vocabularies belong to the work package that decides
    *how* an ambiguity is settled, and this port only has to carry the answer to
    the row. Both are closed at the server -- `a_preview_ambiguity_reason_is_known`
    and `a_preview_ambiguity_offers_a_bounded_choice` -- so an unknown value is
    refused rather than stored, which is the fail-closed half of the rule this
    dataclass cannot yet state in types.

    `evidence_summary` is counts and identifiers. A summary column on a record
    whose subject is somebody's identity is where source text eventually lands,
    so what may go in it is the writer's contract and the server checks only its
    shape.
    """

    preview_id: str
    ambiguity_id: str
    record_family: IdentityEffectFamily
    record_id: str
    reason: str
    allowed_dispositions: tuple[str, ...]
    allowed_target_entity_ids: tuple[str, ...]
    evidence_summary: Mapping[str, object]
    created_at: datetime

    def __post_init__(self) -> None:
        validate_identifier(self.preview_id, IdKind.ENTITY_IDENTITY_PREVIEW)
        validate_identifier(self.ambiguity_id, IdKind.ENTITY_IDENTITY_AMBIGUITY)
        validate_identifier(self.record_id)
        if not isinstance(self.record_family, IdentityEffectFamily):
            raise ValueError("a preview ambiguity names a closed record family")
        if not self.allowed_dispositions:
            raise ValueError("a preview ambiguity offers at least one disposition")
        for entity_id in self.allowed_target_entity_ids:
            validate_identifier(entity_id, IdKind.ENTITY)
        ensure_utc(self.created_at)


@dataclass(frozen=True, slots=True)
class AmbiguitySettlement:
    """What one identity operation did about one ambiguity the preview raised.

    `target_entity_id` is present exactly when the disposition assigns one, which
    is checked here and again by
    `an_ambiguity_settlement_names_a_target_exactly_when_it_assigns`: a target
    without an assignment and an assignment without a target are both records of
    a decision that was not made.
    """

    identity_operation_id: str
    ambiguity_id: str
    record_family: IdentityEffectFamily
    record_id: str
    disposition: str
    target_entity_id: str | None
    settled_at: datetime

    def __post_init__(self) -> None:
        validate_identifier(self.identity_operation_id, IdKind.ENTITY_IDENTITY_OPERATION)
        validate_identifier(self.ambiguity_id, IdKind.ENTITY_IDENTITY_AMBIGUITY)
        validate_identifier(self.record_id)
        if not isinstance(self.record_family, IdentityEffectFamily):
            raise ValueError("an ambiguity settlement names a closed record family")
        if (self.disposition == "assign_to_entity") is not (self.target_entity_id is not None):
            raise ValueError("an ambiguity settlement names a target exactly when it assigns one")
        if self.target_entity_id is not None:
            validate_identifier(self.target_entity_id, IdKind.ENTITY)
        ensure_utc(self.settled_at)


class EntitiesRepository(ABC):
    """The generalized entity read/write port for relationship intelligence v0.3.

    **Additive alongside `RelationshipRepository`.** This port serves the
    `Entity`/`ExternalIdentifier`/`Assignment`/`EntityRelationship` model
    introduced in WP-RI-01.  The existing `RelationshipRepository` serves the
    person-and-organization-only WP-9 substrate and is not modified.

    **`principal_id` is a parameter on every method**, and it is the
    authenticated caller's partition, never a caller-supplied field: the
    concrete repository stamps every write with it and filters every read by
    it, so an entity belonging to another Principal is unreachable through
    this port.

    **Authorization is checked centrally in `authorization.py`**, not in the
    repository.  This port performs only data access; it does not decide
    whether the caller may access it.
    """

    @abstractmethod
    def search(
        self,
        principal_id: str,
        query: str,
        entity_type: EntityType | None = None,
        limit: int = 50,
        *,
        after_entity_id: str | None = None,
    ) -> list[EntitySummary]:
        """One bounded page of entities `query` reaches, by name or by context.

        `after_entity_id` continues a previous page: it names the last entity of
        that page, and the rows after it in this read's own `(canonical_name,
        entity_id)` order come back. It was the last read on this plane without a
        continuation — every other listing could be paged and this one, the
        browse surface a person actually scrolls, could only be truncated.

        A case-insensitive substring match, scoped by `principal_id` and
        optionally by `entity_type`, over seven columns' worth of question. The
        entity's own `canonical_name` and `display_name`; and, as correlated
        existence tests inside the same partition-guarded statement, its
        **typed names** (`entity_names`), its **communication values**
        (`entity_communication_methods`), its **affiliations** (the `job_title`
        and the affiliated organization's own name), its **project roles** (the
        participation's `role_text` and `project_display_name`, for this entity
        as participant), and the **labels of its relationship types**. Every one
        of those matches only rows in the `active` state: a retired or
        superseded child row records what an entity used to be, and a browse
        query did not ask that.

        **Aliases are still not searched, and the same decision now governs two
        of the typed-name types.** `entity_aliases` has existed since
        `b7f4d1a92c36` and this method has never read it, because searching
        aliases would put a nickname, a maiden name and a former legal name into
        a browse result that nobody asked a question about — the disclosure
        `entities.resolve` makes deliberately, made incidentally here. A caller
        who wants alias matching asks the question that means it:
        `entities.resolve` matches aliases and says so in its evidence.

        `entity_names` holds exactly the categories that reason was written
        about, so indexing it wholesale would have reversed the decision while
        appearing to extend it. `NameTypeCode.ALIAS` and
        `NameTypeCode.HISTORICAL_NAME` are therefore **excluded here too**
        (`WP09-DECISION-1`), derived from the enum rather than spelled as
        literals, and the exclusion is pinned by test rather than described.

        **Where the boundary falls, so the next reader inherits the reason.**
        What is disclosed is an identity the entity *currently* holds in another
        register — an active `legal`, `operating`, `dba`, `brand`, `acronym`,
        `display` or `document_reference` name. What is withheld is an identity
        somebody no longer uses. That is the same line the alias decision draws;
        a currently-active trading name of an organization falls on the
        disclosable side of it, which is what lets a caller searching a
        company's trading name find the company whose `canonical_name` is
        something else entirely.

        **What a row carries back (`RI-AC-038`).** Each `EntitySummary` carries
        the entity's current affiliated organizations and current project roles,
        bounded at `EntitySummary.DISAMBIGUATOR_CEILING` each. They are fetched
        for the whole page in two further bounded statements rather than one per
        row: a browse page of fifty must not become fifty-one round trips, and
        that is the shape of defect this method is most likely to acquire.

        **Two costs, disclosed rather than hidden.** These are leading-wildcard
        `ILIKE` matches over columns no index supports, exactly as the two
        original name matches already were, so the widening makes an
        already-unindexed browse scan wider; supporting indexes need a migration.
        And effective dating (`effective_from`/`effective_to`) is *not* applied,
        because this method carries no clock — a row's `state` is the only
        in-force test available here, and a row that is `active` with a past
        `effective_to` still matches.
        """

    @abstractmethod
    def get(self, principal_id: str, entity_id: str) -> Entity | None:
        """One entity in this Principal's partition, or `None`.

        `principal_id` is part of the lookup key, not a filter applied after
        the fact: an entity belonging to another Principal is answered as an
        absent one, never as a filtered-out one.
        """

    @abstractmethod
    def create(self, principal_id: str, entity: Entity) -> Entity:
        """Insert one entity row, or return the identical existing one.

        `principal_id` is a parameter here for the reason it is on every other
        write: without it this method took its partition from a field on the
        object handed to it, compared against nothing — so the one method that
        brings a person into existence was the one method that could not refuse
        a foreign Principal, while the port's own preamble said none could.

        Idempotent against the entity's own identifier: a repeat carrying the
        same values returns the stored row, and a repeat carrying different
        values under an identifier already issued is refused rather than
        silently dropped or silently applied.
        """

    @abstractmethod
    def record_alias(self, principal_id: str, alias: EntityAlias) -> None:
        """Record one alias of an entity, idempotently against the *active* one.

        The natural key is `(principal_id, entity_id, alias_type,
        normalized_value)` and it is enforced over the active row only -- a
        partial unique since `2fe4e13fb449`, and a total unique over
        `(entity_id, alias_type, normalized_value)` before it.  Note what that
        key does *not* say: two different entities may hold the same alias,
        because two real people share a name, and a schema that refused it would
        force one of them into the other.

        What `state` changes is what a *repeat* means.  Recording a name form
        this entity actively carries under this alias type is still a no-op,
        whatever `alias_id` the caller minted, because that is what a duplicate
        is.  Recording a `RETIRED` or `SUPERSEDED` form of the same value is a
        **write**: a row outside `ACTIVE` sits outside the unique's predicate,
        so a former name and the name that replaced it are both held.  The total
        unique made that impossible -- recording the correction meant deleting
        the record of what the entity used to be called -- and deleting it is
        what section 10.11 forbids.

        Nothing here is refused.  Unlike `bind_identifier` the unique is already
        per entity, so a conflicting active row can only ever be this entity's
        own.
        """

    @abstractmethod
    def aliases(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityAlias]:
        """Aliases recorded for an entity in this Principal's partition.

        `limit` caps how many rows come back as a `LIMIT` on the query rather
        than a slice of the result, for the reason `observations` states: a
        caller that fetched every alias and kept twenty-five has already paid
        for the ones it discarded, and an entity accumulates an alias for every
        spelling any source ever used for it.

        `None` is genuinely unbounded and is the default, because every existing
        caller reads this collection whole and changing that silently would turn
        a complete answer into a partial one nobody was told about. A caller
        that passes a limit is expected to disclose in its own answer that it
        did -- `EntityContextService` fetches one row past its ceiling and
        reports `MORE_ALIASES_THAN_THIS_CARD_CARRIES` from the overflow.
        """

    # --- RI-ENT-WP-06b: the six Entity-bound record families -----------------
    #
    # Read accessors for `EntityName`/`EntityOrganizationProfile`/
    # `EntityAddress`/`EntityCommunicationMethod`/`EntityProjectParticipation`/
    # `PersonOrganizationAffiliation`, added so
    # `IdentityCorrectionService._analyse` can read the survivor's and every
    # merged-away entity's rows of each family on `aliases`'/
    # `external_identifiers`' own terms. `names`/`addresses`/
    # `communication_methods` share `aliases`' single-entity-column shape;
    # `organization_profile` is singular, on `EntityOrganizationProfile`'s own
    # one-row-per-entity shape; the last four read a family with two
    # independent entity-reference columns and therefore come in pairs, on
    # `assignments`/`assignments_scoped_by`'s own precedent for a family whose
    # rows name an entity in more than one place.

    @abstractmethod
    def names(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityName]:
        """Name forms recorded for an entity in this Principal's partition, on `aliases`' terms."""

    # --- RI-ENT-WP-09: the normalized-value reads over two of those families --
    #
    # The pair above reads a family *by entity*; this pair reads two of the
    # same families *by value*, which is the question resolution asks: not
    # "what is this entity called" but "who, if anyone, is called this". They
    # are `entities_by_alias`'s shape rather than `names`', because that is the
    # method whose question they share, and they return the matched row beside
    # the entity for the reason `entities_by_identifier` does -- a resolution
    # answer has to be able to say which record made a candidate a candidate.
    #
    # Nothing new is needed underneath them: `entity_names_by_normalized_value`
    # and `entity_communication_methods_by_normalized_value` have existed since
    # their families were declared, and before this work package nothing read
    # either one. These two methods are the first readers of indexes that were
    # already there.

    @abstractmethod
    def entities_by_typed_name(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityName]]:
        """Every entity carrying this normalized name form, with the name that matched.

        Scoped by `principal_id` applied first, as part of the lookup rather
        than as a filter over a wider result, so a name form belonging to
        another Principal is unreachable here rather than fetched and dropped.

        Matched by **equality on the already-normalized value** -- never a
        pattern, never a fuzzy or similarity match. `search` is the substring
        surface; resolution asks who *is* this, and for that a partial match is
        evidence of nothing.

        The collection is read whole rather than paged, on `entities_by_alias`'
        terms: resolution must see *every* claimant of a value to decide whether
        that value is conflicted, and a page is the one shape that could let a
        claimant fall off the end and leave a genuinely contested name reading
        as a clean match. The bound belongs on the answer
        (`RESOLUTION_CANDIDATE_LIMIT`, which discloses its truncation), not on
        the read that the answer's safety is decided from.
        """

    @abstractmethod
    def entities_by_communication_value(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityCommunicationMethod]]:
        """Every entity carrying this normalized communication value, with the row that matched.

        `entities_by_typed_name`'s contract exactly: `principal_id` applied
        first as part of the lookup, equality on the already-normalized value
        and never a pattern or a fuzzy match, and the collection read whole
        because resolution must see every claimant to decide whether the value
        is conflicted -- a page could let one fall off the end and turn a
        contested address into a clean match.

        More than one result is not an error, for `entities_by_identifier`'s
        reason: a shared address is a fact the caller must be able to see, and
        what to do about it is the resolution service's decision rather than
        this port's.
        """

    @abstractmethod
    def organization_profile(
        self, principal_id: str, entity_id: str
    ) -> EntityOrganizationProfile | None:
        """This entity's organization profile, or `None`.

        Singular, not a list: `entity_id` is this table's primary key as well
        as its foreign key to `entities`, so an entity carries at most one row
        here by construction -- see `EntityOrganizationProfile`'s docstring.
        """

    @abstractmethod
    def addresses(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityAddress]:
        """Addresses recorded for an entity in this Principal's partition, on `aliases`' terms."""

    @abstractmethod
    def communication_methods(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityCommunicationMethod]:
        """Communication methods recorded for an entity, on `aliases`' terms."""

    @abstractmethod
    def project_participations_as_project(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityProjectParticipation]:
        """Participations naming `entity_id` as `project_entity_id`.

        Separate from `project_participations_as_participant` on
        `assignments`/`assignments_scoped_by`'s precedent: the two columns are
        not interchangeable roles the way `EntityRelationship.from_entity_id`/
        `to_entity_id` are two ends of the same kind of thing, so one method
        answering "any" would have to invent a `direction` vocabulary this
        family's own domain class does not name.
        """

    @abstractmethod
    def project_participations_as_participant(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityProjectParticipation]:
        """Participations naming `entity_id` as `participant_entity_id`."""

    @abstractmethod
    def person_organization_affiliations_as_person(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[PersonOrganizationAffiliation]:
        """Affiliations naming `entity_id` as `person_entity_id`."""

    @abstractmethod
    def person_organization_affiliations_as_organization(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[PersonOrganizationAffiliation]:
        """Affiliations naming `entity_id` as `organization_entity_id`."""

    # --- RI-ENT-WP-08: the same six families' write path ----------------------
    #
    # Declared abstract here, deliberately, and this is the surface change
    # RI-ENT-WP-07 named WP-08 as "the one to make deliberately" rather than
    # make itself: every implementer of this port now has to answer for the
    # write path, which is the point. A concrete method left off the ABC is
    # one a double can silently not have, and a caller written against the
    # port would then work in production and vanish in a test.
    #
    # Three verbs per temporal family, because the columns those tables carry
    # admit exactly three transitions: `record_*` inserts, `supersede_*`
    # replaces one row with the successor it is handed, `retire_*` marks
    # RETIRED and stamps `retired_at`. There is deliberately no "update in
    # place" verb for a temporal family -- a correction is a new row plus a
    # supersession, so what the record said before survives the correction.
    # `entity_organization_profiles` is the exception and says so at its own
    # method.
    #
    # **`supersede_*` takes the successor record, not the successor's
    # identifier, and writes it itself.** A correction is three statements
    # whose order the schema fixes rather than leaves open, which is why it
    # is one call on this port instead of a `record_*` a caller sequences
    # before a `supersede_*`:
    #
    #   1. Mark the predecessor SUPERSEDED under `expected_version`, leaving
    #      its `superseded_by_*` null. Every one of these families arbitrates
    #      its active uniqueness with a *partial* unique index --
    #      `WHERE state = 'active'` -- so this step is what takes the
    #      predecessor out of the index the successor is about to land in.
    #      It is legal because each family's constraint reads
    #      `CHECK (superseded_by_X IS NULL OR state = 'superseded')`, which
    #      makes naming a successor imply SUPERSEDED and *not* the converse:
    #      a superseded row that names nobody yet satisfies it.
    #   2. Insert the successor, active. It cannot collide with the row it
    #      replaces, because step 1 removed that row from the index's
    #      `WHERE`.
    #   3. Point the predecessor's `superseded_by_*` at the successor. Each
    #      family's self-referencing composite foreign key is not deferrable,
    #      so this is satisfiable only once the successor row exists.
    #
    # A caller that wrote the successor first would collide with the very row
    # it is replacing, and for `entity_person_organization_affiliations` --
    # whose `an_open_ended_affiliation_is_unique_per_person` keys on the
    # person alone, not on the corrected field -- it would do so on every
    # correction of a current affiliation, whatever was being corrected.
    # That ordering is a fact about the DDL and about nothing else, so it is
    # the implementer's to know and not a sequence each caller has to
    # rediscover.
    #
    # One supersession is one version bump. Step 3 deliberately does not bump
    # again, so naming the successor is invisible to a caller's version
    # arithmetic and `expected_version + 1` still describes the predecessor
    # afterwards. A collision against some *other* active row -- a second
    # name of the same type and value, a second preferred address -- is not
    # this port's to translate: it surfaces exactly as it does from the
    # corresponding `record_*`, unchanged.
    #
    # Every `supersede_*`/`retire_*` takes `expected_version` and raises
    # rather than writing when the row has moved: `UnknownScopeError` when
    # this Principal cannot reach the row at all (the same answer an absent
    # row gets, so the refusal discloses nothing about another partition),
    # and `StaleDirectedVersionError` when the row is reachable at a
    # different version.

    @abstractmethod
    def record_entity_name(self, principal_id: str, entity_name: EntityName) -> None:
        """Record one typed name form.

        `normalized_value` is taken as given and checked, never derived from
        `display_value`: which two strings match is a claim the caller makes,
        not one this port invents on their behalf.
        """

    @abstractmethod
    def supersede_entity_name(
        self,
        principal_id: str,
        *,
        entity_name_id: str,
        successor: EntityName,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one name with `successor`, non-destructively.

        `successor` is written under everything `record_entity_name` applies,
        `normalized_value` included; what this adds is the pair of statements
        that retire the row it replaces, in the order fixed above. The
        released index is `an_active_entity_name_is_unique_per_entity_and_type`,
        and with it `an_active_entity_name_has_one_preferred_per_type`, both
        partial on `state = 'active'`.
        """

    @abstractmethod
    def retire_entity_name(
        self, principal_id: str, *, entity_name_id: str, expected_version: int, at: datetime
    ) -> None:
        """Retire one name, releasing any preferred slot it held."""

    @abstractmethod
    def record_organization_profile(
        self, principal_id: str, profile: EntityOrganizationProfile
    ) -> None:
        """Record the one profile row an organization entity holds.

        The implementer is responsible for refusing a profile on an entity
        that is not an organization -- the cross-table invariant
        `EntityOrganizationProfile`'s docstring names the writer as owning,
        because no CHECK expresses it without a trigger the schema does not
        carry.
        """

    @abstractmethod
    def revise_organization_profile(
        self,
        principal_id: str,
        *,
        entity_id: str,
        organization_kind_code: OrganizationKindCode,
        legal_identity_status_code: LegalIdentityStatusCode,
        jurisdiction_code: str | None,
        registration_identifier: str | None,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace the profile's classification in place, under its version.

        The one family corrected in place rather than by supersession,
        because it is the one family with nowhere to retire to: no `state`,
        no `superseded_by_*`, one row per entity by construction. Every
        mutable column is a required parameter, including the two nullable
        ones, so a revision cannot silently carry forward a jurisdiction or a
        registration identifier the caller believes it cleared.
        """

    @abstractmethod
    def record_entity_address(self, principal_id: str, address: EntityAddress) -> None:
        """Record one typed address."""

    @abstractmethod
    def supersede_entity_address(
        self,
        principal_id: str,
        *,
        entity_address_id: str,
        successor: EntityAddress,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one address with `successor`, non-destructively.

        `successor` is written under everything `record_entity_address`
        applies; what this adds is the pair of statements that retire the row
        it replaces, in the order fixed above. The released index is
        `an_active_entity_address_is_unique_per_entity_and_type`, and with it
        `an_active_entity_address_has_one_preferred_per_type`, both partial on
        `state = 'active'`.
        """

    @abstractmethod
    def retire_entity_address(
        self, principal_id: str, *, entity_address_id: str, expected_version: int, at: datetime
    ) -> None:
        """Retire one address, releasing any preferred slot it held."""

    @abstractmethod
    def record_communication_method(
        self, principal_id: str, method: EntityCommunicationMethod
    ) -> None:
        """Record one contact channel, at the verification status given."""

    @abstractmethod
    def supersede_communication_method(
        self,
        principal_id: str,
        *,
        communication_method_id: str,
        successor: EntityCommunicationMethod,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one communication method with `successor`.

        `successor` is written under everything `record_communication_method`
        applies, its `verification_status_code` included and unpromoted; what
        this adds is the pair of statements that retire the row it replaces,
        in the order fixed above. The released index is
        `an_active_communication_method_is_unique_per_entity_and_type`, and
        with it `an_active_communication_method_has_one_preferred_per_type`,
        both partial on `state = 'active'`.
        """

    @abstractmethod
    def retire_communication_method(
        self,
        principal_id: str,
        *,
        communication_method_id: str,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Retire one communication method."""

    @abstractmethod
    def record_project_participation(
        self, principal_id: str, participation: EntityProjectParticipation
    ) -> None:
        """Record one project participation.

        `role_code`/`discipline_code` are taxonomy claims and are written as
        given; nothing derives one from `role_text`/`discipline_text`.
        """

    @abstractmethod
    def supersede_project_participation(
        self,
        principal_id: str,
        *,
        participation_id: str,
        successor: EntityProjectParticipation,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one participation with `successor`.

        `successor` is written under everything `record_project_participation`
        applies, both endpoints checked; what this adds is the pair of
        statements that retire the row it replaces, in the order fixed above.
        The released index is
        `an_active_project_participation_is_unique_per_project_and_role`,
        partial on `state = 'active'`.
        """

    @abstractmethod
    def retire_project_participation(
        self, principal_id: str, *, participation_id: str, expected_version: int, at: datetime
    ) -> None:
        """Retire one participation."""

    @abstractmethod
    def record_person_organization_affiliation(
        self, principal_id: str, affiliation: PersonOrganizationAffiliation
    ) -> None:
        """Record one person-organization affiliation.

        A null `organization_entity_id` stays null: RI-ENT-WP-05 made the
        column nullable so an independent consultant needs no placeholder
        organization, and no implementer of this port may create one to
        satisfy the foreign key.
        """

    @abstractmethod
    def supersede_person_organization_affiliation(
        self,
        principal_id: str,
        *,
        affiliation_id: str,
        successor: PersonOrganizationAffiliation,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one affiliation with `successor`.

        `successor` is written under everything
        `record_person_organization_affiliation` applies, a null
        `organization_entity_id` included and left null; what this adds is
        the pair of statements that retire the row it replaces, in the order
        fixed above. The released index is
        `an_open_ended_affiliation_is_unique_per_person`, partial on
        `state = 'active' AND effective_to IS NULL` -- and keyed on the person
        rather than on any corrected field, which is why this family is the
        one where writing the successor first fails for *every* correction of
        a current affiliation rather than only for a colliding one.
        """

    @abstractmethod
    def retire_person_organization_affiliation(
        self,
        principal_id: str,
        *,
        affiliation_id: str,
        expected_version: int,
        at: datetime,
        effective_to: datetime | None = None,
    ) -> None:
        """Retire one affiliation, closing its window only when told to.

        `effective_to` is written only when supplied. Retirement already
        releases the open-ended slot through `state`; *when* an affiliation
        ended is a separate fact the caller states or leaves unstated, never
        one this port invents.
        """

    # --- RI-ENT-WP-08: RI-ENT-WP-07's assertion surface, declared -------------
    #
    # This is the surface change RI-ENT-WP-07's own comment (see
    # `SqlEntityRepository`'s "entity_assertions / entity_assertion_evidence"
    # block) named WP-08 as the one to make deliberately rather than make
    # itself. That repository has carried these six methods concretely since
    # WP-07 while this port did not declare them, which is precisely the
    # asymmetry the write-path block above refuses: a concrete method left
    # off the ABC is one a double can silently not have, and a caller
    # written against the port would then work in production and vanish in a
    # test. Declaring them abstract makes every implementer answer for the
    # assertion plane -- including the one whose honest answer is "nothing"
    # (`tests/evaluation/resolution_harness.py::_CorpusRepository`).
    #
    # What this does NOT change, stated so the boundary is not read wider
    # than it is: the scope stays WP-07's -- typed read/write helpers over
    # `entity_assertions`/`entity_assertion_evidence` and nothing else.
    # Declaring them here is not service, command-layer, `Capability`, MCP,
    # HTTP, or CLI exposure; that remains WP-10/WP-11's, and no method here
    # becomes reachable from a transport by virtue of being declared.
    #
    # Two verbs and no more, unlike the three the six families above take.
    # `record_*` inserts; `supersede_assertion` is the family's only
    # transition. There is deliberately no `retire_assertion`:
    # `EntityAssertionState.RETIRED` exists in the domain, but WP-07 wrote no
    # retirement path and this package declares no verb no implementer has.
    # Neither evidence rows nor assertion rows are ever updated in place or
    # deleted through this port.

    @abstractmethod
    def record_assertion(self, principal_id: str, assertion: EntityAssertion) -> None:
        """Record one fact-level claim about a record of the six families above.

        Refuses, with `ValueError`, an assertion whose own `principal_id` is
        not the acting one -- an assertion belongs to the Principal writing
        it, and this port will not file one on another's behalf.

        `assertion_status`, `asserted_by`, `predicate_code` and `rationale`
        are written exactly as given. Which epistemic category a claim falls
        in is the caller's claim (`AssertionStatus` is a set of named
        categories, never a score), and nothing here derives one from the
        cited evidence, the target record, or the absence of either.

        The scope boundary, honestly: five of the six `target_*` columns are
        same-Principal by construction, each carrying a composite
        `(id, principal_id)` foreign key, so only
        `target_organization_profile_entity_id` -- a plain single-column
        reference -- is left for an implementer to check for reachability
        itself, on `record_fact_evidence_link`'s own stated precedent for
        its `capture_span_id`/`knowledge_id` columns.
        """

    @abstractmethod
    def assertion(self, principal_id: str, assertion_id: str) -> EntityAssertion | None:
        """The assertion with this identifier in this Principal's partition, or `None`.

        `None` is the same answer an assertion held by another Principal
        gets, so a caller cannot use this read to learn that some other
        partition holds the identifier it named.
        """

    @abstractmethod
    def assertions_targeting(
        self,
        principal_id: str,
        *,
        target_entity_name_id: str | None = None,
        target_entity_address_id: str | None = None,
        target_communication_method_id: str | None = None,
        target_participation_id: str | None = None,
        target_affiliation_id: str | None = None,
        target_organization_profile_entity_id: str | None = None,
        limit: int | None = None,
    ) -> list[EntityAssertion]:
        """Every assertion naming one subject, in `assertion_id` order.

        Exactly one `target_*` keyword is expected non-`None`. Naming none of
        them, or more than one, raises `ValueError` rather than guessing
        which subject was meant or silently answering about a different one:
        that is the read-side restatement of the "exactly one target" CHECK
        the table already enforces on the write side.

        Superseded and retired assertions come back alongside active ones.
        `state` is on each row for the caller to read, and a read that
        quietly dropped them would make an assertion's own history
        unobservable through this port -- which is the opposite of what a
        non-destructive family is for.

        `limit` caps the rows the implementer fetches rather than slicing a
        complete answer, on `aliases`' terms; `None` is genuinely unbounded
        and is the default.
        """

    @abstractmethod
    def supersede_assertion(
        self,
        principal_id: str,
        *,
        assertion_id: str,
        superseded_by_assertion_id: str,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Mark one assertion superseded, non-destructively, under its version.

        Writes `state`, `assertion_status`, `version` and `updated_at`, and
        nothing else: every `target_*` column, `predicate_code`,
        `rationale`, `asserted_by`, `observed_at` and `verified_at` survive
        the supersession untouched, and no `EntityAssertionEvidence` row
        citing this assertion is read, written, or deleted -- each stays
        exactly as it was, still resolvable by `assertion_id`.

        `superseded_by_assertion_id` names the successor but is *not stored
        by this call*: `entity_assertions` carries no backward pointer, only
        the forward `supersedes_assertion_id` that the successor row itself
        holds. It is taken here so the refusal below can be stated, and so
        the caller cannot describe a supersession it did not perform.

        Refuses, with `ValueError`, a supersession naming the assertion
        itself. The caller is expected to have already written the
        superseding assertion; this port does not write it and does not
        require that it exist.

        **One refusal, not two, and deliberately unlike the six families
        above.** A write that matches no row raises `UnknownScopeError`
        whether the row is unreachable in this Principal's partition or is
        right here at a version other than `expected_version` -- the two are
        not distinguished, and a caller cannot tell them apart. The block
        comment above promises the `UnknownScopeError`/
        `StaleDirectedVersionError` split for the six record families'
        `supersede_*`/`retire_*`; it does not hold here, and this paragraph
        is the correction rather than an omission a reader has to discover.
        Splitting them would be the better contract and is an unclaimed
        RI-ENT-WP-07 follow-up, so the contract is stated as it is rather
        than as it should be -- an implementer that refused more precisely
        than this would teach callers a distinction the others cannot make.
        """

    @abstractmethod
    def record_assertion_evidence(
        self, principal_id: str, evidence: EntityAssertionEvidence
    ) -> None:
        """Bind one assertion to the single record that backs or contradicts it.

        Refuses, with `ValueError`, evidence whose own `principal_id` is not
        the acting one.

        `role` is written as given -- `COUNTEREVIDENCE` is recorded as
        readily as `DIRECT`, and recording it changes no assertion's
        `assertion_status`. An assertion's status is a claim its own writer
        makes; nothing here recomputes it from the evidence that accumulates
        against it.
        """

    @abstractmethod
    def assertion_evidence(
        self, principal_id: str, assertion_id: str, *, limit: int | None = None
    ) -> list[EntityAssertionEvidence]:
        """Evidence recorded against one assertion, in `evidence_id` order.

        Principal-scoped like every read on this port, and empty rather than
        raising for an assertion this Principal cannot reach: an assertion
        with no evidence and an assertion in another partition are the same
        answer here, deliberately. `limit` behaves as it does on
        `assertions_targeting`.
        """

    @abstractmethod
    def entities_by_identifier(
        self,
        principal_id: str,
        namespace: ExternalIdentifierNamespace,
        normalized_value: str,
    ) -> list[tuple[Entity, ExternalIdentifier]]:
        """Every entity holding this external identity, with the record that says so.

        Returns the identifier row alongside the entity rather than the entity
        alone, because resolution has to report *why* a candidate is a candidate
        and whether the evidence was verified and effective (`RI-AC-011`).

        More than one result is not an error here -- it is the
        `CONFLICTED_IDENTIFIER` case the caller must be able to see. Deciding
        what to do about it is the resolution service's job, not this port's.
        """

    @abstractmethod
    def entities_by_alias(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityAlias]]:
        """Every entity carrying this normalized alias, with the alias that matched."""

    @abstractmethod
    def entities_by_canonical_name(self, principal_id: str, normalized_value: str) -> list[Entity]:
        """Every entity whose canonical name is exactly this normalized value.

        An equality match, not a substring one: `search` is the substring
        surface, and resolution asks a different question -- who *is* this --
        for which a partial match is evidence of nothing.
        """

    # --- WP-RI-06: observation, proposal, and merge lineage -----------------
    #
    # These are the governed half of the plane. They are on this port rather
    # than a second one because they read and write the same partition through
    # the same transaction, and a second port over the same rows would be a
    # second place the partition has to be remembered.

    @abstractmethod
    def record_observation(self, principal_id: str, observation: EntityObservation) -> None:
        """Record one source-bound observation. Idempotent on its identifier.

        Recording an observation never creates or modifies an entity.  Section
        12.2 is explicit that a source row "does not become the canonical person
        by itself", and this method is where that is true rather than intended.

        **`normalized_value` is matched against and is never disclosed;
        `mention_display_name` is disclosed and is never matched against.**
        That separation is the whole reason the second column exists, and it
        replaced a sentence here that asked callers to keep raw text out of the
        first. The sentence could not be enforced: `normalize_name` casefolds
        and replaces punctuation and removes no content, so
        `normalize_name("A. Chen <a.chen@northwind.test>")` is
        `"a chen a chen northwind test"` — local part and domain intact, and
        `is_normalized_name`-true — which means no check over the stored string
        distinguishes it from a long legitimate name.

        So put whatever matching needs in `normalized_value`, and put in
        `mention_display_name` only what an operator should see on the review
        queue. Leaving it `None` is a safe default and the right one when the
        source span is not a name a person would recognise: the mention is still
        queued with its source pointers, carrying no text.
        """

    @abstractmethod
    def observations(
        self,
        principal_id: str,
        entity_id: str | None = None,
        *,
        unresolved_only: bool = False,
        limit: int | None = None,
        after_observation_id: str | None = None,
    ) -> list[EntityObservation]:
        """Observations in this Principal's partition.

        `entity_id` selects those linked to one entity. `unresolved_only`
        selects those linked to none, which is the unresolved-mention queue and
        the reason `entity_id` is nullable at all.

        `limit` caps how many rows come back, as a `LIMIT` on the query rather
        than a slice of the result -- this is the one table on the plane that
        grows with every source record that ever mentioned anyone, so an
        implementation that fetched everything and truncated would have already
        paid the cost the cap exists to avoid.

        `None` is genuinely unbounded, and is right only where a short answer
        would be a misleading one: the unresolved-mention queue, where a caller
        shown a truncated list with nothing saying so would believe they had
        reached the end. Everywhere else a caller passes a limit -- and is
        expected to disclose in its own answer that it did.
        """

    @abstractmethod
    def observation(self, principal_id: str, observation_id: str) -> EntityObservation | None:
        """One observation in this Principal's partition, or `None`.

        `None` for a foreign observation as well as an absent one, which is the
        rule the whole port keeps: a record belonging to somebody else has to be
        indistinguishable from a record that does not exist, or the absence
        itself discloses that it does.

        A read of its own rather than a scan of `observations`, because every
        caller that decides something about one mention needs its current
        `resolution_version`, and reading a page to find one row would make the
        cost of a decision grow with the size of the queue.
        """

    @abstractmethod
    def link_observation(self, principal_id: str, observation_id: str, entity_id: str) -> None:
        """Link one observation to an entity.

        Separate from recording it, because the two happen at different times
        for different reasons: a source produces the observation, and a
        resolution or a review decides what it refers to.
        """

    # --- WP-RI-A-04: the three ledgers WP-RI-A-01 created and left unwritten ---
    #
    # `entity_mutation_events`, `entity_resolution_decisions` and
    # `entity_fact_evidence_links` arrived with the revision that created them
    # and with no writer at all. These are the writes. They are on this port
    # for the reason the governance half is: the same partition, through the
    # same transaction, and a ledger row that could be written outside the
    # transaction that made the change it records would be a ledger that
    # disagrees with the plane.

    @abstractmethod
    def record_mutation_event(
        self,
        principal_id: str,
        event: EntityMutationEvent,
        *,
        shape: EntityEventShape | None = None,
    ) -> None:
        """Append one row to the mutation ledger, which is also the idempotency store.

        WP-RE-04 seam S-C: after the INSERT -- never on the same-digest replay
        return, which writes nothing (G1-EM-016) -- a Record Event is staged
        from the row and `shape`, the caller's typed statement of the event's
        kind and changed fields (and a supersession's predecessor, and its
        cause). An `OBSERVATION` row's `record_version` is the feed version of
        the observation's post-write `resolution_version` (T-002).

        `(principal_id, capability, idempotency_key)` is unique at the server,
        so two concurrent writers holding one key produce one row and the loser
        raises. Implementations raise `EntityMutationConflictError` when the key is
        held with a *different* `request_digest` -- the caller replayed nothing
        and asked for something else -- and let the constraint violation
        surface otherwise.

        Append-only by trigger. There is no update and no delete, and this port
        offers neither.
        """

    @property
    def record_events(self) -> RecordEventStager:
        """The Record Event buffer this repository's seams stage into (WP-RE-04).

        Reached directly by one caller: `resolve_mention`, whose `create_new`
        mints an Entity with no ledger row and so no seam (G1-EM-002). A
        refusing default, on the `UnitOfWork.record_events` precedent: a double
        that stages nothing need not carry a buffer, and one that is asked to
        stage without one raises inside the transaction.
        """
        raise NotImplementedError

    @abstractmethod
    def mutation_event(
        self, principal_id: str, *, capability: str, idempotency_key: str
    ) -> EntityMutationEvent | None:
        """The ledger row this key already wrote under this capability, or `None`.

        The replay pre-read. It is an optimisation and never the decision:
        `record_mutation_event` still relies on the unique constraint, so two
        writers that both read `None` still produce one row.
        """

    @abstractmethod
    def record_resolution_decision(
        self, principal_id: str, decision: EntityResolutionDecision
    ) -> None:
        """Append one disposition of one observation.

        Append-only by trigger, and `UNIQUE (observation_id, sequence)` orders
        the decisions about one observation. A sequence already taken raises
        rather than overwriting: two reviewers deciding one mention is the case
        this table exists to make visible, not the case it absorbs.
        """

    @abstractmethod
    def resolution_decisions(
        self,
        principal_id: str,
        observation_id: str | None = None,
        *,
        limit: int | None = None,
    ) -> list[EntityResolutionDecision]:
        """Decisions in this Principal's partition, optionally about one observation."""

    @abstractmethod
    def decide_observation(
        self,
        principal_id: str,
        observation_id: str,
        *,
        expected_resolution_version: int,
        entity_id: str | None = None,
        state: ObservationState | None = None,
        state_reason: str | None = None,
    ) -> bool:
        """Advance one observation's resolution version, or write nothing.

        **One guarded `UPDATE` whose rowcount decides everything.** The
        `WHERE` names the Principal, the observation and
        `resolution_version = expected_resolution_version`; a stale expectation
        matches no row, returns `False`, and leaves every column as it was. The
        caller checks the answer before writing anything else, so a decision
        that lost the race writes no ledger row, no evidence link and no
        decision either.

        `entity_id` binds the observation to an entity, which is what
        `link_existing` and `create_new` do. `state` and `state_reason` move it
        out of `CURRENT`, which is what `quarantine` does. Passing neither is a
        decision that changed nothing about the observation except that it has
        now been decided -- `defer` and `reject` -- and the version still
        advances, because deciding is what the version counts.
        """

    @abstractmethod
    def record_fact_evidence_link(self, principal_id: str, link: EntityFactEvidenceLink) -> None:
        """Bind one canonical fact to the single record that evidences it.

        **Not trigger-protected, and that is a property of the table rather
        than an oversight.** `entity_fact_evidence_links` carries six CHECKs and
        six cascading foreign keys and no trigger: its rows are editable and are
        deleted with the fact they cite, because a link to a fact that no longer
        exists is not evidence of anything. The decision that *cited* the link
        is on `entity_resolution_decisions`, which is append-only, so what was
        decided survives even where what it pointed at does not.
        """

    @abstractmethod
    def fact_evidence_links(
        self,
        principal_id: str,
        *,
        entity_observation_id: str | None = None,
        role: EvidenceRole | None = None,
        limit: int | None = None,
    ) -> list[EntityFactEvidenceLink]:
        """Evidence links in this Principal's partition.

        `role=EvidenceRole.COUNTEREVIDENCE` with an observation is how the
        resolution path reads persisted negative identity evidence: the pairings
        a user has already refused, so the same one is not proposed again.
        """

    @abstractmethod
    def record_proposal(self, principal_id: str, proposal: EntityProposal) -> None:
        """Record one proposed mutation. Idempotent on its identifier.

        Recording a proposal applies nothing.  A proposal is a request, and the
        decision that grants it is `decide_proposal`.
        """

    @abstractmethod
    def proposal(self, principal_id: str, proposal_id: str) -> EntityProposal | None:
        """One proposal in this Principal's partition, or `None`."""

    @abstractmethod
    def proposal_target_version(
        self,
        principal_id: str,
        family: MutationRecordFamily,
        record_id: str,
    ) -> int | None:
        """The current version of the existing record a reprocess targets."""

    @abstractmethod
    def proposals(
        self, principal_id: str, state: EntityProposalState | None = None
    ) -> list[EntityProposal]:
        """Proposals in this Principal's partition, optionally by state."""

    def serialize_entity_proposal_review_scope(
        self,
        principal_id: str,
        review_case_id: str,
        *,
        correction_patch: Mapping[str, str | bool] | None = None,
    ) -> EntityProposal | None:
        """Lock every Entity participant a proposal review could mutate.

        The implementation performs its own optimistic read, acquires the
        participant locks in stable order, then re-reads and validates the
        proposal and any indirect child target before returning it.  A corrected
        acceptance contributes its corrected payload references to the same
        lock union, so promotion cannot acquire a new participant after the
        proposal row or review ledger has been touched.

        Non-abstract because external in-memory repositories execute serially;
        SQL implementations must override it before composing Entity review.
        """
        proposal = next(
            (row for row in self.proposals(principal_id) if row.review_case_id == review_case_id),
            None,
        )
        return proposal

    def entity_proposal_review_snapshot(
        self, principal_id: str, review_case_id: str
    ) -> tuple[int, str | None, bool] | None:
        """Return a text-free, Principal-scoped case ledger snapshot.

        The members are review version, latest disposition and whether the case
        was ever escalated. Identity-correction planning binds this bounded
        derived state so any ledger-only decision makes a preview stale without
        exposing decision narrative.
        """
        return (
            (0, None, False)
            if any(
                proposal.review_case_id == review_case_id
                for proposal in self.proposals(principal_id)
            )
            else None
        )

    def proposal_by_dedupe(
        self,
        principal_id: str,
        dedupe_sha256: str,
        states: Iterable[EntityProposalState],
    ) -> EntityProposal | None:
        """The proposal this Principal already has under `dedupe_sha256` in `states`.

        The read the open-equivalent unique index is already over. `propose` did
        this as one `proposals(principal_id, state)` call per open-equivalent
        state and compared the digests in Python, which is correct -- the partial
        unique is the authority either way -- and is a scan of every open
        proposal on every create.

        `states` is a parameter rather than `OPEN_EQUIVALENT_PROPOSAL_STATES`
        read here, because a port that named the set would make widening the
        set a change to the port. The caller that owns the rule passes it.

        Non-abstract with a `NotImplementedError` default, on the terms the
        identity-correction methods below are: this port has implementations
        outside this package's own repository.
        """
        raise NotImplementedError

    def record_proposal_evidence_link(
        self, principal_id: str, link: EntityProposalEvidenceLink
    ) -> None:
        """Bind one proposal to a single record it rests on.

        The writer `knowledge.entity_proposal_evidence_links` was created
        without. `EntityProposal.observation_ids` can say "these observations
        were cited"; it cannot cite the capture span a user's own note came
        from, cannot cite a knowledge record, and cannot say that one of the
        records it lists argues *against* the proposal.

        **Same-Principal is proved before the write on the half the schema
        cannot prove.** The proposal and the observation carry composite
        `(id, principal_id)` foreign keys; `capture_spans` carries no principal
        partition, so a span is walked to the capture that owns it, exactly as
        `entity_fact_evidence_links`' writer does. A span behind another
        Principal's capture answers what an absent span answers.
        """
        raise NotImplementedError

    def proposal_evidence_links(
        self, principal_id: str, proposal_id: str
    ) -> list[EntityProposalEvidenceLink]:
        """Everything one proposal rests on, in the order it was cited."""
        raise NotImplementedError

    def merge_proposal_evidence_links(
        self,
        principal_id: str,
        proposal_id: str,
        evidence: Iterable[EntityProposalEvidenceLink],
    ) -> list[EntityProposalEvidenceLink]:
        """Atomically append exact new evidence and return the stored set."""
        raise NotImplementedError

    def proposal_evidence_for(
        self, principal_id: str, proposal_id: str
    ) -> tuple[EntityProposalEvidenceLink, ...]:
        """The immutable exact evidence set used by canonical promotion.

        Kept as a promotion-facing read separate from the legacy list-shaped
        method so callers cannot accidentally fall back to
        ``EntityProposal.observation_ids``. Existing repositories get the exact
        behavior through their ordered link read; persistence owners may
        implement it directly when adding stronger atomicity guarantees.
        """
        return tuple(self.proposal_evidence_links(principal_id, proposal_id))

    def record_proposal_promotion(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        record_family: MutationRecordFamily,
        record_id: str,
        record_version: int,
    ) -> None:
        """Name the canonical record an accepted proposal became.

        Separate from `decide_proposal` because the two happen at different
        moments and one of them can fail: the decision is claimed first, under
        the guarded `UPDATE` that makes deciding a one-time act, and the record
        it produced can only be named once the canonical service has returned a
        receipt. A single call that carried both would have to be issued *after*
        the write, which would leave the window in which a second reviewer could
        decide the same proposal and promote it again.

        Refuses a proposal that is not accepted and refuses one already carrying
        a record, so this cannot become a way to re-point an acceptance at a
        different canonical row.
        """
        raise NotImplementedError

    def supersede_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        successor_proposal_id: str,
        at: datetime,
    ) -> bool:
        """Retire one undecided proposal in favour of the successor that replaced it.

        Section 13's `reprocess`: "creates successor proposal against current
        evidence/method; predecessor remains historical/superseded". This writes
        the predecessor half. `WP-RI-B-05` provides it and deliberately does not
        provide `reprocess` -- the disposition, the successor's production and
        the review case are the Review plane's, and a repository method that
        also minted the successor would be that plane living here.

        Returns whether a row moved. `False` means the proposal was already
        decided or superseded, which is what makes a stale reprocess create
        nothing rather than overwrite a decision.
        """
        raise NotImplementedError

    @abstractmethod
    def decide_proposal(self, principal_id: str, proposal: EntityProposal) -> None:
        """Replace one proposal with its decided form.

        Takes the whole record rather than the fields, so the decided proposal
        has been through `EntityProposal.__post_init__` -- which is what refuses
        a decision with no actor, or an actor on an undecided proposal.
        """

    @abstractmethod
    def record_merge(self, principal_id: str, record: EntityMergeRecord) -> None:
        """Record the lineage of one accepted merge."""

    @abstractmethod
    def merges(self, principal_id: str, entity_id: str | None = None) -> list[EntityMergeRecord]:
        """Merge lineage in this Principal's partition, optionally touching one entity."""

    @abstractmethod
    def redirect_entity(
        self,
        principal_id: str,
        merged_entity_id: str,
        retained_entity_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        """Point one entity at the entity it was merged into.

        Sets `status` to `merged_redirect` and `superseded_by_entity_id` to the
        survivor. Governed correction supplies ``expected_version`` and is
        refused unless the row is still current at that version. The merged
        entity is not deleted: section 15.3 asks a merge to
        preserve prior identifiers as lineage, and a row that still resolves as a
        `HISTORICAL_MATCH` is how that is done.
        """

    @abstractmethod
    def bind_identifier(
        self, principal_id: str, entity_id: str, identifier: ExternalIdentifier
    ) -> None:
        """Bind one external identifier to an entity, idempotently against the *active* one.

        The identifier's `entity_id` must match `entity_id` and its
        `principal_id` must match the acting Principal.

        **The uniqueness this write is idempotent against is not the one this
        docstring stated until `2fe4e13fb449`.**  It said the natural key was
        `(entity_id, namespace, normalized_value)` and that a repeat of it was a
        no-op.  The key is now `(principal_id, namespace, normalized_value)`
        enforced over rows whose `state` is `ACTIVE` only, and the move changed
        the answer in three places, in both directions.

        *Still a no-op.*  Re-binding an address this entity already holds as its
        current identity, whatever `identifier_id` the caller minted for it,
        because that triple is what "the same external identity" means.

        *No longer a no-op -- it **writes**.*  Recording a `RETIRED` or
        `SUPERSEDED` binding of a value this entity already carried, and then
        recording its replacement.  A row outside `ACTIVE` falls outside the
        unique's predicate, so an address that was retired and later reissued is
        held as the several rows it actually was.  The total unique forced the
        plane to *delete* the retired row in order to record the new one, and
        the deleted row is the one that resolves a message sent before the
        address changed.  A caller that binds twice and expects one row must now
        say `ACTIVE` both times to get it.

        *Refused rather than absorbed.*  An address that is currently a
        **different** entity's raises `ConflictedIdentifierError`.  The unique spans the
        Principal rather than the entity, so the row that conflicts need not be
        the caller's -- and answering that with silence would report a binding
        the store does not hold.  Deciding that two entities are the same person
        is a merge, and a merge is a proposal, not a side effect of a bind.

        Concurrency is the implementation's problem, not the caller's: if the
        conflicting holder is retired by another session between the write and
        the read-back that identifies it, the bind is retried and succeeds, and
        a store that cannot settle the question raises `UnsettledBindingError`
        rather than letting a driver exception out through this boundary.

        **The two refusals are different classes, and until `WP-RI-A-02` they
        were one.**  Both were a bare `ValueError` separated only by message, so
        a handler that classified `ValueError` reported a retryable race as a
        permanent conflict -- telling a caller to stop when the address may
        already be free.  Both classes still subclass `ValueError`, so an
        existing `except ValueError` catches them unchanged; a caller that needs
        to tell them apart now can, without comparing strings.
        """

    @abstractmethod
    def external_identifiers(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[ExternalIdentifier]:
        """External identifiers bound to an entity in this Principal's partition.

        `limit` is a query-time `LIMIT` on the same terms as `aliases`, and
        defaults to `None` for the same reason: resolution reads this collection
        whole to decide whether an identifier is conflicted, and a bound applied
        without its knowledge would let a conflict fall off the end of a page
        and read as a clean match.
        """

    @abstractmethod
    def record_assignment(self, principal_id: str, assignment: Assignment) -> None:
        """Record one assignment.

        The assignment's `entity_id`, `scope_entity_id` and `principal_id` are
        verified against the acting Principal before the row is written --
        including the scope, because the schema's foreign key spans every
        Principal and would otherwise admit a cross-partition join.

        Idempotent against the assignment's own identifier, on the same terms
        as `create`.  It is *not* yet idempotent against a natural key: a retry
        that mints a fresh `assignment_id` writes a second row.  Closing that
        needs an idempotency key on a write path, and no work package has one
        yet.
        """

    @abstractmethod
    def assignments(
        self,
        principal_id: str,
        entity_id: str,
        active_only: bool = True,
        *,
        limit: int | None = None,
    ) -> list[Assignment]:
        """Assignments involving an entity, scoped by `principal_id`.

        When `active_only` is true, returns only assignments with status
        `'active'`.

        `limit` is a query-time `LIMIT` on the same terms as `aliases`. It
        matters more here than the name suggests: `active_only=False` is the
        *historical* read, and `WP-RI-12`'s own fixture minimum asks for fifty
        deliberate historical assignment changes on a single programme, so the
        one collection guaranteed to grow without bound in a synthetic corpus is
        this one read with the filter off.
        """

    @abstractmethod
    def record_relationship(self, principal_id: str, rel: EntityRelationship) -> None:
        """Record one entity relationship.

        The relationship's `from_entity_id`, `to_entity_id`, `scope_entity_id`
        and `principal_id` are verified against the acting Principal before the
        row is written, for the reason `record_assignment` states.

        Idempotent against the relationship's own identifier, and not yet
        against a natural key, on the same terms as `record_assignment`.
        """

    @abstractmethod
    def relationships(
        self,
        principal_id: str,
        entity_id: str,
        direction: str = "any",
        *,
        limit: int | None = None,
        after_relationship_id: str | None = None,
    ) -> list[EntityRelationship]:
        """Entity relationships involving an entity, scoped by `principal_id`.

        `direction` is `'any'` (default), `'outgoing'` (from_entity_id matches),
        or `'incoming'` (to_entity_id matches).

        **Depth one was the only bound this read had.** Adjacency is what stops
        a graph walk; it is not what stops a hub. A programme every person on it
        is assigned to has an edge per person, so "one hop from this entity" and
        "a bounded number of rows" are different claims, and only the first was
        being made. `limit` makes the second, as a `LIMIT` on the query rather
        than a slice of the result -- the cost the cap exists to avoid is paid
        the moment the rows leave the server.

        `after_relationship_id` continues a previous page: rows are ordered by
        `relationship_id` and this excludes every identifier at or before the
        one named. A keyset rather than an offset, because `relationship_id` is
        unique and the order is total, so a row inserted between two requests
        cannot shift a later page backwards and hide an edge -- which is exactly
        the failure an `OFFSET` has on a table that is still being written to.

        Both default to today's behaviour -- every edge, from the beginning --
        because resolution and re-enrichment read this collection whole, and a
        bound introduced beneath them would answer "no such relationship" for an
        edge that is recorded.
        """

    # --- WP-RI-A-02: the governed write path ---------------------------------
    #
    # Two methods for the whole write half, plus two paged reads. The writes are one
    # method because they share one transaction, one idempotency store and one
    # concurrency control: the entity is the aggregate, `entity_mutation_events`
    # is both its ledger and its replay index, and a second method would be a
    # second place the guarded `UPDATE` has to be remembered.
    #
    # The methods above stay exactly as they were. `create`, `bind_identifier`
    # and `record_alias` are the *unguarded* writes the resolution and
    # re-enrichment paths already use, and narrowing them to require an expected
    # version and an idempotency key would break every existing caller for the
    # benefit of one that has both.

    @abstractmethod
    def admit_mutation(self, request: EntityWriteRequest) -> EntityMutationAdmission:
        """Admit one governed entity write, or return the receipt its key is bound to.

        Raises `EntityIdempotencyConflictError` when the key is bound to a
        materially different request, `StaleEntityVersionError` when the named
        expected entity or child version is no longer current,
        `HistoricalEntityError` when the entity has been merged away,
        `AmbiguousEntityError` when a create cannot be told apart from entities
        that already exist, `ConflictedIdentifierError` when an address is
        already a different entity's current identity,
        `DuplicateEntityFactError` when the transition is not available from the
        state the record holds, `EntityEvidenceError` when a cited span is not
        this Principal's, and `UnknownScopeError` when the request names an
        entity or child record this Principal does not hold.

        **A refused write leaves nothing behind.** The guarded `UPDATE` on the
        entity is the first statement of every operation that names one, and its
        row count is read before any other row is written -- so a stale
        expectation has no successor to roll back rather than a successor that
        is rolled back.
        """

    @abstractmethod
    def mutation_replay_for(
        self,
        idempotency_key: str,
        request_digest: str,
        *,
        principal_id: str,
        capability: str,
    ) -> EntityMutationReceipt | None:
        """The receipt this Principal's key is already bound to, or `None`.

        Takes the digest for the reason `RelationshipMemoryRepository.replay_for`
        does: a lookup on the key alone would answer a *conflicting* request
        with the original receipt, silently reporting a write that never
        happened as durable. A key bound to a different digest raises
        `EntityIdempotencyConflictError` here, exactly as `admit_mutation` does
        at the unique constraint.

        `capability` is part of the lookup because it is part of the constraint.
        One key spent on `entities.aliases.add` says nothing about the same key
        arriving on `entities.identifiers.bind`.
        """

    @abstractmethod
    def identifier_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        states: frozenset[IdentifierState] | None = None,
        namespaces: frozenset[ExternalIdentifierNamespace] | None = None,
        after_identifier_id: str | None = None,
    ) -> EntityChildPage[ExternalIdentifier]:
        """One bounded page of an entity's external identifiers.

        Separate from `external_identifiers` rather than a parameter on it, and
        the difference is the default. That method is unbounded because
        resolution reads the collection whole to decide whether an identifier is
        conflicted, and a bound applied beneath it would let a conflict fall off
        the end of a page and read as a clean match. This one is bounded because
        it answers a person scrolling, and it *discloses* its bound.

        The keyset is `identifier_id`, which is unique and totally ordered, so a
        row written between two requests cannot shift a later page backwards and
        hide a binding -- which is exactly what an `OFFSET` does to a table that
        is still being written to. A cursor naming a record this Principal
        cannot read is refused rather than silently restarting the walk.
        """

    @abstractmethod
    def alias_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        states: frozenset[AliasState] | None = None,
        alias_types: frozenset[AliasType] | None = None,
        after_alias_id: str | None = None,
    ) -> EntityChildPage[EntityAlias]:
        """One bounded page of an entity's recorded name forms.

        The terms `identifier_page` states, over the alias plane's own
        vocabulary.
        """

    # --- RI-ENT-WP-10: the record families' paged reads ----------------------
    #
    # Four siblings of `identifier_page`/`alias_page`, and the existing
    # `names`/`addresses`/`communication_methods`/`project_participations_*`
    # readers are left exactly as they are. Those take a `limit` and no cursor,
    # which is right for their caller: `IdentityCorrectionService._analyse`
    # reads a bounded prefix of a family to compare two entities, and a cursor
    # there would be a continuation nobody walks. These four answer a person
    # scrolling, so they carry the keyset and they *disclose* their bound.
    #
    # Keyset ordering is ascending on each family's own primary key, exactly as
    # `alias_page` orders on `alias_id`: unique and totally ordered, so a row
    # written between two requests cannot shift a later page backwards and hide
    # a record -- which is what an `OFFSET` does to a table still being written
    # to. A cursor naming a record this Principal cannot read is refused rather
    # than silently restarting the walk.

    @abstractmethod
    def name_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_entity_name_id: str | None = None,
    ) -> EntityChildPage[EntityName]:
        """One bounded page of an entity's recorded typed name forms.

        `identifier_page`'s contract over `entity_names`. Unfiltered by state
        and by date, deliberately: a retired or superseded name form is a fact
        about this entity that a caller reading its record must be able to see,
        and the currency judgement belongs to whoever holds the moment rather
        than to this read.
        """

    @abstractmethod
    def address_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_entity_address_id: str | None = None,
    ) -> EntityChildPage[EntityAddress]:
        """One bounded page of an entity's recorded addresses, on `name_page`'s terms."""

    @abstractmethod
    def communication_method_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_communication_method_id: str | None = None,
    ) -> EntityChildPage[EntityCommunicationMethod]:
        """One bounded page of an entity's communication methods, on `name_page`'s terms."""

    @abstractmethod
    def participation_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        perspective: str,
        limit: int,
        after_participation_id: str | None = None,
    ) -> EntityChildPage[EntityProjectParticipation]:
        """One bounded page of an entity's project participations, from one end.

        `perspective` is `"project"` or `"participant"` and selects
        `project_entity_id` or `participant_entity_id` as the column
        `entity_id` is matched against. Stated by the caller rather than
        answered "either end", for the reason
        `project_participations_as_project` and
        `project_participations_as_participant` are two methods: the two
        columns are not interchangeable roles the way an edge's two ends are,
        so a page spanning both would have to invent a direction vocabulary
        this family's own domain class does not name -- and it could not be
        keyset-paged coherently anyway, since one row can appear under both
        ends and would be walked twice.

        A `perspective` that is neither value is refused rather than defaulted:
        a caller silently given the other end would read one entity's answer as
        another's.
        """

    # --- the directed-relationship write path (WP-RI-A-03) ------------------
    #
    # Six methods and two lookups, all of them beside `record_assignment` and
    # `record_relationship` rather than replacing them. The two older writers
    # take a fully-formed domain record and mint nothing; they are how the
    # resolver and the fixtures put a row in place, and they carry no
    # idempotency key, no version guard and no ledger row. The six below are the
    # *capability* path: they own the identifier, the version, the lifecycle and
    # the ledger, and they are the only writers on this plane a request reaches.

    @abstractmethod
    def assignment(self, principal_id: str, assignment_id: str) -> Assignment | None:
        """One assignment by identifier, within this Principal's partition.

        `None` for an absent row and for one belonging to another Principal,
        and the two are indistinguishable by construction: `principal_id` is
        part of the lookup key, so there is no branch here that could tell them
        apart even by accident.
        """

    @abstractmethod
    def relationship(self, principal_id: str, relationship_id: str) -> EntityRelationship | None:
        """One directed edge by identifier, on `assignment`'s terms."""

    @abstractmethod
    def assignments_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        active_only: bool,
        limit: int,
        after_assignment_id: str | None = None,
    ) -> list[Assignment]:
        """One bounded, keyset-continued page of an entity's assignments.

        Separate from `assignments` rather than a widening of it, and the
        separation is deliberate: that method defaults to *every* row because
        resolution and re-enrichment read the collection whole and a bound
        introduced beneath them would answer "no such assignment" for a recorded
        one. This one exists for `entities.assignments.list`, whose contract is
        the opposite -- bounded output, and a cursor that continues rather than
        an offset that shifts. Rows are ordered by `assignment_id` and
        `after_assignment_id` excludes every identifier at or before the one
        named, for the reason `relationships` gives for its own keyset.
        """

    @abstractmethod
    def graph_neighborhood(
        self,
        principal_id: str,
        seed_entity_ids: frozenset[str],
        *,
        hops: int,
        relationship_types: frozenset[str] | None,
        limit: int,
        after_edge_id: str | None = None,
    ) -> EntityGraphPage:
        """SQL-bounded 1-hop or 2-hop neighborhood of `seed_entity_ids`.

        `hops` is 1 or 2. Depth 1 is edges incident to the seeds. Depth 2 is
        edges incident to the seeds and their 1-hop neighbors. There is no
        recursive walk past two.

        Assignment edges bind `entity_id` to `scope_entity_id` and are part of
        the walk so a canvas can group Person→Org without inferring employment
        from names. Relationship edges may be filtered by `relationship_types`;
        `None` means every type.

        Rows are a unified edge stream ordered by `edge_id` (assignment `asn_…`
        and relationship `erel_…` do not collide). `after_edge_id` is a keyset
        on that order. `limit` is a query-time `LIMIT`.
        """

    @abstractmethod
    def directed_replay(
        self,
        capability: str,
        idempotency_key: str,
        payload_digest: str,
        *,
        principal_id: str,
    ) -> DirectedReceipt | None:
        """The receipt already issued for this key, or `None` if the key is unused.

        Raises `DuplicateDirectedFactError`'s sibling
        `RelationshipMemoryError`-style refusal -- concretely,
        `my_pa.domain.relationship.entity.DirectedWriteError` -- when the key is
        in use for a *different* request: same key, different digest is an
        idempotency conflict and never a silent second write.

        `capability` is part of the key because
        `entity_mutation_events` is unique on
        `(principal_id, capability, idempotency_key)`. A caller that reuses one
        key across `create` and `revise` is therefore making two writes and not
        one, which is the honest reading: they are different acts on different
        state.
        """

    @abstractmethod
    def create_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        """Admit one new assignment, refusing a duplicate active semantic key.

        Refuses with `DuplicateDirectedFactError` when an active assignment
        already exists for `(entity, type, scope, role, discipline,
        responsibility class)` folded case- and whitespace-insensitively --
        which is the partial unique index `an_active_assignment_is_recorded_once`
        stated in the application's terms, not a second rule: the index is what
        actually decides, and the pre-read exists only so the refusal is
        classified rather than escaping as a driver error.

        Refuses with `StaleDirectedVersionError` when the subject or the scope
        entity is not at the version the request says it read, and with
        `MergedEndpointError` when either has been merged away.
        """

    @abstractmethod
    def revise_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        """Append the descriptive change, refusing a stale expected version.

        One guarded `UPDATE` whose rowcount decides everything: a stale
        expectation writes no row, no ledger entry and no evidence link, and
        leaves the prior state exactly as it stood.
        """

    @abstractmethod
    def end_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        """Move one assignment to `ended`, on `revise_assignment`'s guard.

        The row is kept. `ended_at` records when it left service and `state`
        records that it did; nothing is deleted, on the rule section 10.11
        states and `IdentifierState` explains.
        """

    @abstractmethod
    def create_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        """Admit one new directed edge, refusing a duplicate active semantic key.

        The key is `(from, type, to, scope)`, so the *opposite* direction of the
        same pair is not a duplicate and is admitted -- which is what a directed
        model is for. No reciprocal edge is generated.
        """

    @abstractmethod
    def revise_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        """Append the effective-date and evidence change, on the same guard."""

    @abstractmethod
    def end_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        """Move one directed edge to `ended`, on `end_assignment`'s terms."""

    # --- governed identity correction (WP-RI-06) ----------------------------
    #
    # **These sixteen are declared with a default that raises rather than as
    # `@abstractmethod`, and the reason is the one `UnitOfWork.continuity_read`
    # and `UnitOfWork.worker_health` already state.** Identity correction is a
    # bounded operator-only surface reached by `entities.merge.preview` and
    # `entities.merge` alone. The older in-memory doubles implement the entity
    # plane a resolver and a context card need and nothing else; making these
    # abstract would make every one of them unconstructable in order to serve a
    # path none of them reaches.
    # The canonical PostgreSQL repository overrides every one of them, so the
    # production composition is total, and a double that does not implement one
    # fails loudly on the call rather than answering an empty result -- which is
    # the difference between "this store does not serve merge" and "this merge
    # found nothing to do".
    #
    # `principal_id` is the acting Principal on every one of them, on the terms
    # this port's preamble states.

    def assignments_scoped_by(
        self, principal_id: str, scope_entity_id: str, *, limit: int | None = None
    ) -> list[Assignment]:
        """Assignments whose *scope* names one entity.

        Separate from `assignments`, which reads the rows an entity *holds*. A
        merge has to find both: an assignment of somebody else scoped to a
        merged-away project is as materially affected as the project's own, and
        a preview that read only the first would move an identity out from under
        a row it never mentioned.
        """
        raise NotImplementedError

    def relationships_scoped_by(
        self, principal_id: str, scope_entity_id: str, *, limit: int | None = None
    ) -> list[EntityRelationship]:
        """Directed edges whose *scope* names one entity.

        `relationships` reads `from` and `to`; `scope_entity_id` is the third
        entity reference on the row and no existing read reaches it.
        """
        raise NotImplementedError

    def resolution_decisions_naming(self, principal_id: str, entity_ids: frozenset[str]) -> int:
        """How many resolution decisions name one of these entities.

        **A count, not the rows, and that is a disclosure decision rather than a
        convenience.** A merge preview reports what a merge would touch;
        `entity_resolution_decisions` carries a reason a person wrote about why
        one mention was or was not somebody, and the preview has no business
        rendering those. What the operator needs is the fact that decisions
        exist and that this merge leaves every one of them exactly as recorded.
        """
        raise NotImplementedError

    def fact_evidence_links_naming(self, principal_id: str, entity_ids: frozenset[str]) -> int:
        """How many evidence links name one of these entities directly.

        A count for `resolution_decisions_naming`'s reason. These links are the
        source-link family: they record which evidence supported which fact at
        the moment it was recorded, and a merge does not rewrite them.
        """
        raise NotImplementedError

    def serialize_identifier_entity_scopes(
        self, principal_id: str, entity_ids: frozenset[str]
    ) -> None:
        """Hold participant-wide locks against Entity-reference mutations.

        The compatibility name predates the wider protocol. PostgreSQL now uses
        this same transaction key for Entity, alias, identifier, assignment,
        relationship, observation, proposal, and Relationship Memory writers;
        the separate claim-key lock remains identifier-specific. In-memory
        repositories execute serially and need no implementation.
        """
        return None

    def serialize_identifier_claim_keys(
        self, principal_id: str, claims: frozenset[tuple[str, str]]
    ) -> None:
        """Hold transaction locks for every state of these normalized claims."""
        return None

    def knowledge_referenced_entity_ids(
        self, principal_id: str, entity_ids: frozenset[str]
    ) -> frozenset[str]:
        """KLP-WP-04 (R6 section 8.6): which of `entity_ids` a live Knowledge fact names.

        An Entity is referenced while any live (`active`/`revalidation_required`)
        Knowledge assertion or open (`needs_review`/`deferred`/`unresolved`)
        Knowledge proposal has it as its subject. Identity merge reports each
        as a blocking `knowledge_reference_present` conflict and re-checks it
        under the participant mutation-scope lock. In-memory repositories hold
        no Knowledge plane and answer the empty set; PostgreSQL reads the
        Knowledge tables.
        """
        return frozenset()

    def commitments_naming_counterparties(
        self, principal_id: str, entity_ids: frozenset[str]
    ) -> Mapping[str, int]:
        """How many of this Principal's Commitments name each of `entity_ids`.

        Keyed by the named Entity, holding only Entities some Commitment names
        as its `counterparty_entity_id`, whatever the Commitment's state. A
        count rather than the rows, for `resolution_decisions_naming`'s
        disclosure reason. Identity merge reports the sum as the `commitment`
        family and each key as a blocking `unsupported_family` conflict,
        because no Commitment effect family exists to re-point one with
        reversible lineage; `apply` re-reads it under the participant
        mutation-scope lock every Commitment counterparty write also takes.
        In-memory repositories hold no Commitment plane and answer empty;
        PostgreSQL reads `knowledge.commitments`.
        """
        return {}

    def reparent_entity_reference(
        self,
        principal_id: str,
        *,
        family: IdentityEffectFamily,
        record_id: str,
        from_entity_ids: frozenset[str],
        to_entity_id: str,
        expected_version: int,
        at: datetime,
        after_state: Mapping[str, object] | None = None,
    ) -> None:
        """Rewrite every reference this row makes to a merged-away entity.

        One method over five families rather than one per family, and the shape
        is what makes it correct rather than merely shorter. A directed edge can
        name a merged-away entity in `from`, in `to` and in `scope` at once, and
        the row's own CHECK forbids `from = to`: a per-column writer would need
        three statements against a row whose intermediate states the server
        refuses. This substitutes every reference in one `UPDATE`, so the row is
        never momentarily illegal.

        `from_entity_ids` is the whole merged-away set and not the single
        identifier the caller happened to walk in on, for the same reason.

        **The `WHERE` names the version and the references it expects to find.**
        A row somebody else moved or revised between the preview's read and this
        write matches nothing, and the method raises rather than reporting a
        rewrite it did not perform -- which is the concurrency rule this plane
        applies everywhere: no state-dependent write may silently
        last-write-wins.

        `expected_version` is the row's `version` for the four records that
        carry one, and an observation's `resolution_version`. The first four are
        advanced by one because their content changed; a rebinding does *not*
        advance an observation's resolution version, because moving a mention to
        the surviving identity is a consequence of a merge rather than a new
        decision about what the mention referred to.

        Admits `ALIAS`, `IDENTIFIER`, `ASSIGNMENT`, `RELATIONSHIP`,
        `OBSERVATION`, `NAME`, `ORGANIZATION_PROFILE`, `ADDRESS`,
        `COMMUNICATION_METHOD`, `PROJECT_PARTICIPATION` and
        `PERSON_ORGANIZATION_AFFILIATION`. `ENTITY` is refused: an entity's
        own identity is changed by `redirect_entity`, and the remaining
        families of `IdentityEffectFamily` name records this method does not
        own.

        `after_state` is required only for the families whose reparenting also
        writes a non-entity-reference column -- `NAME`/`ADDRESS`/
        `COMMUNICATION_METHOD`'s `is_preferred`, demoted to `false` when the
        survivor already holds an active preferred row of the same type
        (`application.identity_correction.plan_names` and its two siblings
        decide this before any write; this method performs exactly the value
        they decided, in the same guarded `UPDATE` as the entity substitution,
        never a second write). Every other family ignores it.
        """
        raise NotImplementedError

    def supersede_child_record(
        self,
        principal_id: str,
        *,
        family: IdentityEffectFamily,
        record_id: str,
        superseded_by_record_id: str | None,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Take one child row out of service, optionally naming what replaced it.

        Two merge outcomes share one statement because they are one row change
        with and without a successor. A row the survivor already held an
        equivalent of is *coalesced*: it is superseded and
        `superseded_by_record_id` names the counterpart, so a later inversion can
        revive this row and know which row to stop treating as its replacement.
        A directed edge whose two ends became the same entity is *superseded with
        no successor*: it was folded into nothing, and the row's own
        `from <> to` CHECK is why it cannot simply be reparented.

        Nothing is deleted. Section 10.11's rule holds through a merge exactly as
        it holds everywhere else, and a merged-away entity keeps every row it
        ever held.

        `expected_version` guards the write on `reparent_entity_reference`'s
        terms and is advanced by one, because a row that left service changed.

        Admits `ALIAS`, `IDENTIFIER`, `ASSIGNMENT` and `RELATIONSHIP` -- the four
        families whose records carry a `state` and a successor column.
        `OBSERVATION` is refused: an observation is rebound, never superseded,
        because superseding it would change what a source said.
        """
        raise NotImplementedError

    def invalidate_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        reason: str,
        decided_by: str,
        decided_at: datetime,
    ) -> None:
        """Close one open proposal whose subject an identity correction changed.

        Separate from `decide_proposal`, which replaces a whole record a reviewer
        decided and has no column for `invalidated_reason`. This is not a review
        decision: nobody looked at the proposal and refused it, the identity it
        named stopped existing under that name. The reason is recorded because
        `EntityProposal` refuses an invalidated proposal that does not carry one.

        **The undecided states are part of the predicate**, on
        `decide_proposal`'s argument: a proposal a reviewer decided between the
        preview and the apply is not this merge's to close, and a rowcount of
        zero says so.

        That predicate was the `proposed` literal until `WP-RI-B-05` began
        writing `needs_review` for every kind a person has to look at, which
        made it refuse exactly the proposals a merge most often has to close.
        It reads `UNDECIDED_PROPOSAL_STATES` now -- the same tuple
        `EntityProposal.is_open` returns, which is what the planner selects on,
        so the plan and the statement cannot disagree about which proposals are
        open. `DEFERRED` stays outside it: a deferral is a decision, and this
        statement overwrites `decided_by`, so matching a deferred row would
        replace the deferring reviewer with the merging operator.
        """
        raise NotImplementedError

    def record_identity_preview(self, principal_id: str, preview: IdentityPreview) -> None:
        """Persist one merge preview as the binding an apply is checked against.

        Takes the whole record, so the fifteen-minute expiry, the bounded
        merged-away set and all three digests have been through
        `IdentityPreview.__post_init__` before a row exists.
        """
        raise NotImplementedError

    def identity_preview(self, principal_id: str, preview_id: str) -> IdentityPreview | None:
        """One preview in this Principal's partition, or `None`.

        Foreign and absent are one answer, on this port's standing rule. A
        preview names exact entity identifiers, and an error that distinguished
        the two would let a caller enumerate another Principal's identities by
        guessing preview identifiers.
        """
        raise NotImplementedError

    def consume_identity_preview(self, principal_id: str, preview_id: str, *, at: datetime) -> bool:
        """Claim one preview for exactly one operation, or answer `False`.

        A guarded `UPDATE` with `consumed_at IS NULL` in the predicate, so two
        applies racing on one preview settle at the database: one writes the
        stamp and proceeds, the other matches no row and is refused. The claim
        happens in the transaction that writes the operation, which is what makes
        "a consumed preview cannot produce a materially different second
        operation" a property of the schema rather than of call order.
        """
        raise NotImplementedError

    def record_identity_operation(self, principal_id: str, operation: IdentityOperation) -> None:
        """Open one identity operation before the work it records.

        Written first for two reasons that are both structural.
        `UNIQUE (principal_id, idempotency_key)` is what makes two concurrent
        applies under one key serialise here rather than each perform a whole
        merge and then discover the other; and the effect ledger's foreign key
        means no effect can be stored until this row exists.
        """
        raise NotImplementedError

    def complete_identity_operation(self, principal_id: str, operation: IdentityOperation) -> None:
        """Settle one open operation at its outcome.

        `state = 'in_progress'` is part of the predicate: an operation is settled
        once, and a second settlement would overwrite the moment and the receipt
        of the first.
        """
        raise NotImplementedError

    def identity_operation_for_key(
        self, principal_id: str, idempotency_key: str
    ) -> IdentityOperation | None:
        """The operation this Principal's key is already bound to, or `None`.

        Returns the record rather than a receipt, because the caller has to
        compare `request_digest` itself: the same key carrying the same digest is
        a retry and is answered with the first result, and the same key carrying
        a different digest is a caller reusing a key for a different merge and is
        refused. A lookup that decided that here would have to know what
        "materially the same request" means, which is the application's question.
        """
        raise NotImplementedError

    def record_identity_effects(
        self, principal_id: str, effects: tuple[IdentityEffect, ...]
    ) -> None:
        """Append one operation's whole effect ledger.

        The tuple rather than a row at a time, because the ledger is complete or
        it is not evidence: `UNIQUE (operation_id, sequence)` and the append-only
        trigger both assume the sequence arrives whole, and a writer that could
        append one effect later could append it out of order.
        """
        raise NotImplementedError

    def identity_effects(
        self, principal_id: str, identity_operation_id: str
    ) -> list[IdentityEffect]:
        """One operation's effects, in sequence order.

        Read back by an idempotent retry, which has to answer with the *prior*
        result rather than with a fresh analysis of a world the first attempt
        already changed.
        """
        raise NotImplementedError

    def identity_operation(
        self, principal_id: str, identity_operation_id: str
    ) -> IdentityOperation | None:
        """One identity operation in this Principal's partition, or ``None``."""
        raise NotImplementedError

    def split_for_source_operation(
        self, principal_id: str, source_identity_operation_id: str
    ) -> IdentityOperation | None:
        """The completed inverse already recorded for one merge, if any."""
        raise NotImplementedError

    def identity_effect_matches_after_state(
        self, principal_id: str, effect: IdentityEffect
    ) -> bool:
        """Whether the canonical row still exactly equals a source effect's after state."""
        raise NotImplementedError

    def restore_identity_effect(self, principal_id: str, effect: IdentityEffect) -> None:
        """Restore semantics with a fresh concurrency token under an after-state guard."""
        raise NotImplementedError

    def record_preview_ambiguities(
        self, principal_id: str, ambiguities: tuple[PreviewAmbiguity, ...]
    ) -> None:
        """Append one preview's whole set of unattributable records.

        The tuple rather than a row at a time, on `record_identity_effects`'
        argument: the questions a preview could not answer are the preview's
        completeness claim, and a writer that could add one later could add one
        after the operator had already read the preview and decided.
        """
        raise NotImplementedError

    def preview_ambiguities(self, principal_id: str, preview_id: str) -> list[PreviewAmbiguity]:
        """One preview's ambiguities, in identifier order.

        Read back at apply time, because an operator's dispositions have to be
        checked against the questions the preview actually asked rather than
        against a fresh analysis of a world the preview may no longer describe.
        """
        raise NotImplementedError

    def record_ambiguity_settlements(
        self, principal_id: str, settlements: tuple[AmbiguitySettlement, ...]
    ) -> None:
        """Append one operation's whole set of ambiguity settlements.

        Whole for the same reason the effect ledger is, and append-only at the
        server: a settlement is what a later inversion reads to know what the
        operator chose, so a settlement that could be edited afterwards would
        make the inversion's evidence a claim about the present instead.
        """
        raise NotImplementedError

    def records_bound_to_entity_outside(
        self,
        principal_id: str,
        family: IdentityEffectFamily,
        entity_id: str,
        known_record_ids: Collection[str],
        *,
        limit: int,
    ) -> list[str]:
        """Identifiers in `family` now bound to `entity_id` that `known_record_ids` omits.

        The post-merge-created half of ambiguity discovery: a row that binds to
        the survivor and appears in no effect the merge recorded was created
        after the merge, so no lineage says which of the merged identities it
        belongs to.

        `limit` is required and carries no default, because the caller owns the
        ceiling -- the application's `MAX_AFFECTED_RECORDS` -- and a default here
        would be a second bound that could stop agreeing with it. The answer is
        truncated at `limit` rather than reported as complete, so a caller that
        receives exactly `limit` identifiers must treat the set as bounded rather
        than as whole.
        """
        raise NotImplementedError


class PortError(Exception):
    """A failure an implementation of one of these ports may report.

    These exist because the boundary has to be closed in both directions. A use
    case may not import `infrastructure`, so it cannot catch a SQLAlchemy error,
    an `IsolationLevelError`, or `persistence.search`'s private classes; and an
    adapter may not import `application`, so it cannot raise the public error
    directly. The vocabulary therefore belongs here, where both sides can see
    it, and an adapter's job includes translating into it.

    Each carries nothing. The values that would be worth carrying — a statement,
    a bound parameter, a driver message — are exactly the ones `docs/specs`
    section 10 excludes from a public error, and the classification is the only
    thing the caller can act on.
    """


class UnknownScopeError(PortError):
    """The scope a request names does not exist.

    Distinct from "the search found nothing", which is an answer rather than a
    failure. Section 10 puts this under `not_found`.
    """


class EvidenceUnavailableError(PortError):
    """The backing store could not be read. Conditionally retryable."""


class RepositoryFailureError(PortError):
    """The read failed for a reason that is this system's fault.

    Separated from unavailability because telling a caller to retry a missing
    column would be a lie with a retry budget attached.
    """


#: KLP-WP-04 (R6 section 8.4, KLP-AC-122): the PostgreSQL SQLSTATEs that mean
#: "this transaction lost a race and may simply be retried" -- `40P01`
#: (deadlock_detected) and `40001` (serialization_failure).
TRANSACTION_CONFLICT_SQLSTATES: Final[frozenset[str]] = frozenset({"40P01", "40001"})


class TransactionConflictError(PortError):
    """The transaction was chosen as a deadlock or serialization victim. Retryable.

    Carries nothing, like every port error: no statement, parameter or driver
    text. The application maps it to `conflict` (retry after refresh); there is
    no internal retry loop.
    """


def is_transaction_conflict(error: BaseException) -> bool:
    """Whether `error` is a driver failure carrying a transaction-conflict SQLSTATE.

    Duck-typed so neither side of the boundary imports the driver: a SQLAlchemy
    `DBAPIError` exposes the driver exception as `.orig`, and the driver exception
    (psycopg) exposes `.sqlstate` itself.
    """
    for candidate in (getattr(error, "orig", None), error):
        if getattr(candidate, "sqlstate", None) in TRANSACTION_CONFLICT_SQLSTATES:
            return True
    return False


def transaction_conflict_in_chain(error: BaseException) -> bool:
    """Whether `error` or anything on its `__cause__`/`__context__` chain is a conflict.

    Covers a failure that reached the caller unwrapped -- an untranslated write
    port or the COMMIT itself -- and one re-raised with `from None`, which keeps
    the original in `__context__`. Cycle-safe.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, TransactionConflictError) or is_transaction_conflict(current):
            return True
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


class WriteRequestConflictError(PortError):
    """One server request identity was reused for materially different work."""


class ProposalAdmissionConflictError(PortError):
    """A concurrent producer admitted the same open Entity proposal first."""


class ProposalReviewScopeConflictError(PortError):
    """A proposal or indirect target changed while its participant lock waited."""


class ProposalEvidenceConflictError(PortError):
    """A proposal stopped being open while evidence append waited for its scope."""


@dataclass(frozen=True, slots=True)
class WriteRequestEvidence:
    """One content-free evidence identity preserved with a proposal receipt."""

    sequence: int
    role: str
    entity_observation_id: str | None = None
    capture_span_id: str | None = None
    knowledge_id: str | None = None


@dataclass(frozen=True, slots=True)
class WriteRequestResult:
    """The safe typed fields required to replay one logical write receipt.

    No request body or Relationship Memory statement can fit this record. Fixed
    columns preserve identifiers, closed state tokens, counts and digests
    without creating a generic second response store.
    """

    result_family: str
    result_id: str
    result_secondary_id: str | None = None
    result_version: int | None = None
    result_state: str | None = None
    result_subtype: str | None = None
    result_requirement: str | None = None
    result_disposition: str | None = None
    result_assertion_id: str | None = None
    result_classification: str | None = None
    result_method: str | None = None
    result_at: datetime | None = None
    result_digest: str | None = None
    result_count: int | None = None
    result_created: bool | None = None
    receipt_id: str | None = None
    audit_id: str | None = None
    evidence: tuple[WriteRequestEvidence, ...] = ()


class WriteRequestRepository(ABC):
    """Server-bound replay arbitration shared by proposals and Review."""

    @abstractmethod
    def reserve(
        self,
        principal_id: str,
        capability: str,
        request_id: str,
        request_digest: str,
    ) -> WriteRequestResult | None:
        """Reserve this request or return its completed original result."""

    @abstractmethod
    def complete(
        self,
        principal_id: str,
        capability: str,
        request_id: str,
        request_digest: str,
        result: WriteRequestResult,
    ) -> None:
        """Bind the reserved identity to its stable logical receipt."""


@dataclass(frozen=True, slots=True)
class Acceptance:
    """An accepted enrollment, and whether this call is what created it.

    `created` false means the idempotency key was already bound to this exact
    normalized request, so the correct answer is the one the first call got.
    A caller that audits acceptance separately from retry needs to tell them
    apart; one that does not may ignore it.
    """

    enrollment: Enrollment
    created: bool


@dataclass(frozen=True, slots=True)
class KnowledgeRecord:
    """One stored extraction and the source state it is bound to.

    The provenance is mandatory rather than optional because `docs/specs`
    section 9.8 makes the source, object, and version bindings mandatory: a
    record returned without them would be derived text with no way back to the
    bytes it came from.
    """

    knowledge_id: str
    enrollment_id: str
    media_type: str | None
    text: str
    is_truncated: bool
    provenance: Provenance

    def __post_init__(self) -> None:
        validate_identifier(self.knowledge_id, IdKind.KNOWLEDGE)
        validate_identifier(self.enrollment_id, IdKind.ENROLLMENT)


@dataclass(frozen=True, slots=True)
class SearchOutcome:
    """One page of matches and the disclosure that must accompany it.

    The two travel together because section 8.3 makes the envelope mandatory: a
    caller able to hold the matches without the coverage could report "nothing
    found" for a scope that was never indexed.
    """

    matches: tuple[SearchMatch, ...]
    disclosure: Disclosure


@dataclass(frozen=True, slots=True)
class CaptureAdmissionRequest:
    """Everything one admission needs, decided before the transaction opens.

    `capture_id` is `None` for `capture.create` and names an existing capture for
    `capture.revise`, which is the whole difference between the two: one starts a
    chain and the other appends to it.

    **Three of the five timestamps are supplied here and two are not.**
    `server_received_at` is when this process received the request,
    `accepted_at` is when the admission decided, and the store writes
    `recorded_at` from the server's own clock — three different clocks reading at
    three different moments, so the criterion that they stay distinct is a
    property of where they come from rather than of a caller remembering to pass
    three values. `client_created_at` and `occurred_at` are the caller's, and
    both are optional: a transport may supply no device clock and a note may be
    about no particular moment. Neither is defaulted from anything.

    `audit_id` names the audit event that has *already committed*, on the audit
    sink's own connection (`D-34`). The version stores the reference so that a
    stored capture can be tied back to the authorization that admitted it,
    without the audit's durability depending on this transaction.
    """

    capture_id: str | None
    content: CaptureContent
    idempotency_key: str
    request_id: str
    correlation_id: str
    principal_id: str
    audit_id: str
    classification: Classification
    processing_policy: ProcessingPolicy
    server_received_at: datetime
    accepted_at: datetime
    client_created_at: datetime | None = None
    occurred_at: datetime | None = None
    #: Optional Project binding for a new Capture root. Revisions leave this
    #: absent and inherit the root's immutable binding.
    project_id: str | None = None
    capture_kind: CaptureKind = CaptureKind.QUICK_NOTE
    context_source_object_id: str | None = None
    context_source_version_id: str | None = None
    #: Caller-supplied list-safe title for `capture.create`. `None` writes no
    #: label row. Never copied from `content`.
    display_label: str | None = None
    #: How the submission reached this process, established by the transport and
    #: never stated by the caller (WP-10). It defaults to `LOCAL` because that is
    #: what every path that does not say otherwise is: the loopback gateway, MCP
    #: over stdio, and the CLI are all the composition root's own process
    #: principal. The remote ingress is the one caller that says otherwise, and
    #: it says so through `ApplicationService.invoke`'s own parameter — the same
    #: trust channel the acting `Principal` arrives on — rather than through any
    #: field of any command, payload, or envelope.
    #:
    #: **It is deliberately outside `payload_digest`.** The digest decides
    #: whether a replayed idempotency key carries the same request, and two
    #: submissions of the same note under the same key from the same Principal
    #: are the same request whether one arrived over loopback and the other over
    #: the ingress. Including the transport would turn a device retrying over a
    #: different route into a `409` conflict, which is exactly the failure
    #: `QC-AC-031` exists to prevent.
    transport: CaptureTransport = CaptureTransport.LOCAL

    @property
    def payload_digest(self) -> str:
        """Digest every material admission input without copying source text."""
        payload: dict[str, object] = {
            "content_sha256": self.content.digest,
            "capture_kind": self.capture_kind.value,
            "context_source_object_id": self.context_source_object_id,
            "context_source_version_id": self.context_source_version_id,
        }
        # Unlabelled admissions keep the historical digest so an in-flight
        # retry of a pre-label request is still a replay. A supplied label is
        # material: two creates under one key that differ only by title are a
        # conflict, not a replay.
        if self.display_label is not None:
            payload["display_label"] = self.display_label
        # Preserve the historical digest for an unbound root while making a
        # supplied Project a material idempotency input.
        if self.project_id is not None:
            payload["project_id"] = self.project_id
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return sha256(canonical).hexdigest()

    def __post_init__(self) -> None:
        if not isinstance(self.capture_kind, CaptureKind):
            raise ValueError("an admission names one capture kind")
        if not isinstance(self.transport, CaptureTransport):
            raise ValueError("an admission names one transport")
        if self.project_id is not None:
            validate_identifier(self.project_id, IdKind.PROJECT)
        if (self.context_source_object_id is None) is not (self.context_source_version_id is None):
            raise ValueError("a launch context names both object and version")
        if self.context_source_object_id is not None:
            context_version_id = self.context_source_version_id
            if context_version_id is None:  # narrowed from the paired-field invariant above
                raise ValueError("a launch context names both object and version")
            validate_identifier(self.context_source_object_id, IdKind.SOURCE_OBJECT)
            validate_identifier(context_version_id, IdKind.VERSION)


@dataclass(frozen=True, slots=True)
class CaptureAdmission:
    """The receipt for an admitted capture, and whether this call created it.

    `created` false means the idempotency key was already bound to byte-identical
    content, so the correct answer is the receipt the first call got — the
    `QC-AC-031` replay. A key bound to different content is a
    `domain.capture.errors.CaptureConflictError` and never a receipt.

    `changed_fields` (WP-RE-08) is the exact Record Event token set for the
    version this call wrote, computed where the predecessor was read
    (`domain.record_events.capture_changed_fields`), so only name tokens cross
    the port and no prior value leaves the store. A replay wrote nothing and
    carries `()`.
    """

    receipt: CaptureReceipt
    created: bool
    changed_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CaptureSummary:
    """One capture as a listing sees it: identity, size, and where its chain got to.

    No content and no digest of a version the caller did not ask for. A listing
    that carried text would put every capture's content into one response, which
    is the opposite of what `capture.read` exists to bound. `display_label` is
    optional list-safe metadata and is never copied from that text.
    """

    capture_id: str
    owner_principal_id: str
    created_at: datetime
    version_count: int
    latest_version_id: str
    latest_version_number: int
    latest_recorded_at: datetime
    display_label: str | None = None
    project_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.capture_id, IdKind.CAPTURE)
        validate_identifier(self.latest_version_id, IdKind.CAPTURE_VERSION)
        if self.project_id is not None:
            validate_identifier(self.project_id, IdKind.PROJECT)


@dataclass(frozen=True, slots=True)
class CaptureSearchRequest:
    """One `capture.search` request, bounded on construction.

    **No cursor**, and that is the same call `capture.list` makes: a bounded
    page whose truncation is disclosed, rather than a keyset cursor whose
    binding would have to carry a scope a capture does not have. `SearchCursor`
    binds to an enrollment identifier and a `kn_…`, and a capture plane has
    neither.

    `query` is a `SearchQuery`, so the text is normalized once, bounded once,
    and redacts itself in every rendering — the one sensitive string this plane
    carries.
    """

    query: SearchQuery
    limit: int
    #: CRL-WP-03 (CW-012): which roots the search considers. Active by default;
    #: applied before totals and the limit.
    lifecycle: CaptureLifecycleSelector = CaptureLifecycleSelector.ACTIVE

    def __post_init__(self) -> None:
        if not isinstance(self.query, SearchQuery):
            raise ValueError("a capture search carries a normalized SearchQuery")
        if not isinstance(self.lifecycle, CaptureLifecycleSelector):
            raise ValueError("a capture search names one lifecycle selector")
        if isinstance(self.limit, bool) or self.limit < 1:
            raise ValueError("a capture search page holds at least one capture")


@dataclass(frozen=True, slots=True)
class CaptureSearchMatch:
    """One capture version whose stored text matched.

    **No text and no snippet, and neither model has a field one could go in.**
    `QC-AC-041` keeps capture content out of the answers a caller sees most
    often, and a search result is one of those; the caller obtains the text
    through `capture.read`, under its own capability and its own audit event.
    `character_count` is the size of what matched, which is a count rather than
    the content. `display_label` is the capture's current list-safe title, or
    `None`; search still matches stored text, not the label.
    """

    capture_id: str
    version_id: str
    version_number: int
    character_count: int
    recorded_at: datetime
    display_label: str | None = None
    project_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.capture_id, IdKind.CAPTURE)
        validate_identifier(self.version_id, IdKind.CAPTURE_VERSION)
        if self.project_id is not None:
            validate_identifier(self.project_id, IdKind.PROJECT)
        if self.version_number < 1:
            raise ValueError("version numbers start at one")
        if self.character_count < 1:
            raise ValueError("a stored capture version carries text")


@dataclass(frozen=True, slots=True)
class CaptureSearchOutcome:
    """One page of capture matches and the counts a disclosure is built from.

    The two counts are read in the page's own snapshot: `searchable_versions` is
    how many versions the search could have returned and `stored_versions` is
    how many exist. Their difference is what a caller is owed when a revised
    capture's earlier version did not match because it is no longer current —
    an absence with a reason, rather than an absence.
    """

    matches: tuple[CaptureSearchMatch, ...]
    searchable_versions: int
    stored_versions: int
    truncated: bool

    def __post_init__(self) -> None:
        if self.searchable_versions < 0 or self.stored_versions < self.searchable_versions:
            raise ValueError("a scope cannot hold more versions than the store does")


class CaptureRepository(ABC):
    """The capture plane, as the five operations the capabilities need.

    **`reveal` is the fifth, and it is here rather than behind a port of its
    own.** It reads captures, versions, spans, proposals, review cases,
    decisions, assertions and receipts — every one of them a row keyed, directly
    or through a foreign key, to a capture this Principal owns. A second port
    would be a second object over the same partition with the same context
    translation, which is the speculative abstraction the module docstring above
    forbids; the honest cost is that this interface is now the widest of the
    five here, and that is stated rather than hidden.

    **No update and no delete, and their absence is the port's contribution to
    `QC-AC-010`.** A method that changed a stored version could not be added here
    without also defeating the `BEFORE UPDATE OR DELETE` trigger the schema
    carries, so the two halves fail independently: the port offers no such call,
    and the server refuses one made anyway.

    **Every operation takes the authenticated Principal as an input** (WP-03,
    `PKL-MYPA-D-WP03-001`, superseding `D-72`). `owner_principal_id` was stored
    on every version because `ADR-003` clause 6 required it and was read back
    without ever deciding anything; under the ratified campaign it decides
    everything: a read, a list, a search, and a revise each answer only within
    the caller's own partition. `D-72`'s argument — identity was process-scoped,
    so owner equality would strand captures across restarts — is dissolved
    rather than overruled: the local operator's identity is now durable
    (`domain.identity.binding`), so the same person holds the same partition
    across restarts. The parameter is `principal_id` as the knowledge schema's
    text vocabulary (`prn_…`) because that is what the rows carry; it is the
    composition root's authenticated Principal and never a request field
    (MU-AC-02).
    """

    @abstractmethod
    def admit(self, request: CaptureAdmissionRequest, *, principal_id: str) -> CaptureAdmission:
        """Store one capture version and everything that commits with it.

        The capture (for a new chain), the version, the receipt, the submission,
        and the queued processing job are written on this transaction's
        connection, so they commit together or not at all. The audit event the
        request's `audit_id` names is not among them: it committed first, on its
        own connection, and this stores the reference (`D-34`).

        Raises `domain.capture.errors.CaptureConflictError` when the idempotency
        key is already bound to different content *by this Principal*, and
        `UnknownScopeError` when `capture_id` names no capture this Principal
        owns — a capture another Principal owns earns the same refusal a
        nonexistent one does, so the answer maps nothing. The request's own
        `principal_id` must equal this parameter and is verified below rather
        than trusted.
        """

    @abstractmethod
    def version(
        self, capture_id: str, *, version_id: str | None = None, principal_id: str
    ) -> CaptureVersion | None:
        """One stored version of `capture_id`, or `None`.

        `version_id` omitted means the current one, which is the greatest version
        number the capture holds. Named, it means exactly that version — a
        superseded predecessor included, which is the "independently
        retrievable" half of `QC-AC-010`. A version of another capture is `None`,
        the same answer as one that does not exist — and a capture another
        Principal owns is `None` too, the third absence with the same face.
        """

    @abstractmethod
    def captures(
        self,
        *,
        limit: int,
        principal_id: str,
        lifecycle: CaptureLifecycleSelector = CaptureLifecycleSelector.ACTIVE,
        after: tuple[datetime, str] | None = None,
    ) -> tuple[CaptureSummary, ...]:
        """One bounded page of the Principal's own captures, newest first.

        `lifecycle` (CRL-WP-03, CW-012) selects active (the default), archived
        or all roots, applied before the limit. `after` is the `(created_at,
        capture_id)` of the last capture of the page before, in the fixed order
        `created_at` descending, `capture_id` ascending.
        """

    @abstractmethod
    def search(self, request: CaptureSearchRequest, *, principal_id: str) -> CaptureSearchOutcome:
        """One bounded page of capture versions whose stored text matched.

        Exact at word granularity always, and at character granularity where
        the server reports the query as one contiguous run of text: the plane is
        indexed with the `simple` text-search configuration, which neither stems
        nor drops stop words, because `QC-AC-050` asks for *exact* original text
        to be searchable. Which queries get the character-granularity pass is
        decided by PostgreSQL and not by this contract, so a caller's quoting or
        punctuation never removes a capture the index matched. The cost —
        `meetings` does not find `meeting` — is a limitation the caller is told
        about rather than a property it has to discover.

        Independent of enrichment: the index is over
        `capture_versions.content`, which is written by the save, so a capture
        whose processing failed is searchable on the same terms as one whose
        processing succeeded.
        """

    @abstractmethod
    def reveal(self, subject_id: str, *, principal_id: str) -> Reveal | None:
        """The evidence behind one subject, or `None` when there is no subject.

        `None` is the *one* absence with three causes, exactly as `version` has:
        the subject does not exist, the subject belongs to another Principal, or
        the identifier is well formed and names nothing. A caller that could tell
        those apart could enumerate another Principal's records by asking, so it
        cannot.

        A subject kind this build cannot traverse is **not** `None`. It is a
        `Reveal` in the `unavailable` state naming
        `EvidenceGap.SUBJECT_KIND_NOT_COVERED`, because "we do not cover this
        plane" is a fact about this build and says nothing about whether the
        subject exists.
        """

    def accepts_work_evidence_reference(self, reference: str, *, principal_id: str) -> bool:
        """Whether ``reference`` is usable as Work origin/closure evidence.

        Implementations must answer from metadata only: a Principal-owned Quick
        Capture (``cap_...``), or an accepted, non-superseded assertion
        (``asrt_...``).  The operation deliberately exposes neither evidence
        content nor whether a differently-owned reference exists.

        An owned archived ``cap_...`` raises `CaptureWithdrawnError` (C-21).
        ``asrt_...`` stays class 3 and is not withdrawn by archive.
        """
        raise NotImplementedError

    def retained_publication_roots(
        self, principal_id: str, capture_ids: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Roots among `capture_ids` that are still active for publication.

        The default keeps every cited id. The SQL adapter shares the roots and
        omits archived ones (CRL-WP-03 C-18). A fake with no lifecycle store
        has nothing archived to drop.
        """
        del principal_id
        return tuple(dict.fromkeys(capture_ids))

    def lifecycle_states(
        self, principal_id: str, capture_ids: tuple[str, ...]
    ) -> Mapping[str, CaptureLifecycleState]:
        """Owned capture roots mapped to their current lifecycle state.

        The default is empty: a fake with no lifecycle store discloses nothing.
        Absent and foreign ids stay omitted, so a caller renders them as
        unavailable rather than active.
        """
        del principal_id, capture_ids
        return {}

    def evidence_lifecycle_states(
        self, principal_id: str, references: tuple[str, ...]
    ) -> Mapping[str, str]:
        """`active` or `archived` for owned `cap_` and owned `asrt_` references.

        The default is empty. Other prefixes are not capture provenance.
        """
        del principal_id, references
        return {}


@dataclass(frozen=True, slots=True)
class CaptureLifecycleJobResumption:
    """What a restore did to a root's withdrawn work (MR-C12)."""

    resumed: int
    still_paused: int


class CaptureLifecycleRepository(ABC):
    """The Capture root lifecycle plane (CRL-WP-03), inside one transaction.

    Every method takes the authenticated Principal (`prn_…`) and answers only
    within that partition: another Principal's root, event or receipt is the
    same answer as an absent one. Events and receipts are append-only; the port
    offers no update or delete for either.

    The use case calls these in one fixed order inside one unit of work: lock
    the root, look up the key, read the current lifecycle, then write the event,
    the receipt and the job effects (plan (h)).
    """

    @abstractmethod
    def lock_root(self, capture_id: str, *, principal_id: str) -> bool:
        """Take the root `FOR NO KEY UPDATE`; False for a foreign or absent root."""

    @abstractmethod
    def latest(self, capture_id: str, *, principal_id: str) -> CaptureLifecycleProjection:
        """The root's current lifecycle (active/0 when it has no event)."""

    @abstractmethod
    def latest_many(
        self, capture_ids: tuple[str, ...], *, principal_id: str
    ) -> Mapping[str, CaptureLifecycleProjection]:
        """The current lifecycle of each named root, read in one statement."""

    @abstractmethod
    def history(
        self, capture_id: str, *, principal_id: str, limit: int
    ) -> tuple[CaptureLifecycleEvent, ...]:
        """The root's most recent `limit` events, oldest first."""

    @abstractmethod
    def receipt(self, idempotency_key: str, *, principal_id: str) -> CaptureLifecycleReceipt | None:
        """The receipt this Principal's key is bound to, or `None`."""

    @abstractmethod
    def record_event(self, event: CaptureLifecycleEvent, *, principal_id: str) -> None:
        """Append one lifecycle event."""

    @abstractmethod
    def record_receipt(self, receipt: CaptureLifecycleReceipt, *, principal_id: str) -> None:
        """Append one receipt.

        Raises `domain.capture.lifecycle.CaptureLifecycleKeyConflictError` when
        the Principal's key is already bound to another request.
        """

    @abstractmethod
    def suspend_jobs(self, capture_id: str, *, principal_id: str) -> int:
        """Withdraw the root's unfinished work; returns how many rows paused."""

    @abstractmethod
    def resume_jobs(
        self,
        capture_id: str,
        *,
        principal_id: str,
        eligibility: Callable[[CaptureProcessingSubject], CaptureProcessingEligibility],
    ) -> CaptureLifecycleJobResumption:
        """Re-expose withdrawn work under then-current eligibility."""


@dataclass(frozen=True, slots=True)
class ReviewDecisionRequest:
    """Everything one review transition needs inside a single transaction.

    **Two shapes of correction, and they never travel together.**
    `corrected_value` is the capture and GoodNotes-region shape: those subjects
    have one normalized value, so a correction to one is one bounded string.
    `correction_patch` is the structured-target shape: semantic GoodNotes, Entity, and Relationship
    Memory proposals ask for mutations with *named arguments*, so a correction
    has to say which of them the reviewer changed, and it is routed and validated
    against that target command's schema by the plane that owns the subject before
    anything commits. Exactly one of the
    two accompanies `correct_and_accept` and neither accompanies anything else --
    which is what stops a widening of the Entity shape from quietly relaxing the
    bound the capture plane has always had on its one string.

    **`reason` explains a departure.** Section 13 states one for `reject`,
    `defer`, `mark_unresolved`, `escalate` and `invalidate`; it states none for
    `accept`, `correct_and_accept` or `reprocess`, and a reason attached to those
    would attribute a refusal to a decision nobody refused. So a reason is
    refused on the three and permitted on the five -- and *required* on
    `invalidate` and `escalate`, the two this package makes reachable and that
    therefore have no caller to regress. Requiring it on the other three would
    refuse every capture and GoodNotes reviewer that exists today, so the planes
    that can require it do: `EntityProposalReviewService` requires a reason on all
    five, because it is new and nothing calls it yet. That asymmetry is a
    fact about what already ships, and it is recorded here rather than hidden.
    """

    review_case_id: str
    expected_review_version: int
    disposition: Disposition
    principal_id: str
    correlation_id: str
    audit_id: str
    policy_version: str
    decided_at: datetime
    corrected_value: str | None = field(default=None, repr=False)
    correction_patch: CorrectionPatch | None = field(default=None, repr=False)
    reason: str | None = field(default=None, repr=False)
    semantic_corrected_payload: dict[str, object] | None = field(default=None, repr=False)
    semantic_corrected_result_sha256: str | None = field(default=None, repr=False)

    #: The dispositions section 13 gives a reason. `accept`,
    #: `correct_and_accept` and `reprocess` are deliberately absent.
    _REASONED: ClassVar[frozenset[Disposition]] = frozenset(
        {
            Disposition.REJECT,
            Disposition.DEFER,
            Disposition.MARK_UNRESOLVED,
            Disposition.ESCALATE,
            Disposition.INVALIDATE,
        }
    )

    #: The dispositions that cannot be recorded without one.
    _REQUIRES_REASON: ClassVar[frozenset[Disposition]] = frozenset(
        {Disposition.ESCALATE, Disposition.INVALIDATE}
    )

    def __post_init__(self) -> None:
        validate_identifier(self.review_case_id, IdKind.REVIEW_CASE)
        validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        validate_identifier(self.correlation_id, IdKind.CORRELATION)
        validate_identifier(self.audit_id, IdKind.AUDIT)
        validate_policy_version(self.policy_version)
        ensure_utc(self.decided_at)
        if type(self.expected_review_version) is not int or self.expected_review_version < 0:
            raise ValueError("the expected review version is a non-negative integer")
        if not isinstance(self.disposition, Disposition):
            raise ValueError("a review request names one disposition")
        self._check_correction()
        self._check_reason()

    def _check_correction(self) -> None:
        corrected = self.disposition is Disposition.CORRECT_AND_ACCEPT
        supplied = (self.corrected_value is not None) + (self.correction_patch is not None)
        if corrected is not (supplied == 1):
            raise ValueError("correct-and-accept carries exactly one correction, and only it")
        if self.correction_patch is not None and not isinstance(
            self.correction_patch, CorrectionPatch
        ):
            raise ValueError("a correction patch is a typed patch")
        if self.corrected_value is not None and (
            not self.corrected_value.strip()
            or len(self.corrected_value) > MAX_NORMALIZED_VALUE_CHARACTERS
        ):
            raise ValueError("a correction value is bounded and not blank")

    def _check_reason(self) -> None:
        if self.reason is None:
            if self.disposition in self._REQUIRES_REASON:
                raise ValueError("this disposition states the reason for it")
            return
        if self.disposition not in self._REASONED:
            raise ValueError("a reason explains a departure, and this disposition is not one")
        if not self.reason.strip() or len(self.reason) > REVIEW_REASON_LIMIT:
            raise ValueError("a reason is bounded and not blank")


class ReviewRepository(ABC):
    """Review cases, and the storage every decision on them needs.

    This said "the only port capable of canonical promotion", and for three of
    the four subject kinds on this surface it still is: a capture proposal, a
    GoodNotes region and a Relationship Memory candidate are each promoted inside
    `decide`, because everything their promotion does is SQL. An accepted Entity
    proposal is not. It is executed through the canonical Phase A mutation
    services, which live in the application layer, so the promotion `review.decide`
    performs for that subject reaches `EntitiesRepository` and never this port --
    which is what section 14's "do not duplicate mutation logic inside Review"
    asks for, and is why the sentence had to change rather than be repeated.
    """

    @abstractmethod
    def cases(
        self,
        *,
        limit: int,
        principal_id: str,
        subject_kind: ReviewSubjectKind | None = None,
        state: ProposalState | None = None,
        entity_id: str | None = None,
        after_opened_at: datetime | None = None,
        after_review_case_id: str | None = None,
    ) -> tuple[
        ReviewCase
        | GoodNotesReviewCase
        | GoodNotesSemanticReviewCase
        | RelationshipMemoryReviewCase
        | EntityProposalReviewCase,
        ...,
    ]:
        """One bounded page for this Principal, oldest case first.

        `principal_id` is the authenticated caller's identifier: the page is
        confined to that Principal's partition, and a case belonging to any
        other Principal is unreachable through this port (MU-AC-04).

        Four variants and one surface. A capture proposal, a GoodNotes region, a
        Relationship Memory candidate and an Entity proposal are decided by the
        same reviewer through the same capability; the union is what keeps that
        one surface from becoming four, and each variant carries only the subject
        facts its own decision needs.

        **The three filters narrow one page; they do not open a second listing.**
        `subject_kind` selects which planes are asked at all, `state` is the
        shared `ProposalState` every variant already presents, and `entity_id`
        selects the cases that are *about* one entity -- which only the two
        entity-bearing variants can answer, so a filtered page contains only
        those and a plane that cannot answer it contributes nothing rather than
        contributing everything. Every filter is applied where the rows are, so a
        narrowed page is still a full page of `limit` and not the remains of one.

        `after_opened_at` and `after_review_case_id` are one decoded keyset
        position and therefore either both present or both absent. The public
        opaque cursor never crosses this port; authority and filter binding are
        checked in the application layer before the position reaches storage.
        """

    @abstractmethod
    def decide(
        self, request: ReviewDecisionRequest, *, has_operator_authority: bool = False
    ) -> ReviewDecision | None:
        """Append a disposition; authority is authenticated server context."""

    # --- the Entity proposal plane's own case read and decision ledger -------
    #
    # Five methods rather than a `decide` branch, and the split is section 14's.
    # The other three subject kinds are decided *inside* this port, because
    # everything their decision does is SQL. An accepted Entity proposal is
    # executed through the canonical Phase A mutation services, which live in
    # the application layer and which infrastructure may not import -- so the
    # ordering of a decision belongs to `EntityProposalReviewService` and what
    # is left here is exactly the storage that service cannot reach any other
    # way. Non-abstract with a `NotImplementedError` default, on the terms
    # `EntitiesRepository` uses for the same reason: this port has
    # implementations outside the package.

    def entity_proposal_case(
        self, principal_id: str, review_case_id: str
    ) -> EntityProposalReviewCase | None:
        """The Entity proposal case `review_case_id` names, or `None`.

        `None` is also the answer for another Principal's case, which is what
        makes it indistinguishable from an identifier that names nothing.
        """
        raise NotImplementedError

    def entity_proposal_decisions(
        self, principal_id: str, review_case_id: str
    ) -> tuple[Disposition, ...]:
        """Every decision already appended to this case, in sequence order."""
        raise NotImplementedError

    def entity_proposal_decision(
        self, principal_id: str, decision_id: str
    ) -> EntityProposalReviewDecision | None:
        """One persisted Entity proposal decision, partitioned by Principal."""
        raise NotImplementedError

    def record_entity_proposal_decision(
        self, principal_id: str, decision: EntityProposalReviewDecision
    ) -> None:
        """Append one decision to an Entity proposal's case."""
        raise NotImplementedError

    def invalidate_entity_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        reason: str,
        decided_by: str,
        decided_at: datetime,
    ) -> bool:
        """Close an open proposal a reviewer invalidated, naming why, in one act.

        Distinct from `EntitiesRepository.invalidate_proposal`, which is the
        merge's writer and records no `decision_reason` because no reviewer
        decided anything. `False` when the proposal was decided in flight.
        """
        raise NotImplementedError

    def supersede_entity_proposal(
        self, principal_id: str, proposal_id: str, *, at: datetime
    ) -> bool:
        """Take an open proposal out of the open set, naming no successor yet.

        `False` when it was decided in flight: a stale reprocess creates nothing.
        Two statements rather than one because the successor pointer's foreign
        key cannot name a row that does not exist yet, and the successor cannot
        be inserted while the predecessor is still open-equivalent.
        """
        raise NotImplementedError

    def name_entity_proposal_successor(
        self, principal_id: str, proposal_id: str, *, successor_proposal_id: str
    ) -> None:
        """Point a superseded proposal at the successor that replaced it."""
        raise NotImplementedError


class SourceRepository(ABC):
    """The configured-source facts a capability needs, and no locator."""

    @abstractmethod
    def source(self, source_id: str) -> ConfiguredSource | None:
        """Return the configured source `source_id` names, or `None`.

        `None` rather than an exception because the caller's next act is to
        report `not_found`, and section 10 requires that answer to be
        indistinguishable from a denial.
        """

    @abstractmethod
    def source_of_object(self, source_object_id: str) -> str | None:
        """Return the `src_…` an object belongs to, or `None`.

        `sources.status` accepts an object as its subject, and the scope that
        request has to be authorized against is the object's source.
        """


class EnrollmentRepository(ABC):
    """Enrollments: the grants that authorize every read this system performs."""

    @abstractmethod
    def for_principal(self, principal_id: str) -> tuple[Enrollment, ...]:
        """Every enrollment held by `principal_id`.

        This is what the shared authorization path evaluates scope against, so
        the authorized set is a stored fact rather than something a caller
        supplies alongside its request.
        """

    @abstractmethod
    def accept(self, request: EnrollmentRequest) -> Acceptance:
        """Accept `request`, or return what its idempotency key is already bound to.

        Raises `domain.source.enrollment.EnrollmentConflictError` when the key
        is bound to a materially different normalized request.
        """

    @abstractmethod
    def record_scope(self, enrollment_id: str, source_object_ids: Iterable[str]) -> int:
        """Record the objects this enrollment authorizes, and return how many.

        Called once, inside the transaction that accepted the enrollment and
        only where that acceptance created it, so a retried request
        re-enumerates nothing. Idempotent by constraint rather than by
        convention: running the same enumeration twice records no second row.

        Raises `UnknownScopeError` when an identifier names no object of this
        enrollment's source, and `ValueError` for an empty set. Both roll the
        accepting transaction back, which is what makes "an enrollment that
        cannot be enumerated does not exist" structural: the alternative is an
        accepted grant with a zero denominator and queued work behind it.
        """


@dataclass(frozen=True, slots=True)
class Operation:
    """One unit of queued work: which grant it belongs to, and where it is.

    The enrollment travels with the state because `sources.status` has to
    authorize a request that names only an operation, and the scope such a
    request runs in is the enrollment's source. Returning both in one call keeps
    that from being two reads whose answers could disagree.
    """

    operation_id: str
    enrollment_id: str
    state: SourceStatusState

    def __post_init__(self) -> None:
        validate_identifier(self.operation_id, IdKind.OPERATION)
        validate_identifier(self.enrollment_id, IdKind.ENROLLMENT)


class OperationQueue(ABC):
    """The application's job plane, as the two operations a capability needs."""

    @abstractmethod
    def enqueue(self, enrollment_id: str) -> str:
        """Queue the work an accepted enrollment implies and return its `op_…`."""

    @abstractmethod
    def operation(self, operation_id: str, *, principal_id: str) -> Operation | None:
        """One of `principal_id`'s operations, or `None` when there is no such job.

        The Principal is a parameter rather than something the operation is
        trusted to carry, so a job queued under one Principal cannot be read
        through another — the same shape `KnowledgeRepository.read` takes for the
        grant. It is required and has no default: a default would make an
        unvisited call site read the whole plane again.

        `None` covers both "no such job" and "not yours", deliberately. Telling
        them apart would let a caller confirm an operation identifier it has no
        authority over.
        """


class KnowledgeRepository(ABC):
    """Coverage, outcomes, search, and the one read of a stored record."""

    @abstractmethod
    def coverage(
        self,
        enrollment_id: str,
        *,
        observed_at: datetime,
        queued: int = 0,
    ) -> CoverageCounts:
        """Coverage of `enrollment_id` at `observed_at`.

        There is no `eligible` parameter. The denominator is the enumerated
        object set the enrollment stores, so it is read beside the numerators
        rather than stated by a caller that would have had to measure it
        somewhere else. `queued` stays the caller's, because work in flight is a
        fact about the job plane and not about the scope.
        """

    @abstractmethod
    def corpus(self, principal_id: str, *, observed_at: datetime) -> CorpusCoverage:
        """Coverage of everything `principal_id` holds, composed from stated facts.

        **A Principal and not a scope, and that is the whole shape of it.** Every
        other method here takes an enrollment, because coverage "is for a stated
        enrollment/snapshot and never inferred globally". This one takes the
        Principal whose enrollments those are, and returns each enrollment's own
        stated coverage unmerged beside the territory none of them reaches. No
        source and no enrollment crosses this boundary, so there is no argument a
        caller could widen: the implementation partitions on
        `enrollments.principal_id` at the query.

        Not a second coverage definition. The per-enrollment members are the
        values `coverage` above returns, so a corpus answer and a status answer
        cannot disagree about one enrollment.
        """

    @abstractmethod
    def scope_beyond_enrollment(self, principal_id: str, *, enrollment_id: str) -> bool:
        """Whether `principal_id` holds scope that `enrollment_id` does not cover.

        **A boolean and not a count, and that is the contract rather than a
        simplification.** Its one caller is `knowledge.search`, which is
        authorized for the enrollment it names and for nothing else; a number
        here would tell that caller the size of a scope its request never
        authorized, which is the side channel the aggregate-limitation rule
        permits only for the scope actually in question. "There is scope outside
        this answer" is what a caller can act on, and it is all of it.

        This does not widen what a search may read. It is asked *beside* the
        search, answers about the enrollment set the acting Principal already
        holds, and reaches no row of any enrollment the search does not name.
        """

    @abstractmethod
    def limitations(self, enrollment_id: str) -> tuple[AggregateLimitation, ...]:
        """The aggregate limitations recorded at the enrollment's latest snapshot.

        Separate from `coverage` because the two ask different questions of the
        same rows: coverage counts every outcome recorded so far, while a
        limitation belongs to the single enumeration pass that observed it.
        """

    @abstractmethod
    def outcome_for_object(
        self, *, enrollment_id: str, source_object_id: str
    ) -> ExtractionStatus | None:
        """What happened to one object under one enrollment, or `None` for nothing yet."""

    @abstractmethod
    def search(self, request: SearchRequest, *, now: datetime) -> SearchOutcome:
        """Search one enrollment's extracted text and disclose what was searched."""

    @abstractmethod
    def read(self, knowledge_id: str, *, enrollment_id: str) -> KnowledgeRecord | None:
        """Return one stored record inside `enrollment_id`'s grant, or `None`.

        The grant is a parameter rather than something the record is trusted to
        carry, so a record written under one enrollment cannot be read through
        another.
        """


class AuditSink(ABC):
    """Where a redacted audit event goes.

    One method, and it takes an `AuditEvent` rather than fields, because that
    type has no place a payload could be put. The redaction is therefore a
    property of what crosses this boundary rather than of how it is called.
    """

    @abstractmethod
    def record(self, event: AuditEvent) -> None:
        """Persist one redacted audit event."""


class ContextRunRepository(ABC):
    """Insert-only persistence of a prepared-context disclosure.

    The record holds identifiers, digests, fingerprints, and policy versions.
    It does not hold the query, conversation_context, or excerpt text. There is
    no read method on this port yet: reconstruction of disclosed references is
    a later reader, and YAGNI keeps this to `record`.
    """

    @abstractmethod
    def record(self, run: ContextRunRecord) -> None:
        """Persist one context run and its items, filtered by `run.principal_id`."""


class PreferenceConflictError(Exception):
    """The same idempotency key was reused with a different preference payload."""


class CanvasWorkspaceConflictError(Exception):
    """The stored overlay version does not match the caller's expectation."""


@dataclass(frozen=True, slots=True)
class CanvasWorkspaceRecord:
    """One stored canvas overlay. Version is always >= 1; 0 is never persisted."""

    principal_id: str
    focus_entity_id: str | None
    scope_entity_id: str | None
    version: int
    positions: Mapping[str, Mapping[str, float]]
    created_at: datetime
    updated_at: datetime


class CanvasWorkspaceRepository(ABC):
    """Principal-partitioned product-owned canvas overlay (ADR-003).

    `principal_id` is a parameter on every method and is the authenticated
    caller's partition, never a caller-supplied field. Missing is `None`, not
    not-found: the get handler answers an empty overlay.
    """

    @abstractmethod
    def get(
        self,
        principal_id: str,
        focus_entity_id: str | None,
        scope_entity_id: str | None,
    ) -> CanvasWorkspaceRecord | None:
        """The overlay for this Principal and seed, or `None` when none is stored."""

    @abstractmethod
    def insert(self, record: CanvasWorkspaceRecord) -> CanvasWorkspaceRecord:
        """Create the first stored version. Unique-seed races raise conflict."""

    @abstractmethod
    def update(
        self, record: CanvasWorkspaceRecord, *, expected_version: int
    ) -> CanvasWorkspaceRecord:
        """Replace positions when `expected_version` still matches the stored row."""


class ContextPreferenceRepository(ABC):
    """Append-only preference events plus the current projection fold.

    Events are never deleted. Reversal appends an opposing event and updates
    the projection in the same transaction. Every method is principal-partitioned.
    """

    @abstractmethod
    def record(
        self,
        *,
        principal_id: str,
        action: str,
        target_id: str,
        idempotency_key: str,
        alias: str | None,
        source_id: str | None,
        correlation_id: str,
        request_id: str,
        audit_id: str | None,
        created_at: datetime,
    ) -> ContextPreferenceAdmission:
        """Append one event, fold the projection, or replay/conflict on the key."""

    @abstractmethod
    def current_for(self, principal_id: str) -> tuple[ContextPreferenceCurrent, ...]:
        """The acting Principal's current projection. Empty when none are set."""


class GoodNotesProposalConflictError(Exception):
    """The same idempotency key was reused with a different proposal body."""


@dataclass(frozen=True, slots=True)
class GoodNotesProposalAdmission:
    """One semantic proposal write: the stored receipt, and whether it was created."""

    proposal: GoodNotesSemanticProposal
    created: bool


class GoodNotesSemanticRepository(ABC):
    """Principal-bound GoodNotes page-version work and semantic proposal receipts.

    Work is a read of immutable page-version identity. Proposals are insert-only
    receipts. Neither writes canonical notes, occurrences, revisions, or
    run-note-changes. `principal_id` is a parameter on every method and is the
    authenticated caller's partition, never a caller-supplied field.
    """

    @abstractmethod
    def page_work(
        self, principal_id: str, run_id: str, page_version_id: str
    ) -> GoodNotesPageWork | None:
        """The page version belonging to `run_id` for this Principal, or `None`."""

    @abstractmethod
    def page_raster(
        self, principal_id: str, run_id: str, page_version_id: str
    ) -> GoodNotesPageRaster | None:
        """The pinned visual raster for this run and page version, or `None`.

        The page version must appear in this run's positions. Bytes are the
        admitted PNG, never a path.
        """

    @abstractmethod
    def submit_proposal(
        self,
        *,
        principal_id: str,
        run_id: str,
        page_version_id: str,
        content_sha256: str,
        schema_version: str,
        analyzer_name: str,
        analyzer_version: str,
        idempotency_key: str,
        request_fingerprint: str,
        payload_sha256: str,
        payload: dict[str, object],
        correlation_id: str,
        request_id: str,
        audit_id: str | None,
        created_at: datetime,
    ) -> GoodNotesProposalAdmission:
        """Insert one receipt, or replay/conflict on the Principal's idempotency key."""


class SourceProviders(ABC):
    """The lookup from a configured source's identity to its read-only adapter.

    Not a registry of provider *kinds* and not a plugin framework: the adapters
    are already constructed by the composition root, and this answers only "which
    one serves this `src_…`". A use case cannot construct an adapter, which is
    what keeps the choice of implementation in the one place allowed to make it.
    """

    @abstractmethod
    def for_source(self, source_id: str) -> SourceProvider | None:
        """The provider serving `source_id`, or `None` when none is configured."""


@dataclass(frozen=True, slots=True)
class WorkerPlaneStatus:
    """Content-free operational state for one Principal's worker plane."""

    plane: str
    state: str
    backlog: int
    dead_lettered: int
    last_heartbeat_at: datetime | None


class WorkerHealthRepository(ABC):
    """Worker liveness and backlog for the authenticated Principal only."""

    @abstractmethod
    def for_principal(self, principal_id: str) -> tuple[WorkerPlaneStatus, ...]:
        """Return both worker planes without identifiers or queued content."""


class AuthoringConflictError(Exception):
    """The same idempotency key was reused with a different payload."""


@dataclass(frozen=True, slots=True)
class AuthoringReceipt:
    """What a prior user-directed continuity write produced for one key."""

    capability: str
    object_id: str
    payload_digest: str


class ContinuityAuthoringRepository(ABC):
    """Idempotent user-directed Project, Situation, and Task writes."""

    @abstractmethod
    def recall(self, principal_id: str, idempotency_key: str) -> AuthoringReceipt | None:
        """The prior receipt for this key, or None if the key is unused."""

    @abstractmethod
    def reserve(
        self,
        *,
        principal_id: str,
        idempotency_key: str,
        capability: str,
        payload_digest: str,
        object_id: str,
    ) -> bool:
        """Claim the key before any continuity row is written.

        Returns True when this transaction now owns `object_id` for the key.
        Returns False when the key already exists with the same digest.
        Raises AuthoringConflictError when the key is bound to different content.
        """

    @abstractmethod
    def author_project(
        self,
        *,
        principal_id: str,
        project_id: str,
        name: str,
        description: str | None,
        aliases: tuple[str, ...] | None = None,
        project_number: str | None = None,
        sector: ProjectSector | None = None,
        type_: ProjectType | None = None,
        address: str | None = None,
        city: str | None = None,
        county: str | None = None,
        address_state: str | None = None,
        zip_: str | None = None,
        value: Decimal | None = None,
        scheduled_start: date | None = None,
        contract_start: date | None = None,
        actual_start: date | None = None,
        scheduled_finish: date | None = None,
        contract_finish: date | None = None,
        actual_finish: date | None = None,
    ) -> Project:
        """Create one Project under a key this transaction already reserved."""

    @abstractmethod
    def author_situation(
        self,
        *,
        principal_id: str,
        situation_id: str,
        title: str,
        description: str | None,
    ) -> Situation:
        """Open one Situation under a key this transaction already reserved."""

    @abstractmethod
    def author_task(
        self,
        *,
        principal_id: str,
        task_id: str,
        title: str,
        origin_evidence_ref: str,
        project_id: str | None = None,
        situation_id: str | None = None,
        due_at: datetime | None = None,
    ) -> tuple[Task, str]:
        """Create one accepted Task under a key this transaction already reserved.

        Returns the Task and the identifier of the OPENED lifecycle event that
        recorded it, which is the receipt its Record Event names (WP-RE-02).
        """


class GoodNotesPullRepositoryConflictError(Exception):
    """A durable claim or completion observed stale/concurrent state."""


class GoodNotesPullCompletionConflictError(Exception):
    """A completion identity was replayed with different result material."""


class GoodNotesSemanticReviewConflictError(Exception):
    """A semantic-review identity was replayed with a different decision."""


@dataclass(frozen=True, slots=True)
class GoodNotesPullWorkStateRecord:
    work: GoodNotesPageWork
    attempts: int = 0
    completed: bool = False
    latest_assignment: GoodNotesPullAssignmentRecord | None = None
    assigned_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class GoodNotesPullAssignmentRecord:
    assignment_id: str
    client_id: str
    context_id: str
    work: GoodNotesPageWork
    attempt: int


@dataclass(frozen=True, slots=True)
class GoodNotesPullCompletionMaterial:
    """Content-free proposal identity bound to one authenticated assignment."""

    assignment_id: str
    proposal_id: str
    run_id: str
    page_version_id: str
    content_sha256: str
    proposal_sha256: str
    result_sha256: str


@dataclass(frozen=True, slots=True)
class GoodNotesSemanticProposalMaterial:
    """Server-only immutable semantic proposal content for governed correction."""

    proposal_id: str
    run_id: str
    page_version_id: str
    content_sha256: str
    schema_version: str
    analyzer_name: str
    analyzer_version: str
    payload: dict[str, object] = field(repr=False)


class GoodNotesPullCompletionValue(Protocol):
    @property
    def assignment_id(self) -> str: ...

    @property
    def run_id(self) -> str: ...

    @property
    def page_version_id(self) -> str: ...

    @property
    def content_sha256(self) -> str: ...

    @property
    def result_sha256(self) -> str: ...

    @property
    def idempotency_key(self) -> str: ...


class GoodNotesPullCompletionAdmissionValue(Protocol):
    @property
    def completion(self) -> GoodNotesPullCompletionValue: ...

    @property
    def request_fingerprint(self) -> str: ...


@dataclass(frozen=True, slots=True)
class GoodNotesPullCompletionReceiptRecord:
    completion_id: str
    assignment_id: str
    idempotency_key: str
    request_fingerprint: str
    result_sha256: str
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class GoodNotesPullStatusRecord:
    pending: int
    assigned: int
    completed: int
    exhausted: int


@dataclass(frozen=True, slots=True)
class GoodNotesSemanticPromotionEvidenceRecord:
    """Persisted review evidence bound to one Principal and ingestion run."""

    principal_id: str
    run_id: str
    proposal_sha256: str
    disposition: Disposition
    corrected_payload: dict[str, object] | None = field(default=None, repr=False)
    result_sha256: str | None = None

    def is_bound_to(self, principal_id: str, run_id: str) -> bool:
        """Match the application evidence contract at the persistence boundary."""
        return self.principal_id == principal_id and self.run_id == run_id


@dataclass(frozen=True, slots=True)
class GoodNotesSemanticReviewDecisionRecord:
    decision_id: str
    principal_id: str
    run_id: str
    proposal_id: str
    proposal_sha256: str
    action: str
    request_fingerprint: str
    decided_at: datetime
    corrected_payload: dict[str, object] | None = field(default=None, repr=False)
    corrected_result_sha256: str | None = None
    sequence: int | None = None
    replayed: bool = False


# --- KLP-WP-03: the Knowledge Assertion plane ---------------------------------
#
# The read/create seam of `knowledge.knowledge_assertions`. Every method takes the
# authenticated Principal's partition as `principal_id` and, for reads, a
# server-derived `remote` flag (R6 section 5.2: `transport is REMOTE_CLIENT or
# capability_grants is not None`). A remote read excludes every `withheld_remote`
# assertion in SQL before LIMIT, so a remote page is never short and a withheld
# row never reaches a row, a count or a cursor.


class KnowledgeIdempotencyConflictError(PortError):
    """An explicit-create key is already bound to a different request digest."""


class KnowledgeConcurrentDuplicateError(PortError):
    """A concurrent create made this candidate a duplicate after its C2 reads.

    Raised under the C6 subject lock, before any assertion is written; the
    transaction rolls back whole, so no evidence, link, mutation or event row
    survives (KLP-AC-148). A retry replays the deterministic `duplicate_existing`.
    """


class KnowledgeEvidenceNotFoundError(PortError):
    """A cited capture or memory version is absent or another Principal's.

    One answer for both, so the refusal is no existence oracle.
    """


class KnowledgeCaptureWithdrawnError(PortError):
    """A cited capture root was archived after the C2 read (the C4c fence)."""


class KnowledgeSourceProfileUnboundError(PortError):
    """KLP-WP-04: the named source profile is not bound to this client (or absent).

    One answer for an absent, a foreign and another client's profile, raised
    before any write: no submission row can name a binding it does not own
    (FK `knowledge_submission_binds_profile_client_scope`).
    """


class KnowledgeTriggerNotFoundError(PortError):
    """KLP-WP-04: a cited trigger event is absent, foreign or withheld from the caller."""


class KnowledgeLedgerInvariantError(PortError):
    """KLP-WP-04: a Knowledge ledger trigger refused a write (SQLSTATE 23514 / 23001).

    The submission and checkpoint-request lifecycle triggers fire only when the
    server itself broke a ledger invariant (a second completion, a reserved row
    at COMMIT, a forbidden UPDATE/DELETE). Nothing a caller sends reaches them,
    so the public answer is `internal_error`, never a retry hint. The one
    (trigger function, SQLSTATE) table that maps to it is
    `infrastructure.persistence.knowledge_assertions.KNOWLEDGE_LEDGER_TRIGGERS`.
    """


class KnowledgeCheckpointKindMismatchError(PortError):
    """KLP-WP-04 slice B3: an advance names another kind than the stored checkpoint's.

    `checkpoint_kind` is immutable per checkpoint (trigger
    `knowledge_checkpoint_advances_only`) and the request ledger has no stored
    reason for it, so the advance is refused as an invalid request and the
    whole transaction -- its reservation included -- rolls back.
    """


class KnowledgeSubjectNotCanonicalError(PortError):
    """KLP-WP-04 slice C: a Review promotion names a subject that is no longer canonical.

    Re-checked under the C3 Entity mutation-scope lock: a merged-away (or
    otherwise inactive) subject Entity refuses the acceptance rather than
    creating a live fact on an identity the merge retired (R6 section 8.6,
    KLP-AC-036). Nothing is written.
    """


class KnowledgeSupersessionGuardError(PortError):
    """KLP-WP-04 (fix round 5 ruling): a Review promotion may not supersede the holder.

    The single-current holder found under C6 fails a Review supersession guard
    (`review_supersession_blockers`: a future-dated successor, or an
    effective_from ordering failure). Raised before the decision row, so the
    transaction (C1 reservation included) rolls back whole and the case stays
    open for a `correct_and_accept` with corrected bounds.

    `generic` is true when the caller is remote and the holder is
    `withheld_remote` for it: the answer must then name no field, so a remote
    caller cannot probe a holder it may not see (NB-R5-1).
    """

    def __init__(self, *, generic: bool) -> None:
        super().__init__("the single-current holder may not be superseded")
        self.generic = generic


@dataclass(frozen=True, slots=True)
class KnowledgeReviewCaseRow:
    """KLP-WP-04 slice C: one proposal-local Knowledge Review case (R6 section 10.1).

    `review_version` is the count of decisions (= max `decision_sequence`) and
    `latest_disposition` the disposition of the newest one. The factual fields
    (`value_type` .. `effective_to`) build a corrected candidate on the decide
    path and, since fix round 4 (Manager ruling on DEV-83), the read-only
    candidate of the `review.list` row: an authorized reviewer sees what it
    decides. `evidence_ref_ids` are the origin submission's cited `kaevd_`
    ids (never excerpt text); `current_*` is the live single_current holder of
    the same key, `None` when there is none -- or, for a remote caller, when the
    holder itself is `withheld_remote` (both fields together).
    """

    review_case_id: str
    proposal_id: str
    subject_kind: str
    subject_id: str
    predicate_code: str
    predicate_version: int
    review_requirement: str
    risk_class: str
    state: str
    classification: str
    opened_at: datetime
    review_version: int
    latest_disposition: str | None
    value_text: str | None = field(default=None, repr=False)
    value_datetime: datetime | None = field(default=None, repr=False)
    qualifier: Mapping[str, object] | None = field(default=None, repr=False)
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    value_type: str = "text"
    evidence_ref_ids: tuple[str, ...] = ()
    current_assertion_id: str | None = None
    current_value_text: str | None = field(default=None, repr=False)
    current_value_datetime: datetime | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class KnowledgeCorrectedCandidate:
    """KLP-WP-04 slice C: the server-built corrected fact of one correct_and_accept.

    Built by the application from the proposal and a validated correction
    patch (value branch, effective bounds, correctable qualifier fields only);
    the subject, predicate and owner are the proposal's and cannot be patched.
    """

    value_text: str | None = field(repr=False)
    value_datetime: datetime | None = field(repr=False)
    normalized_value_sha256: str
    qualifier: Mapping[str, object] | None = field(repr=False)
    effective_from: datetime | None
    effective_to: datetime | None
    assertion_fingerprint: str


@dataclass(frozen=True, slots=True)
class KnowledgeReviewDecisionRequest:
    """KLP-WP-04 slice C: one Knowledge `review.decide`, every authority field derived.

    `operator_authority_class`, `decision_channel` and `authenticated_client_id`
    come from `derive_knowledge_review_authority` and the authorization, never
    from the payload; `authenticated_client_id` is set for remote channels only
    (CHECK `knowledge_decision_channel_matches_authority`). `predicate` is the
    active head (a promotion inserts at the head version, trigger
    `knowledge_assertion_uses_active_predicate_head`).
    """

    review_case_id: str
    expected_review_version: int
    disposition: str
    reason: str | None = field(repr=False)
    correction_patch: Mapping[str, object] | None = field(repr=False)
    corrected: KnowledgeCorrectedCandidate | None
    operator_authority_class: str
    decision_channel: str
    authenticated_client_id: str | None
    correlation_id: str
    audit_id: str
    predicate: Any = None  # domain.knowledge_assertion.predicate.KnowledgePredicate
    #: R6's remote predicate for this caller (`REMOTE_CLIENT` or any grant
    #: ceiling); a guard refusal over a holder withheld from it is generic.
    remote: bool = False


@dataclass(frozen=True, slots=True)
class KnowledgeReviewDecisionResult:
    """KLP-WP-04 slice C: the one appended Knowledge decision and what it produced.

    Exactly what the existing seven `review.decide` result keys need:
    `decision_id` = `kadec_`, `assertion_id` = `kasr_` or `None`, `receipt_id`
    = the promoting `kamut_` mutation or `None`.
    """

    decision_id: str
    review_case_id: str
    sequence: int
    disposition: str
    proposal_state: str
    assertion_id: str | None = None
    receipt_id: str | None = None


@dataclass(frozen=True, slots=True)
class KnowledgeAssertionRow:
    """One stored assertion, as the plane's reads disclose it. No evidence text."""

    assertion_id: str
    subject_kind: str
    subject_id: str
    predicate_code: str
    predicate_version: int
    value_type: str
    value_text: str | None = field(repr=False)
    value_datetime: datetime | None
    qualifier: Mapping[str, object] | None
    effective_from: datetime | None
    effective_to: datetime | None
    epistemic_status: str
    classification: str
    lifecycle: str
    version: int
    supersedes_assertion_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class KnowledgeAssertionPage:
    """One keyset page, newest first; `has_more` says a further row exists."""

    rows: tuple[KnowledgeAssertionRow, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class KnowledgeMutationRow:
    """One append-only mutation receipt of an assertion."""

    mutation_id: str
    mutation_kind: str
    prior_version: int
    new_version: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class KnowledgeAssertionHistory:
    """An assertion, its mutation receipts and its visible supersession neighbours."""

    assertion: KnowledgeAssertionRow
    mutations: tuple[KnowledgeMutationRow, ...]
    predecessor_id: str | None
    successor_id: str | None


@dataclass(frozen=True, slots=True)
class KnowledgeEvidenceRow:
    """One evidence link of an assertion: identity, role and current state."""

    evidence_ref_id: str
    evidence_role: str
    identity_kind: str
    capture_id: str | None
    relationship_memory_id: str | None
    source_profile_id: str | None
    external_object_id: str | None
    external_version_id: str | None
    content_hash: str
    excerpt: str | None = field(repr=False)
    excerpt_sha256: str | None
    content_origin: str
    source_classification: str
    availability_state: str
    availability_revalidation_pending: bool


@dataclass(frozen=True, slots=True)
class KnowledgeContextAnnotation:
    """KLP-WP-06: what `context.prepare` must say about one assertion it cites.

    Flags and one derived class -- never evidence identity, text or any linked
    row's own class. `effective_classification` is the R6 section 5.2 effective class without
    the availability term (stored class, predecessor, every linked row, its
    cross-profile siblings and every Capture / Relationship Memory version);
    `evidence_unavailable` is the availability term (a linked external row
    availability-pending, `permission_lost` or `deleted`, or a cited Capture
    root archived); `counterevidence_linked` says a counterevidence link exists
    (the unresolved-counterevidence reading of KLP-AC-031).
    """

    assertion_id: str
    effective_classification: Classification
    evidence_unavailable: bool
    counterevidence_linked: bool


@dataclass(frozen=True, slots=True)
class KnowledgeAssertionReveal:
    """The provenance behind one assertion: its origin and its evidence links."""

    assertion: KnowledgeAssertionRow
    submission_id: str
    submission_origin: str
    evidence: tuple[KnowledgeEvidenceRow, ...]


@dataclass(frozen=True, slots=True)
class KnowledgeCreateEvidence:
    """One cited capture or memory version of an explicit create."""

    identity_kind: str
    content_hash: str
    role: str
    capture_id: str | None = None
    relationship_memory_id: str | None = None


@dataclass(frozen=True, slots=True)
class KnowledgeCreateRequest:
    """Everything the explicit-create transaction needs, derived by the application.

    The predicate head was read at C2 and is passed back so the transaction
    inserts against exactly the version whose structure the value was
    normalized under. `domain_owned` routes the submission to
    `domain_owned_no_intake` with no assertion.
    """

    idempotency_key: str
    authenticated_client_id: str | None
    request_digest: str
    subject_kind: str
    subject_id: str
    predicate_code: str
    predicate_version: int
    value_type: str
    cardinality: str
    temporal_semantics: str
    qualifier_rule: str
    allowed_entity_types: frozenset[str]
    canonical_owner: str
    classification_floor: Classification
    value_text: str | None = field(repr=False)
    value_datetime: datetime | None
    normalized_value_sha256: str
    qualifier: Mapping[str, object] | None
    effective_from: datetime | None
    effective_to: datetime | None
    assertion_fingerprint: str
    evidence: tuple[KnowledgeCreateEvidence, ...]
    domain_owned: bool


@dataclass(frozen=True, slots=True)
class KnowledgeSubmissionResult:
    """The stored public result of one submission plus the read-only current lifecycle.

    Identical on the fresh call and on every replay of the same key (R6 6.3):
    `current_lifecycle` is the one field read at response time, and it is
    `None` for a remote caller whenever the result assertion is now
    `withheld_remote` (KLP-WP-04 F2). The four trailing fields are autonomous
    submit's (KLP-WP-04); an explicit create never sets them.
    """

    submission_id: str
    outcome: str
    reason: str
    assertion_id: str | None
    assertion_version: int | None
    mutation_id: str | None
    canonical_owner: str | None
    current_lifecycle: str | None
    superseded_assertion_id: str | None = None
    proposal_id: str | None = None
    review_case_id: str | None = None
    routed_record_id: str | None = None


@dataclass(frozen=True, slots=True)
class KnowledgeSourceBinding:
    """KLP-WP-04: the immutable binding columns of one source profile (a C2 read).

    `disabled_at` is deliberately absent: it is mutable and re-read under the
    C4a lock inside the submit transaction.
    """

    source_profile_id: str
    authenticated_client_id: str
    scope_digest: str
    origin_system: str
    is_synthetic: bool


@dataclass(frozen=True, slots=True)
class KnowledgeSubmitEvidence:
    """KLP-WP-04: one cited evidence identity of an autonomous submit.

    External rows carry the *command's* source profile; `availability` is the
    availability the client reports for that object (`None`: no report).
    """

    identity_kind: str
    content_hash: str
    role: str
    capture_id: str | None = None
    relationship_memory_id: str | None = None
    source_profile_id: str | None = None
    external_object_id: str | None = None
    external_version_id: str | None = None
    excerpt: str | None = field(default=None, repr=False)
    excerpt_sha256: str | None = None
    availability: str | None = None

    @property
    def identity(self) -> tuple[str, ...]:
        """The canonical identity tuple (R6 6.2 / 5.1), content hash last."""
        if self.identity_kind == "external_object":
            return (
                self.identity_kind,
                str(self.source_profile_id),
                str(self.external_object_id),
                self.external_version_id or "",
                self.content_hash,
            )
        key = self.capture_id if self.identity_kind == "capture" else self.relationship_memory_id
        return (self.identity_kind, str(key), self.content_hash)


@dataclass(frozen=True, slots=True)
class KnowledgeSubmitRequest:
    """KLP-WP-04: everything one autonomous-submit transaction needs.

    Derived by the application from the command, the immutable predicate head
    (`predicate`, a `KnowledgePredicate`) and the C2 binding read; the request
    digest (R6 6.2) and fingerprint (6.5) are already computed.
    """

    authenticated_client_id: str
    source_profile_id: str
    scope_digest: str
    origin_system: str
    origin_is_synthetic: bool
    external_run_id: str
    external_candidate_id: str
    request_digest: str
    predicate: Any
    subject_kind: str
    subject_id: str
    value_text: str | None = field(repr=False)
    value_datetime: datetime | None
    normalized_value_sha256: str
    qualifier: Mapping[str, object] | None
    effective_from: datetime | None
    effective_to: datetime | None
    assertion_fingerprint: str
    owner_ref_kind: str | None
    owner_ref_id: str | None
    trigger_event_ids: tuple[str, ...]
    evidence: tuple[KnowledgeSubmitEvidence, ...]


@dataclass(frozen=True, slots=True)
class KnowledgeCheckpointRequest:
    """KLP-WP-04 slice B3: one checkpoint advance (R6 sections 6.1 and 7).

    The binding columns come from the C2 binding read (this client's profile),
    never from the caller; `idempotency_key` is the server-stamped payload hash
    remotely (DEV-03) and `request_digest` the DEV-48 object. The envelope and
    the key never render.
    """

    authenticated_client_id: str
    source_profile_id: str
    scope_digest: str
    expected_version: int
    external_run_id: str
    submitted_candidate_count: int
    checkpoint_kind: str
    private_envelope: str = field(repr=False)
    idempotency_key: str = field(repr=False)
    request_digest: str


@dataclass(frozen=True, slots=True)
class KnowledgeCheckpointResult:
    """KLP-WP-04 slice B3: the public answer to one checkpoint request.

    `private_envelope` is present only for a verified envelope answered to the
    bound client that owns it: an `advanced` result, a replay of the current
    version, or a `stale_expected_version` conflict (lost-response recovery,
    KLP-AC-145). `private_token_redacted` is true for a historical receipt
    whose token a later advance or a seal rotation redacted, and for every
    `envelope_unverifiable` conflict. Never rendered by `repr`.
    """

    checkpoint_request_id: str
    outcome: str
    reason: str
    checkpoint_id: str | None
    checkpoint_version: int | None
    checkpoint_kind: str | None
    private_envelope: str | None = field(repr=False)
    private_token_redacted: bool


class KnowledgeAssertionRepository(ABC):
    """The Knowledge Assertion plane, inside one transaction (KLP-WP-03)."""

    @abstractmethod
    def predicate_head(self, predicate_code: str) -> Any:  # noqa: ANN401 - KnowledgePredicate
        """The head version of `predicate_code`, or `None` when it is unregistered."""

    @abstractmethod
    def read_assertion(
        self, principal_id: str, assertion_id: str, *, remote: bool
    ) -> KnowledgeAssertionRow | None:
        """One assertion of this Principal, or `None` (absent, foreign or withheld)."""

    @abstractmethod
    def page(
        self,
        principal_id: str,
        *,
        remote: bool,
        subject_kind: str | None,
        subject_id: str | None,
        predicate_code: str | None,
        lifecycles: frozenset[str],
        query: str | None,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> KnowledgeAssertionPage:
        """One page, newest first, withheld rows excluded before LIMIT when remote."""

    @abstractmethod
    def history(
        self, principal_id: str, assertion_id: str, *, remote: bool
    ) -> KnowledgeAssertionHistory | None:
        """The assertion's receipts and neighbours, or `None` (absent, foreign, withheld)."""

    @abstractmethod
    def reveal(
        self, principal_id: str, assertion_id: str, *, remote: bool
    ) -> KnowledgeAssertionReveal | None:
        """The assertion's provenance, or `None` (absent, foreign, withheld)."""

    def context_annotations(
        self, principal_id: str, assertion_ids: Sequence[str]
    ) -> Mapping[str, KnowledgeContextAnnotation]:
        """KLP-WP-06: one annotation per named assertion of this Principal.

        Non-abstract with a refusal (the `event_provenance` precedent): narrow
        test doubles need not implement it, and a plane that cannot annotate is
        reported unavailable by the context provider rather than serving items
        whose limitation/contradiction codes would be omitted (KLP-AC-057).
        Foreign or unknown ids are absent from the answer.
        """
        raise NotImplementedError

    @abstractmethod
    def create(
        self,
        principal_id: str,
        request: KnowledgeCreateRequest,
        *,
        at: datetime,
        correlation_id: str,
        remote: bool = False,
    ) -> KnowledgeSubmissionResult:
        """Run one explicit create under the R6 section 8.1 lock order, or replay it.

        `remote` (KLP-WP-04 F2) masks a withheld result assertion's
        `current_lifecycle` in the answer; the stored result is unchanged.
        """

    @abstractmethod
    def replay_create(
        self, principal_id: str, idempotency_key: str, request_digest: str, *, remote: bool
    ) -> KnowledgeSubmissionResult | None:
        """KLP-WP-04 (N2): the stored result bound to this key, before any admission check.

        `None` when the key is unbound; `KnowledgeIdempotencyConflictError` when it
        is bound to another digest. Writes nothing.
        """

    @abstractmethod
    def source_binding(
        self, principal_id: str, source_profile_id: str, authenticated_client_id: str
    ) -> KnowledgeSourceBinding | None:
        """KLP-WP-04: the profile's immutable binding when it is this client's, else `None`."""

    @abstractmethod
    def replay_submission(
        self,
        principal_id: str,
        *,
        authenticated_client_id: str,
        source_profile_id: str,
        external_run_id: str,
        external_candidate_id: str,
        request_digest: str,
        remote: bool,
    ) -> KnowledgeSubmissionResult | None:
        """KLP-WP-04 (N2, R6 6.1): the stored result of this candidate identity, or `None`."""

    @abstractmethod
    def submit(
        self,
        principal_id: str,
        request: KnowledgeSubmitRequest,
        *,
        at: datetime,
        correlation_id: str,
        relationship_intelligence_composed: bool,
        relationship_memory_composed: bool,
    ) -> KnowledgeSubmissionResult:
        """KLP-WP-04: one autonomous submit under R6 sections 6, 8 and 9, or its replay."""

    @abstractmethod
    def replay_checkpoint(
        self,
        principal_id: str,
        *,
        authenticated_client_id: str,
        idempotency_key: str,
        request_digest: str,
        seal: Any,  # noqa: ANN401 - domain.knowledge_assertion.checkpoint.CheckpointSeal
    ) -> KnowledgeCheckpointResult | None:
        """KLP-WP-04 slice B3: the stored answer bound to this client's key, or `None`.

        `KnowledgeIdempotencyConflictError` when the key is bound to another
        digest. A stored envelope is verified under `seal` before it is
        returned; an unverifiable one answers `envelope_unverifiable`. Writes
        nothing.
        """

    @abstractmethod
    def checkpoint(
        self,
        principal_id: str,
        request: KnowledgeCheckpointRequest,
        *,
        at: datetime,
        seal: Any,  # noqa: ANN401 - domain.knowledge_assertion.checkpoint.CheckpointSeal
    ) -> KnowledgeCheckpointResult:
        """KLP-WP-04 slice B3: one checkpoint advance under R6 sections 6.1, 7 and 8.1."""

    @abstractmethod
    def review_cases(
        self,
        principal_id: str,
        *,
        remote: bool,
        state: str | None,
        entity_id: str | None,
        after_opened_at: datetime | None,
        after_review_case_id: str | None,
        limit: int,
    ) -> tuple[KnowledgeReviewCaseRow, ...]:
        """KLP-WP-04 slice C: the oldest `limit` Knowledge cases after the keyset.

        `remote` excludes every case whose proposal effective class (R6 5.3) is
        withheld *in the statement*, before LIMIT (KLP-AC-033/136).
        """

    @abstractmethod
    def review_case(
        self, principal_id: str, review_case_id: str, *, remote: bool
    ) -> KnowledgeReviewCaseRow | None:
        """KLP-WP-04 slice C: one case of this Principal, or `None` (absent, foreign, withheld)."""

    @abstractmethod
    def decide_review(
        self, principal_id: str, request: KnowledgeReviewDecisionRequest, *, at: datetime
    ) -> KnowledgeReviewDecisionResult:
        """KLP-WP-04 slice C: append one decision under the R6 section 8.1 lock order.

        Raises `ReviewNotFoundError`, `ReviewConflictError` (stale version,
        terminal proposal), `KnowledgeConcurrentDuplicateError` (an equal live
        fact under C6), `KnowledgeCaptureWithdrawnError` (C4c),
        `KnowledgeSubjectNotCanonicalError` (C3) or `TransactionConflictError`
        (the promoted subject-key set changed after it was computed; KLP-AC-153).
        """


class RecordEventStager(ABC):
    """The transaction-local Record Event buffer one unit of work owns (WP-RE-01).

    An emitter stages a draft on the APPLIED branch of a canonical write, inside
    the transaction that makes the write; nothing reaches the database until the
    unit of work that owns the buffer leaves its block normally, when the whole
    buffer is sequenced in one allocator batch and inserted in stage order as
    the last work before COMMIT. A block that raises discards the buffer with
    the transaction. There is deliberately no `flush` here: flushing belongs to
    the unit of work's exit and to nothing an application service can call.
    """

    @abstractmethod
    def stage(self, draft: RecordEventDraft) -> None:
        """Append `draft` to this transaction's buffer, in order."""

    @property
    @abstractmethod
    def pending_count(self) -> int:
        """How many drafts this transaction has staged and not yet flushed."""

    @abstractmethod
    def truncate(self, count: int) -> None:
        """Drop every draft staged after the first `count` (a SAVEPOINT rollback).

        A caller that rolls back part of the transaction to a savepoint also
        drops the drafts staged since, so no Record Event outlives its write.
        """


class RecordEventWriter(ABC):
    """The persistence half of a flush: allocate one batch, then insert it.

    Reached only from a unit of work's exit (and, in WP-RE-04, the one
    re-enrichment worker transaction), never from an application service.
    `allocate` takes the per-Principal sequence row lock and holds it to COMMIT;
    it is a row lock, never an advisory lock (G1-TX-008).
    """

    @abstractmethod
    def allocate(self, principal_id: str, count: int) -> int:
        """Reserve `count` contiguous sequence numbers and return the first."""

    @abstractmethod
    def insert(self, first_sequence_number: int, drafts: Sequence[RecordEventDraft]) -> None:
        """Insert `drafts` in order at `first_sequence_number` onward."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordEventFeedItem:
    """One committed Record Event as the feed reader returns it (WP-RE-06).

    Deliberately narrower than the stored row. There is no `principal_id` (the
    caller's own partition is the only one read), no `classification` and no
    `correlation_id` (package section 12), and **no `sequence_number`**: under
    OD-1 the order is the sequence but the number never leaves the reader, so a
    remote caller cannot count withheld events from gaps (G1-RD-001).

    RECR-1: `routing_family` and `routing_record_id` name the record a consumer
    rereads the event through when `record_id` is not a key of the family's
    reads (`domain.record_events.RECORD_EVENT_ROUTING`). The reader computes the
    id from the child row's current owner in the page statement; both are
    `None` for every other family, and for a routed event whose owner is gone
    or absent (an unresolved observation).
    """

    event_id: str
    record_family: RecordEventFamily
    record_id: str
    event_kind: RecordEventKind
    record_version: int
    changed_fields: tuple[str, ...]
    source_capability: str
    source_receipt_id: str | None
    actor_class: RecordEventActorClass
    authority: RecordEventAuthority | None
    occurred_at: datetime
    recorded_at: datetime
    causation_event_id: str | None
    routing_family: RecordEventFamily | None = None
    routing_record_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordEventPage:
    """One keyset page and the high watermark, computed by one statement.

    `rows` holds at most `limit + 1` items in sequence order (the extra one
    only says there is more). `high_watermark_event_id` names the effective
    visible event with the greatest sequence number at the same snapshot, or
    `None` when there is none.
    """

    rows: tuple[RecordEventFeedItem, ...]
    high_watermark_event_id: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordEventProvenanceSubmission:
    """KLP-WP-05: the `kasub_` submission a Knowledge event's mutation names.

    Exactly as stored. The application decides what of it a caller may see:
    `external_run_id` and `external_candidate_id` only for the client that
    supplied them, or a local caller (KLP-AC-143); `authenticated_client_id`
    and `root_authenticated_client_id` (the causal root's client) only feed the
    server-computed self-caused classification (KLP-AC-049) and are never
    returned themselves.
    """

    submission_id: str
    origin: str
    authenticated_client_id: str | None
    external_run_id: str | None
    external_candidate_id: str | None
    causal_depth: int | None
    causal_root_submission_id: str | None
    root_authenticated_client_id: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordEventProvenanceReview:
    """KLP-WP-05: the Review promotion behind a Knowledge event (KLP-AC-047).

    The proposal (`kaprp_`), its proposal-local review case (`rvw_`) and the
    accepting decision (`kadec_`), with the decision's stored
    `authenticated_client_id` and server-derived `decision_channel`.
    """

    proposal_id: str
    review_case_id: str
    decision_id: str
    authenticated_client_id: str | None
    decision_channel: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordEventProvenance:
    """KLP-WP-05: one visible Knowledge event's cross-run provenance.

    Event -> `kamut_` mutation -> `kasub_` submission (R6 section 9, the
    canonical join). `submission` is `None` for a server-maintenance mutation,
    which names none; `review` is `None` unless a Review decision wrote the
    mutation. `trigger_event_ids` are the submission's cited trigger events
    that the same feed visibility predicate admits for this caller, in id
    order; a withheld or invisible trigger is simply absent.
    """

    event_id: str
    record_family: RecordEventFamily
    record_id: str
    source_receipt_id: str
    mutation_kind: str
    actor_class: RecordEventActorClass
    submission: RecordEventProvenanceSubmission | None
    trigger_event_ids: tuple[str, ...]
    review: RecordEventProvenanceReview | None


class RecordEventReader(ABC):
    """The Record Event feed's read half (WP-RE-06, plan D-01).

    `page` is the page *and* the watermark behind one method and one SQL
    statement, so the two can never be read at two snapshots (G1-TX-004). Every
    method is scoped to `principal_id`, which the caller takes from the
    server-resolved authorization. With `include_restricted_memory` false (a
    remote caller), every predicate also withholds each `relationship_memory`
    event whose stored classification is `restricted_local` or whose memory's
    current version is (OD-8), and -- WP-RE-08, under the same flag (OD-W8-10)
    -- each `capture` event whose stored classification is `restricted_local`
    or whose capture's current version is, in SQL, so nothing withheld reaches a
    count, a truncation flag or a watermark.
    """

    @abstractmethod
    def page(
        self,
        *,
        principal_id: str,
        after_sequence: int,
        families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
        limit: int,
    ) -> RecordEventPage:
        """The first `limit + 1` effective events after `after_sequence`, and W."""

    @abstractmethod
    def resolve_position(self, *, principal_id: str, event_id: str) -> int | None:
        """The internal sequence position of the caller's own `event_id`, or `None`."""

    @abstractmethod
    def visible_event_ids(
        self,
        *,
        principal_id: str,
        event_ids: frozenset[str],
        families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
    ) -> frozenset[str]:
        """Which of `event_ids` the same visibility predicate as `page` admits."""

    def event_provenance(
        self,
        *,
        principal_id: str,
        event_id: str,
        event_families: frozenset[RecordEventFamily],
        trigger_families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
    ) -> RecordEventProvenance | None:
        """KLP-WP-05: the provenance of one Knowledge event, or `None`.

        `None` -- byte-identical for the caller -- when the event is absent,
        foreign, outside `event_families`, withheld by the same predicate as
        `page` (remotely: every R6 section 5.2 term), or names no mutation.
        Cited triggers are filtered by the same predicate over
        `trigger_families`. A refusing default rather than an abstract member,
        on the `UnitOfWork.record_event_reader` precedent: an in-memory double
        that never serves provenance need not carry it.
        """
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class PrepPlanRecord:
    """One version of a Meeting's research plan (PREPLOOP WP3)."""

    plan_id: str
    meeting_id: str
    version_number: int
    plan_rule: str
    content_sha256: str
    plan_document: Mapping[str, Any] = field(repr=False)
    refine_terms: tuple[str, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepRunRecord:
    """One stored prep run (PREPLOOP WP2); the platform and writer are server-derived."""

    run_id: str
    meeting_id: str
    prep_platform: str
    writer_ref: str
    plan_id: str | None
    plan_version: int | None
    item_rule: str
    render_rule: str
    content_sha256: str
    prep_version_id: str
    item_count: int
    created_at: datetime
    #: The SHA-256 of the brief the run sent (`prep_render_v2`), or `None`; the
    #: brief itself is the text of `prep_version_id`, not stored twice.
    brief_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class PrepItemRecord:
    """One item of a stored prep run, with its evidence refs as canonical objects."""

    item_id: str
    run_id: str
    ordinal: int
    kind: str
    title: str
    rationale: str
    expected_discussion: bool
    evidence: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class PrepExtractionRecord:
    """One ledger row: a record version's extraction under (model, prompt, extractor).

    `state` is `complete` (the items), `failed` (a counted attempt, retried) or
    `gave_up` (no further attempt under this key); `failure_reason` names the last
    failure and is `None` exactly when complete. `attempts` counts every attempt.
    """

    extraction_id: str
    meeting_id: str
    source: str
    source_version_id: str
    source_sha256: str
    model: str
    prompt_version: str
    runtime_version: str
    extractor_version: str
    items: tuple[Mapping[str, Any], ...] = field(repr=False)
    chunk_count: int
    bad_output_chunks: int
    unlocated_items: int
    truncated: bool
    created_at: datetime
    state: str = "complete"
    attempts: int = 1
    failure_reason: str | None = None
    #: When the row last changed; `None` means `created_at`.
    updated_at: datetime | None = None


class MeetingPrepRepository(ABC):
    """The prep plans, runs, items and extraction ledger rows (PREPLOOP WP2/WP3).

    Every statement is constrained to the named Principal's partition.
    """

    @abstractmethod
    def latest_plan(self, principal_id: str, meeting_id: str) -> PrepPlanRecord | None:
        """The newest plan version of the Meeting, or `None`."""

    @abstractmethod
    def read_plan(
        self, principal_id: str, plan_id: str, version_number: int | None = None
    ) -> PrepPlanRecord | None:
        """One plan version (the newest when `version_number` is `None`), or `None`."""

    @abstractmethod
    def insert_plan(self, principal_id: str, record: PrepPlanRecord) -> None:
        """Insert one plan version."""

    @abstractmethod
    def run_by_content(
        self, principal_id: str, meeting_id: str, content_sha256: str
    ) -> PrepRunRecord | None:
        """The run of the Meeting with this content digest, or `None`."""

    @abstractmethod
    def insert_run(
        self, principal_id: str, run: PrepRunRecord, items: Sequence[PrepItemRecord]
    ) -> None:
        """Insert one run and its items."""

    @abstractmethod
    def list_runs(
        self, principal_id: str, meeting_id: str, *, limit: int
    ) -> tuple[PrepRunRecord, ...]:
        """The Meeting's runs, newest first, at most `limit`."""

    @abstractmethod
    def list_items(self, principal_id: str, run_ids: Sequence[str]) -> tuple[PrepItemRecord, ...]:
        """The items of the named runs, by run then ordinal."""

    @abstractmethod
    def existing_records(
        self, principal_id: str, kind: str, record_ids: Sequence[str]
    ) -> frozenset[str]:
        """Which of `record_ids` name a record of evidence kind `kind` in this partition."""

    @abstractmethod
    def extractions(
        self,
        principal_id: str,
        versions: Sequence[tuple[str, str]],
        *,
        model: str,
        prompt_version: str,
        extractor_version: str,
    ) -> dict[tuple[str, str], PrepExtractionRecord]:
        """The ledger rows (any state) of `(source, source_version_id)` pairs under the key."""

    @abstractmethod
    def insert_extraction(self, principal_id: str, record: PrepExtractionRecord) -> bool:
        """Store a `complete` extraction, replacing a `failed` or `gave_up` row of its key.

        A `complete` row already held is kept; `True` when this call stored it.
        """

    @abstractmethod
    def record_extraction_failure(
        self, principal_id: str, record: PrepExtractionRecord, *, max_attempts: int
    ) -> str | None:
        """Count one failed attempt at `record`'s key; the row's resulting state.

        A new key starts at one attempt; a `failed` row gains one, becoming
        `gave_up` at `max_attempts`. A `complete` or `gave_up` row is left as it is
        (`None` is returned).
        """

    @abstractmethod
    def clear_gave_up_extractions(self, principal_id: str, *, before: datetime) -> int:
        """Delete this partition's `gave_up` ledger rows last changed before `before`.

        The records are then tried afresh, their attempts reset (D-1 cool-down);
        the number of rows cleared.
        """

    @abstractmethod
    def meeting_exists(self, principal_id: str, meeting_id: str) -> bool:
        """Whether the Meeting exists in this partition (one statement)."""

    @abstractmethod
    def meetings_starting(
        self, principal_id: str, *, start: datetime, until: datetime, limit: int
    ) -> tuple[str, ...]:
        """Meetings not cancelled that start in `[start, until)`, soonest first."""


@dataclass(frozen=True, slots=True)
class PrepReviewCandidate:
    """A record-ready, gradable prep run (PREPLOOP WP4).

    Its Meeting has a current transcript and its prep head is the prep the run
    wrote; the transcript fields are the current version's.
    """

    run_id: str
    meeting_id: str
    prep_platform: str
    item_count: int
    run_created_at: datetime
    meeting_title: str
    meeting_start_at: datetime
    transcript_id: str
    transcript_characters: int
    transcript_utterances: int


@dataclass(frozen=True, slots=True)
class PrepGradeRecord:
    """One stored grade of a run (PREPLOOP WP4); the writer and platform are server-derived."""

    grade_id: str
    run_id: str
    meeting_id: str
    grader_kind: str
    grader_platform: str | None
    writer_ref: str
    model: str | None
    runtime_version: str | None
    prompt_version: str
    transcript_id: str
    content_sha256: str
    verdicts: tuple[Mapping[str, Any], ...] = field(repr=False)
    unanticipated: tuple[Mapping[str, Any], ...] = field(repr=False)
    useful: int
    useful_reasons: tuple[str, ...] = field(repr=False)
    counts: Mapping[str, int]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepReviewLeaseRecord:
    """One reviewer lease (PREPLOOP WP4): `active`, `submitted` or `expired`."""

    lease_id: str
    run_id: str
    writer_ref: str
    platform: str
    state: str
    created_at: datetime
    expires_at: datetime
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PrepReviewRulingRecord:
    """The operator's ruling on a disputed run (PREPLOOP WP4)."""

    ruling_id: str
    run_id: str
    verdicts: tuple[Mapping[str, Any], ...]
    useful: int | None
    content_sha256: str
    ruled_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepGradingFailureRecord:
    """One counted local-grading failure at a ledger key (PREPLOOP WP4)."""

    failure_id: str
    run_id: str
    transcript_id: str
    model: str
    prompt_version: str
    failure_reason: str
    created_at: datetime
    attempts: int = 1
    gave_up: bool = False
    #: `over_budget` only: the judge calls the run needs (chunks x item groups).
    calls_needed: int | None = None


class PrepReviewRepository(ABC):
    """Grades, reviewer leases, rulings and grading failures (PREPLOOP WP4).

    Every statement is constrained to the named Principal's partition.
    """

    @abstractmethod
    def review_candidates(
        self,
        principal_id: str,
        *,
        run_ids: Sequence[str] | None = None,
        limit: int,
        gradable_only: bool = True,
        open_since: datetime | None = None,
        without_client_grade: bool = False,
        disputable: bool = False,
        reviewable_by: str | None = None,
        own_platform_reviewable: bool = False,
        ungraded_locally: tuple[str, str] | None = None,
    ) -> tuple[PrepReviewCandidate, ...]:
        """Record-ready runs (all, or of `run_ids`), oldest Meeting first.

        `gradable_only`: only runs whose prep is still the Meeting's current prep;
        `open_since`: only runs with no grade at or before it (not closed);
        `without_client_grade`: only runs no client has graded; `disputable`: only
        runs with both kinds of grade and no ruling; `reviewable_by` (a reviewer
        platform): only runs prepared on another reviewer platform (its own too when
        `own_platform_reviewable`: the owner allowed that platform to self-review);
        `ungraded_locally` (model, prompt version): only runs with neither a local
        grade nor a given-up failure under that key on the current transcript.
        Every filter is applied before the limit (B-3: nothing starves the window).
        """

    @abstractmethod
    def grades(self, principal_id: str, run_ids: Sequence[str]) -> tuple[PrepGradeRecord, ...]:
        """Every grade of the named runs, oldest first."""

    @abstractmethod
    def insert_grade(self, principal_id: str, record: PrepGradeRecord) -> bool:
        """Insert a grade; `False` (nothing stored) when its kind's UNIQUE already holds one."""

    @abstractmethod
    def expire_leases(self, principal_id: str, *, now: datetime) -> int:
        """Mark this partition's active leases expired at or before `now`; how many."""

    @abstractmethod
    def insert_lease(self, principal_id: str, record: PrepReviewLeaseRecord) -> bool:
        """Insert an active lease; `False` when the run or the writer already holds one."""

    @abstractmethod
    def active_leases(self, principal_id: str) -> tuple[PrepReviewLeaseRecord, ...]:
        """Every active lease of this partition (expired ones included until marked)."""

    @abstractmethod
    def read_lease(
        self, principal_id: str, lease_id: str, *, for_update: bool = False
    ) -> PrepReviewLeaseRecord | None:
        """One lease, locked `FOR UPDATE` when asked, or `None`."""

    @abstractmethod
    def end_lease(self, principal_id: str, lease_id: str, *, state: str, at: datetime) -> None:
        """Move an active lease to `submitted` or `expired`."""

    @abstractmethod
    def ruling(self, principal_id: str, run_id: str) -> PrepReviewRulingRecord | None:
        """The run's ruling, or `None`."""

    @abstractmethod
    def insert_ruling(self, principal_id: str, record: PrepReviewRulingRecord) -> bool:
        """Insert the run's ruling; `False` when it already has one."""

    @abstractmethod
    def grading_failures(
        self, principal_id: str, *, model: str, prompt_version: str
    ) -> dict[tuple[str, str], PrepGradingFailureRecord]:
        """The counted failures under (model, prompt), by (run id, transcript id)."""

    @abstractmethod
    def record_grading_failure(
        self, principal_id: str, record: PrepGradingFailureRecord, *, max_attempts: int
    ) -> bool:
        """Count one failure at the record's key; whether the key has now given up."""

    @abstractmethod
    def reopen_over_budget(
        self, principal_id: str, *, model: str, prompt_version: str, max_calls: int
    ) -> int:
        """Delete the `over_budget` failures under (model, prompt) that now fit; how many."""


class PrepLessonRowRefused(Exception):  # noqa: N818 - names the outcome, as `LocalModelBadOutput`
    """The database refused one lesson row (a CHECK); its savepoint was rolled back (D-1)."""

    def __init__(self, constraint: str | None) -> None:
        super().__init__(constraint or "refused")
        #: The refusing constraint's name (never a value), or `None` when unnamed.
        self.constraint = constraint


@dataclass(frozen=True, slots=True)
class PrepLessonApplication:
    """One run submitted against a plan version that applied a lesson (AC6.2, N-1)."""

    run_id: str
    #: When that plan version was created: a run counts toward auto-revert only
    #: in the activation period its plan version was created in.
    plan_created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepLessonRunRecord:
    """A graded, record-ready prep run with what scopes it (PREPLOOP WP5)."""

    run_id: str
    meeting_id: str
    meeting_title: str
    meeting_start_at: datetime
    meeting_series_id: str | None
    project_id: str | None
    project_number: str | None
    transcript_id: str
    plan_id: str | None
    plan_version: int | None
    prep_platform: str
    run_created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepGapSearchRecord:
    """One my-pa gap search of a settled run: subjects (no text) and finds (refs)."""

    search_id: str
    run_id: str
    meeting_id: str
    grades_key: str
    model: str
    subjects: tuple[Mapping[str, Any], ...] = field(repr=False)
    finds: tuple[Mapping[str, Any], ...] = field(repr=False)
    meeting_start_at: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepGapReportRecord:
    """One client's SharePoint gap report, stored as reported."""

    report_id: str
    run_id: str
    writer_ref: str
    platform: str
    content_sha256: str
    finds: tuple[Mapping[str, Any], ...] = field(repr=False)
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PrepLessonRecord:
    """One lesson's current state (`prep_lessons`)."""

    lesson_id: str
    identity_sha256: str
    scope: str
    scope_key: str
    kind: str
    payload: Mapping[str, Any]
    status: str
    #: The newest at most 50 grade ids (shown); `held_grade_ids` holds every one.
    grade_ids: tuple[str, ...]
    evidence: tuple[Mapping[str, Any], ...] = field(repr=False)
    confirmations: int
    revision: int
    created_at: datetime
    last_confirmed_at: datetime
    expires_at: datetime
    activated_at: datetime | None = None
    reverted_at: datetime | None = None
    ended_at: datetime | None = None
    end_reason: str | None = None
    #: Every grade id the lesson's evidence ever rested on (never truncated; N-5).
    held_grade_ids: tuple[str, ...] = field(default=(), repr=False)
    #: `held_grade_ids` when the lesson was last reverted (B-4), else `None`.
    reverted_grade_ids: tuple[str, ...] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class PrepLessonEventRecord:
    """One append-only lesson event."""

    event_id: str
    lesson_id: str
    event: str
    reason: str | None
    #: The event's facts (column `detail`). Not named `detail`: a port method of
    #: that name reaches a memory row, and the capability walk keys on names.
    facts: Mapping[str, Any]
    actor: str
    created_at: datetime


class ProjectDocumentMirrorRepository(ABC):
    """Mirror observation and binding lookup for project-document reads (PDI-PLAT-24).

    Narrow and internal: whether a project's libraries are mirrored onto a files
    workspace, one item's binding to its mirrored file, and the mirror's
    coverage. The NAS mirror registration, observations and bindings are
    WP-PDI-9's (`SqlProjectDocumentMirror`); a project without an enabled mirror
    root answers "not registered". It never opens, lists or reads a file:
    availability is decided from the reconciliation's recorded bindings, and
    bytes are reached only through the separately granted `files.download.begin`.
    """

    @abstractmethod
    def mirror_registered(self, principal_id: str, project_id: str) -> bool:
        """Whether a mirror is registered for this project of this Principal."""

    @abstractmethod
    def mirror_binding(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> ProjectDocumentMirrorBinding | None:
        """The item's last observed binding to a mirrored file, if any."""

    @abstractmethod
    def mirror_coverage(
        self, principal_id: str, project_id: str
    ) -> ProjectDocumentMirrorCoverage | None:
        """Counts by binding status and the last sync observation, if registered."""


class ProjectDocumentClassificationRepository(ABC):
    """Native document classification lookup for project-document reads (WP-PDI-11).

    Narrow and internal: the eligible native classification of one item's exact
    current version (a `verified` binding at the current eTag, the bound bytes
    still observed, the current extractor profile and classifier version, built
    from the extraction's current input), and legacy/native coverage of the
    project's current files. It never reads a legacy ENRICHMENT row as native and
    never writes. Values outside the read contract stay native and are only
    referenced.
    """

    @abstractmethod
    def current_classification(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> ProjectDocumentNativeClassification | None:
        """The item's eligible native record, if any."""

    @abstractmethod
    def classification_coverage(
        self, principal_id: str, project_id: str
    ) -> ProjectDocumentClassificationCoverage | None:
        """Legacy, native and overlapping coverage of the current files (`None`: not built)."""


class ProjectDocumentRegisterRepository(ABC):
    """My PA's own document register and corpus search (WP-NIX-2), read only.

    Over the observed files of an owned project's enabled roots, SharePoint and
    native alike, with the newest extraction and classification of each
    observed version. Nothing here writes.
    """

    @abstractmethod
    def owns_project(self, principal_id: str, project_id: str) -> bool: ...

    @abstractmethod
    def project_roots(self, principal_id: str, project_id: str) -> Sequence[Any]: ...

    @abstractmethod
    def method_inputs(
        self, principal_id: str, project_id: str
    ) -> Sequence[tuple[str, str, str | None, str | None, str | None, str | None]]: ...

    @abstractmethod
    def register_rows(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        after: tuple[str, str] | None,
        limit: int,
        files: Sequence[tuple[str, str]] | None = None,
    ) -> Sequence[RegisterRow]: ...

    @abstractmethod
    def native_search(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: str,
        drive_id: str | None,
        path_prefix: str | None,
        offset: int,
        limit: int,
    ) -> Sequence[NativeHit]: ...

    # EIX-2: the enrichment of those files (`domain.project_documents.enrichment_reads`).
    # A job is named within the project by (sha256, extractor id, extractor version)
    # under the current enricher version. EIX-1b: `kinds` (when given) are the only
    # fact kinds served (the serving gates); `None` serves every kind.

    @abstractmethod
    def top_facts(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str, str]],
        per_key: int,
        *,
        kinds: Sequence[str] | None = None,
    ) -> Mapping[tuple[str, str, str], Sequence[ServedFact]]: ...

    @abstractmethod
    def facts_mentioning(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str, str]],
        terms: Sequence[str],
        limit: int,
        *,
        kinds: Sequence[str] | None = None,
    ) -> Mapping[tuple[str, str, str], Sequence[ServedFact]]: ...

    @abstractmethod
    def fact_candidates(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        kind: str | None,
        date_from: date | None,
        date_to: date | None,
        required: Sequence[Sequence[str]],
        limit: int,
        kinds: Sequence[str] | None = None,
        extractor_ids: Sequence[str] | None = None,
    ) -> Sequence[FactCandidate]: ...

    @abstractmethod
    def enrichment_generation(self, principal_id: str, project_id: str) -> str: ...

    @abstractmethod
    def document_facts(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        *,
        after: int | None,
        limit: int,
        kinds: Sequence[str] | None = None,
    ) -> Sequence[ServedFact]: ...

    @abstractmethod
    def conflicting_facts(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        *,
        kinds: Sequence[str] | None = None,
    ) -> Sequence[ServedFact]: ...

    @abstractmethod
    def document_notes(
        self, principal_id: str, project_id: str, key: tuple[str, str, str]
    ) -> Sequence[NotesRecord]: ...

    @abstractmethod
    def passage_locators(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        ordinals: Sequence[int],
    ) -> Mapping[int, str]: ...


class ProjectDocumentRelationRepository(ABC):
    """Document families and typed relations for project-document reads (WP-PDI-5).

    Narrow and internal, read only: the stored relation and membership pages on
    the scoped item keys, and the facts the reads' query-time guard re-checks on
    every page (each endpoint's current exact version, withholding, current
    captured content, byte digest evidence, a native record's current version in
    this very project, the project's known parties). Rows are derived and
    rebuildable; nothing here writes.
    """

    @abstractmethod
    def relation_state(
        self, principal_id: str, project_id: str
    ) -> ProjectDocumentRelationState | None:
        """The project's derivation state, `None` before any pass."""

    def current_totals(self, principal_id: str, project_id: str) -> tuple[int, int] | None:
        """How many current versions and native records in scope the project has
        (WP-PDI-24: a sweep's totals); `None` when the repository cannot count."""
        return None

    @abstractmethod
    def relation_page(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        *,
        direction: str,
        relation_types: Sequence[str] | None,
        stored_statuses: Sequence[str],
        target_kinds: Sequence[str],
        content: bool,
        after: tuple[int, int, str] | None,
        limit: int,
    ) -> list[tuple[int, int, ProjectDocumentRelation]]:
        """Rows naming the item, `(rank, 100 - confidence percent, row)`, in that order."""

    @abstractmethod
    def family_ids_of_item(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, content: bool
    ) -> list[str]:
        """Every family any version of the item was placed in, through a member the
        caller may see (`content`: passage-based memberships readable)."""

    @abstractmethod
    def family_keys(
        self, principal_id: str, project_id: str, family_ids: Sequence[str], *, content: bool
    ) -> dict[str, tuple[str, str]]:
        """Each family's key `(kind, value)`, from members the caller may see only: a
        family with none is absent, exactly as an unknown id is."""

    @abstractmethod
    def member_page(
        self,
        principal_id: str,
        project_id: str,
        family_ids: Sequence[str],
        *,
        statuses: Sequence[str],
        content: bool,
        after: tuple[str, int, str, str, str] | None,
        limit: int,
    ) -> list[tuple[int, ProjectDocumentFamilyMember]]:
        """Membership rows `(rank, row)` in `(family, rank, drive, item, eTag)` order."""

    @abstractmethod
    def current_versions(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], ProjectDocumentCurrentVersion]:
        """The current exact version of each named item the guard still serves."""

    @abstractmethod
    def withheld_items(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        """The named items that are withheld, or unknown to this project."""

    @abstractmethod
    def content_versions(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str, str]]:
        """`(drive, item, eTag)` whose captured content is current."""

    @abstractmethod
    def digest_holds(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str, str, str]]
    ) -> set[tuple[str, str, str, str]]:
        """The `(drive, item, eTag, sha256)` still evidenced now."""

    @abstractmethod
    def native_versions(
        self,
        principal_id: str,
        project_id: str,
        kind: ProjectDocumentEndpointKind,
        record_ids: Sequence[str],
    ) -> dict[str, str]:
        """Each named record still current in this project, with its version."""

    @abstractmethod
    def known_party_ids(self, principal_id: str, project_id: str) -> set[str]:
        """The project's known party entity ids now."""


class CitationLookupRepository(ABC):
    """The values one record kind's citation shows, read in bulk (WP-CITE).

    Read only, in the caller's own partition. An id that is not the caller's or
    does not exist is absent from the answer; nothing distinguishes the two.
    """

    @abstractmethod
    def values(
        self, principal_id: str, kind: IdKind, record_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, object]]:
        """Each found id of `kind` and the citation format's field values."""


class ProjectDocumentReadRepository(ABC):
    """WP-PDI-3: the admitted Project Document Intelligence catalog, read only.

    Every statement is constrained to the named Principal's partition and the
    named project (`knowledge.project_document_*` rows carry both), so a bare
    drive or item id of another project or Principal never matches. Current
    reads re-apply the query-time guards of the internal reads (active INDEX
    head, exact eTag, `current` presence, no withholding, enabled kind).
    The status methods are the internal `project_status` read's own.
    """

    # --- the internal status read (`application.project_documents.project_status`) ---

    # --- WP-PDI-17: what a pinned benchmark run holds still ---

    def served_state(self, principal_id: str, project_id: str) -> dict[str, str]:
        """Digests of the state every read consults, beyond the publication heads.

        `presence`: each item's presence and every producer withholding (an
        operator withhold changes it, with no new admission). `served`: the current
        item and content projections a rebuild or rejoin rewrites in place.
        `semantic`: the semantic state's identity and counts and the project's
        stored chunk keys, read without a model. `relations`: the derived relation
        and family rows and their rules and input digest. Each is `<rows>:<md5>`;
        a pass that changes nothing leaves every one unchanged. Not abstract: a
        repository that cannot compute them refuses (`NotImplementedError`), so a
        pinned run never proceeds unpinned.
        """
        raise NotImplementedError("served_state")

    # --- WP-PDI-14: the association layer's reads (the one policy point's inputs) ---

    @abstractmethod
    def association_heads(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str]] | None,
    ) -> list[ProjectDocumentAssociation]:
        """The live chain heads that can apply to `keys` (`None`: every key).

        This project's item and version records for those keys, the Principal's
        records of *other* projects that list this project in `other_projects`
        for those keys, and every path rule of this project. Proposals and
        revocations are included; `domain.project_documents.association.resolve`
        ignores them.
        """
        raise NotImplementedError

    @abstractmethod
    def item_paths(
        self, principal_id: str, project_id: str, keys: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        """The current INDEX tree path of each key that is current (guarded)."""
        raise NotImplementedError

    @abstractmethod
    def current_item_versions(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str]] | None = None,
    ) -> list[tuple[str, str, str, str]]:
        """Every current item `(drive, item, eTag, tree path)` (guarded; status only),
        or only those of `keys` (WP-PDI-16, N6)."""
        raise NotImplementedError

    @abstractmethod
    def current_item_count(self, principal_id: str, project_id: str) -> int:
        """WP-PDI-16 (N6): how many current items the guard serves."""
        raise NotImplementedError

    @abstractmethod
    def version_paths(
        self, principal_id: str, project_id: str, refs: Sequence[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], str]:
        """WP-PDI-16 (N3): each `(drive, item, eTag)` version's own tree path."""
        raise NotImplementedError

    @abstractmethod
    def opening_texts(
        self, principal_id: str, project_id: str, version_keys: Sequence[str], chars: int
    ) -> dict[str, str]:
        """WP-PDI-16 cc1: each version's first passage (lowest ordinal), at most
        `chars` characters, by version key."""
        raise NotImplementedError

    @abstractmethod
    def folder_siblings(
        self,
        principal_id: str,
        project_id: str,
        families: Sequence[tuple[str, str, str]],
        limit: int,
        after: Mapping[tuple[str, str], str] | None = None,
    ) -> list[tuple[str, str, str, str, str]]:
        """WP-PDI-16: current guarded files directly in each `(drive, folder)` whose
        name carries the key's family lead (`revisions.family_lead`):
        `(drive, item, eTag, name, tree path)`, at most `limit` per folder in item
        order after `after[(drive, folder)]`; a folder that fills `limit` is
        paged by the caller."""
        raise NotImplementedError

    @abstractmethod
    def owns_project(self, principal_id: str, project_id: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    def registration(
        self, principal_id: str, project_id: str
    ) -> ProjectDocumentRegistration | None:
        raise NotImplementedError

    @abstractmethod
    def kind_states(
        self, principal_id: str, project_id: str
    ) -> dict[ProjectDocumentKind, ProjectDocumentKindState]:
        raise NotImplementedError

    @abstractmethod
    def head(
        self, principal_id: str, project_id: str, kind: ProjectDocumentKind
    ) -> ProjectDocumentHead | None:
        raise NotImplementedError

    @abstractmethod
    def admission_by_id(
        self, principal_id: str, project_id: str, admission_id: str
    ) -> ProjectDocumentAdmissionRecord | None:
        raise NotImplementedError

    @abstractmethod
    def coverage(
        self,
        principal_id: str,
        project_id: str,
        *,
        index_id: str,
        enrichment_id: str,
        current_join: bool,
    ) -> ProjectDocumentCoverage:
        raise NotImplementedError

    @abstractmethod
    def current_count(self, principal_id: str, project_id: str) -> int:
        raise NotImplementedError

    @abstractmethod
    def presence_counts(self, principal_id: str, project_id: str) -> dict[str, int]:
        raise NotImplementedError

    @abstractmethod
    def content_status(self, principal_id: str, project_id: str) -> ProjectDocumentContentStatus:
        raise NotImplementedError

    # --- the reads ---------------------------------------------------------------

    @abstractmethod
    def admission_of_publication(
        self, principal_id: str, project_id: str, kind: ProjectDocumentKind, publication_id: str
    ) -> ProjectDocumentAdmissionRecord | None:
        """An admitted generation of the kind by its publication id, or `None`."""
        raise NotImplementedError

    @abstractmethod
    def previous_admission_id(
        self, principal_id: str, project_id: str, kind: ProjectDocumentKind
    ) -> str | None:
        """The head's previous active admission of the kind (the default diff baseline)."""
        raise NotImplementedError

    @abstractmethod
    def ranked_items(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: ProjectDocumentQuery,
        filters: ProjectDocumentItemFilters,
        after: tuple[int, str, str] | None,
        limit: int,
    ) -> list[ProjectDocumentItemHit]:
        """Current files matching `query` and `filters`, by score then drive and item."""
        raise NotImplementedError

    @abstractmethod
    def ranked_passages(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: ProjectDocumentQuery,
        drive_id: str | None,
        item_id: str | None,
        historical: bool,
        after: tuple[int, str, str, str, int] | None,
        limit: int,
    ) -> list[ProjectDocumentPassageHit]:
        """Captured passages matching `query`: current selected variants, or with
        `historical` only valid objects no longer current, never withheld."""
        raise NotImplementedError

    @abstractmethod
    def semantic_candidates(
        self,
        principal_id: str,
        project_id: str,
        *,
        query_vector: Sequence[float],
        model: str,
        drive_id: str | None,
        item_id: str | None,
        prefer: ProjectDocumentQuery,
        must_match: ProjectDocumentQuery | None,
        exclude: ProjectDocumentQuery | None = None,
        candidate_limit: int,
        keep: int,
    ) -> tuple[list[ProjectDocumentSemanticPassage], bool]:
        """WP-PDI-4: the `keep` guarded current passages closest to `query_vector`
        (best chunk each, digest-checked) and whether the candidate bound cut."""
        raise NotImplementedError

    @abstractmethod
    def semantic_coverage(
        self, principal_id: str, project_id: str, *, model: str
    ) -> ProjectDocumentSemanticCoverage:
        """WP-PDI-4: current eligible passages and those indexed under `model` (live)."""
        raise NotImplementedError

    @abstractmethod
    def semantic_state(
        self, principal_id: str, project_id: str
    ) -> ProjectDocumentSemanticState | None:
        """WP-PDI-4: the project's stored semantic index state, if any."""
        raise NotImplementedError

    def consumer_health(
        self, principal_id: str, project_id: str
    ) -> ProjectDocumentConsumerHealth | None:
        """WP-PDI-7: the project's extraction, classification and writer state (counts).

        `None` when this repository cannot read it: the status then says
        `unavailable` instead of inventing a readiness.
        """
        return None

    @abstractmethod
    def item_record(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> ProjectDocumentItemRecord | None:
        raise NotImplementedError

    @abstractmethod
    def current_item(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> ProjectDocumentItemHit | None:
        """The item's row of the current metadata projection (score 0), or `None`."""
        raise NotImplementedError

    @abstractmethod
    def item_history(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, limit: int
    ) -> list[ProjectDocumentHistoryRow]:
        """The newest `limit` distinct versions (change points), newest first."""
        raise NotImplementedError

    @abstractmethod
    def item_version(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, source_etag: str
    ) -> ProjectDocumentHistoryRow | None:
        """The newest admitted observation of the item at `source_etag` (unwindowed)."""
        raise NotImplementedError

    @abstractmethod
    def item_variants(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> list[ProjectDocumentVariantRow]:
        """The item's valid content objects, current variants first."""
        raise NotImplementedError

    @abstractmethod
    def located_passages(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        *,
        version_key: str | None,
        locators: Sequence[str],
    ) -> list[ProjectDocumentPassage]:
        """The named passages of the selected current variant (`version_key` `None`),
        of a current variant by its key (current labels), or of one valid,
        unwithheld historical object of this item. Nothing while CONTENT is disabled."""
        raise NotImplementedError

    @abstractmethod
    def generation_items(
        self,
        principal_id: str,
        project_id: str,
        admission_id: str,
        keys: Sequence[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], ProjectDocumentObservedItem]:
        """One INDEX admission's observations (only `keys` when given), by (drive, item)."""
        raise NotImplementedError

    @abstractmethod
    def admission_before(
        self, principal_id: str, project_id: str, kind: ProjectDocumentKind, admission_id: str
    ) -> str | None:
        """The activated admission of `kind` observed immediately before `admission_id`."""
        raise NotImplementedError

    @abstractmethod
    def changed_item_keys(
        self,
        principal_id: str,
        project_id: str,
        from_admission_id: str,
        to_admission_id: str,
        *,
        drive_id: str | None,
        library: str | None,
        modified_from: str | None,
        modified_to: str | None,
        at_or_after: tuple[str, str] | None,
        limit: int,
    ) -> list[tuple[str, str]]:
        """At most `limit` unwithheld candidate changed keys, (drive, item) ordered."""
        raise NotImplementedError

    @abstractmethod
    def change_counts(
        self,
        principal_id: str,
        project_id: str,
        from_admission_id: str,
        to_admission_id: str,
        *,
        drive_id: str | None,
        library: str | None,
        modified_from: str | None,
        modified_to: str | None,
        keys: Sequence[tuple[str, str]] | None = None,
    ) -> dict[str, int]:
        """Diff event counts per kind under the same filters, aggregated in the store
        (WP-PDI-16, R4: only over `keys` when given)."""
        raise NotImplementedError

    @abstractmethod
    def library_coverage(
        self, principal_id: str, project_id: str
    ) -> list[ProjectDocumentLibraryCoverage]:
        raise NotImplementedError


class ProjectDocumentAssociationRepository(ProjectDocumentReadRepository):
    """WP-PDI-14: the append-only association records, for the operator CLI.

    Extends the read repository, so the CLI's status and proposals read the
    catalog through the same guarded reads. Every statement is constrained to
    the named Principal's partition and the named subject project. Nothing is
    ever updated or deleted.
    """

    @abstractmethod
    def lock_associations(self, principal_id: str, project_id: str) -> None:
        """Serialize writers of one project's chains for this transaction."""
        raise NotImplementedError

    @abstractmethod
    def append_association(self, principal_id: str, record: ProjectDocumentAssociation) -> None:
        raise NotImplementedError

    @abstractmethod
    def slot_head(
        self, principal_id: str, project_id: str, slot: str
    ) -> ProjectDocumentAssociation | None:
        raise NotImplementedError

    @abstractmethod
    def association_records(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None = None,
        item_id: str | None = None,
    ) -> list[ProjectDocumentAssociation]:
        """Every record of the project (or of one item), oldest first."""
        raise NotImplementedError

    @abstractmethod
    def project_markers(self, principal_id: str) -> list[ProjectDocumentMarkers]:
        """Each of the Principal's projects' name, aliases, number and address."""
        raise NotImplementedError

    @abstractmethod
    def proposal_inputs(
        self,
        principal_id: str,
        project_id: str,
        *,
        after: tuple[str, str] | None,
        limit: int,
        passages_per_item: int,
    ) -> list[ProjectDocumentProposalInput]:
        """Current items in key order after `after`, each with its first passages."""
        raise NotImplementedError

    def current_item_passages(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, limit: int
    ) -> list[ProjectDocumentPassage]:
        """WP-PDI-18: one current item's selected passages, in order (guarded).

        Not abstract: a store that cannot read them refuses (`propagate` then
        measures nothing)."""
        raise NotImplementedError


class EntityLinkReadRepository(ABC):
    """WP-ELR-2a: the derived source entity links of one entity, read only.

    Every statement is constrained to the named Principal's partition and to
    `kinds`, the source kinds the caller is admitted to (an empty `kinds` reads
    nothing). `withhold_remote` leaves out every link to a Knowledge Assertion
    that is `withheld_remote` (R6 section 5.2), as the semantic search does for
    a remote caller.
    """

    @abstractmethod
    def subject(self, principal_id: str, entity_id: str) -> EntityLinkSubject | None:
        """The entity as the directory holds it, or `None` when the Principal owns none."""
        raise NotImplementedError

    @abstractmethod
    def link_counts(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
    ) -> tuple[tuple[str, str, int], ...]:
        """`(source_kind, role, links)` for every pair with at least one link."""
        raise NotImplementedError

    @abstractmethod
    def link_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
        after: LinkPosition | None,
        limit: int,
        label_kinds: frozenset[str],
        label_chars: int,
    ) -> tuple[EntityLinkRow, ...]:
        """At most `limit` links after `after` in `LinkPosition`'s order, each with a
        label (at most `label_chars`) only when its kind is in `label_kinds`."""
        raise NotImplementedError


class PrepLessonRepository(ABC):
    """Gap searches, gap reports, lessons and lesson events (PREPLOOP WP5/WP6).

    Every statement is constrained to the named Principal's partition.
    """

    @abstractmethod
    def lesson_runs(
        self,
        principal_id: str,
        *,
        run_ids: Sequence[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        meeting_series_id: str | None = None,
        limit: int,
    ) -> tuple[PrepLessonRunRecord, ...]:
        """Record-ready runs with at least one grade, newest Meeting first.

        `meeting_series_id` filters in the query, before `limit` (N-10).
        """
        raise NotImplementedError

    @abstractmethod
    def runs_with_grading_failures(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> frozenset[str]:
        """The runs any `prep_grading_failures` row names (they yield no evidence)."""
        raise NotImplementedError

    @abstractmethod
    def rulings(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> dict[str, PrepReviewRulingRecord]:
        """The operator rulings of the runs, by run."""
        raise NotImplementedError

    @abstractmethod
    def gap_searches(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> tuple[PrepGapSearchRecord, ...]:
        raise NotImplementedError

    @abstractmethod
    def insert_gap_search(self, principal_id: str, record: PrepGapSearchRecord) -> bool:
        """`True` when stored; a search under the same key already held stores nothing."""
        raise NotImplementedError

    @abstractmethod
    def gap_reports(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> tuple[PrepGapReportRecord, ...]:
        raise NotImplementedError

    @abstractmethod
    def insert_gap_report(self, principal_id: str, record: PrepGapReportRecord) -> bool:
        """`True` when stored; the same content for the run already held stores nothing."""
        raise NotImplementedError

    @abstractmethod
    def lessons(
        self,
        principal_id: str,
        *,
        scopes: Sequence[tuple[str, str]] | None = None,
        statuses: Sequence[str] | None = None,
        identities: Sequence[str] | None = None,
        lesson_ids: Sequence[str] | None = None,
        limit: int,
    ) -> tuple[PrepLessonRecord, ...]:
        """Lessons matching every filter given, oldest first."""
        raise NotImplementedError

    @abstractmethod
    def insert_lesson(self, principal_id: str, record: PrepLessonRecord) -> bool:
        """`True` when stored; a live lesson of the same identity already held stores nothing.

        Inside its own savepoint: a row the database refuses (a CHECK) raises
        `PrepLessonRowRefused` and leaves the caller's transaction usable (D-1).
        """
        raise NotImplementedError

    @abstractmethod
    def update_lesson(
        self, principal_id: str, record: PrepLessonRecord, *, expected_revision: int
    ) -> bool:
        """Write the mutable fields when the row is still at `expected_revision`.

        Inside its own savepoint, as `insert_lesson`: a refused row raises
        `PrepLessonRowRefused` and the caller's transaction stays usable.
        """
        raise NotImplementedError

    @abstractmethod
    def insert_lesson_event(self, principal_id: str, record: PrepLessonEventRecord) -> None:
        raise NotImplementedError

    @abstractmethod
    def lesson_events(
        self, principal_id: str, lesson_ids: Sequence[str], *, before: datetime | None = None
    ) -> tuple[PrepLessonEventRecord, ...]:
        raise NotImplementedError

    @abstractmethod
    def vetoed_identities(
        self, principal_id: str, *, before: datetime
    ) -> dict[str, frozenset[str]]:
        """Identities vetoed before `before`, with the grade ids each vetoed lesson held."""
        raise NotImplementedError

    @abstractmethod
    def applied_runs(
        self, principal_id: str, *, limit: int
    ) -> dict[str, tuple[PrepLessonApplication, ...]]:
        """Lesson id -> the runs submitted against a plan version that applied it (AC6.2),
        each with that plan version's creation time (N-1: the activation it belongs to)."""
        raise NotImplementedError


class PrepWriteRepository(Protocol):
    """The rows and locks of the dispatcher's prep write, in its own transaction (MPI-DDEP 07)."""

    def hold_register(self, wait_ms: int) -> None:
        """Until this transaction ends, nobody can change what a register's version is made of."""
        ...

    def register(
        self, principal_id: str, meeting_id: str, project_id: str | None
    ) -> RegisterReading: ...

    def lock_job(self, principal_id: str, job_id: str) -> PrepJob | None: ...

    def now(self) -> datetime:
        """The database's own clock."""
        ...

    def lay(self, principal_id: str, order: PrepWriteOrder) -> bool: ...

    def order(self, principal_id: str, job_id: str, attempt: int) -> PrepWriteOrder | None: ...

    def receipt(self, principal_id: str, job_id: str, attempt: int) -> PrepWriteReceipt | None: ...

    def receipt_of(
        self, principal_id: str, meeting_id: str, version: int
    ) -> PrepWriteReceipt | None: ...

    def insert_receipt(self, principal_id: str, receipt: PrepWriteReceipt) -> None: ...

    def reading(self, principal_id: str, request_id: str, sha256: str) -> bytes | None:
        """A judgement of the reader that still counts and is the last one of its request."""
        ...

    def judged(self, principal_id: str, request_id: str, sha256s: Sequence[str]) -> bool:
        """Whether each of these judgements of the request still counts."""
        ...

    def keep_basis(self, principal_id: str, meeting_id: str, basis: bytes) -> None:
        """What the refresh of this first prep is compared with, in place of an older one."""
        ...


class UnitOfWork(ABC):
    """One transaction, and the repositories that run inside it.

    Leaving the block normally commits; leaving it by exception rolls back. That
    is the whole of the transaction contract, and it is what makes the enrollment
    rule of `module-boundaries.md` section 10 — enrollment, queued work, and
    audit committed together or not at all — a property of the structure rather
    than of the order a use case happens to call things in.
    """

    @abstractmethod
    def __enter__(self) -> UnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    def record_events(self) -> RecordEventStager:
        """This transaction's Record Event buffer (WP-RE-01).

        A refusing default rather than an abstract member, on the precedent of
        `reenrichment` above: an in-memory double or evaluation harness that
        never commits a canonical change need not carry a buffer. The refusal
        is fail-closed -- an emitter that stages against a unit of work without
        a buffer raises inside the transaction, so the canonical change rolls
        back with it rather than committing with no event. Every SQL unit of
        work overrides this, and nothing may catch the refusal to skip staging.
        """
        raise NotImplementedError

    @property
    def meeting_prep(self) -> MeetingPrepRepository:
        """The prep plans, runs, items and extraction ledger (PREPLOOP WP2/WP3).

        A refusing default rather than an abstract member, on the
        `record_events` precedent: a double that never serves prep need not
        carry it. Every SQL unit of work overrides this.
        """
        raise NotImplementedError

    @property
    def prep_writes(self) -> PrepWriteRepository:
        """What the dispatcher's prep write checks and stores (MPI-DDEP 07).

        A refusing default, on the `meeting_prep` precedent; every SQL unit of
        work overrides it.
        """
        raise NotImplementedError

    @property
    def prep_reviews(self) -> PrepReviewRepository:
        """Grades, leases, rulings and grading failures (PREPLOOP WP4).

        A refusing default, on the `meeting_prep` precedent; every SQL unit of
        work overrides it.
        """
        raise NotImplementedError

    @property
    def prep_lessons(self) -> PrepLessonRepository:
        """Gap searches, gap reports, lessons and lesson events (PREPLOOP WP5/WP6).

        A refusing default, on the `prep_reviews` precedent; every SQL unit of
        work overrides it.
        """
        raise NotImplementedError

    @property
    def entity_links(self) -> EntityLinkReadRepository:
        """One entity's derived source links, read only (WP-ELR-2a).

        A refusing default, on the `prep_lessons` precedent; every SQL unit of
        work overrides it.
        """
        raise NotImplementedError

    @property
    def project_documents(self) -> ProjectDocumentReadRepository:
        """The admitted project-document catalog, read only (WP-PDI-3).

        A refusing default, on the `prep_lessons` precedent; every SQL unit of
        work overrides it.
        """
        raise NotImplementedError

    @property
    def citations(self) -> CitationLookupRepository:
        """The values record citations show, read only (WP-CITE).

        A refusing default, on the `project_documents` precedent; every SQL unit
        of work overrides it. A double without it serves responses uncited.
        """
        raise NotImplementedError

    @property
    def project_document_mirror(self) -> ProjectDocumentMirrorRepository:
        """Mirror observation and binding lookup (PDI-PLAT-24, WP-PDI-3).

        A refusing default, on the `project_documents` precedent; every unit of
        work overrides it (with the not-registered mirror until WP-PDI-9).
        """
        raise NotImplementedError

    @property
    def project_document_classifications(self) -> ProjectDocumentClassificationRepository:
        """Native document classification lookup (WP-PDI-11), read only.

        A refusing default, on the `project_document_mirror` precedent; every
        unit of work overrides it.
        """
        raise NotImplementedError

    @property
    def project_document_register(self) -> ProjectDocumentRegisterRepository:
        """My PA's own register and corpus search (WP-NIX-2), read only.

        A refusing default, on the `project_document_mirror` precedent; the SQL
        unit of work overrides it.
        """
        raise NotImplementedError

    @property
    def project_document_relations(self) -> ProjectDocumentRelationRepository:
        """Document families and typed relations (WP-PDI-5), read only.

        A refusing default, on the `project_document_mirror` precedent; a unit of
        work without it serves family and related reads as not built.
        """
        raise NotImplementedError

    @property
    def record_event_reader(self) -> RecordEventReader:
        """The Record Event feed reader, inside this transaction (WP-RE-06).

        A refusing default for the reason `record_events` above has one: a
        double that never serves the feed need not carry a reader. The SQL unit
        of work overrides it.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def providers(self) -> SourceProviders:
        """The source providers, inside this transaction.

        Inside, for the reason the four repositories are: a provider resolves an
        `obj_…` against `knowledge.source_objects`, so it has to read the same
        rows under the same snapshot as the coverage reported beside its result,
        and identifiers it issues have to roll back with the work that issued
        them. A provider holding its own connection while a use case holds a work
        connection is the pool cycle `bootstrap.gateway` derives, and it would
        form at exactly five concurrent requests.

        This is a *removal* of a constructor dependency rather than a new
        contract: `ApplicationService` was handed a `SourceProviders` at
        construction and no longer is. It satisfies
        `module-boundaries.md` section 5.2's rule that contracts exist only for a
        current use case because there are four current callers — `sources.list`,
        `sources.metadata`, `sources.fetch`, and the enumeration inside
        `sources.enroll`.
        """

    @property
    @abstractmethod
    def sources(self) -> SourceRepository:
        """Configured sources, inside this transaction."""

    @property
    @abstractmethod
    def enrollments(self) -> EnrollmentRepository:
        """Enrollments, inside this transaction."""

    @property
    @abstractmethod
    def operations(self) -> OperationQueue:
        """The job plane, inside this transaction."""

    @property
    @abstractmethod
    def knowledge(self) -> KnowledgeRepository:
        """Coverage and stored records, inside this transaction."""

    @property
    @abstractmethod
    def captures(self) -> CaptureRepository:
        """The capture plane, inside this transaction.

        Inside, and that is the whole of the durable-first guarantee: the capture,
        its version, its receipt, its submission, and its queued processing job
        are written on the connection this unit of work owns, so a failure
        anywhere in the request leaves none of them.
        """

    @property
    @abstractmethod
    def reviews(self) -> ReviewRepository:
        """The review and promotion plane, inside this transaction."""

    @property
    def reenrichment(self) -> ReenrichmentWorkRepository:
        """Relationship re-enrichment work in this transaction."""
        raise NotImplementedError

    @property
    def write_requests(self) -> WriteRequestRepository:
        """Server-bound proposal and Review replay ledger in this transaction."""
        raise NotImplementedError

    @property
    def capture_lifecycle(self) -> CaptureLifecycleRepository:
        """The Capture root lifecycle plane in this transaction (CRL-WP-03).

        Not abstract, for the reason `reenrichment` is not: only the SQL unit
        of work and the test fake serve it, and every other implementation
        refuses rather than silently answering.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def situations(self) -> SituationRepository:
        """The Situation plane, inside this transaction.

        Reached by `continuity.situations` (WP-11). Inside for the reason every
        other repository is: the listing has to read the same rows under the same
        snapshot as the disclosure reported beside it.
        """

    @property
    @abstractmethod
    def projects(self) -> ProjectRepository:
        """The Project plane, inside this transaction. Reached by `continuity.projects`."""

    @property
    @abstractmethod
    def pulse(self) -> PulseRepository:
        """The Pulse plane, inside this transaction. Reached by `continuity.pulse`.

        The derivation runs four `SELECT`s and has to see one consistent picture
        of the Principal's accepted continuity; four reads across four
        transactions could rank a commitment that a fifth statement had already
        closed.
        """

    @property
    def continuity_read(self) -> ContinuityReadRepository:
        """Complete accepted continuity read model, inside this transaction.

        Older test doubles intentionally implement only the narrower WP-11 ports;
        the canonical PostgreSQL composition overrides this property. A caller
        must treat the absence as an unavailable optional projection, never as
        an empty authoritative result.
        """
        raise NotImplementedError

    @property
    def continuity_authoring(self) -> ContinuityAuthoringRepository:
        """User-directed continuity writes and their idempotency receipts.

        Optional on older test doubles. Production and the FAST world implement
        it; a caller that meets this default must treat authoring as unsupported.
        """
        raise NotImplementedError

    @property
    def worker_health(self) -> WorkerHealthRepository:
        """Content-free worker readiness inside this transaction.

        Kept optional for older test doubles. Production composition overrides
        it; a caller that meets this default must report health as unavailable,
        never healthy.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def managed_documents(self) -> ManagedDocumentRepository:
        """The managed-document rows, inside this transaction (WP-28).

        **WP-27 deliberately kept this off the unit of work and WP-28 puts it
        on, so the reversal is argued rather than quietly made.** WP-27's reason
        was reach: the managed write plane would sit on the same object every
        read capability already holds. What changed is that the plane now has a
        capability seat, so it is reached the same way every other plane is —
        through `ApplicationService.invoke`, behind `authorize`, inside the one
        transaction a request owns — and a handler that had to open a *second*
        transaction to write a document would put the rows outside the
        transaction whose rollback is what makes a failed request leave nothing.
        Reach is bounded by dispatch, not by which object holds the property:
        `_HANDLERS` gives each capability exactly one handler, and only the
        `documents.` handlers name this.

        **The byte store is still not here, and that is `AGENTS.md` section 4's
        actual line.** It separates source providers from managed-document
        *stores*; this is a repository over `knowledge.managed_documents` and its
        four sibling tables, which is PostgreSQL like every other repository
        above. The store — the thing that writes bytes to a filesystem — is
        composed once at the composition root and handed to `ApplicationService`,
        so a process with no configured managed root has no store, and the
        capabilities it serves are not published at all.

        `principal_id` remains a parameter on every method of the port and is
        the authenticated caller's partition, never a caller-supplied field.
        """

    @property
    def general_reports(self) -> GeneralReportRepository:
        """The general report plane, inside this transaction (Reports Modernization WP02).

        Not abstract, for the reason `capture_lifecycle` is not: only the SQL
        unit of work serves it, and every other implementation refuses rather
        than silently answering.
        """
        raise NotImplementedError

    @property
    def report_transfers(self) -> ReportTransferRepository:
        """The transfer sessions and their chunk ledger, inside this transaction (WP06 B3).

        Not abstract, for the reason `general_reports` is not: the SQL unit of
        work serves it, and every other implementation refuses.
        """
        raise NotImplementedError

    @property
    def file_workspace(self) -> FileWorkspaceRepository:
        """The files workspace rows, inside this transaction (files-workspace WP5).

        Not abstract, for the reason `report_transfers` is not: the SQL unit of
        work serves it, and every other implementation refuses.
        """
        raise NotImplementedError

    @property
    def file_publications(self) -> FilePublicationRepository:
        """The bulk publication ledger, inside this transaction (BWFP WP2; unregistered).

        Not abstract, for the reason `file_workspace` is not.
        """
        raise NotImplementedError

    @property
    def report_notebooks(self) -> ReportNotebookRepository:
        """The daily report notebook ledger, inside this transaction; not abstract, as below."""
        raise NotImplementedError

    @property
    def meeting_notebooks(self) -> MeetingNotebookRepository:
        """The meeting notebook reads and ledger, inside this transaction (WP-RMNB).

        Not abstract, for the reason `file_workspace` is not: the SQL unit of
        work serves it, and every other implementation refuses.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def tasks(self) -> TaskManagementRepository:
        """The task-management rows, inside this transaction (WP-TM-02/03).

        Placed here for the same reason `managed_documents` is: WP-TM-02 gave
        the plane a capability seat of its own for mutation, and WP-TM-03 gives
        it four more for reading, so it is reached the way every other plane
        with a seat is — through `ApplicationService.invoke`, behind
        `authorize`, inside the one transaction a request owns. A handler that
        opened a second transaction to read or write a task would put the rows
        outside the transaction whose rollback is what makes a failed request
        leave nothing.

        `TaskManagementRepository` is the one ABC for both directions: WP-TM-02
        defined the locking write-side methods on it, and WP-TM-03 adds the
        four non-locking read methods alongside them, rather than splitting a
        read-only ABC off. A `list_tasks` or `search` call has no single row to
        lock in the first place — each answers with a page, not a row a
        subsequent write in the same request will touch — so the distinction
        that matters is per-method, not per-object.

        `principal_id` remains a parameter on every method of the port and is
        the authenticated caller's partition, never a caller-supplied field.
        """

    @property
    @abstractmethod
    def commitments(self) -> CommitmentManagementRepository:
        """The commitment-management rows, inside this transaction (WP-TM-05).

        Placed here for the same reason `tasks` is: WP-TM-05 gives the plane
        capability seats for read and write, so it is reached through
        `ApplicationService.invoke`, behind `authorize`, inside the one
        transaction a request owns.

        `principal_id` remains a parameter on every method of the port and is
        the authenticated caller's partition, never a caller-supplied field.
        """

    @property
    @abstractmethod
    def entities(self) -> EntitiesRepository:
        """The generalized entity rows, inside this transaction (WP-RI-02).

        Placed here for the same reason every other plane with capability seats
        is: WP-RI-02 gives the relationship-intelligence plane read and write
        seats, so it is reached through `ApplicationService.invoke`, behind
        `authorize`, inside the one transaction a request owns.

        `principal_id` remains a parameter on every method of the port and is
        the authenticated caller's partition, never a caller-supplied field.
        """

    @property
    @abstractmethod
    def meetings(self) -> MeetingRepository:
        """The Meeting records rows, inside this transaction (WP-MTG-02).

        On the general unit of work rather than a Meeting-specific one: a
        Meeting write reserves its request, locks its parent, writes its
        children, history and note, and completes its request in the one
        transaction `ApplicationService.invoke` already owns, so any failure
        rolls every one of those rows back together.

        `principal_id` remains a parameter on every method of the port and is
        the authenticated caller's partition, never a caller-supplied field.
        """

    @property
    @abstractmethod
    def ingestion(self) -> IngestionRepository:
        """The ingestion lifecycle rows, inside this transaction (communications WP3a).

        On the general unit of work so a snapshot's lifecycle rows and the
        consumer's rows (`communications`) commit or roll back together: one
        snapshot, one transaction (contract section 10).
        """

    @property
    @abstractmethod
    def communications(self) -> CommunicationsRepository:
        """The communications rows, inside this transaction (communications WP3a)."""

    @property
    @abstractmethod
    def meeting_sync(self) -> MeetingSyncRepository:
        """The meeting sync staging and reconciliation rows, inside this transaction (WP3b).

        On the general unit of work so a staged publication commits with its
        snapshot's lifecycle rows, and a review mark, the latch or a tombstone
        with the Meeting write that records it.
        """

    @property
    @abstractmethod
    def project_reports(self) -> ProjectReportsRepository:
        """The project-report rows, inside this transaction (project reports WP3P).

        On the general unit of work so a snapshot's Layer A rows and its
        derivation commit or roll back with its lifecycle rows (`ingestion`),
        and a binding revision with the source admission that it binds.
        """

    @property
    @abstractmethod
    def project_report_reads(self) -> ProjectReportReadsRepository:
        """The project-report reads (WP4P), inside this transaction; read-only."""

    @property
    @abstractmethod
    def issues(self) -> IssueRepository:
        """The record lineage S1 Issue plane, inside this transaction.

        On the general unit of work for the reason `meetings` is: an Issue write
        reserves its request, locks, writes its revision or membership event and
        completes its request in the one transaction `invoke` already owns.
        """

    @property
    @abstractmethod
    def record_lineage(self) -> RecordLineageRepository:
        """The record lineage S1 links, evidence and reverse read, inside this transaction.

        On the general unit of work beside `issues`: a membership or association
        write reserves its request through `issues`, shares its endpoints and
        evidence sources, and writes its root, revision, evidence and head here,
        all in the one transaction `invoke` already owns.
        """

    @property
    @abstractmethod
    def issue_handoffs(self) -> IssueHandoffRepository:
        """The record lineage S2 responsibility handoff ledger, inside this transaction.

        On the general unit of work beside `issues` and `record_lineage`, for
        the reason they are: a handoff reserves its request, shares its Issue,
        Commitment and evidence source, and appends its event in the one
        transaction `invoke` already owns.
        """

    @property
    @abstractmethod
    def issue_timeline(self) -> IssueTimelineRepository:
        """The record lineage S3 Issue timeline reads, inside this transaction."""

    @property
    @abstractmethod
    def lineage_backfill(self) -> LineageBackfillRepository:
        """The record lineage S3 backfill dry-run ledger, inside this transaction."""

    @property
    def identity_history(self) -> object:
        """The optional Principal-scoped identity-history read projection.

        Kept optional for narrow test doubles. The application handler narrows
        this object to its one-method ``IdentityHistoryQuery`` protocol before
        use; the canonical PostgreSQL composition supplies that implementation.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def context_runs(self) -> ContextRunRepository:
        """Insert-only context-run metadata, inside this transaction.

        Written after packing, in the same unit of work as `context.prepare`, so
        a handler failure rolls the disclosure record back with the request.
        The port has no update or delete: rollback of the capability is revoke
        (AC-KC-037), not a row mutation. Every write is principal-partitioned.
        """

    @property
    @abstractmethod
    def context_preferences(self) -> ContextPreferenceRepository:
        """Append-only retrieval preferences, inside this transaction.

        Written by `context.feedback` and read by `context.prepare`. Events are
        never deleted; the current projection is folded in the same transaction.
        `principal_id` is a parameter on every method and is the authenticated
        caller's partition, never a caller-supplied field.
        """

    @property
    @abstractmethod
    def goodnotes_semantics(self) -> GoodNotesSemanticRepository:
        """Immutable GoodNotes page-version work and semantic proposal receipts.

        Written by `goodnotes.propose` and read by `goodnotes.work` and
        `goodnotes.content`. Proposals are insert-only. `principal_id` is a
        parameter on every method and is the authenticated caller's partition,
        never a caller-supplied field.
        """

    @property
    def goodnotes_pull(self) -> object:
        """Optional durable GoodNotes pull ledger inside this transaction.

        The application layer narrows this object to its bounded pull protocol;
        keeping that protocol inward avoids making contracts depend outward on
        an application module. Production composition overrides this property.
        """
        raise NotImplementedError

    @property
    def canvas_workspaces(self) -> CanvasWorkspaceRepository:
        """Principal-partitioned canvas overlay, inside this transaction.

        Optional on older test doubles. Production and the FAST world implement
        it. `principal_id` is the authenticated partition, never a payload field.
        """
        raise NotImplementedError

    @property
    def goodnotes_durable_notes(self) -> object:
        """Optional Review-bound canonical GoodNotes store on this transaction."""
        raise NotImplementedError

    def intelligence_for(self, principal_id: str) -> object:
        """Intelligence Artifact store for the authenticated Principal.

        Optional on older test doubles. Production and the FAST world implement
        it. `principal_id` is the authenticated partition, never a payload field.
        """
        raise NotImplementedError

    @property
    def relationship_memory(self) -> RelationshipMemoryRepository:
        """The Relationship Memory rows, inside this transaction.

        Non-abstract with a refusal rather than `@abstractmethod`, the shape
        `continuity_read` and `worker_health` already use: the narrow test
        doubles in `tests/schema` and `tests/concurrency` implement only the
        ports their subject needs, and making this abstract would break them for
        a plane they never reach. The canonical PostgreSQL composition overrides
        it; a build that has not composed the plane refuses here rather than
        answering with something that is not the plane.

        `principal_id` remains a parameter on every method of the port and is
        the authenticated caller's partition, never a caller-supplied field.
        """
        raise NotImplementedError

    @property
    def knowledge_assertions(self) -> KnowledgeAssertionRepository:
        """The Knowledge Assertion plane, inside this transaction (KLP-WP-03).

        Non-abstract with a refusal, the `relationship_memory` shape: narrow test
        doubles implement only the ports their subject needs. The canonical
        PostgreSQL composition overrides it with a repository built with this
        unit of work's Record Event stager; a build that has not composed the
        plane never reaches it, because `ApplicationService` refuses first.
        """
        raise NotImplementedError

    @property
    def relationship_memory_proposals(self) -> RelationshipMemoryProposalRepository:
        """The producer's one insert on the memory plane, inside this transaction.

        A property of its own beside `relationship_memory` rather than a method
        on it, and the separation is what operator §12 rests on: the object
        `relationship_memory.propose` is handed cannot reach
        `relationship_memories`, so "a producer must not create active memory
        directly" is a fact about the port rather than a branch a later writer
        might add.

        Non-abstract with a refusal, exactly as `relationship_memory` above is
        and for the same reason: the narrow doubles in `tests/schema` and
        `tests/concurrency` implement only the ports their subject needs.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def audit(self) -> AuditSink:
        """The audit sink, inside this transaction.

        Inside, because an operator-only command whose audit did not commit must
        not have committed either.
        """


# --- WP-06 R5 continuity ports ---------------------------------------------
#
# These ports take explicit descriptive arguments and return domain objects,
# rather than accepting the `application.commands` continuity commands directly.
# The reason is the dependency direction `contracts` sits under: a port may
# reference `domain` and `contracts` and nothing outer, so importing an
# application command here would invert the layering `test_dependency_direction`
# enforces. This is the same shape `RelationshipRepository` and `ReviewRepository`
# already take — the application service unpacks its command and calls the port
# with plain arguments, and the port answers in domain terms.
#
# `principal_id` is a parameter on every method, and it is the authenticated
# caller's partition, not a caller-supplied field: the concrete repository
# stamps every write with it and filters every read by it, so a continuity
# record belonging to another Principal is unreachable through these ports
# (WP-06 acceptance criteria 1, 3, and 4). `PulseRepository.generate_pulse`
# additionally reads only accepted state (criterion 2), which the migration
# pins with `pulse_reads_only_accepted_records`.


class SituationRepository(ABC):
    """Situations: open, close, read one, and list within a Principal's partition."""

    @abstractmethod
    def open_situation(
        self,
        *,
        principal_id: str,
        title: str,
        description: str | None,
        object_refs: tuple[str, ...],
    ) -> Situation:
        """Open one Situation for `principal_id`, issuing its identifier."""

    @abstractmethod
    def close_situation(
        self,
        *,
        principal_id: str,
        situation_id: str,
        outcome: str,
        evidence_kind: ClosureEvidenceKind,
        evidence_ref: str,
    ) -> Situation:
        """Close one Situation the Principal owns, recording its outcome and evidence.

        Refuses when `situation_id` names no Situation in this Principal's
        partition — a Situation belonging to any other Principal is unreachable.
        Closing never deletes the objects the Situation referenced.

        **`evidence_kind` and `evidence_ref` are required (WP-11)** and are
        appended as a `closed` row in `continuity_lifecycle_events` in the same
        transaction as the state change. An outcome sentence with nothing under
        it is a status field changing with no trace, which is what this pair
        exists to refuse; a blank reference raises rather than closing.
        """

    @abstractmethod
    def get_situation(self, principal_id: str, situation_id: str) -> Situation | None:
        """Return the Situation the Principal owns, or `None`.

        `None` for one that names nothing in this partition, indistinguishable
        from one that names a Situation owned by another Principal.
        """

    @abstractmethod
    def list_situations(
        self, principal_id: str, state_filter: SituationState | None = None
    ) -> tuple[Situation, ...]:
        """One page of this Principal's context Situations, newest first.

        Selects `kind = 'context'` only (record lineage S1 contract section 8,
        F22): an Issue (`kind = 'issue_workstream'`) is never listed here, so
        `continuity.situations` and `context.prepare`'s continuity gather never
        offer a `situation_id` the Work and Memory writers refuse. Issues are
        reached through `issues.list` and `issues.read`.
        """


class FrameRepository(ABC):
    """Frames: enter one within a Situation, and read a Situation's frames."""

    @abstractmethod
    def enter_frame(
        self,
        *,
        principal_id: str,
        situation_id: str,
        label: str,
        evidence_refs: tuple[str, ...],
        alternatives: tuple[str, ...],
        obligations: tuple[str, ...],
        uncertainty: str | None,
        next_authority: str | None,
    ) -> Frame:
        """Enter one Frame in a Situation the Principal owns.

        Refuses when the Situation is not in this Principal's partition, so a
        Frame can never be attached across the boundary.
        """

    @abstractmethod
    def get_frames(self, principal_id: str, situation_id: str) -> tuple[Frame, ...]:
        """Every Frame of a Situation the Principal owns, newest first."""


class TraceRepository(ABC):
    """Traces: record one derived reconstruction and read it back."""

    @abstractmethod
    def record_trace(
        self,
        *,
        principal_id: str,
        object_id: str,
        object_type: str,
        time_range_start: datetime | None,
        time_range_end: datetime | None,
    ) -> Trace:
        """Record one Trace for `principal_id`. A Trace is a projection, not evidence."""

    @abstractmethod
    def get_trace(self, principal_id: str, trace_id: str) -> Trace | None:
        """Return the Trace the Principal owns, or `None`."""


class ProjectRepository(ABC):
    """Projects: create, read one, list, and link a Situation into one."""

    @abstractmethod
    def add_project(
        self,
        *,
        principal_id: str,
        name: str,
        description: str | None,
        participants: tuple[str, ...],
    ) -> Project:
        """Create one Project for `principal_id`, issuing its identifier."""

    @abstractmethod
    def get_project(self, principal_id: str, project_id: str) -> Project | None:
        """Return the Project the Principal owns, or `None`."""

    @abstractmethod
    def lock_project(self, principal_id: str, project_id: str) -> Project | None:
        """The same row as `get_project`, `SELECT ... FOR UPDATE`, or `None`.

        The one primitive that serialises Project-bound mutation. Every write
        that must not race another write for the same Project takes this lock
        first, and `domain.situation.project_history` has required it through
        its narrow `ProjectHistoryOps` protocol since Projects gained a version;
        promoting it here makes the canonical port say what every implementation
        already had to provide, so a collaborator handed a `ProjectRepository`
        can serialise without knowing which implementation it holds.

        It is also the **ownership proof**, and it is that before it is anything
        else: it returns a row only inside `principal_id`'s partition, so a
        Project another Principal owns — or one that does not exist — is
        answered identically as `None`, and a caller that locked successfully
        has established the Project is the caller's. It is deliberately not a
        settings, membership, or configuration lookup: whether a Project has
        been configured for some feature is a separate question asked of that
        feature's own table, after this one has already said whose Project it is.
        """

    @abstractmethod
    def get_project_entity_link(
        self, principal_id: str, project_id: str
    ) -> ProjectEntityLink | None:
        """Return this Principal's Project↔Entity bridge row, or `None`."""

    @abstractmethod
    def list_projects(
        self,
        principal_id: str,
        *,
        after: str | None = None,
        state: ProjectState | None = None,
        query: str | None = None,
        exact_name: str | None = None,
        limit: int | None = None,
    ) -> tuple[Project, ...]:
        """One page of this Principal's Projects, newest first.

        Keyset pagination uses `(created_at DESC, project_id DESC)`. `after` is
        the last `project_id` from the previous page and is resolved in-partition
        against the same filters. `query` and `exact_name` are mutually exclusive.
        """

    @abstractmethod
    def link_situation(
        self,
        *,
        principal_id: str,
        project_id: str,
        situation_id: str,
        evidence_kind: ClosureEvidenceKind,
        evidence_ref: str,
    ) -> None:
        """Bind a Situation into a Project, both owned by this Principal.

        Refuses when either the Project or the Situation is not in this
        Principal's partition. Idempotent per (project, situation).
        """

    @abstractmethod
    def update_project(
        self,
        *,
        principal_id: str,
        project_id: str,
        expected_version: int,
        idempotency_key: str,
        request_digest: str,
        name: str | None,
        description: str | None,
        state: ProjectState | None,
        now: datetime,
        aliases: tuple[str, ...] | None = None,
        project_number: str | None = None,
        sector: ProjectSector | None = None,
        type_: ProjectType | None = None,
        address: str | None = None,
        city: str | None = None,
        county: str | None = None,
        address_state: str | None = None,
        zip_: str | None = None,
        value: Decimal | None = None,
        scheduled_start: date | None = None,
        contract_start: date | None = None,
        actual_start: date | None = None,
        scheduled_finish: date | None = None,
        contract_finish: date | None = None,
        actual_finish: date | None = None,
        clear_fields: tuple[str, ...] = (),
    ) -> ProjectMutationReceipt | None:
        """Versioned update of name, description, and/or nonterminal state.

        `SELECT … FOR UPDATE`. Missing row is `None`. Stale `expected_version`
        writes a rejected history receipt and raises `ProjectVersionConflictError`.
        Illegal lifecycle transitions raise `ProjectIllegalTransitionError` before
        any write. `now` is the server clock the application already resolved.
        """

    @abstractmethod
    def close_project(
        self,
        *,
        principal_id: str,
        project_id: str,
        expected_version: int,
        idempotency_key: str,
        request_digest: str,
        now: datetime,
    ) -> ProjectMutationReceipt | None:
        """Versioned close. Missing row is `None`. Already-closed is illegal.

        `now` is the server clock the application already resolved.
        """


class RelationshipEventRepository(ABC):
    """Relationship-timeline events, with acceptance gating what Today/Pulse read."""

    @abstractmethod
    def record_event(
        self,
        *,
        principal_id: str,
        person_id: str,
        event_type: RelationshipEventType,
        occurred_at: datetime,
        context: str | None,
        accepted: bool,
        source_ref: str | None,
    ) -> RelationshipEvent:
        """Record one event on a Person's timeline for `principal_id`.

        `accepted` defaults to a proposed event elsewhere; recorded as given
        here. A proposed event is never read as an accepted timeline fact.
        """

    @abstractmethod
    def list_events(self, principal_id: str, person_id: str) -> tuple[RelationshipEvent, ...]:
        """Every event on a Person's timeline the Principal owns, newest first.

        Includes proposed and accepted events, clearly distinguished by the
        `accepted` flag, for the relationship briefing.
        """

    @abstractmethod
    def list_accepted_events(self, principal_id: str) -> tuple[RelationshipEvent, ...]:
        """Only the accepted events across this Principal's relationships.

        This is the accepted-timeline read Today and the briefing use: an event
        that has not passed a human disposition never appears here.
        """


class PulseRepository(ABC):
    """Pulse: derived attention recommendations, generated only from accepted state."""

    @abstractmethod
    def generate_pulse(self, principal_id: str) -> tuple[PulseItem, ...]:
        """This Principal's active Pulse items, highest priority first.

        Returns only items with `accepted_only` true — the structural encoding
        of "Today/Pulse read only accepted records" (WP-06 criterion 2), which
        the schema also pins with the CHECK `pulse_reads_only_accepted_records`.
        Dismissed items are excluded.
        """

    @abstractmethod
    def dismiss_pulse_item(self, principal_id: str, pulse_id: str) -> None:
        """Dismiss one Pulse item the Principal owns.

        Refuses when `pulse_id` names no item in this Principal's partition.
        """

    @abstractmethod
    def derive_pulse(self, principal_id: str, now: datetime) -> tuple[PulseItem, ...]:
        """Derive this Principal's Pulse from accepted continuity, at `now`.

        **A read, and only a read.** It selects the Principal's accepted
        commitments, tasks, decisions and framed obligations, hands them to
        `domain.situation.pulse_derivation.derive_pulse`, and returns what comes
        back. It writes no row, promotes no state, and accepts no review — an
        implementation that did any of those would be the automatic consequential
        promotion `QC-AC-020` forbids, arriving through the one path nobody
        audits because it looks like a listing.

        The acceptance filter is a `WHERE evidence_state = 'accepted'` predicate
        on every one of those selects, alongside the `principal_id` predicate, so
        a proposal is excluded by the query rather than by the caller.
        """


# --- Read model for the complete continuity workspace -----------------------


class ContinuityReadRepository(ABC):
    """Principal-scoped accepted read model used by canonical continuity surfaces."""

    @abstractmethod
    def frames(self, principal_id: str) -> tuple[Frame, ...]:
        """All frames owned by the Principal, newest first."""

    @abstractmethod
    def traces(self, principal_id: str) -> tuple[Trace, ...]:
        """All source-linked traces owned by the Principal, newest first."""

    @abstractmethod
    def commitments(self, principal_id: str) -> tuple[Commitment, ...]:
        """Accepted commitments owned by the Principal."""

    @abstractmethod
    def decisions(self, principal_id: str) -> tuple[Decision, ...]:
        """Accepted decisions owned by the Principal."""

    @abstractmethod
    def tasks(self, principal_id: str) -> tuple[Task, ...]:
        """Accepted tasks owned by the Principal."""

    @abstractmethod
    def relationship_events(self, principal_id: str) -> tuple[RelationshipEvent, ...]:
        """Accepted relationship events owned by the Principal."""


# --- WP-11: the continuity objects, their lifecycle, and their associations ---


class ContinuityRepository(ABC):
    """Commitments, Decisions, Tasks, and the append-only record of their lives.

    One port rather than three, because the three objects share exactly one
    lifecycle, one acceptance gate and one association record, and three ports
    over one table family would be three copies of the same four methods. The
    object kind travels as a closed enum, so a caller cannot name a table.

    **Every method takes `principal_id` and it is the authenticated caller's
    partition.** A commitment, decision or task belonging to another Principal is
    answered exactly as an absent one: `None` from a getter, absence from a
    listing, `UnknownScopeError` from a mutation.

    **Proposing and accepting are different methods, and only one of them can
    produce continuity.** `propose_*` writes `evidence_state = 'proposed'` and
    has no parameter that could make it write anything else. `accept` is the only
    path to `'accepted'`, and it requires the identifier of a review decision in
    the caller's own partition whose disposition accepted something — so a
    derivation, an import, or a model cannot promote its own output by calling
    the method it already has.
    """

    @abstractmethod
    def propose_commitment(
        self,
        *,
        principal_id: str,
        counterparty_entity_id: str,
        direction: CommitmentDirection,
        summary: str,
        origin_evidence_ref: str,
        origin_evidence_kind: ClosureEvidenceKind,
        due_at: datetime | None = None,
        project_id: str | None = None,
        situation_id: str | None = None,
    ) -> Commitment:
        """Record one proposed social obligation, and its `opened` lifecycle row.

        `counterparty_entity_id` must name a current (`active`) `person` or
        `organization` Entity in `principal_id`'s partition; anything else is
        `UnknownScopeError` and writes nothing.
        """

    @abstractmethod
    def propose_decision(
        self,
        *,
        principal_id: str,
        question: str,
        origin_evidence_ref: str,
        origin_evidence_kind: ClosureEvidenceKind,
        awaiting_authority_ref: str | None = None,
        project_id: str | None = None,
        situation_id: str | None = None,
    ) -> Decision:
        """Record one proposed decision, and its `opened` lifecycle row."""

    @abstractmethod
    def propose_task(
        self,
        *,
        principal_id: str,
        title: str,
        origin_evidence_ref: str,
        origin_evidence_kind: ClosureEvidenceKind,
        due_at: datetime | None = None,
        project_id: str | None = None,
        situation_id: str | None = None,
    ) -> Task:
        """Record one proposed task, and its `opened` lifecycle row."""

    @abstractmethod
    def accept(
        self,
        *,
        principal_id: str,
        object_kind: ContinuityObjectKind,
        object_id: str,
        review_decision_id: str,
    ) -> None:
        """Promote one proposal to accepted continuity, on a review decision.

        `review_decision_id` must name a `capture_review_decisions` row in this
        Principal's partition whose disposition accepted something. Anything else
        — a decision that rejected, a decision belonging to another Principal, a
        well-formed identifier naming nothing — raises `UnknownScopeError` and
        the object stays a proposal.
        """

    @abstractmethod
    def close(
        self,
        *,
        principal_id: str,
        object_kind: ContinuityObjectKind,
        object_id: str,
        evidence_kind: ClosureEvidenceKind,
        evidence_ref: str,
        occurred_at: datetime,
    ) -> None:
        """Close one object and append the closure evidence, in one transaction.

        The state change and the `closed` lifecycle row are written on the same
        connection inside the caller's transaction, so a closure whose evidence
        did not commit did not close anything. `evidence_ref` must be non-blank;
        the schema refuses the row otherwise.
        """

    @abstractmethod
    def associate(
        self,
        *,
        principal_id: str,
        object_kind: ContinuityObjectKind,
        object_id: str,
        project_id: str | None,
        situation_id: str | None,
        evidence_kind: ClosureEvidenceKind,
        evidence_ref: str,
    ) -> None:
        """Bind one object to a Project and/or a Situation, citing the evidence.

        Both ends must be in this Principal's partition. The association is
        recorded twice on purpose: as the object's own `project_id`/`situation_id`
        so a read is one row, and as an `associated` lifecycle row carrying the
        evidence that justified it, so *why* it belongs is reconstructable from
        the append-only record rather than inferred from a column.
        """

    @abstractmethod
    def association_evidence(
        self, principal_id: str, object_id: str
    ) -> tuple[ContinuityLifecycleEvent, ...]:
        """Every `associated` row for one object, oldest first.

        This is the answer to "why does this belong to that project": the rows
        name the evidence, and an object with no association evidence returns
        nothing rather than a guess.
        """

    @abstractmethod
    def lifecycle_events(
        self, principal_id: str, object_id: str
    ) -> tuple[ContinuityLifecycleEvent, ...]:
        """Every lifecycle row for one object, oldest first."""

    @abstractmethod
    def get_commitment(self, principal_id: str, commitment_id: str) -> Commitment | None:
        """One commitment in this Principal's partition, or `None`."""

    @abstractmethod
    def get_decision(self, principal_id: str, decision_id: str) -> Decision | None:
        """One decision in this Principal's partition, or `None`."""

    @abstractmethod
    def get_task(self, principal_id: str, task_id: str) -> Task | None:
        """One task in this Principal's partition, or `None`."""

    @abstractmethod
    def list_commitments(
        self, principal_id: str, evidence_state: ContinuityEvidenceState | None = None
    ) -> tuple[Commitment, ...]:
        """This Principal's commitments, optionally only the accepted ones."""

    @abstractmethod
    def list_decisions(
        self, principal_id: str, evidence_state: ContinuityEvidenceState | None = None
    ) -> tuple[Decision, ...]:
        """This Principal's decisions, optionally only the accepted ones."""

    @abstractmethod
    def list_tasks(
        self, principal_id: str, evidence_state: ContinuityEvidenceState | None = None
    ) -> tuple[Task, ...]:
        """This Principal's tasks, optionally only the accepted ones."""


# --- WP-27 the managed-document plane ---------------------------------------
#
# One port. WP-27 kept it off `UnitOfWork` and WP-28 put it on, once the plane
# acquired a capability seat and began being reached through
# `ApplicationService.invoke` inside the request's own transaction; the property's
# own docstring argues the reversal. The *byte store* is still not on the unit of
# work and is composed at the composition root, which is the separation
# `AGENTS.md` section 4 actually draws — source providers and managed-document
# stores are separate capabilities.
#
# The operator paths (`verify`, `back_up`, `restore_from_backup`) still take the
# repository directly from a connection `apps/cli/managed_documents.py` opens,
# because they are not requests and have no authorization behind them.
#
# `principal_id` is a parameter on every method and it is the authenticated
# caller's partition, never a caller-supplied field: the concrete repository
# stamps every write with it and filters every read by it.


@dataclass(frozen=True, slots=True)
class ManagedWriteRequest:
    """One request to write a managed document version, already normalized.

    **The version identifier is minted by the caller and travels in the request**,
    which is unusual here and is the ordering the transactional boundary requires:
    the bytes have to be on the device under some identifier before the row that
    names them is inserted, so the identifier is issued first and the same value
    reaches both. `application.managed_documents` is the only thing that mints
    one, and the store derives a location from it rather than being told one.

    **No bytes.** The digest and the size are what the row records; the bytes went
    to the byte store, which is the only component that holds them. A request
    value carrying the content would put a document body on an interface that is
    logged, compared, and rendered in test failures.

    `document_id` absent means "create", present means "revise" — a difference in
    the value rather than in a flag, so no request can be ambiguous about which it
    is. `expected_version_number` is required exactly when revising, because a
    revision without one is a blind write.
    """

    document_id: str | None
    expected_version_number: int | None
    version_id: str
    title: str
    media_type: str
    content_sha256: str
    byte_size: int
    idempotency_key: str
    correlation_id: str
    principal_id: str
    server_received_at: datetime

    def __post_init__(self) -> None:
        validate_identifier(self.version_id, IdKind.MANAGED_DOCUMENT_VERSION)
        validate_identifier(self.correlation_id, IdKind.CORRELATION)
        validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        if self.document_id is not None:
            validate_identifier(self.document_id, IdKind.MANAGED_DOCUMENT)
        if (self.document_id is None) is not (self.expected_version_number is None):
            raise ValueError(
                "a managed revision names the version it expects; a creation names none"
            )
        if self.expected_version_number is not None and self.expected_version_number < 1:
            raise ValueError("an expected managed version number starts at one")
        validate_managed_title(self.title)
        validate_managed_media_type(self.media_type)
        if not self.idempotency_key:
            raise ValueError("a managed write carries an idempotency key")
        if self.byte_size < 1:
            raise ValueError("a managed write carries bytes")
        ensure_utc(self.server_received_at)

    @property
    def payload_digest(self) -> str:
        """What makes a replay decidable without a second copy of the content.

        Every field a caller supplied that could differ between two requests
        carrying one key, and none this layer added: the minted version
        identifier and the correlation identifier are excluded because they
        differ on every attempt by construction, and including either would make
        every retry a conflict.
        """
        payload = {
            "document_id": self.document_id,
            "expected_version_number": self.expected_version_number,
            "title": self.title,
            "media_type": self.media_type,
            "content_sha256": self.content_sha256,
            "byte_size": self.byte_size,
        }
        return sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class MemoryWriteRequest:
    """One request to write a relationship memory, already normalized.

    **The identifiers are minted by the caller and travel in the request**, the
    ordering `ManagedWriteRequest` uses and for a related reason: the aggregate
    and its first version are mutually dependent, so both identifiers have to
    exist before either row is inserted, and the same values reach the
    submission row that records the write.

    `memory_id` absent means "create", present means "revise", "archive" or
    "restore" — which one is `operation`. `expected_version` is required for
    every operation except `create`, because a state-dependent write without one
    is a blind write.

    `statement` is `repr=False` for the reason it is on the version: a request
    value is logged, compared and rendered in test failures, and this is the
    field carrying what the user wrote about another person.
    """

    operation: MemoryOperation
    memory_id: str | None
    memory_version_id: str
    expected_version: int | None
    principal_id: str
    subject_entity_id: str | None
    memory_kind: MemoryKind | None
    statement: str | None = field(repr=False)
    statement_sha256: str | None
    structured_value: dict[str, Any] | None = field(repr=False)
    authority: MemoryAuthority
    classification: Classification
    created_by_actor: MemoryActorClass
    context_links: tuple[Mapping[str, str], ...]
    pinned: bool | None
    observed_at: datetime | None
    effective_from: datetime | None
    effective_to: datetime | None
    correction_reason: str | None = field(repr=False)
    idempotency_key: str
    correlation_id: str
    server_received_at: datetime
    proposal_id: str | None = None
    review_case_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.memory_version_id, IdKind.RELATIONSHIP_MEMORY_VERSION)
        validate_identifier(self.correlation_id, IdKind.CORRELATION)
        validate_identifier(self.principal_id, IdKind.PRINCIPAL)
        if self.memory_id is not None:
            validate_identifier(self.memory_id, IdKind.RELATIONSHIP_MEMORY)
        creating = self.operation is MemoryOperation.CREATE
        if creating is (self.memory_id is not None):
            raise ValueError("a memory creation names no memory; every other operation does")
        if creating is (self.expected_version is not None):
            raise ValueError("a state-dependent memory write names the version it expects")
        if self.expected_version is not None and self.expected_version < 1:
            raise ValueError("an expected memory version starts at one")
        writes_content = self.operation in (MemoryOperation.CREATE, MemoryOperation.REVISE)
        if writes_content:
            if self.statement is None or self.statement_sha256 is None:
                raise ValueError("a memory create or revise carries a statement")
            if self.memory_kind is None:
                raise ValueError("a memory create or revise carries a kind")
        if creating and self.subject_entity_id is None:
            raise ValueError("a memory creation names its subject")
        if self.subject_entity_id is not None:
            validate_identifier(self.subject_entity_id, IdKind.ENTITY)
        if not self.idempotency_key:
            raise ValueError("a memory write carries an idempotency key")
        ensure_utc(self.server_received_at)

    @property
    def payload_digest(self) -> str:
        """What makes a replay decidable without a second copy of the content.

        Every field a caller supplied that could differ between two requests
        carrying one key, and none this layer added: the minted identifiers, the
        correlation identifier and the receipt time are excluded because they
        differ on every attempt by construction, and including any of them would
        make every retry a conflict.

        The *digest* of the statement stands in for the statement, so a payload
        digest can be computed and stored without the note itself passing through
        a second value that is compared and logged.
        """
        payload = {
            "operation": self.operation.value,
            "memory_id": self.memory_id,
            "expected_version": self.expected_version,
            "subject_entity_id": self.subject_entity_id,
            "memory_kind": None if self.memory_kind is None else self.memory_kind.value,
            "statement_sha256": self.statement_sha256,
            "structured_value": self.structured_value,
            "authority": self.authority.value,
            "classification": self.classification.value,
            "context_links": [dict(sorted(link.items())) for link in self.context_links],
            "pinned": self.pinned,
            "observed_at": None if self.observed_at is None else self.observed_at.isoformat(),
            "effective_from": (
                None if self.effective_from is None else self.effective_from.isoformat()
            ),
            "effective_to": None if self.effective_to is None else self.effective_to.isoformat(),
            "correction_reason": self.correction_reason,
        }
        return sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class MemoryListingFacts:
    """What one memory's *current version* contributes to a listing row.

    **One record rather than three mappings, and the difference is not
    presentational.** `statement`, `authority` and `classification` are read off
    a single joined row and are only true together. Three parallel mappings
    keyed by `memory_id` can disagree in ways nothing in the type would notice —
    one populated, one missing the key, one carrying an earlier version's value —
    and every way they can disagree is a false claim about provenance: a
    listing that printed `source_backed_assertion` beside a statement the user
    typed would attribute the user's own note to a source, and one that printed
    `user_authored_private_note` beside a promoted assertion would hide that a
    reviewer, not the user, put it there. Binding the three into one record makes
    that drift unrepresentable: they are written once, from one row, or not at
    all.

    They are carried *here* rather than on `RelationshipMemory` because they are
    not properties of the memory. The aggregate is the stable identity and the
    pointer to its current version; authority and classification belong to the
    version, and a revision may change either. A listing states the current
    version's values, and this record is exactly that scope.

    `statement` is `repr=False` for the reason it is on `RelationshipMemoryVersion`
    and on `MemoryWriteRequest`: a value that reaches a log line or a
    test-failure diff must not be the note the user wrote about another person.
    `authority` and `classification` say *how* the memory came to be and how
    widely it may travel; they disclose nothing the user wrote and stay in the
    repr, which is what makes a page's repr useful for diagnosing a disclosure
    bug without printing the notes.
    """

    statement: str = field(repr=False)
    authority: MemoryAuthority
    classification: Classification


@dataclass(frozen=True, slots=True)
class MemoryPage:
    """One bounded page of memories, and whether the bound bit.

    `listing_facts` holds exactly one record per memory in `memories` — no more,
    because a withheld memory must leave no trace a caller could read, and no
    fewer, because a row whose authority the renderer could not state would be
    disclosed as though it carried no provenance at all. That is checked here
    rather than trusted, since the two collections are built in one loop by each
    implementation and a `continue` in the wrong place is the exact defect the
    check catches.
    """

    memories: tuple[RelationshipMemory, ...]
    listing_facts: Mapping[str, MemoryListingFacts]
    is_truncated: bool = False
    withheld_by_policy: int = 0

    def __post_init__(self) -> None:
        if set(self.listing_facts) != {memory.memory_id for memory in self.memories}:
            raise ValueError("a memory page carries one facts record per disclosed memory")


@dataclass(frozen=True, slots=True)
class MemoryDetail:
    """One memory with its current version, as `relationship_memory.get` answers."""

    memory: RelationshipMemory
    current_version: RelationshipMemoryVersion
    context_links: tuple[MemoryContextLink, ...] = ()
    evidence_count: int = 0
    canonical_entity_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class MemoryFeedFacts:
    """One memory as the Record Event feed names it: identity, version, classification.

    WP-RE-04: the memory's current aggregate `version` and the classification of
    its current version (OD-8). Read in the writer's transaction -- for a memory
    an identity correction reparented, and for the memory that owns a context
    link it retargeted, which has no version of its own (OD-2 (b), S-006).
    """

    memory_id: str
    version: int
    classification: Classification


class RelationshipMemoryRepository(ABC):
    """The Relationship Memory plane, inside one transaction.

    Every method is principal-scoped. A memory another Principal owns answers
    exactly what a memory that does not exist answers, so a refusal cannot be
    used to learn that an identifier names something.
    """

    @abstractmethod
    def admit(self, request: MemoryWriteRequest) -> MemoryAdmission:
        """Admit one memory write, or return the receipt its key is bound to.

        Raises `MemoryConflictError` when the key is bound to a materially
        different request, `StaleMemoryVersionError` when the named expected
        version is no longer current, `MergedSubjectError` when the subject has
        been merged away, and `UnknownScopeError` when the request names a
        memory, subject or context target this Principal does not hold.
        """

    @abstractmethod
    def replay_for(
        self, idempotency_key: str, payload_digest: str, *, principal_id: str
    ) -> MemoryReceipt | None:
        """The receipt this Principal's key is already bound to, or `None`.

        Takes the digest for the reason `ManagedDocumentRepository.replay_for`
        does: a lookup on the key alone would answer a *conflicting* request with
        the original receipt, silently reporting a write that never happened as
        durable. A key bound to a different digest raises `MemoryConflictError`
        here, exactly as `admit` does at the unique constraint.
        """

    @abstractmethod
    def detail(self, memory_id: str, *, principal_id: str) -> MemoryDetail | None:
        """One memory this Principal owns, with its current version, or `None`."""

    @abstractmethod
    def page_for_entity(
        self,
        subject_entity_id: str,
        *,
        principal_id: str,
        limit: int,
        kinds: frozenset[MemoryKind] | None = None,
        lifecycle: MemoryLifecycle = MemoryLifecycle.ACTIVE,
        context_entity_id: str | None = None,
        as_of: datetime | None = None,
        after_memory_id: str | None = None,
        include_restricted: bool = False,
    ) -> MemoryPage:
        """One bounded page of one entity's memories, newest first."""

    @abstractmethod
    def search(
        self,
        query: str,
        *,
        principal_id: str,
        limit: int,
        subject_entity_id: str | None = None,
        kinds: frozenset[MemoryKind] | None = None,
        after_memory_id: str | None = None,
    ) -> MemoryPage:
        """One bounded page of lexical matches over eligible current memories.

        Never returns a `restricted_local` memory and never reports one in any
        count, so a caller cannot learn that one exists by probing terms.
        """

    @abstractmethod
    def history(
        self, memory_id: str, *, principal_id: str, limit: int, after_version_id: str | None = None
    ) -> tuple[tuple[RelationshipMemoryVersion, ...], bool]:
        """Every stored version of one memory this Principal owns, oldest first."""

    @abstractmethod
    def summaries_for_context(
        self, subject_entity_id: str, *, principal_id: str, limit: int
    ) -> tuple[tuple[MemoryDetail, ...], bool, int]:
        """The bounded memory summary `entities.context` carries.

        Returns the summaries, whether more exist than the card can hold, and how
        many were withheld by classification policy. Three values rather than a
        list, because "there are none", "there are more" and "some are withheld"
        are different facts and a card that could not tell them apart would let a
        reader infer absence from a policy decision.
        """

    def subject_entity_ids(
        self, entity_ids: frozenset[str], *, principal_id: str
    ) -> frozenset[str]:
        """Which of these entities a memory or a memory proposal is about (WP-RI-06).

        **Entity identifiers out, never memory identifiers, and never a count per
        entity.** Restricted memory must not be distinguishable through a merge
        preview, and a count would be exactly that channel: an operator who could
        see "three memories" for one identity and "none" for another would learn
        what this plane holds without being permitted to read it. Existence per
        *entity* is sufficient for legacy callers; governed merge planning uses
        the separate content-blind identity-effect contract that records mutable
        bindings while preserving immutable origin.

        **On this port and not on `EntitiesRepository`**, although the question is
        asked by the entity plane and the answer is entity identifiers. Every
        statement over a memory table belongs to the two modules
        `tests/architecture/test_every_capability_reaching_a_memory_row_is_declared.py`
        enumerates, and a read of `relationship_memories` issued from the entity
        repository would make a third -- which is exactly the reach that guard
        exists to make visible rather than convenient.

        Declared with a default that raises rather than as `@abstractmethod`, on
        the terms `UnitOfWork.continuity_read` states: the older doubles implement
        the plane the memory capabilities need and this is reached by one
        operator-only path none of them serves.
        """
        raise NotImplementedError

    def identity_effect_matches_after_state(
        self, principal_id: str, effect: IdentityEffect
    ) -> bool:
        """Content-blind equality check for a memory binding effect."""
        raise NotImplementedError

    def plan_identity_merge(
        self,
        principal_id: str,
        merged_entity_ids: frozenset[str],
        survivor_entity_id: str,
        survivor_entity_version: int,
    ) -> tuple[IdentityEffectDraft, ...]:
        """Plan content-blind RM binding moves while retaining immutable origins."""
        raise NotImplementedError

    def apply_identity_effect(self, principal_id: str, effect: IdentityEffectDraft) -> None:
        """Apply one planned RM binding move under its exact before-state guard."""
        raise NotImplementedError

    def context_link_owner(self, principal_id: str, context_link_id: str) -> MemoryFeedFacts | None:
        """The owning memory of one context link (link -> version -> memory), or `None`.

        Read inside the caller's transaction, so an identity correction resolves
        the owner of a link it retargets against the state it is changing.
        """
        raise NotImplementedError

    def memory_feed_facts(self, principal_id: str, memory_id: str) -> MemoryFeedFacts | None:
        """One memory's current `version` and current-version classification, or `None`."""
        raise NotImplementedError

    def restore_identity_effect(
        self,
        principal_id: str,
        effect: IdentityEffect,
        *,
        restored_state: Mapping[str, object],
    ) -> None:
        """Restore one opaque memory binding to its immutable origin subject."""
        raise NotImplementedError

    def records_bound_to_entity_outside(
        self,
        principal_id: str,
        family: IdentityEffectFamily,
        entity_id: str,
        known_record_ids: Collection[str],
        *,
        limit: int,
    ) -> list[str]:
        """Identifiers in `family` now bound to `entity_id` that `known_record_ids` omits.

        The memory plane's own half of `EntitiesRepository`'s method of the same
        name, over the same question: a row that binds to the survivor and
        appears in no effect the merge recorded was created after the merge, so
        no lineage says which of the merged identities it belongs to. Declared
        with a default that raises rather than as `@abstractmethod`, on
        `identity_effect_matches_after_state`'s own terms above.

        `limit` is required and carries no default, on `EntitiesRepository`'s own
        argument: the caller owns the ceiling, and a default here could stop
        agreeing with it. The answer is truncated at `limit` rather than reported
        as complete.
        """
        raise NotImplementedError


class RelationshipMemoryProposalRepository(ABC):
    """The producer's whole persistence surface on the memory plane: one insert.

    **One method, and the count is the contract.** Operator §16 requires that a
    source, rule or model worker never accept its own proposal, and this is where
    that is structural rather than asserted: the port a producer's use case is
    handed declares no `decide`, no `accept`, no `promote` and no memory write, so
    a producer holding it has nothing to call. `RelationshipMemoryRepository` is a
    different port reached by a different service, and promotion lives in the
    Review path.

    **Declared here rather than beside its use case, and that is a change from
    the wave that wrote it.** `RelationshipMemoryProposalService` shipped against
    an identical `Protocol` in `application/relationship_memory.py`, on the
    `GoodNotesCorrectionRepository` precedent — a port whose only implementor and
    only caller are one use case is a port the use case may own. That reasoning
    held while nothing exposed it on the unit of work. It stops holding here:
    `ApplicationService` reaches this through `UnitOfWork`, and a port a
    dispatcher reaches has to be declared where `UnitOfWork` can name it, because
    `contracts` may not import `application`. The application module now imports
    this name so the service's own argument about it stays readable next to the
    service.
    """

    @abstractmethod
    def record_proposal(
        self,
        proposal: RelationshipMemoryProposal,
        evidence: tuple[MemoryProposalEvidence, ...],
    ) -> tuple[RelationshipMemoryProposal, int, bool]:
        """Insert one candidate and the exact records it rests on, atomically.

        Takes the whole domain records rather than their fields, so what reaches
        storage has been through `RelationshipMemoryProposal.__post_init__` and
        `MemoryProposalEvidence.__post_init__` — which is what refuses a candidate
        naming an accepted memory, a model proposal with no model, or a
        classification below its kind's floor. Returns the stored proposal,
        complete evidence count, and whether this call created it.
        """


@dataclass(frozen=True, slots=True)
class ManagedAdmission:
    """The outcome of one managed write: the receipt, and whether it is new."""

    receipt: ManagedDocumentReceipt
    created: bool


class ManagedDocumentRepository(ABC):
    """The managed-document plane, inside one transaction.

    Every method is principal-scoped. A document another Principal owns answers
    exactly what a document that does not exist answers, so a refusal cannot be
    used to learn that an identifier names something.
    """

    @abstractmethod
    def admit(self, request: ManagedWriteRequest) -> ManagedAdmission:
        """Admit one managed write, or return the receipt its key is bound to.

        Raises `ManagedDocumentConflictError` when the key is bound to a
        materially different request, `StaleExpectedVersionError` when the named
        expected version is no longer the head, and `UnknownScopeError` when the
        request names no document this Principal owns.
        """

    @abstractmethod
    def replay_for(
        self, idempotency_key: str, payload_digest: str, *, principal_id: str
    ) -> ManagedDocumentReceipt | None:
        """The receipt this Principal's key is already bound to, or `None`.

        Read before bytes are written, so an ordinary replay stores no second
        copy of them. It is an optimisation and never the decision: `admit` still
        relies on the unique constraint, so two concurrent writers that both read
        `None` still produce one version.

        **It takes the digest, and that is not an optimisation.** A lookup on the
        key alone would answer a *conflicting* request — the same key carrying a
        different document — with the original receipt, silently reporting a
        write that never happened as durable. So a key bound to a different
        digest raises `ManagedDocumentConflictError` here, exactly as `admit`
        does when it meets the same case at the unique constraint.
        """

    @abstractmethod
    def version(
        self, document_id: str, *, version_id: str | None = None, principal_id: str
    ) -> ManagedDocumentVersion | None:
        """One stored version of a document this Principal owns, or `None`.

        `version_id` omitted returns the head, which is the greatest version
        number the document holds — read from the rows rather than from a pointer
        column that could disagree with them.
        """

    @abstractmethod
    def versions(
        self, document_id: str, *, principal_id: str
    ) -> tuple[ManagedDocumentVersion, ...]:
        """Every stored version of one document this Principal owns, oldest first."""

    @abstractmethod
    def documents(
        self, *, limit: int, principal_id: str, include_archived: bool = False
    ) -> tuple[ManagedDocument, ...]:
        """One bounded page of this Principal's documents, newest first."""

    @abstractmethod
    def state(self, document_id: str, *, principal_id: str) -> DocumentState | None:
        """Whether a document this Principal owns is active or archived, or `None`."""

    @abstractmethod
    def transition(
        self,
        document_id: str,
        *,
        transition: LifecycleTransition,
        principal_id: str,
        correlation_id: str,
    ) -> bool:
        """Append one lifecycle row, and report whether it changed anything.

        `False` means the document is already in the state the transition would
        produce, and no row is appended — archiving an archived document is a
        no-op rather than a second event. Raises `UnknownScopeError` when the
        identifier names no document this Principal owns.
        """

    @abstractmethod
    def restore_version(self, version: ManagedDocumentVersion, *, principal_id: str) -> None:
        """Insert one version exactly as a backup recorded it.

        The restore path, and the only writer that supplies its own timestamps
        and version numbers. It refuses a version whose owner is not the
        Principal being restored, so a tampered backup cannot move a document
        between partitions.
        """

    @abstractmethod
    def known_version_identifiers(self) -> frozenset[str]:
        """Every managed version identifier the database holds, across Principals.

        **The one unpartitioned read on this plane, and it is unpartitioned on
        purpose.** Its whole subject is the reverse direction — bytes in the store
        that no row claims — and a partitioned answer would report every other
        Principal's objects as orphans, which is how a reclamation deletes live
        data. It returns opaque identifiers and nothing else: no title, no digest,
        no owner, no content. Operator use only, from the reconciliation path.
        """


class ReportIdempotencyConflictError(PortError):
    """A general report idempotency key is bound to a different intent. Nothing was written."""


class ReportIntegrityError(PortError):
    """A stored general report row no longer matches the digest it was written with.

    Raised by a read that recomputed a decoded content digest or a manifest
    digest and found it unequal to the stored one: the read refuses rather
    than return bytes the stored digests do not name.
    """


class ReportAssociationTargetNotFoundError(UnknownScopeError):
    """An association names a target the caller's Principal cannot see.

    A subclass of `UnknownScopeError`, so it answers exactly what a target that
    does not exist answers, and names neither the target nor which one failed.
    """


class ReportNotFoundError(UnknownScopeError):
    """The named general report does not exist in the caller's Principal partition.

    Foreign and missing are one answer, as for every `UnknownScopeError`; the
    message names neither the report nor why.
    """


class ReportStaleVersionError(PortError):
    """An update's `expected_version` is not the report's head. Nothing was written."""


class ReportStaleLifecycleRevisionError(PortError):
    """A lifecycle request's `expected_lifecycle_revision` is not current. Nothing was written."""


class ReportWithdrawnError(PortError):
    """An update named an `archived` or `trashed` report (WP03 D3). Nothing was written.

    A withdrawn report is revised only after `reports.restore`; there is no
    silent unarchive.
    """


# --- Reports Modernization WP05b (B8): holds, retention and preservation ------


class ReportHeldError(PortError):
    """`reports.delete` named a report under a legal hold (H2). Nothing was written.

    Public `denied` (`report_held`): it only ever describes the caller's own
    root, a foreign or absent one being `ReportNotFoundError` first.
    """


class ReportHoldStateError(PortError):
    """A placement named a held report, or a release one not held. Nothing was written."""


class ReportStaleHoldRevisionError(PortError):
    """A hold request's `expected_hold_revision` is not current. Nothing was written."""


class ReportStalePolicyRevisionError(PortError):
    """A retention change's `expected_policy_revision` is not current. Nothing was written."""


class ReportPreservationUnavailableError(PortError):
    """No report content store is configured, so no hold can be placed (H4). Nothing written."""


class ReportPreservationError(PortError):
    """The preservation copy could not be written or did not verify. No hold was recorded.

    Objects already put remain in the store (the port has no delete); no hold
    row or root change commits. Names no object, path, digest or value.
    """


class ReportTrashPreflightError(PortError):
    """A report's content is not durably present and intact, so it is not trashed (H4)."""


class GeneralReportRepository(ABC):
    """The general report plane (Reports Modernization WP02), inside one transaction.

    Every method is scoped to `principal_id`, the authenticated caller's
    partition: a report, receipt or target another Principal owns answers
    exactly what one that does not exist answers. Nothing here writes to a
    `knowledge.intelligence_*` table.
    """

    @abstractmethod
    def publish(
        self,
        request: PublicationRequest,
        *,
        principal_id: str,
        creator: ReportCreator,
        idempotency_key: str,
        recorded_at: datetime,
        correlation_id: str,
        audit_id: str,
        content_store: ReportContentStore | None = None,
        inline_max_bytes: int = INLINE_CONTENT_MAX_BYTES,
    ) -> PublicationResult:
        """Write a new report at version 1, or replay the key's original result.

        One transaction, in this order: the content object, the root (head
        version 1, `active`, revision 0), version 1, its manifest, its
        associations and the `publish`/`applied` receipt. Associations to a
        project, entity, standalone report or intelligence report must resolve
        in the caller's scope (`verified`), else `ReportAssociationTargetNotFoundError`
        and nothing is written; an `external_source` is `asserted`.

        A key already bound to the same intent digest returns the stored result
        (`replayed=True`) and writes nothing; bound to a different digest it
        raises `ReportIdempotencyConflictError` and writes nothing. A concurrent
        writer of the same key is settled the same way at the receipt's unique
        constraint. A content or manifest bound refuses as `ReportValidationError`.

        `creator` (WP05 A1/A2) is the server-derived caller: the root's
        `created_by_*` and version 1's `authored_by_*` (and the manifest's
        `author`) are both it. A replay returns the stored result unchanged.

        Placement (WP05 C4): content of at most `inline_max_bytes` decoded
        bytes is stored inline; above it, `managed_blob` in `content_store`,
        whose `put` runs after every refusal the request can meet (the
        replay/conflict check, association resolution, the manifest and its
        size bound) and immediately before the first INSERT, so a refusal
        leaves no object and a `put` failure propagates with nothing written;
        with no store, `ReportValidationError("content", "too_large")`.
        """

    @abstractmethod
    def find_publish_receipt(
        self, idempotency_key: str, *, principal_id: str
    ) -> PublicationResult | None:
        """The stored result this Principal's `publish` key is bound to, or `None`.

        Compares no digest: the caller compares `receipt.intent_digest`.

        Keyed by key and Principal only (review WP06 R1 #7), which is sound
        because remote keys are server-stamped: `adapters.remote_request` derives
        a remote write's key from its payload hash and authenticated client, so
        one client's retry finds only its own receipt. A local caller's key is
        used as given; there the caller's `intent_digest` comparison is what
        refuses a key reused under another intent (the key's conflict). For a
        transfer-sourced request that digest binds the session and the token's
        digest, never the token.
        """

    @abstractmethod
    def find_update_receipt(
        self, idempotency_key: str, *, principal_id: str
    ) -> UpdateResult | None:
        """The stored result this Principal's `update` key is bound to (`replayed=True`), or `None`.

        Compares no digest: the caller compares `intent_digest`. WP06 T10: a
        transfer-sourced update settles its key with this BEFORE it claims the
        session, so a retry after the token was consumed replays.

        Keyed by key and Principal only, relying on server-stamped remote keys
        exactly as `find_publish_receipt` states (review WP06 R1 #7): a local
        caller reusing a key under another intent is refused by the caller's
        `intent_digest` comparison.
        """

    @abstractmethod
    def read_version(
        self,
        report_id: str,
        *,
        principal_id: str,
        version_id: str | None = None,
        version_number: int | None = None,
    ) -> StoredReportVersion | None:
        """One version of a report this Principal owns (the head by default), or `None`.

        At most one of `version_id` and `version_number`. Lifecycle state is
        returned, not filtered. Recomputes the decoded content digest and the
        manifest digest and raises `ReportIntegrityError` on a mismatch.
        """

    @abstractmethod
    def resolve_association_targets(
        self,
        targets: Sequence[tuple[AssociationTargetKind, str]],
        *,
        principal_id: str,
    ) -> frozenset[tuple[AssociationTargetKind, str]]:
        """The subset of `targets` that exist in this Principal's scope.

        Resolvable kinds only: `project`, `entity`, `standalone_report` (a
        `grpt_` root) and `intelligence_report` (an `rpt_` artifact). An
        `external_source` target is never returned.
        """

    @abstractmethod
    def update(
        self,
        request: UpdateRequest,
        *,
        principal_id: str,
        creator: ReportCreator,
        idempotency_key: str,
        recorded_at: datetime,
        correlation_id: str,
        audit_id: str,
        content_store: ReportContentStore | None = None,
        inline_max_bytes: int = INLINE_CONTENT_MAX_BYTES,
    ) -> UpdateResult:
        """Write version N+1 of an active report, or a `no_op` receipt (WP03 D4-D6).

        One transaction, in this order: lock the root `FOR UPDATE` (missing or
        foreign -> `ReportNotFoundError`); the `update` receipt of this key,
        if any, replays its original result (`replayed=True`, nothing written)
        or, bound to another intent digest, raises
        `ReportIdempotencyConflictError`; an `archived` or `trashed` report
        raises `ReportWithdrawnError`; a head other than `expected_version`
        raises `ReportStaleVersionError`. Patched associations resolve as a
        publish's do (`ReportAssociationTargetNotFoundError`); the rest carry
        forward verbatim. New content writes a content object (`content`);
        otherwise the head's object is reused (`metadata`). A patch that
        changes nothing writes only an `update`/`no_op` receipt naming the head.
        Every refusal writes nothing. `creator` (WP05 A2) is the server-derived
        caller, written as version N+1's `authored_by_*` and manifest `author`;
        the root's creator never changes. New content is placed as `publish`
        places it (WP05 C4): its `put` follows the lock, the key check and every
        other refusal, the manifest bound included, and immediately precedes
        the first INSERT; a metadata-only update reuses the head's content object
        (inline or `managed_blob`, no new blob) and copies its search text.
        """

    @abstractmethod
    def transition(
        self,
        request: LifecycleRequest,
        *,
        principal_id: str,
        idempotency_key: str,
        recorded_at: datetime,
        correlation_id: str,
        audit_id: str,
        content_store: ReportContentStore | None = None,
    ) -> LifecycleResult:
        """Archive, delete (to the recoverable Trash) or restore a report (WP03 D7).

        Lock the root `FOR UPDATE` (`ReportNotFoundError`), settle the key as
        `update` does, require `lifecycle_revision == expected_lifecycle_revision`
        (`ReportStaleLifecycleRevisionError`), then decide with
        `decide_lifecycle_transition` (an illegal move raises the domain
        `ReportLifecycleRefusal`). Applied: one event at revision + 1 linked to
        its predecessor, the root cache moved, an `applied` receipt. Archive on
        `archived` is a `no_op` receipt at the current revision. No version,
        content, manifest or association row is ever touched or removed.

        WP05b B4: a `delete` of a report under a legal hold raises
        `ReportHeldError` after the lock, the key settle and the revision
        check, before the lifecycle decision; archive and restore are never
        gated by a hold.

        WP05b B4 trash preflight (H4): an applied `delete`, after the lifecycle
        decision and before any event, receipt or root write, verifies every
        content object any version of the report references -- inline rows
        recomputed from their stored bytes (decoded, and original for gzip,
        digest and byte count), `managed_blob` parts `verify`-ed through
        `content_store` (no store is a missing part). Any failure raises
        `ReportTrashPreflightError` and writes nothing. Archive and restore
        never preflight.
        """

    @abstractmethod
    def place_hold(
        self,
        request: HoldRequest,
        *,
        principal_id: str,
        idempotency_key: str,
        authority: CustodyAuthority,
        recorded_at: datetime,
        correlation_id: str,
        audit_id: str,
        preservation_store: ReportContentStore | None,
        content_store: ReportContentStore | None,
    ) -> HoldResult:
        """Place a legal hold on a report after sealing its preservation copy (WP05b B3/B5).

        One transaction, in this order: lock the root `FOR UPDATE` (missing or
        foreign -> `ReportNotFoundError`); the `place` event of this key, if
        any, replays its original result (`replayed=True`, nothing put or
        written) or, bound to another intent digest, raises
        `ReportIdempotencyConflictError`; `hold_revision` other than
        `expected_hold_revision` raises `ReportStaleHoldRevisionError`; an
        already held report raises `ReportHoldStateError`; no
        `preservation_store` raises `ReportPreservationUnavailableError`. Then
        the seal: every version (verified as a read verifies it), every
        distinct content object (inline recomputed from its row, `managed_blob`
        read verified from `content_store`), every lifecycle event; one
        preservation object per distinct content object and the seal are
        `put`, then every part verified and the seal read back byte-equal.
        Any failure raises `ReportPreservationError` and writes no row (the
        objects already put remain). Only then the `place` event and the
        root's hold cache. Allowed in every lifecycle state. `authority` is
        the attested operator pair the event records.
        """

    @abstractmethod
    def release_hold(
        self,
        request: HoldRequest,
        *,
        principal_id: str,
        idempotency_key: str,
        authority: CustodyAuthority,
        recorded_at: datetime,
        correlation_id: str,
        audit_id: str,
    ) -> HoldResult:
        """Release a report's legal hold (WP05b B3), keeping its preservation copy.

        The order of `place_hold` (lock, key, revision), then a report not held
        raises `ReportHoldStateError`; then the `release` event and the root's
        hold cache. No preservation object is read, written or removed.
        """

    @abstractmethod
    def hold_events(
        self, report_id: str, *, principal_id: str
    ) -> tuple[ReportHoldEventRecord, ...] | None:
        """The report's whole hold ledger, oldest first, or `None` if not found."""

    @abstractmethod
    def hold_seal_events(self) -> tuple[ReportHoldEventRecord, ...]:
        """Every `place` hold event (with its seal), across Principals, oldest first.

        **Unpartitioned on purpose**, as `known_managed_content_ids`: the
        preservation scan's orphan direction subtracts every sealed object of
        every Principal from the `preservation` namespace, and a partitioned
        answer would report every other Principal's copy as an orphan. Operator
        use from the reconciliation path only, never a request: its one caller
        is `scan_report_preservation`, reached only from the operator command's
        `preservation-verify` (pinned by a WP08 unit test).
        """

    @abstractmethod
    def set_retention(
        self,
        request: RetentionSetRequest,
        *,
        principal_id: str,
        idempotency_key: str,
        authority: CustodyAuthority,
        recorded_at: datetime,
        correlation_id: str,
        audit_id: str,
    ) -> RetentionResult:
        """Append one retention policy event for this Principal (WP05b B6).

        The key of this Principal, if already bound, replays its original
        event (`replayed=True`, nothing written) or, bound to another intent
        digest, raises `ReportIdempotencyConflictError`. Then the newest
        `policy_revision` (0 when none) must equal `expected_policy_revision`
        (else `ReportStalePolicyRevisionError`); the event is written at
        revision + 1 with the newest event's period as its previous period. A
        concurrent writer of the same revision loses at the unique constraint:
        a winner of the same key is replayed, any other is stale. Append-only;
        no row is ever updated or deleted. Nothing is enforced by a policy.
        """

    @abstractmethod
    def retention_policy(
        self, *, principal_id: str, history_limit: int = DEFAULT_RETENTION_HISTORY
    ) -> RetentionPolicyView:
        """This Principal's current policy and its newest-first history (limit 1..50)."""

    @abstractmethod
    def retention_eligibility_inputs(
        self, report_id: str, *, principal_id: str
    ) -> ReportEligibilityInputs | None:
        """One report's lifecycle state, hold cache and lifecycle ledger, or `None`.

        Foreign and missing are the same `None`. Reads only; never locks.
        """

    @abstractmethod
    def version_history(
        self,
        report_id: str,
        *,
        principal_id: str,
        after_version_id: str | None = None,
        page_size: int = 20,
        include_manifests: bool = False,
    ) -> ReportHistoryPage[ReportVersionSummary] | None:
        """One page of the report's versions, oldest first, or `None` if not found.

        `after_version_id` is the last item of the previous page; one that is
        not a version of this report raises `ReportValidationError("cursor")`.
        `page_size` is 1..50, at most 10 with manifests. Every listed version's
        manifest is rebuilt and compared (`ReportIntegrityError`). Lifecycle
        state is returned, not filtered.
        """

    @abstractmethod
    def lifecycle_history(
        self,
        report_id: str,
        *,
        principal_id: str,
        after_event_id: str | None = None,
        page_size: int = 20,
    ) -> ReportHistoryPage[ReportLifecycleEventRecord] | None:
        """One page of the report's lifecycle events, oldest first, or `None` if not found.

        The cursor and `page_size` rules are `version_history`'s (1..50).
        """

    @abstractmethod
    def catalog_page(
        self,
        *,
        principal_id: str,
        filters: CatalogFilters,
        query: SearchQuery | None,
        after: CatalogCursor | None,
        limit: int,
    ) -> tuple[CatalogEntry, ...]:
        """Up to `limit` of this Principal's reports at their HEAD version (WP04 C2-C8).

        `query` `None` is the list: order `(created_at DESC, report_id DESC)`.
        A `query` is a search: `websearch_to_tsquery('english', query.text)`
        matched against the HEAD version's `search_document` only, `rank =
        floor(ts_rank * 1e6)`, order `(rank DESC, created_at DESC, report_id
        DESC)`, each entry with its headline over `coalesce(summary, title)`.
        Ids compare in code-point order (`COLLATE "C"`). `after` is the keyset
        position: only rows strictly after it in that order (no TTL: a list
        position's keys never change, but a search position's rank is the HEAD
        version's, so an update between pages can skip or repeat an item, as can
        a head change that alters a filter match). Its `rank` must be
        set exactly when `query` is (else `CatalogCursorError`); its id may be
        any report id, standalone or legacy, since the `all` plane merges both
        in one order. Filters: `report_type` equality; `topics`/`tags` all-of
        (`@>`) on the head; `associated_with` an association of the head
        version; `lifecycle_state` in `lifecycle_states`; `created_*` on the
        root's `created_at`, half-open; `report_date_*` on the head, inclusive
        (NULL never matches a bound); `created_by` (WP05 A5) the root's
        `created_by_id`, exactly. `limit` is 1..101 (a page plus one, so
        the caller learns whether more follow). No count is computed. A
        foreign or nonexistent association target or cursor position simply
        yields no rows / skips none of another Principal's.
        """

    @abstractmethod
    def managed_content(self, *, principal_id: str) -> tuple[ManagedContentRecord, ...]:
        """Every `managed_blob` content row this Principal owns (WP05 C7), by content id.

        The row-to-object direction of the reconciliation scan: the facts each
        stored object is verified against. Never the content.
        """

    @abstractmethod
    def known_managed_content_ids(self) -> frozenset[str]:
        """Every `managed_blob` content id the database holds, across Principals.

        **The one unpartitioned read of this plane, on purpose**, exactly as
        `ManagedDocumentRepository.known_version_identifiers`: its subject is
        the reverse direction -- objects in the report content store that no
        row claims -- and a partitioned answer would report every other
        Principal's objects as orphans. Opaque identifiers only; operator use
        from the reconciliation path, never a request.
        """


class ManagedByteStore(ABC):
    """Durable storage for the bytes of managed document versions.

    **No method takes a path, and that absence is the port's whole security
    property.** Every operation names an opaque `mdver_…` or nothing at all; where
    the bytes actually live is derived by the implementation from that identifier.
    A port with a location parameter would put the choice of location on the
    caller, and the caller is where a traversal enters.

    Separate from `SourceProvider` rather than an extension of it, because
    `AGENTS.md` section 4 makes source providers and managed-document stores
    separate capabilities: the source port has no write method and must not gain
    one, and this port has no read of any source.
    """

    @abstractmethod
    def put(self, version_id: str, content: bytes) -> None:
        """Store `content` as the bytes of `version_id`, durably, exactly once.

        Returns only once the bytes and the name that reaches them are on the
        device. A second call for the same identifier raises: bytes are written
        once, and overwriting is the operation this plane does not have.
        """

    @abstractmethod
    def read(self, version_id: str) -> bytes:
        """Return the stored bytes of `version_id`, or raise."""

    @abstractmethod
    def has(self, version_id: str) -> bool:
        """Whether `version_id`'s bytes are present as a plain readable file."""

    @abstractmethod
    def stored_version_ids(self) -> tuple[str, ...]:
        """Every version identifier this store currently holds bytes for."""

    @abstractmethod
    def unreadable_entries(self) -> tuple[str, ...]:
        """Entries in the store that are not well-formed managed version objects."""

    @abstractmethod
    def put_manifest(self, content: bytes) -> None:
        """Store the backup manifest at this store's one fixed artifact location."""

    @abstractmethod
    def read_manifest(self) -> bytes:
        """Return the backup manifest this store holds."""


class ReportContentPart(StrEnum):
    """The parts of one stored report content object (WP05 C1).

    `decoded`: the decoded bytes the content digests name. `original`: the
    exact uploaded gzip bytes of a `gzip+base64` upload (absent for identity).
    """

    DECODED = "decoded"
    ORIGINAL = "original"


class ReportContentNamespace(StrEnum):
    """The closed set of report content store namespaces (WP05 C1).

    Each names one subdirectory of the store's root and admits only the object
    identifiers of its own kind: `content` admits `grcnt_` report content
    objects; `preservation` (WP05b B5) admits only `grprv_` preservation
    objects and seals. `transfer` (WP06 T13) is the directory the transfer
    staging adapter (`ReportTransferStaging`) keeps its chunks under, in the
    same root: staging only, NEVER a content-store namespace -- the report
    content store refuses to be constructed on it, so neither port can be
    pointed at the other's tree. Nothing else is a namespace.
    """

    CONTENT = "content"
    PRESERVATION = "preservation"
    TRANSFER = "transfer"


class ReportContentStoreError(PortError):
    """A report content store operation could not be performed. Names no path or value."""


class ReportContentMissingError(ReportContentStoreError):
    """A stored report content object or one of its parts is absent or not a readable file."""


class ReportContentIntegrityError(ReportContentStoreError):
    """A stored part's size or SHA-256 is not the one its row names.

    `mismatch` says which, `"size"` or `"digest"`, for the reconciliation
    scan; neither the stored nor the expected value is carried.
    """

    def __init__(self, mismatch: str) -> None:
        super().__init__(f"the stored report content part's {mismatch} is not the recorded one")
        self.mismatch = mismatch


class ReportContentStore(ABC):
    """Durable storage for report content above the inline threshold (WP05 C1).

    **No method takes a path.** Every operation names an opaque object
    identifier -- the content object's `grcnt_` id, which is its row's
    `blob_ref` -- or nothing; where the bytes live is derived by the
    implementation from that identifier, inside its configured root and
    namespace, exactly as `ManagedByteStore` derives a managed version's. A
    location parameter would put the choice of location on the caller, and
    the caller is where a traversal enters.

    Objects are written once: `put` is an exclusive create, and nothing here
    overwrites, repairs or deletes one.
    """

    @abstractmethod
    def put(self, object_id: str, *, decoded: bytes, original: bytes | None) -> None:
        """Store one object's parts durably, exactly once.

        `original` is the uploaded gzip bytes, or `None` (identity content has
        no separate original). Returns only once every part is on the device,
        re-read and verified against the bytes given, under its final name. An
        identifier already stored raises `ReportContentStoreError`; so does
        any write failure, after which nothing of this call remains.
        """

    @abstractmethod
    def read(
        self,
        object_id: str,
        part: ReportContentPart,
        *,
        expected_sha256: str,
        expected_byte_count: int,
    ) -> bytes:
        """The verified bytes of one part.

        Absent (or not a plain file) raises `ReportContentMissingError`; a size
        or digest other than the expected ones `ReportContentIntegrityError`.
        Bytes that do not match are never returned.
        """

    @abstractmethod
    def verify(
        self,
        object_id: str,
        part: ReportContentPart,
        *,
        expected_sha256: str,
        expected_byte_count: int,
    ) -> None:
        """`read`'s checks, streamed, returning nothing. Raises as `read` does."""

    @abstractmethod
    def read_range(
        self,
        object_id: str,
        part: ReportContentPart,
        *,
        offset: int,
        length: int,
        expected_sha256: str,
        expected_byte_count: int,
    ) -> bytes:
        """The bytes `[offset, offset + length)` of one part, the WHOLE part verified (WP06 T15).

        Streams the entire part through the size and SHA-256 checks `read`
        makes and keeps only the requested range, so memory is O(`length`);
        the range is cut at the part's end (`offset == expected_byte_count`
        gives `b""`). Bytes of a part that does not verify are never returned:
        raises as `read` does, wherever in the part the damage is. `offset`
        (an `int`, `0 <= offset <= expected_byte_count`) and `length` (an
        `int` >= 1) outside their bounds raise `ReportContentStoreError`.
        """

    @abstractmethod
    def has(self, object_id: str) -> bool:
        """Whether an object of this identifier is present."""

    @abstractmethod
    def stored_object_ids(self) -> tuple[str, ...]:
        """Every well-formed object identifier this store holds, sorted."""

    @abstractmethod
    def unreadable_entries(self) -> tuple[str, ...]:
        """Store entries that are not well-formed objects or parts, for the operator."""

    def stale_temporaries(self) -> tuple[str, ...]:
        """The store's own `put` temporaries left by a process killed mid-put, sorted.

        Informational (Reports Modernization WP08, WP05b corrective n2): never an
        unreadable entry, never removed by the store. A store that writes no
        temporaries has none, which is this default.
        """
        return ()


class ReportTransferStagingError(PortError):
    """A transfer staging operation could not be performed (WP06 T13).

    Names no path, identifier or value; the application answers it as
    `internal_error`.
    """


class ReportTransferStaging(ABC):
    """Where a transfer session's chunks wait until the session is consumed (WP06 T13).

    A separate port from `ReportContentStore`, which keeps NO delete: staging
    is transient by design, and `discard` exists only here. **No method takes
    a path**: a session is named by its `grxfr_` identifier (only that kind is
    admitted) and a chunk by its sequence and SHA-256; the location is derived
    by the implementation under a constant `transfer` directory of its root,
    so nothing here can name a content or preservation object.

    A chunk is written once (an exclusive create, named by sequence AND
    digest, so a retry with different bytes never overwrites); an identical
    chunk already present (a crashed attempt) is verified and accepted.
    """

    @abstractmethod
    def put_chunk(self, session_id: str, sequence: int, *, chunk_sha256: str, data: bytes) -> None:
        """Stage one chunk durably: on the device, re-read and verified, under its final name.

        `chunk_sha256` must be the SHA-256 hex of `data`. Any failure raises
        `ReportTransferStagingError`.
        """

    @abstractmethod
    def read_chunk(
        self, session_id: str, sequence: int, *, chunk_sha256: str, expected_byte_count: int
    ) -> bytes:
        """One staged chunk's bytes, verified (size, digest); else `ReportTransferStagingError`."""

    @abstractmethod
    def has_session(self, session_id: str) -> bool:
        """Whether anything is staged for this session."""

    @abstractmethod
    def staged_session_ids(self) -> tuple[str, ...]:
        """Every well-formed staged session identifier, sorted (for the GC)."""

    @abstractmethod
    def unreadable_entries(self) -> tuple[str, ...]:
        """Staging entries that are not well-formed sessions or chunks, for the operator."""

    @abstractmethod
    def discard(self, session_id: str) -> bool:
        """Remove one session's staged chunks and its directory; `True` if anything was removed.

        Idempotent: an absent session is `False`. Removes only well-formed
        chunk files (and their temporaries) of that session; anything else is
        left in place and reported by `unreadable_entries`.
        """


# --- Reports Modernization WP06 (B3/B5): the transfer session repository -----


class ReportTransferNotFoundError(UnknownScopeError):
    """The named transfer session is not usable by this caller (WP06 T5).

    ONE answer for every reason: absent, another Principal's, another
    client's, expired (`expires_at <= now`, whatever its state says), aborted,
    consumed, a malformed identifier, or a wrong/consumed content token. It
    carries no attribute that says which, and its message names nothing. A
    subclass of `UnknownScopeError`, so it answers the bare `not_found`.
    """

    def __init__(self) -> None:
        super().__init__("the transfer session was not found")


class ReportTransferConflictError(PortError):
    """An operation on the caller's OWN live session conflicts with its state (WP06 T5/T8/T9).

    `detail` is one of `transfer_chunk_conflict`, `transfer_sequence`,
    `transfer_state` or `transfer_incomplete`: a stable code, never a value.
    Nothing was written.
    """

    DETAILS: ClassVar[frozenset[str]] = frozenset(
        {"transfer_chunk_conflict", "transfer_sequence", "transfer_state", "transfer_incomplete"}
    )

    def __init__(self, detail: str) -> None:
        if detail not in self.DETAILS:  # pragma: no cover - a programming error
            raise ValueError("unknown transfer conflict detail")
        super().__init__(f"transfer conflict: {detail}")
        self.detail: Final = detail


class ReportTransferQuotaError(PortError):
    """A begin would exceed the owner's live-session quotas (WP06 T6). Nothing was written.

    Answered as `rate_limited` (`transfer_quota`). Names no count or session.
    """

    def __init__(self) -> None:
        super().__init__("the transfer session quota is exhausted")


class ReportTransferDigestError(PortError):
    """The staged bytes are not the declaration: whole size or SHA-256 differs (WP06 T9).

    Answered as invalid_request `transfer` `digest_mismatch`. Nothing was written.
    """

    def __init__(self) -> None:
        super().__init__("the staged transfer bytes are not the declared ones")


@dataclass(frozen=True, slots=True)
class TransferSession:
    """One transfer session row, as the repository read it (WP06 B3).

    Every declaration fact, the state and its timestamps. The content token's
    stored digest is kept for the consumption comparison but never in `repr`;
    the raw token is never stored anywhere.
    """

    session_id: str
    owner_principal_id: str
    client_ref: str
    state: TransferState
    format: ContentFormat
    encoding: ContentEncoding
    declared_byte_count: int
    declared_sha256: str
    chunk_byte_limit: int
    received_byte_count: int
    idempotency_key: str
    intent_digest: str
    created_at: datetime
    expires_at: datetime
    finalized_at: datetime | None
    consumed_content_id: str | None
    consumed_at: datetime | None
    content_token_digest: str | None = field(default=None, repr=False)

    @property
    def ttl_seconds(self) -> int:
        """The declared lifetime (`expires_at - created_at`, whole seconds)."""
        return int((self.expires_at - self.created_at).total_seconds())

    @property
    def declaration(self) -> TransferDeclaration:
        """What begin declared, rebuilt (validated) from the row."""
        return TransferDeclaration(
            format=self.format,
            encoding=self.encoding,
            byte_count=self.declared_byte_count,
            sha256=self.declared_sha256,
            ttl_seconds=self.ttl_seconds,
        )

    @property
    def chunk_count(self) -> int:
        """How many chunks complete the declaration (T2)."""
        return transfer_chunk_count(self.declared_byte_count)

    @property
    def complete(self) -> bool:
        """Whether every declared byte has been received."""
        return self.received_byte_count == self.declared_byte_count

    def usable_at(self, now: datetime) -> bool:
        """T5: open or finalized and not yet expired at `now`."""
        return self.state in (TransferState.OPEN, TransferState.FINALIZED) and (
            self.expires_at > now
        )


@dataclass(frozen=True, slots=True)
class TransferChunk:
    """One ledger row of a transfer session: a received chunk's facts, never its bytes."""

    session_id: str
    sequence: int
    byte_offset: int
    byte_count: int
    chunk_sha256: str
    received_at: datetime


@dataclass(frozen=True, slots=True)
class TransferBegin:
    """What one `ReportTransferRepository.begin` did (WP06 T6, T7', review R1 #1).

    `session` is the new or replayed session; `replayed` whether it is the
    keyed original. `reaped_session_ids` are the owner's sessions this begin
    moved from open/finalized to `expired` because their time had passed (at
    most `TRANSFER_BEGIN_REAP_LIMIT`, plus the keyed one): their staging is
    the caller's to discard, and only AFTER the transaction committed.
    """

    session: TransferSession
    replayed: bool
    reaped_session_ids: tuple[str, ...] = ()


class ReportTransferRepository(ABC):
    """The transfer sessions and their chunk ledger, inside one transaction (WP06 B3).

    **Every method but the three GC queries is scoped by BOTH the
    authenticated `principal_id` and the caller's `client_ref`** (T4): a
    session of another Principal or another client answers exactly what an
    absent one answers, `ReportTransferNotFoundError` (T5). `now` is always
    passed in, never read from the database clock, so expiry is one decision
    the caller made. No method deletes a row; nothing here writes
    `knowledge.intelligence_*`.

    Order of a request (the caller's): `begin`; or `lock_usable` (the row
    `FOR UPDATE`) and then `append_chunk` / `staged_bytes` + `finalize`; or
    `claim_for_consumption` (lock + token) and, once the content row exists in
    the same transaction, `mark_consumed`; or `abort`.
    """

    @abstractmethod
    def begin(
        self,
        declaration: TransferDeclaration,
        *,
        principal_id: str,
        client_ref: str,
        idempotency_key: str,
        now: datetime,
    ) -> TransferBegin:
        """Open a session, or replay the one this key opened (a `TransferBegin`).

        Serialized per owner (`pg_advisory_xact_lock`). Under that lock and
        BEFORE the keyed lookup and the quota count, the owner's sessions (of
        every client) that are open or finalized but expired by time
        (`expires_at <= now`) are moved to `expired`, oldest first, at most
        `TRANSFER_BEGIN_REAP_LIMIT` of them; their ids are returned as
        `reaped_session_ids` so the caller discards their staging after the
        commit (a rolled-back begin reaped nothing). Hence an owner's staging
        on disk is bounded by its live quota (8 sessions, 64 MiB declared)
        plus the sessions that ended with no later begin of that owner and no
        transfer GC since (and any whose post-commit discard failed). The key (owner,
        client_ref, idempotency_key) binds only a live session (T7'): a live,
        unexpired session under the key with the same `intent_digest` replays
        (no new row); with another digest is `ReportIdempotencyConflictError`.
        A session under the key that is open or finalized but expired by time
        is reaped by the same step (and is moved to `expired`, and reported
        reaped, even past the reap limit); it, and any consumed, aborted or
        expired one, leaves the key free, so the begin opens a NEW session. A new
        session must fit the T6 quotas, else `ReportTransferQuotaError`.
        """

    @abstractmethod
    def lock_usable(
        self, session_id: str, *, principal_id: str, client_ref: str, now: datetime
    ) -> TransferSession:
        """Lock the caller's open or finalized, unexpired session `FOR UPDATE`.

        Every other case (absent, foreign owner, other client, expired,
        aborted, consumed, malformed id) is `ReportTransferNotFoundError`.
        """

    @abstractmethod
    def chunks(self, session_id: str, *, principal_id: str) -> tuple[TransferChunk, ...]:
        """The session's ledger rows, ordered by sequence (Principal-scoped)."""

    @abstractmethod
    def append_chunk(
        self,
        session: TransferSession,
        *,
        sequence: int,
        chunk_sha256: str,
        data: bytes,
        staging: ReportTransferStaging,
        now: datetime,
    ) -> tuple[TransferChunk, bool]:
        """Admit chunk `sequence` of a session the caller locked: `(chunk, replayed)`.

        `transfer_state` on a finalized session; the T2 size rules
        (`ReportValidationError("chunk", "too_large" | "size")`); the digest
        (`("chunk_sha256", "digest_mismatch")`); a ledger row for the sequence
        replays when identical, else `transfer_chunk_conflict`; a sequence
        other than the ledger length is `transfer_sequence`. Then the chunk is
        staged BEFORE the ledger INSERT, and the session's received count moves.
        """

    @abstractmethod
    def staged_bytes(self, session: TransferSession, *, staging: ReportTransferStaging) -> bytes:
        """Every ledger chunk from staging (each verified), concatenated.

        The whole size and SHA-256 must be the declaration's, else
        `ReportTransferDigestError`; a staging failure is
        `ReportTransferStagingError`.
        """

    @abstractmethod
    def finalize(
        self, session: TransferSession, *, token_digest: str, now: datetime
    ) -> TransferSession:
        """Move the caller's locked open, complete session to `finalized` with the token digest.

        `transfer_state` if already finalized; `transfer_incomplete` if bytes
        are missing. The caller validated the content first.
        """

    @abstractmethod
    def claim_for_consumption(
        self,
        session_id: str,
        content_token: str,
        *,
        principal_id: str,
        client_ref: str,
        now: datetime,
    ) -> TransferSession:
        """Lock the caller's finalized session whose token digest matches `content_token`.

        Every failure (`lock_usable`'s, not finalized, a malformed or wrong
        token) is the one `ReportTransferNotFoundError`.
        """

    @abstractmethod
    def mark_consumed(
        self, session: TransferSession, *, content_id: str, now: datetime
    ) -> TransferSession:
        """Move a claimed session to `consumed`, naming the content row (already written)."""

    @abstractmethod
    def abort(
        self, session_id: str, *, principal_id: str, client_ref: str, now: datetime
    ) -> tuple[TransferSession, bool]:
        """Abort the caller's open or finalized session; its own aborted one replays.

        Expired, consumed, foreign or absent is `ReportTransferNotFoundError`.
        """

    @abstractmethod
    def expire_due(self, *, now: datetime, limit: int) -> tuple[str, ...]:
        """GC (T19): move up to `limit` open/finalized sessions due at `now` to `expired`.

        **Not Principal-scoped, on purpose**, as `known_managed_content_ids`:
        an operator sweep over every owner (`FOR UPDATE SKIP LOCKED`, so a
        session a request holds is left for the next run), ordered by
        `expires_at`. Returns the opaque ids moved; operator use only.
        """

    @abstractmethod
    def terminal_session_ids(self, session_ids: Iterable[str]) -> frozenset[str]:
        """GC: which of `session_ids` are consumed, aborted or expired. Not Principal-scoped."""

    @abstractmethod
    def known_session_ids(self, session_ids: Iterable[str]) -> frozenset[str]:
        """GC: which of `session_ids` have a row at all (orphan detection). Not Principal-scoped."""


# --- WP-TM-02: canonical Task mutation, receipts, idempotency, concurrency --
#
# Deliberately **not** a method added to the existing `UnitOfWork` at the time
# this section was written, and deliberately not `ContinuityRepository`.
# `ContinuityRepository` is the WP-11 two-state `Task`'s port, reached by the
# capability dispatcher `ApplicationService.invoke` already serves. Wiring the
# richer `domain.task.task.Task` into that same dispatcher and its shared
# transaction was explicitly deferred past WP-TM-02 — WP-TM-01's own deferral
# note names "wiring the new domain into ... the application-service layer"
# as such — so adding a property to `UnitOfWork` in WP-TM-02 would have reached
# past what that package did and would have forced every existing fake that
# implements `UnitOfWork` to grow a method it had no use for yet.
#
# `TaskManagementUnitOfWork` is therefore its own transaction boundary, over its
# own repository, following the identical shape `UnitOfWork` already
# establishes: a context manager that commits on success and rolls back on
# exception, handing out one repository bound to the connection it opened.
#
# **WP-TM-03 is the wiring that comment deferred, and only the read half of
# it.** This package gives `Capability.TASKS_*` a dispatch seat in
# `ApplicationService.invoke`, which means the read handlers now run inside
# the one shared transaction every other capability's handler already runs
# in — the same argument `managed_documents` recorded for its own reversal of
# WP-27's separation. `UnitOfWork.tasks` below reaches this same
# `TaskManagementRepository`, unchanged in shape; `TaskManagementUnitOfWork`
# is left in place rather than deleted, because WP-TM-02's own mutation
# service (`application.tasks.TaskManagementService`) still opens it directly
# and is not itself reached from `invoke` yet — wiring *mutation* through the
# shared dispatcher remains WP-TM-04's job, not this one's.


class TaskManagementRepository(ABC):
    """`knowledge.tasks` and `knowledge.task_history`, inside one transaction.

    Every method takes `principal_id` and it is the authenticated caller's
    partition, exactly as `ContinuityRepository` states for the two-state
    model: a task belonging to another Principal is answered as an absent one.

    **`get_for_update` is the read every mutation attempt runs first.** Reading
    the row inside the same transaction that will conditionally write it, under
    a row lock the implementation is asked to hold for the rest of the
    transaction, is what keeps the optimistic-concurrency comparison honest
    against a second writer racing between the read and the write — the
    isolation this port asks of its implementation, stated once here rather
    than left to be assumed true of whichever adapter is composed in.
    """

    @abstractmethod
    def get_for_update(self, principal_id: str, task_id: str) -> TaskAggregate | None:
        """One task in this Principal's partition, row-locked for this transaction, or `None`."""

    @abstractmethod
    def insert_task(self, task: TaskAggregate) -> None:
        """Insert one newly created task row."""

    @abstractmethod
    def update_task(self, task: TaskAggregate) -> None:
        """Overwrite the mutable columns of an existing task row with `task`'s values."""

    @abstractmethod
    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskHistoryEntry | None:
        """The one prior mutation receipt recorded under this key, or `None`.

        `task_history_idempotency_key_is_unique_per_principal` is what makes
        this a lookup rather than a search: at most one row can ever match a
        given `(principal_id, idempotency_key)` pair.
        """

    @abstractmethod
    def insert_history(self, entry: TaskHistoryEntry) -> None:
        """Append one mutation receipt. Never updated, never deleted."""

    def find_bulk_by_preview_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskBulkOperation | None:
        """A prior preview under this Principal/key, if any."""
        raise NotImplementedError

    def find_bulk_by_confirm_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskBulkOperation | None:
        """A prior confirmation under this Principal/key, across all operations."""
        raise NotImplementedError

    def get_bulk_for_update(
        self, principal_id: str, bulk_operation_id: str
    ) -> TaskBulkOperation | None:
        """One Principal-owned bulk row, locked through the transaction."""
        raise NotImplementedError

    def insert_bulk(self, operation: TaskBulkOperation) -> None:
        """Persist one content-free preview ledger row."""
        raise NotImplementedError

    def confirm_bulk(self, operation: TaskBulkOperation) -> None:
        """Persist the terminal receipt fields for a confirmed operation."""
        raise NotImplementedError

    # --- WP-TM-03: the read plane -------------------------------------------
    #
    # The four methods below answer `tasks.read`/`list`/`search`/`history` and
    # are deliberately **not** locking. `get_for_update` above exists because a
    # mutation attempt has to compare against, and then overwrite, the exact
    # row it locked; none of these four ever writes anything back, so there is
    # nothing for a lock to protect and taking one would only hold other
    # writers behind a request that was only ever going to look.

    @abstractmethod
    def get(self, principal_id: str, task_id: str) -> TaskAggregate | None:
        """One task in this Principal's partition, unlocked, or `None`.

        The read `ReadTask` (`tasks.read`) runs. A task belonging to another
        Principal is answered exactly as an absent one — `principal_id` is
        part of the lookup key, not a filter applied after the fact, so there
        is no code path in which this method can observe that a differently
        owned row exists at all.
        """

    @abstractmethod
    def list_tasks(
        self,
        principal_id: str,
        *,
        lifecycle_state: TaskLifecycleState | None = None,
        priority: TaskPriority | None = None,
        archive_mode: TaskArchiveMode = TaskArchiveMode.EXCLUDE,
        after: str | None = None,
        work_view: TaskWorkView | None = None,
        work_start: datetime | None = None,
        work_end: datetime | None = None,
        work_now: datetime | None = None,
        project_id: str | None = None,
        limit: int,
    ) -> tuple[TaskAggregate, ...]:
        """One bounded page of this Principal's own tasks, newest created first.

        `lifecycle_state`, `priority`, and `project_id`, when given, are exact
        matches — a structured filter, not the lexical one `search` performs.
        `project_id` is applied inside the Principal predicate; omitting it
        leaves the page unscoped by Project. Archived tasks are excluded
        unless `archive_mode` is `only`, for the same reason
        `ListManagedDocuments` excludes archived documents: a caller who wants
        a withdrawn task back has to ask for it by name.
        """

    @abstractmethod
    def search(
        self,
        principal_id: str,
        query: str,
        limit: int,
        *,
        after: str | None = None,
        archive_mode: TaskArchiveMode = TaskArchiveMode.EXCLUDE,
        work_view: TaskWorkView | None = None,
        work_start: datetime | None = None,
        work_end: datetime | None = None,
        work_now: datetime | None = None,
    ) -> tuple[TaskAggregate, ...]:
        """One bounded page of this Principal's own tasks whose title matches `query`.

        A case-insensitive substring match against `title`, the one free-text
        field `domain.task.task.Task` carries — `ILIKE`, executed by
        PostgreSQL, and never a vector or embedding search, which stays behind
        an abstraction and a benchmark gate under `AGENTS.md` section 4 rather
        than becoming an MCV prerequisite.
        """

    @abstractmethod
    def list_history(
        self, principal_id: str, task_id: str, limit: int, *, after: str | None = None
    ) -> tuple[TaskHistoryEntry, ...]:
        """One bounded page of one task's append-only mutation record, oldest first.

        Ordered the opposite of `list_tasks`, on purpose: a history answers how
        a task got here, and the useful order for that is the one events
        actually happened in. Scoped by `principal_id` in the same lookup-key
        sense `get` is — a history entry for a task belonging to another
        Principal is unreachable, not merely filtered out.
        """

    @abstractmethod
    def latest_applied_terminal_history(
        self, principal_id: str, task_id: str
    ) -> TaskHistoryEntry | None:
        """Latest applied terminal lifecycle receipt for a Principal-owned Task."""

    def get_follow_up_for_commitment(
        self, principal_id: str, commitment_id: str
    ) -> TaskAggregate | None:
        """The deterministic follow-up Task for one Principal-owned Commitment, if present."""
        raise NotImplementedError

    def follow_ups_for_commitments(
        self, principal_id: str, commitment_ids: Sequence[str]
    ) -> Mapping[str, TaskAggregate]:
        """`get_follow_up_for_commitment` for a set of Commitments, in one statement.

        Record lineage S4 section 7.3: a `commitments.v2.waiting_on` page reads
        its follow-up Tasks once, whatever its size. Keyed by Commitment, holding
        only Commitments that have one; each value is the Task the single read
        would answer.
        """
        raise NotImplementedError

    # --- WP-TUX-01: append-only Task comments --------------------------------
    #
    # Comments are their own immutable receipts. They do not advance
    # `Task.version` and do not write `task_history`. Application dispatch of
    # comment commands is owned elsewhere; this port only names the persistence
    # surface the repository must provide.

    def find_comment_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskComment | None:
        """The one prior comment recorded under this Principal/key, or `None`."""
        raise NotImplementedError

    def create_comment(self, comment: TaskComment) -> TaskComment:
        """Insert one comment, or return the prior row for the same Principal/key."""
        raise NotImplementedError

    def list_comments(
        self,
        principal_id: str,
        task_id: str,
        *,
        after: str | None = None,
        limit: int,
    ) -> tuple[TaskComment, ...]:
        """One bounded page of comments for a Principal-owned Task, oldest first."""
        raise NotImplementedError


class TaskManagementUnitOfWork(ABC):
    """One transaction over the task-management tables, and the repository inside it.

    The identical shape `UnitOfWork` establishes, held as a separate port for
    the reason given in the section comment above this class.
    """

    @abstractmethod
    def __enter__(self) -> TaskManagementUnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    @abstractmethod
    def tasks(self) -> TaskManagementRepository:
        """The task-management repository, inside this transaction."""

    @property
    def record_events(self) -> RecordEventStager:
        """This transaction's Record Event buffer (WP-RE-01).

        A refusing default rather than an abstract member, on the precedent of
        `reenrichment` above: an in-memory double or evaluation harness that
        never commits a canonical change need not carry a buffer. The refusal
        is fail-closed -- an emitter that stages against a unit of work without
        a buffer raises inside the transaction, so the canonical change rolls
        back with it rather than committing with no event. Every SQL unit of
        work overrides this, and nothing may catch the refusal to skip staging.
        """
        raise NotImplementedError


# --- WP-TM-05: Commitment/Waiting-On/Follow-Up -----------------------------
#
# `CommitmentManagementRepository`/`CommitmentManagementUnitOfWork` mirror
# `TaskManagementRepository`/`TaskManagementUnitOfWork` method-for-method,
# over `knowledge.commitments`/`knowledge.commitment_history` instead of
# `knowledge.tasks`/`knowledge.task_history`. There is no `WaitingOn`
# repository here and there will not be one: "what am I waiting on" is a
# derived read the application layer assembles from `list_commitments` and
# `TaskManagementRepository.list_tasks`/`get`, per the operator-approved
# scope's explicit refusal of a separate WaitingOn store.


@dataclass(frozen=True, slots=True)
class CounterpartyOption:
    """A current counterparty Entity (`person` or `organization`) and its display label."""

    entity_id: str
    display_name: str

    def __post_init__(self) -> None:
        validate_identifier(self.entity_id, IdKind.ENTITY)
        if not self.display_name.strip():
            raise ValueError("a counterparty display name is not blank")


@dataclass(frozen=True, slots=True)
class CommitmentReferenceOwners:
    """Which stored Commitment references name this Principal's own records (S4 7.3).

    `projects` are the given Project ids that are this Principal's Projects;
    `situation_kinds` maps each given Situation id that is this Principal's
    Situation to its `kind` (`context` or `issue_workstream`). An id that names
    another Principal's record, or nothing, is in neither.
    """

    projects: frozenset[str]
    situation_kinds: Mapping[str, str]


class CommitmentManagementRepository(ABC):
    """`knowledge.commitments` and `knowledge.commitment_history`, inside one transaction.

    Every method takes `principal_id` and it is the authenticated caller's
    partition, exactly as `TaskManagementRepository` states for the task
    plane: a commitment belonging to another Principal is answered as an
    absent one.
    """

    @abstractmethod
    def get_for_update(self, principal_id: str, commitment_id: str) -> CommitmentAggregate | None:
        """One commitment in this Principal's partition, row-locked for this transaction, or `None`.

        `None` when it is absent from this Principal's partition, exactly as
        `TaskManagementRepository.get_for_update` treats an absent task.
        """

    @abstractmethod
    def get(self, principal_id: str, commitment_id: str) -> CommitmentAggregate | None:
        """One commitment in this Principal's partition, unlocked, or `None`."""

    def serialize_counterparty(self, principal_id: str, entity_id: str) -> None:
        """Hold the Entity-mutation scope lock on `entity_id` for this transaction.

        Taken by a Commitment write that names a counterparty, before it checks
        that the Entity is current, so the write and an identity merge of that
        Entity serialize: a merge that locked first is seen as a no-longer-current
        counterparty, and one arriving later sees the Commitment and is refused.
        In-memory repositories have no concurrent writer and do nothing.
        """
        return None

    def counterparty(self, principal_id: str, entity_id: str) -> CounterpartyOption | None:
        """One current counterparty Entity label in this Principal's partition.

        Current means `status = 'active'` and `entity_type` is `person` or
        `organization`. The display name is mutable presentation metadata;
        callers retain and submit ``entity_id`` as the stable identity.
        ``None`` deliberately covers absent, wrong-type, no-longer-current
        (inactive, historical, merged-away or archived), and another
        Principal's Entity alike.
        """
        return None

    def list_counterparties(
        self, principal_id: str, *, limit: int
    ) -> tuple[CounterpartyOption, ...]:
        """A bounded alphabetical picker projection of current counterparty Entities.

        This is presentation support for the existing Commitment capability,
        not a new identity write path. Implementations must filter by the
        authenticated Principal before ordering or limiting.
        """
        return ()

    @abstractmethod
    def list_commitments(
        self,
        principal_id: str,
        *,
        direction: CommitmentDirection | None = None,
        state: CommitmentState | None = None,
        evidence_state: ContinuityEvidenceState | None = None,
        work_view: CommitmentWorkView | None = None,
        work_start: datetime | None = None,
        work_end: datetime | None = None,
        after: str | None = None,
        limit: int,
        project_ids: Sequence[str] | None = None,
    ) -> tuple[CommitmentAggregate, ...]:
        """One bounded page of this Principal's own commitments, newest created first.

        `direction`, `state`, and `evidence_state`, when given, are exact matches — the same
        structured-filter shape `TaskManagementRepository.list_tasks` gives
        `lifecycle_state`/`priority`. `project_ids` (record lineage S4 section
        7.3, `commitments.v2.*` only) keeps the rows whose stored `project_id` is
        one of them, inside the same order and keyset; `None` is no filter.
        """

    @abstractmethod
    def insert_commitment(self, commitment: CommitmentAggregate) -> None:
        """Insert one newly created commitment row."""

    @abstractmethod
    def update_commitment(self, commitment: CommitmentAggregate) -> None:
        """Overwrite the mutable columns of an existing commitment row with `commitment`'s values.

        The identical shape `TaskManagementRepository.update_task` gives.
        """

    @abstractmethod
    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> CommitmentHistoryEntry | None:
        """The one prior mutation receipt recorded under this key, or `None`."""

    @abstractmethod
    def insert_history(self, entry: CommitmentHistoryEntry) -> None:
        """Append one mutation receipt. Never updated, never deleted."""

    @abstractmethod
    def list_history(
        self, principal_id: str, commitment_id: str, limit: int, *, after: str | None = None
    ) -> tuple[CommitmentHistoryEntry, ...]:
        """One bounded page of one commitment's append-only mutation record, oldest first."""

    def search(
        self,
        principal_id: str,
        query: str,
        limit: int,
        *,
        after: str | None = None,
        direction: CommitmentDirection | None = None,
        state: CommitmentState | None = None,
        work_view: CommitmentWorkView | None = None,
        work_start: datetime | None = None,
        work_end: datetime | None = None,
        project_ids: Sequence[str] | None = None,
    ) -> tuple[CommitmentAggregate, ...]:
        """One bounded lexical page over summaries, optionally after an opaque row ID.

        `project_ids` filters as `list_commitments` states (S4 section 7.3).
        """
        raise NotImplementedError

    def counterparties(
        self, principal_id: str, entity_ids: Sequence[str]
    ) -> Mapping[str, CounterpartyOption]:
        """`counterparty` for a set of Entities, in one statement (S4 section 7.3).

        Keyed by Entity, holding only those `counterparty` would answer; a v2
        page reads its counterparty projections once, whatever its size.
        """
        raise NotImplementedError

    def reference_owners(
        self,
        principal_id: str,
        *,
        project_ids: Sequence[str],
        situation_ids: Sequence[str],
    ) -> CommitmentReferenceOwners:
        """Which of these ids name this Principal's Projects and Situations, in one statement.

        Record lineage S4 section 7.3 (D-16): `commitments.project_id` and
        `situation_id` carry global foreign keys, so a stored id may name
        another Principal's record; a v2 view shows only an owned one. The
        Situation's `kind` comes back in the same statement (section 6.2,
        R4-F17). Also the one statement that checks a `project_ids` filter.
        """
        raise NotImplementedError


class CommitmentManagementUnitOfWork(ABC):
    """One transaction over the commitment-management tables, and the repository inside it.

    The identical shape `TaskManagementUnitOfWork` establishes.
    """

    @abstractmethod
    def __enter__(self) -> CommitmentManagementUnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    @abstractmethod
    def commitments(self) -> CommitmentManagementRepository:
        """The commitment-management repository, inside this transaction."""

    @property
    def record_events(self) -> RecordEventStager:
        """This transaction's Record Event buffer (WP-RE-01).

        A refusing default rather than an abstract member, on the precedent of
        `reenrichment` above: an in-memory double or evaluation harness that
        never commits a canonical change need not carry a buffer. The refusal
        is fail-closed -- an emitter that stages against a unit of work without
        a buffer raises inside the transaction, so the canonical change rolls
        back with it rather than committing with no event. Every SQL unit of
        work overrides this, and nothing may catch the refusal to skip staging.
        """
        raise NotImplementedError


# PC-CM-IMP-WP02. `ConstraintManagementRepository`/`ConstraintManagementUnitOfWork`
# mirror the commitment pair above over the Project Controls Constraint plane.
# Two differences are deliberate and are the reason this is a separate seam
# rather than a widening of an existing one:
#
# 1. **Every method names `principal_id` as its own first argument**, writes
#    included. The commitment adapter reads `commitment.principal_id` off the
#    aggregate it is handed; here the partition is the authenticated caller's
#    and is never taken from the payload, so a record built with another
#    Principal's identifier cannot re-home itself by being written.
# 2. **Listing, search, the history page and the overview arrived with WP03.**
#    WP02 deliberately shipped none of them, because a repository that could
#    answer them would have been a disclosure surface WP02 had no read service
#    to bound. The ten read methods at the end of the repository below are that
#    plane, and every one of them is called by `application.constraints.
#    ConstraintReadService`. They are read-only in the strict sense: none takes
#    a row lock, none writes, and none exists for the relationship, evidence or
#    sync families beyond reading what is already stored.
#
#    Still absent, and still deliberately: there is no allocation, publish,
#    close, void, or reopen. The persistence seam stores what a service decided
#    (WP06), and decides nothing itself.


class ConstraintManagementRepository(ABC):
    """The Constraint Management tables, inside one transaction.

    `principal_id` is the authenticated caller's partition on every method: a
    Constraint, Category, revision, or receipt belonging to another Principal is
    answered as an absent one, never as a refusal that would disclose it exists
    (CM-BE-AC-132).
    """

    @abstractmethod
    def get_project_settings(
        self, principal_id: str, project_id: str
    ) -> ConstraintProjectSettings | None:
        """This Principal's Constraint settings for one Project, or `None`."""

    @abstractmethod
    def insert_project_settings(
        self, principal_id: str, settings: ConstraintProjectSettings
    ) -> None:
        """Insert the one settings row for a Project. `(principal_id, project_id)` is its key."""

    @abstractmethod
    def update_project_settings(
        self, principal_id: str, settings: ConstraintProjectSettings
    ) -> None:
        """Overwrite the mutable columns of an existing settings row."""

    @abstractmethod
    def get_project_settings_for_update(
        self, principal_id: str, project_id: str
    ) -> ConstraintProjectSettings | None:
        """The same row as `get_project_settings`, `SELECT ... FOR UPDATE`, or `None`.

        Read this when the settings row is about to be written, so a concurrent
        configure of the same Project cannot interleave between the version this
        one read and the version it writes. `None` still means only "no settings
        row", never "not your Project": ownership was established by
        `ProjectRepository.lock_project` before this method was called, and an
        absent row is the ordinary state of a Project nobody has configured yet.
        """

    @abstractmethod
    def get_project_settings_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintProjectSettingsHistoryEntry | None:
        """This Principal's settings-configure receipt for `idempotency_key`, or `None`.

        The key is unique within the Principal, so this answers at most one row.
        Comparing its `request_digest` with the digest of the request in hand is
        what separates a replay (same digest, return the stored snapshot) from a
        conflict (same key, different intent) — this method makes no such
        judgement itself.
        """

    @abstractmethod
    def insert_project_settings_history(
        self, principal_id: str, entry: ConstraintProjectSettingsHistoryEntry
    ) -> None:
        """Append one settings-configure receipt.

        Raises `ConstraintProjectSettingsHistoryKeyConflictError` when this Principal
        has already bound that idempotency key, so the caller may re-read and
        decide replay versus conflict; every other integrity violation is left
        exactly as the driver raised it, to be handled as the internal failure
        it is.
        """

    @abstractmethod
    def get_category(self, principal_id: str, category_id: str) -> ConstraintCategory | None:
        """One Constraint Category in this Principal's partition, unlocked, or `None`."""

    @abstractmethod
    def get_category_for_update(
        self, principal_id: str, category_id: str
    ) -> ConstraintCategory | None:
        """The same row, `SELECT ... FOR UPDATE`, or `None`.

        The lock primitive a code allocator needs (CM-BE-AC-024/025). This
        method takes the lock and returns the row; it allocates nothing.
        """

    @abstractmethod
    def insert_category(
        self,
        principal_id: str,
        category: ConstraintCategory,
        *,
        next_sequence: int = 1,
        issued_count: int = 0,
        version: int = 1,
    ) -> None:
        """Insert one Category, with its allocator columns exactly as given.

        The allocator columns are not part of `ConstraintCategory` because
        allocation is not a domain rule of the Category — it is what a service
        does *to* one. They default to an unused allocator here because that is
        what a newly created Category has.
        """

    @abstractmethod
    def update_category(
        self,
        principal_id: str,
        category: ConstraintCategory,
        *,
        next_sequence: int,
        issued_count: int,
        version: int,
    ) -> None:
        """Overwrite the mutable columns of an existing Category, allocator columns included.

        The three allocator values are required rather than defaulted, so an
        update that says nothing about them cannot silently reset a counter that
        public codes have already been issued from.
        """

    @abstractmethod
    def get(self, principal_id: str, constraint_id: str) -> ProjectConstraint | None:
        """One Constraint in this Principal's partition, with its ordered parties, or `None`."""

    @abstractmethod
    def get_for_update(self, principal_id: str, constraint_id: str) -> ProjectConstraint | None:
        """The same aggregate, `SELECT ... FOR UPDATE`, or `None`.

        The row lock an optimistic-concurrency write takes before it compares
        versions (CM-BE-AC-060). The comparison itself is the service's.
        """

    @abstractmethod
    def insert_constraint(
        self,
        principal_id: str,
        constraint: ProjectConstraint,
        *,
        current_revision_id: str | None = None,
    ) -> None:
        """Insert one Constraint row and its party rows, in the order given."""

    @abstractmethod
    def update_constraint(
        self,
        principal_id: str,
        constraint: ProjectConstraint,
        *,
        current_revision_id: str | None = None,
    ) -> None:
        """Rewrite one Constraint's scalars and replace its party rows.

        The caller supplies the already-incremented `version`; this method does
        not increment one. `current_revision_id`, when given, re-points the row
        at its newest snapshot; `None` leaves the existing link untouched,
        because a Constraint that has had a revision never stops having one.
        """

    @abstractmethod
    def insert_revision(self, principal_id: str, revision: ConstraintRevision) -> None:
        """Append one immutable revision and its ordered party snapshot rows."""

    @abstractmethod
    def get_revision(
        self, principal_id: str, constraint_id: str, version: int
    ) -> ConstraintRevision | None:
        """One Constraint's snapshot at one version, parties included, or `None`."""

    @abstractmethod
    def insert_history(self, principal_id: str, entry: ConstraintHistoryEntry) -> None:
        """Append one Constraint mutation receipt. Never updated, never deleted."""

    @abstractmethod
    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintHistoryEntry | None:
        """The one prior Constraint receipt recorded under this key, or `None`."""

    @abstractmethod
    def insert_category_history(
        self, principal_id: str, entry: ConstraintCategoryHistoryEntry
    ) -> None:
        """Append one Category mutation receipt. Never updated, never deleted."""

    @abstractmethod
    def find_category_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintCategoryHistoryEntry | None:
        """The one prior Category receipt recorded under this key, or `None`.

        The Category-plane sibling of `find_history_by_idempotency_key`.
        `constraint_category_history` carries its own partial unique index on
        `(principal_id, idempotency_key)`, so without this read a reused key is
        an integrity error at insert time rather than the accepted replay, and
        the two ledgers would enforce the same rule with two different answers.
        """

    # PC-CM-IMP-WP06: the one relationship write. There is no general
    # relationship or evidence authoring surface here and dispatch §9.16
    # forbids one; this method exists because Close + Follow-up must record
    # that the successor follows up the predecessor, inside the same
    # transaction that closed one and published the other.

    @abstractmethod
    def insert_relationship(self, principal_id: str, relationship: ConstraintRelationship) -> None:
        """Append one typed relationship edge between two of this Principal's Constraints.

        Insert only: v1 edits and deletes no relationship. `relationship`
        already names the receipt that created it, so an edge and the mutation
        that made it are written in the same transaction or neither is.
        """

    # PC-CM-IMP-WP03: the read plane. Every method below returns a plain row
    # picture rather than an aggregate, and every one of them is called by
    # `ConstraintReadService`. Two rules hold across all ten: the statement
    # composes the Principal partition guard, and the bound on how much work it
    # does is in the SQL rather than applied to a result afterwards.

    @abstractmethod
    def list_categories(
        self,
        principal_id: str,
        project_id: str,
        *,
        include_states: frozenset[ConstraintCategoryState] | None = None,
    ) -> tuple[ConstraintCategoryRow, ...]:
        """This Principal's Categories for one Project, in display order.

        `include_states` of `None` means every state, which is what a Register
        filter list needs: an `INACTIVE` Category still names the codes it
        issued. Ordered by `display_order` then `category_id`, so the order is
        total and a reader sees the same list twice.
        """

    @abstractmethod
    def read_constraint(
        self, principal_id: str, constraint_id: str
    ) -> PersistedConstraintRecord | None:
        """One Constraint as a read record, parties included, or `None`.

        The read sibling of `get`. It hydrates the row without the aggregate
        constructor, so a legally persisted legacy import — closed, with no
        public code and no completion date — is readable here while remaining
        unconstructible as a write aggregate. That asymmetry is the point:
        `get` stays strict and this method stays faithful.

        A Constraint belonging to another Principal is `None`, exactly as an
        absent one is (CM-BE-AC-132).
        """

    @abstractmethod
    def list_constraints(
        self, principal_id: str, project_id: str, *, spec: ConstraintListSpec
    ) -> tuple[PersistedConstraintRecord, ...]:
        """One page of Register rows, resolved filters and keyset applied in SQL.

        Returns up to `spec.fetch_limit` records — the caller's limit plus one,
        whose presence is what says the page was truncated. Party filters are
        `EXISTS` subqueries so the row set is never multiplied by a Constraint's
        parties, and the returned records carry no party references: a page's
        parties are read once through `parties_for` rather than once per row.
        """

    @abstractmethod
    def parties_for(
        self, principal_id: str, constraint_ids: Collection[str]
    ) -> tuple[ConstraintPartyRow, ...]:
        """Every BIC and Responsible row for the named Constraints, in stored order.

        One statement for a whole page. The per-record alternative is an N+1
        that grows with the Register, which is the difference between a bounded
        page and a page whose cost the data decides.
        """

    @abstractmethod
    def entity_labels(self, principal_id: str, entity_ids: Collection[str]) -> Mapping[str, str]:
        """Display names for the named Entities in this Principal's partition.

        Called only when an ENTITY party has no stored display label of its own.
        An Entity belonging to another Principal is simply absent from the
        mapping, so the party falls back to its preserved wording and the
        foreign Entity is never named.
        """

    @abstractmethod
    def list_history(
        self,
        principal_id: str,
        constraint_id: str,
        *,
        limit: int,
        after: ConstraintHistoryPosition | None = None,
    ) -> tuple[ConstraintHistoryRow, ...]:
        """One page of mutation receipts, newest first, keyset-continued.

        Ordered by `occurred_at DESC, history_id DESC`, which is total because
        the identifier breaks an instant tie. The rows carry only the safe
        columns: no request digest, idempotency key, client context or
        correlation identifier is selected.
        """

    @abstractmethod
    def relationships_for(
        self, principal_id: str, constraint_id: str
    ) -> tuple[ConstraintRelationshipRow, ...]:
        """Every relationship this Constraint is either end of, with the far end joined.

        The join onto the related Constraint carries the same Principal
        predicate, so a relationship whose other end is not readable in this
        partition is not returned at all rather than returned with a gap a
        reader could infer something from.
        """

    @abstractmethod
    def evidence_links_for(
        self, principal_id: str, constraint_id: str
    ) -> tuple[ConstraintEvidenceLinkRow, ...]:
        """Every evidence citation on one Constraint, as references and never as content."""

    @abstractmethod
    def sync_summary(
        self, principal_id: str, project_id: str, constraint_ids: Collection[str]
    ) -> ConstraintSyncFacts:
        """The stored facts the four derivable sync states are read from.

        Bounded and read-only: the Project's sync target, the sync baselines for
        the named Constraints, and their open conflict counts. It starts no run,
        takes no lease, reads no workbook, and compares nothing against a
        provider — those are WP11's behavior, and a read plane that performed
        them would be doing sync rather than reporting it.
        """

    @abstractmethod
    def overview_facts(
        self,
        principal_id: str,
        project_id: str,
        *,
        as_of: datetime,
        project_today: date,
        due_soon_through: date,
    ) -> ConstraintOverviewFacts:
        """Every overview count for one Project, from one aggregate statement.

        The three temporal arguments are the service's already-resolved values
        rather than anything this method computes: the counts and the rendered
        rows are then generated from the same instant and the same two Project
        dates, so an overview cannot disagree with the list it summarises.

        The open-age numerator and denominator are returned separately so that
        "nothing qualifies" stays a zero denominator rather than becoming an
        average of zero.
        """

    # PC-CM-RUN01-WP06: the set-based siblings the cross-Project ("portfolio")
    # reads add. Each is the exact-Project read above restated over a set of
    # Projects, and the rule that makes them worth having is that the statement
    # count stays constant in the number of Projects: one statement for N
    # Projects where the sibling issues one for one. The Principal partition
    # guard composes in every one of them exactly as it does above, so a
    # Project identifier that is not this Principal's contributes nothing
    # rather than erroring — indistinguishable from an owned Project with no
    # rows. None of them reads a Project: the set arrives already authorized,
    # enumerated by `ProjectRepository` above this port.

    @abstractmethod
    def get_project_settings_for(
        self, principal_id: str, project_ids: Collection[str]
    ) -> Mapping[str, ConstraintProjectSettings]:
        """This Principal's Constraint settings for many Projects, keyed by Project.

        A Project with no configured Constraint calendar has no key, which is
        how the read plane learns there is no defensible Overdue boundary for it
        without asking a second question.
        """

    @abstractmethod
    def list_categories_for(
        self,
        principal_id: str,
        project_ids: Collection[str],
        *,
        include_states: frozenset[ConstraintCategoryState] | None = None,
    ) -> tuple[ConstraintCategoryRow, ...]:
        """This Principal's Categories across many Projects, in display order.

        The set-based `list_categories`. `include_states` of `None` means every
        state, for the reason stated there: an `INACTIVE` Category still names
        the codes it issued.
        """

    @abstractmethod
    def list_portfolio_constraints(
        self, principal_id: str, *, spec: ConstraintPortfolioListSpec
    ) -> tuple[PersistedConstraintRecord, ...]:
        """One cross-Project page of Register rows, filters and keyset applied in SQL.

        Returns up to `spec.fetch_limit` records across every Project the spec
        carries a calendar for, in one statement. The per-Project business-time
        boundaries ride in on `spec.calendars` rather than being computed here,
        so a row's Overdue answer is its own Project's and not the portfolio's.
        """

    @abstractmethod
    def portfolio_sync_summary(
        self,
        principal_id: str,
        project_ids: Collection[str],
        constraint_ids: Collection[str],
    ) -> Mapping[str, ConstraintSyncFacts]:
        """The stored sync facts for many Projects, keyed by Project.

        The set-based `sync_summary`, and read-only on the same terms: it starts
        no run, takes no lease and compares nothing against a provider. A
        Project with no sync target is absent from the mapping.
        """

    @abstractmethod
    def portfolio_overview_facts(
        self,
        principal_id: str,
        *,
        as_of: datetime,
        calendars: Collection[ProjectCalendar],
    ) -> Mapping[str, ConstraintOverviewFacts]:
        """Every overview count for many Projects, from one aggregate statement.

        Each Project's counts are taken against its own `ProjectCalendar`, which
        is why the calendars are the argument rather than a single pair of
        dates: counts taken against different Project dates are not summable,
        and this method returns them unsummed, keyed by Project.
        """


class ConstraintManagementUnitOfWork(ABC):
    """One transaction over the Constraint Management tables, and the repository inside it.

    The identical shape `CommitmentManagementUnitOfWork` establishes.
    """

    @abstractmethod
    def __enter__(self) -> ConstraintManagementUnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    @abstractmethod
    def constraints(self) -> ConstraintManagementRepository:
        """The constraint-management repository, inside this transaction."""

    @property
    def record_events(self) -> RecordEventStager:
        """This transaction's Record Event buffer (WP-RE-01).

        A refusing default rather than an abstract member, on the precedent of
        `reenrichment` above: an in-memory double or evaluation harness that
        never commits a canonical change need not carry a buffer. The refusal
        is fail-closed -- an emitter that stages against a unit of work without
        a buffer raises inside the transaction, so the canonical change rolls
        back with it rather than committing with no event. Every SQL unit of
        work overrides this, and nothing may catch the refusal to skip staging.
        """
        raise NotImplementedError

    @property
    @abstractmethod
    def projects(self) -> ProjectRepository:
        """The canonical Project repository, on this same connection.

        Constraint Management does not own Projects and does not get a second
        copy of them: this is `ProjectRepository`, the same port the Situation
        plane hands out, reached here only so that a Constraint transaction can
        take `lock_project` *inside itself*. A Project qualified on one
        connection and written on another is not qualified at all — the lock
        would be released, or never held, by the time the Constraint rows land —
        so sharing the transaction is the whole reason this property exists.

        Nothing in Constraint Management may use it to create, rename, close or
        re-version a Project; the Situation plane remains the only writer of
        Project state. What a Constraint service is entitled to is the lock and
        the ownership answer it returns.
        """


# --- CPM Workbench S5b-1 Schedule ports (R2 WP-01) ----------------------------
#
# Contract: `docs/architecture/cpm-workbench-foundation-contract.md` sections
# 5.4-5.7. A dedicated unit of work, deliberately *not* a member of `UnitOfWork`
# (R2 section 8.2, D-21): it carries no Record Event buffer and no Project
# repository, because WP-01 emits no Record Event and proves Project ownership
# with a partitioned read inside its own transaction. Nothing outside the
# repository's own tests reaches these ports until WP-03 composes them.


class ScheduleLeaseLostError(Exception):
    """The caller's lease on its `schedule_jobs` row is gone. Nothing was written.

    Raised for every way a lease can be gone -- expired, reclaimed, never held,
    or naming another publication or Principal -- because they are one fact to
    the caller and telling them apart would describe a job it no longer holds.
    """

    def __init__(self) -> None:
        super().__init__("the schedule job lease is not held")


class ScheduleAdmissionRejectedError(Exception):
    """A typed admission rejection (R2 section 23). The unit of work rolls back.

    Raised rather than returned so a Series row created earlier in the same
    transaction can never commit beside a refused publication (D-16). The
    message carries the reason code only, never an identifier or text.
    """

    def __init__(self, reason: ScheduleAdmissionRefusal) -> None:
        super().__init__(f"schedule admission refused: {reason.value}")
        self.reason = reason


class ScheduleIntegrityError(Exception):
    """A section 24 precondition failed. `code` is fixed text with no content."""

    def __init__(self, code: str) -> None:
        super().__init__(f"schedule integrity: {code}")
        self.code = code


class ScheduleRepository(ABC):
    """The Schedule foundation tables, inside one `ScheduleUnitOfWork` transaction.

    Every method takes the authenticated `principal_id` first and reaches the
    partition through it; a row of another Principal reads as absent and is
    never written. Every worker method begins by asserting the caller's lease
    (`hold_lease` on `SCHEDULE_JOBS`) and raises `ScheduleLeaseLostError`
    without writing when it is gone.
    """

    # -- admission (one transaction, no lease) --------------------------------

    @abstractmethod
    def admit_publication(
        self,
        principal_id: str,
        request: ScheduleImportRequest,
        request_digest: str,
        *,
        operator_channel: str | None = None,
    ) -> ScheduleAdmission:
        """Admit one publication and enqueue its one job, or replay the original.

        Every refusal is `ScheduleAdmissionRejectedError`; a cross-Principal
        Project, Series, enrollment or publication is the matching `*_NOT_FOUND`.
        Schedule scenarios contract section 14.8.5: `operator_channel` (an
        attested channel) is given exactly when `request.approval` is, and the
        import-time approval is then written in this same transaction under the
        Project lock; section 14.8.6: `series_auto` admits into the request's
        own intake Series, and an explicit Series naming an intake one is
        `SERIES_NOT_FOUND`.
        """

    @abstractmethod
    def intake_publication_ids(
        self, principal_id: str, publication_ids: Collection[str]
    ) -> Mapping[str, str | None]:
        """Schedule Scenarios S6-3 (section 15.6.2): the named intake publications.

        Each owned intake publication among `publication_ids`, mapped to its
        recorded series-match decision id (`None` while none is recorded).
        """

    @abstractmethod
    def intake_series_ids(self, principal_id: str, series_ids: Collection[str]) -> frozenset[str]:
        """Schedule Scenarios S6-3 (section 15.6.2): the named owned intake Series."""

    # -- worker transactions (each begins with the lease) ----------------------

    @abstractmethod
    def begin_processing(
        self, principal_id: str, publication_id: str, lease: ScheduleLease
    ) -> SchedulePlan:
        """Move a queued publication to processing; a terminal one plans nothing."""

    @abstractmethod
    def pin_document(
        self,
        principal_id: str,
        publication_id: str,
        lease: ScheduleLease,
        document_sha256: str,
        document_size_bytes: int,
    ) -> None:
        """Pin the fetched document once; a different document is refused."""

    @abstractmethod
    def start_parser_run(
        self,
        principal_id: str,
        publication_id: str,
        lease: ScheduleLease,
        identity: ScheduleParserIdentity,
    ) -> ScheduleParserRunStart:
        """Reuse a parsed run of this parser, profile and document, or this
        attempt's running run; else start one."""

    @abstractmethod
    def insert_rows(
        self,
        principal_id: str,
        parser_run_id: str,
        lease: ScheduleLease,
        rows: Sequence[ParsedScheduleRow],
    ) -> int:
        """Store 1..1000 consecutive rows of a running run, ordinals verbatim."""

    @abstractmethod
    def insert_issues(
        self,
        principal_id: str,
        publication_id: str,
        lease: ScheduleLease,
        parser_run_id: str | None,
        issues: Sequence[ScheduleParseIssue],
    ) -> int:
        """Store 1..1000 issues of a processing publication (and running run)."""

    @abstractmethod
    def finish_parser_run(
        self,
        principal_id: str,
        parser_run_id: str,
        lease: ScheduleLease,
        *,
        parsed: ScheduleParseCounts | None,
        parse_result_sha256: str | None,
        failure_code: ScheduleIssueCode | None,
    ) -> ScheduleParserRun:
        """End a running run as `parsed` (counts verified) or `failed`."""

    @abstractmethod
    def canonicalize_batch(
        self,
        principal_id: str,
        parser_run_id: str,
        lease: ScheduleLease,
        limit: int = 1000,
    ) -> ScheduleCanonicalizationProgress:
        """Link the next unlinked activity/milestone rows to Stable Activities."""

    @abstractmethod
    def finalize_publication(
        self,
        principal_id: str,
        publication_id: str,
        lease: ScheduleLease,
        finalization: ScheduleFinalization,
    ) -> SchedulePublication:
        """Move a processing publication to its derived terminal outcome."""

    @abstractmethod
    def fail_publication(
        self,
        principal_id: str,
        publication_id: str,
        lease: ScheduleLease,
        code: ScheduleIssueCode,
        parser_run_id: str | None,
    ) -> SchedulePublication:
        """Record one error issue and move a processing publication to `failed`."""

    # -- point reads (no lease, partitioned; cross-Principal answers None) ------

    @abstractmethod
    def get_series(self, principal_id: str, series_id: str) -> ScheduleSeries | None:
        """One of the Principal's Series, or `None`."""

    @abstractmethod
    def get_publication(self, principal_id: str, publication_id: str) -> SchedulePublication | None:
        """One of the Principal's publications, or `None`."""

    @abstractmethod
    def get_effective_status(
        self, principal_id: str, publication_id: str
    ) -> SchedulePublicationStatus | None:
        """The stored status, read as `FAILED` once the job is exhausted (R2 10.6)."""

    @abstractmethod
    def source_format(self, principal_id: str, publication_id: str) -> str | None:
        """S7-3/S7-4a: the publication's `source_format` (`pdf`, `p6_xer`, ...), or `None`."""

    @abstractmethod
    def get_parser_runs(
        self, principal_id: str, publication_id: str
    ) -> tuple[ScheduleParserRun, ...]:
        """Every parser run of one of the Principal's publications, by attempt."""

    @abstractmethod
    def count_parser_run_contents(self, principal_id: str, parser_run_id: str) -> tuple[int, int]:
        """`(rows, issues)` stored under one of the Principal's parser runs.

        S5b-2 (worker contract 3.3.1 H6, R7-N3): the worker reads it before any
        write to a `running` run it was handed, so a run already holding rows or
        issues is detected as an invariant breach instead of being resumed. An
        unknown or foreign run counts `(0, 0)`.
        """

    # -- S5b-2 reads (worker contract sections 3.9, 3.10 and 4.3) ---------------
    #
    # Partitioned like the point reads above; `limit` is the page size plus 1,
    # so the caller learns whether a next page exists without a second count.
    # A root of another Principal reads exactly as an absent one.

    @abstractmethod
    def owns_project(self, principal_id: str, project_id: str) -> bool:
        """Whether the Project is the Principal's."""

    @abstractmethod
    def list_series(
        self,
        principal_id: str,
        project_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[ScheduleSeriesSummary, ...]:
        """The Project's Series, `(created_at DESC, series_id DESC)`, after a position.

        Each carries its publication count and its latest complete or partial
        `update` publication by `(data_date, admitted_at, publication_id)`.
        """

    @abstractmethod
    def list_publications(
        self,
        principal_id: str,
        series_id: str,
        *,
        role: SchedulePublicationRole | None,
        status: SchedulePublicationStatus | None,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[SchedulePublicationSummary, ...]:
        """The Series' publications, `(admitted_at DESC, publication_id DESC)`.

        `status` matches the **effective** status (an exhausted job reads
        `failed`, R2 section 10.6).
        """

    @abstractmethod
    def get_publication_detail(
        self, principal_id: str, publication_id: str
    ) -> SchedulePublicationDetail | None:
        """One publication with its job, runs and issue counts (RR1-I01), or `None`."""

    @abstractmethod
    def list_activity_rows(
        self,
        principal_id: str,
        publication_id: str,
        *,
        row_type: ScheduleRowType | None,
        hierarchy_prefix: tuple[str, ...] | None,
        start_range: tuple[date | None, date | None],
        finish_range: tuple[date | None, date | None],
        after: tuple[int, str] | None,
        limit: int,
    ) -> tuple[ScheduleActivityRowView, ...]:
        """The accepted run's activity and milestone rows, `(row_ordinal, row_id)`."""

    @abstractmethod
    def activity_is_visible(
        self, principal_id: str, schedule_activity_id: str
    ) -> StableScheduleActivity | None:
        """The Stable Activity iff a complete/partial publication's accepted run links it (U-03)."""

    @abstractmethod
    def activity_history(
        self,
        principal_id: str,
        schedule_activity_id: str,
        *,
        after: tuple[date, datetime, str] | None,
        limit: int,
    ) -> tuple[ScheduleActivityObservation, ...]:
        """Its accepted-run rows in complete/partial publications, oldest Data Date first."""

    @abstractmethod
    def comparison_rows(
        self, principal_id: str, publication_id: str
    ) -> Iterator[ScheduleComparisonRow]:
        """The accepted run's activity/milestone rows by `published_activity_id COLLATE "C"`."""

    @abstractmethod
    def prior_observations(
        self,
        principal_id: str,
        series_id: str,
        *,
        before: tuple[date, datetime, str],
        schedule_activity_ids: frozenset[str],
    ) -> frozenset[str]:
        """The given Stable Activities observed in an eligible publication keyed before `before`.

        Any role, superseded predecessors included (R2 sections 29.3, 10.4).
        """


class ScheduleUnitOfWork(ABC):
    """One transaction over the Schedule foundation tables, and the repository inside it.

    Commits when the block succeeds and rolls back when it raises, so a typed
    admission refusal or a lost lease writes nothing.
    """

    @abstractmethod
    def __enter__(self) -> ScheduleUnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    @abstractmethod
    def schedules(self) -> ScheduleRepository:
        """The Schedule repository, inside this transaction."""


# --- P6 XER import S7-3 admission ports ------------------------------------------
#
# Contract: `docs/architecture/schedule-xer-import-contract.md` section 9.1. A
# dedicated unit of work over the S5 and S7-2 tables; S7-4 composes it behind
# `schedule_publications.import_p6`. Not a member of `UnitOfWork`.


class ScheduleP6AdmissionRepository(ABC):
    """The one P6 admission transaction (section 9.1 step 4), inside a unit of work."""

    @abstractmethod
    def admit_p6_publication(
        self,
        principal_id: str,
        request: P6ImportRequest,
        request_digest: str,
        snapshot: P6Snapshot,
        limits: P6AdmissionLimits | None = None,
    ) -> P6Admission:
        """Replay, Project, Series, format, content idempotency, snapshot, publication, job.

        S7-4a: with `limits`, the section 7.7 import budgets and snapshot quota
        are checked after every answer that writes nothing. Raises
        `P6AdmissionRejectedError` with a closed reason; writes nothing then.
        """


class ScheduleP6ReadRepository(ABC):
    """S7-4a (contract sections 7, 10): the P6 reads and the capture chain.

    Every method takes the authenticated `principal_id` first; another
    Principal's Series, publication or row reads as absent. Rows are served as
    plain mappings of the stored columns; the application renders the 10.5
    shapes and never serves the workspace path, raw bytes or `clndr_data`
    (none of which these methods read).
    """

    @abstractmethod
    def p6_series_state(
        self, principal_id: str, series_id: str, *, for_update: bool = False
    ) -> P6SeriesState | None:
        """The Series, whether it holds a PDF publication, and its last capture event."""

    @abstractmethod
    def p6_capture_event(
        self, principal_id: str, series_id: str, sequence: int
    ) -> P6CaptureEvent | None:
        """One event of the Series' capture chain by sequence."""

    @abstractmethod
    def append_p6_capture_event(
        self,
        principal_id: str,
        series: P6SeriesState,
        *,
        sequence: int,
        field_keys: Sequence[str],
        include_personal: bool,
        provenance: Mapping[str, object],
    ) -> P6CaptureEvent | None:
        """Append event `sequence`; `None` when a concurrent writer took that sequence."""

    @abstractmethod
    def p6_publication(self, principal_id: str, publication_id: str) -> P6PublicationRef | None:
        """A P6 publication of the caller's, or `None` (absent, foreign or PDF)."""

    @abstractmethod
    def p6_series_publications(
        self, principal_id: str, series_id: str
    ) -> tuple[P6PublicationRef, ...]:
        """The Series' P6 publications, newest admission first."""

    @abstractmethod
    def p6_field_observations(
        self, principal_id: str, series_id: str
    ) -> tuple[P6FieldObservation, ...]:
        """Observation statistics per field key over the Series' complete P6 imports."""

    @abstractmethod
    def p6_project_block(self, principal_id: str, parser_run_id: str) -> dict[str, object] | None:
        """The run's PROJECT/SCHEDOPTIONS row and its per-table counts."""

    @abstractmethod
    def p6_activity_rows(
        self,
        principal_id: str,
        parser_run_id: str,
        *,
        predicates: Sequence[P6FieldPredicate] = (),
        sort: P6Sort | None = None,
        kinds: Sequence[str] | None = None,
        wbs_prefix: Sequence[str] | None = None,
        start_range: tuple[date | None, date | None] = (None, None),
        finish_range: tuple[date | None, date | None] = (None, None),
        offset: int,
        limit: int,
    ) -> tuple[dict[str, object], ...]:
        """One run's activities, filtered and ordered (section 7.7)."""

    @abstractmethod
    def p6_relationship_rows(
        self, principal_id: str, parser_run_id: str, *, offset: int, limit: int
    ) -> tuple[dict[str, object], ...]:
        """One run's relationships."""

    @abstractmethod
    def p6_calendar_rows(
        self,
        principal_id: str,
        parser_run_id: str,
        *,
        calendar_id: int | None,
        offset: int,
        limit: int,
    ) -> tuple[dict[str, object], ...]:
        """One run's calendars."""

    @abstractmethod
    def p6_entity_values(
        self,
        principal_id: str,
        parser_run_id: str,
        entity_kind: str,
        entity_ids: Sequence[int],
        field_keys: Sequence[str],
    ) -> tuple[dict[str, object], ...]:
        """The captured values of `field_keys` for the named entities of one run."""

    @abstractmethod
    def p6_value_rows(
        self,
        principal_id: str,
        *,
        parser_run_ids: Sequence[str],
        schedule_activity_id: str | None,
        entity_kind: str | None,
        field_keys: Sequence[str] | None,
        withheld_keys: Sequence[str],
        predicates: Sequence[P6FieldPredicate] = (),
        sort: P6Sort | None = None,
        offset: int,
        limit: int,
    ) -> tuple[dict[str, object], ...]:
        """Captured values of the named runs, optionally of one Stable Activity."""

    @abstractmethod
    def p6_stable_activity_runs(
        self, principal_id: str, schedule_activity_id: str
    ) -> tuple[P6PublicationRef, ...]:
        """The complete P6 publications whose accepted run links this Stable Activity."""

    @abstractmethod
    def p6_activity_field_values(
        self, principal_id: str, parser_run_id: str, field_keys: Sequence[str] | None
    ) -> tuple[dict[str, object], ...]:
        """S7-4b: one run's activity values of `field_keys` (`None`: every key), by Activity ID."""

    @abstractmethod
    def p6_activity_field_keys(self, principal_id: str, parser_run_id: str) -> frozenset[str]:
        """S7-4b F1: one run's distinct captured activity field keys (no value is read)."""

    @abstractmethod
    def capture_selection(
        self, principal_id: str, capture_event_id: str | None
    ) -> tuple[str, ...] | None:
        """Section 7.2: the selection a publication was admitted under (`None`: the defaults)."""

    @abstractmethod
    def p6_prior_observations(
        self,
        principal_id: str,
        series_id: str,
        *,
        before: tuple[date, datetime, str],
        schedule_activity_ids: frozenset[str],
    ) -> frozenset[str]:
        """S7-4b: which of the Stable Activities an earlier complete P6 publication carried."""


class ScheduleP6Repository(
    ScheduleRepository, ScheduleP6AdmissionRepository, ScheduleP6ReadRepository
):
    """S7-4a: the S5 Schedule repository with the P6 admission and reads, on one connection."""


class ScheduleP6UnitOfWork(ABC):
    """One transaction over the Schedule and P6 tables, and the P6 repository inside it."""

    @abstractmethod
    def __enter__(self) -> ScheduleP6UnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    @abstractmethod
    def p6(self) -> ScheduleP6Repository:
        """The P6 repository (S5 reads, P6 admission and reads), inside this transaction."""


# --- Schedule Scenarios S6-2 plane ports -----------------------------------------
#
# Contract: `docs/architecture/schedule-scenarios-contract.md` section 14.8. A
# dedicated unit of work, deliberately *not* a member of `UnitOfWork` and not
# composed into `ApplicationService` or the gateway in S6-2 (S6-3 composes the
# plane factory). Every non-success after `reserve_request` is *raised*
# (R9-F08, S6-2-D20), so the unit of work rolls the reservation back and the
# deferred ledger trigger can never turn a refusal into `internal_error`.
# Errors carry a fixed code and no content; records are frozen slots dataclasses.


class ScenarioIntegrityError(Exception):
    """A stored digest, size or decode check failed (section 14.8.3). `code` is fixed text."""

    def __init__(self, code: str) -> None:
        super().__init__(f"schedule scenario integrity: {code}")
        self.code = code


class CpmComputeBusyError(Exception):
    """The Principal's compute lease is held (section 14.8.4) -> `conflict(CPM_RUN)`."""

    def __init__(self) -> None:
        super().__init__("a CPM compute of this Principal is in progress")


class ScheduleBaselineRaceError(Exception):
    """A section 12.1 backstop refused a lost race; `code` names the constraint or trigger."""

    def __init__(self, code: str) -> None:
        super().__init__(f"schedule baseline race: {code}")
        self.code = code


class ScenarioHeadMovedError(Exception):
    """The CAS head moved (section 14.8.2) -> `conflict(EXPECTED_VERSION)`."""

    def __init__(self, head_version_no: int) -> None:
        super().__init__("the scenario head moved")
        self.head_version_no = head_version_no


class BaselineWriteRefusedError(Exception):
    """`decide_baseline_write` refused (section 14.8.5); S6-3 maps the carried refusal."""

    def __init__(self, refusal: BaselineRefusal) -> None:
        super().__init__(f"schedule baseline write refused: {refusal.value}")
        self.refusal = refusal


class PlaneSubjectAbsentError(Exception):
    """A named subject is absent or another Principal's -> `not_found`."""

    def __init__(self) -> None:
        super().__init__("the named schedule plane subject is not found")


class PlaneReservationOutcome(StrEnum):
    RESERVED = "reserved"
    REPLAYED = "replayed"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class PlaneReservation:
    """What `reserve_request` (or a read-only probe) found for one idempotency key."""

    outcome: PlaneReservationOutcome
    #: Set on `REPLAYED`.
    result_kind: PlaneResultKind | None = None
    result_id: str | None = None
    result_created: bool | None = None


@dataclass(frozen=True, slots=True)
class PlaneWriteCounts:
    """Completed client-channel ledger rows (replays never add a row)."""

    bucket_hour: int
    bucket_day: int
    principal_day: int


@dataclass(frozen=True, slots=True)
class PlaneByteCounts:
    """Canonical bytes stored: content + results + outputs (section 2.10)."""

    principal_total: int
    principal_day: int
    bucket_day: int


@dataclass(frozen=True, slots=True)
class NewScenario:
    """A new Scenario's own fields; its Project and Series are its origin's.

    `origin_publication_id` is set for a Scenario created from a publication
    (and `origin_baseline_id` too when it was created from a Baseline); a fork
    names its source version on `fork_scenario` instead and leaves both unset.
    """

    name: str
    description: str | None = None
    origin_publication_id: str | None = None
    origin_baseline_id: str | None = None


@dataclass(frozen=True, slots=True)
class NewScenarioChangeSet:
    """The stored change set of a version after the first (section 14.3.7)."""

    zlib: bytes
    sha256: str
    size_bytes: int
    op_count: int
    ops_applied: int
    relationships_removed: int
    content_changed: bool


@dataclass(frozen=True, slots=True)
class NewScenarioVersion:
    """One version to store: compressed canonical content and its counts.

    Built outside any transaction (S6-2-D14) by
    `infrastructure.persistence.schedule_scenarios.new_scenario_version`.
    """

    label: VersionLabel
    note: str | None
    content_zlib: bytes
    content_sha256: str
    content_size_bytes: int
    activity_count: int
    relationship_count: int
    calendar_count: int
    distribution_spec_sha256: str
    change_set: NewScenarioChangeSet | None = None
    #: Set exactly on version 1 of a publication-origin Scenario (G5).
    snapshot: SnapshotReport | None = None


@dataclass(frozen=True, slots=True)
class StoredScenario:
    scenario_id: str
    project_id: str
    series_id: str
    name: str
    description: str | None
    origin_kind: str
    origin_publication_id: str | None
    origin_baseline_id: str | None
    origin_version_id: str | None
    provenance: PlaneProvenance
    created_at: datetime


@dataclass(frozen=True, slots=True)
class StoredScenarioVersion:
    version_id: str
    scenario_id: str
    project_id: str
    series_id: str
    version_no: int
    parent_version_id: str | None
    label: VersionLabel
    note: str | None
    content_sha256: str
    content_size_bytes: int
    change_set_sha256: str | None
    change_set_size_bytes: int | None
    change_set_op_count: int | None
    ops_applied: int | None
    relationships_removed: int | None
    content_changed: bool | None
    snapshot: SnapshotReport | None
    activity_count: int
    relationship_count: int
    calendar_count: int
    distribution_spec_sha256: str
    provenance: PlaneProvenance
    created_at: datetime


@dataclass(frozen=True, slots=True)
class NewCpmRun:
    """One computed (or rejected) run to store; the result is compressed canonical bytes."""

    version_id: str
    engine_version: str
    input_content_sha256: str
    status: CpmStatus
    result_zlib: bytes
    result_sha256: str
    result_size_bytes: int
    activity_count: int
    relationship_count: int
    project_finish: str | None


@dataclass(frozen=True, slots=True)
class StoredCpmRun:
    """A stored run; its label is always `server_computed` (S6-2-D10)."""

    cpm_run_id: str
    version_id: str
    engine_version: str
    input_content_sha256: str
    status: CpmStatus
    result_sha256: str
    result_size_bytes: int
    activity_count: int
    relationship_count: int
    project_finish: str | None
    provenance: PlaneProvenance
    created_at: datetime


@dataclass(frozen=True, slots=True)
class NewScenarioOutput:
    """One validated client-asserted output to store (section 4)."""

    version_id: str
    content_sha256: str
    base_cpm_run_id: str | None
    kind: OutputKind
    iterations: int
    distribution_spec_sha256: str
    payload_zlib: bytes
    payload_sha256: str
    payload_size_bytes: int


@dataclass(frozen=True, slots=True)
class StoredScenarioOutput:
    output_id: str
    version_id: str
    content_sha256: str
    base_cpm_run_id: str | None
    kind: OutputKind
    iterations: int
    distribution_spec_sha256: str
    payload_sha256: str
    payload_size_bytes: int
    provenance: PlaneProvenance
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ScenarioSnapshotSource:
    """An eligible, non-intake publication and its accepted run's activity rows."""

    publication_id: str
    project_id: str
    series_id: str
    data_date: date
    rows: tuple[ScheduleActivityRowView, ...]


@dataclass(frozen=True, slots=True)
class VerifiedScenarioContent:
    """Stored content whose digest and decode were verified on read (section 14.8.3)."""

    content: ScenarioContent
    canonical: bytes
    size: int


@dataclass(frozen=True, slots=True)
class VerifiedDocument:
    """A stored change set, result or output document, verified on read."""

    document: Mapping[str, object]
    canonical: bytes


@dataclass(frozen=True, slots=True)
class CpmRunWritten:
    """What `compute_and_store_cpm_run` answered: a stored run, a replay or a conflict."""

    outcome: PlaneReservationOutcome
    cpm_run: StoredCpmRun | None
    #: `False` for a natural-key hit (an existing run returned), `None` on conflict.
    created: bool | None


@dataclass(frozen=True, slots=True)
class BaselineWritten:
    """One appended baseline (or, when `governing`, governing) event."""

    baseline_id: str
    event_id: str
    label: str | None
    seq: int
    governing: bool = False


@dataclass(frozen=True, slots=True)
class BaselineChain:
    """A Project's two event chains, ordered by `seq` (section 12.1)."""

    events: tuple[BaselineEvent, ...]
    governing: tuple[GoverningEvent, ...]


@dataclass(frozen=True, slots=True)
class SeriesMatchRecord:
    """One recorded series-match decision (section 14.3.2)."""

    decision_id: str
    intake_publication_id: str
    intake_series_id: str
    outcome: MatchOutcome
    reason: MatchReason | None
    threshold_version: str
    incoming_id_count: int
    candidates: tuple[MatchCandidate, ...]
    target_series_id: str | None
    resulting_publication_id: str | None
    admission_refusal: str | None
    admission_skipped: str | None
    #: Schedule Scenarios S6-3 (S6-3-D10): when the decision was recorded, the
    #: `schedule_series.match_decisions` keyset position.
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StoredBaselineEvent:
    """One `schedule_baseline_events` row with its provenance (S6-3 reads, section 15.6.2)."""

    event_id: str
    seq: int
    action: BaselineAction
    publication_id: str
    recorded_at: datetime
    reason: str
    type: BaselineType | None
    label: str | None
    approval_reference: str | None
    effective_from: date | None
    supersedes_baseline_id: str | None
    approved_at_import: bool | None
    provenance: PlaneProvenance


@dataclass(frozen=True, slots=True)
class StoredGoverningEvent:
    """One `schedule_governing_events` row with its provenance (S6-3 replays)."""

    governing_event_id: str
    project_id: str
    baseline_id: str
    seq: int
    recorded_at: datetime
    reason: str
    provenance: PlaneProvenance


@dataclass(frozen=True, slots=True)
class StoredBaseline:
    """One Baseline row (section 14.3.3 columns) and its own events, oldest first.

    Schedule Scenarios S6-3 (S6-3-D10): the row's lifecycle status is derived
    from the whole Project chain (`baseline_chain`), never stored.
    """

    baseline_id: str
    project_id: str
    series_id: str
    publication_id: str
    type: BaselineType
    created_at: datetime
    events: tuple[StoredBaselineEvent, ...]


@dataclass(frozen=True, slots=True)
class SeriesMatchUndecided:
    """A deterministic hook defect: the finalization commits with no decision (S6-2-U10)."""

    code: str


class ScenarioRepository(ABC):
    """The Schedule Scenarios plane tables, inside one `ScenarioUnitOfWork` transaction.

    Every method takes the authenticated `principal_id` first; a row of another
    Principal reads as absent and is never written. A plane write transaction
    begins with `lock_principal` then `reserve_request` (section 14.8.2) and
    ends with `complete_request`; the baseline and governing writes take the
    Project lock themselves.
    """

    # -- prologue of every plane write transaction --------------------------------

    @abstractmethod
    def lock_principal(self, principal_id: str) -> None:
        """Take the Principal plane lock P (section 14.8.4), held to commit."""

    @abstractmethod
    def reserve_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        request_digest: str,
        writer: PlaneProvenance,
    ) -> PlaneReservation:
        """Reserve the key, or answer the committed replay or conflict."""

    @abstractmethod
    def find_request(
        self, principal_id: str, capability: str, idempotency_key: str, request_digest: str
    ) -> PlaneReservation | None:
        """A read-only ledger probe: `None` when no completed row holds the key."""

    @abstractmethod
    def complete_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        result_id: str,
        *,
        created: bool,
        stored_bytes: int,
    ) -> None:
        """Complete this transaction's reservation (the one legal transition, G7)."""

    # -- bound reads (S6-3 applies the limits) ------------------------------------

    @abstractmethod
    def client_write_counts(
        self, principal_id: str, writer: PlaneProvenance, at: datetime
    ) -> PlaneWriteCounts:
        """Completed client-channel writes in the rolling hour and day before `at`."""

    @abstractmethod
    def plane_byte_counts(
        self, principal_id: str, writer: PlaneProvenance, at: datetime
    ) -> PlaneByteCounts:
        """Stored canonical bytes: total, and in the rolling day before `at`."""

    @abstractmethod
    def scenario_and_version_counts(self, principal_id: str) -> tuple[int, int]:
        """The Principal's Scenarios and versions."""

    @abstractmethod
    def output_count(self, principal_id: str, version_id: str) -> int:
        """Outputs recorded against one version."""

    @abstractmethod
    def cpm_units_since(self, principal_id: str, since: datetime) -> int:
        """Activity-units of the runs stored at or after `since`."""

    @abstractmethod
    def refusal_count(self, principal_id: str, writer: PlaneProvenance, since: datetime) -> int:
        """Refused writes of the writer's bucket at or after `since` (0 for an operator)."""

    @abstractmethod
    def record_refusal(
        self, principal_id: str, writer: PlaneProvenance, capability: str, error_code: str
    ) -> None:
        """Append one refused write of a client bucket; an attested operator's is never kept."""

    # -- scenarios and versions -----------------------------------------------------

    @abstractmethod
    def snapshot_source(
        self, principal_id: str, publication_id: str
    ) -> ScenarioSnapshotSource | None:
        """An eligible, non-intake publication and its accepted rows, or `None`."""

    @abstractmethod
    def insert_scenario(
        self,
        principal_id: str,
        scenario: NewScenario,
        first_version: NewScenarioVersion,
        writer: PlaneProvenance,
    ) -> StoredScenarioVersion:
        """A Scenario from a publication (or Baseline) and its version 1."""

    @abstractmethod
    def fork_scenario(
        self,
        principal_id: str,
        scenario: NewScenario,
        source_version_id: str,
        label: VersionLabel,
        note: str | None,
        writer: PlaneProvenance,
    ) -> StoredScenarioVersion:
        """A Scenario forked from a version, its content copied byte for byte."""

    @abstractmethod
    def head_version(self, principal_id: str, scenario_id: str) -> StoredScenarioVersion | None:
        """The Scenario's highest version, or `None`."""

    @abstractmethod
    def append_version(
        self,
        principal_id: str,
        scenario_id: str,
        expected_head_version_no: int,
        version: NewScenarioVersion,
        writer: PlaneProvenance,
    ) -> StoredScenarioVersion:
        """Append `expected + 1`, or raise `ScenarioHeadMovedError`."""

    @abstractmethod
    def get_scenario(self, principal_id: str, scenario_id: str) -> StoredScenario | None:
        """One Scenario, or `None`."""

    @abstractmethod
    def get_version(self, principal_id: str, version_id: str) -> StoredScenarioVersion | None:
        """One version, or `None`."""

    @abstractmethod
    def version_by_number(
        self, principal_id: str, scenario_id: str, version_no: int
    ) -> StoredScenarioVersion | None:
        """The Scenario's version with `version_no`, or `None`."""

    @abstractmethod
    def load_content(self, principal_id: str, version_id: str) -> VerifiedScenarioContent | None:
        """The version's content, verified (section 14.8.3), or `None`."""

    @abstractmethod
    def load_change_set(self, principal_id: str, version_id: str) -> VerifiedDocument | None:
        """The version's change set, verified, or `None` (absent or version 1)."""

    # -- CPM runs -------------------------------------------------------------------

    @abstractmethod
    def get_cpm_run(
        self, principal_id: str, version_id: str, engine_version: str
    ) -> StoredCpmRun | None:
        """The natural-key run, or `None`."""

    @abstractmethod
    def get_cpm_run_by_id(self, principal_id: str, cpm_run_id: str) -> StoredCpmRun | None:
        """One run by its identifier, or `None`."""

    @abstractmethod
    def insert_cpm_run(
        self, principal_id: str, run: NewCpmRun, writer: PlaneProvenance
    ) -> tuple[StoredCpmRun, bool]:
        """Insert by the natural key; an existing run is returned with `False`."""

    @abstractmethod
    def load_cpm_result(self, principal_id: str, cpm_run_id: str) -> VerifiedDocument | None:
        """The run's result document, verified, or `None`."""

    # -- outputs --------------------------------------------------------------------

    @abstractmethod
    def insert_output(
        self, principal_id: str, output: NewScenarioOutput, writer: PlaneProvenance
    ) -> StoredScenarioOutput:
        """Record one client-asserted output (G6 re-verifies its binding)."""

    @abstractmethod
    def get_output(self, principal_id: str, output_id: str) -> StoredScenarioOutput | None:
        """One output, or `None`."""

    @abstractmethod
    def load_output(self, principal_id: str, output_id: str) -> VerifiedDocument | None:
        """The output document, verified, or `None`."""

    # -- baselines and governing (each takes the Project lock itself) -------------

    @abstractmethod
    def write_baseline(
        self,
        principal_id: str,
        request: BaselineRequest,
        *,
        reason: str,
        approval: ScheduleImportApproval | None,
        writer: PlaneProvenance,
        project_id: str | None = None,
    ) -> BaselineWritten:
        """Decide under the Project lock and append one event (section 14.8.5).

        Raises `BaselineWriteRefusedError`, `PlaneSubjectAbsentError` or, on a
        lost race at a section 12.1 backstop, `ScheduleBaselineRaceError`.
        """

    @abstractmethod
    def baseline_chain(self, principal_id: str, project_id: str) -> BaselineChain:
        """The Project's baseline and governing chains."""

    @abstractmethod
    def governing_as_of(
        self, principal_id: str, project_id: str, as_of: datetime | None
    ) -> str | None:
        """The governing Baseline now, or as recorded at `as_of` (never `effective_from`)."""

    # -- worker hook (inside the S5 finalization transaction) ----------------------

    @abstractmethod
    def finalize_intake(
        self, principal_id: str, publication_id: str, *, plane_effective: bool
    ) -> SeriesMatchRecord | SeriesMatchUndecided | None:
        """Decide an intake publication's Series (section 14.8.7); `None` for any other."""

    @abstractmethod
    def get_match_decision(
        self, principal_id: str, intake_publication_id: str
    ) -> SeriesMatchRecord | None:
        """The recorded decision of one intake publication, or `None`."""

    # -- S6-3 reads (S6-3-D10, section 15.14; Principal-partitioned) ------------

    @abstractmethod
    def list_scenarios(
        self,
        principal_id: str,
        project_id: str,
        series_id: str | None,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[StoredScenario, ...]:
        """The Project's (or one Series') Scenarios by `(created_at, scenario_id)` desc."""

    @abstractmethod
    def list_versions(
        self,
        principal_id: str,
        scenario_id: str,
        *,
        before_version_no: int | None,
        limit: int,
    ) -> tuple[StoredScenarioVersion, ...]:
        """One Scenario's versions by `version_no` desc, below `before_version_no`."""

    @abstractmethod
    def list_outputs(
        self,
        principal_id: str,
        version_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[StoredScenarioOutput, ...]:
        """One version's outputs by `(created_at, output_id)` desc."""

    @abstractmethod
    def list_match_decisions(
        self,
        principal_id: str,
        project_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[SeriesMatchRecord, ...]:
        """The Project's series-match decisions by `(created_at, decision_id)` desc."""

    @abstractmethod
    def list_baselines(
        self,
        principal_id: str,
        project_id: str,
        series_id: str | None,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[StoredBaseline, ...]:
        """The Project's (or one Series') Baselines by `(created_at, baseline_id)` desc."""

    @abstractmethod
    def get_baseline(self, principal_id: str, baseline_id: str) -> StoredBaseline | None:
        """One Baseline and its events, or `None`."""

    @abstractmethod
    def get_baseline_event(self, principal_id: str, event_id: str) -> StoredBaseline | None:
        """The Baseline (with its events) one baseline event belongs to, or `None`."""

    @abstractmethod
    def get_governing_event(
        self, principal_id: str, governing_event_id: str
    ) -> StoredGoverningEvent | None:
        """One governing event, or `None`."""

    @abstractmethod
    def eligible_publication_ids(self, principal_id: str, project_id: str) -> frozenset[str]:
        """The Project's non-intake publications whose stored status is complete/partial."""

    @abstractmethod
    def currency_publications(
        self, principal_id: str, series_id: str
    ) -> tuple[CurrencyPublication, ...] | None:
        """A Series' publications for section 11.3; `None` for absent, foreign or intake."""

    @abstractmethod
    def publication_state(
        self, principal_id: str, publication_id: str
    ) -> tuple[SchedulePublicationStatus, bool] | None:
        """`(stored status, is_intake)` of one owned publication, or `None`."""


class ScenarioUnitOfWork(ABC):
    """One transaction over the plane tables, and the 2 repositories on its connection.

    Not a member of `UnitOfWork`: no Record Event buffer and no Project
    repository. Commits when the block succeeds and rolls back when it raises.
    """

    @abstractmethod
    def __enter__(self) -> ScenarioUnitOfWork:
        """Begin the transaction and return the unit of work it belongs to."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Commit when the block succeeded, roll back when it did not."""

    @property
    @abstractmethod
    def scenarios(self) -> ScenarioRepository:
        """The plane repository, inside this transaction."""

    @property
    @abstractmethod
    def schedules(self) -> ScheduleRepository:
        """The S5 Schedule repository on the same connection."""


@dataclass(frozen=True, slots=True)
class ScenarioRecordBuilders:
    """The plane's pure record builders, injected by the composition root (S6-3).

    `new_version(content, *, label, note=None, snapshot=None, ops=None,
    applied=None)` canonicalizes, bounds and compresses one version, and
    `new_output(validated, *, distribution_spec)` one client-asserted output,
    both outside any transaction (S6-2-D14). They live in the plane persistence
    (`infrastructure.persistence.schedule_scenarios`), which the application
    may not import; `bootstrap/gateway.py` hands them over here.
    """

    new_version: Callable[..., NewScenarioVersion]
    new_output: Callable[..., NewScenarioOutput]


class ScenarioCpmRunner(Protocol):
    """`compute_and_store_cpm_run` with its engine bound (section 15.14, S6-3-D10).

    The composition root (`bootstrap/gateway.py`) binds the work engine, so the
    application reaches the leased compute without importing the plane
    persistence. `admit_write(repository, principal_id, new_bytes)` is the
    client write-budget check, called before the leased compute with
    `new_bytes=None` (only on the compute path: nothing stored yet) and again
    in the write transaction with the bytes the write stores (0 for a
    natural-key hit); `admit_compute(used, requested)` is the hourly
    CPM-units check, called under the lease.
    """

    def __call__(
        self,
        principal_id: str,
        version_id: str,
        *,
        capability_key: str,
        request_digest: str,
        writer: PlaneProvenance,
        admit_compute: Callable[[int, int], None],
        admit_write: Callable[[ScenarioRepository, str, int | None], None] = ...,
        compute: Callable[[ScenarioContent], CpmResult] = ...,
        clock: Callable[[], datetime] = ...,
    ) -> CpmRunWritten:
        """Replay, a natural-key hit, or one leased compute and its write."""


# --- WP-MTG-02 Meeting records ports -----------------------------------------
#
# The values below cross the Meeting port. None of them carries a `principal_id`:
# the Principal is a parameter on every `MeetingRepository` method, taken from
# the authenticated request, and the repository stamps it on every write and
# constrains every read by it (plan D-23/D-24). Reads answer in the public
# `contracts.v1.meetings` views, so the application and the transports see one
# shape of a Meeting.


@dataclass(frozen=True, slots=True)
class MeetingWriteRequestRecord:
    """One durable `meeting_write_requests` row, as the arbitration reads it.

    `completed_at is None` is an incomplete reservation, which names no result.
    A completed row names what the original write produced and carries its
    immutable receipt, so a replay can answer with the original receipt beside
    the current aggregate (package section 35.7). A completed
    `meetings.create`/`meetings.update` row carries its Meeting receipt; a
    completed `meetings.series.update` row carries its series receipt; a create
    that also created its series carries both.
    """

    capability: str
    request_digest: str
    created_at: datetime
    completed_at: datetime | None = None
    meeting_id: str | None = None
    meeting_series_id: str | None = None
    meeting_history_id: str | None = None
    meeting_series_history_id: str | None = None
    result_version: int | None = None
    meeting_receipt: MeetingHistoryView | None = None
    series_receipt: MeetingSeriesHistoryView | None = None


@dataclass(frozen=True, slots=True)
class MeetingRecord:
    """The scalar state of one Meeting occurrence, exactly as it is written.

    `created_at` is written by `insert_meeting` only. `meeting_series_id` is
    written by `insert_meeting` and rewritten by `update_meeting`: series
    membership is reassignable through `meetings.update` (operator decision
    2026-10-09, retiring AC-007), where `None` is a standalone Meeting.
    """

    meeting_id: str
    meeting_series_id: str | None
    title: str
    start_at: datetime
    end_at: datetime | None
    timezone_name: str
    status: MeetingStatus
    cancelled_at: datetime | None
    location_text: str | None
    virtual_meeting_url: str | None
    description: str | None
    project_id: str | None
    version: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingAttendeeRecord:
    """One active attendee relationship to insert: its minted id and snapshot."""

    attendee_id: str
    attendee: NormalizedAttendee


@dataclass(frozen=True, slots=True)
class MeetingAttachmentRecord:
    """One active Meeting-to-ManagedDocument relationship to insert."""

    attachment_id: str
    document_id: str


@dataclass(frozen=True, slots=True)
class MeetingTranscriptRecord:
    """One attached transcript version, metadata only (PREPLOOP WP1).

    The text snapshot is written beside it (`insert_transcript`) and read back
    only as a bounded slice (`read_record_heads`), so this record never carries
    up to two million characters through a code path that only needs a receipt.
    `recording_*` are the publishing client's statements, stored as stated.
    """

    transcript_id: str
    meeting_id: str
    version_number: int
    is_current: bool
    workspace_id: str
    path: str
    sha256: str
    size_bytes: int
    format: str
    utterance_count: int
    last_offset_seconds: int
    character_count: int
    attached_by: str
    attached_at: datetime
    recording_source: str | None = None
    recording_source_recording_id: str | None = None
    recording_source_version: int | None = None
    recording_started_at: datetime | None = None
    recording_duration_ms: int | None = None
    recording_language: str | None = None


@dataclass(frozen=True, slots=True)
class MeetingMatchCandidate:
    """One of the Principal's Meetings as the transcript backfill matches it (PREPLOOP WP1).

    Identity, title, start and series only: what the operator backfill needs to
    match a `YYYYMMDD-<title>` folder to a Meeting, and nothing it would print
    beyond the candidate list of its report.
    """

    meeting_id: str
    title: str
    start_at: datetime
    status: str
    meeting_series_id: str | None = None
    series_title: str | None = None


@dataclass(frozen=True, slots=True)
class MeetingRecordNoteHead:
    """A Meeting's current notes head as the record read returns it: text and metadata."""

    note_version_id: str
    version_number: int
    content_markdown: str = field(repr=False)
    content_sha256: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingRecordHead:
    """One owned Meeting's record: its notes head, its current transcript and one text slice.

    `transcript_text` is the stored snapshot's code points `[offset, offset +
    limit)` (empty when there is no current transcript or the offset is past
    its end); `transcript.character_count` is the whole snapshot's length.
    """

    meeting_id: str
    notes: MeetingRecordNoteHead | None
    transcript: MeetingTranscriptRecord | None
    transcript_text: str = field(repr=False, default="")
    #: Only with a cutoff.
    facts: MeetingFacts | None = None


@dataclass(frozen=True, slots=True)
class MeetingNoteRecord:
    """One immutable full-body note version to insert.

    `supersedes_note_version_id` is `None` exactly for `version_number == 1`;
    `meeting_history_id` is the receipt of the write that created it.
    """

    note_version_id: str
    meeting_id: str
    version_number: int
    supersedes_note_version_id: str | None
    content_markdown: str
    content_sha256: str
    meeting_history_id: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingPrepRecord:
    """One immutable full-body prep-brief version to insert (ADR-020 C1).

    `supersedes_prep_version_id` is `None` exactly for `version_number == 1`;
    `meeting_history_id` is the receipt of the write that created it.
    """

    prep_version_id: str
    meeting_id: str
    version_number: int
    supersedes_prep_version_id: str | None
    content_markdown: str
    content_sha256: str
    meeting_history_id: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingEntityState:
    """What an attendee Entity reference validates against, read under `FOR SHARE`."""

    entity_id: str
    entity_type: str
    status: str


@dataclass(frozen=True, slots=True)
class MeetingCursorAnchor:
    """The keyset position of a resolved `after` anchor."""

    start_at: datetime
    meeting_id: str


@dataclass(frozen=True, slots=True)
class MeetingListPage:
    """One bounded page of Meeting list rows, and whether another page follows."""

    entries: tuple[MeetingListEntry, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class MeetingNoteVersionRecord:
    """One immutable `meeting_note_versions` row (record lineage S1 contract 7.2).

    `body` is the exact stored text; it leaves the application only through
    `meetings.notes.read_version` with `include_body`. `is_current` says no
    later version supersedes this one.
    """

    note_version_id: str
    meeting_id: str
    version_number: int
    supersedes_note_version_id: str | None
    content_sha256: str
    body: str
    recorded_at: datetime
    is_current: bool


@dataclass(frozen=True, slots=True)
class MeetingPrepVersionRecord:
    """One immutable `meeting_prep_versions` row (ADR-020 C4, C6).

    `body` is the exact stored text. `is_current` says no later version
    supersedes this one. Not record-lineage evidence (ADR-020 Consequences).
    """

    prep_version_id: str
    meeting_id: str
    version_number: int
    supersedes_prep_version_id: str | None
    content_sha256: str
    body: str
    recorded_at: datetime
    is_current: bool


@dataclass(frozen=True, slots=True)
class MeetingNoteVersionPage:
    """One page of a Meeting's note versions, newest first, and whether more follow."""

    entries: tuple[MeetingNoteVersionRecord, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class MeetingSeriesProviderBindingRecord:
    """One append-only provider series binding (communications intelligence WP2).

    Binds one MeetingSeries to one provider series `(calendar_ref,
    series_ical_uid)`; every occurrence binding of that UID resolves to it.
    """

    series_binding_id: str
    meeting_series_id: str
    calendar_ref: str
    series_ical_uid: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingProviderBindingRecord:
    """One Meeting's provider binding (contract section 12.1).

    The identity is `(calendar_ref, ical_uid, occurrence_original_start_utc)`,
    with `series_ical_uid` present exactly for an occurrence; identity columns
    are immutable. The provider event id, its format, the provider state and
    the `last_seen_*` observation and the `last_applied_generated_at_utc`
    ordering stamp are mutable attributes, and `version` counts
    material attribute changes only (a new observation of identical attributes
    refreshes `last_seen_*` without a version bump).
    """

    binding_id: str
    meeting_id: str
    calendar_ref: str
    ical_uid: str
    occurrence_original_start_utc: datetime | None
    series_ical_uid: str | None
    provider_event_id: str | None
    provider_event_id_format: ProviderEventIdFormat
    provider_state: ProviderBindingState
    last_seen_source_sha256: str | None
    last_seen_record_ordinal: int | None
    last_seen_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    #: The `generated_at_utc` of the last publication a sync applied (WP2-F1):
    #: the ordering stamp a later, older record is refused against. `None`
    #: after an explicit bind, until a sync applies a record.
    last_applied_generated_at_utc: datetime | None = None
    #: The ingest snapshot whose record created this binding (WP3b, Manager
    #: ruling D10): set once by a sync create, `None` after an explicit bind,
    #: and immutable.
    origin_snapshot_id: str | None = None
    #: The ingest snapshot of the `last_seen_*` observation: present exactly
    #: when `last_seen_source_sha256` is, and naming a snapshot of that digest.
    last_seen_snapshot_id: str | None = None


@dataclass(frozen=True, slots=True)
class CoveredProviderBinding:
    """A binding a coverage window reaches, with its bound Meeting's current start (WP3b D7)."""

    binding: MeetingProviderBindingRecord
    meeting_start_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingContextInput:
    """What one Meeting contributes to `meetings.context.read` (communications intelligence WP5).

    The core is `meetings.read`'s, less the location, the URL and the bodies:
    the description, the current note head and the current prep head are
    carried only as identifier-scan inputs, each capped at
    `IDENTIFIER_SCAN_CHARACTERS` with `truncated` stating a longer field (ruling
    D14), and `None` when the Meeting has none. `attendees` are the active
    ones, in `meetings.read` order. `provider_binding` is the Meeting's binding
    view (ruling D10: answered by the context read only) or `None`;
    `review_marked` says a `no_provider_event` review mark exists.
    `project_number` is the linked Project's number, `None` without a Project
    or without a number.
    """

    meeting_id: str
    meeting_series_id: str | None
    series_title: str | None
    title: str
    status: MeetingStatus
    start_at: datetime
    end_at: datetime | None
    timezone_name: str
    project_id: str | None
    version: int
    attendees: tuple[MeetingAttendeeView, ...]
    description: ContextText | None
    note: ContextText | None
    prep: ContextText | None
    provider_binding: MeetingProviderBindingView | None
    review_marked: bool
    project_number: str | None


@dataclass(frozen=True, slots=True)
class MeetingHistoryCandidate:
    """One candidate occurrence of the batch's `ordinal`-th history target (WP-SERIESCTX)."""

    ordinal: int
    occurrence: PastOccurrence


@dataclass(frozen=True, slots=True)
class MeetingHistoryPrep:
    """A past occurrence's current prep head, as metadata: never its text."""

    prep_version_id: str
    version_number: int


@dataclass(frozen=True, slots=True)
class MeetingHistoryHead:
    """A past occurrence's current prep and note heads, metadata only (WP-SERIESCTX).

    `note` is exactly the `meetings.notes.versions` entry of the current note
    head (`is_current` true); never a body.
    """

    meeting_id: str
    prep: MeetingHistoryPrep | None
    note: MeetingNoteVersionEntry | None


class MeetingRepository(ABC):
    """The Meeting records tables, on the general unit of work's connection.

    The operation set is exactly package section 35.10's: reserve, read and
    complete a write request; lock a Meeting or MeetingSeries parent `FOR
    UPDATE`; lock referenced Person Entities `FOR SHARE` in ascending id order;
    read Project, ManagedDocument and existing-series references without any row
    lock; write the parent, its attendee and attachment relations, its immutable
    history and note versions; and read, list and search. No method locks a child
    row, a Project or a ManagedDocument.

    Absent and foreign rows are indistinguishable: every read and every lock is
    constrained to `principal_id`, so another Principal's row answers exactly as
    a missing one does.
    """

    # --- write-request arbitration ---------------------------------------

    @abstractmethod
    def reserve_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        request_digest: str,
        *,
        created_at: datetime,
    ) -> MeetingWriteRequestRecord | None:
        """Reserve first use of the key, or answer with the durable winner.

        `None`: this transaction now owns the incomplete reservation. A record:
        the same digest already completed, so the caller replays it. A different
        digest raises `MeetingIdempotencyConflictError`; the same digest still
        incomplete after the competing transaction ended raises
        `RepositoryFailureError`. No raw `IntegrityError` escapes.
        """

    @abstractmethod
    def read_write_request(
        self, principal_id: str, capability: str, idempotency_key: str
    ) -> MeetingWriteRequestRecord | None:
        """The durable request row for this key, or `None`. Nonlocking."""

    @abstractmethod
    def complete_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        *,
        request_digest: str,
        meeting_id: str | None,
        meeting_series_id: str | None,
        meeting_history_id: str | None,
        meeting_series_history_id: str | None,
        result_version: int,
        completed_at: datetime,
    ) -> None:
        """Complete this transaction's own incomplete reservation, exactly once.

        Raises `RepositoryFailureError` when no incomplete reservation with this
        digest exists in this transaction's view.
        """

    # --- parent locks and reference reads ---------------------------------

    @abstractmethod
    def lock_meeting_for_update(self, principal_id: str, meeting_id: str) -> MeetingView | None:
        """`SELECT … FOR UPDATE` the Meeting row, then read its current view.

        Only the Meeting row is locked; children, series title and note head are
        read afterwards, under that lock, without row locks of their own.
        """

    @abstractmethod
    def lock_series_for_update(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesView | None:
        """`SELECT … FOR UPDATE` the MeetingSeries row. No occurrence is locked."""

    @abstractmethod
    def read_owned_series(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesView | None:
        """The MeetingSeries, read without a lock (occurrence create)."""

    @abstractmethod
    def share_lock_person_entities(
        self, principal_id: str, entity_ids: Collection[str]
    ) -> tuple[MeetingEntityState, ...]:
        """`SELECT … FOR SHARE` the named Entities, in ascending `entity_id` order.

        Returns the rows found in this Principal's partition, ascending; an
        absent or foreign id is simply missing. The caller validates PERSON and
        ACTIVE. An empty request issues no statement.
        """

    @abstractmethod
    def project_is_owned(self, principal_id: str, project_id: str) -> bool:
        """Whether this Principal owns the Project, in any state. Nonlocking."""

    @abstractmethod
    def owned_managed_documents(
        self, principal_id: str, document_ids: Collection[str]
    ) -> Mapping[str, DocumentState]:
        """The current state of each named document this Principal owns. Nonlocking.

        An absent or foreign document has no key. An empty request issues no
        statement.
        """

    # --- writes ------------------------------------------------------------

    @abstractmethod
    def insert_series(self, principal_id: str, series: MeetingSeriesView) -> None:
        """Insert one new MeetingSeries row."""

    @abstractmethod
    def update_series_title(
        self,
        principal_id: str,
        meeting_series_id: str,
        *,
        title: str,
        version: int,
        updated_at: datetime,
    ) -> None:
        """Rewrite the locked series' title and version. No occurrence changes."""

    @abstractmethod
    def insert_series_history(
        self,
        principal_id: str,
        receipt: MeetingSeriesHistoryView,
        *,
        idempotency_key: str,
        request_digest: str,
    ) -> None:
        """Insert one immutable MeetingSeries receipt."""

    @abstractmethod
    def insert_meeting(self, principal_id: str, meeting: MeetingRecord) -> None:
        """Insert one new Meeting occurrence row."""

    @abstractmethod
    def update_meeting(self, principal_id: str, meeting: MeetingRecord) -> None:
        """Rewrite the locked Meeting's mutable scalar state.

        Includes `meeting_series_id` (series reassignment, operator decision
        2026-10-09); never rewrites `meeting_id` or `created_at`. Neither the old
        nor the new series is locked or versioned. Raises
        `RepositoryFailureError` when the row is not in this partition.
        """

    @abstractmethod
    def retire_attendees(
        self,
        principal_id: str,
        meeting_id: str,
        attendee_ids: Collection[str],
        *,
        removed_at: datetime,
    ) -> int:
        """Stamp `removed_at` on the named active attendees; the count retired."""

    @abstractmethod
    def insert_attendees(
        self,
        principal_id: str,
        meeting_id: str,
        attendees: Sequence[MeetingAttendeeRecord],
        *,
        added_at: datetime,
    ) -> None:
        """Insert active attendee relationships, in the order given."""

    @abstractmethod
    def retire_attachments(
        self,
        principal_id: str,
        meeting_id: str,
        attachment_ids: Collection[str],
        *,
        removed_at: datetime,
    ) -> int:
        """Stamp `removed_at` on the named active attachments; the count retired.

        Only the relation is retired: the ManagedDocument is never touched.
        """

    @abstractmethod
    def insert_attachments(
        self,
        principal_id: str,
        meeting_id: str,
        attachments: Sequence[MeetingAttachmentRecord],
        *,
        added_at: datetime,
    ) -> None:
        """Insert active attachment relationships, in the order given."""

    @abstractmethod
    def insert_meeting_history(
        self,
        principal_id: str,
        receipt: MeetingHistoryView,
        *,
        meeting_series_id: str | None,
        idempotency_key: str,
        request_digest: str,
    ) -> None:
        """Insert one immutable Meeting receipt."""

    @abstractmethod
    def insert_note_version(self, principal_id: str, note: MeetingNoteRecord) -> None:
        """Insert one immutable note version."""

    @abstractmethod
    def insert_prep_version(self, principal_id: str, prep: MeetingPrepRecord) -> None:
        """Insert one immutable prep-brief version (ADR-020 C2)."""

    # --- reads -------------------------------------------------------------

    @abstractmethod
    def current_note(self, principal_id: str, meeting_id: str) -> MeetingNoteView | None:
        """The Meeting's current note head: the version no other supersedes."""

    @abstractmethod
    def read_prep_head(self, principal_id: str, meeting_id: str) -> MeetingPrepVersionRecord | None:
        """The Meeting's current prep head (ADR-020 C4), or `None` when it has none.

        `None` too when the Meeting is absent or foreign: the caller decides
        whether the Meeting itself exists.
        """

    @abstractmethod
    def read_prep_version(
        self, principal_id: str, meeting_id: str, version_number: int
    ) -> MeetingPrepVersionRecord | None:
        """One prep version by number under that Meeting of this Principal, or `None`."""

    @abstractmethod
    def read_meeting(self, principal_id: str, meeting_id: str) -> MeetingView | None:
        """The Meeting's full current view, or `None` when absent or foreign."""

    @abstractmethod
    def read_context_inputs(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> tuple[MeetingContextInput, ...]:
        """The context inputs of every named Meeting of this Principal, set-based (WP5).

        In first-occurrence request order, duplicates dropped; an absent or
        foreign id is simply missing from the answer. The statement count is
        fixed (seven: core, attendees, note heads, prep heads, bindings, review
        marks, Projects), whatever the number of Meetings.
        """

    @abstractmethod
    def context_history_candidates(
        self, principal_id: str, targets: Sequence[HistoryTarget]
    ) -> tuple[MeetingHistoryCandidate, ...]:
        """Every candidate occurrence of every target, in one statement (WP-SERIESCTX).

        For the target at position `i` (`ordinal` `i`): this Principal's
        Meetings not in `HISTORY_EXCLUDED_STATUSES` that start in its
        `window` and either share its series or may share its normalized
        title -- a superset of the title match, which `select_history`
        decides exactly. Each with its active attendees' Entities and emails.
        Ordered by ordinal, `start_at` descending, then `meeting_id`.
        """

    @abstractmethod
    def context_history_heads(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> tuple[MeetingHistoryHead, ...]:
        """The current prep and note heads of the named Meetings, metadata only, in one statement.

        One entry per named Meeting of this Principal that has either head, in
        `meeting_id` order.
        """

    @abstractmethod
    def list_meetings(
        self, principal_id: str, request: MeetingListRequest, *, now: datetime
    ) -> MeetingListPage:
        """One keyset page over `(start_at, meeting_id)` under the request's filters.

        An `after` anchor is resolved through `resolve_cursor_anchor`.
        """

    @abstractmethod
    def search_meetings(
        self, principal_id: str, request: MeetingSearchRequest, *, now: datetime
    ) -> MeetingListPage:
        """One keyset page of Meetings matching the query under the filters.

        The query matches the core text, the series title, the current note or
        the current prep (ADR-020 C5) only; attendee names and emails are never
        searched lexically.
        """

    @abstractmethod
    def resolve_cursor_anchor(
        self,
        principal_id: str,
        request: MeetingListRequest,
        *,
        now: datetime,
        query: str | None = None,
    ) -> MeetingCursorAnchor:
        """The keyset position of `request.after` under the identical filters.

        Raises `MeetingCursorError` when the anchor is absent, foreign, or
        outside the filter set (and, with `query`, outside the match set).
        """

    # --- note history (record lineage S1 contract section 7.2) ----------------

    @abstractmethod
    def meeting_is_owned(self, principal_id: str, meeting_id: str) -> bool:
        """Whether this Principal holds the Meeting, in any status. Nonlocking."""

    @abstractmethod
    def list_note_versions(
        self, principal_id: str, meeting_id: str, *, page_size: int, after: str | None
    ) -> MeetingNoteVersionPage:
        """One page of the Meeting's note versions, `version_number DESC`.

        Raises `MeetingCursorError` when `after` names no note version of this
        Meeting and Principal.
        """

    @abstractmethod
    def read_note_version(
        self, principal_id: str, meeting_id: str, note_version_id: str
    ) -> MeetingNoteVersionRecord | None:
        """One note version under that Meeting of this Principal, or `None`."""

    # --- the Meeting record: transcripts and record-ready pairs (PREPLOOP WP1) ----

    @abstractmethod
    def read_current_transcript(
        self, principal_id: str, meeting_id: str
    ) -> MeetingTranscriptRecord | None:
        """The Meeting's current transcript version, or `None` (also when absent or foreign)."""

    @abstractmethod
    def read_transcript_by_digest(
        self, principal_id: str, meeting_id: str, sha256: str
    ) -> MeetingTranscriptRecord | None:
        """The version of this Meeting whose bytes had `sha256`, current or not, or `None`."""

    @abstractmethod
    def next_transcript_version_number(self, principal_id: str, meeting_id: str) -> int:
        """One more than the Meeting's highest transcript version number (1 for the first)."""

    @abstractmethod
    def retire_current_transcript(self, principal_id: str, meeting_id: str) -> int:
        """Set `is_current` false on the Meeting's current version; how many rows changed."""

    @abstractmethod
    def insert_transcript(
        self, principal_id: str, transcript: MeetingTranscriptRecord, content_text: str
    ) -> None:
        """Insert one transcript version with its text snapshot."""

    @abstractmethod
    def insert_record_ready_pair(
        self,
        principal_id: str,
        meeting_id: str,
        *,
        ready_number: int,
        note_version_id: str,
        transcript_id: str,
        event_id: str,
        recorded_at: datetime,
    ) -> bool:
        """Record one (notes head, transcript) pair; `False` when the pair is already recorded.

        The pair's UNIQUE is the conflict target: a pair recorded before (a
        replay, or a concurrent writer that committed first) inserts nothing and
        answers `False`, and the caller stages no event. Any other conflict raises.
        """

    @abstractmethod
    def next_record_ready_number(self, principal_id: str, meeting_id: str) -> int:
        """One more than the Meeting's highest recorded ready pair (1 for the first)."""

    @abstractmethod
    def read_record_heads(
        self,
        principal_id: str,
        meeting_ids: Sequence[str],
        *,
        transcript_offset: int,
        transcript_limit: int,
        known_before: datetime | None = None,
    ) -> tuple[MeetingRecordHead, ...]:
        """The record of every named Meeting of this Principal, in request order.

        With `known_before`, the notes and transcript are the newest versions stored
        strictly before it, and `facts` says what the Meeting's schedule is and what
        came later.

        An absent or foreign id is missing from the answer. Each head carries
        the current notes head (text and metadata), the current transcript's
        metadata, and the transcript text slice `[offset, offset + limit)` cut
        in the database, so the whole snapshot is never read.
        """

    # --- provider bindings (communications intelligence WP2) -----------------

    @abstractmethod
    def lock_provider_binding_writers(self, principal_id: str) -> None:
        """Serialize this Principal's binding writers until the transaction ends (WP3b D8).

        `pg_advisory_xact_lock(MEETING_PROVIDER_BINDING_LOCK_CLASS,
        hashtext(principal_id))`: every writer of a provider binding takes it
        first -- the sync apply of a publication, its `not_seen` pass, the
        `meetings.provider.bind` bind and unbind, and the WP3b-S4 reconcile --
        so no two of them interleave row locks for one Principal. Re-entrant
        within a transaction; released only by commit or rollback.
        """

    @abstractmethod
    def lock_provider_bindings_in_window(
        self,
        principal_id: str,
        calendar_refs: Collection[str],
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CoveredProviderBinding, ...]:
        """`SELECT … FOR UPDATE` the bindings a coverage window reaches (WP3b D7).

        Every binding whose `calendar_ref` is one of `calendar_refs` and whose
        bound Meeting's current `start_at` lies in `[start_utc, end_utc]`
        (inclusive), with that start. Only the binding rows are locked, in key
        order `(calendar_ref, ical_uid, occurrence_original_start_utc NULLS
        FIRST)`; the Meeting is read, never locked or written.
        """

    @abstractmethod
    def lock_provider_binding(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        occurrence_original_start_utc: datetime | None,
    ) -> MeetingProviderBindingRecord | None:
        """`SELECT … FOR UPDATE` the binding with this provider identity, or `None`.

        `occurrence_original_start_utc is None` names the single-meeting binding.
        """

    @abstractmethod
    def provider_uid_bound_as_other_kind(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        *,
        occurrence: bool,
    ) -> bool:
        """Whether this UID is bound as the other kind (D9). Nonlocking.

        With `occurrence=True`: is it bound as a single meeting; with `False`:
        is any occurrence of it bound.
        """

    @abstractmethod
    def read_series_provider_binding(
        self, principal_id: str, calendar_ref: str, series_ical_uid: str
    ) -> MeetingSeriesProviderBindingRecord | None:
        """The series binding of this provider series, or `None`. Nonlocking."""

    @abstractmethod
    def read_provider_binding_for_meeting(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderBindingRecord | None:
        """The one binding of this Meeting (D9), or `None`. Nonlocking."""

    @abstractmethod
    def lock_provider_binding_for_meeting(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderBindingRecord | None:
        """`SELECT … FOR UPDATE` the one binding of this Meeting (D9), or `None`.

        The unbind takes it before the Meeting lock: the provider sync locks a
        binding and then its Meeting, so every binding writer locks in that order.
        """

    @abstractmethod
    def read_series_provider_binding_for_series(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesProviderBindingRecord | None:
        """The series binding of this MeetingSeries, or `None`. Nonlocking.

        `meetings.provider.bind` reads it under the Meeting lock to refuse
        binding an occurrence whose series is bound to a different provider UID.
        """

    @abstractmethod
    def delete_provider_binding(self, principal_id: str, binding_id: str) -> None:
        """Delete one Meeting's binding (the `meetings.provider.bind` unbind).

        Series bindings are append-only and never deleted. Raises
        `RepositoryFailureError` when the row is not in this partition.
        """

    @abstractmethod
    def insert_series_provider_binding(
        self, principal_id: str, binding: MeetingSeriesProviderBindingRecord
    ) -> None:
        """Insert one append-only series binding."""

    @abstractmethod
    def insert_provider_binding(
        self, principal_id: str, binding: MeetingProviderBindingRecord
    ) -> None:
        """Insert one Meeting provider binding."""

    @abstractmethod
    def update_provider_binding(
        self, principal_id: str, binding: MeetingProviderBindingRecord
    ) -> None:
        """Rewrite the locked binding's mutable attributes, version and `updated_at`.

        Never rewrites an identity column. Raises `RepositoryFailureError` when
        the row is not in this partition.
        """


# --- Record lineage S1: the Issue plane (S1 contract sections 6 and 7) ---------
#
# The values below cross the Issue port. None carries a `principal_id`: the
# Principal is a parameter on every `IssueRepository` method, taken from the
# authenticated request, and the repository stamps it on every write and
# constrains every read by it. Every method runs on the general unit of work's
# connection, inside the one transaction `ApplicationService.invoke` opened.


class LineageIdempotencyConflictError(PortError):
    """One lineage idempotency key was reused with a different request digest."""


class IssueCursorError(PortError):
    """An `issues.list` `after` anchor is absent, foreign or outside the filter."""


@dataclass(frozen=True, slots=True)
class LineageWriteRequestRecord:
    """One completed `lineage_write_requests` row, as a replay reads it.

    Only completed rows cross the port: an incomplete reservation behind a
    conflicting insert is an internal failure, never a replay.
    """

    capability: str
    request_digest: str
    completed_at: datetime
    result_issue_id: str | None = None
    result_issue_version: int | None = None
    result_membership_event_id: str | None = None
    result_link_id: str | None = None
    result_link_revision_no: int | None = None
    result_created: bool | None = None
    #: Record lineage S2 (S2 contract section 4.1): a handoff's event and a
    #: composite's native record (its links are in `lineage_write_request_links`).
    result_handoff_id: str | None = None
    result_record_family: str | None = None
    result_record_id: str | None = None
    #: Record lineage S3 (S3 contract section 4.1): a handoff correction, a
    #: backfill run and its checkpoint, and the commit mark the write took
    #: (null for a backfill plan and for a pre-S3 row).
    result_handoff_correction_id: str | None = None
    result_backfill_run_id: str | None = None
    result_backfill_checkpoint: int | None = None
    commit_seq: int | None = None


@dataclass(frozen=True, slots=True)
class IssueRecord:
    """The `situations` row of one Issue (`kind = 'issue_workstream'`).

    `closed_at` and `outcome` are set exactly while the Issue is `closed` (S2).
    """

    issue_id: str
    version: int
    state: SituationState
    title: str
    description: str | None
    opened_at: datetime
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None = None
    outcome: str | None = None


@dataclass(frozen=True, slots=True)
class IssueRevisionRecord:
    """One immutable `issue_revisions` row."""

    issue_id: str
    version: int
    revision_id: str
    predecessor_version: int | None
    action: IssueRevisionAction
    state: SituationState
    title: str
    description: str | None
    authority_class: str
    decision_channel: str
    source_capability: str
    recorded_at: datetime
    #: Record lineage S2 (S2 contract section 4.1): a `closed` revision's
    #: `closed_at` and `outcome` (a `corrected` one copies them), a `reopened`
    #: one's `reason`, and a closing or reopening revision's evidence set in
    #: canonical order with its stored digest (withheld from every view).
    closed_at: datetime | None = None
    outcome: str | None = None
    reason: str | None = None
    evidence: tuple[LineageLinkEvidence, ...] = ()
    evidence_set_digest: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectLinkEventRecord:
    """One immutable `issue_project_membership_events` row, with its link's `psit_`.

    `project_situation_id` is the `project_situations` row the event's triplet
    names; it never changes after the link's first event.
    """

    membership_event_id: str
    project_id: str
    issue_id: str
    project_situation_id: str
    revision_no: int
    predecessor_revision_no: int | None
    action: IssueProjectMembershipAction
    state: IssueProjectMembershipState
    evidence_anchor_id: str | None
    reason: str | None
    acceptance_basis: str
    authority_class: str
    decision_channel: str
    source_capability: str
    recorded_at: datetime
    #: Record lineage S3.1 (S3.1 contract sections 4.1 and 5.1): the
    #: authenticated OAuth client of a remote writer (else `None`) and the
    #: client's declared, unverified `user_directed` claim.
    asserting_client_id: str | None = None
    user_directed_claim: bool = False


@dataclass(frozen=True, slots=True)
class LineageWriterBudget:
    """The completed client lineage write requests a section 4.8 bound counts.

    Record lineage S3.1 (S3.1 contract section 4.8): `bucket_hour` and
    `bucket_day` are the writer bucket's -- `(decision_channel,
    asserting_client_id)` -- completed requests with `created_at` after the
    hour and day starts; `principal_day` every client bucket's of the
    Principal after the day start.
    """

    bucket_hour: int
    bucket_day: int
    principal_day: int


@dataclass(frozen=True, slots=True)
class IssueListPage:
    """One bounded keyset page of Issues, and whether another page follows."""

    entries: tuple[IssueRecord, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class LineageSourceVersion:
    """One evidence source version, read under `FOR SHARE` (S1 contract 3.2, 5.2).

    `body` is the exact stored text (`meeting_note_versions.content_markdown`
    or `capture_versions.content`), read only to verify a passage digest and
    never returned. `classification` is the Capture version's, `None` for a
    Meeting note version.
    """

    version_number: int
    content_sha256: str
    body: str
    classification: str | None = None


class IssueRepository(ABC):
    """The Issue plane's rows, on the general unit of work's connection.

    The operation set is S1 contract section 6.2's lock order for the Issue and
    Project-link writes: reserve and complete a `lineage_write_requests` row;
    lock an Issue `FOR UPDATE` (a write that changes it) or `FOR SHARE`; share
    the Project and every evidence source; claim the `project_situations`
    triplet row `FOR UPDATE`; write the Issue, its immutable revision, the link
    and its immutable membership event, and a reused-or-inserted evidence
    anchor; and read. Reads take no locks.
    """

    @abstractmethod
    def reserve_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        request_digest: str,
        *,
        created_at: datetime,
        decision_channel: str | None = None,
        asserting_client_id: str | None = None,
    ) -> LineageWriteRequestRecord | None:
        """Reserve the request identity, or answer the committed winner.

        `None` when this call reserved it. A completed winner with the same
        digest is returned for replay; one with another digest raises
        `LineageIdempotencyConflictError`. S3.1 (section 5.2): the reserved row
        records its writer -- the decision channel and, for a remote client,
        its OAuth client id -- which never changes afterwards.
        """

    @abstractmethod
    def complete_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        *,
        request_digest: str,
        completed_at: datetime,
        result_issue_id: str | None = None,
        result_issue_version: int | None = None,
        result_membership_event_id: str | None = None,
        result_link_id: str | None = None,
        result_link_revision_no: int | None = None,
        result_created: bool | None = None,
        result_handoff_id: str | None = None,
        result_record_family: str | None = None,
        result_record_id: str | None = None,
        result_handoff_correction_id: str | None = None,
        result_backfill_run_id: str | None = None,
        result_backfill_checkpoint: int | None = None,
    ) -> None:
        """Complete this transaction's reservation with its one result group.

        S3 section 4.1: the row also records `commit_seq`, the commit mark this
        transaction holds for the Principal (`take_commit_mark`), or null when
        it took none -- a `records.backfill.plan`, which writes no fact.
        """

    @abstractmethod
    def insert_issue(
        self, principal_id: str, issue: IssueRecord, revision: IssueRevisionRecord
    ) -> None:
        """Insert a new Issue `situations` row and its first revision."""

    @abstractmethod
    def lock_issue(
        self, principal_id: str, issue_id: str, *, for_update: bool
    ) -> IssueRecord | None:
        """Lock one Issue of this Principal, or `None` (absent, foreign or context)."""

    @abstractmethod
    def update_issue(
        self, principal_id: str, issue: IssueRecord, revision: IssueRevisionRecord
    ) -> None:
        """Write the Issue's next revision and the matching `situations` row."""

    @abstractmethod
    def read_issue(self, principal_id: str, issue_id: str) -> IssueRecord | None:
        """One Issue of this Principal without a lock, or `None`."""

    @abstractmethod
    def read_issue_revision(
        self, principal_id: str, issue_id: str, version: int
    ) -> IssueRevisionRecord | None:
        """One immutable Issue revision with its evidence set, or `None`."""

    @abstractmethod
    def latest_closing_revision(
        self, principal_id: str, issue_id: str, *, at_or_below: int
    ) -> IssueRevisionRecord | None:
        """The latest `closed` revision at or below `at_or_below`, with its evidence, or `None`.

        Record lineage S2 (S2 contract section 7.1, `IssueClosureView`).
        """

    def issue_revisions_known_at(
        self,
        principal_id: str,
        issue_id: str,
        cut: LineageFactCut,
        *,
        after: int | None,
        limit: int,
    ) -> tuple[IssueRevisionRecord, ...]:
        """One Issue's revisions known at `cut`, by `version`, after `after`, with evidence.

        `issues.history` (S3 contract section 7.3); at most `limit`. No lock.
        Non-abstract: a fake that serves no history never needs it.
        """
        raise NotImplementedError

    @abstractmethod
    def list_issues(
        self,
        principal_id: str,
        *,
        page_size: int,
        after: str | None,
        state: SituationState | None,
        project_id: str | None,
    ) -> IssueListPage:
        """One keyset page ordered `(created_at DESC, situation_id DESC)`.

        Raises `IssueCursorError` when `after` names no Issue inside the same
        filter set.
        """

    @abstractmethod
    def project_links(
        self, principal_id: str, issue_id: str, *, limit: int
    ) -> tuple[ProjectLinkEventRecord, ...]:
        """The latest event of each of the Issue's Project links, at most `limit`.

        Ordered active first, then by `project_id`.
        """

    @abstractmethod
    def share_project(self, principal_id: str, project_id: str) -> bool:
        """`FOR SHARE` on a Project of this Principal; `False` when it has none."""

    @abstractmethod
    def claim_project_link(
        self,
        principal_id: str,
        *,
        project_id: str,
        issue_id: str,
        project_situation_id: str,
        linked_at: datetime,
        association_evidence_ref: str | None,
    ) -> str:
        """Insert the triplet row unless one stands, lock it `FOR UPDATE`, return its id."""

    @abstractmethod
    def latest_membership_event(
        self, principal_id: str, project_id: str, issue_id: str
    ) -> ProjectLinkEventRecord | None:
        """The latest event of one Project link, or `None` when it has none."""

    @abstractmethod
    def insert_membership_event(self, principal_id: str, event: ProjectLinkEventRecord) -> None:
        """Append one immutable Project-link membership event."""

    @abstractmethod
    def read_membership_event(
        self, principal_id: str, membership_event_id: str
    ) -> ProjectLinkEventRecord | None:
        """One immutable membership event, or `None`."""

    @abstractmethod
    def share_note_version(
        self, principal_id: str, meeting_id: str, note_version_id: str
    ) -> LineageSourceVersion | None:
        """`FOR SHARE` on a Meeting note version under that Meeting, or `None`."""

    @abstractmethod
    def share_capture_root(self, principal_id: str, capture_id: str) -> bool:
        """`FOR SHARE` on a Capture root of this Principal; `False` when it has none."""

    @abstractmethod
    def share_capture_version(
        self, principal_id: str, capture_id: str, version_id: str
    ) -> LineageSourceVersion | None:
        """`FOR SHARE` on a Capture version under that Capture root, or `None`."""

    @abstractmethod
    def capture_root_is_archived(self, principal_id: str, capture_id: str) -> bool:
        """Whether the owned root's current lifecycle projection is archived."""

    @abstractmethod
    def capture_root_has_restricted_version(self, principal_id: str, capture_id: str) -> bool:
        """Whether any committed version of the owned root is `restricted_local`."""

    @abstractmethod
    def admit_anchor(
        self, principal_id: str, anchor: EvidenceAnchor, *, anchor_id: str, recorded_at: datetime
    ) -> str:
        """Reuse the anchor with this identity, or insert it; return its `anchor_id`."""

    # --- record lineage S2 (S2 contract sections 4.2, 6.2 and 6.4) ------------

    @abstractmethod
    def share_active_project_link(self, principal_id: str, project_id: str, issue_id: str) -> bool:
        """Whether the Project's link to the Issue is active, its triplet row `FOR SHARE`.

        The composites' Project qualification (section 6.4): the triplet row
        an `issues.project_links.end` claims `FOR UPDATE` is shared, so the
        answer cannot change before commit. `False` when no triplet row or no
        active latest event exists, for an absent, foreign or unlinked Project
        alike.
        """

    @abstractmethod
    def insert_write_request_links(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        links: Sequence[tuple[int, str, int]],
    ) -> None:
        """Record a composite request's `(ordinal, link_id, revision_no)` rows."""

    @abstractmethod
    def write_request_links(
        self, principal_id: str, capability: str, idempotency_key: str
    ) -> tuple[tuple[int, str, int], ...]:
        """A completed composite request's `(ordinal, link_id, revision_no)` rows, by ordinal."""

    # --- record lineage S3.1 (S3.1 contract sections 4.4 and 4.8) -------------

    def client_write_budget(
        self,
        principal_id: str,
        *,
        decision_channel: str,
        asserting_client_id: str | None,
        hour_since: datetime,
        day_since: datetime,
    ) -> LineageWriterBudget:
        """The section 4.8 counts over completed client `lineage_write_requests` rows.

        Read by a writer holding the Principal's commit mark, so the counts
        cannot change before it commits. Non-abstract: a fake that writes no
        lineage fact never needs it.
        """
        raise NotImplementedError

    def project_link_confirmed(self, principal_id: str, project_id: str, issue_id: str) -> bool:
        """Whether any event of the `(project, issue)` link is `user_confirmed` (S3.1 4.4).

        Read under the triplet row lock. Non-abstract, on the same terms.
        """
        raise NotImplementedError


# --- Record lineage S1: memberships, associations and the reverse read ---------
#
# S1 contract sections 3.1, 3.2, 6.2, 6.3 and 7.2. As for the Issue plane, no
# value carries a `principal_id`; every method takes it as a parameter and runs
# on the general unit of work's connection inside `invoke`'s one transaction.


@dataclass(frozen=True, slots=True)
class LineageEndpoint:
    """One endpoint row after section 3.2 step 2: locked, owned, under its parent.

    Only the facts the step 3 linkability check needs: the Situation's kind,
    whether a Task is archived, a note version's Meeting, and a Capture
    version's root and classification.
    """

    family: RecordFamily
    record_id: str
    situation_kind: SituationKind | None = None
    task_archived: bool = False
    meeting_id: str | None = None
    capture_id: str | None = None
    classification: str | None = None
    #: Record lineage S2: a Situation's `state` (the closed-Issue rule, S2
    #: section 3.2), and a Task's, Commitment's or Constraint's native lifecycle
    #: token, acceptance and `version`, read under the same `FOR SHARE` (the
    #: membership `member_native_version` and the closure gate, S2 section 3.3).
    situation_state: str | None = None
    native_state: str | None = None
    evidence_state: str | None = None
    native_version: int | None = None
    #: Record lineage S2, the `escalated_from` assert-time rules (S2 section
    #: 3.1): a Task's or Constraint's `created_at`, and a Constraint's
    #: `project_id`, read under the same `FOR SHARE`.
    created_at: datetime | None = None
    project_id: str | None = None
    #: Schedule Scenarios S6-3 (schedule scenarios contract section 15.11.2),
    #: read with a plain `SELECT` (no row lock, S6-3-D21): whether a Schedule
    #: family row is linkable now (a terminal `complete`/`partial`, non-intake
    #: publication; a visible activity of a non-intake Series; an existing
    #: Baseline or plane row), and whether a Baseline is approved and not
    #: revoked (an `originated_from` from it needs that).
    schedule_linkable: bool = False
    baseline_approved: bool = False


@dataclass(frozen=True, slots=True)
class RecordLinkRecord:
    """One immutable `record_links` root."""

    link_id: str
    kind: RecordLinkKind
    from_ref: RecordRef
    to_ref: RecordRef
    relation_type: RelationType
    member_role: MemberRole | None
    context_issue_id: str | None
    normalized_identity: str
    authority_class: str
    decision_channel: str
    source_capability: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class LineageLinkEvidence:
    """One evidence row of a link revision: its anchor and the anchor's role there."""

    anchor_id: str
    anchor: EvidenceAnchor


@dataclass(frozen=True, slots=True)
class LinkRevisionRecord:
    """One immutable `record_link_revisions` row with its frozen evidence set.

    `evidence` is in the section 5.1 canonical order (the stored `ordinal`).
    """

    link_id: str
    revision_no: int
    revision_id: str
    predecessor_revision_no: int | None
    action: LinkRevisionAction
    lifecycle_state: LinkLifecycleState
    acceptance_basis: AcceptanceBasis
    authority_class: str
    decision_channel: str
    source_capability: str
    reason: str | None
    evidence_set_digest: str
    recorded_at: datetime
    evidence: tuple[LineageLinkEvidence, ...]
    #: Record lineage S2 (S2 contract section 3.3): the member's native
    #: `version` a membership writer observed; `None` for every other revision.
    member_native_version: int | None = None
    #: Record lineage S3.1 (S3.1 contract sections 4.1 and 5.1): the remote
    #: writer's OAuth client (else `None`) and its unverified `user_directed`
    #: claim.
    asserting_client_id: str | None = None
    user_directed_claim: bool = False


@dataclass(frozen=True, slots=True)
class LinkHeadRecord:
    """A link root with its current head revision number and lifecycle state."""

    link: RecordLinkRecord
    revision_no: int
    lifecycle_state: LinkLifecycleState


@dataclass(frozen=True, slots=True)
class ReviewScopeLink:
    """One link a close-gate review scope may hold, with its head revision's facts.

    Record lineage S3.1 (S3.1 contract sections 4.6 and 7.5): the head in any
    state, and the head revision's action, acceptance basis, unverified claim
    and recording time.
    """

    head: LinkHeadRecord
    action: LinkRevisionAction
    acceptance_basis: AcceptanceBasis
    user_directed_claim: bool
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class LineageFactCut:
    """Which lineage fact rows a read selects (S3 contract section 3.4).

    A row is known at the cut iff its `commit_seq <= watermark` (`W(at)`), or
    -- a row written before the S3 revision, with no mark -- its own
    `recorded_at <= at`. With `at` `None` (a Principal with no lineage fact)
    nothing is known.
    """

    watermark: int | None
    at: datetime | None


@dataclass(frozen=True, slots=True)
class LineageIssueAsOf:
    """An Issue's title and state at a cut: its revision selected at that cut."""

    issue_id: str
    version: int
    title: str
    state: str


class LineageReadTimeoutError(PortError):
    """A bounded lineage read statement hit its `statement_timeout` (S3 section 7.2 step 5).

    The read answers `unavailable`; the read's transaction is lost with it.
    """


@dataclass(frozen=True, slots=True)
class LineageNoteVersionRef:
    """One note version of a Meeting, as the reverse read's virtual edges need it."""

    note_version_id: str
    meeting_id: str
    version_number: int


@dataclass(frozen=True, slots=True)
class LineageResolvedRecord:
    """One record as the reverse read re-resolves it in its native table.

    `meeting_id` for a note version; `title`, `state` and `situation_kind` for a
    Situation; `capture_id` and `capture_archived` for a Capture version.
    """

    ref: RecordRef
    meeting_id: str | None = None
    situation_kind: SituationKind | None = None
    title: str | None = None
    state: str | None = None
    capture_id: str | None = None
    capture_archived: bool = False

    @property
    def parent_root_id(self) -> str | None:
        """The native root a version lives under: a note's Meeting, a Capture version's Capture.

        S3 section 7.3: the record whose Record Events a version member's
        native timeline entries are; `None` for a record that is its own root.
        """
        return self.meeting_id if self.meeting_id is not None else self.capture_id


@dataclass(frozen=True, slots=True)
class LineageScheduleFacts:
    """The read-only facts of one Schedule-family lineage node (schedule scenarios
    contract section 15.11.3a, items 1, 2 and 6).

    The node summary (`data_date`, `publication_status`, `intake` for a
    publication; `published_activity_id` for an activity; `baseline_status`,
    `baseline_label`, `baseline_effective_type` for a Baseline as of the native
    cut; `origin_kind` for a Scenario; `version_no`, `version_label` for a
    version; `output_kind`, `iterations` for an output) and the far endpoints of
    its native virtual edges (never serialized on the node). Values are the
    stored tokens; the application renders and labels them.
    """

    ref: RecordRef
    data_date: date | None = None
    publication_status: str | None = None
    intake: bool = False
    published_activity_id: str | None = None
    baseline_status: str | None = None
    baseline_label: str | None = None
    baseline_effective_type: str | None = None
    baseline_publication_id: str | None = None
    supersedes_baseline_id: str | None = None
    origin_kind: str | None = None
    origin_publication_id: str | None = None
    origin_baseline_id: str | None = None
    origin_version_id: str | None = None
    scenario_id: str | None = None
    version_no: int | None = None
    version_label: str | None = None
    parent_version_id: str | None = None
    output_kind: str | None = None
    iterations: int | None = None
    output_version_id: str | None = None


class RecordLineageRepository(ABC):
    """Record links, their revisions, evidence and heads, and the reverse read.

    The write operations are S1 contract section 6.2 steps 3 to 5 for the five
    link writes: share an endpoint (`FOR SHARE`, existence under its parent);
    take the identity advisory lock; lock a head `FOR UPDATE`; insert a root
    with revision 1, its evidence and its head, or append the next revision
    and advance the head. Request reservation and evidence anchors are the
    `IssueRepository`'s, on the same connection. Reads take no locks.
    """

    @abstractmethod
    def capture_version_root(self, principal_id: str, version_id: str) -> str | None:
        """The Capture root of one owned Capture version, without a lock, or `None`."""

    @abstractmethod
    def share_endpoint(
        self, principal_id: str, family: RecordFamily, record_id: str
    ) -> LineageEndpoint | None:
        """`FOR SHARE` on one owned endpoint row of `family`, or `None`.

        A Situation of either kind answers (the application refuses a context
        one as not linkable); a Capture version's root is shared first by the
        caller (`IssueRepository.share_capture_root`). The 6 Schedule
        families are read with a plain `SELECT` and no row lock (schedule
        scenarios contract section 15.11.2, S6-3-D21): each fact they carry is
        fixed once linkable or moves only toward linkable.
        """

    @abstractmethod
    def lock_identity(self, principal_id: str, normalized_identity: str) -> None:
        """`pg_advisory_xact_lock` on the lineage namespace and this identity."""

    @abstractmethod
    def active_head_by_identity(
        self, principal_id: str, normalized_identity: str
    ) -> LinkHeadRecord | None:
        """The live head with this identity, locked `FOR UPDATE`, or `None`.

        S3 section 3.1: *live* is `active` or `contested` (`LIVE_LINK_STATES`),
        the states that hold an identity; the caller refuses a `contested` one
        (`conflict` / `state`) rather than answering it as `created: false`.
        """

    @abstractmethod
    def lock_head(self, principal_id: str, link_id: str) -> LinkHeadRecord | None:
        """One owned link's head, locked `FOR UPDATE`, with its root; or `None`."""

    @abstractmethod
    def insert_link(
        self, principal_id: str, link: RecordLinkRecord, revision: LinkRevisionRecord
    ) -> None:
        """Insert a root, its revision 1, that revision's evidence and the head."""

    @abstractmethod
    def append_revision(self, principal_id: str, revision: LinkRevisionRecord) -> None:
        """Append the next revision and its evidence, and advance the head to it."""

    @abstractmethod
    def read_link(self, principal_id: str, link_id: str) -> RecordLinkRecord | None:
        """One owned link root without a lock, or `None`."""

    @abstractmethod
    def read_revision(
        self, principal_id: str, link_id: str, revision_no: int
    ) -> LinkRevisionRecord | None:
        """One immutable link revision with its evidence, or `None`."""

    @abstractmethod
    def archived_capture_roots(
        self, principal_id: str, capture_ids: Collection[str]
    ) -> frozenset[str]:
        """The named owned Capture roots whose lifecycle projection is archived now."""

    @abstractmethod
    def active_links_incident(
        self, principal_id: str, refs: Collection[RecordRef]
    ) -> tuple[LinkHeadRecord, ...]:
        """Every live link with an endpoint in `refs`, ordered `(created_at, link_id)`.

        S3 section 9 (the one-line widening of the S1 head-based reader): live is
        `active` or `contested`, so a contested link is followed and shown.
        """

    @abstractmethod
    def issue_memberships(
        self,
        principal_id: str,
        issue_id: str,
        *,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> tuple[LinkHeadRecord, ...]:
        """The Issue's active membership links, `(created_at, link_id)`, at most `limit`.

        `after` is the `(created_at, link_id)` key of the last link already read
        (S3 FR3-F08: the visibility-filtered read pages keyset-wise).
        """

    def mandatory_memberships(
        self, principal_id: str, issue_id: str, *, share: bool
    ) -> tuple[LinkHeadRecord, ...]:
        """The Issue's active `work` and `constraint` memberships, by `link_id`.

        Record lineage S2 (S2 contract sections 3.3 and 6.2 step 5): `share`
        takes each head `FOR SHARE` in that order (`issues.close`); a read
        (`issues.closure_readiness`) takes none. Non-abstract with a
        `NotImplementedError` default, so a read-only S1 source (the
        `records.lineage` traversal fakes) need not implement the S2 gate reads.
        """
        raise NotImplementedError

    def native_members(
        self, principal_id: str, refs: Collection[RecordRef]
    ) -> Mapping[RecordRef, LineageEndpoint]:
        """Each named member's native facts, without a lock (S2 `issues.closure_readiness`).

        Non-abstract with a `NotImplementedError` default, on the same terms.
        """
        raise NotImplementedError

    def active_membership(
        self, principal_id: str, issue_id: str, member: RecordRef
    ) -> LinkHeadRecord | None:
        """The Issue's active `issue_member` head naming `member`, any role, or `None`.

        Record lineage S2 (S2 contract sections 3.1 and 3.4): a handoff's
        Commitment, a `delegated_from` or `escalated_from` Task and a
        `created_to_resolve` Constraint must each be an active member of the
        Issue. Without a lock; non-abstract with a `NotImplementedError`
        default, on the same terms.
        """
        raise NotImplementedError

    def lock_blocks(self, principal_id: str) -> None:
        """`pg_advisory_xact_lock` on the lineage namespace and `principal_id || ':blocks'`.

        Record lineage S2 (S2 contract sections 3.1 and 6.2 step 4): every
        `blocks` assert takes it after its identity key and before its cycle
        search, so two asserts never search concurrently. Non-abstract with a
        `NotImplementedError` default, on the same terms as `active_membership`.
        """
        raise NotImplementedError

    def blocks_successors(
        self, principal_id: str, refs: Collection[RecordRef]
    ) -> tuple[RecordRef, ...]:
        """The `to` records of every live `blocks` head whose `from` is in `refs`.

        S3 section 6.2 step 6: `active` and `contested` heads alike, so no cycle
        can form through a contested link that a reinstate would revive.

        Any context, distinct, ordered by `(family, record_id)`; no lock (the
        caller holds the `:blocks` key). The `blocks` cycle search's one step
        (S2 contract section 3.1). Non-abstract, on the same terms.
        """
        raise NotImplementedError

    @abstractmethod
    def resolve_records(
        self, principal_id: str, refs: Collection[RecordRef]
    ) -> Mapping[RecordRef, LineageResolvedRecord]:
        """Each named record that resolves in its native table for this Principal."""

    @abstractmethod
    def note_versions_of(
        self, principal_id: str, meeting_ids: Collection[str]
    ) -> Mapping[str, tuple[LineageNoteVersionRef, ...]]:
        """Each named Meeting's note versions, `version_number` ascending."""

    def schedule_node_facts(
        self,
        principal_id: str,
        refs: Collection[RecordRef],
        native_cut_at: datetime | None,
    ) -> Mapping[RecordRef, LineageScheduleFacts]:
        """Each named owned Schedule-family record's node facts (section 15.11.3a).

        Plain `SELECT`s, Principal-partitioned, no lock. A Baseline's status,
        label, effective type and superseded Baseline are folded from its
        Project's events recorded at or before `native_cut_at` (all of them
        when `None`), with a publication eligible iff `complete`/`partial`, not
        intake and completed at or before the cut. A source with no Schedule
        family answers nothing (the default).
        """
        del principal_id, refs, native_cut_at
        return {}

    # --- the knowledge clock (S3 contract sections 3.4, 4.2 and 6.2) -------------

    def take_commit_mark(self, principal_id: str) -> int:
        """This transaction's commit mark for `principal_id`, allocating it on first use.

        `knowledge.lineage_commit_mark`: the allocator row is locked from here
        to commit, so every lineage writer calls this immediately after a
        non-replay reservation and before any other lock (S3 section 6.2 step
        1b). A second call in one transaction returns the same mark.
        Non-abstract: a fake that writes no fact never needs it.
        """
        raise NotImplementedError

    def commit_horizon(self, principal_id: str) -> datetime | None:
        """`H`: the allocator row's committed `last_marked_at`, read without a lock.

        `None` when the Principal has no allocator row, and so no lineage fact.
        Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def commit_watermark(self, principal_id: str, at: datetime) -> int | None:
        """`W(at)`: the largest mark of the Principal with `marked_at <= at`, or `None`.

        Read without a lock; for an `at` at or before the horizon every such
        mark is committed. Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def links_in_issue_context(
        self, principal_id: str, issue_id: str, inside: Collection[RecordRef]
    ) -> tuple[LinkHeadRecord, ...]:
        """S3 section 3.2's candidates: every live semantic link that may be in the context.

        Its context is the Issue, or an endpoint is in `inside` (the Issue's
        inside set, which holds the Issue itself); current heads, no lock,
        ordered by `link_id` in code-point order. The caller decides membership
        with `domain.lineage.closure.in_issue_context`. Non-abstract, on the
        same terms.
        """
        raise NotImplementedError

    def link_states_known_at(
        self,
        principal_id: str,
        link_ids: Collection[str],
        *,
        watermark: int | None,
        at: datetime | None,
    ) -> Mapping[str, tuple[int, LinkLifecycleState]]:
        """Each named link's revision known at the cut: `link_id -> (revision_no, state)`.

        The as-of selection of S3 section 7.2 step 2, from revisions and never
        from `record_link_heads`: the latest revision with `commit_seq <=
        watermark`, or -- a row written before the S3 revision, with no mark --
        with `recorded_at <= at` (section 3.4). A link with no revision known at
        the cut is absent. No lock. Non-abstract, on the same terms.
        """
        raise NotImplementedError

    # --- the as-of read core (S3 contract sections 3.4, 6.4 and 7.2; worker L3) ----

    def bound_read_statements(self, timeout_ms: int) -> None:
        """`SET LOCAL statement_timeout` for the rest of this read's transaction.

        S3 section 7.2 step 5: a statement that runs longer raises
        `LineageReadTimeoutError` (`unavailable`). Non-abstract, on the same
        terms.
        """
        raise NotImplementedError

    def bounded_by_deadline(self, deadline: float) -> AbstractContextManager[None]:
        """A scope whose every statement runs under the remaining budget (S3.1 section 7.9).

        The `reports.commit` recompute of a lineage reference reads on the
        request's own work connection: inside the scope each statement runs
        under `statement_timeout = min(2000, remaining)` ms of the monotonic
        `deadline`, a statement at a spent budget raises
        `LineageReadTimeoutError` before it is sent, and a cancelled statement
        raises it too. The scope is a savepoint that is always rolled back, so a
        cancelled statement never aborts the commit's transaction and no timeout
        outlives the scope. Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def live_links_incident(
        self, principal_id: str, refs: Collection[RecordRef], cut: LineageFactCut
    ) -> tuple[LinkHeadRecord, ...]:
        """Every link incident to `refs` whose revision selected at `cut` is live.

        S3 section 7.2 step 2: from revisions, never from `record_link_heads`
        -- the latest revision of each link known at the cut; the returned
        "head" is that revision's number and state, `active` or `contested`.
        Ordered `(created_at, link_id)` in code-point order. No lock.
        Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def issues_known_at(
        self, principal_id: str, issue_ids: Collection[str], cut: LineageFactCut
    ) -> Mapping[str, LineageIssueAsOf]:
        """Each named Issue's revision selected at `cut` (its title and state then).

        An Issue with no revision known at the cut is absent. No lock.
        Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def note_versions_until(
        self, principal_id: str, meeting_ids: Collection[str], recorded_at_most: datetime
    ) -> Mapping[str, tuple[LineageNoteVersionRef, ...]]:
        """`note_versions_of`, cut at the native cut (S3 section 3.4, R3-F01).

        Only versions with `recorded_at <= recorded_at_most`, by version
        number. Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def note_version_recorded_at(
        self, principal_id: str, note_version_ids: Collection[str]
    ) -> Mapping[str, datetime]:
        """Each owned note version's own `recorded_at` (its native cut key).

        Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def links_in_issue_context_at(
        self,
        principal_id: str,
        issue_id: str,
        inside: Collection[RecordRef],
        cut: LineageFactCut,
    ) -> tuple[LinkHeadRecord, ...]:
        """`links_in_issue_context` at a read cut, in every state (S3 section 3.2).

        The candidates -- context the Issue, or an endpoint in `inside` -- of
        either kind, each with its revision selected at `cut` (from revisions,
        never from heads; `active`, `contested` or `ended`). A link with no
        revision known at the cut is absent. Ordered by `link_id` in code-point
        order. The caller decides membership with `in_issue_context`. No lock.
        Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def link_revisions_known_at(
        self,
        principal_id: str,
        link_id: str,
        cut: LineageFactCut,
        *,
        after: int | None,
        limit: int,
    ) -> tuple[LinkRevisionRecord, ...]:
        """One link's revisions known at `cut`, by `revision_no`, after `after`.

        `records.associations.history` (S3 section 7.3); at most `limit`.
        Non-abstract, on the same terms.
        """
        raise NotImplementedError

    def restricted_capture_roots(
        self, principal_id: str, capture_ids: Collection[str]
    ) -> frozenset[str]:
        """The named Capture roots that currently hold any `restricted_local` version.

        S1 F24's forward rule (S3 section 6.4): a legacy anchor on one reads
        `restricted`. Non-abstract, on the same terms.
        """
        raise NotImplementedError

    # --- record lineage S3.1 (S3.1 contract sections 4.4 and 4.6) -------------

    def link_confirmed(self, principal_id: str, link_id: str) -> bool:
        """Whether any revision of the link is `user_confirmed` (the history rule, 4.4).

        Read by a writer holding the link's head `FOR UPDATE`. Non-abstract, on
        the same terms.
        """
        raise NotImplementedError

    def review_scope_links(
        self, principal_id: str, issue_id: str, inside: Collection[RecordRef]
    ) -> tuple[ReviewScopeLink, ...]:
        """S3.1 section 4.6's candidates: every link that may be in the review scope.

        Either kind, any head state: a link whose context is the Issue, or with
        an endpoint in `inside` (the Issue's current inside set, which holds the
        Issue itself), each with its head revision's facts. No lock; ordered by
        `link_id` in code-point order. The caller decides membership with
        `domain.lineage.closure.in_review_scope`. Non-abstract, on the same
        terms.
        """
        raise NotImplementedError


# --- Record lineage S2: the responsibility handoff ledger ---------------------
#
# S2 contract sections 3.4, 4.2 and 6.2. On the general unit of work beside
# `issues` and `record_lineage`: a handoff reserves its request through
# `issues`, shares its Issue, Commitment and evidence source, takes the chain's
# advisory key here, reads the chain's last event and appends the next one, all
# in the one transaction `invoke` already owns.


class HandoffSequenceConflictError(PortError):
    """Another handoff of the same chain took this sequence number. Retryable."""


@dataclass(frozen=True, slots=True)
class HandoffRecord:
    """One immutable `issue_responsibility_events` row with its evidence anchor.

    A holder is the Principal (`*_holder_kind = 'principal'`, entity `None`)
    or one Entity. `evidence` carries the one anchor, with role `handoff`.
    """

    handoff_id: str
    issue_id: str
    commitment_id: str
    sequence_no: int
    predecessor_sequence_no: int | None
    from_holder_kind: str
    from_entity_id: str | None
    to_holder_kind: str
    to_entity_id: str | None
    effective_at: datetime
    recorded_at: datetime
    evidence: LineageLinkEvidence
    reason: str
    acceptance_basis: str
    authority_class: str
    decision_channel: str
    source_capability: str
    #: S3 section 4.1: the event's commit mark; null on a pre-S3 row.
    commit_seq: int | None = None
    #: S3.1 sections 4.1 and 5.1: the remote writer's OAuth client and claim.
    asserting_client_id: str | None = None
    user_directed_claim: bool = False


@dataclass(frozen=True, slots=True)
class HandoffCorrectionRecord:
    """One immutable `issue_responsibility_corrections` row with its evidence anchor (S3 3.3).

    `corrected_effective_at` is set exactly for a `retime`; `evidence` carries
    the one anchor (role `handoff` for a retime, `contradicts` for a void).
    `commit_seq` is the correction's commit mark (`None` only before insert).
    """

    correction_id: str
    handoff_id: str
    correction_no: int
    predecessor_correction_no: int | None
    action: str
    corrected_effective_at: datetime | None
    evidence: LineageLinkEvidence
    reason: str
    acceptance_basis: str
    authority_class: str
    decision_channel: str
    source_capability: str
    recorded_at: datetime
    commit_seq: int | None = None
    #: S3.1 sections 4.1 and 5.1: the remote writer's OAuth client and claim.
    asserting_client_id: str | None = None
    user_directed_claim: bool = False


@dataclass(frozen=True, slots=True)
class HandoffPage:
    """One `issues.handoffs.list` page, `(recorded_at, handoff_id)` ascending."""

    handoffs: tuple[HandoffRecord, ...]
    has_more: bool


class IssueHandoffRepository(ABC):
    """The handoff ledger's rows, on the general unit of work's connection.

    Written here and nowhere else: `issue_responsibility_events`. The caller
    sequences the section 6.2 locks: the chain's advisory key (`lock_chain`)
    is taken after every `FOR SHARE` and before the chain's last event is read.
    Reads take no locks.
    """

    @abstractmethod
    def lock_chain(self, principal_id: str, issue_id: str, commitment_id: str) -> None:
        """`pg_advisory_xact_lock` on `principal_id:handoff:issue_id:commitment_id`."""

    @abstractmethod
    def latest_event(
        self, principal_id: str, issue_id: str, commitment_id: str
    ) -> HandoffRecord | None:
        """The chain's last event (highest `sequence_no`), or `None` for an empty chain."""

    @abstractmethod
    def insert_event(self, principal_id: str, event: HandoffRecord) -> None:
        """Append one event; a taken sequence number is `HandoffSequenceConflictError`."""

    @abstractmethod
    def read_event(self, principal_id: str, handoff_id: str) -> HandoffRecord | None:
        """One owned event with its anchor, or `None`."""

    @abstractmethod
    def list_events(
        self,
        principal_id: str,
        issue_id: str,
        *,
        commitment_id: str | None,
        page_size: int,
        after: str | None,
    ) -> HandoffPage:
        """One keyset page of the Issue's events (optionally one Commitment's).

        Raises `IssueCursorError` when `after` names no event inside the same
        filter set.
        """

    # --- S3 (S3 contract sections 3.3 and 7.1): corrections and as-of reads -------
    #
    # Non-abstract: a fake that never corrects a handoff never needs them.

    def known_events(
        self,
        principal_id: str,
        issue_id: str,
        *,
        commitment_id: str | None,
        page_size: int,
        after: str | None,
        watermark: int | None,
        at: datetime | None,
    ) -> HandoffPage:
        """`list_events` restricted to the events known at the cut (S3 section 3.4).

        Known: `commit_seq <= watermark`, or -- a pre-S3 row -- `recorded_at <=
        at`; nothing is known at a `None` cut. Raises `IssueCursorError` when
        `after` names no known event inside the same filter set.
        """
        raise NotImplementedError

    def chain_events(
        self, principal_id: str, issue_id: str, commitment_id: str
    ) -> tuple[HandoffRecord, ...]:
        """Every event of one chain, `sequence_no` ascending (current state, no lock)."""
        raise NotImplementedError

    def corrections_of(
        self,
        principal_id: str,
        handoff_ids: Collection[str],
        *,
        watermark: int | None = None,
        at: datetime | None = None,
        current: bool = False,
    ) -> Mapping[str, tuple[HandoffCorrectionRecord, ...]]:
        """Each named event's corrections, `correction_no` ascending.

        `current` reads every committed correction (the writers' view); else
        only those known at the cut, by the `known_events` rule.
        """
        raise NotImplementedError

    def read_correction(
        self, principal_id: str, correction_id: str
    ) -> HandoffCorrectionRecord | None:
        """One owned correction with its anchor, or `None`."""
        raise NotImplementedError

    def insert_correction(self, principal_id: str, correction: HandoffCorrectionRecord) -> None:
        """Append one correction; the commit mark is stamped by the database trigger."""
        raise NotImplementedError


# --- Record lineage S3: the Issue timeline and the backfill ledger ------------
#
# S3 contract section 9. Declared with the unit of work so every subclass
# implements or stubs them from the start; the operations are the timeline
# (section 7.3) and backfill (section 8.3) work packages'.


@dataclass(frozen=True, slots=True)
class TimelineLinkRevision:
    """One link revision as a timeline entry needs it: its recorded values, no evidence.

    S3.1 (section 7.6): with its acceptance basis, the writing client's OAuth id
    and its unverified `user_directed` claim.
    """

    link_id: str
    revision_no: int
    revision_id: str
    action: LinkRevisionAction
    lifecycle_state: LinkLifecycleState
    recorded_at: datetime
    acceptance_basis: AcceptanceBasis = AcceptanceBasis.USER_CONFIRMED
    asserting_client_id: str | None = None
    user_directed_claim: bool = False


@dataclass(frozen=True, slots=True)
class TimelineNativeEvent:
    """One Record Event of an Issue's member, read under the feed's own predicate.

    `sequence_number` orders the watermark and never leaves the application.
    No field value of the record is carried: only the event's own columns.
    """

    event_id: str
    sequence_number: int
    record_family: RecordEventFamily
    record_id: str
    event_kind: RecordEventKind
    record_version: int
    changed_fields: tuple[str, ...]
    source_capability: str
    occurred_at: datetime
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class ConstraintRevisionSnapshot:
    """One immutable Constraint revision's state and its stored ball-in-court parties."""

    constraint_id: str
    version: int
    lifecycle_state: str
    bic: tuple[ConstraintPartyRow, ...]


class IssueTimelineRepository(ABC):  # noqa: B024 - non-abstract reads, as RecordLineageRepository
    """The record lineage S3 Issue timeline reads (S3 contract section 7.3).

    Lock-free. The lineage-plane reads select facts known at a `LineageFactCut`
    (section 3.4); the native-plane read applies the Record Event reader's own
    visibility predicate, imported from the feed module. Non-abstract with
    `NotImplementedError`, on the `RecordLineageRepository` terms, so a test
    double implements only what it drives.
    """

    def issue_revisions(
        self, principal_id: str, issue_id: str, cut: LineageFactCut
    ) -> tuple[IssueRevisionRecord, ...]:
        """Every revision of the Issue known at `cut`, by version, without evidence."""
        raise NotImplementedError

    def project_link_events(
        self, principal_id: str, issue_id: str, cut: LineageFactCut
    ) -> tuple[ProjectLinkEventRecord, ...]:
        """Every Project link event of the Issue known at `cut`, by `(recorded_at, id)`."""
        raise NotImplementedError

    def link_revisions(
        self, principal_id: str, link_ids: Collection[str], cut: LineageFactCut
    ) -> Mapping[str, tuple[TimelineLinkRevision, ...]]:
        """Each named link's revisions known at `cut`, by `revision_no`."""
        raise NotImplementedError

    def native_events(
        self,
        principal_id: str,
        records: Collection[tuple[RecordEventFamily, str]],
        *,
        families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
        occurred_at_most: datetime | None,
        sequence_at_most: int | None,
    ) -> tuple[TimelineNativeEvent, ...]:
        """The Record Events of `records` this reader may see, by sequence number.

        One statement, the feed module's own `issue_member_events`, under the
        feed's one visibility predicate (the family set and, remotely, every
        withholding clause), bounded by
        `occurred_at <= occurred_at_most` and `sequence_number <=
        sequence_at_most` when given. A withheld event is simply absent.
        """
        raise NotImplementedError

    def constraint_snapshots(
        self, principal_id: str, versions: Collection[tuple[str, int]]
    ) -> Mapping[tuple[str, int], ConstraintRevisionSnapshot]:
        """Each named `(constraint_id, version)`'s stored revision snapshot, if one exists."""
        raise NotImplementedError

    def entity_labels(self, principal_id: str, entity_ids: Collection[str]) -> Mapping[str, str]:
        """Display names of owned Entities (a party label's fallback, as `constraints.read`)."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class BackfillRunRecord:
    """One `lineage_backfill_runs` row (S3 contract section 4.2). `census` is its stored object."""

    run_id: str
    state: str
    validator_version: int
    commit_seq_cutoff: int
    source_cutoff_at: datetime
    population_count: int
    classified_count: int
    plan_digest: str | None
    census: Mapping[str, object]
    created_at: datetime
    classified_at: datetime | None


@dataclass(frozen=True, slots=True)
class BackfillItemRecord:
    """One `lineage_backfill_items` row, as the plan's batch and the report show it.

    `candidate` is the stored canonical JSON (the view derives its relation
    from it); every settled column is `None` while the item is unclassified.
    """

    item_no: int
    source_kind: str
    source_family: str
    source_id: str
    source_ref: str
    source_version: int | None
    source_digest: str
    classification: str | None
    reason: str | None
    candidate_identity: str | None
    candidate: str | None
    existing_link_id: str | None
    existing_link_state: str | None
    quarantined: bool
    classified_at: datetime | None


@dataclass(frozen=True, slots=True)
class BackfillPendingSource:
    """One unclassified item with its source rebuilt now (S3 contract section 8.3).

    `current_digest` is `knowledge.lineage_backfill_source_digest` recomputed
    for the item; `current_document` the matching source document.
    """

    item: BackfillItemRecord
    current_digest: str
    current_document: str


@dataclass(frozen=True, slots=True)
class BackfillSettlement:
    """What one classified item is settled with, once."""

    item_no: int
    classification: str
    reason: str
    candidate_identity: str | None
    candidate: str | None
    existing_link_id: str | None
    existing_link_state: str
    quarantined: bool


@dataclass(frozen=True, slots=True)
class BackfillLinkEndpoints:
    """A candidate's `(from, relation_type, to)` endpoints, compared in any context."""

    from_family: str
    from_id: str
    relation_type: str
    to_family: str
    to_id: str


@dataclass(frozen=True, slots=True)
class BackfillExistingLink:
    """The lowest `link_id` between one candidate's endpoints known at a cutoff, and its state."""

    link_id: str
    lifecycle_state: str


@dataclass(frozen=True, slots=True)
class BackfillCountRow:
    """One group of a run's classified items: how many share these settled values."""

    classification: str
    reason: str
    existing_link_state: str
    quarantined: bool
    count: int


class LineageBackfillRepository(ABC):  # noqa: B024 - non-abstract, as IssueTimelineRepository
    """The record lineage S3 backfill dry-run ledger (S3 contract sections 4.2 and 8.3).

    Every method runs on the general unit of work's connection, scoped to the
    Principal it is given. It writes ledger rows only -- never a link, a fact
    or a commit mark. Non-abstract with `NotImplementedError`, on the
    `IssueTimelineRepository` terms, so a test double implements only what it
    drives.
    """

    def enumerate_run(
        self,
        principal_id: str,
        run_id: str,
        *,
        created_at: datetime,
        authority_class: str,
        decision_channel: str,
    ) -> BackfillRunRecord:
        """Create the run and freeze its whole population in one `INSERT ... SELECT`.

        One statement, one snapshot: every in-scope source with its version and
        `knowledge.lineage_backfill_source_digest`, the census and the
        Principal's committed `last_seq` as `commit_seq_cutoff`.
        """
        raise NotImplementedError

    def read_run(
        self, principal_id: str, run_id: str, *, for_update: bool = False
    ) -> BackfillRunRecord | None:
        """One run of this Principal (`FOR UPDATE` when asked), or `None`."""
        raise NotImplementedError

    def pending_sources(
        self, principal_id: str, run_id: str, *, after: int, limit: int
    ) -> tuple[BackfillPendingSource, ...]:
        """The next `limit` unclassified items after `after`, by `item_no`, sources rebuilt."""
        raise NotImplementedError

    def capture_version_pins(
        self, principal_id: str, version_ids: Collection[str]
    ) -> Mapping[str, CaptureVersionPin]:
        """Each owned Capture version's immutable root, number and content digest."""
        raise NotImplementedError

    def owned_references(
        self, principal_id: str, references: Collection[tuple[RecordFamily, str]]
    ) -> frozenset[tuple[RecordFamily, str]]:
        """Which of `references` name a record this Principal owns."""
        raise NotImplementedError

    def existing_links(
        self, principal_id: str, endpoints: Collection[BackfillLinkEndpoints], *, cutoff: int
    ) -> Mapping[BackfillLinkEndpoints, BackfillExistingLink]:
        """Per endpoints, the lowest `link_id` (`COLLATE "C"`) known at `cutoff`, in any state.

        Any context: the link's `context_issue_id` is not compared. Known at the
        cutoff: a revision with `commit_seq <= cutoff`, or a pre-S3 revision.
        """
        raise NotImplementedError

    def settle_items(
        self,
        principal_id: str,
        run_id: str,
        settlements: Sequence[BackfillSettlement],
        *,
        classified_at: datetime,
    ) -> None:
        """Settle each item once (`a_backfill_item_is_settled_once`)."""
        raise NotImplementedError

    def advance_run(
        self,
        principal_id: str,
        run_id: str,
        *,
        classified_count: int,
        plan_digest: str | None,
        classified_at: datetime | None,
    ) -> None:
        """Move the run's checkpoint forward; with a plan digest, to `classified`."""
        raise NotImplementedError

    def items(
        self,
        principal_id: str,
        run_id: str,
        *,
        after: int,
        through: int | None = None,
        limit: int | None = None,
        classification: str | None = None,
    ) -> tuple[BackfillItemRecord, ...]:
        """Items with `after < item_no <= through`, by `item_no`, optionally of one class."""
        raise NotImplementedError

    def count_rows(self, principal_id: str, run_id: str) -> tuple[BackfillCountRow, ...]:
        """The run's classified items grouped by their settled values."""
        raise NotImplementedError

    def late_source_count(self, principal_id: str, run_id: str) -> int:
        """In-scope sources present now that the run's frozen population does not hold."""
        raise NotImplementedError


# --- Record lineage S4 Program reporting (S4 contract sections 6.3 and 9) -------


@dataclass(frozen=True, slots=True)
class ProgramSnapshot:
    """What the first query of one Program read transaction saw (S4 section 3.4).

    `source_cutoff_at` is that query's `statement_timestamp()` -- the instant
    the `REPEATABLE READ` snapshot was taken -- and `lineage_known_at` the
    Principal's committed lineage horizon `H`
    (`lineage_commit_sequences.last_marked_at`), `None` when the Principal has
    no lineage fact.
    """

    source_cutoff_at: datetime
    lineage_known_at: datetime | None


class ProgramReadUnavailableError(PortError):
    """A Program read could not complete in its budget (S4 sections 6.3 and 7.5).

    `reason` is `statement_timeout` (a statement cancelled by its
    `statement_timeout`), `pool_unavailable` (no Program-pool connection
    within the Program engine's checkout timeout) or `budget_exceeded` (a
    commit-time recompute's total budget was spent before a statement, section
    7.4). A Program read answers `unavailable`; a commit-time recompute records
    it as `recompute_failed`.
    The read's transaction is lost with it.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"a Program read was unavailable: {reason}")
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ProgramMemberEdges:
    """The member edges of one request, cut at the edge budget (S4 section 3.1 step 2).

    `edges` holds at most the requested limit, in `(resolved Program in
    request order, relationship_id COLLATE "C")` order; `overflow_program` is
    the resolved Program of the first edge beyond the limit, `None` when the
    budget was not reached. `entities` are the caller's Entities on the redirect
    chains of the edges' members (each at most `max_hops` hops from its member).
    """

    edges: tuple[MemberEdge, ...]
    overflow_program: str | None
    entities: tuple[EntityNode, ...]


class ProgramMembershipRepository(ABC):
    """The exact Program member reads (S4 section 3.1), on the snapshot connection.

    Each method is one Principal-scoped statement, whatever the number of
    Programs, edges or Projects (S4 section 6.3's constant statement plan).
    Nothing here writes; a statement cancelled by its timeout raises
    `ProgramReadUnavailableError`.
    """

    @abstractmethod
    def entity_chains(
        self, principal_id: str, entity_ids: Sequence[str], *, max_hops: int
    ) -> tuple[EntityNode, ...]:
        """The caller's Entities named, and those on their redirect chains (<= `max_hops`)."""

    @abstractmethod
    def member_edges(
        self,
        principal_id: str,
        program_entity_ids: Sequence[str],
        *,
        limit: int,
        max_hops: int,
    ) -> ProgramMemberEdges:
        """The `member_of` edges (not superseded) into the given resolved Programs.

        Ordered by the Programs' order in `program_entity_ids`, then by
        `relationship_id COLLATE "C"`; at most `limit`, and the member Entities'
        redirect chains, in one statement.
        """

    @abstractmethod
    def bridges(
        self, principal_id: str, project_entity_ids: Sequence[str], *, max_hops: int
    ) -> tuple[BridgeLink, ...]:
        """Every `bound` bridge row whose Entity redirect-resolves to one of the given ones.

        An Entity resolves to `E` when it is `E` or reaches `E` by at most
        `max_hops` redirects. Unresolved bridge rows name no Entity and are
        never returned.
        """

    @abstractmethod
    def project_states(self, principal_id: str, project_ids: Sequence[str]) -> Mapping[str, str]:
        """`project_id -> projects.state` for the caller's Projects among `project_ids`."""


@dataclass(frozen=True, slots=True)
class ProgramSyncFacts:
    """One Project's stored Constraint sync data, read in the snapshot (S4 section 3.3).

    `targets` are its `constraint_sync_targets` rows (by `sync_target_id`),
    each with the `sync_state` of the run its `last_run_id` names;
    `open_conflicts` the Project's open sync conflicts (the count
    `portfolio_sync_summary` reads); `last_verified_at` the latest of its
    targets' (`None` without a verified target).
    """

    targets: tuple[SyncTarget, ...]
    open_conflicts: int
    last_verified_at: datetime | None


class ProgramMetricsRepository(ABC):
    """The Program Commitment, Issue and sync aggregates (S4 sections 3.2, 3.3), on the snapshot.

    Each method is one Principal-scoped statement for the whole set of
    Projects, whatever its size (S4 section 6.3's constant statement plan).
    Nothing here writes; a statement cancelled by its timeout raises
    `ProgramReadUnavailableError`. A Project id that is not this Principal's
    contributes nothing.
    """

    @abstractmethod
    def commitment_counts(
        self, principal_id: str, project_ids: Sequence[str], *, cutoff: datetime
    ) -> Mapping[str, Mapping[MetricId, int]]:
        """The 7 Commitment metrics per Project (`commitments.project_id`), at `cutoff`.

        A Project with no Commitment has no key (its counts are zero).
        """

    @abstractmethod
    def outstanding_issue_links(
        self, principal_id: str, project_ids: Sequence[str]
    ) -> tuple[tuple[str, str], ...]:
        """`(project_id, issue_id)` of every outstanding Issue whose latest link event is active.

        Outstanding: `state` in `open`, `active`, `suspended`; sorted.
        """

    @abstractmethod
    def legacy_issue_links(
        self, principal_id: str, project_ids: Sequence[str]
    ) -> Mapping[str, tuple[int, int, int]]:
        """Per Project, `(outstanding, closed, unreviewed)` Issue link counts.

        `outstanding` and `closed`: Issue `project_situations` rows with no
        event, by the Issue's state. `unreviewed` (record lineage S3.1, section
        7.8): links whose latest event is `client_identified`, in any state, of
        an Issue that is not closed. A Project with no Issue link has no key.
        """

    @abstractmethod
    def sync_facts(
        self, principal_id: str, project_ids: Sequence[str]
    ) -> Mapping[str, ProgramSyncFacts]:
        """Every requested Project's stored sync data (a key for each, targets or not)."""


class ProgramReadUnitOfWork(ABC):
    """One `REPEATABLE READ, READ ONLY` transaction on the Program read pool (S4 6.3).

    Never writes and never commits: `__exit__` rolls back. It is drawn from its
    own engine, never the work or audit pool, so a request holding a work
    connection can always take it (no cycle in the wait-for graph). Audit and
    authorization stay in the request's own unit of work.
    """

    @abstractmethod
    def __enter__(self) -> ProgramReadUnitOfWork:
        """Check out a Program-pool connection and begin the read-only snapshot."""

    @abstractmethod
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll the read-only transaction back and return the connection."""

    @abstractmethod
    def snapshot(self, principal_id: str) -> ProgramSnapshot:
        """Run the first query -- the one that takes the snapshot -- once.

        Reads `statement_timestamp()` and the Principal's lineage horizon; a
        second call answers the first call's values without a statement.
        """

    @abstractmethod
    def set_statement_timeout(self, milliseconds: int) -> None:
        """`SET LOCAL statement_timeout` for the remaining statements (S4 section 7.4)."""

    @abstractmethod
    def limit_to_deadline(self, deadline: float) -> None:
        """Hold every later statement to a total budget ending at `deadline` (S4 section 7.4).

        `deadline` is a `time.monotonic()` instant. Before each statement on this
        snapshot the remaining budget is computed: a non-positive remainder is
        `ProgramReadUnavailableError("budget_exceeded")` and the statement is not
        sent; otherwise it runs under `SET LOCAL statement_timeout =
        min(2000, remaining)` milliseconds, so no statement outlives the budget.
        """

    @abstractmethod
    def guarded[ResultT](self, read: Callable[[], ResultT]) -> ResultT:
        """Run `read` on this snapshot; a statement timeout is `ProgramReadUnavailableError`.

        For reads whose statements are not the S4 repositories' own -- the
        unchanged Constraint portfolio path (S4 section 3.2) -- so a statement
        cancelled by its timeout answers `unavailable` like every Program read.
        """

    @property
    @abstractmethod
    def constraints(self) -> ConstraintManagementRepository:
        """The existing Constraint repository, on this same snapshot connection."""

    @property
    @abstractmethod
    def program_membership(self) -> ProgramMembershipRepository:
        """The Program member reads (S4 section 3.1), on this same snapshot connection."""

    @property
    @abstractmethod
    def program_metrics(self) -> ProgramMetricsRepository:
        """The Program metric reads (S4 sections 3.2, 3.3), on this same snapshot connection."""


# --- file workspace (`files.*`, ADR-019, files-workspace contract) ------------------


class FileWorkspaceRootError(PortError):
    """The configured file workspace root is unusable, or overlaps a root it must avoid.

    A configuration defect raised at construction (contract section 9:
    composition refuses to start), never a request-time answer. Names no path.
    """


class FileWorkspaceUnavailableError(PortError):
    """The workspace filesystem failed for a reason no section 7 token names.

    An I/O error, a permission the service UID lacks, an unusable control
    directory. Mapped to `unavailable`; carries no path, name or content.
    """


class FileWorkspaceBusyError(FileWorkspaceUnavailableError):
    """Another request is writing this publication upload; the same call works later."""


@dataclass(frozen=True, slots=True)
class FileWorkspaceEntry:
    """One `lstat` observation of a workspace entry (contract section 4).

    `path` is workspace-relative (never a host path); `size` is the byte count
    of a file and `None` otherwise; `mtime_ns` is `st_mtime_ns` and `ctime_ns`
    `st_ctime_ns`, both formatted as RFC 3339 UTC by the caller; `version` is
    the `fv1_` token of the same observation. `sha256` is present only when it
    was asked for.
    """

    path: str
    name: str
    kind: FileEntryKind
    size: int | None
    mtime_ns: int
    ctime_ns: int
    version: str
    sha256: str | None = None


@dataclass(frozen=True, slots=True)
class FileWorkspacePage:
    """A `files.list` or `files.search` page: `next_after` for list, `truncated` for search."""

    entries: tuple[FileWorkspaceEntry, ...]
    next_after: str | None = None
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class FileWorkspacePreview:
    """A `files.preview` window: `text` is `None` exactly when `binary` is true."""

    text: str | None
    binary: bool
    next_offset: int | None
    version: str


@dataclass(frozen=True, slots=True)
class FileWorkspacePublication:
    """The entry a write produced, and the preimage it preserved when it replaced one."""

    entry: FileWorkspaceEntry
    preimage_version_id: str | None = None
    #: The preimage as it is kept, where the caller did not observe it itself.
    preimage_version: str | None = None
    preimage_size: int | None = None


@dataclass(frozen=True, slots=True)
class FileWorkspaceTrashing:
    """What `trash` moved: the entry as it was observed, and its fingerprint in the trash.

    `trashed_version` is the token of the object *at its trash location*, read
    after the rename (a rename moves `ctime`); `restore` compares against it.
    """

    entry: FileWorkspaceEntry
    trashed_version: str


class FileWorkspaceReader(ABC):
    """A file opened for download, bound to the version observed at open.

    The descriptor holds the inode, and each `read_range` and `sha256` first
    re-reads its fingerprint: an in-place edit, or the inode's unlinking by a
    rename-replace of the path (which moves its `ctime`), is refused
    `external_change_detected` rather than served.
    """

    size: int
    version: str

    @abstractmethod
    def read_range(self, start: int, length: int) -> Iterator[bytes]:
        """Stream `length` bytes from `start` (bounded chunks), after re-checking the version."""

    @abstractmethod
    def sha256(self) -> str:
        """SHA-256 hex of the whole held file, after re-checking the version."""

    @abstractmethod
    def close(self) -> None:
        """Release the descriptor; idempotent."""


@dataclass(frozen=True, slots=True)
class FetchedFileBody:
    """The body of one fetched native file handle (files-workspace contract section 17).

    `declared_length` is the response's `Content-Length` when it sent one (already
    checked against the fetch's byte cap); `chunks` streams the body in bounded
    pieces and raises a section 7 `FilesRefusal` (`too_large`,
    `file_handle_refused`) the moment the cap or the deadline is passed.
    """

    declared_length: int | None
    chunks: Iterator[bytes] = field(repr=False)


class FileHandleFetcher(ABC):
    """Fetch the bytes behind a client-supplied native file handle's `download_url`.

    The URL is a bearer credential of the client platform: an implementation
    never logs, stores, returns or puts it (or any part of it) in an error. Every
    refusal is a `FilesRefusal` naming `source_file` with a section 7 token, or
    `FileWorkspaceUnavailableError` when its own concurrency cap is full.
    """

    @abstractmethod
    def open(self, url: str, *, max_bytes: int) -> AbstractContextManager[FetchedFileBody]:
        """Validate and connect, check the declared length, and yield the streaming body."""


class FileWorkspaceStore(ABC):
    """The contained filesystem of one file workspace root (contract sections 2-6, 8).

    Paths are workspace-relative strings, re-validated here against section 3
    before any I/O; results never carry a host path. Section 7 conditions are
    raised as `domain.files.errors.FilesRefusal` (and argument faults as
    `FilesArgumentError`); anything else is `FileWorkspaceUnavailableError`.
    Opaque ids (`fwupl_`, `fwver_`, `fwtrs_`) are minted by the caller and only
    shape-checked here. The per-workspace advisory lock is the caller's; this
    port re-checks fingerprints immediately before each rename and reports a
    drift as `external_change_detected`, but cannot close the remaining
    check-to-rename window against writers outside the product. A regular file
    with more than one hard link is listed as a `file` but its bytes are never
    read out or written, staged uploads included (`unsupported_entry`).
    """

    @abstractmethod
    def list_directory(
        self, path: str, *, after: str | None = None, page_size: int = 200
    ) -> FileWorkspacePage:
        """Entries of a directory sorted by name bytes, after `after`; reserved names omitted."""

    @abstractmethod
    def stat(self, path: str, *, include_sha256: bool = False) -> FileWorkspaceEntry:
        """One entry; `sha256` of a file's content only when asked for."""

    @abstractmethod
    def search(self, path: str, query: str, *, page_size: int = 200) -> FileWorkspacePage:
        """A bounded name walk under `path` (ASCII-case-insensitive substring), no link followed."""

    @abstractmethod
    def preview(
        self,
        path: str,
        *,
        offset: int = 0,
        max_bytes: int = 262144,
        expected_version: str | None = None,
    ) -> FileWorkspacePreview:
        """A bounded UTF-8 window of a file whose cut never splits a character."""

    @abstractmethod
    def mkdir(self, path: str, *, parents: bool = False) -> FileWorkspaceEntry:
        """Create a directory; an existing final entry is `exists`."""

    @abstractmethod
    def move(
        self, path: str, to_path: str, *, expected_version: str | None = None
    ) -> FileWorkspaceEntry:
        """Rename or move an entry without overwriting (`files.rename`, `files.move`)."""

    @abstractmethod
    def copy(
        self, path: str, to_path: str, *, expected_version: str | None = None
    ) -> FileWorkspaceEntry:
        """Copy a file or a bounded directory tree through staging, without overwriting."""

    @abstractmethod
    def trash(
        self, path: str, trash_item_id: str, *, expected_version: str | None = None
    ) -> FileWorkspaceTrashing:
        """Move an entry (a directory as one item) into the control directory's trash."""

    @abstractmethod
    def erase(self, path: str, *, expected_version: str | None = None) -> None:
        """Remove one file, or one empty directory, for good: nothing is kept in the trash.

        No capability of a client reaches this. It is for files that this program made or asked
        for itself and that have an end (`application.research_cleaning`).
        """

    @abstractmethod
    def holds_unlisted(self, path: str) -> bool:
        """Whether a directory holds what no listing shows, but for the NAS's own index.

        Such as a name with a line break, or `#recycle`. `False` for a directory that is gone."""

    @abstractmethod
    def restore(
        self, trash_item_id: str, to_path: str, *, trashed_version: str
    ) -> FileWorkspaceEntry:
        """Move a trashed entry back to `to_path` without overwriting, if its fingerprint held."""

    @abstractmethod
    def write_text(
        self,
        path: str,
        text: str,
        *,
        expected_version: str | None = None,
        preimage_version_id: str | None = None,
    ) -> FileWorkspacePublication:
        """Create (no `expected_version`) or replace (with it and a preimage id) a text file.

        A `preimage_version_id` given with a create is not used: nothing is
        preserved and the result's `preimage_version_id` is `None`.
        """

    @abstractmethod
    def begin_upload(self, upload_id: str, *, publication: bool = False) -> None:
        """Create the empty staging file of an upload.

        `publication` makes it a bulk publication's, for as long as it is staged:
        `publish_upload` then refuses it without a binding.
        """

    def upload_is_publication(self, upload_id: str) -> bool:
        """The origin `begin_upload` gave a staged upload, read from the staged object."""
        raise NotImplementedError

    def publication_support(self) -> PublicationSupport:
        """What a bulk publication can do on this mount now; touches private files only."""
        raise NotImplementedError

    def storage_observation(self) -> StorageObservation:
        """The device, block size and free space under this root now."""
        raise NotImplementedError

    def exclusive_upload(self, upload_id: str) -> AbstractContextManager[None]:
        """Hold a publication's staged upload against every other holder, in any process.

        Whoever writes its bytes or moves its ticket holds it until that is
        committed. Never waits: `FileWorkspaceBusyError` when it is held.
        """
        raise NotImplementedError

    def recover_upload(
        self, upload_id: str, path: str, *, sha256: str, preimage_version_id: str | None = None
    ) -> FileWorkspacePublication | None:
        """What a dead worker's `publish_upload` of a publication did, from the names it left.

        `None`: the target was never changed. Otherwise the answer, or the
        exception, `publish_upload` would have given.
        """
        raise NotImplementedError

    def restart_upload(self, upload_id: str) -> None:
        """Empty a publication's staged upload in place; the caller holds it."""
        raise NotImplementedError

    @abstractmethod
    def upload_offset(self, upload_id: str) -> int:
        """The staged byte count of an upload (its current `Upload-Offset`)."""

    @abstractmethod
    def append_upload(
        self, upload_id: str, offset: int, chunks: Iterable[bytes], *, limit: int
    ) -> int:
        """Stream `chunks` onto the staging file at `offset`, fsync, return the new offset.

        `offset` must equal the staged length (`offset_mismatch`). Passing
        `limit` total bytes is `too_large` and the staged length is put back to
        `offset`. Bytes appended before an interrupting failure are kept.
        """

    @abstractmethod
    def upload_digest(self, upload_id: str) -> tuple[int, str, str]:
        """`(length, sha256 hex, staged version token)` of the staged bytes.

        The token is the staged file's fingerprint the bytes were hashed under;
        `external_change_detected` if it moved while they were read.
        """

    @abstractmethod
    def discard_upload(self, upload_id: str) -> bool:
        """Remove one staging file; whether there was one."""

    @abstractmethod
    def staged_uploads(self) -> tuple[str, ...]:
        """The upload ids that have a file in this volume's staging directory."""

    @abstractmethod
    def reap_uploads(self, upload_ids: Iterable[str]) -> int:
        """Remove the staging files of these (expired) uploads; how many were removed."""

    @abstractmethod
    def publish_upload(
        self,
        upload_id: str,
        path: str,
        *,
        length: int,
        sha256: str,
        expected_version: str | None = None,
        preimage_version_id: str | None = None,
        staged_version: str | None = None,
        publication: PublicationBinding | None = None,
    ) -> FileWorkspacePublication:
        """Publish verified staged bytes: create, or replace with a preserved preimage.

        `publication` is a bulk-publication item's binding, required exactly
        when the upload was begun as one. A replacement exchanges names, or
        where the volume cannot, moves the old object out and the new one in;
        it never overwrites or loses another writer's object: one found displaced is
        kept and raises `ExternalChangeDisplaced`, which says whether it is a
        history version (a file with no other name) or only kept. A volume
        without hard links or either kind of rename refuses a replacement
        (`StrategyRefusal`) before the target is named, as one without an
        exclusive create refuses a create, and an installed object that could
        not be observed raises `UncertainInstall`. `None` is every standalone
        caller, unchanged.

        As with `write_text`, a `preimage_version_id` given with a create is not used.
        Without `staged_version` the staged bytes are hashed and must match
        `(length, sha256)` (`digest_mismatch`). With it -- the token of an
        `upload_digest` whose `(length, sha256)` the caller has verified equal
        to these -- they are not read again: the staged file must still have
        that fingerprint (`external_change_detected`), so the bytes published
        are the bytes that were hashed.
        """

    @abstractmethod
    def open_download(self, path: str, *, expected_version: str) -> FileWorkspaceReader:
        """Open a file for ranged reads; `external_change_detected` if its version moved."""

    @abstractmethod
    def open_preserved_version(self, version_id: str) -> FileWorkspaceReader:
        """Open a preimage kept under the control directory's `versions`."""

    @property
    def root_identity(self) -> tuple[int, int]:
        """The root's (device, inode) at composition (contract section 18.5)."""
        raise NotImplementedError

    def open_staged_upload(self, upload_id: str) -> FileWorkspaceReader:
        """Open an upload's staged bytes for reading (contract section 18.5's apply copy)."""
        raise NotImplementedError

    @abstractmethod
    def ensure_free_space(self, required_bytes: int) -> None:
        """Refuse `quota` unless `required_bytes` would leave the disk reserve free."""


# --- file workspace persistence (`files.*` WP4, revision 640aaacc78e8) ----------------


class FileTransferKind(StrEnum):
    """What a ticket moves: bytes in (`upload`) or out (`download`)."""

    UPLOAD = "upload"
    DOWNLOAD = "download"


class FileTransferState(StrEnum):
    """A ticket's state. Only `open` moves; a download is only `open` or `expired`."""

    OPEN = "open"
    FINALIZED = "finalized"
    ABORTED = "aborted"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class FileTransferRecord:
    """One upload or download ticket row (contract sections 1.4, 5, 10).

    `expected_version` is the upload's bound target version (`None`: create
    only) or the version a download serves; `received_bytes` is an upload's
    staged offset. Only the token's SHA-256 digest is held, never in `repr`;
    the raw token is never stored.
    """

    transfer_id: str
    owner_principal_id: str
    client_ref: str
    kind: FileTransferKind
    workspace_id: str
    path: str
    expected_version: str | None
    preserved_version_id: str | None
    declared_size: int | None
    declared_sha256: str | None
    received_bytes: int
    state: FileTransferState
    created_at: datetime
    expires_at: datetime
    finalized_at: datetime | None
    token_digest: str = field(repr=False)

    def usable_at(self, now: datetime) -> bool:
        """`open` and not yet expired at `now` (whatever the state column says otherwise)."""
        return self.state is FileTransferState.OPEN and self.expires_at > now


@dataclass(frozen=True, slots=True)
class FileVersionRecord:
    """One preserved preimage (contract section 5): what a replace moved aside."""

    version_id: str
    owner_principal_id: str
    workspace_id: str
    path: str
    version: str
    size: int
    sha256: str | None
    cause: str
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class FileTrashRecord:
    """One trashed entry (contract section 5); `restored_*` set once, by restore."""

    trash_item_id: str
    owner_principal_id: str
    workspace_id: str
    original_path: str
    kind: FileEntryKind
    original_version: str
    trashed_version: str
    size: int | None
    trashed_at: datetime
    restored_at: datetime | None = None
    restored_path: str | None = None


@dataclass(frozen=True, slots=True)
class FileReceiptRecord:
    """One idempotency receipt (contract section 5): a write's key, intent and result.

    `result` is the JSON object the write answered, minus any body, text or
    token (the repository refuses a key that names one).
    """

    receipt_id: str
    owner_principal_id: str
    client_ref: str
    capability: str
    idempotency_key: str
    intent_digest: str
    result: Mapping[str, Any]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class FileHistoryPage:
    """A newest-first page of versions or trash items; `next_after` is the last id, or `None`."""

    versions: tuple[FileVersionRecord, ...] = ()
    trash: tuple[FileTrashRecord, ...] = ()
    next_after: str | None = None


class FileWorkspaceRepository(ABC):
    """The files workspace rows, inside the caller's transaction (WP4).

    **Every method is scoped by the authenticated `principal_id`**, except
    `authenticate_ticket`: a row of another Principal answers exactly what an
    absent one answers (`None`, or nothing in a page). `now` is always the
    caller's, never the database clock. Opaque ids are minted by the caller and
    only shape-checked here; argument faults are `FilesArgumentError`. No
    method deletes a row, and no row holds a body, a text, a raw token or a host
    path. Application rules (CAS, idempotent replay, refusal mapping) are the
    caller's; this port only reads and writes rows.
    """

    # ---- serialization -----------------------------------------------------

    @abstractmethod
    def lock_workspace(self, workspace_id: str) -> None:
        """Take the workspace's transaction-scoped advisory lock (contract section 5).

        Serializes the product's own mutations of one workspace alias until the
        transaction ends; keyed deterministically from the alias alone (the
        filesystem is shared by every Principal), never from a path.
        """

    # ---- tickets ------------------------------------------------------------

    @abstractmethod
    def create_transfer(
        self,
        *,
        transfer_id: str,
        principal_id: str,
        client_ref: str,
        kind: FileTransferKind,
        workspace_id: str,
        path: str,
        expected_version: str | None,
        preserved_version_id: str | None,
        declared_size: int | None,
        declared_sha256: str | None,
        token_digest: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> FileTransferRecord:
        """Insert an `open` ticket with no received bytes."""

    @abstractmethod
    def get_transfer(
        self, transfer_id: str, *, principal_id: str, for_update: bool = False
    ) -> FileTransferRecord | None:
        """The caller's ticket (locked `FOR UPDATE` when asked), or `None`."""

    @abstractmethod
    def authenticate_ticket(
        self, transfer_id: str, token_digest: str, *, kind: FileTransferKind, now: datetime
    ) -> FileTransferRecord | None:
        """The byte routes' one unscoped read: the ticket a presented token opens, or `None`.

        **Not Principal-scoped, on purpose**: a byte route carries a bearer
        ticket, not a session, so the ticket names its owner. The row is
        returned only when its kind is `kind`, it is usable at `now` and its
        stored digest equals `token_digest` (constant time); every other case
        is the one `None`.
        """

    @abstractmethod
    def advance_offset(
        self,
        transfer_id: str,
        *,
        principal_id: str,
        expected_offset: int,
        new_offset: int,
        now: datetime,
    ) -> FileTransferRecord | None:
        """Move an open, unexpired upload's offset from `expected_offset` to `new_offset`.

        `None` (nothing written) when no such row has exactly `expected_offset`.
        """

    @abstractmethod
    def settle_transfer(
        self,
        transfer_id: str,
        *,
        principal_id: str,
        state: FileTransferState,
        now: datetime,
    ) -> FileTransferRecord | None:
        """Move an open ticket to `finalized`, `aborted` or `expired`; `None` if not open.

        `finalized` stamps `finalized_at = now`. Expiry by time is the caller's
        decision; this only refuses a ticket that is no longer `open`.
        """

    @abstractmethod
    def expire_due(
        self, *, principal_id: str, now: datetime, limit: int
    ) -> tuple[FileTransferRecord, ...]:
        """Move up to `limit` of the caller's open tickets due at `now` to `expired`.

        Oldest first, skipping a row another transaction holds. The caller
        discards the staging of each expired upload after its commit.
        """

    # ---- preimages ---------------------------------------------------------------

    @abstractmethod
    def record_version(
        self,
        *,
        version_id: str,
        principal_id: str,
        workspace_id: str,
        path: str,
        version: str,
        size: int,
        sha256: str | None,
        cause: str,
        captured_at: datetime,
    ) -> FileVersionRecord:
        """Insert one preserved preimage row."""

    @abstractmethod
    def get_version(self, version_id: str, *, principal_id: str) -> FileVersionRecord | None:
        """The caller's preimage row, or `None`."""

    @abstractmethod
    def list_versions(
        self,
        *,
        principal_id: str,
        workspace_id: str,
        path: str | None = None,
        after: str | None = None,
        limit: int = 200,
    ) -> FileHistoryPage:
        """The caller's preimages of `path` (or the workspace), newest first, after `after`."""

    # ---- trash -------------------------------------------------------------------

    @abstractmethod
    def record_trash(
        self,
        *,
        trash_item_id: str,
        principal_id: str,
        workspace_id: str,
        original_path: str,
        kind: FileEntryKind,
        original_version: str,
        trashed_version: str,
        size: int | None,
        trashed_at: datetime,
    ) -> FileTrashRecord:
        """Insert one trash item row (not restored)."""

    @abstractmethod
    def get_trash_item(
        self, trash_item_id: str, *, principal_id: str, for_update: bool = False
    ) -> FileTrashRecord | None:
        """The caller's trash item (locked `FOR UPDATE` when asked), or `None`."""

    @abstractmethod
    def mark_restored(
        self, trash_item_id: str, *, principal_id: str, restored_path: str, now: datetime
    ) -> FileTrashRecord | None:
        """Record the one restore of an unrestored item; `None` if absent or already restored."""

    @abstractmethod
    def list_trash(
        self,
        *,
        principal_id: str,
        workspace_id: str,
        original_path: str | None = None,
        after: str | None = None,
        limit: int = 200,
    ) -> FileHistoryPage:
        """The caller's trash items of `original_path` (or the workspace), newest first."""

    # ---- receipts ----------------------------------------------------------------

    @abstractmethod
    def get_receipt(
        self, *, principal_id: str, client_ref: str, capability: str, idempotency_key: str
    ) -> FileReceiptRecord | None:
        """The receipt of this key in its scope (Principal, client, capability), or `None`."""

    @abstractmethod
    def insert_receipt(
        self,
        *,
        receipt_id: str,
        principal_id: str,
        client_ref: str,
        capability: str,
        idempotency_key: str,
        intent_digest: str,
        result: Mapping[str, Any],
        created_at: datetime,
    ) -> tuple[FileReceiptRecord, bool]:
        """Insert once: `(receipt, True)`, or `(the existing receipt, False)` for a taken key.

        The caller compares the existing receipt's `intent_digest` (replay or
        `conflict`). A `result` holding a key named `text` or ending in
        `_token`, at any depth, is refused.
        """


# --- files pending changes (contract section 18, ADR-019 Amendment 2) -----------------


class FilePendingStatus(StrEnum):
    """Section 18.3: a pending change leaves `pending` exactly once."""

    PENDING = "pending"
    APPLYING = "applying"
    APPLIED = "applied"
    FAILED = "failed"
    DENIED = "denied"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class FilePendingChange:
    """One write of an `approval` workspace awaiting the operator (section 18.3).

    `arguments` holds the operation's normalized, workspace-relative arguments
    and its bound preimage versions; `staged_upload_id` names content staged in
    the workspace's state directory. It never holds a token, a handle URL or a
    text. The fields above `status` are immutable and make the binding digest.
    """

    pending_change_id: str
    workspace_id: str
    owner_principal_id: str
    client_ref: str
    operation: str
    arguments: Mapping[str, Any]
    size: int | None
    sha256: str | None
    staged_upload_id: str | None
    created_at: datetime
    expires_at: datetime
    status: FilePendingStatus = FilePendingStatus.PENDING
    decided_at: datetime | None = None
    result: Mapping[str, Any] | None = None
    reason: str | None = None


class FilePendingChangeStore(ABC):
    """The pending change records of one `approval` workspace's state directory.

    Transitions are the caller's, under the per-workspace advisory lock.
    Records are written whole (temporary file, then rename) and never deleted.
    """

    @abstractmethod
    def create(self, change: FilePendingChange) -> None:
        """Write a new record; an existing id is a fault."""

    @abstractmethod
    def get(self, pending_change_id: str) -> FilePendingChange | None:
        """The record, or `None` for an unknown or malformed id."""

    @abstractmethod
    def replace(self, change: FilePendingChange) -> None:
        """Rewrite an existing record (a status transition)."""

    @abstractmethod
    def list_changes(self, *, limit: int) -> list[FilePendingChange]:
        """At most `limit` records, newest first."""

    @abstractmethod
    def record_decision(self, entry: Mapping[str, object]) -> None:
        """Append one line to the decision journal (no path, name or content)."""


# --- files byte-route grant re-check (contract section 10, WP6a) ----------------------


@dataclass(frozen=True, slots=True)
class RemoteClientStanding:
    """One remote client's durable standing, read afresh for one byte-route request.

    What `RemoteIdentityRepository.authenticate` resolves for the client with no
    bearer token in hand: its OAuth client id (the finalize's
    `authenticated_client_id`), the Principal it is bound to, its active
    (unrevoked, unexpired) grants as `(capability, purpose)` pairs, and whether
    writes are allowed (client and global switches). A write grant is absent
    from `capability_purposes` whenever writes are not allowed, as at `/mcp`.
    """

    oauth_client_id: str = field(repr=False)
    principal_id: str
    capability_purposes: frozenset[tuple[Capability, Purpose | None]]
    write_allowed: bool


class RemoteClientStandingReader(ABC):
    """The byte routes' durable re-check of the client a ticket names (section 10).

    A ticket holds only the server-derived client reference
    (`remote_client:<pseudonym>`, `domain.reports.transfer.client_ref_of`),
    never the OAuth client id, so the reader finds the client whose derived
    reference it is. Called once per request, in its own short transaction, so
    a revoked grant, a disabled or revoked client, or remote access switched off
    takes effect on the next request. `None` is every refusal: no such client,
    disabled, revoked or expired, or remote access off.
    """

    @abstractmethod
    def standing(self, client_ref: str, *, now: datetime) -> RemoteClientStanding | None:
        """The current standing of the remote client `client_ref` names, or `None`."""


# --- Communications intelligence WP3a: the ingestion lifecycle and the
# communications tables (contract sections 1.2, 1.3, 5.1 and 5.2; revision
# `52a829ef718a`).
#
# Plain records over the twelve tables. The Principal is a parameter on every
# method, the authenticated partition, never a record field. Closed
# communications vocabularies travel as their `StrEnum` values (`str`): the
# communications domain is a self-contained slice that this module does not
# import, and the CHECKs refuse an unknown member.


class IngestConsumer(StrEnum):
    """The consumers a source may be admitted for (Manager ruling M4)."""

    COMMUNICATIONS_EVIDENCE_V2 = "communications_evidence_v2"
    MEETING_SYNC_V1 = "meeting_sync_v1"
    PULSE_CSV_EXPORT = "pulse_csv_export"


class IngestSnapshotStatus(StrEnum):
    """A snapshot is pending until finalized once to `ingested` or `rejected` (M3)."""

    PENDING = "pending"
    INGESTED = "ingested"
    REJECTED = "rejected"


class IngestRunTrigger(StrEnum):
    SCHEDULE = "schedule"
    OPERATOR = "operator"
    BACKFILL = "backfill"


class IngestRunOutcome(StrEnum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class IngestRunSnapshotOutcome(StrEnum):
    """What one run did with one snapshot it touched.

    `already_known` is a SHA-256 the source had already ingested or rejected (a
    rerun, or the same bytes at another path, recorded as an alias); `failed` is a
    snapshot whose transaction rolled back.
    """

    INGESTED = "ingested"
    REJECTED = "rejected"
    ALREADY_KNOWN = "already_known"
    FAILED = "failed"


#: The only admission channel (Manager ruling m8: no audit row, no capability).
INGEST_ADMITTED_BY_OPERATOR_CLI: Final = "operator_cli"


@dataclass(frozen=True, slots=True)
class IngestSourceRecord:
    ingest_source_id: str
    consumer: IngestConsumer
    workspace_id: str
    path_prefix: str
    file_pattern: str
    enabled: bool
    admitted_at: datetime
    admitted_by: str = INGEST_ADMITTED_BY_OPERATOR_CLI


@dataclass(frozen=True, slots=True)
class IngestSnapshotRecord:
    snapshot_id: str
    ingest_source_id: str
    file_sha256: str
    byte_count: int
    observed_version_token: str | None
    first_seen_at: datetime
    status: IngestSnapshotStatus = IngestSnapshotStatus.PENDING
    rejection_code: str | None = None
    parser_version: str | None = None


@dataclass(frozen=True, slots=True)
class IngestSnapshotPathRecord:
    snapshot_id: str
    ingest_source_id: str
    relative_path: str
    first_seen_at: datetime
    superseded_by_snapshot_id: str | None = None
    superseded_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class IngestRunRecord:
    run_id: str
    ingest_source_id: str
    trigger: IngestRunTrigger
    started_at: datetime
    finished_at: datetime | None = None
    outcome: IngestRunOutcome | None = None
    #: Code-count JSON: names to non-negative integers, never content.
    counts: Mapping[str, int] | None = None


@dataclass(frozen=True, slots=True)
class IngestRunSnapshotRecord:
    run_id: str
    snapshot_id: str
    ingest_source_id: str
    outcome: IngestRunSnapshotOutcome
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class IngestCoverageWindowRecord:
    coverage_window_id: str
    ingest_source_id: str
    snapshot_id: str
    start_utc: datetime
    #: Inclusive (contract section 9).
    end_utc: datetime
    coverage_state: str
    #: One object per declared lane: `key_kind`, `role`, `lane`, `authorized`,
    #: `state` (Manager ruling m4) -- closed values and booleans only.
    lane_states: tuple[Mapping[str, object], ...]
    recorded_at: datetime


class IngestionRepository(ABC):
    """The consumer-neutral ingestion lifecycle tables, inside one transaction.

    Every method takes the authenticated Principal's capture-plane identifier
    and reaches the partition through `principal_scope`. Nothing here commits.
    A write the guards refuse (a terminal snapshot, a superseded path, a
    finished run) raises the database error rather than being absorbed.
    """

    @abstractmethod
    def insert_source(self, principal_id: str, source: IngestSourceRecord) -> None:
        """Admit one source."""

    @abstractmethod
    def get_source(self, principal_id: str, ingest_source_id: str) -> IngestSourceRecord | None:
        """One source, or `None`."""

    @abstractmethod
    def list_sources(
        self, principal_id: str, *, enabled_only: bool = False
    ) -> tuple[IngestSourceRecord, ...]:
        """Every source of the Principal, ordered by `ingest_source_id`."""

    @abstractmethod
    def set_source_enabled(self, principal_id: str, ingest_source_id: str, enabled: bool) -> None:
        """Switch one source; `RepositoryFailureError` when it does not exist."""

    @abstractmethod
    def find_snapshot(
        self, principal_id: str, ingest_source_id: str, file_sha256: str
    ) -> IngestSnapshotRecord | None:
        """The source's snapshot of exactly these bytes (the idempotency key), or `None`."""

    @abstractmethod
    def get_snapshot(self, principal_id: str, snapshot_id: str) -> IngestSnapshotRecord | None:
        """One snapshot, or `None`."""

    @abstractmethod
    def list_snapshots(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[IngestSnapshotRecord, ...]:
        """Every snapshot of one source, ordered by `first_seen_at`, then id."""

    @abstractmethod
    def insert_snapshot(self, principal_id: str, snapshot: IngestSnapshotRecord) -> None:
        """Record a new snapshot (normally `pending`)."""

    @abstractmethod
    def finalize_snapshot(
        self,
        principal_id: str,
        snapshot_id: str,
        *,
        status: IngestSnapshotStatus,
        rejection_code: str | None,
        parser_version: str | None,
    ) -> None:
        """Move a pending snapshot to its terminal status, once.

        `RepositoryFailureError` when no such snapshot exists; the trigger
        refuses a second finalization or a non-terminal status.
        """

    @abstractmethod
    def insert_snapshot_path(self, principal_id: str, path: IngestSnapshotPathRecord) -> None:
        """Record that a snapshot was seen at a relative path (an alias when not the first)."""

    @abstractmethod
    def current_path(
        self, principal_id: str, ingest_source_id: str, relative_path: str
    ) -> IngestSnapshotPathRecord | None:
        """The path's one unsuperseded row, or `None`."""

    @abstractmethod
    def supersede_path(
        self,
        principal_id: str,
        snapshot_id: str,
        relative_path: str,
        *,
        superseded_by_snapshot_id: str,
        superseded_at: datetime,
    ) -> None:
        """Mark a path row superseded, once; `RepositoryFailureError` when absent."""

    @abstractmethod
    def list_snapshot_paths(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[IngestSnapshotPathRecord, ...]:
        """Every path row of one source, ordered by path, then `first_seen_at`."""

    @abstractmethod
    def list_paths_of_snapshot(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[IngestSnapshotPathRecord, ...]:
        """Every path row of one snapshot, superseded or not (project reports, ruling D4).

        Ordered by `first_seen_at`, then path: a consumer derives a snapshot's
        series labels from its earliest-first-seen path at read time.
        """

    @abstractmethod
    def find_snapshot_path(
        self, principal_id: str, snapshot_id: str, relative_path: str
    ) -> IngestSnapshotPathRecord | None:
        """The one row of a snapshot at a path, superseded or not, or `None`.

        The path-revert test (WP3a-I2): bytes reappearing at a path where their
        row was already superseded cannot be recorded again.
        """

    @abstractmethod
    def insert_run(self, principal_id: str, run: IngestRunRecord) -> None:
        """Start a run (unfinished)."""

    @abstractmethod
    def get_run(self, principal_id: str, run_id: str) -> IngestRunRecord | None:
        """One run, or `None`."""

    @abstractmethod
    def latest_finished_run(
        self, principal_id: str, ingest_source_id: str
    ) -> IngestRunRecord | None:
        """The source's finished run that started last, or `None`."""

    @abstractmethod
    def count_refused(self, principal_id: str, ingest_source_id: str, since: datetime) -> int:
        """Files first seen from `since` on that were rejected and still stand at their path,
        and those that a run from `since` on found too large."""

    @abstractmethod
    def finish_run(
        self,
        principal_id: str,
        run_id: str,
        *,
        finished_at: datetime,
        outcome: IngestRunOutcome,
        counts: Mapping[str, int],
    ) -> None:
        """Finish a run, once; `RepositoryFailureError` when absent."""

    @abstractmethod
    def link_run_snapshot(self, principal_id: str, link: IngestRunSnapshotRecord) -> None:
        """Record what a run did with one snapshot."""

    @abstractmethod
    def list_run_snapshots(
        self, principal_id: str, run_id: str
    ) -> tuple[IngestRunSnapshotRecord, ...]:
        """Every snapshot link of one run, ordered by `recorded_at`, then snapshot id."""

    @abstractmethod
    def list_snapshot_clocks(
        self, principal_id: str, ingest_source_ids: Sequence[str]
    ) -> tuple[SnapshotClocks, ...]:
        """When each ingested snapshot of these sources became readable, by snapshot id.

        `domain.communications.availability` states what the clocks prove. Rejected and
        pending snapshots are omitted: they stored no message.
        """

    @abstractmethod
    def insert_coverage_window(self, principal_id: str, window: IngestCoverageWindowRecord) -> None:
        """Record an ingested snapshot's declared window."""

    @abstractmethod
    def list_coverage_windows(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[IngestCoverageWindowRecord, ...]:
        """Every window of one source, ordered by `start_utc`, then `end_utc`, then id."""

    @abstractmethod
    def get_coverage_window(
        self, principal_id: str, snapshot_id: str
    ) -> IngestCoverageWindowRecord | None:
        """The window of one ingested snapshot, of whatever source, or `None`.

        A consumer orders snapshots by their declared window (the communications
        projection rule, contract section 11) through this read.
        """


@dataclass(frozen=True, slots=True)
class IngestCoverageDeclaration:
    """The window a prepared snapshot declares, as the lifecycle records it.

    `lane_states` follows `IngestCoverageWindowRecord.lane_states`: closed values
    and booleans only, never a producer string.
    """

    start_utc: datetime
    #: Inclusive (contract section 9).
    end_utc: datetime
    coverage_state: str
    lane_states: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class IngestPrepared:
    """What a consumer made of one file's bytes, before anything is written.

    `rejection_code` is a closed token when the consumer refuses the file as a
    whole (then nothing else is meaningful). `window_start` orders accepted
    snapshots oldest first (contract section 10); `coverage` is the window the
    lifecycle records for an ingested snapshot, or `None` for a consumer that
    declares none. `record_counts` are code counts only (a dry run reports
    them). `payload` is the consumer's own parsed form, opaque to the lifecycle.
    """

    rejection_code: str | None
    window_start: datetime | None
    coverage: IngestCoverageDeclaration | None
    record_counts: Mapping[str, int]
    payload: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class IngestApplied:
    """What applying one snapshot wrote: code counts only, never content."""

    record_counts: Mapping[str, int]


class IngestConsumerHandler(ABC):
    """One consumer's reading of a snapshot, injected into the lifecycle (ruling M5).

    The lifecycle (`application.ingestion`) knows files, digests, paths, runs
    and windows; a handler knows what the bytes mean. `prepare` is pure (no
    write, no clock); `apply` writes the consumer's rows inside the caller's
    unit of work, which also holds the snapshot's lifecycle rows, so an
    exception rolls back that snapshot whole.
    """

    @property
    @abstractmethod
    def consumer(self) -> IngestConsumer:
        """The consumer this handler serves (one handler per consumer)."""

    @property
    @abstractmethod
    def parser_version(self) -> str:
        """The token recorded on every snapshot this handler finalizes."""

    @property
    @abstractmethod
    def max_bytes(self) -> int:
        """Files larger than this are refused before any byte is read."""

    @abstractmethod
    def prepare(self, data: bytes) -> IngestPrepared:
        """Parse and classify one file's bytes; never raises for bad input."""

    @abstractmethod
    def apply(
        self,
        unit: UnitOfWork,
        principal_id: str,
        snapshot: IngestSnapshotRecord,
        prepared: IngestPrepared,
    ) -> IngestApplied:
        """Write the consumer's rows for one accepted, pending snapshot."""


@dataclass(frozen=True, slots=True)
class CommunicationProjection:
    """The mutable projection of a message (contract section 5.1, rulings m1, m2).

    The text pointer names the observation the text and the `body_*` columns
    were taken from; they change together or not at all.
    """

    body_state: str
    body_sha256: str
    body_utf8_bytes: int
    content_type: str
    search_text: str | None
    search_text_sha256: str | None
    search_text_version: str
    search_text_basis: str
    search_text_flags: tuple[str, ...]
    text_snapshot_id: str
    text_record_ordinal: int


@dataclass(frozen=True, slots=True)
class CommunicationMessageRecord:
    message_id: str
    mailbox_ref: str
    identity_kind: str
    identity_value: str
    conversation_id: str | None
    subject: str | None
    sender_address: str | None
    message_time: datetime
    message_time_basis: str
    has_attachments: bool | None
    projection: CommunicationProjection
    first_snapshot_id: str
    latest_snapshot_id: str
    identity_conflict: bool = False
    participants_reconciled: bool = False
    participants_disagreed: bool = False
    #: The source file of the text pointer was missing or its digest differed at
    #: the last rederive (WP4 ruling R3); the stored projection was kept.
    source_unavailable: bool = False
    #: The extractor version the identifier rows were last written under (WP4
    #: ruling R2); `None` when never recorded.
    identifiers_version: str | None = None


@dataclass(frozen=True, slots=True)
class CommunicationRederiveDueRecord:
    """The columns a rederive groups a due message by (WP4-R1 F7), never its text."""

    message_id: str
    search_text_version: str
    identifiers_version: str | None
    source_unavailable: bool
    text_snapshot_id: str


@dataclass(frozen=True, slots=True)
class CommunicationMailboxItemRecord:
    item_id: str
    message_id: str
    mailbox_ref: str
    provider_id: str
    provider_id_format: str
    first_snapshot_id: str


@dataclass(frozen=True, slots=True)
class CommunicationObservationRecord:
    observation_id: str
    item_id: str
    snapshot_id: str
    record_ordinal: int
    classification: str
    reasons: tuple[str, ...]
    folder_role: str
    lane_verification: str
    selected_field: str
    selected_utc: datetime
    received_utc: datetime | None
    received_state: str
    sent_utc: datetime | None
    sent_state: str
    body_sha256: str
    unique_body_sha256: str | None
    #: Normalized address sets per participant field, addresses only.
    participants: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class CommunicationParticipantRecord:
    message_id: str
    field: str
    address: str
    first_observation_id: str


@dataclass(frozen=True, slots=True)
class CommunicationIdentifierRecord:
    message_id: str
    kind: str
    value: str
    extractor_version: str


@dataclass(frozen=True, slots=True)
class CommunicationQuarantineRecord:
    quarantine_id: str
    snapshot_id: str
    record_ordinal: int
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CommunicationObservationSignalsRecord:
    """One observation's collector 2.1 signals (WP-MS1, `communication_observation_signals`).

    Closed states and values only: Outlook's verb code (never its name), UTC
    times, the conversation index as hex and the threading Message-IDs.
    """

    observation_id: str
    signals_version: str
    last_verb: int | None
    last_verb_state: str
    last_verb_utc: datetime | None
    last_verb_time_state: str
    item_modified_utc: datetime | None
    item_modified_state: str
    flag_status: str | None
    flag_state: str
    flag_start_utc: datetime | None
    flag_due_utc: datetime | None
    flag_completed_utc: datetime | None
    conversation_index_hex: str | None
    in_reply_to: str | None
    references: tuple[str, ...]
    supplementary: bool
    recorded_at: datetime
    unique_body_new_only: bool | None = None
    unique_body_truncated_at_quote: bool | None = None


@dataclass(frozen=True, slots=True)
class CommunicationSignalPassRecord:
    """A snapshot's signals were written under `signals_version` (the backfill's due rule)."""

    snapshot_id: str
    signals_version: str
    observations_with_signals: int
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class CommunicationStatusFactsRecord:
    """The stored facts of one message the status rule reads (WP-MS2, D0 section 1).

    `participants` maps each of `from`, `sender`, `to`, `cc` and `bcc` to its
    canonical addresses (`sender` makes the acting address when present,
    WP-SELFADDR). `sent_lane` is whether the message has a `sent` observation;
    `sent_acting` is the union, sorted, of its `sent` observations' own acting
    addresses (each observation's `participants` evidence: `sender` when
    non-empty, else `from`), which are a sent-lane message's acting addresses
    (C2). Read only by the status recompute; never returned by a read.
    """

    message_id: str
    conversation_id: str | None
    message_time: datetime
    identity_kind: str
    identity_value: str
    subject: str | None
    sender_address: str | None
    search_text: str | None
    search_text_basis: str
    search_text_flags: tuple[str, ...]
    text_snapshot_id: str
    text_record_ordinal: int
    participants: Mapping[str, tuple[str, ...]]
    sent_lane: bool
    sent_acting: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CommunicationStatusSignalRecord:
    """One observation's signal row with what orders it within its mailbox item (WP-MS2)."""

    message_id: str
    item_id: str
    snapshot_id: str
    record_ordinal: int
    #: `None` for the snapshot being applied: its window is stored after its rows.
    window_start: datetime | None
    window_end: datetime | None
    file_sha256: str
    signals: CommunicationObservationSignalsRecord


@dataclass(frozen=True, slots=True)
class CommunicationMessageStatusRecord:
    """One `communication_status_messages` row (WP-MS2, migration B)."""

    message_id: str
    conversation_id: str | None
    rule_version: str
    status: str
    basis: str
    reasons: tuple[str, ...]
    evidence_message_ids: tuple[str, ...]
    automation_sensitive: bool
    outlook_last_verb: int | None
    outlook_last_verb_utc: datetime | None
    outlook_flag_status: str | None
    outlook_flag_start_utc: datetime | None
    outlook_flag_due_utc: datetime | None
    outlook_flag_completed_utc: datetime | None
    self_fingerprint: str
    inputs_sha256: str
    computed_at: datetime
    #: WP-MS3 (migration C): the override that decided the row, and ruling Q5's flag.
    active_override_event_id: str | None = None
    active_override_recorded_at: datetime | None = None
    newer_activity_since_override: bool = False


@dataclass(frozen=True, slots=True)
class CommunicationConversationStatusRecord:
    """One `communication_status_conversations` row (WP-MS2, migration B)."""

    conversation_id: str
    rule_version: str
    status: str
    basis: str
    reasons: tuple[str, ...]
    evidence_message_ids: tuple[str, ...]
    latest_message_id: str
    latest_message_time: datetime
    self_fingerprint: str
    inputs_sha256: str
    computed_at: datetime
    #: WP-MS3 (migration C): the override that decided the row, and ruling Q5's flag.
    active_override_event_id: str | None = None
    active_override_recorded_at: datetime | None = None
    newer_activity_since_override: bool = False


@dataclass(frozen=True, slots=True)
class CommunicationStatusOverrideEventRecord:
    """One `communication_status_override_events` row (WP-MS3, migration C).

    Exactly one of `message_id` and `conversation_id`, by `target_kind`;
    `status` is present exactly for a `set`. `reason` is the owner's
    annotation (ADR-022 amendment), never mail content.
    """

    event_id: str
    target_kind: str
    message_id: str | None
    conversation_id: str | None
    action: str
    status: str | None
    reason: str
    idempotency_key: str
    request_sha256: str
    supersedes_event_id: str | None
    correlation_id: str
    recorded_at: datetime

    @property
    def target_key(self) -> str:
        key = self.message_id if self.target_kind == "message" else self.conversation_id
        if key is None:  # pragma: no cover - the table's CHECK
            raise ValueError("an override event names its target")
        return key


@dataclass(frozen=True, slots=True)
class CommunicationStatusStateRecord:
    """The Principal's `communication_status_state` row (WP-MS2, migration B)."""

    rule_version: str
    self_fingerprint: str
    self_state: str
    full_pass_rule_version: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CommunicationStatusSummary:
    """The state row and how many messages lack a current status row (one statement).

    WP-MCS: `finals`, when asked (`finals_of`) after a full pass, maps each
    asked message that has a final status to `(its conversation's final status
    after stage B, that conversation row's staleness)` -- a message without a
    conversation by its own row -- in the same statement; empty when not
    asked, when there is no state row, or before the first full pass (WP-MCS
    C1, F-2: then nothing is computed). Its values are shared between the
    messages that have the same one (WP-MCS C1, F-1).
    """

    state: CommunicationStatusStateRecord | None
    stale: int
    finals: Mapping[str, tuple[str, bool]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CommunicationStatusViewRecord:
    """One stored message status with what stage B reads, and its conversation's row."""

    status: CommunicationMessageStatusRecord
    message_time: datetime
    sender_address: str | None
    conversation: CommunicationConversationStatusRecord | None
    #: WP-MS3: the reasons of the message's and the conversation's active
    #: overrides (owner-authored annotations; `communications.read` only).
    override_reason: str | None = None
    conversation_override_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CommunicationSnapshotTally:
    """How many rows one snapshot left: observations and quarantined records."""

    observations: int
    quarantined: int


@dataclass(frozen=True, slots=True)
class CommunicationSearchQueryShape:
    """`numnode(websearch_to_tsquery(config, q))` for `english` and `simple` (WP4 D4-final)."""

    english_nodes: int
    simple_nodes: int


@dataclass(frozen=True, slots=True)
class CommunicationSearchQuery:
    """A normalized `communications.search` request, as the SQL reads it (WP4-S4).

    `query` is `None` when no text criterion applies (no query, or one with no
    searchable terms). `english_terms` says the `english` query keeps a
    lexeme; `text_fallback` adds the on-the-fly `simple` match and rank (ruling
    D4-final). `excluded` is the query's negated terms alone (`-word`,
    `-"..."`), which every candidate must satisfy, an identifier match
    included (WP4-R2 G4); `None` when there are none. `to_utc` is inclusive of
    its whole second. `after` is the last emitted
    `(tier, rank, overlap, message_time, message_id)`.
    """

    query: str | None
    english_terms: bool
    text_fallback: bool
    phrases: tuple[str, ...]
    excluded: str | None
    identifiers: tuple[tuple[str, str], ...]
    identifier_version: str
    participants: tuple[str, ...]
    participants_all: bool
    from_utc: datetime | None
    to_utc: datetime | None
    folder_role: str | None
    conversation_id: str | None
    collapse: bool
    after: tuple[int, int, int, datetime, str] | None
    limit: int
    #: WP-MS2 (D0 section 5): the final conversation statuses kept (none: no
    #: filter), after stage B over `automated_senders` (case-folded ASCII).
    statuses: tuple[str, ...] = ()
    automated_senders: tuple[str, ...] = ()
    #: The only snapshots a reader with a cutoff may use, `None` for no cutoff. They are
    #: named, not the others, so a batch committed while the search runs is never in. A
    #: message first stored by another, or whose text no named one proves
    #: (`list_text_known`), is no candidate; an observation or a participant that only
    #: another carries matches nothing.
    only_snapshots: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class CommunicationSearchRow:
    """One search result: the message's metadata and its section 14 key."""

    message_id: str
    conversation_id: str | None
    message_time: datetime
    subject: str | None
    sender_address: str | None
    has_attachments: bool | None
    body_state: str
    search_text_version: str
    search_text_flags: tuple[str, ...]
    identity_conflict: bool
    participants_reconciled: bool
    participants_disagreed: bool
    source_unavailable: bool
    tier: int
    rank: int
    overlap: int
    matched_identifier_kinds: tuple[str, ...]
    conversation_hits: int
    snippet: str | None


@dataclass(frozen=True, slots=True)
class CommunicationSelfAddresses:
    """The mailbox owner's addresses under `self_from_sent_lane_v3` (WP5 rulings D3, B-3).

    Each `sent` observation's acting addresses are read from its own
    `participants` evidence: its `sender` when non-empty, else its `from`
    (WP-SELFADDR, C2: mail sent on behalf of a colleague names the owner, never
    the colleague, whichever copy was stored first). Two tiers, chosen in the
    one statement. When any `sent` observation is `verified`, the tier is the
    distinct acting addresses of the verified `sent` observations, and
    `verified` is true. Only when there is none, the tier falls back to the
    acting addresses of the (`unverified_lane_claim`) `sent` observations, and
    `verified` is false. `addresses` are the first `limit` of the tier by
    address, in their stored form; `total` is the tier's size before the cap.
    No address at all is `addresses == ()`, `total == 0`, `verified` false.
    """

    addresses: tuple[str, ...]
    total: int
    verified: bool


@dataclass(frozen=True, slots=True)
class MeetingContextCandidateInput:
    """One Meeting's criteria in the set-based context statement (WP5 design 3.10, #16).

    `ordinal` names the Meeting in the batch. The window is
    `[window_start, window_end]`, inclusive of both whole seconds.
    `addresses` are `(stored spelling, attendee key)` pairs: each non-self
    attendee key under its own spelling and under every bridged non-ASCII
    spelling (ruling D11); the participant overlap counts distinct keys.
    `identifiers` are `(kind, value)` pairs under the query's
    `identifier_version`. `title_terms` are OR'ed, each under the `english`
    configuration (Manager ruling A-3): under title-terms rule v2 (WP-RANK)
    only the Meeting's counted terms (every rarity class but ubiquitous).
    `distinctive_title_terms` is the distinctive subset of `title_terms`: a
    match is `strong` only when one of them matches (with another distinct
    term of `title_terms`, or as the only one). `project_number` is one exact
    `simple` term (ruling D6), `None` without one.
    """

    ordinal: int
    window_start: datetime
    window_end: datetime
    addresses: tuple[tuple[str, str], ...]
    identifiers: tuple[tuple[str, str], ...]
    title_terms: tuple[str, ...]
    project_number: str | None
    distinctive_title_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TitleTermFrequencies:
    """WP-RANK: how many of the Principal's visible messages hold each title term.

    `total` counts the visible messages; `by_term` each asked term's document
    frequency, under the `english` normalization the title match uses (0 for
    a term the configuration drops).
    """

    total: int
    by_term: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class MeetingContextCandidateQuery:
    """Every Meeting of one context batch, read in one statement; `limit` per Meeting."""

    meetings: tuple[MeetingContextCandidateInput, ...]
    identifier_version: str
    limit: int
    #: WP5-2 V2-2: case-folded ASCII sender addresses whose messages sort last.
    automated_senders: tuple[str, ...] = ()
    #: WP-CTXPAGE: a continuation page starts strictly after this key of the
    #: `meeting_context_rank_v2` total order, `(automated, tier, overlap, rank,
    #: message_time, message_id)`, after the collapse; `None` for a first page.
    after: tuple[bool, int, int, int, datetime, str] | None = None
    #: WP-CTXPAGE corrective cycle 1 (B-1): a continuation page admits only the
    #: messages whose first snapshot was first seen at or before this instant
    #: (page 1's read instant), before the collapse, so mail stored after page 1
    #: never joins the set nor replaces a representative; `None`: no bound.
    seen_by: datetime | None = None


@dataclass(frozen=True, slots=True)
class MeetingContextCandidateRow:
    """One returned message of one Meeting, collapsed by conversation (ruling D5).

    `tier` (ranking `meeting_context_rank_v2`, WP5-2 V2-1): 1 a participant and
    an identifier or the Project number, 2 a participant and a strong title
    match, 3 an identifier or the number and a strong title match, 4 a
    participant only (or with a weak title match), 5 an identifier or the
    number only (or with a weak title match), 6 a strong title match only,
    7 a weak title match only. `title_match` is `strong`, `weak` or `none`;
    `automated` says the sender is a listed automated sender (V2-2), which
    sorts the message after every other. `overlap` counts the distinct
    attendee keys matched (`matched_keys`); `rank` is the integer
    title-terms rank (0 without a title match).
    `conversation_hits` counts the Meeting's matches in the conversation before
    the collapse; `matched_total` the Meeting's messages after it. `snippet` is
    the first 300 characters of the derived text, `None` for a withheld or
    truncated body (ruling D8).

    WP-MCS: `matched_message_ids` is, on the Meeting's first row only, the
    message id of every one of its `matched_total` conversations' representatives
    (the page's and the rest, unordered); empty on every other row. The status
    summary reads the whole matched set through it, in no extra statement.

    WP-CTXPAGE: `after_total` counts the Meeting's representatives strictly
    after the query's `after` key (the page's and the rest); `None` on a first
    page, where it would equal `matched_total`. `after_message_ids` names them,
    on a continuation page's first row only.
    """

    ordinal: int
    message_id: str
    conversation_id: str | None
    message_time: datetime
    subject: str | None
    sender_address: str | None
    has_attachments: bool | None
    body_state: str
    search_text_version: str
    search_text_flags: tuple[str, ...]
    identity_conflict: bool
    participants_reconciled: bool
    participants_disagreed: bool
    source_unavailable: bool
    tier: int
    overlap: int
    rank: int
    matched_keys: tuple[str, ...]
    matched_identifiers: tuple[tuple[str, str], ...]
    title_hit: bool
    project_number_hit: bool
    conversation_hits: int
    matched_total: int
    snippet: str | None
    title_match: str = "none"
    automated: bool = False
    matched_message_ids: tuple[str, ...] = ()
    after_total: int | None = None
    #: WP-CTXPAGE (N-1): on a continuation page's first row, the ids of every
    #: representative after the cursor (the page's and the rest); else empty.
    after_message_ids: tuple[str, ...] = ()


class CommunicationsRepository(ABC):
    """The communications tables (contract sections 5.1 and 5.2), inside one transaction.

    Every method takes the authenticated Principal's capture-plane identifier
    and reaches the partition through `principal_scope`. Nothing here commits.
    Participants and identifiers are set-like: a row already present is kept and
    the duplicate is ignored, so a re-observation never fails on them.
    """

    @abstractmethod
    def get_message(
        self, principal_id: str, message_id: str, *, for_update: bool = False
    ) -> CommunicationMessageRecord | None:
        """One message, optionally row-locked, or `None`."""

    @abstractmethod
    def find_message_by_identity(
        self,
        principal_id: str,
        mailbox_ref: str,
        identity_kind: str,
        identity_value: str,
        *,
        for_update: bool = False,
    ) -> CommunicationMessageRecord | None:
        """The message of one canonical key, or `None`."""

    @abstractmethod
    def find_item_by_provider_id(
        self, principal_id: str, mailbox_ref: str, provider_id: str
    ) -> CommunicationMailboxItemRecord | None:
        """The mailbox item of one provider id, or `None` (ruling M6: match, never rekey)."""

    @abstractmethod
    def find_message_by_provider_id(
        self,
        principal_id: str,
        mailbox_ref: str,
        provider_id: str,
        *,
        for_update: bool = False,
    ) -> CommunicationMessageRecord | None:
        """The message a provider id's item is attached to, or `None`."""

    @abstractmethod
    def list_items(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationMailboxItemRecord, ...]:
        """Every mailbox item of one message, ordered by item id."""

    @abstractmethod
    def insert_message(self, principal_id: str, message: CommunicationMessageRecord) -> None:
        """Create one canonical message."""

    @abstractmethod
    def update_message_projection(
        self,
        principal_id: str,
        message_id: str,
        *,
        projection: CommunicationProjection,
        latest_snapshot_id: str,
    ) -> None:
        """Replace the projection and advance `latest_snapshot_id`.

        `RepositoryFailureError` when the message does not exist.
        """

    @abstractmethod
    def set_latest_snapshot(self, principal_id: str, message_id: str, snapshot_id: str) -> None:
        """Advance only `latest_snapshot_id`; `RepositoryFailureError` when absent."""

    @abstractmethod
    def set_message_flags(
        self,
        principal_id: str,
        message_id: str,
        *,
        identity_conflict: bool | None = None,
        participants_reconciled: bool | None = None,
        participants_disagreed: bool | None = None,
    ) -> None:
        """Set the named flags (`None` leaves one unchanged).

        `RepositoryFailureError` when the message does not exist.
        """

    @abstractmethod
    def set_source_unavailable(
        self, principal_id: str, message_id: str, *, source_unavailable: bool
    ) -> None:
        """Set or clear `source_unavailable`; `RepositoryFailureError` when absent."""

    @abstractmethod
    def set_identifiers_version(self, principal_id: str, message_id: str, version: str) -> None:
        """Record the extractor version of the message's identifier rows.

        `RepositoryFailureError` when the message does not exist.
        """

    @abstractmethod
    def insert_item(self, principal_id: str, item: CommunicationMailboxItemRecord) -> None:
        """Attach one provider id to its message."""

    @abstractmethod
    def insert_observation(
        self, principal_id: str, observation: CommunicationObservationRecord
    ) -> None:
        """Record one usable record ordinal of a snapshot."""

    @abstractmethod
    def insert_participants(
        self, principal_id: str, participants: Sequence[CommunicationParticipantRecord]
    ) -> int:
        """Add canonical participants; a present one is kept. Returns how many were new."""

    @abstractmethod
    def list_participants(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationParticipantRecord, ...]:
        """Every canonical participant of one message, ordered by field, then address."""

    @abstractmethod
    def insert_identifiers(
        self, principal_id: str, identifiers: Sequence[CommunicationIdentifierRecord]
    ) -> int:
        """Add technical identifiers; a present one is kept. Returns how many were new."""

    @abstractmethod
    def list_identifiers(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationIdentifierRecord, ...]:
        """Every identifier of one message, ordered by version, kind, then value."""

    @abstractmethod
    def insert_quarantine(
        self, principal_id: str, quarantine: CommunicationQuarantineRecord
    ) -> None:
        """Record one quarantined record ordinal with its reason codes."""

    @abstractmethod
    def list_observations(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationObservationRecord, ...]:
        """Every observation of every item of one message, with its participants JSON.

        Ordered by snapshot id, then record ordinal. This is the read-time
        provenance of the canonical participants (ruling M7).
        """

    @abstractmethod
    def tally_snapshot(self, principal_id: str, snapshot_id: str) -> CommunicationSnapshotTally:
        """How many observation and quarantine rows one snapshot left."""

    @abstractmethod
    def list_rederive_due(
        self,
        principal_id: str,
        *,
        search_text_version: str,
        identifiers_version: str,
        ingest_source_id: str | None = None,
        limit: int,
    ) -> tuple[CommunicationRederiveDueRecord, ...]:
        """The first `limit` messages a rederive must visit, by `message_id` (WP4 ruling D2).

        Only the grouping columns are read (WP4-R1 F7): each group re-reads its
        messages whole, `FOR UPDATE`, in its own transaction.

        Due: `search_text_version` differs from the given one, `identifiers_version`
        is distinct from the given one, or `source_unavailable` is set. With
        `ingest_source_id`, only messages whose text pointer names a snapshot of
        that source.
        """

    @abstractmethod
    def count_rederive_due(
        self,
        principal_id: str,
        *,
        search_text_version: str,
        identifiers_version: str,
        ingest_source_id: str | None = None,
    ) -> int:
        """How many messages `list_rederive_due` would answer with no limit."""

    # --- the WP-MS1 signals (D0 sections 3 and 4) ----------------------------------

    @abstractmethod
    def insert_observation_signals(
        self, principal_id: str, rows: Sequence[CommunicationObservationSignalsRecord]
    ) -> int:
        """Record observations' signals (append-only, one row per observation); the count."""

    @abstractmethod
    def insert_signal_pass(
        self, principal_id: str, signal_pass: CommunicationSignalPassRecord
    ) -> None:
        """Record that a snapshot's signals were written (one per snapshot and version)."""

    @abstractmethod
    def has_signal_pass(self, principal_id: str, snapshot_id: str, signals_version: str) -> bool:
        """Whether the snapshot has a pass row for `signals_version`."""

    @abstractmethod
    def list_signal_pass_due(
        self,
        principal_id: str,
        *,
        signals_version: str,
        ingest_source_id: str | None = None,
        limit: int,
    ) -> tuple[str, ...]:
        """The first `limit` ingested communications snapshots with no pass row, by id.

        Only snapshots of `communications_evidence_v2` sources (optionally of
        one source) whose status is `ingested`; ordered by `snapshot_id`.
        """

    @abstractmethod
    def count_signal_pass_due(
        self, principal_id: str, *, signals_version: str, ingest_source_id: str | None = None
    ) -> int:
        """How many snapshots `list_signal_pass_due` would answer with no limit."""

    @abstractmethod
    def list_snapshot_observations(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[CommunicationObservationRecord, ...]:
        """Every observation one snapshot left, by record ordinal."""

    @abstractmethod
    def list_observation_signals(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[CommunicationObservationSignalsRecord, ...]:
        """The signal rows of one snapshot's observations, by observation id."""

    @abstractmethod
    def list_snapshot_message_keys(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[tuple[str, str | None], ...]:
        """`(message_id, conversation_id)` of every message one snapshot observed, by id."""

    # --- the WP-MS2 status projection (D0 sections 3 and 4) ---------------------------

    @abstractmethod
    def list_status_facts(
        self,
        principal_id: str,
        *,
        conversation_ids: Sequence[str] = (),
        message_ids: Sequence[str] = (),
    ) -> tuple[CommunicationStatusFactsRecord, ...]:
        """The facts of the messages of `conversation_ids` and of `message_ids`, by id."""

    @abstractmethod
    def list_status_signals(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationStatusSignalRecord, ...]:
        """Every signal row of the messages' observations, with its ordering facts."""

    @abstractmethod
    def list_messages_linking_to(self, principal_id: str, tokens: Sequence[str]) -> tuple[str, ...]:
        """Messages whose signals' `in_reply_to` or `references` name a token (Q11), by id.

        A token is a Message-ID without its `<...>`; both spellings match.
        """

    @abstractmethod
    def list_message_keys_by_message_id(
        self, principal_id: str, tokens: Sequence[str]
    ) -> tuple[tuple[str, str | None], ...]:
        """`(message_id, conversation_id)` of the messages a token names (either spelling)."""

    @abstractmethod
    def list_message_statuses(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationMessageStatusRecord, ...]:
        """The stored status rows of `message_ids` (absent ones omitted)."""

    @abstractmethod
    def list_conversation_statuses(
        self, principal_id: str, conversation_ids: Sequence[str]
    ) -> tuple[CommunicationConversationStatusRecord, ...]:
        """The stored conversation rows of `conversation_ids` (absent ones omitted)."""

    @abstractmethod
    def upsert_message_statuses(
        self, principal_id: str, rows: Sequence[CommunicationMessageStatusRecord]
    ) -> int:
        """Insert or replace the projection of each row (never its keys); the count."""

    @abstractmethod
    def upsert_conversation_statuses(
        self, principal_id: str, rows: Sequence[CommunicationConversationStatusRecord]
    ) -> int:
        """Insert or replace the projection of each row (never its keys); the count."""

    @abstractmethod
    def get_status_state(self, principal_id: str) -> CommunicationStatusStateRecord | None:
        """The Principal's status state row, or `None` before the first recompute."""

    @abstractmethod
    def put_status_state(self, principal_id: str, state: CommunicationStatusStateRecord) -> None:
        """Insert or replace the Principal's status state row."""

    @abstractmethod
    def list_status_due(
        self,
        principal_id: str,
        *,
        rule_version: str,
        self_fingerprint: str,
        every: bool = False,
        after: str | None = None,
        limit: int,
    ) -> tuple[tuple[str | None, str | None], ...]:
        """The first `limit` status keys due, after `after`, by key (`COLLATE "C"`).

        A key is `(conversation_id, None)`, or `(None, message_id)` for a message
        without a conversation; it sorts by whichever is set. Due: a message
        with no status row, or one whose `rule_version` or `self_fingerprint`
        differs. `every` lists every key (`restatus --verify`).
        """

    @abstractmethod
    def count_status_due(
        self, principal_id: str, *, rule_version: str, self_fingerprint: str, every: bool = False
    ) -> int:
        """How many distinct keys `list_status_due` (with `every`) would answer with no limit."""

    @abstractmethod
    def status_summary(
        self,
        principal_id: str,
        *,
        rule_version: str,
        finals_of: Collection[str] = (),
        automated_senders: Sequence[str] = (),
    ) -> CommunicationStatusSummary:
        """The state row and the messages lacking a current row, in one statement.

        WP-MCS: with `finals_of`, also the final conversation status of each of
        those messages (the search status filter's stage-B expression, under
        `automated_senders`), in the same statement, evaluated only after a
        full pass (WP-MCS C1, F-2).
        """

    @abstractmethod
    def list_status_views(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationStatusViewRecord, ...]:
        """One statement: the rows of `message_ids` and what their conversations' stage B reads.

        For each of the messages' conversations, also every waiting member and
        the latest member, each with its conversation row.
        """

    # --- the WP-MS3 overrides (D0 sections 3 and 6) -----------------------------------

    @abstractmethod
    def lock_status_writers(self, principal_id: str, *, timeout_ms: int | None = None) -> bool:
        """Serialize this Principal's mail status projection writers (WP-MS3 C1, ruling I-2).

        A transaction-scoped advisory lock on a key derived from the Principal,
        held to the end of the caller's transaction. Every transaction that
        recomputes or writes status rows takes it before it reads a tip or a
        fact: the ingest's snapshot apply, the signals and text rederive, each
        restatus and verify batch (and the sweep), and the override write.

        **The one acquisition order.** The poll's session lock
        (`COMMS_INGEST_LOCK_KEY`, on its own connection, before any of these
        transactions opens), then this lock, then any row lock. No holder of this
        lock waits for the session lock, and the statements a transaction runs
        before it (the ingest lifecycle's snapshot and path rows) lock no row
        another holder needs, so the order admits no cycle.

        `timeout_ms` bounds the wait (`SET LOCAL lock_timeout`, for the rest of
        the transaction): `False` when it expires, and the caller's transaction
        is then aborted and must be rolled back. `None` waits without a bound
        and always answers `True`.
        """

    @abstractmethod
    def find_status_target(
        self,
        principal_id: str,
        *,
        message_id: str | None = None,
        conversation_id: str | None = None,
    ) -> tuple[str, str | None] | None:
        """`(message_id, conversation_id)` of the named message, or of the lowest-id
        message of the named conversation; `None` when the Principal has none."""

    @abstractmethod
    def list_status_override_tips(
        self,
        principal_id: str,
        *,
        message_ids: Sequence[str] = (),
        conversation_ids: Sequence[str] = (),
    ) -> tuple[CommunicationStatusOverrideEventRecord, ...]:
        """The chain tip (the event with no successor) of each named target that has one."""

    @abstractmethod
    def get_status_override_by_key(
        self, principal_id: str, idempotency_key: str
    ) -> CommunicationStatusOverrideEventRecord | None:
        """The event recorded under `idempotency_key`, if any."""

    @abstractmethod
    def append_status_override_event(
        self, principal_id: str, event: CommunicationStatusOverrideEventRecord
    ) -> bool:
        """Append `event`; `False` when a uniqueness arbitration refused it.

        The idempotency key, the one-successor unique or the one-head unique
        (a concurrent writer won the compare-and-swap) -- the caller reads the
        key again to tell them apart. Nothing else is written either way.
        """

    # --- the WP4 reads (contract sections 13, 14 and 16; WP4-S4) -------------------

    @abstractmethod
    def search_query_shape(self, query: str) -> CommunicationSearchQueryShape:
        """How many nodes `websearch_to_tsquery` keeps for `query` under each configuration."""

    @abstractmethod
    def search_messages(
        self, principal_id: str, query: CommunicationSearchQuery
    ) -> tuple[CommunicationSearchRow, ...]:
        """One page of the section 14 order, after `query.after`, at most `query.limit` rows.

        Collapse (when asked) keeps the best-ranked message of each
        conversation, and the keyset is applied after it.
        """

    @abstractmethod
    def list_message_lanes(
        self, principal_id: str, message_ids: Sequence[str], *, only: Sequence[str] | None = None
    ) -> Mapping[str, tuple[tuple[str, str], ...]]:
        """Per message, its distinct observed `(folder_role, lane_verification)`, sorted.

        With `only`, the observations of those snapshots alone.
        """

    @abstractmethod
    def list_text_known(
        self, principal_id: str, message_ids: Sequence[str], snapshot_ids: Sequence[str]
    ) -> frozenset[str]:
        """Those of the messages whose stored text one of these snapshots proves.

        The text comes from one of them, or one of them carried the same body and the same
        unique body by digest, cut or not cut alike. A text the producer derived is proven
        by its own snapshot only: no digest of it is stored.
        """

    @abstractmethod
    def text_snapshots(self, principal_id: str, message_ids: Sequence[str]) -> Mapping[str, str]:
        """The snapshot each message's stored text comes from, without the message itself."""

    @abstractmethod
    def count_text_replaced(
        self,
        principal_id: str,
        snapshot_ids: Sequence[str],
        *,
        from_utc: datetime | None,
        to_utc: datetime | None,
    ) -> int:
        """Messages of the range first stored by one of these snapshots, whose text none proves.

        An earlier text existed and is no longer held (`list_text_known`; `to_utc` is
        inclusive of its whole second).
        """

    @abstractmethod
    def list_open_provider_ids(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> Mapping[str, str]:
        """Per message, the provider id of the item to open (WP-OPENURL), in one statement.

        The message's own visible items (the fixture-retirement anti-join
        applied); of them, the one whose latest observation's snapshot was
        first seen last, ties broken by the lowest `item_id` (binary order).
        A message with no observed item is absent.
        """

    @abstractmethod
    def list_messages(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationMessageRecord, ...]:
        """The Principal's messages among `message_ids` (any order; absent ids are omitted)."""

    @abstractmethod
    def list_conversation_page(
        self,
        principal_id: str,
        conversation_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[CommunicationMessageRecord, ...]:
        """A conversation's messages by `(message_time, message_id COLLATE "C")` ascending."""

    @abstractmethod
    def count_identifier_version_pending(self, principal_id: str, version: str) -> int:
        """How many messages' `identifiers_version` is distinct from `version`."""

    @abstractmethod
    def list_search_text_versions(self, principal_id: str) -> tuple[str, ...]:
        """The distinct stored `search_text_version` values, sorted."""

    # --- the Meeting context reads (WP5 design sections 3.8-3.11; WP5-S3) ----------

    @abstractmethod
    def context_self_addresses(
        self, principal_id: str, *, limit: int
    ) -> CommunicationSelfAddresses:
        """The owner's addresses under `self_from_sent_lane_v3`, at most `limit` (one statement)."""

    @abstractmethod
    def bridge_participant_addresses(
        self, principal_id: str, *, pattern: str, limit: int
    ) -> tuple[str, ...]:
        """The distinct participant addresses matching `pattern`, sorted, at most `limit`.

        The C9 bridge (ruling D11; WP5-R1 F-4): `pattern` is
        `domain.communications.addresses.bridge_pattern()`, a regular-expression
        bracket expression of the code points whose casefold differs from them,
        so only an address that needs a bridge is read; sorted by code point.
        The caller passes it, so persistence never imports the communications
        slice (`test_communications_source_scope`).
        """

    @abstractmethod
    def title_term_frequencies(
        self, principal_id: str, terms: Sequence[str]
    ) -> TitleTermFrequencies:
        """WP-RANK: each term's document frequency and the visible total, in one statement.

        Over the Principal's visible messages (the fixture-retirement
        partition), each term matched exactly as the candidate statement
        matches a title term: its stored `english` document against the
        term's quoted `english` query.
        """

    @abstractmethod
    def context_candidates(
        self, principal_id: str, query: MeetingContextCandidateQuery
    ) -> tuple[MeetingContextCandidateRow, ...]:
        """Every Meeting's returned messages in one statement, by ordinal, then the D5 order.

        A Meeting's candidates are the union of its participant, identifier,
        project-number and title-term matches inside its window, one row per
        message; collapsed by conversation to the best by the
        `meeting_context_rank_v2` total order (automated last, then tier,
        overlap descending, rank descending, time descending, id descending);
        at most `query.limit` per Meeting. WP-CTXPAGE: with `query.after`, only
        the representatives strictly after that key (a seek, after the collapse,
        over the same candidate set; `matched_total` and `matched_message_ids`
        still cover the whole set, the latter on the page's first row). With
        `query.seen_by`, only messages first seen by then are candidates.
        """

    @abstractmethod
    def list_message_identifiers(
        self, principal_id: str, message_ids: Sequence[str], *, kind: str, version: str
    ) -> Mapping[str, tuple[str, ...]]:
        """Per message, its values of one identifier kind under one version, sorted."""


# --- Communications intelligence WP3b: meeting sync staging and reconciliation
# (Manager rulings D1, D3, D4, D5, D10; the WP3b revision on `52a829ef718a`).
#
# Plain records over five tables. `meeting_sync_publications` and
# `meeting_sync_events` stage an ingested `meeting_sync_v1` snapshot (D1:
# stage-then-apply); a publication is applied, or skipped, exactly once.
# `meeting_provider_review_marks`, `meeting_provider_reconciliation_passes` and
# `meeting_provider_key_tombstones` are append-only: a Meeting explicitly marked
# as having no provider event (D3), the one-way reconciliation latch (D4) and
# the per-key unbind tombstone (D5). The Principal is a parameter on every
# method, never a record field.


class MeetingSyncApplyOutcome(StrEnum):
    """What applying one staged publication did (Manager ruling D8)."""

    APPLIED = "applied"
    #: Older than the newest publication already applied for its source.
    SKIPPED_STALE = "skipped_stale"
    #: The same `generated_at_utc` as an applied publication of its source,
    #: with different bytes.
    SKIPPED_ORDERING_CONFLICT = "skipped_ordering_conflict"


@dataclass(frozen=True, slots=True)
class MeetingSyncPublicationRecord:
    """One staged `meeting_sync_v1` snapshot: its stamp, coverage and tallies.

    The coverage is all-or-none (`coverage_calendar_refs is None` exactly when
    the publication declared none, D7). `applied_at`, `apply_outcome` and
    `apply_counts` are set together, once, from `None`.
    """

    snapshot_id: str
    ingest_source_id: str
    generated_at_utc: datetime
    record_count: int
    accepted_count: int
    quarantined_count: int
    staged_at: datetime
    coverage_start_utc: datetime | None = None
    coverage_end_utc: datetime | None = None
    coverage_calendar_refs: tuple[str, ...] | None = None
    applied_at: datetime | None = None
    apply_outcome: MeetingSyncApplyOutcome | None = None
    #: Code-count JSON: names to non-negative integers, never content.
    apply_counts: Mapping[str, int] | None = None


@dataclass(frozen=True, slots=True)
class MeetingSyncEventRecord:
    """One staged accepted event record: its key and the provider-owned fields (D2).

    No attendee and no body or description is staged.
    """

    event_id: str
    snapshot_id: str
    record_ordinal: int
    calendar_ref: str
    ical_uid: str
    series_ical_uid: str | None
    occurrence_original_start_utc: datetime | None
    start_utc: datetime
    end_utc: datetime
    timezone_name: str
    status: EventStatus
    title: str
    location_text: str | None
    virtual_meeting_url: str | None
    provider_event_id: str | None
    provider_event_id_format: ProviderEventIdFormat
    staged_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingProviderReviewMarkRecord:
    """A Meeting the Principal marked as having no provider event (D3). Append-only."""

    meeting_id: str
    marked_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingProviderReconciliationPassRecord:
    """The Principal's one-way reconciliation latch (D4). Recorded once, never changed."""

    completed_at: datetime
    reviewed_meetings: int
    #: The correlation identifier of the `meetings.provider.reconcile` call
    #: that completed the pass (its audit row).
    reconcile_correlation_id: str


@dataclass(frozen=True, slots=True)
class MeetingProviderKeyTombstoneRecord:
    """The provider key of a binding the unbind deleted (D5). Append-only.

    `binding_id` is the deleted binding's own identifier; the key columns are a
    copy of its identity. A sync skips a key that has a tombstone and no
    binding; a later bind supersedes the tombstone, which stays.
    """

    binding_id: str
    meeting_id: str
    calendar_ref: str
    ical_uid: str
    occurrence_original_start_utc: datetime | None
    series_ical_uid: str | None
    unbound_at: datetime
    meeting_history_id: str


@dataclass(frozen=True, slots=True)
class UnreviewedMeetingRecord:
    """One in-scope Meeting with neither a binding nor a review mark (WP3b-S4, D3).

    Exactly the fields `meetings.provider.review` answers: no description,
    attendee, note, prep, link or location.
    """

    meeting_id: str
    version: int
    title: str
    start_at: datetime
    end_at: datetime | None
    timezone_name: str
    meeting_series_id: str | None
    status: MeetingStatus


@dataclass(frozen=True, slots=True)
class MeetingReviewScopeCounts:
    """The reconciliation pass's two counts over the in-scope Meetings (D3)."""

    #: In scope: not cancelled, `start_at >= since`.
    in_scope: int
    #: In scope with neither a binding nor a review mark.
    unreviewed: int


@dataclass(frozen=True, slots=True)
class StagedProviderEvent:
    """One staged event whose provider key has no binding (WP3b-S4 review).

    `suppressed` is whether the key has an unbind tombstone (D5): the sync
    skips it, and the review lists it so the Principal can still bind it.
    """

    event: MeetingSyncEventRecord
    suppressed: bool

    @property
    def review_order(self) -> tuple[datetime, str, str, bool, datetime, str]:
        """The review's deterministic order: start, then key, then the staged id.

        A series master (no original start) sorts before its occurrences.
        """
        event = self.event
        original = event.occurrence_original_start_utc
        return (
            event.start_utc,
            event.calendar_ref,
            event.ical_uid,
            original is not None,
            event.start_utc if original is None else original,
            event.event_id,
        )


class MeetingSyncRepository(ABC):
    """The WP3b meeting sync staging and reconciliation tables, inside one transaction.

    Every method takes the authenticated Principal's capture-plane identifier
    and reaches the partition through `principal_scope`. Nothing here commits.
    A write the guards refuse (a second apply, any change to an append-only
    row) raises the database error rather than being absorbed.
    """

    # --- staging -------------------------------------------------------------

    @abstractmethod
    def insert_publication(
        self, principal_id: str, publication: MeetingSyncPublicationRecord
    ) -> None:
        """Stage one publication (normally unapplied)."""

    @abstractmethod
    def get_publication(
        self, principal_id: str, snapshot_id: str
    ) -> MeetingSyncPublicationRecord | None:
        """One staged publication, or `None`."""

    @abstractmethod
    def list_publications(
        self, principal_id: str, ingest_source_id: str, *, unapplied_only: bool = False
    ) -> tuple[MeetingSyncPublicationRecord, ...]:
        """The source's staged publications in apply order (D8).

        Ordered by `generated_at_utc`, then the snapshot's `file_sha256`, then
        the snapshot id.
        """

    @abstractmethod
    def complete_publication(
        self,
        principal_id: str,
        snapshot_id: str,
        *,
        applied_at: datetime,
        apply_outcome: MeetingSyncApplyOutcome,
        apply_counts: Mapping[str, int],
    ) -> None:
        """Record what applying the publication did, once.

        `RepositoryFailureError` when no such publication exists; the trigger
        refuses a second completion.
        """

    @abstractmethod
    def insert_events(self, principal_id: str, events: Sequence[MeetingSyncEventRecord]) -> None:
        """Stage the accepted event records of one publication."""

    @abstractmethod
    def list_events(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[MeetingSyncEventRecord, ...]:
        """Every staged event of one publication, ordered by record ordinal."""

    @abstractmethod
    def get_event(self, principal_id: str, event_id: str) -> MeetingSyncEventRecord | None:
        """One staged event by its opaque reference (`msevt_`), or `None`."""

    @abstractmethod
    def list_staging_sources(self, principal_id: str) -> tuple[str, ...]:
        """Every ingest source id with a staged publication, sorted (WP3b-S4 review)."""

    @abstractmethod
    def list_unbound_events(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[StagedProviderEvent, ...]:
        """The publication's staged events whose key no binding names (WP3b-S4).

        Ordered `(calendar_ref, ical_uid, occurrence_original_start_utc NULLS
        FIRST, record_ordinal)`; each says whether its key is tombstoned.
        Nonlocking.
        """

    # --- the reconciliation pass (WP3b-S4) -----------------------------------

    @abstractmethod
    def savepoint(self) -> AbstractContextManager[None]:
        """Run a block under a SAVEPOINT of this unit of work's transaction.

        A block that raises rolls back only its own writes -- on every plane of
        the transaction -- and the exception propagates; one that ends normally
        releases the savepoint. `meetings.provider.reconcile` runs each item in
        one, so a refused item never affects the others. The unit of work's
        Record Event buffer is not rows: the caller truncates it back to its
        count at the savepoint (`RecordEventStager.truncate`).
        """

    @abstractmethod
    def list_unreviewed_meetings(
        self,
        principal_id: str,
        *,
        since: datetime,
        after_meeting_id: str | None,
        limit: int,
    ) -> tuple[UnreviewedMeetingRecord, ...]:
        """One keyset page of in-scope Meetings with no binding and no mark (D3).

        In scope: not cancelled and `start_at >= since`. Ordered by
        `(start_at, meeting_id)`, strictly after the anchor Meeting's position
        when `after_meeting_id` is given. Raises `MeetingCursorError` when the
        anchor names no Meeting of this Principal. Nonlocking.
        """

    @abstractmethod
    def count_review_scope(self, principal_id: str, *, since: datetime) -> MeetingReviewScopeCounts:
        """How many Meetings are in scope, and how many of them are unreviewed (D3)."""

    # --- review marks --------------------------------------------------------

    @abstractmethod
    def insert_review_mark(self, principal_id: str, mark: MeetingProviderReviewMarkRecord) -> bool:
        """Mark one Meeting as having no provider event; idempotent by Meeting.

        Returns whether a new mark was written (`False`: already marked, the
        existing mark is kept unchanged).
        """

    @abstractmethod
    def get_review_mark(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderReviewMarkRecord | None:
        """The mark of one Meeting, or `None`."""

    @abstractmethod
    def list_review_marks(self, principal_id: str) -> tuple[MeetingProviderReviewMarkRecord, ...]:
        """Every mark of the Principal, ordered by Meeting id."""

    # --- the reconciliation latch --------------------------------------------

    @abstractmethod
    def insert_reconciliation_pass(
        self, principal_id: str, completed: MeetingProviderReconciliationPassRecord
    ) -> None:
        """Record the Principal's latch, once; a second insert is a unique violation."""

    @abstractmethod
    def get_reconciliation_pass(
        self, principal_id: str
    ) -> MeetingProviderReconciliationPassRecord | None:
        """The Principal's latch, or `None` while the pass is pending."""

    # --- key tombstones ------------------------------------------------------

    @abstractmethod
    def insert_key_tombstone(
        self, principal_id: str, tombstone: MeetingProviderKeyTombstoneRecord
    ) -> None:
        """Record the provider key of a binding the unbind deleted."""

    @abstractmethod
    def list_key_tombstones(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        occurrence_original_start_utc: datetime | None,
    ) -> tuple[MeetingProviderKeyTombstoneRecord, ...]:
        """Every tombstone of one provider key, ordered by `unbound_at`, then binding id.

        `occurrence_original_start_utc is None` names the single-meeting key.
        """


# --- Project reports WP3P-S3: raw exports, derivations and bindings (revision
# `0d4e247d03cb`; Manager rulings D1, D2, D6, D10, D11).
#
# Plain records over the twelve tables. The Principal is a parameter on every
# method, the authenticated partition, never a record field. Closed vocabularies
# travel as the project-reports domain's `StrEnum` members, except the CSV
# record terminator, which belongs to the reader and travels as its value
# (`cr`, `crlf`, `lf`, `none`).


#: `NUMERIC(20,4)`: at most 4 decimals and 16 integer digits.
_PROJECT_REPORT_AMOUNT_INTEGER_DIGITS: Final = 16
_PROJECT_REPORT_AMOUNT_QUANTUM: Final = Decimal("0.0001")


def _require_storable_amount(value: object) -> None:
    """Refuse an amount `NUMERIC(20,4)` would round or overflow (WP3P-F1 S3).

    The column silently rounds a fifth decimal (`1.23456` is stored as
    `1.2346`), and no CHECK can see the value before that rounding, so the
    record is the guard. `None` passes. The message names the rule, never the
    value: amounts are source evidence.
    """
    if value is None:
        return
    if type(value) is not Decimal:
        raise TypeError("a project-report amount is a Decimal")
    if not value.is_finite():
        raise ValueError("a project-report amount is finite")
    if not value.is_zero() and value.adjusted() >= _PROJECT_REPORT_AMOUNT_INTEGER_DIGITS:
        raise ValueError("a project-report amount has at most 16 integer digits")
    # The exact rule, not the exponent: `1.50000` and `0E-10` are storable as
    # they are (trailing zeros), `1.23456` is not. The integer bound runs first,
    # so the quantized coefficient never exceeds the context's precision.
    if value != value.quantize(_PROJECT_REPORT_AMOUNT_QUANTUM):
        raise ValueError("a project-report amount has at most 4 decimals")


@dataclass(frozen=True, slots=True)
class ProjectReportBindingRevisionRecord:
    """One append-only revision of one folder's binding to one Project (D6)."""

    binding_revision_id: str
    ingest_source_id: str
    project_id: str
    declared_project_number: str
    state: report_model.BindingState
    currency: str
    recorded_at: datetime
    change_set_sha256: str
    reason_code: report_model.BindingReason
    supersedes_revision_id: str | None = None
    recorded_by: str = INGEST_ADMITTED_BY_OPERATOR_CLI


@dataclass(frozen=True, slots=True)
class ProjectReportFilterDeclarationRecord:
    binding_revision_id: str
    slug_label: str
    description: str
    declared_at: datetime


@dataclass(frozen=True, slots=True)
class ProjectReportBindingRecord:
    """The binding pointer of one source: always equal to the revision it names."""

    ingest_source_id: str
    binding_revision_id: str
    project_id: str
    state: report_model.BindingState


@dataclass(frozen=True, slots=True)
class ProjectReportRowRecord:
    """One Layer A raw data row (`row_ordinal` from 1)."""

    row_ordinal: int
    raw_record: str
    #: `cr`, `crlf`, `lf` or `none` (only the last record of a file).
    terminator: str
    cells: tuple[str, ...]
    width_matches: bool


@dataclass(frozen=True, slots=True)
class ProjectReportSnapshotRecord:
    """The Layer A head of one lifecycle snapshot (D1)."""

    snapshot_id: str
    ingest_source_id: str
    file_sha256: str
    bom_present: bool
    header_raw_record: str
    header_terminator: str
    header_cells: tuple[str, ...]
    header_signature: str
    signature_version: str
    reader_version: str
    data_row_count: int
    embedded_line_break_count: int
    reconstruction_sha256: str


@dataclass(frozen=True, slots=True)
class ProjectReportDerivationRecord:
    """One append-only derivation of one snapshot under one adapter and binding revision."""

    derivation_id: str
    snapshot_id: str
    ingest_source_id: str
    binding_revision_id: str
    project_id: str
    state: report_model.DerivationState
    identity_version: str
    status_map_version: str
    #: Role name (or `unclassified`) to a non-negative count, never content.
    role_counts: Mapping[str, int]
    trigger: report_model.DerivationTrigger
    derived_at: datetime
    quarantine_reason: report_model.QuarantineReason | None = None
    record_family: report_model.RecordFamily | None = None
    family_view: report_model.FamilyView | None = None
    adapter_version: str | None = None
    completeness_class: report_model.CompletenessClass | None = None
    #: Outcome counts by unit, never content; `None` exactly when quarantined.
    reconciliation: Mapping[str, object] | None = None
    supersedes_derivation_id: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectReportRowRoleRecord:
    derivation_id: str
    row_ordinal: int
    snapshot_id: str
    row_role: report_model.RowRole
    #: `[level, key, header_ordinal]` steps, outermost first.
    group_path: tuple[tuple[int, str, int], ...] = ()
    row_reason: report_model.RowReason | None = None
    group_level: int | None = None
    group_key: str | None = None
    parent_header_ordinal: int | None = None


@dataclass(frozen=True, slots=True)
class ProjectReportRecordEntry:
    """One family-local record identity (`project_report_records`)."""

    record_id: str
    project_id: str
    record_family: report_model.RecordFamily
    identity_key: str
    identity_version: str
    identity_basis: report_model.IdentityBasis
    created_by_derivation_id: str


@dataclass(frozen=True, slots=True)
class ProjectReportLineValueRecord:
    """One typed cell: the raw text always, and the value of its kind or none."""

    field_key: str
    value_kind: report_model.ValueKind
    raw_text: str
    value: Decimal | date | bool | str | None = None
    value_reason: report_model.RowReason | None = None

    def __post_init__(self) -> None:
        if isinstance(self.value, Decimal):
            _require_storable_amount(self.value)


@dataclass(frozen=True, slots=True)
class ProjectReportLineRecord:
    """One Layer B line: one detail row of a derivation (D2)."""

    derivation_id: str
    row_ordinal: int
    project_id: str
    record_family: report_model.RecordFamily
    family_view: report_model.FamilyView
    line_kind: report_model.LineKind
    identity_state: report_model.IdentityState
    observation_state: report_model.ObservationState
    record_id: str | None = None
    identity_reason: report_model.RowReason | None = None
    degraded_reasons: tuple[report_model.RowReason, ...] = ()
    status_raw: str | None = None
    status_class: report_model.StatusClass | None = None
    identifier_prefix: str | None = None
    identifier_numeric_suffix: int | None = None
    values: tuple[ProjectReportLineValueRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class ProjectReportStatedTotalRecord:
    derivation_id: str
    row_ordinal: int
    column_index: int
    row_role: report_model.RowRole
    scope: report_model.TotalScope
    field_key: str
    raw_text: str
    additivity: report_model.Additivity
    outcome: report_model.ReconciliationOutcome
    group_level: int | None = None
    group_key: str | None = None
    value: Decimal | None = None
    computed_value: Decimal | None = None

    def __post_init__(self) -> None:
        _require_storable_amount(self.value)
        _require_storable_amount(self.computed_value)


@dataclass(frozen=True, slots=True)
class ProjectReportCrossCheckRecord:
    check_kind: str
    left_derivation_id: str
    right_derivation_id: str
    project_id: str
    outcome: report_model.ReconciliationOutcome
    checked_at: datetime
    date_label: str | None = None
    left_value: Decimal | None = None
    right_value: Decimal | None = None

    def __post_init__(self) -> None:
        _require_storable_amount(self.left_value)
        _require_storable_amount(self.right_value)


class ProjectReportsWriteRefusedError(PortError):
    """A project-report write the database refused (WP3P-F1 S2).

    Carries only the SQLSTATE and the refusing constraint's (or guard
    trigger's) name, never the statement, its parameters or the driver's text:
    a refused row's message would otherwise quote raw export cells ("Failing
    row contains ..."). Raised with no cause and no context, so nothing on its
    chain holds them either.
    """

    def __init__(self, sqlstate: str | None, constraint: str | None) -> None:
        super().__init__(f"project-report write refused: {sqlstate} {constraint}")
        self.sqlstate = sqlstate
        self.constraint = constraint


class ProjectReportsRepository(ABC):
    """The WP3P project-report tables, inside one transaction.

    Every method takes the authenticated Principal's capture-plane identifier
    and reaches the partition through `principal_scope`. Nothing here commits.
    A write the guards refuse (any change to an append-only row, a pointer moved
    anywhere but to its superseding revision, a second active binding for a
    Project, a supersedes cycle) is not absorbed: it raises
    `ProjectReportsWriteRefusedError` (a deadlock or serialization victim,
    `TransactionConflictError`), with no driver text. Every list is ordered, so
    a caller never depends on arrival order.
    """

    # --- bindings ---------------------------------------------------------------

    @abstractmethod
    def insert_binding_revision(
        self, principal_id: str, revision: ProjectReportBindingRevisionRecord
    ) -> None:
        """Record one binding revision."""

    @abstractmethod
    def get_binding_revision(
        self, principal_id: str, binding_revision_id: str
    ) -> ProjectReportBindingRevisionRecord | None:
        """One revision, or `None`."""

    @abstractmethod
    def list_binding_revisions(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[ProjectReportBindingRevisionRecord, ...]:
        """Every revision of one source, ordered by `recorded_at`, then id."""

    @abstractmethod
    def insert_filter_declarations(
        self, principal_id: str, declarations: Sequence[ProjectReportFilterDeclarationRecord]
    ) -> None:
        """Record the filter declarations of one or more revisions."""

    @abstractmethod
    def list_filter_declarations(
        self, principal_id: str, binding_revision_id: str
    ) -> tuple[ProjectReportFilterDeclarationRecord, ...]:
        """Every declaration of one revision, ordered by slug label."""

    @abstractmethod
    def insert_binding(self, principal_id: str, binding: ProjectReportBindingRecord) -> None:
        """Create a source's binding pointer (its first revision)."""

    @abstractmethod
    def move_binding(self, principal_id: str, binding: ProjectReportBindingRecord) -> None:
        """Point a source's binding at the revision superseding its current one.

        `RepositoryFailureError` when the source has no pointer; the trigger
        refuses any other move.
        """

    @abstractmethod
    def get_binding(
        self, principal_id: str, ingest_source_id: str
    ) -> ProjectReportBindingRecord | None:
        """One source's binding pointer, or `None` (the source is unbound)."""

    @abstractmethod
    def list_bindings(
        self, principal_id: str, *, active_only: bool = False
    ) -> tuple[ProjectReportBindingRecord, ...]:
        """Every binding pointer, ordered by `ingest_source_id`."""

    # --- Layer A ----------------------------------------------------------------

    @abstractmethod
    def insert_snapshot(
        self,
        principal_id: str,
        snapshot: ProjectReportSnapshotRecord,
        rows: Sequence[ProjectReportRowRecord],
    ) -> None:
        """Record one snapshot's Layer A head and every raw row."""

    @abstractmethod
    def get_snapshot(
        self, principal_id: str, snapshot_id: str
    ) -> ProjectReportSnapshotRecord | None:
        """One Layer A head, or `None`."""

    @abstractmethod
    def list_rows(self, principal_id: str, snapshot_id: str) -> tuple[ProjectReportRowRecord, ...]:
        """Every raw row of one snapshot, ordered by `row_ordinal`."""

    # --- derivations ------------------------------------------------------------

    @abstractmethod
    def insert_derivation(
        self,
        principal_id: str,
        derivation: ProjectReportDerivationRecord,
        *,
        row_roles: Sequence[ProjectReportRowRoleRecord] = (),
        lines: Sequence[ProjectReportLineRecord] = (),
        stated_totals: Sequence[ProjectReportStatedTotalRecord] = (),
    ) -> None:
        """Record one derivation with its row roles, lines (and their values) and totals.

        A quarantined derivation passes none of the three. Every line naming a
        record must name one `get_or_create_record` returned in this transaction.
        """

    @abstractmethod
    def insert_derivation_rows(
        self,
        principal_id: str,
        derivation_id: str,
        *,
        row_roles: Sequence[ProjectReportRowRoleRecord] = (),
        lines: Sequence[ProjectReportLineRecord] = (),
        stated_totals: Sequence[ProjectReportStatedTotalRecord] = (),
    ) -> None:
        """Record the row roles, lines and totals of a derivation inserted bare (WP3P-S5).

        A record identity names the derivation that created it
        (`created_by_derivation_id`, a non-deferred foreign key), so a
        derivation whose lines create records is written in three steps in one
        transaction: `insert_derivation` with no rows, then
        `get_or_create_record` per identity, then this call. Every row names
        `derivation_id`; a row naming another refuses `ValueError` before any
        write.
        """

    @abstractmethod
    def get_derivation(
        self, principal_id: str, derivation_id: str
    ) -> ProjectReportDerivationRecord | None:
        """One derivation, current or superseded, or `None`."""

    @abstractmethod
    def current_derivation(
        self, principal_id: str, snapshot_id: str
    ) -> ProjectReportDerivationRecord | None:
        """The snapshot's current derivation (the one nothing supersedes), or `None`."""

    @abstractmethod
    def list_current_derivations(
        self,
        principal_id: str,
        *,
        ingest_source_id: str | None = None,
        state: report_model.DerivationState | None = None,
    ) -> tuple[ProjectReportDerivationRecord, ...]:
        """Every current derivation, read through `project_report_current_derivations`.

        Ordered by `snapshot_id`; a superseded derivation is never returned.
        """

    @abstractmethod
    def list_row_roles(
        self, principal_id: str, derivation_id: str
    ) -> tuple[ProjectReportRowRoleRecord, ...]:
        """Every row role of one derivation, ordered by `row_ordinal`."""

    @abstractmethod
    def list_lines(
        self, principal_id: str, derivation_id: str
    ) -> tuple[ProjectReportLineRecord, ...]:
        """Every line of one derivation with its values, ordered by `row_ordinal`.

        Values are ordered by `field_key`.
        """

    @abstractmethod
    def list_stated_totals(
        self, principal_id: str, derivation_id: str
    ) -> tuple[ProjectReportStatedTotalRecord, ...]:
        """Every stated total of one derivation, ordered by row, then column."""

    # --- records and cross-checks -----------------------------------------------

    @abstractmethod
    def get_or_create_record(self, principal_id: str, entry: ProjectReportRecordEntry) -> str:
        """The `record_id` of the entry's identity, creating `entry` when absent.

        Keyed by `(project_id, record_family, identity_key, identity_version)`;
        an existing record keeps its id and creating derivation.
        """

    @abstractmethod
    def get_record(self, principal_id: str, record_id: str) -> ProjectReportRecordEntry | None:
        """One record identity, or `None`."""

    @abstractmethod
    def insert_cross_check(self, principal_id: str, check: ProjectReportCrossCheckRecord) -> None:
        """Record one cross-report check."""

    @abstractmethod
    def list_cross_checks(
        self, principal_id: str, project_id: str
    ) -> tuple[ProjectReportCrossCheckRecord, ...]:
        """Every cross-check of one Project, ordered by kind, then left, then right."""


# --- project-report reads (WP4P-S2) ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProjectReportVersionRecord:
    """One ingested version of one report series, through its current derivation.

    The labels come from the snapshot's earliest-first-seen path (ruling D4);
    the path itself never leaves the repository. `filter_declared_at` is the
    source's current active revision's declaration for the series' slug, or
    `None`; its description never leaves the repository.
    """

    series_id: str
    snapshot_id: str
    derivation_id: str
    ingest_source_id: str
    project_id: str
    binding_revision_id: str
    state: report_model.DerivationState
    quarantine_reason: report_model.QuarantineReason | None
    record_family: report_model.RecordFamily | None
    family_view: report_model.FamilyView | None
    adapter_version: str | None
    identity_version: str
    status_map_version: str
    completeness_class: report_model.CompletenessClass | None
    reconciliation: Mapping[str, Any] | None
    header_signature: str
    first_seen_at: datetime
    date_label: str | None
    slug_label: str | None
    currency: str
    declared_project_number: str
    filter_declared_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProjectReportRfiTerm:
    """An RFI number to match: an exact numeric suffix and, when given, an exact prefix."""

    prefix: str | None
    suffix: int


@dataclass(frozen=True, slots=True)
class ProjectReportIdentifierTerm:
    """An identifier field's exact (whitespace-normalized) text."""

    field_key: str
    value: str


@dataclass(frozen=True, slots=True)
class ProjectReportLineQuery:
    """A filtered, keyset-paged read over the lines of the given current derivations.

    `derivation_ids` are in the caller's order, which is the page order with
    `row_ordinal` inside each; `after` is the last line answered, as
    `(index into derivation_ids, row_ordinal)`. Every filter is optional; the
    filters combine with AND, the members of one filter with OR.
    """

    derivation_ids: tuple[str, ...]
    limit: int
    after: tuple[int, int] | None = None
    status_classes: tuple[report_model.StatusClass, ...] = ()
    statuses: tuple[str, ...] = ()
    date_field: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    rfi_terms: tuple[ProjectReportRfiTerm, ...] = ()
    identifiers: tuple[ProjectReportIdentifierTerm, ...] = ()
    group_keys: tuple[str, ...] = ()
    text: str | None = None
    #: The field keys `text` searches, each value on its own (never concatenated).
    text_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProjectReportReadLine:
    """One detail line as a read answers it, with its record key and group context."""

    derivation_id: str
    snapshot_id: str
    row_ordinal: int
    record_family: report_model.RecordFamily
    family_view: report_model.FamilyView
    line_kind: report_model.LineKind
    identity_state: report_model.IdentityState
    observation_state: report_model.ObservationState
    record_id: str | None
    identity_key: str | None
    degraded_reasons: tuple[report_model.RowReason, ...]
    status_raw: str | None
    status_class: report_model.StatusClass | None
    identifier_prefix: str | None
    identifier_numeric_suffix: int | None
    #: `(level, key, header ordinal)` per inherited group header.
    group_path: tuple[tuple[int, str, int], ...]
    values: tuple[ProjectReportLineValueRecord, ...]


@dataclass(frozen=True, slots=True)
class ProjectReportRfiCandidate:
    derivation_id: str
    row_ordinal: int
    prefix: str | None
    suffix: int
    record_id: str | None


class ProjectReportReadsRepository(ABC):
    """The project-report reads (WP4P-S2), inside one transaction; nothing here writes.

    Every derivation is reached through the view
    `project_report_current_derivations`, never the derivations table, so a
    superseded derivation is never answered or counted. Lines exist only on
    detail rows (the database refuses any other), and the group context is
    read from the detail row's own role. An identifier of another Principal
    answers nothing, exactly as an unknown one. Every list is ordered.
    """

    @abstractmethod
    def list_report_versions(
        self,
        principal_id: str,
        *,
        project_ids: Sequence[str] | None = None,
        record_family: report_model.RecordFamily | None = None,
    ) -> tuple[ProjectReportVersionRecord, ...]:
        """Every ingested version with a current derivation, by series then version order.

        Series in order of their first first-seen instant, then `series_id`;
        versions within a series by the D10 order (`version_order_key`), latest last.
        """

    @abstractmethod
    def query_lines(
        self, principal_id: str, query: ProjectReportLineQuery
    ) -> tuple[ProjectReportReadLine, ...]:
        """At most `query.limit` lines of the current derivations named, in page order."""

    @abstractmethod
    def lines_of_records(
        self, principal_id: str, record_ids: Sequence[str]
    ) -> tuple[ProjectReportReadLine, ...]:
        """Every current line of the records, by record, then snapshot, then row."""

    @abstractmethod
    def stated_totals_of(
        self, principal_id: str, derivation_ids: Sequence[str]
    ) -> tuple[ProjectReportStatedTotalRecord, ...]:
        """The stated totals of the current derivations named, by derivation, row, column."""

    @abstractmethod
    def cross_checks_of(
        self, principal_id: str, derivation_ids: Sequence[str]
    ) -> tuple[ProjectReportCrossCheckRecord, ...]:
        """The cross-checks naming a derivation named on either side, both sides current.

        Ruling A4: a check whose other side is superseded is stale and is not
        answered, so no mismatch is raised from it.
        """

    @abstractmethod
    def rfi_candidates(
        self, principal_id: str, derivation_ids: Sequence[str], suffixes: Sequence[int]
    ) -> tuple[ProjectReportRfiCandidate, ...]:
        """The RFI lines whose numeric suffix equals one given exactly, by derivation, row."""

    @abstractmethod
    def find_records(
        self,
        principal_id: str,
        project_id: str,
        record_family: report_model.RecordFamily,
        identity_key: str,
    ) -> tuple[ProjectReportRecordEntry, ...]:
        """The record identities of one key in one Project and family (WP4P-S3).

        One per identity version, ordered by identity version, then `record_id`.
        """


# --- meeting notebooks (WP-RMNB) -------------------------------------------------------


class NotebookDeliveryKind(StrEnum):
    """Which notebook a ledger row is.

    Every new notebook is `REGULAR`; the two standup forms are history (MPI-DDEP R02).
    """

    REGULAR = "regular"
    STANDUP_PREP_ONLY = "standup_prep_only"
    STANDUP_COMBINED = "standup_combined"


class NotebookDeliveryStatus(StrEnum):
    """A ledger row's outcome; `reason_code` says why for `failed` and `skipped`."""

    DELIVERED = "delivered"
    FAILED = "failed"
    SKIPPED = "skipped"
    #: Written before `put`, so a crash mid-upload is verified, never blindly redone.
    UPLOADING = "uploading"


@dataclass(frozen=True, slots=True)
class NotebookMeetingInput:
    """One Meeting as the notebook builder reads it (spec section 2.3).

    `attendee_emails` holds each active attendee's normalized email, or `None`
    for an attendee known only by name or Entity; an attendee who declined is
    not listed. `prep_version_number` is the
    current prep head's number, 0 when the Meeting has no prep (the spec's
    fallback markdown is used and `prep_markdown` is `None`).
    `prep_brief_sha256` is the digest its prep run kept of the brief it sent.
    """

    meeting_id: str
    meeting_series_id: str | None
    title: str
    start_at: datetime
    end_at: datetime | None
    timezone_name: str
    attendee_emails: tuple[str | None, ...]
    prep_version_number: int
    prep_markdown: str | None = field(repr=False, default=None)
    prep_brief_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class NotebookDeliveryRecord:
    """One `meeting_notebook_deliveries` row: key `(meeting_id, prep_version_number, kind)`."""

    meeting_id: str
    prep_version_number: int
    kind: NotebookDeliveryKind
    status: NotebookDeliveryStatus
    reason_code: str | None
    pdf_sha256: str | None
    page_count: int | None
    remote_path: str | None
    attempts: int
    next_attempt_at: datetime | None
    delivered_at: datetime | None
    created_at: datetime
    updated_at: datetime
    #: sha256 over the build's inputs (layout version, Meeting fields, prep).
    input_sha256: str | None = None
    #: The cloud document as `stat` saw it right after our upload.
    remote_id: str | None = None
    remote_version: int | None = None
    remote_modified_client: str | None = None


@dataclass(frozen=True, slots=True)
class NotebookDeliveryEntry:
    """A ledger row with its Meeting's start, for `notebooks status` (no title, no prep)."""

    record: NotebookDeliveryRecord
    start_at: datetime


class MeetingNotebookRepository(ABC):
    """The notebook step's reads and its ledger, inside the caller's transaction (WP-RMNB).

    Every method is scoped by `principal_id`; a foreign or absent Meeting is
    absent. Nothing here writes a Meeting: the only table written is
    `meeting_notebook_deliveries`.
    """

    @abstractmethod
    def due_meetings(
        self, principal_id: str, *, after: datetime, until: datetime, limit: int
    ) -> tuple[NotebookMeetingInput, ...]:
        """Meetings not cancelled with `after < start_at <= until`, by start, at most `limit`."""

    @abstractmethod
    def meeting_input(self, principal_id: str, meeting_id: str) -> NotebookMeetingInput | None:
        """One Meeting in any status (the operator CLI), or `None`."""

    @abstractmethod
    def self_addresses(self, principal_id: str) -> tuple[str, ...]:
        """The mailbox owner's addresses (`self_from_sent_lane_v3`, WP-SELFADDR), bounded."""

    @abstractmethod
    def read_delivery(
        self,
        principal_id: str,
        meeting_id: str,
        prep_version_number: int,
        kind: NotebookDeliveryKind,
    ) -> NotebookDeliveryRecord | None:
        """The ledger row of that key, or `None`."""

    @abstractmethod
    def latest_delivery(
        self, principal_id: str, meeting_id: str, kind: NotebookDeliveryKind
    ) -> NotebookDeliveryRecord | None:
        """The row of that Meeting and kind with the highest prep version, or `None`."""

    @abstractmethod
    def standup_deliveries(
        self, principal_id: str, meeting_id: str
    ) -> tuple[NotebookDeliveryRecord, ...]:
        """Every row of that Meeting of a standup kind, any prep version (MPI-DDEP R02)."""

    @abstractmethod
    def ordinary_deliveries(
        self, principal_id: str, meeting_id: str
    ) -> tuple[NotebookDeliveryRecord, ...]:
        """Every row of that Meeting's ordinary notebook, the newest prep version first."""

    @abstractmethod
    def last_upload(
        self, principal_id: str, meeting_id: str, remote_path: str
    ) -> NotebookDeliveryRecord | None:
        """The latest row of that Meeting recording our upload to `remote_path`, or `None`.

        Any kind and prep version; only rows with a recorded cloud identity.
        """

    @abstractmethod
    def claimed_by_an_edition(self, principal_id: str, meeting_id: str) -> bool:
        """Whether an immutable edition of that Meeting was, or may have been, sent.

        Takes the Meeting's sending lock until the transaction ends, so the answer holds for
        an `uploading` row that is saved in the same transaction (MPI-DDEP).
        """

    @abstractmethod
    def save_delivery(self, principal_id: str, record: NotebookDeliveryRecord) -> None:
        """Insert the row, or replace every non-key column of the existing one."""

    @abstractmethod
    def list_deliveries(
        self, principal_id: str, *, since: datetime, until: datetime, limit: int
    ) -> tuple[NotebookDeliveryEntry, ...]:
        """Rows whose Meeting starts in `[since, until)`, by start, at most `limit`."""


class NotebookDeliveryError(PortError):
    """An upload that did not complete: `code` is a closed token, never tool output.

    `detail` is a bounded, redacted excerpt (`rmapi.redact`: tokens, URLs,
    addresses and the call's own paths removed). The operator CLI prints it; the
    notebook reads and write steps' per-notebook failure lines carry it as
    `detail` (WP-RMNT-2b). The delivery step never logs it (its nit 15).
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail

    @property
    def redacted_excerpt(self) -> str | None:
        """`detail`, or `None` when empty: what `notebooks deliver` prints.

        A distinct name, because `detail` is also a memory-reaching port method
        that the capability walk would otherwise see here.
        """
        return self.detail or None


class NotCreatedError(NotebookDeliveryError):
    """The provider states that it created nothing. Never raised for a lost answer."""


@dataclass(frozen=True, slots=True)
class RemoteDocument:
    """One cloud entry as `stat` reports it: its id, its version, its client mtime."""

    document_id: str
    version: int
    modified_client: str | None = None


class ReportNotebookStatus(StrEnum):
    """Where one day's report notebook stands; `reason_code` says why unless delivered."""

    #: Nothing was sent; looked at again after `check_after`.
    HELD = "held"
    #: One worker is about to send it (`fence`), until `check_after`.
    CLAIMED = "claimed"
    #: Written before the upload: the cloud may have it, so it is looked for, not sent again.
    UPLOADING = "uploading"
    #: Read back from the cloud with the bytes we sent. Never changes again.
    DELIVERED = "delivered"


@dataclass(frozen=True, slots=True)
class ReportNotebookBinding:
    """The one admitted report version a day's notebook is made of, and where it goes."""

    operating_date: date
    report_id: str
    version_id: str
    version_number: int
    content_sha256: str
    body_sha256: str
    ready_sha256: str
    manifest_sha256: str
    profile: str
    layout_sha256: str
    pdf_sha256: str
    page_count: int
    folder_id: str
    remote_path: str


@dataclass(frozen=True, slots=True)
class ReportNotebookRecord:
    """One `report_notebook_deliveries` row: key `(principal, operating_date)`."""

    operating_date: date
    status: ReportNotebookStatus
    reason_code: str | None
    binding: ReportNotebookBinding | None
    fence: int
    attempts: int
    check_after: datetime
    remote_id: str | None
    remote_modified_client: str | None
    delivered_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ReportNotebookRepository(ABC):
    """The ledger of the daily report notebooks, inside the caller's transaction.

    One row for a day, whatever the report's version: that is what makes a second notebook
    of a day impossible. Every write but `hold` needs the fence its claim returned.
    """

    @abstractmethod
    def read(self, principal_id: str, day: date) -> ReportNotebookRecord | None:
        """The day's row, or `None`."""

    @abstractmethod
    def recent(self, principal_id: str, *, limit: int) -> tuple[ReportNotebookRecord, ...]:
        """The newest days first."""

    @abstractmethod
    def hold(
        self, principal_id: str, day: date, reason: str, *, at: datetime, check_after: datetime
    ) -> bool:
        """Say why nothing was sent; `False`, and nothing written, once a claim is live
        or an upload began."""

    @abstractmethod
    def claim(
        self,
        principal_id: str,
        binding: ReportNotebookBinding,
        *,
        at: datetime,
        until: datetime,
    ) -> int | None:
        """The new fence, or `None`: delivered, claimed by another, or begun with another
        version than `binding`."""

    @abstractmethod
    def begin_upload(self, principal_id: str, day: date, fence: int, *, at: datetime) -> bool:
        """From `claimed` to `uploading`, one more attempt; `False` when the claim is over."""

    @abstractmethod
    def unconfirmed(
        self,
        principal_id: str,
        day: date,
        fence: int,
        reason: str,
        *,
        at: datetime,
        check_after: datetime,
    ) -> bool:
        """Still `uploading`: why it could not be read back, and when to look again."""

    @abstractmethod
    def delivered(
        self, principal_id: str, day: date, fence: int, document: RemoteDocument, *, at: datetime
    ) -> bool:
        """Read back with our bytes; the row never changes after this."""


class NotebookDeliveryPort(ABC):
    """Where a finished notebook goes (WP-RMNB N3): the reMarkable cloud through rmapi.

    `folder` is an absolute cloud folder (`/TBR/TBR Meetings`) and `name` the
    document name without `.pdf`; a document of that name is replaced in place
    (recreated: **any handwriting on it is deleted**, so callers check
    `has_ink` first). Every failure is `NotebookDeliveryError` with a closed code.
    """

    @abstractmethod
    def put(self, folder: str, name: str, pdf: bytes) -> str:
        """Create the folder if missing, upload replacing any same-named document; its path."""

    @abstractmethod
    def put_new(self, folder: str, name: str, pdf: bytes) -> str:
        """As `put`, but a document that already has the name is never replaced.

        The cloud's refusal is a `NotebookDeliveryError` like any other failure.
        """

    @abstractmethod
    def stat(self, path: str) -> RemoteDocument | None:
        """The entry at `path`, or `None` only when the cloud says it does not exist.

        Every other failure (an HTTP error, a timeout, output that cannot be
        read) raises `NotebookDeliveryError`: "missing" is never inferred.
        """

    @abstractmethod
    def with_time_left(self, seconds: float) -> NotebookDeliveryPort:
        """This uploader with every call capped at what is left of `seconds` from now.

        Each call's timeout becomes min(its own, the time left); a call the cap
        cuts short, or one started with no time left, raises
        `NotebookDeliveryError("budget_exhausted")`, never `timeout` (round 3, N3).
        """

    @abstractmethod
    def has_ink(self, path: str) -> bool:
        """Whether the document at `path` carries handwriting; `False` when there is none.

        `put` replaces a document by recreating it, which deletes its ink, so
        the caller asks this before every upload and never replaces an inked
        notebook. A failure to tell raises `NotebookDeliveryError`.
        """


class ReportNotebookDeliveryPort(ABC):
    """Where a daily report's notebook goes: one existing cloud folder of the owner's.

    Nothing here can replace a document, make a folder or touch handwriting. Every failure
    is `NotebookDeliveryError` with a closed code, and says nothing about whether the cloud
    did what was asked: the caller looks again.
    """

    @abstractmethod
    def with_time_left(self, seconds: float) -> ReportNotebookDeliveryPort:
        """This uploader with every call capped at what is left of `seconds` from now."""

    @abstractmethod
    def stat(self, path: str) -> RemoteDocument | None:
        """The entry at `path`, or `None` only when the cloud says it does not exist."""

    @abstractmethod
    def list_folder(self, folder: str) -> tuple[tuple[bool, str], ...]:
        """`(is a folder, name)` of every entry in `folder`; two of one name are two."""

    @abstractmethod
    def put_in_folder(self, folder: str, name: str, pdf: bytes) -> str:
        """Upload a new document into a folder that must exist; its path."""

    @abstractmethod
    def stored_pdf(self, path: str) -> bytes:
        """The PDF the cloud's document at `path` holds, without its handwriting."""


class NotebookPullPort(ABC):
    """Where an annotated notebook comes back from (WP-RMNT-1 T1): rmapi, read-only.

    Three verbs and no write: `stat`, `download` (rmapi `get`: the `.rmdoc`
    archive) and `annotations` (rmapi `geta`: a PDF of every page with its ink
    drawn by rmapi). Every failure is `NotebookDeliveryError` with a closed code.
    """

    @abstractmethod
    def stat(self, path: str) -> RemoteDocument | None:
        """The entry at `path`, or `None` only when the cloud says it does not exist."""

    @abstractmethod
    def with_time_left(self, seconds: float) -> NotebookPullPort:
        """This reader with every call capped at what is left of `seconds` from now."""

    @abstractmethod
    def download(self, path: str) -> bytes:
        """The document's `.rmdoc` archive, bounded in size."""

    @abstractmethod
    def annotations(self, path: str) -> bytes:
        """The document as a PDF with its handwriting drawn, one page per document page."""


class NotebookWritePort(NotebookPullPort):
    """Writing typed pages back into a notebook (WP-RMNT-2 T3 and the summary insert).

    Four verbs on top of the pull's, none of which can delete handwriting:
    `put_content_only` (rmapi `put --content-only`: the document's PDF is
    replaced, its `.content`, page ids and `.rm` files kept), `put_document`
    (rmapi `put` of an `.rmdoc`, never `--force`: refused when the name is
    taken), `move` (rmapi `mv` into an existing folder) and `ensure_folder`.
    Every failure is `NotebookDeliveryError` with a closed code.
    """

    @abstractmethod
    def with_time_left(self, seconds: float) -> NotebookWritePort:
        """This writer with every call capped at what is left of `seconds` from now."""

    @abstractmethod
    def put_content_only(self, folder: str, name: str, pdf: bytes) -> None:
        """Replace the PDF of the existing document `folder/name`, keeping its pages and ink."""

    @abstractmethod
    def put_document(self, folder: str, name: str, rmdoc: bytes) -> None:
        """Upload `rmdoc` as a new document `folder/name`; refused if one is there."""

    @abstractmethod
    def move(self, path: str, folder: str) -> None:
        """Move the entry at `path` into the existing `folder`, keeping its name."""

    @abstractmethod
    def ensure_folder(self, folder: str) -> None:
        """Create `folder` (each missing component) unless it exists."""

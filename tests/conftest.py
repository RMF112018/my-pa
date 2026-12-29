"""In-memory implementations of the application ports, and a synthetic world.

Application use cases are tested against fakes rather than a database, which is
what the ports are for: `module-boundaries.md` section 11 puts "application use
cases with fakes for source, policy, repositories, jobs, audit, clock, and IDs"
in the unit/contract tier, and the FAST tier is required to be database-free.

What these fakes are and are not:

* They implement the *port*, not the store. `_Knowledge.coverage` counts the
  outcomes recorded in `World` the way `coverage_for` counts the rows it reads —
  by distinct object, with quarantine outranking unsupported outranking
  extracted — so a test that changes an outcome changes the disclosed envelope
  for the same reason a database would. What they cannot prove is that the real
  adapter reads what WP-3 wrote; that claim belongs to the `database` tier in
  `tests/schema/test_persistence_ports.py`, and neither test is sufficient alone.
* They are not lenient. A repository asked for something absent answers `None`,
  and `World.failures` lets a test make one raise the port's own failure, so the
  translation into a public error is exercised rather than assumed.
* `_UnitOfWork` counts commits and rollbacks. That is how the transaction
  claims — a denial commits its audit, a failure rolls the work back — become
  assertions rather than descriptions.

The source provider is *not* faked. `FixtureSourceProvider` over a `tmp_path`
tree is the real adapter, so containment denial, version conflict, and bounded
reads are the real behaviour rather than a stand-in that agrees with the test.
`RecordingProvider` wraps it and records which methods were called, which is how
"nothing here can mutate a source" is proved by what ran rather than by reading
the code.

Everything is synthetic: no real path, no real person, no live source.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import string
import sys
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, Final, NoReturn, cast
from urllib.parse import quote

import pytest

from my_pa.application.commands import CreateManagedDocumentCommand
from my_pa.application.commitments import CommitmentManagementService
from my_pa.application.goodnotes_gsqs_b0_workflow import (
    ADMITTED_SYNTHETIC_AUTHORIZATION_ID,
    WORKFLOW_ROOT_ENV,
    DiskContentSession,
    WorkflowPorts,
    default_repository_root,
    start_workflow,
)
from my_pa.application.intelligence import InMemoryIntelligenceStore, in_memory_search_rank
from my_pa.application.managed_documents import ManagedDocumentService
from my_pa.application.producer_origin import ProducerOrigin, ProducerOriginRegistry
from my_pa.application.service import ApplicationService
from my_pa.application.tasks import TaskManagementService
from my_pa.contracts.ports import (
    Acceptance,
    AssignmentWriteRequest,
    AuditSink,
    AuthoringConflictError,
    AuthoringReceipt,
    CanvasWorkspaceConflictError,
    CanvasWorkspaceRecord,
    CanvasWorkspaceRepository,
    CaptureAdmission,
    CaptureAdmissionRequest,
    CaptureLifecycleJobResumption,
    CaptureLifecycleRepository,
    CaptureRepository,
    CaptureSearchMatch,
    CaptureSearchOutcome,
    CaptureSearchRequest,
    CaptureSummary,
    CommitmentManagementRepository,
    CommitmentManagementUnitOfWork,
    CommunicationSelfAddresses,
    CommunicationsRepository,
    ConstraintManagementRepository,
    ConstraintManagementUnitOfWork,
    ContextPreferenceRepository,
    ContextRunRepository,
    ContinuityAuthoringRepository,
    CounterpartyOption,
    CoveredProviderBinding,
    DirectedReceipt,
    EnrollmentRepository,
    EntitiesRepository,
    EntityChildPage,
    EntityGraphPage,
    EntityLinkReadRepository,
    EntityMutationAdmission,
    EntityMutationReceipt,
    EntitySummary,
    EntityWriteRequest,
    GeneralReportRepository,
    GoodNotesProposalAdmission,
    GoodNotesProposalConflictError,
    GoodNotesSemanticRepository,
    IngestionRepository,
    IngestSnapshotStatus,
    IssueHandoffRepository,
    IssueRepository,
    IssueTimelineRepository,
    KnowledgeRecord,
    KnowledgeRepository,
    LineageBackfillRepository,
    ManagedAdmission,
    ManagedByteStore,
    ManagedDocumentRepository,
    ManagedWriteRequest,
    MeetingAttachmentRecord,
    MeetingAttendeeRecord,
    MeetingContextInput,
    MeetingCursorAnchor,
    MeetingEntityState,
    MeetingHistoryCandidate,
    MeetingHistoryHead,
    MeetingHistoryPrep,
    MeetingListPage,
    MeetingNoteRecord,
    MeetingPrepRecord,
    MeetingPrepRepository,
    MeetingPrepVersionRecord,
    MeetingProviderBindingRecord,
    MeetingProviderKeyTombstoneRecord,
    MeetingProviderReconciliationPassRecord,
    MeetingProviderReviewMarkRecord,
    MeetingRecord,
    MeetingRecordHead,
    MeetingRecordNoteHead,
    MeetingRepository,
    MeetingReviewScopeCounts,
    MeetingSeriesProviderBindingRecord,
    MeetingSyncApplyOutcome,
    MeetingSyncEventRecord,
    MeetingSyncPublicationRecord,
    MeetingSyncRepository,
    MeetingWriteRequestRecord,
    MemoryDetail,
    MemoryListingFacts,
    MemoryPage,
    MemoryWriteRequest,
    Operation,
    OperationQueue,
    PortError,
    PreferenceConflictError,
    PrepExtractionRecord,
    PrepGapReportRecord,
    PrepGapSearchRecord,
    PrepGradeRecord,
    PrepGradingFailureRecord,
    PrepItemRecord,
    PrepLessonApplication,
    PrepLessonEventRecord,
    PrepLessonRecord,
    PrepLessonRepository,
    PrepLessonRunRecord,
    PrepPlanRecord,
    PrepReviewCandidate,
    PrepReviewLeaseRecord,
    PrepReviewRepository,
    PrepReviewRulingRecord,
    PrepRunRecord,
    ProgramReadUnitOfWork,
    ProjectDocumentClassificationRepository,
    ProjectDocumentMirrorRepository,
    ProjectDocumentReadRepository,
    ProjectDocumentRegisterRepository,
    ProjectReportBindingRecord,
    ProjectReportBindingRevisionRecord,
    ProjectReportCrossCheckRecord,
    ProjectReportDerivationRecord,
    ProjectReportFilterDeclarationRecord,
    ProjectReportLineQuery,
    ProjectReportLineRecord,
    ProjectReportReadLine,
    ProjectReportReadsRepository,
    ProjectReportRecordEntry,
    ProjectReportRfiCandidate,
    ProjectReportRowRecord,
    ProjectReportRowRoleRecord,
    ProjectReportSnapshotRecord,
    ProjectReportsRepository,
    ProjectReportStatedTotalRecord,
    ProjectReportsWriteRefusedError,
    ProjectReportVersionRecord,
    ProjectRepository,
    ProposalAdmissionConflictError,
    PulseRepository,
    RecordEventFeedItem,
    RecordEventPage,
    RecordEventReader,
    RecordEventStager,
    RecordLineageRepository,
    RelationshipMemoryProposalRepository,
    RelationshipMemoryRepository,
    RelationshipWriteRequest,
    ReportAssociationTargetNotFoundError,
    ReportContentIntegrityError,
    ReportContentMissingError,
    ReportContentNamespace,
    ReportContentPart,
    ReportContentStore,
    ReportContentStoreError,
    ReportHeldError,
    ReportHoldStateError,
    ReportIdempotencyConflictError,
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
    ReportTransferRepository,
    ReportTransferStaging,
    ReportTrashPreflightError,
    ReportWithdrawnError,
    RepositoryFailureError,
    ReviewDecisionRequest,
    ReviewRepository,
    ScheduleP6UnitOfWork,
    ScheduleUnitOfWork,
    SearchOutcome,
    SituationRepository,
    SourceProviders,
    SourceRepository,
    StagedProviderEvent,
    TaskManagementRepository,
    TaskManagementUnitOfWork,
    TransferBegin,
    TransferChunk,
    TransferSession,
    UnitOfWork,
    UnknownScopeError,
    UnreviewedMeetingRecord,
    WorkCursorError,
    WriteRequestConflictError,
    WriteRequestRepository,
    WriteRequestResult,
)
from my_pa.contracts.v1.capabilities import EffectiveLimits
from my_pa.contracts.v1.disclosure import (
    Coverage,
    Disclosure,
    Freshness,
    FreshnessState,
    Scope,
    Trust,
)
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.contracts.v1.meetings import (
    MeetingAttachmentView,
    MeetingAttendeeView,
    MeetingHistoryView,
    MeetingListEntry,
    MeetingNoteVersionEntry,
    MeetingNoteView,
    MeetingSeriesHistoryView,
    MeetingSeriesView,
    MeetingView,
)
from my_pa.contracts.v1.status import SourceStatusState
from my_pa.domain.audit.events import AuditEvent
from my_pa.domain.capture.errors import CaptureConflictError
from my_pa.domain.capture.lifecycle import (
    CaptureLifecycleEvent,
    CaptureLifecycleKeyConflictError,
    CaptureLifecycleProjection,
    CaptureLifecycleReceipt,
    CaptureLifecycleSelector,
    CaptureLifecycleState,
    CaptureProcessingEligibility,
    CaptureProcessingSubject,
    CaptureWithdrawnError,
    project_history,
)
from my_pa.domain.capture.pipeline import ProcessingState
from my_pa.domain.capture.proposal import ProposalState, ProposalType, RiskClass
from my_pa.domain.capture.reveal import (
    EvidenceGap,
    EvidenceState,
    Reveal,
    RevealedAssertion,
    RevealedProposal,
    RevealedSpan,
    RevealedVersion,
    RevealSubjectKind,
)
from my_pa.domain.capture.review import (
    Disposition,
    EntityProposalReviewCase,
    EntityProposalReviewDecision,
    ReviewCase,
    ReviewConflictError,
    ReviewDecision,
    ReviewNotFoundError,
    ReviewSubjectKind,
    ReviewUnsupportedError,
)
from my_pa.domain.capture.submission import CaptureReceipt
from my_pa.domain.capture.version import CaptureContent, CaptureVersion, ProcessingPolicy
from my_pa.domain.common.citation import CitationEnforcement
from my_pa.domain.common.classification import Classification
from my_pa.domain.common.coverage import CoverageState
from my_pa.domain.common.identifiers import (
    IdKind,
    InvalidIdentifierError,
    make_identifier,
    parse_identifier,
    validate_identifier,
)
from my_pa.domain.common.provenance import Provenance, TrustLevel
from my_pa.domain.common.time import ensure_utc, utc_now
from my_pa.domain.context.preference import (
    ContextPreferenceAction,
    ContextPreferenceAdmission,
    ContextPreferenceCurrent,
    ContextPreferenceEvent,
    preference_class_for,
)
from my_pa.domain.context.run import ContextRunRecord
from my_pa.domain.documents.managed import (
    DocumentState,
    LifecycleTransition,
    ManagedDocument,
    ManagedDocumentConflictError,
    ManagedDocumentReceipt,
    ManagedDocumentVersion,
    StaleExpectedVersionError,
)
from my_pa.domain.extraction.corpus import CorpusCoverage
from my_pa.domain.extraction.coverage import AggregateLimitation, CoverageCounts
from my_pa.domain.extraction.text import ExtractionStatus
from my_pa.domain.goodnotes.models import (
    GoodNotesIdentityStatus,
    GoodNotesNoteClass,
    GoodNotesNoteOccurrence,
    GoodNotesNoteRevision,
    GoodNotesPageRaster,
    GoodNotesPageWork,
    GoodNotesReviewCase,
    GoodNotesSemanticProposal,
    issue_stable_id,
)
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.identity.secret_digests import digests_match
from my_pa.domain.identity.user_account import CallerSuppliedPrincipalError
from my_pa.domain.lineage.vocabulary import SituationKind
from my_pa.domain.meeting.context import (
    HISTORY_EXCLUDED_STATUSES,
    IDENTIFIER_SCAN_CHARACTERS,
    ContextText,
    HistoryTarget,
    PastOccurrence,
    normalized_meeting_title,
)
from my_pa.domain.meeting.model import (
    MeetingAttachmentAvailability,
    MeetingCursorError,
    MeetingIdempotencyConflictError,
    MeetingListRequest,
    MeetingSearchRequest,
    MeetingSortDirection,
    MeetingStatus,
    MeetingTimeScope,
    NormalizedAttendee,
)
from my_pa.domain.project_controls.category import ConstraintCategory, ConstraintCategoryState
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ConstraintRecordQuality,
    ProjectConstraint,
)
from my_pa.domain.project_controls.history import (
    ConstraintCategoryHistoryEntry,
    ConstraintHistoryEntry,
    ConstraintProjectSettingsHistoryEntry,
    ConstraintProjectSettingsHistoryKeyConflictError,
)
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.project_controls.read_models import (
    ConstraintCategoryRow,
    ConstraintEvidenceLinkRow,
    ConstraintHistoryRow,
    ConstraintListSpec,
    ConstraintOverviewFacts,
    ConstraintPartyRow,
    ConstraintRelationshipRow,
    ConstraintSyncFacts,
    PersistedConstraintRecord,
)
from my_pa.domain.project_controls.relationship import ConstraintRelationship
from my_pa.domain.project_controls.revision import ConstraintRevision
from my_pa.domain.project_controls.settings import ConstraintProjectSettings
from my_pa.domain.project_reports.identity import (
    normalize_rfi_prefix as report_normalize_rfi_prefix,
)
from my_pa.domain.project_reports.labels import filename_labels as report_filename_labels
from my_pa.domain.project_reports.model import BindingState as ProjectReportBindingState
from my_pa.domain.project_reports.model import DerivationState as ProjectReportDerivationState
from my_pa.domain.project_reports.model import (
    DerivationTrigger as ProjectReportDerivationTrigger,
)
from my_pa.domain.project_reports.model import FamilyView as ProjectReportFamilyView
from my_pa.domain.project_reports.model import (
    QuarantineReason as ProjectReportQuarantineReason,
)
from my_pa.domain.project_reports.model import (
    ReconciliationOutcome as ProjectReportReconciliationOutcome,
)
from my_pa.domain.project_reports.model import RecordFamily as ProjectReportRecordFamily
from my_pa.domain.project_reports.model import RowRole as ProjectReportRowRole
from my_pa.domain.project_reports.model import TotalScope as ProjectReportTotalScope
from my_pa.domain.project_reports.model import ValueKind as ProjectReportValueKind
from my_pa.domain.project_reports.reads import series_id as report_series_id
from my_pa.domain.project_reports.reconciliation import (
    CROSS_CHECK_KIND as PROJECT_REPORT_CROSS_CHECK_KIND,
)
from my_pa.domain.project_reports.versions import VersionRef as ReportVersionRef
from my_pa.domain.project_reports.versions import (
    version_order_key as report_version_order_key,
)
from my_pa.domain.record_events import (
    CaptureVersionFacts,
    EntityEventShape,
    RecordEventDraft,
    RecordEventFamily,
    capture_changed_fields,
)
from my_pa.domain.relationship.authoring import (
    ConflictedIdentifierError,
    DuplicateEntityFactError,
    EntityEvidenceError,
    EntityIdempotencyConflictError,
    EntityWriteOperation,
    HistoricalEntityError,
    StaleEntityVersionError,
)
from my_pa.domain.relationship.entity import (
    AliasState,
    AliasType,
    Assignment,
    AssignmentState,
    DirectedWriteError,
    DuplicateDirectedFactError,
    Entity,
    EntityAddress,
    EntityAddressState,
    EntityAlias,
    EntityCommunicationMethod,
    EntityCommunicationMethodState,
    EntityName,
    EntityNameState,
    EntityOrganizationProfile,
    EntityProjectParticipation,
    EntityProjectParticipationState,
    EntityRelationship,
    EntityStatus,
    EntityType,
    ExternalIdentifier,
    ExternalIdentifierNamespace,
    IdentifierState,
    LegalIdentityStatusCode,
    MergedEndpointError,
    NameTypeCode,
    OrganizationKindCode,
    PersonOrganizationAffiliation,
    PersonOrganizationAffiliationState,
    RelationshipState,
    StaleDirectedVersionError,
    descriptor_key,
)
from my_pa.domain.relationship.governance import (
    ACCEPTED_PROPOSAL_STATES,
    OPEN_EQUIVALENT_PROPOSAL_STATES,
    UNDECIDED_PROPOSAL_STATES,
    ActorClass,
    AssertionStatus,
    EntityAssertion,
    EntityAssertionEvidence,
    EntityAssertionState,
    EntityFactEvidenceLink,
    EntityMergeRecord,
    EntityMutationConflictError,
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
from my_pa.domain.relationship.memory import (
    CONTEXT_TARGET_ID_KINDS,
    ContextLinkAuthority,
    ContextLinkRole,
    ContextLinkTargetType,
    MemoryAdmission,
    MemoryConflictError,
    MemoryContextLink,
    MemoryKind,
    MemoryLifecycle,
    MemoryOperation,
    MemoryProposalEvidence,
    MemoryProposalState,
    MemoryReceipt,
    MergedSubjectError,
    RelationshipMemory,
    RelationshipMemoryError,
    RelationshipMemoryProposal,
    RelationshipMemoryReviewCase,
    RelationshipMemoryVersion,
    StaleMemoryVersionError,
    check_kind_permits_subject,
)
from my_pa.domain.relationship.normalization import (
    is_normalized_identifier,
    is_normalized_name,
    normalize_name,
)
from my_pa.domain.reports.catalog import (
    MAX_CATALOG_PAGE_SIZE,
    CatalogCursor,
    CatalogCursorError,
    CatalogFilters,
    extract_search_text,
)
from my_pa.domain.reports.content import (
    INLINE_CONTENT_MAX_BYTES,
    ReportContent,
    content_facts,
    validate_content,
)
from my_pa.domain.reports.creator import CreatorKind, ReportCreator, derive_creator
from my_pa.domain.reports.custody import (
    DEFAULT_RETENTION_HISTORY,
    MAX_RETENTION_HISTORY,
    CustodyAuthority,
    HoldOperation,
    HoldPreservation,
    HoldRequest,
    HoldResult,
    PreservedLifecycleEvent,
    PreservedRoot,
    ReportEligibilityInputs,
    ReportHoldEventRecord,
    RetentionPolicyEventRecord,
    RetentionPolicyView,
    RetentionResult,
    RetentionSetRequest,
)
from my_pa.domain.reports.errors import ReportValidationError
from my_pa.domain.reports.lifecycle import decide_lifecycle_transition
from my_pa.domain.reports.manifest import build_initial_manifest, build_version_manifest
from my_pa.domain.reports.publication import (
    PublicationReceipt,
    PublicationRequest,
    PublicationResult,
    RequestedAssociation,
)
from my_pa.domain.reports.records import (
    DEFAULT_HISTORY_PAGE,
    MAX_HISTORY_PAGE,
    MAX_HISTORY_PAGE_WITH_MANIFESTS,
    CatalogEntry,
    HistoryEntries,
    ManagedContentRecord,
    ReportHistoryPage,
    ReportLifecycleEventRecord,
    ReportRootRecord,
    ReportVersionRecord,
    ReportVersionSummary,
    StoredReportVersion,
)
from my_pa.domain.reports.revision import (
    LifecycleRequest,
    LifecycleResult,
    UpdateRequest,
    UpdateResult,
    apply_patch,
    snapshot_of_version,
)
from my_pa.domain.reports.transfer import CLIENT_REF_PATTERN as TRANSFER_CLIENT_REF_PATTERN
from my_pa.domain.reports.transfer import (
    TRANSFER_BEGIN_REAP_LIMIT,
    TRANSFER_DECLARED_BYTES_PER_OWNER,
    TRANSFER_SESSIONS_PER_CLIENT,
    TRANSFER_SESSIONS_PER_OWNER,
    TransferDeclaration,
)
from my_pa.domain.reports.transfer import content_token_digest as transfer_content_token_digest
from my_pa.domain.reports.values import ReportAssociation
from my_pa.domain.reports.vocabulary import (
    TRANSFER_CHUNK_MAX_BYTES,
    AssociationTargetKind,
    AssociationVerification,
    ChangeKind,
    ContentEncoding,
    LifecycleOperation,
    LifecycleState,
    ReceiptOutcome,
    StorageKind,
)
from my_pa.domain.reports.vocabulary import TransferState as ReportTransferState
from my_pa.domain.search.query import RankCategory, SearchMatch, SearchQuery, SearchRequest
from my_pa.domain.situation.continuity import (
    ClosureEvidenceKind,
    Commitment,
    CommitmentDirection,
    CommitmentState,
    CommitmentWorkView,
    ContinuityAcceptanceKind,
    ContinuityEvidenceState,
    TaskState,
)
from my_pa.domain.situation.continuity import Decision as ContinuityDecision
from my_pa.domain.situation.continuity import Task as ContinuityTask
from my_pa.domain.situation.project_history import (
    ProjectHistoryEntry,
    ProjectMutationReceipt,
    ProjectNumberConflictError,
    execute_close_project,
    execute_update_project,
)
from my_pa.domain.situation.pulse_derivation import FramedObligation, derive_pulse
from my_pa.domain.situation.situation import (
    Project,
    ProjectEntityLink,
    ProjectEntityLinkageState,
    ProjectSector,
    ProjectState,
    ProjectType,
    PulseItem,
    Situation,
    SituationState,
)
from my_pa.domain.source.enrollment import (
    Enrollment,
    EnrollmentConflictError,
    EnrollmentRequest,
    EnrollmentScope,
)
from my_pa.domain.source.provider import (
    ObjectKind,
    SourceObject,
    SourceObjectContent,
    SourceProvider,
)
from my_pa.domain.source.registry import ConfiguredSource, SourceProviderKind, issue_identifier
from my_pa.domain.task.bulk import TaskBulkOperation
from my_pa.domain.task.comment import TaskComment
from my_pa.domain.task.commitment import Commitment as CommitmentV2
from my_pa.domain.task.commitment_history import CommitmentHistoryEntry
from my_pa.domain.task.history import TaskHistoryEntry, TaskMutationActor
from my_pa.domain.task.lifecycle import (
    TaskArchiveMode,
    TaskLifecycleState,
    TaskOriginKind,
    TaskPriority,
    TaskWorkView,
)
from my_pa.domain.task.role import TaskRole
from my_pa.domain.task.task import Task as TaskV2
from my_pa.infrastructure.persistence.project_document_classification import (
    NoProjectDocumentClassifications,
)
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.report_custody import (
    PreservationSource,
    preservation_source,
    seal_preservation_copy,
)
from my_pa.infrastructure.persistence.report_transfers import (
    check_chunk_digest as check_transfer_chunk_digest,
)
from my_pa.infrastructure.persistence.report_transfers import (
    check_chunk_size as check_transfer_chunk_size,
)
from my_pa.infrastructure.providers.fixture import FixtureSourceProvider

pytest_plugins = ("tests.db.fixtures", "tests.ci_shard")

# Tests may patch os globally while a failed report is being processed.
_GITHUB_ACTIONS_OS_OPEN = os.open
_GITHUB_ACTIONS_OS_LSTAT = os.lstat
_GITHUB_ACTIONS_OS_FSTAT = os.fstat
_GITHUB_ACTIONS_OS_WRITE = os.write
_GITHUB_ACTIONS_OS_CLOSE = os.close
_GITHUB_ACTIONS_OS_GETEUID = os.geteuid

_GITHUB_ACTIONS_FAILURES: list[tuple[str, str]] = []
_GITHUB_ACTIONS_FAILURE_KEYS: set[tuple[str, str]] = set()
_GITHUB_ACTIONS_FAILURE_LIMIT = 10


def _github_actions_annotation_value(value: str) -> str:
    """Encode command delimiters without rendering any test failure detail."""
    return quote(value, safe="/:._-")


def _append_github_actions_failure_ledger(nodeid: str, phase: str) -> None:
    """Append only a bounded annotation to the protected runner-temp ledger."""
    ledger_name = os.environ.get("CI_PYTEST_FAILURE_LEDGER", "")
    runner_temp_name = os.environ.get("RUNNER_TEMP", "")
    if not ledger_name or not runner_temp_name or not hasattr(os, "O_NOFOLLOW"):
        return
    ledger = Path(ledger_name)
    private_directory = ledger.parent
    runner_temp = Path(runner_temp_name)
    directory_suffix = private_directory.name.removeprefix("my-pa-fast-ledger.")
    ledger_suffix = ledger.name.removeprefix("failures.")
    if (
        not ledger.is_absolute()
        or not runner_temp.is_absolute()
        or private_directory.parent != runner_temp
        or not private_directory.name.startswith("my-pa-fast-ledger.")
        or len(directory_suffix) != 8
        or not directory_suffix.isalnum()
        or not ledger.name.startswith("failures.")
        or len(ledger_suffix) != 8
        or not ledger_suffix.isalnum()
        or phase not in {"setup", "call", "teardown", "collection"}
        or not nodeid.startswith("tests/")
    ):
        return
    annotation = f"::error title=pytest failed::phase={phase}; nodeid={nodeid}\n".encode()
    if len(annotation) > 1024:
        return
    try:
        directory = _GITHUB_ACTIONS_OS_LSTAT(private_directory)
        pathname = _GITHUB_ACTIONS_OS_LSTAT(ledger)
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != _GITHUB_ACTIONS_OS_GETEUID()
            or stat.S_IMODE(directory.st_mode) != 0o700
            or not stat.S_ISREG(pathname.st_mode)
            or pathname.st_uid != _GITHUB_ACTIONS_OS_GETEUID()
            or stat.S_IMODE(pathname.st_mode) != 0o600
            or pathname.st_nlink != 1
        ):
            return
        descriptor = _GITHUB_ACTIONS_OS_OPEN(
            ledger, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        try:
            opened = _GITHUB_ACTIONS_OS_FSTAT(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_uid != _GITHUB_ACTIONS_OS_GETEUID()
                or stat.S_IMODE(opened.st_mode) != 0o600
                or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (pathname.st_dev, pathname.st_ino)
            ):
                return
            if _GITHUB_ACTIONS_OS_WRITE(descriptor, annotation) != len(annotation):
                return
        finally:
            _GITHUB_ACTIONS_OS_CLOSE(descriptor)
    except OSError:
        return


def _queue_github_actions_failure(nodeid: str, phase: str) -> None:
    """Emit the first failures now and retain them for session-end replay."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    failure = (
        _github_actions_annotation_value(nodeid)[:512],
        _github_actions_annotation_value(phase)[:64],
    )
    if failure in _GITHUB_ACTIONS_FAILURE_KEYS:
        return
    _GITHUB_ACTIONS_FAILURE_KEYS.add(failure)
    if len(_GITHUB_ACTIONS_FAILURES) < _GITHUB_ACTIONS_FAILURE_LIMIT:
        _GITHUB_ACTIONS_FAILURES.append(failure)
        _append_github_actions_failure_ledger(*failure)
        print(f"::error title=pytest failed::phase={failure[1]}; nodeid={failure[0]}", flush=True)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Annotate failed setup, call, and teardown reports only on Actions."""
    if report.failed and report.when in {"setup", "call", "teardown"}:
        _queue_github_actions_failure(report.nodeid, report.when)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Annotate a failed collection without emitting its failure detail."""
    if report.failed:
        _queue_github_actions_failure(report.nodeid, "collection")


def pytest_sessionstart(session: pytest.Session) -> None:
    """Discard any retained report identifiers before a new test session."""
    del session
    _GITHUB_ACTIONS_FAILURES.clear()
    _GITHUB_ACTIONS_FAILURE_KEYS.clear()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Replay bounded failures and report any suppressed count at session end."""
    del session
    try:
        if os.environ.get("GITHUB_ACTIONS") != "true":
            return
        for nodeid, phase in _GITHUB_ACTIONS_FAILURES:
            print(f"::error title=pytest failed::phase={phase}; nodeid={nodeid}")
        suppressed = len(_GITHUB_ACTIONS_FAILURE_KEYS) - len(_GITHUB_ACTIONS_FAILURES)
        if suppressed > 0:
            print(
                "::error title=pytest failed::phase=summary; "
                f"additional_unique_failures={suppressed}"
            )
        if exitstatus != 0 and not _GITHUB_ACTIONS_FAILURE_KEYS:
            print(f"::error title=pytest failed::phase=session; exitstatus={int(exitstatus)}")
    finally:
        _GITHUB_ACTIONS_FAILURES.clear()
        _GITHUB_ACTIONS_FAILURE_KEYS.clear()


# Operational scripts execute with this directory on sys.path. Architecture
# tests import them by file path and reproduce that same import environment.
OPS_NAS = str(Path(__file__).resolve().parents[1] / "ops/nas")
if OPS_NAS not in sys.path:
    sys.path.insert(0, OPS_NAS)

#: One fixed instant, so every disclosure in a test is comparable.
WHEN = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)

#: The limits `D-24` makes the configuration defaults, as the application
#: receives them. Restated here rather than imported from settings, so a test
#: about a *changed* limit changes something the production default does not.
DEFAULT_LIMITS = EffectiveLimits(
    max_page_size=200,
    default_page_size=50,
    max_fetch_bytes=8 * 1024 * 1024,
    max_enrollment_depth=0,
)


#: The two subject prefixes the evidence model can be walked back from, written
#: out here rather than imported from `infrastructure.persistence.reveal`: a fake
#: that read the implementation's own map would agree with it however that map
#: changed, which is the one thing a fake must not do.
_REVEALABLE: Final[dict[IdKind, RevealSubjectKind]] = {
    IdKind.CAPTURE: RevealSubjectKind.CAPTURE,
    IdKind.ASSERTION: RevealSubjectKind.ASSERTION,
}


def _revealable_kind(subject_id: str) -> RevealSubjectKind | None:
    """The subject kind this identifier names, or `None` for one not covered."""
    kind, _ = parse_identifier(subject_id)
    return _REVEALABLE.get(kind)


def _evidence_state(
    versions: tuple[RevealedVersion, ...],
    spans: tuple[RevealedSpan, ...],
    proposed: tuple[RevealedProposal, ...],
    accepted: tuple[RevealedAssertion, ...],
) -> tuple[EvidenceState, EvidenceGap | None]:
    """Which of the three answers the rows in hand support, in the same order.

    Evidence first, then the derivation gap, then `no_evidence` — restated here
    rather than imported for the reason `_REVEALABLE` is restated: a fake that
    called the implementation's own decision would agree with it by
    construction, and the ordering is exactly what the tests are about.
    """
    if spans or proposed or accepted:
        return EvidenceState.EVIDENCE, None
    if not all(version.derivation_is_complete for version in versions):
        return EvidenceState.UNAVAILABLE, EvidenceGap.DERIVATION_HAS_NOT_COMPLETED
    return EvidenceState.NO_EVIDENCE, None


@dataclass(frozen=True)
class _MemorySubmission:
    """One row of `relationship_memory_submissions`, as the fake needs it.

    The five columns a replay is answered from, and no more. It carries the
    payload digest rather than the request, because that is what the unique
    index and `replay_for` actually compare — a fake holding the request could
    decide a replay on a field the server never looks at.
    """

    payload_sha256: str
    memory_id: str
    memory_version_id: str
    aggregate_version: int
    lifecycle_state: MemoryLifecycle
    server_received_at: datetime


@dataclass
class _MeetingAttendeeRow:
    """One stored attendee relation; `removed_at` is its only mutable column."""

    attendee_id: str
    meeting_id: str
    attendee: NormalizedAttendee
    added_at: datetime
    removed_at: datetime | None = None


@dataclass
class _MeetingAttachmentRow:
    """One stored attachment relation; `removed_at` is its only mutable column."""

    attachment_id: str
    meeting_id: str
    document_id: str
    added_at: datetime
    removed_at: datetime | None = None


class _WorldLock:
    """A `threading.Lock` a `deepcopy` of the `World` copies as a fresh lock.

    Several suites run each case against `deepcopy(scene.world)`; a bare lock
    cannot be copied (`cannot pickle '_thread.lock'`), and a copied world must
    never share its lock with the original anyway.
    """

    __slots__ = ("_lock",)

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self) -> bool:
        return self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()

    def __copy__(self) -> _WorldLock:
        return _WorldLock()

    def __deepcopy__(self, _memo: dict[int, object]) -> _WorldLock:
        return _WorldLock()


@dataclass
class ProjectReportsWorld:
    """The WP3P project-report rows a FAST world holds, keyed `(principal_id, ...)`.

    Mirrors the revision's guards the S4 and S5 services rely on, refusing
    each with `ProjectReportsWriteRefusedError` and the SQLSTATE and constraint
    (or guard trigger) name the database refuses it with
    (`tests/database/test_project_reports_fake_parity.py` holds the two to the
    same answers): every table is append-only (a duplicate key is refused); one
    first revision per source and one first derivation per snapshot; a row
    supersedes only an existing row of its own source or snapshot, at most once
    (B1); a derivation is an `ingest` exactly when it supersedes nothing, and
    names a snapshot of its source and a binding revision of its source and
    Project; a new binding pointer names an unsuperseded revision (N2) and
    moves only to the revision superseding its own, and at most one pointer per
    Project is `active`; a cross-check keeps its sides in their roles (N1); a
    record identity is get-or-create; current derivations are the ones nothing
    supersedes.

    WP3P-S4 (the S3 R2 carry-over a) mirrors the children of a derivation, in
    the order the repository sends them (row roles, lines, values, stated
    totals; per row its CHECKs in name order, then its key, then its foreign
    keys): duplicate row-role, line, line-value and stated-total keys; a row
    role with no raw row or of another snapshot; a line on a non-detail row,
    outside its derivation's view, or naming a record of another Project or
    family; a malformed `group_path`, a header without its level and key, a
    parent header not before its row, a row reason off a malformed row; a
    value typed from empty text or untyped from parseable text, a text value
    that is not its raw text, a reason with no text; a stated total whose
    `match` values differ, `both_empty` or unchecked with values, checked
    exactly when additive, its scope against its row and group; a cross-check
    `match` whose values differ or an unchecked one with values; and the
    derivation's quarantine CHECKs (reason, completeness, reconciliation,
    role-count names, adapter unless the signature is unknown).

    Deliberately left unmirrored, each unreachable through the typed port or
    owned by a later slice: the identifier and token shape regexes and the
    closed IN-lists (the records carry ids the services issue and `StrEnum`
    members); `a_line_value_is_held_only_by_its_kinds_column` (the repository
    places every value in its kind's column, so a port write cannot break it);
    `a_derivation_adapter_is_whole` and `a_derivation_view_belongs_to_its_family`
    (the S5 handler writes the registry's own adapter triples); the line
    CHECKs on identity, degradation, status class and identifier suffix, and
    the length bounds on texts and project numbers (the S5 handler and the S1
    domain own those values; the database stays the authority and the S5 DB
    tier exercises them).
    """

    revisions: dict[tuple[str, str], ProjectReportBindingRevisionRecord] = field(
        default_factory=dict
    )
    declarations: dict[tuple[str, str, str], ProjectReportFilterDeclarationRecord] = field(
        default_factory=dict
    )
    bindings: dict[tuple[str, str], ProjectReportBindingRecord] = field(default_factory=dict)
    snapshots: dict[tuple[str, str], ProjectReportSnapshotRecord] = field(default_factory=dict)
    rows: dict[tuple[str, str], tuple[ProjectReportRowRecord, ...]] = field(default_factory=dict)
    derivations: dict[tuple[str, str], ProjectReportDerivationRecord] = field(default_factory=dict)
    row_roles: dict[tuple[str, str], tuple[ProjectReportRowRoleRecord, ...]] = field(
        default_factory=dict
    )
    lines: dict[tuple[str, str], tuple[ProjectReportLineRecord, ...]] = field(default_factory=dict)
    stated_totals: dict[tuple[str, str], tuple[ProjectReportStatedTotalRecord, ...]] = field(
        default_factory=dict
    )
    records: dict[tuple[str, str], ProjectReportRecordEntry] = field(default_factory=dict)
    cross_checks: dict[tuple[str, str, str, str], ProjectReportCrossCheckRecord] = field(
        default_factory=dict
    )


@dataclass
class World:
    """Everything the fake repositories know, in one mutable place."""

    sources: dict[str, ConfiguredSource] = field(default_factory=dict)
    objects: dict[str, str] = field(default_factory=dict)
    enrollments: list[Enrollment] = field(default_factory=list)
    #: The enumerated object set of each enrollment, which is what
    #: `record_scope` writes and what `coverage`'s denominator counts. Empty for
    #: an enrollment nothing enumerated, which the real writer refuses to create.
    scopes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: The adapters `UnitOfWork.providers` answers with. Held here rather than
    #: on the service, because the real lookup is bound to the transaction.
    providers: SourceProviders = field(default_factory=lambda: FakeProviders())
    jobs: dict[str, tuple[str, SourceStatusState]] = field(default_factory=dict)
    outcomes: dict[str, dict[str, ExtractionStatus]] = field(default_factory=dict)
    limitations: dict[str, tuple[AggregateLimitation, ...]] = field(default_factory=dict)
    records: dict[tuple[str, str], KnowledgeRecord] = field(default_factory=dict)
    searches: dict[str, SearchOutcome] = field(default_factory=dict)
    #: Fingerprints of accepted enrollment requests, by idempotency key, so the
    #: fake can tell a retry from a conflict the way the unique constraint does.
    keys: dict[str, str] = field(default_factory=dict)
    #: The capture plane. `captures` is identity only — no current-version
    #: pointer and no lifecycle column, because the table has neither — and the
    #: current version is derived from `capture_versions` exactly as the writer
    #: derives it. `capture_keys` is the fake's stand-in for the unique index on
    #: `capture_submissions (principal_id, idempotency_key)` — per-principal
    #: since `PKL-MYPA-D-WP03-001`, so the same key held by two principals is two
    #: independent admissions and never a replay; a fake that decided that some
    #: other way would let a test prove a behaviour the constraint does not give.
    captures: dict[str, tuple[str, datetime, str | None]] = field(default_factory=dict)
    #: Append-only display labels, newest last. Not capture text.
    capture_labels: dict[str, list[str]] = field(default_factory=dict)
    capture_versions: list[CaptureVersion] = field(default_factory=list)
    capture_receipts: dict[str, CaptureReceipt] = field(default_factory=dict)
    capture_keys: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    #: CRL-WP-03: the fake's append-only lifecycle ledger and its receipts,
    #: keyed by `(principal, idempotency key)` like the store's unique index.
    capture_lifecycle_events: list[CaptureLifecycleEvent] = field(default_factory=list)
    capture_lifecycle_receipts: dict[tuple[str, str], CaptureLifecycleReceipt] = field(
        default_factory=dict
    )
    #: Uncommitted lifecycle writes. The fake store appends here, and
    #: `FakeUnitOfWork` publishes them only when the block ends normally, the
    #: same way `FakeRecordEventStager` publishes drafts.
    capture_lifecycle_pending_events: list[CaptureLifecycleEvent] = field(default_factory=list)
    capture_lifecycle_pending_receipts: dict[tuple[str, str], CaptureLifecycleReceipt] = field(
        default_factory=dict
    )
    #: Metadata-only synthetic evidence authority used by Work mutation tests.
    #: Values are partitioned exactly like the production metadata query.
    work_evidence_refs: set[tuple[str, str]] = field(default_factory=set)
    #: Every admission request the store was *asked* to perform, in order, whether
    #: it was created, replayed, or refused. Recorded rather than derived from the
    #: rows above because two claims need the request itself: which transport the
    #: composition root vouched for (WP-10 records it on the submission), and
    #: whether a refused transport request reached the store at all — a question
    #: "no version was written" cannot answer, since a replay writes none either.
    capture_admissions: list[CaptureAdmissionRequest] = field(default_factory=list)
    #: The evidence plane, as the three collections a reveal traverses. Keyed by
    #: `version_id` because that is what the rows are keyed by: a span is
    #: measured against a version, a proposal is derived from one, and an
    #: assertion is promoted from a proposal on one. `derivation_states` is the
    #: `capture_stage_results` row for the proposal-persisting stage, absent when
    #: that stage has not run — which is the distinction the fake exists to make
    #: reachable, since "no evidence" and "the derivation has not finished" are
    #: the same empty collections and different answers.
    capture_spans: dict[str, tuple[RevealedSpan, ...]] = field(default_factory=dict)
    capture_proposals: dict[str, tuple[RevealedProposal, ...]] = field(default_factory=dict)
    capture_assertions: dict[str, tuple[RevealedAssertion, ...]] = field(default_factory=dict)
    derivation_states: dict[str, ProcessingState] = field(default_factory=dict)
    #: PC-CM-IMP-WP04's Constraint Management read plane, as the three
    #: collections the six reads traverse. Keyed by the pair the real statements
    #: are partitioned by, so a Project or a Constraint another Principal owns is
    #: answered exactly as an absent one -- which is the whole of what this fake
    #: exists to make reachable. Nothing here derives a flag: Overdue, Due Soon,
    #: In My Court, the recent windows, the grouping and the overview formulas
    #: are `application.constraints`'s, and a fake that computed one would let a
    #: test prove something the read service does not do.
    constraint_settings: dict[tuple[str, str], ConstraintProjectSettings] = field(
        default_factory=dict
    )
    #: PC-CM-RUN01-WP05. The Projects the synthetic Constraint plane owns.
    #:
    #: Held beside `projects` rather than in it, and the reason is the fixture
    #: rather than the product. In PostgreSQL there is one `projects` table and
    #: a settings row cannot name a Project absent from it -- which is exactly
    #: what `tests/database/test_project_controls_configure_persistence.py`
    #: proves. Here, the scene seeds four Constraint Projects for the capability
    #: sweeps to name, and putting them in `projects` would make every
    #: `continuity.projects` listing, keyset page and count in this repository
    #: answer with four rows no test asked for. So the Constraint unit of work
    #: reads the union of the two, and the Continuity plane reads only its own.
    constraint_projects: list[Project] = field(default_factory=list)
    #: PC-CM-RUN01-WP05. The settings-configure receipt ledger, append-only and
    #: keyed by `(principal_id, idempotency_key)` exactly as the stored partial
    #: unique index is -- the fake enforces that uniqueness itself, because it
    #: is what separates a replay from a conflict.
    constraint_settings_history: list[tuple[str, ConstraintProjectSettingsHistoryEntry]] = field(
        default_factory=list
    )
    project_constraints: dict[tuple[str, str], PersistedConstraintRecord] = field(
        default_factory=dict
    )
    constraint_categories: dict[tuple[str, str], tuple[ConstraintCategoryRow, ...]] = field(
        default_factory=dict
    )
    #: The mutation plane's four ledgers (PC-CM-IMP-WP07), so the twelve
    #: authoring capabilities can be driven over the three transports here
    #: exactly as the six reads are. Flat collections keyed by the partition the
    #: real statements use; the receipts are append-only in this fake for the
    #: same reason the real tables are, which is what makes a replay lookup mean
    #: anything.
    constraint_revisions: dict[tuple[str, str, int], ConstraintRevision] = field(
        default_factory=dict
    )
    constraint_history: list[tuple[str, ConstraintHistoryEntry]] = field(default_factory=list)
    constraint_category_history: list[tuple[str, ConstraintCategoryHistoryEntry]] = field(
        default_factory=list
    )
    constraint_relationships: list[tuple[str, ConstraintRelationship]] = field(default_factory=list)
    review_cases: list[ReviewCase] = field(default_factory=list)
    review_decisions: list[ReviewDecision] = field(default_factory=list)
    #: The managed-document plane (WP-27, reachable behind a capability seat since
    #: WP-28). Flat lists for the reason the continuity ones are: this fake's only
    #: job is the partition predicate and the version chain, and a list a filter
    #: runs over is the clearest place to see one missing. `managed_keys` stands
    #: in for the unique index on `managed_document_submissions
    #: (owner_principal_id, idempotency_key)` — per-Principal, so the same key
    #: held by two Principals is two independent admissions and never a replay.
    #:
    #: **What this fake cannot prove, stated where it is built.** There is no
    #: `BEFORE UPDATE OR DELETE` trigger on a Python list, so immutability is a
    #: property of this class not writing and never of the storage; and there is
    #: no unique constraint, so two concurrent writers producing one version is
    #: not demonstrable here. Both claims belong to `tests/database`, against a
    #: server that actually refuses.
    managed_documents: list[ManagedDocument] = field(default_factory=list)
    managed_versions: list[ManagedDocumentVersion] = field(default_factory=list)
    managed_keys: dict[tuple[str, str], tuple[str, ManagedDocumentReceipt]] = field(
        default_factory=dict
    )
    managed_states: dict[str, DocumentState] = field(default_factory=dict)
    #: Where the managed bytes are. On the `World` rather than on the service so
    #: that a test staging a document and the service reading one are looking at
    #: the same objects, and so a deep copy of the world (which is how the parity
    #: suite gives each transport its own) copies the bytes with the rows.
    managed_store: ManagedByteStore = field(default_factory=lambda: _ManagedBytes())
    #: The continuity plane (WP-11). Held as flat lists because the fake's whole
    #: job is the partition predicate, and a list a filter runs over is the
    #: clearest place to see one missing. `commitments`, `continuity_tasks` and
    #: `continuity_decisions` feed the Pulse *derivation*, which the fake runs
    #: through the same pure function the SQL repository runs — so a test cannot
    #: pass here against a derivation the store would not reproduce.
    situations: list[Situation] = field(default_factory=list)
    projects: list[Project] = field(default_factory=list)
    project_history: list[ProjectHistoryEntry] = field(default_factory=list)
    project_situations: list[tuple[str, str, str, str]] = field(default_factory=list)
    project_entity_links: list[ProjectEntityLink] = field(default_factory=list)
    commitments: list[Commitment] = field(default_factory=list)
    continuity_tasks: list[ContinuityTask] = field(default_factory=list)
    continuity_decisions: list[ContinuityDecision] = field(default_factory=list)
    authoring_keys: dict[tuple[str, str], AuthoringReceipt] = field(default_factory=dict)
    framed_obligations: list[FramedObligation] = field(default_factory=list)
    #: The WP-TM-01/02 task-management plane's own rows (WP-TM-03 reads them).
    #: Named `tasks_v2`/`task_history_v2` rather than `tasks`/`task_history`,
    #: which would collide with nothing declared on `World` today but would
    #: read as though it were the same plane `continuity_tasks` above already
    #: names — it is not: `domain.task.task.Task` is the richer per-task model
    #: WP-TM-01's own module docstring describes as growing deliberately apart
    #: from `situation.continuity.Task`'s two-state shape, over the same
    #: `knowledge.tasks` row but reached through a different repository. Flat
    #: lists for the same reason every other plane on `World` is one: the
    #: fake's whole job is the partition predicate, and a list a filter runs
    #: over is the clearest place to see one missing.
    tasks_v2: list[TaskV2] = field(default_factory=list)
    task_history_v2: list[TaskHistoryEntry] = field(default_factory=list)
    task_bulk_operations: dict[tuple[str, str], TaskBulkOperation] = field(default_factory=dict)
    task_comments: list[TaskComment] = field(default_factory=list)
    commitments_v2: list[CommitmentV2] = field(default_factory=list)
    commitment_history_v2: list[CommitmentHistoryEntry] = field(default_factory=list)
    current_counterparties: set[tuple[str, str]] = field(default_factory=set)
    dismissed_pulse_ids: set[str] = field(default_factory=set)
    audit: list[AuditEvent] = field(default_factory=list)
    #: Insert-only context-run metadata. The fake cannot prove the server
    #: trigger; that belongs to the schema tier. What it can prove is that the
    #: application wrote identifiers and digests and never the query or excerpt.
    context_runs: list[ContextRunRecord] = field(default_factory=list)
    preference_events: list[ContextPreferenceEvent] = field(default_factory=list)
    preference_current: dict[tuple[str, str, str], ContextPreferenceCurrent] = field(
        default_factory=dict
    )
    preference_keys: dict[tuple[str, str], str] = field(default_factory=dict)
    canvas_workspaces: dict[tuple[str, str | None, str | None], CanvasWorkspaceRecord] = field(
        default_factory=dict
    )
    goodnotes_work: dict[tuple[str, str, str], GoodNotesPageWork] = field(default_factory=dict)
    goodnotes_proposals: dict[tuple[str, str], GoodNotesSemanticProposal] = field(
        default_factory=dict
    )
    goodnotes_rasters: dict[tuple[str, str], GoodNotesPageRaster] = field(default_factory=dict)
    intelligence: InMemoryIntelligenceStore = field(default_factory=InMemoryIntelligenceStore)
    #: The general report plane (Reports Modernization WP02): stored results by
    #: (principal, publish key) and stored versions by (principal, report id).
    general_report_receipts: dict[tuple[str, str], PublicationResult] = field(default_factory=dict)
    general_report_versions: dict[tuple[str, str], StoredReportVersion] = field(
        default_factory=dict
    )
    #: WP03: every version of a report, oldest first (the head view above holds
    #: the root, which is the truth for state, head and revision); the
    #: lifecycle events; the update receipts by (principal, key); the lifecycle
    #: receipts by (principal, operation, key).
    general_report_ledger: dict[tuple[str, str], list[StoredReportVersion]] = field(
        default_factory=dict
    )
    general_report_events: dict[tuple[str, str], list[ReportLifecycleEventRecord]] = field(
        default_factory=dict
    )
    general_report_update_receipts: dict[tuple[str, str], UpdateResult] = field(
        default_factory=dict
    )
    general_report_lifecycle_receipts: dict[tuple[str, str, str], LifecycleResult] = field(
        default_factory=dict
    )
    #: WP05b: each report's hold ledger, oldest first, by (principal, report).
    general_report_hold_events: dict[tuple[str, str], list[ReportHoldEventRecord]] = field(
        default_factory=dict
    )
    #: WP05b W3: each owner's retention policy history, oldest first, by principal.
    general_report_retention_events: dict[str, list[RetentionPolicyEventRecord]] = field(
        default_factory=dict
    )
    #: WP06: transfer sessions by id, their chunk ledgers, and the lock that
    #: stands in for the per-owner begin advisory lock.
    report_transfer_sessions: dict[str, TransferSession] = field(default_factory=dict)
    report_transfer_chunks: dict[str, list[TransferChunk]] = field(default_factory=dict)
    report_transfer_lock: _WorldLock = field(
        default_factory=lambda: _WorldLock(), repr=False, compare=False
    )
    #: The relationship-intelligence entity plane. Flat lists for the reason
    #: every other plane on `World` is one: the fake's whole job is the
    #: partition predicate, and a list a filter runs over is the clearest place
    #: to see one missing.
    #:
    #: **What this fake cannot prove.** There is no CHECK constraint on a
    #: Python list, so the closed-set, effective-dating, and redirect
    #: invariants are proved by the domain dataclasses here and by the server
    #: in `tests/database` — never by this class. What it can prove is that a
    #: read filters by Principal first and that a write refuses an entity
    #: reference the acting Principal does not hold, which is the cross-
    #: partition false join the plane exists to avoid.
    entities: list[Entity] = field(default_factory=list)
    entity_identifiers: list[ExternalIdentifier] = field(default_factory=list)
    entity_aliases: list[EntityAlias] = field(default_factory=list)
    #: RI-ENT-WP-06b's six Entity-bound families. No fixture in this in-memory
    #: `World` populates them (only `tests/database`'s SQL-backed fixtures
    #: write these families directly, per the campaign document's "no live
    #: write path exists yet" note) -- they exist here only so `_Entities`
    #: satisfies `EntitiesRepository`'s accessor methods for these families,
    #: which every merge preview now calls unconditionally.
    entity_names: list[EntityName] = field(default_factory=list)
    entity_organization_profiles: list[EntityOrganizationProfile] = field(default_factory=list)
    entity_addresses: list[EntityAddress] = field(default_factory=list)
    entity_communication_methods: list[EntityCommunicationMethod] = field(default_factory=list)
    entity_project_participations: list[EntityProjectParticipation] = field(default_factory=list)
    entity_person_organization_affiliations: list[PersonOrganizationAffiliation] = field(
        default_factory=list
    )
    entity_observations: list[EntityObservation] = field(default_factory=list)
    entity_proposals: list[EntityProposal] = field(default_factory=list)
    #: The exact records each proposal rests on. A real field since `WP-RI-B-05`
    #: put the five proposal-plane methods on `_Entities`: they were a subclass
    #: in `tests/unit/` while `tests/conftest.py` was frozen for the worker that
    #: needed them, and the links lived on an attribute stapled to `World` from
    #: outside. One fake and one field, so a test that reaches `propose` through
    #: `FakeUnitOfWork(world).entities` finds the methods rather than a
    #: `NotImplementedError`.
    entity_proposal_evidence: list[EntityProposalEvidenceLink] = field(default_factory=list)
    #: The Entity plane's own review decision ledger, which is what a case's
    #: `review_version` is the count of. Separate from `review_decisions` because
    #: they are two tables about two subjects, exactly as they are in the schema.
    entity_review_decisions: list[EntityProposalReviewDecision] = field(default_factory=list)
    #: The Relationship Memory producer's two tables (`WP-RI-B-05`). Flat lists
    #: for the reason every other ledger here is one: this fake's whole job is
    #: the partition predicate and the shape, and a list a filter runs over is
    #: the clearest place to see one of them missing. They are separate fields
    #: from `entity_proposals` because they are a different plane's tables about
    #: a different subject, exactly as they are in the schema.
    relationship_memory_proposals: list[RelationshipMemoryProposal] = field(default_factory=list)
    relationship_memory_proposal_evidence: list[MemoryProposalEvidence] = field(
        default_factory=list
    )
    relationship_write_requests: dict[tuple[str, str, str], tuple[str, WriteRequestResult]] = field(
        default_factory=dict
    )
    producer_origins: dict[str, ProducerOrigin] = field(default_factory=dict)
    entity_merges: list[EntityMergeRecord] = field(default_factory=list)
    #: The entity plane's three ledgers, shared by every writer on it. Flat
    #: lists for the reason the entity ones are: the fake's only job is the
    #: partition predicate, the unique key and the guarded version, and a list a
    #: filter runs over is the clearest place to see one of them missing.
    #:
    #: **One list of `EntityMutationEvent` rather than one list per writer.**
    #: The directed writes held their own list of raw dicts until integration,
    #: which shared a field name with this one and produced a single list of two
    #: shapes; every reader then had to guess which. There is one ledger in the
    #: schema and there is one here, so a reader that works for one writer works
    #: for all of them, and the idempotency unique
    #: `(principal_id, capability, idempotency_key)` is arbitrated in one place.
    entity_mutation_events: list[EntityMutationEvent] = field(default_factory=list)
    entity_resolution_decisions: list[EntityResolutionDecision] = field(default_factory=list)
    entity_fact_evidence_links: list[EntityFactEvidenceLink] = field(default_factory=list)
    #: RI-ENT-WP-07's two assertion tables, whose port surface RI-ENT-WP-08
    #: declared. Flat lists on `entity_fact_evidence_links`' own terms -- the
    #: table this pair mirrors -- because this fake's job is the partition
    #: predicate and the row shape, and a list a filter runs over is the
    #: clearest place to see either one missing. Separate fields because they
    #: are two tables about two subjects, exactly as they are in the schema.
    entity_assertions: list[EntityAssertion] = field(default_factory=list)
    entity_assertion_evidence: list[EntityAssertionEvidence] = field(default_factory=list)
    entity_assignments: list[Assignment] = field(default_factory=list)
    entity_relationships: list[EntityRelationship] = field(default_factory=list)
    #: The entity plane's mutation ledger (WP-RI-A-02), keyed the way the server
    #: keys it: `one_entity_mutation_per_key_and_capability` is
    #: `(principal_id, capability, idempotency_key)`, so a key spent again under
    #: a different capability is an independent write and never a replay, and the
    #: same key held by two Principals likewise. A fake that keyed it any other
    #: way would let a test prove a behaviour the constraint does not give.
    #: The digest travels with the receipt because it is what decides a replay
    #: from a conflict.
    entity_mutations: dict[tuple[str, str, str], tuple[str, EntityMutationReceipt]] = field(
        default_factory=dict
    )
    #: Capture spans a governed entity write may cite as evidence, partitioned
    #: exactly like the production join. Held as `(principal_id, span_id)` pairs
    #: rather than reconstructed from `capture_spans` above, for the reason
    #: `work_evidence_refs` is held that way: the production check walks
    #: `capture_spans -> capture_versions -> captures.owner_principal_id`, and a
    #: fake that rebuilt that walk would be asserting the join rather than the
    #: rule the join exists to enforce — that a span behind another Principal's
    #: capture answers exactly what an absent span answers.
    entity_evidence_spans: set[tuple[str, str]] = field(default_factory=set)
    #: The Relationship Memory plane (WP-RM-01). Flat lists again, and the same
    #: division the schema draws: `relationship_memories` is the aggregate — no
    #: statement on it, because the table has none — and every word the user
    #: wrote lives on `relationship_memory_versions`, which is only ever
    #: appended to. `relationship_memory_keys` stands in for the unique index on
    #: `relationship_memory_submissions (principal_id, idempotency_key)`, so the
    #: same key held by two Principals is two independent admissions and never a
    #: replay.
    #:
    #: **What this fake cannot prove.** There is no `BEFORE UPDATE OR DELETE`
    #: trigger on a Python list, so append-only is a property of
    #: `_RelationshipMemories` not writing and never of the storage; there is no
    #: unique constraint, so two concurrent writers producing one memory is not
    #: demonstrable here; and there is no `to_tsvector`, so `search` matches
    #: lexically rather than through the server's parser. All three belong to
    #: `tests/database` and `tests/schema`, against a server that actually
    #: refuses.
    relationship_memories: list[RelationshipMemory] = field(default_factory=list)
    relationship_memory_versions: list[RelationshipMemoryVersion] = field(default_factory=list)
    relationship_memory_links: list[MemoryContextLink] = field(default_factory=list)
    relationship_memory_keys: dict[tuple[str, str], _MemorySubmission] = field(default_factory=dict)
    #: WP-MTG-04's Meeting records plane (plan D-31), keyed by the pair the real
    #: statements are partitioned by -- `(principal_id, id)` -- so another
    #: Principal's row is answered exactly as an absent one. The write-request
    #: ledger is keyed by its primary key `(principal_id, capability,
    #: idempotency_key)`. Test infrastructure only: every Meeting claim that
    #: rests on the database (locks, triggers, keys, FTS) is proved against a
    #: real server in `tests/database`, `tests/concurrency` and the E-nn scenarios.
    meeting_series: dict[tuple[str, str], MeetingSeriesView] = field(default_factory=dict)
    meetings: dict[tuple[str, str], MeetingRecord] = field(default_factory=dict)
    meeting_attendees: dict[tuple[str, str], _MeetingAttendeeRow] = field(default_factory=dict)
    meeting_attachments: dict[tuple[str, str], _MeetingAttachmentRow] = field(default_factory=dict)
    meeting_history: dict[tuple[str, str], MeetingHistoryView] = field(default_factory=dict)
    meeting_note_versions: dict[tuple[str, str], MeetingNoteRecord] = field(default_factory=dict)
    meeting_prep_versions: dict[tuple[str, str], MeetingPrepRecord] = field(default_factory=dict)
    #: PREPLOOP WP2/WP3 prep plans, runs, items and the extraction ledger, each
    #: `(principal_id, record)` in insertion order. The append-only triggers, the
    #: content UNIQUE and the ledger key are proved in `tests/database`.
    prep_plans: list[tuple[str, PrepPlanRecord]] = field(default_factory=list)
    prep_runs: list[tuple[str, PrepRunRecord]] = field(default_factory=list)
    prep_items: list[tuple[str, PrepItemRecord]] = field(default_factory=list)
    prep_extractions: list[tuple[str, PrepExtractionRecord]] = field(default_factory=list)
    #: PREPLOOP WP4 grades and reviewer leases, `(principal_id, record)`. The
    #: partial UNIQUEs, the lease race and the record-ready join are proved in
    #: `tests/database`; a FAST world has no record-ready run.
    prep_grades: list[tuple[str, PrepGradeRecord]] = field(default_factory=list)
    prep_review_leases: list[tuple[str, PrepReviewLeaseRecord]] = field(default_factory=list)
    meeting_series_history: dict[tuple[str, str], MeetingSeriesHistoryView] = field(
        default_factory=dict
    )
    meeting_write_requests: dict[tuple[str, str, str], MeetingWriteRequestRecord] = field(
        default_factory=dict
    )
    #: Communications intelligence WP2 provider bindings, keyed
    #: `(principal_id, binding_id)` and `(principal_id, series_binding_id)`.
    meeting_provider_bindings: dict[tuple[str, str], MeetingProviderBindingRecord] = field(
        default_factory=dict
    )
    meeting_series_provider_bindings: dict[tuple[str, str], MeetingSeriesProviderBindingRecord] = (
        field(default_factory=dict)
    )
    #: WP3b ruling D8: the Principal of every binding-writer lock taken, in order.
    provider_binding_writer_locks: list[str] = field(default_factory=list)
    #: WP3b staging and reconciliation rows, keyed `(principal_id, id)`:
    #: publications by snapshot id, events by event id, marks by Meeting id,
    #: the latch by Principal, tombstones by the deleted binding's id.
    meeting_sync_publications: dict[tuple[str, str], MeetingSyncPublicationRecord] = field(
        default_factory=dict
    )
    meeting_sync_events: dict[tuple[str, str], MeetingSyncEventRecord] = field(default_factory=dict)
    meeting_provider_review_marks: dict[tuple[str, str], MeetingProviderReviewMarkRecord] = field(
        default_factory=dict
    )
    meeting_provider_reconciliation_passes: dict[str, MeetingProviderReconciliationPassRecord] = (
        field(default_factory=dict)
    )
    meeting_provider_key_tombstones: dict[tuple[str, str], MeetingProviderKeyTombstoneRecord] = (
        field(default_factory=dict)
    )
    #: WP3P project-report rows (`ProjectReportsWorld`).
    project_reports: ProjectReportsWorld = field(default_factory=ProjectReportsWorld)
    commits: int = 0
    rollbacks: int = 0
    #: WP-RE-01: Record Event drafts the fake units of work committed, in commit
    #: order. A draft staged in a block that raised never lands here.
    record_events: list[RecordEventDraft] = field(default_factory=list)
    #: Port failures a test wants raised, keyed by the method that should raise.
    failures: dict[str, PortError] = field(default_factory=dict)

    def fail(self, method: str) -> None:
        """Raise `World.failures[method]` when it is set."""
        failure = self.failures.get(method)
        if failure is not None:
            raise failure

    def add_source(
        self, *, classification: Classification = Classification.SYNTHETIC_TEST
    ) -> ConfiguredSource:
        source = ConfiguredSource(
            source_id=issue_identifier(IdKind.SOURCE),
            provider_kind=SourceProviderKind.FIXTURE,
            label="Synthetic source",
            classification=classification,
            configured_at=WHEN,
        )
        self.sources[source.source_id] = source
        return source

    def add_enrollment(
        self,
        *,
        source_id: str,
        principal_id: str,
        object_ids: tuple[str, ...] = (),
        root_object_id: str | None = None,
        media_types: tuple[str, ...] = ("text/markdown", "text/plain"),
        accepted_at: datetime = WHEN,
    ) -> Enrollment:
        enrollment = Enrollment(
            enrollment_id=issue_identifier(IdKind.ENROLLMENT),
            source_id=source_id,
            principal_id=principal_id,
            purpose=Purpose.BOUNDED_ENROLLMENT,
            scope=EnrollmentScope(object_ids=object_ids, root_object_id=root_object_id),
            media_types=media_types,
            policy_version="policy-v1",
            request_fingerprint="0" * 64,
            max_items=100,
            max_bytes=1_000_000,
            accepted_at=accepted_at,
        )
        self.enrollments.append(enrollment)
        for object_id in object_ids:
            self.objects[object_id] = source_id
        if root_object_id is not None:
            self.objects[root_object_id] = source_id
        # An accepted enrollment holds an enumerated set, because `record_scope`
        # refuses an empty one and its refusal rolls the acceptance back. A named
        # selector enumerates to what it named; a root selector's set is whatever
        # the test walking it recorded, and `scope_of` is how a test states one.
        self.scopes[enrollment.enrollment_id] = object_ids
        return enrollment

    def scope_of(self, enrollment_id: str, source_object_ids: tuple[str, ...]) -> None:
        """State the enumerated object set of an already-added enrollment.

        For a root selector, whose set is what the walk found rather than what
        the request named. Without it the fake reports `eligible == 0`, which is
        the state the real writer refuses to create.
        """
        self.scopes[enrollment_id] = source_object_ids

    def record_outcome(
        self, *, enrollment_id: str, source_object_id: str, status: ExtractionStatus
    ) -> None:
        self.outcomes.setdefault(enrollment_id, {})[source_object_id] = status


class _Sources(SourceRepository):
    def __init__(self, world: World) -> None:
        self._world = world

    def source(self, source_id: str) -> ConfiguredSource | None:
        self._world.fail("source")
        return self._world.sources.get(source_id)

    def source_of_object(self, source_object_id: str) -> str | None:
        self._world.fail("source_of_object")
        return self._world.objects.get(source_object_id)


class _Enrollments(EnrollmentRepository):
    def __init__(self, world: World) -> None:
        self._world = world

    def for_principal(self, principal_id: str) -> tuple[Enrollment, ...]:
        self._world.fail("for_principal")
        return tuple(e for e in self._world.enrollments if e.principal_id == principal_id)

    def accept(self, request: EnrollmentRequest) -> Acceptance:
        self._world.fail("accept")
        held = self._world.keys.get(request.idempotency_key)
        if held is not None:
            existing = next(e for e in self._world.enrollments if e.request_fingerprint == held)
            if held != request.fingerprint:
                raise EnrollmentConflictError(existing.enrollment_id)
            return Acceptance(enrollment=existing, created=False)
        enrollment = Enrollment(
            enrollment_id=issue_identifier(IdKind.ENROLLMENT),
            source_id=request.source_id,
            principal_id=request.principal_id,
            purpose=request.purpose,
            scope=request.scope,
            media_types=request.media_types,
            policy_version=request.policy_version,
            request_fingerprint=request.fingerprint,
            max_items=request.max_items,
            max_bytes=request.max_bytes,
            accepted_at=WHEN,
        )
        self._world.enrollments.append(enrollment)
        self._world.keys[request.idempotency_key] = request.fingerprint
        return Acceptance(enrollment=enrollment, created=True)

    def record_scope(self, enrollment_id: str, source_object_ids: Iterable[str]) -> int:
        """Record the enumerated set, refusing an empty one as the writer does.

        The refusal is the fake's, not decoration: `persistence.enrollment`
        raises `ValueError` for an empty set so that an unmeasurable enrollment
        rolls back rather than existing with a zero denominator, and a fake that
        accepted one would let a test prove a state the store cannot hold.
        """
        self._world.fail("record_scope")
        wanted = tuple(dict.fromkeys(source_object_ids))
        if not wanted:
            raise ValueError("an enrollment authorizes at least one object")
        held = self._world.scopes.get(enrollment_id, ())
        self._world.scopes[enrollment_id] = tuple(dict.fromkeys((*held, *wanted)))
        return len(self._world.scopes[enrollment_id])


class _Operations(OperationQueue):
    def __init__(self, world: World) -> None:
        self._world = world

    def enqueue(self, enrollment_id: str) -> str:
        self._world.fail("enqueue")
        operation_id = issue_identifier(IdKind.OPERATION)
        self._world.jobs[operation_id] = (enrollment_id, SourceStatusState.QUEUED)
        return operation_id

    def operation(self, operation_id: str, *, principal_id: str) -> Operation | None:
        self._world.fail("operation")
        found = self._world.jobs.get(operation_id)
        if found is None:
            return None
        enrollment_id, state = found
        # The queue is partitioned by Principal (WP-04), and the fake derives
        # that partition the way the schema does — transitively, through the
        # enrollment the job is about — rather than storing a second copy of it.
        # A job belonging to another Principal is `None` here for the same
        # reason the real statement's partition predicate matches no row, and it
        # is the same `None` an unknown operation gives.
        owner = next((e for e in self._world.enrollments if e.enrollment_id == enrollment_id), None)
        if owner is None or owner.principal_id != principal_id:
            return None
        return Operation(operation_id=operation_id, enrollment_id=enrollment_id, state=state)


class _Knowledge(KnowledgeRepository):
    def __init__(self, world: World) -> None:
        self._world = world

    def coverage(
        self,
        enrollment_id: str,
        *,
        observed_at: datetime,
        queued: int = 0,
    ) -> CoverageCounts:
        """Count the outcomes, over the denominator the enumerated set gives.

        `eligible` is `len(World.scopes[enrollment_id])`, which is what
        `coverage_for` reads out of `knowledge.enrollment_objects` rather than
        anything a caller states — the parameter is gone from the port. Only
        outcomes for objects in that set are counted, because
        `authorized_object` is membership of exactly those rows, so a test that
        records an outcome for an object outside the scope sees it excluded here
        for the same reason the database would exclude it.
        """
        self._world.fail("coverage")
        scope = self._world.scopes.get(enrollment_id, ())
        outcomes = {
            object_id: status
            for object_id, status in self._world.outcomes.get(enrollment_id, {}).items()
            if object_id in scope
        }
        processed = sum(1 for s in outcomes.values() if s is ExtractionStatus.EXTRACTED)
        quarantined = sum(1 for s in outcomes.values() if s is ExtractionStatus.QUARANTINED)
        unsupported = sum(1 for s in outcomes.values() if s is ExtractionStatus.UNSUPPORTED)
        return CoverageCounts(
            observed_at=observed_at,
            enrollment_id=enrollment_id,
            eligible=len(scope),
            queued=queued,
            processed=processed,
            quarantined=quarantined,
            unsupported=unsupported,
            limitations=self._world.limitations.get(enrollment_id, ()),
        )

    def corpus(self, principal_id: str, *, observed_at: datetime) -> CorpusCoverage:
        """Compose this Principal's stated coverages, and count what none of them reach.

        The members come from `self.coverage`, not from a second walk of the
        world, for the reason the SQL repository composes `coverage_for`: a fake
        that computed a corpus its own way could let a test pass against
        arithmetic the store would not reproduce.

        Two honest differences from the store, stated rather than glossed. The
        world's `objects` carry no kind, so `ENUMERABLE_KINDS` has nothing to
        filter here — a container is not a thing this fake can hold. And
        `objects_awaiting_an_outcome` counts distinct object identifiers across
        every held enrollment, which is exactly what the `count(distinct …)` in
        `corpus_coverage` counts.
        """
        self._world.fail("corpus")
        held = tuple(
            sorted(
                enrollment.enrollment_id
                for enrollment in self._world.enrollments
                if enrollment.principal_id == principal_id
            )
        )
        if not held:
            return CorpusCoverage(observed_at=observed_at, principal_id=principal_id)
        sources = {
            enrollment.source_id
            for enrollment in self._world.enrollments
            if enrollment.principal_id == principal_id
        }
        in_sources = {
            object_id
            for object_id, source_id in self._world.objects.items()
            if source_id in sources
        }
        enumerated = {
            object_id for enrollment in held for object_id in self._world.scopes.get(enrollment, ())
        }
        awaiting = {
            object_id
            for enrollment in held
            for object_id in self._world.scopes.get(enrollment, ())
            if self._world.outcomes.get(enrollment, {}).get(object_id) is None
        }
        return CorpusCoverage(
            observed_at=observed_at,
            principal_id=principal_id,
            enrollments=tuple(
                self.coverage(enrollment, observed_at=observed_at) for enrollment in held
            ),
            held_sources=len(sources),
            objects_in_held_sources=len(in_sources),
            objects_outside_every_enrollment=len(in_sources - enumerated),
            objects_awaiting_an_outcome=len(awaiting),
        )

    def scope_beyond_enrollment(self, principal_id: str, *, enrollment_id: str) -> bool:
        """Whether this Principal holds scope the named enrollment does not cover.

        The store's two conditions, reproduced rather than approximated: another
        enrollment of the same Principal, or an object of a held source that no
        enrollment of theirs enumerates.
        """
        self._world.fail("scope_beyond_enrollment")
        mine = [e for e in self._world.enrollments if e.principal_id == principal_id]
        if any(e.enrollment_id != enrollment_id for e in mine):
            return True
        enumerated = {
            object_id
            for enrollment in mine
            for object_id in self._world.scopes.get(enrollment.enrollment_id, ())
        }
        sources = {e.source_id for e in mine}
        return any(
            object_id not in enumerated
            for object_id, source_id in self._world.objects.items()
            if source_id in sources
        )

    def limitations(self, enrollment_id: str) -> tuple[AggregateLimitation, ...]:
        self._world.fail("limitations")
        return self._world.limitations.get(enrollment_id, ())

    def outcome_for_object(
        self, *, enrollment_id: str, source_object_id: str
    ) -> ExtractionStatus | None:
        self._world.fail("outcome_for_object")
        return self._world.outcomes.get(enrollment_id, {}).get(source_object_id)

    def search(self, request: SearchRequest, *, now: datetime) -> SearchOutcome:
        self._world.fail("search")
        outcome = self._world.searches.get(request.enrollment_id)
        if outcome is None:
            raise KeyError("this test did not stage a search result")
        return outcome

    def read(self, knowledge_id: str, *, enrollment_id: str) -> KnowledgeRecord | None:
        self._world.fail("read")
        return self._world.records.get((enrollment_id, knowledge_id))


class _Captures(CaptureRepository):
    """The capture plane, over a `World`.

    Three methods, and no update or delete — which is not restraint but the port:
    there is no such method to implement. What this fake *cannot* prove is that a
    stored version is immutable against a writer that does not go through the
    port, because a Python list has no trigger. That claim belongs to the
    `database` tier, against a server that actually refuses the `UPDATE`.

    The idempotency rule is reproduced rather than approximated: a key already
    held by *this principal* with the same payload digest returns the stored
    receipt and creates nothing, and a key so held with a different digest
    raises. Those are the two answers the unique index on
    `capture_submissions (principal_id, idempotency_key)` produces
    (`PKL-MYPA-D-WP03-001`), so a test about `QC-AC-031`/`QC-AC-032` at this
    tier is about the same rule the store enforces. Every read is partitioned
    by the caller's `principal_id` the way `partition_criterion` partitions the
    store's, so a foreign capture is indistinguishable from an absent one here
    too.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def admit(self, request: CaptureAdmissionRequest, *, principal_id: str) -> CaptureAdmission:
        self._world.fail("admit")
        self._world.capture_admissions.append(request)
        if request.principal_id != principal_id:
            # The same refusal the store makes: admission is bound to the
            # authenticated principal, never to one the payload carries
            # (MU-AC-02).
            raise CallerSuppliedPrincipalError("principal_id")
        held = self._world.capture_keys.get((principal_id, request.idempotency_key))
        if held is not None:
            digest, receipt_id = held
            if digest != request.payload_digest:
                raise CaptureConflictError("the idempotency key is bound to different content")
            return CaptureAdmission(
                receipt=self._world.capture_receipts[receipt_id], created=False, changed_fields=()
            )

        if request.capture_id is None:
            capture_id = issue_identifier(IdKind.CAPTURE)
            project_id = request.project_id
            self._world.captures[capture_id] = (
                request.principal_id,
                request.accepted_at,
                project_id,
            )
            number, supersedes, prior = 1, None, None
        else:
            capture_id = request.capture_id
            head = self._head(capture_id, principal_id=principal_id)
            if head is None:
                raise UnknownScopeError("the request names no stored capture")
            # CRL-WP-03 C-1: the store's revise fence, after ownership.
            if (
                _fake_lifecycle(self._world, capture_id, principal_id).state
                is CaptureLifecycleState.ARCHIVED
            ):
                raise CaptureWithdrawnError("an archived capture accepts no revision")
            project_id = self._world.captures[capture_id][2]
            number, supersedes = head.version_number + 1, head.version_id
            # WP-RE-08 (MR-04, mechanical): the same four facts the store's
            # widened head statement reads.
            prior = CaptureVersionFacts(
                classification=head.classification,
                processing_policy=head.processing_policy.value,
                client_created_at=head.client_created_at,
                occurred_at=head.occurred_at,
                character_count=head.content.character_count,
            )

        version = CaptureVersion(
            version_id=issue_identifier(IdKind.CAPTURE_VERSION),
            capture_id=capture_id,
            version_number=number,
            supersedes_version_id=supersedes,
            content=request.content,
            owner_principal_id=request.principal_id,
            classification=request.classification,
            processing_policy=request.processing_policy,
            idempotency_key=request.idempotency_key,
            correlation_id=request.correlation_id,
            audit_id=request.audit_id,
            client_created_at=request.client_created_at,
            server_received_at=request.server_received_at,
            occurred_at=request.occurred_at,
            accepted_at=request.accepted_at,
            # The store writes this from the server's own clock, which is a third
            # reading; here it is the accepted moment, because a fake has no
            # server clock to be different from. A test that needs the five to
            # differ needs the `database` tier.
            recorded_at=request.accepted_at,
            project_id=project_id,
        )
        self._world.capture_versions.append(version)
        receipt = CaptureReceipt(
            receipt_id=issue_identifier(IdKind.RECEIPT),
            capture_id=capture_id,
            version_id=version.version_id,
            version_number=number,
            idempotency_key=request.idempotency_key,
            content_sha256=request.content.digest,
            issued_at=request.accepted_at,
            project_id=project_id,
        )
        self._world.capture_receipts[receipt.receipt_id] = receipt
        self._world.capture_keys[(principal_id, request.idempotency_key)] = (
            request.payload_digest,
            receipt.receipt_id,
        )
        if request.capture_id is None and request.display_label is not None:
            self._world.capture_labels.setdefault(capture_id, []).append(request.display_label)
        changed_fields = capture_changed_fields(
            prior=prior,
            written=CaptureVersionFacts(
                classification=request.classification,
                processing_policy=request.processing_policy.value,
                client_created_at=request.client_created_at,
                occurred_at=request.occurred_at,
                character_count=request.content.character_count,
            ),
            label_recorded=request.capture_id is None and request.display_label is not None,
            project_bound=request.capture_id is None and request.project_id is not None,
        )
        return CaptureAdmission(receipt=receipt, created=True, changed_fields=changed_fields)

    def version(
        self, capture_id: str, *, version_id: str | None = None, principal_id: str
    ) -> CaptureVersion | None:
        self._world.fail("capture_version")
        if version_id is None:
            return self._head(capture_id, principal_id=principal_id)
        return next(
            (
                version
                for version in self._world.capture_versions
                if version.capture_id == capture_id
                and version.version_id == version_id
                and version.owner_principal_id == principal_id
            ),
            None,
        )

    def accepts_work_evidence_reference(self, reference: str, *, principal_id: str) -> bool:
        return (principal_id, reference) in self._world.work_evidence_refs

    def captures(
        self,
        *,
        limit: int,
        principal_id: str,
        lifecycle: CaptureLifecycleSelector = CaptureLifecycleSelector.ACTIVE,
        after: tuple[datetime, str] | None = None,
    ) -> tuple[CaptureSummary, ...]:
        self._world.fail("capture_page")
        summaries: list[CaptureSummary] = []
        for capture_id, (owner, created_at, project_id) in self._world.captures.items():
            if owner != principal_id:
                continue
            if not _fake_selected(self._world, capture_id, principal_id, lifecycle):
                continue
            head = self._head(capture_id, principal_id=principal_id)
            if head is None:
                continue
            summaries.append(
                CaptureSummary(
                    capture_id=capture_id,
                    owner_principal_id=owner,
                    created_at=created_at,
                    version_count=sum(
                        1 for v in self._world.capture_versions if v.capture_id == capture_id
                    ),
                    latest_version_id=head.version_id,
                    latest_version_number=head.version_number,
                    latest_recorded_at=head.recorded_at,
                    display_label=self._latest_label(capture_id),
                    project_id=project_id,
                )
            )
        # The real order: `created_at` descending, then `capture_id` ascending.
        summaries.sort(key=lambda s: s.capture_id)
        summaries.sort(key=lambda s: s.created_at, reverse=True)
        if after is not None:
            at, last = after
            summaries = [
                s
                for s in summaries
                if s.created_at < at or (s.created_at == at and s.capture_id > last)
            ]
        return tuple(summaries[:limit])

    def search(self, request: CaptureSearchRequest, *, principal_id: str) -> CaptureSearchOutcome:
        """Exact match over the versions this world holds.

        A whole-word containment test over the stored text, which is what the
        `simple` text-search configuration does at word granularity — no
        stemming and no stop-word removal, so `run` does not find `running` here
        either. What this fake **cannot** prove is that the server's plane
        behaves the same way: the configuration, the functional index, and the
        `strpos` confirmation are properties of PostgreSQL, and
        `tests/search_quality/test_capture_search.py` and
        `tests/search_quality/test_exact_confirmation_matrix.py` are where they
        are asserted against one — the second because the confirmation's
        agreement with the predicate is a per-query-form property that no
        example can stand in for. This exists so the application layer's
        limitation
        arithmetic and its no-content answer are provable on FAST.

        The scope is the same three conditions `capture_text_in_scope` applies:
        owned by the caller (`PKL-MYPA-D-WP03-001`), not superseded, and
        acknowledged by a receipt. Reproduced rather than approximated, for the
        reason the idempotency rule above is — and both counts below are taken
        over the caller's partition, exactly as `totals_statement` takes them,
        so the denominators cannot leak another principal's volume.
        """
        self._world.fail("capture_search")
        mine = [
            version
            for version in self._world.capture_versions
            if version.owner_principal_id == principal_id
            and _fake_selected(self._world, version.capture_id, principal_id, request.lifecycle)
        ]
        superseded = {
            version.supersedes_version_id
            for version in mine
            if version.supersedes_version_id is not None
        }
        acknowledged = {receipt.version_id for receipt in self._world.capture_receipts.values()}
        in_scope = [
            version
            for version in mine
            if version.version_id not in superseded and version.version_id in acknowledged
        ]
        terms = request.query.text.split()
        found = [
            version
            for version in in_scope
            if terms and all(term in version.content.text.lower().split() for term in terms)
        ]
        found.sort(key=lambda version: (version.recorded_at, version.version_id), reverse=True)
        return CaptureSearchOutcome(
            matches=tuple(
                CaptureSearchMatch(
                    capture_id=version.capture_id,
                    version_id=version.version_id,
                    version_number=version.version_number,
                    character_count=version.content.character_count,
                    recorded_at=version.recorded_at,
                    display_label=self._latest_label(version.capture_id),
                    project_id=version.project_id,
                )
                for version in found[: request.limit]
            ),
            searchable_versions=len(in_scope),
            stored_versions=len(mine),
            truncated=len(found) > request.limit,
        )

    def reveal(self, subject_id: str, *, principal_id: str) -> Reveal | None:
        """The evidence behind one subject, reproducing the rule and not the SQL.

        Three rules, each reproduced rather than approximated, because each is
        one this tier is meant to prove:

        * a subject kind outside the covered two is an `unavailable` reveal and
          never `None`, so "we do not cover that plane" cannot arrive as "no such
          thing";
        * a capture this principal does not own is `None`, the same value an
          absent one yields, so a foreign identifier maps nothing;
        * the state is decided from the rows in hand by the same three-way test
          the store's traversal applies — evidence first, then the derivation
          gap, and `no_evidence` only for a scope whose every version finished.

        What this fake **cannot** prove is that the real statements are scoped at
        the query rather than filtered afterwards. That claim is a property of
        the SQL and belongs to `tests/database/test_reveal_isolation.py`, against
        a server.
        """
        self._world.fail("reveal")
        kind = _revealable_kind(subject_id)
        if kind is None:
            return Reveal(
                subject_id=subject_id,
                subject_kind=None,
                state=EvidenceState.UNAVAILABLE,
                gap=EvidenceGap.SUBJECT_KIND_NOT_COVERED,
            )
        if kind is RevealSubjectKind.ASSERTION:
            return self._reveal_assertion(subject_id, principal_id=principal_id)
        owner = self._world.captures.get(subject_id, (None, None, None))[0]
        if owner != principal_id:
            return None
        versions = self._revealed_versions(subject_id, principal_id=principal_id)
        version_ids = [version.version_id for version in versions]
        spans = tuple(
            span
            for version_id in version_ids
            for span in self._world.capture_spans.get(version_id, ())
        )
        proposed = tuple(
            proposal
            for version_id in version_ids
            for proposal in self._world.capture_proposals.get(version_id, ())
        )
        accepted = tuple(
            assertion
            for version_id in version_ids
            for assertion in self._world.capture_assertions.get(version_id, ())
        )
        state, gap = _evidence_state(versions, spans, proposed, accepted)
        return Reveal(
            subject_id=subject_id,
            subject_kind=kind,
            state=state,
            gap=gap,
            capture_id=subject_id,
            versions=versions,
            spans=spans,
            proposed=proposed,
            accepted=accepted,
        )

    def _reveal_assertion(self, assertion_id: str, *, principal_id: str) -> Reveal | None:
        """One accepted record and what it rests on, inside the caller's partition."""
        for version in self._world.capture_versions:
            if version.owner_principal_id != principal_id:
                continue
            for assertion in self._world.capture_assertions.get(version.version_id, ()):
                if assertion.assertion_id != assertion_id:
                    continue
                cited = set(assertion.span_ids)
                versions = self._revealed_versions(version.capture_id, principal_id=principal_id)
                return Reveal(
                    subject_id=assertion_id,
                    subject_kind=RevealSubjectKind.ASSERTION,
                    state=EvidenceState.EVIDENCE,
                    capture_id=version.capture_id,
                    versions=tuple(
                        candidate
                        for candidate in versions
                        if candidate.version_id == version.version_id
                    ),
                    spans=tuple(
                        span
                        for span in self._world.capture_spans.get(version.version_id, ())
                        if span.span_id in cited
                    ),
                    proposed=tuple(
                        proposal
                        for proposal in self._world.capture_proposals.get(version.version_id, ())
                        if proposal.proposal_id == assertion.proposal_id
                    ),
                    accepted=(assertion,),
                )
        return None

    def _revealed_versions(
        self, capture_id: str, *, principal_id: str
    ) -> tuple[RevealedVersion, ...]:
        """The caller's own versions of one capture, with their derivation state."""
        mine = sorted(
            (
                version
                for version in self._world.capture_versions
                if version.capture_id == capture_id and version.owner_principal_id == principal_id
            ),
            key=lambda version: version.version_number,
        )
        latest = mine[-1].version_number if mine else None
        return tuple(
            RevealedVersion(
                version_id=version.version_id,
                capture_id=capture_id,
                version_number=version.version_number,
                is_current=version.version_number == latest,
                content_sha256=version.content.digest,
                recorded_at=version.recorded_at,
                derivation_state=self._world.derivation_states.get(version.version_id),
            )
            for version in mine
        )

    def _head(self, capture_id: str, *, principal_id: str) -> CaptureVersion | None:
        """The greatest version number the caller's capture holds, derived not stored.

        Scoped to the caller's partition, because this is what decides whether a
        revision finds a head to succeed: a foreign capture yields `None` here
        and therefore `UnknownScopeError` above, the same shape an absent
        capture yields (`PKL-MYPA-D-WP03-001`).
        """
        held = [
            v
            for v in self._world.capture_versions
            if v.capture_id == capture_id and v.owner_principal_id == principal_id
        ]
        return max(held, key=lambda v: v.version_number) if held else None

    def _latest_label(self, capture_id: str) -> str | None:
        chain = self._world.capture_labels.get(capture_id)
        return chain[-1] if chain else None


class _Reviews(ReviewRepository):
    def __init__(self, world: World) -> None:
        self._world = world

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
        ReviewCase | GoodNotesReviewCase | RelationshipMemoryReviewCase | EntityProposalReviewCase,
        ...,
    ]:
        """Capture cases and Entity proposal cases; the other two are database-only.

        The port admits four subject kinds now. GoodNotes and Relationship
        Memory are exercised against a real database, where their SQL and their
        promotion are the thing under test, and adding them to `World` would be a
        second implementation of promotion for the fake to disagree with. The
        Entity plane is here because its *decision* is application code rather
        than SQL, so a unit test can drive the whole of it against this fake and
        a database test can prove the storage separately.
        """
        self._world.fail("review_cases")
        if (after_opened_at is None) != (after_review_case_id is None):
            raise ValueError("a review cursor position is complete or absent")
        after_key = (
            None
            if after_opened_at is None or after_review_case_id is None
            else (after_opened_at, after_review_case_id)
        )
        owned = {
            version.capture_id
            for version in self._world.capture_versions
            if version.owner_principal_id == principal_id
        }
        found: list[
            ReviewCase
            | GoodNotesReviewCase
            | RelationshipMemoryReviewCase
            | EntityProposalReviewCase
        ] = []
        if subject_kind in (None, ReviewSubjectKind.CAPTURE_PROPOSAL) and entity_id is None:
            found.extend(case for case in self._world.review_cases if case.capture_id in owned)
        if subject_kind in (None, ReviewSubjectKind.ENTITY_PROPOSAL):
            found.extend(self._entity_cases(principal_id, entity_id=entity_id))
        confined = sorted(
            (
                case
                for case in found
                if (state is None or case.proposal_state is state)
                and (after_key is None or (case.opened_at, case.review_case_id) > after_key)
            ),
            key=lambda case: (case.opened_at, case.review_case_id),
        )
        return tuple(confined[:limit])

    # --- the Entity proposal plane's case read and decision ledger -----------

    def _entity_cases(
        self, principal_id: str, *, entity_id: str | None = None
    ) -> list[EntityProposalReviewCase]:
        """Every Entity proposal case this Principal holds, oldest first.

        Derived from the proposals and the ledger exactly as the SQL derives it:
        the case's version is the count of its decisions and its escalation is
        whether one of them raised it, so a fake that stored either would be able
        to disagree with a ledger the server reads.
        """
        cases: list[EntityProposalReviewCase] = []
        for held in self._world.entity_proposals:
            if held.principal_id != principal_id or held.review_case_id is None:
                continue
            named = {
                value
                for name, value in held.payload.values
                if name.endswith("entity_id") and isinstance(value, str)
            }
            if entity_id is not None and entity_id not in named:
                continue
            ledger = self.entity_proposal_decisions(principal_id, held.review_case_id)
            subject = next(
                (
                    value
                    for name in ("entity_id", "retained_entity_id", "from_entity_id")
                    for key, value in held.payload.values
                    if key == name and isinstance(value, str)
                ),
                None,
            )
            cases.append(
                EntityProposalReviewCase(
                    review_case_id=held.review_case_id,
                    proposal_id=held.proposal_id,
                    principal_id=held.principal_id,
                    proposed_kind=held.kind,
                    method=held.method,
                    opened_at=held.proposed_at,
                    target_entity_id=subject,
                    proposal_state=ProposalState(held.state.value),
                    review_version=len(ledger),
                    latest_disposition=ledger[-1] if ledger else None,
                    escalated=Disposition.ESCALATE in ledger,
                    accepted_record_id=held.accepted_record_id,
                )
            )
        return sorted(cases, key=lambda case: (case.opened_at, case.review_case_id))

    def entity_proposal_case(
        self, principal_id: str, review_case_id: str
    ) -> EntityProposalReviewCase | None:
        self._world.fail("entity_proposal_case")
        return next(
            (
                case
                for case in self._entity_cases(principal_id)
                if case.review_case_id == review_case_id
            ),
            None,
        )

    def entity_proposal_decisions(
        self, principal_id: str, review_case_id: str
    ) -> tuple[Disposition, ...]:
        return tuple(
            decision.disposition
            for decision in sorted(
                (
                    decision
                    for decision in self._world.entity_review_decisions
                    if decision.principal_id == principal_id
                    and decision.review_case_id == review_case_id
                ),
                key=lambda decision: decision.sequence,
            )
        )

    def entity_proposal_decision(
        self, principal_id: str, decision_id: str
    ) -> EntityProposalReviewDecision | None:
        return next(
            (
                decision
                for decision in self._world.entity_review_decisions
                if decision.principal_id == principal_id and decision.decision_id == decision_id
            ),
            None,
        )

    def record_entity_proposal_decision(
        self, principal_id: str, decision: EntityProposalReviewDecision
    ) -> None:
        self._world.fail("record_entity_proposal_decision")
        if decision.principal_id != principal_id:
            raise ValueError("a review decision belongs to the acting Principal")
        # Mirrors `UNIQUE (review_case_id, sequence)`, which is what makes two
        # reviewers racing on one case produce one decision rather than two.
        if any(
            held.review_case_id == decision.review_case_id and held.sequence == decision.sequence
            for held in self._world.entity_review_decisions
        ):
            raise ValueError("one decision per review sequence")
        self._world.entity_review_decisions.append(decision)

    def invalidate_entity_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        reason: str,
        decided_by: str,
        decided_at: datetime,
    ) -> bool:
        """The state, the reason and the decider in one act, like the guarded `UPDATE`."""
        self._world.fail("invalidate_entity_proposal")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id != proposal_id or held.principal_id != principal_id:
                continue
            if held.state not in UNDECIDED_PROPOSAL_STATES:
                return False
            self._world.entity_proposals[index] = replace(
                held,
                state=EntityProposalState.INVALIDATED,
                invalidated_reason=reason,
                decision_reason=reason,
                decided_by=decided_by,
                decided_at=ensure_utc(decided_at),
            )
            return True
        return False

    def supersede_entity_proposal(
        self, principal_id: str, proposal_id: str, *, at: datetime
    ) -> bool:
        """State only, naming no successor. See the port for why it is two acts."""
        self._world.fail("supersede_entity_proposal")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id != proposal_id or held.principal_id != principal_id:
                continue
            if held.state not in UNDECIDED_PROPOSAL_STATES:
                return False
            self._world.entity_proposals[index] = replace(
                held, state=EntityProposalState.SUPERSEDED, superseded_at=ensure_utc(at)
            )
            return True
        return False

    def name_entity_proposal_successor(
        self, principal_id: str, proposal_id: str, *, successor_proposal_id: str
    ) -> None:
        self._world.fail("name_entity_proposal_successor")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id != proposal_id or held.principal_id != principal_id:
                continue
            if (
                held.state is not EntityProposalState.SUPERSEDED
                or held.superseded_by_proposal_id is not None
            ):
                return
            self._world.entity_proposals[index] = replace(
                held, superseded_by_proposal_id=successor_proposal_id
            )
            return

    def decide(
        self, request: ReviewDecisionRequest, *, has_operator_authority: bool = False
    ) -> ReviewDecision | None:
        del has_operator_authority
        self._world.fail("review_decide")
        case = next(
            (
                item
                for item in self._world.review_cases
                if item.review_case_id == request.review_case_id
            ),
            None,
        )
        if case is None:
            raise ReviewNotFoundError("the request names no stored review case")
        if any(
            decision.review_case_id == request.review_case_id
            and decision.disposition in {Disposition.ACCEPT, Disposition.CORRECT_AND_ACCEPT}
            and decision.assertion_id is not None
            and decision.receipt_id is not None
            for decision in self._world.review_decisions
        ):
            raise ReviewConflictError("an accepted review case is terminal")
        current = sum(
            decision.review_case_id == request.review_case_id
            for decision in self._world.review_decisions
        )
        if current != request.expected_review_version:
            raise ReviewConflictError("the expected review version is stale")
        state = {
            "accept": ProposalState.ACCEPTED,
            "correct_and_accept": ProposalState.CORRECTED_ACCEPTED,
            "reject": ProposalState.REJECTED,
            "defer": ProposalState.DEFERRED,
            "mark_unresolved": ProposalState.UNRESOLVED,
        }.get(request.disposition.value)
        if state is None:
            raise ReviewUnsupportedError("the disposition has no route")
        accepted = state in {ProposalState.ACCEPTED, ProposalState.CORRECTED_ACCEPTED}
        decision = ReviewDecision(
            decision_id=issue_identifier(IdKind.REVIEW_DECISION),
            review_case_id=request.review_case_id,
            sequence=current + 1,
            disposition=request.disposition,
            principal_id=request.principal_id,
            correlation_id=request.correlation_id,
            audit_id=request.audit_id,
            decided_at=request.decided_at,
            proposal_state=state,
            assertion_id=issue_identifier(IdKind.ASSERTION) if accepted else None,
            receipt_id=issue_identifier(IdKind.RECEIPT) if accepted else None,
            normalized_value=request.corrected_value,
        )
        self._world.review_decisions.append(decision)
        index = self._world.review_cases.index(case)
        self._world.review_cases[index] = replace(
            case,
            proposal_state=state,
            review_version=decision.sequence,
            latest_disposition=request.disposition,
        )
        return decision


class _Audit(AuditSink):
    """The audit port, over a `World`.

    `World.failures["record"]` makes it refuse, which is how the fail-closed rule
    of `module-boundaries.md` section 5.6 becomes a FAST assertion. What this
    cannot show is durability: `World.audit` is a plain list and nothing here
    undoes an append, so an event "survives" a rollback whatever the design is.
    That claim belongs to `tests/schema/test_audit_durability.py`, against a
    server that can actually roll one back.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def record(self, event: AuditEvent) -> None:
        self._world.fail("record")
        self._world.audit.append(event)


class _ContextRuns(ContextRunRepository):
    """Insert-only context-run metadata over a `World`."""

    def __init__(self, world: World) -> None:
        self._world = world

    def record(self, run: ContextRunRecord) -> None:
        self._world.fail("context_runs")
        self._world.context_runs.append(run)


class _ContextPreferences(ContextPreferenceRepository):
    """Append-only preference events and current projection over a `World`."""

    def __init__(self, world: World) -> None:
        self._world = world

    def current_for(self, principal_id: str) -> tuple[ContextPreferenceCurrent, ...]:
        self._world.fail("context_preferences")
        found = [
            row for key, row in self._world.preference_current.items() if key[0] == principal_id
        ]
        return tuple(sorted(found, key=lambda row: (row.target_id, row.preference_class.value)))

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
        created_at: object,
    ) -> ContextPreferenceAdmission:
        self._world.fail("context_preferences")
        held = self._world.preference_keys.get((principal_id, idempotency_key))
        if held is not None:
            prior = next(event for event in self._world.preference_events if event.event_id == held)
            if (
                prior.action.value != action
                or prior.target_id != target_id
                or prior.alias != alias
                or prior.source_id != source_id
            ):
                raise PreferenceConflictError("the idempotency key is bound to a different request")
            return ContextPreferenceAdmission(
                event=prior,
                current=self._current_for_target(principal_id, target_id),
                created=False,
            )
        event = ContextPreferenceEvent(
            event_id=issue_identifier(IdKind.CONTEXT_PREFERENCE_EVENT),
            principal_id=principal_id,
            action=ContextPreferenceAction(action),
            target_id=target_id,
            idempotency_key=idempotency_key,
            event_number=sum(
                1 for item in self._world.preference_events if item.principal_id == principal_id
            )
            + 1,
            created_at=created_at,  # type: ignore[arg-type]
            correlation_id=correlation_id,
            request_id=request_id,
            alias=alias,
            source_id=source_id,
            audit_id=audit_id,
        )
        self._world.preference_events.append(event)
        self._world.preference_keys[(principal_id, idempotency_key)] = event.event_id
        self._fold(event)
        return ContextPreferenceAdmission(
            event=event,
            current=self._current_for_target(principal_id, target_id),
            created=True,
        )

    def _current_for_target(
        self, principal_id: str, target_id: str
    ) -> tuple[ContextPreferenceCurrent, ...]:
        found = [
            row
            for (owner, target, _slot), row in self._world.preference_current.items()
            if owner == principal_id and target == target_id
        ]
        return tuple(sorted(found, key=lambda row: row.preference_class.value))

    def _fold(self, event: ContextPreferenceEvent) -> None:
        slot = preference_class_for(event.action)
        if event.action is ContextPreferenceAction.CLEAR or slot is None:
            for key in [
                key
                for key in self._world.preference_current
                if key[0] == event.principal_id and key[1] == event.target_id
            ]:
                del self._world.preference_current[key]
            return
        key = (event.principal_id, event.target_id, slot.value)
        if event.action in {
            ContextPreferenceAction.UNPIN,
            ContextPreferenceAction.REMOVE_ALIAS,
            ContextPreferenceAction.DEPREFER_SOURCE,
        }:
            self._world.preference_current.pop(key, None)
            return
        self._world.preference_current[key] = ContextPreferenceCurrent(
            principal_id=event.principal_id,
            target_id=event.target_id,
            preference_class=slot,
            action=event.action,
            event_id=event.event_id,
            alias=event.alias,
            source_id=event.source_id,
        )


class _CanvasWorkspaces(CanvasWorkspaceRepository):
    """Principal-partitioned canvas overlay over a `World`."""

    def __init__(self, world: World) -> None:
        self._world = world

    def _key(
        self, principal_id: str, focus_entity_id: str | None, scope_entity_id: str | None
    ) -> tuple[str, str | None, str | None]:
        return (principal_id, focus_entity_id, scope_entity_id)

    def get(
        self,
        principal_id: str,
        focus_entity_id: str | None,
        scope_entity_id: str | None,
    ) -> CanvasWorkspaceRecord | None:
        return self._world.canvas_workspaces.get(
            self._key(principal_id, focus_entity_id, scope_entity_id)
        )

    def insert(self, record: CanvasWorkspaceRecord) -> CanvasWorkspaceRecord:
        key = self._key(record.principal_id, record.focus_entity_id, record.scope_entity_id)
        if key in self._world.canvas_workspaces:
            raise CanvasWorkspaceConflictError()
        self._world.canvas_workspaces[key] = record
        return record

    def update(
        self, record: CanvasWorkspaceRecord, *, expected_version: int
    ) -> CanvasWorkspaceRecord:
        key = self._key(record.principal_id, record.focus_entity_id, record.scope_entity_id)
        stored = self._world.canvas_workspaces.get(key)
        if stored is None or stored.version != expected_version:
            raise CanvasWorkspaceConflictError()
        self._world.canvas_workspaces[key] = record
        return record


class _GoodNotesSemantics(GoodNotesSemanticRepository):
    """Page-version work and insert-only proposal receipts over a `World`."""

    def __init__(self, world: World) -> None:
        self._world = world

    def page_work(
        self, principal_id: str, run_id: str, page_version_id: str
    ) -> GoodNotesPageWork | None:
        self._world.fail("goodnotes_semantics")
        return self._world.goodnotes_work.get((principal_id, run_id, page_version_id))

    def page_raster(
        self, principal_id: str, run_id: str, page_version_id: str
    ) -> GoodNotesPageRaster | None:
        self._world.fail("goodnotes_semantics")
        raster = self._world.goodnotes_rasters.get((principal_id, page_version_id))
        if raster is None or raster.run_id != run_id:
            return None
        return raster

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
        created_at: object,
    ) -> GoodNotesProposalAdmission:
        del payload, correlation_id, request_id, audit_id
        self._world.fail("goodnotes_semantics")
        held = self._world.goodnotes_proposals.get((principal_id, idempotency_key))
        if held is not None:
            if held.request_fingerprint != request_fingerprint:
                raise GoodNotesProposalConflictError(
                    "the idempotency key is bound to a different request"
                )
            return GoodNotesProposalAdmission(
                proposal=replace(held, replayed=True),
                created=False,
            )
        proposal = GoodNotesSemanticProposal(
            proposal_id=issue_stable_id(
                "gnprp", principal_id, idempotency_key, request_fingerprint
            ),
            principal_id=principal_id,
            run_id=run_id,
            page_version_id=page_version_id,
            content_sha256=content_sha256,
            schema_version=schema_version,
            analyzer_name=analyzer_name,
            analyzer_version=analyzer_version,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            payload_sha256=payload_sha256,
            created_at=created_at,  # type: ignore[arg-type]
            replayed=False,
        )
        self._world.goodnotes_proposals[(principal_id, idempotency_key)] = proposal
        return GoodNotesProposalAdmission(proposal=proposal, created=True)


class RecordingAudit(AuditSink):
    """An audit sink that keeps its events, for a test to read.

    Separate from `_Audit` because the real unit of work takes a sink as a
    constructor argument and has no `World` to write into. There is no durable
    audit store in this build, so this is what the `database` tier composes with.
    """

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)


class _ManagedBytes(ManagedByteStore):
    """Managed version bytes in a dict, for the transports that need a plane.

    **Deliberately not a fake of containment.** `FilesystemManagedByteStore` is
    where a path is resolved, refused, and proved to lie under the managed root,
    and none of that is imitated here — there is no path in this class at all,
    which is the honest position for a dict: a fake that grew a `_root` attribute
    would let a containment test pass against something that never touched a
    filesystem. Containment is proved in `tests/architecture` structurally and in
    `tests/database` against the real store under a temporary directory.

    What this *does* preserve is the two behaviours the application depends on:
    bytes are written once — a second `put` for the same identifier raises, as
    `O_CREAT|O_EXCL` does — and a read of an unstored identifier raises rather
    than answering empty.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.manifest: bytes | None = None

    def put(self, version_id: str, content: bytes) -> None:
        if version_id in self.objects:
            raise FileExistsError("the managed object already exists")
        self.objects[version_id] = bytes(content)

    def read(self, version_id: str) -> bytes:
        stored = self.objects.get(version_id)
        if stored is None:
            raise FileNotFoundError("the managed object is not stored")
        return stored

    def has(self, version_id: str) -> bool:
        return version_id in self.objects

    def stored_version_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.objects))

    def unreadable_entries(self) -> tuple[str, ...]:
        return ()

    def put_manifest(self, content: bytes) -> None:
        self.manifest = bytes(content)

    def read_manifest(self) -> bytes:
        if self.manifest is None:
            raise FileNotFoundError("no manifest is stored")
        return self.manifest


class _ManagedDocuments(ManagedDocumentRepository):
    """The managed-document plane over a `World`, partition predicate written out.

    Every method takes `principal_id` and every one of them filters on it, in the
    same shape the SQL repository does: a document another Principal owns answers
    exactly what a document that does not exist answers, so no method here can be
    used to learn that an identifier names something.

    Written out rather than delegated to a helper for a reason WP-23 bought: a
    partition predicate factored into one place is a predicate one caller can
    forget to use, and this fake exists so a missing filter is visible.

    See `World`'s own comment for the two things a list cannot demonstrate —
    trigger-enforced immutability and a unique constraint under concurrency —
    both of which are proved in `tests/database` against a real server.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def admit(self, request: ManagedWriteRequest) -> ManagedAdmission:
        key = (request.principal_id, request.idempotency_key)
        bound = self._world.managed_keys.get(key)
        if bound is not None:
            digest, receipt = bound
            if digest != request.payload_digest:
                raise ManagedDocumentConflictError(
                    "the idempotency key is bound to a different request"
                )
            return ManagedAdmission(receipt=receipt, created=False)

        if request.document_id is None:
            document_id = issue_identifier(IdKind.MANAGED_DOCUMENT)
            previous: ManagedDocumentVersion | None = None
            number = 1
        else:
            document_id = request.document_id
            previous = self.version(document_id, principal_id=request.principal_id)
            if previous is None:
                raise UnknownScopeError("the request names no stored managed document")
            if previous.version_number != request.expected_version_number:
                raise StaleExpectedVersionError("the expected version is not this document's head")
            number = previous.version_number + 1

        version = ManagedDocumentVersion(
            version_id=request.version_id,
            document_id=document_id,
            version_number=number,
            supersedes_version_id=None if previous is None else previous.version_id,
            owner_principal_id=request.principal_id,
            title=request.title,
            media_type=request.media_type,
            content_sha256=request.content_sha256,
            byte_size=request.byte_size,
            idempotency_key=request.idempotency_key,
            correlation_id=request.correlation_id,
            recorded_at=request.server_received_at,
        )
        self._world.managed_versions.append(version)
        if previous is None:
            self._world.managed_states[document_id] = DocumentState.ACTIVE
        receipt = ManagedDocumentReceipt(
            receipt_id=issue_identifier(IdKind.MANAGED_RECEIPT),
            document_id=document_id,
            version_id=version.version_id,
            version_number=version.version_number,
            idempotency_key=request.idempotency_key,
            content_sha256=request.content_sha256,
            byte_size=request.byte_size,
            issued_at=request.server_received_at,
            created=True,
        )
        self._world.managed_keys[key] = (request.payload_digest, receipt)
        return ManagedAdmission(receipt=receipt, created=True)

    def replay_for(
        self, idempotency_key: str, payload_digest: str, *, principal_id: str
    ) -> ManagedDocumentReceipt | None:
        bound = self._world.managed_keys.get((principal_id, idempotency_key))
        if bound is None:
            return None
        digest, receipt = bound
        if digest != payload_digest:
            raise ManagedDocumentConflictError(
                "the idempotency key is bound to a different request"
            )
        # `created=False`: a replay stored nothing new, and a caller retrying
        # after a lost response has to be able to tell.
        return replace(receipt, created=False)

    def _owned(self, document_id: str, principal_id: str) -> list[ManagedDocumentVersion]:
        return sorted(
            (
                row
                for row in self._world.managed_versions
                if row.document_id == document_id and row.owner_principal_id == principal_id
            ),
            key=lambda row: row.version_number,
        )

    def version(
        self, document_id: str, *, version_id: str | None = None, principal_id: str
    ) -> ManagedDocumentVersion | None:
        owned = self._owned(document_id, principal_id)
        if not owned:
            return None
        if version_id is None:
            return owned[-1]
        return next((row for row in owned if row.version_id == version_id), None)

    def versions(
        self, document_id: str, *, principal_id: str
    ) -> tuple[ManagedDocumentVersion, ...]:
        return tuple(self._owned(document_id, principal_id))

    def documents(
        self, *, limit: int, principal_id: str, include_archived: bool = False
    ) -> tuple[ManagedDocument, ...]:
        if limit < 1:
            raise ValueError("a page holds at least one managed document")
        found: list[ManagedDocument] = []
        for document_id in {
            row.document_id
            for row in self._world.managed_versions
            if row.owner_principal_id == principal_id
        }:
            owned = self._owned(document_id, principal_id)
            state = self._world.managed_states.get(document_id, DocumentState.ACTIVE)
            if state is DocumentState.ARCHIVED and not include_archived:
                continue
            head = owned[-1]
            found.append(
                ManagedDocument(
                    document_id=document_id,
                    owner_principal_id=principal_id,
                    state=state,
                    title=head.title,
                    media_type=head.media_type,
                    version_count=len(owned),
                    latest_version_id=head.version_id,
                    latest_version_number=head.version_number,
                    created_at=owned[0].recorded_at,
                    latest_recorded_at=head.recorded_at,
                )
            )
        found.sort(key=lambda row: (row.latest_recorded_at, row.document_id), reverse=True)
        return tuple(found[:limit])

    def state(self, document_id: str, *, principal_id: str) -> DocumentState | None:
        if not self._owned(document_id, principal_id):
            return None
        return self._world.managed_states.get(document_id, DocumentState.ACTIVE)

    def transition(
        self,
        document_id: str,
        *,
        transition: LifecycleTransition,
        principal_id: str,
        correlation_id: str,
    ) -> bool:
        current = self.state(document_id, principal_id=principal_id)
        if current is None:
            raise UnknownScopeError("the request names no stored managed document")
        wanted = (
            DocumentState.ARCHIVED
            if transition is LifecycleTransition.ARCHIVED
            else DocumentState.ACTIVE
        )
        self._world.managed_states[document_id] = wanted
        return current is not wanted

    def restore_version(self, version: ManagedDocumentVersion, *, principal_id: str) -> None:
        if version.owner_principal_id != principal_id:
            raise UnknownScopeError("the request names no stored managed document")
        if any(row.version_id == version.version_id for row in self._world.managed_versions):
            return
        self._world.managed_versions.append(version)
        self._world.managed_states.setdefault(version.document_id, DocumentState.ACTIVE)

    def known_version_identifiers(self) -> frozenset[str]:
        return frozenset(row.version_id for row in self._world.managed_versions)


class _TasksRead(TaskManagementRepository):
    """The WP-TM-03 read plane over `World.tasks_v2`/`task_history_v2`.

    Only the four read methods below are exercised through `FakeUnitOfWork`
    (WP-TM-03 wires `UnitOfWork.tasks` to reads only, the way WP-TM-04's own
    mutation wiring is deferred); the four write/lock methods
    `TaskManagementRepository` also declares are implemented here purely so
    this class remains a complete ABC, and raise if a test somehow reaches
    them — a signal that a test is exercising mutation through the wrong seam,
    since WP-TM-02's own `TaskManagementService`/`TaskManagementUnitOfWork`
    fakes (`tests/unit/test_task_management_service.py`) are what a mutation
    test should use instead.

    Every read method filters by `principal_id` first, exactly as
    `_ManagedDocuments` above filters by owner: a task belonging to another
    Principal is answered exactly as an absent one, never distinguished from
    "no such task at all".
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def get_for_update(self, principal_id: str, task_id: str) -> TaskV2 | None:
        return self.get(principal_id, task_id)

    def insert_task(self, task: TaskV2) -> None:
        self._world.tasks_v2.append(task)

    def update_task(self, task: TaskV2) -> None:
        self._world.tasks_v2[:] = [
            task if existing.task_id == task.task_id else existing
            for existing in self._world.tasks_v2
        ]

    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskHistoryEntry | None:
        return next(
            (
                entry
                for entry in self._world.task_history_v2
                if entry.principal_id == principal_id and entry.idempotency_key == idempotency_key
            ),
            None,
        )

    def insert_history(self, entry: TaskHistoryEntry) -> None:
        self._world.task_history_v2.append(entry)

    def find_bulk_by_preview_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskBulkOperation | None:
        return next(
            (
                operation
                for (owner, _), operation in self._world.task_bulk_operations.items()
                if owner == principal_id and operation.preview_idempotency_key == idempotency_key
            ),
            None,
        )

    def find_bulk_by_confirm_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskBulkOperation | None:
        return next(
            (
                operation
                for (owner, _), operation in self._world.task_bulk_operations.items()
                if owner == principal_id and operation.confirm_idempotency_key == idempotency_key
            ),
            None,
        )

    def get_bulk_for_update(
        self, principal_id: str, bulk_operation_id: str
    ) -> TaskBulkOperation | None:
        return self._world.task_bulk_operations.get((principal_id, bulk_operation_id))

    def insert_bulk(self, operation: TaskBulkOperation) -> None:
        self._world.task_bulk_operations[
            (
                operation.principal_id,
                operation.bulk_operation_id,
            )
        ] = operation

    def confirm_bulk(self, operation: TaskBulkOperation) -> None:
        self.insert_bulk(operation)

    def get(self, principal_id: str, task_id: str) -> TaskV2 | None:
        return next(
            (
                task
                for task in self._world.tasks_v2
                if task.principal_id == principal_id and task.task_id == task_id
            ),
            None,
        )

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
    ) -> tuple[TaskV2, ...]:
        owned = [task for task in self._world.tasks_v2 if task.principal_id == principal_id]
        if lifecycle_state is not None:
            owned = [task for task in owned if task.lifecycle_state is lifecycle_state]
        if priority is not None:
            owned = [task for task in owned if task.priority is priority]
        if project_id is not None:
            owned = [task for task in owned if task.project_id == project_id]
        if archive_mode is TaskArchiveMode.EXCLUDE:
            owned = [task for task in owned if task.archived_at is None]
        else:
            owned = [task for task in owned if task.archived_at is not None]

        # WP-TUX-01: civil-day buckets match SQL `_extend_work_view_conditions`.
        # `work_now` is presentation-only and must not gate OVERDUE/TODAY/UPCOMING.
        del work_now
        if work_view is TaskWorkView.OVERDUE:
            if work_start is None or work_end is None:
                raise ValueError("date-bounded Work views require both UTC boundaries")
            owned = [
                task
                for task in owned
                if task.lifecycle_state
                not in {TaskLifecycleState.COMPLETED, TaskLifecycleState.CANCELLED}
                and task.due_at is not None
                and task.due_at < work_start
            ]
        elif work_view is TaskWorkView.TODAY:
            if work_start is None or work_end is None:
                raise ValueError("date-bounded Work views require both UTC boundaries")
            owned = [
                task
                for task in owned
                if task.lifecycle_state
                not in {TaskLifecycleState.COMPLETED, TaskLifecycleState.CANCELLED}
                and (
                    (task.due_at is not None and work_start <= task.due_at < work_end)
                    or (
                        task.scheduled_at is not None and work_start <= task.scheduled_at < work_end
                    )
                )
            ]
        elif work_view is TaskWorkView.UNSCHEDULED:
            owned = [
                task
                for task in owned
                if task.lifecycle_state
                not in {TaskLifecycleState.COMPLETED, TaskLifecycleState.CANCELLED}
                and task.scheduled_at is None
            ]
        elif work_view is TaskWorkView.RECENTLY_UPDATED:
            owned = [
                task
                for task in owned
                if work_start is not None
                and work_end is not None
                and work_start <= task.updated_at < work_end
            ]
        elif work_view is TaskWorkView.UPCOMING:
            if work_start is None or work_end is None:
                raise ValueError("date-bounded Work views require both UTC boundaries")
            owned = [
                task
                for task in owned
                if task.lifecycle_state
                not in {TaskLifecycleState.COMPLETED, TaskLifecycleState.CANCELLED}
                and (
                    (task.due_at is not None and task.due_at >= work_end)
                    or (task.scheduled_at is not None and task.scheduled_at >= work_end)
                )
            ]
        elif work_view is TaskWorkView.WAITING:
            owned = [task for task in owned if task.lifecycle_state is TaskLifecycleState.WAITING]
        elif work_view is TaskWorkView.BLOCKED:
            owned = [task for task in owned if task.lifecycle_state is TaskLifecycleState.BLOCKED]
        elif work_view is TaskWorkView.ALL_OPEN:
            owned = [
                task
                for task in owned
                if task.lifecycle_state
                in {
                    TaskLifecycleState.OPEN,
                    TaskLifecycleState.IN_PROGRESS,
                    TaskLifecycleState.WAITING,
                    TaskLifecycleState.BLOCKED,
                }
            ]
        elif work_view is TaskWorkView.COMPLETED:
            owned = [
                task
                for task in owned
                if task.lifecycle_state
                in {TaskLifecycleState.COMPLETED, TaskLifecycleState.CANCELLED}
            ]
        if work_view is TaskWorkView.OVERDUE:
            ordered = sorted(
                owned,
                key=lambda task: (
                    task.due_at or datetime.max.replace(tzinfo=UTC),
                    task.priority.value if task.priority else "p5",
                    task.task_id,
                ),
            )
        elif work_view in {TaskWorkView.TODAY, TaskWorkView.UPCOMING}:
            ordered = sorted(
                owned,
                key=lambda task: (
                    min(
                        (value for value in (task.due_at, task.scheduled_at) if value),
                        default=datetime.max.replace(tzinfo=UTC),
                    ),
                    task.priority.value if task.priority else "p5",
                    task.task_id,
                ),
            )
        elif work_view is TaskWorkView.UNSCHEDULED:
            ordered = sorted(
                owned,
                key=lambda task: (
                    task.due_at is None,
                    task.due_at or datetime.max.replace(tzinfo=UTC),
                    task.priority.value if task.priority else "p5",
                    task.task_id,
                ),
            )
        elif work_view is TaskWorkView.RECENTLY_UPDATED:
            ordered = sorted(owned, key=lambda task: (-task.updated_at.timestamp(), task.task_id))
        else:
            ordered = sorted(owned, key=lambda task: (task.created_at, task.task_id), reverse=True)
        # `reverse=True` sorts `task_id` descending alongside `created_at`, which
        # is not what the real `ORDER BY created_at DESC, task_id ASC` does for
        # two rows sharing one `created_at`. No test in this fake's suite pins two
        # rows to the same instant deliberately for that reason; the real
        # tie-break is proved against PostgreSQL in `tests/database`.
        if after is not None:
            if not any(task.task_id == after for task in owned):
                raise WorkCursorError
            ordered = ordered[
                next(
                    (index + 1 for index, task in enumerate(ordered) if task.task_id == after),
                    len(ordered),
                ) :
            ]
        return tuple(ordered[:limit])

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
    ) -> tuple[TaskV2, ...]:
        needle = query.casefold()
        owned = list(
            self.list_tasks(
                principal_id,
                archive_mode=archive_mode,
                work_view=work_view,
                work_start=work_start,
                work_end=work_end,
                work_now=work_now,
                limit=len(self._world.tasks_v2) + 1,
            )
        )
        ordered = [task for task in owned if needle in task.title.casefold()]
        if after is not None:
            if not any(task.task_id == after for task in ordered):
                raise WorkCursorError
            ordered = ordered[
                next(
                    (index + 1 for index, task in enumerate(ordered) if task.task_id == after),
                    len(ordered),
                ) :
            ]
        return tuple(ordered[:limit])

    def list_history(
        self,
        principal_id: str,
        task_id: str,
        limit: int,
        *,
        after: str | None = None,
    ) -> tuple[TaskHistoryEntry, ...]:
        owned = [
            entry
            for entry in self._world.task_history_v2
            if entry.principal_id == principal_id and entry.task_id == task_id
        ]
        ordered = sorted(owned, key=lambda entry: (entry.recorded_at, entry.history_id))
        if after is not None:
            if not any(entry.history_id == after for entry in owned):
                raise WorkCursorError
            ordered = ordered[
                next(
                    (index + 1 for index, entry in enumerate(ordered) if entry.history_id == after),
                    len(ordered),
                ) :
            ]
        return tuple(ordered[:limit])

    def latest_applied_terminal_history(
        self, principal_id: str, task_id: str
    ) -> TaskHistoryEntry | None:
        matching = [
            entry
            for entry in self._world.task_history_v2
            if entry.principal_id == principal_id
            and entry.task_id == task_id
            and entry.action.value == "transition_lifecycle"
            and entry.outcome.value == "applied"
        ]
        return max(matching, key=lambda entry: (entry.recorded_at, entry.history_id), default=None)

    def get_follow_up_for_commitment(self, principal_id: str, commitment_id: str) -> TaskV2 | None:
        candidates = [
            task
            for task in self._world.tasks_v2
            if task.principal_id == principal_id
            and task.commitment_id == commitment_id
            and task.role is TaskRole.FOLLOW_UP
        ]
        return next(
            iter(sorted(candidates, key=lambda task: (-task.created_at.timestamp(), task.task_id))),
            None,
        )

    def create_comment(self, comment: TaskComment) -> TaskComment:
        existing = next(
            (
                row
                for row in self._world.task_comments
                if row.principal_id == comment.principal_id
                and row.idempotency_key == comment.idempotency_key
            ),
            None,
        )
        if existing is not None:
            return existing
        self._world.task_comments.append(comment)
        return comment

    def find_comment_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskComment | None:
        return next(
            (
                row
                for row in self._world.task_comments
                if row.principal_id == principal_id and row.idempotency_key == idempotency_key
            ),
            None,
        )

    def list_comments(
        self,
        principal_id: str,
        task_id: str,
        *,
        after: str | None = None,
        limit: int,
    ) -> tuple[TaskComment, ...]:
        rows = [
            row
            for row in self._world.task_comments
            if row.principal_id == principal_id and row.task_id == task_id
        ]
        rows.sort(key=lambda row: (row.created_at, row.comment_id))
        if after is not None:
            if not any(row.comment_id == after for row in rows):
                raise WorkCursorError
            found = False
            kept: list[TaskComment] = []
            for row in rows:
                if found:
                    kept.append(row)
                elif row.comment_id == after:
                    found = True
            rows = kept
        return tuple(rows[:limit])


class _CommitmentsRead(CommitmentManagementRepository):
    """The WP-TM-05 read plane over `World.commitments_v2`/`commitment_history_v2`.

    Only the read methods are exercised through `FakeUnitOfWork`; the write
    methods raise so that a test reaching them signals it is exercising
    mutation through the wrong seam — the same pattern `_TasksRead` uses.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def get_for_update(self, principal_id: str, commitment_id: str) -> CommitmentV2 | None:
        return self.get(principal_id, commitment_id)

    def get(self, principal_id: str, commitment_id: str) -> CommitmentV2 | None:
        return next(
            (
                c
                for c in self._world.commitments_v2
                if c.principal_id == principal_id and c.commitment_id == commitment_id
            ),
            None,
        )

    def counterparty(self, principal_id: str, entity_id: str) -> CounterpartyOption | None:
        if (principal_id, entity_id) not in self._world.current_counterparties:
            return None
        return CounterpartyOption(entity_id=entity_id, display_name="Synthetic counterparty")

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
    ) -> tuple[CommitmentV2, ...]:
        owned = [c for c in self._world.commitments_v2 if c.principal_id == principal_id]
        if direction is not None:
            owned = [c for c in owned if c.direction is direction]
        if state is not None:
            owned = [c for c in owned if c.state is state]
        if evidence_state is not None:
            owned = [c for c in owned if c.evidence_state is evidence_state]
        if work_view is CommitmentWorkView.DUE:
            assert work_start is not None and work_end is not None
            owned = [
                c
                for c in owned
                if c.state is CommitmentState.OPEN
                and c.due_at is not None
                and work_start <= c.due_at < work_end
            ]
        elif work_view is CommitmentWorkView.RECENTLY_UPDATED:
            assert work_start is not None and work_end is not None
            owned = [c for c in owned if work_start <= c.updated_at < work_end]
        if work_view is CommitmentWorkView.RECENTLY_UPDATED:
            ordered = sorted(owned, key=lambda c: (-c.updated_at.timestamp(), c.commitment_id))
        else:
            ordered = sorted(
                owned,
                key=lambda c: (
                    c.due_at is None,
                    c.due_at or datetime.max.replace(tzinfo=UTC),
                    -c.created_at.timestamp(),
                    c.commitment_id,
                ),
            )
        if after is not None:
            if not any(commitment.commitment_id == after for commitment in owned):
                raise WorkCursorError
            ordered = ordered[
                next(
                    (
                        index + 1
                        for index, commitment in enumerate(ordered)
                        if commitment.commitment_id == after
                    ),
                    len(ordered),
                ) :
            ]
        return tuple(ordered[:limit])

    def insert_commitment(self, commitment: CommitmentV2) -> None:
        self._world.commitments_v2.append(commitment)

    def update_commitment(self, commitment: CommitmentV2) -> None:
        self._world.commitments_v2[:] = [
            commitment if existing.commitment_id == commitment.commitment_id else existing
            for existing in self._world.commitments_v2
        ]

    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> CommitmentHistoryEntry | None:
        return next(
            (
                entry
                for entry in self._world.commitment_history_v2
                if entry.principal_id == principal_id and entry.idempotency_key == idempotency_key
            ),
            None,
        )

    def insert_history(self, entry: CommitmentHistoryEntry) -> None:
        self._world.commitment_history_v2.append(entry)

    def list_history(
        self,
        principal_id: str,
        commitment_id: str,
        limit: int,
        *,
        after: str | None = None,
    ) -> tuple[CommitmentHistoryEntry, ...]:
        owned = [
            entry
            for entry in self._world.commitment_history_v2
            if entry.principal_id == principal_id and entry.commitment_id == commitment_id
        ]
        ordered = sorted(owned, key=lambda entry: (entry.recorded_at, entry.history_id))
        if after is not None:
            if not any(entry.history_id == after for entry in owned):
                raise WorkCursorError
            ordered = ordered[
                next(
                    (index + 1 for index, entry in enumerate(ordered) if entry.history_id == after),
                    len(ordered),
                ) :
            ]
        return tuple(ordered[:limit])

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
    ) -> tuple[CommitmentV2, ...]:
        needle = query.casefold()
        owned = [
            commitment
            for commitment in self._world.commitments_v2
            if commitment.principal_id == principal_id and needle in commitment.summary.casefold()
        ]
        if direction is not None:
            owned = [item for item in owned if item.direction is direction]
        if state is not None:
            owned = [item for item in owned if item.state is state]
        if work_view is CommitmentWorkView.DUE:
            assert work_start is not None and work_end is not None
            owned = [
                item
                for item in owned
                if item.state is CommitmentState.OPEN
                and item.due_at is not None
                and work_start <= item.due_at < work_end
            ]
        elif work_view is CommitmentWorkView.RECENTLY_UPDATED:
            assert work_start is not None and work_end is not None
            owned = [item for item in owned if work_start <= item.updated_at < work_end]
        if work_view is CommitmentWorkView.RECENTLY_UPDATED:
            ordered = sorted(
                owned, key=lambda item: (-item.updated_at.timestamp(), item.commitment_id)
            )
        else:
            ordered = sorted(
                owned,
                key=lambda item: (
                    item.due_at is None,
                    item.due_at or datetime.max.replace(tzinfo=UTC),
                    -item.created_at.timestamp(),
                    item.commitment_id,
                ),
            )
        if after is not None:
            if not any(item.commitment_id == after for item in owned):
                raise WorkCursorError
            ordered = ordered[
                next(
                    (
                        index + 1
                        for index, item in enumerate(ordered)
                        if item.commitment_id == after
                    ),
                    len(ordered),
                ) :
            ]
        return tuple(ordered[:limit])


class _TasksWrite(TaskManagementRepository):
    """The WP-TM-04 write plane over `World.tasks_v2`/`task_history_v2`.

    A second repository over the same lists `_TasksRead` reads, rather than one
    repository serving both: `TaskManagementUnitOfWork.tasks` and
    `UnitOfWork.tasks` are two different ports with two different contracts —
    the write plane's own optimistic-concurrency and idempotency methods versus
    the read plane's list/search/history methods — and a class that implemented
    both would be answering to two callers who never call the same method.
    Sharing the world rather than sharing the class is what makes a task
    `TaskManagementService` creates visible to `UnitOfWork.tasks` afterwards.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def get_for_update(self, principal_id: str, task_id: str) -> TaskV2 | None:
        return next(
            (
                task
                for task in self._world.tasks_v2
                if task.principal_id == principal_id and task.task_id == task_id
            ),
            None,
        )

    def get(self, principal_id: str, task_id: str) -> TaskV2 | None:
        return self.get_for_update(principal_id, task_id)

    def insert_task(self, task: TaskV2) -> None:
        self._world.tasks_v2.append(task)

    def update_task(self, task: TaskV2) -> None:
        self._world.tasks_v2[:] = [
            task if existing.task_id == task.task_id else existing
            for existing in self._world.tasks_v2
        ]

    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskHistoryEntry | None:
        return next(
            (
                entry
                for entry in self._world.task_history_v2
                if entry.principal_id == principal_id and entry.idempotency_key == idempotency_key
            ),
            None,
        )

    def insert_history(self, entry: TaskHistoryEntry) -> None:
        self._world.task_history_v2.append(entry)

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
    ) -> tuple[TaskV2, ...]:
        raise NotImplementedError("the write plane's fake does not serve list reads")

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
    ) -> tuple[TaskV2, ...]:
        raise NotImplementedError("the write plane's fake does not serve search")

    def list_history(
        self,
        principal_id: str,
        task_id: str,
        limit: int,
        *,
        after: str | None = None,
    ) -> tuple[TaskHistoryEntry, ...]:
        raise NotImplementedError("the write plane's fake does not serve history reads")

    def latest_applied_terminal_history(
        self, principal_id: str, task_id: str
    ) -> TaskHistoryEntry | None:
        raise NotImplementedError("the write plane's fake does not serve history reads")

    def create_comment(self, comment: TaskComment) -> TaskComment:
        existing = next(
            (
                row
                for row in self._world.task_comments
                if row.principal_id == comment.principal_id
                and row.idempotency_key == comment.idempotency_key
            ),
            None,
        )
        if existing is not None:
            return existing
        self._world.task_comments.append(comment)
        return comment

    def find_comment_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> TaskComment | None:
        return next(
            (
                row
                for row in self._world.task_comments
                if row.principal_id == principal_id and row.idempotency_key == idempotency_key
            ),
            None,
        )

    def list_comments(
        self,
        principal_id: str,
        task_id: str,
        *,
        after: str | None = None,
        limit: int,
    ) -> tuple[TaskComment, ...]:
        rows = [
            row
            for row in self._world.task_comments
            if row.principal_id == principal_id and row.task_id == task_id
        ]
        rows.sort(key=lambda row: (row.created_at, row.comment_id))
        if after is not None:
            if not any(row.comment_id == after for row in rows):
                raise WorkCursorError
            found = False
            kept: list[TaskComment] = []
            for row in rows:
                if found:
                    kept.append(row)
                elif row.comment_id == after:
                    found = True
            rows = kept
        return tuple(rows[:limit])


class FakeRecordEventStager(RecordEventStager):
    """WP-RE-01: an in-memory transaction buffer for the fake units of work.

    The same contract the SQL units of work keep: drafts are held in stage order
    until the block ends, published to `sink` only when it ends normally, and
    discarded when it raises. `sink` is the committed feed a test inspects.
    """

    def __init__(self, sink: list[RecordEventDraft]) -> None:
        self._sink = sink
        self._pending: list[RecordEventDraft] = []

    def stage(self, draft: RecordEventDraft) -> None:
        if not isinstance(draft, RecordEventDraft):
            raise TypeError("only a RecordEventDraft can be staged")
        self._pending.append(draft)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def truncate(self, count: int) -> None:
        if isinstance(count, bool) or not 0 <= count <= len(self._pending):
            raise ValueError("a buffer is truncated to a count it has staged")
        del self._pending[count:]

    def begin(self) -> None:
        """Start a transaction: nothing is pending."""
        self._pending.clear()

    def settle(self, *, committed: bool) -> None:
        """End the transaction: publish the buffer if it committed, and clear it."""
        if committed:
            self._sink.extend(self._pending)
        self._pending.clear()


class FakeRecordEventReader(RecordEventReader):
    """WP-RE-06: the feed reader over `World.record_events`, the committed feed.

    Test infrastructure, not database evidence: sequence numbers are positions
    in the Principal's committed drafts, `recorded_at` is `occurred_at`, and
    the remote restricted-memory rule reads only the stored classification
    (the SQL reader's current-version `EXISTS` is database-tested).
    """

    def __init__(self, sink: list[RecordEventDraft]) -> None:
        self._sink = sink

    def _mine(self, principal_id: str) -> list[tuple[int, RecordEventDraft]]:
        owned = [draft for draft in self._sink if draft.principal_id == principal_id]
        return [(index + 1, draft) for index, draft in enumerate(owned)]

    @staticmethod
    def _visible(
        draft: RecordEventDraft,
        families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
    ) -> bool:
        if draft.record_family not in families:
            return False
        return include_restricted_memory or not (
            draft.record_family is RecordEventFamily.RELATIONSHIP_MEMORY
            and draft.classification.value == "restricted_local"
        )

    def page(
        self,
        *,
        principal_id: str,
        after_sequence: int,
        families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
        limit: int,
    ) -> RecordEventPage:
        visible = [
            (sequence, draft)
            for sequence, draft in self._mine(principal_id)
            if self._visible(draft, families, include_restricted_memory)
        ]
        rows = tuple(
            RecordEventFeedItem(
                event_id=draft.event_id,
                record_family=draft.record_family,
                record_id=draft.record_id,
                event_kind=draft.event_kind,
                record_version=draft.record_version,
                changed_fields=draft.changed_fields,
                source_capability=draft.source_capability,
                source_receipt_id=draft.source_receipt_id,
                actor_class=draft.actor_class,
                authority=draft.authority,
                occurred_at=draft.occurred_at,
                recorded_at=draft.occurred_at,
                causation_event_id=draft.causation_event_id,
            )
            for sequence, draft in visible
            if sequence > after_sequence
        )
        return RecordEventPage(
            rows=rows[: limit + 1],
            high_watermark_event_id=visible[-1][1].event_id if visible else None,
        )

    def resolve_position(self, *, principal_id: str, event_id: str) -> int | None:
        found = [
            sequence for sequence, draft in self._mine(principal_id) if draft.event_id == event_id
        ]
        return found[0] if found else None

    def visible_event_ids(
        self,
        *,
        principal_id: str,
        event_ids: frozenset[str],
        families: frozenset[RecordEventFamily],
        include_restricted_memory: bool,
    ) -> frozenset[str]:
        return frozenset(
            draft.event_id
            for _, draft in self._mine(principal_id)
            if draft.event_id in event_ids
            and self._visible(draft, families, include_restricted_memory)
        )


class FakeTaskManagementUnitOfWork(TaskManagementUnitOfWork):
    def __init__(self, world: World) -> None:
        self._world = world
        self._record_events = FakeRecordEventStager(world.record_events)

    def __enter__(self) -> TaskManagementUnitOfWork:
        self._record_events.begin()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._record_events.settle(committed=exc is None)

    @property
    def record_events(self) -> RecordEventStager:
        return self._record_events

    @property
    def tasks(self) -> TaskManagementRepository:
        return _TasksWrite(self._world)


class _CommitmentsWrite(CommitmentManagementRepository):
    """The WP-TM-05 write plane over `World.commitments_v2`/`commitment_history_v2`.

    The identical split from the read plane that `_TasksWrite` gives, and for
    the identical reason: `CommitmentManagementUnitOfWork.commitments` is a
    different port from `UnitOfWork.commitments`, sharing the world rather than
    the class.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def get_for_update(self, principal_id: str, commitment_id: str) -> CommitmentV2 | None:
        return next(
            (
                commitment
                for commitment in self._world.commitments_v2
                if commitment.principal_id == principal_id
                and commitment.commitment_id == commitment_id
            ),
            None,
        )

    def get(self, principal_id: str, commitment_id: str) -> CommitmentV2 | None:
        return self.get_for_update(principal_id, commitment_id)

    def list_commitments(
        self,
        principal_id: str,
        *,
        direction: CommitmentDirection | None = None,
        state: CommitmentState | None = None,
        evidence_state: ContinuityEvidenceState | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[CommitmentV2, ...]:
        del after, evidence_state
        raise NotImplementedError("the write plane's fake does not serve list reads")

    def insert_commitment(self, commitment: CommitmentV2) -> None:
        self._world.commitments_v2.append(commitment)

    def update_commitment(self, commitment: CommitmentV2) -> None:
        self._world.commitments_v2[:] = [
            commitment if existing.commitment_id == commitment.commitment_id else existing
            for existing in self._world.commitments_v2
        ]

    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> CommitmentHistoryEntry | None:
        return next(
            (
                entry
                for entry in self._world.commitment_history_v2
                if entry.principal_id == principal_id and entry.idempotency_key == idempotency_key
            ),
            None,
        )

    def insert_history(self, entry: CommitmentHistoryEntry) -> None:
        self._world.commitment_history_v2.append(entry)

    def list_history(
        self,
        principal_id: str,
        commitment_id: str,
        limit: int,
        *,
        after: str | None = None,
    ) -> tuple[CommitmentHistoryEntry, ...]:
        raise NotImplementedError("the write plane's fake does not serve history reads")


class FakeCommitmentManagementUnitOfWork(CommitmentManagementUnitOfWork):
    def __init__(self, world: World) -> None:
        self._world = world
        self._record_events = FakeRecordEventStager(world.record_events)

    def __enter__(self) -> CommitmentManagementUnitOfWork:
        self._record_events.begin()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._record_events.settle(committed=exc is None)

    @property
    def record_events(self) -> RecordEventStager:
        return self._record_events

    @property
    def commitments(self) -> CommitmentManagementRepository:
        return _CommitmentsWrite(self._world)


class _ConstraintReads:
    """The Constraint read plane over the `World`, partition predicate written out.

    Structural rather than a subclass of `ConstraintManagementRepository`, and
    deliberately: a subclass would have to satisfy the ABC exactly, and what the
    two services take is shape. The read half is `PC-CM-IMP-WP03`'s and the
    mutation half below is what `PC-CM-IMP-WP07` needs to drive the twelve
    authoring capabilities over the three transports. Reaching a method this
    class does not carry still raises, so a gap is a loud failure rather than a
    silent empty answer.

    Nothing here derives anything. The rows go out as stored:
    `application.constraints` decides every flag, count, group and cursor, and
    `application.constraint_management` decides every disposition, version,
    public code, receipt and ordering.

    **Read the limits of this class before asserting through it.** It applies
    the partition predicate itself and it models almost none of a list spec, so
    an isolation, paging, sort, grouping or search claim made through
    `build_service` is satisfied by this class rather than by the service under
    test. The portfolio section below states both exclusions in full, and they
    apply to the exact-Project reads here for the same reason.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def __getattr__(self, name: str) -> object:
        raise NotImplementedError(
            f"the synthetic Constraint plane implements the reads only; {name} is a write"
        )

    def get_project_settings(
        self, principal_id: str, project_id: str
    ) -> ConstraintProjectSettings | None:
        return self._world.constraint_settings.get((principal_id, project_id))

    # --- the mutation half (PC-CM-IMP-WP07) ----------------------------------
    #
    # Storage and the partition predicate, and nothing else. Every lifecycle
    # rule, version comparison, allocator step, idempotency decision and receipt
    # is `application.constraint_management`'s: this class stores exactly what it
    # is handed and returns exactly what it stored, so a transport matrix driven
    # through it is comparing the service's answers rather than a second
    # implementation's. `get_for_update` and `get_category_for_update` take no
    # lock because a single-threaded in-memory world has nothing to lock; the
    # concurrency claims are proved against a real database in
    # `tests/database/test_constraint_numbering_concurrency.py`.

    def insert_project_settings(
        self, principal_id: str, settings: ConstraintProjectSettings
    ) -> None:
        self._world.constraint_settings[(principal_id, settings.project_id)] = settings

    def update_project_settings(
        self, principal_id: str, settings: ConstraintProjectSettings
    ) -> None:
        self._world.constraint_settings[(principal_id, settings.project_id)] = settings

    # --- the Project Controls settings plane (PC-CM-RUN01-WP05) --------------
    #
    # Three more stored shapes and no decisions: the locking read is the plain
    # read because a single-threaded in-memory world has nothing to lock, the
    # keyed lookup is the partition predicate written out, and the insert
    # enforces the one uniqueness rule the replay gate depends on -- raising the
    # narrowed key conflict the real adapter raises, never a driver error.

    def get_project_settings_for_update(
        self, principal_id: str, project_id: str
    ) -> ConstraintProjectSettings | None:
        return self._world.constraint_settings.get((principal_id, project_id))

    def get_project_settings_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintProjectSettingsHistoryEntry | None:
        for owner, entry in self._world.constraint_settings_history:
            if owner == principal_id and entry.idempotency_key == idempotency_key:
                return entry
        return None

    def insert_project_settings_history(
        self, principal_id: str, entry: ConstraintProjectSettingsHistoryEntry
    ) -> None:
        for owner, stored in self._world.constraint_settings_history:
            if owner == principal_id and stored.idempotency_key == entry.idempotency_key:
                raise ConstraintProjectSettingsHistoryKeyConflictError(
                    "the idempotency key is already bound for this principal"
                )
        self._world.constraint_settings_history.append((principal_id, entry))

    def _category_row(
        self, principal_id: str, category_id: str
    ) -> tuple[str, ConstraintCategoryRow] | None:
        for (owner, project_id), rows in self._world.constraint_categories.items():
            if owner != principal_id:
                continue
            for row in rows:
                if row.category_id == category_id:
                    return project_id, row
        return None

    def get_category(self, principal_id: str, category_id: str) -> ConstraintCategory | None:
        found = self._category_row(principal_id, category_id)
        if found is None:
            return None
        project_id, row = found
        return ConstraintCategory(
            category_id=row.category_id,
            principal_id=principal_id,
            project_id=project_id,
            prefix=row.prefix,
            title=row.title,
            state=row.state,
            created_at=WHEN,
            updated_at=WHEN,
            description=row.description,
            display_order=row.display_order,
            prefix_locked_at=row.prefix_locked_at,
        )

    def get_category_for_update(
        self, principal_id: str, category_id: str
    ) -> ConstraintCategory | None:
        return self.get_category(principal_id, category_id)

    def category_allocator(self, principal_id: str, category_id: str) -> tuple[int, int, int]:
        """The three allocator columns, which the real row carries and the aggregate does not."""
        found = self._category_row(principal_id, category_id)
        if found is None:
            return (1, 0, 1)
        _project_id, row = found
        return (row.next_sequence, row.issued_count, row.version)

    def insert_category(
        self,
        principal_id: str,
        category: ConstraintCategory,
        *,
        next_sequence: int = 1,
        issued_count: int = 0,
        version: int = 1,
    ) -> None:
        key = (principal_id, category.project_id)
        row = ConstraintCategoryRow(
            category_id=category.category_id,
            project_id=category.project_id,
            prefix=category.prefix,
            title=category.title,
            description=category.description,
            display_order=category.display_order,
            state=category.state,
            next_sequence=next_sequence,
            issued_count=issued_count,
            version=version,
            prefix_locked_at=category.prefix_locked_at,
        )
        self._world.constraint_categories[key] = (
            *self._world.constraint_categories.get(key, ()),
            row,
        )

    def update_category(
        self,
        principal_id: str,
        category: ConstraintCategory,
        *,
        next_sequence: int,
        issued_count: int,
        version: int,
    ) -> None:
        key = (principal_id, category.project_id)
        replacement = ConstraintCategoryRow(
            category_id=category.category_id,
            project_id=category.project_id,
            prefix=category.prefix,
            title=category.title,
            description=category.description,
            display_order=category.display_order,
            state=category.state,
            next_sequence=next_sequence,
            issued_count=issued_count,
            version=version,
            prefix_locked_at=category.prefix_locked_at,
        )
        self._world.constraint_categories[key] = tuple(
            replacement if row.category_id == category.category_id else row
            for row in self._world.constraint_categories.get(key, ())
        )

    def get(self, principal_id: str, constraint_id: str) -> ProjectConstraint | None:
        record = self._world.project_constraints.get((principal_id, constraint_id))
        if record is None:
            return None
        return ProjectConstraint(
            constraint_id=record.constraint_id,
            principal_id=record.principal_id,
            lifecycle_state=record.lifecycle_state,
            origin=record.origin,
            created_at=record.created_at,
            updated_at=record.updated_at,
            version=record.version,
            project_id=record.project_id,
            category_id=record.category_id,
            constraint_code=record.constraint_code,
            description=record.description,
            date_identified=record.date_identified,
            due_date=record.due_date,
            reference=record.reference,
            current_update=record.current_update,
            bic=record.bic,
            responsible=record.responsible,
            completion_date=record.completion_date,
            closure_commentary=record.closure_commentary,
            voided_date=record.voided_date,
            void_reason=record.void_reason,
            record_quality=record.record_quality,
            published_at=record.published_at,
        )

    def get_for_update(self, principal_id: str, constraint_id: str) -> ProjectConstraint | None:
        return self.get(principal_id, constraint_id)

    def _store(self, principal_id: str, constraint: ProjectConstraint) -> None:
        self._world.project_constraints[(principal_id, constraint.constraint_id)] = (
            PersistedConstraintRecord(
                constraint_id=constraint.constraint_id,
                principal_id=constraint.principal_id,
                lifecycle_state=constraint.lifecycle_state,
                record_quality=constraint.record_quality,
                origin=constraint.origin,
                version=constraint.version,
                created_at=constraint.created_at,
                updated_at=constraint.updated_at,
                project_id=constraint.project_id,
                category_id=constraint.category_id,
                constraint_code=constraint.constraint_code,
                description=constraint.description,
                date_identified=constraint.date_identified,
                due_date=constraint.due_date,
                reference=constraint.reference,
                current_update=constraint.current_update,
                completion_date=constraint.completion_date,
                closure_commentary=constraint.closure_commentary,
                voided_date=constraint.voided_date,
                void_reason=constraint.void_reason,
                published_at=constraint.published_at,
                bic=constraint.bic,
                responsible=constraint.responsible,
            )
        )

    def insert_constraint(
        self,
        principal_id: str,
        constraint: ProjectConstraint,
        *,
        current_revision_id: str | None = None,
    ) -> None:
        del current_revision_id
        self._store(principal_id, constraint)

    def update_constraint(
        self,
        principal_id: str,
        constraint: ProjectConstraint,
        *,
        current_revision_id: str | None = None,
    ) -> None:
        del current_revision_id
        self._store(principal_id, constraint)

    def insert_revision(self, principal_id: str, revision: ConstraintRevision) -> None:
        self._world.constraint_revisions[
            (principal_id, revision.constraint_id, revision.version)
        ] = revision

    def get_revision(
        self, principal_id: str, constraint_id: str, version: int
    ) -> ConstraintRevision | None:
        return self._world.constraint_revisions.get((principal_id, constraint_id, version))

    def insert_history(self, principal_id: str, entry: ConstraintHistoryEntry) -> None:
        self._world.constraint_history.append((principal_id, entry))

    def find_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintHistoryEntry | None:
        for owner, entry in self._world.constraint_history:
            if owner == principal_id and entry.idempotency_key == idempotency_key:
                return entry
        return None

    def insert_category_history(
        self, principal_id: str, entry: ConstraintCategoryHistoryEntry
    ) -> None:
        self._world.constraint_category_history.append((principal_id, entry))

    def find_category_history_by_idempotency_key(
        self, principal_id: str, idempotency_key: str
    ) -> ConstraintCategoryHistoryEntry | None:
        for owner, entry in self._world.constraint_category_history:
            if owner == principal_id and entry.idempotency_key == idempotency_key:
                return entry
        return None

    def insert_relationship(self, principal_id: str, relationship: ConstraintRelationship) -> None:
        self._world.constraint_relationships.append((principal_id, relationship))

    def list_categories(
        self,
        principal_id: str,
        project_id: str,
        *,
        include_states: object = None,
    ) -> tuple[ConstraintCategoryRow, ...]:
        rows = self._world.constraint_categories.get((principal_id, project_id), ())
        if include_states is None:
            return rows
        return tuple(row for row in rows if row.state in include_states)

    def read_constraint(
        self, principal_id: str, constraint_id: str
    ) -> PersistedConstraintRecord | None:
        return self._world.project_constraints.get((principal_id, constraint_id))

    def list_constraints(
        self, principal_id: str, project_id: str, *, spec: ConstraintListSpec
    ) -> tuple[PersistedConstraintRecord, ...]:
        found = tuple(
            record
            for (owner, _identifier), record in self._world.project_constraints.items()
            if owner == principal_id and record.project_id == project_id
        )
        return found[: spec.fetch_limit]

    def parties_for(
        self, principal_id: str, constraint_ids: object
    ) -> tuple[ConstraintPartyRow, ...]:
        del principal_id, constraint_ids
        return ()

    def entity_labels(self, principal_id: str, entity_ids: object) -> dict[str, str]:
        del principal_id, entity_ids
        return {}

    def list_history(
        self,
        principal_id: str,
        constraint_id: str,
        *,
        limit: int,
        after: object = None,
    ) -> tuple[ConstraintHistoryRow, ...]:
        del principal_id, constraint_id, limit, after
        return ()

    def relationships_for(
        self, principal_id: str, constraint_id: str
    ) -> tuple[ConstraintRelationshipRow, ...]:
        del principal_id, constraint_id
        return ()

    def evidence_links_for(
        self, principal_id: str, constraint_id: str
    ) -> tuple[ConstraintEvidenceLinkRow, ...]:
        del principal_id, constraint_id
        return ()

    def sync_summary(
        self, principal_id: str, project_id: str, constraint_ids: object
    ) -> ConstraintSyncFacts:
        del principal_id, project_id, constraint_ids
        return ConstraintSyncFacts(
            has_target=False,
            last_verified_at=None,
            baseline_versions={},
            open_conflict_counts={},
        )

    # PC-CM-IMP-WP11's transport fakes. These deliberately return small,
    # deterministic receipts: the contract matrix is comparing transport and
    # authorization behavior, while persistence/replay semantics are exercised
    # by the isolated-database suite.
    def read_sync_state(
        self, principal_id: str, project_id: str, target_id: str
    ) -> dict[str, object]:
        del principal_id
        return {"project_id": project_id, "target_id": target_id, "state": "never_synced"}

    def read_sync_delta(
        self, principal_id: str, project_id: str, target_id: str, *, limit: int, cursor: str | None
    ) -> tuple[dict[str, object], ...]:
        del principal_id, project_id, target_id, limit, cursor
        return ()

    def list_sync_conflicts(
        self, principal_id: str, project_id: str, target_id: str, *, limit: int, cursor: str | None
    ) -> tuple[dict[str, object], ...]:
        del principal_id, project_id, target_id, limit, cursor
        return ()

    # WP-CEREF: the pairing of a log row with a Constraint. The fake holds none,
    # so every row key is unbound and an unbind answers retired -- the transports
    # are tested for what they carry, not for what the database does.
    def list_external_refs(
        self, principal_id: str, project_id: str, **values: object
    ) -> dict[str, object] | None:
        del principal_id, project_id, values
        return {"external_refs": [], "next_cursor": None}

    def resolve_external_refs(
        self, principal_id: str, project_id: str, external_scope: str, row_keys: Sequence[str]
    ) -> list[dict[str, object]]:
        del principal_id, project_id, external_scope
        return [{"external_row_key": key, "bound": False} for key in row_keys]

    def bind_external_refs(
        self,
        principal_id: str,
        project_id: str,
        external_scope: str,
        bindings: Sequence[Mapping[str, object]],
        **values: object,
    ) -> list[dict[str, object]]:
        del principal_id, project_id, external_scope, values
        return [
            {
                "external_row_key": item["external_row_key"],
                "constraint_id": item["constraint_id"],
                "outcome": "constraint_not_found",
            }
            for item in bindings
        ]

    def unbind_external_ref(
        self, principal_id: str, external_ref_id: str, expected_version: int, **values: object
    ) -> dict[str, object] | None:
        del principal_id, expected_version, values
        return {"disposition": "retired", "external_ref": {"external_ref_id": external_ref_id}}

    # WP-CSIG: flagged mail and meeting notes. The fake holds none, so a list is
    # empty and every review answers `not_found` -- the transports are tested for
    # what they carry, not for what the database does.
    def list_signals(
        self, principal_id: str, project_id: str, **values: object
    ) -> dict[str, object] | None:
        del principal_id, project_id, values
        return {"signals": [], "next_cursor": None}

    def review_signals(
        self,
        principal_id: str,
        project_id: str,
        reviews: Sequence[Mapping[str, object]],
        **values: object,
    ) -> list[dict[str, object]]:
        del principal_id, project_id, values
        return [
            {"signal_id": item["signal_id"], "decision": item["decision"], "outcome": "not_found"}
            for item in reviews
        ]

    def preview_sync(
        self, principal_id: str, project_id: str, **values: object
    ) -> dict[str, object]:
        del principal_id, project_id, values
        return {
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "transporttarget000001"),
            "run_id": make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "transportrun00000001"),
            "state": "previewed",
            "lease_token": "a" * 64,
            "lease_until": WHEN,
            "preview_digest": "b" * 64,
            "items": [],
            "replayed": False,
        }

    def prepare_sync_apply(
        self, principal_id: str, project_id: str, target_id: str, run_id: str, **values: object
    ) -> dict[str, object]:
        del principal_id, project_id, target_id, run_id, values
        return {
            "replayed": True,
            "items": [],
            "run": {"sync_state": "verification_pending"},
            "apply_result": {
                "run_id": make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "transportrun00000001"),
                "state": "verification_pending",
                "canonical_digest": hashlib.sha256(b"[]").hexdigest(),
                "item_count": 0,
                "action_counts": {
                    "no_op": 0,
                    "import_external": 0,
                    "export_canonical": 0,
                    "merge": 0,
                    "conflict": 0,
                },
                "replayed": True,
            },
        }

    def acknowledge_sync(
        self, principal_id: str, project_id: str, target_id: str, run_id: str, **values: object
    ) -> dict[str, object]:
        del principal_id, project_id, target_id
        return {
            "run_id": run_id,
            "state": "in_sync",
            "item_count": values["item_count"],
            "action_counts": values["action_counts"],
            "replayed": False,
        }

    def resolve_sync_conflict(
        self, principal_id: str, project_id: str, conflict_id: str, **values: object
    ) -> dict[str, object]:
        del principal_id, project_id, values
        return {"conflict_id": conflict_id, "state": "resolved", "version": 2, "replayed": False}

    def overview_facts(
        self,
        principal_id: str,
        project_id: str,
        *,
        as_of: datetime,
        project_today: date,
        due_soon_through: date,
    ) -> ConstraintOverviewFacts:
        del as_of, project_today, due_soon_through
        open_states = {
            ConstraintLifecycleState.IDENTIFIED,
            ConstraintLifecycleState.PENDING,
            ConstraintLifecycleState.IN_PROGRESS,
            ConstraintLifecycleState.ON_HOLD,
        }
        mine = [
            record
            for (owner, _identifier), record in self._world.project_constraints.items()
            if owner == principal_id and record.project_id == project_id
        ]
        return ConstraintOverviewFacts(
            total_open=len([r for r in mine if r.lifecycle_state in open_states]),
            overdue=0,
            due_soon=0,
            in_my_court=0,
            on_hold=len([r for r in mine if r.lifecycle_state is ConstraintLifecycleState.ON_HOLD]),
            recently_changed=0,
            recently_closed=0,
            draft=len([r for r in mine if r.lifecycle_state is ConstraintLifecycleState.DRAFT]),
            needs_attention=0,
            open_age_business_day_sum=0,
            open_age_denominator=0,
        )

    # PC-CM-RUN01-WP06: the five set-based siblings the cross-Project reads add.
    #
    # Each is the exact-Project method above restated over a set of Projects,
    # with the same partition predicate written out the same way, so a portfolio
    # read driven through `build_service` reaches the same stored rows an
    # exact-Project read reaches.
    #
    # **What these prove and what they do not.** They carry the three portfolio
    # capabilities through dispatch, the three transports, the envelope and the
    # refusal paths, which is what the contract, policy and security tiers here
    # are comparing. They prove *nothing* about how many statements the real
    # adapter issues, about the set-based SQL that issues them, or about
    # per-Project business time: those are properties of
    # `infrastructure.persistence.constraints` and are evidenced by the
    # isolated-database tier, never by this class.
    #
    # **Nor do they prove isolation.** `owner == principal_id` is written out in
    # every method above and below, so this class filters by Principal itself.
    # Any cross-Principal assertion made through `build_service` is therefore
    # satisfied by the fake's own predicate and would pass unchanged against a
    # service that had stopped scoping anything: what such a test evidences is
    # transport, dispatch and envelope plumbing, and nothing about partition
    # isolation. Isolation is a property of the real statements' `WHERE` clauses
    # and of the guard over them, and it is proved in
    # `tests/database/` and `tests/architecture/`, never here. No test relies on
    # this class for an isolation claim today; this note exists so that none
    # starts to.
    #
    # **Nor do they model the spec.** `list_portfolio_constraints` reads
    # `project_ids` and `fetch_limit` off the spec and ignores every other field
    # on it: no filter, no scope, no sort, no direction, no grouping, no search
    # term and no keyset cursor is applied, and the rows come back in whatever
    # order the `World` dict holds them. A paging, ordering, grouping or search
    # claim made through this class is therefore vacuous — a "second page"
    # driven through it is the first page again. Those semantics belong to the
    # set-based SQL and are proved against it in
    # `tests/database/test_constraint_portfolio_reads.py`.

    def get_project_settings_for(
        self, principal_id: str, project_ids: object
    ) -> dict[str, ConstraintProjectSettings]:
        wanted = set(project_ids)  # type: ignore[call-overload]
        return {
            project_id: settings
            for (owner, project_id), settings in self._world.constraint_settings.items()
            if owner == principal_id and project_id in wanted
        }

    def list_categories_for(
        self,
        principal_id: str,
        project_ids: object,
        *,
        include_states: object = None,
    ) -> tuple[ConstraintCategoryRow, ...]:
        wanted = set(project_ids)  # type: ignore[call-overload]
        rows = tuple(
            row
            for (owner, project_id), found in self._world.constraint_categories.items()
            if owner == principal_id and project_id in wanted
            for row in found
        )
        if include_states is None:
            return rows
        return tuple(row for row in rows if row.state in include_states)  # type: ignore[operator]

    def list_portfolio_constraints(
        self, principal_id: str, *, spec: object
    ) -> tuple[PersistedConstraintRecord, ...]:
        wanted = set(spec.project_ids)  # type: ignore[attr-defined]
        found = tuple(
            record
            for (owner, _identifier), record in self._world.project_constraints.items()
            if owner == principal_id and record.project_id in wanted
        )
        return found[: spec.fetch_limit]  # type: ignore[attr-defined]

    def portfolio_sync_summary(
        self, principal_id: str, project_ids: object, constraint_ids: object
    ) -> dict[str, ConstraintSyncFacts]:
        del constraint_ids
        return {
            project_id: self.sync_summary(principal_id, project_id, ())
            for project_id in project_ids  # type: ignore[attr-defined]
        }

    def portfolio_overview_facts(
        self, principal_id: str, *, as_of: datetime, calendars: object
    ) -> dict[str, ConstraintOverviewFacts]:
        return {
            calendar.project_id: self.overview_facts(
                principal_id,
                calendar.project_id,
                as_of=as_of,
                project_today=calendar.project_today,
                due_soon_through=calendar.due_soon_through,
            )
            for calendar in calendars  # type: ignore[attr-defined]
        }


class FakeConstraintManagementUnitOfWork(ConstraintManagementUnitOfWork):
    def __init__(self, world: World) -> None:
        self._world = world
        self._record_events = FakeRecordEventStager(world.record_events)

    def __enter__(self) -> ConstraintManagementUnitOfWork:
        self._record_events.begin()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._record_events.settle(committed=exc is None)

    @property
    def record_events(self) -> RecordEventStager:
        return self._record_events

    @property
    def constraints(self) -> ConstraintManagementRepository:
        return _ConstraintReads(self._world)

    @property
    def projects(self) -> ProjectRepository:
        # The same `_Projects` the gateway unit of work hands out, over the same
        # `World`, so a Constraint service that locks a Project in the fake sees
        # exactly the Projects the rest of the scene created -- plus the
        # scene's own synthetic Constraint Projects, which `World.constraint_
        # projects` explains are held separately so they do not appear in every
        # Continuity listing in the repository.
        return _ConstraintPlaneProjects(self._world)


class _Situations(SituationRepository):
    """Situations over the `World`, with the partition predicate written out.

    The predicate is the point: every method adds `principal_id == <caller>`, so
    a Situation another Principal owns is answered exactly as an absent one.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def open_situation(
        self,
        *,
        principal_id: str,
        title: str,
        description: str | None,
        object_refs: tuple[str, ...],
    ) -> Situation:
        now = utc_now()
        situation = Situation(
            situation_id=issue_identifier(IdKind.SITUATION),
            principal_id=principal_id,
            title=title,
            state=SituationState.OPEN,
            opened_at=now,
            created_at=now,
            updated_at=now,
            description=description,
            object_refs=tuple(object_refs),
        )
        self._world.situations.append(situation)
        return situation

    def close_situation(
        self,
        *,
        principal_id: str,
        situation_id: str,
        outcome: str,
        evidence_kind: ClosureEvidenceKind,
        evidence_ref: str,
    ) -> Situation:
        if not evidence_ref.strip():
            raise ValueError("closing a situation records the evidence that closed it")
        current = self.get_situation(principal_id, situation_id)
        if current is None or current.kind is not SituationKind.CONTEXT:
            raise UnknownScopeError
        now = utc_now()
        closed = Situation(
            situation_id=current.situation_id,
            principal_id=current.principal_id,
            title=current.title,
            state=SituationState.CLOSED,
            opened_at=current.opened_at,
            created_at=current.created_at,
            updated_at=now,
            description=current.description,
            object_refs=current.object_refs,
            closed_at=now,
            outcome=outcome,
        )
        self._world.situations[self._world.situations.index(current)] = closed
        return closed

    def get_situation(self, principal_id: str, situation_id: str) -> Situation | None:
        return next(
            (
                row
                for row in self._world.situations
                if row.situation_id == situation_id and row.principal_id == principal_id
            ),
            None,
        )

    def list_situations(
        self, principal_id: str, state_filter: SituationState | None = None
    ) -> tuple[Situation, ...]:
        self._world.fail("list_situations")
        # Context Situations only, as `SqlSituationRepository.list_situations`
        # selects them (record lineage S1 contract section 8, F22).
        rows = [
            row
            for row in self._world.situations
            if row.principal_id == principal_id and row.kind is SituationKind.CONTEXT
        ]
        if state_filter is not None:
            rows = [row for row in rows if row.state is state_filter]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return tuple(rows)


def _refuse_a_held_project_number(world: World, project: Project) -> None:
    """The in-memory twin of `a_project_number_is_unique_per_principal`."""
    if project.project_number is None:
        return
    for row in world.projects:
        if (
            row.principal_id == project.principal_id
            and row.project_id != project.project_id
            and row.project_number == project.project_number
        ):
            raise ProjectNumberConflictError


class _Projects(ProjectRepository):
    """Projects and the Project-Situation link, partitioned like everything else."""

    def __init__(self, world: World) -> None:
        self._world = world

    def add_project(
        self,
        *,
        principal_id: str,
        name: str,
        description: str | None,
        participants: tuple[str, ...],
    ) -> Project:
        now = utc_now()
        project = Project(
            project_id=issue_identifier(IdKind.PROJECT),
            principal_id=principal_id,
            name=name,
            state=ProjectState.ACTIVE,
            opened_at=now,
            created_at=now,
            updated_at=now,
            description=description,
            participants=tuple(participants),
            version=1,
        )
        self._world.projects.append(project)
        return project

    def get_project(self, principal_id: str, project_id: str) -> Project | None:
        return next(
            (
                row
                for row in self._world.projects
                if row.project_id == project_id and row.principal_id == principal_id
            ),
            None,
        )

    def get_project_entity_link(
        self, principal_id: str, project_id: str
    ) -> ProjectEntityLink | None:
        return next(
            (
                row
                for row in self._world.project_entity_links
                if row.project_id == project_id and row.principal_id == principal_id
            ),
            None,
        )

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
        rows = [row for row in self._world.projects if row.principal_id == principal_id]
        if state is not None:
            rows = [row for row in rows if row.state is state]
        if query is not None:
            needle = query.casefold()
            rows = [row for row in rows if needle in row.name.casefold()]
        if exact_name is not None:
            target = exact_name.strip()
            rows = [row for row in rows if row.name.strip() == target]
        rows.sort(key=lambda row: (row.created_at, row.project_id), reverse=True)
        if after is not None:
            if not any(row.project_id == after for row in rows):
                raise WorkCursorError
            rows = rows[
                next(
                    (index + 1 for index, row in enumerate(rows) if row.project_id == after),
                    len(rows),
                ) :
            ]
        if limit is not None:
            rows = rows[:limit]
        return tuple(rows)

    def link_situation(
        self,
        *,
        principal_id: str,
        project_id: str,
        situation_id: str,
        evidence_kind: ClosureEvidenceKind,
        evidence_ref: str,
    ) -> None:
        if not evidence_ref.strip():
            raise ValueError("linking a situation to a project records the evidence for it")
        project = self.get_project(principal_id, project_id)
        situation = _Situations(self._world).get_situation(principal_id, situation_id)
        if project is None or situation is None:
            raise UnknownScopeError
        link = (principal_id, project_id, situation_id, evidence_ref)
        if link not in self._world.project_situations:
            self._world.project_situations.append(link)

    def lock_project(self, principal_id: str, project_id: str) -> Project | None:
        return self.get_project(principal_id, project_id)

    def persist_project(self, project: Project) -> None:
        _refuse_a_held_project_number(self._world, project)
        self._world.projects = [
            project if row.project_id == project.project_id else row for row in self._world.projects
        ]

    def persist_history(self, entry: ProjectHistoryEntry) -> None:
        self._world.project_history.append(entry)

    def history_for_key(
        self, principal_id: str, idempotency_key: str
    ) -> ProjectHistoryEntry | None:
        return next(
            (
                entry
                for entry in self._world.project_history
                if entry.principal_id == principal_id and entry.idempotency_key == idempotency_key
            ),
            None,
        )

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
        return execute_update_project(
            self,
            principal_id=principal_id,
            project_id=project_id,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            name=name,
            description=description,
            state=state,
            now=now,
            aliases=aliases,
            project_number=project_number,
            sector=sector,
            type_=type_,
            address=address,
            city=city,
            county=county,
            address_state=address_state,
            zip_=zip_,
            value=value,
            scheduled_start=scheduled_start,
            contract_start=contract_start,
            actual_start=actual_start,
            scheduled_finish=scheduled_finish,
            contract_finish=contract_finish,
            actual_finish=actual_finish,
            clear_fields=clear_fields,
        )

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
        return execute_close_project(
            self,
            principal_id=principal_id,
            project_id=project_id,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            now=now,
        )


class _ConstraintPlaneProjects(_Projects):
    """`_Projects`, widened to the scene's synthetic Constraint Projects.

    Reads only. Everything a Constraint transaction is entitled to do with a
    Project is ask whose it is, so the two methods that answer that are the two
    that consult the extra store; `add_project` and the rest are inherited
    unchanged and still write into the one Continuity list.
    """

    def _owned(self, principal_id: str, project_id: str) -> Project | None:
        for project in self._world.constraint_projects:
            if project.principal_id == principal_id and project.project_id == project_id:
                return project
        return None

    def get_project(self, principal_id: str, project_id: str) -> Project | None:
        found = super().get_project(principal_id, project_id)
        return found if found is not None else self._owned(principal_id, project_id)

    def lock_project(self, principal_id: str, project_id: str) -> Project | None:
        found = super().lock_project(principal_id, project_id)
        return found if found is not None else self._owned(principal_id, project_id)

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
        """Enumeration, widened to the scene's Constraint Projects (PC-CM-RUN01-WP06).

        The third read a Constraint transaction is entitled to make of a
        Project, and it joins `get_project` and `lock_project` for the reason
        they are overridden: the scene holds its synthetic Constraint Projects
        apart from the Continuity list, so an inherited enumeration would report
        that a Principal owning one of them owns no Projects at all.

        **The partition predicate is applied here and not left to the base
        class.** A portfolio read's whole isolation claim is that the set it
        spans is this Principal's, so a fake that enumerated across Principals
        would make every cross-Project isolation assertion pass for the wrong
        reason. The extra rows are filtered on `principal_id` exactly as
        `_Projects.list_projects` filters the Continuity ones, and `_owned`
        above applies the same predicate for the single-Project reads.
        """
        inherited = super().list_projects(
            principal_id,
            after=after,
            state=state,
            query=query,
            exact_name=exact_name,
            limit=None,
        )
        known = {project.project_id for project in inherited}
        extra = [
            project
            for project in self._world.constraint_projects
            if project.principal_id == principal_id and project.project_id not in known
        ]
        if state is not None:
            extra = [project for project in extra if project.state is state]
        rows = [*inherited, *extra]
        rows.sort(key=lambda row: (row.created_at, row.project_id), reverse=True)
        return tuple(rows if limit is None else rows[:limit])


class _ContinuityAuthoring(ContinuityAuthoringRepository):
    """Idempotent user-directed continuity writes over a `World`."""

    def __init__(self, world: World) -> None:
        self._world = world

    def recall(self, principal_id: str, idempotency_key: str) -> AuthoringReceipt | None:
        return self._world.authoring_keys.get((principal_id, idempotency_key))

    def reserve(
        self,
        *,
        principal_id: str,
        idempotency_key: str,
        capability: str,
        payload_digest: str,
        object_id: str,
    ) -> bool:
        prior = self.recall(principal_id, idempotency_key)
        if prior is not None:
            if prior.payload_digest != payload_digest or prior.capability != capability:
                raise AuthoringConflictError
            return False
        self._world.authoring_keys[(principal_id, idempotency_key)] = AuthoringReceipt(
            capability=capability,
            object_id=object_id,
            payload_digest=payload_digest,
        )
        return True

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
        now = utc_now()
        project = Project(
            project_id=project_id,
            principal_id=principal_id,
            name=name,
            state=ProjectState.ACTIVE,
            opened_at=now,
            created_at=now,
            updated_at=now,
            description=description,
            version=1,
            aliases=aliases or (),
            project_number=project_number,
            sector=sector,
            type=type_,
            address=address,
            city=city,
            county=county,
            address_state=address_state,
            zip=zip_,
            value=value,
            scheduled_start=scheduled_start,
            contract_start=contract_start,
            actual_start=actual_start,
            scheduled_finish=scheduled_finish,
            contract_finish=contract_finish,
            actual_finish=actual_finish,
        )
        _refuse_a_held_project_number(self._world, project)
        self._world.projects.append(project)
        try:
            self._mint_bound_project_entity(
                principal_id=principal_id,
                project_id=project_id,
                name=name,
                now=now,
            )
        except ValueError:
            self._world.projects.remove(project)
            raise
        return project

    def _mint_bound_project_entity(
        self,
        *,
        principal_id: str,
        project_id: str,
        name: str,
        now: datetime,
    ) -> None:
        canonical_name = normalize_name(name)
        claimed = [
            entity
            for entity in self._world.entities
            if entity.principal_id == principal_id
            and entity.entity_type is EntityType.PROJECT
            and entity.canonical_name == canonical_name
            and entity.status
            in (EntityStatus.ACTIVE, EntityStatus.INACTIVE, EntityStatus.HISTORICAL)
        ]
        if claimed:
            raise ValueError("an active project-type canonical name is already held")
        entity = Entity(
            entity_id=issue_identifier(IdKind.ENTITY),
            principal_id=principal_id,
            entity_type=EntityType.PROJECT,
            canonical_name=canonical_name,
            display_name=name,
            status=EntityStatus.ACTIVE,
            created_at=now,
            updated_at=now,
            version=1,
        )
        self._world.entities.append(entity)
        self._world.project_entity_links.append(
            ProjectEntityLink(
                principal_id=principal_id,
                project_id=project_id,
                linkage_state=ProjectEntityLinkageState.BOUND,
                created_at=now,
                updated_at=now,
                project_entity_id=entity.entity_id,
            )
        )

    def author_situation(
        self,
        *,
        principal_id: str,
        situation_id: str,
        title: str,
        description: str | None,
    ) -> Situation:
        now = utc_now()
        situation = Situation(
            situation_id=situation_id,
            principal_id=principal_id,
            title=title,
            state=SituationState.OPEN,
            opened_at=now,
            created_at=now,
            updated_at=now,
            description=description,
        )
        self._world.situations.append(situation)
        return situation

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
    ) -> tuple[ContinuityTask, str]:
        now = utc_now()
        task = ContinuityTask(
            task_id=task_id,
            principal_id=principal_id,
            title=title,
            state=TaskState.OPEN,
            evidence_state=ContinuityEvidenceState.ACCEPTED,
            origin_evidence_ref=None,
            opened_at=now,
            created_at=now,
            updated_at=now,
            due_at=due_at,
            project_id=project_id,
            situation_id=situation_id,
            acceptance_kind=ContinuityAcceptanceKind.DIRECT_PRINCIPAL,
        )
        self._world.continuity_tasks.append(task)
        return task, issue_identifier(IdKind.LIFECYCLE_EVENT)


class _Pulse(PulseRepository):
    """The Pulse over the `World`: stored items, and the real derivation.

    `derive_pulse` runs the *production* pure function over the Principal's
    accepted, open continuity, so a test cannot pass here against a ranking the
    store would not reproduce. The accepted-only filter is written out below for
    the same reason the SQL writes it as a `WHERE` clause: it is the property
    under test, not a convenience.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def generate_pulse(self, principal_id: str) -> tuple[PulseItem, ...]:
        return ()

    def dismiss_pulse_item(self, principal_id: str, pulse_id: str) -> None:
        self._world.dismissed_pulse_ids.add(pulse_id)

    def derive_pulse(self, principal_id: str, now: datetime) -> tuple[PulseItem, ...]:
        return derive_pulse(
            principal_id=principal_id,
            now=now,
            commitments=[
                row
                for row in self._world.commitments
                if row.principal_id == principal_id
                and row.evidence_state is ContinuityEvidenceState.ACCEPTED
            ],
            tasks=[
                row
                for row in self._world.continuity_tasks
                if row.principal_id == principal_id
                and row.evidence_state is ContinuityEvidenceState.ACCEPTED
            ],
            decisions=[
                row
                for row in self._world.continuity_decisions
                if row.principal_id == principal_id
                and row.evidence_state is ContinuityEvidenceState.ACCEPTED
            ],
            obligations=tuple(self._world.framed_obligations),
            dismissed_pulse_ids=frozenset(self._world.dismissed_pulse_ids),
        )


class _Entities(EntitiesRepository):
    """The entity plane over `World`, partition-first.

    Every method takes `principal_id` and applies it before anything else, so
    an entity belonging to another Principal is answered exactly as an absent
    one. The write methods repeat the SQL repository's entity-reference guard
    rather than trusting the caller: in the real schema those columns are
    foreign keys that span every Principal, so "the row exists" and "the row is
    mine" are different questions, and only the second one is safe.
    """

    def __init__(self, world: World, record_events: RecordEventStager | None = None) -> None:
        self._world = world
        # WP-RE-04: the buffer `resolve_mention` stages its unledgered Entity
        # create into (G1-EM-002). The fake ledger's seams stage nothing: the
        # S-A/S-B/S-C seams are SQL and are proven against Postgres.
        self._record_events: RecordEventStager = (
            FakeRecordEventStager([]) if record_events is None else record_events
        )

    @property
    def record_events(self) -> RecordEventStager:
        return self._record_events

    # --- guards ----------------------------------------------------------

    def _mine(self, principal_id: str, entity_id: str) -> Entity | None:
        return next(
            (
                entity
                for entity in self._world.entities
                if entity.entity_id == entity_id and entity.principal_id == principal_id
            ),
            None,
        )

    def _require_own(self, principal_id: str, *entity_ids: str | None) -> None:
        for entity_id in entity_ids:
            if entity_id is not None and self._mine(principal_id, entity_id) is None:
                raise UnknownScopeError("an entity operation names an entity outside this scope")

    # --- reads -----------------------------------------------------------

    def search(
        self,
        principal_id: str,
        query: str,
        entity_type: EntityType | None = None,
        limit: int = 50,
        *,
        after_entity_id: str | None = None,
    ) -> list[EntitySummary]:
        self._world.fail("entities.search")
        # Parity with `SqlEntityRepository.search`, which calls
        # `_require_row_limit`. This clamped a non-positive limit to fifty while
        # the double's five other bounded reads refused one — so the single read
        # that guard's own docstring is written about was the one place the fake
        # and the server disagreed about what a caller may ask for.
        _refuse_empty_limit(limit)
        for entity in self._world.entities:
            if entity.principal_id == principal_id:
                # The rule `SqlEntityRepository._row_to_summary` enforces:
                # refuse to serve a stored name the resolver's equality
                # predicate could never match. The fake holds real `Entity`
                # records, so this can only fire on one assembled around the
                # constructor -- which is exactly what an adversarial test does.
                #
                # **Deliberately stricter than the server, and this said
                # "parity" until the ninth review measured it.** The server
                # reaches its mapper only for the rows a page actually returns,
                # so an unnormalized row outside the page does not stop a search
                # there; here the sweep is over the whole partition, so one
                # unnormalized row anywhere refuses every search. Stricter is
                # the safe direction for a fake -- it cannot hide a defect --
                # but a test asserting "search refuses while any unnormalized
                # row exists" would pass here and be false of production.
                # Carried in the plan's section 5 rather than narrowed, because
                # narrowing it would weaken the one place this rule is cheap to
                # enforce.
                _refuse_unnormalized_name(entity.canonical_name)
        needle = query.casefold()

        def hit(value: str | None) -> bool:
            """One substring test, on the server's terms.

            `ILIKE '%…%'` with `_contains`' escaping is a literal substring
            match, so `%` and `_` in a query stay literal here as well: `in` on
            a casefolded string has no metacharacters to begin with. A `NULL`
            column (`job_title`, `role_text`) answers no rather than raising,
            which is what `NULL ILIKE …` does on the server.
            """
            return value is not None and needle in value.casefold()

        def matches_context(entity_id: str) -> bool:
            """The five `RI-ENT-WP-09` match paths `SqlEntityRepository.search` adds.

            Held here for the reason the keyset below is: a fake that matched
            differently would let a unit test assert a search the server does
            not perform.

            **One new divergence, stated rather than hidden.** The server
            matches the relationship type's *label*, which lives in
            `entity_relationship_types` -- a taxonomy table seeded by migration
            and held on the server. This `World` has no taxonomy rows at all, so
            the fake matches the relationship type's *code* instead. The codes
            and their seeded labels differ in punctuation and case rather than
            in words (`works_for` against "Works for"), so a one-word query
            reaches the same edges through both; a query spanning the word
            boundary does not. `tests/database` is where the label match itself
            is measured.
            """
            names = any(
                name.entity_id == entity_id
                and name.principal_id == principal_id
                and name.state is EntityNameState.ACTIVE
                # `WP09-DECISION-1`: the two types the recorded alias decision
                # was written about stay out of a browse result, derived from
                # the enum rather than spelled as literals.
                and name.name_type_code not in (NameTypeCode.ALIAS, NameTypeCode.HISTORICAL_NAME)
                and (hit(name.display_value) or hit(name.normalized_value))
                for name in self._world.entity_names
            )
            methods = any(
                method.entity_id == entity_id
                and method.principal_id == principal_id
                and method.state is EntityCommunicationMethodState.ACTIVE
                and hit(method.normalized_value)
                for method in self._world.entity_communication_methods
            )
            organization_names = {
                organization.entity_id: (organization.canonical_name, organization.display_name)
                for organization in self._world.entities
                if organization.principal_id == principal_id
            }
            affiliations = any(
                affiliation.person_entity_id == entity_id
                and affiliation.principal_id == principal_id
                and affiliation.state is PersonOrganizationAffiliationState.ACTIVE
                and (
                    hit(affiliation.job_title)
                    or any(
                        hit(value)
                        for value in organization_names.get(
                            affiliation.organization_entity_id or "", ()
                        )
                    )
                )
                for affiliation in self._world.entity_person_organization_affiliations
            )
            participations = any(
                participation.participant_entity_id == entity_id
                and participation.principal_id == principal_id
                and participation.state is EntityProjectParticipationState.ACTIVE
                and (hit(participation.role_text) or hit(participation.project_display_name))
                for participation in self._world.entity_project_participations
            )
            relationships = any(
                entity_id in (edge.from_entity_id, edge.to_entity_id)
                and edge.principal_id == principal_id
                and edge.state is RelationshipState.ACTIVE
                and hit(edge.relationship_type.value)
                for edge in self._world.entity_relationships
            )
            return names or methods or affiliations or participations or relationships

        matched = [
            entity
            for entity in self._world.entities
            if entity.principal_id == principal_id
            and (entity_type is None or entity.entity_type is entity_type)
            and (
                needle in entity.canonical_name.casefold()
                or needle in entity.display_name.casefold()
                or matches_context(entity.entity_id)
            )
        ]
        matched.sort(key=lambda entity: (entity.canonical_name, entity.entity_id))
        # Mirrors `SqlEntityRepository.search`'s keyset: the cursor names the
        # last entity of the previous page, and its position in *this* read's
        # `(canonical_name, entity_id)` order is what the rows come after. Held
        # here as well, because a fake that paged differently would let a unit
        # test assert a walk the server does not perform.
        if after_entity_id is not None:
            position = next(
                (
                    (entity.canonical_name, entity.entity_id)
                    for entity in self._world.entities
                    if entity.principal_id == principal_id and entity.entity_id == after_entity_id
                ),
                None,
            )
            if position is None:
                raise UnknownScopeError("a search cursor names an entity in this scope")
            matched = [
                entity for entity in matched if (entity.canonical_name, entity.entity_id) > position
            ]

        def affiliated_organizations(entity_id: str) -> tuple[str, ...]:
            """The current employers, on `SqlEntityRepository.search`'s terms.

            Ordered by the organization's display name then the affiliation
            identifier and cut at `EntitySummary.DISAMBIGUATOR_CEILING`, which
            is the same deterministic cut the server's `row_number()` window
            makes -- a fake that cut differently would let a test assert a
            browse row the server never renders.
            """
            names = {
                organization.entity_id: organization.display_name
                for organization in self._world.entities
                if organization.principal_id == principal_id
            }
            found = sorted(
                (names[affiliation.organization_entity_id], affiliation.affiliation_id)
                for affiliation in self._world.entity_person_organization_affiliations
                if affiliation.person_entity_id == entity_id
                and affiliation.principal_id == principal_id
                and affiliation.state is PersonOrganizationAffiliationState.ACTIVE
                and affiliation.organization_entity_id in names
            )
            return tuple(name for name, _ in found[: EntitySummary.DISAMBIGUATOR_CEILING])

        def project_roles(entity_id: str) -> tuple[str, ...]:
            """The current project engagements, cut on the same terms."""
            found = sorted(
                (
                    (
                        participation.project_display_name,
                        participation.participation_id,
                        participation.role_text,
                    )
                    for participation in self._world.entity_project_participations
                    if participation.participant_entity_id == entity_id
                    and participation.principal_id == principal_id
                    and participation.state is EntityProjectParticipationState.ACTIVE
                ),
                key=lambda item: (item[0], item[1]),
            )
            return tuple(
                EntitySummary.project_role(project, role)
                for project, _, role in found[: EntitySummary.DISAMBIGUATOR_CEILING]
            )

        return [
            EntitySummary(
                entity_id=entity.entity_id,
                entity_type=entity.entity_type,
                canonical_name=entity.canonical_name,
                display_name=entity.display_name,
                status=entity.status,
                affiliated_organizations=affiliated_organizations(entity.entity_id),
                project_roles=project_roles(entity.entity_id),
            )
            for entity in matched[:limit]
        ]

    def get(self, principal_id: str, entity_id: str) -> Entity | None:
        self._world.fail("entities.get")
        return self._mine(principal_id, entity_id)

    def external_identifiers(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[ExternalIdentifier]:
        self._world.fail("entities.external_identifiers")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                identifier
                for identifier in self._world.entity_identifiers
                if identifier.principal_id == principal_id and identifier.entity_id == entity_id
            ),
            key=lambda identifier: identifier.identifier_id,
        )
        return found if limit is None else found[:limit]

    def aliases(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityAlias]:
        self._world.fail("entities.aliases")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                alias
                for alias in self._world.entity_aliases
                if alias.principal_id == principal_id and alias.entity_id == entity_id
            ),
            key=lambda alias: alias.alias_id,
        )
        return found if limit is None else found[:limit]

    def names(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityName]:
        self._world.fail("entities.names")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                name
                for name in self._world.entity_names
                if name.principal_id == principal_id and name.entity_id == entity_id
            ),
            key=lambda name: name.entity_name_id,
        )
        return found if limit is None else found[:limit]

    def organization_profile(
        self, principal_id: str, entity_id: str
    ) -> EntityOrganizationProfile | None:
        self._world.fail("entities.organization_profile")
        return next(
            (
                profile
                for profile in self._world.entity_organization_profiles
                if profile.principal_id == principal_id and profile.entity_id == entity_id
            ),
            None,
        )

    def addresses(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityAddress]:
        self._world.fail("entities.addresses")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                address
                for address in self._world.entity_addresses
                if address.principal_id == principal_id and address.entity_id == entity_id
            ),
            key=lambda address: address.entity_address_id,
        )
        return found if limit is None else found[:limit]

    def communication_methods(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityCommunicationMethod]:
        self._world.fail("entities.communication_methods")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                method
                for method in self._world.entity_communication_methods
                if method.principal_id == principal_id and method.entity_id == entity_id
            ),
            key=lambda method: method.communication_method_id,
        )
        return found if limit is None else found[:limit]

    def project_participations_as_project(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityProjectParticipation]:
        self._world.fail("entities.project_participations_as_project")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                row
                for row in self._world.entity_project_participations
                if row.principal_id == principal_id and row.project_entity_id == entity_id
            ),
            key=lambda row: row.participation_id,
        )
        return found if limit is None else found[:limit]

    def project_participations_as_participant(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityProjectParticipation]:
        self._world.fail("entities.project_participations_as_participant")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                row
                for row in self._world.entity_project_participations
                if row.principal_id == principal_id and row.participant_entity_id == entity_id
            ),
            key=lambda row: row.participation_id,
        )
        return found if limit is None else found[:limit]

    def person_organization_affiliations_as_person(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[PersonOrganizationAffiliation]:
        self._world.fail("entities.person_organization_affiliations_as_person")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                row
                for row in self._world.entity_person_organization_affiliations
                if row.principal_id == principal_id and row.person_entity_id == entity_id
            ),
            key=lambda row: row.affiliation_id,
        )
        return found if limit is None else found[:limit]

    def person_organization_affiliations_as_organization(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[PersonOrganizationAffiliation]:
        self._world.fail("entities.person_organization_affiliations_as_organization")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                row
                for row in self._world.entity_person_organization_affiliations
                if row.principal_id == principal_id and row.organization_entity_id == entity_id
            ),
            key=lambda row: row.affiliation_id,
        )
        return found if limit is None else found[:limit]

    # --- RI-ENT-WP-08: the six families' write path ---------------------------
    #
    # In-memory equivalents of `SqlEntityRepository`'s writes. They exist so a
    # caller written against `EntitiesRepository` can be exercised without a
    # database, and they reproduce the three refusals that matter to such a
    # caller -- another Principal's record, a merged-away endpoint, and a
    # stale or unreachable version -- rather than only the happy path, because
    # a double that cannot refuse teaches a caller that refusals do not exist.
    #
    # **`supersede_*` writes the successor here too.** It takes the successor
    # record, as the port does, and a caller that superseded a row through
    # this double sees the replacement row afterwards -- not just a state
    # change on the row it replaced. A double that took the successor and
    # dropped it would let a test pass over a correction that never wrote the
    # corrected value.
    #
    # What it deliberately does *not* reproduce is uniqueness. The five active
    # uniqueness indexes those tables carry are the reason the real
    # `supersede_*` orders its statements the way it does, and re-deciding
    # here which rows collide would make this file a second, unversioned
    # statement of the schema -- one that would drift from the migrations
    # without any test noticing. Collisions are the database's answer and are
    # proved against a database, in `tests/database/`.
    #
    # The one visible shortcut: the real write marks the predecessor
    # SUPERSEDED, inserts, and *then* names the successor, because only the
    # last order satisfies a non-deferrable self-referencing foreign key. This
    # double names the successor in the same replace, since a list of
    # dataclasses has no foreign key to satisfy. Refusal order is preserved,
    # which is the part a caller can observe: a stale or unreachable
    # predecessor is refused before the successor is inserted, so a refused
    # correction leaves no orphaned row behind.

    def _writable(self, principal_id: str, entity_id: str) -> None:
        entity = self._mine(principal_id, entity_id)
        if entity is None:
            raise UnknownScopeError("a write names an entity outside this scope")
        if entity.status is EntityStatus.MERGED_REDIRECT:
            raise MergedEndpointError("a write names an entity that was merged away")

    def _transition(
        self,
        rows: list[Any],
        principal_id: str,
        key: str,
        identifier: str,
        expected_version: int,
        subject: str,
        **changes: object,
    ) -> None:
        for index, row in enumerate(rows):
            if row.principal_id != principal_id or getattr(row, key) != identifier:
                continue
            if row.version != expected_version:
                raise StaleDirectedVersionError(f"the expected {subject} version is stale")
            rows[index] = replace(row, version=row.version + 1, **changes)  # type: ignore[arg-type]
            return
        raise UnknownScopeError(f"a {subject} write names a row outside this scope")

    def _insert_entity_name(self, principal_id: str, entity_name: EntityName) -> None:
        self._world.fail("entities.record_entity_name")
        if entity_name.principal_id != principal_id:
            raise ValueError("an entity name belongs to the acting Principal")
        self._writable(principal_id, entity_name.entity_id)
        self._world.entity_names.append(entity_name)

    def record_entity_name(self, principal_id: str, entity_name: EntityName) -> None:
        self._insert_entity_name(principal_id, entity_name)

    def supersede_entity_name(
        self,
        principal_id: str,
        *,
        entity_name_id: str,
        successor: EntityName,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.supersede_entity_name")
        if successor.entity_name_id == entity_name_id:
            raise ValueError("an entity name is not superseded by itself")
        self._transition(
            self._world.entity_names,
            principal_id,
            "entity_name_id",
            entity_name_id,
            expected_version,
            "entity name",
            state=EntityNameState.SUPERSEDED,
            superseded_by_entity_name_id=successor.entity_name_id,
            updated_at=at,
        )
        self._insert_entity_name(principal_id, successor)

    def retire_entity_name(
        self, principal_id: str, *, entity_name_id: str, expected_version: int, at: datetime
    ) -> None:
        self._world.fail("entities.retire_entity_name")
        self._transition(
            self._world.entity_names,
            principal_id,
            "entity_name_id",
            entity_name_id,
            expected_version,
            "entity name",
            state=EntityNameState.RETIRED,
            is_preferred=False,
            retired_at=at,
            updated_at=at,
        )

    def record_organization_profile(
        self, principal_id: str, profile: EntityOrganizationProfile
    ) -> None:
        self._world.fail("entities.record_organization_profile")
        if profile.principal_id != principal_id:
            raise ValueError("an organization profile belongs to the acting Principal")
        self._writable(principal_id, profile.entity_id)
        subject = self._mine(principal_id, profile.entity_id)
        if subject is None or subject.entity_type is not EntityType.ORGANIZATION:
            raise ValueError("an organization profile describes an organization entity")
        self._world.entity_organization_profiles.append(profile)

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
        self._world.fail("entities.revise_organization_profile")
        self._transition(
            self._world.entity_organization_profiles,
            principal_id,
            "entity_id",
            entity_id,
            expected_version,
            "organization profile",
            organization_kind_code=organization_kind_code,
            legal_identity_status_code=legal_identity_status_code,
            jurisdiction_code=jurisdiction_code,
            registration_identifier=registration_identifier,
            updated_at=at,
        )

    def _insert_entity_address(self, principal_id: str, address: EntityAddress) -> None:
        self._world.fail("entities.record_entity_address")
        if address.principal_id != principal_id:
            raise ValueError("an entity address belongs to the acting Principal")
        self._writable(principal_id, address.entity_id)
        self._world.entity_addresses.append(address)

    def record_entity_address(self, principal_id: str, address: EntityAddress) -> None:
        self._insert_entity_address(principal_id, address)

    def supersede_entity_address(
        self,
        principal_id: str,
        *,
        entity_address_id: str,
        successor: EntityAddress,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.supersede_entity_address")
        if successor.entity_address_id == entity_address_id:
            raise ValueError("an entity address is not superseded by itself")
        self._transition(
            self._world.entity_addresses,
            principal_id,
            "entity_address_id",
            entity_address_id,
            expected_version,
            "entity address",
            state=EntityAddressState.SUPERSEDED,
            superseded_by_entity_address_id=successor.entity_address_id,
            updated_at=at,
        )
        self._insert_entity_address(principal_id, successor)

    def retire_entity_address(
        self, principal_id: str, *, entity_address_id: str, expected_version: int, at: datetime
    ) -> None:
        self._world.fail("entities.retire_entity_address")
        self._transition(
            self._world.entity_addresses,
            principal_id,
            "entity_address_id",
            entity_address_id,
            expected_version,
            "entity address",
            state=EntityAddressState.RETIRED,
            is_preferred=False,
            retired_at=at,
            updated_at=at,
        )

    def _insert_communication_method(
        self, principal_id: str, method: EntityCommunicationMethod
    ) -> None:
        self._world.fail("entities.record_communication_method")
        if method.principal_id != principal_id:
            raise ValueError("a communication method belongs to the acting Principal")
        self._writable(principal_id, method.entity_id)
        self._world.entity_communication_methods.append(method)

    def record_communication_method(
        self, principal_id: str, method: EntityCommunicationMethod
    ) -> None:
        self._insert_communication_method(principal_id, method)

    def supersede_communication_method(
        self,
        principal_id: str,
        *,
        communication_method_id: str,
        successor: EntityCommunicationMethod,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.supersede_communication_method")
        if successor.communication_method_id == communication_method_id:
            raise ValueError("a communication method is not superseded by itself")
        self._transition(
            self._world.entity_communication_methods,
            principal_id,
            "communication_method_id",
            communication_method_id,
            expected_version,
            "communication method",
            state=EntityCommunicationMethodState.SUPERSEDED,
            superseded_by_communication_method_id=successor.communication_method_id,
            updated_at=at,
        )
        self._insert_communication_method(principal_id, successor)

    def retire_communication_method(
        self,
        principal_id: str,
        *,
        communication_method_id: str,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.retire_communication_method")
        self._transition(
            self._world.entity_communication_methods,
            principal_id,
            "communication_method_id",
            communication_method_id,
            expected_version,
            "communication method",
            state=EntityCommunicationMethodState.RETIRED,
            is_preferred=False,
            retired_at=at,
            updated_at=at,
        )

    def _insert_project_participation(
        self, principal_id: str, participation: EntityProjectParticipation
    ) -> None:
        self._world.fail("entities.record_project_participation")
        if participation.principal_id != principal_id:
            raise ValueError("a project participation belongs to the acting Principal")
        self._writable(principal_id, participation.project_entity_id)
        self._writable(principal_id, participation.participant_entity_id)
        self._world.entity_project_participations.append(participation)

    def record_project_participation(
        self, principal_id: str, participation: EntityProjectParticipation
    ) -> None:
        # Mirror `an_active_project_participation_is_unique_per_project_and_role`
        # on create only. PostgreSQL treats NULL `role_code` as distinct, so a
        # missing code never collides; this double keeps that hole rather than
        # inventing a uniqueness the index does not have.
        if participation.role_code is not None:
            for held in self._world.entity_project_participations:
                if (
                    held.principal_id == principal_id
                    and held.state is EntityProjectParticipationState.ACTIVE
                    and held.project_entity_id == participation.project_entity_id
                    and held.participant_entity_id == participation.participant_entity_id
                    and held.role_code == participation.role_code
                ):
                    raise DuplicateDirectedFactError("an identical active record is recorded")
        self._insert_project_participation(principal_id, participation)

    def supersede_project_participation(
        self,
        principal_id: str,
        *,
        participation_id: str,
        successor: EntityProjectParticipation,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.supersede_project_participation")
        if successor.participation_id == participation_id:
            raise ValueError("a project participation is not superseded by itself")
        self._transition(
            self._world.entity_project_participations,
            principal_id,
            "participation_id",
            participation_id,
            expected_version,
            "project participation",
            state=EntityProjectParticipationState.SUPERSEDED,
            superseded_by_participation_id=successor.participation_id,
            updated_at=at,
        )
        self._insert_project_participation(principal_id, successor)

    def retire_project_participation(
        self, principal_id: str, *, participation_id: str, expected_version: int, at: datetime
    ) -> None:
        self._world.fail("entities.retire_project_participation")
        self._transition(
            self._world.entity_project_participations,
            principal_id,
            "participation_id",
            participation_id,
            expected_version,
            "project participation",
            state=EntityProjectParticipationState.RETIRED,
            retired_at=at,
            updated_at=at,
        )

    def _insert_person_organization_affiliation(
        self, principal_id: str, affiliation: PersonOrganizationAffiliation
    ) -> None:
        self._world.fail("entities.record_person_organization_affiliation")
        if affiliation.principal_id != principal_id:
            raise ValueError("an affiliation belongs to the acting Principal")
        self._writable(principal_id, affiliation.person_entity_id)
        if affiliation.organization_entity_id is not None:
            self._writable(principal_id, affiliation.organization_entity_id)
        self._world.entity_person_organization_affiliations.append(affiliation)

    def record_person_organization_affiliation(
        self, principal_id: str, affiliation: PersonOrganizationAffiliation
    ) -> None:
        self._insert_person_organization_affiliation(principal_id, affiliation)

    def supersede_person_organization_affiliation(
        self,
        principal_id: str,
        *,
        affiliation_id: str,
        successor: PersonOrganizationAffiliation,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.supersede_person_organization_affiliation")
        if successor.affiliation_id == affiliation_id:
            raise ValueError("an affiliation is not superseded by itself")
        self._transition(
            self._world.entity_person_organization_affiliations,
            principal_id,
            "affiliation_id",
            affiliation_id,
            expected_version,
            "affiliation",
            state=PersonOrganizationAffiliationState.SUPERSEDED,
            superseded_by_affiliation_id=successor.affiliation_id,
            updated_at=at,
        )
        self._insert_person_organization_affiliation(principal_id, successor)

    def retire_person_organization_affiliation(
        self,
        principal_id: str,
        *,
        affiliation_id: str,
        expected_version: int,
        at: datetime,
        effective_to: datetime | None = None,
    ) -> None:
        self._world.fail("entities.retire_person_organization_affiliation")
        self._transition(
            self._world.entity_person_organization_affiliations,
            principal_id,
            "affiliation_id",
            affiliation_id,
            expected_version,
            "affiliation",
            state=PersonOrganizationAffiliationState.RETIRED,
            retired_at=at,
            updated_at=at,
            **({} if effective_to is None else {"effective_to": effective_to}),
        )

    # --- RI-ENT-WP-08: RI-ENT-WP-07's assertion surface -----------------------
    #
    # In-memory equivalents of `SqlEntityRepository`'s six assertion methods,
    # here because RI-ENT-WP-08 declared them on `EntitiesRepository` and this
    # class implements that port. Same reasoning as the write block above: a
    # caller written against the port has to be exercisable without a
    # database, and a double that only ever succeeds teaches a caller that
    # refusals do not exist.
    #
    # These reproduce the server's refusals, never better ones. The six
    # families above split a failed versioned write two ways through
    # `_refuse_stale_or_absent`; `entity_assertions`' supersession does not,
    # and neither does `supersede_assertion` below. The asymmetry is real,
    # it is the server's, and it is disclosed at that method rather than
    # quietly improved on here.

    def record_assertion(self, principal_id: str, assertion: EntityAssertion) -> None:
        self._world.fail("entities.record_assertion")
        if assertion.principal_id != principal_id:
            raise ValueError("an assertion belongs to the acting Principal")
        # Only the sixth target is checked, for the reason
        # `SqlEntityRepository.record_assertion` gives: the other five carry a
        # composite `(id, principal_id)` foreign key and are same-Principal by
        # construction, while `target_organization_profile_entity_id` is a
        # plain single-column reference this writer has to check itself.
        if assertion.target_organization_profile_entity_id is not None:
            self._writable(principal_id, assertion.target_organization_profile_entity_id)
        self._world.entity_assertions.append(assertion)

    def assertion(self, principal_id: str, assertion_id: str) -> EntityAssertion | None:
        self._world.fail("entities.assertion")
        return next(
            (
                held
                for held in self._world.entity_assertions
                if held.principal_id == principal_id and held.assertion_id == assertion_id
            ),
            None,
        )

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
        self._world.fail("entities.assertions_targeting")
        named = {
            field_name: value
            for field_name, value in (
                ("target_entity_name_id", target_entity_name_id),
                ("target_entity_address_id", target_entity_address_id),
                ("target_communication_method_id", target_communication_method_id),
                ("target_participation_id", target_participation_id),
                ("target_affiliation_id", target_affiliation_id),
                (
                    "target_organization_profile_entity_id",
                    target_organization_profile_entity_id,
                ),
            )
            if value is not None
        }
        if len(named) != 1:
            raise ValueError("a targeted assertion read names exactly one subject")
        _refuse_empty_limit(limit)
        ((field_name, value),) = named.items()
        found = sorted(
            (
                held
                for held in self._world.entity_assertions
                if held.principal_id == principal_id and getattr(held, field_name) == value
            ),
            key=lambda held: held.assertion_id,
        )
        return found if limit is None else found[:limit]

    def supersede_assertion(
        self,
        principal_id: str,
        *,
        assertion_id: str,
        superseded_by_assertion_id: str,
        expected_version: int,
        at: datetime,
    ) -> None:
        self._world.fail("entities.supersede_assertion")
        if superseded_by_assertion_id == assertion_id:
            raise ValueError("an assertion is not superseded by itself")
        # `superseded_by_assertion_id` is checked and then deliberately not
        # stored: `entity_assertions` carries no backward pointer, only the
        # forward `supersedes_assertion_id` the successor row holds. A fake
        # that recorded it anyway would let a test read a column the schema
        # does not have.
        #
        # Written out longhand rather than through `_transition`, and this is
        # the one place in this class where that is deliberate.
        # `entity_assertions`' supersession collapses both failure modes into
        # a single `UnknownScopeError` -- a row this Principal cannot reach
        # and a reachable row at another version get the same refusal, with
        # the same words -- where the six RI-ENT-WP-08 record families split
        # them through `_refuse_stale_or_absent` into `UnknownScopeError` for
        # the unreachable row and `StaleDirectedVersionError` for the stale
        # one. `_transition` draws that split, correctly, for the six; it
        # cannot express the collapse without changing their behaviour, so it
        # is left untouched and this method does its own walk.
        #
        # This double reproduces the server's answer rather than a better
        # one. A double that refuses more precisely than production teaches a
        # caller a distinction production will never make: code written
        # against a `StaleDirectedVersionError` branch here would pass every
        # test and then never take that branch against
        # `SqlEntityRepository.supersede_assertion`, whose only failure
        # branch is `rowcount == 0`. The message below is the server's own,
        # verbatim, so the two refusals are indistinguishable to a caller.
        #
        # Making the server split them instead is the arguably better end
        # state and is a deliberate RI-ENT-WP-07 follow-up that has NOT been
        # taken: it is a behaviour change to landed production code and needs
        # database-tier proof, and RI-ENT-WP-08's own acceptance wording is to
        # surface optimistic-version conflicts as the repository already
        # classifies them.
        for index, held in enumerate(self._world.entity_assertions):
            if held.principal_id != principal_id or held.assertion_id != assertion_id:
                continue
            if held.version != expected_version:
                break
            self._world.entity_assertions[index] = replace(
                held,
                state=EntityAssertionState.SUPERSEDED,
                assertion_status=AssertionStatus.SUPERSEDED,
                version=held.version + 1,
                updated_at=at,
            )
            return
        raise UnknownScopeError("a supersession names an assertion this write read unchanged")

    def record_assertion_evidence(
        self, principal_id: str, evidence: EntityAssertionEvidence
    ) -> None:
        self._world.fail("entities.record_assertion_evidence")
        if evidence.principal_id != principal_id:
            raise ValueError("assertion evidence belongs to the acting Principal")
        self._world.entity_assertion_evidence.append(evidence)

    def assertion_evidence(
        self, principal_id: str, assertion_id: str, *, limit: int | None = None
    ) -> list[EntityAssertionEvidence]:
        self._world.fail("entities.assertion_evidence")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                held
                for held in self._world.entity_assertion_evidence
                if held.principal_id == principal_id and held.assertion_id == assertion_id
            ),
            key=lambda held: held.evidence_id,
        )
        return found if limit is None else found[:limit]

    def entities_by_identifier(
        self,
        principal_id: str,
        namespace: ExternalIdentifierNamespace,
        normalized_value: str,
    ) -> list[tuple[Entity, ExternalIdentifier]]:
        self._world.fail("entities.entities_by_identifier")
        matched = [
            (entity, identifier)
            for identifier in self._world.entity_identifiers
            if identifier.principal_id == principal_id
            and identifier.namespace is namespace
            and identifier.normalized_value == normalized_value
            and (entity := self._mine(principal_id, identifier.entity_id)) is not None
        ]
        return sorted(matched, key=lambda pair: pair[0].entity_id)

    def entities_by_alias(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityAlias]]:
        self._world.fail("entities.entities_by_alias")
        matched = [
            (entity, alias)
            for alias in self._world.entity_aliases
            if alias.principal_id == principal_id
            and alias.normalized_value == normalized_value
            and (entity := self._mine(principal_id, alias.entity_id)) is not None
        ]
        return sorted(matched, key=lambda pair: (pair[0].entity_id, pair[1].alias_id))

    def entities_by_canonical_name(self, principal_id: str, normalized_value: str) -> list[Entity]:
        self._world.fail("entities.entities_by_canonical_name")
        return sorted(
            (
                entity
                for entity in self._world.entities
                if entity.principal_id == principal_id and entity.canonical_name == normalized_value
            ),
            key=lambda entity: entity.entity_id,
        )

    # --- RI-ENT-WP-09: the two normalized-value reads --------------------
    #
    # `entities_by_alias`' question — "who, if anyone, is called this" — asked
    # of `entity_names` and `entity_communication_methods`. Two properties of
    # `SqlEntityRepository`'s statements are reproduced here exactly, because
    # both are properties a resolution answer's safety is decided from, and a
    # double that answered either more generously than the server would let a
    # unit test assert a resolution the server never makes:
    #
    # * **The active-state filter.** The server restricts each read to
    #   `EntityNameState.ACTIVE` / `EntityCommunicationMethodState.ACTIVE`, so a
    #   superseded or retired row is not a claimant of its value. Held here from
    #   the same enum members rather than a spelled `"active"`, on the terms
    #   `_transition_alias` and the identifier reads already state. Note this is
    #   narrower than `names`/`communication_methods`, which read a family *by
    #   entity* and hand a caller the row's own `state` to judge; a read *by
    #   value* is asked which rows still make a claim, and a retired one does
    #   not.
    # * **Equality on the normalized value.** Never a substring, never
    #   case-folded again, never fuzzy. `search` is this class's substring
    #   surface and these are not: resolution asks who *is* this, and for that a
    #   partial match is evidence of nothing.
    #
    # Neither pages, on the port docstrings' own terms — resolution must see
    # every claimant of a value to decide whether that value is contested, and a
    # page is the one shape that could let a claimant fall off the end and leave
    # a genuinely contested value reading as a clean match. Neither takes a
    # `limit`, so `_refuse_empty_limit` does not apply to them. The entity comes
    # from `_mine`, the same partition-guarded lookup the other joined reads
    # use, so a row whose entity is absent or held by another Principal produces
    # no candidate at all.

    def entities_by_typed_name(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityName]]:
        self._world.fail("entities.entities_by_typed_name")
        matched = [
            (entity, name)
            for name in self._world.entity_names
            if name.principal_id == principal_id
            and name.state is EntityNameState.ACTIVE
            and name.normalized_value == normalized_value
            and (entity := self._mine(principal_id, name.entity_id)) is not None
        ]
        return sorted(matched, key=lambda pair: (pair[0].entity_id, pair[1].entity_name_id))

    def entities_by_communication_value(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityCommunicationMethod]]:
        self._world.fail("entities.entities_by_communication_value")
        matched = [
            (entity, method)
            for method in self._world.entity_communication_methods
            if method.principal_id == principal_id
            and method.state is EntityCommunicationMethodState.ACTIVE
            and method.normalized_value == normalized_value
            and (entity := self._mine(principal_id, method.entity_id)) is not None
        ]
        return sorted(
            matched, key=lambda pair: (pair[0].entity_id, pair[1].communication_method_id)
        )

    def assignments(
        self,
        principal_id: str,
        entity_id: str,
        active_only: bool = True,
        *,
        limit: int | None = None,
    ) -> list[Assignment]:
        self._world.fail("entities.assignments")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                assignment
                for assignment in self._world.entity_assignments
                if assignment.principal_id == principal_id
                and assignment.entity_id == entity_id
                and (not active_only or assignment.state is AssignmentState.ACTIVE)
            ),
            key=lambda assignment: assignment.assignment_id,
        )
        return found if limit is None else found[:limit]

    def relationships(
        self,
        principal_id: str,
        entity_id: str,
        direction: str = "any",
        *,
        limit: int | None = None,
        after_relationship_id: str | None = None,
    ) -> list[EntityRelationship]:
        self._world.fail("entities.relationships")
        if direction not in ("any", "outgoing", "incoming"):
            raise ValueError("an entity relationship direction is any, outgoing, or incoming")
        _refuse_empty_limit(limit)
        if after_relationship_id is not None:
            validate_identifier(after_relationship_id, IdKind.ENTITY_RELATIONSHIP)
            # Refused here too, because the server refuses it. A fake that
            # emptied the page instead would let a unit test assert a
            # continuation the database does not perform.
            if not any(
                relationship.principal_id == principal_id
                and relationship.relationship_id == after_relationship_id
                for relationship in self._world.entity_relationships
            ):
                raise UnknownScopeError("a relationship cursor names an edge in this scope")
        found = sorted(
            (
                relationship
                for relationship in self._world.entity_relationships
                if relationship.principal_id == principal_id
                and _touches(relationship, entity_id, direction)
                # Strictly after, matching the SQL keyset exactly. `>=` here
                # would re-serve the last edge of the previous page, and a test
                # written against this fake would then prove a continuation
                # semantics the database does not implement.
                and (
                    after_relationship_id is None
                    or relationship.relationship_id > after_relationship_id
                )
            ),
            key=lambda relationship: relationship.relationship_id,
        )
        return found if limit is None else found[:limit]

    # --- writes ----------------------------------------------------------

    def create(self, principal_id: str, entity: Entity) -> Entity:
        self._world.fail("entities.create")
        if entity.principal_id != principal_id:
            raise ValueError("an entity belongs to the acting Principal")
        _refuse_unnormalized_name(entity.canonical_name)
        held = self._mine(entity.principal_id, entity.entity_id)
        if held is not None:
            if held != entity:
                raise ValueError("an entity identifier cannot be rebound to different values")
            return held
        self._require_own(entity.principal_id, entity.superseded_by_entity_id)
        _refuse_taken_identifier(
            next(
                (held for held in self._world.entities if held.entity_id == entity.entity_id),
                None,
            ),
            entity.entity_id,
            "an entity",
        )
        self._world.entities.append(entity)
        return entity

    def bind_identifier(
        self, principal_id: str, entity_id: str, identifier: ExternalIdentifier
    ) -> None:
        self._world.fail("entities.bind_identifier")
        if identifier.entity_id != entity_id:
            raise ValueError("an external identifier binds to the entity it names")
        if identifier.principal_id != principal_id:
            raise ValueError("an external identifier belongs to the acting Principal")
        if not is_normalized_identifier(identifier.namespace, identifier.normalized_value):
            raise ValueError("an external identifier is stored in the form resolution compares in")
        self._require_own(principal_id, entity_id)
        # The partial unique `an_active_external_identifier_binding_is_unique`,
        # spelled out in Python. This double keyed on `(entity_id, namespace,
        # normalized_value)` with no reference to `state` at all, which *was*
        # the server's rule until `2fe4e13fb449` replaced the total unique with
        # a partial one and did not come back here. Three properties of the
        # index that replaced it, and the old key disagreed with two of them:
        #
        # * it is over the **active** row only, so recording a retired binding
        #   and then its replacement writes twice where the total unique the
        #   table was created with wrote once. Ignoring `state` made that second
        #   write a silent no-op here, leaving the entity with no active binding
        #   while reporting success -- a green unit test over a write path that
        #   does something else;
        # * it spans the **Principal**, not the entity, so an address that is
        #   already another entity's current identity is refused rather than
        #   absorbed. Ignoring `state` and keying on the entity made that
        #   *accepted* here and refused by the server, which is the direction a
        #   double must never diverge in: it admits what production rejects;
        # * a row outside `ACTIVE` participates in no uniqueness at all, so it
        #   is always written.
        if identifier.state is IdentifierState.ACTIVE:
            holder = next(
                (
                    held.entity_id
                    for held in self._world.entity_identifiers
                    if held.principal_id == principal_id
                    and held.state is IdentifierState.ACTIVE
                    and held.namespace is identifier.namespace
                    and held.normalized_value == identifier.normalized_value
                ),
                None,
            )
            if holder is not None:
                if holder != entity_id:
                    # Typed, because the server's is typed since `WP-RI-A-02`
                    # and both still subclass `ValueError`. A fake that kept the
                    # bare class would let a unit test prove that a caller cannot
                    # tell this permanent conflict from the retryable race the
                    # server reports as `UnsettledBindingError`.
                    raise ConflictedIdentifierError(
                        "an active external identity binds exactly one entity"
                    )
                return
        _refuse_taken_identifier(
            next(
                (
                    held
                    for held in self._world.entity_identifiers
                    if held.identifier_id == identifier.identifier_id
                ),
                None,
            ),
            identifier.identifier_id,
            "an external identifier",
        )
        self._world.entity_identifiers.append(identifier)

    def record_alias(self, principal_id: str, alias: EntityAlias) -> None:
        self._world.fail("entities.record_alias")
        if alias.principal_id != principal_id:
            raise ValueError("an alias belongs to the acting Principal")
        _refuse_unnormalized_name(alias.normalized_value)
        self._require_own(principal_id, alias.entity_id)
        # `an_active_alias_is_unique_per_entity_and_type`, and the same
        # correction as `bind_identifier` above, from the same cause: this keyed
        # on `(entity_id, alias_type, normalized_value)` and ignored `state`, so
        # once `2fe4e13fb449` made that unique partial, retiring a name form and
        # recording the one that replaced it no-opped here and wrote two rows on
        # the server. Only the first of that method's
        # three divergences applies -- this unique is already per entity, so a
        # conflicting active row can only ever be this entity's own and there is
        # nothing to refuse.
        if alias.state is AliasState.ACTIVE:
            for held in self._world.entity_aliases:
                if (
                    held.principal_id == principal_id
                    and held.state is AliasState.ACTIVE
                    and held.entity_id == alias.entity_id
                    and held.alias_type is alias.alias_type
                    and held.normalized_value == alias.normalized_value
                ):
                    return
        _refuse_taken_identifier(
            next(
                (held for held in self._world.entity_aliases if held.alias_id == alias.alias_id),
                None,
            ),
            alias.alias_id,
            "an alias",
        )
        self._world.entity_aliases.append(alias)

    # --- WP-RI-A-02: the paged child reads ---------------------------------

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
        self._world.fail("entities.identifier_page")
        _refuse_empty_limit(limit)
        self._require_own(principal_id, entity_id)
        found = sorted(
            (
                identifier
                for identifier in self._world.entity_identifiers
                if identifier.principal_id == principal_id
                and identifier.entity_id == entity_id
                and (states is None or identifier.state in states)
                and (namespaces is None or identifier.namespace in namespaces)
            ),
            key=lambda identifier: identifier.identifier_id,
        )
        return _child_page(
            found,
            cursor=after_identifier_id,
            key=lambda identifier: identifier.identifier_id,
            known=[
                identifier.identifier_id
                for identifier in self._world.entity_identifiers
                if identifier.principal_id == principal_id and identifier.entity_id == entity_id
            ],
            limit=limit,
        )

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
        self._world.fail("entities.alias_page")
        _refuse_empty_limit(limit)
        self._require_own(principal_id, entity_id)
        found = sorted(
            (
                alias
                for alias in self._world.entity_aliases
                if alias.principal_id == principal_id
                and alias.entity_id == entity_id
                and (states is None or alias.state in states)
                and (alias_types is None or alias.alias_type in alias_types)
            ),
            key=lambda alias: alias.alias_id,
        )
        return _child_page(
            found,
            cursor=after_alias_id,
            key=lambda alias: alias.alias_id,
            known=[
                alias.alias_id
                for alias in self._world.entity_aliases
                if alias.principal_id == principal_id and alias.entity_id == entity_id
            ],
            limit=limit,
        )

    # --- RI-ENT-WP-10: the record families' paged reads --------------------
    #
    # `alias_page`'s body over each family's own list and primary key, through
    # the same `_child_page` helper, so the keyset and the cursor refusal are
    # stated once for every paged read this fake serves.

    def name_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_entity_name_id: str | None = None,
    ) -> EntityChildPage[EntityName]:
        self._world.fail("entities.name_page")
        _refuse_empty_limit(limit)
        self._require_own(principal_id, entity_id)
        mine = [
            name
            for name in self._world.entity_names
            if name.principal_id == principal_id and name.entity_id == entity_id
        ]
        return _child_page(
            sorted(mine, key=lambda name: name.entity_name_id),
            cursor=after_entity_name_id,
            key=lambda name: name.entity_name_id,
            known=[name.entity_name_id for name in mine],
            limit=limit,
        )

    def address_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_entity_address_id: str | None = None,
    ) -> EntityChildPage[EntityAddress]:
        self._world.fail("entities.address_page")
        _refuse_empty_limit(limit)
        self._require_own(principal_id, entity_id)
        mine = [
            address
            for address in self._world.entity_addresses
            if address.principal_id == principal_id and address.entity_id == entity_id
        ]
        return _child_page(
            sorted(mine, key=lambda address: address.entity_address_id),
            cursor=after_entity_address_id,
            key=lambda address: address.entity_address_id,
            known=[address.entity_address_id for address in mine],
            limit=limit,
        )

    def communication_method_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_communication_method_id: str | None = None,
    ) -> EntityChildPage[EntityCommunicationMethod]:
        self._world.fail("entities.communication_method_page")
        _refuse_empty_limit(limit)
        self._require_own(principal_id, entity_id)
        mine = [
            method
            for method in self._world.entity_communication_methods
            if method.principal_id == principal_id and method.entity_id == entity_id
        ]
        return _child_page(
            sorted(mine, key=lambda method: method.communication_method_id),
            cursor=after_communication_method_id,
            key=lambda method: method.communication_method_id,
            known=[method.communication_method_id for method in mine],
            limit=limit,
        )

    def participation_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        perspective: str,
        limit: int,
        after_participation_id: str | None = None,
    ) -> EntityChildPage[EntityProjectParticipation]:
        self._world.fail("entities.participation_page")
        _refuse_empty_limit(limit)
        end = _participation_end(perspective)
        self._require_own(principal_id, entity_id)
        mine = [
            row
            for row in self._world.entity_project_participations
            if row.principal_id == principal_id and end(row) == entity_id
        ]
        return _child_page(
            sorted(mine, key=lambda row: row.participation_id),
            cursor=after_participation_id,
            key=lambda row: row.participation_id,
            known=[row.participation_id for row in mine],
            limit=limit,
        )

    # --- WP-RI-A-02: the governed write path -------------------------------
    #
    # The server's ordering, spelled out in Python: the entity guard first and
    # its outcome read before anything else is written, then the child write,
    # then the evidence, then the ledger row. A fake that wrote the child first
    # would let a unit test prove that a stale expectation leaves partial state
    # behind, which is the one property this path exists to guarantee.

    def mutation_replay_for(
        self,
        idempotency_key: str,
        request_digest: str,
        *,
        principal_id: str,
        capability: str,
    ) -> EntityMutationReceipt | None:
        held = self._world.entity_mutations.get((principal_id, capability, idempotency_key))
        if held is None:
            return None
        digest, receipt = held
        if digest != request_digest:
            raise EntityIdempotencyConflictError(
                "an entity idempotency key is bound to a different request"
            )
        return replace(receipt, created=False)

    def admit_mutation(self, request: EntityWriteRequest) -> EntityMutationAdmission:
        self._world.fail("entities.admit_mutation")
        key = (request.principal_id, request.capability, request.idempotency_key)
        if key in self._world.entity_mutations:
            # The unique constraint, reached when a concurrent writer claimed the
            # key between the service's replay pre-read and here. The pre-read is
            # an optimisation; this is the decision.
            raise EntityIdempotencyConflictError(
                "an entity idempotency key is bound to a different request"
            )
        # **The transaction, spelled out.** A governed write touches up to four
        # collections and any of them may refuse; on the server every one of
        # those refusals rolls the whole statement back, so a caller that was
        # told `duplicate_fact` about an alias finds the entity's version
        # unchanged. A fake without this leaves the entity advanced and the
        # child untouched -- a state the database cannot produce, and one a unit
        # test would then be free to assert.
        snapshot = (
            list(self._world.entities),
            list(self._world.entity_aliases),
            list(self._world.entity_identifiers),
        )
        try:
            if request.operation is EntityWriteOperation.CREATE:
                receipt = self._create_entity(request)
            else:
                receipt = self._mutate_entity(request)
        except Exception:
            self._world.entities[:] = snapshot[0]
            self._world.entity_aliases[:] = snapshot[1]
            self._world.entity_identifiers[:] = snapshot[2]
            raise
        self._world.entity_mutations[key] = (request.payload_digest, receipt)
        return EntityMutationAdmission(receipt=receipt, created=True)

    def _create_entity(self, request: EntityWriteRequest) -> EntityMutationReceipt:
        entity_id = str(request.minted_entity_id)
        for identifier in request.initial_identifiers:
            self._refuse_a_claimed_address(
                request.principal_id, identifier.namespace, identifier.normalized_value, entity_id
            )
        entity = Entity(
            entity_id=entity_id,
            principal_id=request.principal_id,
            entity_type=EntityType(str(request.entity_type)),
            canonical_name=str(request.canonical_name),
            display_name=str(request.display_name),
            status=EntityStatus.ACTIVE,
            created_at=request.server_received_at,
            updated_at=request.server_received_at,
            version=1,
        )
        self._world.entities.append(entity)
        for alias in request.initial_aliases:
            self._world.entity_aliases.append(
                EntityAlias(
                    alias_id=alias.alias_id,
                    entity_id=entity_id,
                    alias_type=alias.alias_type,
                    normalized_value=alias.normalized_value,
                    display_value=alias.display_value,
                    principal_id=request.principal_id,
                )
            )
        for identifier in request.initial_identifiers:
            self._world.entity_identifiers.append(
                ExternalIdentifier(
                    identifier_id=identifier.identifier_id,
                    entity_id=entity_id,
                    namespace=identifier.namespace,
                    normalized_value=identifier.normalized_value,
                    display_value=identifier.display_value,
                    principal_id=request.principal_id,
                )
            )
        links = self._record_evidence(request)
        return EntityMutationReceipt(
            event_id=request.event_id,
            capability=request.capability,
            record_family=request.record_family,
            record_id=entity_id,
            entity_id=entity_id,
            entity_version=1,
            entity_status=EntityStatus.ACTIVE,
            idempotency_key=request.idempotency_key,
            issued_at=request.server_received_at,
            created=True,
            evidence_link_ids=links,
        )

    def _mutate_entity(self, request: EntityWriteRequest) -> EntityMutationReceipt:
        entity_id = str(request.entity_id)
        entity = self._mine(request.principal_id, entity_id)
        if entity is None:
            raise UnknownScopeError("an entity write names an entity outside this scope")
        if entity.status is EntityStatus.MERGED_REDIRECT:
            raise HistoricalEntityError(str(entity.superseded_by_entity_id))
        operation = request.operation
        status = entity.status
        archived_from = entity.archived_from_status
        display_name = entity.display_name
        canonical_name = entity.canonical_name
        if operation is EntityWriteOperation.UPDATE:
            if request.status is not None:
                if status is EntityStatus.ARCHIVED:
                    raise DuplicateEntityFactError(
                        "an archived entity is restored rather than updated"
                    )
                status = EntityStatus(request.status)
            display_name = request.display_name or display_name
            canonical_name = request.canonical_name or canonical_name
        elif operation is EntityWriteOperation.ARCHIVE:
            if status is EntityStatus.ARCHIVED:
                raise DuplicateEntityFactError("an archived entity is already withdrawn")
            archived_from = status
            status = EntityStatus.ARCHIVED
        elif operation is EntityWriteOperation.RESTORE:
            if status is not EntityStatus.ARCHIVED:
                raise DuplicateEntityFactError("an entity that is not archived cannot be restored")
            status = EntityStatus(str(archived_from))
            archived_from = None
        # The guard, and its outcome read before anything else is written.
        if entity.version != request.expected_version:
            raise StaleEntityVersionError("the expected entity version is stale")
        new_version = entity.version + 1
        self._world.entities[self._world.entities.index(entity)] = replace(
            entity,
            display_name=display_name,
            canonical_name=canonical_name,
            status=status,
            archived_from_status=archived_from,
            version=new_version,
            updated_at=request.server_received_at,
        )
        record_id = entity_id
        child_id: str | None = None
        child_version: int | None = None
        child_state: str | None = None
        superseded: tuple[str, ...] = ()
        if operation is EntityWriteOperation.UPDATE:
            corrected = (
                request.canonical_name is not None
                and request.canonical_name != entity.canonical_name
            )
            if corrected:
                written = self._add_alias_row(
                    request,
                    entity_id=entity_id,
                    alias_id=str(request.minted_child_id),
                    alias_type=AliasType.FORMER_NAME,
                    normalized_value=entity.canonical_name,
                    display_value=entity.display_name,
                    effective_from=None,
                    effective_to=None,
                    refuse_a_duplicate=False,
                )
                if written:
                    child_id = str(request.minted_child_id)
                    child_version = 1
                    child_state = AliasState.ACTIVE.value
        elif operation in (
            EntityWriteOperation.BIND_IDENTIFIER,
            EntityWriteOperation.SUPERSEDE_IDENTIFIER,
        ):
            child_id = str(request.minted_child_id)
            self._add_binding_row(request, entity_id=entity_id, identifier_id=child_id)
            child_version = 1
            child_state = IdentifierState.ACTIVE.value
            record_id = child_id
            if operation is EntityWriteOperation.SUPERSEDE_IDENTIFIER:
                self._transition_identifier(
                    request, state=IdentifierState.SUPERSEDED, successor=child_id
                )
                superseded = (str(request.target_child_id),)
        elif operation is EntityWriteOperation.RETIRE_IDENTIFIER:
            self._transition_identifier(request, state=IdentifierState.RETIRED, successor=None)
            record_id = child_id = str(request.target_child_id)
            child_version = int(request.target_child_version or 0) + 1
            child_state = IdentifierState.RETIRED.value
        elif operation in (EntityWriteOperation.ADD_ALIAS, EntityWriteOperation.SUPERSEDE_ALIAS):
            child_id = str(request.minted_child_id)
            self._add_alias_row(
                request,
                entity_id=entity_id,
                alias_id=child_id,
                alias_type=AliasType(str(request.alias_type)),
                normalized_value=str(request.normalized_value),
                display_value=str(request.display_value),
                effective_from=request.effective_from,
                effective_to=request.effective_to,
            )
            child_version = 1
            child_state = AliasState.ACTIVE.value
            record_id = child_id
            if operation is EntityWriteOperation.SUPERSEDE_ALIAS:
                self._transition_alias(request, state=AliasState.SUPERSEDED, successor=child_id)
                superseded = (str(request.target_child_id),)
        elif operation is EntityWriteOperation.RETIRE_ALIAS:
            self._transition_alias(request, state=AliasState.RETIRED, successor=None)
            record_id = child_id = str(request.target_child_id)
            child_version = int(request.target_child_version or 0) + 1
            child_state = AliasState.RETIRED.value
        links = self._record_evidence(request)
        return EntityMutationReceipt(
            event_id=request.event_id,
            capability=request.capability,
            record_family=request.record_family,
            record_id=record_id,
            entity_id=entity_id,
            entity_version=new_version,
            entity_status=status,
            idempotency_key=request.idempotency_key,
            issued_at=request.server_received_at,
            created=True,
            child_id=child_id,
            child_version=child_version,
            child_state=child_state,
            superseded_ids=superseded,
            evidence_link_ids=links,
        )

    def _refuse_a_claimed_address(
        self,
        principal_id: str,
        namespace: ExternalIdentifierNamespace,
        normalized_value: str,
        entity_id: str,
    ) -> None:
        """`an_active_external_identifier_binding_is_unique`, in Python.

        Two different refusals, because the two are different facts: an address
        another entity currently holds is permanent and never transferred, and
        one this entity already holds is a duplicate rather than a binding that
        was made.
        """
        holder = next(
            (
                held.entity_id
                for held in self._world.entity_identifiers
                if held.principal_id == principal_id
                and held.state is IdentifierState.ACTIVE
                and held.namespace is namespace
                and held.normalized_value == normalized_value
            ),
            None,
        )
        if holder is None:
            return
        if holder != entity_id:
            raise ConflictedIdentifierError("an active external identity binds exactly one entity")
        raise DuplicateEntityFactError("this entity already holds that external identity")

    def _add_binding_row(
        self, request: EntityWriteRequest, *, entity_id: str, identifier_id: str
    ) -> None:
        namespace = ExternalIdentifierNamespace(str(request.namespace))
        self._refuse_a_claimed_address(
            request.principal_id, namespace, str(request.normalized_value), entity_id
        )
        self._world.entity_identifiers.append(
            ExternalIdentifier(
                identifier_id=identifier_id,
                entity_id=entity_id,
                namespace=namespace,
                normalized_value=str(request.normalized_value),
                display_value=str(request.display_value),
                principal_id=request.principal_id,
                effective_from=request.effective_from,
                effective_to=request.effective_to,
            )
        )

    def _add_alias_row(
        self,
        request: EntityWriteRequest,
        *,
        entity_id: str,
        alias_id: str,
        alias_type: AliasType,
        normalized_value: str,
        display_value: str,
        effective_from: datetime | None,
        effective_to: datetime | None,
        refuse_a_duplicate: bool = True,
    ) -> bool:
        held = any(
            alias.principal_id == request.principal_id
            and alias.entity_id == entity_id
            and alias.state is AliasState.ACTIVE
            and alias.alias_type is alias_type
            and alias.normalized_value == normalized_value
            for alias in self._world.entity_aliases
        )
        if held:
            if refuse_a_duplicate:
                raise DuplicateEntityFactError("this entity already carries that name form")
            return False
        self._world.entity_aliases.append(
            EntityAlias(
                alias_id=alias_id,
                entity_id=entity_id,
                alias_type=alias_type,
                normalized_value=normalized_value,
                display_value=display_value,
                principal_id=request.principal_id,
                effective_from=effective_from,
                effective_to=effective_to,
            )
        )
        return True

    def _transition_identifier(
        self, request: EntityWriteRequest, *, state: IdentifierState, successor: str | None
    ) -> None:
        held = next(
            (
                identifier
                for identifier in self._world.entity_identifiers
                if identifier.principal_id == request.principal_id
                and identifier.identifier_id == request.target_child_id
                and identifier.entity_id == request.entity_id
            ),
            None,
        )
        if held is None:
            raise UnknownScopeError("an identifier transition names a record outside this scope")
        if held.version != request.target_child_version:
            raise StaleEntityVersionError("the expected identifier version is stale")
        if held.state is not IdentifierState.ACTIVE:
            raise DuplicateEntityFactError("that binding has already left service")
        self._world.entity_identifiers[self._world.entity_identifiers.index(held)] = replace(
            held,
            state=state,
            retired_at=request.server_received_at,
            updated_at=request.server_received_at,
            version=held.version + 1,
            superseded_by_identifier_id=successor,
        )

    def _transition_alias(
        self, request: EntityWriteRequest, *, state: AliasState, successor: str | None
    ) -> None:
        held = next(
            (
                alias
                for alias in self._world.entity_aliases
                if alias.principal_id == request.principal_id
                and alias.alias_id == request.target_child_id
                and alias.entity_id == request.entity_id
            ),
            None,
        )
        if held is None:
            raise UnknownScopeError("an alias transition names a record outside this scope")
        if held.version != request.target_child_version:
            raise StaleEntityVersionError("the expected alias version is stale")
        if held.state is not AliasState.ACTIVE:
            raise DuplicateEntityFactError("that name form has already left service")
        self._world.entity_aliases[self._world.entity_aliases.index(held)] = replace(
            held,
            state=state,
            retired_at=request.server_received_at,
            updated_at=request.server_received_at,
            version=held.version + 1,
            superseded_by_alias_id=successor,
        )

    def _record_evidence(self, request: EntityWriteRequest) -> tuple[str, ...]:
        for reference in request.evidence:
            if (request.principal_id, reference) not in self._world.entity_evidence_spans:
                raise EntityEvidenceError("an entity write cites evidence outside this scope")
        return request.minted_evidence_link_ids

    # --- WP-RI-06 governance ----------------------------------------------

    def record_observation(self, principal_id: str, observation: EntityObservation) -> None:
        # Parity with `SqlEntityRepository.record_observation`, which refuses an
        # unnormalized value. Without this the fake accepted what the database
        # rejects, so a unit test could store a raw mail envelope here and be
        # cited as evidence that the queue serves such a row.
        _refuse_unnormalized_name(observation.normalized_value)
        self._world.fail("entities.record_observation")
        if observation.principal_id != principal_id:
            raise ValueError("an observation belongs to the acting Principal")
        if observation.entity_id is not None:
            self._require_own(principal_id, observation.entity_id)
        # Partitioned, because `SqlEntityRepository` partitions it. Without the
        # predicate the collision read finds another Principal's row and either
        # tells this caller their own identifier is bound to different values --
        # a verdict computed from a partition they cannot see -- or silently
        # accepts their write as a duplicate of it. `tests/database/
        # test_entity_governance.py` names that comparison as the defect the
        # server was corrected away from, so a fake without it lets a unit test
        # prove the opposite of what the server does.
        for held in self._world.entity_observations:
            if (
                held.observation_id == observation.observation_id
                and held.principal_id == principal_id
            ):
                if held != observation:
                    raise ValueError(
                        "an observation identifier cannot be rebound to different values"
                    )
                return
        _refuse_taken_identifier(
            next(
                (
                    held
                    for held in self._world.entity_observations
                    if held.observation_id == observation.observation_id
                ),
                None,
            ),
            observation.observation_id,
            "an observation",
        )
        self._world.entity_observations.append(observation)

    def observations(
        self,
        principal_id: str,
        entity_id: str | None = None,
        *,
        unresolved_only: bool = False,
        limit: int | None = None,
        after_observation_id: str | None = None,
    ) -> list[EntityObservation]:
        self._world.fail("entities.observations")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                observation
                for observation in self._world.entity_observations
                if observation.principal_id == principal_id
                and (entity_id is None or observation.entity_id == entity_id)
                and (not unresolved_only or observation.entity_id is None)
            ),
            key=lambda observation: observation.observation_id,
        )
        # Mirrors the SQL keyset: the cursor is the primary key the order is
        # taken on, so a fake that paged differently would let a unit test
        # assert a walk the server does not perform.
        if after_observation_id is not None:
            if not any(
                observation.principal_id == principal_id
                and observation.observation_id == after_observation_id
                for observation in self._world.entity_observations
            ):
                raise UnknownScopeError("an observation cursor names an observation in this scope")
            found = [
                observation
                for observation in found
                if observation.observation_id > after_observation_id
            ]
        return found if limit is None else found[:limit]

    def link_observation(self, principal_id: str, observation_id: str, entity_id: str) -> None:
        self._world.fail("entities.link_observation")
        self._require_own(principal_id, entity_id)
        for index, held in enumerate(self._world.entity_observations):
            if held.observation_id == observation_id and held.principal_id == principal_id:
                self._world.entity_observations[index] = replace(held, entity_id=entity_id)
                return
        raise UnknownScopeError("an observation link names an observation outside this scope")

    # --- WP-RI-A-04 ledgers -------------------------------------------------

    def observation(self, principal_id: str, observation_id: str) -> EntityObservation | None:
        self._world.fail("entities.observation")
        return next(
            (
                held
                for held in self._world.entity_observations
                if held.observation_id == observation_id and held.principal_id == principal_id
            ),
            None,
        )

    def record_mutation_event(
        self,
        principal_id: str,
        event: EntityMutationEvent,
        *,
        shape: EntityEventShape | None = None,
    ) -> None:
        self._world.fail("entities.record_mutation_event")
        if event.principal_id != principal_id:
            raise ValueError("a mutation event belongs to the acting Principal")
        held = self.mutation_event(
            principal_id, capability=event.capability, idempotency_key=event.idempotency_key
        )
        if held is not None:
            # Parity with the unique `(principal_id, capability, idempotency_key)`.
            # A fake that appended a second row would let a unit test prove a
            # replay behaviour the constraint does not give.
            if held.request_digest != event.request_digest:
                raise EntityMutationConflictError(
                    "an entity mutation key is held for a different request"
                )
            return
        self._world.entity_mutation_events.append(event)

    def mutation_event(
        self, principal_id: str, *, capability: str, idempotency_key: str
    ) -> EntityMutationEvent | None:
        self._world.fail("entities.mutation_event")
        return next(
            (
                held
                for held in self._world.entity_mutation_events
                if held.principal_id == principal_id
                and held.capability == capability
                and held.idempotency_key == idempotency_key
            ),
            None,
        )

    def record_resolution_decision(
        self, principal_id: str, decision: EntityResolutionDecision
    ) -> None:
        self._world.fail("entities.record_resolution_decision")
        if decision.principal_id != principal_id:
            raise ValueError("a resolution decision belongs to the acting Principal")
        if decision.entity_id is not None:
            self._require_own(principal_id, decision.entity_id)
        # Parity with `UNIQUE (observation_id, sequence)`, which is not
        # partitioned by Principal at the server -- the observation identifier
        # already is.
        for held in self._world.entity_resolution_decisions:
            if (
                held.observation_id == decision.observation_id
                and held.sequence == decision.sequence
            ):
                raise ValueError("one resolution decision per observation and sequence")
        self._world.entity_resolution_decisions.append(decision)

    def resolution_decisions(
        self,
        principal_id: str,
        observation_id: str | None = None,
        *,
        limit: int | None = None,
    ) -> list[EntityResolutionDecision]:
        self._world.fail("entities.resolution_decisions")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                held
                for held in self._world.entity_resolution_decisions
                if held.principal_id == principal_id
                and (observation_id is None or held.observation_id == observation_id)
            ),
            key=lambda held: (held.observation_id, held.sequence),
        )
        return found if limit is None else found[:limit]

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
        self._world.fail("entities.decide_observation")
        if expected_resolution_version < 0:
            raise ValueError("an expected resolution version is not negative")
        if entity_id is not None:
            self._require_own(principal_id, entity_id)
        for index, held in enumerate(self._world.entity_observations):
            if held.observation_id != observation_id or held.principal_id != principal_id:
                continue
            # The whole point of the fake here is that a mismatched version
            # writes *nothing*, exactly as the guarded UPDATE's `WHERE` does. A
            # fake that raised instead would let a test prove a refusal the
            # server expresses as a rowcount.
            if held.resolution_version != expected_resolution_version:
                return False
            changes: dict[str, object] = {"resolution_version": expected_resolution_version + 1}
            if entity_id is not None:
                changes["entity_id"] = entity_id
            if state is not None:
                changes["state"] = state
                changes["state_reason"] = state_reason
            self._world.entity_observations[index] = replace(held, **changes)
            return True
        return False

    def record_fact_evidence_link(self, principal_id: str, link: EntityFactEvidenceLink) -> None:
        self._world.fail("entities.record_fact_evidence_link")
        if link.principal_id != principal_id:
            raise ValueError("an evidence link belongs to the acting Principal")
        if link.entity_id is not None:
            self._require_own(principal_id, link.entity_id)
        _refuse_taken_identifier(
            next(
                (
                    held
                    for held in self._world.entity_fact_evidence_links
                    if held.link_id == link.link_id
                ),
                None,
            ),
            link.link_id,
            "an evidence link",
        )
        self._world.entity_fact_evidence_links.append(link)

    def fact_evidence_links(
        self,
        principal_id: str,
        *,
        entity_observation_id: str | None = None,
        role: EvidenceRole | None = None,
        limit: int | None = None,
    ) -> list[EntityFactEvidenceLink]:
        self._world.fail("entities.fact_evidence_links")
        _refuse_empty_limit(limit)
        found = sorted(
            (
                held
                for held in self._world.entity_fact_evidence_links
                if held.principal_id == principal_id
                and (
                    entity_observation_id is None
                    or held.entity_observation_id == entity_observation_id
                )
                and (role is None or held.role is role)
            ),
            key=lambda held: held.link_id,
        )
        return found if limit is None else found[:limit]

    def record_proposal(self, principal_id: str, proposal: EntityProposal) -> None:
        self._world.fail("entities.record_proposal")
        if proposal.principal_id != principal_id:
            raise ValueError("a proposal belongs to the acting Principal")
        if any(
            held.principal_id == principal_id
            and held.dedupe_sha256 == proposal.dedupe_sha256
            and held.state in OPEN_EQUIVALENT_PROPOSAL_STATES
            for held in self._world.entity_proposals
        ):
            raise ProposalAdmissionConflictError
        # Partitioned, because `SqlEntityRepository` partitions it. Without the
        # predicate the collision read finds another Principal's row and either
        # tells this caller their own identifier is bound to different values --
        # a verdict computed from a partition they cannot see -- or silently
        # accepts their write as a duplicate of it. `tests/database/
        # test_entity_governance.py` names that comparison as the defect the
        # server was corrected away from, so a fake without it lets a unit test
        # prove the opposite of what the server does.
        for held in self._world.entity_proposals:
            if held.proposal_id == proposal.proposal_id and held.principal_id == principal_id:
                if held != proposal:
                    raise ValueError("a proposal identifier cannot be rebound to different values")
                return
        _refuse_taken_identifier(
            next(
                (
                    held
                    for held in self._world.entity_proposals
                    if held.proposal_id == proposal.proposal_id
                ),
                None,
            ),
            proposal.proposal_id,
            "a proposal",
        )
        self._world.entity_proposals.append(proposal)

    def proposal(self, principal_id: str, proposal_id: str) -> EntityProposal | None:
        self._world.fail("entities.proposal")
        return next(
            (
                held
                for held in self._world.entity_proposals
                if held.proposal_id == proposal_id and held.principal_id == principal_id
            ),
            None,
        )

    def proposal_target_version(
        self,
        principal_id: str,
        family: MutationRecordFamily,
        record_id: str,
    ) -> int | None:
        records: Iterable[object]
        version_name = "version"
        id_name = {
            MutationRecordFamily.ENTITY: "entity_id",
            MutationRecordFamily.IDENTIFIER: "identifier_id",
            MutationRecordFamily.ALIAS: "alias_id",
            MutationRecordFamily.ASSIGNMENT: "assignment_id",
            MutationRecordFamily.RELATIONSHIP: "relationship_id",
            MutationRecordFamily.OBSERVATION: "observation_id",
        }.get(family, "")
        records = {
            MutationRecordFamily.ENTITY: self._world.entities,
            MutationRecordFamily.IDENTIFIER: self._world.entity_identifiers,
            MutationRecordFamily.ALIAS: self._world.entity_aliases,
            MutationRecordFamily.ASSIGNMENT: self._world.entity_assignments,
            MutationRecordFamily.RELATIONSHIP: self._world.entity_relationships,
            MutationRecordFamily.OBSERVATION: self._world.entity_observations,
        }.get(family, ())
        if family is MutationRecordFamily.OBSERVATION:
            version_name = "resolution_version"
        held = next(
            (
                row
                for row in records
                if getattr(row, "principal_id", None) == principal_id
                and getattr(row, id_name, None) == record_id
            ),
            None,
        )
        return None if held is None else int(getattr(held, version_name))

    def proposals(
        self, principal_id: str, state: EntityProposalState | None = None
    ) -> list[EntityProposal]:
        self._world.fail("entities.proposals")
        return sorted(
            (
                held
                for held in self._world.entity_proposals
                if held.principal_id == principal_id and (state is None or held.state is state)
            ),
            key=lambda held: held.proposal_id,
        )

    def decide_proposal(self, principal_id: str, proposal: EntityProposal) -> None:
        self._world.fail("entities.decide_proposal")
        if proposal.principal_id != principal_id:
            raise ValueError("a proposal belongs to the acting Principal")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id == proposal.proposal_id and held.principal_id == principal_id:
                # Mirrors the SQL predicate, which `WP-RI-B-05` widened from the
                # `proposed` literal to both undecided states when
                # `initial_state_for` began writing `needs_review`. Read from the
                # domain rather than restated, so the fake and the guarded
                # `UPDATE` cannot disagree about what "open" means -- and without
                # the predicate at all a unit test could assert the repository's
                # one-time-decision rule against a fake that has no such rule and
                # pass, which is the hazard `redirect_entity` names above.
                if held.state not in UNDECIDED_PROPOSAL_STATES:
                    raise UnknownScopeError("a decision names an open proposal in this scope")
                self._world.entity_proposals[index] = proposal
                return
        raise UnknownScopeError("a decision names an open proposal in this scope")

    # --- the proposal plane's other readers and writers ----------------------
    #
    # Five moved here from `tests/unit/entity_proposal_fakes.py`, which
    # subclassed this fake only because this file was frozen for the worker that
    # needed them; `invalidate_proposal` is the sixth and was never faked
    # anywhere. Each mirrors `SqlEntityRepository`, and the mirroring is the
    # whole value of the fake: a unit test that proves a rule against a fake with
    # no such rule proves the opposite of what the server does — and a port
    # method with no fake at all is worse still, because the divergence has
    # nowhere below the database tier to show up. `invalidate_proposal` is here
    # for exactly that: its guarded `UPDATE` carried a stale one-state predicate
    # to an integration head, catchable only against a real server.
    #
    # Two mirrorings are deliberately partial and are stated rather than
    # implied. `record_proposal_evidence_link` checks the proposal and the
    # observation against this partition but does not walk a `capture_span_id`
    # to the capture that owns it, which the server does; `World` holds no
    # capture-span plane to walk. `record_proposal_promotion` reaches the
    # server's "a promoted record version starts at one" through
    # `EntityProposal.__post_init__` rather than by restating it, so the refusal
    # happens with a different message.

    def proposal_by_dedupe(
        self,
        principal_id: str,
        dedupe_sha256: str,
        states: Iterable[EntityProposalState],
    ) -> EntityProposal | None:
        """The open-equivalent read the partial unique index is over."""
        self._world.fail("entities.proposal_by_dedupe")
        wanted = set(states)
        if not wanted:
            return None
        ordered = sorted(self._world.entity_proposals, key=lambda held: held.proposal_id)
        return next(
            (
                held
                for held in ordered
                if held.principal_id == principal_id
                and held.dedupe_sha256 == dedupe_sha256
                and held.state in wanted
            ),
            None,
        )

    def record_proposal_evidence_link(
        self, principal_id: str, link: EntityProposalEvidenceLink
    ) -> None:
        """One exact record a proposal rests on, admitted against this partition."""
        self._world.fail("entities.record_proposal_evidence_link")
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if link.principal_id != principal_id:
            raise ValueError("proposal evidence belongs to the acting Principal")
        if self.proposal(principal_id, link.proposal_id) is None:
            raise UnknownScopeError("proposal evidence names a proposal in this scope")
        if link.entity_observation_id is not None and (
            self.observation(principal_id, link.entity_observation_id) is None
        ):
            raise UnknownScopeError("proposal evidence cites a record outside this scope")
        self._world.entity_proposal_evidence.append(link)

    def proposal_evidence_links(
        self, principal_id: str, proposal_id: str
    ) -> list[EntityProposalEvidenceLink]:
        self._world.fail("entities.proposal_evidence_links")
        return sorted(
            (
                link
                for link in self._world.entity_proposal_evidence
                if link.principal_id == principal_id and link.proposal_id == proposal_id
            ),
            key=lambda link: link.sequence,
        )

    def merge_proposal_evidence_links(
        self,
        principal_id: str,
        proposal_id: str,
        evidence: Iterable[EntityProposalEvidenceLink],
    ) -> list[EntityProposalEvidenceLink]:
        stored = self.proposal_evidence_links(principal_id, proposal_id)
        known = {
            (
                link.role,
                link.entity_observation_id or link.capture_span_id or link.knowledge_id,
            )
            for link in stored
        }
        for offered in evidence:
            identity = (
                offered.role,
                offered.entity_observation_id or offered.capture_span_id or offered.knowledge_id,
            )
            if identity in known:
                continue
            appended = replace(offered, sequence=len(stored) + 1)
            self.record_proposal_evidence_link(principal_id, appended)
            stored.append(appended)
            known.add(identity)
        return stored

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

        Guarded on the accepted states and on `accepted_record_id IS NULL`, like
        the `UPDATE` it mirrors, so this is an append rather than a re-point.
        """
        self._world.fail("entities.record_proposal_promotion")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id != proposal_id or held.principal_id != principal_id:
                continue
            if held.state not in ACCEPTED_PROPOSAL_STATES or held.accepted_record_id is not None:
                break
            self._world.entity_proposals[index] = replace(
                held,
                accepted_record_type=record_family,
                accepted_record_id=record_id,
                accepted_record_version=record_version,
            )
            return
        raise UnknownScopeError("a promotion names an accepted proposal in this scope")

    def supersede_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        successor_proposal_id: str,
        at: datetime,
    ) -> bool:
        """State and successor pointer in one act, for a successor that exists.

        `False` rather than an exception when the proposal was decided in
        flight: that is an answer about the world, not an error about scope.
        """
        self._world.fail("entities.supersede_proposal")
        if successor_proposal_id == proposal_id:
            raise ValueError("a proposal is not its own successor")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id != proposal_id or held.principal_id != principal_id:
                continue
            if held.state not in UNDECIDED_PROPOSAL_STATES:
                return False
            self._world.entity_proposals[index] = replace(
                held,
                state=EntityProposalState.SUPERSEDED,
                superseded_at=ensure_utc(at),
                superseded_by_proposal_id=successor_proposal_id,
            )
            return True
        return False

    def invalidate_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        reason: str,
        decided_by: str,
        decided_at: datetime,
    ) -> None:
        """Close one open proposal a governed merge took the subject out from under.

        **The merge's writer, and not the reviewer's**: `_Reviews.
        invalidate_entity_proposal` is the disposition a person records on a
        review case, and it writes `decision_reason` beside this column because
        somebody decided something. Nobody decided anything here — the identity
        the proposal named stopped existing under that name — so only
        `invalidated_reason` is written, exactly as `SqlEntityRepository.
        invalidate_proposal` does.

        **`UNDECIDED_PROPOSAL_STATES` is the predicate, read from the domain
        rather than restated**, and it is why this method is here at all. The
        guarded `UPDATE` it mirrors carried the `proposed` literal until
        `WP-RI-B-05` made `initial_state_for` write `needs_review`, and the
        resulting mismatch — a merge planning an invalidation the statement then
        matched zero rows for — reached an integration head because no fake on
        this plane declared the method, so nothing below the database tier could
        see it. A fake that mirrors the predicate is what makes the next such
        divergence a FAST failure. `DEFERRED` stays outside it for the server's
        own stated reason: this statement overwrites `decided_by`, and a deferred
        proposal already names the reviewer who deferred it.

        `UnknownScopeError` rather than a `False` return, because that is the
        rowcount-zero answer the port gives.
        """
        self._world.fail("entities.invalidate_proposal")
        for index, held in enumerate(self._world.entity_proposals):
            if held.proposal_id != proposal_id or held.principal_id != principal_id:
                continue
            if held.state not in UNDECIDED_PROPOSAL_STATES:
                break
            self._world.entity_proposals[index] = replace(
                held,
                state=EntityProposalState.INVALIDATED,
                invalidated_reason=reason,
                decided_by=decided_by,
                decided_at=ensure_utc(decided_at),
            )
            return
        raise UnknownScopeError("an invalidation names an open proposal in this scope")

    def record_merge(self, principal_id: str, record: EntityMergeRecord) -> None:
        self._world.fail("entities.record_merge")
        if record.principal_id != principal_id:
            raise ValueError("a merge record belongs to the acting Principal")
        self._require_own(principal_id, record.retained_entity_id, record.merged_entity_id)
        # Mirrors the SQL partition check on the cited proposal: a record naming
        # another Principal's proposal presents their decision as this
        # Principal's own.
        if not any(
            held.proposal_id == record.proposal_id and held.principal_id == principal_id
            for held in self._world.entity_proposals
        ):
            raise UnknownScopeError("a merge record cites a proposal in this scope")
        # **Deliberately NOT partitioned, and it was for one commit.** Every
        # other collision read on this plane mirrors a partitioned read in
        # `SqlEntityRepository`; this one mirrors nothing, because the server
        # performs no `merged_entity_id` lookup at all. The rule is carried by a
        # *global* `UNIQUE` on `entity_merge_records.merged_entity_id`
        # (`persistence/tables.py`, whose own comment reads "an entity is merged
        # away once"). Adding a Principal predicate here narrowed a global
        # constraint to a per-Principal one with nothing global left behind it,
        # so the fake accepted a merge the database refuses -- measured by the
        # tenth review as a regression against the commit before it.
        if any(
            held.merged_entity_id == record.merged_entity_id for held in self._world.entity_merges
        ):
            raise ValueError("an entity is merged away once")
        _refuse_taken_identifier(
            next(
                (held for held in self._world.entity_merges if held.merge_id == record.merge_id),
                None,
            ),
            record.merge_id,
            "a merge record",
        )
        self._world.entity_merges.append(record)

    def merges(self, principal_id: str, entity_id: str | None = None) -> list[EntityMergeRecord]:
        self._world.fail("entities.merges")
        return sorted(
            (
                held
                for held in self._world.entity_merges
                if held.principal_id == principal_id
                and (
                    entity_id is None
                    or entity_id in (held.retained_entity_id, held.merged_entity_id)
                )
            ),
            key=lambda held: held.merge_id,
        )

    def redirect_entity(
        self,
        principal_id: str,
        merged_entity_id: str,
        retained_entity_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        self._world.fail("entities.redirect_entity")
        self._require_own(principal_id, merged_entity_id, retained_entity_id)
        if merged_entity_id == retained_entity_id:
            raise ValueError("an entity cannot be merged into itself")
        # Mirrors `SqlEntityRepository.redirect_entity`. Held here as well
        # because a fake that permitted the cycle would let a unit test assert
        # the refusal and pass without one.
        survivor = self.get(principal_id, retained_entity_id)
        if survivor is None or survivor.status is EntityStatus.MERGED_REDIRECT:
            raise ValueError("an entity is merged into one that is still current")
        if any(
            held.principal_id == principal_id and held.superseded_by_entity_id == merged_entity_id
            for held in self._world.entities
        ):
            raise ValueError("an entity that others redirect to is not merged away")
        merged = self.get(principal_id, merged_entity_id)
        if (
            merged is not None
            and expected_version is not None
            and merged.version != expected_version
        ):
            raise ValueError("a redirect names an entity this merge read unchanged")
        if merged is not None and merged.status is EntityStatus.MERGED_REDIRECT:
            raise ValueError("an entity that is already merged away is not merged again")
        for index, held in enumerate(self._world.entities):
            if held.entity_id == merged_entity_id and held.principal_id == principal_id:
                self._world.entities[index] = replace(
                    held,
                    status=EntityStatus.MERGED_REDIRECT,
                    superseded_by_entity_id=retained_entity_id,
                )
                return
        raise UnknownScopeError("a redirect names an entity outside this scope")

    def record_assignment(self, principal_id: str, assignment: Assignment) -> None:
        self._world.fail("entities.record_assignment")
        if assignment.principal_id != principal_id:
            raise ValueError("an assignment belongs to the acting Principal")
        self._require_own(principal_id, assignment.entity_id, assignment.scope_entity_id)
        # Partitioned, because `SqlEntityRepository` partitions it. Without the
        # predicate the collision read finds another Principal's row and either
        # tells this caller their own identifier is bound to different values --
        # a verdict computed from a partition they cannot see -- or silently
        # accepts their write as a duplicate of it. `tests/database/
        # test_entity_governance.py` names that comparison as the defect the
        # server was corrected away from, so a fake without it lets a unit test
        # prove the opposite of what the server does.
        for held in self._world.entity_assignments:
            if held.assignment_id == assignment.assignment_id and held.principal_id == principal_id:
                if held != assignment:
                    raise ValueError(
                        "an assignment identifier cannot be rebound to different values"
                    )
                return
        _refuse_taken_identifier(
            next(
                (
                    held
                    for held in self._world.entity_assignments
                    if held.assignment_id == assignment.assignment_id
                ),
                None,
            ),
            assignment.assignment_id,
            "an assignment",
        )
        self._world.entity_assignments.append(assignment)

    def record_relationship(self, principal_id: str, rel: EntityRelationship) -> None:
        self._world.fail("entities.record_relationship")
        if rel.principal_id != principal_id:
            raise ValueError("an entity relationship belongs to the acting Principal")
        self._require_own(principal_id, rel.from_entity_id, rel.to_entity_id, rel.scope_entity_id)
        # Partitioned, because `SqlEntityRepository` partitions it. Without the
        # predicate the collision read finds another Principal's row and either
        # tells this caller their own identifier is bound to different values --
        # a verdict computed from a partition they cannot see -- or silently
        # accepts their write as a duplicate of it. `tests/database/
        # test_entity_governance.py` names that comparison as the defect the
        # server was corrected away from, so a fake without it lets a unit test
        # prove the opposite of what the server does.
        for held in self._world.entity_relationships:
            if held.relationship_id == rel.relationship_id and held.principal_id == principal_id:
                if held != rel:
                    raise ValueError(
                        "an entity relationship identifier cannot be rebound to different values"
                    )
                return
        _refuse_taken_identifier(
            next(
                (
                    held
                    for held in self._world.entity_relationships
                    if held.relationship_id == rel.relationship_id
                ),
                None,
            ),
            rel.relationship_id,
            "an entity relationship",
        )
        self._world.entity_relationships.append(rel)

    # --- The directed-relationship write path (WP-RI-A-03) -------------------
    #
    # The double repeats the *server's* rules and not a convenient subset of
    # them, on the terms `_refuse_taken_identifier` states: the active semantic
    # uniques, the version guard, the merged-endpoint refusal and the
    # `(principal, capability, key)` idempotency key are all what
    # `SqlEntityRepository` does, so a unit test cannot prove the opposite of
    # what the server does. The one thing it deliberately does *not* imitate is
    # concurrency: there is no interleaving here to lose, so the tests that
    # matter for it are in `tests/database/`.

    def assignment(self, principal_id: str, assignment_id: str) -> Assignment | None:
        self._world.fail("entities.assignment")
        validate_identifier(assignment_id, IdKind.ASSIGNMENT)
        return next(
            (
                held
                for held in self._world.entity_assignments
                if held.principal_id == principal_id and held.assignment_id == assignment_id
            ),
            None,
        )

    def relationship(self, principal_id: str, relationship_id: str) -> EntityRelationship | None:
        self._world.fail("entities.relationship")
        validate_identifier(relationship_id, IdKind.ENTITY_RELATIONSHIP)
        return next(
            (
                held
                for held in self._world.entity_relationships
                if held.principal_id == principal_id and held.relationship_id == relationship_id
            ),
            None,
        )

    def assignments_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        active_only: bool,
        limit: int,
        after_assignment_id: str | None = None,
    ) -> list[Assignment]:
        self._world.fail("entities.assignments_page")
        _refuse_empty_limit(limit)
        if after_assignment_id is not None:
            validate_identifier(after_assignment_id, IdKind.ASSIGNMENT)
            # Refused here too, because the server refuses it. A fake that
            # emptied the page instead would let a unit test assert a
            # continuation the database does not perform.
            if not any(
                held.principal_id == principal_id and held.assignment_id == after_assignment_id
                for held in self._world.entity_assignments
            ):
                raise UnknownScopeError("an assignment cursor names a row in this scope")
        found = sorted(
            (
                held
                for held in self._world.entity_assignments
                if held.principal_id == principal_id
                and held.entity_id == entity_id
                and (not active_only or held.state is AssignmentState.ACTIVE)
                and (after_assignment_id is None or held.assignment_id > after_assignment_id)
            ),
            key=lambda held: held.assignment_id,
        )
        return found[:limit]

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
        self._world.fail("entities.graph_neighborhood")
        if hops not in (1, 2):
            raise ValueError("a graph walk is one hop or two")
        if not seed_entity_ids:
            raise ValueError("a graph neighborhood names at least one seed")
        _refuse_empty_limit(limit)
        if after_edge_id is not None:
            assignment_cursor = any(
                held.principal_id == principal_id and held.assignment_id == after_edge_id
                for held in self._world.entity_assignments
            )
            relationship_cursor = any(
                held.principal_id == principal_id and held.relationship_id == after_edge_id
                for held in self._world.entity_relationships
            )
            if not assignment_cursor and not relationship_cursor:
                raise UnknownScopeError("a graph cursor names an edge in this scope")
        seeds = frozenset(seed_entity_ids)
        frontier = set(seeds)
        if hops == 2:
            for edge in self._world.entity_relationships:
                if edge.principal_id != principal_id:
                    continue
                if (
                    relationship_types is not None
                    and edge.relationship_type.value not in relationship_types
                ):
                    continue
                if edge.from_entity_id in seeds:
                    frontier.add(edge.to_entity_id)
                if edge.to_entity_id in seeds:
                    frontier.add(edge.from_entity_id)
            for assignment in self._world.entity_assignments:
                if assignment.principal_id != principal_id:
                    continue
                if assignment.entity_id in seeds and assignment.scope_entity_id is not None:
                    frontier.add(assignment.scope_entity_id)
                if assignment.scope_entity_id in seeds:
                    frontier.add(assignment.entity_id)
        edges: list[tuple[str, Assignment | EntityRelationship]] = []
        for assignment in self._world.entity_assignments:
            if assignment.principal_id != principal_id:
                continue
            if assignment.entity_id in frontier or assignment.scope_entity_id in frontier:
                if assignment.scope_entity_id is None:
                    continue
                if after_edge_id is None or assignment.assignment_id > after_edge_id:
                    edges.append((assignment.assignment_id, assignment))
        for edge in self._world.entity_relationships:
            if edge.principal_id != principal_id:
                continue
            if (
                relationship_types is not None
                and edge.relationship_type.value not in relationship_types
            ):
                continue
            if (edge.from_entity_id in frontier or edge.to_entity_id in frontier) and (
                after_edge_id is None or edge.relationship_id > after_edge_id
            ):
                edges.append((edge.relationship_id, edge))
        edges.sort(key=lambda item: item[0])
        page = edges[:limit]
        assignments = tuple(item for _, item in page if isinstance(item, Assignment))
        relationships = tuple(item for _, item in page if isinstance(item, EntityRelationship))
        needed = set(seeds)
        for assignment in assignments:
            needed.add(assignment.entity_id)
            if assignment.scope_entity_id is not None:
                needed.add(assignment.scope_entity_id)
        for edge in relationships:
            needed.add(edge.from_entity_id)
            needed.add(edge.to_entity_id)
            if edge.scope_entity_id is not None:
                needed.add(edge.scope_entity_id)
        found_entities = tuple(
            sorted(
                (
                    entity
                    for entity in self._world.entities
                    if entity.principal_id == principal_id and entity.entity_id in needed
                ),
                key=lambda entity: entity.entity_id,
            )
        )
        return EntityGraphPage(
            entities=found_entities,
            assignments=assignments,
            relationships=relationships,
        )

    def directed_replay(
        self,
        capability: str,
        idempotency_key: str,
        payload_digest: str,
        *,
        principal_id: str,
    ) -> DirectedReceipt | None:
        self._world.fail("entities.directed_replay")
        row = next(
            (
                held
                for held in self._world.entity_mutation_events
                if held.principal_id == principal_id
                and held.capability == capability
                and held.idempotency_key == idempotency_key
            ),
            None,
        )
        if row is None:
            return None
        if row.request_digest != payload_digest:
            raise DirectedWriteError("this idempotency key is bound to a different request")
        return _directed_receipt_from(row, replayed=True)

    def create_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        self._world.fail("entities.create_assignment")
        entity_id = request.entity_id
        assignment_type = request.assignment_type
        if entity_id is None or assignment_type is None:
            raise DirectedWriteError("an assignment creation names its subject and its type")
        self._require_writable(request.principal_id, entity_id, request.expected_entity_version)
        if request.scope_entity_id is not None:
            self._require_writable(
                request.principal_id, request.scope_entity_id, request.expected_scope_version
            )
        wanted = (
            descriptor_key(request.role),
            descriptor_key(request.discipline),
            descriptor_key(request.responsibility_class),
        )
        for held in self._world.entity_assignments:
            if (
                held.principal_id == request.principal_id
                and held.entity_id == entity_id
                and held.assignment_type is assignment_type
                and held.scope_entity_id == request.scope_entity_id
                and held.state is AssignmentState.ACTIVE
                and (
                    descriptor_key(held.role),
                    descriptor_key(held.discipline),
                    descriptor_key(held.responsibility_class),
                )
                == wanted
            ):
                raise DuplicateDirectedFactError("an identical active assignment is recorded")
        assignment = Assignment(
            assignment_id=issue_identifier(IdKind.ASSIGNMENT),
            entity_id=entity_id,
            assignment_type=assignment_type,
            principal_id=request.principal_id,
            scope_entity_id=request.scope_entity_id,
            role=request.role,
            discipline=request.discipline,
            responsibility_class=request.responsibility_class,
            effective_from=request.effective_from,
            effective_to=request.effective_to,
            state=AssignmentState.ACTIVE,
            version=1,
            updated_at=request.server_received_at,
        )
        self._world.entity_assignments.append(assignment)
        self._link_evidence(request, assignment_id=assignment.assignment_id)
        return self._append_mutation(
            request,
            capability=Capability.ENTITIES_ASSIGNMENTS_CREATE.value,
            family=MutationRecordFamily.ASSIGNMENT,
            record_id=assignment.assignment_id,
            prior_version=None,
            new_version=1,
            state=AssignmentState.ACTIVE.value,
        )

    def revise_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        self._world.fail("entities.revise_assignment")
        return self._mutate_assignment(
            request, capability=Capability.ENTITIES_ASSIGNMENTS_REVISE.value, ending=False
        )

    def end_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        self._world.fail("entities.end_assignment")
        return self._mutate_assignment(
            request, capability=Capability.ENTITIES_ASSIGNMENTS_END.value, ending=True
        )

    def create_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        self._world.fail("entities.create_relationship")
        from_entity_id = request.from_entity_id
        to_entity_id = request.to_entity_id
        relationship_type = request.relationship_type
        if from_entity_id is None or to_entity_id is None or relationship_type is None:
            raise DirectedWriteError("an edge creation names both endpoints and its type")
        self._require_writable(request.principal_id, from_entity_id, request.expected_from_version)
        self._require_writable(request.principal_id, to_entity_id, request.expected_to_version)
        if request.scope_entity_id is not None:
            self._require_writable(
                request.principal_id, request.scope_entity_id, request.expected_scope_version
            )
        for held in self._world.entity_relationships:
            if (
                held.principal_id == request.principal_id
                and held.from_entity_id == from_entity_id
                and held.relationship_type is relationship_type
                and held.to_entity_id == to_entity_id
                and held.scope_entity_id == request.scope_entity_id
                and held.state is RelationshipState.ACTIVE
            ):
                raise DuplicateDirectedFactError(
                    "an identical active entity relationship is recorded"
                )
        edge = EntityRelationship(
            relationship_id=issue_identifier(IdKind.ENTITY_RELATIONSHIP),
            from_entity_id=from_entity_id,
            relationship_type=relationship_type,
            to_entity_id=to_entity_id,
            principal_id=request.principal_id,
            scope_entity_id=request.scope_entity_id,
            effective_from=request.effective_from,
            effective_to=request.effective_to,
            state=RelationshipState.ACTIVE,
            version=1,
            updated_at=request.server_received_at,
        )
        self._world.entity_relationships.append(edge)
        self._link_evidence(request, relationship_id=edge.relationship_id)
        return self._append_mutation(
            request,
            capability=Capability.ENTITIES_RELATIONSHIPS_CREATE.value,
            family=MutationRecordFamily.RELATIONSHIP,
            record_id=edge.relationship_id,
            prior_version=None,
            new_version=1,
            state=RelationshipState.ACTIVE.value,
        )

    def revise_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        self._world.fail("entities.revise_relationship")
        return self._mutate_relationship(
            request, capability=Capability.ENTITIES_RELATIONSHIPS_REVISE.value, ending=False
        )

    def end_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        self._world.fail("entities.end_relationship")
        return self._mutate_relationship(
            request, capability=Capability.ENTITIES_RELATIONSHIPS_END.value, ending=True
        )

    def _require_writable(
        self, principal_id: str, entity_id: str, expected_version: int | None
    ) -> None:
        """This Principal's, not merged away, and at the version the caller read."""
        held = next(
            (
                entity
                for entity in self._world.entities
                if entity.principal_id == principal_id and entity.entity_id == entity_id
            ),
            None,
        )
        if held is None:
            raise UnknownScopeError("a directed write names an entity outside this scope")
        if held.status is EntityStatus.MERGED_REDIRECT:
            raise MergedEndpointError("a directed write names an entity that was merged away")
        if expected_version is not None and held.version != expected_version:
            raise StaleDirectedVersionError("the expected entity version is stale")

    def _mutate_assignment(
        self, request: AssignmentWriteRequest, *, capability: str, ending: bool
    ) -> DirectedReceipt:
        assignment_id = request.assignment_id
        if assignment_id is None:
            raise DirectedWriteError("a state-dependent assignment write names its assignment")
        current = self.assignment(request.principal_id, assignment_id)
        if current is None:
            raise UnknownScopeError("an assignment write names a row outside this scope")
        if current.version != request.expected_version:
            raise StaleDirectedVersionError("the expected assignment version is stale")
        cleared = frozenset(request.cleared)
        if ending:
            successor = replace(
                current,
                state=AssignmentState.ENDED,
                ended_at=request.server_received_at,
                effective_to=request.effective_to,
                version=current.version + 1,
                updated_at=request.server_received_at,
            )
        else:
            successor = replace(
                current,
                role=_resolved(request.role, current.role, "role" in cleared),
                discipline=_resolved(
                    request.discipline, current.discipline, "discipline" in cleared
                ),
                responsibility_class=_resolved(
                    request.responsibility_class,
                    current.responsibility_class,
                    "responsibility_class" in cleared,
                ),
                effective_from=_resolved(
                    request.effective_from, current.effective_from, "effective_from" in cleared
                ),
                effective_to=_resolved(
                    request.effective_to, current.effective_to, "effective_to" in cleared
                ),
                version=current.version + 1,
                updated_at=request.server_received_at,
            )
            self._refuse_duplicate_after(successor)
        self._world.entity_assignments[self._world.entity_assignments.index(current)] = successor
        self._link_evidence(request, assignment_id=assignment_id, replace_links=True)
        return self._append_mutation(
            request,
            capability=capability,
            family=MutationRecordFamily.ASSIGNMENT,
            record_id=assignment_id,
            prior_version=current.version,
            new_version=successor.version,
            state=successor.state.value,
        )

    def _refuse_duplicate_after(self, successor: Assignment) -> None:
        """A revise that folds onto another active row is refused, as the index refuses it."""
        wanted = (
            descriptor_key(successor.role),
            descriptor_key(successor.discipline),
            descriptor_key(successor.responsibility_class),
        )
        for held in self._world.entity_assignments:
            if (
                held.assignment_id != successor.assignment_id
                and held.principal_id == successor.principal_id
                and held.entity_id == successor.entity_id
                and held.assignment_type is successor.assignment_type
                and held.scope_entity_id == successor.scope_entity_id
                and held.state is AssignmentState.ACTIVE
                and successor.state is AssignmentState.ACTIVE
                and (
                    descriptor_key(held.role),
                    descriptor_key(held.discipline),
                    descriptor_key(held.responsibility_class),
                )
                == wanted
            ):
                raise DuplicateDirectedFactError("an identical active assignment is recorded")

    def _mutate_relationship(
        self, request: RelationshipWriteRequest, *, capability: str, ending: bool
    ) -> DirectedReceipt:
        relationship_id = request.relationship_id
        if relationship_id is None:
            raise DirectedWriteError("a state-dependent edge write names its edge")
        current = self.relationship(request.principal_id, relationship_id)
        if current is None:
            raise UnknownScopeError("an edge write names a row outside this scope")
        if current.version != request.expected_version:
            raise StaleDirectedVersionError("the expected entity relationship version is stale")
        cleared = frozenset(request.cleared)
        if ending:
            successor = replace(
                current,
                state=RelationshipState.ENDED,
                ended_at=request.server_received_at,
                effective_to=request.effective_to,
                version=current.version + 1,
                updated_at=request.server_received_at,
            )
        else:
            successor = replace(
                current,
                effective_from=_resolved(
                    request.effective_from, current.effective_from, "effective_from" in cleared
                ),
                effective_to=_resolved(
                    request.effective_to, current.effective_to, "effective_to" in cleared
                ),
                version=current.version + 1,
                updated_at=request.server_received_at,
            )
        index = self._world.entity_relationships.index(current)
        self._world.entity_relationships[index] = successor
        self._link_evidence(request, relationship_id=relationship_id, replace_links=True)
        return self._append_mutation(
            request,
            capability=capability,
            family=MutationRecordFamily.RELATIONSHIP,
            record_id=relationship_id,
            prior_version=current.version,
            new_version=successor.version,
            state=successor.state.value,
        )

    def _link_evidence(
        self,
        request: AssignmentWriteRequest | RelationshipWriteRequest,
        *,
        assignment_id: str | None = None,
        relationship_id: str | None = None,
        replace_links: bool = False,
    ) -> None:
        if replace_links:
            self._world.entity_fact_evidence_links[:] = [
                link
                for link in self._world.entity_fact_evidence_links
                if not (
                    link.principal_id == request.principal_id
                    and link.assignment_id == assignment_id
                    and link.relationship_id == relationship_id
                )
            ]
        for reference in request.evidence_refs:
            validate_identifier(reference, IdKind.ENTITY_OBSERVATION)
            if not any(
                held.observation_id == reference and held.principal_id == request.principal_id
                for held in self._world.entity_observations
            ):
                raise UnknownScopeError("a directed write cites evidence outside this scope")
            self._world.entity_fact_evidence_links.append(
                EntityFactEvidenceLink(
                    link_id=issue_identifier(IdKind.ENTITY_FACT_EVIDENCE_LINK),
                    principal_id=request.principal_id,
                    assignment_id=assignment_id,
                    relationship_id=relationship_id,
                    entity_observation_id=reference,
                    role=EvidenceRole.DIRECT,
                    authority=MutationAuthority.USER_CONFIRMED_ASSERTION,
                    created_at=request.server_received_at,
                )
            )

    def _append_mutation(
        self,
        request: AssignmentWriteRequest | RelationshipWriteRequest,
        *,
        capability: str,
        family: MutationRecordFamily,
        record_id: str,
        prior_version: int | None,
        new_version: int,
        state: str,
    ) -> DirectedReceipt:
        row = EntityMutationEvent(
            event_id=issue_identifier(IdKind.ENTITY_MUTATION_EVENT),
            principal_id=request.principal_id,
            capability=capability,
            record_family=family,
            record_id=record_id,
            prior_version=prior_version,
            new_version=new_version,
            authority=MutationAuthority.USER_CONFIRMED_ASSERTION,
            after_state={"state": state},
            reason=request.reason,
            idempotency_key=request.idempotency_key,
            request_digest=request.payload_digest,
            correlation_id=request.correlation_id,
            audit_id=request.audit_id,
            receipt_id=None,
            actor_class=ActorClass.USER,
            recorded_at=request.server_received_at,
        )
        self._world.entity_mutation_events.append(row)
        receipt = _directed_receipt_from(row, replayed=False)
        return replace(receipt, evidence_refs=request.evidence_refs)


def _resolved[ValueT](
    stated: ValueT | None, current: ValueT | None, cleared: bool
) -> ValueT | None:
    """What a revise leaves in one field, exactly as `persistence.entity` decides it."""
    if cleared:
        return None
    return current if stated is None else stated


def _directed_receipt_from(row: EntityMutationEvent, *, replayed: bool) -> DirectedReceipt:
    """One ledger row as the receipt it is, on the SQL repository's terms."""
    after = row.after_state
    return DirectedReceipt(
        mutation_event_id=row.event_id,
        record_id=row.record_id,
        record_family=row.record_family,
        prior_version=row.prior_version,
        version=row.new_version,
        state=str(after["state"]) if after is not None else "",
        audit_id=row.audit_id,
        idempotency_key=row.idempotency_key,
        superseded_id=None,
        evidence_refs=(),
        issued_at=row.recorded_at,
        replayed=replayed,
    )


def _refuse_taken_identifier(held: object, identifier: str, noun: str) -> None:
    """Refuse an identifier some other partition already holds, as the server does.

    Every table on this plane keys on a *global* primary key, so an identifier
    another Principal holds is unavailable to this one -- the server answers
    `IntegrityError`.

    **Eight writes introduce an identifier and all eight carry this.** The tenth
    review found it on four of them while this docstring asserted it of all, and
    measured the fake accepting duplicate `entity_id`, `identifier_id`,
    `alias_id` and `merge_id` values the server refuses. The correction then said
    "four of nine", which the eleventh review measured as wrong by one -- a
    miscount inside the sentence recording a miscount. The plane has eight
    tables and this helper has eight call sites.

    The collision reads above are partitioned, matching
    `SqlEntityRepository`, which is what decides *on whose evidence* a write is
    judged; this is the separate rule that decides whether the key is free at
    all. Without it, partitioning those reads would have made the fake accept a
    duplicate key the database refuses, and a unit test could then prove two
    Principals may hold one observation identifier.
    """
    if held is not None:
        raise ValueError(f"{noun} identifier is already taken: {identifier}")


def _refuse_unnormalized_name(value: str) -> None:
    """Refuse a name not in the form resolution compares in, as `persistence.entity` does.

    The SQL repository checks this at its own write boundary rather than
    trusting the record it was handed (`RI-PR135-MAJOR-002`), so a fake that
    accepted what the database refuses would let a unit test prove that a
    backfill can store a row the resolver cannot match.
    """
    if not is_normalized_name(value):
        raise ValueError("an entity name is stored in the form resolution compares in")


def _refuse_empty_limit(limit: int | None) -> None:
    """Refuse a row limit that asks for nothing, as `persistence.entity` does.

    Parity with the SQL repository is the whole point of this fake, and a limit
    it accepted where the database refuses would let a unit test prove that an
    empty page is a legitimate answer to a bounded read. It is not: an empty
    page reads as "nothing is recorded", which is the one thing a bound must
    never say by accident.
    """
    if limit is not None and limit < 1:
        raise ValueError("an entity row limit asks for at least one row")


def _participation_end(
    perspective: str,
) -> Callable[[EntityProjectParticipation], str]:
    """The participation end one perspective names, as `SqlEntityRepository` names it.

    Parity with `persistence.entity._participation_end`, refusal included: a
    perspective the server refuses and this fake defaulted would let a unit test
    prove that an unspelled end has an answer.
    """
    if perspective == "project":
        return lambda row: row.project_entity_id
    if perspective == "participant":
        return lambda row: row.participant_entity_id
    raise ValueError("a participation perspective is `project` or `participant`")


def _child_page[T](
    found: list[T],
    *,
    cursor: str | None,
    key: Callable[[T], str],
    known: list[str],
    limit: int,
) -> EntityChildPage[Any]:
    """One bounded page of an entity's children, with the SQL keyset spelled out.

    `known` is every child identifier of this entity in this partition, filters
    ignored: a cursor is a *position*, and a position stays valid when the caller
    narrows what it is paging through. Checking it against the filtered set
    instead would refuse a caller that paged the active bindings and then asked
    for the retired ones from the same place.

    A cursor naming nothing is refused rather than emptying the page, because the
    server refuses it: a caller handed an empty page cannot tell it from having
    reached the end.
    """
    if cursor is not None:
        if cursor not in known:
            raise UnknownScopeError("a child cursor names a record of this entity in this scope")
        found = [record for record in found if key(record) > cursor]
    return EntityChildPage(records=tuple(found[:limit]), is_truncated=len(found) > limit)


def _touches(relationship: EntityRelationship, entity_id: str, direction: str) -> bool:
    """Whether one edge answers a directed enumeration for `entity_id`."""
    if direction == "outgoing":
        return relationship.from_entity_id == entity_id
    if direction == "incoming":
        return relationship.to_entity_id == entity_id
    return entity_id in (relationship.from_entity_id, relationship.to_entity_id)


def _memory_tokens(text: str) -> frozenset[str]:
    """How this fake stands in for `to_tsvector('simple', …)`.

    Case-folded and split on everything that is not a letter or a digit. Close
    to the `simple` configuration and deliberately not close to `english`:
    `simple` applies no stemming, so whole-token equality is the honest
    approximation, and a double that stemmed would match rows the server would
    not — which is the direction a fake must never differ in.
    """
    return frozenset(token for token in re.split(r"[^0-9a-z]+", text.casefold()) if token)


def _refuse_websearch_control(query: str) -> None:
    """Refuse the `websearch_to_tsquery` syntax this fake cannot reproduce.

    A quoted phrase, a `-` negation and the `or` keyword are *control* rather
    than text, and a double that folded them into ordinary tokens would answer
    a different question than the server and would do it silently. Raising is
    the house rule: where the fake cannot reproduce a behaviour it says so, and
    the claim that the server honours exactly this syntax belongs to
    `tests/security/test_query_is_data_not_sql.py`, against a real parser.
    """
    padded = f" {query.casefold()} "
    if '"' in query or " or " in padded or " -" in padded:
        raise NotImplementedError(
            "this in-memory search matches whole tokens and reproduces no websearch operator"
        )


class _RelationshipMemoryProposals(RelationshipMemoryProposalRepository):
    """The producer's one insert over `World` (`WP-RI-B-05`).

    One method, because the port declares one. That is the whole of what this
    fake has to reproduce and the whole of what it is allowed to: a producer
    handed this object cannot reach `relationship_memories`, and a fake with a
    convenience read on it would let a unit test prove a producer can do
    something the server's port has no method for.

    **What it reproduces.** The insert is atomic in the sense that matters here:
    the two lists are appended together, so a run that raised part-way would not
    leave a candidate with no evidence. The domain records arrive already
    validated -- `RelationshipMemoryProposal.__post_init__` and
    `MemoryProposalEvidence.__post_init__` have run -- and nothing is re-checked,
    exactly as `SqlRelationshipMemoryProposalRepository` re-checks nothing.

    **What it cannot prove.** There is no unique constraint, no partition
    predicate enforced by a server and no foreign key, so a unit test cannot
    learn from this fake that a candidate naming a foreign subject is refused --
    the scoped entity read in the handler is what refuses that, and
    `tests/database/` is where the server's own guarantees are proved.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def record_proposal(
        self,
        proposal: RelationshipMemoryProposal,
        evidence: tuple[MemoryProposalEvidence, ...],
    ) -> tuple[RelationshipMemoryProposal, int, bool]:
        self._world.fail("relationship_memory.record_proposal")
        stored = next(
            (
                held
                for held in self._world.relationship_memory_proposals
                if held.principal_id == proposal.principal_id
                and held.dedupe_sha256 == proposal.dedupe_sha256
                and held.state
                in {
                    MemoryProposalState.PROPOSED,
                    MemoryProposalState.NEEDS_REVIEW,
                    MemoryProposalState.DEFERRED,
                }
            ),
            None,
        )
        created = stored is None
        if stored is None:
            stored = proposal
            self._world.relationship_memory_proposals.append(stored)
        known = {
            (
                link.role,
                link.entity_observation_id or link.capture_span_id or link.knowledge_id,
            )
            for link in self._world.relationship_memory_proposal_evidence
            if link.memory_proposal_id == stored.memory_proposal_id
            and link.principal_id == stored.principal_id
        }
        for link in evidence:
            identity = (
                link.role,
                link.entity_observation_id or link.capture_span_id or link.knowledge_id,
            )
            if identity in known:
                continue
            self._world.relationship_memory_proposal_evidence.append(
                replace(
                    link,
                    proposal_evidence_id=issue_identifier(
                        IdKind.RELATIONSHIP_MEMORY_PROPOSAL_EVIDENCE
                    ),
                    memory_proposal_id=stored.memory_proposal_id,
                )
            )
            known.add(identity)
        return stored, len(known), created


class _RelationshipMemories(RelationshipMemoryRepository):
    """The Relationship Memory plane over `World`, partition-first.

    Every method takes `principal_id` and applies it before anything else, so a
    memory another Principal holds answers exactly what an absent one answers —
    which is the property the plane exists to hold, since a refusal that
    differed would tell a caller that an identifier names something.

    **What it reproduces, because a test would otherwise prove nothing.** A
    create mints an aggregate and its first version; a revise appends a
    successor and advances both the aggregate version and the version number; an
    archive or a restore advances only the aggregate version and writes no
    version at all, so the submission it records still names the version that is
    current. `expected_version` is compared before anything is written, so a
    stale expectation leaves the world byte-identical. The subject must be an
    entity in the acting Principal's partition, a merged-away subject raises
    with its canonical successor rather than being followed, and a Person-only
    kind is refused for a subject that is not a Person. `search` never selects a
    `restricted_local` memory and never counts one; `page_for_entity` withholds
    one and *does* count it; `summaries_for_context` does the same, for the
    reason the SQL repository states — a card is one entity the caller already
    named, and a search count would let a term probe find a memory.

    **What it deliberately refuses instead of approximating.** `search` matches
    whole case-folded tokens and raises on the `websearch_to_tsquery` operators
    (`_refuse_websearch_control`), because a silent difference in what matches
    is the one thing a search double must not have. Only `entity` context
    targets are verifiable here, exactly as in the SQL repository, and the other
    three target types are refused rather than admitted unproven.

    **What it cannot prove at all.** There is no append-only trigger, no unique
    index and no `to_tsvector` behind a Python list, so immutability,
    single-writer admission under concurrency and the server's own lexical
    parse are not demonstrable here. Those claims live in `tests/database` and
    `tests/schema`, against a server that actually refuses.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    # --- guards ----------------------------------------------------------

    def _own_entity(self, principal_id: str, entity_id: str) -> Entity | None:
        return next(
            (
                entity
                for entity in self._world.entities
                if entity.entity_id == entity_id and entity.principal_id == principal_id
            ),
            None,
        )

    def _require_writable_subject(self, principal_id: str, subject_entity_id: str) -> EntityType:
        """The subject is this Principal's and has not been merged away.

        A merged-away subject raises rather than being followed, exactly as
        `SqlRelationshipMemoryRepository` does: rebinding would turn a
        deliberate annotation about a historical identity into one about the
        current person, which is a different statement than the user made.
        """
        entity = self._own_entity(principal_id, subject_entity_id)
        if entity is None:
            raise UnknownScopeError("a memory write names an entity outside this scope")
        if entity.status is EntityStatus.MERGED_REDIRECT:
            raise MergedSubjectError(str(entity.superseded_by_entity_id))
        return entity.entity_type

    def _require_own_context_targets(
        self, principal_id: str, links: tuple[Mapping[str, str], ...]
    ) -> None:
        """Every context target belongs to this Principal, or the write is refused.

        Narrower than the target vocabulary on purpose, and narrow in the same
        place the SQL repository is: only `entity` targets are verifiable from
        here, and the other three are refused rather than admitted unproven.
        """
        for link in links:
            target_type = ContextLinkTargetType(link["target_type"])
            target_id = link["target_id"]
            validate_identifier(target_id, CONTEXT_TARGET_ID_KINDS[target_type])
            if target_type is not ContextLinkTargetType.ENTITY:
                raise UnknownScopeError("this build validates only entity context targets")
            if self._own_entity(principal_id, target_id) is None:
                raise UnknownScopeError("a context link names an entity outside this scope")

    # --- rows -------------------------------------------------------------

    def _own_memory(self, principal_id: str, memory_id: str) -> RelationshipMemory | None:
        return next(
            (
                memory
                for memory in self._world.relationship_memories
                if memory.memory_id == memory_id and memory.principal_id == principal_id
            ),
            None,
        )

    def _own_version(self, principal_id: str, version_id: str) -> RelationshipMemoryVersion:
        """The named version, which the aggregate's pointer guarantees exists.

        Raises rather than answering `None`: the SQL repository reads this row
        with `.one()`, and a fake that shrugged at a dangling current-version
        pointer would hide exactly the inconsistency that read exists to catch.
        """
        version = next(
            (
                held
                for held in self._world.relationship_memory_versions
                if held.memory_version_id == version_id and held.principal_id == principal_id
            ),
            None,
        )
        if version is None:
            raise RelationshipMemoryError("a memory names a version this Principal does not hold")
        return version

    def _current(
        self, memory: RelationshipMemory
    ) -> tuple[RelationshipMemory, RelationshipMemoryVersion]:
        return memory, self._own_version(memory.principal_id, memory.current_version_id)

    def _replace(self, memory: RelationshipMemory, successor: RelationshipMemory) -> None:
        held = self._world.relationship_memories
        held[held.index(memory)] = successor

    # --- writes -----------------------------------------------------------

    def replay_for(
        self, idempotency_key: str, payload_digest: str, *, principal_id: str
    ) -> MemoryReceipt | None:
        self._world.fail("relationship_memory.replay_for")
        held = self._world.relationship_memory_keys.get((principal_id, idempotency_key))
        if held is None:
            return None
        if held.payload_sha256 != payload_digest:
            raise MemoryConflictError("this idempotency key is bound to a different request")
        return self._receipt_for(held, idempotency_key, principal_id=principal_id)

    def _receipt_for(
        self, submission: _MemorySubmission, idempotency_key: str, *, principal_id: str
    ) -> MemoryReceipt:
        """The receipt a bound key answers with, rebuilt from the rows it names."""
        version = self._own_version(principal_id, submission.memory_version_id)
        return MemoryReceipt(
            memory_id=submission.memory_id,
            memory_version_id=submission.memory_version_id,
            version_number=version.version_number,
            aggregate_version=submission.aggregate_version,
            lifecycle_state=submission.lifecycle_state,
            idempotency_key=idempotency_key,
            statement_sha256=version.statement_sha256,
            issued_at=submission.server_received_at,
            created=False,
        )

    def admit(self, request: MemoryWriteRequest) -> MemoryAdmission:
        self._world.fail("relationship_memory.admit")
        held = self._world.relationship_memory_keys.get(
            (request.principal_id, request.idempotency_key)
        )
        if held is not None:
            # The *refusal* is reproduced here and the mechanism is not. The
            # server has a unique index and this class has a dict, so a key
            # bound to a different request is answered as the port documents
            # `admit` answers one rather than as the integrity error a second
            # insert would raise, and a matching key returns the receipt it is
            # bound to — which is what the port's first sentence promises. The
            # claim about the constraint itself belongs to `tests/database`.
            if held.payload_sha256 != request.payload_digest:
                raise MemoryConflictError("this idempotency key is bound to a different request")
            return MemoryAdmission(
                receipt=self._receipt_for(
                    held, request.idempotency_key, principal_id=request.principal_id
                ),
                created=False,
            )
        if request.operation is MemoryOperation.CREATE:
            return self._create(request)
        return self._mutate(request)

    def _write_version(
        self,
        request: MemoryWriteRequest,
        *,
        memory_id: str,
        version_number: int,
        prior_version_id: str | None,
        memory_kind: MemoryKind,
    ) -> None:
        self._world.relationship_memory_versions.append(
            RelationshipMemoryVersion(
                memory_version_id=request.memory_version_id,
                memory_id=memory_id,
                principal_id=request.principal_id,
                version_number=version_number,
                statement=str(request.statement),
                statement_sha256=str(request.statement_sha256),
                structured_value=request.structured_value,
                memory_kind=memory_kind,
                authority=request.authority,
                classification=request.classification,
                cloud_eligible=False,
                created_by_actor=request.created_by_actor,
                observed_at=request.observed_at,
                effective_from=request.effective_from,
                effective_to=request.effective_to,
                recorded_at=request.server_received_at,
                prior_version_id=prior_version_id,
                correction_reason=request.correction_reason,
                proposal_id=request.proposal_id,
                review_case_id=request.review_case_id,
                idempotency_key=request.idempotency_key,
                correlation_id=request.correlation_id,
            )
        )
        for link in request.context_links:
            self._world.relationship_memory_links.append(
                MemoryContextLink(
                    context_link_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY_CONTEXT_LINK),
                    memory_version_id=request.memory_version_id,
                    principal_id=request.principal_id,
                    target_type=ContextLinkTargetType(link["target_type"]),
                    target_id=link["target_id"],
                    role=ContextLinkRole(link["role"]),
                    authority=ContextLinkAuthority.USER_CONFIRMED,
                    created_at=request.server_received_at,
                )
            )

    def _record_submission(
        self,
        request: MemoryWriteRequest,
        *,
        memory_id: str,
        memory_version_id: str,
        aggregate_version: int,
        lifecycle: MemoryLifecycle,
    ) -> None:
        self._world.relationship_memory_keys[(request.principal_id, request.idempotency_key)] = (
            _MemorySubmission(
                payload_sha256=request.payload_digest,
                memory_id=memory_id,
                memory_version_id=memory_version_id,
                aggregate_version=aggregate_version,
                lifecycle_state=lifecycle,
                server_received_at=request.server_received_at,
            )
        )

    def _create(self, request: MemoryWriteRequest) -> MemoryAdmission:
        subject_entity_id = request.subject_entity_id
        memory_kind = request.memory_kind
        if subject_entity_id is None or memory_kind is None:
            # `MemoryWriteRequest.__post_init__` refuses both already, so this
            # is a narrowing rather than a second rule — and it raises for the
            # reason the SQL repository's twin does: an assertion disappears
            # under `-O`, and a create reaching here without a subject would
            # then store an aggregate with none.
            raise RelationshipMemoryError("a memory creation names its subject and kind")
        entity_type = self._require_writable_subject(request.principal_id, subject_entity_id)
        check_kind_permits_subject(memory_kind, entity_type)
        self._require_own_context_targets(request.principal_id, request.context_links)
        memory_id = issue_identifier(IdKind.RELATIONSHIP_MEMORY)
        self._world.relationship_memories.append(
            RelationshipMemory(
                memory_id=memory_id,
                principal_id=request.principal_id,
                subject_entity_id=subject_entity_id,
                memory_kind=memory_kind,
                lifecycle_state=MemoryLifecycle.ACTIVE,
                current_version_id=request.memory_version_id,
                current_version_number=1,
                version=1,
                pinned=request.pinned,
                created_at=request.server_received_at,
                updated_at=request.server_received_at,
                archived_at=None,
            )
        )
        self._write_version(
            request,
            memory_id=memory_id,
            version_number=1,
            prior_version_id=None,
            memory_kind=memory_kind,
        )
        self._record_submission(
            request,
            memory_id=memory_id,
            memory_version_id=request.memory_version_id,
            aggregate_version=1,
            lifecycle=MemoryLifecycle.ACTIVE,
        )
        return MemoryAdmission(
            receipt=MemoryReceipt(
                memory_id=memory_id,
                memory_version_id=request.memory_version_id,
                version_number=1,
                aggregate_version=1,
                lifecycle_state=MemoryLifecycle.ACTIVE,
                idempotency_key=request.idempotency_key,
                statement_sha256=str(request.statement_sha256),
                issued_at=request.server_received_at,
                created=True,
            ),
            created=True,
        )

    def _mutate(self, request: MemoryWriteRequest) -> MemoryAdmission:
        """Revise, archive or restore, with the version check before every write.

        The SQL repository's `UPDATE … WHERE version = expected` is both the
        concurrency control and the existence check, and its row count is read
        before anything else is written. That ordering is the behaviour, not an
        implementation detail, so it is reproduced here: a stale expectation
        raises with no successor version inserted and no submission recorded,
        and the world is left exactly as it was found.
        """
        memory_id = str(request.memory_id)
        current = self._own_memory(request.principal_id, memory_id)
        if current is None:
            raise UnknownScopeError("a memory write names a memory outside this scope")
        if request.operation is MemoryOperation.RESTORE:
            # Checked on restore and not on archive, the asymmetry the SQL
            # repository explains: returning a memory to the current set against
            # an identity that has since been merged away would put a live note
            # on a person the user did not choose, while withdrawing one from a
            # merged-away subject is always safe.
            self._require_writable_subject(request.principal_id, current.subject_entity_id)

        revising = request.operation is MemoryOperation.REVISE
        memory_kind = request.memory_kind or current.memory_kind
        if revising:
            entity_type = self._require_writable_subject(
                request.principal_id, current.subject_entity_id
            )
            check_kind_permits_subject(memory_kind, entity_type)
            self._require_own_context_targets(request.principal_id, request.context_links)

        lifecycle = {
            MemoryOperation.REVISE: current.lifecycle_state,
            MemoryOperation.ARCHIVE: MemoryLifecycle.ARCHIVED,
            MemoryOperation.RESTORE: MemoryLifecycle.ACTIVE,
        }[request.operation]
        if current.version != request.expected_version:
            raise StaleMemoryVersionError("the expected memory version is stale")

        next_version = current.version + 1
        next_number = current.current_version_number + (1 if revising else 0)
        self._replace(
            current,
            replace(
                current,
                version=next_version,
                lifecycle_state=lifecycle,
                updated_at=request.server_received_at,
                archived_at=(
                    request.server_received_at if lifecycle is MemoryLifecycle.ARCHIVED else None
                ),
                current_version_id=(
                    request.memory_version_id if revising else current.current_version_id
                ),
                current_version_number=next_number,
                memory_kind=memory_kind if revising else current.memory_kind,
                # Absent keeps, explicit `False` unpins — which is what the SQL
                # repository does, writing `pinned` only when the request states
                # one. This read `request.pinned if revising else current.pinned`
                # and so wrote `None` onto a `bool` field the moment a wording
                # correction said nothing about the pin: the fake unpinned by
                # accident where the server carried the value forward, so a test
                # driven through it would have proved the opposite of production.
                pinned=(
                    request.pinned if revising and request.pinned is not None else current.pinned
                ),
            ),
        )
        if revising:
            self._write_version(
                request,
                memory_id=memory_id,
                version_number=next_number,
                prior_version_id=current.current_version_id,
                memory_kind=memory_kind,
            )
            recorded_version_id = request.memory_version_id
        else:
            # Archive and restore write no statement, so the submission names
            # the version that is still current — which is what makes a replayed
            # archive return the receipt the original returned rather than one
            # for a version that was never written.
            recorded_version_id = current.current_version_id
        self._record_submission(
            request,
            memory_id=memory_id,
            memory_version_id=recorded_version_id,
            aggregate_version=next_version,
            lifecycle=lifecycle,
        )
        return MemoryAdmission(
            receipt=MemoryReceipt(
                memory_id=memory_id,
                memory_version_id=recorded_version_id,
                version_number=next_number,
                aggregate_version=next_version,
                lifecycle_state=lifecycle,
                idempotency_key=request.idempotency_key,
                statement_sha256=self._own_version(
                    request.principal_id, recorded_version_id
                ).statement_sha256,
                issued_at=request.server_received_at,
                created=True,
            ),
            created=True,
        )

    # --- reads ------------------------------------------------------------

    def detail(self, memory_id: str, *, principal_id: str) -> MemoryDetail | None:
        self._world.fail("relationship_memory.detail")
        validate_identifier(memory_id, IdKind.RELATIONSHIP_MEMORY)
        memory = self._own_memory(principal_id, memory_id)
        if memory is None:
            return None
        subject = self._own_entity(principal_id, memory.subject_entity_id)
        return MemoryDetail(
            memory=memory,
            current_version=self._own_version(principal_id, memory.current_version_id),
            context_links=tuple(
                link
                for link in self._world.relationship_memory_links
                if link.principal_id == principal_id
                and link.memory_version_id == memory.current_version_id
            ),
            # Always zero, and stated rather than hidden: this fake holds no
            # `relationship_memory_evidence_links`, because nothing an
            # application use case can call writes one — the direct user path
            # cites no evidence. A test about the count belongs where the rows
            # exist.
            evidence_count=0,
            canonical_entity_id=None if subject is None else subject.superseded_by_entity_id,
        )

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
        self._world.fail("relationship_memory.page_for_entity")
        validate_identifier(subject_entity_id, IdKind.ENTITY)
        if limit < 1:
            raise ValueError("a memory page contains at least one memory")
        scoped = None
        if context_entity_id is not None:
            validate_identifier(context_entity_id, IdKind.ENTITY)
            scoped = {
                link.memory_version_id
                for link in self._world.relationship_memory_links
                if link.principal_id == principal_id
                and link.target_type is ContextLinkTargetType.ENTITY
                and link.target_id == context_entity_id
            }
        rows = [
            self._current(memory)
            for memory in self._world.relationship_memories
            if memory.principal_id == principal_id
            and memory.subject_entity_id == subject_entity_id
            and memory.lifecycle_state is lifecycle
            and (not kinds or memory.memory_kind in kinds)
            and (scoped is None or memory.current_version_id in scoped)
        ]
        if as_of is not None:
            rows = [
                (memory, version)
                for memory, version in rows
                if (version.effective_from is None or version.effective_from <= as_of)
                and (version.effective_to is None or version.effective_to >= as_of)
            ]
        # **The keyset is the whole sort key.** This read orders pinned memories
        # first, so a cursor compared on `memory_id` alone would name a position
        # in a *different* ordering than the one being paged and would make
        # unpinned rows with lower identifiers unreachable. `not pinned` sorts
        # ascending in the same direction as the ORDER BY, so the comparison is
        # one ordinary tuple comparison rather than an OR of two cases.
        rows.sort(key=lambda row: (not row[0].pinned, row[0].memory_id))
        if after_memory_id is not None:
            validate_identifier(after_memory_id, IdKind.RELATIONSHIP_MEMORY)
            located = self._own_memory(principal_id, after_memory_id)
            # Refused rather than silently restarted: a cursor naming a memory
            # this Principal cannot read is not a position in their ordering,
            # and an empty page is indistinguishable from having reached the end.
            if located is None:
                raise UnknownScopeError("a memory cursor names a memory in this scope")
            cursor = (not located.pinned, after_memory_id)
            rows = [row for row in rows if (not row[0].pinned, row[0].memory_id) > cursor]
        return _memory_page(rows[: limit + 1], limit=limit, include_restricted=include_restricted)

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
        self._world.fail("relationship_memory.search")
        if limit < 1:
            raise ValueError("a memory page contains at least one memory")
        _refuse_websearch_control(query)
        wanted = _memory_tokens(query)
        if subject_entity_id is not None:
            validate_identifier(subject_entity_id, IdKind.ENTITY)
        if after_memory_id is not None:
            validate_identifier(after_memory_id, IdKind.RELATIONSHIP_MEMORY)
        rows = [
            self._current(memory)
            for memory in self._world.relationship_memories
            if memory.principal_id == principal_id
            and memory.lifecycle_state is MemoryLifecycle.ACTIVE
            and (subject_entity_id is None or memory.subject_entity_id == subject_entity_id)
            and (not kinds or memory.memory_kind in kinds)
            and (after_memory_id is None or memory.memory_id > after_memory_id)
        ]
        # **The exclusion is a predicate, not a post-filter.** A restricted
        # memory is never selected, so it cannot reach a count, a truncation
        # flag or a cursor — which is what stops a caller learning one exists by
        # probing terms and watching the page shape change.
        rows = [
            (memory, version)
            for memory, version in rows
            if version.classification is not Classification.RESTRICTED_LOCAL
            and wanted
            and wanted <= _memory_tokens(version.statement)
        ]
        rows.sort(key=lambda row: row[0].memory_id)
        # `include_restricted=False` and no withheld count: the restricted rows
        # were never selected, so zero is the only honest number here.
        return _memory_page(rows[: limit + 1], limit=limit, include_restricted=False)

    def history(
        self, memory_id: str, *, principal_id: str, limit: int, after_version_id: str | None = None
    ) -> tuple[tuple[RelationshipMemoryVersion, ...], bool]:
        self._world.fail("relationship_memory.history")
        validate_identifier(memory_id, IdKind.RELATIONSHIP_MEMORY)
        if limit < 1:
            raise ValueError("a history page contains at least one version")
        if self._own_memory(principal_id, memory_id) is None:
            return (), False
        versions = sorted(
            (
                version
                for version in self._world.relationship_memory_versions
                if version.principal_id == principal_id and version.memory_id == memory_id
            ),
            key=lambda version: version.version_number,
        )
        if after_version_id is not None:
            validate_identifier(after_version_id, IdKind.RELATIONSHIP_MEMORY_VERSION)
            position = next(
                (
                    version.version_number
                    for version in versions
                    if version.memory_version_id == after_version_id
                ),
                None,
            )
            if position is None:
                raise UnknownScopeError("a history cursor names a version of this memory")
            versions = [version for version in versions if version.version_number > position]
        return tuple(versions[:limit]), len(versions) > limit

    def summaries_for_context(
        self, subject_entity_id: str, *, principal_id: str, limit: int
    ) -> tuple[tuple[MemoryDetail, ...], bool, int]:
        self._world.fail("relationship_memory.summaries_for_context")
        validate_identifier(subject_entity_id, IdKind.ENTITY)
        if limit < 1:
            raise ValueError("a context card carries at least one memory")
        rows = sorted(
            (
                self._current(memory)
                for memory in self._world.relationship_memories
                if memory.principal_id == principal_id
                and memory.subject_entity_id == subject_entity_id
                and memory.lifecycle_state is MemoryLifecycle.ACTIVE
            ),
            key=lambda row: (not row[0].pinned, row[0].memory_id),
        )
        truncated = len(rows) > limit
        kept = rows[:limit]
        # Restricted memories are withheld from the card and *counted*, the
        # opposite of what `search` does and right for the opposite reason: a
        # card is one entity the caller already named and already reads, so
        # "some are withheld here" discloses no existence the caller did not
        # have, while a search count would let a term probe find one.
        withheld = sum(
            1 for _, version in kept if version.classification is Classification.RESTRICTED_LOCAL
        )
        summaries = tuple(
            MemoryDetail(memory=memory, current_version=version)
            for memory, version in kept
            if version.classification is not Classification.RESTRICTED_LOCAL
        )
        return summaries, truncated, withheld


def _memory_page(
    rows: list[tuple[RelationshipMemory, RelationshipMemoryVersion]],
    *,
    limit: int,
    include_restricted: bool,
) -> MemoryPage:
    """One page, with the overflow row read for truncation and then dropped.

    `rows` is the `limit + 1` slice the reads take, so truncation is decided the
    way the SQL repository decides it — by whether a row beyond the bound
    existed — rather than by counting what survived the withholding, which would
    make a fully-withheld page look like the end of the collection.

    The facts record is built from the same `version` the withholding test read,
    exactly as `_page` in the SQL repository builds it from the same joined row.
    A double that filled it from anywhere else would let the FAST tier agree with
    a production path that disagreed with itself.
    """
    truncated = len(rows) > limit
    withheld = 0
    memories: list[RelationshipMemory] = []
    facts: dict[str, MemoryListingFacts] = {}
    for memory, version in rows[:limit]:
        if not include_restricted and version.classification is Classification.RESTRICTED_LOCAL:
            withheld += 1
            continue
        memories.append(memory)
        facts[memory.memory_id] = MemoryListingFacts(
            statement=version.statement,
            authority=version.authority,
            classification=version.classification,
        )
    return MemoryPage(
        memories=tuple(memories),
        listing_facts=facts,
        is_truncated=truncated,
        withheld_by_policy=withheld,
    )


class _WriteRequests(WriteRequestRepository):
    """Content-free replay arbitration over the synthetic World."""

    def __init__(self, world: World) -> None:
        self._world = world

    def reserve(
        self,
        principal_id: str,
        capability: str,
        request_id: str,
        request_digest: str,
    ) -> WriteRequestResult | None:
        held = self._world.relationship_write_requests.get((principal_id, capability, request_id))
        if held is None:
            return None
        digest, result = held
        if digest != request_digest:
            raise WriteRequestConflictError
        return result

    def complete(
        self,
        principal_id: str,
        capability: str,
        request_id: str,
        request_digest: str,
        result: WriteRequestResult,
    ) -> None:
        key = (principal_id, capability, request_id)
        held = self._world.relationship_write_requests.get(key)
        if held is not None:
            digest, _ = held
            if digest != request_digest:
                raise WriteRequestConflictError
            return
        self._world.relationship_write_requests[key] = (request_digest, result)


class _GoodNotesDurableNotes:
    """Principal-partitioned GoodNotes browse/correct store for FAST worlds."""

    def __init__(self) -> None:
        self._occurrences: dict[tuple[str, str], GoodNotesNoteOccurrence] = {}
        self._revisions: dict[tuple[str, str], GoodNotesNoteRevision] = {}
        self._by_revision: dict[tuple[str, str], GoodNotesNoteRevision] = {}

    def notebook(self, principal_id: str, notebook_id: str) -> object | None:
        return None

    def run(self, principal_id: str, run_id: str) -> object | None:
        return None

    def occurrence(self, principal_id: str, occurrence_id: str) -> GoodNotesNoteOccurrence | None:
        return self._ensure(principal_id, occurrence_id)[0]

    def latest_revision_for_occurrence(
        self, principal_id: str, occurrence_id: str
    ) -> GoodNotesNoteRevision | None:
        return self._ensure(principal_id, occurrence_id)[1]

    def revision(self, principal_id: str, revision_id: str) -> GoodNotesNoteRevision | None:
        return self._by_revision.get((principal_id, revision_id))

    def store_revision(self, revision: GoodNotesNoteRevision) -> GoodNotesNoteRevision:
        key = (revision.principal_id, revision.occurrence_id)
        self._revisions[key] = revision
        self._by_revision[(revision.principal_id, revision.revision_id)] = revision
        return revision

    def store_note_link(self, link: object) -> object:
        return link

    def browse_notebooks(
        self, principal_id: str, *, limit: int, after: object
    ) -> tuple[object, ...]:
        return ()

    def browse_pages(
        self, principal_id: str, notebook_id: str, *, limit: int, after: object
    ) -> tuple[object, ...]:
        return ()

    def browse_runs(
        self,
        principal_id: str,
        *,
        notebook_id: str | None,
        page_version_id: str | None,
        limit: int,
        after: object,
    ) -> tuple[object, ...]:
        return ()

    def browse_search(
        self, principal_id: str, query: str, *, limit: int, after: object
    ) -> tuple[object, ...]:
        return ()

    def browse_interpretation(
        self, principal_id: str, run_id: str, page_version_id: str
    ) -> list[dict[str, object]]:
        return []

    def _ensure(
        self, principal_id: str, occurrence_id: str
    ) -> tuple[GoodNotesNoteOccurrence, GoodNotesNoteRevision]:
        key = (principal_id, occurrence_id)
        held = self._occurrences.get(key)
        if held is not None:
            revision = self._revisions[key]
            return held, revision
        when = datetime(2026, 8, 2, 12, tzinfo=UTC)
        occurrence = GoodNotesNoteOccurrence(
            occurrence_id=occurrence_id,
            principal_id=principal_id,
            note_id=issue_stable_id("gnnt", principal_id, occurrence_id),
            logical_page_id=issue_stable_id("gnlp", principal_id, occurrence_id),
            x_min=0.1,
            y_min=0.2,
            width=0.2,
            height=0.1,
            identity_status=GoodNotesIdentityStatus.ACTIVE,
            created_at=when,
            last_seen_at=when,
            crop_sha256="a" * 64,
        )
        revision = GoodNotesNoteRevision(
            revision_id=issue_stable_id("gnrev", principal_id, occurrence_id),
            principal_id=principal_id,
            note_id=occurrence.note_id,
            schema_version="note-unit.v1",
            analyzer_name="synthetic",
            analyzer_version="1",
            transcription="synthetic note",
            created_at=when,
            occurrence_id=occurrence_id,
            primary_class=GoodNotesNoteClass.MEETING,
        )
        self._occurrences[key] = occurrence
        self._revisions[key] = revision
        self._by_revision[(principal_id, revision.revision_id)] = revision
        return occurrence, revision


class _Meetings:
    """The Meeting records plane over the `World` (WP-MTG-04, plan D-31).

    Structural rather than a subclass of `MeetingRepository`, for the reason
    `_ConstraintReads` gives: what `MeetingApplication` takes is shape, and
    reaching a method this class does not carry raises, so a gap is a loud
    failure rather than a silent empty answer.

    It mirrors `SqlMeetingRepository` at the level the transport sweeps
    exercise and no further: the partition predicate written out on every read;
    write-request reservation and completion keyed `(principal_id, capability,
    idempotency_key)` with same-digest replay and different-digest conflict; the
    inserts and retires; `read_meeting`'s view assembly (organizer first, then
    attendee id); and list/search ordered by `(start_at, meeting_id)` with a
    cursor anchor resolved in the same partition and filters. **Search is a
    case-insensitive substring match over title, description, location, series
    title and the current note, standing in for PostgreSQL full-text search.**
    Nothing here decides a Meeting rule -- digest, replay, no-op, version gate
    and reference validation are `application.meetings`'s -- and no lock is
    taken, because a single-threaded in-memory world has nothing to lock. It is
    not database evidence for any acceptance criterion.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def __getattr__(self, name: str) -> object:
        raise NotImplementedError(f"the synthetic Meeting plane does not implement {name}")

    # --- write-request arbitration ------------------------------------------

    def reserve_write_request(
        self,
        principal_id: str,
        capability: str,
        idempotency_key: str,
        request_digest: str,
        *,
        created_at: datetime,
    ) -> MeetingWriteRequestRecord | None:
        key = (principal_id, capability, idempotency_key)
        held = self._world.meeting_write_requests.get(key)
        if held is None:
            self._world.meeting_write_requests[key] = MeetingWriteRequestRecord(
                capability=capability, request_digest=request_digest, created_at=created_at
            )
            return None
        if held.request_digest != request_digest:
            raise MeetingIdempotencyConflictError()
        if held.completed_at is None:
            raise RepositoryFailureError("an incomplete meeting write request is held")
        return held

    def read_write_request(
        self, principal_id: str, capability: str, idempotency_key: str
    ) -> MeetingWriteRequestRecord | None:
        return self._world.meeting_write_requests.get((principal_id, capability, idempotency_key))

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
        key = (principal_id, capability, idempotency_key)
        held = self._world.meeting_write_requests.get(key)
        if held is None or held.completed_at is not None or held.request_digest != request_digest:
            raise RepositoryFailureError("no incomplete meeting write request to complete")
        self._world.meeting_write_requests[key] = replace(
            held,
            completed_at=completed_at,
            meeting_id=meeting_id,
            meeting_series_id=meeting_series_id,
            meeting_history_id=meeting_history_id,
            meeting_series_history_id=meeting_series_history_id,
            result_version=result_version,
            meeting_receipt=(
                None
                if meeting_history_id is None
                else self._world.meeting_history[(principal_id, meeting_history_id)]
            ),
            series_receipt=(
                None
                if meeting_series_history_id is None
                else self._world.meeting_series_history[(principal_id, meeting_series_history_id)]
            ),
        )

    # --- parent reads and reference reads -------------------------------------

    def lock_meeting_for_update(self, principal_id: str, meeting_id: str) -> MeetingView | None:
        return self.read_meeting(principal_id, meeting_id)

    def lock_series_for_update(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesView | None:
        return self.read_owned_series(principal_id, meeting_series_id)

    def read_owned_series(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesView | None:
        return self._world.meeting_series.get((principal_id, meeting_series_id))

    def share_lock_person_entities(
        self, principal_id: str, entity_ids: Iterable[str]
    ) -> tuple[MeetingEntityState, ...]:
        wanted = set(entity_ids)
        return tuple(
            MeetingEntityState(
                entity_id=entity.entity_id,
                entity_type=entity.entity_type.value,
                status=entity.status.value,
            )
            for entity in sorted(self._world.entities, key=lambda row: row.entity_id)
            if entity.principal_id == principal_id and entity.entity_id in wanted
        )

    def project_is_owned(self, principal_id: str, project_id: str) -> bool:
        return any(
            project.project_id == project_id and project.principal_id == principal_id
            for project in (*self._world.projects, *self._world.constraint_projects)
        )

    def owned_managed_documents(
        self, principal_id: str, document_ids: Iterable[str]
    ) -> dict[str, DocumentState]:
        wanted = set(document_ids)
        owned = {
            row.document_id
            for row in self._world.managed_versions
            if row.owner_principal_id == principal_id and row.document_id in wanted
        }
        return {
            document_id: self._world.managed_states.get(document_id, DocumentState.ACTIVE)
            for document_id in owned
        }

    # --- writes ----------------------------------------------------------------

    def insert_series(self, principal_id: str, series: MeetingSeriesView) -> None:
        self._world.meeting_series[(principal_id, series.meeting_series_id)] = series

    def update_series_title(
        self,
        principal_id: str,
        meeting_series_id: str,
        *,
        title: str,
        version: int,
        updated_at: datetime,
    ) -> None:
        key = (principal_id, meeting_series_id)
        self._world.meeting_series[key] = self._world.meeting_series[key].model_copy(
            update={"title": title, "version": version, "updated_at": updated_at}
        )

    def insert_series_history(
        self,
        principal_id: str,
        receipt: MeetingSeriesHistoryView,
        *,
        idempotency_key: str,
        request_digest: str,
    ) -> None:
        del idempotency_key, request_digest
        self._world.meeting_series_history[(principal_id, receipt.series_history_id)] = receipt

    def insert_meeting(self, principal_id: str, meeting: MeetingRecord) -> None:
        self._world.meetings[(principal_id, meeting.meeting_id)] = meeting

    def update_meeting(self, principal_id: str, meeting: MeetingRecord) -> None:
        key = (principal_id, meeting.meeting_id)
        stored = self._world.meetings.get(key)
        if stored is None:
            raise RepositoryFailureError("no meeting to update in this partition")
        # Series membership is reassignable (operator decision 2026-10-09), so
        # the series is written as given; identity and creation time are kept.
        self._world.meetings[key] = replace(meeting, created_at=stored.created_at)

    def retire_attendees(
        self,
        principal_id: str,
        meeting_id: str,
        attendee_ids: Iterable[str],
        *,
        removed_at: datetime,
    ) -> int:
        retired = 0
        for attendee_id in attendee_ids:
            row = self._world.meeting_attendees.get((principal_id, attendee_id))
            if row is not None and row.meeting_id == meeting_id and row.removed_at is None:
                row.removed_at = removed_at
                retired += 1
        return retired

    def insert_attendees(
        self,
        principal_id: str,
        meeting_id: str,
        attendees: Iterable[MeetingAttendeeRecord],
        *,
        added_at: datetime,
    ) -> None:
        for record in attendees:
            self._world.meeting_attendees[(principal_id, record.attendee_id)] = _MeetingAttendeeRow(
                attendee_id=record.attendee_id,
                meeting_id=meeting_id,
                attendee=record.attendee,
                added_at=added_at,
            )

    def retire_attachments(
        self,
        principal_id: str,
        meeting_id: str,
        attachment_ids: Iterable[str],
        *,
        removed_at: datetime,
    ) -> int:
        retired = 0
        for attachment_id in attachment_ids:
            row = self._world.meeting_attachments.get((principal_id, attachment_id))
            if row is not None and row.meeting_id == meeting_id and row.removed_at is None:
                row.removed_at = removed_at
                retired += 1
        return retired

    def insert_attachments(
        self,
        principal_id: str,
        meeting_id: str,
        attachments: Iterable[MeetingAttachmentRecord],
        *,
        added_at: datetime,
    ) -> None:
        for record in attachments:
            self._world.meeting_attachments[(principal_id, record.attachment_id)] = (
                _MeetingAttachmentRow(
                    attachment_id=record.attachment_id,
                    meeting_id=meeting_id,
                    document_id=record.document_id,
                    added_at=added_at,
                )
            )

    def insert_meeting_history(
        self,
        principal_id: str,
        receipt: MeetingHistoryView,
        *,
        meeting_series_id: str | None,
        idempotency_key: str,
        request_digest: str,
    ) -> None:
        del meeting_series_id, idempotency_key, request_digest
        self._world.meeting_history[(principal_id, receipt.history_id)] = receipt

    def insert_note_version(self, principal_id: str, note: MeetingNoteRecord) -> None:
        self._world.meeting_note_versions[(principal_id, note.note_version_id)] = note

    def insert_prep_version(self, principal_id: str, prep: MeetingPrepRecord) -> None:
        self._world.meeting_prep_versions[(principal_id, prep.prep_version_id)] = prep

    def _prep_versions(self, principal_id: str, meeting_id: str) -> list[MeetingPrepVersionRecord]:
        preps = [
            prep
            for (owner, _), prep in self._world.meeting_prep_versions.items()
            if owner == principal_id and prep.meeting_id == meeting_id
        ]
        superseded = {prep.supersedes_prep_version_id for prep in preps}
        return [
            MeetingPrepVersionRecord(
                prep_version_id=prep.prep_version_id,
                meeting_id=prep.meeting_id,
                version_number=prep.version_number,
                supersedes_prep_version_id=prep.supersedes_prep_version_id,
                content_sha256=prep.content_sha256,
                body=prep.content_markdown,
                recorded_at=prep.recorded_at,
                is_current=prep.prep_version_id not in superseded,
            )
            for prep in preps
        ]

    def read_prep_head(self, principal_id: str, meeting_id: str) -> MeetingPrepVersionRecord | None:
        heads = [v for v in self._prep_versions(principal_id, meeting_id) if v.is_current]
        return heads[0] if heads else None

    def read_prep_version(
        self, principal_id: str, meeting_id: str, version_number: int
    ) -> MeetingPrepVersionRecord | None:
        found = [
            v
            for v in self._prep_versions(principal_id, meeting_id)
            if v.version_number == version_number
        ]
        return found[0] if found else None

    # --- reads -------------------------------------------------------------------

    def current_note(self, principal_id: str, meeting_id: str) -> MeetingNoteView | None:
        notes = [
            note
            for (owner, _), note in self._world.meeting_note_versions.items()
            if owner == principal_id and note.meeting_id == meeting_id
        ]
        superseded = {note.supersedes_note_version_id for note in notes}
        heads = [note for note in notes if note.note_version_id not in superseded]
        if not heads:
            return None
        head = heads[0]
        return MeetingNoteView(
            note_version_id=head.note_version_id,
            version_number=head.version_number,
            body_markdown=head.content_markdown,
            recorded_at=head.recorded_at,
        )

    # --- the Meeting record (PREPLOOP WP1): no transcripts in the synthetic world ---

    def read_current_transcript(self, principal_id: str, meeting_id: str) -> None:
        return None

    def read_record_heads(
        self,
        principal_id: str,
        meeting_ids: Sequence[str],
        *,
        transcript_offset: int,
        transcript_limit: int,
        known_before: datetime | None = None,
    ) -> tuple[MeetingRecordHead, ...]:
        heads: list[MeetingRecordHead] = []
        for meeting_id in dict.fromkeys(meeting_ids):
            if (principal_id, meeting_id) not in self._world.meetings:
                continue
            note = self.current_note(principal_id, meeting_id)
            heads.append(
                MeetingRecordHead(
                    meeting_id=meeting_id,
                    notes=None
                    if note is None
                    else MeetingRecordNoteHead(
                        note_version_id=note.note_version_id,
                        version_number=note.version_number,
                        content_markdown=note.body_markdown,
                        content_sha256=hashlib.sha256(
                            note.body_markdown.encode("utf-8")
                        ).hexdigest(),
                        recorded_at=note.recorded_at,
                    ),
                    transcript=None,
                )
            )
        return tuple(heads)

    def read_meeting(self, principal_id: str, meeting_id: str) -> MeetingView | None:
        record = self._world.meetings.get((principal_id, meeting_id))
        if record is None:
            return None
        return MeetingView(
            meeting_id=record.meeting_id,
            meeting_series_id=record.meeting_series_id,
            series_title=self._series_title(principal_id, record.meeting_series_id),
            series_version=self._series_version(principal_id, record.meeting_series_id),
            title=record.title,
            status=record.status,
            start_at=record.start_at,
            end_at=record.end_at,
            timezone_name=record.timezone_name,
            location_text=record.location_text,
            virtual_meeting_url=record.virtual_meeting_url,
            description=record.description,
            project_id=record.project_id,
            version=record.version,
            created_at=record.created_at,
            updated_at=record.updated_at,
            cancelled_at=record.cancelled_at,
            attendees=tuple(
                MeetingAttendeeView(
                    attendee_id=row.attendee_id,
                    entity_id=row.attendee.entity_id,
                    display_name=row.attendee.display_name,
                    email=row.attendee.email_normalized,
                    is_organizer=row.attendee.is_organizer,
                    response_status=row.attendee.response_status,
                    added_at=row.added_at,
                )
                for row in self._active_attendees(principal_id, meeting_id)
            ),
            attachments=tuple(
                self._attachment_view(principal_id, row)
                for row in self._active_attachments(principal_id, meeting_id)
            ),
            notes=self.current_note(principal_id, meeting_id),
        )

    def read_context_inputs(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> tuple[MeetingContextInput, ...]:
        """`SqlMeetingRepository.read_context_inputs` in shape: request order, partitioned."""
        from my_pa.application.meetings import _binding_view

        def scan(text: str | None) -> ContextText | None:
            if text is None:
                return None
            return ContextText(
                text=text[:IDENTIFIER_SCAN_CHARACTERS],
                truncated=len(text) > IDENTIFIER_SCAN_CHARACTERS,
            )

        answers: list[MeetingContextInput] = []
        for meeting_id in dict.fromkeys(meeting_ids):
            view = self.read_meeting(principal_id, meeting_id)
            if view is None:
                continue
            prep = self.read_prep_head(principal_id, meeting_id)
            number = next(
                (
                    project.project_number
                    for project in self._world.projects
                    if project.project_id == view.project_id
                    and project.principal_id == principal_id
                ),
                None,
            )
            answers.append(
                MeetingContextInput(
                    meeting_id=view.meeting_id,
                    meeting_series_id=view.meeting_series_id,
                    series_title=view.series_title,
                    title=view.title,
                    status=view.status,
                    start_at=view.start_at,
                    end_at=view.end_at,
                    timezone_name=view.timezone_name,
                    project_id=view.project_id,
                    version=view.version,
                    attendees=view.attendees,
                    description=scan(view.description),
                    note=scan(None if view.notes is None else view.notes.body_markdown),
                    prep=scan(None if prep is None else prep.body),
                    provider_binding=_binding_view(self, principal_id, meeting_id),  # type: ignore[arg-type]
                    review_marked=(principal_id, meeting_id)
                    in self._world.meeting_provider_review_marks,
                    project_number=number,
                )
            )
        return tuple(answers)

    def context_history_candidates(
        self, principal_id: str, targets: Sequence[HistoryTarget]
    ) -> tuple[MeetingHistoryCandidate, ...]:
        """`SqlMeetingRepository.context_history_candidates` in shape, with its title prefilter."""
        excluded = {status.value for status in HISTORY_EXCLUDED_STATUSES}
        found: list[MeetingHistoryCandidate] = []
        for ordinal, target in enumerate(targets):
            rows = []
            for (owner, _), record in self._world.meetings.items():
                if owner != principal_id or record.status.value in excluded:
                    continue
                if not target.window.start <= record.start_at < target.window.until:
                    continue
                printable = all(" " <= character <= "~" for character in record.title)
                series = (
                    target.meeting_series_id is not None
                    and record.meeting_series_id == target.meeting_series_id
                )
                titled = bool(target.title_key) and (
                    not printable or normalized_meeting_title(record.title) == target.title_key
                )
                if not (series or titled):
                    continue
                attendees = self._active_attendees(principal_id, record.meeting_id)
                rows.append(
                    PastOccurrence(
                        meeting_id=record.meeting_id,
                        meeting_series_id=record.meeting_series_id,
                        title=record.title,
                        start_at=record.start_at,
                        entity_ids=frozenset(
                            row.attendee.entity_id for row in attendees if row.attendee.entity_id
                        ),
                        emails=frozenset(
                            row.attendee.email_normalized
                            for row in attendees
                            if row.attendee.email_normalized
                        ),
                    )
                )
            rows.sort(key=lambda row: row.meeting_id)
            rows.sort(key=lambda row: row.start_at, reverse=True)
            found.extend(MeetingHistoryCandidate(ordinal=ordinal, occurrence=row) for row in rows)
        return tuple(found)

    def context_history_heads(
        self, principal_id: str, meeting_ids: Sequence[str]
    ) -> tuple[MeetingHistoryHead, ...]:
        """`SqlMeetingRepository.context_history_heads` in shape: metadata of the heads only."""
        answers = []
        for meeting_id in sorted(set(meeting_ids)):
            if (principal_id, meeting_id) not in self._world.meetings:
                continue
            notes = [
                note
                for (owner, _), note in self._world.meeting_note_versions.items()
                if owner == principal_id and note.meeting_id == meeting_id
            ]
            superseded = {note.supersedes_note_version_id for note in notes}
            note = next((n for n in notes if n.note_version_id not in superseded), None)
            prep = self.read_prep_head(principal_id, meeting_id)
            if note is None and prep is None:
                continue
            answers.append(
                MeetingHistoryHead(
                    meeting_id=meeting_id,
                    prep=(
                        None
                        if prep is None
                        else MeetingHistoryPrep(
                            prep_version_id=prep.prep_version_id,
                            version_number=prep.version_number,
                        )
                    ),
                    note=(
                        None
                        if note is None
                        else MeetingNoteVersionEntry(
                            note_version_id=note.note_version_id,
                            version_number=note.version_number,
                            supersedes_note_version_id=note.supersedes_note_version_id,
                            character_count=len(note.content_markdown),
                            recorded_at=note.recorded_at,
                            is_current=True,
                        )
                    ),
                )
            )
        return tuple(answers)

    def list_meetings(
        self, principal_id: str, request: MeetingListRequest, *, now: datetime
    ) -> MeetingListPage:
        return self._page(principal_id, request, now=now, query=None)

    def search_meetings(
        self, principal_id: str, request: MeetingSearchRequest, *, now: datetime
    ) -> MeetingListPage:
        return self._page(principal_id, request.filters, now=now, query=request.query)

    def resolve_cursor_anchor(
        self,
        principal_id: str,
        request: MeetingListRequest,
        *,
        now: datetime,
        query: str | None = None,
    ) -> MeetingCursorAnchor:
        for record in self._selected(principal_id, request, now=now, query=query):
            if record.meeting_id == request.after:
                return MeetingCursorAnchor(start_at=record.start_at, meeting_id=record.meeting_id)
        raise MeetingCursorError()

    # --- helpers -------------------------------------------------------------------

    # --- provider bindings (communications intelligence WP2) ------------------

    def _bindings(self, principal_id: str) -> list[MeetingProviderBindingRecord]:
        return [
            binding
            for (owner, _), binding in self._world.meeting_provider_bindings.items()
            if owner == principal_id
        ]

    def lock_provider_binding_writers(self, principal_id: str) -> None:
        self._world.provider_binding_writer_locks.append(principal_id)

    def lock_provider_bindings_in_window(
        self,
        principal_id: str,
        calendar_refs: Collection[str],
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[CoveredProviderBinding, ...]:
        refs = set(calendar_refs)
        found: list[CoveredProviderBinding] = []
        for binding in self._bindings(principal_id):
            meeting = self._world.meetings.get((principal_id, binding.meeting_id))
            if (
                meeting is not None
                and binding.calendar_ref in refs
                and start_utc <= meeting.start_at <= end_utc
            ):
                found.append(
                    CoveredProviderBinding(binding=binding, meeting_start_at=meeting.start_at)
                )
        original_floor = datetime.min.replace(tzinfo=UTC)
        return tuple(
            sorted(
                found,
                key=lambda c: (
                    c.binding.calendar_ref,
                    c.binding.ical_uid,
                    c.binding.occurrence_original_start_utc is not None,
                    c.binding.occurrence_original_start_utc or original_floor,
                    c.binding.binding_id,
                ),
            )
        )

    def lock_provider_binding(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        occurrence_original_start_utc: datetime | None,
    ) -> MeetingProviderBindingRecord | None:
        for binding in self._bindings(principal_id):
            if (
                binding.calendar_ref == calendar_ref
                and binding.ical_uid == ical_uid
                and binding.occurrence_original_start_utc == occurrence_original_start_utc
            ):
                return binding
        return None

    def provider_uid_bound_as_other_kind(
        self, principal_id: str, calendar_ref: str, ical_uid: str, *, occurrence: bool
    ) -> bool:
        return any(
            binding.calendar_ref == calendar_ref
            and binding.ical_uid == ical_uid
            and (binding.occurrence_original_start_utc is None) is occurrence
            for binding in self._bindings(principal_id)
        )

    def read_series_provider_binding(
        self, principal_id: str, calendar_ref: str, series_ical_uid: str
    ) -> MeetingSeriesProviderBindingRecord | None:
        for (owner, _), series in self._world.meeting_series_provider_bindings.items():
            if (
                owner == principal_id
                and series.calendar_ref == calendar_ref
                and series.series_ical_uid == series_ical_uid
            ):
                return series
        return None

    def read_provider_binding_for_meeting(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderBindingRecord | None:
        for binding in self._bindings(principal_id):
            if binding.meeting_id == meeting_id:
                return binding
        return None

    def lock_provider_binding_for_meeting(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderBindingRecord | None:
        return self.read_provider_binding_for_meeting(principal_id, meeting_id)

    def read_series_provider_binding_for_series(
        self, principal_id: str, meeting_series_id: str
    ) -> MeetingSeriesProviderBindingRecord | None:
        for (owner, _), series in self._world.meeting_series_provider_bindings.items():
            if owner == principal_id and series.meeting_series_id == meeting_series_id:
                return series
        return None

    def delete_provider_binding(self, principal_id: str, binding_id: str) -> None:
        if self._world.meeting_provider_bindings.pop((principal_id, binding_id), None) is None:
            raise RepositoryFailureError("no provider binding to delete in this partition")

    def insert_series_provider_binding(
        self, principal_id: str, binding: MeetingSeriesProviderBindingRecord
    ) -> None:
        self._world.meeting_series_provider_bindings[(principal_id, binding.series_binding_id)] = (
            binding
        )

    def insert_provider_binding(
        self, principal_id: str, binding: MeetingProviderBindingRecord
    ) -> None:
        self._world.meeting_provider_bindings[(principal_id, binding.binding_id)] = binding

    def update_provider_binding(
        self, principal_id: str, binding: MeetingProviderBindingRecord
    ) -> None:
        key = (principal_id, binding.binding_id)
        if key not in self._world.meeting_provider_bindings:
            raise RepositoryFailureError("no provider binding to update in this partition")
        self._world.meeting_provider_bindings[key] = binding

    def _series_title(self, principal_id: str, meeting_series_id: str | None) -> str | None:
        if meeting_series_id is None:
            return None
        series = self._world.meeting_series.get((principal_id, meeting_series_id))
        return None if series is None else series.title

    def _series_version(self, principal_id: str, meeting_series_id: str | None) -> int | None:
        """The series' current version, as the SQL read carries it (plan D-21)."""
        if meeting_series_id is None:
            return None
        series = self._world.meeting_series.get((principal_id, meeting_series_id))
        return None if series is None else series.version

    def _active_attendees(self, principal_id: str, meeting_id: str) -> list[_MeetingAttendeeRow]:
        rows = [
            row
            for (owner, _), row in self._world.meeting_attendees.items()
            if owner == principal_id and row.meeting_id == meeting_id and row.removed_at is None
        ]
        return sorted(rows, key=lambda row: (not row.attendee.is_organizer, row.attendee_id))

    def _active_attachments(
        self, principal_id: str, meeting_id: str
    ) -> list[_MeetingAttachmentRow]:
        rows = [
            row
            for (owner, _), row in self._world.meeting_attachments.items()
            if owner == principal_id and row.meeting_id == meeting_id and row.removed_at is None
        ]
        return sorted(rows, key=lambda row: row.attachment_id)

    def _attachment_view(
        self, principal_id: str, row: _MeetingAttachmentRow
    ) -> MeetingAttachmentView:
        versions = sorted(
            (
                version
                for version in self._world.managed_versions
                if version.document_id == row.document_id
                and version.owner_principal_id == principal_id
            ),
            key=lambda version: version.version_number,
        )
        if not versions:
            return MeetingAttachmentView(
                attachment_id=row.attachment_id,
                document_id=row.document_id,
                availability=MeetingAttachmentAvailability.UNAVAILABLE,
                added_at=row.added_at,
            )
        state = self._world.managed_states.get(row.document_id, DocumentState.ACTIVE)
        return MeetingAttachmentView(
            attachment_id=row.attachment_id,
            document_id=row.document_id,
            availability=(
                MeetingAttachmentAvailability.ARCHIVED
                if state is DocumentState.ARCHIVED
                else MeetingAttachmentAvailability.ACTIVE
            ),
            title=versions[-1].title,
            media_type=versions[-1].media_type,
            added_at=row.added_at,
        )

    def _matches(self, principal_id: str, record: MeetingRecord, query: str) -> bool:
        note = self.current_note(principal_id, record.meeting_id)
        prep = self.read_prep_head(principal_id, record.meeting_id)
        corpus = (
            record.title,
            record.description,
            record.location_text,
            self._series_title(principal_id, record.meeting_series_id),
            None if note is None else note.body_markdown,
            None if prep is None else prep.body,
        )
        wanted = query.casefold()
        return any(text is not None and wanted in text.casefold() for text in corpus)

    def _selected(
        self,
        principal_id: str,
        request: MeetingListRequest,
        *,
        now: datetime,
        query: str | None,
    ) -> list[MeetingRecord]:
        selected: list[MeetingRecord] = []
        for (owner, _), record in self._world.meetings.items():
            if owner != principal_id:
                continue
            if (
                request.meeting_series_id is not None
                and record.meeting_series_id != request.meeting_series_id
            ):
                continue
            if request.project_id is not None and record.project_id != request.project_id:
                continue
            if request.start_at_from is not None and record.start_at < request.start_at_from:
                continue
            if request.start_at_before is not None and record.start_at >= request.start_at_before:
                continue
            if request.status is not None and record.status is not MeetingStatus(request.status):
                continue
            settled = record.start_at if record.end_at is None else record.end_at
            scope = MeetingTimeScope(request.time_scope)
            if scope is MeetingTimeScope.UPCOMING and settled < now:
                continue
            if scope is MeetingTimeScope.PAST and settled >= now:
                continue
            attendees = self._active_attendees(principal_id, record.meeting_id)
            if request.attendee_entity_id is not None and not any(
                row.attendee.entity_id == request.attendee_entity_id for row in attendees
            ):
                continue
            if request.attendee_email is not None and not any(
                row.attendee.email_normalized == request.attendee_email for row in attendees
            ):
                continue
            if query is not None and not self._matches(principal_id, record, query):
                continue
            selected.append(record)
        return selected

    def _page(
        self,
        principal_id: str,
        request: MeetingListRequest,
        *,
        now: datetime,
        query: str | None,
    ) -> MeetingListPage:
        ascending = MeetingSortDirection(request.sort_direction) is MeetingSortDirection.ASC
        records = sorted(
            self._selected(principal_id, request, now=now, query=query),
            key=lambda record: (record.start_at, record.meeting_id),
            reverse=not ascending,
        )
        if request.after is not None:
            anchor = self.resolve_cursor_anchor(principal_id, request, now=now, query=query)
            boundary = (anchor.start_at, anchor.meeting_id)
            records = [
                record
                for record in records
                if (
                    (record.start_at, record.meeting_id) > boundary
                    if ascending
                    else (record.start_at, record.meeting_id) < boundary
                )
            ]
        page = records[: request.page_size]
        return MeetingListPage(
            entries=tuple(
                MeetingListEntry(
                    meeting_id=record.meeting_id,
                    meeting_series_id=record.meeting_series_id,
                    series_title=self._series_title(principal_id, record.meeting_series_id),
                    series_version=self._series_version(principal_id, record.meeting_series_id),
                    title=record.title,
                    status=record.status,
                    start_at=record.start_at,
                    end_at=record.end_at,
                    timezone_name=record.timezone_name,
                    location_text=record.location_text,
                    project_id=record.project_id,
                    version=record.version,
                    attendee_count=len(self._active_attendees(principal_id, record.meeting_id)),
                    attachment_count=len(self._active_attachments(principal_id, record.meeting_id)),
                    updated_at=record.updated_at,
                )
                for record in page
            ),
            has_more=len(records) > request.page_size,
        )


def _fake_lifecycle(world: World, capture_id: str, principal_id: str) -> CaptureLifecycleProjection:
    """The fake root's current lifecycle, projected from its own ledger.

    Pending rows are visible inside the transaction that wrote them and absent
    after a rollback, matching the SQL unit of work.
    """
    events = sorted(
        (
            event
            for event in (
                *world.capture_lifecycle_events,
                *world.capture_lifecycle_pending_events,
            )
            if event.capture_id == capture_id and event.owner_principal_id == principal_id
        ),
        key=lambda event: event.lifecycle_revision,
    )
    return project_history(owner_principal_id=principal_id, capture_id=capture_id, events=events)


def _fake_selected(
    world: World, capture_id: str, principal_id: str, selector: CaptureLifecycleSelector
) -> bool:
    if selector is CaptureLifecycleSelector.ALL:
        return True
    state = _fake_lifecycle(world, capture_id, principal_id).state
    return state.value == selector.value


class _MeetingSync(MeetingSyncRepository):
    """The WP3b staging and reconciliation tables over the `World`.

    Mirrors the revision's guards the applier and the unbind rely on: one
    publication per snapshot, the apply columns written once from `None`, one
    event per `(snapshot, ordinal)`, the latch once, a tombstone once per
    deleted binding, a mark idempotent by Meeting. Publications are listed by
    `(generated_at_utc, snapshot_id)`: the snapshot digest lives on the
    ingestion plane, and the applier orders by it itself.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def insert_publication(
        self, principal_id: str, publication: MeetingSyncPublicationRecord
    ) -> None:
        key = (principal_id, publication.snapshot_id)
        if key in self._world.meeting_sync_publications:
            raise RepositoryFailureError("one publication per snapshot")
        self._world.meeting_sync_publications[key] = publication

    def get_publication(
        self, principal_id: str, snapshot_id: str
    ) -> MeetingSyncPublicationRecord | None:
        return self._world.meeting_sync_publications.get((principal_id, snapshot_id))

    def list_publications(
        self, principal_id: str, ingest_source_id: str, *, unapplied_only: bool = False
    ) -> tuple[MeetingSyncPublicationRecord, ...]:
        rows = [
            publication
            for (owner, _), publication in self._world.meeting_sync_publications.items()
            if owner == principal_id
            and publication.ingest_source_id == ingest_source_id
            and (not unapplied_only or publication.applied_at is None)
        ]
        return tuple(sorted(rows, key=lambda p: (p.generated_at_utc, p.snapshot_id)))

    def complete_publication(
        self,
        principal_id: str,
        snapshot_id: str,
        *,
        applied_at: datetime,
        apply_outcome: MeetingSyncApplyOutcome,
        apply_counts: Mapping[str, int],
    ) -> None:
        key = (principal_id, snapshot_id)
        current = self._world.meeting_sync_publications.get(key)
        if current is None:
            raise RepositoryFailureError("no publication to complete in this partition")
        if current.applied_at is not None:
            raise RepositoryFailureError("a publication is applied once")
        self._world.meeting_sync_publications[key] = replace(
            current,
            applied_at=applied_at,
            apply_outcome=apply_outcome,
            apply_counts=dict(apply_counts),
        )

    def insert_events(self, principal_id: str, events: Sequence[MeetingSyncEventRecord]) -> None:
        for event in events:
            if (principal_id, event.snapshot_id) not in self._world.meeting_sync_publications:
                raise RepositoryFailureError("an event names a staged publication")
            if any(
                owner == principal_id
                and other.snapshot_id == event.snapshot_id
                and other.record_ordinal == event.record_ordinal
                for (owner, _), other in self._world.meeting_sync_events.items()
            ):
                raise RepositoryFailureError("one event per (snapshot, ordinal)")
            self._world.meeting_sync_events[(principal_id, event.event_id)] = event

    def list_events(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[MeetingSyncEventRecord, ...]:
        rows = [
            event
            for (owner, _), event in self._world.meeting_sync_events.items()
            if owner == principal_id and event.snapshot_id == snapshot_id
        ]
        return tuple(sorted(rows, key=lambda e: e.record_ordinal))

    def get_event(self, principal_id: str, event_id: str) -> MeetingSyncEventRecord | None:
        return self._world.meeting_sync_events.get((principal_id, event_id))

    def _key_matches(
        self,
        rows: Iterable[tuple[tuple[str, str], Any]],
        principal_id: str,
        event: MeetingSyncEventRecord,
    ) -> bool:
        return any(
            owner == principal_id
            and row.calendar_ref == event.calendar_ref
            and row.ical_uid == event.ical_uid
            and row.occurrence_original_start_utc == event.occurrence_original_start_utc
            for (owner, _), row in rows
        )

    def list_staging_sources(self, principal_id: str) -> tuple[str, ...]:
        return tuple(
            sorted(
                {
                    publication.ingest_source_id
                    for (owner, _), publication in self._world.meeting_sync_publications.items()
                    if owner == principal_id
                }
            )
        )

    def list_unbound_events(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[StagedProviderEvent, ...]:
        found = [
            StagedProviderEvent(
                event=event,
                suppressed=self._key_matches(
                    self._world.meeting_provider_key_tombstones.items(), principal_id, event
                ),
            )
            for event in self.list_events(principal_id, snapshot_id)
            if not self._key_matches(
                self._world.meeting_provider_bindings.items(), principal_id, event
            )
        ]

        def order(staged: StagedProviderEvent) -> tuple[str, str, bool, datetime, int]:
            e = staged.event
            original = e.occurrence_original_start_utc
            return (
                e.calendar_ref,
                e.ical_uid,
                original is not None,
                original or datetime.min.replace(tzinfo=UTC),
                e.record_ordinal,
            )

        return tuple(sorted(found, key=order))

    #: The World planes one reconcile item may write; a savepoint restores them.
    _SAVEPOINT_PLANES: Final = (
        "meeting_series",
        "meetings",
        "meeting_history",
        "meeting_series_history",
        "meeting_write_requests",
        "meeting_provider_bindings",
        "meeting_series_provider_bindings",
        "meeting_provider_review_marks",
        "meeting_provider_key_tombstones",
        "meeting_provider_reconciliation_passes",
    )

    def savepoint(self) -> AbstractContextManager[None]:
        return self._savepoint()

    @contextmanager
    def _savepoint(self) -> Iterator[None]:
        saved = {name: dict(getattr(self._world, name)) for name in self._SAVEPOINT_PLANES}
        try:
            yield
        except BaseException:
            for name, rows in saved.items():
                plane = getattr(self._world, name)
                plane.clear()
                plane.update(rows)
            raise

    def _scope(self, principal_id: str, since: datetime) -> list[MeetingRecord]:
        return [
            meeting
            for (owner, _), meeting in self._world.meetings.items()
            if owner == principal_id
            and meeting.status is not MeetingStatus.CANCELLED
            and meeting.start_at >= since
        ]

    def _unreviewed(self, principal_id: str, meeting_id: str) -> bool:
        bound = any(
            owner == principal_id and binding.meeting_id == meeting_id
            for (owner, _), binding in self._world.meeting_provider_bindings.items()
        )
        return not bound and (principal_id, meeting_id) not in (
            self._world.meeting_provider_review_marks
        )

    def list_unreviewed_meetings(
        self,
        principal_id: str,
        *,
        since: datetime,
        after_meeting_id: str | None,
        limit: int,
    ) -> tuple[UnreviewedMeetingRecord, ...]:
        rows = sorted(
            (
                m
                for m in self._scope(principal_id, since)
                if self._unreviewed(principal_id, m.meeting_id)
            ),
            key=lambda m: (m.start_at, m.meeting_id),
        )
        if after_meeting_id is not None:
            anchor = self._world.meetings.get((principal_id, after_meeting_id))
            if anchor is None:
                raise MeetingCursorError()
            position = (anchor.start_at, after_meeting_id)
            rows = [m for m in rows if (m.start_at, m.meeting_id) > position]
        return tuple(
            UnreviewedMeetingRecord(
                meeting_id=m.meeting_id,
                version=m.version,
                title=m.title,
                start_at=m.start_at,
                end_at=m.end_at,
                timezone_name=m.timezone_name,
                meeting_series_id=m.meeting_series_id,
                status=m.status,
            )
            for m in rows[:limit]
        )

    def count_review_scope(self, principal_id: str, *, since: datetime) -> MeetingReviewScopeCounts:
        scope = self._scope(principal_id, since)
        return MeetingReviewScopeCounts(
            in_scope=len(scope),
            unreviewed=sum(1 for m in scope if self._unreviewed(principal_id, m.meeting_id)),
        )

    def insert_review_mark(self, principal_id: str, mark: MeetingProviderReviewMarkRecord) -> bool:
        key = (principal_id, mark.meeting_id)
        if key in self._world.meeting_provider_review_marks:
            return False
        self._world.meeting_provider_review_marks[key] = mark
        return True

    def get_review_mark(
        self, principal_id: str, meeting_id: str
    ) -> MeetingProviderReviewMarkRecord | None:
        return self._world.meeting_provider_review_marks.get((principal_id, meeting_id))

    def list_review_marks(self, principal_id: str) -> tuple[MeetingProviderReviewMarkRecord, ...]:
        rows = [
            mark
            for (owner, _), mark in self._world.meeting_provider_review_marks.items()
            if owner == principal_id
        ]
        return tuple(sorted(rows, key=lambda m: m.meeting_id))

    def insert_reconciliation_pass(
        self, principal_id: str, completed: MeetingProviderReconciliationPassRecord
    ) -> None:
        if principal_id in self._world.meeting_provider_reconciliation_passes:
            raise RepositoryFailureError("the latch is recorded once")
        self._world.meeting_provider_reconciliation_passes[principal_id] = completed

    def get_reconciliation_pass(
        self, principal_id: str
    ) -> MeetingProviderReconciliationPassRecord | None:
        return self._world.meeting_provider_reconciliation_passes.get(principal_id)

    def insert_key_tombstone(
        self, principal_id: str, tombstone: MeetingProviderKeyTombstoneRecord
    ) -> None:
        key = (principal_id, tombstone.binding_id)
        if key in self._world.meeting_provider_key_tombstones:
            raise RepositoryFailureError("one tombstone per deleted binding")
        self._world.meeting_provider_key_tombstones[key] = tombstone

    def list_key_tombstones(
        self,
        principal_id: str,
        calendar_ref: str,
        ical_uid: str,
        occurrence_original_start_utc: datetime | None,
    ) -> tuple[MeetingProviderKeyTombstoneRecord, ...]:
        rows = [
            tombstone
            for (owner, _), tombstone in self._world.meeting_provider_key_tombstones.items()
            if owner == principal_id
            and tombstone.calendar_ref == calendar_ref
            and tombstone.ical_uid == ical_uid
            and tombstone.occurrence_original_start_utc == occurrence_original_start_utc
        ]
        return tuple(sorted(rows, key=lambda t: (t.unbound_at, t.binding_id)))


class _CaptureLifecycle(CaptureLifecycleRepository):
    """The Capture root lifecycle plane over a `World` (CRL-WP-03).

    Reproduces the rules, not the SQL: the owner partition (a foreign root is
    an absent one), the append-only ledger, contiguity checked by projecting
    the history on every read, and the per-Principal key. The fake holds no
    job rows for captures, so suspension and resumption report nothing; the
    job effects are proven on the `database` tier.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def _owned(self, capture_id: str, principal_id: str) -> bool:
        held = self._world.captures.get(capture_id)
        return held is not None and held[0] == principal_id

    def lock_root(self, capture_id: str, *, principal_id: str) -> bool:
        self._world.fail("capture_lifecycle_lock")
        return self._owned(capture_id, principal_id)

    def latest(self, capture_id: str, *, principal_id: str) -> CaptureLifecycleProjection:
        return _fake_lifecycle(self._world, capture_id, principal_id)

    def latest_many(
        self, capture_ids: tuple[str, ...], *, principal_id: str
    ) -> Mapping[str, CaptureLifecycleProjection]:
        return {
            capture_id: _fake_lifecycle(self._world, capture_id, principal_id)
            for capture_id in capture_ids
        }

    def history(
        self, capture_id: str, *, principal_id: str, limit: int
    ) -> tuple[CaptureLifecycleEvent, ...]:
        events = sorted(
            (
                event
                for event in (
                    *self._world.capture_lifecycle_events,
                    *self._world.capture_lifecycle_pending_events,
                )
                if event.capture_id == capture_id and event.owner_principal_id == principal_id
            ),
            key=lambda event: event.lifecycle_revision,
        )
        return tuple(events[-limit:])

    def receipt(self, idempotency_key: str, *, principal_id: str) -> CaptureLifecycleReceipt | None:
        key = (principal_id, idempotency_key)
        pending = self._world.capture_lifecycle_pending_receipts.get(key)
        if pending is not None:
            return pending
        return self._world.capture_lifecycle_receipts.get(key)

    def record_event(self, event: CaptureLifecycleEvent, *, principal_id: str) -> None:
        if event.owner_principal_id != principal_id:
            raise CallerSuppliedPrincipalError("owner_principal_id")
        current = _fake_lifecycle(self._world, event.capture_id, principal_id)
        if event.lifecycle_revision != current.revision + 1:
            raise ValueError("a lifecycle history is contiguous")
        self._world.capture_lifecycle_pending_events.append(event)

    def record_receipt(self, receipt: CaptureLifecycleReceipt, *, principal_id: str) -> None:
        if receipt.owner_principal_id != principal_id:
            raise CallerSuppliedPrincipalError("owner_principal_id")
        key = (principal_id, receipt.idempotency_key)
        if (
            key in self._world.capture_lifecycle_receipts
            or key in self._world.capture_lifecycle_pending_receipts
        ):
            raise CaptureLifecycleKeyConflictError()
        self._world.capture_lifecycle_pending_receipts[key] = receipt

    def suspend_jobs(self, capture_id: str, *, principal_id: str) -> int:
        return 0

    def resume_jobs(
        self,
        capture_id: str,
        *,
        principal_id: str,
        eligibility: Callable[[CaptureProcessingSubject], CaptureProcessingEligibility],
    ) -> CaptureLifecycleJobResumption:
        return CaptureLifecycleJobResumption(resumed=0, still_paused=0)


#: The SQLSTATEs the project-report fake refuses with, as the database does.
_RESTRICT: Final = "23001"
_FOREIGN: Final = "23503"
_UNIQUE: Final = "23505"
_CHECK: Final = "23514"


class _ProjectReports(ProjectReportsRepository):
    """The WP3P project-report tables over the `World` (`ProjectReportsWorld`)."""

    def __init__(self, world: World) -> None:
        self._w = world.project_reports

    @staticmethod
    def _refuse(sqlstate: str, constraint: str | None) -> NoReturn:
        """The database's refusal: its SQLSTATE and constraint (or guard) name."""
        raise ProjectReportsWriteRefusedError(sqlstate, constraint)

    # --- bindings ---------------------------------------------------------------

    def insert_binding_revision(
        self, principal_id: str, revision: ProjectReportBindingRevisionRecord
    ) -> None:
        key = (principal_id, revision.binding_revision_id)
        mine = [other for (owner, _), other in self._w.revisions.items() if owner == principal_id]
        prior_id = revision.supersedes_revision_id
        if prior_id is not None:
            prior = self._w.revisions.get((principal_id, prior_id))
            if prior is None or prior.ingest_source_id != revision.ingest_source_id:
                self._refuse(
                    _RESTRICT, "project_report_binding_revisions_supersede_an_existing_one"
                )
        if key in self._w.revisions:
            self._refuse(_UNIQUE, "project_report_binding_revisions_pkey")
        if prior_id is not None and any(o.supersedes_revision_id == prior_id for o in mine):
            self._refuse(_UNIQUE, "one_binding_revision_supersedes_each")
        if prior_id is None and any(
            o.supersedes_revision_id is None and o.ingest_source_id == revision.ingest_source_id
            for o in mine
        ):
            self._refuse(_UNIQUE, "one_first_binding_revision_per_source")
        self._w.revisions[key] = revision

    def get_binding_revision(
        self, principal_id: str, binding_revision_id: str
    ) -> ProjectReportBindingRevisionRecord | None:
        return self._w.revisions.get((principal_id, binding_revision_id))

    def list_binding_revisions(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[ProjectReportBindingRevisionRecord, ...]:
        rows = [
            revision
            for (owner, _), revision in self._w.revisions.items()
            if owner == principal_id and revision.ingest_source_id == ingest_source_id
        ]
        return tuple(sorted(rows, key=lambda r: (r.recorded_at, r.binding_revision_id)))

    def insert_filter_declarations(
        self, principal_id: str, declarations: Sequence[ProjectReportFilterDeclarationRecord]
    ) -> None:
        for declaration in declarations:
            key = (principal_id, declaration.binding_revision_id, declaration.slug_label)
            if key in self._w.declarations:
                self._refuse(_UNIQUE, "project_report_filter_declarations_pkey")
            if (principal_id, declaration.binding_revision_id) not in self._w.revisions:
                self._refuse(_FOREIGN, "a_filter_declaration_names_a_revision_of_its_principal")
            self._w.declarations[key] = declaration

    def list_filter_declarations(
        self, principal_id: str, binding_revision_id: str
    ) -> tuple[ProjectReportFilterDeclarationRecord, ...]:
        rows = [
            declaration
            for (owner, revision, _), declaration in self._w.declarations.items()
            if owner == principal_id and revision == binding_revision_id
        ]
        return tuple(sorted(rows, key=lambda d: d.slug_label))

    def _check_pointer(self, principal_id: str, binding: ProjectReportBindingRecord) -> None:
        if binding.state is ProjectReportBindingState.ACTIVE and any(
            owner == principal_id
            and other.ingest_source_id != binding.ingest_source_id
            and other.project_id == binding.project_id
            and other.state is ProjectReportBindingState.ACTIVE
            for (owner, _), other in self._w.bindings.items()
        ):
            self._refuse(_UNIQUE, "one_active_project_report_binding_per_project")
        revision = self._w.revisions.get((principal_id, binding.binding_revision_id))
        if revision is None or (
            revision.ingest_source_id,
            revision.project_id,
            revision.state,
        ) != (binding.ingest_source_id, binding.project_id, binding.state):
            self._refuse(_FOREIGN, "a_binding_equals_the_revision_it_names")

    def insert_binding(self, principal_id: str, binding: ProjectReportBindingRecord) -> None:
        key = (principal_id, binding.ingest_source_id)
        if any(
            owner == principal_id and other.supersedes_revision_id == binding.binding_revision_id
            for (owner, _), other in self._w.revisions.items()
        ):
            self._refuse(_RESTRICT, "project_report_bindings_name_an_unsuperseded_revision")
        if key in self._w.bindings:
            self._refuse(_UNIQUE, "project_report_bindings_pkey")
        self._check_pointer(principal_id, binding)
        self._w.bindings[key] = binding

    def move_binding(self, principal_id: str, binding: ProjectReportBindingRecord) -> None:
        key = (principal_id, binding.ingest_source_id)
        current = self._w.bindings.get(key)
        if current is None:
            raise RepositoryFailureError
        if binding.binding_revision_id != current.binding_revision_id:
            revision = self._w.revisions.get((principal_id, binding.binding_revision_id))
            if revision is None or revision.supersedes_revision_id != current.binding_revision_id:
                # The database's guard raises without naming a constraint.
                self._refuse(_RESTRICT, None)
        self._check_pointer(principal_id, binding)
        self._w.bindings[key] = binding

    def get_binding(
        self, principal_id: str, ingest_source_id: str
    ) -> ProjectReportBindingRecord | None:
        return self._w.bindings.get((principal_id, ingest_source_id))

    def list_bindings(
        self, principal_id: str, *, active_only: bool = False
    ) -> tuple[ProjectReportBindingRecord, ...]:
        rows = [
            binding
            for (owner, _), binding in self._w.bindings.items()
            if owner == principal_id
            and (not active_only or binding.state is ProjectReportBindingState.ACTIVE)
        ]
        return tuple(sorted(rows, key=lambda b: b.ingest_source_id))

    # --- Layer A ----------------------------------------------------------------

    def insert_snapshot(
        self,
        principal_id: str,
        snapshot: ProjectReportSnapshotRecord,
        rows: Sequence[ProjectReportRowRecord],
    ) -> None:
        key = (principal_id, snapshot.snapshot_id)
        if snapshot.reconstruction_sha256 != snapshot.file_sha256:
            self._refuse(_CHECK, "a_report_snapshot_reconstructs_its_file")
        if key in self._w.snapshots:
            self._refuse(_UNIQUE, "project_report_snapshots_pkey")
        ordinals = [row.row_ordinal for row in rows]
        if any(o < 1 for o in ordinals):
            self._refuse(_CHECK, "a_report_row_ordinal_is_positive")
        if len(set(ordinals)) != len(ordinals):
            self._refuse(_UNIQUE, "project_report_rows_pkey")
        self._w.snapshots[key] = snapshot
        self._w.rows[key] = tuple(sorted(rows, key=lambda r: r.row_ordinal))

    def get_snapshot(
        self, principal_id: str, snapshot_id: str
    ) -> ProjectReportSnapshotRecord | None:
        return self._w.snapshots.get((principal_id, snapshot_id))

    def list_rows(self, principal_id: str, snapshot_id: str) -> tuple[ProjectReportRowRecord, ...]:
        return self._w.rows.get((principal_id, snapshot_id), ())

    # --- derivations ------------------------------------------------------------

    def insert_derivation(
        self,
        principal_id: str,
        derivation: ProjectReportDerivationRecord,
        *,
        row_roles: Sequence[ProjectReportRowRoleRecord] = (),
        lines: Sequence[ProjectReportLineRecord] = (),
        stated_totals: Sequence[ProjectReportStatedTotalRecord] = (),
    ) -> None:
        key = (principal_id, derivation.derivation_id)
        mine = [d for (owner, _), d in self._w.derivations.items() if owner == principal_id]
        prior_id = derivation.supersedes_derivation_id
        if prior_id is not None:
            prior = self._w.derivations.get((principal_id, prior_id))
            if prior is None or prior.snapshot_id != derivation.snapshot_id:
                self._refuse(_RESTRICT, "project_report_derivations_supersede_an_existing_one")
        self._check_derivation(derivation)
        if (prior_id is None) != (derivation.trigger is ProjectReportDerivationTrigger.INGEST):
            self._refuse(_CHECK, "only_a_first_derivation_is_an_ingest")
        if key in self._w.derivations:
            self._refuse(_UNIQUE, "project_report_derivations_pkey")
        if prior_id is not None and any(d.supersedes_derivation_id == prior_id for d in mine):
            self._refuse(_UNIQUE, "one_derivation_supersedes_each")
        if prior_id is None and any(
            d.supersedes_derivation_id is None and d.snapshot_id == derivation.snapshot_id
            for d in mine
        ):
            self._refuse(_UNIQUE, "one_first_derivation_per_report_snapshot")
        snapshot = self._w.snapshots.get((principal_id, derivation.snapshot_id))
        if snapshot is None or snapshot.ingest_source_id != derivation.ingest_source_id:
            self._refuse(_FOREIGN, "a_derivation_names_a_report_snapshot_of_its_source")
        revision = self._w.revisions.get((principal_id, derivation.binding_revision_id))
        if revision is None or (revision.ingest_source_id, revision.project_id) != (
            derivation.ingest_source_id,
            derivation.project_id,
        ):
            self._refuse(_FOREIGN, "a_derivation_names_a_binding_revision_of_its_source")
        self._w.derivations[key] = derivation
        self._store_children(principal_id, derivation, row_roles, lines, stated_totals)

    def insert_derivation_rows(
        self,
        principal_id: str,
        derivation_id: str,
        *,
        row_roles: Sequence[ProjectReportRowRoleRecord] = (),
        lines: Sequence[ProjectReportLineRecord] = (),
        stated_totals: Sequence[ProjectReportStatedTotalRecord] = (),
    ) -> None:
        named = [r.derivation_id for r in row_roles] + [line.derivation_id for line in lines]
        named += [total.derivation_id for total in stated_totals]
        if any(name != derivation_id for name in named):
            raise ValueError("every row of a derivation names that derivation")
        key = (principal_id, derivation_id)
        derivation = self._w.derivations.get(key)
        if derivation is None:
            self._refuse(_FOREIGN, "a_row_role_names_a_derivation_of_its_snapshot")
        if self._w.row_roles.get(key) or self._w.lines.get(key) or self._w.stated_totals.get(key):
            self._refuse(_UNIQUE, "project_report_row_roles_pkey")
        self._store_children(principal_id, derivation, row_roles, lines, stated_totals)

    def _store_children(
        self,
        principal_id: str,
        derivation: ProjectReportDerivationRecord,
        row_roles: Sequence[ProjectReportRowRoleRecord],
        lines: Sequence[ProjectReportLineRecord],
        stated_totals: Sequence[ProjectReportStatedTotalRecord],
    ) -> None:
        key = (principal_id, derivation.derivation_id)
        # The children, statement by statement as the repository sends them:
        # every row role, then every line, every value, every stated total.
        roles = self._check_row_roles(principal_id, derivation, row_roles)
        self._check_lines(principal_id, derivation, lines, roles)
        self._check_line_values(lines)
        self._check_stated_totals(stated_totals, roles)
        self._w.row_roles[key] = tuple(sorted(row_roles, key=lambda r: r.row_ordinal))
        self._w.lines[key] = tuple(sorted(lines, key=lambda line: line.row_ordinal))
        self._w.stated_totals[key] = tuple(
            sorted(stated_totals, key=lambda t: (t.row_ordinal, t.column_index))
        )

    def _check_derivation(self, derivation: ProjectReportDerivationRecord) -> None:
        """The quarantine CHECKs of a derivation row, in the server's (name) order."""
        quarantined = derivation.state is ProjectReportDerivationState.QUARANTINED
        if (derivation.completeness_class is None) != quarantined:
            self._refuse(_CHECK, "a_classified_derivation_names_its_completeness")
        unknown = derivation.quarantine_reason is (
            ProjectReportQuarantineReason.UNKNOWN_HEADER_SIGNATURE
        )
        if (derivation.record_family is None) != unknown:
            self._refuse(_CHECK, "a_derivation_names_its_adapter_unless_its_signature_is_unknown")
        if (derivation.reconciliation is None) != quarantined:
            self._refuse(_CHECK, "a_derivation_reconciliation_is_an_object_when_classified")
        names = set(derivation.role_counts)
        if (quarantined and names != {"unclassified"}) or (
            not quarantined and not names <= {role.value for role in ProjectReportRowRole}
        ):
            self._refuse(_CHECK, "a_derivation_role_counts_name_its_roles")
        if quarantined != (derivation.quarantine_reason is not None):
            self._refuse(_CHECK, "a_quarantined_derivation_names_its_reason")

    def _check_row_roles(
        self,
        principal_id: str,
        derivation: ProjectReportDerivationRecord,
        row_roles: Sequence[ProjectReportRowRoleRecord],
    ) -> dict[int, ProjectReportRowRoleRecord]:
        raw = {
            row.row_ordinal for row in self._w.rows.get((principal_id, derivation.snapshot_id), ())
        }
        seen: dict[int, ProjectReportRowRoleRecord] = {}
        for role in row_roles:
            if any(
                level not in (1, 2) or type(ordinal) is not int or ordinal < 1
                for level, _key, ordinal in role.group_path
            ):
                self._refuse(_CHECK, "a_row_role_group_path_steps_are_level_key_and_header")
            header = role.row_role in (
                ProjectReportRowRole.GROUP_HEADER,
                ProjectReportRowRole.GROUPING_ONLY,
            )
            if (role.group_level is not None) != header or (role.group_key is not None) != header:
                self._refuse(_CHECK, "a_row_role_header_names_its_level_and_key")
            if role.row_ordinal < 1:
                self._refuse(_CHECK, "a_row_role_ordinal_is_positive")
            if role.parent_header_ordinal is not None and not (
                1 <= role.parent_header_ordinal < role.row_ordinal
            ):
                self._refuse(_CHECK, "a_row_role_parent_header_precedes_it")
            if role.row_reason is not None and role.row_role is not ProjectReportRowRole.MALFORMED:
                self._refuse(_CHECK, "a_row_role_reason_is_a_malformed_width")
            if role.row_ordinal in seen:
                self._refuse(_UNIQUE, "project_report_row_roles_pkey")
            if role.derivation_id != derivation.derivation_id or (
                role.snapshot_id != derivation.snapshot_id
            ):
                self._refuse(_FOREIGN, "a_row_role_names_a_derivation_of_its_snapshot")
            if role.row_ordinal not in raw:
                self._refuse(_FOREIGN, "a_row_role_names_a_raw_row_of_its_snapshot")
            seen[role.row_ordinal] = role
        return seen

    def _check_lines(
        self,
        principal_id: str,
        derivation: ProjectReportDerivationRecord,
        lines: Sequence[ProjectReportLineRecord],
        roles: Mapping[int, ProjectReportRowRoleRecord],
    ) -> None:
        seen: set[int] = set()
        for line in lines:
            if line.row_ordinal in seen:
                self._refuse(_UNIQUE, "project_report_lines_pkey")
            seen.add(line.row_ordinal)
            role = roles.get(line.row_ordinal)
            if role is None or role.row_role is not ProjectReportRowRole.DETAIL:
                self._refuse(_FOREIGN, "a_report_line_names_a_detail_row_of_its_derivation")
            if (line.project_id, line.record_family, line.family_view) != (
                derivation.project_id,
                derivation.record_family,
                derivation.family_view,
            ):
                self._refuse(_FOREIGN, "a_report_line_names_a_derivation_of_its_view")
            if line.record_id is not None:
                record = self._w.records.get((principal_id, line.record_id))
                if record is None or (record.project_id, record.record_family) != (
                    line.project_id,
                    line.record_family,
                ):
                    self._refuse(_FOREIGN, "a_report_line_names_a_record_of_its_project")

    def _check_line_values(self, lines: Sequence[ProjectReportLineRecord]) -> None:
        """The value-kind CHECKs (name order), then the key, line by line."""
        texts = (ProjectReportValueKind.TEXT, ProjectReportValueKind.IDENTIFIER)
        for line in lines:
            seen: set[str] = set()
            for value in line.values:
                if (
                    value.value_kind in texts
                    and value.value is not None
                    and (value.value != value.raw_text)
                ):
                    self._refuse(_CHECK, "a_line_text_value_is_its_raw_text")
                if (value.value is not None) != (
                    value.raw_text != "" and value.value_reason is None
                ):
                    self._refuse(_CHECK, "a_line_value_is_typed_exactly_when_its_text_parses")
                if value.value_reason is not None and value.raw_text == "":
                    self._refuse(_CHECK, "a_line_value_reason_needs_its_text")
                if value.field_key in seen:
                    self._refuse(_UNIQUE, "project_report_line_values_pkey")
                seen.add(value.field_key)

    def _check_stated_totals(
        self,
        stated_totals: Sequence[ProjectReportStatedTotalRecord],
        roles: Mapping[int, ProjectReportRowRoleRecord],
    ) -> None:
        """The scope and outcome CHECKs (name order), the key, then the total row."""
        outcome = ProjectReportReconciliationOutcome
        seen: set[tuple[int, int]] = set()
        for total in stated_totals:
            if total.outcome is outcome.BOTH_EMPTY and (
                total.value is not None or total.computed_value is not None
            ):
                self._refuse(_CHECK, "a_both_empty_stated_total_holds_no_value")
            # SQL three-valued logic: a NULL sum beside a stated value passes.
            if total.outcome is outcome.MATCH and (
                total.value is None
                or (total.computed_value is not None and total.computed_value != total.value)
            ):
                self._refuse(_CHECK, "a_matched_stated_total_equals_its_sum")
            # Every operand is NOT NULL-tested, so a NULL value or sum is refused.
            if total.outcome is outcome.MATCH_WITHIN_ROUNDING and (
                total.scope is not ProjectReportTotalScope.GRAND
                or total.value is None
                or total.computed_value is None
                or total.computed_value == total.value
            ):
                self._refuse(_CHECK, "a_rounded_stated_total_is_an_inexact_grand_sum")
            if (total.additivity.value == "additive") != (total.outcome is not outcome.NOT_CHECKED):
                self._refuse(_CHECK, "a_stated_total_is_checked_exactly_when_additive")
            group = total.scope is ProjectReportTotalScope.GROUP
            if (
                (total.group_level is not None) != group
                or (total.group_key is not None) != group
                or total.group_level not in (None, 1, 2)
            ):
                self._refuse(_CHECK, "a_stated_total_names_its_group_exactly_in_group_scope")
            if total.row_role not in (
                ProjectReportRowRole.GRAND_TOTAL,
                ProjectReportRowRole.GROUP_HEADER,
            ):
                self._refuse(_CHECK, "a_stated_total_row_is_a_total_row")
            if (total.scope is ProjectReportTotalScope.GRAND) != (
                total.row_role is ProjectReportRowRole.GRAND_TOTAL
            ):
                self._refuse(_CHECK, "a_stated_total_scope_matches_its_row")
            if total.outcome is outcome.NOT_CHECKED and total.computed_value is not None:
                self._refuse(_CHECK, "an_unchecked_stated_total_holds_no_sum")
            key = (total.row_ordinal, total.column_index)
            if key in seen:
                self._refuse(_UNIQUE, "project_report_stated_totals_pkey")
            seen.add(key)
            role = roles.get(total.row_ordinal)
            if role is None or role.row_role is not total.row_role:
                self._refuse(_FOREIGN, "a_stated_total_names_a_total_row_of_its_derivation")

    def get_derivation(
        self, principal_id: str, derivation_id: str
    ) -> ProjectReportDerivationRecord | None:
        return self._w.derivations.get((principal_id, derivation_id))

    def _current(self, principal_id: str) -> list[ProjectReportDerivationRecord]:
        mine = [d for (owner, _), d in self._w.derivations.items() if owner == principal_id]
        superseded = {d.supersedes_derivation_id for d in mine}
        return [d for d in mine if d.derivation_id not in superseded]

    def current_derivation(
        self, principal_id: str, snapshot_id: str
    ) -> ProjectReportDerivationRecord | None:
        found = [d for d in self._current(principal_id) if d.snapshot_id == snapshot_id]
        return found[0] if found else None

    def list_current_derivations(
        self,
        principal_id: str,
        *,
        ingest_source_id: str | None = None,
        state: ProjectReportDerivationState | None = None,
    ) -> tuple[ProjectReportDerivationRecord, ...]:
        rows = [
            d
            for d in self._current(principal_id)
            if (ingest_source_id is None or d.ingest_source_id == ingest_source_id)
            and (state is None or d.state is state)
        ]
        return tuple(sorted(rows, key=lambda d: d.snapshot_id))

    def list_row_roles(
        self, principal_id: str, derivation_id: str
    ) -> tuple[ProjectReportRowRoleRecord, ...]:
        return self._w.row_roles.get((principal_id, derivation_id), ())

    def list_lines(
        self, principal_id: str, derivation_id: str
    ) -> tuple[ProjectReportLineRecord, ...]:
        return tuple(
            replace(line, values=tuple(sorted(line.values, key=lambda v: v.field_key)))
            for line in self._w.lines.get((principal_id, derivation_id), ())
        )

    def list_stated_totals(
        self, principal_id: str, derivation_id: str
    ) -> tuple[ProjectReportStatedTotalRecord, ...]:
        return self._w.stated_totals.get((principal_id, derivation_id), ())

    # --- records and cross-checks -----------------------------------------------

    def get_or_create_record(self, principal_id: str, entry: ProjectReportRecordEntry) -> str:
        for (owner, _), record in self._w.records.items():
            if owner == principal_id and (
                record.project_id,
                record.record_family,
                record.identity_key,
                record.identity_version,
            ) == (
                entry.project_id,
                entry.record_family,
                entry.identity_key,
                entry.identity_version,
            ):
                return record.record_id
        key = (principal_id, entry.record_id)
        if key in self._w.records:
            self._refuse(_UNIQUE, "project_report_records_pkey")
        self._w.records[key] = entry
        return entry.record_id

    def get_record(self, principal_id: str, record_id: str) -> ProjectReportRecordEntry | None:
        return self._w.records.get((principal_id, record_id))

    def insert_cross_check(self, principal_id: str, check: ProjectReportCrossCheckRecord) -> None:
        key = (principal_id, check.check_kind, check.left_derivation_id, check.right_derivation_id)
        left = self._w.derivations.get((principal_id, check.left_derivation_id))
        right = self._w.derivations.get((principal_id, check.right_derivation_id))
        if check.check_kind == PROJECT_REPORT_CROSS_CHECK_KIND and (
            (left is not None and left.family_view is not ProjectReportFamilyView.BUYOUT_SUMMARY)
            or (
                right is not None
                and right.family_view is not ProjectReportFamilyView.RECONCILIATION
            )
        ):
            self._refuse(_RESTRICT, "project_report_cross_checks_keep_their_roles")
        if check.left_derivation_id == check.right_derivation_id:
            self._refuse(_CHECK, "a_cross_check_names_two_derivations")
        outcome = ProjectReportReconciliationOutcome
        # SQL three-valued logic: a NULL right side beside a left value passes.
        if check.outcome is outcome.MATCH and (
            check.left_value is None
            or (check.right_value is not None and check.left_value != check.right_value)
        ):
            self._refuse(_CHECK, "a_matched_cross_check_agrees")
        if check.outcome in (outcome.BOTH_EMPTY, outcome.NOT_CHECKED) and (
            check.left_value is not None or check.right_value is not None
        ):
            self._refuse(_CHECK, "an_unchecked_cross_check_holds_no_value")
        if key in self._w.cross_checks:
            self._refuse(_UNIQUE, "project_report_cross_checks_pkey")
        for side, name in ((left, "left"), (right, "right")):
            if side is None or side.project_id != check.project_id:
                self._refuse(_FOREIGN, f"a_cross_check_{name}_names_a_derivation_of_its_project")
        self._w.cross_checks[key] = check

    def list_cross_checks(
        self, principal_id: str, project_id: str
    ) -> tuple[ProjectReportCrossCheckRecord, ...]:
        rows = [
            check
            for (owner, *_), check in self._w.cross_checks.items()
            if owner == principal_id and check.project_id == project_id
        ]
        return tuple(
            sorted(rows, key=lambda c: (c.check_kind, c.left_derivation_id, c.right_derivation_id))
        )


_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _ascii_lower(text: str) -> str:
    """`lower()` as a C-locale cluster folds it: the ASCII letters only.

    This emulates a C-locale cluster. A UTF-8 cluster also folds non-ASCII
    letters; only ASCII folding is contractual (ruling F1-4).
    """
    return text.translate(_ASCII_LOWER)


class _ProjectReportReads(ProjectReportReadsRepository):
    """The WP4P project-report reads over the `World` (`ProjectReportsWorld`).

    Parity with `SqlProjectReportReadsRepository` (held by
    `tests/database/test_project_report_reads_fake_parity.py`): derivations only
    through "current" (nothing supersedes them); a line answered only with its
    own `detail` row role; the labels from each snapshot's earliest-first-seen
    path; the current active revision's declaration per slug; versions in
    series order, then the D10 order; every filter, the keyset and every order
    as the statements apply them. The lifecycle rows (snapshot status, first
    seen, paths) come from the unit's `ingestion`, which only an ingestion
    world (`IngestUnitOfWork`) models; the plain `FakeUnitOfWork` refuses it
    as soon as a derivation needs it.
    """

    def __init__(self, world: World, ingestion: Callable[[], IngestionRepository]) -> None:
        self._w = world.project_reports
        self._ingestion = ingestion

    def _current(self, principal_id: str) -> dict[str, ProjectReportDerivationRecord]:
        mine = [d for (owner, _), d in self._w.derivations.items() if owner == principal_id]
        superseded = {d.supersedes_derivation_id for d in mine}
        return {d.derivation_id: d for d in mine if d.derivation_id not in superseded}

    def list_report_versions(
        self,
        principal_id: str,
        *,
        project_ids: Sequence[str] | None = None,
        record_family: ProjectReportRecordFamily | None = None,
    ) -> tuple[ProjectReportVersionRecord, ...]:
        ingestion = self._ingestion()
        found: list[ProjectReportVersionRecord] = []
        for derivation in self._current(principal_id).values():
            if project_ids is not None and derivation.project_id not in project_ids:
                continue
            if record_family is not None and derivation.record_family is not record_family:
                continue
            lifecycle = ingestion.get_snapshot(principal_id, derivation.snapshot_id)
            head = self._w.snapshots.get((principal_id, derivation.snapshot_id))
            revision = self._w.revisions.get((principal_id, derivation.binding_revision_id))
            if (
                lifecycle is None
                or lifecycle.status is not IngestSnapshotStatus.INGESTED
                or head is None
                or revision is None
            ):
                continue
            paths = ingestion.list_paths_of_snapshot(principal_id, derivation.snapshot_id)
            labels = report_filename_labels(paths[0].relative_path if paths else "")
            found.append(
                ProjectReportVersionRecord(
                    series_id=report_series_id(
                        principal_id,
                        derivation.ingest_source_id,
                        labels.slug_label,
                        head.header_signature,
                    ),
                    snapshot_id=derivation.snapshot_id,
                    derivation_id=derivation.derivation_id,
                    ingest_source_id=derivation.ingest_source_id,
                    project_id=derivation.project_id,
                    binding_revision_id=derivation.binding_revision_id,
                    state=derivation.state,
                    quarantine_reason=derivation.quarantine_reason,
                    record_family=derivation.record_family,
                    family_view=derivation.family_view,
                    adapter_version=derivation.adapter_version,
                    identity_version=derivation.identity_version,
                    status_map_version=derivation.status_map_version,
                    completeness_class=derivation.completeness_class,
                    reconciliation=None
                    if derivation.reconciliation is None
                    else dict(derivation.reconciliation),
                    header_signature=head.header_signature,
                    first_seen_at=lifecycle.first_seen_at,
                    date_label=labels.date_label,
                    slug_label=labels.slug_label,
                    currency=revision.currency,
                    declared_project_number=revision.declared_project_number,
                    filter_declared_at=None
                    if labels.slug_label is None
                    else self._declared(
                        principal_id, derivation.ingest_source_id, labels.slug_label
                    ),
                )
            )
        series: dict[str, list[ProjectReportVersionRecord]] = {}
        for version in found:
            series.setdefault(version.series_id, []).append(version)
        ordered = sorted(
            series.items(), key=lambda item: (min(v.first_seen_at for v in item[1]), item[0])
        )
        return tuple(
            version
            for _key, members in ordered
            for version in sorted(
                members,
                key=lambda v: report_version_order_key(
                    ReportVersionRef(v.snapshot_id, v.date_label, v.first_seen_at)
                ),
            )
        )

    def _declared(self, principal_id: str, source_id: str, slug: str) -> datetime | None:
        binding = self._w.bindings.get((principal_id, source_id))
        if binding is None or binding.state is not ProjectReportBindingState.ACTIVE:
            return None
        declaration = self._w.declarations.get((principal_id, binding.binding_revision_id, slug))
        return None if declaration is None else declaration.declared_at

    def _read_lines(
        self, principal_id: str, derivation_ids: Collection[str]
    ) -> list[ProjectReportReadLine]:
        current = self._current(principal_id)
        answered: list[ProjectReportReadLine] = []
        for derivation_id in derivation_ids:
            derivation = current.get(derivation_id)
            if derivation is None:
                continue
            roles = {
                role.row_ordinal: role
                for role in self._w.row_roles.get((principal_id, derivation_id), ())
                if role.row_role is ProjectReportRowRole.DETAIL
            }
            for line in self._w.lines.get((principal_id, derivation_id), ()):
                role = roles.get(line.row_ordinal)
                if role is None:
                    continue
                record = (
                    None
                    if line.record_id is None
                    else self._w.records.get((principal_id, line.record_id))
                )
                answered.append(
                    ProjectReportReadLine(
                        derivation_id=derivation_id,
                        snapshot_id=derivation.snapshot_id,
                        row_ordinal=line.row_ordinal,
                        record_family=line.record_family,
                        family_view=line.family_view,
                        line_kind=line.line_kind,
                        identity_state=line.identity_state,
                        observation_state=line.observation_state,
                        record_id=line.record_id,
                        identity_key=None if record is None else record.identity_key,
                        degraded_reasons=line.degraded_reasons,
                        status_raw=line.status_raw,
                        status_class=line.status_class,
                        identifier_prefix=line.identifier_prefix,
                        identifier_numeric_suffix=line.identifier_numeric_suffix,
                        group_path=role.group_path,
                        values=tuple(sorted(line.values, key=lambda v: v.field_key)),
                    )
                )
        return answered

    @staticmethod
    def _value(line: ProjectReportReadLine, field_key: str) -> object:
        return next((v.value for v in line.values if v.field_key == field_key), None)

    def _admits(self, line: ProjectReportReadLine, query: ProjectReportLineQuery) -> bool:
        if query.status_classes and line.status_class not in query.status_classes:
            return False
        if query.statuses and line.status_raw not in query.statuses:
            return False
        if query.date_field is not None and (
            query.date_from is not None or query.date_to is not None
        ):
            day = self._value(line, query.date_field)
            if not isinstance(day, date):
                return False
            if query.date_from is not None and day < query.date_from:
                return False
            if query.date_to is not None and day > query.date_to:
                return False
        if query.rfi_terms and not any(
            line.identifier_numeric_suffix == term.suffix
            and (
                term.prefix is None
                or line.identifier_prefix == report_normalize_rfi_prefix(term.prefix)
            )
            for term in query.rfi_terms
        ):
            return False
        if query.identifiers and not any(
            self._value(line, term.field_key) == term.value for term in query.identifiers
        ):
            return False
        if query.group_keys and not any(step[1] in query.group_keys for step in line.group_path):
            return False
        if query.text is not None:
            # Ruling R1-08: PostgreSQL's `lower()` on both sides, as a C-locale
            # cluster folds it (this emulates a C-locale cluster): the ASCII
            # letters only, so a non-ASCII letter matches as written. Only
            # ASCII folding is contractual (ruling F1-4).
            needle = _ascii_lower(query.text)
            return any(
                v.field_key in query.text_fields
                and isinstance(v.value, str)
                and needle in _ascii_lower(v.value)
                for v in line.values
            )
        return True

    def query_lines(
        self, principal_id: str, query: ProjectReportLineQuery
    ) -> tuple[ProjectReportReadLine, ...]:
        if not query.derivation_ids or query.limit < 1:
            return ()
        order = {d: index for index, d in reversed(list(enumerate(query.derivation_ids)))}
        lines = [
            line
            for line in self._read_lines(principal_id, set(query.derivation_ids))
            if (query.after is None or (order[line.derivation_id], line.row_ordinal) > query.after)
            and self._admits(line, query)
        ]
        lines.sort(key=lambda line: (order[line.derivation_id], line.row_ordinal))
        return tuple(lines[: query.limit])

    def lines_of_records(
        self, principal_id: str, record_ids: Sequence[str]
    ) -> tuple[ProjectReportReadLine, ...]:
        wanted = set(record_ids)
        lines = [
            line
            for line in self._read_lines(principal_id, set(self._current(principal_id)))
            if line.record_id in wanted
        ]
        return tuple(
            sorted(
                lines, key=lambda line: (line.record_id or "", line.snapshot_id, line.row_ordinal)
            )
        )

    def stated_totals_of(
        self, principal_id: str, derivation_ids: Sequence[str]
    ) -> tuple[ProjectReportStatedTotalRecord, ...]:
        current = self._current(principal_id)
        totals = [
            total
            for derivation_id in set(derivation_ids)
            if derivation_id in current
            for total in self._w.stated_totals.get((principal_id, derivation_id), ())
        ]
        return tuple(sorted(totals, key=lambda t: (t.derivation_id, t.row_ordinal, t.column_index)))

    def cross_checks_of(
        self, principal_id: str, derivation_ids: Sequence[str]
    ) -> tuple[ProjectReportCrossCheckRecord, ...]:
        current = set(self._current(principal_id))
        named = set(derivation_ids)
        rows = [
            check
            for (owner, *_), check in self._w.cross_checks.items()
            if owner == principal_id
            and (check.left_derivation_id in named or check.right_derivation_id in named)
            # Ruling A4: both sides current, else the check is stale.
            and check.left_derivation_id in current
            and check.right_derivation_id in current
        ]
        return tuple(
            sorted(rows, key=lambda c: (c.check_kind, c.left_derivation_id, c.right_derivation_id))
        )

    def rfi_candidates(
        self, principal_id: str, derivation_ids: Sequence[str], suffixes: Sequence[int]
    ) -> tuple[ProjectReportRfiCandidate, ...]:
        current = self._current(principal_id)
        wanted = set(suffixes)
        found = [
            ProjectReportRfiCandidate(
                derivation_id=line.derivation_id,
                row_ordinal=line.row_ordinal,
                prefix=line.identifier_prefix,
                suffix=line.identifier_numeric_suffix,
                record_id=line.record_id,
            )
            for derivation_id in set(derivation_ids)
            if derivation_id in current
            for line in self._w.lines.get((principal_id, derivation_id), ())
            if line.record_family is ProjectReportRecordFamily.RFIS
            and line.identifier_numeric_suffix is not None
            and line.identifier_numeric_suffix in wanted
        ]
        return tuple(sorted(found, key=lambda c: (c.derivation_id, c.row_ordinal)))

    def find_records(
        self,
        principal_id: str,
        project_id: str,
        record_family: ProjectReportRecordFamily,
        identity_key: str,
    ) -> tuple[ProjectReportRecordEntry, ...]:
        found = [
            record
            for (owner, _), record in self._w.records.items()
            if owner == principal_id
            and record.project_id == project_id
            and record.record_family is record_family
            and record.identity_key == identity_key
        ]
        return tuple(sorted(found, key=lambda r: (r.identity_version, r.record_id)))


class _UnmodelledPlane:
    """A repository a FAST `World` does not model; any use is a test defect."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, item: str) -> object:
        raise NotImplementedError(f"the FAST world does not model {self._name}.{item}")


class _OwnerAddressesOnly(_UnmodelledPlane):
    """Communications in a FAST world: no mail, so the owner has no addresses.

    PREPLOOP WP3's planner reads the owner's addresses to drop the owner from a
    Meeting's attendees; every other communications read stays unmodelled.
    """

    def context_self_addresses(
        self, principal_id: str, *, limit: int
    ) -> CommunicationSelfAddresses:
        return CommunicationSelfAddresses(addresses=(), total=0, verified=False)


class _MeetingPrep(MeetingPrepRepository):
    """PREPLOOP WP2/WP3 prep plans, runs and the ledger over a `World` (FAST tier only)."""

    def __init__(self, world: World) -> None:
        self._world = world

    def _plans(self, principal_id: str) -> list[PrepPlanRecord]:
        return [r for owner, r in self._world.prep_plans if owner == principal_id]

    def _runs(self, principal_id: str) -> list[PrepRunRecord]:
        return [r for owner, r in self._world.prep_runs if owner == principal_id]

    def latest_plan(self, principal_id: str, meeting_id: str) -> PrepPlanRecord | None:
        found = [r for r in self._plans(principal_id) if r.meeting_id == meeting_id]
        return max(found, key=lambda r: r.version_number, default=None)

    def read_plan(
        self, principal_id: str, plan_id: str, version_number: int | None = None
    ) -> PrepPlanRecord | None:
        found = [
            r
            for r in self._plans(principal_id)
            if r.plan_id == plan_id and version_number in (None, r.version_number)
        ]
        return max(found, key=lambda r: r.version_number, default=None)

    def insert_plan(self, principal_id: str, record: PrepPlanRecord) -> None:
        self._world.prep_plans.append((principal_id, record))

    def run_by_content(
        self, principal_id: str, meeting_id: str, content_sha256: str
    ) -> PrepRunRecord | None:
        for run in self._runs(principal_id):
            if run.meeting_id == meeting_id and run.content_sha256 == content_sha256:
                return run
        return None

    def insert_run(
        self, principal_id: str, run: PrepRunRecord, items: Sequence[PrepItemRecord]
    ) -> None:
        self._world.prep_runs.append((principal_id, run))
        self._world.prep_items.extend((principal_id, item) for item in items)

    def list_runs(
        self, principal_id: str, meeting_id: str, *, limit: int
    ) -> tuple[PrepRunRecord, ...]:
        found = [r for r in self._runs(principal_id) if r.meeting_id == meeting_id]
        return tuple(sorted(found, key=lambda r: (r.created_at, r.run_id), reverse=True)[:limit])

    def list_items(self, principal_id: str, run_ids: Sequence[str]) -> tuple[PrepItemRecord, ...]:
        wanted = set(run_ids)
        found = [i for owner, i in self._world.prep_items if owner == principal_id]
        return tuple(
            sorted((i for i in found if i.run_id in wanted), key=lambda i: (i.run_id, i.ordinal))
        )

    def existing_records(
        self, principal_id: str, kind: str, record_ids: Sequence[str]
    ) -> frozenset[str]:
        # Only Meetings are modelled here; every other kind is absent in a FAST world.
        if kind != "meeting":
            return frozenset()
        return frozenset(i for i in record_ids if (principal_id, i) in self._world.meetings)

    def extractions(
        self,
        principal_id: str,
        versions: Sequence[tuple[str, str]],
        *,
        model: str,
        prompt_version: str,
        extractor_version: str,
    ) -> dict[tuple[str, str], PrepExtractionRecord]:
        wanted = set(versions)
        return {
            (r.source, r.source_version_id): r
            for owner, r in self._world.prep_extractions
            if owner == principal_id
            and (r.source, r.source_version_id) in wanted
            and (r.model, r.prompt_version, r.extractor_version)
            == (model, prompt_version, extractor_version)
        }

    def _held_extraction(self, principal_id: str, record: PrepExtractionRecord) -> int | None:
        key = (
            record.source,
            record.source_version_id,
            record.model,
            record.prompt_version,
            record.extractor_version,
        )
        for index, (owner, r) in enumerate(self._world.prep_extractions):
            if owner == principal_id and key == (
                r.source,
                r.source_version_id,
                r.model,
                r.prompt_version,
                r.extractor_version,
            ):
                return index
        return None

    def insert_extraction(self, principal_id: str, record: PrepExtractionRecord) -> bool:
        index = self._held_extraction(principal_id, record)
        if index is None:
            self._world.prep_extractions.append((principal_id, record))
            return True
        held = self._world.prep_extractions[index][1]
        if held.state == "complete":
            return False
        self._world.prep_extractions[index] = (
            principal_id,
            replace(record, extraction_id=held.extraction_id, attempts=held.attempts + 1),
        )
        return True

    def record_extraction_failure(
        self, principal_id: str, record: PrepExtractionRecord, *, max_attempts: int
    ) -> str | None:
        index = self._held_extraction(principal_id, record)
        if index is None:
            state = "gave_up" if max_attempts <= 1 else "failed"
            self._world.prep_extractions.append(
                (principal_id, replace(record, state=state, attempts=1, items=()))
            )
            return state
        held = self._world.prep_extractions[index][1]
        if held.state != "failed":
            return None
        attempts = held.attempts + 1
        state = "gave_up" if attempts >= max_attempts else "failed"
        self._world.prep_extractions[index] = (
            principal_id,
            replace(
                held,
                state=state,
                attempts=attempts,
                failure_reason=record.failure_reason,
                updated_at=record.updated_at,
            ),
        )
        return state

    def clear_gave_up_extractions(self, principal_id: str, *, before: datetime) -> int:
        kept = [
            (owner, r)
            for owner, r in self._world.prep_extractions
            if not (
                owner == principal_id
                and r.state == "gave_up"
                and (r.updated_at or r.created_at) < before
            )
        ]
        cleared = len(self._world.prep_extractions) - len(kept)
        self._world.prep_extractions[:] = kept
        return cleared

    def meeting_exists(self, principal_id: str, meeting_id: str) -> bool:
        return (principal_id, meeting_id) in self._world.meetings

    def meetings_starting(
        self, principal_id: str, *, start: datetime, until: datetime, limit: int
    ) -> tuple[str, ...]:
        raise NotImplementedError("the FAST world does not sweep prep extraction")


class _PrepReviews(PrepReviewRepository):
    """PREPLOOP WP4 grades and leases over a `World` (FAST tier only).

    A FAST world stores no transcript text, so no run is record-ready: every
    candidate read is empty and every `prep.review.*` call over a synthetic id
    answers the handler's refusal. The SQL repository is proved in
    `tests/database/test_prep_grading_and_review.py`.
    """

    def __init__(self, world: World) -> None:
        self._world = world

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
        return ()

    def grades(self, principal_id: str, run_ids: Sequence[str]) -> tuple[PrepGradeRecord, ...]:
        wanted = set(run_ids)
        return tuple(
            r
            for owner, r in self._world.prep_grades
            if owner == principal_id and r.run_id in wanted
        )

    def insert_grade(self, principal_id: str, record: PrepGradeRecord) -> bool:
        self._world.prep_grades.append((principal_id, record))
        return True

    def _leases(self, principal_id: str) -> list[PrepReviewLeaseRecord]:
        return [r for owner, r in self._world.prep_review_leases if owner == principal_id]

    def _replace_lease(self, principal_id: str, lease: PrepReviewLeaseRecord) -> None:
        self._world.prep_review_leases[:] = [
            (owner, lease if owner == principal_id and r.lease_id == lease.lease_id else r)
            for owner, r in self._world.prep_review_leases
        ]

    def expire_leases(self, principal_id: str, *, now: datetime) -> int:
        expired = [
            r for r in self._leases(principal_id) if r.state == "active" and r.expires_at <= now
        ]
        for lease in expired:
            self._replace_lease(principal_id, replace(lease, state="expired", ended_at=now))
        return len(expired)

    def insert_lease(self, principal_id: str, record: PrepReviewLeaseRecord) -> bool:
        if any(
            r.state == "active" and (r.run_id == record.run_id or r.writer_ref == record.writer_ref)
            for r in self._leases(principal_id)
        ):
            return False
        self._world.prep_review_leases.append((principal_id, record))
        return True

    def active_leases(self, principal_id: str) -> tuple[PrepReviewLeaseRecord, ...]:
        return tuple(r for r in self._leases(principal_id) if r.state == "active")

    def read_lease(
        self, principal_id: str, lease_id: str, *, for_update: bool = False
    ) -> PrepReviewLeaseRecord | None:
        return next((r for r in self._leases(principal_id) if r.lease_id == lease_id), None)

    def end_lease(self, principal_id: str, lease_id: str, *, state: str, at: datetime) -> None:
        lease = self.read_lease(principal_id, lease_id)
        if lease is not None and lease.state == "active":
            self._replace_lease(principal_id, replace(lease, state=state, ended_at=at))

    def ruling(self, principal_id: str, run_id: str) -> PrepReviewRulingRecord | None:
        return None

    def insert_ruling(self, principal_id: str, record: PrepReviewRulingRecord) -> bool:
        raise NotImplementedError("the FAST world has no disputed run to rule on")

    def grading_failures(
        self, principal_id: str, *, model: str, prompt_version: str
    ) -> dict[tuple[str, str], PrepGradingFailureRecord]:
        return {}

    def record_grading_failure(
        self, principal_id: str, record: PrepGradingFailureRecord, *, max_attempts: int
    ) -> bool:
        raise NotImplementedError("the FAST world does not sweep prep grading")

    def reopen_over_budget(
        self, principal_id: str, *, model: str, prompt_version: str, max_calls: int
    ) -> int:
        raise NotImplementedError("the FAST world does not sweep prep grading")


class _EntityLinks(EntityLinkReadRepository):
    """WP-ELR-2a entity link reads over a `World` (FAST tier only).

    A FAST world holds no entity directory and no derived link, so every entity
    is `not_found` and every count and page is empty. The SQL repository is
    proved in `tests/database/test_entity_link_consumers.py`.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    def subject(self, principal_id: str, entity_id: str) -> None:
        return None

    def link_counts(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
    ) -> tuple[tuple[str, str, int], ...]:
        return ()

    def link_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
        after: object,
        limit: int,
        label_kinds: frozenset[str],
        label_chars: int,
    ) -> tuple[()]:
        return ()


class _PrepLessons(PrepLessonRepository):
    """PREPLOOP WP5/WP6 gaps and lessons over a `World` (FAST tier only).

    A FAST world has no record-ready run (no transcript text), so no run is
    graded, no gap is searched or reported and no lesson is derived: every read
    is empty and every `prep.gaps.*` call over a synthetic id answers the
    handler's refusal. The SQL repository is proved in
    `tests/database/test_prep_lessons.py`.
    """

    def __init__(self, world: World) -> None:
        self._world = world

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
        return ()

    def runs_with_grading_failures(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> frozenset[str]:
        return frozenset()

    def rulings(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> dict[str, PrepReviewRulingRecord]:
        return {}

    def gap_searches(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> tuple[PrepGapSearchRecord, ...]:
        return ()

    def insert_gap_search(self, principal_id: str, record: PrepGapSearchRecord) -> bool:
        raise NotImplementedError("the FAST world does not sweep prep lessons")

    def gap_reports(
        self, principal_id: str, run_ids: Sequence[str]
    ) -> tuple[PrepGapReportRecord, ...]:
        return ()

    def insert_gap_report(self, principal_id: str, record: PrepGapReportRecord) -> bool:
        raise NotImplementedError("the FAST world has no settled run to report on")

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
        return ()

    def insert_lesson(self, principal_id: str, record: PrepLessonRecord) -> bool:
        raise NotImplementedError("the FAST world does not sweep prep lessons")

    def update_lesson(
        self, principal_id: str, record: PrepLessonRecord, *, expected_revision: int
    ) -> bool:
        raise NotImplementedError("the FAST world holds no lesson")

    def insert_lesson_event(self, principal_id: str, record: PrepLessonEventRecord) -> None:
        raise NotImplementedError("the FAST world holds no lesson")

    def lesson_events(
        self, principal_id: str, lesson_ids: Sequence[str], *, before: datetime | None = None
    ) -> tuple[PrepLessonEventRecord, ...]:
        return ()

    def vetoed_identities(
        self, principal_id: str, *, before: datetime
    ) -> dict[str, frozenset[str]]:
        return {}

    def applied_runs(
        self, principal_id: str, *, limit: int
    ) -> dict[str, tuple[PrepLessonApplication, ...]]:
        return {}


class InMemoryReportContentStore(ReportContentStore):
    """`ReportContentStore` in memory (WP05 C2), for the FAST tier.

    The port's rules without a filesystem: an exclusive `put` (an existing
    object refuses), `read`/`verify` comparing size and SHA-256
    (`ReportContentMissingError` / `ReportContentIntegrityError`), and only
    `grcnt_` identifiers (`grprv_` in the `preservation` namespace). `objects`
    is public so a test can tamper with or delete a part; `puts` counts calls,
    and `fail_puts` makes `put` raise `ReportContentStoreError` before storing
    anything.
    """

    def __init__(self, namespace: ReportContentNamespace = ReportContentNamespace.CONTENT) -> None:
        self.objects: dict[str, dict[ReportContentPart, bytes]] = {}
        self.puts = 0
        self.fail_puts = False
        # WP05b B5: `preservation` admits only `grprv_`, `content` only `grcnt_`.
        self._kind = (
            IdKind.REPORT_PRESERVATION_OBJECT
            if namespace is ReportContentNamespace.PRESERVATION
            else IdKind.REPORT_CONTENT
        )

    def _admit(self, object_id: str) -> None:
        try:
            validate_identifier(object_id, self._kind)
        except InvalidIdentifierError:
            raise ReportContentStoreError(
                "the report content object identifier is not admitted"
            ) from None

    def put(self, object_id: str, *, decoded: bytes, original: bytes | None) -> None:
        self._admit(object_id)
        self.puts += 1
        if self.fail_puts:
            raise ReportContentStoreError("the report content object could not be stored")
        if object_id in self.objects:
            raise ReportContentStoreError("the report content object already exists")
        parts = {ReportContentPart.DECODED: bytes(decoded)}
        if original is not None:
            parts[ReportContentPart.ORIGINAL] = bytes(original)
        self.objects[object_id] = parts

    def read(
        self,
        object_id: str,
        part: ReportContentPart,
        *,
        expected_sha256: str,
        expected_byte_count: int,
    ) -> bytes:
        self._admit(object_id)
        stored = self.objects.get(object_id, {}).get(part)
        if stored is None:
            raise ReportContentMissingError("the report content part is not readable")
        if len(stored) != expected_byte_count:
            raise ReportContentIntegrityError("size")
        if hashlib.sha256(stored).hexdigest() != expected_sha256:
            raise ReportContentIntegrityError("digest")
        return stored

    def verify(
        self,
        object_id: str,
        part: ReportContentPart,
        *,
        expected_sha256: str,
        expected_byte_count: int,
    ) -> None:
        self.read(
            object_id,
            part,
            expected_sha256=expected_sha256,
            expected_byte_count=expected_byte_count,
        )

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
        """WP06 T15: the whole part verified as `read` does, then only the range."""
        if (
            type(offset) is not int
            or type(length) is not int
            or not 0 <= offset <= expected_byte_count
            or length < 1
        ):
            raise ReportContentStoreError("the report content range is not admitted")
        stored = self.read(
            object_id,
            part,
            expected_sha256=expected_sha256,
            expected_byte_count=expected_byte_count,
        )
        return stored[offset : offset + length]

    def has(self, object_id: str) -> bool:
        self._admit(object_id)
        return object_id in self.objects

    def stored_object_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.objects))

    def unreadable_entries(self) -> tuple[str, ...]:
        return ()


def _placement(
    content: ReportContent, content_store: ReportContentStore | None, inline_max_bytes: int
) -> StorageKind:
    """The SQL repository's placement (WP05 C4): inline, `managed_blob`, or `too_large`."""
    if type(inline_max_bytes) is not int or not 1 <= inline_max_bytes <= INLINE_CONTENT_MAX_BYTES:
        raise ValueError("the report content inline threshold is out of bounds")
    if content.decoded_byte_count <= inline_max_bytes:
        return StorageKind.INLINE
    if content_store is None:
        raise ReportValidationError("content", "too_large")
    return StorageKind.MANAGED_BLOB


def _as_read(stored: StoredReportVersion) -> StoredReportVersion:
    """A version as the SQL repository returns it: a `managed_blob` one as facts only."""
    content = stored.content
    if stored.storage_kind is not StorageKind.MANAGED_BLOB or not content.materialized:
        return stored
    return replace(
        stored,
        content=content_facts(
            content.format,
            content.encoding,
            decoded_sha256=content.decoded_sha256,
            decoded_byte_count=content.decoded_byte_count,
            canonical_sha256=content.canonical_sha256,
            original_sha256=content.original_sha256,
            original_byte_count=content.original_byte_count,
        ),
    )


class _ReportTransfers(ReportTransferRepository):
    """`ReportTransferRepository` over a `World` (Reports Modernization WP06 B3).

    The same order and outcomes as `SqlReportTransferRepository`: the per-owner
    begin serialization (a `threading.Lock` stands in for the advisory lock),
    the keyed replay among live sessions (T7'), the T6 quotas, the T5 uniform
    refusal, the append order and the GC queries; the T2 size and digest rules
    are the SQL module's own pure functions. The two are run against one behaviour table in
    `tests/database/test_reports_transfer_repository.py` and
    `tests/unit/test_reports_transfer_repository_fake.py`. It cannot prove
    row locks, triggers or rollback: those are the `database` tier's.
    """

    def __init__(self, world: World) -> None:
        self._world = world

    @staticmethod
    def _client(client_ref: str) -> str:
        if type(client_ref) is not str or not re.fullmatch(
            TRANSFER_CLIENT_REF_PATTERN.strip("^$"), client_ref
        ):
            raise ReportValidationError("client_ref", "pattern")
        return client_ref

    @staticmethod
    def _now(now: object) -> datetime:
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ReportValidationError("now", "naive")
        return now.astimezone(UTC)

    def _own(
        self, session_id: object, principal_id: str, client_ref: str
    ) -> TransferSession | None:
        if type(session_id) is not str:
            return None
        found = self._world.report_transfer_sessions.get(session_id)
        if found is None or found.owner_principal_id != principal_id:
            return None
        return found if found.client_ref == client_ref else None

    def begin(
        self,
        declaration: TransferDeclaration,
        *,
        principal_id: str,
        client_ref: str,
        idempotency_key: str,
        now: datetime,
    ) -> TransferBegin:
        if not isinstance(declaration, TransferDeclaration):
            raise ReportValidationError("declaration", "type")
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        client = self._client(client_ref)
        if type(idempotency_key) is not str or not 1 <= len(idempotency_key) <= 128:
            raise ReportValidationError("idempotency_key", "bounds")
        at = self._now(now)
        with self._world.report_transfer_lock:
            sessions = self._world.report_transfer_sessions
            live_states = (ReportTransferState.OPEN, ReportTransferState.FINALIZED)
            # Review R1 #1: reap the owner's (every client's) time-expired
            # live sessions, oldest first and bounded, before the key and quota.
            # The fake World has no rollback, so the reap is applied only once
            # nothing can refuse (a refused begin reaps nothing, as on SQL).
            mine = [s for s in sessions.values() if s.owner_principal_id == principal_id]
            due = sorted(
                (s for s in mine if s.state in live_states and s.expires_at <= at),
                key=lambda s: (s.expires_at, s.session_id),
            )[:TRANSFER_BEGIN_REAP_LIMIT]
            reaped = [s.session_id for s in due]

            def settle() -> None:
                for session_id in reaped:
                    sessions[session_id] = replace(
                        sessions[session_id], state=ReportTransferState.EXPIRED
                    )

            # T7': the key binds only a live session; an ended one is ignored.
            keyed = next(
                (
                    s
                    for s in mine
                    if s.client_ref == client
                    and s.idempotency_key == idempotency_key
                    and s.state in live_states
                    and s.session_id not in reaped
                ),
                None,
            )
            if keyed is not None:
                if keyed.expires_at > at:
                    if keyed.intent_digest != declaration.intent_digest:
                        raise ReportIdempotencyConflictError()
                    settle()
                    return TransferBegin(keyed, True, tuple(reaped))
                reaped.append(keyed.session_id)
            live = [s for s in mine if s.usable_at(at)]
            if (
                sum(1 for s in live if s.client_ref == client) >= TRANSFER_SESSIONS_PER_CLIENT
                or len(live) >= TRANSFER_SESSIONS_PER_OWNER
                or sum(s.declared_byte_count for s in live) + declaration.byte_count
                > TRANSFER_DECLARED_BYTES_PER_OWNER
            ):
                raise ReportTransferQuotaError()
            settle()
            session = TransferSession(
                session_id=issue_identifier(IdKind.REPORT_TRANSFER_SESSION),
                owner_principal_id=principal_id,
                client_ref=client,
                state=ReportTransferState.OPEN,
                format=declaration.format,
                encoding=declaration.encoding,
                declared_byte_count=declaration.byte_count,
                declared_sha256=declaration.sha256,
                chunk_byte_limit=TRANSFER_CHUNK_MAX_BYTES,
                received_byte_count=0,
                idempotency_key=idempotency_key,
                intent_digest=declaration.intent_digest,
                created_at=at,
                expires_at=at + timedelta(seconds=declaration.ttl_seconds),
                finalized_at=None,
                consumed_content_id=None,
                consumed_at=None,
            )
            self._world.report_transfer_sessions[session.session_id] = session
            self._world.report_transfer_chunks[session.session_id] = []
            return TransferBegin(session, False, tuple(reaped))

    def lock_usable(
        self, session_id: str, *, principal_id: str, client_ref: str, now: datetime
    ) -> TransferSession:
        client = self._client(client_ref)
        at = self._now(now)
        session = self._own(session_id, principal_id, client)
        if session is None or not session.usable_at(at):
            raise ReportTransferNotFoundError()
        return session

    def chunks(self, session_id: str, *, principal_id: str) -> tuple[TransferChunk, ...]:
        session = self._world.report_transfer_sessions.get(session_id)
        if session is None or session.owner_principal_id != principal_id:
            return ()
        return tuple(self._world.report_transfer_chunks.get(session_id, ()))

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
        at = self._now(now)
        if type(sequence) is not int:
            raise ReportValidationError("sequence", "type")
        if type(data) is not bytes:
            raise ReportValidationError("chunk", "type")
        current = self._world.report_transfer_sessions[session.session_id]
        if current.state is ReportTransferState.FINALIZED:
            raise ReportTransferConflictError("transfer_state")
        if current.state is not ReportTransferState.OPEN:
            raise ReportTransferNotFoundError()
        check_transfer_chunk_size(current, sequence, data)
        check_transfer_chunk_digest(chunk_sha256, data)
        ledger = self._world.report_transfer_chunks[session.session_id]
        existing = next((c for c in ledger if c.sequence == sequence), None)
        if existing is not None:
            if existing.byte_count == len(data) and existing.chunk_sha256 == chunk_sha256:
                return existing, True
            raise ReportTransferConflictError("transfer_chunk_conflict")
        if sequence != len(ledger):
            raise ReportTransferConflictError("transfer_sequence")
        staging.put_chunk(session.session_id, sequence, chunk_sha256=chunk_sha256, data=data)
        chunk = TransferChunk(
            session_id=session.session_id,
            sequence=sequence,
            byte_offset=sequence * TRANSFER_CHUNK_MAX_BYTES,
            byte_count=len(data),
            chunk_sha256=chunk_sha256,
            received_at=at,
        )
        ledger.append(chunk)
        self._world.report_transfer_sessions[session.session_id] = replace(
            current, received_byte_count=current.received_byte_count + len(data)
        )
        return chunk, False

    def staged_bytes(self, session: TransferSession, *, staging: ReportTransferStaging) -> bytes:
        staged = b"".join(
            staging.read_chunk(
                session.session_id,
                c.sequence,
                chunk_sha256=c.chunk_sha256,
                expected_byte_count=c.byte_count,
            )
            for c in self.chunks(session.session_id, principal_id=session.owner_principal_id)
        )
        if (
            len(staged) != session.declared_byte_count
            or hashlib.sha256(staged).hexdigest() != session.declared_sha256
        ):
            raise ReportTransferDigestError()
        return staged

    def _move(
        self, session: TransferSession, states: tuple[ReportTransferState, ...], **values: object
    ) -> TransferSession:
        current = self._world.report_transfer_sessions.get(session.session_id)
        if (
            current is None
            or current.owner_principal_id != session.owner_principal_id
            or current.client_ref != session.client_ref
            or current.state not in states
        ):
            raise ReportTransferNotFoundError()
        moved = replace(current, **values)  # type: ignore[arg-type]
        self._world.report_transfer_sessions[session.session_id] = moved
        return moved

    def finalize(
        self, session: TransferSession, *, token_digest: str, now: datetime
    ) -> TransferSession:
        at = self._now(now)
        if type(token_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", token_digest):
            raise ReportValidationError("content_token_digest", "pattern")
        if session.state is ReportTransferState.FINALIZED:
            raise ReportTransferConflictError("transfer_state")
        if session.state is not ReportTransferState.OPEN:
            raise ReportTransferNotFoundError()
        if session.received_byte_count != session.declared_byte_count:
            raise ReportTransferConflictError("transfer_incomplete")
        return self._move(
            session,
            (ReportTransferState.OPEN,),
            state=ReportTransferState.FINALIZED,
            content_token_digest=token_digest,
            finalized_at=at,
        )

    def claim_for_consumption(
        self,
        session_id: str,
        content_token: str,
        *,
        principal_id: str,
        client_ref: str,
        now: datetime,
    ) -> TransferSession:
        session = self.lock_usable(
            session_id, principal_id=principal_id, client_ref=client_ref, now=now
        )
        presented = transfer_content_token_digest(content_token)
        if (
            session.state is not ReportTransferState.FINALIZED
            or presented is None
            or not digests_match(presented, session.content_token_digest)
        ):
            raise ReportTransferNotFoundError()
        return session

    def mark_consumed(
        self, session: TransferSession, *, content_id: str, now: datetime
    ) -> TransferSession:
        at = self._now(now)
        validate_identifier(content_id, IdKind.REPORT_CONTENT)
        if session.state is not ReportTransferState.FINALIZED:
            raise ReportTransferNotFoundError()
        return self._move(
            session,
            (ReportTransferState.FINALIZED,),
            state=ReportTransferState.CONSUMED,
            consumed_content_id=content_id,
            consumed_at=at,
        )

    def abort(
        self, session_id: str, *, principal_id: str, client_ref: str, now: datetime
    ) -> tuple[TransferSession, bool]:
        client = self._client(client_ref)
        at = self._now(now)
        session = self._own(session_id, principal_id, client)
        if session is None or session.expires_at <= at:
            raise ReportTransferNotFoundError()
        if session.state is ReportTransferState.ABORTED:
            return session, True
        live = (ReportTransferState.OPEN, ReportTransferState.FINALIZED)
        if session.state not in live:
            raise ReportTransferNotFoundError()
        return self._move(session, live, state=ReportTransferState.ABORTED), False

    def expire_due(self, *, now: datetime, limit: int) -> tuple[str, ...]:
        at = self._now(now)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ReportValidationError("limit", "bounds")
        due = sorted(
            (
                s
                for s in self._world.report_transfer_sessions.values()
                if s.state in (ReportTransferState.OPEN, ReportTransferState.FINALIZED)
                and s.expires_at <= at
            ),
            key=lambda s: (s.expires_at, s.session_id),
        )[:limit]
        for s in due:
            self._world.report_transfer_sessions[s.session_id] = replace(
                s, state=ReportTransferState.EXPIRED
            )
        return tuple(s.session_id for s in due)

    def terminal_session_ids(self, session_ids: Iterable[str]) -> frozenset[str]:
        terminal = (
            ReportTransferState.CONSUMED,
            ReportTransferState.ABORTED,
            ReportTransferState.EXPIRED,
        )
        return frozenset(
            i
            for i in session_ids
            if (s := self._world.report_transfer_sessions.get(i)) is not None
            and s.state in terminal
        )

    def known_session_ids(self, session_ids: Iterable[str]) -> frozenset[str]:
        return frozenset(i for i in session_ids if i in self._world.report_transfer_sessions)


class _GeneralReports(GeneralReportRepository):
    """`GeneralReportRepository` over a `World`: the partition rule and the replay rule.

    The SQL repository is proved against PostgreSQL in
    `tests/database/test_reports_general_persistence.py`; this fake exists so the
    transport and policy suites can reach `reports.publish` and the standalone
    `reports.read` at all. Only a `standalone_report` target resolves here.

    WP03: `update`, `transition` and the two histories mirror the SQL order
    and outcomes (not found, key replay or conflict, withdrawn, stale, then
    the write; content reuse; the no-op receipts; restore from trash to the
    delete's prior state). It cannot prove locking, constraint or rollback
    behaviour: those are the `database` tier's.
    """

    def __init__(self, world: World) -> None:
        self._world = world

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
        stored = self._world.general_report_receipts.get((principal_id, idempotency_key))
        if stored is not None:
            if stored.receipt.intent_digest != request.intent_digest:
                raise ReportIdempotencyConflictError()
            return replace(stored, replayed=True)
        storage_kind = _placement(request.content, content_store, inline_max_bytes)
        associations = self._verified(request.associations, principal_id)
        report_id = issue_identifier(IdKind.REPORT)
        version_id = issue_identifier(IdKind.REPORT_VERSION)
        content_id = issue_identifier(IdKind.REPORT_CONTENT)
        manifest = build_initial_manifest(
            request,
            report_id=report_id,
            version_id=version_id,
            content_id=content_id,
            associations=associations,
            recorded_at=recorded_at,
            author=creator,
            storage_kind=storage_kind,
        )
        if storage_kind is StorageKind.MANAGED_BLOB and content_store is not None:
            # The SQL order (C4): after every refusal, before anything is kept.
            content_store.put(
                content_id, decoded=request.content.decoded, original=request.content.original
            )
        result = PublicationResult(
            receipt=PublicationReceipt(
                receipt_id=issue_identifier(IdKind.REPORT_RECEIPT),
                report_id=report_id,
                version_id=version_id,
                version_number=1,
                idempotency_key=idempotency_key,
                intent_digest=request.intent_digest,
                outcome=ReceiptOutcome.APPLIED,
                issued_at=recorded_at,
                correlation_id=correlation_id,
                audit_id=audit_id,
            ),
            content_id=content_id,
            format=request.content.format,
            decoded_sha256=request.content.decoded_sha256,
            decoded_byte_count=request.content.decoded_byte_count,
            canonical_sha256=request.content.canonical_sha256,
            manifest_sha256=manifest.sha256,
            recorded_at=recorded_at,
            replayed=False,
        )
        self._world.general_report_versions[(principal_id, report_id)] = StoredReportVersion(
            root=ReportRootRecord(
                report_id=report_id,
                created_at=recorded_at,
                head_version_id=version_id,
                head_version_number=1,
                lifecycle_state=LifecycleState.ACTIVE,
                lifecycle_revision=0,
                creator=creator,
            ),
            version=ReportVersionRecord(
                version_id=version_id,
                report_id=report_id,
                version_number=1,
                supersedes_version_id=None,
                change_kind=ChangeKind.INITIAL,
                title=request.title,
                report_type=request.report_type,
                topics=request.topics,
                tags=request.tags,
                summary=request.summary,
                report_date=request.report_date,
                coverage_start=request.coverage_start,
                coverage_end=request.coverage_end,
                metadata=dict(request.metadata),
                change_reason=None,
                content_id=content_id,
                manifest_sha256=manifest.sha256,
                recorded_at=recorded_at,
                author=creator,
            ),
            content_id=content_id,
            storage_kind=storage_kind,
            content=request.content,
            manifest=dict(manifest.document),
            associations=tuple(associations),
        )
        self._world.general_report_ledger[(principal_id, report_id)] = [
            self._world.general_report_versions[(principal_id, report_id)]
        ]
        self._world.general_report_receipts[(principal_id, idempotency_key)] = result
        return result

    def _verified(
        self, requested: Sequence[RequestedAssociation], principal_id: str
    ) -> tuple[ReportAssociation, ...]:
        resolved = self.resolve_association_targets(
            [(item.target_kind, item.target_ref) for item in requested],
            principal_id=principal_id,
        )
        associations: list[ReportAssociation] = []
        for item in requested:
            if item.target_kind is AssociationTargetKind.EXTERNAL_SOURCE:
                associations.append(item.as_stored(AssociationVerification.ASSERTED))
            elif (item.target_kind, item.target_ref) in resolved and (
                item.target_version_ref is None
                or (
                    item.target_kind is AssociationTargetKind.STANDALONE_REPORT
                    and any(
                        stored.version.version_id == item.target_version_ref
                        for stored in self._versions(principal_id, item.target_ref)
                    )
                )
            ):
                # As the SQL repository: only a standalone report's own version,
                # in the caller's scope, verifies; any other version ref refuses.
                associations.append(item.as_stored(AssociationVerification.VERIFIED))
            else:
                raise ReportAssociationTargetNotFoundError()
        return tuple(associations)

    def _versions(self, principal_id: str, report_id: str) -> list[StoredReportVersion]:
        """Every version of the report, oldest first (a head-only entry is its own ledger)."""
        key = (principal_id, report_id)
        if key not in self._world.general_report_versions:
            return []
        head = self._world.general_report_versions[key]
        ledger = self._world.general_report_ledger.get(key) or [head]
        # A test may replace the head entry directly; the head view stays the truth.
        return (
            [*ledger[:-1], head]
            if ledger[-1].version.version_id == head.version.version_id
            else ledger
        )

    def _root(self, principal_id: str, report_id: str) -> ReportRootRecord | None:
        stored = self._world.general_report_versions.get((principal_id, report_id))
        return None if stored is None else stored.root

    def _set_root(self, principal_id: str, report_id: str, root: ReportRootRecord) -> None:
        key = (principal_id, report_id)
        self._world.general_report_versions[key] = replace(
            self._world.general_report_versions[key], root=root
        )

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
        """The SQL order (D6): not found, key, withdrawn, stale, then the write."""
        root = self._root(principal_id, request.report_id)
        if root is None:
            raise ReportNotFoundError()
        stored = self._world.general_report_update_receipts.get((principal_id, idempotency_key))
        if stored is not None:
            if stored.intent_digest != request.intent_digest:
                raise ReportIdempotencyConflictError()
            return replace(stored, replayed=True)
        if root.lifecycle_state is not LifecycleState.ACTIVE:
            raise ReportWithdrawnError()
        if root.head_version_number != request.expected_version:
            raise ReportStaleVersionError()
        key = (principal_id, request.report_id)
        kept = self._world.general_report_versions[key]
        # The head as SQL reads it: a `managed_blob` head is facts only.
        head = _as_read(kept)
        patch = request.patch
        patched = (
            None if patch.associations is None else self._verified(patch.associations, principal_id)
        )
        version = head.version
        result, change_kind = apply_patch(
            snapshot_of_version(
                title=version.title,
                content=head.content,
                report_type=version.report_type,
                topics=version.topics,
                tags=version.tags,
                summary=version.summary,
                report_date=version.report_date,
                coverage_start=version.coverage_start,
                coverage_end=version.coverage_end,
                metadata=version.metadata,
                associations=head.associations,
            ),
            patch,
            request.clear_fields,
        )
        placed: StorageKind | None = None
        if result.content is not head.content:
            placed = _placement(result.content, content_store, inline_max_bytes)
        common = {
            "receipt_id": issue_identifier(IdKind.REPORT_RECEIPT),
            "report_id": request.report_id,
            "expected_version": request.expected_version,
            "idempotency_key": idempotency_key,
            "intent_digest": request.intent_digest,
            "issued_at": recorded_at,
            "correlation_id": correlation_id,
            "audit_id": audit_id,
            "replayed": False,
        }
        if change_kind is None:
            outcome = UpdateResult(
                outcome=ReceiptOutcome.NO_OP,
                version_id=version.version_id,
                version_number=version.version_number,
                change_kind=None,
                content_id=head.content_id,
                decoded_sha256=head.content.decoded_sha256,
                manifest_sha256=version.manifest_sha256,
                **common,  # type: ignore[arg-type]
            )
            self._world.general_report_update_receipts[(principal_id, idempotency_key)] = outcome
            return outcome
        number = version.version_number + 1
        version_id = issue_identifier(IdKind.REPORT_VERSION)
        reused = result.content is head.content
        content_id = head.content_id if reused else issue_identifier(IdKind.REPORT_CONTENT)
        storage_kind = head.storage_kind if reused or placed is None else placed
        associations = head.associations if patched is None else patched
        manifest = build_version_manifest(
            report_id=request.report_id,
            version_id=version_id,
            version_number=number,
            supersedes_version_id=version.version_id,
            change_kind=change_kind,
            change_reason=request.change_reason,
            title=result.title,
            report_type=result.report_type,
            topics=result.topics,
            tags=result.tags,
            summary=result.summary,
            report_date=result.report_date,
            coverage_start=result.coverage_start,
            coverage_end=result.coverage_end,
            metadata=result.metadata,
            content=result.content,
            content_id=content_id,
            associations=associations,
            recorded_at=recorded_at,
            author=creator,
            storage_kind=storage_kind,
        )
        if not reused and storage_kind is StorageKind.MANAGED_BLOB and content_store is not None:
            # The SQL order (C4): after the manifest bound, before anything is kept.
            content_store.put(
                content_id, decoded=result.content.decoded, original=result.content.original
            )
        new_root = replace(root, head_version_id=version_id, head_version_number=number)
        new = StoredReportVersion(
            root=new_root,
            version=ReportVersionRecord(
                version_id=version_id,
                report_id=request.report_id,
                version_number=number,
                supersedes_version_id=version.version_id,
                change_kind=change_kind,
                title=result.title,
                report_type=result.report_type,
                topics=result.topics,
                tags=result.tags,
                summary=result.summary,
                report_date=result.report_date,
                coverage_start=result.coverage_start,
                coverage_end=result.coverage_end,
                metadata=dict(result.metadata),
                change_reason=request.change_reason,
                content_id=content_id,
                manifest_sha256=manifest.sha256,
                recorded_at=recorded_at,
                author=creator,
            ),
            content_id=content_id,
            storage_kind=storage_kind,
            # The world keeps the full content (the catalog's search reads it);
            # reads return it as SQL does through `_as_read`.
            content=kept.content if reused else result.content,
            manifest=dict(manifest.document),
            associations=tuple(associations),
        )
        self._world.general_report_ledger[key] = [*self._versions(*key), new]
        self._world.general_report_versions[key] = new
        outcome = UpdateResult(
            outcome=ReceiptOutcome.APPLIED,
            version_id=version_id,
            version_number=number,
            change_kind=change_kind,
            content_id=content_id,
            decoded_sha256=result.content.decoded_sha256,
            manifest_sha256=manifest.sha256,
            **common,  # type: ignore[arg-type]
        )
        self._world.general_report_update_receipts[(principal_id, idempotency_key)] = outcome
        return outcome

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
        """The SQL order (D7): not found, key, stale revision, decide, then the write.

        WP05b B4: a held delete refuses before the decision; an applied delete
        then runs the trash preflight (`_trash_preflight`) before any write.
        """
        root = self._root(principal_id, request.report_id)
        if root is None:
            raise ReportNotFoundError()
        receipt_key = (principal_id, request.operation.value, idempotency_key)
        stored = self._world.general_report_lifecycle_receipts.get(receipt_key)
        if stored is not None:
            if stored.intent_digest != request.intent_digest:
                raise ReportIdempotencyConflictError()
            return replace(stored, replayed=True)
        if root.lifecycle_revision != request.expected_lifecycle_revision:
            raise ReportStaleLifecycleRevisionError()
        if request.operation is LifecycleOperation.DELETE and root.held:
            raise ReportHeldError()  # WP05b B4: a hold blocks trashing only
        key = (principal_id, request.report_id)
        events = self._world.general_report_events.setdefault(key, [])
        current = events[-1] if events else None
        trashed_from = (
            current.prior_state
            if root.lifecycle_state is LifecycleState.TRASHED and current is not None
            else None
        )
        decision = decide_lifecycle_transition(
            root.lifecycle_state, request.operation, trashed_from=trashed_from
        )
        if request.operation is LifecycleOperation.DELETE:
            self._trash_preflight(principal_id, request.report_id, content_store)
        event_id: str | None
        if decision.outcome is ReceiptOutcome.NO_OP:
            event_id = (
                current.event_id
                if current is not None and current.operation is LifecycleOperation.ARCHIVE
                else None
            )
            revision = root.lifecycle_revision
        else:
            event_id = issue_identifier(IdKind.REPORT_LIFECYCLE_EVENT)
            revision = root.lifecycle_revision + 1
            events.append(
                ReportLifecycleEventRecord(
                    event_id=event_id,
                    lifecycle_revision=revision,
                    operation=request.operation,
                    prior_state=decision.prior_state,
                    resulting_state=decision.resulting_state,
                    reason=request.reason,
                    transitioned_at=recorded_at,
                )
            )
            self._set_root(
                principal_id,
                request.report_id,
                replace(
                    root, lifecycle_state=decision.resulting_state, lifecycle_revision=revision
                ),
            )
        result = LifecycleResult(
            receipt_id=issue_identifier(IdKind.REPORT_RECEIPT),
            report_id=request.report_id,
            operation=request.operation,
            outcome=decision.outcome,
            prior_state=decision.prior_state,
            resulting_state=decision.resulting_state,
            expected_lifecycle_revision=root.lifecycle_revision,
            lifecycle_revision=revision,
            event_id=event_id,
            idempotency_key=idempotency_key,
            intent_digest=request.intent_digest,
            issued_at=recorded_at,
            correlation_id=correlation_id,
            audit_id=audit_id,
            replayed=False,
        )
        self._world.general_report_lifecycle_receipts[receipt_key] = result
        return result

    def _trash_preflight(
        self, principal_id: str, report_id: str, content_store: ReportContentStore | None
    ) -> None:
        """The SQL preflight (B4) over the world: every distinct content object verified.

        Inline: the held bytes re-hashed and re-counted against the content's
        own digests (decoded, and the original for gzip). `managed_blob`:
        every part `verify`-ed through `content_store`; no store is missing.
        """
        seen: set[str] = set()
        for stored in self._versions(principal_id, report_id):
            if stored.content_id in seen:
                continue
            seen.add(stored.content_id)
            content = stored.content
            gzip_encoded = content.encoding is ContentEncoding.GZIP_BASE64
            if stored.storage_kind is StorageKind.MANAGED_BLOB:
                if content_store is None:
                    raise ReportTrashPreflightError()
                parts = [
                    (ReportContentPart.DECODED, content.decoded_sha256, content.decoded_byte_count)
                ]
                if gzip_encoded:
                    parts.append(
                        (
                            ReportContentPart.ORIGINAL,
                            content.original_sha256,
                            content.original_byte_count,
                        )
                    )
                for part, sha256, byte_count in parts:
                    try:
                        content_store.verify(
                            stored.content_id,
                            part,
                            expected_sha256=sha256,
                            expected_byte_count=byte_count,
                        )
                    except ReportContentStoreError:
                        raise ReportTrashPreflightError() from None
                continue
            checks = [(content.decoded, content.decoded_sha256, content.decoded_byte_count)]
            if gzip_encoded:
                if content.original is None:
                    raise ReportTrashPreflightError()
                checks.append(
                    (content.original, content.original_sha256, content.original_byte_count)
                )
            for data, sha256, byte_count in checks:
                if hashlib.sha256(data).hexdigest() != sha256 or len(data) != byte_count:
                    raise ReportTrashPreflightError()

    # ---- WP05b W3 retention: the SQL order (B6) -----------------------------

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
        if not isinstance(request, RetentionSetRequest):
            raise ReportValidationError("retention_request", "type")
        attested = CustodyAuthority(*authority).validated()
        ledger = self._world.general_report_retention_events.setdefault(principal_id, [])
        for event in ledger:
            if event.idempotency_key == idempotency_key:
                if event.intent_digest != request.intent_digest:
                    raise ReportIdempotencyConflictError()
                return RetentionResult.of(event, replayed=True)
        newest = ledger[-1] if ledger else None
        if (0 if newest is None else newest.policy_revision) != request.expected_policy_revision:
            raise ReportStalePolicyRevisionError()
        event = RetentionPolicyEventRecord(
            event_id=issue_identifier(IdKind.REPORT_RETENTION_EVENT),
            policy_revision=1 if newest is None else newest.policy_revision + 1,
            period=request.period,
            previous_period=None if newest is None else newest.period,
            predecessor_event_id=None if newest is None else newest.event_id,
            reason=request.reason,
            intent_digest=request.intent_digest,
            idempotency_key=idempotency_key,
            authority=attested,
            recorded_at=recorded_at,
            correlation_id=correlation_id,
            audit_id=audit_id,
        )
        ledger.append(event)
        return RetentionResult.of(event, replayed=False)

    def retention_policy(
        self, *, principal_id: str, history_limit: int = DEFAULT_RETENTION_HISTORY
    ) -> RetentionPolicyView:
        if type(history_limit) is not int or not 1 <= history_limit <= MAX_RETENTION_HISTORY:
            raise ReportValidationError("history_limit", "bounds")
        ledger = self._world.general_report_retention_events.get(principal_id, [])
        history = tuple(reversed(ledger))[:history_limit]
        return RetentionPolicyView(current=next(iter(history), None), history=history)

    def retention_eligibility_inputs(
        self, report_id: str, *, principal_id: str
    ) -> ReportEligibilityInputs | None:
        root = self._root(principal_id, report_id)
        if root is None:
            return None
        return ReportEligibilityInputs(
            report_id=report_id,
            lifecycle_state=root.lifecycle_state,
            held=root.held,
            lifecycle_events=tuple(
                self._world.general_report_events.get((principal_id, report_id), [])
            ),
        )

    def hold_seal_events(self) -> tuple[ReportHoldEventRecord, ...]:
        return tuple(
            event
            for ledger in self._world.general_report_hold_events.values()
            for event in ledger
            if event.operation is HoldOperation.PLACE
        )

    # ---- WP05b holds: the SQL order (B3), sealing through the shared helper ----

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
        return self._hold(
            request,
            HoldOperation.PLACE,
            principal_id=principal_id,
            idempotency_key=idempotency_key,
            authority=authority,
            recorded_at=recorded_at,
            correlation_id=correlation_id,
            audit_id=audit_id,
            preservation_store=preservation_store,
            content_store=content_store,
        )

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
        return self._hold(
            request,
            HoldOperation.RELEASE,
            principal_id=principal_id,
            idempotency_key=idempotency_key,
            authority=authority,
            recorded_at=recorded_at,
            correlation_id=correlation_id,
            audit_id=audit_id,
            preservation_store=None,
            content_store=None,
        )

    def _hold(
        self,
        request: HoldRequest,
        operation: HoldOperation,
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
        if not isinstance(request, HoldRequest):
            raise ReportValidationError("hold_request", "type")
        if request.operation is not operation:
            raise ReportValidationError("hold_operation", "mismatch")
        attested = CustodyAuthority(*authority).validated()
        root = self._root(principal_id, request.report_id)
        if root is None:
            raise ReportNotFoundError()
        for events in (
            ledger
            for (owner, _report), ledger in self._world.general_report_hold_events.items()
            if owner == principal_id
        ):
            for event in events:
                if event.operation is operation and event.idempotency_key == idempotency_key:
                    if event.intent_digest != request.intent_digest:
                        raise ReportIdempotencyConflictError()
                    return HoldResult.of(event, replayed=True)
        if root.hold_revision != request.expected_hold_revision:
            raise ReportStaleHoldRevisionError()
        if root.held is (operation is HoldOperation.PLACE):
            raise ReportHoldStateError()
        event_id = issue_identifier(IdKind.REPORT_HOLD_EVENT)
        preservation: HoldPreservation | None = None
        if operation is HoldOperation.PLACE:
            if preservation_store is None:
                raise ReportPreservationUnavailableError()
            preservation = self._preserve(
                principal_id, root, event_id, recorded_at, preservation_store, content_store
            )
        revision = root.hold_revision + 1
        held = operation is HoldOperation.PLACE
        event = ReportHoldEventRecord(
            event_id=event_id,
            report_id=request.report_id,
            hold_revision=revision,
            operation=operation,
            resulting_held=held,
            predecessor_event_id=root.hold_event_id,
            reason=request.reason,
            intent_digest=request.intent_digest,
            idempotency_key=idempotency_key,
            authority=attested,
            recorded_at=recorded_at,
            correlation_id=correlation_id,
            audit_id=audit_id,
            preservation=preservation,
        )
        self._world.general_report_hold_events.setdefault(
            (principal_id, request.report_id), []
        ).append(event)
        self._set_root(
            principal_id,
            request.report_id,
            replace(root, hold_revision=revision, hold_event_id=event_id, held=held),
        )
        return HoldResult.of(event, replayed=False)

    def _preserve(
        self,
        principal_id: str,
        root: ReportRootRecord,
        event_id: str,
        recorded_at: datetime,
        preservation_store: ReportContentStore,
        content_store: ReportContentStore | None,
    ) -> HoldPreservation:
        # As the SQL `_preserve`: the versions' records and manifests up front,
        # each distinct content object's bytes only when `load` is called for it
        # (one at a time, finding 1). The world's own versions are referenced,
        # never copied; a blob's bytes are read from `content_store` on demand.
        read = [_as_read(kept) for kept in self._versions(principal_id, root.report_id)]
        by_content = {stored.content_id: stored for stored in reversed(read)}
        versions = [stored.version for stored in read]
        manifests = [stored.manifest for stored in read]

        def load(content_id: str) -> PreservationSource:
            stored = by_content.get(content_id)
            if stored is None:
                raise ReportPreservationError()
            return preservation_source(
                content_id, stored.storage_kind, stored.content, content_store
            )

        return seal_preservation_copy(
            preservation_store,
            root=PreservedRoot(
                report_id=root.report_id,
                owner_principal_id=principal_id,
                head_version_id=root.head_version_id,
                head_version_number=root.head_version_number,
                lifecycle_state=root.lifecycle_state.value,
                lifecycle_revision=root.lifecycle_revision,
                created_by_kind=root.creator.kind.value,
                created_by_id=root.creator.creator_id,
            ),
            hold_event_id=event_id,
            sealed_at=recorded_at,
            versions=versions,
            manifests=manifests,
            load=load,
            lifecycle_events=[
                PreservedLifecycleEvent(
                    event_id=item.event_id,
                    lifecycle_revision=item.lifecycle_revision,
                    operation=item.operation.value,
                    prior_state=item.prior_state.value,
                    resulting_state=item.resulting_state.value,
                    reason=item.reason,
                    transitioned_at=item.transitioned_at,
                )
                for item in self._world.general_report_events.get(
                    (principal_id, root.report_id), []
                )
            ],
        )

    def hold_events(
        self, report_id: str, *, principal_id: str
    ) -> tuple[ReportHoldEventRecord, ...] | None:
        if self._root(principal_id, report_id) is None:
            return None
        return tuple(self._world.general_report_hold_events.get((principal_id, report_id), []))

    @staticmethod
    def _page(value: object, maximum: int) -> int:
        if type(value) is not int or not 1 <= value <= maximum:
            raise ReportValidationError("page_size", "bounds")
        return value

    def version_history(
        self,
        report_id: str,
        *,
        principal_id: str,
        after_version_id: str | None = None,
        page_size: int = DEFAULT_HISTORY_PAGE,
        include_manifests: bool = False,
    ) -> ReportHistoryPage[ReportVersionSummary] | None:
        size = self._page(
            page_size, MAX_HISTORY_PAGE_WITH_MANIFESTS if include_manifests else MAX_HISTORY_PAGE
        )
        root = self._root(principal_id, report_id)
        if root is None:
            return None
        versions = self._versions(principal_id, report_id)
        start = 0
        if after_version_id is not None:
            numbers = [s.version.version_id for s in versions]
            if after_version_id not in numbers:
                raise ReportValidationError("cursor", "unknown")
            start = numbers.index(after_version_id) + 1
        page = [_as_read(stored) for stored in versions[start : start + size]]
        items = tuple(
            ReportVersionSummary(
                version_id=s.version.version_id,
                version_number=s.version.version_number,
                supersedes_version_id=s.version.supersedes_version_id,
                change_kind=s.version.change_kind,
                change_reason=s.version.change_reason,
                title=s.version.title,
                recorded_at=s.version.recorded_at,
                content_id=s.content_id,
                format=s.content.format,
                encoding=s.content.encoding,
                storage_kind=s.storage_kind,
                decoded_sha256=s.content.decoded_sha256,
                decoded_byte_count=s.content.decoded_byte_count,
                canonical_sha256=s.content.canonical_sha256,
                original_sha256=s.content.original_sha256,
                manifest_sha256=s.version.manifest_sha256,
                manifest=dict(s.manifest) if include_manifests else None,
                author=s.version.author,
            )
            for s in page
        )
        more = start + size < len(versions)
        return ReportHistoryPage(
            root=root,
            entries=HistoryEntries.VERSIONS,
            items=items,
            next_cursor=items[-1].version_id if more and items else None,
        )

    def lifecycle_history(
        self,
        report_id: str,
        *,
        principal_id: str,
        after_event_id: str | None = None,
        page_size: int = DEFAULT_HISTORY_PAGE,
    ) -> ReportHistoryPage[ReportLifecycleEventRecord] | None:
        size = self._page(page_size, MAX_HISTORY_PAGE)
        root = self._root(principal_id, report_id)
        if root is None:
            return None
        events = self._world.general_report_events.get((principal_id, report_id), [])
        start = 0
        if after_event_id is not None:
            ids = [event.event_id for event in events]
            if after_event_id not in ids:
                raise ReportValidationError("cursor", "unknown")
            start = ids.index(after_event_id) + 1
        items = tuple(events[start : start + size])
        more = start + size < len(events)
        return ReportHistoryPage(
            root=root,
            entries=HistoryEntries.LIFECYCLE,
            items=items,
            next_cursor=items[-1].event_id if more and items else None,
        )

    def find_publish_receipt(
        self, idempotency_key: str, *, principal_id: str
    ) -> PublicationResult | None:
        return self._world.general_report_receipts.get((principal_id, idempotency_key))

    def find_update_receipt(
        self, idempotency_key: str, *, principal_id: str
    ) -> UpdateResult | None:
        stored = self._world.general_report_update_receipts.get((principal_id, idempotency_key))
        return None if stored is None else replace(stored, replayed=True)

    def read_version(
        self,
        report_id: str,
        *,
        principal_id: str,
        version_id: str | None = None,
        version_number: int | None = None,
    ) -> StoredReportVersion | None:
        if version_id is not None and version_number is not None:
            raise ReportValidationError("version", "exclusive")
        root = self._root(principal_id, report_id)
        if root is None:
            return None
        for stored in self._versions(principal_id, report_id):
            version = stored.version
            if (
                (version_id is not None and version.version_id == version_id)
                or (version_number is not None and version.version_number == version_number)
                or (
                    version_id is None
                    and version_number is None
                    and version.version_id == root.head_version_id
                )
            ):
                # Every version reads with the report's current root, as in SQL.
                return _as_read(replace(stored, root=root))
        return None

    def resolve_association_targets(
        self,
        targets: Sequence[tuple[AssociationTargetKind, str]],
        *,
        principal_id: str,
    ) -> frozenset[tuple[AssociationTargetKind, str]]:
        return frozenset(
            (kind, ref)
            for kind, ref in targets
            if kind is AssociationTargetKind.STANDALONE_REPORT
            and (principal_id, ref) in self._world.general_report_versions
        )

    def catalog_page(
        self,
        *,
        principal_id: str,
        filters: CatalogFilters,
        query: SearchQuery | None,
        after: CatalogCursor | None,
        limit: int,
    ) -> tuple[CatalogEntry, ...]:
        """The SQL catalog's filters, HEAD-only scope, order and keyset (WP04).

        Search is `in_memory_search_rank` over the head's title (weighted) and
        its summary, topics, tags and `extract_search_text` of its content; the
        snippet is the summary, else the title (no headline markup). The
        `database` tier is the authority on ranking and on `@>`/`EXISTS`.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_CATALOG_PAGE_SIZE + 1:
            raise ReportValidationError("limit", "bounds")
        if after is not None and (after.rank is None) != (query is None):
            raise CatalogCursorError
        found: list[tuple[tuple[int, datetime, str], CatalogEntry]] = []
        for (owner, report_id), head in self._world.general_report_versions.items():
            root, version = head.root, head.version
            if owner != principal_id or root.lifecycle_state not in filters.lifecycle_states:
                continue
            if filters.report_type is not None and version.report_type != filters.report_type:
                continue
            if filters.topics is not None and not set(filters.topics) <= set(version.topics):
                continue
            if filters.tags is not None and not set(filters.tags) <= set(version.tags):
                continue
            wanted = filters.associated_with
            if wanted is not None and not any(
                (a.target_kind, a.target_ref) == (wanted.target_kind, wanted.target_ref)
                for a in head.associations
            ):
                continue
            if filters.created_from is not None and root.created_at < filters.created_from:
                continue
            if filters.created_to is not None and root.created_at >= filters.created_to:
                continue
            if filters.created_by is not None and root.creator.creator_id != filters.created_by:
                continue
            if filters.report_date_from is not None and (
                version.report_date is None or version.report_date < filters.report_date_from
            ):
                continue
            if filters.report_date_to is not None and (
                version.report_date is None or version.report_date > filters.report_date_to
            ):
                continue
            rank: int | None = None
            if query is not None:
                rank = in_memory_search_rank(
                    query,
                    version.title,
                    (
                        version.summary or "",
                        *version.topics,
                        *version.tags,
                        extract_search_text(head.content),
                    ),
                )
                if rank is None:
                    continue
            entry = CatalogEntry(
                report_id=report_id,
                title=version.title,
                report_type=version.report_type,
                topics=version.topics,
                tags=version.tags,
                summary=version.summary,
                report_date=version.report_date,
                lifecycle_state=root.lifecycle_state,
                lifecycle_revision=root.lifecycle_revision,
                head_version_id=root.head_version_id,
                head_version_number=root.head_version_number,
                created_at=root.created_at,
                updated_at=version.recorded_at,
                rank=rank,
                snippet=None if rank is None else (version.summary or version.title),
                creator=root.creator,
                held=root.held,
            )
            found.append(((rank or 0, root.created_at, report_id), entry))
        found.sort(key=lambda item: item[0], reverse=True)
        if after is not None:
            position = (after.rank or 0, after.sort_time, after.report_id)
            found = [item for item in found if item[0] < position]
        return tuple(entry for _key, entry in found[:limit])

    def _managed(self) -> dict[str, tuple[str, ReportContent]]:
        """Every `managed_blob` content object in the world: id -> (owner, content)."""
        found: dict[str, tuple[str, ReportContent]] = {}
        for (owner, report_id), _head in self._world.general_report_versions.items():
            for stored in self._versions(owner, report_id):
                if stored.storage_kind is StorageKind.MANAGED_BLOB:
                    found[stored.content_id] = (owner, stored.content)
        return found

    def managed_content(self, *, principal_id: str) -> tuple[ManagedContentRecord, ...]:
        return tuple(
            ManagedContentRecord(
                content_id=content_id,
                encoding=content.encoding,
                decoded_sha256=content.decoded_sha256,
                decoded_byte_count=content.decoded_byte_count,
                original_sha256=content.original_sha256,
                original_byte_count=content.original_byte_count,
            )
            for content_id, (owner, content) in sorted(self._managed().items())
            if owner == principal_id
        )

    def known_managed_content_ids(self) -> frozenset[str]:
        return frozenset(self._managed())


class _NoProjectDocumentRegister(ProjectDocumentRegisterRepository):
    """WP-NIX-2 register and corpus search over a `World` (FAST tier only).

    A FAST world owns no project, so both reads (and EIX-2's facts and document
    reads) are `not_found`. The SQL
    repository is proved in `tests/database/test_project_document_register.py`.
    """

    def owns_project(self, principal_id: str, project_id: str) -> bool:
        return False

    def project_roots(self, principal_id: str, project_id: str) -> list[Any]:
        return []

    def method_inputs(
        self, principal_id: str, project_id: str
    ) -> list[tuple[str, str, str | None, str | None, str | None, str | None]]:
        return []

    def register_rows(self, *args: object, **kwargs: object) -> list[Any]:
        return []

    def native_search(self, *args: object, **kwargs: object) -> list[Any]:
        return []

    # EIX-2 enrichment reads: a project nobody owns is refused before these.
    def top_facts(self, *args: object, **kwargs: object) -> dict[Any, Any]:
        return {}

    def facts_mentioning(self, *args: object, **kwargs: object) -> dict[Any, Any]:
        return {}

    def fact_candidates(self, *args: object, **kwargs: object) -> list[Any]:
        return []

    def enrichment_generation(self, principal_id: str, project_id: str) -> str:
        return "0:"

    def document_facts(self, *args: object, **kwargs: object) -> list[Any]:
        return []

    def conflicting_facts(self, *args: object, **kwargs: object) -> list[Any]:
        return []

    def document_notes(self, *args: object, **kwargs: object) -> list[Any]:
        return []

    def passage_locators(self, *args: object, **kwargs: object) -> dict[Any, Any]:
        return {}


class _ProjectDocuments(ProjectDocumentReadRepository):
    """WP-PDI-3 project-document reads over a `World` (FAST tier only).

    A FAST world registers no project-document catalog, so no project is the
    caller's registered project and every read is `not_found`; the rest answer
    nothing. The SQL repository is proved in
    `tests/database/test_project_document_reads.py`.
    """

    def owns_project(self, *args: object, **kwargs: object) -> bool:
        return False

    def registration(self, *args: object, **kwargs: object) -> None:
        return None

    def semantic_candidates(self, *args: object, **kwargs: object) -> tuple[list[object], bool]:
        return [], False

    def semantic_coverage(self, *args: object, **kwargs: object) -> object:
        from my_pa.domain.project_documents.semantic import SemanticCoverage

        return SemanticCoverage(eligible=0, indexed=0)

    def semantic_state(self, *args: object, **kwargs: object) -> None:
        return None

    def kind_states(self, *args: object, **kwargs: object) -> dict[str, object]:
        return {}

    def head(self, *args: object, **kwargs: object) -> None:
        return None

    def admission_by_id(self, *args: object, **kwargs: object) -> None:
        return None

    def coverage(self, *args: object, **kwargs: object) -> None:
        return None

    def current_count(self, *args: object, **kwargs: object) -> int:
        return 0

    def presence_counts(self, *args: object, **kwargs: object) -> dict[str, int]:
        return {}

    def content_status(self, *args: object, **kwargs: object) -> None:
        return None

    def admission_of_publication(self, *args: object, **kwargs: object) -> None:
        return None

    def previous_admission_id(self, *args: object, **kwargs: object) -> None:
        return None

    def ranked_items(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def ranked_passages(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def item_record(self, *args: object, **kwargs: object) -> None:
        return None

    def current_item(self, *args: object, **kwargs: object) -> None:
        return None

    def item_history(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def item_variants(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def located_passages(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def generation_items(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def library_coverage(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def association_heads(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def item_paths(self, *args: object, **kwargs: object) -> dict[object, str]:
        return {}

    def current_item_count(self, *args: object, **kwargs: object) -> int:
        return 0

    def version_paths(self, *args: object, **kwargs: object) -> dict[object, str]:
        return {}

    def folder_siblings(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def opening_texts(self, *args: object, **kwargs: object) -> dict[str, str]:
        return {}

    def current_item_versions(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def item_version(self, *args: object, **kwargs: object) -> None:
        return None

    def admission_before(self, *args: object, **kwargs: object) -> None:
        return None

    def changed_item_keys(self, *args: object, **kwargs: object) -> list[tuple[str, str]]:
        return []

    def change_counts(self, *args: object, **kwargs: object) -> dict[str, int]:
        return {}


class FakeUnitOfWork(UnitOfWork):
    """One transaction over a `World`, counting how it ended."""

    def __init__(self, world: World) -> None:
        self._world = world
        self._open = False
        self._record_events = FakeRecordEventStager(world.record_events)

    def __enter__(self) -> UnitOfWork:
        self._open = True
        self._record_events.begin()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._open = False
        self._record_events.settle(committed=exc is None)
        if exc is None:
            self._world.capture_lifecycle_events.extend(
                self._world.capture_lifecycle_pending_events
            )
            self._world.capture_lifecycle_receipts.update(
                self._world.capture_lifecycle_pending_receipts
            )
            self._world.commits += 1
        else:
            self._world.rollbacks += 1
        self._world.capture_lifecycle_pending_events.clear()
        self._world.capture_lifecycle_pending_receipts.clear()

    @property
    def record_events(self) -> RecordEventStager:
        return self._record_events

    @property
    def record_event_reader(self) -> RecordEventReader:
        return FakeRecordEventReader(self._world.record_events)

    @property
    def providers(self) -> SourceProviders:
        return self._world.providers

    @property
    def sources(self) -> SourceRepository:
        return _Sources(self._world)

    @property
    def enrollments(self) -> EnrollmentRepository:
        return _Enrollments(self._world)

    @property
    def operations(self) -> OperationQueue:
        return _Operations(self._world)

    @property
    def knowledge(self) -> KnowledgeRepository:
        return _Knowledge(self._world)

    @property
    def captures(self) -> CaptureRepository:
        return _Captures(self._world)

    @property
    def capture_lifecycle(self) -> CaptureLifecycleRepository:
        return _CaptureLifecycle(self._world)

    @property
    def reviews(self) -> ReviewRepository:
        return _Reviews(self._world)

    @property
    def write_requests(self) -> WriteRequestRepository:
        return _WriteRequests(self._world)

    @property
    def situations(self) -> SituationRepository:
        return _Situations(self._world)

    @property
    def projects(self) -> ProjectRepository:
        return _Projects(self._world)

    @property
    def pulse(self) -> PulseRepository:
        return _Pulse(self._world)

    @property
    def continuity_authoring(self) -> ContinuityAuthoringRepository:
        return _ContinuityAuthoring(self._world)

    @property
    def managed_documents(self) -> ManagedDocumentRepository:
        """The managed-document plane over this `World` (WP-28)."""
        return _ManagedDocuments(self._world)

    @property
    def tasks(self) -> TaskManagementRepository:
        """The task-management read plane over this `World` (WP-TM-03)."""
        return _TasksRead(self._world)

    @property
    def commitments(self) -> CommitmentManagementRepository:
        """The commitment-management read plane over this `World` (WP-TM-05)."""
        return _CommitmentsRead(self._world)

    @property
    def context_runs(self) -> ContextRunRepository:
        """Insert-only context-run metadata over this `World`."""
        return _ContextRuns(self._world)

    @property
    def context_preferences(self) -> ContextPreferenceRepository:
        """Append-only retrieval preferences over this `World`."""
        return _ContextPreferences(self._world)

    @property
    def goodnotes_semantics(self) -> GoodNotesSemanticRepository:
        """Immutable page-version work and semantic proposal receipts over this `World`."""
        return _GoodNotesSemantics(self._world)

    @property
    def goodnotes_durable_notes(self) -> object:
        """Empty browse/correct surface for FAST worlds with no Postgres partition."""
        return _GoodNotesDurableNotes()

    @property
    def canvas_workspaces(self) -> CanvasWorkspaceRepository:
        """Principal-partitioned canvas overlay over this `World`."""
        return _CanvasWorkspaces(self._world)

    def intelligence_for(self, principal_id: str) -> InMemoryIntelligenceStore:
        return self._world.intelligence

    @property
    def general_reports(self) -> GeneralReportRepository:
        """The general report plane over this `World` (Reports Modernization WP02)."""
        return _GeneralReports(self._world)

    @property
    def report_transfers(self) -> ReportTransferRepository:
        """The transfer sessions and chunk ledger over this `World` (Reports Modernization WP06)."""
        return _ReportTransfers(self._world)

    @property
    def entities(self) -> EntitiesRepository:
        """The relationship-intelligence entity plane over this `World`."""
        return _Entities(self._world, record_events=self._record_events)

    @property
    def meetings(self) -> MeetingRepository:
        """The Meeting records plane over this `World` (WP-MTG-04, plan D-31)."""
        return cast("MeetingRepository", _Meetings(self._world))

    @property
    def ingestion(self) -> IngestionRepository:
        """The WP3a ingestion lifecycle: not modelled in FAST worlds, as `issues`."""
        return cast("IngestionRepository", _UnmodelledPlane("ingestion"))

    @property
    def communications(self) -> CommunicationsRepository:
        """The WP3a communications rows: not modelled in FAST worlds, as `issues`."""
        return cast("CommunicationsRepository", _OwnerAddressesOnly("communications"))

    @property
    def meeting_prep(self) -> MeetingPrepRepository:
        """PREPLOOP WP2/WP3 prep plans, runs and the extraction ledger over this `World`."""
        return _MeetingPrep(self._world)

    @property
    def prep_reviews(self) -> PrepReviewRepository:
        """PREPLOOP WP4 grades and reviewer leases over this `World`."""
        return _PrepReviews(self._world)

    @property
    def prep_lessons(self) -> PrepLessonRepository:
        """PREPLOOP WP5/WP6 gaps and lessons over this `World` (always empty)."""
        return _PrepLessons(self._world)

    @property
    def entity_links(self) -> EntityLinkReadRepository:
        """WP-ELR-2a entity link reads over this `World` (always empty)."""
        return _EntityLinks(self._world)

    @property
    def project_documents(self) -> ProjectDocumentReadRepository:
        """WP-PDI-3 project-document reads over this `World` (no registration)."""
        return _ProjectDocuments()

    @property
    def project_document_register(self) -> ProjectDocumentRegisterRepository:
        """WP-NIX-2 register and corpus search: no project is owned in a FAST world."""
        return _NoProjectDocumentRegister()

    @property
    def project_document_mirror(self) -> ProjectDocumentMirrorRepository:
        """WP-PDI-3 mirror lookup: nothing is mirrored in a FAST world."""
        return UnregisteredProjectDocumentMirror()

    @property
    def project_document_classifications(self) -> ProjectDocumentClassificationRepository:
        """WP-PDI-11 native classification lookup: nothing is classified in a FAST world."""
        return NoProjectDocumentClassifications()

    @property
    def meeting_sync(self) -> MeetingSyncRepository:
        """The WP3b meeting sync staging and reconciliation rows over this `World`."""
        return _MeetingSync(self._world)

    @property
    def project_reports(self) -> ProjectReportsRepository:
        """The WP3P project-report rows over this `World`."""
        return _ProjectReports(self._world)

    @property
    def project_report_reads(self) -> ProjectReportReadsRepository:
        """The WP4P project-report reads over this `World`, with this unit's ingestion plane."""
        return _ProjectReportReads(self._world, lambda: self.ingestion)

    @property
    def issues(self) -> IssueRepository:
        """The record lineage S1 Issue plane: not modelled in FAST worlds.

        Every Issue capability runs against PostgreSQL (the database tier); a
        FAST world refuses any use rather than answering with invented rows.
        """
        return cast("IssueRepository", _UnmodelledPlane("issues"))

    @property
    def record_lineage(self) -> RecordLineageRepository:
        """Record lineage S1 links: not modelled in FAST worlds, as `issues`."""
        return cast("RecordLineageRepository", _UnmodelledPlane("record_lineage"))

    @property
    def issue_handoffs(self) -> IssueHandoffRepository:
        """Record lineage S2 handoffs: not modelled in FAST worlds, as `issues`."""
        return cast("IssueHandoffRepository", _UnmodelledPlane("issue_handoffs"))

    @property
    def issue_timeline(self) -> IssueTimelineRepository:
        """Record lineage S3 timeline: not modelled in FAST worlds, as `issues`."""
        return cast("IssueTimelineRepository", _UnmodelledPlane("issue_timeline"))

    @property
    def lineage_backfill(self) -> LineageBackfillRepository:
        """Record lineage S3 backfill ledger: not modelled in FAST worlds, as `issues`."""
        return cast("LineageBackfillRepository", _UnmodelledPlane("lineage_backfill"))

    @property
    def identity_history(self) -> object:
        """An empty authoritative projection for FAST worlds with no identity ledger."""

        class _EmptyIdentityHistory:
            @staticmethod
            def entries(
                principal_id: str,
                entity_id: str,
                *,
                limit: int,
                after: object | None = None,
            ) -> tuple[tuple[object, int], ...]:
                del principal_id, entity_id, limit, after
                return ()

        return _EmptyIdentityHistory()

    @property
    def relationship_memory_proposals(self) -> RelationshipMemoryProposalRepository:
        """The producer's one insert over this `World` (`WP-RI-B-05`).

        Composed unconditionally, for the reason `relationship_memory` below is:
        the base class's own property raises, so a unit of work that did not
        override it turns the producer handler into a crash rather than an
        answer, and `ApplicationService` reads the plane switches to decide
        whether to reach for it.
        """
        return _RelationshipMemoryProposals(self._world)

    @property
    def relationship_memory(self) -> RelationshipMemoryRepository:
        """The Relationship Memory plane over this `World` (WP-RM-01).

        Composed unconditionally, which is what makes the plane reachable in the
        FAST tier at all: the base class's own property raises
        `NotImplementedError`, so a unit of work that did not override it turns
        every memory handler into a crash rather than an answer, and
        `ApplicationService` reads `relationship_memory_enabled` to decide
        whether to reach for it.
        """
        return _RelationshipMemories(self._world)

    @property
    def audit(self) -> AuditSink:
        return _Audit(self._world)


class RecordingProvider(SourceProvider):
    """A real fixture provider that remembers which of its methods were called.

    The delegation is explicit rather than a `__getattr__` proxy, so the set of
    methods that exist here is the set the port declares — which is the point:
    a mutating call cannot be recorded because there is nothing to call.
    """

    def __init__(self, inner: SourceProvider) -> None:
        self._inner = inner
        self.calls: list[str] = []

    @property
    def source_id(self) -> str:
        return self._inner.source_id

    def list_children(self, parent_object_id: str | None = None) -> Iterator[SourceObject]:
        self.calls.append("list_children")
        return self._inner.list_children(parent_object_id)

    def metadata(self, source_object_id: str) -> SourceObject:
        self.calls.append("metadata")
        return self._inner.metadata(source_object_id)

    def fetch(self, source_object_id: str, *, max_bytes: int) -> SourceObjectContent:
        self.calls.append("fetch")
        return self._inner.fetch(source_object_id, max_bytes=max_bytes)


class FakeProviders(SourceProviders):
    """The lookup from a source identity to the adapter serving it.

    `lookups` records every identifier a use case *asked* about, which is one
    step earlier than `RecordingProvider.calls`. The distinction matters for the
    capture plane: a capture path that resolved a provider and then called
    nothing on it would leave `calls` empty and would still have reached for a
    source, and `ADR-003` clause 5 is a claim about reaching rather than about
    what was reached for.
    """

    def __init__(self, providers: dict[str, SourceProvider] | None = None) -> None:
        self.providers: dict[str, SourceProvider] = providers or {}
        self.lookups: list[str] = []

    def for_source(self, source_id: str) -> SourceProvider | None:
        self.lookups.append(source_id)
        return self.providers.get(source_id)


def operator(principal_id: str | None = None) -> Principal:
    """An authenticated operator: the only principal this build has."""
    return Principal(
        principal_id=principal_id or issue_identifier(IdKind.PRINCIPAL),
        kind=PrincipalKind.OPERATOR,
        authenticated=True,
    )


def metadata_for(capability: Capability, purpose: Purpose, principal: Principal) -> RequestMetadata:
    """The common request metadata a transport would have parsed."""
    return RequestMetadata(
        request_id=f"req-{capability.value}",
        capability=capability,
        purpose=purpose,
        principal_id=principal.principal_id,
        requested_at=WHEN,
    )


@pytest.fixture(autouse=True)
def gsqs_b0_workflow_root(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Isolate B0 workflow state per test without occupying the test `tmp_path`.

    Grove and other fixtures list `tmp_path` itself. A sibling directory there
    would become an extra child and steal the enrollment root.
    """
    root = tmp_path_factory.mktemp("gsqs-b0-workflow")
    monkeypatch.setenv(WORKFLOW_ROOT_ENV, str(root))
    return root


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def fixture_root(tmp_path: Path) -> Path:
    """A small synthetic tree: two readable documents, one gated PDF, one folder."""
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "notes.md").write_bytes(b"# Notes\n\nQuarterly revenue review for the north.\n")
    (root / "list.txt").write_bytes(b"pallets, docks, weekday assignments\n")
    (root / "statement.pdf").write_bytes(b"%PDF-1.4\nnot really a pdf\n")
    (root / "folder").mkdir()
    (root / "folder" / "inner.md").write_bytes(b"# Inner\n\nnested note\n")
    return root


def build_provider(root: Path, source_id: str) -> RecordingProvider:
    """A recording provider over a real fixture tree."""
    return RecordingProvider(FixtureSourceProvider(root, source_id))


class Scene:
    """One configured source, one real provider over it, and one enrollment.

    The four fixture entries are looked up by kind and media type rather than by
    name, because a name is exactly what the port refuses to disclose. The
    provider's call log is cleared after the setup listing, so a test's
    assertions are about what the *capability* did.
    """

    def __init__(self, world: World, root: Path) -> None:
        self.world = world
        self.principal = operator()
        world.producer_origins[self.principal.principal_id] = ProducerOrigin(
            principal_id=self.principal.principal_id,
            principal_kind=self.principal.kind,
            method="rule",
            method_version="synthetic-rule-producer.1",
        )
        self.source = world.add_source()
        self.provider: RecordingProvider = build_provider(root, self.source.source_id)
        children = {
            (child.kind, child.media_type): child for child in self.provider.list_children()
        }
        self.provider.calls.clear()
        self.folder = children[(ObjectKind.CONTAINER, None)]
        self.markdown = children[(ObjectKind.FILE, "text/markdown")]
        self.plain = children[(ObjectKind.FILE, "text/plain")]
        self.pdf = children[(ObjectKind.FILE, "application/pdf")]
        self.enrollment = world.add_enrollment(
            source_id=self.source.source_id,
            principal_id=self.principal.principal_id,
            object_ids=(
                self.folder.source_object_id,
                self.markdown.source_object_id,
                self.plain.source_object_id,
                self.pdf.source_object_id,
            ),
        )
        self.providers = FakeProviders({self.source.source_id: self.provider})
        # PC-CM-IMP-WP04's synthetic Constraint plane: one Project with a
        # configured calendar and one Constraint filed under one Category. Seeded
        # here beside the enrollment for the reason that one is seeded here --
        # every sweep that quantifies over `Capability` and drives each name
        # needs a well-formed request to make, and a `not_found` standing in for
        # an answer would prove nothing about the capability. The timezone is
        # explicit because the read plane fails closed without one, which is the
        # behaviour under test elsewhere rather than a default to paper over.
        self.constraint_project_id = issue_identifier(IdKind.PROJECT)
        self.constraint_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        #: PC-CM-IMP-WP07. A second Category and two more Constraints, seeded so
        #: the twelve authoring capabilities each have a record in the state they
        #: name: Publish needs a Draft, Reopen needs a closed record, and a
        #: reorder names every Category of the Project exactly once, which one
        #: Category cannot demonstrate.
        self.constraint_second_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_draft_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        self.constraint_closed_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        #: Three further Projects, so a harness that drives every capability in
        #: turn against one world does not have the twelve mutations collide with
        #: each other. Each operation names a record no other operation touches:
        #: a version conflict between two rows of the matrix would be an artefact
        #: of the fixture rather than a fact about the capability.
        self.constraint_mutation_project_id = issue_identifier(IdKind.PROJECT)
        self.constraint_category_project_id = issue_identifier(IdKind.PROJECT)
        self.constraint_reorder_project_id = issue_identifier(IdKind.PROJECT)
        #: PC-CM-RUN01-WP05. One further Project this Principal owns and nobody
        #: has configured, so `project_controls.configure` has somewhere to
        #: create a settings row without colliding with the four above.
        self.constraint_unconfigured_project_id = issue_identifier(IdKind.PROJECT)
        self.constraint_mutation_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_update_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_deactivate_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_first_ordered_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_second_ordered_category_id = issue_identifier(IdKind.CONSTRAINT_CATEGORY)
        self.constraint_update_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        self.constraint_transition_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        self.constraint_close_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        self.constraint_follow_up_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        self.constraint_void_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
        # PC-CM-RUN01-WP05. A real Project row for every synthetic Constraint
        # Project. Project ownership is now asked of `ProjectRepository` rather
        # than inferred from the presence of a settings row -- which is what the
        # stored composite foreign key has always required anyway, so a scene
        # with settings and no Project was describing a state the database would
        # refuse. `project_controls.status` also needs a Project with *no*
        # settings, which is `constraint_unconfigured_project_id` below.
        for owned_project in (
            self.constraint_project_id,
            self.constraint_mutation_project_id,
            self.constraint_category_project_id,
            self.constraint_reorder_project_id,
            self.constraint_unconfigured_project_id,
        ):
            world.constraint_projects.append(
                Project(
                    project_id=owned_project,
                    principal_id=self.principal.principal_id,
                    name=f"A Synthetic Constraint Project {owned_project[-6:]}",
                    state=ProjectState.ACTIVE,
                    opened_at=WHEN,
                    created_at=WHEN,
                    updated_at=WHEN,
                    version=1,
                )
            )
        world.constraint_settings[(self.principal.principal_id, self.constraint_project_id)] = (
            ConstraintProjectSettings(
                principal_id=self.principal.principal_id,
                project_id=self.constraint_project_id,
                timezone_name="UTC",
                version=1,
                created_at=WHEN,
                updated_at=WHEN,
            )
        )
        for extra_project in (
            self.constraint_mutation_project_id,
            self.constraint_category_project_id,
            self.constraint_reorder_project_id,
        ):
            world.constraint_settings[(self.principal.principal_id, extra_project)] = (
                ConstraintProjectSettings(
                    principal_id=self.principal.principal_id,
                    project_id=extra_project,
                    timezone_name="UTC",
                    version=1,
                    created_at=WHEN,
                    updated_at=WHEN,
                )
            )
        world.constraint_categories[
            (self.principal.principal_id, self.constraint_mutation_project_id)
        ] = (
            ConstraintCategoryRow(
                category_id=self.constraint_mutation_category_id,
                project_id=self.constraint_mutation_project_id,
                prefix="MUT",
                title="Mutation targets",
                description=None,
                display_order=1,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=6,
                issued_count=5,
                version=1,
                prefix_locked_at=WHEN,
            ),
        )
        world.constraint_categories[
            (self.principal.principal_id, self.constraint_category_project_id)
        ] = (
            ConstraintCategoryRow(
                category_id=self.constraint_update_category_id,
                project_id=self.constraint_category_project_id,
                prefix="UPD",
                title="Revisable",
                description=None,
                display_order=1,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=1,
                issued_count=0,
                version=1,
                prefix_locked_at=None,
            ),
            ConstraintCategoryRow(
                category_id=self.constraint_deactivate_category_id,
                project_id=self.constraint_category_project_id,
                prefix="DCT",
                title="Retirable",
                description=None,
                display_order=2,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=1,
                issued_count=0,
                version=1,
                prefix_locked_at=None,
            ),
        )
        world.constraint_categories[
            (self.principal.principal_id, self.constraint_reorder_project_id)
        ] = (
            ConstraintCategoryRow(
                category_id=self.constraint_first_ordered_category_id,
                project_id=self.constraint_reorder_project_id,
                prefix="ONE",
                title="First",
                description=None,
                display_order=1,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=1,
                issued_count=0,
                version=1,
                prefix_locked_at=None,
            ),
            ConstraintCategoryRow(
                category_id=self.constraint_second_ordered_category_id,
                project_id=self.constraint_reorder_project_id,
                prefix="TWO",
                title="Second",
                description=None,
                display_order=2,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=1,
                issued_count=0,
                version=1,
                prefix_locked_at=None,
            ),
        )
        world.constraint_categories[(self.principal.principal_id, self.constraint_project_id)] = (
            ConstraintCategoryRow(
                category_id=self.constraint_category_id,
                project_id=self.constraint_project_id,
                prefix="GEN",
                title="General",
                description=None,
                display_order=1,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=2,
                issued_count=1,
                version=1,
                prefix_locked_at=WHEN,
            ),
            ConstraintCategoryRow(
                category_id=self.constraint_second_category_id,
                project_id=self.constraint_project_id,
                prefix="SIT",
                title="Site",
                description=None,
                display_order=2,
                state=ConstraintCategoryState.ACTIVE,
                next_sequence=2,
                issued_count=1,
                version=1,
                prefix_locked_at=WHEN,
            ),
        )
        world.project_constraints[(self.principal.principal_id, self.constraint_id)] = (
            PersistedConstraintRecord(
                constraint_id=self.constraint_id,
                principal_id=self.principal.principal_id,
                lifecycle_state=ConstraintLifecycleState.IDENTIFIED,
                record_quality=ConstraintRecordQuality.NORMAL,
                origin=ConstraintOrigin.PRODUCT,
                version=1,
                created_at=WHEN,
                updated_at=WHEN,
                project_id=self.constraint_project_id,
                category_id=self.constraint_category_id,
                constraint_code="GEN-001",
                description="A synthetic Project control.",
                date_identified=WHEN.date(),
                due_date=WHEN.date(),
                published_at=WHEN,
            )
        )
        for index, mutation_target in enumerate(
            (
                self.constraint_update_id,
                self.constraint_transition_id,
                self.constraint_close_id,
                self.constraint_follow_up_id,
                self.constraint_void_id,
            ),
            start=1,
        ):
            world.project_constraints[(self.principal.principal_id, mutation_target)] = (
                PersistedConstraintRecord(
                    constraint_id=mutation_target,
                    principal_id=self.principal.principal_id,
                    lifecycle_state=ConstraintLifecycleState.IDENTIFIED,
                    record_quality=ConstraintRecordQuality.NORMAL,
                    origin=ConstraintOrigin.PRODUCT,
                    version=1,
                    created_at=WHEN,
                    updated_at=WHEN,
                    project_id=self.constraint_mutation_project_id,
                    category_id=self.constraint_mutation_category_id,
                    constraint_code=f"MUT-{index:03d}",
                    description="A synthetic mutation target.",
                    date_identified=WHEN.date(),
                    due_date=WHEN.date(),
                    published_at=WHEN,
                    bic=(PartyRef(kind=PartyKind.PRINCIPAL),),
                    responsible=(PartyRef(kind=PartyKind.PRINCIPAL),),
                )
            )
        world.project_constraints[(self.principal.principal_id, self.constraint_draft_id)] = (
            PersistedConstraintRecord(
                constraint_id=self.constraint_draft_id,
                principal_id=self.principal.principal_id,
                lifecycle_state=ConstraintLifecycleState.DRAFT,
                record_quality=ConstraintRecordQuality.NORMAL,
                origin=ConstraintOrigin.PRODUCT,
                version=1,
                created_at=WHEN,
                updated_at=WHEN,
                project_id=self.constraint_project_id,
                category_id=self.constraint_category_id,
                description="A synthetic Draft control.",
                date_identified=WHEN.date(),
                due_date=WHEN.date(),
                bic=(PartyRef(kind=PartyKind.PRINCIPAL),),
                responsible=(PartyRef(kind=PartyKind.PRINCIPAL),),
            )
        )
        world.project_constraints[(self.principal.principal_id, self.constraint_closed_id)] = (
            PersistedConstraintRecord(
                constraint_id=self.constraint_closed_id,
                principal_id=self.principal.principal_id,
                lifecycle_state=ConstraintLifecycleState.CLOSED,
                record_quality=ConstraintRecordQuality.NORMAL,
                origin=ConstraintOrigin.PRODUCT,
                version=1,
                created_at=WHEN,
                updated_at=WHEN,
                project_id=self.constraint_project_id,
                category_id=self.constraint_second_category_id,
                constraint_code="SIT-001",
                description="A synthetic closed control.",
                date_identified=WHEN.date(),
                due_date=WHEN.date(),
                completion_date=WHEN.date(),
                published_at=WHEN,
            )
        )
        # WP-MTG-04's synthetic Meeting plane (plan D-31): one series-bound
        # Meeting with fixed identifiers, seeded for the reason the Constraint
        # plane above is -- every sweep that quantifies over `Capability` needs a
        # well-formed request for each Meeting name, and a `not_found` standing in
        # for an answer would prove nothing. Fixed rather than minted so a payload
        # table and a command table built from two scenes name the same records.
        self.meeting_series_id = make_identifier(IdKind.MEETING_SERIES, "scenemeetingseries01")
        self.meeting_id = make_identifier(IdKind.MEETING, "scenemeeting00000001")
        world.meeting_series[(self.principal.principal_id, self.meeting_series_id)] = (
            MeetingSeriesView(
                meeting_series_id=self.meeting_series_id,
                title="A synthetic meeting series",
                version=1,
                created_at=WHEN,
                updated_at=WHEN,
            )
        )
        world.meetings[(self.principal.principal_id, self.meeting_id)] = MeetingRecord(
            meeting_id=self.meeting_id,
            meeting_series_id=self.meeting_series_id,
            title="A synthetic meeting",
            start_at=WHEN,
            end_at=None,
            timezone_name="UTC",
            status=MeetingStatus.SCHEDULED,
            cancelled_at=None,
            location_text=None,
            virtual_meeting_url=None,
            description=None,
            project_id=None,
            version=1,
            created_at=WHEN,
            updated_at=WHEN,
        )


#: The default `build_service` passes for the Constraint factory. A sentinel
#: rather than `None`, because `None` is the *meaningful* value a test about the
#: uncomposed build passes deliberately (PC-CM-IMP-WP07, T07-04) and a default of
#: `None` would make "not stated" and "deliberately absent" the same argument.
_COMPOSE_CONSTRAINTS: Final = cast("Callable[[], ConstraintManagementUnitOfWork]", object())


#: WP05b: "not stated" for `build_service`'s preservation store, distinct from the
#: meaningful `None` (no store composed), on the `_COMPOSE_CONSTRAINTS` precedent.
_COMPOSE_PRESERVATION: Final = cast("ReportContentStore", object())


def _unopened_program_read() -> ProgramReadUnitOfWork:
    """Record lineage S4: a composed Program read factory that FAST never opens."""
    raise AssertionError("a FAST test opened a Program read; prove it against a server")


def _unopened_schedule() -> ScheduleUnitOfWork:
    """CPM Workbench S5b-2: a composed Schedule factory that FAST never opens."""
    raise AssertionError("a FAST test opened a Schedule unit of work; prove it against a server")


def _unopened_schedule_p6() -> ScheduleP6UnitOfWork:
    """P6 XER import S7-4a: a composed P6 factory that FAST never opens."""
    raise AssertionError("a FAST test opened a P6 unit of work; prove it against a server")


def build_service(
    world: World,
    providers: FakeProviders,
    limits: EffectiveLimits = DEFAULT_LIMITS,
    managed_store: ManagedByteStore | None = None,
    relationship_intelligence_enabled: bool = True,
    relationship_intelligence_writes_enabled: bool = True,
    relationship_memory_enabled: bool = True,
    relationship_identity_correction_enabled: bool = True,
    producer_origins: ProducerOriginRegistry | None = None,
    knowledge_assertions_enabled: bool = False,
    lineage_enabled: bool = False,
    lineage_backfill_enabled: bool = False,
    program_reporting_enabled: bool = False,
    schedule_enabled: bool = False,
    schedule_p6_enabled: bool = False,
    constraint_management_unit_of_work: (
        Callable[[], ConstraintManagementUnitOfWork] | None
    ) = _COMPOSE_CONSTRAINTS,
    report_content_store: ReportContentStore | None = None,
    report_content_inline_max_bytes: int = INLINE_CONTENT_MAX_BYTES,
    report_preservation_store: ReportContentStore | None = _COMPOSE_PRESERVATION,
    report_transfer_staging: ReportTransferStaging | None = None,
    citation_enforcement: CitationEnforcement = CitationEnforcement.WARN,
) -> ApplicationService:
    """The service under test, with a fixed clock and in-memory repositories.

    `providers` is still a parameter and is no longer passed to the service.
    `ApplicationService` takes no `SourceProviders` any more — the lookup comes
    from the unit of work, because a provider resolves identifiers against rows
    the same transaction has to see — so the adapters go into the `World` the
    fake unit of work reads. Keeping the parameter is what lets a test say which
    adapters exist without knowing where the port hangs.
    """
    world.providers = providers
    return ApplicationService(
        unit_of_work=lambda: FakeUnitOfWork(world),
        limits=limits,
        clock=lambda: WHEN,
        # Composed by default, because a service composed *without* one publishes
        # a smaller capability set — and a suite that quantifies over `Capability`
        # would then be quantifying over names its own service refuses. A test
        # about the unconfigured build passes `None` explicitly and says so.
        managed_store=world.managed_store if managed_store is None else managed_store,
        # Wired by the same default reasoning: an `ApplicationService` composed
        # without these publishes no task/commitment mutation capability, and a
        # suite that quantifies over `Capability` would be quantifying over
        # names its own service refuses.
        task_management_unit_of_work=lambda: FakeTaskManagementUnitOfWork(world),
        commitment_management_unit_of_work=lambda: FakeCommitmentManagementUnitOfWork(world),
        # Composed by the same default reasoning again (PC-CM-IMP-WP04): a service
        # composed without this factory withholds the whole `constraints.` family,
        # and a suite that quantifies over `Capability` would be quantifying over
        # names its own service refuses. A test about the *uncomposed* build passes
        # `None` explicitly and says so.
        constraint_management_unit_of_work=(
            (lambda: FakeConstraintManagementUnitOfWork(world))
            if constraint_management_unit_of_work is _COMPOSE_CONSTRAINTS
            else constraint_management_unit_of_work
        ),
        # Enabled by the same default reasoning: the fifty-five `entities.` names are
        # withheld from a build that has not turned the plane on, and a suite
        # that quantifies over `Capability` would be quantifying over names its
        # own service refuses. A test about the *withheld* build passes `False`
        # explicitly and says so — `tests/contract/test_mcp_transport` is the one
        # that does, against a real child process.
        relationship_intelligence_enabled=relationship_intelligence_enabled,
        # Enabled by the same default reasoning, and conjoined with the plane
        # switch for the reason the memory one below is: `ApplicationService`
        # refuses the plane's thirty-eight writes unless *both* are on, and a
        # test that turns the plane off should not have to say so twice. A test
        # about the *read-only* build passes `False` explicitly and says so --
        # `tests/contract/test_entity_write_gate.py` is the one that does.
        relationship_intelligence_writes_enabled=(
            relationship_intelligence_enabled and relationship_intelligence_writes_enabled
        ),
        # Enabled by the same default reasoning again, and requiring the switch
        # above rather than standing alone: `ApplicationService` refuses the
        # nine `relationship_memory.` names unless *both* are on, because a
        # memory's subject is an Entity whose ownership the memory repository
        # proves by reading the entity partition. A build serving memories
        # without the plane that owns their subjects would be serving writes it
        # cannot validate, so a test that turns the entity plane off gets the
        # memory plane off with it and does not have to say so twice.
        relationship_memory_enabled=(
            relationship_intelligence_enabled and relationship_memory_enabled
        ),
        # Enabled by the same default reasoning, and conjoined with the write
        # switch above it for the reason that one is conjoined with the plane:
        # `Settings._check` refuses a process that turns this on without the
        # gates below it, and a test that turns the plane or the writes off
        # should not have to say so twice.
        #
        # **What "enabled" buys here is publication and not execution**, and the
        # difference is worth stating rather than discovering. With this on,
        # `capabilities.get` and the local tool list answer about
        # `entities.merge.preview` and `entities.merge`; the separately gated
        # exact `remote.operator` profile can publish them as well. Neither can be
        # *executed* against this `World`: `_Entities` implements none of the
        # sixteen identity-correction port methods, and a fake that
        # approximated a governed merge would let a unit test prove something
        # the server does not do. The merge is proved against a real server, in
        # `tests/database/test_identity_correction_merge.py` and
        # `tests/recovery/test_identity_correction_recovery.py`. A sweep that
        # *invokes* every capability passes `False` here and says so.
        relationship_identity_correction_enabled=(
            relationship_intelligence_enabled
            and relationship_intelligence_writes_enabled
            and relationship_identity_correction_enabled
        ),
        producer_origins=(
            ProducerOriginRegistry(world.producer_origins)
            if producer_origins is None
            else producer_origins
        ),
        # KLP-WP-03. **Off by default, unlike the planes above**, and the
        # difference is deliberate: this `World` has no Knowledge Assertion
        # repository, so a composed plane here could only crash. The plane's
        # behaviour is proved against a real server (`tests/database/
        # test_knowledge_*`); a FAST test about publication or routing passes
        # `True` and says so, and a sweep over `Capability` treats the Knowledge names
        # as uncomposed (`tests/contract/test_transport_parity.UNCOMPOSED_HERE`).
        knowledge_assertions_enabled=(
            relationship_intelligence_enabled and knowledge_assertions_enabled
        ),
        # Record lineage S1: off by default for the Knowledge reason above --
        # this `World` models no Issue rows (`FakeUnitOfWork.issues` refuses any
        # use). A FAST test about publication or the switch passes `True`.
        lineage_enabled=lineage_enabled,
        # Record lineage S3 (contract section 7.7): the backfill sub-switch, off
        # unless a test about it turns it on.
        lineage_backfill_enabled=lineage_backfill_enabled,
        # Record lineage S4 (contract section 7.6): the Program-reporting
        # sub-switch, off unless a test about it turns it on; on, the Program
        # read factory is composed as a stand-in no FAST test opens (the Program
        # reads are proved against a real server).
        program_reporting_enabled=program_reporting_enabled,
        program_read_unit_of_work=(_unopened_program_read if program_reporting_enabled else None),
        # CPM Workbench S5b-2 (contract section 3.1): the Schedule switch, off
        # unless a test about it turns it on; on, the Schedule factory is a
        # stand-in no FAST test opens (the plane is proved against a real server).
        schedule_enabled=schedule_enabled,
        schedule_unit_of_work=(_unopened_schedule if schedule_enabled else None),
        # P6 XER import S7-4a (contract section 10.2): the P6 switch, off unless a
        # test about it turns it on; the P6 factory is composed with the Schedule
        # one, as the gateway composes it, as a stand-in no FAST test opens.
        schedule_p6_enabled=schedule_p6_enabled,
        schedule_p6_unit_of_work=(_unopened_schedule_p6 if schedule_enabled else None),
        gsqs_b0_ports=WorkflowPorts(
            session_factory=lambda rasters: DiskContentSession(rasters),
            case_count=2,
        ),
        # WP05 C3: no report content store unless a test composes one (the
        # backward-compatible default: content above the threshold is refused).
        report_content_store=report_content_store,
        report_content_inline_max_bytes=report_content_inline_max_bytes,
        # WP05b H4: a fresh in-memory preservation store per service unless a
        # test states one; an explicit `None` is the uncomposed build, whose hold
        # placement is refused (`unavailable`, `preservation_store`).
        report_preservation_store=(
            InMemoryReportContentStore(ReportContentNamespace.PRESERVATION)
            if report_preservation_store is _COMPOSE_PRESERVATION
            else report_preservation_store
        ),
        # WP06 T14: no transfer staging unless a test composes one (with a
        # report content store), so the four uploads stay withheld by default.
        report_transfer_staging=report_transfer_staging,
        citation_enforcement=citation_enforcement,
    )


def seed_gsqs_b0_workflow(*, idempotency_key: str = "parity-gsqs-start") -> dict[str, object]:
    """Start one synthetic 2-case run in the per-test workflow root."""
    return start_workflow(
        workflow_root=Path(os.environ[WORKFLOW_ROOT_ENV]),
        repository_root=default_repository_root(),
        authorization_id=ADMITTED_SYNTHETIC_AUTHORIZATION_ID,
        campaign_class="SYNTHETIC",
        repetition=1,
        idempotency_key=idempotency_key,
        ports=WorkflowPorts(
            session_factory=lambda rasters: DiskContentSession(rasters),
            case_count=2,
        ),
    )


def staged_record(scene: Scene, *, text: str) -> KnowledgeRecord:
    """One stored record inside `scene`'s grant, so `knowledge.read` has an answer.

    Beside `staged_search` because it is the same kind of thing: what a
    persistence port would have returned, staged so a use case can be driven
    without a database. `text` is the caller's, because a test about redaction
    needs to plant its own marker in it.
    """
    record = KnowledgeRecord(
        knowledge_id=issue_identifier(IdKind.KNOWLEDGE),
        enrollment_id=scene.enrollment.enrollment_id,
        media_type="text/markdown",
        text=text,
        is_truncated=False,
        provenance=Provenance(
            source_id=scene.source.source_id,
            source_object_id=scene.markdown.source_object_id,
            version_id=scene.markdown.version_id,
            extractor="my_pa.text",
            extractor_version="1",
            observed_at=WHEN,
            processed_at=WHEN,
        ),
    )
    scene.world.records[(scene.enrollment.enrollment_id, record.knowledge_id)] = record
    return record


def staged_search(scene: Scene) -> SearchOutcome:
    """A page the knowledge port hands back, with its own assembled disclosure.

    Stands in for what `persistence.search` returns. The application is required
    to pass this disclosure through unchanged, because it was built from the
    coverage of the rows one statement snapshot saw and rebuilding it would
    replace a consistent answer with a plausible one.
    """
    match = SearchMatch(
        knowledge_id=issue_identifier(IdKind.KNOWLEDGE),
        label="Markdown document",
        snippet="quarterly revenue review",
        rank=RankCategory.STRONG,
        source_id=scene.source.source_id,
        source_object_id=scene.markdown.source_object_id,
        version_id=scene.markdown.version_id,
    )
    disclosure = Disclosure(
        scope=Scope(
            source_ids=(scene.source.source_id,),
            enrollment_ids=(scene.enrollment.enrollment_id,),
        ),
        coverage=Coverage(state=CoverageState.PROCESSED, eligible=1, processed=1),
        freshness=Freshness(observed_at=WHEN, state=FreshnessState.CURRENT_FOR_OBSERVED_VERSION),
        trust=Trust(level=TrustLevel.SOURCE_BOUND_DERIVED, basis=("lexical_index",)),
        classification=Classification.SYNTHETIC_TEST,
    )
    return SearchOutcome(matches=(match,), disclosure=disclosure)


def staged_capture(scene: Scene, *, text: str = "a synthetic note") -> CaptureVersion:
    """One stored capture inside `scene`'s world, so `capture.read` has an answer.

    Written through the port rather than pushed into `World` directly, so the
    version number, the supersession link, and the receipt are the ones the
    admission produces. A test that staged the rows by hand could stage a state
    the writer cannot reach.
    """
    unit_of_work = FakeUnitOfWork(scene.world)
    admission = unit_of_work.captures.admit(
        CaptureAdmissionRequest(
            capture_id=None,
            content=CaptureContent(text),
            idempotency_key=f"staged-capture-{len(scene.world.capture_keys)}",
            request_id="req-staged-capture",
            correlation_id=issue_identifier(IdKind.CORRELATION),
            principal_id=scene.principal.principal_id,
            audit_id=issue_identifier(IdKind.AUDIT),
            classification=Classification.PRIVATE_LOCAL,
            processing_policy=ProcessingPolicy.LOCAL_ONLY,
            server_received_at=WHEN,
            accepted_at=WHEN,
        ),
        principal_id=scene.principal.principal_id,
    )
    stored = unit_of_work.captures.version(
        admission.receipt.capture_id,
        version_id=admission.receipt.version_id,
        principal_id=scene.principal.principal_id,
    )
    assert stored is not None
    return stored


def staged_situation(
    scene: Scene, *, title: str = "quarterly planning", description: str | None = None
) -> Situation:
    """One stored Situation inside `scene`'s world, written through the port."""
    unit_of_work = FakeUnitOfWork(scene.world)
    return unit_of_work.situations.open_situation(
        principal_id=scene.principal.principal_id,
        title=title,
        description=description,
        object_refs=(),
    )


def staged_project(
    scene: Scene, *, name: str = "quarterly program", description: str | None = None
) -> Project:
    """One stored Project inside `scene`'s world, written through the port."""
    unit_of_work = FakeUnitOfWork(scene.world)
    return unit_of_work.projects.add_project(
        principal_id=scene.principal.principal_id,
        name=name,
        description=description,
        participants=(),
    )


def staged_managed_document(
    scene: Scene,
    *,
    title: str = "Synthetic managed note",
    body: bytes = b"# Synthetic managed note",
) -> ManagedDocumentReceipt:
    """One stored managed document inside `scene`'s world, so the reads have an answer.

    Written through `ManagedDocumentService` and the fake ports rather than
    pushed into `World` directly, for the reason `staged_capture` is: the version
    number, the supersession link and the receipt are then the ones an admission
    produces, and a test cannot stage a state the writer cannot reach.

    The Principal is `scene.principal`'s and is passed as the resolved partition,
    which is the same thing `ApplicationService`'s handlers pass.

    One per scene, like `staged_review_case`: a payload table and a command table
    that each staged their own would be naming two different documents, and the
    comparison between them would then be measuring the staging rather than the
    request.
    """
    for (owner, key), (_, receipt) in scene.world.managed_keys.items():
        if owner == scene.principal.principal_id and key.startswith("staged-managed-"):
            return receipt
    unit_of_work = FakeUnitOfWork(scene.world)
    store = scene.world.managed_store
    return ManagedDocumentService().create(
        unit_of_work.managed_documents,
        store,
        CreateManagedDocumentCommand(
            principal_id=scene.principal.principal_id,
            title=title,
            media_type="text/markdown",
            content=body,
            idempotency_key=f"staged-managed-{len(scene.world.managed_keys)}",
        ),
    )


def staged_review_case(scene: Scene, capture: CaptureVersion | None = None) -> ReviewCase:
    """One open consequential case, using identifiers every review command accepts."""
    if scene.world.review_cases:
        return scene.world.review_cases[0]
    version = capture or staged_capture(scene)
    case = ReviewCase(
        review_case_id=issue_identifier(IdKind.REVIEW_CASE),
        proposal_id=issue_identifier(IdKind.PROPOSAL),
        capture_id=version.capture_id,
        version_id=version.version_id,
        principal_id=version.owner_principal_id,
        proposal_type=ProposalType.COMMITMENT,
        proposal_state=ProposalState.NEEDS_REVIEW,
        risk_class=RiskClass.MODERATE,
        opened_at=WHEN,
    )
    scene.world.review_cases.append(case)
    return case


def staged_continuity_project(scene: Scene, *, name: str = "a synthetic project") -> Project:
    """One stored Continuity Project so `continuity.projects.read` can answer.

    Reused by `(principal_id, name)`, not by Principal alone: an HTTP/MCP
    negative sweep drives update and close in one pass over one scene, and a
    second call that returned the read's row would close a Project whose
    version the update had already moved.
    """
    existing = next(
        (
            row
            for row in scene.world.projects
            if row.principal_id == scene.principal.principal_id and row.name == name
        ),
        None,
    )
    if existing is not None:
        return existing
    project = Project(
        project_id=issue_identifier(IdKind.PROJECT),
        principal_id=scene.principal.principal_id,
        name=name,
        state=ProjectState.ACTIVE,
        opened_at=WHEN,
        created_at=WHEN,
        updated_at=WHEN,
        version=1,
    )
    scene.world.projects.append(project)
    return project


def staged_general_report(
    scene: Scene, *, archived: bool = False, label: str = "", held: bool = False
) -> str:
    """One standalone report in `scene`'s world (Reports Modernization WP03), its `grpt_` id.

    Written through the in-memory port, as `staged_capture` is. Idempotent: the
    same fixed key replays, so a payload table and a command table that each
    call this name the same report. `archived=True` stages a second report,
    archived once (lifecycle revision 1), so `reports.restore` has a legal move.
    A `label` stages a further distinct report under that name, so a table
    driving every capability over one world gives each lifecycle move its own.
    `held=True` (WP05b) stages it under a legal hold (hold revision 1), sealed
    into a throwaway in-memory preservation store, so `reports.hold.release`
    has a legal move.
    """
    reports = _GeneralReports(scene.world)
    principal_id = scene.principal.principal_id
    suffix = (
        ("archived" if archived else "active")
        + ("-held" if held else "")
        + (f"-{label}" if label else "")
    )
    published = reports.publish(
        PublicationRequest(
            title=f"a synthetic {suffix} standalone report",
            content=validate_content({"format": "markdown", "body": "Synthetic body."}),
            client_intent_id=f"staged-{suffix}",
        ),
        principal_id=principal_id,
        creator=derive_creator(CreatorKind.LOCAL_PRINCIPAL, principal_id),
        idempotency_key=f"staged-general-report-{suffix}",
        recorded_at=WHEN,
        correlation_id=issue_identifier(IdKind.CORRELATION),
        audit_id=issue_identifier(IdKind.AUDIT),
    )
    report_id = published.receipt.report_id
    if archived:
        reports.transition(
            LifecycleRequest(
                operation=LifecycleOperation.ARCHIVE,
                report_id=report_id,
                expected_lifecycle_revision=0,
            ),
            principal_id=principal_id,
            idempotency_key=f"staged-general-report-archive-{suffix}",
            recorded_at=WHEN,
            correlation_id=issue_identifier(IdKind.CORRELATION),
            audit_id=issue_identifier(IdKind.AUDIT),
        )
    if held:
        reports.place_hold(
            HoldRequest(HoldOperation.PLACE, report_id, 0, "Synthetic staged hold."),
            principal_id=principal_id,
            idempotency_key=f"staged-general-report-hold-{suffix}",
            authority=CustodyAuthority("local_operator", "local_cli"),
            recorded_at=WHEN,
            correlation_id=issue_identifier(IdKind.CORRELATION),
            audit_id=issue_identifier(IdKind.AUDIT),
            preservation_store=InMemoryReportContentStore(ReportContentNamespace.PRESERVATION),
            content_store=None,
        )
    return report_id


def staged_task(scene: Scene, *, title: str = "a synthetic task") -> TaskV2:
    """One stored task inside `scene`'s world, so `tasks.read` and its siblings answer.

    Written through `TaskManagementService`, the same reasoning `staged_capture`
    gives: the version number and the history entry are then the ones a real
    creation produces, and a test cannot stage a state the service cannot reach.

    One per Principal per scene, like `staged_managed_document`: a payload table
    and a command table that each staged their own would be naming two different
    tasks, and the comparison between them would then be measuring the staging
    rather than the request.
    """
    existing = next(
        (t for t in scene.world.tasks_v2 if t.principal_id == scene.principal.principal_id),
        None,
    )
    if existing is not None:
        return existing
    scene.world.work_evidence_refs.add((scene.principal.principal_id, "cap_origin0001origin0001"))
    service = TaskManagementService(unit_of_work=lambda: FakeTaskManagementUnitOfWork(scene.world))
    receipt = service.create_task(
        principal_id=scene.principal.principal_id,
        title=title,
        origin_kind=TaskOriginKind.EVIDENCE,
        origin_evidence_ref="cap_origin0001origin0001",
        actor=TaskMutationActor.PRINCIPAL,
        idempotency_key=f"staged-task-{len(scene.world.tasks_v2)}",
    )
    return receipt.task


def staged_commitment(
    scene: Scene,
    *,
    counterparty_entity_id: str | None = None,
    summary: str = "a synthetic commitment",
) -> CommitmentV2:
    """One stored commitment inside `scene`'s world, so the reads have an answer.

    Written through `CommitmentManagementService`, for the identical reason
    `staged_task` is, including the one-per-Principal-per-scene caching.
    """
    existing = next(
        (c for c in scene.world.commitments_v2 if c.principal_id == scene.principal.principal_id),
        None,
    )
    if existing is not None:
        return existing
    scene.world.work_evidence_refs.add((scene.principal.principal_id, "cap_origin0001origin0001"))
    entity_id = counterparty_entity_id or issue_identifier(IdKind.ENTITY)
    scene.world.current_counterparties.add((scene.principal.principal_id, entity_id))
    receipt = CommitmentManagementService(
        unit_of_work=lambda: FakeCommitmentManagementUnitOfWork(scene.world)
    ).create_commitment(
        principal_id=scene.principal.principal_id,
        counterparty_entity_id=entity_id,
        direction=CommitmentDirection.OWED_BY_PRINCIPAL,
        summary=summary,
        origin_evidence_ref="cap_origin0001origin0001",
        actor=TaskMutationActor.PRINCIPAL,
        idempotency_key=f"staged-commitment-{len(scene.world.commitments_v2)}",
    )
    return receipt.commitment


def staged_goodnotes_work(scene: Scene) -> GoodNotesPageWork:
    """One synthetic page-version handle so `goodnotes.work` and `.propose` answer.

    One per Principal per scene, like `staged_task`: a payload table and a
    command table that each staged their own would be naming two different
    versions. The digest is of synthetic bytes, never live personal content.
    """
    existing = next(
        (
            work
            for work in scene.world.goodnotes_work.values()
            if work.principal_id == scene.principal.principal_id
        ),
        None,
    )
    if existing is not None:
        return existing
    principal_id = scene.principal.principal_id
    work = GoodNotesPageWork(
        run_id=issue_stable_id("gnrun", principal_id, "staged-work"),
        page_version_id=issue_stable_id("gnver", principal_id, "staged-work"),
        principal_id=principal_id,
        content_sha256=hashlib.sha256(b"synthetic-goodnotes-page").hexdigest(),
        logical_page_id=issue_stable_id("gnlp", principal_id, "staged-work"),
        renderer_name="synthetic",
        renderer_version="1",
        render_profile_version="v1",
    )
    scene.world.goodnotes_work[(principal_id, work.run_id, work.page_version_id)] = work
    return work


def _staged_gray_png() -> bytes:
    """One-pixel grayscale PNG. Synthetic, never live handwriting."""
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return len(data).to_bytes(4, "big") + tag + data + crc.to_bytes(4, "big")

    ihdr = (1).to_bytes(4, "big") + (1).to_bytes(4, "big") + bytes([8, 0, 0, 0, 0])
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\x00\xff", 9))
        + chunk(b"IEND", b"")
    )


def staged_goodnotes_raster(scene: Scene) -> GoodNotesPageRaster:
    """One synthetic pinned raster so `goodnotes.content` answers."""
    work = staged_goodnotes_work(scene)
    existing = scene.world.goodnotes_rasters.get((work.principal_id, work.page_version_id))
    if existing is not None:
        return existing
    png = _staged_gray_png()
    raster = GoodNotesPageRaster(
        principal_id=work.principal_id,
        page_version_id=work.page_version_id,
        run_id=work.run_id,
        exact_render_sha256=hashlib.sha256(b"synthetic-goodnotes-raster").hexdigest(),
        png_sha256=hashlib.sha256(png).hexdigest(),
        byte_length=len(png),
        png_bytes=png,
        renderer_name="synthetic",
        renderer_version="1",
        render_profile_version="v1",
        created_at=WHEN,
    )
    scene.world.goodnotes_rasters[(work.principal_id, work.page_version_id)] = raster
    return raster


@pytest.fixture
def scene(world: World, fixture_root: Path) -> Scene:
    return Scene(world, fixture_root)


@pytest.fixture
def frozen_lineage_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze the clock the lineage per-page deadline reads (S3 section 7.2 step 5).

    `LINEAGE_DEADLINE_SECONDS` is wall time: on a loaded CI runner a page of a
    small synthetic graph can take longer than it, and the read answers
    `truncated_budget` with nodes and edges cut. A test that asserts an exact
    (`complete`) answer opts in with `pytest.mark.usefixtures`; the deadline
    itself is proven in `tests/database/test_lineage_bounds.py`, whose own
    `monkeypatch` of the clock wins over this one.
    """
    from my_pa.application import record_lineage

    monkeypatch.setattr(record_lineage, "_monotonic", lambda: 0.0)

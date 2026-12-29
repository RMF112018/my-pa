"""One normalised request, whichever protocol delivered it.

A driving adapter's whole job is to turn `(capability name, arguments)` into the
`(RequestMetadata, Command)` pair `ApplicationService.invoke` takes. This module
is that turn, and it is shared rather than per-transport because
`SPEC-AC-001` asks for two transports that produce *equal* pairs — a claim that
is proved by construction when both call this function, and only tested by
sampling when each has its own copy.

**There is no validation here, and that is the point.** `D-25` chose Starlette
over FastAPI precisely so that HTTP would not acquire a second validation layer
that MCP has no counterpart for. So every rule a request is held to is already
owned by something else: `RequestMetadata` is a `StrictModel`, which rejects an
unknown field, a bad purpose, a malformed principal identifier, and the wrong
contract version; each command's `__post_init__` rejects a malformed identifier,
a contradictory selector, and a non-positive count. What this module does is
*shape* conversion — a JSON array is not a tuple and a JSON string is not a
`Representation` — plus the one classification that shape conversion needs: a
`TypeError` from a constructor that was handed a field it does not have becomes
`invalid_request` rather than escaping as a crash.

**Failures are raised, never rendered.** Every refusal leaves as
`InvalidRequestError`, which the caller renders through
`application.errors.problem_detail` exactly as the application's own refusals
are rendered. A transport that built its own error body would be a second error
vocabulary, and the point of one validation path is that there is one of those
too.

**Nothing here reads a value into a message.** The refusals below carry no
`safe_details` at all: the field names this layer could report — `request_id`,
`purpose`, `requested_at` — are not members of `application.errors.SafeDetail`,
and that closed set is what keeps a rejected value out of a public error. A
command's own refusal carries its own token, so the details a caller does get
are the ones the application already vouches for.

**The one bound that lives here, and why it is not in a transport.**
`MAX_REQUEST_BYTES` is derived from the largest request the *contract* can
express, not from anything a protocol does, so it is a property of the request
and belongs beside the function that builds one. It was written in
`adapters/http/app.py` when HTTP was the only transport, and WP-4B2b moved it:
three transports importing a ceiling from one transport's module would say that
deleting HTTP breaks MCP, which is false, and a structural claim that is false
misleads the next reader more than a duplicated constant would. Enforcing it is
still each transport's own act — HTTP refuses on the declared `content-length`
before reading, and the other two measure a document the protocol has already
delivered — but the number they enforce is one number.

Schedule Scenarios S6-3 (schedule-scenarios contract S6-3-D12, S6-3-U01) is a
deliberate exception to "the largest request": a scenario change set (bounded at
4,194,304 canonical bytes) or a client-asserted output document (1,048,576)
larger than about 740 KiB is not admitted by this bound on any transport, and
the plane requests are not part of its derivation. Raising the bound is a
separate transport decision; clients split change sets across versions.
"""

from __future__ import annotations

import dataclasses
import re
from base64 import b64decode
from binascii import Error as BinasciiError
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from my_pa.application.commands import (
    REPORT_CATALOG_FILTER_FIELDS,
    REPORT_CATALOG_LEGACY_FIELDS,
    REPORT_PUBLISH_PIPELINE_FIELDS,
    AbortFileUpload,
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
    ArchiveRelationshipMemory,
    AssertRecordAssociation,
    AttachMeetingTranscript,
    BeginFileDownload,
    BeginFilePublication,
    BeginFileUpload,
    BeginIntelligenceCycle,
    BeginReportTransfer,
    BindConstraintExternalRefs,
    BindEntityIdentifier,
    BindMeetingProvider,
    BulkConfirmTasks,
    BulkPreviewTasks,
    CancelFilePublication,
    CheckpointKnowledgeDiscovery,
    CiteRecords,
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
    ConstraintUpdateField,
    ContestRecordAssociation,
    CopyFile,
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
    FinalizeFilePublication,
    FinalizeFileUpload,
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
    GetFileHistory,
    GetFilePublicationStatus,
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
    ListFiles,
    ListFileWorkspaces,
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
    ListStandupSignals,
    ListTaskComments,
    ListTasks,
    ListUnresolvedMentions,
    MakeFileDirectory,
    MergeEntities,
    MonitorFilePublications,
    MoveFile,
    ObserveEntityMention,
    PackStandupSignals,
    PlaceReportHold,
    PlanLineageBackfill,
    PrepareContext,
    PreviewConstraintSync,
    PreviewEntityMerge,
    PreviewEntitySplit,
    PreviewFile,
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
    ReadEntityLinks,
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
    ReadMeeting,
    ReadMeetingContext,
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
    ReadProjectDocument,
    ReadProjectDocumentChanges,
    ReadProjectDocumentCoverage,
    ReadProjectDocumentEnrichment,
    ReadProjectDocumentFacts,
    ReadProjectDocumentFamily,
    ReadProjectDocumentRegister,
    ReadProjectDocumentStatus,
    ReadRecordAssociationHistory,
    ReadRecordLineage,
    ReadRelatedProjectDocuments,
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
    RefinePrepPlan,
    ReinstateRecordAssociation,
    RejectScheduleBaseline,
    ReleaseReportHold,
    RenameFile,
    ReopenConstraint,
    ReopenIssue,
    ReorderConstraintCategories,
    ReportLineageBackfill,
    ReportPrepGaps,
    Representation,
    ResolveConstraintExternalRefs,
    ResolveConstraintSyncConflict,
    ResolveEntity,
    ResolveIntelligenceSet,
    ResolveProgramMembers,
    ResolveUnresolvedMention,
    RestoreCapture,
    RestoreEntity,
    RestoreFile,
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
    RevokeScheduleBaseline,
    RulePrepReview,
    SearchCaptures,
    SearchCommitments,
    SearchCommitmentsV2,
    SearchCommunications,
    SearchConstraints,
    SearchEntities,
    SearchFiles,
    SearchGoodNotes,
    SearchIntelligenceArtifacts,
    SearchKnowledge,
    SearchKnowledgeAssertions,
    SearchMeetings,
    SearchPortfolioConstraints,
    SearchPrepGaps,
    SearchProjectDocumentContent,
    SearchProjectDocumentCorpus,
    SearchProjectDocuments,
    SearchRelationshipMemories,
    SearchTasks,
    SemanticSearch,
    SetCommunicationStatusOverride,
    SetGoverningScheduleBaseline,
    SetReportRetention,
    SetScheduleP6CapturedFields,
    SplitEntity,
    StageFilePublication,
    StartGsqsB0,
    StatFile,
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
    TrashFile,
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
    WithdrawScheduleBaseline,
    WriteFileText,
)
from my_pa.application.errors import (
    InvalidRequestError,
    SafeDetail,
    UnsupportedError,
    invalid_choice,
)
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.domain.capture.proposal import ProposalState
from my_pa.domain.capture.review import (
    CorrectionPatch,
    Disposition,
    ReviewError,
    ReviewSubjectKind,
)
from my_pa.domain.capture.submission import CaptureKind
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.context import ContextPlane
from my_pa.domain.context.preference import ContextPreferenceAction
from my_pa.domain.identity.operation import (
    Capability,
    NativeSourceCapability,
    permitted_purposes,
)
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.intelligence.catalog import (
    ArtifactState,
    FocusAreaId,
    IntelligenceStage,
    ProducerRunState,
    ResolverSetId,
    SourceLaneId,
    parse_artifact_kind,
)
from my_pa.domain.meeting.model import (
    MeetingClearField,
    MeetingNotesMode,
    MeetingSortDirection,
    MeetingStatus,
    MeetingTimeScope,
)
from my_pa.domain.project_controls.category import ConstraintCategoryState
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintRecordQuality,
)
from my_pa.domain.project_controls.party import PartyKind, PartyRef
from my_pa.domain.project_controls.read_models import (
    ConstraintGrouping,
    ConstraintListScope,
    ConstraintRecentFilter,
    ConstraintSort,
    ConstraintSyncStateView,
    SortDirection,
)
from my_pa.domain.project_controls.sync import (
    ConstraintSyncResolution,
    NormalizedExternalConstraintRow,
)
from my_pa.domain.record_events import RecordEventFamily
from my_pa.domain.relationship.authoring import CallerNamespace
from my_pa.domain.relationship.entity import (
    AddressTypeCode,
    AffiliationTypeCode,
    AliasState,
    AliasType,
    AssignmentType,
    CommunicationMethodTypeCode,
    CommunicationUsageContextCode,
    CommunicationVerificationStatusCode,
    EntityRelationshipType,
    EntityStatus,
    EntityType,
    ExternalIdentifierNamespace,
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
from my_pa.domain.reports.catalog import ReportPlane
from my_pa.domain.reports.records import HistoryEntries
from my_pa.domain.situation.continuity import (
    CommitmentDirection,
    CommitmentState,
    CommitmentWorkView,
)
from my_pa.domain.situation.situation import ProjectSector, ProjectState, ProjectType
from my_pa.domain.source.enrollment import MAX_ENROLLMENT_ITEMS
from my_pa.domain.task.lifecycle import (
    TaskArchiveMode,
    TaskLifecycleState,
    TaskOriginKind,
    TaskPriority,
    TaskWorkView,
)
from my_pa.domain.task.role import TaskRole

__all__ = ["MAX_REQUEST_BYTES", "PAYLOAD_KEY", "normalize"]

#: Where a request's capability-specific fields live, separated from the common
#: metadata beside them. Separate rather than flat because the two are validated
#: by different owners — the envelope by `RequestMetadata`, the payload by the
#: command — and a flat document would make "which owner rejected this" a
#: question about field names.
PAYLOAD_KEY: Final = "payload"

#: An identifier in a JSON array: at most 72 characters, which is the bound
#: `domain.common.identifiers` enforces, plus the two quotes and the comma that
#: carry it. Restated rather than imported because that bound is private to the
#: module that enforces it — and checked rather than trusted, by
#: `test_the_request_ceiling_admits_the_largest_request_the_contract_allows`,
#: which builds identifiers at the real maximum and measures the result.
_IDENTIFIER_JSON_BYTES: Final = 75
#: An exact ISO calendar day (the project-report reads' `date_from` / `date_to`).
_ISO_DAY: Final = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

#: Everything a request carries that is not `sources.enroll`'s object list. An
#: enrollment may name 32 media types and neither the domain nor the contract
#: bounds one's length, so this is where a media type is bounded, at 128 bytes
#: each. The rest is small and enumerable: a request id and an idempotency key
#: at 128 characters each, a search query and a cursor at 512 characters and at
#: most four UTF-8 bytes per character, and a dozen short scalars. Eight
#: kibibytes covers all of it several times over.
_ENVELOPE_BYTES: Final = 32 * 128 + 8 * 1024

#: Most bytes one request may carry, derived from the largest request the
#: contract can express rather than chosen as a round number. `sources.enroll`
#: at its domain ceiling is that request: `MAX_ENROLLMENT_ITEMS` object
#: identifiers, and everything else beside them.
#:
#: `capture.create` at *its* domain ceiling is the other candidate and is
#: smaller: `MAX_CAPTURE_CHARACTERS` characters escape to at most six JSON bytes
#: each, which is under this bound with the envelope beside it. So the ceiling
#: the domain publishes for a capture is reachable over every transport rather
#: than being silently cut off by this one — which would refuse the largest legal
#: capture with `invalid_request` and no field to name.
#:
#: A caller can exceed this — `RequestMetadata.scope` takes identifier lists the
#: contract does not bound — and exceeding it is refused rather than truncated.
#: The declared scope is correlation input that authorization does not read, so
#: nothing is lost by bounding it here.
#:
#: It lives beside `normalize` rather than in a transport because it is derived
#: from the contract; see the module docstring. The Schedule Scenarios plane's
#: change sets and output documents are deliberately not part of the derivation
#: (S6-3-D12): their domain bounds exceed it, and this bound is not raised.
MAX_REQUEST_BYTES: Final = MAX_ENROLLMENT_ITEMS * _IDENTIFIER_JSON_BYTES + _ENVELOPE_BYTES


def _strings(value: object, detail: SafeDetail) -> tuple[str, ...]:
    """A JSON array of strings as the tuple a command declares.

    JSON has no tuple and no way to say "strings only", so this is conversion
    rather than validation. It refuses a non-string entry because the field it
    feeds — an enrollment's media-type allowlist — would otherwise reach the
    domain as a list containing an integer and fail as a `TypeError` from a
    regular expression, which is a crash where a refusal belongs.
    """
    if not isinstance(value, list):
        raise InvalidRequestError(detail)
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise InvalidRequestError(detail)
        items.append(item)
    return tuple(items)


def _get_capabilities(payload: Mapping[str, Any]) -> Command:
    return GetCapabilities(**payload)


def _get_canvas_workspace(payload: Mapping[str, Any]) -> Command:
    return GetCanvasWorkspace(**payload)


def _put_canvas_workspace(payload: Mapping[str, Any]) -> Command:
    """`canvas.workspace.put`: extra authority fields fail closed on the command."""
    return PutCanvasWorkspace(**payload)


def _list_sources(payload: Mapping[str, Any]) -> Command:
    return ListSources(**payload)


def _get_source_metadata(payload: Mapping[str, Any]) -> Command:
    return GetSourceMetadata(**payload)


def _fetch_source(payload: Mapping[str, Any]) -> Command:
    """`sources.fetch`, with the representation resolved to its enum member.

    Resolved here because `FetchSource` refuses anything that is not a
    `Representation`, so a caller's `"raw_bytes"` would otherwise be rejected for
    being a string rather than for naming something. An unresolvable string is
    refused with the same token the command uses, so the two paths report the
    same field.
    """
    named = payload.get("representation")
    if not isinstance(named, str):
        # Left alone: `FetchSource` refuses a non-string representation itself,
        # and an absent one takes the command's own default.
        return FetchSource(**payload)
    representation = _enum_or_invalid(named, Representation, SafeDetail.REPRESENTATION)
    return FetchSource(**{**payload, "representation": representation})


def _get_source_status(payload: Mapping[str, Any]) -> Command:
    return GetSourceStatus(**payload)


def _enroll_source(payload: Mapping[str, Any]) -> Command:
    """`sources.enroll`, with its two JSON arrays converted to tuples.

    Converted only when present: `object_ids` is optional, and an absent one
    means the request selects a root instead — a distinction `EnrollmentScope`
    enforces and this must not erase by supplying an empty tuple of its own.
    """
    converted = dict(payload)
    if "media_types" in converted:
        converted["media_types"] = _strings(converted["media_types"], SafeDetail.MEDIA_TYPES)
    if "object_ids" in converted:
        converted["object_ids"] = _strings(converted["object_ids"], SafeDetail.SOURCE_OBJECT_ID)
    return EnrollSource(**converted)


def _search_knowledge(payload: Mapping[str, Any]) -> Command:
    return SearchKnowledge(**payload)


def _read_knowledge(payload: Mapping[str, Any]) -> Command:
    return ReadKnowledge(**payload)


#: The two caller-supplied times a capture may carry, and the token each is
#: refused under. Both are optional and neither is ever defaulted from the other
#: or from the request clock (`QC-AC-012`).
_CAPTURE_MOMENTS: Mapping[str, SafeDetail] = MappingProxyType(
    {
        "client_created_at": SafeDetail.CLIENT_CREATED_AT,
        "occurred_at": SafeDetail.OCCURRED_AT,
    }
)


def _moments(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve a capture's optional times from RFC 3339 strings to datetimes.

    Shape conversion, like `_fetch_source`'s representation: JSON has no
    datetime, and the command refuses anything that is not one, so a caller's
    `"2026-08-03T09:00:00Z"` would otherwise be rejected for being a string
    rather than for naming a moment. `fromisoformat` accepts the `Z` suffix on
    Python 3.11 and later, which is the form the contract publishes.

    A key that is absent stays absent, and a key that is present and `null`
    stays `None`: the command distinguishes "the caller did not say" from "the
    caller said nothing", and both mean the same stored value here — but
    inventing one from the request clock would be the coercion `QC-AC-012`
    exists to prevent, so neither is filled in.
    """
    converted = dict(payload)
    for name, detail in _CAPTURE_MOMENTS.items():
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        try:
            converted[name] = datetime.fromisoformat(supplied)
        except ValueError:
            pass
        else:
            continue
        # Outside the handler: the original renders the rejected value.
        raise InvalidRequestError(detail)
    return converted


def _create_capture(payload: Mapping[str, Any]) -> Command:
    converted = _moments(payload)
    named = converted.get("capture_kind")
    if isinstance(named, str):
        converted["capture_kind"] = _enum_or_invalid(named, CaptureKind, SafeDetail.CAPTURE_KIND)
    return CreateCapture(**converted)


def _revise_capture(payload: Mapping[str, Any]) -> Command:
    return ReviseCapture(**_moments(payload))


def _read_capture(payload: Mapping[str, Any]) -> Command:
    return ReadCapture(**payload)


def _list_captures(payload: Mapping[str, Any]) -> Command:
    return ListCaptures(**payload)


def _search_captures(payload: Mapping[str, Any]) -> Command:
    return SearchCaptures(**payload)


def _archive_capture(payload: Mapping[str, Any]) -> Command:
    return ArchiveCapture(**payload)


def _restore_capture(payload: Mapping[str, Any]) -> Command:
    return RestoreCapture(**payload)


def _reveal_subject(payload: Mapping[str, Any]) -> Command:
    return RevealSubject(**payload)


def _list_review_cases(payload: Mapping[str, Any]) -> Command:
    """`review.list`, with its two closed-vocabulary filters named rather than raw.

    A caller sends `"entity_proposal"` and `"needs_review"` as strings; the
    command takes the enum members, so the strings are converted here and a
    string outside either vocabulary is refused with the field it named. Doing
    it here rather than in the command keeps `ReviewSubjectKind` and
    `ProposalState` out of a transport payload's type, which is the same
    division `_decide_review_case` already makes for `disposition`.
    """
    converted = dict(payload)
    named = converted.get("subject_kind")
    if isinstance(named, str):
        converted["subject_kind"] = _enum_or_invalid(named, ReviewSubjectKind, SafeDetail.SUBJECT)
    state = converted.get("state")
    if isinstance(state, str):
        converted["state"] = _enum_or_invalid(state, ProposalState, SafeDetail.LIFECYCLE_STATE)
    return ListReviewCases(**converted)


def _get_pulse(payload: Mapping[str, Any]) -> Command:
    return GetPulse(**payload)


def _list_situations(payload: Mapping[str, Any]) -> Command:
    return ListSituations(**payload)


def _list_projects(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    named = converted.get("state")
    if isinstance(named, str):
        converted["state"] = _enum_or_invalid(named, ProjectState, SafeDetail.SELECTOR)
    return ListProjects(**converted)


def _read_project(payload: Mapping[str, Any]) -> Command:
    return ReadProject(**payload)


#: The six Project schedule dates, converted the same way everywhere they appear.
_PROJECT_DATE_FIELDS: Final[tuple[str, ...]] = (
    "scheduled_start",
    "contract_start",
    "actual_start",
    "scheduled_finish",
    "contract_finish",
    "actual_finish",
)


_WHOLE_CENTS = Decimal("0.01")


def _project_value(value: object) -> object:
    """One USD amount as a `Decimal`, or exactly what arrived.

    Only a JSON number converts: a string, a boolean or anything else is passed
    through for the command to refuse, so `value` is never parsed from text.
    Converts via `str(value)` rather than `Decimal(value)` directly, so a JSON
    number never inherits a binary float's representation error. An amount in
    whole cents is restated at exactly two places (`1000` becomes `1000.00`), so
    the echoed amount is the one a later read returns; anything else (a third
    decimal place, a non-finite float) is passed through for the command to refuse.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return value
    if not amount.is_finite() or int(amount.as_tuple().exponent) < -2:
        return amount
    try:
        return amount.quantize(_WHOLE_CENTS)
    except InvalidOperation:
        return amount


def _convert_project_data_fields(converted: dict[str, Any]) -> dict[str, Any]:
    """The 16-field shape conversion shared by create and update.

    Leniently converts; a value that does not convert is passed through
    unchanged and the command's own `__post_init__` is what refuses it.
    """
    for name in _PROJECT_DATE_FIELDS:
        if name in converted:
            converted[name] = _constraint_date(converted[name])
    if "sector" in converted:
        converted["sector"] = _entity_member(converted["sector"], ProjectSector)
    if "type" in converted:
        converted["type"] = _entity_member(converted["type"], ProjectType)
    if "value" in converted:
        converted["value"] = _project_value(converted["value"])
    # Trimmed so `" 12 "` and `"12"` are one number to the uniqueness rule; a
    # value that trims to blank still reaches the command, which refuses it.
    project_number = converted.get("project_number")
    if isinstance(project_number, str) and project_number.strip():
        converted["project_number"] = project_number.strip()
    aliases = converted.get("aliases")
    if isinstance(aliases, list):
        converted["aliases"] = tuple(aliases)
    return converted


def _create_project(payload: Mapping[str, Any]) -> Command:
    return CreateProject(**_convert_project_data_fields(dict(payload)))


def _update_project(payload: Mapping[str, Any]) -> Command:
    converted = _convert_project_data_fields(dict(payload))
    named = converted.get("state")
    if isinstance(named, str):
        converted["state"] = _enum_or_invalid(named, ProjectState, SafeDetail.SELECTOR)
    clear_fields = converted.get("clear_fields")
    if isinstance(clear_fields, list):
        converted["clear_fields"] = tuple(clear_fields)
    return UpdateProject(**converted)


def _close_project(payload: Mapping[str, Any]) -> Command:
    return CloseProject(**payload)


def _create_situation(payload: Mapping[str, Any]) -> Command:
    return CreateSituation(**payload)


def _record_task(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    supplied = converted.get("due_at")
    if isinstance(supplied, str):
        try:
            converted["due_at"] = datetime.fromisoformat(supplied)
        except ValueError:
            raise InvalidRequestError(SafeDetail.DUE_AT) from None
    return RecordTask(**converted)


def _get_corpus_coverage(payload: Mapping[str, Any]) -> Command:
    return GetCorpusCoverage(**payload)


def _read_task(payload: Mapping[str, Any]) -> Command:
    return ReadTask(**payload)


def _list_tasks(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    named = converted.get("archive_mode")
    if isinstance(named, str):
        converted["archive_mode"] = _enum_or_invalid(named, TaskArchiveMode, SafeDetail.SELECTOR)
    named = converted.get("lifecycle_state")
    if isinstance(named, str):
        converted["lifecycle_state"] = _enum_or_invalid(
            named, TaskLifecycleState, SafeDetail.LIFECYCLE_STATE
        )
    named = converted.get("priority")
    if isinstance(named, str):
        converted["priority"] = _enum_or_invalid(named, TaskPriority, SafeDetail.PRIORITY)
    named = converted.get("work_view")
    if isinstance(named, str):
        converted["work_view"] = _enum_or_invalid(named, TaskWorkView, SafeDetail.SELECTOR)
    named_date = converted.get("work_date")
    if isinstance(named_date, str):
        try:
            converted["work_date"] = date.fromisoformat(named_date)
        except ValueError:
            raise InvalidRequestError(SafeDetail.SELECTOR) from None
    return ListTasks(**converted)


def _search_tasks(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    named = converted.get("archive_mode")
    if isinstance(named, str):
        converted["archive_mode"] = _enum_or_invalid(named, TaskArchiveMode, SafeDetail.SELECTOR)
    named = converted.get("work_view")
    if isinstance(named, str):
        converted["work_view"] = _enum_or_invalid(named, TaskWorkView, SafeDetail.SELECTOR)
    named_date = converted.get("work_date")
    if isinstance(named_date, str):
        try:
            converted["work_date"] = date.fromisoformat(named_date)
        except ValueError:
            raise InvalidRequestError(SafeDetail.SELECTOR) from None
    return SearchTasks(**converted)


def _get_task_history(payload: Mapping[str, Any]) -> Command:
    return GetTaskHistory(**payload)


def _task_moment(converted: dict[str, Any], field_name: str, detail: SafeDetail) -> None:
    """Resolve one of a task command's optional RFC 3339 fields in place.

    The same shape conversion `_moments` performs for a capture's two moments,
    generalised over a field name because the task-write plane has three of
    them (`due_at`, `scheduled_at`, `deferred_until`) spread across two
    commands rather than one fixed pair on one command.
    """
    supplied = converted.get(field_name)
    if not isinstance(supplied, str):
        return
    try:
        converted[field_name] = datetime.fromisoformat(supplied)
    except ValueError:
        raise InvalidRequestError(detail) from None


def _create_task(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    _task_moment(converted, "due_at", SafeDetail.DUE_AT)
    named = converted.get("priority")
    if isinstance(named, str):
        converted["priority"] = _enum_or_invalid(named, TaskPriority, SafeDetail.PRIORITY)
    named = converted.get("role")
    if isinstance(named, str):
        converted["role"] = _enum_or_invalid(named, TaskRole, SafeDetail.SELECTOR)
    named = converted.get("origin_kind")
    if isinstance(named, str):
        converted["origin_kind"] = _enum_or_invalid(named, TaskOriginKind, SafeDetail.ORIGIN_KIND)
    return CreateTask(**converted)


def _list_task_comments(payload: Mapping[str, Any]) -> Command:
    return ListTaskComments(**payload)


def _create_task_comment(payload: Mapping[str, Any]) -> Command:
    return CreateTaskComment(**payload)


def _update_task(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    _task_moment(converted, "due_at", SafeDetail.DUE_AT)
    _task_moment(converted, "scheduled_at", SafeDetail.SCHEDULED_AT)
    _task_moment(converted, "deferred_until", SafeDetail.DEFERRED_UNTIL)
    named = converted.get("priority")
    if isinstance(named, str):
        converted["priority"] = _enum_or_invalid(named, TaskPriority, SafeDetail.PRIORITY)
    named = converted.get("role")
    if isinstance(named, str):
        converted["role"] = _enum_or_invalid(named, TaskRole, SafeDetail.SELECTOR)
    return UpdateTask(**converted)


def _transition_task(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    named = converted.get("to_state")
    if isinstance(named, str):
        converted["to_state"] = _enum_or_invalid(
            named, TaskLifecycleState, SafeDetail.LIFECYCLE_STATE
        )
    return TransitionTask(**converted)


def _mutations(value: object) -> tuple[dict[str, object], ...]:
    """A JSON array of objects as the tuple of mappings `BulkPreviewTasks` holds.

    Each entry stays a `dict` for the command boundary. The application bulk
    normalizer then enforces the closed update/transition vocabulary, canonical
    ordering, bounds, and digest; creation is not a bulk mutation.
    """
    if not isinstance(value, list):
        raise InvalidRequestError(SafeDetail.MUTATIONS)
    mutations: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            raise InvalidRequestError(SafeDetail.MUTATIONS)
        mutations.append(item)
    return tuple(mutations)


def _bulk_preview_tasks(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if "mutations" in converted:
        converted["mutations"] = _mutations(converted["mutations"])
    return BulkPreviewTasks(**converted)


def _bulk_confirm_tasks(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if "mutations" in converted:
        converted["mutations"] = _mutations(converted["mutations"])
    return BulkConfirmTasks(**converted)


def _read_commitment(payload: Mapping[str, Any]) -> Command:
    return ReadCommitment(**payload)


def _list_commitments(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    named = converted.get("direction")
    if isinstance(named, str):
        converted["direction"] = _enum_or_invalid(named, CommitmentDirection, SafeDetail.SELECTOR)
    named = converted.get("state")
    if isinstance(named, str):
        converted["state"] = _enum_or_invalid(named, CommitmentState, SafeDetail.SELECTOR)
    named = converted.get("work_view")
    if isinstance(named, str):
        converted["work_view"] = _enum_or_invalid(named, CommitmentWorkView, SafeDetail.SELECTOR)
    named_date = converted.get("work_date")
    if isinstance(named_date, str):
        try:
            converted["work_date"] = date.fromisoformat(named_date)
        except ValueError:
            raise InvalidRequestError(SafeDetail.SELECTOR) from None
    return ListCommitments(**converted)


def _search_commitments(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    named = converted.get("direction")
    if isinstance(named, str):
        converted["direction"] = _enum_or_invalid(named, CommitmentDirection, SafeDetail.SELECTOR)
    named = converted.get("state")
    if isinstance(named, str):
        converted["state"] = _enum_or_invalid(named, CommitmentState, SafeDetail.SELECTOR)
    named = converted.get("work_view")
    if isinstance(named, str):
        converted["work_view"] = _enum_or_invalid(named, CommitmentWorkView, SafeDetail.SELECTOR)
    named_date = converted.get("work_date")
    if isinstance(named_date, str):
        try:
            converted["work_date"] = date.fromisoformat(named_date)
        except ValueError:
            raise InvalidRequestError(SafeDetail.SELECTOR) from None
    return SearchCommitments(**converted)


def _work_filters(payload: Mapping[str, Any]) -> dict[str, Any]:
    """`commitments.list` / `.search`'s closed selectors and work date, converted.

    The same conversion `_list_commitments` and `_search_commitments` apply,
    for their record lineage S4 v2 siblings (S4 contract section 7.3), which
    take exactly the v1 request plus `project_ids`.
    """
    converted = dict(payload)
    named = converted.get("direction")
    if isinstance(named, str):
        converted["direction"] = _enum_or_invalid(named, CommitmentDirection, SafeDetail.SELECTOR)
    named = converted.get("state")
    if isinstance(named, str):
        converted["state"] = _enum_or_invalid(named, CommitmentState, SafeDetail.SELECTOR)
    named = converted.get("work_view")
    if isinstance(named, str):
        converted["work_view"] = _enum_or_invalid(named, CommitmentWorkView, SafeDetail.SELECTOR)
    named_date = converted.get("work_date")
    if isinstance(named_date, str):
        try:
            converted["work_date"] = date.fromisoformat(named_date)
        except ValueError:
            raise InvalidRequestError(SafeDetail.SELECTOR) from None
    return _with_project_ids(converted)


def _with_project_ids(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    if converted.get("project_ids") is not None:
        converted["project_ids"] = _strings(converted["project_ids"], SafeDetail.PROJECT_IDS)
    return converted


def _program_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    if "program_entity_ids" in converted:
        converted["program_entity_ids"] = _strings(
            converted["program_entity_ids"], SafeDetail.PROGRAM_ENTITY_IDS
        )
    return converted


def _schedule_activities_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    if converted.get("hierarchy_prefix") is not None:
        converted["hierarchy_prefix"] = _strings(
            converted["hierarchy_prefix"], SafeDetail.HIERARCHY_PREFIX
        )
    return converted


def _p6_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """P6 XER import S7-4a: arrays become tuples (`field_keys`, `fields`, `filter`).

    Only the container converts; the command checks every item's type and the
    section 7.7 grammar, so a non-list value reaches it unchanged and is refused
    there naming its field.
    """
    converted = dict(payload)
    for name in ("field_keys", "fields", "filter"):
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return converted


def _get_commitment_history(payload: Mapping[str, Any]) -> Command:
    return GetCommitmentHistory(**payload)


def _waiting_on(payload: Mapping[str, Any]) -> Command:
    return WaitingOn(**payload)


def _create_commitment(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    _task_moment(converted, "due_at", SafeDetail.DUE_AT)
    named = converted.get("direction")
    if isinstance(named, str):
        converted["direction"] = _enum_or_invalid(named, CommitmentDirection, SafeDetail.SELECTOR)
    return CreateCommitment(**converted)


def _update_commitment(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    _task_moment(converted, "due_at", SafeDetail.DUE_AT)
    return UpdateCommitment(**converted)


def _close_commitment(payload: Mapping[str, Any]) -> Command:
    return CloseCommitment(**payload)


def _prepare_context(payload: Mapping[str, Any]) -> Command:
    """`context.prepare`, with JSON arrays converted to the tuples the command holds.

    Shape conversion, like `_enroll_source`: JSON has no tuple and no enum, so a
    caller's `["knowledge"]` would otherwise be rejected for being a list of
    strings rather than for naming a plane. An unresolvable string is refused
    with the same token the command uses.
    """
    converted = dict(payload)
    if "subject_hints" in converted:
        converted["subject_hints"] = _strings(converted["subject_hints"], SafeDetail.SUBJECT_HINTS)
    if "requested_planes" in converted:
        named = converted["requested_planes"]
        if not isinstance(named, list):
            raise InvalidRequestError(SafeDetail.REQUESTED_PLANES)
        planes: list[ContextPlane] = []
        for item in named:
            if not isinstance(item, str):
                raise InvalidRequestError(SafeDetail.REQUESTED_PLANES)
            planes.append(_enum_or_invalid(item, ContextPlane, SafeDetail.REQUESTED_PLANES))
        converted["requested_planes"] = tuple(planes)
    return PrepareContext(**converted)


def _record_context_feedback(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if "action" in converted:
        named = converted["action"]
        if not isinstance(named, str):
            raise InvalidRequestError(SafeDetail.ACTION)
        converted["action"] = _enum_or_invalid(named, ContextPreferenceAction, SafeDetail.ACTION)
    return RecordContextFeedback(**converted)


def _get_goodnotes_work(payload: Mapping[str, Any]) -> Command:
    return GetGoodNotesWork(**payload)


def _list_goodnotes_notebooks(payload: Mapping[str, Any]) -> Command:
    return ListGoodNotesNotebooks(**payload)


def _list_goodnotes_pages(payload: Mapping[str, Any]) -> Command:
    return ListGoodNotesPages(**payload)


def _list_goodnotes_runs(payload: Mapping[str, Any]) -> Command:
    return ListGoodNotesRuns(**payload)


def _read_goodnotes(payload: Mapping[str, Any]) -> Command:
    return ReadGoodNotes(**payload)


def _search_goodnotes(payload: Mapping[str, Any]) -> Command:
    return SearchGoodNotes(**payload)


def _correct_goodnotes(payload: Mapping[str, Any]) -> Command:
    return CorrectGoodNotes(**payload)


def _pull_goodnotes_work(payload: Mapping[str, Any]) -> Command:
    return PullGoodNotesWork(**payload)


def _complete_goodnotes_pull(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if "assignment_ids" in converted:
        converted["assignment_ids"] = _strings(
            converted["assignment_ids"], SafeDetail.ASSIGNMENT_ID
        )
    return CompleteGoodNotesPull(**converted)


def _get_goodnotes_pull_status(payload: Mapping[str, Any]) -> Command:
    return GetGoodNotesPullStatus(**payload)


def _start_gsqs_b0(payload: Mapping[str, Any]) -> Command:
    return StartGsqsB0(**payload)


def _get_gsqs_b0_status(payload: Mapping[str, Any]) -> Command:
    return GetGsqsB0Status(**payload)


def _search_entities(payload: Mapping[str, Any]) -> Command:
    return SearchEntities(**payload)


def _get_entity(payload: Mapping[str, Any]) -> Command:
    return GetEntity(**payload)


def _resolve_entity(payload: Mapping[str, Any]) -> Command:
    """`entities.resolve`, with `as_of` parsed from the wire's RFC 3339 string.

    Shape conversion, for the reason `_moments` gives: JSON has no datetime, and
    the command refuses anything that is not one, so a caller's
    `"2026-08-18T12:00:00Z"` would otherwise be rejected for being a string
    rather than for naming a moment.
    """
    converted = dict(payload)
    supplied = converted.get("as_of")
    if supplied is not None:
        if not isinstance(supplied, str):
            raise InvalidRequestError(SafeDetail.OCCURRED_AT)
        try:
            converted["as_of"] = datetime.fromisoformat(supplied)
        except ValueError:
            raise InvalidRequestError(SafeDetail.OCCURRED_AT) from None
    return ResolveEntity(**converted)


def _get_entity_context(payload: Mapping[str, Any]) -> Command:
    return GetEntityContext(**payload)


def _get_entity_relationships(payload: Mapping[str, Any]) -> Command:
    return GetEntityRelationships(**payload)


def _get_entity_graph(payload: Mapping[str, Any]) -> Command:
    """`entities.graph`, with `as_of` parsed and `relationship_types` as a tuple.

    JSON has neither datetime nor tuple. The command refuses a string `as_of`
    and a list of types, so conversion belongs here — the same reason
    `_resolve_entity` parses `as_of` rather than leaving the string for the
    constructor to reject as the wrong shape.
    """
    converted = dict(payload)
    supplied = converted.get("as_of")
    if supplied is not None:
        if not isinstance(supplied, str):
            raise InvalidRequestError(SafeDetail.AS_OF)
        try:
            converted["as_of"] = datetime.fromisoformat(supplied)
        except ValueError:
            raise InvalidRequestError(SafeDetail.AS_OF) from None
    types = converted.get("relationship_types")
    if isinstance(types, list):
        converted["relationship_types"] = tuple(types)
    return GetEntityGraph(**converted)


def _list_unresolved_mentions(payload: Mapping[str, Any]) -> Command:
    return ListUnresolvedMentions(**payload)


#: The directed-relationship times a caller may supply. Separate from
#: `_MEMORY_MOMENTS` for the reason that mapping is separate from
#: `_CAPTURE_MOMENTS`: the planes carry different fields, and one shared mapping
#: would convert a key on a command that has no such field.
_DIRECTED_MOMENTS: Mapping[str, SafeDetail] = MappingProxyType(
    {
        "effective_from": SafeDetail.EFFECTIVE_FROM,
        "effective_to": SafeDetail.EFFECTIVE_TO,
        "effective_end": SafeDetail.EFFECTIVE_TO,
    }
)


def _directed_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """One directed-write payload, in the shapes the command declares.

    Shape conversion only: JSON has no datetime, no tuple and no enum. A value
    outside a closed vocabulary is left exactly as it arrived so the command
    reports it under its own field name, which is the rule `_memory_vocabulary`
    states and for the same reason -- refusing here would report the wrong field
    for a payload that got two things wrong.
    """
    converted = dict(payload)
    for name, detail in _DIRECTED_MOMENTS.items():
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        try:
            converted[name] = datetime.fromisoformat(supplied)
        except ValueError:
            pass
        else:
            continue
        # Outside the handler: the original renders the rejected value.
        raise InvalidRequestError(detail)
    for name, vocabulary in (
        ("assignment_type", AssignmentType),
        ("relationship_type", EntityRelationshipType),
    ):
        value = converted.get(name)
        if isinstance(value, str):
            try:
                converted[name] = vocabulary(value)
            except ValueError:
                continue
    for name in ("evidence_refs", "clear"):
        value = converted.get(name)
        if isinstance(value, list):
            converted[name] = tuple(value)
    return converted


def _list_entity_assignments(payload: Mapping[str, Any]) -> Command:
    return ListEntityAssignments(**payload)


def _create_entity_assignment(payload: Mapping[str, Any]) -> Command:
    return CreateEntityAssignment(**_directed_payload(payload))


def _revise_entity_assignment(payload: Mapping[str, Any]) -> Command:
    return ReviseEntityAssignment(**_directed_payload(payload))


def _end_entity_assignment(payload: Mapping[str, Any]) -> Command:
    return EndEntityAssignment(**_directed_payload(payload))


def _create_entity_relationship(payload: Mapping[str, Any]) -> Command:
    return CreateEntityRelationship(**_directed_payload(payload))


def _revise_entity_relationship(payload: Mapping[str, Any]) -> Command:
    return ReviseEntityRelationship(**_directed_payload(payload))


def _end_entity_relationship(payload: Mapping[str, Any]) -> Command:
    return EndEntityRelationship(**_directed_payload(payload))


def _list_entity_observations(payload: Mapping[str, Any]) -> Command:
    return ListEntityObservations(**payload)


def _observe_entity_mention(payload: Mapping[str, Any]) -> Command:
    """Shape conversion only: JSON has no enum and no datetime.

    The two closed vocabularies become the members the command declares, so the
    published MCP schema names them and a caller can see what it may send. A
    value outside either vocabulary is refused *here*, under its own field name,
    rather than passed through -- `authority` is the field this plane most needs
    a caller to get right, and reporting it as a generic bad request would tell
    a caller the least useful true thing.
    """
    converted = dict(payload)
    converted["kind"] = _enum_or_invalid(
        converted.get("kind"), ObservationKind, SafeDetail.OBSERVATION_KIND
    )
    converted["authority"] = _enum_or_invalid(
        converted.get("authority"), ObservationAuthority, SafeDetail.OBSERVATION_AUTHORITY
    )
    observed_at = converted.get("observed_at")
    if isinstance(observed_at, str):
        try:
            converted["observed_at"] = datetime.fromisoformat(observed_at)
        except ValueError:
            raise InvalidRequestError(SafeDetail.OBSERVED_AT) from None
    return ObserveEntityMention(**converted)


def _resolve_unresolved_mention(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    converted["disposition"] = _enum_or_invalid(
        converted.get("disposition"), ResolutionDisposition, SafeDetail.DISPOSITION
    )
    if converted.get("entity_type") is not None:
        converted["entity_type"] = _enum_or_invalid(
            converted["entity_type"], EntityType, SafeDetail.ENTITY_TYPE
        )
    return ResolveUnresolvedMention(**converted)


#: The Relationship Memory times a caller may supply, and the field each is
#: reported under when it is not a moment. Separate from `_CAPTURE_MOMENTS`
#: because the two planes carry different fields, and one shared mapping would
#: convert a key on a command that has no such field.
_MEMORY_MOMENTS: Mapping[str, SafeDetail] = MappingProxyType(
    {
        "observed_at": SafeDetail.OBSERVED_AT,
        "effective_from": SafeDetail.EFFECTIVE_FROM,
        "effective_to": SafeDetail.EFFECTIVE_TO,
        "as_of": SafeDetail.AS_OF,
    }
)


def _memory_moments(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve a memory's optional times from RFC 3339 strings to datetimes.

    Shape conversion only, exactly as `_moments` is for the capture plane: JSON
    has no datetime and the command refuses anything that is not one. An absent
    key stays absent and a null stays null — an unknown moment is a real answer
    here, and filling one in from the request clock would fabricate a fact about
    the world out of a fact about this process.
    """
    converted = dict(payload)
    for name, detail in _MEMORY_MOMENTS.items():
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        try:
            converted[name] = datetime.fromisoformat(supplied)
        except ValueError:
            pass
        else:
            continue
        # Outside the handler: the original renders the rejected value.
        raise InvalidRequestError(detail)
    return converted


def _memory_vocabulary(payload: dict[str, Any]) -> dict[str, Any]:
    """Closed-vocabulary strings as the enum members the commands declare.

    JSON has no enum and no tuple. The commands hold `MemoryKind` and
    `MemoryLifecycle` so the published MCP schema names the members a caller may
    use, and this is where a caller's string becomes one — the same conversion
    `_fetch_source` performs for `Representation`.

    A value outside the vocabulary is left exactly as it arrived rather than
    refused here, so the command reports it under its own field name. Converting
    would need a second copy of each vocabulary's error mapping, and refusing
    here would report the wrong field for a payload that got two things wrong.
    """
    for name, vocabulary in (("kind", MemoryKind), ("lifecycle", MemoryLifecycle)):
        value = payload.get(name)
        if isinstance(value, str):
            try:
                payload[name] = vocabulary(value)
            except ValueError:
                continue
    kinds = payload.get("kinds")
    if isinstance(kinds, list):
        converted: list[Any] = []
        for entry in kinds:
            try:
                converted.append(MemoryKind(entry) if isinstance(entry, str) else entry)
            except ValueError:
                converted.append(entry)
        payload["kinds"] = tuple(converted)
    links = payload.get("context_links")
    if isinstance(links, list):
        payload["context_links"] = tuple(links)
    return payload


def _create_relationship_memory(payload: Mapping[str, Any]) -> Command:
    return CreateRelationshipMemory(**_memory_vocabulary(_memory_moments(payload)))


def _get_relationship_memory(payload: Mapping[str, Any]) -> Command:
    return GetRelationshipMemory(**payload)


def _list_relationship_memories(payload: Mapping[str, Any]) -> Command:
    return ListRelationshipMemories(**_memory_vocabulary(_memory_moments(payload)))


def _search_relationship_memories(payload: Mapping[str, Any]) -> Command:
    return SearchRelationshipMemories(**_memory_vocabulary(dict(payload)))


def _get_relationship_memory_history(payload: Mapping[str, Any]) -> Command:
    return GetRelationshipMemoryHistory(**payload)


def _revise_relationship_memory(payload: Mapping[str, Any]) -> Command:
    return ReviseRelationshipMemory(**_memory_vocabulary(_memory_moments(payload)))


def _archive_relationship_memory(payload: Mapping[str, Any]) -> Command:
    return ArchiveRelationshipMemory(**payload)


def _restore_relationship_memory(payload: Mapping[str, Any]) -> Command:
    return RestoreRelationshipMemory(**payload)


# --- the entity plane's authoring half (WP-RI-A-02) --------------------------
#
# Shape conversion and nothing else, exactly as the memory builders above are.
# A value outside a vocabulary is left as it arrived so the command reports it
# under its own field name; converting here would need a second copy of each
# vocabulary's error mapping, and refusing here would report the wrong field for
# a payload that got two things wrong.

#: The entity times a caller may supply, and the field each is reported under
#: when it is not a moment. Separate from `_MEMORY_MOMENTS` because the two
#: planes carry different fields, and one shared mapping would convert a key on
#: a command that has no such field.
_ENTITY_MOMENTS: Mapping[str, SafeDetail] = MappingProxyType(
    {
        "effective_from": SafeDetail.EFFECTIVE_FROM,
        "effective_to": SafeDetail.EFFECTIVE_TO,
    }
)

#: Which closed vocabulary each scalar entity field belongs to.
_ENTITY_VOCABULARIES: Mapping[str, type[StrEnum]] = MappingProxyType(
    {
        "entity_type": EntityType,
        "status": EntityStatus,
        "namespace": CallerNamespace,
        "alias_type": AliasType,
    }
)

#: Which closed vocabulary each list-valued entity filter belongs to. `states`
#: is in neither mapping and is resolved per command, because the identifier and
#: alias planes declare separate state vocabularies -- deliberately separate, so
#: that widening one cannot silently widen the other -- and a single entry here
#: would convert an alias state against the identifier's set.
_ENTITY_FILTERS: Mapping[str, type[StrEnum]] = MappingProxyType(
    {
        "namespaces": ExternalIdentifierNamespace,
        "alias_types": AliasType,
    }
)

#: Fields whose JSON array becomes a tuple, with no per-item conversion.
_ENTITY_SEQUENCES = ("evidence", "aliases", "identifiers")


def _entity_moments(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve an entity write's optional times from RFC 3339 strings to datetimes."""
    converted = dict(payload)
    for name, detail in _ENTITY_MOMENTS.items():
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        try:
            converted[name] = datetime.fromisoformat(supplied)
        except ValueError:
            pass
        else:
            continue
        # Outside the handler: the original renders the rejected value.
        raise InvalidRequestError(detail)
    return converted


def _entity_member(value: object, vocabulary: type[StrEnum]) -> object:
    """One vocabulary string as its member, or exactly what arrived."""
    if not isinstance(value, str):
        return value
    try:
        return vocabulary(value)
    except ValueError:
        return value


def _entity_vocabulary(
    payload: dict[str, Any], states: type[StrEnum] | None = None
) -> dict[str, Any]:
    """Closed-vocabulary strings as the enum members the entity commands declare."""
    for name, vocabulary in _ENTITY_VOCABULARIES.items():
        if name in payload:
            payload[name] = _entity_member(payload[name], vocabulary)
    filters = dict(_ENTITY_FILTERS)
    if states is not None:
        filters["states"] = states
    for name, vocabulary in filters.items():
        supplied = payload.get(name)
        if isinstance(supplied, list):
            payload[name] = tuple(_entity_member(entry, vocabulary) for entry in supplied)
    for name in _ENTITY_SEQUENCES:
        supplied = payload.get(name)
        if isinstance(supplied, list):
            payload[name] = tuple(supplied)
    return payload


def _list_entity_identifiers(payload: Mapping[str, Any]) -> Command:
    return ListEntityIdentifiers(**_entity_vocabulary(dict(payload), IdentifierState))


def _list_entity_aliases(payload: Mapping[str, Any]) -> Command:
    return ListEntityAliases(**_entity_vocabulary(dict(payload), AliasState))


# RI-ENT-WP-10's five reads take no closed-vocabulary field and no moment, so
# each is the plain constructor: there is no shape JSON cannot carry in any of
# them. `perspective` arrives as the string it is and the command refuses a
# spelling it does not know, rather than this module converting it -- which is
# the rule stated above `_entity_vocabulary`: conversion happens here, and
# *validation* stays where the command states it once.


def _get_entity_profile(payload: Mapping[str, Any]) -> Command:
    return GetEntityProfile(**payload)


def _list_entity_names(payload: Mapping[str, Any]) -> Command:
    return ListEntityNames(**payload)


def _list_entity_addresses(payload: Mapping[str, Any]) -> Command:
    return ListEntityAddresses(**payload)


def _list_entity_communication_methods(payload: Mapping[str, Any]) -> Command:
    return ListEntityCommunicationMethods(**payload)


def _list_entity_participations(payload: Mapping[str, Any]) -> Command:
    return ListEntityParticipations(**payload)


#: The record-family times a caller may supply (`RI-ENT-WP-11`). Separate from
#: `_DIRECTED_MOMENTS` for the reason that mapping is separate from
#: `_CAPTURE_MOMENTS`: the planes carry different fields, and one shared mapping
#: would convert a key on a command that has no such field.
_RECORD_FAMILY_MOMENTS: Mapping[str, SafeDetail] = MappingProxyType(
    {
        "effective_from": SafeDetail.EFFECTIVE_FROM,
        "effective_to": SafeDetail.EFFECTIVE_TO,
    }
)

#: Which closed vocabulary each record-family field is written in, by field
#: name. One mapping across all five families rather than one per family,
#: because every field name here is unique to its family -- `name_type_code`
#: belongs to names and to nothing else -- so a shared table cannot convert a
#: key on a command that does not declare it.
_RECORD_FAMILY_VOCABULARIES: Mapping[str, type[StrEnum]] = MappingProxyType(
    {
        "name_type_code": NameTypeCode,
        "address_type_code": AddressTypeCode,
        "method_type_code": CommunicationMethodTypeCode,
        "usage_context_code": CommunicationUsageContextCode,
        "verification_status_code": CommunicationVerificationStatusCode,
        "role_basis_code": RoleBasisCode,
        "stakeholder_side_code": StakeholderSideCode,
        "stakeholder_class_code": StakeholderClassCode,
        "relationship_status_code": ParticipationStatusCode,
        "affiliation_type_code": AffiliationTypeCode,
    }
)


def _record_family_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """One record-family write payload, in the shapes the command declares.

    Shape conversion only, on `_directed_payload`'s terms: JSON has no datetime
    and no enum. A value outside a closed vocabulary is left exactly as it
    arrived so the command reports it under its own field name, which is the
    rule `_memory_vocabulary` states and for the same reason -- refusing here
    would report the wrong field for a payload that got two things wrong.
    """
    converted = dict(payload)
    for name, detail in _RECORD_FAMILY_MOMENTS.items():
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        try:
            converted[name] = datetime.fromisoformat(supplied)
        except ValueError:
            pass
        else:
            continue
        # Outside the handler: the original renders the rejected value.
        raise InvalidRequestError(detail)
    for name, vocabulary in _RECORD_FAMILY_VOCABULARIES.items():
        value = converted.get(name)
        if isinstance(value, str):
            try:
                converted[name] = vocabulary(value)
            except ValueError:
                continue
    return converted


def _add_entity_name(payload: Mapping[str, Any]) -> Command:
    return AddEntityName(**_record_family_payload(payload))


def _supersede_entity_name(payload: Mapping[str, Any]) -> Command:
    return SupersedeEntityName(**_record_family_payload(payload))


def _retire_entity_name(payload: Mapping[str, Any]) -> Command:
    return RetireEntityName(**_record_family_payload(payload))


def _add_entity_address(payload: Mapping[str, Any]) -> Command:
    return AddEntityAddress(**_record_family_payload(payload))


def _revise_entity_address(payload: Mapping[str, Any]) -> Command:
    return ReviseEntityAddress(**_record_family_payload(payload))


def _retire_entity_address(payload: Mapping[str, Any]) -> Command:
    return RetireEntityAddress(**_record_family_payload(payload))


def _add_entity_communication_method(payload: Mapping[str, Any]) -> Command:
    return AddEntityCommunicationMethod(**_record_family_payload(payload))


def _revise_entity_communication_method(payload: Mapping[str, Any]) -> Command:
    return ReviseEntityCommunicationMethod(**_record_family_payload(payload))


def _retire_entity_communication_method(payload: Mapping[str, Any]) -> Command:
    return RetireEntityCommunicationMethod(**_record_family_payload(payload))


def _create_entity_participation(payload: Mapping[str, Any]) -> Command:
    return CreateEntityParticipation(**_record_family_payload(payload))


def _revise_entity_participation(payload: Mapping[str, Any]) -> Command:
    return ReviseEntityParticipation(**_record_family_payload(payload))


def _end_entity_participation(payload: Mapping[str, Any]) -> Command:
    return EndEntityParticipation(**_record_family_payload(payload))


def _create_entity_affiliation(payload: Mapping[str, Any]) -> Command:
    return CreateEntityAffiliation(**_record_family_payload(payload))


def _revise_entity_affiliation(payload: Mapping[str, Any]) -> Command:
    return ReviseEntityAffiliation(**_record_family_payload(payload))


def _end_entity_affiliation(payload: Mapping[str, Any]) -> Command:
    return EndEntityAffiliation(**_record_family_payload(payload))


def _create_entity(payload: Mapping[str, Any]) -> Command:
    return CreateEntity(**_entity_vocabulary(dict(payload)))


def _update_entity(payload: Mapping[str, Any]) -> Command:
    return UpdateEntity(**_entity_vocabulary(dict(payload)))


def _archive_entity(payload: Mapping[str, Any]) -> Command:
    return ArchiveEntity(**payload)


def _restore_entity(payload: Mapping[str, Any]) -> Command:
    return RestoreEntity(**payload)


def _bind_entity_identifier(payload: Mapping[str, Any]) -> Command:
    return BindEntityIdentifier(**_entity_vocabulary(_entity_moments(payload)))


def _retire_entity_identifier(payload: Mapping[str, Any]) -> Command:
    return RetireEntityIdentifier(**payload)


def _supersede_entity_identifier(payload: Mapping[str, Any]) -> Command:
    return SupersedeEntityIdentifier(**_entity_vocabulary(_entity_moments(payload)))


def _add_entity_alias(payload: Mapping[str, Any]) -> Command:
    return AddEntityAlias(**_entity_vocabulary(_entity_moments(payload)))


def _retire_entity_alias(payload: Mapping[str, Any]) -> Command:
    return RetireEntityAlias(**payload)


def _supersede_entity_alias(payload: Mapping[str, Any]) -> Command:
    return SupersedeEntityAlias(**_entity_vocabulary(_entity_moments(payload)))


def _get_goodnotes_content(payload: Mapping[str, Any]) -> Command:
    if "path" in payload or "principal_id" in payload:
        raise InvalidRequestError(SafeDetail.RUN_ID)
    return GetGoodNotesContent(**payload)


def _enum_or_invalid[T: StrEnum](value: object, enum: type[T], detail: SafeDetail) -> T:
    """`value` as a member of `enum`, or an `invalid_request` listing `enum`.

    The refusal names `detail` and carries the vocabulary's own values, never
    the rejected one, so a caller is told what it may send.
    """
    if isinstance(value, enum):
        return value
    if not isinstance(value, str):
        raise invalid_choice(detail, enum)
    try:
        return enum(value)
    except ValueError:
        raise invalid_choice(detail, enum) from None


def _report_kind_token(value: object) -> str:
    """A well-formed report kind, or `invalid_request` on `artifact_kind`.

    Not an enum: the kinds a caller may use are the built-ins plus the acting
    Principal's own registered kinds, so whether this one is registered -- and
    the list of those that are -- is answered by the application, which can see
    the Principal's registry. A malformed token lists nothing.
    """
    try:
        return parse_artifact_kind(value)
    except ValueError:
        raise InvalidRequestError(SafeDetail.ARTIFACT_KIND) from None


def _create_report_type(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    converted["artifact_kind"] = _report_kind_token(converted.get("artifact_kind"))
    converted["stage"] = _enum_or_invalid(
        converted.get("stage"), IntelligenceStage, SafeDetail.STAGE
    )
    return CreateReportType(**converted)


def _list_report_types(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if converted.get("stage") is not None:
        converted["stage"] = _enum_or_invalid(
            converted["stage"], IntelligenceStage, SafeDetail.STAGE
        )
    return ListReportTypes(**converted)


def _begin_intelligence_cycle(payload: Mapping[str, Any]) -> Command:
    return BeginIntelligenceCycle(**payload)


def _commit_intelligence_artifact(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    converted["stage"] = _enum_or_invalid(
        converted.get("stage"), IntelligenceStage, SafeDetail.STAGE
    )
    converted["artifact_kind"] = _report_kind_token(converted.get("artifact_kind"))
    converted["artifact_state"] = _enum_or_invalid(
        converted.get("artifact_state"), ArtifactState, SafeDetail.SELECTOR
    )
    if converted.get("focus_area_id") is not None:
        converted["focus_area_id"] = _enum_or_invalid(
            converted["focus_area_id"], FocusAreaId, SafeDetail.FOCUS_AREA_ID
        )
    if converted.get("source_lane") is not None:
        converted["source_lane"] = _enum_or_invalid(
            converted["source_lane"], SourceLaneId, SafeDetail.SOURCE_LANE
        )
    if "dependency_report_ids" in converted:
        named = converted["dependency_report_ids"]
        if not isinstance(named, list):
            raise InvalidRequestError(SafeDetail.DEPENDENCY_REPORT_IDS)
        converted["dependency_report_ids"] = tuple(named)
    if "provenance" in converted:
        named = converted["provenance"]
        if not isinstance(named, list):
            raise InvalidRequestError(SafeDetail.PROVENANCE)
        converted["provenance"] = tuple(named)
    _task_moment(converted, "coverage_start", SafeDetail.SCHEDULED_AT)
    _task_moment(converted, "coverage_end", SafeDetail.DEFERRED_UNTIL)
    return CommitIntelligenceArtifact(**converted)


def _record_intelligence_run_state(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    converted["stage"] = _enum_or_invalid(
        converted.get("stage"), IntelligenceStage, SafeDetail.STAGE
    )
    converted["artifact_kind"] = _report_kind_token(converted.get("artifact_kind"))
    converted["state"] = _enum_or_invalid(
        converted.get("state"), ProducerRunState, SafeDetail.SELECTOR
    )
    if converted.get("focus_area_id") is not None:
        converted["focus_area_id"] = _enum_or_invalid(
            converted["focus_area_id"], FocusAreaId, SafeDetail.FOCUS_AREA_ID
        )
    if converted.get("source_lane") is not None:
        converted["source_lane"] = _enum_or_invalid(
            converted["source_lane"], SourceLaneId, SafeDetail.SOURCE_LANE
        )
    return RecordIntelligenceRunState(**converted)


#: The selectors only a standalone (`grpt_`) read declares.
_STANDALONE_READ_SELECTORS: Final = frozenset(
    {"version_id", "version_number", "include_manifest", "include_withdrawn"}
)


def _read_intelligence_artifact(payload: Mapping[str, Any]) -> Command:
    """`reports.read`: only a `grpt_` read may name the standalone selectors.

    The pipeline plane never had them, so before the extension any of them --
    even at its default value (`null`, `false`) -- was an unknown field: a bare
    `invalid_request`, whatever the `report_id`. The command cannot tell an
    omitted field from a default one, so the presence is refused here, exactly
    as it was, for every read that is not of a standalone report.
    """
    named = payload.get("report_id")
    standalone = isinstance(named, str) and named.startswith(f"{IdKind.REPORT}_")
    if not standalone and _STANDALONE_READ_SELECTORS & set(payload):
        raise InvalidRequestError()
    return ReadIntelligenceArtifact(**payload)


#: The caller fields of `reports.publish`, read off the command so the two
#: cannot disagree.
_PUBLISH_FIELDS: Final = frozenset(item.name for item in dataclasses.fields(PublishGeneralReport))


def _publish_general_report(payload: Mapping[str, Any]) -> Command:
    """`reports.publish`: refuse the pipeline plane's fields by name, then any unknown one.

    A pipeline field names the token the pipeline plane would have refused it
    under, so a caller that sent a `reports.commit` payload here learns which
    field does not belong. Any other key the command does not declare --
    `principal_id`, `report_id`, `version_id`, `manifest_sha256`, `receipt_id`,
    `verification`, a timestamp -- is a bare `invalid_request`, exactly what an
    unknown field is on every other capability. JSON arrays become the tuples
    the command declares.
    """
    for name, detail in REPORT_PUBLISH_PIPELINE_FIELDS.items():
        if name in payload:
            raise InvalidRequestError(detail)
    if not set(payload) <= _PUBLISH_FIELDS:
        raise InvalidRequestError()
    converted = dict(payload)
    for name, detail in (
        ("topics", SafeDetail.TOPICS),
        ("tags", SafeDetail.TAGS),
        ("associations", SafeDetail.ASSOCIATIONS),
    ):
        if name in converted:
            if not isinstance(converted[name], list):
                raise InvalidRequestError(detail)
            converted[name] = tuple(converted[name])
    return PublishGeneralReport(**converted)


def _general_report_fields(payload: Mapping[str, Any], command: type) -> dict[str, Any]:
    """The payload of a WP03 general-report command, checked as `reports.publish` checks its own.

    A pipeline field names its pipeline token; any other key the command does
    not declare -- a server-owned field such as `principal_id`, `version_id`,
    `version_number`, `lifecycle_state`, `event_id` or `receipt_id` included --
    is a bare `invalid_request`.
    """
    for name, detail in REPORT_PUBLISH_PIPELINE_FIELDS.items():
        if name in payload:
            raise InvalidRequestError(detail)
    if not set(payload) <= {item.name for item in dataclasses.fields(command)}:
        raise InvalidRequestError()
    return dict(payload)


def _update_general_report(payload: Mapping[str, Any]) -> Command:
    """`reports.update`: the top level and the `patch` object, each refused as publish refuses.

    Inside `patch` a pipeline field names its pipeline token too, and any
    other key that is not a patchable field is a bare `invalid_request` (by the
    command). A JSON null inside `patch` is refused naming its field (by the
    command, `report_patch`). `clear_fields` arrives as an array and becomes
    the tuple the command declares.
    """
    converted = _general_report_fields(payload, UpdateGeneralReport)
    patch = converted.get("patch")
    if isinstance(patch, dict):
        for name, detail in REPORT_PUBLISH_PIPELINE_FIELDS.items():
            if name in patch:
                raise InvalidRequestError(detail)
    if "clear_fields" in converted:
        if not isinstance(converted["clear_fields"], list):
            raise InvalidRequestError(SafeDetail.CLEAR_FIELDS)
        converted["clear_fields"] = tuple(converted["clear_fields"])
    return UpdateGeneralReport(**converted)


def _archive_general_report(payload: Mapping[str, Any]) -> Command:
    return ArchiveGeneralReport(**_general_report_fields(payload, ArchiveGeneralReport))


def _delete_general_report(payload: Mapping[str, Any]) -> Command:
    return DeleteGeneralReport(**_general_report_fields(payload, DeleteGeneralReport))


def _restore_general_report(payload: Mapping[str, Any]) -> Command:
    return RestoreGeneralReport(**_general_report_fields(payload, RestoreGeneralReport))


def _place_report_hold(payload: Mapping[str, Any]) -> Command:
    """`reports.hold.place` (WP05b): server-owned fields (`held`, `hold_revision`
    as a result, `authority_class`, `decision_channel`, `principal_id`, ...) are
    undeclared and so refused, as every general-report write refuses them."""
    return PlaceReportHold(**_general_report_fields(payload, PlaceReportHold))


def _release_report_hold(payload: Mapping[str, Any]) -> Command:
    return ReleaseReportHold(**_general_report_fields(payload, ReleaseReportHold))


def _set_report_retention(payload: Mapping[str, Any]) -> Command:
    return SetReportRetention(**_general_report_fields(payload, SetReportRetention))


def _get_report_retention(payload: Mapping[str, Any]) -> Command:
    return GetReportRetention(**_general_report_fields(payload, GetReportRetention))


def _begin_report_transfer(payload: Mapping[str, Any]) -> Command:
    """`reports.transfer.begin` (WP06): every server-owned session field -- `session_id`,
    `principal_id`, `client_ref`, `state`, `chunk_byte_limit`, `expires_at`,
    `intent_digest`, a token or its digest -- is undeclared and so refused, as
    every general-report write refuses them."""
    return BeginReportTransfer(**_general_report_fields(payload, BeginReportTransfer))


def _append_report_transfer(payload: Mapping[str, Any]) -> Command:
    """`reports.transfer.append`: `byte_offset`, `received_byte_count` and the
    like are server-derived and refused as undeclared."""
    return AppendReportTransfer(**_general_report_fields(payload, AppendReportTransfer))


def _finalize_report_transfer(payload: Mapping[str, Any]) -> Command:
    return FinalizeReportTransfer(**_general_report_fields(payload, FinalizeReportTransfer))


def _abort_report_transfer(payload: Mapping[str, Any]) -> Command:
    return AbortReportTransfer(**_general_report_fields(payload, AbortReportTransfer))


def _read_report_transfer_chunk(payload: Mapping[str, Any]) -> Command:
    return ReadReportTransferChunk(**_general_report_fields(payload, ReadReportTransferChunk))


def _general_report_history(payload: Mapping[str, Any]) -> Command:
    """`reports.history`: `entries` arrives as its wire string."""
    converted = _general_report_fields(payload, GetGeneralReportHistory)
    if "entries" in converted:
        entries = converted["entries"]
        if not isinstance(entries, str):
            raise invalid_choice(SafeDetail.ENTRIES, HistoryEntries)
        try:
            converted["entries"] = HistoryEntries(entries)
        except ValueError:
            raise invalid_choice(SafeDetail.ENTRIES, HistoryEntries) from None
    return GetGeneralReportHistory(**converted)


def _latest_intelligence_artifact(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if converted.get("stage") is not None:
        converted["stage"] = _enum_or_invalid(
            converted["stage"], IntelligenceStage, SafeDetail.STAGE
        )
    if converted.get("artifact_kind") is not None:
        converted["artifact_kind"] = _report_kind_token(converted["artifact_kind"])
    if converted.get("focus_area_id") is not None:
        converted["focus_area_id"] = _enum_or_invalid(
            converted["focus_area_id"], FocusAreaId, SafeDetail.FOCUS_AREA_ID
        )
    if converted.get("source_lane") is not None:
        converted["source_lane"] = _enum_or_invalid(
            converted["source_lane"], SourceLaneId, SafeDetail.SOURCE_LANE
        )
    return GetLatestIntelligenceArtifact(**converted)


_PLANES: Final[Mapping[str, ReportPlane]] = MappingProxyType(
    {member.value: member for member in ReportPlane}
)


def _catalog_mode(payload: Mapping[str, Any], wp04_fields: frozenset[str]) -> dict[str, Any]:
    """The plane rule shared by `reports.list` and `reports.search` (WP04 contract C1).

    An invalid `plane` names `plane` with its vocabulary. In the pipeline
    (`intelligence`) plane -- `plane` omitted or explicit -- every catalog
    field is refused by presence, even at its default value, as the unknown
    field it was before the selector existed; the refusal comes after the
    pipeline conversions, exactly where the constructor refused an unknown
    field. In `standalone`/`all` the pipeline fields are refused the same way
    and JSON arrays become the tuples the command declares. Returns the
    converted payload, whose `plane` (if any) is a `ReportPlane`.
    """
    converted = dict(payload)
    if "plane" in converted:
        # Looked up rather than constructed, so no `ValueError` naming the
        # rejected value ever becomes the refusal's `__context__`.
        plane = _PLANES.get(converted["plane"]) if isinstance(converted["plane"], str) else None
        if plane is None:
            raise invalid_choice(SafeDetail.PLANE, ReportPlane)
        converted["plane"] = plane
    if converted.get("plane", ReportPlane.INTELLIGENCE) is ReportPlane.INTELLIGENCE:
        if converted.get("stage") is not None:
            converted["stage"] = _enum_or_invalid(
                converted["stage"], IntelligenceStage, SafeDetail.STAGE
            )
        if converted.get("artifact_kind") is not None:
            converted["artifact_kind"] = _report_kind_token(converted["artifact_kind"])
        if converted.get("focus_area_id") is not None:
            converted["focus_area_id"] = _enum_or_invalid(
                converted["focus_area_id"], FocusAreaId, SafeDetail.FOCUS_AREA_ID
            )
        if converted.get("source_lane") is not None:
            converted["source_lane"] = _enum_or_invalid(
                converted["source_lane"], SourceLaneId, SafeDetail.SOURCE_LANE
            )
        if wp04_fields & set(converted):
            raise InvalidRequestError()
        return converted
    if REPORT_CATALOG_LEGACY_FIELDS & set(converted):
        raise InvalidRequestError()
    for name, detail in (
        ("topics", SafeDetail.TOPICS),
        ("tags", SafeDetail.TAGS),
        ("lifecycle_states", SafeDetail.LIFECYCLE_STATES),
    ):
        if name in converted:
            if not isinstance(converted[name], list):
                raise InvalidRequestError(detail)
            converted[name] = tuple(converted[name])
    return converted


#: The catalog fields each capability's pipeline plane refuses by presence.
_LIST_CATALOG_FIELDS: Final = REPORT_CATALOG_FILTER_FIELDS
_SEARCH_CATALOG_FIELDS: Final = REPORT_CATALOG_FILTER_FIELDS | {"cursor"}


def _list_intelligence_artifacts(payload: Mapping[str, Any]) -> Command:
    return ListIntelligenceArtifacts(**_catalog_mode(payload, _LIST_CATALOG_FIELDS))


def _search_intelligence_artifacts(payload: Mapping[str, Any]) -> Command:
    return SearchIntelligenceArtifacts(**_catalog_mode(payload, _SEARCH_CATALOG_FIELDS))


def _resolve_intelligence_set(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    converted["set_id"] = _enum_or_invalid(
        converted.get("set_id"), ResolverSetId, SafeDetail.SET_ID
    )
    if converted.get("focus_area_id") is not None:
        converted["focus_area_id"] = _enum_or_invalid(
            converted["focus_area_id"], FocusAreaId, SafeDetail.FOCUS_AREA_ID
        )
    return ResolveIntelligenceSet(**converted)


def _submit_goodnotes_proposal(payload: Mapping[str, Any]) -> Command:
    """`goodnotes.propose`, with JSON arrays converted to the tuples the command holds."""
    converted = dict(payload)
    if "segments" in converted:
        named = converted["segments"]
        if not isinstance(named, list):
            raise InvalidRequestError(SafeDetail.SEGMENTS)
        converted["segments"] = tuple(named)
    if "candidate_tags" in converted:
        converted["candidate_tags"] = _strings(
            converted["candidate_tags"], SafeDetail.CANDIDATE_TAGS
        )
    if "ranked_candidates" in converted:
        named = converted["ranked_candidates"]
        if not isinstance(named, list):
            raise InvalidRequestError(SafeDetail.RANKED_CANDIDATES)
        converted["ranked_candidates"] = tuple(named)
    return SubmitGoodNotesProposal(**converted)


def _managed_content(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Decode a managed write's base64 `content` into the bytes the command holds.

    Shape conversion, exactly like `_moments` and `_fetch_source`'s
    representation: JSON has no byte string, the wire form is base64 — which is
    what `adapters.mcp.tools` publishes as this field's `contentEncoding` — and
    the command refuses anything that is not `bytes`. So a caller's text would
    otherwise be rejected for being a string rather than for not decoding.

    `validate=True` is not decoration. Without it `b64decode` silently discards
    every character outside the alphabet, so `"aGV<>sbG8="` and `"aGVsbG8="`
    decode to the same bytes and a corrupted body is stored as if it were the
    one the caller sent. Refused rather than repaired.

    An absent key is left absent so the command's own constructor reports the
    missing required field, and a non-string is left alone for the same reason:
    two refusals for one fault would be two different tokens for one mistake.
    """
    converted = dict(payload)
    supplied = converted.get("content")
    if not isinstance(supplied, str):
        return converted
    try:
        converted["content"] = b64decode(supplied, validate=True)
    except (BinasciiError, ValueError):
        pass
    else:
        return converted
    # Outside the handler: the original renders the rejected value.
    raise InvalidRequestError(SafeDetail.CONTENT)


def _create_managed_document(payload: Mapping[str, Any]) -> Command:
    return CreateManagedDocument(**_managed_content(payload))


def _revise_managed_document(payload: Mapping[str, Any]) -> Command:
    return ReviseManagedDocument(**_managed_content(payload))


def _read_managed_document(payload: Mapping[str, Any]) -> Command:
    return ReadManagedDocument(**payload)


def _list_managed_documents(payload: Mapping[str, Any]) -> Command:
    return ListManagedDocuments(**payload)


def _archive_managed_document(payload: Mapping[str, Any]) -> Command:
    return ArchiveManagedDocument(**payload)


def _restore_managed_document(payload: Mapping[str, Any]) -> Command:
    return RestoreManagedDocument(**payload)


def _decide_review_case(payload: Mapping[str, Any]) -> Command:
    """`review.decide`, with the disposition named and the correction typed.

    A correction patch arrives as a JSON object of named fields. It becomes a
    `CorrectionPatch` here, which checks that it is a bounded set of named
    string-or-flag values and nothing else — *not* that those are fields the
    target command takes, which is the target command schema's answer and is
    checked by the plane that owns the subject before it commits. A non-object,
    or a value that is neither a string nor a flag, is refused here with the
    field it named and never with what it held.
    """
    converted = dict(payload)
    named = converted.get("disposition")
    if isinstance(named, str):
        converted["disposition"] = _enum_or_invalid(named, Disposition, SafeDetail.DISPOSITION)
    patch = converted.get("correction_patch")
    if patch is not None:
        converted["correction_patch"] = _correction_patch(patch)
    return DecideReviewCase(**converted)


def _correction_patch(patch: Any) -> CorrectionPatch:  # noqa: ANN401 - a decoded JSON value
    """One decoded JSON object as a typed correction patch, or a refusal."""
    if not isinstance(patch, Mapping):
        raise InvalidRequestError(SafeDetail.CORRECTED_VALUE)
    values: dict[str, Any] = {}
    for name, value in patch.items():
        if not isinstance(name, str):
            raise InvalidRequestError(SafeDetail.CORRECTED_VALUE)
        values[name] = value
    try:
        return CorrectionPatch.of(values)
    except ReviewError:
        raise InvalidRequestError(SafeDetail.CORRECTED_VALUE) from None


# --- WP-RI-B: the two producer paths and governed identity correction --------
#
# Shape conversion and nothing else, exactly as every builder above is. JSON has
# no enum and no tuple; a value outside a closed vocabulary is left as it arrived
# so the command reports it under its own field name, and no rule about which
# fields a payload may carry is decided here — that is the proposal schema's, the
# preview's and the domain's, and a copy here would be a copy able to disagree.


def _create_entity_proposal(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if "proposed_by" in converted:
        raise InvalidRequestError(SafeDetail.PROPOSED_BY)
    kind = converted.get("kind")
    if isinstance(kind, str):
        converted["kind"] = _enum_or_invalid(kind, EntityProposalKind, SafeDetail.PROPOSAL_KIND)
    evidence = converted.get("evidence")
    if isinstance(evidence, list):
        converted["evidence"] = tuple(evidence)
    return CreateEntityProposal(**converted)


def _propose_relationship_memory(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    kind = converted.get("kind")
    if isinstance(kind, str):
        # Left as it arrived on a bad value, the way `_memory_vocabulary` leaves
        # one, so the command reports `kind` rather than this reporting a field
        # a payload may have got wrong twice.
        with suppress(ValueError):
            converted["kind"] = MemoryKind(kind)
    evidence = converted.get("evidence")
    if isinstance(evidence, list):
        converted["evidence"] = tuple(evidence)
    context_links = converted.get("context_links")
    if isinstance(context_links, list):
        converted["context_links"] = tuple(context_links)
    return ProposeRelationshipMemory(**converted)


def _preview_entity_merge(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    for name in ("merged_away", "evidence_refs"):
        value = converted.get(name)
        if isinstance(value, list):
            converted[name] = tuple(value)
    return PreviewEntityMerge(**converted)


def _get_entity_identity_history(payload: Mapping[str, Any]) -> Command:
    return GetEntityIdentityHistory(**payload)


def _merge_entities(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    for name in ("choices", "evidence_refs"):
        value = converted.get(name)
        if isinstance(value, list):
            converted[name] = tuple(value)
    return MergeEntities(**converted)


def _preview_entity_split(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    evidence_refs = converted.get("evidence_refs")
    if isinstance(evidence_refs, list):
        converted["evidence_refs"] = tuple(evidence_refs)
    return PreviewEntitySplit(**converted)


def _split_entity(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    for name in ("dispositions", "evidence_refs"):
        value = converted.get(name)
        if isinstance(value, list):
            converted[name] = tuple(value)
    return SplitEntity(**converted)


#: One builder per command owned by these legacy transports. WP-12C adds a
#: distinct authenticated native-host boundary; its capabilities are valid
#: audit vocabulary but remain intentionally absent here until WP-12G owns the
#: gateway/UI route. The Command union and this mapping stay equal, so absence
#: is explicit rather than a half-wired route.
# --- the Constraint Management read plane (PC-CM-IMP-WP04) -------------------
#
# Shape conversion and nothing else, exactly as the entity and memory builders
# above are: a JSON array is not a tuple and a JSON string is not a
# `ConstraintListScope`. A value outside a vocabulary is left as it arrived so
# the command reports it under its own field name, which is the rule
# `_entity_member` states and the reason nothing here raises.

#: The single-valued closed vocabularies a Register request may carry.
_CONSTRAINT_VOCABULARIES: Final[Mapping[str, type[StrEnum]]] = MappingProxyType(
    {
        "scope": ConstraintListScope,
        "recent": ConstraintRecentFilter,
        "sort": ConstraintSort,
        "sort_order": SortDirection,
        "grouping": ConstraintGrouping,
    }
)

#: The filter families, each an array of one closed vocabulary.
_CONSTRAINT_FILTERS: Final[Mapping[str, type[StrEnum]]] = MappingProxyType(
    {
        "statuses": ConstraintLifecycleState,
        "sync_states": ConstraintSyncStateView,
        "record_qualities": ConstraintRecordQuality,
        "states": ConstraintCategoryState,
    }
)

#: The identifier and party-reference arrays, which carry no vocabulary at all.
_CONSTRAINT_SEQUENCES: Final = (
    "category_ids",
    "bic_party_refs",
    "responsible_party_refs",
)


def _constraint_vocabulary(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    for name, vocabulary in _CONSTRAINT_VOCABULARIES.items():
        if name in converted:
            converted[name] = _entity_member(converted[name], vocabulary)
    for name, vocabulary in _CONSTRAINT_FILTERS.items():
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(_entity_member(entry, vocabulary) for entry in supplied)
    for name in _CONSTRAINT_SEQUENCES:
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return converted


def _read_constraint(payload: Mapping[str, Any]) -> Command:
    return ReadConstraint(**payload)


def _list_constraints(payload: Mapping[str, Any]) -> Command:
    return ListConstraints(**_constraint_vocabulary(payload))


def _search_constraints(payload: Mapping[str, Any]) -> Command:
    return SearchConstraints(**_constraint_vocabulary(payload))


def _read_constraint_history(payload: Mapping[str, Any]) -> Command:
    return ReadConstraintHistory(**payload)


def _read_constraint_overview(payload: Mapping[str, Any]) -> Command:
    return ReadConstraintOverview(**payload)


# The three cross-Project reads (PC-CM-RUN01-WP06). The paging pair reuse
# `_constraint_vocabulary` exactly as the exact-Project pair do -- they carry the
# same closed vocabularies and the same arrays, minus a Project -- and the
# overview takes no conversion because it takes no field. An unknown key,
# including a `project_id` a caller tried to supply, reaches the frozen
# dataclass as an unexpected keyword and is refused there, which is the same
# refusal every other command on this table gets.


def _list_portfolio_constraints(payload: Mapping[str, Any]) -> Command:
    return ListPortfolioConstraints(**_constraint_vocabulary(payload))


def _search_portfolio_constraints(payload: Mapping[str, Any]) -> Command:
    return SearchPortfolioConstraints(**_constraint_vocabulary(payload))


def _read_portfolio_constraint_overview(payload: Mapping[str, Any]) -> Command:
    return ReadPortfolioConstraintOverview(**payload)


def _list_constraint_categories(payload: Mapping[str, Any]) -> Command:
    return ListConstraintCategories(**_constraint_vocabulary(payload))


# --- the Constraint Management authoring plane (PC-CM-IMP-WP07) --------------
#
# The same shape conversion the read builders above do, over three more wire
# shapes the authoring commands carry: a calendar date arrives as an ISO string,
# a party collection as an array of small objects, and a clear list as an array
# of one closed vocabulary. Nothing here raises and nothing here decides
# anything: a value outside a vocabulary, an unparsable date and a malformed
# party are each left exactly as they arrived, so the command reports them under
# their own field names rather than this module reporting them under a plane's.

#: The single-valued closed vocabularies the twelve authoring commands carry.
_CONSTRAINT_AUTHORING_VOCABULARIES: Final[Mapping[str, type[StrEnum]]] = MappingProxyType(
    {
        "to_state": ConstraintLifecycleState,
        "successor_state": ConstraintLifecycleState,
        "state": ConstraintCategoryState,
    }
)

#: Every calendar-date field on the authoring plane. `date` and never `datetime`:
#: a Constraint's dates carry no clock and no timezone, and the commands refuse a
#: `datetime` by exact type for that reason.
_CONSTRAINT_DATE_FIELDS: Final[tuple[str, ...]] = (
    "date_identified",
    "due_date",
    "completion_date",
    "voided_date",
    "successor_due_date",
)

#: Every BIC/Responsible collection, by the field name that carries it.
_CONSTRAINT_PARTY_FIELDS: Final[tuple[str, ...]] = (
    "bic",
    "responsible",
    "successor_bic",
    "successor_responsible",
)

#: The party object's three admitted keys. A document naming anything else is
#: left untouched, so the command refuses the field rather than this module
#: silently dropping what it did not recognise.
_PARTY_KEYS: Final[frozenset[str]] = frozenset({"kind", "entity_id", "label"})


def _constraint_date(value: object) -> object:
    """One ISO calendar date as a `date`, or exactly what arrived."""
    if not isinstance(value, str):
        return value
    try:
        return date.fromisoformat(value)
    except ValueError:
        return value


def _constraint_party(value: object) -> object:
    """One party object as a `PartyRef`, or exactly what arrived.

    `PartyRef.__post_init__` decides which combinations of kind, identity and
    label are legal, and it raises its own `PartyRefError`. That is caught here
    and the original document is returned, because a refusal is the command's to
    report under the field the caller named -- an escaping `ValueError` would
    leave `invoke` telling the caller the fault was ours.
    """
    if not isinstance(value, Mapping) or not set(value) <= _PARTY_KEYS:
        return value
    if value.get("entity_id") is not None and not isinstance(value.get("entity_id"), str):
        return value
    if value.get("label") is not None and not isinstance(value.get("label"), str):
        return value
    try:
        return PartyRef(
            kind=PartyKind(value["kind"]),
            entity_id=value.get("entity_id"),
            label=value.get("label"),
        )
    except (KeyError, TypeError, ValueError):
        return value


def _constraint_authoring(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    for name, vocabulary in _CONSTRAINT_AUTHORING_VOCABULARIES.items():
        if name in converted:
            converted[name] = _entity_member(converted[name], vocabulary)
    supplied = converted.get("clear_fields")
    if isinstance(supplied, list):
        converted["clear_fields"] = tuple(
            _entity_member(entry, ConstraintUpdateField) for entry in supplied
        )
    for name in _CONSTRAINT_DATE_FIELDS:
        if name in converted:
            converted[name] = _constraint_date(converted[name])
    for name in _CONSTRAINT_PARTY_FIELDS:
        parties = converted.get(name)
        if isinstance(parties, list):
            converted[name] = tuple(_constraint_party(entry) for entry in parties)
    for name in ("ordered_category_ids", "expected_versions"):
        sequence = converted.get(name)
        if isinstance(sequence, list):
            converted[name] = tuple(sequence)
    return converted


def _create_constraint_draft(payload: Mapping[str, Any]) -> Command:
    return CreateConstraintDraft(**_constraint_authoring(payload))


def _create_published_constraint(payload: Mapping[str, Any]) -> Command:
    return CreatePublishedConstraint(**_constraint_authoring(payload))


def _publish_constraint(payload: Mapping[str, Any]) -> Command:
    return PublishConstraint(**_constraint_authoring(payload))


def _update_constraint(payload: Mapping[str, Any]) -> Command:
    return UpdateConstraint(**_constraint_authoring(payload))


def _transition_constraint(payload: Mapping[str, Any]) -> Command:
    return TransitionConstraint(**_constraint_authoring(payload))


def _close_constraint(payload: Mapping[str, Any]) -> Command:
    return CloseConstraint(**_constraint_authoring(payload))


def _close_constraint_with_follow_up(payload: Mapping[str, Any]) -> Command:
    return CloseConstraintWithFollowUp(**_constraint_authoring(payload))


def _void_constraint(payload: Mapping[str, Any]) -> Command:
    return VoidConstraint(**_constraint_authoring(payload))


def _reopen_constraint(payload: Mapping[str, Any]) -> Command:
    return ReopenConstraint(**_constraint_authoring(payload))


def _create_constraint_category(payload: Mapping[str, Any]) -> Command:
    return CreateConstraintCategory(**_constraint_authoring(payload))


def _update_constraint_category(payload: Mapping[str, Any]) -> Command:
    return UpdateConstraintCategory(**_constraint_authoring(payload))


def _deactivate_constraint_category(payload: Mapping[str, Any]) -> Command:
    return DeactivateConstraintCategory(**_constraint_authoring(payload))


def _reorder_constraint_categories(payload: Mapping[str, Any]) -> Command:
    return ReorderConstraintCategories(**_constraint_authoring(payload))


# PC-CM-RUN01-WP05. Neither Project Controls payload carries a date, a party
# collection or a clear list, so neither goes through `_constraint_authoring`:
# every field is already the scalar the command declares, and a shape
# conversion that converts nothing would only be a place for one to appear
# later without being noticed. Closed the way every builder here is closed --
# the dataclass names its fields and an unknown key is a `TypeError` the
# boundary reports as an invalid request -- so no server-owned field is
# reachable from a payload.
def _configure_project_controls(payload: Mapping[str, Any]) -> Command:
    return ConfigureProjectControls(**payload)


def _read_project_controls_status(payload: Mapping[str, Any]) -> Command:
    return ReadProjectControlsStatus(**payload)


_SYNC_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "external_row_key",
        "constraint_id",
        "constraint_code",
        "category",
        "description",
        "date_identified",
        "status",
        "bic",
        "responsible",
        "due_date",
        "reference",
        "current_update",
        "completion_date",
    }
)


def _sync_row(value: object) -> object:
    if not isinstance(value, Mapping) or not set(value) <= _SYNC_ROW_KEYS:
        return value
    converted = dict(value)
    for name in ("date_identified", "due_date", "completion_date"):
        if name in converted:
            converted[name] = _constraint_date(converted[name])
    if "status" in converted:
        converted["status"] = _entity_member(converted["status"], ConstraintLifecycleState)
    for name in ("bic", "responsible"):
        parties = converted.get(name)
        if isinstance(parties, list):
            converted[name] = tuple(_constraint_party(entry) for entry in parties)
    try:
        return NormalizedExternalConstraintRow(**converted)
    except (TypeError, ValueError):
        return value


def _constraint_sync(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    rows = converted.get("rows")
    if isinstance(rows, list):
        converted["rows"] = tuple(_sync_row(row) for row in rows)
    if "resolution" in converted:
        converted["resolution"] = _entity_member(converted["resolution"], ConstraintSyncResolution)
    manual_patch = converted.get("manual_patch")
    if isinstance(manual_patch, Mapping):
        converted["manual_patch"] = _constraint_authoring(manual_patch)
    return converted


def _read_constraint_sync_state(payload: Mapping[str, Any]) -> Command:
    return ReadConstraintSyncState(**payload)


def _read_constraint_sync_delta(payload: Mapping[str, Any]) -> Command:
    return ReadConstraintSyncDelta(**payload)


def _list_constraint_sync_conflicts(payload: Mapping[str, Any]) -> Command:
    return ListConstraintSyncConflicts(**payload)


def _preview_constraint_sync(payload: Mapping[str, Any]) -> Command:
    return PreviewConstraintSync(**_constraint_sync(payload))


def _apply_constraint_sync(payload: Mapping[str, Any]) -> Command:
    return ApplyConstraintSync(**payload)


def _acknowledge_constraint_sync(payload: Mapping[str, Any]) -> Command:
    return AcknowledgeConstraintSync(**payload)


def _resolve_constraint_sync_conflict(payload: Mapping[str, Any]) -> Command:
    return ResolveConstraintSyncConflict(**_constraint_sync(payload))


# --- external references: the log-row to Constraint pairing (WP-CEREF) ---------
#
# Shape conversion and nothing else: a JSON array is not a tuple. Every bound
# and every refusal is the command's own, under its own field token.


def _constraint_external_refs(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    for name in ("row_keys", "bindings"):
        value = converted.get(name)
        if isinstance(value, list):
            converted[name] = tuple(value)
    return converted


def _list_constraint_external_refs(payload: Mapping[str, Any]) -> Command:
    return ListConstraintExternalRefs(**payload)


def _resolve_constraint_external_refs(payload: Mapping[str, Any]) -> Command:
    return ResolveConstraintExternalRefs(**_constraint_external_refs(payload))


def _bind_constraint_external_refs(payload: Mapping[str, Any]) -> Command:
    return BindConstraintExternalRefs(**_constraint_external_refs(payload))


def _unbind_constraint_external_ref(payload: Mapping[str, Any]) -> Command:
    return UnbindConstraintExternalRef(**payload)


# --- constraint signals (WP-CSIG) -------------------------------------------------
#
# Shape conversion and nothing else: a JSON array is not a tuple.


def _list_constraint_signals(payload: Mapping[str, Any]) -> Command:
    return ListConstraintSignals(**payload)


def _review_constraint_signals(payload: Mapping[str, Any]) -> Command:
    converted = dict(payload)
    if isinstance(converted.get("reviews"), list):
        converted["reviews"] = tuple(converted["reviews"])
    return ReviewConstraintSignals(**converted)


# --- the Meeting records plane (WP-MTG-04) ------------------------------------
#
# Shape conversion and nothing else, exactly as the Constraint builders above:
# an RFC 3339 string is not a `datetime`, a JSON array is not a tuple, and a JSON
# string is not a `MeetingStatus`. A value that does not convert is left exactly
# as it arrived, so the command refuses it under its own field token rather than
# this module refusing it under a plane's. Nothing here validates, trims,
# normalizes an email or decides a series selector: those are WP-MTG-01's rules,
# applied by the command through the domain request value.

#: The single-valued closed vocabularies a Meeting request may carry.
_MEETING_VOCABULARIES: Final[Mapping[str, type[StrEnum]]] = MappingProxyType(
    {
        "status": MeetingStatus,
        "time_scope": MeetingTimeScope,
        "sort_direction": MeetingSortDirection,
        "notes_mode": MeetingNotesMode,
    }
)

#: Every Meeting instant a request may carry.
_MEETING_INSTANTS: Final[tuple[str, ...]] = (
    "start_at",
    "end_at",
    "start_at_from",
    "start_at_before",
    # WP2-W3 `meetings.provider.bind`.
    "occurrence_original_start_utc",
)

#: The arrays a Meeting request carries, converted to the tuples the commands
#: declare. Attendee objects stay objects: `normalize_attendee` reads them.
_MEETING_SEQUENCES: Final[tuple[str, ...]] = (
    "attendees",
    "attendees_replace",
    "attachment_document_ids",
    "attachment_add_document_ids",
    "attachment_remove_ids",
)


def _meeting_instant(value: object) -> object:
    """One RFC 3339 string as a `datetime`, or exactly what arrived."""
    if not isinstance(value, str):
        return value
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return value


def _meeting_shapes(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    for name, vocabulary in _MEETING_VOCABULARIES.items():
        if name in converted:
            converted[name] = _entity_member(converted[name], vocabulary)
    for name in _MEETING_INSTANTS:
        if name in converted:
            converted[name] = _meeting_instant(converted[name])
    for name in _MEETING_SEQUENCES:
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    clears = converted.get("clear_fields")
    if isinstance(clears, list):
        converted["clear_fields"] = tuple(
            _entity_member(entry, MeetingClearField) for entry in clears
        )
    return converted


def _create_meeting(payload: Mapping[str, Any]) -> Command:
    return CreateMeeting(**_meeting_shapes(payload))


def _read_meeting(payload: Mapping[str, Any]) -> Command:
    return ReadMeeting(**payload)


def _list_record_events(payload: Mapping[str, Any]) -> Command:
    """`record_events.list`: the family names become members; nothing else converts.

    An unknown key -- `principal_id`, `sequence_number`, a grant or a
    classification included -- reaches the frozen dataclass as an unexpected
    keyword and is refused there, like every other command on this table.
    """
    converted = dict(payload)
    families = converted.get("record_families")
    if isinstance(families, list):
        converted["record_families"] = tuple(
            _enum_or_invalid(item, RecordEventFamily, SafeDetail.RECORD_FAMILIES)
            for item in families
        )
    return ListRecordEvents(**converted)


def _create_knowledge_assertion(payload: Mapping[str, Any]) -> Command:
    """`knowledge.assertions.create`: two instants become datetimes, evidence a tuple.

    Shape conversion only, as `_memory_moments` is. A server-owned field --
    `principal_id`, a classification, an epistemic status, an actor or an
    authority -- reaches the frozen dataclass as an unexpected keyword and is
    refused there (KLP-AC-018).
    """
    converted = dict(payload)
    for name, detail in (
        ("effective_from", SafeDetail.EFFECTIVE_FROM),
        ("effective_to", SafeDetail.EFFECTIVE_TO),
    ):
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        parsed: datetime | None
        try:
            parsed = datetime.fromisoformat(supplied)
        except ValueError:
            parsed = None
        if parsed is None:
            raise InvalidRequestError(detail)
        converted[name] = parsed
    evidence = converted.get("evidence")
    if isinstance(evidence, list):
        converted["evidence"] = tuple(evidence)
    return CreateKnowledgeAssertion(**converted)


def _submit_knowledge_assertion(payload: Mapping[str, Any]) -> Command:
    """`knowledge.assertions.submit`: the create conversions plus the trigger tuple.

    Shape conversion only. A server-owned field reaches the frozen dataclass as
    an unexpected keyword and is refused there (KLP-AC-018).
    """
    converted = dict(payload)
    for name, detail in (
        ("effective_from", SafeDetail.EFFECTIVE_FROM),
        ("effective_to", SafeDetail.EFFECTIVE_TO),
    ):
        supplied = converted.get(name)
        if supplied is None:
            continue
        if not isinstance(supplied, str):
            raise InvalidRequestError(detail)
        parsed: datetime | None
        try:
            parsed = datetime.fromisoformat(supplied)
        except ValueError:
            parsed = None
        if parsed is None:
            raise InvalidRequestError(detail)
        converted[name] = parsed
    for name in ("evidence", "trigger_event_ids"):
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return SubmitKnowledgeAssertion(**converted)


def _list_meetings(payload: Mapping[str, Any]) -> Command:
    return ListMeetings(**_meeting_shapes(payload))


def _search_meetings(payload: Mapping[str, Any]) -> Command:
    return SearchMeetings(**_meeting_shapes(payload))


def _update_meeting(payload: Mapping[str, Any]) -> Command:
    return UpdateMeeting(**_meeting_shapes(payload))


def _update_meeting_series(payload: Mapping[str, Any]) -> Command:
    return UpdateMeetingSeries(**_meeting_shapes(payload))


def _bind_meeting_provider(payload: Mapping[str, Any]) -> Command:
    """`meetings.provider.bind`: the original start becomes an instant; the command
    converts `action` and `provider_event_id_format` itself (its docstring)."""
    return BindMeetingProvider(**_meeting_shapes(payload))


def _reconcile_meeting_providers(payload: Mapping[str, Any]) -> Command:
    """`meetings.provider.reconcile`: `items` becomes a tuple and each item's original
    start an instant; the command converts the closed vocabularies itself."""
    converted = dict(payload)
    items = converted.get("items")
    if isinstance(items, list):
        converted["items"] = tuple(
            _meeting_shapes(item) if isinstance(item, Mapping) else item for item in items
        )
    return ReconcileMeetingProviders(**converted)


def _communications_shapes(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The communications reads (WP4-S5): instants become `datetime`, arrays tuples.

    Nothing else converts; the commands check every shape and bound.
    """
    converted = dict(payload)
    for name in ("from_utc", "to_utc", "known_before"):
        if name in converted:
            converted[name] = _meeting_instant(converted[name])
    for name in ("identifiers", "participants", "message_ids", "status"):
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return converted


def _attach_meeting_transcript(payload: Mapping[str, Any]) -> Command:
    """`meetings.transcript.attach` (PREPLOOP WP1): no conversion; the command checks all."""
    return AttachMeetingTranscript(**payload)


def _read_meeting_records(payload: Mapping[str, Any]) -> Command:
    """`meetings.record.read` (PREPLOOP WP1): the id array becomes a tuple."""
    converted = dict(payload)
    supplied = converted.get("meeting_ids")
    if isinstance(supplied, list):
        converted["meeting_ids"] = tuple(supplied)
    if "known_before" in converted:
        converted["known_before"] = _meeting_instant(converted["known_before"])
    return ReadMeetingRecords(**converted)


def _semantic_search(payload: Mapping[str, Any]) -> Command:
    """`knowledge.semantic_search` (WP-LMR-2): instants become `datetime`, the arrays tuples."""
    converted = dict(payload)
    for name in ("from_utc", "to_utc"):
        if name in converted:
            converted[name] = _meeting_instant(converted[name])
    for name in ("source_kinds", "entity_ids", "link_roles"):
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return SemanticSearch(**converted)


def _read_notebook_transcription_pages(payload: Mapping[str, Any]) -> Command:
    """`notebooks.transcription.pages` (WP-RMNT-1): the page array becomes a tuple."""
    converted = dict(payload)
    if isinstance(converted.get("pages"), list):
        converted["pages"] = tuple(converted["pages"])
    return ReadNotebookTranscriptionPages(**converted)


def _read_entity_links(payload: Mapping[str, Any]) -> Command:
    """`knowledge.entity_links.read` (WP-ELR-2a): the roles array becomes a tuple."""
    converted = dict(payload)
    if isinstance(converted.get("roles"), list):
        converted["roles"] = tuple(converted["roles"])
    return ReadEntityLinks(**converted)


def _tupled(payload: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """`payload` with the named JSON arrays as tuples (WP-PDI-3)."""
    converted = dict(payload)
    for name in names:
        if isinstance(converted.get(name), list):
            converted[name] = tuple(converted[name])
    return converted


def _review_standup_signals(payload: Mapping[str, Any]) -> Command:
    """`standup_signals.review` (WP-SUS-2): the JSON array becomes a tuple."""
    converted = dict(payload)
    if isinstance(converted.get("reviews"), list):
        converted["reviews"] = tuple(converted["reviews"])
    return ReviewStandupSignals(**converted)


#: The writer fields `prep.run.submit` derives; a payload's are ignored.
_SERVER_DERIVED_PREP_FIELDS: Final = frozenset({"prep_platform", "writer_ref"})


def _read_prep_plan(payload: Mapping[str, Any]) -> Command:
    """`prep.plan.read` (PREPLOOP WP3): no conversion; the command checks all."""
    return ReadPrepPlan(**payload)


def _refine_prep_plan(payload: Mapping[str, Any]) -> Command:
    """`prep.plan.refine` (PREPLOOP WP3): the term array becomes a tuple."""
    converted = dict(payload)
    supplied = converted.get("terms")
    if isinstance(supplied, list):
        converted["terms"] = tuple(supplied)
    return RefinePrepPlan(**converted)


def _submit_prep_run(payload: Mapping[str, Any]) -> Command:
    """`prep.run.submit` (PREPLOOP WP2): the item array becomes a tuple.

    A `prep_platform` or `writer_ref` in the payload is dropped here, unread:
    the run's platform and writer are derived from the authenticated client
    (`ApplicationService._prep_run_submit`), so a client cannot claim another
    platform's run, and an older client prompt that still sends one keeps
    working.
    """
    converted = {
        name: value for name, value in payload.items() if name not in _SERVER_DERIVED_PREP_FIELDS
    }
    supplied = converted.get("items")
    if isinstance(supplied, list):
        converted["items"] = tuple(supplied)
    return SubmitPrepRun(**converted)


#: The writer fields `prep.review.submit` derives; a payload's are ignored.
_SERVER_DERIVED_REVIEW_FIELDS: Final = frozenset(
    {"writer_ref", "grader_platform", "grader_kind", "prep_platform", "platform"}
)


def _submit_prep_review(payload: Mapping[str, Any]) -> Command:
    """`prep.review.submit` (PREPLOOP WP4): arrays become tuples.

    A `writer_ref`, `grader_platform`, `grader_kind`, `prep_platform` or
    `platform` in the payload is dropped here, unread: the grade's writer and
    platform come from the authenticated client (AC4.3), so a client cannot
    submit as another.
    """
    converted = {
        name: value for name, value in payload.items() if name not in _SERVER_DERIVED_REVIEW_FIELDS
    }
    for name in ("verdicts", "unanticipated", "useful_reasons"):
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return SubmitPrepReview(**converted)


def _rule_prep_review(payload: Mapping[str, Any]) -> Command:
    """`prep.review.rule` (PREPLOOP WP4): the verdict array becomes a tuple."""
    converted = dict(payload)
    supplied = converted.get("verdicts")
    if isinstance(supplied, list):
        converted["verdicts"] = tuple(supplied)
    return RulePrepReview(**converted)


def _report_prep_gaps(payload: Mapping[str, Any]) -> Command:
    """`prep.gaps.report` (PREPLOOP WP5): the finds array becomes a tuple.

    A `writer_ref`, `platform` or the like in the payload is dropped here,
    unread: the report's writer and platform come from authentication.
    """
    converted = {
        name: value for name, value in payload.items() if name not in _SERVER_DERIVED_REVIEW_FIELDS
    }
    supplied = converted.get("finds")
    if isinstance(supplied, list):
        converted["finds"] = tuple(supplied)
    return ReportPrepGaps(**converted)


def _read_prep_runs(payload: Mapping[str, Any]) -> Command:
    """`prep.run.read` (PREPLOOP WP2): no conversion; the command checks all."""
    return ReadPrepRuns(**payload)


def _read_meeting_context(payload: Mapping[str, Any]) -> Command:
    """`meetings.context.read` (WP5-S5): the id array becomes a tuple.

    Nothing else converts; the command checks every shape and bound.
    """
    converted = dict(payload)
    supplied = converted.get("meeting_ids")
    if isinstance(supplied, list):
        converted["meeting_ids"] = tuple(supplied)
    return ReadMeetingContext(**converted)


def _project_reports_shapes(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The project-report reads (WP4P-S4): ISO dates become `date`, arrays tuples.

    A date that is not an exact `YYYY-MM-DD` string is passed on as given and
    refused by the command. Nothing else converts; the commands check every
    shape and bound.
    """
    converted = dict(payload)
    for name in ("date_from", "date_to"):
        supplied = converted.get(name)
        if isinstance(supplied, str) and _ISO_DAY.fullmatch(supplied):
            with suppress(ValueError):
                converted[name] = date.fromisoformat(supplied)
    for name in (
        "project_ids",
        "status_classes",
        "statuses",
        "identifiers",
        "group_keys",
        "measures",
        "record_ids",
    ):
        supplied = converted.get(name)
        if isinstance(supplied, list):
            converted[name] = tuple(supplied)
    return converted


def _update_issue(payload: Mapping[str, Any]) -> Command:
    """`issues.update`: `clear_fields` becomes a tuple; nothing else converts.

    A server-owned field -- `principal_id`, an authority class, a decision
    channel, `recorded_at` -- reaches the frozen dataclass as an unexpected
    keyword and is refused there (S1 contract section 7.1).
    """
    converted = dict(payload)
    clears = converted.get("clear_fields")
    if isinstance(clears, list):
        converted["clear_fields"] = tuple(clears)
    return UpdateIssue(**converted)


#: Record lineage S1 and S2: the list-valued lineage payload keys that become
#: tuples. Nothing else converts.
_LINEAGE_LIST_KEYS: Final = (
    "evidence_anchors",
    "closure_evidence_anchors",
    "membership_evidence_anchors",
    "association_intents",
)


#: S3.1 section 7.4: the related read's lists, converted to tuples here and
#: validated by the command (a non-list is refused there, naming its field).
_RELATED_LIST_KEYS: Final = ("seeds", "acceptance_bases", "relation_types")


def _related_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    converted = dict(payload)
    for key in _RELATED_LIST_KEYS:
        value = converted.get(key)
        if isinstance(value, list):
            converted[key] = tuple(value)
    return converted


def _with_evidence_tuple(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Record lineage: an evidence-set (or intent) list becomes a tuple; nothing else converts.

    A server-owned field reaches the frozen dataclass as an unexpected keyword
    and is refused there (S1 contract section 7.1), and a malformed anchor is
    refused by the command's own parse.
    """
    converted = dict(payload)
    for key in _LINEAGE_LIST_KEYS:
        value = converted.get(key)
        if isinstance(value, list):
            converted[key] = tuple(value)
    return converted


_BUILDERS: Mapping[Capability, Callable[[Mapping[str, Any]], Command]] = MappingProxyType(
    {
        Capability.CAPABILITIES_GET: _get_capabilities,
        Capability.CANVAS_WORKSPACE_GET: _get_canvas_workspace,
        Capability.CANVAS_WORKSPACE_PUT: _put_canvas_workspace,
        Capability.SOURCES_LIST: _list_sources,
        Capability.SOURCES_METADATA: _get_source_metadata,
        Capability.SOURCES_FETCH: _fetch_source,
        Capability.SOURCES_STATUS: _get_source_status,
        Capability.SOURCES_ENROLL: _enroll_source,
        Capability.KNOWLEDGE_SEARCH: _search_knowledge,
        Capability.KNOWLEDGE_READ: _read_knowledge,
        Capability.KNOWLEDGE_REVEAL: _reveal_subject,
        Capability.CAPTURE_CREATE: _create_capture,
        Capability.CAPTURE_REVISE: _revise_capture,
        Capability.CAPTURE_READ: _read_capture,
        Capability.CAPTURE_LIST: _list_captures,
        Capability.CAPTURE_SEARCH: _search_captures,
        Capability.CAPTURE_ARCHIVE: _archive_capture,
        Capability.CAPTURE_RESTORE: _restore_capture,
        Capability.REVIEW_LIST: _list_review_cases,
        Capability.REVIEW_DECIDE: _decide_review_case,
        Capability.CONTINUITY_PULSE: _get_pulse,
        Capability.CONTINUITY_SITUATIONS: _list_situations,
        Capability.CONTINUITY_PROJECTS: _list_projects,
        Capability.CONTINUITY_PROJECTS_READ: _read_project,
        Capability.CONTINUITY_PROJECTS_CREATE: _create_project,
        Capability.CONTINUITY_PROJECTS_UPDATE: _update_project,
        Capability.CONTINUITY_PROJECTS_CLOSE: _close_project,
        Capability.CONTINUITY_SITUATIONS_CREATE: _create_situation,
        Capability.CONTINUITY_TASKS_CREATE: _record_task,
        Capability.KNOWLEDGE_COVERAGE: _get_corpus_coverage,
        Capability.DOCUMENTS_CREATE: _create_managed_document,
        Capability.DOCUMENTS_REVISE: _revise_managed_document,
        Capability.DOCUMENTS_READ: _read_managed_document,
        Capability.DOCUMENTS_LIST: _list_managed_documents,
        Capability.DOCUMENTS_ARCHIVE: _archive_managed_document,
        Capability.DOCUMENTS_RESTORE: _restore_managed_document,
        Capability.TASKS_READ: _read_task,
        Capability.TASKS_LIST: _list_tasks,
        Capability.TASKS_SEARCH: _search_tasks,
        Capability.TASKS_HISTORY: _get_task_history,
        Capability.TASKS_CREATE: _create_task,
        Capability.TASKS_UPDATE: _update_task,
        Capability.TASKS_TRANSITION: _transition_task,
        Capability.TASKS_BULK_PREVIEW: _bulk_preview_tasks,
        Capability.TASKS_BULK_CONFIRM: _bulk_confirm_tasks,
        Capability.TASKS_COMMENTS_LIST: _list_task_comments,
        Capability.TASKS_COMMENTS_CREATE: _create_task_comment,
        Capability.COMMITMENTS_READ: _read_commitment,
        Capability.COMMITMENTS_LIST: _list_commitments,
        Capability.COMMITMENTS_SEARCH: _search_commitments,
        Capability.COMMITMENTS_HISTORY: _get_commitment_history,
        Capability.COMMITMENTS_WAITING_ON: _waiting_on,
        Capability.COMMITMENTS_CREATE: _create_commitment,
        Capability.COMMITMENTS_UPDATE: _update_commitment,
        Capability.COMMITMENTS_CLOSE: _close_commitment,
        Capability.CONSTRAINTS_READ: _read_constraint,
        Capability.CONSTRAINTS_LIST: _list_constraints,
        Capability.CONSTRAINTS_SEARCH: _search_constraints,
        Capability.CONSTRAINTS_HISTORY: _read_constraint_history,
        Capability.CONSTRAINTS_OVERVIEW: _read_constraint_overview,
        Capability.CONSTRAINTS_PORTFOLIO_LIST: _list_portfolio_constraints,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: _search_portfolio_constraints,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: _read_portfolio_constraint_overview,
        Capability.CONSTRAINT_CATEGORIES_LIST: _list_constraint_categories,
        Capability.CONSTRAINTS_CREATE: _create_constraint_draft,
        Capability.CONSTRAINTS_CREATE_PUBLISHED: _create_published_constraint,
        Capability.CONSTRAINTS_PUBLISH: _publish_constraint,
        Capability.CONSTRAINTS_UPDATE: _update_constraint,
        Capability.CONSTRAINTS_TRANSITION: _transition_constraint,
        Capability.CONSTRAINTS_CLOSE: _close_constraint,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: _close_constraint_with_follow_up,
        Capability.CONSTRAINTS_VOID: _void_constraint,
        Capability.CONSTRAINTS_REOPEN: _reopen_constraint,
        Capability.CONSTRAINT_CATEGORIES_CREATE: _create_constraint_category,
        Capability.CONSTRAINT_CATEGORIES_UPDATE: _update_constraint_category,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: _deactivate_constraint_category,
        Capability.CONSTRAINT_CATEGORIES_REORDER: _reorder_constraint_categories,
        Capability.PROJECT_CONTROLS_CONFIGURE: _configure_project_controls,
        Capability.PROJECT_CONTROLS_STATUS: _read_project_controls_status,
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: _list_constraint_external_refs,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: _resolve_constraint_external_refs,
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: _bind_constraint_external_refs,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: _unbind_constraint_external_ref,
        Capability.CONSTRAINT_SIGNALS_LIST: _list_constraint_signals,
        Capability.CONSTRAINT_SIGNALS_REVIEW: _review_constraint_signals,
        Capability.CONSTRAINT_SYNC_STATE: _read_constraint_sync_state,
        Capability.CONSTRAINT_SYNC_DELTA: _read_constraint_sync_delta,
        Capability.CONSTRAINT_SYNC_CONFLICTS: _list_constraint_sync_conflicts,
        Capability.CONSTRAINT_SYNC_PREVIEW: _preview_constraint_sync,
        Capability.CONSTRAINT_SYNC_APPLY: _apply_constraint_sync,
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: _acknowledge_constraint_sync,
        Capability.CONSTRAINT_SYNC_RESOLVE: _resolve_constraint_sync_conflict,
        Capability.CONTEXT_PREPARE: _prepare_context,
        Capability.CONTEXT_FEEDBACK: _record_context_feedback,
        Capability.GOODNOTES_PULL: _pull_goodnotes_work,
        Capability.GOODNOTES_COMPLETE: _complete_goodnotes_pull,
        Capability.GOODNOTES_STATUS: _get_goodnotes_pull_status,
        Capability.GOODNOTES_WORK: _get_goodnotes_work,
        Capability.GOODNOTES_CONTENT: _get_goodnotes_content,
        Capability.GOODNOTES_PROPOSE: _submit_goodnotes_proposal,
        Capability.GOODNOTES_NOTEBOOKS_LIST: _list_goodnotes_notebooks,
        Capability.GOODNOTES_PAGES_LIST: _list_goodnotes_pages,
        Capability.GOODNOTES_RUNS_LIST: _list_goodnotes_runs,
        Capability.GOODNOTES_READ: _read_goodnotes,
        Capability.GOODNOTES_SEARCH: _search_goodnotes,
        Capability.GOODNOTES_CORRECT: _correct_goodnotes,
        Capability.GSQS_START: _start_gsqs_b0,
        Capability.GSQS_STATUS: _get_gsqs_b0_status,
        Capability.REPORTS_BEGIN_CYCLE: _begin_intelligence_cycle,
        Capability.REPORTS_COMMIT: _commit_intelligence_artifact,
        Capability.REPORTS_RECORD_RUN_STATE: _record_intelligence_run_state,
        Capability.REPORTS_READ: _read_intelligence_artifact,
        Capability.REPORTS_LATEST: _latest_intelligence_artifact,
        Capability.REPORTS_LIST: _list_intelligence_artifacts,
        Capability.REPORTS_SEARCH: _search_intelligence_artifacts,
        Capability.REPORTS_RESOLVE_SET: _resolve_intelligence_set,
        Capability.REPORTS_TYPES_CREATE: _create_report_type,
        Capability.REPORTS_TYPES_LIST: _list_report_types,
        Capability.REPORTS_PUBLISH: _publish_general_report,
        Capability.REPORTS_UPDATE: _update_general_report,
        Capability.REPORTS_HISTORY: _general_report_history,
        Capability.REPORTS_ARCHIVE: _archive_general_report,
        Capability.REPORTS_DELETE: _delete_general_report,
        Capability.REPORTS_RESTORE: _restore_general_report,
        # Reports Modernization WP05b: the operator custody capabilities.
        Capability.REPORTS_HOLD_PLACE: _place_report_hold,
        Capability.REPORTS_HOLD_RELEASE: _release_report_hold,
        Capability.REPORTS_RETENTION_SET: _set_report_retention,
        Capability.REPORTS_RETENTION_GET: _get_report_retention,
        # Reports Modernization WP06: the bounded chunked transfer.
        Capability.REPORTS_TRANSFER_BEGIN: _begin_report_transfer,
        Capability.REPORTS_TRANSFER_APPEND: _append_report_transfer,
        Capability.REPORTS_TRANSFER_FINALIZE: _finalize_report_transfer,
        Capability.REPORTS_TRANSFER_ABORT: _abort_report_transfer,
        Capability.REPORTS_TRANSFER_READ_CHUNK: _read_report_transfer_chunk,
        Capability.ENTITIES_SEARCH: _search_entities,
        Capability.ENTITIES_GET: _get_entity,
        Capability.ENTITIES_RESOLVE: _resolve_entity,
        Capability.ENTITIES_CONTEXT: _get_entity_context,
        Capability.ENTITIES_RELATIONSHIPS: _get_entity_relationships,
        Capability.ENTITIES_GRAPH: _get_entity_graph,
        Capability.ENTITIES_UNRESOLVED_MENTIONS: _list_unresolved_mentions,
        Capability.ENTITIES_IDENTIFIERS_LIST: _list_entity_identifiers,
        Capability.ENTITIES_ALIASES_LIST: _list_entity_aliases,
        Capability.ENTITIES_PROFILE: _get_entity_profile,
        Capability.ENTITIES_NAMES_LIST: _list_entity_names,
        Capability.ENTITIES_ADDRESSES_LIST: _list_entity_addresses,
        Capability.ENTITIES_COMMUNICATION_LIST: _list_entity_communication_methods,
        Capability.ENTITIES_PARTICIPATIONS_LIST: _list_entity_participations,
        Capability.ENTITIES_NAMES_ADD: _add_entity_name,
        Capability.ENTITIES_NAMES_SUPERSEDE: _supersede_entity_name,
        Capability.ENTITIES_NAMES_RETIRE: _retire_entity_name,
        Capability.ENTITIES_ADDRESSES_ADD: _add_entity_address,
        Capability.ENTITIES_ADDRESSES_REVISE: _revise_entity_address,
        Capability.ENTITIES_ADDRESSES_RETIRE: _retire_entity_address,
        Capability.ENTITIES_COMMUNICATION_ADD: _add_entity_communication_method,
        Capability.ENTITIES_COMMUNICATION_REVISE: _revise_entity_communication_method,
        Capability.ENTITIES_COMMUNICATION_RETIRE: _retire_entity_communication_method,
        Capability.ENTITIES_PARTICIPATIONS_CREATE: _create_entity_participation,
        Capability.ENTITIES_PARTICIPATIONS_REVISE: _revise_entity_participation,
        Capability.ENTITIES_PARTICIPATIONS_END: _end_entity_participation,
        Capability.ENTITIES_AFFILIATIONS_CREATE: _create_entity_affiliation,
        Capability.ENTITIES_AFFILIATIONS_REVISE: _revise_entity_affiliation,
        Capability.ENTITIES_AFFILIATIONS_END: _end_entity_affiliation,
        Capability.ENTITIES_CREATE: _create_entity,
        Capability.ENTITIES_UPDATE: _update_entity,
        Capability.ENTITIES_ARCHIVE: _archive_entity,
        Capability.ENTITIES_RESTORE: _restore_entity,
        Capability.ENTITIES_IDENTIFIERS_BIND: _bind_entity_identifier,
        Capability.ENTITIES_IDENTIFIERS_RETIRE: _retire_entity_identifier,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: _supersede_entity_identifier,
        Capability.ENTITIES_ALIASES_ADD: _add_entity_alias,
        Capability.ENTITIES_ALIASES_RETIRE: _retire_entity_alias,
        Capability.ENTITIES_ALIASES_SUPERSEDE: _supersede_entity_alias,
        Capability.ENTITIES_ASSIGNMENTS_LIST: _list_entity_assignments,
        Capability.ENTITIES_ASSIGNMENTS_CREATE: _create_entity_assignment,
        Capability.ENTITIES_ASSIGNMENTS_REVISE: _revise_entity_assignment,
        Capability.ENTITIES_ASSIGNMENTS_END: _end_entity_assignment,
        Capability.ENTITIES_RELATIONSHIPS_CREATE: _create_entity_relationship,
        Capability.ENTITIES_RELATIONSHIPS_REVISE: _revise_entity_relationship,
        Capability.ENTITIES_RELATIONSHIPS_END: _end_entity_relationship,
        Capability.ENTITIES_OBSERVATIONS_LIST: _list_entity_observations,
        Capability.ENTITIES_OBSERVE: _observe_entity_mention,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: _resolve_unresolved_mention,
        Capability.ENTITIES_PROPOSALS_CREATE: _create_entity_proposal,
        Capability.ENTITIES_MERGE_PREVIEW: _preview_entity_merge,
        Capability.ENTITIES_IDENTITY_HISTORY: _get_entity_identity_history,
        Capability.ENTITIES_MERGE: _merge_entities,
        Capability.ENTITIES_SPLIT_PREVIEW: _preview_entity_split,
        Capability.ENTITIES_SPLIT: _split_entity,
        Capability.RELATIONSHIP_MEMORY_CREATE: _create_relationship_memory,
        Capability.RELATIONSHIP_MEMORY_GET: _get_relationship_memory,
        Capability.RELATIONSHIP_MEMORY_LIST: _list_relationship_memories,
        Capability.RELATIONSHIP_MEMORY_SEARCH: _search_relationship_memories,
        Capability.RELATIONSHIP_MEMORY_HISTORY: _get_relationship_memory_history,
        Capability.RELATIONSHIP_MEMORY_REVISE: _revise_relationship_memory,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: _archive_relationship_memory,
        Capability.RELATIONSHIP_MEMORY_RESTORE: _restore_relationship_memory,
        Capability.RELATIONSHIP_MEMORY_PROPOSE: _propose_relationship_memory,
        Capability.MEETINGS_CREATE: _create_meeting,
        Capability.MEETINGS_READ: _read_meeting,
        Capability.MEETINGS_LIST: _list_meetings,
        Capability.MEETINGS_SEARCH: _search_meetings,
        Capability.MEETINGS_UPDATE: _update_meeting,
        Capability.MEETINGS_SERIES_UPDATE: _update_meeting_series,
        Capability.MEETINGS_PROVIDER_BIND: _bind_meeting_provider,
        Capability.MEETINGS_PROVIDER_REVIEW: lambda payload: ReviewMeetingProviders(**payload),
        Capability.MEETINGS_PROVIDER_RECONCILE: _reconcile_meeting_providers,
        Capability.COMMUNICATIONS_SEARCH: lambda payload: SearchCommunications(
            **_communications_shapes(payload)
        ),
        Capability.COMMUNICATIONS_READ: lambda payload: ReadCommunications(
            **_communications_shapes(payload)
        ),
        Capability.COMMUNICATIONS_COVERAGE: lambda payload: CommunicationsCoverage(
            **_communications_shapes(payload)
        ),
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE: lambda payload: (
            SetCommunicationStatusOverride(**payload)
        ),
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE: lambda payload: (
            ClearCommunicationStatusOverride(**payload)
        ),
        Capability.PROJECT_REPORTS_CATALOG: lambda payload: ProjectReportsCatalog(
            **_project_reports_shapes(payload)
        ),
        Capability.PROJECT_REPORTS_QUERY: lambda payload: QueryProjectReports(
            **_project_reports_shapes(payload)
        ),
        Capability.PROJECT_REPORTS_RECORD_HISTORY: lambda payload: ProjectReportRecordHistory(
            **_project_reports_shapes(payload)
        ),
        Capability.PROJECT_REPORTS_COMPARE: lambda payload: CompareProjectReports(
            **_project_reports_shapes(payload)
        ),
        Capability.PROJECT_REPORTS_COVERAGE: lambda payload: ProjectReportsCoverage(
            **_project_reports_shapes(payload)
        ),
        Capability.MEETINGS_CONTEXT_READ: _read_meeting_context,
        Capability.MEETINGS_TRANSCRIPT_ATTACH: _attach_meeting_transcript,
        Capability.MEETINGS_RECORD_READ: _read_meeting_records,
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: _semantic_search,
        Capability.KNOWLEDGE_ENTITY_LINKS_READ: _read_entity_links,
        # WP-PDI-3: the eight project-document reads.
        Capability.PROJECT_DOCUMENTS_SEARCH: lambda payload: SearchProjectDocuments(**payload),
        Capability.PROJECT_DOCUMENTS_READ: lambda payload: ReadProjectDocument(
            **_tupled(payload, "locators")
        ),
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH: lambda payload: SearchProjectDocumentContent(
            **payload
        ),
        Capability.PROJECT_DOCUMENTS_FAMILY: lambda payload: ReadProjectDocumentFamily(**payload),
        Capability.PROJECT_DOCUMENTS_RELATED: lambda payload: ReadRelatedProjectDocuments(
            **_tupled(payload, "relation_types", "statuses")
        ),
        Capability.PROJECT_DOCUMENTS_CHANGES: lambda payload: ReadProjectDocumentChanges(
            **_tupled(payload, "kinds")
        ),
        Capability.PROJECT_DOCUMENTS_COVERAGE: lambda payload: ReadProjectDocumentCoverage(
            **payload
        ),
        Capability.PROJECT_DOCUMENTS_STATUS: lambda payload: ReadProjectDocumentStatus(**payload),
        Capability.PROJECT_DOCUMENTS_REGISTER: lambda payload: ReadProjectDocumentRegister(
            **payload
        ),
        Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH: lambda payload: SearchProjectDocumentCorpus(
            **payload
        ),
        # EIX-2: the enrichment facts and one document's enrichment.
        Capability.PROJECT_DOCUMENTS_FACTS: lambda payload: ReadProjectDocumentFacts(**payload),
        Capability.PROJECT_DOCUMENTS_DOCUMENT: lambda payload: ReadProjectDocumentEnrichment(
            **payload
        ),
        # WP-CITE: record citations; the ids array becomes a tuple.
        Capability.RECORDS_CITE: lambda payload: CiteRecords(**_tupled(payload, "record_ids")),
        Capability.STANDUP_SIGNALS_PACK: lambda payload: PackStandupSignals(**payload),
        Capability.STANDUP_SIGNALS_LIST: lambda payload: ListStandupSignals(**payload),
        Capability.STANDUP_SIGNALS_REVIEW: _review_standup_signals,
        Capability.PREP_PLAN_READ: _read_prep_plan,
        Capability.PREP_PLAN_REFINE: _refine_prep_plan,
        Capability.PREP_RUN_SUBMIT: _submit_prep_run,
        Capability.PREP_RUN_READ: _read_prep_runs,
        Capability.PREP_REVIEWS_DUE: lambda payload: ListPrepReviewsDue(**payload),
        Capability.PREP_REVIEW_LEASE: lambda payload: LeasePrepReview(**payload),
        Capability.PREP_REVIEW_PACKET_READ: lambda payload: ReadPrepReviewPacket(**payload),
        Capability.PREP_REVIEW_SUBMIT: _submit_prep_review,
        Capability.PREP_REVIEW_DISPUTES: lambda payload: ListPrepReviewDisputes(**payload),
        Capability.PREP_REVIEW_RULE: _rule_prep_review,
        Capability.PREP_REVIEW_READ: lambda payload: ReadPrepReview(**payload),
        Capability.PREP_GAPS_DUE: lambda payload: ListPrepGapsDue(**payload),
        Capability.PREP_GAPS_SEARCH: lambda payload: SearchPrepGaps(**payload),
        Capability.PREP_GAPS_REPORT: _report_prep_gaps,
        Capability.PREP_LESSONS_LIST: lambda payload: ListPrepLessons(**payload),
        Capability.PREP_LESSON_VETO: lambda payload: VetoPrepLesson(**payload),
        Capability.PREP_TRENDS_READ: lambda payload: ReadPrepTrends(**payload),
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING: lambda payload: (
            ListPendingNotebookTranscriptions(**payload)
        ),
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES: _read_notebook_transcription_pages,
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: lambda payload: SubmitNotebookTranscription(
            **payload
        ),
        Capability.RECORD_EVENTS_LIST: _list_record_events,
        Capability.RECORD_EVENTS_PROVENANCE: lambda payload: GetRecordEventProvenance(**payload),
        Capability.KNOWLEDGE_ASSERTIONS_READ: lambda payload: ReadKnowledgeAssertion(**payload),
        Capability.KNOWLEDGE_ASSERTIONS_LIST: lambda payload: ListKnowledgeAssertions(**payload),
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: lambda payload: SearchKnowledgeAssertions(
            **payload
        ),
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: lambda payload: GetKnowledgeAssertionHistory(
            **payload
        ),
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: lambda payload: RevealKnowledgeAssertion(**payload),
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: _create_knowledge_assertion,
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: _submit_knowledge_assertion,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: lambda payload: CheckpointKnowledgeDiscovery(
            **payload
        ),
        Capability.ISSUES_CREATE: lambda payload: CreateIssue(**payload),
        Capability.ISSUES_READ: lambda payload: ReadIssue(**payload),
        Capability.ISSUES_LIST: lambda payload: ListIssues(**payload),
        Capability.ISSUES_UPDATE: _update_issue,
        Capability.ISSUES_PROJECT_LINKS_ADD: lambda payload: AddIssueProjectLink(**payload),
        Capability.ISSUES_PROJECT_LINKS_END: lambda payload: EndIssueProjectLink(**payload),
        Capability.ISSUES_MEMBERSHIPS_ADD: lambda payload: AddIssueMembership(
            **_with_evidence_tuple(payload)
        ),
        Capability.ISSUES_MEMBERSHIPS_END: lambda payload: EndIssueMembership(**payload),
        Capability.RECORDS_ASSOCIATIONS_ASSERT: lambda payload: AssertRecordAssociation(
            **_with_evidence_tuple(payload)
        ),
        Capability.RECORDS_ASSOCIATIONS_CORRECT: lambda payload: CorrectRecordAssociation(
            **_with_evidence_tuple(payload)
        ),
        Capability.RECORDS_ASSOCIATIONS_END: lambda payload: EndRecordAssociation(
            **_with_evidence_tuple(payload)
        ),
        Capability.RECORDS_LINEAGE: lambda payload: ReadRecordLineage(**payload),
        Capability.MEETINGS_NOTES_VERSIONS: lambda payload: ListMeetingNoteVersions(**payload),
        Capability.MEETINGS_NOTES_READ_VERSION: lambda payload: ReadMeetingNoteVersion(**payload),
        Capability.ISSUES_CLOSE: lambda payload: CloseIssue(**_with_evidence_tuple(payload)),
        Capability.ISSUES_REOPEN: lambda payload: ReopenIssue(**_with_evidence_tuple(payload)),
        Capability.ISSUES_CLOSURE_READINESS: lambda payload: ReadIssueClosureReadiness(**payload),
        Capability.ISSUES_MEMBERSHIPS_CORRECT: lambda payload: CorrectIssueMembership(
            **_with_evidence_tuple(payload)
        ),
        Capability.ISSUES_HANDOFFS_RECORD: lambda payload: RecordIssueHandoff(**payload),
        Capability.ISSUES_HANDOFFS_LIST: lambda payload: ListIssueHandoffs(**payload),
        Capability.ISSUES_WORK_CREATE_TASK: lambda payload: CreateIssueWorkTask(
            **_with_evidence_tuple(payload)
        ),
        Capability.ISSUES_WORK_CREATE_COMMITMENT: lambda payload: CreateIssueWorkCommitment(
            **_with_evidence_tuple(payload)
        ),
        # Record lineage S3 (S3 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONTEST: lambda payload: ContestRecordAssociation(
            **_with_evidence_tuple(payload)
        ),
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: lambda payload: ReinstateRecordAssociation(
            **_with_evidence_tuple(payload)
        ),
        Capability.RECORDS_ASSOCIATIONS_HISTORY: lambda payload: ReadRecordAssociationHistory(
            **payload
        ),
        Capability.ISSUES_HISTORY: lambda payload: ReadIssueHistory(**payload),
        Capability.ISSUES_TIMELINE: lambda payload: ReadIssueTimeline(**payload),
        Capability.ISSUES_HANDOFFS_CORRECT: lambda payload: CorrectIssueHandoff(**payload),
        Capability.RECORDS_BACKFILL_PLAN: lambda payload: PlanLineageBackfill(**payload),
        Capability.RECORDS_BACKFILL_REPORT: lambda payload: ReportLineageBackfill(**payload),
        # Record lineage S4 (S4 contract section 7).
        Capability.PROGRAMS_MEMBERS_RESOLVE: lambda payload: ResolveProgramMembers(
            **_program_request(payload)
        ),
        Capability.PROGRAMS_OVERVIEW: lambda payload: ReadProgramOverview(
            **_program_request(payload)
        ),
        Capability.COMMITMENTS_V2_READ: lambda payload: ReadCommitmentV2(**payload),
        Capability.COMMITMENTS_V2_LIST: lambda payload: ListCommitmentsV2(**_work_filters(payload)),
        Capability.COMMITMENTS_V2_SEARCH: lambda payload: SearchCommitmentsV2(
            **_work_filters(payload)
        ),
        Capability.COMMITMENTS_V2_WAITING_ON: lambda payload: WaitingOnV2(
            **_with_project_ids(payload)
        ),
        Capability.REPORTS_MANIFEST: lambda payload: ReadReportManifest(**payload),
        # Record lineage S3.1 (S3.1 contract sections 7.2 to 7.4).
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: lambda payload: ConfirmRecordAssociation(
            **payload
        ),
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: lambda payload: ConfirmIssueMembership(**payload),
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: lambda payload: ConfirmIssueProjectLink(**payload),
        Capability.RECORDS_LINEAGE_RELATED: lambda payload: ReadRelatedRecords(
            **_related_request(payload)
        ),
        # CPM Workbench S5b-2 (worker and capabilities contract section 3.5).
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: lambda payload: ImportSchedulePublication(
            **payload
        ),
        Capability.SCHEDULE_SERIES_LIST: lambda payload: ListScheduleSeries(**payload),
        Capability.SCHEDULE_PUBLICATIONS_LIST: lambda payload: ListSchedulePublications(**payload),
        Capability.SCHEDULE_PUBLICATIONS_READ: lambda payload: ReadSchedulePublication(**payload),
        Capability.SCHEDULE_ACTIVITIES_LIST: lambda payload: ListScheduleActivities(
            **_schedule_activities_request(payload)
        ),
        Capability.SCHEDULE_ACTIVITIES_HISTORY: lambda payload: ReadScheduleActivityHistory(
            **payload
        ),
        Capability.SCHEDULE_CHANGES_LIST: lambda payload: ListScheduleChanges(**payload),
        # P6 XER import S7-4a (contract section 10.3): every field as sent, the
        # arrays as tuples; the commands check the strict inputs.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6: lambda payload: ImportScheduleP6Publication(
            **payload
        ),
        Capability.SCHEDULE_P6_FIELDS_AVAILABLE: lambda payload: ListScheduleP6AvailableFields(
            **payload
        ),
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED: lambda payload: SetScheduleP6CapturedFields(
            **_p6_request(payload)
        ),
        Capability.SCHEDULE_P6_ACTIVITIES_LIST: lambda payload: ListScheduleP6Activities(
            **_p6_request(payload)
        ),
        Capability.SCHEDULE_P6_RELATIONSHIPS_LIST: lambda payload: ListScheduleP6Relationships(
            **_p6_request(payload)
        ),
        Capability.SCHEDULE_P6_CALENDARS_LIST: lambda payload: ListScheduleP6Calendars(
            **_p6_request(payload)
        ),
        Capability.SCHEDULE_P6_FIELD_VALUES_LIST: lambda payload: ListScheduleP6FieldValues(
            **_p6_request(payload)
        ),
        # Schedule Scenarios S6-3 (contract section 15.5): every field as sent;
        # the heavy documents stay opaque JSON until the handler.
        Capability.SCHEDULE_SCENARIOS_CREATE: lambda payload: CreateScheduleScenario(**payload),
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE: lambda payload: CreateScheduleScenarioVersion(
            **payload
        ),
        Capability.SCHEDULE_CPM_RUNS_CREATE: lambda payload: CreateScheduleCpmRun(**payload),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD: lambda payload: RecordScheduleScenarioOutput(
            **payload
        ),
        Capability.SCHEDULE_BASELINES_PROPOSE: lambda payload: ProposeScheduleBaseline(**payload),
        Capability.SCHEDULE_BASELINES_WITHDRAW: lambda payload: WithdrawScheduleBaseline(**payload),
        Capability.SCHEDULE_BASELINES_APPROVE: lambda payload: ApproveScheduleBaseline(**payload),
        Capability.SCHEDULE_BASELINES_REJECT: lambda payload: RejectScheduleBaseline(**payload),
        Capability.SCHEDULE_BASELINES_REVOKE: lambda payload: RevokeScheduleBaseline(**payload),
        Capability.SCHEDULE_BASELINES_SET_GOVERNING: lambda payload: SetGoverningScheduleBaseline(
            **payload
        ),
        Capability.SCHEDULE_SCENARIOS_LIST: lambda payload: ListScheduleScenarios(**payload),
        Capability.SCHEDULE_SCENARIOS_READ: lambda payload: ReadScheduleScenario(**payload),
        Capability.SCHEDULE_SCENARIO_VERSIONS_READ: lambda payload: ReadScheduleScenarioVersion(
            **payload
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES: lambda payload: (
            ListScheduleScenarioActivities(**payload)
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS: lambda payload: (
            ListScheduleScenarioRelationships(**payload)
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES: lambda payload: ListScheduleScenarioChanges(
            **payload
        ),
        Capability.SCHEDULE_CPM_RUNS_READ: lambda payload: ReadScheduleCpmRun(**payload),
        Capability.SCHEDULE_CPM_RUNS_ACTIVITIES: lambda payload: ListScheduleCpmRunActivities(
            **payload
        ),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST: lambda payload: ListScheduleScenarioOutputs(
            **payload
        ),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_READ: lambda payload: ReadScheduleScenarioOutput(
            **payload
        ),
        Capability.SCHEDULE_SERIES_CURRENT: lambda payload: ReadScheduleSeriesCurrent(**payload),
        Capability.SCHEDULE_SERIES_MATCH_DECISIONS: lambda payload: (
            ListScheduleSeriesMatchDecisions(**payload)
        ),
        Capability.SCHEDULE_BASELINES_LIST: lambda payload: ListScheduleBaselines(**payload),
        Capability.SCHEDULE_BASELINES_READ: lambda payload: ReadScheduleBaseline(**payload),
        Capability.SCHEDULE_BASELINES_GOVERNING: lambda payload: ReadGoverningScheduleBaseline(
            **payload
        ),
        Capability.SCHEDULE_BASELINES_COMPARE: lambda payload: CompareScheduleBaseline(**payload),
        # Files workspace (files-workspace contract section 6): every field is the
        # caller's; an undeclared key (a host path, a principal, a token) is the
        # constructor's `TypeError`, refused as every undeclared field is.
        Capability.FILES_WORKSPACES_LIST: lambda payload: ListFileWorkspaces(**payload),
        Capability.FILES_LIST: lambda payload: ListFiles(**payload),
        Capability.FILES_STAT: lambda payload: StatFile(**payload),
        Capability.FILES_SEARCH: lambda payload: SearchFiles(**payload),
        Capability.FILES_PREVIEW: lambda payload: PreviewFile(**payload),
        Capability.FILES_HISTORY: lambda payload: GetFileHistory(**payload),
        Capability.FILES_DOWNLOAD_BEGIN: lambda payload: BeginFileDownload(**payload),
        Capability.FILES_MKDIR: lambda payload: MakeFileDirectory(**payload),
        Capability.FILES_COPY: lambda payload: CopyFile(**payload),
        Capability.FILES_UPLOAD_BEGIN: lambda payload: BeginFileUpload(**payload),
        Capability.FILES_UPLOAD_ABORT: lambda payload: AbortFileUpload(**payload),
        Capability.FILES_RENAME: lambda payload: RenameFile(**payload),
        Capability.FILES_MOVE: lambda payload: MoveFile(**payload),
        Capability.FILES_TRASH: lambda payload: TrashFile(**payload),
        Capability.FILES_RESTORE: lambda payload: RestoreFile(**payload),
        Capability.FILES_UPLOAD_FINALIZE: lambda payload: FinalizeFileUpload(**payload),
        Capability.FILES_WRITE_TEXT: lambda payload: WriteFileText(**payload),
        Capability.FILES_PUBLICATION_BEGIN: lambda payload: BeginFilePublication(
            **_tupled(payload, "entries")
        ),
        Capability.FILES_PUBLICATION_STAGE: lambda payload: StageFilePublication(
            **_tupled(payload, "items")
        ),
        Capability.FILES_PUBLICATION_FINALIZE: lambda payload: FinalizeFilePublication(**payload),
        Capability.FILES_PUBLICATION_STATUS: lambda payload: GetFilePublicationStatus(
            **_tupled(payload, "states")
        ),
        Capability.FILES_PUBLICATION_MONITOR: lambda payload: MonitorFilePublications(
            **_tupled(payload, "states")
        ),
        Capability.FILES_PUBLICATION_CANCEL: lambda payload: CancelFilePublication(**payload),
    }
)


def _named(capability: str) -> Capability:
    """The capability this request names, or a refusal.

    An unknown name is `invalid_request` and not `unsupported`: `unsupported`
    says this build does not serve a capability that exists, and a value outside
    the 125 canonical names refers to nothing.
    """
    try:
        return Capability(capability)
    except ValueError:
        try:
            NativeSourceCapability(capability)
        except ValueError:
            pass
        else:
            raise UnsupportedError() from None
    raise InvalidRequestError()


def _metadata(capability: Capability, arguments: Mapping[str, Any]) -> RequestMetadata:
    """The common envelope, built by the contract model that owns its rules.

    The capability comes from the transport's own routing rather than from the
    document, so the two cannot disagree. A document that names it anyway is
    refused — `RequestMetadata` would receive the argument twice — rather than
    accepted with one of the two winning silently.
    """
    fields = {name: value for name, value in arguments.items() if name != PAYLOAD_KEY}
    try:
        return RequestMetadata(capability=capability, **fields)
    except (TypeError, ValueError):
        # `ValidationError` is a `ValueError`. Caught together because the two
        # say the same thing here: the envelope the caller sent is not one.
        pass
    # Raised outside the handler, as everywhere else in this repository: the
    # original renders the rejected input, and leaving the handler first is what
    # actually clears `__context__`.
    if not _is_purpose(fields.get("purpose")):
        # The one envelope field with a closed vocabulary a caller chooses from.
        # The list is the purposes this capability permits -- domain enum values,
        # in declaration order -- so it answers "which purpose" for this request
        # rather than listing every purpose there is.
        permitted = permitted_purposes(capability)
        raise InvalidRequestError(
            SafeDetail.PURPOSE,
            allowed_values={SafeDetail.PURPOSE: tuple(p.value for p in Purpose if p in permitted)},
        )
    raise InvalidRequestError()


def _is_purpose(value: object) -> bool:
    """Whether `value` names a `Purpose`, as the envelope model would read it."""
    if isinstance(value, Purpose):
        return True
    return isinstance(value, str) and value in _PURPOSE_VALUES


_PURPOSE_VALUES: Final[frozenset[str]] = frozenset(purpose.value for purpose in Purpose)


def _command(capability: Capability, payload: Mapping[str, Any]) -> Command:
    """The command for `capability`, built from the caller's payload.

    A `TypeError` is the constructor saying the payload named a field the
    command does not have, or omitted one it requires, or was not an object at
    all. All three are `invalid_request`, and none of them may escape as a crash.
    """
    build = _BUILDERS.get(capability)
    if build is None:
        # A known capability with no command on this transport is unsupported,
        # not malformed and never an internal KeyError.
        raise UnsupportedError()
    try:
        return build(payload)
    except TypeError:
        pass
    raise InvalidRequestError()


def normalize(capability: str, arguments: Mapping[str, Any]) -> tuple[RequestMetadata, Command]:
    """Build the request pair `ApplicationService.invoke` takes, or refuse.

    `capability` is the name the transport routed on — an HTTP path segment, an
    MCP tool name. `arguments` is the document beside it: the common metadata
    fields, and the capability's own fields under `payload`.

    Raises `InvalidRequestError` and nothing else. Every other outcome is the
    application's to decide, including whether the request is allowed.
    """
    named = _named(capability)
    payload = arguments.get(PAYLOAD_KEY, {})
    if not isinstance(payload, Mapping):
        raise InvalidRequestError()
    return _metadata(named, arguments), _command(named, payload)

"""The unit of work, and the adapters that put the free functions behind ports.

Everything else in this package is statements: a function taking a `Connection`,
with the caller owning the transaction. This is the caller. `SqlAlchemyUnitOfWork`
opens one transaction on `__enter__`, hands out repositories bound to its
connection, and commits or rolls back on `__exit__` — so an application use case
gets a transaction without ever seeing a connection, which is what
`docs/architecture/module-boundaries.md` section 5.3 asks for.

The adapters are thin on purpose. Each method is one call to the function that
already implements it, plus two translations:

**Errors become the port's vocabulary.** An application use case may not import
`infrastructure`, so it cannot catch a `SQLAlchemyError`, an
`IsolationLevelError`, or `persistence.search`'s private classes; and this
package may not import `application`, so it cannot raise the public error. The
translation therefore happens here, into `contracts.ports`, which both sides can
see. `_read` classifies by retryability and nothing else: an unreachable server
is `EvidenceUnavailableError` and conditionally retryable, a missing column is
`RepositoryFailureError` and is not, and neither carries the statement, the
parameters, or the driver's message — a caller told to retry a schema fault
would be given a lie with a retry budget attached, and a caller shown the
statement would be shown the bound query text with it.

**Absence becomes `None`.** `get_source` raises for an identifier that names no
row; the port answers `None`, because the caller's next act is `not_found` and
section 10 requires that answer to be indistinguishable from a refusal.

**The audit sink is held, not built, and it does not run in this transaction.**
It is passed in, because choosing an implementation is a composition root's
decision and not an adapter's. It is *reached* through the unit of work so that
a use case cannot record an audit event outside the request it belongs to — but
`persistence.audit.SqlAlchemyAuditSink` writes on its own connection and commits
before returning, which is what makes an allowed request's audit survive the
rollback of the work that failed (`D-34`). The sink's own module states why a
second connection is the only mechanism that achieves that, and why the audit
committing ahead of the work is the correct direction of `module-boundaries.md`
section 10's rule rather than an exception to it.

The consequence for this class is small and worth naming: `__exit__` commits and
rolls back the *work*, and the audit is already durable by then either way. A
failure to record therefore reaches `__exit__` as an exception and rolls the work
back, which is section 5.6's fail-closed requirement holding by structure.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from types import TracebackType
from typing import assert_never

from sqlalchemy import Connection, Engine, select
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError

from my_pa.contracts.ports import (
    Acceptance,
    AuditSink,
    CanvasWorkspaceRecord,
    CanvasWorkspaceRepository,
    CaptureAdmission,
    CaptureAdmissionRequest,
    CaptureLifecycleJobResumption,
    CaptureLifecycleRepository,
    CaptureRepository,
    CaptureSearchOutcome,
    CaptureSearchRequest,
    CaptureSummary,
    CitationLookupRepository,
    CommitmentManagementRepository,
    CommunicationsRepository,
    ContextPreferenceRepository,
    ContextRunRepository,
    ContinuityAuthoringRepository,
    ContinuityReadRepository,
    EnrollmentRepository,
    EntitiesRepository,
    EntityLinkReadRepository,
    EvidenceUnavailableError,
    GoodNotesSemanticRepository,
    IngestionRepository,
    IssueHandoffRepository,
    IssueRepository,
    IssueTimelineRepository,
    KnowledgeAssertionRepository,
    KnowledgeRecord,
    KnowledgeRepository,
    LineageBackfillRepository,
    ManagedDocumentRepository,
    MeetingPrepRepository,
    MeetingRepository,
    MeetingSyncRepository,
    Operation,
    OperationQueue,
    PrepLessonRepository,
    PrepReviewRepository,
    PrepWriteRepository,
    ProjectDocumentClassificationRepository,
    ProjectDocumentMirrorRepository,
    ProjectDocumentReadRepository,
    ProjectDocumentRegisterRepository,
    ProjectDocumentRelationRepository,
    ProjectReportReadsRepository,
    ProjectReportsRepository,
    ProjectRepository,
    PulseRepository,
    RecordEventReader,
    RecordEventStager,
    RecordLineageRepository,
    RelationshipMemoryProposalRepository,
    RelationshipMemoryRepository,
    RepositoryFailureError,
    ReviewDecisionRequest,
    ReviewRepository,
    SearchOutcome,
    SituationRepository,
    SourceProviders,
    SourceRepository,
    TaskManagementRepository,
    TransactionConflictError,
    UnitOfWork,
    UnknownScopeError,
    WorkerHealthRepository,
    WorkerPlaneStatus,
    WriteRequestRepository,
    is_transaction_conflict,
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
from my_pa.domain.capture.proposal import ProposalState
from my_pa.domain.capture.reveal import Reveal
from my_pa.domain.capture.review import (
    CorrectionPatch,
    Disposition,
    EntityProposalReviewCase,
    EntityProposalReviewDecision,
    ReviewCase,
    ReviewDecision,
    ReviewSubjectKind,
)
from my_pa.domain.capture.version import CaptureVersion
from my_pa.domain.extraction.corpus import CorpusCoverage
from my_pa.domain.extraction.coverage import AggregateLimitation, CoverageCounts
from my_pa.domain.extraction.text import ExtractionStatus
from my_pa.domain.goodnotes.models import GoodNotesReviewCase, GoodNotesSemanticReviewCase
from my_pa.domain.relationship.memory import RelationshipMemoryReviewCase
from my_pa.domain.search.query import SearchRequest
from my_pa.domain.source.enrollment import Enrollment, EnrollmentRequest
from my_pa.domain.source.registry import ConfiguredSource
from my_pa.infrastructure.persistence import IsolationLevelError
from my_pa.infrastructure.persistence.canvas_workspace import (
    get_canvas_workspace,
    insert_canvas_workspace,
    update_canvas_workspace,
)
from my_pa.infrastructure.persistence.capture import (
    admit_capture,
    capture_page,
    capture_version,
)
from my_pa.infrastructure.persistence.capture_lifecycle import (
    capture_lifecycle_states,
    evidence_lifecycle_states,
    latest_lifecycle,
    latest_lifecycles,
    lifecycle_history,
    lifecycle_receipt,
    lock_capture_root,
    record_lifecycle_event,
    record_lifecycle_receipt,
    require_active_capture_roots,
    resume_capture_jobs,
    retained_active_capture_roots,
    suspend_capture_jobs,
)
from my_pa.infrastructure.persistence.capture_search import search_captures
from my_pa.infrastructure.persistence.citations import SqlCitationLookup
from my_pa.infrastructure.persistence.commitment_management import SqlCommitmentManagementRepository
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from my_pa.infrastructure.persistence.context_preferences import (
    SqlContextPreferenceRepository,
)
from my_pa.infrastructure.persistence.context_runs import SqlContextRunRepository
from my_pa.infrastructure.persistence.continuity_authoring import (
    SqlContinuityAuthoringRepository,
)
from my_pa.infrastructure.persistence.continuity_read import SqlContinuityReadRepository
from my_pa.infrastructure.persistence.enrollment import (
    accept_enrollment,
    enrollments_for_principal,
    record_scope,
)
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.entity_identity_history import SqlIdentityHistoryQuery
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkReads
from my_pa.infrastructure.persistence.entity_proposal_review import (
    decide_ledger_dispositions,
    entity_proposal_review_case,
    entity_proposal_review_cases,
    invalidate_entity_proposal,
    name_entity_proposal_successor,
    record_entity_proposal_review_decision,
    supersede_entity_proposal,
)
from my_pa.infrastructure.persistence.entity_reenrichment import (
    ReenrichmentTables,
    SqlReenrichmentWorkRepository,
)
from my_pa.infrastructure.persistence.extraction import coverage_for
from my_pa.infrastructure.persistence.file_publications import SqlFilePublicationRepository
from my_pa.infrastructure.persistence.file_workspace import SqlFileWorkspaceRepository
from my_pa.infrastructure.persistence.goodnotes import (
    decide_goodnotes_review,
    goodnotes_review_cases,
    is_goodnotes_review_case,
)
from my_pa.infrastructure.persistence.goodnotes_durable_note import PostgresDurableNoteStore
from my_pa.infrastructure.persistence.goodnotes_pull import SqlGoodNotesPullRepository
from my_pa.infrastructure.persistence.goodnotes_semantics import SqlGoodNotesSemanticRepository
from my_pa.infrastructure.persistence.ingestion import SqlIngestionRepository
from my_pa.infrastructure.persistence.intelligence import SqlIntelligenceStore
from my_pa.infrastructure.persistence.issue_handoffs import SqlIssueHandoffRepository
from my_pa.infrastructure.persistence.issue_timeline import SqlIssueTimelineRepository
from my_pa.infrastructure.persistence.issues import SqlIssueRepository
from my_pa.infrastructure.persistence.jobs import enqueue_job, job_for
from my_pa.infrastructure.persistence.knowledge import (
    corpus_coverage,
    latest_limitations,
    outcome_for_object,
    read_extraction,
    scope_beyond_enrollment,
)
from my_pa.infrastructure.persistence.knowledge_assertions import (
    SqlKnowledgeAssertionRepository,
)
from my_pa.infrastructure.persistence.lineage_backfill import SqlLineageBackfillRepository
from my_pa.infrastructure.persistence.managed_documents import SqlManagedDocumentRepository
from my_pa.infrastructure.persistence.meeting_notebooks import SqlMeetingNotebookRepository
from my_pa.infrastructure.persistence.meeting_prep import SqlMeetingPrepRepository
from my_pa.infrastructure.persistence.meeting_sync import SqlMeetingSyncRepository
from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository
from my_pa.infrastructure.persistence.prep_lessons import SqlPrepLessonRepository
from my_pa.infrastructure.persistence.prep_reviews import SqlPrepReviewRepository
from my_pa.infrastructure.persistence.prep_writes import SqlPrepWriteRepository
from my_pa.infrastructure.persistence.principal_scope import capture_context
from my_pa.infrastructure.persistence.project_document_classification import (
    SqlProjectDocumentClassificationReads,
)
from my_pa.infrastructure.persistence.project_document_mirror import (
    SqlProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.project_document_register import (
    SqlProjectDocumentRegister,
)
from my_pa.infrastructure.persistence.project_document_relations import (
    SqlProjectDocumentRelations,
)
from my_pa.infrastructure.persistence.project_report_reads import (
    SqlProjectReportReadsRepository,
)
from my_pa.infrastructure.persistence.project_reports import SqlProjectReportsRepository
from my_pa.infrastructure.persistence.record_events import (
    RecordEventBuffer,
    SqlRecordEventReader,
    SqlRecordEventWriter,
    flush_record_events,
)
from my_pa.infrastructure.persistence.record_lineage import SqlRecordLineageRepository
from my_pa.infrastructure.persistence.registry import (
    UnknownSourceError,
    get_source,
    source_of_object,
)
from my_pa.infrastructure.persistence.relationship_memory import (
    SqlRelationshipMemoryRepository,
)
from my_pa.infrastructure.persistence.relationship_memory_proposals import (
    SqlRelationshipMemoryProposalRepository,
)
from my_pa.infrastructure.persistence.relationship_memory_review import (
    decide_relationship_memory_review,
    is_relationship_memory_review_case,
    relationship_memory_review_cases,
)
from my_pa.infrastructure.persistence.report_notebooks import SqlReportNotebookRepository
from my_pa.infrastructure.persistence.report_transfers import SqlReportTransferRepository
from my_pa.infrastructure.persistence.reports import SqlGeneralReportRepository
from my_pa.infrastructure.persistence.reveal import reveal_subject
from my_pa.infrastructure.persistence.review import decide_review, review_cases
from my_pa.infrastructure.persistence.search import (
    SearchInternalError,
    SearchUnavailableError,
    UnknownEnrollmentError,
    search_extractions,
)
from my_pa.infrastructure.persistence.situation_repository import (
    SqlProjectRepository,
    SqlPulseRepository,
    SqlSituationRepository,
)
from my_pa.infrastructure.persistence.tables import (
    JobState,
    capture_assertions,
    captures,
    entity_proposal_review_decisions,
    entity_reenrichment_subjects,
    entity_reenrichment_version_watermarks,
    entity_reenrichment_work,
)
from my_pa.infrastructure.persistence.task_management import SqlTaskManagementRepository
from my_pa.infrastructure.persistence.worker_health import worker_plane_health
from my_pa.infrastructure.persistence.write_requests import SqlWriteRequestRepository
from my_pa.infrastructure.providers.registered import RegisteredSourceProviders

__all__ = ["SqlAlchemyUnitOfWork", "knowledge_maintenance_transaction"]


def _read[T](statement: Callable[[], T]) -> T:
    """Run `statement`, converting a store failure into the port's vocabulary.

    The `raise` is outside the handlers, as everywhere else in this package:
    `raise … from None` clears `__cause__` and leaves the original in
    `__context__`, where a rendered traceback shows a `DBAPIError` whose message
    can carry the statement and its bound parameters. Leaving the handler first
    is what actually empties it.
    """
    try:
        return statement()
    except DBAPIError as error:
        # KLP-WP-04 (R6 section 8.4): a deadlock or serialization victim is
        # checked first, before the OperationalError branch it would otherwise
        # fall into (both SQLSTATEs arrive as `OperationalError`).
        if is_transaction_conflict(error):
            failure: Exception = TransactionConflictError("the transaction lost a race")
        elif isinstance(error, (OperationalError, InterfaceError)):
            # The server is unreachable, the connection died, or a statement
            # timeout fired. Conditionally retryable.
            failure = EvidenceUnavailableError("the store could not be read")
        else:
            failure = RepositoryFailureError("the request could not be completed")
    except (SQLAlchemyError, IsolationLevelError):
        # A missing column, a type error, a row that vanished between two
        # statements. Retrying reads the same rows and fails the same way.
        failure = RepositoryFailureError("the request could not be completed")
    raise failure


def _public_state(state: JobState) -> SourceStatusState:
    """The public status one job state is.

    Written out exhaustively so a new job state cannot be reported as something
    it is not. `succeeded` becomes `complete_for_scope`, which is a claim about
    the bounded enrollment the job carried and never about the physical source.
    """
    match state:
        case JobState.QUEUED:
            return SourceStatusState.QUEUED
        case JobState.RUNNING:
            return SourceStatusState.RUNNING
        case JobState.SUCCEEDED:
            return SourceStatusState.COMPLETE_FOR_SCOPE
        case JobState.FAILED:
            return SourceStatusState.FAILED
    assert_never(state)


class _Sources(SourceRepository):
    """Configured sources, over `persistence.registry`."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def source(self, source_id: str) -> ConfiguredSource | None:
        def statement() -> ConfiguredSource | None:
            try:
                return get_source(self._connection, source_id)
            except UnknownSourceError:
                return None

        return _read(statement)

    def source_of_object(self, source_object_id: str) -> str | None:
        return _read(lambda: source_of_object(self._connection, source_object_id))


class _Enrollments(EnrollmentRepository):
    """Enrollments, over `persistence.enrollment`."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def for_principal(self, principal_id: str) -> tuple[Enrollment, ...]:
        return _read(lambda: enrollments_for_principal(self._connection, principal_id))

    def accept(self, request: EnrollmentRequest) -> Acceptance:
        def statement() -> Acceptance:
            # `EnrollmentConflictError` deliberately passes through untranslated.
            # It is an answer about the caller's own idempotency key rather than
            # a failure of the store, and the application already imports the
            # domain type that carries it.
            accepted = accept_enrollment(self._connection, request)
            return Acceptance(enrollment=accepted.enrollment, created=accepted.created)

        return _read(statement)

    def record_scope(self, enrollment_id: str, source_object_ids: Iterable[str]) -> int:
        """Record the enumerated set, letting both of its refusals through.

        `UnknownScopeError` is already the port's own vocabulary — the writer
        raises it directly, because `contracts.ports` is the one package both
        layers may import — so translating it here would mean catching a port
        error to raise the same port error. `ValueError` for an empty set passes
        through untranslated as well, and that is a decision rather than an
        omission: it is an answer about the scope the caller asked for, the
        application refuses the empty enumeration before it reaches this, and
        collapsing it into `RepositoryFailureError` would report an operator's
        empty root as this system being broken.
        """
        return _read(lambda: record_scope(self._connection, enrollment_id, source_object_ids))


class _Operations(OperationQueue):
    """The job plane, over `persistence.jobs`."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def enqueue(self, enrollment_id: str) -> str:
        return _read(lambda: enqueue_job(self._connection, enrollment_id))

    def operation(self, operation_id: str, *, principal_id: str) -> Operation | None:
        def statement() -> Operation | None:
            found = job_for(self._connection, operation_id, principal_id=principal_id)
            if found is None:
                return None
            return Operation(
                operation_id=found.operation_id,
                # This queue is the enrollment plane, so the subject is a grant.
                # `persistence.jobs` names the column for what it holds rather
                # than for one plane's use of it, because the capture plane's
                # subject is a version.
                enrollment_id=found.subject_id,
                state=_public_state(found.state),
            )

        return _read(statement)


class _WorkerHealth(WorkerHealthRepository):
    """The content-free worker-plane reads on this transaction.

    `capture` and `enrollment` always; `schedule` only when the composition says
    the Schedule plane is served (CPM Workbench S5b-2 contract section 3.2,
    surface 4) -- with it off, `schedule_jobs` is never read, which a restricted
    profile role could not do anyway.
    """

    def __init__(self, connection: Connection, *, schedule_enabled: bool = False) -> None:
        self._connection = connection
        self._planes: tuple[str, ...] = (
            ("capture", "enrollment", "schedule") if schedule_enabled else ("capture", "enrollment")
        )

    def for_principal(self, principal_id: str) -> tuple[WorkerPlaneStatus, ...]:
        def statement() -> tuple[WorkerPlaneStatus, ...]:
            return tuple(
                WorkerPlaneStatus(
                    plane=health.plane,
                    state=health.state,
                    backlog=health.backlog,
                    dead_lettered=health.dead_lettered,
                    last_heartbeat_at=health.last_heartbeat_at,
                )
                for health in (
                    worker_plane_health(
                        self._connection, principal_id=principal_id, plane_name=plane
                    )
                    for plane in self._planes
                )
            )

        return _read(statement)


class _Captures(CaptureRepository):
    """The capture plane, over `persistence.capture`.

    Five methods, and none of them writes over a stored version. There is no
    `update` and no `delete` here because there is none in the module below it
    and none the server would accept: `capture_versions` carries a trigger that
    refuses both.

    `search` reaches a second module, `persistence.capture_search`, rather than
    `persistence.capture`: the capture plane's lexical index is its own concern
    with its own configuration and its own scope predicate, and the module that
    writes a capture has no reason to hold either.

    Each method takes the port's `principal_id` and builds the
    `PrincipalContext` here (WP-03), because the port speaks the contracts
    vocabulary — a text identifier — and the guard speaks the persistence one —
    a context with the durable UUID beside it. `capture_context` is the only
    translation between the two, so a Principal that reaches this class at all
    reaches every scoped statement below it identically.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def admit(self, request: CaptureAdmissionRequest, *, principal_id: str) -> CaptureAdmission:
        """Admit one submission, letting both of its refusals through.

        `CaptureConflictError` is a domain type the application already imports
        and is an answer about the caller's own idempotency key rather than a
        failure of the store; translating it into a repository failure would turn
        "this key is bound to something else" into "try again later".
        `UnknownScopeError` is already the port's own vocabulary, so translating
        it here would mean catching a port error to raise the same port error.
        """
        return _read(
            lambda: admit_capture(self._connection, request, context=capture_context(principal_id))
        )

    def version(
        self, capture_id: str, *, version_id: str | None = None, principal_id: str
    ) -> CaptureVersion | None:
        return _read(
            lambda: capture_version(
                self._connection,
                capture_id,
                version_id=version_id,
                context=capture_context(principal_id),
            )
        )

    def captures(
        self,
        *,
        limit: int,
        principal_id: str,
        lifecycle: CaptureLifecycleSelector = CaptureLifecycleSelector.ACTIVE,
        after: tuple[datetime, str] | None = None,
    ) -> tuple[CaptureSummary, ...]:
        return _read(
            lambda: capture_page(
                self._connection,
                limit=limit,
                context=capture_context(principal_id),
                lifecycle=lifecycle,
                after=after,
            )
        )

    def search(self, request: CaptureSearchRequest, *, principal_id: str) -> CaptureSearchOutcome:
        """One page of exact matches over stored capture text.

        **`_read` does not translate this call's failures, and the paragraph that
        used to stand here said it did.** `_read` catches `OperationalError`,
        `InterfaceError`, `SQLAlchemyError` and `IsolationLevelError`.
        `capture_search` does not raise any of them: it converts every failure
        into `CaptureSearchUnavailableError` or `CaptureSearchInternalError`,
        which are plain `Exception` subclasses and appear nowhere in `src/` or
        `apps/` outside the module that defines them. So a failure of this read
        leaves here **as itself** — past the port's vocabulary, into
        `application`, outside section 10's taxonomy and with no envelope.

        `_Extractions.search` is the one that does it properly: it wraps its call
        in an explicit `try` naming `SearchUnavailableError` and
        `SearchInternalError` and maps them to `EvidenceUnavailableError` and
        `RepositoryFailureError`. The asymmetry is the defect. The fix is the
        same shape — this call needs its own translation, not a wider `_read`,
        because widening `_read` to catch two classes from one sibling module
        would make every other repository's failures pass through a handler that
        names them.

        **Recorded rather than fixed, deliberately.** This predates the package
        that wrote this paragraph: it is not a regression that package
        introduced, the redaction work it did is what made the gap legible, and
        closing it changes what `application` receives from `capture.search` —
        a contract change with its own tests and its own review. It is written
        here, at the call site, because no guard can see it: the redaction guards
        are bounded to the two modules that publish a redaction contract, and
        nothing in `tests/security` exercises a failing capture search through
        the unit of work.
        """
        return _read(
            lambda: search_captures(
                self._connection, request, context=capture_context(principal_id)
            )
        )

    def reveal(self, subject_id: str, *, principal_id: str) -> Reveal | None:
        """The evidence behind one subject, read through the same one context.

        `persistence.reveal` rather than `persistence.capture`, for the reason
        `search` reaches `persistence.capture_search`: the traversal spans the
        proposal, review and promotion tables as well as the capture ones, and
        the module that writes a capture has no reason to hold any of them.
        """
        return _read(
            lambda: reveal_subject(
                self._connection, subject_id, context=capture_context(principal_id)
            )
        )

    def accepts_work_evidence_reference(self, reference: str, *, principal_id: str) -> bool:
        """Validate a Work evidence reference without selecting evidence content."""
        if reference.startswith("cap_"):
            statement = select(captures.c.capture_id).where(
                captures.c.capture_id == reference,
                captures.c.owner_principal_id == principal_id,
            )
            owned = _read(lambda: self._connection.execute(statement).first() is not None)
            if not owned:
                return False
            # CRL-WP-03 C-21: a newly supplied cap_ on an archived root is
            # withdrawn. Stored references are not re-read by this method.
            _read(
                lambda: require_active_capture_roots(
                    self._connection,
                    capture_context(principal_id),
                    capture_ids=(reference,),
                )
            )
            return True
        elif reference.startswith("asrt_"):
            statement = select(capture_assertions.c.assertion_id).where(
                capture_assertions.c.assertion_id == reference,
                capture_assertions.c.principal_id == principal_id,
                capture_assertions.c.state == "accepted",
                capture_assertions.c.superseded_by_assertion_id.is_(None),
            )
        else:
            return False
        return _read(lambda: self._connection.execute(statement).first() is not None)

    def retained_publication_roots(
        self, principal_id: str, capture_ids: tuple[str, ...]
    ) -> tuple[str, ...]:
        """C-18: roots still active after a SHARE revalidation. Archived omitted."""
        return _read(
            lambda: retained_active_capture_roots(
                self._connection,
                capture_context(principal_id),
                capture_ids=capture_ids,
            )
        )

    def lifecycle_states(
        self, principal_id: str, capture_ids: tuple[str, ...]
    ) -> Mapping[str, CaptureLifecycleState]:
        """Owned roots only. Absent and foreign ids are omitted."""
        if not capture_ids:
            return {}
        return _read(
            lambda: capture_lifecycle_states(
                self._connection, capture_ids, context=capture_context(principal_id)
            )
        )

    def evidence_lifecycle_states(
        self, principal_id: str, references: tuple[str, ...]
    ) -> Mapping[str, str]:
        """Owned `cap_` and `asrt_` refs only, one batch."""
        if not references:
            return {}
        return _read(
            lambda: evidence_lifecycle_states(
                self._connection, references, context=capture_context(principal_id)
            )
        )


class _CaptureLifecycle(CaptureLifecycleRepository):
    """The Capture root lifecycle plane, over `persistence.capture_lifecycle`.

    The same translation `_Captures` makes: the port's text `principal_id`
    becomes one `PrincipalContext` through `capture_context`, and every store
    failure leaves through `_read`. `record_receipt`'s key collision is raised
    by the module as the domain's `CaptureLifecycleKeyConflictError` before
    `_read` sees it, so it reaches the use case as a refusal, not a failure.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def lock_root(self, capture_id: str, *, principal_id: str) -> bool:
        return _read(
            lambda: lock_capture_root(
                self._connection, capture_id, context=capture_context(principal_id)
            )
        )

    def latest(self, capture_id: str, *, principal_id: str) -> CaptureLifecycleProjection:
        return _read(
            lambda: latest_lifecycle(
                self._connection, capture_id, context=capture_context(principal_id)
            )
        )

    def latest_many(
        self, capture_ids: tuple[str, ...], *, principal_id: str
    ) -> Mapping[str, CaptureLifecycleProjection]:
        return _read(
            lambda: latest_lifecycles(
                self._connection, capture_ids, context=capture_context(principal_id)
            )
        )

    def history(
        self, capture_id: str, *, principal_id: str, limit: int
    ) -> tuple[CaptureLifecycleEvent, ...]:
        return _read(
            lambda: lifecycle_history(
                self._connection, capture_id, context=capture_context(principal_id), limit=limit
            )
        )

    def receipt(self, idempotency_key: str, *, principal_id: str) -> CaptureLifecycleReceipt | None:
        return _read(
            lambda: lifecycle_receipt(
                self._connection, idempotency_key, context=capture_context(principal_id)
            )
        )

    def record_event(self, event: CaptureLifecycleEvent, *, principal_id: str) -> None:
        _read(
            lambda: record_lifecycle_event(
                self._connection, event, context=capture_context(principal_id)
            )
        )

    def record_receipt(self, receipt: CaptureLifecycleReceipt, *, principal_id: str) -> None:
        _read(
            lambda: record_lifecycle_receipt(
                self._connection, receipt, context=capture_context(principal_id)
            )
        )

    def suspend_jobs(self, capture_id: str, *, principal_id: str) -> int:
        return _read(
            lambda: suspend_capture_jobs(
                self._connection, capture_id, context=capture_context(principal_id)
            )
        )

    def resume_jobs(
        self,
        capture_id: str,
        *,
        principal_id: str,
        eligibility: Callable[[CaptureProcessingSubject], CaptureProcessingEligibility],
    ) -> CaptureLifecycleJobResumption:
        resumed = _read(
            lambda: resume_capture_jobs(
                self._connection,
                capture_id,
                context=capture_context(principal_id),
                eligibility=eligibility,
            )
        )
        return CaptureLifecycleJobResumption(
            resumed=resumed.resumed, still_paused=resumed.still_paused
        )


#: One case on the canonical Review surface, whichever plane opened it.
#:
#: An alias rather than the union spelled out four times: `_Reviews.cases`, its
#: inner statement and the list it sorts all describe the same set, and four
#: copies of a union is four places a fifth subject kind would have to be
#: remembered. `WP-RI-B-05` adding `EntityProposalReviewCase` changed this one
#: line and nothing else about the shape, which is what the alias was for.
type _ReviewCaseVariant = (
    ReviewCase
    | GoodNotesReviewCase
    | GoodNotesSemanticReviewCase
    | RelationshipMemoryReviewCase
    | EntityProposalReviewCase
)


class _Reviews(ReviewRepository):
    """The governed review and promotion plane.

    **Two of the four branches are composed, not unconditional, and for the same
    reason.** Relationship Memory was the first; `WP-RI-B-05`'s Entity proposal
    branch is the second, and it is closed until a composition root says
    otherwise -- see `relationship_intelligence_enabled` below.

    **The Relationship Memory branch is composed, not unconditional.** The other
    two planes on this surface are always part of a build; Relationship Memory is
    a default-off plane behind two settings, and `ApplicationService` withholds
    all nine of its capability names unless both are on. This class used to
    reach the memory tables regardless, so a build that had never enabled the
    plane still ran its query on every `review.list` and still routed
    `review.decide` through its case test — and a memory case that surfaced there
    would put a `subject_entity_id` and a `proposed_kind` in front of a reviewer
    of a product that does not have the feature. Whether the plane is composed
    is a fact about the build, so the composition root states it and this class
    obeys it rather than deriving it from a query.
    """

    def __init__(
        self,
        connection: Connection,
        *,
        relationship_memory_enabled: bool,
        relationship_intelligence_enabled: bool = False,
        goodnotes_pull_enabled: bool = False,
        stager: RecordEventStager | None = None,
    ) -> None:
        self._connection = connection
        # WP-RE-04 RP2: a memory promotion stages its Record Event into the
        # owning unit of work's buffer; without one (a fixture) it stages into
        # a private buffer nothing flushes.
        self._record_events = stager
        self._relationship_memory_enabled = relationship_memory_enabled
        self._relationship_intelligence_enabled = relationship_intelligence_enabled
        self._goodnotes_pull_enabled = goodnotes_pull_enabled

    def _asked(self, subject_kind: ReviewSubjectKind | None) -> frozenset[ReviewSubjectKind]:
        """Which planes this page will query at all.

        Composition first and the filter second, in that order, because they are
        two different sentences: an uncomposed plane is absent from the build and
        an unselected one is absent from this page. Collapsing them would make a
        caller able to learn, by filtering, whether a plane exists.
        """
        composed = {ReviewSubjectKind.CAPTURE_PROPOSAL, ReviewSubjectKind.GOODNOTES_REGION}
        if self._goodnotes_pull_enabled:
            composed.add(ReviewSubjectKind.GOODNOTES_SEMANTIC)
        if self._relationship_memory_enabled:
            composed.add(ReviewSubjectKind.RELATIONSHIP_MEMORY)
        if self._relationship_intelligence_enabled:
            composed.add(ReviewSubjectKind.ENTITY_PROPOSAL)
        if subject_kind is not None:
            composed &= {subject_kind}
        return frozenset(composed)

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
    ) -> tuple[_ReviewCaseVariant, ...]:
        """One page merged from the planes that open cases on this surface.

        Each composed plane is asked for `limit` of its own and the merge takes
        the oldest `limit` overall, so a plane holding nothing costs one query
        and changes nothing — which is what lets Relationship Memory and the
        Entity plane join the surface without the other two knowing they exist.

        An *uncomposed* plane costs no query at all and contributes no case. That
        is a stronger statement than "it would have returned nothing anyway":
        a build may hold no memory proposals, but "empty because no candidate was
        proposed" is a fact about the data and "absent because the build does not
        have the plane" is a fact about the build. The distinction remains
        load-bearing now that `relationship_memory.propose` can populate the plane.

        **`entity_id` asks only the planes that could answer it.** A capture case
        is about a span of text and a GoodNotes case is about a region of a page;
        neither has an entity to be about, so neither is queried when the filter
        is set. That is the filter meaning what it says rather than two planes
        returning everything and a merge hiding it.

        Every plane applies `state` and the decoded keyset before its own LIMIT.
        The merge can therefore take the oldest `limit` globally without losing
        a later match behind an earlier non-match or repeating the tie at a page
        boundary.
        """

        if (after_opened_at is None) != (after_review_case_id is None):
            raise ValueError("a review cursor position is complete or absent")

        def statement() -> tuple[_ReviewCaseVariant, ...]:
            asked = self._asked(subject_kind)
            found: list[_ReviewCaseVariant] = []
            if entity_id is None and ReviewSubjectKind.CAPTURE_PROPOSAL in asked:
                found.extend(
                    review_cases(
                        self._connection,
                        limit=limit,
                        context=capture_context(principal_id),
                        state=state,
                        after_opened_at=after_opened_at,
                        after_review_case_id=after_review_case_id,
                    )
                )
            if entity_id is None and ReviewSubjectKind.GOODNOTES_REGION in asked:
                found.extend(
                    goodnotes_review_cases(
                        self._connection,
                        principal_id=principal_id,
                        limit=limit,
                        state=state,
                        after_opened_at=after_opened_at,
                        after_review_case_id=after_review_case_id,
                    )
                )
            if entity_id is None and ReviewSubjectKind.GOODNOTES_SEMANTIC in asked:
                found.extend(
                    SqlGoodNotesPullRepository(self._connection).semantic_review_cases(
                        principal_id,
                        limit=limit,
                        state=state,
                        after_opened_at=after_opened_at,
                        after_review_case_id=after_review_case_id,
                    )
                )
            if ReviewSubjectKind.RELATIONSHIP_MEMORY in asked:
                found.extend(
                    case
                    for case in relationship_memory_review_cases(
                        self._connection,
                        principal_id=principal_id,
                        limit=limit,
                        state=state,
                        entity_id=entity_id,
                        after_opened_at=after_opened_at,
                        after_review_case_id=after_review_case_id,
                    )
                )
            if ReviewSubjectKind.ENTITY_PROPOSAL in asked:
                found.extend(
                    entity_proposal_review_cases(
                        self._connection,
                        principal_id=principal_id,
                        limit=limit,
                        state=state,
                        entity_id=entity_id,
                        after_opened_at=after_opened_at,
                        after_review_case_id=after_review_case_id,
                    )
                )
            combined: list[_ReviewCaseVariant] = sorted(
                found,
                key=lambda case: (case.opened_at, case.review_case_id),
            )
            return tuple(combined[:limit])

        return _read(statement)

    def decide(
        self, request: ReviewDecisionRequest, *, has_operator_authority: bool = False
    ) -> ReviewDecision | None:
        """Route one decision to the plane that opened the case.

        With the memory plane uncomposed the memory branch is skipped and the
        request falls through to `decide_review`, which finds no capture case and
        raises `ReviewNotFoundError` — the identical answer an invented
        identifier gets. That equality is the point: a build without the plane
        must not let a reviewer learn that an identifier names a memory case by
        watching a decision behave differently from a decision on nothing.
        """

        def statement() -> ReviewDecision | None:
            semantic = (
                SqlGoodNotesPullRepository(self._connection).semantic_review_case(
                    request.principal_id, request.review_case_id
                )
                if self._goodnotes_pull_enabled
                else None
            )
            if semantic is not None:
                return SqlGoodNotesPullRepository(self._connection).decide_semantic_review(request)
            if is_goodnotes_review_case(
                self._connection,
                review_case_id=request.review_case_id,
                principal_id=request.principal_id,
            ):
                return decide_goodnotes_review(self._connection, request)
            if self._relationship_memory_enabled and is_relationship_memory_review_case(
                self._connection,
                review_case_id=request.review_case_id,
                principal_id=request.principal_id,
            ):
                return decide_relationship_memory_review(
                    self._connection,
                    request,
                    has_operator_authority=has_operator_authority,
                    stager=self._record_events,
                )
            return decide_review(self._connection, request)

        return _read(statement)

    # --- the Entity proposal plane's case read and decision ledger -----------
    #
    # Storage only. The ordering of an Entity decision — claim it, promote it,
    # append it — belongs to `EntityProposalReviewService`, because promotion
    # runs through the canonical Phase A mutation services and those are
    # application code this layer may not import. Each method answers `None`,
    # an empty ledger or `False` for an uncomposed plane, which is the same
    # answer an identifier naming nothing gets.

    def entity_proposal_case(
        self, principal_id: str, review_case_id: str
    ) -> EntityProposalReviewCase | None:
        if not self._relationship_intelligence_enabled:
            return None
        return _read(
            lambda: entity_proposal_review_case(
                self._connection, review_case_id=review_case_id, principal_id=principal_id
            )
        )

    def entity_proposal_decisions(
        self, principal_id: str, review_case_id: str
    ) -> tuple[Disposition, ...]:
        return _read(
            lambda: decide_ledger_dispositions(
                self._connection, review_case_id=review_case_id, principal_id=principal_id
            )
        )

    def entity_proposal_decision(
        self, principal_id: str, decision_id: str
    ) -> EntityProposalReviewDecision | None:
        row = _read(
            lambda: (
                self._connection.execute(
                    select(entity_proposal_review_decisions).where(
                        entity_proposal_review_decisions.c.principal_id == principal_id,
                        entity_proposal_review_decisions.c.decision_id == decision_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
        )
        if row is None:
            return None
        corrected = row["corrected_payload"]
        return EntityProposalReviewDecision(
            decision_id=str(row["decision_id"]),
            proposal_id=str(row["proposal_id"]),
            review_case_id=str(row["review_case_id"]),
            principal_id=str(row["principal_id"]),
            sequence=int(row["sequence"]),
            disposition=Disposition(str(row["disposition"])),
            reason=row["reason"],
            corrected_payload=(None if corrected is None else CorrectionPatch.of(dict(corrected))),
            correlation_id=str(row["correlation_id"]),
            audit_id=str(row["audit_id"]),
            decided_at=row["decided_at"],
        )

    def record_entity_proposal_decision(
        self, principal_id: str, decision: EntityProposalReviewDecision
    ) -> None:
        _read(
            lambda: record_entity_proposal_review_decision(self._connection, principal_id, decision)
        )

    def invalidate_entity_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        reason: str,
        decided_by: str,
        decided_at: datetime,
    ) -> bool:
        return _read(
            lambda: invalidate_entity_proposal(
                self._connection,
                principal_id,
                proposal_id,
                reason=reason,
                decided_by=decided_by,
                decided_at=decided_at,
            )
        )

    def supersede_entity_proposal(
        self, principal_id: str, proposal_id: str, *, at: datetime
    ) -> bool:
        return _read(
            lambda: supersede_entity_proposal(self._connection, principal_id, proposal_id, at=at)
        )

    def name_entity_proposal_successor(
        self, principal_id: str, proposal_id: str, *, successor_proposal_id: str
    ) -> None:
        _read(
            lambda: name_entity_proposal_successor(
                self._connection,
                principal_id,
                proposal_id,
                successor_proposal_id=successor_proposal_id,
            )
        )


class _Knowledge(KnowledgeRepository):
    """Coverage, outcomes, search, and the one record read."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def coverage(
        self,
        enrollment_id: str,
        *,
        observed_at: datetime,
        queued: int = 0,
    ) -> CoverageCounts:
        def statement() -> CoverageCounts:
            return coverage_for(
                self._connection,
                enrollment_id,
                observed_at=observed_at,
                queued=queued,
            )

        try:
            return _read(statement)
        except ValueError:
            # `coverage_for` raises through `CoverageCounts` when the counts and
            # the enumerated total disagree about what is in scope. No outcome
            # can produce that any more — every count is restricted to the rows
            # the total counts — so what remains is queued work declared against
            # a scope smaller than it, and outcome rows whose enumerated row has
            # gone. Both are a broken store and this system's fault: retrying
            # reads the same rows and fails the same way. Classified rather than
            # left as an untyped crash, and raised outside the handler so a
            # traceback does not render the frames of a coverage read.
            failure = RepositoryFailureError("the coverage read could not be completed")
        raise failure

    def corpus(self, principal_id: str, *, observed_at: datetime) -> CorpusCoverage:
        """The Principal's whole corpus, translated like every other read here.

        The `ValueError` guard is `coverage`'s and for the same reasons plus one
        of its own: `CorpusCoverage` refuses a composition whose parts contradict
        each other — an enrollment stated twice, more objects outside the
        enrollments than the sources hold, or a state that claims a complete
        corpus while something is outstanding. Each of those is a broken store or
        a broken derivation rather than a request problem, and retrying reads the
        same rows and fails the same way.
        """

        def statement() -> CorpusCoverage:
            return corpus_coverage(self._connection, principal_id, observed_at=observed_at)

        try:
            return _read(statement)
        except ValueError:
            failure = RepositoryFailureError("the corpus coverage read could not be completed")
        raise failure

    def scope_beyond_enrollment(self, principal_id: str, *, enrollment_id: str) -> bool:
        return _read(
            lambda: scope_beyond_enrollment(
                self._connection, principal_id, enrollment_id=enrollment_id
            )
        )

    def limitations(self, enrollment_id: str) -> tuple[AggregateLimitation, ...]:
        return _read(lambda: latest_limitations(self._connection, enrollment_id))

    def outcome_for_object(
        self, *, enrollment_id: str, source_object_id: str
    ) -> ExtractionStatus | None:
        return _read(
            lambda: outcome_for_object(
                self._connection,
                enrollment_id=enrollment_id,
                source_object_id=source_object_id,
            )
        )

    def search(self, request: SearchRequest, *, now: datetime) -> SearchOutcome:
        """Search, translating this module's private failures into the port's.

        `SearchCursorError` and `EmptySearchQueryError` are deliberately not
        translated: they are answers about the caller's request rather than
        failures of the store, they are domain types the application already
        imports, and collapsing them into a repository failure would turn "your
        cursor does not belong to this request" into "try again later".

        **The call runs inside `_read` as well, and that is not belt and braces.**
        `search_extractions` does not classify every failure it can raise:
        `persistence.search._coverage` catches `ValueError` and nothing else, so a
        `SQLAlchemyError` raised by `coverage_for` inside it passes straight
        through — carrying the statement and its bound `enrollment_id`.
        `persistence.search` names that hole in its own module docstring and
        carries it to WP-4, and this is where it is closed: `_read` is the
        translation every other method here already runs through, and this method
        was the one that skipped it. The three `except` clauses sit outside
        `_read` because those types are not `SQLAlchemyError` and pass through it
        untouched.
        """

        def statement() -> SearchOutcome:
            page = search_extractions(self._connection, request, now=now)
            return SearchOutcome(matches=page.matches, disclosure=page.disclosure)

        try:
            return _read(statement)
        except UnknownEnrollmentError:
            failure: Exception = UnknownScopeError("the scope names no enrollment")
        except SearchUnavailableError:
            failure = EvidenceUnavailableError("the lexical index could not be read")
        except SearchInternalError:
            failure = RepositoryFailureError("the search could not be completed")
        raise failure

    def read(self, knowledge_id: str, *, enrollment_id: str) -> KnowledgeRecord | None:
        return _read(
            lambda: read_extraction(self._connection, knowledge_id, enrollment_id=enrollment_id)
        )


class _CanvasWorkspaces(CanvasWorkspaceRepository):
    """The canvas overlay plane, over `persistence.canvas_workspace`."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def get(
        self,
        principal_id: str,
        focus_entity_id: str | None,
        scope_entity_id: str | None,
    ) -> CanvasWorkspaceRecord | None:
        return _read(
            lambda: get_canvas_workspace(
                self._connection, principal_id, focus_entity_id, scope_entity_id
            )
        )

    def insert(self, record: CanvasWorkspaceRecord) -> CanvasWorkspaceRecord:
        return _read(lambda: insert_canvas_workspace(self._connection, record))

    def update(
        self, record: CanvasWorkspaceRecord, *, expected_version: int
    ) -> CanvasWorkspaceRecord:
        return _read(
            lambda: update_canvas_workspace(
                self._connection, record, expected_version=expected_version
            )
        )


class SqlAlchemyUnitOfWork(UnitOfWork):
    """One PostgreSQL transaction, and the repositories that run inside it.

    Not reusable while open and not reentrant: `__enter__` opens one transaction
    and `__exit__` ends it, and asking for a repository outside that window
    raises rather than quietly running an autocommitting statement. A
    composition root hands the application a factory, so each invocation gets
    its own.
    """

    def __init__(
        self,
        engine: Engine,
        *,
        audit: AuditSink,
        relationship_memory_enabled: bool = False,
        relationship_intelligence_enabled: bool = False,
        goodnotes_pull_enabled: bool = False,
        schedule_enabled: bool = False,
    ) -> None:
        """Take the engine, the audit sink, and which optional planes are composed.

        `relationship_memory_enabled` is one plain `bool` and not a settings
        object, because infrastructure may not import `bootstrap` —
        `tests/architecture/test_dependency_direction` enforces that, and reading
        the switch here would invert the direction the composition root exists to
        keep. The caller passes the *conjunction* it also gives
        `ApplicationService`: the memory plane binds its subjects from the entity
        plane, so a build with entities off does not have it however the memory
        switch is set.

        The default is `False` because that is the setting's own default and the
        failing-closed direction: a caller that has not said the plane is
        composed gets a unit of work that does not reach it, which is the answer
        that discloses nothing if the caller was simply not updated.

        `relationship_intelligence_enabled` is the same bool for the same
        reasons, for the Entity proposal plane `WP-RI-B-05` puts on the Review
        surface. It is separate from the memory switch because the two planes
        are separately composed: the memory plane binds its subjects from the
        entity plane and so implies it, but the entity plane does not imply the
        memory plane, and one flag would make enabling either enable both.

        **This paragraph used to say the half was not wired yet, and that is no
        longer true.** `WP-RI-B-07` threads
        `settings.relationship_intelligence_enabled` through
        `bootstrap.gateway.build_gateway_runtime`, so a real build with the plane
        on now reaches the Entity branch. The sentence is corrected rather than
        deleted because the state it described was real for one wave and the
        default here is still `False` for the reason above: a caller that has not
        said the plane is composed gets a unit of work that does not reach it.
        """
        self._engine = engine
        self._audit = audit
        self._relationship_memory_enabled = relationship_memory_enabled
        self._relationship_intelligence_enabled = relationship_intelligence_enabled
        self._goodnotes_pull_enabled = goodnotes_pull_enabled
        # CPM Workbench S5b-2 (contract section 3.2): the gateway passes the same
        # conjunction it composes the Schedule factory with; off, the worker-health
        # read does not name the `schedule` plane.
        self._schedule_enabled = schedule_enabled
        self._context: AbstractContextManager[Connection] | None = None
        self._connection: Connection | None = None
        self._record_events = RecordEventBuffer()

    def __enter__(self) -> UnitOfWork:
        """Open the transaction, translating a failure to open it.

        Through `_read` like every statement below, and for the same reason.
        Opening is where the connection is actually made, so a server that is
        down fails *here* and not in a repository method — and until WP-4B2a
        this line was the one path out of this class that skipped the
        translation. A `psycopg.OperationalError` escaped as itself, and
        `ApplicationService.invoke`'s terminal catch turned an unreachable
        database into `internal_error`: a caller told the product is broken when
        the truth is that PostgreSQL is not running, which are different things
        to do about it. Nothing leaked either way; the code was wrong, not the
        redaction.

        `Engine.begin()` is a generator-based context manager, so nothing is
        open until `__enter__` runs and a failure inside it leaves nothing to
        close. Neither attribute is assigned when it raises, so a failed open
        leaves this object in the state it started in.
        """
        if self._context is not None:
            raise RuntimeError("this unit of work is already inside a transaction")
        context = self._engine.begin()
        self._connection = _read(context.__enter__)
        self._context = context
        self._record_events.reset()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        context = self._context
        connection = self._connection
        # WP-RE-01: the buffer is emptied on every exit, and flushed only when
        # the block succeeded -- one allocator batch, then the inserts in stage
        # order -- as the last database work before COMMIT, after the handler
        # and its re-enrichment registration, and *before* the connection is
        # cleared (G1-TX-001). A flush failure is handed to the same
        # `context.__exit__` below, which rolls the canonical change back with
        # it, and is then re-raised (already translated).
        drafts = self._record_events.drain()
        failure: Exception | None = None
        if context is not None and connection is not None and exc_type is None and drafts:
            try:
                flush_record_events(SqlRecordEventWriter(connection), drafts)
            except Exception as error:  # re-raised below, after the rollback
                failure = error
        self._context = None
        self._connection = None
        if context is not None and failure is not None:
            context.__exit__(type(failure), failure, failure.__traceback__)
        elif context is not None:
            # Commits when the block succeeded and rolls back when it did not.
            # The return value is discarded deliberately: a unit of work that
            # swallowed its caller's exception would commit a failed operation.
            context.__exit__(exc_type, exc, traceback)
        if failure is not None:
            raise failure

    @property
    def record_events(self) -> RecordEventStager:
        """This transaction's Record Event buffer (WP-RE-01)."""
        if self._connection is None:
            raise RuntimeError("this unit of work is not inside a transaction")
        return self._record_events

    @property
    def record_event_reader(self) -> RecordEventReader:
        """The Record Event feed reader, on this transaction's connection (WP-RE-06)."""
        return SqlRecordEventReader(self._open)

    @property
    def _open(self) -> Connection:
        connection = self._connection
        if connection is None:
            raise RuntimeError("this unit of work is not inside a transaction")
        return connection

    @property
    def providers(self) -> SourceProviders:
        """The lookup driven by `knowledge.sources`, on this transaction's connection.

        A fresh `RegisteredSourceProviders` per access, like every repository
        above, and bound to the open connection for the reason `contracts.ports`
        gives: an identifier a provider issues belongs to this transaction, and a
        provider that drew its own connection would close the pool cycle
        `bootstrap.gateway` derives.

        What is *not* translated here, stated rather than left to be found:
        `for_source` runs a `SELECT`, and a failure of it escapes as a
        `SQLAlchemyError` rather than as `EvidenceUnavailableError`. Wrapping it
        would mean a decorating implementation of `SourceProviders` whose only
        job is to re-raise, and the failure is already caught and classified by
        `ApplicationService.invoke`'s terminal handler, which discloses nothing
        of it. It reaches a caller as `internal_error` where `unavailable` would
        be the more accurate of the two.
        """
        return RegisteredSourceProviders(self._open)

    @property
    def sources(self) -> SourceRepository:
        return _Sources(self._open)

    @property
    def enrollments(self) -> EnrollmentRepository:
        return _Enrollments(self._open)

    @property
    def operations(self) -> OperationQueue:
        return _Operations(self._open)

    @property
    def knowledge(self) -> KnowledgeRepository:
        return _Knowledge(self._open)

    @property
    def captures(self) -> CaptureRepository:
        return _Captures(self._open)

    @property
    def capture_lifecycle(self) -> CaptureLifecycleRepository:
        return _CaptureLifecycle(self._open)

    @property
    def reviews(self) -> ReviewRepository:
        return _Reviews(
            self._open,
            relationship_memory_enabled=self._relationship_memory_enabled,
            relationship_intelligence_enabled=self._relationship_intelligence_enabled,
            goodnotes_pull_enabled=self._goodnotes_pull_enabled,
            stager=self._record_events,
        )

    @property
    def reenrichment(self) -> SqlReenrichmentWorkRepository:
        return SqlReenrichmentWorkRepository(
            self._open,
            ReenrichmentTables(
                entity_reenrichment_work,
                entity_reenrichment_subjects,
                entity_reenrichment_version_watermarks,
            ),
        )

    @property
    def write_requests(self) -> WriteRequestRepository:
        return SqlWriteRequestRepository(self._open)

    @property
    def situations(self) -> SituationRepository:
        return SqlSituationRepository(self._open)

    @property
    def projects(self) -> ProjectRepository:
        return SqlProjectRepository(self._open)

    @property
    def pulse(self) -> PulseRepository:
        return SqlPulseRepository(self._open)

    @property
    def continuity_read(self) -> ContinuityReadRepository:
        return SqlContinuityReadRepository(self._open)

    @property
    def continuity_authoring(self) -> ContinuityAuthoringRepository:
        return SqlContinuityAuthoringRepository(self._open)

    @property
    def worker_health(self) -> WorkerHealthRepository:
        return _WorkerHealth(self._open, schedule_enabled=self._schedule_enabled)

    @property
    def managed_documents(self) -> ManagedDocumentRepository:
        """The managed-document rows, on this transaction's connection (WP-28)."""
        return SqlManagedDocumentRepository(self._open)

    @property
    def general_reports(self) -> SqlGeneralReportRepository:
        """The general report plane, on this transaction's connection (Reports WP02)."""
        return SqlGeneralReportRepository(self._open)

    @property
    def report_transfers(self) -> SqlReportTransferRepository:
        """The transfer sessions and chunk ledger, on this transaction's connection (WP06)."""
        return SqlReportTransferRepository(self._open)

    @property
    def file_workspace(self) -> SqlFileWorkspaceRepository:
        """The files workspace rows, on this transaction's connection (files WP5)."""
        return SqlFileWorkspaceRepository(self._open)

    @property
    def file_publications(self) -> SqlFilePublicationRepository:
        """The bulk publication ledger, on this transaction's connection (BWFP WP2)."""
        return SqlFilePublicationRepository(self._open)

    @property
    def report_notebooks(self) -> SqlReportNotebookRepository:
        """The daily report notebook ledger, on this transaction's connection."""
        return SqlReportNotebookRepository(self._open)

    @property
    def meeting_notebooks(self) -> SqlMeetingNotebookRepository:
        """The meeting notebook reads and ledger, on this transaction's connection (WP-RMNB)."""
        return SqlMeetingNotebookRepository(self._open)

    @property
    def tasks(self) -> TaskManagementRepository:
        """The task-management rows, on this transaction's connection (WP-TM-03)."""
        return SqlTaskManagementRepository(self._open)

    @property
    def commitments(self) -> CommitmentManagementRepository:
        """The commitment-management rows, on this transaction's connection (WP-TM-05)."""
        return SqlCommitmentManagementRepository(self._open)

    @property
    def context_runs(self) -> ContextRunRepository:
        """Insert-only context-run metadata, on this transaction's connection."""
        return SqlContextRunRepository(self._open)

    @property
    def context_preferences(self) -> ContextPreferenceRepository:
        """Append-only retrieval preferences, on this transaction's connection."""
        return SqlContextPreferenceRepository(self._open)

    @property
    def goodnotes_semantics(self) -> GoodNotesSemanticRepository:
        """Immutable page-version work and semantic proposal receipts."""
        return SqlGoodNotesSemanticRepository(self._open)

    @property
    def goodnotes_pull(self) -> SqlGoodNotesPullRepository:
        """Durable pull sessions, receipts, and semantic-review decisions."""
        return SqlGoodNotesPullRepository(self._open)

    @property
    def canvas_workspaces(self) -> CanvasWorkspaceRepository:
        """Principal-partitioned canvas overlay, on this transaction's connection."""
        return _CanvasWorkspaces(self._open)

    @property
    def goodnotes_durable_notes(self) -> PostgresDurableNoteStore:
        """Canonical continuation shares the completion transaction and Review locks."""
        return PostgresDurableNoteStore(self._open)

    def intelligence_for(self, principal_id: str) -> SqlIntelligenceStore:
        """Intelligence Artifact store, on this transaction's connection."""
        return SqlIntelligenceStore(self._open, principal_id)

    @property
    def entities(self) -> EntitiesRepository:
        """The generalized entity rows, on this transaction's connection."""
        return SqlEntityRepository(self._open, stager=self._record_events)

    @property
    def meetings(self) -> MeetingRepository:
        """The Meeting records rows, on this transaction's connection (WP-MTG-02)."""
        return SqlMeetingRepository(self._open)

    @property
    def meeting_prep(self) -> MeetingPrepRepository:
        """The prep plans, runs, items and extraction ledger (PREPLOOP WP2/WP3)."""
        return SqlMeetingPrepRepository(self._open)

    @property
    def prep_writes(self) -> PrepWriteRepository:
        """What the dispatcher's prep write checks and stores (MPI-DDEP 07)."""
        return SqlPrepWriteRepository(self._open)

    @property
    def prep_reviews(self) -> PrepReviewRepository:
        """Grades, leases, rulings and grading failures (PREPLOOP WP4)."""
        return SqlPrepReviewRepository(self._open)

    @property
    def prep_lessons(self) -> PrepLessonRepository:
        """Gap searches, gap reports, lessons and lesson events (PREPLOOP WP5/WP6)."""
        return SqlPrepLessonRepository(self._open)

    @property
    def entity_links(self) -> EntityLinkReadRepository:
        """One entity's derived source links, read only (WP-ELR-2a)."""
        return SqlEntityLinkReads(self._open)

    @property
    def project_documents(self) -> ProjectDocumentReadRepository:
        """The admitted project-document catalog, read only (WP-PDI-3)."""
        return SqlProjectDocumentReads(self._open)

    @property
    def citations(self) -> CitationLookupRepository:
        """The values record citations show, read only (WP-CITE)."""
        return SqlCitationLookup(self._open)

    @property
    def project_document_mirror(self) -> ProjectDocumentMirrorRepository:
        """Mirror registration, binding and coverage lookup (WP-PDI-9), read only."""
        return SqlProjectDocumentMirror(self._open)

    @property
    def project_document_classifications(self) -> ProjectDocumentClassificationRepository:
        """Native document classification lookup (WP-PDI-11), read only."""
        return SqlProjectDocumentClassificationReads(self._open)

    @property
    def project_document_register(self) -> ProjectDocumentRegisterRepository:
        """My PA's own register and corpus search (WP-NIX-2), read only."""
        return SqlProjectDocumentRegister(self._open)

    @property
    def project_document_relations(self) -> ProjectDocumentRelationRepository:
        """Document families and typed relations (WP-PDI-5), read only."""
        return SqlProjectDocumentRelations(self._open)

    @property
    def ingestion(self) -> IngestionRepository:
        """The ingestion lifecycle rows, on this transaction's connection (WP3a)."""
        return SqlIngestionRepository(self._open)

    @property
    def communications(self) -> CommunicationsRepository:
        """The communications rows, on this transaction's connection (WP3a)."""
        return SqlCommunicationsRepository(self._open)

    @property
    def meeting_sync(self) -> MeetingSyncRepository:
        """The meeting sync staging and reconciliation rows, on this connection (WP3b)."""
        return SqlMeetingSyncRepository(self._open)

    @property
    def project_reports(self) -> ProjectReportsRepository:
        """The project-report rows, on this transaction's connection (WP3P)."""
        return SqlProjectReportsRepository(self._open)

    @property
    def project_report_reads(self) -> ProjectReportReadsRepository:
        """The project-report reads, on this transaction's connection (WP4P)."""
        return SqlProjectReportReadsRepository(self._open)

    @property
    def issues(self) -> IssueRepository:
        """The record lineage S1 Issue plane, on this transaction's connection."""
        return SqlIssueRepository(self._open)

    @property
    def record_lineage(self) -> RecordLineageRepository:
        """Record lineage S1 links and the reverse read, on this transaction's connection."""
        return SqlRecordLineageRepository(self._open)

    @property
    def issue_handoffs(self) -> IssueHandoffRepository:
        """Record lineage S2 responsibility handoffs, on this transaction's connection."""
        return SqlIssueHandoffRepository(self._open)

    @property
    def issue_timeline(self) -> IssueTimelineRepository:
        """Record lineage S3 Issue timeline reads, on this transaction's connection."""
        return SqlIssueTimelineRepository(self._open)

    @property
    def lineage_backfill(self) -> LineageBackfillRepository:
        """Record lineage S3 backfill ledger, on this transaction's connection."""
        return SqlLineageBackfillRepository(self._open)

    @property
    def identity_history(self) -> SqlIdentityHistoryQuery:
        """Authoritative identity history on this transaction's connection."""
        return SqlIdentityHistoryQuery(self._open)

    @property
    def relationship_memory(self) -> RelationshipMemoryRepository:
        """The Relationship Memory rows, on this transaction's connection."""
        return SqlRelationshipMemoryRepository(self._open, stager=self._record_events)

    @property
    def knowledge_assertions(self) -> KnowledgeAssertionRepository:
        """The Knowledge Assertion plane, on this transaction's connection (KLP-WP-03).

        Always built with this unit of work's Record Event buffer (KLP-AC-123),
        so an explicit create's event commits or rolls back with the create.
        Ungated here, as `relationship_memory` is: whether the plane is composed
        is `ApplicationService`'s answer.
        """
        return SqlKnowledgeAssertionRepository(self._open, stager=self._record_events)

    @property
    def relationship_memory_proposals(self) -> RelationshipMemoryProposalRepository:
        """The producer's one insert, on this transaction's connection.

        Ungated here, exactly as `relationship_memory` above is: whether the
        plane is composed is `ApplicationService.available_capabilities`' answer
        and `_relationship_memory_plane()`'s, and a second copy of that decision
        in the unit of work would be a second thing able to disagree with it.
        What this property decides is which object the handler gets, and the
        answer is one that can only insert a candidate.
        """
        return SqlRelationshipMemoryProposalRepository(self._open)

    @property
    def audit(self) -> AuditSink:
        return self._audit


class _MaintenanceWritesNoAudit(AuditSink):
    """The audit sink of an operator maintenance transaction: it refuses.

    The source-profile command is configuration, not a capability, so it has no
    capability name an audit event could carry (the `clients.py` precedent);
    its rows -- mutations, Record Events, profile versions -- are its evidence.
    A maintenance body that tried to audit would be a defect, and fails here.
    """

    def record(self, event: AuditEvent) -> None:
        raise RuntimeError("a Knowledge maintenance transaction writes no audit event")


@contextmanager
def knowledge_maintenance_transaction(engine: Engine) -> Iterator[SqlKnowledgeAssertionRepository]:
    """One operator maintenance transaction over the Knowledge plane (KLP-WP-04).

    A plain `SqlAlchemyUnitOfWork` underneath, so the Record Event buffer is
    flushed by its `__exit__` as the last work before COMMIT (RE-AC-014) and a
    failure rolls everything back. Yields the concrete repository because the
    maintenance methods (classification and availability ingress, drain,
    profile provisioning, seal redaction) are operator surfaces and not part of
    the application's `KnowledgeAssertionRepository` port.
    """
    unit = SqlAlchemyUnitOfWork(engine, audit=_MaintenanceWritesNoAudit())
    with unit:
        repository = unit.knowledge_assertions
        if not isinstance(repository, SqlKnowledgeAssertionRepository):  # pragma: no cover
            raise TypeError("the unit of work's Knowledge repository is the SQL one")
        yield repository
